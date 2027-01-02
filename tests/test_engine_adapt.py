"""Tests for the coax adaptation of the stream engines (app/engine/).

The engines are scripts that start streaming as soon as they run, so the tests
never import them. They compile both files, then pull the small coax-specific
helpers (load_settings, iapi, feeds) out of the source with ast and run them
against temp config files and a fake internal API on 127.0.0.1.
"""
import ast
import json
import os
import py_compile
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
import types
import time
import unittest
from unittest import mock
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app.engine import provider_error
from app.engine.inputclock import InputClock

ENGINE_DIR = Path(__file__).resolve().parent.parent / "app" / "engine"
ENGINES = ("hlsloop", "tsloop")


def engine_source(name):
    return (ENGINE_DIR / (name + ".py")).read_text()


def extract(name, wanted, namespace):
    """Exec the named top-level functions/assignments of an engine into namespace."""
    tree = ast.parse(engine_source(name))
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            nodes.append(node)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in wanted for t in node.targets):
            nodes.append(node)
    found = {n.name if isinstance(n, ast.FunctionDef) else n.targets[0].id for n in nodes}
    missing = set(wanted) - found
    if missing:
        raise AssertionError("%s.py is missing %s" % (name, sorted(missing)))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), name + ".py", "exec"), namespace)
    return namespace


def base_namespace():
    import requests
    return {"AV1": set(), "os": os, "json": json, "re": re, "up": urllib.parse, "requests": requests}


