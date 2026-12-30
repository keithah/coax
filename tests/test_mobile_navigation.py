"""Accessibility of the collapsed sidebar and checked lineup presets."""
import os
import shutil
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "app" / "web"


@unittest.skipUnless(shutil.which("node"), "needs Node")
class MobileNavigation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Run the sidebar renderer without starting the router or polling the server.
        script = r"""
const fs = require("node:fs");
const read = name => fs.readFileSync(name, "utf8").replace(/^import .*$/gm, "").replace(/^export /gm, "");
const nav = {};
const document = { body: {dataset: {role: "admin"}}, addEventListener() {},
    querySelector: selector => selector === "#nav" ? nav : null };
eval(read("ui.js") + "\n" + read("app.js").split("function setBadge")[0] + '\nrenderNav("guide");');
process.stdout.write(nav.innerHTML);
"""
        result = subprocess.run(["node", "-e", script], cwd=WEB, text=True, capture_output=True, timeout=10)
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.nav = f'<nav class="nav" id="nav">{result.stdout}</nav>'

    def test_rendered_links_have_text_and_mark_the_current_page(self):
        links = ET.fromstring(self.nav).findall("a")
        self.assertEqual([a.get("href") for a in links if a.get("aria-current") == "page"], ["#/guide"])
        for link in links:
            self.assertEqual("".join(link.itertext()).strip().lower(), link.get("href").removeprefix("#/"))

    def test_mobile_accessible_names_and_checked_description_color(self):
        chrome = os.environ.get("COAX_TEST_CHROME")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            if chrome:
                raise
            self.skipTest("needs Playwright and Chromium")
        with sync_playwright() as p:
            if not chrome and not Path(p.chromium.executable_path).is_file():
                self.skipTest("needs Chromium")
            browser = p.chromium.launch(headless=True, executable_path=chrome)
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
            browser.close()
