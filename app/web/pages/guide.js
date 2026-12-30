// Guide: every guide coax has in one place. A channel by time grid (a now and next list on a narrow screen) and
// Airings, where a search finds each airing at any time with every place to watch it. Times are in coax's time zone.
// A provider's stream can be added as a channel or as a backup from everywhere it shows. A row with something to play
// has a play button: the Watch dialog plays it in the browser, and the dock keeps it playing in a corner of the page.
import { api, routes } from "../api.js";
import { $, $$, can, esc, icon, fmtInt, fmtAgo, emptyState, checkHtml, openModal, toast, toastError, busy, debounce, logo, cached } from "../ui.js";
import { invalidate } from "../state.js";
import { createPlayer, codecName, logoHtml, headHtml, providerOf, feedIdent } from "./watch.js";

const HOURS = 3;          // of the grid, and what the arrows move by
const LIST_HOURS = 6;     // of the now and next list: what comes after a long program too. The most the server gives
const SLOT = 1800;        // half an hour: the time row and the time menu
const DAYS = 14;          // in the day menu; the indexes go no further
const PAGE = 50;          // rows or airings in one request
const MOST = 200;         // the most the server gives in one
const SLACK = 300;        // match.START_SLACK, in seconds
const QUALITY = { "4k": "4K", fhd: "FHD or better", hd: "HD or better", sd: "SD" };   // browse.QUALITIES
const LEAST = 240;        // a shorter program is drawn as if it had these seconds, so it can be clicked
const TYPING = 250;       // ms after the last key before a search is asked

// What stays when you go to another page and come back, until the browser page is reloaded. The groups ticked stay
// in this browser also after a reload.
const GROUPS_KEY = "coax.guide.groups";
const kept = { q: "", source: "", collection: "", favorites: false, quality: "", allGroups: false, view: "grid",
  groups: readGroups() };

function readGroups() {
  try {
    const list = JSON.parse(localStorage.getItem(GROUPS_KEY) || "[]");
    return Array.isArray(list) ? list.filter((k) => typeof k === "string") : [];
  } catch { return []; }
}
function saveGroups() {
  try {
    if (kept.groups.length) localStorage.setItem(GROUPS_KEY, JSON.stringify(kept.groups));
    else localStorage.removeItem(GROUPS_KEY);
  } catch {}
}
// The groups the dialog offers: your channels' groups (not with a provider as the source: it shows none of your
// channels), and the providers' that the source and "Include groups I haven't picked" allow.
function offeredGroups() {
  const [kind, id] = kept.source.split(/:(.*)/s);
  return (S.info.groups || []).filter((g) => (g.provider === "" ? kind !== "provider"
    : (!kind || (kind === "provider" && id === g.provider)) && (g.picked || kept.allGroups)));
}
// The ticked groups that are sent: one not offered now stays ticked for later.
function sentGroups() {
  const offered = new Set(offeredGroups().map((g) => g.key));
  return kept.groups.filter((k) => offered.has(k));
}
// The channel column of the grid can be dragged wider; its width stays in this browser.
const CHANNEL = { key: "coax.guide.channelWidth", min: 160, max: 480, base: 236, step: 16 };   // px, app.css --gd-channel
function channelWidth(px) {
  return Number.isFinite(px) ? Math.min(CHANNEL.max, Math.max(CHANNEL.min, Math.round(px))) : CHANNEL.base;
}
const defaultChannelWidth = () => document.body.classList.contains("tv") ? 320 : CHANNEL.base;
function readChannelWidth(base = CHANNEL.base) {
  try {
    const stored = localStorage.getItem(CHANNEL.key);
    return stored == null || !Number.isFinite(Number(stored)) ? base : channelWidth(Number(stored));
  } catch { return base; }
}
function applyChannelWidth() {
  $(".gd-card", root)?.style.setProperty("--gd-channel", `${S.channelWidth}px`);
  $(".gd-resize", root)?.setAttribute("aria-valuenow", String(S.channelWidth));
}
function setChannelWidth(px, save = true) {
  S.channelWidth = channelWidth(px);
  applyChannelWidth();
  if (save) try { localStorage.setItem(CHANNEL.key, String(S.channelWidth)); } catch {}
}
// The width a key on the handle gives, or null for a key it does not use.
function nextWidth(width, key) {
  const to = { ArrowRight: width + CHANNEL.step, ArrowLeft: width - CHANNEL.step, Home: CHANNEL.min, End: CHANNEL.max }[key];
  return to === undefined ? null : channelWidth(to);
}
function resizeHtml() {
  return `<div class="gd-resize" role="separator" aria-orientation="vertical" aria-label="Channel column width" tabindex="0"
    aria-valuemin="${CHANNEL.min}" aria-valuemax="${CHANNEL.max}" aria-valuenow="${S.channelWidth}"></div>`;
}
function onResizeDown(e) {
  const handle = e.target.closest?.(".gd-resize");
  if (!handle || e.button !== 0) return;
  e.preventDefault();
  const from = e.clientX, was = S.channelWidth;
  handle.setPointerCapture(e.pointerId);
  handle.classList.add("dragging");
  const move = (m) => setChannelWidth(was + m.clientX - from, false);
  const up = () => {
    handle.removeEventListener("pointermove", move);
    handle.removeEventListener("pointerup", up);
    handle.removeEventListener("pointercancel", up);
    handle.classList.remove("dragging");
    setChannelWidth(S.channelWidth);
  };
  handle.addEventListener("pointermove", move);
  handle.addEventListener("pointerup", up);
  handle.addEventListener("pointercancel", up);
}
function onResizeKey(e) {
  if (!e.target.matches?.(".gd-resize")) return;
  const to = nextWidth(S.channelWidth, e.key);
  if (to === null) return;
  e.preventDefault();
  e.stopPropagation();
  setChannelWidth(to);
}
// What the dialog's Apply keeps: the ticked groups it did not show, then those ticked in it.
function mergeGroups(all, shown, ticked) {
  const seen = new Set(shown);
  return [...all.filter((k) => !seen.has(k)), ...ticked];
}
function resetFilters() {
  Object.assign(kept, { source: "", collection: "", favorites: false, quality: "", allGroups: false, groups: [] });
  saveGroups();
}

let S = null;             // page state, null when the page is not open
let root = null;
const turns = { grid: 0, airings: 0 };    // counts requests; an answer to an older one is dropped

function freshState() {
  return {
    info: null,           // api.guide()
    channelWidth: CHANNEL.base,   // px of the grid's channel column
    when: {},             // the time asked for: {} for now, {day, time} or {start}
    grid: null,           // {rows, total, start, stop, values, when, next, end}; values and when: what it was asked with,
                          // next: where the server's next page starts, null when its list may have changed, end: it has no more
    airings: null,        // the same with items, more: the list ends early, and now: the server's time at its last answer
    details: null,        // the airing in the open details
    dialogs: new Set(),   // the open dialogs: unmount closes them
    asked: "",            // the filters last asked for
    waiting: {},          // {grid, airings}: "list" or "page" while a request is out
    failed: {},           // {info, grid, airings}: why the last one failed
    acted: 0,             // actions that changed a row: a list asked for before one is out of date
    typing: 0,            // timers, the observer of the list's end and the media query: unmount removes them
    clock: 0,
    observer: null,
    narrow: null,
    today: "",            // the first day in the day menu that is not over
    errorHtml: "",        // as drawn, to change them only when they differ
    agesHtml: "",
    player: null,         // the one player of the page (pages/watch.js), made at the first play
    drawnStart: null,     // animate changes to the time window only once the new listings arrive
    lastChannel: null,    // only channels that reached the playing state, for this Guide visit
    previousChannel: null,
    playing: null,        // what it was last told to play: {key, feed, name}
    playerAt: null,       // where its element is: the Watch dialog's state, "dock", or null
    watch: null,          // the open Watch dialog's state
    watchClock: 0,        // the timer of the how-it-plays line and the Stats
  };
}

export function mount(el) {
  root = el;
  S = freshState();
  S.narrow = matchMedia("(max-width: 900px)");
  S.narrow.addEventListener("change", onWidth);
  S.clock = setInterval(tick, 60000);
  S.channelWidth = readChannelWidth(defaultChannelWidth());
  renderFrame();
  applyChannelWidth();
  loadInfo();             // not awaited: the router moves the focus after mount, and a search may be typed by then
}

export function unmount() {
  turns.grid++;
  turns.airings++;
  if (S) {
    clearTimeout(S.typing);
    clearInterval(S.clock);
    S.observer?.disconnect();
    S.narrow.removeEventListener("change", onWidth);
    clearTimeout(S.watchClock);
    S.player?.destroy();          // the watch ends: coax gets the line back
  }
  const open = [...S?.dialogs || []];
  S = root = null;
  for (const m of open) m.close();
}

// ---------- Time ----------
const formats = new Map();
function format(sec, zone, options) {
  const key = zone + JSON.stringify(options);
  if (!formats.has(key)) formats.set(key, new Intl.DateTimeFormat("en-US", { ...options, timeZone: zone }));
  return formats.get(key).format(sec * 1000).replace(/ /g, " ");
}
const nowSec = () => Math.floor(Date.now() / 1000);

