// Eight-character codes always require a signed-in account and grant Viewer access only.
// The page a TV's code is typed into. Signed in, the TV gets that account. At home without a sign-in it gets the
// default user, and the page asks for the role without picking one (and for that user's PIN when it has one).
// QR links use ?code= for local codes and ?away= for eight-character codes. The latter takes precedence
// and hides the QR code on arrival.
import { confirmDialog } from "./ui.js";
import { qrcode } from "./vendor/qrcode.mjs";

const ROLES = [["viewer", "Viewer"], ["recorder", "Recorder"], ["manager", "Manager"], ["admin", "Admin"]];
import { isAwayCode, awayWarning, approvalMessage } from "./pairing.js";

const $ = (id) => document.getElementById(id);
const form = $("linkForm");
const SIGN_IN = "/login.html?next=" + encodeURIComponent(location.pathname + location.search);
let pairing;
let resetAccount = () => {};
let most = null;     // the highest role the TV can be given
let away = false;
let local = false;   // at home without a sign-in

function show(id, message) {
  $(id).textContent = message;
  $(id).hidden = !message;
}

async function ask(url, body) {
  const res = await fetch(url, body
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), cache: "no-store" }
    : { cache: "no-store" }).catch(() => { throw new Error("Could not reach the coax server."); });
  if (res.status === 401) location.replace(SIGN_IN);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Failed (${res.status}).`);
  return data;
}

const defaultNote = $("linkNote").textContent;
const waitingNote = "Waiting for remote discovery. Check Logs and the tunnel or the public HTTPS address in Settings > Access, then reload this page.";
function guestNote(status) {
  if (!status?.enabled) return "Remote discovery is off. Ask an admin to turn it on in Settings > Access.";
  if (!status.active) return waitingNote;
  return "Open the remote address and sign in to approve this TV.";
}
let needsSignIn = false;
let busy = false;
const ready = () => { $("linkBtn").disabled = busy || needsSignIn || !most || !form.elements.role.value; };

function draw(initial) {
  const top = ROLES.findIndex(([id]) => id === most);
  const roles = ROLES.slice(0, away ? Math.min(1, top + 1) : top + 1).map(([id, label]) => new Option(label, id));
  form.elements.role.replaceChildren(...(local ? [new Option("Choose", "")] : []), ...roles);
  form.elements.role.value = local ? "" : initial && !away ? most : "viewer";
  ready();
}

// This page's own address with the code typed so far. Nothing else goes into it. Not for an address only this computer has.
function drawQr() {
  if (prefilledAway && awayCode()) { $("linkQr").hidden = true; return; }
  if (/^(localhost|127\..*|\[::1\])$/.test(location.hostname)) return;
  const raw = form.elements.code.value.replace(/[\s-]/g, "");
  const code = /^[a-z0-9]+$/i.test(raw) ? raw.toLowerCase() : "";
  const key = isAwayCode(code) ? "away" : "code";
  const address = `${location.origin}/link.html${code ? `?${key}=${key === "away" ? code.toUpperCase() : code}` : ""}`;
  const qr = qrcode(0, "M");   // 0: the smallest size that fits
  qr.addData(address);
  qr.make();
  $("linkQrCode").innerHTML = qr.createSvgTag({ cellSize: 4, margin: 16, scalable: true });
  $("linkQrText").textContent = address;
  $("linkQr").hidden = false;
}

async function start() {
  try {
    const me = await ask("/api/auth/me?pairing=1");
    if (!me.user) { location.replace(SIGN_IN); return; }
    local = me.local;
    let status, discoveryError;
    if (!filled || local) {
      try {
        status = await ask("/api/discovery").catch(() => ask("/api/discovery"));
      } catch (err) {
        discoveryError = `${err.message} Reload to retry remote discovery.`;
        show("awayStatus", discoveryError);
      }
    }
    if (local && me.accounts === false) {
      show("linkNote", "No accounts yet. Add one on the Users page, then link the TV here.");
      return;
    }
    // Without a sign-in the profiles are the default user's, and its main one has its role.
    const main = local && (await ask("/client/v1/profiles")).find((p) => p.owner);
    pairing = me.local ? status?.pairing : me.pairing;
    resetAccount = () => {
      const remote = awayCode();
      if (most && !remote && !away) return;
      away = remote;
      local = me.local && !(away && status?.signed_role);
      const initial = !most;
      most = local ? main.role : me.local ? status.signed_role : me.role;
      needsSignIn = away && local;
      $("linkPinField").hidden = away || !main?.pin;
      draw(initial);
      show("linkNote", needsSignIn ? discoveryError || guestNote(status) : away ? `${awayWarning} Approving as ${me.local ? (status?.signed_user || "your signed-in account") : me.user} at ${location.origin}.` : defaultNote);
    };
    resetAccount();
    if (!filled) {
      if (status?.remember) {
        $("rememberServer").href = status.remember;
        $("rememberServer").hidden = false;
      } else if (status?.enabled && !status.active) show("awayStatus", waitingNote);
      else if (status?.active && me.local && !status.signed_role) {
        show("awayStatus", "To remember this server on your phone, open its public HTTPS address on your phone, sign in as an admin and return to Link a TV.");
      }
    }
    if (filled && !away) show("linkNote", "Link this TV only if its screen shows this code. It works for 10 minutes.");
    else form.elements.code.focus();
  } catch (err) { show("linkError", err.message); }
}

form.elements.code.addEventListener("input", () => { drawQr(); resetAccount(); });
form.elements.role.addEventListener("change", ready);
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (busy) return;
  if (away !== awayCode()) resetAccount();
  if (!most || needsSignIn || !form.elements.role.value) return;
  show("linkError", "");
  show("linkDone", "");
  busy = true;
  ready();
  try {
    const body = { user_code: form.elements.code.value, role: form.elements.role.value };
    if (away) {
      form.elements.role.value = "viewer";
      if (!pairing) throw new Error("Reload this page and sign in before linking a remote TV.");
      const approved = await confirmDialog({
        title: `Link TV with code ${body.user_code}?`,
        message: `${awayWarning} Approving as ${pairing.expected_user}, profile ${pairing.expected_profile} at ${location.origin}.`,
        confirm: "Approve", focusCancel: true,
      });
      if (!approved || form.elements.code.value !== body.user_code) return;
      Object.assign(body, pairing, { away: true, own: true, role: "viewer" });
    }
    if (!$("linkPinField").hidden) body.pin = form.elements.pin.value;
    const done = await ask("/client/v1/link/approve", body);
    show("linkDone", approvalMessage(done));
    if (form.elements.code.value === body.user_code) form.elements.code.value = "";
    form.elements.pin.value = "";
    resetAccount();
    drawQr();
  } catch (err) {
    show("linkError", err.message);
    form.elements.code.select();
  } finally {
    busy = false;
    ready();
  }
});

const params = new URLSearchParams(location.search);
const awayCode = () => isAwayCode(form.elements.code.value);
const filled = (params.get("away") ?? params.get("code") ?? "").slice(0, 12);
form.elements.code.value = filled;
const prefilledAway = awayCode();
drawQr();
start();
