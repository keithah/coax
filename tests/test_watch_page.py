"""The Watch player (app/web/pages/watch.js), run in Node with a fake MediaSource, video and fetch (skipped without Node)."""
import json
import os
import re
import shutil
import subprocess
import unittest

WEB = os.path.join(os.path.dirname(__file__), "..", "app", "web")
NODE = shutil.which("node") or ("/usr/local/bin/node" if os.path.exists("/usr/local/bin/node") else None)

# The init segment (ftyp + moov) of a fragmented MP4 made with
#   ffmpeg -f lavfi -i testsrc=size=320x240:rate=25 -f lavfi -i sine=r=48000 -t 1 -c:v libx264 -pix_fmt yuv420p
#          -profile:v high -c:a aac -ac 2 -movflags frag_keyframe+empty_moov+default_base_moof -f mp4
# ffprobe reads it as H.264 High (profile_idc 100 = 0x64), level 13 (0x0d): "avc1.64000d".
INIT = (
    "AAAAHGZ0eXBpc281AAACAGlzbzVpc282bXA0MQAABM1tb292AAAAbG12aGQAAAAAAAAAAAAAAAAAALuAAAAAAAABAAABAAAAAAAA"
    "AAAAAAAAAQAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAACAAAB8XRy"
    "YWsAAABcdGtoZAAAAAMAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAEAAAAAAAAA"
    "AAAAAAAAAEAAAAABQAAAAPAAAAAAAY1tZGlhAAAAIG1kaGQAAAAAAAAAAAAAAAAAADIAAAAAAFXEAAAAAAAtaGRscgAAAAAAAAAA"
    "dmlkZQAAAAAAAAAAAAAAAFZpZGVvSGFuZGxlcgAAAAE4bWluZgAAABR2bWhkAAAAAQAAAAAAAAAAAAAAJGRpbmYAAAAcZHJlZgAA"
    "AAAAAAABAAAADHVybCAAAAABAAAA+HN0YmwAAACsc3RzZAAAAAAAAAABAAAAnGF2YzEAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAB"
    "QADwAEgAAABIAAAAAAAAAAEUTGF2YzYzLjEuMTAxIGxpYngyNjQAAAAAAAAAAAAAAAAY//8AAAA2YXZjQwFkAA3/4QAZZ2QADazZ"
    "QUH7ARAAAAMAEAAAAwMg8UKZYAEABmjr48siwP34+AAAAAAQcGFzcAAAAAEAAAABAAAAEHN0dHMAAAAAAAAAAAAAABBzdHNjAAAA"
    "AAAAAAAAAAAUc3RzegAAAAAAAAAAAAAAAAAAABBzdGNvAAAAAAAAAAAAAAG/dHJhawAAAFx0a2hkAAAAAwAAAAAAAAAAAAAAAgAA"
    "AAAAAAAAAAAAAAAAAAAAAAABAQAAAAABAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAABW21kaWEA"
    "AAAgbWRoZAAAAAAAAAAAAAAAAAAAu4AAAAAAVcQAAAAAAC1oZGxyAAAAAAAAAABzb3VuAAAAAAAAAAAAAAAAU291bmRIYW5kbGVy"
    "AAAAAQZtaW5mAAAAEHNtaGQAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAAMpzdGJsAAAAfnN0"
    "c2QAAAAAAAAAAQAAAG5tcDRhAAAAAAAAAAEAAAAAAAAAAAACABAAAAAAu4AAAAAAADZlc2RzAAAAAAOAgIAlAAIABICAgBdAFQAA"
    "AAAB9AAAAfQABYCAgAURkFblAAaAgIABAgAAABRidHJ0AAAAAAAB9AAAAfQAAAAAEHN0dHMAAAAAAAAAAAAAABBzdHNjAAAAAAAA"
    "AAAAAAAUc3RzegAAAAAAAAAAAAAAAAAAABBzdGNvAAAAAAAAAAAAAABIbXZleAAAACB0cmV4AAAAAAAAAAEAAAABAAAAAAAAAAAA"
    "AAAAAAAAIHRyZXgAAAAAAAAAAgAAAAEAAAAAAAAAAAAAAAAAAABhdWR0YQAAAFltZXRhAAAAAAAAACFoZGxyAAAAAAAAAABtZGly"
    "YXBwbAAAAAAAAAAAAAAAACxpbHN0AAAAJKl0b28AAAAcZGF0YQAAAAEAAAAATGF2ZjYzLjEuMTAx"
)
MIME = 'video/mp4; codecs="avc1.64000d, mp4a.40.2"'
# An HEVC init segment cut to what codecOf reads: moov > trak > mdia > minf > stbl > stsd > hvc1 > hvcC (Main, level 93,
# as ffmpeg writes for libx265 720p).
HEVC_INIT = r"""
const box = (type, ...parts) => { const body = parts.flatMap((x) => Array.from(x)); const n = body.length + 8;
  return Uint8Array.from([n >>> 24, (n >> 16) & 255, (n >> 8) & 255, n & 255, ...Buffer.from(type), ...body]); };
const HEVC = box("moov", box("trak", box("mdia", box("minf", box("stbl", box("stsd", new Uint8Array(8),
  box("hvc1", new Uint8Array(78), box("hvcC", [1, 0x01, 0x60, 0, 0, 0, 0x90, 0, 0, 0, 0, 0, 93, 0xf0, 0, 0xfc, 0xfd, 0xf8, 0xf8, 0, 0, 0x0f, 0]))))))));
"""
DEFAULT = 'video/mp4; codecs="avc1.640028, mp4a.40.2"'


