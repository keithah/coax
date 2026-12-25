// Settings, in six sections picked from a side menu: General (addresses, region, sports schedules, backups), Guide (where the guide comes from, XMLTV sources), Transcode, Outputs (Channels DVR, Kodi, Plex and its guide data, Jellyfin, Emby, plus addresses for other players), VPN, Access (accounts, Cloudflare Tunnel).
import { api, routes } from "../api.js";
import { $, $$, can, esc, icon, toast, toastError, busy, confirmDialog, copyText, fmtAgo, openModal } from "../ui.js";
import { invalidate } from "../state.js";
import { SETTINGS, SIDEBAR, NAVIGATION_ITEMS_KEY, CHANNEL_COLLECTIONS_KEY } from "./clientSettingsCatalog.js";

const PRESETS = [
  ["off", "Off", "Pass through untouched. No extra CPU or GPU."],
  ["1080p60", "1080p60", "59.94 fps, 6 Mbps"],
  ["1080p30", "1080p30", "29.97 fps, 4.5 Mbps"],
  ["720p60", "720p60", "59.94 fps, 4.5 Mbps"],
  ["720p30", "720p30", "29.97 fps, 3 Mbps"],
  ["1080p50", "1080p50", "50 Hz countries"],
  ["1080p25", "1080p25", "50 Hz countries"],
  ["720p50", "720p50", "50 Hz countries"],
  ["720p25", "720p25", "50 Hz countries"],
];

// Settings tabs. Every card stays in the page (one form, one save bar); a tab only shows its own cards.
const TABS = [
  ["general", "General", "Addresses, region, sports schedules, backups"],
  ["guide", "Guide", "Where the guide comes from, XMLTV sources"],
  ["transcode", "Transcode", "Format, Dolby, audio language, limits"],
  ["outputs", "Outputs", () => (cfg?.plex_available === false ? "Channels DVR, Kodi, Jellyfin, Emby" : "Channels DVR, Kodi, Plex, Jellyfin, Emby")],
  ["vpn", "VPN", "VPN and WARP for provider traffic"],
  ["access", "Access", "Accounts, linked devices and the Cloudflare Tunnel for reaching coax from outside"],
];
if (!can("admin")) for (const t of ["vpn", "access"]) TABS.splice(TABS.findIndex(([id]) => id === t), 1);
let tab = (() => { try { let t = sessionStorage.getItem("coax.settings.tab"); if (t === "vod" || t === "dvr") t = "outputs"; return TABS.some(([id]) => id === t) ? t : "general"; } catch { return "general"; } })();

let langs = { top: 0, languages: [] };
let root, cfg, draft, dirty = false;
let guideStatus = null, guideFailed = false, guideTurn = 0;   // GET /api/guide/sources: the Guide tab's read-only cards
let plexGuide = null;                          // GET /api/guide/plex: what the Plex guide card says under its switch
let zapStatus = null;                          // GET /api/guide/zap2it: what each listings lineup has stored
let zapFound = null;                           // the lineups the last search found (or {error}); not part of the form
let zapPlace = { country: "USA", postal: "" };
let zapTurn = 0;
let savedPlex = "";   // the Plex fields as saved: Connect works only from saved settings
// Channels DVR admin reads (Outputs tab): each section loads and fails on its own, and none of this state
// is part of the Settings draft or save(). Read-only.
let dvrAdminStarted = false;
let dvrAdminFor = "";   // the saved DVR destination (url|enabled) the admin reads belong to
let dvrAdminBackups = null, dvrAdminBackupsError = "";
let dvrAdminFrames = null, dvrAdminFramesError = "";
let dvrAdminMissing = null, dvrAdminMissingError = "";
let dvrAdminClients = null, dvrAdminClientsError = "", dvrAdminClientQ = "", dvrAdminOpenCid = "";
let dvrAdminSettingsFor = "", dvrAdminSettings = null, dvrAdminGlobal = null, dvrAdminSettingsError = "", dvrAdminGlobalError = "", dvrAdminSettingsLoading = false;
let dvrAdminTrash = null, dvrAdminTrashError = "";
let dvrAdminTurns = { backups: 0, maintenance: 0, clients: 0, trash: 0, settings: 0 };

// The egress score's own weights, mirrored from app/egress.py WEIGHTS so the help text explains the ranking.
const WEIGHTS = { stream: 0.70, consistency: 0.135, first_byte: 0.075, headroom: 0.06, recovery: 0.03 };
const STREAM_MIN_RATIO = 1.5;   // app/egress.py: below this a path's video segments cannot keep a stream fed
let egReport = null;   // the last measurement, shown under the endpoint list
let hasHdhr = false;  // an HDHomeRun provider is on: transcoding off plays it direct, without failover
let egProviders = [];  // [{id, name}] the providers a path can be chosen for
let egOne = {};        // {endpoint id: {text}} last per-endpoint test line, keyed by id so reordering rows
                       // cannot show one endpoint's result under another
let egChecks = {};     // {endpoint id: check}: tunnel state and where the endpoint really leaves from (`exit`)
let egPanels = {};     // {provider id: {host, ip, city, region, country, org, anycast}}: where each panel is
let egDirect = null;   // where direct traffic leaves from: this host's own public IP (GET /api/network)