function timeText(sec, zone) {
  return format(sec, zone, { hour: "numeric", minute: "2-digit" });
}
// "15:00", as the server and the time menu write it.
function clockOf(sec) {
  return format(sec, S.info.zone, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
}
// "2026-12-06"
function dayOf(sec) {
  const [m, d, y] = format(sec, S.info.zone, { year: "numeric", month: "2-digit", day: "2-digit" }).split("/");
  return `${y}-${m}-${d}`;
}
// When it is that time on that day, as the server counts it: a time the clocks skip is the next one there is, a time
// they repeat the first.
function secOf(day, time) {
  const wall = Date.parse(`${day}T${time}Z`) / 1000;
  let at = wall - 15 * 3600;        // no zone is further from UTC
  while (dayOf(at) + clockOf(at) < day + time) at += 900;
  return at;
}
// Calendar days, counted without a clock: a day can have 23 or 25 hours.
function days() {
  const [y, m, d] = dayOf(nowSec()).split("-").map(Number);
  return Array.from({ length: DAYS }, (_, i) => {
    const at = Date.UTC(y, m - 1, d + i);
    return { day: new Date(at).toISOString().slice(0, 10), text: i < 2 ? ["Today", "Tomorrow"][i] : calendarText(at / 1000, "UTC") };
  });
}
function calendarText(sec, zone) {
  return format(sec, zone, { weekday: "short", month: "short", day: "numeric" });
}
function dayText(sec) {
  return days().find((d) => d.day === dayOf(sec))?.text || calendarText(sec, S.info.zone);
}
function slots(start, stop) {
  return Array.from({ length: Math.ceil((stop - start) / SLOT) }, (_, i) => start + i * SLOT);
}
const spanText = (p) => `${timeText(p.start, S.info.zone)} to ${timeText(p.stop, S.info.zone)}`;
// The time the now and next list is about: the time it is, or the one chosen.
function listTime() {
  const now = nowSec(), { start, stop, when } = S.grid;
  return unpinned(when) && now >= start && now < stop ? now : start;
}
const unpinned = (when) => !when.start && !when.day;

// ---------- Requests ----------
// The search that is asked. One letter or digit is as none: it finds nearly everything, slowly.
function searchText() {
  const q = kept.q.trim().replace(/\s+/g, " ");
  return (q.match(/[\p{L}\p{N}]/gu) || []).length > 1 ? q : "";
}
function filterValues() {
  return { q: searchText(), source: kept.source, collection: kept.collection, favorites: kept.favorites ? 1 : "",
    quality: kept.quality, all_groups: kept.allGroups ? 1 : "", groups: groupsValue() };
}
// Where a group is from: "c" for your channels, "p:<provider>".
const placeOf = (g) => (g.provider ? `p:${g.provider}` : "c");
// The groups sent. A provider with every group it offers ticked goes as its place alone, so even ticking every group of
// a large catalog keeps the address short. Your channels' groups always go one by one: the server reads "c" as every
// group of your channels, one added later too.
function groupsValue() {
  if (!S.info) return "";
  const sent = new Set(sentGroups());
  if (!sent.size) return "";
  const places = new Map();
  for (const g of offeredGroups().filter((g) => g.provider)) {
    const place = places.get(placeOf(g)) || places.set(placeOf(g), []).get(placeOf(g));
    place.push(g.key);
  }
  const whole = new Set([...places].filter(([, keys]) => keys.every((k) => sent.has(k))).map(([place]) => place));
  const byKey = new Map(offeredGroups().map((g) => [g.key, placeOf(g)]));
  return JSON.stringify([...whole, ...[...sent].filter((k) => !whole.has(byKey.get(k)))]);
}
function query() {
  return { ...filterValues(), ...S.when, hours: S.narrow.matches ? LIST_HOURS : HOURS };
}

async function loadInfo() {
  const st = S;
  delete S.failed.info;
  renderBody();
  showState();
  try {
    const info = await api.guide();
    if (S !== st) return;
    S.info = info;
  } catch (e) {
    if (S !== st) return;
    S.failed.info = e.message;
    renderBody();
    showState();
    return;
  }
  dropGoneFilters();
  renderFilters();
  renderAges();
  load();
}

// A filter kept from before whose source, collection or data is gone would hide everything without showing why.
function dropGoneFilters() {
  const { dvr_sources, providers, collections, has } = S.info;
  const sources = [...dvr_sources.map((s) => `dvr:${s.id}`), ...providers.map((p) => `provider:${p.id}`)];
  if (!sources.includes(kept.source)) kept.source = "";
  if (!collections.includes(kept.collection)) kept.collection = "";
  kept.favorites = kept.favorites && has.favorites;
  if (!(has.qualities || []).includes(kept.quality)) kept.quality = "";
  kept.allGroups = kept.allGroups && providers.length > 0;
  // A tick is dropped only when its place lists groups and that group is not among them. A provider switched off or
  // whose catalog is not read yet lists none: its ticks wait for it (they are not sent meanwhile).
  if (Array.isArray(S.info.groups)) {
    const known = new Set(S.info.groups.map((g) => g.key)), listing = new Set(S.info.groups.map(placeOf));
    const place = (k) => (k.startsWith("c:") ? "c" : `p:${k.split(":")[1]}`);
    const gone = (k) => listing.has(place(k)) && !known.has(k);
    if (kept.groups.some(gone)) {
      kept.groups = kept.groups.filter((k) => !gone(k));
      saveGroups();
    }
  }
}

// The search or a filter changed: the grid and the airings together.
function load() {
  clearTimeout(S.typing);
  S.asked = JSON.stringify(filterValues());
  askGrid();
  if (searchText()) ask("airings", filterValues(), null, PAGE);
  else {
    turns.airings++;
    S.airings = null;
    delete S.waiting.airings;
    delete S.failed.airings;
    render("airings");
  }
}
// With the filters of the list on screen, for another time: as many rows as are there, so it stays where it is scrolled to.
function askGrid() {
  const rows = S.grid?.asked === S.asked ? S.grid.rows.length : 0;
  ask("grid", query(), null, Math.max(PAGE, rows));
}
function search() {
  if (S.info && (JSON.stringify(filterValues()) !== S.asked || S.failed.grid !== undefined || S.failed.airings !== undefined)) load();
}
function retry() {
  if (S.failed.info !== undefined) return loadInfo();
  if (S.failed.grid !== undefined) askGrid();
  if (S.failed.airings !== undefined) ask("airings", filterValues(), null, PAGE);
}
function goTo(when) {
  S.when = when;
  renderTime();
  askGrid();
}

// What the server gives for a list. For more rows than it gives in one it is asked again, while they are `wanted`.
async function fetchList(kind, values, offset, limit, wanted) {
  if (kind === "airings") return api.guideAirings({ ...values, offset: offset ?? 0, limit });
  const got = await api.guideGrid({ ...values, offset: offset ?? 0, limit: Math.min(MOST, limit) });
  while (offset === null && got.rows.length < Math.min(limit, got.total) && wanted()) {
    const { rows } = await api.guideGrid({ ...values, day: "", time: "", start: got.start, offset: got.rows.length, limit: Math.min(MOST, limit - got.rows.length) });
    if (!rows.length) break;
    got.rows.push(...rows);
  }
  return got;
}
// Ask for a new list (offset null), or for the next page of the one on screen. What is there stays until the answer.
async function ask(kind, values, offset, limit) {
  const turn = ++turns[kind], st = S, { asked, when, acted } = S, page = offset !== null;
  S.waiting[kind] = page ? "page" : "list";
  if (page) S[kind].pageFailed = false;
  else {
    delete S.failed[kind];
    if (!S[kind] && kind === kept.view) renderBody();
  }
  showState();
  let got, error;
  try {
    got = await fetchList(kind, values, offset, limit, () => S === st && turn === turns[kind]);
  } catch (e) {
    error = e.message;
  }
  if (S !== st || turn !== turns[kind]) return;
  delete S.waiting[kind];
  // A row it has can be from before an action, and a page can start too late in the list as it is now: asked again,
  // once for each action.
  if (error === undefined && S.acted !== acted) return page ? loadMore(kind) : ask(kind, values, null, limit);
  const key = kind === "grid" ? "rows" : "items";
  if (page) {
    const list = S[kind];
    if (error === undefined) {
      // The server leaves out what ended since its last answer, so this page can have started too late. How much is not known:
      // of an airing with several copies one can end, and it is elsewhere or one with another. Guides go by the minute.
      const minute = (t) => Math.floor(t / 60);
      if (list.items && list.next !== null && list.behind === undefined && (minute(list.now) !== minute(got.now) || list.items.some((a) => a.stop > list.now && a.stop <= got.now))) {
        list.next = null;
        return loadMore(kind);
      }
      const { next, behind, now } = list, count = got[key].length, first = got[key][0], last = got[key].at(-1);
      placeNext(list, got, count, got.offset ?? offset);
      const have = new Set(list[key].flatMap(idsOf));        // the page can start earlier, with what is there
      got[key] = got[key].filter((x) => !isThere(x, have, list.made));
      // It did: until a page ends with a new one the list is `behind`, by about that many. It does not start again for a minute
      // that passes meanwhile, or a slow server never gets on: that counts after it. Each of these pages starts PAGE earlier,
      // with one that is there. When it does not, more than that ended.
      if (behind !== undefined && got[key][0] === first) {
        Object.assign(list, { next: null, end: false });
        delete list.behind;
        return loadMore(kind);
      }
      if (list.items && (next === null || behind !== undefined)) {
        if (count && got[key].at(-1) !== last) list.behind = Math.max(0, (behind === undefined ? startsFrom(list, values.since) : behind + PAGE) - count);
        else delete list.behind;
        if (behind !== undefined) list.now = now;
      }
      list[key].push(...got[key]);
    }
    list.pageFailed = error !== undefined;
    renderControls();
    renderMore(kind, got?.[key] || []);
  } else if (error !== undefined) {
    S.failed[kind] = error;
    renderControls();
    if (S[kind] && S.grid?.rows.length) watchEnd();
    else renderBody();                // no list yet, or no channels: that points to the airings
  } else {
    const toTop = S[kind]?.asked !== asked;       // another time alone keeps the place in the list
    S[kind] = { ...got, asked, when, values: kind === "grid" ? { ...values, day: "", time: "", start: got.start } : values };
    placeNext(S[kind], got, got[key].length, 0);
    render(kind, toTop);
  }
  showState();
}
// The end is where the server has no more, not a page with nothing new.
function placeNext(list, { total, more, now }, count, offset) {
  // Of a broad search the server counts only as far as it has read, and after an action it starts again with less.
  list.next = offset + count;
  list.end = !count || list.next >= total;
  if (!more || list.end) Object.assign(list, { total, more });
  else if (list.more) list.total = Math.max(list.total, total);       // an exact count stays until the next one
  list.now = now;
}
// What is on screen: a row by its key, an airing by the program of each of its places, since it can show another one after an
// action. Also by the channels of its streams: after an add the server can have only the channel. A place with no `said` does
// not count: two airings can share it.
const idOf = (r, key = r.key) => JSON.stringify([key, r.start, r.said]);
const placesOf = (x) => Object.values(x.places || {}).flat().filter((r) => r.said !== null);
const idsOf = (x) => (x.key ? [x.key] : [idOf(x, x.row), ...placesOf(x).flatMap((r) => [idOf(r), ...(r.channel_id ? [idOf(r, `c:${r.channel_id}`)] : [])])]);
// Whether one that comes is there: with every place, since after an action it can have got some of another airing. A channel
// made or turned on since (`made`) can be a new place of it, when one on screen says the same. Of more places than are
// listed others can be listed now: then the program it shows tells.
function isThere(x, have, made = []) {
  if (x.key) return have.has(x.key);
  const places = placesOf(x), known = (r) => have.has(idOf(r));
  if (!places.length || Object.entries(x.places).some(([k, list]) => list.length < x.counts?.[k])) return have.has(idOf(x, x.row));
  return places.every((r) => known(r) || (made.includes(r.key) && places.some((o) => o.said === r.said && known(o))));
}
// After a failure the list on screen is not the one the controls ask for: it stays, marked, and gets no more pages.
const isStale = (kind) => !!S[kind] && S.failed[kind] !== undefined;
const hasMore = (kind) => !!S[kind] && !isStale(kind) && !S[kind].end;
const countOf = (kind) => (kind === "grid" ? S.grid?.rows : S.airings?.items)?.length || 0;
// The next page of the list on screen, with what that list was asked with: a search may be typed and not asked yet.
function loadMore(kind) {
  if (S.waiting[kind] || !hasMore(kind)) return;
  const { values, next, items, behind } = S[kind];
  if (next !== null && behind !== undefined) return ask(kind, values, Math.max(0, next - PAGE), Math.min(MOST, behind + 2 * PAGE));
  if (next !== null) return ask(kind, values, next, PAGE);
  // From the last one's start, wherever it is now. An airing after it can show an earlier start now: the programs of one are
  // within three times SLACK.
  const since = Math.max(0, (items.at(-1)?.start || 0) - 3 * SLACK);
  ask(kind, { ...values, since }, 0, Math.min(MOST, startsFrom(S[kind], since) + PAGE));
}
// How many of the list start then or later.
const startsFrom = (list, since) => list.items.filter((a) => a.start >= since).length;

// ---------- Frame ----------
function renderFrame() {
  root.innerHTML = `
  <div class="page-head gd-page-head">
    <div>
      <div class="row gd-heading"><h1>Guide</h1>
        <button class="btn btn-sm gd-jump" data-now disabled>On now</button></div>
      <p class="sub">What is on, across your channels, Channels DVR and your providers.</p>
    </div>
    <div class="page-actions gd-time" role="group" aria-label="Day and time">
      <button class="btn btn-icon gd-prev" data-move="-1" aria-label="Earlier" title="Earlier" disabled>${icon("chevron")}</button>
      <select class="input" id="gdDay" aria-label="Day" disabled></select>
      <select class="input" id="gdTime" aria-label="Time" disabled></select>
      <button class="btn btn-icon gd-next" data-move="1" aria-label="Later" title="Later" disabled>${icon("chevron")}</button>
    </div>
  </div>
  <section class="card gd-card" aria-label="Guide">
    <div class="toolbar gd-toolbar">
      <div class="search gd-search"><label class="sr-only" for="gdSearch">Search every guide</label>${icon("search")}
        <input class="input input-sm" id="gdSearch" data-search placeholder="Search the guide" value="${esc(kept.q)}" autocomplete="off" spellcheck="false" maxlength="200">
        <kbd>/</kbd><button class="btn btn-ghost btn-icon" data-clear-search aria-label="Clear the search">${icon("x")}</button></div>
      <span class="gd-filters" id="gdFilters"></span>
      <button class="btn btn-ghost btn-sm" data-clear disabled>Clear</button>
    </div>
    <div class="toolbar gd-toolbar">
      <div class="seg" role="group" aria-label="View"><button data-view="grid">Grid</button><button data-view="airings">Airings</button></div>
      <span id="gdGroups"></span>
      <span class="spacer"></span>
      <span class="faint small" id="gdCount" role="status"></span>
    </div>
    <div id="gdError" aria-live="polite"></div>
    <div class="gd-box" id="gdBox" tabindex="0" role="region" aria-label="Results"></div>
    <div class="gd-ages small" id="gdAges"></div>
  </section>
  <div class="gd-dock" id="gdDock" role="region" aria-label="Player" hidden></div>`;
  root.addEventListener("input", (e) => {
    if (e.target.id !== "gdSearch") return;
    kept.q = e.target.value;
    renderControls();
    clearTimeout(S.typing);
    S.typing = setTimeout(search, TYPING);
  });
  root.addEventListener("change", onChange);
  root.addEventListener("click", onClick);
  root.addEventListener("pointerdown", onResizeDown);
  root.addEventListener("keydown", onResizeKey, true);       // before the grid's own arrow keys
  root.addEventListener("dblclick", (e) => { if (e.target.matches?.(".gd-resize")) setChannelWidth(defaultChannelWidth()); });
  $("#gdBox", root).addEventListener("keydown", onGridKey);
  placeAges();
  renderControls();
  renderBody();
}

function onChange(e) {
  const el = e.target;
  if (el.id === "gdDay") goTo({ day: el.value, time: $("#gdTime", root).value });
  else if (el.id === "gdTime") goTo(el.value ? { day: $("#gdDay", root).value, time: el.value } : {});
  else if (el.dataset.filter) {
    kept[el.dataset.filter] = el.type === "checkbox" ? el.checked : el.value;
    renderControls();
    load();
  }
}

function onClick(e) {
  const el = e.target.closest("button");
  if (!el) return;
  const d = el.dataset;
  if ("program" in d) {
    focusOn(el);
    watchDialog(d.row, shownProgram(d));
  } else if ("watch" in d) {
    focusOn(el);
    // In an airing, the dialog tells of that airing's program.
    const airing = el.closest(".gd-airing"), opener = airing && $("[data-program]", airing);
    watchDialog(el.closest("[data-key]").dataset.key, opener ? shownProgram(opener.dataset) : null, { play: true, from: opener?.dataset.row });
  } else if (d.dock) dockAction(d.dock);
  else if (d.action) act(el);
  else if ("groups" in d) groupsDialog();
  else if (d.view) {
    kept.view = d.view;
    renderControls();
    renderTime();
    renderBody(true);
    showState();
    if (!root.contains(document.activeElement)) $(`.seg [data-view="${d.view}"]`, root).focus();   // it was in the old list
  } else if (d.toggle) {
    kept[d.toggle] = !kept[d.toggle];
    renderControls();
    load();
  } else if ("now" in d) {
    const fromAirings = kept.view === "airings";
    kept.view = "grid";
    renderControls();
    renderBody(fromAirings);
    $("#gdBox", root).scrollLeft = 0;
    goTo({});
  } else if (d.move) move(Number(d.move));
  else if ("retry" in d || "more" in d) {
    $("#gdBox", root).focus({ preventScroll: true });       // the button goes away
    if ("retry" in d) retry();
    else loadMore(kept.view);
  }
  else if ("clear" in d || "clearSearch" in d) {
    kept.q = "";
    if ("clear" in d) resetFilters();
    $("#gdSearch", root).value = "";
    $("#gdSearch", root).focus();
    renderFilters();
    if (S.info) search();
  }
}

// ---------- Filters and time ----------
function filtersHtml() {
  const { dvr_sources, providers, collections, has } = S.info;
  const option = (value, name, chosen) => `<option value="${esc(value)}" ${value === chosen ? "selected" : ""}>${esc(name)}</option>`;
  const sources = (label, prefix, list) => (list.length
    ? `<optgroup label="${label}">${list.map((s) => option(`${prefix}:${s.id}`, s.name, kept.source)).join("")}</optgroup>` : "");
  const toggle = (key, label) => `<button class="btn btn-sm gd-toggle" data-toggle="${key}" aria-pressed="${!!kept[key]}">${label}</button>`;
  return `${dvr_sources.length || providers.length ? `<select class="input input-sm" data-filter="source" aria-label="Source">
      <option value="">All sources</option>${sources("Channels DVR", "dvr", dvr_sources)}${sources("Providers", "provider", providers)}</select>` : ""}
    ${collections.length ? `<select class="input input-sm" data-filter="collection" aria-label="Collection">
      <option value="">All collections</option>${collections.map((c) => option(c, c, kept.collection)).join("")}</select>` : ""}
    ${(S.info.groups || []).length ? `<button class="btn btn-sm gd-toggle" data-groups aria-pressed="${sentGroups().length > 0}">${esc(groupsLabel())}</button>` : ""}
    ${(has.qualities || []).length ? `<select class="input input-sm" data-filter="quality" aria-label="Quality">
      <option value="">Any quality</option>${has.qualities.map((q) => option(q, QUALITY[q], kept.quality)).join("")}</select>` : ""}
    ${has.favorites ? toggle("favorites", "Favorites") : ""}`;
}
function renderFilters() {
  if (!S.info) return renderControls();
  $("#gdFilters", root).innerHTML = filtersHtml();
  $("#gdGroups", root).innerHTML = S.info.providers.length
    ? `<label class="gd-groups">${checkHtml(kept.allGroups, 'data-filter="allGroups"')}<span>Include groups I haven't picked</span></label>` : "";
  renderControls();
}
function groupsLabel() {
  const n = sentGroups().length;
  return n ? `Groups (${fmtInt(n)})` : "Groups";
}
const filtered = () => !!(kept.source || kept.collection || kept.favorites || kept.quality || kept.allGroups
  || (S.info && sentGroups().length));

// What the controls show of the state, in place: the focus stays on them.
function renderControls() {
  $(".gd-search", root).classList.toggle("filled", !!kept.q);
  $(".gd-toolbar > [data-clear]", root).disabled = !kept.q && !filtered();
  for (const b of $$("[data-toggle]", root)) b.setAttribute("aria-pressed", String(!!kept[b.dataset.toggle]));
  const groups = $("[data-groups]", root);
  if (groups && S.info) {
    groups.textContent = groupsLabel();
    groups.setAttribute("aria-pressed", String(sentGroups().length > 0));
  }
  for (const b of $$(".seg [data-view]", root)) {
    b.setAttribute("aria-pressed", String(b.dataset.view === kept.view));
    if (b.dataset.view === "airings") b.textContent = airingsLabel();
    if (b.dataset.view === "grid") b.textContent = S.narrow.matches ? "Now & next" : "Grid";
  }
}
// Where the hours asked for start, also before the answer and after a failure.
function shownStart() {
  if (S.grid.when === S.when) return S.grid.start;
  if (S.when.day) return secOf(S.when.day, S.when.time);
  const now = nowSec();
  return S.when.start ?? now - clockOf(now).slice(3) % 30 * 60 - now % 60;
}
// Airings are at any time: there the menus and arrows are off.
function renderTime() {
  if (!S.grid) return;
  const at = shownStart(), day = dayOf(at), list = days(), today = list[0].day, clock = clockOf(at), off = kept.view === "airings";
  S.today = today;
  const jump = $("[data-now]", root);
  if (jump) {
    jump.disabled = false;
    jump.setAttribute("aria-pressed", String(!off && unpinned(S.when)));
  }
  if (!list.some((d) => d.day === day)) list.unshift({ day, text: calendarText(at, S.info.zone) });   // midnight passed
  const set = (sel, options, value) => {
    const el = $(sel, root), html = options.map(([v, text]) => `<option value="${esc(v)}">${esc(text)}</option>`).join("");
    if (el.innerHTML !== html) el.innerHTML = html;
    el.value = value;
    el.disabled = off;
  };
  set("#gdDay", list.map((d) => [d.day, d.text]), day);
  set("#gdTime", [["", "Now"], ...menuTimes()], clock);
  $(".gd-prev", root).disabled = off || day < today || (day === today && clock === "00:00");
  $(".gd-next", root).disabled = off || dayOf(at + HOURS * 3600) > list[list.length - 1].day;
}
// [["00:00", "12:00 AM"], ...]: the half hours of any day.
function menuTimes() {
  return slots(0, 86400).map((t) => [format(t, "UTC", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }), timeText(t, "UTC")]);
}
function move(by) {
  const to = shownStart() + by * HOURS * 3600, today = dayOf(nowSec());
  goTo(dayOf(to) < today ? { day: today, time: "00:00" } : { start: to });      // today is the first day there is
}

