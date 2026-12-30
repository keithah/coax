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
            page.route("**/api/guide/watch?*", lambda r: r.fulfill(status=503, json={"error": "Guide offline"}), times=1)
            page.locator('[data-tune="c:2"]').tap()
            page.get_by_text("Guide offline").wait_for()
            self.assertEqual(page.evaluate("window.tunes"), ["c:0"])
            self.assertTrue(page.locator(".gd-quick").is_visible())
            self.assertFalse(page.locator('.gd-quick[aria-busy]').count())
            page.route("**/api/guide/watch?*", lambda r: r.fulfill(json={"feeds": []}), times=1)
            page.locator('[data-tune="c:2"]').tap()
            page.get_by_text("No feed was available. Try again.").wait_for()
            pending = []
            page.route("**/api/guide/watch?*", lambda r: pending.append(r), times=1)
            page.locator('[data-tune="c:1"]').tap()
            page.wait_for_selector('.gd-quick[aria-busy="true"]')
            page.keyboard.press("Escape")
            with page.expect_response("**/api/guide/watch?*") as response:
                fixture(pending.pop())
            response.value.finished()
            page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            page.wait_for_function("!document.querySelector('.gd-quick').hasAttribute('aria-busy')")
            self.assertEqual(page.evaluate("window.tunes"), ["c:0"])
            self.assertTrue(page.locator('[data-feed][aria-current="true"]').is_visible())
            self.assertFalse(page.locator(".gd-quick").is_visible())

    def test_newly_loaded_rows_show_live_progress_immediately(self):
        def grid(route):
            offset = int(parse_qs(urlsplit(route.request.url).query).get("offset", ["0"])[0])
            now = int(time.time())
            start = now - 900
            program = dict(title="Local news", start=start, stop=start + 1800)
            rows = [dict(key=f"c:{i}", kind="coax", name=f"News {i}", plays=True, programs=[program])
                    for i in range(offset, offset + 50)]
            route.fulfill(json=dict(rows=rows, total=100, offset=offset, start=start, stop=start + 10800, now=now))

        with chromium() as browser:
            page = browser.new_page()
            page.set_default_timeout(4000)
            page.route("**/*", fixture)
            page.route("**/api/guide/grid?*", grid)
            page.goto("http://coax.test/")
            page.wait_for_selector(".gd-prog.on-air")
            page.locator(".gd-box").evaluate("el => el.scrollTop = el.scrollHeight")
            page.wait_for_function('document.querySelectorAll(".gd-row").length === 100')
            self.assertEqual(page.locator(".gd-prog.on-air").count(), 100)
            self.assertTrue(page.locator(".gd-prog").last.evaluate('el => !!el.style.getPropertyValue("--elapsed")'))

    def test_landscape_dock_keeps_controls_on_screen(self):
        with chromium() as browser:
            page = browser.new_page(viewport={"width": 568, "height": 320}, has_touch=True, reduced_motion="reduce")
            page.set_default_timeout(3500)
            page.route("**/*", fixture)
            page.goto("http://coax.test/")
            page.locator(".gd-play").first.tap()
            self.assertGreater(page.locator(".watch-player").bounding_box()["width"], 200)
            page.locator('[data-do="dock"]').tap()
            close = page.locator('[data-dock="close"]')
            self.assertGreaterEqual(close.bounding_box()["y"], 0)
            close.tap()
            self.assertTrue(page.locator(".gd-dock").is_hidden())

    def test_later_window_and_repeated_channel_steps(self):
        with chromium() as browser:
            page = browser.new_page(reduced_motion="reduce")
            page.set_default_timeout(3500)
            page.route("**/*", fixture)
            page.goto("http://coax.test/")
            page.locator(".gd-next").click()
            page.wait_for_selector('.gd-prog:not(.on-air)')
            page.wait_for_function('document.querySelector(".gd-prog").dataset.start > Date.now()/1000')
            page.locator(".gd-play").first.click()
            page.wait_for_function("window.tunes.length === 1")
            page.locator("[data-browse]").click()
            self.assertEqual(page.locator(".gd-quick small, .gd-quick .gd-progress").count(), 0)
            page.locator(".gd-w-next").focus()
            page.keyboard.press("Enter")
            page.wait_for_function("window.tunes.length === 2")
            self.assertTrue(page.locator(".gd-w-next:focus").count())
            page.keyboard.press("Enter")
            page.wait_for_function("window.tunes.length === 3")
            self.assertEqual(page.evaluate("window.tunes"), ["c:0", "c:1", "c:2"])

    def test_tv_sign_in_and_native_input_keys(self):
        with chromium() as browser:
            page = browser.new_page(user_agent="SmartTV", reduced_motion="reduce")
            page.set_default_timeout(3500)
            page.route("**/*", fixture)
            page.goto("http://coax.test/login.html")
            self.assertTrue(page.locator("body.tv").count())
            press = page.keyboard.press
            page.locator("#loginName").focus()
            page.evaluate('document.addEventListener("keydown", e => window.handled = e.defaultPrevented)')
            press("ArrowLeft")
            self.assertFalse(page.evaluate("window.handled"))
            self.assertTrue(page.locator("#loginName:focus").count())
            press("ArrowDown")
            self.assertTrue(page.locator("#loginPass:focus").count())
            page.evaluate("""document.body.innerHTML = '<input type="checkbox"><button>Next</button>' +
                          '<input name="a" type="radio" checked><input name="a" type="radio">'""")
            page.locator("input").first.focus()
            press("ArrowRight")
            self.assertTrue(page.locator("button:focus").count())
            page.locator("input:checked").focus()
            press("ArrowRight")
            self.assertTrue(page.locator("input").last.is_checked())
            page.evaluate("""document.body.style.cssText = "display:flex;flex-direction:column;align-items:center";
                          document.body.insertAdjacentHTML("beforeend",
                          '<textarea style="display:block"></textarea><button style="display:block">Done</button>')""")
            press("ArrowDown")
            self.assertTrue(page.locator("textarea:focus").count())
            press("ArrowDown")
            self.assertTrue(page.locator("button:focus").count())

    def test_tv_enters_settings_and_leaves_fullscreen_keys_to_browser(self):
        with chromium() as browser:
            page = browser.new_page(user_agent="SmartTV")
            page.route("**/*", fixture)
            page.goto("http://coax.test/login.html")
            page.evaluate("""document.body.innerHTML = `<nav id="nav"><a href="#" aria-current="page">Settings</a></nav>
                <nav class="set-rail"><button>General</button></nav>
                <div id="sForm"><input hidden><button>Open</button><video controls></video></div>`""")
            page.locator(".set-rail button").focus()
            page.keyboard.press("ArrowRight")
            self.assertTrue(page.locator("#sForm button:focus").count())
            page.evaluate('Object.defineProperty(document, "fullscreenElement", {value: document.body, configurable: true})')
            page.keyboard.press("ArrowRight")
            self.assertTrue(page.locator("#sForm button:focus").count())
            page.evaluate("delete document.fullscreenElement")
            page.keyboard.press("ArrowRight")
            self.assertTrue(page.locator("video:focus").count())

    def test_tv_keeps_navigation_through_expiry_and_sign_out(self):
        with chromium() as browser:
            page = browser.new_page()
            page.set_default_timeout(4000)
            page.route("**/*", fixture)
            page.route("**/api/guide", lambda r: r.fulfill(status=401, json={"error": "Expired"}), times=1)
            page.goto("http://coax.test/?tv=1#/guide")
            page.wait_for_url("**/login.html?next=%2F%3Ftv%3D1%23%2Fguide&tv=1")
            page.wait_for_selector("body.tv")
            page.route("**/api/auth/me", lambda r: r.fulfill(json={"role": "admin", "user": "demo"}), times=1)
            page.locator("#loginName").evaluate("e => e.value='demo'")
            page.locator("#loginPass").evaluate("e => e.value='example'")
            page.locator("#loginBtn").click()
            page.wait_for_selector("body.tv .gd-play")
            page.locator("#who button").click()
            page.wait_for_url("**/login.html?next=%2F%3Ftv%3D1&tv=1")
            page.wait_for_selector("body.tv")

    def test_tv_sidebar_keeps_focus_during_sports_load(self):
        with chromium() as browser:
            page = browser.new_page()
            page.set_default_timeout(4000)
            pending = []
            page.route("**/*", fixture)
            page.route("**/api/sports/day*", lambda r: pending.append(r))
            page.goto("http://coax.test/?tv=1#/sports")
            page.wait_for_selector("#spQ")
            page.locator('#nav a[href="#/sports"]').focus()
            page.keyboard.press("ArrowDown")
            pending.pop().fulfill(json={"sports": []})
            page.wait_for_selector("#spBody > *")
            self.assertTrue(page.locator('#nav a[href="#/providers"]:focus').count())
            page.keyboard.press("Escape")
            self.assertTrue(page.locator('#nav a[href="#/sports"]:focus').count())

    def test_sports_day_change_respects_motion_preference(self):
        def day(route):
            dates = ["2026-12-06", "2026-12-07"]
            date = parse_qs(urlsplit(route.request.url).query).get("date", dates)[0]
            route.fulfill(json=dict(date=date, sport="Football", sports=[dict(sport="Football", games=0)],
                                    days=[dict(date=d, games=0) for d in dates], leagues=[]))

        with chromium() as browser:
            for motion in ("reduce", "no-preference"):
                page = browser.new_page(reduced_motion=motion)
                page.set_default_timeout(4000)
                page.route("**/*", fixture)
                page.route("**/api/sports/day*", day)
                page.goto("http://coax.test/#/sports")
                page.locator("[data-date]").last.click()
                panel = page.locator(".sp-change .sp-days + *")
                expected = "none" if motion == "reduce" else "tune-in"
                self.assertEqual(panel.evaluate("el => getComputedStyle(el).animationName"), expected)
                self.assertTrue(page.locator('[data-date][aria-pressed="true"]:focus').count())
                page.close()

    def test_resize_keeps_viewer_position_with_one_navigation_link(self):
        with chromium() as browser:
            page = browser.new_page(viewport={"width": 740, "height": 360}, reduced_motion="reduce")
            page.set_default_timeout(4000)
            page.route("**/*", fixture)
            page.route("**/api/auth/me", lambda r: r.fulfill(json={"local": True, "role": "viewer"}))
            page.goto("http://coax.test/")
            page.wait_for_selector(".gd-play")
            self.assertEqual(page.locator("#nav a").count(), 1)
            page.evaluate("window.scrollTo(0, 300)")
            page.set_viewport_size({"width": 750, "height": 360})
            page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            self.assertEqual(page.evaluate("window.scrollY"), 300)
