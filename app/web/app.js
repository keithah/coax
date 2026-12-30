import { initPopovers } from "./popover.js";
// coax web UI entry: router, theme, server health. Pages live in pages/*.js.
import { api } from "./api.js";
import { $, busy, can, confirmDialog, icon, esc, flag, openModal, toast, toastError } from "./ui.js";

const PAGES = [
  { id: "channels", label: "Channels", icon: "channels", load: () => import("./pages/channels.js") },
  { id: "guide", label: "Guide", icon: "guide", load: () => import("./pages/guide.js") },
  { id: "sports", label: "Sports", icon: "sports", load: () => import("./pages/sports.js") },
  { id: "providers", label: "Providers", icon: "providers", load: () => import("./pages/providers.js") },
  { id: "lineups", label: "Lineups", icon: "lineups", load: () => import("./pages/lineups.js") },
  { id: "users", label: "Users", icon: "users", need: "admin", load: () => import("./pages/users.js") },
  { id: "settings", label: "Settings", icon: "settings", load: () => import("./pages/settings.js") },
  { id: "status", label: "Status", icon: "status", load: () => import("./pages/status.js") },
  { id: "dvr", label: "DVR", icon: "dvr", load: () => import("./pages/dvr.js") },
  { id: "logs", label: "Logs", icon: "logs", load: () => import("./pages/logs.js") },
];

// Pages that are not in the sidebar: the Watch page in its own tab (#/watch/<row>?feed=<n>), full window, no nav.
const HIDDEN = [
  { id: "watch", label: "Watch", load: () => import("./pages/watchpage.js") },
];

// A viewer and a recorder have the Guide and Watch.
const pages = () => (can("manager") ? PAGES.filter((p) => !p.need || can(p.need)) : PAGES.filter((p) => ["guide"].includes(p.id)));

let current = null; // {id, mod}

function renderNav(active) {
  $("#nav").innerHTML = pages().map((p) => `<a href="#/${p.id}" ${p.id === active ? 'aria-current="page"' : ""}>${icon(p.icon)}<span class="nav-label">${esc(p.label)}</span><span class="nav-badge" data-badge="${p.id}"></span></a>`).join("");
}

export function setBadge(id, text) {
  const el = document.querySelector(`[data-badge="${id}"]`);
  if (el) el.textContent = text ?? "";
}

