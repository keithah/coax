"""Quality limits in the engines (app/engine/quality.py and ffcmd): nothing changes without one, and with one every
encoder command holds it."""
import hashlib
import itertools
import json
import re
import subprocess
import sys
import textwrap
import time
import types
import unittest
import urllib.parse

from tests.test_engine_adapt import ENGINE_DIR, ENGINES, engine_source, extract

sys.path.insert(0, str(ENGINE_DIR))
import aslots  # noqa: E402
import quality  # noqa: E402

PRESETS = ("1080p60", "1080p30", "720p60", "720p30", "1080p50", "1080p25", "720p50", "720p25")
AUDIO = (("aac", 2, "stereo"), ("ac3", 6, "5.1"))
# sha256 of every command below, made with the engines as they were before quality limits (412c8b4b).
BEFORE = {"hlsloop": "a559b1b8764ba7af7e4f35337802e641d35e65cca97f4002edf3238b05b23959", "tsloop": "a559b1b8764ba7af7e4f35337802e641d35e65cca97f4002edf3238b05b23959"}


def namespace(name, hw="cpu", gpudec=True, spa=1.0, audio=AUDIO[0], preset="1080p60"):
    ns = dict(FF="ffmpeg", off=0, re=re, up=urllib.parse, aslots=aslots, hwpick=lambda: hw, GPUDEC=[gpudec], SPA=spa,
              AOUT=[audio], OFS=[12.4], tout=11.0, ADJ=[0.0], FEED=aslots.Feeder("", lambda m: None, "ffmpeg"), TRANSCODE=True)
    extract(name, {"TCP"}, ns)
    ns["TC_HEIGHT"], ns["TC_FPS"], ns["TC_VBITRATE"] = ns["TCP"][preset]
    ns["TC_BUFSIZE"], ns["TC_ABITRATE"], ns["VIEWER"] = ns["TC_VBITRATE"], "", None
    return ns


class UnlimitedTest(unittest.TestCase):
    def test_only_cpu_b_frames_changed_since_before_limits(self):
        for name in ENGINES:
            out = []
            for preset, hw, gpu, spa, audio in itertools.product(PRESETS, ("cpu", "vaapi", "nvenc"), (True, False),
                                                                 (1.0, 1.03), AUDIO):
                cmd = extract(name, {"frs", "ffcmd"}, namespace(name, hw, gpu, spa, audio, preset))["ffcmd"]()
                if hw == "cpu":
                    # Undo only the later software encoder change before checking the original fingerprint.
                    i = cmd.index("-g") + 2
                    self.assertEqual(cmd[i:i + 2], ["-bf", "0"], (name, preset))
                    del cmd[i:i + 2]
                out.append(cmd)
            ns = dict(namespace(name), TRANSCODE=False, wcur="http://x/1.ts")
            out.append(extract(name, {"ffcmd"}, ns)["ffcmd"]())
            self.assertEqual(hashlib.sha256(json.dumps(out).encode()).hexdigest(), BEFORE[name], name)

    def test_the_engine_sets_nothing_without_a_limit(self):
        for name in ENGINES:
            src = engine_source(name)
            self.assertIn('TC_BUFSIZE, TC_ABITRATE = TC_VBITRATE, ""', src)
            self.assertIn('LIMIT = quality.parse(os.environ.get("COAX_LIMIT")) if TRANSCODE else None', src)
            for line in ("        qset()", "                VIEWER.sent(mono(), qw, qa, qz)", "                qstep(now)"):
                i = src.index(line)
                self.assertIn("if VIEWER:", "".join(src[:i].rstrip().splitlines()[-2:]), (name, line))


