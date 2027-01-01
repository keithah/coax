"""The Users page, run in Node on its own source against a fake fetch of the web API and a small fake DOM (skipped
without Node)."""
import json
import os
import re
import subprocess
import unittest

from tests.test_lineupview_page import NODE, plain, read


def user(uid, name, role="viewer", **more):
    u = {"id": uid, "name": name, "role": role, "email": "", "default": False, "blocked": False, "app": False,
         "pin": False, "grants": {"lineups": "all", "add": [], "cut": []}, "devices": 0, "used": 0,
         "profiles": [{"id": "p" + uid, "name": name, "owner": True, "pin": False, "role": None, "cut": []}]}
    u.update(more)
    return u


HOME = user("u_0", "default", default=True, devices=3)
KEITH = user("u_1", "Keith", "admin")
DANA = user("u_2", "Dana", grants={"lineups": ["friends"], "add": [], "cut": ["1", "2"]})
LINEUPS = [{"id": "friends", "name": "Friends", "channels": [1, 2, 3]},
           {"id": "main", "name": "Main", "channels": [3, 4]},
           {"id": "off", "name": "Old", "enabled": False, "channels": [5]}]
CHANNELS = [{"id": i, "number": str(i), "name": "Raccoon %d" % i} for i in range(1, 7)]

# The page's elements are only those it asks for: a list of rows, each with its head, body and parts.
FAKE = r"""
const CSS = { escape: (s) => s };
class El {
  constructor() { this.children = []; this.parts = {}; this.dataset = {}; this.html = ""; this.isConnected = true;
    this.classList = { toggle() {}, add() {}, remove() {} }; }
  get innerHTML() { return this.html; }
  set innerHTML(v) { this.html = v; }
  querySelector(sel) {
    const id = /^\[data-id="(.*)"\]$/.exec(sel);
    if (id) return this.querySelector("#uList").children.find((c) => c.dataset.id === id[1]) || null;
    if (sel.startsWith(".card:") || sel.startsWith("[data-f=")) return null;
    return (this.parts[sel] ||= new El());
  }
  querySelectorAll() { return []; }
  insertBefore(el, at) { this.children = this.children.filter((c) => c !== el);
    el.parent = this; this.children.splice(at ? this.children.indexOf(at) : this.children.length, 0, el); }
  remove() {}
  setAttribute() {}
  contains(el) { return el !== null; }
}
globalThis.document = { addEventListener() {}, createElement: () => new El(), activeElement: null, hidden: false };
let tick;
globalThis.setInterval = (fn) => { tick = fn; return 1; };
globalThis.clearInterval = () => {};
"""

NO_CHANGE = {"cut_add": [], "cut_remove": [], "add_add": [], "add_remove": []}

# The channel picker, without a DOM: its change listener and Done button.
# The dialogs, without a DOM: each openModal keeps its listeners and the parts asked for.
INVITE = r"""const modals = [];
openModal = ({ title, body }) => { const listeners = {}, parts = {};
  const m = { title, body, listeners, parts, close() { this.closed = true; },
    el: { addEventListener(t, fn) { listeners[t] = fn; }, querySelector: (s) => (parts[s] ||= new El()) } };
  modals.push(m); return m; };
confirmDialog = async () => true;
await mount(page); await settle();
const hit = (m, dataset) => { const t = { dataset, classList: { add() {}, remove() {} } };
  t.closest = (s) => (Object.keys(dataset).some((k) => s.includes(`[data-${k}`)) ? t : null);
  return m.listeners.click({ target: t }); };
const change = (m, sel, more) => m.listeners.change({ target: { dataset: {}, ...more, matches: (s) => s === sel } });
const openInvite = async () => { await page.onclick({ target: target(null, { act: "invite" }) }); await settle(); return modals.at(-1); };
const fill = (m, name, email, role) => { m.el.querySelector("#invName").value = name; m.el.querySelector("#invEmail").value = email;
  change(m, "#invRole", { value: role }); };
const create = async (m) => { await hit(m, { save: "" }); await settle(); };
const list = () => page.querySelector("#uInvites");
"""
WAITING = {"id": "0123456789ab", "name_hint": "", "email": "", "role": "recorder", "grants": {}, "made_by": "u_1",
           "created": 1800000000, "expires": 1800604800}
LINK = "https://tv.example.com/invite.html?code=" + "x" * 43
MAIL = {"host": "mail.example.com", "sender": "coax@example.com", "tested": "abc", "verify_invites": False}
MAILABLE = dict(WAITING, name_hint="Bo", email="bo@example.com")

PICKER = r"""await mount(page);
const listeners = {}, parts = {}, el = { addEventListener(t, fn) { listeners[t] = fn; }, querySelector: (s) => (parts[s] ||= {}) };
openModal = () => ({ el, close() {} });
const pick = async (id, mode) => { await page.onclick({ target: target(id, { pick: mode }) }); await settle(); };
const tick_ = (value, checked) => listeners.change({ target: { type: "checkbox", value, checked } });
const done = () => parts["[data-ok]"].onclick();
"""


