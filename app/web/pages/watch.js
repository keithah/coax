// Watch: the browser player of the Guide page. coax repackages a live feed as fragmented MP4 (H.264, or HEVC to a browser that plays it; AAC stereo) in one
// long response; this reads it with fetch and hands it to a <video> through Media Source Extensions (ManagedMediaSource
// on an iPhone). No library. One watch id per player: playing again stops the old watch first, and closing, stopping
// or leaving the page tells coax at once, so the line comes back without waiting for a failed write.
import { routes } from "../api.js";
import { esc } from "../ui.js";

const KEEP = 60;          // seconds of video kept: older is removed
const SLACK = 5;          // seconds over KEEP before a remove, so it is not one per fragment
const BEHIND = 10;        // seconds behind the newest video before playback jumps (a stall)
const EDGE = 3;           // seconds before the newest video that a jump lands on
const RATE_MS = 5000;     // the bitrate is averaged over this
const INFO_MS = 5000;     // Stats asks coax how it plays at most this often
const STOP_MS = 3000;     // a stop coax has not answered by then is given up on, so the next watch can start
const ROOM = 8;           // chunks waiting for the SourceBuffer before the reader waits
const VIDEO_CODEC = "avc1.640028";   // H.264 High 4.0, when the first chunk does not say
const AUDIO_CODEC = "mp4a.40.2";     // coax always sends AAC LC stereo

const mimeOf = (video) => `video/mp4; codecs="${video}, ${AUDIO_CODEC}"`;

// ---------- The codec string, from the avcC box of the init segment
const CONTAINERS = new Set(["moov", "trak", "mdia", "minf", "stbl"]);
const SAMPLE_ENTRY = 78;   // bytes of a visual sample entry before its own boxes
const hex2 = (n) => n.toString(16).padStart(2, "0");

// "avc1.PPCCLL" (profile, constraint flags, level) from the first H.264 track of an init segment, or the RFC 6381
// "hvc1.…" string from an HEVC one; "" when the bytes hold none (or it is cut off).
export function codecOf(bytes) {
  const b = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes || 0);
  const u32 = (at) => ((b[at] << 24) >>> 0) + (b[at + 1] << 16) + (b[at + 2] << 8) + b[at + 3];
  const type = (at) => String.fromCharCode(b[at], b[at + 1], b[at + 2], b[at + 3]);
  function walk(start, end, entry) {
    for (let at = start; at + 8 <= end;) {
      let size = u32(at), head = 8;
      const kind = type(at + 4);
      if (size === 1) {
        if (at + 16 > end) return "";
        size = u32(at + 8) * 2 ** 32 + u32(at + 12);
        head = 16;
      } else if (size === 0) size = end - at;
      if (size < head || at + size > end) return "";
      let got = "";
      if (CONTAINERS.has(kind)) got = walk(at + head, at + size, entry);
      else if (kind === "stsd") got = walk(at + head + 8, at + size, entry);
      else if (kind === "avc1" || kind === "avc3" || kind === "hvc1" || kind === "hev1") got = walk(at + head + SAMPLE_ENTRY, at + size, kind);
      else if (kind === "avcC" && entry && size - head >= 4) {
        got = `${entry}.${hex2(b[at + head + 1])}${hex2(b[at + head + 2])}${hex2(b[at + head + 3])}`;
      } else if (kind === "hvcC" && entry && size - head >= 13) got = hevcString(entry, b.subarray(at + head, at + size));
      if (got) return got;
      at += size;
    }
    return "";
  }
  return walk(0, b.length, "");
}

// hvcC: byte 1 is profile space, tier and profile; 2-5 the compatibility flags (written bit-reversed); 6-11 the
// constraint flags (trailing zero bytes left off); 12 the level.
function hevcString(entry, c) {
  const space = ["", "A", "B", "C"][c[1] >> 6];
  let flags = ((c[2] << 24) >>> 0) + (c[3] << 16) + (c[4] << 8) + c[5], rev = 0;
  for (let i = 0; i < 32; i++) { rev = (rev * 2) + (flags & 1); flags >>>= 1; }
  const cons = Array.from(c.subarray(6, 12));
  while (cons.length && !cons[cons.length - 1]) cons.pop();
  return [`${entry}.${space}${c[1] & 31}`, rev.toString(16), `${c[1] & 32 ? "H" : "L"}${c[12]}`,
    ...cons.map((x) => x.toString(16))].join(".");
}

