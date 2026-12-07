// Guide: every guide coax has in one place. A channel by time grid (a now and next list on a narrow screen) and
// Airings, where a search finds each airing at any time with every place to watch it. Times are in coax's time zone.
import { api } from "../api.js";
import { $, $$, esc, icon, fmtInt, fmtAgo, emptyState, checkHtml } from "../ui.js";

const HOURS = 3;          // of the grid, and what the arrows move by
const LIST_HOURS = 6;     // of the now and next list: what comes after a long program too. The most the server gives
const SLOT = 1800;        // half an hour: the time row and the time menu
const DAYS = 14;          // in the day menu; the indexes go no further
const PAGE = 50;          // rows or airings in one request
const MOST = 200;         // the most the server gives in one
const LEAST = 240;        // a shorter program is drawn as if it had these seconds, so it can be clicked
const TYPING = 250;       // ms after the last key before a search is asked

// What stays when you go to another page and come back, until the browser page is reloaded.
const kept = { q: "", source: "", collection: "", favorites: false, hd: false, allGroups: false, view: "grid" };

let S = null;             // page state, null when the page is not open
let root = null;
const turns = { grid: 0, airings: 0 };    // counts requests; an answer to an older one is dropped

function freshState() {
  return {
    info: null,           // api.guide()
    when: {},             // the time asked for: {} for now, {day, time} or {start}
    grid: null,           // {rows, total, start, stop, values, when, end}; values and when: what it was asked with, end: an empty page came
    airings: null,        // the same with items, and more: the list ends early
    asked: "",            // the filters last asked for
    waiting: {},          // {grid, airings}: "list" or "page" while a request is out
    failed: {},           // {info, grid, airings}: why the last one failed
    typing: 0,            // timers, the observer of the list's end and the media query: unmount removes them
    clock: 0,
    observer: null,
    narrow: null,
    today: "",            // the first day in the day menu that is not over
    errorHtml: "",        // as drawn, to change them only when they differ
    agesHtml: "",
  };
}

export function mount(el) {
  root = el;
  S = freshState();
  S.narrow = matchMedia("(max-width: 900px)");
  S.narrow.addEventListener("change", onWidth);
  S.clock = setInterval(tick, 60000);
  renderFrame();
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
  }
  S = root = null;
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
  return !when.start && !when.day && now >= start && now < stop ? now : start;
}

// ---------- Requests ----------
// The search that is asked. One letter or digit is as none: it finds nearly everything, slowly.
function searchText() {
  const q = kept.q.trim().replace(/\s+/g, " ");
  return (q.match(/[\p{L}\p{N}]/gu) || []).length > 1 ? q : "";
}
function filterValues() {
  return { q: searchText(), source: kept.source, collection: kept.collection, favorites: kept.favorites ? 1 : "",
    hd: kept.hd ? 1 : "", all_groups: kept.allGroups ? 1 : "" };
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
  kept.hd = kept.hd && has.hd;
  kept.allGroups = kept.allGroups && providers.length > 0;
}

// The search or a filter changed: the grid and the airings together.
function load() {
  clearTimeout(S.typing);
  S.asked = JSON.stringify(filterValues());
  askGrid();
  if (searchText()) ask("airings", filterValues(), 0, PAGE);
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
  ask("grid", query(), 0, Math.min(MOST, Math.max(PAGE, rows)));
}
function search() {
  if (S.info && (JSON.stringify(filterValues()) !== S.asked || S.failed.grid !== undefined || S.failed.airings !== undefined)) load();
}
function retry() {
  if (S.failed.info !== undefined) return loadInfo();
  if (S.failed.grid !== undefined) askGrid();
  if (S.failed.airings !== undefined) ask("airings", filterValues(), 0, PAGE);
}
function goTo(when) {
  S.when = when;
  renderTime();
  askGrid();
}

