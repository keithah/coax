// Report a problem: a screenshot of this page and the log, both cleaned by the server so they do not name the IPTV
// service, then a new GitHub issue. GitHub takes no file in a link, so the files are saved for the user to drag in.
// Nothing is sent anywhere by coax itself. Clipboard and screen capture need https, which a LAN coax lacks.
import { api } from "./api.js";
import { $, can, esc, confirmDialog, openModal, toast, toastError } from "./ui.js";

const REPO = "https://github.com/keithah/coax/issues/new";
const URL_MAX = 7000;   // GitHub refuses links past about 8,000 characters

// Whether any of it shows: inside the window and inside every box around it that clips.
function onScreen(node, styles, range) {
  const select = node.parentElement.closest("select");   // a closed list draws its choice in the box, not the option
  if (select && !node.parentElement.selected) return false;
  range.selectNodeContents(node);
  const r = select ? select.getBoundingClientRect() : range.getBoundingClientRect();
  // Half a window beyond the bottom too: the picture has no web fonts, so lines wrap a little differently in it.
  let top = 0, left = 0, bottom = window.innerHeight * 1.5, right = window.innerWidth;
  for (let p = (select || node).parentElement; p && p !== document.body; p = p.parentElement) {
    if (!styles.has(p)) styles.set(p, getComputedStyle(p).overflow === "visible" ? null : p.getBoundingClientRect());
    const c = styles.get(p);
    if (c) { top = Math.max(top, c.top); left = Math.max(left, c.left); bottom = Math.min(bottom, c.bottom); right = Math.min(right, c.right); }
  }
  return r.bottom > top && r.top < bottom && r.right > left && r.left < right;
}

const texts = (root) => {
  const out = [], walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) out.push(n);
  return out;
};

// The page as it is on screen: a copy with everything private taken out, and every word that will show in it
// (slots), for the server to clean. Words out of sight become x's, which hold the layout and say nothing.
function copyPage() {
  const copy = document.body.cloneNode(true);
  const slots = [], styles = new Map();
  const range = document.createRange();   // one: the browser updates every range on every later change
  const liveText = texts(document.body);
  const scrolled = [];
  const from = document.body.querySelectorAll("*");
  copy.querySelectorAll("*").forEach((el, i) => {
    const src = from[i];
    if (src.scrollTop || src.scrollLeft) scrolled.push([el, src.scrollLeft, src.scrollTop]);
    if (el.tagName === "SELECT") [...el.options].forEach((o, n) => o.toggleAttribute("selected", n === src.selectedIndex));
    else if (el.tagName === "TEXTAREA") el.textContent = src.value;
    else if (src.type === "checkbox" || src.type === "radio") el.toggleAttribute("checked", src.checked);
    else if (el.tagName === "INPUT") el.setAttribute("value", src.type === "password" ? "" : src.value);
  });
  texts(copy).forEach((n, i) => {
    if (!n.nodeValue.trim()) return;
    if (liveText[i] && onScreen(liveText[i], styles, range)) slots.push([n.nodeValue, (v) => { n.nodeValue = v; }, n]);
    else n.nodeValue = n.nodeValue.replace(/\S/g, "x");
  });
  // Address, sign-in and viewer details; other sites' pictures (a logo can name the service) and frames.
  copy.querySelectorAll("script, style, iframe, video, #toasts, #modalRoot").forEach((el) => el.remove());
  // Unseen but still taking their room: the page must not move, or words blanked above would come into view.
  copy.querySelectorAll("#netPill, #who, [data-private]").forEach((el) => { el.style.opacity = "0"; });
  copy.querySelectorAll("img").forEach((el) => { el.removeAttribute("src"); el.style.visibility = "hidden"; });
  copy.querySelectorAll("[srcset], [style*='url(']").forEach((el) => { el.removeAttribute("srcset"); el.style.backgroundImage = "none"; });
  // A still picture shows no tooltip, and a picture without its file would draw its alt text.
  copy.querySelectorAll("[title], [alt]").forEach((el) => { el.removeAttribute("title"); el.removeAttribute("alt"); });
  copy.querySelectorAll("input, [placeholder]").forEach((el) => {
    for (const name of ["value", "placeholder"]) {
      const v = el.getAttribute(name);
      if (v && v.trim()) slots.push([v, (s) => el.setAttribute(name, s), el]);
    }
  });
  // A still picture cannot be scrolled, so the content of each scrolled box is moved instead.
  for (const [el, x, y] of scrolled) {
    const inner = document.createElement("div");
    inner.style.margin = `${-y}px 0 0 ${-x}px`;
    inner.append(...el.childNodes);
    el.append(inner);
  }
  return [copy, slots.filter((s) => copy.contains(s[2]))];
}

