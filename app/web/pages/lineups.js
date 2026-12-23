// Lineups: named profiles, each its own DVR custom source with its own M3U and XMLTV URLs and guide source.
import { api, routes } from "../api.js";
import { $, $$, esc, icon, toast, toastError, openModal, confirmDialog, emptyState, skeletonCards, busy, copyText, fmtInt, fmtAgo, switchHtml, can } from "../ui.js";
import { invalidate, loadConfig } from "../state.js";

let root, lineups = [], channels = [], base = "", liveCfg = null;   // liveCfg: the loaded config's jellyfin/emby live_enabled gates
let dvr = {}; // lineup id -> GET /api/lineups/<id>/dvr result (or {error})
let cols = {}; // lineup id -> GET /api/lineups/<id>/collections result (or {error})
let live = { jellyfin: {}, emby: {} }; // dest -> lineup id -> GET /api/lineups/<id>/<dest> result (or {error})
const LIVE_DESTS_UI = { jellyfin: { name: "Jellyfin", badge: "In Jellyfin live" }, emby: { name: "Emby", badge: "In Emby live" } };
const watchingLive = new Map(); // (dest, lineup id) -> tries left, for watchLive
const openCols = new Set(); // lineups whose Channel collections list is open
let loadGen = 0, pageGen = 0, loadFailed = false;   // loadGen: a superseded load never renders; pageGen: loops stop on unmount

// Guide options for the Channels DVR source.
const DVR_GUIDES = [
  ["gracenote", "Gracenote only", "Station IDs from the playlist. No XMLTV file."],
  ["xmltv", "XMLTV only", "The DVR ignores station IDs and reads this lineup's XMLTV file."],
  ["gracenote_xmltv", "Gracenote preferred, XMLTV fallback", "Station IDs where a channel has one, XMLTV for the rest."],
];

const GUIDES = [
  ["gracenote", "Gracenote", "Station IDs in the M3U. The DVR fetches the guide itself."],
  ["xmltv", "XMLTV", "No station IDs. Guide comes from this lineup's XMLTV file."],
  ["both", "Both", "Station IDs where a channel has one, XMLTV for the rest."],
  ["per-channel", "Per channel", "Each channel's own guide mode decides."],
];
const guideBadge = (g) => ({ gracenote: "badge-accent", xmltv: "badge-info", both: "badge-copper" }[g] || "");