// Whether this browser plays HEVC (8 and 10 bit) through Source: asked of the browser itself, since Chrome's answer
// depends on the machine's decoder.
export function playsHevc(Source) {
  try {
    return ["hvc1.1.6.L123.90", "hvc1.2.4.L123.90"].every((c) => Source.isTypeSupported(`video/mp4; codecs="${c}, ${AUDIO_CODEC}"`));
  } catch { return false; }
}

// HEVC failed in this page once: coax converts it from then on (also for a Watch tab mounted again).
let hevcFailed = false;

const HEAD_MAX = 1024 * 1024;   // an init segment with no avcC or hvcC in this many bytes plays as VIDEO_CODEC
// One Uint8Array of the chunks, in order.
export function joined(chunks) {
  if (chunks.length === 1) return chunks[0];
  const out = new Uint8Array(chunks.reduce((n, c) => n + c.length, 0));
  let at = 0;
  for (const c of chunks) { out.set(c, at); at += c.length; }
  return out;
}

// The SourceBuffer type for a stream whose first chunk is `first`.
export function mimeFor(first) {
  return mimeOf(codecOf(first) || VIDEO_CODEC);
}

// ---------- Why a watch ended, in plain words. One vocabulary with the server's reason codes.
const TEXTS = {
  taken: "The line was needed for a TV or a recording.",
  no_video: "The stream stopped sending video.",
  dvr: "Channels DVR did not answer.",
  browser: "This browser cannot play video here.",
};
function sentence(message) {
  const m = String(message || "").trim();
  if (!m) return "";
  return m[0].toUpperCase() + m.slice(1) + (/[.!?]$/.test(m) ? "" : ".");
}
// `provider` is the provider's display name (for a busy line); `message` the server's error, when it gave one.
export function reasonText(reason, { provider = "", message = "" } = {}) {
  if (reason === "stopped") return "";
  if (reason === "no_line") {
    return provider ? `Every line of ${provider} is busy.` : sentence(message) || "Every line of this provider is busy.";
  }
  if (TEXTS[reason]) return TEXTS[reason];
  if (reason === "cannot_play") return sentence(message) || "This row has nothing coax can play.";
  return sentence(message) || "The stream ended.";
}

// ---------- How it plays, for the line under the player
const CODECS = { h264: "H.264", hevc: "HEVC", mpeg2video: "MPEG-2", mpeg4: "MPEG-4", av1: "AV1", vp9: "VP9", vc1: "VC-1" };
export const codecName = (c) => (c ? CODECS[c] || String(c).toUpperCase() : "");
// From GET /api/watch/<wid>: "Repackaged for the browser by coax" or "Converted from MPEG-2 on the GPU"; "" before
// coax knows.
export function howText(info) {
  const how = info?.how || "";
  if (how === "copied") return "Repackaged for the browser by coax";
  const m = /^converted \((GPU|CPU)\)$/.exec(how);
  if (!m) return "";
  const from = codecName(info?.source?.video);
  return `Converted${from ? ` from ${from}` : ""} on the ${m[1]}`;
}

// ---------- A watch id: 8 to 40 letters, digits or dashes. randomUUID needs a secure context, which coax on a LAN
// address over plain HTTP is not; getRandomValues works everywhere.
export function newWid() {
  const c = globalThis.crypto;
  try { if (c?.randomUUID) return c.randomUUID(); } catch {}
  const bytes = new Uint8Array(16);
  try { c.getRandomValues(bytes); } catch { for (let i = 0; i < 16; i++) bytes[i] = Math.floor(Math.random() * 256); }
  return Array.from(bytes, hex2).join("");
}

