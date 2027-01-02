"""Small page behaviors, run in Node on the page's own source with the rest stubbed (skipped without Node)."""
import hashlib
import json
import os
import re
import time
import subprocess
import unittest

from tests.web_node import NODE, PAGES, run_node, source


def run(script):
    return json.loads(run_node(script))


def ui_esc():   # ui.js's own escaping
    return re.search(r"^const ESC = .*?$", source("../ui.js"), re.M).group(0) + "\n" \
        + re.search(r"^export (const esc = .*?)$", source("../ui.js"), re.M).group(1) + "\n"


@unittest.skipUnless(NODE, "node is not installed")
class LoginNextTests(unittest.TestCase):
    def test_next_stays_on_this_server(self):
        login = os.path.join(PAGES, "..", "login.js")
        with open(login, encoding="utf-8") as f:
            fn = re.search(r"^export function safeNext\(.*?^}\n", f.read(), re.S | re.M).group(0)
        cases = ["?next=%2Flink.html%3Fcode%3Dk7m2xq", "?next=%2F%23%2Fsettings", "?next=%2Fa%2F..%2F%2Fevil.example", "?next=%2F%2Fevil.example",
                 "?next=%2F%5Cevil.example", "?next=https%3A%2F%2Fevil.example", "?next=%2F%09%2Fevil.example", ""]
        got = run("const location = { origin: 'http://coax.local' };" + fn.replace("export ", "")
                  + "console.log(JSON.stringify(%s.map((q) => new URL(safeNext(q), 'http://coax.local').origin + '|' + safeNext(q))))"
                  % json.dumps(cases))
        for case, out in zip(cases, got):
            self.assertTrue(out.startswith("http://coax.local|"), (case, out))
        self.assertEqual(got[0], "http://coax.local|http://coax.local/link.html?code=k7m2xq")
        self.assertTrue(got[1].endswith("/#/settings"), got[1])


@unittest.skipUnless(NODE, "node is not installed")
class LinkPageTests(unittest.TestCase):
    """The page a TV's code is typed on, opened by address and by the QR code."""
    VENDOR = os.path.join(PAGES, "..", "vendor")

    def page(self, address, me, profiles=(), then=""):
        with open(os.path.join(self.VENDOR, "qrcode.mjs"), encoding="utf-8") as f:
            library = re.sub(r"^export (default qrcode|const stringToBytes).*$", "", f.read(), flags=re.M).replace("export const", "const")
        return run(library + """
const at = new URL(%s), asked = [];
const location = { href: at.href, origin: at.origin, pathname: at.pathname, search: at.search, hostname: at.hostname, replace: (to) => asked.push(to) };
const els = {};
const el = (id) => (els[id] ||= { id, hidden: true, value: "", textContent: "", innerHTML: "", on: {}, focus() {},
  replaceChildren(...all) { this.options = all.map((o) => o.value); },
  addEventListener(name, fn) { this.on[name] = fn; }, setAttribute() {} });
el("linkForm").elements = { code: el("linkCode"), role: el("linkRole"), pin: el("linkPin") };
const document = { getElementById: el }, Option = class { constructor(label, value) { this.value = value; } };
const sentBodies = [];
const fetch = async (url, sent) => { asked.push([url, !!sent.method]); if (sent.body) sentBodies.push(JSON.parse(sent.body)); return { ok: true, status: 200, json: async () => (url.endsWith("/profiles") ? %s : %s) }; };
%s
setTimeout(() => {
  const shown = [els.linkCode.value, els.linkQr?.hidden ?? true, els.linkQrText?.textContent, /^<svg/.test(els.linkQrCode?.innerHTML)];
  els.linkCode.value = "AB c-9";
  els.linkCode.on.input?.();
  const more = [];
  %s
  console.log(JSON.stringify({ asked, shown, then: els.linkQrText?.textContent, more }));
}, 20);""" % (json.dumps(address), json.dumps(list(profiles)), json.dumps(me), re.sub(r"^import .*$", "", source("../link.js"), flags=re.M), then))

    def test_at_home_without_a_sign_in_the_visitor_picks_only_the_role(self):
        look = "more.push([els.linkRole.value, els.linkRole.options, els.linkBtn.disabled]);"
        got = self.page("http://192.168.1.50:7780/link.html?code=k7m2xq", {"user": "local", "role": "admin", "local": True},
                        [{"name": "default", "role": "recorder", "pin": True, "owner": True}],
                        look + "els.linkRole.value = 'viewer'; els.linkRole.on.change();" + look)
        self.assertEqual(got["more"], [["", ["", "viewer", "recorder"], True], ["viewer", ["", "viewer", "recorder"], False]])
        submit = "els.linkForm.on.submit({ preventDefault() {} }); more.push(sentBodies[0]);"
        for pin in (True, False):   # asked for only when the default user's main profile has one
            got = self.page("http://192.168.1.50:7780/link.html?code=k7m2xq", {"user": "local", "role": "admin", "local": True},
                            [{"name": "default", "role": "admin", "pin": pin, "owner": True}],
                            "more.push(els.linkPinField.hidden); els.linkPin.value = '246824';"
                            "els.linkRole.value = 'viewer';" + submit)
            self.assertEqual(got["more"], [not pin, dict({"user_code": "AB c-9", "role": "viewer"},
                                                         **({"pin": "246824"} if pin else {}))])
        got = self.page("https://coax.example.com/link.html", {"user": "Sam", "role": "recorder", "local": False}, (), look)
        self.assertEqual(got["more"], [["recorder", ["viewer", "recorder"], False]])   # signed in: as before

    def test_the_code_in_the_address_is_filled_in_and_never_sent_by_itself(self):
        got = self.page("http://192.168.1.50:7780/link.html?code=k7m2xq", {"user": "Sam", "role": "viewer"})
        self.assertEqual(got["shown"], ["k7m2xq", False, "http://192.168.1.50:7780/link.html?code=k7m2xq", True])
        self.assertEqual(got["then"], "http://192.168.1.50:7780/link.html?code=abc9")
        self.assertEqual(got["asked"], [["/api/auth/me", False]])

    def test_the_code_survives_the_sign_in(self):
        got = self.page("https://coax.example.com/link.html?code=k7m2xq", {})
        self.assertEqual(got["asked"][-1], "/login.html?next=%2Flink.html%3Fcode%3Dk7m2xq")

    def test_no_qr_code_for_an_address_a_phone_cannot_open(self):
        self.assertTrue(self.page("http://localhost:7780/link.html", {"user": "Sam", "role": "viewer"})["shown"][1])

    def test_the_library_is_the_pinned_one(self):
        with open(os.path.join(self.VENDOR, "qrcode.mjs"), "rb") as f:
            self.assertIn(hashlib.sha256(f.read()).hexdigest(), source("../vendor/README.md"))


@unittest.skipUnless(os.environ.get("COAX_TEST_CHROME"), "set COAX_TEST_CHROME for browser checks")
class StatusRecoveryTests(unittest.TestCase):
    def test_live_and_saved_totals_follow_status_polls(self):
        from playwright.sync_api import sync_playwright

        js = source("status.js")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ["COAX_TEST_CHROME"])
            for width, theme in ((320, "dark"), (1200, "light")):
                page = browser.new_page(viewport={"width": width, "height": 720})
                page.set_content(f'<main data-theme="{theme}"><div id="kpis"></div><div id="sessions"></div><div id="lines"></div></main>')
                page.add_style_tag(content=source("../app.css"))
                page.add_script_tag(content=ui_esc() + """
                    const root = document.body, $ = s => document.querySelector(s);
                    const dvrPlays = [], fdrag = null, requests = [];
                    const history = new Map(), lastBytes = new Map();
                    let pollBusy = false, pollGen = 1, failed, shown;
                    const pollDvr = () => {}, drawRefresh = pollDvr;
                    let now = 1000; Date.now = () => now;
                    const fmtInt = String, fmtRate = String, fmtDuration = String, icon = String;
                    const cardInner = recoveryHtml, SPARK_N = 40, viewerRows = () => [];
                    const totals = {covered_stalls:0, covered_seconds:0, minimum_reserve_seconds:0,
                                    reserve_exhaustions:0, failovers:0, recoveries:0};
                    const lines = [{provider:"FC", line:"Bridge", bridge_activity:{clients:{Plex:1}}}];
                    const api = {status: () => ({lines, sessions:[{channel_id:7, recovery:totals}]}),
                        recovery: () => new Promise(ok => requests.push(ok))};
                    function answer(i) { requests[i]([{t:1, complete:true, recovery:totals}]); }
                """ + js[js.index("async function poll()"):js.index("function drmCardInner")]
                    + js[js.index("function recoveryText"):js.index("function tcBadge")]
                    + js[js.index("function bridgeActivity"):js.index("function drawRefresh")])
                page.evaluate("poll()")
                summary = page.locator("summary")
                summary.press("Enter")
                page.wait_for_function("requests.length === 1")
                page.evaluate("answer(0)")
                live, saved = page.locator("details > div"), page.locator("details section")
                for area in (live, saved):
                    for text in ("0 stalls covered", "0 s covered", "Lowest observed reserve 0 s",
                                 "0 reserve exhaustions", "0 failovers", "0 recoveries"):
                        self.assertIn(text, area.inner_text())
                page.evaluate("totals.failovers = 1; lines[0].bridge_activity.clients.Plex = 2; poll()")
                self.assertIn("1 failover", live.inner_text())
                self.assertIn("0 failovers", saved.inner_text())
                self.assertIn("2 direct", page.locator("#lines").inner_text())
                self.assertEqual(page.evaluate("requests.length"), 1)
                page.evaluate("now += 60000; poll()")  # Refresh even when the card does not change.
                page.evaluate("poll()")  # A pending read must not start another.
                self.assertEqual(page.evaluate("requests.length"), 2)
                self.assertIn("Complete", saved.inner_text())
                summary.press("Enter")
                page.wait_for_function("!document.querySelector('details section').request")
                summary.press("Enter")
                page.wait_for_function("requests.length === 3")
                page.evaluate("""Object.assign(totals, {covered_stalls:null, covered_seconds:3661.5,
                    minimum_reserve_seconds:null, recoveries:1}); answer(2)""")
                page.evaluate("requests[1]([])")
                page.evaluate("poll()")
                for area in (live, saved):
                    self.assertIn("1 h 1 min 1.5 s covered", area.inner_text())
                    self.assertIn("1 recovery", area.inner_text())
                    self.assertNotIn("stalls", area.inner_text())
                    self.assertNotIn("Lowest", area.inner_text())
                self.assertTrue(summary.evaluate("s => s === document.activeElement && s.parentElement.open"))
                self.assertTrue(page.locator("details").evaluate("d => d.scrollWidth <= d.clientWidth"))
                self.assertTrue(page.evaluate("document.body.scrollWidth <= innerWidth"))
                page.close()
            browser.close()