export async function mount(el) {
  pageGen++;   // loops from a previous mount (watchCols, matchLineup) stop at their next check
  root = el;
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Outputs</div><h1>Lineups</h1>
    <p class="sub">Each lineup is added to your DVR as its own custom source, with its own playlist and guide.</p></div>
    <div class="page-actions"><button class="btn btn-primary" data-act="add">${icon("plus")}New lineup</button></div></div>
    <div class="grid grid-auto" id="lList">${skeletonCards(2, 220)}</div>`;
  root.onclick = onClick;
  root.onchange = (e) => (e.target.closest("[data-col], [data-col-all]") ? onColSwitch(e) : onPower(e));
  root.addEventListener("toggle", (e) => {
    const id = e.target.matches?.("[data-cols-list]") && e.target.closest("[data-id]")?.dataset.id;
    if (id) (e.target.open ? openCols.add(id) : openCols.delete(id));
  }, true);
  await load();
}
export function unmount() {
  pageGen++;          // watchCols/matchLineup loops stop at their next check instead of polling a dead page
  watching.clear();
  watchingLive.clear();   // else a stale entry makes the next mount's watchLive think its loop is running
}

async function load() {
  const gen = ++loadGen;   // a load overtaken by a newer one (power toggle then delete) never renders its older list
  try {
    const [l, c, cfg] = await Promise.all([api.listLineups(), api.listChannels().catch(() => []), loadConfig(true).catch(() => null)]);
    if (gen !== loadGen) return;
    lineups = l; channels = c; loadFailed = false;
    liveCfg = cfg;
    base = (cfg?.server?.base_url || location.origin).replace(/\/+$/, "");
  } catch (e) {
    if (gen !== loadGen) return;
    // Keep the previous list: a transient failure must not render "No lineups yet" and invite a duplicate.
    loadFailed = true;
    toastError("Could not load lineups", e);
  }
  render();
  loadDvr(gen);
  loadLive(gen);
}

// Is this dest's live gate on in the loaded config? Unknown cfg (loadConfig failed) is
// treated as on, so a config hiccup never hides live blocks the server would answer for.
function liveGateOn(dest) {
  if (!liveCfg) return true;
  return liveCfg[dest]?.live_enabled === true;
}

// Does this lineup carry the dest's opt-in block (presence = opted in, even {})?
function lineupHasDestBlock(l, dest) {
  return !!l && Object.prototype.hasOwnProperty.call(l, dest);
}

// Jellyfin/Emby live status per lineup, loaded after the cards like loadDvr (a slow server never blocks the page).
// A dest whose gate is off needs no status at all for lineups that never opted in (skipped,
// the card slot stays empty via liveBlock), so the page makes no per-lineup live request a
// switched-off dest would only stall on. With the gate on, every lineup loads its status —
// the server answers never-added lineups from local state alone, and the card needs that
// answer to offer Add at all (without it liveBlock can only show its skeleton).
// Error isolation is per lineup.
async function loadLive(gen) {
  // Both dests in parallel: a slow Jellyfin must not delay Emby's statuses behind its timeout.
  await Promise.all(["jellyfin", "emby"].map(async (dest) => {
    const gateOn = liveGateOn(dest);
    // Prune cache entries for lineups no longer listed, and for skipped ones below:
    // render() paints the badge straight from this cache, so a stale entry resurrects it.
    for (const id of Object.keys(live[dest])) if (!lineups.some((l) => l.id === id)) delete live[dest][id];
    await Promise.all(lineups.map(async (l) => {
      if (!gateOn && !lineupHasDestBlock(l, dest)) { delete live[dest][l.id]; return; }
      let got;
      try { got = await api["lineup" + (dest === "jellyfin" ? "Jellyfin" : "Emby")](l.id); }
      catch (e) { got = { error: e.message }; }
      if (gen !== undefined && gen !== loadGen) return;   // stale: neither cache nor card
      live[dest][l.id] = got;
      const slot = $(`[data-id="${CSS.escape(l.id)}"] [data-${dest}]`, root);
      if (slot) slot.innerHTML = liveBlock(l, dest);
      const badge = $(`[data-id="${CSS.escape(l.id)}"] [data-${dest}-badge]`, root);
      if (badge) badge.innerHTML = live[dest][l.id]?.in_server ? `<span class="badge badge-ok"><span class="dot"></span>${LIVE_DESTS_UI[dest].badge}</span>` : "";
    }));
  }));
}

// Channels DVR status per lineup, loaded after the cards so a slow DVR never blocks the page.
async function loadDvr(gen) {
  for (const id of Object.keys(dvr)) if (!lineups.some((l) => l.id === id)) delete dvr[id];
  for (const id of Object.keys(cols)) if (!lineups.some((l) => l.id === id)) delete cols[id];
  await Promise.all(lineups.map(async (l) => {
    let got;
    try { got = await api.lineupDvr(l.id); } catch (e) { got = { error: e.message }; }
    if (gen !== undefined && gen !== loadGen) return;   // a superseded load: do not annotate the new list with it
    dvr[l.id] = got;
    const slot = $(`[data-id="${CSS.escape(l.id)}"] [data-dvr]`, root);
    if (slot) slot.innerHTML = dvrBlock(l);
    const badge = $(`[data-id="${CSS.escape(l.id)}"] [data-dvr-badge]`, root);
    if (badge) badge.innerHTML = dvr[l.id]?.in_dvr ? `<span class="badge badge-ok"><span class="dot"></span>In Channels DVR</span>` : "";
    if (dvr[l.id]?.in_dvr) await loadCols(l);
    else if (cols[l.id]) { delete cols[l.id]; paintCols(l); }   // no longer in DVR: no stale collections block
  }));
}

// Channel collections: the lineup's groups, each switchable into a Channels DVR Channel collection.
async function loadCols(l) {
  const gen = pageGen;   // a response from an earlier mount must not overwrite the new mount's collections
  try { const got = await api.lineupCollections(l.id); if (gen === pageGen) cols[l.id] = got; }
  catch (e) { if (gen === pageGen) cols[l.id] = { error: e.message }; }
  if (gen === pageGen) paintCols(l);
}
function paintCols(l) {
  const slot = $(`[data-id="${CSS.escape(l.id)}"] [data-cols]`, root);
  if (!slot) return;
  // The block is rebuilt every 2 s while a sync runs: put keyboard focus back on the same control.
  const f = slot.contains(document.activeElement) ? document.activeElement : null;
  const sel = f?.dataset.col !== undefined ? `[data-col="${CSS.escape(f.dataset.col)}"]`
    : f?.dataset.colMode ? `[data-col-mode="${CSS.escape(f.dataset.colMode)}"][data-group="${CSS.escape(f.dataset.group)}"]`
    : f?.dataset.colAll !== undefined ? "[data-col-all]"
    : f?.matches("summary") ? "summary" : null;
  slot.innerHTML = collectionsBlock(l);
  if (sel) $(sel, slot)?.focus();
}

function collectionsBlock(l) {
  const c = cols[l.id];
  if (c && c.error && !c.groups) {
    return `<div class="row" style="justify-content:space-between;gap:12px;flex-wrap:wrap;border-top:1px solid var(--border);padding-top:12px">
      <p class="small" style="color:var(--bad)">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} Channel collections could not load: ${esc(String(c.error).split("\n")[0].slice(0, 160))}</p>
      <button class="btn btn-ghost btn-sm" data-cols-retry>${icon("refresh")}Retry</button></div>`;
  }
  if (!c || !c.in_dvr || !c.groups) return "";
  const on = c.groups.filter((g) => g.on).length;
  const rows = c.groups.map((g) => {
    let state = "";
    const modeBtn = (mode, text) => ` · <button class="btn btn-ghost btn-sm" style="padding:0 4px;height:auto;vertical-align:baseline" data-col-mode="${mode}" data-group="${esc(g.name)}">${text}</button>`;
    if (g.on && g.mode === "shared") state = `Added to your collection “${esc(g.target)}”${modeBtn("mine", "Make a separate one")}`;
    else if (g.on && g.mode === "mine") state = `In Channels DVR as “${esc(g.target)}”${g.separate ? modeBtn("shared", "Add to your collection instead") : ""}`;
    else if (!g.on && g.mode && g.elsewhere) state = "Off here; another lineup still puts it in Channels DVR";
    else if (!g.on && g.mode === "mine") state = "Off: coax deletes its collection at the next sync, or only takes its channels out if you added your own";
    else if (!g.on && g.mode) state = "Off: coax takes its channels out of your collection at the next sync";
    return `<div class="row" style="justify-content:space-between;gap:12px;align-items:center">
      <div style="min-width:0"><div class="ellip" data-pop="${esc(g.name)}">${esc(g.name)}</div>
        <div class="faint small">${fmtInt(g.count)} channel${g.count === 1 ? "" : "s"}${state ? ` · ${state}` : ""}</div></div>
      ${switchHtml("", g.on, "", `data-col="${esc(g.name)}" aria-label="${esc(g.name)} as a Channel collection"`)}</div>`;
  }).join("");
  const err = c.error ? `<p class="small" style="color:var(--bad)">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} ${esc(String(c.error).split("\n")[0].slice(0, 160))}</p>` : "";
  return `<details data-cols-list ${openCols.has(l.id) ? "open" : ""} style="border-top:1px solid var(--border);padding-top:12px">
    <summary class="small" style="cursor:pointer"><b>Channel collections</b> · ${fmtInt(on)} group${on === 1 ? "" : "s"} in Channels DVR</summary>
    <div class="stack" style="gap:10px;margin-top:10px">
      <p class="faint small">Switch a group on and coax keeps a Channel collection with its channels in Channels DVR. In a collection of yours, coax only ever removes channels it added.</p>
      <div class="row" style="justify-content:space-between;gap:12px;align-items:center;margin:6px 0 10px"><div style="min-width:0"><div><b>Import every group</b></div>
        <div class="faint small">New groups too. A collection you already have with a group's name gets the channels added and keeps yours. Switch a group off below to leave it out.</div></div>
      ${switchHtml("", c.all, "", 'data-col-all aria-label="Import every group as a Channel collection"')}</div>
      ${err}${rows || `<p class="faint small">This lineup has no groups.</p>`}</div></details>`;
}

// Switch a group on or off. The first switch-on of a name Channels DVR already has asks which collection to use.
async function setCollection(l, group, on, clash) {
  const body = { group, on };
  if (clash) body.clash = clash;
  try {
    cols[l.id] = Object.assign({}, cols[l.id], await api.setLineupCollection(l.id, body));
    return true;
  } catch (err) {
    if (err.status === 409 && err.body?.clash && !clash) {
      const pick = await askClash(group, err.body.clash);
      return pick ? setCollection(l, group, on, pick) : false;
    }
    throw err;
  }
}

function askClash(group, clash) {
  return new Promise((resolve) => {
    let pick = null;
    const m = openModal({
      title: `“${clash.name}” is already a collection in Channels DVR`,   // openModal escapes the title
      body: `<p class="muted">It has ${esc(clash.items)} channel${clash.items === 1 ? "" : "s"}. coax can add the ${esc(group)} channels to it, or make its own collection named “${esc(group)} (coax)”. In your collection, coax only ever removes channels it added. coax remembers your answer.</p>`,
      foot: `<button class="btn" data-close>Cancel</button><button class="btn" data-mine>Make a separate one</button><button class="btn btn-primary" data-shared>Add to your collection</button>`,
      onClose: () => resolve(pick),
    });
    m.el.querySelector("[data-mine]").onclick = () => { pick = "mine"; m.close(); };
    const add = m.el.querySelector("[data-shared]");
    add.onclick = () => { pick = "shared"; m.close(); };
    setTimeout(() => add.focus(), 30);
  });
}

async function onColSwitch(e) {
  const t = e.target.closest("[data-col], [data-col-all]");
  const l = lineups.find((x) => x.id === t.closest("[data-id]")?.dataset.id);
  if (!l) return;
  t.disabled = true;
  try {
    if (t.matches("[data-col-all]")) {
      cols[l.id] = Object.assign({}, cols[l.id], await api.setLineupCollection(l.id, { all: t.checked }));
      toast(t.checked ? "Importing every group" : "Importing every group is off",
        t.checked ? "Every group goes to Channels DVR in a few seconds, new ones as they appear." : "The groups that are on stay on.", "ok");
    } else
    if (await setCollection(l, t.dataset.col, t.checked)) {
      toast(t.checked ? "Channel collection on" : "Channel collection off",
        t.checked ? `${t.dataset.col} goes to Channels DVR in a few seconds.` : `coax takes the ${t.dataset.col} channels out of Channels DVR in a few seconds.`, "ok");
    }
  } catch (err) { toastError("Could not change the Channel collection", err); }
  paintCols(l);
  watchCols(l);
}

// Match the TV lineup: a channel for each of its networks a stream is found for. Runs on the server; this only waits.
async function matchLineup(l) {
  const tv = l.number_lineup_name || "the TV provider's lineup";
  if (!(await confirmDialog({ title: `Match ${tv}?`, message: "coax looks in FastChannels first, then in your other providers' picked groups, for every channel there that you do not have yet. A sure match becomes a channel in this lineup, switched on. A doubtful one is added switched off, and listed under To review on the Channels page. Nothing you already have is changed.", confirm: "Match" }))) return;
  const gen = pageGen;   // the page left mid-match: stop waiting quietly instead of polling and loading a dead page
  const note = () => root?.querySelector(`[data-id="${CSS.escape(l.id)}"] [data-match]`);
  try {
    let job = await api.startLineupMatch(l.id);
    while (job.state === "running") {
      if (gen !== pageGen) return;
      const el = note();
      if (el) el.textContent = job.total ? `Looking: ${fmtInt(job.done)} of ${fmtInt(job.total)}` : "Reading the lineup";
      await new Promise((r) => setTimeout(r, 2000));
      if (gen !== pageGen) return;
      job = await api.lineupMatch(l.id);
    }
    if (gen !== pageGen) return;
    if (job.state !== "done") throw new Error(job.error || "The match stopped. Start it again.");
    toast("Lineup matched", `${fmtInt(job.created)} channels added, ${fmtInt(job.off)} more switched off under To review, ${fmtInt(job.missing)} not found.`, "ok");
    invalidate("channels");
    await load();
  } catch (err) {
    toastError("Match failed", err);
    const el = note();
    if (el) el.textContent = "";
  }
}

// Read the status again every 2 s while a sync is due or running (it starts a few seconds after a change), for
// at most 2 minutes, so the outcome of the change shows when it is known. One watcher per lineup: another change
// while it runs only gives it its 2 minutes again.
const watching = new Map(); // lineup id -> tries left
async function watchCols(l) {
  const gen = pageGen;
  const running = watching.has(l.id);
  watching.set(l.id, 60);
  if (running) return;
  try {
    while (watching.get(l.id) > 0) {
      await new Promise((done) => setTimeout(done, 2000));
      if (gen !== pageGen) return;   // page left (or remounted): stop polling and painting a dead root
      await loadCols(l);
      if (gen !== pageGen) return;   // ...and never write the shared budget from a stale watcher
      watching.set(l.id, cols[l.id]?.syncing ? watching.get(l.id) - 1 : 0);
    }
  } finally { if (gen === pageGen) watching.delete(l.id); }
}

function dvrBlock(l) {
  const d = dvr[l.id];
  if (!d) return `<span class="skel" style="width:60%;height:32px"></span>`;
  if (d.dvr_off) return `<p class="faint small">Channels DVR is switched off in <a href="#/settings/outputs">Settings</a>: coax does not sync this lineup or add new ones until it is switched on.</p>`;
  if (d.dvr_url_set === false || d.base_url_set === false) {
    const missing = d.dvr_url_set === false ? "Channels DVR URL" : "coax base URL";
    return `<div class="row" style="justify-content:space-between;gap:12px;flex-wrap:wrap"><p class="faint small">${can("admin") ? `Set the ${missing} in <a href="#/settings/${d.dvr_url_set === false ? "outputs" : "general"}">Settings</a> to add this lineup with one click.` : `This lineup can be added with one click once the ${missing} is set. An admin sets it in Settings.`}</p>
      <button class="btn btn-primary btn-sm" disabled>${icon("plug")}Add to Channels DVR</button></div>`;
  }
  const sync = d.last_sync;
  const syncText = sync
    ? `Last synced with Channels DVR: ${esc(fmtAgo(sync.at))}${sync.ok ? "" : ` <span class="badge badge-bad" title="${esc(sync.error)}">failed</span>`}`
    : d.dvr?.added_at ? `Added to Channels DVR ${esc(fmtAgo(d.dvr.added_at))}` : "";
  const plain = (e) => /timed out|Max retries|refused|unreachable|Name or service/i.test(e || "")
    ? "Can't reach Channels DVR. Check the DVR server URL in Settings and that the DVR is running."
    : String(e || "").split("\n")[0].slice(0, 160);
  const err = d.error && !d.in_dvr ? `<p class="faint small" style="color:var(--bad)" data-pop="${esc(d.error)}" data-pop-sub="Details (also on the Logs page)">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} ${esc(plain(d.error))}</p>` : "";
  // Channels DVR files programs by number: until a renumber's whole-guide refresh goes through, moved channels can show the wrong programs.
  const refresh = d.guide_refresh_error ? `<p class="faint small" style="color:var(--warn)" data-pop="${esc(d.guide_refresh_error)}" data-pop-sub="Details (also on the Logs page)">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} The guide refresh Channels DVR needs after a channel number changed has not gone through, so renumbered channels may show no programs or another channel's. coax tries again every 5 minutes.</p>` : "";
  return `${err}${refresh}<div class="row" style="justify-content:space-between;gap:12px;flex-wrap:wrap">
    <span class="faint small">${syncText}</span>
    <div class="row" style="flex-wrap:wrap;gap:8px">${d.in_dvr || d.dvr ? `<button class="btn btn-ghost btn-sm" data-act="dvr-sync">${icon("refresh")}Sync now</button>` : ""}
    <button class="btn btn-primary btn-sm" data-act="dvr">${icon("plug")}${d.in_dvr ? "Update in Channels DVR" : "Add to Channels DVR"}</button></div></div>`;
}

