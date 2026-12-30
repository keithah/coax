"""Accessibility of the collapsed sidebar and checked lineup presets."""
import unittest
import xml.etree.ElementTree as ET

from tests.web_browser import chromium
from tests.web_node import NODE, WEB, run_node, script_source


@unittest.skipUnless(NODE, "needs Node")
class MobileNavigation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Run the sidebar renderer without starting the router or polling the server.
        script = r"""
const nav = {};
const document = { body: {dataset: {role: "admin"}}, addEventListener() {},
    querySelector: selector => selector === "#nav" ? nav : null };
""" + script_source("../ui.js") + "\n" + script_source("../app.js").split("function setBadge")[0] + """
renderNav("guide");
process.stdout.write(nav.innerHTML);
"""
        cls.nav = f'<nav class="nav" id="nav">{run_node(script, timeout=10)}</nav>'

    def test_rendered_links_have_text_and_mark_the_current_page(self):
        links = ET.fromstring(self.nav).findall("a")
        self.assertEqual([a.get("href") for a in links if a.get("aria-current") == "page"], ["#/guide"])
        for link in links:
            self.assertEqual("".join(link.itertext()).strip().lower(), link.get("href").removeprefix("#/"))

    def test_mobile_accessible_names_and_checked_description_color(self):
        with chromium() as browser:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.set_content(self.nav + """
                <label class="preset"><input type="radio" checked><span class="p-desc">Description</span></label>
                <span id="reference" style="color:var(--text-2)">Reference</span>""")
            page.add_style_tag(path=WEB / "app.css")
            for link in ET.fromstring(self.nav).findall("a"):
                self.assertEqual(page.get_by_role("link", name="".join(link.itertext()), exact=True).count(), 1)
            for theme in ("dark", "light"):
                page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
                expected = page.locator("#reference").evaluate("el => getComputedStyle(el).color")
                self.assertEqual(page.locator(".p-desc").evaluate("el => getComputedStyle(el).color"), expected)
