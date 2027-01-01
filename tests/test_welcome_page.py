"""The welcome page, run in Node on its own source against a fake fetch and a small fake DOM (skipped without Node)."""
import json
import re
import subprocess
import unittest

from tests.test_lineupview_page import NODE, plain, read

# The page's elements are those welcome.html names, each hidden or not as the markup has it.
FAKE = r"""
let confirmDialog = async () => true;
const els = {}, sent = [], copied = [];
const el = (id) => (els[id] ||= { id, hidden: HIDDEN.includes(id), value: "", textContent: "", href: "",
  disabled: false, listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; }, focus() {}, select() {} });
globalThis.document = { getElementById: el };
let went = null;
globalThis.location = { origin: "http://opened.here", replace: (url) => { went = url; } };
const copyText = (text) => copied.push(text);
globalThis.fetch = async (url, opt = {}) => {
  sent.push([String(url), opt.method || "GET", opt.body ? JSON.parse(opt.body) : null]);
  const [status, body] = ANSWERS[String(url)];
  return { ok: status < 300, status, json: async () => body };
};
const settle = () => new Promise((ok) => setTimeout(ok, 20));
const click = async (id) => { await el(id).listeners.click({}); await settle(); };
const submit = async () => { await el("tvCode").listeners.submit({ preventDefault() {} }); await settle(); };
const shown = () => ["welcome", "watchHere", "apple", "android", "kodi", "iptv", "tvCode"].filter((id) => !el(id).hidden);
"""

PAIRING = {"expected_user": "Mia", "expected_profile": "Family", "expected_profile_id": "p_1"}
WELCOME = {"pairing": PAIRING, "name": "Mia", "web_player": False, "xtream_user": "Mia"}
NONE = {"APPLE_APP_URL": "", "ANDROID_APP_URL": "", "KODI_ADDON_URL": ""}
# Ids that start hidden in welcome.html; test_the_markup_hides_what_the_fake_says keeps the two alike.
HIDDEN = ["welcome", "welcomeError", "watchHere", "apple", "android", "kodi", "codeError", "codeDone", "appOut"]