class QuickServer(ThreadingHTTPServer):
    # HTTPServer.server_bind calls socket.getfqdn(), which can block for 30+ seconds
    # on hosts with slow reverse DNS. The fake server does not need a server name.
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class FakeCoax:
    """Fake coax internal API: /internal/channels/<id>[/streams]."""

    def __init__(self, channels):
        self.channels = channels
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.requests.append((self.path, dict(self.headers)))
                m = re.fullmatch(r"/internal/channels/(\d+)(/streams)?", self.path)
                ch = fake.channels.get(int(m.group(1))) if m else None
                if ch is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps([{"url": u} for u in ch["streams"]] if m.group(2) else {"uuid": ch["uuid"]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = QuickServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class CompileTest(unittest.TestCase):
    def test_engines_compile(self):
        for name in ENGINES:
            with self.subTest(engine=name), tempfile.TemporaryDirectory() as d:
                py_compile.compile(str(ENGINE_DIR / (name + ".py")), cfile=os.path.join(d, "x.pyc"), doraise=True)

    def test_no_dispatcharr_settings_or_api_left(self):
        for name in ENGINES:
            src = engine_source(name)
            with self.subTest(engine=name):
                for gone in ("DISPATCHARR_API_KEY", "DISPATCHARR_URL", "DISPATCHARR_PORT", "dapi(", "X-API-Key",
                             "/api/channels/channels", "END OF SETTINGS", "Dispatcharr restart"):
                    self.assertNotIn(gone, src)
                self.assertIn("[%s stream] " % name, src)
                self.assertIn('iapi("/internal/channels/%d/streams" % int(chid))', src)
                self.assertIn('iapi("/internal/channels/%d" % int(chid))["uuid"]', src)


class LoadSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "config.json")
        old = os.environ.get("COAX_CONFIG")
        self.addCleanup(lambda: os.environ.__setitem__("COAX_CONFIG", old) if old is not None else os.environ.pop("COAX_CONFIG", None))
        old_port = os.environ.pop("COAX_PORT", None)
        self.addCleanup(lambda: os.environ.__setitem__("COAX_PORT", old_port) if old_port is not None else os.environ.pop("COAX_PORT", None))

    def write(self, data):
        with open(self.path, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def load(self, name, path=None):
        return extract(name, {"load_settings"}, base_namespace())["load_settings"](path)

    def test_reads_config_from_coax_config_env(self):
        self.write({"server": {"port": 7999}, "channels_dvr": {"url": "http://192.168.1.50:8089"}, "transcode": "1080p60",
                    "transcode_dolby": True, "audio_language": "spa"})
        os.environ["COAX_CONFIG"] = self.path
        for name in ENGINES:
            with self.subTest(engine=name):
                self.assertEqual(self.load(name), ("http://192.168.1.50:8089", "1080p60", 7999, True, "spa"))

    def test_channels_dvr_switched_off_reads_as_no_dvr(self):
        # No recording extension and no viewer poll: the same path as a config without a DVR URL.
        self.write({"channels_dvr": {"url": "http://192.168.1.50:8089", "enabled": False}})
        for name in ENGINES:
            with self.subTest(engine=name):
                self.assertEqual(self.load(name, self.path)[0], "")

    def test_safe_defaults(self):
        cases = {
            "missing file": None,
            "not json": "{not json",
            "not an object": "[1, 2]",
            "empty object": {},
            "wrong types": {"server": {"port": "abc"}, "channels_dvr": {"url": 5}, "transcode": None},
            "wrong containers": {"server": 7780, "channels_dvr": "http://x", "transcode": 3},
            "dolby not a boolean": {"transcode_dolby": "yes"},
            "port out of range": {"server": {"port": 70000}},
        }
        for name in ENGINES:
            for label, data in cases.items():
                with self.subTest(engine=name, case=label):
                    if os.path.exists(self.path):
                        os.remove(self.path)
                    if data is not None:
                        self.write(data)
                    os.environ["COAX_CONFIG"] = self.path
                    self.assertEqual(self.load(name), ("", "off", 7780, False, ""))

    def test_port_as_string_number(self):
        self.write({"server": {"port": "8123"}})
        for name in ENGINES:
            with self.subTest(engine=name):
                self.assertEqual(self.load(name, self.path), ("", "off", 8123, False, ""))

    def test_coax_transcode_env_overrides_the_global_preset(self):
        # A provider with "Transcode on input" while the global setting is off: the hub spawns the engine
        # with COAX_TRANSCODE set to the preset to use for that provider's streams.
        self.write({"transcode": "off"})
        old = os.environ.get("COAX_TRANSCODE")
        self.addCleanup(lambda: os.environ.__setitem__("COAX_TRANSCODE", old) if old is not None else os.environ.pop("COAX_TRANSCODE", None))
        for name in ENGINES:
            for env, want in (("1080p60", "1080p60"), ("720p30", "720p30"), ("off", "off"), ("bogus", "off"), ("", "off")):
                with self.subTest(engine=name, env=env):
                    os.environ["COAX_TRANSCODE"] = env
                    self.assertEqual(self.load(name, self.path)[1], want)
            with self.subTest(engine=name, env="unset"):
                os.environ.pop("COAX_TRANSCODE", None)
                self.assertEqual(self.load(name, self.path)[1], "off")

    def test_coax_port_env_overrides_config(self):
        self.write({"server": {"port": 7999}})
        for name in ENGINES:
            for env, want in (("8124", 8124), ("", 7999), ("abc", 7999), ("-5", 7999)):
                with self.subTest(engine=name, env=env):
                    os.environ["COAX_PORT"] = env
                    self.assertEqual(self.load(name, self.path), ("", "off", want, False, ""))


class EngineFilesTest(unittest.TestCase):
    def test_job_files_live_in_data_cache(self):
        for name in ENGINES:
            with self.subTest(engine=name):
                src = engine_source(name)
                self.assertIn('os.makedirs("/data/cache", exist_ok=True)', src)
                self.assertIn('JF += "/%s-jobs-%%s.json" %% chid' % name, src)
                self.assertNotIn('("/data" if', src)

    def test_both_engines_share_the_record_of_extended_recordings(self):
        # After a switch to the other engine, the job's original Duration comes from whichever engine saw it first,
        # so an extended job is not extended again. Files written before the change are the same files.
        for name in ENGINES:
            with self.subTest(engine=name):
                self.assertIn("og = dict(jobs_load(os.path.dirname(JF)), **(og or {}))", engine_source(name))
                logged = []
                ns = extract(name, {"jobs_load"}, dict(base_namespace(), log=logged.append))
                with tempfile.TemporaryDirectory() as d:
                    self.assertEqual(ns["jobs_load"](d), {})
                    self.assertEqual(logged, [], "no file yet is a first run, not a problem")
                    with open(os.path.join(d, "tsloop-jobs-7.json"), "w") as f:
                        json.dump({"j1": [3600, 100.0], "j2": [1800, 50.0], "bad": [1], "j4": [60, "x"]}, f)
                    self.assertEqual(ns["jobs_load"](d), {"j1": [3600, 100.0], "j2": [1800, 50.0]})
                    with open(os.path.join(d, "hlsloop-jobs-7.json"), "w") as f:
                        json.dump({"j1": [3700, 200.0], "j2": [1700, 40.0], "j3": [900, 10.0]}, f)
                    self.assertEqual(ns["jobs_load"](d),
                                     {"j1": [3600, 100.0], "j2": [1700, 40.0], "j3": [900, 10.0]})
                    with open(os.path.join(d, "tsloop-jobs-7.json"), "w") as f:
                        f.write("{broken")
                    self.assertEqual(ns["jobs_load"](d), {"j1": [3700, 200.0], "j2": [1700, 40.0], "j3": [900, 10.0]})
                    self.assertEqual(len(logged), 1)
                    self.assertIn("tsloop", logged[0])
                    self.assertNotRegex(logged[0], r"extended by \d+s|offline placeholder|failed|stream error")
                    with open(os.path.join(d, "hlsloop-jobs-8.json"), "w") as f:      # a shared stream of another channel
                        json.dump({"j3": [600, 5.0]}, f)
                    self.assertEqual(ns["jobs_load"](d)["j3"], [600, 5.0])

    def test_state_file_takes_session_suffix(self):
        for name in ENGINES:
            with self.subTest(engine=name):
                self.assertIn('re.sub("[^0-9~]", "", os.environ.get("COAX_SESSION", ""))', engine_source(name))


class InputClockTest(unittest.TestCase):
    def test_reserve_needs_output_and_initial_fill_and_follows_handoff(self):
        records = []
        clock = InputClock(records.append)
        first = types.SimpleNamespace(source_revision=0)
        clock.reserve(1, 10, 0)
        clock.sent(first)
        clock.reserve(2, 0, 0)
        clock.report_reserve()
        self.assertEqual(records, [])
        clock.reserve(3, 0.1, 2.5)
        clock.report_reserve()
        clock.reserve(4, 0, 0)
        clock.switch()
        clock.report_reserve()
        clock.sent(first)
        clock.reserve(5, 0, 0)
        clock.report_reserve()
        clock.sent(types.SimpleNamespace(source_revision=1))
        clock.reserve(6, 1, -1)
        clock.report_reserve()
        self.assertEqual(records, ["@reserve 0 3.000000 2.600", "@handoff 1",
                                   "@output 1", "@reserve 1 6.000000 1.000"])

    def test_writer_low_water_reported_only_by_heartbeat(self):
        for name in ENGINES:
            with self.subTest(engine=name):
                records = []
                clock = InputClock(records.append)
                clock.sent(types.SimpleNamespace(source_revision=0))
                ns = dict(INPUT=clock, ns=1, SEGSTORE=False, reserve=mock.Mock(), dep=10,
                          hc={}, save=mock.Mock(), run=True)
                ns["time"] = types.SimpleNamespace(sleep=lambda _: ns.update(run=False))
                beat = extract(name, {"beat"}, ns)["beat"]
                tree = ast.parse(engine_source(name))
                writer = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "writer")
                loop = next(n for n in writer.body if isinstance(n, ast.While))
                branch = next(n for n in loop.body[0].body if "INPUT.reserve(" in ast.unparse(n))
                observe = compile(ast.Module(body=[branch], type_ignores=[]), name, "exec")

                def sample(now, queued, lead):
                    ns.update(now=now, qs=queued, it=True if queued else None, lead=lead)
                    exec(observe, ns)

                sample(10, 8, 2)
                sample(10.25, 7, 2.25)
                sample(10.5, 12, 2)
                self.assertEqual(records, [])
                beat()
                self.assertEqual(records, ["@reserve 0 10.250000 9.250"])
                ns["run"] = True
                sample(18, 0, 0.4)
                sample(18.4, 0, 0)
                sample(18.6, 12, 0)
                beat()
                self.assertEqual(records[1:], ["@reserve 0 18.400000 0.000"])
                if name == "hlsloop":
                    ns.update(SEGSTORE=True, run=True)
                    sample(20, 8, 2)
                    beat()
                    self.assertEqual(len(records), 2)

    def test_input_clock_at_queue_cap_and_video_acceptance(self):
        # Run the fetch loop branches in a one-iteration loop so skipped
        # segments and a disconnect during backpressure can use continue.
        def run(nodes, ns):
            tree = ast.parse("for _ in (0,): pass")
            tree.body[0].body = nodes
            exec(compile(tree, name + ".py", "exec"), ns)

        for name in ENGINES:
            with self.subTest(engine=name):
                tree = ast.parse(engine_source(name))
                guards = {ast.unparse(n.test): n for n in ast.walk(tree) if isinstance(n, ast.If)}
                records = []
                clock = InputClock(records.append)
                clock.accepted(1, 4, 10)
                records.clear()
                ns = dict(INPUT=clock, Qs=[60], QMAX=60, warned={60}, run=True,
                          gone=lambda: True, mono=lambda: 20, log=mock.Mock())
                cap = guards["Qs[0] > QMAX"]
                run([cap], ns)
                self.assertEqual(clock.previous, 1)
                ns["Qs"] = [61]
                run([cap], ns)
                self.assertIsNone(clock.previous)
                ns["Qs"] = [8]
                if name == "hlsloop":
                    body = next(n.body for n in ast.walk(tree) if isinstance(n, ast.For)
                                and ast.unparse(n.iter) == "enumerate(new)")
                    start = body.index(guards["o is None"])
                    end = next(i for i, n in enumerate(body) if ast.unparse(n).startswith("fmtnote("))
                    branch = body[start:end]
                    ns.update(o=None, n=1, bad=set(), seen=[], q={"p": "part", "d": 4, "x": False},
                              adapt=mock.Mock(), store_fetched=mock.Mock(), store_hold=mock.Mock(),
                              cur="a", d=b"video", cushlim=lambda: 4, enq=mock.Mock(), p0=0)
                else:
                    branch = [guards["adv > 0"]]
                    ns.update(adv=0, STALL=4, media=0, stalled=False, cur="a", fbad={})
                run(branch, ns)
                self.assertIsNone(clock.previous)
                ns.update(o=0, adv=1)
                run(branch, ns)
                self.assertEqual(clock.previous, 20)
                self.assertEqual(records, [])
                ns["mono"] = lambda: 26
                run(branch, ns)
                self.assertEqual(records, ["@input 0 2 20.000000 26.000000 8.000"])


class DrmKeyTest(unittest.TestCase):
    def test_only_clear_aes128_is_playable(self):
        drm = extract("hlsloop", {"drm"}, base_namespace())["drm"]
        self.assertFalse(drm(None))
        self.assertFalse(drm(("AES-128", "k", None, "")))
        self.assertFalse(drm(("AES-128", "k", None, "identity")))
        self.assertTrue(drm(("SAMPLE-AES", "skd://x", None, "com.apple.streamingkeydelivery")))
        self.assertTrue(drm(("SAMPLE-AES-CTR", "data:x", None, "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed")))
        self.assertTrue(drm(("AES-128", "skd://x", None, "com.apple.streamingkeydelivery")))

    def test_adjacent_key_lines_are_alternatives(self):
        ns = extract("hlsloop", {"drm", "keypick"}, base_namespace())
        pick = ns["keypick"]
        clear, fp = ("AES-128", "k", None, ""), ("SAMPLE-AES", "skd://x", None, "com.apple.streamingkeydelivery")
        self.assertEqual(pick(clear, fp, True), clear)       # clear then FairPlay: the clear key plays
        self.assertEqual(pick(fp, clear, True), clear)       # FairPlay then clear: the clear key plays
        self.assertEqual(pick(clear, fp, False), fp)         # not adjacent: the key changed for later segments
        self.assertEqual(pick(None, fp, True), fp)           # METHOD=NONE is no alternative
        self.assertEqual(pick(fp, None, False), None)
        sample = ("SAMPLE-AES", "k2", None, "")
        self.assertEqual(pick(clear, sample, True), sample)   # same (identity) format: the later line replaces it
        self.assertEqual(pick(("AES-128", "k", None, "identity"), sample, True), sample)

    def test_drm_rest_lapses_and_every_handoff_skips_drm_streams(self):
        src = engine_source("hlsloop")
        self.assertIn("fl = not_drm(fl or feeds(), cur, drms())", src)
        self.assertIn('"drm": {u: round(mono() - t, 1) for u, t in list(DRMS.items())}', src)   # saved for a restart
        self.assertIn('for u, a in (j.get("drm") or {}).items():', src)                         # and read back
        clock = [1000.0]
        ns = extract("hlsloop", {"DRMS", "DRM_REST", "drms"}, dict(base_namespace(), mono=lambda: clock[0]))
        ns["DRMS"]["a"] = 1000.0
        self.assertEqual(ns["drms"](), {"a"})
        clock[0] += ns["DRM_REST"]
        self.assertEqual(ns["drms"](), set())                    # may be tried again: a provider can drop DRM

    def test_a_playlist_is_drm_when_most_segments_are(self):
        ns = extract("hlsloop", {"drm", "drm_key"}, base_namespace())
        clear, fp = ("AES-128", "k", None, ""), ("SAMPLE-AES", "skd://x", None, "com.apple.streamingkeydelivery")
        seg = lambda k: {"k": k}  # noqa: E731
        self.assertEqual(ns["drm_key"]([seg(fp)] * 6), fp)
        self.assertEqual(ns["drm_key"]([seg(None)] + [seg(fp)] * 5), fp)          # a clear ad insert in a DRM channel
        self.assertIsNone(ns["drm_key"]([seg(None)] * 4 + [seg(fp)] * 2))         # a short DRM stretch in a clear feed
        self.assertIsNone(ns["drm_key"]([seg(fp)] * 3 + [seg(None)] * 3))         # exactly half: not DRM
        self.assertEqual(ns["drm_key"]([seg(fp)] * 4 + [seg(None)] * 3), fp)
        self.assertIsNone(ns["drm_key"]([seg(clear)] * 6))
        self.assertIsNone(ns["drm_key"]([]))

    def test_failover_leaves_out_streams_found_drm(self):
        f = extract("hlsloop", {"not_drm"}, base_namespace())["not_drm"]
        self.assertEqual(f(["a", "b", "c"], "a", {"b"}), ["a", "c"])
        self.assertEqual(f(["b", "a"], "b", {"a", "b"}), ["b"])                 # all DRM: only the playing one
        self.assertEqual(f([], "b", {"b"}), ["b"])                               # never empty

    def test_a_slow_live_empty_probe_is_bounded_by_the_clock(self):
        # Five tries of a slow bridge would eat the playing backup's reserve (failback probes in the fetch loop).
        clock, reads = [0.0], []

        def grab(*_a):
            reads.append(1)
            clock[0] += 4.0
            return b"#EXTM3U\n"

        ns = {"BZ": [0], "PR": [0.0], "BUSY": (), "mono": lambda: clock[0], "grab": grab,
              "time": type("T", (), {"sleep": staticmethod(lambda s: None)}),
              "s": type("S", (), {"get": lambda self, *a, **k: None})()}
        self.assertFalse(extract("hlsloop", {"probe"}, ns)["probe"]("u"))
        self.assertEqual(len(reads), 3)

    def _handoff_ns(self, probe_result):
        """handoff() extracted with its globals stubbed: cur is the playing backup."""
        import hashlib
        clock = [1000.0]
        probes = []

        def probe(u, socks=None):
            probes.append(u)
            return probe_result.get(u, False)

        class FakeList(list):
            def clear(self):
                list.clear(self)

        ns = base_namespace()
        ns.update({
            "hashlib": hashlib, "mono": lambda: clock[0], "PXE": [-1e9], "PR": [0.0],
            "ROUTES": {}, "RT": [""], "BZ": [0], "BZN": {}, "fbad": {},
            "cur": "backup", "media": None, "last": 1, "lag": None, "pend": False,
            "rseen": None, "bad": FakeList(), "gap": None, "fst": 900.0, "lsw": 900.0,
            "ost": 900.0, "plost": False, "stalled": False, "got": clock[0],
            "lpr": -1e9, "seen": FakeList(), "dq": FakeList(), "rq": FakeList(),
            "log": lambda *_a: None, "inc": lambda *_a: None, "save": lambda: None,
            "drms": lambda: set(), "probe": probe, "s": type("S", (), {"proxies": {}})(),
            "probes": probes,
        })
        ns["INPUT"] = InputClock(ns["log"])
        ns["INPUT"].accepted(clock[0], threshold=1, queued=0)
        extract("hlsloop", {"ref", "not_drm", "mark", "handoff"}, ns)
        return ns, probes

    def test_a_restarted_engine_goes_on_inside_a_segment_only_where_it_can(self):
        ts, fmp4 = b"G" * 1880, b"\0\0\0\x18styp" * 235
        marks = type("Marks", (), {"marked": staticmethod(lambda _n, at: at)})      # the segment has no marks of ads
        for transcode, data, part, n, want in (
                (False, ts, [7, 1000], 7, 940), (True, ts, [7, 1000], 7, 940),      # at a packet, with EXT-X-MAP or not
                (True, fmp4, [7, 1000], 7, 0), (False, fmp4, [7, 1000], 7, None),   # again, or the rest left out: never back
                (False, ts, [7, 1880], 7, 0), (True, fmp4, [7, 1880], 7, 0), (False, fmp4, [7, 1880], 7, None),     # all of it sent
                (False, fmp4, None, 7, 0),
                (False, ts, [7, 1000], 8, 0), (False, fmp4, [7, 1000], 8, 0)):      # it left the playlist meanwhile
            ns = extract("hlsloop", {"rejoin"}, {"TRANSCODE": transcode, "rpart": part, "ads": lambda: marks})
            self.assertEqual(ns["rejoin"](data, n), want, (transcode, data[:1], part, n))
            self.assertIsNone(ns["rpart"])
            self.assertEqual(ns["rejoin"](ts, 7), 0)       # a later segment of that number is another one

    def test_failback_handoff_does_not_mark_the_healthy_backup(self):
        # Failback leaves a cleanly playing backup to return to the preferred feed: the
        # backup is not a failure, so it keeps no cooldown, and the already-probed
        # preferred feed is taken without probing it again inside handoff.
        src = engine_source("hlsloop")
        self.assertIn("failback=True, take=src", src)
        ns, probes = self._handoff_ns({"preferred": True})
        ns["handoff"]("preferred stream recovered", fl=["preferred", "backup"],
                      failback=True, take="preferred")
        self.assertEqual(ns["cur"], "preferred")
        self.assertEqual(ns["INPUT"].revision, 1)
        self.assertEqual(ns["INPUT"].sequence, 0)
        self.assertIsNone(ns["INPUT"].previous)
        self.assertEqual(probes, [])                       # take: no second probe here
        self.assertNotIn("backup", ns["fbad"])               # the backup was not marked
        # The main-loop gate reads feeds() first and only fails back to a feed coax still lists.
        self.assertIn("src not in fb_feeds", engine_source("hlsloop"))

    def test_no_failback_probe_on_the_line_the_backup_plays_on(self):
        import re
        import urllib.parse
        same = extract("hlsloop", {"same_line", "XC"}, {"re": re, "up": urllib.parse, "os": os})["same_line"]
        with mock.patch.dict(os.environ, COAX_FASTCHANNELS="1"):
            self.assertFalse(same("http://fc/play/news/1.m3u8", "http://fc/play/news/2.m3u8"))
        self.assertTrue(same("http://p/joe/pw/1", "http://p/joe/pw/2.ts?x=1"))
        self.assertTrue(same("http://p/joe/pw/1.m3u8", "http://p/live/joe/pw/2.m3u8"))
        self.assertFalse(same("http://p/joe/pw/1", "http://p/joe/other/2"))
        self.assertFalse(same("http://p/pub/news/a.m3u8", "http://p/pub/news/b.m3u8"))
        self.assertTrue(same("http://p.example:8080/live/joe/pw/1.m3u8", "http://p.example:8080/live/joe/pw/2.m3u8"))
        self.assertTrue(same("http://p.example:8080/live/joe/pw/1.m3u8", "http://p.example:8080/hls/joe/pw/2/x.m3u8"))
        for other in ("http://p.example:8080/live/ann/pw/2.m3u8", "http://q.example:8080/live/joe/pw/2.m3u8",
                      "http://fc.example:5523/play/2.m3u8", "http://192.168.1.50:5004/auto/v2.1"):
            self.assertFalse(same("http://p.example:8080/live/joe/pw/1.m3u8", other), other)
            self.assertFalse(same(other, "http://p.example:8080/live/joe/pw/1.m3u8"), other)
        self.assertIn("not same_line(src, cur)", engine_source("hlsloop"))

    def test_failure_handoff_still_marks_the_feed_left(self):
        ns, probes = self._handoff_ns({"preferred": True})
        ns["rpart"] = [7, 1880]
        ns["handoff"]("feed unreachable", fl=["backup", "preferred"])
        self.assertIsNone(ns["rpart"])     # the old stream's: a segment 7 of this one is whole
        self.assertEqual(ns["cur"], "preferred")
        self.assertEqual(ns["INPUT"].revision, 1)
        self.assertEqual(ns["INPUT"].sequence, 0)
        self.assertIsNone(ns["INPUT"].previous)
        self.assertEqual(probes, ["preferred"])
        self.assertIn("backup", ns["fbad"])                  # a real failure is still charged

    def test_handoff_with_an_ineligible_take_stays_on_the_playing_stream(self):
        # Failback named src, but handoff's own filtering (DRM) removed it: stay put and
        # probe nothing, instead of switching the healthy backup to some third feed.
        ns, probes = self._handoff_ns({"third": True})
        ns["drms"] = lambda: {"preferred"}
        ns["handoff"]("preferred stream recovered", fl=["preferred", "backup", "third"],
                      failback=True, take="preferred")
        self.assertEqual(ns["cur"], "backup")
        self.assertEqual(ns["INPUT"].revision, 0)
        self.assertEqual(ns["INPUT"].previous, ns["mono"]())
        self.assertEqual(probes, [])
        self.assertNotIn("backup", ns["fbad"])


class InternalApiTest(unittest.TestCase):
    CH = {7: {"uuid": "8c2b0d0e-1111-2222-3333-444455556666",
              "streams": ["http://prov:80/live/u1/p1/100.ts", "http://prov:80/live/u1/p1/200.ts",
                          "http://other:80/live/u9/p9/300.ts", "http://m3u.example/x.m3u8"]}}

    def namespace(self, name, port, src, chid):
        ns = base_namespace()
        ns.update({"COAX_PORT": port, "src": src, "chid": chid, "logged": []})
        ns["log"] = ns["logged"].append
        wanted = {"IAPI", "iapi", "XC", "feeds"}
        if name == "hlsloop":
            wanted |= {"HSX", "hsu", "DRMS"}
        return extract(name, wanted, ns)

    def test_iapi_reads_streams_and_uuid_without_key(self):
        with FakeCoax(self.CH) as fake:
            for name in ENGINES:
                with self.subTest(engine=name):
                    ns = self.namespace(name, fake.port, "http://prov:80/live/u1/p1/100.ts", "7")
                    self.assertEqual(ns["IAPI"], "http://127.0.0.1:%d" % fake.port)
                    self.assertEqual(ns["iapi"]("/internal/channels/7")["uuid"], self.CH[7]["uuid"])
                    self.assertEqual([x["url"] for x in ns["iapi"]("/internal/channels/7/streams")], self.CH[7]["streams"])
            for path, headers in fake.requests:
                self.assertNotIn("X-API-Key", headers)
                self.assertEqual(headers.get("Accept"), "application/json")

    def test_iapi_raises_on_http_error(self):
        import requests
        with FakeCoax(self.CH) as fake:
            for name in ENGINES:
                with self.subTest(engine=name):
                    ns = self.namespace(name, fake.port, "x", "8")
                    with self.assertRaises(requests.HTTPError):
                        ns["iapi"]("/internal/channels/8")

    def test_feeds_builds_backup_list(self):
        src = "http://prov:80/live/u1/p1/100.ts"
        with FakeCoax(self.CH) as fake:
            for name in ENGINES:
                with self.subTest(engine=name):
                    ns_src = ns_hsu(name, src)
                    ns = self.namespace(name, fake.port, ns_src, "7")
                    got = ns["feeds"]()
                    ext = ".m3u8" if name == "hlsloop" else ".ts"
                    self.assertEqual(got, [ns_src, "http://prov:80/live/u1/p1/200" + ext,
                                           "http://other:80/live/u9/p9/300" + ext, "http://m3u.example/x.m3u8"])
                    self.assertEqual(ns["logged"], [])

    def test_feeds_rewrites_same_host_credentials(self):
        # Backups on the playing stream's host get its line's credentials (kept from the original engine).
        ch = {3: {"uuid": "u", "streams": ["http://prov:80/live/other/pw/200.ts", "http://far:80/live/other/pw/300.ts"]}}
        src = "http://prov:80/live/u1/p1/100.ts"
        with FakeCoax(ch) as fake:
            for name in ENGINES:
                with self.subTest(engine=name):
                    ns = self.namespace(name, fake.port, ns_hsu(name, src), "3")
                    ext = ".m3u8" if name == "hlsloop" else ".ts"
                    self.assertEqual(ns["feeds"]()[1:], ["http://prov:80/live/u1/p1/200" + ext,
                                                         "http://far:80/live/other/pw/300" + ext])

    def test_a_tuned_stream_found_drm_comes_back_only_when_coax_lists_it(self):
        # coax moved it to a DRM bridge: a failback would leave the bridge for the DRM again.
        src, bridge = "http://fc/plain.m3u8", "http://bridge/a.m3u8"
        with FakeCoax({3: {"uuid": "u", "streams": [bridge]}, 4: {"uuid": "v", "streams": [bridge, src]}}) as fake:
            for chid, drm, want in (("3", {}, [bridge, src]), ("3", {src: -9999.0}, [bridge]), ("4", {src: -9999.0}, [bridge, src])):
                ns = self.namespace("hlsloop", fake.port, src, chid)
                ns["cur"] = bridge
                ns["DRMS"].update(drm)
                self.assertEqual(ns["feeds"](), want)

    def test_feeds_falls_back_to_src_and_logs(self):
        with FakeCoax(self.CH) as fake:
            for name in ENGINES:
                with self.subTest(engine=name):
                    ns = self.namespace(name, fake.port, "http://prov:80/live/u1/p1/100.ts", "99")
                    self.assertEqual(ns["feeds"](), ["http://prov:80/live/u1/p1/100.ts"])
                    self.assertEqual(len(ns["logged"]), 1)
                    self.assertTrue(ns["logged"][0].startswith("could not read backup streams ("))
                    ns = self.namespace(name, fake.port, "http://s/x", "")
                    self.assertEqual(ns["feeds"](), ["http://s/x"])

    def test_feeds_when_coax_is_unreachable(self):
        with FakeCoax({}) as fake:
            port = fake.port
        for name in ENGINES:
            with self.subTest(engine=name):
                ns = self.namespace(name, port, "http://s/live/a/b/1.ts", "7")
                self.assertEqual(ns["feeds"](), ["http://s/live/a/b/1.ts"])
                self.assertIn("could not read backup streams", ns["logged"][0])


def ns_hsu(name, url):
    """The HLS engine converts Xtream .ts URLs to .m3u8 at start; mirror that for src."""
    if name != "hlsloop":
        return url
    return re.sub(r"(/live/[^/?]+/[^/?]+/[0-9]+)\.ts(?=$|\?)", r"\1.m3u8", url, count=1)


class ViewerBufferMatchTest(unittest.TestCase):
    def test_uuid_appears_in_coax_stream_url(self):
        # The viewer buffer finds this channel in a Channels DVR M3U source by `uid in url`;
        # coax's output.m3u lines are {base_url}/stream/{uuid}.ts.
        uid = "8c2b0d0e-1111-2222-3333-444455556666"
        for name in ENGINES:
            with self.subTest(engine=name):
                src = engine_source(name)
                self.assertIn('for i, (n, x) in enumerate(ent) if u in x}', src)
                self.assertIn('"/output/m3u" not in str(v)', src)
        self.assertIn(uid, "http://192.168.1.50:7780/stream/%s.ts" % uid)


class SharedViewersTest(unittest.TestCase):
    """The engine's look at Channels DVR when viewers of another channel read its stream too (app/share.py)."""

    def look(self, name, readers, with_two=True):
        """What an engine extended, said and read, with these readers of channels 1 and 2 at each look. A second source of
        Channels DVR never answers; without with_two the first does not have channel 2."""
        now, puts, said, polls = time.time(), [], [], []
        dvr = {"/settings": {"m3u.src.coax.url": "http://coax/output/m3u/main", "m3u.src.down.url": "http://coax/output/m3u/down"},
               "/devices/M3U-coax/channels": [{"GuideName": "One", "GuideNumber": "1"}, {"GuideName": "Two", "GuideNumber": "2"}][:2 if with_two else 1],
               "/dvr/jobs": [{"ID": "j2", "Name": "Show", "Channel": "2", "Time": now - 60, "Duration": 600}]}
        playlist = "#EXTM3U\n#EXTINF:-1,One\nhttp://coax/stream/u-one.ts\n#EXTINF:-1,Two\nhttp://coax/stream/u-two.ts\n"
        naps = []

        class Answer:
            def __init__(self, body):
                self.body, self.text = body, body

            def json(self):
                return self.body

            def raise_for_status(self):
                pass

        class Session:
            def get(self, url, timeout=None):
                if url.endswith("/down"):
                    raise OSError("no answer")               # the channels found before it stay
                if "/output/m3u" in url:
                    return Answer(playlist if with_two else playlist.split("#EXTINF:-1,Two")[0])
                path = url[len("http://dvr"):]
                if path != "/dvr/activity":
                    return Answer(dvr[path])
                ours = readers[min(len(polls), len(readers) - 1)]
                polls.append(ours)
                tuner = lambda n: {"device_id": "M3U-coax", "channel": str(n)}    # noqa: E731
                return Answer({"streams": [{"tuner": dict(tuner(n), readers=r)} for n, r in enumerate(ours, 1) if r],
                               "recordings": [{"tuner": tuner(2), "state": "recording", "job_id": "j2"}] if ours[1] else []})

            def put(self, url, json=None, timeout=None):
                puts.append((url, json["Duration"]))
                return Answer({})

        def sleep(seconds):
            naps.append(seconds)
            if len(polls) > len(readers) or len(naps) > 50:
                ns["run"] = False
            real_sleep(0.05)
        real_sleep = time.sleep
        ns = dict(base_namespace(), run=True, mono=time.monotonic, cdvr="http://dvr", chid="987654", threading=threading,
                  requests=types.SimpleNamespace(Session=Session), log=said.append, jobs_load=lambda d: {},
                  iapi=lambda path: {"uuid": "u-one", "shared": ["u-two"] if polls else []},
                  time=types.SimpleNamespace(time=time.time, sleep=sleep), ql=threading.Lock(), Qs=[30.0], wlead=4.0,
                  rtgt=lambda: 56, tgt=10, PM=45, pk=1, vpk=1, xb=0.0, xo=0.0, lj=0.0, vlj=0.0, dep=60, CL=4.0, JB=5.0,
                  RF=20.0, RES=20.0, STALL=5.0, RLOW=2.0, clcap=lambda: 40.0)
        with mock.patch("os.makedirs", side_effect=OSError):
            extract(name, {"watch"}, ns)["watch"]()
        self.addCleanup(lambda p="/tmp/%s-jobs-987654.json" % name: os.path.exists(p) and os.remove(p))
        return puts, said, polls

    def test_the_other_channels_recording_is_extended_and_its_first_viewer_is_no_new_one(self):
        for name in ENGINES:
            with self.subTest(engine=name):
                puts, said, _ = self.look(name, [(1, 0), (1, 1), (1, 1), (1, 2), (0, 1), (0, 2)])
                self.assertTrue(puts, said)
                self.assertEqual((puts[0][0], puts[0][1]), ("http://dvr/dvr/jobs/j2", 600 + 34 + 45))
                heads = [line for line in said if "head start" in line]
                self.assertEqual(len(heads), 2, said)            # each second device on channel 2, never its first
                self.assertIn("2 viewers", heads[0])

    def test_a_source_that_does_not_answer_leaves_the_channel_that_was_found_watched(self):
        for name in ENGINES:
            with self.subTest(engine=name):
                readers = [(1, 0), (1, 0), (2, 0)]
                _, said, polls = self.look(name, readers, with_two=False)
                self.assertGreater(len(polls), len(readers), said)
                self.assertTrue([line for line in said if "2 viewers" in line], said)


class RetryAfterTest(unittest.TestCase):
    """A provider's Retry-After before the first video of a tune is capped at 10 s (30 s after)."""

    def test_wait_is_short_until_video_was_written(self):
        for name in ENGINES:
            rwait = extract(name, {"rwait"}, {})["rwait"]
            self.assertEqual(rwait("30", False), 10, name)   # nothing written on this tune yet
            self.assertEqual(rwait("5", False), 5, name)
            self.assertEqual(rwait("30", True), 30, name)    # after video: the provider's value, as before
            self.assertEqual(rwait("120", True), 30, name)
            # Keyed off SV (this process fed video), not tout: a resumed tune restores tout from the previous
            # engine's state file and got the 30s cap before its first video. (Dec 2026 review)
            self.assertIn("rwait(ra, SV[0]) if ra.isdigit()", engine_source(name))


class GoneTest(unittest.TestCase):
    def test_first_gone_hands_off_even_with_a_full_reserve(self):
        import requests
        from types import SimpleNamespace
        from unittest.mock import Mock

        for name in ENGINES:
            with self.subTest(engine=name):
                loop = next(n for n in reversed(ast.parse(engine_source(name)).body) if isinstance(n, ast.While))
                handler = next(n for n in loop.body if isinstance(n, ast.Try)).handlers[-1]
                # Run the real input error handler once, before the normal outage deadline.
                test = ast.parse("for _ in [0]:\n    try: raise failure\n    except Exception: pass")
                test.body[0].body[0].handlers = [handler]
                failure = OSError("gone")
                failure.response = SimpleNamespace(status_code=410, headers={})
                handoff = Mock()
                ns = dict(provider_error=provider_error, failure=failure, requests=requests, short=2, gone_streak=0, handoff=handoff, gone=lambda: False, mono=lambda: 1,
                          e0=None, got=1, err=0, sticky=None, sl0=0, ph=0, stalled=False,
                          FAILT=30, STALL=8, DEADT=30, cushlim=lambda: 30, Qs=[60], wlead=0,
                          BUSY=(), time=Mock(), log=Mock(), inc=Mock(), wput=1, SV=[False],
                          RLOW=5, QUIET=5, COLDT=10, COLDV=8, SEGSTORE="", cold_n=0, cold_empty=lambda *args: False)
                exec(compile(test, name, "exec"), ns)
                handoff.assert_called_once()
                ns["time"].sleep.assert_not_called()
                if name == "hlsloop":
                    exec(compile(test, name, "exec"), ns)
                    ns["time"].sleep.assert_called_once_with(1)
                    self.assertEqual(handoff.call_count, 2)
                    ns["time"].sleep.reset_mock()
                    ns.update(stalled=True)
                    exec(compile(test, name, "exec"), ns)
                    ns["time"].sleep.assert_called_once_with(1)
                else:
                    self.assertEqual(ns["short"], 0)
                    ns.update(stalled=True, ph=0)
                    exec(compile(test, name, "exec"), ns)
                    ns["time"].sleep.assert_called_once_with(0.2)
                    failure = requests.HTTPError("HTTP 503 for https://example.test/?token=private")
                    failure.response = SimpleNamespace(status_code=503, headers={})
                    ns.update(failure=failure, stalled=False)
                    exec(compile(test, name, "exec"), ns)
                    logged = ns["log"].call_args.args[0]
                    self.assertIn("503", logged)
                    self.assertNotIn("private", logged)
                    ns.update(got=-100)
                    handoff.reset_mock()
                    exec(compile(test, name, "exec"), ns)
                    handoff.assert_called_once()
                    self.assertNotIn("private", handoff.call_args.args[0])

    def test_not_found_before_the_first_video_hands_off_at_once(self):
        # A playlist answering 404 at the tune waited out the 30 s no-video clock (41 s of keepalive, Dec 25, 2026).
        from types import SimpleNamespace
        from unittest.mock import Mock

        loop = next(n for n in reversed(ast.parse(engine_source("hlsloop")).body) if isinstance(n, ast.While))
        handler = next(n for n in loop.body if isinstance(n, ast.Try)).handlers[-1]
        test = ast.parse("for _ in [0]:\n    try: raise failure\n    except Exception: pass")
        test.body[0].body[0].handlers = [handler]
        failure = OSError("HTTP error")
        consts = extract("hlsloop", {"BUSY", "COLDT", "COLDV"}, {})

        def run(sent, status=404, e0=None, serving=""):
            failure.response = SimpleNamespace(status_code=status, headers={}) if status else None
            handoff = Mock()
            ns = dict(provider_error=provider_error, failure=failure, gone_streak=0, handoff=handoff, mono=lambda: 1, e0=e0, got=1, err=0,
                      stalled=False, DEADT=60, cushlim=lambda: 30, Qs=[0], wlead=0, time=Mock(),
                      log=Mock(), inc=Mock(), SV=[sent], SEGSTORE=serving, cold_n=0, cold_empty=lambda *args: False, **consts)
            exec(compile(test, "hlsloop", "exec"), ns)
            return handoff, ns

        handoff, ns = run(False)
        handoff.assert_called_once_with("HTTP 404 Not Found")
        ns["time"].sleep.assert_not_called()
        # A stream whose probe answers but whose playlist is 404 too: the next switches are paced, like 410's
        # (two such streams would otherwise trade places with no wait at all; CodeRabbit review, PR #88).
        exec(compile(test, "hlsloop", "exec"), ns)
        ns["time"].sleep.assert_called_once_with(1)
        exec(compile(test, "hlsloop", "exec"), ns)
        ns["time"].sleep.assert_called_with(2)
        self.assertEqual(handoff.call_count, 3)
        # After video, a 404 is a hiccup the reserve covers: the usual clock decides.
        handoff, ns = run(True)
        handoff.assert_not_called()
        # Any other HTTP error before the first video: a short run of it, not the whole clock.
        late = 1 - consts["COLDT"] - 1          # the first error was just over COLDT ago
        self.assertEqual(consts["COLDT"], 10.0)
        run(False, 500)[0].assert_not_called()                 # the first one is retried
        run(False, 500, late)[0].assert_called_once_with("feed unreachable for 11s")
        run(False, 403, late)[0].assert_called_once()
        run(True, 500, late)[0].assert_not_called()            # after video: the usual clock
        # A serving session never sets SV (put() returns first), so it keeps the usual clock throughout.
        run(False, 404, serving="/segs")[0].assert_not_called()
        run(False, 500, late, serving="/segs")[0].assert_not_called()
        # An empty playlist (a DRM bridge whose source fails) hands off before Channels DVR gives up at 12 s, but
        # not while a slow bridge tune may still start.
        def empty(sent, waited, serving=""):
            ns = run(sent, 0, 1 - waited, serving)[1]
            ns.update(failure=ValueError("empty playlist"), handoff=Mock(), stalled=False)
            exec(compile(test, "hlsloop", "exec"), ns)
            return ns["handoff"]
        empty(False, 7).assert_not_called()
        empty(False, 9).assert_called_once_with("feed unreachable for 9s")
        empty(True, 9).assert_not_called()
        empty(False, 9, "/segs").assert_not_called()
        # The line's own answers say nothing about the stream, and neither does no answer at all.
        for status in (429, 503, 509, 407, 0):
            run(False, status, late)[0].assert_not_called()

    def test_segment_gone_escapes_first_fetch_but_can_be_skipped_after_failed_handoff(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        tree = ast.parse(engine_source("hlsloop"))
        retry = next(n for n in ast.walk(tree) if isinstance(n, ast.For)
                     and isinstance(n.target, ast.Name) and n.target.id == "t" and "fetch(q)" in ast.unparse(n))
        code = compile(ast.Module([retry], type_ignores=[]), "hlsloop", "exec")
        failure = OSError("gone")
        failure.response = SimpleNamespace(status_code=410)
        ns = dict(q={}, n=42, log=Mock(), fetch=Mock(side_effect=failure), stalled=False, gone_streak=0)
        with self.assertRaises(OSError):
            exec(code, ns)
        ns["fetch"].assert_called_once()
        # The backup playlist also starts with an expired segment, then delivers video.
        ns.update(gone_streak=1, fetch=Mock(side_effect=[failure, b"video"]))
        exec(code, ns)
        self.assertIsNone(ns["d"])
        exec(code, ns)
        self.assertEqual(ns["d"], b"video")
        ns.update(stalled=True, d=b"old", fetch=Mock(side_effect=failure))
        exec(code, ns)
        self.assertIsNone(ns["d"])


class StallLimitTest(unittest.TestCase):
    """How long hlsloop waits for new video before it leaves a stream whose reserve is low (cushlim)."""

    def limit(self, tgt, dep):
        ns = {"tgt": tgt, "dep": dep, "xb": 0.0}
        return extract("hlsloop", {"CL", "STALL_MIN", "clcap", "cushlim"}, ns)["cushlim"]()

    def test_a_cold_stream_with_short_first_segments_is_given_time(self):
        # A DRM bridge starts with a few 2 s segments, then publishes about every 6 s (10 s at times): at 4 s
        # CNBC's main stream was left three times in one evening and blocked for 12 hours (Dec 22, 2026).
        for dep in (0, 2, 10, 60):
            with self.subTest(dep=dep):
                self.assertEqual(self.limit(2, dep), 12)

    def test_longer_segments_keep_their_limits(self):
        self.assertEqual(self.limit(6, 6), 12)
        self.assertEqual(self.limit(6, 60), 18)
        self.assertEqual(self.limit(10, 60), 30)


class ColdEmptyTest(unittest.TestCase):
    """A live-but-empty playlist (DRM bridge cold start) polls fast before the first video, briefly."""

    def test_fast_poll_only_while_unsent_and_fresh(self):
        cold_empty = extract("hlsloop", {"cold_empty"}, {})["cold_empty"]
        now = 1000.0
        self.assertTrue(cold_empty(True, False, now - 1, now))
        self.assertFalse(cold_empty(False, False, now - 1, now))   # a real error/HTTP status
        self.assertFalse(cold_empty(True, True, now - 1, now))    # video already flowed: normal backoff
        self.assertFalse(cold_empty(True, False, now - 20, now))  # past the cold-start window
        self.assertFalse(cold_empty(True, False, None, now))      # no error streak start


if __name__ == "__main__":
    unittest.main()


class FfmpegArgsTest(unittest.TestCase):
    def test_only_charon_passthrough_supplies_h264_timing(self):
        ns = extract("tsloop", {"ffcmd"}, dict(FF="ffmpeg", TRANSCODE=False, off=0, re=re, up=urllib.parse))
        for path, charon in [("/play/charon/42.ts?src=test", True), ("/other/42.ts", False),
                             ("/live/charon/42.ts", False), ("/play/charon/42.ts", True)]:
            ns["wcur"] = "http://fc" + path
            cmd = ns["ffcmd"]()
            self.assertEqual("h264_metadata=tick_rate=120/1" in cmd, charon)
            self.assertIn("-copyts", cmd)
            self.assertIn("copy", cmd)

    def test_cold_switch_rebuilds_passthrough_for_the_queued_feed(self):
        tree = ast.parse(engine_source("tsloop"))
        writer = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "writer")
        switch = next(n for n in ast.walk(writer) if isinstance(n, ast.If) and "wcur" in ast.unparse(n.test))
        code = compile(ast.Module([switch], type_ignores=[]), "tsloop", "exec")
        ns = extract("tsloop", {"ffcmd"}, dict(FF="ffmpeg", TRANSCODE=False, off=0, re=re, up=urllib.parse))
        charon = "http://fc/play/charon/42.ts"
        plain = "http://fc/42.ts"
        commands = []
        ns.update(wcur=charon, cur=charon, remux=lambda why: commands.append(ns["ffcmd"]()))
        for url in (plain, plain, charon):
            ns["it"] = ["seg", b"", 0, {}, url]
            exec(code, ns)
        self.assertEqual(["-bsf:v" in cmd for cmd in commands], [False, True])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg is not installed")
    def test_a_copied_picture_keeps_its_ad_marks(self):
        # A DRM bridge marks an ad in an SEI message of the video. coax's own players mute by it, so every way coax
        # copies a stream to them has to keep it (docs/client-api/openapi.yaml, "Ad marks").
        from app import watch
        ident = "d2c1a7e6-5b3f-4c8e-9a71-c63d85f4b92e"
        made = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=4", "-f", "lavfi", "-i", "sine=d=4",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-bsf:v",
             "h264_metadata=sei_user_data=%s+MARK" % ident.replace("-", ""), "-c:a", "aac", "-f", "mpegts", "pipe:1"],
            check=True, stdout=subprocess.PIPE).stdout

        def marks(data):   # in the video alone: MPEG-TS packets split some
            data = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-map", "0:v", "-c", "copy", "-f", "h264", "pipe:1"],
                                  input=data, check=True, stdout=subprocess.PIPE).stdout
            return data.count(bytes.fromhex(ident.replace("-", "")) + b"MARK")
        self.assertEqual(marks(made), 4)
        # tsloop rewrites the headers of Charon's video.
        for name, url in [(name, "http://b/1.ts") for name in ENGINES] + [("tsloop", "http://fc/play/charon/42.ts")]:
            ns = extract(name, {"ffcmd"}, dict(FF="ffmpeg", TRANSCODE=False, off=7, re=re, up=urllib.parse, wcur=url))
            sent = subprocess.run(ns["ffcmd"](), input=made, check=True, stdout=subprocess.PIPE).stdout
            self.assertEqual(marks(sent), marks(made), (name, url))
        info = dict(watch.probe(sent), audio_index=0, browser_hevc=False)
        for fmt in ("mp4", "ts"):
            shown = subprocess.run(watch.command(info, "cpu", fmt), input=sent, check=True, stdout=subprocess.PIPE).stdout
            self.assertEqual(marks(shown), marks(made), fmt)

    def test_both_paths_probe_long_and_add_no_mux_delay(self):
        import os
        for name in ("hlsloop", "tsloop"):
            src = open(os.path.join(os.path.dirname(__file__), "..", "app", "engine", name + ".py")).read()
            i = src.index("def ffcmd():")
            body = src[i:src.index("\ndef ", i + 10)]
            self.assertNotIn('"-muxpreload"', body, name)
            # The settled probe is 1 MB / 1 s on both paths (Dec 2026 review: tsloop transcoding appended a
            # second pair at 5 MB / 3 s, which every encoder restart then paid before output resumed).
            self.assertIn('"-probesize", "1000000", "-analyzeduration", "1000000"', body, name)
            self.assertNotIn('"5000000"', body, name)
            self.assertNotIn('"3000000"', body, name)
            self.assertIn("min_hard_comp=0.1", body, name)
            self.assertNotIn("async=1000", body, name)

    def test_software_transcode_avoids_reordered_pictures_on_switch(self):
        for name in ENGINES:
            ns = extract(name, {"ffcmd"}, dict(
                FF="ffmpeg", TRANSCODE=True, hwpick=lambda: "cpu", frs=str,
                TC_FPS=25, TC_HEIGHT=720, TC_VBITRATE="4M", TC_BUFSIZE="8M",
                TC_ABITRATE=None, SPA=1., AOUT=[("aac", 2, "stereo")], OFS=[0.], tout=0., ADJ=[0.], FEED=None))
            cmd = ns["ffcmd"]()
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx264", name)
            self.assertEqual(cmd[cmd.index("-bf") + 1], "0", name)

    def test_cross_engine_handoff_carries_the_output_clock(self):
        # Both XJ branches restore the other engine's offset (and output end), so passthrough keeps one
        # timeline across an HLS<->TS switch instead of resetting it. (RevEngine review)
        hls = engine_source("hlsloop")
        self.assertIn('off = float(j.get("off", 0.0) or 0.0)', hls)
        self.assertIn('oend = (_dl[str(_prim)] + off)', hls)   # tsloop's qend (dl[prim] + off) becomes our oend
        ts = engine_source("tsloop")
        self.assertIn('off = float(j.get("off", 0.0) or 0.0)', ts)
        self.assertIn('XQEND[0] = float(j["oend"])', ts)       # hlsloop's oend becomes our qend at the init below
        self.assertIn("elif XQEND[0] is not None:", ts)

    def test_hls_fetch_pauses_at_the_queue_cap(self):
        # The backpressure pause: fetch stops past QMAX queued seconds and resumes below QMAX-5, leaving at
        # once when the socket is gone (RevEngine review).
        hls = engine_source("hlsloop")
        self.assertIn("QMAX = 60.0", hls)
        self.assertIn("while Qs[0] > QMAX - 5 and (not gone()):", hls)

    def test_hls_engine_taking_over_from_mpegts_joins_at_the_viewers_depth(self):
        """A switch from the MPEG-TS engine to HLS joins only as deep as the viewer is behind live (the TS engine's
        unsent reserve plus the time since its state was written), not the whole playlist: a cold start went about
        60 s back and replayed what was already shown (offline: index9 of a 30-segment window before, index38 after)."""
        src = engine_source("hlsloop")
        i = src.index("    if XJ:")
        branch = src[i:src.index("    elif ", i)]
        self.assertIn('xgap = max(float(j.get("res") or 0.0), 0.0) + max(time.time() - j["t"], 0.0)', branch)
        self.assertIn("\ngap = xgap\n", src)
        self.assertNotIn("\ngap = None\nfresh", src)

    def test_deinterlace_one_frame_per_field_on_50_and_60_presets(self):
        """1080i/480i are 25 or 29.97 frames of two fields each: a 50/59.94 preset gets one frame per field (else
        fps= duplicates every frame and halves the motion), a 25/29.97 preset one per frame. Progressive input is
        left alone (deint=interlaced, auto=1). All three paths, both engines."""
        for name in ENGINES:
            src = engine_source(name)
            i = src.index("def ffcmd():")
            body = src[i:src.index("\ndef ", i + 10)]
            self.assertIn("fld = TC_FPS > 40", body, name)
            self.assertIn('"bwdif=mode=%s:deint=interlaced," % bm', body, name)
            self.assertIn('"deinterlace_vaapi=rate=%s:auto=1," % ("field" if fld else "frame")', body, name)
            self.assertIn('"bwdif_cuda=mode=%s:deint=interlaced," % bm', body, name)
            self.assertIn('bm = "send_field" if fld else "send_frame"', body, name)
            self.assertNotIn("mode=send_frame:", body, name)
            self.assertNotIn("rate=frame:", body, name)


