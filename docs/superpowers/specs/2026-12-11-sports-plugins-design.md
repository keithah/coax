# Sports plugins: one system for schedules and enrichment

Status: phase 1 built (source registry, `app/sports/plugins.py`). Base: `feat/sports-channels` at `33f0d89`
(other sessions still move that branch; re-check line numbers before building).

Already done on `feat/sports-channels` since this was drafted: D1 (slot and team channels are never listed, only
sources), lending between slot and team channels (`borrowed`, `check_lent`), `collapse`/`prefer`/`visible`, the
Settings "Event slots" row and "Games on team and event channels", and TheSportsDB backing off after a 429.

## Goal

`app/sports` becomes the only sports system. The old event-channel code in `app/guide/events.py`,
`app/guide/schedule.py` and `app/guide/eventindex.py` is retired. Two things become plugins:

- **Sources** add games to the index (ESPN, TheSportsDB, JustWatch today; Sherdog, WhoFights, TrillerTV,
  FloRacing, livesoccertv and others later).
- **Enrichers** add facts to a game that is already indexed (description, poster, venue, full card name, bouts,
  card parts). What they add reaches XMLTV when the game is added to the guide.

Adding a source or an enricher is one new module plus one line in a list. No settings per plugin, no discovery
at run time (no knobs, no extra layers).

## What exists today

### New code (`app/sports`, feat/sports-channels)

- Sources are hard-coded. `index._default_sources()` (index.py:137) is a dict of functions, `SOURCES`
  (index.py:43) sets merge rank, and `_refresh` (index.py:225-240) hand-codes each source's call shape: ESPN per
  Eastern day, JustWatch per country and Eastern day, TheSportsDB per UTC day when a key is set.
- Every source returns the normalized source game (sources.py:3-13): `source, id, sport, country, league,
  league_id, kind, start, stop, title, teams, broadcasts`. None means "did not answer", `[]` means "no games".
- `_build` (index.py:265-384) merges source games into index games. Teamless games merge only on the same title
  within `CLOCK_NEAR`.
- `match.find` ranks provider streams per game (after the build, injectable, fails soft).
- Add to guide: `channels._plan` snapshots chosen fields into `sports-channels.json` (channels.py:185-193).
  **XMLTV is written from that snapshot only** (`xmltv.game_entries`, xmltv.py:659-702), never from sports.db.
  Today the snapshot carries name, logo, league, sport, team names, start, end and card parts. Venue, season,
  round, description and poster never reach XMLTV.
- Fight cards: `guide.cards()` groups Combat games of one league into one channel with one programme per part
  (D7). No bouts, fighters or descriptions.

### Old code (`main`)

- Five enrichers behind `events.event_blurb` (events.py:1090): `Sportsdb` (556), `Sherdog` (738), `Trillertv`
  (1045), `Whofights` (671), `Floracing` (1070), on a shared `_Site` base (906) and `Sportsdb._fits` for name
  matching. Plus the ESPN UFC `fight_card` (events.py:2657), which wins over `event_blurb`.
- Schedule readers: `Espn._day`/`board_games` (events.py), `schedule.espn_games`/`sportsdb_games`
  (schedule.py), the Channels DVR Gracenote airings fetch `Guide._fetch` (events.py:1131).
- Slot pipeline: `parse`, `record_names`, `slot_state`, `resolve`, `collapse`/`visible`, `borrowed` and the hub's
  lent backups (`check_lent`), team channels (`team_state`), the `events` guide index, the events-only DVR sync.
- Config: `providers[].event_groups` (slot/team tags and zones), `events.prefer` (Team/Event/Both),
  `thesportsdb_key`.

## Findings that shape the design

1. **Several old enrichers are really sources.** Sherdog's upcoming list, the WhoFights list, TrillerTV's schedule
   and FloRacing's sitemap discover events that ESPN and TheSportsDB never list (BKFC, RIZIN, regional MMA, GCW,
   dirt racing). In the new model a game that is not in the index can never be added to the guide, so enriching
   it never happens. These modules become sources first, and enrichers of their own games and of other sources'
   games.
2. **Combat slot streams never match today.** `match.find` needs two teams for the event-row and package paths;
   a teamless card (UFC, PFL, BKFC) matches only through a broadcaster channel name. A provider slot stream named
   `PPV 07: UFC 310 Pantoja vs Asakura 10pm ET` is never a source for the UFC 310 game channel. So `events.parse`
   and the per-group slot zone are not dead: they move into the matcher, and a teamless matcher (card name and
   number, main-event fighters, time) is new work. Without it, deleting the slot pipeline loses every PPV.