@unittest.skipUnless(NODE, "node is not installed")
class WelcomePageTests(unittest.TestCase):
    def run_js(self, body, links=NONE, welcome=(200, WELCOME), approve=(200, {"device_name": "Den TV", "user": "Mia"})):
        answers = {"/api/welcome": welcome, "/client/v1/link/approve": approve,
                   "/client/v1/me/app-password": [200, {"password": "s3cr3t-app-pass"}]}
        consts = "".join("const %s = %s;\n" % (k, json.dumps(v)) for k, v in links.items())
        script = "const ANSWERS = %s, HIDDEN = %s;\n%s%s\n%s\n(async () => { await settle(); %s })();" % (
            json.dumps(answers), json.dumps(HIDDEN), consts, FAKE, plain(read("pairing.js")) + plain(read("welcome.js")), body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    def test_no_apps_shows_only_iptv_and_the_code_box(self):
        got = self.run_js("""await click("copyBtn");
console.log(JSON.stringify([shown(), el("address").textContent, el("xtreamUser").textContent, copied, went]));""")
        self.assertEqual(got, [["welcome", "iptv", "tvCode"], "http://opened.here", "Mia",
                               ["http://opened.here"], None])

    def test_each_section_follows_its_rule(self):
        got = self.run_js('console.log(JSON.stringify([shown(), el("appleLink").href]));',
                          links=dict(NONE, APPLE_APP_URL="https://testflight.apple.com/join/HgF397SK"))
        self.assertEqual(got, [["welcome", "apple", "iptv", "tvCode"], "https://testflight.apple.com/join/HgF397SK"])
        got = self.run_js('console.log(JSON.stringify([shown(), el("androidLink").href, el("kodiLink").href]));',
                          links=dict(NONE, ANDROID_APP_URL="https://a.example/x.apk", KODI_ADDON_URL="https://k.example/"),
                          welcome=(200, dict(WELCOME, web_player=True)))
        self.assertEqual(got, [["welcome", "watchHere", "android", "kodi", "iptv", "tvCode"],
                               "https://a.example/x.apk", "https://k.example/"])

    def test_the_code_box_links_to_ones_own_account(self):
        got = self.run_js("""el("code").value = "ab cd23"; await submit();
console.log(JSON.stringify([sent.at(-1), el("codeDone").textContent, el("code").value]));""")
        self.assertEqual(got, [["/client/v1/link/approve", "POST", {"user_code": "ab cd23", "own": True}],
                               "Den TV is linked to Mia. It starts in a few seconds.", ""])

    def test_cancelling_the_away_warning_never_submits(self):
        got = self.run_js("""let warning;
confirmDialog = async ({ message, focusCancel }) => { warning = focusCancel && message; return false; };
el("code").value = "0A23B45C"; await submit();
console.log(JSON.stringify([warning, sent.length, el("codeBtn").disabled]));""")
        self.assertIn("Never approve", got[0])
        self.assertEqual(got[1:], [1, False])

    def test_away_code_asks_for_viewer_and_shows_the_approved_address(self):
        got = self.run_js("""el("code").value = "0A23 B45C"; await submit();
console.log(JSON.stringify([sent.at(-1)[2], el("codeDone").textContent]));""",
                          approve=(200, {"away": True, "device_name": "Remote TV abc123", "away_url": "https://tv.example.org"}))
        self.assertEqual(got, [{"user_code": "0A23 B45C", "own": True, "role": "viewer", **PAIRING},
                               "Approved Remote TV abc123. Choose Connect only if the TV shows https://tv.example.org."])

    def test_a_wrong_code_says_why(self):
        got = self.run_js("""await submit(); console.log(JSON.stringify([el("codeError").textContent,
el("codeError").hidden, el("codeBtn").disabled]));""", approve=(403, {"error": "That code is wrong or has expired."}))
        self.assertEqual(got, ["That code is wrong or has expired.", False, False])

    def test_the_app_password_shows_once(self):
        got = self.run_js("""const before = [el("appOut").hidden, el("appPassword").textContent];
await click("appBtn");
console.log(JSON.stringify([before, el("appOut").hidden, el("appPassword").textContent, el("appBtn").hidden,
sent.filter((s) => s[0].endsWith("app-password"))]));""")
        self.assertEqual(got, [[True, ""], False, "s3cr3t-app-pass", True,
                               [["/client/v1/me/app-password", "POST", None]]])

    def test_signed_out_goes_to_the_sign_in_page(self):
        got = self.run_js("console.log(JSON.stringify([went, shown(), el('welcomeError').textContent]));",
                          welcome=(401, {"error": "Sign in first."}))
        self.assertEqual(got, ["/login.html", ["iptv", "tvCode"], ""])   # no error flashes while the page leaves   # both inside #welcome, which stays hidden

    def test_the_markup_hides_what_the_fake_says(self):
        page = read("welcome.html")
        self.assertIn('id="modalRoot"', page)
        tags = re.findall(r"<[^>]*\sid=\"([^\"]+)\"([^>]*)>", page)
        self.assertEqual(sorted(i for i, rest in tags if re.search(r"\shidden\b", rest)), sorted(HIDDEN))
        order = [page.index('id="%s"' % i) for i in ("watchHere", "apple", "android", "kodi", "iptv", "tvCode")]
        self.assertEqual(order, sorted(order))

    def test_the_links(self):
        source = read("applinks.js")
        for line in ('export const APPLE_APP_URL = "https://testflight.apple.com/join/HgF397SK";',
                     'export const ANDROID_APP_URL = "";', 'export const KODI_ADDON_URL = "";'):
            self.assertIn(line, source)


if __name__ == "__main__":
    unittest.main()