let routeTurn = 0;   // counts page loads; a load finishing after a newer one started is dropped
async function route() {
  const id = (location.hash.replace(/^#\/?/, "").split(/[/?]/)[0] || "guide").toLowerCase();
  const page = pages().find((p) => p.id === id) || HIDDEN.find((p) => p.id === id) || pages()[0];
  document.body.classList.toggle("watch-only", page.id === "watch");
  const nav = $("#nav");
  if (!nav.children.length) renderNav(page.id);
  for (const link of nav.children) {
    if (link.hash === "#/" + page.id) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  revealNav();
  // Same page, another part of its address (Settings' #/settings/<section>, or the sidebar's plain #/settings while
  // there): a page that can follow the address itself does, instead of a remount that would drop its unsaved edits.
  // reroute() returns false when a fresh load is better (nothing unsaved), and then the page remounts as before.
  if (current && current.id === page.id && current.mod.reroute) {
    let kept = false;
    try { kept = current.mod.reroute() !== false; } catch (e) { console.error(e); }
    if (kept) return;
  }
  if (current && current.mod.unmount) {
    try { current.mod.unmount(); } catch (e) { console.error(e); }
  }
  // No page is current while the next one loads: a quick Back to the page just left must not reroute it (it is gone),
  // and the older, slower load must not mount over the newer route.
  current = null;
  const turn = ++routeTurn;
  const main = $("#main");
  main.innerHTML = "";
  const focusAtLoad = document.activeElement;
  const mod = await page.load();
  if (turn !== routeTurn) return;
  current = { id: page.id, mod };
  document.title = `${page.label} · coax`;
  const root = document.createElement("div");
  root.className = "page";
  main.appendChild(root);
  try {
    await mod.mount(root);
  } catch (e) {
    console.error(e);
  }
  if (turn !== routeTurn || document.querySelector(".modal") || main.contains(document.activeElement)) return;
  if (document.activeElement !== focusAtLoad && document.activeElement !== document.body) return;
  if (document.body.classList.contains("tv") && page.id !== "watch") {
    nav.querySelector("[aria-current]")?.focus();
  } else main.focus({ preventScroll: true });
}

// Scroll only the rail. Moving the document here would lose the Guide's place.
function revealNav() {
  const nav = $("#nav"), link = nav.querySelector("[aria-current]");
  if (!link || !nav.clientWidth) return;
  if (nav.scrollWidth > nav.clientWidth) {
    nav.scrollTo({ left: link.offsetLeft + (link.offsetWidth - nav.clientWidth) / 2,
      behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  } else if (!matchMedia("(max-width: 900px)").matches) link.scrollIntoView({ block: "nearest" });
}
window.addEventListener("resize", revealNav);
$("#nav").addEventListener("keydown", (event) => {
  const horizontal = matchMedia("(max-width: 900px)").matches;
  const keys = horizontal ? ["ArrowLeft", "ArrowRight"] : ["ArrowUp", "ArrowDown"];
  if (event.altKey || event.metaKey || event.ctrlKey || !keys.includes(event.key)) return;
  const link = event.target.closest("a");
  const next = event.key === keys[0] ? link.previousElementSibling : link.nextElementSibling;
  if (!next) return;
  event.preventDefault();
  next.focus();
});

// ---------- Theme ----------
function applyThemeIcon() {
  const t = document.documentElement.dataset.theme;
  $("#themeToggle").innerHTML = icon(t === "dark" ? "sun" : "moon");
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", t === "dark" ? "#070A16" : "#F3F6FB");
}
$("#themeToggle").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("coax.theme", next); } catch {}
  applyThemeIcon();
});
applyThemeIcon();

// ---------- Health pulse ----------
async function health() {
  const el = $("#health");
  try {
    const s = await (can("manager") ? api.status() : api.version());
    el.className = "pulse-row ok";
    const n = (s.sessions || []).length;
    el.querySelector(".pulse-label").textContent = n ? `${n} live` : "Online";
    setBadge("status", n ? String(n) : "");
    if (s.channels) setBadge("channels", String(s.channels.total ?? ""));
  } catch {
    el.className = "pulse-row bad";
    el.querySelector(".pulse-label").textContent = "Offline";
  }
}

// ---------- Notifications bell (feed health: removed and promoted streams) ----------
let notes = { items: [], unread: 0 }, reports = [];
async function pollNotes() {
  try { notes = await api.notifications(); } catch { return; }
  if (can("manager")) try { reports = await api.reports(); } catch {}
  const count = notes.unread + reports.length;   // a report waits until it is posted or discarded
  const n = $("#bell .bell-n");
  n.hidden = !count;
  n.textContent = count > 99 ? "99+" : String(count);
  $("#bell").classList.toggle("has", !!count);
}
const NOTE_KIND = { blocked: "Stream blocked", promoted: "New main stream", reordered: "Streams reordered",
  removed: "Stream removed", flagged: "Bad stream seen", desync: "Out of sync", overflow: "Over the game channel limit",
  message: "Message", recording_stopped: "Recording incomplete", recording_done: "Recording finished" };
const NOTE_BADGE = { promoted: "badge-ok", recording_done: "badge-ok", message: "badge-info" };
const NOTE_MAX = 280;
// As the server counts it: code points after trimming (maxlength would count an emoji as two).
const noteLength = (text) => [...text.trim()].length;
let draft = { text: "", channel: "", sending: false };   // what was typed outlives the dialog, until it is sent
let sendForm = null;   // brings the form on screen up to date: a send can outlive the dialog it began in
// The channels the server takes: listed by a lineup that is on. Game channels are not in /api/channels.
function noteChannels(channels, lineups) {
  const on = new Set(lineups.filter((l) => l.enabled !== false).map((l) => l.id));
  return channels.filter((c) => c.enabled !== false && !c.event && c.lineups.some((id) => on.has(id))
      && !(c.streams.length && c.streams.every((r) => r.provider_off)))
    .sort((a, b) => `${a.number} ${a.name}`.localeCompare(`${b.number} ${b.name}`, undefined, { numeric: true }));
}
const sendHtml = () => (can("admin") ? `<details class="events note-send" ${draft.text ? "open" : ""}><summary><span>Send a message</span></summary>
  <form>
    <div class="field"><label for="noteText">Message to everyone</label><textarea class="input" id="noteText" data-note-text>${esc(draft.text)}</textarea><span class="hint note-count" data-note-count></span></div>
    <div class="field"><label for="noteChannel">Channel (optional)</label><select class="input" id="noteChannel" data-note-channel><option value="">No channel</option></select><span class="hint" data-note-hint>Apps show a button to watch it.</span></div>
    <button class="btn btn-primary" type="submit" data-note-send>Send</button>
  </form></details>` : "");
// The form is wired once and never redrawn, so nothing else in the bell can touch what is being typed.
function wireSend(box, show) {
  const q = (s) => box.querySelector(s);
  const text = q("[data-note-text]"), channel = q("[data-note-channel]"), send = q("[data-note-send]"), count = q("[data-note-count]");
  let loading = false, listed = false, failed = false;
  const update = () => {
    const n = noteLength(text.value);
    count.textContent = `${n}/${NOTE_MAX}`;
    count.classList.toggle("over", n > NOTE_MAX);
    // A drafted channel waits for its list: an empty select would send the message without it.
    send.disabled = draft.sending || !n || n > NOTE_MAX || (!!draft.channel && !listed && !failed);
  };
  text.addEventListener("input", () => { draft.text = text.value; update(); });
  channel.addEventListener("change", () => { draft.channel = channel.value; update(); });
  box.addEventListener("toggle", async () => {
    if (!box.open || loading || listed) return;
    loading = true;
    failed = false;
    update();
    try {
      const [channels, lineups] = await Promise.all([api.listChannels(), api.listLineups()]);
      channel.innerHTML = `<option value="">No channel</option>` + noteChannels(channels, lineups)
        .map((c) => `<option value="${esc(c.id)}">${esc([c.number, c.name].filter(Boolean).join(" "))}</option>`).join("");
      channel.value = draft.channel;
      if (channel.selectedIndex < 0) channel.value = "";
      draft.channel = channel.value;   // one that is gone since it was picked
      listed = true;
      q("[data-note-hint]").textContent = "Apps show a button to watch it.";
    } catch (err) {
      failed = true;
      q("[data-note-hint]").textContent = "The channel list could not be loaded. Send sends the message without a channel.";
      toastError("Could not load the channels", err);
    }
    loading = false;
    update();
  });
  q("form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (send.disabled) return;
    const was = draft.text = text.value, to = draft.channel;   // a redrawn textarea drops a leading line break
    draft.sending = true;
    await busy(send, async () => {
      try {
        notes = await api.notificationSend(channel.value ? { text: was, channel: Number(channel.value) } : { text: was });   // what is on screen
        if (draft.text === was && draft.channel === to) draft.text = draft.channel = "";
        toast("Message sent", "", "ok");
        // Send is about to be disabled. Not away from what was opened meanwhile, such as a confirmation.
        if (!document.activeElement || document.activeElement === document.body) text.focus();
        pollNotes();
      } catch (err) { toastError("Could not send", err); }
    });
    draft.sending = false;
    sendForm();
  });
  sendForm = () => {
    if (!draft.text) text.value = "";
    if (!draft.channel) channel.value = "";
    update();
    show();
  };
  update();
}
function reportsHtml() {
  return reports.length ? `<ol class="notes">${reports.map((r) => `<li class="note unread">
    <div class="note-head"><span class="badge badge-warn">Problem report</span><b>${esc([r.app, r.device].filter(Boolean).join(", ") || r.account || "An app")}</b><span class="faint small">${esc(new Date(r.t * 1000).toLocaleString())}</span></div>
    <div class="note-text">${esc(r.what || "No description")}</div>
    <button class="btn btn-sm" data-report="${esc(r.id)}">Review</button></li>`).join("")}</ol>` : "";
}
const notesHtml = () => `${sendHtml()}<div data-notes>${noteList()}</div>`;
function noteList() {
  if (!notes.items?.length) return reportsHtml() || `<p class="faint">Nothing yet. When coax removes a bad stream from a channel or makes a more reliable backup the main stream, it shows up here.</p>`;
  return reportsHtml() + `<ol class="notes">${notes.items.map((x) => `<li class="note ${x.read ? "" : "unread"} ${x.undone ? "undone" : ""}">
    <div class="note-head"><span class="badge ${NOTE_BADGE[x.kind] || "badge-warn"}">${esc(NOTE_KIND[x.kind] || x.kind)}</span><b>${esc(x.channel || "")}</b><span class="faint small">${esc(new Date(x.t * 1000).toLocaleString())}</span><button class="btn btn-ghost btn-sm btn-icon note-x" data-dismiss="${esc(x.id)}" aria-label="Dismiss" title="Dismiss">${icon("x")}</button></div>
    <div class="note-text">${esc(x.text)}</div>
    ${x.undone ? `<div class="faint small">Undone</div>` : x.undo ? `<button class="btn btn-sm" data-undo="${esc(x.id)}">Undo</button>` : ""}
    ${x.kind === "message" && can("admin") ? `<button class="btn btn-sm" data-delete="${esc(x.id)}">Delete for everyone</button>` : ""}</li>`).join("")}</ol>`;
}
async function openNotes() {
  await pollNotes();
  const m = openModal({ title: "Notifications", wide: true, body: notesHtml(),
    foot: `<button class="btn" data-clear>Clear all</button><button class="btn btn-primary" data-close autofocus>Close</button>` });
  const show = () => { m.body.querySelector("[data-notes]").innerHTML = noteList(); };
  const box = m.body.querySelector(".note-send");
  if (box) wireSend(box, show);
  m.el.addEventListener("click", async (e) => {
    const x = e.target.closest("[data-dismiss]");
    const c = e.target.closest("[data-clear]");
    if (x || c) {
      try {
        notes = x ? await api.notificationDismiss(x.dataset.dismiss) : await api.notificationsClear();
        show();
        pollNotes();
      } catch (err) { toastError("Could not clear", err); }
      return;
    }
    const d = e.target.closest("[data-delete]");
    if (d) {
      if (!await confirmDialog({ title: "Delete for everyone", message: "Everyone loses this message.", confirm: "Delete", danger: true })) return;
      try {
        notes = await api.notificationDelete(d.dataset.delete);
        show();
        pollNotes();
      } catch (err) { toastError("Could not delete", err); }
      return;
    }
    const r = e.target.closest("[data-report]");
    if (r) {
      try {
        const [saved, mod] = await Promise.all([api.reportGet(r.dataset.report), import("./report.js")]);
        m.close();
        mod.openReport(saved);
      } catch (err) { toastError("Could not open the report", err); }
      return;
    }
    const b = e.target.closest("[data-undo]");
    if (!b) return;
    b.disabled = true;
    try {
      await api.notificationUndo(b.dataset.undo);
      toast("Undone", "The channel's streams are back the way they were.", "ok");
      await pollNotes();
      show();
    } catch (err) { b.disabled = false; toastError("Could not undo", err); await pollNotes(); show(); }
  });
  if (notes.unread) {
    try { notes = await api.notificationsRead(); } catch {}
    pollNotes();
  }
}
$("#bell").addEventListener("click", openNotes);
$("#report").addEventListener("click", () => import("./report.js").then((m) => m.openReport()).catch((e) => toastError("Could not open the report", e)));

// ---------- Public IP pill (lets users confirm they are behind their VPN) ----------
const REGIONS = (() => { try { return new Intl.DisplayNames(["en"], { type: "region" }); } catch { return null; } })();
function countryName(cc) {
  try { return REGIONS?.of(cc.toUpperCase()) || cc; } catch { return cc; }
}
// "Amsterdam, North Holland": the VPN exit's city and its state or province (left out when it repeats the city).
export function placeName(n) {
  return [n?.city, n?.region && n.region !== n.city ? n.region : null].filter(Boolean).join(", ");
}

export async function refreshNetwork(fresh = false) {
  const pill = $("#netPill");
  pill.classList.add("checking");
  try {
    const n = await api.network(fresh);
    pill.classList.toggle("bad", !!n?.error || !n?.ip);
    pill.querySelector(".np-ip").textContent = n?.ip || "unknown";
    pill.querySelector(".np-loc").textContent = placeName(n);
    pill.querySelector(".np-cc").innerHTML = n?.country
      ? `${flag(n.country)} <span class="cc-code">${esc(n.country)}</span><span class="cc-name">${esc(countryName(n.country))}</span>` : "";
    pill.title = `Public IP of this container${n?.checked_at ? `, checked ${new Date(n.checked_at).toLocaleTimeString()}` : ""}${n?.error ? `. ${n.error}` : ""}. Click to check again.`;
    window.dispatchEvent(new CustomEvent("coax:network", { detail: n }));
    return n;
  } catch (e) {
    pill.classList.add("bad");
    pill.querySelector(".np-ip").textContent = "unavailable";
    pill.querySelector(".np-cc").textContent = "";
    pill.querySelector(".np-loc").textContent = "";
    throw e;
  } finally {
    pill.classList.remove("checking");
  }
}
$("#netPill").addEventListener("click", () => refreshNetwork(true).catch(() => {}));

// ---------- Version (stamped into each build by scripts/stamp-version.sh) ----------
api.version().then((v) => {
  const el = $("#buildVer");
  if (v?.version) { el.textContent = `v${v.version}`; el.title = `coax ${v.version}`; }
}).catch(() => {});

// Previously on narrow screens the sidebar showed icons only, so the IP pill and the version moved to a bar above the page.
// The horizontal navigation now shows labels and keeps that separate bar for the IP and version.
const narrow = matchMedia("(max-width: 900px)");
function placeMeta() {
  const pill = $("#netPill"), ver = $("#buildVer"), foot = $(".sidebar-foot"), who = $("#who");
  if (narrow.matches) { $("#mobileBar").append(pill, ver); if (who) foot.after(who); }
  else { foot.before(pill); foot.after(ver); if (who) ver.before(who); }
}
narrow.addEventListener("change", placeMeta);
placeMeta();

// Keyboard: "/" focuses the page search.
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) && !document.querySelector(".modal")) {
    const s = document.querySelector(".page [data-search]");
    if (s) { e.preventDefault(); s.focus(); }
  }
});

