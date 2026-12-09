# Teamarr vs coax event channels: research and proposals

Research and proposals, written Dec 8, 2026. The steps the maintainer approved are built; see "Built" below. The rest
are proposals and each needs the maintainer's go.

**Sources**
- Teamarr at commit `b31a2c9` (Dec 6, 2026), cloned read-only. Paths are relative to its `teamarr/` package.
- Teamarr is licensed **AGPL-3.0**. coax is MIT. Its ideas can be used, but its regexes and keyword lists must
  be rewritten, not copied.
- coax at `4213867`.

**How the findings were checked**
- **Verified in source**: read or run by me.
  - Teamarr: `PLACEHOLDER_PATTERNS`, the discovery thresholds, `CARD_SEGMENT_PATTERNS`, the MMA segment docstring,
    the delete-threshold docstring, and that its XMLTV writer emits no `episode-num`.
  - coax: `events.parse`, run offline on sample names (see "The offline run").
- **From two read-only subagents**: everything else about Teamarr. Line numbers are theirs. Treat exact defaults
  as "reported", not verified. Examples: `postgame_buffer_hours`, the cache TTLs, and the claim that "No Event"
  and "24/7" exist only as user-added DB rows.

---

## Direction (Dec 8): resolve, enrich, prefer one channel per game

The maintainer's focus:
- When a slot name says an event exists, use what little the name gives to resolve it against a real schedule.
  Take the proper date, time, teams and venue from there.
- Look at the next 48 h on every sync, and skip what was already resolved.
- Example: `blah 8pm` becomes "NFL: Seahawks vs 49ers at Seattle, 5:00 PM" for a viewer in Pacific time.
- One channel per game. A setting picks whether the team channel or the event channel wins (team by default),
  and the loser's streams become backups.

### What coax does today (read from code at `4213867`)

- **Lookups run only in the full guide refresh, every 12 h or after a provider refresh.**
  - The 5-minute sync tick (`channels_dvr.TICK_SECONDS`) calls `xmltv.refresh_events`. That path is offline:
    `Espn(offline=True)` and cached boards only.
  - A name that appears between full refreshes is never looked up until the next one.
- **Some slot names are never looked up.** In `events.entries` and `_airing`:
  - An **untimed** slot (`PPV 07: Seahawks vs 49ers`, no time) gets no lookup at all. Its title is the raw text
    for 3 h.
  - A **known-league** dated name (`NFL 01: … 8pm`) is matched against Gracenote only. If Gracenote misses, ESPN
    is not asked (`guide.espn.game(p) if not p["league"]`). The airing is then "NFL Football" plus the raw text,
    with no venue and the name's time.
  - ESPN is asked only for slots of no known league, and only 6 h back to 3 days ahead.
- **Nothing remembers a result.** Each rebuild matches every name again; only ESPN boards and team lists are
  cached.
- **Team and slot channels for one game get different `episode/` ids.**
  - A team channel's id is `_identity(league, "", day, "A at B", [], game id)`, from `_team_airing`.
  - A slot's id is `_identity(league, label, day, sorted sides, notes)`, with no game id.
  - So the same game on a team channel and a slot channel is two listings, and a pass can record it twice.
  - The lineup also lists both channels.
- **Backups come only from `ch["streams"]`.** The hub's `_candidates` (`app/hub.py:717`) reads only the streams
  the user put on the channel.

### R1. A resolver with a cache, run on every sync for the next 48 h

**Where it runs.** A new `events.resolve(config, now)`, called on each sync tick before `refresh_events`, and in
the full refresh.

**What it reads.** Each stream in a tagged slot group whose name is not idle. That is the same set
`record_names` already walks.

**Which names it tries:**
- A dated or bare-time name starting from 6 h ago to 48 h ahead. The bare time is read in the group's zone, as
  today.
- An untimed name with two sides.
- A name with one side and a time (`Seahawks 8pm`).

**Sources, in order:**
1. Channels DVR's Gracenote airings: the existing `Guide.match`, for the league's series.
2. ESPN scoreboards for the Eastern days in the window. These are the same per-league, per-day files
   `schedule.espn_games` caches; a day already cached is not asked again.
   - The league's board when the label names one.
   - Otherwise every `ESPN_BOARDS` entry plus the tagged team leagues.
3. TheSportsDB with a key, for a league or day ESPN does not answer.

**Match rules.** These are today's `_same_team` levels and "exactly one game" rules:
- Two sides need the same two teams.
- With a time, the game must start within `MATCH_HOURS` of it.
- With no time, there must be exactly one game of those two teams in the window.
- One side needs one game for that team, starting within 30 min of the name's time.
- Ambiguous means no match.

