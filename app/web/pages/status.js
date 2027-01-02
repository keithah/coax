// Status: live sessions with sparklines, line usage, refresh results, network, and the log tail. Polls every 3 s.
import { api } from "../api.js";
import { $, $$, esc, flag, icon, signInBadge, logo, cached, brandIcon, emptyState, fmtBytes, fmtRate, fmtDuration, fmtAgo, fmtInt, toast, toastError, confirmDialog } from "../ui.js";
import { refreshNetwork, placeName } from "../app.js";

const POLL_MS = 3000;
const SPARK_N = 40;
const DVR_MS = 5000;         // Channels DVR monitor: asked at most this often
let dvrAt = 0, dvrBusy = false, dvrMount = 0;
let pollGen = 0, pollBusy = false;   // one main poll at a time; a poll from an earlier mount never renders
let dvrPlays = [], shown = null;   // DVR plays and the latest Coax sessions, direct plays and lines for the grid
let root, timer, logTimer, history = new Map(), lastBytes = new Map(), logSeq = null, logLines = [], failed = false, follow = true, net = null;

export async function mount(el) {
  root = el;
  dvrMount++; dvrBusy = false;   // a read started by an earlier mount must neither render here nor block this mount's own read
  pollGen++; pollBusy = false; failed = false;
  logPollGen++; logPolling = false;   // the same, for the log tail: this mount's first fetch must not be skipped
  history = new Map(); lastBytes = new Map(); logSeq = null; logLines = []; follow = true; dvrAt = 0; dvrPlays = []; shown = null;
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Live</div><h1>Status</h1><p class="sub">Sessions, connection slots and provider health, updated every few seconds.</p></div></div>
    <p id="statusWarning" role="status" hidden>Status unavailable. Coax sessions and line counts may be out of date.</p>
    <div class="kpis" id="kpis">${'<div class="card kpi"><span class="skel" style="width:50%"></span><span class="skel" style="width:40%;height:26px;margin-top:10px"></span></div>'.repeat(4)}</div>
    <div class="grid" style="grid-template-columns:minmax(0,2fr) minmax(0,1fr);align-items:start">
      <div class="stack">
        <section><div class="row" style="margin-bottom:10px;gap:10px"><h2 style="font-size:15px;font-weight:620">Now playing</h2><span class="faint small ellip" id="dvrNote"></span></div><div class="grid grid-auto" id="sessions"></div></section>
        <section class="card"><div class="card-head"><h2>Log</h2><label class="switch small"><input type="checkbox" id="follow" checked><span class="track"></span><span>Follow</span></label></div><div class="log" id="log" tabindex="0" aria-label="Log tail" aria-live="off"></div></section>
      </div>
      <div class="stack">
        <section class="card" id="dvrCard" hidden><div class="card-head"><h2>DVR</h2></div><div class="card-body dvr-body" id="dvrBody"></div></section>
        <section class="card"><div class="card-head"><h2>Network</h2><button class="btn btn-ghost btn-sm btn-icon" id="netRefresh" aria-label="Check public IP again">${icon("refresh")}</button></div><div class="card-body" id="net"><span class="skel" style="width:60%"></span></div></section>
        <section class="card"><div class="card-head"><h2>Lines</h2></div><div class="card-body" id="lines" style="padding-top:6px;padding-bottom:6px"></div></section>
        <section class="card"><div class="card-head"><h2>Last refresh</h2></div><div class="card-body" id="refresh" style="padding-top:6px;padding-bottom:6px"></div></section>
      </div>
    </div>`;
  $("#follow", root).onchange = (e) => { follow = e.target.checked; if (follow) scrollLog(); };
  if (!el._feedsBound) {
    el._feedsBound = true;
    el.addEventListener("click", onFeedClick); el.addEventListener("change", onFeedChange);
    el.addEventListener("pointerdown", onFeedDown); el.addEventListener("pointermove", onFeedMove);
    el.addEventListener("pointerup", onFeedUp); el.addEventListener("pointercancel", onFeedUp);
    el.addEventListener("keydown", onFeedKey);
  }
  $("#netRefresh", root).onclick = async (e) => {
    const b = e.currentTarget; b.classList.add("loading");
    try { await refreshNetwork(true); } catch (err) { toastError("Could not check public IP", err); } finally { b.classList.remove("loading"); }
  };
  window.addEventListener("coax:network", onNet);
  refreshNetwork().catch(() => { net = { error: "Could not reach /api/network" }; drawNet(); });
  await poll();
  pollLog();
  timer = setInterval(poll, POLL_MS);
  logTimer = setInterval(pollLog, POLL_MS);
}
export function unmount() { pollGen++; clearInterval(timer); clearInterval(logTimer); window.removeEventListener("coax:network", onNet); }
function onNet(e) { net = e.detail; drawNet(); }

function drawNet() {
  const el = $("#net", root);
  if (!el || !net) return;
  el.innerHTML = `<div class="row" style="align-items:flex-start;gap:14px"><div class="kpi-icon" style="position:static;flex:none">${icon("signal")}</div>
    <div style="min-width:0"><div class="stat-label">Public IP</div><div class="stat-value" style="font-size:18px">${esc(net.ip || "unknown")}</div>
    <div class="faint small" data-private>${net.country ? `${flag(net.country)} ${placeName(net) ? `${esc(placeName(net))}, ` : ""}${esc(net.country)} · ` : ""}checked ${net.checked_at ? fmtAgo(net.checked_at) : "never"}</div>
    ${net.error ? `<div class="small" style="color:var(--bad);margin-top:4px">${esc(net.error)}</div>` : ""}</div></div>
    <p class="faint small" style="margin-top:10px">Behind a VPN this should be the VPN's address, not your home connection.</p>`;
}

async function poll() {
  if (pollBusy) return;   // a slow status read outlasts the interval: never run two at once
  const gen = pollGen;
  pollBusy = true;
  try {
  pollDvr();
  let s;
  try { s = await api.status(); }
  catch (e) {
    if (gen !== pollGen || !root.isConnected || failed) return;
    failed = true;
    $("#statusWarning", root).hidden = false;
    toastError("Status unavailable", e);
    // A DVR redraw cannot confirm bridge activity while Status is unavailable.
    shown ??= { sessions: [], direct: [], lines: [] };
    if (shown.lines.some(l => l.bridge_activity)) {
      shown.lines = shown.lines.map(({bridge_activity, ...line}) => line);
      drawLines(shown.lines);
    }
    drawSessions(shown.sessions, shown.direct, shown.lines);
    return;
  }
  if (gen !== pollGen || !root.isConnected) return;
  if (failed) $("#statusWarning", root).hidden = true;
  failed = false;
  const sessions = s.sessions || [];
  const now = Date.now();
  for (const x of sessions) {
    const key = skey(x);
    let rate = Number(x.bitrate_bps) || 0;
    const prev = lastBytes.get(key);
    if (!rate && prev && x.bytes != null) rate = ((x.bytes - prev.b) * 8) / Math.max(0.5, (now - prev.t) / 1000);
    if (x.bytes != null) lastBytes.set(key, { b: x.bytes, t: now });
    const h = history.get(key) || [];
    h.push(Math.max(0, rate));
    while (h.length > SPARK_N) h.shift();
    history.set(key, h);
  }
  const direct = s.drm_plays || [];   // played from the source itself: no line, and no bytes coax could count
  const viewers = countViewers(sessions, direct, dvrPlays);
  const total = sessions.reduce((a, x) => a + (Number(x.bitrate_bps) || (history.get(skey(x)) || []).slice(-1)[0] || 0), 0);
  const lines = s.lines || [];
  const used = lines.reduce((a, l) => a + (l.used || 0), 0);
  const cap = lines.some((l) => !l.max) ? "∞" : lines.reduce((a, l) => a + (l.max || 0), 0);
  $("#kpis", root).innerHTML = [
    kpi("Live channels", fmtInt(sessions.filter((x) => x.kind !== "watch").length), "channels", `${fmtInt(s.channels?.enabled ?? 0)} of ${fmtInt(s.channels?.total ?? 0)} enabled`),
    kpi("Viewers", fmtInt(viewers), "users", "watching now"),
    kpi("Line slots", `${used}<span class="faint" style="font-size:16px"> / ${cap}</span>`, "gauge", `${lines.length} line${lines.length === 1 ? "" : "s"}`),
    kpi("Throughput", fmtRate(total), "signal", `up ${fmtDuration(s.uptime)}${s.hub_running === false ? " · hub stopped" : ""}`),
  ].join("");
  shown = { sessions, direct, lines };
  drawSessions(sessions, direct, lines);
  drawLines(lines);
  drawRefresh(s.refresh || {});
  } finally { if (gen === pollGen) pollBusy = false; }   // an older mount's poll never frees its successor's flag
}
const kpi = (label, value, ic, sub) => `<div class="card kpi"><div class="kpi-icon">${icon(ic)}</div><div class="stat-label">${label}</div><div class="stat-value">${value}</div><div class="faint small">${esc(sub)}</div></div>`;