async function draw(copy) {
  const w = window.innerWidth, h = window.innerHeight;
  let css = "";
  for (const sheet of document.styleSheets) {
    try { css += [...sheet.cssRules].map((r) => r.cssText).join("\n"); } catch {}
  }
  const page = document.createElement("html");
  page.setAttribute("data-theme", document.documentElement.dataset.theme || "dark");
  const style = document.createElement("style");
  style.textContent = css.replace(/:root/g, "html") + `\n*{animation:none !important;transition:none !important}body{margin:${-window.scrollY}px 0 0 !important;width:${w}px}`;
  page.append(style, copy);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}"><foreignObject width="100%" height="100%">${new XMLSerializer().serializeToString(page)}</foreignObject></svg>`;
  const img = new Image();
  await new Promise((done, fail) => {
    img.onload = done;
    img.onerror = () => fail(new Error("the browser could not draw the page"));
    img.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;   // a blob: address would taint the canvas
  });
  const canvas = document.createElement("canvas");
  canvas.width = w;
  canvas.height = h;
  const g = canvas.getContext("2d");
  g.fillStyle = getComputedStyle(document.body).backgroundColor;
  g.fillRect(0, 0, w, h);
  g.drawImage(img, 0, 0);
  return canvas.toDataURL("image/png");
}

// The lines worth putting in the link itself, newest kept, within what the link can carry.
export function excerpt(log, fits) {
  const lines = log.split("\n").filter(Boolean);
  const notable = lines.filter((l) => / (WARNING|ERROR|CRITICAL) |audio|status: /.test(l));
  const out = [];
  for (const line of (notable.length ? notable : lines).reverse()) {
    if (!fits([line, ...out].join("\n"))) break;
    out.unshift(line);
  }
  return out.join("\n");
}

export function issueUrl(title, what, info, log, shot) {
  const body = (tail) => [
    "### What happened", what || "(describe it here)",
    "### Setup", `- coax ${info.version}`, `- Providers: ${info.providers}`, `- Transcode: ${info.transcode}`,
    info.from ? `- From: ${info.from}` : `- Page: ${info.page}\n- Browser: ${info.browser}`,
    shot ? "### Screenshot\nDrag `coax-screenshot.png` (saved to your downloads) here." : "",
    log ? "### Log\nDrag `coax-log.txt` (saved to your downloads) here. Latest notable lines:\n\n```\n" + tail + "\n```" : "",
  ].filter(Boolean).join("\n\n");
  const url = (tail) => `${REPO}?${new URLSearchParams({ title, body: body(tail) })}`;
  return url(log ? excerpt(log, (t) => url(t).length <= URL_MAX) : "");
}

function save(name, href) {
  const a = document.createElement("a");
  a.href = href;
  a.download = name;
  a.click();
}

