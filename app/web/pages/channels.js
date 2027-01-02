// Channels: the main screen. Catalog on the left, one row per channel with Guide and Backups cells,
// one-click Auto-match that fills pending suggestions, and "Save checked" to save them in one request. Unsaved
// suggestions (checks included) are kept on the server until you Save or Discard them; nothing is applied for you.
import { api, ApiError } from "../api.js";
import { newDraft, keepOnServer } from "../autosave.js";
import { isRowClick, keepShiftClickFromSelectingText, rangeKeys, keyToggle, refocus, setPageBox, SELECT_ALL_LABEL } from "../selection.js";
import { $, $$, esc, icon, toast, toastError, openModal, confirmDialog, logo, cached, emptyState, skeletonRows, debounce, busy, switchHtml, checkHtml, signInBadge, confidenceHtml, fmtInt, fmtAgo, can } from "../ui.js";
import { loadProviders, loadLineups, loadConfig, invalidate, normalizeGroups, normalizePage, providerName, pct, HIGH, LOW } from "../state.js";
import { TABS, REASONS, tabRows, tabCounts, tabChannels, tabWith, rangeIds, numberClashes, pillsHtml, rowBadge, planUseFirst, gridRowHtml, isPlayable, liveBackups, effectiveFirst, providerRank } from "./lineupview.js";

const PER_PAGE = 100;

let S; // page state
let root;

// The List/Grid choice, kept across visits; anything but "grid" reads as list. Narrow screens render the list
// whatever this says (see gridOn).
function storedViewMode() {
  try { return localStorage.getItem("coax.channels.view") === "grid" ? "grid" : "list"; } catch { return "list"; }
}

function freshState() {
  return {
    channels: [],
    providers: [],
    lineups: [],
    config: null,
    selected: new Set(),
    pending: new Map(), // id -> {guide: {cands, idx, checked, skipped}, backups: [{..., checked}]}
    filter: "all",
    lineup: "",
    group: "",
    sort: "dvr",
    tab: "dvr",
    mode: storedViewMode(),
    view: undefined,   // the lineup view (/api/lineupview): undefined until read, null when it could not be read
    q: "",
    cat: { open: false, provider: "", group: "", q: "", offset: 0, total: 0, items: [], selected: new Map(), loading: false, groups: [], anchor: null },
    loading: true,
  };
}

export async function mount(el) {
  root = el;
  S = freshState();
  const st = S;
  S.narrow = matchMedia("(max-width: 900px)");
  S.narrow.addEventListener("change", onNarrow);
  rowDrag = false;
  selAnchor = null;   // a Shift range anchors only within this visit
  draft = newDraft({ job: null });
  renderFrame();
  if (await reload()) { await loadDraft(); if (S === st) renderFrame(); }
  if (S !== st) return;   // abandoned mount: the visit that owns the page now does its own catalog work
  offerUnsaved();
  watchAutoMatch();
  loadCatalogGroups().then(() => { if (S === st) loadCatalog(); });
}
export function unmount() { clearTimeout(amTimer); clearTimeout(viewTimer); document.removeEventListener("visibilitychange", onFollowVisible); followSt = null; shellInert(false); S?.narrow?.removeEventListener("change", onNarrow); S = null; }
// Crossing 900 px flips between the grid and the list (a stored grid choice still lists on a phone).
function onNarrow() { renderFrame(); }

// ---------- Unsaved suggestions ----------
// S.pending is kept on the server as you work, checks included, so a reload, another device or a restart never
// loses it. It is only a holding area: nothing reaches a channel until you press Save. `rev` stops a stale page
// (another tab) from overwriting newer work; on a conflict the page takes the server's copy.
let draft = newDraft({ job: null });
const jsonOf = (m) => JSON.stringify([...m].sort((a, b) => a[0] - b[0]));
const pendingJson = () => jsonOf(S.pending);
async function loadDraft() {
  if (!S?.channelsLoaded) return;   // never filter the server copy against a channel list that failed to load
  const st = S;
  let d;
  try { d = await api.suggestions(); } catch (e) {
    // Retry (Dec 2026 review): without the retry, draft.loaded stayed false forever,
    // saveDraft no-opped, and the pending bar promised "kept" for changes that existed only in this tab.
    if (S !== st) return;
    if (!draft.warned) { draft.warned = true; toastError("Could not load unsaved suggestions; retrying", e); }
    setTimeout(async () => {
      if (S !== st || draft.loaded) return;
      await loadDraft();
      if (S === st && draft.loaded) renderFrame();   // recovered suggestions become visible at once
    }, 5000);
    return;
  }
  if (S !== st) return;
  const all = new Map(Object.entries(d.pending || {}).map(([k, v]) => [Number(k), v]));
  S.pending = new Map([...all].filter(([id]) => chById(id)).map(([id, p]) => [id, structuredClone(p)]));
  settleHeld(true);   // loadDraft always follows a reload()
  draft = newDraft({ loaded: true, rev: d.rev || 0, job: d.job_id || null, sent: draftKey(jsonOf(all), d.job_id) });
  saveDraft();   // drops suggestions for channels deleted since (a no-op when nothing changed)
}
// Held suggestions that no longer apply: a guide saved since (here or on another device) or "left as is", and
// backups the channel already has. Run after the channel list is (re)loaded; afterReload also drops backups from a
// provider deleted since (S.providers is fresh only right after reload(); the server drops them on delete anyway).
function settleHeld(afterReload = false) {
  for (const [id, p] of [...S.pending]) {
    const c = chById(id);
    // An event channel takes no station and no backups from Auto-match (its streams come from the game it resolves
    // to): what was held before its group was tagged is dropped.
    if (!c || c.event) { S.pending.delete(id); continue; }
    // Only touch what changes, so a page opening never rewrites (and re-versions) an unchanged copy.
    if (p.guide?.cands?.length && (hasGuide(c) || leftAsIs(c))) p.guide = null;
    const own = new Set((c.streams || []).map(refKey));
    // Drop backups the channel already has, and backups from a provider that was deleted (they cannot be saved).
    const gone = (b) => own.has(refKey(b)) || (afterReload && S.providers.length && !S.providers.some((x) => x.id === b.provider));
    if (p.backups?.some(gone)) p.backups = p.backups.filter((b) => !gone(b));
    if (!p.guide?.cands?.length && !p.backups?.length) S.pending.delete(id);
  }
}
function saveDraft() {
  if (!S || !draft.loaded) return;
  const st = S, d = draft, job = draft.job;
  keepOnServer(d, draftKey(pendingJson(), job), {
    what: "unsaved suggestions",
    send: (rev) => api.saveSuggestions({ rev, job_id: job, pending: Object.fromEntries(S.pending) }),
    alive: () => S === st,
    current: () => d === draft,
    retry: saveDraft,
    conflict: async () => {
      // Newer work exists elsewhere: refresh the channels first (new channels from another device must not be
      // treated as deleted), then take the server copy.
      if (await reload()) await loadDraft();
      if (d === draft) return false;   // could not take the server copy: autosave.js tries again later
      if (S === st) { toast("Suggestions updated", "They were changed in another window; showing the latest.", "info"); renderFrame(); watchAutoMatch(); }
      return true;
    },
  });
}
// What the server holds: the suggestions and the Auto-match run they came from.
const draftKey = (json, job) => JSON.stringify([json, job || null]);

async function reload(quiet = false) {
  const st = S;   // a reload finishing after the page changed underneath it applies nothing
  const seq = ++reloadSeq;   // nor does an older reload landing after a newer one
  let ok = false;
  try {
    const [channels, providers, lineups, config] = await Promise.all([
      api.listChannels(),
      loadProviders(true).catch(() => []),
      loadLineups(true).catch(() => []),
      loadConfig(true).catch(() => null),
    ]);
    if (!S || S !== st || seq !== reloadSeq) return null;   // superseded: applies nothing, not a failure
    S.channels = channels;
    S.providers = providers;
    setLineups(lineups);
    S.config = config;
    S.channelsLoaded = ok = true;
    if (draft.loaded) settleHeld(true);   // before drawing, so rows and held suggestions always match
  } catch (e) {
    if (!quiet && S === st && seq === reloadSeq) toastError("Could not load channels", e);
  }
  if (!S || S !== st || seq !== reloadSeq) return null;
  S.loading = false;
  renderFrame();
  if (ok) loadView(0, quiet);
  return ok;
}

// The lineup view is read on its own: a slow or dead Channels DVR never holds up the channel list or a save. Until
// the first answer the page lists coax's channels in coax order; later answers replace the old view in place. A failed
// read leaves the Coax order list.
let viewSeq = 0;
let viewTimer = null;
let reloadSeq = 0;
// A save's first view read can race the automatic Channels DVR push (debounced, then a round trip):
// it would compare the new coax output with the old DVR state and leave a stale "DVR differs".
// Two bounded rechecks 6 s apart, starting only once each read settles, clear it once the push
// (and the server's cache drop) has landed; a new read cancels a pending recheck, so an earlier
// save's timer can never supersede a later save's read. After the rechecks, the view follows
// live game rows on a 300 s timer (the syncer's tick): games start and end with the clock
// while the page stays open. The timer pauses while the tab is hidden (refreshing the moment
// it is shown again), so a background tab never keeps loading the server.
let followSt = null;
function onFollowVisible() {
  if (document.hidden) return;   // still hidden: keep listening for the show (registered at arm time)
  document.removeEventListener("visibilitychange", onFollowVisible);
  if (S !== followSt) return;
  clearTimeout(viewTimer);
  loadView(2, false, true);
}
function armViewFollow(st) {
  followSt = st;
  document.addEventListener("visibilitychange", onFollowVisible);   // at arm time, so a hide/show between polls refreshes on return
  clearTimeout(viewTimer);
  viewTimer = setTimeout(() => {
    if (S !== st) return;
    if (document.hidden) {
      armViewFollow(st);
      return;
    }
    loadView(2, false, true);
  }, 300000);
}
async function loadView(depth = 0, quiet = false, follow = false) {
  if (!S) return;   // a save that lands after leaving the page must not read state that is gone
  const st = S, seq = ++viewSeq;
  clearTimeout(viewTimer);   // a pending recheck from an earlier read must not supersede this one
  let v = null, failed = false;
  try { v = await api.lineupView(); } catch (e) {
    if (S !== st || seq !== viewSeq) return;
    failed = true;
    if (depth === 0 && S.view !== null && !quiet) toastError("Could not read the lineup", e);
  }
  if (S !== st || seq !== viewSeq) return;
  // Bounded rechecks (6s apart, two of them) start only now that this read has settled: a round
  // trip slower than the recheck interval must not supersede (and discard) its own answer before
  // the rechecks run. depth comes only from this timer chain. The last recheck instead re-arms
  // on the slow follow above, so game rows keep moving while the page is open.
  // Only differences a push can resolve keep the recheck chain going: row diffs, and extras of
  // switched-on lineups from parts they still serve (retired or switched-off extras never clear).
  const onLineups = new Set((v?.lineups || []).map((l) => l.id));
  const stillDiffers = !failed && v && ((v.rows || []).some((r) => r.diff?.length)
    || (v.extra || []).some((x) => !x.retired && onLineups.has(x.lineup)));
  if (depth < 2 || (depth < 10 && stillDiffers)) {
    clearTimeout(viewTimer);
    viewTimer = setTimeout(() => {
      if (S !== st) return;
      if (depth >= 2 && document.hidden) {
        document.addEventListener("visibilitychange", onFollowVisible);   // resume at once when shown, not at the next timer
        armViewFollow(st);
        return;
      }
      loadView(depth + 1);
    }, 6000);
  } else {
    armViewFollow(st);
  }
  if (failed && (depth > 0 || S.view?.checked)) {
    if (S.view?.checked && !S.view.stale) { S.view = {...S.view, stale: true}; renderView(); }   // a dead read must not leave a "current" comparison
    await refreshRecords();   // Coax's own records stay current even when the view request itself failed
    return;   // a failed read (background, or foreground with a checked view to keep) keeps the last good view
  }
  // A follow read can disagree with this page's channel list (a channel added, deleted or
  // enabled/disabled elsewhere; tabRows joins by id and renders S.channels, so any of those
  // would drop, strand or misstate a row): refresh through reload(), which replaces the list
  // with its held-suggestion reconciliation and reads the view again itself. Gated to depth
  // >= 2 (the follow and its capped recheck chain) so reload()'s own depth-0 read cannot loop
  // back here; quiet (a flaky server must not toast every 5 minutes), and once per mismatch
  // set (a channel the server never lists in a view would otherwise reload every follow).
  if (!failed && v && depth >= 2 && S.channels) {
    const nowIds = new Set();
    for (const r of v.rows || []) if (r.channel != null) nowIds.add(r.channel);
    for (const k of Object.keys(v.not_sent || {})) nowIds.add(Number(k));
    const byId = new Map(S.channels.map((c) => [c.id, c]));
    // Tokens, not bare ids: the same channel flipping enabled state or name again must not read
    // as the already-reconciled mismatch (its token differs), while a persistent mismatch (a
    // channel the view never lists) keeps one key and reloads once. Enabled state is read from
    // the view's reason: "off" is reached only for a channel the server has disabled, and every
    // other listed state (a row, no_lineup, lineups_off, providers_off) only for an enabled one;
    // "event" masks it (source-only channels keep the local copy's state).
    const tokens = new Set();
    for (const id of nowIds) if (!byId.has(id)) tokens.add(`a${id}`);
    for (const c of S.channels) {
      const reason = v.not_sent?.[String(c.id)];
      if (!nowIds.has(c.id)) tokens.add(`r${c.id}`);
      else if (c.enabled !== false && reason === "off") tokens.add(`off${c.id}`);
      else if (c.enabled === false && reason !== "off" && reason !== "event") tokens.add(`on${c.id}`);
    }
    for (const r of v.rows || []) {
      const c = r.channel != null ? byId.get(r.channel) : null;
      if (c && c.name !== r.name) tokens.add(`n${r.channel}:${r.name}`);
    }
    const key = [...tokens].sort().join(",");
    if (!tokens.size) st._reconcileKey = "";   // clean again: a later identical change reconciles afresh
    else if (key !== st._reconcileKey) {
      const ok = await reload(true);
      if (ok) { st._reconcileKey = key; return; }
      if (S !== st || seq !== viewSeq) return;
      if (v.checked || v.dvr_off || !S.view?.checked) { S.view = v; renderView(); }   // never replace a checked view with an unchecked one (DVR off clears it)
      else {
        const diffByKey = new Map((S.view.rows || []).map((r) => [r.key, r.diff]));
        S.view = {...v, checked: true, checked_at: S.view.checked_at, stale: true, others: S.view.others || v.others, extra: S.view.extra || v.extra,
                  rows: (v.rows || []).map((r) => diffByKey.has(r.key) ? {...r, diff: diffByKey.get(r.key)} : r)};
        renderView();
      }
      return;   // the reload failed: keep this view, retry next follow
    }
  }
  // An unchecked read (the DVR read failed server-side) must not replace a good comparison:
  // keep the last check's diffs, take this response's current Coax rows and not_sent, label the
  // comparison historical, arm one 6 s recheck per streak, and apply a checked view again only
  // once a read checks out.
  // The slow follow's record refresh, on either path: an outage must not freeze Coax's own rows.
  // Everything loads first and applies together, so a superseded refresh leaves nothing half-applied.
  async function refreshRecords() {
    if (!follow || S !== st) return;
    try {
      const chans = await api.listChannels();
      let provs = null, lus = null;
      try { provs = await loadProviders(true); } catch { /* keep the provider list */ }
      try { lus = await loadLineups(true); } catch { /* keep the lineup list */ }
      if (S !== st || seq !== viewSeq) return;   // a newer read/reload owns the page now: apply nothing stale
      S.channels = chans;
      if (provs) S.providers = provs;
      if (lus) setLineups(lus);
      if (draft.loaded) { settleHeld(true); refreshPendingBar(); }   // as reload() does, bar and draft included
      renderView();
    } catch { /* keep the current list; the next follow retries */ }
  }
  if (!failed && v && !v.checked && S.view?.checked && !v.dvr_off) {
    const diffByKey = new Map((S.view.rows || []).map((r) => [r.key, r.diff]));
    S.view = {...v, checked: true, checked_at: S.view.checked_at, stale: true, others: S.view.others || v.others, extra: S.view.extra || v.extra,
              rows: (v.rows || []).map((r) => diffByKey.has(r.key) ? {...r, diff: diffByKey.get(r.key)} : r)};
    renderView();   // repaint the header now (stale label, no Sync) over the current Coax rows
    if (!st._uncheckedRearm) {
      st._uncheckedRearm = true;
      clearTimeout(viewTimer);
      viewTimer = setTimeout(() => { if (S === st) loadView(2); }, 6000);
    }
    await refreshRecords();   // Coax's own rows stay current while the DVR comparison is historical
    return;
  }
  if (v?.checked) st._uncheckedRearm = false;
  S.view = v;
  renderView();
  // The slow follow also refreshes the channel records (and providers) themselves (stream order
  // and playability can change elsewhere without any id, enabled state or name changing),
  // quietly and only here, so the 6 s recheck chains never carry this extra read.
  await refreshRecords();
}
// One signature for both frame paths: the frame is rebuilt only when the effective grid (mode, the
// other-tuners tab, the switched-on providers) actually changed, never because the two formats differed.
function frameSignature() {
  return `${gridOn()}|${othersTab() ? "others" : ""}|${onProviders().map((p) => p.id).join(",")}`;
}
function renderView() {
  // Grid headings belong to the frame: when the effective grid flips (tab or width), rebuild it whole.
  const gridSig = frameSignature();
  if (S.frameGrid !== gridSig) { S.frameGrid = gridSig; renderFrame(); return; }
  normalizeFilters();
  const keep = captureFrameFocus();
  const head = $("#lvHead", root), so = $("#sortSel", root), cs = $(".counters", root);
  const set = (el, html) => { if (el && el.lastHtml !== html) { el.innerHTML = html; el.lastHtml = html; } };
  set(head, viewHeadHtml());
  set(so, sortOpts());
  // The frame may stay while lineups/groups change elsewhere: rebuild both pickers' options
  // (keeping the current selection) so a new lineup or group is offered without a full reload.
  const lineupSel = $("#lineupFilter", root);
  if (lineupSel) {
    lineupSel.hidden = S.lineups.filter((l) => l.enabled !== false).length < 2;
    lineupSel.innerHTML = `<option value="">All lineups</option>` + S.lineups.map((l) => `<option value="${esc(l.id)}" ${l.id === S.lineup ? "selected" : ""}>${esc(l.name || l.id)}</option>`).join("");
  }
  const groupSel = $("#groupFilter", root);
  if (groupSel) { const want = S.group || ""; groupSel.innerHTML = groupOpts(); groupSel.value = want; }
  if (cs) {
    const html = countersHtml(counters());
    if (cs.lastHtml !== html) {
      cs.outerHTML = html;
      const nc = $(".counters", root);
      if (nc) nc.lastHtml = html;
    }
  }
  const tb = $(".toolbar", root);
  if (tb) tb.style.display = othersTab() ? "none" : "";
  // normalizeFilters may have just reset the filter (a tab switch): keep the pressed buttons honest.
  for (const b of $$("[data-filter]", root)) b.setAttribute("aria-pressed", String(b.dataset.filter === S.filter));
  syncSelectionBar();
  renderRows();
  restoreFrameFocus(keep);
}

// ---------- Derived ----------
const chById = (id) => S?.channels?.find((c) => c.id === id);   // null-safe: a save completing after unmount must not throw (the server already committed)
// Backups that can actually play: distinct enabled streams still in the catalog, after the first
// (liveBackups is lineupview.js's, shared with the row badge so the two counts cannot drift).
// Unsaved Auto-match suggestions on this channel (a guide station or backup streams), sure ones included.
// So is a doubtful match of a lineup's Match button: added switched off, to review until switched on or left as is.
const hasSuggestions = (c) => { const p = S.pending.get(c.id); return !!(p && (p.guide?.cands?.length || p.backups?.length)) || (!!c.lineup_match && c.enabled === false && !(c.guide || {}).reviewed); };
const leftAsIs = (c) => !!(c.guide || {}).reviewed;
// Which guide a channel needs, from its lineups: a Gracenote-only lineup needs a station ID,
// an XMLTV-only lineup needs an XMLTV ID, anything else is happy with either.
function guideNeed(c) {
  const ls = lineupsOf(c).map((id) => S.lineups.find((l) => l.id === id)).filter(Boolean);
  if (ls.length && ls.every((l) => l.guide === "gracenote")) return "gracenote";
  if (ls.length && ls.every((l) => l.guide === "xmltv")) return "xmltv";
  return "either";
}
// A usable guide for the lineups this channel is in.
const hasGuide = (c) => {
  if (c.event) return true;   // event channels: coax writes the guide itself
  const g = c.guide || {};
  const need = guideNeed(c);
  if (need === "gracenote") return !!g.station_id;
  if (need === "xmltv") return !!g.xmltv_id;
  // Otherwise the channel's own mode decides: a provider tvg-id beside an unmatched Gracenote channel is only
  // a hint for Auto-match, not a guide.
  return g.mode === "gracenote" ? !!g.station_id : g.mode === "xmltv" ? !!g.xmltv_id : false;
};
// Unmatched = no saved guide, unless you left it as is (a suggestion is not a guide until it is saved).
const unmatched = (c) => !hasGuide(c) && !leftAsIs(c);
// Needs attention = suggestions to review, or no guide. Missing backups have their own filter.
const needsAttention = (c) => hasSuggestions(c) || unmatched(c);
function lineupsOf(c) {
  if (Array.isArray(c.lineups)) return c.lineups;
  return S.lineups.filter((l) => (l.channels || []).includes(c.id)).map((l) => l.id);
}
// Gracenote is skipped when every lineup the channel belongs to takes its guide from XMLTV.
function xmltvOnly(c) {
  const ls = lineupsOf(c).map((id) => S.lineups.find((l) => l.id === id)).filter(Boolean);
  return ls.length > 0 && ls.every((l) => l.guide === "xmltv");
}
// The lineup and group pickers set the scope; the counters count within it.
// Providers switched off on the Providers page are hidden here, with every channel whose streams are all on them.
// S.providers keeps them so names and held suggestions still resolve.
// Lineups switched off are hidden too, with every channel that is only in lineups switched off: no channels can
// be added to them (the server keeps their members). S.offLineups holds their ids.
function setLineups(ls) {
  S.lineups = ls.filter((l) => l.enabled !== false);
  S.offLineups = new Set(ls.filter((l) => l.enabled === false).map((l) => l.id));
  S.lineupNames = Object.fromEntries(ls.map((l) => [l.id, l.name || l.id]));
}
const onProviders = () => S.providers.filter((p) => p.enabled !== false);
const offOnly = (c) => {
  const ls = lineupsOf(c);
  if (S.offLineups?.size && ls.length && ls.every((id) => S.offLineups.has(id))) return true;
  const off = new Set(S.providers.filter((p) => p.enabled === false).map((p) => p.id));
  return off.size > 0 && (c.streams || []).length > 0 && c.streams.every((r) => off.has(r.provider));
};
const inScope = (c) => !offOnly(c) && (!S.lineup || lineupsOf(c).includes(S.lineup)) && (!S.group || (c.group || "") === S.group);
function othersTab() { return !!(S.view && S.tab === "others"); }
// The channels the counters count: those of the tab on screen (lineup and group applied), or, without a view, every
// channel in scope. Other tuners holds no coax channel.
function scope() {
  if (!S.view) return S.channels.filter(inScope);
  if (S.tab === "others") return [];
  return tabChannels(S.tab, S.view, S.channels, S.lineup).filter((c) => !S.group || (c.group || "") === S.group);
}
// To review, on a tab that holds suggestions when the one on screen has none (after Auto-match, or a counter click).
function showReview() {
  S.filter = "review";
  if (S.view && !scope().some(hasSuggestions)) S.tab = tabWith(S.view, S.channels, S.lineup, hasSuggestions, S.group) || S.tab;
}
// The rows on screen: the tab's rows of the lineup view (a channel in two lineups is two rows), or, without a view,
// every channel in scope. Filters, search and group apply to every tab but Other tuners; a game channel has no group
// and nothing to review, so only search finds it.
function visibleEntries() {
  if (!S.view) return S.channels.filter((c) => inScope(c) && passes(c)).sort(sorter(effectiveSort())).map((c) => ({ key: `ch:${c.id}`, channel: c, row: null, reason: "" }));
  const rows = tabRows(S.tab, S.view, S.channels, S.lineup);
  if (S.tab === "others") return rows;
  const words = S.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return sortEntries(rows.filter((e) => (e.channel ? (!S.group || (e.channel.group || "") === S.group) && passes(e.channel, e.row?.number)
    : S.filter === "all" && !S.group && words.every((w) => `${e.row.number} ${e.row.name}`.toLowerCase().includes(w)))));
}
// DVR number sorts by the number the lineup sends, rows without one last; Coax order puts game channels last.
function sortEntries(list) {
  const mode = effectiveSort();
  if (mode === "dvr") {
    const num = (v) => { const n = parseFloat(v); return Number.isFinite(n) ? n : Infinity; };
    return list.slice().sort((a, b) => num(a.row?.number) - num(b.row?.number));
  }
  if (mode === "manual") {
    const at = new Map(S.channels.map((c, i) => [c.id, i]));
    return list.slice().sort((a, b) => (at.get(a.channel?.id) ?? 1e9) - (at.get(b.channel?.id) ?? 1e9));
  }
  const f = sorter(mode), as = (e) => e.channel || { name: e.row?.name };
  return list.slice().sort((a, b) => f(as(a), as(b)));
}
// The channels on screen, once each, in order: what selection, Auto-match and the guide's "next" act on.
const visibleChannels = () => [...new Set(visibleEntries().map((e) => e.channel).filter(Boolean))];
function passes(c, rowNumber = "") {
  const words = S.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (S.filter === "attention" && !needsAttention(c)) return false;
  if (S.filter === "unmatched" && !unmatched(c)) return false;
  if (S.filter === "nobackups" && liveBackups(c).length) return false;
  if (S.filter === "review" && !hasSuggestions(c)) return false;
  if (S.filter === "left" && !leftAsIs(c)) return false;
  if (S.filter === "missing" && !c.missing_streams) return false;
  if (words.length) {
    // The row's own number too: a lineup may send a different one (a start number, a TV lineup's).
    const hay = `${rowNumber} ${c.number} ${c.tv_number || ""} ${c.name} ${c.group} ${c.guide?.station_id || ""} ${c.guide?.xmltv_id || ""}`.toLowerCase();
    if (!words.every((w) => hay.includes(w))) return false;
  }
  return true;
}
// The sort actually in effect: DVR-number order needs the lineup view, so while it is unavailable
// (not yet read, or a failed read) Coax order shows instead — without rewriting the chosen mode,
// so a later successful read restores it (and an explicit Coax choice is never overridden).
function effectiveSort() {
  return S.sort === "dvr" && !S.view?.checked ? "manual" : S.sort;
}
function sorter(mode) {
  const num = (v) => { const n = parseFloat(v); return Number.isFinite(n) ? n : Infinity; };
  const byName = (a, b) => String(a.name || "").localeCompare(String(b.name || ""), undefined, { sensitivity: "base", numeric: true });
  if (mode === "alpha") return byName;
  if (mode === "provider") return (a, b) => (num(a.provider_num) - num(b.provider_num)) || byName(a, b);
  return () => 0;
}
function counters() {
  const all = scope();
  return {
    total: all.length,
    enabled: all.filter((c) => c.enabled !== false).length,
    guide: all.filter(hasGuide).length,
    backups: all.filter((c) => liveBackups(c).length).length,
    missing: all.filter((c) => c.missing_streams).length,
    review: all.filter(hasSuggestions).length,
    checked: pendingCheckedCount(),   // Save applies every checked suggestion, whatever the scope
  };
}
function pendingCheckedCount() {
  let n = 0;
  for (const p of S.pending.values()) {
    if (p.guide && p.guide.checked && p.guide.cands?.length) n++;
    n += (p.backups || []).filter((b) => b.checked).length;
  }
  return n;
}