export async function mount(el) {
  root = el;
  // The last visit's guide status is old: show it as being read, and drop a read still on its way.
  guideStatus = null; guideFailed = false; guideTurn++; zapTurn++;
  dvrAdminStarted = false; dvrAdminFor = ""; dvrAdminBackups = null; dvrAdminBackupsError = "";
  dvrAdminFrames = null; dvrAdminFramesError = ""; dvrAdminMissing = null; dvrAdminMissingError = "";
  dvrAdminClients = null; dvrAdminClientsError = ""; dvrAdminClientQ = ""; dvrAdminOpenCid = "";
  dvrAdminSettingsFor = ""; dvrAdminSettings = null; dvrAdminGlobal = null; dvrAdminSettingsError = ""; dvrAdminGlobalError = ""; dvrAdminSettingsLoading = false;
  dvrAdminTrash = null; dvrAdminTrashError = "";
  for (const k in dvrAdminTurns) dvrAdminTurns[k]++;   // never zero: a pre-remount read must not alias the new load's turn
  const asked = askedTab();
  if (asked) setTab(asked);
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Appliance</div><h1>Settings</h1><p class="sub">Everything is stored in <code>/data/config.json</code>.</p></div></div>
    <div class="stack">${'<div class="card card-pad"><span class="skel" style="width:30%;height:16px"></span><span class="skel" style="margin-top:16px;height:38px"></span><span class="skel" style="margin-top:12px;height:38px"></span></div>'.repeat(2)}</div>`;
  try { cfg = await api.getConfig(); } catch (e) { toastError("Could not load settings", e); cfg = {}; }
  try { langs = await api.languages(); } catch { langs = { top: 0, languages: [] }; }
  draft = {
    base_url: cfg.server?.base_url || "",
    port: cfg.server?.port ?? 7780,
    dvr: cfg.channels_dvr?.url || "",
    dvr_on: cfg.channels_dvr?.enabled !== false,
    ...accessOf(cfg),
    transcode: cfg.transcode || "off",
    transcode_dolby: cfg.transcode_dolby === true,
    quality: qualityOf(cfg),
    plex_guide: cfg.plex_guide?.enabled === true,
    zap2it: JSON.parse(JSON.stringify(cfg.zap2it?.lineups || [])),
    audio_language: cfg.audio_language || "",
    xmltv_sources: JSON.parse(JSON.stringify(cfg.xmltv_sources || [])),
    regions: JSON.parse(JSON.stringify(cfg.gracenote?.regions || [])),
    gracenote_guide: cfg.gracenote?.guide || "",
    timezone: cfg.timezone || "",
    backups: { enabled: cfg.backups?.enabled !== false, time: cfg.backups?.time || "03:30", keep: cfg.backups?.keep ?? 14 },
    plex: { enabled: cfg.plex?.enabled === true, live_enabled: cfg.plex?.live_enabled === true, port: cfg.plex?.port ?? 32499, identity_dir: cfg.plex?.identity_dir ?? "/plex-identity", identity_url: cfg.plex?.identity_url || "", convert: cfg.plex?.convert !== false, convert_old_formats: cfg.plex?.convert_old_formats === true, convert_heavy: cfg.plex?.convert_heavy === true },
    // api_key stays out of the form: the field is for a new key only (empty keeps the saved one).
    thesportsdb_clear: false,    // the "Remove saved key" box: send an empty key, which removes it
    thesportsdb_key: "",    // like api_key: for a new key only (empty keeps the saved one)
    jellyfin: { enabled: cfg.jellyfin?.enabled === true, live_enabled: cfg.jellyfin?.live_enabled === true, url: cfg.jellyfin?.url || "", api_key: "", folder: cfg.jellyfin?.folder ?? "/jellyfin", jellyfin_folder: cfg.jellyfin?.jellyfin_folder ?? "/media/coax" },
    emby: { enabled: cfg.emby?.enabled === true, live_enabled: cfg.emby?.live_enabled === true, url: cfg.emby?.url || "", api_key: "", folder: cfg.emby?.folder ?? "/emby", emby_folder: cfg.emby?.emby_folder ?? "/media/coax" },
    // Where provider traffic leaves by. Endpoints are sidecars the user runs (Gluetun or WARP); coax only uses
    // their SOCKS port, so nothing here starts a container.
    egress: {
      enabled: cfg.egress?.enabled === true,
      mode: cfg.egress?.mode || "auto",
      interval_minutes: cfg.egress?.interval_minutes ?? 360,
      endpoints: JSON.parse(JSON.stringify(cfg.egress?.endpoints || [])),
      assignments: JSON.parse(JSON.stringify(cfg.egress?.assignments || {})),
      default_endpoint: cfg.egress?.default_endpoint || "",
    },
  };
  hasHdhr = (cfg.providers || []).some((p) => p.type === "hdhomerun" && p.enabled !== false && p.transcode_input !== true);
  egProviders = (cfg.providers || []).map((p) => ({ id: p.id, name: p.name || p.id }));
  egChecks = cfg.egress?.checks || {};
  egPanels = cfg.egress?.panels || {};
  // The last round's scores, so the table is there on load rather than only after pressing Test paths.
  egReport = Object.keys(cfg.egress?.scores || {}).length ? shapeReport(cfg.egress) : null;
  api.network().then((n) => { egDirect = n && !n.error ? n : null; drawEgReport(); }).catch(() => {});
  savedPlex = JSON.stringify(draft.plex);
  dirty = false;
  render();
}
export function unmount() {
  clearTimeout(tunnelTimer);
  stopConnect(); connect = null;
  if (jfc?.timer) clearTimeout(jfc.timer);   // a Quick Connect code shown here ends with the page
  jfc = null;
}

function showTab() {
  $$("[data-stab]", root).forEach((b) => {
    const on = b.dataset.stab === tab;
    b.setAttribute("aria-selected", String(on));
    b.tabIndex = on ? 0 : -1;   // one tab stop for the menu; arrow keys move within it
  });
  $("#sForm", root)?.setAttribute("aria-labelledby", `sTab-${tab}`);
  $$("#sForm > [data-tab]", root).forEach((c) => { c.hidden = c.dataset.tab !== tab; });
}
// The section an address asks for: #/settings/<section> (links from Channels, Lineups, On demand), else none.
function askedTab() {
  let t = (location.hash.replace(/^#\/?/, "").split(/[/?]/)[1] || "").toLowerCase();
  if (t === "vod" || t === "dvr") t = "outputs";     // the section was VOD, then DVR: a saved link still opens it
  return TABS.some(([id]) => id === t) ? t : null;
}
// The open section, remembered for this browser session (plain #/settings opens it again).
function setTab(id) {
  tab = id;
  try { sessionStorage.setItem("coax.settings.tab", tab); } catch {}
}
// The router calls this when the address changes while Settings is open (the sidebar's Settings link, a link to a
// section). With unsaved edits, follow it here: a remount would drop them. Without, return false and let the router
// remount, so the page loads the config again (after a failed load, or a change made elsewhere).
export function reroute() {
  if (!dirty) return false;
  goTab(askedTab() || tab);
}
// Show one section.
function goTab(id) {
  if (!TABS.some(([t]) => t === id)) return;
  const changed = id !== tab;
  setTab(id);
  // The address follows, so a reload stays here. replaceState fires no hashchange, so the page stays.
  try { history.replaceState(history.state, "", `#/settings/${tab}`); } catch {}
  showTab();
  if (changed && (id === "guide" || id === "outputs")) loadGuide();   // outputs: the Plex guide card
  if (changed && id === "outputs") loadDvrAdmin();   // the DVR admin reads, once; after that, their own Refresh buttons
  // A warning in the open section must not scroll its field away: only a section change scrolls.
  if (!changed) return;
  // Scrolled down a long section, the next one would open mid-card (or at its end): bring its top into view.
  const top = $(".set-layout", root);
  if (top && top.getBoundingClientRect().top < 0) top.scrollIntoView({ block: "start" });
}
// Read the guide status again (on mount when the Guide tab is the open one, and whenever it is shown); a failure shows in the summary card only.
async function loadGuide() {
  const mine = root, turn = ++guideTurn;   // an answer to an older read is dropped: it may come after a newer one
  let status = null, plex = null, zap = null;
  try { status = await api.guideSources(); } catch {}
  try { plex = await api.guidePlex(); } catch {}
  try { zap = await api.guideZap2it(); } catch {}
  if (turn !== guideTurn) return;
  guideStatus = status; guideFailed = !status; plexGuide = plex; zapStatus = zap;
  if (root === mine) drawGuide();
}
// Channels DVR admin reads, in the Outputs tab under the Channels DVR card: backups, maintenance status,
// clients and their settings, and Trash. Read-only (apart from downloading a backup): every read is a GET
// through the dvr* helpers in api.js, each section loads and fails on its own (a per-section callout, never
// the config form), Refresh refetches only its section, and nothing here touches the draft or save().
// The admin reads belong to the saved DVR destination: keying them by it means saving a
// different DVR URL (or toggling the DVR on) invalidates the old server's data instead of
// showing it — with download links and client ids that would now address the new server.
function dvrAdminDest() {
  return `${String(cfg?.channels_dvr?.url || "").replace(/\/+$/, "")}|${cfg?.channels_dvr?.enabled !== false}`;
}
function resetDvrAdmin() {
  dvrAdminStarted = false; dvrAdminFor = "";
  dvrAdminBackups = null; dvrAdminBackupsError = "";
  dvrAdminFrames = null; dvrAdminFramesError = ""; dvrAdminMissing = null; dvrAdminMissingError = "";
  dvrAdminClients = null; dvrAdminClientsError = ""; dvrAdminClientQ = ""; dvrAdminOpenCid = "";
  dvrAdminSettingsFor = ""; dvrAdminSettings = null; dvrAdminGlobal = null; dvrAdminSettingsError = ""; dvrAdminGlobalError = ""; dvrAdminSettingsLoading = false;
  dvrAdminTrash = null; dvrAdminTrashError = "";
  for (const k in dvrAdminTurns) dvrAdminTurns[k]++;   // an in-flight read for the old server is dropped
  drawDvrAdminBackups(); drawDvrAdminMaintenance(); drawDvrAdminClients(); drawDvrAdminTrash();
}
function reloadDvrAdminIfDestChanged() {
  if (!dvrAdminStarted || dvrAdminFor === dvrAdminDest()) return;
  resetDvrAdmin();
  if (tab === "outputs") loadDvrAdmin();
}
function loadDvrAdmin() {
  const dest = dvrAdminDest();
  if (dvrAdminStarted && dvrAdminFor === dest) return;
  if (dvrAdminStarted) resetDvrAdmin();   // the saved destination changed since these reads loaded
  dvrAdminStarted = true; dvrAdminFor = dest;
  loadDvrAdminBackups();
  loadDvrAdminMaintenance();
  loadDvrAdminClients();
  loadDvrAdminTrash();
}
function dvrAdminErrorHtml(what, message) {
  return `<div class="callout small">${icon("alert")}<div><b>${esc(what)} could not be read.</b>${message ? ` ${esc(message)}` : ""}</div></div>`;
}
function dvrAdminField(item, ...names) {
  if (item == null) return "";
  if (typeof item !== "object") return String(item);
  for (const n of names) if (item[n] != null && item[n] !== "") return String(item[n]);
  return "";
}
function dvrAdminText(v) {
  if (v == null || v === "") return "";
  if (typeof v === "object") return dvrAdminField(v, "name", "Name", "time", "Time", "path", "Path", "title", "Title");
  return String(v);
}
function dvrAdminItems(data, ...keys) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === "object") for (const k of keys) if (Array.isArray(data[k])) return data[k];
  return [];
}
function dvrAdminHead(title, desc, what) {
  return `<div class="card-head"><div><h2>${esc(title)}</h2><p class="faint small">${desc}</p></div><button type="button" class="btn btn-sm" data-dvradmin-refresh="${esc(what)}">${icon("refresh")}Refresh</button></div>`;
}
function dvrAdminBackupsHtml(data, error) {
  const head = dvrAdminHead("Channels DVR backups", "The backups Channels DVR keeps of its library and settings, as the DVR lists them. You can download a backup from here. Creating, deleting and restoring a backup are not available here yet — manage those in Channels DVR.", "backups");
  let body = "";
  if (error) body = dvrAdminErrorHtml("Backups", error);
  else if (!data) body = `<p class="faint small" style="margin:0">Reading backups…</p>`;
  else {
    const last = dvrAdminText(data.last_backup);
    const rows = dvrAdminItems(data, "backups", "items").map((b) => {
      const name = dvrAdminField(b, "name", "Name");
      const download = name ? `<a data-need="admin" href="${esc(api.dvrBackupDownloadURL(name, cfg?.channels_dvr?.url || ""))}" download>Download</a>` : "—";
      return `<tr><td>${esc(name || "—")}</td><td>${esc(dvrAdminField(b, "time", "Time") || "—")}</td><td>${download}</td></tr>`;
    }).join("");
    body = `<p class="small" style="margin:0">Last backup: <strong>${last ? esc(last) : "not reported"}</strong></p>`
      + (rows ? `<div class="table-wrap"><table class="table"><thead><tr><th>Name</th><th>Time</th><th>Download</th></tr></thead><tbody>${rows}</tbody></table></div>` : `<p class="faint small" style="margin:0">No backups listed.</p>`);
  }
  return `${head}<div class="card-body stack" style="gap:10px">${body}</div>`;
}
function dvrAdminFramesLine(frames) {
  if (frames == null) return "not read yet";
  if (typeof frames === "string") return frames;
  if (Array.isArray(frames)) return `${plural(frames.length, "frame")} detected`;
  if (typeof frames === "object") {
    if (typeof frames.count === "number") return `${plural(frames.count, "frame")} detected`;
    if (Array.isArray(frames.detected)) return `${plural(frames.detected.length, "frame")} detected`;
    const status = dvrAdminField(frames, "status", "state");
    if (status) return status;
  }
  return "status read from Channels DVR";
}
function dvrAdminMaintenanceHtml(frames, framesError, missing, missingError) {
  const head = dvrAdminHead("Channels DVR maintenance", "What the DVR reports about its upkeep. This is a status list only — there are no maintenance actions to run here yet.", "maintenance");
  const framesPart = framesError ? dvrAdminErrorHtml("Frames status", framesError)
    : frames == null ? `<p class="faint small" style="margin:0">Reading frames status…</p>`
    : `<p class="small" style="margin:0">Frames: ${esc(dvrAdminFramesLine(frames))}</p>`;
  let missingPart = "";
  if (missingError) missingPart = dvrAdminErrorHtml("Missing content", missingError);
  else if (missing == null) missingPart = `<p class="faint small" style="margin:0">Reading missing content…</p>`;
  else {
    const items = dvrAdminItems(missing, "missing", "items", "deleted", "files");
    const rows = items.map((m) => `<div class="small" style="overflow-wrap:anywhere">${esc(dvrAdminField(m, "path", "Path", "name", "Name", "title", "Title", "filename", "FileName", "file", "id", "ID") || "—")}</div>`).join("");
    missingPart = `<p class="small" style="margin:0"><strong>Missing content (${items.length})</strong></p>`
      + (rows || `<p class="faint small" style="margin:0">Nothing is missing.</p>`);
  }
  return `${head}<div class="card-body stack" style="gap:10px">${framesPart}${missingPart}</div>`;
}
function dvrAdminTrashHtml(data, error) {
  const head = dvrAdminHead("Channels DVR Trash", "Files in the DVR's Trash, most recently deleted first. Emptying Trash and bringing files back are not available here yet — manage Trash in Channels DVR.", "trash");
  let body = "";
  if (error) body = dvrAdminErrorHtml("Trash", error);
  else if (!data) body = `<p class="faint small" style="margin:0">Reading Trash…</p>`;
  else {
    const items = dvrAdminItems(data, "trash", "items", "files");   // server caps this at 100 rows
    const rows = items.map((t) => {
      const date = dvrAdminField(t, "deleted", "date_deleted", "DateDeleted", "Deleted", "deleted_at", "time", "Time");
      return `<div class="row row-wrap" style="gap:8px;justify-content:space-between"><span style="min-width:0;overflow-wrap:anywhere">${esc(dvrAdminField(t, "Name", "name", "Path", "path", "Title", "title", "FileName", "filename", "file", "id", "ID") || "—")}</span><span class="faint small">${esc(date)}</span></div>`;
    }).join("");
    body = `<p class="small" style="margin:0"><strong>${plural(items.length, "item")} in Trash</strong></p>`
      + (rows || `<p class="faint small" style="margin:0">Trash is empty.</p>`);
  }
  return `${head}<div class="card-body stack" style="gap:10px">${body}</div>`;
}
function dvrAdminClientId(c) {
  return dvrAdminField(c, "id", "cid", "ID");
}
function dvrAdminClientName(c) {
  return dvrAdminField(c, "alias", "Alias", "hostname", "device", "id", "cid") || "Unknown client";
}
function dvrAdminClientSeen(c) {
  const v = c && typeof c === "object" ? c.seen_at : null;
  if (v == null || v === "") return "";
  if (typeof v === "number" && v > 0) return fmtAgo(new Date(v > 1e11 ? v : v * 1000).toISOString());
  const s = String(v);
  if (/^\d+$/.test(s)) { const n = Number(s); return fmtAgo(new Date(n > 1e11 ? n : n * 1000).toISOString()); }
  return fmtAgo(s);
}
function dvrAdminClientMatches(c, q) {
  const needle = String(q || "").trim().toLowerCase();
  if (!needle) return true;
  const hay = ["alias", "Alias", "hostname", "device", "platform", "id", "cid", "machine_id"]
    .map((k) => String(c && typeof c === "object" ? (c[k] ?? "") : "")).join(" ").toLowerCase();
  return hay.includes(needle);
}
function dvrAdminClientRowHtml(c, editorHtml) {
  const cid = dvrAdminClientId(c);
  const name = dvrAdminClientName(c);
  const sub = [dvrAdminField(c, "device"), dvrAdminField(c, "platform")].filter(Boolean).join(" · ");
  const seen = dvrAdminClientSeen(c);
  const conn = c && c.connected ? `<span class="badge badge-ok"><span class="dot"></span>Connected</span>` : `<span class="badge">Not connected</span>`;
  return `<div><div class="row row-wrap" style="gap:8px;justify-content:space-between;cursor:pointer" data-dvrclient="${esc(cid)}" role="button" tabindex="0" aria-label="Show settings for ${esc(name)}"><div style="min-width:0"><strong>${esc(name)}</strong>${sub ? ` <span class="faint small">${esc(sub)}</span>` : ""}${seen ? `<div class="faint small">Last seen ${esc(seen)}</div>` : ""}</div><div>${conn}</div></div>${editorHtml || ""}</div>`;
}
function dvrAdminClientsListHtml(data, q, openCid, editorFor) {
  if (!data) return `<p class="faint small" style="margin:0">Reading clients…</p>`;
  const all = dvrAdminItems(data, "clients", "items");
  if (!all.length) return `<p class="faint small" style="margin:0">No clients in the DVR registry.</p>`;
  const total = typeof data.total === "number" ? data.total : all.length;
  const row = (c) => dvrAdminClientRowHtml(c, dvrAdminClientId(c) === openCid ? editorFor(c) : "");
  const querying = String(q || "").trim();
  const shown = all.filter((c) => dvrAdminClientMatches(c, q));
  const intro = `<p class="faint small" style="margin:0">${plural(total, "client")} in the registry — connected first, then most recently seen. Click a client to read its settings.</p>`;
  if (querying) {
    if (!shown.length) return `${intro}<p class="faint small" style="margin:0">No clients match “${esc(querying)}”.</p>`;
    return `${intro}<div class="stack" style="gap:8px">${shown.map(row).join("")}</div>`;
  }
  const connected = shown.filter((c) => c && c.connected);
  const away = shown.filter((c) => !c || !c.connected);
  let html = intro + (connected.length ? `<div class="stack" style="gap:8px">${connected.map(row).join("")}</div>` : `<p class="faint small" style="margin:0">No client is connected right now.</p>`);
  if (away.length) html += `<details style="margin-top:10px"><summary>Not connected (${away.length}) — show</summary><div class="stack" style="gap:8px;margin-top:8px">${away.map(row).join("")}</div></details>`;
  return html;
}
function dvrAdminValueText(v) {
  return v == null || String(v) === "" ? "(empty)" : String(v);
}
function dvrAdminSettingRow(entry, mine, glob) {
  const key = entry.key;
  const hasMine = !!mine && Object.prototype.hasOwnProperty.call(mine, key);
  const hasGlob = !!glob && Object.prototype.hasOwnProperty.call(glob, key);
  const mineText = hasMine ? dvrAdminValueText(mine[key]) : "inherits";
  const globText = hasGlob ? `global: ${dvrAdminValueText(glob[key])}`
    : Object.prototype.hasOwnProperty.call(entry, "defaultValue") ? `default: ${dvrAdminValueText(entry.defaultValue)}` : "no global value";
  return `<div class="row row-wrap" style="gap:8px;justify-content:space-between"><div style="min-width:0"><span>${esc(entry.name || key)}</span> <span class="faint small mono">${esc(key)}</span></div><div class="small" style="text-align:right;min-width:0;overflow-wrap:anywhere">This client: <strong>${esc(mineText)}</strong> · ${esc(globText)}</div></div>`;
}
function dvrAdminListText(value, labels) {
  const ids = String(value ?? "").split(",").map((s) => s.trim()).filter(Boolean);
  if (!ids.length) return "(empty)";
  const byValue = new Map((labels || []).map((x) => [x.value, x.label]));
  return ids.map((id) => byValue.get(id) || id).join(", ");
}
function dvrAdminKeyLine(label, key, mine, glob, labels) {
  const hasMine = !!mine && Object.prototype.hasOwnProperty.call(mine, key);
  const hasGlob = !!glob && Object.prototype.hasOwnProperty.call(glob, key);
  let text = "not set", note = "inherits the default";
  if (hasMine) { text = dvrAdminListText(mine[key], labels); note = "set for this client"; }
  else if (hasGlob) { text = dvrAdminListText(glob[key], labels); note = "inherited from global"; }
  return `<p class="small" style="margin:0">${esc(label)}: <strong>${esc(text)}</strong> <span class="faint">(${esc(note)})</span></p>`;
}
function dvrAdminSettingsHtml(mine, glob) {
  const groups = new Map();
  for (const e of SETTINGS) {
    const g = (e.path || []).join(" › ") || "General";
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(e);
  }
  const known = new Set(SETTINGS.map((e) => e.key));
  const extra = [...new Set([...Object.keys(mine || {}), ...Object.keys(glob || {})])]
    .filter((k) => !known.has(k) && k !== NAVIGATION_ITEMS_KEY && k !== CHANNEL_COLLECTIONS_KEY).sort();
  let html = dvrAdminKeyLine("Sidebar", NAVIGATION_ITEMS_KEY, mine, glob, SIDEBAR)
    + dvrAdminKeyLine("Channel collections", CHANNEL_COLLECTIONS_KEY, mine, glob, null);
  for (const [g, entries] of groups) {
    html += `<div><p class="small" style="margin:0 0 4px"><strong>${esc(g)}</strong></p><div class="stack" style="gap:4px">${entries.map((e) => dvrAdminSettingRow(e, mine, glob)).join("")}</div></div>`;
  }
  if (extra.length) {
    html += `<div><p class="small" style="margin:0 0 4px"><strong>Other settings</strong></p><div class="stack" style="gap:4px">${extra.map((k) => dvrAdminSettingRow({ key: k, name: k }, mine, glob)).join("")}</div></div>`;
  }
  return html;
}
function dvrAdminClientEditorHtml(c, mine, glob, error, globalError, loading, forCid) {
  const name = dvrAdminClientName(c);
  const alias = dvrAdminField(c, "alias", "Alias");
  const fields = [
    ["Hostname", dvrAdminField(c, "hostname")],
    ["Alias", alias],
    ["Device", dvrAdminField(c, "device")],
    ["Platform", dvrAdminField(c, "platform")],
    ["Connected", c && c.connected ? "yes" : "no"],
    ["Last seen", dvrAdminClientSeen(c)],
  ].filter(([, v]) => v).map(([k, v]) => `<div class="small">${esc(k)}: <strong>${esc(v)}</strong></div>`).join("");
  let body = "";
  if (loading) body = `<p class="faint small" style="margin:0">Reading this client's settings…</p>`;
  else if (error) body = dvrAdminErrorHtml("Client settings", error);
  else body = (globalError ? `<p class="small" style="margin:0;color:var(--warn)">Global settings could not be read: ${esc(globalError)}</p>` : "") + dvrAdminSettingsHtml(mine || {}, glob || {});
  return `<div class="stack" style="gap:8px;margin:8px 0 4px;padding:10px 12px;border:1px solid var(--border);border-radius:10px" data-dvrclienteditor="${esc(forCid || dvrAdminClientId(c))}"><p class="small" style="margin:0"><strong>${esc(name)}</strong></p><div class="row row-wrap" style="gap:6px 14px">${fields}</div>${body}</div>`;
}
function dvrAdminClientsHtml(data, error, q, openCid, editorFor) {
  const head = dvrAdminHead("Channels DVR clients", "Every client in the DVR registry — connected and most recently seen first, the rest folded away. Click a client to read its settings. Changing its settings, renaming it and removing it are not available here yet — manage clients in Channels DVR.", "clients");
  let body = "";
  if (error) body = dvrAdminErrorHtml("Clients", error);
  else body = `<div class="field"><label for="dvrAdminClientSearch">Search clients</label><input class="input" id="dvrAdminClientSearch" data-dvrclientq type="search" value="${esc(q || "")}" placeholder="Name, device or platform" autocomplete="off"></div><div id="dvrAdminClientList">${dvrAdminClientsListHtml(data, q, openCid, editorFor)}</div>`;
  return `${head}<div class="card-body stack" style="gap:10px">${body}</div>`;
}
function dvrAdminEditorCurrent(c) {
  const cid = dvrAdminClientId(c);
  if (!cid || cid !== dvrAdminOpenCid) return "";
  return dvrAdminClientEditorHtml(c, dvrAdminSettings, dvrAdminGlobal, dvrAdminSettingsError, dvrAdminGlobalError, dvrAdminSettingsLoading, cid);
}
function drawDvrAdminBackups() {
  const el = $("#dvrAdminBackups", root);
  if (el) el.innerHTML = dvrAdminBackupsHtml(dvrAdminBackups, dvrAdminBackupsError);
}
function drawDvrAdminMaintenance() {
  const el = $("#dvrAdminMaintenance", root);
  if (el) el.innerHTML = dvrAdminMaintenanceHtml(dvrAdminFrames, dvrAdminFramesError, dvrAdminMissing, dvrAdminMissingError);
}
function drawDvrAdminClients() {
  const el = $("#dvrAdminClients", root);
  if (el) el.innerHTML = dvrAdminClientsHtml(dvrAdminClients, dvrAdminClientsError, dvrAdminClientQ, dvrAdminOpenCid, (c) => dvrAdminEditorCurrent(c));
}
function drawDvrAdminClientList() {
  const el = $("#dvrAdminClientList", root);
  if (el) el.innerHTML = dvrAdminClientsListHtml(dvrAdminClients, dvrAdminClientQ, dvrAdminOpenCid, (c) => dvrAdminEditorCurrent(c));
}
function drawDvrAdminTrash() {
  const el = $("#dvrAdminTrash", root);
  if (el) el.innerHTML = dvrAdminTrashHtml(dvrAdminTrash, dvrAdminTrashError);
}
async function loadDvrAdminBackups() {
  const mine = root, turn = ++dvrAdminTurns.backups;
  dvrAdminBackupsError = ""; drawDvrAdminBackups();
  let got;
  try { got = await api.dvrBackups(); }
  catch (e) { if (turn === dvrAdminTurns.backups) dvrAdminBackupsError = e?.message || String(e); }
  if (turn !== dvrAdminTurns.backups) return;   // stale answers never land in the cache variables
  if (got !== undefined) dvrAdminBackups = got;
  if (root === mine) drawDvrAdminBackups();
}
async function loadDvrAdminMaintenance() {
  const mine = root, turn = ++dvrAdminTurns.maintenance;
  dvrAdminFramesError = ""; dvrAdminMissingError = ""; drawDvrAdminMaintenance();
  const [f, m] = await Promise.all([
    api.dvrFrames().then((v) => ({ v })).catch((e) => ({ e })),
    api.dvrMissing().then((v) => ({ v })).catch((e) => ({ e })),
  ]);
  if (turn !== dvrAdminTurns.maintenance) return;
  if ("e" in f) dvrAdminFramesError = f.e?.message || String(f.e); else dvrAdminFrames = f.v;
  if ("e" in m) dvrAdminMissingError = m.e?.message || String(m.e); else dvrAdminMissing = m.v;
  if (root === mine) drawDvrAdminMaintenance();
}
async function loadDvrAdminClients() {
  const mine = root, turn = ++dvrAdminTurns.clients;
  dvrAdminClientsError = ""; drawDvrAdminClients();
  let got;
  try { got = await api.dvrClients(); }
  catch (e) { if (turn === dvrAdminTurns.clients) dvrAdminClientsError = e?.message || String(e); }
  if (turn !== dvrAdminTurns.clients) return;
  if (got !== undefined) dvrAdminClients = got;
  if (root === mine) drawDvrAdminClients();
}
async function loadDvrAdminTrash() {
  const mine = root, turn = ++dvrAdminTurns.trash;
  dvrAdminTrashError = ""; drawDvrAdminTrash();
  let got;
  try { got = await api.dvrTrash(); }
  catch (e) { if (turn === dvrAdminTurns.trash) dvrAdminTrashError = e?.message || String(e); }
  if (turn !== dvrAdminTurns.trash) return;
  if (got !== undefined) dvrAdminTrash = got;
  if (root === mine) drawDvrAdminTrash();
}
async function openDvrAdminClient(cid) {
  if (!cid) return;
  if (dvrAdminOpenCid === cid) {
    dvrAdminOpenCid = ""; dvrAdminSettingsFor = ""; dvrAdminSettings = null; dvrAdminGlobal = null;
    dvrAdminSettingsError = ""; dvrAdminGlobalError = ""; dvrAdminSettingsLoading = false;
    drawDvrAdminClientList();
    return;
  }
  const mine = root, turn = ++dvrAdminTurns.settings;
  dvrAdminOpenCid = cid; dvrAdminSettingsFor = cid; dvrAdminSettings = null; dvrAdminGlobal = null;
  dvrAdminSettingsError = ""; dvrAdminGlobalError = ""; dvrAdminSettingsLoading = true;
  drawDvrAdminClientList();
  const [got, glob] = await Promise.all([
    api.dvrClientSettings(cid).then((v) => ({ v })).catch((e) => ({ e })),
    api.dvrClientSettings("global").then((v) => ({ v })).catch((e) => ({ e })),
  ]);
  if (turn !== dvrAdminTurns.settings || dvrAdminOpenCid !== cid) return;
  dvrAdminSettingsLoading = false;
  if ("e" in got) dvrAdminSettingsError = got.e?.message || String(got.e); else dvrAdminSettings = got.v || {};
  if ("e" in glob) dvrAdminGlobalError = glob.e?.message || String(glob.e); else dvrAdminGlobal = glob.v || {};
  if (root === mine) drawDvrAdminClientList();
}
// The free listings card: the chosen lineups with what each has stored, and the search that adds one.
const zapKey = (l) => [l.country, l.postal, l.headend, l.lineup, l.device].join("|");
function zapListHtml() {
  const rows = (draft?.zap2it || []).map((l, i) => {
    const saved = (cfg.zap2it?.lineups || []).some((x) => zapKey(x) === zapKey(l));
    const got = (zapStatus?.lineups || []).find((x) => x.key === zapKey(l));
    const text = !saved ? "Save to start the download."
      : got?.read_at ? `${got.stations} of ${plural(zapStatus.wanted, "station")}, read ${new Date(got.read_at * 1000).toLocaleString()}` : "Not downloaded yet.";
    return `<div class="row row-wrap" style="gap:8px;justify-content:space-between"><div style="min-width:0;overflow-wrap:anywhere"><strong>${esc(l.name)}</strong> <span class="faint small">${esc(l.postal)}</span><div class="small faint">${text}${got?.error ? ` Last try failed: ${esc(got.error)}.` : ""}</div></div><button class="btn btn-sm" data-zapdel="${i}" aria-label="Remove ${esc(l.name)}">Remove</button></div>`;
  }).join("");
  return rows || `<p class="faint small">No lineups yet.</p>`;
}
function zapFoundHtml() {
  if (!zapFound) return "";
  if (zapFound.error) return `<p class="small">${esc(zapFound.error)}</p>`;
  if (!zapFound.length) return `<p class="small">No lineups for that postal code.</p>`;
  const have = new Set((draft.zap2it || []).map(zapKey));
  return zapFound.map((l, i) => `<div class="row row-wrap" style="gap:8px;justify-content:space-between"><div class="small" style="min-width:0;overflow-wrap:anywhere">${esc(l.name)} <span class="faint">${esc(l.type)}</span></div><button class="btn btn-sm" data-zapadd="${i}" aria-label="Add ${esc(l.name)}" ${have.has(zapKey(l)) ? "disabled" : ""}>${have.has(zapKey(l)) ? "Added" : "Add"}</button></div>`).join("");
}
function drawZap() {
  const set = (id, html) => { const el = $(id, root); if (el) el.innerHTML = html; };
  set("#gZapList", zapListHtml());
  set("#gZapFound", zapFoundHtml());
}
async function findZap() {
  const turn = ++zapTurn;   // a later search or a remount (Revert) drops this answer
  let found;
  try { found = (await api.guideZap2itProviders(zapPlace)).providers; }
  catch (e) { found = { error: e.message || "Could not search" }; }
  if (turn !== zapTurn) return;
  zapFound = found;
  drawZap();
}
// The Plex guide card: its switch, and under it what the last matching run found. `on` is the switch as it stands in
// the form, `s.enabled` what is saved.
function plexGuideHtml(s, on) {
  const names = (list, more) => list.slice(0, 12).map(more).join(", ") + (list.length > 12 ? ` and ${list.length - 12} more` : "");
  const lines = [];
  if (on && s && !s.enabled) lines.push("Save to start. coax then looks for each channel's Plex station after the next guide refresh.");
  if (on && s && s.enabled) {
    if (!s.connected) lines.push(`Plex is not connected, so coax cannot read Plex's station list. Press Connect to Plex in the Plex card above.`);
    if (!s.region) lines.push(`No Auto-match region is set, so coax does not know which Plex lineups to read. <a href="#/settings/general">Set one</a>.`);
    const m = s.matched || [], g = s.suggested || [];
    if (m.length) lines.push(`<strong>${plural(m.length, "channel")} matched to a Plex station</strong> (same shows at the same time): ${names(m, (c) => esc(c.name))}.`);
    if (g.length) lines.push(`${plural(g.length, "channel")} ${g.length === 1 ? "has" : "have"} a likely station but no shows to check it by, so Plex is not used for ${g.length === 1 ? "it" : "them"}: ${names(g, (c) => `${esc(c.name)} (${esc(c.station)})`)}.`);
    if (s.different) lines.push(`${plural(s.different, "channel")} ${s.different === 1 ? "lists" : "list"} other shows than the stations named like ${s.different === 1 ? "it" : "them"}.`);
    if (s.none) lines.push(`${plural(s.none, "channel")} ${s.none === 1 ? "has" : "have"} no station like ${s.none === 1 ? "it" : "them"}.`);
    if (s.waiting) lines.push(`${plural(s.waiting, "channel")} ${s.waiting === 1 ? "is" : "are"} waiting for the next guide refresh.`);
  }
  return `<div class="card-head"><div><h2>Plex guide data</h2><p class="faint small">With this on, a channel that has no programs from its own guide gets the programs of its Plex station in the XMLTV coax serves to other players. coax finds the station by the channel's call sign or name and uses it only when both list the same shows at the same time. Channels DVR keeps using Gracenote stations as before.</p></div></div>
    <div class="card-body stack" style="gap:10px">
      <label class="switch"><input type="checkbox" data-plexguide ${on ? "checked" : ""}><span class="track"></span><span>Fill channels without programs from Plex's guide</span></label>
      ${lines.map((l) => `<p class="small" style="margin:0;overflow-wrap:anywhere">${l}</p>`).join("")}
    </div>`;
}
// gracenote.guide: which Gracenote guide coax reads for the details it adds itself (app.guide.airings.BACKENDS).
const GRACENOTE_GUIDES = [["", "Off"], ["channels_dvr", "Channels DVR"], ["plex", "Plex"]];
function gracenoteHtml(d) {
  const g = d.gracenote_guide || "";
  let note = "";
  if (g === "channels_dvr" && !String(d.dvr || "").trim()) note = `Channels DVR has no address yet. ${can("admin") ? `Set it in the Channels DVR card on the <a href="#/settings/outputs">Outputs</a> tab.` : "An admin sets it in Settings."}`;
  if (g === "plex" && !(d.xmltv_sources || []).some((s) => s.plex)) note = "No Plex lineup is set up as a guide source yet. Add one under Standalone XMLTV sources below (the Plex guide data switch on the Outputs tab is not read here).";
  return `<div class="card-head"><div><h2>Gracenote details</h2><p class="faint small">Which of your Gracenote guides coax reads for details it adds itself, such as the description and picture of a game channel from the Sports page. Nothing extra is downloaded: coax reads the copy of that guide it already keeps.</p></div></div>
    <div class="card-body stack" style="gap:10px">
      <div class="field"><label for="gnGuide">Gracenote guide</label><select id="gnGuide" data-gnguide>${GRACENOTE_GUIDES.map(([v, label]) => `<option value="${v}" ${v === g ? "selected" : ""}>${label}</option>`).join("")}</select></div>
      ${note ? `<p class="small" style="margin:0;overflow-wrap:anywhere">${note}</p>` : ""}
    </div>`;
}
function drawGuide() {
  const set = (id, html) => { const el = $(id, root); if (el) el.innerHTML = html; };
  set("#gPlex", plexGuideHtml(plexGuide, !!draft?.plex_guide));
  set("#gZapList", zapListHtml());
  // The saved Base URL: the M3U answers only once one is saved (the XMLTV does not need it).
  const saved = (cfg?.server?.base_url || "").replace(/\/+$/, ""), base = saved || location.origin.replace(/\/+$/, "");
  if (!guideStatus) {
    const msg = guideFailed ? "Could not read the guide status" : "Reading the guide status";
    set("#gSummary", `<div class="card-head"><h2>Where your guide comes from</h2></div><div class="card-body"><p class="faint small">${msg}</p></div>`);
    set("#gSources", ""); set("#gPlayers", "");
    set("#kodiLineups", `<p class="faint small">${msg}</p>`);
    return;
  }
  set("#gSummary", guideSummaryHtml(guideStatus));
  set("#gSources", guideSourcesHtml(guideStatus));
  set("#gPlayers", otherPlayersHtml(guideStatus, base, !!saved));
  set("#kodiLineups", kodiEndpointsHtml(guideStatus, base, !!saved));
}
// "1 channel", "2 channels".
function plural(n, word) { return `${n} ${word}${n === 1 ? "" : "s"}`; }
function guideSummaryHtml(s) {
  // One row in two columns, a label and its value (a trailing note goes under the value), so every row lines up;
  // dimmed when it contributes nothing.
  const COLS = "display:grid;grid-template-columns:minmax(0,2fr) minmax(0,3fr);gap:4px 12px;align-items:start";
  const guideRow = (label, text, tail, dim) => `<div class="${dim ? "faint" : ""}" style="${COLS}"><strong>${label}</strong><div style="min-width:0"><span>${text}</span>${tail ? `<div class="small faint">${tail}</div>` : ""}</div></div>`;
  // A FastChannels source used only by station has a row in Guide sources, not here.
  const dvr = s.dvr || {}, own = (s.own || []).filter((o) => o.channels > 0);
  const rows = [];
  rows.push(dvr.configured
    ? guideRow("Channels DVR", `Gracenote, for ${plural(dvr.stations || 0, "channel")} with a station`, "Configured", !dvr.stations)
    : guideRow("Channels DVR", "Not connected. Channels without their own guide count as No guide.", "", true));
  const subs = own.map((o) => `<div class="small" style="${COLS}"><span style="min-width:0;padding-left:16px">${esc(o.name)}</span><span style="min-width:0">${o.error ? `<span class="badge badge-warn" style="white-space:normal;height:auto;min-height:22px;max-width:100%;padding-top:2px;padding-bottom:2px">${esc(o.error)}</span>` : `${plural((o.channels || 0) - (o.missing || 0), "channel")}${o.missing > 0 ? `, ${o.missing} without real programs` : ""}${o.days_ahead == null ? "" : `, ${plural(o.days_ahead, "day")} ahead`}`}</span></div>`).join("");
  rows.push(`<div class="stack" style="gap:6px">${guideRow("Each channel's own guide", own.length ? "" : "None set up", "", !own.length)}${subs}</div>`);
  if (s.fastchannels) rows.push(guideRow("FastChannels by station", plural(s.fastchannels.channels || 0, "channel"), "", !s.fastchannels.channels));
  const other = s.xmltv_none !== s.no_guide ? `${s.xmltv_none || 0} without programs in other players` : "";
  rows.push(guideRow("No guide", plural(s.no_guide || 0, "channel"), other, !s.no_guide));
  return `<div class="card-head"><div><h2>Where your guide comes from</h2><p class="faint small">In the order coax tries them for each channel.</p></div></div><div class="card-body stack" style="gap:10px">${rows.join("")}</div>`;
}
function guideSourcesHtml(s) {
  const GUIDE_KINDS = { provider: "Provider XMLTV", fastchannels: "FastChannels native guide", standalone: "Standalone" };
  const own = s.own || [];
  const rows = own.map((o) => {
    const read = o.read_at ? fmtAgo(new Date(o.read_at * 1000).toISOString()) : null;
    const note = o.kind === "fastchannels" && o.native === false
      ? `<p class="faint small">Turn on native output in FastChannels for the guide of its Gracenote channels.</p>` : "";
    const changed = o.changed ? `<p class="faint small">Its address changed: these figures update at the next guide refresh.</p>` : "";
    const ended = o.ended && !o.error
      ? `<p class="small"><span class="badge badge-warn" style="white-space:normal;height:auto;min-height:22px;max-width:100%;padding-top:2px;padding-bottom:2px"><span class="dot"></span>No programs left in this feed for its channels</span></p>` : "";
    const missing = o.missing > 0 && !o.error && !ended
      ? `<p class="small"><span class="badge badge-warn" style="white-space:normal;height:auto;min-height:22px;max-width:100%;padding-top:2px;padding-bottom:2px"><span class="dot"></span>${o.missing === 1 ? "1 channel's XMLTV id has" : `${o.missing} channels' XMLTV ids have`} no real programs left in this feed</span></p>` : "";
    const err = o.error ? `<p class="small"><span class="badge badge-warn" style="white-space:normal;height:auto;min-height:22px;max-width:100%;padding-top:2px;padding-bottom:2px"><span class="dot"></span>${esc(o.error)}</span></p>` : "";
    return `<div class="stack" style="gap:4px"><div class="row" style="gap:12px;justify-content:space-between;flex-wrap:wrap"><strong>${esc(o.name)}</strong><span class="faint small">${esc(GUIDE_KINDS[o.kind] || o.kind)}</span></div>
      <div class="faint small">${[read ? `Read ${esc(read)}` : "Not read yet", plural(o.programs || 0, "program"), o.days_ahead == null ? "" : `${plural(o.days_ahead, "day")} ahead`].filter(Boolean).join(" · ")}</div>${changed}${err}${ended}${missing}${note}</div>`;
  }).join("");
  return `<div class="card-head"><div><h2>Guide sources</h2><p class="faint small">Every XMLTV feed coax reads for a channel's own guide or for FastChannels by station.</p></div></div><div class="card-body stack" style="gap:14px">${rows || `<p class="faint small">No source is set up.</p>`}</div>`;
}
function otherPlayersHtml(s, base, baseSet = true) {
  const field = (tag, url, label = tag) => `<div class="copy-field"><span class="tag">${tag}</span><code title="${esc(url)}">${esc(url)}</code><button class="btn btn-ghost btn-sm btn-icon" data-copy="${esc(url)}" aria-label="Copy ${label} URL">${icon("copy")}</button></div>`;
  const rows = (s.lineups || []).map((l) => {
    const m3u = base + routes.outputM3u(l.id), xml = base + routes.outputXmltv(l.id), hdhr = base + routes.hdhr(l.id);
    return `<div class="stack" style="gap:8px"><strong>${esc(l.name)}</strong>${baseSet ? field("M3U", m3u) : ""}${field("XMLTV", xml)}${baseSet ? field("HDHR", hdhr, "HDHomeRun") : ""}</div>`;
  }).join("");
  // Xtream Codes lists every lineup switched on at one server address, so it sits under the lineups.
  const xc = rows && baseSet ? `<div class="stack" style="gap:8px"><strong>IPTV apps (Xtream Codes)</strong>${field("SERVER", base, "Xtream Codes server")}<p class="faint small">Every lineup switched on. Any user name and password on your home network; away from home, through the Cloudflare Tunnel, an account's app password (Access).</p></div>` : "";
  const needsBase = baseSet || !rows ? "" : can("admin") ? ` Set the Base URL in <a href="#/settings/general">General</a> for the playlist, HDHomeRun and Xtream Codes addresses.` : " The playlist, HDHomeRun and Xtream Codes addresses need the Base URL. An admin sets it in Settings.";
  return `<div class="card-head"><div><h2>For other players</h2><p class="faint small">Kodi (IPTV Simple Client), Jellyfin and Emby (Live TV) read a playlist and a guide address. Use the same lineup as Channels DVR. Plex (Live TV &amp; DVR) finds each lineup as an HDHomeRun tuner by itself; if it does not, type the HDHR address. IPTV apps such as TiviMate log in as an Xtream Codes server.${needsBase}</p></div></div><div class="card-body stack" style="gap:14px">${rows || `<p class="faint small">${s.lineups_off > 0 ? "Every lineup is switched off." : "No lineups yet."}</p>`}${xc}</div>`;
}
// What each Kodi addon instance needs: coax's address and a lineup ID; guideStatus carries the enabled lineups.
function kodiEndpointsHtml(s, base, baseSet = true) {
  const field = `<div class="copy-field"><span class="tag">SERVER</span><code title="${esc(base)}">${esc(base)}</code><button class="btn btn-ghost btn-sm btn-icon" data-copy="${esc(base)}" aria-label="Copy Kodi server URL">${icon("copy")}</button></div>`;
  const rows = (s.lineups || []).map((l) => `<div class="row row-wrap" style="gap:8px;justify-content:space-between"><div class="small" style="min-width:0;overflow-wrap:anywhere"><strong>${esc(l.name)}</strong> <span class="faint mono">${esc(l.id)}</span></div><button class="btn btn-ghost btn-sm" data-copy="${esc(l.id)}" aria-label="Copy lineup ID ${esc(l.id)}">${icon("copy")}Copy ID</button></div>`).join("");
  const needsBase = baseSet ? "" : can("admin") ? ` Set the Base URL in <a href="#/settings/general">General</a> so Kodi can reach coax.` : " Kodi needs the Base URL to reach coax. An admin sets it in Settings.";
  return `${field}<p class="faint small">In each pvr.coax addon instance, set <strong>Server URL</strong> to this address and <strong>Lineup ID</strong> to one of these.${needsBase}</p><div class="stack" style="gap:6px">${rows || `<p class="faint small">${s.lineups_off > 0 ? "Every lineup is switched off." : "No lineups yet."}</p>`}</div>`;
}
// A Save check that fails names a field that may be in another section: show that section with the warning.
function warnAt(id, title, message) { goTab(id); toast(title, message, "warn"); }