**Cache.** One file, `cache/event-resolved.json`.
- Keyed by `<provider>/<stream_id>` plus the exact name, so a renamed slot resolves again.
- A hit holds the source, game id, league, title, sides (full team names), venue, start, stop, home logo and
  `key`.
- A miss holds when it was tried. It is retried after 2 h, so a name that never resolves costs one board scan
  every 2 h.
- An entry is dropped a day after its game ends, or when its stream's name changes.
- "Skip what was already resolved" is then one dictionary lookup per slot per tick.

**Time zone.** The settled rule stays: a bare time is read in the group's zone.
- If the name's time disagrees with the only matching game in the group's zone, but agrees with it in exactly
  one other US zone (`8pm` in a group set to Pacific, game at 5 PM Pacific), the game is still taken: two teams
  plus a time is evidence, not a guess.
- The Groups dialog then shows "names in this group look like Eastern time". Config is never changed by itself.

**Budget.** `LOOKUP_SECONDS` per tick, as today. The tick stops asking after the first connection error and
leaves the rest for the next tick.

**Files**
- `app/guide/events.py`: `resolve`, the cache, and `_airing` using a hit.
- `app/guide/schedule.py`: board reads for the window.
- `app/channels_dvr.py`: the tick calls `resolve`; a newly resolved slot changes the fingerprint, which
  triggers `refresh_events`.
- `app/guide/xmltv.py`: the full refresh resolves too.
- Tests in `tests/test_guide_events.py` and `tests/test_event_groups.py`: a frozen clock, saved boards, the Pacific
  example, the miss retry, and a renamed slot.

**Risk: medium.**
- The tick gains network reads where it had none. This is bounded by the 48 h window, the cache, per-day board
  files and `LOOKUP_SECONDS`.
- A wrong match puts a wrong game in the guide. The same "exactly one" rules apply, so ambiguity still gives
  nothing.

### R2. What a resolved slot shows

**Guide program** (XMLTV):

