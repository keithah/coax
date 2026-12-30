"""Exercise the live guide with fake listings and a player that records tune requests."""
import time
import unittest
from urllib.parse import parse_qs, urlsplit

from tests.web_browser import WEB, chromium

CHANNELS = [
    ("North Coast", "Morning Edition", "Coastal Kitchen"),
    ("Stadium Live", "City vs. United", "Postgame Live"),
    ("World Report", "The Briefing", "Across Europe"),
    ("Cinema One", "The Last Ferry", "Inside Cinema"),
    ("Orbit", "Mission Control", "The Moon"),
    ("Wild Earth", "Ocean Frontiers", "Into the Wild"),
    ("The Field", "College Football", "Sports Tonight"),
    ("City News", "Local Headlines", "Weather Center"),
]


def fixture(route):
    url = urlsplit(route.request.url)
    path, query = url.path, parse_qs(url.query)
    if path == "/api/auth/me":
        return route.fulfill(json={"role": "admin", "local": True})
    if path == "/api/guide":
        return route.fulfill(json=dict(zone="UTC", ages=[], collections=[], providers=[], dvr_sources=[],
                                       has={"favorites": True, "qualities": ["hd"]}, dvr={"configured": False}))
    if path == "/api/guide/grid":
        now = int(time.time())
        start = int(query.get("start", [now - now % 1800])[0])
        rows = []
        for i, (name, title, later) in enumerate(CHANNELS):
            end = start + (i % 3 + 1) * 1800
            rows.append(dict(key=f"c:{i}", name=name, number=str(101 + i), kind="coax", logo="", plays=True,
                             source_name="Antenna", how="own", programs=[
                                 dict(title=title, subtitle="", start=start, stop=end),
                                 dict(title=later, subtitle="", start=end, stop=start + 10800)]))
        return route.fulfill(json=dict(rows=rows, start=start, stop=start + 10800, total=len(rows), now=now))
    if path == "/api/guide/watch":
        i = int(query["row"][0].split(":")[1])
        return route.fulfill(json=dict(name=CHANNELS[i][0], logo="", line="Antenna",
                                       feeds=[dict(index=0, label="Antenna", kind="dvr", device="demo", number=str(i))]))
    if path == "/api/guide/airing":
        return route.fulfill(status=404, json={"error": "No details"})
    if path.startswith("/api/"):
        return route.fulfill(json={})
    if path == "/pages/watch.js":
        source = (WEB / path[1:]).read_text().replace("export function createPlayer()", "function unusedPlayer()")
        return route.fulfill(content_type="text/javascript", body=source + """
window.tunes = [];
export function createPlayer() {
  const el = document.createElement("div");
  el.className = "watch-player";
  return { el, state: "idle", onState(cb) { this.cb = cb; }, stats: () => ({ how: "HD" }),
    play({ row }) { window.tunes.push(row); this.state = "playing"; this.cb(); },
    stop() { this.state = "idle"; this.cb(); } };
}
""")
    return route.fulfill(path=WEB / (path[1:] or "index.html"))


class LiveNavigation(unittest.TestCase):
    def test_guide(self):
        with chromium() as browser:
            for width, tv, reduced in [(390, False, True), (1280, False, False), (1920, True, False)]:
                with self.subTest(width=width):
                    page = browser.new_page(viewport={"width": width, "height": 844},
                                            has_touch=width < 600, color_scheme="dark",
                                            reduced_motion="reduce" if reduced else "no-preference")
                    errors = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    page.set_default_timeout(3500)
                    page.route("**/*", fixture)
                    page.goto("http://coax.test/" + ("?tv=1" if tv else ""))
                    page.wait_for_selector(".gd-play")
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                    press = page.keyboard.press
                    if tv:
                        press("ArrowRight")
                        self.assertTrue(page.locator(".gd-prog:focus").count())
                        press("ArrowDown")
                        press("ArrowLeft")
                        self.assertTrue(page.locator(".gd-play:focus").count())
                        press("ArrowUp")
                        press("Enter")
                    elif reduced:
                        page.locator(".gd-next").tap()
                        page.wait_for_selector('.gd-jump[aria-pressed="false"]')
                        page.locator(".gd-jump").tap()
                        page.wait_for_selector('.gd-jump[aria-pressed="true"]')
                        page.locator(".gd-play").first.tap()
                    else:
                        page.locator(".gd-play").first.focus()
                        press("Enter")
                    page.wait_for_function("window.tunes.length === 1")
                    page.wait_for_function("!document.querySelector('.modal').getAnimations().length")
                    player = page.locator(".watch-player")
                    before = player.bounding_box()
                    if tv:
                        press("ArrowDown")
                        press("ArrowDown")
                        press("Enter")
                        press("ArrowDown")
                    elif reduced:
                        page.locator("[data-browse]").tap()
                        self.assertEqual(page.evaluate("document.getAnimations().filter(a => a.effect.getTiming().duration > 1).length"), 0)
                    else:
                        page.locator("[data-browse]").focus()
                        press("Enter")
                        press("Tab")
                    self.assertEqual(player.bounding_box(), before)
                    self.assertEqual(page.evaluate("window.tunes"), ["c:0"])
                    if reduced:
                        page.locator('[data-tune="c:1"]').tap()
                    else:
                        press("Enter")
                    page.wait_for_function("window.tunes.length === 2")
                    page.locator("[data-browse]").click()
                    self.assertEqual(page.locator("[data-tune]").count(), len(CHANNELS))
                    self.assertEqual(page.locator(".gd-quick .stat-label").first.inner_text().lower(), "last channel")
                    press("Enter")
                    page.wait_for_function("window.tunes.length === 3")
                    self.assertEqual(page.evaluate("window.tunes"), ["c:0", "c:1", "c:0"])
                    page.locator("[data-browse]").click()
                    press("Escape")
                    self.assertEqual(page.locator("[data-browse]:focus").count(), 1)
                    self.assertEqual(page.evaluate("window.tunes.length"), 3)
                    press("Escape")
                    page.wait_for_selector(".modal", state="detached")
                    self.assertEqual(page.locator(".gd-play:focus").count(), 1)
                    self.assertFalse(errors)
                    page.close()

    def test_unavailable_and_cancelled_switch_keep_playing(self):
        with chromium() as browser:
            page = browser.new_page(viewport={"width": 320, "height": 740}, has_touch=True, reduced_motion="reduce")
            page.set_default_timeout(3500)
            page.route("**/*", fixture)
            page.goto("http://coax.test/")
            page.locator(".gd-play").first.tap()
            page.wait_for_function("window.tunes.length === 1")
            page.locator("[data-browse]").tap()
            page.route("**/api/guide/watch?*", lambda r: r.fulfill(json={"feeds": []}), times=1)
            page.locator('[data-tune="c:2"]').tap()
            page.wait_for_selector(".toast.bad")
            pending = []
            page.route("**/api/guide/watch?*", lambda r: pending.append(r), times=1)
            page.locator('[data-tune="c:1"]').tap()
            page.wait_for_selector('.gd-quick[aria-busy="true"]')
            page.keyboard.press("Escape")
            with page.expect_response("**/api/guide/watch?*"):
                fixture(pending.pop())
            page.wait_for_function("!document.querySelector('.gd-quick').hasAttribute('aria-busy')")
            self.assertEqual(page.evaluate("window.tunes"), ["c:0"])
            self.assertTrue(page.locator('[data-feed][aria-current="true"]').is_visible())
            self.assertFalse(page.locator(".gd-quick").is_visible())