@unittest.skipUnless(NODE, "node is not installed")
class UiPageTests(unittest.TestCase):
    def test_malformed_logo_does_not_break_the_channel_list(self):
        cached = re.search(r"^export (const cached = .*?^};)", source("../ui.js"), re.S | re.M).group(1)
        got = run("const location = {origin:'https://coax'};" + cached +
                  r"""console.log(JSON.stringify([cached('https://host/\ud800'), cached('https://host/icon')]))""")
        self.assertEqual(got, ["", "https://coax/logo?u=https%3A%2F%2Fhost%2Ficon"])

    def test_cached_logo_falls_back_to_original_then_initials(self):
        listener = re.search(r'^document.addEventListener\("error".*?^}, true\);', source("../ui.js"), re.S | re.M).group(0)
        got = run("""
const location = {origin: 'https://coax.local'};
let onError, event;
class CustomEvent { constructor(type, options) { this.type = type; Object.assign(this, options); } }
const document = {addEventListener: (_, fn) => onError = fn};
""" + listener + """
const img = {tagName: "IMG", src: location.origin + "/logo?u=" + encodeURIComponent("https://host/icon?a=1&b=2"),
             dataset: {fb: "CH"}, parentElement: {dispatchEvent(e) { event = e; }}, remove() { this.removed = true; }};
onError({target: img});
const first = [img.src, !!img.removed, !!event];
onError({target: img});
console.log(JSON.stringify([...first, img.removed, img.parentElement.textContent, event.type, event.bubbles, event.detail === img]));
""")
        self.assertEqual(got, ["https://host/icon?a=1&b=2", False, False, True, "CH", "logoerror", True, True])

    def test_busy_restores_focus_dropped_by_disabling(self):
        # Round 42: disabling the focused button drops focus to <body> (and a panel's
        # Escape handler with it); busy gives focus back when re-enabling leaves it
        # nowhere, but never steals it from a caller that moved focus itself.
        with open(os.path.join(PAGES, "..", "ui.js"), encoding="utf-8") as f:
            fn = re.search(r"^export async function busy\(.*?^}\n", f.read(), re.S | re.M).group(0).replace("export ", "", 1)
        got = run(fn + """
(async () => {
  const mk = () => ({ classList: { add() {}, remove() {} }, disabled: false, isConnected: true,
                     focused: 0, focus() { this.focused++; } });
  const other = { tag: "other" };
  let btn = mk();
  globalThis.document = { activeElement: btn, body: { tag: "body" } };
  await busy(btn, async () => { document.activeElement = document.body; });   // the browser drop
  const restored = [btn.focused, btn.disabled];
  btn = mk();
  document.activeElement = btn;
  await busy(btn, async () => { document.activeElement = other; });   // caller moved focus
  return [...restored, btn.focused];
})().then((out) => console.log(JSON.stringify(out)), (e) => { console.error(e.stack); process.exitCode = 1; });
""")
        self.assertEqual(got, [1, False, 0])

    def test_direct_viewers_join_only_their_live_channel_once(self):
        fn = re.search(r"^function groupDirect\(.*?^}\n", source("status.js"), re.S | re.M).group(0)
        got = run(fn + """
            const g = groupDirect([{channel_id:12,kind:"watch"}, {channel_id:12}, {channel_id:12}], [
                {target:["channel","12"]}, {uid:12}, {uid:13}, {target:["channel","13"]},
                {kind:"recording", target:["recording","12"], key:"a"}]);
            console.log(JSON.stringify([g.mine.map(r => r.length), [...g.groups.values()].map(r => r.length)]));
        """)
        self.assertEqual(got, [[0, 2, 0], [2, 1]])

    def test_a_drm_play_card(self):
        js = source("status.js")
        fn = re.search(r"^const DRM_NAMES = .*?^function directViewer\(.*?^}\n", js, re.S | re.M).group(0)
        stubs = ("const esc = (s) => String(s).replaceAll('<', '&lt;'); const icon = () => ''; const viewerAbout = () => '';"
                 "const fmtDuration = (s) => s + ' s'; const appPlayHtml = () => '';")
        fn += re.search(r"^const playBadges = .*?;\n", js, re.S | re.M).group(0)
        play = {"key": "Sam~d1", "height": 720, "channel": "Cat <Courtroom>", "user": "Sam", "device": "Den TV", "client_ip": "192.168.1.9",
                "system": "fairplay", "seconds": 65}
        got = run(stubs + fn + "console.log(JSON.stringify([drmCardInner(%s), drmCardInner(%s)]))"
                  % (json.dumps(play), json.dumps(dict(play, device=""))))
        for part in ("Cat &lt;Courtroom>", "Sam · Den TV", "192.168.1.9", "65 s", "FairPlay key", ">720p<", ">direct (DRM)<"):
            self.assertIn(part, got[0])
        self.assertNotIn("data-stop", got[0])
        self.assertIn(">Sam<", got[1])

    def test_what_an_app_reports(self):
        js = source("status.js")
        fns = re.search(r"^const APP_STATES = .*?^function appPlayHtml\(.*?^}\n", js, re.S | re.M).group(0) + "".join(
            re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0) for n in ("viewerRows", "coaxDevice", "viewerHtml", "progressHtml"))
        stubs = ("const esc = (s) => String(s).replaceAll('<', '&lt;'); const icon = () => ''; const viewerAbout = () => '';"
                 "const fmtDuration = (s) => s + ' s'; const clock = (s) => 't' + Math.round(s); const fmtRate = (b) => b / 1e6 + ' Mbps';")
        now = time.time()
        full = {"kind": "channel", "state": "playing", "height": 1080, "user": "<Sam>", "device": "Den TV",
                "program": {"title": "The <Game>", "start": now - 600, "end": now + 3000},
                "quality": {"br": 7800, "bl": 24000, "ltc": 12000, "bsa": 1, "bsda": 2000, "dfa": 0}}
        client = {"ip": "10.0.0.5", "app": full}
        got = run(stubs + fns + "console.log(JSON.stringify([%s].map((x) => appPlayHtml(x)).concat(viewerHtml({c: %s}),"
                  "viewerRows({clients: [%s, {ip: '172.18.0.1'}]}, [{coax_id: 1, client: 'Den'}]).map((r) => r.c.ip || r.c.name))))"
                  % (", ".join(map(json.dumps, (full, {"kind": "channel", "state": "paused", "quality": {}}, {"channel": "old app"},
                                                {"kind": "recording", "state": "error", "position": 60, "duration": 600,
                                                 "quality": {"ec": ["-11800 <x>"]}}))), json.dumps(client), json.dumps(client)))
        for part in ("The &lt;Game>", "t600 / t3600", "Playing · 12 s behind live", "1080p · 7.8 Mbps · buffer 24 s · 1 stall (2 s)<"):
            self.assertIn(part, got[0])
        self.assertIn(">Paused<", got[1])
        self.assertNotIn("faint", got[1])          # no figure it does not know
        self.assertEqual(got[2], "")
        self.assertIn("t60 / t600", got[3])
        self.assertIn("Stopped with an error · -11800 &lt;x>", got[3])
        self.assertIn("<b>&lt;Sam></b>", got[4])
        self.assertIn("Den TV", got[4])
        self.assertEqual(got[5:], ["10.0.0.5", "Den"])   # the app beside Channels DVR's viewer; not the DVR's own connection

    def test_live_channels_leave_out_browser_watches(self):
        js = source("status.js")
        expr = re.search(r'kpi\("Live channels", fmtInt\((.*?)\), "channels"', js).group(1)
        got = run("const fmtInt = (n) => n; const sessions = [{}, {kind: 'watch'}, {kind: 'channel'}, {kind: 'watch'}];"
                  "console.log(JSON.stringify(%s));" % expr)
        self.assertEqual(got, 2)

    def test_recent_correction_badge_explains_the_latest_warning(self):
        events = re.search(r"^function eventsHtml\(.*?^}\n", source("status.js"), re.S | re.M).group(0)
        got = run(ui_esc() + events + """
            const EV_ICON = {}, t = Date.now() / 1000;
            const ev = [{t, level:"warn", text:"Switched <feed>"}, {t, level:"info", text:"Ready"}];
            console.log(JSON.stringify([eventsHtml({events:ev}), eventsHtml({events:[{...ev[0],t:t-700}]})]));
        """)
        self.assertIn('title="Recent issue · Switched &lt;feed&gt;"', got[0])
        self.assertIn('class="sr-only"', got[0])
        self.assertNotIn("Recent issue", got[1])

    def test_viewers_show_their_host_name_and_place(self):
        js = source("status.js")
        about = re.search(r"^function viewerAbout\(.*?^}\n", js, re.S | re.M).group(0)
        card = "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0)
                       for n in ("viewerRows", "coaxDevice", "viewerHtml", "cardInner"))
        stubs = ("const history = new Map(); const esc = (s) => String(s); const icon = () => '';"
                 "const spark = () => ''; const fmtRate = () => ''; const fmtDuration = () => '';"
                 "const fmtBytes = () => ''; const stopChannelButton = () => '';"
                 "const logo = () => ''; const cached = (x) => x; const tcBadge = () => ''; const speedBadge = () => ''; const feedBadge = () => '';"
                 "const fmtHtml = () => ''; const gameHtml = () => ''; const feedsHtml = () => ''; const eventsHtml = () => '';"
                 "const signalBadge = () => '';"
                 "const flag = (cc) => '[' + cc + ']';"
                 "function placeName(n) { return [n?.city, n?.region && n.region !== n.city ? n.region : null]"
                 ".filter(Boolean).join(', '); }")
        place = {"city": "Mountain View", "region": "California", "country": "US", "org": "AS15169 Google LLC"}
        live = {"channel_id": 1, "channel": "Cat Courtroom", "clients": [
            {"ip": "8.8.8.8", "host": "dns.google", "location": place},
            {"ip": "192.168.1.20", "host": "appletv.lan", "location": None},
            {"ip": "10.9.9.9"}]}
        got = run(stubs + about + card + "console.log(JSON.stringify(cardInner(%s, 'k')))" % json.dumps(live))
        self.assertIn('<span class="va-isp">Google LLC</span><span class="va-host">dns.google</span><span class="va-place">[US] Mountain View, California, US</span>', got)
        self.assertIn("appletv.lan", got)
        self.assertIn("10.9.9.9", got)
        self.assertNotIn("undefined", got)
        self.assertEqual(got.count("viewer-about"), 2)      # nothing known yet: the bare address
        named = run(stubs + about + card + "console.log(JSON.stringify(cardInner(%s, 'k')))" % json.dumps(dict(
            live, watchers=[{"name": "Den", "ip": "192.168.1.20", "device": "AppleTV14,1", "platform": "tvOS 27"}])))
        self.assertIn("<b>Den</b>", named)                   # Channels DVR named its viewer: shown, not the DVR
        self.assertIn(" – tvOS<", named)
        self.assertNotIn("tvOS 27", named)
        model = run(stubs + about + card + "console.log(JSON.stringify(cardInner(%s, 'k')))" % json.dumps(dict(
            live, watchers=[{"name": "Room 2", "platform": "AppleTV14,1"}, {"name": "TV", "platform": "AndroidTV 14 API/34"}])))
        self.assertIn("AppleTV14,1", model)
        self.assertIn(" – Android TV<", model)
        self.assertNotIn("API/34", model)
        self.assertNotIn("10.9.9.9", named)

    def test_card_names_the_fastchannels_source_and_never_the_default_line(self):
        js = source("status.js")
        card = "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0) for n in ("viewerRows", "cardInner"))
        stubs = ("const history = new Map(); const esc = (s) => String(s); const epLine = () => ''; const viewerHtml = () => '';"
                 + "".join("const %s = () => '';" % n for n in (
                     "spark", "fmtRate", "fmtDuration", "fmtBytes", "stopChannelButton", "logo", "cached", "tcBadge", "speedBadge",
                     "feedBadge", "fmtHtml", "gameHtml", "feedsHtml", "eventsHtml", "progressHtml", "dvrArt", "signalBadge")))
        feeds = [{"group": "Fubo TV"}, {"group": "NFL", "playing": True}]
        fc = {"channel": "NFL Network", "provider": "FastChannels", "provider_type": "fastchannels", "line": "Default", "feeds": feeds}
        iptv = {"channel": "ESPN", "provider": "Panel", "provider_type": "xtream", "line": "Default", "feeds": feeds}
        game = {"channel": "A v B", "provider": "FastChannels", "provider_type": "fastchannels", "line": "DRM bridge 1", "feeds": feeds}
        got = run(stubs + card + "console.log(JSON.stringify([cardInner(%s, 'k'), cardInner(%s, 'k'), cardInner(%s, 'k', [%s])]))"
                  % (json.dumps(fc), json.dumps(iptv), json.dumps(game), json.dumps({"channel": "6178", "show": "A v B"})))
        self.assertIn('<details class="stream-details">', got[0])
        self.assertIn("2 sources", got[0])
        self.assertIn(">FastChannels · NFL<", got[0])
        self.assertIn(">Panel<", got[1])
        self.assertIn(">6178 · FastChannels · NFL<", got[2])      # the title already says the game

    def test_channels_dvr_plays_go_on_their_channels_card(self):
        js = source("status.js")
        fns = "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0)
                      for n in ("tunerKey", "joinPlays", "viewerRows", "countViewers"))
        sessions = [{"channel_id": 1}, {"channel_id": 1}, {"channel_id": 2, "kind": "watch"}]
        dvr = [{"key": "a", "kind": "live", "coax_id": 1, "client": "Den"},
               {"key": "b", "kind": "live", "coax_id": 2, "client": "Loft"},
               {"key": "c", "kind": "recording", "client": "Den"}]
        card = {"channel_id": 1, "clients": [{"ip": "172.18.0.1"}]}   # Channels DVR's own connection
        got = run(fns + "const j = joinPlays(%s, %s); console.log(JSON.stringify([j.mine.map((m) => m.map((d) => d.key)),"
                  " j.left.map((d) => d.key), viewerRows(%s, j.mine[0]).map((r) => r.c.name),"
                  " viewerRows({watchers: [{name: 'Den'}, {name: 'Porch'}]}, j.mine[0]).map((r) => [r.c.name, !!r.d])]))"
                  % (json.dumps(sessions), json.dumps(dvr), json.dumps(card)))
        self.assertEqual(got[0], [["a"], [], []])          # the first instance takes it; a browser watch takes none
        self.assertEqual(got[1], ["b", "c"])
        self.assertEqual(got[2], ["Den"])
        self.assertEqual(got[3], [["Den", True], ["Porch", False]])
        both = [{"channel_id": 1, "watchers": [{"name": "Den"}, {"name": "Porch"}], "clients": [{}]}] * 2
        self.assertEqual(run(fns + "console.log(JSON.stringify(countViewers(%s, [{}], %s)))"
                             % (json.dumps(both), json.dumps(dvr))), 5)   # 2 on the channel, 2 other plays, 1 direct

    def antenna_fns(self):
        js = source("status.js")
        return ("".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0) for n in
                        ("tunerKey", "joinPlays", "groupPlays", "viewerRows", "countViewers")))

    def test_channels_viewers_of_one_antenna_channel_share_a_card(self):
        plays = [{"key": k, "kind": "live", "device_id": "107AD491", "channel": c, "client": n}
                 for k, c, n in (("a", "11.1", "Den"), ("b", "11.1", "Loft"), ("c", "2.1", "Porch"))]
        other = [{"key": "r", "kind": "recording", "device_id": "107AD491", "channel": "11.1"},
                 {"key": "w", "kind": "live", "device_id": "", "channel": "11.1"},
                 {"key": "x", "kind": "live", "device_id": "", "channel": "11.1"}]
        got = run(self.antenna_fns() + "console.log(JSON.stringify([groupPlays(%s).map((g) => g.map((d) => d.key)),"
                  " countViewers([], [], %s)]))" % (json.dumps(plays + other), json.dumps(plays[:2])))
        self.assertEqual(got, [[["a", "b"], ["c"], ["r"], ["w"], ["x"]], 2])

    def test_a_coax_app_and_a_channels_viewer_of_one_antenna_channel_count_two(self):
        play = {"key": "a", "kind": "live", "device_id": "107AD491", "channel": "11.1", "client": "Den"}
        app = {"channel_id": 5, "stream_id": "107AD491/11.1", "clients": [{"ip": "192.168.1.30"}]}
        # after a failover the tuned id is the old one: the playing feed says what is on now
        moved = {"channel_id": 6, "stream_id": "900", "clients": [{"ip": "192.168.1.31"}],
                 "feeds": [{"stream_id": "900"}, {"stream_id": "107AD491/11.1", "playing": True}]}
        for session in (app, dict(app, kind="watch"), moved):
            got = run(self.antenna_fns() + "const s = %s, d = [%s]; const j = joinPlays([s], d);"
                      "console.log(JSON.stringify([j.left.length, viewerRows(s, j.mine[0]).map((r) => r.c.ip || r.c.name),"
                      " countViewers([s], [], d)]))" % (json.dumps(session), json.dumps(play)))
            self.assertEqual(got, [0, [session["clients"][0]["ip"], "Den"], 2], session)
        # two apps, two instances: the plays land on the first, and the second's app still counts
        other = dict(app, clients=[{"ip": "192.168.1.32"}])
        got = run(self.antenna_fns() + "console.log(JSON.stringify(countViewers([%s, %s], [], [%s])))"
                  % (json.dumps(app), json.dumps(other), json.dumps(play)))
        self.assertEqual(got, 3)

    def test_an_app_beside_a_dvr_play_of_its_tuner_channel_counts_two(self):
        play = {"key": "a", "kind": "live", "coax_id": 5, "client": "Den"}
        app = {"channel_id": 5, "direct_play": True, "clients": [{"ip": "192.168.1.30"}]}
        got = run(self.antenna_fns() + "const s = %s, d = [%s]; const j = joinPlays([s], d);"
                  "console.log(JSON.stringify([j.left.length, viewerRows(s, j.mine[0]).map((r) => r.c.ip || r.c.name),"
                  " countViewers([s], [], d)]))" % (json.dumps(app), json.dumps(play)))
        self.assertEqual(got, [0, ["192.168.1.30", "Den"], 2])
        # two instances of Channels DVR's own connection: the plays name both people, the connections add none
        conn = {"channel_id": 5, "clients": [{"ip": "172.18.0.1"}]}
        got = run(self.antenna_fns() + "console.log(JSON.stringify(countViewers([%s, %s], [], [%s, %s])))"
                  % (json.dumps(conn), json.dumps(conn), json.dumps(play), json.dumps(dict(play, key="b", client="Loft"))))
        self.assertEqual(got, 2)

    def test_signal_badge(self):
        fn = re.search(r"^function signalBadge\(.*?^}\n", source("status.js"), re.S | re.M).group(0)
        good = {"strength": 100, "quality": 73, "symbol": 100, "recent_err": None}
        why = "Channels DVR plays this antenna channel itself, so coax cannot switch it."
        got = run("const esc = (s) => String(s);" + fn + "console.log(JSON.stringify([signalBadge(%s), signalBadge(%s, %s),"
                  " signalBadge(%s, %s), signalBadge(null), signalBadge(%s)]))"
                  % (json.dumps(good), json.dumps(dict(good, symbol=89)), json.dumps(why),
                     json.dumps(dict(good, recent_err=20)), json.dumps(why),
                     json.dumps(dict(good, symbol=90, recent_err=19))))
        self.assertIn('<span class="badge"', got[0])
        self.assertIn("Signal 100% · Quality 73% · No errors", got[0])
        for warn in got[1:3]:
            self.assertIn("badge-warn", warn)
            self.assertIn("Signal errors", warn)
            self.assertIn(why, warn)
            self.assertNotIn("No errors", warn)
        self.assertEqual(got[3], "")
        self.assertIn("No errors", got[4])

    def test_dvr_network_details_follow_each_viewer_when_the_card_joins(self):
        js = source("status.js")
        fns = self.antenna_fns() + "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0)
                                        for n in ("viewerAbout", "coaxDevice", "viewerHtml", "signalBadge", "dvrInner"))
        stubs = ui_esc() + "const placeName = n => n.city, KIND = {};" + "".join(
            "const %s = () => '';" % n for n in ("icon", "brandIcon", "logo", "art", "dvrArt", "progressHtml",
                                                   "playBadges", "epLine", "flag", "dvrStopButton"))
        got = run(stubs + fns + """
            const s = {channel_id: 12, clients: [{ip: '172.21.0.1'}]};
            const plays = [1,2,3,4].map(i => ({kind:'live', client:'Room '+i, channel:'1111', coax_id:12,
                ip:'192.0.2.'+i, location:{org:'AS123 ISP '+i, city:'City '+i}}));
            const j = joinPlays([s], plays);
            console.log(JSON.stringify([j.left.length, countViewers([s], [{}], plays),
                viewerRows(s, j.mine[0]).map(viewerHtml).join(''), dvrInner(plays), dvrInner(plays.slice(0,1)), dvrInner([{kind:"live",channel:"1"}])]));
        """)
        self.assertEqual(got[:2], [0, 5])
        for html in got[2:4]:
            self.assertNotIn("172.21.0.1", html)
            for i in range(1, 5):
                self.assertEqual(html.count(f"ISP {i}"), 1)
                self.assertEqual(html.count(f"City {i}"), 1)
        self.assertEqual(got[4].count('class="viewer-row"'), 1)
        self.assertIn("192.0.2.1", got[4])
        self.assertIn("ISP 1", got[4])
        self.assertIn("City 1", got[4])
        self.assertIn("Unknown device", got[5])
        self.assertNotIn("dvr-device-link", got[5])

    def test_coax_shows_reported_network_and_playback_beside_the_viewer(self):
        js = source("status.js")
        fns = re.search(r"^const playBadges = .*?;\n", js, re.S | re.M).group(0)
        fns += re.search(r"^const APP_STATES = .*?^function appPlayHtml.*?^}\n", js, re.S | re.M).group(0)
        fns += "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0)
                       for n in ("coaxDevice", "viewerHtml", "viewerAbout"))
        html = run(ui_esc() + fns + """
            const flag = () => "", icon = flag, placeName = loc => loc.city, fmtRate = n => n / 1e6 + " Mbps";
            const c = {ip:"10.0.0.1", viewer_ip:"8.8.8.8", location:{org:"AS123 Example ISP",city:"Portland"},
                       delivery:"transcode", resolution:"720p",
                       app:{user:"Sam",device:"Den TV",state:"playing",height:720,fps:30,quality:{br:2500}}};
            console.log(JSON.stringify(viewerHtml({c})));
        """)
        for text in ("Sam", "Den TV", "8.8.8.8", "Example ISP", "Portland", ">transcode<", ">720p<", "30 fps", "2.5 Mbps"):
            self.assertIn(text, html)
        self.assertEqual(html.count("720p"), 1)
        self.assertNotIn("10.0.0.1", html)
        self.assertNotIn(">Channels<", html)

    def test_stop_labels_describe_the_affected_stream(self):
        fn = re.search(r"^function stopChannelButton\(.*?^}\n", source("status.js"), re.S | re.M).group(0)
        got = run(ui_esc() + fn + """
            console.log(JSON.stringify([stopChannelButton({}, 1), stopChannelButton({}, 2), stopChannelButton({}, 2, true)]));
        """)
        for html, label in zip(got, ("Stop stream", "Stop stream for all", "Stop shared stream")):
            self.assertIn(">" + label + "</button>", html)

    def test_channels_label_and_individual_coax_stop(self):
        js = source("status.js")
        fns = "".join(re.search(r"^(?:async )?function %s\(.*?^}\n" % n, js, re.S | re.M).group(0)
                      for n in ("coaxDevice", "viewerHtml", "onStop"))
        got = run(ui_esc() + fns + """
            const icon = () => "", viewerAbout = icon, appPlayHtml = icon, sameStop = icon, poll = icon, toast = icon;
            const confirmDialog = async opts => { action = opts.confirm; return true; };
            const api = {stopStream: async b => { sent = b; }};
            let sent, action;
            const channels = viewerHtml({c:{name:"Den"}});
            const home = viewerHtml({c:{app:{user:"default 2", viewer_user:"home-user"}}});
            const named = viewerHtml({c:{viewer_user:"Sam", viewer_id:"abc"}});
            const dataset = Object.fromEntries([...named.matchAll(/data-([a-z]+)="([^"]*)"/g)].map(m => m.slice(1)));
            onStop({dataset}).then(() => console.log(JSON.stringify([channels,home,named,sent,action])));
        """)
        self.assertIn(">Channels<", got[0])
        self.assertIn(">home-user<", got[1])
        self.assertNotIn("data-stop=", got[1])
        self.assertIn(">Sam<", got[2])
        self.assertNotIn(">Channels<", got[2])
        self.assertEqual(got[3], {"type": "viewer", "viewer_id": "abc"})
        self.assertEqual(got[4], "Disconnect viewer")

    def test_a_shared_antenna_card_has_a_row_and_a_stop_per_viewer(self):
        js = source("status.js")
        fns = "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0)
                      for n in ("coaxDevice", "viewerHtml", "signalBadge", "dvrInner"))
        stubs = ("const esc = (s) => String(s); const epLine = () => ''; const KIND = {};"
                 + "".join("const %s = () => '';" % n for n in (
                     "icon", "brandIcon", "logo", "art", "dvrArt", "progressHtml", "playBadges", "viewerAbout", "fmtDuration"))
                 + "const dvrStopButton = (x) => `<button data-dvr-stop=\"${x.key}\">Stop</button>`;")
        sig = {"strength": 100, "quality": 73, "symbol": 100, "recent_err": 0}
        plays = [{"key": k, "kind": "live", "client": k, "ip": "192.168.1.4", "signal": sig} for k in ("Den", "Loft")]
        got = run(stubs + fns + "console.log(JSON.stringify([dvrInner(%s), dvrInner(%s)]))"
                  % (json.dumps(plays), json.dumps([dict(plays[0], signal=dict(sig, symbol=72))])))
        self.assertEqual(got[0].count('class="viewer-row"'), 2)
        self.assertEqual(got[0].count("data-dvr-stop="), 2)
        self.assertEqual(got[0].count("No errors"), 1)
        self.assertIn("2 viewers", got[0])
        self.assertIn("Signal errors", got[1])
        self.assertIn('title="Channels DVR plays this antenna channel itself, so coax cannot switch it."', got[1])

    def test_providers_list_the_antenna_signal_per_channel(self):
        fn = re.search(r"^function signalHtml\(.*?^}\n", source("providers.js"), re.S | re.M).group(0)
        stubs = "const esc = (s) => String(s).replaceAll('<', '&lt;'); const fmtInt = (n) => n;"
        figures = {"D/11.1": {"strength": 100, "quality": 73, "low": 63, "avg": 74, "errors_pct": 0.5, "name": "Cat <TV>"},
                   "D/2.1": {"strength": 61, "quality": 100, "low": 99, "avg": 100, "errors_pct": 0},
                   "D/36.2": {"low": 40, "avg": 50}}
        got = run(stubs + fn + "console.log(JSON.stringify([signalHtml(%s), signalHtml({}), signalHtml(undefined)]))"
                  % json.dumps(figures))
        self.assertIn("<details", got[0])
        self.assertNotIn(" open", got[0])
        self.assertIn("3 channels", got[0])
        self.assertLess(got[0].index(">2.1<"), got[0].index(">11.1<"))
        for part in ("Cat &lt;TV>", "Strength 100% · Quality 73%", "7-day quality: lowest 63%, average 74%",
                     "errors 0.5% of the time"):
            self.assertIn(part, got[0])
        self.assertNotIn("errors 0% of", got[0])
        self.assertNotIn("undefined", got[0])
        self.assertEqual(got[1:], ["", ""])
        self.assertNotIn(">D<", got[0])   # one tuner: the number is enough
        two = run(stubs + fn + "console.log(JSON.stringify(signalHtml(%s)))"
                  % json.dumps({"AAA/2.1": {"quality": 1}, "BBB/2.1": {"quality": 2}}))
        for device in ("AAA", "BBB"):
            self.assertIn("2.1 <span class=\"faint\">%s</span>" % device, two)

    def test_status_card_lists_only_the_playing_stream_until_opened(self):
        js = source("status.js")
        feeds = re.search(r"^function feedsHtml\(.*?^}\n", js, re.S | re.M).group(0)
        stubs = "const esc = (s) => String(s); const icon = () => ''; const timeLeft = () => '';"
        s = lambda i, **k: {"provider": "p", "provider_name": "P", "stream_id": str(i), "name": "S%d" % i, **k}
        got = run(stubs + feeds + "console.log(JSON.stringify([%s, %s, %s].map((f) => feedsHtml({channel_id: 1, feeds: f}))))"
                  % (json.dumps([s(1), s(2, playing=True), s(3)]), json.dumps([s(1), s(2)]), json.dumps([s(1, playing=True)])))
        self.assertIn('class="feeds collapsed"', got[0])
        self.assertIn("2 more", got[0])
        self.assertEqual(re.findall(r'class="feed\b( cur)?', got[0]), ["", " cur", ""])   # the playing one stays
        self.assertEqual(re.findall(r'class="feed\b( cur)?', got[1]), [" cur", ""])       # nothing playing yet: the first
        self.assertNotIn("collapsed", got[2])                                            # one stream: nothing to open
        self.assertNotIn("data-feeds-toggle", got[2])

    def test_stop_on_a_watch_card_sends_its_id_and_talks_about_the_browser(self):
        js = source("status.js")
        button = re.search(r"^function stopChannelButton\(.*?^}\n", js, re.S | re.M).group(0)
        stop = re.search(r"^async function onStop\(.*?^}\n", js, re.S | re.M).group(0)
        stubs = ("const esc = (s) => String(s); const sent = []; let asked = null;"
                 "const confirmDialog = async (o) => { asked = o; return true; };"
                 "const api = { stopStream: async (b) => { sent.push(b); return { ok: true }; } };"
                 "const toast = () => {}; const toastError = () => {}; const sameStop = () => null; const poll = () => {};"
                 "function asButton(html) { const dataset = {};"
                 "  for (const [, k, v] of html.matchAll(/data-([a-z]+)=\"([^\"]*)\"/g)) dataset[k] = v;"
                 "  return { dataset, disabled: false }; }")
        watch = {"kind": "watch", "channel_id": "w1", "instance": 0, "channel": "Watch: Raccoon Network HD"}
        live = {"channel_id": 7, "instance": 1, "channel": "Cat Courtroom"}
        got = run(stubs + button + stop + "(async () => { const out = [];"
                  "for (const x of [%s, %s]) { asked = null; await onStop(asButton(stopChannelButton(x)));"
                  " out.push({ sent: sent[sent.length - 1], message: asked.message }); }"
                  "console.log(JSON.stringify(out)); })();" % (json.dumps(watch), json.dumps(live)))
        self.assertEqual(got[0]["sent"], {"type": "channel", "channel_id": "w1", "instance": 0})
        self.assertIn("browser", got[0]["message"])
        self.assertNotIn("Channels DVR", got[0]["message"])
        self.assertNotIn("recording", got[0]["message"])
        self.assertEqual(got[1]["sent"], {"type": "channel", "channel_id": "7", "instance": 1})
        self.assertIn("Channels DVR", got[1]["message"])

    def test_settings_can_remove_the_tsdb_key(self):
        js = source("settings.js")
        self.assertIn("data-tsdbclear", js)
        self.assertRegex(js, r"d\.thesportsdb_clear \? \{ thesportsdb_key: \"\" \}")    # empty = remove
        self.assertRegex(js, r"tsdbKey \? \{ thesportsdb_key: tsdbKey \}")                 # typed = replace; neither = keep

    def test_the_secure_address_card(self):
        js = source("settings.js")
        code = ui_esc() + js[js.index("const HS_STATE = "):js.index("async function loadHomeHttps")].replace("export function", "function")
        base = {"state": "off", "error": "", "note": "", "url": "", "hostname": "", "suggested": "coax-home.example.com", "address": "",
                "until": 0, "port": 7782, "token": True}
        on = dict(base, state="on", hostname="tv.example.com", url="https://tv.example.com:7782", address="192.168.1.50", until=1806246896)
        cases = [dict(base, token=False), base, on, dict(on, state="error", error="<b>no</b>"), dict(base, token=False, note="Delete it")]
        none, off, live, bad, note = run(code + "console.log(JSON.stringify(%s.map(homeHttpsForm)));" % json.dumps(cases))
        self.assertIn("Cloudflare account", none)
        self.assertNotIn("<input", none)
        self.assertIn('value="coax-home.example.com"', off)
        self.assertIn("What becomes public", off)
        self.assertNotIn("data-hsoff", off)
        self.assertIn('href="https://tv.example.com:7782"', live)
        self.assertIn("data-hsoff", live)
        self.assertIn("&lt;b&gt;no", bad)
        self.assertNotIn('href="https://tv', bad)
        self.assertIn("Delete it", note)
        no, yes = run(code + "console.log(JSON.stringify(['no', 'yes'].map((r) => homeHttpsStatus(%s, r))));" % json.dumps(on))
        self.assertIn("Port 7782 has to be published", no)
        self.assertIn("can open it", yes)

    def test_the_secure_address_card_shows_the_newest_answer(self):
        js = source("settings.js")
        code = js[js.index("let homeTimer = "):js.index('document.addEventListener("click"', js.index("function watchHomeHttps"))]
        out = run(ui_esc() + code.replace("export function", "function") + '''
const body = { innerHTML: "" }, status = { isConnected: true }, root = { isConnected: true }, location = { protocol: "https:" };
const $ = (id) => id === "#hsBody" ? body : id === "#hsStatus" ? status : null;
const document = { activeElement: null }, asked = [], timers = [];
const api = { homeHttps: () => new Promise((ok, no) => asked.push({ ok, no })) };
globalThis.setTimeout = (fn, ms) => timers.push({ fn, ms }); globalThis.clearTimeout = () => {};
const tick = async () => { for (let i = 0; i < 9; i++) await null; };
const state = (s, error = "") => ({ state: s, error, note: "", url: "", hostname: "tv.example.com", token: true, until: 1, port: 7782 });
const shown = () => (body.innerHTML.match(/<\\/span>(On|Off|Error|Getting ready)</) || [])[1] || body.innerHTML;
(async () => {
  const seen = [];
  loadHomeHttps(); loadHomeHttps();
  asked[1].ok(state("error", "no")); await tick(); seen.push(shown());
  asked[0].ok(state("off")); await tick(); seen.push(shown());               // the older answer comes last
  loadHomeHttps(); loadHomeHttps();
  asked[3].ok(state("error", "no")); asked[2].no(new Error("late")); await tick(); seen.push(shown());
  const wait = timers.at(-1); seen.push(wait.ms);                             // an error is looked at again
  wait.fn(); await tick(); asked[4].ok(state("starting")); await tick(); seen.push(shown(), timers.at(-1).ms);
  timers.at(-1).fn(); await tick(); asked[5].no(new Error("lost")); await tick(); seen.push(shown());   // asked again
  timers.at(-1).fn(); await tick(); asked[6].ok(state("on")); await tick(); seen.push(shown(), asked.length, timers.length);
  console.log(JSON.stringify(seen));
})();''')
        self.assertEqual(out, ["Error", "Error", "Error", 15000, "Getting ready", 2000, "Getting ready", "On", 7, 4])

    def test_an_empty_measure_interval_saves_the_default(self):
        # Clearing "Measure every (minutes)" must save the server's default, not a far shorter interval that logs in
        # to every panel from every exit many times more often.
        from app import egress
        line = re.search(r"^\s*interval_minutes: (Number\(d\.egress\.interval_minutes\) \|\| \d+),$",
                         source("settings.js"), re.M).group(1)
        got = run("const d = { egress: { interval_minutes: '' } }; console.log(JSON.stringify(%s));" % line)
        self.assertEqual(got, egress.default_settings()["interval_minutes"])

    # ---- FastChannels (Providers page and stream warnings)
    PROVIDER_STUBS = ("const esc = (s) => String(s); const icon = () => ''; const fmtInt = String; const fmtAgo = () => 'now';"
                      "const switchHtml = () => ''; const signalHtml = () => '';")

    def provider_card(self, provider):
        fn = re.search(r"^function cardHtml\(.*?^}\n", source("providers.js"), re.S | re.M).group(0)
        redact = re.search(r"^const redact = .*?^};", source("providers.js"), re.S | re.M).group(0)
        return run(self.PROVIDER_STUBS + redact + fn + "console.log(JSON.stringify(cardHtml(%s)))" % json.dumps(provider))

    def fc_provider(self, **extra):
        return dict({"id": "p9", "name": "FastChannels", "type": "fastchannels", "server": "http://fc:5523", "format": "hls",
                     "enabled": True, "lines": [{"id": "l1", "max_streams": 0}], "groups": [], "refresh_hours": 24,
                     "catalog": {"fetched_at": 1, "streams": 3, "groups": 1}, "refresh": {}}, **extra)

    def test_fc_card_badge_and_sync_line(self):
        html = self.provider_card(self.fc_provider(fc_sync={"at": 1, "error": "", "enabled": 2, "disabled": 0, "owned": 7}))
        self.assertIn(">FastChannels</span>", html)
        self.assertNotIn(">Xtream</span>", html)
        self.assertIn("7 channels turned on in FastChannels", html)

    def test_fc_card_shows_the_sync_error_as_a_warning(self):
        html = self.provider_card(self.fc_provider(fc_sync={"at": 1, "error": "FastChannels answered 503", "enabled": 0,
                                                            "disabled": 0, "owned": 7}))
        self.assertIn("FastChannels answered 503", html)
        self.assertNotIn("turned on in FastChannels", html)
        self.assertIn("var(--warn)", html)

    def test_fc_card_names_a_source_with_a_problem(self):
        card = lambda **extra: self.provider_card(self.fc_provider(
            fc_sync={"at": 1, "error": "", "enabled": 0, "disabled": 0, "owned": 7}, **extra))
        html = card(source_errors={"Roku": "HTTP 403"})
        self.assertIn(">Roku: HTTP 403</div>", html)
        self.assertIn("7 channels turned on in FastChannels", html)
        self.assertNotIn("Roku", card() + card(source_errors={}))
        self.assertRegex(source("providers.js"), r">\$\{esc\(source\)\}: \$\{esc\(error\)\}")

    def test_a_tuner_used_through_channels_dvr_says_so(self):
        tuner = self.fc_provider(type="hdhomerun", name="Antenna", server="http://192.168.1.50")
        self.assertIn("Used through Channels DVR", self.provider_card(dict(tuner, via_dvr=True)))
        self.assertNotIn("Used through Channels DVR", self.provider_card(dict(tuner, via_dvr=False)))

    def test_no_tuner_transcode_warning(self):
        self.assertNotIn("hdhrWarn", source("settings.js"))
        self.assertNotIn("data-hdhrwarn", source("settings.js"))

    def test_quality_limits_keep_one_saved_through_the_api(self):
        src = source("settings.js")
        fn = re.search(r"^const QUALITY = .*?^}\n", src, re.S | re.M).group(0)
        chosen = lambda limit: run("const esc = String;" + fn + """const o = [...qualityOptions(%s).matchAll(/value="(.*?)" (selected)?>(.*?)</g)];
            console.log(JSON.stringify([o.length, o.filter((m) => m[2]).map((m) => [m[1], m[3]])]))""" % json.dumps(limit))
        self.assertEqual(chosen(None), [11, [["", "No limit"]]])
        self.assertEqual(chosen({"max_height": 720}), [11, [["max_height:720", "720p"]]])
        self.assertEqual(chosen({"max_kbps": 2500}), [12, [["max_kbps:2500", "2.5 Mbps"]]])

    def test_a_page_left_open_saves_only_the_quality_limit_it_changed(self):
        """The page's real save(): Away is set on another page while this one is open."""
        src = source("settings.js")
        part = lambda first: re.search(r"^%s.*?^}\n" % re.escape(first), src, re.S | re.M).group(0)
        got = run("""
            const root = null, none = () => {}, stored = { home: null, away: null }, sent = [], selects = { home: {}, away: {} };
            const ads = ["live", "replay"].map(key => ({ dataset: { ads: key } }));
            const $ = (q) => selects[/quality="(.*)"/.exec(q)?.[1]] || null, $$ = (q) => q === "[data-quality]" ? Object.values(selects) : q === "[data-ads]" ? ads : [];
            const esc = String, can = () => true, toast = none, keyHint = none, keySaved = none, jfKeySaved = none, jfSignedIn = none;
            const [invalidate, reloadDvrAdminIfDestChanged, drawSave, loadPlexStatus, loadJellyfinStatus, loadEmbyStatus, drawGuide] = Array(7).fill(none);
            const warnAt = (...x) => { throw new Error(x.join()); }, toastError = (_t, e) => { throw e; }, location = { port: "" };
            const policy = { live: "player", replay: "offer" }, policies = [];
            const config = () => ({ quality: structuredClone(stored), ad_policy: { ...policy } });
            const api = { putConfig: async (body) => { sent.push(body.quality); policies.push(body.ad_policy); locked.push(selects.home.disabled && selects.away.disabled && ads.every(c => c.disabled));
              if (fail) throw new Error("refused"); Object.assign(policy, body.ad_policy); Object.assign(stored, body.quality); return config(); } };
            let cfg = config(), dirty, tab = "", fail = false;
            const locked = [];
            """ + re.search(r"^const fixUrl = .*?^}\n", src, re.S | re.M).group(0)
            + "".join(part("function %s(" % f) for f in ("sourceOut", "accessOf", "qualityOf", "adPolicyOf")) + part("const QUALITY = ") + part("async function save(") + """
            const page = { base_url: "http://192.168.1.5:7780", dvr: "", xmltv_sources: [], regions: [], zap2it: [], backups: {}, egress: {},
              jellyfin: { url: "" }, emby: { url: "" }, ...accessOf(cfg), quality: config().quality, ad_policy: adPolicyOf(cfg) };
            let draft = page;
            (async () => {
              stored.away = { max_kbps: 4000 };                    // another page
              draft.quality.home = { max_height: 720 };
              policy.live = "switch";
              draft.ad_policy.replay = "skip";
              await save();
              const shown = { ...draft.quality, away_shown: selects.away.innerHTML };
              stored.home = { max_height: 480 };                   // and again
              await save();                                        // nothing changed here
              draft.quality.away = null;
              await save();
              fail = true;
              draft.ad_policy.live = ads[0].value = "mute";
              await save().catch(() => {});
              console.log(JSON.stringify({ sent, stored, shown, locked, policy, policies, ads, draftPolicy: draft.ad_policy, open: ads.every(c => !c.disabled) && !selects.home.disabled && !selects.away.disabled }));
            })();""")
        self.assertEqual(got["policies"], [{"replay": "skip"}, None, None, {"live": "mute"}])
        self.assertEqual(got["draftPolicy"], {"live": "mute", "replay": "skip"})
        self.assertEqual([c["value"] for c in got["ads"]], ["mute", "skip"])
        self.assertEqual(got["policy"], {"live": "switch", "replay": "skip"})
        self.assertEqual(got["sent"], [{"home": {"max_height": 720}}, {}, {"away": None}, {}])
        self.assertEqual((got["locked"], got["open"]), ([True] * 4, True))     # no choice is lost to the answer
        self.assertEqual(got["stored"], {"home": {"max_height": 480}, "away": None})
        self.assertEqual((got["shown"]["home"], got["shown"]["away"]), ({"max_height": 720}, {"max_kbps": 4000}))
        self.assertIn('value="max_kbps:4000" selected', got["shown"]["away_shown"])

    def test_cards_have_priority_arrows(self):
        html = self.provider_card(self.fc_provider())
        self.assertIn('data-act="up" aria-label="Move FastChannels up in Auto-match priority"', html)
        self.assertIn('data-act="down" aria-label="Move FastChannels down in Auto-match priority"', html)

    def test_a_load_started_before_a_move_never_shows_the_old_order(self):
        src = source("providers.js")
        self.assertIn("loadGen = 0", src)   # the harness declares it too
        fns = "".join(re.search(r, src, re.S | re.M).group(0) for r in (
            r"^async function load\(.*?^}\n", r"^function render\(.*?^}\n", r"^let moving = false;\nasync function move\(.*?^}\n"))
        script = """
let root = {}, providers = [], loadGen = 0;
const list = { innerHTML: "" };
const $ = (sel) => (sel === "#pList" ? list : null);
const CSS = { escape: String }; const cardHtml = (p) => p.id + ","; const emptyState = () => "";
const toastError = () => {}; const invalidate = () => {};
let server = ["a", "b"]; const waiting = [];
const api = {
  listProviders: () => { const snap = server.map((id) => ({ id })); return new Promise((ok) => waiting.push(() => ok(snap))); },
  reorderProviders: async (ids) => { server = ids; },
};
const tick = () => new Promise((ok) => setTimeout(ok, 0));
""" + fns + """
(async () => {
  const first = load(); await tick(); waiting.shift()();     // the page's own load
  await first;
  const stale = load(); await tick();                        // a Refresh's load, still waiting with a, b
  const moved = move(providers[1], -1); await tick();
  for (let i = 0; i < 20 && waiting.length < 2; i++) await tick();
  if (waiting.length > 1) waiting.pop()();                   // the move's own load (if any) answers first
  waiting.shift()(); await stale; await moved; await tick();      // then the stale one
  console.log(JSON.stringify({ shown: list.innerHTML, ids: providers.map((p) => p.id) }));
})();"""
        got = run(script)
        self.assertEqual(got, {"shown": "b,a,", "ids": ["b", "a"]})

    def test_other_cards_have_no_fc_sync_line(self):
        html = self.provider_card(dict(self.fc_provider(), type="xtream"))
        self.assertIn(">Xtream</span>", html)
        self.assertNotIn("turned on in FastChannels", html)

    def test_provider_dialog_hides_transcode_on_input_for_tuners(self):
        src = source("providers.js")
        self.assertIn('data-tcfield><span data-tcinput>', src)
        self.assertIn('$("[data-tcfield]", el).style.display = d.type === "hdhomerun" || d.type === "dvrhdhr" ? "none" : "";', src)

    def test_provider_dialog_has_a_fastchannels_type_with_one_url_field(self):
        src = source("providers.js")
        fn = re.search(r"^function editModal\(.*?^}\n", src, re.S | re.M).group(0)
        blank = re.search(r"^const ADDRESS_ONLY.*?^function bridgeRow\(.*?^}\n", src, re.S | re.M).group(0)
        script = (self.PROVIDER_STUBS + blank + fn + """
let body = ""; const openModal = (o) => { body = o.body; throw new Error("stop"); };
const p = %s; try { editModal(p); } catch (e) { if (e.message !== "stop") throw e; }
console.log(JSON.stringify(body));""")
        fc = run(script % json.dumps(self.fc_provider()))
        self.assertIn('data-type="fastchannels"', fc)
        self.assertIn(">FastChannels</button>", fc)
        self.assertIn('placeholder="http://host:5523"', fc)
        self.assertEqual(fc.count('id="fServer"'), 1)
        self.assertIn("data-add-bridge", fc)
        provider = self.fc_provider(bridges=[{"url": "http://wv/channels.m3u8", "max_streams": 8, "format": "auto"},
                                             {"url": "http://fc/mixed", "max_streams": 2, "format": "ts"}])
        form = run(script % json.dumps(provider))
        self.assertEqual(form.count("data-remove-bridge"), 2)
        self.assertIn('aria-label="Remove bridge 1"', form)
        self.assertIn('aria-label="Remove bridge 2"', form)
        self.assertIn('value="ts" selected', form)
        self.assertIn("http://wv/channels.m3u8", form)
        self.assertIn("http://fc/mixed", form)
        self.assertNotIn("mixed/channels.m3u8", form)
        html = self.provider_card(self.fc_provider(server="http://fc", bridges=[
            {"url": "http://fc/feeds/peacock/m3u/charon/mixed?token=secret"},
            {"url": "http://fc/feeds/sports/m3u/charon/mixed"},
            {"url": "http://fc/private-key/channels.m3u8"}]))
        self.assertIn("http://fc · peacock", html)
        self.assertIn("http://fc · sports", html)
        self.assertNotIn("secret", html)
        self.assertNotIn("private-key", html)
        # the dialog hides Xtream and M3U-only fields and the lines editor for this type
        self.assertIn("data-fc", fc)
        self.assertIn("[data-lines]", src)

    def test_bridge_card_only_names_feeds_under_the_configured_server(self):
        html = self.provider_card(self.fc_provider(server="https://fc/base/", bridges=[
            {"url": "https://fc:443/base/feeds/sports/m3u/charon/mixed?key=TEST_TOKEN"},
            {"url": "https://other.example/base/feeds/TEST_TOKEN/m3u/stream"},
            {"url": "https://feeds/TEST_TOKEN/m3u/stream"},
            {"url": "https://fc:5523/base/feeds/TEST_TOKEN/m3u/stream"},
            {"url": "http://fc/base/feeds/TEST_TOKEN/m3u/stream"},
            {"url": "https://fc/elsewhere/feeds/TEST_TOKEN/m3u/stream"},
            {"url": "https://[bad/feeds/TEST_TOKEN/m3u/stream"}]))
        self.assertIn(" · sports", html)
        self.assertIn("https://other.example", html)
        self.assertNotIn("TEST_TOKEN", html)

    def test_bridge_editor_add_remove_and_collect(self):
        src = source("providers.js")
        click = src[src.index('    if (e.target.closest("[data-add-bridge]"))'):src.index('    const t = e.target.closest("[data-type]")')]
        collect = src[src.index('$$("[data-bridge]", el).map'):src.index(' } : {}),', src.index('$$("[data-bridge]", el).map'))]
        row = re.search(r"^function bridgeRow\(.*?^}\n", src, re.S | re.M).group(0)
        result = run(self.PROVIDER_STUBS + row + """
let focus = "", rows = [];
const el = {}, add = {focus: () => focus = "add"};
const list = {
  get childElementCount() { return rows.length; },
  get lastElementChild() { return rows.at(-1); },
  insertAdjacentHTML(_, html) {
    const index = rows.length;
    const input = {value: "http://host/" + index, focus: () => focus = input.value};
    const button = {setAttribute: (_, label) => button.label = label};
    rows.push({button, querySelector: () => input, "[data-url]":input, "[data-format]":{value:"ts"},
      "[data-tunes]":{value:"2"}, remove() { rows.splice(rows.indexOf(this), 1); },
      get nextElementSibling() {return rows[rows.indexOf(this)+1];}});
  }
};
const $ = (sel, node) => sel === "#fBridges" ? list : sel === "[data-add-bridge]" ? add : node[sel];
const $$ = (sel) => sel === "[data-bridge]" ? rows : rows.map(r => r.button);
function press(action) {
  const e = {target:{closest: sel => sel === "[data-bridge]" ? rows[0] : sel === "[data-"+action+"-bridge]"}};
""" + click + """
}
press("add"); press("add"); press("remove");
const data = """ + collect + """;
const kept = [focus, rows[0].button.label, data];
press("remove");
console.log(JSON.stringify([...kept,focus]));
""")
        self.assertEqual(result, ["http://host/1", "Remove bridge 1",
                                  [{"url": "http://host/1", "max_streams": 2, "format": "ts"}], "add"])


    def test_running_refresh_has_no_stream_count(self):
        fn = re.search(r"^function drawRefresh\(.*?^}\n", source("status.js"), re.S | re.M).group(0)
        html = run(self.PROVIDER_STUBS + "const el = {}, root = {}, $ = () => el;" + fn +
                   'drawRefresh({p1:{provider:"p1",state:"running"}});console.log(JSON.stringify(el.innerHTML));')
        self.assertIn("Reading catalog", html)
        self.assertNotIn("undefined streams", html)

    def test_skipped_address_warning_on_refresh_and_test(self):
        src = source("providers.js")
        helper = re.search(r"^function skippedAddresses\(.*?^}\n", src, re.S | re.M).group(0)
        test = re.search(r"^function showTest\(.*?^}\n", src, re.S | re.M).group(0)
        self.PROVIDER_STUBS += helper
        p = self.fc_provider(type="m3u", refresh={"skipped_invalid": 3})
        self.assertIn("Skipped 3 invalid stream addresses", self.provider_card(p))
        p["refresh"] = {}
        self.assertNotIn("Skipped", self.provider_card(p))
        message = run(self.PROVIDER_STUBS + test + """
const toast = (_, text) => console.log(JSON.stringify(text));
showTest({ok:true, streams:4, skipped_invalid:1});
""")
        self.assertIn("Skipped 1 invalid stream address", message)

    def test_provider_address_hides_credentials_and_query(self):
        fn = re.search(r"^const redact = .*?^};", source("providers.js"), re.S | re.M).group(0)
        self.assertEqual(run(fn + 'console.log(JSON.stringify(redact("http://user:pass@host:80/feed?token=secret")))'),
                         "http://host:80")

    def test_refresh_after_bridge_edits(self):
        src = source("providers.js")
        fn = re.search(r"^function bridgeRefreshNeeded\(.*?^}\n", src, re.S | re.M).group(0)
        self.assertIn("if (bridgeRefreshNeeded(p, b))", src)
        self.assertEqual(run(fn + """
const p = {server:"http://fc", bridges:[{url:"http://wv", max_streams:8, format:"auto"}]};
console.log(JSON.stringify([p, {...p, bridges:[]}, {...p, server:"http://moved"},
  {...p, bridges:[{...p.bridges[0],format:"ts"}]}, {...p, bridges:[...p.bridges, {url:"http://extra"}]},
  {...p, bridges:[{...p.bridges[0],max_streams:2}]}, {server:p.server}].map(b => bridgeRefreshNeeded(p,b))));
"""), [False, True, True, True, True, False, False])

        self.assertEqual(run(fn + """
const p = {server:"http://fc", bridges:[], external_token:"masked", external_mixed:true};
console.log(JSON.stringify([p, {...p, external_token:"new"}, {...p, external_token:""},
  {...p, external_mixed:false}].map(b => bridgeRefreshNeeded(p,b))));
"""), [False, True, True, True])

    def test_fc_stream_pill_text_and_escaping(self):
        fn = re.search(r"^const fcPill = .*?;\n", source("channels.js"), re.S | re.M).group(0)
        got = run("const icon = () => ''; const esc = (s) => String(s).replace(/</g, '&lt;');" + fn +
                  "console.log(JSON.stringify([fcPill({fc_state: 'pending review'}), fcPill({fc_state: ''}), fcPill({}), fcPill({fc_state: '<b>'})]))")
        self.assertIn("pending review", got[0])
        self.assertIn("badge-warn", got[0])
        self.assertEqual(got[1:3], ["", ""])
        self.assertIn("&lt;b>", got[3])

    def test_stream_editor_counts_missed_checks(self):
        note = re.search(r"\$\{(s\.fc_missed \? .*? : \"\")\}</span></span>$", source("channels.js"), re.M).group(1)
        got = run("const esc = String; console.log(JSON.stringify([{fc_missed: 3}, {fc_missed: 1}, {}].map((s) => %s)))" % note)
        self.assertIn("missing from the source in the last 3 checks<", got[0])
        self.assertIn("missing from the source in the last check<", got[1])
        self.assertEqual(got[2], "")

    def test_timeline_text_is_escaped(self):
        self.assertIn('<span class="ev-x">${esc(e.text)}</span>', source("status.js"))

    def test_catalog_rows_and_stream_editor_use_the_fc_pill(self):
        src = source("channels.js")
        self.assertGreaterEqual(src.count("fcPill(s)"), 2)

    def test_an_event_channel_is_not_counted_as_unmatched(self):
        src = source("channels.js")
        grab = lambda pat: re.search(pat, src, re.S | re.M).group(0)
        pieces = "".join([grab(r"^const leftAsIs = .*?;$"), grab(r"^function guideNeed\(.*?^}\n"),
                          grab(r"^const hasGuide = .*?^};\n"), grab(r"^const unmatched = .*?;$"),
                          grab(r"^function currentGuide\(.*?^}\n"), grab(r"^const SOURCE_ONLY = .*?;$"),
                          grab(r"^const sourceOnly = .*?;$"), grab(r"^const sourceNote = .*?;$"),
                          grab(r"^function nameCellHtml\(.*?^}\n")])
        script = """
const S = { lineups: [], pending: new Map() };
const lineupsOf = () => []; const esc = (s) => String(s); const stationLabel = () => ''; const confidenceHtml = () => '';
const logo = () => ''; const cached = (x) => x; const icon = () => ''; const rowBadge = () => ''; const lineupCell = () => '';
const lineupName = (id) => id; const REASONS = {};
%s
const ev = { id: 1, name: "Slot", event: true, guide: { mode: "xmltv", xmltv_id: "" } };
const plain = { id: 2, name: "CNN", guide: { mode: "xmltv", xmltv_id: "" } };
console.log(JSON.stringify([unmatched(ev), unmatched(plain), currentGuide(ev), sourceOnly(ev), sourceOnly(plain),
                            sourceNote(ev), sourceNote(plain), nameCellHtml(ev, {}, null),
                            nameCellHtml(plain, {}, null)]));""" % pieces
        got = run(script)
        self.assertEqual(got[:2], [False, True])
        self.assertIn("XMLTV · event", got[2])
        self.assertIn(">Source only</button>", got[3])      # in no output: its games are game channels
        text = "Not sent to Channels DVR. Its games appear as game channels from the Sports page."
        self.assertIn('data-pop="Not sent to Channels DVR."', got[3])      # a pointer: the popover
        self.assertIn(">%s</div>" % text, got[5])                           # a tap: the same text under the name
        self.assertIn(" hidden>", got[5])
        self.assertEqual((got[4], got[6]), ("", ""))
        # The Source only tag sits right after the name button (a button: it opens the panel), before Edit.
        ev_html, plain_html = got[7], got[8]
        name_close = ev_html.index(">Slot</button>") + len(">Slot</button>")
        self.assertLess(name_close, ev_html.index("src-only"))
        self.assertLess(ev_html.index("src-only"), ev_html.index('data-act="edit"'))
        self.assertNotIn("src-only", plain_html)
        # Clicking the tag toggles the note under the name (onClick's source-note case). The click
        # target's act is read out of the rendered tag itself, and the note element is asserted
        # present in the render, so losing either attribute fails here (Round 16).
        act = re.search(r'class="[^"]*src-only[^"]*" data-act="([^"]+)"', ev_html)
        self.assertIsNotNone(act)
        self.assertIn('class="meta src-note"', ev_html)
        # Round 20/23: the Source only button's own tag starts collapsed, matching its hidden
        # note (not merely some aria-expanded="false" elsewhere in the row).
        tag = re.search(r'<button[^>]*src-only[^>]*>', ev_html)
        self.assertIsNotNone(tag)
        self.assertIn('aria-expanded="false"', tag.group(0))
        # Round 26: the rendered note itself starts hidden, and the click fixture starts from
        # that rendered state rather than assuming it.
        note_tag = re.search(r'<div class="meta src-note"([^>]*)>', ev_html)
        self.assertIsNotNone(note_tag)
        self.assertIn("hidden", note_tag.group(1))
        note_initial = "hidden" in note_tag.group(1)
        click = re.search(r"^async function onClick\(.*?^}\n", src, re.S | re.M).group(0)
        noted = run("""
const note = { hidden: %s };
const expanded = [];
const tr = { dataset: { id: "1" }, querySelector: (sel) => (sel === ".src-note" ? note : null) };
const a = { dataset: { act: %s }, closest: (sel) => (sel === "tr[data-id]" ? tr : null),
            setAttribute: (k, v) => expanded.push([k, v]) };
const t = { matches: () => false, closest: (sel) => (sel === "[data-act]" ? a : null) };
const chById = () => ({ id: 1 });
%s
(async () => { await onClick({ target: t });
  const first = [note.hidden, [...expanded]];
  await onClick({ target: t });
  console.log(JSON.stringify([first, note.hidden, expanded])); })();
""" % (json.dumps(note_initial), json.dumps(act.group(1)), click))
        # Round 19: the second click closes the note again and reports aria-expanded false.
        self.assertEqual(noted, [[False, [["aria-expanded", "true"]]], True,
                                 [["aria-expanded", "true"], ["aria-expanded", "false"]]])

    GROUPS_HARNESS = """
const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
const icon = () => ""; const fmtInt = (n) => String(n); const debounce = (f) => f;
const switchHtml = (n, c, label, attrs) => `<label class="switch"><input type="checkbox" ${c ? "checked" : ""} ${attrs}>${label}</label>`;
const checkHtml = (c, attrs) => `<span class="check"><input type="checkbox" ${c ? "checked" : ""} ${attrs}></span>`;
const calls = [], toasts = [], confirms = [];
let dryResult = { switch_to_xmltv: 0 }, answer = true, leagueCalls = 0, leaguesFail = false;
const LEAGUES = [{ id: "nfl", name: "NFL", source: "espn" }, { id: "tsdb:4328", name: \"English <Premier> League\", source: "tsdb" }];
api.getGroups = async () => (GROUPS);
api.eventLeagues = async () => { leagueCalls++; if (leaguesFail) throw new Error("boom"); return LEAGUES; };
const fetch = async (url, opts) => {
  const dry = url.endsWith("?dry_run=1");
  calls.push({ ...JSON.parse(opts.body), dry });
  return { ok: true, text: async () => JSON.stringify(dry ? dryResult : {}) };
};
const normalizeGroups = (d, p) => ({ groups: d.groups.map((x) => ({ name: x.name, count: x.count })), selected: new Set(d.groups.filter((x) => x.selected).map((x) => x.name)) });
const confirmDialog = async (o) => { confirms.push(o); return answer; };
const toast = (...a) => toasts.push(a); const toastError = (...a) => toasts.push(["ERR", String(a[1])]);
const invalidate = () => {}; const busy = (b, fn) => fn(); const load = async () => {};
const els = {};
const mk = (id) => (els[id] = els[id] || { innerHTML: "", textContent: "", value: "", scrollTop: 0, listeners: {}, addEventListener(t, f) { this.listeners[t] = f; } });
const m = { el: { }, close() {} };
m.el.querySelector = null;
const $ = (sel) => mk(sel);
const openModal = () => m;
"""

    def groups_script(self, groups, provider, steps):
        src = source("providers.js")
        body = re.search(r"^const SLOT_ZONES = .*?\Z", src, re.S | re.M).group(0)
        return (source("../api.js").replace("export ", "")
                + self.GROUPS_HARNESS.replace("GROUPS", json.dumps({"groups": groups}))
                + body + "(async () => { const p = %s;\nawait groupsModal(p);\n%s return out; })().then((out) => console.log(JSON.stringify(out)));"
                % (json.dumps(provider), steps))

    def test_groups_dialog_sends_event_groups(self):
        groups = [{"name": "PPV", "count": 5, "selected": True, "event": None},
                  {"name": "News", "count": 9, "selected": True, "event": None},
                  {"name": "Teams", "count": 2, "selected": True, "event": {"kind": "teams", "league": "nfl"}},
                  {"name": "Old", "count": 3, "selected": False, "event": {"kind": "slots", "zone": "UTC"}},
                  {"name": "Gone", "count": 4, "selected": True, "event": {"kind": "slots", "zone": "UTC"}}]
        steps = """
const list = els["#gList"];
list.listeners.change({ target: { dataset: { ev: "PPV" }, value: "slots" } });
const html = list.innerHTML;
await els["[data-save]"].onclick({ currentTarget: {} });
if (calls.length || !html.includes("Choose a time zone")) throw Error("Slots accepted without a zone");
list.listeners.change({ target: { dataset: { zone: "PPV" }, value: "America/Denver" } });
list.listeners.change({ target: { dataset: { g: "Gone" }, checked: false } });
list.listeners.change({ target: { dataset: { ev: "Teams" }, value: "off" } });
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { calls, html };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 4}, steps))
        self.assertEqual([c["dry"] for c in got["calls"]], [True, False])
        self.assertEqual(got["calls"][1]["groups"], ["PPV", "News", "Teams"])
        # Only what changed is sent: unchanged tags (selected or not) stay as the server has them.
        self.assertEqual(got["calls"][1]["event_groups"], {"PPV": {"kind": "slots", "zone": "America/Denver"}, "Teams": None})
        for label in ("Eastern", "Central", "Mountain", "Pacific", "UK", "Central Europe", "UTC"):
            self.assertIn(">%s<" % label, got["html"])
        self.assertNotIn("Event names update", got["html"])      # refresh every 4 hours: no hint

    def test_fastchannels_groups_dialog_saves_the_order_of_the_arrows(self):
        groups = [{"name": "Fubo TV", "count": 200, "selected": True, "event": None},
                  {"name": "Pluto TV", "count": 300, "selected": False, "event": None},
                  {"name": "ESPN", "count": 5, "selected": True, "event": None}]
        steps = """
