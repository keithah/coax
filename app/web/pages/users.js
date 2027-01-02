// Users: who may sign in, what each one sees, their profiles and devices (admin only; kept in /data/users.json).
import { api } from "../api.js";
import { $, esc, icon, toast, toastError, busy, confirmDialog, copyText, fmtAgo, openModal, skeletonCards, switchHtml, checkHtml, can } from "../ui.js";
import { invalidate, loadConfig } from "../state.js";

const POLL = 5000;
const USER_ROLES = [["viewer", "Viewer"], ["recorder", "Recorder"], ["manager", "Manager"], ["admin", "Admin"]];
const DEVICE_KIND = { app: "App", tv: "TV", home: "Home device" };
const HOME_LIMITS = "At home, anyone can still play any channel without signing in. Require sign-in at home (Settings > Access) makes browsers and coax's apps sign in. Stream addresses, playlists and HDHomeRun stay open. IPTV apps at home follow the default user's access, unless they use a user's app password.";
const NO_MAIN_PIN = "The main profile has no PIN, so anyone on this account can open it and change these limits.";

let root, timer, loadGen = 0;
let data = { accounts: [], users: [] }, lineups = [], channels = [], signinHome = false;
let mail = { ready: false, verify: false };   // from the settings an admin reads
let open = new Set(), drafts = {}, devices = {}, deviceGen = {}, inviteGen = 0, inviteSeq = 0, inviteModal;

// ---------- What a row says ----------
export function accessSummary(u, lineups) {
  if (u.role === "manager" || u.role === "admin") return "Everything";
  const g = u.grants;
  const base = g.lineups === "all" ? "All lineups"
    : g.lineups.map((id) => lineups.find((l) => l.id === id)?.name).filter(Boolean).join(", ") || "No lineups";
  const counts = [g.add.length && `+${g.add.length}`, g.cut.length && `-${g.cut.length}`].filter(Boolean);
  if (!counts.length) return base;
  return `${base} (${counts.join(", ")} channel${(g.add.length || g.cut.length) === 1 && counts.length === 1 ? "" : "s"})`;
}

export function userHead(u, lineups, signinHome) {
  const off = u.default && signinHome;
  const role = USER_ROLES.find(([id]) => id === u.role)?.[1] || "No access";
  return `<span class="us-name"><b>${esc(u.name)}</b>${u.default ? ` <span class="badge">Home, no sign-in</span>` : ""}${u.blocked ? ` <span class="badge badge-bad">Blocked</span>` : ""}</span>
    <span class="us-role">${role}</span><span class="us-sum">${esc(accessSummary(u, lineups))}</span>
    <span class="us-count">${u.devices} device${u.devices === 1 ? "" : "s"}</span><span class="us-used faint">${u.used ? esc(fmtAgo(u.used)) : ""}</span>
    ${off ? `<span class="us-note">While sign-in at home is required, a new device joins this user only when one of its devices links it. Its devices, and IPTV apps at home without a user's app password, still use it.</span>` : ""}`;
}

// ---------- Unsaved edits of an open row: only what was touched ----------
const same = (a, b) => (Array.isArray(a) && Array.isArray(b) ? JSON.stringify([...a].sort()) === JSON.stringify([...b].sort()) : a === b);
// Channels are kept and sent as what was ticked and unticked, never as whole lists: those would undo another admin's.
const applied = (list, add = [], remove = []) => [...list, ...add.filter((id) => !list.includes(id))].filter((id) => !remove.includes(id));
const pending = (list, add = [], remove = []) => [add.filter((id) => !list.includes(id)), remove.filter((id) => list.includes(id))];
const grantsOf = (u, d = {}) => ({ lineups: d.lineups ?? u.grants.lineups,
  add: applied(u.grants.add, d.add_add, d.add_remove), cut: applied(u.grants.cut, d.cut_add, d.cut_remove) });

// A profile's unsaved edits, without a ceiling that the account's role (as edited) is no longer above: the server
// refuses it, and the picker no longer offers it.
function profileEdits(u, d, p) {
  const out = { ...d.profiles?.[p.id] };
  if (out.role && USER_ROLES.findIndex(([id]) => id === out.role) >= USER_ROLES.findIndex(([id]) => id === (d.role ?? u.role))) delete out.role;
  if (out.cut_add || out.cut_remove) out.cut = applied(p.cut, out.cut_add, out.cut_remove);
  return out;
}

export function changes(u, d = {}) {
  const user = {}, profiles = {};
  for (const k of ["name", "role"]) if (d[k] !== undefined && d[k] !== u[k]) user[k] = d[k];
  const grants = {};
  for (const k of ["cut", "add"]) [grants[`${k}_add`], grants[`${k}_remove`]] = pending(u.grants[k], d[`${k}_add`], d[`${k}_remove`]);
  if (d.lineups !== undefined && !same(d.lineups, u.grants.lineups)) grants.lineups = d.lineups;
  if (grants.lineups !== undefined || Object.values(grants).some((v) => v.length)) user.grants = grants;
  for (const p of u.profiles) {
    const touched = profileEdits(u, d, p), out = {};
    for (const k of ["name", "role"]) if (touched[k] !== undefined && touched[k] !== p[k]) out[k] = touched[k];
    const [add, remove] = pending(p.cut, touched.cut_add, touched.cut_remove);
    if (add.length || remove.length) Object.assign(out, { cut_add: add, cut_remove: remove });
    if (Object.keys(out).length) profiles[p.id] = out;
  }
  return { user, profiles };
}

export const dirtyRow = (u, d) => { const c = changes(u, d); return !!(Object.keys(c.user).length || Object.keys(c.profiles).length); };

// The profiles as the row shows them: saved, with the unsaved edits over them.
const profilesOf = (u, d = {}) => u.profiles.map((p) => ({ ...p, ...profileEdits(u, d, p) }));

