"""Main boxing broadcasts from the public DAZN US schedule, once per sports refresh."""

import datetime
import html
import http.client
import logging
import re
import time

from app.guide import events

from . import common, match

HOST = "www.dazn.com"
PAGES = 4
CARD = match.CARD_HOURS * 3600
_LINK = re.compile(r"""(?:^|\s)href=["'](/en-US/home/[a-zA-Z0-9]+/[a-zA-Z0-9]+)["']""")
_NAME = re.compile(r"""<span[^>]*\sdata-testid=["']standard-rail__tile__name["'][^>]*>([^<]+)</span>""")
log = logging.getLogger("coax.sports.dazn")


def _read(path):
    """One bounded public request. Never follow a redirect or forward credentials."""
    client = http.client.HTTPSConnection(HOST, timeout=3)
    deadline = time.monotonic() + 9
    try:
        client.request("GET", path, headers={"User-Agent": "coax", "Accept": "text/html"})
        with client.getresponse() as response:
            data = bytearray()
            while response.status == 200 and len(data) <= 4 << 20 and time.monotonic() < deadline:
                chunk = response.read1(65536)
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


class Schedule:
    def __init__(self, get_text=None):
        self.get_text = get_text
        self._tiles, self._pages, self._down = None, {}, False

    def _get(self, path):
        return self.get_text("https://" + HOST + path) if self.get_text else _read(path)

    def broadcast(self, game):
        """The main broadcast's start and optional end, both from the matching SportsEvent."""
        title, start = game.get("title"), game.get("start")
        if (self._down or game.get("sport", "Combat") not in ("Combat", "Boxing")
                or not game.get("timed", True) or not isinstance(start, (int, float))):
            return None
        pair, surnames = _pair(title), match._fight_names(title)
        if not surnames and not (len(pair) == 2 and all(re.fullmatch("[a-z]{3,}", side) for side in pair)):
            return None
        names = (pair, surnames)
        starts, ends = set(), set()
        try:
            if self._tiles is None:
                self._tiles = _tiles(self._get("/en-US/schedule"))
            for path, pair in self._tiles.items():
                if pair not in names:
                    continue
                if path not in self._pages:
                    if len(self._pages) >= PAGES:
                        continue
                    self._pages[path] = events._ld_event(self._get(path))
                event = self._pages[path]
                at = _stamp(event.get("startDate"))
                if at is None or not start <= at <= start + CARD or _pair(event.get("name")) not in names:
                    continue
                starts.add(at)
                end = _stamp(event.get("endDate"))
                if end is not None and at < end <= at + CARD:
                    ends.add(end)
        except Exception as exc:  # noqa: BLE001 - an unavailable site must not interrupt the sports refresh
            log.warning("DAZN schedule not read (%s)", type(exc).__name__)
            self._down = True
            return None
        # Duplicate tiles can agree on the main start but omit or disagree on the end.
        if len(starts) == 1:
            return starts.pop(), ends.pop() if len(ends) == 1 else None
        return None