// ---------- Channels and programs ----------
const channelText = (row) => [row.number, row.name].filter(Boolean).join(" ");
const titleText = (p) => [p.title, p.subtitle].filter(Boolean).join(": ");
// What can be done with a provider's stream, {action: [label, icon]}.
const ACTIONS = { add: ["Add channel", "plus"], on: ["Turn on", "power"], backup: ["Add as backup", "layers"] };
const actionsOf = (row) => (row.kind !== "stream" || row.state === "added" || !can("manager") ? [] : [row.state === "off" ? "on" : "add", "backup"]);
function actionsHtml(row, inGrid) {
  const names = actionsOf(row);
  return !names.length ? "" : `<div class="gd-acts">${names.map((name) => {
    const [label, art] = ACTIONS[name], attrs = `data-action="${name}" aria-label="${esc(`${label}: ${row.state === "off" && name === "on" ? row.channel_name : row.name}`)}"`;
    return inGrid ? `<button class="gd-act" tabindex="-1" title="${label}" ${attrs}>${icon(art)}</button>` : `<button class="btn btn-sm" ${attrs}>${label}</button>`;
  }).join("")}</div>`;
}
// The play button of a row that has something to play: it opens the Watch dialog and plays.
function playHtml(row, inGrid) {
  if (!row.plays) return "";
  const attrs = `data-watch title="Watch" aria-label="${esc(`Watch ${channelText(row)}`)}"`;
  return inGrid ? `<button class="gd-act gd-play" tabindex="-1" ${attrs}>${icon("play")}</button>`
    : `<button class="btn btn-ghost btn-icon btn-sm gd-play" ${attrs}>${icon("play")}</button>`;
}
// The channel of a grid row, of the now and next list and of a place to watch. updateRow draws it again in its
// element, which has the row's key.
const keyAttrs = (row) => `data-key="${esc(row.key)}" tabindex="-1"`;
const placeHtml = (row) => `<div class="gd-place" ${keyAttrs(row)}>${channelHtml(row)}</div>`;
function channelHtml(row, inGrid = false) {
  const on = row.channel_name, state = {       // of a provider's stream. The name can be cut off, so it is last
    added: on ? `Added to ${on}` : "Added", off: on ? `Added, turned off: ${on}` : "Added, turned off" }[row.state];
  const src = rowLogo(row);
  return `${src ? logoHtml(src) : logo("", row.name, "gd-logo")}<div class="gd-ch" data-pop="${esc(channelText(row))}" data-pop-sub="${esc([row.source_name, row.group, state].filter(Boolean).join(", "))}">
    <div class="gd-ch-name ellip">${row.number ? `<span class="num gd-num">${esc(row.number)}</span> ` : ""}${esc(row.name)}</div>
    <div class="gd-ch-meta"><span class="ellip">${esc(row.feed || (row.kind === "stream" && row.group ? `${row.fc ? "FC" : row.source_name} - ${row.group}` : row.source_name))}</span>${row.how === "name" ? `<span class="gd-tag">matched by name</span>` : row.how === "fastchannels" ? `<span class="gd-tag">guide from FastChannels</span>` : ""}${state ? `<span class="gd-tag gd-${row.state} ellip">${esc(state)}</span>` : ""}</div></div>${playHtml(row, inGrid)}${actionsHtml(row, inGrid)}`;
}
// What the details need, on everything that opens them.
const programAttrs = (key, p) => `data-program data-row="${esc(key)}" data-start="${esc(p.start)}" data-title="${esc(p.title)}" data-subtitle="${esc(p.subtitle)}"`;
// Two programs of a channel can have one start. The browser makes every line end in an attribute "\n".
const sameText = (a, b) => a === (b || "").replace(/\r\n?/g, "\n");
const sameWords = (a, b) => a.title === b.title && (a.subtitle || "") === (b.subtitle || "");
// The other programs a row has at the start of one. Only the first is drawn: the details have the others.
const alsoAt = (row, p) => (row?.programs || []).filter((o, i, all) => o.start === p.start && !sameWords(o, p) && all.findIndex((x) => x.start === o.start && sameWords(x, o)) === i);
const alsoText = (row, p) => { const n = alsoAt(row, p).length; return n ? `${n} more at this time` : ""; };
const isProgram = (d, p) => Number(d.start) === Number(p.start) && sameText(d.title, p.title) && sameText(d.subtitle, p.subtitle);
const emptyText = (row) => (row.how ? "Nothing listed at this time" : "No guide");

