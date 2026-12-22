// The sign-in page: for requests from outside the home network, and at home when Settings > Access says so. Plain fetch, not api.js: a 401 there comes back here.

const form = document.getElementById("loginForm");
const error = document.getElementById("loginError");
const button = document.getElementById("loginBtn");

// Only a page on this server. Resolved the way the browser will ("/\t/host" and "/\\host" both leave it), then the
// origin must still be this one.
export function safeNext(search) {
  const next = new URLSearchParams(search).get("next") || "/";
  try {
    const url = new URL(next, location.origin);
    // The whole URL, not its path: "/a/..//evil.example" resolves to the path "//evil.example", which would leave.
    if (next.startsWith("/") && url.origin === location.origin) return url.href;
  } catch { /* not a URL */ }
  return "/";
}

function show(message) {
  error.textContent = message;
  error.hidden = !message;
}

async function me() {
  try {
    const res = await fetch("/api/auth/me", { cache: "no-store" });
    const data = await res.json();
    if (data.user) { location.replace(safeNext(location.search)); return; }
    if (!data.accounts) {
      document.getElementById("loginNote").textContent =
        "No accounts yet. Add one in Settings > Access from your home network, then sign in here.";
    }
  } catch { /* the form still works */ }
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  show("");
  button.disabled = true;
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: form.elements.username.value.trim(), password: form.elements.password.value }),
      cache: "no-store",
    });
    if (res.ok) { location.replace(safeNext(location.search)); return; }
    let data = {};
    try { data = await res.json(); } catch {}
    show(data.error || `Sign-in failed (${res.status}).`);
    form.elements.password.select();
  } catch {
    show("Could not reach the coax server.");
  } finally {
    button.disabled = false;
  }
});

me();