def read(*path):
    with open(os.path.join(WEB, *path), encoding="utf-8") as f:
        return f.read()


def plain(source):
    """A module as plain script: without its imports and exports."""
    return re.sub(r"^export ", "", re.sub(r"^import .*?;\n", "", source, flags=re.M | re.S), flags=re.M)


FAKES = r"""
const settle = async (n = 12) => { for (let i = 0; i < n; i++) await new Promise(setImmediate); };
const INIT = Uint8Array.from(Buffer.from(%(init)s, "base64"));
const chunk = (n, size = 16) => { const b = new Uint8Array(size); b[0] = n; return b; };
const aborted = () => Object.assign(new Error("The operation was aborted."), { name: "AbortError" });

// Elements that keep what is set on them.
const element = (tag) => ({ tagName: tag.toUpperCase(), children: [], attrs: {}, on: {}, hidden: false, className: "", textContent: "",
  appendChild(c) { this.children.push(c); return c; }, append(...cs) { this.children.push(...cs); },
  setAttribute(k, v) { this.attrs[k] = String(v); }, removeAttribute(k) { delete this.attrs[k]; if (k === "src") this.src = ""; },
  addEventListener(t, f) { (this.on[t] ||= []).push(f); }, removeEventListener(t, f) { this.on[t] = (this.on[t] || []).filter((g) => g !== f); },
  fire(t) { for (const f of this.on[t] || []) f({ type: t, target: this }); } });
const plays = [];
let refuse = 0;              // how many video.play() calls are refused (autoplay rules)
const video = Object.assign(element("video"), { currentTime: 0, paused: true, muted: false, src: "", videoWidth: 1280, videoHeight: 720,
  play() { plays.push({ muted: this.muted }); if (refuse > 0) { refuse--; return Promise.reject(Object.assign(new Error("no"), { name: "NotAllowedError" })); }
    this.paused = false; setImmediate(() => this.fire("playing")); return Promise.resolve(); },
  load() {}, getVideoPlaybackQuality: () => ({ droppedVideoFrames: 3, totalVideoFrames: 900 }) });
globalThis.document = { createElement: (tag) => (tag === "video" ? video : element(tag)) };
const windowOn = {};
globalThis.addEventListener = (t, f) => { (windowOn[t] ||= []).push(f); };
globalThis.removeEventListener = (t, f) => { windowOn[t] = (windowOn[t] || []).filter((g) => g !== f); };
URL.createObjectURL = () => "blob:fake";
URL.revokeObjectURL = () => {};

// MSE: an append or remove takes a turn of the event loop; each append adds FAKE.seconds of video to one buffered range.
const FAKE = { seconds: 2, start: 0 };
class FakeSourceBuffer {
  constructor(mime) { this.mime = mime; this.updating = false; this.appended = []; this.removed = []; this.range = null; this.on = {}; }
  get buffered() { const r = this.range; return { length: r ? 1 : 0, start: () => r[0], end: () => r[1] }; }
  addEventListener(t, f) { (this.on[t] ||= []).push(f); }
  busy(work) {
    if (this.updating) throw Object.assign(new Error("still updating"), { name: "InvalidStateError" });
    this.updating = true;
    setImmediate(() => { work(); this.updating = false; for (const f of this.on.updateend || []) f({ type: "updateend" }); });
  }
  appendBuffer(b) { this.busy(() => { this.range = this.range ? [this.range[0], this.range[1] + FAKE.seconds] : [FAKE.start, FAKE.start + FAKE.seconds]; }); this.appended.push(b[0]); }
  remove(a, b) { this.busy(() => { this.range = [Math.max(this.range[0], b), this.range[1]]; }); this.removed.push([a, b]); }
}
const sources = [];
class FakeMediaSource {
  constructor() { this.readyState = "closed"; this.on = {}; this.buffers = []; this.ended = false; sources.push(this);
    setImmediate(() => { this.readyState = "open"; for (const f of this.on.sourceopen || []) f({ type: "sourceopen" }); }); }
  addEventListener(t, f) { (this.on[t] ||= []).push(f); }
  removeEventListener(t, f) { this.on[t] = (this.on[t] || []).filter((g) => g !== f); }
  addSourceBuffer(mime) { const sb = new FakeSourceBuffer(mime); this.buffers.push(sb); return sb; }
  endOfStream() { this.ended = true; this.readyState = "ended"; }
}
globalThis.MediaSource = FakeMediaSource;

// fetch: /api/watch answers a body the test writes to (calls[i].body), unless `answer` gives something else.
const calls = [];
let answer = () => undefined;
const json = (status, body) => ({ ok: status < 400, status, json: async () => body, text: async () => JSON.stringify(body) });
let described = { state: "ended", reason: "engine_ended", how: "copied", source: { video: "h264", height: 720, fps: 59.94, audio: true } };
globalThis.fetch = (url, opts = {}) => {
  const call = { url, method: opts.method || "GET", keepalive: !!opts.keepalive, signal: opts.signal, sent: opts.body };
  calls.push(call);
  const own = answer(call);
  if (own !== undefined) return Promise.resolve(own);
  if (url.startsWith("/api/watch?")) {
    return new Promise((resolve, reject) => {
      if (opts.signal?.aborted) return reject(aborted());
      const body = new ReadableStream({ start(c) { call.body = c; } });
      opts.signal?.addEventListener("abort", () => { call.aborted = true; try { call.body.error(aborted()); } catch {} reject(aborted()); });
      resolve({ ok: true, status: 200, body });
    });
  }
  if (/\/stop$/.test(url)) return Promise.resolve(json(200, {}));
  if (url.startsWith("/api/watch/")) return Promise.resolve(json(200, described));
  return Promise.resolve(json(404, { error: "no such page" }));
};
const watches = () => calls.filter((c) => c.url.startsWith("/api/watch?"));
const stops = () => calls.filter((c) => /\/stop$/.test(c.url));
"""