// Programs as they are drawn: cut where the next one starts, none shorter than can be clicked, none over another.
function laidOut(programs, start, stop) {
  const cells = programs.filter((p, i) => p.start < stop && (!i || p.start !== programs[i - 1].start))   // one listed twice
    .map((p, i, all) => {
      const liveUntil = Math.min(p.stop, all[i + 1]?.start ?? p.stop);
      return { ...p, liveUntil, to: Math.min(liveUntil, stop) };
    }).filter((p) => p.to > start);
  const least = Math.min(LEAST, (stop - start) / cells.length);
  let edge = start;
  for (const c of cells) {
    c.from = Math.max(c.start, edge);
    edge = c.to = Math.max(c.to, c.from + least);
  }
  edge = stop;
  for (const c of cells.reverse()) {        // short ones at the end were pushed out of it: back, from the last one
    c.to = Math.min(c.to, edge);
    edge = c.from = Math.max(start, Math.min(c.from, c.to - least));
  }
  return cells.reverse();
}
// A program in the grid. From laidOut it has the place to draw (from, to) and its row; else it is clipped to the window.
function cellHtml(p, start, stop) {
  const from = p.from ?? Math.max(p.start, start), to = p.to ?? Math.min(p.stop, stop);
  const pct = (sec) => Number((sec / (stop - start) * 100).toFixed(3));
  const also = alsoText(p.row, p), when = [spanText(p), also].filter(Boolean).join(", ");
  const label = [titleText(p), when, p.row && channelText(p.row)].filter(Boolean).join(", ");
  return `<div class="gd-cell" role="gridcell" style="left:${pct(from - start)}%;width:${pct(to - from)}%">
    <button class="gd-prog" data-stop="${esc(p.liveUntil ?? p.stop)}" tabindex="-1" ${programAttrs(p.row?.key, p)} aria-label="${esc(label)}" data-pop="${esc(titleText(p))}" data-pop-sub="${esc(when)}">
      ${p.start < start ? `<span class="gd-earlier">${icon("chevron")}</span>` : ""}<span class="gd-prog-text"><span class="gd-title ellip">${esc(p.title)}</span><span class="gd-sub ellip">${esc(also || p.subtitle || spanText(p))}</span></span></button></div>`;
}
function rowHtml(row, start, stop) {
  const cells = laidOut(row.programs, start, stop);
  return `<div class="gd-row" role="row"><div class="gd-channel" role="rowheader" ${keyAttrs(row)}>${channelHtml(row, true)}</div>
    <div class="gd-track" role="presentation">${cells.map((p) => cellHtml({ ...p, row }, start, stop)).join("")
      || `<div class="gd-none" role="gridcell"><span>${emptyText(row)}</span></div>`}</div></div>`;
}
// A channel with what is on at a time and what comes after it. With a search, also the program it was found by when
// that is neither.
function nowNextHtml(row, at) {
  const on = onNow(row, at), next = row.programs.find((p) => p.start > at);
  const later = !on?.hit && !next?.hit && row.programs.find((p) => p.hit && p.start > at);
  const now = nowSec(), live = onNow(row, now);
  const isNow = Math.abs(at - now) < 90;
  const when = (p) => [spanText(p), alsoText(row, p)].filter(Boolean).join(", ");
  const line = (label, p) => `<div class="gd-nn${p && p === live ? " on-air" : ""}"><span class="gd-nn-when">${esc(label)}</span>${p
    ? `<button class="gd-nn-prog" ${programAttrs(row.key, p)} aria-label="${esc(`${titleText(p)}, ${when(p)}, ${channelText(row)}`)}"><span class="gd-title ellip">${esc(titleText(p))}</span><span class="gd-sub">${esc(when(p))}</span></button>`
    : `<span class="gd-nn-none">Nothing listed</span>`}</div>`;
  return `<li class="gd-item">${placeHtml(row)}${on || next
    ? line(isNow ? "Now" : timeText(at, S.info.zone), on) + (next ? line("Next", next) : "") + (later ? line("Later", later) : "")
    : `<div class="gd-nn-none gd-nn-empty">${emptyText(row)}</div>`}</li>`;
}

const PLACES = [["yours", "On your channels"], ["dvr", "In Channels DVR"], ["providers", "Available from providers"]];
function airingHtml(a) {
  const open = programAttrs(a.row, a), when = `${dayText(a.start)}, ${spanText(a)}`;
  return `<li class="gd-airing"><div class="gd-when"><b>${esc(dayText(a.start))}</b><span>${esc(spanText(a))}</span>${a.start <= nowSec() && nowSec() < a.stop ? `<span class="badge badge-accent">On now</span>` : ""}</div>
    <div class="gd-what"><h3><button class="gd-link" ${open} aria-label="${esc(`${titleText(a)}, ${when}`)}">${esc(a.title)}</button></h3>
      ${a.subtitle ? `<p class="gd-episode">${esc(a.subtitle)}</p>` : ""}${a.desc ? `<p class="gd-desc">${esc(a.desc)}</p>` : ""}
      ${placesHtml(a)}</div></li>`;
}
// The places to watch an airing. A list has the first ones, the details have them all.
function placesHtml(a) {
  return `<div class="gd-places">${PLACES.filter(([key]) => a.places[key].length).map(([key, heading]) => {
    const left = a.counts[key] - a.places[key].length;
    return `<div><h4>${heading}</h4><ul>${a.places[key].map((row) => `<li>${placeHtml(row)}</li>`).join("")}</ul>${left > 0
      ? `<button class="gd-link small" ${programAttrs(a.row, a)} aria-label="${esc(`and ${fmtInt(left)} more, ${heading}: ${a.title}`)}">and ${fmtInt(left)} more</button>` : ""}</div>`;
  }).join("")}</div>`;
}

// ---------- Dialogs ----------
// A dialog of this page. openModal gives the focus back to what opened it, unless that was drawn anew meanwhile.
function openDialog({ onClose, ...options }) {
  const opener = document.activeElement, place = opener.closest("[data-key]");
  const m = openModal({ ...options, onClose() {
    S?.dialogs.delete(m);
    onClose?.();
    if (root && !opener.isConnected) refocus(opener, place);
  } });
  S.dialogs.add(m);
  return m;
}
// The groups to show: those offered now, under your channels and each provider. Apply keeps the ticked groups it did
// not show (another provider's, or unpicked ones).
function groupsDialog() {
  const offered = offeredGroups(), ticked = new Set(sentGroups());
  const names = Object.fromEntries(S.info.providers.map((p) => [p.id, p.name]));
  const m = openDialog({
    title: "Groups",
    body: `<p class="muted small" style="margin-bottom:12px">Show only the channels and streams in the groups you tick.
      Channels DVR channels have no group and are left out while one is ticked.</p>
      <div class="row row-wrap" style="margin-bottom:12px">
        <label class="search" style="flex:1;min-width:180px"><span class="sr-only">Search groups</span>${icon("search")}<input class="input" data-q placeholder="Search groups" autofocus></label>
        <button class="btn btn-sm" data-all>Select all</button><button class="btn btn-sm" data-none>Select none</button></div>
      <div class="group-list" data-list></div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-apply>Apply</button>`,
  });
  const el = m.el, list = $("[data-list]", el);
  const shown = () => {
    const q = $("[data-q]", el).value.trim().toLowerCase();
    return q ? offered.filter((g) => g.name.toLowerCase().includes(q)) : offered;
  };
  const draw = () => {
    const keep = list.scrollTop;
    let html = "", heading = null;
    for (const g of shown()) {
      const under = g.provider ? names[g.provider] || g.provider : "Your channels";
      if (under !== heading) html += `<div class="group-head">${esc(heading = under)}</div>`;
      html += `<label class="group-item gpick">${checkHtml(ticked.has(g.key), `data-g="${esc(g.key)}"`)}<span class="gname">${esc(g.name)}</span></label>`;
    }
    list.innerHTML = html || `<div class="empty" style="padding:28px"><p>${offered.length ? "No groups match." : "No groups here."}</p></div>`;
    list.scrollTop = keep;
  };
  draw();
  $("[data-q]", el).addEventListener("input", debounce(draw, 80));
  list.addEventListener("change", (e) => {
    const key = e.target.dataset.g;
    if (key == null) return;
    if (e.target.checked) ticked.add(key);
    else ticked.delete(key);
  });
  $("[data-all]", el).onclick = () => { shown().forEach((g) => ticked.add(g.key)); draw(); };
  $("[data-none]", el).onclick = () => { shown().forEach((g) => ticked.delete(g.key)); draw(); };
  $("[data-apply]", el).onclick = () => {
    kept.groups = mergeGroups(kept.groups, offered.map((g) => g.key), offered.map((g) => g.key).filter((k) => ticked.has(k)));
    saveGroups();
    m.close();
    renderControls();
    load();
  };
}
// To what is now in the place of a button that is gone. `place` is the element with the row's key that it was in.
function refocus(button, place) {
  const d = button.dataset, dialog = place?.isConnected && place.closest(".modal");
  if (dialog) return focusOn($("button", place) || $("[data-close]", dialog));      // Tab stays in it only from a control
  if (place && !place.isConnected) place = $$("[data-key]", root).find((x) => x.dataset.key === place.dataset.key);
  const same = d.row && $$("[data-program]", root).find((x) => x.dataset.row === d.row && isProgram(d, x.dataset));
  const to = same || (place?.matches(".gd-channel") ? nearestButton(place.parentElement) : place);
  focusOn(to || $("#gdBox", root));
}
// The first button of a grid row. Without one, of the next row that has one, else of the one before.
function nearestButton(row) {
  const rows = $$(".gd-row", root), at = rows.indexOf(row);
  for (const r of [...rows.slice(at), ...rows.slice(0, at).reverse()]) if ($("button", r)) return $("button", r);
  return null;
}
// busy(), for a button that has the focus: it loses it while it is disabled.
async function run(button, fn) {
  const had = document.activeElement, place = had.closest("[data-key]");
  await busy(button, fn);
  if (!root || document.activeElement !== document.body) return;
  if (had.isConnected) had.focus({ preventScroll: true });
  else refocus(had, place);
}
const waitHtml = `<div class="gd-wait" role="status"><span class="sr-only">Loading</span><span class="skel"></span><span class="skel"></span><span class="skel"></span></div>`;
function problemHtml(title, text, button = "") {
  return `<div class="callout gd-error">${icon("alert")}<div><b>${esc(title)}</b> ${esc(text.charAt(0).toUpperCase() + text.slice(1))}</div>${button}</div>`;
}
// What a dialog needs from the server, with Try again when it fails. Undefined when the dialog was closed meanwhile, or
// when `alive` says the answer is not wanted any more. `draw` puts what is shown until then in `place`, the dialog's
// own HTML or a part of it.
async function askFor(m, request, title, draw = (html) => html, place = m.body, alive = () => true) {
  const gone = () => m.closed || !alive();
  for (;;) {
    place.innerHTML = draw(waitHtml);
    try {
      const got = await request();
      return gone() ? undefined : got;
    } catch (e) {
      if (gone()) return undefined;
      place.innerHTML = draw(problemHtml(title, e.message, `<button class="btn btn-sm" data-again>Try again</button>`));
      await new Promise((resolve) => { $("[data-again]", place).onclick = resolve; });
      if (gone()) return undefined;
      $("[data-close]", m.el).focus();        // the button goes away
    }
  }
}

