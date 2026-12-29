"""Keyboard access to the settings, monitoring and history pages."""
import re
import shutil
import unittest
from pathlib import Path

from tests.test_navigation_regression import run_page


def page(name):
    return (Path(__file__).resolve().parents[1] / "app/web/pages" / (name + ".js")).read_text()


class ControlLabels(unittest.TestCase):
    def test_settings_fields(self):
        html = page("settings")
        for field in ("bk", "eg", "egf", "xf", "rc", "rp"):
            controls = re.findall(rf'<(?:input|select) [^>]*data-{field}="[^"]+"[^>]*>', html)
            self.assertTrue(controls, field)
            for control in controls:
                if 'type="checkbox"' in control:
                    continue  # Wrapped in switch labels.
                with self.subTest(control=control):
                    ident = re.search(r' id="([^"]+)"', control)
                    self.assertIsNotNone(ident)
                    self.assertRegex(html, rf'<label\b[^>]*\sfor="{re.escape(ident[1])}"')
        self.assertRegex(html, r'<button\b(?=[^>]*\sdata-bkdel=)[^>]*aria-label="Delete [^"]+"')
        self.assertRegex(html, r'<select\b(?=[^>]*\sdata-egp=)[^>]*aria-label="[^"]+"')

    def test_filters(self):
        for name, key in (("dvr", "dvrDev"), ("logs", "lLevel"), ("logs", "lSource")):
            self.assertRegex(page(name), rf'<select\b(?=[^>]*\sid="{key}")[^>]*aria-label="[^"]+"')

    def test_keyboard_scroll(self):
        self.assertRegex(page("status"), r'<ol [^>]*tabindex="0"')
        for name, key in (("dvr", "dvrTable"), ("logs", "log"), ("logs", "audit")):
            self.assertRegex(page(name), rf'<div\b(?=[^>]*\sid="{key}")[^>]*tabindex="0"')

    @unittest.skipUnless(shutil.which("node"), "needs Node")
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