const list = els["#gList"], move = (name, step) => list.listeners.click({ target: { closest: (s) => s === "[data-move]" ? { dataset: { name, move: String(step) } } : null } });
const html = list.innerHTML;
move("ESPN", -1);      // past Pluto TV, which is not selected
move("ESPN", -1);      // already first: nothing
move("Fubo TV", 1);    // already last of the selected: nothing
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { calls, html };"""
        got = run(self.groups_script(groups, {"id": "fc", "type": "fastchannels"}, steps))
        self.assertEqual(got["calls"][1]["groups"], ["ESPN", "Fubo TV"])
        self.assertEqual(got["html"].count("data-move="), 4)                 # the two selected groups only
        plain = run(self.groups_script(groups, {"id": "p1", "type": "xtream"}, "const out = { html: els['#gList'].innerHTML };"))
        self.assertNotIn("data-move=", plain["html"])

    def test_groups_dialog_use_fills_the_tag_and_never_a_zone_the_names_do_not_state(self):
        groups = [{"name": "PPV", "count": 5, "selected": True, "event": None,
                   "suggested": {"kind": "slots", "zone": "", "why": "5 of 5 names are event slots"}},
                  {"name": "Pass", "count": 5, "selected": True, "event": None,
                   "suggested": {"kind": "slots", "zone": "America/New_York", "why": "5 of 5 names are event slots"}},
                  {"name": "News", "count": 9, "selected": True, "event": None}]
        steps = """
