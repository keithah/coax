// The page a TV's code is typed into. Signed in, the TV gets that account. At home without a sign-in it gets the
// default user, and the page asks for the role without picking one (and for that user's PIN when it has one). A QR code opens it with ?code= filled in. Plain fetch, like login.js.
import { qrcode } from "./vendor/qrcode.mjs";

const ROLES = [["viewer", "Viewer"], ["recorder", "Recorder"], ["manager", "Manager"], ["admin", "Admin"]];
const $ = (id) => document.getElementById(id);
const form = $("linkForm");
const SIGN_IN = "/login.html?next=" + encodeURIComponent(location.pathname + location.search);
let resetAccount = () => {};
let most = null;     // the highest role the TV can be given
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

const ready = () => { $("linkBtn").disabled = !most || !form.elements.role.value; };

function draw() {
  const top = ROLES.findIndex(([id]) => id === most);
  const roles = ROLES.slice(0, top + 1).map(([id, label]) => new Option(label, id));
  form.elements.role.replaceChildren(...(local ? [new Option("Choose", "")] : []), ...roles);
  form.elements.role.value = local ? "" : most;
  ready();
}

// This page's own address with the code typed so far. Nothing else goes into it. Not for an address only this computer has.
function drawQr() {
  if (away) return;
  if (/^(localhost|127\..*|\[::1\])$/.test(location.hostname)) return;
  const code = form.elements.code.value.toLowerCase().replace(/[^a-z0-9]/g, "");
  const key = /^[0-9]{6}$/.test(code) ? "away" : "code";
  const address = `${location.origin}/link.html${code ? `?${key}=${code}` : ""}`;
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
    const status = (!filled || away) ? await ask("/api/discovery").catch(() => null) : null;
    if (local && status?.signed_role && away) {
      local = false;
      me.role = status.signed_role;
      form.dataset.own = "yes";
    }
    if (local && me.accounts === false) {
      show("linkNote", "No accounts yet. Add one on the Users page, then link the TV here.");
      return;
    }
    // Without a sign-in the profiles are the default user's, and its main one has its role.
    const main = local && (await ask("/client/v1/profiles")).find((p) => p.owner);
    most = local ? main.role : me.role;
    $("linkPinField").hidden = !main?.pin;
    draw();
    if (away) {
      if (local) {
        $("linkBtn").disabled = true;
        show("linkError", "Open the remote address and sign in to approve this TV.");
        return;
      }
      form.elements.role.value = "viewer";
      show("linkNote", "Away from home. Only approve if these six digits match your TV. Never approve a code someone sent you.");
      return;
    }
    if (!filled && !local) {
      let numeric = false;
      const updateRole = () => {
        const remote = /^[0-9]{6}$/.test(form.elements.code.value.replace(/[\s-]/g, ""));
        if (numeric === remote) return;
        numeric = remote;
        form.elements.role.value = remote ? "viewer" : most;
        show("linkNote", remote ? "Only approve if your TV shows these six digits." : "");
      };
      form.elements.code.addEventListener("input", updateRole);
      updateRole();
      resetAccount = updateRole;
    }
    if (!filled && local && status?.signed_role && status.enabled) {
      const updateAccount = () => {
        const remote = /^[0-9]{6}$/.test(form.elements.code.value.replace(/[\s-]/g, ""));
        if (remote === !local) return;
        local = !remote;
        most = remote ? status.signed_role : main.role;
        $("linkPinField").hidden = remote || !main.pin;
        draw();
        if (remote) form.elements.role.value = "viewer";
        show("linkNote", remote ? "Link to your signed-in account only if your TV shows these six digits." : "");
      };
      form.elements.code.addEventListener("input", updateAccount);
      updateAccount();
      resetAccount = updateAccount;
    }
    if (!filled) {
      if (status?.remember) {
        $("rememberServer").href = status.remember;
        $("rememberServer").hidden = false;
      } else if (status?.enabled) show("awayStatus", "Waiting for remote discovery. Check the tunnel and reload this page.");
    }
    if (filled) show("linkNote", "Link this TV only if its screen shows this code. It works for 10 minutes.");
    else form.elements.code.focus();
  } catch (err) { show("linkError", err.message); }
}

form.elements.code.addEventListener("input", drawQr);
form.elements.role.addEventListener("change", ready);
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  show("linkError", "");
  show("linkDone", "");
  $("linkBtn").disabled = true;
  try {
    const body = { user_code: form.elements.code.value, role: form.elements.role.value };
    if (away) body.away = true;
    if (form.dataset?.own) body.own = true;
    if (!$("linkPinField").hidden) body.pin = form.elements.pin.value;
    const done = await ask("/client/v1/link/approve", body);
    show("linkDone", done.away ? `Approved. Choose Connect only if the TV shows ${done.away_url}.` :
      `${done.device_name} is linked to ${done.user}. It starts in a few seconds.`);
    form.elements.code.value = form.elements.pin.value = "";
    resetAccount();
    drawQr();
  } catch (err) {
    show("linkError", err.message);
    form.elements.code.select();
  } finally {
    ready();
  }
});

const params = new URLSearchParams(location.search);
const away = params.has("away");
const filled = (params.get(away ? "away" : "code") || "").slice(0, 12);
form.elements.code.value = filled;
drawQr();
start();