// The top Outputs board: one switch per platform. Plex/Jellyfin/Emby are on when either of their two
// features (on demand or Live TV) is on. Plex is left out when the built-in Plex server is not available.
function outputSummaries(d) {
  const side = (enabled, live) => enabled && live ? "On demand + Live TV" : enabled ? "On demand" : live ? "Live TV" : "Off";
  const out = [
    { id: "dvr", name: "Channels DVR", on: !!d.dvr_on, text: d.dvr_on ? (String(d.dvr || "").trim() ? "On" : "On · no DVR URL") : "Off" },
  ];
  if (cfg?.plex_available !== false)
    out.push({ id: "plex", name: "Plex", on: !!(d.plex.enabled || d.plex.live_enabled), text: side(!!d.plex.enabled, !!d.plex.live_enabled) });
  out.push({ id: "jellyfin", name: "Jellyfin", on: !!(d.jellyfin.enabled || d.jellyfin.live_enabled), text: side(!!d.jellyfin.enabled, !!d.jellyfin.live_enabled) });
  out.push({ id: "emby", name: "Emby", on: !!(d.emby.enabled || d.emby.live_enabled), text: side(!!d.emby.enabled, !!d.emby.live_enabled) });
  return out;
}
function outputsBoardHtml(d) {
  const tiles = outputSummaries(d).map((s) => `<div class="out-tile${s.on ? "" : " is-off"}" data-out-tile="${s.id}"><div class="out-tile-head"><span class="out-tile-name">${esc(s.name)}</span><label class="switch" title="Turn ${esc(s.name)} ${s.on ? "off" : "on"}"><input type="checkbox" data-out="${s.id}" ${s.on ? "checked" : ""} aria-label="Turn ${esc(s.name)} on or off"><span class="track"></span></label></div><span class="out-tile-state" data-out-state="${s.id}">${esc(s.text)}</span></div>`).join("");
  return `<section class="card outputs-board" data-tab="outputs"><div class="card-head"><div><h2>Outputs</h2><p class="faint small">Switch each platform on or off here. Its settings are below.</p></div></div><div class="card-body"><div class="out-grid">${tiles}</div></div></section>`;
}
function drawOutputControls() {
  const d = draft; if (!d) return;
  const byId = Object.fromEntries(outputSummaries(d).map((s) => [s.id, s]));
  $$("[data-out-tile]", root).forEach((tile) => {
    const s = byId[tile.dataset.outTile]; if (!s) return;
    tile.classList.toggle("is-off", !s.on);
    const top = $("[data-out]", tile); if (top) top.checked = s.on;
    const state = $("[data-out-state]", tile); if (state) state.textContent = s.text;
  });
  const sync = (sel, val) => { const el = $(sel, root); if (el && el.checked !== val) el.checked = val; };
  sync('[data-plx="enabled"]', !!d.plex.enabled); sync('[data-plx="live_enabled"]', !!d.plex.live_enabled);
  sync('[data-jf="enabled"]', !!d.jellyfin.enabled); sync('[data-jf="live_enabled"]', !!d.jellyfin.live_enabled);
  sync('[data-em="enabled"]', !!d.emby.enabled); sync('[data-em="live_enabled"]', !!d.emby.live_enabled);
}
function setOutputOn(id, on) {
  const d = draft; if (!d) return;
  if (id === "dvr") d.dvr_on = on;
  else if (id === "plex") { d.plex.enabled = on; if (!on) d.plex.live_enabled = false; }
  else if (id === "jellyfin") { d.jellyfin.enabled = on; if (!on) d.jellyfin.live_enabled = false; }
  else if (id === "emby") { d.emby.enabled = on; if (!on) d.emby.live_enabled = false; }
}

// Each menu entry's badge: what that section is set to now, from the draft (so unsaved edits show too).
function railBadges() {
  const d = draft;
  const outs = [d.dvr_on && "Channels DVR", cfg?.plex_available === false ? "" : d.plex.enabled && "Plex", d.jellyfin.enabled && "Jellyfin", d.emby.enabled && "Emby"].filter(Boolean);
  const n = (d.egress.endpoints || []).filter((e) => e.enabled !== false).length;   // switched-off ones carry no traffic
  return {
    transcode: d.transcode === "off" ? ["", "Off"] : ["badge-accent", d.transcode],
    outputs: outs.length ? ["badge-ok", outs.length > 2 ? `${outs.length} on` : outs.join(", ")] : ["", "Off"],
    vpn: d.egress.enabled ? ["badge-ok", `On · ${n}`] : ["", "Off"],
  };
}
function drawRail() {
  const b = railBadges();
  $$("[data-sbadge]", root).forEach((el) => {
    const [cls, text] = b[el.dataset.sbadge] || ["", ""];
    const html = text ? `<span class="badge ${cls}">${esc(text)}</span>` : "";
    if (el.innerHTML !== html) el.innerHTML = html;
  });
}

