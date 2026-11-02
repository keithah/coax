// On demand: the Channels page for movies and TV shows. Groups on the left (with Add all for each destination:
// Channels DVR, coax's Plex server, Jellyfin and Emby), the Catalog of every title in the groups made available on the
// Providers page, and the Content: everything that is or will be in one of them. Each change has a destination (the
// boxes next to Add); a title can go to several. Plex, Jellyfin and Emby show only once they are switched on in Settings.
// Hand-picks and removals are kept on the server as you work (like the Channels page's unsaved suggestions), so a
// reload, another device or a restart never loses them; nothing reaches any destination until Save.
import { api } from "../api.js";
import { newDraft, keepOnServer } from "../autosave.js";
import { isRowClick, keepShiftClickFromSelectingText, rangeKeys, keyToggle, setPageBox, SELECT_ALL_LABEL } from "../selection.js";
import { $, esc, icon, toast, toastError, openModal, confirmDialog, emptyState, debounce, busy, switchHtml, checkHtml, fmtInt, fmtAgo } from "../ui.js";

const PER_PAGE = 100;
const KINDS = { movies: "Movies", series: "TV Shows" };
const DESTS = ["channels", "plex", "jellyfin", "emby"];
const DEST_NAME = { channels: "Channels DVR", plex: "Plex", jellyfin: "Jellyfin", emby: "Emby" };
const DEST_SHORT = { channels: "Channels", plex: "Plex", jellyfin: "Jellyfin", emby: "Emby" };
const DEST_LETTER = { channels: "C", plex: "P", jellyfin: "J", emby: "E" };
// Where each destination's unsaved changes live: on the page (S) and in the server's draft.
const FIELD = { channels: "pending", plex: "plexPending", jellyfin: "jellyfinPending", emby: "embyPending" };
const DRAFT_KEY = { channels: "pending", plex: "plex", jellyfin: "jellyfin", emby: "emby" };
// Plex exists only when coax runs with PLEX=1; without it, no text on this page mentions Plex.
const plexAvailable = () => S?.frame?.plex?.available === true;
// The destinations made for big libraries (Plex only when coax runs with it), as words: "Plex, Jellyfin or Emby".
const bigDests = () => (plexAvailable() ? ["plex", "jellyfin", "emby"] : ["jellyfin", "emby"]);
const listWords = (ds, join) => { const n = ds.map((d) => DEST_NAME[d]); return n.length > 1 ? `${n.slice(0, -1).join(", ")} ${join} ${n[n.length - 1]}` : n[0] || ""; };
const bigHome = () => listWords(bigDests(), "or");
const DEST_HELP = {
  get channels() { return `Plays in Channels DVR. Channels DVR gets slow and unstable with a lot of titles (tens of thousands can freeze it). For big groups, use ${bigHome()}.`; },
  plex: "Plays in the Plex apps from the Coax server. Set it up in Settings, Plex.",
  jellyfin: "Plays in the Jellyfin apps from coax's own Jellyfin libraries. Set it up in Settings, Jellyfin.",
  emby: "Plays in the Emby apps from coax's own Emby libraries. Set it up in Settings, Emby.",
};
// Channels DVR walks its whole library on every movie request: past this many titles going there at once, warn.
const LARGE = 5000;
const largeText = () => `Warning: adding a lot of titles to Channels DVR makes it slow and unstable, and tens of thousands can freeze it. For big groups, use ${bigHome()} instead.`;

let S;      // page state
let root;
let draft = newDraft();   // the server's copy of the unsaved changes (autosave.js)
let poll;

function freshState() {
  return {
    frame: null, loading: true, error: null,
    kind: "", provider: "", q: "",
    group: null,        // {name, kind, provider}: one group of one provider
    cat: pane("all"), con: pane("all"),
    pending: {},        // Channels DVR: provider id -> {key: "add" | "remove"}
    plexPending: {},    // Plex: the same
    jellyfinPending: {},   // Jellyfin: the same
    embyPending: {},    // Emby: the same
    dests: null,        // {channels, plex, jellyfin, emby}: where Add and Remove act (the boxes next to Add), set once the frame loads
    linked: {},         // {plex, jellyfin, emby}: false when switched on but not connected or not reachable (links to Settings)
    notes: [],
    busy: "",           // "save" or an Add all switch's key while its request runs: changes wait
    draftError: false,  // the unsaved changes could not be read: changes wait until they are
  };
}
function pane(filter = "") {
  return { offset: 0, total: 0, items: [], loading: false, error: null, selected: new Map(), last: null, filter, seq: 0,
           top: false };
}

export async function mount(el) {
  root = el;
  S = freshState();
  draft = newDraft();
  try { const k = localStorage.getItem("coax.ondemand.kind"); if (k === "movies" || k === "series") S.kind = k; } catch {}
  const st = S;
  render();
  watchBar();
  await loadFrame();
  if (S !== st) return;
  await loadDraft();
  if (S !== st) return;
  render();
  loadBoth();
  loadLinks();
  poll = setInterval(refreshFrame, 15000);
}
export function unmount() { clearInterval(poll); barWatch?.disconnect(); barWatch = null; S = null; }
// The sticky panes sit below the save bar: follow its height when it wraps (a resize, a longer note).
let barWatch = null;
function watchBar() {
  barWatch?.disconnect();
  if (typeof ResizeObserver !== "function") return;
  barWatch = new ResizeObserver(() => { const el = $("#odDraft", root); if (el && S) barHeight(el); });
  const el = $("#odDraft", root);
  if (el) barWatch.observe(el);
}

// ---------- Server data ----------
async function loadFrame() {
  try { S.frame = await api.ondemand(); S.error = null; }
  catch (e) { if (S) S.error = e.message; }
  if (!S) return;
  S.loading = false;
  if (!S.dests && S.frame) S.dests = loadDests();
}
// Destinations offered on this page: Channels DVR (unless coax runs with CHANNELS_DVR=0), Plex, Jellyfin and Emby
// once switched on in Settings.
const enabled = (d) => (d === "channels" ? S.frame?.channels?.enabled !== false : S.frame?.[d]?.enabled === true);
const channelsOn = () => enabled("channels");
const shown = () => DESTS.filter(enabled);
// The last choice of destinations (of the ones shown), else Plex when coax's Plex server is on, else Channels DVR.
function loadDests() {
  try {
    const d = JSON.parse(localStorage.getItem("coax.ondemand.dests") || "null");
    if (d && shown().some((x) => d[x])) return Object.fromEntries(DESTS.map((x) => [x, !!d[x]]));
  } catch {}
  const first = shown().find((d) => d !== "channels");
  return { channels: channelsOn() && !enabled("plex"), plex: enabled("plex") || (!channelsOn() && first === "plex"),
           jellyfin: !channelsOn() && !enabled("plex") && first === "jellyfin", emby: !channelsOn() && first === "emby" };
}
function setDest(dest, on) {
  S.dests = { ...S.dests, [dest]: on };
  try { localStorage.setItem("coax.ondemand.dests", JSON.stringify(S.dests)); } catch {}
}
// With Channels DVR alone there are no boxes: everything goes there.
const dests = () => (shown().length < 2 ? shown() : shown().filter((d) => S.dests?.[d]));
// Is Plex connected, are Jellyfin and Emby reachable? Asked once per visit; a build without the route leaves it unknown.
async function loadLinks() {
  const st = S;
  const ask = async (d, call, ok) => {
    if (!enabled(d)) return;
    try { const s = await call(); if (S === st) S.linked = { ...S.linked, [d]: ok(s) }; } catch { /* unknown: no link */ }
  };
  await Promise.all([
    ask("plex", api.plexStatus, (s) => (s.connected ?? s.claimed) !== false && s.running !== false),
    ask("jellyfin", api.jellyfinStatus, (s) => s.reachable !== false),
    ask("emby", api.embyStatus, (s) => s.reachable !== false),
  ]);
  if (S !== st) return;
  drawStatus();
  drawPane("cat"); drawPane("con");
}
// The library moves on its own (imports, matches): keep the status line and the tags current.
async function refreshFrame() {
  if (!S || document.hidden) return;
  const before = inChannelsTotal(), had = shown().join();
  const st = S;
  try { const f = await api.ondemand(); if (S !== st) return; S.frame = f; } catch { return; }
  // Plex, Jellyfin or Emby switched on or off in Settings meanwhile: the boxes, switches and filters change.
  if (shown().join() !== had) {
    if (S.cat.filter.startsWith("in_") && !shown().includes(S.cat.filter.slice(3))) S.cat.filter = "all";
    clearSelections(); render(); loadBoth(); loadLinks(); return;
  }
  drawStatus();
  drawGroups();   // keeps its scroll and focus
  if (inChannelsTotal() !== before) { loadPane("cat", true); loadPane("con", true); }
}
const inChannelsTotal = () => (S.frame?.providers || []).reduce((n, p) => n + Object.values(p.groups).flat().reduce((m, g) => m + (g.in_channels || 0), 0), 0);