// What the dialog shows for the page in front of the user.
async function here() {
  const info = { page: location.hash.replace(/^#\/?/, "").split(/[/?]/)[0] || "guide", browser: navigator.userAgent };
  let shot = "", r;
  try {
    const [copy, slots] = copyPage();   // taken before the dialog covers the page
    r = await api.report(slots.map((s) => s[0]));
    slots.forEach((s, i) => s[1](r.texts[i]));
    shot = await draw(copy);
  } catch (e) {
    console.warn(e);   // the report still works without a picture
    r ||= await api.report([]);
  }
  Object.assign(info, { version: r.version, providers: r.providers, transcode: r.transcode, log: r.log });
  return { info, shot, what: "" };
}

// The same for a report an app sent (GET /api/reports/<id>). Its own log goes last: the link keeps the newest lines.
function fromApp(saved) {
  const log = [saved.server_log && `=== coax server ===\n${saved.server_log}`, saved.log && `=== app ===\n${saved.log}`];
  return {
    info: { version: saved.version, providers: saved.providers, transcode: saved.transcode,
      from: [saved.app, saved.app_version, saved.device && `on ${saved.device}`].filter(Boolean).join(" ") || "an app",
      log: log.filter(Boolean).join("\n") },
    shot: saved.screenshot ? `data:image/png;base64,${saved.screenshot}` : "",
    what: saved.what || "",
  };
}

export async function openReport(saved) {
  let report;
  try { report = saved ? fromApp(saved) : await here(); } catch (err) { toastError("Could not prepare the report", err); return; }
  const { info, shot, what } = report;

  const m = openModal({ title: "Report a problem", wide: true, body: `
    <p class="faint small">This opens a new issue on GitHub, which anyone can read. coax removed logins, tokens, web and IP addresses and your IPTV provider's name. That is automatic and can miss things, so read the log and check the picture before you send them. Channel and group names are left in.${saved && shot ? " <strong>The picture came from the app and was not cleaned.</strong>" : ""}</p>
    <div class="field"><label for="rpTitle">Title</label><input class="input" id="rpTitle" placeholder="Audio cut out on a channel"></div>
    <div class="field" style="margin:10px 0"><label for="rpWhat">What happened</label><textarea class="input" id="rpWhat" rows="3" placeholder="What you were watching, on which device, and what time">${esc(what)}</textarea></div>
    ${shot ? `<label class="row" style="gap:8px"><input type="checkbox" class="check" id="rpShotOn" checked> Include screenshot</label>
    <img id="rpShot" src="${shot}" alt="Screenshot" style="display:block;width:100%;border:1px solid var(--border);margin:6px 0">`
    : `<p class="faint small">${saved ? "No screenshot came with this report." : "The screenshot could not be made. You can attach your own on GitHub."}</p>`}
    <label class="row" style="gap:8px;margin:8px 0"><input type="checkbox" class="check" id="rpLogOn" checked> Include log (cleaned; read it below and delete anything you like)</label>
    <textarea class="input mono small" id="rpLog" rows="10" wrap="off" style="width:100%">${esc(info.log)}</textarea>
    <p class="small" id="rpSaved" role="status"></p>`,
    foot: `${saved && can("admin") ? `<button class="btn" data-discard>Discard report</button>` : ""}${saved ? `<button class="btn" data-posted>Mark as posted</button>` : ""}<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-send>Open GitHub issue</button>` });

  $("#rpShotOn", m.el)?.addEventListener("change", (e) => { $("#rpShot", m.el).style.display = e.target.checked ? "block" : "none"; });
  $("#rpLogOn", m.el).addEventListener("change", (e) => { $("#rpLog", m.el).hidden = !e.target.checked; });
  $("[data-discard]", m.el)?.addEventListener("click", async () => {
    try { await api.reportDelete(saved.id); m.close(); toast("Discarded", "The report is gone.", "ok"); window.dispatchEvent(new Event("coax-reports")); }
    catch (err) { toastError("Could not discard", err); }
  });
  // By hand: an opened link does not say that GitHub took the issue.
  $("[data-posted]", m.el)?.addEventListener("click", async () => {
    if (!await confirmDialog({ title: "Mark as posted?", message: "Only when the issue is on GitHub. coax then deletes the report.", confirm: "Mark as posted" })) return;
    try { await api.reportPosted(saved.id); m.close(); toast("Marked as posted", "It no longer waits.", "ok"); window.dispatchEvent(new Event("coax-reports")); }
    catch (err) { toastError("Could not mark it", err); }
  });
  $("[data-send]", m.el).addEventListener("click", () => {
    const log = $("#rpLogOn", m.el).checked ? $("#rpLog", m.el).value : "";
    const withShot = !!$("#rpShotOn", m.el)?.checked;
    const title = $("#rpTitle", m.el).value.trim() || "Problem report";
    const url = issueUrl(title, $("#rpWhat", m.el).value.trim(), info, log, withShot);
    if (url.length > URL_MAX) {   // the log's lines give way; the user's own words are theirs to shorten
      toast("Too long for GitHub", "Shorten what happened or the title, and paste the rest into the issue.", "warn");
      return;
    }
    // First, while this is still the click: a later window.open is blocked as a popup.
    window.open(url, "_blank", "noopener");
    const files = [];
    if (withShot) files.push(["coax-screenshot.png", shot]);
    if (log) files.push(["coax-log.txt", URL.createObjectURL(new Blob([log], { type: "text/plain" }))]);
    const next = saved ? "Once the issue is there, press Mark as posted. " : "";
    if (!files.length) { if (saved) $("#rpSaved", m.el).textContent = next; else m.close(); return; }
    files.forEach(([name, href]) => save(name, href));
    // A browser may hold back a second download, so the dialog stays with a link for each.
    $("#rpSaved", m.el).innerHTML = `${next}Drag these from your downloads into the issue. If one is missing, save it here: ${
      files.map(([name, href]) => `<a href="${href}" download="${name}">${name}</a>`).join(" · ")}`;
    $("#rpSaved", m.el).scrollIntoView({ block: "nearest" });
  });
}
