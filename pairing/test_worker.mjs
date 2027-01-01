import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {readFileSync} from "node:fs";
import {createHash, webcrypto} from "node:crypto";
import {test} from "node:test";
import {runInNewContext} from "node:vm";
import worker from "./worker.mjs";

globalThis.crypto ??= webcrypto;

// D1's first(), run() and batch() on the same database, including INSERT/UPDATE RETURNING.
function execute(statements) {
  return JSON.parse(execFileSync(process.env.PYTHON, ["-c", `
import json, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.row_factory = sqlite3.Row
db.create_function("unixepoch", 0, lambda: int(sys.argv[2]))
results = []
with db:
    for statement in json.load(sys.stdin):
        if "script" in statement:
            db.executescript(statement["script"])
            continue
        rows = db.execute(statement["sql"], statement["args"])
        results.append({"results": [dict(row) for row in rows]})
print(json.dumps(results))
`, process.env.TEST_DB, String(Math.floor(Date.now() / 1000))], {input: JSON.stringify(statements)}));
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
  return worker.fetch(new Request(origin + path, {method: "POST", headers: h, body}), env);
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
  const codes = [123, 123, 456, ...Array(5).fill(123), ...Array(5).fill(789)];
  t.mock.method(crypto, "getRandomValues", bytes => {
    if (!(bytes instanceof Uint32Array)) return random(bytes);
    assert.ok(codes.length);
    return bytes.fill(codes.shift());
  });
  const start = proof => post("/start", {proof: proof.repeat(64)}, {DB, LIMIT: allow});
  assert.equal((await (await start("1")).json()).code, "000123");
  assert.equal((await (await start("2")).json()).code, "000456");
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
  assert.match(code, /^\d{6}$/);
  assert.match(ticket, /^[a-f0-9]{64}$/);
  await api("/claim", {key, code}, 410);
  for (const invalid of ["http://coax.example", "https://tv.home.arpa", "https://tv.localdomain"]) {
    await api("/register", {key, id, url: invalid}, 400);
  }
  await api("/register", {key, id, url});
  await api("/register", {key: other, id, url});
  assert.deepEqual(await api("/resolve", {handle}), {url});
  assert.deepEqual(await api("/claim", {key, code}), {proof});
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
  const pending = await api("/start", {proof});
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
    location: {origin, search: "?code=012345", hash: "#" + incoming, assign(url) { state.destination = url; }},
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
  assert.equal(state.destination, "https://tv.example/link.html?away=012345");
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
    assert.equal(state.destination, "https://manual.example/link.html?away=012345");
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
  assert.equal(state.destination, "https://tv.example/link.html?away=012345");
});

test("scheduled cleanup removes only expired codes and registrations", async () => {
  DB.batch([
    DB.prepare("INSERT INTO pairs(code,ticket,proof,expires) VALUES('old','old','old',unixepoch()),('live','live','live',unixepoch()+600)"),
    DB.prepare("INSERT INTO servers VALUES('old','id','url',unixepoch()),('live','id','url',unixepoch()+300)")
  ]);
  await worker.scheduled(null, {DB});
  for (const [table, key] of [["pairs", "code"], ["servers", "handle"]]) {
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
    (await post("/claim", {key, code}, env, ip)).status;
  const keys = Array.from({length: 5}, (_, i) => String(i).repeat(64));
  const register = key => post("/register", {key, id: "1".repeat(36), url: "https://coax.example"}, env);
  for (const key of keys) assert.equal((await register(key)).status, 200);
  const random = crypto.getRandomValues.bind(crypto);
  const codes = [123456, 123457, 223458];
  t.mock.method(crypto, "getRandomValues", bytes =>
    bytes instanceof Uint32Array ? bytes.fill(codes.shift()) : random(bytes));
  for (const proof of keys.slice(0, 3)) assert.equal((await post("/start", {proof}, env)).status, 200);
  assert.equal(await claim(keys[0], "123456"), 200);
  for (let i = 0; i < 4; i++) assert.equal(await claim(keys[0], "123456"), 400);
  await post("/remove", {key: keys[0]}, env);
  await register(keys[0]);
  assert.equal(await claim(keys[0], "223458"), 429);
  // Use different handles and /64s in one /48.
  for (let i = 0; i < 9; i++) {
    assert.equal(await claim(keys[1 + i % 3], "123456", `2001:db8:0:${i}::1`), 400);
  }
  const statuses = await Promise.all(keys.slice(1, 3).map(key => claim(key, "123456", "2001:db8::a")));
  assert.deepEqual(statuses.sort(), [400, 429]);
  assert.equal(await claim(keys[4], "123457", "2001:db8::b"), 429);
  // Same URL and prefix on an independent network can still claim the code.
  assert.equal(await claim(keys[4], "123457", "2001:db8:1::b"), 200);
  DB.prepare(`WITH RECURSIVE rows(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM rows WHERE i<1500)
    INSERT INTO claim_attempts SELECT 'old'||i,'old','old',unixepoch() FROM rows`).run();
  now += 60000;
  assert.equal(await claim(keys[0], "223458", "2001:db8::b"), 200);
  await worker.scheduled(null, {DB});
  const bucket = createHash("sha256").update("network:2001:db8:0::/48").digest("hex");
  assert.deepEqual(DB.prepare("SELECT bucket FROM claim_attempts").first(), {bucket});
  assert.deepEqual(DB.prepare("SELECT count(*) AS n FROM claim_attempts").first(), {n: 1});

  for (let i = 0; i < 10; i++) {
    assert.equal(await claim(keys[i % 3], "223458", "192.0.2.20"), 400);
  }
  assert.equal(await claim(keys[2], "223458", "192.0.2.20"), 429);
  assert.equal(await claim(keys[2], "223458", "192.0.2.21"), 400);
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
  const start = async proof => (await post("/start", {proof: proof.repeat(64)}, env)).json();
  const claim = async code => (await post("/claim", {key, code}, env)).status;
  assert.equal(await claim((await start("1")).code), 200);
  const next = await start("2");
  assert.equal(await claim(next.code), 429);
  script("upgrade-claims.sql");
  assert.equal(await claim(next.code), 429);
  DB.prepare("DELETE FROM claim_attempts WHERE id='a'").run();
  assert.equal(await claim(next.code), 200);
});