class TranscodeAudioTest(unittest.TestCase):
    """One output audio format per DVR connection (Dolby Digital 5.1 640k, or AAC stereo 192k):
    ffmpeg rebuilds its audio filter when the provider switches between 5.1 and stereo instead of dropping frames,
    and a slowdown scales audio timestamps from 0 like the video's so a rebuilt filter keeps the same stretch."""

    def test_audio_arguments(self):
        import os
        for name in ("hlsloop", "tsloop"):
            src = open(os.path.join(os.path.dirname(__file__), "..", "app", "engine", name + ".py")).read()
            self.assertNotIn("-drop_changed", src, name)
            self.assertNotIn("first_pts", src, name)
            self.assertNotIn("STARTPTS", src, name)
            self.assertIn('"-c:a", ac, "-b:a", "640k" if ac == "ac3" else "192k", "-ac", str(an), "-ar", "48000"', src, name)
            self.assertIn('"-filter_complex", fc, "-map", "0:v:0?", "-map", "[ao]"', src, name)
            self.assertIn("surround=chl_out=5.1", src, name)   # stereo upmixed when the output is 5.1
            self.assertIn('b += ["-drc_scale:a", "0"]', src, name)   # Dolby at its own levels, no DRC
            self.assertIn('",asetpts=PTS*%.4f,atempo=%.6f" % (SPA, 1 / SPA) if SPA != 1.0', src, name)

    def test_tsloop_reconnect_quiet_time_is_a_number(self):
        import ast
        import os
        tree = ast.parse(open(os.path.join(os.path.dirname(__file__), "..", "app", "engine", "tsloop.py")).read())
        values = [n.value for n in tree.body if isinstance(n, ast.Assign)
                  for t in n.targets if isinstance(t, ast.Name) and t.id == "QUIET"]
        self.assertEqual([type(v).__name__ for v in values], ["Constant"])   # never rebound to a set