// ---------- Frame ----------
function frameFocusSig(a) {
  if (!a || !a.hasAttribute) return null;
  if (a.id) return sigFor(`#${CSS.escape(a.id)}`, a);
  const tr = a.closest?.("tr[data-id]");
  const ctl = ["data-tab", "data-filter", "data-act", "data-sel", "data-num", "data-enabled", "data-drag", "data-bcheck", "data-gcheck", "data-cat-provider", "data-cat-group", "data-cat-all", "data-check-all", "data-k", "data-mode", "data-grid-first", "data-grid-add", "data-ch-q"].find((n) => a.hasAttribute(n));
  if (!ctl) {
    const href = a.getAttribute?.("href");
    return href ? sigFor(`a[href="${CSS.escape(href)}"]`, a) : null;
  }
  // A channel in two lineups is two rows: name the row by its key, or restoring lands on the first one.
  const scope = tr?.dataset.key ? `tr[data-key="${CSS.escape(tr.dataset.key)}"] `
    : tr ? `tr[data-id="${CSS.escape(tr.dataset.id)}"] `
    : a.closest?.(".cat-panel") ? ".cat-panel "
    : a.closest?.(".counters") ? ".counters "
    : a.closest?.(".page-head") ? ".page-head "
    : a.closest?.(".selection-bar") ? ".selection-bar "   // the selection bar's Auto-match is not the page head's
    : a.closest?.(".phone-select-all") ? ".phone-select-all "   // the two Select all boxes share one attribute:
    : a.closest?.(".table-wrap") ? ".table-wrap "             // name each by its own region, or restore lands on the hidden one
    : a.closest?.(".toolbar") ? ".toolbar " : "";
  // One Sync per lineup, one grid cell per provider and stream: controls distinguished only by a second
  // attribute name that attribute too, or restoring focus would land on the first of their kind.
  const extra = ["data-lineup", "data-provider", "data-stream"]
    .filter((n) => n !== ctl && a.hasAttribute(n))
    .map((n) => `[${n}="${CSS.escape(a.getAttribute(n) ?? "")}"]`).join("");
  return sigFor(`${scope}[${ctl}="${CSS.escape(a.getAttribute(ctl) ?? "")}"]${extra}`, a);
}
function sigFor(sel, a) {
  const typed = a.tagName === "INPUT" && a.value !== a.defaultValue;
  return { sel, value: a.value, typed, start: a.selectionStart, end: a.selectionEnd };
}
function captureFrameFocus() {
  const a = document.activeElement;
  return a && root?.contains?.(a) ? frameFocusSig(a) : null;
}
function restoreFrameFocus(sig) {
  if (!sig?.sel) return false;
  const shown = (e) => !e.disabled && (typeof e.getClientRects !== "function" || e.getClientRects().length > 0);
  let el = root?.querySelector(sig.sel);
  if (el && !shown(el)) {
    // The control exists but is hidden at this width (the desktop Select all below 600px, the phone
    // one above it): focus its visible counterpart in the other region instead of reporting a
    // restore that lands nowhere. The signature's region prefix names the counterpart.
    const alt = sig.sel.replace(/^\.(phone-select-all|table-wrap) /, (m, s) => s === "phone-select-all" ? ".table-wrap " : ".phone-select-all ");
    const other = alt !== sig.sel ? root?.querySelector(alt) : null;
    el = other && shown(other) ? other : null;
  }
  if (!el) {
    // Focus was inside the catalog panel and its control has no replacement (Retry while a reload is
    // in flight): land on the search, so focus (and the panel's Escape/Tab trap) stays in the dialog.
    if (sig.sel.startsWith(".cat-panel")) {
      const q = root?.querySelector("#catQ");
      if (q) { q.focus({ preventScroll: true }); return true; }
    }
    return false;
  }
  if (sig.typed) el.value = sig.value;
  el.focus({ preventScroll: true });
  if (sig.typed && sig.start != null) { try { el.setSelectionRange(sig.start, sig.end); } catch {} }
  return true;
}
// The signature to restore after a grid-cell save and reload: a "+" cell is now the filled cell it became
// (same provider and stream extras), a filled cell's signature is unchanged.
function postSaveFocusSig(sig) {
  if (!sig?.sel) return sig;
  return sig.sel.includes("[data-grid-add=") ? {...sig, sel: sig.sel.replace("[data-grid-add=", "[data-grid-first=")} : sig;
}
function renderFrame() {
  if (!S) return;
  if (rowDrag) { S._frameOwed = true; return; }   // a rebuild would strand the drag on a fresh table body
  normalizeFilters();
  saveDraft();
  const keep = captureFrameFocus();
  const tw = $(".table-wrap", root);
  const keepScroll = { table: tw ? tw.scrollTop : 0, left: tw ? tw.scrollLeft : 0, win: window.scrollY };
  renderFrameInner();
  const tw2 = $(".table-wrap", root);
  if (tw2) { tw2.scrollTop = keepScroll.table; tw2.scrollLeft = keepScroll.left; }
  window.scrollTo(0, keepScroll.win);
  restoreFrameFocus(keep);
}
// A filter whose rows are all gone falls back to All, and a group that no longer exists is cleared, so the page
// never sits on an empty, unhighlighted filter.
function normalizeFilters() {
  if (S.filter === "review" && !scope().some(hasSuggestions)) {
    showReview();   // a view refresh may have moved the last suggestion to another tab: follow it there
    if (!scope().some(hasSuggestions)) S.filter = "all";
  }
  if (S.filter === "missing" && !scope().some((c) => c.missing_streams)) S.filter = "all";
  if (S.group && !S.channels.some((c) => (c.group || "") === S.group)) S.group = "";
  if (S.lineup && (S.lineups.filter((l) => l.enabled !== false).length < 2 || !S.lineups.some((l) => l.id === S.lineup))) S.lineup = "";
}
function clearFilters() {
  S.filter = "all"; S.q = ""; S.lineup = ""; S.group = ""; S.tab = "dvr";
}
function renderFrameInner() {
  S.frameGrid = frameSignature();
  const k = counters();
  const lineupOpts = S.lineups.map((l) => `<option value="${esc(l.id)}" ${S.lineup === l.id ? "selected" : ""}>${esc(l.name)}</option>`).join("");
  // The catalog panel is modal (aria-modal, focus trapped by onCatalogKey): the page behind it is inert
  // while it is open, on desktop too, and live again when the panel closes (the panel's own close button).
  root.innerHTML = `
  <div class="page-head" ${S.cat.open ? "inert" : ""}>
    <div>
      <div class="eyebrow">Channel setup</div>
      <h1>Channels</h1>
      <p class="sub">Pick streams, match the guide and attach backups in one pass.</p>
    </div>
    <div class="page-actions">
      <button class="btn" data-act="toggle-catalog" aria-pressed="${S.cat.open}">${icon("plus")}Add channels</button>
      <button class="btn" data-act="autonumber">${icon("hash")}Auto-number</button>
      <button class="btn btn-primary" data-act="automatch" title="Suggests a guide match (Gracenote) and backup streams (similar channels from your providers) for the selected rows, or all those shown in this tab">${icon("wand")}Auto-match</button>
    </div>
  </div>
  ${S.config && !(S.config.server?.base_url || "").trim() ? `<div class="callout" style="margin-bottom:14px" ${S.cat.open ? "inert" : ""}>${icon("alert")}<div><b>Set the Base URL first.</b> Channels DVR needs it to reach coax. ${can("admin") ? `<a href="#/settings/general">Open Settings</a>` : "An admin sets it in Settings."}</div></div>` : ""}
  ${S.cat.open ? `<div inert>${countersHtml(k)}</div>` : countersHtml(k)}
  <div class="setup">
    ${S.cat.open ? `<section class="card catalog cat-panel" role="dialog" aria-modal="true" aria-label="Add channels">${catalogHtml()}</section>` : ""}
    <section class="card channels-card" aria-label="Channels" ${S.cat.open ? "inert" : ""}>
      <div id="lvHead">${viewHeadHtml()}</div>
      <div class="toolbar" ${othersTab() ? 'style="display:none"' : ""}>
        <label class="search" style="flex:1 1 180px"><span class="sr-only">Filter channels</span>${icon("search")}<input class="input input-sm" data-search data-ch-q placeholder="Filter channels" value="${esc(S.q)}"><kbd>/</kbd></label>
        <div class="seg" role="group" aria-label="Filter">
          ${segBtn("all", "All")}${segBtn("attention", "Needs attention")}${segBtn("unmatched", "Unmatched guide")}${segBtn("nobackups", "No backups")}${segBtn("review", "To review")}${segBtn("left", "Left as is")}
        </div>
        <span class="spacer"></span>
        <label class="sr-only" for="lineupFilter">Lineup</label>
        <select class="input input-sm" id="lineupFilter" ${S.lineups.filter((l) => l.enabled !== false).length < 2 ? "hidden" : ""} style="width:auto;min-width:130px">${`<option value="">All lineups</option>${lineupOpts}`}</select>
        <label class="sr-only" for="sortSel">Order</label>
        <select class="input input-sm" id="sortSel" style="width:auto" title="Display order">${sortOpts()}</select>
        <div class="seg lv-mode" role="group" aria-label="List or grid">
          <button type="button" data-mode="list" aria-pressed="${S.mode !== "grid"}">List</button>
          <button type="button" data-mode="grid" aria-pressed="${S.mode === "grid"}">Grid</button>
        </div>
        <label class="sr-only" for="groupFilter">Group</label>
        <select class="input input-sm" id="groupFilter" style="width:auto;min-width:130px;max-width:220px">${groupOpts()}</select>
      </div>
      ${S.pending.size ? pendingBar() : ""}
      ${selectionBarVisible() ? selectionBar() : ""}
      ${othersTab() ? "" : `<div class="phone-select-all row">${checkHtml(false, 'data-check-all aria-label="Select all visible"')}<span class="small">Select all visible</span></div>`}
      <div class="table-wrap ch-wrap">
        <table class="table ch-table${gridOn() ? " is-grid" : ""}">
          <thead><tr>
            <th class="w-check">${othersTab() ? "" : checkHtml(false, 'data-check-all aria-label="Select all visible"')}</th>
            <th style="width:28px"><span class="sr-only">Order</span></th>
            <th class="w-num">No.</th>
            <th>Channel</th>
            ${gridOn() ? onProviders().map((p) => `<th class="grid-col"><button type="button" class="grid-head" data-act="grid-head" data-provider="${esc(p.id)}" data-pop="Use ${esc(p.name || p.id)} first" data-pop-sub="On the selected channels">${esc(p.name || p.id)}</button></th>`).join("")
              : `<th style="width:64px">On</th>
            <th style="min-width:170px">Guide</th>
            <th style="min-width:190px">Streams</th>`}
            <th class="w-act"><span class="sr-only">Actions</span></th>
          </tr></thead>
          <tbody id="chBody">${S.loading ? skeletonRows(10, 8) : ""}</tbody>
        </table>
        <div id="chEmpty"></div>
      </div>
    </section>
  </div>`;
  if (!S.loading) renderRows();
  wireFrame();
}
function sortOpts() {
  const opts = [...(S.view?.checked ? [["dvr", "DVR number"]] : []), ["manual", "Coax order"], ["provider", "Provider number"], ["alpha", "A to Z"]];
  return opts.map(([v, label]) => `<option value="${v}" ${effectiveSort() === v ? "selected" : ""}>${label}</option>`).join("");
}
// Tabs with counts, and what Channels DVR said: when it was read, or why not, lineups it does not have, and a Sync
// (the Lineups page's) for every lineup with a difference.
function viewHeadHtml() {
  const v = S.view;
  if (!v) return "";
  const counts = tabCounts(v, S.channels, S.lineup);
  const tabs = TABS.map(([id, label]) => `<button type="button" data-tab="${id}" aria-pressed="${S.tab === id}">${esc(label)} <span class="num faint">${fmtInt(counts[id])}</span></button>`).join("");
  const name = (l) => l.name || l.id;
  const diffs = (l) => v.rows.filter((r) => r.lineup === l.id && r.diff.length).length + v.extra.filter((x) => x.lineup === l.id).length;
  // Sync reloads only the parts a lineup serves now, so it cannot remove a retired part's extras:
  // those still count as differences but must not by themselves offer Sync for the lineup.
  const syncable = (l) => v.rows.filter((r) => r.lineup === l.id && r.diff.length).length
      + v.extra.filter((x) => x.lineup === l.id && !x.retired).length;
  const differing = v.lineups.filter((l) => l.added && diffs(l));
  const syncing = v.stale ? [] : differing.filter((l) => syncable(l));   // a historical comparison offers no Sync
  // Extras of a switched-off lineup (or a part it no longer serves) still sit in Channels DVR: count them,
  // name the lineup, but offer no Sync (syncing would re-add a lineup the user switched off).
  const offLineups = new Map(v.lineups.map((l) => [l.id, l]));
  const offExtras = [...new Set((v.extra || []).map((x) => x.lineup).filter((id) => id && !offLineups.has(id)))];
  const offCount = (v.extra || []).filter((x) => offExtras.includes(x.lineup)).length;
  const n = differing.reduce((sum, l) => sum + diffs(l), 0) + offCount;
  const unadded = v.lineups.filter((l) => !l.added && (!l.refused || l.missing?.length));
  const clean = v.checked && !v.stale && !n && !unadded.length && !(v.lineups || []).some((l) => l.refused || l.numbering_failed || l.over_limit);
  const said = v.checked && v.stale
    ? `Last checked against Channels DVR ${esc(fmtAgo(v.checked_at))}; Channels DVR is not answering now.`
    : v.checked
      ? `Checked against Channels DVR ${esc(fmtAgo(v.checked_at))}.${n ? ` ${fmtInt(n)} difference${n === 1 ? "" : "s"}.` : clean ? " Everything matches." : ""}`
      : `Not checked against Channels DVR${v.error ? `: ${esc(v.error)}` : "."}`;
  const missing = unadded.map((l) => `<span>${esc(name(l))} is not added to Channels DVR.</span>`).join("");
  const stale = offExtras.map((id) => {
    const k = (v.extra || []).filter((x) => x.lineup === id).length;
    const lname = S.lineupNames?.[id] || id;
    return `<span>${fmtInt(k)} channel${k === 1 ? "" : "s"} Channels DVR still has from ${esc(lname)}, which is switched off.</span>`;
  }).join("");
  const sync = syncing.map((l) => `<button class="btn btn-sm" data-act="dvr-sync" data-lineup="${esc(l.id)}" title="Send ${esc(name(l))} to Channels DVR again (as on the Lineups page)">${icon("refresh")}Sync ${esc(name(l))}</button>`).join("");
  const retired = [...new Set((v.extra || []).filter((x) => x.retired && offLineups.has(x.lineup)).map((x) => x.lineup))]
    .map((id) => {
      const xs = (v.extra || []).filter((x) => x.lineup === id && x.retired);
      const parts = [...new Set(xs.map((x) => String(x.retired).toUpperCase()))].join("/");
      return `<span>${fmtInt(xs.length)} channel${xs.length === 1 ? "" : "s"} Channels DVR still has from ${esc(name(offLineups.get(id)))}'s retired ${esc(parts)} source, which Sync cannot remove; delete that source in Channels DVR to clear it.</span>`;
    }).join("");
  const refusedNote = (v.lineups || []).filter((l) => l.refused)
    .map((l) => `<span>${esc(name(l))} shares a Channels DVR source with another lineup, so coax cannot write that part.</span>`).join("");
  const limitNote = v.lineups.filter((l) => l.over_limit)
    .map((l) => `<span>Channels DVR loads only the first ${fmtInt(l.source_limit)} channels per source. ${esc(name(l))} has ${fmtInt(l.over_limit)} beyond that limit. Move them to another lineup.</span>`).join("");
  const numberingNote = (v.lineups || []).filter((l) => l.numbering_failed)
    .map((l) => `<span>${esc(name(l))}'s channel numbers could not be determined, so its comparison is unavailable.</span>`).join("");
  return `<div class="seg lv-tabs" role="group" aria-label="View">${tabs}</div>
    <div class="lv-status small ${v.checked && clean ? "" : "warn"}"><span>${icon(v.checked && clean ? "check" : "alert")} ${said}</span>${missing}${stale}${retired}${refusedNote}${limitNote}${numberingNote}${sync}</div>`;
}
function countersHtml(k) {
  return `<div class="counters ${k.missing ? "five" : ""}">
    ${counter("Channels", k.total, `${fmtInt(k.enabled)} enabled`)}
    ${counter("Guide matched", k.guide, pctOf(k.guide, k.total), "unmatched")}
    ${counter("With backups", k.backups, pctOf(k.backups, k.total), "nobackups")}
    ${counter("To review", k.review, k.review ? `${fmtInt(k.checked)} checked, not saved yet` : S.pending.size ? "on another tab" : "run Auto-match", k.review || S.pending.size ? "review" : "")}
    ${k.missing ? counter("Vanished streams", k.missing, "flagged by refresh", "missing", "bad") : ""}
  </div>`;
}
const pctOf = (a, b) => (b ? `${Math.round((a / b) * 100)}% of channels` : "nothing yet");
function counter(label, value, sub, filter = "", tone = "") {
  return `<button class="card counter ${tone} ${filter && S.filter === filter ? "active" : ""}" ${filter ? `data-filter="${filter}"` : "disabled"}>
    <span class="stat-label">${esc(label)}</span><span class="stat-value">${fmtInt(value)}</span><span class="faint small">${esc(sub)}</span></button>`;
}
const segBtn = (id, label) => `<button type="button" data-filter="${id}" aria-pressed="${S.filter === id}">${esc(label)}</button>`;

function amSummary() {
  let sure = 0, review = 0, backups = 0;
  for (const p of S.pending.values()) {
    if (p.guide?.cands?.length) (p.guide.status === "matched" || (!p.guide.status && p.guide.checked) ? sure++ : review++);
    backups += (p.backups || []).length;
  }
  return { sure, review, backups };
}
function pendingBar() {
  const n = pendingCheckedCount();
  const a = amSummary();
  return `<div class="selection-bar pending-bar">${icon("wand")}<span>Auto-match found <b>${a.sure}</b> sure guide match${a.sure === 1 ? "" : "es"} (checked), <b>${a.review}</b> to review, and <b>${a.backups}</b> backup stream${a.backups === 1 ? "" : "s"}. Kept until you Save or Discard; nothing is applied until you press Save.</span>
    <span class="spacer"></span>
    <button class="btn btn-sm btn-ghost" data-act="check-high">Check high confidence</button>
    <button class="btn btn-sm btn-ghost" data-act="download-unsaved" title="Save a copy of the checked suggestions to a file">${icon("download")}Download unsaved</button>
    <button class="btn btn-sm btn-ghost" data-act="discard">Discard</button>
    <button class="btn btn-sm btn-primary" data-act="accept" ${n && !accepting ? "" : "disabled"}>${icon("check")}Save ${n} checked</button></div>`;
}
function selectionBar() {
  const provs = onProviders();
  return `<div class="selection-bar">${S.selected.size} selected<span class="spacer"></span>
    ${provs.length ? `<select class="input input-sm use-first-sel" id="useFirstSel" data-use-first aria-label="Use provider first"><option value="">Use provider first</option>${provs.map((p) => `<option value="${esc(p.id)}">Use ${esc(p.name || p.id)} first</option>`).join("")}</select>` : ""}
    <button class="btn btn-sm btn-ghost" data-act="automatch">Auto-match</button>
    <button class="btn btn-sm btn-ghost" data-act="sel-enable">Enable</button>
    <button class="btn btn-sm btn-ghost" data-act="sel-disable">Disable</button>
    <button class="btn btn-sm btn-ghost" data-act="sel-lineup">${icon("lineups")}Lineups…</button>
    <button class="btn btn-sm btn-ghost btn-danger" data-act="sel-delete" data-need="admin">${icon("trash")}Delete</button>
    <button class="btn btn-sm btn-ghost" data-act="sel-clear">Clear</button></div>`;
}
function selectionBarVisible() {
  return !!S.selected.size && !othersTab();
}
function syncSelectionBar() {
  const bar = $(".selection-bar:not(.pending-bar)", root);
  const want = selectionBarVisible();
  if (want && !bar) {
    const pend = $(".pending-bar", root);
    if (pend) pend.insertAdjacentHTML("afterend", selectionBar());
    else $(".ch-wrap", root)?.insertAdjacentHTML("beforebegin", selectionBar());
  } else if (!want && bar) bar.remove();
  else if (want && bar) bar.firstChild.textContent = `${S.selected.size} selected`;
}

function groupOpts() {
  const counts = new Map();
  for (const c of S.channels) counts.set(c.group || "", (counts.get(c.group || "") || 0) + 1);
  const names = [...counts.keys()].sort((a, b) => a.localeCompare(b));
  return `<option value="">All groups</option>` + names.map((g) =>
    `<option value="${esc(g)}" ${S.group === g ? "selected" : ""}>${esc(g || "(no group)")} (${counts.get(g)})</option>`).join("");
}

