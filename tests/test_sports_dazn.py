"""DAZN's public US schedule and event metadata, offline."""

import datetime
import json
import unittest
from unittest.mock import patch

from app.sports import dazn


def timestamp(text):
    return int(datetime.datetime.fromisoformat(text).timestamp())


SCHEDULE = "https://www.dazn.com/en-US/schedule"
MAIN = "/en-US/home/box1/card1"
URL = "https://www.dazn.com" + MAIN
GAME = {"title": "Luis Pérez vs John Smith", "start": timestamp("2026-05-03T22:00:00Z")}
START = "2026-05-04T01:00:00Z"


def tile(title="Perez vs. Smith", path=MAIN):
    return (f'<a href="{path}"><footer><span data-testid="standard-rail__tile__name">{title}</span>'
            '<span data-testid="standard-rail__tile__content">Perez vs. Smith</span></footer></a>')


def event(**fields):
    data = {"@type": "SportsEvent", "name": "Perez vs. Smith", "startDate": START, **fields}
    return '<script type="application/ld+json">' + json.dumps(data) + '</script>'


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.reads = []
        self.pages = {SCHEDULE: tile(), URL: event()}

    def read(self, url):
        self.reads.append(url)
        return self.pages[url]

    def test_missing_dazn_module_keeps_other_sports_sources(self):
        from app.sports import index
        sources = index._default_sources()
        self.assertIn("dazn", sources)
        original = __import__

        def without_dazn(name, globals=None, locals=None, fromlist=(), level=0):
            if level and "dazn" in (fromlist or ()):
                raise ImportError
            return original(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", without_dazn):
            self.assertEqual(index._default_sources().keys(), sources.keys() - {"dazn"})

    def test_main_only_across_midnight(self):
        others = ["Perez vs Smith: Prelims", "Perez vs Smith (en Español)", "Replay: Perez vs Smith",
                  "Countdown: Perez vs Smith", "Paul Perez vs John Smith", "Perez vs Woods"]
        self.pages[SCHEDULE] = "".join(tile(t, f"/en-US/home/item/{i}") for i, t in enumerate(others)) + tile() * 2
        self.pages[URL] = (event(**{"@type": "VideoObject", "endDate": "2026-05-04T02:00:00Z"})
                           + event(recordedIn=[{"duration": "PT2H", "endDate": "2026-05-04T03:00:00Z"}]))
        schedule = dazn.Schedule(self.read)
        for _ in range(2):
            self.assertEqual(schedule.broadcast(GAME), (timestamp(START), None))
        self.assertEqual(self.reads, [SCHEDULE, URL])

    def test_full_names_and_explicit_end(self):
        self.pages[SCHEDULE] = tile("John Smith v Luis P&#233;rez")
        end = "2026-05-04T00:20:00-04:00"
        self.pages[URL] = event(name="Luis Perez VS. John Smith", endDate=end)
        self.assertEqual(dazn.Schedule(self.read).broadcast(GAME), (timestamp(START), timestamp(end)))

    def test_surnames_alone_must_match_exactly(self):
        game = dict(GAME, title="Smith vs Pérez")
        self.assertEqual(dazn.Schedule(self.read).broadcast(game), (timestamp(START), None))
        self.pages[URL] = event(name="Luis Perez vs John Smith")
        self.assertIsNone(dazn.Schedule(self.read).broadcast(game))

    def test_conflicting_event_times_are_ambiguous(self):
        self.pages[SCHEDULE] += tile(path="/en-US/home/box1/card2")
        self.pages["https://www.dazn.com/en-US/home/box1/card2"] = event(startDate="2026-05-04T02:00:00Z")
        self.assertIsNone(dazn.Schedule(self.read).broadcast(GAME))

    def test_duplicate_start_keeps_only_an_unambiguous_end(self):
        end = "2026-05-04T04:00:00Z"
        self.pages[SCHEDULE] += tile(path=MAIN + "b")
        for first, second, expected in ((None, end, timestamp(end)), (end, None, timestamp(end)),
                                        (end, end, timestamp(end)), (end, "2026-05-04T03:00:00Z", None)):
            with self.subTest(first=first, second=second):
                self.pages[URL] = event(endDate=first)
                self.pages[URL + "b"] = event(endDate=second)
                self.assertEqual(dazn.Schedule(self.read).broadcast(GAME), (timestamp(START), expected))

    @patch.object(dazn, "PAGES", 1)
    def test_page_limit_keeps_confirmed_and_cached_matches(self):
        self.pages[SCHEDULE] += tile(path=MAIN + "b")
        schedule = dazn.Schedule(self.read)
        for _ in range(2):
            self.assertEqual(schedule.broadcast(GAME), (timestamp(START), None))
        self.assertEqual(self.reads, [SCHEDULE, URL])

    def test_untimed_or_unrelated_games_do_not_read(self):
        for fields in ({"timed": False}, {"start": None}, {"title": "Fight Night"}, {"sport": "Soccer"}):
            self.assertIsNone(dazn.Schedule(self.read).broadcast(dict(GAME, **fields)))
        self.assertEqual(self.reads, [])

    def test_page_must_confirm_event_title_and_zoned_time(self):
        for fields in ({"@type": "VideoObject"}, {"name": "Perez vs Smith: Prelims"},
                       {"name": "Peter Perez vs John Smith"}, {"name": "Woods vs Smith"},
                       {"startDate": "2026-05-04"}, {"startDate": "2026-05-04T01:00:00"},
                       {"startDate": "2026-05-05T01:00:00Z"}, {"startDate": None}):
            with self.subTest(fields=fields):
                self.pages[URL] = event(**fields)
                self.assertIsNone(dazn.Schedule(self.read).broadcast(GAME))

    def test_invalid_end_does_not_discard_start(self):
        for end in ("invalid", START, "2026-05-04T00:30:00Z", "2026-05-04T02:00:00"):
            self.pages[URL] = event(endDate=end)
            self.assertEqual(dazn.Schedule(self.read).broadcast(GAME), (timestamp(START), None))

    def test_only_local_event_paths(self):
        paths = ["https://example.org" + MAIN, "//example.org" + MAIN, MAIN + "?url=other",
                 "/en-US/home/../other", "/en-US/home/foo/bar/more", "/en-GB/home/foo/bar"]
        self.pages[SCHEDULE] = "".join(tile(path=p) for p in paths)
        self.assertIsNone(dazn.Schedule(self.read).broadcast(GAME))
        self.assertEqual(self.reads, [SCHEDULE])

    def test_failure_is_cached(self):
        for url in (URL, SCHEDULE):
            self.reads.clear()
            del self.pages[url]
            schedule = dazn.Schedule(self.read)
            for _ in range(2):
                self.assertIsNone(schedule.broadcast(GAME))
            self.assertEqual(self.reads.count(url), 1)

    def test_failed_pages_do_not_hide_matches_or_leak_details(self):
        self.pages[SCHEDULE] = tile(path=MAIN + "a") + tile() + tile(path=MAIN + "b")
        self.pages[URL + "b"] = "<html>private</html>"
        schedule = dazn.Schedule(self.read)  # first URL raises KeyError, last has no event
        with self.assertLogs(dazn.log, level="INFO") as notes:
            for _ in range(2):
                self.assertEqual(schedule.broadcast(GAME), (timestamp(START), None))
        self.assertEqual(self.reads, [SCHEDULE, URL + "a", URL, URL + "b"])
        self.assertEqual(len(notes.output), 1)
        self.assertNotIn("private", notes.output[0])
        self.assertNotIn(URL, notes.output[0])

    @patch.object(dazn, "time")
    def test_deadline_starts_at_first_read_and_allows_cached_matches(self, clock):
        self.pages[SCHEDULE] += tile("Woods vs Smith", MAIN + "b")
        self.pages[URL + "b"] = event(name="Woods vs Smith")
        clock.monotonic.return_value = 0
        schedule = dazn.Schedule(self.read)
        clock.monotonic.return_value = 180
        self.assertEqual(schedule.broadcast(GAME), (timestamp(START), None))
        clock.monotonic.return_value = 190
        self.assertIsNone(schedule.broadcast(dict(GAME, title="Woods vs Smith")))
        self.assertEqual(schedule.broadcast(GAME), (timestamp(START), None))
        self.assertEqual(self.reads, [SCHEDULE, URL])

    def test_pages_are_bounded_even_when_empty(self):
        self.pages[SCHEDULE] = "".join(tile(path=f"/en-US/home/card/{i}") for i in range(12))
        self.pages.update({f"https://www.dazn.com/en-US/home/card/{i}": "" for i in range(12)})
        with self.assertLogs(dazn.log, level="INFO") as notes:
            self.assertIsNone(dazn.Schedule(self.read).broadcast(GAME))
        self.assertEqual(len(notes.output), 1)
        self.assertLessEqual(len(self.reads), 5)

    @patch.object(dazn, "time")
    @patch("http.client.HTTPSConnection")
    def test_slow_schedule_leaves_only_remaining_time_for_event(self, connection, clock):
        clock.monotonic.return_value = 0
        chunks = iter([tile().encode(), b"", event().encode(), b""])

        def read(size):
            clock.monotonic.return_value = dazn.BUDGET - 1
            return next(chunks)

        response = connection.return_value.getresponse.return_value.__enter__.return_value
        response.status, response.read1.side_effect = 200, read
        self.assertEqual(dazn.Schedule().broadcast(GAME), (timestamp(START), None))
        self.assertEqual([call.kwargs["timeout"] for call in connection.call_args_list], [3, 1])
        self.assertEqual(connection.return_value.close.call_count, 2)

    @patch("http.client.HTTPSConnection")
    def test_no_redirects(self, connection):
        client = connection.return_value
        client.getresponse.return_value.__enter__.return_value.status = 302
        self.assertIsNone(dazn.Schedule().broadcast(GAME))
        self.assertEqual(connection.call_count, 1)
        self.assertEqual(client.request.call_count, 1)
