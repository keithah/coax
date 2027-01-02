// Channels DVR history and individual device pages. Coax app history follows a registered device ID.
// Channels history follows the hostname, with the DVR registry supplying its display name.
import { api } from "../api.js";
import { $, esc, icon, brandIcon, emptyState, fmtDuration, fmtInt, openModal } from "../ui.js";

let root, turn = 0, busy = false, searchTimer = null;
const view = { days: 7, device: "", q: "", offset: 0 };
let aliases = new Map(), liveTimer, filterSearch;
const display = (device) => aliases.get(device) || device;
const deviceLink = (device) => `<a class="ellip dvr-device-link" href="#/dvr?device=${encodeURIComponent(device)}">${esc(display(device))}</a>`;
const LIMIT = 50;
const RANGES = [[1, "24 h"], [7, "7 d"], [30, "30 d"], [365, "1 y"]];
const KIND = { recording: "Recording", video: "Video", web: "Web player" };

export async function mount(el) {
  root = el;
  const params = new URLSearchParams(location.hash.split("?")[1]);
  const previousCoax = view.coax;
  view.coax = params.get("coax") || "";
  const device = view.coax || params.get("device") || "";
  const filtering = !view.coax && filterSearch?.device === device;
  if (device || view.device || filtering) Object.assign(view, { device, offset: 0, q: filtering ? filterSearch.q : previousCoax || view.coax ? "" : view.q });
  filterSearch = null;
  let cfg = null;
  try { if (!view.coax) cfg = await api.getConfig(); } catch { /* shown as the page's own error below */ }
  if (root !== el || !el.isConnected) return;   // a newer mount has taken over: never render or wire a second set of handlers
  if (cfg && !(cfg.channels_dvr?.url || "").trim()) {
    root.innerHTML = `<div class="card">${emptyState({ art: "tv", title: "Channels DVR is not set up", text: "Add your Channels DVR address in Settings and coax keeps a history of what it plays here.", actions: `<a class="btn btn-primary" href="#/settings/outputs">Open Settings</a>` })}</div>`;
    return;
  }
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">${view.coax ? "Coax device" : "Channels DVR"}</div><h1 id="dvrTitle">${view.coax ? "Device" : esc(device || "DVR")}</h1>
    <p class="sub" id="dvrSubtitle">${device ? "Viewing history for this device" : "What Channels DVR played on every device, kept for a year."}</p></div>
    <div class="page-actions">${device ? '<a class="btn btn-sm" id="deviceBack" href="#/dvr">All devices</a><button class="btn btn-sm" id="dvrRename" disabled>Rename</button>' : ""}<div class="seg" role="group" aria-label="Range">${RANGES.map(([d, l]) => `<button type="button" data-days="${d}" aria-pressed="${d === view.days}">${l}</button>`).join("")}</div></div></div>
  <div id="dvrErr"></div>
  <div id="dvrLive"></div>
  <div class="kpis" id="dvrKpis"></div>
  <section class="card" style="margin-bottom:18px"><div class="card-head"><h2>Hours per day</h2><span class="faint small" id="dvrRange"></span></div><div class="card-body"><div class="dvr-chart" id="dvrChart"></div></div></section>
  <div class="grid grid-2" style="margin-bottom:18px">
    <section class="card"><div class="card-head"><h2>${device ? "Top programs" : "Top devices"}</h2></div><div class="card-body" id="dvrDevices"></div></section>
    <section class="card"><div class="card-head"><h2>Top channels</h2></div><div class="card-body" id="dvrChannels"></div></section>
  </div>
  <section class="card">
    <div class="toolbar">
      <label class="search"><span class="sr-only">Search history</span>${icon("search")}<input class="input input-sm" id="dvrQ" placeholder="Search title, channel or device"></label>
      <select class="input input-sm" id="dvrDev" aria-label="Filter by device" style="width:auto"><option value="">All devices</option></select>
      <span class="faint small num" id="dvrCount"></span>
    </div>
    <div class="table-wrap" id="dvrTable" tabindex="0" role="region" aria-label="Viewing history"></div>
    <div class="pager" id="dvrPager"></div>
  </section>`;
  if (device) {
    view.dvr = cfg?.channels_dvr?.url;
    if (view.coax) {
      $("#dvrDev", root).hidden = true;
      const back = $("#deviceBack", root);
      back.href = "#/status";
      back.textContent = "Status";
    }
    showPlaying(el, device);
  }
  root.addEventListener("click", (e) => {
    if (busy) return;   // a load is in flight: rapid clicks must not run past the last page
    const r = e.target.closest("[data-days]");
    if (r) { view.days = +r.dataset.days; view.offset = 0; for (const b of root.querySelectorAll("[data-days]")) b.setAttribute("aria-pressed", String(b === r)); load(); }
    const p = e.target.closest("[data-page]");
    if (p && !p.disabled) { view.offset = Math.max(0, view.offset + +p.dataset.page * LIMIT); load(); }
  });
  $("#dvrQ", root).value = view.q;
  $("#dvrQ", root).addEventListener("input", (e) => {
    if (searchTimer !== null) clearTimeout(searchTimer);
    const el2 = e.target;   // keep the debounced callback of this mount only (unmount clears it)
    searchTimer = setTimeout(() => { searchTimer = null; view.q = el2.value.trim(); view.offset = 0; load(); }, 250);
  });
  if (!view.coax) $("#dvrDev", root).addEventListener("change", (e) => {
    filterSearch = { device: e.target.value, q: $("#dvrQ", root).value.trim() };
    location.hash = e.target.value ? "#/dvr?device=" + encodeURIComponent(e.target.value) : "#/dvr";
  });
  await load();
  if (filtering) requestAnimationFrame(() => {
    // The router focuses main after mount. Restore only a filter change, never a new selection.
    if (root === el && el.isConnected && document.activeElement === el.parentElement) $("#dvrDev", el).focus({ preventScroll: true });
  });
}

async function coaxPlaying(device) {
  const status = await api.status();
  const plays = (status.drm_plays || []).filter((p) => p.coax_device === device)
    .map((p) => ({ ...p, ip: p.client_ip, location: p.client_location }));
  for (const s of status.sessions || []) {
    for (const c of s.clients || []) {
      if ((c.app?.coax_device || c.coax_device) !== device) continue;
      plays.push({ ...c, ...c.app, ip: c.viewer_ip || c.ip, channel: c.app?.channel || c.channel || s.channel });
    }
  }
  return { now_playing: plays.map((p) => ({
    ...p, client: device, paused: p.state === "paused", show: p.program?.title || p.channel,
    channel_name: p.program?.title ? p.channel : "", delivery: p.delivery || p.stream || p.system,
    resolution: p.resolution || (p.height ? p.height + "p" : ""),
  })) };
}

async function showPlaying(page, device) {
  if (root !== page || !page.isConnected) return;
  if (document.hidden) {
    liveTimer = setTimeout(() => showPlaying(page, device), 10000);
    return;
  }
  let monitor;
  try { monitor = await (view.coax ? coaxPlaying(device) : api.dvrMonitor()); } catch { /* History still works while the DVR is offline. */ }
  if (root !== page || !page.isConnected) return;
  const plays = (monitor?.now_playing || []).filter((p) => p.client === device);
  $("#dvrLive", page).innerHTML = plays.map((p) => {
    const loc = p.location || {};
    const details = [p.channel_name, !view.coax && p.device, !view.coax && p.platform, p.delivery, p.resolution,
      p.seconds && fmtDuration(p.seconds), p.quality?.br && `${p.quality.br} kbps`];
    const network = [p.ip, loc.org, [loc.city, loc.region, loc.country].filter(Boolean).join(", ")];
    return `<section class="card dvr-current"><div class="card-body">
      <div class="stat-label">${monitor.stale ? "Last seen" : p.paused ? "Paused" : "Now playing"}</div>
      <h2>${esc(p.show || p.title || p.channel_name || "Unknown program")}</h2>
      <div class="small">${esc(details.filter(Boolean).join(" · "))}</div>
      <div class="faint small" data-private>${esc(network.filter(Boolean).join(" · "))}</div>
    </div></section>`;
  }).join("");
  liveTimer = setTimeout(() => showPlaying(page, device), 10000);
}

function renameDevice(cid, current) {
  const { coax, dvr } = view;
  const page = root;
  const m = openModal({
    title: coax ? "Rename Coax device" : "Rename Channels device",
    body: `<form id="dvrRenameForm">
      <label class="field">Device name<input class="input" name="alias" required maxlength="${coax ? 64 : 128}" value="${esc(current)}" autofocus></label>
      <p class="muted small">${coax ? "Changes the device name on this Coax account." : "Saves the new name in Channels DVR."} Past sessions stay with this device.</p>
      <div role="alert" class="bad"></div></form>`,
    foot: '<button class="btn" data-close>Cancel</button><button class="btn btn-primary" type="submit" form="dvrRenameForm">Save</button>',
  });
  const form = $("form", m.body), save = $('button[type="submit"]', m.el);
  form.elements.alias.select();
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (save.disabled) return;
    save.disabled = true;
    try {
      const name = form.elements.alias.value.trim();
      if (coax) await api.renameDevice(coax, name);
      else await api.dvrRenameClient(cid, name, dvr);
      m.close();
      if (root === page && page.isConnected) await load();
    } catch (err) {
      save.disabled = false;
      $('[role="alert"]', form).textContent = err.message || "Could not rename this device.";
    }
  };
}

export function unmount() {
  clearTimeout(liveTimer);
  root = null;
  turn++;   // an in-flight load's answer is dropped
  if (searchTimer !== null) { clearTimeout(searchTimer); searchTimer = null; }   // no stale search on the next mount
}

async function load() {
  const t = ++turn;
  busy = true;
  let d;
  try {
    d = await api.dvrHistory({ days: view.days, device: view.device, ...(view.coax ? { coax: view.coax } : {}), q: view.q, offset: view.offset, limit: LIMIT });
  } catch (e) {
    busy = false;
    if (t === turn && root.isConnected) $("#dvrErr", root).innerHTML = `<div class="callout" style="margin-bottom:14px">${icon("alert")}<div>The viewing history could not be read: ${esc(e.message || "error")}</div></div>`;
    return;
  }
  busy = false;
  if (t !== turn || !root.isConnected) return;
  $("#dvrErr", root).innerHTML = "";
  aliases = new Map(Object.entries(d.aliases || {}));
  if (view.device) {
    const name = d.coax?.name || display(view.device);
    $("#dvrTitle", root).textContent = name;
    const owner = d.coax ? [d.coax.user, d.coax.platform].join(" · ") : aliases.has(view.device) ? view.device : "";
    $("#dvrSubtitle", root).textContent = [owner, view.coax ? "Finished sessions include pauses." : "Totals include finished sessions."].filter(Boolean).join(" · ");
    const rename = $("#dvrRename", root);
    rename.hidden = rename.disabled = !(d.coax?.rename || (view.dvr && d.cid));
    rename.onclick = () => renameDevice(d.cid, name);
  }
  const s = d.stats || {};
  const kpi = (label, value, ic, sub = "") => `<div class="card kpi"><div class="kpi-icon">${icon(ic)}</div><div class="stat-label">${label}</div><div class="stat-value ellip">${value}</div><div class="faint small">${esc(sub)}</div></div>`;
  $("#dvrKpis", root).innerHTML = kpi("Sessions", fmtInt(s.sessions || 0), "play")
    + kpi(view.coax ? "Session hours" : "Hours watched", hours(s.hours), "clock")
    + (view.device ? kpi("Avg. session", s.sessions ? fmtDuration(s.average_seconds) : "–", "clock") : kpi("Devices", fmtInt(s.devices || 0), "users"))
    + kpi("Top channel", esc(s.top_channel || "None"), "channels");
  drawChart(s.per_day || []);
  $("#dvrDevices", root).innerHTML = view.device
    ? topList(s.top_titles, (x) => `<span class="ellip">${esc(x.name)}</span>`)
    : topList(s.top_devices, (x) => `${brandIcon(x.brand)}${deviceLink(x.name)}`);
  $("#dvrChannels", root).innerHTML = topList(s.top_channels, (x) => `<span class="ellip">${esc(x.name)}</span>`);
  const sel = $("#dvrDev", root);
  // The chosen device stays listed in a range where it watched nothing, so the select shows the filter in force.
  const devs = (d.devices || []).some((x) => x.name === view.device) || !view.device ? (d.devices || []) : [...(d.devices || []), { name: view.device }];
  const opts = `<option value="">All devices</option>` + devs.map((x) => `<option value="${esc(x.name)}"${x.name === view.device ? " selected" : ""}>${esc(display(x.name))}</option>`).join("");
  if (sel._html !== opts) { sel.innerHTML = opts; sel._html = opts; }
  drawTable(d.sessions || [], d.total || 0);
}

const hours = (h) => { h = Number(h) || 0; return h >= 10 ? fmtInt(Math.round(h)) : h.toFixed(1); };
const dayLabel = (day) => { const [y, m, dd] = day.split("-").map(Number); return new Date(y, m - 1, dd).toLocaleDateString(undefined, { month: "short", day: "numeric" }); };

function drawChart(days) {
  const max = Math.max(...days.map((x) => x.hours), 0);
  $("#dvrRange", root).textContent = days.length ? `${dayLabel(days[0].day)} to ${dayLabel(days[days.length - 1].day)}` : "";
  $("#dvrChart", root).innerHTML = `<div class="dvr-bars${days.length > 60 ? " dense" : ""}">${days.map((x) => `<span title="${esc(dayLabel(x.day))}: ${hours(x.hours)} h"><i style="height:${max ? Math.max(x.hours ? 2 : 0, (x.hours / max) * 100) : 0}%"></i></span>`).join("")}</div>
    <div class="dvr-axis faint small"><span>${days.length ? esc(dayLabel(days[0].day)) : ""}</span><span>${max ? `peak ${hours(max)} h` : "nothing watched"}</span><span>${days.length > 1 ? esc(dayLabel(days[days.length - 1].day)) : ""}</span></div>`;
}

function topList(list, name) {
  if (!list?.length) return `<p class="faint small">Nothing watched in this range.</p>`;
  const max = list[0].hours || 1;
  return `<div class="dvr-top">${list.slice(0, 6).map((x) => `<div class="dvr-top-row"><div class="dvr-dev">${name(x)}<span class="faint small num" style="margin-left:auto;flex:none">${hours(x.hours)} h · ${fmtInt(x.sessions)}</span></div>
    <div class="meter fill"><span style="width:${Math.max(2, (x.hours / max) * 100)}%"></span></div></div>`).join("")}</div>`;
}

function drawTable(rows, total) {
  if (view.offset >= total) {
    const clamped = total ? Math.floor((total - 1) / LIMIT) * LIMIT : 0;
    if (clamped !== view.offset) { view.offset = clamped; load(); return; }   // total shrank under us: refetch the clamped page instead of rendering an empty one
  }
  $("#dvrCount", root).textContent = `${fmtInt(total)} session${total === 1 ? "" : "s"}`;
  $("#dvrTable", root).innerHTML = rows.length ? `<table class="table dvr-hist"><thead><tr><th>When</th><th>Device</th><th>What</th><th>Channel</th><th>${view.coax ? "Duration" : "Watched"}</th></tr></thead><tbody>${rows.map((r) => {
    const when = new Date((r.started || 0) * 1000);
    const ep = [r.season != null && r.episode != null ? `S${r.season} E${r.episode}` : "", r.episode_title && r.episode_title !== r.title ? r.episode_title : ""].filter(Boolean).join(" · ");
    return `<tr><td class="num nowrap">${esc(when.toLocaleDateString(undefined, { month: "short", day: "numeric" }))} ${esc(when.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }))}</td>
      <td><div class="dvr-dev">${brandIcon(r.brand)}${view.coax ? `<a class="ellip dvr-device-link" href="#/dvr?coax=${encodeURIComponent(view.coax)}">${esc(r.client)}</a>` : r.client ? deviceLink(r.client) : "Unknown device"}</div></td>
      <td><div class="ellip"><b>${esc(r.show || r.title || "Untitled")}</b>${KIND[r.kind] ? ` <span class="faint small">${KIND[r.kind]}</span>` : ""}</div>${ep ? `<div class="faint small ellip">${esc(ep)}</div>` : ""}</td>
      <td class="ellip">${esc(r.channel_name || r.channel || "")}</td>
      <td class="num nowrap">${fmtDuration(r.watched_s)}</td></tr>`;
  }).join("")}</tbody></table>` : `<p class="faint small" style="padding:16px">No sessions match.</p>`;
  const end = Math.min(view.offset + LIMIT, total);
  $("#dvrPager", root).innerHTML = total > LIMIT ? `<span class="num">${fmtInt(view.offset + 1)} to ${fmtInt(end)} of ${fmtInt(total)}</span>
    <span style="margin-left:auto"></span><button type="button" class="btn btn-sm" data-page="-1"${view.offset ? "" : " disabled"}>Previous</button><button type="button" class="btn btn-sm" data-page="1"${end < total ? "" : " disabled"}>Next</button>` : "";
  $("#dvrPager", root).hidden = total <= LIMIT;
}
