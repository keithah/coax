"""Accessibility of the collapsed sidebar and checked lineup presets."""
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "app" / "web"


class MobileNavigation(unittest.TestCase):
    def test_icon_links_keep_their_text_for_screen_readers(self):
        js = (WEB / "app.js").read_text()
        css = (WEB / "app.css").read_text()
        self.assertIn('<a href="#/${p.id}"', js)
        self.assertIn('<span class="nav-label">${esc(p.label)}</span>', js)
        mobile = "\n".join(block.split("\n}", 1)[0] for block in css.split("@media (max-width: 900px) {")[1:])
        self.assertNotIn(".nav a span,", mobile)
        self.assertRegex(mobile, r"\.nav-label\s*\{[^}]*clip-path: inset\(50%\)")

    def test_checked_description_uses_stronger_text(self):
        css = (WEB / "app.css").read_text()
        self.assertIn(".preset:has(input:checked) .p-desc { color: var(--text-2); }", css)