def _pes_packet(stream_id):
    """One 188-byte TS packet starting a PES of the given stream id (0xC0 audio, 0xE0 video)."""
    head = b"\x47\x41\x00\x10" + b"\x00\x00\x01" + bytes([stream_id]) + b"\x00\x00\x80\x00\x00"
    return head + b"\xff" * (188 - len(head))


class SilentAudioGuardTest(unittest.TestCase):
    """The guard restarts an encoder that lost its sound, but never every 15 s and never for a feed with no sound."""

    def run_guard(self, name, chunks):
        clock = [0.0]
        ns = {"mono": lambda: clock[0], "VIEWER": None}
        extract(name, ("AQ", "SK", "silent"), ns)
        pid, kills = 100, []
        for t, chunk in chunks:
            clock[0] = t
            if ns["silent"](pid, chunk):
                kills.append(t)
                pid += 1   # the writer starts a new encoder
        return kills, ns["SK"]

    def test_video_only_feed_is_never_restarted(self):
        video = _pes_packet(0xE0) * 10
        for name in ENGINES:
            kills, _ = self.run_guard(name, [(i * 0.5, video) for i in range(600)])
            self.assertEqual(kills, [], name)

    def test_lost_sound_restarts_with_backoff_not_every_15s(self):
        video, both = _pes_packet(0xE0) * 10, _pes_packet(0xE0) + _pes_packet(0xC0)
        for name in ENGINES:
            chunks = [(i * 0.5, both) for i in range(40)] + [(20 + i * 0.5, video) for i in range(600)]
            kills, sk = self.run_guard(name, chunks)
            self.assertEqual(len(kills), 3, (name, kills))   # ~30 s, then 60 s and 120 s later within 5 minutes
            self.assertGreaterEqual(kills[1] - kills[0], 60, name)
            self.assertGreaterEqual(kills[2] - kills[1], 120, name)
            self.assertEqual(len(sk), 3, name)   # coax's own kills are not GPU decoding failures

    def test_own_kill_is_not_a_gpu_failure(self):
        for name in ENGINES:
            src = engine_source(name)
            self.assertIn("old.pid not in SK", src[src.index("def remux("):], name)


