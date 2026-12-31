// Sports: a day's games of one sport (Schedule), every league and team of a sport (Browse), a team's games, and search.
// Pin keeps a sport at the top of the page and adds nothing to the guide. Add to guide (a league or a team, never a
// sport) gives each of its games a channel in Channels DVR; the server refuses one that passes the daily limit (409).
// A motorsport league in the guide also has its sessions (practice, sprint, qualifying, race): only those picked get channels.
// Record (a game not started) asks coax to schedule that one game in Channels DVR once its channel is in the guide.
import { api } from "../api.js";
import { $, esc, icon, shortProvider, fmtAgo, fmtInt, emptyState, logo, openModal, switchHtml, toastError } from "../ui.js";

const SOURCE = { espn: "ESPN", justwatch: "JustWatch", thesportsdb: "TheSportsDB" };
// A game without a stop or a server estimate reads LIVE for 3 h after its start.
const LIVE_FOR = 3 * 3600;
const SESSIONS = [["practice", "Practice"], ["sprint", "Sprint"], ["qualifying", "Qualifying"], ["race", "Race"]];

// view: schedule, browse or focus (one league or club alone, from the address); focus: {kind, key, data, error}
export const st = {};
let root, asks = 0, dayAsks = 0, visitSeq = 0;   // bumped on mount/unmount: a save landing after leaving touches no visit state

let pinRevision = 0;

function reset() {
  Object.assign(st, { view: "schedule", picking: null, sport: null, day: null, dayInvalid: false, browse: null, browseInvalid: false, browseError: null, browsePending: false, focus: null,
    q: "", found: null, offseason: false, filter: null, filterOpen: false, pickQ: {}, pickFound: {}, counter: null, status: null, open: new Set(["sport"]), teams: {}, leagues: {}, error: null });
}
reset();