// The program of a button in the list on screen.
function shownProgram(d) {
  const programs = kept.view === "grid" ? S.grid.rows.find((r) => r.key === d.row).programs : S.airings.items.filter((a) => a.row === d.row);
  return programs.find((p) => isProgram(d, p));
}
// The other programs of the channel at that start, each opens its own details.
const alsoHtml = (also) => (!also.length ? "" : `<div class="gd-also"><h4>Also listed on this channel at this time</h4><ul>${also.map((p, i) =>
  `<li><button class="gd-link" data-also="${i}">${esc(titleText(p))}</button></li>`).join("")}</ul></div>`);

// ---------- Watch ----------
// The Watch dialog, top to bottom: Prev and Next through the list on screen, the row, its program, what it can play,
// the buttons, the player, how it plays and the Stats, then the program's other places. On a wide screen, while the
// player is in it, the player and its lines stand beside the rest (app.css), so it is seen without scrolling. Its
// parts are drawn one by one: the player's element stays where it is, so what plays never restarts.
const WATCH_PARTS = ["head", "now", "feeds", "buttons"];
const watchBody = () => `<div class="gd-w"><div class="gd-w-steps" data-part="steps"></div>
  <div class="gd-w-cols"><div class="gd-w-main"><div class="gd-w-slot" data-slot></div>
  <p class="gd-w-how small"><span data-how></span><button class="btn btn-ghost btn-sm" data-stats aria-expanded="false">Stats</button></p>
  <div class="gd-w-stats small" data-panel role="status" hidden></div></div>
  <div class="gd-w-side">
  <button class="btn gd-browse" data-browse aria-expanded="false">${icon("guide")}Quick Guide</button>
  <div class="gd-quick" role="group" aria-label="Quick Guide" hidden></div>
  ${WATCH_PARTS.map((name) => `<div class="gd-w-${name}" data-part="${name}"></div>`).join("")}</div></div>
  <div class="gd-w-more" data-part="more"></div></div>`;
const part = (W, name) => $(`[data-part="${name}"]`, W.m.body);
const isLive = () => !!S.player && ["loading", "playing"].includes(S.player.state);
const playingFeed = (W) => (isLive() && S.playing?.key === W.key ? S.playing.feed : -1);
// As in the grid, a later start ends an overlapping listing. Keep the first of equal starts.
function onNow(row, at = nowSec()) {
  let current = null;
  for (const p of row?.programs || []) {
    if (p.start > at) break;
    if (!current || p.start > current.start) current = p;
  }
  return current && current.stop > at ? current : null;
}
const rowOf = (key) => shownRows().find((r) => r.key === key) || null;

// The list the dialog steps through: the grid's rows or the airings, as on screen.
const stepItems = () => (kept.view === "grid" ? S.grid?.rows : S.airings?.items) || [];
function positionOf(W) {
  const items = stepItems();
  if (kept.view === "grid") return items.findIndex((r) => r.key === W.key);
  const p = W.program, at = p ? items.findIndex((a) => a.row === W.from && a.start === p.start && sameWords(a, p)) : -1;
  return at >= 0 ? at : items.findIndex((a) => a.row === W.key || Object.values(a.places || {}).flat().some((r) => r.key === W.key));
}
function stepsHtml(W) {
  const items = stepItems(), at = positionOf(W), list = S[kept.view];
  if (at < 0 || !list) return "";
  return `<button class="btn btn-sm gd-w-prev" data-step="-1" ${at ? "" : "disabled"}>${icon("chevron")}Prev</button>
    <span class="gd-w-pos">${fmtInt(at + 1)} of ${esc(totalText(list))}</span>
    <button class="btn btn-sm gd-w-next" data-step="1" ${at + 1 < items.length ? "" : "disabled"}>Next${icon("chevron")}</button>`;
}
// Prev and Next again when the list on screen changed under the open dialog.
function drawSteps() {
  if (S.watch) redraw(part(S.watch, "steps"), stepsHtml(S.watch), "step");
}
// A part of the dialog drawn anew. The focus stays on the button it was on, by its data-<name>.
function redraw(el, html, name) {
  const at = document.activeElement?.dataset?.[name];
  el.innerHTML = html;
  if (at !== undefined) ($(`[data-${name}="${at}"]`, el) || $(`[data-${name}]:not([disabled])`, el))?.focus();
}
const rowLogo = (row) => String(row.key).startsWith("c:") ? cached(row.logo) : row.logo;
const rowHead = (row) => ({ name: row.name, logo: rowLogo(row), line: [row.source_name, row.group].filter(Boolean).join(" · ") });
// What is on: the program the dialog was opened for, with "Live now" while it airs. A row with no guide says so.
function cardHtml(p, row) {
  if (!p) return `<p class="muted">${row ? emptyText(row) : "No guide"}</p>`;
  const now = nowSec(), picture = /^(https?:\/\/|\/)/i.test(p.image || "")
    ? `<span class="gd-picture"><img src="${esc(p.image)}" alt="" decoding="async" referrerpolicy="no-referrer" data-fb=""></span>` : "";
  return `<div class="gd-about">${picture}<div>${p.start <= now && p.stop > now ? `<span class="badge badge-accent gd-live">Live now</span>` : ""}
    <h3 class="gd-w-title">${esc(p.title)}</h3><p class="gd-at"><b>${esc(dayText(p.start))}</b> <span>${esc(spanText(p))}</span></p>
    ${p.subtitle ? `<p class="gd-episode">${esc(p.subtitle)}</p>` : ""}${p.desc ? `<p class="gd-text">${esc(p.desc)}</p>` : ""}</div></div>`;
}
function feedsHtml(W) {
  const { feeds } = W.info, on = playingFeed(W);
  if (!feeds.length) return `<p class="muted">${W.info.gone ? "This row is no longer in the guide." : "There is nothing to play here."}</p>`;
  return `<h4>Feeds</h4><ul class="gd-w-list">${feeds.map((f) => `<li><button class="gd-w-feed" data-feed="${f.index}" aria-pressed="${f.index === W.feed}"${f.index === on ? ` aria-current="true"` : ""}>
      <span class="gd-w-label">${esc(f.label)}</span><span class="gd-w-detail">${esc(f.detail)}</span>${f.index === on ? `<span class="badge badge-accent">Playing</span>` : ""}</button>
      ${f.one_line ? `<p class="gd-note small">While this plays, a TV or recording on another channel of ${esc(providerOf(feeds, f) || "this provider")} may not get a line.</p>` : ""}</li>`).join("")}</ul>`;
}
// Play here, Full screen, Dock, Open in new tab, Open in VLC, Close. Off until the feeds are known; a row with none
// has only Close.
function buttonsHtml(W) {
  const close = `<button class="btn btn-sm" data-close>Close</button>`;
  if (W.info && !W.info.feeds.length) return close;
  const off = W.info ? "" : " disabled", vlc = W.info ? `href="${esc(routes.watchM3u({ row: W.key, ...feedIdent(W.info.feeds[W.feed]) }))}" download` : `aria-disabled="true"`;
  return `<button class="btn btn-primary btn-sm" data-do="play"${off}>${icon("play")}Play here</button>
    <button class="btn btn-sm" data-do="full"${off}>Full screen</button>
    <button class="btn btn-sm" data-do="dock"${off}>Dock</button>
    <button class="btn btn-sm" data-do="tab"${off}>Open in new tab</button>
    <a class="btn btn-sm" data-do="vlc" ${vlc}>Open in VLC</a>${close}`;
}
function statsHtml(s) {
  const rows = [["Resolution", s.width && s.height ? `${s.width} × ${s.height}` : ""], ["Frame rate", s.fps ? `${Math.round(s.fps * 100) / 100} fps` : ""],
    ["Video", codecName(s.video)], ["Audio", s.audio === null ? "" : s.audio ? "AAC stereo, from the source's sound" : "None in the source"],
    ["Bitrate", `${fmtInt(s.kbps)} kb/s`], ["Buffer", `${s.buffer} s`], ["Dropped frames", fmtInt(s.dropped)]];
  return `<dl>${rows.map(([k, v]) => `<div><dt>${k}</dt><dd>${esc(v || "Not known yet")}</dd></div>`).join("")}</dl>`;
}

// Open the Watch dialog for a row, about `program` (null: what is on now) and playing at once with `play`. `from` is
// the row whose airing the program is, when that is another one (a place of an airing). `fromDock`: the dock's Open,
// which takes the player back into the dialog; anything else leaves a docked player where it is.
function watchDialog(key, program = null, { play = false, from = key, fromDock = false } = {}) {
  S.watch?.m.close();
  const W = { key: null, from, program: null, info: null, feed: 0, stats: false, infoTurn: 0, detailTurn: 0, also: [] };
  W.m = openDialog({
    title: "Watch", wide: true, body: watchBody(), onClose: () => closedWatch(W),
    onEscape() {
      if ($(".gd-quick", W.m.body).hidden) return false;
      browse(W, false);
      return true;
    },
  });
  S.watch = W;
  const toggle = $("[data-browse]", W.m.body);
  if (toggle) toggle.hidden = !S.grid?.rows.some((r) => r.plays);
  $("[data-close]", W.m.el).setAttribute("autofocus", "");       // not an action, however soon they come
  W.m.el.addEventListener("click", (e) => onWatchClick(W, e));
  showRow(W, key, program, { play, from, fromDock });
  return W;
}
// Browse the loaded grid without tuning a preview or reserving another provider line.
function quickHtml(W) {
  const now = nowSec(), rows = (S.grid?.rows || []).filter((r) => r.plays);
  const liveWindow = S.grid && S.grid.start <= now && now < S.grid.stop;
  const previous = S.lastChannel === W.key ? S.previousChannel : S.lastChannel;
  const last = rows.find((r) => r.key === previous && r.key !== W.key);
  const pick = (row) => {
    const p = liveWindow && onNow(row), next = liveWindow && row.programs?.find((x) => x.start > now);
    const end = p && Math.min(p.stop, next?.start ?? p.stop);
    const progress = p ? Math.floor(100 * (now - p.start) / (end - p.start)) : 0;
    return `<button data-tune="${esc(row.key)}" aria-current="${row.key === W.key}">
      <strong>${esc(channelText(row))}</strong>
      ${p ? `<span>${esc(titleText(p))} · ${Math.ceil((end - now) / 60)} min left</span>
        <span class="gd-progress" aria-hidden="true" style="--elapsed:${progress}%"></span>` : ""}
      ${next ? `<small>${esc(dayText(next.start))} ${esc(timeText(next.start, S.info.zone))} · ${esc(titleText(next))}</small>` : ""}
    </button>`;
  };
  return (last ? `<div class="stat-label">Last channel</div>${pick(last)}` : "") +
    `<div class="stat-label">Channels in view</div>` + rows.filter((r) => r !== last).map(pick).join("");
}
function browse(W, open, restoreFocus = true) {
  const toggle = $("[data-browse]", W.m.body), list = $(".gd-quick", W.m.body);
  toggle.setAttribute("aria-expanded", String(open));
  W.pendingTune = null;
  list.removeAttribute("aria-busy");
  W.browsing = open;
  list.hidden = !open;
  if (open) {
    list.innerHTML = quickHtml(W);
    list.querySelector("button")?.focus();
  } else {
    list.innerHTML = "";
    if (restoreFocus) toggle.focus();
  }
}

