"""coax entry point: python -m app.main

Loads /data/config.json, starts the stream hub and the provider scheduler, and serves HTTP on server.port.
The data directory defaults to /data; COAX_CONFIG overrides the config path for local tests only.
"""

import importlib
import logging
import os
import re
import signal
import sys
import threading
import time

from app import config as configmod
from app import server as servermod
from app import watch as watchmod
from app.engine import gpu

log = logging.getLogger("coax")


class _Redact(logging.Filter):
    """Masks provider usernames and passwords in every log record, whoever logged it."""

    def filter(self, record):
        from app.hub import _redact
        try:
            msg = record.getMessage()
            clean = _redact(msg)
            if clean != msg:
                record.msg, record.args = clean, None
            if record.exc_info:
                record.exc_text = _redact(logging.Formatter().formatException(record.exc_info))
                record.exc_info = None
        except Exception:  # noqa: BLE001 - logging must never raise
            pass
        return True


def setup_logging():
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    console.addFilter(_Redact())
    root.addHandler(console)
    servermod.LOG_BUFFER.setLevel(logging.INFO)
    servermod.LOG_BUFFER.addFilter(_Redact())
    root.addHandler(servermod.LOG_BUFFER)
    # The request handler logs each request at DEBUG; keep urllib3 chatter out of the UI log.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def app_version():
    from app import VERSION
    return VERSION


def start_hub(store):
    try:
        hub_module = importlib.import_module("app.hub")
        return hub_module.Hub(store.get)
    except Exception:  # noqa: BLE001 - the UI must still come up so the user can see the problem
        log.exception("stream hub failed to start; /stream will answer 503")
        return None


def start_dvr_sync(store, m3u_func=None, on_pushed=None):
    """Keep Channels DVR sources of added lineups in step with config changes and provider refreshes."""
    try:
        dvr = importlib.import_module("app.channels_dvr")
        return dvr.Syncer(store, m3u_func=m3u_func, on_pushed=on_pushed).register()
    except Exception:  # noqa: BLE001 - coax works without the DVR sync
        log.exception("Channels DVR sync failed to start")
        return None


def start_live_sync(store, dest, connector, prog_sync=None):
    """Keep one dest's (Jellyfin/Emby) live tuners in step with config changes and provider refreshes."""
    try:
        livetv = importlib.import_module("app.livetv")
        return livetv.LiveSyncer(store, dest, connector, prog_sync=prog_sync).register()
    except Exception:  # noqa: BLE001 - coax works without the live syncer; the Add button still provisions
        log.exception("%s live sync failed to start", dest)
        return None


def dvr_tuner_of(cfg, channel_id):
    """The tuner channel Channels DVR plays itself for its playlist channel "coax-<id>" or "coax-game-<n>", or ""."""
    from app import hub
    from app.guide import output
    m = re.fullmatch(r"coax-(game-)?(\d+)", channel_id)    # another source's ids are its own
    if not m:
        return ""
    ch = hub.channel_of(cfg, **({"uuid": "game-" + m[2]} if m[1] else {"id": m[2]}))
    return output.direct_tuner(cfg, ch) if ch else ""


def start_dvrmon(store, data_dir):
    """Watch Channels DVR activity, recordings and tuners for the Status page and keep the viewing history. It reads
    the current config on every call, so it follows the Channels DVR URL set or cleared in Settings."""
    try:
        dvr = importlib.import_module("app.channels_dvr")
        mon = importlib.import_module("app.dvrmon").Monitor(
            data_dir, lambda method, path: dvr._call(store.get(), method, path, timeout=5),
            enabled=lambda: bool(((store.get().get("channels_dvr") or {}).get("url") or "").strip()),
            source=lambda: ((store.get().get("channels_dvr") or {}).get("url") or "").strip(),
            tuner_of=lambda channel_id: dvr_tuner_of(store.get(), channel_id))
        mon.start()
        return mon
    except Exception:  # noqa: BLE001 - coax works without the DVR monitor
        log.exception("Channels DVR monitor failed to start")
        return None