// ---------- Rows ----------
function renderRows() {
  const body = $("#chBody", root);
  const empty = $("#chEmpty", root);
  if (!body) return;
  const entries = visibleEntries();
  const rows = [...new Set(entries.map((e) => e.channel).filter(Boolean))];   // each channel once
  if (!S.channels.length && !entries.length && !othersTab()) {
    body.innerHTML = "";
    empty.innerHTML = emptyState({
      art: "tv",
      title: "No channels yet",
      text: S.providers.length
        ? "Press <b>Add channels</b>, tick the streams you want and press <b>Add selected</b>. Then run <b>Auto-match</b> to fill in the guide and backups."
        : "Add a provider first, choose its groups, then come back here to pick channels.",
      actions: S.providers.length ? (S.cat.open ? "" : `<button class="btn btn-primary" data-act="toggle-catalog">${icon("plus")}Add channels</button>`) : `<a class="btn btn-primary" href="#/providers">${icon("plus")}Add a provider</a>`,
    });
    return;
  }
  const others = othersTab();
  if (!entries.length) {
    pruneForTab(rows);
    for (const box of $$("[data-check-all]", root)) setPageBox(box, 0, 0);
    paintRows(body, "");
    empty.innerHTML = S.view && S.tab === "others"
      ? emptyState({ art: "signal", title: "No other tuners", text: S.view.checked ? "Channels DVR has no channels from other sources." : "Channels DVR was not read.", actions: `<button class="btn" data-act="clear-filters">Clear filters</button>` })
      : emptyState({ art: "signal", title: "Nothing matches", text: "No channel fits these filters.", actions: `<button class="btn" data-act="clear-filters">Clear filters</button>` });
    return;
  }
  empty.innerHTML = "";
  pruneForTab(rows);
  paintRows(body, entries.map((e) => (gridOn() ? gridEntryHtml(e) : entryHtml(e))).join(""));
  for (const box of $$("[data-check-all]", root)) setPageBox(box, rows.filter((c) => S.selected.has(c.id)).length, rows.length);
}
// Rows are redrawn only when they changed, and the control in focus comes back on the same row with its unsaved text
// and caret (a view read lands while you type a number). A row drag in progress holds the redraw until it ends.
let rowDrag = false;
function paintRows(body, html) {
  if (rowDrag) { S.repaint = true; return false; }
  if (body.lastHtml === html) return false;
  const a = document.activeElement;
  const tr = a && body.contains(a) ? a.closest("tr[data-key]") : null;
  const ctl = tr && ["data-num", "data-sel", "data-enabled", "data-drag", "data-open", "data-act", "data-bcheck", "data-gcheck", "data-grid-first", "data-grid-add"].find((n) => a.hasAttribute(n));
  // A grid cell also names its provider and stream, or restoring would land on the row's first filled cell.
  const extra = ctl && a.hasAttribute("data-provider") ? `[data-provider="${CSS.escape(a.getAttribute("data-provider"))}"][data-stream="${CSS.escape(a.getAttribute("data-stream") ?? "")}"]` : "";
  const keep = ctl && { key: tr.dataset.key, id: tr.dataset.id, sel: `[${ctl}="${CSS.escape(a.getAttribute(ctl))}"]${extra}`, value: a.value, typed: ctl === "data-num" && a.value !== a.defaultValue, start: a.selectionStart, end: a.selectionEnd };
  body.innerHTML = html;
  body.lastHtml = html;
  if (!keep) return true;
  // The row may have been re-keyed since the last paint (the pre-view `ch:<id>` rows become `<lineup>:coax-<id>`
  // when the view arrives): fall back to the channel id, first row in DOM order when a channel has two.
  let el = body.querySelector(`tr[data-key="${CSS.escape(keep.key)}"] ${keep.sel}`);
  if (!el && keep.id != null && keep.id !== "") el = body.querySelector(`tr[data-id="${CSS.escape(keep.id)}"] ${keep.sel}`);
  if (!el) return true;
  if (keep.typed) el.value = keep.value;
  el.focus({ preventScroll: true });
  if (keep.typed && keep.start != null) { try { el.setSelectionRange(keep.start, keep.end); } catch {} }
  return true;
}
// The selection is always pruned to the rows on screen: a tab switch, a filter or a search never leaves a
// hidden channel selected for a bulk action to hit unseen. Other tuners holds no coax channel, so it clears.
function pruneForTab(rows) {
  pruneSelection(othersTab() ? [] : rows);
}
// Bulk actions act on the selection, so a row a filter or search hides is never kept selected.
function pruneSelection(rows) {
  const shown = new Set(rows.map((c) => c.id));
  let gone = false;
  for (const id of [...S.selected]) if (!shown.has(id)) { S.selected.delete(id); gone = true; }
  if (!gone) return;
  if (gone) syncSelectionBar();
}
// A row of the list: a channel, a game channel (read-only, kept on the Sports page) or another tuner's channel.
function entryHtml(e) {
  if (e.channel) return rowHtml(e.channel, e);
  const r = e.row;
  if (!r.game) {
    return `<tr class="other-row"><td></td><td></td><td class="mono num-cell">${esc(r.number)}</td>
      <td colspan="4"><div class="cell-name"><div style="min-width:0"><div class="name">${esc(r.name)}</div><div class="meta">${esc(r.source)}${r.station ? ` · station <span class="num">${esc(r.station)}</span>` : ""}</div></div></div></td><td></td></tr>`;
  }
  return `<tr data-game="${esc(e.key)}" class="game-row"><td></td><td></td><td class="mono num-cell">${esc(r.number)}</td>
    <td colspan="4"><div class="cell-name"><div style="min-width:0"><div class="row name-row" style="gap:6px"><div class="name">${esc(r.name)}</div>${rowBadge(e, S.pending, S.view?.stale)}</div>
      <div class="meta"><span class="lchip">${esc(lineupName(r.lineup))}</span><a href="#/sports">Game channel, from the Sports page</a></div></div></div></td><td></td></tr>`;
}
const lineupName = (id) => S.view?.lineups.find((l) => l.id === id)?.name || S.lineups.find((l) => l.id === id)?.name || id;
function numberCellHtml(c, e = {}) {
  // Where numbers are set elsewhere (a start number, a TV provider's numbers, or Channels DVR itself
  // ignoring the playlist's), the row shows what Channels DVR gets, read-only.
  const note = e.row ? S.view?.lineups.find((l) => l.id === e.row.lineup)?.number_note : "";
  const label = note === "start number" ? "Start number" : note;
  const pop = note === "start number" ? "Numbered by the lineup's start number"
    : note === "DVR numbers" ? "Numbered by Channels DVR, which ignores the playlist numbers" : `Numbered by ${note}`;
  return note
    ? `<input class="input num-input" readonly value="${esc(e.row.number)}" aria-label="Channel number in Channels DVR for ${esc(c.name)}"><div class="small faint num-note" data-pop="${esc(pop)}" data-pop-sub="Change it on the Lineups page" data-pop-always>${esc(label)}</div>`
    : `<input class="input num-input" data-num value="${esc(e.row ? e.row.number : c.number ?? "")}" aria-label="Channel number for ${esc(c.name)}" inputmode="decimal">${!e.row && c.tv_number ? `<div class="small mono" style="margin-top:3px;white-space:nowrap;font-weight:600;text-align:right" title="${esc(`Channel ${c.tv_number} in Channels DVR: its lineup takes the numbers of ${c.tv_lineup}. The number in the box is coax's own, used by lineups without a TV provider's numbers.`)}"><span class="faint" style="font-weight:400">DVR</span> ${esc(c.tv_number)}</div>` : ""}`;
}
function nameCellHtml(c, e, p) {
  const lineup = e.row ? `<span class="lchip">${esc(lineupName(e.row.lineup))}</span>` : "";
  const why = e.reason && e.reason !== "event" ? `<span class="faint">${esc(REASONS[e.reason] || "")}</span>` : "";
  return `<div class="cell-name">${logo(cached(c.logo || c.station_logo), c.name)}<div style="min-width:0"><div class="row name-row" style="gap:4px"><button type="button" class="name name-btn" data-act="panel" aria-label="Streams and settings of ${esc(c.name)}">${esc(c.name)}</button>${sourceOnly(c)}<button class="btn btn-ghost btn-sm btn-icon edit-ch" data-act="edit" aria-label="Edit name, number, group and logo of ${esc(c.name)}" data-pop="Edit channel" data-pop-sub="Name, number, group and logo" data-pop-always>${icon("edit")}</button></div><div class="meta">${rowBadge(e.channel ? e : { channel: c }, S.pending, S.view?.stale)}${lineup || lineupCell(c)}${why}</div>${sourceNote(c)}</div></div>`;
}
function rowHtml(c, e = {}) {
  const sel = S.selected.has(c.id);
  const p = S.pending.get(c.id);
  return `<tr data-id="${c.id}" data-key="${esc(e.key || `ch:${c.id}`)}" class="${sel ? "selected" : ""} ${c.enabled === false ? "disabled" : ""} ${p ? "has-pending" : ""}">
    <td class="keep">${checkHtml(sel, `data-sel aria-label="Select ${esc(c.name)}"`)}</td>
    <td class="keep">${!dragging() ? "" : `<button class="drag-handle" draggable="true" data-drag aria-label="Reorder ${esc(c.name)}, Alt plus arrow keys" title="Drag to reorder (Alt+↑/↓)">${icon("grip")}</button>`}</td>
    <td>${numberCellHtml(c, e)}</td>
    <td>${nameCellHtml(c, e, p)}</td>
    <td class="keep">${switchHtml("", c.enabled !== false, "", `data-enabled aria-label="Enabled"`)}</td>
    <td>${guideCell(c, p)}</td>
    <td>${streamsCell(c, p)}</td>
    <td class="w-act keep"></td>
  </tr>`;
}
// A grid row: the list row's checkbox, drag handle, number and name cells, then one cell per provider, and no
// On, Guide or Streams cells (the list and the side panel keep those). A game channel shows its list number
// and name, then a dash per provider.
function gridEntryHtml(e) {
  const tail = `${gridRowHtml(e, onProviders(), S.view?.matches || {})}<td class="w-act keep"></td>`;
  if (!e.channel) {
    const r = e.row;
    return `<tr data-game="${esc(e.key)}" class="game-row"><td></td><td></td><td class="mono num-cell">${esc(r.number)}</td>
      <td><div class="cell-name"><div style="min-width:0"><div class="row name-row" style="gap:6px"><div class="name">${esc(r.name)}</div>${rowBadge(e, S.pending, S.view?.stale)}</div>
      <div class="meta"><span class="lchip">${esc(lineupName(r.lineup))}</span><a href="#/sports">Game channel, from the Sports page</a></div></div></div></td>${tail}</tr>`;
  }
  const c = e.channel, sel = S.selected.has(c.id), p = S.pending.get(c.id);
  return `<tr data-id="${c.id}" data-key="${esc(e.key || `ch:${c.id}`)}" class="${sel ? "selected" : ""} ${c.enabled === false ? "disabled" : ""} ${p ? "has-pending" : ""}">
    <td class="keep">${checkHtml(sel, `data-sel aria-label="Select ${esc(c.name)}"`)}</td>
    <td class="keep">${!dragging() ? "" : `<button class="drag-handle" draggable="true" data-drag aria-label="Reorder ${esc(c.name)}, Alt plus arrow keys" title="Drag to reorder (Alt+↑/↓)">${icon("grip")}</button>`}</td>
    <td>${numberCellHtml(c, e)}</td>
    <td>${nameCellHtml(c, e, p)}${reviewControlsHtml(c, p)}</td>
    ${tail}
  </tr>`;
}

function stationLabel(g) {
  const call = g.call_sign || g.station_name || "";
  return call ? `${esc(call)} <span class="faint num">${esc(g.station_id)}</span>` : `<span class="num">#${esc(g.station_id)}</span>`;
}
function guideCell(c, p) {
  if (p?.guide?.skipped) {
    return `${currentGuide(c)}<div class="faint small">XMLTV lineup: Gracenote skipped</div>`;
  }
  if (p?.guide?.cands?.length) {
    const cand = p.guide.cands[p.guide.idx];
    const name = cand.call_sign || cand.name || cand.station_id;
    return `<div class="sugg ${p.guide.checked ? "on" : ""}">
      ${checkHtml(p.guide.checked, `data-gcheck aria-label="Accept guide suggestion ${esc(name)}"`)}
      <button class="sugg-body" data-act="guide" title="${esc(cand.reason || "")}">
        <span class="sugg-title">${esc(name)} <span class="faint num">${esc(cand.station_id)}</span></span>
        <span class="row" style="gap:6px">${confidenceHtml(cand.score ?? cand.confidence)}${cand.doubt ? `<span class="badge badge-warn" data-pop="This may be the wrong station" data-pop-sub="${esc(cand.doubt)}" data-pop-always>Check</span>` : ""}${p.guide.cands.length > 1 ? `<span class="faint small">+${p.guide.cands.length - 1} more</span>` : ""}</span>
      </button></div>`;
  }
  if (p && p.guide && !p.guide.cands?.length && !hasGuide(c)) return `${currentGuide(c)}<div class="faint small">No confident match</div>`;
  return currentGuide(c);
}
// A slot or team channel (c.event) is in no output: its games are listed as game channels.
// A slot or team channel is in no output. The tag sits right after the name (on a phone on its own line under it:
// app.css).
// A pointer gets the popover; a tap (the popover has no touch) opens the same text as a note under the name.
const SOURCE_ONLY = ["Not sent to Channels DVR.", "Its games appear as game channels from the Sports page."];
const sourceOnly = (c) => (c.event ? `<button type="button" class="badge src-only" data-act="source-note" aria-expanded="false" data-pop="${SOURCE_ONLY[0]}" data-pop-sub="${SOURCE_ONLY[1]}" data-pop-always>Source only</button>` : "");
const sourceNote = (c) => (c.event ? `<div class="meta src-note" hidden>${SOURCE_ONLY.join(" ")}</div>` : "");
function currentGuide(c) {
  if (c.event) return `<span class="badge badge-info">XMLTV · event</span>`;
  const g = c.guide || {};
  const mode = g.mode || "none";
  let inner;
  if (mode === "gracenote" && g.station_id) {
    inner = `<span class="badge badge-accent">GN</span>${stationLabel(g)}${g.confidence != null ? confidenceHtml(g.confidence) : ""}${c.guide_doubt ? `<span class="badge badge-warn" data-pop="The guide may be wrong" data-pop-sub="${esc(c.guide_doubt)}" data-pop-always>Check</span>` : ""}`;
  } else if (mode === "xmltv" && g.xmltv_id) {
    inner = `<span class="badge badge-info">XMLTV</span><span class="mono small ellip" data-pop="${esc(g.xmltv_id)}" data-pop-sub="XMLTV id">${esc(g.xmltv_id)}</span>`;
  } else {
    inner = `<span class="faint">${mode === "none" ? "No guide" : "Not matched"}</span>`;
  }
  return `<button class="cell-btn" data-act="guide" aria-label="Edit guide for ${esc(c.name)}">${inner}</button>`;
}
// Held Auto-match backups to check (the list's Streams cell and, under To review, a grid row's name cell).
function pendHtml(p) {
  return (p?.backups || []).map((s, i) => {
    const reason = s.sure === false ? s.reason : "";
    const provider = providerName(S.providers, s.provider);
    const sub = `Suggested · ${provider} · ${pct(s.score)}%${s.reason ? " · " + s.reason : ""}`;
    const label = `Accept backup ${s.name || s.stream_id}${reason ? ", " + reason : ""}`;
    return `<label class="bchip pending ${s.checked ? "on" : ""}${reason ? " review" : ""}" data-pop="${esc(s.name || s.stream_id)}" data-pop-sub="${esc(sub)}" data-pop-always>
      ${checkHtml(s.checked, `data-bcheck="${i}" aria-label="${esc(label)}"`)}
      <span class="ellip">${esc(s.name || s.stream_id)}</span><span class="prov">${esc(provider)}</span><span class="num small">${pct(s.score)}%</span>
      ${reason ? `<span class="small review-reason">${esc(reason)}</span>` : ""}</label>`;
  }).join("");
}
// Provider pills in failover order, the name of the stream that plays first, and held Auto-match backups to check.
function streamsCell(c, p) {
  const first = effectiveFirst(c.streams || [], S.providers);
  const pend = pendHtml(p);
  return `<div class="ppills">${pillsHtml(c, S.providers) || `<span class="faint">No streams</span>`}</div>${first ? `<div class="faint small ellip first-name">${esc(first.name || first.stream_id)}</div>` : ""}${pend ? `<div class="bchips">${pend}</div>` : ""}`;
}
// The review controls a grid row would otherwise hide: with suggestions held, the guide suggestion and
// the backup checks ride under the name, so To review works the same in Grid as in List.
function reviewControlsHtml(c, p) {
  if (!p) return "";
  const guide = p.guide?.cands?.length ? guideCell(c, p) : "";
  const pend = pendHtml(p);
  if (!guide && !pend) return "";
  return `<div class="grid-review">${guide}${pend ? `<div class="bchips">${pend}</div>` : ""}</div>`;
}
// Drag and Alt+arrows reorder channels only in Coax order, where the list is coax's own order.
const dragging = () => effectiveSort() === "manual" && !(S.view && S.tab === "others");
// The provider grid, desktop only: the stored List/Grid choice, but at or below 900 px the list always shows,
// and Other tuners (no coax channels) never grids.
const gridOn = () => S.mode === "grid" && !(S.narrow && S.narrow.matches) && S.tab !== "others";
function lineupCell(c) {
  const ids = lineupsOf(c).filter((id) => !S.offLineups?.has(id));
  const chips = ids.map((id) => {
    const l = S.lineups.find((x) => x.id === id);
    return `<span class="lchip">${esc(l?.name || id)}</span>`;
  }).join("");
  return `<button class="cell-btn lineup-btn" data-act="lineups" aria-label="Lineups for ${esc(c.name)}" title="Lineups (click to change)">${chips || `<span class="lchip none">no lineup</span>`}</button>`;
}

// ---------- Frame wiring ----------
// The app shell around this page (sidebar, mobile bar) goes inert with the catalog too: the
// panel is modal, so nothing outside it stays live, and Escape/Tab must not be stranded there.
function shellInert(on) {
  for (const el of [document.querySelector(".sidebar"), document.querySelector("#mobileBar")]) {
    if (el) el.inert = on;
  }
}
function setCatalog(open) {
  S.cat.open = open;
  shellInert(open);
  renderFrame();
  if (open) {
    $("#catQ", root)?.focus({ preventScroll: true });
    loadCatalog();
  } else {
    $(`[data-act="toggle-catalog"]`, root)?.focus({ preventScroll: true });
  }
}
function onCatalogKey(e) {
  if (!S?.cat.open) return;
  const panel = $(".cat-panel", root);
  if (!panel || !panel.contains(e.target)) return;   // only while focus is in the panel
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    setCatalog(false);
    return;
  }
  if (e.key !== "Tab") return;
  const f = $$("button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])", panel)
    .filter((x) => !x.disabled && x.offsetParent !== null && x.tabIndex >= 0);
  if (!f.length) return;
  if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
  else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
}
function wireFrame() {
  root.onclick = onClick;
  root.onmousedown = (e) => keepShiftClickFromSelectingText(e, "#chBody tr[data-id], #catList [data-k]");
  root.onchange = onChange;
  root.onkeydown = onCatalogKey;
  const st = S, q = $("[data-ch-q]", root);
  if (q) q.oninput = debounce(() => {
    if (S !== st) return;
    S.q = q.value;
    renderRows();
  }, 120);
  const lf = $("#lineupFilter", root);
  if (lf) lf.onchange = () => { S.lineup = lf.value; renderFrame(); };
  const so = $("#sortSel", root);
  if (so) so.onchange = () => { S.sort = so.value; renderRows(); };   // drag handles show only in Coax order
  const gf = $("#groupFilter", root);
  if (gf) gf.onchange = () => { S.group = gf.value; S.selected.clear(); renderFrame(); };
  wireDrag();
  wireCatalog();
}

async function onClick(e) {
  const t = e.target;
  if (t.matches("[data-sel]")) { selectRange(t, e.shiftKey); return; }
  // A click on the row itself opens its panel; with Shift it selects a range (selection.js), like its checkbox.
  const rowEl = t.closest("#chBody tr[data-id]");
  if (rowEl && isRowClick(t, rowEl, e)) {
    const box = rowEl.querySelector("[data-sel]");
    if (e.shiftKey) { if (box) { box.checked = !box.checked; selectRange(box, true); } }
    else { const c = chById(Number(rowEl.dataset.id)); if (c) sidePanel(c); }
    return;
  }
  const tab = t.closest("[data-tab]");
  if (tab) {
    S.tab = tab.dataset.tab;
    // An explicit click keeps the tab it picked: a review filter with nothing left on it clears here
    // rather than normalizeFilters following a suggestion to another tab (that stays for refreshes).
    if (S.filter === "review" && !scope().some(hasSuggestions)) S.filter = "all";
    renderView();
    return;
  }
  const md = t.closest("[data-mode]");
  if (md) {
    S.mode = md.dataset.mode;
    try { localStorage.setItem("coax.channels.view", S.mode); } catch {}
    renderFrame();
    return;
  }
  // A grid cell (its own buttons, not data-act): make that provider's stream first on this channel, at once.
  const gf = t.closest("[data-grid-first], [data-grid-add]");
  if (gf) {
    const tr = gf.closest("tr[data-id]");
    const c = tr ? chById(Number(tr.dataset.id)) : null;
    if (c) {
      // Capture focus before busy() disables the cell (which drops focus to <body>), and the cell it becomes.
      const sig = frameFocusSig(gf);
      busy(gf, () => saveFirst(c, gf.dataset.provider, sig, postSaveFocusSig(sig), gf.dataset.stream || "",
                               gf.hasAttribute("data-grid-add")));
    }
    return;
  }
  const f = t.closest("[data-filter]");
  if (f && !f.disabled) {
    S.filter = S.filter === f.dataset.filter && f.classList.contains("counter") ? "all" : f.dataset.filter;
    if (S.filter === "review") showReview();   // held suggestions may all be on another tab
    renderFrame();
    return;
  }
  const a = t.closest("[data-act]");
  if (!a) return;
  const tr = a.closest("tr[data-id]");
  const c = tr ? chById(Number(tr.dataset.id)) : null;
  switch (a.dataset.act) {
    case "toggle-catalog":
      setCatalog(!S.cat.open);
      break;
    case "clear-filters": clearFilters(); renderFrame(); break;
    case "dvr-sync": busy(a, async () => {
      try {
        const r = await api.syncLineupDvr(a.dataset.lineup);
        toast("Synced with Channels DVR", r?.guide_started ? "Channels reloaded and guide download started." : "Channels reloaded.", "ok");
      } catch (err) { toastError("Sync failed", err); loadView(); return; }   // a partial push may have landed: refresh the comparison
      loadView();   // the server drops its cached DVR answer when a sync pushes
    }); break;
    case "autonumber": autoNumberModal(); break;
    case "automatch": autoMatch(); break;
    case "accept": busy(a, acceptChecked); break;
    case "check-high": checkHigh(); break;
    case "download-unsaved": downloadUnsaved(); break;
    case "discard": discardPending(); break;
    case "guide": if (c) guideModal(c); break;
    case "panel": if (c) sidePanel(c); break;
    case "lineups": if (c) lineupModal([c.id]); break;
    case "edit": if (c) editModal(c); break;
    case "source-note": {
      const note = tr?.querySelector(".src-note");
      if (note) { note.hidden = !note.hidden; a.setAttribute("aria-expanded", String(!note.hidden)); }
      break;
    }
    case "sel-enable": bulkSet({ enabled: true }); break;
    case "sel-disable": bulkSet({ enabled: false }); break;
    case "sel-lineup": lineupModal([...S.selected]); break;
    case "sel-delete": deleteSelected(); break;
    case "sel-clear": S.selected.clear(); renderFrame(); break;
    case "grid-head": {
      if (!S.selected.size) {
        toast("Select channels first", `Tick rows to use ${providerName(S.providers, a.dataset.provider)} first on them.`, "warn");
        break;
      }
      useFirstPreview(a.dataset.provider, visibleChannels().filter((x) => S.selected.has(x.id)));
      break;
    }
    case "cat-add": busy(a, addFromCatalog); break;
    case "cat-retry": loadCatalog(); break;   // direct: a search input event would reset the page and selections
    case "cat-prev": S.cat.offset = Math.max(0, S.cat.offset - PER_PAGE); loadCatalog(); break;
    case "cat-next": S.cat.offset += PER_PAGE; loadCatalog(); break;
    case "cat-clear": S.cat.selected.clear(); renderCatalogList(); break;
    case "cat-select-all": busy(a, selectAllCatalog); break;
  }
}