// One dest's live block on a lineup card (Jellyfin/Emby), cloned from dvrBlock's shape.
// d keys: dest block, last_sync, live_enabled, dest_url_set, base_url_set, overlap, in_server,
// tuner_id, guide_id, programmes_at, shadowed, error.
function liveBlock(l, dest) {
  const n = LIVE_DESTS_UI[dest].name;
  // Nothing to show (and no status was fetched) when this dest's gate is off for a
  // lineup that never opted in: the card slot stays empty instead of repeating a
  // "live TV is switched off" note for every lineup on the page. The gate check is
  // guarded (typeof) so an extracted/stubbed copy without the page config still
  // renders its blocks; in the page, liveCfg is always declared.
  const cfgNow = typeof liveCfg !== "undefined" ? liveCfg : null;
  const gateOn = !cfgNow || cfgNow[dest]?.live_enabled === true;
  const hasDestBlock = !!l && Object.prototype.hasOwnProperty.call(l, dest);
  if (!gateOn && !hasDestBlock) return "";
  const d = live[dest][l.id];
  if (!d) return `<span class="skel" style="width:60%;height:32px"></span>`;
  if (d.error && !d.dest) return `<p class="faint small" style="color:var(--bad)">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} ${n} live TV status could not load: ${esc(String(d.error).split("\n")[0].slice(0, 160))}</p>`;
  if (d.live_enabled === false) {
    // I2 cosmetic: only claim the tuner stays when one was actually made (recorded tuner/guide
    // ids in the block or the status) -- an empty {} block made nothing, so saying a tuner
    // stays would be false. Block presence alone still offers Remove below.
    const blk = d[dest] || {};
    const hasRecorded = !!(blk.tuner_id || blk.guide_id || d.tuner_id || d.guide_id);
    const text = `<p class="faint small">${n} live TV is switched off in <a href="#/settings/outputs">Settings</a>: coax does not sync this lineup's live tuner${hasRecorded ? `, but the tuner coax made stays in ${n}` : ""}.</p>`;
    // I2: paused is not torn down — a present block (even {}) still offers Remove.
    if (d[dest] == null) return text;
    return `<div class="row" style="justify-content:space-between;gap:12px;flex-wrap:wrap">${text}<button class="btn btn-ghost btn-sm btn-danger" data-act="${dest}-remove" data-need="admin">${icon("trash")}Remove</button></div>`;
  }
  if (d.dest_url_set === false || d.base_url_set === false) {
    const missing = d.dest_url_set === false ? `${n} URL` : "coax base URL";
    return `<div class="row" style="justify-content:space-between;gap:12px;flex-wrap:wrap"><p class="faint small">${can("admin") ? `Set the ${missing} in <a href="#/settings/${d.dest_url_set === false ? "outputs" : "general"}">Settings</a> to add this lineup with one click.` : `This lineup can be added with one click once the ${missing} is set. An admin sets it in Settings.`}</p>
      <button class="btn btn-primary btn-sm" disabled>${icon("plug")}Add to ${n} live TV</button></div>`;
  }
  const sync = d.last_sync;
  const syncText = sync
    ? `Last synced: ${esc(fmtAgo(sync.at))}${sync.ok ? "" : ` <span class="badge badge-bad" title="${esc(sync.error)}">failed</span>`}`
    : d[dest]?.added_at ? `Added ${esc(fmtAgo(d[dest].added_at))}` : "";
  const plain = (e) => /timed out|Max retries|refused|unreachable|Name or service/i.test(e || "")
    ? `Can't reach ${n}. Check the ${n} URL in Settings and that ${n} is running.`
    : String(e || "").split("\n")[0].slice(0, 160);
  const err = d.error && !d.in_server ? `<p class="faint small" style="color:var(--bad)" data-pop="${esc(d.error)}" data-pop-sub="Details (also on the Logs page)">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} ${esc(plain(d.error))}</p>` : "";
  const shadow = d.shadowed ? `<p class="faint small" style="color:var(--warn)">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} Another guide provider in ${esc(n)} covers all tuners and may shadow coax's guide. coax left it alone — scope or remove it in ${esc(n)}'s dashboard if programs are missing.</p>` : "";
  const provisioning = d.in_server && !d.programmes_at ? `<span class="faint small">Provisioning… guide programs usually appear within a minute or two.</span>` : "";
  const hasBlock = !!d[dest];
  return `${err}${shadow}<div class="row" style="justify-content:space-between;gap:12px;flex-wrap:wrap">
    <span class="faint small">${syncText} ${provisioning}</span>
    <div class="row" style="flex-wrap:wrap;gap:8px">${hasBlock ? `<button class="btn btn-ghost btn-sm" data-act="${dest}-sync">${icon("refresh")}Sync now</button><button class="btn btn-ghost btn-sm btn-danger" data-act="${dest}-remove" data-need="admin">${icon("trash")}Remove</button>` : ""}
    <button class="btn btn-primary btn-sm" data-act="${dest}">${icon("plug")}${d.in_server ? `Update in ${n} live TV` : `Add to ${n} live TV`}</button></div></div>`;
}

