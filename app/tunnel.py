"""The built-in Cloudflare Tunnel: coax runs cloudflared itself (Settings > Access > Tunnel).

Free mode runs a quick tunnel (a random trycloudflare.com address, read from cloudflared's output). Account mode runs
the tunnel Connect made in the user's Cloudflare account, with its token given only as TUNNEL_TOKEN in the child's
environment. Either way cloudflared points at coax's tunnel port on 127.0.0.1, where every request signs in.
cloudflared runs in its own process group, restarts with backoff, and is stopped by PID (the whole group).
"""
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time

log = logging.getLogger("coax.tunnel")

PORT = 7781
BACKOFF_FIRST = 5
BACKOFF_MAX = 60
STEADY = 60          # a run this long resets the backoff
URL_RE = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com")   # api. is the request, not the address
CONNECTED = "Registered tunnel connection"


class Tunnel:
    def __init__(self, store, binary="cloudflared", port=PORT, *, on_connected=None):
        self.store = store
        self.binary = binary
        self.port = port
        self.on_connected = on_connected
        self._lock = threading.Lock()      # one apply or stop at a time
        self._run = None                   # the current run: {"stop": Event, "thread", "proc"}
        self._state = {"state": "off", "url": "", "error": ""}
        self._home = tempfile.mkdtemp(prefix="coax-cloudflared-")   # never a user's ~/.cloudflared
        self._closed = False               # stop() is final: a late config change starts nothing

    # -- config
    def _conf(self):
        t = self.store.get().get("tunnel")
        return t if isinstance(t, dict) else {}

    def on_config(self, old_cfg, new_cfg):
        runs = lambda cfg: {k: ((cfg or {}).get("tunnel") or {}).get(k) for k in ("mode", "tunnel_token")}
        if runs(old_cfg) != runs(new_cfg):   # a new API token alone never restarts it (a new hostname clears the token)
            self.apply()

    # -- control
    def apply(self):
        """Stop whatever runs, then start what the config asks for."""
        with self._lock:
            self._stop_locked()
            if self._closed:
                return
            conf = self._conf()
            mode = conf.get("mode")
            if mode == "free":
                argv = [self.binary, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:%d" % self.port]
                token = None
            elif mode == "account" and conf.get("tunnel_token"):
                argv = [self.binary, "tunnel", "--no-autoupdate", "run"]
                token = conf["tunnel_token"]
            else:
                self._set(state="not connected" if mode == "account" else "off", url="", error="")
                return
            run = {"stop": threading.Event(), "proc": None}
            run["thread"] = threading.Thread(target=self._supervise, args=(run, argv, token), daemon=True,
                                             name="cloudflared")
            self._run = run
            self._set(state="starting", url="", error="")
            run["thread"].start()

    def stop(self):
        with self._lock:
            self._closed = True
            self._stop_locked()
            self._set(state="off", url="", error="")

    def _stop_locked(self):
        run, self._run = self._run, None
        if run is None:
            return
        run["stop"].set()
        self._kill(run.get("proc"))
        run["thread"].join(10)

    @staticmethod
    def _kill(proc):
        if proc is None or proc.poll() is not None:
            return
        for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            try:
                os.killpg(proc.pid, sig)   # its own group (start_new_session): cloudflared and anything it started
            except ProcessLookupError:
                return
            try:
                proc.wait(wait)
                return
            except subprocess.TimeoutExpired:
                continue

    def status(self):
        conf = self._conf()
        out = dict(self._state)   # no lock: apply() holds it for seconds while it stops cloudflared
        out["mode"] = conf.get("mode") or "off"
        out["hostname"] = conf.get("hostname") or ""
        if out["mode"] == "account" and out["state"] == "connected" and out["hostname"]:
            out["url"] = "https://" + out["hostname"]
        return out

    def _set(self, **fields):
        self._state.update(fields)

    # -- the child
    def _read(self, proc, run):
        try:
            for raw in proc.stdout:
                if run["stop"].is_set():
                    continue
                line = raw.decode("utf-8", "replace").rstrip()
                if line and not line.startswith("See '"):   # why it stopped; "See '... --help'" follows the reason
                    run["last"] = line[:300]
                found = URL_RE.search(line)
                if found:
                    self._set(url=found.group(0))
                if CONNECTED in line:
                    self._set(state="connected", error="")
                    if self.on_connected:
                        self.on_connected()
                elif " ERR " in line:
                    log.warning("tunnel: %s", line[:300])
        except (OSError, ValueError):   # the pipe was closed under it
            pass

    def _supervise(self, run, argv, token):
        env = dict(os.environ, HOME=self._home)
        env.pop("TUNNEL_TOKEN", None)
        if token:
            env["TUNNEL_TOKEN"] = token
        backoff = BACKOFF_FIRST
        while not run["stop"].is_set():
            started = time.time()
            try:
                proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as exc:
                self._set(state="error", url="",
                          error="cannot run cloudflared (%s); it is part of the coax image" % exc.strerror)
                log.error("tunnel: cannot run %s: %s", argv[0], exc)
                return   # nothing to retry until the setting changes
            run["proc"] = proc
            if run["stop"].is_set():   # stop() ran between the check and Popen
                self._kill(proc)
                return
            log.info("tunnel: cloudflared started (pid %d, %s mode)", proc.pid, "account" if token else "free")
            reader = threading.Thread(target=self._read, args=(proc, run), daemon=True, name="cloudflared-out")
            reader.start()
            code = proc.wait()
            try:   # anything it left behind holds the output pipe open
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            reader.join(5)
            proc.stdout.close()
            if run["stop"].is_set():
                return
            if time.time() - started >= STEADY:
                backoff = BACKOFF_FIRST
            last = run.pop("last", "")
            self._set(state="restarting", url="", error="cloudflared exited (%s)%s" % (code, ": " + last if last else ""))
            log.warning("tunnel: cloudflared exited with %s; restarting in %d s%s", code, backoff,
                        " (" + last + ")" if last else "")
            if run["stop"].wait(backoff):
                return
            backoff = min(backoff * 2, BACKOFF_MAX)