// One enabled save at a time per channel, whichever control asked (the row switch or the side
// panel's): a toggle made while a save is in flight records the latest intent and shares its
// promise, and the loop sends that intent once the in-flight save lands, so answers can never
// resolve out of order and leave the older state on screen. Each landed answer is kept on the
// entry and assigned into the page's copy when the page is still there, so a queued intent is
// sent even after the page closed; a failure rejects every waiter with the landed answers kept.
const enabledToggles = new Map();
async function setChannelEnabled(id, want) {
  const cur = enabledToggles.get(id);
  if (cur) { cur.want = want; return cur.promise; }
  const entry = { want, confirmed: null, promise: null, st: S };
  entry.promise = (async () => {
    try {
      for (;;) {
        const sending = entry.want;
        const v = await api.updateChannel(id, { enabled: sending });
        entry.confirmed = v && typeof v === "object" ? v : { enabled: sending };
        if (entry.st && S === entry.st) {
          const c = chById(id);
          // Only the confirmed enabled state merges: the response is a full channel snapshot that
          // may predate a guide or stream save made while this toggle was in flight.
          if (c && entry.confirmed && "enabled" in entry.confirmed) c.enabled = entry.confirmed.enabled;
          (entry.st._enabledSeq ||= new Map()).set(id, (entry.st._enabledSeq.get(id) || 0) + 1);   // a panel read landing later must not overwrite this confirmed state
        } else if (S) {
          reload(true);   // a later visit owns the page now: refresh its records instead of merging stale state into it
        }
        if (entry.want === sending) break;
      }
      return entry.confirmed?.enabled !== false;
    } finally { enabledToggles.delete(id); }
  })();
  enabledToggles.set(id, entry);
  return entry.promise;
}
// Every switch and row of a channel set from its confirmed state: after a save lands, and to put
// the clicked switch back when one fails (never just the clicked switch alone).
function syncEnabled(id) {
  if (!S) return;   // the page closed mid-save: no switches left to reconcile
  const on = chById(id)?.enabled !== false;
  for (const el of $$(`tr[data-id="${CSS.escape(id)}"] [data-enabled]`, root)) el.checked = on;
  for (const rowEl of $$(`tr[data-id="${CSS.escape(id)}"]`, root)) rowEl.classList.toggle("disabled", !on);
  const side = $(`[data-side-on="${CSS.escape(id)}"]`);   // the side panel's own switch for this channel, when open
  if (side) side.checked = on;
}

async function onChange(e) {
  const t = e.target;
  const tr = t.closest("tr[data-id]");
  const id = tr ? Number(tr.dataset.id) : null;
  if (t.matches("[data-use-first]")) {
    const pid = t.value;
    t.value = "";
    if (pid) useFirstPreview(pid, visibleChannels().filter((c) => S.selected.has(c.id)));
  } else if (t.matches("[data-check-all]")) {
    const ids = visibleChannels().map((c) => c.id);
    ids.forEach((x) => (t.checked ? S.selected.add(x) : S.selected.delete(x)));
    renderFrame();
  } else if (t.matches("[data-enabled]")) {
    const st = S;
    const wasOn = chById(id)?.enabled !== false;
    try {
      await setChannelEnabled(id, t.checked);
      if (S !== st) return;   // left (and maybe returned) during the save: touch no page state
      // The same channel in another lineup has its own row and switch: keep both in step at once,
      // not only when the async lineup read lands (a stale twin would re-submit the old state).
      syncEnabled(id);
      if (S && chById(id)?.lineup_match) renderFrame();   // a doubtful lineup match leaves or joins To review with its switch
      loadView();   // on or off moves it between tabs
    } catch (err) {
      if (S !== st) return;
      syncEnabled(id);
      // An earlier queued write may have landed before this one failed: the confirmed state (and
      // with it the view's tabs and counters) moved, so refresh it, not only the switches.
      if (S && (chById(id)?.enabled !== false) !== wasOn) loadView();
      toastError("Could not update channel", err);
    }
  } else if (t.matches("[data-num]")) {
    const c = chById(id);
    const v = t.value.trim();
    if (v && !/^\d+(\.\d+)?$/.test(v)) { toast("Invalid number", "Use a number like 101 or 101.1", "warn"); t.value = t.defaultValue; return; }
    const rowKey = t.closest?.("tr[data-key]")?.dataset?.key;
    try { const r = await api.updateChannel(id, { number: v }); const cur = chById(id) || c; cur.number = r?.number ?? v; t.value = cur.number; t.defaultValue = cur.number;
      // The row may have been repainted during the save: the visible input (still showing
      // this request's typed text) takes the server's normalized number and reset target too.
      const visible = (rowKey && document.querySelector?.(`tr[data-key="${CSS.escape(rowKey)}"] [data-num]`))
        || document.querySelector?.(`tr[data-id="${CSS.escape(String(id))}"] [data-num]`);
      if (visible && visible !== t && visible.value === v) { visible.value = cur.number; visible.defaultValue = cur.number; }
      loadView(); }
    catch (err) {
      // A lineup refresh may have repainted the row during the save, copying the typed value
      // into the replacement input: restore the visible input (unless a newer edit replaced
      // it), not only the detached one this handler started from.
      const visible = (rowKey && document.querySelector?.(`tr[data-key="${CSS.escape(rowKey)}"] [data-num]`))
        || document.querySelector?.(`tr[data-id="${CSS.escape(String(id))}"] [data-num]`);
      if (visible) { if (visible.value === v) visible.value = visible.defaultValue; }
      else t.value = t.defaultValue;
      toastError("Could not save number", err);
    }
  } else if (t.matches("[data-gcheck]")) {
    const p = S.pending.get(id); p.guide.checked = t.checked; t.closest(".sugg").classList.toggle("on", t.checked); refreshPendingBar();
    // The same channel in another lineup has its own row with the same suggestion: keep its box in step.
    for (const el of $$(`tr[data-id="${CSS.escape(id)}"] [data-gcheck]`, root)) {
      el.checked = t.checked; el.closest(".sugg")?.classList.toggle("on", t.checked);
    }
  } else if (t.matches("[data-bcheck]")) {
    const p = S.pending.get(id); p.backups[Number(t.dataset.bcheck)].checked = t.checked; t.closest(".bchip").classList.toggle("on", t.checked); refreshPendingBar();
    for (const el of $$(`tr[data-id="${CSS.escape(id)}"] [data-bcheck="${CSS.escape(t.dataset.bcheck)}"]`, root)) {
      el.checked = t.checked; el.closest(".bchip")?.classList.toggle("on", t.checked);
    }
  } else if (t.matches("[data-cat-provider]")) {
    S.cat.provider = t.value; S.cat.group = ""; S.cat.offset = 0; catFiltersChanged(); renderCatalogFilters(); loadCatalog();
    $("[data-cat-provider]", root)?.focus({ preventScroll: true });   // the rebuild replaced the focused select
  } else if (t.matches("[data-cat-group]")) {
    S.cat.group = t.value; S.cat.offset = 0; catFiltersChanged(); loadCatalog();
  } else if (t.matches("[data-cat-all]")) {
    for (const s of S.cat.items) { const k = refKey(s); t.checked ? S.cat.selected.set(k, s) : S.cat.selected.delete(k); }
    renderCatalogList();
  }
}
// A row's checkbox; with Shift held, every visible row from the last one clicked to this one takes its state (by row,
// so a channel's other row in another lineup never stretches the range).
let selAnchor = null;   // the key of the last row clicked
function selectRange(t, shift) {
  const tr = t.closest("tr[data-id]");
  const id = Number(tr.dataset.id);
  const range = rangeIds(visibleEntries(), selAnchor, tr.dataset.key, shift);
  for (const x of range) t.checked ? S.selected.add(x) : S.selected.delete(x);
  selAnchor = tr.dataset.key;
  const hadBar = !!$(".selection-bar:not(.pending-bar)", root);
  if (range.length > 1 || hadBar !== S.selected.size > 0) {
    const focused = document.activeElement === t;
    renderFrame();
    if (focused) refocus($(`#chBody tr[data-key="${CSS.escape(selAnchor)}"]`, root), "data-sel", "");
    return;
  }
  // A channel in two lineups is two rows: both follow.
  for (const r of $$(`#chBody tr[data-id="${id}"]`, root)) { r.classList.toggle("selected", t.checked); const b = r.querySelector("[data-sel]"); if (b) b.checked = t.checked; }
  const bar = $(".selection-bar:not(.pending-bar)", root);
  if (bar) bar.firstChild.textContent = `${S.selected.size} selected`;
  const ids = visibleChannels().map((c) => c.id);
  for (const box of $$("[data-check-all]", root)) setPageBox(box, ids.filter((x) => S.selected.has(x)).length, ids.length);
}
function refreshPendingBar() {
  const bar = $(".pending-bar", root);
  if (bar) { if (S.pending.size) bar.outerHTML = pendingBar(); else bar.remove(); }
  const cs = $(".counters", root);
  if (cs) {
    const html = countersHtml(counters());
    if (cs.lastHtml !== html) {
      cs.outerHTML = html;
      const nc = $(".counters", root);
      if (nc) nc.lastHtml = html;
    }
  }
  saveDraft();
}

// ---------- Drag to reorder ----------
function wireDrag() {
  const body = $("#chBody", root);
  if (!body) return;
  let dragId = null;
  body.addEventListener("dragstart", (e) => {
    const h = e.target.closest("[data-drag]");
    if (!h) return;
    const tr = h.closest("tr");
    dragId = Number(tr.dataset.id);
    rowDrag = true;
    tr.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", String(dragId));
    e.dataTransfer.setDragImage(tr, 20, 20);
  });
  body.addEventListener("dragover", (e) => {
    if (dragId == null) return;
    const tr = e.target.closest("tr[data-id]");
    if (!tr) return;
    e.preventDefault();
    $$(".drop-before,.drop-after", body).forEach((x) => x.classList.remove("drop-before", "drop-after"));
    const r = tr.getBoundingClientRect();
    tr.classList.add(e.clientY < r.top + r.height / 2 ? "drop-before" : "drop-after");
  });
  body.addEventListener("dragend", () => {
    dragId = null;
    rowDrag = false;
    $$(".dragging,.drop-before,.drop-after", body).forEach((x) => x.classList.remove("dragging", "drop-before", "drop-after"));
    if (S?._frameOwed) { S._frameOwed = false; renderFrame(); }
    else if (S?.repaint) { S.repaint = false; renderRows(); }
  });
  body.addEventListener("drop", (e) => {
    const tr = e.target.closest("tr[data-id]");
    if (!tr || dragId == null) return;
    e.preventDefault();
    const before = tr.classList.contains("drop-before");
    rowDrag = false;   // drop comes before dragend: the move redraws at once
    moveChannel(dragId, Number(tr.dataset.id), before);
  });
  body.addEventListener("keydown", (e) => {
    const h = e.target.closest("[data-drag]");
    if (!h || !e.altKey || !["ArrowUp", "ArrowDown"].includes(e.key)) return;
    e.preventDefault();
    if (e.repeat) return;   // one save per deliberate press: key-repeat would fire unserialized orders
    const tr = h.closest("tr");
    let sib = tr;   // the next other channel: past game rows and this channel's own row in another lineup
    do sib = e.key === "ArrowUp" ? sib.previousElementSibling : sib.nextElementSibling;
    while (sib && (!sib.dataset.id || sib.dataset.id === tr.dataset.id));
    if (!sib) return;
    moveChannel(Number(tr.dataset.id), Number(sib.dataset.id), e.key === "ArrowUp", true);
  });
}
async function moveChannel(fromId, toId, before, refocus = false) {
  if (!S || fromId === toId) return;
  const st = S;
  const prev = S.channels.slice();
  const from = S.channels.findIndex((c) => c.id === fromId);
  if (from < 0) return;   // the dragged channel was removed by a refresh meanwhile: save nothing
  const [item] = S.channels.splice(from, 1);
  let to = S.channels.findIndex((c) => c.id === toId);
  if (to < 0) { S.channels.splice(from, 0, item); renderRows(); return; }
  if (!before) to += 1;
  S.channels.splice(to, 0, item);
  renderRows();
  if (refocus) $(`tr[data-id="${fromId}"] [data-drag]`, root)?.focus();
  try {
    await api.reorder(S.channels.map((c) => c.id));
    if (S !== st) { if (S) reload(true); return; }   // left and maybe returned: the new visit refreshes itself
    loadView();
  } catch (e) {
    if (S !== st) { if (S) reload(true); return; }   // never roll back (or toast into) another visit
    S.channels = prev;
    renderRows();
    toastError("Could not save the new order", e);
  }
}

// ---------- Bulk ----------
async function bulkSet(set) {
  const st = S;
  const ids = [...S.selected];
  try {
    await api.bulkUpdate(ids, set);
    if (S !== st) { if (S) reload(true); return; }
    ids.forEach((id) => Object.assign(chById(id) || {}, set));
    toast("Updated", `${ids.length} channel${ids.length === 1 ? "" : "s"}`, "ok");
    renderFrame();
    loadView();
  } catch (e) { toastError("Bulk update failed", e); }
}
async function deleteSelected() {
  const st = S;
  const ids = [...S.selected];
  const ok = await confirmDialog({ title: `Delete ${ids.length} channel${ids.length === 1 ? "" : "s"}?`, message: "They disappear from every lineup. Channel ids are never reused.", confirm: "Delete", danger: true });
  if (!ok || S !== st) return;
  try {
    await api.bulkDelete(ids);
    if (S !== st) { if (S) reload(true); return; }
    const gone = new Set(ids);   // the captured ids: a view arriving meanwhile may have pruned S.selected
    S.channels = S.channels.filter((c) => !gone.has(c.id));
    ids.forEach((id) => S.pending.delete(id));
    S.selected.clear();
    toast("Deleted", `${ids.length} channel${ids.length === 1 ? "" : "s"}`, "ok");
    renderFrame();
    loadView();
  } catch (e) { toastError("Delete failed", e); }
}

// Use <provider> first on the given channels: a preview first (checkbox per change, a picker when the channel
// has several streams to choose from, the skipped with Auto-match), and nothing is sent until Apply. Apply sends
// one streamOrders save of the checked changes, stripped to id, was and streams; a 400 keeps the dialog open.
function useFirstPreview(providerId, channels) {
  const plan = planUseFirst(providerId, channels, S.view?.matches || {}, S.providers || []);
  // Each change's proposed default, kept so picking back to it restores the original proposal
  // exactly (a true no-op) instead of rebuilding an order with the default moved to the head.
  for (const ch of plan.changes) { ch.homeChoice = ch.to; ch.homeStreams = ch.streams; }
  const pname = providerName(S.providers, providerId);
  if (!plan.changes.length && !plan.skipped.length) {
    toast("Already first", `${pname} is already first in the stream order on the selected channels.`, "info", 2500);
    return;
  }
  const refLabel = (r) => (!r ? "Nothing plays first" : `${providerName(S.providers, r.provider)}: ${r.name || r.stream_id}`);
  const rows = plan.changes.map((ch, i) => `<div class="uf-row">
      ${checkHtml(true, `data-uf="${i}" aria-label="Use ${esc(pname)} first for ${esc(ch.name)}"`)}
      <div class="uf-main"><span>${esc(ch.name)}</span><span class="faint small" data-uf-to="${i}">${esc(refLabel(ch.from))} → ${esc(refLabel(ch.to))}</span><span class="faint small" data-uf-note="${i}">${!ch.playsFirst && ch.winnerAfter ? ` (${esc(providerName(S.providers, ch.winnerAfter.provider))} still plays first: coax tries HDHomeRun, then FastChannels, then IPTV)` : ""}</span></div>
      ${ch.choices.length > 1 ? `<select class="input input-sm" data-uf-choice="${i}" aria-label="Stream to use first for ${esc(ch.name)}">${ch.choices.map((x, j) => `<option value="${j}" ${j === 0 ? "selected" : ""}>${esc(x.name || x.stream_id)}</option>`).join("")}</select>` : ""}
    </div>`).join("");
  const skipped = plan.skipped.length ? `<div class="uf-skipped">
      <div class="label">No match</div>
      <p class="faint small">${plan.skipped.map((s) => esc(s.name)).join(", ")}</p>
      <button type="button" class="btn btn-sm" data-uf-automatch>Run Auto-match on these</button>
    </div>` : "";
  const m = openModal({
    title: `Use ${pname} first`,
    wide: true,
    body: `<div class="uf-list">${rows}</div>${skipped}`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-ok ${plan.changes.length ? "" : "disabled"}>Apply</button>`,
  });
  const applyBtn = $("[data-ok]", m.el);
  let applying = false;   // while the save is in flight Apply stays disabled, checkbox changes included
  const syncApply = () => { applyBtn.disabled = applying || !m.el.querySelector("[data-uf]:checked"); };
  m.el.addEventListener("change", (e) => {
    const t = e.target;
    if (t.matches("[data-uf]")) { syncApply(); return; }
    const sel = t.closest("[data-uf-choice]");
    if (!sel) return;
    const i = Number(sel.dataset.ufChoice);
    const ch = plan.changes[i];
    const choice = ch.choices[Number(sel.value)];
    ch.to = choice;
    ch.streams = ch.homeChoice && String(choice.provider) === String(ch.homeChoice.provider)
        && String(choice.stream_id) === String(ch.homeChoice.stream_id)
      ? ch.homeStreams
      : [{provider: String(choice.provider), stream_id: String(choice.stream_id)},
         ...(ch.uniqRefs || ch.was).filter((r) => !(String(r.provider) === String(choice.provider) && String(r.stream_id) === String(choice.stream_id)))];
    const toEl = m.el.querySelector(`[data-uf-to="${i}"]`);
    if (toEl) toEl.textContent = `${refLabel(ch.from)} → ${refLabel(ch.to)}`;
    // Recompute from the hydrated streams (availability flags intact), not the submitted refs.
    const pool = ch.afterStreams || [];
    const isChoice = (s) => String(s.provider) === String(choice.provider) && String(s.stream_id) === String(choice.stream_id);
    // Synthetic match streams from an earlier choice leave the pool: only the chosen one stays.
    ch.afterStreams = [(pool.find(isChoice) || choice), ...pool.filter((s) => !isChoice(s) && !s.synthetic)];
    const win = effectiveFirst(ch.afterStreams, S.providers || []);
    ch.winnerAfter = win ? {provider: String(win.provider), stream_id: String(win.stream_id), name: win.name} : null;
    ch.playsFirst = !!win && String(win.provider) === String(choice.provider) && String(win.stream_id) === String(choice.stream_id);
    const noteEl = m.el.querySelector(`[data-uf-note="${i}"]`);
    if (noteEl) noteEl.textContent = !ch.playsFirst && ch.winnerAfter
      ? ` (${providerName(S.providers, ch.winnerAfter.provider)} still plays first: coax tries HDHomeRun, then FastChannels, then IPTV)` : "";
  });
  m.el.addEventListener("click", (e) => {
    if (!e.target.closest("[data-uf-automatch]")) return;
    m.close();
    autoMatch(plan.skipped.map((s) => s.id));
  });
  // syncApply runs again after busy() settles: busy re-enables the button in its own finally, and
  // the preview (not busy) owns the final state (disabled when nothing is checked, e.g. after a
  // failed save whose last change was unchecked while pending).
  applyBtn.onclick = (e) => busy(e.currentTarget, async () => {
    const st = S;
    applying = true;
    applyBtn.disabled = true;
    const checked = plan.changes.filter((ch, i) => m.el.querySelector(`[data-uf="${i}"]`)?.checked);
    // A change still at its proposed default order is no save at all. The rest are snapshotted
    // now (the picker stays live while reads are in flight, and Apply saves what it validated)
    // and re-read fresh, in parallel: a planned first stream that stopped being playable since
    // the preview is refused here, as the side panel and a grid cell refuse it; a planned
    // addition whose provider is still absent submits for the endpoint's own catalog checks.
    const wanted = checked.filter((ch) => JSON.stringify(ch.streams) !== JSON.stringify(ch.was));
    const snapshot = wanted.map((ch) => ({id: ch.id, name: ch.name,
      was: ch.was.map((r) => ({...r})), streams: ch.streams.map((r) => ({...r}))}));
    const verdicts = await Promise.all(snapshot.map(async (ch) => {
      let cur;
      try { cur = await api.getChannel(ch.id); }
      // A channel deleted since the preview reads as stale (the rest still apply); any other
      // read failure aborts the apply, reported as the load failure it is.
      catch (err) { return err?.status === 404 ? {ch, stale: true} : {ch, err}; }
      const head = ch.streams[0];
      const copies = (cur?.streams || []).filter((s) => String(s.provider) === String(head.provider) && String(s.stream_id) === String(head.stream_id));
      if (copies.length) return copies.some(isPlayable) ? {ch} : {ch, stale: true};
      const providerAbsent = !(cur?.streams || []).some((s) => String(s.provider) === String(head.provider));
      return providerAbsent ? {ch} : {ch, stale: true};
    }));
    if (S !== st) { applying = false; return; }
    if (m.closed) { applying = false; return; }   // Cancel while the reads were pending: submit nothing
    const readErr = verdicts.find((v) => v.err);
    if (readErr) {
      applying = false;
      toastError("Could not load the channel", readErr.err);
      return;
    }
    const staleNow = verdicts.filter((v) => v.stale).map((v) => v.ch.id);
    const items = verdicts.filter((v) => !v.stale).map((v) => ({id: v.ch.id, was: v.ch.was, streams: v.ch.streams}));
    if (!items.length) {
      applying = false;
      m.close();
      if (staleNow.length) {
        const names = plan.changes.filter((ch) => staleNow.includes(ch.id)).map((ch) => ch.name).join(", ");
        toast("Some channels changed", `${names} ${staleNow.length === 1 ? "was" : "were"} not updated because the streams changed since the preview. Showing the latest.`, "warn", 8000);
        await reload();
      } else {
        toast("Already first", `${pname} is already first in the stream order on the selected channels.`, "info", 2500);
      }
      return;
    }
    let r;
    try {
      r = await api.streamOrders(items);
    } catch (err) {
      applying = false;
      syncApply();   // re-enabled only when a change is still checked
      if (S === st) toastError("Could not save the new stream orders", err);
      return;
    }
    applying = false;
    if (S !== st) return;   // the page changed under the save: no close, toast or reload for another page
    m.close();
    const staleIds = [...(r?.stale || []), ...staleNow];
    if (staleIds.length) {
      const names = plan.changes.filter((ch) => staleIds.includes(ch.id)).map((ch) => ch.name).join(", ");
      toast("Some channels changed", `${names} ${staleIds.length === 1 ? "was" : "were"} not updated because the streams changed since the preview. Showing the latest.`, "warn", 8000);
    } else if (wanted.some((ch) => !ch.playsFirst)) {
      toast("Saved", `${pname} is first in the stream order on ${items.length} channel${items.length === 1 ? "" : "s"}, but a higher-priority provider type still plays first on some (coax tries HDHomeRun, then FastChannels, then IPTV).`, "ok", 2500);
    } else {
      toast("Saved", `${pname} plays first on ${items.length} channel${items.length === 1 ? "" : "s"}.`, "ok", 2500);
    }
    await reload();
  }).finally(() => syncApply());
}

// Why a stream that has stopped being playable will not play first, or null when it can. The
// provider_off and missing wording is the panel's existing refusal; a stream FastChannels now
// reports blocked (fc_state) is refused the same way instead of being saved as the head.
function playFirstRefusal(s) {
  if (isPlayable(s)) return null;
  if (s.provider_off) return ["That stream will not play first while its provider is off; showing the latest.", "Provider switched off"];
  if (s.missing) return ["That stream is no longer in its provider's list and will not play first; showing the latest.", "Stream no longer listed"];
  if (s.fc_state) return ["That stream is blocked by FastChannels and will not play first; showing the latest.", "FastChannels blocked"];
  if (s.never) return ["Sling plays that channel on one device at a time, so coax never plays it from Sling; showing the latest.", "Never played"];
  return ["That stream changed since the panel opened; showing the latest. Please try the edit again.", "Streams changed elsewhere"];
}

// One grid cell click: a filled cell makes its stream first, a + adds the station match first. The plan decides
// (the cell's own stream is display context only), saved at once like dragging, then the page reloads.
async function saveFirst(c, providerId, focusSig, postSaveSig, shownStreamId = "", isAdd = false) {
  const st = S;
  // busy() holds the clicked cell disabled until this returns, and a disabled button takes no focus:
  // putting focus back waits a tick, when busy has re-enabled the cell. After a reload the restored
  // cell is enabled already, so the signatures are tried at once (the saved cell first on a confirmed
  // save, the clicked cell first when nothing was saved, either as the other's fallback).
  const restoreClicked = () => setTimeout(() => { if (S === st) restoreFrameFocus(focusSig); }, 0);
  const restoreEither = (first, second) => {
    if (S !== st) return;
    if (first && restoreFrameFocus(first)) return;
    if (second) restoreFrameFocus(second);
  };
  // Plan from the channel as stored now, not the page's copy (a Disable elsewhere since the read).
  // If that read fails, plan from the page copy no longer: the cell's stream may have moved. The fresh
  // copy lands in page state only once this page still owns it, and the real error is the one shown.
  try {
    const fresh = await api.getChannel(c.id);
    if (S !== st) return;
    if (Array.isArray(fresh.streams)) c.streams = fresh.streams.map((s) => ({ ...s }));   // streams only: a confirmed toggle must not revert
  } catch (err) {
    if (S === st) { toastError("Could not load the channel", err); restoreClicked(); }
    return;
  }
  if (S !== st) return;
  // The cell the user clicked names a stream: a filled cell must still be that provider's first playable
  // stream, a "+" cell's stream must still be addable (the channel gained no stream from that provider,
  // which would make the plan promote a different one). Otherwise refresh and ask again.
  const mine = (c.streams || []).filter((s) => String(s.provider) === String(providerId));
  const live = mine.filter(isPlayable);
  const staleCell = shownStreamId && (isAdd
    ? mine.length > 0   // any stream from this provider (disabled or vanished included) ends the "+" cell
    : !live.length || String(live[0].stream_id) !== String(shownStreamId));
  if (staleCell) {
    toast("Streams changed", `${c.name} changed since this page was read. Showing the latest.`, "warn");
    await reload();
    restoreEither(focusSig, postSaveSig);   // nothing was saved: back to the clicked cell (or its filled form)
    return;
  }
  const plan = planUseFirst(providerId, [c], S.view?.matches || {}, S.providers || []);
  const ch = plan.changes[0];
  const pname = providerName(S.providers, providerId);
  // A filled cell naming the stream that already plays first (this provider's first playable, with
  // no playable stream ahead of it) reports and saves nothing: the alternatives picker belongs to
  // the bulk preview, and saving here would only reshuffle the stored order under it.
  if (!isAdd && shownStreamId) {
    const playingFirst = (c.streams || []).find(isPlayable);
    if (playingFirst && String(playingFirst.provider) === String(providerId) && String(playingFirst.stream_id) === String(shownStreamId)) {
      toast("Already first", `${c.name} already has ${pname} first in its stream order.`, "info", 2500);
      restoreClicked();
      return;
    }
  }
  // A "+" cell names one stream: if the (possibly refreshed) plan would add a different one, refresh
  // and ask the user to click the cell again rather than saving a stream they did not choose.
  if (isAdd && shownStreamId && ch && (!ch.streams.length || String(ch.streams[0].stream_id) !== String(shownStreamId))) {
    toast("Streams changed", `${c.name} changed since this page was read. Showing the latest.`, "warn");
    await reload();
    restoreEither(focusSig, postSaveSig);
    return;
  }
  if (!ch) {
    if (plan.skipped.length) {
      toast("No match", `${c.name} has no ${pname} stream to move first in its stream order.`, "info", 2500);
    } else {
      toast("Already first", `${c.name} already has ${pname} first in its stream order.`, "info", 2500);
    }
    restoreClicked();
    return;
  }
  let r;
  try {
    r = await api.streamOrders([{id: ch.id, was: ch.was, streams: ch.streams}]);
  } catch (err) {
    if (S === st) toastError("Could not save the new first stream", err);
    restoreClicked();
    return;
  }
  if (S !== st) return;   // left (and maybe returned) during the save: no toast for another page either
  if (r?.stale?.length) {
    toast("Channel changed", `${c.name} changed since this page was read. Showing the latest.`, "warn");
  } else {
    const win = effectiveFirst(ch.afterStreams || ch.streams, S.providers || []);
    if (win && String(win.provider) === String(providerId)) {
      toast("Saved", `${pname} plays first on ${c.name}.`, "ok", 2500);
    } else {
      toast("Saved", `${pname} is first in ${c.name}'s stream order; ${win ? providerName(S.providers, win.provider) : "another provider"} still plays first (coax tries HDHomeRun, then FastChannels, then IPTV).`, "ok", 2500);
    }
  }
  await reload();
  const savedOk = !r?.stale?.length;
  restoreEither(savedOk ? postSaveSig : focusSig, savedOk ? focusSig : postSaveSig);
}