export async function mount(el) {
  root = el;
  const visit = ++visitSeq;
  reset();
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Schedules</div><h1>Sports</h1></div></div>
  <div class="sp-filters"><label class="search sp-search"><span class="sr-only">Search teams and leagues</span>${icon("search")}<input class="input" id="spQ" type="search" placeholder="Search teams, leagues, countries" autocomplete="off"></label><button type="button" class="btn sp-fbtn" data-filter-toggle aria-expanded="false" aria-controls="spFilter">${icon("filter")}Filters<span class="sp-fcount"></span></button></div>
  <div id="spFilter" class="card sp-fpanel" hidden></div>
  <div id="spErrors" class="sr-only" role="alert"></div>
  <div id="spBody"></div>`;
  const box = $("#spQ", root);
  box.addEventListener("input", () => search(box.value.trim()));
  box.addEventListener("keydown", (e) => { if (e.key === "Escape") { box.value = ""; search(""); } });
  root.addEventListener("click", onClick);
  root.addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.key === " ") && e.target.dataset?.game) { e.preventDefault(); openGame(e.target.dataset.game); }
  });
  root.addEventListener("change", onChange);
  root.addEventListener("input", (e) => { if (e.target.dataset?.pickq) pickSearch(e.target.dataset.pickq, e.target.value); });
  await loadDay();
  if (visit !== visitSeq) return;
  const at = parseHash();
  if (at.focus || at.view === "browse") await follow();
}

// The address: #/sports (Schedule), #/sports/browse, and one league or club alone, #/sports/browse?league=<key> or
// ?team=<key>. Tabs and names set it, so the browser's Back goes back a view.
export function parseHash(hash = location.hash) {
  const [path, query = ""] = hash.replace(/^#\/?/, "").split("?");
  const p = new URLSearchParams(query), kind = p.get("league") ? "league" : p.get("team") ? "team" : null;
  return { view: path.split("/")[1] === "browse" ? "browse" : "schedule", focus: kind ? { kind, key: p.get(kind) } : null };
}

export const focusHash = (kind, key) => `#/sports/browse?${kind}=${encodeURIComponent(key)}`;
const go = (hash) => { if (location.hash === hash) follow(); else location.hash = hash; };

// The router calls this for a new address on this page: followed in place, nothing reloaded but the view.
export function reroute() {
  follow();
  return true;
}

export function follow() {
  const at = parseHash();
  return at.focus ? openFocus(at.focus.kind, at.focus.key) : showView(at.view);
}

export function unmount() { visitSeq++; hideRefused(); panel?.close(); root = null; }

function onClick(e) {
  if (e.target.closest("a")) return;      // the play icon opens the watch page itself
  const head = e.target.closest(".sp-head");
  if (head && !e.target.closest("label, input, button:not(.sp-toggle)")) {
    const row = head.parentElement, btn = head.querySelector(".sp-toggle"), id = row.dataset.id;
    const open = row.toggleAttribute("data-open");
    btn.setAttribute("aria-expanded", String(open));
    head.nextElementSibling.hidden = !open;
    if (open) {
      st.open.add(id);
      loadNode(row, true);
    } else st.open.delete(id);
    if (root) announceErrors($("#spBody", root));
    return;
  }
  const t = e.target.closest("button");
  if (t?.dataset.filterToggle !== undefined) return toggleFilter();
  if (t?.dataset.unpick) return unpick(t.dataset.unpick, t.dataset.item);
  if (!t) {   // anywhere else on a game row opens its panel
    const row = e.target.closest("[data-game]");
    if (row) openGame(row.dataset.game);
    return;
  }
  const d = t.dataset;
  if (d.src !== undefined) toggleSources(t);
  else if (d.tab) go(d.tab === "browse" ? "#/sports/browse" : "#/sports");
  else if (d.date) pickDay(d.date);
  else if (d.pin) pin(d.pin, t.getAttribute("aria-pressed") !== "true");
  else if (d.fav && !t.disabled && !st.focus?.error) favorite(d.fav, d.key, t.getAttribute("aria-pressed") !== "true");
  else if (d.sport) pickSport(d.sport);
  else if (d.team) openTeam(d.team);
  else if (d.league) openLeague(d.league);
  else if (d.retryfocus && st.focus?.error && !st.focus.refreshing) return loadFocus(st.focus);
  else if (d.retrybrowse && st.browseError && !st.browsePending) return loadBrowse(st.sport, false, true);
  else if (d.retryday && st.error && !st.error.pending) return loadDay(st.error.date, st.error.sport);
  else if (d.retrysearch && st.found?.error && !st.found.pending) return search(st.q, st.found.refresh, true);
  else if (d.retryfill) return loadNode(t.closest(".sp-node"), true);
}

// A redraw replaces the control the keyboard is on: put focus back on its twin, found by its data attributes.
function keepFocus(el, redraw) {
  const a = document.activeElement;
  const twin = a && el.contains(a) ? [...a.attributes].filter((x) => x.name.startsWith("data-") && x.name !== "data-on").map((x) => `[${x.name}="${CSS.escape(x.value)}"]`).join("") : "";
  const id = twin && a.closest?.(".sp-node")?.dataset.id;
  const inResults = !id && twin && a.closest?.(".sp-results");
  redraw();
  if (!twin) return;
  // Failed searches replace the results card. A matching control elsewhere belongs to another list.
  if (inResults) {
    const target = el.querySelector("[data-retrysearch]") || el.querySelector(".sp-results")?.querySelector(twin)
      || root?.querySelector("#spQ");
    return target?.focus({ preventScroll: true });
  }
  // Favorites and other leagues can contain the same controls. Prefer the original path.
  const row = id && el.querySelector(`.sp-node[data-id="${CSS.escape(id)}"]`);
  const scope = row || el;
  // A successful retry replaces its button with results. Stay near those results.
  let target = scope.querySelector(twin)
    || (a.dataset?.retryfill && scope.querySelector(`[data-toggle="${CSS.escape(a.dataset.retryfill)}"]`))
    || (a.dataset?.retryfocus && el.querySelector('.sp-thead [data-tab="browse"]'))
    || (a.dataset?.retryday && (el.querySelector('[data-date][aria-pressed="true"]') || el.querySelector('[data-tab="schedule"]')))
    || (a.dataset?.retrysearch && root?.querySelector("#spQ"))
    || (a.dataset?.retrybrowse && el.querySelector('[data-sport][aria-current="true"]'));
  if (target?.disabled) {
    const retry = st.view === "schedule" ? "day" : st.view;
    target = panel?.body === el ? panel.el.querySelector("[data-close]") : el.querySelector(`[data-retry${retry}]`);
  }
  target?.focus({ preventScroll: true });
}

function loadNode(row, retry) {
  if (row.dataset.fill) return fillTeam(row.dataset.fill, retry);
  if (row.dataset.fillLeague) return fillLeague(row.dataset.fillLeague, retry);
}

function draw() {
  hideRefused();
  panel?.redraw();
  if (!root) return;
  // the day strip and the phone's sport chips scroll sideways: keep where they were across a redraw
  const kept = [".sp-days", ".sp-sports"].map((s) => $(s, root)?.scrollLeft || 0);
  const body = $("#spBody", root);
  keepFocus(body, () => { body.innerHTML = bodyHtml(); });
  announceErrors(body);
  // Search opens matching leagues. Only an explicit reopen or Retry retries a failed read.
  for (const row of body.querySelectorAll(".sp-node[data-open]")) loadNode(row, false);
  [".sp-days", ".sp-sports"].forEach((s, i) => { const el = $(s, root); if (el) el.scrollLeft = kept[i]; });
}

// A failed club can appear in Favorites and in several leagues. Announce it once,
// ignoring collapsed branches. Clear pending messages so repeated failures are heard.
function announceErrors(body) {
  const live = $("#spErrors", root);
  if (!live) return;
  const messages = new Set();
  for (const el of body.querySelectorAll("[data-retry-message]")) {
    if (!el.closest?.("[hidden]")) messages.add(el.textContent);
  }
  const errors = [...messages].join(" ");
  if (live.textContent !== errors) live.textContent = errors;
}

// ---------- loading ----------

function retryHtml(which, message, pending = false, id = "1") {
  // Keep the button focusable through the redraw. onClick ignores repeated attempts.
  return `<p class="sp-err small"><span${pending ? "" : " data-retry-message"}>${esc(message)}</span> <button type="button" class="btn btn-sm" data-retry${which}="${esc(id)}"${pending ? ' aria-disabled="true"' : ""}>${pending ? "Retrying..." : "Retry"}</button></p>`;
}

const refreshError = (what, reason) => `Could not refresh ${what}. Saved settings may be out of date. ${reason || ""}`.trim();

async function loadDay(date, sport, refresh = false) {
  const visit = visitSeq, n = ++dayAsks, pins = pinRevision;
  let day, error = null;
  if (refresh) st.dayInvalid = true;
  if (st.error) st.error.pending = true;
  st.picking = date && st.day && date !== st.day.date ? date : null;
  if (!refresh && (st.picking || st.error)) draw();   // show the picked date or retry progress while waiting
  try { day = await api.sportsDay(date, sport, st.offseason); } catch (e) { error = e.message; }
  if (visit !== visitSeq || n !== dayAsks) return;      // a later day (or another mount) owns the view
  // A pin saved in Browse can change both the sidebar and the games in a pending schedule.
  if (pins !== pinRevision) return loadDay(date, sport, refresh);
  st.picking = null;
  if (day) {
    st.day = day;
    st.dayInvalid = false;
    // Removing the last visible pin makes the server choose a single sport again.
    const lostPins = sport === "pinned" && st.sport === sport && day.sport !== sport;
    if ((!refresh || lostPins) && (st.view === "schedule" || !st.sport)) st.sport = day.sport;
    st.counter = day.counter || st.counter;
    st.status = day.status || st.status;   // the index's last refresh and any source that failed
    st.error = null;
  } else {
    // A pick can supersede a settings refresh before it finishes.
    const stale = st.dayInvalid;
    if (st.view === "schedule" && st.day) st.sport = st.day.sport;
    st.error = { date, sport, stale, message: stale ? refreshError("the schedule", error) : `Could not load the schedule. ${error || ""}`.trim() };
  }
  if (!refresh) draw();
  drawFilter(true);   // the Filters button's count, also for a filter saved on another device
  if (day && st.view === "browse" && !st.browse && !st.browsePending && !st.browseError) await loadBrowse(st.sport);
}

// Picks, retries and settings changes share one cache. A successful read can finish
// on another tab. A failure there leaves the next visit to fetch the tree again.
let browseAsks = 0;
async function loadBrowse(sport, refresh = false, retry = false) {
  const visit = visitSeq, n = ++browseAsks;
  if (refresh) st.browseInvalid = !!st.browse;
  st.browsePending = true;
  if (!refresh) {
    if (!retry && st.browse?.sport !== sport) st.browse = st.browseError = null;
    draw();
  }
  let browse = null, error = null;
  try { browse = await api.sportsBrowse(sport, st.offseason); } catch (e) { error = e.message; }
  if (visit !== visitSeq || n !== browseAsks) return;
  st.browsePending = false;
  if (browse) {
    st.browse = browse;
    st.browseInvalid = false;
    st.browseError = null;
  } else if (st.view === "browse") {
    st.browseError = st.browse && st.browseInvalid ? refreshError("Browse", error) : error || "Could not load this sport.";
  } else {
    st.browse = st.browseError = null;
  }
  if (!refresh && st.view === "browse") draw();
}

export const pickDay = (date) => loadDay(date, st.sport);

export async function pickSport(sport) {
  st.sport = sport;
  if (sport === "pinned" && st.view !== "schedule") return go("#/sports");
  if (st.view === "browse") return loadBrowse(sport);
  if (st.view === "focus") return go("#/sports");
  return loadDay(st.day?.date, sport);
}

export async function showView(view) {
  if (view === "browse" && st.sport === "pinned") {
    st.sport = st.day?.sports.find((s) => s.pinned)?.sport || st.day?.sports[0]?.sport;
  }
  st.view = view;
  st.focus = null;
  if (view === "browse" && st.sport && (st.browseError || st.browse?.sport !== st.sport)) return loadBrowse(st.sport);
  draw();
  if (view === "schedule" && (st.dayInvalid || st.day?.sport !== st.sport)) return loadDay(st.day?.date, st.sport);
}

function clearSearch() {
  st.q = "";
  st.found = null;
  asks++;
  if (root) $("#spQ", root).value = "";
}

export const openTeam = (key) => go(focusHash("team", key));
export const openLeague = (key) => go(focusHash("league", key));

// One league or club alone (the address names it): its games over the 14 days, and a league's clubs.
export async function openFocus(kind, key) {
  clearSearch();
  st.view = "focus";
  return loadFocus({ kind, key });
}

// Each retry or refresh supersedes the previous read. Keep any games already shown during a refresh.
async function loadFocus({ kind, key, data: previous = null, error: failed }, refresh = false) {
  const visit = visitSeq, focus = { kind, key, data: previous, refreshing: !!failed, error: failed };
  st.focus = focus;
  if (!refresh && (!previous || failed)) draw();
  let data = null, error = null;
  try { data = await (kind === "league" ? api.sportsLeague(key) : api.sportsTeam(key)); } catch (e) { error = e.message; }
  if (visit !== visitSeq || st.focus !== focus) return;     // another address since
  focus.refreshing = false;
  if (data?.[kind]) {
    focus.error = null;
    focus.data = data;
    st.sport = data[kind].sport || st.sport;
  } else focus.error = previous
    ? refreshError(`this ${kind}`, error)
    : error || `Could not load this ${kind}.`;
  if (!refresh) draw();
}

// Teams and leagues are searched on the server; only the newest answer is drawn.
export async function search(text, refresh = false, retry = false) {
  const visit = visitSeq, n = ++asks;
  if (st.q !== text) st.found = null;
  else if (st.found?.error) {
    st.found.pending = true;
    if (!refresh || retry) draw();
  }
  st.q = text;
  let ans = null;
  if (text) {
    try { ans = await api.sportsSearch(text, st.offseason); } catch (e) {
      ans = { refresh, error: refresh ? refreshError("search results", e.message) : `Could not load search results. ${e.message || ""}`.trim() };
    }
    if (visit !== visitSeq || n !== asks) return;
  }
  st.found = ans;
  if (!refresh || retry) draw();
}

// A save started in an earlier visit has landed. Nothing of its answer is drawn, but the visit showing now may have
// read before it was stored, so that visit asks again. True when the save's own visit is gone.
function staleVisit(visit, filter) {
  if (visit === visitSeq) return false;
  if (root) {
    const now = visitSeq;
    if (filter && st.filter) api.sportsFilter().then((f) => { if (now === visitSeq) { st.filter = f; drawFilter(); } }).catch(() => {});
    reload().catch(() => {});
  }
  return true;
}

export async function pin(sport, on) {
  const visit = visitSeq;
  try {
    const r = await api.sportsPin(sport, on);
    if (staleVisit(visit)) return;
    pinRevision++;
    const pinned = new Set(r.pinned || []);
    for (const s of st.day?.sports || []) s.pinned = pinned.has(s.sport);
    if (st.view === "schedule" && st.sport === "pinned") return reload();
    if (st.day?.sport === "pinned") st.dayInvalid = true;
  } catch (e) { if (visit === visitSeq) toastError("Could not pin the sport", e); }
  if (visit === visitSeq) draw();
}

// Off-season off (the default): only sports, leagues and clubs with games in the next 14 days. On: the rest too, marked.
export async function setOffseason(on) {
  const visit = visitSeq;
  st.offseason = on;
  await reload();
  if (visit === visitSeq && st.filterOpen) drawFilter();   // Browse and Filters each carry the switch
  return true;
}

// ---------- the filter ----------

// Per dimension: Show all, Only show the checked ones, or Never show them. Saved in coax, so every device sees the
// same page; the guide never reads it. Leagues and teams are long lists: their pickers search the server past the filter.
const DIMS = [["sports", "Sports"], ["regions", "Regions"], ["countries", "Countries"], ["leagues", "Leagues and cups"], ["teams", "Teams and clubs"]];
const MODES = [["all", "Show all"], ["only", "Only show"], ["never", "Never show"]];
const PICK_MOST = 50;

export async function toggleFilter() {
  st.filterOpen = !st.filterOpen;
  if (st.filterOpen && !st.filter) {
    const visit = visitSeq;
    try {
      const filter = await api.sportsFilter();
      if (visit !== visitSeq) return;
      st.filter = filter;
    } catch (e) {
      if (visit !== visitSeq) return;
      toastError("Could not load the filter", e);
      st.filterOpen = false;
    }
  }
  drawFilter();
}

// countOnly: just the button's count (a day loaded), so a picker being typed in keeps its focus
export function drawFilter(countOnly = false) {
  const el = root && $("#spFilter", root);
  if (!el) return;
  if (!countOnly) {
    el.hidden = !st.filterOpen;
    keepFocus(el, () => { el.innerHTML = st.filterOpen ? filterHtml(st.filter) : ""; });
  }
  const btn = $("[data-filter-toggle]", root);
  btn.setAttribute("aria-expanded", String(st.filterOpen));
  const n = st.filter ? activeDims(st.filter) : st.day?.filters || 0;
  $(".sp-fcount", btn).textContent = n ? ` · ${n}` : "";
}

const activeDims = (f) => DIMS.filter(([d]) => f?.filter?.[d]?.mode !== "all" && f?.filter?.[d]?.items?.length).length;

export function filterHtml(f) {
  if (!f) return '<p class="faint small sp-pad">Loading...</p>';
  const off = switchHtml("", st.offseason, "Off-season", 'data-offseason title="Also list leagues and sports with no games in the next 14 days"').replace('class="switch"', 'class="switch sp-off"');
  return `<div class="sp-frow">${off}<span class="faint small">Also lists leagues and sports with no games in the next 14 days.</span></div>
  <p class="faint small sp-fhint">A pinned sport, league or club the filter hides stays hidden. The filter never changes your guide.</p>
  <div class="sp-dims">${DIMS.map(([d, label]) => dimHtml(f, d, label)).join("")}</div>`;
}

function dimHtml(f, dim, label) {
  const { mode, items } = f.filter[dim];
  const modes = MODES.map(([m, text]) => `<label class="sp-mode"><input type="radio" name="spm-${dim}" data-dim="${dim}" data-mode="${m}"${m === mode ? " checked" : ""}><span>${text}</span></label>`).join("");
  const chips = items.map((i) => `<button type="button" class="sp-chip" data-unpick="${dim}" data-item="${esc(i)}" aria-label="Remove ${esc(itemName(f, dim, i))}">${esc(itemName(f, dim, i))}${icon("x")}</button>`).join("");
  const long = dim === "leagues" || dim === "teams" || dim === "countries";
  const picker = mode === "all" ? "" : `${chips ? `<div class="sp-chips">${chips}</div>` : ""}${long ? `<input class="input sp-pickq" type="search" data-pickq="${dim}" value="${esc(st.pickQ[dim] || "")}" placeholder="Search ${label.toLowerCase()}" autocomplete="off">` : ""}<div class="sp-picks" data-picks="${dim}">${picksHtml(f, dim)}</div>`;
  return `<fieldset class="sp-dim" data-dim="${dim}"><legend>${label}</legend><div class="sp-modes" role="radiogroup" aria-label="${label}">${modes}</div>${picker}</fieldset>`;
}

const itemName = (f, dim, i) => (dim === "leagues" || dim === "teams") ? (f.names?.[i]?.name || i) : i;

// The choices of a dimension: sports, regions and countries from the server's lists (countries searched here),
// leagues and teams from a search on the server (name, sport and country, so two of one name are told apart).
export function picksHtml(f, dim) {
  const items = new Set(f.filter[dim].items), q = fold(st.pickQ[dim] || "");
  let opts;
  if (dim === "leagues" || dim === "teams") {
    if (!q) return '<p class="faint small">Type to search.</p>';
    const found = st.pickFound[dim];
    if (!found) return '<p class="faint small">Searching...</p>';
    opts = found.map((x) => [x.key, x.name, [x.sport, x.country || "International"].join(" · ")]);
  } else {
    const all = dim === "sports" ? f.sports.map((x) => [x, x]) : dim === "regions" ? f.regions.map((x) => [x, x])
      : f.countries.map((x) => [x.country, x.country, x.region]);
    opts = all.filter(([, name]) => !q || (" " + fold(name)).includes(" " + q));
  }
  if (!opts.length) return '<p class="faint small">Nothing matches.</p>';
  return opts.slice(0, PICK_MOST).map(([key, name, where]) => `<label class="sp-pick"><span class="check"><input type="checkbox" data-pick="${dim}" data-item="${esc(key)}"${items.has(key) ? " checked" : ""}></span><span>${esc(name)}${where ? ` <span class="faint small">${esc(where)}</span>` : ""}</span></label>`).join("");
}

let pickAsks = 0;
export async function pickSearch(dim, text) {
  st.pickQ[dim] = text;
  if (dim === "leagues" || dim === "teams") {
    const visit = visitSeq, n = ++pickAsks;
    st.pickFound[dim] = null;
    if (text.trim()) {
      let ans = null;
      try { ans = await api.sportsSearch(text.trim(), true, true); } catch { ans = { leagues: [], teams: [] }; }
      if (visit !== visitSeq || n !== pickAsks) return;
      st.pickFound[dim] = ans[dim] || [];
    }
  }
  const box = root && root.querySelector(`[data-picks="${dim}"]`);     // only the list: the box keeps its focus
  if (box && st.filter) box.innerHTML = picksHtml(st.filter, dim);
}

// Save the game-channel limit, then reload what is on screen (over-limit notes change with it).
async function saveLimit(input) {
  const visit = visitSeq, old = st.counter?.limit ?? 100;
  try {
    const r = await api.sportsLimitSave(Number(input.value));
    if (staleVisit(visit)) return;
    if (r?.counter) st.counter = r.counter;
    if (r?.limit) input.value = r.limit;
    await reload();
  } catch (e) {
    if (visit !== visitSeq) return;
    input.value = old;
    toastError("Could not save the game channel limit", e);
  }
}

// One change, applied by the server to its current filter, so quick clicks or another device lose nothing.
async function saveFilter(change) {
  const visit = visitSeq;
  try {
    const r = await api.sportsFilterSave(change);
    if (staleVisit(visit, true)) return false;   // left (and maybe returned) meanwhile: touch no visit state
    st.filter.filter = r.filter;
  } catch (e) { if (visit === visitSeq) toastError("Could not save the filter", e); }
  if (visit !== visitSeq) return false;
  drawFilter();
  await reload();
  return true;
}

export const saveDim = (dim, mode) => saveFilter({ dimension: dim, mode });

export function pick(dim, item, on) {
  const found = (st.pickFound[dim] || []).find((x) => x.key === item);
  if (found) st.filter.names = { ...st.filter.names, [item]: found };
  return saveFilter({ dimension: dim, item, on });
}

export const unpick = (dim, item) => pick(dim, item, false);

// Pin a league or club (page only): it shows first on the day and in Browse.
export async function favorite(kind, key, on) {
  const visit = visitSeq;
  try { await api.sportsFavorite(kind, key, on); if (!staleVisit(visit)) await reload(); }
  catch (e) { if (visit === visitSeq) toastError(`Could not pin the ${kind === "team" ? "club" : "league"}`, e); }
}

// A refused switch flips back, and the server's message pops up beside the switch that was clicked (input). True when saved.
// sessions: the sessions a motorsport league is followed for, when one of its boxes was the change.
export async function setGuide(kind, key, on, input, sessions) {
  const visit = visitSeq, originalPanel = panel;
  try {
    const r = await api.sportsGuide(kind, key, on, sessions);
    if (staleVisit(visit)) return false;
    if (r?.counter) st.counter = r.counter;
    await reload();
    return true;
  } catch (e) {
    if (visit !== visitSeq) return false;
    if (input) input.checked = !input.checked;
    if (input) showRefused(input.closest(".switch, .sp-session"), e.message, originalPanel);
    return false;
  }
}

// A change of a guide switch or of a session box, saved: null for any other change, else whether it was saved.
export function onChange(e) {
  const fd = e.target.dataset || {};
  if (fd.offseason !== undefined) return setOffseason(e.target.checked);
  if (fd.limit !== undefined) return saveLimit(e.target);
  if (fd.mode && fd.dim) return saveDim(fd.dim, fd.mode);
  if (fd.pick) return pick(fd.pick, fd.item, e.target.checked);
  const i = e.target.closest("input[data-guide], input[data-session]");
  if (!i) return null;
  if (st.focus?.error || i.disabled) {
    i.checked = !i.checked;
    return false;
  }
  if (i.dataset.guide) return setGuide(i.dataset.guide, i.dataset.key, i.checked, i);
  const picked = [...i.closest(".sp-sessions").querySelectorAll("input:checked")].map((x) => x.dataset.session);
  return setGuide("league", i.dataset.key, true, i, picked);
}

// The refused message: one at a time, in coax's popover look, gone on the next click, Esc, a redraw or after 8 s.
let refused = null, refusedTimer;
export function hideRefused() {
  if (!refused) return;
  clearTimeout(refusedTimer);
  refused.remove();
  refused = null;
  document.removeEventListener("click", hideRefused, true);
  document.removeEventListener("keydown", onRefusedKey, true);
}
const onRefusedKey = (e) => { if (e.key === "Escape") hideRefused(); };

function showRefused(anchor, text, originalPanel) {
  if (panel !== originalPanel || originalPanel?.closed || !anchor?.isConnected)
    return toastError("Could not save the change", text);
  hideRefused();
  refused = document.createElement("div");
  refused.className = "popover sp-refused measuring";
  refused.setAttribute("role", "alert");
  refused.innerHTML = `<div class="pop-title">${esc(text)}</div>`;
  document.body.appendChild(refused);
  // below the switch, above when there is no room; the window scrolls, so the card is placed in page coordinates
  const r = anchor.getBoundingClientRect(), p = refused.getBoundingClientRect(), gap = 10;
  const left = Math.max(8, Math.min(r.left + r.width / 2 - p.width / 2, innerWidth - p.width - 8));
  const above = r.bottom + gap + p.height > innerHeight - 8 && r.top - gap - p.height >= 8;
  refused.style.left = `${Math.round(left + scrollX)}px`;
  refused.style.top = `${Math.round((above ? r.top - gap - p.height : r.bottom + gap) + scrollY)}px`;
  refused.style.setProperty("--arrow-x", `${Math.round(Math.max(14, Math.min(r.left + r.width / 2 - left, p.width - 14)))}px`);
  refused.classList.toggle("below", !above);
  refused.classList.remove("measuring");
  refused.classList.add("open");
  refusedTimer = setTimeout(hideRefused, 8000);
  // added after the click that was refused has finished, so only the next one closes it
  document.addEventListener("click", hideRefused, true);
  document.addEventListener("keydown", onRefusedKey, true);
}

// After a switch: everything on screen again, so the switches and each game's guide note agree with the server.
// Refresh reads leave drawing to reload so an early answer cannot reset a just-saved switch.
let reloadAsks = 0;
async function reload() {
  const visit = visitSeq, day = st.day, n = ++reloadAsks;
  if (st.view !== "browse") {
    browseAsks++;
    st.browsePending = false;
    st.browse = st.browseError = null;
  }
  await Promise.all([
    day ? loadDay(st.picking || day.date, st.view === "schedule" ? st.sport : day.sport, true) : null,
    st.q ? search(st.q, true) : null,
    st.focus ? loadFocus(st.focus, true) : null,
    st.view === "browse" ? loadBrowse(st.sport, true) : null,
  ]);
  if (visit !== visitSeq || n !== reloadAsks) return;
  const open = Object.keys(st.teams), openLeagues = Object.keys(st.leagues);
  st.teams = {};
  st.leagues = {};
  await Promise.all([...open.map((k) => fillTeam(k)), ...openLeagues.map((k) => fillLeague(k))]);
  if (visit === visitSeq && n === reloadAsks) draw();
}

// ---------- drawing ----------

export function bodyHtml() {
  const failure = (st.view === "schedule" || !st.day) && st.error ? retryHtml("day", st.error.message, st.error.pending) : "";
  if (failure && !st.day && st.view !== "focus" && !st.sport) return failure;
  if (!failure && st.view !== "focus" && st.day && !(st.day.sports || []).length) return emptyState({ title: "No games yet", text: "coax has not found any games in the next 14 days yet. The schedules refresh on their own.", art: "tv" });
  const tab = st.view === "focus" ? "browse" : st.view;
  const tabs = ["schedule", "browse"].map((v) => `<button role="tab" data-tab="${v}" aria-selected="${v === tab}">${v === "schedule" ? "Schedule" : "Browse"}</button>`).join("");
  const view = st.view === "focus" ? focusHtml(st.focus) : searchedHtml();
  const cap = st.counter?.limit ?? 100;
  return `<div class="sp-bar"><div class="tabs" role="tablist">${tabs}</div><label class="sp-limit small">Game channels a day <input class="input" type="number" min="1" max="300" step="1" data-limit value="${esc(cap)}" aria-label="Game channels a day"></label><span class="sp-counter small">${counterHtml(st.counter)}${statusHtml(st.status)}</span></div>
  <div class="sp-help small"><p>${icon("pin")}<b>Pin</b> keeps a sport, a league or a club at the top of this page. It adds nothing to your guide.</p><p><b>Add to guide</b> gives each game its own channel in Channels DVR, from 24 h before kickoff until it ends.</p></div>
  <div class="sp-layout"><nav class="sp-sports" aria-label="Sports">${sportsListHtml(st.day?.sports || [], st.sport)}</nav>
  <div class="sp-view">${failure}${view}</div></div>`;
}

// ---------- the search box ----------

// A search filters the view in place: a name holds it as whole words or a word's start ("us" is in "US Open", never
// in "Augsburg"), or it names the country (the server says which: found.countries). Below the view, what the server
// found elsewhere (another sport, another day).
const fold = (t) => String(t || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
export function matches(name, country) {
  const q = fold(st.q);
  return !!q && ((" " + fold(name)).includes(" " + q) || (country != null && (st.found?.countries || []).includes(country)));
}

let opened = new Set();     // nodes a search opens, beside those the user opened

function filterDay(d) {
  const hit = (g) => (g.teams || []).some((t) => matches(t.name)) || matches(g.title);
  const v = { ...d, clubs: (d.clubs || []).filter((c) => matches(c.name)),
    leagues: (d.leagues || []).map((l) => matches(l.name, l.country || "") ? l : { ...l, games: l.games.filter(hit) }).filter((l) => l.games.length) };
  v.leagues.forEach((l) => opened.add(`s:${l.key}`));
  v.clubs.forEach((c) => opened.add(`k:${c.key}`));
  return v;
}

function filterBrowse(b) {
  const countries = (b.countries || []).map((c) => {
    if (matches(c.country, c.country)) return c;
    return { ...c, leagues: (c.leagues || []).map((l) => matches(l.name) ? l : { ...l, teams: (l.teams || []).filter((t) => matches(t.name)) })
      .filter((l) => matches(l.name) || l.teams.length) };
  }).filter((c) => c.leagues.length);
  if (countries.length) opened.add("sport");
  countries.forEach((c) => { opened.add(`c:${c.country}`); c.leagues.forEach((l) => { if (!matches(l.name) && l.teams.length) opened.add(`l:${l.key}`); }); });
  return { ...b, countries };
}

function searchedHtml() {
  opened = new Set();
  const browse = st.view === "browse";
  if (!st.q) return browse ? browseHtml(st.browse) : scheduleHtml(st.day);
  const v = browse ? (st.browse && filterBrowse(st.browse)) : (st.day && filterDay(st.day));
  const shown = new Set(browse ? (v?.countries || []).flatMap((c) => c.leagues.flatMap((l) => [l.key, ...l.teams.map((t) => t.key)]))
    : [...(v?.leagues || []).flatMap((l) => [l.key, ...l.games.flatMap((g) => (g.teams || []).map((t) => t.key))]), ...(v?.clubs || []).map((c) => c.key)]);
  const f = st.found && !st.found.error ? { ...st.found, leagues: (st.found.leagues || []).filter((l) => !shown.has(l.key)),
    teams: (st.found.teams || []).filter((t) => !shown.has(t.key)) } : st.found;
  const more = f && !f.error && !(f.leagues.length || f.teams.length) ? (shown.size ? "" : '<p class="faint small sp-pad">No team or league matches.</p>')
    : `<div class="sp-label">${browse ? "Elsewhere" : "Other days and sports"}</div>${resultsHtml(f)}`;
  return (browse ? browseHtml(v) : scheduleHtml(v)) + more;
}

export function counterHtml(c) {
  if (!c) return "";
  // unlisted: every lineup switched on sends Gracenote stations only or is a direct HLS lineup, so none lists the game channels
  const unlisted = c.unlisted ? ' <span class="sp-note bad small">No lineup lists game channels: they need a lineup that sends its own guide (not Gracenote stations only) with direct HLS off</span>' : "";
  return `<b class="num">${fmtInt(c.used)}</b> of <span class="num">${fmtInt(c.limit)}</span> game channels today${unlisted}`;
}

// Quiet text under the counter: the last refresh, and every source that failed ("off" is a source not switched on).
export function statusHtml(s) {
  if (!s) return "";
  const when = s.state === "building" ? "Building the sports index..." : s.refreshed_at ? `Updated ${fmtAgo(s.refreshed_at)}` : "Not refreshed yet";
  const reason = (value) => {
    const failure = /^(?:ok, (\d+ days?) )?not answered(?: \((.*)\))?$/i.exec(value);
    const detail = failure ? failure[2] : value;
    const raw = /rpc error|resolver|JustWatch answered/i.test(detail);
    if (!failure && !raw) return value;
    const message = `Could not refresh ${failure?.[1] || "the schedule"}`;
    const why = raw ? detail.match(/HTTP \d{3}/i)?.[0] : detail;
    return why ? `${message} (${why})` : message;
  };
  const bad = Object.entries(s.sources || {}).filter(([, v]) => v !== "ok" && v !== "off").map(([k, v]) => ` · ${SOURCE[k] || k}: ${reason(v)}`).join("");
  return `<span class="sp-status">${esc(when + bad)}</span>`;
}

// Pinned sports first, then the rest, in the server's order; each with the selected day's games and its pin.
export function sportsListHtml(sports, current) {
  const row = (s) => `<div class="sp-sport${s.sport === current ? " on" : ""}"><button type="button" class="sp-sport-name" data-sport="${esc(s.sport)}"${s.sport === current ? ' aria-current="true"' : ""}><span class="sp-name">${esc(s.sport)}</span><span class="num faint small">${fmtInt(s.games)}</span></button>`
    + `${pinHtml(s)}</div>`;
  const pinned = sports.filter((s) => s.pinned), rest = sports.filter((s) => !s.pinned);
  return `${pinned.length ? `<div class="sp-sport sp-pinned${current === "pinned" ? " on" : ""}" data-group="pinned"><button type="button" class="sp-sport-name" data-sport="pinned"${current === "pinned" ? ' aria-current="true"' : ""}>Pinned sports</button></div>${pinned.map(row).join("")}` : ""}`
    + `${rest.length ? `<div class="sp-label" data-group="all">All sports</div>${rest.map(row).join("")}` : ""}`;
}

// Only a failed read makes settings unreliable. A normal refresh leaves switches usable.
const settingsStale = () => st.view === "focus" ? st.focus?.error : st.view === "browse" ? st.browseInvalid && st.browseError : st.error?.stale;
const lockAttr = () => settingsStale() ? ' disabled aria-disabled="true"' : "";

// The Add to guide switch of a league or a team.
export function guideSwitch(kind, key, on, attrs = lockAttr()) {
  return switchHtml("", on, on ? "In guide" : "Add to guide", `data-guide="${kind}" data-key="${esc(key)}"${attrs}`).replace('class="switch"', 'class="switch sp-switch"');
}

// Under a motorsport league that is in the guide: the sessions it is followed for. sessions is the picked list, and
// not a list for every other league (another sport, or not in the guide), which shows nothing.
export function sessionsHtml(key, sessions) {
  if (!Array.isArray(sessions)) return "";
  return `<div class="sp-sessions" role="group" aria-label="Sessions in the guide">${SESSIONS.map(([v, text]) => `<label class="sp-session"><span class="check"><input type="checkbox" data-session="${v}"${lockAttr()} data-key="${esc(key)}"${sessions.includes(v) ? " checked" : ""}></span>${text}</label>`).join("")}</div>`;
}

const dayDate = (s) => { const [y, m, d] = s.split("-").map(Number); return new Date(y, m - 1, d); };
const weekday = (d) => d.toLocaleDateString([], { weekday: "short" });
const monthDay = (d) => d.toLocaleDateString([], { month: "short", day: "numeric" });
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const when = (ts) => `${weekday(new Date(ts * 1000))} ${clock(ts)}`;

export function scheduleHtml(d) {
  if (!d) return '<p class="faint small sp-pad">Loading...</p>';
  const strip = (d.days || []).map((x, i) => { const dt = dayDate(x.date);
    return `<button type="button" data-date="${esc(x.date)}" aria-pressed="${x.date === (st.picking || d.date)}" title="${fmtInt(x.games)} ${x.games === 1 ? "game" : "games"}"><b>${i ? esc(weekday(dt)) : "Today"}</b><span class="small">${esc(monthDay(dt))}</span></button>`; }).join("");
  const ls = d.leagues || [];
  // each league and club closed until opened (st.open keeps it across a redraw); its name opens it alone
  const league = (l) => node(`s:${l.key}`, l.name, `<span class="sp-name"><button type="button" class="sp-link" data-league="${esc(l.key)}"><b>${esc(l.name)}</b></button> <span class="faint">${l.sport ? esc(l.sport) + " · " : ""}${esc(l.country || "International")}${l.kind === "cup" ? " · cup" : ""}</span></span><span class="sp-end">${favHtml("league", l)}${count(l.games.length)}${guideSwitch("league", l.key, l.in_guide)}</span>${sessionsHtml(l.key, l.sessions)}`,
    gamesHtml(l.games), ` data-row="${esc(l.key)}"`, "sp-league");
  const club = (c) => node(`k:${c.key}`, c.name, `${logo(c.logo, c.name, "logo-sm")}<span class="sp-name"><button type="button" class="sp-link" data-team="${esc(c.key)}"><b>${esc(c.name)}</b></button></span><span class="sp-end">${favHtml("team", c)}${count(c.games.length)}${guideSwitch("team", c.key, c.in_guide)}</span>`,
    gamesHtml(c.games, false, true), "", "sp-league");
  // pinned clubs and leagues first, under Favorites
  const favs = [...(d.clubs || []).map(club), ...ls.filter((l) => l.pinned).map(league)].join(""), rest = ls.filter((l) => !l.pinned).map(league).join("");
  const empty = d.sport === "pinned"
    ? (st.q ? "No matching leagues or clubs in your pinned sports on this day." : "No games for your pinned sports on this day.")
    : (st.q ? `No ${esc(d.sport || "")} league or club on this day matches.` : `No ${esc(d.sport || "")} games on this day.`);
  const body = favs || rest ? (favs ? `<div class="sp-label">Favorites</div>${favs}${rest ? '<div class="sp-label">Leagues</div>' : ""}` : "") + rest
    : `<p class="faint small sp-pad">${empty}</p>`;
  return `<div class="sp-days">${strip}</div>${st.picking ? '<p class="faint small sp-pad">Loading...</p>' : body}`;
}

// an untimed game's start is 12:00 UTC of its date: it is not over until that date is over everywhere (as Record allows)
const isOver = (g, now = Date.now() / 1000) => !!g.final || now >= (g.stop || g.estimated_end || g.start + (g.timed === false ? 86400 : LIVE_FOR));
const isLive = (g, now = Date.now() / 1000) => g.timed !== false && g.start <= now && !isOver(g, now);
const dateOnly = (ts, opts) => new Date(ts * 1000).toLocaleDateString([], { ...opts, timeZone: "UTC" });

// The watch page in its own tab, on the game's best stream (the server picks HD before 4K).
export const watchHref = (w) => `#/watch/${encodeURIComponent(w.row)}?provider=${encodeURIComponent(w.provider)}&stream_id=${encodeURIComponent(w.stream_id)}`;
const watchLink = (w, cls, inner, label = "") => `<a class="${cls}" href="${esc(watchHref(w))}" target="_blank" rel="noopener"${label ? ` aria-label="${label}" title="${label}"` : ""}>${inner}</a>`;

// LIVE games first, then the rest, each by start time
// withDay: each game's day before its time; comp: its competition (on by default with withDay)
export function gamesHtml(games, withDay = false, comp = withDay) {
  const order = [...games || []].sort((a, b) => isLive(b) - isLive(a) || a.start - b.start);
  return order.length ? `<ul class="sp-games">${order.map((g) => gameHtml(g, withDay, comp)).join("")}</ul>` : '<p class="faint small sp-pad">No games in the next 14 days.</p>';
}

export function gameHtml(g, withDay = false, withComp = withDay) {
  const time = isLive(g) ? `<span class="sp-live">LIVE</span>${g.watch ? watchLink(g.watch, "sp-play", icon("play"), "Watch") : ""}`
    : g.timed === false ? `${withDay ? esc(dateOnly(g.start, { weekday: "short" })) + " " : ""}<span class="faint">TBA</span>`
    : esc(withDay ? when(g.start) : clock(g.start));
  // teams come as [away, home]; shown home first
  const teams = (g.teams || []).length
    ? [...g.teams].reverse().map((t) => `<button type="button" class="sp-link" data-team="${esc(t.key)}">${esc(t.name)}</button>`).join(" v ")
    : esc(g.title);
  // a day's games sit under their league; a team's games name their competition
  const comp = withComp ? `<span class="sp-comp faint small">${esc(g.league?.name || "")}</span>` : "";
  return `<li class="sp-game" data-game="${esc(g.key)}" tabindex="0" aria-label="${esc(gameName(g))}"><span class="sp-when num">${time}</span><span class="sp-what"><span class="sp-teams">${recDot(g.record)}${teams}</span>${noteHtml(g.guide)}</span>${comp}${badgeHtml(g)}</li>`;
}

// A small dot before the teams of a game with a Record request, red when it could not be scheduled.
const REC = { held: "Record requested", scheduled: "Recording scheduled", failed: "Could not schedule the recording" };
const recDot = (r) => r ? `<span class="sp-rec${r.state === "failed" ? " bad" : r.state === "scheduled" ? " on" : ""}" role="img" aria-label="${REC[r.state] || REC.held}" title="${REC[r.state] || REC.held}"></span>` : "";

const gameName = (g) => (g.teams || []).length ? [...g.teams].reverse().map((t) => t.name).join(" v ") : g.title || "Game";

// ---------- the game panel ----------

let panel = null;

// A game on screen by its key, the active view first (its copy is the freshest for the row clicked), then the rest.
const gameLists = () => {
  const day = (st.day?.leagues || []).map((l) => l.games), focus = [st.focus?.data?.games],
    teams = Object.values(st.teams).map((t) => t.games), leagues = Object.values(st.leagues).map((l) => l.games);
  return st.view === "focus" ? [...focus, ...day, ...teams, ...leagues]
    : st.view === "browse" ? [...teams, ...leagues, ...day, ...focus]
    : [...day, ...focus, ...teams, ...leagues];
};

export function findGame(key) {
  for (const games of gameLists()) { const g = (games || []).find((x) => x.key === key); if (g) return g; }
  return null;
}

export function openGame(key) {
  const g = findGame(key);
  if (!g) return;
  panel?.close();
  let shown = panelHtml(g);
  const m = panel = openModal({ title: gameName(g), body: shown, onClose: () => { if (panel === m) panel = null; } });
  m.el.classList.add("sp-modal");
  let recording = false, button, label;
  function saving(current) {
    button = current;
    if (!button) return;
    label = button.innerHTML;
    button.ariaDisabled = "true";
    button.innerHTML = "Saving...";
  }
  // the panel lives outside the page: its switches save and then draw the panel again from the fresh answer
  m.redraw = () => {
    const fresh = findGame(key), html = fresh && panelHtml(fresh);
    if (!html || shown === html || m.closed) return;
    shown = html;
    keepFocus(m.body, () => { m.body.innerHTML = html; });
    if (recording) saving(m.body.querySelector("[data-record]"));
  };
  m.el.addEventListener("change", onChange);
  m.el.addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-record]");
    if (!b || recording) return;
    // Native disabled drops keyboard focus. Guard the whole request even if a redraw replaces the button.
    const visit = visitSeq;
    recording = true;
    saving(b);
    let error;
    try {
      await setRecord(key, b.dataset.on === "1", message => { error = message; });
    } finally {
      recording = false;
      if (button) {
        button.innerHTML = label;
        button.ariaDisabled = null;
      }
      if (error && visit === visitSeq) showRefused(button, error, m);
    }
  });
}