| Field | Value |
| --- | --- |
| Title | Gracenote's title when Gracenote had it, else the league series name ("NFL Football", from `LEAGUES`, or ESPN's league name). Channels DVR groups recordings by title, so it stays the series name. |
| Sub-title | "Seattle Seahawks vs San Francisco 49ers" |
| Description | "Seattle Seahawks vs San Francisco 49ers at Lumen Field, Seattle. Sun Dec 13, 5:00 PM PST." The time is in coax's zone (Settings), plus the name's notes. |
| Start and stop | the real kickoff minus `START_PAD`, to the league length (plus E2's tail) |
| Image | home team logo |
| Team ids | `<team-id system="tms">` when resolvable, as today |

**Channel name.** In the M3U and the XMLTV display name: today it is the slot label (`NFL 01`). Proposed:
"NFL: Seahawks vs 49ers" while the slot carries a resolved game, and the label otherwise. Open question 1 below.

**One airing per game, whichever kind of channel carries it.** A game can reach the lineup on two kinds of
channel, and only one kind is ever listed for it (R3):
- *game channels*: slots, `NFL 01: Seahawks vs 49ers 8pm`;
- *team channels*: team groups, `NFL: Seattle Seahawks`.

Both build their program from one function, `game_airing(game, notes)`, fed the resolved game:
- The same title, sub-title, description with venue and local time, image, start and stop, categories, team ids
  and `episode/` id.
- The Gracenote overlay (title, EventTitle, summary, image, times) applies to team channels too. Today
  `_team_airing` uses the ESPN schedule only and writes "A at B. At <place>".
- A team channel's guide for the game is then identical to what the game channel would show, and only its
  channel name differs.
- Outside the game, team channels keep "No game today" and slots keep "No event scheduled".

**One id per game.** A resolved slot and a team channel use one formula, `episode/` + sha1 of
`source:game id` + DISTINCT notes, so they share one listing and one recording.
- `_team_airing` moves to the same formula.
- Existing listings for team and resolved slot channels get new ids once. A pass by title is unaffected.

### R3. One channel per game: team (default), event, or both

**Setting** (decided Dec 8). Settings > General > Sports schedules, "Games on team and event channels".
- **Team** (default): one entry per game, a team channel.
- **Event**: one entry per game, a game channel.
- **Both**: one team entry and one event entry per game.
- Stored as `config.events.prefer`: `team`, `event` or `both`.
- This is a deliberate exception to the no-knobs rule, at the maintainer's request.

**Rule.** It runs per lineup and sync, for each game id with more than one listed channel. The pick is always the
first channel of that kind in lineup order.

| Mode | Listed for the game | Hidden for the game | Backups of each listed channel |
| --- | --- | --- | --- |
| Team | the first team channel (home and away channels collapse to one) | other team channels, all slots | the other team channel, then the slots |
| Event | the first slot | other slots, all team channels | the other slots, then the team channels |
| Both | the first team channel and the first slot | the other team channels and slots | every other channel of the game, the other listed one included |

**How hiding works.**
- A hidden channel is hidden the way an idle slot is: not in the M3U, its number position kept, and a "No event
  scheduled" or "No game today" block.
- A hidden team channel shows again once its game ends.
- Prelims, main card and multiview are different games by E1's keys, so they are never collapsed together.
- In Both, the two listed entries share one `episode/` id (R2), so Channels DVR shows one listing and records
  once.

**Backups.** They are assigned automatically from the resolve cache. At tune, `Hub._candidates` appends them after
the channel's own streams.
- They come from `events.borrowed(config, channel_id, now)`, which reads the resolve cache only (no network).
- Each borrowed channel's streams come in that channel's own order, with disabled streams skipped.
- They are never written into the channel's config, never become main in Smart Standby, and are not shown as
  the user's streams. The Status card marks them "from <channel name>".
- The one-connection-per-line rule still holds: a borrowed stream on a busy line is skipped, as any backup is
  today.

**Files**
- `app/config.py`: `events.prefer`, normalized, default "team".
- `app/guide/events.py`: the per-lineup game index, `borrowed`, and hiding in `_slot` and `team_state`.
- `app/output.py`: the hidden losers.
- `app/hub.py`: `_candidates`.
- `app/feedhealth.py`: borrowed streams are never promoted.
- The Sports schedules card in `app/web/pages/settings.js`, and the Status card row.
- Tests: hub with borrowed backups in an offline end-to-end run, plus M3U collapsing in all three modes.

**Risk: high (hub).**
- A borrowed backup takes a provider line only on failover, exactly like a user's backup.
- A hidden channel someone is watching keeps playing until the next tune, as with any hidden slot.
- A team channel hidden on game day (Team mode, the opponent listed first) can surprise its followers. Its own guide
  shows the game is on the other channel only if R2 adds that note; proposed: "On <channel name>" as its block title.
- A wrong R1 match would now hide a real channel. That is the reason R1's rules stay "exactly one game".

### Open questions for the maintainer

1. Rename a resolved slot channel ("NFL: Seahawks vs 49ers"), or keep the label (`NFL 01`) and put the game only
   in the guide? Proposed: rename. Channels DVR picks up names on its next M3U refresh.
2. Decided Dec 8: the first in lineup order wins; Team is the default; Event and Both are the alternatives; one
   entry per game (two in Both).

### Built (Dec 8-9, branch `claude/teamarr-events-42b79f`)

| Step | Commit |
| --- | --- |
| E1 card parts | `3c6117c` |
| R1 resolver | `783213a` (runs after provider refreshes and the full guide refresh, never on the 5-minute tick) |
| R2 shared airing and slot name | `73391a9` |
| R3 team/event/both and backups | `cff1b67` |
| E2 overtime hour, D2 filler names | `217eaf5` |
| Borrowed stream on the Status card ("From <channel>") | `e398119` |

Fixes from three review rounds followed on the same branch. Still open: the Groups dialog's "names look like another
zone" hint, D1 detection, E3 combat lengths, P3, P4, and an offline end-to-end engine run with borrowed backups.

### Build order

Each step is its own commit:
1. R1 resolver and cache, with E1's keys. The guide improves; nothing is hidden yet.
2. R2 output and the shared game id.
3. R3 preference, hiding and borrowed backups.
4. E2's tail and D2's filler names, which are independent.

---

## Top findings

1. **Prelims, Main Card and Multiview of one fight card get the same `episode/` id in coax** (verified). Channels
   DVR treats them as one listing and one recording, so a "Prelims" recording can stand in for the main card.
   This is the one confirmed bug-class gap. Fix: E1.
2. **A slot game that runs past its fixed length leaves the M3U while still on.** Visibility ends at
   `start + LEAGUES hours`, for example 3.5 h for the NFL. An overtime game drops out of Channels DVR at the next
   sync. Teamarr keeps the channel until end + 60 min. Fix: E2.
3. **Automatic detection is feasible from the cached catalog alone. It must not rely on the slot-name shape.**
   In an event group, `parse` reads linear names such as `Sky Sports 1: Premier League`, `BBC 1: News` and
   `FOX 5: Live` as "untimed" slots. The shape alone would tag linear groups. Teamarr detects by evidence: names
   matched to real fixtures, over several days. coax can do the same with its cached ESPN boards and the
   first-seen names it already keeps. Fix: D1.

The rest, in short:
- coax is ahead of Teamarr on Channels DVR specifics. It has `episode/` identity, Gracenote airings read from
  Channels DVR, and team ids. Teamarr has none of the three.
- Teamarr is ahead on combat sports (card segments from ESPN bout times), on fixture-based expiry, and on
  merging slots into one channel. Its merging is built on user knobs that coax's rules do not allow.

### The offline run

`PYTHONPATH=. python3 p.py` against `app.guide.events.parse`. Now is 2026-12-07 20:00 UTC, the zone is New York,
and each name was parsed with and without a group zone. `None` means the name is not read as an event channel's.

| Name | No group zone | In a slot group |
| --- | --- | --- |
| `PPV 07:` | idle | idle |
| `PPV 07: No Event` | idle | idle |
| `EVENT 26` | None | **None, so listed** (slot_state shows an unreadable name) |
| `PPV 07: 24/7` | None | **untimed, so listed** |
| `PPV 07: UFC 323 Pantoja vs Asakura (Prelims) 12/07 6:00 PM ET` | event, key `bead5287…` | same |
| `… (Main Card) …`, `… (Multiview) …`, and `PPV 08: …` with no note | **all key `bead5287…`** | same |
| `Sky Sports 1: Premier League`, `BBC 1: News`, `FOX 5: Live`, `UK \| Sky Sports 1 \| HD` | None | **untimed** |
| `ESPN 2`, `24/7 Movies 3` | None | None |
| `NFL 01: Bills vs Broncos 12/07 1:00 PM ET` | event | event |

---

## Part 1. Enrichment

### What Teamarr does, in one paragraph

**Gating and matching.** Teamarr creates nothing from a name alone. A stream becomes an event channel only after
it matches a fixture from a data provider: ESPN, TheSportsDB, MLB StatsAPI, HockeyTech, NASCAR, Squiggle and
others, listed in `providers/__init__.py`.
- Names are normalized first (`consumers/matching/normalizer.py` `normalize_stream`): provider and live-status
  prefixes, quality tags, mojibake, city translations, and date and time masking.
- Each name is then classified (`consumers/matching/classifier.py` `classify_stream`) as team-vs-team, event
  card, racing, tennis, team-only, all-star, or placeholder.
- Matching (`consumers/matching/team_matcher.py` `_match_against_candidates`) scores both sides with a fuzzy
  matcher (rapidfuzz `token_set_ratio`). Each side needs a score of 60 or more. Aliases come from a user table,
  then a built-in table, then a country resolver.
- A fixture veto rejects two real teams that never share a league (`identity.py`), so the Lightning cannot match
  the Rays.
- Ties are broken on score, then an exact team name, then the date in the name, the stated time, future over
  past, and home and away orientation.

**Guide entries.** These are template-driven (`consumers/event_epg.py`, `database/default_templates.py`):
- The title is a curated per-league string such as "NBA Basketball". The subtitle is `{team1} {at_vs} {team2}`.
- The description cascades through ESPN preview text, then notes, then a last-five line.
- Categories are `Sports`, `{sport}` and `Sports event`. Flags are new and live.
- The start is pushed back by the pregame minutes. The stop is start plus the sport's length (MMA 5 h).
- Pregame and postgame filler is split into 6-hour blocks, and postgame re-reads the final score.
- Art comes from an external "game-thumbs" image server through an `art_base_url` setting.
- Channel ids are `teamarr-event-<id>[-segment][-keyword][-feed-team]`. Its Channels DVR client
  (`channelsdvr/client.py`) only triggers refreshes. It never reads Gracenote.

### Items

**E1. Card segments and multiview share one listing (verified gap)**
- *Teamarr*:
  - `utilities/constants.py` `CARD_SEGMENT_PATTERNS` defines combined, early_prelims, prelims and main_card.
  - `consumers/mma_segments.py` and `providers/espn/mma.py` `_parse_mma_event` read the segment times from the
    bout times on ESPN's MMA scoreboard: three distinct times are early prelims, prelims and main card.
  - The channel key includes the segment (`consumers/lifecycle/creator.py`, `database/channels/crud.py`
    `find_existing_channel`).
- *coax*: `DISTINCT` (`app/guide/events.py`) splits only on language, women's or men's, and game N. Prelims,
  Main Card, Early Prelims and Multiview are treated as feed notes, so they share the `episode/` id (see the run).
- *Proposal*: add card segments to `DISTINCT`: early prelims, prelims, main card, and a separate multiview,
  written fresh. A name with no segment note stays the plain event. That fits the setup doc's idea of keeping
  prelims, main card and multiview apart while merging plain feeds.
- *Files*: `app/guide/events.py` (`DISTINCT`), plus a case in `tests/test_guide_events.py` that fails on today's code.
- *Risk*: low. Keys change only for names carrying these notes. A Channels DVR pass set by title is unaffected.

**E2. Overtime: a game still on drops out of the M3U (inferred from code)**
- *Teamarr*: delete time is the estimated end plus a 60 min post buffer, or 23:59 that day
  (`consumers/lifecycle/timing.py` `_calculate_delete_threshold`). A stale provider status falls back to
  "final at end + 2 h". The streams of a game reported live are held (`lifecycle/cleanup.py` `_event_in_progress`).
- *coax*: `_slot` sets `visible = now < end` with `end = start + LEAGUES hours`, or 3 h for an unknown league.
  An NFL game listed at 1:00 PM has its slot hidden from 4:30 PM, and Channels DVR drops the channel at the next
  sync even in overtime. The airing's stop has the same edge; recording extension covers delivery delay only.
- *Proposal*: a hard-coded tail, no knob. The slot stays visible until `end + 1 h`, and the guide fills that hour
  with the airing's title. Optionally, keep it visible while a cached ESPN board (`schedule.cached_games`, no new
  reads) says the game is not final.
