import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {readFileSync} from "node:fs";
import {createHash, webcrypto} from "node:crypto";
import {test} from "node:test";
import {runInNewContext} from "node:vm";
import worker from "./worker.mjs";

globalThis.crypto ??= webcrypto;

// D1's first(), run() and batch() on the same database, including INSERT/UPDATE RETURNING.
const sqlite = `
import json, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.row_factory = sqlite3.Row
db.create_function("unixepoch", 0, lambda: int(sys.argv[2]))
results = []
with db:
    statements = json.load(sys.stdin)
    if statements and not any("script" in item for item in statements):
        db.execute("BEGIN IMMEDIATE")
    for statement in statements:
        if "script" in statement:
            db.executescript(statement["script"])
            continue
        rows = db.execute(statement["sql"], statement["args"])
        results.append({"results": [dict(row) for row in rows]})
print(json.dumps(results))
`;
function sqliteArgs() {
  return ["-c", sqlite, process.env.TEST_DB, String(Math.floor(Date.now() / 1000))];
}
function execute(statements) {
  return JSON.parse(execFileSync(process.env.PYTHON, sqliteArgs(), {input: JSON.stringify(statements)}));
}
// Unlike the synchronous fixture, this adapter really runs independent SQLite
// connections concurrently. BEGIN IMMEDIATE serializes transactions like D1.
function executeParallel(statements) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.env.PYTHON, sqliteArgs());
    let out = "", err = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", s => out += s);
    child.stderr.on("data", s => err += s);
    child.on("error", reject);
    child.on("close", code => code === 0 ? resolve(JSON.parse(out)) : reject(new Error(err)));
    child.stdin.end(JSON.stringify(statements));
  });
}

const DB = {
  prepare(sql) {
    return {
      sql, args: [],
      bind(...args) { this.args = args; return this; },
      first() { return execute([this])[0].results[0] ?? null; },
      run() { execute([this]); }
    };
  },
  batch: execute
};
const parallelDB = {
  prepare(sql) {
    return {
      sql, args: [],
      bind(...args) { this.args = args; return this; },
      async first() { return (await executeParallel([this]))[0].results[0] ?? null; }
    };
  },
  batch: executeParallel
};
const allow = {limit: () => ({success: true})};
const origin = "https://pair.example";
function post(path, data, env, ip = "192.0.2.10", headers = {}) {
  const body = typeof data === "string" ? data : JSON.stringify(data);
  const h = new Headers({"cf-connecting-ip": ip, "content-type": "application/json",
    "content-length": String(Buffer.byteLength(body))});
  for (const [key, value] of Object.entries(headers)) {
    if (value === null) h.delete(key);
    else h.set(key, value);
  }
  return worker.fetch(new Request(origin + path, {method: "POST", headers: h, body}), {TICKET_POLL_LIMIT: allow, ...env});
}

test("reject invalid requests before rate accounting and separate poll limits", async () => {
  const keys = [], polls = [];
  const env = {
    LIMIT: {limit({key}) { keys.push(key); return {success: keys.length <= 4}; }},
    POLL_LIMIT: {limit({key}) { polls.push(key); return {success: false}; }}
  };
  assert.equal((await worker.fetch(new Request(origin + "/start"), env)).status, 400);
  assert.equal((await post("/unknown", {}, env)).status, 400);
  for (const headers of [{"content-type": "text/plain"}, {"content-length": null}, {"content-length": "bad"}, {"content-length": "2049"}]) {
    assert.equal((await post("/start", {}, env, undefined, headers)).status, 400);
  }
  assert.deepEqual(keys, []);
  assert.equal((await post("/start", "{".padEnd(2048), env)).status, 400);
  assert.equal(keys.length, 1);
  for (const ip of ["2001:db8::1", "2001:0db8:0:0:1:2:3:4", "2001:db8:0:1::1"]) {
    assert.equal((await post("/claim", {}, env, ip)).status, 400);
  }
  assert.equal(keys[1], keys[2]);
  assert.notEqual(keys[2], keys[3]);
  assert.equal((await post("/start", {}, env)).status, 429);
  assert.equal(keys[4], "/start:192.0.2.10");
  assert.equal((await post("/poll", {}, env)).status, 429);
  assert.deepEqual(polls, ["/poll:192.0.2.10"]);
});