// Record or cancel one game. A refusal (the game channel limit, Channels DVR out of reach) pops up beside the button. True when saved.
export async function setRecord(key, on, onRefused) {
  try {
    const r = await api.sportsRecord(key, on);
    if (r?.counter) st.counter = r.counter;
    // the answer first, so a refresh that fails cannot show the old state
    for (const games of gameLists()) (games || []).forEach((g) => { if (g.key === key) g.record = r?.record ?? null; });
    await reload();
    return true;
  } catch (e) {
    onRefused?.(e.message);
    return false;
  }
}

// The panel's Record part: Record (a game not started), or where the request stands and Cancel recording (until the end).
export function recordHtml(g) {
  const r = g.record;
  if (!r) return `<button type="button" class="btn btn-primary" data-record="${esc(g.key)}" data-on="1">${icon("record")}Record</button>`;
  const text = r.state === "failed" ? `<span class="sp-note bad small">${REC.failed}${r.error ? `: ${esc(r.error)}` : ""}</span>`
    : `<span class="sp-note small${r.state === "scheduled" ? " ok" : ""}">${recDot(r)}${r.state === "scheduled" ? "Recording scheduled in Channels DVR" : "Record requested: scheduled in Channels DVR once its channel is in the guide"}</span>`;
  return `${text}<button type="button" class="btn" data-record="${esc(g.key)}" data-on="0">Cancel recording</button>`;
}

