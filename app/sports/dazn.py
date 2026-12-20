"""Main boxing broadcasts from the public DAZN US schedule, once per sports refresh."""

import datetime
import html
import http.client
import logging
import re
import threading
import time

from app.guide import events

from . import common, match

HOST = "www.dazn.com"
PAGES = 4
BUDGET = 9  # seconds for the schedule and all event pages together
MAX_BYTES = 4 << 20
CARD = match.CARD_HOURS * 3600
_LINK = re.compile(r"""(?:^|\s)href=["'](/en-US/home/[a-zA-Z0-9]+/[a-zA-Z0-9]+)["']""")
_NAME = re.compile(r"""<span[^>]*\sdata-testid=["']standard-rail__tile__name["'][^>]*>([^<]+)</span>""")
log = logging.getLogger("coax.sports.dazn")


def _read(path, deadline):
    """One bounded public request. Never follow a redirect or forward credentials."""
    left = deadline - time.monotonic()
    if left <= 0:
        return ""
    client = http.client.HTTPSConnection(HOST, timeout=min(3, left))
    try:
        client.request("GET", path, headers={"User-Agent": "coax", "Accept": "text/html"})
        if time.monotonic() >= deadline:
            return ""
        with client.getresponse() as response:
            data = bytearray()
            while response.status == 200 and len(data) <= MAX_BYTES and time.monotonic() < deadline:
                chunk = response.read1(min(65536, MAX_BYTES + 1 - len(data)))
                if not chunk:
                    return data.decode("utf-8", "replace")
                data.extend(chunk)
            return ""
    finally:
        client.close()


def _pair(title):
    return frozenset(re.split(" vs? ", common._key(title), maxsplit=1))


def _tiles(page):
    # A prelims tile can repeat the exact main event name in its subtitle.
    tiles = {}
    for link in page.split("<a ")[1:]:
        attrs, _, body = link.partition(">")
        path = _LINK.search(attrs)
        name = _NAME.search(body.partition("</a>")[0])
        if path and name:
            tiles[path[1]] = _pair(html.unescape(name[1]))
    return tiles


def _stamp(value):
    try:
        at = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return int(at.timestamp()) if at.tzinfo else None


def _event(page):
    event = events._ld_event(page)
    at = _stamp(event.get("startDate"))
    if at is not None and isinstance(event.get("name"), str) and event["name"].strip():
        end = _stamp(event.get("endDate"))
        return _pair(event["name"]), at, end if end is not None and at < end <= at + CARD else None


class Schedule:
    def __init__(self, get_text=None):
        self.get_text = get_text
        self._tiles, self._pages = None, {}
        self._deadline, self._noted = None, False

    def _get(self, path, parse):
        now = time.monotonic()
        if self._deadline is None:
            self._deadline = now + BUDGET
        answer = None

        def fetch():
            nonlocal answer
            try:
                page = self.get_text("https://" + HOST + path) if self.get_text else _read(path, self._deadline)
                answer = parse(page)
            except Exception:  # noqa: BLE001 - treat a failed read like an unrecognized page
                pass

        if now < self._deadline:
            # A socket timeout alone cannot bound DNS or a trickle of response headers.
            worker = threading.Thread(target=fetch, daemon=True)
            worker.start()
            worker.join(max(0, self._deadline - time.monotonic()))
            if not worker.is_alive() and answer:
                return answer
        if not self._noted:
            log.info("DAZN schedule or event page unavailable or unrecognized")
            self._noted = True
        return None

    def broadcast(self, game):
        """The main broadcast's start and optional end, both from the matching SportsEvent."""
        title, start = game.get("title"), game.get("start")
        if (game.get("sport", "Combat") not in ("Combat", "Boxing")
                or not game.get("timed", True) or not isinstance(start, (int, float))):
            return None
        pair, surnames = _pair(title), match._fight_names(title)
        if not surnames and not (len(pair) == 2 and all(re.fullmatch("[a-z]{3,}", side) for side in pair)):
            return None
        names = (pair, surnames)
        starts, ends = set(), set()
        if self._tiles is None:
            self._tiles = self._get("/en-US/schedule", _tiles) or {}
        for path, pair in self._tiles.items():
            if pair not in names:
                continue
            if path not in self._pages:
                if len(self._pages) >= PAGES:
                    continue
                self._pages[path] = self._get(path, _event)
            if not self._pages[path]:
                continue
            name, at, end = self._pages[path]
            if not start <= at <= start + CARD or name not in names:
                continue
            starts.add(at)
            if end is not None:
                ends.add(end)
        # Duplicate tiles can agree on the main start but omit or disagree on the end.
        if len(starts) == 1:
            return starts.pop(), ends.pop() if len(ends) == 1 else None
        return None