def start_tv_groups(store):
    """Load remembered provider groups before the first sync, then track config edits."""
    try:
        from app.guide import output
        store.listeners.append(lambda _o, _n: output.remember_tv_groups(store))
        output.remember_tv_groups(store)
    except Exception:  # noqa: BLE001 - the live catalog still identifies current streams
        log.exception("could not load the last known TV groups")


def start_guide(store, prepare=lambda: None):
    """Keep the Guide page's Channels DVR and event indexes fresh, and its rows ready, in their own thread."""
    try:
        timer = importlib.import_module("app.guide.dvrguide").Timer(store, prepare=prepare)
        store.listeners.append(timer.on_config)
        return timer.start()
    except Exception:  # noqa: BLE001 - coax works without the Guide page
        log.exception("the guide index timer failed to start")
        return None


_SPORTS_STOP = threading.Event()


def start_sports(store, health=None, first=60, every=3600):
    """Refresh the sports index shortly after start, then hourly, in its own thread (never on a request), and plan
    the game channels after each refresh. Also after the intermediate cold-start publish (so imminent games get
    channels without waiting for the full build), and promptly on config changes (so a disabled stream leaves
    the game channels, and new team event groups seed their follows) without refreshing the index again."""
    holder = {}
    def run():
        wake = threading.Event()   # the config listener only wakes this thread: planning reads the index and
                                   # can rebuild lineup XMLTV, too much for a saver's thread
        holder["wake"] = wake
        def planned():
            channels.seed_follows(store)                  # never raises
            channels.plan(store.get(), health=health)     # never raises

        def between_reads(seconds):
            time.sleep(seconds)
            # A cold build can take minutes. Plan from the last published index during its pauses.
            if wake.is_set() and not _SPORTS_STOP.is_set():
                wake.clear()
                try:
                    planned()
                except Exception:  # noqa: BLE001 - a failed re-plan must not abort the index refresh
                    log.exception("sports pass failed")

        store.listeners.append(lambda _old, _new: wake.set())
        _SPORTS_STOP.wait(first)
        while not _SPORTS_STOP.is_set():
            try:    # the imports too: a pass that fails is logged and the next one tries again
                index = importlib.import_module("app.sports.index")
                channels = importlib.import_module("app.sports.channels")
                record = importlib.import_module("app.sports.record")
                index.refresh(store.get(), sleep=between_reads, on_publish=planned)
                record.expire(store)                          # never raises; the DVR syncer's passes do it too
                planned()
            except Exception:  # noqa: BLE001 - every exception in a background thread is caught (AGENTS.md)
                log.exception("sports pass failed")
            # A config save re-plans promptly; only the hourly timer refreshes the index. Saves arrive in
            # bursts (feed-health reorders, autosaves): coalesce briefly before planning.
            due = time.monotonic() + every   # a save must not restart the hour: hourly saves stopped every refresh
            while not _SPORTS_STOP.is_set() and wake.wait(max(0.0, due - time.monotonic())):
                wake.clear()
                time.sleep(0.25)
                wake.clear()
                try:
                    planned()
                except Exception:  # noqa: BLE001 - a failed re-plan retries at the next pass
                    log.exception("sports pass failed")
    try:
        thread = threading.Thread(target=run, name="sports-index", daemon=True)
        thread._wake_ref = holder
        thread.start()
        return thread
    except Exception:  # noqa: BLE001 - coax works without the sports index
        log.exception("the sports index timer failed to start")
        return None