// Resolve the new channel before leaving the current one. A later choice or Escape cancels the switch.
async function tuneFromGuide(W, key) {
  if (W.key === key) {
    browse(W, false);
    showRow(W, key, null, { play: true });
    return;
  }
  if (W.pendingTune?.key === key) return;
  const pending = { key };
  W.pendingTune = pending;
  const list = $(".gd-quick", W.m.body);
  list.setAttribute("aria-busy", "true");
  let info, failure;
  try { info = await api.guideWatch(key); } catch (error) { failure = error; }
  if (S?.watch !== W || W.pendingTune !== pending) return;
  if (!info?.feeds?.length) {
    W.pendingTune = null;
    list.removeAttribute("aria-busy");
    if (failure) return toastError("Could not switch channels", failure);
    toast("Could not switch channels", "No feed was available. Try again.", "bad");
    return;
  }
  browse(W, false);
  if (S.playerAt === W) stopPlayer();
  showRow(W, key, null, { play: true, info });
}

function onWatchClick(W, e) {
  const find = (sel) => e.target.closest(sel);
  let b;
  if ((b = find("[data-browse]"))) browse(W, b.getAttribute("aria-expanded") !== "true");
  else if ((b = find("[data-tune]"))) tuneFromGuide(W, b.dataset.tune);
  else if ((b = find("[data-also]"))) showRow(W, W.key, W.also[b.dataset.also], { from: W.from });
  else if ((b = find("[data-step]"))) {
    if (W.browsing) browse(W, false, false);
    step(W, Number(b.dataset.step));
  } else if ((b = find("[data-feed]"))) startPlay(W, Number(b.dataset.feed));
  else if ((b = find("[data-stats]"))) {
    W.stats = !W.stats;
    b.setAttribute("aria-expanded", String(W.stats));
    $("[data-panel]", W.m.body).hidden = !W.stats;
    watchClock();
  } else if ((b = find("[data-watch]"))) showRow(W, b.closest("[data-key]").dataset.key, W.program, { play: true, from: W.from });
  else if ((b = find("[data-action]"))) act(b);
  else if ((b = find("[data-do]"))) {
    const what = b.dataset.do;
    if (what === "play") startPlay(W, W.feed);
    else if (what === "full") {
      startPlay(W, W.feed);
      S.player?.fullscreen();         // in the click: browsers allow full screen only there
    } else if (what === "dock") toDock(W);
    else if (what === "tab") {
      stopPlayer();                   // one stream per viewer: the tab takes over
      const feed = W.info?.feeds[W.feed];
      if (feed) window.open(`#/watch/${encodeURIComponent(W.key)}?${Object.entries(feedIdent(feed)).map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join("&")}`, "_blank");
    }
  }
}
// Show another row, or another program of the row, in the open dialog.
function showRow(W, key, program, { play = false, from = key, fromDock = false, info = null } = {}) {
  const same = W.key === key, row = rowOf(key);
  Object.assign(W, { key, from, program: program || (from === key ? onNow(row) : null) });
  W.also = W.program && kept.view === "grid" ? alsoAt(S.grid?.rows.find((r) => r.key === from), W.program) : [];
  drawSteps();
  W.wantPlay = play || (same && W.wantPlay);        // when the feeds come
  if (!same) {
    W.info = null;
    W.feed = S.playing?.key === key ? S.playing.feed : 0;
    part(W, "head").innerHTML = row ? headHtml(rowHead(row)) : "";
    part(W, "buttons").innerHTML = buttonsHtml(W);
  }
  if (fromDock && S.playerAt === "dock" && S.playing?.key === key) placePlayer(W);        // back from the dock: it plays on
  if (info) { W.infoTurn++; showFeeds(W, info); }
  else if (!same) loadWatch(W);
  else if (play && W.info) startPlay(W, W.feed);
  loadDetails(W);
  watchClock();
}
// Prev and Next. What plays stops; the next row plays only when something was playing.
function step(W, by) {
  const items = stepItems(), item = items[positionOf(W) + by];
  if (!item) return;
  const playing = (S.playerAt === W && isLive()) || W.wantPlay;      // a row stepped to while playing, its feeds not in yet
  if (S.playerAt === W && isLive()) stopPlayer();
  if (positionOf(W) + by + 2 >= items.length) loadMore(kept.view);
  if (kept.view === "grid") showRow(W, item.key, null, { play: playing });
  else showRow(W, item.row, item, { play: playing });
}
// The row's name and feeds from coax.
async function loadWatch(W) {
  const key = W.key, turn = ++W.infoTurn, feeds = part(W, "feeds");
  const request = () => api.guideWatch(key).catch((e) => {
    if (e.status === 404) return null;
    throw e;
  });
  const info = await askFor(W.m, request, "Could not load what this row plays.", (html) => html, feeds, () => W.infoTurn === turn && W.key === key);
  if (info === undefined) return;
  showFeeds(W, info);
}
function showFeeds(W, info) {
  const key = W.key;
  W.info = info || { gone: true, feeds: [] };
  if (info) part(W, "head").innerHTML = headHtml({ ...info, logo: rowLogo({ key, logo: info.logo }) });
  W.feed = Math.min(W.feed, Math.max(0, W.info.feeds.length - 1));
  drawFeeds(W);
  part(W, "buttons").innerHTML = buttonsHtml(W);
  if (W.wantPlay && W.info.feeds.length) startPlay(W, W.feed);
}
// The program's details and every place to watch it.
async function loadDetails(W) {
  const turn = ++W.detailTurn, { from, program, also } = W, card = part(W, "now"), more = part(W, "more");
  S.details = null;
  card.innerHTML = cardHtml(program, rowOf(from));
  if (!program) {
    more.innerHTML = "";
    return;
  }
  const values = S[kept.view]?.values || filterValues();      // of the list on screen: a search may be typed and not asked yet
  const request = () => api.guideAiring({ ...values, row: from, start: program.start, title: program.title, subtitle: program.subtitle }).catch((e) => {
    if (e.status === 404) return null;
    throw e;
  });
  let airing, acted;
  do {            // again when an action was done meanwhile: it can be from before
    acted = S.acted;
    airing = await askFor(W.m, request, "Could not load the details.", (html) => alsoHtml(also) + html, more, () => W.detailTurn === turn);
  } while (airing && S.acted !== acted);
  if (airing === undefined) return;
  const at = document.activeElement.dataset?.also;
  if (!airing) more.innerHTML = `<p>This program is no longer in the guide.</p>${alsoHtml(also)}`;
  else {
    S.details = airing;
    card.innerHTML = cardHtml(airing, rowOf(from));
    more.innerHTML = alsoHtml(also) + placesHtml(airing);
  }
  if (at !== undefined) $(`[data-also="${at}"]`, more)?.focus();        // it was drawn anew
}
function drawFeeds(W) {
  if (W.info) redraw(part(W, "feeds"), feedsHtml(W), "feed");
}
function closedWatch(W) {
  if (!S) return;
  if (S.watch === W) S.watch = null;
  S.details = null;
  if (S.playerAt === W) {
    stopPlayer();
    S.playerAt = null;        // its element goes with the dialog
  }
}