test("starts and registrations each share an edge limit across IPv6 subnets", async () => {
  const counts = new Map();
  const budget = max => ({limit({key}) {
    const n = (counts.get(key) ?? 0) + 1;
    counts.set(key, n);
    return {success: n <= max};
  }});
  const env = {LIMIT: budget(10), PREFIX_LIMIT: budget(60)};
  for (const path of ["/start", "/register"]) {
    // Empty bodies reach validation (400) only when the edge admits them.
    const status = async ip => (await post(path, {}, env, ip)).status;
    for (let i = 0; i < 10; i++) {
      assert.equal(await status("2001:db8::1"), 400);
      assert.equal(await status("192.0.2.1"), 400);
    }
    assert.equal(await status("2001:db8::2"), 429);
    for (let i = 1; i <= 50; i++) {
      assert.equal(await status(`2001:db8:0:${i}::1`), 400);
    }
    assert.equal(counts.get(path + ":2001:db8:0:1::/64"), 1);
    assert.equal(await status("2001:0db8:0:a::1"), 429);
    assert.equal(await status("2001:db8:1::1"), 400);
    assert.equal(await status("192.0.2.1"), 429);
    assert.equal(await status("192.0.2.2"), 400);
  }
});

test("start retries code collisions and refuses exhausted attempts or repeated proofs", async t => {
  const random = crypto.getRandomValues.bind(crypto);
  const codes = [1, 1, 2, ...Array(5).fill(1), ...Array(5).fill(3)];
  t.mock.method(crypto, "getRandomValues", bytes => {
    if (bytes.length !== 8) return random(bytes);
    assert.ok(codes.length);
    return bytes.fill(codes.shift());
  });
  const start = proof => post("/start", {version: 2, proof: proof.repeat(64)}, {DB, LIMIT: allow});
  assert.equal((await (await start("1")).json()).code, "11111111");
  assert.equal((await (await start("2")).json()).code, "22222222");
  for (const proof of ["3", "2"]) {
    const response = await start(proof);
    assert.equal(response.status, 409);
    assert.deepEqual(await response.json(), {});
  }
  assert.equal(codes.length, 0);
});

test("one claim and one ready per code, live lease and ticket required for disclosure", async t => {
  let now = Date.now();
  const clock = Date.now;
  t.after(() => { Date.now = clock; });
  Date.now = () => now;
  async function api(path, body, status = 200) {
    if (["/start", "/claim", "/ready", "/redeem"].includes(path)) body = {version: 2, ...body};
    const response = await post(path, body, {DB, LIMIT: allow, POLL_LIMIT: allow});
    assert.equal(response.status, status, path);
    assert.equal(response.headers.get("cache-control"), "no-store");
    const result = await response.json();
    if (status !== 200) assert.deepEqual(result, {});
    return result;
  }
  const key = "a".repeat(64), other = "b".repeat(64), proof = "c".repeat(64);
  const handle = createHash("sha256").update(key).digest("hex");
  const id = "12345678-1234-1234-1234-123456789012", url = "https://coax.example";
  const {code, ticket} = await api("/start", {proof});
  assert.match(code, /^[0-9A-HJKMNP-TV-Z]{8}$/);
  assert.match(ticket, /^[a-f0-9]{64}$/);
  await api("/claim", {key, code}, 410);
  for (const invalid of ["http://coax.example", "https://tv.home.arpa", "https://tv.localdomain"]) {
    await api("/register", {key, id, url: invalid}, 400);
  }
  await api("/register", {key, id, url});
  await api("/register", {key: other, id, url});
  assert.deepEqual(await api("/resolve", {handle}), {url});
  assert.deepEqual(await api("/claim", {key, code}), {proof, remaining: 600});
  await api("/claim", {key, code}, 400);
  await api("/claim", {key: other, code}, 400);
  await api("/ready", {key: other, code, proof}, 400);
  await api("/ready", {key, code, proof: other}, 400);
  assert.deepEqual(await api("/poll", {ticket}), {});
  await api("/ready", {key, code, proof});
  await api("/ready", {key, code, proof}, 400);
  await api("/poll", {ticket: proof}, 410);
  assert.deepEqual(await api("/poll", {ticket}), {id, url});
  const next = await api("/start", {proof: other});
  now += 300000;
  await worker.scheduled(null, {DB});
  await api("/resolve", {handle}, 404);
  await api("/claim", {key, code: next.code}, 410);
  assert.deepEqual(await api("/poll", {ticket}), {});
  now += 1000;
  await api("/register", {key, id, url});
  assert.deepEqual(await api("/poll", {ticket}), {id, url});
  now += 299000;
  await api("/poll", {ticket}, 410);
  await api("/claim", {key, code: next.code}, 400);
  const fresh = await api("/start", {proof: "d".repeat(64)});
  await api("/claim", {key, code: fresh.code});
  await api("/ready", {key, code: fresh.code, proof: "d".repeat(64)});
  const changed = "https://tv.example.xn--p1ai";
  await api("/register", {key, id, url: changed});
  assert.deepEqual(await api("/resolve", {handle}), {url: changed});
  await api("/poll", {ticket: fresh.ticket}, 410);
  const changedId = await api("/start", {proof: "f".repeat(64)});
  await api("/claim", {key, code: changedId.code});
  await api("/ready", {key, code: changedId.code, proof: "f".repeat(64)});
  await api("/register", {key, id: "0".repeat(36), url: changed});
  await api("/poll", {ticket: changedId.ticket}, 410);
  await api("/redeem", {key, proof: "f".repeat(64)}, 410);
  const pending = await api("/start", {proof: "e".repeat(64)});
  await api("/claim", {key, code: pending.code});
  await api("/remove", {key});
  await api("/poll", {ticket: pending.ticket}, 410);
  await api("/resolve", {handle}, 404);
  await api("/poll", {ticket: fresh.ticket}, 410);
});

