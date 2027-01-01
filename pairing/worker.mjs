// Public codes never resolve to addresses. Only the TV holds the poll ticket
// and only that TV knows the preimage that redeems an approval at coax.
const hex = bytes => Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
const digest = async value => hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)));
const valid = s => typeof s === "string" && /^[a-f0-9]{64}$/.test(s);
const reply = (body = {}, status = 200) => Response.json(body, {status, headers: {
  "Cache-Control": "no-store", ...(status === 429 ? {"Retry-After": "60"} : {})
}});
const invalid = () => reply({}, 400);
const limited = () => reply({}, 429);
const expired = () => reply({}, 410);
const alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
const v2 = b => b.version === 2;
const validCode = code => typeof code === "string" && /^[0-9A-HJKMNP-TV-Z]{8}$/.test(code);

// Operator ceilings. Explicit zero disables new admissions, not renewals or
// completion of issued sessions. Invalid configuration fails closed.
function ceiling(env, name, fallback) {
  const value = env[name] ?? fallback;
  const n = Number(value);
  return /^\d+$/.test(String(value)) && Number.isSafeInteger(n) ? n : 0;
}

function origin(url) {
  try {
    const u = new URL(url);
    return u.protocol === "https:" && u.origin === url && /^[a-z0-9.-]+\.(?:[a-z]{2,}|xn--[a-z0-9-]{1,59})$/.test(u.hostname)
      && !/\.(local|internal|lan|home|home\.arpa|localdomain|localhost)$/.test(u.hostname);
  } catch { return false; }
}

// Only use Cloudflare's connecting IP, not a client-supplied forwarded header.
// Reject missing/malformed values; canonicalize IPv4-mapped IPv6 as IPv4.
function clientNetwork(ip, bits) {
  if (typeof ip !== "string") return null;
  const ipv4 = /^(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2})){3}$/;
  if (!ip.includes(":")) return ipv4.test(ip) && ip.split(".").every(n => Number(n) <= 255) ? ip : null;
  if (!/^[0-9a-fA-F:.]+$/.test(ip)) return null;
  try {
    const [left, right] = new URL("http://[" + ip + "]").hostname.slice(1, -1).split("::");
    const start = left ? left.split(":") : [];
    const end = right ? right.split(":") : [];
    const words = [...start, ...Array(8 - start.length - end.length).fill("0"), ...end].map(n => parseInt(n, 16));
    if (words.slice(0, 5).every(n => n === 0) && words[5] === 65535) {
      return [words[6] >> 8, words[6] & 255, words[7] >> 8, words[7] & 255].join(".");
    }
    return words.slice(0, bits / 16).map(word => word.toString(16)).join(":") + "::/" + bits;
  } catch { return null; }
}