// ---------- The player ----------
// One per page, made at the first play. Its element moves between the dialog and the dock: the same <video> plays on.
function startPlay(W, index) {
  const feeds = W.info?.feeds || [], feed = feeds[index];
  if (!feed) return;
  W.feed = index;
  W.wantPlay = false;
  if (!S.player) {
    S.player = createPlayer();
    S.player.onState(onPlayerState);
  }
  placePlayer(W);
  if (playingFeed(W) !== index) {
    S.playing = { key: W.key, feed: index, name: W.info.name };
    S.player.play({ row: W.key, feed: feedIdent(feed), provider: providerOf(feeds, feed) });
    // On a phone the player sits below the row and its feeds: bring it on screen.
    if (S.narrow.matches) $("[data-slot]", W.m.body)?.scrollIntoView?.({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  }
  drawFeeds(W);
  $('[data-do="vlc"]', part(W, "buttons"))?.setAttribute("href", routes.watchM3u({ row: W.key, ...feedIdent(feed) }));
  watchClock();
}
function placePlayer(to) {
  if (S.playerAt === to) return;
  const dock = $("#gdDock", root);
  if (to === "dock") {
    dock.innerHTML = dockHtml(S.playing?.name || "");
    $("[data-slot]", dock).append(S.player.el);
  } else $("[data-slot]", to.m.body).append(S.player.el);        // first, then the dock goes: the element never leaves the page
  S.playerAt = to;
  dock.hidden = to !== "dock";
  root.classList.toggle("gd-docked", to === "dock");          // on a phone the page leaves room under it for the dock
  if (to !== "dock") dock.innerHTML = "";
}
// The player goes to the corner of the page, playing this row, and the dialog closes.
function toDock(W) {
  startPlay(W, W.feed);
  if (!S.player) return;
  placePlayer("dock");
  W.m.close();
}
// The dock: what plays, Open (back into the dialog), Full screen and Close.
function dockHtml(name) {
  return `<div class="gd-dock-head"><span class="gd-dock-name ellip">${esc(name)}</span>
    <button class="btn btn-ghost btn-sm" data-dock="open">Open</button>
    <button class="btn btn-ghost btn-sm" data-dock="full">Full screen</button>
    <button class="btn btn-ghost btn-icon btn-sm" data-dock="close" aria-label="Close the player" title="Close">${icon("x")}</button></div>
    <div class="gd-dock-slot" data-slot></div>`;
}
function dockAction(what) {
  if (!S.player) return;
  if (what === "full") S.player.fullscreen();
  else if (what === "close") stopPlayer();
  else if (what === "open" && S.playing) watchDialog(S.playing.key, null, { fromDock: true });
}
// Stop what plays. The dock goes; in the dialog the player stays, with nothing in it.
function stopPlayer() {
  if (!S.player) return;
  S.player.stop();
  S.playing = null;
  if (S.playerAt === "dock") {
    const dock = $("#gdDock", root);
    dock.hidden = true;
    dock.innerHTML = "";
    root.classList.toggle("gd-docked", false);
    S.playerAt = null;
  }
  if (S.watch) drawFeeds(S.watch);
}
function onPlayerState() {
  if (S?.player?.state === "playing" && S.playing && S.lastChannel !== S.playing.key) {
    S.previousChannel = S.lastChannel;
    S.lastChannel = S.playing.key;
  }
  if (!S?.watch) return;
  drawFeeds(S.watch);
  watchClock();
}
// The line under the player and the Stats, each second while the Stats are open, and until coax says how it plays.
function watchClock() {
  clearTimeout(S.watchClock);
  const W = S.watch;
  if (!W) return;
  const here = S.playerAt === W && isLive(), s = here ? S.player.stats() : null;
  $("[data-how]", W.m.body).textContent = s?.how || "";
  if (W.stats) $("[data-panel]", W.m.body).innerHTML = s ? statsHtml(s) : `<p class="muted">Nothing is playing.</p>`;
  if (here && (W.stats || !s.how)) S.watchClock = setTimeout(watchClock, 1000);
}

// ---------- Adding a stream ----------
// Every row and place there is data of: one stream can be in the grid, in several airings and in the details.
function shownRows() {
  const airings = [...(S.airings?.items || []), ...(S.details ? [S.details] : [])];
  return [...(S.grid?.rows || []), ...airings.flatMap((a) => Object.values(a.places).flat())];
}
function act(button) {
  const { key } = button.closest("[data-key]").dataset, row = shownRows().find((r) => r.key === key);
  focusOn(button);
  if (button.dataset.action === "add") addDialog(row);
  else if (button.dataset.action === "backup") backupDialog(row);
  else if (!turningOn.has(row.channel_id)) run(button, () => turnOn(row));
}
// After an action: the row changes wherever it shows, and nothing else does. A new list can have it elsewhere, or only
// the channel it is on.
function updateRow(key, changes, newChannel = true) {
  invalidate("channels");
  if (!S) return;
  const rows = shownRows().filter((r) => r.key === key);
  for (const row of rows) Object.assign(row, changes);
  S.acted++;
  if (S.grid) S.grid.next = Math.max(0, S.grid.next - 1);      // the server's list can be a row shorter now
  if (S.airings) {
    delete S.airings.behind;
    S.airings.next = null;       // and this one by any number: the channel can have another guide
    if (newChannel && rows[0]?.channel_id) (S.airings.made ||= []).push(`c:${rows[0].channel_id}`);
  }
  for (const el of [root, ...[...S.dialogs].map((m) => m.el)].flatMap((x) => $$("[data-key]", x))) {
    if (el.dataset.key !== key) continue;
    const button = el.contains(document.activeElement) && document.activeElement;
    el.innerHTML = channelHtml(rows[0], el.matches(".gd-channel"));
    if (button && !button.isConnected) refocus(button, el);
  }
  enterCell();
}

// What to say when a lineup does not use the guide a channel gets (events.guide_source). With `event` the guide is one
// that coax writes itself, into every lineup that takes XMLTV.
function lineupNote(lineupGuide, guide, event) {
  const xmltv = event || guide.mode === "xmltv";
  const unused = xmltv ? lineupGuide === "gracenote" : lineupGuide === "xmltv" && !guide.xmltv_id;
  return unused ? `This lineup does not use ${xmltv ? "XMLTV guides" : "Gracenote stations"}, so the channel will have no guide there.` : "";
}
const streamOf = (row) => ({ provider: row.provider, stream_id: row.stream_id });
const streamHtml = (row) => `<p class="muted small gd-from">${esc(row.name)}, from ${esc(row.source_name)}</p>`;

async function addDialog(row) {
  const m = openDialog({ title: "Add channel", foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" type="submit" form="gdAdd" disabled>Add channel</button>` });
  const ask = () => api.guideAddOptions(streamOf(row));
  let options = await askFor(m, ask, "Could not load the choices.");
  if (!options) return;
  m.body.innerHTML = `<form id="gdAdd" class="stack">${streamHtml(row)}
    <div class="field"><label for="gdName">Name</label><input class="input" id="gdName" autocomplete="off" autofocus></div>
    <div class="field" id="gdLineupField"><label for="gdLineup">Lineup</label><select class="input" id="gdLineup"></select></div>
    <p class="muted small" id="gdNoLineup">No lineup is switched on. Check the Lineups page after you add the channel.</p>
    <div class="field"><label for="gdGuide">Guide</label><select class="input" id="gdGuide"></select></div>
    <p class="gd-note small" id="gdNote" role="status"></p><div class="gd-problem" role="alert"></div></form>`;
  const el = (sel) => $(sel, m.el), name = el("#gdName"), lineup = el("#gdLineup"), guide = el("#gdGuide"), button = el(".btn-primary");
  const chosen = () => ({ lineup: options.lineups.find((l) => l.id === lineup.value), guide: options.choices[guide.value].guide });
  const note = () => {
    const now = chosen();
    el("#gdNote").textContent = now.lineup ? lineupNote(now.lineup.guide, now.guide, options.event) : "";
  };
  // Draw the choices, and choose these where they are among them. Says whether the guide is.
  const fill = (lineupId, chosenGuide) => {
    const { lineups, choices } = options, at = choices.findIndex((c) => JSON.stringify(c.guide) === JSON.stringify(chosenGuide));
    lineup.innerHTML = lineups.map((l) => `<option value="${esc(l.id)}">${esc(l.name)}</option>`).join("");
    lineup.value = (lineups.find((l) => l.id === lineupId) || lineups.find((l) => l.default))?.id || "";
    el("#gdLineupField").hidden = !lineups.length;
    el("#gdNoLineup").hidden = lineups.length > 0;
    guide.innerHTML = choices.map((c, i) => `<option value="${i}">${esc(c.label)}</option>`).join("");
    guide.value = String(Math.max(at, 0));
    note();
    return at >= 0;
  };
  const problem = (text) => { el(".gd-problem").innerHTML = text && problemHtml("Could not add the channel.", text); };

  async function add() {
    const sent = chosen(), title = name.value.trim() || options.name;
    problem("");
    try {
      const made = await api.guideAdd({ ...streamOf(row), name: title, lineup: sent.lineup?.id || "", guide: sent.guide });
      invalidate("lineups");
      updateRow(row.key, { state: "added", channel_id: made.id, channel_name: title });
      toast(`Added ${title}.`, sent.lineup ? `It is in ${sent.lineup.name}.` : "", "ok");
      m.close();
    } catch (e) {
      if (e.status === 409 && e.body?.channel_id !== undefined) {
        const { state, channel_id, channel_name } = e.body;
        updateRow(row.key, { state, channel_id, channel_name });
        toast("This stream was added already", `It is on ${channel_name}${state === "off" ? ", which is turned off" : ""}.`);
        m.close();
      } else if (m.closed) toastError("Could not add the channel", e);
      else if (e.status === 400) await refused(e, sent.guide);
      else problem(e.message);
    }
  }
  // A guide or a lineup can be gone since the dialog was opened: the choices again, with what was typed and chosen.
  async function refused(e, sentGuide) {
    let same = true;
    try {
      const fresh = await ask();
      if (m.closed) return;
      options = fresh;
      same = fill(lineup.value, sentGuide);
    } catch {}                // what was refused is still worth saying
    problem(same ? e.message : "The guide choices changed. Check the guide, then add the channel again.");
  }

  name.value = options.name;
  fill();
  button.disabled = false;
  m.el.addEventListener("change", note);
  m.el.addEventListener("submit", (e) => {
    e.preventDefault();
    if (!button.disabled) run(button, add);
  });
  name.focus();
}

const fold = (text) => text.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();

async function backupDialog(row) {
  const m = openDialog({ title: "Add as backup", foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" type="submit" form="gdBackup" disabled>Add as backup</button>` });
  const got = await askFor(m, () => api.guideBackupTargets(streamOf(row)), "Could not load your channels.");
  if (!got) return;
  if (!got.channels.length) {
    m.body.innerHTML = `${streamHtml(row)}<p>There is no channel to add it to. Channels that are turned off are not listed.</p>`;
    return;
  }
  m.body.innerHTML = `<form id="gdBackup" class="stack">${streamHtml(row)}
    <p class="small">It goes last in the channel's streams. What is playing does not change.</p>
    <div class="search"><label class="sr-only" for="gdFind">Search your channels</label>${icon("search")}<input class="input" id="gdFind" placeholder="Search your channels" autocomplete="off" spellcheck="false" autofocus></div>
    <div class="result-list gd-targets" id="gdTargets" role="radiogroup" aria-label="Channel"></div><div class="gd-problem" role="alert"></div></form>`;
  const find = $("#gdFind", m.el), list = $("#gdTargets", m.el), button = $(".btn-primary", m.el);
  let chosen = null, sending = false;
  const ready = () => !!chosen && !sending;
  const showReady = () => { button.disabled = !ready(); };
  // A channel that the search hides is not chosen any more.
  const draw = () => {
    const words = fold(find.value).split(/\s+/).filter(Boolean);
    const found = got.channels.filter((c) => words.every((w) => fold(channelText(c)).includes(w)));
    if (!found.includes(chosen)) chosen = null;
    list.innerHTML = found.map((c) => `<label class="result"><input type="radio" name="gdTarget" value="${esc(c.id)}" ${c === chosen ? "checked" : ""}>
      <span class="r-main">${c.number ? `<span class="num gd-num">${esc(c.number)}</span> ` : ""}<span class="r-title">${esc(c.name)}</span></span>${c.reason ? `<span class="badge badge-accent">${esc(c.reason)}</span>` : ""}</label>`).join("")
      || `<p class="muted small">No channel matches.</p>`;
    showReady();
  };
  async function add(channel) {
    $(".gd-problem", m.el).innerHTML = "";
    try {
      await api.setChannelStreams(channel.id, [streamOf(row)], "append");
      // The answer's names can hold a login: the name is the one that was listed.
      updateRow(row.key, { state: "added", channel_id: channel.id, channel_name: channel.name }, false);
      toast(`Added as the last backup of ${channel.name}.`, "", "ok");
      m.close();
    } catch (e) {
      if (m.closed) toastError("Could not add the backup", e);
      else $(".gd-problem", m.el).innerHTML = problemHtml("Could not add the backup.", e.message);
    }
  }
  draw();
  find.addEventListener("input", draw);
  list.addEventListener("change", (e) => {
    chosen = got.channels.find((c) => String(c.id) === e.target.value);
    showReady();
  });
  m.el.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!ready()) return;
    const channel = chosen;             // another one can be chosen while this one is sent
    sending = true;
    await run(button, () => add(channel));
    sending = false;
    showReady();                        // run() turned the button on, and a search can have hidden the channel
  });
  find.focus();
}

// The channels that are being turned on. Each has a button in every place, and a new one when its row is drawn anew.
const turningOn = new Set();
async function turnOn(row) {
  const id = row.channel_id;
  turningOn.add(id);
  try {
    await api.updateChannel(id, { enabled: true });
    const others = S ? shownRows().filter((r) => r.channel_id === id && r.state === "off") : [];
    for (const key of new Set([row, ...others].map((r) => r.key))) updateRow(key, { state: "added" });
    toast(`Turned on ${row.channel_name}.`, "", "ok");
  } catch (e) {
    toastError(`Could not turn on ${row.channel_name}`, e);
  } finally {
    turningOn.delete(id);
  }
}

// ---------- Results ----------
// "300+" when the server has not counted further. Of nothing at all it cannot say how many there are.
const totalText = (list) => (!list.total && list.more ? "many" : fmtInt(list.total) + (list.more ? "+" : ""));
const airingsLabel = () => (S.airings && !isStale("airings") && searchText() ? `Airings (${totalText(S.airings)})` : "Airings");
const TOO_MANY = "Too many matches. Add another word or a filter.";

function airingsHtml() {
  if (!searchText()) return emptyState({ title: "Type something to search every guide.", text: "", art: "tv" });
  if (!S.airings) return S.failed.info === undefined && S.failed.airings === undefined ? loadingHtml() : "";
  const { items, more } = S.airings;
  if (items.length) return `<ol class="gd-airings" data-list>${items.map(airingHtml).join("")}</ol>`;
  return more ? emptyState({ title: TOO_MANY, text: "", art: "tv" })
    : emptyState({ title: "No airings found", text: "Nothing in the guides matches every word, now or later.", art: "tv" });
}
// The grid never draws more than its hours: a list for a narrow screen has more, until the answer for a wide one.
const shownStop = () => Math.min(S.grid.stop, S.grid.start + HOURS * 3600);
function gridHtml() {
  if (!S.grid) return S.failed.info === undefined && S.failed.grid === undefined ? loadingHtml() : "";
  const { rows, start } = S.grid, stop = shownStop();
  if (!rows.length) return noRowsHtml();
  if (S.narrow.matches) {
    const at = listTime();
    return `<ol class="gd-list" data-list>${rows.map((r) => nowNextHtml(r, at)).join("")}</ol>`;
  }
  const times = slots(start, stop);
  return `<div class="gd-table">
    <div class="gd-head"><div class="gd-corner"><span data-day aria-hidden="true">${esc(dayText(start))}</span>${resizeHtml()}</div>
      <div class="gd-times" aria-hidden="true">${times.map((t, i) => `<span style="left:${i / times.length * 100}%">${esc(timeText(t, S.info.zone))}</span>`).join("")}</div></div>
    <div role="grid" aria-label="Programs by channel and time. Arrow keys move between programs." data-list>${rows.map((r) => rowHtml(r, start, stop)).join("")}</div>
    <div class="gd-now" aria-hidden="true" hidden></div></div>`;
}
function noRowsHtml() {
  if (S.grid.values.q) {
    const other = S.airings?.total && !isStale("airings") ? `<button class="btn" data-view="airings">See ${totalText(S.airings)} at any time</button>` : "";
    return emptyState({ title: "Nothing found", text: "No channel, and no program in these hours, matches every word.", art: "tv", actions: other });
  }
  return filtered() ? emptyState({ title: "No channels", text: "No channel matches these filters.", art: "tv", actions: `<button class="btn" data-clear>Clear the filters</button>` })
    : emptyState({ title: "No channels yet", text: "Channels you add, and the streams of the provider groups you pick, show up here.", art: "tv",
        actions: can("manager") ? '<a class="btn btn-primary" href="#/channels">Set up channels</a>' : "" });
}
const loadingHtml = () => `<div class="gd-loading" aria-hidden="true">${Array.from({ length: 8 }, (_, i) => `<div><span class="skel" style="width:${110 + (i * 37) % 60}px"></span><span class="skel" style="flex:${1 + i % 3}"></span><span class="skel" style="flex:${2 + (i + 1) % 2}"></span></div>`).join("")}</div>`;

// A new answer, or none any more, for one of the two lists.
function render(kind, toTop = false) {
  renderControls();
  drawSteps();
  if (kind === "grid") renderTime();
  if (kind === kept.view) renderBody(toTop);
  else if (!S.grid?.rows.length) renderBody();      // it points to the airings
}
function renderBody(toTop = false) {
  const box = $("#gdBox", root), had = box.contains(document.activeElement) && document.activeElement !== box;
  const start = kept.view === "grid" ? S.grid?.start : null;
  const previous = S.drawnStart;
  S.drawnStart = start;
  box.innerHTML = (kept.view === "grid" ? gridHtml() : airingsHtml()) + `<div class="gd-end" id="gdEnd"></div>`;
  if (previous && start && previous !== start) {
    box.classList.toggle("earlier", start < previous);
    box.firstElementChild?.classList.add("gd-shift");
  }
  box.tabIndex = S.narrow.matches ? -1 : 0;       // there the page scrolls, not the box
  if (toTop) box.scrollTop = 0;
  if (had) box.focus({ preventScroll: true });
  enterCell();
  drawNow();
  watchEnd();
}
// The next page, under the rows that are there.
function renderMore(kind, added) {
  const list = $("[data-list]", root);
  if (kind === kept.view && list) {
    const at = kind === "grid" ? listTime() : 0;
    list.insertAdjacentHTML("beforeend", added.map((x) => (kind === "airings" ? airingHtml(x)
      : S.narrow.matches ? nowNextHtml(x, at) : rowHtml(x, S.grid.start, shownStop()))).join(""));
    enterCell();
    if (kind === "grid" && !S.narrow.matches) drawNow();
    watchEnd();
  }
  drawSteps();
}
// Ask for the next page when the end of the list is less than a screen away. Watched anew after every page: the
// observer only tells of a change, and a short page leaves the end where it was.
function watchEnd() {
  S.observer?.disconnect();
  const end = $("#gdEnd", root), list = S[kept.view], shown = kept.view === "grid" || searchText() ? countOf(kept.view) : 0;
  const more = shown > 0 && hasMore(kept.view);
  end.innerHTML = isStale(kept.view) ? "" : list?.pageFailed ? `Could not load more. <button class="btn btn-sm" data-more>Try again</button>`
    : more ? "Loading more" : shown && list.more ? `There are more. ${TOO_MANY}` : "";
  if (!more || list.pageFailed) return;
  S.observer = new IntersectionObserver((seen) => { if (seen.some((x) => x.isIntersecting)) loadMore(kept.view); },
    { root: S.narrow.matches ? null : $("#gdBox", root), rootMargin: "0px 0px 100% 0px" });
  S.observer.observe(end);
}

// Waiting, errors and how many there are.
function showState() {
  const waiting = S.waiting.grid || S.waiting.airings, failed = Object.values(S.failed);
  const box = $("#gdBox", root), error = $("#gdError", root), count = $("#gdCount", root);
  box.setAttribute("aria-busy", String(S.waiting[kept.view] === "list"));     // dimmed, but not for a page while scrolling
  const stale = isStale(kept.view);
  box.classList.toggle("gd-stale", stale);
  const html = failed.length ? problemHtml("Could not load the guide.", [...new Set(failed)].join(" ") + (stale ? " Still showing the old list." : ""), `<button class="btn btn-sm" data-retry>Try again</button>`) : "";
  if (S.errorHtml !== html) error.innerHTML = S.errorHtml = html;
  if (waiting) return;                // the count changes once, when both answers are in
  const text = [S.grid && !isStale("grid") && `${fmtInt(S.grid.total)} ${S.grid.total === 1 ? "channel" : "channels"}`,
    S.airings && !isStale("airings") && searchText() && `${totalText(S.airings)} ${S.airings.total === 1 && !S.airings.more ? "airing" : "airings"}`].filter(Boolean).join(", ");
  if (count.textContent !== text) count.textContent = text;
}

// ---------- Under the list ----------
// When each guide was read. The reason for a failure opens with a click, a tap or a key. On a narrow screen all of it
// is behind one line.
function agesHtml() {
  const { ages, dvr } = S.info, narrow = S.narrow.matches;
  const items = ages.map((a) => {
    const text = `<b>${esc(a.name)}</b> ${[a.read_at ? fmtAgo(a.read_at) : a.error ? "" : "not read yet", a.error && "last read failed"].filter(Boolean).join(", ")}`;
    if (!a.error) return `<span>${text}</span>`;
    return narrow ? `<span class="gd-bad">${text}: ${esc(a.error)}</span>`
      : `<details><summary><span class="gd-bad">${text}</span></summary><div>${esc(a.error)}</div></details>`;
  }).join("");
  return (dvr.configured || !can("manager") ? "" : `<span>Add your Channels DVR address in <a href="#/settings/outputs">Settings</a> to see its channels here.</span>`)
    + (!ages.length ? "" : narrow ? `<details><summary>${agesSummary(ages)}</summary><div class="gd-ages-all">${items}</div></details>`
      : `<span>Guides read:</span>${items}`);
}
// "Guides read 1 min to 5 h ago, 2 failed"
function agesSummary(ages) {
  const read = ages.map((a) => a.read_at).filter(Boolean), failed = ages.filter((a) => a.error).length;
  const unread = ages.filter((a) => !a.read_at && !a.error).length;
  const newest = fmtAgo(Math.max(...read)), oldest = fmtAgo(Math.min(...read));
  return (!read.length ? "Guides not read yet"
    : `Guides read ${newest === oldest ? oldest : `${newest.replace(/ ago$/, "")} to ${oldest}`}${unread ? `, ${unread} not read yet` : ""}`)
    + (failed ? `<span class="gd-bad">, ${failed} failed</span>` : "");
}
// Drawn again every minute: what is open stays open, and the focus stays.
function renderAges() {
  if (!S.info) return;
  const el = $("#gdAges", root), html = agesHtml();
  if (S.agesHtml === html) return;
  const open = $$("details", el).map((d) => d.open), focus = $$("summary, a", el).indexOf(document.activeElement);
  el.innerHTML = S.agesHtml = html;
  const now = $$("details", el);
  if (now.length === open.length) now.forEach((d, i) => { d.open = open[i]; });
  $$("summary, a", el)[focus]?.focus({ preventScroll: true });
}
// On a narrow screen the page itself scrolls and the list has no near end: the line goes above it.
function placeAges() {
  const box = $("#gdBox", root), el = $("#gdAges", root);
  if (S.narrow.matches) box.before(el);
  else box.after(el);
}
function onWidth() {
  renderControls();
  placeAges();
  renderAges();
  renderBody();
  if (S.info) askGrid();      // for the hours of the other form
}

// ---------- The time it is ----------
function drawNow() {
  const now = nowSec();
  for (const button of $$(".gd-prog[data-stop]", root)) {
    const { start, stop } = button.dataset;
    if (button.classList.toggle("on-air", start <= now && now < stop)) {
      button.style.setProperty("--elapsed", `${100 * (now - start) / (stop - start)}%`);
    }
  }
  const line = $(".gd-now", root);
  if (!line) return;
  const { start } = S.grid, stop = shownStop(), at = (nowSec() - start) / (stop - start);
  line.hidden = at < 0 || at >= 1;
  line.style.setProperty("--at", at);
}
// Every minute, from what is loaded: the line, the ages, the days and what is on now in the list. Asks only for the
// next hours, when those of "now" have run out.
function tick() {
  if (!S.info) return;
  renderAges();
  drawNow();
  if (S.watch?.browsing && !S.watch.pendingTune) {
    const list = $(".gd-quick", S.watch.m.body), focused = document.activeElement?.dataset.tune;
    const top = list.scrollTop;
    list.innerHTML = quickHtml(S.watch);
    list.scrollTop = top;
    if (focused) $$("[data-tune]", list).find((b) => b.dataset.tune === focused)?.focus({ preventScroll: true });
  }
  if (S.grid && S.today !== dayOf(nowSec()) && !document.activeElement?.closest(".gd-time select")) {    // not under an open menu
    renderTime();
    const corner = $(".gd-corner [data-day]", root);
    if (corner) corner.textContent = dayText(S.grid.start);
  }
  if (S.grid && unpinned(S.when) && unpinned(S.grid.when) && nowSec() >= S.grid.stop) {
    if (S.waiting.grid !== "list") askGrid();
    return;               // what is in the list stays until the answer
  }
  const items = $$(".gd-list > .gd-item", root);
  if (!items.length) return;
  const at = listTime(), fresh = document.createElement("ol");
  items.forEach((item, i) => {
    fresh.innerHTML = nowNextHtml(S.grid.rows[i], at);
    const changed = fresh.firstElementChild, old = $$(".gd-nn", item).map((x) => x.outerHTML).join("");
    if ($$(".gd-nn", changed).map((x) => x.outerHTML).join("") === old) return;
    const had = $$("button", item).indexOf(document.activeElement);
    item.replaceWith(changed);
    if (had >= 0) ($$("button", changed)[had] || $("button", changed))?.focus({ preventScroll: true });
  });
}

// ---------- Keyboard in the grid ----------
// One stop for Tab, arrows from there to every program and action: the list has no end to tab through.
function enterCell() {
  if (!$('.gd-table button[tabindex="0"]', root)) ($(".gd-table .gd-prog", root) || $(".gd-table button", root))?.setAttribute("tabindex", "0");
}
// Focus something on the page. A button in the grid becomes the stop.
function focusOn(el, scroll = false) {
  if (el.matches(".gd-table button")) {
    $('.gd-table button[tabindex="0"]', root)?.setAttribute("tabindex", "-1");
    el.setAttribute("tabindex", "0");
  }
  el.focus({ preventScroll: !scroll });
}
function onGridKey(e) {
  const el = e.target.closest(".gd-table button");
  const [across, down] = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key] || [];
  if (!el || across === undefined || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
  const step = (x) => (down > 0 ? x.nextElementSibling : x.previousElementSibling);
  let row = el.closest(".gd-row");
  if (across) {
    const all = $$("button", row), to = all[all.indexOf(el) + across];
    if (to) { e.preventDefault(); focusOn(to, true); }
    return;
  }
  do row = step(row); while (row && !$("button", row));
  if (!row) return;
  e.preventDefault();
  // The program that is on at the same time, or the nearest. From an action to an action, if the row has one.
  const alike = $$(el.matches(".gd-act") ? ".gd-act" : ".gd-prog", row);
  const left = el.getBoundingClientRect().left + 1;
  const away = (b) => { const r = b.getBoundingClientRect(); return Math.max(r.left - left, left - r.right, 0); };
  focusOn((alike.length ? alike : $$("button", row)).reduce((best, b) => (away(b) < away(best) ? b : best)), true);
}