async function browser({incoming = "", stored = null, available = true, blocked = false} = {}) {
  const page = await worker.fetch(new Request(origin + "/"), {});
  assert.equal(page.headers.get("cache-control"), "no-store");
  assert.equal(page.headers.get("referrer-policy"), "no-referrer");
  const script = (await page.text()).split("<script>")[1].split("</script>")[0];
  const form = {elements: {server: {value: "", focus() {}}, code: {}}};
  const ui = {form, "#forget": {hidden: true}, "#note": {}, "#address": {},
    "#go": {disabled: true, before(button) { ui.save = button; }}};
  const state = {stored, ui, submit() { form.onsubmit({preventDefault() {}}); }};
  await runInNewContext(script, {
    URL, URLSearchParams,
    document: {querySelector: selector => ui[selector], createElement: () => ({remove() {}})},
    location: {origin, search: "?code=0123-4567", hash: "#" + incoming, assign(url) { state.destination = url; }},
    history: {replaceState(_, __, path) { state.path = path; }},
    localStorage: blocked ? {
      getItem() { throw Error("blocked"); },
      setItem() { throw Error("blocked"); }
    } : {
      getItem: () => state.stored,
      setItem(_, value) { state.stored = value; },
      removeItem() { state.stored = null; }
    },
    fetch(path, options) {
      state.request = [path, JSON.parse(options.body)];
      return Response.json({url: "https://tv.example"}, {status: available ? 200 : 404});
    }
  });
  assert.equal(state.path, "/");
  return state;
}

test("an unavailable incoming link never offers to forget an unrelated saved server", async () => {
  const {ui, stored, request} = await browser({incoming: "new", stored: "old", available: false});
  assert.deepEqual(request, ["/resolve", {handle: "new"}]);
  assert.equal(stored, "old");
  assert.equal(ui["#forget"].hidden, true);
  assert.doesNotMatch(ui["#note"].textContent, /saved server/i);
  assert.equal(ui.form.elements.server.disabled, false);
  const saved = await browser({stored: "old", available: false});
  assert.equal(saved.ui["#forget"].hidden, false);
  saved.ui["#forget"].onclick();
  assert.equal(saved.stored, null);
});

test("confirm a new server before replacing storage and navigate only on submit", async () => {
  const state = await browser({incoming: "new", stored: "old"});
  assert.equal(state.stored, "old");
  assert.match(state.ui["#note"].textContent, /https:\/\/tv\.example/);
  state.ui.save.onclick();
  assert.equal(state.stored, "new");
  assert.equal(state.destination, undefined);
  state.submit();
  assert.equal(state.destination, "https://tv.example/link.html?away=01234567");
  const saved = await browser({stored: "new"});
  assert.deepEqual(saved.request, ["/resolve", {handle: "new"}]);
  saved.submit();
  assert.equal(saved.destination, state.destination);
});