// Lineups that number by position and so send no stored numbers: from the view's read-only notes
// when it has answered, and from the loaded lineup settings before it has. A TV lineup takes
// precedence over a start number either way (as output.numbered decides), and one whose numbers
// cannot be read sends coax's own numbers, so the settings alone make a lineup positional only
// through a start number with no TV lineup (the view's note says when to add it back).
function positionalLineups() {
  const positional = new Set((S.view?.lineups || []).filter((l) => l.number_note).map((l) => l.id));
  // A TV lineup whose numbering the view has not reported yet (no view, or none for it) is
  // unknown here: do not block a renumber on stored numbers; the server checks its effective
  // numbering (own numbers while the TV table is unread) at save time.
  const viewed = new Set((S.view?.lineups || []).map((l) => l.id));
  for (const l of S.lineups || []) if (l.number_lineup && !viewed.has(l.id)) positional.add(l.id);
  for (const l of S.lineups || []) if (typeof l.start_number === "number" && !l.number_lineup) positional.add(l.id);
  for (const l of S.lineups || []) if ((l.dvr || {}).numbering === "ignore") positional.add(l.id);   // saved mode, even before the view reads
  for (const l of S.offLineups || []) positional.add(l);   // sends nothing: no shared number can clash there
  return positional;
}
// The channels whose stored numbers a renumber must not duplicate: the targets and every other
// channel sharing a lineup with one, plus the live game rows of those lineups (6000-6599, not
// config channels, but in a stored-number lineup one can hold the number being assigned). Game
// rows ride as holders in the shape numberClashes reads; positional lineups filter them out there.
function autoNumberNear(ids) {
  const mine = new Set(ids), lineups = new Set(S.channels.filter((c) => mine.has(c.id)).flatMap(lineupsOf));
  const near = S.channels.filter((c) => mine.has(c.id) || lineupsOf(c).some((l) => lineups.has(l)));
  for (const r of S.view?.rows || []) {
    if (r.game && lineups.has(r.lineup) && r.number !== "" && r.number != null)
      near.push({id: `game:${r.lineup}:${r.number}`, number: r.number, lineups: [r.lineup], enabled: true});
  }
  return near;
}

function autoNumberModal() {
  const sel = S.selected.size;
  // No lineup preselected, even when the page filters by one: the default scope is the channels
  // shown, as the dialog says; naming a lineup is the explicit full-lineup choice.
  const lineupChoices = S.lineups.map((l) => `<option value="${esc(l.id)}">${esc(l.name)}</option>`).join("");
  const m = openModal({
    title: "Auto-number channels",
    body: `<div class="form-grid">
      <div class="field full"><label for="anLineup">Lineup</label><select class="input" id="anLineup" ${sel ? "disabled" : ""}><option value="">${sel ? "Selected channels" : `Channels shown${shownUnder()}`}</option>${lineupChoices}</select><span class="hint" id="anShared"></span></div>
      <div class="field"><label for="anStart">Start at</label><input class="input mono" id="anStart" value="${esc(S.channels[0]?.number || "1")}" inputmode="decimal" autofocus></div>
      <div class="field"><label for="anStep">Step</label><input class="input mono" id="anStep" value="1" inputmode="numeric"></div>
      <div class="field full">${switchHtml("", false, "Only enabled channels", 'id="anOnly"')}</div>
      <p class="full faint small">Numbers follow the current order${sel ? ` of the ${sel} selected channels` : S.lineup || S.filter !== "all" || S.q || S.view ? ` of the channels shown${shownUnder()}` : ""}.</p>
    </div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-ok>${icon("hash")}Renumber</button>`,
  });
  const pickIds = () => {
    if (sel) return visibleChannels().filter((c) => S.selected.has(c.id)).map((c) => c.id);
    const lid = $("#anLineup", m.el).value;
    if (!lid) return visibleChannels().map((c) => c.id);
    const lineup = S.lineups.find((l) => l.id === lid);
    const order = new Map((lineup?.channels || []).map((id, i) => [id, i]));
    return S.channels.filter((c) => order.has(c.id)).sort(sorter(lineup?.sort || "manual")).map((c) => c.id);
  };
  // The scope as opened, captured in order: a view arriving meanwhile may prune the selection or move
  // channels between tabs, and the dialog must renumber (and say it renumbers) what it showed. Picking
  // another lineup recaptures its scope together with the count.
  let capturedIds = pickIds();
  const note = () => {
    const ids = new Set(capturedIds);
    const lid = $("#anLineup", m.el).value;
    const shared = S.channels.filter((c) => ids.has(c.id) && lineupsOf(c).some((x) => x !== lid)).length;
    $("#anShared", m.el).textContent = `${ids.size} channels.` + (lid && shared ? ` ${shared} are also in another lineup and will get these numbers there too.` : "");
  };
  $("#anLineup", m.el).onchange = () => { if (!sel) capturedIds = pickIds(); note(); };
  note();
  $("[data-ok]", m.el).onclick = (e) => busy(e.currentTarget, async () => {
    const st = S;
    const ids = capturedIds;
    if (!ids.length) { toast("Nothing to renumber", `No coax channels are shown${shownUnder()}.`, "warn"); return; }
    const start = Number($("#anStart", m.el).value) || 1, step = Number($("#anStep", m.el).value) || 1, only = $("#anOnly", m.el).checked;
    // A number another channel (or a live game row) of the same lineup already has would be sent twice
    // to Channels DVR; positional lineups send no stored numbers, so none can clash there.
    // Refresh the holder records (fast, local) but not the lineup view: that read can wait out its
    // 60 s DVR timeout while the server rechecks games and holders under its lock anyway.
    try { const chans = await api.listChannels(); if (S === st && chans) S.channels = chans; } catch { /* keep the loaded records */ }
    try { const lus = await loadLineups(true); if (S === st && lus) setLineups(lus); } catch { /* keep the loaded lineup settings */ }
    if (!S || S !== st || m.closed) return;   // Cancel/Escape or a page change meanwhile: renumber nothing
    // Cached game rows are advisory only here (one that ended since the view loaded must not
    // block); the server rechecks live games at save time.
    const clash = numberClashes(ids, autoNumberNear(ids).filter((c) => !String(c.id).startsWith("game:")),
                                start, step, only, positionalLineups());
    if (clash.length) { toast("Numbers clash", `${clash.slice(0, 5).join(", ")}${clash.length > 5 ? "…" : ""} would be given twice, or belong to another channel in the same lineup. Start somewhere free, or use a step of 1 or more.`, "warn", 8000); return; }
    try {
      const r = await api.autonumber({ start, step, ids, only_enabled: only });
      const nums = r?.numbers || {};
      for (const [id, n] of Object.entries(nums)) { const c = chById(Number(id)); if (c) c.number = n; }
      toast("Renumbered", `${Object.keys(nums).length} channels`, "ok");
      m.close();
      renderRows();
      loadView();
    } catch (err) { toastError("Auto-number failed", err); }
  });
}

// " under <tab>" while the lineup view is on screen: what "the channels shown" means for Auto-match and Auto-number.
const shownUnder = () => (S.view ? ` under ${TABS.find(([id]) => id === S.tab)?.[1] || ""}` : "");

// ---------- Auto-match ----------
let amTimer = null;
async function autoMatch(onlyIds) {
  if (othersTab()) { toast("Nothing to match", `No coax channels are shown${shownUnder()}.`, "warn"); return; }
  const ids = onlyIds && onlyIds.length ? [...onlyIds] : S.selected.size ? [...S.selected] : visibleChannels().map((c) => c.id);
  if (!ids.length) { toast("Nothing to match", S.view && S.tab !== "dvr" ? `No coax channels are shown${shownUnder()}.` : "Add channels first.", "warn"); return; }
  const st = S;
  try { await api.automatchStart(ids); } catch (e) { if (S === st) toastError("Auto-match failed", e); return; }
  if (S !== st) return;   // left the page: the job runs server-side and the next visit picks it up
  if (S.view && (!S.selected.size || (onlyIds && onlyIds.length))) toast("Auto-match started", `${ids.length} channel${ids.length === 1 ? "" : "s"} shown${shownUnder()}.`, "info", 4000);
  watchAutoMatch();
}
// Polls the server-side job. Runs on mount too, so leaving the page never loses a match in progress.
function watchAutoMatch() {
  clearTimeout(amTimer);
  const tick = async () => {
    if (!S) return;
    let j;
    try { j = await api.automatchJob(false); } catch { amTimer = setTimeout(tick, 2000); return; }
    if (!S) return;
    if (j.state === "running") { drawAmProgress(j); amTimer = setTimeout(tick, 1000); return; }
    drawAmProgress(null);
    if (j.state === "error") { toastError("Auto-match failed", new Error(j.error || "unknown error")); return; }
    // A finished match is applied once: the server copy of the unsaved suggestions remembers which job it holds.
    if (j.state === "done" && !draft.loaded) { await loadDraft(); if (!S) return; if (!draft.loaded) { amTimer = setTimeout(tick, 5000); return; } renderFrame(); }
    if (j.state === "done" && j.id && draft.loaded && draft.job !== j.id) {
      let full;
      try { full = await api.automatchJob(true); } catch (e) { toastError("Auto-match failed", e); return; }
      if (!S || draft.job === j.id) return;
      draft.job = j.id;
      applyAutoMatch(full.ids || [], full.result || {});
    }
  };
  tick();
}
function drawAmProgress(j) {
  let el = $("#amProgress", root);
  if (!j) { el?.remove(); $$('[data-act="automatch"]', root).forEach((b) => { b.disabled = false; }); return; }
  const pct = j.total ? Math.min(100, Math.round((j.done / j.total) * 100)) : 0;
  const n = (j.ids || []).length;
  const label = j.phase === "backups" ? "Finding backup streams" : "Matching Gracenote stations";
  if (!el) {
    const host = $(".counters", root);
    if (!host) return;
    host.insertAdjacentHTML("beforebegin", `<div class="card am-progress" id="amProgress" role="status" aria-live="polite">
      <div class="row" style="gap:10px"><span class="spinner"></span><b>Auto-match</b><span class="faint small am-label"></span><span class="spacer"></span><span class="num am-pct"></span></div>
      <div class="am-bar"><span></span></div></div>`);
    el = $("#amProgress", root);
  }
  el.querySelector(".am-label").textContent = `${label} · ${n} channel${n === 1 ? "" : "s"} · runs in the background, you can leave this page`;
  el.querySelector(".am-pct").textContent = `${pct}%`;
  el.querySelector(".am-bar span").style.width = `${pct}%`;
  $$('[data-act="automatch"]', root).forEach((b) => { b.disabled = true; });
}
function applyAutoMatch(ids, res) {
  const results = res?.results || res || {};
  let guideN = 0, backN = 0, guideErr = "", backErr = "";
  for (const id of ids) {
    const r = results[id] || results[String(id)];
    if (!r) continue;
    const c = chById(id);
    if (!c) continue;
    const ownKeys = new Set((c.streams || []).map(refKey));
    // A saved guide, a channel you left as is and an XMLTV-only channel get no guide suggestions.
    const skip = c.event || r.guide_status === "event" || xmltvOnly(c) || hasGuide(c) || leftAsIs(c);
    const cands = skip ? [] : (r.guide || r.guide_candidates || []).filter((x) => x && x.station_id);
    const prev = S.pending.get(id);
    const gErr = !!(r.guide_error || r.guide_status === "error");
    // A failed step keeps what was already held for review instead of wiping it.
    const backups = r.backups_error ? (prev?.backups || []) : (r.backups || []).filter((b) => !ownKeys.has(refKey(b))).map((b) => ({ ...b, checked: highBackup(b) }));
    const status = skip ? "" : (r.guide_status || "");
    const sure = status ? status === "matched" : cands.length > 0 && pct(cands[0].score ?? cands[0].confidence) >= HIGH;
    const guide = gErr && prev?.guide ? prev.guide : { cands, idx: 0, status, checked: cands.length > 0 && sure };
    if (r.guide_error || r.guide_status === "error") guideErr = r.guide_error || r.guide_reason || "Gracenote search failed";
    if (r.backups_error) backErr = r.backups_error;
    if (!guide.cands?.length && !backups.length) { S.pending.delete(id); continue; }
    if (guide.cands?.length) guideN++;
    backN += backups.length;
    S.pending.set(id, { guide, backups });
  }
  if (guideErr || backErr) toast("Auto-match was incomplete", [guideErr && `Guide: ${guideErr}`, backErr && `Backups: ${backErr}`].filter(Boolean).join(". "), "warn", 12000);
  if (!S.pending.size) { if (!guideErr && !backErr) toast("Auto-match finished", "No new suggestions. Everything already looks matched.", "info"); }
  else {
    const a = amSummary();
    toast("Auto-match done", `${a.sure} sure, ${a.review} to review, ${a.backups} backups. They are under To review; press Save to keep the checked ones.`, "ok");
    showReview();
  }
  renderFrame();
}
function checkHigh() {
  for (const [id, p] of S.pending) {
    const c = chById(id);
    // Only a station the server called a sure match (not a name shared by several stations, not one outside
    // your region), and never on a channel that has a guide or that you left as is.
    if (p.guide?.cands?.length) {
      const cand = p.guide.cands[p.guide.idx];
      p.guide.checked = !!c && !hasGuide(c) && !leftAsIs(c) && (p.guide.status ? p.guide.status === "matched" && p.guide.idx === 0 : pct(cand.score ?? cand.confidence) >= HIGH);
    }
    (p.backups || []).forEach((b) => (b.checked = highBackup(b)));
  }
  renderFrame();
}
function guideFromCandidate(c, cand) {
  // A guide is one source: a Gracenote station replaces the XMLTV id.
  return { ...(c.guide || {}), mode: "gracenote", xmltv_id: "", xmltv_provider: "", station_id: String(cand.station_id), call_sign: cand.call_sign || "", station_name: cand.name || "", confidence: cand.score ?? cand.confidence ?? null };
}
async function acceptChecked() {
  if (accepting) return;
  accepting = true;
  try { return await saveChecked(); } finally { accepting = false; if (S) refreshPendingBar(); }
}
let accepting = false;   // one Save at a time; the page redraws during a save, so the button alone cannot guard it
function highBackup(b) {
  return b.sure !== false && pct(b.score) >= HIGH;
}

async function saveChecked() {
  // Fresh channel data first (reload settles the held suggestions against it), so a guide saved on another
  // device is never replaced by a held suggestion. A reload superseded by a newer one (a background
  // follow reconcile) returns null without failing: run it once more rather than silently cancel.
  const st0 = S, reviewed = draft;
  // A failed write also clears busy. Applying an older revision could discard local checks on conflict.
  function ready() {
    if (S !== st0 || draft !== reviewed) return false;
    if (reviewed.loaded && reviewed.sent === draftKey(pendingJson(), reviewed.job)) return true;
    toast("Save stopped", "Your choices are still here. Try saving again when the server is available.", "warn");
    return false;
  }
  saveDraft();
  while (reviewed.busy) await reviewed.writing;
  if (!ready()) return;
  let ok = await reload();
  if (ok === null && S === st0) ok = await reload();
  if (!ok) return;
  // Settling against the fresh channels can itself queue a new draft revision.
  while (reviewed.busy) await reviewed.writing;
  if (!ready()) return;
  const rev = reviewed.rev;
  const out = [];
  const sentGuide = new Map();   // channel id -> the guide candidate sent, to clear exactly what was saved
  for (const [id, p] of S.pending) {
    const c = chById(id);
    if (!c) continue;
    const entry = { id };
    // A guide saved meanwhile (here or on another device) or "left as is" is never replaced by a suggestion.
    if (p.guide?.checked && p.guide.cands?.length) {
      entry.guide = guideFromCandidate(c, p.guide.cands[p.guide.idx]);
      sentGuide.set(id, p.guide.cands[p.guide.idx]);
    }
    const add = (p.backups || []).filter((b) => b.checked).map((b) => ({ provider: b.provider, stream_id: String(b.stream_id) }));
    if (add.length) entry.add_streams = add;
    if (entry.guide || entry.add_streams) out.push(entry);
  }
  if (!out.length) return;
  const st = S;
  const saved = [], failed = [];
  async function staleReview(err) {
    if (S !== st) return;
    const reason = err.message || "Suggestions changed. Review the latest choices before saving.";
    if (saved.length || failed.length) {
      const remaining = out.slice(saved.length + failed.length);
      const name = x => chById(x.id)?.name || "#" + x.id;
      const summary = (items, describe) => items.slice(0, 3).map(describe).join(", ")
        + (items.length > 3 ? ` and ${items.length - 3} more` : "");
      const details = [reason];
      if (saved.length) details.push(`Saved: ${summary(saved, name)}.`);
      if (failed.length) details.push(`Failed: ${summary(failed, f => name(f.x) + " (" + (f.err?.message || "unknown error") + ")")}.`);
      details.push(`Remaining: ${summary(remaining, name)}.`);
      toast(`${saved.length} saved, ${failed.length} failed, ${remaining.length} remaining`,
        details.join(" "), "warn", 15000);
    } else {
      toast("Save stopped", reason, "warn");
    }
    if (!await reload() || S !== st) return;
    await loadDraft();
    if (S !== st) return;
    renderFrame();
  }
  try {
    await api.applyChannels(out, rev);
    saved.push(...out);
  } catch (e) {
    if (e?.status === 409) return staleReview(e);
    // The all-at-once save failed: save channel by channel so one bad channel can't block the rest.
    for (const x of out) {
      try {
        await api.applyChannels([x], rev);
        saved.push(x);
      } catch (err) {
        if (err?.status === 409) return staleReview(err);
        failed.push({ x, err });
      }
    }
  }
  // What was saved leaves the holding area; unchecked suggestions on the same channels stay to review later.
  // Pruned by what was sent, not by the checks now: rows stay clickable while a save runs.
  for (const x of saved) {
    const p = st.pending.get(x.id);
    if (!p) continue;
    if (x.guide && p.guide?.cands?.[p.guide.idx] === sentGuide.get(x.id)) p.guide = null;
    if (x.add_streams) { const sent = new Set(x.add_streams.map(refKey)); p.backups = (p.backups || []).filter((b) => !sent.has(refKey(b))); }
    if (!p.guide?.cands?.length && !p.backups?.length) st.pending.delete(x.id);
  }
  if (S !== st) return;
  if (failed.length) {
    const names = failed.slice(0, 3).map((f) => chById(f.x.id)?.name || `#${f.x.id}`).join(", ");
    toast(`${saved.length} saved, ${failed.length} not saved`,
      `Not saved: ${names}${failed.length > 3 ? ` and ${failed.length - 3} more` : ""}. They stay checked and are kept, so press Save again. Reason: ${failed[0].err?.message || "unknown"}`, "warn", 15000);
    if (saved.length) await reload();
    else renderFrame();
    return;
  }
  // Drop remaining suggestions on channels we just saved only if nothing is left unchecked.
  toast("Saved", `${out.length} channel${out.length === 1 ? "" : "s"} updated`, "ok");
  await reload();
}
async function discardPending() {
  const n = S.pending.size;
  if (!n) return;
  const ok = await confirmDialog({ title: `Discard suggestions for ${n} channel${n === 1 ? "" : "s"}?`, message: "Unsaved Auto-match suggestions are removed. Run Auto-match again to get them back.", confirm: "Discard", danger: true });
  if (!ok || !S) return;
  S.pending.clear();
  renderFrame();
}

