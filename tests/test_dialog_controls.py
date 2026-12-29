"""Accessible names and focus targets in the provider and channel dialogs."""

import re
import shutil
import unittest
from pathlib import Path

from tests.test_navigation_regression import run_page


PAGES = Path(__file__).resolve().parents[1] / "app/web/pages"


class DialogControls(unittest.TestCase):
    def test_provider_line_labels(self):
        source = (PAGES / "providers.js").read_text()
        lines = source.split("const drawLines = () => {")[1].split("syncType();")[0]
        fields = re.findall(r'(<label.*?</label>)(<input [^>]*data-f="([^"]+)"[^>]*>)', lines)
        self.assertEqual(len(fields), 9)
        for label, control, key in fields:
            with self.subTest(key=key):
                target = 'fLine-${i}-' + key
                self.assertIn(f'for="{target}"', label)
                self.assertIn(f'id="{target}"', control)

    def test_xmltv_source_name(self):
        source = (PAGES / "channels.js").read_text()
        self.assertRegex(source, r'<select [^>]*id="xmSrc"[^>]*aria-label="XMLTV source"')

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_catalog_row_is_the_only_interactive_checkbox(self):
        run_page(self, "channels", r"""
const setPageBox = () => {}, rangeKeys = (_, anchor, key) => [key];
const list = {classList: {toggle() {}}, querySelector() {}};
root = {querySelector: selector => selector === "#catList" ? list : null};
S = freshState();
S.cat.items = [{provider: "p", stream_id: 7, name: "News"}];
S.cat.total = 1;
renderCatalogList();
for (const checked of [false, true, false]) {
    const [, row, key, body] = list.innerHTML.match(/<div ([^>]*data-k="([^"]*)"[^>]*)>([\s\S]*?)<\/div>/);
    assert.match(row, /role="checkbox"/);
    assert.match(row, /tabindex="0"/);
    assert(row.includes('aria-checked="' + checked + '"'));
    const inputs = body.match(/<input [^>]*>/g);
    assert.equal(inputs.length, 1);
    assert.match(inputs[0], /type="checkbox"/);
    assert.match(inputs[0], /\bdisabled\b/);
    assert.match(inputs[0], /aria-hidden="true"/);
    assert.equal(/\bchecked\b/.test(inputs[0]), checked);
    toggleCatalogRow({dataset: {k: key}}, false);
}
""")