3. **The teamless merge is too weak for more combat sources.** "UFC 310" (ESPN) and "UFC 310: Pantoja vs
   Asakura" (Sherdog) stay two games. The old `_fits` rule (one listing within 36 h whose words contain or are
   contained in the name; a short name needs two sides or a number) and the UFC number rule from `fight_card` move
   into the index merge.
4. **Enrichment must land in the snapshot.** XMLTV reads only `sports-channels.json`. Enrichers run over the
   planned set (at most 50 units in any 24 h), not all 14 days of the index, which keeps page budgets sane
   (Sherdog 4 pages per pass today). Results are cached per game key and copied into the assignment in
   `channels._plan`. The "plan changed" check must include those fields, or `refresh_events` never fires.
5. **Network vs cache stays split.** `POST /api/sports/guide` runs `channels.plan` in the request; it must read
   enrichment from cache only. Network enrichment runs in the hourly sports thread. After a follow, start one
   background enrich pass so a new game does not wait up to an hour.
6. **The new code borrows from `events.py`.** `_same_team`, `_key`, `CLOCK_NEAR`, `OVERTIME`, `GENERIC_HOURS`,
   `_CARD_PART`, `parse`, `_SIDES`, `_program`, `_text`, `_zone`, `ZONES`. They move into `app/sports` before
   `events.py` can be deleted.

## Plugin model

One module, `app/sports/plugins.py`, holds two plain lists. Order is rank.

```python
SOURCES = [espn, justwatch, thesportsdb, sherdog, whofights, trillertv, floracing]
ENRICHERS = [espn_card, thesportsdb, sherdog, trillertv, whofights, floracing]
```

A plugin is a module (or small class) with these names:

**Source**