class DownloadDeadlineTest(unittest.TestCase):
    """hlsloop reads every playlist and segment within an overall deadline and always closes the response."""

    class Resp:
        def __init__(self, chunks, clock, step):
            self.chunks, self.clock, self.step, self.closed = chunks, clock, step, False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            for c in self.chunks:
                self.clock[0] += self.step
                yield c

        def close(self):
            self.closed = True

    def grab(self):
        clock = [0.0]
        ns = {"mono": lambda: clock[0]}
        extract("hlsloop", ("grab",), ns)
        return ns["grab"], clock

    def test_trickling_body_hits_the_deadline_and_closes(self):
        grab, clock = self.grab()
        r = self.Resp([b"x" * 100] * 1000, clock, 1.0)
        with self.assertRaises(ValueError):
            grab(r, 30)
        self.assertTrue(r.closed)

    def test_live_ts_body_where_a_playlist_was_expected_stops_at_the_cap(self):
        grab, clock = self.grab()
        r = self.Resp(iter(lambda: b"G" * 65536, None), clock, 0.0)
        with self.assertRaises(ValueError):
            grab(r, 30, 2000000)
        self.assertTrue(r.closed)

    def test_normal_body(self):
        grab, clock = self.grab()
        r = self.Resp([b"#EXTM3U\n", b"seg.ts\n"], clock, 0.01)
        self.assertEqual(grab(r, 30, 2000000), b"#EXTM3U\nseg.ts\n")
        self.assertTrue(r.closed)