async function api(path, b, env, network) {
  const db = env.DB;
  const query = (sql, ...args) => db.prepare(sql).bind(...args);
  if (path === "/start" && v2(b) && valid(b.proof)) {
    const ticket = hex(crypto.getRandomValues(new Uint8Array(32)));
    const hash = await digest(ticket);
    const bucket = await digest("network:" + network);
    const each = ceiling(env, "MAX_NETWORK_PAIRS", 30);
    const total = ceiling(env, "MAX_ACTIVE_PAIRS", 10000);
    const capacity = `(SELECT count(*) FROM pairs_v2 WHERE expires>unixepoch() AND bucket=?) < ?
                  AND (SELECT count(*) FROM pairs_v2 WHERE expires>unixepoch()) < ?`;
    for (let i = 0; i < 5; i++) {
      // 32 symbols: the low 5 bits of each uniform random byte are unbiased.
      const code = Array.from(crypto.getRandomValues(new Uint8Array(8)), n => alphabet[n & 31]).join("");
      const [admission, created] = await db.batch([
        query("SELECT " + capacity + " AS allowed", bucket, each, total),
        query("INSERT OR IGNORE INTO pairs_v2(code,ticket,proof,bucket,expires) SELECT ?,?,?,?,unixepoch()+600 WHERE "
          + capacity + " RETURNING code", code, hash, b.proof, bucket, bucket, each, total)
      ]);
      // At a one-second expiry boundary the insert can see newly opened
      // capacity. Never discard a successfully issued ticket.
      if (created.results.length) return reply({code, ticket});
      if (!admission.results[0].allowed) return limited();
    }
    return reply({}, 409);
  }
  if (path === "/poll" && valid(b.ticket)) {
    const hash = await digest(b.ticket);
    if (!(await env.TICKET_POLL_LIMIT.limit({key: hash})).success) return limited();
    const row = await query(`SELECT p.ready,s.id,s.url FROM pairs_v2 p
      LEFT JOIN servers s ON p.handle=s.handle AND s.expires>unixepoch()
      WHERE ticket=? AND p.expires>unixepoch() AND p.ready>=0`, hash).first();
    if (!row) return expired();
    return reply(row.ready && row.url ? {id: row.id, url: row.url} : {});
  }
  if (path === "/cancel" && valid(b.ticket)) {
    // A cancellation and final redemption are competing conditional writes.
    const row = await query(`UPDATE pairs_v2 SET ready=-1,handle=NULL
      WHERE ticket=? AND expires>unixepoch() AND ready>=0 RETURNING code`, await digest(b.ticket)).first();
    return row ? reply() : expired();
  }
  if (path === "/resolve" && valid(b.handle)) {
    const row = await query("SELECT url FROM servers WHERE handle=? AND expires>unixepoch()", b.handle).first();
    return row ? reply(row) : reply({}, 404);
  }
  if (!valid(b.key)) return invalid();
  const handle = await digest(b.key);
  if (path === "/register" && origin(b.url) && typeof b.id === "string" && /^[a-f0-9-]{36}$/.test(b.id)) {
    const bucket = await digest("network:" + network);
    // Existing handles may renew even if ceilings are reached. Preserve the
    // original bucket until removal/cleanup. Address OR ID changes retire pairs.
    const [, registration] = await db.batch([
      query(`UPDATE pairs_v2 SET ready=-1,handle=NULL WHERE handle=?
        AND NOT EXISTS (SELECT 1 FROM servers WHERE handle=? AND url=? AND id=?)`, handle, handle, b.url, b.id),
      query(`INSERT INTO servers(handle,id,url,expires)
        SELECT ?,?,?,unixepoch()+300 WHERE EXISTS (SELECT 1 FROM servers WHERE handle=?)
          OR ((SELECT count(*) FROM servers) < ?
            AND (SELECT count(*) FROM server_networks WHERE bucket=?) < ?)
        ON CONFLICT(handle) DO UPDATE SET id=excluded.id,url=excluded.url,expires=excluded.expires RETURNING handle`,
        handle, b.id, b.url, handle, ceiling(env, "MAX_ACTIVE_SERVERS", 20000),
        bucket, ceiling(env, "MAX_NETWORK_SERVERS", 100)),
      query(`INSERT OR IGNORE INTO server_networks(handle,bucket)
        SELECT ?,? WHERE EXISTS (SELECT 1 FROM servers WHERE handle=?)`, handle, bucket, handle)
    ]);
    return registration.results.length ? reply() : limited();
  }
  if (path === "/remove") {
    await db.batch([
      query("UPDATE pairs_v2 SET ready=-1,handle=NULL WHERE handle=?", handle),
      query("DELETE FROM servers WHERE handle=?", handle),
      query("DELETE FROM server_networks WHERE handle=?", handle)
    ]);
    return reply();
  }
  if (path === "/redeem" && v2(b) && valid(b.proof)) {
    // The Coax server calls this before issuing a token, so a TV that already
    // received the origin still cannot redeem a cancelled directory attempt.
    const row = await query(`UPDATE pairs_v2 SET ready=-1,handle=NULL
      WHERE handle=? AND proof=? AND expires>unixepoch() AND ready=1
        AND EXISTS (SELECT 1 FROM servers WHERE handle=? AND expires>unixepoch())
      RETURNING code`, handle, b.proof, handle).first();
    return row ? reply() : expired();
  }
  if (!v2(b) || !validCode(b.code)) return invalid();
  if (path === "/claim") {
    // D1 runs a batch as one transaction. Only an admitted attempt checks
    // the code. Its unique id gates consumption even across simultaneous claims.
    const attempt = crypto.randomUUID();
    const bucket = await digest("network:" + network);
    const [lease, admission, claim] = await db.batch([
      query("SELECT 1 FROM servers WHERE handle=? AND expires>unixepoch()", handle),
      query(`INSERT INTO claim_attempts(id,handle,bucket,expires)
        SELECT ?, ?, ?, unixepoch()+60
        WHERE EXISTS (SELECT 1 FROM servers WHERE handle=? AND expires>unixepoch())
          AND (SELECT count(*) FROM claim_attempts WHERE handle=? AND expires>unixepoch()) < 5
          AND (SELECT count(*) FROM claim_attempts WHERE bucket=? AND expires>unixepoch()) < 10
          AND (SELECT count(*) FROM claim_attempts WHERE expires>unixepoch()) < ?
        RETURNING id`, attempt, handle, bucket, handle, handle, bucket, ceiling(env, "MAX_CLAIMS_PER_MINUTE", 1000)),
      query(`UPDATE pairs_v2 SET handle=?
        WHERE code=(SELECT ? FROM claim_attempts WHERE id=?)
          AND handle IS NULL AND ready=0 AND expires>unixepoch()
        RETURNING proof, expires-unixepoch() AS remaining`, handle, b.code, attempt)
    ]);
    if (!admission.results.length) return lease.results.length ? limited() : expired();
    return claim.results.length ? reply(claim.results[0]) : invalid();
  }
  if (path === "/ready" && valid(b.proof)) {
    const row = await query(`UPDATE pairs_v2 SET ready=1 WHERE code=? AND handle=? AND proof=?
      AND expires>unixepoch() AND ready=0
      AND EXISTS (SELECT 1 FROM servers WHERE handle=? AND expires>unixepoch()) RETURNING code`,
      b.code, handle, b.proof, handle).first();
    return row ? reply() : invalid();
  }
  return invalid();
}