function render() {
  const d = draft;
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Appliance</div><h1>Settings</h1><p class="sub">Everything is stored in <code>/data/config.json</code>. Who has to sign in is set in Access.</p></div></div>
  <div class="set-layout">
  <nav class="set-rail" role="tablist" aria-label="Settings sections">${TABS.map(([id, name, desc]) => `<button role="tab" id="sTab-${id}" aria-controls="sForm" data-stab="${id}" aria-selected="${id === tab}" tabindex="${id === tab ? 0 : -1}"><span class="set-ri-name">${name}<span data-sbadge="${id}"></span></span><span class="set-ri-desc">${typeof desc === "function" ? desc() : desc}</span></button>`).join("")}</nav>
  <div class="stack" id="sForm" role="tabpanel" aria-labelledby="sTab-${tab}">
    <section class="card" data-tab="general"><div class="card-head"><h2>Addresses</h2></div><div class="card-body form-grid">
      <div class="field" data-need="admin"><label for="sBase">Base URL</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sBase" data-k="base_url" value="${esc(d.base_url)}" placeholder="http://192.168.1.50:7780"><span class="hint">How your DVR reaches coax. Used in the playlist stream URLs.</span></div>
      <div class="field"><label for="sTz">Time zone</label><input class="input mono" autocomplete="off" spellcheck="false" id="sTz" data-k="timezone" list="tzList" value="${esc(d.timezone)}" placeholder="${esc(cfg.timezone_effective?.name || "UTC")} (automatic)"><datalist id="tzList">${(Intl.supportedValuesOf ? Intl.supportedValuesOf("timeZone") : []).map((z) => `<option value="${esc(z)}">`).join("")}</datalist><span class="hint">Used for the backup schedule and log times. Now ${esc(cfg.timezone_effective?.now || "")}, from ${esc(cfg.timezone_effective?.source || "default")}. Leave empty for automatic.</span></div>
      <div class="field" data-need="admin"><label for="sPort">Port</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sPort" data-k="port" type="number" min="1" max="65535" value="${esc(d.port)}"><span class="hint">Takes effect after a restart.</span></div>
    </div></section>

    <section class="card" data-tab="transcode"><div class="card-head"><h2>Transcode</h2><span class="badge badge-accent num">${esc(d.transcode)}</span></div><div class="card-body grid" style="grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:20px">
      <div>${hdhrWarn(d.transcode)}<div class="preset-grid">${PRESETS.map(([v, n, desc]) => `<label class="preset"><input type="radio" name="tc" value="${v}" ${d.transcode === v ? "checked" : ""}><span class="p-name">${n}</span><span class="p-desc">${desc}</span></label>`).join("")}</div>
        <div class="stack" style="gap:12px;margin-top:18px">
          <div><label class="switch"><input type="checkbox" data-tcd ${d.transcode_dolby ? "checked" : ""}><span class="track"></span><span>Always send Dolby Digital 5.1 (640 kbps)</span></label>
            <p class="faint small" style="margin-top:6px">For providers that send Dolby audio. Every channel goes to Channels DVR as Dolby Digital 5.1 at 640 kbps, all the time, so your receiver never switches formats. Stereo channels and stereo ads are upmixed to 5.1 (dialog to the center), as your receiver's own upmixer would do. Off: AAC stereo at 192 kbps.</p></div>
          <div class="field"><label for="sLang">Audio language</label><select class="input" id="sLang" data-alang>${langOptions(d.audio_language)}</select>
            <span class="hint">When a channel or an on demand title carries this language, coax plays it (on demand: the track it offers apps first); otherwise the provider's main track.</span></div>
          <p class="faint small">On live channels both apply only while transcoding, to channels tuned after you save. Passthrough sends the provider's audio untouched. Keeping the sound seamless through format changes costs a little CPU: about 1.5 to 2% of one core per transcoded channel on a modern CPU (about 0.5% before), more on very low-power hardware.</p>
        </div></div>
      <div class="help">
        <h4>Which frame rate?</h4><p>Pick the highest one your channels use.</p>
        <ul><li><b>60</b>: sports, news and most US broadcast channels. Smooth motion. A 30 fps channel simply shows each frame twice, so nothing is lost.</li>
        <li><b>30</b>: fine if your channels are mostly movies and entertainment, and easier on weak hardware, but 60 fps sports will look choppier.</li>
        <li><b>50 or 25</b>: the same choice for 50 Hz countries (Europe, UK, Australia and others). Do not use 60 or 30 there, it makes motion judder.</li></ul>
        <h4>Which size?</h4><p>1080p if you have a GPU. 720p for weak hardware or when encoding on the CPU. The bitrates match what IPTV providers send (about 3 to 6 Mbps), so quality holds without bloating the stream.</p>
        <h4>Why transcode?</h4><p>Every channel leaves coax in the same format, so a backup with a different frame rate never upsets the player, and the video plays at its real speed, except while the reserve refills: if a provider problem keeps the reserve below half for a while, video and audio play 3% slower together (pitch unchanged) until it is back to three quarters. Costs a few seconds more delay and some GPU time. Give the container a GPU (/dev/dri for Intel or AMD, the NVIDIA runtime for NVIDIA); without one it falls back to the CPU.</p>
      </div></div></section>
    <section class="card" data-tab="transcode"><div class="card-head"><div><h2>Quality limits for coax's apps</h2><p class="faint small">The most a live stream may use, sound included. A device can choose less, never more. When its connection is slow, coax lowers the quality and raises it again, up to the limit.</p></div></div><div class="card-body form-grid">
      <div class="field"><label for="sQHome">Home</label><select class="input" id="sQHome" data-quality="home">${qualityOptions(d.quality.home)}</select><span class="hint">Only devices signed in to coax's apps. Never Channels DVR or anything else at home.</span></div>
      <div class="field"><label for="sQAway">Away</label><select class="input" id="sQAway" data-quality="away">${qualityOptions(d.quality.away)}</select><span class="hint">Every live stream an app plays outside your home network, IPTV apps included. Tailscale counts as home.</span></div>
      <p class="faint small" style="grid-column:1/-1;margin:0">A limited stream is always transcoded, once for each viewer, even with Transcode off. On demand titles, Watch in the browser and channels a device plays straight from the source (DRM) are not limited here. A change reaches the streams playing now as well.</p>
    </div></section>


    ${outputsBoardHtml(d)}
    <section class="card" data-tab="outputs" data-need="admin"><div class="card-head"><div><h2>Channels DVR</h2><p class="faint small">coax's main platform: channels go to it as a custom source with Gracenote guide data. Switch it on or off in the Outputs row above.</p></div></div><div class="card-body form-grid">
      <div class="field"><label for="sDvr">DVR server URL</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sDvr" data-k="dvr" value="${esc(d.dvr)}" placeholder="http://192.168.1.50:8089"><span class="hint">Needed for Gracenote search, shared viewers and recordings. Port is usually 8089.</span></div>
    </div></section>

    <section class="card" data-tab="outputs" id="dvrAdminBackups" data-dvradmin>${dvrAdminBackupsHtml(dvrAdminBackups, dvrAdminBackupsError)}</section>
    <section class="card" data-tab="outputs" id="dvrAdminMaintenance" data-dvradmin>${dvrAdminMaintenanceHtml(dvrAdminFrames, dvrAdminFramesError, dvrAdminMissing, dvrAdminMissingError)}</section>
    <section class="card" data-tab="outputs" id="dvrAdminClients" data-dvradmin>${dvrAdminClientsHtml(dvrAdminClients, dvrAdminClientsError, dvrAdminClientQ, dvrAdminOpenCid, (c) => dvrAdminEditorCurrent(c))}</section>
    <section class="card" data-tab="outputs" id="dvrAdminTrash" data-dvradmin>${dvrAdminTrashHtml(dvrAdminTrash, dvrAdminTrashError)}</section>

    <section class="card" data-tab="outputs" id="oKodi"><div class="card-head"><div><h2>Kodi</h2><p class="faint small">The <b>pvr.coax</b> addon gives Kodi coax's lineups, channel groups, guide and live channels through the same client API as coax's own apps. Use one addon instance per lineup. At home it needs no account unless <b>Require sign-in at home</b> is on (Access); away from home it signs in with one. A channel with Widevine plays in Kodi's inputstream.adaptive: install a Widevine CDM on any device where Kodi needs one.</p></div></div>
      <div class="card-body stack" style="gap:12px"><div class="stack" id="kodiLineups" style="gap:10px"><p class="faint small">Reading lineups…</p></div></div>
    </section>

    <section class="card" data-tab="outputs" id="gPlayers"></section>

    <section class="card" data-tab="outputs"><div class="card-head"><div><h2>Plex</h2><p class="faint small">One Plex sign-in for everything coax does with Plex: guide data from Plex (the card below, any Plex account, no Plex server needed) and serving your on demand titles as its own Plex server, named Coax. Plex handles libraries of any size; Channels DVR slows down badly with tens of thousands of titles.</p></div></div>
      <div class="card-body stack" style="gap:14px">
        <div class="set-connect">
          <div class="stack" style="gap:6px;flex:none"><div class="row row-wrap" style="gap:8px"><button type="button" class="btn btn-primary" data-need="admin" data-plexconnect>${icon("link")}Connect to Plex</button><button type="button" class="btn" data-plexdisconnect data-need="admin" disabled>Disconnect</button></div><div class="small" id="plexAccount"></div><div class="small" id="plexConnect" aria-live="polite"></div></div>
          <p class="faint small set-note">A Plex sign-in page opens in a new tab. coax keeps the sign-in to read Plex's guide; Disconnect forgets it.</p>
        </div>
        ${cfg?.plex_available === false ? "" : `
        <label class="switch"><input type="checkbox" data-plx="enabled" ${d.plex.enabled ? "checked" : ""}><span class="track"></span><span>Serve on demand titles to Plex</span></label>
        <label class="switch"><input type="checkbox" data-plx="live_enabled" ${d.plex.live_enabled ? "checked" : ""}><span class="track"></span><span>Serve Live TV to Plex</span></label>
        <label class="switch"><input type="checkbox" data-plx="convert" ${d.plex.convert ? "checked" : ""}><span class="track"></span><span>Convert for apps that cannot play a title as it is</span></label>
        <label class="switch" ${d.plex.convert ? "" : "hidden"} title="Older formats like AVI and old MPEG-4 video do not play in every player, and a player that cannot read a file just shows an error. With this on, coax converts them for every Plex app, so they play everywhere. Off by default because converting takes GPU or CPU time."><input type="checkbox" data-plx="convert_old_formats" ${d.plex.convert_old_formats ? "checked" : ""}><span class="track"></span><span>Always convert old formats</span></label>
        <label class="switch" ${d.plex.convert ? "" : "hidden"}><input type="checkbox" data-plx="convert_heavy" ${d.plex.convert_heavy ? "checked" : ""}><span class="track"></span><span>Also convert 4K, HDR and Dolby Vision video</span></label>
        <p class="faint small" style="margin-top:-8px">Plex apps play titles as they are whenever they can (Apple TV, phones and most TV apps nearly always). When an app cannot (a web browser, often), coax converts the title for it, on the GPU when coax has one, else on the CPU, using one provider line like any play. Switched off, coax never converts: such an app says it cannot play the title. The second switch, off by default, is for files many players cannot read at all (an old AVI, say). It applies to every Plex app, and costs GPU or CPU time while a title converts. <strong>Never converted:</strong> H.264, HEVC (H.265, including HDR and Dolby Vision), AV1, VP9 and VVC (H.266) video in MKV, WebM, MP4, M4V, MOV, TS (M2TS) or MPG. <strong>Everything else is converted.</strong> Jellyfin and Emby make this choice themselves. Re-encoding 4K, HDR or Dolby Vision video is heavy work, so that also needs the last switch.</p>
        <div class="form-grid">
          <div class="field" data-need="admin"><label for="sPlexUrl">Identity server URL</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sPlexUrl" data-plx="identity_url" value="${esc(d.plex.identity_url)}" placeholder="http://192.168.1.50:33400"><span class="hint">The coax-plex container's admin address. coax asks it whether each Plex app may see the titles.</span></div>
          <div class="field" data-need="admin"><label for="sPlexDir">Identity folder</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sPlexDir" data-plx="identity_dir" value="${esc(d.plex.identity_dir)}" placeholder="/plex-identity"><span class="hint">Where the coax-plex container's config is mounted in coax (read-only): its certificate and server id.</span></div>
          <div class="field"><label for="sPlexPort">Port</label><input class="input mono" autocomplete="off" id="sPlexPort" data-plx="port" type="number" min="1" max="65535" value="${esc(d.plex.port)}"><span class="hint">The port Plex apps reach coax on. Must match the published port. coax tells the Plex apps this port with Base URL's host.</span></div>
        </div>
        <div class="small" id="plexStatus"><span class="faint">Checking the Plex server…</span></div>
        <p class="faint small">Watching in a web browser? Chrome, Edge and other Chromium browsers ask before app.plex.tv may reach a server on your network: in the site settings of app.plex.tv, allow Local network access. The Plex apps need nothing.</p>
        <p class="faint small">Start the coax-plex container from the compose file (it gives coax a real Plex identity and never stores or plays media), fill in the identity server URL, switch this on and save. Then press Connect to Plex above and sign in to Plex in the new tab: coax claims the server for your account, names it <b>Coax</b> and creates its two control libraries. Share the Coax server from Plex with anyone who should see the titles, then pick titles for Plex on the On demand page. Turn on <b>Serve Live TV to Plex</b> to also offer your lineups as Live TV channels (it works on its own, without the on demand switch, and needs the identity server URL below).</p>`}
      </div></section>
    <section class="card" data-tab="outputs" id="gPlex">${plexGuideHtml(plexGuide, !!d.plex_guide)}</section>

    <section class="card" data-tab="outputs"><div class="card-head"><div><h2>Jellyfin</h2><p class="faint small">coax can put your on demand titles in Jellyfin: it writes a small .strm file for each title into a shared folder and makes two Jellyfin libraries, Movies and TV Shows. Jellyfin plays them from coax. Converting a title for an app that cannot play it as it is happens in Jellyfin itself, on Jellyfin's own hardware: set it up in Jellyfin's dashboard (Playback, Transcoding).</p></div><button class="btn btn-sm" data-jflivesync>${icon("refresh")}Sync live now</button><button class="btn btn-sm" data-jfsync>${icon("refresh")}Sync now</button></div>
      <div class="card-body stack" style="gap:14px">
        <label class="switch"><input type="checkbox" data-jf="enabled" ${d.jellyfin.enabled ? "checked" : ""}><span class="track"></span><span>Send on demand titles to Jellyfin</span></label>
        <label class="switch"><input type="checkbox" data-jf="live_enabled" ${d.jellyfin.live_enabled ? "checked" : ""}><span class="track"></span><span>Serve live channels to Jellyfin</span></label>
          <p class="faint small" style="margin:-4px 0 4px">Uses the same URL and API key. Add lineups on the Lineups page; switching this off pauses live sync, the tuners stay in Jellyfin.</p>
        <div class="form-grid">
          <div class="field" data-need="admin"><label for="sJfUrl">Jellyfin URL</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sJfUrl" data-jf="url" value="${esc(d.jellyfin.url)}" placeholder="http://192.168.1.50:8096"><span class="hint">How coax reaches your Jellyfin server.</span></div>
          <div class="field" data-need="admin"><label for="sJfKey">API key</label><input class="input mono" type="password" autocomplete="new-password" spellcheck="false" id="sJfKey" data-jf="api_key" value="" placeholder="${esc(keyHint("jellyfin"))}"><span class="hint">From Jellyfin's Dashboard, API Keys. ${jfKeySaved() ? "Leave empty to keep the saved key." : ""}</span></div>
          <div class="field"><label for="sJfDir">Folder (coax)</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sJfDir" data-jf="folder" value="${esc(d.jellyfin.folder)}" placeholder="/jellyfin"><span class="hint">Where coax writes the .strm files: the shared folder as mounted in coax.</span></div>
          <div class="field"><label for="sJfDir2">Folder (Jellyfin)</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sJfDir2" data-jf="jellyfin_folder" value="${esc(d.jellyfin.jellyfin_folder)}" placeholder="/media/coax"><span class="hint">The same folder as Jellyfin's container sees it. coax only touches this folder and the libraries it made.</span></div>
        </div>
        <div class="row row-wrap" style="gap:8px"><button class="btn btn-primary btn-sm" data-jfconnect data-need="admin">${icon("link")}Connect to Jellyfin</button><button class="btn btn-sm" data-jfdisconnect data-need="admin">Disconnect</button><button class="btn btn-sm" data-jfcheck>${icon("check")}Check folder</button></div>
        <div class="small" id="jfConnect" aria-live="polite"></div>
        <div class="small" id="jfStatus"><span class="faint">Checking Jellyfin…</span></div>
      </div></section>

    <section class="card" data-tab="outputs"><div class="card-head"><div><h2>Emby</h2><p class="faint small">coax can put your on demand titles in Emby the same way: a small .strm file for each title in a shared folder, and two Emby libraries, Movies and TV Shows. Emby plays them from coax. Emby's own apps on phones and game consoles need Emby Premiere for full playback; coax does not. Converting a title for an app that cannot play it as it is happens in Emby itself, on Emby's own hardware: set it up in Emby's dashboard (Playback, Transcoding).</p></div><button class="btn btn-sm" data-emlivesync>${icon("refresh")}Sync live now</button><button class="btn btn-sm" data-emsync>${icon("refresh")}Sync now</button></div>
      <div class="card-body stack" style="gap:14px">
        <label class="switch"><input type="checkbox" data-em="enabled" ${d.emby.enabled ? "checked" : ""}><span class="track"></span><span>Send on demand titles to Emby</span></label>
        <label class="switch"><input type="checkbox" data-em="live_enabled" ${d.emby.live_enabled ? "checked" : ""}><span class="track"></span><span>Serve live channels to Emby</span></label>
          <p class="faint small" style="margin:-4px 0 4px">Uses the same URL and API key. Add lineups on the Lineups page; switching this off pauses live sync, the tuners stay in Emby.</p>
        <div class="form-grid">
          <div class="field" data-need="admin"><label for="sEmUrl">Emby URL</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sEmUrl" data-em="url" value="${esc(d.emby.url)}" placeholder="http://192.168.1.50:8096"><span class="hint">How coax reaches your Emby server.</span></div>
          <div class="field" data-need="admin"><label for="sEmKey">API key</label><input class="input mono" type="password" autocomplete="new-password" spellcheck="false" id="sEmKey" data-em="api_key" value="" placeholder="${esc(keyHint("emby"))}"><span class="hint">From Emby's Dashboard, API Keys. ${keySaved("emby") ? "Leave empty to keep the saved key." : ""}</span></div>
          <div class="field"><label for="sEmDir">Folder (coax)</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sEmDir" data-em="folder" value="${esc(d.emby.folder)}" placeholder="/emby"><span class="hint">Where coax writes the .strm files: the shared folder as mounted in coax.</span></div>
          <div class="field"><label for="sEmDir2">Folder (Emby)</label><input class="input mono" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" id="sEmDir2" data-em="emby_folder" value="${esc(d.emby.emby_folder)}" placeholder="/media/coax"><span class="hint">The same folder as Emby's container sees it. coax only touches this folder and the libraries it made.</span></div>
        </div>
        <div class="row row-wrap" style="gap:8px"><button class="btn btn-sm" data-emcheck>${icon("check")}Check folder</button></div>
        <div class="small" id="emStatus"><span class="faint">Checking Emby…</span></div>
      </div></section>

    <section class="card" data-tab="general"><div class="card-head"><div><h2>Auto-match region</h2><p class="faint small">Where you watch from, for guide matching: Auto-match only trusts Gracenote stations in these areas&#39; lineups. Add more than one if you watch channels from several countries. Backup streams come only from the groups you picked for each provider.</p></div><button class="btn btn-sm" data-radd>${icon("plus")}Add region</button></div>
      <div class="card-body stack" id="rgList" style="gap:10px">${regionsHtml()}</div></section>

    <section class="card" data-tab="guide" id="gSummary"></section>
    <section class="card" data-tab="guide" id="gSources"></section>
    <section class="card" data-tab="guide" id="gGracenote">${gracenoteHtml(d)}</section>

    <section class="card" data-tab="guide"><div class="card-head"><div><h2>Standalone XMLTV sources</h2><p class="faint small">Extra guide feeds for the per-channel XMLTV picker, besides each provider's own feed.</p></div><button class="btn btn-sm" data-addsrc>${icon("plus")}Add source</button></div>
      <div class="card-body stack" id="xsList" style="gap:10px">${xsHtml()}</div></section>

    <section class="card" data-tab="guide"><div class="card-head"><div><h2>Free Gracenote listings</h2><p class="faint small">The public listings grid that zap2it became, for the United States and Canada. A channel with a Gracenote station and no programs from another guide gets this station's next 14 days in the XMLTV coax serves to other players. No account. Channels DVR keeps using its own Gracenote guide. It is an unofficial address that the site can change or block at any time.</p></div></div>
      <div class="card-body stack" style="gap:12px"><div class="stack" id="gZapList" style="gap:8px">${zapListHtml()}</div>
        <div class="row row-wrap" style="gap:8px" id="gZapFind"><select class="input" style="width:auto" data-zapcountry aria-label="Country">${["USA", "CAN"].map((c) => `<option ${c === zapPlace.country ? "selected" : ""}>${c}</option>`).join("")}</select><input class="input mono" style="width:10em" data-zappostal aria-label="Postal code" placeholder="Postal code" autocomplete="off" spellcheck="false" value="${esc(zapPlace.postal)}"><button class="btn" data-zapfind>Find lineups</button></div>
        <div class="stack" id="gZapFound" style="gap:8px">${zapFoundHtml()}</div></div></section>

    <section class="card" data-tab="general"><div class="card-head"><div><h2>Sports schedules</h2><p class="faint small">Event groups that follow teams look up when they play. ESPN is the default source.</p></div></div><div class="card-body form-grid">
      <div class="field"><label for="sTsdb">TheSportsDB API key</label><input class="input mono" type="password" autocomplete="new-password" spellcheck="false" id="sTsdb" data-k="thesportsdb_key" value="" placeholder="${esc(cfg.thesportsdb_key ? "Saved" : "Optional")}"><span class="hint">Optional. Adds leagues ESPN does not cover and is a fallback when ESPN is down. ${cfg.thesportsdb_key ? "Type a new key to replace the saved one, or leave it empty to keep it." : ""}</span>
        ${cfg.thesportsdb_key ? tsdbClearHtml(d.thesportsdb_clear) : ""}</div>
    </div></section>

    <section class="card" data-tab="general"><div class="card-head"><div><h2>Backups</h2><p class="faint small">Copies of every setting, provider, channel and lineup, plus Smart Standby history, the bell, each channel's stream history and Plex's resume points and watched marks, kept in <code>/data/backups</code>. Restoring backs up the current state first.</p></div><button class="btn btn-sm" data-bknow>${icon("download")}Back up now</button></div>
      <div class="card-body stack" style="gap:12px">
        <div class="row row-wrap" style="gap:16px;align-items:end">
          <label class="switch"><input type="checkbox" data-bk="enabled" ${d.backups.enabled ? "checked" : ""}><span class="track"></span><span>Daily backup</span></label>
          <div class="field"><label>At</label><input class="input input-sm mono" type="time" data-bk="time" value="${esc(d.backups.time)}"></div>
          <div class="field"><label>Keep</label><input class="input input-sm mono" type="number" min="1" max="365" data-bk="keep" value="${esc(d.backups.keep)}"></div>
          <span class="faint small" id="bkTz"></span></div>
        <div class="stack" id="bkList" style="gap:8px"><span class="skel" style="height:40px"></span></div></div></section>

    <section class="card" data-tab="access"><div class="card-head"><div><h2>Accounts</h2><p class="faint small">Your home network and Tailscale do not sign in unless you say so below. Everyone else, through the Cloudflare Tunnel or any other way in, signs in with one of these accounts. What an account can do is its role. <b>Viewer</b> and <b>Recorder</b>: the Guide and Watch. <b>Manager</b>: everything except deleting, provider logins, restoring a backup, connecting other servers and this section. <b>Admin</b>: everything. Sign-ins, changes and Watch plays are listed in Logs &gt; Audit.</p></div><button type="button" class="btn btn-sm" data-acadd>${icon("plus")}Add account</button></div>
      <div class="card-body stack" style="gap:14px">
        <div class="stack" id="acList" style="gap:8px"><span class="skel" style="height:40px"></span></div>
        <div class="stack" style="gap:4px"><label class="switch"><input type="checkbox" data-signinhome ${d.signin_home ? "checked" : ""}><span class="track"></span><span>Require sign-in at home</span></label>
          <p class="faint small">Browsers, coax's own apps and the Kodi addon then sign in on your home network and Tailscale too, this browser included, so be sure you know an admin's password. Channels DVR, Plex, IPTV apps at home and every playlist, guide and stream address keep working without an account; Open in VLC does not, since VLC cannot sign in. While this is off, anyone on your home network can do everything here and use any profile without a PIN.</p></div>
        <div class="stack" style="gap:4px"><label class="switch"><input type="checkbox" data-homeadmin ${d.home_admin ? "checked" : ""}><span class="track"></span><span>Home devices without a sign-in can be admins</span></label>
          <p class="faint small">While sign-in at home is off, an app at home picks a profile without signing in, and that device then keeps working away from home too. On: it can do everything its profile can. Off: it is a Viewer, whichever profile it picks, unless it types that profile's PIN, and so is a TV linked from a browser that is not signed in. This counts for new devices; the ones under Devices keep what they have. It does not limit browsers at home.</p></div></div></section>
    <section class="card" data-tab="access"><div class="card-head"><div><h2>Devices</h2><p class="faint small">TVs, phones and computers signed in to one of coax's own apps. A device stays signed in until you revoke it, its account's password or role changes, or it is not used for 180 days. To link a TV, type the code it shows on the Link a TV page, or scan that page to do it on your phone.</p></div><a class="btn btn-sm" href="/link.html" target="_blank" rel="noopener">${icon("link")}Link a TV</a></div>
      <div class="card-body stack" id="dvList" style="gap:8px"><span class="skel" style="height:40px"></span></div></section>
    <section class="card" data-tab="access"><div class="card-head"><div><h2>Tunnel</h2><p class="faint small">Reach coax from anywhere through Cloudflare, without opening a port on your router. Everyone who comes in through the tunnel signs in with an account above.</p></div></div>
      <div class="card-body stack" id="tnBody" style="gap:14px"><span class="skel" style="height:40px"></span></div></section>

    <section class="card" data-tab="vpn"><div class="card-head"><div><h2>VPN and WARP (egress)</h2><p class="faint small">Where coax's provider traffic leaves by. Run one Gluetun container per VPN provider or location, and the WARP container, each with its own SOCKS port; coax measures every path against every provider and keeps each provider on its own best one. Nothing here starts a container: bring the sidecars up with <code>docker-compose.endpoints.yml</code> first. <code>docker-compose.vpn.yml</code> already sends everything through its own Gluetun and needs none of this.</p></div>
      <button class="btn btn-sm" data-egtest>${icon("refresh")}Test paths</button></div>
      <div class="card-body stack" style="gap:14px">
        <div class="row row-wrap" style="gap:16px;align-items:center">
          <label class="switch"><input type="checkbox" data-eg="enabled" ${d.egress.enabled ? "checked" : ""}><span class="track"></span><span>Use a VPN or WARP for provider traffic</span></label>
          <div class="field"><label>Choosing</label><select class="input input-sm" data-eg="mode"><option value="auto" ${d.egress.mode === "auto" ? "selected" : ""}>Automatic (measure and pick)</option><option value="fixed" ${d.egress.mode === "fixed" ? "selected" : ""}>Fixed (I choose per provider)</option></select></div>
          <div class="field"><label>Measure every (minutes)</label><input class="input input-sm mono" type="number" min="5" max="1440" data-eg="interval_minutes" value="${esc(d.egress.interval_minutes)}"></div>
          <div class="field"><label>Send every provider through</label><select class="input input-sm" data-eg="default_endpoint">
            <option value="" ${!d.egress.default_endpoint ? "selected" : ""}>My own choice per provider (or automatic)</option>
            <option value="direct" ${d.egress.default_endpoint === "direct" ? "selected" : ""}>Direct, no VPN</option>
            ${(d.egress.endpoints || []).map((e) => `<option value="${esc(e.id)}" ${d.egress.default_endpoint === e.id ? "selected" : ""}>${esc(e.name || e.id)}</option>`).join("")}
          </select><span class="hint">One path for everything, unless a provider is given its own below.</span></div>
        </div>
        <div class="stack" id="egList" style="gap:10px">${egHtml()}</div>
        <button class="btn btn-sm" data-egadd>${icon("plus")}Add endpoint</button>
        ${egAssignHtml()}
        <div id="egReport" class="stack" style="gap:8px"></div>
        <p class="faint small">A path is scored on five things, weighted: <b>video</b> ${Math.round(WEIGHTS.stream * 100)}% (how many times faster than real time the provider's own video segments arrive through it; under ${STREAM_MIN_RATIO}x it can never be picked), <b>consistency</b> ${Math.round(WEIGHTS.consistency * 100)}% (steady fetch times; IPTV stalls come from jitter, not from peak speed), <b>first byte</b> ${Math.round(WEIGHTS.first_byte * 100)}% (what you wait for at a tune), <b>headroom</b> ${Math.round(WEIGHTS.headroom * 100)}% (burst speed against that provider's own stream bitrate) and <b>recovery</b> ${Math.round(WEIGHTS.recovery * 100)}% (how fast the path answers after a broken request). A new pick applies to the next tune. A playing stream keeps its address until it moves to another provider's stream (a Switch, or an HLS failover), which leaves by that provider's route.</p></div></section>

  </div>
  </div>
  <div id="saveSlot"></div>`;
  showTab();
  drawRail();
  drawGuide();
  if (tab === "guide" || tab === "outputs") loadGuide();   // read only when a section that shows it is open
  if (tab === "outputs") loadDvrAdmin();   // the DVR admin reads, once; each section has its own Refresh after that
  $$("[data-stab]", root).forEach((b) => b.addEventListener("click", () => goTab(b.dataset.stab)));
  $("#sForm", root).addEventListener("click", (e) => {
    const cp = e.target.closest("[data-copy]");
    if (cp) copyText(cp.dataset.copy);
  });
  // The tab pattern: arrow keys (either axis: the menu is a column or a grid), Home and End open a section.
  $(".set-rail", root).addEventListener("keydown", (e) => {
    // Alt, Cmd or Ctrl with an arrow is the browser's own (Back, Forward).
    if (e.altKey || e.metaKey || e.ctrlKey || e.shiftKey) return;
    const ids = TABS.map(([t]) => t), i = ids.indexOf(tab);
    const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[e.key];
    const next = step ? ids[(i + step + ids.length) % ids.length] : e.key === "Home" ? ids[0] : e.key === "End" ? ids[ids.length - 1] : null;
    if (!next) return;
    e.preventDefault();      // a menu key never scrolls the page, held or not
    if (e.repeat) return;    // a held key is one press, not a run of sections (and address updates)
    goTab(next);
    $(`#sTab-${next}`, root)?.focus();
  });
  wire();
  wireExtra();
  // The menu's badges follow the form as it is edited. Added after wire() and wireExtra() on the same element, so
  // it runs after their handlers have updated the draft (listeners on one element run in the order they were added).
  for (const ev of ["input", "change", "click"]) $("#sForm", root).addEventListener(ev, () => drawRail());
  drawEgReport();      // after the markup is in place: the report container must exist before it is filled
  drawSave();
  loadPlexStatus();
  loadJellyfinStatus();
  loadEmbyStatus();
  drawConnect();
  if (jfc?.timer) clearTimeout(jfc.timer);
  jfc = null;
  drawJfConnect();
}
const badge = (ok, good, bad) => `<span class="badge ${ok ? "badge-ok" : "badge-warn"}">${esc(ok ? good : bad)}</span>`;
const fmtN = (n) => Number(n || 0).toLocaleString("en-US");
// A route this build does not have answers 404: say so, never fail the page.
const statusError = (e, what) => `<span class="faint">${e?.status === 404 ? `${what} status is not available in this build.` : `Could not read the ${what} status: ${esc(e.message)}`}</span>`;
// The health of coax's Plex server: running, certificate, connected, its libraries and the metadata progress.
async function loadPlexStatus() {
  if (!$("#plexAccount", root)) return;
  let s;
  try { s = await api.plexStatus(); }
  catch (e) { const at = $("#plexStatus", root) || $("#plexAccount", root); if (at) at.innerHTML = statusError(e, "Plex"); return; }
  if (!s || !$("#plexAccount", root)) return;
  // The one sign-in: kept by coax (account), or the Plex server's own from before sign-ins were kept.
  const signedIn = s.account === true || (s.connected ?? s.claimed) === true;
  $("#plexAccount", root).innerHTML = badge(signedIn, "Signed in to Plex", "Not signed in");
  const off = $("[data-plexdisconnect]", root);
  if (off) off.disabled = !signedIn;
  const el = $("#plexStatus", root);
  if (!el) return;
  const parts = [];
  if (s.running != null) parts.push(badge(s.running === true, s.port ? `Serving on port ${s.port}` : "Running", draft.plex.enabled ? "Not running" : "Off"));
  if (s.cert_ok != null) parts.push(badge(s.cert_ok === true, "Certificate found", "No certificate"));
  const connected = s.connected ?? s.claimed;
  if (connected != null) parts.push(badge(connected === true, "Connected to Plex", "Not connected yet"));
  // coax's own libraries carry a type; the sidecar's two control sections do not.
  const libs = Array.isArray(s.sections) ? s.sections.filter((x) => x && x.type) : [];
  // coax serves Movies and TV Shows: no count of libraries, only a warning when the control ones are missing
  if (!libs.length && connected === true && s.sections_ok === false) parts.push(badge(false, "", "Control libraries missing"));
  const m = s.metadata;
  // Plex's own details (posters, summaries, cast) are looked up title by title in the background.
  const detailsTip = "coax looks up Plex's own details (posters, summaries, cast, ratings) for every title in its Plex libraries, a few at a time. Whatever a Plex app opens is looked up first, so what you browse already has them; the rest show the provider's poster and plot until their turn.";
  const details = !(m && m.total) ? "" : m.done >= m.total
    ? `<span class="faint" title="${esc(detailsTip)}">Plex details: all ${fmtN(m.total)} titles looked up</span>`
    : `<span class="${m.running ? "" : "faint"}" title="${esc(detailsTip)}">Plex details looked up: ${fmtN(m.done)} of ${fmtN(m.total)} titles, in the background (what you open comes first)</span>`;
  const msg = s.sidecar_hint || s.message || s.reason || s.identity_error || s.cert_error || s.sections_error || s.error || "";
  const quiet = !s.sidecar_hint && s.running === true && s.cert_ok !== false && connected !== false;   // all well: no reason line
  // Where the Plex apps reach Coax: Base URL's host and the Plex port, set on the sidecar by coax itself.
  const address = s.advertised ? `<div style="margin-top:6px">Plex apps reach Coax at <span class="mono">${esc(s.advertised)}</span></div>` : "";
  const warn = s.address_warning ? `<div style="margin-top:6px;color:var(--warn)">${esc(s.address_warning)}</div>` : "";
  el.innerHTML = `<div class="row row-wrap" style="gap:6px">${parts.join("") || `<span class="faint">No status yet.</span>`}${details}</div>${address}${warn}${msg && !quiet ? `<div class="faint" style="margin-top:6px">${esc(msg)}</div>` : ""}`;
}
async function disconnectPlex(btn) {
  const ok = await confirmDialog({ title: "Disconnect from Plex?", message: "coax forgets your Plex sign-in and stops reading Plex's guide. If coax serves the Coax server, it leaves your Plex account and the Plex apps no longer show it. Nothing in your own Plex server changes.", confirm: "Disconnect", danger: true });
  if (!ok) return;
  stopConnect(); connect = null;   // no poll may finish (and re-claim) after this lands
  await busy(btn, async () => {
    try {
      const r = await api.plexDisconnect();
      stopConnect(); connect = null; drawConnect();
      toast("Disconnected from Plex", r?.message || "", "ok");
    } catch (e) { toastError("Could not disconnect from Plex", e); }
    loadPlexStatus(); loadGuide();
  });
}