// Ask for a new list, or with an offset for the next page of the one on screen. What is there stays until the answer.
async function ask(kind, values, offset, limit) {
  const turn = ++turns[kind], st = S, { asked, when } = S;
  S.waiting[kind] = offset ? "page" : "list";
  if (offset) S[kind].pageFailed = false;
  else {
    delete S.failed[kind];
    if (!S[kind] && kind === kept.view) renderBody();
  }
  showState();
  let got, error;
  try {
    got = await (kind === "grid" ? api.guideGrid : api.guideAirings)({ ...values, offset, limit });
  } catch (e) {
    error = e.message;
  }
  if (S !== st || turn !== turns[kind]) return;
  delete S.waiting[kind];
  const key = kind === "grid" ? "rows" : "items";
  if (offset) {
    const list = S[kind];
    if (error === undefined) {
      list[key].push(...got[key]);
      list.end = !got[key].length;
    }
    list.pageFailed = error !== undefined;
    renderMore(kind, got?.[key] || []);
  } else if (error !== undefined) {
    S.failed[kind] = error;
    renderControls();
    if (S[kind] && S.grid?.rows.length) watchEnd();
    else renderBody();                // no list yet, or no channels: that points to the airings
  } else {
    const toTop = S[kind]?.asked !== asked;       // another time alone keeps the place in the list
    S[kind] = { ...got, asked, when, values: kind === "grid" ? { ...values, day: "", time: "", start: got.start } : values };
    render(kind, toTop);
  }
  showState();
}
// After a failure the list on screen is not the one the controls ask for: it stays, marked, and gets no more pages.
const isStale = (kind) => !!S[kind] && S.failed[kind] !== undefined;
const hasMore = (kind) => !!S[kind] && !isStale(kind) && !S[kind].end && countOf(kind) < S[kind].total;
const countOf = (kind) => (kind === "grid" ? S.grid?.rows : S.airings?.items)?.length || 0;
// The next page of the list on screen, with what that list was asked with: a search may be typed and not asked yet.
function loadMore(kind) {
  if (!S.waiting[kind] && hasMore(kind)) ask(kind, S[kind].values, countOf(kind), PAGE);
}

// ---------- Frame ----------
function renderFrame() {
  root.innerHTML = `
  <div class="page-head gd-page-head">
    <div>
      <h1>Guide</h1>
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
  </section>`;
  root.addEventListener("input", (e) => {
    if (e.target.id !== "gdSearch") return;
    kept.q = e.target.value;
    renderControls();
    clearTimeout(S.typing);
    S.typing = setTimeout(search, TYPING);
  });
  root.addEventListener("change", onChange);
  root.addEventListener("click", onClick);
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
    focusCell(el);
    openProgram(d.row, Number(d.start));
  } else if (d.view) {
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
  } else if (d.move) move(Number(d.move));
  else if ("retry" in d || "more" in d) {
    $("#gdBox", root).focus({ preventScroll: true });       // the button goes away
    if ("retry" in d) retry();
    else loadMore(kept.view);
  }
  else if ("clear" in d || "clearSearch" in d) {
    kept.q = "";
    if ("clear" in d) Object.assign(kept, { source: "", collection: "", favorites: false, hd: false });
    $("#gdSearch", root).value = "";
    $("#gdSearch", root).focus();
    renderFilters();
    if (S.info) search();
  }
}

// The details of a program and its places to watch: `row` is the key of a channel that has it, `start` its start.
// Every cell, airing title and "and N more" comes here. There is no dialog yet, so nothing happens.
function openProgram(row, start) {}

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
    ${has.favorites ? toggle("favorites", "Favorites") : ""}${has.hd ? toggle("hd", "HD") : ""}`;
}
function renderFilters() {
  if (!S.info) return renderControls();
  $("#gdFilters", root).innerHTML = filtersHtml();
  $("#gdGroups", root).innerHTML = S.info.providers.length
    ? `<label class="gd-groups">${checkHtml(kept.allGroups, 'data-filter="allGroups"')}<span>Include groups I haven't picked</span></label>` : "";
  renderControls();
}
const filtered = () => !!(kept.source || kept.collection || kept.favorites || kept.hd);