const list = els["#gList"], use = (g) => list.listeners.click({ target: { closest: () => ({ dataset: { suggest: g } }) } });
const before = list.innerHTML;
use("PPV"); use("Pass");
await els["[data-save]"].onclick({ currentTarget: {} });           // PPV has no zone: refused
const refused = calls.length, hint = list.innerHTML.includes("Choose the time zone");
list.listeners.change({ target: { dataset: { g: "PPV" }, checked: false } });   // deselected: its unfinished tag is dropped
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { calls, before, refused, hint, toasts };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 4}, steps))
        self.assertEqual(got["before"].count("data-suggest="), 2)
        self.assertIn("times in Eastern", got["before"])
        self.assertEqual((got["refused"], got["hint"]), (0, True))
        self.assertIn("Choose a time zone", got["toasts"][0][1])
        self.assertEqual(got["calls"][1]["groups"], ["Pass", "News"])
        self.assertEqual(got["calls"][1]["event_groups"], {"Pass": {"kind": "slots", "zone": "America/New_York"}})

    def test_backup_confidence_respects_review_flag(self):
        fn = re.search(r"^function highBackup\(.*?^}\n", source("channels.js"), re.S | re.M).group(0)
        got = run("""
const HIGH = 85, pct = x => Math.round(x * 100);
%s
console.log(JSON.stringify([{score: .849, sure: false}, {score: .849}, {score: 1, sure: true}].map(highBackup)));""" % fn)
        self.assertEqual(got, [False, True, True])

    def test_held_suggestions_of_an_event_channel_are_dropped(self):
        fn = re.search(r"^function settleHeld\(.*?^}\n", source("channels.js"), re.S | re.M).group(0)
        got = run("""
const chans = { 1: { id: 1, event: true, streams: [] }, 2: { id: 2, streams: [] } };
const held = () => ({ guide: { cands: [{ station_id: "1" }] }, backups: [{ provider: "p1", stream_id: "9" }] });
const S = { pending: new Map([[1, held()], [2, held()]]), providers: [] };
const chById = (id) => chans[id], hasGuide = () => false, leftAsIs = () => false, refKey = (r) => r.provider + ":" + r.stream_id;
%s
settleHeld();
console.log(JSON.stringify([...S.pending.keys()]));""" % fn)
        self.assertEqual(got, [2])      # the ordinary channel keeps its station and backup suggestions

    def test_groups_dialog_hints_when_provider_refreshes_slowly(self):
        groups = [{"name": "PPV", "count": 5, "selected": True, "event": {"kind": "slots", "zone": "UTC"}}]
        steps = "const out = { html: els['#gList'].innerHTML };"
        for hours, hinted in ((24, True), (0, True), (4, False)):
            got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": hours}, steps))
            self.assertEqual("Event names update when the provider refreshes; every 4 hours or less keeps slots current."
                             in got["html"], hinted, hours)

    def test_groups_dialog_confirms_station_loss(self):
        groups = [{"name": "PPV", "count": 5, "selected": True, "event": {"kind": "slots", "zone": "UTC"}}]
        steps = """
dryResult = { switch_to_xmltv: 3 }; answer = false;
await els["[data-save]"].onclick({ currentTarget: {} });
const declined = calls.length;
answer = true;
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { declined, calls, msg: confirms[0].message };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 1}, steps))
        self.assertEqual(got["declined"], 1)           # only the dry run; nothing saved
        self.assertEqual([c["dry"] for c in got["calls"]], [True, True, False])
        self.assertEqual(got["msg"], "3 channels will switch to XMLTV and lose their Gracenote station.")

    def test_teams_kind_sends_league(self):
        groups = [{"name": "NFL Teams", "count": 2, "selected": True, "event": None}]
        steps = """
const list = els["#gList"];
list.listeners.change({ target: { dataset: { ev: "NFL Teams" }, value: "teams" } });
await Promise.resolve(); await Promise.resolve();
const html = list.innerHTML;
list.listeners.change({ target: { dataset: { league: "NFL Teams" }, value: "tsdb:4328" } });
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { calls, html, leagueCalls };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 24}, steps))
        self.assertEqual(got["calls"][-1]["event_groups"], {"NFL Teams": {"kind": "teams", "league": "tsdb:4328"}})
        self.assertEqual(got["leagueCalls"], 1)                  # loaded once
        self.assertIn(">NFL<", got["html"])
        self.assertIn("English &lt;Premier> League", got["html"])    # league names are escaped
        self.assertNotIn("Event names update", got["html"])          # the refresh hint is for slots only

    def test_teams_requires_league(self):
        groups = [{"name": "NFL Teams", "count": 2, "selected": True, "event": {"kind": "teams", "league": ""}},
                  {"name": "News", "count": 9, "selected": True, "event": None}]
        steps = """
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { calls, toasts, html: els["#gList"].innerHTML };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 1}, steps))
        self.assertEqual(got["calls"], [])                           # nothing sent, not even the dry run
        self.assertIn("Choose a league", got["toasts"][0][1])
        self.assertIn("Choose a league to save this group.", got["html"])

    def test_teams_league_load_failure_blocks_only_that_row(self):
        groups = [{"name": "A", "count": 2, "selected": True, "event": {"kind": "teams", "league": ""}},
                  {"name": "B", "count": 2, "selected": True, "event": {"kind": "teams", "league": "nfl"}}]
        steps = """
await Promise.resolve(); await Promise.resolve();
const html = els["#gList"].innerHTML;
await els["[data-save]"].onclick({ currentTarget: {} });
const blocked = calls.length;
const out = { html, blocked };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 1}, steps).replace("leaguesFail = false", "leaguesFail = true", 1))
        self.assertIn("Could not load leagues: boom", got["html"])
        self.assertEqual(got["blocked"], 0)

    def test_dry_run_runs_for_a_teams_tag_only(self):
        groups = [{"name": "NFL Teams", "count": 2, "selected": True, "event": {"kind": "teams", "league": "nfl"}}]
        steps = """
dryResult = { switch_to_xmltv: 2 };
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { calls, msg: confirms[0] && confirms[0].message };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 1}, steps))
        self.assertEqual([c["dry"] for c in got["calls"]], [True, False])
        self.assertIn("2 channels will switch to XMLTV", got["msg"])

    def test_groups_dialog_sends_only_changed_tv_flags(self):
        groups = [{"name": "Peacock", "count": 5, "selected": True, "event": None, "tv_only": False},
                  {"name": "News", "count": 9, "selected": True, "event": None, "tv_only": True},
                  {"name": "Sports", "count": 1, "selected": True, "event": None, "tv_only": True}]
        steps = """