@unittest.skipUnless(NODE, "node is not installed")
class UsersPageTests(unittest.TestCase):
    def run_js(self, body, accounts=(HOME, KEITH, DANA), signin=False, invites=(), home_only=False, mail=None):
        # A fake fetch behind the real api.js, so what is sent is what the server would get.
        script = FAKE + r"""
const SERVER = %s, sent = [];
globalThis.location = { origin: "http://coax", pathname: "/", assign() {} };
globalThis.window = globalThis;
globalThis.fetch = async (url, opt = {}) => {
  const path = String(url), method = opt.method || "GET";
  if (method !== "GET") sent.push([method, path, opt.body ? JSON.parse(opt.body) : null]);
  if (path.startsWith("/api/invites")) {
    let status = 200, got = { invites: SERVER.invites };
    if (path.endsWith("/email")) { if (SERVER.refuse) { status = 400; got = { error: SERVER.refuse }; } }
    else if (method === "POST" && SERVER.refuse) { status = 409; got = { error: SERVER.refuse }; }
    else if (method === "POST") { const invite = { ...JSON.parse(opt.body), id: "ffffffffffff", made_by: "u_1", expires: 1800604800 };
      SERVER.invites = [...SERVER.invites, invite]; got = { invite, link: SERVER.link, home_only: SERVER.home_only, invites: SERVER.invites }; }
    else if (method === "DELETE") { SERVER.invites = SERVER.invites.filter((i) => !path.endsWith(i.id)); got = { invites: SERVER.invites }; }
    return new Response(JSON.stringify(got), { status, headers: { "Content-Type": "application/json" } });
  }
  const body = path === "/api/users" ? { accounts: SERVER.accounts, users: SERVER.accounts.filter((u) => !u.default).map((u) => u.name) }
    : path === "/api/lineups" ? { lineups: SERVER.lineups } : path === "/api/channels" ? { channels: SERVER.channels }
    : path === "/api/config" ? { access: { require_signin_at_home: SERVER.signin }, mail: SERVER.mail || undefined }
    : path.startsWith("/api/devices") ? { devices: SERVER.devices } : {};
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
};
%s
%s
const invalidate = () => {}, loadConfig = () => api.getConfig();
%s
toast = () => {}; toastError = (what, e) => { throw new Error(what + ": " + e.message); };
const settle = () => new Promise((ok) => setTimeout(ok, 20));
const page = new El();
const row = (id) => page.querySelector("#uList").children.find((c) => c.dataset.id === id);
const sec = (id, name) => row(id).querySelector(".us-body").querySelector(`[data-sec="${name}"]`).innerHTML;
const target = (id, dataset, more = {}) => {
  const t = { dataset, classList: { add() {}, remove() {} }, matches: (s) => Object.keys(dataset).some((k) => s === `[data-${k}]`), ...more };
  t.closest = (s) => (s === "[data-id]" ? row(id) : s === "[data-p]" ? null : t);
  return t;
};
const openRow = async (id) => { await page.onclick({ target: target(id, { open: "" }) }); await settle(); };
(async () => { const out = await (async () => { %s })(); console.log(JSON.stringify(out)); process.exit(0); })();
""" % (json.dumps({"accounts": list(accounts), "lineups": LINEUPS, "channels": CHANNELS, "signin": signin, "devices": [],
                   "invites": list(invites), "home_only": home_only, "link": LINK, "mail": mail}),
       plain(read("ui.js")).replace("const toastError", "let toastError"), plain(read("api.js")), plain(read("pages", "users.js")), body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    def test_an_invite_posts_the_pickers_choices_as_whole_lists(self):
        shown, sent, result, waiting = self.run_js(INVITE + """const m = await openInvite();
fill(m, " Sam ", "sam@example.com", "recorder");
change(m, "[data-all]", { checked: false }); await settle();
change(m, "[data-lineup]", { dataset: { lineup: "main" }, checked: false });
await hit(m, { pick: "cut" }); await settle();
const picker = modals.at(-1);
picker.listeners.change({ target: { type: "checkbox", value: "2", checked: true } });
picker.parts["[data-ok]"].onclick();
const shown = m.parts["[data-access]"].innerHTML;
await create(m); await create(m);   // Enter or a second click makes no second invite
return [shown, sent, m.parts[".modal-body"].innerHTML, list().innerHTML];""")
        self.assertIn("Cut channels (1)", shown)
        self.assertEqual(sent, [["POST", "/api/invites", {
            "name_hint": "Sam", "email": "sam@example.com", "role": "recorder",
            "grants": {"lineups": ["friends", "off"], "add": [], "cut": ["2"]}}]])
        self.assertIn('readonly value="%s"' % LINK, result)
        self.assertIn("data-copy", result)
        self.assertNotIn("data-share", result)   # no navigator.share here
        self.assertNotIn("home network", result)
        self.assertIn("Sam", waiting)

    HOLD = """const real = globalThis.fetch; let release;
const hold = (path) => { globalThis.fetch = async (url, opt) => {
  if (String(url) === path) { globalThis.fetch = real; await new Promise((ok) => { release = ok; }); }
  return real(url, opt); }; };
"""

    def test_a_closed_invite_dialogs_late_lineups_stay_out_of_the_next_one(self):
        sent = self.run_js(INVITE + self.HOLD + """const a = await openInvite();
hold("/api/lineups"); change(a, "[data-all]", { checked: false }); await settle(); a.close();
const b = await openInvite(); fill(b, "", "", "viewer");
change(b, "[data-all]", { checked: false }); await settle();
for (const id of ["main", "off"]) change(b, "[data-lineup]", { dataset: { lineup: id }, checked: false });
release(); await settle();
await create(b);
return sent;""")
        self.assertEqual(sent[0][2]["grants"], {"lineups": ["friends"], "add": [], "cut": []})

    def test_a_closed_invite_dialogs_late_channel_picker_does_not_open(self):
        got = self.run_js(INVITE + self.HOLD + """const a = await openInvite();
hold("/api/channels"); hit(a, { pick: "cut" }); await settle(); a.close();
await openInvite(); release(); await settle();
return modals.length;""")
        self.assertEqual(got, 2)

    def test_a_link_for_home_only_says_so_and_can_be_shared(self):
        result, copied, shared = self.run_js(INVITE + """const copied = [], shared = []; copyText = (t) => { copied.push(t); };
Object.defineProperty(globalThis, "navigator", { value: { share: async (d) => { shared.push(d); } } });
const m = await openInvite(); fill(m, "", "", "viewer"); await create(m);
await hit(m, { copy: "" }); await hit(m, { share: "" });
return [m.parts[".modal-body"].innerHTML, copied, shared];""", home_only=True)
        self.assertEqual((copied, shared), ([LINK], [{"url": LINK}]))
        self.assertIn("This link only works on your home network. Connect a tunnel in Settings &gt; Access to invite "
                      "someone away from home.", result)
        self.assertIn("data-share", result)

    def test_a_refused_invite_shows_the_servers_message_in_the_dialog(self):
        got = self.run_js(INVITE + """SERVER.refuse = "Set the Base URL in coax Settings first";
const m = await openInvite(); fill(m, "", "", "viewer"); await create(m);
return [m.parts["[data-err]"].textContent, m.parts["[data-err]"].hidden, m.parts[".modal-body"] === undefined];""")
        self.assertEqual(got, ["Set the Base URL in coax Settings first", False, True])

    def test_the_waiting_list_says_who_made_each_and_revoke_removes_the_row(self):
        rows = [WAITING, dict(WAITING, id="bbbbbbbbbbbb", name_hint="Ann<", made_by="u_9"),
                dict(WAITING, id="cccccccccccc", name_hint="Bo", made_by="u_0")]
        before, after, sent = self.run_js(INVITE + """const before = list().innerHTML;
await page.onclick({ target: target(null, { act: "revoke", invite: "0123456789ab" }) }); await settle();
return [before, list().innerHTML, sent];""", invites=rows)
        for text in ("Waiting invites", "No name", "Recorder · made by Keith · ends ", "Ann&lt;", "made by someone removed",
                     "made by default", 'data-invite="0123456789ab"'):
            self.assertIn(text, before)
        self.assertEqual(sent, [["DELETE", "/api/invites/0123456789ab", None]])
        self.assertNotIn("0123456789ab", after)
        self.assertIn("bbbbbbbbbbbb", after)

    def test_the_waiting_list_is_not_rebuilt_by_a_poll_with_the_same_rows(self):
        got = self.run_js(INVITE + """const el = list(); let writes = 0, html = el.html;
Object.defineProperty(el, "innerHTML", { get: () => html, set: (v) => { writes++; html = v; } });
await tick(); await settle(); await tick(); await settle();
const same = writes;
SERVER.invites = []; await tick(); await settle();
return [same, writes, html];""", invites=[WAITING])
        self.assertEqual(got, [0, 1, ""])

    def test_a_poll_answered_late_does_not_bring_back_a_revoked_invite(self):
        got = self.run_js(INVITE + """const real = globalThis.fetch; let answer;
globalThis.fetch = async (url, opt = {}) => { if (String(url) !== "/api/invites" || opt.method !== "GET") return real(url, opt);
  const old = await real(url, opt); return new Promise((ok) => { answer = () => ok(old); }); };
await tick(); await settle();
await page.onclick({ target: target(null, { act: "revoke", invite: "0123456789ab" }) }); await settle();
answer(); await settle();
return list().innerHTML;""", invites=[WAITING])
        self.assertEqual(got, "")

    def test_a_manager_has_no_invite_button_and_asks_for_no_invites(self):
        got = self.run_js("""const asked = [], real = globalThis.fetch;
globalThis.fetch = (url, opt) => { asked.push(String(url)); return real(url, opt); };
const seen = async (role) => { document.body = { dataset: { role } }; await mount(page); await settle();
  return [page.innerHTML.includes('data-act="invite"'), asked.splice(0).includes("/api/invites")]; };
return [await seen("manager"), await seen("admin")];""")
        self.assertEqual(got, [[False, False], [True, True]])

    def test_leaving_the_page_closes_the_invite_dialog(self):
        # A new mount forgets the dialog's picks: left open, Create would send All lineups under unticked boxes.
        got = self.run_js(INVITE + """const m = await openInvite();
change(m, "[data-all]", { checked: false }); await settle();
unmount(); await mount(page); await settle();
return [m.closed === true, sent];""")
        self.assertEqual(got, [True, []])

    def test_create_waits_for_the_lineups_after_all_lineups_is_unticked(self):
        early, said, late = self.run_js(INVITE + """const real = globalThis.fetch; let answer;
const m = await openInvite(); fill(m, "", "", "viewer");
globalThis.fetch = (url, opt) => (String(url) !== "/api/lineups" ? real(url, opt)
  : new Promise((ok) => { answer = () => ok(real(url, opt)); }));
change(m, "[data-all]", { checked: false });
await create(m);
const early = [...sent], said = m.parts["[data-err]"].textContent;
answer(); await settle(); await create(m);
return [early, said, sent];""")
        self.assertEqual(early, [])
        self.assertEqual(said, "The lineups are still loading. Try Create again.")
        self.assertEqual([body["grants"]["lineups"] for _, _, body in late], [["friends", "main", "off"]])

    def test_a_picker_finished_after_the_link_is_shown_does_not_throw(self):
        got = self.run_js(INVITE + """const m = await openInvite(); fill(m, "", "", "viewer");
await hit(m, { pick: "cut" }); await settle();
await create(m);
const find = m.el.querySelector; m.el.querySelector = (s) => (s === "[data-access]" ? null : find(s));   // body replaced
modals.at(-1).parts["[data-ok]"].onclick();
return sent.length;""")
        self.assertEqual(got, 1)

    def test_email_it_replaces_the_shown_link(self):
        shown, after, sent = self.run_js(INVITE + """const m = await openInvite(); fill(m, "Bo", "bo@example.com", "viewer"); await create(m);
const body = m.el.querySelector(".modal-body"), shown = body.innerHTML; sent.length = 0;
await hit(m, { mail: "" }); await settle(); await create(m);
return [shown, body.innerHTML, sent];""", mail=MAIL)
        self.assertIn("data-mail", shown)
        self.assertIn("x" * 43, shown)
        self.assertEqual(sent, [["POST", "/api/invites/ffffffffffff/email", {}]])
        self.assertIn("Mailed to bo@example.com", after)
        for gone in ("x" * 43, "data-copy", "data-mail", "Copy it now"):
            self.assertNotIn(gone, after)

    def test_email_it_needs_mail_that_is_ready_and_an_address(self):
        for mail, email in ((None, "bo@example.com"), (dict(MAIL, tested=""), "bo@example.com"), (MAIL, "")):
            shown, rows = self.run_js(INVITE + """const m = await openInvite(); fill(m, "Bo", %s, "viewer"); await create(m);
return [m.el.querySelector(".modal-body").innerHTML, list().innerHTML];""" % json.dumps(email), mail=mail)
            self.assertIn("invLink", shown)
            self.assertNotIn("data-mail", shown, (mail, email))
            self.assertNotIn('data-act="mail"', rows, (mail, email))

    def test_a_failed_email_it_keeps_the_link_and_says_why(self):
        said, body = self.run_js(INVITE + """const m = await openInvite(); fill(m, "Bo", "bo@example.com", "viewer"); await create(m);
SERVER.refuse = "Could not connect to the mail server.";
await hit(m, { mail: "" }); await settle();
return [m.parts["[data-err]"].textContent, m.el.querySelector(".modal-body").innerHTML];""", mail=MAIL)
        self.assertEqual(said, "Could not connect to the mail server.")
        self.assertIn("x" * 43, body)

    def test_email_it_on_a_waiting_row(self):
        rows, asked, sent = self.run_js(INVITE + """let asked; confirmDialog = async (o) => { asked = o.message; return true; };
await mount(page); await settle(); const rows = list().innerHTML;
await page.onclick({ target: target(null, { act: "mail", invite: "0123456789ab" }) }); await settle();
return [rows, asked, sent];""", invites=[MAILABLE], mail=MAIL)
        self.assertIn('data-act="mail"', rows)
        self.assertIn("bo@example.com", asked)
        self.assertIn("stops working", asked)
        self.assertEqual(sent, [["POST", "/api/invites/0123456789ab/email", {}]])

    def test_the_email_is_required_while_verification_is_on(self):
        for verify, label in ((True, ">Email</label>"), (False, ">Email (optional)</label>")):
            body, said, sent = self.run_js(INVITE + """const m = await openInvite(); fill(m, "Bo", "", "viewer"); await create(m);
return [m.body, m.parts["[data-err]"]?.textContent || "", sent];""", mail=dict(MAIL, verify_invites=verify))
            self.assertIn(label, body)
            self.assertEqual(said, "Add their email address: email verification is on." if verify else "")
            self.assertEqual(len(sent), 0 if verify else 1)

    def test_lists_the_default_user_first(self):
        got = self.run_js("""await mount(page);
return page.querySelector("#uList").children.map((c) => [c.dataset.id, c.querySelector("[data-open]").innerHTML]);""")
        self.assertEqual([i for i, _ in got], ["u_0", "u_1", "u_2"])
        self.assertIn("Home, no sign-in", got[0][1])
        self.assertIn("3 devices", got[0][1])
        self.assertNotIn("Home, no sign-in", got[1][1])

    def test_access_summary(self):
        def summary(u):
            return self.run_js("return accessSummary(%s, %s);" % (json.dumps(u), json.dumps(LINEUPS)))
        self.assertEqual(summary(DANA), "Friends (-2 channels)")
        self.assertEqual(summary(KEITH), "Everything")
        self.assertEqual(summary(HOME), "All lineups")
        self.assertEqual(summary(user("x", "x", grants={"lineups": [], "add": ["4"], "cut": []})), "No lineups (+1 channel)")

    def test_saving_access_sends_only_grants(self):
        got = self.run_js("""await mount(page); await openRow("u_2");
page.onchange({ target: target("u_2", { lineup: "main" }, { checked: true }) });
await page.onclick({ target: target("u_2", { act: "save", f: "save" }) }); await settle();
return sent;""")
        self.assertEqual(got, [["PUT", "/api/users/u_2", {"grants": dict(NO_CHANGE, lineups=["friends", "main"])}]])

    def test_a_save_sends_what_was_ticked_and_unticked_not_the_lists(self):
        got = self.run_js(PICKER + """await openRow("u_2");
await pick("u_2", "cut");
SERVER.accounts[2].grants.cut = ["1", "2", "4"]; await tick(); await settle();   // another admin cuts 4
tick_("1", false); tick_("3", true); done();
await pick("u_2", "cut"); tick_("3", false); tick_("2", false); done();   // a second go, over the unsaved one
await pick("u_2", "add"); tick_("4", true); done();
SERVER.accounts[2].grants.cut = ["1", "2", "4", "5"]; await tick(); await settle();
const shown = sec("u_2", "access");
await page.onclick({ target: target("u_2", { act: "save", f: "save" }) }); await settle();
return [shown, sent];""")
        shown, sent = got
        self.assertIn("Cut channels (2)", shown)   # 4 and 5, theirs
        self.assertEqual(sent, [["PUT", "/api/users/u_2", {"grants": dict(NO_CHANGE, cut_remove=["1", "2"], add_add=["4"])}]])

    def test_a_profile_cut_is_sent_as_what_changed(self):
        dana = dict(DANA, profiles=DANA["profiles"] + [{"id": "pk", "name": "Kid", "owner": False, "pin": False,
                                                         "role": None, "cut": ["3"]}])
        got = self.run_js(PICKER + """await openRow("u_2");
const t = target("u_2", { pick: "pcut" }), near = t.closest;
t.closest = (s) => (s === "[data-p]" ? { dataset: { p: "pk" } } : near(s));
await page.onclick({ target: t }); await settle();
SERVER.accounts[1].profiles[1].cut = ["3", "4"];   // another admin
tick_("3", false); done();
await page.onclick({ target: target("u_2", { act: "save", f: "save" }) }); await settle();
return sent;""", accounts=(HOME, dana))
        self.assertEqual(got, [["PUT", "/api/users/u_2/profiles/pk", {"cut_add": [], "cut_remove": ["3"]}]])

    def test_a_tick_taken_back_leaves_nothing_to_send(self):
        dana = dict(DANA, profiles=DANA["profiles"] + [{"id": "pk", "name": "Kid", "owner": False, "pin": False,
                                                         "role": None, "cut": ["2"]}])
        # (picker, channel, first tick, what another admin saves afterwards)
        for mode, channel, first, theirs in (
                ("cut", "3", True, 'SERVER.accounts[1].grants.cut = ["1", "2", "3"]'),
                ("cut", "1", False, 'SERVER.accounts[1].grants.cut = ["2"]'),
                ("add", "4", True, 'SERVER.accounts[1].grants.add = ["4"]'),
                ("pcut", "3", True, 'SERVER.accounts[1].profiles[1].cut = ["2", "3"]')):
            with self.subTest(mode=mode, first=first):
                got = self.run_js(PICKER + """await openRow("u_2");
const go = async (on) => { const t = target("u_2", { pick: "%s" }), near = t.closest;
  if ("%s" === "pcut") t.closest = (s) => (s === "[data-p]" ? { dataset: { p: "pk" } } : near(s));
  await page.onclick({ target: t }); await settle(); tick_("%s", on); done(); };
await go(%s); await go(%s);
%s; await tick(); await settle();
const foot = sec("u_2", "foot");
await page.onclick({ target: target("u_2", { act: "save", f: "save" }) }); await settle();
return [foot.includes('data-act="save"'), sent];""" % (mode, mode, channel, json.dumps(first), json.dumps(not first),
                                                      theirs), accounts=(HOME, dana))
                self.assertEqual(got, [False, []])

    def test_a_role_save_claims_a_sign_out_only_when_there_is_one(self):
        got = self.run_js("""await mount(page); const said = []; toast = (title, text) => said.push(text);
for (const id of ["u_0", "u_2"]) { await openRow(id);
  page.onchange({ target: target(id, { d: "role" }, { value: "recorder" }) });
  await page.onclick({ target: target(id, { act: "save", f: "save" }) }); await settle(); }
return said;""")
        self.assertEqual(got, ["", "Dana is signed out everywhere."])

    def test_a_poll_does_not_close_an_open_row_or_drop_an_unsaved_edit(self):
        got = self.run_js("""await mount(page); await openRow("u_2");
const before = sec("u_2", "account");
page.oninput({ target: target("u_2", { d: "name" }, { value: "Dana Q" }) });
SERVER.accounts[2].used = 100; SERVER.accounts[2].devices = 4;
await tick(); await settle();
const kept = sec("u_2", "account") === before;   // the input typed in was not replaced
SERVER.accounts[2].email = "dana@example.com";   // a real change does redraw it, with the typed text
await tick(); await settle();
return [row("u_2").querySelector(".us-body").hidden, kept, sec("u_2", "account"), sec("u_2", "foot"),
        row("u_2").querySelector("[data-open]").innerHTML, sent];""")
        hidden, kept, account, foot, head, sent = got
        self.assertFalse(hidden)
        self.assertTrue(kept)
        self.assertIn('value="Dana Q"', account)
        self.assertIn('data-act="save"', foot)
        self.assertIn("4 devices", head)   # the poll did repaint
        self.assertEqual(sent, [])

    def test_save_sends_only_changed_fields(self):
        dana = dict(DANA, profiles=DANA["profiles"] + [{"id": "pk", "name": "Kid", "owner": False, "pin": False,
                                                         "role": None, "cut": []}])
        got = self.run_js("""return [changes(%s, { name: "Dana", role: "viewer", cut_add: ["2"], cut_remove: ["9"] }),
  changes(%s, { role: "manager", profiles: { pk: { role: "viewer", name: "Kid" } } })];""" % (json.dumps(dana), json.dumps(dana)))
        self.assertEqual(got[0], {"user": {}, "profiles": {}})
        self.assertEqual(got[1], {"user": {"role": "manager"}, "profiles": {"pk": {"role": "viewer"}}})

    def test_a_ceiling_draft_that_is_no_longer_below_the_role_is_dropped(self):
        sam = user("u_3", "Sam", "recorder", profiles=user("u_3", "Sam")["profiles"]
                   + [{"id": "pk", "name": "Kid", "owner": False, "pin": False, "role": None, "cut": []}])
        draft = {"role": "viewer", "profiles": {"pk": {"role": "viewer", "name": "Kids"}}}
        got = self.run_js("return [changes(%s, %s), changes(%s, { profiles: { pk: { role: 'viewer' } } })];"
                          % (json.dumps(sam), json.dumps(draft), json.dumps(sam)))
        self.assertEqual(got[0], {"user": {"role": "viewer"}, "profiles": {"pk": {"name": "Kids"}}})
        self.assertEqual(got[1], {"user": {}, "profiles": {"pk": {"role": "viewer"}}})   # still below a recorder

    def test_the_home_warning_shows_only_with_a_limit_and_sign_in_at_home_off(self):
        warning = "At home, anyone can still play any channel without signing in. Require sign-in at home (Settings > Access) makes browsers and coax's apps sign in. Stream addresses, playlists and HDHomeRun stay open. IPTV apps at home follow the default user's access, unless they use a user's app password."
        capped = user("u_3", "Sam", profiles=user("u_3", "Sam")["profiles"]
                      + [{"id": "pk", "name": "Kid", "owner": False, "pin": False, "role": "viewer", "cut": []}])
        got = self.run_js("""const u = %s;
return u.flatMap(([u, home]) => (accessHtml(u, {}, [], home) + profilesHtml(u, {}, home)).split(%s).length - 1);""" % (
            json.dumps([[DANA, False], [DANA, True], [KEITH, False], [capped, False], [capped, True]]), json.dumps(warning)))
        self.assertEqual(got, [1, 0, 0, 1, 0])

    def test_the_main_pin_warning(self):
        text = "The main profile has no PIN, so anyone on this account can open it and change these limits."
        kid = {"id": "pk", "name": "Kid", "owner": False, "pin": False, "role": None, "cut": ["1"]}
        main = user("u_3", "Sam")["profiles"][0]
        cases = [user("u_3", "Sam", profiles=[main, kid]), user("u_3", "Sam", profiles=[dict(main, pin=True), kid]),
                 user("u_3", "Sam", profiles=[main, dict(kid, cut=[])])]
        got = self.run_js("return %s.map((u) => profilesHtml(u, {}, true).includes(%s));" % (json.dumps(cases), json.dumps(text)))
        self.assertEqual(got, [True, False, False])

    def test_a_ceiling_nobody_set_does_not_warn(self):
        main = KEITH["profiles"][0]
        kid = {"id": "pk", "name": "Kid", "owner": False, "pin": False, "role": "recorder", "cut": []}
        cases = [dict(KEITH, profiles=[main, kid]), dict(KEITH, profiles=[main, dict(kid, role="viewer")])]
        got = self.run_js("return %s.map((u) => limits(u, {}, false));" % json.dumps(cases))
        self.assertEqual(got, [{"access": False, "profiles": False, "mainPin": False},
                               {"access": False, "profiles": True, "mainPin": True}])

    def test_leaving_while_the_users_load_starts_no_poll(self):
        got = self.run_js("""const real = globalThis.fetch;
let answer;
globalThis.fetch = (url, opt) => (String(url) === "/api/users" ? new Promise((ok) => { answer = () => ok(real(url, opt)); }) : real(url, opt));
const mounted = mount(page);
await settle();
unmount(); page.isConnected = false;
answer(); await mounted;
return tick === undefined;""")
        self.assertTrue(got)

    def test_the_default_user_has_no_block_delete_or_password(self):
        got = self.run_js("return [%s, %s].map((u) => accountHtml(u) + footHtml(u));" % (json.dumps(HOME), json.dumps(KEITH)))
        for mark in ('data-act="delete"', "data-block", 'data-act="password"', 'data-act="app"'):
            self.assertNotIn(mark, got[0])
            self.assertIn(mark, got[1])

    def test_the_default_row_is_greyed_while_sign_in_at_home_is_required(self):
        got = self.run_js("return [true, false].map((on) => userHead(%s, [], on));" % json.dumps(HOME))
        self.assertIn("While sign-in at home is required, a new device joins this user only when one of its devices links it. Its devices, and IPTV apps at home without a user's app password, still use it.", got[0])
        self.assertNotIn("sign-in at home is required", got[1])

    def test_the_role_picker_is_off_on_the_only_admin(self):
        odd = user("u_9", 'S"am', "owner")
        got = self.run_js("return [accountHtml(%s, {}, 1), accountHtml(%s, {}, 2), accountHtml(%s, {}, 1)];"
                          % (json.dumps(KEITH), json.dumps(KEITH), json.dumps(odd)))
        picker = [re.search(r"<select.*?</select>", h, re.S).group(0) for h in got]
        self.assertRegex(picker[0], r"^<select[^>]* disabled title=")
        for other in picker[1:]:
            self.assertNotRegex(other, r"^<select[^>]* disabled")
        self.assertIn('<option value="" selected disabled>No access</option>', picker[2])
        self.assertIn('value="S&quot;am"', got[2])

    def test_a_profile_below_the_main_one_is_at_most_a_recorder(self):
        got = self.run_js("return [ceilingOptions('admin', 'recorder'), ceilingOptions('recorder', null), ceilingOptions('viewer', null)];")
        self.assertIn('<option value="" selected>Same as the account (up to recorder)</option>', got[0])
        for html in got:
            self.assertNotRegex(html, "Manager|Admin")
        self.assertEqual([re.findall(r'value="(\w*)"', h) for h in got], [["", "viewer"], ["", "viewer"], [""]])

    def test_a_device_row_and_a_pin(self):
        device = {"id": "ab12", "name": 'Den "<b>TV', "profile": "Sam<", "kind": "tv", "used": 0}
        u = user("u_3", "Sam", profiles=[dict(user("u_3", "Sam")["profiles"][0], pin=True)])
        row, profiles = self.run_js("return [userDeviceRow(%s), profilesHtml(%s, {}, true)];" % (json.dumps(device), json.dumps(u)))
        self.assertIn('data-dv="ab12"', row)
        self.assertIn('data-f="stats-ab12" href="#/dvr?coax=ab12"', row)
        self.assertIn("TV · Sam&lt; · last used never", row)
        self.assertNotIn("<b>", row)
        self.assertIn("PIN set", profiles)
        self.assertIn("Change PIN", profiles)

    def test_the_picker_offers_what_can_be_cut_or_added(self):
        got = self.run_js("""const u = %s, l = %s, c = %s;
const ids = (mode, who = u) => [...offered(mode, who, {}, "pu_2", l, c)].sort();
return [ids("add"), ids("cut"), ids("pcut"), ids("cut", %s),
        grouped(offered("cut", %s, {}, null, l, c), l, c).map(([n, list]) => [n, list.map((x) => x.id)]),
        picked(["1", "99"], new Set(["1", "2"]), ["2"])];""" % (json.dumps(DANA), json.dumps(LINEUPS), json.dumps(CHANNELS),
                                                              json.dumps(KEITH), json.dumps(KEITH)))
        self.assertEqual(got[0], ["4"])               # listed by a switched-on lineup Dana does not have
        self.assertEqual(got[1], ["1", "2", "3"])
        self.assertEqual(got[2], ["3"])               # not what the user has cut already
        self.assertEqual(got[3], ["1", "2", "3", "4", "5", "6"])
        self.assertEqual(got[4], [["Friends", [1, 2, 3]], ["Main", [4]], ["Old", [5]], ["In no lineup", [6]]])
        self.assertEqual(got[5], ["99", "2"])         # a choice the picker cannot show is kept

    def test_typing_in_the_picker_search_box_unticks_nothing(self):
        got = self.run_js(PICKER + """await openRow("u_2");
await pick("u_2", "cut");
listeners.change({ target: { type: "search", value: "1", checked: false } });   // blur of the search box
listeners.change({ target: { type: "checkbox", value: "3", checked: true } });
done();
return sec("u_2", "access");""")
        self.assertIn("Cut channels (3)", got)

    def test_the_picker_leaves_out_source_only_channels(self):
        channels = CHANNELS[:3] + [dict(CHANNELS[3], event=True), dict(CHANNELS[4], event=True)]
        got = self.run_js("""const u = %s, l = %s, c = %s;
return ["add", "cut", "pcut"].map((m) => grouped(offered(m, u, {}, "pu_2", l, c), l, c).flatMap(([, list]) => list.map((x) => x.id)));""" % (
            json.dumps(dict(DANA, grants={"lineups": ["friends"], "add": ["5"], "cut": ["1"]})), json.dumps(LINEUPS), json.dumps(channels)))
        self.assertEqual(got, [[], [1, 2, 3], [2, 3]])

    def test_unticking_all_lineups_writes_no_deleted_lineup(self):
        got = self.run_js("""await mount(page); await openRow("u_1");
SERVER.lineups = SERVER.lineups.filter((l) => l.id !== "off");   // deleted in another tab
await page.onchange({ target: target("u_1", { all: "" }, { checked: false }) }); await settle();
await page.onclick({ target: target("u_1", { act: "save", f: "save" }) }); await settle();
return sent[0][2].grants.lineups;""")
        self.assertEqual(got, ["friends", "main"])

    def test_all_lineups_ticked_again_while_the_lineups_load_stays_all(self):
        got = self.run_js("""await mount(page); await openRow("u_1");
const box = target("u_1", { all: "" }, { checked: false });
const first = page.onchange({ target: box });
box.checked = true; page.onchange({ target: box });
await first; await settle();
return sec("u_1", "foot");""")
        self.assertNotIn('data-act="save"', got)

    # Saves Dana with a new name, role, cut and a profile name; during() runs while the first request waits.
    def save_slowly(self, during):
        dana = dict(DANA, profiles=DANA["profiles"] + [{"id": "pk", "name": "Kid", "owner": False, "pin": False,
                                                         "role": None, "cut": []}])
        return self.run_js(PICKER + """await openRow("u_2");
const type = (value) => page.oninput({ target: target("u_2", { d: "name" }, { value }) });
const typeProfile = (value) => { const t = target("u_2", { pf: "name" }, { value }), near = t.closest;
  t.closest = (s) => (s === "[data-p]" ? { dataset: { p: "pk" } } : near(s)); page.oninput({ target: t }); };
const save = () => page.onclick({ target: target("u_2", { act: "save", f: "save" }) });
type("Dana Q"); typeProfile("Kids");
await pick("u_2", "cut"); tick_("3", true); done();
const real = globalThis.fetch;
let answer;
globalThis.fetch = (url, opt = {}) => {
  if (answer || opt.method !== "PUT") return real(url, opt);
  return new Promise((ok) => { answer = () => ok(real(url, opt)); });
};
const saving = save(); await settle();
%s
Object.assign(SERVER.accounts[1], { name: "Dana Q", grants: { lineups: ["friends"], add: [], cut: ["1", "2", "3"] } });
SERVER.accounts[1].profiles[1].name = "Kids";
answer(); await saving; await settle();
const foot = sec("u_2", "foot");
sent.length = 0;
if (foot.includes('data-act="save"')) { await save(); await settle(); }
return [foot.includes('data-act="save"'), sent];""" % during, accounts=(HOME, dana))

    def test_a_save_with_no_edit_meanwhile_leaves_the_row_clean(self):
        self.assertEqual(self.save_slowly(""), [False, []])

    def test_edits_made_while_a_save_waits_stay_unsaved(self):
        put = lambda body, path="": [True, [["PUT", "/api/users/u_2" + path, body]]]
        self.assertEqual(self.save_slowly('page.onchange({ target: target("u_2", { d: "role" }, { value: "recorder" }) });'),
                         put({"role": "recorder"}))
        self.assertEqual(self.save_slowly('type("Dana R");'), put({"name": "Dana R"}))
        self.assertEqual(self.save_slowly('type("Dana");'), put({"name": "Dana"}))   # typed back
        self.assertEqual(self.save_slowly('typeProfile("Teens");'), put({"name": "Teens"}, "/profiles/pk"))
        self.assertEqual(self.save_slowly('await pick("u_2", "cut"); tick_("3", false); done();'),
                         put({"grants": dict(NO_CHANGE, cut_remove=["3"])}))

    def test_the_first_account_is_known_from_the_server_not_the_rows(self):
        got = self.run_js("""const out = [];
openModal = (m) => { out.push(/id="acRole" disabled/.test(m.body)); throw new Error("opened"); };
toastError = (title) => out.push(title);
for (const accounts of [SERVER.accounts, [SERVER.accounts[0]]]) {   // the default user is not an account
  SERVER.accounts = accounts;
  try { await addUser(null); } catch (e) { if (e.message !== "opened") throw e; }
}
globalThis.fetch = async () => { throw new Error("offline"); };
await addUser(null);
return out;""")
        self.assertEqual(got, [False, True, "Could not read the users"])

    def test_the_sidebar_has_users_for_an_admin_only(self):
        app = read("app.js")
        ids = lambda role: self.run_js("document.body = { dataset: { role: %s } };\n%s\n%s\nreturn pages().map((p) => p.id);" % (
            json.dumps(role), re.search(r"^const PAGES = \[.*?^\];\n", app, re.S | re.M).group(0),
            re.search(r"^const pages = .*\n", app, re.M).group(0)))
        admin = ids("admin")
        at = admin.index("users")
        self.assertEqual(admin[at - 1:at + 2], ["lineups", "users", "settings"])
        self.assertNotIn("users", ids("manager"))

    def test_settings_no_longer_renders_the_accounts_card(self):
        js = read("pages", "settings.js")
        for gone in ("<h2>Accounts</h2>", "data-acadd", "data-homeadmin", "api.addUser", "api.deleteUser"):
            self.assertNotIn(gone, js)
        self.assertIn("What devices at home can do without a sign-in is the default user's role, on the", js)
        self.assertIn("data-signinhome", js)


if __name__ == "__main__":
    unittest.main()
