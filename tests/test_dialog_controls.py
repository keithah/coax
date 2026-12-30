"""Accessible names and focus targets in the provider and channel dialogs."""

import re
import shutil
import unittest
from pathlib import Path

from tests.test_navigation_regression import run_page


PAGES = Path(__file__).resolve().parents[1] / "app/web/pages"


class DialogControls(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_catalog_logo_recovers_only_an_unambiguous_local_station(self):
        run_page(self, "channels", """
let items, requests = 0;
const normalizePage = page => page;
const api = {streams: async params => {
    requests++;
    assert.deepEqual(params, {provider: "test", q: "KXYZ", all_groups: 1, limit: 100});
    return {items, total: items.length};
}};
const stream = {name: "[Local] IND-KXYZ", provider: "test", stream_id: "7", logo: "https://bad.example/icon"};
const other = {name: "KXYZ TV", provider: "test", stream_id: "8", logo: "https://ok.example/icon", tvg_id: "12KXYZ.us"};
const row = {dataset: {idx: "0", k: refKey(stream)}};
const span = {closest: () => row, isConnected: true, replaceChildren(img) { this.image = img; }};
const img = {dataset: {}};
S = freshState();
S.cat.items = [stream];
items = [stream, other, {...other, provider: "unrelated"}, {...other, tvg_id: "KXYZ2.us"}];
await recoverCatalogLogo(S, span, img);
assert.equal(requests, 1);
assert.equal(span.image.src, other.logo);
assert.equal(stream.logo, "https://bad.example/icon");
span.image = null;
await recoverCatalogLogo(S, span, img);
assert.equal(span.image, null);
assert.equal(requests, 1);
items = [other, {...other, stream_id: "9", logo: "https://ambiguous.example/icon"}];
S.cat.items = [{...stream}];
await recoverCatalogLogo(S, span, {dataset: {}});
assert.equal(span.image, null);
items = [other];
S.cat.items = [{...stream}];
const pending = recoverCatalogLogo(S, span, {dataset: {}});
S = freshState();
await pending;
assert.equal(span.image, null);
assert.equal(requests, 3);
""")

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