- *Files*: `app/guide/events.py` (`_slot`, `entries`), `tests/test_event_groups.py`.
- *Risk*: low. The cost is one hour more of an ended slot in the lineup.
- *Not checked*: a live overtime case. This is read from code only.

**E3. Combat sports length and segments (partly inferred)**
- *Teamarr*: MMA runs 5 h, and segments get exact times from ESPN bout times (see E1).
- *coax*: a `PPV 07: UFC …` slot has no `LEAGUES` entry, so it gets `GENERIC_HOURS` = 3 h. A 6 PM early prelims
  start of a PPV is hidden at 9 PM, before the main event.
  - `mma/ufc` is in `ESPN_BOARDS`, but `board_games` reads `competitions[0]` and `competitor["team"]`.
    Teamarr's parser treats each competition as a bout with athletes, not teams. My inference is that coax's
    UFC board lookup never matches.
  - To be confirmed against one saved `mma/ufc` scoreboard (offline fixture) before any change.
- *Proposal*, in order:
  - (a) A combat-sport length (about 6 h) when the label or event says UFC, PPV, boxing, Bellator or PFL. Word
    list written fresh.
  - (b) If the scoreboard shape is confirmed, read the card's bout times into per-segment starts. The prelims
    and main card slots then get their own start, which E1's split keys need.
