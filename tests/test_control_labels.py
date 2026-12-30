"""Keyboard access to the settings, monitoring and history pages."""
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from tests.test_navigation_regression import run_page
from tests.web_browser import chromium
from tests.web_node import NODE


WEB = Path(__file__).resolve().parents[1] / "app" / "web"


def fixture(route):
    path = urlsplit(route.request.url).path
    if path == "/":
        return route.fulfill(content_type="text/html", body='<body data-role="admin"><main></main><div id="modalRoot"></div></body>')
    if path == "/app.js":
        return route.fulfill(content_type="text/javascript", body="export const refreshNetwork = () => {}, placeName = String;")
    if path.endswith(".js"):
        source = (WEB / path[1:]).read_text()
        if path == "/pages/status.js":
            source += "\nexport { eventsHtml };"
        if path == "/pages/providers.js":
            source += "\nexport { editModal };"
        if path == "/pages/channels.js":
            source += '\nexport function testGuide(){ S = freshState(); guideModal({id:1, name:"QA", streams:[]}); }'
        return route.fulfill(content_type="text/javascript", body=source)
    if path == "/api/config":
        return route.fulfill(json={
            "channels_dvr": {"url": "http://dvr.test"},
            "egress": {"endpoints": [{"id": kind, "kind": kind} for kind in ("warp", "gluetun")]},
            "providers": [{"id": "p1"}, {"id": "p2"}],
            "gracenote": {"regions": [{"country": "USA"}, {"country": "CAN"}]},
            "xmltv_sources": [{"name": "First"}, {"name": "Second"}],
        })
    if path == "/api/backups":
        return route.fulfill(json={"backups": [{"name": "one"}, {"name": "two"}]})
    return route.fulfill(json={})


class ControlLabels(unittest.TestCase):
    def test_rendered_controls(self):
        with chromium() as browser:
            page = browser.new_page()
            page.set_default_timeout(15000)
            page.route("**/*", fixture)
            for name in ("settings", "logs", "dvr", "status"):
                page.goto("http://coax.test/")
                page.evaluate("""async name => {
                    const mod = await import('/pages/' + name + '.js');
                    const main = document.querySelector('main');
                    if (name === 'status') main.innerHTML = mod.eventsHtml({events:[{t:10, text:'Retry'}]});
                    else await mod.mount(main);
                }""", name)
                if name == "settings":
                    page.wait_for_selector("[data-bkdel]", state="attached")
                    for field in ("bk", "eg", "egf", "xf", "rc", "rp"):
                        inputs = page.locator(f"[data-{field}]")
                        self.assertGreaterEqual(inputs.count(), 2, field)
                        self.assertEqual(inputs.evaluate_all("""items => items.filter(el =>
                            !el.labels?.length || !el.labels[0].textContent.trim() ||
                            (el.id && document.querySelectorAll('#' + CSS.escape(el.id)).length !== 1)
                        ).map(el => el.outerHTML)"""), [], field)
                    for selector in ("[data-bkdel]", "[data-egp]"):
                        labels = page.locator(selector).evaluate_all("els => els.map(e=>e.ariaLabel)")
                        self.assertEqual(len(set(labels)), 2)
                        self.assertTrue(all(labels))
                for key in {"dvr": ["dvrDev"], "logs": ["lLevel", "lSource"]}.get(name, []):
                    self.assertTrue(page.locator("#" + key).get_attribute("aria-label"))
                for selector in {"dvr": ["#dvrTable"], "logs": ["#log", "#audit"], "status": ["ol"]}.get(name, []):
                    self.assertEqual(page.locator(selector).get_attribute("tabindex"), "0")
                    self.assertTrue(page.locator(selector).get_attribute("aria-label"))

    @unittest.skipUnless(NODE, "needs Node")
    def test_poll_restores_open_event_list_focus(self):
        run_page(self, "status", """
const CSS = {escape: String};
let version = 0;
const api = {status: async () => ({sessions: [{channel_id: 1, version: ++version}]})};
pollDvr = drawLines = drawRefresh = () => {};
cardInner = session => String(session.version);
let details, list, summary;
function eventElement(localName) {
    return {
        localName, scrollTop: 0,
        matches: sel => sel.split(", ").includes("details.events " + localName),
        focus(options) {
            if (localName === "summary" || details.open) document.activeElement = this;
            assert(options.preventScroll);
        },
    };
}
const card = {
    dataset: {key: "1~0"},
    contains: el => el === list || el === summary,
    querySelector: sel => ({"details.events": details, "details.events ol": list, "details.events summary": summary})[sel],
    set innerHTML(html) {
        if (this.contains(document.activeElement)) document.activeElement = null;
        details = {open: false};
        list = eventElement("ol");
        summary = eventElement("summary");
    },
};
const sessions = {style: {}, querySelector: () => card, querySelectorAll: () => [card]};
root = {isConnected: true, querySelector: sel => sel === "#sessions" ? sessions : {}};
await poll();
const originalSummary = document.activeElement = summary;
await poll();
assert.notEqual(summary, originalSummary);
assert.equal(document.activeElement, summary);
assert.equal(details.open, false);
details.open = true;
list.scrollTop = 64;
const original = document.activeElement = list;
await poll();
assert.notEqual(list, original);
assert.equal(document.activeElement, list);
assert.equal(list.scrollTop, 64);
const outside = document.activeElement = {};
await poll();
assert.equal(document.activeElement, outside);
""")