// Repaint a live block every 2 s while provisioning, for at most 2 minutes (clone of watchCols).
async function watchLive(l, dest) {
  const gen = pageGen;
  const loadAtStart = loadGen;
  const key = dest + "~" + l.id;
  const running = watchingLive.has(key);
  watchingLive.set(key, 60);
  if (running) return;
  try {
    while (watchingLive.get(key) > 0) {
      await new Promise((done) => setTimeout(done, 2000));
      if (gen !== pageGen || loadAtStart !== loadGen) return;
      let got;
      try { got = await api["lineup" + (dest === "jellyfin" ? "Jellyfin" : "Emby")](l.id); }
      catch (e) { got = { error: e.message }; }
      if (gen !== pageGen || loadAtStart !== loadGen) return;   // stale: neither cache nor card (a later render reads the cache)
      live[dest][l.id] = got;
      const slot = $(`[data-id="${CSS.escape(l.id)}"] [data-${dest}]`, root);
      if (slot) slot.innerHTML = liveBlock(l, dest);
      const badge = $(`[data-id="${CSS.escape(l.id)}"] [data-${dest}-badge]`, root);
      if (badge) badge.innerHTML = live[dest][l.id]?.in_server ? `<span class="badge badge-ok"><span class="dot"></span>${LIVE_DESTS_UI[dest].badge}</span>` : "";
      const provisioning = !live[dest][l.id]?.in_server || !live[dest][l.id]?.programmes_at;
      watchingLive.set(key, provisioning ? watchingLive.get(key) - 1 : 0);
    }
  } finally {
    if (gen === pageGen) {
      watchingLive.delete(key);
      // A load landed during this watcher's life: if the entry was refreshed meanwhile
      // (a newer watchLive call saw it running and returned), restart as the current
      // generation so polling actually continues instead of stranding the card.
      if (loadAtStart !== loadGen) watchLive(l, dest);
    }
  }
}