- *Files*: `app/guide/events.py` (`LEAGUES` or a combat-hours rule, `board_games` or an MMA variant),
  `app/guide/schedule.py` if team groups need it, plus tests with a saved board.
- *Risk*: (a) low. (b) medium: a new parser shape needs the offline fixture first.

**E4. Matching precision: fixture veto and tie-breaks**
- *Teamarr*: `identity.py` fixture veto, a fuzzy threshold of 60 per side, and an eight-step tie-break
  (`team_matcher.py` around L2085).
- *coax*: exactly-one-match rules (`_same_team` levels, `match` refusing two live programs, ESPN "exactly one
  scoreboard"). Ambiguity means no match.
- *Proposal*: **no change**. coax's rule is stricter and suits "a wrong guess puts a recording hours off". Teamarr
  needs tie-breaks because it matches more permissively across hundreds of leagues. If one is ever wanted, take
  only "a side equal to a team's exact name wins".
- *Risk*: none.

**E5. Richer descriptions (preview and recap)**
- *Teamarr*: ESPN `/summary` preview text, plus postgame filler that re-reads the final score
  (`providers/espn/client.py`, `consumers/filler/event_filler.py`).
- *coax*: a Gracenote summary when matched, else the matchup, venue and notes.
- *Proposal*: optional and low value. If wanted, read ESPN's preview only inside `schedule.refresh`, for games
  already matched, and cache it with the boards. No reads from the M3U or `refresh_events`.
- *Files*: `app/guide/schedule.py`, `app/guide/events.py` (`_airing`).
- *Risk*: low for the code. It adds ESPN calls per game, so cap them under `LOOKUP_SECONDS`.

**E6. Matchup art and channel logo badges: do not adopt**
- Teamarr builds programme art (`{league}/{away}/{home}/cover.png`) and network-badged channel logos from an
  external image server set by `art_base_url` (`database/default_templates.py` L59-81).
- That is a sidecar plus a setting, against the "no sidecars" and "no knobs" rules. coax's home-team logo, else
  the league logo, stays.

**E7. Where coax is ahead: keep**
- `episode/` identity, so feeds of one game share one listing and one recording. Teamarr's
  `utilities/xmltv.py` writes no `episode-num`.
- Gracenote airings from Channels DVR (title, EventTitle, summary, image), plus `<team-id system="tms">`.
  Teamarr only borrows a "gracenote_category" title string.
- These are the reason coax's events record cleanly in Channels DVR. Nothing from Teamarr should replace them.

**E8. Not relevant to coax**
- EPG-anchored matching of linear channels (`consumers/matching/epg_matcher.py`): coax's linear channels already
  carry Gracenote stations.
- Racing sessions and tennis: possible later. No user ask.
- Negative match caches: coax already caps lookups per rebuild and caches boards per day.

---

## Part 2. Automatic identification of event groups

### How Teamarr does it (`consumers/source_lifecycle/discovery.py`)

- **Every unread group is scanned.** It runs every M3U group no source reads yet through the real filter and
  matcher, using a throwaway source (`_scan_account`). The group's name is never a gate.
- **Evidence is kept for 7 days** (`EVIDENCE_WINDOW_DAYS`). The thresholds, verified:

| Constant | Value | Meaning |
| --- | --- | --- |
| `GAME_MATCHES_REQUIRED` | 3 | two-team matches needed per scan |
| `GAME_MATCHES_REQUIRED_WITH_NAME` | 1 | the same, when the group name names a subscribed league |
| `TEAM_MATCHES_REQUIRED` | 3 | one-team matches, counted only with a league in the name |
| `REPLAY_STREAM_SHARE` | 0.5 | at least this share of "replay" streams makes a replay group, never suggested |
| `SAME_CONTENT_OVERLAP` | 0.8 | mirror groups are folded together when their events overlap this much |
| `SAME_CONTENT_MIN_EVENTS` | 3 | each group needs at least this many events to be folded |
| `AUTO_EVIDENCE_DAYS` | 2 | automatic mode needs evidence on this many days |
| `AUTO_LEAGUE_SHARE` | 0.5 | automatic mode needs this share of matches in leagues set to automatic |
| `MANAGED_IDLE_DAYS` | 14 | an added source with no match this long is disabled (21 days with a league in the name) |

- **The user decides.** `GET /candidates`, then accept, dismiss or restore (`api/routes/source_discovery.py`).
  An automatic mode adds groups on its own.
- **Filler and placeholders.**
  - Placeholders come from `PLACEHOLDER_PATTERNS` (`utilities/constants.py` L309, verified): label plus number
    with nothing after (`espn+ 12`, `ufc 300 :`), `channel N`, TBA and TBD, coming soon, off air, no signal,
    stand by, technical difficulties.
  - `services/stream_filter.py` adds two more gates: unsupported sports, and an "event-like" check (separators,
    dates, times, `PPV`, `UFC \d+`, Main Card, Prelims).
  - Combat streams that are not fights are excluded by `COMBAT_SPORTS_EXCLUDE_PATTERNS`: weigh-in, press
    conference, countdown, embedded, replay, highlights.
  - "No Event" and "24/7" are not built in. They are reported to exist as user rows in `detection_keywords`.
- **Time zone.** A zone written in the name wins. Otherwise each source has a `stream_timezone` setting
  (`database/groups.py`). An unknown zone skips the stated-time gate. Teamarr never guesses a zone from data.

### What coax has

- Tags are set by hand in the Groups dialog (`server.h_provider_groups`, `h_provider_groups_save`,
  `config.normalize_event_groups`).
- `events.parse`, `PLACEHOLDER`, `SENTINEL`, the cached ESPN boards and team lists (`schedule.cached_games`,
  `cached_teams`), and the first-seen names (`event-names.json`, `_note`). The names are kept only for groups
  already tagged.

### D1. Proposal: suggest a tag in the Groups dialog, by evidence, never applied unasked

**Where it runs.** In `h_provider_groups`, from the cached catalog (`self.app.catalogs`) only. It makes no
provider, ESPN or Channels DVR reads and is computed per dialog open. It is shown like Auto-match suggestions: a
"Looks like event slots" or "Looks like NFL teams" chip on the row. Nothing is saved until the user picks the
tag and saves.

**Scoring a group with N ≥ 4 streams:**

| Name | How it is computed |
| --- | --- |
| `dated` | share of names `parse(name, zone, now)` reads as `event` with no group zone, so only names stating a zone count, or as `undated` |
| `idle` | share read as `idle` (`PPV 07:`, `NFL 03: No Event`, sentinel dates) |
| `fixtures` | number of names whose two sides match a game in the cached ESPN boards (`schedule.cached_games`, same rules as `Espn.game`) |
| `linear` | share of names with `24/7`, or a bare network-plus-number shape with no sides, date or time |
| `replay` | share containing replay, encore, classic or highlights |

**Rules:**
- Suggest **slots** when `fixtures ≥ 3`, or `fixtures ≥ 1` and the group name has a slot word (PPV, Event or
  Events, Live Events, a `LEAGUES` key, ESPN+, Peacock, DAZN). The share `dated + idle` must be ≥ 0.5, `linear`
  < 0.2 and `replay` < 0.5.
- The group-name words are a tiebreak only, as in Teamarr. A group named "PPV" whose names never match a
  fixture is not suggested on its name.
- Suggest **teams** when the group name names a league from `/api/event-leagues`, and at least 3 channel names
  resolve to exactly one team of that league's cached team list (the `team_state` matcher). Team names carry no
  time, so no zone is involved.

**Zone.** Detection never sets one silently.
- The suggestion carries a zone only when names state one: `ET`, `PT` and the like through `ZONES`, majority
  vote. It is labelled "from the names".
- Otherwise the zone select stays empty and Save refuses a slots tag without a picked zone. Today the default is
  `SLOT_ZONES[0]`.
- This keeps the settled decision: a bare time cannot say its clock.

**Rotation signal (optional, second step).**
- Teamarr's lesson is "evidence over days". coax's version is name rotation: slot names change between
  refreshes and linear names do not.
- Keep a per-group count of names changed since the previous refresh, written by the catalog refresh in a small
  `cache/group-rotation.json` with no stream data. Only the first-seen file exists today, for tagged groups.
- A group whose names turned over in two refreshes on different days is strong evidence. This replaces
  Teamarr's 7-day store with one counter per group.

**Files**
- `app/guide/events.py`: a `suggest(streams_by_group, now)` that only reads.
- `app/server.py` (`h_provider_groups` adds `suggested: {kind, zone?, league?, why}` per group).
- The Groups dialog in `app/web/` (chip, an empty zone until picked, Save validation).
- `app/providers/` refresh hook for the optional rotation file.
- Tests: `tests/test_event_groups.py` with linear, replay and slot fixtures, including the run's false
  positives. A jsdom check of the dialog and a phone-width render (CLAUDE.md UI rules).

**Risk: medium.**
- A false "slots" chip on a linear group is harmless until saved. A saved wrong tag switches channels to XMLTV,
  and the dry-run count already warns about that.
- No live access is needed to build it; fixtures come from saved catalog shapes.
- **Not adopted from Teamarr:**
  - Automatic mode: it applies without approval, which is against the Auto-match holding-pattern decision.
  - Per-user include and exclude regexes, the detection keyword tables, and the source idle and disable policy:
    all knobs.

### D2. Proposal: more names read as filler (small, independent)

- **Label and number only, no separator.** `EVENT 26` and `PPV 07` with nothing after are idle in a slot group.
  Today they are `None` and listed. Teamarr's equivalent is `^espn\+?\s*\d+\s*[-:]?\s*$` and its siblings.
- **`24/7` as the whole rest of a slot name** is idle in a slot group. Today it is untimed and listed.
- **Combat non-events** (weigh-in, press conference, countdown, embedded): keep them listed (they are real
  programs), but give them their own `DISTINCT` key so they never share an `episode/` id with the fight. Hiding
  them would reverse "never hide what cannot be read". The maintainer can decide that separately.
- *Files*: `app/guide/events.py` (`SLOT` or `PLACEHOLDER` and `DISTINCT`), `tests/test_guide_events.py`.
- *Risk*: low. A slot group whose real event is literally named "24/7" (the old HBO series) would be hidden.
  Accepted as rare.

---

## Part 3. The PPV and fight-card ideas from the setup doc

**P1. Keep only real events**
- *coax already*: hides idle, ended and later-day slots, and slots with no catalog name.
- *Gaps*: D2 (bare `EVENT 26`, `24/7`), E3 (a combat card hidden at 3 h), and untimed names (P4).

**P2. One event across slots and providers becomes one channel with backups, keeping prelims, main card and multiview apart**
- *Teamarr*: one channel per `(event_id + segment, provider, exception keyword, feed team)`, with every matching
  stream from every group attached (`creator.py` `process_matched_streams`). Mode is `consolidate` or
  `separate`, a knob.
- *coax already*: every feed of one event shares an `episode/` id, so Channels DVR shows one listing and records
  once, across slots and providers. With E1, prelims, main card and multiview get their own ids. That covers
  "keep apart" for the guide and recordings.
- *Gap*: the lineup still lists every slot carrying the event, so a viewer sees duplicates, and a failing slot
  does not fail over to another slot of the same event.
- *Options*:
  - **(a)** Stay as is plus E1. Low risk, already recording-correct.
  - **(b)** Per lineup, list only the first visible slot of each key, hiding the others like idle with positions
    kept. At tune time the hub appends the other slots' streams of the same key as backups.
  - (b) touches the hub's per-channel stream list, Smart Standby state, line accounting across providers, and
    the settled rule "the user picks the streams, coax picks the order". Automatic backups would be streams the
    user never picked.
- *Files for (b)*: `app/guide/events.py` (key index per lineup), `app/output.py` (hide the duplicates), the hub
  tune path and `feedhealth` (temporary backups not scored as the user's), plus offline end-to-end engine tests.
- *Risk for (b)*: **high**. It needs the maintainer's go on the rule, and an offline engine run before anything
  live. Recommendation: (a) now, (b) only if duplicates are reported as a real problem.

**P3. A placeholder guide entry titled with the event, so Channels DVR can record it**
- *coax already*:
  - A dated slot gets "Up next: <event>" filler, then the airing, from `entries`.
  - An untimed listed slot gets its name as title for `GENERIC_HOURS`.
  - Both carry `episode/` (dated) and Sports categories.
- *Small gap*: an untimed slot's title is the raw stream name, label and quality tags included. Its block starts
  at the hour it was built, so it can be recorded only "now", not scheduled.
- *Proposal*: for the title, use `parsed["event"]` (label and quality already stripped) when present. Times
  cannot be invented, so nothing more.
- *Files*: `app/guide/events.py` (`entries`). *Risk*: low.

**P4. Expiry for finished events left in slots for days**
- *Teamarr*:
  - Fixture-anchored: a stale name still matches the past fixture and is marked past or final, so no channel is
    made (`lifecycle/timing.py` `categorize_event_timing`).
  - A renamed slot is detached as "content changed".
  - Name-only discovery candidates go stale after 7 days.
- *coax already*:
  - Dated names hide at `end`.
  - Bare times use the day the name was first seen (`seen_day`), so yesterday's "8pm X vs Y" left up today
    stays hidden after it ends.
- *Gap*: untimed and unreadable names stay listed forever, deliberately ("never hide what cannot be read").
- *Proposal*:
  - Hide an untimed name that is unchanged for 24 h since first seen. `_note` already stores the moment.
  - Better: hide it once a two-team untimed name matches a cached ESPN game that is final.
  - Either reverses a deliberate rule, so it needs the maintainer's go. The fixture-based variant is the safer
    of the two, because it needs evidence.
  - `record_names` notes names only for tagged slot groups, which is the only place this applies.
- *Files*: `app/guide/events.py` (`_slot`), `tests/test_event_groups.py`.
- *Risk*: low to medium. A long-running untimed slot, such as a 24 h stream, would vanish after a day.

---

## Suggested order (each its own commit, each needing a go)

| Order | Item | Why |
| --- | --- | --- |
| 1 | E1 | card segments and multiview get distinct ids: confirmed, tiny, fixes recordings |
| 2 | E2 | 1 h visibility tail: games in overtime stay in the lineup |
| 3 | D2 | bare label and number, and `24/7`, read as idle |
| 4 | E3 (a) | combat length; (b) after a saved UFC scoreboard confirms the shape |
| 5 | D1 | suggestion chip in the Groups dialog, zone never guessed |
| 6 | P3 | untimed title cleanup |
| 7 | P4 | expiry of untimed names (needs the rule decision) |
| 8 | P2 (b) | slot merge with automatic backups: only on explicit demand |

## Not checked

- Nothing was run against a provider, Channels DVR or ESPN.
- The MMA scoreboard shape in coax's `board_games` is inferred from Teamarr's parser, not from a saved payload.
- E2's overtime drop is read from code, not observed live.
- Teamarr's tennis, racing matchers, `team_epg` and `reconciliation._apply_fixes` were not read in depth.
