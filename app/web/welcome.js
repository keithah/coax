// Every way to watch, for whoever is signed in in this browser. An accepted invite lands here.
import { APPLE_APP_URL, ANDROID_APP_URL, KODI_ADDON_URL } from "./applinks.js";
import { confirmDialog, copyText } from "./ui.js";

import { isAwayCode, awayWarning, approvalMessage } from "./pairing.js";

const $ = (id) => document.getElementById(id);

function show(id, message) {
  $(id).textContent = message;
  $(id).hidden = !message;
}

async function ask(url, method = "GET", body) {
  const res = await fetch(url, { method, cache: "no-store",
    ...(body && { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }) })
    .catch(() => { throw new Error("Could not reach the coax server."); });
  // No ?next=: at home without a sign-in the sign-in page sends straight on, and back here would loop.
  if (res.status === 401) {
    location.replace("/login.html");
    return new Promise(() => {});   // the page is leaving: the caller must not go on or show an error
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Failed (${res.status}).`);
  return data;
}

let pairing;
async function start() {
  for (const [id, url] of [["apple", APPLE_APP_URL], ["android", ANDROID_APP_URL], ["kodi", KODI_ADDON_URL]]) {
    if (!url) continue;
    $(id + "Link").href = url;
    $(id).hidden = false;
  }
  try {
    const me = await ask("/api/welcome");
    pairing = me.pairing;
    $("address").textContent = location.origin;
    $("xtreamUser").textContent = me.xtream_user;
    $("watchHere").hidden = !me.web_player;
    $("welcome").hidden = false;
  } catch (err) { show("welcomeError", err.message); }
}

$("copyBtn").addEventListener("click", () => copyText($("address").textContent));

$("appBtn").addEventListener("click", async () => {
  show("welcomeError", "");
  $("appBtn").disabled = true;
  try {
    $("appPassword").textContent = (await ask("/client/v1/me/app-password", "POST")).password;
    $("appOut").hidden = false;
    $("appBtn").hidden = true;
  } catch (err) {
    show("welcomeError", err.message);
    $("appBtn").disabled = false;
  }
});

$("tvCode").addEventListener("submit", async (e) => {
  e.preventDefault();
  show("codeError", "");
  show("codeDone", "");
  $("codeBtn").disabled = true;
  try {
    const body = { user_code: $("code").value, own: true };
    if (isAwayCode(body.user_code)) {
      if (!pairing) throw new Error("Reload this page and sign in before linking a remote TV.");
      const approved = await confirmDialog({
        title: `Link TV with code ${body.user_code}?`,
        message: `${awayWarning} Approving as ${pairing.expected_user}, profile ${pairing.expected_profile} at ${location.origin}.`,
        confirm: "Approve", focusCancel: true,
      });
      if (!approved || $("code").value !== body.user_code) {
        $("code").focus();
        return;
      }
      Object.assign(body, pairing, { role: "viewer" });
    }
    const done = await ask("/client/v1/link/approve", "POST", body);
    show("codeDone", approvalMessage(done));
    $("code").value = "";
  } catch (err) {
    show("codeError", err.message);
  } finally {
    $("codeBtn").disabled = false;
  }
});

start();