const longWhen = (ts) => `${new Date(ts * 1000).toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" })}, ${clock(ts)}`;

// Teams with crests, the competition, the local start, what can be done now, the sources best first, and the switches.
export function panelHtml(g) {
  const teams = [...(g.teams || [])].reverse();   // home first
  const artwork = /^https?:\/\//i.test(g.image || "")
    ? `<span class="sp-art"><img src="${esc(g.image)}" alt="" decoding="async" referrerpolicy="no-referrer" data-fb=""></span>` : "";
  const description = g.desc ? g.desc.split(/\r?\n/).filter(Boolean).map((line) => {
    const split = line.indexOf(" · ");
    return split > 0 && /\bmatch\b/i.test(line.slice(0, split))
      ? `<p><b>${esc(line.slice(0, split))}</b><br>${esc(line.slice(split + 3))}</p>`
      : `<p>${esc(line)}</p>`;
  }).join("") : "";
  const head = teams.length
    ? `<div class="sp-match">${teams.map((t) => `<div class="sp-side">${logo(t.logo, t.name, "logo-lg")}<b>${esc(t.name)}</b></div>`).join('<span class="sp-vs faint">v</span>')}</div>`
    : description ? "" : `<div class="sp-match"><b>${esc(g.title)}</b></div>`;
  const meta = `<p class="sp-meta small">${esc(g.league?.name || "")}${g.on?.length ? ` · On ${esc(onText(g, true))}` : ""}</p>`;
  let now;
  if (isLive(g)) now = `<span class="sp-live">LIVE</span><span class="faint small">since ${esc(clock(g.start))}</span>${g.watch
    ? watchLink(g.watch, "btn btn-primary", `${icon("play")}Watch`) : '<span class="faint">None of your sources carries this game.</span>'}${g.record ? recordHtml(g) : ""}`;
  else if (isOver(g)) now = `<span>Ended</span><span class="faint small">started ${esc(longWhen(g.start))}</span>`;
  else if (g.timed === false) now = `<span>${esc(dateOnly(g.start, { weekday: "long", month: "short", day: "numeric" }))}, time not announced</span>${noteHtml(g.guide)}${recordHtml(g)}`;
  else now = `<span>Starts ${esc(longWhen(g.start))}</span>${noteHtml(g.guide)}${recordHtml(g)}`;
  const srcs = (g.sources || []).length
    ? `<ol class="sp-plist">${g.sources.map((s) => `<li><span class="badge${kindBadge(s.provider_kind)}">${esc(shortProvider(s.provider) || "Source")}</span><span>${esc(s.name)}${s.why ? `<span class="faint small"> · ${esc(s.why)}</span>` : ""}</span></li>`).join("")}</ol>`
    : '<p class="faint small">None of your sources carries this game yet.</p>';
  const follow = [`<div class="sp-row"><span class="sp-name">${esc(g.league?.name || "")} <span class="faint small">${esc(g.league?.kind === "cup" ? "cup" : "league")}</span></span>${guideSwitch("league", g.league?.key || "", !!g.league?.in_guide)}</div>${sessionsHtml(g.league?.key || "", g.league?.sessions)}`,
    ...teams.map((t) => `<div class="sp-row">${logo(t.logo, t.name, "logo-sm")}<span class="sp-name">${esc(t.name)}</span>${guideSwitch("team", t.key, !!t.in_guide)}</div>`)].join("");
  return `<div class="sp-panel">${head}${meta}<div class="sp-now">${now}</div>
    ${artwork}${description ? `<div class="sp-desc">${description}</div>` : ""}
    <div class="sp-plabel">Sources, best first</div>${srcs}<div class="sp-plabel">Every game of</div><div class="sp-follow">${settingsStale() ? '<p class="sp-err small">Close this game and select Retry before changing guide settings.</p>' : ""}${follow}</div></div>`;
}