// ---------- Connect to Plex ----------
// coax asks plex.tv for a sign-in code, the user signs in on app.plex.tv in a new tab, and coax polls until plex.tv
// hands over the token: coax then claims the sidecar, names it Coax and makes the control libraries. The token
// never reaches this page.
const CONNECT_EVERY = 2000, CONNECT_FOR = 5 * 60 * 1000;
let connect = null;   // {pin, until, timer, state, message, url}
function stopConnect() { if (connect?.timer) clearTimeout(connect.timer); if (connect) connect.timer = null; }
function drawConnect() {
  const el = $("#plexConnect", root), btn = $("[data-plexconnect]", root);
  if (!el) return;
  const c = connect;
  if (btn) btn.disabled = c?.state === "waiting";
  if (!c) { el.innerHTML = ""; return; }
  if (c.state === "waiting") {
    el.innerHTML = `<span class="row" style="gap:6px"><span class="spinner" aria-hidden="true"></span><span>Waiting for you to sign in to Plex${c.url ? ` (<a href="${esc(c.url)}" target="_blank" rel="noopener">open the sign-in page</a>)` : ""}…</span></span>`;
  } else if (c.state === "done") {
    el.innerHTML = `<span style="color:var(--ok)">${esc(c.message || "Signed in to Plex.")}</span>`;
  } else {
    el.innerHTML = `<span style="color:var(--bad)">${esc(c.message || "Connecting to Plex failed.")}</span>`;
  }
}
async function startConnect() {
  // The Plex server's settings matter only where coax serves one; the sign-in alone (guide data) needs none.
  const server = cfg.plex_available !== false;
  if (server && JSON.stringify(draft.plex) !== savedPlex) return toast("Save the settings first", "Connect uses the saved Plex settings.", "warn");
  if (server && cfg.plex?.enabled && !cfg.plex?.identity_url) return toast("Plex needs the identity server URL", "Fill it in and save, then connect.", "warn");
  stopConnect();
  connect = { state: "waiting", message: "", url: "", timer: null, until: Date.now() + CONNECT_FOR };
  drawConnect();   // the button is off from the first click: one sign-in at a time
  // The tab opens now, inside the click: a tab opened after the request returns is blocked as a pop-up.
  const tab = window.open("", "_blank");
  let r;
  try { r = await api.plexConnect(); }
  catch (e) {
    tab?.close();
    connect = { state: "error", message: e?.status === 404 ? "Connect is not available in this build." : `Could not start: ${e.message}` };
    drawConnect();
    return;
  }
  if (!root.isConnected) { tab?.close(); return; }
  if (tab) { try { tab.opener = null; tab.location.href = r.auth_url; } catch { /* the link below still works */ } }
  connect = { pin: r.pin_id, until: Date.now() + CONNECT_FOR, state: "waiting", url: r.auth_url, timer: null };
  drawConnect();
  pollConnect(connect);
}
function pollConnect(c) {
  c.timer = setTimeout(async () => {
    if (connect !== c || !root.isConnected) return;
    let r;
    try { r = await api.plexConnectPoll(c.pin); }
    catch (e) {
      if (connect !== c) return;
      // A failed poll is retried until the five minutes are up; a missing sign-in code is final.
      if (e?.status !== 404 && Date.now() < c.until) { pollConnect(c); return; }
      r = { state: "error", message: e?.status === 404 ? "The Plex sign-in expired. Press Connect to Plex again." : `Could not check the sign-in: ${e.message}` };
    }
    if (connect !== c) return;
    if (r.state === "waiting" && Date.now() >= c.until) r = { state: "error", message: "No sign-in within five minutes. Press Connect to Plex to try again." };
    c.state = r.state === "done" || r.state === "error" ? r.state : "waiting";
    c.message = r.message || "";
    drawConnect();
    if (c.state === "waiting") { pollConnect(c); return; }
    c.timer = null;
    if (c.state === "done") toast("Connected to Plex", c.message || "", "ok");
    loadPlexStatus(); loadGuide();   // after an error too: the sign-in is kept even when the Plex server was not set up
  }, CONNECT_EVERY);
}

// ---------- Jellyfin ----------
// The saved key is never shown: GET /api/config may send it masked or in full, and either way the field stays empty.
const keySaved = (dest) => !!cfg[dest]?.api_key;
const jfKeySaved = () => keySaved("jellyfin");
const jfSignedIn = () => !!cfg.jellyfin?.token;
// Connect: a Quick Connect code the user enters in a Jellyfin app (signed in as an administrator); coax polls until
// it is approved and keeps the token like an API key. The token never reaches this page.
let jfc = null;   // {id, code, until, timer, state, message}
let jfConnectGen = 0;   // bumped when a poll completion writes cfg: disconnect compares across its awaits
function drawJfConnect() {
  const el = $("#jfConnect", root);
  if (!el) return;
  const btn = $("[data-jfconnect]", root), off = $("[data-jfdisconnect]", root);
  if (btn) btn.disabled = jfc?.state === "waiting";
  if (off) off.hidden = !jfSignedIn();
  const c = jfc;
  if (!c) { el.innerHTML = jfSignedIn() ? `<span class="faint">Connected${cfg.jellyfin?.user ? ` as ${esc(cfg.jellyfin.user)}` : ""}.</span>` : ""; return; }
  if (c.state === "waiting") el.innerHTML = `<span class="row row-wrap" style="gap:6px"><span class="spinner" aria-hidden="true"></span><span>In a Jellyfin app signed in as an administrator, open Quick Connect and enter <b class="mono">${esc(c.code)}</b>…</span></span>`;
  else if (c.state === "done") el.innerHTML = `<span style="color:var(--ok)">${esc(c.message)}</span>`;
  else el.innerHTML = `<span style="color:var(--bad)">${esc(c.message || "Connecting to Jellyfin failed.")}</span>`;
}
async function connectJellyfin() {
  const url = fixUrl(draft.jellyfin.url);
  if (!url || !urlOk(url)) return toast("Jellyfin needs its URL", "Type its address, e.g. http://192.168.1.50:8096", "warn");
  if (jfc?.timer) clearTimeout(jfc.timer);
  let r;
  try { r = await api.jellyfinConnect(url); }
  catch (e) { jfc = { state: "error", message: `Could not start Quick Connect: ${e.message}` }; drawJfConnect(); return; }
  if (!root.isConnected) return;
  jfc = { id: r.id, code: r.code, until: Date.now() + CONNECT_FOR, state: "waiting", timer: null };
  drawJfConnect();
  pollJfConnect(jfc);
}
function pollJfConnect(c) {
  c.timer = setTimeout(async () => {
    if (jfc !== c || !root.isConnected) return;
    let r;
    try { r = await api.jellyfinConnectPoll(c.id); }
    catch (e) {
      if (jfc !== c) return;
      if (Date.now() < c.until) { pollJfConnect(c); return; }
      r = { state: "error", message: `Could not check the code: ${e.message}` };
    }
    if (jfc !== c) return;
    if (r.state === "waiting" && Date.now() >= c.until) r = { state: "error", message: "The code was not entered within five minutes. Press Connect to Jellyfin to try again." };
    c.state = r.state === "done" || r.state === "error" ? r.state : "waiting";
    c.message = r.state === "done" ? `Connected${r.user ? ` as ${r.user}` : ""}.` : r.message || "";
    if (c.state === "done") {
      // The server kept the address and token; the page only learns that a token exists.
      cfg.jellyfin = { ...(cfg.jellyfin || {}), url: fixUrl(draft.jellyfin.url), token: "********", user: r.user || "" };
      jfConnectGen++;
      invalidate("config");
      loadJellyfinStatus();
    }
    drawJfConnect();
    if (c.state === "waiting") pollJfConnect(c);
    else c.timer = null;
  }, CONNECT_EVERY);
}
async function disconnectJellyfin() {
  const tokenAtClick = cfg.jellyfin?.token || "";
  const userAtClick = cfg.jellyfin?.user || "";
  const genAtClick = jfConnectGen;
  try { await api.jellyfinDisconnect(); }
  catch (e) { toastError("Could not disconnect from Jellyfin", e); return; }
  if ((cfg.jellyfin?.user || "") !== userAtClick) {
    // A sign-in landed during the call (the poll callback already wrote cfg): the
    // server kept that newer token — mirror nothing locally.
    invalidate("config");
    drawJfConnect();
    loadJellyfinStatus();
    toast("Disconnected from Jellyfin", "A new sign-in landed meanwhile and was kept.", "ok");
    return;
  }
  // Page tokens are masked ("********"), so a sign-in landing during the logout call is
  // invisible to a token compare: re-read the server config and mirror from ITS token
  // presence (the server clears only the session it logged out).
  let fresh = null;
  try { fresh = (await api.getConfig())?.jellyfin || null; } catch { fresh = null; }
  if ((cfg.jellyfin?.user || "") !== userAtClick || jfConnectGen !== genAtClick) {
    // The poll callback landed a sign-in during the re-read: local cfg is fresher than
    // the snapshot just fetched — mirror nothing, keep the new sign-in.
    invalidate("config");
    drawJfConnect();
    loadJellyfinStatus();
    toast("Disconnected from Jellyfin", "A new sign-in landed meanwhile and was kept.", "ok");
    return;
  }
  if (fresh && fresh.token) {
    cfg.jellyfin = { ...(cfg.jellyfin || {}), ...fresh };
    invalidate("config");
    drawJfConnect();
    loadJellyfinStatus();
    toast("Disconnected from Jellyfin", "A sign-in landed meanwhile and was kept.", "ok");
    return;
  }
  if ((cfg.jellyfin?.token || "") !== tokenAtClick) {
    invalidate("config");
    drawJfConnect();
    loadJellyfinStatus();
    toast("Disconnected from Jellyfin", "A new sign-in landed meanwhile and was kept.", "ok");
    return;
  }
  if (fresh) cfg.jellyfin = { ...(cfg.jellyfin || {}), ...fresh };
  cfg.jellyfin = { ...(cfg.jellyfin || {}), token: "", user: "" };
  if (!cfg.jellyfin.api_key) {
    // The server pauses both outputs when no credential remains: mirror both here, or
    // the live switch stays on over a credential-less config and the next save blocks.
    // Draft/switches follow unless a new key is typed in the draft (that key would
    // legitimately re-enable on save) — dirty alone must not strand the switches on.
    cfg.jellyfin.enabled = false; cfg.jellyfin.live_enabled = false;
    if (!dirty || !String(draft.jellyfin?.api_key || "").trim()) {
      draft.jellyfin.enabled = false; draft.jellyfin.live_enabled = false;
      const sw = $("[data-jf='enabled']", root); if (sw) sw.checked = false;
      const lw = $("[data-jf='live_enabled']", root); if (lw) lw.checked = false;
    }
  }
  drawRail();   // the switch changed after the click's own redraw (the request was still out), so the DVR badge follows here
  drawOutputControls();   // ...and so does the Outputs board's Jellyfin tile
  invalidate("config");
  jfc = null;
  drawJfConnect();
  loadJellyfinStatus();
  toast("Disconnected from Jellyfin", cfg.jellyfin.api_key ? "coax uses the saved API key." : "Connect again or enter an API key to keep sending titles.", "ok");
}
// Jellyfin and Emby: the same status line, folder check, removal and sync (SERVER names the routes and the words).
const SERVER = { jellyfin: { name: "Jellyfin", el: "#jfStatus", remove: "data-jfremove" }, emby: { name: "Emby", el: "#emStatus", remove: "data-emremove" } };
const serverApi = (dest, what) => api[`${dest}${what}`];
const checkJellyfinFolder = () => checkFolder("jellyfin");
async function checkFolder(dest) {
  const n = SERVER[dest].name;
  if (dirty) return toast("Save the settings first", `The check uses the saved ${n} folders.`, "warn");
  let r;
  try { r = await serverApi(dest, "Check")(); }
  catch (e) { toastError("Could not check the folder", e); return; }
  toast(r.ok ? `${n} sees coax's folder` : `${n} does not see coax's folder`, r.message || "", r.ok ? "ok" : "warn");
}
function keyHint(dest) {
  const k = String(cfg[dest]?.api_key || "");
  if (!k) return "Paste the API key";
  return k.includes("*") || k.length < 8 ? "Saved" : `Saved, ends in ${k.slice(-4)}`;
}
const loadJellyfinStatus = () => loadServerStatus("jellyfin");
const loadEmbyStatus = () => loadServerStatus("emby");
async function loadServerStatus(dest) {
  const { name: n, el: sel } = SERVER[dest];
  const el = $(sel, root);
  if (!el) return;
  let s;
  try { s = await serverApi(dest, "Status")(); }
  catch (e) { if ($(sel, root)) el.innerHTML = statusError(e, n); return; }
  if (!$(sel, root) || !s) return;
  const parts = [];
  if (!s.enabled) parts.push(`<span class="badge">Off</span>`);
  else if (s.reachable != null) parts.push(badge(s.reachable === true, "Reachable", "Not reachable"));
  if (s.enabled && s.files != null) parts.push(`<span class="badge">${fmtN(s.files)} ${s.files === 1 ? "file" : "files"}</span>`);
  if (s.running) parts.push(`<span class="badge badge-info"><span class="dot pulse"></span>Syncing</span>`);
  const last = s.last_sync ? new Date(typeof s.last_sync === "number" ? s.last_sync * 1000 : s.last_sync) : null;
  const when = last && !isNaN(last) ? `<span class="faint">Last sync ${esc(last.toLocaleString())}</span>` : "";
  // Switched off and saved: offer to take coax out of the server (only its own libraries and files).
  const remove = !s.enabled && cfg[dest]?.url ? `<div style="margin-top:8px"><button class="btn btn-sm btn-danger" data-need="admin" ${SERVER[dest].remove}>${icon("trash")}Remove coax's libraries and files from ${n}</button></div>` : "";
  // Live TV summary (additive key from _media_status): counts, syncing pulse, its own error/shadow lines.
  const lv = s.live;
  const liveParts = [];
  if (lv) {
    if (lv.enabled) liveParts.push(`<span class="badge">${lv.served.length} of ${lv.lineups.length} live ${lv.lineups.length === 1 ? "lineup" : "lineups"}</span>`);
    else if (lv.lineups.length) liveParts.push(`<span class="badge">Live TV off</span>`);
    if (lv.syncing) liveParts.push(`<span class="badge badge-info"><span class="dot pulse"></span>Syncing live</span>`);
  }
  const liveError = lv?.error ? `<div style="color:var(--bad);margin-top:6px">${esc(lv.error)}</div>` : "";
  const liveShadow = lv?.shadowed ? `<div class="faint small" style="color:var(--warn);margin-top:6px">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} Another guide provider in ${esc(n)} covers all tuners and may shadow coax's guide. coax left it alone — scope or remove it in ${esc(n)}'s dashboard if programs are missing.</div>` : "";
  const liveRow = liveParts.length ? `<div class="row row-wrap" style="gap:6px;margin-top:6px">${liveParts.join("")}</div>` : "";
  el.innerHTML = `<div class="row row-wrap" style="gap:6px">${parts.join("")}${when}</div>${liveRow}${s.error ? `<div style="color:var(--bad);margin-top:6px">${esc(s.error)}</div>` : ""}${liveError}${liveShadow}${remove}`;
}
async function removeServer(dest) {
  const n = SERVER[dest].name;
  if (dirty) return toast("Save the settings first", `Removal uses the saved ${n} settings.`, "warn");
  const ok = await confirmDialog({ title: `Remove coax from ${n}?`, message: `coax deletes the ${n} libraries it made and the .strm files it wrote. Any other library in ${n}, and any other file in the folder, stays.`, confirm: "Remove", danger: true });
  if (!ok) return;
  try {
    const r = await serverApi(dest, "Remove")();
    const k = (r?.libraries || []).length;
    toast(`coax removed from ${n}`, `${k} ${k === 1 ? "library" : "libraries"} deleted${r?.folder_cleared ? ", folder emptied" : ""}.`, "ok");
  } catch (e) { toastError(`Could not remove coax from ${n}`, e); }
  loadServerStatus(dest);
}
async function syncServer(dest) {
  const n = SERVER[dest].name;
  if (dirty) return toast("Save the settings first", `Sync uses the saved ${n} settings.`, "warn");
  try { await serverApi(dest, "Sync")(); toast(`${n} sync started`, `New titles show in ${n} after its next library scan.`, "ok"); }
  catch (e) { toastError(`Could not start the ${n} sync`, e?.status === 404 ? { message: `${n} is not available in this build.` } : e); }
  setTimeout(() => loadServerStatus(dest), 1500);
}
async function syncLiveServer(dest) {
  const n = SERVER[dest].name;
  if (dirty) return toast("Save the settings first", `Live sync uses the saved ${n} settings.`, "warn");
  try { await serverApi(dest, "LiveSync")(); toast(`${n} live sync started`, ``, "ok"); }
  catch (e) { toastError(`Could not start the ${n} live sync`, e?.status === 404 ? { message: `${n} live TV is not available in this build.` } : e); }
  setTimeout(() => loadServerStatus(dest), 1500);
}
function xsHtml() {
  if (!draft.xmltv_sources.length) return `<p class="faint small">None. Provider XMLTV feeds are always available.</p>`;
  return draft.xmltv_sources.map((s, i) => `<div class="line-row xs-row" data-xi="${i}">
    <div class="field"><label>Name</label><input class="input input-sm" data-xf="name" value="${esc(s.name || "")}"></div>
    ${s.plex ? `<div class="field"><label>Plex lineup</label><div class="small mono" style="overflow-wrap:anywhere">${esc(s.plex.lineup || "")}</div></div>`
      : `<div class="field"><label>URL (gzip or plain)</label><input class="input input-sm mono" data-xf="url" value="${esc(s.url || "")}" placeholder="https://example.com/guide.xml.gz"></div>`}
    <div class="field"><label>Refresh (h)</label><input class="input input-sm mono" type="number" min="1" data-xf="refresh_hours" value="${esc(s.refresh_hours ?? 24)}"></div>
    <button class="btn btn-ghost btn-sm btn-icon btn-danger" data-rmsrc="${i}" ${s.id ? `data-need="admin"` : ""} aria-label="Remove source">${icon("trash")}</button></div>`).join("");
}
const tsdbClearHtml = (on) => `<label class="switch"><input type="checkbox" data-tsdbclear ${on ? "checked" : ""}><span class="track"></span><span>Remove the saved key</span></label>`;
const QUALITY = [["", "No limit"], ...[1080, 720, 480].map((h) => [`max_height:${h}`, `${h}p`]), ...[12, 8, 6, 4, 3, 2, 1].map((m) => [`max_kbps:${m * 1000}`, `${m} Mbps`])];
function qualityOptions(limit) {
  const [key, value] = Object.entries(limit || {})[0] || [];
  const now = key ? `${key}:${value}` : "";
  // A limit saved through the API need not be one of the choices.
  const all = QUALITY.some(([v]) => v === now) ? QUALITY : [...QUALITY, [now, key === "max_height" ? `${value}p` : `${value / 1000} Mbps`]];
  return all.map(([v, name]) => `<option value="${esc(v)}" ${v === now ? "selected" : ""}>${esc(name)}</option>`).join("");
}
function langOptions(sel) {
  const all = langs.languages || [];
  // A code saved through the API can be another form of the same language ("es", "SPA", "ger"): show its entry.
  const s = String(sel || "").toLowerCase();
  sel = all.find((l) => l.code === s || (l.aliases || []).includes(s))?.code || sel;
  const opt = (l) => `<option value="${esc(l.code)}" ${l.code === sel ? "selected" : ""}>${esc(l.name)}</option>`;
  return `<option value="" ${sel ? "" : "selected"}>Main track (the provider's default)</option>
    <optgroup label="Most spoken">${all.slice(0, langs.top).map(opt).join("")}</optgroup>
    <optgroup label="All languages, A to Z">${all.slice(langs.top).map(opt).join("")}</optgroup>`;
}
function egHtml() {
  const list = draft.egress.endpoints || [];
  if (!list.length) return `<p class="faint small">No endpoints yet. Add one for each Gluetun container (one per VPN provider or location) and one for WARP.</p>`;
  return list.map((e, i) => `
    <div class="stack" style="gap:6px;padding:10px 0;border-top:1px solid var(--line)" data-egi="${i}">
      <div class="row row-wrap" style="gap:8px;align-items:end">
        <div class="field"><label>Kind</label><select class="input input-sm" data-egf="kind">
          <option value="gluetun" ${e.kind === "gluetun" ? "selected" : ""}>Gluetun</option>
          <option value="warp" ${e.kind === "warp" ? "selected" : ""}>WARP</option>
          <option value="direct" ${e.kind === "direct" ? "selected" : ""}>Other SOCKS</option></select></div>
        <div class="field" style="flex:1;min-width:150px"><label>Name</label><input class="input input-sm" data-egf="name" value="${esc(e.name || "")}" placeholder="${e.kind === "warp" ? "WARP" : "Mullvad NL"}"></div>
        <div class="field" style="flex:1;min-width:150px"><label>SOCKS address</label><input class="input input-sm mono" data-egf="socks" value="${esc(e.socks || "")}" placeholder="127.0.0.1:1080"></div>
        <label class="switch"><input type="checkbox" data-egf="enabled" ${e.enabled !== false ? "checked" : ""}><span class="track"></span><span>On</span></label>
      </div>
      <div class="row row-wrap" style="gap:8px;align-items:end">
        <div class="field" style="flex:1;min-width:170px"><label>Control server (optional)</label><input class="input input-sm mono" data-egf="control_url" value="${esc(e.control_url || "")}" placeholder="http://gluetun-a:8000"><span class="hint">Gluetun's control server: proves the tunnel is up and shows its exit IP.</span></div>
        <div class="field" style="flex:1;min-width:130px"><label>API key</label><input class="input input-sm mono" type="password" autocomplete="off" data-egf="api_key" value="${esc(e.api_key || "")}" placeholder="X-API-Key"></div>
        <div class="field"><label>Country</label><input class="input input-sm mono" data-egf="country" value="${esc(e.country || "")}" placeholder="auto" style="width:130px"><span class="hint">ISO or name, comma-separated. Auto leaves it to Gluetun.</span></div>
        <div class="field"><label>City</label><input class="input input-sm mono" data-egf="city" value="${esc(e.city || "")}" placeholder="auto" style="width:120px"></div>
        <div class="field"><label>One server</label><input class="input input-sm mono" data-egf="servers" value="${esc(e.servers || "")}" placeholder="auto" style="width:140px"></div>
      </div>
      ${e.kind === "gluetun" ? `<div class="row row-wrap" style="gap:8px;align-items:end">
        <div class="field" style="flex:1;min-width:150px"><label>VPN provider in that container</label><input class="input input-sm mono" data-egf="vpn_provider" value="${esc(e.vpn_provider || "")}" placeholder="mullvad"><span class="hint">Only checked against the container, never sent: the provider cannot be changed from coax.</span></div>
        <button class="btn btn-sm" data-egapply="${i}">${icon("refresh")}Apply location now</button>
        <span class="faint small" id="ega${i}" aria-live="polite">${esc((egOne[e.id + ":apply"] && egOne[e.id + ":apply"].text) || "")}</span>
      </div>` : ""}
      ${e.kind === "warp" ? `<div class="row row-wrap" style="gap:8px;align-items:end">
        <div class="field" style="flex:1;min-width:200px"><label>WARP+ license key (optional)</label><input class="input input-sm mono" type="password" autocomplete="off" data-egf="license_key" value="${esc(e.license_key || "")}" placeholder="leave empty for the free WARP pool"><span class="hint">Set as WARP_LICENSE_KEY on the WARP container; delete its data folder to re-register.</span></div>
      </div>` : ""}
      <div class="row row-wrap" style="gap:8px;align-items:center">
        <button class="btn btn-sm" data-egtest1="${i}">${icon("refresh")}Test this endpoint</button>
        <button class="btn btn-sm btn-ghost" data-egdel="${i}" title="Remove">${icon("trash")}Remove</button>
        <span class="faint small" id="egr${i}" aria-live="polite">${esc((egOne[e.id] && egOne[e.id].text) || "")}</span>
      </div>
      <div class="stack" id="egx${i}" style="gap:2px">${exitHtml(egChecks[e.id])}</div>
    </div>`).join("");
}

