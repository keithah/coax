// Providers: Xtream or M3U sources, each with one or more lines (connection pools), test, refresh, group picker.
import { api, ApiError } from "../api.js";
import { $, $$, esc, icon, toast, toastError, openModal, confirmDialog, emptyState, skeletonCards, busy, switchHtml, checkHtml, signInBadge, fmtAgo, fmtInt, debounce } from "../ui.js";
import { invalidate, loadConfig, normalizeGroups } from "../state.js";

let root, providers = [], plexAvailable = false, loadGen = 0, loadFailed = false, pageGen = 0;

// Plex exists only when coax runs with PLEX=1; without it, no text on this page mentions Plex.
const plexPlace = () => (plexAvailable ? "Plex, " : "");
function vodIntro() {
  return `Choose which movie and series groups are available on the <b>On demand</b> page. Making a group available adds nothing by itself: on the On demand page you pick single titles from it for Channels DVR, ${plexPlace()}Jellyfin or Emby, or switch on Add all to add the whole group. Groups the provider adds later start unavailable. ${plexAvailable
    ? "Titles play as the provider sends them; coax converts one only for a Plex app that cannot play it, and only with that switched on in Settings, Plex."
    : "Titles play as the provider sends them; coax never transcodes them."}`;
}

let sub = null;   // the Limits page (#/providers/limits) while it is shown in place of the list

export async function mount(el) {
  sub = null;
  if (/^#\/?providers\/limits/i.test(location.hash)) {
    const gen = ++pageGen, mod = await import("./limits.js");
    if (gen !== pageGen) return;   // left while it loaded
    sub = mod;
    return mod.mount(el);
  }
  root = el;
  root.innerHTML = `
    <div class="page-head">
      <div><div class="eyebrow">Sources</div><h1>Providers</h1>
      <p class="sub">Xtream Codes, M3U playlists, FastChannels or an HDHomeRun tuner. Add several lines per provider to pool their connections. The order here is the Auto-match priority: a match from the top provider becomes the main stream, the next ones back it up.</p></div>
      <div class="page-actions"><button class="btn btn-primary" data-act="add" data-need="admin">${icon("plus")}Add provider</button></div>
    </div>
    <div class="grid" id="pList">${skeletonCards(2, 200)}</div>`;
  root.onclick = onClick;
  root.onchange = onPower;
  await load();
}
export function unmount() { sub?.unmount(); loadGen++; pageGen++; }   // a load/save finishing after leaving toasts and renders nowhere

async function load() {
  const gen = ++loadGen;   // a load overtaken by a newer one (or by a move) never renders its older list
  try {
    plexAvailable = (await loadConfig()).plex_available === true;
    const list = await api.listProviders();
    if (gen !== loadGen) return;
    providers = list; loadFailed = false;
  } catch (e) {
    if (gen !== loadGen) return;
    // Keep the previous list: a transient failure must not render "No providers yet" and invite a duplicate.
    loadFailed = true;
    toastError("Could not load providers", e);
  }
  render();
}

function render() {
  const list = $("#pList", root);
  if (!providers.length) {
    // A failed load says so with a retry, never "No providers yet" (which invites creating a duplicate).
    list.innerHTML = loadFailed
      ? `<div class="card">${emptyState({
          title: "Providers could not load",
          text: "coax did not answer. Your providers were not changed.",
          actions: `<button class="btn btn-primary" data-act="retry-load">${icon("refresh")}Retry</button>`,
        })}</div>`
      : `<div class="card">${emptyState({
          title: "No providers yet",
          text: "Add your IPTV service with its Xtream Codes login, or paste an M3U playlist URL. You can add more lines later to pool connections.",
          actions: `<button class="btn btn-primary" data-act="add" data-need="admin">${icon("plus")}Add provider</button>`,
        })}</div>`;
    return;
  }
  list.innerHTML = providers.map(cardHtml).join("");
}

// Priority: move a provider one place up or down and save the new order. One save at a time, so the order saved last
// is the order shown.
let moving = false;
async function move(p, step) {
  const i = providers.indexOf(p), j = i + step;
  if (moving || j < 0 || j >= providers.length) return;
  moving = true;
  loadGen++;   // a load started before the move would render the old order
  [providers[i], providers[j]] = [providers[j], providers[i]];
  const focus = () => $(`[data-id="${CSS.escape(p.id)}"] [data-act="${step < 0 ? "up" : "down"}"]`, root)?.focus();
  render();
  focus();
  try {
    await api.reorderProviders(providers.map((x) => x.id));
    invalidate("providers");
  } catch (e) {
    toastError("Could not save the new order", e);
  } finally {
    moving = false;
  }
  await load();   // the order the server kept
  focus();
}