class GpuFallbackTest(unittest.TestCase):
    """An encoder that dies early falls back to CPU decoding for a GPU error or an unexplained exit, never for an
    audio input or filter that failed (ffmpeg 8 messages)."""
    CASES = (
        (["[fc#0 @ 0x1] Stream specifier ':i:9999' in filtergraph description [0:i:9999]aresample=async=1[s0] "
          "matches no streams.", "Error binding filtergraph inputs/outputs: Invalid argument"], False),
        (["[Parsed_surround_6 @ 0x1] Unable to parse option value \"x\" as channel layout"], False),
        (["[aist#0:3/ac3 @ 0x1] [dec:ac3 @ 0x2] Error while opening decoder: Invalid data found when processing input"],
         False),
        (["[aist#0:1/aac @ 0x1] [dec:aac @ 0x2] Error submitting packet to decoder: Invalid data found when processing "
          "input", "[h264 @ 0x1] Failed to end picture decode issue: 23 (internal decoding error).",
          "[vf#0:0 @ 0x1] Error while filtering: Input/output error"], True),   # damaged audio is not an audio failure
        (["Device creation failed: -12.", "[dec:h264 @ 0x1] No device available for decoder: device type vaapi "
          "needed for codec h264.", "Hardware device setup failed for decoder: Cannot allocate memory"], True),
        (["[h264 @ 0x1] Failed setup for format vaapi: hwaccel initialisation returned error."], True),
        (["[Parsed_deinterlace_vaapi_0 @ 0x1] Impossible to convert between the formats supported by the filter",
          "[vf#0:0 @ 0x1] Error reinitializing filters!"], True),
        (["[fc#0 @ 0x1] matches no streams", "[AVHWDeviceContext @ 0x1] Failed to initialise VAAPI connection"], True),
        (["Conversion failed!"], True),
        ([], True),
    )

    def test_only_gpu_errors_or_unexplained_exits_fall_back(self):
        for name in ENGINES:
            ns = extract(name, {"FEL", "FET", "GPUERR", "AUDERR", "gpufail"}, {"re": re})
            for k, (lines, want) in enumerate(self.CASES):
                p = type("P", (), {"pid": k})()
                ns["FEL"][k] = lines
                self.assertEqual(ns["gpufail"](p), want, (name, lines))