@unittest.skipUnless(NODE, "node is not installed")
class WatchPageTests(unittest.TestCase):
    def run_js(self, body):
        script = FAKES % {"init": json.dumps(INIT)} + """
const { routes } = (() => { %s; return { routes }; })();
%s
(async () => { %s })().then((v) => { console.log(JSON.stringify(v)); process.exit(0); }, (e) => { console.error(e); process.exit(1); });
""" % (plain(read("api.js")), plain(read("pages", "watch.js")), body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    # ---- the codec string
    def test_codec_from_the_init_segment(self):
        got = self.run_js("""
const whole = new Uint8Array(INIT.length + 64); whole.set(INIT); whole.set([0, 0, 0, 64, 109, 111, 111, 102], INIT.length);
return [codecOf(INIT), mimeFor(INIT), mimeFor(whole), mimeFor(INIT.slice(0, 600)), mimeFor(chunk(1, 4000)), mimeFor(new Uint8Array(0))];""")
        self.assertEqual(got, ["avc1.64000d", MIME, MIME, DEFAULT, DEFAULT, DEFAULT])

    def test_codec_waits_for_an_init_segment_split_across_reads(self):
        got = self.run_js("""
const p = createPlayer();
await new Promise((r) => { p.play({ row: "c:1" }); settle().then(r); });
const w = watches()[0];
w.body.enqueue(INIT.slice(0, 600)); await settle();
const early = sources[0].buffers.length;
w.body.enqueue(INIT.slice(600)); w.body.enqueue(chunk(9)); await settle(20);
return [early, sources[0].buffers[0].mime, p.state];""")
        self.assertEqual(got, [0, MIME, "playing"])

    def test_a_stream_that_ends_inside_its_init_segment_still_plays_what_came(self):
        got = self.run_js("""
const p = createPlayer();
await new Promise((r) => { p.play({ row: "c:1" }); settle().then(r); });
const w = watches()[0];
w.body.enqueue(INIT.slice(0, 600)); await settle();
w.body.close(); await settle(20);
return [sources[0].buffers[0].mime, sources[0].buffers[0].appended.length, sources[0].ended];""")
        self.assertEqual(got, [DEFAULT, 1, True])

    def test_room_waits_while_the_queue_is_full(self):
        got = self.run_js("""
const ms = new FakeMediaSource(); await settle();
const f = feeder(ms, "video/mp4", { video: { currentTime: 0, paused: false } });
for (let i = 1; i <= 12; i++) f.push(chunk(i));
let free = false; f.room().then(() => { free = true; });
await new Promise(setImmediate);
const before = free;
await settle(40);
return [before, free];""")
        self.assertEqual(got, [False, True])

    def test_a_status_that_never_answers_does_not_hold_the_end(self):
        got = self.run_js("""
answer = (call) => /^\\/api\\/watch\\/[^/?]+$/.test(call.url)
  ? new Promise((_, reject) => call.signal?.addEventListener("abort", () => reject(aborted()))) : undefined;
const p = createPlayer();
await new Promise((r) => { p.play({ row: "c:1" }); settle().then(r); });
watches()[0].body.enqueue(INIT); await settle();
watches()[0].body.close();
await new Promise((r) => setTimeout(r, 3500)); await settle();
return [p.state, stops().length];""")
        self.assertEqual(got, ["ended", 1])

    # ---- the feeder
    def test_chunks_are_appended_in_order_one_at_a_time(self):
        got = self.run_js("""
const ms = new FakeMediaSource(); await settle();
const f = feeder(ms, "video/mp4", { video: { currentTime: 0, paused: false } });
for (let i = 1; i <= 8; i++) f.push(chunk(i));
f.end();
await settle(40);
return [ms.buffers[0].appended, ms.buffers[0].mime, ms.ended];""")
        self.assertEqual(got, [[1, 2, 3, 4, 5, 6, 7, 8], "video/mp4", True])

    def test_trims_to_the_last_minute(self):
        got = self.run_js("""
const ms = new FakeMediaSource(); await settle();
const v = { paused: false, get currentTime() { const r = ms.buffers[0]?.range; return r ? r[1] - 1 : 0; }, set currentTime(t) {} };
const f = feeder(ms, "video/mp4", { video: v });
let most = 0;
for (let i = 1; i <= 50; i++) { f.push(chunk(i)); await settle(3); const r = ms.buffers[0].range; most = Math.max(most, r[1] - r[0]); }
await settle(20);
const sb = ms.buffers[0];
return { appended: sb.appended.length, removed: sb.removed, range: sb.range, most };""")
        self.assertEqual(got["appended"], 50)
        self.assertTrue(got["removed"])
        start, end = got["range"]
        self.assertLessEqual(end - start, 66)
        self.assertGreaterEqual(end - start, 60)
        for a, b in got["removed"]:
            self.assertLess(a, b)
        self.assertLessEqual(got["most"], 68)

    def test_jumps_to_near_the_newest_when_ten_seconds_behind(self):
        got = self.run_js("""
const run = async (start, paused) => {
  FAKE.start = start;
  const ms = new FakeMediaSource(); await settle();
  const jumps = []; let at = 0;
  const v = { paused, get currentTime() { return at; }, set currentTime(t) { at = t; jumps.push(t); } };
  const f = feeder(ms, "video/mp4", { video: v });
  for (let i = 1; i <= 7; i++) { f.push(chunk(i)); await settle(3); }
  return jumps;
};
return [await run(0, false), await run(1000, false), await run(0, true)];""")
        # 12 s buffered and still at 0: to 12 - 3. A first fragment at 1000 s: to its start, and on from there when it
        # stalls. Paused: no stall to chase.
        self.assertEqual(got, [[9], [1000, 1009], []])

    # ---- reason texts
    def test_reason_texts(self):
        got = self.run_js("""
return [
  reasonText("no_line", { provider: "Acme TV", message: "every line of this provider is busy" }),
  reasonText("no_line", { message: "every line of this provider is busy" }),
  reasonText("no_line"),
  reasonText("taken"), reasonText("no_video"), reasonText("dvr", { message: "Channels DVR did not answer" }), reasonText("browser"),
  reasonText("engine_ended"), reasonText("engine_ended", { message: "the stream did not start" }),
  reasonText("cannot_play", { message: "this row has nothing coax can play" }),
  reasonText("stopped", { message: "this watch was stopped" }),
  reasonText("something_new"), reasonText("something_new", { message: "Base URL missing." }),
];""")
        self.assertEqual(got, [
            "Every line of Acme TV is busy.", "Every line of this provider is busy.", "Every line of this provider is busy.",
            "The line was needed for a TV or a recording.", "The stream stopped sending video.", "Channels DVR did not answer.",
            "This browser cannot play video here.",
            "The stream ended.", "The stream did not start.", "This row has nothing coax can play.", "",
            "The stream ended.", "Base URL missing.",
        ])

    def test_how_it_plays(self):
        got = self.run_js("""
return [howText({ how: "copied", source: { video: "h264" } }), howText({ how: "converted (GPU)", source: { video: "mpeg2video" } }),
  howText({ how: "converted (CPU)", source: { video: "hevc" } }), howText({ how: "", source: {} }), howText(null)];""")
        self.assertEqual(got, ["Repackaged for the browser by coax", "Converted from MPEG-2 on the GPU",
                               "Converted from HEVC on the CPU", "", ""])

    def test_watch_ids(self):
        got = self.run_js("""
const a = createPlayer().wid, b = createPlayer().wid;
const saved = globalThis.crypto; Object.defineProperty(globalThis, "crypto", { value: { getRandomValues: saved.getRandomValues.bind(saved) }, configurable: true });
const c = newWid();
Object.defineProperty(globalThis, "crypto", { value: undefined, configurable: true });
const d = newWid();
return [a, b, c, d];""")
        for wid in got:
            self.assertRegex(wid, r"^[A-Za-z0-9-]{8,40}$")
        self.assertEqual(len(set(got)), 4)

    # ---- the player
    def test_hevc_codec_and_support(self):
        got = self.run_js(HEVC_INIT + """
return [codecOf(HEVC), playsHevc({ isTypeSupported: () => true }), playsHevc({ isTypeSupported: (t) => !t.includes("hvc1.2") }),
  playsHevc({})];""")
        self.assertEqual(got, ["hvc1.1.6.L93.90", True, False, False])

    def test_hevc_that_fails_plays_again_converted(self):
        got = self.run_js(HEVC_INIT + """
FakeMediaSource.isTypeSupported = () => true;
const real = FakeMediaSource.prototype.addSourceBuffer;
FakeMediaSource.prototype.addSourceBuffer = function (mime) { if (mime.includes("hvc1")) throw new Error("no"); return real.call(this, mime); };
const p = createPlayer();
p.play({ row: "c:1", feed: { provider: "p1", stream_id: "5" } }); await settle();
watches()[0].body.enqueue(HEVC); await settle(30);
const second = watches()[1];
second.body.enqueue(INIT); await settle();
const stopped = stops().length;
p.play({ row: "c:2" }); await settle();
return { urls: watches().map((w) => /hevc=1/.test(w.url)), stops: stopped };""")
        self.assertEqual(got["urls"], [True, False, False])
        self.assertEqual(got["stops"], 1)

    def test_hevc_the_decoder_rejects_plays_again_converted(self):
        got = self.run_js(HEVC_INIT + """
FakeMediaSource.isTypeSupported = () => true;
video.play = () => Promise.resolve();
const p = createPlayer();
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(HEVC); await settle(30);
video.error = { code: 3 }; video.fire("error"); await settle(30);
return watches().map((w) => /hevc=1/.test(w.url));""")
        self.assertEqual(got, [True, False])

    def test_h264_that_fails_is_not_blamed_on_hevc(self):
        got = self.run_js("""
FakeMediaSource.isTypeSupported = () => true;
FakeMediaSource.prototype.addSourceBuffer = function () { throw new Error("no"); };
const p = createPlayer(); const states = []; p.onState((s) => states.push(s));
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle(30);
return { gets: watches().length, last: states[states.length - 1] };""")
        self.assertEqual(got["gets"], 1)
        self.assertEqual(got["last"], {"state": "ended", "text": "This browser could not play this video."})

    def test_play_fetches_and_plays(self):
        got = self.run_js("""
const p = createPlayer(); const states = []; p.onState((s) => states.push(s));
let done = false; const playing = p.play({ row: "c:1", feed: { provider: "p 2", stream_id: "9/1" } }).then(() => { done = true; });
await settle();
const w = watches()[0];
const before = done;
w.body.enqueue(INIT); w.body.enqueue(chunk(9));
await settle(); await playing;
return { url: w.url, wid: p.wid, before, done, states, mime: sources[0].buffers[0].mime, appended: sources[0].buffers[0].appended.length,
  plays, src: video.src, video: p.el.children.includes(video), stats: p.stats() };""")
        self.assertEqual(got["url"], "/api/watch?row=c%%3A1&provider=p%%202&stream_id=9%%2F1&wid=%s&format=mp4&seq=1" % got["wid"])
        self.assertFalse(got["before"])
        self.assertTrue(got["done"])
        self.assertEqual([s["state"] for s in got["states"]], ["loading", "playing"])
        self.assertEqual(got["mime"], MIME)
        self.assertEqual(got["appended"], 2)
        self.assertEqual(got["plays"], [{"muted": False}])
        self.assertEqual(got["src"], "blob:fake")
        self.assertTrue(got["video"])
        stats = got["stats"]
        self.assertEqual((stats["width"], stats["height"], stats["dropped"]), (1280, 720, 3))
        self.assertEqual(stats["how"], "Repackaged for the browser by coax")
        self.assertEqual((stats["video"], stats["fps"]), ("h264", 59.94))
        self.assertIn("buffer", stats)
        self.assertIn("kbps", stats)

    def test_play_while_playing_stops_the_first_before_the_second_fetch(self):
        got = self.run_js("""
const p = createPlayer();
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
let release; answer = (c) => (/\\/stop$/.test(c.url) ? new Promise((r) => { release = () => r(json(200, {})); }) : undefined);
const second = p.play({ row: "c:2" }); await settle();
const whileStopping = { aborted: !!watches()[0].aborted, stops: stops().length, watches: watches().length };
release(); await settle();
watches()[1].body.enqueue(INIT); await second;
return { whileStopping, order: calls.filter((c) => c.url.startsWith("/api/watch?") || /\\/stop$/.test(c.url)).map((c) => [c.method, c.url.split("?")[1]?.split("&")[0] || "stop", c.keepalive]),
  sources: sources.length };""")
        self.assertEqual(got["whileStopping"], {"aborted": True, "stops": 1, "watches": 1})
        self.assertEqual(got["order"], [["GET", "row=c%3A1", False], ["POST", "stop", True], ["GET", "row=c%3A2", False]])
        self.assertEqual(got["sources"], 2)

    HELD_STOPS = """
// Stop POSTs wait until the test releases them; each GET /api/watch records which stops had been released by then.
const held = [];
let released = 0;
answer = (c) => {
  if (/\\/stop$/.test(c.url)) return new Promise((r) => held.push(() => { released++; r(json(200, {})); }));
  if (c.url.startsWith("/api/watch?")) c.releasedBefore = released;
  return undefined;
};
const release = async () => { while (held.length) { held.shift()(); await settle(); } };
"""

    def test_stop_then_play_waits_for_the_stop(self):
        got = self.run_js(self.HELD_STOPS + """
const p = createPlayer();
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
p.stop(); const second = p.play({ row: "c:2" }); await settle();
const waiting = { stops: stops().length, watches: watches().length };
await release();
watches()[1].body.enqueue(INIT); await second;
return { waiting, releasedBefore: watches()[1].releasedBefore, stops: stops().length };""")
        self.assertEqual(got["waiting"], {"stops": 1, "watches": 1})
        self.assertEqual(got["releasedBefore"], 1)

    def test_quick_plays_never_overlap_a_stop(self):
        got = self.run_js(self.HELD_STOPS + """
const p = createPlayer();
let open = 0, most = 0;
const inner = globalThis.fetch;
globalThis.fetch = (url, opts) => {
  if (url.startsWith("/api/watch?")) { open++; most = Math.max(most, open); opts.signal?.addEventListener("abort", () => open--); }
  return inner(url, opts);
};
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
p.play({ row: "c:2" }); await settle();
p.play({ row: "c:3" }); await settle();
await release(); await settle();
const last = watches().at(-1); last.body.enqueue(INIT); await settle();
return { rows: watches().map((w) => w.url.split("&")[0]), before: watches().map((w) => w.releasedBefore), stops: stops().length, most, state: p.state };""")
        # c:2 was overtaken before its fetch; c:3 starts only after every stop POST before it was answered.
        self.assertEqual(got["rows"], ["/api/watch?row=c%3A1", "/api/watch?row=c%3A3"])
        self.assertEqual(got["before"][-1], got["stops"])
        self.assertEqual(got["most"], 1)
        self.assertEqual(got["state"], "playing")

    def test_a_stop_that_never_answers_does_not_block_the_next_play(self):
        got = self.run_js("""
const waits = [];
AbortSignal.timeout = (ms) => { waits.push(ms); const c = new AbortController(); setTimeout(() => c.abort(), 5); return c.signal; };
answer = (c) => (/\\/stop$/.test(c.url) ? new Promise(() => {}) : undefined);
const p = createPlayer();
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
const second = p.play({ row: "c:2" });
await new Promise((r) => setTimeout(r, 30)); await settle();
watches()[1]?.body.enqueue(INIT); await settle();
return { waits, watches: watches().length, state: p.state, stopSignal: !!stops()[0].signal };""")
        self.assertEqual(got["watches"], 2)
        self.assertEqual(got["state"], "playing")
        self.assertTrue(got["waits"])
        self.assertTrue(all(0 < ms <= 5000 for ms in got["waits"]))
        self.assertTrue(got["stopSignal"])

    def test_playing_is_published_when_the_video_plays_not_when_bytes_are_fed(self):
        got = self.run_js("""
const p = createPlayer(); const states = [];
p.onState((s) => states.push(s.state));
video.play = function () { plays.push({ muted: this.muted }); return Promise.resolve(); };   // plays, but says nothing yet
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
const before = [...states];
video.fire("playing"); await settle();
return { before, after: states };""")
        self.assertEqual(got["before"], ["loading"])
        self.assertEqual(got["after"], ["loading", "playing"])

    def test_stop_during_a_pending_replacement_ends_the_state(self):
        got = self.run_js("""
const p = createPlayer(); const states = [];
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
let release; answer = (c) => (/\\/stop$/.test(c.url) ? new Promise((r) => { release = () => r(json(200, {})); }) : undefined);
p.onState((s) => states.push(s.state));
p.play({ row: "c:2" }); await settle();     // waits for the first watch's stop
const stopped = p.stop(); await settle();
const during = [p.state, video.controls, [...states]];
release(); await stopped; await settle();
return { during, watches: watches().length, state: p.state };""")
        self.assertEqual(got["during"], ["ended", False, ["ended"]])
        self.assertEqual(got["watches"], 1)
        self.assertEqual(got["state"], "ended")

    def test_stop_aborts_and_posts_stop(self):
        got = self.run_js("""
const p = createPlayer(); const states = []; p.onState((s) => states.push(s));
p.play({ row: "s:p1/77" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
await p.stop(); await settle();
const s = stops()[0];
return { aborted: !!watches()[0].aborted, stop: [s.method, s.url, s.keepalive, s.sent], wid: p.wid, last: states.at(-1), src: video.src, watches: watches().length, controls: video.controls };""")
        self.assertTrue(got["aborted"])
        self.assertEqual(got["stop"], ["POST", "/api/watch/%s/stop" % got["wid"], True, '{"seq":1}'])
        self.assertEqual(got["last"], {"state": "ended", "text": ""})
        self.assertEqual(got["src"], "")
        self.assertEqual(got["watches"], 1)
        self.assertFalse(got["controls"])

    def test_each_play_sends_a_higher_seq_on_its_get_and_its_stop(self):
        # coax ignores a GET or a stop of this wid with a lower seq than the watch it has: a late request of an
        # earlier play cannot end a newer one.
        got = self.run_js("""
const p = createPlayer();
for (const row of ["c:1", "c:2", "c:3"]) {
  const playing = p.play({ row }); await settle();
  watches().at(-1).body.enqueue(INIT); await playing; await settle();
}
await p.stop(); await settle();
const seqOf = (url) => new URLSearchParams(url.split("?")[1]).get("seq");
return { gets: watches().map((c) => seqOf(c.url)), stops: stops().map((c) => JSON.parse(c.sent).seq),
  order: calls.filter((c) => c.url.startsWith("/api/watch?") || /\\/stop$/.test(c.url)).map((c) => c.method) };""")
        self.assertEqual(got["gets"], ["1", "2", "3"])
        self.assertEqual(got["stops"], [1, 2, 3])
        self.assertEqual(got["order"], ["GET", "POST", "GET", "POST", "GET", "POST"])

    def test_errors_before_the_first_byte(self):
        got = self.run_js("""
const out = [];
for (const [status, body, provider] of [[503, { error: "every line of this provider is busy", reason: "no_line" }, "Acme TV"],
    [503, { error: "every line of this provider is busy", reason: "no_line" }, ""],
    [503, { error: "Channels DVR did not answer", reason: "dvr" }, ""],
    [409, { error: "this row has nothing coax can play", reason: "cannot_play" }, ""]]) {
  answer = (c) => (c.url.startsWith("/api/watch?") ? json(status, body) : undefined);
  const p = createPlayer(); const states = []; p.onState((s) => states.push(s));
  await p.play({ row: "s:p1/77", provider });
  out.push(states.at(-1));
}
return out;""")
        self.assertEqual(got, [
            {"state": "ended", "text": "Every line of Acme TV is busy."},
            {"state": "ended", "text": "Every line of this provider is busy."},
            {"state": "ended", "text": "Channels DVR did not answer."},
            {"state": "ended", "text": "This row has nothing coax can play."},
        ])

    def test_a_stream_the_server_ends_says_why(self):
        got = self.run_js("""
const out = [];
for (const reason of ["taken", "no_video", "engine_ended"]) {
  described = { state: "ended", reason, how: "copied", source: {} };
  const p = createPlayer(); const states = []; p.onState((s) => states.push(s));
  const n = watches().length;
  await new Promise((r) => { p.play({ row: "c:1" }); settle().then(r); });
  watches()[n].body.enqueue(INIT); await settle();
  watches()[n].body.close(); await settle(20);
  out.push(states.at(-1));
}
return { out, asked: calls.filter((c) => c.method === "GET" && /^\\/api\\/watch\\/[^/?]+$/.test(c.url)).length > 0, ended: sources.every((s) => s.ended) };""")
        self.assertEqual(got["out"], [
            {"state": "ended", "text": "The line was needed for a TV or a recording."},
            {"state": "ended", "text": "The stream stopped sending video."},
            {"state": "ended", "text": "The stream ended."},
        ])
        self.assertTrue(got["asked"])
        self.assertTrue(got["ended"])

    def test_no_media_source_says_the_browser_cannot_play(self):
        got = self.run_js("""
globalThis.MediaSource = undefined;
const p = createPlayer(); const states = []; p.onState((s) => states.push(s));
await p.play({ row: "c:1" });
return { states, fetched: calls.length };""")
        self.assertEqual(got, {"states": [{"state": "ended", "text": "This browser cannot play video here."}], "fetched": 0})

    def test_managed_media_source_when_media_source_is_missing(self):
        got = self.run_js("""
globalThis.MediaSource = undefined;
let made = 0; globalThis.ManagedMediaSource = class extends FakeMediaSource { constructor() { super(); made++; } };
const p = createPlayer();
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
return { made, remote: video.disableRemotePlayback, state: p.state };""")
        self.assertEqual(got, {"made": 1, "remote": True, "state": "playing"})

    def test_autoplay_refused_mutes_and_offers_unmute(self):
        got = self.run_js("""
refuse = 1;
const p = createPlayer();
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
const button = p.el.children.find((c) => /watch-unmute/.test(c.className));
const shown = !button.hidden, muted = video.muted;
button.fire("click");
return { plays, shown, muted, after: [video.muted, button.hidden], text: button.textContent };""")
        self.assertEqual(got["plays"], [{"muted": False}, {"muted": True}])
        self.assertTrue(got["shown"])
        self.assertTrue(got["muted"])
        self.assertEqual(got["after"], [False, True])
        self.assertEqual(got["text"], "Unmute")

    def test_pagehide_posts_stop_with_keepalive(self):
        got = self.run_js("""
const p = createPlayer();
for (const f of windowOn.pagehide || []) f({ type: "pagehide" });
const idle = stops().length;
p.play({ row: "c:1" }); await settle();
watches()[0].body.enqueue(INIT); await settle();
for (const f of windowOn.pagehide || []) f({ type: "pagehide" });
await settle();
return { idle, stops: stops().map((s) => [s.url, s.keepalive]), wid: p.wid, aborted: !!watches()[0].aborted };""")
        self.assertEqual(got["idle"], 0)
        self.assertEqual(got["stops"], [["/api/watch/%s/stop" % got["wid"], True]])
        self.assertTrue(got["aborted"])

    def test_fullscreen(self):
        got = self.run_js("""
const p = createPlayer(); const seen = [];
p.el.requestFullscreen = () => { seen.push("element"); return Promise.resolve(); };
video.webkitEnterFullscreen = () => seen.push("video");
p.fullscreen();
delete p.el.requestFullscreen;
p.fullscreen();
return seen;""")
        self.assertEqual(got, ["element", "video"])


@unittest.skipUnless(NODE, "node is not installed")
class WatchTabTests(unittest.TestCase):
    """The own-tab page (app/web/pages/watchpage.js): #/watch/<row>?provider=<p>&stream_id=<s> (or device, number)."""

    def run_js(self, body):
        script = FAKES % {"init": json.dumps(INIT)} + """
const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const { routes, api } = (() => { %s; return { routes, api }; })();
%s
%s
const makeRoot = () => { const slot = element("div"); const root = element("div"); root.innerHTML = ""; root.slot = slot;
  root.querySelector = (q) => (q === ".wp-slot" ? slot : null); return root; };
const info = { name: "Raccoon <b>Network</b>", logo: "/logo.png", line: "Cats", feeds: [{ index: 0, kind: "stream", label: "Main Provider", provider: "p1", stream_id: "5" },
  { index: 1, kind: "stream", label: "Backup", provider: "p 2", stream_id: "9/1" }] };
(async () => { %s })().then((v) => { console.log(JSON.stringify(v)); process.exit(0); }, (e) => { console.error(e); process.exit(1); });
""" % (plain(read("api.js")), plain(read("pages", "watch.js")), plain(read("pages", "watchpage.js")), body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    def test_hash_parsing(self):
        got = self.run_js("""
return [parseHash("#/watch/" + encodeURIComponent("dvr:1/x:2") + "?feed=3"), parseHash("#/watch/abc"), parseHash("#/watch/abc?feed=zz"),
  parseHash("#/watch/abc?feed=-2"), parseHash("#/watch/%E0%A4%A"), parseHash("#/watch/"), parseHash("#/watch/a%3Fb?x=1&feed=4"),
  parseHash("#/watch/abc?provider=p%202&stream_id=9%2F1"), parseHash("#/watch/abc?device=HDHR&number=5.1"),
  parseHash("#/watch/abc?provider=p1"), parseHash("#/watch/abc?device=HDHR&stream_id=1")];""")
        self.assertEqual(got, [{"row": "dvr:1/x:2", "feed": 3, "ident": None}, {"row": "abc", "feed": None, "ident": None},
                               {"row": "abc", "feed": None, "ident": None}, {"row": "abc", "feed": None, "ident": None},
                               {"row": "%E0%A4%A", "feed": None, "ident": None}, {"row": "", "feed": None, "ident": None},
                               {"row": "a?b", "feed": 4, "ident": None},
                               {"row": "abc", "feed": None, "ident": {"provider": "p 2", "stream_id": "9/1"}},
                               {"row": "abc", "feed": None, "ident": {"device": "HDHR", "number": "5.1"}},
                               {"row": "abc", "feed": None, "ident": None}, {"row": "abc", "feed": None, "ident": None}])

    def test_plays_on_mount_and_stops_on_unmount(self):
        got = self.run_js("""
globalThis.location = { hash: "#/watch/" + encodeURIComponent("c:1/2") + "?provider=p%202&stream_id=9%2F1" };
answer = (c) => (c.url.startsWith("/api/guide/watch") ? json(200, info) : undefined);
const root = makeRoot();
await mount(root);
await settle();
const w = watches()[0];
const html = root.innerHTML;
unmount();
await settle();
return { guide: calls[0].url, watch: w && w.url.replace(/wid=[^&]+/, "wid=W"), html, shown: root.slot.children.length, aborted: !!w.aborted, stops: stops().length };""")
        self.assertEqual(got["guide"], "/api/guide/watch?row=c%3A1%2F2")
        self.assertEqual(got["watch"], "/api/watch?row=c%3A1%2F2&provider=p%202&stream_id=9%2F1&wid=W&format=mp4&seq=1")
        self.assertIn("Raccoon &lt;b&gt;Network&lt;/b&gt;", got["html"])
        self.assertIn("Cats", got["html"])
        self.assertEqual(got["shown"], 1)
        self.assertTrue(got["aborted"])
        self.assertEqual(got["stops"], 1)

    def test_a_feed_that_is_gone_plays_nothing_else(self):
        got = self.run_js("""
const out = [];
for (const hash of ["?provider=p3&stream_id=1", "?feed=5", "?device=HDHR&number=5", ""]) {
  globalThis.location = { hash: "#/watch/c%3A1" + hash };
  answer = (c) => (c.url.startsWith("/api/guide/watch") ? json(200, info) : undefined);
  const before = watches().length, root = makeRoot();
  await mount(root);
  await settle();
  out.push([watches().length - before, root.slot.innerHTML]);
  unmount();
  await settle();
}
return out;""")
        for started, html in got[:3]:
            self.assertEqual(started, 0)
            self.assertIn("This feed is no longer available.", html)
        self.assertEqual(got[3][0], 1)        # no feed named: the first one plays

    def test_unknown_row_shows_the_message(self):
        got = self.run_js("""
globalThis.location = { hash: "#/watch/nope" };
answer = (c) => (c.url.startsWith("/api/guide/watch") ? json(404, { error: "That row is not in the guide <i>" }) : undefined);
const root = makeRoot();
await mount(root);
await settle();
unmount();
return { html: root.innerHTML, watches: watches().length };""")
        self.assertIn("That row is not in the guide &lt;i&gt;", got["html"])
        self.assertEqual(got["watches"], 0)

    def test_unmount_before_the_row_answers_never_plays(self):
        got = self.run_js("""
globalThis.location = { hash: "#/watch/a" };
let release;
const inner = globalThis.fetch;
globalThis.fetch = (url, o) => (url.startsWith("/api/guide/watch") ? new Promise((resolve) => { release = () => resolve(json(200, info)); }) : inner(url, o));
const m = mount(makeRoot());
await settle();
unmount();
release();
await m; await settle();
return { watches: watches().length };""")
        self.assertEqual(got["watches"], 0)

    def test_app_routes_the_page_without_the_nav(self):
        app = read("app.js")
        self.assertIn('id: "watch"', app)
        self.assertIn("pages/watchpage.js", app)
        self.assertIn("watch-only", app)
        self.assertIn(".watch-only", read("app.css"))

    def test_the_dialog_buttons(self):
        guide = read("pages", "guide.js")
        self.assertIn("stopPlayer();", guide)
        self.assertIn("`#/watch/${encodeURIComponent(W.key)}?${Object.entries(feedIdent(feed))", guide)
        self.assertIn("routes.watchM3u({ row: W.key, ...feedIdent(W.info.feeds[W.feed]) })", guide)


if __name__ == "__main__":
    unittest.main()