async function offerUnsaved() {
  const st = S;
  let saved, original;
  try {
    original = localStorage.getItem("coax.unsaved");
    saved = JSON.parse(original);
  } catch { saved = null; }
  if (!saved?.entries?.length) return;
  const ok = await confirmDialog({
    title: "Unsaved changes found",
    message: `${saved.entries.length} channel change${saved.entries.length === 1 ? "" : "s"} from ${new Date(saved.at).toLocaleString()} never reached coax. Save them now?`,
    confirm: "Save them",
  });
  if (!ok) { try { localStorage.removeItem("coax.unsaved"); } catch {} return; }
  let n = 0, dropped = 0, review = 0;
  const left = [], conflicts = [];
  for (const x of saved.entries) {
    try {
      if (x.add_streams || x.guide) await api.applyChannels([x]);
      else if (x.streams) await api.updateChannel(x.id, { streams: x.streams });
      n++;
    } catch (err) {
      // Only the permanent keep-one refusal drops its entry; other 400s (a game-held number, a
      // source clash) can clear later, so those stay saved for the next visit's replay.
      if (err?.status === 400 && err?.body?.code === "keep_one_enabled") dropped++;
      else if (err?.status === 409 && x.add_streams?.length) conflicts.push(x);
      else if (err?.status !== 404) left.push(x);
    }
  }
  // Offline changes predate review revisions. Move held backups back to the
  // checkboxes, never replay them as though the current draft had been reviewed.
  if (conflicts.length) {
    const before = draft;
    if (st && S === st && await reload() && S === st) await loadDraft();
    const restored = draft, remainingEntries = [];
    for (const x of conflicts) {
      const held = st && S === st && restored !== before ? S.pending.get(Number(x.id))?.backups : null;
      const remaining = x.add_streams.filter((ref) => {
        const item = held?.find((b) => refKey(b) === refKey(ref));
        if (!item) return true;
        item.checked = false;
        review++;
        return false;
      });
      if (remaining.length || x.guide) remainingEntries.push({ ...x, add_streams: remaining });
    }
    if (review) {
      // Keep the offline copy until the server has this unchecked revision.
      // A failed write also clears busy, and a conflict can replace the draft.
      const key = draftKey(pendingJson(), restored.job);
      saveDraft();
      while (restored.busy) await restored.writing;
      if (S !== st || draft !== restored || restored.sent !== key) {
        review = 0;
        left.push(...conflicts);
      } else {
        left.push(...remainingEntries);
        showReview();
        renderFrame();
      }
    } else left.push(...conflicts);
  }
  try {
    if (localStorage.getItem("coax.unsaved") === original) {
      if (left.length) localStorage.setItem("coax.unsaved", JSON.stringify({ at: saved.at, entries: left }));
      else localStorage.removeItem("coax.unsaved");
    }
  } catch {}
  if (S !== st) return;
  const counts = [n ? `${n} saved` : null, dropped ? `${dropped} discarded` : null,
                  left.length ? `${left.length} still not saved` : null].filter(Boolean).join(", ");
  if (review) {
    toast("Review restored backups", "Check the backups you want and press Save." +
      (left.length ? " Other unsaved changes will be offered again next time." : ""), "warn");
  } else toast(left.length ? "Changes not saved" : dropped ? "Some changes discarded" : "Saved",
        left.length ? `They will be offered again next time. (${counts})`
          : dropped ? `${counts}.`
          : `${n} channel${n === 1 ? "" : "s"} restored`,
        left.length || dropped ? "warn" : "ok");
  if (S) await reload();
}
function downloadUnsaved() {
  const rows = [];
  for (const [id, p] of S.pending) {
    const c = chById(id);
    if (!c) continue;
    const g = p.guide?.checked && p.guide.cands?.length ? guideFromCandidate(c, p.guide.cands[p.guide.idx]) : null;
    const b = (p.backups || []).filter((x) => x.checked).map((x) => ({ provider: x.provider, stream_id: String(x.stream_id), name: x.name }));
    if (g || b.length) rows.push({ id, name: c.name, guide: g, add_backups: b });
  }
  const blob = new Blob([JSON.stringify({ saved_at: new Date().toISOString(), channels: rows }, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `coax-unsaved-${new Date().toISOString().slice(0, 16).replace(/[:T]/g, "")}.json`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  toast("Downloaded", `${rows.length} channels with checked suggestions`, "ok");
}

// ---------- Guide editor ----------
function xmltvSources() {
  const fromProviders = onProviders().map((p) => ({ id: p.id, name: p.name, kind: "provider" }));
  const extra = (S.config?.xmltv_sources || []).map((x) => ({ id: x.id, name: x.name || x.id, kind: "source" }));
  return [...fromProviders, ...extra];
}
function guideModal(c) {
  const g = { mode: "none", station_id: "", xmltv_id: "", xmltv_provider: "", ...(c.guide || {}) };
  const p = S.pending.get(c.id);
  const sources = xmltvSources();
  if (!g.xmltv_provider && sources[0]) g.xmltv_provider = sources[0].id;
  const m = openModal({
    title: `Guide · ${c.name}`,
    wide: true,
    body: `
      <div class="row row-wrap" style="margin-bottom:16px">${logo(cached(c.logo || c.station_logo), c.name, "logo-lg")}<div><div style="font-weight:620;font-size:16px">${esc(c.name)}</div><div class="faint small">${esc(c.group || "")}${xmltvOnly(c) ? " · in XMLTV-only lineups" : ""}</div></div><span class="spacer"></span>
      </div>
      <div class="grid grid-2">
        <div class="stack" data-pane="gn">
          <div class="label">Gracenote station <button type="button" class="btn btn-ghost btn-sm" data-gclear style="padding:0 6px">Clear</button> <span class="faint" id="gnCur">${g.station_id ? `· current <span class="num">${esc(g.station_id)}</span>` : ""}</span></div>
          <label class="search"><span class="sr-only">Search stations</span>${icon("search")}<input class="input" id="gnQ" placeholder="Call sign, name or station id" value="${esc(c.name)}"></label>
          <label class="row small" style="gap:6px;margin-top:6px" title="Tries many spellings of the name (NYC for New York, run-together names, fewer words). Slower; use it when a channel cannot be found."><input type="checkbox" id="gnDeep"> Deep search</label>
          <div class="row" style="gap:8px"><input class="input input-sm mono" id="gnManual" inputmode="numeric" placeholder="Or type a station ID" value="${esc(g.station_id || "")}" style="flex:1"><button type="button" class="btn btn-sm" data-manual>Use this ID</button></div>
          <div class="result-list" id="gnList">${p?.guide?.cands?.length ? candList(p.guide.cands, g.station_id) : `<div class="faint small">Search to see stations.</div>`}</div>
        </div>
        <div class="stack" data-pane="xm">
          <div class="label">XMLTV channel <button type="button" class="btn btn-ghost btn-sm" data-xclear style="padding:0 6px">Clear</button> <span class="faint" id="xmCur">${g.mode === "xmltv" && g.xmltv_id ? `· current <span class="mono">${esc(g.xmltv_id)}</span>` : ""}</span></div>
          <div class="row"><select class="input" id="xmSrc" aria-label="XMLTV source" style="flex:0 0 42%">${sources.map((s) => `<option value="${esc(s.id)}" ${s.id === g.xmltv_provider ? "selected" : ""}>${esc(s.name)}${s.kind === "source" ? " (XMLTV)" : ""}</option>`).join("") || `<option value="">No sources</option>`}</select>
          <label class="search" style="flex:1"><span class="sr-only">Search XMLTV ids</span>${icon("search")}<input class="input" id="xmQ" placeholder="Search id or name"></label></div>
          <div class="result-list" id="xmList"><div class="faint small">Loading ids…</div></div>
        </div>
      </div>`,
    foot: `<span class="faint small" style="margin-right:auto" id="gSummary"></span><label class="row small" style="gap:6px;margin-right:12px" title="Reviewed: take this channel out of the Needs attention queue"><input type="checkbox" id="gLeft" ${g.reviewed ? "checked" : ""}>Left as is</label><button class="btn" data-close>Cancel</button><button class="btn" data-save-next title="Save and open the next channel in this list (Enter)">Save, next</button><button class="btn btn-primary" data-save>Save guide</button>`,
  });
  const el = m.el;
  const summary = () => {
    $("#gSummary", el).innerHTML = `Mode <b>${esc(g.mode)}</b>${g.station_id ? ` · station <span class="num">${esc(g.station_id)}</span>` : ""}${g.mode === "xmltv" && g.xmltv_id ? ` · xmltv <span class="mono">${esc(g.xmltv_id)}</span>` : ""}`;
    $$("[data-pane]", el).forEach((pane) => {
      pane.style.opacity = "1";
    });
  };
  // A guide is one source: picking a Gracenote station clears the XMLTV id, and the other way around.
  const useStation = () => {
    g.mode = "gracenote"; g.xmltv_id = ""; g.xmltv_provider = "";
    $("#xmCur", el).innerHTML = ""; $$("[data-xmid]", el).forEach((b) => b.classList.remove("picked"));
  };
  const useXmltv = () => {
    g.mode = "xmltv"; g.station_id = ""; g.call_sign = ""; g.station_name = ""; g.confidence = null;
    $("#gnCur", el).innerHTML = ""; $("#gnManual", el).value = ""; $$("[data-station]", el).forEach((b) => b.classList.remove("picked"));
  };
  summary();
  let manualOk = true;
  el.addEventListener("click", (e) => {
    if (e.target.closest("[data-manual]")) {
      const v = $("#gnManual", el).value.trim();
      if (!/^\d{1,12}$/.test(v)) { toast("Station IDs are numbers", "Example: 62420", "warn", 3000); manualOk = false; return; }
      manualOk = true;
      useStation();
      g.station_id = v; g.call_sign = ""; g.station_name = ""; g.confidence = null;
      $("#gnCur", el).innerHTML = `· current <span class="num">${esc(v)}</span>`;
      summary(); return;
    }
    if (e.target.closest("[data-gclear]")) { g.station_id = ""; g.call_sign = ""; g.station_name = ""; g.confidence = null; $("#gnCur", el).innerHTML = ""; $("#gnManual", el).value = ""; $$("[data-station]", el).forEach((b) => b.classList.remove("picked")); summary(); return; }
    if (e.target.closest("[data-xclear]")) { g.xmltv_id = ""; $$("[data-xmid]", el).forEach((b) => b.classList.remove("picked")); summary(); return; }
    const mb = e.target.closest("[data-mode]");
    if (mb) { g.mode = mb.dataset.mode; $$("[data-mode]", el).forEach((b) => b.setAttribute("aria-pressed", b === mb)); summary(); return; }
    const st = e.target.closest("[data-station]");
    if (st) {
      useStation();
      g.station_id = st.dataset.station; g.call_sign = st.dataset.call || ""; g.station_name = st.dataset.name || ""; g.confidence = st.dataset.conf ? Number(st.dataset.conf) : null;
      $("#gnManual", el).value = g.station_id;
      $("#gnCur", el).innerHTML = `· current <span class="num">${esc(g.station_id)}</span>`;
      $$("[data-station]", el).forEach((b) => b.classList.toggle("picked", b === st));
      summary(); return;
    }
    const xm = e.target.closest("[data-xmid]");
    if (xm) {
      useXmltv();
      g.xmltv_id = xm.dataset.xmid; g.xmltv_provider = $("#xmSrc", el).value;
      $("#xmCur", el).innerHTML = `· current <span class="mono">${esc(g.xmltv_id)}</span>`;
      $$("[data-xmid]", el).forEach((b) => b.classList.toggle("picked", b === xm));
      summary();
    }
  });
  let gnSeq = 0;
  const searchGn = debounce(async () => {
    const q = $("#gnQ", el).value.trim();
    const list = $("#gnList", el);
    if (!q) return;
    const seq = ++gnSeq;
    list.innerHTML = `<span class="skel" style="height:52px;border-radius:12px"></span><span class="skel" style="height:52px;border-radius:12px"></span>`;
    try {
      const quick = await api.gracenoteSearch(q, true).catch(() => []);
      if (seq !== gnSeq) return;
      if (quick.length) list.innerHTML = candList(quick, g.station_id) + `<div class="faint small" style="padding:6px 2px">Searching all of Gracenote…</div>`;
      const deep = $("#gnDeep", el).checked;
      if (deep) list.innerHTML = (quick.length ? candList(quick, g.station_id) : "") + `<div class="faint small" style="padding:6px 2px">Deep search: trying many spellings…</div>`;
      const r = await api.gracenoteSearch(q, false, deep);
      if (seq !== gnSeq) return;
      list.innerHTML = r.length ? candList(r, g.station_id) : `<div class="faint small">No stations found for “${esc(q)}”.</div>`;
    } catch (e) { if (seq === gnSeq) list.innerHTML = `<div class="callout">${icon("alert")}<div>${esc(e.message)}</div></div>`; }
  }, 200);
  $("#gnQ", el).addEventListener("input", searchGn);
  $("#gnDeep", el).addEventListener("change", searchGn);
  if (!p?.guide?.cands?.length) searchGn();
  let xmSeq = 0;
  const searchXm = debounce(async () => {
    const src = $("#xmSrc", el).value;
    const list = $("#xmList", el);
    if (!src) { list.innerHTML = `<div class="faint small">Add a provider with an XMLTV feed or an XMLTV source in Settings.</div>`; return; }
    const seq = ++xmSeq;
    try {
      // The channel's name and group rank the results (an NFL PACKAGE channel leans to NFL entries).
      const r = await api.xmltvIds(src, $("#xmQ", el).value.trim(), `${c.name} ${c.group || ""}`);
      if (seq !== xmSeq) return;
      list.innerHTML = r.length ? r.slice(0, 100).map((x) => `<button type="button" class="result ${g.mode === "xmltv" && x.id === g.xmltv_id ? "picked" : ""}" data-xmid="${esc(x.id)}">${logo(x.icon, x.name || x.id, "logo-sm")}<span class="r-main" data-pop="${esc(x.name || x.id)}"><span class="r-title">${esc(x.name || x.id)}</span><br><span class="r-sub mono">${esc(x.id)}</span></span></button>`).join("") : `<div class="faint small">No XMLTV channels match. The feed may not be downloaded yet.</div>`;
    } catch (e) { if (seq === xmSeq) list.innerHTML = `<div class="callout">${icon("alert")}<div>${esc(e.message)}</div></div>`; }
  }, 250);
  $("#xmQ", el).addEventListener("input", searchXm);
  $("#xmSrc", el).addEventListener("change", searchXm);
  $("#xmQ", el).value = c.name.replace(/^[A-Z]{2,3}\s*[|:]\s*/, "").replace(/\b(HD|FHD|UHD|4K)\b/gi, "").trim();
  searchXm();
  // The next channel in the list as shown now (captured before saving, since saving can drop it from a filter).
  const order = visibleChannels().map((x) => x.id);
  const nextId = order[order.indexOf(c.id) + 1];
  let saving = false;
  const save = async (goNext) => {
    if (saving || m.closed) return;   // a second Enter or click while saving must not save twice
    saving = true;
    try {
      // A station ID typed in the box counts even without "Use this ID" or Enter; an invalid one stops the save.
      const typed = $("#gnManual", el).value.trim();
      if (typed && typed !== g.station_id) { $("[data-manual]", el).click(); if (!manualOk) return; }
      g.reviewed = $("#gLeft", el).checked;
      // A station wins over an XMLTV id left from an older build; the server keeps only one either way.
      // A Gracenote channel without a station stays Gracenote (unmatched; a provider tvg-id is only a hint).
      g.mode = g.station_id ? "gracenote" : g.mode === "xmltv" && g.xmltv_id ? "xmltv" : g.mode === "gracenote" ? "gracenote" : "none";
      if (g.station_id) { g.xmltv_id = ""; g.xmltv_provider = ""; }
      const r = await api.updateChannel(c.id, { guide: g });
      { const ch = chById(c.id) || c; ch.guide = r && typeof r === "object" && r.id ? r.guide : g; ch.station_logo = r?.station_logo || ""; }   // merge only the guide this save owns
      settleHeld();   // drops the held guide suggestion only when a guide was saved or the channel was left as is
      toast("Guide saved", c.name, "ok", 1500);
      m.close();
      renderFrame();
      loadView();
      const next = goNext && nextId != null ? chById(nextId) : null;
      if (next) guideModal(next);
      else if (goNext) toast("End of the list", "", "info", 2000);
    } catch (err) { toastError("Could not save guide", err); } finally { saving = false; }
  };
  $("[data-save]", el).onclick = (e) => busy(e.currentTarget, () => save(false));
  $("[data-save-next]", el).onclick = (e) => busy(e.currentTarget, () => save(true));
  // Enter saves and opens the next channel; Shift+Enter saves and closes.
  // In the station ID box, Enter applies the typed ID first.
  el.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || e.isComposing) return;
    if (e.target.matches("button, select, a")) return;
    e.preventDefault();
    if (e.target.id === "gnQ") { searchGn(); return; }
    if (e.target.id === "xmQ") return;
    if (e.target.id === "gnManual" && e.target.value.trim()) {
      $("[data-manual]", el).click();
      if (!manualOk) return;   // an invalid ID warns and stays on this channel
    }
    save(!e.shiftKey);
  });
}
function candList(list, current) {
  return list.slice(0, 30).map((s) => {
    const conf = s.score ?? s.confidence;
    const sub = [s.name && s.call_sign ? s.name : "", s.affiliate, s.type, (s.countries || []).join?.(", ")].filter(Boolean).join(" · ");
    return `<button type="button" class="result ${String(s.station_id) === String(current) ? "picked" : ""}" data-station="${esc(s.station_id)}" data-call="${esc(s.call_sign || "")}" data-name="${esc(s.name || "")}" ${conf != null ? `data-conf="${esc(conf)}"` : ""}>
      ${logo(s.logo, s.call_sign || s.name, "logo-sm")}
      <span class="r-main" data-pop="${esc(s.call_sign || s.name || s.station_id)}"><span class="r-title">${esc(s.call_sign || s.name || s.station_id)} <span class="faint num">${esc(s.station_id)}</span></span><br><span class="r-sub">${esc(sub)}${s.reason ? ` · ${esc(s.reason)}` : ""}</span></span>
      ${conf != null ? confidenceHtml(conf) : ""}${s.outside ? `<span class="badge badge-warn" title="Outside your lineup area">outside</span>` : ""}</button>`;
  }).join("");
}