const list = els["#gList"];
const before = list.innerHTML;
list.listeners.change({ target: { dataset: { tv: "Peacock" }, checked: true } });
list.listeners.change({ target: { dataset: { tv: "News" }, checked: false } });
list.listeners.change({ target: { dataset: { tv: "News" }, checked: true } });
list.listeners.change({ target: { dataset: { tv: "Sports" }, checked: false } });
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { calls, before };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 4}, steps))
        self.assertIn("Only list if the TV lineup carries it", got["before"])
        self.assertEqual([c["dry"] for c in got["calls"]], [True, False])
        for call in got["calls"]:
            self.assertNotIn("tv_only_groups", call)
            self.assertEqual(call["tv_only_changes"], {"Peacock": True, "Sports": False})

    def test_groups_dialog_offers_tv_flags_only_for_named_groups(self):
        groups = [{"name": name, "count": 1, "selected": True} for name in ("", "   ", "News")]
        steps = 'const out = els["#gList"].innerHTML;'
        html = run(self.groups_script(groups, {"id": "p1"}, steps))
        self.assertEqual(html.count('data-tv="'), 1)
        self.assertIn('data-tv="News"', html)

    def test_groups_dialog_can_clear_tv_flag_without_selecting_group(self):
        groups = [{"name": "Gone", "count": 0, "selected": False, "tv_only": True},
                  {"name": "News", "count": 9, "selected": False, "tv_only": False},
                  {"name": "Sports", "count": 1, "selected": True, "tv_only": True}]
        steps = """
const list = els["#gList"];
list.listeners.change({ target: { dataset: { g: "Sports" }, checked: false } });
const html = list.innerHTML;
list.listeners.change({ target: { dataset: { tv: "Gone" }, checked: false } });
await els["[data-save]"].onclick({ currentTarget: {} });
const out = { html, calls };"""
        got = run(self.groups_script(groups, {"id": "p1"}, steps))
        self.assertIn('checked data-tv="Gone"', got["html"])
        self.assertIn('checked data-tv="Sports"', got["html"])
        self.assertNotIn('data-tv="News"', got["html"])
        self.assertNotIn("data-ev=", got["html"])
        self.assertEqual(got["calls"][-1]["groups"], [])
        self.assertEqual(got["calls"][-1]["tv_only_changes"], {"Gone": False})

    def test_event_control_hidden_for_unselected_group(self):
        groups = [{"name": "PPV", "count": 5, "selected": True, "event": {"kind": "slots", "zone": "UTC"}},
                  {"name": "News", "count": 9, "selected": False, "event": None}]
        steps = """
const list = els["#gList"];
const shown = list.innerHTML;
list.listeners.change({ target: { dataset: { g: "PPV" }, checked: false } });
const hidden = list.innerHTML;
list.listeners.change({ target: { dataset: { g: "PPV" }, checked: true } });
const out = { shown, hidden, back: list.innerHTML };"""
        got = run(self.groups_script(groups, {"id": "p1", "refresh_hours": 1}, steps))
        self.assertEqual(got["shown"].count('data-ev="'), 1)
        self.assertNotIn("data-ev=", got["hidden"])
        self.assertIn('<option value="UTC" selected>', got["back"])    # the tag survived the deselect


    # -- Lineups page: Channel collections
    def lineups_fn(self, name):
        return re.search(r"^(async )?function %s\(.*?^}\n" % name, source("lineups.js"), re.S | re.M).group(0)

    def test_collections_list_renders_switches(self):
        stubs = ("const esc = (s) => String(s); const icon = () => ''; const fmtInt = (n) => String(n);"
                 "const switchHtml = (n, on, l, attrs) => `<sw ${on ? 'on' : 'off'} ${attrs}>`;"
                 "const openCols = new Set();")
        cols = {"main": {"in_dvr": True, "error": "", "groups": [
            {"name": "News", "count": 3, "on": True, "mode": "shared", "target": "News"},
            {"name": "Sports \u26bd", "count": 2, "on": True, "mode": "mine", "target": "Sports \u26bd"},
            {"name": "Kids", "count": 5, "on": False, "mode": None, "target": None}]}}
        got = run(stubs + "const cols = %s;" % json.dumps(cols) + self.lineups_fn("collectionsBlock")
                  + "console.log(JSON.stringify([collectionsBlock({id: 'main'}), collectionsBlock({id: 'x'})]))")
        html = got[0]
        self.assertIn("2 groups in Channels DVR", html)
        self.assertEqual(html.count("<sw on"), 2)
        self.assertEqual(html.count("<sw off"), 2)     # Kids, and Import every group (not set here)
        self.assertIn("<sw off data-col-all", html)
        self.assertIn('data-col="Kids"', html)
        self.assertIn("Added to your collection", html)
        self.assertIn("In Channels DVR", html)
        self.assertEqual(got[1], "")     # not loaded yet: nothing

    def test_collections_load_error_shows_with_retry(self):
        stubs = ("const esc = (s) => String(s); const icon = () => ''; const fmtInt = (n) => String(n);"
                 "const switchHtml = () => ''; const openCols = new Set();")
        got = run(stubs + "const cols = {main: {error: 'Channels DVR answered 500'}};" + self.lineups_fn("collectionsBlock")
                  + "console.log(JSON.stringify(collectionsBlock({id: 'main'})))")
        self.assertIn("Channels DVR answered 500", got)
        self.assertIn("data-cols-retry", got)

    def test_status_is_refreshed_until_the_sync_is_done(self):
        script = """
const cols = {}; let reads = 0;
const loadCols = async (l) => { reads++; cols[l.id] = { syncing: reads < 3 }; };
const setTimeout = (f) => { f(); };
const watching = new Map();
let pageGen = 0;
%s
watchCols({id: 'main'}).then(() => console.log(JSON.stringify(reads)));""" % self.lineups_fn("watchCols")
        self.assertEqual(run(script), 3)

    def test_collection_rows_offer_both_ways_and_say_what_off_does(self):
        stubs = ("const esc = (s) => String(s); const icon = () => ''; const fmtInt = (n) => String(n);"
                 "const switchHtml = () => ''; const openCols = new Set();")
        cols = {"main": {"in_dvr": True, "error": "", "groups": [
            {"name": "A", "count": 1, "on": True, "mode": "mine", "separate": True, "target": "A (coax)"},
            {"name": "B", "count": 1, "on": True, "mode": "mine", "separate": False, "target": "B"},
            {"name": "C", "count": 1, "on": False, "mode": "shared", "elsewhere": True, "target": "C"},
            {"name": "D", "count": 1, "on": False, "mode": "mine", "elsewhere": False, "target": "D"}]}}
        html = run(stubs + "const cols = %s;" % json.dumps(cols) + self.lineups_fn("collectionsBlock")
                   + "console.log(JSON.stringify(collectionsBlock({id: 'main'})))")
        self.assertEqual(html.count('data-col-mode="shared"'), 1)          # only the separate one can go back
        self.assertIn("Add to your collection instead", html)
        self.assertIn("another lineup still puts it in Channels DVR", html)
        self.assertIn("coax deletes its collection", html)

    def test_owed_guide_refresh_shows_on_the_lineup_card(self):
        stubs = ("const esc = (s) => String(s).replace(/</g, '&lt;'); const icon = () => '';"
                 "const fmtAgo = () => 'just now';")
        base = {"dvr_url_set": True, "base_url_set": True, "in_dvr": True, "error": "",
                "last_sync": {"at": "2026-12-09T00:00:00Z", "ok": True}, "dvr": {"key": "coaxmain"}}
        dvr = {"main": dict(base, guide_refresh_error="Channels DVR answered 404 <html>"), "ok": dict(base, guide_refresh_error="")}
        got = run(stubs + "const dvr = %s;" % json.dumps(dvr) + self.lineups_fn("dvrBlock")
                  + "console.log(JSON.stringify([dvrBlock({id: 'main'}), dvrBlock({id: 'ok'})]))")
        self.assertIn("has not gone through", got[0])
        self.assertIn('data-pop="Channels DVR answered 404 &lt;html>"', got[0])
        self.assertNotIn("has not gone through", got[1])

    def test_live_block_states(self):
        stubs = ("const esc = (s) => String(s).replace(/</g, '&lt;'); const icon = () => '';"
                 "const fmtAgo = () => 'just now';"
                 "const LIVE_DESTS_UI = { jellyfin: { name: 'Jellyfin', badge: 'In Jellyfin live' } };")
        base = {"dest_url_set": True, "base_url_set": True, "live_enabled": True, "in_server": False,
                "error": "", "programmes_at": None, "shadowed": False, "last_sync": None}
        live = {"jellyfin": {
            "off": dict(base, live_enabled=False, jellyfin={"tuner_id": "t1"}),
            "offnone": dict(base, live_enabled=False),
            "offempty": dict(base, live_enabled=False, jellyfin={}),
            "plain": dict(base),
            "prov": dict(base, in_server=True, jellyfin={"tuner_id": "t1", "added_at": "2026-12-09T00:00:00Z"}),
            "shadow": dict(base, in_server=True, shadowed=True,
                           jellyfin={"tuner_id": "t1", "added_at": "2026-12-09T00:00:00Z"}),
        }}
        got = run(stubs + "const live = %s;" % json.dumps(live) + self.lineups_fn("liveBlock")
                  + "console.log(JSON.stringify(['off', 'plain', 'prov', 'shadow', 'offnone', 'offempty'].map((k) => liveBlock({id: k}, 'jellyfin'))))")
        self.assertIn("switched off in", got[0].replace("<a", "<a"))   # live_off text
        # I2: gate off still offers Remove (tear down while paused) when a block is present, incl. empty.
        self.assertIn('data-act="jellyfin-remove"', got[0])
        self.assertIn('data-act="jellyfin-remove"', got[5])
        # I2 cosmetic: the "tuner stays" claim needs recorded ids -- an empty {} block made no
        # tuner, so gate-off copy for it must not claim one stays.
        self.assertIn("the tuner coax made stays in Jellyfin", got[0])
        self.assertNotIn("the tuner coax made stays", got[5])
        self.assertNotIn('data-act="jellyfin-remove"', got[4])   # no block: nothing to tear down
        self.assertNotIn("Sync now", got[0])                      # paused: Remove only, no sync/add
        self.assertIn("Add to Jellyfin live TV", got[1])
        self.assertNotIn("Sync now", got[1])                            # no block yet: no sync/remove buttons
        self.assertIn("Provisioning", got[2])
        self.assertIn("may shadow coax's guide", got[3])
        self.assertIn("Sync now", got[3])
        self.assertIn("Remove", got[3])
        self.assertNotIn("may shadow", got[1])

    def test_live_settings_and_api_wiring(self):
        s = source("settings.js")
        self.assertIn('data-jf="live_enabled"', s)
        self.assertIn('data-em="live_enabled"', s)
        self.assertIn("live_enabled: !!jf.live_enabled", s)
        self.assertIn("live_enabled: !!em.live_enabled", s)
        self.assertIn("data-jflivesync", s)
        self.assertIn("data-emlivesync", s)
        self.assertIn("syncLiveServer", s)
        a = source("../api.js")
        for needle in ("/jellyfin/sync", "/jellyfin/remove", "/emby/sync", "/emby/remove",
                       "/api/jellyfin/live/sync", "/api/emby/live/sync",
                       "removeLineupJellyfin", "removeLineupEmby", "jellyfinLiveSync", "embyLiveSync"):
            self.assertIn(needle, a)

    def test_clash_title_is_escaped_once(self):
        fn = self.lineups_fn("askClash")
        self.assertIn("title: `“${clash.name}”", fn)

    def test_one_status_watcher_per_lineup(self):
        script = """
const cols = {}; let reads = 0; const timers = [];
const loadCols = async (l) => { reads++; cols[l.id] = { syncing: reads < 4 }; };
const setTimeout = (f) => { timers.push(f); };
const watching = new Map();
let pageGen = 0;
%s
const tick = async () => { while (timers.length) { timers.shift()(); await new Promise((r) => queueMicrotask(r)); await null; await null; } };
watchCols({id: 'main'}); watchCols({id: 'main'}); watchCols({id: 'main'});
(async () => { for (let i = 0; i < 20; i++) await tick(); console.log(JSON.stringify(reads)); })();""" % self.lineups_fn("watchCols")
        self.assertEqual(run(script), 4)

    def test_switch_posts_group_and_on(self):
        script = """
const sent = [];
const api = { setLineupCollection: async (id, body) => { sent.push([id, body]); return { groups: [] }; } };
const cols = {}; const askClash = async () => 'shared';
%s
setCollection({id: 'main'}, 'News', true).then((ok) => console.log(JSON.stringify([ok, sent])));""" % self.lineups_fn("setCollection")
        self.assertEqual(run(script), [True, [["main", {"group": "News", "on": True}]]])

    def test_clash_answer_is_sent_again(self):
        script = """
const sent = [];
const api = { setLineupCollection: async (id, body) => {
  sent.push(body);
  if (!body.clash) { const e = new Error('clash'); e.status = 409; e.body = { clash: { name: 'news', items: 4 } }; throw e; }
  return { groups: [] }; } };
const cols = {}; const askClash = async (group, clash) => (clash.items === 4 ? 'shared' : null);
%s
setCollection({id: 'main'}, 'News', true).then((ok) => console.log(JSON.stringify([ok, sent])));""" % self.lineups_fn("setCollection")
        self.assertEqual(run(script), [True, [{"group": "News", "on": True},
                                              {"group": "News", "on": True, "clash": "shared"}]])

    def test_clash_dialog_defaults_to_add(self):
        script = """
const esc = (s) => String(s); let opened;
const openModal = (o) => { opened = o; const btns = {};
  const el = { querySelector: (sel) => (btns[sel] = btns[sel] || { sel, focus() { opened.focused = sel; } }) };
  return { el, close: () => o.onClose && o.onClose() }; };
const setTimeout = (f) => f();
%s
askClash('Sports', { name: 'sports', items: 12 });
console.log(JSON.stringify([opened.title, opened.foot, opened.focused]));""" % self.lineups_fn("askClash")
        title, foot, focused = run(script)
        self.assertIn("sports", title)
        self.assertIn("Add to your collection", foot)
        self.assertIn("Make a separate one", foot)
        self.assertLess(foot.index("Make a separate one"), foot.index("Add to your collection"))
        self.assertEqual(focused, "[data-shared]")

    GUIDE = {"dvr": {"configured": True, "stations": 120},
             "own": [{"id": "p1", "name": "Alpha", "kind": "provider", "channels": 30, "programs": 900,
                      "read_at": 1700000000, "days_ahead": 5, "error": "", "native": None}],
             "fastchannels": {"channels": 12}, "no_guide": 7, "xmltv_none": 9,
             "lineups": [{"id": "l1", "name": "Main", "guide": "gracenote"}, {"id": "l2", "name": "Kids", "guide": "xmltv"}]}

    def guide_fn(self, name, call, role="admin"):
        js = source("settings.js")
        fn = re.search(r"^function %s\(.*?^}\n" % name, js, re.S | re.M).group(0)
        fn = re.search(r"^function plural\(.*?^}\n", js, re.S | re.M).group(0) + fn
        stubs = ("const esc = (s) => String(s).replace(/</g, '&lt;').replace(/>/g, '&gt;');"
                 "const icon = () => '', can = () => " + ("true" if role == "admin" else "false") + ";"
                 "const routes = { outputM3u: (l) => `/output/m3u/${l}.m3u`, outputXmltv: (l) => `/output/xmltv/${l}.xml`, hdhr: (l) => `/hdhr/${l}`, livetvM3u: (l) => `/livetv/${l}.m3u` };"
                 "const fmtAgo = (iso) => 'AGO(' + iso + ')';")
        return run(stubs + fn + "console.log(JSON.stringify(%s))" % call)

    PLEX = {"enabled": True, "connected": True, "region": True, "stations": 2294,
            "matched": [{"id": 7, "name": "Raccoon Network", "station": "Raccoon Network HD"},
                        {"id": 9, "name": "Otter <Hour>", "station": "Otter Hour"}],
            "suggested": [{"id": 8, "name": "Cat Courtroom", "station": "Cat Court"}],
            "different": 3, "none": 26, "waiting": 0}

    def asked_tab(self, address):
        js = source("settings.js")
        tabs = re.search(r"^const TABS = \[.*?^\];\n", js, re.S | re.M).group(0)
        fn = re.search(r"^function askedTab\(.*?^}\n", js, re.S | re.M).group(0)
        return run("const cfg = {}; const location = { hash: %s };" % json.dumps(address) + tabs + fn
                   + "console.log(JSON.stringify([askedTab(), TABS.map(([id, name]) => id + ':' + name)]))")

    def test_ads_has_its_own_settings_section(self):
        tab, tabs = self.asked_tab("#/settings/ads")
        self.assertEqual(tab, "ads")
        self.assertIn("ads:Ads", tabs)
        for control in ("sLiveAds", "sReplayAds"):
            self.assertEqual(self.card_with(f'id="{control}"')[0], tab)

    def test_settings_has_an_outputs_section_and_no_dvr_or_vod_one(self):
        tab, tabs = self.asked_tab("#/settings/outputs")
        self.assertEqual(tab, "outputs")
        self.assertIn("outputs:Outputs", tabs)
        self.assertFalse([t for t in tabs if t.startswith(("vod:", "dvr:"))], tabs)

    def test_an_old_link_to_the_vod_or_dvr_section_opens_outputs(self):
        for old in ("#/settings/vod", "#/settings/VOD", "#/settings/dvr", "#/settings/DVR"):
            self.assertEqual(self.asked_tab(old)[0], "outputs", old)

    def test_no_page_links_to_an_old_section_name(self):
        for name in ("settings.js", "guide.js", "lineups.js"):
            for old in ("#/settings/vod", "#/settings/dvr"):
                self.assertNotIn(old, source(name), name)
        for old in ('data-tab="vod"', 'data-tab="dvr"'):
            self.assertNotIn(old, source("settings.js"))

    def mail_form(self, mail, to=""):
        fn = re.search(r"^function mailForm\(.*?^}\n", source("settings.js"), re.S | re.M).group(0)
        return run(ui_esc() + fn + "console.log(JSON.stringify(mailForm(%s, %s)))" % (json.dumps(mail), json.dumps(to)))

    def test_the_mail_server_card(self):
        tab, card = self.card_with('id="mlBody"')
        self.assertEqual(tab, "access")
        self.assertIn("<h2>Mail server</h2>", card)
        empty = self.mail_form({"host": "", "port": 587, "user": "", "password": "", "sender": "", "tested": "",
                                "verify_invites": False})
        self.assertRegex(empty, r'id="mlVerify"[^>]*disabled')
        self.assertIn("Send a test first.", empty)
        html = self.mail_form({"host": "smtp.example.com", "port": 465, "user": "u", "password": "********",
                               "sender": "a@example.com", "tested": "********", "verify_invites": False},
                              "<me>@example.com")
        self.assertNotIn("********", html)   # the key field is never filled
        self.assertIn('placeholder="Saved"', html)
        self.assertNotRegex(html, r'id="mlVerify"[^>]*disabled')
        self.assertNotIn("Send a test first.", html)
        self.assertIn('value="&lt;me&gt;@example.com"', html)
        on = self.mail_form({"tested": "", "verify_invites": True})   # a later test failed: it can still go off
        self.assertNotRegex(on, r'id="mlVerify"[^>]*disabled')
        failed = ("Email verification is on, but the mail server has not passed a test. Invites with an email address cannot be "
                  "accepted until a test passes.")
        self.assertIn(failed, on)
        self.assertNotIn(failed, html + empty)
        self.assertNotIn(failed, self.mail_form({"tested": "********", "verify_invites": True}))

    def test_the_mail_block_sends_only_what_it_should(self):
        fn = re.search(r"^function mailBody\(.*?^}\n", source("settings.js"), re.S | re.M).group(0)
        body = lambda form, saved: run(fn + "console.log(JSON.stringify(mailBody(%s, %s)))" % (json.dumps(form), json.dumps(saved)))
        form = {"host": " smtp.example.com ", "port": "465", "user": " u ", "password": "", "sender": " a@b.co ", "verify": False}
        base = {"host": "smtp.example.com", "port": 465, "user": "u", "sender": "a@b.co"}
        self.assertEqual(body(form, {"verify_invites": False}), base)   # a blank key keeps the saved one
        self.assertEqual(body(dict(form, password="pw", verify=True), {"verify_invites": False}),
                         dict(base, password="pw", verify_invites=True))
        self.assertEqual(body(dict(form, user=""), {}), dict(base, user="", password=""))
        # after an edit the switch is still on: a save does not mention it
        self.assertEqual(body(dict(form, password="pw", verify=True), {"verify_invites": True}), dict(base, password="pw"))

    def test_the_mail_card_is_locked_while_a_request_runs(self):
        fn = re.search(r"^async function loadMail\(.*?^}\n", source("settings.js"), re.S | re.M).group(0)
        script = r"""const control = (name, disabled = false) => ({ name, disabled, value: "", dataset: {} });
const names = ["#mlHost", "#mlPort", "#mlUser", "#mlPass", "#mlFrom", "#mlVerify", "#mlTo", "save", "test", "#mlResult"];
let parts, draws = 0;
const el = { set innerHTML(v) { draws++; parts = Object.fromEntries(names.map((n) => [n, control(n, n === "#mlVerify")])); } };
const controls = () => names.slice(0, -1).map((n) => parts[n]);
const off = () => controls().filter((c) => c.disabled).map((c) => c.name);
const $ = (sel) => (sel === "#mlBody" ? el : parts[sel]), $$ = () => controls(), root = {};
const busy = async (b, call) => { b.disabled = true; try { return await call(); } finally { b.disabled = false; } };
const mailForm = () => "", mailBody = (f) => f, invalidate = () => {}, toast = () => {}, toastError = () => {};
const cfg = { mail: {} }, seen = [];
let fail = false;
const api = { account: async () => ({}), getConfig: async () => ({ mail: {} }), testMail: async () => { seen.push(off()); },
  putConfig: async () => { seen.push(off()); if (fail) throw new Error("no"); return { mail: {} }; } };
const click = (b, key) => { b.dataset[key] = ""; return el.onclick({ target: { closest: () => b } }); };
""" + fn + r"""
(async () => {
  await loadMail();
  await click(parts.save, "mlsave");
  await click(parts.test, "mltest");
  fail = true; const before = draws; parts["#mlHost"].value = "typed";
  await click(parts.save, "mlsave");
  console.log(JSON.stringify([seen, off(), draws - before, parts["#mlHost"].value]));
})();"""
        seen, after, redraws, kept = run(script)
        every = ["#mlHost", "#mlPort", "#mlUser", "#mlPass", "#mlFrom", "#mlVerify", "#mlTo", "save", "test"]
        self.assertEqual(seen, [every] * 4)   # save; the test's save and send; the failed save
        self.assertEqual((after, redraws, kept), (["#mlVerify"], 0, "typed"))   # the locked switch stays locked

    def test_a_mail_save_leaves_a_switch_someone_else_turned_on(self):
        src = source("settings.js")
        fns = "".join(re.search(r"^(?:async )?function %s\(.*?^}\n" % n, src, re.S | re.M).group(0) for n in ("mailBody", "loadMail"))
        script = r"""const parts = { "#mlVerify": { checked: false } };
const el = { set innerHTML(v) {} }, root = {};
const $ = (sel) => (sel === "#mlBody" ? el : parts[sel] || (parts[sel] = { value: "", dataset: {} })), $$ = () => [];
const busy = (b, call) => call(), mailForm = () => "", invalidate = () => {}, toast = () => {}, toastError = () => {};
const cfg = { mail: { verify_invites: false } }, sent = [];
const api = { putConfig: async (body) => { sent.push(body.mail); return { mail: cfg.mail }; } };
""" + fns + r"""
(async () => {
  await loadMail();
  cfg.mail = { verify_invites: true };   // another admin turned it on; a Settings save refreshed cfg, not the card
  const b = { dataset: { mlsave: "" } };
  await el.onclick({ target: { closest: () => b } });
  parts["#mlVerify"].checked = true;   // drawn on now: switching it off is this admin's own change
  await el.onclick({ target: { closest: () => b } });
  parts["#mlVerify"].checked = false;
  await el.onclick({ target: { closest: () => b } });
  console.log(JSON.stringify(sent.map((m) => m.verify_invites)));
})();"""
        self.assertEqual(run(script), [None, None, False])

    def settings_cards(self):
        """Each card of the Settings form as written in the page: (its section, its source text)."""
        js = source("settings.js")
        form = js[js.index('id="sForm"'):js.index('id="saveSlot"')]
        return [(re.match(r'[^>]*data-tab="(\w+)"', c).group(1), c) for c in form.split('<section class="card"')[1:]]

    def card_with(self, text):
        found = [(tab, c) for tab, c in self.settings_cards() if text in c]
        self.assertEqual(len(found), 1, text)
        return found[0]

    def test_the_channels_dvr_address_is_in_a_channels_dvr_card_in_the_outputs_section(self):
        tab, card = self.card_with('id="sDvr"')
        self.assertEqual(tab, "outputs")
        self.assertIn("<h2>Channels DVR</h2>", card)

    def test_the_channels_dvr_card_is_the_first_in_the_outputs_section(self):
        first = [c for tab, c in self.settings_cards() if tab == "outputs"][0]
        self.assertIn('id="sDvr"', first)

    def outputs_fns(self):
        js = source("settings.js")
        return js[js.index("function outputSummaries"):js.index("// Each menu entry's badge")]

    def test_outputs_board_lists_all_platforms_in_order_with_switches(self):
        script = ("const draft = { dvr_on: true, dvr: 'http://dvr:8089',"
                  "  jellyfin: { live_enabled: true }, emby: { live_enabled: false } };"
                  "const esc = (s) => String(s).replace(/</g, '&lt;').replace(/>/g, '&gt;');"
                  + self.outputs_fns() +
                  "console.log(JSON.stringify({ summaries: outputSummaries(draft), html: outputsBoardHtml(draft) }));")
        got = run(script)
        self.assertEqual([s["id"] for s in got["summaries"]], ["dvr", "jellyfin", "emby"])
        html = got["html"]
        order = [html.index(">%s<" % name) for name in ("Channels DVR", "Jellyfin", "Emby")]
        self.assertEqual(order, sorted(order))
        for id in ("dvr", "jellyfin", "emby"):
            self.assertIn('data-out="%s"' % id, html)
            self.assertIn('data-out-tile="%s"' % id, html)
        states = {s["id"]: (s["on"], s["text"]) for s in got["summaries"]}
        self.assertEqual(states, {"dvr": (True, "On"), "jellyfin": (True, "Live TV"), "emby": (False, "Off")})

    def test_output_toggle_switches_jellyfin_and_emby_live_tv(self):
        script = ("const draft = { jellyfin: { live_enabled: false }, emby: { live_enabled: true } };"
                  + self.outputs_fns() +
                  "setOutputOn('jellyfin', true); setOutputOn('emby', false);"
                  "console.log(JSON.stringify(draft));")
        self.assertEqual(run(script), {"jellyfin": {"live_enabled": True}, "emby": {"live_enabled": False}})

    def test_the_plex_guide_card_holds_the_sign_in_outside_the_part_it_redraws(self):
        tab, card = self.card_with('id="gPlex"')
        self.assertEqual(tab, "outputs")
        self.assertIn("<h2>Plex guide data</h2>", card)
        for part in ("data-plexconnect>", 'id="plexAccount"', 'id="plexConnect"'):
            self.assertLess(card.index(part), card.index('id="gPlex"'), part)

    def test_a_save_sends_no_video_on_demand_settings(self):
        src = source("settings.js")
        body = src[src.index("cfg = await api.putConfig({"):src.index("invalidate(\"config\");", src.index("cfg = await api.putConfig({"))]
        self.assertNotRegex(body, r"(?m)^\s*plex\b")
        self.assertIn("const jellyfin = { live_enabled: !!jf.live_enabled, url: jf.url };", src)
        self.assertIn("const emby = { live_enabled: !!em.live_enabled, url: em.url };", src)
        self.assertNotRegex(src, r"\b(jellyfin|emby)\.(enabled|folder|jellyfin_folder|emby_folder)\s*=")

    def test_every_menu_badge_names_a_section(self):
        js = source("settings.js")
        fn = js[js.index("function railBadges"):js.index("function drawRail")]
        tabs = set(re.findall(r'^  \["(\w+)", "[A-Za-z]+", ', js[js.index("const TABS"):js.index("let tab")], re.M))
        badges = set(re.findall(r"^    (\w+): ", fn, re.M))
        self.assertIn("outputs", badges)
        self.assertEqual(badges - tabs, set())

    def test_a_save_warning_opens_a_section_that_exists(self):
        js = source("settings.js")
        tabs = set(re.findall(r'^  \["(\w+)", "[A-Za-z]+", ', js[js.index("const TABS"):js.index("let tab")], re.M))
        asked = set(re.findall(r'warnAt\("(\w+)"', js))
        self.assertTrue(asked)
        self.assertEqual(asked - tabs, set())

    def test_a_wrong_channels_dvr_address_opens_the_outputs_section(self):
        self.assertIn('warnAt("outputs", "DVR server URL looks wrong"', source("settings.js"))

    def test_links_to_the_channels_dvr_address_open_the_outputs_section(self):
        self.assertIn('Add your Channels DVR address in <a href="#/settings/outputs">', source("guide.js"))
        lineups = source("lineups.js")
        self.assertIn('d.dvr_url_set === false ? "outputs" : "general"', lineups)
        self.assertNotIn('<a href="#/settings/general">Settings</a> to add this lineup', lineups)

    def test_the_outputs_section_names_channels_dvr_in_the_menu(self):
        js = source("settings.js")
        tabs = re.search(r"^const TABS = \[.*?^\];\n", js, re.S | re.M).group(0)
        out = run(tabs + "console.log(JSON.stringify(TABS.find(([id]) => id === 'outputs')[2]))")
        self.assertEqual(out, "Channels DVR, Kodi, Plex guide data, Jellyfin, Emby")

    def test_there_is_one_plex_sign_in_on_the_page(self):
        js = source("settings.js")
        self.assertEqual(js.count("data-plexconnect>"), 1)
        for gone in ("data-plexsignin", "data-plexsignout", "guidePlexSignin"):
            self.assertNotIn(gone, js + source("../api.js"))

    PLEX_SOURCE = {"id": "x9", "name": "Plex guide", "plex": {"lineup": "5fc76e78"}, "refresh_hours": 24}

    def test_a_plex_lineup_source_does_not_stop_a_save(self):
        # it can only be added in config.json and has a lineup in place of an address
        js = source("settings.js")
        fns = (re.search(r"^const urlOk.*?\n", js, re.M).group(0)
               + re.search(r"^function sourceBad\(.*?^}\n", js, re.S | re.M).group(0))
        bad = lambda s: run(fns + "console.log(JSON.stringify(sourceBad(%s)))" % json.dumps(s))     # noqa: E731
        self.assertFalse(bad(self.PLEX_SOURCE))
        self.assertTrue(bad({"id": "x1", "name": "A feed", "url": ""}))
        self.assertTrue(bad({"id": "x1", "name": "A feed", "url": "ftp://feed.invalid/x.xml"}))
        self.assertFalse(bad({"id": "x1", "name": "A feed", "url": "http://feed.invalid/x.xml"}))
        self.assertIn("d.xmltv_sources.some(sourceBad)", source("settings.js"))

    def test_a_save_keeps_a_plex_lineup_source_s_lineup(self):
        out = self.guide_fn("sourceOut", "sourceOut(%s, 0)" % json.dumps(self.PLEX_SOURCE))
        self.assertEqual(out, {"id": "x9", "name": "Plex guide", "url": "", "refresh_hours": 24,
                               "plex": {"lineup": "5fc76e78"}})
        out = self.guide_fn("sourceOut", "sourceOut(%s, 1)" % json.dumps({"url": "http://feed.invalid/x.xml"}))
        self.assertEqual(out, {"id": "", "name": "XMLTV 2", "url": "http://feed.invalid/x.xml", "refresh_hours": 24})
        self.assertIn("d.xmltv_sources.map(sourceOut)", source("settings.js"))

    def test_a_plex_lineup_source_shows_its_lineup_and_no_address_field(self):
        out = self.guide_fn("xsHtml", "(globalThis.draft = {xmltv_sources: [%s]}, xsHtml())"
                            % json.dumps(self.PLEX_SOURCE))
        self.assertIn("Plex lineup", out)
        self.assertIn("5fc76e78", out)
        self.assertNotIn('data-xf="url"', out)
        self.assertIn('data-xf="name"', out)

    def test_a_sign_in_that_ends_in_an_error_still_reads_the_plex_status_again(self):
        # the sign-in may be kept after an error: the badge and Disconnect must follow
        fn = re.search(r"^function pollConnect\(.*?^}\n", source("settings.js"), re.S | re.M).group(0)
        stubs = ("const calls = []; const CONNECT_EVERY = 0; const root = { isConnected: true };"
                 "const drawConnect = () => {}; const toast = (t) => calls.push('toast ' + t);"
                 "const loadPlexStatus = () => calls.push('status'); const loadGuide = () => calls.push('guide');"
                 "let answer; const api = { plexConnectPoll: async () => answer }; let connect;")
        got = run(stubs + fn + "(async () => { const out = [];"
                  "for (const a of [{ state: 'error', message: 'denied' }, { state: 'done', message: 'ok' }]) {"
                  " answer = a; calls.length = 0; connect = { pin: 1, until: Date.now() + 60000, timer: null };"
                  " pollConnect(connect); await new Promise((r) => setTimeout(r, 30)); out.push([...calls]); }"
                  "console.log(JSON.stringify(out)); })();")
        self.assertEqual(got, [["status", "guide"], ["toast Connected to Plex", "status", "guide"]])

    def test_plex_guide_card_has_no_sign_in_of_its_own(self):
        for status in (dict(self.PLEX, connected=False, via=""), dict(self.PLEX, via="account"), None):
            out = self.plex_card(status)
            self.assertNotIn("<button", out)

    def plex_card(self, status, on=True):
        return self.guide_fn("plexGuideHtml", "plexGuideHtml(%s, %s)" % (json.dumps(status), json.dumps(on)))

    def test_plex_guide_card_says_what_was_found(self):
        out = self.plex_card(self.PLEX)
        self.assertIn("checked", out.split("data-plexguide")[1][:40])
        self.assertIn("2 channels matched to a Plex station", out)
        self.assertIn("Raccoon Network", out)
        self.assertIn("Otter &lt;Hour&gt;", out)
        self.assertIn("1 channel has a likely station but no shows to check it by", out)
        self.assertIn("Cat Courtroom (Cat Court)", out)
        self.assertIn("3 channels list other shows than the stations named like them", out)
        self.assertIn("26 channels have no station like them", out)
        self.assertNotIn("waiting", out)

    def test_plex_guide_card_switched_off_shows_only_the_switch(self):
        out = self.plex_card(dict(self.PLEX, enabled=False), on=False)
        self.assertNotIn("checked", out.split("data-plexguide")[1][:40])
        self.assertNotIn("matched", out)

    def test_plex_guide_card_says_what_is_missing(self):
        out = self.plex_card(dict(self.PLEX, connected=False, region=False, stations=0, matched=[], suggested=[]))
        self.assertIn("Plex is not connected", out)
        self.assertIn("Press Connect to Plex above", out)
        self.assertNotIn("#/settings/outputs", out)
        self.assertIn("No Auto-match region", out)
        self.assertIn("#/settings/general", out)

    def test_plex_guide_card_switched_on_but_not_saved_says_save(self):
        out = self.plex_card(dict(self.PLEX, enabled=False), on=True)
        self.assertIn("Save to start", out)

    def test_plex_guide_card_counts_channels_still_waiting(self):
        self.assertIn("4 channels are waiting for the next guide refresh", self.plex_card(dict(self.PLEX, waiting=4)))

    def test_plex_guide_card_without_a_status(self):
        out = self.plex_card(None, on=True)
        self.assertIn("checked", out.split("data-plexguide")[1][:40])

    def test_zap2it_card_matches_status_by_lineup_not_position(self):
        js = source("settings.js")
        parts = "".join(re.search(p, js, re.S | re.M).group(0) for p in (
            r"^function plural\(.*?^}\n", r"^const zapKey =.*?\n", r"^function zapListHtml\(.*?^}\n"))
        a = {"country": "USA", "postal": "94103", "headend": "A", "lineup": "a", "name": "Alpha"}
        b = dict(a, headend="B", lineup="b", name="Beta")
        status = {"wanted": 3, "lineups": [{"key": "USA|94103|A|a|", "stations": 1, "read_at": 1},
                                           {"key": "USA|94103|B|b|", "stations": 2, "read_at": 1}]}
        out = run("const esc = (s) => String(s); const draft = %s, cfg = %s, zapStatus = %s;" % (
            json.dumps({"zap2it": [b]}), json.dumps({"zap2it": {"lineups": [b]}}), json.dumps(status))
            + parts + "console.log(JSON.stringify(zapListHtml()))")
        self.assertIn("2 of 3 stations", out)

    def test_zap2it_card_says_save_added_and_errors(self):
        js = source("settings.js")
        parts = "".join(re.search(p, js, re.S | re.M).group(0) for p in (
            r"^function plural\(.*?^}\n", r"^const zapKey =.*?\n", r"^function zapListHtml\(.*?^}\n",
            r"^function zapFoundHtml\(.*?^}\n"))
        a = {"country": "USA", "postal": "94103", "headend": "A", "lineup": "a", "name": "Alpha", "type": "CABLE"}

        def html(found, call):
            return run("const esc = (s) => String(s); const draft = %s, cfg = {}, zapStatus = null, zapFound = %s;" % (
                json.dumps({"zap2it": [a]}), json.dumps(found)) + parts + "console.log(JSON.stringify(%s))" % call)
        self.assertIn("Save to start the download.", html([], "zapListHtml()"))
        self.assertIn(">Added<", html([a], "zapFoundHtml()"))
        self.assertIn("site down", html({"error": "site down"}, "zapFoundHtml()"))
        self.assertIn("No lineups for that postal code.", html([], "zapFoundHtml()"))

    def test_guide_summary_rows_in_order(self):
        out = self.guide_fn("guideSummaryHtml", "guideSummaryHtml(%s)" % json.dumps(self.GUIDE))
        spots = [out.index(t) for t in ("Channels DVR", "Each channel's own guide", "FastChannels by station",
                                        "No guide")]
        self.assertEqual(spots, sorted(spots))
        self.assertIn("Gracenote, for 120 channels with a station", out)
        self.assertIn("5 days ahead", out)
        self.assertIn("7 channels", out)
        self.assertIn("9 without programs in other players", out)

    def test_guide_summary_hides_fastchannels_when_null(self):
        out = self.guide_fn("guideSummaryHtml", "guideSummaryHtml(%s)" % json.dumps(dict(self.GUIDE, fastchannels=None)))
        self.assertNotIn("FastChannels", out)

    def test_guide_summary_not_connected(self):
        s = dict(self.GUIDE, dvr={"configured": False, "stations": 0})
        out = self.guide_fn("guideSummaryHtml", "guideSummaryHtml(%s)" % json.dumps(s))
        self.assertIn("Not connected. Channels without their own guide count as No guide.", out)
        self.assertNotIn("Connected", out.replace("Not connected", ""))

    def test_guide_summary_says_configured_and_other_players(self):
        out = self.guide_fn("guideSummaryHtml", "guideSummaryHtml(%s)" % json.dumps(self.GUIDE))
        self.assertIn("Configured", out)
        self.assertNotIn(">Connected<", out)
        self.assertIn("9 without programs in other players", out)

    def test_guide_summary_plurals_and_null_days(self):
        s = dict(self.GUIDE, dvr={"configured": True, "stations": 1}, fastchannels={"channels": 1},
                 no_guide=1, xmltv_none=1,
                 own=[dict(self.GUIDE["own"][0], channels=1, days_ahead=1),
                      dict(self.GUIDE["own"][0], id="p2", name="Beta", channels=2, days_ahead=None)])
        out = self.guide_fn("guideSummaryHtml", "guideSummaryHtml(%s)" % json.dumps(s))
        for text in ("1 channel with a station", "1 channel, 1 day ahead", "2 channels<", "1 channel<"):
            self.assertIn(text, out)
        self.assertNotIn("1 channels", out)
        self.assertNotIn("1 days", out)
        self.assertNotIn("0 days", out)
        self.assertNotIn("null", out)

    def test_guide_sources_never_read_and_null_days(self):
        s = dict(self.GUIDE, own=[dict(self.GUIDE["own"][0], read_at=None, days_ahead=None, programs=1)])
        out = self.guide_fn("guideSourcesHtml", "guideSourcesHtml(%s)" % json.dumps(s))
        self.assertIn("Not read yet", out)
        self.assertNotIn("Read not read", out)
        self.assertNotIn("days ahead", out)
        self.assertIn("1 program<", out)
        s["own"][0].update(read_at=1700000000, days_ahead=1, programs=2)
        out = self.guide_fn("guideSourcesHtml", "guideSourcesHtml(%s)" % json.dumps(s))
        self.assertIn("Read AGO(", out)
        self.assertIn("2 programs · 1 day ahead", out)

    def test_guide_sources_native_note(self):
        def src(native):
            s = dict(self.GUIDE, own=[{"id": "f", "name": "FC", "kind": "fastchannels", "channels": 3, "programs": 5,
                                       "read_at": None, "days_ahead": 0, "error": "", "native": native}])
            return self.guide_fn("guideSourcesHtml", "guideSourcesHtml(%s)" % json.dumps(s))
        self.assertIn("Turn on native output", src(False))
        self.assertNotIn("Turn on native output", src(True))
        self.assertIn("FastChannels native guide", src(True))

    def test_guide_summary_leaves_out_a_station_only_source(self):
        fc = {"id": "f", "name": "Station Only FC", "kind": "fastchannels", "channels": 0, "by_station": 4, "missing": 0,
              "programs": 5, "read_at": None, "days_ahead": None, "error": "", "native": False}
        s = dict(self.GUIDE, own=self.GUIDE["own"] + [fc])
        out = self.guide_fn("guideSummaryHtml", "guideSummaryHtml(%s)" % json.dumps(s))
        self.assertNotIn("Station Only FC", out)
        out = self.guide_fn("guideSourcesHtml", "guideSourcesHtml(%s)" % json.dumps(s))
        self.assertIn("Station Only FC", out)
        self.assertIn("Turn on native output", out)

    def test_guide_summary_counts_only_channels_in_the_feed(self):
        s = dict(self.GUIDE, own=[dict(self.GUIDE["own"][0], channels=3, missing=1, days_ahead=None)])
        out = self.guide_fn("guideSummaryHtml", "guideSummaryHtml(%s)" % json.dumps(s))
        self.assertIn("2 channels, 1 without real programs", out)
        s["own"][0]["missing"] = 0
        out = self.guide_fn("guideSummaryHtml", "guideSummaryHtml(%s)" % json.dumps(s))
        self.assertIn("3 channels<", out)
        self.assertNotIn("without real programs", out)

    def test_guide_sources_names_channels_missing_from_the_feed(self):
        def src(missing, error=""):
            s = dict(self.GUIDE, own=[dict(self.GUIDE["own"][0], missing=missing, error=error)])
            return self.guide_fn("guideSourcesHtml", "guideSourcesHtml(%s)" % json.dumps(s))
        self.assertIn("1 channel's XMLTV id has no real programs left in this feed", src(1))
        self.assertIn("3 channels' XMLTV ids have no real programs left in this feed", src(3))
        self.assertNotIn("no real programs", src(0))
        self.assertNotIn("no real programs", src(2, error="HTTP 500"))

    def test_guide_sources_warns_when_its_programs_have_ended(self):
        def src(**more):
            s = dict(self.GUIDE, own=[dict(self.GUIDE["own"][0], days_ahead=None, **more)])
            return self.guide_fn("guideSourcesHtml", "guideSourcesHtml(%s)" % json.dumps(s))
        out = src(ended=True, missing=2)
        self.assertIn("No programs left in this feed for its channels", out)
        self.assertNotIn("XMLTV ids have", out)      # one warning, not two
        self.assertNotIn("No programs left", src(ended=False))
        self.assertNotIn("No programs left", src(ended=True, error="HTTP 500"))

    def test_guide_sources_says_a_changed_address_updates_at_the_next_refresh(self):
        def src(changed):
            s = dict(self.GUIDE, own=[dict(self.GUIDE["own"][0], changed=changed)])
            return self.guide_fn("guideSourcesHtml", "guideSourcesHtml(%s)" % json.dumps(s))
        self.assertIn("update at the next guide refresh", src(True))
        self.assertNotIn("next guide refresh", src(False))

    def test_guide_sources_shows_read_age_and_error(self):
        s = dict(self.GUIDE)
        s["own"] = [dict(s["own"][0], error="HTTP 500")]
        out = self.guide_fn("guideSourcesHtml", "guideSourcesHtml(%s)" % json.dumps(s))
        self.assertIn("AGO(2023-11-14T22:13:20.000Z)", out)
        self.assertIn("HTTP 500", out)

    def test_guide_names_are_escaped(self):
        s = dict(self.GUIDE, own=[dict(self.GUIDE["own"][0], name="<b>x</b>")],
                 lineups=[{"id": "l", "name": "<b>x</b>", "guide": "xmltv"}])
        for fn, call in (("guideSummaryHtml", "guideSummaryHtml(%s)"), ("guideSourcesHtml", "guideSourcesHtml(%s)"),
                         ("otherPlayersHtml", "otherPlayersHtml(%s, 'http://h')"),
                         ("kodiEndpointsHtml", "kodiEndpointsHtml(%s, 'http://h')")):
            out = self.guide_fn(fn, call % json.dumps(s))
            self.assertNotIn("<b>x</b>", out)

    def test_other_players_lists_every_lineup(self):
        out = self.guide_fn("otherPlayersHtml", "otherPlayersHtml(%s, 'http://h:7780')" % json.dumps(self.GUIDE))
        self.assertIn("Kodi (IPTV Simple Client), Jellyfin and Emby (Live TV)", out)
        self.assertIn("http://h:7780/output/xmltv/l1.xml", out)
        self.assertIn("http://h:7780/output/xmltv/l2.xml", out)
        self.assertIn("http://h:7780/livetv/l2.m3u", out)    # /output/m3u is for Channels DVR
        self.assertNotIn("/output/m3u/", out)

    def test_other_players_offer_no_playlist_before_base_url(self):
        out = self.guide_fn("otherPlayersHtml", "otherPlayersHtml(%s, 'http://h:7780', false)" % json.dumps(self.GUIDE))
        self.assertNotIn(".m3u", out)
        self.assertIn("http://h:7780/output/xmltv/l1.xml", out)
        self.assertIn('Set the Base URL in <a href="#/settings/general">General</a>', out)
        out = self.guide_fn("otherPlayersHtml", "otherPlayersHtml(%s, 'http://h:7780', true)" % json.dumps(self.GUIDE))
        self.assertIn("http://h:7780/livetv/l1.m3u", out)
        self.assertNotIn("Set the Base URL", out)
        js = source("settings.js")
        self.assertIn("otherPlayersHtml(guideStatus, base, !!saved)", js)

    def test_a_manager_is_not_sent_to_the_base_url(self):
        for fn in ("otherPlayersHtml", "kodiEndpointsHtml"):
            out = self.guide_fn(fn, "%s(%s, 'http://h:7780', false)" % (fn, json.dumps(self.GUIDE)), role="manager")
            self.assertIn("An admin sets it in Settings.", out)
            self.assertNotIn("#/settings/general", out)

    def test_other_players_says_when_every_lineup_is_switched_off(self):
        for off, text in ((2, "Every lineup is switched off."), (0, "No lineups yet.")):
            s = dict(self.GUIDE, lineups=[], lineups_off=off)
            self.assertIn(text, self.guide_fn("otherPlayersHtml", "otherPlayersHtml(%s, 'http://h')" % json.dumps(s)))

    def test_kodi_card_lists_the_address_and_lineup_ids(self):
        out = self.guide_fn("kodiEndpointsHtml", "kodiEndpointsHtml(%s, 'http://h:7780')" % json.dumps(self.GUIDE))
        self.assertIn('data-copy="http://h:7780"', out)
        self.assertIn("Lineup ID", out)
        self.assertIn("<strong>Main</strong>", out)
        self.assertIn("l1", out)
        self.assertIn("l2", out)
        self.assertNotIn("Set the Base URL", out)
        out = self.guide_fn("kodiEndpointsHtml", "kodiEndpointsHtml(%s, 'http://h:7780', false)" % json.dumps(self.GUIDE))
        self.assertIn('Set the Base URL in <a href="#/settings/general">General</a>', out)
        out = self.guide_fn("kodiEndpointsHtml", "kodiEndpointsHtml(%s, 'http://h:7780')" % json.dumps(dict(self.GUIDE, lineups=[], lineups_off=1)))
        self.assertIn("Every lineup is switched off.", out)

    def test_the_outputs_tab_holds_the_kodi_card_and_the_players_card(self):
        js = source("settings.js")
        self.assertIn('data-tab="outputs" id="oKodi"', js)
        self.assertIn('<section class="card" data-tab="outputs" id="gPlayers"></section>', js)
        self.assertIn('id="kodiLineups"', js)
        self.assertNotIn("kodi_on", js)
        self.assertNotIn('<section class="card" data-tab="guide" id="gPlayers">', js)

    def test_standalone_card_is_on_the_guide_tab(self):
        js = source("settings.js")
        self.assertRegex(js, r'<section class="card" data-tab="guide"><div class="card-head"><div><h2>Standalone XMLTV sources')
        self.assertIn('["guide", "Guide", "Where the guide comes from, XMLTV sources"]', js)

    def test_an_older_guide_status_answer_is_dropped(self):
        js = source("settings.js")
        fn = re.search(r"^async function loadGuide\(.*?^}\n", js, re.S | re.M).group(0)
        stubs = ("let root = {}, guideStatus = null, guideFailed = false, guideTurn = 0; const drawn = [];"
                 "const drawGuide = () => drawn.push([guideStatus, guideFailed]); const asked = [];"
                 "const api = { guideSources: () => new Promise((resolve, reject) => asked.push({ resolve, reject })) };"
                 "const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(setImmediate); };")
        got = run(stubs + fn + "(async () => { const one = loadGuide(), two = loadGuide();"
                  "asked[1].resolve({ own: [] }); await settle(); asked[0].reject(new Error('late')); await one; await two;"
                  "console.log(JSON.stringify([guideStatus, guideFailed, drawn])); })();")
        self.assertEqual(got, [{"own": []}, False, [[{"own": []}, False]]])

    def test_opening_settings_again_drops_the_old_guide_status(self):
        js = source("settings.js")
        mount = re.search(r"^export async function mount\(.*?^}\n", js, re.S | re.M).group(0)
        reset = mount.find("guideStatus = null; guideFailed = false; guideTurn++;")
        self.assertGreater(reset, -1)
        self.assertLess(reset, mount.find("render();"))     # render() draws the Guide cards

    def test_saving_redraws_the_guide_cards(self):
        js = source("settings.js")
        fn = "".join(re.search(r"^%s.*?\n" % re.escape(head), js, re.S | re.M).group(0)
                     for head in ("const fixUrl", "const urlOk"))
        for name in ("sourceBad", "sourceOut", "accessOf", "qualityOf", "adPolicyOf"):
            fn += re.search(r"^function %s\(.*?^}\n" % name, js, re.S | re.M).group(0)
        fn += re.search(r"^async function save\(.*?^}\n", js, re.S | re.M).group(0)
        stubs = ("const location = { port: '' }; const calls = []; let dirty = true, root = {}, tab = '';"
                 "let cfg = { server: { base_url: 'http://old:7780' } };"
                 "let draft = { base_url: 'http://new:7780', dvr: '', port: 7780, xmltv_sources: [], regions: [], timezone: '',"
                 " transcode: 'off', backups: {}, thesportsdb_key: '', thesportsdb_clear: false, egress: { endpoints: [] },"
                 " jellyfin: {}, emby: {}, quality: {}, ad_policy: adPolicyOf(cfg), recorder: { keep_days: 7, max_gb: 45 } };"
                 "const api = { putConfig: async (b) => { calls.push(b.recorder); return { server: b.server, recorder: { keep_days: 14, max_gb: 45 } }; } };"
                 "const $ = () => null, $$ = () => []; const noop = () => {};"
                 "const invalidate = noop, drawSave = noop, toast = noop, loadPlexStatus = noop, loadJellyfinStatus = noop,"
                 " reloadDvrAdminIfDestChanged = noop,"
                 " loadEmbyStatus = noop, tsdbClearHtml = () => '', keyHint = () => '', keySaved = () => false,"
                 " jfKeySaved = () => false, jfSignedIn = () => false;"
                 "const toastError = (t, e) => calls.push(['error', String(e)]); const warnAt = (...w) => calls.push(['warn', ...w]);"
                 "const drawGuide = () => calls.push(['draw', cfg.server.base_url]); const loadGuide = () => calls.push(['load']);")
        got = run(stubs + fn + "(async () => { const out = [];"
                  "for (const t of ['general', 'guide']) { tab = t; calls.length = 0; await save(); out.push([...calls]); }"
                  "console.log(JSON.stringify(out)); })();")
        limits = {"keep_days": 7, "max_gb": 45}
        self.assertEqual(got, [[limits, ["draw", "http://new:7780"]], [None, ["draw", "http://new:7780"], ["load"]]])

    def test_the_access_switch_is_sent_only_when_changed_here(self):
        """And taken from every answer: a page left open from before a change must not undo it, at its second save either."""
        js = source("settings.js")
        fn = re.search(r"^function accessOf\(.*?^}\n", js, re.S | re.M).group(0)
        before = re.search(r"^  const access = \{\}.*?(?=^  try \{)", js, re.S | re.M).group(0)
        after = re.search(r"^    Object\.assign\(d, accessOf\(cfg\)\);.*?(?=^    // The key fields empty again)", js, re.S | re.M).group(0)
        self.assertRegex(js, r"(?m)^      access,$")
        got = run(fn + """const root = {}, boxes = {}, $ = (sel) => (boxes[sel] ||= {}), $$ = () => [], out = [];
const saved = (signin) => ({ access: { require_signin_at_home: signin, collect_captions: !signin } });
for (const [shown, click, answer] of [[{}, {}, saved(true)], [{}, { signin_home: true }, saved(true)],
     [saved(true), { signin_home: false }, saved(false)]]) {
  let cfg = shown;
  const d = Object.assign(accessOf(cfg), click);
  for (let i = 0; i < 2; i++) {
    %s
    out.push(access);
    cfg = answer;
    %s
  }
  out.push(Object.values(boxes).map((b) => b.checked));
}
console.log(JSON.stringify(out));""" % (before, after))
        on, off = {"require_signin_at_home": True}, {"require_signin_at_home": False}
        self.assertEqual(got, [{}, {}, [True, False], on, {}, [True, False], off, {}, [False, True]])

    def test_a_blank_xmltv_source_warns_on_the_guide_tab(self):
        js = source("settings.js")
        self.assertRegex(js, r'warnAt\("guide", "Check XMLTV sources"')
        self.assertNotRegex(js, r'warnAt\("general", "Check XMLTV sources"')

    def test_client_settings_catalog_matches_the_dvr_bundle(self):
        # The expanded count is pinned, not the literal one: in the Dec 14
        # re-capture of clientSettings-VomK4BQP.js the catalog array holds 88
        # literal "{key:" entries and the bundle's own helpers (16 O(...) nav
        # toggles, 10 G(...), 4 R(...) hero groups of 4, 4 U(...)) expand it to
        # 134 settings, 118 of them non-deprecated. The earlier "89" was a
        # miscount of that same bundle.
        src = source("clientSettingsCatalog.js")
        settings = re.search(r"^export const SETTINGS = \[.*?^\];$", src, re.S | re.M).group(0)
        sidebar = re.search(r"^export const SIDEBAR = \[.*?^\];$", src, re.S | re.M).group(0)
        parts = (settings.replace("export const", "const", 1) + sidebar.replace("export const", "const", 1)
                 + re.search(r"^export const NAVIGATION_ITEMS_KEY.*?\n", src, re.M).group(0).replace("export const", "const", 1)
                 + re.search(r"^export const CHANNEL_COLLECTIONS_KEY.*?\n", src, re.M).group(0).replace("export const", "const", 1))
        got = run(parts + "console.log(JSON.stringify({keys: SETTINGS.map((s) => s.key),"
                    " sidebar: SIDEBAR.map((s) => s.value),"
                    " navKey: NAVIGATION_ITEMS_KEY, collectionsKey: CHANNEL_COLLECTIONS_KEY,"
                    " nonDeprecated: SETTINGS.filter((s) => !s.deprecated).length}));")
        keys = got["keys"]
        self.assertEqual(len(keys), 134)
        self.assertEqual(len(set(keys)), len(keys))          # unique keys
        self.assertEqual(got["nonDeprecated"], 118)
        # Present in the module as the dedicated-control keys, and -- as in
        # the bundle -- not catalog entries: a reset deletes catalog keys
        # (serverside.sourcelist included) and skips exactly these two.
        self.assertEqual(got["navKey"], "serverside.navigationitems")
        self.assertEqual(got["collectionsKey"], "serverside.channelcollections")
        self.assertNotIn("serverside.navigationitems", keys)
        self.assertNotIn("serverside.channelcollections", keys)
        self.assertEqual(got["sidebar"], ["channels:" + name for name in (
            "Home", "On Now", "Guide", "On Later", "Up Next", "TV Shows", "Movies", "Videos",
            "Collections", "Playlists", "Recordings", "News", "Sports", "Kids", "Schedule", "Search")])

    def _dvr_admin_page(self):
        # The Outputs DVR admin sections' own builders, loaders and dvrAdminAct (extracted like the other
        # settings tests) over a fake api that records every call. `admin` is what can("admin") answers,
        # `confirmAnswer` what confirmDialog answers; `asked` holds each dialog, `toasts` each toast.
        js = source("settings.js")
        self.assertIn('type="button" class="btn btn-sm" data-dvradmin-refresh="${esc(what)}"', js)
        self.assertIn('t.closest("[data-dvradmin]")', js)   # admin inputs never enter the draft or mark it dirty
        save_block = re.search(r"^async function save\(.*?^}\n", js, re.S | re.M).group(0)
        self.assertNotIn("dvrAdmin", save_block)            # admin state never reaches Settings save()

        catalog = source("clientSettingsCatalog.js")
        catalog_js = (re.search(r"^export const SETTINGS = \[.*?^\];$", catalog, re.S | re.M).group(0).replace("export const", "const", 1)
                      + re.search(r"^export const SIDEBAR = \[.*?^\];$", catalog, re.S | re.M).group(0).replace("export const", "const", 1)
                      + re.search(r"^export const NAVIGATION_ITEMS_KEY.*?\n", catalog, re.M).group(0).replace("export const", "const", 1)
                      + re.search(r"^export const CHANNEL_COLLECTIONS_KEY.*?\n", catalog, re.M).group(0).replace("export const", "const", 1))
        names = ["redrawDvrEditor", "resetDvrAdmin", "dvrAdminDest", "plural", "dvrAdminMissingIds", "dvrAdminClientWritesHtml", "dvrAdminRestored", "loadDvrAdmin", "dvrAdminErrorHtml", "dvrAdminField", "dvrAdminText", "dvrAdminItems",
                 "dvrAdminHead", "dvrAdminBackupsHtml", "dvrBackupListHtml", "dvrAdminFramesLine", "dvrAdminMaintenanceHtml",
                 "dvrAdminTrashHtml", "dvrAdminClientId", "dvrAdminClientName", "dvrAdminClientSeen",
                 "dvrAdminClientMatches", "dvrAdminClientRowHtml", "dvrAdminClientsListHtml", "dvrAdminValueText",
                 "dvrAdminSettingRow", "dvrAdminListText", "dvrAdminKeyLine", "dvrAdminSettingsHtml",
                 "dvrAdminClientEditorHtml", "dvrAdminClientsHtml", "dvrAdminEditorCurrent",
                 "drawDvrAdminBackups", "drawDvrAdminMaintenance", "drawDvrAdminClients",
                 "dvrActionKey", "syncDvrActions", "focusDvrRefresh", "replaceDvrSection", "replaceDvrClients", "drawDvrAdminClientList", "drawDvrAdminTrash"]
        fns = "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0) for n in names)
        fns += "".join(re.search(r"^async function %s\(.*?^}\n" % n, js, re.S | re.M).group(0)
                       for n in ("loadDvrAdminBackups", "loadDvrAdminMaintenance", "loadDvrAdminClients",
                                 "loadDvrAdminTrash", "openDvrAdminClient", "dvrAdminAct"))
        fns += re.search(r"^const DVR_MAINT = \[.*?^\];\n", js, re.S | re.M).group(0)
        stubs = """
const esc = (s) => String(s ?? "").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const icon = () => ""; const fmtAgo = (v) => "ago(" + v + ")";
let root = { querySelector: () => null }; const els = {};
let cfg = { channels_dvr: { url: "http://dvr-a:8089" } };   // the list's DVR, bound into download links
const $ = (sel) => (els[sel] ??= { innerHTML: "", ownerDocument: {}, querySelector: () => null });
const $$ = (sel) => els[sel] || [];
let admin = false, confirmAnswer = true; const asked = [], toasts = [];
const can = () => admin;
const confirmDialog = async (o) => { asked.push(o); return confirmAnswer; };
const toast = (...a) => { toasts.push(a); }; const toastError = (what, e) => { toasts.push([what, e.message, "bad"]); };
class FormData { constructor() { this.parts = []; } append(...a) { this.parts.push(a); } }
let dvrAdminStarted = false, dvrAdminFor = "";
let dvrAdminBackups = null, dvrAdminBackupsError = "";
let dvrAdminFrames = null, dvrAdminFramesError = "";
let dvrAdminMissing = null, dvrAdminMissingError = "";
let dvrAdminAwayOpen = false;
let dvrAdminClients = null, dvrAdminClientsError = "", dvrAdminClientQ = "", dvrAdminOpenCid = "", dvrAdminDraft = null;
let dvrAdminSettingsFor = "", dvrAdminSettings = null, dvrAdminGlobal = null, dvrAdminSettingsError = "", dvrAdminGlobalError = "", dvrAdminSettingsLoading = false;
let dvrAdminTrash = null, dvrAdminTrashError = "";
let dvrAdminTurns = { backups: 0, maintenance: 0, clients: 0, trash: 0, settings: 0 };
const dvrPending = new Set(), dvrClientWrites = new Set(); let dvrSubmission = 0;
const calls = []; let failTrash = false;
const CLIENTS = { total: 3, clients: [
  { id: "cid-live", hostname: "Living Room", alias: "Den TV", device: "AppleTV14,1", platform: "tvOS 27", connected: true, seen_at: 1797114000 },
  { id: "cid-stale", hostname: "Stale Box", device: "FireTV", platform: "Android", connected: false, seen_at: 1700000000 },
  { id: "cid-old", hostname: "Old iPad", device: "iPad8,6", platform: "iPadOS", connected: false, seen_at: 1600000000 }] };
const answers = {};   // what a write helper answers, by name
const write = (name) => async (...args) => { if (args.pop() !== "http://dvr-a:8089") throw new Error("wrong DVR"); calls.push(["POST", name, ...args.map((a) => a instanceof FormData ? a.parts.map(([k, v, n]) => [k, typeof v === "string" ? v : n]) : a)]);
  if (!admin) throw new Error("write helper called"); return answers[name] ?? { ok: true }; };
const api = {
  dvrBackups: async () => { calls.push("GET dvrBackups");
    return { backups: [{ name: "backup-2026-12-12.zip", time: "2026-12-12T03:00:00Z" },
      { name: "backup 2026-12-12 & co.zip", time: "2026-12-13T03:00:00Z" }],
      last_backup: "2026-12-12T03:00:00Z", path: "/mnt/channels-dvr" }; },
  dvrBackupDownloadURL: (name) => `/api/dvr/backups/download?name=${encodeURIComponent(name)}`,
  dvrFrames: async () => { calls.push("GET dvrFrames"); return { detected: [{ id: "f1" }, { id: "f2" }], count: 2 }; },
  dvrMissing: async () => { calls.push("GET dvrMissing"); return [{ id: "m1", path: "/media/gone movie.mp4" }]; },
  dvrClients: async () => { calls.push("GET dvrClients"); return CLIENTS; },
  dvrClientSettings: async (cid) => { calls.push("GET dvrClientSettings " + cid);
    return cid === "global" ? { "general.channelsort": "name", "general.kidsonlymodeenabled": "true" }
      : { "general.channelsort": "number", "serverside.navigationitems": "channels:Home,channels:Guide", "serverside.channelcollections": "coax-main,kids" }; },
  dvrTrash: async () => { calls.push("GET dvrTrash"); if (failTrash) throw new Error("trash broke");
    return [{ Name: "deleted-movie.mp4", deleted: "2026-12-10T00:00:00Z" }]; },
  dvrMaintenance: write("dvrMaintenance"), dvrRenameClient: write("dvrRenameClient"),
  dvrRemoveClient: write("dvrRemoveClient"), dvrSetClientSetting: write("dvrSetClientSetting"),
  dvrCopyClientSettings: write("dvrCopyClientSettings"), dvrResetClientSettings: write("dvrResetClientSettings"),
  dvrSetSidebar: write("dvrSetSidebar"), dvrSetChannelCollections: write("dvrSetChannelCollections"),
  dvrBackupCreate: write("dvrBackupCreate"), dvrBackupDelete: write("dvrBackupDelete"),
  dvrBackupRestore: write("dvrBackupRestore"), dvrBackupUpload: write("dvrBackupUpload"),
};
"""
        return stubs + catalog_js + fns

    def test_dvr_reads_send_the_displayed_destination(self):
        result = run(source("../api.js").replace("export ", "") + """
const calls = [];
globalThis.fetch = async (url) => {
  calls.push(new URL(url, "http://coax").searchParams.get("dvr"));
  return { ok: true, status: 200, text: async () => "{}" };
};
const dest = "http://dvr-a:8089";
Promise.all([api.dvrBackups(dest), api.dvrClients(dest), api.dvrClientSettings("den", dest),
             api.dvrTrash(dest), api.dvrMissing(dest), api.dvrFrames(dest)])
  .then(() => console.log(JSON.stringify(calls)));
""")
        self.assertEqual(result, ["http://dvr-a:8089"] * 6)

    def test_disconnected_client_stays_expanded_across_redraws(self):
        got = run(self._dvr_admin_page() + """
(async () => {
  dvrAdminClients = CLIENTS;
  let details;
  els["#dvrAdminClientList"] = {
    ownerDocument: {}, querySelector: (sel) => sel === "details" ? details : null,
    set innerHTML(html) {
      details = { querySelector: () => null, open: html.includes("<details open"), editor: html.includes("data-dvrclienteditor") };
    }
  };
  drawDvrAdminClientList();
  const states = [details.open];
  details.open = true;
  const pending = openDvrAdminClient("cid-old");
  states.push(details.open && details.editor);
  await pending;
  states.push(details.open && details.editor);
  await openDvrAdminClient("cid-old");
  states.push(details.open && !details.editor);
  console.log(JSON.stringify(states));
})();""")
        self.assertEqual(got, [False, True, True, True])

    def test_disconnected_clients_remember_expansion_without_an_editor(self):
        got = run(self._dvr_admin_page() + """
(async () => {
  let details;
  els["#dvrAdminClients"] = els["#dvrAdminClientList"] = {
    ownerDocument: {}, querySelector: (sel) => sel === "details" ? details : null,
    set innerHTML(html) { details = html.includes("<details") ? { open: false, querySelector: () => null } : null; }
  };
  await loadDvrAdminClients();
  details.open = true;
  function search() {
    for (const q of ["old", "nothing", ""]) {
      dvrAdminClientQ = q;
      drawDvrAdminClientList();
    }
    return details.open;
  }
  const states = [search()];
  details.open = true;
  const read = api.dvrClients;
  api.dvrClients = async () => { throw Error("offline"); };
  await loadDvrAdminClients();
  api.dvrClients = read;
  await loadDvrAdminClients();
  states.push(details.open);
  details.open = false;
  states.push(search());
  details.open = true;
  resetDvrAdmin();
  await loadDvrAdminClients();
  states.push(details.open);
  console.log(JSON.stringify(states));
})();""")
        self.assertEqual(got, [True, True, False, False])

    def test_pending_dvr_action_is_scoped_to_the_server_client_and_target(self):
        got = run(self._dvr_admin_page() + """
const key = (cid, name, action) => dvrActionKey({
  dataset: {dvract: "rename", name, action},
  closest: () => ({dataset: {dvrclienteditor: cid}})
});
dvrPending.add(key("a"));
const pending = (...args) => dvrPending.has(key(...args));
const states = [pending("a"), pending("b"), pending("a", "backup.zip"), pending("a", "", "scan")];
cfg.channels_dvr.url = "http://dvr-b:8089";
states.push(pending("a"));
console.log(JSON.stringify(states));""")
        self.assertEqual(got, [True, False, False, False, False])

    def test_disconnected_editor_returns_when_client_list_changes(self):
        got = run(self._dvr_admin_page() + """
(async () => {
  dvrAdminClients = CLIENTS;
  let details, focused, rows;
  els["#dvrAdminClients"] = els["#dvrAdminClientList"] = {
    ownerDocument: { get activeElement() { return focused; } },
    contains: row => rows.includes(row),
    querySelector: (sel) => sel === "details" ? details : null,
    querySelectorAll: () => rows,
    set innerHTML(html) {
      focused = null;
      const away = html.split("<details")[1];
      const cid = away?.match(/data-dvrclienteditor="([^"]+)"/)?.[1];
      details = away && { open: away.startsWith(" open"), contains: row => away.includes(row.dataset.dvrclient),
        querySelector: () => cid && { dataset: { dvrclienteditor: cid } } };
      rows = Array.from(html.matchAll(/data-dvrclient="([^"]+)"/g), ([_, dvrclient]) => ({
        dataset: { dvrclient }, closest() { return this; }, focus() { focused = this; }
      }));
    }
  };
  dvrAdminClientQ = "old";
  await openDvrAdminClient("cid-old");
  rows[0].focus();
  dvrAdminClientQ = "";
  drawDvrAdminClientList();
  const states = [details.open, focused?.dataset.dvrclient];
  details.open = false;
  focused = null;
  drawDvrAdminClientList();
  states.push(details.open);
  const read = api.dvrClients;
  api.dvrClients = async () => { throw Error("offline"); };
  await loadDvrAdminClients();
  api.dvrClients = read;
  await loadDvrAdminClients();
  states.push(details.open);
  details.open = false;
  await openDvrAdminClient("cid-live");
  states.push(details.open);
  rows[0].focus();
  CLIENTS.clients[0].connected = false;
  await loadDvrAdminClients();
  states.push(details.open, focused?.dataset.dvrclient);
  CLIENTS.clients.shift();
  details.open = false;
  await loadDvrAdminClients();
  states.push(details.open, focused == null);
  console.log(JSON.stringify(states));
})();""")
        self.assertEqual(got, [True, "cid-old", False, True, False, True, "cid-live", False, True])

    def test_settings_dvr_admin_read_sections(self):
        # What a manager gets: the reads. Sections render from the payloads, a failed read is a
        # per-section callout that breaks nothing else, every recorded call is a GET read helper, and
        # there is no button or field that changes Channels DVR.
        script = self._dvr_admin_page() + """
(async () => {
  await loadDvrAdminBackups(); await loadDvrAdminMaintenance(); await loadDvrAdminClients(); await loadDvrAdminTrash();
  const out = { backups: els["#dvrAdminBackups"].innerHTML, maintenance: els["#dvrAdminMaintenance"].innerHTML,
    clients: els["#dvrAdminClients"].innerHTML, trashOk: els["#dvrAdminTrash"].innerHTML,
    search: dvrAdminClientsListHtml(CLIENTS, "stale", "", () => "") };
  await openDvrAdminClient("cid-live");
  out.editor = els["#dvrAdminClientList"].innerHTML;
  await openDvrAdminClient("cid-live");
  out.closed = els["#dvrAdminClientList"].innerHTML;
  failTrash = true; await loadDvrAdminTrash();
  out.trashErr = els["#dvrAdminTrash"].innerHTML;
  out.backupsAfter = els["#dvrAdminBackups"].innerHTML;
  out.all = Object.values(els).map((e) => e.innerHTML).join("");
  out.calls = calls;
  console.log(JSON.stringify(out));
})();"""
        got = run(script)
        self.assertTrue(got["calls"])
        self.assertTrue(all(isinstance(c, str) and c.startswith("GET ") for c in got["calls"]), got["calls"])
        self.assertNotIn("data-dvract", got["all"])     # a manager sees no write button
        self.assertNotIn("data-dvrf", got["all"])
        self.assertIn("GET dvrClientSettings cid-live", got["calls"])
        self.assertIn("GET dvrClientSettings global", got["calls"])
        # Backups: last-backup line and Name|Time|Download table. The download is a plain GET anchor
        # through api.dvrBackupDownloadURL (encoded name, download attr) — still no write helper called.
        self.assertIn("Last backup:", got["backups"])
        self.assertIn("backup-2026-12-12.zip", got["backups"])
        self.assertIn("2026-12-12T03:00:00Z", got["backups"])
        self.assertIn('href="/api/dvr/backups/download?name=backup-2026-12-12.zip" download>Download</a>', got["backups"])
        self.assertIn('href="/api/dvr/backups/download?name=backup%202026-12-12%20%26%20co.zip" download>Download</a>', got["backups"])
        self.assertNotIn("Downloads are not available yet", got["backups"])
        self.assertNotIn("Back up now", got["backups"])
        for section, what in ((got["backups"], "backups"), (got["maintenance"], "maintenance"),
                              (got["clients"], "clients"), (got["trashOk"], "trash")):
            self.assertIn('type="button" class="btn btn-sm" data-dvradmin-refresh="%s"' % what, section)
        # Maintenance: frames line + read-only missing list, no checkboxes or action buttons.
        self.assertIn("Frames: 2 frames detected", got["maintenance"])
        self.assertIn("Missing content (1)", got["maintenance"])
        self.assertIn("/media/gone movie.mp4", got["maintenance"])
        self.assertNotIn("checkbox", got["maintenance"])
        self.assertEqual(got["maintenance"].count("<button"), 1)   # its Refresh only
        # Trash: name, deleted date and count.
        self.assertIn("1 item in Trash", got["trashOk"])
        self.assertIn("deleted-movie.mp4", got["trashOk"])
        self.assertIn("2026-12-10T00:00:00Z", got["trashOk"])
        # Clients: connected first, the rest in a collapsed details; search expands across all.
        self.assertIn("3 clients in the registry", got["clients"])
        self.assertIn("Not connected (2) — show", got["clients"])
        self.assertIn("<details", got["clients"])
        self.assertNotIn("<details open", got["clients"])
        self.assertLess(got["clients"].index("Den TV"), got["clients"].index("<details"))
        self.assertLess(got["clients"].index("<details"), got["clients"].index("Stale Box"))
        self.assertIn("Stale Box", got["search"])
        self.assertNotIn("<details", got["search"])
        # The inline read editor: registry fields, grouped settings (client vs global/default), sidebar
        # and collections as text — and nothing that looks submittable.
        ed = got["editor"]
        for needle in ("Living Room", "Den TV", "AppleTV14,1", "tvOS 27", "Connected:", "Last seen", "ago(",
                       "general.channelsort", "This client: <strong>number</strong>", "global: name",
                       "inherits", "global: true", "Sidebar:", "Home, Guide", "set for this client",
                       "Channel collections:", "coax-main, kids"):
            self.assertIn(needle, ed)
        self.assertNotIn("<input", ed)
        self.assertIn('href="#/dvr?device=Living%20Room"', ed)
        self.assertEqual(ed.count("<button"), ed.count("data-dvrclient="))
        self.assertNotIn("data-dvract=", ed)
        self.assertNotIn("data-dvrclienteditor", got["closed"])   # clicking the row again folds it away
        # A failed Trash read is its own callout; the other sections still render.
        self.assertIn("callout", got["trashErr"])
        self.assertIn("Trash could not be read.", got["trashErr"])
        self.assertIn("trash broke", got["trashErr"])
        self.assertIn("backup-2026-12-12.zip", got["backupsAfter"])

    def _dvr_admin_writes(self, body):
        # Runs `body` (JS, inside an async function) as an admin with every section loaded and the
        # connected client's editor open. act(dataset) clicks one button; W() takes the write calls made
        # since the last W(). Answers {out, html: every section's markup, asked, toasts}.
        return run(self._dvr_admin_page() + """
(async () => {
  admin = true;
  await loadDvrAdminBackups(); await loadDvrAdminMaintenance(); await loadDvrAdminClients(); await loadDvrAdminTrash();
  await openDvrAdminClient("cid-live");
  const html = Object.fromEntries(Object.entries(els).map(([k, e]) => [k, e.innerHTML]));
  const act = (dataset) => dvrAdminAct({ dataset });
  const W = () => calls.splice(0).filter((c) => Array.isArray(c)).map((c) => c.slice(1));
  W(); const out = {};
  """ + body + """
  console.log(JSON.stringify({ out, html, asked, toasts }));
})();""")

    def test_client_editor_survives_hidden_list_and_does_not_copy_to_another_client(self):
        got = self._dvr_admin_writes("""
  globalThis.document = { activeElement: null };
  const field = { dataset: { dvrf: "alias", edited: "1" }, value: "New name" };
  const editor = (cid) => ({ dataset: { dvrclienteditor: cid }, contains: () => false,
                            querySelectorAll: () => [field] });
  let current = editor("cid-live");
  root.querySelector = () => current;
  redrawDvrEditor(() => { current = null; });
  redrawDvrEditor(() => {});
  field.value = "";
  redrawDvrEditor(() => { current = { ...editor("cid-live"), querySelectorAll: () => [] }; });
  redrawDvrEditor(() => { current = editor("cid-live"); });
  out.restored = field.value;
  redrawDvrEditor(() => { current = null; });
  field.value = "";
  redrawDvrEditor(() => { current = editor("cid-stale"); });
  out.other = field.value;
""")
        self.assertEqual(got["out"], {"restored": "New name", "other": ""})

    def test_old_restore_cannot_discard_edits_on_a_new_visit(self):
        got = self._dvr_admin_writes("""
  api.dvrBackupRestore = async () => {
    resetDvrAdmin();
    dvrAdminOpenCid = "new-visit";
    return { ok: true };
  };
  await act({ dvract: "backup-restore", name: "test.zip" });
  out.open = dvrAdminOpenCid;
""")
        self.assertEqual(got["out"]["open"], "new-visit")

    def test_hidden_draft_clears_on_save_and_a_second_client_write_is_refused(self):
        got = self._dvr_admin_writes("""
  let finish;
  api.dvrSetSidebar = () => new Promise(resolve => { finish = resolve; });
  const item = { checked: true, value: "guide", dataset: { edited: "1" } };
  els["[data-dvrside]"] = [item];
  const saving = act({dvract: "sidebar"});
  const edits = new Map([["side:guide", [item.dataset.edited, true]], ["alias", ["1", "New name"]]]);
  dvrAdminDraft = { cid: "cid-live", edits };
  els["[data-dvrside]"] = [];
  await act({dvract: "setting-clear"});
  out.during = W().length;
  finish();
  await saving;
  out.keys = [...edits.keys()];
  await act({dvract: "setting-clear"});
  out.after = W().length;
""")
        self.assertEqual(got["out"], {"during": 0, "keys": ["alias"], "after": 1})

    def test_failed_sidebar_write_keeps_draft_until_success(self):
        got = self._dvr_admin_writes("""
  const item = { checked: true, value: "channels:Guide", dataset: { edited: "1" } };
  els["[data-dvrside]"] = [item];
  const send = api.dvrSetSidebar;
  api.dvrSetSidebar = async () => { throw new Error("offline"); };
  await act({dvract: "sidebar"});
  out.failed = !!item.dataset.edited;
  api.dvrSetSidebar = async () => { item.dataset.edited = "1"; };
  await act({dvract: "sidebar"});
  out.changed = !!item.dataset.edited;
  api.dvrSetSidebar = send;
  await act({dvract: "sidebar"});
  out.saved = !!item.dataset.edited;
""")
        self.assertEqual(got["out"], {"failed": True, "changed": True, "saved": False})

    def test_dvr_admin_maintenance_buttons(self):
        got = self._dvr_admin_writes("""
  out.plain = [];
  for (const a of DVR_MAINT.map(([a]) => a).filter((a) => a !== "guide-force" && a !== "clear-cache")) { await act({ dvract: "maint", action: a }); out.plain.push(...W()); }
  out.askedPlain = asked.length;
  await act({ dvract: "maint", action: "guide-force" }); await act({ dvract: "maint", action: "clear-cache" });
  answers.dvrMaintenance = { requested: ["m1"], pruned: ["m1"], not_pruned: [] };
  await act({ dvract: "maint", action: "prune-deleted" });
  out.confirmed = W();
  confirmAnswer = false;
  for (const a of ["guide-force", "clear-cache", "prune-deleted"]) await act({ dvract: "maint", action: a });
  out.refused = W();""")
        out, html = got["out"], got["html"]["#dvrAdminMaintenance"]
        plain = ["scan", "prune-imports", "reindex", "movieinfo", "fingerprint", "guide-fetch", "virtual", "logos", "frames"]
        self.assertEqual(out["plain"], [["dvrMaintenance", a, {}] for a in plain])
        self.assertEqual(out["askedPlain"], 0)
        self.assertEqual(out["confirmed"], [["dvrMaintenance", "guide-force", {"confirm": True}],
                                            ["dvrMaintenance", "clear-cache", {"confirm": True}],
                                            ["dvrMaintenance", "prune-deleted", {"ids": ["m1"]}]])
        self.assertEqual(out["refused"], [])                 # a refused confirm calls nothing
        self.assertEqual(len(got["asked"]), 6)
        # One button for each of dvradmin.MAINTENANCE's actions, and none for anything else.
        from app import dvradmin
        self.assertEqual(sorted(re.findall(r'data-dvract="maint" data-action="([a-z-]+)"', html)), sorted(dvradmin.MAINTENANCE))
        # A job is only started: no toast says it is done.
        started = [t for t in got["toasts"] if t[0].endswith(": started")]
        self.assertEqual(len(started), 11)
        self.assertIn(["1 item moved to Trash", "", "ok"], got["toasts"])

    def test_dvr_admin_client_buttons(self):
        got = self._dvr_admin_writes("""
  els['[data-dvrf="alias"]'] = { value: " Den " }; els['[data-dvrf="key"]'] = { value: "general.channelsort" };
  els['[data-dvrf="value"]'] = { value: "" }; els['[data-dvrf="slugs"]'] = { value: "coax-main, kids,," };
  els['[data-dvrf="src"]'] = { value: "global" };
  els["[data-dvrside]"] = [{ checked: true, value: "channels:Guide" }, { checked: false, value: "channels:Home" }];
  for (const a of ["rename", "setting", "setting-clear", "sidebar", "collections", "copy", "reset", "remove"]) await act({ dvract: a });
  out.confirmed = W(); out.asked = asked.map((a) => a.title);
  await openDvrAdminClient("cid-live"); confirmAnswer = false;
  for (const a of ["copy", "reset", "remove"]) await act({ dvract: a });
  out.refused = W();
  confirmAnswer = true;
  els["[data-dvrside]"] = Array.from({ length: 16 }, (_, i) => ({ checked: true, value: "x" + i }));
  await act({ dvract: "sidebar" }); out.tooMany = W();""")
        out, ed = got["out"], got["html"]["#dvrAdminClientList"]
        self.assertEqual(out["confirmed"], [
            ["dvrRenameClient", "cid-live", "Den"],
            ["dvrSetClientSetting", "cid-live", "general.channelsort", ""],      # Set with no value: set empty
            ["dvrSetClientSetting", "cid-live", "general.channelsort", None],    # Back to default: inherit
            ["dvrSetSidebar", "cid-live", ["channels:Guide"]],
            ["dvrSetChannelCollections", "cid-live", ["coax-main", "kids"]],
            ["dvrCopyClientSettings", "global", "cid-live"],
            ["dvrResetClientSettings", "cid-live"],
            ["dvrRemoveClient", "cid-live"]])
        self.assertEqual(out["asked"], ["Copy settings to this client?", "Reset this client's settings?", "Remove this client?"])
        self.assertEqual(out["refused"], [])
        self.assertEqual(out["tooMany"], [])                 # over 15 sidebar items never reaches the server
        for act in ("rename", "remove", "setting", "setting-clear", "sidebar", "collections", "copy", "reset"):
            self.assertEqual(ed.count('data-dvract="%s"' % act), 1, act)
        self.assertIn('data-dvrf="alias" value="Den TV"', ed)
        self.assertIn('<option value="general.channelsort">', ed)
        self.assertIn('data-dvrside value="channels:Home" checked', ed)       # the sidebar it has now is ticked
        self.assertIn('data-dvrside value="channels:Search">', ed)
        self.assertIn('data-dvrf="slugs" value="coax-main, kids"', ed)
        self.assertIn('<option value="global">Global settings</option><option value="cid-stale">Stale Box</option>', ed)

    def test_dvr_admin_backup_buttons(self):
        got = self._dvr_admin_writes("""
  const name = "backup-2026-12-12.zip";
  els['[data-dvrf="file"]'] = { files: [{ name: "mine.zip" }] };
  for (const a of ["backup-create", "backup-delete", "backup-restore", "backup-upload"]) await act({ dvract: a, name });
  out.open = dvrAdminOpenCid; out.confirmed = W(); out.messages = asked.map((a) => a.message);
  answers.dvrBackupRestore = { ok: false, state: "still-down", path: "/mnt/channels-dvr" };
  await act({ dvract: "backup-restore", name }); W(); out.down = toasts[toasts.length - 1];
  answers.dvrBackupRestore = { ok: false, state: "unconfirmed" };
  await act({ dvract: "backup-restore", name }); W(); out.unconfirmed = toasts[toasts.length - 1];
  confirmAnswer = false;
  for (const a of ["backup-delete", "backup-restore", "backup-upload"]) await act({ dvract: a, name });
  out.refused = W();
  confirmAnswer = true; els['[data-dvrf="file"]'] = { files: [] };
  await act({ dvract: "backup-upload" }); out.noFile = W();""")
        out, html = got["out"], got["html"]["#dvrAdminBackups"]
        name = "backup-2026-12-12.zip"
        self.assertEqual(out["open"], "")
        self.assertEqual(out["confirmed"], [["dvrBackupCreate"], ["dvrBackupDelete", name], ["dvrBackupRestore", name],
                                            ["dvrBackupUpload", [["confirm", "true"], ["file", "mine.zip"]]]])
        self.assertEqual(out["refused"], [])
        self.assertEqual(out["noFile"], [])
        self.assertEqual(len(out["messages"]), 3)
        for message in out["messages"][1:]:                  # both restores say what a restore costs
            self.assertIn("Channels DVR restarts, and every recording in progress is cut.", message)
        self.assertEqual(out["unconfirmed"][0], "The restore could not be confirmed")
        self.assertIn("may not have been restored", out["unconfirmed"][1])
        self.assertEqual(out["down"][0], "Channels DVR has not come back yet")
        self.assertIn("/mnt/channels-dvr", out["down"][1])
        self.assertEqual(html.count('data-dvract="backup-restore"'), 2)
        self.assertEqual(html.count('data-dvract="backup-delete"'), 2)
        for needle in ('data-dvract="backup-create"', 'data-dvract="backup-upload"', 'type="file"'):
            self.assertIn(needle, html)
        self.assertEqual(html.count(" download>Download</a>"), 2)

    def test_dvr_admin_reads_reload_when_the_saved_dvr_destination_changes(self):
        # Fable review: the admin panels loaded once per mount, so saving a different
        # DVR URL left the old server's backups/clients on screen (and its download
        # links addressing the new server). The reads are keyed by the saved
        # destination now: a URL (or enabled) change resets and reloads them.
        js = source("settings.js")
        save_block = re.search(r"^async function save\(.*?^}\n", js, re.S | re.M).group(0)
        self.assertIn("reloadDvrAdminIfDestChanged()", save_block)   # save() runs the invalidation
        fns = "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0)
                      for n in ("dvrAdminDest", "resetDvrAdmin", "reloadDvrAdminIfDestChanged", "loadDvrAdmin"))
        fns += re.search(r"^async function loadDvrAdminBackups\(.*?^}\n", js, re.S | re.M).group(0)
        stubs = """
let cfg = { channels_dvr: { url: "http://dvr-a:8089", enabled: true } };
let tab = "outputs", root = {};
let dvrAdminStarted = false, dvrAdminFor = "";
let dvrAdminBackups = null, dvrAdminBackupsError = "";
let dvrAdminFrames = null, dvrAdminFramesError = "";
let dvrAdminMissing = null, dvrAdminMissingError = "";
let dvrAdminAwayOpen = false;
let dvrAdminClients = null, dvrAdminClientsError = "", dvrAdminClientQ = "", dvrAdminOpenCid = "", dvrAdminDraft = null;
let dvrAdminSettingsFor = "", dvrAdminSettings = null, dvrAdminGlobal = null, dvrAdminSettingsError = "", dvrAdminGlobalError = "", dvrAdminSettingsLoading = false;
let dvrAdminTrash = null, dvrAdminTrashError = "";
let dvrAdminTurns = { backups: 0, maintenance: 0, clients: 0, trash: 0, settings: 0 };
const calls = [];
const api = { dvrBackups: async () => { calls.push("backups " + cfg.channels_dvr.url);
  return { backups: [{ name: cfg.channels_dvr.url.includes("dvr-a") ? "A-only.zip" : "B-only.zip" }] }; } };
const drawDvrAdminBackups = () => {}, drawDvrAdminMaintenance = () => {},
  drawDvrAdminClients = () => {}, drawDvrAdminTrash = () => {};
const loadDvrAdminMaintenance = () => calls.push("maintenance " + cfg.channels_dvr.url),
  loadDvrAdminClients = () => calls.push("clients " + cfg.channels_dvr.url),
  loadDvrAdminTrash = () => calls.push("trash " + cfg.channels_dvr.url);
"""
        got = run(stubs + fns + """
(async () => {
  loadDvrAdmin(); await Promise.resolve(); await Promise.resolve();
  const first = dvrAdminBackups.backups[0].name, afterFirst = calls.length;
  loadDvrAdmin(); await Promise.resolve();   // same destination: no reload
  const sameDest = calls.length;
  cfg.channels_dvr.url = "http://dvr-b:8089";   // what a save of a new DVR URL lands in cfg
  reloadDvrAdminIfDestChanged(); await Promise.resolve(); await Promise.resolve();
  const second = dvrAdminBackups.backups[0].name;
  cfg.channels_dvr.enabled = false; loadDvrAdmin(); await Promise.resolve(); await Promise.resolve();
  console.log(JSON.stringify({ first, afterFirst, sameDest, second, calls,
    enabledKey: dvrAdminFor }));
})();
""")
        self.assertEqual(got["first"], "A-only.zip")
        self.assertEqual(got["sameDest"], got["afterFirst"])       # unchanged destination: loaded once
        self.assertEqual(got["second"], "B-only.zip")              # new URL: old server's data replaced
        self.assertIn("backups http://dvr-b:8089", got["calls"])
        self.assertIn("backups http://dvr-b:8089", got["calls"])
        self.assertTrue(got["enabledKey"].endswith("|false"))      # toggling enabled also re-keys


    def test_web_js_files_parse_and_have_no_python_comments(self):
        # A `#` comment line in a page module is a SyntaxError that rejects the whole
        # module before mount() runs (CodeRabbit critical on settings.js). Parse every
        # web JS file with Node when available, and always guard the line shape.
        web = os.path.join(os.path.dirname(__file__), "..", "app", "web")
        files = []
        for root, _dirs, names in os.walk(web):
            files += [os.path.join(root, n) for n in names if n.endswith(".js")]
        self.assertTrue(files)
        for path in files:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    self.assertIsNone(re.match(r"^\s*#\s", line), "%s: %r" % (path, line))
        if NODE:
            for path in files:
                out = subprocess.run([NODE, "--check", path], capture_output=True, text=True, timeout=30)
                self.assertEqual(out.returncode, 0, "%s:\n%s" % (path, out.stderr))