class LimitedCommandTest(unittest.TestCase):
    def command(self, name, limit, step=0, audio=AUDIO[0], **kw):
        ns = namespace(name, audio=audio, **kw)
        ns.update(quality=quality, QD=[0, None], log=lambda m: None)
        ns["STEPS"] = quality.steps(limit, ns["TC_HEIGHT"], ns["TC_FPS"], ns["TC_VBITRATE"], audio[0] == "ac3")
        ns["VIEWER"] = quality.Viewer(ns["STEPS"], step)
        extract(name, {"qset", "qtext", "frs", "ffcmd"}, ns)
        ns["qset"]()
        return ns["ffcmd"](), ns["STEPS"][step]

    def test_every_path_holds_the_step(self):
        """CPU, and both GPU paths with decoding on the GPU and on the CPU (those never ran: no such GPU here)."""
        for name, (hw, gpu), step, (limit, audio) in itertools.product(
                ENGINES, (("cpu", True), ("vaapi", True), ("vaapi", False), ("nvenc", True), ("nvenc", False)), range(5),
                (((0, 8000), AUDIO[0]), ((1080, 0), AUDIO[1]))):
            cmd, want = self.command(name, limit, step, audio, hw=hw, gpudec=gpu)
            after = lambda flag: cmd[cmd.index(flag) + 1]
            rate = "%dk" % want["video"]
            self.assertEqual((after("-b:v"), after("-maxrate"), after("-bufsize"), after("-b:a")),
                             (rate, rate, "%dk" % (want["video"] // 2), "%dk" % want["audio"]))
            self.assertEqual((after("-c:a"), after("-ac"), after("-ar")), (audio[0], str(audio[1]), "48000"))
            size = "2*trunc(min(ih,%d)/2)" % want["height"]
            vf = after("-vf")
            self.assertIn({"cpu": "scale=-2:'%s':", "vaapi": "scale_vaapi=w=-2:h='%s':", "nvenc": "scale_cuda=w=-2:h='%s':"}[
                hw if gpu else "cpu"] % size, vf)
            self.assertEqual(vf.count("scale"), 1, vf)
            self.assertIn("fps=30000/1001" if want["kbps"] < 3000 else "fps=60000/1001", vf)
            self.assertIn("field" if want["kbps"] >= 3000 else "frame", vf)    # interlaced: one frame per field above 40 fps
            # Captions in the picture: every encoder writes them unless told not to, and VAAPI's pairs carry them once.
            self.assertFalse({"-a53cc", "-sei", "-extra_sei"} & set(cmd))
            self.assertEqual("rate=field:auto=1,sidedata=mode=delete:type=A53_CC:enable='mod(n,2)',fps=" in vf,
                             (hw, gpu) == ("vaapi", True) and want["kbps"] >= 3000)
            self.assertEqual(after("-g"), "60" if want["kbps"] < 3000 else "120")

    def test_the_slowdown_keeps_the_step(self):
        for name in ENGINES:
            cmd, want = self.command(name, (0, 2000), spa=1.03)
            self.assertIn("setpts=PTS*1.0300", cmd[cmd.index("-vf") + 1])
            self.assertEqual(cmd[cmd.index("-maxrate") + 1], "%dk" % want["video"])

    def resumed(self, name, limit, state, restart=True, dolby=True):
        """(sound's format, step) an engine starts with, from its own lines and the state file of the one before."""
        src = engine_source(name)
        setup = re.search(r"^LIMIT = .*?^QN = ", src, re.S | re.M).group(0).rpartition("\n")[0]
        lines = src[src.index("    if VIEWER and RST and time.time()"):]
        resume = lines[:lines.index("STEPS[:] = ")].rpartition("\n        if VIEWER:")[0]
        ns = namespace(name)
        ns.update(quality=quality, TRANSCODE=True, DOLBY51=dolby, RST=restart, RSW=60 if restart else 4, time=time,
                  AOUT=[("ac3", 6, "5.1") if dolby else ("aac", 2, "stereo")], j=dict(state, t=time.time()),
                  os=types.SimpleNamespace(environ={"COAX_LIMIT": quality.text(*limit)} if limit else {}))
        exec(setup + "\n" + textwrap.dedent(resume), ns)
        return ns["AOUT"][0][0], ns["VIEWER"] and ns["VIEWER"].step

    def test_the_sound_is_chosen_once_for_a_connection(self):
        """Every engine of a connection (respawn, retune, hand switch, the other engine) starts from the last one's state."""
        for name in ENGINES:
            state = {"aout": ["ac3", 6, "5.1"], "lim": [0, 4000], "q": [3, 60]}
            self.assertEqual(self.resumed(name, (0, 4000), {}), ("ac3", 0))
            self.assertEqual(self.resumed(name, (0, 2000), {}), ("aac", 0))
            self.assertEqual(self.resumed(name, (720, 0), {}), ("ac3", 0))
            self.assertEqual(self.resumed(name, (480, 0), {}), ("aac", 0))
            self.assertEqual(self.resumed(name, (0, 4000), {}, dolby=False), ("aac", 0))
            self.assertEqual(self.resumed(name, (0, 4000), state), ("ac3", 3))                    # the lowest steps too
            self.assertEqual(self.resumed(name, (0, 4000), state, dolby=False), ("ac3", 3))       # Settings changed meanwhile
            self.assertEqual(self.resumed(name, (0, 4000), state, restart=False), ("ac3", 0))     # a new connection: the top
            self.assertEqual(self.resumed(name, (0, 1000), state, restart=False), ("aac", 0))     # and another quality
            low = {"aout": ["aac", 2, "stereo"], "lim": [0, 1000], "q": [0, 60]}
            self.assertEqual(self.resumed(name, None, low, restart=False), ("ac3", None))         # Channels DVR next


class ChangedLimitTest(unittest.TestCase):
    def test_the_writer_takes_it_and_starts_another_encoder(self):
        for name in ENGINES:
            old = quality.steps((0, 8000), 1080, 59.94, "6M", True)
            ns = dict(quality=quality, LIMIT=(0, 8000), STEPS=old, VIEWER=quality.Viewer(old), NEWLIM=[(0, 4000), (0, 1000)],
                      TCMAX=(1080, 59.94, "6M"), AOUT=[("ac3", 6, "5.1")], RP=[None, 0], QD=[0, None], SWP=[False], tout=50.0)
            extract(name, {"qstep", "qtext"}, ns)
            ns["RP"][0] = "another"
            ns["qstep"](99.0)
            self.assertEqual(ns["LIMIT"], (0, 8000))        # the encoder that is about to start goes first
            ns["RP"][0] = None
            ns["qstep"](100.0)      # the newest of those that wait, with one encoder
            self.assertEqual((ns["LIMIT"], ns["NEWLIM"], ns["RP"][0]),
                             ((0, 1000), [], "the quality limit changed; now 480p30, 1.0 Mbps"))
            self.assertEqual({s["audio"] for s in ns["STEPS"]}, {192})      # still Dolby, though 1000 alone would be AAC

    def test_only_the_engine_reads_what_the_hub_writes(self):
        for name in ENGINES:
            src = engine_source(name)
            queue = src.index("\nQ = collections.deque()\n")
            listener = src.index("\nif VIEWER:\n    quality.listen(NEWLIM)\n")
            heartbeat = src.index("\nthreading.Thread(target=beat, daemon=True).start()\n")
            self.assertLess(queue, heartbeat, name)
            self.assertLess(listener, heartbeat, name)
            self.assertLess(heartbeat, src.index("\nremux()\n"), name)
        code = ("import quality, subprocess, sys, time; got = []; quality.listen(got);"
                "print(subprocess.run([sys.executable, '-c', 'import sys; print(len(sys.stdin.read()))'],"
                "capture_output=True, text=True).stdout.strip(), flush=True); time.sleep(0.5); print(got)")
        out = subprocess.run([sys.executable, "-c", code], input="720:0\nx\n0:900\n", capture_output=True, text=True,
                             cwd=str(ENGINE_DIR), timeout=20).stdout
        self.assertEqual(out.split("\n")[:2], ["0", "[(720, 0), (0, 900)]"])

    def test_half_a_line_is_no_limit(self):
        code = ("import os, quality, time; r, w = os.pipe(); os.dup2(r, 0); got = []; quality.listen(got);"
                "os.write(w, b'720:0\\n' * 170 + b'0:50'); time.sleep(0.3); n = len(got);"
                "os.write(w, b'00\\n'); time.sleep(0.3); print(n, got[n:])")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(ENGINE_DIR), timeout=20)
        self.assertEqual(out.stdout, "170 [(0, 5000)]\n", out.stderr)

    def test_the_viewer_keeps_its_place(self):
        top, low = quality.steps((0, 8000), 1080, 59.94, "6M", False), quality.steps((0, 2000), 1080, 59.94, "6M", False)
        self.assertEqual(quality.Viewer(low).moved(top).step, 0)            # at its best, so at the new best
        self.assertEqual(quality.Viewer(top, 3, 240.0).moved(low).step, 1)  # 480p30 at 1500 before and after
        moved = quality.Viewer(top, 3, 240.0, 2).moved(low)
        self.assertEqual((moved.hold, moved.failed), (60, None))           # other steps: what failed says nothing about them
        v = quality.Viewer(top, 0).moved(low)
        self.assertFalse(any(v.sent(k, 1.0, k * 0.1, 9999) for k in range(20)))     # the old encoder's bytes say nothing


class StepsTest(unittest.TestCase):
    def ladder(self, height, kbps, preset=(1080, 59.94), dolby=False):
        return [(s["height"], s["fps"], s["kbps"]) for s in quality.steps((height, kbps), *preset, "6M", dolby)]

    def test_from_the_limit_down(self):
        low = [(480, 29.97, 1500), (360, 29.97, 800)]
        self.assertEqual(self.ladder(0, 12000), [(1080, 59.94, 8000), (720, 59.94, 4500), (540, 29.97, 2500)] + low)
        self.assertEqual(self.ladder(0, 6000), [(1080, 59.94, 6000), (720, 59.94, 4500), (540, 29.97, 2500)] + low)
        self.assertEqual(self.ladder(0, 3000), [(720, 59.94, 3000), (540, 29.97, 2500)] + low)
        self.assertEqual(self.ladder(0, 1000), [(480, 29.97, 1000), (360, 29.97, 800)])
        self.assertEqual(self.ladder(0, 500), [(360, 29.97, 500)])
        self.assertEqual(self.ladder(480, 0), low)
        self.assertEqual(self.ladder(1080, 2000), [(540, 29.97, 2000)] + low)   # both given: each holds
        self.assertEqual(self.ladder(481, 8000), [(480, 29.97, 2500)] + low)    # an even height
        self.assertEqual(self.ladder(2160, 0)[0], (1080, 59.94, 8000))
        self.assertEqual(self.ladder(0, 8000, (720, 50)), [(720, 50, 4500), (540, 25, 2500), (480, 25, 1500), (360, 25, 800)])
        self.assertEqual(self.ladder(0, 8000, (720, 29.97))[0], (720, 29.97, 4500))   # the preset stays a maximum

    def test_no_step_has_more_than_the_preset(self):
        presets = extract("hlsloop", {"TCP"}, {})["TCP"]
        for (name, preset), limit, dolby in itertools.product(presets.items(), ((0, 50000), (2160, 0), (0, 8000)), (True, False)):
            for step in quality.steps(limit, *preset, dolby):
                self.assertLessEqual(step["video"], float(preset[2][:-1]) * 1000, (name, limit))
        self.assertEqual(quality.steps((0, 12000), *presets["1080p30"], False)[0]["video"], 4500)

    def test_no_step_passes_a_bound(self):
        for height, kbps in itertools.product((0, 144, 333, 480, 720, 1080, 2160), (0, 500, 1000, 2999, 3000, 50000)):
            for preset, dolby in itertools.product(((1080, 59.94), (720, 25)), (False, True)):
                if not height and not kbps:
                    continue
                limit = (height, kbps)
                ladder = quality.steps(limit, *preset, "6M", dolby and quality.surround(limit))
                for a, b in zip(ladder, ladder[1:]):
                    self.assertGreater(a["kbps"], b["kbps"])
                for s in ladder:
                    self.assertLessEqual(s["height"], min(height or 9999, preset[0]))
                    self.assertLessEqual(s["kbps"], kbps or 8000)
                    self.assertLess(s["video"] + s["audio"], s["kbps"])
                    self.assertGreater(s["video"], 200)

    def test_sound(self):
        self.assertEqual([s["audio"] for s in quality.steps((0, 8000), 1080, 59.94, "6M", True)], [640, 640, 384, 384, 192])
        self.assertEqual([s["audio"] for s in quality.steps((0, 8000), 1080, 59.94, "6M", False)], [192, 192, 128, 128, 96])
        for limit, dolby in (((0, 3000), True), ((720, 0), True), ((1080, 8000), True), ((0, 2999), False), ((480, 0), False),
                             ((719, 8000), False), ((1080, 2000), False)):
            self.assertIs(quality.surround(limit), dolby, limit)

    def test_parse(self):
        self.assertEqual(quality.parse(quality.text(720, None)), (720, 0))
        self.assertEqual(quality.parse(quality.text(None, 3000)), (0, 3000))
        for bad in (None, "", "0:0", "x", "1:2:3"):
            self.assertIsNone(quality.parse(bad), bad)


def pes(at, dts=None, sid=0xE0):
    def mark(t, tag):
        v = int(t * 90000)
        return bytes([tag << 4 | v >> 29 & 14 | 1, v >> 22 & 255, v >> 14 & 254 | 1, v >> 7 & 255, v << 1 & 254 | 1])
    body = b"\0\0\1" + bytes([sid, 0, 0, 0x80, 0xC0 if dts is not None else 0x80, 10 if dts is not None else 5]) \
        + mark(at, 3 if dts is not None else 2) + (mark(dts, 1) if dts is not None else b"")
    return (b"G\x41\0\x10" + body).ljust(188, b"\xff")


class LastTimeTest(unittest.TestCase):
    def test_newest_start_in_a_chunk_cut_anywhere(self):
        data = pes(5.0) + pes(6.5, dts=6.4) + b"G\1\0\x10" + b"x" * 184
        self.assertAlmostEqual(quality.last_time(data, 0), 6.4, 3)
        self.assertAlmostEqual(quality.last_time(b"zzz" + data + data[:50], 3), 6.4, 3)
        self.assertAlmostEqual(quality.last_time(pes(90000.25, sid=0xC0), 0), 90000.25, 3)
        self.assertIsNone(quality.last_time(b"G\1\0\x10" + b"x" * 184, 0))
        self.assertIsNone(quality.last_time(b"", 0))


class Link:
    """A connection of `kbps` that takes what coax sends in lumps of `lump` bytes, and a player with a full buffer when
    kbps is None (it reads at real time). The steps' bitrates are what is sent."""

    def __init__(self, limit=(0, 8000), at=0.0, **kw):
        self.v = quality.Viewer(quality.steps(limit, 1080, 59.94, "6M", False), **kw)
        self.now, self.pts, self.owed, self.moves = 1000.0, at, 0.0, []
        self.v.encoder(self.v.step)
        self.sending = self.v.step

    def write(self, took, wall, size=65536):
        rate = self.v.ladder[self.sending]["kbps"] * 125.0
        self.now += wall
        self.pts += size / rate
        if self.v.sent(self.now, took, self.pts % quality.WR, size):
            self.moves.append((round(self.now - 1000), self.v.step))
            self.sending = self.v.step
            self.v.encoder(self.sending)

    def play(self, seconds, kbps=None, lump=0, coax=1.0):
        end = self.now + seconds
        while self.now < end:
            rate = self.v.ladder[self.sending]["kbps"] * 125.0
            real = 65536 / rate / coax
            if kbps is None or kbps * 125.0 >= rate * coax:
                self.write(0.0 if kbps else real, real)          # paced by coax, or by the player's full buffer
                continue
            self.owed += 65536
            if self.owed < lump:
                self.write(0.001, 0.001)
                continue
            took, self.owed = self.owed / (kbps * 125.0), 0.0
            self.write(took, took)

    def pause(self, seconds):
        self.write(seconds, seconds)


class SilentTest(unittest.TestCase):
    def test_lost_sound_is_counted_in_video_sent(self):
        """However long the viewer keeps the pump waiting: slow all the time, it still gets the sound back; a pause is none."""
        from tests.test_engine_adapt import _pes_packet
        video, sound = _pes_packet(0xE0), _pes_packet(0xC0)
        for name in ENGINES:
            for wait, lost, restarts in ((0.0, 9, 0), (0.0, 12, 1), (3.0, 9, 0), (3.0, 12, 1)):
                v = quality.Viewer(quality.steps((0, 8000), 1080, 59.94, "6M", False))
                v.encoder(0)
                clock, kills = [1000.0], 0
                ns = {"mono": lambda: clock[0], "VIEWER": v}
                extract(name, ("AQ", "SK", "silent"), ns)
                for k in range(20 + lost):         # a second of video each, with sound for the first 20
                    kills += ns["silent"](1, sound if k < 20 else video)
                    clock[0] += 1 + wait
                    v.sent(clock[0], wait, float(k), 9999)
                v.sent(clock[0] + 300, 300.0, 20.0 + lost, 9999)       # a pause
                clock[0] += 300
                kills += ns["silent"](1, video) if lost < 9 else 0
                self.assertEqual(kills, restarts, (name, wait, lost))
            self.assertGreater(v.moved(v.ladder).seen, 25)             # goes on under another limit


class ViewerTest(unittest.TestCase):
    def test_a_good_connection_never_moves(self):
        link = Link()
        link.play(600, 20000)
        self.assertEqual(link.moves, [])

    def test_a_slow_one_goes_to_what_fits_and_back(self):
        link = Link()
        link.play(30, 20000)
        link.play(60, 3000)
        self.assertEqual([m[1] for m in link.moves], [2])           # 2500, at once, and it stays there
        self.assertLess(link.moves[0][0], 40)
        link.play(300, 20000)
        self.assertEqual([m[1] for m in link.moves], [2, 1, 0])
        self.assertGreaterEqual(link.moves[1][0], 90 + 0)
        self.assertGreaterEqual(link.moves[2][0] - link.moves[1][0], 60)

    def test_in_lumps_too(self):
        for lump in (300000, 1000000):
            link = Link()
            link.play(30, 20000)
            link.play(60, 2000, lump)
            self.assertTrue(link.moves and link.moves[0][0] < 50, (lump, link.moves))
            self.assertEqual(link.v.step, 3, (lump, link.moves))    # 1500

    def test_a_pause_is_not_a_slow_connection(self):
        for pause in (0.4, 0.9, 2, 5, 15, 300):
            link = Link()
            link.play(20, 20000)
            for _ in range(5):
                link.pause(pause)
                link.play(20)        # its buffer is full: every write waits, at real time
            self.assertEqual(link.moves, [], pause)

    def lumps(self, link, seconds, lump=300000):
        """A player with a full buffer through real sockets: the buffers empty, then fill at once (measured: 0.5 to 0.6 s
        at 4 Mbps, so seconds at the low steps)."""
        end = link.now + seconds
        while link.now < end:
            wait = lump / (link.v.ladder[link.sending]["kbps"] * 125.0)
            link.write(wait, wait)
            for _ in range(lump // 65536):
                link.write(0.001, 0.001)

    def test_a_player_that_reads_in_lumps_is_not_a_slow_connection(self):
        for step in range(5):
            link = Link(step=step)
            self.lumps(link, 58)
            self.assertEqual(link.moves, [], step)
            self.lumps(link, 400)
            self.assertEqual([m[1] for m in link.moves], list(range(step - 1, -1, -1)))     # and it goes up from any step
            for pause in (1, 3, 5, 9, 15):
                before = list(link.moves)
                link.pause(pause)
                self.lumps(link, 25)
                self.assertEqual(link.moves, before, (step, pause))

    def test_a_pause_that_lets_a_little_through_is_one_pause(self):
        """As measured: a TCP window probe takes a few packets 5 s into a pause."""
        for waits in ((5.05, 16.07), (5, 10, 20, 40, 60), (0.6, 4.7, 2)):
            link = Link(limit=(0, 4000))
            self.lumps(link, 20)
            for took in waits:
                link.write(took, took, 16168)
            self.lumps(link, 30)
            self.assertEqual(link.moves, [], waits)

    def test_a_pause_does_not_hide_a_connection_that_became_slow(self):
        link = Link()
        self.lumps(link, 20)
        link.pause(30)
        link.play(20, 3000)
        self.assertEqual([m[1] for m in link.moves], [2])

    def test_a_player_that_waits_once_at_the_start(self):
        link = Link()
        link.play(0.5, 20000)
        link.pause(4)
        link.play(60)
        self.assertEqual(link.moves, [])

    def test_a_player_that_reads_in_bursts_is_not_a_slow_connection(self):
        link = Link()
        link.play(20, 20000)
        for _ in range(10):
            link.pause(35)
            t = link.pts
            while link.pts - t < 35:
                link.write(0.005, 0.005)
        self.assertEqual(link.moves, [])

    def test_a_slow_provider_or_encoder_is_not_a_slow_connection(self):
        link = Link()
        link.play(120, 20000, coax=0.7)
        self.assertEqual(link.moves, [])

    def test_failed_attempts_wait_longer(self):
        link = Link()
        link.play(3000, 3000)
        ups = [t for (t, s), (_, was) in zip(link.moves[1:], link.moves) if s < was]
        gaps = [b - a for a, b in zip(ups, ups[1:])]
        self.assertTrue(all(b >= a - 2 for a, b in zip(gaps, gaps[1:])), gaps)
        self.assertGreater(gaps[-1], 600)
        self.assertLess(len(ups), 10)
        hold = link.v.hold
        link.play(1500, 20000)
        self.assertEqual((link.v.step, link.v.hold), (0, 60), hold)       # it recovered: a minute again

    def test_a_step_between_that_holds_does_not_shorten_the_wait(self):
        """At 2600, 4600 and 4800 a drop passes over a step the connection does carry."""
        for kbps in (2600, 3000, 4600, 4800):
            link = Link()
            link.play(2 * 3600, kbps)
            tops = [t for t, step in link.moves if step == min(s for _, s in link.moves[1:])]
            self.assertLess(len([t for t, _ in link.moves if t > 3600]), 20, kbps)
            self.assertGreater(tops[-1] - tops[-2], 600, kbps)
            self.assertEqual(link.v.hold, 600, kbps)

    def test_only_the_step_that_failed_waits_longer(self):
        link = Link()
        link.play(2400, 4600)                    # 40 minutes on the edge of the best step
        link.play(400, 20000)                    # then good, but for one dip
        link.play(15, 300)
        dip = link.now - 1000
        self.assertEqual(link.v.step, 4)
        link.play(900, 20000)
        self.assertEqual(link.v.step, 0)
        self.assertLess(next(t for t, step in link.moves if t > dip and step == 1) - dip, 240)

    def test_a_connection_that_got_worse_settles_again(self):
        link = Link()
        link.play(1500, 4600)
        link.play(7200, 2000)                    # now another step is the one that fails
        self.assertLess(len([t for t, _ in link.moves if t > 1500 + 3600]), 24)

    def test_a_step_that_failed_once_and_then_holds_ends_the_wait(self):
        link = Link()
        link.play(1500, 4600)
        self.assertGreater(link.v.hold, 200)
        link.play(1300, 20000)
        self.assertEqual((link.v.step, link.v.hold), (0, 60))

    def test_after_the_last_step_a_better_connection_counts_at_once(self):
        link = Link()
        link.play(300, 300)
        self.assertEqual(link.v.step, 4)
        link.play(80, 20000)
        self.assertEqual(link.v.step, 3)

    def test_the_clock_can_wrap(self):
        link = Link(at=quality.WR - 5)
        link.play(120)
        self.assertEqual(link.moves, [])


if __name__ == "__main__":
    unittest.main()