// Under the teams: the game's channel and when it appears, or why it has none.
export function noteHtml(x) {
  if (!x) return "";
  if (x.state === "no_source") return '<span class="sp-note bad small">In guide when a source is found</span>';
  if (x.state === "no_time") return '<span class="sp-note small">In guide once a start time is announced</span>';
  if (x.pool_full) return '<span class="sp-note bad small">All game channel numbers are in use</span>';
  if (x.state === "over_limit") return `<span class="sp-note bad small">Over the ${fmtInt(st.counter?.limit || 100)} a day limit</span>`;
  const from = x.from > Date.now() / 1000 ? ` from ${when(x.from)}` : "";
  return `<span class="sp-note ok small">${icon("channels")}${x.channel ? `Channel ${esc(x.channel)}` : "In guide"}${esc(from)}</span>`;
}

// The networks carrying the game: three, then how many more.
const onText = (g, all) => {
  const on = g.on || [];
  return all || on.length <= 3 ? on.join(", ") : `${on.slice(0, 3).join(", ")} +${on.length - 3}`;
};

// The networks, then a badge per channel that has it (best first), or "No source": red only for
// a game the user put in the guide, quiet for the rest. Each badge names where it is (a FastChannels
// source such as Peacock, else the provider) and the channel, and takes that provider's kind colour, so TPS beside FastChannels is never dressed in FastChannels'
// colour. Hover, focus or a tap shows every source, best first.
// One colour rule for a source's kind, row and panel alike: IPTV is info-blue, every other kind
// (FastChannels, HDHomeRun, anything new) is ok-green.
function kindBadge(kind) {
  return kind === "iptv" ? " badge-info" : " badge-ok";
}
export function badgeHtml(g) {
  const places = new Map();
  for (const s of g.sources || []) {
    const where = (s.provider_kind === "fastchannels" && s.group) || shortProvider(s.provider) || "Source";
    const text = [where, s.name].filter(Boolean).join(" · ");
    places.set(`${s.provider_id} ${text}`, { text, cls: kindBadge(s.provider_kind) });
  }
  const list_ = [...places.values()];
  const crumb = (text, cls) => `<span class="badge${cls}">${esc(text)}</span>`;
  const badges = list_.length
    ? list_.map((k) => crumb(k.text, k.cls)).join("")
    : `<span class="badge${g.guide ? " badge-bad" : ""}">No source</span>`;
  const label2 = list_.length ? `Sources: ${list_.map((k) => k.text).join(", ")}` : (g.guide ? "No source (in guide)" : "No source");
  const on = g.on?.length ? `<span class="sp-on faint small">${esc(onText(g))}</span>` : "";
  const list = g.sources?.length
    ? `<ol class="sp-pop">${g.sources.map((s) => `<li><b>${esc(shortProvider(s.provider))}</b> ${esc(s.name)}${s.why ? ` <span class="faint">(${esc(s.why)})</span>` : ""}</li>`).join("")}</ol>`
    : `<div class="sp-pop">None of your sources carries this game.</div>`;
  return `${on}<span class="sp-src"><button type="button" data-src aria-expanded="false" aria-label="${esc(label2)}">${badges}</button>${list}</span>`;
}