function render() {
  const list = $("#lList", root);
  if (!lineups.length) {
    list.style.gridTemplateColumns = "1fr";
    // A failed load says so with a retry, never "No lineups yet" (which invites creating a duplicate).
    list.innerHTML = loadFailed
      ? `<div class="card">${emptyState({ art: "tv", title: "Lineups could not load", text: "coax did not answer. Your lineups were not changed.", actions: `<button class="btn btn-primary" data-act="retry-load">${icon("refresh")}Retry</button>` })}</div>`
      : `<div class="card">${emptyState({ art: "tv", title: "No lineups yet", text: "Create a lineup, put channels in it, then add its M3U URL to your DVR as a custom source.", actions: `<button class="btn btn-primary" data-act="add">${icon("plus")}New lineup</button>` })}</div>`;
    return;
  }
  list.style.gridTemplateColumns = "";
  list.innerHTML = lineups.map((l) => {
    const m3u = base + routes.outputM3u(l.id), xml = base + routes.outputXmltv(l.id);
    const n = (l.channels || []).length;
    const enabled = channels.filter((c) => (l.channels || []).includes(c.id) && c.enabled !== false).length;
    const g = l.guide || "per-channel";
    const hint = g === "xmltv"
      ? `In the DVR add a custom M3U source with the playlist URL, and set its guide to the XMLTV URL.`
      : g === "gracenote"
        ? `In the DVR add a custom M3U source with the playlist URL. Station IDs map the guide automatically.`
        : `Add a custom M3U source with the playlist URL, and set its XMLTV guide URL for channels without a station ID.`;
    const on = l.enabled !== false;
    return `<article class="card lineup-card${on ? "" : " is-off"}" data-id="${esc(l.id)}">
      <div class="card-head lineup-head"><div class="lineup-title"><h3 class="ellip" data-pop="${esc(l.name)}">${esc(l.name)}</h3><div class="lineup-pills">${on ? "" : `<span class="badge badge-warn"><span class="dot"></span>Off</span>`}<span class="badge ${guideBadge(g)}">${esc(g)}</span><span data-dvr-badge>${dvr[l.id]?.in_dvr ? `<span class="badge badge-ok"><span class="dot"></span>In Channels DVR</span>` : ""}</span><span data-jellyfin-badge>${live.jellyfin[l.id]?.in_server ? `<span class="badge badge-ok"><span class="dot"></span>In Jellyfin live</span>` : ""}</span><span data-emby-badge>${live.emby[l.id]?.in_server ? `<span class="badge badge-ok"><span class="dot"></span>In Emby live</span>` : ""}</span></div></div>
        <div class="row">${switchHtml("", on, "", `data-power aria-label="${esc(l.name)} on or off" title="${on ? "On" : "Off"}"`)}<button class="btn btn-ghost btn-sm btn-icon" data-act="edit" aria-label="Edit ${esc(l.name)}">${icon("edit")}</button><button class="btn btn-ghost btn-sm btn-icon btn-danger" data-act="delete" data-need="admin" aria-label="Delete ${esc(l.name)}">${icon("trash")}</button></div></div>
      <div class="card-body stack" style="gap:12px">
        <div class="row" style="gap:24px"><div><div class="stat-label">Channels</div><div class="stat-value">${fmtInt(n)}</div></div><div><div class="stat-label">Enabled</div><div class="stat-value">${fmtInt(enabled)}</div></div><div><div class="stat-label">Id</div><div class="stat-value" style="font-size:14px;margin-top:5px">${esc(l.id)}</div></div></div>
        <div class="copy-field"><span class="tag">M3U</span><code title="${esc(m3u)}">${esc(m3u)}</code><button class="btn btn-ghost btn-sm btn-icon" data-copy="${esc(m3u)}" aria-label="Copy M3U URL">${icon("copy")}</button></div>
        <div class="copy-field"><span class="tag">XMLTV</span><code title="${esc(xml)}">${esc(xml)}</code><button class="btn btn-ghost btn-sm btn-icon" data-copy="${esc(xml)}" aria-label="Copy XMLTV URL">${icon("copy")}</button></div>
        <p class="faint small">${icon("info", 'style="width:13px;height:13px;vertical-align:-2px"')} ${hint}</p>
        ${l.number_lineup ? `<div class="row" style="flex-wrap:wrap;gap:8px"><button class="btn btn-ghost btn-sm" data-act="match">${icon("wand")}Match ${esc(l.number_lineup_name || "the TV provider's lineup")}</button><span class="faint small" data-match></span></div>` : ""}
        <div class="stack" style="gap:8px;border-top:1px solid var(--border);padding-top:12px" data-dvr>${dvrBlock(l)}</div>
        <div class="stack" style="gap:8px;border-top:1px solid var(--border);padding-top:12px" data-jellyfin>${liveBlock(l, "jellyfin")}</div>
        <div class="stack" style="gap:8px;border-top:1px solid var(--border);padding-top:12px" data-emby>${liveBlock(l, "emby")}</div>
        <div data-cols>${collectionsBlock(l)}</div>
      </div></article>`;
  }).join("");
}