// ---------- The feeder: chunks into one SourceBuffer, in order, one append at a time
// Keeps the last KEEP seconds, and moves playback to EDGE seconds before the newest video when it is more than BEHIND
// seconds behind (a stall) or before the first video (a stream whose clock does not start at 0). A paused video is
// not chased; it jumps to near the newest when it plays again. `onError` hears a SourceBuffer that failed.
export function feeder(ms, mime, { video = null, onError = null } = {}) {
  const sb = ms.addSourceBuffer(mime);
  const queue = [];
  let ended = false, dead = false;
  const range = () => {
    const r = sb.buffered;
    return r && r.length ? [r.start(0), r.end(r.length - 1)] : null;
  };
  // Room for more: a reader waits on this so the queue in front of the SourceBuffer stays short.
  let waiting = [];
  const freed = () => {
    if (!dead && queue.length >= ROOM) return;
    const ws = waiting;
    waiting = [];
    for (const fn of ws) fn();
  };
  const fail = (e) => {
    if (dead) return;
    dead = true;
    queue.length = 0;
    onError?.(e);
    freed();
  };
  function chase() {
    const r = range();
    if (!video || !r) return;
    const at = video.currentTime;
    if (at < r[0] || (!video.paused && r[1] - at > BEHIND)) video.currentTime = Math.max(r[0], r[1] - EDGE);
  }
  function remove(from, to) {
    try { sb.remove(from, to); } catch (e) { fail(e); }
  }
  function trim() {
    const r = range();
    if (!r || r[1] - r[0] <= KEEP + SLACK) return false;
    remove(r[0], r[1] - KEEP);
    return true;
  }
  // The browser's buffer is full: drop what is behind playback and try the same chunk again.
  function squeeze() {
    const r = range();
    const cut = r ? Math.min(r[1], video ? video.currentTime : r[1]) - 2 : 0;
    if (!r || cut <= r[0]) return false;
    remove(r[0], cut);
    return true;
  }
  function pump() {
    if (dead || sb.updating) return;
    if (trim()) return;
    if (queue.length) {
      try {
        sb.appendBuffer(queue[0]);
        queue.shift();
      } catch (e) {
        if (!(e?.name === "QuotaExceededError" && squeeze())) fail(e);
      }
      return;
    }
    if (ended && ms.readyState === "open") {
      try { ms.endOfStream(); } catch {}
    }
  }
  sb.addEventListener("updateend", () => { chase(); pump(); freed(); });
  sb.addEventListener("error", () => fail(new Error("The browser could not play this video.")));
  return {
    push(chunk) {
      if (dead || ended) return;
      queue.push(chunk);
      pump();
    },
    end() {
      ended = true;
      pump();
    },
    room() {
      return dead || queue.length < ROOM ? Promise.resolve() : new Promise((resolve) => waiting.push(resolve));
    },
  };
}

// ---------- The row's header, for the Guide's Watch dialog and the Watch tab
// An empty place when there is no logo, or when it does not load (ui.js puts data-fb in its place): names stay in line.
export function logoHtml(src) {
  const img = /^(https?:\/\/|\/)/i.test(src || "")
    ? `<img src="${esc(src)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" data-fb="">` : "";
  return `<span class="logo gd-logo" aria-hidden="true">${img}</span>`;
}
// The row's name and where it is from. `tag` is the name's heading: h3 in the Guide's dialog, h1 on the Watch tab.
export function headHtml(head, tag = "h3") {
  return `${logoHtml(head.logo)}<div class="gd-w-id"><${tag} class="gd-w-name">${esc(head.name)}</${tag}>${head.line ? `<p class="gd-w-line small">${esc(head.line)}</p>` : ""}</div>`;
}
// The provider whose line a feed takes. The Default feed of a coax channel plays its first stream (browse._feeds).
export function providerOf(feeds, feed) {
  return feed.kind === "stream" ? feed.label : feeds.find((f) => f.kind === "stream")?.label || "";
}

// What a feed is, for coax to find it again whatever its place now: {provider, stream_id} or {device, number}.
export function feedIdent(feed) {
  return feed.kind === "stream" ? { provider: feed.provider, stream_id: feed.stream_id } : { device: feed.device, number: feed.number };
}