export function toggleSources(btn) {
  const open = btn.getAttribute("aria-expanded") !== "true";
  btn.setAttribute("aria-expanded", String(open));
  btn.parentElement.classList.toggle("open", open);
}

const kindMark = (k) => `<span class="sp-kind">${k === "cup" ? "cup" : "league"}</span>`;
// a league with no games in the 14 days (listed only with Off-season on, or alone from the address) is marked
const count = (n) => n ? `<span class="num faint small sp-count">${fmtInt(n)} ${n === 1 ? "game" : "games"}</span>`
  : '<span class="small sp-count sp-offmark" title="No games in the next 14 days">Off-season</span>';
let nextPanel = 0;
function node(id, name, summary, kids, attrs = "", cls = "") {
  const controls = `sp-kids-${++nextPanel}`;
  const open = st.open.has(id) || opened.has(id);
  return `<div class="sp-node${cls ? " " + cls : ""}" data-id="${esc(id)}"${open ? " data-open" : ""}${attrs}><div class="sp-head"><button type="button" class="sp-toggle" data-toggle="${esc(id)}" aria-controls="${controls}" aria-label="Toggle ${esc(name)}" aria-expanded="${open}">${icon("chevron")}</button>${summary}</div><div id="${controls}" class="sp-kids"${open ? "" : " hidden"}>${kids}</div></div>`;
}

