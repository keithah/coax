// Logs: live, verbose view of everything coax is doing (engine, hub, providers, guide, DVR sync), and the Audit
// view: who signed in, who changed what and who started a Watch play, from where.
import { api } from "../api.js";
import { $, $$, esc, icon } from "../ui.js";

let root, timer, seq = null, lines = [], follow = true, paused = false;
const view = { level: "all", source: "all", q: "" };
const MAX = 10000;
const POLL_MS = 1500;

export async function mount(el) {
  root = el;
  pollGen++; polling = false;   // an earlier mount's pending poll is disowned and cannot suppress this mount's first fetch
  seq = null; lines = []; follow = true; paused = false;
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Diagnostics</div><h1>Logs</h1>
    <p class="sub">Everything coax is doing, live: tunes, engine output, provider and guide refreshes, Channels DVR sync. Passwords are masked.</p></div>
    <div class="page-actions">
      <div class="seg" role="group" aria-label="View"><button type="button" data-view="log" aria-pressed="true">Log</button><button type="button" data-view="audit" data-need="admin" aria-pressed="false">Audit</button></div>
      <button class="btn" data-pause>${icon("pause")}<span>Pause</span></button>
      <button class="btn" data-clear>${icon("trash")}Clear view</button>
      <a class="btn" href="/api/log/download" data-need="admin">${icon("download")}Download</a>
    </div></div>
  <section class="card" id="auditCard" hidden>
    <div class="toolbar" style="padding:12px 14px;border-bottom:1px solid var(--border)"><span class="faint small">Sign-ins, failed sign-ins, devices, changes and Watch plays, newest first. Local is someone on your home network or Tailscale who did not sign in.</span>
      <button class="btn btn-sm" data-arefresh style="margin-left:auto">${icon("refresh")}Refresh</button></div>
    <div class="table-wrap" id="audit" tabindex="0" role="region" aria-label="Audit history"></div>
  </section>
  <section class="card" id="logCard">
    <div class="toolbar" style="padding:12px 14px;border-bottom:1px solid var(--border)">
      <label class="search" style="flex:1 1 220px"><span class="sr-only">Filter log</span>${icon("search")}<input class="input input-sm" id="lQ" placeholder="Filter, e.g. a channel name, error, failover"></label>
      <select class="input input-sm" id="lLevel" aria-label="Log level" style="width:auto"><option value="all">All levels</option><option value="warn">Warnings and errors</option><option value="error">Errors only</option></select>
      <select class="input input-sm" id="lSource" aria-label="Log source" style="width:auto"><option value="all">All sources</option><option value="coax.hub">Streams and engine</option><option value="coax.providers">Providers</option><option value="coax.guide">Guide</option><option value="coax.dvr">Channels DVR sync</option><option value="coax.server">Web and settings</option></select>
      <span class="faint small num" id="lCount"></span>
    </div>
    <div class="log" id="log" tabindex="0" role="region" aria-label="Log entries" style="height:calc(100vh - 290px);min-height:320px;border-radius:0 0 var(--radius-l) var(--radius-l)"></div>
  </section>`;
  const log = $("#log", root);
  log.addEventListener("scroll", () => { follow = log.scrollTop + log.clientHeight >= log.scrollHeight - 30; });
  $("#lQ", root).addEventListener("input", (e) => { view.q = e.target.value.trim().toLowerCase(); draw(); });
  $("#lLevel", root).addEventListener("change", (e) => { view.level = e.target.value; draw(); });
  $("#lSource", root).addEventListener("change", (e) => { view.source = e.target.value; draw(); });
  $("[data-clear]", root).onclick = () => { lines = []; draw(); };
  $("[data-pause]", root).onclick = (e) => {
    paused = !paused;
    e.currentTarget.innerHTML = `${icon(paused ? "play" : "pause")}<span>${paused ? "Resume" : "Pause"}</span>`;
    if (!paused) draw();
  };
  $$("[data-view]", root).forEach((b) => { b.onclick = () => showView(b.dataset.view); });
  $("[data-arefresh]", root).onclick = drawAudit;
  await poll();
  timer = setInterval(poll, POLL_MS);
}

function showView(which) {
  $$("[data-view]", root).forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === which)));
  $("#auditCard", root).hidden = which !== "audit";
  $("#logCard", root).hidden = which === "audit";
  $$("[data-pause], [data-clear], a[href='/api/log/download']", root).forEach((b) => { b.hidden = which === "audit"; });
  if (which === "audit") drawAudit();
}

const EVENT = { login: "Signed in", login_failed: "Failed sign-in", logout: "Signed out", change: "Change", watch: "Watch",
  device_added: "Device added", device_revoked: "Device revoked", link_started: "Link started", link_approved: "Link approved", link_failed: "Wrong link code", invite_accepted: "Invite accepted",
  invite_failed: "Wrong or ended invite link", invite_code_failed: "Wrong email code" };
export function auditRow(r) {
  const from = r.host ? `${r.host} (${r.ip})` : r.ip;
  const what = r.event === "change" ? `${r.method} ${r.path} · ${r.status ?? "?"}`
    : r.event === "watch" ? r.channel || ""
    : r.event === "login_failed" ? `as ${r.name || "?"}${r.pin ? " (wrong PIN)" : ""}`
    : [r.name, r.account || r.profile ? `for ${r.account || r.profile}` : "", r.role].filter(Boolean).join(" · ");   // a device and whose it is
  const bad = r.event === "login_failed" || r.event === "link_failed" || r.event === "invite_failed" || r.event === "invite_code_failed" || (r.event === "change" && Number(r.status) >= 400);
  return `<tr><td class="mono small nowrap">${esc(new Date(r.at).toLocaleString())}</td><td>${esc(r.user || "")}</td>
    <td class="mono small">${esc(from || "")}${r.via === "tunnel" ? ' <span class="badge">tunnel</span>' : ""}${r.via_app ? ' <span class="badge">IPTV app</span>' : ""}${r.via_client ? ' <span class="badge">coax app</span>' : ""}</td>
    <td><span class="badge ${bad ? "badge-warn" : ""}">${esc(EVENT[r.event] || r.event)}</span></td><td class="mono small">${esc(what)}</td></tr>`;
}

async function drawAudit() {
  const el = $("#audit", root);
  if (!el) return;
  try {
    const { entries } = await api.audit(500);
    el.innerHTML = entries.length
      ? `<table class="table"><thead><tr><th>Time</th><th>User</th><th>From</th><th>Event</th><th>Details</th></tr></thead><tbody>${entries.map(auditRow).join("")}</tbody></table>`
      : `<p class="faint small" style="padding:16px">Nothing yet.</p>`;
  } catch (e) { el.innerHTML = `<p class="faint small" style="padding:16px">${esc(e.message)}</p>`; }
}
export function unmount() { clearInterval(timer); }

let polling = false, pollGen = 0;
async function poll() {
  // One poll at a time per mount (Dec 2026 review): with an 8 s fetch timeout and a 1.5 s interval,
  // overlapping polls with the same seq both appended the same lines. A poll from an earlier mount is
  // disowned at remount (pollGen): its response changes neither seq nor lines of the new mount, and its
  // finally must not clear the new mount's flag (CodeRabbit review, PR #43).
  if (polling) return;
  const gen = pollGen;
  polling = true;
  try {
    let r;
    try { r = await api.log(seq ?? undefined, seq == null ? 2000 : 2000); } catch { return; }
    if (gen !== pollGen || !root || !root.isConnected) return;
    const got = Array.isArray(r) ? r : r?.lines || [];
    if (r?.last_seq != null) seq = r.last_seq;
    if (got.length) {
      lines = lines.concat(got).slice(-MAX);
      if (paused) return;
      if (view.level === "all" && view.source === "all" && !view.q && lines.length < MAX) append(got);
      else draw();
    }
    else if (!lines.length) draw();
  } finally { if (gen === pollGen) polling = false; }
}

const lvOf = (l) => String(l.level || "").toUpperCase();
function keep(l) {
  const lv = lvOf(l);
  if (view.level === "warn" && !/WARN|ERROR|CRIT/.test(lv)) return false;
  if (view.level === "error" && !/ERROR|CRIT/.test(lv)) return false;
  if (view.source !== "all" && !String(l.name || "").startsWith(view.source)) return false;
  if (view.q && !`${l.name} ${l.msg}`.toLowerCase().includes(view.q)) return false;
  return true;
}
const lineHtml = (l) => {
  const lv = lvOf(l);
  const cls = /ERROR|CRIT/.test(lv) ? "lv-err" : /WARN/.test(lv) ? "lv-warn" : "";
  const t = l.ts ? String(l.ts).replace("T", " ").slice(5, 23) : "";
  const tag = ({ WARNING: "WARN", CRITICAL: "CRIT" })[lv] || lv;
  return `<span class="ts">${esc(t)}</span> <span class="${cls}">${esc(tag.padEnd(5).slice(0, 5))}</span> <span class="ts">${esc(String(l.name || "").replace(/^coax\./, ""))}</span> <span class="${cls}">${esc(l.msg ?? "")}</span>`;
};
function append(got) {
  const el = $("#log", root);
  if (!el) return;
  if (el.dataset.empty) { el.textContent = ""; delete el.dataset.empty; }
  el.insertAdjacentHTML("beforeend", (el.childNodes.length ? "\n" : "") + got.map(lineHtml).join("\n"));
  $("#lCount", root).textContent = `${lines.length} lines`;
  if (follow) el.scrollTop = el.scrollHeight;
}
function draw() {
  const el = $("#log", root);
  if (!el) return;
  const shown = lines.filter(keep);
  $("#lCount", root).textContent = `${shown.length} of ${lines.length} lines${paused ? " · paused" : ""}`;
  if (!shown.length) { el.innerHTML = `<span class="ts">${lines.length ? "No lines match the filter." : "Waiting for log lines…"}</span>`; el.dataset.empty = "1"; return; }
  delete el.dataset.empty;
  el.innerHTML = shown.map((l) => {
    const lv = lvOf(l);
    const cls = /ERROR|CRIT/.test(lv) ? "lv-err" : /WARN/.test(lv) ? "lv-warn" : "";
    const t = l.ts ? String(l.ts).replace("T", " ").slice(5, 23) : "";
    const tag = ({ WARNING: "WARN", CRITICAL: "CRIT" })[lv] || lv;
    return `<span class="ts">${esc(t)}</span> <span class="${cls}">${esc(tag.padEnd(5).slice(0, 5))}</span> <span class="ts">${esc(String(l.name || "").replace(/^coax\./, ""))}</span> <span class="${cls}">${esc(l.msg ?? "")}</span>`;
  }).join("\n");
  if (follow) el.scrollTop = el.scrollHeight;
}
