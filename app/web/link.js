// The page a TV's code is typed into. Signed in, the TV gets that account. At home without a sign-in there is no
// account, so the page asks for one and for the role, and picks neither itself. A QR code opens it with ?code= filled in. Plain fetch, like login.js.
import { qrcode } from "./vendor/qrcode.mjs";

const ROLES = [["viewer", "Viewer"], ["recorder", "Recorder"], ["manager", "Manager"], ["admin", "Admin"]];
const $ = (id) => document.getElementById(id);
const form = $("linkForm");
const SIGN_IN = "/login.html?next=" + encodeURIComponent(location.pathname + location.search);
let accounts = [];   // [{name, role, pin}] to choose from; one without a choice when signed in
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

const chosen = () => (local ? accounts.find((a) => a.name === form.elements.who.value) : accounts[0]);
const ready = () => { $("linkBtn").disabled = !chosen() || !form.elements.role.value; };

function draw() {
  const account = chosen();
  const top = ROLES.findIndex(([id]) => id === account?.role);
  const roles = ROLES.slice(0, top + 1).map(([id, label]) => new Option(label, id));
  form.elements.role.replaceChildren(...(local ? [new Option("Choose", "")] : []), ...roles);
  form.elements.role.value = local ? "" : account.role;
  form.elements.pin.value = "";
  $("linkPinField").hidden = !account?.pin;
  ready();
}

// This page's own address with the code typed so far. Nothing else goes into it. Not for an address only this computer has.
function drawQr() {
  if (/^(localhost|127\..*|\[::1\])$/.test(location.hostname)) return;
  const code = form.elements.code.value.toLowerCase().replace(/[^a-z0-9]/g, "");
  const address = `${location.origin}/link.html${code ? `?code=${code}` : ""}`;
  const qr = qrcode(0, "M");   // 0: the smallest size that fits
  qr.addData(address);
  qr.make();
  $("linkQrCode").innerHTML = qr.createSvgTag({ cellSize: 4, margin: 16, scalable: true });
  $("linkQrText").textContent = address;
  $("linkQr").hidden = false;
}

async function start() {
  try {
    const me = await ask("/api/auth/me");
    if (!me.user) { location.replace(SIGN_IN); return; }
    local = me.local;
    accounts = local ? await ask("/client/v1/profiles") : [{ name: me.user, role: me.role, pin: false }];
    if (!accounts.length) {
      show("linkNote", "No accounts yet. Add one in Settings > Access, then link the TV here.");
      return;
    }
    form.elements.who.replaceChildren(new Option("Choose", ""), ...accounts.map((a) => new Option(a.name, a.name)));
    $("linkWhoField").hidden = !local;
    draw();
    if (filled) show("linkNote", "Link this TV only if its screen shows this code. It works for 10 minutes.");
    else form.elements.code.focus();
  } catch (err) { show("linkError", err.message); }
}

form.elements.code.addEventListener("input", drawQr);
form.elements.who.addEventListener("change", draw);
form.elements.role.addEventListener("change", ready);
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  show("linkError", "");
  show("linkDone", "");
  $("linkBtn").disabled = true;
  try {
    const account = chosen();
    const body = { user_code: form.elements.code.value, name: account.name, role: form.elements.role.value };
    if (account.pin) body.pin = form.elements.pin.value;
    const done = await ask("/client/v1/link/approve", body);
    show("linkDone", `${done.device_name} is linked to ${done.user}. It starts in a few seconds.`);
    form.elements.code.value = form.elements.pin.value = "";
    drawQr();
  } catch (err) {
    show("linkError", err.message);
    form.elements.code.select();
  } finally {
    ready();
  }
});

const filled = (new URLSearchParams(location.search).get("code") || "").slice(0, 12);
form.elements.code.value = filled;
drawQr();
start();
