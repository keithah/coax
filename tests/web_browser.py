"""Browser support for rendered UI regressions."""
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from tests.web_node import WEB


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


def fixture(route):
    path = urlsplit(route.request.url).path
    if path == "/":
        return route.fulfill(content_type="text/html", body='<body data-role="admin"><main></main><div id="modalRoot"></div><div id="toasts"></div></body>')
    if path == "/app.js":
        return route.fulfill(content_type="text/javascript", body="export const refreshNetwork = () => {}, placeName = String;")
    if path.endswith(".js"):
        source = (WEB / path[1:]).read_text()
        if path == "/pages/settings.js":
            source += "\nexport { render as redrawSettings };"
        if path == "/pages/status.js":
            source += "\nexport { eventsHtml };"
        if path == "/pages/providers.js":
            source += "\nexport { editModal };"
        if path == "/pages/channels.js":
            source += '\nexport function testGuide(){ S = freshState(); guideModal({id:1, name:"QA", streams:[]}); }'
            source += """
export function testCatalog(stream) {
    root = document.querySelector("main");
    root.innerHTML = '<input id="catQ"><div id="catList"></div>';
    S = freshState();
    Object.assign(S.cat, {open: true, items: [stream], total: 1});
    wireCatalog();
}
"""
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