async function onClick(e) {
  const cp = e.target.closest("[data-copy]");
  if (cp) { copyText(cp.dataset.copy); return; }
  const modeBtn = e.target.closest("[data-col-mode]");
  if (modeBtn) {
    const ml = lineups.find((x) => x.id === modeBtn.closest("[data-id]")?.dataset.id);
    await busy(modeBtn, async () => {
      const toMine = modeBtn.dataset.colMode === "mine";
      try { await api.setCollectionMode({ group: modeBtn.dataset.group, mode: modeBtn.dataset.colMode }); toast("Channel collection moved", toMine ? `${modeBtn.dataset.group} now has its own collection.` : `${modeBtn.dataset.group} now goes into your collection.`, "ok"); }
      catch (err) { toastError("Could not move the Channel collection", err); }
    });
    if (ml) watchCols(ml);
    return;
  }
  const retry = e.target.closest("[data-cols-retry]");
  if (retry) {
    const rl = lineups.find((x) => x.id === retry.closest("[data-id]")?.dataset.id);
    if (rl) await busy(retry, () => loadCols(rl));
    return;
  }
  const a = e.target.closest("[data-act]");
  if (!a) return;
  const l = lineups.find((x) => x.id === a.closest("[data-id]")?.dataset.id);
  if (a.dataset.act === "retry-load") { await load(); return; }
  if (a.dataset.act === "add") editModal(null);
  else if (a.dataset.act === "dvr") dvrModal(l);
  else if (a.dataset.act === "match") await busy(a, () => matchLineup(l));
  else if (a.dataset.act === "dvr-sync") {
    await busy(a, async () => {
      try {
        const r = await api.syncLineupDvr(l.id);
        toast("Synced with Channels DVR", r?.guide_started ? "Channels reloaded and guide download started." : "Channels reloaded.", "ok");
      } catch (err) { toastError("Sync failed", err); }
    });
    await loadDvr(loadGen);
  }
  else if (a.dataset.act === "jellyfin") liveModal(l, "jellyfin");
  else if (a.dataset.act === "emby") liveModal(l, "emby");
  else if (a.dataset.act === "jellyfin-sync" || a.dataset.act === "emby-sync") {
    const dest = a.dataset.act.startsWith("jellyfin") ? "jellyfin" : "emby";
    const n = LIVE_DESTS_UI[dest].name;
    await busy(a, async () => {
      try { await api["syncLineup" + (dest === "jellyfin" ? "Jellyfin" : "Emby")](l.id); toast(`Synced with ${n} live TV`, "", "ok"); }
      catch (err) { toastError("Sync failed", err); }
    });
    await loadLive(loadGen);
    watchLive(l, dest);
  }
  else if (a.dataset.act === "jellyfin-remove" || a.dataset.act === "emby-remove") {
    const dest = a.dataset.act.startsWith("jellyfin") ? "jellyfin" : "emby";
    const n = LIVE_DESTS_UI[dest].name;
    if (!(await confirmDialog({ title: `Remove ${l.name} from ${n} live TV?`, message: `coax deletes the tuner and guide it made in ${n} for this lineup. Channels in coax stay.`, confirm: "Remove", danger: true }))) return;
    await busy(a, async () => {
      try { await api["removeLineup" + (dest === "jellyfin" ? "Jellyfin" : "Emby")](l.id); toast(`Removed from ${n} live TV`, l.name, "ok"); }
      catch (err) { toastError("Remove failed", err); }
    });
    await load();
  }
  else if (a.dataset.act === "edit") editModal(l);
  else if (a.dataset.act === "delete") {
    if (!(await confirmDialog({ title: `Delete ${l.name}?`, message: "Channels stay; only this lineup and its URLs go away. Remove the source from your DVR too.", confirm: "Delete", danger: true }))) return;
    try { await api.deleteLineup(l.id); invalidate("lineups"); toast("Lineup deleted", l.name, "ok"); await load(); } catch (err) { toastError("Delete failed", err); }
  }
}

// The on/off switch: a lineup switched off serves an empty playlist, so Channels DVR drops its channels (same
// numbers when it comes back on).
async function onPower(e) {
  const t = e.target.closest("[data-power]");
  if (!t) return;
  const l = lineups.find((x) => x.id === t.closest("[data-id]")?.dataset.id);
  if (!l) return;
  t.disabled = true;
  try {
    await api.updateLineup(l.id, { enabled: t.checked });
    toast(t.checked ? "Lineup on" : "Lineup off", t.checked ? `${l.name}: its channels come back in Channels DVR.` : `${l.name}: its channels leave Channels DVR.`, t.checked ? "ok" : "warn", 8000);
    invalidate("lineups");
  } catch (err) { toastError("Could not switch the lineup", err); }
  await load();
}