// A place as far as it resolved: city, then the state in the US (a region elsewhere says little), then the country.
// `short` keeps the country as its code, for table headers.
const REGION_NAMES = (() => { try { return new Intl.DisplayNames(["en"], { type: "region" }); } catch { return null; } })();
function countryName(code) {
  if (!code) return "";
  if (/^[A-Z]{2}$/.test(code) && REGION_NAMES) { try { return REGION_NAMES.of(code) || code; } catch { return code; } }
  return code;
}
function isUS(loc) { return ["US", "United States"].includes(loc?.country); }
function place(loc, short = false) {
  if (!loc) return "";
  const country = short && isUS(loc) ? "US" : (short ? (loc.country || "") : countryName(loc.country));
  return [loc.city, isUS(loc) ? loc.region : null, country].filter(Boolean).join(", ");
}
function exitHtml(check) {
  if (!check) return "";
  if (check.error) return `<span class="small" style="color:var(--warn)">${esc(check.error)}</span>`;
  const x = check.exit;
  if (!x) return "";
  const where = place(x) || "location unknown";
  const lines = [`<span class="small">Leaves from <b>${esc(where)}</b>${x.ip ? ` <span class="faint mono">${esc(x.ip)}</span>` : ""}${x.org ? ` <span class="faint">${esc(x.org)}</span>` : ""}</span>`];
  if (x.warp) {
    lines.push(`<span class="faint small">Cloudflare data center <b class="mono">${esc(x.warp.colo || "?")}</b>, warp=${esc(x.warp.state || "?")}</span>`);
  }
  if (x.gluetun) {
    const g = x.gluetun;
    const asked = [].concat(g.connected_to?.countries || [], g.connected_to?.cities || [], g.connected_to?.hostnames || []).join(", ") || "auto";
    lines.push(`<span class="faint small">Gluetun: ${esc(g.status || "?")}${g.provider ? `, ${esc(g.provider)}` : ""}${g.vpn_type ? ` (${esc(g.vpn_type)})` : ""}, server choice ${esc(asked)}</span>`);
  }
  if (x.source && x.source !== "ipinfo") lines.push(`<span class="faint small">Location from ${esc(x.source)}</span>`);
  return lines.join("");
}
// Where a provider's video comes from (the CDN host its stream was fetched from, which is what a viewer's stream
// depends on), with its panel's place underneath.
function videoFromHtml(panel) {
  const cdn = panel?.cdn;
  const under = panel ? `<div class="faint small">panel: ${panelHtml(panel)}</div>` : "";
  if (!cdn) return `<span class="faint small">not sampled yet</span>${under}`;
  const tip = [cdn.host, cdn.ip, cdn.org, (cdn.hosts || []).length > 1 ? `also ${cdn.hosts.filter((h) => h !== cdn.host).join(", ")}` : ""].filter(Boolean).join(" · ");
  const where = cdn.city || cdn.country ? place(cdn, true) : "location unknown";
  const any = cdn.anycast ? ` <span class="faint small">anycast</span>` : "";
  return `<span title="${esc(tip)}" style="white-space:nowrap">${esc(where)}</span>${any}<div class="faint small mono">${esc(cdn.host || "")}</div>${under}`;
}
function panelHtml(panel) {
  if (!panel) return `<span class="faint small">-</span>`;
  if (!panel.city && !panel.country) return `<span class="faint small" title="${esc(panel.error || "")}">${esc(panel.host || "unknown")}</span>`;
  const tip = [panel.host, (panel.ips || [panel.ip]).filter(Boolean).join(", "), panel.org].filter(Boolean).join(" · ");
  const any = panel.anycast ? ` <span class="faint small" title="Anycast: the panel answers from whichever Cloudflare-style data center is nearest, so the city is only where this host is served from">anycast</span>` : "";
  return `<span title="${esc(tip)}" style="white-space:nowrap">${esc(place(panel, true))}</span>${any}`;
}

function egAssignHtml() {
  // Fixed mode without these was a dead end: the table showed the picked path but nothing could set one.
  const providers = egProviders || [];
  const endpoints = draft.egress.endpoints || [];
  if (!providers.length) return "";
  if (!endpoints.length) return `<p class="faint small">Add an endpoint above to choose a path per provider.</p>`;
  const options = (current) => [
    `<option value="" ${!current ? "selected" : ""}>Automatic</option>`,
    `<option value="direct" ${current === "direct" ? "selected" : ""}>Direct, no VPN</option>`,
    ...endpoints.map((e) => `<option value="${esc(e.id)}" ${current === e.id ? "selected" : ""}>${esc(e.name || e.id)}</option>`),
  ].join("");
  return `<div class="stack" style="gap:6px;padding-top:6px">
    <div class="faint small">Path per provider (overrides the choice above; Automatic follows the measurement).</div>
    ${providers.map((p) => `<div class="row row-wrap" style="gap:8px;align-items:center">
      <span style="min-width:140px">${esc(p.name || p.id)}</span>
      <select class="input input-sm" data-egp="${esc(p.id)}">${options((draft.egress.assignments || {})[p.id])}</select>
    </div>`).join("")}
  </div>`;
}

function egReportHtml() {
  if (!egReport) return "";
  const providers = egReport.providers || [];
  const rows = egReport.rows || [];
  if (!providers.length || !rows.length) return `<p class="faint small">${esc(egReport.note || "Nothing measured yet.")}</p>`;
  const exitOf = (id) => (id === "direct" ? egDirect : egChecks[id]?.exit) || null;
  const head = `<tr><th>Provider</th><th>Video from</th>${rows.map((r) => {
    const at = place(exitOf(r.id), true);
    return `<th>${esc(r.name)}${at ? `<div class="faint" style="text-transform:none;letter-spacing:0;font-weight:400">${esc(at)}</div>` : ""}</th>`;
  }).join("")}<th>Chosen</th></tr>`;
  const body = providers.map((p) => {
    const cells = rows.map((r) => {
      const cell = p.cells?.[r.id] || {};
      if (cell.error) return `<td class="faint small" title="${esc(cell.error)}">no answer</td>`;
      if (cell.score == null) return `<td class="faint small">-</td>`;
      const best = cell.best ? " style=\"font-weight:600\"" : "";
      const speed = cell.headroom_known === false ? "throughput not measurable" : `${cell.mbps} Mbit/s`;
      const st = cell.stream || {};
      const video = st.ratio != null
        ? `video segments ${st.ratio}x real time (slowest of ${(st.segments || []).length}) from ${st.host || "the CDN"}`
        : `video not sampled${st.error ? `: ${st.error}` : ""}`;
      // A score is the median of recent rounds, so say how many back it and what this round alone said: that is
      // the difference between a steady path and one whose numbers swing.
      const n = (cell.history || []).length;
      const spread = n > 1
        ? `, median of ${n} rounds (latest ${Number(cell.sample ?? cell.score).toFixed(3)})`
        : ", one round so far";
      const slow = cell.keeps_up === false
        ? `<div class="small" style="color:var(--warn)">video ${esc(String(st.ratio))}x: too slow</div>` : "";
      return `<td${best} title="${esc(`${video}, first byte ${cell.ttfb_ms} ms, jitter ${cell.jitter_ms} ms, ${speed}, recovery ${cell.recovery_ms} ms${spread}`)}">${cell.score.toFixed(3)}${slow}</td>`;
    }).join("");
    // The server's label already names where that provider will leave by, whatever mode produced it.
    const pick = p.chosen_label || p.chosen || "direct";
    const at = place(exitOf(p.chosen || "direct"), true);
    return `<tr><td>${esc(p.name || p.id)}</td><td>${videoFromHtml(egPanels[p.id])}</td>${cells}<td style="white-space:nowrap">${esc(pick)}${at ? `<div class="faint small">${esc(at)}</div>` : ""}</td></tr>`;
  }).join("");
  return `<div class="table-wrap"><table class="table"><thead>${head}</thead><tbody>${body}</tbody></table></div>
    <p class="faint small">Lower is better. Hover a score for the numbers behind it.</p>`;
}

function drawEgReport() {
  const box = $("#egReport", root);
  if (box) box.innerHTML = egReportHtml();
}

async function testOneEndpoint(i, btn) {
  const endpoint = draft.egress.endpoints[i];
  if (!endpoint) return;
  const label = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = "Testing...";
  try {
    const r = await api.egressTestEndpoint({ endpoint });
    const res = r.result || {};
    let text;
    if (res.error) text = res.error;
    else {
      const ip = res.public_ip ? `exit IP ${res.public_ip}` : "";
      const provs = Object.entries(res.providers || {});
      const scored = provs.filter(([, v]) => v && v.score != null);
      const failed = provs.filter(([, v]) => v && v.error);
      const best = scored.length ? `, best path ${Math.min(...scored.map(([, v]) => v.score)).toFixed(3)}` : "";
      text = `${ip || res.note || "tunnel answered"}${best}${failed.length ? `, ${failed.length} provider(s) unreachable` : ""}`;
    }
    egOne[endpoint.id] = { text };
    const slot = $(`#egr${i}`, root);
    if (slot) slot.textContent = text;
    egChecks[endpoint.id] = res.error ? { error: res.error } : { ...res, exit: res.exit };
    const where = $(`#egx${i}`, root);
    if (where) where.innerHTML = exitHtml(egChecks[endpoint.id]);
    drawEgReport();
    toast(res.error ? "Endpoint problem" : "Endpoint works", text, res.error ? "warn" : "ok");
  } catch (e) {
    const text = e?.message || "the test failed";
    egOne[endpoint.id] = { text };
    const slot = $(`#egr${i}`, root);
    if (slot) slot.textContent = text;
    toastError("Could not test the endpoint", e);
  } finally {
    btn.disabled = false; btn.innerHTML = label;
  }
}

async function applyOneLocation(i, btn) {
  const endpoint = draft.egress.endpoints[i];
  if (!endpoint) return;
  const label = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = "Applying...";
  const slot = $(`#ega${i}`, root);
  try {
    const r = await api.egressApply({ endpoint });
    const res = r.result || {};
    const loc = res.location || {};
    const wanted = [].concat(loc.countries || [], loc.cities || [], loc.hostnames || []).join(", ") || "auto";
    const text = res.status ? `${wanted}: ${res.status}` : `moved to ${wanted}`;
    if (slot) slot.textContent = text;
    egOne[endpoint.id + ":apply"] = { text };
    toast("Location applied", `${wanted}. New tunes through this endpoint use the new location.`, "ok");
    // Read back what the container reports, so a location that silently did not take is visible here.
    const check = await api.egressTestEndpoint({ endpoint });
    const confirmed = check.result || {};
    if (confirmed.connected_to) {
      const actually = [].concat(confirmed.connected_to.countries || [], confirmed.connected_to.cities || [],
        confirmed.connected_to.hostnames || []).join(", ") || "auto";
      const note = confirmed.location_matches === false
        ? `the container reports ${actually}` : `connected to ${actually}`;
      if (slot) slot.textContent = note;
      egOne[endpoint.id + ":apply"] = { text: note };
      if (confirmed.location_matches === false) toast("Location did not take", note, "warn");
    }
  } catch (e) {
    const text = e?.message || "the location change failed";
    if (slot) slot.textContent = text;
    egOne[endpoint.id + ":apply"] = { text };
    toastError("Could not change the location", e);
  } finally {
    btn.disabled = false; btn.innerHTML = label;
  }
}

async function testEgress(btn) {
  const label = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = "Measuring...";
  // The measurement runs against the SAVED config, so what comes back must not overwrite rows the user is in the
  // middle of editing: only strikes and cooldowns are taken from it, matched by id.
  const editing = dirty;
  const before = JSON.parse(JSON.stringify(draft.egress));
  try {
    const r = await api.egressTest({});
    const egress = r.egress || {};
    const health = {};
    for (const e of egress.endpoints || []) {
      health[e.id] = { strikes: e.strikes, cooldown_until: e.cooldown_until };
    }
    for (const e of draft.egress.endpoints || []) {
      if (health[e.id]) Object.assign(e, health[e.id]);
    }
    if (!editing) {
      draft.egress.assignments = JSON.parse(JSON.stringify(egress.assignments || {}));
    }
    egChecks = egress.checks || {};
    egPanels = egress.panels || {};
    egReport = shapeReport(egress);
    render();
    toast("Measured", editing
      ? "Measured the saved settings; your unsaved edits are still here. Save and test again to include them."
      : "Each provider is on its best reachable path. A playing stream keeps its address.", "ok");
  } catch (e) {
    toastError("Could not measure the paths", e);
  } finally {
    btn.disabled = false; btn.innerHTML = label;
  }
}

// The API returns scores keyed by provider and endpoint; the table wants rows of endpoints per provider.
function shapeReport(egress) {
  const endpoints = egress.endpoints || [];
  const scores = egress.scores || {};
  const assignments = egress.assignments || {};
  const ids = Object.keys(scores);
  if (!ids.length) return { rows: [], providers: [], note: egress.last_error || "Nothing measured yet." };
  // Direct is measured like every endpoint, and an endpoint is only used when it clearly beats it.
  const rows = [{ id: "direct", name: "Direct" }, ...endpoints.map((e) => ({ id: e.id, name: e.name || e.id }))];
  const providers = ids.map((pid) => {
    const cells = {};
    let best = null;
    for (const row of rows) {
      const cell = (scores[pid] || {})[row.id] || {};
      cells[row.id] = cell;
      if (cell.score != null && (best == null || cell.score < best)) best = cell.score;
    }
    for (const row of rows) if (cells[row.id] && cells[row.id].score === best) cells[row.id].best = true;
    // The effective pick, in the order the server resolves it: a per-provider choice, then the one path for
    // everything, then the automatic pick, then direct. Showing only `assignments` reported "direct" for a
    // provider that was leaving by the default endpoint or by its automatic pick.
    const chosen = assignments[pid] || egress.default_endpoint || (egress.mode !== "fixed" && (egress.automatic || {})[pid]) || "direct";
    const label = chosen === "direct" ? "Direct" : (rows.find((r) => r.id === chosen)?.name || chosen);
    const known = (egProviders || []).find((p) => p.id === pid);
    return { id: pid, name: known ? known.name : pid, cells, chosen, chosen_label: label };
  });
  return { rows, providers };
}