initPopovers();

// First run: adopt the browser's time zone if coax has none of its own (user can change it in Settings).
async function adoptZone() {
  try {
    const cfg = await api.getConfig();
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (!cfg.timezone && cfg.timezone_effective?.source === "default" && zone && zone !== "UTC") {
      await api.putConfig({ timezone: zone });
    }
  } catch {}
}

// ---------- Signed-in user (nobody at home, unless Settings > Access asks for a sign-in there) ----------
function showWho(me) {
  if (me.local || !me.user) return;
  const who = document.createElement("div");
  who.className = "who small";
  who.id = "who";
  who.innerHTML = `<span class="who-name" title="Signed in">${esc(me.user)}</span><button class="btn btn-ghost btn-sm" type="button" aria-label="Sign out ${esc(me.user)}" title="Sign out ${esc(me.user)}">${icon("power")}<span class="who-label">Sign out</span></button>`;
  who.querySelector("button").addEventListener("click", async () => {
    try { await api.logout(); } catch (err) { toastError("Sign out failed", err); return; }   // still signed in: stay
    location.href = new URLSearchParams(location.search).get("tv") === "1"
      ? "/login.html?next=%2F%3Ftv%3D1&tv=1" : "/login.html";
  });
  document.body.append(who);
  placeMeta();
}

// The role comes first: it decides which pages there are and what may be asked.
async function whoAmI() {
  for (;;) {
    try { return await api.me(); } catch {
      $("#main").innerHTML = `<div class="empty" role="status" style="padding:36px 16px"><h3>Could not reach coax</h3><p class="small">Trying again.</p></div>`;
      await new Promise((done) => setTimeout(done, 3000));
    }
  }
}
whoAmI().then((me) => {
  if (me?.role) document.body.dataset.role = me.role;
  showWho(me || {});
  window.addEventListener("hashchange", route);
  route();
  health();
  setInterval(health, 10000);
  if (!can("manager")) return;
  pollNotes();
  setInterval(pollNotes, 15000);
  window.addEventListener("coax-reports", pollNotes);   // report.js: one was posted or discarded
  refreshNetwork().catch(() => {});
  setInterval(() => refreshNetwork().catch(() => {}), 300000);
  adoptZone();
});
