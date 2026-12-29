"""Keyboard access to the settings, monitoring and history pages."""
import re
import unittest
from pathlib import Path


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
                    self.assertIn(f'<label for="{ident[1]}">', html)
        self.assertRegex(html, r'<button [^>]*data-bkdel=[^>]*aria-label="Delete [^"]+"')
        self.assertRegex(html, r'<select [^>]*data-egp=[^>]*aria-label="[^"]+"')

    def test_filters(self):
        for name, key in (("dvr", "dvrDev"), ("logs", "lLevel"), ("logs", "lSource")):
            self.assertRegex(page(name), rf'<select [^>]*id="{key}"[^>]*aria-label="[^"]+"')

    def test_keyboard_scroll(self):
        self.assertRegex(page("status"), r'<ol [^>]*tabindex="0"')
        for name, key in (("dvr", "dvrTable"), ("logs", "log"), ("logs", "audit")):
            self.assertRegex(page(name), rf'<div [^>]*id="{key}"[^>]*tabindex="0"')