test("blocked storage still allows manual entry on load and on save", async () => {
  for (const incoming of ["", "new"]) {
    const state = await browser({incoming, blocked: true});
    const {ui} = state;
    if (incoming) ui.save.onclick();
    assert.match(ui["#note"].textContent, /Storage unavailable/);
    assert.equal(ui["#address"].hidden, false);
    assert.equal(ui.form.elements.server.disabled, false);
    assert.ok(!ui["#go"].hidden);
    assert.equal(ui["#go"].disabled, false);
    ui.form.elements.server.value = "manual.example";
    state.submit();
    assert.equal(state.destination, "https://manual.example/link.html?away=01234567");
  }
});

test("manual entry rejects insecure or ambiguous addresses", async () => {
  const state = await browser();
  const server = state.ui.form.elements.server;
  for (server.value of ["http://tv.example", "https://user@tv.example", "tv.example/path", origin]) {
    state.submit();
    assert.equal(state.destination, undefined);
  }
  server.value = "tv.example";
  state.submit();
  assert.equal(state.destination, "https://tv.example/link.html?away=01234567");
});

test("scheduled cleanup removes only expired codes and registrations", async () => {
  DB.batch([
    DB.prepare("INSERT INTO pairs(code,ticket,proof,expires) VALUES('old','old','old',unixepoch()),('live','live','live',unixepoch()+600)"),
    DB.prepare("INSERT INTO pairs_v2(code,ticket,proof,bucket,expires) VALUES('old','old','old','bucket',unixepoch()),('live','live','live','bucket',unixepoch()+600)"),
    DB.prepare("INSERT INTO servers VALUES('old','id','url',unixepoch()),('live','id','url',unixepoch()+300)")
  ]);
  await worker.scheduled(null, {DB});
  for (const [table, key] of [["pairs", "code"], ["pairs_v2", "code"], ["servers", "handle"]]) {
    const row = DB.prepare("SELECT " + key + " AS value FROM " + table + " WHERE " + key + " IN ('old','live') ORDER BY expires").first();
    assert.deepEqual(row, {value: "live"});
  }
});

test("claim limits follow handles across networks and networks across handles", async t => {
  const clock = Date.now;
  let now = clock() + 1200000;
  t.after(() => { Date.now = clock; });
  Date.now = () => now;
  await worker.scheduled(null, {DB});
  const env = {DB, LIMIT: allow};
  let network = 0;
  const claim = async (key, code, ip = "192.0.2." + ++network) =>
    (await post("/claim", {version: 2, key, code}, env, ip)).status;
  const keys = Array.from({length: 5}, (_, i) => String(i).repeat(64));
  const register = key => post("/register", {key, id: "1".repeat(36), url: "https://coax.example"}, env);
  for (const key of keys) assert.equal((await register(key)).status, 200);
  const random = crypto.getRandomValues.bind(crypto);
  const codes = [1, 2, 3];
  t.mock.method(crypto, "getRandomValues", bytes =>
    bytes.length === 8 ? bytes.fill(codes.shift()) : random(bytes));
  for (const proof of keys.slice(0, 3)) assert.equal((await post("/start", {version: 2, proof}, env)).status, 200);
  assert.equal(await claim(keys[0], "11111111"), 200);
  for (let i = 0; i < 4; i++) assert.equal(await claim(keys[0], "11111111"), 400);
  await post("/remove", {key: keys[0]}, env);
  await register(keys[0]);
  assert.equal(await claim(keys[0], "33333333"), 429);
  // Use different handles and /64s in one /48.
  for (let i = 0; i < 9; i++) {
    assert.equal(await claim(keys[1 + i % 3], "11111111", `2001:db8:0:${i}::1`), 400);
  }
  const statuses = await Promise.all(keys.slice(1, 3).map(key => claim(key, "11111111", "2001:db8::a")));
  assert.deepEqual(statuses.sort(), [400, 429]);
  assert.equal(await claim(keys[4], "22222222", "2001:db8::b"), 429);
  // Same URL and prefix on an independent network can still claim the code.
  assert.equal(await claim(keys[4], "22222222", "2001:db8:1::b"), 200);
  DB.prepare(`WITH RECURSIVE rows(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM rows WHERE i<1500)
    INSERT INTO claim_attempts SELECT 'old'||i,'old','old',unixepoch() FROM rows`).run();
  now += 60000;
  assert.equal(await claim(keys[0], "33333333", "2001:db8::b"), 200);
  await worker.scheduled(null, {DB});
  const bucket = createHash("sha256").update("network:2001:db8:0::/48").digest("hex");
  assert.deepEqual(DB.prepare("SELECT bucket FROM claim_attempts").first(), {bucket});
  assert.deepEqual(DB.prepare("SELECT count(*) AS n FROM claim_attempts").first(), {n: 1});

  for (let i = 0; i < 10; i++) {
    assert.equal(await claim(keys[i % 3], "33333333", "192.0.2.20"), 400);
  }
  assert.equal(await claim(keys[2], "33333333", "192.0.2.20"), 429);
  assert.equal(await claim(keys[2], "33333333", "192.0.2.21"), 400);
});