// What the controls show of the state, in place: the focus stays on them.
function renderControls() {
  $(".gd-search", root).classList.toggle("filled", !!kept.q);
  $(".gd-toolbar > [data-clear]", root).disabled = !kept.q && !filtered();
  for (const b of $$("[data-toggle]", root)) b.setAttribute("aria-pressed", String(!!kept[b.dataset.toggle]));
  for (const b of $$(".seg [data-view]", root)) {
    b.setAttribute("aria-pressed", String(b.dataset.view === kept.view));
    if (b.dataset.view === "airings") b.textContent = airingsLabel();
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
// An empty place when there is no logo, or when it does not load (ui.js puts data-fb in its place): names stay in line.
function logoHtml(src) {
  const img = /^(https?:\/\/|\/)/i.test(src || "")
    ? `<img src="${esc(src)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" data-fb="">` : "";
  return `<span class="logo gd-logo" aria-hidden="true">${img}</span>`;
}
const channelText = (row) => [row.number, row.name].filter(Boolean).join(" ");
const titleText = (p) => [p.title, p.subtitle].filter(Boolean).join(": ");
// The channel of a grid row, of the now and next list and of a place to watch.
function channelHtml(row) {
  const state = { added: "Added", off: "Added, turned off" }[row.state];     // of a provider stream
  return `${logoHtml(row.logo)}<div class="gd-ch" data-pop="${esc(channelText(row))}" data-pop-sub="${esc([row.source_name, row.group].filter(Boolean).join(", "))}">
    <div class="gd-ch-name ellip">${row.number ? `<span class="num gd-num">${esc(row.number)}</span> ` : ""}${esc(row.name)}</div>
    <div class="gd-ch-meta"><span class="ellip">${esc(row.source_name)}</span>${row.how === "name" ? `<span class="gd-tag">matched by name</span>` : ""}${state ? `<span class="gd-tag gd-${row.state}">${state}</span>` : ""}</div></div>`;
}
// What the details need, on everything that opens them.
const programAttrs = (key, start) => `data-program data-row="${esc(key)}" data-start="${esc(start)}"`;
const emptyText = (row) => (row.how ? "Nothing listed at this time" : "No guide");

// Programs as they are drawn: cut where the next one starts, none shorter than can be clicked, none over another.
function laidOut(programs, start, stop) {
  const cells = programs.filter((p, i) => !i || p.start !== programs[i - 1].start)      // one listed twice
    .map((p, i, all) => ({ ...p, to: Math.min(p.stop, stop, all[i + 1]?.start ?? stop) })).filter((p) => p.to > start);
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
  const label = [titleText(p), spanText(p), p.row && channelText(p.row)].filter(Boolean).join(", ");
  return `<div class="gd-cell" role="gridcell" style="left:${pct(from - start)}%;width:${pct(to - from)}%">
    <button class="gd-prog" tabindex="-1" ${programAttrs(p.row?.key, p.start)} aria-label="${esc(label)}" data-pop="${esc(titleText(p))}" data-pop-sub="${esc(spanText(p))}">
      ${p.start < start ? `<span class="gd-earlier">${icon("chevron")}</span>` : ""}<span class="gd-prog-text"><span class="gd-title ellip">${esc(p.title)}</span><span class="gd-sub ellip">${esc(p.subtitle || spanText(p))}</span></span></button></div>`;
}
function rowHtml(row, start, stop) {
  const cells = laidOut(row.programs, start, stop);
  return `<div class="gd-row" role="row"><div class="gd-channel" role="rowheader">${channelHtml(row)}</div>
    <div class="gd-track" role="presentation">${cells.map((p) => cellHtml({ ...p, row }, start, stop)).join("")
      || `<div class="gd-none" role="gridcell"><span>${emptyText(row)}</span></div>`}</div></div>`;
}
// A channel with what is on at a time and what comes after it. With a search, also the program it was found by when
// that is neither.
function nowNextHtml(row, at) {
  const on = row.programs.find((p) => p.start <= at && p.stop > at), next = row.programs.find((p) => p.start > at);
  const later = !on?.hit && !next?.hit && row.programs.find((p) => p.hit && p.start > at);
  const isNow = Math.abs(at - Date.now() / 1000) < 90;
  const line = (label, p) => `<div class="gd-nn"><span class="gd-nn-when">${esc(label)}</span>${p
    ? `<button class="gd-nn-prog" ${programAttrs(row.key, p.start)} aria-label="${esc(`${titleText(p)}, ${spanText(p)}, ${channelText(row)}`)}"><span class="gd-title ellip">${esc(titleText(p))}</span><span class="gd-sub">${esc(spanText(p))}</span></button>`
    : `<span class="gd-nn-none">Nothing listed</span>`}</div>`;
  return `<li class="gd-item"><div class="gd-place">${channelHtml(row)}</div>${on || next
    ? line(isNow ? "Now" : timeText(at, S.info.zone), on) + (next ? line("Next", next) : "") + (later ? line("Later", later) : "")
    : `<div class="gd-nn-none gd-nn-empty">${emptyText(row)}</div>`}</li>`;
}

const PLACES = [["yours", "On your channels"], ["dvr", "In Channels DVR"], ["providers", "Available from providers"]];
function airingHtml(a) {
  const open = programAttrs(a.row, a.start), when = `${dayText(a.start)}, ${spanText(a)}`;
  return `<li class="gd-airing"><div class="gd-when"><b>${esc(dayText(a.start))}</b><span>${esc(spanText(a))}</span>${a.start <= nowSec() ? `<span class="badge badge-accent">On now</span>` : ""}</div>
    <div class="gd-what"><h3><button class="gd-link" ${open} aria-label="${esc(`${titleText(a)}, ${when}`)}">${esc(a.title)}</button></h3>
      ${a.subtitle ? `<p class="gd-episode">${esc(a.subtitle)}</p>` : ""}${a.desc ? `<p class="gd-desc">${esc(a.desc)}</p>` : ""}
      <div class="gd-places">${PLACES.filter(([key]) => a.places[key].length).map(([key, heading]) => {
        const left = a.counts[key] - a.places[key].length;
        return `<div><h4>${heading}</h4><ul>${a.places[key].map((row) => `<li class="gd-place">${channelHtml(row)}</li>`).join("")}</ul>${left > 0
          ? `<button class="gd-link small" ${open} aria-label="${esc(`and ${fmtInt(left)} more, ${heading}: ${a.title}`)}">and ${fmtInt(left)} more</button>` : ""}</div>`;
      }).join("")}</div></div></li>`;
}

// ---------- Results ----------
// "5,000+" when the server stopped counting. Of nothing at all it cannot say how many there are.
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
  return `<div class="gd-table" role="grid" aria-label="Programs by channel and time. Arrow keys move between programs.">
    <div class="gd-head" role="presentation" aria-hidden="true"><div class="gd-corner">${esc(dayText(start))}</div>
      <div class="gd-times">${times.map((t, i) => `<span style="left:${i / times.length * 100}%">${esc(timeText(t, S.info.zone))}</span>`).join("")}</div></div>
    <div role="rowgroup" data-list>${rows.map((r) => rowHtml(r, start, stop)).join("")}</div>
    <div class="gd-now" aria-hidden="true" hidden></div></div>`;
}
function noRowsHtml() {
  if (S.grid.values.q) {
    const other = S.airings?.total && !isStale("airings") ? `<button class="btn" data-view="airings">See ${totalText(S.airings)} at any time</button>` : "";
    return emptyState({ title: "Nothing found", text: "No channel, and no program in these hours, matches every word.", art: "tv", actions: other });
  }
  return filtered() ? emptyState({ title: "No channels", text: "No channel matches these filters.", art: "tv", actions: `<button class="btn" data-clear>Clear the filters</button>` })
    : emptyState({ title: "No channels yet", text: "Channels you add, and the streams of the provider groups you pick, show up here.", art: "tv" });
}
const loadingHtml = () => `<div class="gd-loading" aria-hidden="true">${Array.from({ length: 8 }, (_, i) => `<div><span class="skel" style="width:${110 + (i * 37) % 60}px"></span><span class="skel" style="flex:${1 + i % 3}"></span><span class="skel" style="flex:${2 + (i + 1) % 2}"></span></div>`).join("")}</div>`;

// A new answer, or none any more, for one of the two lists.
function render(kind, toTop = false) {
  renderControls();
  if (kind === "grid") renderTime();
  if (kind === kept.view) renderBody(toTop);
  else if (!S.grid?.rows.length) renderBody();      // it points to the airings
}
function renderBody(toTop = false) {
  const box = $("#gdBox", root), had = box.contains(document.activeElement) && document.activeElement !== box;
  box.innerHTML = (kept.view === "grid" ? gridHtml() : airingsHtml()) + `<div class="gd-end" id="gdEnd"></div>`;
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
    watchEnd();
  }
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
  const html = failed.length ? `<div class="callout gd-error">${icon("alert")}<div><b>Could not load the guide.</b> ${esc([...new Set(failed)].join(" "))}${stale ? " Still showing the old list." : ""}</div><button class="btn btn-sm" data-retry>Try again</button></div>` : "";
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
  return (dvr.configured ? "" : `<span>Add your Channels DVR address in <a href="#/settings/general">Settings</a> to see its channels here.</span>`)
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
  placeAges();
  renderAges();
  renderBody();
  if (S.info) askGrid();      // for the hours of the other form
}