// Phase 1's tree, with the switches: the sport (Pin only) > country (International first, from the server) >
// league or cup > its games, then its clubs (fetched when opened; an event with no teams, a WWE show or a golf
// tournament, is a game here too), each club opening in place to its games in every competition. A name opens it alone.
export function browseHtml(b) {
  const failure = st.browseError ? retryHtml("browse", st.browseError, st.browsePending) : "";
  if (!b) return failure || '<p class="faint small sp-pad">Loading...</p>';
  const cs = b.countries || [];
  const sum = (ls) => ls.reduce((n, l) => n + (l.games || 0), 0);
  const sp = (st.day?.sports || []).find((x) => x.sport === b.sport) || { sport: b.sport };
  const status = (entry, id) => {
    if (entry?.error || entry?.retrying) return retryHtml("fill", entry.error || entry.retrying, !!entry.retrying, id);
    return '<p class="faint small sp-pad">Loading...</p>';
  };
  const team = (t, id) => node(id, t.name, `${logo(t.logo, t.name, "logo-sm")}<span class="sp-name" title="${esc(t.name)}"><button type="button" class="sp-link" data-team="${esc(t.key)}">${esc(t.name)}</button></span><span class="sp-end">${favHtml("team", t)}${count(t.games)}${guideSwitch("team", t.key, t.in_guide)}</span>`,
    st.teams[t.key]?.games && !st.teams[t.key].error ? gamesHtml(st.teams[t.key].games, true) : status(st.teams[t.key], id), ` data-fill="${esc(t.key)}"`);
  const kids = (l, at) => {
    const got = st.leagues[l.key];
    if (got?.error || !got?.games) return status(got, `${at}:${l.key}`);
    const clubs = (l.teams || []).map((t) => team(t, `t:${JSON.stringify([at, l.key, t.key])}`)).join("");
    return `${gamesHtml(got.games, true, false)}${clubs ? `<div class="sp-label">Clubs</div>${clubs}` : ""}`;
  };
  const league = (l, at = "l") => node(`${at}:${l.key}`, l.name, `${logo(l.logo, l.name, "logo-sm")}<span class="sp-name" title="${esc(l.name)}"><button type="button" class="sp-link" data-league="${esc(l.key)}">${esc(l.name)}</button></span><span class="sp-end">${favHtml("league", l)}${kindMark(l.kind)}${count(l.games)}${guideSwitch("league", l.key, l.in_guide)}</span>${sessionsHtml(l.key, l.sessions)}`,
    kids(l, at), `${at === "l" ? ` data-row="${esc(l.key)}"` : ""} data-fill-league="${esc(l.key)}"`);
  // pinned leagues and clubs first, under Favorites (a club once, though it plays in several leagues)
  const all = cs.flatMap((c) => c.leagues || []), clubs = new Map();
  all.forEach((l) => (l.teams || []).forEach((t) => { if (t.pinned) clubs.set(t.key, t); }));
  const favs = [...all.filter((l) => l.pinned).map((l) => league(l, "fl")), ...[...clubs.values()].map((t) => team(t, `ft:${t.key}`))].join("");
  const countries = (favs ? node("favorites", "Favorites", '<span class="sp-name">Favorites</span>', favs) : "")
    + cs.map((c) => node(`c:${c.country}`, c.country, `<span class="sp-name">${esc(c.country)}</span>${count(sum(c.leagues || []))}`,
      (c.leagues || []).map((l) => league(l)).join(""))).join("");
  // The Off-season switch lives here too (Filters has it as well): a league with no games in the next
  // 14 days can be found, pinned and added to the guide from Browse, ready for its season.
  const off = switchHtml("", st.offseason, "Off-season", 'data-offseason title="Also list leagues and sports with no games in the next 14 days"').replace('class="switch"', 'class="switch sp-off"');
  const offRow = `<div class="sp-frow">${off}<span class="faint small">${st.offseason ? "Leagues with no games in the next 14 days are listed, marked Off-season. You can pin and add them to your guide now." : "Leagues with no games in the next 14 days are hidden. Turn this on to list, pin and add them to your guide ahead of their season."}</span></div>`;
  const title = `<b class="sp-name">${esc(b.sport || "")}</b>${count(sum(cs.flatMap((c) => c.leagues || [])))}${pinHtml(sp)}`;
  const empty = `<p class="faint small sp-pad">${st.q ? `No ${esc(b.sport || "")} league or club matches.` : `No ${esc(b.sport || "")} games in the next 14 days.`}</p>`;
  return `${failure}${offRow}<div class="sp-tree">${node("sport", b.sport, title, countries || empty, "", "sp-top")}</div>`;
}

