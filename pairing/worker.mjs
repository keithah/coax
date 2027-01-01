// Public codes never resolve to addresses. Only the TV holds the poll ticket
// and only that TV knows the preimage that redeems an approval at coax.
const hex = bytes => Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
const digest = async value => hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)));
const valid = s => typeof s === "string" && /^[a-f0-9]{64}$/.test(s);
const reply = (body = {}, status = 200) => Response.json(body, {status, headers: {"Cache-Control": "no-store"}});
const invalid = () => reply({}, 400);

function origin(url) {
  try {
    const u = new URL(url);
    return u.protocol === "https:" && u.origin === url && /^[a-z0-9.-]+\.(?:[a-z]{2,}|xn--[a-z0-9-]{1,59})$/.test(u.hostname)
      && !/\.(local|internal|lan|home|home\.arpa|localdomain|localhost)$/.test(u.hostname);
  } catch { return false; }
}

// Keep IPv4 intact. Group Cloudflare's IPv6 address by /64 at the edge and
// by /48 for starts, registrations and claims. Use whole 16-bit words.
function clientNetwork(ip, bits) {
  if (!ip?.includes(":")) return ip;
  const [left, right] = ip.split("::");
  const start = left ? left.split(":") : [];
  const end = right ? right.split(":") : [];
  const words = [...start, ...Array(Math.max(0, 8 - start.length - end.length)).fill("0"), ...end];
  return words.slice(0, bits / 16).map(word => parseInt(word, 16).toString(16)).join(":") + "::/" + bits;
}

async function api(path, b, db, ip) {
  const now = Math.floor(Date.now() / 1000);
  const query = (sql, ...args) => db.prepare(sql).bind(...args);
  if (path === "/start" && valid(b.proof)) {
    const ticket = hex(crypto.getRandomValues(new Uint8Array(32)));
    const hash = await digest(ticket);
    for (let i = 0; i < 5; i++) {
      const code = String(crypto.getRandomValues(new Uint32Array(1))[0] % 1000000).padStart(6, "0");
      const row = await query("INSERT OR IGNORE INTO pairs(code,ticket,proof,expires) VALUES(?,?,?,?) RETURNING code",
        code, hash, b.proof, now + 600).first();
      if (row) return reply({code, ticket});
    }
    return reply({}, 409);
  }
  if (path === "/poll" && valid(b.ticket)) {
    const row = await query("SELECT p.ready,s.id,s.url FROM pairs p LEFT JOIN servers s ON p.handle=s.handle AND s.expires>? WHERE ticket=? AND p.expires>?",
      now, await digest(b.ticket), now).first();
    if (!row) return reply({}, 410);
    return reply(row.ready && row.url ? {id: row.id, url: row.url} : {});
  }
  if (path === "/resolve" && valid(b.handle)) {
    const row = await query("SELECT url FROM servers WHERE handle=? AND expires>?", b.handle, now).first();
    return row ? reply(row) : reply({}, 404);
  }
  if (!valid(b.key)) return invalid();
  const handle = await digest(b.key);
  if (path === "/register" && origin(b.url) && typeof b.id === "string" && /^[a-f0-9-]{36}$/.test(b.id)) {
    // A renewal may keep approvals only for the same registered address.
    await db.batch([
      query("DELETE FROM pairs WHERE handle=? AND NOT EXISTS (SELECT 1 FROM servers WHERE handle=? AND url=?)",
        handle, handle, b.url),
      query("INSERT OR REPLACE INTO servers VALUES(?,?,?,?)", handle, b.id, b.url, now + 300)
    ]);
    return reply();
  }
  if (path === "/remove") {
    await db.batch([query("DELETE FROM pairs WHERE handle=?", handle), query("DELETE FROM servers WHERE handle=?", handle)]);
    return reply();
  }
  if (typeof b.code !== "string" || !/^\d{6}$/.test(b.code)) return invalid();
  if (path === "/claim") {
    // D1 runs a batch as one transaction. Only an admitted attempt checks
    // the code. Its unique id gates consumption even across simultaneous claims.
    const attempt = crypto.randomUUID();
    const bucket = await digest("network:" + clientNetwork(ip, 48));
    const [lease, admission, claim] = await db.batch([
      query("SELECT 1 FROM servers WHERE handle=? AND expires>unixepoch()", handle),
      query(`INSERT INTO claim_attempts(id,handle,bucket,expires)
        SELECT ?, ?, ?, unixepoch()+60
        WHERE EXISTS (SELECT 1 FROM servers WHERE handle=? AND expires>unixepoch())
          AND (SELECT count(*) FROM claim_attempts WHERE handle=? AND expires>unixepoch()) < 5
          AND (SELECT count(*) FROM claim_attempts WHERE bucket=? AND expires>unixepoch()) < 10
        RETURNING id`, attempt, handle, bucket, handle, handle, bucket),
      query(`UPDATE pairs SET handle=?
        WHERE code=(SELECT ? FROM claim_attempts WHERE id=?)
          AND handle IS NULL AND expires>unixepoch() RETURNING proof`, handle, b.code, attempt)
    ]);
    if (!admission.results.length) return reply({}, lease.results.length ? 429 : 410);
    return claim.results.length ? reply(claim.results[0]) : invalid();
  }
  if (path === "/ready" && valid(b.proof)) {
    const row = await query("UPDATE pairs SET ready=1 WHERE code=? AND handle=? AND proof=? AND expires>? AND ready=0 RETURNING code",
      b.code, handle, b.proof, now).first();
    return row ? reply() : invalid();
  }
  return invalid();
}