function editModal(l) {
  let guide = l?.guide || "gracenote";
  const m = openModal({
    title: l ? `Edit ${l.name}` : "New lineup",
    body: `<div class="stack">
      <div class="field"><label for="lName">Name</label><input class="input" id="lName" value="${esc(l?.name || "")}" placeholder="Cable, Sports, NFL…" autofocus></div>
      <div class="field"><span class="label">Guide source</span><div class="preset-grid" style="grid-template-columns:repeat(2,1fr)">${GUIDES.map(([v, n, d]) => `<label class="preset"><input type="radio" name="lg" value="${v}" ${guide === v ? "checked" : ""}><span class="p-name">${n}</span><span class="p-desc">${d}</span></label>`).join("")}</div></div>
      <div class="field"><label for="lSort">Channel order in Channels DVR</label><select class="input" id="lSort">
        <option value="manual" ${(l?.sort || "manual") === "manual" ? "selected" : ""}>Coax order (as arranged on the Channels page)</option>
        <option value="provider" ${l?.sort === "provider" ? "selected" : ""}>Provider channel number</option>
        <option value="alpha" ${l?.sort === "alpha" ? "selected" : ""}>Alphabetical</option></select>
        <span class="hint">Matters when Channels DVR numbers the source itself; auto-number for this lineup follows it too.</span></div>
      <div class="field"><label for="lStart">Start numbering at <span class="faint">(optional)</span></label><input class="input mono" id="lStart" inputmode="numeric" value="${esc(l?.start_number ?? "")}" placeholder="Use each channel's own number">
        <span class="hint">Numbers this lineup's channels from here, in the order above (e.g. A to Z from 1000). Only affects this lineup.</span></div>
      <div class="field"><label for="lReal">Use a TV provider's channel numbers <span class="faint">(optional)</span></label><select class="input" id="lReal">
        <option value="">No, use coax numbers</option>${l?.number_lineup ? `<option value="${esc(l.number_lineup)}" selected>${esc(l.number_lineup)}</option>` : ""}</select>
        <span class="hint" id="lRealErr" style="color:var(--warn);display:none"></span><span class="hint">Channels take their numbers on this cable, satellite or streaming lineup (from the Auto-match region in Settings), matched by Gracenote station, call sign or name. Replaces the start number.</span></div>
      <div id="lRealMore" style="display:${l?.number_lineup ? "" : "none"}">
      <div class="field"><label for="lBlock">Number other channels from <span class="faint">(optional)</span></label><input class="input mono" id="lBlock" inputmode="numeric" value="${esc(l?.block_start ?? "")}" placeholder="The next thousand after the TV lineup">
        <span class="hint">Channels the TV lineup does not carry (XMLTV only, team and event channels, other Gracenote channels) are numbered from here, in coax order. Empty: the next thousand after the lineup's highest number, with room for it to grow.</span>
        <span class="hint">The channels numbered from the TV lineup are also a group of their own under Channel collections, named after it.</span></div>
      <label class="switch" style="margin-top:12px"><input type="checkbox" id="lTuner" ${l?.tuner_numbers === false ? "" : "checked"}><span class="track"></span><span>HDHomeRun channels keep the tuner's numbers</span></label>
      </div>
      <label class="switch" style="margin-top:12px"><input type="checkbox" id="lSplit" ${l?.direct_hls ? "checked" : ""}><span class="track"></span><span>Serve HLS channels as their own HLS source in Channels DVR</span></label>
      <span class="hint">Channels whose main stream is an HLS playlist (FastChannels and its DRM bridge) go to a second source named after this lineup, so their extra audio tracks and subtitles reach clients. The rest stay in this lineup's MPEG-TS source. Needs transcoding off. Off: one MPEG-TS source for everything.</span>
      ${l ? "" : `<label class="switch"><input type="checkbox" id="lAll"><span class="track"></span><span>Start with every channel</span></label>`}
      <p class="faint small">Add channels to lineups from the Channels page (the Lineups column or a bulk selection).</p></div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>${l ? "Save" : "Create lineup"}</button>`,
  });
  $$('input[name="lg"]', m.el).forEach((r) => (r.onchange = () => (guide = r.value)));
  $("#lReal", m.el).onchange = (e) => ($("#lRealMore", m.el).style.display = e.target.value ? "" : "none");
  api.tvLineups().then((found) => {
    const sel = $("#lReal", m.el);
    const cur = sel.value;
    sel.innerHTML = `<option value="">No, use coax numbers</option>` + found.map((t) => `<option value="${esc(t.id)}" data-name="${esc(t.name)}">${esc(t.name)} (${esc(t.id)})</option>`).join("");
    if (cur && !found.some((t) => t.id === cur)) sel.insertAdjacentHTML("beforeend", `<option value="${esc(cur)}">${esc(cur)}</option>`);
    sel.value = cur;
  }).catch((err) => {   // the choice stays at coax numbers (or the saved one); say why the list is empty
    const box = $("#lRealErr", m.el);
    box.textContent = `Could not list TV lineups: ${err?.message || err}`;
    box.style.display = "";
  });
  $("[data-save]", m.el).onclick = (e) => busy(e.currentTarget, async () => {
    const name = $("#lName", m.el).value.trim();
    if (!name) { toast("Name is required", "", "warn"); return; }
    try {
      const sort = $("#lSort", m.el).value;
      const startRaw = $("#lStart", m.el).value.trim();
      if (startRaw && !/^\d+$/.test(startRaw)) { toast("Start number must be a whole number", "", "warn"); return; }
      const start_number = startRaw ? Number(startRaw) : null;
      const number_lineup = $("#lReal", m.el).value;
      const blockRaw = $("#lBlock", m.el).value.trim();
      if (blockRaw && !/^\d+$/.test(blockRaw)) { toast("The number to start other channels from must be a whole number", "", "warn"); return; }
      const more = { block_start: blockRaw ? Number(blockRaw) : null, tuner_numbers: $("#lTuner", m.el).checked,
                     direct_hls: $("#lSplit", m.el).checked };
      const tvName = $("#lReal", m.el).selectedOptions[0]?.dataset.name;   // unknown while the list could not load: keep the saved one
      if (tvName) more.number_lineup_name = tvName;
      if (l) await api.updateLineup(l.id, { name, guide, sort, start_number, number_lineup, ...more });
      else await api.createLineup({ name, guide, sort, start_number, number_lineup, ...more, all_channels: $("#lAll", m.el).checked });
      invalidate("lineups");
      m.close();
      toast(l ? "Lineup saved" : "Lineup created", name, "ok");
      await load();
    } catch (err) { toastError("Could not save lineup", err); }
  });
}