// ---------- The home warnings ----------
export function limits(u, d, signinHome) {
  const g = grantsOf(u, d), profiles = profilesOf(u, d);
  const userLimit = g.lineups !== "all" || g.cut.length > 0;
  // Under a manager or an admin the server says recorder for a ceiling nobody set: not a limit to warn about.
  const role = d?.role ?? u.role, above = role === "manager" || role === "admin";
  const limited = (p) => !!(p.role && !(above && p.role === "recorder")) || p.cut.length > 0;
  const profileLimit = profiles.some(limited);
  const main = profiles.find((p) => p.owner);
  return {
    access: !signinHome && userLimit,
    profiles: !signinHome && !userLimit && profileLimit,
    mainPin: !!main && !main.pin && profiles.some((p) => !p.owner && (limited(p) || p.pin)),
  };
}
const warn = (text) => `<p class="small us-warn">${text}</p>`;

// Only the main profile can be a manager or an admin, so every other one is at most a recorder.
export function ceilingOptions(userRole, value) {
  const above = userRole === "manager" || userRole === "admin";
  // The server reports an unset ceiling under a manager or an admin as recorder, which is the same thing.
  const chosen = value === "viewer" ? "viewer" : "";
  const first = `Same as the account${above ? " (up to recorder)" : ""}`;
  return `<option value=""${chosen ? "" : " selected"}>${first}</option>`
    + (userRole === "viewer" ? "" : `<option value="viewer"${chosen ? " selected" : ""}>Viewer</option>`);
}

// ---------- The four parts of an open row ----------
export function accountHtml(u, d = {}, admins = 2) {
  const role = d.role ?? u.role;
  const last = u.role === "admin" && !u.default && !u.blocked && admins < 2;
  const known = USER_ROLES.some(([id]) => id === role);
  return `<h3>Account</h3><div class="form-grid">
    <div class="field"><label>Name</label><input class="input" data-d="name" data-f="name" maxlength="64" autocomplete="off" autocapitalize="none" spellcheck="false" aria-label="Name" value="${esc(d.name ?? u.name)}"></div>
    <div class="field"><label>Role</label><select class="input" data-d="role" data-f="role" aria-label="Role"${last ? ` disabled title="The only admin: make another account an admin first"` : ""}>${known ? "" : `<option value="" selected disabled>No access</option>`}${USER_ROLES.map(([id, name]) => `<option value="${id}"${id === role ? " selected" : ""}>${name}</option>`).join("")}</select></div>
  </div>${u.default ? "" : `
    <p class="small us-email">Email: ${u.email ? esc(u.email) : `<span class="faint">none</span>`}</p>
    <div class="row row-wrap" style="gap:8px">
      <button type="button" class="btn btn-sm" data-act="password" data-f="password">Change password</button>
      <button type="button" class="btn btn-sm" data-act="app" data-f="app">${u.app ? icon("check") : ""}App password</button>
      <button type="button" class="btn btn-sm btn-ghost btn-danger" data-act="delete" data-f="delete">${icon("trash")}Delete user</button></div>`}`;
}

export function accessHtml(u, d = {}, lineups, signinHome) {
  const g = grantsOf(u, d), all = g.lineups === "all";
  const check = (attrs, on, label) => `<label class="us-check">${checkHtml(on, attrs)}<span>${label}</span></label>`;
  return `<h3>Access</h3>
    ${u.role === "manager" || u.role === "admin" ? `<p class="faint small">Managers and admins see every channel. These choices apply to their profiles below manager.</p>` : ""}
    <div class="row row-wrap" style="gap:14px">${check(`data-all data-f="all"`, all, "All lineups")}${all ? "" : lineups.map((l) =>
    check(`data-lineup="${esc(l.id)}" data-f="lu-${esc(l.id)}"`, g.lineups.includes(l.id), `${esc(l.name)}${l.enabled === false ? ` <span class="faint">(off)</span>` : ""}`)).join("")}</div>
    <div class="row row-wrap" style="gap:8px">
      <button type="button" class="btn btn-sm" data-pick="cut" data-f="pick-cut">Cut channels (${g.cut.length})</button>
      <button type="button" class="btn btn-sm" data-pick="add" data-f="pick-add"${all && !g.add.length ? " disabled" : ""}>Add channels (${g.add.length})</button></div>
    ${limits(u, d, signinHome).access ? warn(HOME_LIMITS) : ""}`;
}

export function profilesHtml(u, d = {}, signinHome) {
  const role = d.role ?? u.role, warnings = limits(u, d, signinHome);
  const rows = profilesOf(u, d).map((p) => {
    const pid = esc(p.id ?? "");
    return `<div class="us-profile" data-p="${pid}">
      ${p.id ? `<input class="input input-sm" data-pf="name" data-f="pn-${pid}" maxlength="64" autocomplete="off" aria-label="Profile name" value="${esc(p.name)}">` : `<b class="ac-name">${esc(p.name)}</b>`}
      ${p.owner ? `<span class="badge">Main profile</span>` : `<select class="input input-sm" data-pf="role" data-f="pr-${pid}" aria-label="Highest role of ${esc(p.name)}">${ceilingOptions(role, p.role)}</select>`}
      <span class="faint small">${p.pin ? "PIN set" : "No PIN"}</span>
      <button type="button" class="btn btn-sm" data-act="pin" data-f="pin-${pid}">${p.pin ? "Change PIN" : "Set PIN"}</button>
      ${p.id ? `<button type="button" class="btn btn-sm" data-pick="pcut" data-f="pc-${pid}">Cut channels (${p.cut.length})</button>` : ""}
      ${p.owner ? "" : `<button type="button" class="btn btn-sm btn-ghost btn-danger" data-act="delprofile" data-f="pd-${pid}" aria-label="Remove ${esc(p.name)}">${icon("trash")}</button>`}</div>`;
  }).join("");
  return `<h3>Profiles</h3>${rows}
    <div><button type="button" class="btn btn-sm" data-act="addprofile" data-f="addprofile">${icon("plus")}Add profile</button></div>
    ${warnings.profiles ? warn(HOME_LIMITS) : ""}${warnings.mainPin ? warn(NO_MAIN_PIN) : ""}`;
}