function wire() {
  const form = $("#sForm", root);
  form.addEventListener("input", (e) => {
    const t = e.target;
    if (t.closest("#tnBody")) return;   // the Tunnel card saves itself (PUT /api/tunnel)
    if (t.matches("[data-acrole]")) return;   // so does an account's role
    if (t.closest("[data-dvradmin]")) {   // the DVR admin reads: a search, never a setting, and never dirty
      if (t.matches("[data-dvrclientq]")) { dvrAdminClientQ = t.value; drawDvrAdminClientList(); }
      return;
    }
    if (t.closest("#gZapFind")) {       // a search, not a setting
      if (t.matches("[data-zappostal]")) zapPlace.postal = t.value; else zapPlace.country = t.value;
      return;
    }
    if (t.dataset.k) {
      draft[t.dataset.k] = t.type === "range" || t.type === "number" ? Number(t.value) : t.value;
    } else if (t.dataset.xf) {
      const i = Number(t.closest("[data-xi]").dataset.xi);
      draft.xmltv_sources[i][t.dataset.xf] = t.type === "number" ? Number(t.value) : t.value;
    } else if (t.matches("[data-tsdbclear]")) {
      draft.thesportsdb_clear = t.checked;
    } else if (t.matches("[data-plexguide]")) {
      draft.plex_guide = t.checked;
      const card = $("#gPlex", root);     // the lines under the switch follow it; the switch keeps the focus
      if (card) { card.innerHTML = plexGuideHtml(plexGuide, draft.plex_guide); $("[data-plexguide]", card)?.focus(); }
    } else if (t.matches("[data-gnguide]")) {
      draft.gracenote_guide = t.value;
      const card = $("#gGracenote", root);   // the note under the choice follows it; the choice keeps the focus
      if (card) { card.innerHTML = gracenoteHtml(draft); $("[data-gnguide]", card)?.focus(); }
    } else if (t.matches("[data-out]")) {
      setOutputOn(t.dataset.out, t.checked);
      drawOutputControls();
    } else if (t.matches("[data-signinhome]")) {
      draft.signin_home = t.checked;
    } else if (t.matches("[data-homeadmin]")) {
      draft.home_admin = t.checked;
    } else if (t.matches("[data-tcd]")) {
      draft.transcode_dolby = t.checked;
    } else if (t.matches("[data-quality]")) {
      const [key, value] = t.value.split(":");
      draft.quality[t.dataset.quality] = key ? { [key]: Number(value) } : null;
    } else if (t.matches("[data-alang]")) {
      draft.audio_language = t.value;
    } else if (t.dataset.plx) {
      const k = t.dataset.plx;
      draft.plex[k] = k === "enabled" || k === "convert" || k === "convert_heavy" || k === "convert_old_formats" ? t.checked : k === "port" ? Number(t.value) : t.value;
      if (k === "convert") for (const name of ["convert_heavy", "convert_old_formats"]) t.closest(".card").querySelector(`[data-plx="${name}"]`).closest(".switch").hidden = !t.checked;
      if (k === "enabled" || k === "live_enabled") drawOutputControls();
    } else if (t.dataset.jf) {
      draft.jellyfin[t.dataset.jf] = t.type === "checkbox" ? t.checked : t.value;
      if (t.dataset.jf === "enabled" || t.dataset.jf === "live_enabled") drawOutputControls();
    } else if (t.dataset.egf) {
      const i = Number(t.closest("[data-egi]").dataset.egi);
      const key = t.dataset.egf;
      draft.egress.endpoints[i][key] = t.type === "checkbox" ? t.checked : t.value;
      // The fields differ per kind, and the value read back above comes from this row's index, so re-render only
      // after it has been stored: a kind change then shows that kind's fields instead of the previous one's.
      if (key === "kind") { render(); markDirty(); return; }
    } else if (t.dataset.egp) {
      const pid = t.dataset.egp;
      const chosen = t.value;
      if (!draft.egress.assignments) draft.egress.assignments = {};
      if (chosen) draft.egress.assignments[pid] = chosen;
      else delete draft.egress.assignments[pid];     // Automatic: let the measurement decide
      markDirty();
    } else if (t.dataset.eg) {
      const key = t.dataset.eg;
      draft.egress[key] = t.type === "checkbox" ? t.checked : t.type === "number" ? Number(t.value) : t.value;
    } else if (t.dataset.em) {
      draft.emby[t.dataset.em] = t.type === "checkbox" ? t.checked : t.value;
      if (t.dataset.em === "enabled" || t.dataset.em === "live_enabled") drawOutputControls();
    } else if (t.name === "tc") {
      draft.transcode = t.value;
      $(".card-head .badge-accent", root).textContent = t.value;
      $("[data-hdhrwarn]", root).outerHTML = hdhrWarn(t.value);
    }
    markDirty();
  });
  form.addEventListener("keydown", (e) => {
    const dcl = e.target.closest ? e.target.closest("[data-dvrclient]") : null;
    if (dcl && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openDvrAdminClient(dcl.dataset.dvrclient); return; }
    if (e.key === "Enter" && e.target.matches("[data-zappostal]")) { e.preventDefault(); $("[data-zapfind]", root).click(); }
  });
  form.addEventListener("click", (e) => {
    const dar = e.target.closest("[data-dvradmin-refresh]");
    if (dar) {
      const what = dar.dataset.dvradminRefresh;
      if (what === "backups") loadDvrAdminBackups();
      else if (what === "maintenance") loadDvrAdminMaintenance();
      else if (what === "clients") loadDvrAdminClients();
      else if (what === "trash") loadDvrAdminTrash();
      return;
    }
    const dcl = e.target.closest("[data-dvrclient]");
    if (dcl) { openDvrAdminClient(dcl.dataset.dvrclient); return; }
    const zf = e.target.closest("[data-zapfind]");
    if (zf) { busy(zf, findZap); return; }
    const za = e.target.closest("[data-zapadd]");
    if (za) { const { type, ...l } = zapFound[Number(za.dataset.zapadd)]; draft.zap2it.push(l); drawZap(); markDirty(); return; }
    const zd = e.target.closest("[data-zapdel]");
    if (zd) { draft.zap2it.splice(Number(zd.dataset.zapdel), 1); drawZap(); markDirty(); return; }
    const pc = e.target.closest("[data-plexconnect]");
    if (pc) { if (!pc.disabled) startConnect(); return; }
    const pd = e.target.closest("[data-plexdisconnect]");
    if (pd) { disconnectPlex(pd); return; }
    const js = e.target.closest("[data-jfsync]");
    if (js) { busy(js, () => syncServer("jellyfin")); return; }
    const jls = e.target.closest("[data-jflivesync]");
    if (jls) { busy(jls, () => syncLiveServer("jellyfin")); return; }
    const es = e.target.closest("[data-emsync]");
    if (es) { busy(es, () => syncServer("emby")); return; }
    const els = e.target.closest("[data-emlivesync]");
    if (els) { busy(els, () => syncLiveServer("emby")); return; }
    const ec = e.target.closest("[data-emcheck]");
    if (ec) { busy(ec, () => checkFolder("emby")); return; }
    const er = e.target.closest("[data-emremove]");
    if (er) { busy(er, () => removeServer("emby")); return; }
    const jb = e.target.closest("[data-jfconnect], [data-jfdisconnect], [data-jfcheck]");
    if (jb) { busy(jb, jb.dataset.jfconnect != null ? connectJellyfin : jb.dataset.jfdisconnect != null ? disconnectJellyfin : checkJellyfinFolder); return; }
    const jr = e.target.closest("[data-jfremove]");
    if (jr) { busy(jr, () => removeServer("jellyfin")); return; }
    const eg = e.target.closest("[data-egadd]");
    if (eg) {
      draft.egress.endpoints.push({ id: "ep" + Date.now().toString(36), kind: "gluetun", name: "", socks: "",
        enabled: true, control_url: "", api_key: "", vpn_provider: "", country: "", city: "", servers: "",
        license_key: "", strikes: 0, cooldown_until: 0 });
      render(); markDirty(); return;
    }
    const ed = e.target.closest("[data-egdel]");
    if (ed) {
      const i = Number(ed.dataset.egdel);
      const gone = draft.egress.endpoints[i];
      draft.egress.endpoints.splice(i, 1);
      // Anything still naming the removed endpoint would fail validation on save, so drop those references here
      // rather than letting the save report an endpoint id the user can no longer see.
      const id = gone && gone.id;
      if (id) {
        const a = draft.egress.assignments || {};
        for (const pid of Object.keys(a)) if (a[pid] === id) delete a[pid];
        if (draft.egress.default_endpoint === id) draft.egress.default_endpoint = "";
      }
      render(); markDirty(); return;
    }
    const et = e.target.closest("[data-egtest]");
    if (et) { testEgress(et); return; }
    const e1 = e.target.closest("[data-egtest1]");
    if (e1) { testOneEndpoint(Number(e1.dataset.egtest1), e1); return; }
    const ea = e.target.closest("[data-egapply]");
    if (ea) { applyOneLocation(Number(ea.dataset.egapply), ea); return; }
    if (e.target.closest("[data-addsrc]")) {
      draft.xmltv_sources.push({ id: "", name: "", url: "", refresh_hours: 24 });
      $("#xsList", root).innerHTML = xsHtml(); markDirty();
      $$("#xsList [data-xf='name']", root).pop()?.focus();
    }
    const rm = e.target.closest("[data-rmsrc]");
    if (rm) { draft.xmltv_sources.splice(Number(rm.dataset.rmsrc), 1); $("#xsList", root).innerHTML = xsHtml(); markDirty(); }
  });
}
function markDirty() { if (!dirty) { dirty = true; drawSave(); } }
function drawSave() {
  $("#saveSlot", root).innerHTML = dirty ? `<div class="save-bar">${icon("info", 'style="width:18px;height:18px;color:var(--accent)"')}<span>You have unsaved changes.</span><span class="spacer"></span><button class="btn btn-ghost" data-revert>Revert</button><button class="btn btn-primary" data-save>${icon("check")}Save settings</button></div>` : "";
  if (!dirty) return;
  $("[data-revert]", root).onclick = () => mount(root);
  $("[data-save]", root).onclick = (e) => busy(e.currentTarget, save);
}
const fixUrl = (u) => String(u || "").trim().replace(/^(https?):\/*/i, "$1://").replace(/\/+$/, "");
const urlOk = (u) => !u || /^https?:\/\/[^\s/]+/.test(u);
// A guide source that cannot be saved: no http(s) address. A Plex lineup source (added in config.json) has a lineup
// in place of an address.
function sourceBad(s) {
  return !s.plex && (!s.url || !urlOk(s.url));
}
// A guide source as it is saved. A new one goes without an id: the server picks one that no removed source used.
function sourceOut(s, i) {
  const out = { id: s.id || "", name: s.name || `XMLTV ${i + 1}`, url: s.url || "", refresh_hours: Number(s.refresh_hours) || 24 };
  if (s.plex) out.plex = s.plex;
  return out;
}
// The two switches of Settings > Access, as the draft holds them.
function accessOf(cfg) {
  return { signin_home: cfg.access?.require_signin_at_home === true, home_admin: cfg.access?.home_device_admin !== false };
}
// Settings > Transcode > Quality limits, one per place.
function qualityOf(cfg) {
  return { home: cfg.quality?.home || null, away: cfg.quality?.away || null };
}

async function save() {
  const d = draft;
  d.base_url = fixUrl(d.base_url); d.dvr = fixUrl(d.dvr);
  if (!d.base_url && can("admin")) return warnAt("general", "Base URL is required", "How Channels DVR reaches coax, e.g. http://192.168.1.50:7780");
  if (!urlOk(d.base_url)) return warnAt("general", "Base URL looks wrong", "Use http://IP:PORT");
  if (!urlOk(d.dvr)) return warnAt("outputs", "DVR server URL looks wrong", "Use http://IP:8089");
  if (d.xmltv_sources.some(sourceBad)) return warnAt("guide", "Check XMLTV sources", "Every source needs an http(s) URL.");
  // A region without a postal code was dropped on save, so Auto-match trusted stations from every country.
  if (d.regions.some((r) => !String(r.postal || "").trim())) return warnAt("general", "Check the Auto-match region", "Every region needs a postal code, or remove it.");
  if (cfg?.plex_available !== false) {   // Plex is off (PLEX not set): its card is hidden and its settings are not sent
    d.plex.identity_url = fixUrl(d.plex.identity_url);
    if (!urlOk(d.plex.identity_url)) return warnAt("outputs","Plex identity server URL looks wrong", "Use http://IP:33400");
    if ((d.plex.enabled || d.plex.live_enabled) && !d.plex.identity_url) return warnAt("outputs","Plex needs the identity server URL", "The coax-plex container's address, e.g. http://192.168.1.50:33400");
    if (!(d.plex.port >= 1 && d.plex.port <= 65535) || d.plex.port === Number(d.port)) return warnAt("outputs","Check the Plex port", "A port from 1 to 65535, not coax's own port.");
  }
  const tsdbKey = String(d.thesportsdb_key || "").trim();
  const jf = d.jellyfin;
  jf.url = fixUrl(jf.url);
  jf.api_key = String(jf.api_key || "").trim();
  if (!urlOk(jf.url)) return warnAt("outputs","Jellyfin URL looks wrong", "Use http://IP:8096");
  if (jf.enabled && !jf.url) return warnAt("outputs","Jellyfin needs its URL", "Your Jellyfin server's address, e.g. http://192.168.1.50:8096");
  if (jf.enabled && !jf.api_key && !jfKeySaved() && !jfSignedIn()) return warnAt("outputs","Connect to Jellyfin first", "Press Connect to Jellyfin, or paste an API key from Jellyfin's Dashboard, API Keys.");
  if ((jf.enabled || jf.live_enabled) && (!String(jf.folder).trim().startsWith("/") || String(jf.folder).trim() === "/" || !String(jf.jellyfin_folder).trim().startsWith("/") || String(jf.jellyfin_folder).trim() === "/")) return warnAt("outputs","Check the Jellyfin folders", "Both are full paths, like /jellyfin and /media/coax.");
  if (jf.live_enabled && !jf.url) return warnAt("outputs","Jellyfin live TV needs its URL", "Your Jellyfin server's address, e.g. http://192.168.1.50:8096");
  if (jf.live_enabled && !jf.api_key && !jfKeySaved() && !jfSignedIn()) return warnAt("outputs","Connect to Jellyfin first", "Press Connect to Jellyfin, or paste an API key from Jellyfin's Dashboard, API Keys.");
  const jellyfin = { enabled: !!jf.enabled, live_enabled: !!jf.live_enabled, url: jf.url, folder: String(jf.folder).trim(), jellyfin_folder: String(jf.jellyfin_folder).trim() };
  // A new key replaces the saved one. Without one, a masked key is left out (the server keeps the stored one) and a
  // key the server sent in full goes back unchanged.
  const oldKey = String(cfg.jellyfin?.api_key || "");
  if (jf.api_key) jellyfin.api_key = jf.api_key;
  else if (oldKey && !oldKey.includes("*")) jellyfin.api_key = oldKey;
  const em = d.emby;
  em.url = fixUrl(em.url);
  em.api_key = String(em.api_key || "").trim();
  if (!urlOk(em.url)) return warnAt("outputs","Emby URL looks wrong", "Use http://IP:8096");
  if (em.enabled && !em.url) return warnAt("outputs","Emby needs its URL", "Your Emby server's address, e.g. http://192.168.1.50:8096");
  if (em.enabled && !em.api_key && !keySaved("emby")) return warnAt("outputs","Emby needs an API key", "Make one in Emby's Dashboard, API Keys, and paste it here.");
  if ((em.enabled || em.live_enabled) && (!String(em.folder).trim().startsWith("/") || String(em.folder).trim() === "/" || !String(em.emby_folder).trim().startsWith("/") || String(em.emby_folder).trim() === "/")) return warnAt("outputs","Check the Emby folders", "Both are full paths, like /emby and /media/coax.");
  if (em.live_enabled && !em.url) return warnAt("outputs","Emby live TV needs its URL", "Your Emby server's address, e.g. http://192.168.1.50:8096");
  if (em.live_enabled && !em.api_key && !keySaved("emby")) return warnAt("outputs","Emby live TV needs an API key", "Make one in Emby's Dashboard, API Keys, and paste it here.");
  const emby = { enabled: !!em.enabled, live_enabled: !!em.live_enabled, url: em.url, folder: String(em.folder).trim(), emby_folder: String(em.emby_folder).trim() };
  const oldEmbyKey = String(cfg.emby?.api_key || "");
  if (em.api_key) emby.api_key = em.api_key;
  else if (oldEmbyKey && !oldEmbyKey.includes("*")) emby.api_key = oldEmbyKey;
  const sources = d.xmltv_sources.map(sourceOut);
  // Only what was changed here: a page left open from before must not switch it back.
  const quality = {}, limits = qualityOf(cfg);
  for (const place in limits) if (JSON.stringify(d.quality[place]) !== JSON.stringify(limits[place])) quality[place] = d.quality[place];
  const access = {}, was = accessOf(cfg);
  if (d.signin_home !== was.signin_home) access.require_signin_at_home = d.signin_home;
  if (d.home_admin !== was.home_admin) access.home_device_admin = d.home_admin;
  const choices = $$("[data-quality]", root);
  for (const c of choices) c.disabled = true;   // they show the saved limits after this: one picked meanwhile would be lost
  try {
    cfg = await api.putConfig({
      server: { base_url: d.base_url.replace(/\/+$/, ""), port: d.port },
      channels_dvr: { url: d.dvr.replace(/\/+$/, ""), enabled: !!d.dvr_on },
      access,
      transcode: d.transcode,
      transcode_dolby: !!d.transcode_dolby,
      quality,
      plex_guide: { enabled: !!d.plex_guide },
      zap2it: { lineups: d.zap2it },
      audio_language: d.audio_language || "",
      xmltv_sources: sources,
      timezone: (d.timezone || "").trim(),
      gracenote: { regions: d.regions.filter((r) => r.country && String(r.postal || "").trim()), guide: d.gracenote_guide || "" },
      backups: { enabled: !!d.backups.enabled, time: d.backups.time || "03:30", keep: Number(d.backups.keep) || 14 },
      plex: { enabled: !!d.plex.enabled, live_enabled: !!d.plex.live_enabled, port: Number(d.plex.port), identity_dir: (d.plex.identity_dir || "").trim(), identity_url: d.plex.identity_url, convert: !!d.plex.convert, convert_heavy: !!d.plex.convert_heavy, convert_old_formats: !!d.plex.convert_old_formats },
      jellyfin,
      emby,
      egress: {
        enabled: !!d.egress.enabled,
        mode: d.egress.mode || "auto",
        interval_minutes: Number(d.egress.interval_minutes) || 360,
        default_endpoint: d.egress.default_endpoint || "",
        endpoints: (d.egress.endpoints || []).map((e) => ({
          id: String(e.id || "").trim(), kind: e.kind || "gluetun", name: String(e.name || "").trim(),
          socks: String(e.socks || "").trim(), enabled: e.enabled !== false,
          control_url: String(e.control_url || "").trim(), api_key: String(e.api_key || "").trim(),
          vpn_provider: String(e.vpn_provider || "").trim(), country: String(e.country || "").trim(),
          city: String(e.city || "").trim(), servers: String(e.servers || "").trim(),
          license_key: String(e.license_key || "").trim(),
          strikes: Number(e.strikes) || 0, cooldown_until: Number(e.cooldown_until) || 0,
        })),
        assignments: d.egress.assignments || {},
      },
      // A new key replaces the saved one; without one the field is left out and the server keeps the stored key.
      // An empty key (the Remove box, nothing typed) removes it.
      ...(tsdbKey ? { thesportsdb_key: tsdbKey } : d.thesportsdb_clear ? { thesportsdb_key: "" } : {}),
    });
    invalidate("config");
    reloadDvrAdminIfDestChanged();   // a DVR URL/enabled change drops the old server's admin reads
    d.xmltv_sources = JSON.parse(JSON.stringify(cfg?.xmltv_sources || []));   // new sources now have their ids
    d.quality = qualityOf(cfg);
    for (const place in d.quality) {
      const choice = $(`[data-quality="${place}"]`, root);
      if (choice) choice.innerHTML = qualityOptions(d.quality[place]);
    }
    Object.assign(d, accessOf(cfg));   // they may have been changed on another page meanwhile
    const home = $("[data-signinhome]", root), homeAdmin = $("[data-homeadmin]", root);
    if (home) home.checked = d.signin_home;
    if (homeAdmin) homeAdmin.checked = d.home_admin;
    savedPlex = JSON.stringify(d.plex);
    // The key fields empty again: a saved key is never shown back.
    d.thesportsdb_key = ""; d.thesportsdb_clear = false;
    const tclear = $("[data-tsdbclear]", root);
    if (!cfg.thesportsdb_key) tclear?.closest("label")?.remove();
    else if (tclear) tclear.checked = false;   // a new key replaced the saved one: the Remove box starts clear again
    else $("#sTsdb", root)?.closest(".field")?.insertAdjacentHTML("beforeend", tsdbClearHtml(false));   // the first key
    const tkey = $("#sTsdb", root);
    if (tkey) { tkey.value = ""; tkey.placeholder = cfg.thesportsdb_key ? "Saved" : "Optional"; }
    d.jellyfin.api_key = "";
    const key = $("#sJfKey", root);
    if (key) { key.value = ""; key.placeholder = keyHint("jellyfin"); }
    d.emby.api_key = "";
    const ekey = $("#sEmKey", root);
    if (ekey) { ekey.value = ""; ekey.placeholder = keyHint("emby"); }
    dirty = false;
    drawSave();
    loadPlexStatus();
    loadJellyfinStatus();
    loadEmbyStatus();
    drawGuide();                          // For other players shows the saved Base URL
    if (tab === "guide" || tab === "outputs") loadGuide();   // else it is read when the tab opens; outputs: the Plex guide card
    toast("Settings saved", cfg?.server?.port && cfg.server.port !== location.port * 1 && location.port ? "Restart coax for a port change to take effect." : "", "ok");
  } catch (e) { toastError("Could not save settings", e); }
  finally { for (const c of choices) c.disabled = false; }
}

// ---------- Auto-match region and backups ----------
const COUNTRIES = [
  ["USA", "United States", "10001"], ["CAN", "Canada", "M5H2N2"], ["MEX", "Mexico", "06600"], ["PRI", "Puerto Rico", "00901"],
  ["GBR", "United Kingdom", "SW1A"], ["IRL", "Ireland", "D02"], ["DEU", "Germany", "10115"], ["FRA", "France", "75001"],
  ["ESP", "Spain", "28001"], ["ITA", "Italy", "00118"], ["NLD", "Netherlands", "1012"], ["BEL", "Belgium", "1000"],
  ["CHE", "Switzerland", "8001"], ["AUT", "Austria", "1010"], ["SWE", "Sweden", "11120"], ["NOR", "Norway", "0150"],
  ["DNK", "Denmark", "1050"], ["FIN", "Finland", "00100"], ["AUS", "Australia", "2000"], ["KOR", "South Korea", "03000"],
  ["BRA", "Brazil", "01001"], ["ARG", "Argentina", "C1002"], ["CHL", "Chile", "8320000"], ["COL", "Colombia", "110111"],
  ["PER", "Peru", "15001"], ["DOM", "Dominican Republic", "10101"], ["JAM", "Jamaica", "JMAKN01"], ["PAN", "Panama", "0801"],
  ["CRI", "Costa Rica", "10101"], ["BMU", "Bermuda", "HM11"],
];
function regionsHtml() {
  if (!draft.regions.length) return `<p class="faint small">No region set: guide matching searches all of Gracenote, so stations from other countries can show up. Add your country and postal code.</p>`;
  return draft.regions.map((r, i) => `<div class="line-row region-row">
    <div class="field"><label>Country</label><select class="input input-sm" data-rc="${i}">${COUNTRIES.map(([c, n]) => `<option value="${c}" ${r.country === c ? "selected" : ""}>${esc(n)}</option>`).join("")}</select></div>
    <div class="field"><label>Postal code</label><input class="input input-sm mono" data-rp="${i}" value="${esc(r.postal || "")}" placeholder="e.g. 10001"></div>
    <button type="button" class="btn btn-ghost btn-sm btn-icon btn-danger" data-rrm="${i}" aria-label="Remove region">${icon("trash")}</button></div>`).join("");
}
async function loadBackups() {
  const el = $("#bkList", root);
  if (!el) return;
  try {
    const r = await api.backups();
    const tz = $("#bkTz", root); if (tz) tz.textContent = `Container time now: ${r.now} ${r.timezone || ""}`;
    el.innerHTML = r.backups.length ? r.backups.map((b) => `<div class="line-row bk-row">
      <div><div class="mono small">${esc(b.created)}</div><div class="faint small">${esc(b.kind)}${b.channels != null ? ` · ${b.channels} channels · ${b.providers} providers` : ""}</div></div>
      <button class="btn btn-sm" data-bkrestore="${esc(b.name)}" data-need="admin">Restore</button>
      <a class="btn btn-sm btn-ghost" data-need="admin" href="/api/backups/${encodeURIComponent(b.name)}">${icon("download")}Download</a>
      <button class="btn btn-sm btn-ghost btn-danger" data-bkdel="${esc(b.name)}" data-need="admin">${icon("trash")}</button></div>`).join("")
      : `<p class="faint small">No backups yet. Press Back up now, or wait for the daily one.</p>`;
  } catch (e) { el.innerHTML = `<p class="faint small">${esc(e.message)}</p>`; }
}
function wireExtra() {
  const form = $("#sForm", root);
  form.addEventListener("input", (e) => {
    const t = e.target;
    if (t.dataset.rc != null) {
      const i = Number(t.dataset.rc);
      draft.regions[i].country = t.value;
      const def = COUNTRIES.find((c) => c[0] === t.value);
      const p = $(`[data-rp="${i}"]`, root);
      if (def && p && !p.value) { p.value = def[2]; draft.regions[i].postal = def[2]; }
    } else if (t.dataset.rp != null) {
      draft.regions[Number(t.dataset.rp)].postal = t.value.trim();
    } else if (t.dataset.bk) {
      draft.backups[t.dataset.bk] = t.type === "checkbox" ? t.checked : t.type === "number" ? Number(t.value) : t.value;
    }
  });
  form.addEventListener("click", async (e) => {
    if (e.target.closest("[data-radd]")) { draft.regions.push({ country: "USA", postal: "" }); $("#rgList", root).innerHTML = regionsHtml(); markDirty(); return; }
    const rm = e.target.closest("[data-rrm]");
    if (rm) { draft.regions.splice(Number(rm.dataset.rrm), 1); $("#rgList", root).innerHTML = regionsHtml(); markDirty(); return; }
    const now = e.target.closest("[data-bknow]");
    if (now) {
      busy(now, async () => { try { const b = await api.backupNow(); toast("Backup saved", b.name, "ok"); loadBackups(); } catch (err) { toastError("Backup failed", err); } });
      return;
    }
    const rs = e.target.closest("[data-bkrestore]");
    if (rs) {
      const name = rs.dataset.bkrestore;
      const ok = await confirmDialog({ title: "Restore this backup?", message: `coax replaces its current settings, providers, channels and lineups with ${name}. The current state is backed up first, so you can undo this.`, confirm: "Restore", danger: true });
      if (!ok) return;
      try { await api.backupRestore(name); toast("Restored", name, "ok"); setTimeout(() => location.reload(), 700); } catch (err) { toastError("Restore failed", err); }
      return;
    }
    const del = e.target.closest("[data-bkdel]");
    if (del) {
      const ok = await confirmDialog({ title: "Delete this backup?", message: del.dataset.bkdel, confirm: "Delete", danger: true });
      if (!ok) return;
      try { await api.backupDelete(del.dataset.bkdel); loadBackups(); } catch (err) { toastError("Delete failed", err); }
    }
  });
  loadBackups();
  if (can("admin")) { loadAccounts(); loadDevices(); loadTunnel(); }
}

// ---------- Access: sign-in accounts (kept in /data/users.json, never in config or backups) ----------
const ROLES = [["viewer", "Viewer"], ["recorder", "Recorder"], ["manager", "Manager"], ["admin", "Admin"]];
const roleOptions = (role) => (ROLES.some(([id]) => id === role) ? "" : `<option value="" selected disabled>No access</option>`)
  + ROLES.map(([id, name]) => `<option value="${id}"${id === role ? " selected" : ""}>${name}</option>`).join("");
export function accountRow(u, admins) {
  const last = u.role === "admin" && admins < 2;
  return `<div class="line-row ac-row">
      <div class="ac-name">${esc(u.name)}</div>
      <select class="input input-sm" data-acrole="${esc(u.name)}" aria-label="Role of ${esc(u.name)}"${last ? ` disabled title="The only admin: make another account an admin first"` : ""}>${roleOptions(u.role)}</select>
      <button type="button" class="btn btn-sm" data-acapp="${esc(u.name)}" data-has="${u.app ? 1 : 0}">${u.app ? icon("check") : ""}App password</button>
      <button type="button" class="btn btn-sm" data-acpin="${esc(u.name)}" data-has="${u.pin ? 1 : 0}">${u.pin ? icon("check") : ""}PIN</button>
      <button type="button" class="btn btn-sm" data-acpass="${esc(u.name)}">Change password</button>
      <button type="button" class="btn btn-sm btn-ghost btn-danger" data-acdel="${esc(u.name)}" aria-label="Delete ${esc(u.name)}">${icon("trash")}</button></div>`;
}
async function loadAccounts() {
  const el = $("#acList", root);
  if (!el) return;
  try {
    const { accounts } = await api.users();
    const admins = accounts.filter((u) => u.role === "admin").length;
    el.innerHTML = accounts.length ? accounts.map((u) => accountRow(u, admins)).join("")
      : `<p class="faint small">No accounts yet, so nobody can sign in from outside your home network.</p>`;
  } catch (e) { el.innerHTML = `<p class="faint small">${esc(e.message)}</p>`; }
}

// ---------- Access: devices signed in to coax's own apps (kept in /data/devices.json) ----------
const DEVICE_KIND = { app: "App", tv: "TV", home: "Home device" };
export function deviceRow(d) {
  return `<div class="line-row dv-row"><div style="min-width:0"><div class="ac-name" title="${esc(d.name)}">${esc(d.name)}</div>
      <div class="faint small" style="overflow-wrap:anywhere">${esc(DEVICE_KIND[d.kind] || d.kind)} · ${esc(d.user)} · last used ${esc(fmtAgo(d.used))}</div></div>
      <button type="button" class="btn btn-sm btn-danger" data-dvrevoke="${esc(d.id)}" data-n="${esc(d.name)}" aria-label="Revoke ${esc(d.name)}">Revoke</button></div>`;
}
let devicesHtml = "", devicesGen = 0;
function drawDevices(devices) {
  const el = $("#dvList", root);
  const html = devices.length ? [...devices].sort((a, b) => b.used - a.used).map(deviceRow).join("") : `<p class="faint small">No devices yet.</p>`;
  if (!el || (html === devicesHtml && !$(".skel", el))) return;   // unchanged: leave the rows and the focus alone
  el.innerHTML = devicesHtml = html;
}
async function loadDevices() {
  if (!$("#dvList", root)) return;
  const gen = ++devicesGen;   // a load overtaken by a newer one never draws its older list
  try { const { devices } = await api.devices(); if (gen === devicesGen) drawDevices(devices); }
  catch (e) { if (gen !== devicesGen) return; const el = $("#dvList", root); if (el) el.innerHTML = devicesHtml = `<p class="faint small">${esc(e.message)}</p>`; }
}
// Back from the Link a TV tab: the TV is listed once it has asked for its token, up to 3 seconds after the approval.
document.addEventListener("visibilitychange", () => {
  if (document.hidden || !root?.isConnected || !can("admin")) return;
  loadDevices();
  setTimeout(() => { if (root.isConnected) loadDevices(); }, 4000);
});

async function addAccount(btn) {
  let accounts;
  try { ({ accounts } = await busy(btn, () => api.users())); } catch (e) { toastError("Could not read the accounts", e); return; }
  accountDialog(null, !accounts.length);
}

function accountDialog(name, first) {   // first: the first account is an admin, nobody else could manage coax from outside
  const m = openModal({
    title: name ? `New password for ${name}` : "Add account",
    body: `<form class="stack" style="gap:14px" id="acForm" novalidate>
      ${name ? "" : `<div class="field"><label for="acName">User name</label><input class="input" id="acName" autocomplete="off" autocapitalize="none" spellcheck="false" maxlength="64"></div>`}
      <div class="field"><label for="acPass">Password</label><input class="input" id="acPass" type="password" autocomplete="new-password"><span class="hint">At least 8 characters.</span></div>
      <div class="field"><label for="acPass2">Password again</label><input class="input" id="acPass2" type="password" autocomplete="new-password"></div>
      ${name ? "" : `<div class="field"><label for="acRole">Role</label><select class="input" id="acRole"${first ? " disabled" : ""}>${roleOptions(first ? "admin" : "viewer")}</select>${first ? `<span class="hint">The first account is an admin.</span>` : ""}</div>`}
      <p class="login-error" id="acErr" role="alert" hidden></p></form>`,
    foot: `<button type="button" class="btn" data-close>Cancel</button><button type="button" class="btn btn-primary" data-acsave>${name ? "Save" : "Add"}</button>`,
  });
  const err = (t) => { const e = $("#acErr", m.el); e.textContent = t; e.hidden = !t; };
  const save = async () => {
    const pass = $("#acPass", m.el).value, again = $("#acPass2", m.el).value;
    if (pass !== again) return err("The two passwords differ.");
    if (pass.length < 8) return err("Passwords need at least 8 characters.");
    try {
      if (name) await api.setUserPassword(name, pass);
      else await api.addUser($("#acName", m.el).value.trim(), pass, $("#acRole", m.el).value);
      m.close();
      toast(name ? "Password changed" : "Account added", name ? `${name} is signed out everywhere.` : "", "ok");
      loadAccounts();
      if (name) loadDevices();   // its devices are signed out too
      else tunnelAccounts();   // the first account unlocks the tunnel
    } catch (e) { err(e.message); }
  };
  $("[data-acsave]", m.el).addEventListener("click", save);
  $("#acForm", m.el).addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); save(); } });
}

// A profile's PIN: asked for when a device picks this profile. It never signs in to coax.
function pinDialog(name, has) {
  const m = openModal({
    title: `PIN for ${name}`,
    body: `<form class="stack" style="gap:14px" id="pinForm" novalidate>
      <p class="faint small">coax's own apps ask for it before a device switches to ${esc(name)}. A device opened with it can do everything ${esc(name)} can, whatever it was linked for. It never signs in to coax.</p>
      <div class="field"><label for="pinNew">${has ? "New PIN" : "PIN"}</label><input class="input" id="pinNew" type="password" inputmode="numeric" autocomplete="off" maxlength="8"><span class="hint">4 to 8 digits, at least 6 for a manager or an admin.</span></div>
      <p class="login-error" id="pinErr" role="alert" hidden></p></form>`,
    foot: `<button type="button" class="btn" data-close>Cancel</button>${has ? `<button type="button" class="btn btn-danger" data-pinclear>Remove</button>` : ""}<button type="button" class="btn btn-primary" data-pinsave>Save</button>`,
  });
  const err = (t) => { const e = $("#pinErr", m.el); e.textContent = t; e.hidden = !t; };
  const send = async (btn, call, done) => {
    try { await busy(btn, call); m.close(); toast(done, "", "ok"); loadAccounts(); } catch (e) { err(e.message); }
  };
  const save = () => {
    const pin = $("#pinNew", m.el).value;
    if (!/^[0-9]{4,8}$/.test(pin)) return err("A PIN needs 4 to 8 digits.");
    send($("[data-pinsave]", m.el), () => api.setUserPin(name, pin), "PIN saved");
  };
  $("[data-pinsave]", m.el).addEventListener("click", save);
  $("[data-pinclear]", m.el)?.addEventListener("click", (e) => send(e.currentTarget, () => api.clearUserPin(name), "PIN removed"));
  $("#pinForm", m.el).addEventListener("submit", (e) => { e.preventDefault(); save(); });
}

// An app password: for IPTV apps (Xtream Codes) away from home. Shown once, when made.
function appPasswordDialog(name, has) {
  const intro = `<p class="faint small">For IPTV apps such as TiviMate away from home, through the Cloudflare Tunnel: they log in to coax as an Xtream Codes server with the user name ${esc(name)} and this password. It plays channels and reads the guide; it never signs in to coax. On your home network any login works.</p>`;
  const m = openModal({
    title: `App password for ${name}`,
    body: `<div class="stack" style="gap:12px" id="apBody">${intro}<p class="small">${has ? `${esc(name)} has an app password. A new one stops the old one in every app.` : "No app password yet."}</p></div>`,
    foot: `<button type="button" class="btn" data-close>Close</button>${has ? `<button type="button" class="btn btn-danger" data-aprevoke>Revoke</button>` : ""}<button type="button" class="btn btn-primary" data-apnew>${has ? "Make a new one" : "Make one"}</button>`,
  });
  m.el.addEventListener("click", async (e) => {
    const cp = e.target.closest("[data-copy]");
    if (cp) return copyText(cp.dataset.copy);
    if (e.target.closest("[data-aprevoke]")) {
      try { await api.revokeAppPassword(name); m.close(); toast("App password revoked", "Apps using it can no longer log in or start a channel; one already playing stops when it is closed.", "ok"); loadAccounts(); }
      catch (err) { toastError("Revoke failed", err); }
      return;
    }
    const make = e.target.closest("[data-apnew]");
    if (!make) return;
    try {
      const { password } = await busy(make, () => api.newAppPassword(name));
      const server = await api.tunnel().then((d) => d.url || "").catch(() => "");
      const field = (tag, value, label) => `<div class="copy-field"><span class="tag">${tag}</span><code title="${esc(value)}">${esc(value)}</code><button class="btn btn-ghost btn-sm btn-icon" data-copy="${esc(value)}" aria-label="Copy ${label}">${icon("copy")}</button></div>`;
      $("#apBody", m.el).innerHTML = `${intro}${server ? field("SERVER", server, "server address") : `<p class="faint small">Server: the tunnel's address, once the Cloudflare Tunnel is connected.</p>`}${field("USER", name, "user name")}${field("PASSWORD", password, "app password")}<p class="small"><strong>Copy it now:</strong> coax does not show it again.</p>`;
      make.remove();
      $("[data-aprevoke]", m.el)?.remove();
      loadAccounts();
    } catch (err) { toastError("Could not make an app password", err); }
  });
}

// ---------- Access: the built-in Cloudflare Tunnel (config key tunnel, saved with PUT /api/tunnel) ----------
let tunnelTimer = null;
const TN_STATE = { connected: ["badge-ok", "Connected"], starting: ["badge-info", "Starting"], restarting: ["badge-warn", "Restarting"],
  error: ["badge-bad", "Error"], "not connected": ["badge-warn", "Not connected"], off: ["", "Off"] };

export function tunnelStatus(d) {
  const [cls, label] = TN_STATE[d.state] || ["", d.state];
  const url = d.url ? ` <a href="${esc(d.url)}" target="_blank" rel="noopener" class="tn-url">${esc(d.url)}</a>` : "";
  const why = d.error ? `<p class="faint small">${esc(d.error)}</p>` : "";
  return `<div class="tn-status"><span class="badge ${cls}"><span class="dot"></span>${esc(label)}</span>${url}</div>${why}`;
}

export function tunnelForm(d, mode = d.mode) {
  const opt = (v, text) => `<option value="${v}" ${mode === v ? "selected" : ""}>${text}</option>`;
  const free = mode === "free" ? `<p class="faint small">A random trycloudflare.com address that changes every time coax or the tunnel restarts. Cloudflare offers it for testing, with no uptime promise.</p>` : "";
  const account = mode === "account" ? `
    <div class="field"><label for="tnToken">Cloudflare API token</label><input class="input" id="tnToken" type="password" autocomplete="off" spellcheck="false" value="${esc(d.api_token || "")}"><span class="hint">My Profile &gt; API Tokens in the Cloudflare dashboard, with Account &gt; Cloudflare Tunnel &gt; Edit, Zone &gt; Zone &gt; Read and Zone &gt; DNS &gt; Edit.</span></div>
    <div class="field"><label for="tnHost">Hostname</label><input class="input" id="tnHost" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="coax.example.com" value="${esc(d.hostname || "")}"></div>` : "";
  const noAccounts = !d.accounts && mode !== "off" ? `<p class="faint small">Add an account above first.</p>` : "";
  return `<div class="field"><label for="tnMode">Tunnel</label><select class="input" id="tnMode">${opt("off", "Off")}${opt("free", "Free (random address)")}${opt("account", "Your Cloudflare account")}</select></div>
    ${free}${account}${noAccounts}
    <div class="row" style="gap:8px;flex-wrap:wrap"><button type="button" class="btn btn-primary btn-sm" data-tnsave ${!d.accounts && mode !== "off" ? "disabled" : ""}>Save</button>${mode === "account" ? `
      <button type="button" class="btn btn-sm" data-tntest>Test</button><button type="button" class="btn btn-sm" data-tnconnect ${d.accounts ? "" : "disabled"}>Connect</button>` : ""}</div>
    <div id="tnResult" class="faint small" role="status"></div>
    <div id="tnStatus">${tunnelStatus(d)}</div>`;
}

export function tunnelResult(r) {   // what Test or Connect found, in a sentence; a record to add by hand in full
  const rec = r.record && r.dns !== "created" && r.dns !== "exists"
    ? `<div class="mono small" style="overflow-wrap:anywhere">CNAME ${esc(r.record.name)} &rarr; ${esc(r.record.content)} (proxied)</div>` : "";
  return `<p>${esc(r.message || "")}</p>${rec}`;
}

// An account was added or deleted: redraw with the new lock state but the mode and values typed meanwhile.
export function tunnelRefresh(el, d) {
  const val = (id) => $(id, el)?.value;
  const mode = val("#tnMode") || d.mode;
  const typed = { api_token: val("#tnToken") ?? d.api_token, hostname: val("#tnHost") ?? d.hostname };
  el.innerHTML = tunnelForm({ ...d, ...typed }, mode);
}

async function tunnelAccounts() {
  const el = $("#tnBody", root);
  if (!el) return;
  try {
    const d = await api.tunnel();
    el.dataset.saved = JSON.stringify(d);
    tunnelRefresh(el, d);
  } catch { /* the next visit shows it */ }
}

