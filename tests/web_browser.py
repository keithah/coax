"""Browser support for rendered UI regressions."""
import os
import unittest
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def chromium():
    chrome = os.environ.get("COAX_TEST_CHROME")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        if chrome:
            raise
        raise unittest.SkipTest("needs Playwright and Chromium")
    with sync_playwright() as p:
        if not chrome and not Path(p.chromium.executable_path).is_file():
            raise unittest.SkipTest("needs Chromium")
        browser = p.chromium.launch(headless=True, executable_path=chrome)
        try:
            yield browser
        finally:
            browser.close()