export default {
  async scheduled(_, env) {
    // Keep the old address for renewal checks while a claimed ticket is live.
    await env.DB.batch([
      env.DB.prepare("DELETE FROM claim_attempts WHERE expires<=unixepoch()"),
      env.DB.prepare("DELETE FROM pairs WHERE expires<=unixepoch()"),
      env.DB.prepare("DELETE FROM servers WHERE expires<=unixepoch() AND NOT EXISTS (SELECT 1 FROM pairs WHERE pairs.handle=servers.handle)")
    ]);
  },
  async fetch(req, env) {
    const u = new URL(req.url);
    if (req.method === "GET" && u.pathname === "/") return new Response(page, {headers: {
      "Content-Type": "text/html;charset=utf-8", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
      "Content-Security-Policy": "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    }});
    const length = req.headers.get("content-length");
    if (req.method !== "POST" || req.headers.get("content-type")?.split(";")[0] !== "application/json"
        || !/^\d+$/.test(length) || Number(length) > 2048) return invalid();
    if (!["/poll", "/start", "/resolve", "/register", "/remove", "/claim", "/ready"].includes(u.pathname)) return invalid();
    const ip = req.headers.get("cf-connecting-ip");
    const key = u.pathname + ":" + clientNetwork(ip, 64);
    const limiter = u.pathname === "/poll" ? env.POLL_LIMIT : env.LIMIT;
    if (!(await limiter.limit({key})).success) return reply({}, 429);
    // Keep the /64 limit and cap allocations across rotating subnets too.
    if ((u.pathname === "/start" || u.pathname === "/register") && ip?.includes(":")) {
      const prefix = u.pathname + ":" + clientNetwork(ip, 48);
      if (!(await env.PREFIX_LIMIT.limit({key: prefix})).success) return reply({}, 429);
    }
    const b = await req.json().catch(() => null);
    return b && typeof b === "object" ? api(u.pathname, b, env.DB, ip) : invalid();
  }
};

const page = `<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Link a TV · coax</title>
<style>
*{box-sizing:border-box}
body{background:#101722;color:#f5f7fa;font:17px/1.5 Arial,sans-serif;margin:clamp(1rem,8vh,5rem) auto;padding:1.25rem;max-width:27rem}
strong{color:#66dfcd;font-size:1.6rem}h1{margin:.4rem 0 1.3rem}
input,button{width:100%;padding:.85rem;border:0;border-radius:.6rem;font:inherit;margin:.4rem 0 .85rem}
input[name=code]{letter-spacing:.35em;text-indent:.35em;text-align:center;font:2rem monospace}
button{background:#66dfcd;color:#101722;font-weight:600;cursor:pointer}
button:disabled{opacity:.6;cursor:wait}
.secondary{background:transparent;color:#66dfcd;font-size:1rem}
p{overflow-wrap:anywhere;color:#c7d4e4;font-size:1rem;margin:.5rem 0 1rem}
</style>
<strong>coax</strong><h1>Link a TV</h1>
<form method="post"><label>Code on your TV<input name="code" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="000000" autocomplete="one-time-code" required></label>
<label id="address">Server address<input name="server" inputmode="url" autocapitalize="none" autocomplete="off" spellcheck="false" placeholder="coax.example.com" required></label>
<p id="note" role="status"></p>
<button id="go" disabled>Continue to coax</button></form>
<button class="secondary" hidden id="forget">Forget server</button>
<p>Already signed in? Open Coax on your phone on the same Wi-Fi as the TV, or enter the code in <b>Link a TV</b> on the app or web.</p>
<script>
const form = document.querySelector("form"), note = document.querySelector("#note");
const forget = document.querySelector("#forget"), go = document.querySelector("#go");
const address = document.querySelector("#address"), server = form.elements.server, code = form.elements.code;
const scanned = new URLSearchParams(location.search).get("code");
if (/^[0-9]{6}$/.test(scanned)) code.value = scanned;
const incoming = location.hash.slice(1);
history.replaceState(null,"","/");
let target = "";

function manual(message) {
  target = "";
  address.hidden = server.disabled = false;
  note.textContent = message || "Use your remote HTTPS address. Sign in on your server if asked.";
  go.disabled = false;
}
function saved(url) {
  target = url;
  address.hidden = server.disabled = true;
  note.textContent = "Continue only if you recognize your server at " + url;
  forget.hidden = false;
  go.disabled = false;
}
forget.onclick = () => {
  try { localStorage.removeItem("server"); } catch {}
  forget.hidden = true;
  manual();
};
form.onsubmit = e => {
  e.preventDefault();
  const typed = server.value.trim();
  try {
    const url = new URL(target || (typed.includes("://") ? typed : "https://" + typed));
    if (url.protocol !== "https:" || url.username || url.password || url.pathname !== "/" ||
        url.search || url.hash || !url.hostname.includes(".") || url.origin === location.origin) throw Error();
    location.assign(url.origin + "/link.html?away=" + code.value);
  } catch {
    manual("Enter a remote HTTPS address without a path, username or password.");
    server.focus();
  }
};
async function load() {
  let handle = incoming;
  try {
    if (!handle) handle = localStorage.getItem("server");
    if (!handle) { manual(); return; }
    const r = await fetch("/resolve", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({handle})});
    if (!r.ok) throw Error();
    const {url} = await r.json();
    if (!incoming) { saved(url); return; }
    address.hidden = server.disabled = go.hidden = true;
    note.textContent = "Remember this server only if you recognize " + url;
    const save = document.createElement("button");
    save.type = "button";
    save.textContent = "Remember this server";
    save.onclick = () => {
      save.remove();
      go.hidden = false;
      try { localStorage.setItem("server",handle); saved(url); }
      catch { manual("Storage unavailable. Enter your server address instead."); }
    };
    go.before(save);
  } catch {
    if (incoming) return manual("The server in this link is unavailable. Enter your server address instead.");
    if (!handle) return manual("Storage unavailable. Enter your server address instead.");
    forget.hidden = false;
    manual("Saved server unavailable. Enter your server address instead.");
  }
}
load();
</script></html>`;