export function userDeviceRow(d) {
  return `<div class="line-row dv-row us-device"><div style="min-width:0"><a class="ac-name dvr-device-link" data-f="stats-${esc(d.id)}" href="#/dvr?coax=${encodeURIComponent(d.id)}" title="${esc(d.name)}">${esc(d.name)}</a>
      <div class="faint small" style="overflow-wrap:anywhere">${esc(d.platform || DEVICE_KIND[d.kind] || d.kind)} · ${esc(d.profile)} · last used ${esc(fmtAgo(d.used))}</div></div>
    <div class="row" style="gap:8px"><button type="button" class="btn btn-sm" data-act="rename" data-dv="${esc(d.id)}" data-f="rn-${esc(d.id)}" aria-label="Rename ${esc(d.name)}">Rename</button>
      <button type="button" class="btn btn-sm btn-danger" data-act="signout" data-dv="${esc(d.id)}" data-f="so-${esc(d.id)}" aria-label="Sign out ${esc(d.name)}">Sign out</button></div></div>`;
}

function devicesHtml(list) {
  const body = !list ? `<span class="skel" style="height:40px"></span>` : list.error ? `<p class="faint small">${esc(list.error)}</p>`
    : list.length ? [...list].sort((a, b) => b.used - a.used).map(userDeviceRow).join("") : `<p class="faint small">No devices yet.</p>`;
  return `<h3>Devices</h3>${body}`;
}

export function footHtml(u, d) {
  return `${u.default ? "" : `<div>${switchHtml("", u.blocked, "Blocked", `data-block data-f="block"`)}<p class="faint small">A blocked user is signed out at once and cannot sign in. Nothing is deleted.</p></div>`}
    ${dirtyRow(u, d) ? `<div class="row us-save" style="gap:8px"><span class="small">Unsaved changes</span><button type="button" class="btn btn-sm" data-act="discard" data-f="discard">Discard</button><button type="button" class="btn btn-sm btn-primary" data-act="save" data-f="save">Save</button></div>` : ""}`;
}

// ---------- Channels to cut or add ----------
export function offered(mode, u, d, pid, lineups, channels) {
  const g = grantsOf(u, d), ids = (l) => (l.channels || []).map(String);
  const every = channels.map((c) => String(c.id));
  const on = lineups.filter((l) => l.enabled !== false);
  const granted = new Set(g.lineups === "all" ? every : on.filter((l) => g.lineups.includes(l.id)).flatMap(ids));
  if (mode === "add") return new Set([...on.flatMap(ids).filter((id) => !granted.has(id)), ...g.add]);
  const added = new Set(on.flatMap(ids).filter((id) => g.add.includes(id)));
  const mine = [...granted, ...added];
  if (mode === "cut") return new Set([...mine, ...g.cut]);
  const profile = profilesOf(u, d).find((p) => String(p.id) === pid);
  return new Set([...mine.filter((id) => !g.cut.includes(id)), ...(profile?.cut || [])]);
}

// Each channel once, under the first lineup that lists it.
export function grouped(offer, lineups, channels) {
  // Not slot or team (source only) channels: the server shares them with no filtered user.
  const byId = new Map(channels.filter((c) => !c.event).map((c) => [String(c.id), c])), seen = new Set(), out = [];
  const take = (name, ids) => {
    const list = ids.filter((id) => offer.has(id) && byId.has(id) && !seen.has(id));
    list.forEach((id) => seen.add(id));
    if (list.length) out.push([name, list.map((id) => byId.get(id))]);
  };
  for (const l of lineups) take(l.name, (l.channels || []).map(String));
  take("In no lineup", [...byId.keys()]);
  return out;
}

// The new list: what is ticked, plus earlier choices the picker does not show (a removed channel's id is kept).
export const picked = (before, shown, ticked) => [...before.filter((id) => !shown.has(id)), ...ticked];

// What the picker changed (before: the list it opened with), over the draft's earlier changes.
function noteTicks(d, key, before, after) {
  const on = after.filter((id) => !before.includes(id)), off = before.filter((id) => !after.includes(id));
  const add = d[`${key}_add`] || [], remove = d[`${key}_remove`] || [];
  // A tick and an untick of one channel cancel: left in the draft it would undo a later change by another admin.
  d[`${key}_add`] = [...new Set([...add, ...on.filter((id) => !remove.includes(id))])].filter((id) => !off.includes(id));
  d[`${key}_remove`] = [...new Set([...remove, ...off.filter((id) => !add.includes(id))])].filter((id) => !on.includes(id));
}