def start_plex(store, plays):
    """The Plex facade. It always runs its watcher, which listens only while Settings has Plex switched on and the
    sidecar is claimed, so switching it on (or claiming the sidecar) needs no restart."""
    try:
        importlib.import_module("app.plexserver.control").ensure()   # the two tiny videos coax-plex needs
    except Exception:  # noqa: BLE001 - never stops coax
        log.exception("the Plex control videos were not made")
    try:
        plexserver = importlib.import_module("app.plexserver.server")
        service = plexserver.PlexService(store.get, store.data_dir, plays=plays)
    except Exception:  # noqa: BLE001 - coax works without Plex
        log.exception("the Plex server failed to start")
        return None
    try:
        library = importlib.import_module("app.plexserver.library")
        service.library = library.PlexLibrary(
            store.get, lambda: (store.get().get("server") or {}).get("base_url") or "",
            facts=service.facts.get, view_state=service.views, details=service.metadata)
    except Exception:  # noqa: BLE001 - the listener still answers, with 503 on the library routes
        log.exception("the Plex library failed to load")
    store.listeners.append(service.on_config)
    if service.settings().get("enabled"):
        service.refresh_library()   # builds the indexes in the Plex thread, not in the way of startup
    return service.start()


def set_data_dir(path):
    """Point every module that keeps files under /data at the directory holding config.json."""
    data_dir = os.path.dirname(os.path.abspath(path))
    configmod.DATA_DIR = data_dir
    try:
        guide = importlib.import_module("app.guide")
        guide.CACHE_DIR = os.path.join(data_dir, "cache")
    except Exception as exc:  # noqa: BLE001
        log.warning("guide package not available: %s", exc)


def start_scheduler(store, on_refresh=None):
    try:
        scheduler = importlib.import_module("app.providers.scheduler")
    except Exception as exc:  # noqa: BLE001
        log.warning("provider scheduler not available (%s); refresh only on demand", exc)
        return
    try:
        servermod.call_flexible(scheduler.start, store.get, on_refresh=on_refresh)
        log.info("provider scheduler started")
    except Exception:  # noqa: BLE001
        log.exception("provider scheduler failed to start")


RESUME_WAIT = 30


def resume_recordings(app):
    """Go on with the recordings a restart cut. In a thread: a network share that hangs must not hold up live TV."""
    def resume():
        try:
            root = app.recorders.store.root
            # A share that comes up after coax: wait for it, or what a restart cut stays "recording" for good.
            # Not for a root that is no folder (the default mount, /dev/null): recording is off.
            delay = RESUME_WAIT
            while not app.recorders.store.usable():
                if os.path.exists(root) and not os.path.isdir(root):
                    return
                if delay == RESUME_WAIT:
                    log.warning("waiting for the recordings folder before resuming recordings")
                time.sleep(delay)
                delay = min(delay * 2, 900)   # keep late mounts recoverable without frequent probes
            app.recorders.resume_all()
        except Exception:  # noqa: BLE001 - live TV works without recordings
            log.exception("could not go on with the recordings")
    threading.Thread(target=resume, name="resume-recordings", daemon=True).start()


def migrate_users(data_dir, cfg):
    """Before App, which reads sessions and devices into memory."""
    try:
        from app import auth
        if auth.migrate(data_dir, cfg["access"]["home_device_admin"], defer=True):
            log.info("users updated (any old account files are kept as .bak)")
    except Exception:  # noqa: BLE001 - live TV still starts; the next start finishes it with the same ids
        log.exception("could not move the accounts to the new form")


def reown_recordings(data_dir, store):
    """Move recording owners from names to user ids. In a thread, as resume_recordings: a share that hangs must not
    hold up live TV. store: the recorder's own, for its lock."""
    def run():
        try:
            from app import auth
            # Every start looks, quietly: the folder can be a share not mounted yet, or one mounted over recordings that
            # were already moved.
            if auth.reown_pending(data_dir, lambda mapping: bool(store.usable() and store.reown(mapping))):
                log.info("recording owners moved to user ids")
        except Exception:  # noqa: BLE001 - the next start tries again
            log.exception("could not move the recording owners")
    thread = threading.Thread(target=run, name="reown-recordings", daemon=True)
    thread.start()
    return thread