async function loadDraft() {
  let d;
  const st = S;
  try { d = await api.ondemandDraft(); }
  catch (e) {
    if (S !== st) return;
    // Without the server's copy a change could not be kept: wait for it, and say so.
    if (!S.draftError) toastError("Could not load the unsaved changes; retrying", e);
    S.draftError = true;
    drawDraft();
    setTimeout(async () => { if (S === st && !draft.loaded) { await loadDraft(); if (S === st && draft.loaded) { drawDraft(); loadBoth(); } } }, 5000);
    return;
  }
  if (S !== st) return;
  S.draftError = false;
  for (const dest of DESTS) S[FIELD[dest]] = d[DRAFT_KEY[dest]] || {};
  S.notes = d.notes || [];
  draft = newDraft({ loaded: true, rev: d.rev || 0, sent: draftText(), duplicates: d.duplicates || 0 });
  if (S.notes.length) toast("Unsaved changes updated", S.notes.join(" "), "info", 9000);
}
// Every destination's changes as one body (and one text): autosave.js sends them together and compares by text.
const draftBody = () => Object.fromEntries(DESTS.map((d) => [DRAFT_KEY[d], S[FIELD[d]]]));
const draftText = () => JSON.stringify(draftBody());
function saveDraft() {
  if (!S || !draft.loaded) return;
  const st = S, d = draft, body = draftBody();
  keepOnServer(d, draftText(), {
    what: "unsaved changes",
    send: (rev) => api.saveOndemandDraft({ rev, ...body }),
    alive: () => S === st,
    current: () => d === draft,
    retry: saveDraft,
    saved: (r) => { if (d.duplicates !== r.duplicates) { d.duplicates = r.duplicates; drawDraft(); } },
    conflict: async () => {   // newer work from another window: take the server's copy
      await loadDraft();
      if (S !== st || d === draft) return d !== draft;   // could not take it: autosave.js tries again later
      toast("Unsaved changes updated", "They were changed in another window; showing the latest.", "info");
      clearSelections();
      render(); loadBoth();
      return true;
    },
  });
}

function params(which) {
  const p = S[which], g = S.group;
  return { view: which === "cat" ? "catalog" : "content", kind: S.kind || g?.kind || "",
           provider: S.provider || g?.provider || "", group: g?.name || "",
           q: S.q.trim(), filter: p.filter === "all" ? "" : p.filter, offset: p.offset, limit: PER_PAGE };
}
// What a pane shows, without the page: a select-all answer for other filters is thrown away.
const filterKey = (which) => JSON.stringify({ ...params(which), offset: 0 });
function clearSelections() {
  for (const p of [S.cat, S.con]) { p.selected.clear(); p.last = null; }
}
// Every filter change: back to the first page, nothing selected (bulk actions never act on hidden rows).
function filtersChanged() {
  clearSelections();
  S.cat.offset = S.con.offset = 0;
  S.cat.top = S.con.top = true;
}
async function loadPane(which, quiet = false) {
  if (!S) return;
  const p = S[which];
  const seq = ++p.seq;
  if (!quiet) { p.loading = true; drawPane(which); }
  try {
    const r = await api.ondemandTitles(params(which));
    if (!S || seq !== p.seq) return;
    if (r.offset && r.offset >= r.total) { p.offset = Math.max(0, Math.floor((r.total - 1) / PER_PAGE) * PER_PAGE); return loadPane(which, quiet); }
    p.items = r.items; p.total = r.total; p.error = null;
  } catch (e) {
    if (!S || seq !== p.seq) return;
    p.items = []; p.total = 0; p.error = e.message;
  }
  p.loading = false;
  drawPane(which);
}
function loadBoth() { loadPane("cat"); loadPane("con"); }

// ---------- Derived ----------
const providers = () => S.frame?.providers || [];
const pname = (id) => providers().find((p) => p.id === id)?.name || id;
const multi = () => providers().length > 1;
const field = (dest) => FIELD[dest] || "pending";
const changeOf = (pid, key, dest = "channels") => (S[field(dest)][pid] || {})[key] || "";
// A row's state for one destination: how it is chosen (all | pick | ""). Channels DVR's fields carry no prefix; the
// others are <dest>_via, or worked out from <dest>_pick and in_<dest> when the server sends only those.
function viaOf(r, dest) {
  if (dest === "channels") return r.via || "";
  const via = r[`${dest}_via`];
  if (via != null) return via || "";
  return r[`${dest}_pick`] ? "pick" : r[`in_${dest}`] ? "all" : "";
}
const draftOf = (r, dest) => (dest === "channels" ? r.draft : r[`${dest}_draft`]) || "";
// A group's Add all and hand-pick count for one destination.
const quickKey = (dest, g) => `${dest}|${g.provider}|${g.kind}|${g.name}`;
const allOf = (g, dest) => {
  const asked = S.quick?.get(quickKey(dest, g));   // an instant switch on its way to coax
  return asked !== undefined ? asked : !!(dest === "channels" ? g.add_all : g[`${dest}_all`]);
};
const pickedOf = (g, dest) => (dest === "channels" ? g.picked : g[`${dest}_picked`]) || 0;
// Changes wait while the unsaved changes are unknown or a Save or Add all request runs.
const canEdit = () => draft.loaded && !S.busy && !S.inflight;
const anyChosen = () => providers().some((p) => Object.values(p.groups).flat().some((g) => DESTS.some((d) => allOf(g, d) || pickedOf(g, d))));
// "Channels DVR, Plex or Jellyfin": the destinations shown, for page copy.
const destWords = (join = "or") => listWords(shown(), join);
const groupKey = (g) => `${g.provider}|${g.kind}|${g.name}`;
const isGroup = (g) => !!S.group && groupKey(S.group) === groupKey(g);
function setChange(pid, key, change, dest = "channels") {
  const f = field(dest);
  const mine = { ...(S[f][pid] || {}) };
  if (change) mine[key] = change; else delete mine[key];
  const next = { ...S[f] };
  if (Object.keys(mine).length) next[pid] = mine; else delete next[pid];
  S[f] = next;
}
function counts(dest) {
  let add = 0, remove = 0;
  for (const d of dest ? [dest] : DESTS) {
    for (const changes of Object.values(S[field(d)])) for (const c of Object.values(changes)) c === "add" ? add++ : remove++;
  }
  return { add, remove };
}
const rowKey = (r) => `${r.provider}|${r.key}`;
// Locked only when Add all carries the title to every destination shown: otherwise it can still be picked for another.
const selectable = (r) => shown().some((d) => viaOf(r, d) !== "all");
// What Add or Remove would do to a selected row, for the destinations checked: the destinations it changes.
const addsTo = (r) => dests().filter((d) => !viaOf(r, d) && changeOf(r.provider, r.key, d) !== "add");
const removesFrom = (r) => dests().filter((d) => viaOf(r, d) === "pick" && changeOf(r.provider, r.key, d) !== "remove");
const hasChange = (r) => DESTS.some((d) => changeOf(r.provider, r.key, d));