async function pickChannels(u, mode, pid, repaint = paintRow) {
  try {
    [lineups, channels] = await Promise.all([api.listLineups(), api.listChannels()]);
  } catch (e) { return toastError("Could not read the channels", e); }
  if (u.gone?.()) return;   // an invite dialog closed meanwhile
  const d = drafts[u.id] || {};
  const before = mode === "pcut" ? profilesOf(u, d).find((p) => String(p.id) === pid).cut : grantsOf(u, d)[mode];
  const groups = grouped(offered(mode, u, d, pid, lineups, channels), lineups, channels);
  const shown = new Set(groups.flatMap(([, list]) => list.map((c) => String(c.id))));
  const ticked = new Set(before.filter((id) => shown.has(id)));
  const m = openModal({
    title: mode === "add" ? `Add channels for ${u.name}` : `Cut channels from ${mode === "cut" ? u.name : profilesOf(u, d).find((p) => String(p.id) === pid).name}`,
    body: `<div class="stack" style="gap:10px"><input class="input" type="search" data-q placeholder="Search channels" aria-label="Search channels" autocomplete="off">
      <div class="group-list">${groups.map(([name, list]) => `<div data-g><div class="group-head">${esc(name)}</div>${list.map((c) =>
    `<label class="group-item">${checkHtml(ticked.has(String(c.id)), `value="${esc(c.id)}"`)}<span class="gcount">${esc(c.number)}</span><span class="gname">${esc(c.name)}</span></label>`).join("")}</div>`).join("")
    || `<p class="faint small" style="padding:12px">No channels to choose from.</p>`}</div></div>`,
    foot: `<button type="button" class="btn" data-close>Cancel</button><button type="button" class="btn btn-primary" data-ok>Done</button>`,
  });
  m.el.addEventListener("change", (e) => {
    if (e.target.type === "checkbox") e.target.checked ? ticked.add(e.target.value) : ticked.delete(e.target.value);   // not the search box, which fires this on blur
  });
  m.el.addEventListener("input", (e) => {
    if (!e.target.matches("[data-q]")) return;
    const q = e.target.value.trim().toLowerCase();
    for (const g of m.el.querySelectorAll("[data-g]")) {
      let any = false;
      for (const item of g.querySelectorAll("label")) any = !(item.hidden = !item.textContent.toLowerCase().includes(q)) || any;
      g.hidden = !any;
    }
  });
  m.el.querySelector("[data-ok]").onclick = () => {
    const list = picked(before, shown, ticked);
    if (mode === "pcut") noteTicks(profileDraft(u.id, pid), "cut", before, list);
    else noteTicks(draft(u.id), mode, before, list);
    m.close();
    repaint(u.id);
  };
}

// ---------- Drawing ----------
const draft = (uid) => (drafts[uid] ||= {});
const profileDraft = (uid, pid) => ((draft(uid).profiles ||= {})[pid] ||= {});
const account = (uid) => data.accounts.find((u) => u.id === uid);
const rowOf = (uid) => root.querySelector(`[data-id="${CSS.escape(uid)}"]`);

// Replaces a part only when it changed, and gives the focus and the cursor back to the same control.
export function swap(el, html, doc = document) {
  if (el._html === html) return;
  const active = el.contains(doc.activeElement) ? doc.activeElement : null;
  const key = active?.dataset.f, at = active?.selectionStart;
  el.innerHTML = el._html = html;
  const again = key && el.querySelector(`[data-f="${CSS.escape(key)}"]`);
  if (!again) return;
  again.focus({ preventScroll: true });
  if (at != null) again.setSelectionRange?.(at, at);
}

// typed: the part being typed in. Its input already shows the text, so it is only noted as drawn, never replaced:
// a new input would end an accent or keyboard composition.
function paintRow(uid, typed) {
  const el = rowOf(uid), u = account(uid);
  if (!el || !u) return;
  const head = el.querySelector("[data-open]"), body = el.querySelector(".us-body"), shown = open.has(uid);
  swap(head, userHead(u, lineups, signinHome));
  head.setAttribute("aria-expanded", shown);
  el.classList.toggle("us-off", !!(u.default && signinHome));
  body.hidden = !shown;
  if (!shown) return;
  const d = drafts[uid];
  const admins = data.accounts.filter((a) => a.role === "admin" && !a.default && !a.blocked).length;
  const parts = { account: accountHtml(u, d, admins), access: accessHtml(u, d, lineups, signinHome),
    profiles: profilesHtml(u, d, signinHome), devices: devicesHtml(devices[uid]), foot: footHtml(u, d) };
  for (const k in parts) {
    const sec = body.querySelector(`[data-sec="${k}"]`);
    if (k === typed) sec._html = parts[k];
    else swap(sec, parts[k]);
  }
}

function render() {
  const list = root.querySelector("#uList");
  for (const el of [...list.children]) if (!account(el.dataset.id)) el.remove();   // the skeleton too
  data.accounts.forEach((u, i) => {   // the server lists the default user first
    let el = rowOf(u.id);
    if (!el) {
      el = document.createElement("section");
      el.className = "card us-row";
      el.dataset.id = u.id;
      el.innerHTML = `<button type="button" class="us-head" data-open></button><div class="us-body" hidden>${["account", "access", "profiles", "devices", "foot"].map((k) => `<div class="us-sec" data-sec="${k}"></div>`).join("")}</div>`;
    }
    if (list.children[i] !== el) list.insertBefore(el, list.children[i] || null);
    paintRow(u.id);
  });
}

async function loadDevices(uid) {
  const gen = (deviceGen[uid] = (deviceGen[uid] || 0) + 1);   // a load overtaken by a newer one is dropped
  let got;
  try { got = (await api.userDevices(uid)).devices; } catch (e) { got = { error: e.message }; }
  if (gen !== deviceGen[uid] || !root?.isConnected) return;
  devices[uid] = got;
  paintRow(uid);
}

async function load() {
  const gen = ++loadGen;
  let got;
  try { got = await api.users(); } catch (e) {
    if (gen === loadGen && !data.accounts.length) root.querySelector("#uList").innerHTML = `<p class="faint small">${esc(e.message)}</p>`;
    return;
  }
  if (gen !== loadGen || !root.isConnected) return;
  data = got;
  render();
  for (const uid of open) if (account(uid)) loadDevices(uid);
  if (can("admin")) loadInvites();
}

