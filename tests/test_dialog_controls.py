"""Accessible names and focus targets in the provider and channel dialogs."""

import re
import unittest
from pathlib import Path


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

    def test_catalog_row_is_the_only_interactive_checkbox(self):
        source = (PAGES / "channels.js").read_text()
        row = source.split('return `<div class="cat-row ')[1].split('</div>`')[0]
        self.assertIn('role="checkbox" aria-checked="${c.selected.has(k)}" tabindex="0"', row)
        self.assertIn('checkHtml(c.selected.has(k), \'disabled aria-hidden="true"\')', row)