test("claims count legacy attempts before and after the bucket upgrade", async t => {
  const original = process.env.TEST_DB;
  process.env.TEST_DB = original + ".legacy";
  t.after(() => { process.env.TEST_DB = original; });
  const script = file => execute([{script: readFileSync(new URL(file, import.meta.url), "utf8")}]);
  DB.prepare("CREATE TABLE claim_attempts(id TEXT PRIMARY KEY, handle TEXT, bucket TEXT, expires INTEGER)").run();
  script("schema.sql");
  const env = {DB, LIMIT: allow};
  const key = "a".repeat(64);
  const registration = {key, id: "1".repeat(36), url: "https://coax.example"};
  assert.equal((await post("/register", registration, env)).status, 200);
  for (const id of ["a", "b", "c", "d"]) {
    DB.prepare("INSERT INTO claim_attempts SELECT ?, handle, NULL, unixepoch()+60 FROM servers").bind(id).run();
  }
  const start = async proof => (await post("/start", {version: 2, proof: proof.repeat(64)}, env)).json();
  const claim = async code => (await post("/claim", {version: 2, key, code}, env)).status;
  assert.equal(await claim((await start("1")).code), 200);
  const next = await start("2");
  assert.equal(await claim(next.code), 429);
  script("upgrade-claims.sql");
  assert.equal(await claim(next.code), 429);
  DB.prepare("DELETE FROM claim_attempts WHERE id='a'").run();
  assert.equal(await claim(next.code), 200);
});

test("v2 rejects six digit attempts and legacy ticket even if a ready legacy row exists", async t => {
  const original = process.env.TEST_DB;
  process.env.TEST_DB = original + ".v2";
  t.after(() => { process.env.TEST_DB = original; });
  execute([{script: readFileSync(new URL("schema.sql", import.meta.url), "utf8")}]);
  const env = {DB, LIMIT: allow, POLL_LIMIT: allow, PREFIX_LIMIT: allow};
  const key = "a".repeat(64), proof = "b".repeat(64), ticket = "c".repeat(64);
  const handle = createHash("sha256").update(key).digest("hex");
  DB.prepare("INSERT INTO servers VALUES(?,?,?,unixepoch()+300)").bind(handle, "d".repeat(36), "https://coax.example").run();
  DB.prepare("INSERT INTO pairs VALUES(?,?,?,?,1,unixepoch()+600)").bind("123456", createHash("sha256").update(ticket).digest("hex"), proof, handle).run();
  for (const [path, data] of [
    ["/redeem", {version: 2, key, proof}],
    ["/start", {proof}],
    ["/start", {version: 1, proof}],
    ["/claim", {version: 2, key, code: "123456"}],
    ["/claim", {key, code: "01234567"}],
    ["/ready", {version: 2, key, proof, code: "123456"}],
  ]) assert.equal((await post(path, data, env)).status, path === "/redeem" ? 410 : 400);
  assert.equal((await post("/poll", {ticket}, env)).status, 410);
});