// ---------- Waiting invites ----------
export function invitesHtml(rows, accounts, mailReady = false) {
  if (!rows.length) return "";
  return `<div class="card card-pad stack" style="gap:10px;margin-top:16px"><h3>Waiting invites</h3>${rows.map((i) => {
    const name = i.name_hint || "No name";
    const by = accounts.find((u) => u.id === i.made_by)?.name ?? "someone removed";
    const ends = new Date(i.expires * 1000).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
    return `<div class="line-row dv-row us-device"><div style="min-width:0;overflow-wrap:anywhere"><div>${esc(name)}</div>
      <div class="faint small">${esc(USER_ROLES.find(([id]) => id === i.role)?.[1] || i.role)} · made by ${esc(by)} · ends ${esc(ends)}</div></div>
      <div class="row" style="gap:8px">${mailReady && i.email ? `<button type="button" class="btn btn-sm" data-act="mail" data-invite="${esc(i.id)}" data-f="im-${esc(i.id)}" aria-label="Email the invite for ${esc(name)}">Email it</button>` : ""}
      <button type="button" class="btn btn-sm btn-danger" data-act="revoke" data-invite="${esc(i.id)}" data-f="iv-${esc(i.id)}" aria-label="Revoke the invite for ${esc(name)}">Revoke</button></div></div>`;
  }).join("")}</div>`;
}

// Also drops a poll still on its way, which would draw the list as it was.
function paintInvites(rows) {
  inviteGen++;
  swap(root.querySelector("#uInvites"), invitesHtml(rows, data.accounts, mail.ready));
}

async function loadInvites() {
  const gen = ++inviteGen;
  let rows;
  try { rows = (await api.invites()).invites; } catch { return; }   // the next poll asks again
  if (gen === inviteGen && root.isConnected) paintInvites(rows);
}

async function revokeInvite(id) {
  if (!await confirmDialog({ title: "Revoke this invite?", message: "Its link stops working.", confirm: "Revoke", danger: true })) return;
  try { paintInvites((await api.deleteInvite(id)).invites); }
  catch (e) { toastError("Could not revoke the invite", e); loadInvites(); }
}

// A mailed invite has a new link, so whatever was copied before no longer works.
async function mailInvite(id, btn) {
  let email;
  try { email = (await api.invites()).invites.find((i) => i.id === id)?.email; }
  catch (e) { return toastError("Could not email the invite", e); }
  if (!email) return loadInvites();   // used or revoked meanwhile
  if (!await confirmDialog({ title: "Email this invite?", message: `A new link is mailed to ${email}, and the earlier one stops working.`, confirm: "Email it" })) return;
  try {
    paintInvites((await busy(btn, () => api.emailInvite(id))).invites);
    toast("Invite mailed", `The earlier link for ${email} no longer works.`, "ok");
  } catch (e) { toastError("Could not email the invite", e); loadInvites(); }
}