async function loadTunnel() {
  const el = $("#tnBody", root);
  if (!el) return;
  try {
    const d = await api.tunnel();
    el.innerHTML = tunnelForm(d);
    el.dataset.saved = JSON.stringify(d);
    watchTunnel(d);
  } catch (e) { el.innerHTML = `<p class="faint small">${esc(e.message)}</p>`; }
}

function watchTunnel(d) {   // refresh only the status line: often while it starts, now and then while it runs
  clearTimeout(tunnelTimer);
  const wait = ["starting", "restarting"].includes(d.state) ? 2000 : d.state === "connected" ? 15000 : 0;
  if (!wait) return;
  tunnelTimer = setTimeout(async () => {
    const el = $("#tnStatus", root);
    if (!el || !root.isConnected) return;
    try { const n = await api.tunnel(); el.innerHTML = tunnelStatus(n); watchTunnel(n); } catch { /* next load shows it */ }
  }, wait);
}

document.addEventListener("change", async (e) => {
  if (!root || !root.isConnected || !e.target.matches("[data-acrole]")) return;
  const name = e.target.dataset.acrole;
  e.target.disabled = true;
  try { await api.setUserRole(name, e.target.value); toast("Role changed", `${name} is signed out everywhere.`, "ok"); }
  catch (err) { toastError("Could not change the role", err); }
  loadAccounts();
  loadDevices();   // its devices are signed out too
});

document.addEventListener("change", (e) => {
  if (!root || !root.isConnected || e.target.id !== "tnMode") return;
  const el = $("#tnBody", root);
  el.innerHTML = tunnelForm(JSON.parse(el.dataset.saved || "{}"), e.target.value);
});

document.addEventListener("click", async (e) => {
  if (!root || !root.isConnected) return;
  const c = e.target.closest("[data-tntest], [data-tnconnect]");
  if (c && root.contains(c)) {
    const body = { api_token: $("#tnToken", root).value, hostname: $("#tnHost", root).value.trim() };
    const out = $("#tnResult", root);
    try {
      if (c.dataset.tntest != null) { out.innerHTML = tunnelResult(await busy(c, () => api.testTunnel(body))); return; }
      const r = await busy(c, () => api.connectTunnel(body));
      await loadTunnel();
      $("#tnResult", root).innerHTML = tunnelResult(r);
    } catch (err) { out.innerHTML = `<p>${esc(err.message)}</p>`; }
    return;
  }
  const s = e.target.closest("[data-tnsave]");
  if (s && root.contains(s)) {
    const body = { mode: $("#tnMode", root).value };
    if ($("#tnToken", root)) body.api_token = $("#tnToken", root).value;
    if ($("#tnHost", root)) body.hostname = $("#tnHost", root).value.trim();
    try { await busy(s, () => api.saveTunnel(body)); toast("Tunnel saved", "", "ok"); loadTunnel(); } catch (err) { toastError("Save failed", err); }
    return;
  }
  const t = e.target.closest("[data-acadd], [data-acpass], [data-acdel], [data-acapp], [data-acpin], [data-dvrevoke]");
  if (!t || !root.contains(t)) return;
  if (t.dataset.acpin != null) return pinDialog(t.dataset.acpin, t.dataset.has === "1");
  if (t.dataset.dvrevoke != null) {
    const ok = await confirmDialog({ title: `Revoke ${t.dataset.n}?`, message: "It is signed out and has to be linked or signed in again. Something it is playing may go on until it is stopped.", confirm: "Revoke", danger: true });
    if (!ok) return;
    try { const { devices } = await busy(t, () => api.revokeDevice(t.dataset.dvrevoke)); devicesGen++; drawDevices(devices); toast("Device revoked", t.dataset.n, "ok"); }
    catch (err) { toastError("Revoke failed", err); loadDevices(); }
    return;
  }
  if (t.dataset.acapp != null) return appPasswordDialog(t.dataset.acapp, t.dataset.has === "1");
  if (t.dataset.acdel != null) {
    const name = t.dataset.acdel;
    const ok = await confirmDialog({ title: `Delete ${name}?`, message: `${name} is signed out everywhere and can no longer sign in.${$(".ac-row ~ .ac-row", root) ? "" : " It is the last account: nobody can sign in then, and your home network needs no sign-in."}`, confirm: "Delete", danger: true });
    if (!ok) return;
    try { await api.deleteUser(name); loadAccounts(); loadDevices(); tunnelAccounts(); } catch (err) { toastError("Delete failed", err); }
    return;
  }
  if (t.dataset.acpass != null) return accountDialog(t.dataset.acpass);
  addAccount(t);
});

// Transcoding off: Channels DVR plays an HDHomeRun channel straight from the tuner, so it has no failover to backups.
function hdhrWarn(transcode) {
  const show = hasHdhr && transcode === "off";
  return `<p class="small" data-hdhrwarn style="color:var(--warn);margin:0 0 12px;${show ? "" : "display:none"}">With transcoding off, HDHomeRun channels play straight from the tuner in Channels DVR, not through coax, so they never fail over to a backup when the tuner is busy or loses the signal. HDHomeRun sends interlaced MPEG-2: turn this off only on hardware too weak to transcode it.</p>`;
}