test("allocation and registration budgets are atomic across networks; renewals and issued tickets survive limits", async t => {
  const original = process.env.TEST_DB;
  process.env.TEST_DB = original + ".capacity";
  t.after(() => { process.env.TEST_DB = original; });
  execute([{script: readFileSync(new URL("schema.sql", import.meta.url), "utf8")}]);
  const env = {DB: parallelDB, LIMIT: allow, POLL_LIMIT: allow, PREFIX_LIMIT: allow,
    MAX_NETWORK_PAIRS: "2", MAX_ACTIVE_PAIRS: "3", MAX_NETWORK_SERVERS: "2", MAX_ACTIVE_SERVERS: "3",
    MAX_CLAIMS_PER_MINUTE: "2"};
  const start = (i, ip) => post("/start", {version: 2, proof: String(i).repeat(64)}, env, ip);
  const register = (i, ip, url = "https://coax.example") =>
    post("/register", {key: String(i).repeat(64), id: String(i).repeat(36), url}, env, ip);
  const a = await start(1, "2001:db8::1");
  assert.equal(a.status, 200);
  const {ticket, code} = await a.json();
  const across = await Promise.all([start(2, "2001:db8:0:2::1"), start(3, "2001:db8:0:3::1")]);
  assert.deepEqual(across.map(r => r.status).sort(), [200, 429]);
  assert.equal((await start(4, "192.0.2.1")).status, 200);
  const limited = await start(5, "192.0.2.2");
  assert.equal(limited.status, 429);
  assert.equal(limited.headers.get("retry-after"), "60");
  assert.equal((await register(1, "2001:db8::1")).status, 200);
  const servers = await Promise.all([register(2, "2001:db8:0:2::1"), register(3, "2001:db8:0:3::1")]);
  assert.deepEqual(servers.map(r => r.status).sort(), [200, 429]);
  assert.equal((await register(4, "192.0.2.1")).status, 200);
  assert.equal((await register(5, "192.0.2.2")).status, 429);
  assert.equal((await register(1, "192.0.2.2")).status, 200);
  const claim = (key, code, ip) => post("/claim", {version: 2, key: String(key).repeat(64), code}, env, ip);
  assert.equal((await claim(4, "00000000", "192.0.2.8")).status, 400);
  const claims = await Promise.all([claim(1, "00000000", "192.0.2.9"), claim(4, "00000000", "192.0.2.10")]);
  assert.deepEqual(claims.map(r => r.status).sort(), [400, 429]);
  assert.equal((await claim(1, code, "192.0.2.11")).status, 429);
  assert.deepEqual(await (await post("/poll", {ticket}, env)).json(), {});
  // The admitted claim budget exhausted, but the unclaimed code remains usable after the window.
  DB.prepare("UPDATE claim_attempts SET expires=unixepoch()").run();
  assert.equal((await claim(1, code, "192.0.2.11")).status, 200);
});

test("ticket-only cancellation and final redemption race atomically; tombstones survive until expiry", async t => {
  const original = process.env.TEST_DB;
  process.env.TEST_DB = original + ".cancel";
  t.after(() => { process.env.TEST_DB = original; });
  execute([{script: readFileSync(new URL("schema.sql", import.meta.url), "utf8")}]);
  const env = {DB: parallelDB, LIMIT: allow, POLL_LIMIT: allow};
  const key = "a".repeat(64), proof = "b".repeat(64);
  const req = (path, data) => post(path, data, env);
  assert.equal((await req("/register", {key, id: "1".repeat(36), url: "https://coax.example"})).status, 200);
  const {code,ticket} = await (await req("/start", {version: 2, proof})).json();
  assert.equal((await req("/cancel", {code})).status, 400);
  assert.equal((await req("/cancel", {ticket: proof})).status, 410);
  DB.prepare("UPDATE pairs_v2 SET expires=unixepoch()+5 WHERE code=?").bind(code).run();
  const claim = await req("/claim", {version: 2, key, code});
  assert.equal(claim.status, 200);
  const grant = await claim.json();
  assert.equal(grant.proof, proof);
  assert.ok(grant.remaining > 0 && grant.remaining <= 5);
  assert.equal((await req("/ready", {version: 2, key, code, proof})).status, 200);
  const winners = await Promise.all([req("/cancel", {ticket}), req("/redeem", {version: 2, key, proof})]);
  assert.deepEqual(winners.map(r => r.status).sort(), [200, 410]);
  assert.equal((await req("/redeem", {version: 2, key, proof})).status, 410);
  assert.equal((await req("/poll", {ticket})).status, 410);
  assert.equal((await req("/start", {version: 2, proof})).status, 409);
  assert.ok(DB.prepare("SELECT code FROM pairs_v2 WHERE code=?").bind(code).first());
  // A cancelled claimed code cannot become ready.
  const nextProof = "c".repeat(64);
  const next = await (await req("/start", {version: 2, proof: nextProof})).json();
  assert.equal((await req("/claim", {version: 2, key, code: next.code})).status, 200);
  assert.equal((await req("/cancel", {ticket: next.ticket})).status, 200);
  assert.equal((await req("/ready", {version: 2, key, code: next.code, proof: nextProof})).status, 400);
  assert.equal((await req("/redeem", {version: 2, key, proof: nextProof})).status, 410);
});