class SurroundAudioTest(unittest.TestCase):
    def test_transcode_keeps_surround_and_picks_the_richest_track(self):
        import os
        for name in ("hlsloop", "tsloop"):
            src = open(os.path.join(os.path.dirname(__file__), "..", "app", "engine", name + ".py")).read()
            i = src.index("def ffcmd():")
            body = src[i:src.index("\ndef ", i + 10)]
            self.assertNotIn('"-ac", "2"', body, name)          # 5.1 is not folded to stereo
            self.assertNotIn('"0:a:0?"', body, name)            # not pinned to the first audio track
            self.assertIn('"-sn", "-dn"', body, name)
            self.assertIn('"-map", "0:a?"', body, name)          # passthrough still copies every audio track


def _pts_packet(stream_id, pts):
    """One 188-byte TS packet starting a PES with a PTS (video 0xE0 on PID 256, audio 0xC0 on PID 257)."""
    v = int(round(pts * 90000))
    t = bytes([0x21 | ((v >> 29) & 0x0E), (v >> 22) & 0xFF, 0x01 | ((v >> 14) & 0xFE), (v >> 7) & 0xFF, 0x01 | ((v << 1) & 0xFE)])
    pid = 256 if stream_id >= 0xE0 else 257
    p = bytes([0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10, 0, 0, 1, stream_id, 0, 0, 0x80, 0x80, 5]) + t
    return p + b"\xff" * (188 - len(p))