// A signal that aborts after `ms` (AbortSignal.timeout, or a timer where the browser lacks it: Safari before 16).
function timeoutSignal(ms) {
  if (typeof AbortSignal?.timeout === "function") return AbortSignal.timeout(ms);
  const ctrl = new AbortController();
  setTimeout(() => ctrl.abort(), ms);
  return ctrl.signal;
}

// ---------- The player
// createPlayer() -> {el, video, wid, play({row, feed: feedIdent(...), provider}), stop(), fullscreen(), stats(), onState(fn), state,
// destroy()}. States: "loading", "playing", "ended" (with the reason's text; "" when stopped by hand). play() resolves
// once the video plays or the watch has ended.
export function createPlayer() {
  const wid = newWid();
  const doc = globalThis.document;
  const el = doc.createElement("div");
  el.className = "watch-player";
  const video = doc.createElement("video");
  video.className = "watch-video";
  video.controls = true;
  video.playsInline = true;
  video.setAttribute("playsinline", "");
  const msg = doc.createElement("div");
  msg.className = "watch-msg";
  msg.setAttribute("role", "status");
  msg.hidden = true;
  const unmute = doc.createElement("button");
  unmute.type = "button";
  unmute.className = "btn small watch-unmute";
  unmute.textContent = "Unmute";
  unmute.hidden = true;
  el.append(video, msg, unmute);
  unmute.addEventListener("click", () => { video.muted = false; unmute.hidden = true; });
  video.addEventListener("volumechange", () => { if (!video.muted) unmute.hidden = true; });
  // The picture is on screen: only now is the watch playing (not when its first bytes were handed to the browser).
  video.addEventListener("playing", () => {
    const w = cur;
    if (!w || !w.fed || state.state !== "loading") return;
    setState("playing");
    w.ready();
    describe(w);
  });
  // A decoder that fails after the bytes were taken reports it here, not on the SourceBuffer (MEDIA_ERR_DECODE).
  video.addEventListener("error", () => {
    if (video.error?.code === 3 && state.state === "loading") cur?.broken?.();
  });

  const listeners = new Set();
  let state = { state: "idle", text: "" };
  let cur = null;        // the watch running: {ctrl, provider, url, info, infoAt, bytes, mime}
  let shown = null;      // the watch whose MediaSource the video shows (it can outlive cur after an end)
  let gen = 0;           // each play and stop takes a number; a play that was overtaken gives up
  // coax's stops of this wid still on their way, one after another. The server stops by wid, so a new watch (same wid)
  // starts only once every earlier stop has been answered; a late stop would end it.
  let stopping = Promise.resolve();
  // Each play takes the next number, sent with its GET and its stop: coax ignores a request of this wid with a lower
  // number than the watch it has, so a late GET or stop of an earlier play cannot end a newer one.
  let seq = 0;

  function setState(name, text = "") {
    state = { state: name, text };
    msg.textContent = text;
    msg.hidden = !text;
    el.setAttribute("data-state", name);
    for (const fn of [...listeners]) {
      try { fn({ ...state }); } catch (e) { console.error(e); }
    }
  }
  function detach() {
    const w = shown;
    shown = null;
    if (!w) return;
    try {
      video.removeAttribute("src");
      video.load();
    } catch {}
    try { URL.revokeObjectURL(w.url); } catch {}
  }
  function postStop(n) {
    const signal = timeoutSignal(STOP_MS);
    const sent = fetch(routes.watchStop(wid), { method: "POST", keepalive: true, cache: "no-store", signal,
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ seq: n }) });
    const late = new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
    return Promise.race([sent, late]).then(() => {}, () => {});
  }
  function stopAtCoax(w) {
    stopping = stopping.then(() => postStop(w.seq));
    return stopping;
  }
  async function settled() {
    for (let s = stopping; ; s = stopping) {
      await s;
      if (s === stopping) return;
    }
  }
  // The watch ended while it was the running one: say why. A watch that never played drops its video (the browser
  // would spin under the message), and the controls go: their Play cannot start anything.
  function finish(w, text) {
    if (cur !== w) return;
    cur = null;
    w.ready();
    if (state.state !== "playing") detach();
    video.controls = false;
    setState("ended", text);
  }
  async function describe(w, wait = 0) {
    w.infoAt = Date.now();
    try {
      const signal = wait ? timeoutSignal(wait) : undefined;
      const res = await fetch(routes.watchState(wid), { cache: "no-store", signal });
      const info = res.ok ? await res.json() : null;
      if (info && (cur === w || shown === w)) w.info = info;
      return info;
    } catch { return null; }
  }
  function startVideo() {
    let p;
    try { p = video.play(); } catch { return; }
    p?.catch?.((e) => {
      if (e?.name !== "NotAllowedError" || video.muted) return;
      // Autoplay rules: no sound without a click. Play muted and offer the sound.
      video.muted = true;
      unmute.hidden = false;
      try { video.play()?.catch?.(() => {}); } catch {}
    });
  }
  function count(w, n) {
    const now = Date.now();
    w.bytes.push([now, n]);
    while (w.bytes.length && now - w.bytes[0][0] > RATE_MS) w.bytes.shift();
  }

  async function run(w, Source, row, feed) {
    const signal = w.ctrl.signal;
    const ms = new Source();
    if (Source !== globalThis.MediaSource) video.disableRemotePlayback = true;   // ManagedMediaSource needs it
    const opened = new Promise((resolve) => ms.addEventListener("sourceopen", resolve, { once: true }));
    const aborted = new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
    w.url = URL.createObjectURL(ms);
    shown = w;
    video.src = w.url;
    await Promise.race([opened, aborted]);
    if (signal.aborted) return;
    let res;
    try {
      w.hevc = !hevcFailed && playsHevc(Source);
      res = await fetch(routes.watch({ row, ...feed, wid, format: "mp4", seq: w.seq, ...(w.hevc ? { hevc: 1 } : {}) }),
        { signal, cache: "no-store" });
    } catch {
      if (!signal.aborted) finish(w, "Could not reach the coax server.");
      return;
    }
    if (!res.ok) {
      let body = null;
      try { body = await res.json(); } catch {}
      finish(w, reasonText(body?.reason, { provider: w.provider, message: body?.error }));
      return;
    }
    // The SourceBuffer or the decoder failed (a picture the browser cannot decode): end the watch here and at coax.
    const broken = () => {
      if (cur !== w) return;
      // A browser that said it plays HEVC and could not: once more, converted by coax. Not for a picture read as H.264
      // (that was never HEVC); an unreadable codec string counts as HEVC.
      // Only before the picture plays: a later failure is not the codec.
      if (w.hevc && !hevcFailed && !w.h264 && state.state === "loading") {
        hevcFailed = true;
        play(w.args);
        return;
      }
      w.ctrl.abort();
      stopAtCoax(w);
      finish(w, "This browser could not play this video.");
    };
    w.broken = broken;
    let feedIn = null;
    // The SourceBuffer's type comes from the init segment's avcC or hvcC box: chunks are held until it is all there.
    let head = [];
    const open = () => {
      const first = joined(head);
      head = null;
      w.mime = mimeFor(first);
      w.h264 = codecOf(first).startsWith("avc");
      try { feedIn = feeder(ms, w.mime, { video, onError: broken }); } catch { broken(); return false; }
      feedIn.push(first);
      return true;
    };
    try {
      const reader = res.body.getReader();
      for (;;) {
        const { value, done } = await reader.read();
        if (done || signal.aborted) break;
        if (!value || !value.length) continue;
        count(w, value.length);
        if (!feedIn) {
          head.push(value);
          const size = head.reduce((n, c) => n + c.length, 0);
          if (size < HEAD_MAX && !codecOf(joined(head))) continue;
          if (!open()) return;
        } else {
          // Read no further than the browser takes in.
          await Promise.race([feedIn.room(), aborted]);
          if (signal.aborted) break;
          feedIn.push(value);
        }
        if (cur === w && !w.fed) {
          w.fed = true;
          startVideo();   // "playing" is published when the video says it plays (the listener on `video`)
        }
      }
    } catch {
      if (signal.aborted) return;
    }
    if (signal.aborted || cur !== w) return;
    if (!feedIn && head?.length && !open()) return;
    feedIn?.end();
    // coax ended it (or the connection dropped): ask why, for a while, and make sure coax lets go of the line.
    const info = await describe(w, STOP_MS);
    if (cur !== w) return;   // played again or stopped meanwhile: the wid is the new watch's now
    if (info?.state !== "ended") stopAtCoax(w);
    finish(w, reasonText(info?.reason || "engine_ended", { provider: w.provider }));
  }

  // Stop the running watch: the fetch is aborted at once, then coax is told (the line comes back right away).
  // Whether a watch was running.
  function halt() {
    const w = cur;
    cur = null;
    detach();
    if (!w) return false;
    w.ctrl.abort();
    w.ready();
    stopAtCoax(w);
    return true;
  }

  async function play({ row, feed = null, provider = "" } = {}) {
    const my = ++gen;
    halt();
    await settled();
    if (my !== gen) return;
    detach();
    const Source = globalThis.MediaSource || globalThis.ManagedMediaSource;
    if (!Source) {
      setState("ended", reasonText("browser"));
      return;
    }
    let ready;
    const started = new Promise((resolve) => { ready = resolve; });
    const w = { ctrl: new AbortController(), seq: ++seq, provider, url: "", info: null, infoAt: 0, bytes: [], mime: "",
      ready, args: { row, feed, provider } };
    cur = w;
    video.controls = true;
    setState("loading");
    run(w, Source, row, feed).catch((e) => {
      console.error(e);
      finish(w, "The stream ended.");
    });
    await started;
  }

  async function stop() {
    gen++;
    // A stop while a replacement waits for the old stop has no running watch (halt() is false) but the old state still shows.
    if (halt() || state.state === "loading" || state.state === "playing") {
      video.controls = false;   // nothing is left to play: a Play button would do nothing
      setState("ended", "");
    }
    await settled();
  }

  function fullscreen() {
    if (el.requestFullscreen) {
      try { el.requestFullscreen()?.catch?.(() => {}); } catch {}
    } else if (video.webkitEnterFullscreen) {
      try { video.webkitEnterFullscreen(); } catch {}   // iPhone: only the video itself goes full screen
    }
  }

  // Resolution, frame rate and codecs of the source, bitrate, buffer length and dropped frames; for the Stats panel,
  // which asks each second while it is open.
  function stats() {
    const w = cur || shown;
    // coax knows the watch only once its stream answered: asking while it loads is a 404.
    if (w && cur === w && state.state === "playing" && Date.now() - w.infoAt > INFO_MS) describe(w);
    const info = w?.info || null;
    let buffer = 0;
    try {
      const r = video.buffered;
      if (r && r.length) buffer = Math.max(0, r.end(r.length - 1) - video.currentTime);
    } catch {}
    const now = Date.now();
    const recent = (w?.bytes || []).filter(([t]) => now - t <= RATE_MS);
    const sum = recent.reduce((a, [, n]) => a + n, 0);
    const quality = typeof video.getVideoPlaybackQuality === "function" ? video.getVideoPlaybackQuality() : null;
    return {
      state: state.state,
      width: video.videoWidth || 0,
      height: video.videoHeight || 0,
      fps: info?.source?.fps || 0,
      video: info?.source?.video || "",
      audio: info?.source?.audio ?? null,
      how: howText(info),
      codecs: w?.mime || "",
      kbps: Math.round((sum * 8) / (RATE_MS / 1000) / 1000),
      buffer: Math.round(buffer * 10) / 10,
      dropped: quality?.droppedVideoFrames ?? video.webkitDroppedFrameCount ?? 0,
    };
  }

  function onState(fn) {
    listeners.add(fn);
    return () => listeners.delete(fn);
  }

  // Leaving or closing the page: stop the watch with a request that outlives the page.
  const onHide = () => { if (cur) stop(); };
  globalThis.addEventListener?.("pagehide", onHide);
  function destroy() {
    globalThis.removeEventListener?.("pagehide", onHide);
    listeners.clear();
    return stop();
  }

  return {
    el, video, wid, play, stop, fullscreen, stats, onState, destroy,
    get state() { return state.state; },
  };
}
