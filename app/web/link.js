// The page a TV's code is typed into. Signed in, the TV gets that account. At home without a sign-in there is no
// account, so the page asks for one. Plain fetch, like login.js.

const ROLES = [["viewer", "Viewer"], ["recorder", "Recorder"], ["manager", "Manager"], ["admin", "Admin"]];
const $ = (id) => document.getElementById(id);
const form = $("linkForm");
let accounts = [];   // [{name, role, pin}] to choose from; one without a choice when signed in

function show(id, message) {
  $(id).textContent = message;
  $(id).hidden = !message;
}

async function ask(url, body) {
  const res = await fetch(url, body
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), cache: "no-store" }
    : { cache: "no-store" }).catch(() => { throw new Error("Could not reach the coax server."); });
  if (res.status === 401) location.replace("/login.html?next=%2Flink.html");
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Failed (${res.status}).`);
  return data;
}

const chosen = () => accounts[form.elements.who.selectedIndex] || accounts[0];

function draw() {
  const account = chosen();
  const top = ROLES.findIndex(([id]) => id === account.role);
  form.elements.role.replaceChildren(...ROLES.slice(0, top + 1).map(([id, label]) => new Option(label, id)));
  form.elements.role.value = account.role;
  form.elements.pin.value = "";
  $("linkPinField").hidden = !account.pin;
}

async function start() {
  try {
    const me = await ask("/api/auth/me");
    if (!me.user) { location.replace("/login.html?next=%2Flink.html"); return; }
    accounts = me.local ? await ask("/client/v1/profiles") : [{ name: me.user, role: me.role, pin: false }];
    if (!accounts.length) {
      show("linkNote", "No accounts yet. Add one in Settings > Access, then link the TV here.");
      return;
    }
    form.elements.who.replaceChildren(...accounts.map((a) => new Option(a.name, a.name)));
    $("linkWhoField").hidden = !me.local;
    draw();
    $("linkBtn").disabled = false;
    form.elements.code.focus();
  } catch (err) { show("linkError", err.message); }
}

form.elements.who.addEventListener("change", draw);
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
  } catch (err) {
    show("linkError", err.message);
    form.elements.code.select();
  } finally {
    $("linkBtn").disabled = false;
  }
});

start();