export default {
  async scheduled(_, env) {
    // Keep the old address for renewal checks while a claimed ticket is live.
    // Legacy pairs cannot be polled or claimed by this Worker.
    await env.DB.batch([
      env.DB.prepare("DELETE FROM claim_attempts WHERE expires<=unixepoch()"),
      env.DB.prepare("DELETE FROM pairs WHERE expires<=unixepoch()"),
      env.DB.prepare("DELETE FROM pairs_v2 WHERE expires<=unixepoch()"),
      env.DB.prepare("DELETE FROM servers WHERE expires<=unixepoch() AND NOT EXISTS (SELECT 1 FROM pairs_v2 WHERE pairs_v2.handle=servers.handle)"),
      env.DB.prepare("DELETE FROM server_networks WHERE NOT EXISTS (SELECT 1 FROM servers WHERE servers.handle=server_networks.handle)")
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
    if (!["/poll", "/cancel", "/start", "/resolve", "/register", "/remove", "/claim", "/ready", "/redeem"].includes(u.pathname)) return invalid();
    const ip = req.headers.get("cf-connecting-ip");
    const edge = clientNetwork(ip, 64), network = clientNetwork(ip, 48);
    if (!edge || !network) return invalid();
    const limiter = u.pathname === "/poll" ? env.POLL_LIMIT : env.LIMIT;
    if (!(await limiter.limit({key: u.pathname + ":" + edge})).success) return limited();
    // Keep the /64 limit and cap allocations across rotating subnets too.
    if ((u.pathname === "/start" || u.pathname === "/register") && network.includes(":")) {
      if (!(await env.PREFIX_LIMIT.limit({key: u.pathname + ":" + network})).success) return limited();
    }
    const b = await req.json().catch(() => null);
    return b && typeof b === "object" && !Array.isArray(b) ? api(u.pathname, b, env, network) : invalid();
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
<form method="post"><label>Code on your TV<input name="code" inputmode="text" autocapitalize="characters" spellcheck="false" maxlength="9" placeholder="1234-5678" autocomplete="one-time-code" required></label>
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
function normalized(value) {
  const text = String(value || "").toUpperCase();
  return /^[0-9A-HJKMNP-TV-Z]{4}[- ]?[0-9A-HJKMNP-TV-Z]{4}$/.test(text) ? text.replace(/[- ]/, "") : "";
}
if (normalized(scanned)) code.value = normalized(scanned);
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
  const entered = normalized(code.value);
  if (!entered) {
    note.textContent = "Enter the eight-character code shown on your TV.";
    return;
  }
  const typed = server.value.trim();
  try {
    const url = new URL(target || (typed.includes("://") ? typed : "https://" + typed));
    if (url.protocol !== "https:" || url.username || url.password || url.pathname !== "/" ||
        url.search || url.hash || !url.hostname.includes(".") || url.origin === location.origin) throw Error();
    location.assign(url.origin + "/link.html?away=" + entered);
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
