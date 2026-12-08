# Guide Page Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Guide page that searches and browses the programs of every provider and of the enabled Channels DVR channels, and adds a stream found there to coax.

**Architecture:** Each guide source (a provider's XMLTV, the Channels DVR guide, event names) is written to its own SQLite file with full-text search. `browse.py` joins those files with the config and the catalogs into rows, and answers the grid and the Airings list from them. The page is one new vanilla JS module over a few JSON routes.

**Tech Stack:** Python 3.13 stdlib (`sqlite3` with FTS5, `xml.etree`), `requests` (already used), unittest, vanilla JS, Node for page tests.

**Spec:** `docs/superpowers/specs/2026-12-06-guide-page-design.md` (approved 2026-12-06)

## Global Constraints

- Never open a stream, probe a feed or take a provider line from this page. No new provider request: provider programs come only from the XMLTV download that already happens.
- An index failure is logged and never stops or changes a lineup's guide.
- The Channels DVR guide is read every 4 hours on its own timer, never per search, page view, added channel or guide refresh. Only GET requests go to Channels DVR.
- A provider whose index is under 4 hours old is not indexed again.
- Kept programs: from 3 hours ago to 14 days ahead.
- SQLite files live in `/data/cache`, are written to a temp file and renamed over the old one, and use no WAL. They are not in backups.
- Stream URLs and credentials never reach an index, a log or the page. Error text goes through `app.hub._redact` before it is stored or returned.
- Search and scrolling are answered from the index, paged. Target: under 1 second on a catalog of about 56,000 streams.
- No new settings, no new dependency, no build step. Times use coax's time zone, not the browser's.
- A channel has one guide source (`config.one_guide`). Config changes only through `ConfigStore.update`.
- UI copy: American English, plain, no em dashes. Every page and dialog works at phone width.
- One change per commit. Commit messages end with the `Co-Authored-By` line of the session that makes them.

## Review Focus

- A provider XMLTV whose programs have no `stop`, or times with no zone offset: programs still show with a sensible end, and no offset means UTC. (Task 2)
- A guide download that is cut short, or is valid but empty: the last good copy stays searchable. (Task 3)
- Searches with punctuation, such as `A&E`, `9-1-1`, `"`, `*` or only `&`: results or an empty list, never an error. (Task 2)
- An index file that is damaged, or replaced while a request reads it: that source counts as missing and the page still answers. (Task 2)
- A browser in another time zone than coax, and the day the clocks change: day and time controls follow coax's zone, and no hour is lost or doubled. (Tasks 8 and 10)

## File Structure

| File | Responsibility |
| --- | --- |
| `app/guide/index.py` (new) | one SQLite file per source: write, replace, open, search, status |
| `app/guide/match.py` (new) | pure rules: filler, country marks, bare networks, matched station, same airing |
| `app/guide/eventindex.py` (new) | event airings of provider streams into the `events` index |
| `app/guide/dvrguide.py` (new) | read Channels DVR's channels and guide into the `dvr` index; the background timer |
| `app/guide/browse.py` (new) | rows, filters, grid pages, Airings, places to watch |
| `app/guide/xmltv.py` | hands each element of the existing download to the index |
| `app/server.py`, `app/main.py`, `app/cleanup.py` | routes, start the timer, remove files of deleted sources |
| `app/web/pages/guide.js` (new), `app.js`, `api.js`, `app.css` | the page |
| `tests/test_guide_index.py`, `test_guide_match.py`, `test_guide_dvr.py`, `test_guide_browse.py`, `test_guide_api.py`, `test_guide_page.py` (new) | tests |

Tests run with `python -m unittest <module> -v` from the repo root, in a Python 3.13 environment outside the repo with `requirements.txt` installed.

---

### Task 1: Branch, and check the facts on the live Channels DVR

**Needs from the maintainer:** the Channels DVR address. Read-only GET requests only. Nothing that names the maintainer's network, channels or accounts is written to the repo.

**Files:**
- Modify: `docs/superpowers/specs/2026-12-06-guide-page-design.md` (replace "Check first" with what was found)
- Create: `tests/fixtures/guide/dvr_devices.json`, `dvr_guide.json`, `dvr_collections.json`

- [ ] **Step 1:** `git fetch origin && git switch -c feat/guide-page origin/main`. Commit the spec and this plan.
- [ ] **Step 2:** GET `/devices` and `/api/v1/channels`. Record which fields hold: channel id, number, name, call sign, Gracenote station, logo, HD, favorite, hidden or disabled, device id, source name. Compare with a channel that is already hidden; if there is none, ask the maintainer to hide one.
- [ ] **Step 3:** GET `/devices/<one device>/guide` and, once, `/devices/ANY/guide`. Record size, time, days covered, whether `time` and `duration` query values are honored, and the airing fields. Expected from `events._game`: `Source` (`tms` for Gracenote), `ProgramID`, `Title`, `EventTitle`, `Summary`, `Image`, `Time`, `Duration`. Also expected: `EpisodeTitle`.
- [ ] **Step 4:** GET `/dvr/collections/channels`. Record what an entry of `items` looks like for a channel that is not coax's.
- [ ] **Step 5:** Run in the pinned base image of the `Dockerfile`: `python -c "import sqlite3; sqlite3.connect(':memory:').execute(\"create virtual table t using fts5(a, tokenize='unicode61 remove_diacritics 2')\")"`. Expected: no output, exit 0. (It already works on the development machine's Python 3.13.)
- [ ] **Step 6:** Write the three fixtures in the recorded shape with made-up channels (Raccoon Network HD, Cat Courtroom) and two devices, one of them `M3U-coaxmain` with channel id `coax-1`. Include one hidden, one favorite and one HD channel.
- [ ] **Step 7:** Update the spec and commit `Spec: Channels DVR guide calls as read on a live server`.

**Stop and go back to the maintainer** if enabled channels cannot be told from hidden ones, or if FTS5 is missing. If field names differ from Step 3, only `dvrguide.py` (Task 5) changes.

### Task 2: The index file

**Files:** Create `app/guide/index.py`, `tests/test_guide_index.py`

**Interfaces (produces):**

```python
KEEP_BEFORE = 3 * 3600; KEEP_AHEAD = 14 * 86400; FRESH_SECONDS = 4 * 3600; DESC_MAX = 400

def path(source: str) -> str            # <cache>/guide-<source>.db; source: "dvr", "events", "xmltv-<provider or XMLTV source id>"
def parse_time(text: str) -> int | None # XMLTV time to Unix seconds; no offset = UTC; unreadable = None
class Writer:                           # writes <cache>/.tmp-guide-*.db
    def __init__(self, source: str, now: float | None = None)
    def channel(self, channel: str, data: dict) -> None          # data is stored as JSON
    def program(self, channel: str, start: int, stop: int | None, title: str, subtitle="", desc="",
                image="", program_id="") -> None
    def commit(self) -> int             # fills missing stops, builds the search table, replaces the old file; returns the program count
    def discard(self) -> None           # safe to call at any time, also after commit
class Reader:                           # context manager, opened per request
    meta: dict                          # {"read_at": int, "programs": int}
    def channels(self) -> dict[str, dict]
    def covered(self) -> set[str]       # channels with a program that has not ended
    def programs(self, channels: list[str], start: int, stop: int) -> dict[str, list[Program]]
    def search(self, text: str, channels: set[str], start: int, stop: int, limit: int) -> list[Program]  # by start
    def near(self, start: int, seconds: int, channels: set[str]) -> list[Program]
Program = namedtuple("Program", "channel start stop title subtitle desc image program_id")
def open_reader(source: str) -> Reader | None    # None when missing or damaged (logged once per file)
def stamp(source: str) -> tuple | None           # (mtime_ns, size), for caches
def note(source: str, error: str) -> None        # "" clears; redacted here
def status() -> dict[str, dict]                  # {source: {"read_at": int | None, "programs": int, "error": str}}
```

Decisions: open with `mode=ro&immutable=1`; write with `journal_mode=OFF`, insert in batches. The tokenizer is `unicode61 remove_diacritics 2`. Searchable text is title and subtitle, plus the description only when there is no subtitle (that is where guides without one put the matchup). Each typed word becomes a quoted prefix term and all must match; a word with no letter or digit is ignored, and a search with no usable word returns `[]`. A missing stop is the channel's next start if that is within 6 hours, else start plus 1 hour. `program_id` is stored with letters and digits only, upper case, so `EP01234567.0012` equals `EP012345670012`. A commit with 0 programs over a file that has some is refused: `ValueError("no programs")`, old file kept. The `events` source is exempt, since it can rightly be empty.

- [ ] **Step 1: Write failing tests** in `IndexTest` (temp `guide.CACHE_DIR`):
  - `test_round_trip`: one channel and two programs come back from `programs()` in start order with equal fields.
  - `test_window_kept`: with `now=N`, programs ending at `N-3h-1` and starting at `N+14d+1` are gone; ending at `N-3h+1` and starting at `N+14d-1` are kept.
  - `test_times`: `parse_time("20261206150000 -0500") == 1796587200`, `parse_time("20261206200000") == 1796587200`, `parse_time("202612062000") == 1796587200`, `parse_time("soon") is None`.
  - `test_missing_stop`: starts at T and T+1800 with no stops give stops T+1800 and T+5400.
  - `test_search_words`: "rav bil" finds "NFL Football" / "Ravens at Bills"; "pokemon" finds "Pokémon"; "ravens jets" finds nothing; text only in the description matches when the subtitle is empty and not when it is set.
  - `test_search_punctuation`: `A&E`, `9-1-1`, `"`, `*`, `&`, `NEAR(`, `title:` and `""` never raise; `9-1-1` finds the title "9-1-1"; `&` gives `[]`.
  - `test_search_only_wanted_channels`: a match on a channel outside `channels` does not use up `limit`.
  - `test_empty_never_replaces`: commit with no programs raises `ValueError`, and the old file still answers; for `events` it replaces.
  - `test_damaged_file`: 100 bytes of text at `path("dvr")` gives `open_reader("dvr") is None` and `status()["dvr"]["error"]` set.
  - `test_replaced_while_open`: a Reader opened before a second commit still returns the first copy's programs.
  - `test_note_redacts`: `note("xmltv-p1", "GET http://h/xmltv.php?username=someuser&password=somepass failed")` keeps neither `someuser` nor `somepass` in `status()`.
- [ ] **Step 2:** `python -m unittest tests.test_guide_index -v`. Expected: ERROR, no module `app.guide.index`.
- [ ] **Step 3:** Implement. `search` and `near` join a temp table of the wanted channels, never a long `IN (...)`.
- [ ] **Step 4:** Same command. Expected: OK.
- [ ] **Step 5:** Commit `Guide index: one searchable SQLite file per guide source`.

### Task 3: Index the providers' XMLTV during the existing refresh

**Files:** Modify `app/guide/xmltv.py` (`parse_source`, `_fetch_and_parse`, `_refresh`), `app/cleanup.py`; create `app/guide/match.py`; test `tests/test_guide_index.py`, `tests/test_guide_match.py`, `tests/test_cleanup.py`

**Interfaces:**
- Consumes: Task 2; `backups.describe`.
- Produces: `match.is_filler(title: str, names: Iterable[str]) -> bool`
- Produces in `index.py`: `provider_sink(provider_id: str, url: str) -> Sink | None`. `Sink.element(elem)` takes a `<channel>` or `<programme>`, `Sink.commit()`, `Sink.discard()`. None of the three raises: the first error is logged and noted, and the sink goes quiet. None is returned when the index is under `FRESH_SECONDS` old and the URL is the one seen last in this process (kept in memory only, never on disk).
- `parse_source(stream, wanted, route, sink=None)`: existing callers are unchanged. The sink sees each element **before** `_serialize` renames its channel.

Decisions: standalone `xmltv_sources` are indexed the same way. Channel data is `{"names": [...], "icon": str}`. Names used for the filler check are the XMLTV display names plus the names of the provider's catalog streams with that tvg-id. Filler is dropped, not stored. `program_id` comes from `<episode-num system="dd_progid">`. Filler rule: remove a trailing time (`@ 11PM`, `- 11:00 PM`, `23:00`), then `describe()` of the rest has the same `compact` and `region` as one of the names. Also filler: `No event scheduled`, `No game today`, and titles that start with `Up next: `.

- [ ] **Step 1: Write failing tests**
  - `FillerTest`: `is_filler("US: FOX Sports 1 FHD @ 11PM", ["US: FOX Sports 1 FHD"])`, `is_filler("Fox Sports 1 11:00 PM", ["FOX SPORTS 1 HD"])` and `is_filler("No event scheduled", [])` are True; `is_filler("CNN Newsroom", ["CNN"])`, `is_filler("FOX Sports 2 @ 11PM", ["FOX Sports 1"])` and `is_filler("Dateline", [])` are False.
  - `ProviderIndexTest` (reuses `FakeDownloads` and `make_config` from `tests/test_guide_xmltv.py`): `test_all_ids_indexed` (a program of an id no channel uses is found); `test_lineup_output_unchanged` (lineup XML files are byte-identical with the sink and with `provider_sink` patched to return None); `test_index_error_keeps_the_guide` (`Writer.program` raises: summary `ok` stays True, lineup files are written, `status()` has the error); `test_cut_short_keeps_old_index` (a document cut in half: old programs still found); `test_one_download_per_source` (each URL is downloaded exactly once); `test_fresh_index_skipped` (a second refresh does not rewrite the file; with its `read_at` 5 hours old, or another URL, it does).
  - `test_cleanup`: `guide-xmltv-gone.db` older than a day is removed; `guide-xmltv-p1.db`, `guide-xmltv-x1.db`, `guide-dvr.db` and `guide-events.db` stay.
  - `test_not_in_backups`: `snapshots._extras(store)` lists no `.db` file.
- [ ] **Step 2:** Run `tests.test_guide_index tests.test_guide_match tests.test_cleanup`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the same plus `tests.test_guide_xmltv tests.test_dvr tests.test_event_groups`. Expected: OK.
- [ ] **Step 5:** Commit `Guide refresh: index every provider's programs from the same download`.

### Task 4: Event airings of provider streams

**Files:** Create `app/guide/eventindex.py`; modify `app/guide/events.py` (one new function); test `tests/test_guide_index.py`

**Interfaces:**
- Produces `events.stream_airing(config: dict, provider: dict, stream: dict, now=None, memo=None) -> dict | None`: `{"title", "subtitle", "desc", "image", "start", "stop"}` with aware datetimes, for a stream in a tagged and selected event group (slots or teams) or one whose name `parse` reads as a dated event.
- Produces `eventindex.rebuild(config: dict, now=None) -> int`. Writes source `events`, channel key `"<provider id>/<stream id>"`.

Decisions: `start` is the listed start (the airing's `kickoff`), never `START_PAD` earlier. No network: reuse `_airing` and `_team_airing` with `Espn(offline=True)`, no Channels DVR lookup and no team ids. Tagged streams go through `_slot` and `_team` with a stand-in channel holding only that stream, so the page and the M3U read a name the same way. A tagged slot whose name has no time (or cannot be read) gets its name from the current hour for `GENERIC_HOURS`, as in `entries`. Idle slots get nothing. Providers switched off are skipped.

- [ ] **Step 1: Write failing tests** in `EventIndexTest` (clock frozen as in `tests/test_event_groups.py`): `test_listed_start` (`NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET` is stored at 1:00 PM Eastern, title "NFL Football", subtitle "Ravens at Bills"); `test_slot_group_zone` (a bare "1pm" in a group tagged America/Chicago is 1 PM Central); `test_idle_slot_has_nothing`; `test_team_channel_game` (uses the cached scoreboard fixture); `test_ordinary_name_has_nothing` ("US| CNN HD"); `test_no_network` (`requests` and `urllib` patched to raise: the rebuild still works); `test_provider_off`.
- [ ] **Step 2:** Run `tests.test_guide_index`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run it plus `tests.test_events tests.test_guide_events tests.test_event_groups`. Expected: OK.
- [ ] **Step 5:** Commit `Guide index: event airings read from stream names`.

### Task 5: Read the Channels DVR guide in the background

**Files:** Create `app/guide/dvrguide.py`, `tests/test_guide_dvr.py`; modify `app/main.py`, `app/server.py` (`App.guide = None`; `on_refresh` calls `self.guide.wake_events()`), `AGENTS.md`

**Interfaces:**
- Produces `dvrguide.read(config: dict, call=channels_dvr._call, now=None) -> int`. Writes source `dvr`. Channel key: `"<device id>/<channel id>"`. Channel data: `{"id", "device", "source", "number", "name", "call_sign", "station", "logo", "hd", "favorite", "enabled", "collections": [names]}`.
- Produces `dvrguide.Timer(store, read=read, rebuild=eventindex.rebuild, clock=time.time)` with `start()`, `stop()`, `wake_events()`, `on_config(old, new)` and `tick()` (one pass, for tests). `main` sets `app.guide`, appends `on_config` to `store.listeners`, and stops it at shutdown.

Decisions: one device and one day at a time when Task 1 showed that `time` and `duration` are honored, else one device at a time; never `ANY`. Hidden channels are stored with `enabled: False` and no programs (Task 7 needs to know them). The filler rule applies only to airings whose `Source` is not `tms`, so a Gracenote show named after its channel stays. `subtitle` is `EventTitle`, else `EpisodeTitle`. `program_id` only for `tms` airings. One device failing fails the whole read, and the old copy stays. A failed collections call leaves every `collections` empty and is logged; it does not fail the read. The timer checks every 60 s: guide when its copy is 4 hours old, 15 minutes after a failure; events every hour and after a provider refresh. When the Channels DVR URL changes or is cleared, the old copy is deleted, and a new URL is read at once.

- [ ] **Step 1: Write failing tests** with the Task 1 fixtures and a recording fake `call`: `test_channels_and_programs`, `test_hidden_channel_has_no_programs`, `test_only_get_and_never_any` (every call is GET, no path holds `/ANY/`), `test_failed_device_keeps_old_copy`, `test_collections_failure_is_not_fatal`, `test_gracenote_title_equal_to_channel_is_kept`; for `Timer`: `test_four_hours` (no read at 3:59, one at 4:00), `test_fifteen_minutes_after_failure`, `test_no_url_no_call`, `test_url_change_drops_old_copy_and_reads`, `test_wake_events_rebuilds_events_only`, `test_tick_never_raises`.
- [ ] **Step 2:** Run `tests.test_guide_dvr`. Expected: FAIL, no module.
- [ ] **Step 3:** Implement. In AGENTS.md, under Event channels, keep the rule against `/devices/ANY/guide` and add that `dvrguide.read` is the one background reader of device guides, every 4 hours.
- [ ] **Step 4:** Run it plus `tests.test_server_integration tests.test_dvr`. Expected: OK.
- [ ] **Step 5:** Commit `Guide index: read the Channels DVR guide every 4 hours`.

### Task 6: Matching rules

**Files:** Modify `app/guide/match.py`, `tests/test_guide_match.py`

**Interfaces (produces):**

```python
def country(name: str, group: str) -> str | None      # alpha-3 code the name or group is marked with
def regions(config: dict) -> set[str]                 # gracenote.regions countries; none set = {"USA"}
class Stations:
    def __init__(self, channels: list[dict])          # dvr channel data with a station id
    def find(self, name: str, group: str = "", station_id: str = "", call_sign: str = "",
             allowed: set[str] = frozenset({"USA"})) -> tuple[str, str] | None   # (station id, "id" | "name")
def same_airing(a, b) -> bool                         # a, b have start, title, subtitle, program_id, station, channel_key
def channel_key(name: str, group: str, allowed: set[str]) -> tuple | None        # None: bare network or other country
```

Decisions:
- A country mark is a leading `XX|`, `XX:`, `[XX]` or `XX -` (2 or 3 letters) that is an ISO 3166 code or `UK` (but not `TV`), or a group that starts with a country's English name or such a code. The name's mark wins over the group's. Other prefixes (`NFL|`, `VIP|`, `4K|`) are not marks.
- `find` order: station id; then call sign (from the argument, the parenthesized code of `describe`, or `gracenote.explicit_callsign`), compared without `-DT`, `-TV`, `-CD`, `-LD`, digits after them, or a trailing `HD`; then the name by `describe` (`key` or `compact` equal, same `region`). A name that carries a call sign matches only by call sign. Two different station ids for one step means no match, with no fall through to a weaker step. Only an id match ignores the country and bare network rules.
- Bare networks: ABC, CBS, NBC, FOX, PBS, CW, MyNetworkTV, Ion, Telemundo, Univision, UniMás.
- `same_airing`: starts at most 300 s apart, and one of: equal non-empty `program_id`; equal title (case, accents and punctuation ignored) with an equal non-empty subtitle, or subtitles that are the same two teams by `events._same_game` at level 0 or 1; equal title with the same `station`, or the same `channel_key` when either side has no station.

- [ ] **Step 1: Write failing tests**
  - `CountryTest`: `("UK| Sky Sports", "")` GBR; `("[CA] TSN 1", "")` CAN; `("NFL| Ravens", "")` None; `("CNN", "GERMANY NEWS")` DEU; `("US: CNN", "UK News")` USA.
  - `StationsTest`: "US| COMEDY CENTRAL FHD" finds "Comedy Central" as "name"; a West feed never finds the East station; two stations named "News 12" give None; "UK| Comedy Central" gives None, and with its station id gives "id"; "US| CBS HD" gives None; "US| CBS (WJZ) HD" finds call sign "WJZDT"; "US| CBS (WXXX)" gives None although one "CBS" station exists; "Comedy Centrl" gives None.
  - `SameAiringTest`: two "NFL Football" at one time with different matchups are not the same; no subtitle and bare "CBS" against "FOX" are not the same; "Ravens at Bills" and "Baltimore Ravens at Buffalo Bills" are; "Kansas at Duke" and "Arkansas at Duke" are not; 300 s apart is, 301 s is not; equal program ids with different titles are; "SportsCenter" on "US| ESPN HD" and on "ESPN" are; on ESPN East and ESPN West are not.
- [ ] **Step 2:** Run `tests.test_guide_match`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement. The country table is a constant in `match.py` (alpha-2, alpha-3, English name).
- [ ] **Step 4:** Run it plus `tests.test_backups`. Expected: OK.
- [ ] **Step 5:** Commit `Guide matching: stations, countries and equal airings`.

### Task 7: Rows

**Files:** Create `app/guide/browse.py`, `tests/test_guide_browse.py`

**Interfaces (produces):**

```python
class Row:  # __slots__
    key: str            # "c:<channel id>", "d:<device>/<id>", "s:<provider>/<stream id>"
    kind: str           # "coax" | "dvr" | "stream"
    name: str; number: str; logo: str; group: str; hd: bool; favorite: bool
    collections: tuple; dvr_sources: tuple           # device ids
    provider: str; stream_id: str                    # streams only
    channel_id: int | None; state: str               # streams: "" | "added" | "off" (its only coax channels are disabled)
    picked: bool        # streams: its group is selected
    source: str; channel: str; how: str              # index source and channel of its programs; how: "own" | "id" | "name" | ""
    station: str; channel_key: tuple | None          # for same_airing
class Filters(NamedTuple): source: str = ""; collection: str = ""; favorites: bool = False; hd: bool = False; all_groups: bool = False
class Browser:
    def __init__(self, get_config, catalogs, now=time.time)      # catalogs: server.CatalogCache
    def rows(self, filters: Filters) -> list[Row]
```

Decisions:
- `filters.source` is `""`, `"dvr:<device id>"` or `"provider:<id>"`. Under `""` a stream on an enabled coax channel is not a row; under its provider it is, with `state="added"` and the channel's id. Coax channel rows are never in a provider's list.
- A DVR channel is coax's when its device is `channels_dvr.device_id(lineup id)` of a current lineup and its id is `coax-<channel id>`. It is shown once, as the coax channel. The coax row is dropped when every copy of it in Channels DVR is hidden, and its streams do not become rows under `""`.
- Coax rows: channels for which `output.listed` is true. Their number is the Channels DVR number, else the channel's own.
- Program source, first that has one that has not ended: as in the spec's table. Event group members use `events` only. A coax channel with neither a station nor covered XMLTV whose main stream is in `events` uses `events` too, so it never shows the padded copy that comes back from Channels DVR. A stream's XMLTV channel is its exact `tvg_id`; a coax channel's is `guide.xmltv_id` in `xmltv._channel_provider`'s index.
- `station` is looked up for every row (airings need it) but supplies programs only to rows with none of their own.
- `hd`: the Channels DVR flag when there is one, else `describe(name)["q"]` is 0, 1 or 2.
- Order: coax and DVR rows by number (`output._num_key`, then name), then streams by provider (config order), group and name (`output._name_key`).
- Rows are built once and kept until the config, a catalog file or an index `stamp` changes. One build at a time. A minute-old copy may be served for "has not ended".

- [ ] **Step 1: Write failing tests**, one per decision, against a small config, catalogs and indexes built with `Writer`: `test_stream_on_enabled_channel_not_doubled`, `test_provider_source_shows_it_tagged`, `test_coax_channel_in_dvr_once`, `test_hidden_in_dvr_leaves_no_stream_row`, `test_hidden_in_one_lineup_only_stays`, `test_disabled_channel_stream_is_off_with_channel_id`, `test_disabled_and_enabled_channel_counts_as_added`, `test_unpicked_group_needs_all_groups`, `test_provider_off_not_shown`, `test_event_group_never_uses_provider_xmltv`, `test_program_source_order` (each line of the spec's table), `test_matched_station_only_without_own_programs`, `test_no_guide_row_stays` (`how == ""`), `test_collection_and_favorites_keep_dvr_rows_only`, `test_hd_by_name`, `test_order`, `test_rebuilt_when_an_index_changes`, `test_works_without_dvr_index`.
- [ ] **Step 2:** Run `tests.test_guide_browse`. Expected: FAIL, no module.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command. Expected: OK.
- [ ] **Step 5:** Commit `Guide rows: every channel and stream with its programs' source`.

### Task 8: Grid, Airings and places

**Files:** Modify `app/guide/browse.py`, `tests/test_guide_browse.py`

**Interfaces (produces, on `Browser`; all return JSON-ready dicts):**

```python
MAX_HITS = 5000
def start_of(self, day: str, clock: str) -> int     # "2026-12-06", "15:00" in coax's zone to Unix seconds, down to the half hour; "" = now
def grid(self, filters, text: str, start: int, hours: int, offset: int, limit: int) -> dict
    # {"total", "offset", "limit", "start", "stop", "rows": [row_view + {"programs": [program_view]}]}
def airings(self, filters, text: str, offset: int, limit: int) -> dict
    # {"total", "more": bool, "offset", "limit", "items": [airing_view]}
def airing(self, filters, row_key: str, start: int) -> dict | None      # airing_view of one grid program
def info(self) -> dict
    # {"zone", "dvr": {"configured": bool}, "dvr_sources": [{"id", "name"}], "providers": [{"id", "name"}],
    #  "collections": [names], "has": {"favorites": bool, "hd": bool}, "ages": [{"id", "name", "read_at", "error"}]}
# row_view: key, kind, name, number, logo, group, source_name, provider, stream_id, channel_id, state, how
# program_view: start, stop, title, subtitle
# airing_view: title, subtitle, desc, image, start, stop, places: {"yours": [row_view], "dvr": [row_view], "providers": [row_view]}
```

Decisions: grid search keeps a row when every word is in its folded name and number, or when one of its programs overlapping the window matches. Airings searches programs that have not ended. Hits from every source are merged in start order: a hit joins the first entry with a member for which `same_airing` holds, and whose first start is within 300 s. An entry shows the fields of its best member (Gracenote, then most text). Two rows sharing one index channel are both places. More than `MAX_HITS` hits in one source cuts every source at the earliest cut-off start, so the list stays complete up to there, and sets `more`. `airing()` uses `Reader.near` with 300 s. Zone is `tz.effective(config)`; window arithmetic is in Unix seconds.

- [ ] **Step 1: Write failing tests**: `test_grid_page_and_programs`, `test_grid_search_by_name_number_and_program`, `test_grid_search_ignores_programs_outside_the_window`, `test_airings_next_week_found`, `test_airings_merge_three_places` (one entry, one place under each heading), `test_regional_games_stay_apart`, `test_west_feed_is_its_own_entry`, `test_event_merges_by_listed_start`, `test_cut_off_is_complete_up_to_the_cut` (patch `MAX_HITS = 3`), `test_airing_of_a_grid_program`, `test_start_of_follows_coax_zone` (process `TZ` set to another zone), `test_clock_change_days` (America/New_York, 2026-11-01 and 2026-03-08: `start_of(day, "00:00")` of the next day minus this day is 25 h and 23 h), `test_info_without_dvr`, `test_views_hold_no_url` (no `http` value except `logo` and `image`, no line login anywhere in the JSON).
- [ ] **Step 2:** Run `tests.test_guide_browse`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command. Expected: OK.
- [ ] **Step 5:** Commit `Guide: grid pages and airings with every place to watch`.

### Task 9: API and adding a stream

**Files:** Modify `app/server.py`, `app/web/api.js`; create `tests/test_guide_api.py`

**Routes:**

| Route | Answer |
| --- | --- |
| `GET /api/guide` | `Browser.info()` |
| `GET /api/guide/grid?q&source&collection&favorites&hd&all_groups&day&time&start&hours&offset&limit` | `grid()`; `start` (Unix) wins over `day` and `time`; `hours` 1 to 6, default 3; `limit` 1 to 200, default 50 |
| `GET /api/guide/airings?q&...filters&offset&limit` | `airings()` |
| `GET /api/guide/airing?row&start&...filters` | `airing()`, 404 when it is gone |
| `GET /api/guide/add?provider&stream_id` | `{"name", "event": bool, "choices": [{"label", "guide"}], "lineups": [{"id", "name", "guide", "default"}]}`; the first choice is preselected |
| `POST /api/guide/add {provider, stream_id, name, lineup, guide}` | the channel view; 409 `{"channel_id"}` when the stream is already on a channel |
| `GET /api/guide/backup-targets?provider&stream_id` | `{"channels": [{"id", "number", "name", "reason"}]}`, likely ones first (`reason` set), then the rest by number |

Decisions: choices in order: the guide that supplied the row's programs (own XMLTV: mode `xmltv` with the tvg-id and provider; matched station: mode `gracenote` with the station), then `channel_fields_from_stream`'s default. A stream in an event group has one choice, its event guide. `POST` builds on `channel_fields_from_stream`, `new_channel`, `next_free_number` and `_apply_lineups`; the check for an existing channel is inside the `store.update` mutate. It accepts only a `guide` equal to one of the choices (400 otherwise). Groups are never changed. The default lineup is the first one switched on; `GET` never creates one. Likely channels come from `backups.find_backups` with the stream as the reference, after channels with the same station. Add as backup uses `POST /api/channels/<id>/streams` with `mode: "append"`. Turn on uses `PUT /api/channels/<id> {"enabled": true}`.

`api.js` adds `guide()`, `guideGrid(p)`, `guideAirings(p)`, `guideAiring(p)`, `guideAddOptions(p)`, `guideAdd(body)`, `guideBackupTargets(p)`.

- [ ] **Step 1: Write failing tests** over HTTP with a scratch data folder and real modules: `test_grid_and_airings`, `test_bad_numbers_are_400` (`hours=99`, `start=x`, `day=2026-13-40`), `test_add_with_xmltv_choice` (saved guide is `xmltv` with the tvg-id and no station), `test_add_with_matched_station` (the station and no XMLTV id), `test_add_event_stream_keeps_event_guide`, `test_add_twice_is_409`, `test_add_from_unpicked_group_leaves_groups`, `test_add_unknown_guide_is_400`, `test_options_do_not_change_the_config`, `test_backup_targets_order`, `test_attach_appends_last`, `test_no_outside_requests` (`requests.request` and `requests.get` patched to raise: every GET route still answers).
- [ ] **Step 2:** Run `tests.test_guide_api`. Expected: FAIL with 404.
- [ ] **Step 3:** Implement. `App.browser` is created on first use.
- [ ] **Step 4:** Run it plus `tests.test_server_api tests.test_security_ui_audit`. Expected: OK.
- [ ] **Step 5:** Commit `Guide API: browse, search and add a stream`.

### Task 10: The page: grid, Airings, filters

**Files:** Create `app/web/pages/guide.js`, `tests/test_guide_page.py`; modify `app/web/app.js` (entry `{ id: "guide", label: "Guide", icon: "guide" }` after Channels; remove the `#/guide` redirect), `app/web/app.css`

**Interfaces (module-level functions in `guide.js`, so the Node tests can lift them out as `tests/test_ui_pages.py` does):** `mount(root)`, `unmount()`, `cellHtml(p, start, stop)`, `rowHtml(row, start, stop)`, `airingHtml(a)`, `nowNextHtml(row, at)`, `timeText(sec, zone)`, `query()` (the request values from the page state).

Behavior:
- Layout as in the spec's sketch. Filters that `info()` has no data for are not drawn. Source is a `<select>` with the groups "Channels DVR" and "Providers".
- A cell's left and width are percentages of the window, clipped to it. A program that began earlier shows a left arrow. Rows with `how === "name"` show "matched by name". Rows without programs say "No guide".
- 50 rows at a time, the next page when the end of the list comes within one screen (IntersectionObserver). An answer to an older query is dropped (a counter, as `routeTurn` in `app.js`).
- Search waits 250 ms. Every search asks for the grid and the Airings count together. With no search text, Airings says "Type something to search every guide." and shows no count. `more` shows as "5,000+".
- The line at the current time moves every minute. The grid does not reload by itself.
- Arrows move by the window's hours with `start`. Today and the time menu send `day` and `time`. All times are formatted with `info().zone`.
- The channel column and the time row are sticky inside the grid's scroll box. At 900 px or less the grid is the now and next list instead, from the same data. Use `matchMedia("(max-width: 900px)")`.
- A line under the grid gives the age of each source (`fmtAgo`) and names the ones with an error. No Channels DVR URL: "Add your Channels DVR address in Settings to see its channels here."
- The search box has `data-search` (the `/` key). Cells are buttons with a full label: title, time, channel. All text goes through `esc`.

- [ ] **Step 1: Write failing Node tests**: `test_cell_is_clipped` (a program from 2:30 to 3:30 in a 3:00 to 6:00 window has left 0% and width 16.667%), `test_matched_by_name_label`, `test_no_guide_row`, `test_airing_places_headings` (only headings with places are drawn), `test_now_next`, `test_time_in_coax_zone` (Node run with `TZ=Asia/Tokyo`, zone America/New_York, 1796587200 gives "3:00 PM"), `test_text_is_escaped` (title `<img onerror>`), `test_guide_route_no_longer_redirects`.
- [ ] **Step 2:** Run `tests.test_guide_page`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run it plus `tests.test_ui_pages`. Expected: OK.
- [ ] **Step 5:** Commit `Guide page: grid, airings and filters`.

### Task 11: Program details, Add channel, Add as backup, Turn on

**Files:** Modify `app/web/pages/guide.js`, `app/web/app.css`, `tests/test_guide_page.py`

**Interfaces:** `programDialog(row, program)`, `addDialog(row)`, `backupDialog(row)`, `turnOn(row)`, `lineupNote(lineupGuide, guide) -> string`, `updateRow(key, changes)`.

Behavior:
- Clicking a program opens its details (title, episode, time, description, picture) and the places, with the same actions as in Airings. A provider row or place has **Add channel** and **Add as backup**; with `state === "off"`, **Turn on** replaces Add channel; with `state === "added"`, it shows the channel's name and neither.
- Add channel: name, lineup, guide. `lineupNote` follows `events.guide_source`: when the chosen lineup would not use the chosen guide, "This lineup does not use XMLTV guides, so the channel will have no guide there." (or "Gracenote stations").
- Add as backup: a search box over the channels, likely ones first with their reason. "Added as the last backup of <name>."
- After each action the row and its places change in place through `updateRow`; search, filters, window and scroll stay. A 409 on Add marks the row as added and says so. `invalidate("channels")` so the Channels page reloads.

- [ ] **Step 1: Write failing Node tests**: `test_actions_by_state` (for "", "added", "off"), `test_lineup_note` (a note for lineup `gracenote` with an XMLTV guide and for `xmltv` with a station; none for `both` and `per-channel` with either), `test_update_row_keeps_scroll` (only that row's element is replaced), `test_backup_posts_append`.
- [ ] **Step 2:** Run `tests.test_guide_page`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command. Expected: OK.
- [ ] **Step 5:** Commit `Guide page: add a stream, add it as a backup, turn a channel on`.

### Task 12: Size run, rendering, documentation

**Files:** Modify `README.md`, `AGENTS.md`, `CLAUDE.md` (settled decision: the guide index is SQLite, On demand stays JSON)

- [ ] **Step 1: One timing and memory run**, script in the scratchpad, not the repo: a generated catalog of 56,000 streams, an XMLTV of 10,000 channels for 7 days, a Channels DVR guide of 600 channels. Record index time, file size, peak memory, and the time of the first and second grid, search and airings requests, with and without `all_groups`. Pass: every request after the first under 1 second. If the first one after a change is slower, build the rows in `Timer` after each index change. Delete the generated files.
- [ ] **Step 2: Render** (AGENTS.md "Layout checks"): real server, scratch data, made-up channels, fake Xtream panel and fake Channels DVR. Guide page, both views, program details and both dialogs, at iPhone 13 and desktop size, light and dark. Read the screenshots. Nothing past its card or the viewport; the sticky column and row hold while scrolling; add a channel and see the row change in place.
- [ ] **Step 3: Documentation.** README: a Guide section in plain English (what it shows, where programs come from, "matched by name", adding from a result, how fresh it is). AGENTS.md: layout lines, a "Guide page" section (files, sources, refresh, matching, routes), the new page in the UI patterns.
- [ ] **Step 4:** `python -m unittest discover tests`. Expected: OK, with no failure that `origin/main` does not have.
- [ ] **Step 5:** Commit `Docs: the Guide page`. Pushing, the pull request and any deploy wait for the maintainer.

## What this plan does not test

Real provider guides and a full-size real Channels DVR guide are seen only when coax runs on the production server. Deploying needs the maintainer's go-ahead.