| Name | Meaning |
| --- | --- |
| `NAME` | status key and raw-table key (`espn`, `sherdog`) |
| `enabled(config)` | False when it cannot run (TheSportsDB without a key) |
| `scopes(config, days)` | the `(scope, day)` pairs to read, replacing the hand-coded loop in `_refresh` |
| `fetch(scope, day, http)` | list of source games, `[]` for none, None when it did not answer |
| `NEAR_AGE`, `FAR_AGE` | freshness for today and tomorrow, and for later days (defaults from index.py) |
| `split(raw)` (optional) | re-files one answer under several scopes (ESPN's per-league split) |

**Enricher**

| Name | Meaning |
| --- | --- |
| `NAME` | cache and status key |
| `enabled(config)` | as above |
| `applies(game)` | by sport, league or source (Sherdog: Combat; FloRacing: Motorsport) |
| `enrich(game, http)` | dict over a fixed field set, or None for no match |
| `FRESH`, `PAGES` | cache age and new pages per pass |

Fixed enrichment fields: `name` (full event name), `desc`, `image`, `venue`, `bouts` (`[{a, b, weight, title,
start}]`), `parts` (`[{title, start}]`), `season`, `round`. Unknown keys are dropped.

**Merge.** For each field, the first non-empty value in `ENRICHERS` order wins, except `desc`, which is
assembled once (event description, then "Main event: ... Also: ...", then "At <venue>."), capped as today
(400 chars, `CARD_ALSO` 5). `parts` owner: the source game's own parts (ESPN card start-time clusters) first, then
an enricher's, then `guide.cards()` grouping. A cap of 50 still counts a card once.

**Shared plumbing, written once.** `http` (UA, 4 MB cap, timeouts, the 60 s wake-up for WhoFights), per-plugin
backoff (the `schedule._backing_off` pattern), per-plugin cache files in `cache_dir()`, status strings in
`meta["source:<name>"]` and a new `meta["enrich:<name>"]`, shown on the Sports page next to the source status.
The `_Site` schema.org reader and `_fits` matcher become helpers in `app/sports/sites.py`.

## Data path after the change

1. Sources fetch into `raw` (unchanged).
2. `_build` merges, with the stronger teamless rule.
3. `match.find` adds streams, now with the teamless and slot matcher (parse plus group zone).
4. `guide.plan` picks the planned set.
5. Hourly thread: enrichers run over the planned set; results go to `cache/sports-enrich.json` keyed by game key.
6. `channels._plan` copies enrichment into each assignment (cache only).
7. `xmltv.game_entries` writes `desc`, `icon` (poster before team logo), venue in the description, bouts in the
   description, part titles from `parts`, and the Upcoming rows' description (the old "Up next" behavior).

## What is retired

Each line needs a config migration note and its tests removed or ported.

- Slot pipeline: `record_names` and `event-names.json`, `slot_state`, `slot_labels`, `resolve` and
  `event-resolved.json`, `channel_game`, `fingerprint`, the events-only DVR sync (`visible`, `collapse`, `prefer`
  done upstream).
- Lent backups: done upstream (da531cd).
- Team channels: `team_state`, `team_aired`, `event-team-airings.json`, `schedule.py` entirely.
- Guide: the `events` index in `eventindex.py`, the Settings "Event slots" source row, `_add_events`,
  `_is_event_channel`, `events.entries` and its filler rows.
- Config: `events.prefer` (its Settings select is gone upstream; the key itself still to drop). `event_groups`
  slot tags and zones stay only as matcher input (finding 2); team tags go.
- Groups dialog: `suggest_group` stays only if slot tags stay.
- CLAUDE.md section 4 entries retired or rewritten: "Event groups carry a per-group tag and time zone" (Dec 3,
  narrowed to matching), "A game is listed once, on the kind Settings picks" (Dec 8), "Event slots and fight cards"
  (Dec 9, rewritten for game channels).

## Phases

One change at a time; each phase ships on its own with its tests.

1. **Source registry, no behavior change.** Built. `plugins.SOURCES`, the source interface, ESPN/JustWatch/TheSportsDB
   ported; `_refresh` loops over the list. Existing sports tests pass unchanged.
2. **Move the helpers.** Built. `app/sports/common.py` (standard library only) holds `_key`, `_same_team`,
   `CLOCK_NEAR`, `OVERTIME`, `GENERIC_HOURS`, `CARD_PART`/`_CARD_PART`, `_SIDES`, `_STOP`, `ZONES` and `_zone`;
   `events.py` imports them back (a test checks they are the same objects). Left in `events.py` on purpose:
   `clock` and `_espn_json` (tests patch them on `events`; moved code would stop being patched), `_time_ok` (calls
   `clock`), and `parse`, whose closure is the slot-name machinery: it moves, or is rewritten, with the slot and
   teamless matcher in phase 4.
3. **Enrichment seam.** Built, with Gracenote as the first enricher. `plugins.ENRICHERS` and `plugins.enrich`
   (first value per field wins over `desc`, `image`, `program_id`); `enrich` never makes a request, so
   `channels._plan` calls it inline (also inside POST /api/sports/guide) and stores the result as the assignment's
   `info`; `game_entries` writes the description after the matchup line and the picture as the programme icon
   (the channel icon stays the team logo); the Gracenote program id stays in the snapshot only. Gracenote is core
   coax, not sports: one coax setting, `gracenote.guide` (Settings > Guide > Gracenote details; off, `channels_dvr`
   or `plex`; off by default like every enrichment), picks the backend, and `app/guide/airings.py` reads it
   (`BACKENDS`: the Channels DVR guide `dvr`, only airings with a Gracenote program id, only a copy of the configured
   server; each Plex guide source `xmltv-<id>`) and searches it for airings near a time; anything in coax can use
   it, and no caller knows the backend. `app/sports/airings.py` adds only the game rule (both teams in the title or
   subtitle, start within `CLOCK_NEAR`) and a fixed pick, so the plan does not change hourly. zap2it (being added in
   its own session) joins as one `BACKENDS` entry plus its name in `config.GRACENOTE_GUIDES` and the Settings list. Next enricher: TheSportsDB, with
   an hourly fetch into its own cache and `enrich` reading only that cache.
4. **Combat.** Stronger teamless merge; Sherdog, WhoFights, TrillerTV as sources and enrichers; ESPN card bouts;
   teamless and slot matcher in `match.find`. The inline cases in `tests/test_event_fight_card.py` become their
   tests.
5. **FloRacing** as source and enricher (with D6, the motorsport session filter).
6. **Retire the old pipeline**, now that D1 is in, after one
   live check that every PPV slot a viewer used last week maps to a game channel.

## Open questions

1. **Gracenote airings.** Answered (Dec 12): kept, as one Gracenote enricher over the Gracenote guide picked in
   coax's own settings (Channels DVR or Plex; zap2it when it exists), reading the guide indexes rather than
   `Guide._fetch`. Sports never picks or knows the backend.
2. **Order against sports-channels.** This touches the same files (`index.py`, `channels.py`,
   `xmltv.game_entries`, `match.py`). Land it after `feat/sports-channels` merges, or build on top of that branch
   now?
3. **Slot tags.** Keep the Providers Groups dialog's slot tag and zone as matcher input (finding 2), or read
   zones from the stream name only and drop the tag? Without the tag, bare times like `10:30pm` have no clock.