export async function mount(el) {
  root = el;
  data = { accounts: [], users: [] }; open = new Set(); drafts = {}; devices = {};
  mail = { ready: false, verify: false };
  root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Access</div><h1>Users</h1>
      <p class="sub">Everyone who signs in, and what each one sees. <b>Viewer</b>: the Guide and Watch, and playing recordings in coax's apps. <b>Recorder</b>: also starting them, and stopping or deleting their own. <b>Manager</b>: everything except deleting, provider logins, restoring a backup, connecting other servers and users. <b>Admin</b>: everything. Sign-ins, changes and Watch plays are listed in Logs &gt; Audit.</p></div>
    <div class="page-actions">${can("admin") ? `<button type="button" class="btn" data-act="invite">${icon("link")}Invite</button>` : ""}<button type="button" class="btn btn-primary" data-act="add">${icon("plus")}Add user</button></div></div>
    <div class="stack" style="gap:10px" id="uList">${skeletonCards(2, 60)}</div>
    <div id="uInvites"></div>`;
  root.onclick = onClick;
  root.oninput = onInput;
  root.onchange = onChange;
  try {
    const [l, c, cfg] = await Promise.all([api.listLineups(), api.listChannels(), loadConfig(true)]);
    lineups = l; channels = c; signinHome = cfg?.access?.require_signin_at_home === true;
    const m = cfg?.mail;   // tested is cleared by any change and by a failed test, so this is the server's "ready"
    mail = { ready: !!(m?.host && m.sender && m.tested), verify: m?.verify_invites === true };
  } catch (e) { toastError("Could not load the lineups", e); }
  if (!el.isConnected) return;
  await load();
  if (!el.isConnected) return;   // left while loading: unmount has run, so no timer may start now
  clearInterval(timer);
  timer = setInterval(() => { if (!document.hidden) load(); }, POLL);
}

export function unmount() {
  clearInterval(timer);
  loadGen++;
  inviteModal?.close();   // the next mount forgets its picks: Create would then send more than it shows
}

// ---------- Editing ----------
function onInput(e) {
  const t = e.target, uid = t.closest("[data-id]")?.dataset.id;
  if (!uid) return;
  if (t.dataset.d === "name") draft(uid).name = t.value;
  else if (t.dataset.pf === "name") profileDraft(uid, t.closest("[data-p]").dataset.p).name = t.value;
  else return;
  paintRow(uid, t.dataset.d ? "account" : "profiles");
}

function onChange(e) {
  const t = e.target, uid = t.closest("[data-id]")?.dataset.id;
  const u = uid && account(uid);
  if (!u) return;
  if (t.matches("[data-block]")) return setBlocked(u, t);
  if (t.dataset.d === "role") draft(uid).role = t.value;
  else if (t.dataset.pf === "role") profileDraft(uid, t.closest("[data-p]").dataset.p).role = t.value || null;
  else if (t.matches("[data-all]")) return setAllLineups(uid, t);
  else if (t.dataset.lineup) tickLineup(u, t);
  else return;
  paintRow(uid);
}

function tickLineup(u, box) {
  const now = grantsOf(u, drafts[u.id]).lineups;
  draft(u.id).lineups = box.checked ? [...now, box.dataset.lineup] : now.filter((id) => id !== box.dataset.lineup);
}

// Unticking starts from the same access: every lineup there is now, not as loaded (one may be deleted since).
async function setAllLineups(uid, box, repaint = paintRow) {
  if (box.checked) draft(uid).lineups = "all";
  else {
    const mine = drafts;
    try { lineups = await api.listLineups(); }
    catch (e) { box.checked = true; return toastError("Could not read the lineups", e); }
    if (box.checked || mine !== drafts) return;   // ticked again meanwhile, or the page was left and opened again
    draft(uid).lineups = lineups.map((l) => l.id);
  }
  repaint(uid);
}

async function setBlocked(u, box) {
  const blocked = box.checked;
  const ok = !blocked || await confirmDialog({ title: `Block ${u.name}?`, message: `${u.name} is signed out everywhere at once and cannot sign in until unblocked.`, confirm: "Block", danger: true });
  if (ok) {
    try { await api.saveUser(u.id, { blocked }); toast(blocked ? "Blocked" : "Unblocked", u.name, "ok"); }
    catch (e) { toastError(blocked ? "Could not block" : "Could not unblock", e); }
  }
  box.checked = account(u.id)?.blocked;
  load();
}

// Takes out of the draft what a finished request carried (sent: the draft as the save began). What was edited since
// stays unsaved; a list keeps the ids ticked or unticked since. An id taken back meanwhile left the list (the two
// cancel), but the request carried it, so it is now a change the other way.
function clearSaved(now, sent, keys) {
  for (const k of keys) {
    if (Array.isArray(now?.[k]) && k !== "lineups") {
      const undone = (sent[k] || []).filter((id) => !now[k].includes(id));
      now[k] = now[k].filter((id) => !sent[k]?.includes(id));
      if (undone.length) now[k.endsWith("_add") ? k.replace("_add", "_remove") : k.replace("_remove", "_add")].push(...undone);
      delete sent[k];   // once: this runs again when the save ends
    } else if (now && same(now[k], sent[k])) delete now[k];
  }
}

async function save(u, btn) {
  const { user, profiles } = changes(u, drafts[u.id]);
  const sent = structuredClone(draft(u.id));
  const own = ["name", "role", "lineups", "cut_add", "cut_remove", "add_add", "add_remove"];
  const settleProfile = (pid) => clearSaved(drafts[u.id]?.profiles?.[pid], sent.profiles?.[pid] || {}, ["name", "role", "cut_add", "cut_remove"]);
  try {
    await busy(btn, async () => {
      if (Object.keys(user).length) {   // first: a new role changes what a profile may be
        await api.saveUser(u.id, user);
        clearSaved(drafts[u.id], sent, own);   // drafts is read again: Discard meanwhile replaces it
      }
      for (const [pid, fields] of Object.entries(profiles)) {
        await api.saveProfile(u.id, pid, fields);
        settleProfile(pid);
      }
    });
    clearSaved(drafts[u.id], sent, own);   // what needed no request too: it would go stale
    for (const pid in sent.profiles) settleProfile(pid);
    toast("Saved", "role" in user && !u.default ? `${user.name || u.name} is signed out everywhere.` : "", "ok");
  } catch (e) { toastError("Could not save", e); }
  invalidate("lineups");
  load();
}

async function onClick(e) {
  const t = e.target.closest("[data-open], [data-act], [data-pick]");
  if (!t || !root.contains(t)) return;
  const uid = t.closest("[data-id]")?.dataset.id, u = uid && account(uid);
  const act = t.dataset.act;
  if (act === "add") return addUser(t);
  if (act === "invite") return inviteDialog();
  if (act === "revoke") return revokeInvite(t.dataset.invite);
  if (act === "mail") return mailInvite(t.dataset.invite, t);
  if (!u) return;
  if (t.dataset.open != null) {
    if (open.has(uid)) open.delete(uid);
    else { open.add(uid); loadDevices(uid); }
    return paintRow(uid);
  }
  const pid = t.closest("[data-p]")?.dataset.p;
  if (t.dataset.pick) return pickChannels(u, t.dataset.pick, pid);
  const profile = pid != null ? u.profiles.find((p) => String(p.id ?? "") === pid) : null;
  if (act === "discard") { delete drafts[uid]; return paintRow(uid); }
  if (act === "save") return save(u, t);
  if (act === "password") return accountDialog(u);
  if (act === "app") return appPasswordDialog(u.name, u.app);
  if (act === "pin") return pinDialog(u, profile);
  if (act === "addprofile") return profileDialog(u);
  if (act === "delete") {
    const ok = await confirmDialog({ title: `Delete ${u.name}?`, message: `${u.name} is signed out everywhere and can no longer sign in.${data.users.length > 1 ? "" : " It is the last account: nobody can sign in then, and your home network needs no sign-in."}`, confirm: "Delete", danger: true });
    if (!ok) return;
    try { await api.deleteUser(u.id); delete drafts[uid]; open.delete(uid); } catch (err) { toastError("Delete failed", err); }
    return load();
  }
  if (act === "delprofile") {
    let count;
    try { count = (await api.userDevices(uid)).devices.filter((d) => d.profile === profile.name).length; }
    catch (err) { return toastError("Could not read the devices", err); }
    const ok = await confirmDialog({ title: `Remove the profile ${profile.name}?`, message: `${count} device${count === 1 ? "" : "s"} on this profile ${count === 1 ? "is" : "are"} signed out.`, confirm: "Remove", danger: true });
    if (!ok) return;
    try { await api.deleteProfile(uid, profile.id); if (drafts[uid]?.profiles) delete drafts[uid].profiles[profile.id]; }
    catch (err) { toastError("Could not remove the profile", err); }
    return load();
  }
  const device = Array.isArray(devices[uid]) && devices[uid].find((d) => d.id === t.dataset.dv);
  if (!device) return;
  if (act === "rename") return renameDialog(uid, device);
  const ok = await confirmDialog({ title: `Sign out ${device.name}?`, message: "It has to be linked or signed in again. Something it is playing may go on until it is stopped.", confirm: "Sign out", danger: true });
  if (!ok) return;
  try { await busy(t, () => api.revokeDevice(device.id)); toast("Device signed out", device.name, "ok"); }
  catch (err) { toastError("Sign out failed", err); }
  load();
}

// ---------- Dialogs ----------
// A link for someone to make their own account. Its access is picked as a user's is, and sent as whole lists.
function inviteDialog() {
  // A draft of its own for each opening: a request a closed dialog left running must not write into the next one's.
  const u = { id: "invite" + ++inviteSeq, name: "this invite", role: "viewer", grants: { lineups: "all", add: [], cut: [] },
    profiles: [], gone: () => m.closed };
  const m = inviteModal = openModal({
    title: "Invite someone",
    body: `<div class="stack" style="gap:14px">
      <div class="field"><label for="invName">Name</label><input class="input" id="invName" data-enter autocomplete="off" maxlength="64"></div>
      <div class="field"><label for="invEmail">${mail.verify ? "Email" : "Email (optional)"}</label><input class="input" id="invEmail" data-enter type="email" autocomplete="off" autocapitalize="none" spellcheck="false"></div>
      <div class="field"><label for="invRole">Role</label><select class="input" id="invRole">${USER_ROLES.map(([id, name]) => `<option value="${id}">${name}</option>`).join("")}</select></div>
      <div class="us-sec" data-access>${accessHtml(u, {}, lineups, signinHome)}</div>
      <p class="login-error" data-err role="alert" hidden></p></div>`,
    foot: `<button type="button" class="btn" data-close>Cancel</button><button type="button" class="btn btn-primary" data-save>Create</button>`,
  });
  const at = (sel) => m.el.querySelector(sel);
  const paint = () => {
    const el = at("[data-access]");   // gone once the link is shown
    if (el) swap(el, accessHtml(u, drafts[u.id], lineups, signinHome));
  };
  let link = "", sending = false, reading = 0, made;
  const say = (text) => { at("[data-err]").textContent = text; at("[data-err]").hidden = false; };
  const mailIt = async (btn) => {
    at("[data-err]").hidden = true;
    try {
      paintInvites((await busy(btn, () => api.emailInvite(made.id))).invites);
      at(".modal-body").innerHTML = `<div class="stack" style="gap:12px">
        <p class="small">Mailed to ${esc(made.email)}. The mail has a new link: the one shown before no longer works.</p>
        ${made.home_only ? homeOnly() : ""}</div>`;
    } catch (e) { say(e.message); }
  };
  const homeOnly = () => warn(esc("This link only works on your home network. Connect a tunnel in Settings > Access to invite someone away from home."));
  const create = async () => {
    if (sending || link) return;   // Enter again must not make a second invite
    at("[data-err]").hidden = true;
    if (reading) {   // unticked, but still All lineups until the list arrives
      return say("The lineups are still loading. Try Create again.");
    }
    if (mail.verify && !at("#invEmail").value.trim()) return say("Add their email address: email verification is on.");
    sending = true;
    try {
      const got = await busy(at("[data-save]"), () => api.addInvite({ name_hint: at("#invName").value.trim(),
        email: at("#invEmail").value.trim(), role: u.role, grants: grantsOf(u, drafts[u.id]) }));
      link = got.link;
      made = { id: got.invite.id, email: got.invite.email, home_only: got.home_only };
      paintInvites(got.invites);
      at(".modal-body").innerHTML = `<div class="stack" style="gap:12px">
        <div class="field"><label for="invLink">Invite link</label><input class="input" id="invLink" readonly value="${esc(link)}"></div>
        <div class="row row-wrap" style="gap:8px"><button type="button" class="btn" data-copy>${icon("copy")}Copy</button>${navigator.share ? `<button type="button" class="btn" data-share>Share</button>` : ""}${mail.ready && made.email ? `<button type="button" class="btn" data-mail>Email it</button>` : ""}</div>
        ${got.home_only ? homeOnly() : ""}
        <p class="small"><strong>Copy it now:</strong> coax does not show it again.</p>
        <p class="login-error" data-err role="alert" hidden></p></div>`;
      at("[data-save]").remove();
      at(".modal-foot [data-close]").textContent = "Done";
    } catch (e) { say(e.message); }
    sending = false;
  };
  m.el.addEventListener("click", (e) => {
    const pick = e.target.closest("[data-pick]");
    if (pick) return pickChannels(u, pick.dataset.pick, undefined, paint);
    if (e.target.closest("[data-save]")) return create();
    const send = e.target.closest("[data-mail]");
    if (send) return mailIt(send);
    if (e.target.closest("[data-copy]")) return copyText(link);
    if (e.target.closest("[data-share]")) return navigator.share({ url: link }).catch(() => {});   // closing the share sheet rejects
  });
  m.el.addEventListener("change", (e) => {
    const t = e.target;
    if (t.matches("[data-all]")) { reading++; return setAllLineups(u.id, t, paint).finally(() => reading--); }
    if (t.matches("#invRole")) u.role = t.value;
    else if (t.matches("[data-lineup]")) tickLineup(u, t);
    else return;
    paint();
  });
  m.el.addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.matches("[data-enter]")) { e.preventDefault(); create(); } });
}

// A small form in a modal: send() on Save or Enter, its error shown in the dialog.
function formDialog(title, fields, send, { save = "Save", extra = "" } = {}) {
  const m = openModal({
    title,
    body: `<form class="stack" style="gap:14px" novalidate>${fields}<p class="login-error" data-err role="alert" hidden></p></form>`,
    foot: `<button type="button" class="btn" data-close>Cancel</button>${extra}<button type="button" class="btn btn-primary" data-save>${save}</button>`,
  });
  const err = (text) => { const e = m.el.querySelector("[data-err]"); e.textContent = text; e.hidden = !text; };
  const run = async (btn, call) => {
    try {
      const wrong = await busy(btn, () => call(m.el, err));
      if (wrong === false) return;
      m.close();
      load();
    } catch (e) { err(e.message); }
  };
  m.el.querySelector("[data-save]").addEventListener("click", (e) => run(e.currentTarget, send));
  m.el.querySelector("form").addEventListener("submit", (e) => e.preventDefault());
  m.el.querySelector("form").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); run(m.el.querySelector("[data-save]"), send); } });
  return { m, run };
}

async function addUser(btn) {
  let users;
  try { ({ users } = await busy(btn, () => api.users())); } catch (e) { toastError("Could not read the users", e); return; }
  accountDialog(null, !users.length);
}

// Add a user, or set user's new password. first: the first account is an admin, nobody else could manage coax from outside.
function accountDialog(user, first) {
  formDialog(user ? `New password for ${user.name}` : "Add user", `
    ${user ? "" : `<div class="field"><label for="acName">User name</label><input class="input" id="acName" autocomplete="off" autocapitalize="none" spellcheck="false" maxlength="64"></div>`}
    <div class="field"><label for="acPass">Password</label><input class="input" id="acPass" type="password" autocomplete="new-password"><span class="hint">At least 8 characters.</span></div>
    <div class="field"><label for="acPass2">Password again</label><input class="input" id="acPass2" type="password" autocomplete="new-password"></div>
    ${user ? "" : `<div class="field"><label for="acRole">Role</label><select class="input" id="acRole"${first ? " disabled" : ""}>${USER_ROLES.map(([id, name]) => `<option value="${id}"${id === (first ? "admin" : "viewer") ? " selected" : ""}>${name}</option>`).join("")}</select>${first ? `<span class="hint">The first account is an admin.</span>` : ""}</div>`}`,
  async (el, err) => {
    const pass = el.querySelector("#acPass").value;
    if (pass !== el.querySelector("#acPass2").value) { err("The two passwords differ."); return false; }
    if (pass.length < 8) { err("Passwords need at least 8 characters."); return false; }
    if (user) await api.saveUser(user.id, { password: pass });
    else await api.addUser(el.querySelector("#acName").value.trim(), pass, el.querySelector("#acRole").value);
    toast(user ? "Password changed" : "User added", user ? `${user.name} is signed out everywhere.` : "", "ok");
  }, { save: user ? "Save" : "Add" });
}

function profileDialog(u) {
  formDialog(`New profile for ${u.name}`, `<div class="field"><label for="prName">Profile name</label><input class="input" id="prName" autocomplete="off" maxlength="64"></div>`,
    async (el) => { await api.addProfile(u.id, el.querySelector("#prName").value.trim()); }, { save: "Add" });
}

// A profile's PIN: asked for when a device picks this profile. It never signs in to coax.
function pinDialog(u, profile) {
  const name = profile.owner ? u.name : profile.name;
  // The main profile goes by the account's PIN route, which also works for a record that has no profile id yet.
  const set = (pin) => (profile.owner ? (pin ? api.setUserPin(u.id, pin) : api.clearUserPin(u.id)) : api.saveProfile(u.id, profile.id, { pin }));
  const { m, run } = formDialog(`PIN for ${name}`, `
    <p class="faint small">coax's own apps ask for it before a device switches to ${esc(name)}. A device opened with it can do everything ${esc(name)} can, whatever it was linked for. It never signs in to coax.</p>
    <div class="field"><label for="pinNew">${profile.pin ? "New PIN" : "PIN"}</label><input class="input" id="pinNew" type="password" inputmode="numeric" autocomplete="off" maxlength="8"><span class="hint">4 to 8 digits, at least 6 for a manager or an admin.</span></div>`,
  async (el, err) => {
    const pin = el.querySelector("#pinNew").value;
    if (!/^[0-9]{4,8}$/.test(pin)) { err("A PIN needs 4 to 8 digits."); return false; }
    await set(pin);
    toast("PIN saved", "", "ok");
  }, { extra: profile.pin ? `<button type="button" class="btn btn-danger" data-pinclear>Remove</button>` : "" });
  m.el.querySelector("[data-pinclear]")?.addEventListener("click", (e) => run(e.currentTarget, async () => { await set(null); toast("PIN removed", "", "ok"); }));
}

function renameDialog(uid, device) {
  formDialog(`Rename ${device.name}`, `<div class="field"><label for="dvName">Device name</label><input class="input" id="dvName" autocomplete="off" maxlength="64" value="${esc(device.name)}"></div>`,
    async (el) => { await api.renameDevice(device.id, el.querySelector("#dvName").value.trim()); });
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
      try { await api.revokeAppPassword(name); m.close(); toast("App password revoked", "Apps using it can no longer log in or start a channel; one already playing stops when it is closed.", "ok"); load(); }
      catch (err) { toastError("Revoke failed", err); }
      return;
    }
    const make = e.target.closest("[data-apnew]");
    if (!make) return;
    try {
      const { password } = await busy(make, () => api.newAppPassword(name));
      const server = await api.tunnel().then((d) => d.url || "").catch(() => "");
      const field = (tag, value, label) => `<div class="copy-field"><span class="tag">${tag}</span><code title="${esc(value)}">${esc(value)}</code><button class="btn btn-ghost btn-sm btn-icon" data-copy="${esc(value)}" aria-label="Copy ${label}">${icon("copy")}</button></div>`;
      m.el.querySelector("#apBody").innerHTML = `${intro}${server ? field("SERVER", server, "server address") : `<p class="faint small">Server: the tunnel's address, once the Cloudflare Tunnel is connected.</p>`}${field("USER", name, "user name")}${field("PASSWORD", password, "app password")}<p class="small"><strong>Copy it now:</strong> coax does not show it again.</p>`;
      make.remove();
      m.el.querySelector("[data-aprevoke]")?.remove();
      load();
    } catch (err) { toastError("Could not make an app password", err); }
  });
}
