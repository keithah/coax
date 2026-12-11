// Sports: what plays in the next 7 days, by sport, country and league or cup, and where coax can play each game.
// Read-only. A league and a team load when opened, and stay loaded while the page is open.
import { api } from "../api.js";
import { $, esc, icon, fmtAgo, fmtInt, emptyState, logo } from "../ui.js";

let root, timer, data = null, q = "", found = null, asks = 0;   // found: the search answer for q
const leagues = {}, teams = {};   // key: the league or team answer, once opened

export const BADGE = { fastchannels: "FastChannels", hdhomerun: "HDHomeRun", iptv: "IPTV" };
const SOURCE = { espn: "ESPN", justwatch: "JustWatch", thesportsdb: "TheSportsDB" };

export async function mount(el) {
  root = el;
  q = "";
  found = null;
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Schedules</div><h1>Sports</h1>
    <p class="sub">Games in the next 7 days, by sport, country and league, and which of your sources can play each one.</p></div></div>
  <section class="card">
    <div class="toolbar">
      <label class="search" style="flex:1 1 220px"><span class="sr-only">Search teams and leagues</span>${icon("search")}<input class="input input-sm" id="spQ" data-search placeholder="Search teams and leagues"></label>
      <span class="small faint" id="spStatus"></span>
    </div>
    <div id="spTree"></div>
  </section>`;
  $("#spQ", root).addEventListener("input", (e) => search(e.target.value.trim()));
  root.addEventListener("click", (e) => { const b = e.target.closest("[data-src]"); if (b) toggleSources(b); });
  // toggle does not bubble: listen in the capture phase
  root.addEventListener("toggle", (e) => { if (e.target.open) fill(e.target); }, true);
  await load();
}

export function unmount() { clearTimeout(timer); root = null; }

async function load() {
  try { data = await api.sports(); } catch (e) { data = { error: e.message }; }
  if (!root) return;
  draw();
  clearTimeout(timer);
  if (data.status?.state === "building") timer = setTimeout(load, 10000);
}

function draw() {
  if (!root || !data) return;
  $("#spStatus", root).innerHTML = data.error ? `<span class="badge badge-bad">${esc(data.error)}</span>` : statusHtml(data.status);
  $("#spTree", root).innerHTML = !q ? treeHtml(data.sports || []) : found ? searchHtml(found) : '<p class="faint small" style="padding:16px">Searching...</p>';
}

// Teams and leagues are searched on the server (every team, opened or not); only the newest answer is drawn.
export async function search(text) {
  const n = ++asks;
  q = text;
  let ans = null;
  if (q) {
    try { ans = await api.sportsSearch(q); } catch (e) { ans = { error: e.message }; }
    if (n !== asks) return;
  }
  found = ans;
  draw();
}

// The last refresh, and every source that failed ("off" is a source the user has not switched on, not an error).
export function statusHtml(s = {}) {
  const when = s.state === "building" ? "Building the sports index..." : s.refreshed_at ? `Updated ${esc(fmtAgo(s.refreshed_at))}` : "Not refreshed yet";
  const bad = Object.entries(s.sources || {}).filter(([, v]) => v !== "ok" && v !== "off")
    .map(([k, v]) => ` <span class="badge badge-bad">${esc(SOURCE[k] || k)}: ${esc(v)}</span>`).join("");
  return when + bad;
}

// Sports and countries in the server's order (fixed sport labels, International first).
export function treeHtml(sports) {
  if (!sports.length) return emptyState({ title: "No games yet", text: "coax has not found any games in the next 7 days yet. The schedules refresh on their own.", art: "tv" });
  const html = sports.map((s) => {
    const countries = (s.countries || []).map((c) => {
      const ls = c.leagues || [];
      return ls.length ? `<details class="sp-node"><summary>${icon("chevron")}<span class="sp-name">${esc(c.country)}</span><span class="faint small num">${fmtInt(c.games)}</span></summary>
        <div class="sp-kids">${ls.map((l) => leagueRowHtml(l)).join("")}</div></details>` : "";
    }).join("");
    return countries ? `<details class="sp-node sp-sport"><summary>${icon("chevron")}<b class="sp-name">${esc(s.sport)}</b><span class="faint small num">${fmtInt(s.games)} games</span></summary>
      <div class="sp-kids">${countries}</div></details>` : "";
  }).join("");
  return html;
}

// Search results: matching leagues, then matching teams, each opening like it does in the tree.
export function searchHtml(ans) {
  if (ans.error) return `<p class="faint small" style="padding:16px">${esc(ans.error)}</p>`;
  const ls = (ans.leagues || []).map((l) => leagueRowHtml(l, `${l.sport} · ${l.country || "International"}`)).join("");
  const ts = (ans.teams || []).map((t) => teamRowHtml(t, (t.league_names || []).join(", "))).join("");
  if (!ls && !ts) return `<p class="faint small" style="padding:16px">No team or league matches.</p>`;
  return `${ls ? `<div class="sp-label faint small">Leagues</div>${ls}` : ""}${ts ? `<div class="sp-label faint small">Teams</div>${ts}` : ""}`;
}

function leagueRowHtml(l, where = "") {
  return `<details class="sp-node" data-league="${esc(l.key)}"><summary>${icon("chevron")}${logo(l.logo, l.name, "logo-sm")}<span class="sp-name">${esc(l.name)}</span>${where ? `<span class="faint small">${esc(where)}</span>` : ""}${l.kind === "cup" ? '<span class="badge">Cup</span>' : ""}<span class="faint small num">${fmtInt(l.games)} this week</span></summary>
    <div class="sp-kids">${leagues[l.key] ? leagueHtml(leagues[l.key]) : '<p class="faint small">Loading...</p>'}</div></details>`;
}

// A league: its teams (each opens to its games in every competition), then its games.
export function leagueHtml(ans) {
  const tl = (ans.teams || []).map((t) => teamRowHtml(t)).join("");
  return `${tl ? `<div class="sp-label faint small">Teams</div>${tl}` : ""}<div class="sp-label faint small">Next 7 days</div>${gamesHtml(ans.games)}`;
}

// A team row: its games count in a league, or the leagues it plays in for a search result.
function teamRowHtml(t, leaguesText = "") {
  const side = leaguesText ? `<span class="faint small">${esc(leaguesText)}</span>` : `<span class="faint small num">${fmtInt(t.games)}</span>`;
  return `<details class="sp-node" data-team="${esc(t.key)}"><summary>${icon("chevron")}${logo(t.logo, t.name, "logo-sm")}<span class="sp-name">${esc(t.name)}</span>${side}</summary>
    <div class="sp-kids">${teams[t.key] ? gamesHtml(teams[t.key].games) : '<p class="faint small">Loading...</p>'}</div></details>`;
}

export function gamesHtml(games) {
  return games?.length ? `<ul class="sp-games">${games.map(gameHtml).join("")}</ul>` : '<p class="faint small">No games in the next 7 days.</p>';
}

export function gameHtml(g) {
  const when = new Date(g.start * 1000).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  const title = g.title || (g.teams || []).map((t) => t.name).join(" at ");
  return `<li class="sp-game"><span class="sp-when num small">${esc(when)}</span><span class="sp-what"><span class="sp-title">${esc(title)}</span><span class="faint small">${esc(g.league?.name || "")}</span></span>${badgeHtml(g)}</li>`;
}

// The best source as a badge, or a highlighted "No source". Hover, focus or a tap shows every source, best first.
export function badgeHtml(g) {
  const label = BADGE[g.badge] || "No source";
  const list = g.sources?.length
    ? `<ol class="sp-pop">${g.sources.map((s) => `<li><b>${esc(s.provider)}</b> ${esc(s.name)}${s.why ? ` <span class="faint">(${esc(s.why)})</span>` : ""}</li>`).join("")}</ol>`
    : `<div class="sp-pop">None of your sources carries this game.</div>`;
  return `<span class="sp-src"><button type="button" class="badge ${g.badge ? "badge-ok" : "badge-bad"}" data-src aria-expanded="false">${esc(label)}</button>${list}</span>`;
}

export function toggleSources(btn) {
  const open = btn.getAttribute("aria-expanded") !== "true";
  btn.setAttribute("aria-expanded", String(open));
  btn.parentElement.classList.toggle("open", open);
}

// Opened league or team: fetch it once, then draw it.
export async function fill(node) {
  const lk = node.dataset.league, tk = node.dataset.team;
  if (!lk && !tk) return;
  const kids = node.querySelector(".sp-kids");
  try {
    if (lk) { leagues[lk] ??= await api.sportsLeague(lk); kids.innerHTML = leagueHtml(leagues[lk]); }
    else { teams[tk] ??= await api.sportsTeam(tk); kids.innerHTML = gamesHtml(teams[tk].games); }
  } catch (e) { kids.innerHTML = `<p class="faint small">${esc(e.message)}</p>`; }
}