// The antenna channel a live DVR play is on, as coax names that tuner stream; "" when it is on no source.
function tunerKey(d) { return d.kind === "live" && d.device_id && d.channel ? `${d.device_id}/${d.channel}` : ""; }
// Each session with the Channels DVR plays of its channel (the first instance takes them: the DVR does not say which
// of two it reads), and the plays no card takes: recordings, videos, channels coax is not serving.
function joinPlays(sessions, dvr) {
  const left = new Set(dvr);
  const mine = sessions.map((x) => {
    const on = x.feeds?.find((s) => s.playing)?.stream_id || x.stream_id;   // stream_id stays at the tuned one
    const p = [...left].filter((d) => d.coax_id != null
      ? x.kind !== "watch" && d.kind === "live" && (d.coax_id === x.channel_id || (x.clients || []).some((c) => c.channel_id === d.coax_id))
      : tunerKey(d) !== "" && tunerKey(d) === on);
    p.forEach((d) => left.delete(d));
    return p;
  });
  return { mine, left: [...left] };
}
// The plays left over, those on one channel together.
function groupPlays(left) {
  const groups = new Map();
  for (const d of left) {
    const key = tunerKey(d) || d.key;
    groups.set(key, [...(groups.get(key) || []), d]);
  }
  return [...groups.values()];
}
// Everyone watching: the rows on each channel's cards (once per channel, however many instances stream it), the
// Channels DVR plays with a card of their own, and direct (DRM) plays.
function countViewers(sessions, plays, dvr) {
  const { mine, left } = joinPlays(sessions, dvr), channels = new Map();
  sessions.forEach((x, i) => channels.set(x.channel_id, [...(channels.get(x.channel_id) || []), i]));
  return [...channels.values()].reduce((a, at) => {
    // Every instance is judged by all the channel's plays; a play or a named watcher counts once between them.
    const joined = at.flatMap((i) => mine[i]);
    return a + new Set(at.flatMap((i) => viewerRows(sessions[i], joined).map(({ c, d }) => d || c.name || c))).size;
  }, left.length + plays.length);
}
// A direct viewer can watch the same channel without using the shared stream or its controls.
function groupDirect(sessions, direct) {
  const mine = sessions.map(() => []), groups = new Map();
  for (const x of direct) {
    const id = x.target?.[0] === "channel" ? x.target[1] : x.uid;
    const live = x.kind !== "recording" && id != null;
    const index = live ? sessions.findIndex((s) => s.kind !== "watch" && String(s.channel_id) === String(id)) : -1;
    if (index >= 0) mine[index].push(x);
    else {
      const key = live ? `channel~${id}` : `play~${x.key}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(x);
    }
  }
  return { mine, groups };
}
function drawSessions(sessions, direct = [], lines = []) {
  const el = $("#sessions", root);
  const { mine, left } = joinPlays(sessions, dvrPlays);
  if (!sessions.length && !direct.length && !left.length) {
    el.style.gridTemplateColumns = "minmax(0, 1fr)";
    if (failed) {
      el.innerHTML = `<div class="card">${emptyState({ art: "signal", title: "Status unavailable", text: "Checking again in a few seconds." })}</div>`;
      return;
    }
    const bridges = lines.filter((l) => l.bridge_activity);
    if (bridges.length) {
      el.innerHTML = bridges.map((l) => `<div class="card"><div class="card-body">
        <div class="stat-label">${esc(l.provider_name || l.provider)} · ${esc(l.line_name || l.line)}</div>
        ${bridgeActivity(l.bridge_activity)}
        <div class="faint small">No Coax playback sessions</div>
      </div></div>`).join("");
      return;
    }
    el.innerHTML = `<div class="card">${emptyState({ art: "signal", title: "No Coax playback sessions", text: "When a client tunes a channel, it appears here with its viewer, line and throughput." })}</div>`;
    return;
  }
  el.style.gridTemplateColumns = "";
  if (!el.querySelector(".session-card")) el.innerHTML = "";
  const grouped = groupDirect(sessions, direct);
  const cards = [
    ...Array.from(grouped.groups, ([key, rows]) => [`drm~${key}`, "play-card", drmCardInner(rows[0], rows)]),
    ...sessions.map((x, i) => { const key = skey(x); return [key, "", cardInner(x, key, mine[i], grouped.mine[i])]; }),
    ...groupPlays(left).map((g) => [`dvr~${tunerKey(g[0]) || g[0].key}`, "dvr-card", dvrInner(g)]),
  ];
  const keep = new Set();
  for (const [key, cls, inner] of cards) {
    keep.add(key);
    let card = el.querySelector(`.session-card[data-key="${CSS.escape(key)}"]`);
    if (!card) {
      card = document.createElement("article");
      card.className = `card session-card ${cls}`.trim();
      card.dataset.key = key;
      el.appendChild(card);
    }
    const previous = card.querySelector("details.recovery");
    if (previous?.open) {
      const list = previous.querySelector("section");
      if (list && !list.request && list.refreshAt <= Date.now()) loadRecovery.call(previous);
    }
    if (card._html === inner || (fdrag && fdrag.card === card)) continue;
    const expanded = card.querySelector(".stream-details")?.open;
    const det = card.querySelector("details.events");
    if (det) openEvents.set(key, det.open);
    const ol = card.querySelector("details.events ol");
    const top = ol ? ol.scrollTop : 0;
    const focused = focusOf(card);
    const pic = card.querySelector(".dvr-art img");
    card.innerHTML = inner;
    card._html = inner;
    const recovery = card.querySelector("details.recovery");
    if (recovery && previous && recovery.dataset.channel === previous.dataset.channel) {
      previous.querySelector("summary").textContent = recovery.querySelector("summary").textContent;
      previous.querySelector("div").textContent = recovery.querySelector("div").textContent;
      recovery.replaceWith(previous);
    } else if (recovery) recovery.ontoggle = loadRecovery;
    const fresh = card.querySelector(".dvr-art img");   // keep the loaded picture: a new element blinks each poll
    if (pic && fresh && pic.getAttribute("src") === fresh.getAttribute("src")) fresh.replaceWith(pic);
    const stream = card.querySelector(".stream-details");
    if (stream && expanded) stream.open = true;
    showFeeds(card);
    // Reopen the list before restoring its scroll: setting scrollTop forces a layout, and with the list still
    // closed the page is briefly shorter, so a page scrolled to the bottom got pulled up.
    const det2 = card.querySelector("details.events");
    if (det2 && openEvents.has(key)) det2.open = openEvents.get(key);
    const ol2 = card.querySelector("details.events ol");
    if (ol2 && top) ol2.scrollTop = top;
    refocus(card, focused);   // The event list can take focus only once reopened.
  }
  for (const card of [...el.querySelectorAll(".session-card")]) if (!keep.has(card.dataset.key)) card.remove();
}
const openEvents = new Map();
const openFeeds = new Set();   // cards whose other streams are shown; a card starts with only the playing one
function showFeeds(card) {
  const list = card.querySelector(".feeds"), t = card.querySelector("[data-feeds-toggle]");
  if (!t) return;
  const open = openFeeds.has(card.dataset.key);
  list.classList.toggle("collapsed", !open);
  t.setAttribute("aria-expanded", open);
}
const FOCUS_ROLES = ["data-feed-drag", "data-feed-switch", "data-feed-off", "data-unblock"];
function focusOf(card) {
  const a = document.activeElement;
  if (!a || !card.contains(a)) return null;
  if (a.matches(".stream-details summary")) return { stream: true };
  if (a.matches("details.recovery summary")) return { recovery: true };
  if (a.matches("details.events ol, details.events summary")) return { eventTag: a.localName };
  if (a.hasAttribute("data-feeds-toggle")) return { toggle: true };
  if (a.matches(".dvr-device-link")) return { deviceLink: a.hash };
  if (a.hasAttribute("data-dvr-stop")) return { dvr: a.dataset.dvrStop };
  if (a.dataset?.viewer) return { viewer: a.dataset.viewer };
  if (a.hasAttribute("data-stop")) return { stop: a.dataset.stop, ch: a.dataset.ch || "", inst: a.dataset.inst || "" };
  if (a.hasAttribute("data-job")) return { job: a.dataset.job, jobId: a.dataset.id || "" };
  const role = FOCUS_ROLES.find((r) => a.hasAttribute(r));
  const row = a.closest(".feed");
  return role && row ? { role, p: row.dataset.p, s: row.dataset.s } : null;
}
function refocus(card, f) {
  if (!f) return;
  if (f.stream) return card.querySelector(".stream-details summary")?.focus({ preventScroll: true });
  if (f.recovery) return card.querySelector("details.recovery summary")?.focus({ preventScroll: true });
  if (f.eventTag) return card.querySelector(`details.events ${f.eventTag}`)?.focus({ preventScroll: true });
  if (f.toggle) return card.querySelector("[data-feeds-toggle]")?.focus({ preventScroll: true });
  if (f.deviceLink) return card.querySelector(`a[href="${CSS.escape(f.deviceLink)}"]`)?.focus({ preventScroll: true });
  if (f.dvr) return card.querySelector(`[data-dvr-stop="${CSS.escape(f.dvr)}"]`)?.focus({ preventScroll: true });
  if (f.viewer) return card.querySelector(`[data-viewer="${CSS.escape(f.viewer)}"]`)?.focus({ preventScroll: true });
  if (f.stop) return card.querySelector(`[data-stop="channel"][data-ch="${CSS.escape(f.ch)}"][data-inst="${CSS.escape(f.inst)}"]`)?.focus({ preventScroll: true });
  if (f.job) return card.querySelector(`[data-job="${CSS.escape(f.job)}"][data-id="${CSS.escape(f.jobId)}"]`)?.focus({ preventScroll: true });
  const row = [...card.querySelectorAll(".feed")].find((r) => r.dataset.p === f.p && r.dataset.s === f.s);
  row?.querySelector(`[${f.role}]`)?.focus({ preventScroll: true });   // never pull a scrolled page back to the card
}
function skey(x) { return `${x.uuid || x.channel_id}~${x.instance || 0}`; }
const DRM_NAMES = { fairplay: "FairPlay", widevine: "Widevine" };
function coaxDevice(x) {
  const name = esc(x.device || "");
  const link = x.coax_device ? `<a class="dvr-device-link" href="#/dvr?coax=${encodeURIComponent(x.coax_device)}">${name}</a>` : name;
  return [link, esc(x.platform || "")].filter(Boolean).join(" – ");
}
function drmCardInner(x, rows = [x]) {
  return `<div class="head"><span class="play-icon" aria-hidden="true">${icon("signal")}</span>
    <div class="title ellip" data-pop="${esc(x.channel)}">${esc(x.channel)}</div></div>
    <div class="viewer-list">${rows.map(directViewer).join("")}</div>`;
}
function directViewer(x) {
  const drm = x.kind !== "recording" && DRM_NAMES[x.system || x.stream];   // a recording comes from coax
  const badge = drm ? `<span class="badge badge-copper" title="The player gets the video from the source itself, with its ${drm} key through coax. It uses no provider line. ${x.state ? "Its app reports the play every 30 seconds" : "It leaves this page 2 minutes after its last key"}">direct (DRM)</span>` : "";
  return `<div class="viewer-row"><div class="viewer-who">
      <span>${[esc(x.viewer_user || x.user), coaxDevice(x)].filter(Boolean).join(" · ")}</span>
      <span class="row row-wrap viewer-address"><span class="num">${esc(x.client_ip)}</span>
        <span class="faint">${fmtDuration(x.seconds)}</span>
        ${badge}${x.kind === "recording" ? `<span class="badge">recording</span>` : ""}
        ${playBadges({ delivery: !drm && x.stream ? x.stream.toUpperCase() : "", resolution: x.height ? `${x.height}p` : "" })}</span>
      ${viewerAbout(x.client_host, x.client_location)}
      ${appPlayHtml(x, false)}
    </div></div>`;
}
const APP_STATES = { starting: "Starting", playing: "Playing", seeking: "Seeking", rebuffering: "Buffering", paused: "Paused", error: "Stopped with an error" };
// What a coax app reports of its own play: how far it is, then how well (CMCD's figures: kbps and ms). A figure the
// player does not know is not shown.
function appPlayHtml(x, showHeight = true) {
  if (!x.state) return "";
  const q = x.quality || {}, secs = (ms) => `${Math.round(ms / 100) / 10} s`;
  const far = [APP_STATES[x.state] || "", q.ltc != null ? `${Math.round(q.ltc / 1000)} s behind live` : "",
    q.ec ? q.ec.join(", ") : ""].filter(Boolean);
  const well = [showHeight && x.height ? `${x.height}p` : "", x.fps ? `${x.fps} fps` : "", q.br ? fmtRate(q.br * 1000) : "", q.bl != null ? `buffer ${Math.round(q.bl / 1000)} s` : "",
    q.mtp ? `speed ${fmtRate(q.mtp * 1000)}` : "", q.msd != null ? `started in ${secs(q.msd)}` : "",
    q.bsa ? `${q.bsa} stall${q.bsa === 1 ? "" : "s"}${q.bsda ? ` (${secs(q.bsda)})` : ""}` : "",
    q.dfa ? `${q.dfa} dropped frame${q.dfa === 1 ? "" : "s"}` : ""].filter(Boolean);
  const p = x.program, now = Date.now() / 1000;
  const at = x.kind === "recording" ? (x.duration && x.position != null ? [x.position, x.duration] : null)
    : p && p.end > p.start ? [Math.min(Math.max(now - p.start, 0), p.end - p.start), p.end - p.start] : null;
  return `<div class="app-play small">${p?.title ? `<span class="ellip" data-pop="${esc(p.title)}">${esc(p.title)}</span>` : ""}
    ${at ? progressHtml({ kind: x.kind === "recording" ? "recording" : "live", position: at[0], duration: at[1] }) : ""}
    <span${x.state === "rebuffering" || x.state === "error" ? ` style="color:var(--bad)"` : ""}>${esc(far.join(" · "))}</span>${well.length ? `<span class="faint">${esc(well.join(" · "))}</span>` : ""}</div>`;
}
// The host name a viewer's address resolves to and, for a public address, where it is ("🇺🇸 Mountain View,
// California, US"), one line each, written out in full. Empty until the server's background lookup has answered.
function viewerAbout(host, loc) {
  const place = loc ? [placeName(loc), loc.country].filter(Boolean).join(", ") : "";
  const isp = (loc?.org || "").replace(/^AS\d+\s*/, "");   // "AS7922 Comcast ..." is the name after the number
  const lines = [isp ? `<span class="va-isp">${esc(isp)}</span>` : "", host ? `<span class="va-host">${esc(host)}</span>` : "",
    place ? `<span class="va-place">${loc.country ? `${flag(loc.country)} ` : ""}${esc(place)}</span>` : ""].filter(Boolean);
  return lines.length ? `<span class="faint viewer-about" data-private>${lines.join("")}</span>` : "";
}
function stopChannelButton(x, count, mixed) {
  return `<button type="button" class="btn btn-sm btn-danger" data-stop="channel"${x.kind === "watch" ? ` data-watch="1"` : ""} data-ch="${esc(x.channel_id)}" data-inst="${esc(x.instance || 0)}" data-n="${esc(x.channel || `Channel ${x.channel_id}`)}">${mixed ? "Stop shared stream" : (count ?? (x.watchers || x.clients)?.length ?? 0) > 1 ? "Stop stream for all" : "Stop stream"}</button>`;
}
// The people on a channel: whoever coax sees (Channels DVR's names when it has them), each with what the DVR says
// of their play. A play coax has no name for yet gets its own row.
function viewerRows(x, plays) {
  const left = new Set(plays);
  const rows = (x.watchers?.length ? x.watchers : x.clients || []).map((c) => {
    const d = c.name ? [...left].find((p) => p.client === c.name) : null;
    left.delete(d);
    return { c, d };
  });
  // Channels DVR's own connection says nothing once its plays name the people behind it.
  // A tuner play is not behind those connections, nor is any play of a channel the DVR plays itself (direct_play).
  const named = x.direct_play || x.watchers?.length || !plays.some((d) => d.coax_id != null) ? rows : rows.filter(({ c }) => c.app || c.viewer_id);
  return [...named, ...[...left].map((d) => ({ c: { name: d.client, device: d.device, platform: d.platform, ip: d.ip }, d }))];
}
function viewerHtml({ c, d }) {
  const ip = c.viewer_ip || c.ip;
  const network = d?.ip && d.ip === c.ip && !c.location ? d : c;
  const channels = !!d || (!!c.name && !c.app);
  const user = c.app?.viewer_user || c.app?.user || c.viewer_user;
  const client = channels && (d?.client || c.name);
  const who = channels ? d?.alias || c.alias || client || "Unknown device" : user;
  const name = client ? `<a class="dvr-device-link" href="#/dvr?device=${encodeURIComponent(client)}" title="Viewing stats for ${esc(who)}"><b>${esc(who)}</b></a>` : `<b>${esc(who)}</b>`;
  const reason = d && !d.stoppable ? "Individual stop requires a local Channels app" : "";
  const label = channels ? `<span class="badge viewer-channels" title="${reason || "Channels DVR"}">Channels</span> ` : "";
  const platform = (d?.platform || c.platform || "")
    .replace(/^(tvOS|iOS|iPadOS|macOS|Android(?: ?TV)?|Fire OS|Windows|Tizen|webOS)\s+\d.*$/i, "$1")
    .replace(/^AndroidTV$/i, "Android TV");
  const about = channels ? esc(platform || d?.device || c.device) : coaxDevice(c.app || c);
  const conn = c.connected ? fmtDuration(c.connected > 1e9 ? Date.now() / 1000 - c.connected : c.connected) : "";
  let stop = d ? dvrStopButton(d) : "";
  if (!channels && c.viewer_id) {
    const target = [who, c.app?.device || c.device || ip].filter(Boolean).join(" · ");
    stop = `<button type="button" class="btn btn-sm btn-danger" data-stop="viewer" data-viewer="${esc(c.viewer_id)}"
      data-n="${esc(target)}" aria-label="Stop ${esc(target)}">Stop</button>`;
  }
  return `<div class="viewer-row" title="${esc(c.app || c.viewer_user ? "Watching through coax" : channels ? "Watching through Channels DVR" : c.user_agent || "")}">
    ${d ? brandIcon(d.brand) : icon("users", 'class="brand-ic"')}
    <div class="viewer-who">${who ? `<span>${label}${name}${about ? `<span class="faint">${channels ? " – " : " · "}${about}</span>` : ""}</span>` : ""}
      <span class="row row-wrap viewer-address">${ip ? `<span class="num">${esc(ip)}</span>` : ""}${conn ? `<span class="faint">${conn}</span>` : ""}${d || c.delivery || c.resolution ? playBadges(d || c) : ""}</span>${c.channel ? `<span class="faint">On ${esc(c.channel)}</span>` : ""}${c.quality ? `<span class="faint">Limited to ${esc(c.quality)}</span>` : ""}${viewerAbout(network.host || c.host, network.location)}${c.app ? appPlayHtml(c.app, !c.resolution) : ""}
    </div>
    ${stop}</div>`;
}
function cardInner(x, key, plays = [], direct = []) {
  {
    const h = history.get(key) || [];
    const viewers = viewerRows(x, plays);
    const state = (x.state || "live").toLowerCase();
    const d = plays[0];
    const name = x.channel || `Channel ${x.channel_id}`;
    // FastChannels is named by the source playing (NFL, Fubo TV), not by its line. "Default" is coax's own line name.
    const source = x.provider_type === "fastchannels" && (x.feeds || []).find((s) => s.playing)?.group;
    const via = [x.provider || x.provider_id || "", source || (x.line !== "Default" && x.line) || ""];
    const signal = x.signal || plays.find((p) => p.signal)?.signal;
    return `<div class="head">${d && d.art ? dvrArt(d) : logo(cached(x.logo), x.channel)}<div style="min-width:0;flex:1"><div class="title${d ? " two" : ""}"${d ? ` data-pop="${esc(d.show || d.title || name)}"` : ""}>${esc(d ? d.show || d.title || name : name)}</div>
        ${d && epLine(d) ? `<div class="faint small ellip">${esc(epLine(d))}</div>` : ""}
        <div class="faint small ellip">${(d ? [d.channel, name === (d.show || d.title) ? "" : name, ...via] : via).filter(Boolean).map(esc).join(" · ")}</div></div>
        ${state === "live" || state === "running" ? `<span class="live-pill">LIVE</span>` : `<span class="badge badge-warn">${esc(state)}</span>`}</div>
      ${d ? progressHtml(d) : ""}
      <div class="session-stats">
        <div><div class="stat-label">Viewers</div><div class="stat-value">${viewers.length + direct.length}</div></div>
        <div><div class="stat-label">Bitrate</div><div class="stat-value">${fmtRate(h[h.length - 1] || 0)}</div></div>
        <div><div class="stat-label">Uptime</div><div class="stat-value">${fmtDuration(x.uptime)}</div></div>
      </div>
      ${viewers.length || direct.length ? `<div class="viewer-list">${viewers.map(viewerHtml).join("")}${direct.length ? direct.map(directViewer).join("") : ""}</div>` : ""}
      <div class="row row-wrap" style="gap:6px">${signalBadge(signal)}${tcBadge(x)}${speedBadge(x)}${feedBadge(x)}${x.degraded ? `<span class="badge badge-warn" title="The last 10 minutes had repeated failovers or long gaps without video. coax is still recovering it on its own."><span class="dot"></span>Unsteady feed</span>` : ""}</div>
      ${gameHtml(x)}
      <details class="stream-details">
        <summary><span>Stream details</span><span class="faint small">${x.feeds?.length ? x.feeds.length + (x.feeds.length === 1 ? " source" : " sources") : "Bitrate history"}</span></summary>
        ${spark(h, key)}
        ${fmtHtml(x)}
        ${feedsHtml(x)}
      </details>
      ${x.recovery ? recoveryHtml(x) : ""}
      ${eventsHtml(x)}
      <div class="faint small" style="display:flex;gap:10px;flex-wrap:wrap;align-items:center"><span>${fmtBytes(x.bytes)} sent</span>${x.restarts ? `<span style="color:var(--warn)">${x.restarts} restart${x.restarts === 1 ? "" : "s"}</span>` : ""}<span style="margin-left:auto">${stopChannelButton(x, viewers.length, direct.length)}</span></div>`;
  }
}
function recoveryText(r, more) {
  const parts = [];
  const count = (n, word, plural = word + "s") => n + " " + (n === 1 ? word : plural);
  const duration = seconds => {
    const tenths = Math.round(seconds * 10);
    if (!tenths) return seconds ? "<0.1 s" : "0 s";
    const h = Math.floor(tenths / 36000), m = Math.floor(tenths / 600) % 60;
    const sec = (tenths % 600) / 10;
    return [h && h + " h", m && m + " min", sec && sec + " s"].filter(Boolean).join(" ");
  };
  if (r.covered_stalls != null) parts.push(count(r.covered_stalls, "stall") + " covered" +
    (more || r.covered_seconds == null ? "" : ` (${duration(r.covered_seconds)})`));
  if (r.covered_seconds != null && (more || r.covered_stalls == null)) parts.push(duration(r.covered_seconds) + " covered");
  if (r.failovers != null) parts.push(count(r.failovers, "failover"));
  if (r.minimum_reserve_seconds != null) parts.push(`Lowest observed reserve ${duration(r.minimum_reserve_seconds)}`);
  if (more) {
    if (r.reserve_exhaustions != null) parts.push(count(r.reserve_exhaustions, "reserve exhaustion"));
    if (r.recoveries != null) parts.push(count(r.recoveries, "recovery", "recoveries"));
  }
  return parts.join(" · ");
}
function recoveryHtml(x) {
  return `<details class="small recovery" data-channel="${esc(x.channel_id)}" style="overflow-wrap:anywhere">
    <summary style="cursor:pointer">${esc(recoveryText(x.recovery, false) || "Stream recovery")}</summary>
    <strong>Current session</strong>
    <div>${esc(recoveryText(x.recovery, true) || "No measurements yet.")}</div>
    ${x.game ? "" : '<strong>Channel recovery history</strong><section aria-live="polite"></section>'}
  </details>`;
}
async function loadRecovery() {
  const list = this.querySelector("section");
  if (!list) return;
  if (!this.open) { list.request = null; return; }
  const request = list.request = {};
  const current = () => this.isConnected && this.open && list.request === request;
  if (!list.textContent) list.textContent = "Loading…";
  try {
    const rows = await api.recovery(this.dataset.channel);
    if (!current()) return;
    const html = rows.map(({ t, complete, recovery }) => {
      const text = [new Date(t * 1000).toLocaleString(), complete ? "Complete" : "Incomplete",
        recoveryText(recovery, true)].filter(Boolean).join(" · ");
      return `<p>${esc(text)}</p>`;
    }).join("") || "No saved sessions yet.";
    if (list.innerHTML !== html) list.innerHTML = html;
  } catch {
    if (current()) list.textContent = "Could not load channel history.";
  } finally {
    if (list.request === request) {
      list.request = null;
      list.refreshAt = Date.now() + 60_000;  // Live totals update every poll. Saved sessions change less often.
    }
  }
}
function tcBadge(x) {
  const t = x.transcode || {};
  if (t.on) return `<span class="badge badge-ok" title="Encoding with ${esc(t.encoder || "")}"><span class="dot pulse"></span>Transcoding ${esc(t.profile || "")} · ${esc(/NVENC/.test(t.encoder) ? "NVENC" : /VAAPI/.test(t.encoder) ? "VAAPI" : "CPU")}</span>`;
  if (t.profile && t.profile !== "off") return `<span class="badge badge-warn" title="Transcoding is set but the engine has not reported its encoder yet"><span class="dot"></span>Transcode ${esc(t.profile)} starting</span>`;
  return `<span class="badge" title="Streams pass through untouched"><span class="dot" style="opacity:.5"></span>Passthrough</span>`;
}
// A game channel (Sports): its league and start, the source playing and how many it can fail over to.
function gameHtml(x) {
  const g = x.game;
  if (!g) return "";
  const f = x.feeds || [], cur = f.find((s) => s.playing);
  const when = g.start ? `${g.start * 1000 > Date.now() ? "Starts" : "Started"} ${new Date(g.start * 1000).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" })}` : "";
  const parts = [g.league?.name, when, f.length ? `${f.length} source${f.length === 1 ? "" : "s"}` : "Game over"].filter(Boolean);
  return `<div class="game-line small"><div class="stat-label">Game</div><div>${parts.map(esc).join(" · ")}</div>${cur ? `<div class="faint">Playing ${esc(cur.name || "stream " + cur.stream_id)} · ${esc(cur.provider_name)}</div>` : ""}</div>`;
}
function fmtHtml(x) {
  const f = x.input || {};
  if (!f.video && !f.audio) return "";
  return `<div class="src-fmt" title="The format the provider sends, before coax touches it. With transcoding on, Channels DVR gets coax's re-encoded stream instead."><span class="badge">From provider</span>
    <div class="src-fmt-lines small num">${f.video ? `<div>${esc(f.video)}</div>` : ""}${f.audio ? `<div>${esc(f.audio)}</div>` : ""}</div></div>`;
}
function feedsHtml(x) {
  const f = x.feeds || [];
  if (!f.length) return "";
  const at = (s) => `data-ch="${esc(x.channel_id)}" data-inst="${esc(x.instance || 0)}" data-p="${esc(s.provider)}" data-s="${esc(s.stream_id)}" data-n="${esc(s.name || "Stream " + s.stream_id)}" data-g="${esc(s.group || "")}" data-pn="${esc(s.provider_name)}"`;
  const cur = Math.max(0, f.findIndex((s) => s.playing));   // the row that stays when the list is collapsed
  const head = f.length > 1
    ? `<button type="button" class="stat-label feeds-toggle" data-feeds-toggle aria-expanded="false">Streams<span class="faint">· ${f.length - 1} more</span>${icon("chevron")}</button>`
    : `<div class="stat-label">Streams for this channel</div>`;
  // A game channel's streams are not in config: no drag, no Disable.
  return `<div class="feeds${f.length > 1 ? " collapsed" : ""}">${head}${f.map((s, i) => `<div class="feed${i === cur ? " cur" : ""}${s.playing ? " playing" : ""}${s.disabled ? " off" : ""}" ${at(s)}>
    ${x.game ? `<span class="drag-handle" aria-hidden="true"></span>` : `<button type="button" class="drag-handle" data-feed-drag aria-label="Move ${esc(s.name || "stream " + s.stream_id)}, Alt plus arrow keys" title="Drag to change the order">${icon("grip")}</button>`}
    <span class="ord num">${i + 1}</span>
    <span class="f-main" data-pop="${esc(s.name || "Stream " + s.stream_id)}" data-pop-sub="${esc(`${s.provider_name}${s.group ? " · " + s.group : ""} · stream ${s.stream_id}`)}"><span class="ellip f-name">${esc(s.name || "Stream " + s.stream_id)}</span><span class="faint small ellip">${esc(s.provider_name)}${s.group ? ` · ${esc(s.group)}` : ""} · <span class="num">${esc(s.stream_id)}</span></span></span>
    ${s.sign_in || s.never ? signInBadge(s.sign_in, s.never) : ""}
    ${s.playing ? `<span class="badge badge-ok"><span class="dot pulse"></span>Playing now</span>` : ""}
    ${s.disabled ? `<span class="badge badge-bad" title="Disabled by you: never played or used as a backup">Disabled</span>` : ""}
    ${s.blocked && !s.disabled ? `<button type="button" class="badge badge-blocked" data-unblock ${at(s)} data-pop="Blocked for ${esc(timeLeft(s.blocked_until))}" data-pop-sub="${esc((s.block_why ? `Smart Standby blocked it because ${s.block_why}. ` : "") + "Click to unblock it now.")}" data-pop-always>Blocked · ${esc(timeLeft(s.blocked_until))}</button>` : ""}
    <button class="btn btn-sm" data-feed-switch ${at(s)} ${s.playing || s.disabled || s.never ? "disabled" : ""}>Switch</button>
    ${x.game ? "" : `<label class="f-off" title="A disabled stream is never played or used as a backup"><input type="checkbox" data-feed-off ${at(s)} ${s.disabled ? "checked" : ""}> Disable</label>`}
  </div>`).join("")}</div>`;
}
// Drag a stream by its grip to change the channel's order, as in the Streams dialog. Polls leave the card alone
// while it is dragged; the order is saved on release (the main stream for the next tune, and the order a failover
// falls back on after streams proven to play cleanly).
let fdrag = null;
const feedRows = (list) => [...list.querySelectorAll(".feed")];
const feedKeys = (list) => feedRows(list).map((r) => `${r.dataset.p}~${r.dataset.s}`).join();
function onFeedDown(e) {
  const h = e.target.closest("[data-feed-drag]");
  if (!h || e.button !== 0) return;
  e.preventDefault();
  const list = h.closest(".feeds"), row = h.closest(".feed");
  fdrag = { list, row, id: e.pointerId, card: list.closest(".session-card"), before: feedKeys(list) };
  try { h.setPointerCapture(e.pointerId); } catch {}
  list.classList.add("reordering");
  row.classList.add("dragging");
}
function onFeedMove(e) {
  if (!fdrag || e.pointerId !== fdrag.id) return;
  e.preventDefault();
  const { list, row } = fdrag;
  const next = feedRows(list).find((r) => r !== row && e.clientY < r.getBoundingClientRect().top + r.getBoundingClientRect().height / 2);
  if (next ? next !== row.nextElementSibling : row !== list.lastElementChild) list.insertBefore(row, next || null);
  feedRows(list).forEach((r, i) => { r.querySelector(".ord").textContent = i + 1; });
}
function onFeedUp(e) {
  if (!fdrag || e.pointerId !== fdrag.id) return;
  const { list, row, before } = fdrag;
  fdrag = null;
  list.classList.remove("reordering");
  row.classList.remove("dragging");
  if (feedKeys(list) !== before) saveFeedOrder(list);
}
function onFeedKey(e) {
  const h = e.target.closest("[data-feed-drag]");
  if (!h || !e.altKey || !["ArrowUp", "ArrowDown"].includes(e.key)) return;
  e.preventDefault();
  if (e.repeat) return;   // one save per deliberate press: key-repeat would fire unserialized orders
  const row = h.closest(".feed"), list = row.parentElement;
  const sib = e.key === "ArrowUp" ? row.previousElementSibling : row.nextElementSibling;
  if (!sib || !sib.classList.contains("feed")) return;
  if (e.key === "ArrowUp") list.insertBefore(row, sib); else list.insertBefore(sib, row);
  h.focus();
  saveFeedOrder(list);
}
async function saveFeedOrder(list) {
  const rows = feedRows(list);
  const card = list.closest(".session-card");
  try {
    await api.setChannelStreams(rows[0].dataset.ch, rows.map((r) => ({ provider: r.dataset.p, stream_id: r.dataset.s })), "order");
    toast("Stream order saved", "The stream playing now keeps playing. At a failover, coax tries the most reliable stream first (by Smart Standby score) and uses this order when they tie.", "ok", 6000);
  } catch (err) { toastError("Could not save the stream order", err); }
  if (card) card._html = null;   // redraw from the server's order on the next poll
  poll();
}
function timeLeft(t) {
  const m = Math.max(1, Math.round(((Number(t) || 0) * 1000 - Date.now()) / 60000));
  return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}m`;
}
// The Stop button shown now for the same play or channel as b: a poll may have replaced it (or removed its card).
function sameStop(b) {
  const same = (x) => ["stop", "ch", "inst", "viewer"].every((f) => x.dataset[f] === b.dataset[f]);
  return $$("[data-stop]", root).find(same) || null;
}
async function onStop(b) {
  if (b.disabled) return;
  const viewer = b.dataset.stop === "viewer";
  const ok = await confirmDialog({
    title: `Stop ${b.dataset.n}?`,
    message: viewer ? "Disconnect only this viewer. Other viewers keep playing. The player may reconnect automatically." : b.dataset.watch
      ? "Stop this watch? The browser playing it stops, and its provider line is free."
      : "This ends the stream now and frees its provider line. Whoever is watching it in Channels DVR sees it stop; a recording of it stops too.",
    confirm: viewer ? "Disconnect viewer" : "Stop stream",
    danger: true,
  });
  if (!ok) return;
  const shown = sameStop(b);
  if (shown) shown.disabled = true;
  try {
    const r = await api.stopStream(viewer ? { type: "viewer", viewer_id: b.dataset.viewer } : { type: "channel", channel_id: b.dataset.ch, instance: Number(b.dataset.inst) });
    if (r?.ok === false) toast("Nothing to stop", `${b.dataset.n}: ${r.text}`, "warn", 5000);
    else if (viewer) toast("Viewer disconnected", b.dataset.n, "ok", 5000);
    else toast("Stream stopped", `${b.dataset.n} stopped; its provider line is free.`, "ok", 5000);
  } catch (err) {
    toastError(viewer ? "Could not disconnect the viewer" : "Could not stop the stream", err);
    const again = sameStop(b);
    if (again) again.disabled = false;
  }
  poll();
}
async function onFeedClick(e) {
  const dv = e.target.closest("[data-dvr-stop], [data-job]");
  if (dv) return onDvrAction(dv);
  const st = e.target.closest("[data-stop]");
  if (st) return onStop(st);
  const tg = e.target.closest("[data-feeds-toggle]");
  if (tg) {
    const card = tg.closest(".session-card"), key = card.dataset.key;
    if (!openFeeds.delete(key)) openFeeds.add(key);
    return showFeeds(card);
  }
  // The box of the one stream shown opens the list too; its own controls keep doing their job.
  const box = e.target.closest(".feeds.collapsed .feed");
  if (box && !e.target.closest("button:not(:disabled), label, input")) {
    const card = box.closest(".session-card");
    openFeeds.add(card.dataset.key);
    return showFeeds(card);
  }
  const u = e.target.closest("[data-unblock]");
  if (u) {
    if (u.disabled) return;
    u.disabled = true;
    try {
      await api.unblockFeed(u.dataset.ch, { provider: u.dataset.p, stream_id: u.dataset.s });
      toast("Stream unblocked", `${u.dataset.n} (stream ${u.dataset.s}) can be played and used as a backup again.`, "ok", 5000);
    } catch (err) { toastError("Could not unblock the stream", err); u.disabled = false; }
    poll();
    return;
  }
  const b = e.target.closest("[data-feed-switch]");
  if (!b || b.disabled) return;
  b.disabled = true;
  try {
    await api.switchFeed(b.dataset.ch, { instance: Number(b.dataset.inst), provider: b.dataset.p, stream_id: b.dataset.s });
    toast("Switching streams", `Switching to ${b.dataset.n} (stream ${b.dataset.s}, ${b.dataset.pn}${b.dataset.g ? `, group ${b.dataset.g}` : ""}).`, "ok", 5000);
  } catch (err) { toastError("Could not switch streams", err); b.disabled = false; }
  poll();
}
async function onFeedChange(e) {
  const c = e.target.closest("[data-feed-off]");
  if (!c) return;
  const off = c.checked;
  const what = `${c.dataset.n} (stream ${c.dataset.s}, ${c.dataset.pn}${c.dataset.g ? `, group ${c.dataset.g}` : ""})`;
  try {
    const r = await api.setFeedDisabled(c.dataset.ch, { provider: c.dataset.p, stream_id: c.dataset.s, disabled: off });
    toast(off ? "Stream disabled" : "Stream enabled", off ? `Disabled ${what}. coax will not play it or use it as a backup.${r && r.switched ? " " + r.switched + "." : ""}` : `Enabled ${what} again.`, off ? "warn" : "ok", 8000);
  } catch (err) { c.checked = !off; toastError("Could not change the stream", err); }
  poll();
}
function feedBadge(x) {
  const n = Number(x.stream_no) || 1;
  return n === 1 ? `<span class="badge" title="Playing the channel's first stream"><span class="dot"></span>Main stream</span>`
    : `<span class="badge badge-warn" title="Playing a backup stream after a failover"><span class="dot pulse"></span>Backup stream ${n}</span>`;
}
const EV_ICON = { failover: "⇄", placeholder: "⛔", avsync: "♪", rejoin: "↻", speed: "⏱", reserve: "▣", stall: "…",
  error: "!", keepalive: "♥", recording: "●", viewers: "👥", transcode: "⚙", restart: "↻" };
function eventsHtml(x) {
  const ev = (x.events || []).slice().reverse();
  if (!ev.length) return `<div class="ev-empty faint small">No corrections needed so far.</div>`;
  const time = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
  const recent = ev.find((e) => e.level !== "info" && Date.now() / 1000 - e.t < 600);
  const hint = recent ? `Recent issue · ${recent.text}` : "";
  return `<details class="events">
    <summary><span>What coax corrected</span><span class="${recent ? "badge badge-warn" : "faint small"}"${hint ? ` title="${esc(hint)}"` : ""}>${ev.length} event${ev.length === 1 ? "" : "s"}${hint ? `<span class="sr-only"> · ${esc(hint)}</span>` : ""}</span></summary>
    <ol tabindex="0" aria-label="Stream corrections">${ev.map((e) => `<li class="ev ev-${esc(e.level)}"><span class="ev-t num">${esc(time(e.t))}</span><span class="ev-i">${EV_ICON[e.kind] || "•"}</span><span class="ev-x">${esc(e.text)}</span></li>`).join("")}</ol></details>`;
}
function speedBadge(x) {
  const s = x.speed || {};
  const r = s.reserve != null ? ` · ${s.reserve}s reserve` : "";
  if (s.empty) return `<span class="badge badge-bad" title="The reserve is empty: video plays as fast as the provider sends it, so stalls show on screen"><span class="dot"></span>Live edge, no reserve</span>`;
  if (s.slow) return `<span class="badge badge-warn" title="Refilling the reserve: video and audio play 3% slower until it is back up"><span class="dot pulse"></span>Behind real time, 3% slower${esc(r)}</span>`;
  return `<span class="badge badge-ok" title="Playing at real speed"><span class="dot"></span>Real time${esc(r)}</span>`;
}
function spark(vals, key) {
  const w = 300, h = 44;
  if (vals.length < 2) return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true"><line x1="0" y1="${h - 2}" x2="${w}" y2="${h - 2}" stroke="var(--border-strong)" stroke-dasharray="3 4"/></svg>`;
  const max = Math.max(...vals, 1);
  const step = w / (SPARK_N - 1);
  const off = (SPARK_N - vals.length) * step;
  const pts = vals.map((v, i) => [off + i * step, h - 3 - (v / max) * (h - 8)]);
  const line = pts.map((p, i) => `${i ? "L" : "M"}${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
  const id = `sg-${String(key).replace(/[^a-z0-9]/gi, "")}`;
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="Throughput over the last two minutes">
    <defs><linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="var(--accent)" stop-opacity=".35"/><stop offset="1" stop-color="var(--accent)" stop-opacity="0"/></linearGradient>
    <linearGradient id="${id}l" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#5EEAD4"/><stop offset=".55" stop-color="#22D3EE"/><stop offset="1" stop-color="#6366F1"/></linearGradient></defs>
    <path d="${line} L${pts[pts.length - 1][0]} ${h} L${pts[0][0]} ${h} Z" fill="url(#${id})"/>
    <path d="${line}" fill="none" stroke="url(#${id}l)" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>
    <circle cx="${pts[pts.length - 1][0]}" cy="${pts[pts.length - 1][1]}" r="2.6" fill="var(--copper)"/></svg>`;
}

// ---------- Channels DVR: what its clients play, what it records, tuners and disk (app.dvrmon) ----------
async function pollDvr(force = false) {
  if (dvrBusy) { if (force) dvrAt = 0; return; }   // forced during a read: the next tick asks again
  if (!force && Date.now() - dvrAt < DVR_MS) return;
  const mine = dvrMount;
  dvrBusy = true; dvrAt = Date.now();
  let d = null;
  try { d = await api.dvrMonitor(); }
  catch (e) { if (e.status !== 503) { if (mine === dvrMount) dvrBusy = false; return; } }   // 503: no monitor; anything else keeps what is shown
  if (mine === dvrMount) dvrBusy = false;   // this mount's own read is done (an older mount's read never flips the flag of its successor)
  if (mine !== dvrMount || !root.isConnected) return;   // from an earlier mount: the new page reads afresh
  const on = !!d?.enabled;
  $("#dvrCard", root).hidden = !on;
  dvrPlays = on ? d.now_playing || [] : [];
  if (shown) drawSessions(shown.sessions, shown.direct, shown.lines);
  if (!on) { $("#dvrNote", root).textContent = ""; return; }
  $("#dvrNote", root).textContent = d.stale ? `Channels DVR is not answering${d.at ? `, last read ${fmtAgo(new Date(d.at * 1000).toISOString())}` : ""}` : "";
  const body = dvrCardHtml(d), el = $("#dvrBody", root);
  if (el._html !== body) {
    const a = document.activeElement;
    const jobKey = a && el.contains(a) && a.hasAttribute("data-job") ? [a.dataset.job, a.dataset.id || ""] : null;
    el.innerHTML = body; el._html = body;
    if (jobKey) el.querySelector(`[data-job="${CSS.escape(jobKey[0])}"][data-id="${CSS.escape(jobKey[1])}"]`)?.focus({ preventScroll: true });
  }
}
const art = (p) => p ? location.origin + p : "";   // logo() takes only absolute addresses; these are coax's own
const clock = (s) => {
  s = Math.max(0, Math.floor(Number(s) || 0));
  const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${x}` : `${m}:${x}`;
};
const epLine = (x) => [x.season != null && x.episode != null ? `S${x.season} E${x.episode}` : "", x.episode_title && x.episode_title !== x.title ? x.episode_title : ""].filter(Boolean).join(" · ");
const KIND = { live: "", recording: "Recording", video: "Video", web: "Web player" };
const dvrArt = (x) => `<span class="dvr-art">${x.art ? `<img src="${esc(art(x.art))}" alt="" data-fb="">` : icon("film")}</span>`;
const playBadges = (x) => [x.paused ? `<span class="badge badge-warn">${icon("pause", 'style="width:11px;height:11px"')}Paused</span>` : "",
  x.delivery ? `<span class="badge" title="How the stream reaches this device">${esc(x.delivery)}</span>` : "",
  x.resolution ? `<span class="badge">${esc(x.resolution)}</span>` : ""].join("");
const dvrStopButton = (x) => x.stoppable ? `<button type="button" class="btn btn-sm btn-danger" data-dvr-stop="${esc(x.key)}" data-n="${esc(x.show || x.title || "")}" data-c="${esc(x.alias || x.client || "")}" title="Stops playback on this device only">Stop</button>` : "";
function progressHtml(x) {
  const dur = Number(x.duration) || 0, pos = Math.min(Number(x.position) || 0, dur || Infinity);
  if (x.position == null) return "";
  const bar = dur ? `<div class="meter fill" role="progressbar" aria-label="${x.kind === "live" ? "Program progress" : "Playback position"}" aria-valuemin="0" aria-valuemax="${Math.round(dur)}" aria-valuenow="${Math.round(pos)}"><span style="width:${(pos / dur * 100).toFixed(1)}%"></span></div>` : "";
  return `<div class="dvr-dyn">${bar}<span class="faint small num">${clock(pos)}${dur ? ` / ${clock(dur)}` : ""}${x.kind === "live" ? " of this program" : ""}</span></div>`;
}
// Antenna reception as the tuner reports it; errors are what matters, strength and quality are only figures.
function signalBadge(s, why = "The antenna tuner reports reception errors") {
  if (!s) return "";
  if (s.symbol < 90 || s.recent_err >= 20) return `<span class="badge badge-warn" title="${esc(why)}"><span class="dot"></span>Signal errors</span>`;
  return `<span class="badge" title="Reception at the antenna tuner">Signal ${esc(s.strength)}% · Quality ${esc(s.quality)}% · No errors</span>`;
}
// What Channels DVR plays that is no coax session: a recording, a video, another source's channel. Several viewers of
// one channel share the card.
function dvrInner(plays) {
  const x = plays[0], many = plays.length > 1;
  const signal = signalBadge(plays.find((p) => p.signal)?.signal, "Channels DVR plays this antenna channel itself, so coax cannot switch it.");
  const name = x.show || x.title || "Unknown", ep = epLine(x);
  const ch = x.channel ? `${logo(art(x.logo), x.channel_name || x.channel, "logo-sm")}<span class="ellip">${esc(x.channel)}${x.channel_name ? ` · ${esc(x.channel_name)}` : ""}</span>` : "";

  return `<div class="head">${dvrArt(x)}
      <div style="min-width:0;flex:1"><div class="title" data-pop="${esc(name)}"${ep ? ` data-pop-sub="${esc(ep)}"` : ""}>${esc(name)}</div>
      ${ep ? `<div class="faint small ellip">${esc(ep)}</div>` : ""}${ch ? `<div class="dvr-ch faint small">${ch}</div>` : ""}</div>
      ${x.kind === "live" ? `<span class="live-pill">LIVE</span>` : `<span class="badge">${esc(KIND[x.kind] || x.kind)}</span>`}</div>
    ${progressHtml(x)}
    <div>${many ? `<div class="stat-label">${plays.length} viewers</div>` : ""}
      <div class="viewer-list">${plays.map((d) => viewerHtml({ c: { name: d.client, device: d.device, platform: d.platform, ip: d.ip }, d })).join("")}</div>
    </div>
    ${signal ? `<div class="row row-wrap">${signal}</div>` : ""}`;
}
function dvrWhen(t) {
  const d = new Date(t * 1000), time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const days = Math.round((new Date(d).setHours(0, 0, 0, 0) - new Date().setHours(0, 0, 0, 0)) / 864e5);
  return days === 1 ? `Tomorrow ${time}` : days ? `${d.toLocaleDateString([], { weekday: "short" })} ${time}` : time;
}
function dvrJob(j, buttons, cls = "") {
  const ep = epLine(j), ch = j.channel ? `${esc(j.channel)}${j.channel_name ? ` · ${esc(j.channel_name)}` : ""}` : "";
  const when = j.end ? `${dvrWhen(j.start)}–${new Date(j.end * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}` : dvrWhen(j.start);
  return `<div class="dvr-job${cls}">${logo(art(j.logo), j.channel_name || j.title, "logo-sm")}
    <div style="min-width:0;flex:1"><div class="ellip" style="font-weight:600">${esc(j.title)}</div>
    <div class="faint small ellip">${[ep && esc(ep), ch].filter(Boolean).join(" · ")}</div><div class="faint small num">${esc(when)}</div></div>${buttons}</div>`;
}
function dvrCardHtml(d) {
  const at = (j, op, label, kind = "") => `<button type="button" data-need="admin" class="btn btn-sm${kind}" data-job="${esc(op)}" data-id="${esc(j.id)}" data-n="${esc(j.title)}">${label}</button>`;
  const rec = d.recording || [], up = d.upcoming || [];
  const t = d.tuners || {}, disk = d.disk || {};
  const used = disk.total ? Math.min(100, (1 - disk.free / disk.total) * 100) : 0;
  return `<div class="stat-label">Recording now</div>
    ${rec.length ? rec.map((j) => dvrJob(j, at(j, "stop", "Stop", " btn-danger"))).join("") : `<p class="faint small dvr-empty">Nothing is recording.</p>`}
    <div class="stat-label">Coming up</div>
    ${up.length ? up.map((j) => dvrJob(j, j.skipped ? at(j, "unskip", "Unskip") : j.series ? at(j, "skip", "Skip") : at(j, "cancel", "Cancel"), j.skipped ? " skipped" : "")).join("") : `<p class="faint small dvr-empty">Nothing in the next 24 hours.</p>`}
    <div class="dvr-meters">
      ${t.total ? `<div><div class="row"><span class="small">Tuners</span><span class="spacer"></span><span class="num small">${fmtInt(t.in_use)} of ${fmtInt(t.total)} in use</span></div>
        <div class="meter fill"><span style="width:${Math.min(100, (t.in_use / t.total) * 100)}%"></span></div></div>` : ""}
      ${disk.total ? `<div><div class="row"><span class="small">Disk</span><span class="spacer"></span><span class="num small">${fmtBytes(disk.free)} free of ${fmtBytes(disk.total)}</span></div>
        <div class="meter fill"><span style="width:${used.toFixed(1)}%"></span></div></div>` : ""}
    </div>`;
}
const DVR_ASK = {
  stop: (n) => ({ title: `Stop recording ${n}?`, message: "The recording stops now. What has been recorded so far is kept in Channels DVR.", confirm: "Stop recording", danger: true }),
  skip: (n) => ({ title: `Skip ${n}?`, message: "Channels DVR will not record this airing. The series pass keeps recording the others, and Unskip brings this one back.", confirm: "Skip", danger: true }),
  unskip: (n) => ({ title: `Record ${n} again?`, message: "Channels DVR puts this airing back on its schedule.", confirm: "Unskip" }),
  cancel: (n) => ({ title: `Cancel the recording of ${n}?`, message: "This one-time recording is removed from the Channels DVR schedule.", confirm: "Cancel recording", danger: true }),
};
const DVR_DONE = { stop: "Recording stopped", skip: "Airing skipped", unskip: "Airing back on the schedule", cancel: "Recording canceled" };
async function onDvrAction(b) {
  if (b.disabled) return;
  const stop = b.hasAttribute("data-dvr-stop"), op = b.dataset.job, n = b.dataset.n || "this";
  const ask = stop ? { title: `Stop playback on ${b.dataset.c}?`, message: `${n} stops playing in the Channels app on ${b.dataset.c}.`, confirm: "Stop", danger: true } : DVR_ASK[op]?.(n);
  if (ask && !(await confirmDialog(ask))) return;
  b.disabled = true;
  try {
    if (stop) await api.dvrStopPlayback(b.dataset.dvrStop);
    else await api.dvrJob(op, b.dataset.id);
    toast(stop ? "Playback stopped" : DVR_DONE[op], n, "ok", 5000);
  } catch (err) { toastError(stop ? "Could not stop playback" : "Channels DVR did not take it", err); b.disabled = false; }
  pollDvr(true);
}

function bridgeActivity(activity) {
  if (!activity) return "";
  const parts = Object.entries(activity.clients).map(([name, count]) =>
    `<strong>${esc(name)}</strong> · ${count} direct`);
  if (activity.live) parts.push(`${activity.live} live through FastChannels`);
  if (!parts.length) return "";
  const pool = activity.shared ? " · shared slots" : "";
  return `<div class="small" style="overflow-wrap:anywhere"><span class="badge ${activity.stale ? "" : "badge-ok"}">${activity.stale ? "Bridge · last known" : "Bridge active"}</span> ${parts.join(" · ")}${pool}</div>`;
}

function drawLines(lines) {
  const el = $("#lines", root);
  if (!lines.length) { el.innerHTML = `<p class="faint small" style="padding:14px 0">No provider lines yet. <a href="#/providers">Add a provider</a>.</p>`; return; }
  el.innerHTML = lines.map((l) => {
    const max = Number(l.max) || 0, used = Number(l.used) || 0;
    const meter = max && max <= 12
      ? `<div class="meter">${Array.from({ length: max }, (_, i) => `<span class="seg-slot ${i < used ? (used >= max ? "full" : "on") : ""}"></span>`).join("")}</div>`
      : `<div class="meter fill"><span style="width:${max ? Math.min(100, (used / max) * 100) : used ? 100 : 0}%;${!max ? "opacity:.5" : ""}"></span></div>`;
    return `<div class="line-usage"><div class="row"><span style="font-weight:600" class="ellip">${esc(l.provider_name || l.provider)}</span><span class="faint small ellip">${esc(l.line_name || l.line)}</span><span class="spacer"></span><span class="num small ${max && used >= max ? "copper" : ""}">${l.bridge_activity ? "Coax " : ""}${used} / ${max || "∞"}</span></div>
      ${meter}${bridgeActivity(l.bridge_activity)}${(l.channels || []).length ? `<div class="faint small ellip">${l.channels.map((c) => esc(c.name || c.id)).join(", ")}</div>` : ""}</div>`;
  }).join("");
}

function drawRefresh(map) {
  const el = $("#refresh", root);
  const items = Object.values(map || {});
  if (!items.length) { el.innerHTML = `<p class="faint small" style="padding:14px 0">No refresh has run since startup.</p>`; return; }
  el.innerHTML = items.map((r) => {
    const busy = r.state === "running";
    const st = busy ? `<span class="badge badge-info"><span class="dot"></span>running</span>` : r.ok === false || r.state === "error" ? `<span class="badge badge-bad"><span class="dot"></span>failed</span>` : `<span class="badge badge-ok"><span class="dot"></span>ok</span>`;
    return `<div class="refresh-row"><div style="flex:1;min-width:0"><div class="row" style="gap:8px"><span style="font-weight:600" class="ellip">${esc(r.name || r.provider)}</span>${st}</div>
      <div class="faint small" style="overflow-wrap:anywhere">${busy ? "Reading catalog" : r.state === "error" || r.ok === false ? esc(r.error || "") : `${fmtInt(r.streams)} streams · +${fmtInt(r.added || 0)} new · ${fmtInt(r.vanished_count || 0)} vanished${r.auto_added ? ` · ${fmtInt(r.auto_added)} auto-added` : ""}`}</div></div>
      <span class="faint small num" title="${esc(r.finished_at || r.at || "")}">${fmtAgo(r.finished_at || r.at || r.started_at)}</span></div>`;
  }).join("");
}

let logPolling = false, logPollGen = 0;
async function pollLog() {
  // One poll at a time per mount (Dec 2026 review, as in logs.js): overlapping polls with the same seq
  // duplicated lines, and an earlier mount's pending poll must neither suppress this mount's initial tail
  // nor feed it a stale delta (CodeRabbit review, PR #43).
  if (logPolling) return;
  const gen = logPollGen;
  logPolling = true;
  try {
    let r;
    try { r = await api.log(logSeq ?? undefined, logSeq == null ? 300 : 500); } catch { return; }
    if (gen !== logPollGen || !root.isConnected) return;
    const lines = Array.isArray(r) ? r : r?.lines || [];
    if (r?.last_seq != null) logSeq = r.last_seq;
    if (!lines.length && logLines.length) return;
    logLines = logLines.concat(lines).slice(-1000);
    const el = $("#log", root);
    if (!logLines.length) { el.innerHTML = `<span class="ts">Waiting for log lines…</span>`; return; }
    el.innerHTML = logLines.map((l) => {
      if (typeof l === "string") return esc(l);
      const lv = ({ WARNING: "WARN", CRITICAL: "CRIT", ERROR: "ERROR" })[String(l.level || "").toUpperCase()] || String(l.level || "").toUpperCase();
      const cls = lv.startsWith("ERR") || lv === "CRIT" ? "lv-err" : lv.startsWith("WARN") ? "lv-warn" : "";
      const ts = l.ts ? (typeof l.ts === "number" ? new Date(l.ts * 1000) : new Date(l.ts)).toLocaleTimeString([], { hour12: false }) : "";
      return `<span class="ts">${esc(ts)}</span> <span class="${cls}">${esc(lv.padEnd(5).slice(0, 5))}</span> ${l.name ? `<span class="ts">${esc(l.name)}</span> ` : ""}<span class="${cls}">${esc(l.msg ?? "")}</span>`;
    }).join("\n");
    if (follow) scrollLog();
  } finally { if (gen === logPollGen) logPolling = false; }
}
function scrollLog() { const el = $("#log", root); if (el) el.scrollTop = el.scrollHeight; }