test("missing or malformed Cloudflare network metadata is rejected before accounting", async () => {
  let calls = 0;
  const env = {LIMIT: {limit() { calls++; return {success: true}; }}};
  for (const ip of ["", "unknown", "999.1.1.1", "2001::db8::1", "2001::bad%eth0"]) {
    assert.equal((await post("/claim", {}, env, ip)).status, 400);
  }
  assert.equal((await post("/start", {}, env, undefined, {"cf-connecting-ip": null})).status, 400);
  assert.equal(calls, 0);
});

test("a busy ticket does not exhaust another ticket's own polling budget", async () => {
  const hits = new Map();
  const seen = [];
  const env = {DB, LIMIT: allow, POLL_LIMIT: allow, TICKET_POLL_LIMIT: {limit({key}) {
    seen.push(key);
    const n = (hits.get(key) ?? 0) + 1;
    hits.set(key, n);
    return {success: n <= 1};
  }}};
  const poll = ticket => post("/poll", {ticket}, env);
  const a = "a".repeat(64), b = "b".repeat(64);
  assert.equal((await poll(a)).status, 410);
  const repeat = await poll(a);
  assert.equal(repeat.status, 429);
  assert.equal(repeat.headers.get("retry-after"), "60");
  assert.equal((await poll(b)).status, 410);
  assert.equal(seen[0], seen[1]);
  assert.notEqual(seen[0], seen[2]);
  assert.ok(seen.every(key => !key.includes(a) && !key.includes(b)));
});


test("parallel claims cannot transfer one code; a failed transaction preserves the claim budget", async t => {
  const original = process.env.TEST_DB;
  process.env.TEST_DB = original + ".claim-race";
  t.after(() => { process.env.TEST_DB = original; });
  execute([{script: readFileSync(new URL("schema.sql", import.meta.url), "utf8")}]);
  const env = {DB: parallelDB, LIMIT: allow, POLL_LIMIT: allow};
  const a = "a".repeat(64), b = "b".repeat(64), proof = "c".repeat(64);
  for (const key of [a,b]) {
    assert.equal((await post("/register", {key,id: "1".repeat(36),url: "https://coax.example"}, env)).status, 200);
  }
  const {code} = await (await post("/start", {proof,version: 2}, env)).json();
  const claim = key => post("/claim", {key,code,version: 2}, env);
  // Simulate a failed DB statement midway through the claim batch.
  execute([{script: "CREATE TRIGGER claim_failure BEFORE UPDATE ON pairs_v2 BEGIN SELECT RAISE(ABORT, 'test failure'); END;"}]);
  await assert.rejects(claim(a), /test failure/);
  assert.deepEqual(DB.prepare("SELECT count(*) AS n FROM claim_attempts").first(), {n: 0});
  assert.deepEqual(DB.prepare("SELECT handle FROM pairs_v2 WHERE code=?").bind(code).first(), {handle: null});
  DB.prepare("DROP TRIGGER claim_failure").run();
  const claims = await Promise.all([claim(a), claim(b)]);
  assert.deepEqual(claims.map(r => r.status).sort(), [200,400]);
  const winner = claims[0].status === 200 ? a : b;
  const loser = winner === a ? b : a;
  assert.equal((await post("/ready", {key:loser,code,proof,version:2}, env)).status, 400);
  assert.equal((await post("/ready", {key:winner,code,proof,version:2}, env)).status, 200);
  const redemptions = await Promise.all([post("/redeem",{key:winner,proof,version:2},env),post("/redeem",{key:winner,proof,version:2},env)]);
  assert.deepEqual(redemptions.map(r => r.status).sort(), [200,410]);
});