// ---------- Streams / backups editor ----------
const refKey = (s) => `${s.provider}:${s.stream_id}`;
// A stream list as one comparable string (keys and disabled flags, in order): the CAS refusal logic
// in orderList/sidePanel must all build it the same way, so it lives in this one place.
const streamSig = (list) => list.map((s) => `${refKey(s)}${s.disabled ? "!" : ""}`).join(",");
// A FastChannels stream is told apart by its service (DirecTV Stream), as in the search results; its id says
// nothing. Others, and one the catalog no longer has, keep the id.
const streamTag = (providers, s) => (providers.find((p) => p.id === s.provider)?.type === "fastchannels" && s.group) || s.stream_id;
// The order list of a channel's streams (#bList in el): drag, Alt+arrows, Disable, remove and, with `first`, Play first.
// `streams` is changed in place. `onDraw` runs after every redraw, `onDone` after every finished change. When `onOp`
// is given it runs instead of `onDone`, with the one edit ({type: move|disable|remove, key, occ, wasDisabled, ...}),
// so the caller can apply that edit by stream identity to the server's current list rather than replacing it wholesale.
// `wasDisabled` (and a move's `beforeDisabled`) is the edited copy's flag as captured: with the occurrence it
// identifies that copy when the stored list changed since, so the edit is refused instead of landing on another copy.
function orderList(el, streams, { first = false, keepOne = false, onDraw = null, onDone = null, onOp = null, emptyText = "No streams yet." } = {}) {
  let drag = null;   // declared here, before draw() first runs: draw checks it after a rebuild
  // A rebuild from the server replaces the draft with fresh copies: a drag holding an index (or the old
  // object) into the replaced list would splice at a stale place, so it is cancelled instead.
  const cancelDrag = () => {
    if (!drag) return;
    try { list.releasePointerCapture(drag.id); } catch {}
    drag = null;
    list.classList.remove("reordering");
    $$(".dragging", list).forEach((x) => x.classList.remove("dragging"));
  };
  // The draft was rebuilt (an earlier edit saved): keep the gesture when the same copy (key,
  // occurrence, disabled flag) is still there to rebind to, cancel only when it is gone.
  const rebindDrag = () => {
    if (!drag || !drag.s || streams.includes(drag.s)) return true;
    // A duplicated copy whose rebuild changed the list signature (another editor's reorder, or a
    // pending save of ours) cannot be told from its twin by key, occurrence and flag: those can
    // name the other copy now. Cancel rather than move the wrong one, as applyOp refuses.
    if (drag.baseCount > 1 && streamSig(streams) !== streamSig(drag.orig)) { cancelDrag(); return false; }
    const at = streams.findIndex((s, i) => refKey(s) === drag.key
      && streams.slice(0, i).filter((x) => refKey(x) === drag.key).length === drag.occ
      && !!s.disabled === drag.wasDisabled);
    if (at < 0) { cancelDrag(); return false; }
    const refreshed = streams.slice();   // cancel and the op baseline roll back to this, not the intended placement
    // Reapply the placement the pointer had reached before the rebuild (its anchor: the copy
    // now before the dragged one), or cancel when that anchor no longer resolves.
    if (drag.anchor !== undefined) {
      const [x] = streams.splice(at, 1);
      if (drag.anchor === null) {
        streams.unshift(x); drag.s = x; drag.i = 0;
      } else if (streams.filter((o) => refKey(o) === drag.anchor.key)
                     .map((o) => o.disabled ? "1" : "0").join("") !== drag.anchor.frag) {
        streams.splice(at, 0, x); cancelDrag(); return false;   // anchor copies removed/reordered: ambiguous
      } else {
        let seen = -1, pos = -1;
        for (let i = 0; i < streams.length; i++) {
          if (refKey(streams[i]) !== drag.anchor.key) continue;
          seen++;
          if (seen === drag.anchor.occ && !!streams[i].disabled === drag.anchor.disabled) { pos = i; break; }
        }
        if (pos < 0) { streams.splice(at, 0, x); cancelDrag(); return false; }
        streams.splice(pos + 1, 0, x); drag.s = x; drag.i = pos + 1;
      }
      drag.moved = true;
    } else {
      drag.s = streams[at]; drag.i = at;
    }
    drag.orig = refreshed;   // a cancel now rolls back to the refreshed list, not the stale draft
    return true;
  };
  const draw = () => {
    rebindDrag();
    // Preserve keyboard focus across the rebuild (an optimistic redraw, then a refusal or
    // recovery redraw right behind it must not drop the user back on <body> mid-edit).
    const act = typeof el.contains === "function" && el.contains(document.activeElement) ? document.activeElement : null;
    const actRow = act?.closest?.(".backup-item");
    const actCtl = actRow ? ["data-boff", "data-bdrag", "data-rm", "data-bfirst"].find((x) => act.hasAttribute?.(x)) : null;
    const actI = actRow?.dataset.i;
    // The primary row: the stream that plays first (provider type, then saved order — the
    // hub's rule, as far as the page can tell). The class and the badge name the same row.
    const eff = effectiveFirst(streams, (typeof S !== "undefined" && S?.providers) || []);
    const primary = eff ? streams.indexOf(eff) : streams.findIndex(isPlayable);
    $("#bList", el).innerHTML = streams.length ? streams.map((s, i) => `<div class="backup-item ${i === primary ? "primary" : ""} ${s.missing ? "missing" : ""} ${s.disabled ? "off" : ""}" data-i="${i}">
      <button class="drag-handle" data-bdrag aria-label="Move ${esc(s.name || s.stream_id)}, Alt plus arrow keys">${icon("grip")}</button>
      <span class="order">${i + 1}</span>
      <span class="b-main" style="flex:1;min-width:0"><span class="ellip" style="display:block;font-weight:560" data-pop="${esc(s.name || s.stream_id)}">${esc(s.name || s.stream_id)}</span><span class="faint small">${esc(providerName(S.providers, s.provider))} · <span class="num">${esc(streamTag(S.providers, s))}</span>${s.missing ? ' · <span style="color:var(--bad)">vanished</span>' : ""}${s.fc_missed ? ` · <span style="color:var(--warn)">missing from the source in the last ${s.fc_missed > 1 ? `${esc(s.fc_missed)} checks` : "check"}</span>` : ""}</span></span>
      ${fcPill(s)}
      ${i === primary ? `<span class="badge badge-accent">Primary</span>` : ""}
      ${s.disabled ? `<span class="badge badge-bad">Disabled</span>` : ""}
      ${first && i > 0 && isPlayable(s) ? `<button type="button" class="btn btn-sm btn-ghost" data-bfirst="${i}">Play first</button>` : ""}
      <label class="f-off" title="A disabled stream is never played or used as a backup"><input type="checkbox" data-boff="${i}" aria-label="Disable ${esc(s.name || s.stream_id)} (${esc(providerName(S.providers, s.provider))})" ${s.disabled ? "checked" : ""}> Disable</label>
      ${keepOne && streams.length < 2 ? "" : `<button class="btn btn-ghost btn-sm btn-icon btn-danger" data-rm="${i}" aria-label="Remove ${esc(s.name || s.stream_id)} (${esc(providerName(S.providers, s.provider))})">${icon("x")}</button>`}</div>`).join("") : `<div class="faint small">${esc(emptyText)}</div>`;
    onDraw?.();
    if (actCtl && actI != null) $(`.backup-item[data-i="${actI}"] [${actCtl}]`, el)?.focus({ preventScroll: true });
  };
  const done = () => { draw(); onDone?.(); };
  const opNow = (op) => { if (onOp) { onOp(op); } else { onDone?.(); } };
  // Which copy of its key a row is (0-based): a stored duplicate pair must not resolve to the wrong copy.
  const occOf = (i) => streams.slice(0, i).filter((s) => refKey(s) === refKey(streams[i])).length;
  const copiesOf = (k) => streams.filter((s) => refKey(s) === k).length;
  // The draft's signature (keys and disabled flags, in order) at the moment of an edit: an edit aimed at
  // a duplicated copy is refused when the stored list's signature moved (see applyOp in sidePanel).
  const sigOf = streamSig;
  // The neighbor's occurrence as the panel resolves it: with the moved stream already removed, so a moved
  // copy of the neighbor's own key does not count. Also the anchor copy's disabled flag and the copies
  // count after that removal, which (with the occurrence) identify that copy on a list another editor
  // changed since: identical duplicates are told apart by nothing else, so a changed count refuses.
  const anchorOf = (movedAt, neighborAt) => {
    const k = refKey(streams[neighborAt]);
    let occ = 0, count = 0;
    for (let i = 0; i < streams.length; i++) {
      if (i === movedAt || refKey(streams[i]) !== k) continue;
      count++;
      if (i < neighborAt) occ++;
    }
    return { beforeKey: k, beforeOcc: occ, beforeDisabled: !!streams[neighborAt].disabled, beforeCount: count };
  };
  // Focus by row index, not by key: with a duplicated ref, the key's first copy is not the moved row.
  const focusRef = (i, ctl) => {
    if (i >= 0) $(`.backup-item[data-i="${i}"] [${ctl}]`, el)?.focus({ preventScroll: true });
  };
  draw();
  // Reorder with pointer events instead of HTML drag-and-drop: the list reorders live as you move,
  // gaps between items and dropping outside an item still count, and it works the same in every browser.
  const list = $("#bList", el);
  list.addEventListener("pointerdown", (e) => {
    const it = e.target.closest(".backup-item");
    if (!it || e.button !== 0 || e.target.closest("[data-rm], [data-bfirst]")) return;
    if (drag) return;   // a second pointer cannot take over: its cancel would snapshot the reordered draft
    drag = { i: Number(it.dataset.i), y: e.clientY, on: false, id: e.pointerId, moved: false,
             s: streams[Number(it.dataset.i)], orig: streams.slice(),
             key: refKey(streams[Number(it.dataset.i)]), occ: occOf(Number(it.dataset.i)),
             baseCount: copiesOf(refKey(streams[Number(it.dataset.i)])),
             wasDisabled: !!streams[Number(it.dataset.i)].disabled };
  });
  list.addEventListener("pointermove", (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    if (e.buttons === 0) { endDrag(e, true); return; }   // released outside: the gesture is over, save nothing
    if (!rebindDrag()) return;   // the draft was rebuilt under the drag and the copy is gone
    if (!drag.on) {
      if (Math.abs(e.clientY - drag.y) < 4) return;
      drag.on = true;
      list.setPointerCapture(e.pointerId);
      list.classList.add("reordering");
      list.querySelector(`.backup-item[data-i="${drag.i}"]`)?.classList.add("dragging");
    }
    e.preventDefault();
    const items = [...list.querySelectorAll(".backup-item")];
    // New position = how many of the other rows have their middle above the pointer.
    let to = 0;
    items.forEach((it, k) => { if (k !== drag.i) { const r = it.getBoundingClientRect(); if (e.clientY > r.top + r.height / 2) to++; } });
    if (to === drag.i) return;
    // The intended anchor (the copy before the dragged one in the list without it, by
    // key/occurrence/flag), preserved across a rebuild that redraws under the drag. Captured
    // before the splice: at the tail the insertion index clamps, and streams[to - 1] after it
    // would name the dragged copy itself.
    const others = streams.filter((_, k) => k !== drag.i);
    if (to === 0 || !others.length) drag.anchor = null;
    else {
      const p = others[Math.min(to, others.length) - 1];
      let occ = 0;
      for (let i = 0; i < others.indexOf(p); i++) if (refKey(others[i]) === refKey(p)) occ++;
      drag.anchor = {key: refKey(p), occ, disabled: !!p.disabled,
                     frag: others.filter((o) => refKey(o) === refKey(p)).map((o) => o.disabled ? "1" : "0").join("")};
    }
    const [x] = streams.splice(drag.i, 1);
    streams.splice(to, 0, x);
    drag.i = to;
    drag.moved = true;
    draw();
    list.querySelector(`.backup-item[data-i="${to}"]`)?.classList.add("dragging");
  });
  const endDrag = (e, cancelled = false) => {
    if (!drag || (e && e.pointerId !== drag.id)) return;
    // Pointer capture delivers the release even outside the list: a drop outside cancels like
    // pointercancel (the pre-drag order is restored) instead of committing beside the last row.
    const rect = list.getBoundingClientRect?.();
    const outside = !!(drag.on && rect && e && typeof e.clientX === "number"
                       && (e.clientX < rect.left || e.clientX > rect.right
                           || e.clientY < rect.top || e.clientY > rect.bottom));
    if (drag.on) { try { list.releasePointerCapture(drag.id); } catch {} }
    const moved = drag.moved, key = drag.key, occ = drag.occ, at = drag.i, wasDisabled = drag.wasDisabled, orig = drag.orig, baseCount = drag.baseCount;
    drag = null;
    list.classList.remove("reordering");
    $$(".dragging", list).forEach((x) => x.classList.remove("dragging"));
    // An interrupted gesture (pointercancel, or a release outside the list) saves nothing.
    if (cancelled || outside) {
      if (orig) streams.splice(0, streams.length, ...orig);
      draw();
      return;
    }
    // The neighbor now after it, by identity: an index from this draft means nothing on a changed list.
    if (moved) opNow({ type: "move", key, occ, wasDisabled, baseCount, baseSig: orig ? sigOf(orig) : undefined,
                       ...(at + 1 < streams.length ? anchorOf(at, at + 1) : { beforeKey: null, beforeOcc: 0 }) });
  };
  list.addEventListener("pointerup", endDrag);
  list.addEventListener("pointercancel", (e) => endDrag(e, true));
  list.addEventListener("lostpointercapture", (e) => endDrag(e, true));
  el.addEventListener("keydown", (e) => {
    const h = e.target.closest("[data-bdrag]");
    if (!h || !e.altKey || !["ArrowUp", "ArrowDown"].includes(e.key)) return;
    e.preventDefault();
    const i = Number(h.closest(".backup-item").dataset.i), j = e.key === "ArrowUp" ? i - 1 : i + 1;
    if (j < 0 || j >= streams.length) return;
    const key = refKey(streams[i]), occ = occOf(i), wasDisabled = !!streams[i].disabled, baseCount = copiesOf(key), baseSig = sigOf(streams);
    [streams[i], streams[j]] = [streams[j], streams[i]];
    draw();
    opNow({ type: "move", key, occ, wasDisabled, baseCount, baseSig,
            ...(j + 1 < streams.length ? anchorOf(j, j + 1) : { beforeKey: null, beforeOcc: 0 }) });
    focusRef(j, "data-bdrag");
  });
  el.addEventListener("click", (e) => {
    const rm = e.target.closest("[data-rm]");
    if (rm) {
      const i = Number(rm.dataset.rm);
      const go = () => {
        const key = refKey(streams[i]), occ = occOf(i), wasDisabled = !!streams[i].disabled, baseCount = copiesOf(key), baseSig = sigOf(streams);
        streams.splice(i, 1);
        draw();
        opNow({ type: "remove", key, occ, wasDisabled, baseCount, baseSig });
        const at = Math.min(i, streams.length - 1);
        if (at >= 0) {   // Remove may be gone (keepOne on the last stream): land on its drag handle
          const ctl = $(`.backup-item[data-i="${at}"] [data-rm]`, el) || $(`.backup-item[data-i="${at}"] [data-bdrag]`, el);
          ctl?.focus({ preventScroll: true });
        }
      };
      go();   // keepOne hides Remove below two streams, so no last-stream confirmation can be reached
      return;
    }
    const top = e.target.closest("[data-bfirst]");
    if (top) {
      const s = streams[Number(top.dataset.bfirst)];
      if (!s || s.disabled || s.missing) return;   // a stream that cannot play is never promoted to first
      const key = refKey(s), occ = occOf(Number(top.dataset.bfirst)), wasDisabled = !!s.disabled, baseCount = copiesOf(key), baseSig = sigOf(streams);
      const [x] = streams.splice(Number(top.dataset.bfirst), 1); streams.unshift(x);
      draw();
      // A distinct "first" op, not a move beside the old head: on a list another editor reordered, the
      // stream still goes to the head rather than beside a stream that is no longer first.
      opNow({ type: "first", key, occ, wasDisabled, baseCount, baseSig });
      focusRef(0, "data-bdrag");
    }
  });
  el.addEventListener("change", (e) => {
    const t = e.target.closest("[data-boff]");
    if (!t) return;
    const i = Number(t.dataset.boff);
    const key = refKey(streams[i]), occ = occOf(i), wasDisabled = !!streams[i].disabled, baseCount = copiesOf(key), baseSig = sigOf(streams);
    streams[i].disabled = t.checked;
    draw();
    opNow({ type: "disable", key, occ, wasDisabled, baseCount, baseSig, disabled: t.checked });
    focusRef(i, "data-boff");
  });
  draw.cancelDrag = cancelDrag;   // the panel cancels an armed drag when it closes (Escape/backdrop)
  return draw;
}
const streamRefs = (streams) => streams.map((s) => ({ provider: s.provider, stream_id: String(s.stream_id), ...(s.disabled ? { disabled: true } : {}) }));
const allDisabled = (streams) => streams.length && streams.every((s) => s.disabled);
const KEEP_ONE = ["Keep one stream enabled", "A channel needs at least one stream that is not disabled."];
function streamsModal(c) {
  const streams = (c.streams || []).map((s) => ({ ...s }));
  let openedRefs = streamRefs(streams);   // the compare-and-swap base for Save (see below); reset only by loading the current streams after a 409
  let conflict = false;   // a 409 left the dialog on a stale base: Save refuses until the current streams are loaded
  const p = S.pending.get(c.id);
  const m = openModal({
    title: `Streams · ${c.name}`,
    wide: true,
    body: `
      <p class="muted small" style="margin-bottom:14px">The first stream is the primary. When a stream fails or its provider has no free line, coax tries the others, the most reliable first (by Smart Standby score), in this order when they tie. Drag to reorder.</p>
      <div class="callout" id="bConflict" hidden style="margin-bottom:14px">${icon("alert")}<div><b>Streams changed elsewhere</b> since this dialog opened, so your draft was not saved. Load the current streams to start from them (your draft edits will be discarded), or close and reopen this dialog.
        <div style="margin-top:8px"><button type="button" class="btn btn-sm" data-bload-current>Load current streams</button></div></div></div>
      <div class="grid grid-2">
        <div class="stack"><div class="label">Order</div><div class="backup-list" id="bList"></div>
          ${p?.backups?.length ? `<div class="label" style="margin-top:6px">Suggested</div><div class="backup-list" id="bSugg"></div>` : ""}</div>
        <div class="stack"><div class="label">Add from any provider</div>
          <div class="row"><select class="input input-sm" id="bProv" style="flex:0 0 40%"><option value="">All providers</option>${onProviders().map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("")}</select>
          <label class="search" style="flex:1"><span class="sr-only">Search streams</span>${icon("search")}<input class="input input-sm" id="bQ" value="${esc(c.name.replace(/^[A-Z]{2,3}\s*[|:]\s*/, ""))}"></label></div>
          ${switchHtml("", false, "Include unselected groups", 'id="bAll"')}
          <div class="result-list" id="bRes" style="max-height:360px;overflow:auto"></div></div>
      </div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>Save streams</button>`,
  });
  const el = m.el;
  const resultHtml = (s, extra = "") => `<button type="button" class="result"${s.reason ? ` title="${esc(s.reason)}"` : ""} data-add='${esc(JSON.stringify({ provider: s.provider, stream_id: String(s.stream_id), name: s.name, group: s.group }))}'>${logo(s.logo, s.name, "logo-sm")}<span class="r-main"><span class="r-title ellip">${esc(s.name)}</span><br><span class="r-sub">${esc(providerName(S.providers, s.provider))}${s.group ? ` · ${esc(s.group)}` : ""}${s.reason ? ` · ${esc(s.reason)}` : ""}</span></span>${extra ? `<span class="badge">${esc(extra)}</span>` : ""}${icon("plus", 'style="width:16px;height:16px;color:var(--accent)"')}</button>`;
  const draw = orderList(el, streams, {
    keepOne: true,   // the dialog cannot empty the list (its save would be refused): add a replacement first
    emptyText: "No streams. Add one from the right.",
    onDraw: () => {
      const sg = $("#bSugg", el);
      if (!sg) return;
      const keys = new Set(streams.map(refKey));
      const left = p.backups.filter((b) => !keys.has(refKey(b)));
      sg.innerHTML = left.length ? left.map((b) => resultHtml(b, `${pct(b.score)}%`)).join("") : `<div class="faint small">All suggestions added.</div>`;
    },
  });
  const closeStreamsNow = m.close;
  m.close = () => { draw.cancelDrag?.(); closeStreamsNow(); };   // Escape/backdrop: an armed drag saves nothing
  el.addEventListener("click", (e) => {
    if (e.target.closest("[data-bload-current]")) {
      busy(e.target.closest("[data-bload-current]"), async () => {
        try {
          const cur = await api.getChannel(c.id);
          const fresh = (cur.streams || []).map((s) => ({ ...s }));
          streams.splice(0, streams.length, ...fresh);
          openedRefs = streamRefs(fresh);   // the only reset of the compare-and-swap base: the user chose this
          conflict = false;
          const box = $("#bConflict", el);
          if (box) box.hidden = true;
          draw();
        } catch (err) { toastError("Could not load the current streams", err); }
      });
      return;
    }
    const add = e.target.closest("[data-add]");
    if (add) {
      const s = JSON.parse(add.dataset.add);
      if (streams.some((x) => refKey(x) === refKey(s))) { toast("Already in the list", s.name, "info", 2000); return; }
      // Ahead of the first stream of a provider type the hub plays later (an FC stream above IPTV), so a stream
      // that becomes Primary is at the top, not under the streams it outranks. Keep same-rank streams in their
      // existing order (a later add goes after them, not before).
      const rank = (x) => providerRank(S.providers.find((p) => String(p.id) === String(x.provider))?.type);
      const sr = rank(s);
      let at = -1;
      for (let i = streams.length - 1; i >= 0; i--) if (rank(streams[i]) === sr) { at = i + 1; break; }
      if (at < 0) at = streams.findIndex((x) => rank(x) > sr);
      at < 0 ? streams.push(s) : streams.splice(at, 0, s); draw();
    }
  });
  let seq = 0;
  const search = debounce(async () => {
    const q = $("#bQ", el).value.trim();
    const res = $("#bRes", el);
    const n = ++seq;
    res.innerHTML = `<span class="skel" style="height:48px;border-radius:12px"></span>`.repeat(3);
    try {
      const r = normalizePage(await api.streams({ provider: $("#bProv", el).value, q, offset: 0, limit: 50, all_groups: $("#bAll", el).checked ? 1 : "" }));
      if (n !== seq) return;
      res.innerHTML = r.items.length ? r.items.map((s) => resultHtml(s)).join("") : `<div class="faint small">No streams match.</div>`;
    } catch (err) { if (n === seq) res.innerHTML = `<div class="callout">${icon("alert")}<div>${esc(err.message)}</div></div>`; }
  }, 250);
  // The provider and "Include unselected groups" picked last time stay picked for the next channel.
  let pick = {};
  try { pick = JSON.parse(localStorage.getItem("coax.streams.add") || "{}") || {}; } catch {}
  if (Array.from($("#bProv", el).options || []).some((o) => o.value === pick.provider)) $("#bProv", el).value = pick.provider;
  $("#bAll", el).checked = !!pick.all;
  const remember = () => { try { localStorage.setItem("coax.streams.add", JSON.stringify({ provider: $("#bProv", el).value, all: $("#bAll", el).checked })); } catch {} search(); };
  $("#bQ", el).addEventListener("input", search);
  $("#bProv", el).addEventListener("change", remember);
  $("#bAll", el).addEventListener("change", remember);
  search();
  $("[data-save]", el).onclick = (e) => busy(e.currentTarget, async () => {
    const st = S;
    try {
      if (conflict) { toast("Streams changed elsewhere", "Load the current streams above before saving.", "warn"); return; }
      if (allDisabled(streams) && openedRefs.some((s) => !s.disabled)) { toast(...KEEP_ONE, "warn"); return; }
      // Compare-and-swap against the list as opened: a change elsewhere since then refuses (409)
      // instead of being overwritten by this dialog's whole-list save.
      const r = await api.updateChannel(c.id, { streams: streamRefs(streams), was_streams: openedRefs });
      toast("Streams saved", c.name, "ok", 2500);
      m.close();
      if (S !== st) return;   // left and returned meanwhile: the save landed, but this response must not touch the new visit
      { const ch = chById(c.id) || c; ch.streams = (r && r.id ? r.streams : streams).map((s) => ({ ...s })); }   // merge only the streams this save owns
      settleHeld();   // drops only the held backups the channel now has; the others stay to review
      renderFrame();
      loadView();
    } catch (err) {
      if (err.status === 409) {
        // The draft is kept for the user to compare, never saved over the new base unseen: saving
        // stays refused until they explicitly load the current streams (or close and reopen).
        conflict = true;
        const box = $("#bConflict", el);
        if (box) box.hidden = false;
        toast("Streams changed elsewhere", "Your draft was not saved. Load the current streams to continue.", "warn");
      } else toastError("Could not save streams", err);
    }
  });
}

// ---------- Side panel ----------
// A row's panel: its streams (each change saved at once, like dragging on the Status card; saving an order never
// switches a playing stream) and the channel's dialogs. Opens on the channel's current streams, so a Smart Standby
// promotion or a Disable from the Status card since the page loaded is not saved over.
async function sidePanel(c) {
  const st = S;
  const enabledAtStart = c.enabled;
  // Reserve the panel before the read with a token: only the latest click's read may open it, so
  // overlapping reads (A pending, B clicked, A clicked again) cannot open duplicate panels with
  // separate edit queues. A superseded read drops out silently.
  const token = st ? (st._panelSeq = (st._panelSeq || 0) + 1) : 0;
  if (st) st._panelToken = token;
  const enabledSeqAtStart = st?._enabledSeq?.get(c.id) || 0;   // any enabled write confirmed after this predates the panel read below
  const mine = () => !!st && S === st && st._panelToken === token;
  const releasePanel = () => { if (st && st._panelToken === token) st._panelToken = null; };
  let freshCh;
  try { freshCh = await api.getChannel(c.id); }
  catch (err) { const current = mine(); releasePanel(); if (current) toastError("Could not load the channel", err); return; }
  if (!mine()) { releasePanel(); return; }
  if (Array.isArray(freshCh.streams)) c.streams = freshCh.streams.map((s) => ({ ...s }));   // streams only: a toggle confirmed while this read was in flight must not revert
  if ((st?._enabledSeq?.get(c.id) || 0) === enabledSeqAtStart && c.enabled === enabledAtStart && typeof freshCh.enabled === "boolean") c.enabled = freshCh.enabled;   // a confirmed toggle since the read started wins, even one that restored the start value
  const streams = (c.streams || []).map((s) => ({ ...s }));
  let saved = streams.map((s) => ({ ...s }));
  const m = openModal({
    title: c.name,
    body: `<div class="row row-wrap side-acts">
        ${switchHtml("", c.enabled !== false, "On", `data-side-on="${c.id}" aria-label="Channel on"`)}
        <button class="btn btn-sm" data-side="guide">${icon("guide")}Guide</button>
        <button class="btn btn-sm" data-side="edit">${icon("edit")}Name, number, group, logo</button>
        <button class="btn btn-sm" data-side="lineups">${icon("lineups")}Lineups</button>
        <button class="btn btn-sm" data-side="streams">${icon("plus")}Add backup</button></div>
      <div class="label" style="margin:16px 0 6px">Streams</div>
      <p class="faint small" style="margin-bottom:10px">The first plays first; the others are backups. Changes save at once. Reordering never switches a stream that is playing, but disabling or removing the stream that is playing moves playback to the next enabled stream.</p>
      <div class="backup-list" id="bList"></div>`,
  });
  m.el.classList.add("side");
  m.el.parentElement.classList.add("side-back");
  const closePanel = m.close;
  m.close = () => { releasePanel(); closePanel(); };
  let queue = Promise.resolve();
  let pendingOps = 0;   // edits queued or running: a landed save must not rebuild the draft under them
  // Each edit is applied by stream identity to the server's current list when its turn comes, so a stream
  // added, removed or disabled elsewhere while the panel is open is preserved, and a queued edit behind a
  // failed one still applies (or reports itself gone). The panel's draft shows the edits at once; a failed
  // edit rebuilds the draft from the server.
  const rebuild = (cur) => {
    const fresh = (cur && Array.isArray(cur.streams) ? cur.streams : []).map((s) => ({ ...s }));
    streams.splice(0, streams.length, ...fresh);
    saved = fresh.map((s) => ({ ...s }));
    if (cur && S === st && S) { const ch = chById(c.id) || c; ch.streams = fresh.map((s) => ({ ...s })); }   // streams only: a confirmed toggle must not be overwritten
  };
  const applyOp = async (op) => {
    // The edit still saves when the user has left the page (it needs no page state, and the draft already
    // showed it); only the page-state touches below wait for the panel to still own the page, checked
    // after every await, before anything is assigned into it.
    const cur = await api.getChannel(c.id);
    const mine = () => S === st && !!S;
    if (mine()) { const ch = chById(c.id) || c; ch.streams = (cur.streams || []).map((s) => ({ ...s })); }
    const refs = (cur.streams || []).map((s) => ({ ...s }));
    saved = refs.map((s) => ({ ...s }));   // recovery copy: this fresh read, before the edit applies
    const refuse = (text, list = cur, title = "Streams changed elsewhere") => {
      // Reported even after leaving the page (the toast is global; the draft showed an edit that did
      // not save): only the page-state rebuild waits for the panel to still own the page.
      toast(title, text, "warn");
      if (!mine()) return;
      if (pendingOps > 1) return;   // later queued edits own the draft now; the last one reconciles
      rebuild(list);
      if (!m.closed) draw();
    };
    // The exact copy the user edited (a stored duplicate pair resolves to its own occurrence). When the
    // copies count changed since the capture, or the occurrence now lands on a copy whose disabled flag
    // differs from the captured one, the stored list changed underneath: that copy may be a different
    // stream (identical duplicates are told apart by nothing else), so refuse rather than edit it.
    const copies = refs.map((s, i) => (refKey(s) === op.key ? i : -1)).filter((i) => i >= 0);
    const idx = copies[op.occ || 0] ?? -1;
    if (idx < 0) {
      refuse("That stream is no longer on this channel; showing the latest.");
      return;
    }
    if ((op.baseCount !== undefined && copies.length !== op.baseCount)
        || (op.wasDisabled !== undefined && !!refs[idx].disabled !== op.wasDisabled)) {
      refuse("That stream changed since the panel opened; showing the latest. Please try the edit again.");
      return;
    }
    // A duplicated target or anchor is told apart only by its place: when duplicates are involved and
    // the stored list's order moved since the capture (same copies, same flags, different order),
    // the occurrence may now name another copy, so refuse rather than guess.
    if (((op.baseCount || 0) > 1 || (op.beforeCount || 0) > 1) && op.baseSig !== undefined
        && streamSig(refs) !== op.baseSig) {
      refuse("That stream changed since the panel opened; showing the latest. Please try the edit again.");
      return;
    }
    if (op.type === "remove") {
      if (refs.length < 2) {
        refuse("A channel needs at least one stream; add one before removing this one.", cur, "Keep one stream");
        return;
      }
      refs.splice(idx, 1);
    } else if (op.type === "disable") refs[idx].disabled = !!op.disabled;
    else if (op.type === "first") {
      // The button is not offered for a stream that cannot play, but it may have stopped being one
      // (provider switched off, no longer listed, or FastChannels-blocked) since the panel opened:
      // say so instead of saving an order whose head cannot play.
      const refusal = playFirstRefusal(refs[idx]);
      if (refusal) {
        refuse(refusal[0], cur, refusal[1]);
        return;
      }
      const [x] = refs.splice(idx, 1);
      refs.unshift(x);
    } else if (op.type === "move") {
      // Insert before the neighbor the draft named; if it is gone from the stored list (or the occurrence
      // now lands on a different copy of it), refresh rather than guess a position from an index into a
      // list that has moved.
      const [x] = refs.splice(idx, 1);
      if (op.beforeKey == null) refs.push(x);
      else {
        let at = -1, seen = 0;
        for (let i = 0; i < refs.length; i++) {
          if (refKey(refs[i]) === op.beforeKey) { if (seen === (op.beforeOcc || 0)) { at = i; break; } seen++; }
        }
        const anchorCount = refs.filter((s) => refKey(s) === op.beforeKey).length;
        if (at < 0 || (op.beforeCount !== undefined && op.beforeCount !== null && anchorCount !== op.beforeCount)
            || (op.beforeDisabled !== undefined && op.beforeDisabled !== null
            && !!refs[at].disabled !== op.beforeDisabled)) {
          refuse(at < 0 ? "The stream this one was moving beside is gone; showing the latest."
                        : "The stream this one was moving beside changed since the panel opened; showing the latest. Please try the edit again.");
          return;
        }
        refs.splice(at, 0, x);
      }
    }
    if (allDisabled(refs) && (cur.streams || []).some((s) => !s.disabled)) {
      refuse(KEEP_ONE[1], cur, KEEP_ONE[0]);   // only a transition from playable to none: a pure reorder of an all-disabled list stands
      return;
    }
    let r;
    try {
      r = await api.updateChannel(c.id, { streams: streamRefs(refs), was_streams: streamRefs(cur.streams || []) });
    } catch (err) {
      if (err.status !== 409) throw err;
      // The list moved between our read and this save (the compare-and-swap base no longer matches):
      // refuse like the other changed-elsewhere paths, rebuilt from a fresh read.
      let latest = cur;
      try { latest = await api.getChannel(c.id); } catch {}
      refuse("That stream changed since the panel opened; showing the latest. Please try the edit again.", latest);
      return;
    }
    saved = (r && r.id ? r.streams : refs).map((s) => ({ ...s }));
    if (!mine()) return;   // the save landed; never touch page state that no longer belongs to this panel
    { const ch = chById(c.id) || c; ch.streams = saved.map((s) => ({ ...s })); }   // streams only: never revert a confirmed toggle
    settleHeld();
    refreshPendingBar();   // a settled suggestion must leave the bar (and the held draft) too
    renderRows();
    loadView();
    // The draft predates a stream another surface added, removed or disabled: show the list as stored now
    // (queued edits behind this one still apply by identity when their turn comes). While later ops are
    // pending the draft already carries their edits, so rebuilding it now would roll them back on screen
    // (and a re-click would be refused as changed-underneath); the last queued op reconciles instead.
    if (pendingOps <= 1 && streamSig(streams) !== streamSig(saved)) {
      rebuild(chById(c.id) || c);
      if (!m.closed) draw();
    }
  };
  const onOp = (op) => {
    pendingOps++;
    queue = queue.then(() => applyOp(op)).catch(async (err) => {
      // Said out loud even off the page: a failed save is not a save, and the draft showed the edit.
      toastError("Could not save streams", err);
      if (S !== st || !S) return;   // left the page mid-save: the server state is the truth on return
      if (pendingOps > 1) { if (!m.closed) draw(); return; }   // later queued edits own the draft now
      let recovered = null;
      try { recovered = await api.getChannel(c.id); } catch {}
      if (S !== st || !S) return;   // left while the recovery read was in flight: draw() would read a null page state
      if (pendingOps > 1) { if (!m.closed) draw(); return; }   // queued while the recovery read was in flight: it reconciles
      if (recovered) rebuild(recovered);
      else streams.splice(0, streams.length, ...saved.map((s) => ({ ...s })));   // last confirmed list
      if (!m.closed) draw();
    }).finally(() => { pendingOps--; });
  };
  const draw = orderList(m.el, streams, { first: true, keepOne: true, onOp });
  const closePanelNow = m.close;
  m.close = () => { draw.cancelDrag?.(); closePanelNow(); };   // Escape/backdrop: an armed drag saves nothing
  m.el.addEventListener("change", async (e) => {
    const t = e.target.closest("[data-side-on]");
    if (!t) return;
    const wasOn = chById(c.id)?.enabled !== false;
    try {
      await setChannelEnabled(c.id, t.checked);
      if (S !== st || !S) return;   // left the page: the server took it; never touch page state
      renderFrame();   // counters, To review and the row's switch
      loadView();      // on or off moves it between tabs
    } catch (err) {
      // Back to the last confirmed state; an earlier queued write may have landed before the
      // failure, in which case the confirmed state moved and the view refreshes with it.
      if (S === st) {
        const on = chById(c.id)?.enabled !== false;
        t.checked = on;
        if (on !== wasOn) { renderFrame(); loadView(); }
        toastError("Could not update channel", err);
      }
    }
  });
  m.el.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-side]");
    if (!b) return;
    const panelSeq = st?._panelSeq || 0;
    m.close();
    await queue;   // a dialog opens on the streams the panel saved
    if (S !== st || !S || (st._panelSeq || 0) !== panelSeq) return;   // a newer panel owns the page now
    const ch = chById(c.id) || c;
    if (b.dataset.side === "guide") guideModal(ch);
    else if (b.dataset.side === "edit") editModal(ch);
    else if (b.dataset.side === "lineups") lineupModal([ch.id]);
    else streamsModal(ch);
  });
}