// ---------- The time it is ----------
function drawNow() {
  const line = $(".gd-now", root);
  if (!line) return;
  const { start } = S.grid, stop = shownStop(), at = (nowSec() - start) / (stop - start);
  line.hidden = at < 0 || at >= 1;
  line.style.setProperty("--at", at);
}
// Every minute, from what is loaded: the line, the ages, the days and what is on now in the list. Asks for nothing.
function tick() {
  if (!S.info) return;
  renderAges();
  drawNow();
  if (S.grid && S.today !== dayOf(nowSec()) && !document.activeElement?.closest(".gd-time select")) {    // not under an open menu
    renderTime();
    const corner = $(".gd-corner", root);
    if (corner) corner.textContent = dayText(S.grid.start);
  }
  const items = $$(".gd-list > .gd-item", root);
  if (!items.length) return;
  const at = listTime(), fresh = document.createElement("ol");
  items.forEach((item, i) => {
    fresh.innerHTML = nowNextHtml(S.grid.rows[i], at);
    const changed = fresh.firstElementChild, old = $$(".gd-nn", item).map((x) => x.outerHTML).join("");
    if ($$(".gd-nn", changed).map((x) => x.outerHTML).join("") === old) return;
    const had = item.contains(document.activeElement);
    item.replaceWith(changed);
    if (had) $("button", changed)?.focus({ preventScroll: true });
  });
}