def main(argv=None):
    setup_logging()
    path = os.environ.get("COAX_CONFIG", configmod.DEFAULT_PATH)
    set_data_dir(path)
    store = configmod.ConfigStore(path)
    try:
        cfg = store.load()
    except (configmod.ConfigError, OSError) as exc:
        log.error("cannot load %s: %s", path, exc)
        return 2
    try:
        tzmod = importlib.import_module("app.tz")
        tzmod.apply(cfg)
        store.listeners.append(tzmod.on_change)
    except Exception:  # noqa: BLE001 - never block startup on the time zone
        log.exception("could not set the time zone")
    port = int(cfg["server"].get("port") or 7780)
    hub = start_hub(store)
    if hub is not None:
        hub.port = port
        hub._config()   # learns the line logins now, so logs are masked from the first provider refresh
        _hubmod = sys.modules.get("app.hub")
        if _hubmod is not None:   # re-learn log redaction secrets on every save (credential rotation)
            store.listeners.append(lambda _o, _n: _hubmod._learn_secrets(_n))
            from app import report
            store.listeners.append(report.remember)
        try:
            importlib.import_module("app.providers.xtream").BUSY_LINES[0] = hub.busy_lines
        except Exception:  # noqa: BLE001 - catalog calls then use the first line
            log.exception("could not tell the provider client which lines are streaming")
    migrate_users(store.data_dir, cfg)
    app = servermod.App(store, hub)
    reown_recordings(store.data_dir, app.recorders.store)
    start_tv_groups(store)
    # Where provider traffic leaves the house: the downloads read the store directly, and the prober's timer is
    # started here so a switch happens without a restart. Switched off, every request is direct as before.
    try:
        egressmod = importlib.import_module("app.egress")
        netmod = importlib.import_module("app.providers.net")
        netmod.EGRESS = store
        # A provider with a live stream keeps that stream's address: downloads follow it rather than re-deciding
        # from a config saved since the tune, so the provider is never seen from two addresses at once.
        if hub is not None:
            netmod.LIVE_EGRESS = hub.live_egress
        app.egress = egressmod.prober(store, hub)
        app.egress.start()
        # Said out loud on success, not only on failure: "is the egress path actually wired?" has to be answerable
        # from the startup log, which is how the AttributeError that sent every request direct was found.
        log.info("egress: %s, %d endpoint(s) configured, downloads follow a live stream's route",
                 "enabled" if (store.get().get("egress") or {}).get("enabled") else "present but switched off",
                 len((store.get().get("egress") or {}).get("endpoints") or []))
    except Exception:  # noqa: BLE001 - coax streams without any egress choice
        log.exception("egress endpoints failed to start; every request goes direct")
        app.egress = None
    try:
        app.health = importlib.import_module("app.feedhealth").FeedHealth(store, os.path.dirname(os.path.abspath(path)))
        if hub is not None:
            hub.health = app.health
    except Exception:  # noqa: BLE001 - coax streams without feed health
        log.exception("feed health failed to start")
    app.dvr = start_dvr_sync(store, app.lineup_m3u, app.drop_dvr_devices)
    app.dvrmon = start_dvrmon(store, os.path.dirname(os.path.abspath(path)))
    try:
        app.signals = importlib.import_module("app.tunersignal").start(
            store, hub.playing if hub else list, hub.signal_trouble if hub else None)
        if hub is not None:
            hub.signals = app.signals
    except Exception:  # noqa: BLE001 - coax streams without signal figures
        log.exception("the tuner signal reader failed to start")
    try:
        app.fcsync = importlib.import_module("app.fcsync").FcSync(store).register().start()
    except Exception:  # noqa: BLE001 - coax works without the FastChannels sync
        log.exception("FastChannels sync failed to start")
        app.fcsync = None
    def _guide_prepare():     # the browser is made in the timer's thread; livetv documents follow the same cadence
        try:
            app.browser.prepare()
        except Exception:     # noqa: BLE001 - a failed warm-up must not skip the livetv documents this tick
            log.exception("guide browser warm-up failed; preparing livetv guides anyway")
        try:
            importlib.import_module("app.guide.livetv").prepare_lineups(store.get(), app.browser, get_cfg=store.get)
        except Exception:     # noqa: BLE001 - livetv preparation failure stays this tick's problem only
            log.exception("livetv guide preparation failed")
    app.guide = start_guide(store, _guide_prepare)
    app.sports = start_sports(store, app.health)
    try:
        vod = importlib.import_module("app.vod")
        app.vod = vod.Library(store, os.path.dirname(os.path.abspath(path))).start()
        app.vod_plays = importlib.import_module("app.vodproxy").Plays(hub, store.get, title=app.vod.title)
    except Exception:  # noqa: BLE001 - live TV works without video on demand
        log.exception("video on demand failed to start")
    app.plex = start_plex(store, app.vod_plays) if configmod.plex_available() else None
    if app.plex is not None and app.vod_plays is not None:
        app.vod_plays.duration_of = app.plex.facts.seconds   # each title's bitrate sizes its read-ahead
    vod_lib = app.vod
    for dest, module, cls in (("jellyfin", "app.jellyfin", "Jellyfin"), ("emby", "app.emby", "Emby")):
        try:
            # The Channels DVR sync and these servers read episode lists from the same panel: never both at once.
            server = getattr(importlib.import_module(module), cls)(
                store, os.path.dirname(os.path.abspath(path)),
                busy=lambda pid: bool(vod_lib is not None and vod_lib.running.get(pid)))
            store.listeners.append(server.on_config)
            setattr(app, dest, server.start())
        except Exception:  # noqa: BLE001 - coax works without Jellyfin and Emby
            log.exception("%s on demand failed to start", cls)
            setattr(app, dest, None)
    # Settle one lineup's livetv programmes doc before its snapshot is taken (the same
    # settler the server's lazy syncer wires; see app.livetv.make_prog_sync). Guarded like
    # every other optional start here: a livetv import failure must never stop coax from
    # binding its HTTP listener — live sync then simply settles on later passes.
    try:
        _prog_sync = importlib.import_module("app.livetv").make_prog_sync(lambda: app.browser, store.get)
    except Exception:  # noqa: BLE001 - coax works without the settler
        log.exception("the live programmes settler could not be wired; live sync proceeds unsettled")
        _prog_sync = None
    app.jellyfin_live = start_live_sync(store, "jellyfin", app.jellyfin, prog_sync=_prog_sync) if app.jellyfin else None
    app.emby_live = start_live_sync(store, "emby", app.emby, prog_sync=_prog_sync) if app.emby else None
    try:
        importlib.import_module("app.snapshots").start(store)
    except Exception:  # noqa: BLE001 - backups are optional
        log.exception("config backup scheduler failed to start")
    threading.Thread(target=gpu.startup, args=(watchmod._ffmpeg(),), name="gpu-check", daemon=True).start()
    try:
        httpd = servermod.make_server(app, "", port)
    except OSError as exc:
        log.error("cannot listen on port %d: %s", port, exc)
        return 2
    # Only the process that owns the port knows which recordings are playing.
    try:
        importlib.import_module("app.cleanup").start(store, os.path.dirname(os.path.abspath(path)),
                                                    prune_recordings=app.recorders.prune)
    except Exception:  # noqa: BLE001 - cleanup is optional
        log.exception("cleanup scheduler failed to start")
    resume_recordings(app)   # not before the port is coax's: another coax may be running, recording the same
    try:   # Plex and other apps find each lineup as an HDHomeRun tuner on the LAN
        importlib.import_module("app.hdhr").start(store)
    except Exception:  # noqa: BLE001 - live TV works without discovery
        log.exception("HDHomeRun discovery failed to start")
    try:   # Kodi and other LAN apps find coax as _coax._tcp.local (mDNS)
        importlib.import_module("app.mdns").start(store, app.identity["id"])
    except Exception:  # noqa: BLE001 - live TV works without discovery
        log.exception("mDNS discovery failed to start")
    try:   # the Cloudflare Tunnel port: every request there must sign in. The main port serves without it
        tunnel = servermod.make_server(app, "127.0.0.1", servermod.TUNNEL_PORT, tunnel=True)  # cloudflared runs beside coax
        threading.Thread(target=tunnel.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True,
                         name="tunnel-port").start()
    except OSError as exc:
        tunnel = None   # cloudflared must never point at a port coax does not hold: no tunnel at all
        log.error("cannot listen on the tunnel port %d: %s; remote access through the tunnel is off",
                  servermod.TUNNEL_PORT, exc)
    try:
        if tunnel is not None:
            app.tunnel = importlib.import_module("app.tunnel").Tunnel(store)
            store.listeners.append(app.tunnel.on_config)
            app.tunnel.apply()
    except Exception:  # noqa: BLE001 - coax works without remote access
        log.exception("Cloudflare Tunnel failed to start")
        app.tunnel = None

    try:   # the same app over TLS for the home network, while Settings > Access has a secure address
        app.home_https = importlib.import_module("app.homehttps").HomeHTTPS(
            store, lambda context: servermod.make_server(app, "", servermod.HTTPS_PORT, tls=context), servermod.HTTPS_PORT)
        store.listeners.append(app.home_https.on_config)
        app.home_https.start()
    except Exception:  # noqa: BLE001 - the plain port works without it
        log.exception("the secure address at home failed to start")
        app.home_https = None

    stopping = threading.Event()

    def stop(signum, _frame):
        if stopping.is_set():
            return
        stopping.set()
        log.info("signal %d received, shutting down", signum)
        # shutdown() blocks until serve_forever returns, so call it from another thread.
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    start_scheduler(store, app.on_refresh)
    log.info("coax %s listening on port %d (config %s)", app_version(), port, path)
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        app.recorders.close()
        if app.tunnel is not None:
            app.tunnel.stop()
        if app.home_https is not None:
            app.home_https.stop()
        if app.fcsync is not None:
            app.fcsync.stop(timeout=30)   # bounded join: a mid-pass thread still finishes its save
        if app.guide is not None:
            app.guide.stop()
        if app.plex is not None:
            app.plex.stop()
        for server in (app.jellyfin, app.emby):
            if server is not None:
                server.stop()
        for live in (app.jellyfin_live, app.emby_live):
            if live is not None:
                live.stop()
        try:
            scheduler = sys.modules.get("app.providers.scheduler")
            if scheduler is not None and callable(getattr(scheduler, "stop", None)):
                scheduler.stop(2)
        except Exception:  # noqa: BLE001
            log.exception("error stopping the scheduler")
        _SPORTS_STOP.set()
        _ref = getattr(app.sports, "_wake_ref", None)
        _wake = _ref.get("wake") if isinstance(_ref, dict) else _ref
        if _wake is not None:
            _wake.set()
        for _mod_name in ("app.snapshots", "app.cleanup"):
            try:
                _mod = sys.modules.get(_mod_name)
                if _mod is not None and callable(getattr(_mod, "stop", None)):
                    _mod.stop()
            except Exception:  # noqa: BLE001
                log.exception("error stopping %s", _mod_name)
        if app.dvrmon is not None:
            try:
                app.dvrmon.stop()
            except Exception:  # noqa: BLE001
                log.exception("error stopping the DVR monitor")
        if app.signals is not None:
            try:
                app.signals.stop()
            except Exception:  # noqa: BLE001
                log.exception("error stopping the tuner signal reader")
        if hub is not None:
            for name in ("shutdown", "close", "stop"):
                func = getattr(hub, name, None)
                if callable(func):
                    try:
                        func()
                    except Exception:  # noqa: BLE001
                        log.exception("error stopping the hub")
                    break
        log.info("coax stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