// Add (or update) the lineup as a custom M3U source in Channels DVR.
function dvrModal(l) {
  const d = dvr[l.id] || {};
  const def = d.defaults || {};
  const src = d.source || {};
  let guide = def.guide || "gracenote_xmltv";
  const numbering = (d.dvr?.numbering ?? src.numbering ?? def.numbering) || "";
  const start = d.dvr?.start_number || src.start_number || def.start_number || "";
  const logos = d.dvr?.logos ?? src.logos ?? def.logos ?? "guide";
  const radio = (name, value, checked, title, desc) => `<label class="preset"><input type="radio" name="${name}" value="${esc(value)}" ${checked ? "checked" : ""}><span class="p-name">${esc(title)}</span><span class="p-desc">${esc(desc)}</span></label>`;
  const m = openModal({
    title: d.in_dvr ? `Update ${l.name} in Channels DVR` : `Add ${l.name} to Channels DVR`,
    body: `<div class="stack">
      <div class="field"><span class="label">Guide data</span><div class="preset-grid" style="grid-template-columns:1fr">${DVR_GUIDES.map(([v, n, desc]) => radio("dg", v, guide === v, n, desc)).join("")}</div></div>
      <div class="field"><span class="label">Channel numbers</span><div class="preset-grid" style="grid-template-columns:repeat(2,1fr)">
        ${radio("dn", "", numbering !== "ignore", "Use coax numbers", "The numbers you set on the Channels page.")}
        ${radio("dn", "ignore", numbering === "ignore", "Ignore playlist numbers", "The DVR numbers channels from a start number.")}</div>
        <div class="row" id="dStartRow" style="gap:8px;${numbering === "ignore" ? "" : "display:none"}"><label for="dStart" class="small">Start at</label><input class="input" id="dStart" inputmode="numeric" style="max-width:140px" value="${esc(start || "1000")}"></div></div>
      <div class="field"><span class="label">Channel logos</span><div class="preset-grid" style="grid-template-columns:repeat(2,1fr)">
        ${radio("dl", "guide", logos === "guide", "Use guide logos", "Logos from the guide data.")}
        ${radio("dl", "", logos !== "guide", "Use playlist logos", "The logos set in coax.")}</div></div>
      <div class="field"><label for="dName">Source name</label><input class="input" id="dName" value="${esc(def.name || "coax " + l.name)}"><span class="hint">Shown in the DVR's Sources list. The source key is ${esc(d.key || "")}.</span></div>
      <p class="faint small">coax reloads this source in the DVR automatically whenever you change its channels.</p>
      <p class="faint small">Channels DVR may tune ${esc(def.limit)} channels at once from this source. coax holds each provider to its own line limits, and a channel tuned with every line taken plays a short "We've reached our stream limit" message.</p></div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>${icon("plug")}${d.in_dvr ? "Update source" : "Add to Channels DVR"}</button>`,
  });
  $$('input[name="dg"]', m.el).forEach((r) => (r.onchange = () => (guide = r.value)));
  $$('input[name="dn"]', m.el).forEach((r) => (r.onchange = () => { $("#dStartRow", m.el).style.display = r.value === "ignore" ? "" : "none"; }));
  $("[data-save]", m.el).onclick = (e) => busy(e.currentTarget, async () => {
    const num = $('input[name="dn"]:checked', m.el).value;
    const opts = {
      guide,
      numbering: num,
      start_number: num === "ignore" ? $("#dStart", m.el).value.trim() : "",
      logos: $('input[name="dl"]:checked', m.el).value,
      name: $("#dName", m.el).value.trim(),
    };
    if (num === "ignore" && !/^\d+$/.test(opts.start_number)) { toast("Start number must be a whole number", "", "warn"); return; }
    try {
      const r = await api.addLineupToDvr(l.id, opts);
      m.close();
      const parts = [r.created ? "Source added" : "Source updated", "channels reloaded", r.guide_started ? "guide download started" : "the DVR will fetch the guide shortly"];
      toast(r.created ? "Added to Channels DVR" : "Updated in Channels DVR", parts.join(", ") + ".", "ok", 6000);
      invalidate("lineups");
      await load();
    } catch (err) { toastError("Channels DVR did not accept the source", err); }
  });
}

// Add/Update one lineup in Jellyfin/Emby live TV: no options (coax numbers + coax guide, always),
// an overlap warning when another live lineup shares channels, then provision.
function liveModal(l, dest) {
  const n = LIVE_DESTS_UI[dest].name;
  const d = live[dest][l.id] || {};
  const overlap = d.overlap || [];
  const names = overlap.map((cid) => channels.find((c) => String(c.id) === String(cid))?.name || cid).join(", ");
  const overlapWarn = overlap.length
    ? `<p class="faint small" style="color:var(--warn)">${icon("alert", 'style="width:13px;height:13px;vertical-align:-2px"')} ${overlap.length} ${overlap.length === 1 ? "channel" : "channels"} — ${esc(names)} — ${overlap.length === 1 ? "is" : "are"} also in another ${esc(n)} live lineup. ${esc(n)} picks one tuner for guide matching, so some channels may show the wrong programs there; disjoint lineups are fine.</p>` : "";
  const m = openModal({
    title: d.in_server ? `Update ${l.name} in ${n} live TV` : `Add ${l.name} to ${n} live TV`,
    body: `<div class="stack">
      ${overlapWarn}
      <p class="faint small">coax makes one ${esc(n)} tuner for this lineup (your channel numbers) and its guide comes from coax's XMLTV, never ${esc(n)}'s own guide data. After that coax keeps it in step automatically: rename a channel or renumber it and the tuner follows.</p>
      <p class="faint small">Remove (on the lineup card) deletes only the tuner and guide coax made in ${esc(n)} for this lineup. Nothing else in ${esc(n)} is touched.</p></div>`,
    foot: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-save>${icon("plug")}${d.in_server ? `Update in ${n} live TV` : `Add to ${n} live TV`}</button>`,
  });
  $("[data-save]", m.el).onclick = (e) => busy(e.currentTarget, async () => {
    try {
      const r = await api["addLineupTo" + (dest === "jellyfin" ? "Jellyfin" : "Emby")](l.id);
      m.close();
      // The add is queued server-side now: provisioning runs in the background, so
      // watchLive below polls the status until the tuner/guide are reported live.
      toast(r?.queued ? (d.in_server ? `Updating in ${n} live TV` : `Adding to ${n} live TV`)
                      : (d.in_server ? `Updated in ${n} live TV` : `Added to ${n} live TV`),
            r?.queued ? "Provisioning in the background; the tuner and guide appear shortly."
                      : "Tuner created; guide programs usually appear within a minute or two.", "ok", 6000);
      invalidate("lineups");
      await load();
      watchLive(l, dest);
    } catch (err) { toastError(`Add to ${n} live TV failed`, err); }
  });
}