function cardHtml(p) {
  const lines = p.lines || [];
  const bridges = p.bridges || [];
  // Show only a known feed slug. Arbitrary playlist paths and queries can contain credentials.
  const bridgeLabel = (url) => {
    try {
      const feed = new URL(url), server = new URL(p.server);
      if (!["http:", "https:"].includes(feed.protocol)) return "";
      const prefix = server.pathname.replace(/\/+$/, "") + "/feeds/";
      if (feed.origin !== server.origin || !feed.pathname.startsWith(prefix)) return feed.origin;
      const slug = feed.pathname.slice(prefix.length).match(/^([a-zA-Z0-9_-]+)\/m3u\//)?.[1];
      return slug ? `${feed.origin} · ${slug}` : feed.origin;
    } catch {
      return "";
    }
  };
  const slots = lines.reduce((a, l) => (a === Infinity || !Number(l.max_streams) ? Infinity : a + Number(l.max_streams)), 0);
  const cat = p.catalog || {};
  const r = p.refresh || {};
  const state = r.state === "running" ? `<span class="badge badge-info"><span class="dot"></span>Refreshing</span>`
    : r.state === "error" || r.ok === false ? `<span class="badge badge-bad" title="${esc(r.error || "")}"><span class="dot"></span>Refresh failed</span>`
    : cat.fetched_at ? `<span class="badge badge-ok"><span class="dot"></span>Catalog ready</span>`
    : `<span class="badge badge-warn"><span class="dot"></span>Not fetched</span>`;
  const host = p.type === "m3u" ? p.m3u_url : p.server;
  const fc = p.type === "fastchannels";
  const typeLabel = fc ? "FastChannels" : p.type === "hdhomerun" ? "HDHomeRun" : p.type === "dvrhdhr" ? "DVR tuners" : p.type === "m3u" ? "M3U" : "Xtream";
  // FastChannels: the last sync problem as a warning, else how many channels coax has turned on there.
  const fcLine = !fc || !p.fc_sync ? ""
    : p.fc_sync.error ? `<div class="small" style="color:var(--warn);margin-top:6px">${esc(p.fc_sync.error)}</div>`
    : `<div class="faint small" style="margin-top:6px">${fmtInt(p.fc_sync.owned || 0)} channel${Number(p.fc_sync.owned) === 1 ? "" : "s"} turned on in FastChannels</div>`;
  const sourceErrors = Object.entries(p.source_errors || {}).map(([source, error]) => `<div class="small" style="color:var(--warn);margin-top:6px;overflow-wrap:anywhere">${esc(source)}: ${esc(error)}</div>`).join("");
  const on = p.enabled !== false;
  // Xtream plan expiry, when the panel reports one: warns in the last week, red once it has passed.
  const exp = Number(cat.expires) > 0 ? new Date(Number(cat.expires) * 1000) : null;
  const days = exp ? (exp - Date.now()) / 864e5 : null;
  const expires = exp ? `<span class="badge ${days < 0 ? "badge-bad" : days < 7 ? "badge-warn" : ""}" title="Plan expiry reported by the provider">${days < 0 ? "Expired" : "Expires"} ${esc(exp.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }))}</span>` : "";
  return `<article class="card provider-card${on ? "" : " is-off"}" data-id="${esc(p.id)}">
    <div class="provider-top">
      <div class="provider-glyph ${p.type === "m3u" ? "m3u" : ""}">${icon(p.type === "m3u" ? "lineups" : "signal")}</div>
      <div style="flex:1;min-width:0">
        <div class="row row-wrap" style="gap:8px"><span class="provider-title">${esc(p.name)}</span>
          <span class="badge">${typeLabel}</span>${p.via_dvr ? `<span class="badge badge-info">Used through Channels DVR</span>` : ""}<span class="badge">${esc((p.format || "hls").toUpperCase())}</span>${on ? state : `<span class="badge badge-warn"><span class="dot"></span>Off</span>`}${expires}</div>
        <div class="faint small mono ellip" style="margin-top:4px">${esc(redact(host || ""))}</div>
        ${r.state === "error" && r.error ? `<div class="small" style="color:var(--bad);margin-top:6px">${esc(r.error)}</div>` : ""}
        ${fc ? bridges.map((bridge, index) => `<div class="faint small mono ellip" style="margin-top:4px">DRM bridge ${index + 1}, ${fmtInt(Number(bridge.max_streams) || 1)} tune${Number(bridge.max_streams) === 1 ? "" : "s"}: ${esc(bridgeLabel(bridge.url))}</div>`).join("") : ""}
        ${fcLine}${sourceErrors}
        ${r.vanished_count ? `<div class="small" style="color:var(--warn);margin-top:6px">${fmtInt(r.vanished_count)} streams vanished in the last refresh. Affected channels are flagged on the Channels page.</div>` : ""}
      </div>
      <div class="row" style="flex:none">
        <button class="btn btn-sm btn-ghost btn-icon" data-act="up" aria-label="Move ${esc(p.name)} up in Auto-match priority" title="Higher Auto-match priority">${icon("arrowUp")}</button>
        <button class="btn btn-sm btn-ghost btn-icon" data-act="down" aria-label="Move ${esc(p.name)} down in Auto-match priority" title="Lower Auto-match priority">${icon("arrowDown")}</button>
        ${switchHtml("", on, on ? "On" : "Off", `data-power aria-label="${esc(p.name)} on or off"`)}
        <button class="btn btn-sm" data-act="test">${icon("plug")}Test</button>
        <button class="btn btn-sm" data-act="refresh">${icon("refresh")}Refresh</button>
        <button class="btn btn-sm" data-act="groups">${icon("filter")}Groups</button>
        ${fc ? `<a class="btn btn-sm" href="#/providers/limits">${icon("gauge")}Limits</a>` : ""}
        ${fc || p.type === "hdhomerun" ? "" : `<button class="btn btn-sm" data-act="vod">${icon("film")}On demand groups</button>`}
        <button class="btn btn-sm btn-ghost btn-icon" data-act="edit" aria-label="Edit ${esc(p.name)}">${icon("edit")}</button>
        <button class="btn btn-sm btn-ghost btn-icon btn-danger" data-act="delete" data-need="admin" aria-label="Delete ${esc(p.name)}">${icon("trash")}</button>
      </div>
    </div>
    <div class="provider-stats">
      <div><div class="stat-label">Lines</div><div class="stat-value">${lines.length}</div></div>
      <div><div class="stat-label">Max streams</div><div class="stat-value">${slots === Infinity ? "∞" : slots}</div></div>
      <div><div class="stat-label">Groups selected</div><div class="stat-value">${(p.groups || []).length}<span class="faint" style="font-size:12px"> / ${fmtInt(cat.groups ?? 0)}</span></div></div>
      <div><div class="stat-label">Catalog</div><div class="stat-value">${fmtInt(cat.streams ?? 0)}</div><div class="faint small">${cat.fetched_at ? `updated ${fmtAgo(cat.fetched_at)}` : "never refreshed"} · every ${esc(p.type === "fastchannels" && p.refresh_hours !== 0 ? 1 : p.refresh_hours ?? 24)} h</div></div>
    </div>
    ${signalHtml(p.signal)}
  </article>`;
}
// What the antenna tuner reports per channel: strength and quality as last read idle, and 7 days of quality readings.
function signalHtml(signal) {
  const number = (sid) => sid.split("/").pop();
  const rows = Object.entries(signal || {}).sort((a, b) => number(a[0]).localeCompare(number(b[0]), undefined, { numeric: true }));
  if (!rows.length) return "";
  const tuners = new Set(rows.map(([sid]) => sid.split("/")[0]));   // two tuners can carry one number
  const line = ([sid, f]) => {
    const now = [f.strength != null ? `Strength ${f.strength}%` : "", f.quality != null ? `Quality ${f.quality}%` : ""].filter(Boolean).join(" · ");
    const week = [f.low != null ? `lowest ${f.low}%` : "", f.avg != null ? `average ${f.avg}%` : ""].filter(Boolean).join(", ");
    const past = [week ? `7-day quality: ${week}` : "", f.errors_pct > 0 ? `errors ${f.errors_pct}% of the time` : ""].filter(Boolean).join(" · ");
    return `<li><span class="num sig-ch">${esc(number(sid))}${sid.includes("/") && tuners.size > 1 ? ` <span class="faint">${esc(sid.split("/")[0])}</span>` : ""}</span><span class="sig-name ellip">${esc(f.name || "")}</span><span class="num sig-now">${esc(now)}</span><span class="faint num sig-past">${esc(past)}</span></li>`;
  };
  return `<details class="events provider-signal"><summary><span>Antenna signal</span><span class="faint small">${fmtInt(rows.length)} channel${rows.length === 1 ? "" : "s"}</span></summary>
    <ol>${rows.map(line).join("")}</ol></details>`;
}
// The host line: scheme and host only. Path-form logins (/user/pass/…) and token-like query params never
// reach the DOM (Dec 2026 review: the old query-only mask left M3U/Xtream path credentials in the card).
const redact = (u) => {
  const s = String(u || "");
  const m = s.match(/^([a-z][a-z0-9+.-]*:\/\/[^/?#]+)/i);
  return m ? m[1].replace(/\/\/.*@/, "//") : s.split("/")[0];
};

async function onClick(e) {
  const a = e.target.closest("[data-act]");
  if (!a) return;
  const card = a.closest("[data-id]");
  const p = card ? providers.find((x) => x.id === card.dataset.id) : null;
  switch (a.dataset.act) {
    case "retry-load": await load(); break;
    case "add": editModal(null); break;
    case "edit": editModal(p); break;
    case "up": move(p, -1); break;
    case "down": move(p, 1); break;
    case "groups": groupsModal(p); break;
    case "vod": vodModal(p); break;
    case "test":
      busy(a, async () => {
        try { showTest(await api.testProvider(p.id)); } catch (err) { toastError(`Test failed: ${p.name}`, err); }
      });
      break;
    case "refresh":
      busy(a, async () => {
        try {
          const r = await api.refreshProvider(p.id);
          if (r?.state === "superseded") toast("Settings changed", "Discarded the previous catalog request.", "info");
          else if (r?.state === "running") toast("Refresh in progress", p.name, "info");
          else if (r && (r.ok === false || r.state === "error")) toast(`Refresh failed: ${p.name}`, r.error || "The old catalog is kept.", "bad");
          else toast(`Refreshed ${p.name}`, r ? `${fmtInt(r.streams)} streams, ${fmtInt(r.added || 0)} new, ${fmtInt(r.vanished_count || 0)} vanished` : "", "ok");
          invalidate("providers");
          await load();
        } catch (err) { toastError(`Refresh failed: ${p.name}`, err); }
      });
      break;
    case "delete": {
      const ok = await confirmDialog({ title: `Delete ${p.name}?`, message: "Its catalog cache is removed. Channels keep their other streams. Its movies and shows leave every place they were sent to (Channels DVR, " + plexPlace() + "Jellyfin, Emby), along with their watch history.", confirm: "Delete", danger: true });
      if (!ok) return;
      let r;
      try {
        r = await api.deleteProvider(p.id);
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          const force = await confirmDialog({ title: "Provider is in use", message: `${err.message}. Remove its streams from those channels and delete anyway? Channels themselves are kept.`, confirm: "Delete anyway", danger: true });
          if (!force) return;
          try { r = await api.deleteProvider(p.id, true); } catch (e2) { toastError("Delete failed", e2); return; }
        } else { toastError("Delete failed", err); return; }
      }
      const stuck = r?.only_disabled_streams || [];
      if (stuck.length) toast("Provider deleted", `These channels now have only disabled streams and will not play until you enable one: ${stuck.join(", ")}`, "warn", 12000);
      else toast("Provider deleted", p.name, "ok");
      invalidate("providers");
      await load();
      break;
    }
  }
}

// The on/off switch: a provider switched off is never played, refreshed or used for guide data or backups, and
// channels whose every stream is on it leave the lineups until it is switched on again.
async function onPower(e) {
  const t = e.target.closest("[data-power]");
  if (!t) return;
  const p = providers.find((x) => x.id === t.closest("[data-id]")?.dataset.id);
  if (!p) return;
  t.disabled = true;
  try {
    await api.updateProvider(p.id, { enabled: t.checked });
    toast(t.checked ? "Provider on" : "Provider off", t.checked ? p.name : `${p.name}: its streams stop at the next tune and channels with no other provider leave the lineups.`, t.checked ? "ok" : "warn", 8000);
    invalidate("providers");
  } catch (err) { toastError("Could not switch the provider", err); }
  await load();
}

function showTest(r) {
  if (!r || r.ok === false) { toast("Connection failed", r?.error || r?.message || "No details", "bad"); return; }
  const bits = [];
  if (r.status) bits.push(`status ${r.status}`);
  if (r.max_connections != null) bits.push(`${r.active_connections ?? r.active_cons ?? 0}/${r.max_connections} connections`);
  if (Number(r.expires) > 0) bits.push(`expires ${new Date(Number(r.expires) * 1000).toLocaleDateString()}`);
  if (r.streams != null) bits.push(`${fmtInt(r.streams)} streams`);
  if (r.bridged != null) bits.push(`${fmtInt(r.bridged)} via DRM`);
  toast("Connection OK", bits.join(" · ") || r.message || "connected", "ok", 6000);
}

// ---------- Add / edit ----------
// Types set up by their address alone: no login, lines, format or XMLTV fields.
const ADDRESS_ONLY = ["fastchannels", "hdhomerun", "dvrhdhr"];
const serverHint = (type) => (type === "fastchannels" ? "http://host:5523" : type === "hdhomerun" ? "http://192.168.1.50" : type === "dvrhdhr" ? "http://channels-dvr:8089" : "http://host:80");
function blankLine(i, type) { return { name: `Line ${i}`, username: "", password: "", max_streams: type === "m3u" ? 0 : 1, search: "", replace: "" }; }

function bridgeRefreshNeeded(previous, next) {
  if (!previous || !next?.bridges) return false;
  const old = previous.bridges || [];
  return previous.server !== next.server || old.length !== next.bridges.length ||
    old.some((row, i) => row.url !== next.bridges[i].url || row.format !== next.bridges[i].format);
}

function bridgeRow(bridge = {}, index = 0) {
  return `<div class="row row-wrap" data-bridge>
    <label class="field" style="flex:1 1 16rem">Playlist URL
      <input class="input mono" data-url autocomplete="off" spellcheck="false" value="${esc(bridge.url || "")}" placeholder="http://host:8765/channels.m3u8"></label>
    <label class="field">Stream format
      <select class="input" data-format>
        <option value="auto">Auto</option>
        <option value="ts" ${bridge.format === "ts" ? "selected" : ""}>MPEG-TS</option>
        <option value="hls" ${bridge.format === "hls" ? "selected" : ""}>HLS</option>
      </select></label>
    <label class="field" style="width:6rem">Tunes
      <input class="input mono" data-tunes type="number" min="1" max="100" value="${esc(bridge.max_streams || 1)}"></label>
    <button type="button" class="btn btn-ghost btn-icon btn-danger" data-remove-bridge aria-label="Remove bridge ${index + 1}">${icon("trash")}</button>
  </div>`;
}

function editModal(p) {
  const d = p ? JSON.parse(JSON.stringify(p)) : { name: "", type: "xtream", server: "", m3u_url: "", xmltv_url: "", user_agent: "", format: "hls", refresh_hours: 24, max_streams: 0, auto_add: false, lines: [blankLine(1, "xtream")] };
  if (!d.lines?.length) d.lines = [blankLine(1, d.type)];
  const bridges = d.bridges || [];
  const m = openModal({
    title: p ? `Edit ${p.name}` : "Add provider",
    wide: true,
    body: `<form id="pForm" class="stack" novalidate>
      <div class="row row-wrap" data-need="admin"><div class="seg" role="group" aria-label="Type">
        <button type="button" class="seg-accent" data-type="xtream" aria-pressed="${d.type === "xtream"}">Xtream Codes</button>
        <button type="button" class="seg-accent" data-type="m3u" aria-pressed="${d.type === "m3u"}">M3U playlist</button>
        <button type="button" class="seg-accent" data-type="fastchannels" aria-pressed="${d.type === "fastchannels"}">FastChannels</button>
        <button type="button" class="seg-accent" data-type="hdhomerun" aria-pressed="${d.type === "hdhomerun"}">HDHomeRun</button></div></div>
      <div class="form-grid">
        <div class="field"><label for="fName">Name</label><input class="input" id="fName" value="${esc(d.name)}" placeholder="My provider" required autofocus></div>
        <div class="field" data-xf data-need="admin"><label for="fServer">Server URL</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="fServer" value="${esc(d.server)}" placeholder="${serverHint(d.type)}"><span class="hint" data-fc>The address of your FastChannels. coax turns channels on there as you use them, and no sign-in is needed.</span><span class="hint" data-hd>The address of your HDHomeRun tuner on your network. coax reads its channels. Channels DVR plays its own tuner itself; every other player gets the channel from coax, converted to H.264, with failover.</span></div>
        <div class="stack" style="grid-column:1/-1" data-fc data-need="admin">
          <div class="row row-wrap"><strong>DRM bridges</strong>
            <button type="button" class="btn btn-sm" data-add-bridge>Add bridge</button></div>
          <span class="hint">Enter each full M3U playlist URL and its simultaneous tune limit. The first matching playlist wins. Use Auto for mixed playlists. Choose MPEG-TS for TS-only streams without an extension or with an Xtream /live/ path.</span>
          <div class="stack" id="fBridges">${bridges.map(bridgeRow).join("")}</div>
        </div>
        <div class="field" data-m data-need="admin"><label for="fM3u">M3U URL</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="fM3u" value="${esc(d.m3u_url)}" placeholder="http://host/playlist.m3u"></div>
        <div class="field" data-nofc data-need="admin"><label for="fXmltv">XMLTV URL <span class="faint">(optional)</span></label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="fXmltv" value="${esc(d.xmltv_url)}" placeholder="Xtream: built from the first line"></div>
        <div class="field" data-nofc><label for="fFormat">Stream format</label><select class="input" id="fFormat"><option value="hls" ${d.format !== "ts" ? "selected" : ""}>HLS (recommended)</option><option value="ts" ${d.format === "ts" ? "selected" : ""}>MPEG-TS</option></select><span class="hint">Use HLS if your provider supports it: segments can be retried and caught up, so stalls and drops recover far better than with a single MPEG-TS connection.</span></div>
        <div class="field" data-nofc><label for="fMax">Total stream limit</label><input class="input mono" type="number" min="0" id="fMax" value="${esc(d.max_streams ?? 0)}"><span class="hint">Most streams this provider allows at once across all its lines. 0 means only the per-line limits apply.</span></div>
        <div class="field"><label for="fRefresh">Refresh every (hours)</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="fRefresh" type="number" min="0" max="720" value="${esc(d.refresh_hours ?? 24)}"><span class="hint">0 means refresh only when you press Refresh.</span></div>
        <div class="field full">${switchHtml("", d.auto_add, "Automatically add new streams in selected groups as disabled channels", 'id="fAuto"')}</div>
        <div class="field full" data-tcfield><span data-tcinput>${switchHtml("", d.transcode_input === true, "Transcode on input", 'id="fTcInput"')}</span><span class="hint">Play this provider's streams through transcoding (1080p60) even when Settings &gt; Transcode is off, so they keep failover and a fixed output format. No effect while the global setting is on.</span></div>
      </div>
      <hr class="divider" style="margin:4px 0" data-lines>
      <div class="row" data-lines><div><div style="font-weight:620">Lines</div>${p?.logins_hidden ? `<div class="faint small">Only an admin sees and changes the logins and addresses.</div>` : ""}<div class="faint small" data-x>Separate logins on the same service. Each adds its own connection slots.</div><div class="faint small" data-m>Optional URL rewrite per line (regex search and replace). 0 max streams means unlimited.</div></div><span class="spacer"></span><button type="button" class="btn btn-sm" data-addline data-need="admin">${icon("plus")}Add line</button></div>
      <div class="lines-list" id="fLines" data-lines></div>
    </form>`,
    foot: `<button class="btn" data-test style="margin-right:auto">${icon("plug")}Test connection</button><button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>${p ? "Save" : "Add provider"}</button>`,
  });
  const el = m.el;
  const syncType = () => {
    $$("[data-x]", el).forEach((x) => (x.style.display = d.type === "xtream" ? "" : "none"));
    $$("[data-xf]", el).forEach((x) => (x.style.display = d.type === "m3u" ? "none" : ""));
    $$("[data-fc]", el).forEach((x) => (x.style.display = d.type === "fastchannels" ? "" : "none"));
    $$("[data-hd]", el).forEach((x) => (x.style.display = d.type === "hdhomerun" ? "" : "none"));
    // an antenna (MPEG-2) is always transcoded
    $("[data-tcfield]", el).style.display = d.type === "hdhomerun" || d.type === "dvrhdhr" ? "none" : "";
    $$("[data-nofc], [data-lines]", el).forEach((x) => (x.style.display = ADDRESS_ONLY.includes(d.type) ? "none" : ""));
    $("#fServer", el).placeholder = serverHint(d.type);
    $$("[data-m]", el).forEach((x) => (x.style.display = d.type === "m3u" ? "" : "none"));
    $$("[data-type]", el).forEach((b) => b.setAttribute("aria-pressed", b.dataset.type === d.type));
    drawLines();
  };
  const readLines = () => $$(".line-row", el).forEach((row, i) => {
    const l = d.lines[i];
    $$("[data-f]", row).forEach((inp) => (l[inp.dataset.f] = inp.type === "number" ? Number(inp.value) || 0 : inp.value));
  });
  const drawLines = () => {
    $("#fLines", el).innerHTML = d.lines.map((l, i) => d.type === "xtream" ? `<div class="line-row">
        <div class="field"><label for="fLine-${i}-name">Name</label><input id="fLine-${i}-name" class="input input-sm" data-f="name" value="${esc(l.name)}"></div>
        <div class="field" data-need="admin"><label for="fLine-${i}-server">Server <span class="faint">(optional)</span></label><input id="fLine-${i}-server" class="input input-sm mono" data-f="server" value="${esc(l.server || "")}" placeholder="Same as provider" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" title="Only if this line uses a different address than the provider"></div>
        <div class="field" data-need="admin"><label for="fLine-${i}-username">Username</label><input id="fLine-${i}-username" class="input input-sm mono" data-f="username" value="${esc(l.username)}" autocomplete="off"></div>
        <div class="field" data-need="admin"><label for="fLine-${i}-password">Password</label><input id="fLine-${i}-password" class="input input-sm mono" type="password" data-f="password" value="${esc(l.password)}" autocomplete="new-password"></div>
        <div class="field"><label for="fLine-${i}-max_streams">Max streams</label><input id="fLine-${i}-max_streams" class="input input-sm mono" type="number" min="0" data-f="max_streams" value="${esc(l.max_streams)}"></div>
        <button type="button" class="btn btn-ghost btn-sm btn-icon btn-danger" data-rmline="${i}" data-need="admin" aria-label="Remove line" ${d.lines.length < 2 ? "disabled" : ""}>${icon("trash")}</button></div>`
      : `<div class="line-row m3u">
        <div class="field"><label for="fLine-${i}-name">Name</label><input id="fLine-${i}-name" class="input input-sm" data-f="name" value="${esc(l.name)}"></div>
        <div class="field" data-need="admin"><label for="fLine-${i}-search">URL search (regex)</label><input id="fLine-${i}-search" class="input input-sm mono" data-f="search" value="${esc(l.search || "")}" placeholder="optional"></div>
        <div class="field" data-need="admin"><label for="fLine-${i}-replace">Replace with</label><input id="fLine-${i}-replace" class="input input-sm mono" data-f="replace" value="${esc(l.replace || "")}" placeholder="optional"></div>
        <div class="field"><label for="fLine-${i}-max_streams">Max streams</label><input id="fLine-${i}-max_streams" class="input input-sm mono" type="number" min="0" data-f="max_streams" value="${esc(l.max_streams)}"></div>
        <button type="button" class="btn btn-ghost btn-sm btn-icon btn-danger" data-rmline="${i}" data-need="admin" aria-label="Remove line" ${d.lines.length < 2 ? "disabled" : ""}>${icon("trash")}</button></div>`).join("");
  };
  syncType();
  el.addEventListener("click", (e) => {
    if (e.target.closest("[data-add-bridge]")) {
      const rows = $("#fBridges", el);
      rows.insertAdjacentHTML("beforeend", bridgeRow({}, rows.childElementCount));
      rows.lastElementChild.querySelector("input").focus();
      return;
    }
    if (e.target.closest("[data-remove-bridge]")) {
      const row = e.target.closest("[data-bridge]");
      const neighbor = row.nextElementSibling || row.previousElementSibling;
      row.remove();
      (neighbor?.querySelector("[data-url]") || $("[data-add-bridge]", el)).focus();
      $$("[data-remove-bridge]", el).forEach((button, i) => button.setAttribute("aria-label", `Remove bridge ${i + 1}`));
      return;
    }
    const t = e.target.closest("[data-type]");
    if (t) { readLines(); d.type = t.dataset.type; syncType(); return; }
    if (e.target.closest("[data-addline]")) { readLines(); d.lines.push(blankLine(d.lines.length + 1, d.type)); drawLines(); $$(".line-row", el).pop().querySelector("input").focus(); return; }
    const rm = e.target.closest("[data-rmline]");
    if (rm) { readLines(); d.lines.splice(Number(rm.dataset.rmline), 1); drawLines(); }
  });
  const collect = () => {
    readLines();
    if (p?.logins_hidden) return {   // only what this role may change: the server keeps the logins and addresses
      id: p.id, name: $("#fName", el).value.trim(),
      format: $("#fFormat", el).value, max_streams: Number($("#fMax", el).value) || 0, refresh_hours: $("#fRefresh", el).value === "" ? 24 : Number($("#fRefresh", el).value),
      auto_add: $("#fAuto", el).checked, transcode_input: $("#fTcInput", el).checked,
      lines: d.lines.map((l) => ({ id: l.id, name: l.name, max_streams: Number(l.max_streams) || 0 })),
    };
    return {
      ...(p ? { id: p.id } : {}),
      name: $("#fName", el).value.trim(), type: d.type,
      server: $("#fServer", el).value.trim(), m3u_url: $("#fM3u", el).value.trim(), xmltv_url: $("#fXmltv", el).value.trim(),
      format: $("#fFormat", el).value, max_streams: Number($("#fMax", el).value) || 0, refresh_hours: $("#fRefresh", el).value === "" ? 24 : Number($("#fRefresh", el).value),
      auto_add: $("#fAuto", el).checked, transcode_input: $("#fTcInput", el).checked,
      ...(d.type === "fastchannels" ? { bridges: $$("[data-bridge]", el).map((row) => ({
        url: $("[data-url]", row).value.trim(), max_streams: Number($("[data-tunes]", row).value), format: $("[data-format]", row).value,
      })) } : {}),
      // FastChannels and HDHomeRun have one implicit line: coax makes it, so a new one sends none.
      lines: ADDRESS_ONLY.includes(d.type) && p?.type !== d.type ? [] : d.lines.map((l) => ({ ...(l.id ? { id: l.id } : {}), name: l.name, username: l.username || "", password: l.password || "", server: (l.server || "").trim(), max_streams: Number(l.max_streams) || 0, search: l.search || "", replace: l.replace || "" })),
    };
  };
  const validate = (b) => {
    if (!b.name) return "Give the provider a name.";
    if (p?.logins_hidden) return null;
    if (b.type !== "m3u" && !/^https?:\/\//.test(b.server)) return "Server URL must start with http:// or https://";
    if (b.type === "m3u" && !/^https?:\/\//.test(b.m3u_url)) return "M3U URL must start with http:// or https://";
    for (const row of b.bridges || []) {
      if (!/^https?:\/\//.test(row.url)) return "Enter a full HTTP or HTTPS playlist URL for each bridge.";
      if (!Number.isInteger(row.max_streams) || row.max_streams < 1 || row.max_streams > 100) return "Bridge tunes must be a whole number from 1 to 100.";
    }
    if (b.type === "xtream" && b.lines.some((l) => !l.username || !l.password)) return "Every line needs a username and password.";
    return null;
  };
  $("[data-test]", el).onclick = (e) => busy(e.currentTarget, async () => {
    const b = collect(); const bad = validate(b);
    if (bad) { toast("Check the form", bad, "warn"); return; }
    try { showTest(await api.testDraft(b)); } catch (err) { toastError("Test failed", err); }
  });
  $("[data-save]", el).onclick = (e) => busy(e.currentTarget, async () => {
    const gen = pageGen;
    const b = collect(); const bad = validate(b);
    if (bad) { toast("Check the form", bad, "warn"); return; }
    try {
      const saved = p ? await api.updateProvider(p.id, b) : await api.createProvider(b);
      m.close();
      invalidate("providers");
      toast(p ? "Provider saved" : "Provider added", b.name, "ok");
      await load();
      if (bridgeRefreshNeeded(p, saved)) {
        try {
          const result = await api.refreshProvider(p.id);
          if (gen !== pageGen) return;
          if (result?.ok === false) toast("Bridge refresh failed", result.error, "bad");
          else if (result?.state === "running") toast("Refresh in progress", p.name, "info");
          else if (result?.state === "superseded") toast("Settings changed", "Discarded the previous catalog request.", "info");
        } catch (err) { if (gen === pageGen) toastError("Bridge refresh failed", err); }
        if (gen === pageGen) await load();
      }
      if (!p && saved?.id) {
        // The first catalog fetch runs whatever page is showing; only its toasts and the Groups modal belong to this visit.
        if (gen === pageGen) toast("Fetching catalog", "Then pick the groups to bring in.", "info");
        try { await api.refreshProvider(saved.id); } catch (err) { if (gen === pageGen) toastError("First refresh failed", err); }
        if (gen !== pageGen) return;   // left meanwhile: no Groups modal over another page
        await load();
        if (gen !== pageGen) return;
        groupsModal(providers.find((x) => x.id === saved.id) || saved);
      }
    } catch (err) { if (gen === pageGen) toastError("Could not save provider", err); }
  });
}

// ---------- Group picker ----------
// Zones a slot group can run on, in the order shown; the first is the default.
const SLOT_ZONES = [["America/New_York", "Eastern"], ["America/Chicago", "Central"], ["America/Denver", "Mountain"], ["America/Los_Angeles", "Pacific"], ["Europe/London", "UK"], ["Europe/Berlin", "Central Europe"], ["UTC", "UTC"]];
const SLOT_HINT = "Event names update when the provider refreshes; every 4 hours or less keeps slots current.";

// The league list for team groups, loaded once per dialog open: {list, error}. `ls` is that state.
// Returns [the select, its hints]: the hints go on their own line under the row (eventHtml).
function leagueSelectHtml(g, tag, ls) {
  const list = ls.list || [];
  const known = list.some((l) => l.id === tag.league);
  const opts = (tag.league ? "" : `<option value="" selected>Choose a league</option>`)
    + (tag.league && !known ? `<option value="${esc(tag.league)}" selected>${esc(tag.league)}</option>` : "")
    + list.map((l) => `<option value="${esc(l.id)}"${l.id === tag.league ? " selected" : ""}>${esc(l.name)}</option>`).join("");
  const note = ls.error ? `Could not load leagues: ${esc(ls.error)}` : (!ls.list ? "Loading leagues..." : "");
  return [`<select class="input input-sm" data-league="${esc(g.name)}" aria-label="League for ${esc(g.name)}"${ls.list || tag.league ? "" : " disabled"}>${opts}</select>`,
    (note ? `<div class="ghint small" style="color:${ls.error ? "var(--bad)" : "var(--muted)"}">${note}</div>` : "")
    + (!tag.league ? `<div class="ghint small" style="color:var(--bad)">Choose a league to save this group.</div>` : "")];
}

function eventHtml(g, tag, p, ls) {
  const kind = tag ? tag.kind : "off";
  const stale = p.refresh_hours != null && (p.refresh_hours === 0 || p.refresh_hours > 4);
  const kinds = [["off", "Off"], ["slots", "Slots"], ["teams", "Teams"]];
  const [league, leagueHints] = kind === "teams" ? leagueSelectHtml(g, tag, ls) : ["", ""];
  // Hints sit after the controls as a full-width line of the row: inside .gevent their width pushed the controls
  // under the group name.
  return `<div class="gevent"><select class="input input-sm" data-ev="${esc(g.name)}" aria-label="Event type for ${esc(g.name)}">${kinds.map(([k, l]) => `<option value="${k}"${k === kind ? " selected" : ""}>${l}</option>`).join("")}</select>`
    + (kind === "slots" ? `<select class="input input-sm" data-zone="${esc(g.name)}" aria-label="Time zone for ${esc(g.name)}">${tag.zone ? "" : `<option value="" selected>Choose a time zone</option>`}${SLOT_ZONES.map(([z, l]) => `<option value="${z}"${z === tag.zone ? " selected" : ""}>${l}</option>`).join("")}</select>` : "")
    + league + `</div>` + leagueHints
    + (kind === "slots" && !tag.zone ? `<div class="ghint small" style="color:var(--bad)">Choose the time zone this group's event times are written in.</div>` : "")
    // What the names look like, offered only: nothing is tagged until the user presses Use and saves.
    + (kind === "off" && g.suggested ? `<div class="ghint small muted">${icon("wand", 'style="width:13px;height:13px;vertical-align:-2px"')} Looks like ${g.suggested.kind === "teams" ? "team channels" : "event slots"}: ${esc(g.suggested.why)}${g.suggested.zone ? `, times in ${esc((SLOT_ZONES.find(([z]) => z === g.suggested.zone) || [0, g.suggested.zone])[1])}` : ""}. <button type="button" class="btn btn-ghost btn-sm" data-suggest="${esc(g.name)}" aria-label="Use the suggestion for ${esc(g.name)}">Use</button></div>` : "")
    + (kind === "slots" && stale ? `<div class="ghint muted small">${SLOT_HINT}</div>` : "");
}

async function groupsModal(p) {
  const m = openModal({
    title: `Groups · ${p.name}`,
    wide: true,
    body: `<p class="muted small" style="margin-bottom:12px">Only streams in the groups you select show up in the channel catalog.${p.type === "fastchannels" ? " When several groups have a channel, Auto-match puts the channel's own group first (the smallest group that has it), then the selected groups in the order here. Use the arrows to change it." : ""}</p>
      <div class="row row-wrap" style="margin-bottom:12px">
        <label class="search" style="flex:1;min-width:220px"><span class="sr-only">Search groups</span>${icon("search")}<input class="input" id="gQ" placeholder="Search groups" autofocus></label>
        <button class="btn btn-sm" data-all>Select all</button><button class="btn btn-sm" data-none>Select none</button>
        <span class="badge badge-accent num" id="gCount"></span></div>
      <div class="group-list" id="gList">${Array.from({ length: 8 }, () => `<div class="group-item"><span class="skel" style="width:18px;height:18px"></span><span class="skel" style="flex:1"></span></div>`).join("")}</div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>Save groups</button>`,
  });
  const el = m.el;
  let groups = [], sel = new Set();
  const ls = { list: null, error: "", started: false };   // league list for team groups, loaded when first needed
  const tags = new Map();   // group name -> event tag, as edited here
  const tvOnly = new Set();   // group names whose channels are listed only when the TV lineup carries them
  let loaded = new Map();   // the tags as the server gave them: a save sends only what changed (lesson 46)
  try {
    const data = await api.getGroups(p.id);
    ({ groups, selected: sel } = normalizeGroups(data, p));
    for (const g of (data && data.groups) || []) {
      if (g && g.event) tags.set(g.name, g.event);
      if (g && g.tv_only) tvOnly.add(g.name);
    }
    const hints = new Map(((data && data.groups) || []).filter((g) => g && g.suggested).map((g) => [g.name, g.suggested]));
    for (const g of groups) g.suggested = hints.get(g.name) || null;
    const signIns = new Map(((data && data.groups) || []).filter((g) => g && g.sign_in).map((g) => [g.name, g.sign_in]));
    for (const g of groups) g.sign_in = signIns.get(g.name) || "";
    loaded = new Map(tags);
  } catch (err) {
    // No Save without data (Dec 2026 review): the button was visible and enabled but unwired.
    $("#gList", el).innerHTML = `<div class="empty" style="padding:28px">${icon("alert", 'style="width:28px;height:28px;color:var(--bad)"')}<p>${esc(err.message)}</p><p class="small faint">Refresh the provider to download its categories.</p></div>`;
    const save = $("[data-save]", el);
    if (save) { save.disabled = true; save.textContent = "Save groups (unavailable)"; }
    return;
  }
  const loadedTvOnly = new Set(tvOnly);
  const filtered = () => { const q = $("#gQ", el).value.trim().toLowerCase(); return q ? groups.filter((g) => g.name.toLowerCase().includes(q)) : groups; };
  const rowHtml = (g) => {
    const name = esc(g.name), selected = sel.has(g.name), flagged = tvOnly.has(g.name);
    // A saved flag can be cleared even when the group has left the catalog.
    const showFlag = g.name.trim() !== "" && (selected || flagged || loadedTvOnly.has(g.name));
    return `<div class="group-item group-row"><label class="gpick">${checkHtml(selected, `data-g="${name}"`)}<span class="gname">${name}</span>${g.sign_in ? signInBadge(g.sign_in) : ""}`
      + (g.count != null ? `<span class="gcount">${fmtInt(g.count)}</span>` : "") + `</label>`
      + (selected && p.type === "fastchannels" ? `<span class="row" style="flex:none"><button type="button" class="btn btn-sm btn-ghost btn-icon" data-move="-1" data-name="${name}" aria-label="Move ${name} up in Auto-match priority" title="Higher Auto-match priority">${icon("arrowUp")}</button><button type="button" class="btn btn-sm btn-ghost btn-icon" data-move="1" data-name="${name}" aria-label="Move ${name} down in Auto-match priority" title="Lower Auto-match priority">${icon("arrowDown")}</button></span>` : "")
      + (selected ? eventHtml(g, tags.get(g.name), p, ls) : "")
      + (showFlag ? `<div class="ghint small"><label>${checkHtml(flagged, `data-tv="${name}"`)} Only list if the TV lineup carries it</label></div>` : "")
      + `</div>`;
  };
  const draw = () => {
    const list = filtered();
    const keep = $("#gList", el).scrollTop;
    $("#gCount", el).textContent = `${sel.size} of ${groups.length} selected`;
    $("#gList", el).innerHTML = list.length ? list.map(rowHtml).join("")
      : `<div class="empty" style="padding:28px"><p>${groups.length ? "No groups match." : "No groups yet. Refresh the provider first."}</p></div>`;
    $("#gList", el).scrollTop = keep;
  };
  const needLeagues = async () => {
    if (ls.started) return;
    ls.started = true;
    try { ls.list = (await api.eventLeagues()) || []; ls.error = ""; }
    catch (err) { ls.error = (err && err.message) || "request failed"; }
    draw();
  };
  draw();
  if ([...tags.values()].some((t) => t.kind === "teams")) needLeagues();
  $("#gQ", el).addEventListener("input", debounce(draw, 80));
  $("#gList", el).addEventListener("change", (e) => {
    const d = e.target.dataset;
    if (d.tv != null) {
      e.target.checked ? tvOnly.add(d.tv) : tvOnly.delete(d.tv);
      return;
    }
    if (d.ev != null) {
      const k = e.target.value, was = tags.get(d.ev);
      if (k === "slots") tags.set(d.ev, { kind: "slots", zone: "" });
      else if (k === "teams") { tags.set(d.ev, { kind: "teams", league: was && was.kind === "teams" ? was.league : "" }); needLeagues(); }
      else tags.delete(d.ev);
      return draw();
    }
    if (d.league != null) { tags.set(d.league, { kind: "teams", league: e.target.value }); return draw(); }
    if (d.zone != null) {
      const first = !(tags.get(d.zone) || {}).zone;
      tags.set(d.zone, { kind: "slots", zone: e.target.value });
      // Only the first pick redraws (its hint goes); the select keeps the focus either way.
      if (first) { draw(); [...(el.querySelectorAll ? el.querySelectorAll("[data-zone]") : [])].find((s) => s.dataset.zone === d.zone)?.focus(); }
      return;
    }
    const g = d.g;
    if (g == null) return;
    e.target.checked ? sel.add(g) : sel.delete(g);
    draw();
  });
  $("#gList", el).addEventListener("click", (e) => {
    const mv = e.target.closest("[data-move]");
    if (mv && mv.dataset.move) {   // trade places with the selected group before or after it: the saved order is the list's
      const step = Number(mv.dataset.move), from = groups.findIndex((g) => g.name === mv.dataset.name);
      let to = from + step;
      while (groups[to] && !sel.has(groups[to].name)) to += step;
      if (from < 0 || !groups[to]) return;
      [groups[from], groups[to]] = [groups[to], groups[from]];
      draw();
      [...(el.querySelectorAll ? el.querySelectorAll("[data-move]") : [])].find((x) => x.dataset.name === mv.dataset.name && x.dataset.move === mv.dataset.move)?.focus();
      return;
    }
    const b = e.target.closest("[data-suggest]");
    const s = b && (groups.find((g) => g.name === b.dataset.suggest) || {}).suggested;
    if (!s) return;
    // The zone is only what the names state; an empty one is picked by hand before Save.
    tags.set(b.dataset.suggest, s.kind === "teams" ? { kind: "teams", league: s.league } : { kind: "slots", zone: s.zone || "" });
    if (s.kind === "teams") needLeagues();
    draw();
  });
  $("[data-all]", el).onclick = () => { filtered().forEach((g) => sel.add(g.name)); draw(); };
  $("[data-none]", el).onclick = () => { filtered().forEach((g) => sel.delete(g.name)); draw(); };
  $("[data-save]", el).onclick = (e) => busy(e.currentTarget, async () => {
    try {
      const ordered = groups.map((g) => g.name).filter((n) => sel.has(n));
      // Only the tags changed here (null removes one), so a tag saved meanwhile elsewhere is kept. A tag on a group
      // that is not selected is kept but has no effect.
      // A suggestion used on a group then deselected, its zone never picked: the unfinished tag is dropped.
      for (const [n, t] of [...tags]) if (!sel.has(n) && t.kind === "slots" && !t.zone) loaded.has(n) ? tags.set(n, loaded.get(n)) : tags.delete(n);
      const eventGroups = {};
      for (const [n, t] of tags) if (JSON.stringify(loaded.get(n)) !== JSON.stringify(t)) eventGroups[n] = t;
      for (const n of loaded.keys()) if (!tags.has(n)) eventGroups[n] = null;
      const noLeague = ordered.filter((n) => tags.has(n) && tags.get(n).kind === "teams" && !tags.get(n).league);
      const noZone = [...tags.keys()].filter((n) => tags.get(n).kind === "slots" && !tags.get(n).zone);   // never the server's default
      if (noZone.length) { toastError("Could not save groups", new Error(`Choose a time zone for ${noZone.length === 1 ? `"${noZone[0]}"` : `${noZone.length} event groups`}.`)); return; }
      if (noLeague.length) { toastError("Could not save groups", new Error(`Choose a league for ${noLeague.length === 1 ? `"${noLeague[0]}"` : `${noLeague.length} team groups`}.`)); return; }
      const tvOnlyChanges = Object.create(null);
      for (const name of tvOnly) if (!loadedTvOnly.has(name)) tvOnlyChanges[name] = true;
      for (const name of loadedTvOnly) if (!tvOnly.has(name)) tvOnlyChanges[name] = false;
      // Always asked: the save switches every event channel in the config, other providers' included.
      const dry = await api.setGroups(p.id, ordered, eventGroups, { dryRun: true, tvOnlyChanges });
      const n = (dry && dry.switch_to_xmltv) || 0;
      if (n > 0 && !(await confirmDialog({ title: "Switch to XMLTV?", message: `${fmtInt(n)} channel${n === 1 ? "" : "s"} will switch to XMLTV and lose their Gracenote station.`, confirm: "Switch and save", danger: true }))) return;
      await api.setGroups(p.id, ordered, eventGroups, { tvOnlyChanges });
      invalidate("providers");
      toast("Groups saved", `${ordered.length} group${ordered.length === 1 ? "" : "s"} selected`, "ok");
      m.close();
      await load();
    } catch (err) { toastError("Could not save groups", err); }
  });
}

// ---------- Video on demand ----------
// The provider's movie and series groups. Picked groups go to Channels DVR as Stream Files (Movies and TV Shows),
// each labeled with its group; played straight from the provider through coax.
async function vodModal(p) {
  const m = openModal({
    title: `On demand groups · ${p.name}`,
    wide: true,
    body: `<p class="muted small" style="margin-bottom:10px">${vodIntro()}</p>
      <div class="tabs" role="tablist" id="vTabs"><button role="tab" data-kind="movies" aria-selected="true">Movies <span class="badge num" data-n="movies" style="display:none"></span></button><button role="tab" data-kind="series" aria-selected="false">Series <span class="badge num" data-n="series" style="display:none"></span></button></div>
      <div class="row row-wrap" style="margin-bottom:12px">
        <label class="search" style="flex:1;min-width:220px"><span class="sr-only">Search groups</span>${icon("search")}<input class="input" id="vQ" placeholder="Search groups"></label>
        <button class="btn btn-sm" data-all>Select all</button><button class="btn btn-sm" data-none>Select none</button>
        <span class="badge badge-accent num" id="vCount" style="display:none"></span></div>
      <div class="group-list" id="vList">${Array.from({ length: 8 }, () => `<div class="group-item"><span class="skel" style="width:18px;height:18px"></span><span class="skel" style="flex:1"></span></div>`).join("")}</div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>Save</button>`,
  });
  const el = m.el;
  let data = null, kind = "movies";
  const sel = { movies: new Set(), series: new Set() };
  const rows = () => (data && data[kind]) || [];
  const filtered = () => { const q = $("#vQ", el).value.trim().toLowerCase(); return q ? rows().filter((g) => g.name.toLowerCase().includes(q)) : rows(); };
  const counts = () => {
    $("#vCount", el).textContent = `${sel[kind].size} of ${rows().length} selected`;
    $("#vCount", el).style.display = "";
    for (const k of ["movies", "series"]) {
      const b = $(`[data-n="${k}"]`, el);
      b.textContent = fmtInt(sel[k].size);
      b.style.display = sel[k].size ? "" : "none";
    }
  };
  const draw = () => {
    const list = filtered();
    counts();
    $("#vList", el).innerHTML = list.length ? list.map((g) => `<div class="group-item vod-row"><label class="vod-pick">${checkHtml(sel[kind].has(g.name), `data-g="${esc(g.name)}"`)}<span class="gname">${esc(g.name)}</span></label><span class="gcount">${fmtInt(g.count)}</span></div>`).join("")
      : `<div class="empty" style="padding:28px"><p>${rows().length ? "No groups match." : `This provider has no ${kind === "movies" ? "movie" : "series"} groups.`}</p></div>`;
  };
  const fill = (d) => {
    data = d;
    for (const k of ["movies", "series"]) {
      sel[k] = new Set((d[k] || []).filter((g) => g.selected).map((g) => g.name));
    }
    draw();
  };
  try {
    fill(await api.getVod(p.id));
  } catch (err) {
    // No Save without data (Dec 2026 review): the button was visible and enabled but unwired.
    $("#vList", el).innerHTML = `<div class="empty" style="padding:28px">${icon("alert", 'style="width:28px;height:28px;color:var(--bad)"')}<p>${esc(err.message)}</p></div>`;
    const save = $("[data-save]", el);
    if (save) { save.disabled = true; save.textContent = "Save (unavailable)"; }
    return;
  }
  $("#vTabs", el).onclick = (e) => {
    const b = e.target.closest("[data-kind]");
    if (!b) return;
    kind = b.dataset.kind;
    $$("#vTabs [role=tab]", el).forEach((t) => t.setAttribute("aria-selected", String(t === b)));
    draw();
  };
  $("#vQ", el).addEventListener("input", debounce(draw, 80));
  $("#vList", el).addEventListener("change", (e) => {
    const { g } = e.target.dataset;
    if (g == null) return;
    e.target.checked ? sel[kind].add(g) : sel[kind].delete(g);
    draw();
  });
  $("[data-all]", el).onclick = () => { filtered().forEach((g) => sel[kind].add(g.name)); draw(); };
  $("[data-none]", el).onclick = () => { filtered().forEach((g) => sel[kind].delete(g.name)); draw(); };
  $("[data-save]", el).onclick = (e) => busy(e.currentTarget, async () => {
    try {
      const picks = {};
      for (const k of ["movies", "series"]) {
        picks[k] = (data[k] || []).map((g) => g.name).filter((n) => sel[k].has(n));
      }
      // Groups made unavailable leave Channels DVR with everything chosen from them: say so first, with the
      // server's exact count (a title another available group still carries stays).
      const leaving = [];
      for (const k of ["movies", "series"]) {
        for (const g of data[k] || []) if (g.selected && !sel[k].has(g.name) && (g.add_all || g.picked)) leaving.push(g);
      }
      if (leaving.length) {
        let l;
        try { l = (await api.ondemandPreview({ provider: p.id, available: picks })).leaving; }
        catch { l = null; }   // no count (the server is busy): still ask, without numbers
        if (!l) {
          const ok = await confirmDialog({ title: "Remove these titles?", message: `Making ${leaving.length === 1 ? `"${leaving[0].name}"` : `these ${leaving.length} groups`} unavailable removes the titles chosen from ${leaving.length === 1 ? "it" : "them"} from every place they were sent to, along with their watch history.`, confirm: "Make unavailable", danger: true });
          if (!ok) return;
        } else if (l.titles) {
          const parts = [];
          if (l.movies) parts.push(`${fmtInt(l.movies)} movie${l.movies === 1 ? "" : "s"}`);
          if (l.shows) parts.push(`${fmtInt(l.shows)} show${l.shows === 1 ? "" : "s"}${l.episodes ? ` (${fmtInt(l.episodes)} episodes)` : ""}`);
          const ok = await confirmDialog({ title: `Remove ${fmtInt(l.titles)} title${l.titles === 1 ? "" : "s"} from Channels DVR?`, message: `Making ${leaving.length === 1 ? `"${leaving[0].name}"` : `these ${leaving.length} groups`} unavailable removes ${parts.join(" and ")} from Channels DVR, and their titles from ${plexPlace()}Jellyfin and Emby wherever they were sent, along with their watch history.`, confirm: "Make unavailable", danger: true });
          if (!ok) return;
        }
      }
      await api.setVod(p.id, picks);
      toast("Groups saved", `${picks.movies.length} movie and ${picks.series.length} series group${picks.series.length === 1 ? "" : "s"} available. Choose titles on the On demand page.`, "ok");
      m.close();
    } catch (err) { toastError("Could not save", err); }
  });
}