// ---------- Keyboard in the grid ----------
// One stop for Tab, arrows from there: the list has no end to tab through.
function enterCell() {
  if ($(".gd-table", root) && !$('.gd-prog[tabindex="0"]', root)) $(".gd-prog", root)?.setAttribute("tabindex", "0");
}
function focusCell(el) {
  if (!el.classList.contains("gd-prog")) return;
  $('.gd-prog[tabindex="0"]', root)?.setAttribute("tabindex", "-1");
  el.setAttribute("tabindex", "0");
  el.focus();
}
function onGridKey(e) {
  const el = e.target.closest(".gd-prog");
  const [across, down] = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key] || [];
  if (!el || across === undefined || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
  e.preventDefault();
  const step = (x, by) => (by > 0 ? x.nextElementSibling : x.previousElementSibling);
  if (across) {
    const cell = step(el.parentElement, across);
    if (cell) focusCell($(".gd-prog", cell));
    return;
  }
  let row = step(el.closest(".gd-row"), down);
  while (row && !$(".gd-prog", row)) row = step(row, down);
  if (!row) return;
  // The program that is on at the same time, or the nearest.
  const left = el.getBoundingClientRect().left + 1;
  const away = (b) => { const r = b.getBoundingClientRect(); return Math.max(r.left - left, left - r.right, 0); };
  focusCell($$(".gd-prog", row).reduce((best, b) => (away(b) < away(best) ? b : best)));
}