def web(*parts):
    with open(os.path.join(PAGES, "..", *parts), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(NODE, "node is not installed")
class RoleUiTests(unittest.TestCase):
    """What each role sees. The server check (test_roles.py) is the real one."""

    CAN = re.search(r"^const ROLES = .*?^}\n", web("ui.js"), re.S | re.M).group(0).replace("export ", "")
    ESC = "const esc = (s) => String(s ?? '').replace(/\"/g, '&quot;'); const icon = () => '';"

    def as_role(self, role, script):
        body = {} if role is None else {"role": role}
        return run("globalThis.document = { body: { dataset: %s } };" % json.dumps(body) + self.CAN + script)

    def test_can(self):
        ask = "console.log(JSON.stringify(['viewer', 'manager', 'admin'].map(can)))"
        for role, want in (("viewer", [True, False, False]), ("recorder", [True, False, False]),
                           ("manager", [True, True, False]), ("admin", [True, True, True]),
                           ("owner", [False, False, False]), (None, [True, True, True])):   # not known yet: the server refuses
            self.assertEqual(self.as_role(role, ask), want, role)

    def test_the_pages_of_each_role(self):
        app = web("app.js")
        script = re.search(r"^const PAGES = \[.*?^\];\n", app, re.S | re.M).group(0) \
            + re.search(r"^const pages = .*\n", app, re.M).group(0) + "console.log(JSON.stringify(pages().map((p) => p.id)))"
        for role in ("viewer", "recorder"):
            self.assertEqual(self.as_role(role, script), ["guide"])
        self.assertEqual(self.as_role("manager", script), [p for p in self.as_role("admin", script) if p != "users"])
        self.assertIn("settings", self.as_role("manager", script))

    def test_nothing_starts_until_the_role_is_known(self):
        app = web("app.js")
        script = app[app.index("// The role comes first"):]
        got = self.as_role(None, """const out = [], el = { innerHTML: "", querySelector: () => el };
const $ = () => el, window = { addEventListener() {} }, setInterval = () => {}, setTimeout = (fn) => { out.push("wait", !!el.innerHTML); fn(); };
let fails = 2;
const api = { me: async () => { if (fails-- > 0) throw new Error("offline"); return { user: "Sam", role: "viewer" }; } };
const showWho = (me) => out.push(me.user), route = () => out.push("route", can("manager")), health = () => out.push("health");
const pollNotes = () => out.push("notes"), refreshNetwork = async () => out.push("network"), adoptZone = () => out.push("zone");
%s
setImmediate(() => console.log(JSON.stringify(out)));""" % script)
        self.assertEqual(got, ["wait", True, "wait", True, "Sam", "route", False, "health"])

    def test_settings_has_ads_vpn_and_access_for_an_admin_only(self):
        script = "let cfg = {};" + re.search(r"^const TABS = \[.*?^let tab", source("settings.js"), re.S | re.M).group(0)[:-len("let tab")] \
            + "console.log(JSON.stringify(TABS.map(([id]) => id)))"
        tabs = self.as_role("admin", script)
        admin = {"ads", "vpn", "access"}
        self.assertTrue(admin.issubset(tabs))
        self.assertEqual(self.as_role("manager", script), [t for t in tabs if t not in admin])

    def test_admin_controls_are_marked(self):
        marks = {
            "channels.js": ['data-act="sel-delete"', "data-del "],
            "lineups.js": ['data-act="delete"', 'data-act="${dest}-remove"'],
            "logs.js": ['data-view="audit"', 'href="/api/log/download"'],
            "status.js": ["data-job="],
            "providers.js": ['data-act="add"', 'data-act="delete"', "data-addline", "data-rmline="],
            "settings.js": ["data-bkrestore=", "data-bkdel=", 'href="/api/backups/', "data-rmsrc=", "data-plexconnect",
                            "data-plexdisconnect", "data-jfconnect", "data-jfdisconnect",
                            "api.dvrBackupDownloadURL("],
        }
        for page, controls in marks.items():
            tags = re.findall(r"<(?:button|a)\b[^\n]*?>(?=\$|[A-Z<])", source(page))
            for control in controls:
                found = [t for t in tags if control in t]
                self.assertTrue(found, (page, control))
                for tag in found:
                    self.assertIn('data-need="admin"', tag[tag.rindex("<button" if "<button" in tag else "<a"):], (page, control))
        css = web("app.css")
        self.assertIn('body[data-role="manager"] [data-need="admin"] { display: none !important; }', css)

    def test_a_device_row(self):
        fn = re.search(r"^const DEVICE_KIND = .*?^export function deviceRow.*?^}\n", source("settings.js"), re.S | re.M).group(0).replace("export ", "")
        device = {"id": "ab12", "name": 'Den "<b>TV', "user": "Sam<", "kind": "tv", "cap": "viewer", "created": 1, "used": 5}
        row = run(ui_esc() + "const fmtAgo = (t) => `${t} d ago`;" + fn + "console.log(JSON.stringify(deviceRow(%s)))" % json.dumps(device))
        self.assertIn('data-dvrevoke="ab12" data-n="Den &quot;&lt;b&gt;TV"', row)   # the name comes from the TV
        self.assertIn("TV · Sam&lt; · last used 5 d ago", row)
        self.assertNotIn("<b>", row)

    def test_a_device_load_overtaken_by_another_or_by_a_revoke_draws_nothing(self):
        js = source("settings.js")
        fns = re.search(r"^let devicesHtml = .*?^async function loadDevices\(.*?^}\n", js, re.S | re.M).group(0)
        revoke = re.search(r"^  if \(t\.dataset\.dvrevoke != null\) \{\n.*?^  }\n", js, re.S | re.M).group(0)
        got = run("""
const list = { innerHTML: "" }, root = {}, waiting = [], shown = [];
const $ = (sel) => (sel === "#dvList" ? list : null), esc = String, deviceRow = (d) => d.id;
const toast = () => {}, toastError = () => {}, confirmDialog = async () => true, busy = (t, fn) => fn();
const answer = (...ids) => ({ devices: ids.map((id) => ({ id, used: 0 })) });
const api = { devices: () => new Promise((ok, no) => waiting.push({ ok, no })), revokeDevice: async () => answer("b") };
""" + fns + "async function revoke(t) {\n" + revoke + """}
(async () => {
  const load = () => { loadDevices(); return waiting.at(-1); };
  const drawn = async () => { await new Promise((ok) => setTimeout(ok, 0)); shown.push(list.innerHTML); };
  const first = load(), second = load();
  second.ok(answer("a", "b")); await drawn();
  first.ok(answer("old")); await drawn();                   // the older load answers last
  const slow = load(), failed = load();
  await revoke({ dataset: { dvrevoke: "a", n: "Den" } }); await drawn();
  slow.ok(answer("a", "b")); failed.no(new Error("gone")); await drawn();   // both asked before the revoke
  load().ok(answer("b", "c")); await drawn();
  console.log(JSON.stringify(shown));
})();""")
        self.assertEqual(got, ["ab", "ab", "b", "b", "bc"])

    def test_the_sign_in_switch_marks_the_settings_changed(self):
        handler = re.search(r'^  form\.addEventListener\("input", (\(e\) => \{.*?^  })\);\n', source("settings.js"), re.S | re.M).group(1)
        got = run("""
let dirty = 0; const draft = {}, markDirty = () => dirty++;
const input = %s;
const field = (name) => ({ dataset: {}, closest: () => null, matches: (sel) => sel === `[${name}]`, checked: true });
input({ target: field("data-signinhome") });
console.log(JSON.stringify([dirty, draft]));""" % handler)
        self.assertEqual(got, [1, {"signin_home": True}])

    def test_the_audit_names_devices_and_who_used_them_at_home(self):
        fn = re.search(r"^const EVENT = .*?^export function auditRow.*?^}\n", source("logs.js"), re.S | re.M).group(0).replace("export ", "")
        base = {"at": "2026-12-22T10:00:00+00:00", "ip": "192.168.1.5", "via": "local", "user": "Sam"}
        cases = [
            (dict(event="login", via_client=True), ["Sam", "Signed in", "coax app"]),
            (dict(event="login", user="local"), ["local"]),
            (dict(event="device_added", name="Den <b>TV", kind="tv", profile="Kid"), ["Device added", "Den &lt;b&gt;TV · for Kid"]),
            (dict(event="device_revoked", name="Den TV", kind="tv"), ["Device revoked", "Den TV"]),
            (dict(event="link_started", user="-", name="Den TV", kind="tv"), ["Link started", "Den TV"]),
            (dict(event="link_approved", name="Den TV", kind="tv", role="viewer", account="Sam"), ["Link approved", "Den TV · for Sam · viewer"]),
            (dict(event="link_failed"), ["badge-warn", "Wrong link code"]),
            (dict(event="invite_failed"), ["badge-warn", "Wrong or ended invite link"]),
            (dict(event="invite_code_failed"), ["badge-warn", "Wrong email code"]),
            (dict(event="login_failed", name="Kid", pin=True), ["badge-warn", "as Kid (wrong PIN)"]),
        ]
        rows = run(ui_esc() + fn + "console.log(JSON.stringify(%s.map(auditRow)))" % json.dumps([dict(base, **c) for c, _ in cases]))
        for (case, texts), row in zip(cases, rows):
            for text in texts:
                self.assertIn(text, row, case)
            self.assertNotIn("<b>", row)
            self.assertEqual("<td>local</td>" in row, case.get("user") == "local", case)

    def test_a_manager_is_not_asked_for_the_addresses_an_admin_sets(self):
        js = source("settings.js")
        for box in ('id="sBase"', 'id="sPort"', 'id="sDvr"'):
            card = js[:js.index(box)]
            self.assertIn('data-need="admin"', card[card.rindex("<section" if "sDvr" in box else '<div class="field"'):], box)
        check = re.search(r"^  if \(!d\.base_url.*\n", js, re.M).group(0)
        script = "const warnAt = () => 'asked', d = { base_url: '' }; console.log(JSON.stringify((() => { %s return ''; })()))" % check
        self.assertEqual([self.as_role(role, script) for role in ("manager", "admin")], ["", "asked"])

    def test_a_manager_is_not_sent_to_an_address_an_admin_sets(self):
        stubs = "const esc = String, icon = () => ''; const dvr = { a: { dvr_url_set: false }, b: { base_url_set: false } };"
        script = stubs + re.search(r"^function dvrBlock.*?^}\n", source("lineups.js"), re.S | re.M).group(0) + "console.log(JSON.stringify([dvrBlock({ id: 'a' }), dvrBlock({ id: 'b' })]))"
        for role in ("manager", "admin"):
            for text, what, tab in zip(self.as_role(role, script), ("Channels DVR URL", "coax base URL"), ("outputs", "general")):
                self.assertIn(what, text)
                self.assertEqual((f'<a href="#/settings/{tab}">' in text, "An admin sets" in text), (role == "admin", role != "admin"))

    def test_a_manager_is_not_sent_to_the_address_a_live_card_or_the_channels_page_needs(self):
        stubs = ("const esc = String, icon = () => '', LIVE_DESTS_UI = { jellyfin: { name: 'Jellyfin' } };"
                 "const live = { jellyfin: { a: { dest_url_set: false }, b: { base_url_set: false } } };")
        block = re.search(r"^function liveBlock.*?^}\n", source("lineups.js"), re.S | re.M).group(0)
        line = re.search(r"^  \$\{S\.config && .*Set the Base URL first.*$", source("channels.js"), re.M).group(0)
        page = "const S = { config: {}, cat: {} }; console.log(JSON.stringify([liveBlock({ id: 'a' }, 'jellyfin'), liveBlock({ id: 'b' }, 'jellyfin'), `%s`]))" % line
        for role in ("manager", "admin"):
            for text in self.as_role(role, stubs + block + page):
                self.assertEqual(('<a href="#/settings/' in text, "An admin sets it in Settings." in text), (role == "admin", role != "admin"), text)

    def test_a_manager_sends_no_provider_login_or_address(self):
        fn = re.search(r"^  const collect = \(\) => \{.*?^  \};\n  const validate = .*?^  \};\n", source("providers.js"), re.S | re.M).group(0)
        script = """
const $ = (s) => ({ value: s === "#fName" ? "Pets" : s === "#fFormat" ? "hls" : "6", checked: false }), $$ = () => [];
const ADDRESS_ONLY = [], readLines = () => {};
const ask = (hidden) => {
  const p = { id: "p1", type: "xtream", logins_hidden: hidden };
  const d = { type: "xtream", lines: [{ id: "l1", name: "One", username: "", password: "", server: "", max_streams: 2 }] }, el = null;
  %s
  const body = collect();
  return [body, validate(body)];
};
console.log(JSON.stringify([ask(true), ask(undefined)]));""" % fn
        (sent, problem), (full, missing) = run(script)
        self.assertIsNone(problem)
        self.assertFalse({"server", "m3u_url", "xmltv_url", "type", "bridges"} & set(sent))
        self.assertEqual(sent["lines"], [{"id": "l1", "name": "One", "max_streams": 2}])
        self.assertIn("password", full["lines"][0])
        self.assertIsNotNone(missing)   # an admin's form still needs them


if __name__ == "__main__":
    unittest.main()
