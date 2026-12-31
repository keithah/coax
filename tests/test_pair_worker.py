"""Check the Worker HTTP boundary without a Cloudflare account. pairing/test_flow.py exercises D1 locally."""
import shutil
import subprocess
import unittest
from pathlib import Path

NODE = shutil.which("node")


@unittest.skipUnless(NODE, "node is not installed")
class PairWorkerTests(unittest.TestCase):
    def test_public_requests_and_rate_limits(self):
        subprocess.run([NODE, "--input-type=module", "-e", """
import assert from "node:assert/strict";
import worker from "./worker.mjs";
const keys = [];
const env = { LIMIT: { limit({key}) { keys.push(key); return {success: keys.length < 4}; } } };
async function request(ip, path, body) {
  const data = JSON.stringify(body);
  const headers = {"cf-connecting-ip": ip, "content-type": "application/json", "content-length": String(data.length)};
  return worker.fetch(new Request("https://pair.example/" + path, {method: "POST", headers, body: data}), env);
}
const page = await worker.fetch(new Request("https://pair.example/"), env);
assert.equal(page.headers.get("cache-control"), "no-store");
assert.equal((await request("2001:db8::1", "claim", {code: "123456"})).status, 400);
assert.equal((await request("2001:0db8:0:0:1:2:3:4", "claim", {})).status, 400);
assert.equal(keys[0], keys[1]);
assert.equal((await request("2001:db8:1::1", "claim", {})).status, 400);
assert.notEqual(keys[1], keys[2]);
assert.equal((await request("192.0.2.10", "start", {})).status, 429);
assert.equal(keys[3], "/start:192.0.2.10");
"""], cwd=Path(__file__).resolve().parents[1] / "pairing", check=True, timeout=15)