// ---------- Frame ----------
function render() {
  if (!S) return;
  root.innerHTML = `
  <div class="page-head">
    <div>
      <div class="eyebrow">Video on demand</div>
      <h1>On demand</h1>
      <p class="sub">${S.frame && !channelsOn() ? `Pick single movies and shows for ${shown().length ? destWords() : bigHome()}, or add whole groups with Add all. ${listWords(bigDests(), "and")} ${bigDests().length > 1 ? "are" : "is"} set up in <a href="#/settings">Settings</a>.` : `Pick single movies and shows for ${S.frame ? destWords() : "Channels DVR"}, or add whole groups with Add all. Adding a lot of titles to Channels DVR makes it slow and unstable; for big groups, use ${bigHome()}.${S.frame ? ` ${listWords(bigDests(), "and")} ${bigDests().length > 1 ? "are" : "is"} set up in <a href="#/settings">Settings</a>.` : ""}`}</p>
    </div>
  </div>
  <div id="odStatus"></div>
  <div id="odDraft"></div>
  ${body()}`;
  wire();
  if (barWatch) watchBar();   // #odDraft was rebuilt
  drawStatus();
  drawDraft();
  drawGroups();
  drawPane("cat");
  drawPane("con");
}
function body() {
  if (S.loading) return `<div class="card" style="padding:40px"><span class="skel" style="width:40%"></span></div>`;
  if (S.error) return `<div class="card">${emptyState({ art: "signal", title: "Could not load the On demand page", text: esc(S.error), actions: `<button class="btn" data-act="retry">Try again</button>` })}</div>`;
  if (!shown().length) return `<div class="card">${emptyState({ art: "tv", title: "No on demand destination yet", text: `On demand titles play from ${esc(bigHome())}. Switch one on in Settings to pick titles here.`, actions: `<a class="btn btn-primary" href="#/settings">${icon("settings")}Open Settings</a>` })}</div>`;
  if (!S.frame?.running) return `<div class="card">${emptyState({ art: "tv", title: "Video on demand is not running", text: "coax could not start its video on demand library. The log on the Logs page says why." })}</div>`;
  if (!providers().length) {
    return `<div class="card">${emptyState({ art: "tv", title: "No groups are available yet", text: "Choose which of a provider's movie and series groups to make available on the Providers page (the On demand button on its card). Their titles show here, to pick one by one or add whole.", actions: `<a class="btn btn-primary" href="#/providers">${icon("providers")}Open Providers</a>` })}</div>`;
  }
  const kinds = [["", "All"], ["movies", "Movies"], ["series", "TV Shows"]];
  return `
  <div class="card od-bar">
    <div class="toolbar">
      <div class="seg" role="group" aria-label="Movies or TV shows">${kinds.map(([k, l]) => `<button type="button" data-kind="${k}" aria-pressed="${S.kind === k}">${l}</button>`).join("")}</div>
      <label class="search" style="flex:1 1 220px"><span class="sr-only">Search titles</span>${icon("search")}<input class="input input-sm" id="odQ" data-search placeholder="Search titles, like heat 1995" value="${esc(S.q)}"><kbd>/</kbd></label>
      ${multi() ? `<label class="sr-only" for="odProv">Provider</label><select class="input input-sm" id="odProv" style="width:auto;min-width:140px"><option value="">All providers</option>${providers().map((p) => `<option value="${esc(p.id)}" ${S.provider === p.id ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select>` : ""}
      <button class="btn btn-sm od-groups-btn" data-act="groups-sheet">${icon("filter")}${S.group ? esc(S.group.name) : "Groups"}</button>
      ${S.group || S.q || S.provider ? `<button class="btn btn-sm btn-ghost" data-act="clear-filters">Clear filters</button>` : ""}
    </div>
  </div>
  <div class="od-setup">
    <section class="card od-pane od-catalog" aria-label="Catalog">
      <div class="od-head"><h2>Catalog</h2><span class="spacer"></span><span class="faint small num" id="catTotal"></span></div>
      <div class="od-cat-body">
        <aside class="od-groups" aria-label="Groups" id="odGroups"></aside>
        <div class="od-cat-main">
          <div class="od-filters"><div class="seg" role="group" aria-label="Show">${[["all", "All"], ["not_added", "Not added"], ["chosen", "Added"], ...shown().map((d) => [`in_${d}`, `In ${DEST_SHORT[d]}`])].map(([k, l]) => `<button type="button" data-catfilter="${k}" aria-pressed="${(S.cat.filter || "all") === k}">${l}</button>`).join("")}</div></div>
          <div class="od-list" id="catList"></div>
          <div class="od-foot" id="catFoot"></div>
        </div>
      </div>
    </section>
    <section class="card od-pane" aria-label="Content">
      <div class="od-head"><h2>Content</h2><span class="faint small od-sub" style="margin-left:6px">in ${esc(destWords("and"))}</span><span class="spacer"></span><span class="faint small num" id="conTotal"></span></div>
      <div class="od-filters"><div class="seg" role="group" aria-label="Show">${[["all", "All"], ["picked", "Hand-picked"], ["add_all", "Add all"], ...(channelsOn() ? [["pending", "Pending"], ["duplicates", "Duplicates"]] : []), ["draft", "Unsaved"]].map(([k, l]) => `<button type="button" data-cfilter="${k}" aria-pressed="${S.con.filter === k}">${l}</button>`).join("")}</div></div>
      <div class="od-list" id="conList"></div>
      <div class="od-foot" id="conFoot"></div>
    </section>
  </div>`;
}

// ---------- Library status ----------
function drawStatus() {
  const el = $("#odStatus", root);
  if (!el || !S.frame) return;
  const links = [];
  if (S.linked.plex === false) links.push(`<div class="callout small od-callout">${icon("info")}<div>Plex is switched on but not connected yet, so the Plex apps cannot see the Coax server. <a href="#/settings">Connect it in Settings</a>.</div></div>`);
  for (const d of ["jellyfin", "emby"]) {
    if (S.linked[d] === false) links.push(`<div class="callout small od-callout">${icon("info")}<div>${DEST_NAME[d]} is switched on but coax cannot reach it. <a href="#/settings">Check it in Settings</a>.</div></div>`);
  }
  el.innerHTML = links.join("") + providers().map((p) => statusHtml(p)).join("");
}
function statusHtml(p) {
  const lib = p.library;
  const who = multi() ? `<b>${esc(p.name)}:</b> ` : "";
  if (!p.enabled) return `<div class="callout small od-callout">${icon("info")}<div>${who}This provider is switched off on the Providers page. Its titles stay where they are; nothing new is added until it is switched on.</div></div>`;
  if (!lib) return "";
  // Sync now also serves the other destinations, so it stays when Channels DVR's Imports folder is missing.
  const sync = `<button class="btn btn-sm" data-act="sync" data-provider="${esc(p.id)}">${icon("refresh")}Sync now</button>`;
  // CHANNELS_DVR=0: the lines below are Channels DVR's library. Sync now still serves Plex, Jellyfin and Emby.
  if (!channelsOn()) return `<div class="card od-status"><div class="row row-wrap small" style="gap:8px"><span class="faint" style="flex:1;min-width:0">${who}${p.has_catalog ? `New titles reach ${esc(destWords("and"))} by themselves.` : "The provider's list has not been read yet."}</span>${sync}</div></div>`;
  if (!lib.imports_ok) return `<div class="callout small od-callout">${icon("alert")}<div style="flex:1;min-width:0">${who}${esc(lib.imports_message)}</div>${sync}</div>`;
  const bits = [];
  if (lib.movies != null) bits.push(`In Channels DVR: ${fmtInt(lib.movies)} movies, ${fmtInt(lib.shows || 0)} shows (${fmtInt(lib.episodes || 0)} episodes)`);
  if (lib.matching) bits.push(`${fmtInt(lib.matching)} still getting TMDB details`);
  if (lib.last_sync) bits.push(`synced ${fmtAgo(new Date(lib.last_sync * 1000).toISOString())}`);
  if (lib.series_left) bits.push(`${fmtInt(lib.series_left)} series still to read, next batch soon`);
  if (!p.has_catalog && !lib.running) bits.push("the provider's list has not been read yet");
  const running = lib.running ? `<span class="badge badge-info od-running"><span class="dot pulse"></span>${esc(lib.running)}</span>` : "";
  const err = lib.error ? `<div class="callout small" style="margin-top:8px">${icon("alert")}<div>${who}${esc(lib.error)}</div></div>` : "";
  const note = lib.dvr_note ? `<div class="small" style="color:var(--warn);margin-top:6px">${esc(lib.dvr_note)}</div>` : "";
  return `<div class="card od-status"><div class="row row-wrap small" style="gap:8px">${running}<span class="faint" style="flex:1;min-width:0">${who}${bits.join(" · ") || "Nothing in Channels DVR yet."}</span>${sync}</div>${err}${note}</div>`;
}

// ---------- Unsaved changes ----------
function drawDraft() {
  const el = $("#odDraft", root);
  if (!el) return;
  el.setAttribute("aria-live", "polite");
  const { add, remove } = counts();
  if (S.draftError && !draft.loaded) {
    el.innerHTML = `<div class="callout small od-callout">${icon("alert")}<div>The unsaved changes could not be read from coax; trying again. Titles can be added or removed once they are.</div></div>`;
    barHeight(el);
    return;
  }
  if (!add && !remove) { el.innerHTML = ""; barHeight(el); return; }
  const parts = [];
  for (const dest of DESTS) {
    const c = counts(dest);
    const bits = [];
    if (c.add) bits.push(`<b>${fmtInt(c.add)}</b> to add`);
    if (c.remove) bits.push(`<b>${fmtInt(c.remove)}</b> to remove`);
    if (bits.length) parts.push(`${bits.join(" and ")} in ${DEST_NAME[dest]}`);
  }
  const big = counts("channels").add >= LARGE ? `<span class="od-dupnote" style="color:var(--warn)">${esc(largeText())}</span>` : "";
  el.innerHTML = `<div class="selection-bar pending-bar od-draft">${icon("film")}<span>${parts.join("; ")}.<span class="od-draft-hint"> Kept until you Save or Dismiss; nothing changes in ${esc(destWords())} until you press Save.</span>${big}<span id="odDupNote"></span></span>
    <span class="spacer"></span>
    <button class="btn btn-sm btn-ghost" data-act="show-draft">Show</button>
    <button class="btn btn-sm btn-ghost" data-act="dismiss" ${S.busy ? "disabled" : ""}>Dismiss</button>
    <button class="btn btn-sm btn-primary" data-act="save" ${S.busy ? "disabled" : ""}>${S.busy === "save" ? "Saving…" : `${icon("check")}Save`}</button></div>`;
  const dups = draft.duplicates || 0;
  $("#odDupNote", root).innerHTML = dups && counts("channels").add ?` <span class="od-dupnote">${fmtInt(dups)} of the titles to add ${dups === 1 ? "is another copy" : "are other copies"} of a title already chosen: Channels DVR lists them as one title, and each copy keeps its own group's label.</span>` : "";
  barHeight(el);
}
// The sticky panes sit below the sticky bar, never under it.
function barHeight(el) {
  const h = el.firstElementChild ? el.getBoundingClientRect().height + 8 : 0;
  root.style.setProperty("--od-bar", `${Math.round(h)}px`);
}

// ---------- Groups ----------
function groupsHtml() {
  const kinds = S.kind ? [S.kind] : ["movies", "series"];
  const ps = providers().filter((p) => !S.provider || p.id === S.provider);
  let out = `<button class="od-group ${S.group ? "" : "on"}" data-group="" aria-pressed="${!S.group}"><span class="ellip">All groups</span></button>`;
  for (const kind of kinds) {
    const rows = ps.flatMap((p) => (p.groups[kind] || []).map((g) => ({ ...g, provider: p.id })));
    if (!rows.length) continue;
    out += `<div class="od-group-kind">${KINDS[kind]}</div>`;
    if (multi()) {   // several providers: each provider's groups under its name, so same-named groups are told apart
      for (const p of ps) {
        const mine = rows.filter((g) => g.provider === p.id);
        if (mine.length) out += `<div class="od-group-provider">${esc(p.name)}</div>` + mine.map((g) => groupRowHtml({ ...g, kind })).join("");
      }
      continue;
    }
    out += rows.map((g) => groupRowHtml({ ...g, kind })).join("");
  }
  // Three switches do not fit beside a group name (the 270 px column, a 320 px phone): then each Add all is a
  // compact C, P, J or E pill, named in its popover and its label.
  const head = shown().map((d) => compact()
    ? `<span class="od-addall-head od-pill-head" data-pop="Add all to ${DEST_NAME[d]}" data-pop-sub="${esc(DEST_HELP[d])}" data-pop-always>${DEST_LETTER[d]}</span>`
    : `<span class="od-addall-head" data-pop="Add all to ${DEST_NAME[d]}" data-pop-sub="${esc(DEST_HELP[d])}" data-pop-always>${DEST_SHORT[d]}</span>`).join("");
  return `<div class="od-groups-head ${compact() ? "od-compact" : ""}"><span>Groups</span><span class="spacer"></span>${head}</div><div class="od-group-list ${compact() ? "od-compact" : ""}">${out}</div>`;
}
const compact = () => shown().length > 2;
function groupRowHtml(g) {
  const kind = g.kind;
  const state = (dest) => (allOf(g, dest) ? `${DEST_NAME[dest]}: Add all is on` : pickedOf(g, dest) ? `${DEST_NAME[dest]}: ${fmtInt(pickedOf(g, dest))} hand-picked` : "");
  const sub = [`${fmtInt(g.count)} titles`, ...shown().map(state), multi() ? pname(g.provider) : ""].filter(Boolean).join(" · ");
  const sw = (dest) => {
    const on = allOf(g, dest);
    const attrs = `data-addall data-dest="${dest}" data-provider="${esc(g.provider)}" data-kind="${kind}" data-name="${esc(g.name)}" data-count="${g.count}" data-picked="${pickedOf(g, dest)}" aria-label="Add all of ${esc(g.name)} to ${DEST_NAME[dest]}" ${S.busy || !draft.loaded || S.quick?.has(quickKey(dest, g)) ? "disabled" : ""}`;
    const pop = `data-pop="Add all to ${DEST_NAME[dest]}${on ? ": on" : ""}" data-pop-sub="Every title in this group, now and later. ${esc(DEST_HELP[dest])}" data-pop-always`;
    if (compact()) return `<label class="od-addall od-pill" ${pop}><input type="checkbox" ${on ? "checked" : ""} ${attrs}><span aria-hidden="true">${DEST_LETTER[dest]}</span></label>`;
    return `<span class="od-addall" ${pop}>${switchHtml("", on, "", attrs)}</span>`;
  };
  return `<div class="od-group-row ${isGroup(g) ? "on" : ""}">
        <button class="od-group" data-group="${esc(g.name)}" data-gkind="${kind}" data-gprovider="${esc(g.provider)}" aria-pressed="${isGroup(g)}" data-pop="${esc(g.name)}" data-pop-sub="${esc(sub)}">
          <span class="ellip">${esc(g.name)}</span><span class="faint small num">${fmtInt(g.count)}</span></button>
        ${shown().map(sw).join("")}
      </div>`;
}
function drawGroups() {
  const el = $("#odGroups", root);
  if (!el) return;
  const list = $(".od-group-list", el);
  const top = list ? list.scrollTop : 0;
  const a = document.activeElement;
  const sel = (attrs) => attrs.filter(([, v]) => v != null).map(([k, v]) => `[${k}="${CSS.escape(v)}"]`).join("");
  const focus = a && el.contains(a) ? (a.matches("[data-addall]")
    ? "[data-addall]" + sel([["data-dest", a.dataset.dest], ["data-provider", a.dataset.provider], ["data-kind", a.dataset.kind], ["data-name", a.dataset.name]])
    : a.matches("[data-group]") ? sel([["data-group", a.dataset.group], ["data-gkind", a.dataset.gkind], ["data-gprovider", a.dataset.gprovider]]) : null) : null;
  el.innerHTML = groupsHtml();
  const list2 = $(".od-group-list", el);
  if (list2) list2.scrollTop = top;
  if (focus) $(focus, el)?.focus({ preventScroll: true });
}
// Plex on and off, Jellyfin and Emby on: nothing to count or confirm, so the switch flips at once and the rest of
// the page stays usable; several switches can be on their way together. The page catches up when they are all in.
async function quickAddAll(input, dest, on) {
  const { provider, kind, name } = input.dataset;
  const st = S;
  const key = `${dest}|${provider}|${kind}|${name}`;
  S.quick = S.quick || new Map();
  S.quick.set(key, on);
  S.inflight = (S.inflight || 0) + 1;
  drawGroups();
  let ok = false;
  try {
    if (!(await flushDraft())) throw new Error("the unsaved changes were still on their way to coax; try again");
    const r = await api.ondemandAddAll({ provider, kind, group: name, on, dest });
    if (S !== st) return;
    ok = true;
    if (r.dropped) await loadDraft();
  } catch (e) {
    if (S === st) toastError(`Could not change Add all to ${DEST_NAME[dest]}`, e);
  } finally {
    if (S === st) {
      S.inflight -= 1;
      if (!ok) { S.quick.delete(key); drawGroups(); }
      if (!S.inflight) {
        // all in: one refresh for the lot, then the switches show what coax has
        await loadFrame();
        if (S === st && !S.inflight) {
          S.quick.clear();
          clearSelections(); drawStatus(); drawGroups(); drawDraft(); loadBoth();
        }
      }
    }
  }
}

async function toggleAddAll(input) {
  const { provider, kind, name } = input.dataset;
  const dest = DESTS.includes(input.dataset.dest) ? input.dataset.dest : "channels";
  const on = input.checked;
  if (dest !== "channels" && (on || dest === "plex")) {
    if (!draft.loaded || S.busy) { input.checked = !on; return; }
    return quickAddAll(input, dest, on);
  }
  if (!canEdit()) { input.checked = !on; return; }
  const where = multi() ? `${name} (${pname(provider)})` : name;
  const st = S;
  const key = `${dest}|${provider}|${kind}|${name}`;
  const hadFocus = document.activeElement === input;
  // While this switch is decided (counting, the confirm, applying) no other switch or change is accepted; the
  // switch shows the asked-for position meanwhile.
  S.busy = key;
  drawGroups(); drawDraft();
  const sw = () => $(`#odGroups [data-addall][data-dest="${dest}"][data-provider="${CSS.escape(provider)}"][data-kind="${kind}"][data-name="${CSS.escape(name)}"]`, root);
  if (sw()) sw().checked = on;
  let changed = false;
  try {
    // Only Channels DVR asks before Add all: it imports every title and slows down with big libraries. Plex and
    // Jellyfin take any number of titles, so turning them on is instant. Turning Jellyfin or Emby off takes the
    // group's titles out of its Movies and TV Shows (with their watch history), so that still asks; Plex's watch
    // history stays in coax.
    const asks = dest === "channels" || (!on && dest !== "plex");
    let diff = null;
    if (asks) {
      try { diff = await api.ondemandPreview({ provider, add_all: { kind, group: name, on, dest } }); }
      catch (e) { if (S === st) toastError("Could not count the titles", e); return; }
      if (S !== st) return;
    }
    let ok = true;
    const picked = Number(input.dataset.picked) || 0;
    if (!asks) {
      // no question
    } else if (dest !== "channels") {
      const moving = diff.leaving, n = DEST_NAME[dest];
      ok = await confirmDialog({
        title: `Turn off Add all to ${n} for ${where}?`,
        message: `${moving.titles ? `${sizeText(moving)} leave ${n}, including any you picked by hand for ${n} before Add all was on, with ${n}'s watch history for them.` : `Nothing leaves ${n}: another group with Add all to ${n} carries these titles.`} Unsaved ${n} changes in this group are dropped. The other destinations are not affected.`,
        confirm: "Turn off", danger: moving.titles > 0,
      });
    } else if (on) {
      const j = diff.joining, l = diff.leaving;
      ok = await confirmDialog({
        title: `Add all of ${where} to Channels DVR?`,
        message: `${j.titles >= LARGE ? `${largeText()} ` : ""}${sizeText(j)} go to Channels DVR, and so does everything the provider adds to this group later. That takes ${estimate(j)}${j.shows_unread ? " or more (episode lists are read as it goes)" : ""}, and Channels DVR is slower while it runs (it adds movies more slowly as its movie library grows). ${picked ? `The ${fmtInt(picked)} hand-picked ${picked === 1 ? "title in it becomes" : "titles in it become"} part of the group. ` : ""}${l.titles ? `${sizeText(l)} you picked as another copy of a title the group already has ${l.titles === 1 ? "leaves" : "leave"} Channels DVR (the group's copy stays), with ${l.titles === 1 ? "its" : "their"} watch history. ` : ""}Unsaved changes in this group are dropped.`,
        confirm: "Add all", danger: l.titles > 0 || j.titles >= LARGE,
      });
    } else {
      const l = diff.leaving;
      ok = await confirmDialog({
        title: `Turn off Add all to Channels DVR for ${where}?`,
        message: `${l.titles ? `${sizeText(l)} leave Channels DVR, including any you picked by hand before Add all was on, along with their watch history.` : "Nothing leaves Channels DVR: another Add all group carries these titles."} Unsaved changes in this group are dropped. Adding the group back later takes ${estimate(l, true)}.`,
        confirm: "Turn off and remove", danger: true,
      });
    }
    if (S !== st || !ok) return;
    // Unsent changes go first: the server drops the ones inside this group, and the page then takes its copy.
    if (!(await flushDraft())) {
      if (S === st) toast("Add all not changed", "The unsaved changes were still on their way to coax (or changed in another window). Try again.", "warn");
      return;
    }
    const r = await api.ondemandAddAll({ provider, kind, group: name, on, dest });
    if (S !== st) return;
    changed = true;
    if (r.dropped) await loadDraft();
    if (dest === "plex") toast(on ? `Add all to Plex is on for ${name}` : `Add all to Plex is off for ${name}`, on ? "The titles show in Plex at its next refresh." : "Its titles leave Plex at its next refresh.", "ok");
    else if (dest === "jellyfin" || dest === "emby") toast(on ? `Add all to ${DEST_NAME[dest]} is on for ${name}` : `Add all to ${DEST_NAME[dest]} is off for ${name}`, on ? `coax writes the titles; ${DEST_NAME[dest]} shows them after its library scan.` : `Its titles leave ${DEST_NAME[dest]} after its library scan.`, "ok");
    else toast(on ? `Add all is on for ${name}` : `Add all is off for ${name}`, on ? "Channels DVR fills in as coax writes the titles. Hand-picked titles still go first." : "Its titles are being removed from Channels DVR.", "ok");
    await loadFrame();
  } catch (e) {
    if (S === st) toastError("Could not change Add all", e);
  } finally {
    if (S === st && S.busy === key) {
      S.busy = "";
      if (changed) { clearSelections(); drawStatus(); }   // rows of that group changed what they are
      drawGroups(); drawDraft();   // the switch shows the real state
      if (changed) loadBoth();
      if (hadFocus) sw()?.focus({ preventScroll: true });
    }
  }
}
// "1,204 movies" or "52 shows (1,980 episodes)": what a change moves, from the server's preview.
function sizeText(t) {
  const parts = [];
  if (t.movies) parts.push(`${fmtInt(t.movies)} movie${t.movies === 1 ? "" : "s"}`);
  if (t.shows) {
    const eps = t.episodes ? ` (${fmtInt(t.episodes)} episode${t.episodes === 1 ? "" : "s"}${t.shows_unread ? ` known so far; ${fmtInt(t.shows_unread)} show${t.shows_unread === 1 ? "'s" : "s'"} episode lists not read yet` : ""})` : t.shows_unread ? " (episode lists not read yet)" : "";
    parts.push(`${fmtInt(t.shows)} show${t.shows === 1 ? "" : "s"}${eps}`);
  }
  return parts.join(" and ") || "No titles";
}
// How long Channels DVR takes to add these titles (S.frame.pace, measured): movies start at about 95 a minute and
// slow in step with the movie library (about 45 a minute at 92,000 movies); episodes go at about 110 a minute, and a
// show whose episode list is not read yet counts as one. `back`: the titles were just taken out and come back.
function estimate(t, back = false) {
  const pace = S.frame?.pace || { movies_first: 95, movies_slow: 45, movies_slow_at: 92000, episodes: 110 };
  const have = Math.max(0, (S.frame?.movies_in_channels || 0) - (back ? t.movies : 0));
  const k = (pace.movies_first - pace.movies_slow) / pace.movies_slow_at;   // slowdown per movie in the library
  // minutes for the movies: the integral of 1/rate over the movies being added. The rate falls in a line from
  // movies_first and is never taken below half of movies_slow: past that point each movie takes the same time.
  const floor = pace.movies_slow / 2;
  const flatFrom = k > 0 ? (pace.movies_first - floor) / k : Infinity;   // library size where the floor starts
  const sloped = (a, b) => (b > a ? Math.log((pace.movies_first - k * a) / (pace.movies_first - k * b)) / k : 0);
  const movieMinutes = k > 0
    ? sloped(have, Math.min(have + t.movies, flatFrom)) + Math.max(0, have + t.movies - Math.max(have, flatFrom)) / floor
    : t.movies / pace.movies_first;
  const minutes = Math.max(movieMinutes, 0) + (t.episodes + t.shows_unread) / pace.episodes;
  if (minutes < 1.5) return "about a minute";
  if (minutes < 90) return `about ${Math.round(minutes)} minutes`;
  const hours = minutes / 60;
  if (hours < 36) return `about ${Math.round(hours)} hours`;
  return `about ${Math.round(hours / 24)} days`;
}
function groupsSheet() {
  const m = openModal({ title: "Groups", body: `<div class="od-sheet">${groupsHtml()}</div>`, foot: `<button class="btn" data-close>Done</button>` });
  m.el.addEventListener("click", (e) => {
    const g = e.target.closest("[data-group]");
    if (g) { setGroup(g); m.close(); }
  });
  m.el.addEventListener("change", (e) => { if (e.target.matches("[data-addall]")) { m.close(); toggleAddAll(e.target); } });
}
function setGroup(el) {
  const name = el.dataset.group;
  const top = $("#odGroups .od-group-list", root)?.scrollTop || 0;
  S.group = name ? { name, kind: el.dataset.gkind, provider: el.dataset.gprovider } : null;
  filtersChanged();
  render();
  const list = $("#odGroups .od-group-list", root);
  if (list) list.scrollTop = top;
  loadBoth();
}

// ---------- Rows ----------
// Where a title goes: Channels DVR's tags first (as before), then Plex's, Jellyfin's and Emby's.
function tags(r) {
  const out = [];
  if (channelsOn()) {
    if (r.via === "all") out.push(`<span class="badge" data-pop="Add all" data-pop-sub="This group's Add all to Channels DVR is on: every title in it is in Channels DVR. Turn it off in Groups to remove them." data-pop-always>Add all</span>`);
    else if (r.via === "pick") out.push(`<span class="badge badge-copper" data-pop="Hand-picked" data-pop-sub="Picked for Channels DVR." data-pop-always>Hand-picked</span>`);
    if (r.in_channels && r.draft !== "remove") out.push(`<span class="badge badge-ok">${icon("check", 'style="width:11px;height:11px"')}In Channels</span>`);
    if (r.pending && r.draft !== "remove") out.push(`<span class="badge badge-info" data-pop="Pending" data-pop-sub="Saved. coax is adding it to Channels DVR (hand-picked titles go first)." data-pop-always>Pending</span>`);
    if (r.draft === "add") out.push(`<span class="badge badge-accent">Add to Channels</span>`);
    if (r.draft === "remove") out.push(`<span class="badge badge-bad">Remove from Channels</span>`);
    if (r.duplicate) out.push(`<span class="badge badge-warn" data-pop="Duplicate" data-pop-sub="Another copy of this title is also chosen. Channels DVR lists them as one title; each copy keeps its own group's label." data-pop-always>Duplicate</span>`);
  }
  const where = { plex: "coax's Plex server", jellyfin: "Jellyfin", emby: "Emby" };
  for (const d of ["plex", "jellyfin", "emby"]) {
    if (!enabled(d)) continue;   // switched off (Plex: PLEX not set): no badges for it
    const via = viaOf(r, d), change = draftOf(r, d), n = DEST_SHORT[d];
    if (via && change !== "remove") out.push(`<span class="badge badge-ok" data-pop="In ${n}" data-pop-sub="${via === "all" ? `This group's Add all to ${n} is on: every title in it is in ${where[d]}. Turn it off in Groups to remove them.` : `Picked for ${where[d]}.`}" data-pop-always>${icon("check", 'style="width:11px;height:11px"')}${via === "all" ? `${n} · Add all` : `In ${n}`}</span>`);
    if (change === "add") out.push(`<span class="badge badge-accent">Add to ${n}</span>`);
    if (change === "remove") out.push(`<span class="badge badge-bad">Remove from ${n}</span>`);
  }
  return out.join("");
}
function rowHtml(which, r, i) {
  const p = S[which];
  const k = rowKey(r);
  const can = selectable(r);
  const on = can && p.selected.has(k);
  const sub = [r.kind === "movie" ? "Movie" : "Show", r.year, r.groups.join(", "), multi() ? pname(r.provider) : ""].filter(Boolean).join(" · ");
  return `<div class="od-row ${on ? "on" : ""} ${can ? "" : "locked"}" data-k="${esc(k)}" data-idx="${i}" data-pop="${esc(r.name)}${r.year ? ` (${esc(r.year)})` : ""}" data-pop-sub="${esc(sub)}" ${can ? `role="checkbox" aria-checked="${on}" tabindex="0"` : `aria-disabled="true"`}>
    ${can ? checkHtml(on, 'tabindex="-1" aria-hidden="true"') : `<span class="od-lock" aria-hidden="true"></span>`}
    <span class="od-main"><span class="ellip od-name">${esc(r.name)}${r.year ? ` <span class="faint">(${esc(r.year)})</span>` : ""}</span><span class="ellip faint small">${esc(sub)}</span></span>
    <span class="od-tags"><span class="badge od-q od-q-${esc(r.quality.toLowerCase())}">${esc(r.quality)}</span>${tags(r)}</span></div>`;
}
function drawPane(which) {
  const list = $(`#${which}List`, root), foot = $(`#${which}Foot`, root), tot = $(`#${which}Total`, root);
  if (!list) return;
  const p = S[which];
  const top = p.top ? 0 : list.scrollTop;
  const a = document.activeElement;
  const focus = a && list.contains(a) && a.dataset.k ? a.dataset.k : null;
  const pageBox = a && list.contains(a) && a.matches("[data-page-all]");
  if (tot) tot.textContent = p.total ? `${fmtInt(p.total)} titles` : "";
  if (p.loading && !p.items.length) {
    list.innerHTML = Array.from({ length: 8 }, (_, i) => `<div class="od-row"><span class="skel" style="width:18px;height:18px"></span><span style="flex:1"><span class="skel" style="width:${45 + ((i * 23) % 40)}%"></span></span></div>`).join("");
  } else if (p.error) {
    list.innerHTML = `<div class="empty" style="padding:32px 16px">${icon("alert", 'style="width:28px;height:28px;color:var(--bad)"')}<p>${esc(p.error)}</p><button class="btn btn-sm" data-act="retry-pane" data-pane="${which}">Try again</button></div>`;
  } else if (!p.items.length) {
    list.innerHTML = emptyPane(which);
  } else {
    list.classList.toggle("busy", p.loading);
    const can = p.items.filter(selectable);
    const all = can.length > 0 && can.every((r) => p.selected.has(rowKey(r)));
    list.innerHTML = `<div class="od-row od-all">${can.length ? `<label class="row" style="gap:8px">${checkHtml(all, `data-page-all="${which}" aria-label="Select this page"`)}<span class="faint small">Select this page</span></label>` : `<span class="faint small">Titles of a group with Add all to ${shown().length > 1 ? `every destination (${esc(destWords("and"))})` : esc(destWords())} cannot be picked one by one.</span>`}
      <span class="spacer"></span>${p.total > can.length || p.total > PER_PAGE ? `<button class="btn btn-sm btn-ghost" data-act="select-matching" data-pane="${which}">${SELECT_ALL_LABEL}</button>` : ""}</div>` +
      p.items.map((r, i) => rowHtml(which, r, i)).join("");
    setPageBox(list.querySelector("[data-page-all]"), can.filter((r) => p.selected.has(rowKey(r))).length, can.length);
  }
  list.scrollTop = top;
  if (!p.loading) p.top = false;
  if (focus) list.querySelector(`[data-k="${CSS.escape(focus)}"]`)?.focus({ preventScroll: true });
  if (pageBox) list.querySelector("[data-page-all]")?.focus({ preventScroll: true });
  if (foot) foot.innerHTML = footHtml(which);
}
function emptyPane(which) {
  const nothing = `<div class="empty" style="padding:36px 16px"><h3>Nothing in ${esc(destWords())} yet</h3><p class="small">Check titles in the Catalog${shown().length > 1 ? ", choose where they go" : ""}, press Add, then Save. Or switch on Add all for a group.</p></div>`;
  if (which === "con" && !anyChosen() && !counts().add) return nothing;
  const filtered = S.q || S.group || S.provider || S.kind || (S[which].filter && S[which].filter !== "all");
  if (filtered) return `<div class="empty" style="padding:36px 16px"><h3>Nothing matches</h3><p class="small">No title fits these filters.</p><button class="btn btn-sm" data-act="clear-filters">Clear filters</button></div>`;
  if (which === "cat") {
    const reading = providers().some((p) => !p.has_catalog);
    return `<div class="empty" style="padding:36px 16px"><h3>${reading ? "Reading the provider's list" : "No titles"}</h3><p class="small">${reading ? "coax is reading the provider's movies and series. This takes a minute or two the first time." : "The available groups have no titles. Make other groups available on the Providers page."}</p>${reading ? "" : `<a class="btn btn-sm" href="#/providers">Open Providers</a>`}</div>`;
  }
  return nothing;
}
// The destination boxes (Channels always, Plex, Jellyfin and Emby once switched on): where Add and Remove act. Remembered on
// this device. With only Channels DVR there is nothing to choose, so no box.
function destsHtml(which) {
  if (shown().length < 2) return "";
  const box = (d) => `<label class="row od-dest" style="gap:6px" data-pop="${DEST_NAME[d]}" data-pop-sub="${esc(DEST_HELP[d])}" data-pop-always>${checkHtml(!!S.dests?.[d], `data-dest-box="${d}" data-pane="${which}" aria-label="${DEST_NAME[d]}"`)}<span class="small">${DEST_SHORT[d]}</span></label>${S.linked[d] === false ? `<a class="small od-setup-link" href="#/settings">Set up</a>` : ""}`;
  return `<span class="row row-wrap od-dests" role="group" aria-label="Destination">${shown().map(box).join("")}</span>`;
}
function footHtml(which) {
  const p = S[which];
  const n = p.selected.size;
  const from = p.total ? p.offset + 1 : 0, to = Math.min(p.offset + PER_PAGE, p.total);
  const last = Math.max(0, Math.floor((p.total - 1) / PER_PAGE) * PER_PAGE);
  const pager = `<div class="pager" style="border:0;padding:0 0 10px">
      <span class="num">${fmtInt(from)}–${fmtInt(to)}</span><span class="faint">of</span><span class="num">${fmtInt(p.total)}</span><span class="spacer"></span>
      <button class="btn btn-sm btn-icon" data-page="first" data-pane="${which}" ${p.offset <= 0 ? "disabled" : ""} aria-label="First page">${icon("chevron", 'style="transform:rotate(90deg)"')}${icon("chevron", 'style="transform:rotate(90deg);margin-left:-10px"')}</button>
      <button class="btn btn-sm btn-icon" data-page="prev" data-pane="${which}" ${p.offset <= 0 ? "disabled" : ""} aria-label="Previous page">${icon("chevron", 'style="transform:rotate(90deg)"')}</button>
      <button class="btn btn-sm btn-icon" data-page="next" data-pane="${which}" ${to >= p.total ? "disabled" : ""} aria-label="Next page">${icon("chevron", 'style="transform:rotate(-90deg)"')}</button>
      <button class="btn btn-sm btn-icon" data-page="last" data-pane="${which}" data-last="${last}" ${p.offset >= last ? "disabled" : ""} aria-label="Last page">${icon("chevron", 'style="transform:rotate(-90deg)"')}${icon("chevron", 'style="transform:rotate(-90deg);margin-left:-10px"')}</button></div>`;
  const vals = [...p.selected.values()];
  const off = canEdit() ? "" : "disabled";
  const toRemove = vals.filter((r) => removesFrom(r).length).length;
  const undo = vals.filter(hasChange).length;
  const none = dests().length ? "" : `<span class="faint small">Choose ${esc(shown().map((d) => DEST_SHORT[d]).join(", ").replace(/, ([^,]*)$/, " or $1"))}.</span>`;
  if (which === "cat") {
    const toAdd = vals.filter((r) => addsTo(r).length).length;
    const toChannels = dests().includes("channels") ? vals.filter((r) => addsTo(r).includes("channels")).length : 0;
    const big = toChannels >= LARGE ? `<div class="callout small od-callout" style="margin:0 0 8px">${icon("alert")}<div>${esc(largeText())}</div></div>` : "";
    return `${pager}${big}<div class="row row-wrap" style="gap:8px">${n ? `<span class="faint small">${fmtInt(n)} selected</span><button class="btn btn-sm btn-ghost" data-act="clear-sel" data-pane="cat">Clear</button>` : ""}<span class="spacer"></span>
      ${undo ? `<button class="btn btn-sm" data-act="undo" data-pane="cat" ${off}>Undo ${fmtInt(undo)}</button>` : ""}
      ${toRemove ? `<button class="btn btn-sm btn-danger" data-act="remove" data-pane="cat" ${off}>${icon("trash")}Remove ${fmtInt(toRemove)}</button>` : ""}
      ${none}${destsHtml("cat")}
      <button class="btn btn-primary" data-act="add" ${toAdd && !off ? "" : "disabled"}>${icon("plus")}Add ${toAdd ? fmtInt(toAdd) + " " : ""}selected</button></div>`;
  }
  return `${pager}<div class="row row-wrap" style="gap:8px">${n ? `<span class="faint small">${fmtInt(n)} selected</span><button class="btn btn-sm btn-ghost" data-act="clear-sel" data-pane="con">Clear</button>` : ""}<span class="spacer"></span>
    ${undo ? `<button class="btn btn-sm" data-act="undo" data-pane="con" ${off}>Undo ${fmtInt(undo)}</button>` : ""}
    ${none}${destsHtml("con")}
    <button class="btn btn-danger" data-act="remove" data-pane="con" ${toRemove && !off ? "" : "disabled"}>${icon("trash")}Remove ${toRemove ? fmtInt(toRemove) + " " : ""}selected</button></div>`;
}

// ---------- Changes ----------
function applyToSelection(which, how) {
  const p = S[which];
  if (!canEdit()) return 0;
  let n = 0;
  for (const r of p.selected.values()) {
    // Add and Remove act on the destinations checked; Undo forgets the title's changes for both.
    const where = how === "add" ? addsTo(r) : how === "remove" ? removesFrom(r) : DESTS.filter((d) => changeOf(r.provider, r.key, d));
    for (const d of where) setChange(r.provider, r.key, how === "undo" ? "" : how, d);
    if (where.length) n++;
  }
  p.selected.clear();
  p.last = null;
  saveDraft();
  drawDraft();
  loadBoth();
  return n;
}
async function selectMatching(which) {
  const p = S[which];
  const st = S, stamp = filterKey(which);
  try {
    const r = await api.ondemandTitles({ ...params(which), keys: 1, offset: 0, dest: shown().join(",") });
    if (S !== st || filterKey(which) !== stamp) return;   // the filters changed meanwhile
    if (!r.keys.length) { toast("Nothing to select", `These titles come from groups with Add all on for ${shown().length > 1 ? `every destination (${destWords("and")})` : destWords()}; turn one off to pick them one by one.`, "info"); return; }
    // Rows of other pages are known by key only (with each destination's via and draft); enough to add or remove them.
    const known = new Map(p.items.map((x) => [rowKey(x), x]));
    for (const k of r.keys) {
      const key = `${k.provider}|${k.key}`;
      p.selected.set(key, known.get(key) || { ...k });
    }
    drawPane(which);
  } catch (e) { toastError("Could not select every match", e); }
}

// ---------- Wiring ----------
function wire() {
  root.onclick = onClick;
  root.onchange = onChange;
  root.onkeydown = (e) => keyToggle(e, ".od-row[data-k]", toggleRow);
  root.onmousedown = (e) => keepShiftClickFromSelectingText(e, ".od-row[data-k]");
  const q = $("#odQ", root);
  if (q) q.oninput = debounce(() => { if (!S) return; S.q = q.value; filtersChanged(); drawPane("cat"); drawPane("con"); loadBoth(); }, 250);
  const pv = $("#odProv", root);
  if (pv) pv.onchange = () => { S.provider = pv.value; S.group = null; filtersChanged(); render(); loadBoth(); };
}
function toggleRow(row, shift) {
  const which = row.closest("#catList") ? "cat" : "con";
  const p = S[which];
  const idx = Number(row.dataset.idx);
  const r = p.items[idx];
  if (!r || !selectable(r)) return;
  const on = !p.selected.has(rowKey(r));
  const byKey = new Map(p.items.map((x) => [rowKey(x), x]));
  for (const k of rangeKeys([...byKey.keys()], p.last, rowKey(r), shift)) {
    const x = byKey.get(k);
    if (!selectable(x)) continue;   // Add all rows are locked
    on ? p.selected.set(k, x) : p.selected.delete(k);
  }
  p.last = rowKey(r);
  drawPane(which);
  const again = $(`#${which}List [data-idx="${idx}"]`, root);
  if (again) again.focus({ preventScroll: true });
}
async function onClick(e) {
  const t = e.target;
  const kind = t.closest("[data-kind]");
  if (kind && kind.closest(".seg")) {
    S.kind = kind.dataset.kind; S.group = null; filtersChanged();
    try { localStorage.setItem("coax.ondemand.kind", S.kind); } catch {}
    render(); loadBoth(); return;
  }
  const kf = t.closest("[data-catfilter]");
  if (kf) { S.cat.filter = kf.dataset.catfilter; filtersChanged(); render(); loadBoth(); return; }
  const cf = t.closest("[data-cfilter]");
  if (cf) { S.con.filter = cf.dataset.cfilter; filtersChanged(); render(); loadBoth(); return; }
  const g = t.closest("[data-group]");
  if (g && g.closest("#odGroups")) { setGroup(g); return; }
  const pg = t.closest("[data-page]");
  if (pg && !pg.disabled) {
    const p = S[pg.dataset.pane];
    const dir = pg.dataset.page;
    p.offset = dir === "first" ? 0 : dir === "prev" ? Math.max(0, p.offset - PER_PAGE) : dir === "next" ? p.offset + PER_PAGE : Number(pg.dataset.last) || 0;
    p.top = true;
    loadPane(pg.dataset.pane);
    return;
  }
  const row = t.closest(".od-row[data-k]");
  if (row && isRowClick(t, row, e)) { e.preventDefault(); toggleRow(row, e.shiftKey); return; }
  const a = t.closest("[data-act]");
  if (!a) return;
  const which = a.dataset.pane;
  switch (a.dataset.act) {
    case "retry": S.loading = true; render(); await loadFrame(); await loadDraft(); render(); loadBoth(); break;
    case "retry-pane": loadPane(which); break;
    case "clear-filters":
      S.q = ""; S.group = null; S.provider = ""; S.kind = ""; S.con.filter = "all"; S.cat.filter = "all";
      try { localStorage.setItem("coax.ondemand.kind", ""); } catch {}
      filtersChanged(); render(); loadBoth(); break;
    case "groups-sheet": groupsSheet(); break;
    case "sync": busy(a, async () => { try { await api.syncVod(a.dataset.provider); toast("Sync started", `coax is bringing ${destWords("and")} up to date with your choices.`, "ok"); } catch (err) { toastError("Could not start the sync", err); } }); break;
    case "add": { const to = dests().map((d) => DEST_NAME[d]).join(" and "); const n = applyToSelection("cat", "add"); if (n) toast(`${fmtInt(n)} to add`, `Press Save to send them to ${to}.`, "info"); break; }
    case "remove": { const from = dests().map((d) => DEST_NAME[d]).join(" and "); const n = applyToSelection(which, "remove"); if (n) toast(`${fmtInt(n)} to remove`, `Press Save to take them out of ${from}.`, "info"); break; }
    case "undo": applyToSelection(which, "undo"); break;
    case "clear-sel": S[which].selected.clear(); drawPane(which); break;
    case "select-matching": busy(a, () => selectMatching(which)); break;
    case "show-draft": S.con.filter = "draft"; S.q = ""; S.group = null; S.provider = ""; S.kind = ""; filtersChanged(); render(); loadBoth(); break;
    case "dismiss": if (canEdit()) dismiss(); break;
    case "save": if (canEdit()) save(); break;
  }
}
function onChange(e) {
  const t = e.target;
  if (t.matches("[data-addall]")) { toggleAddAll(t); return; }
  if (t.matches("[data-dest-box]")) { setDest(t.dataset.destBox, t.checked); drawPane("cat"); drawPane("con"); return; }
  if (t.matches("[data-page-all]")) {
    const which = t.dataset.pageAll;
    const p = S[which];
    for (const r of p.items.filter(selectable)) t.checked ? p.selected.set(rowKey(r), r) : p.selected.delete(rowKey(r));
    drawPane(which);
  }
}
async function dismiss() {
  const { add, remove } = counts();
  const ok = await confirmDialog({ title: "Dismiss the unsaved changes?", message: `${add ? `${fmtInt(add)} to add` : ""}${add && remove ? " and " : ""}${remove ? `${fmtInt(remove)} to remove` : ""} will be forgotten. Nothing in ${destWords()} changes.`, confirm: "Dismiss", danger: true });
  if (!ok || !S || !canEdit()) return;
  for (const d of DESTS) S[FIELD[d]] = {};
  clearSelections();
  saveDraft();
  drawDraft();
  loadBoth();
}
// Wait until the server holds this page's copy of the unsaved changes. False when another window's copy replaced it
// (the page now shows that one) or it could not be sent in time.
async function flushDraft() {
  const st = S, d0 = draft;
  saveDraft();
  for (let i = 0; i < 150; i++) {
    if (S !== st || draft !== d0) return false;
    if (!d0.busy && draftText() === d0.sent) return true;
    await new Promise((r) => setTimeout(r, 100));
  }
  return false;
}
async function save() {
  const st = S, d0 = draft;
  S.busy = "save";   // no changes while saving: they would race the Save
  drawDraft(); drawPane("cat"); drawPane("con"); drawGroups();
  const done = () => { if (S !== st) return; S.busy = ""; drawDraft(); drawPane("cat"); drawPane("con"); drawGroups(); };
  // Save works on the server's copy: the last change may still be on its way.
  if (!(await flushDraft())) {
    if (S !== st) return;
    done();
    if (draft !== d0) toast("Not saved", "The changes were edited in another window; showing the latest. Check them and press Save again.", "warn");
    else toast("Not saved yet", "The changes are still being kept on the server. Try again in a moment.", "warn");
    return;
  }
  try {
    const r = await api.ondemandSave({ rev: d0.rev });
    if (S !== st) return;
    for (const d of DESTS) S[FIELD[d]] = {};
    d0.rev = r.rev; d0.sent = draftText(); d0.duplicates = 0;
    const bits = [];
    if (r.added) bits.push(`${fmtInt(r.added)} added to Channels DVR`);
    if (r.removed) bits.push(`${fmtInt(r.removed)} removed from Channels DVR`);
    for (const d of ["plex", "jellyfin", "emby"]) {
      if (r[`${d}_added`]) bits.push(`${fmtInt(r[`${d}_added`])} added to ${DEST_NAME[d]}`);
      if (r[`${d}_removed`]) bits.push(`${fmtInt(r[`${d}_removed`])} removed from ${DEST_NAME[d]}`);
    }
    toast(bits.length ? `Saved: ${bits.join(", ")}` : "Saved", [r.added ? "Hand-picked titles go to Channels DVR ahead of any Add all import, usually within a minute." : "", r.plex_added ? "Plex shows them at its next refresh." : "", r.jellyfin_added ? "Jellyfin shows them after its library scan." : "", r.emby_added ? "Emby shows them after its library scan." : "", ...(r.notes || [])].filter(Boolean).join(" "), "ok", 7000);
    clearSelections();
    await loadFrame();
    if (S !== st) return;
    done();
    drawStatus();
    loadBoth();
  } catch (e) {
    if (S !== st) return;
    if (e?.status === 409) {
      await loadDraft();
      if (S !== st) return;
      clearSelections(); S.busy = ""; render(); loadBoth();
      toast("Not saved", "The changes were edited in another window; showing the latest. Check them and press Save again.", "warn");
    } else { done(); toastError("Could not save", e); }
  }
}