class HandSwitchOutputEndTest(unittest.TestCase):
    """A hand switch continues the output timeline from where the old engine's output ended. That end must be
    measured on the same footing as a whole segment (from the segment's start as pts0 reads it, the earlier of
    its audio and video) and must be on disk when the hub stops the engine, or the new stream's video steps back
    in time at the splice (seen offline: 0.13 s back in 3 of 9 hand switches)."""

    def test_part_of_a_segment_is_measured_from_the_segment_start(self):
        ns = extract("hlsloop", ["WR", "dif", "tix", "tpos", "pts0", "partend"], {"off": 0.0})
        # Audio starts 0.05 s before video, like most HLS segments; frames at 30 fps.
        vid = [10.05 + i / 30 for i in range(6)]
        d = _pts_packet(0xC0, 10.0) + b"".join(_pts_packet(0xE0, t) for t in vid)
        p0 = ns["pts0"](d)
        self.assertAlmostEqual(p0, 10.0, places=3)
        it = ["seg", d, 4.0, 1, p0, 0] + list(ns["tix"](d))
        x = 188 * 4 + 100   # the writer is partway into the fourth video frame
        self.assertAlmostEqual(ns["partend"](it, x), vid[3], places=3)   # not vid[3] - 0.05: no step back

    def test_pacing_index_still_counts_from_the_first_video_timestamp(self):
        # Pacing spreads a segment's duration over its bytes by this index: measured from the segment start
        # instead, a feed with audio 4 s ahead paced one chunk 4 s and its last second not at all.
        ns = extract("hlsloop", ["WR", "tix"], {})
        d = _pts_packet(0xC0, 6.0) + b"".join(_pts_packet(0xE0, 10.0 + i / 30) for i in range(3))
        ix, b = ns["tix"](d)
        self.assertAlmostEqual(b, 10.0, places=3)
        self.assertEqual([round(m, 3) for _, m in ix], [0.0, 0.033, 0.067])

    def test_stop_saves_the_output_end_after_the_remuxer_is_gone(self):
        # Both engines: tsloop's handler saved no state at all until the Dec 2026 review gave it the same stop.
        for name in ("hlsloop", "tsloop"):
            ns = extract(name, ["stop"], {})
            calls = []

            class Exit(Exception):
                pass

            def _exit(code):
                raise Exit(code)
            ns.update(killall=lambda: calls.append("killall"), save=lambda final=False: calls.append(("save", final)),
                      sl=threading.Lock(), os=type("os", (), {"_exit": staticmethod(_exit)}))
            with self.assertRaises(Exit):
                ns["stop"](15, None)
            self.assertEqual(calls, ["killall", ("save", name == "hlsloop")], name)

    def test_stop_never_waits_on_a_state_lock_its_own_thread_holds(self):
        for name in ("hlsloop", "tsloop"):
            ns = extract(name, ["stop"], {})
            calls = []

            class Exit(Exception):
                pass

            def _exit(code):
                raise Exit(code)
            sl = threading.Lock()
            ns.update(killall=lambda: calls.append("killall"), save=lambda final=False: calls.append(("save", final)),
                      sl=sl, os=type("os", (), {"_exit": staticmethod(_exit)}))
            with sl:   # the signal arrived while the main thread was saving (a handoff)
                with self.assertRaises(Exit):
                    ns["stop"](15, None)
            self.assertEqual(calls, ["killall"], name)

    def test_killall_never_waits_on_a_remuxer_lock_its_own_thread_holds(self):
        killed = []
        proc = type("P", (), {"kill": lambda self: killed.append(1)})()
        fql = threading.Lock()
        ns = extract("hlsloop", ["killall"], {"fql": fql, "fq": [proc]})
        with fql:   # the signal arrived while the main thread was starting a remuxer
            ns["killall"]()
        self.assertEqual(killed, [1])