// The pin of a league or club: it shows first, under Favorites.
export const favHtml = (kind, x, attrs = lockAttr()) => `<button type="button" class="sp-pin" data-fav="${kind}"${attrs} data-key="${esc(x.key)}" aria-pressed="${!!x.pinned}" aria-label="${x.pinned ? "Unpin" : "Pin"} ${esc(x.name)}" title="${x.pinned ? "Unpin" : "Pin"}">${icon("pin")}</button>`;
const pinHtml = (s) => `<button type="button" class="sp-pin" data-pin="${esc(s.sport)}" aria-pressed="${!!s.pinned}" aria-label="${s.pinned ? "Unpin" : "Pin"} ${esc(s.sport)}" title="${s.pinned ? "Unpin" : "Pin"}">${icon("pin")}</button>`;

// An open row can appear under Favorites and its league. Both share one read, even across
// redraws. A switch replaces the cache, so an older read must leave the new rows alone.
function fill(bucket, key, retry, read) {
  const visit = visitSeq, cache = st[bucket], entry = cache[key];
  if (entry && !(entry.error && retry)) return entry.pending;
  const pending = read(key).catch((e) => ({ games: [], error: e.message })).then((data) => {
    if (visit !== visitSeq || cache !== st[bucket]) return;
    cache[key] = data;
    draw();
  });
  cache[key] = { pending, retrying: entry?.error };
  if (entry?.error) draw();
  return pending;
}

export const fillTeam = (key, retry = true) => fill("teams", key, retry, api.sportsTeam);
export const fillLeague = (key, retry = true) => fill("leagues", key, retry, api.sportsLeague);

function teamRowHtml(t, where = "", attrs = lockAttr()) {
  return `<div class="sp-row">${logo(t.logo, t.name, "logo-sm")}<button type="button" class="sp-link sp-name" data-team="${esc(t.key)}">${esc(t.name)}</button>${where ? `<span class="faint small sp-where">${esc(where)}</span>` : ""}${favHtml("team", t, attrs)}${count(t.games)}${guideSwitch("team", t.key, t.in_guide, attrs)}</div>`;
}

// One league or club alone: Browse (back to its sport's tree), its name, the switch, its games and a league's clubs.
export function focusHtml(f) {
  const notice = f?.error ? retryHtml("focus", f.error, f.refreshing) : "";
  const x = f?.data?.league || f?.data?.team;
  if (!x) return notice || '<p class="faint small sp-pad">Loading...</p>';
  const league = f.kind === "league", d = f.data;
  const where = [x.sport, x.country || "International"].filter(Boolean).join(" · ");
  const head = `<div class="sp-row sp-thead"><button type="button" class="btn btn-sm btn-ghost" data-tab="browse">${icon("chevron", 'style="transform:rotate(90deg)"')}Browse</button>${logo(x.logo, x.name, "logo-sm")}<span class="sp-name"><b>${esc(x.name)}</b> ${league ? kindMark(x.kind) : ""} <span class="faint small">${esc(where)}</span></span>${(d.games || []).length ? "" : count(0)}${favHtml(f.kind, { ...x, pinned: d.pinned })}${guideSwitch(f.kind, x.key, d.in_guide)}${league ? sessionsHtml(x.key, d.sessions) : ""}</div>`;
  const clubs = league && (d.teams || []).length ? `<div class="sp-label">Clubs</div>${d.teams.map((t) => teamRowHtml(t)).join("")}` : "";
  return `${notice}${head}${gamesHtml(d.games, true, !league)}${clubs}`;
}

// Search results under the box: leagues (open Browse at the league), then teams (open the team's games).
export function resultsHtml(f) {
  if (!f) return '<p class="faint small sp-pad">Searching...</p>';
  if (f.error) return retryHtml("search", f.error, f.pending);
  const ls = (f.leagues || []).map((l) => `<div class="sp-row">${logo(l.logo, l.name, "logo-sm")}<button type="button" class="sp-link sp-name" data-league="${esc(l.key)}">${esc(l.name)}</button>${kindMark(l.kind)}<span class="faint small sp-where">${esc(`${l.sport} · ${l.country || "International"}`)}</span>${favHtml("league", l, "")}${count(l.games)}${guideSwitch("league", l.key, l.in_guide, "")}</div>`).join("");
  const ts = (f.teams || []).map((t) => teamRowHtml(t, [t.sport, ...(t.league_names || [])].join(" · "), "")).join("");
  if (!ls && !ts) return '<p class="faint small sp-pad">No team or league matches.</p>';
  return `<div class="card sp-results">${ls ? `<div class="sp-label">Leagues</div>${ls}` : ""}${ts ? `<div class="sp-label">Teams</div>${ts}` : ""}</div>`;
}