// ---------- Lineup membership ----------
function lineupModal(ids) {
  if (!S.lineups.length) { toast("No lineups yet", "Create one on the Lineups page.", "warn"); return; }
  const chans = ids.map(chById).filter(Boolean);
  const state = new Map(S.lineups.map((l) => {
    const n = chans.filter((c) => lineupsOf(c).includes(l.id)).length;
    return [l.id, n === 0 ? false : n === chans.length ? true : null];
  }));
  const m = openModal({
    title: chans.length === 1 ? `Lineups · ${chans[0].name}` : `Lineups for ${chans.length} channels`,
    body: `<p class="muted small" style="margin-bottom:12px">A channel can be in any number of lineups. Each lineup is its own source in the DVR.</p>
      <div class="group-list">${S.lineups.map((l) => `<label class="group-item">${checkHtml(state.get(l.id) === true, `data-l="${esc(l.id)}"`)}<span class="gname">${esc(l.name)}</span><span class="badge ${guideBadge(l.guide)}">${esc(l.guide || "per-channel")}</span></label>`).join("")}</div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>Save</button>`,
  });
  $$("[data-l]", m.el).forEach((cb) => { if (state.get(cb.dataset.l) === null) cb.indeterminate = true; cb.onchange = () => state.set(cb.dataset.l, cb.checked); });
  $("[data-save]", m.el).onclick = (e) => busy(e.currentTarget, async () => {
    let saved = 0;
    try {
      for (const c of chans) {
        const cur = new Set(lineupsOf(c));
        for (const [lid, v] of state) { if (v === true) cur.add(lid); else if (v === false) cur.delete(lid); }
        const r = await api.updateChannel(c.id, { lineups: [...cur] });
        const now = chById(c.id) || c;   // the current record: a follow may have replaced it mid-save
        now.lineups = r?.lineups || [...cur];
        saved++;
      }
      invalidate("lineups");
      try { setLineups(await loadLineups(true)); } catch {}
      toast("Lineups updated", "", "ok", 2000);
      m.close();
      renderFrame();
      loadView();
    } catch (err) {
      toastError("Could not update lineups", err);
      if (saved) {   // earlier channels committed: the list behind must not keep showing their old lineups
        invalidate("lineups");
        try { setLineups(await loadLineups(true)); } catch {}
        renderFrame();
        loadView();
      }
    }
  });
}
export function guideBadge(g) {
  return { gracenote: "badge-accent", xmltv: "badge-info", both: "badge-copper" }[g] || "";
}

// ---------- Channel details ----------
function editModal(c) {
  const m = openModal({
    title: `Edit · ${c.name}`,
    body: `<div class="form-grid">
      <div class="field full"><label for="eName">Name</label><input class="input" id="eName" value="${esc(c.name)}" autofocus></div>
      <div class="field"><label for="eNum">Number</label><input class="input mono" id="eNum" value="${esc(c.number ?? "")}"></div>
      <div class="field"><label for="eGroup">Group</label><input class="input" id="eGroup" value="${esc(c.group || "")}"></div>
      <div class="field full"><label for="eLogo">Logo URL</label><div class="row">${logo(c.logo, c.name)}<input class="input mono" id="eLogo" value="${esc(c.logo || "")}" placeholder="https://"></div></div>
      <div class="field full"><span class="label">Stream URL for this channel</span><div class="copy-field"><code class="mono">/stream/${esc(c.uuid || "")}.ts</code></div><span class="hint">Channel id <span class="num">${c.id}</span>. The uuid never changes.</span></div>
    </div>`,
    foot: `<button class="btn btn-danger" data-del data-need="admin" style="margin-right:auto">${icon("trash")}Delete</button><button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>Save</button>`,
  });
  $("[data-save]", m.el).onclick = (e) => busy(e.currentTarget, async () => {
    const body = { name: $("#eName", m.el).value.trim(), number: $("#eNum", m.el).value.trim(), group: $("#eGroup", m.el).value.trim(), logo: $("#eLogo", m.el).value.trim() };
    if (!body.name) { toast("Name is required", "", "warn"); return; }
    try { const r = await api.updateChannel(c.id, body); const cur = chById(c.id) || c; const vals = r && r.id ? r : body;
      for (const k of ["name", "number", "group", "logo"]) if (k in vals) cur[k] = vals[k];   // only this dialog's fields, on the current record
      cur.station_logo = vals.station_logo || "";
      m.close(); renderFrame(); loadView(); toast("Saved", c.name, "ok", 2000); }
    catch (err) { toastError("Could not save channel", err); }
  });
  $("[data-del]", m.el).onclick = async () => {
    m.close();
    if (!(await confirmDialog({ title: `Delete ${c.name}?`, message: "It disappears from every lineup.", confirm: "Delete", danger: true }))) return;
    try { await api.deleteChannel(c.id); S.channels = S.channels.filter((x) => x.id !== c.id); S.selected.delete(c.id); S.pending.delete(c.id); renderFrame(); loadView(); toast("Deleted", c.name, "ok"); }
    catch (err) { toastError("Delete failed", err); }
  };
}

// ---------- Catalog ----------
function catalogHtml() {
  return `<div class="catalog-head">
      <div class="row"><h2 style="font-size:15px;font-weight:620">Add channels</h2><span class="spacer"></span><span class="faint small num" id="catTotal"></span><button class="btn btn-ghost btn-sm btn-icon" data-act="toggle-catalog" aria-label="Close">${icon("x")}</button></div>
      <div class="catalog-filters" id="catFilters">${catalogFiltersHtml()}</div>
      <label class="search"><span class="sr-only">Search catalog</span>${icon("search")}<input class="input input-sm" id="catQ" placeholder="Search streams" value="${esc(S.cat.q)}"></label>
    </div>
    <div class="catalog-list" id="catList"></div>
    <div class="catalog-foot" id="catFoot"></div>`;
}
function catalogFiltersHtml() {
  const groups = S.cat.groups.filter((g) => !S.cat.provider || g.provider === S.cat.provider);
  return `<select class="input input-sm" data-cat-provider aria-label="Provider"><option value="">All providers</option>${onProviders().map((p) => `<option value="${esc(p.id)}" ${S.cat.provider === p.id ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select>
    <select class="input input-sm" data-cat-group aria-label="Group"><option value="">Selected groups</option>${groups.map((g) => `<option value="${esc(g.name)}" ${S.cat.group === g.name ? "selected" : ""}>${esc(g.name)}${g.count != null ? ` (${g.count})` : ""}</option>`).join("")}</select>`;
}
function renderCatalogFilters() {
  const f = $("#catFilters", root);
  if (!f) return;
  // Replacing the selects drops focus out of the dialog when the group load lands mid-tabbing: put it
  // back on the same select (or the search when it is gone), and never move focus that is elsewhere.
  const active = document.activeElement;
  const attr = active && f.contains(active)
    ? ["data-cat-provider", "data-cat-group"].find((n) => active.hasAttribute?.(n)) : null;
  f.innerHTML = catalogFiltersHtml();
  if (attr) (f.querySelector(`[${attr}]`) || $("#catQ", root))?.focus({ preventScroll: true });
}
// Some local affiliates have a broken image on one feed and a working one on another.
// Only borrow artwork when the same provider identifies the exact station in its US guide.
let catalogLogoQueue = Promise.resolve();
const localCall = (stream) => !stream.tvg_id && /-([KW][A-Z]{3})$/.exec(stream.name)?.[1];
function stationLogos(st, provider, call) {
  const cache = st.cat.stationLogos ??= new Map();
  const key = provider + ":" + call;
  if (cache.has(key)) return cache.get(key);
  // A provider's image host can go down for a whole page. Search one station at a time,
  // and only if the current page still has a feed that needs the result.
  const lookup = catalogLogoQueue.then(async () => {
    if (S !== st || !st.cat.open || st.cat.loading ||
        !st.cat.items.some(s => s.provider === provider && localCall(s) === call)) {
      cache.delete(key);
      return [];
    }
    const page = normalizePage(await api.streams({ provider, q: call, all_groups: 1, limit: 100 }));
    if (page.total > page.items.length) return [];
    return page.items.filter(item => item.provider === provider && /^https?:\/\//i.test(item.logo) &&
      /^\d*([KW][A-Z]{3})\.us$/i.exec(item.tvg_id || "")?.[1].toUpperCase() === call);
  }).catch(() => {
    // Keep initials for this render. A later image failure can try again.
    cache.delete(key);
    return [];
  });
  cache.set(key, lookup);
  catalogLogoQueue = lookup;
  return lookup;
}
async function recoverCatalogLogo(st, span, img) {
  if (S !== st) return;
  const row = span.closest("[data-k]");
  const stream = row && st.cat.items[row.dataset.idx];
  if (!stream || row.dataset.k !== refKey(stream)) return;
  // A null entry lets a redraw try the original without retrying a broken replacement.
  if (st.cat.recoveredLogos?.has(stream)) {
    st.cat.recoveredLogos.set(stream, null);
    return;
  }
  const call = localCall(stream);
  if (!call) return;
  const matches = await stationLogos(st, stream.provider, call);
  if (S !== st || !span.isConnected || st.cat.items[row.dataset.idx] !== stream) return;
  const logos = new Set(matches.filter(item => item.stream_id !== stream.stream_id && item.logo !== stream.logo)
    .map(item => item.logo));
  if (logos.size !== 1) return;
  const [src] = logos;
  // Keep the replacement across selection redraws, but forget it when the catalog reloads.
  (st.cat.recoveredLogos ??= new WeakMap()).set(stream, src);
  img.src = src;
  span.replaceChildren(img);
}
function wireCatalog() {
  const q = $("#catQ", root);
  if (!q) return;
  const st = S;
  q.oninput = debounce(() => {
    if (S !== st) return;
    S.cat.q = q.value;
    S.cat.offset = 0;
    catFiltersChanged();
    loadCatalog();
  }, 220);
  renderCatalogList();   // the panel was just rebuilt: paint its state even for a settled empty result
  const list = $("#catList", root);
  list.addEventListener("logoerror", (e) => recoverCatalogLogo(st, e.target, e.detail));
  list.addEventListener("click", (e) => {
    const row = e.target.closest("[data-k]");
    if (!row || !isRowClick(e.target, row, e)) return;
    e.preventDefault();
    toggleCatalogRow(row, e.shiftKey);
  });
  list.addEventListener("keydown", (e) => keyToggle(e, "[data-k]", toggleCatalogRow));
}
// A catalog row (selection.js): Shift for a range from the last row clicked; the keyboard stays on the row.
function toggleCatalogRow(row, shift) {
  const c = S.cat;
  const on = !c.selected.has(row.dataset.k);
  const byKey = new Map(c.items.map((s) => [refKey(s), s]));
  for (const k of rangeKeys([...byKey.keys()], c.anchor, row.dataset.k, shift)) {
    on ? c.selected.set(k, byKey.get(k)) : c.selected.delete(k);
  }
  c.anchor = row.dataset.k;
  const focused = document.activeElement === row;
  renderCatalogList();
  if (focused) refocus($("#catList", root), "data-k", row.dataset.k);
}
// Bulk actions never act on streams a new search or filter hides.
function catFiltersChanged() { S.cat.selected.clear(); S.cat.anchor = null; }
async function loadCatalogGroups() {
  const st = S, out = [];
  await Promise.all(onProviders().map(async (p) => {
    try {
      const { groups, selected } = normalizeGroups(await api.getGroups(p.id), p);
      groups.filter((g) => selected.has(g.name)).forEach((g) => out.push({ ...g, provider: p.id }));
    } catch {}
  }));
  if (S !== st) return;
  S.cat.groups = out;
  renderCatalogFilters();
}
let catSeq = 0;
async function loadCatalog() {
  if (!S || !S.cat.open) return;
  const st = S, seq = ++catSeq;
  S.cat.loading = true;
  renderCatalogList();
  try {
    const r = normalizePage(await api.streams({ provider: S.cat.provider, group: S.cat.group, q: S.cat.q.trim(), offset: S.cat.offset, limit: PER_PAGE }));
    if (S !== st || seq !== catSeq) return;
    S.cat.items = r.items;
    S.cat.total = r.total;
    S.cat.error = null;
  } catch (e) {
    if (S !== st || seq !== catSeq) return;
    S.cat.items = [];
    S.cat.total = 0;
    S.cat.error = e.message;
  }
  S.cat.loading = false;
  renderCatalogList();
}
// FastChannels says why a channel it lists cannot play right now ("inactive", "DRM, no bridge"...); other providers send none.
const fcPill = (s) => (s && s.fc_state ? `<span class="badge badge-warn" style="max-width:100%;min-width:0;align-self:flex-start" title="FastChannels: ${esc(s.fc_state)}">${icon("alert", 'style="width:11px;height:11px"')}<span class="ellip">${esc(s.fc_state)}</span></span>` : "") + (s && (s.sign_in || s.never) ? signInBadge(s.sign_in, s.never) : "");
function renderCatalogList() {
  const list = $("#catList", root), foot = $("#catFoot", root), tot = $("#catTotal", root);
  if (!list) return;
  // Replacing the rows would drop keyboard focus out of the dialog (and its Escape/Tab trap with it):
  // remember the focused control (a result row, the list header's Select this page or its select-all
  // button, a footer action) and put focus back on its replacement, or on the search when it is gone.
  const activeEl = document.activeElement;
  const inList = !!(activeEl && list.contains(activeEl));
  const focusedRow = inList ? activeEl.closest?.("[data-k]") : null;
  const focusedKey = focusedRow?.dataset.k || "";
  const focusedCatAll = inList && !!activeEl.hasAttribute?.("data-cat-all");
  const focusedListAct = inList && !focusedRow ? (activeEl.dataset?.act || "") : "";
  const focusedAct = foot?.contains(activeEl) ? (activeEl.dataset.act || "") : "";
  const focusedInFooter = !!focusedAct;
  const c = S.cat;
  if (tot) tot.textContent = c.total ? `${fmtInt(c.total)} streams` : "";
  if (c.loading && !c.items.length) {
    list.innerHTML = Array.from({ length: 9 }, (_, i) => `<div class="cat-row"><span class="skel" style="width:18px;height:18px"></span><span class="skel" style="width:28px;height:28px;border-radius:7px"></span><span style="flex:1"><span class="skel" style="width:${50 + ((i * 23) % 40)}%"></span></span></div>`).join("");
  } else if (c.error) {
    list.innerHTML = `<div class="empty" style="padding:32px 16px">${icon("alert", 'style="width:28px;height:28px;color:var(--bad)"')}<p>${esc(c.error)}</p><button class="btn btn-sm" data-act="cat-retry">Retry</button></div>`;
  } else if (!c.items.length) {
    list.innerHTML = S.providers.length
      ? `<div class="empty" style="padding:36px 16px"><h3>No streams</h3><p class="small">${c.q ? "Nothing matches this search." : "Pick groups for your providers on the Providers page, then refresh."}</p></div>`
      : `<div class="empty" style="padding:36px 16px"><h3>No providers</h3><p class="small">Add an Xtream or M3U provider to browse its streams.</p><a class="btn btn-sm btn-primary" href="#/providers">Add provider</a></div>`;
  } else {
    list.classList.toggle("busy", c.loading);
    list.innerHTML = `<div class="cat-row cat-all"><label class="row" style="gap:10px">${checkHtml(false, 'data-cat-all aria-label="Select this page"')}<span class="faint small">Select this page</span></label>${c.total > c.items.length ? `<span class="spacer"></span><button class="btn btn-sm btn-ghost" data-act="cat-select-all">${SELECT_ALL_LABEL}</button>` : ""}</div>` +
      c.items.map((s, i) => {
        const k = refKey(s);
        const used = (s.channels || []).length;
        return `<div class="cat-row ${c.selected.has(k) ? "on" : ""}" data-k="${esc(k)}" data-idx="${i}" role="checkbox" aria-checked="${c.selected.has(k)}" tabindex="0">
          ${checkHtml(c.selected.has(k), 'disabled aria-hidden="true"')}${logo(c.recoveredLogos?.get(s) || s.logo, s.name, "logo-sm")}
          <span class="cat-main" data-pop="${esc(s.name)}" data-pop-sub="${esc(s.group || "")}"><span class="ellip cat-name">${esc(s.name)}</span><span class="ellip faint small">${esc(s.group || "")}${S.providers.length > 1 ? ` · ${esc(providerName(S.providers, s.provider))}` : ""}</span>${fcPill(s)}</span>${used ? `<span class="badge badge-ok" title="Already used by ${used} channel(s)">${icon("check", 'style="width:11px;height:11px"')}in use</span>` : ""}</div>`;
      }).join("");
    setPageBox(list.querySelector("[data-cat-all]"), c.items.filter((s) => c.selected.has(refKey(s))).length, c.items.length);
  }
  if (foot) {
    const n = c.selected.size;
    const from = c.total ? c.offset + 1 : 0, to = Math.min(c.offset + PER_PAGE, c.total);
    foot.innerHTML = `<div class="pager" style="border:0;padding:0 0 10px">
        <span class="num">${fmtInt(from)}–${fmtInt(to)}</span><span class="faint">of</span><span class="num">${fmtInt(c.total)}</span><span class="spacer"></span>
        <button class="btn btn-sm btn-icon" data-act="cat-prev" ${c.offset <= 0 ? "disabled" : ""} aria-label="Previous page">${icon("chevron", 'style="transform:rotate(90deg)"')}</button>
        <button class="btn btn-sm btn-icon" data-act="cat-next" ${to >= c.total ? "disabled" : ""} aria-label="Next page">${icon("chevron", 'style="transform:rotate(-90deg)"')}</button></div>
      <div class="row">${n ? `<button class="btn btn-sm btn-ghost" data-act="cat-clear">Clear</button>` : ""}<button class="btn btn-primary" style="flex:1" data-act="cat-add" ${n ? "" : "disabled"}>${icon("plus")}Add ${n ? fmtInt(n) + " " : ""}selected</button></div>`;
  }
  if (focusedKey) {
    const row = list.querySelector(`[data-k="${CSS.escape(focusedKey)}"]`);
    (row || $("#catQ", root))?.focus({ preventScroll: true });
  } else if (focusedCatAll) {
    (list.querySelector("[data-cat-all]") || $("#catQ", root))?.focus({ preventScroll: true });
  } else if (focusedListAct) {
    (list.querySelector(`[data-act="${CSS.escape(focusedListAct)}"]:not([disabled])`) || $("#catQ", root))?.focus({ preventScroll: true });
  } else if (inList) {
    $("#catQ", root)?.focus({ preventScroll: true });   // the focused list control is gone: back to the search
  } else if (focusedInFooter) {
    const same = foot?.querySelector(`[data-act="${CSS.escape(focusedAct)}"]:not([disabled])`);
    (same || $("#catQ", root))?.focus({ preventScroll: true });
  }
}
// Every stream the catalog's filters match, on every page (the server pages by 1,000 at most).
async function selectAllCatalog() {
  const st = S, c = S.cat;
  const stamp = JSON.stringify([c.provider, c.group, c.q.trim()]);
  document.querySelector?.("#catQ")?.focus?.({ preventScroll: true });   // as Add selected: Escape must reach the panel while busy holds the button disabled
  const found = new Map();
  try {
    for (let offset = 0; offset < c.total; offset += 1000) {
      const r = normalizePage(await api.streams({ provider: c.provider, group: c.group, q: c.q.trim(), offset, limit: 1000 }));
      if (S !== st || JSON.stringify([c.provider, c.group, c.q.trim()]) !== stamp) return;   // filters changed meanwhile
      r.items.forEach((s) => found.set(refKey(s), s));
      if (!r.items.length) break;
    }
  } catch (e) { toastError("Could not select every stream", e); return; }
  if (S !== st) return;
  found.forEach((s, k) => c.selected.set(k, s));
  renderCatalogList();
  // The redraw replaced the (disabled-by-busy) button keyboard focus was on: put it on the
  // new Select all so Escape still reaches the panel, unless focus already moved somewhere.
  if (!document.activeElement || document.activeElement === document.body) {
    const scope = typeof root !== "undefined" ? root : null;
    (scope?.querySelector?.('[data-act="cat-select-all"]') || scope?.querySelector?.("#catQ"))
      ?.focus?.({ preventScroll: true });
  }
}
async function addFromCatalog() {
  const streams = [...S.cat.selected.values()].map((s) => ({ provider: s.provider, stream_id: String(s.stream_id) }));
  if (!streams.length) return;
  if (streams.length > 500 && !(await confirmDialog({ title: `Add ${fmtInt(streams.length)} channels?`, message: `Each selected stream becomes a channel. ${fmtInt(streams.length)} is a lot to review afterwards.`, confirm: "Add them" }))) {
    $("#catQ", root)?.focus({ preventScroll: true });   // back inside the panel, wherever the modal's restore landed
    return;
  }
  try {
    const body = { streams };
    if (S.lineup) body.lineups = [S.lineup];
    // busy() disables the clicked button and focus falls to <body>, where Escape never reaches
    // the panel: park focus on the search box (stays enabled) for the wait.
    document.querySelector?.("#catQ")?.focus?.({ preventScroll: true });
    const r = await api.bulkAdd(body);
    const created = r?.created?.length ?? streams.length;
    const skipped = r?.skipped?.length || 0;
    toast(`Added ${created} channel${created === 1 ? "" : "s"}`, skipped ? `${skipped} already in use and skipped.` : "Run Auto-match to fill guide and backups.", "ok");
    S.cat.selected.clear();
    await reload();
    await loadCatalog();
    $("#catQ", root)?.focus({ preventScroll: true });   // the clicked button is rebuilt (and disabled): focus stays in the panel
  } catch (e) { toastError("Could not add channels", e); }
}
