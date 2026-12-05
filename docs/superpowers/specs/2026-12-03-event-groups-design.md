# Event groups: sports and PPV slots that list only today's events

Status: design, awaiting approval. Date: 2026-12-03.

## Why

Providers carry live sports and PPV on numbered slot channels ("NFL Game Pass 01: Carolina Panthers vs. Tampa
Bay Buccaneers", "LIVE EVENT 03 - 3pm Eibach Gateway Dirt Nationals", "LIVE EVENT 07 - NO EVENT"). Gracenote has
no station for them. Today every slot coax carries is in the lineup M3U all the time, so the Channels DVR channel
list is full of empty and finished slots, and Auto-match can pair a slot with an unrelated Gracenote station
(NFL Game Pass with NFL Network).

The maintainer wants the Channels DVR channel list to show only the event slots that have something today or
something airing now. Finished and empty slots disappear and come back when the provider puts a new event on
them. Recordings are explicitly not a concern: a slot does not need to be listed in advance so a pass can
schedule on it.

## Goals

- A provider group can be marked as an **event group** in the Groups dialog (Providers > Groups), with the time
  zone its names are written in (default Eastern).
- Channels whose main stream comes from an event group:
  - are never matched to a Gracenote station by Auto-match;
  - are XMLTV channels (never a third mapping), whose XMLTV is coax's airing read from the slot name
    (app/guide/events.py) rather than the provider's programs;
  - are in the lineup M3U only while their slot has an event today or one airing now.
- Names with a time of day but no date or zone ("10:30am Snowball Derby Five Flags") are read in an event group,
  as today in the group's zone.
- Team channels ("Arsenal" in Live | EPL Teams) are event channels too: shown only when the team plays today,
  from a schedule looked up in ESPN's public scoreboards, or TheSportsDB with an optional API key.
- Channels DVR follows without a manual Refresh: a slot appears and disappears on its own.

## Non-goals

- Recording support (advance listing for passes, team passes on these slots).
- Creating lineups automatically. The maintainer splits lineups by hand: a main lineup on guide source *Both*
  (Gracenote station when matched, XMLTV otherwise) and an Events lineup for the slots, numbered high.
- Changing anything about channels that are not from an event group. The existing event parsing for untagged
  channels with no guide keeps working exactly as today.
- Detecting the zone automatically.

## Anti-goals (a failure even if it works)

- A regular channel ever hidden.
- A slot that keeps its number while visible, then comes back under a different number.
- Channels DVR needing a manual Refresh to catch up.
- The coax Channels page changing under the user (hiding is an output decision, never an edit to config; the
  only config edit is the guide mode change at the moment the user tags a group, confirmed first).
- A third guide mapping. Every channel is Gracenote or XMLTV.

## Constraints

- Project rules in CLAUDE.md. "No knobs" is overridden here by the maintainer's explicit request for the
  per-group tag and zone; record that in CLAUDE.md section 4 when the feature ships.
- One fix per commit. README must describe the feature and be accurate against the code (the "Names coax does
  not read" list changes).
- Config only through `ConfigStore.update`; validation ignores unknown fields rather than rejecting a save.
- The UI works at phone width (Groups dialog included).

## Approaches considered

1. **Filter the lineup M3U at output time (chosen).** Whether a slot is listed is computed whenever the M3U is
   built, from config plus the catalog name plus the clock. Config never changes. Needs a clock tick so slots
   drop out when an event ends and appear at midnight without a provider refresh.
2. **Switch channels on and off in config.** Uses the existing `enabled` flag. Rejected: coax could not tell a
   channel the user switched off from one it switched off, and the Channels page would change under the user.
3. **A dedicated events lineup built by coax.** Cleaner in Channels DVR, but it still needs approach 1's filter,
   so it is an add-on. The maintainer will get the same result by hand with existing lineups.

How an event channel is identified: by a **group tag** the user sets (chosen), rather than by coax guessing from
the name alone. The name parser stays the judge of *what* is on; the tag says *that this is a slot*.

## Design

### Config

Per provider, a new key next to `groups`:

```json
"event_groups": {
  "NFL Game Pass 🏈":      {"kind": "slots", "zone": "America/New_York"},
  "Live Pay-Per View 🎟":  {"kind": "slots", "zone": "America/New_York"},
  "Live | EPL Teams":      {"kind": "teams", "league": "soccer/eng.1"}
}
```

- Keys are group names exactly as in `groups`. A tag on a group that is not selected is kept but has no effect.
- `kind` is `slots` (the event is in the channel name) or `teams` (the channel name is a team; the event comes
  from a schedule). Default `slots`.
- `zone` (slots) is an IANA name. Default `America/New_York`. An unknown zone falls back to the default with a log
  line rather than rejecting the save.
- `league` (teams) is an ESPN scoreboard path from `ESPN_BOARDS`, or a TheSportsDB league id when a TheSportsDB
  key is set (see Schedule sources). Required for teams; a team group without one is treated as untagged.
- Default for existing configs: `{}` (nothing tagged, behavior unchanged).
- Top level, new: `thesportsdb_key` (string, default ""), typed by the user in Settings, stored in config.json
  (mode 0600 like provider passwords), masked in the UI and in logs, never an environment variable.

### Two kinds of event group

**Slots** (PPV, NFL Game Pass): the slot name says what is on. Everything under "Reading names", "Shown or
hidden" and "Guide" below applies.

**Teams** (Live | EPL Teams, and the provider's NFL, NBA and other team groups): the channel is one team ("Arsenal") and its name never changes. coax looks up
whether that team plays today in the group's league:

- Team name matching reuses `_same_team` (exact words, then initials, then a close spelling), against the
  league's teams. A channel whose name matches no team, or more than one, is shown with no guide (never hidden
  on a guess) and listed once in the log per rebuild.
- Shown: the team has a game today (coax's zone) that has not ended, or one airing now. Hidden otherwise.
- End: the source's end time when it gives one, else start plus the league's game length (`LEAGUES`; soccer
  2 h), else 3 h.
- Guide: the game as the airing (source's league title, matchup, venue, start, team logo), the same airing shape
  and `episode/` identity as slot airings so the home and away team channels carrying one match list it once;
  *No game today* filler otherwise.
- Schedule source down (no answer and no cached copy): every team channel in that league is shown, with no
  guide. Hiding on a failed lookup would empty the channel list on a match day.
- Team groups need no zone: schedule sources give exact times.

### Schedule sources

- **ESPN scoreboards (default, no key).** The existing `Espn` code: `ESPN_SCOREBOARD` for the league path and
  each day needed (today and tomorrow in coax's zone), cached per league per day in `cache/`, read on each guide
  rebuild and refreshed at most hourly. Unofficial and undocumented; the last good copy is used when ESPN does
  not answer.
- **TheSportsDB (optional, with a key).** A Settings field *TheSportsDB API key* (Settings > Guide or the
  existing event channels area; builder's call). With a key set:
  - the league picker for team groups also lists TheSportsDB leagues, for leagues ESPN does not cover;
  - a team group on an ESPN league falls back to TheSportsDB when ESPN does not answer or does not know the team
    (my call: ESPN stays first because it needs no key and is already in use).
  - TheSportsDB calls are cached the same way (per league per day) and stay well under its rate limits.
  Builder: confirm which TheSportsDB API version and endpoints the key tier allows (events by league and day, and
  the league list) before planning; do not assume the premium v2 API.
- No other sources in this design.

### Which channels are event channels

A channel is an event channel when its **main stream** (first enabled stream on a provider that is switched on,
the same ref `events.lineup_events` already uses) is in the provider's catalog under a group tagged in that
provider's `event_groups`. One helper (e.g. `events.event_group(config, ch)` returning the zone or None) is used
by the M3U, the XMLTV and Auto-match, so they never disagree.

### Groups dialog (app/web/pages/providers.js `groupsModal`)

- Each selected group row gets an **Event** control: off, *Slots* or *Teams*. Slots shows a zone select
  (Eastern default, Central, Mountain, Pacific, UK, Central Europe, UTC). Teams shows a league select (ESPN's
  boards by readable name, plus TheSportsDB leagues when a key is set). Unselected groups show no control.
- Save sends `event_groups` with `groups` (same `PUT /api/providers/<id>/groups`; the server stores both).
  `GET` returns each group's tag and zone.
- Phone width: the toggle and zone wrap under the group name.
- Builder's call: exact control styling, reusing existing switch and select components.

### Reading names in an event group (app/guide/events.py)

`parse` gets the group zone as an optional argument. With a zone given:

- A time of day with no date and no zone (`10:30am Snowball Derby`, `8pm UFC BJJ14 Tackett v Wojcik`) is an
  event today, in the group zone, at that time. It no longer needs a Gracenote match to be placed.
- A date and time with no zone (`2026-12-03 13:00`) is read in the group zone.
- A name with its own zone keeps its own zone.
- A `start: ... stop:` window is read for its start, in the group zone; its stop is ignored (it is the provider's
  block length) and the end comes from the league length as for any other event. (My call: the old reason for
  not reading windows was the missing zone, which the group now supplies; without this such slots never hide.)
- A slot name that is not idle and has no time at all (`NFL Game Pass 03: MNF Field Pass with The Pat McAfee
  Show`) becomes kind `"untimed"`: something is on, when is unknown.
- The day for a bare time is the day (group zone) coax **first saw that exact name on that slot**, not the
  clock's today (maintainer's decision). Providers leave a name on a slot after the event; reading it as today
  would show last night's "8pm UFC" all day with a made-up airing tonight. coax keeps a small first-seen record
  per slot (stream id, name, date) in `cache/`, updated on each catalog refresh; a name that changes gets a new
  date, a name that stays keeps its old one. So a stale name hides after midnight whether or not the provider
  or coax has refreshed, and a real new event appears at the refresh that brings its name.

Without a zone (untagged channels), parsing is unchanged.

### Shown or hidden (app/guide/output.py `m3u`)

For an event channel, at the moment the M3U is built:

| Slot name reads | In the M3U |
| --- | --- |
| idle (NO EVENT, TBD, empty, sentinel date) | no |
| an event whose end is in the past | no |
| an event starting today (coax's own zone, Settings > time zone), or one airing now | yes |
| an event on a later day | no |
| untimed (not idle, no time) | yes |
| a name the parser rejects entirely | yes (the tag says it is a slot and it does not say NO EVENT) |
| no catalog name (stream gone) | no |

End = start + the league's game length from `LEAGUES`, else `GENERIC_HOURS` (3 h). A Gracenote or ESPN match
supplies its own end when it has one. An event that runs past midnight stays until its end.

**Numbers stay stable.** In a lineup with a start number, today's numbering counts only listed channels
(`position`), so hiding a slot would renumber every slot after it. Hidden event channels must still take their
position: a slot keeps the same number whether its neighbors are shown or not.

Non-event channels are never affected by any of this.

### Guide for event channels (app/guide/xmltv.py, events.py)

- An event channel's guide is coax's airing from its name (Gracenote and ESPN matching as today), even when the
  provider's XMLTV has programs for its tvg-id: those programs are not written for event channels.
- Untimed slots get one block titled with the slot's event text from the rebuild hour for 3 h, then
  *No event scheduled*, so the guide cell is never empty. Builder's call: exact filler.
- The XMLTV includes every event channel whether or not it is listed right now, so a slot that becomes visible at
  midnight already has its guide.
- Rebuilding without downloading (my call): when the sync tick finds an event fingerprint change, the XMLTV is
  rebuilt from each lineup's existing XMLTV file in `cache/`: the event channels' elements are replaced with
  fresh event entries and everything else is kept as is, with no provider download and no Channels DVR guide
  read beyond the existing per-rebuild lookups. (Provider XMLTV downloads are not kept on disk, so the lineup
  file is the cache.) Full downloads stay on their existing schedule. A lineup with no file yet waits for the
  next scheduled refresh.
- Lineups on guide source *Gracenote* only (my call): the show/hide filter applies there too, but they take no
  XMLTV, so event channels in them have no guide. The README advises putting the Events lineup on *Both* or
  *XMLTV*.

### Channel name in the M3U

Maintainer's decision: a slot channel's M3U name is the slot label and number (`NFL Game Pass 01`,
`LIVE EVENT 03`) from the parsed name, so the channel list does not freeze yesterday's matchup in the name; the
event itself is in the guide. Falls back to the coax channel name when the label cannot be read. Team channels
keep their coax channel name (`Arsenal`).

### Auto-match and backups

- Auto-match makes no Gracenote suggestions for event channels and reports them as "event channel" rather than
  unmatched (they must not count toward the Unmatched guide filter).
- Backup suggestions: none for event channels. A slot's content changes daily, so a name match to another slot is
  coincidence. (Builder's call to confirm against `backups.suggest`; the rule is "no automatic backups for
  event channels", hand-added backups stay.)
- **Two mappings only, Gracenote or XMLTV (maintainer's rule).** An event channel is an XMLTV channel; there is no
  third "event" guide mode. Its guide mode is `xmltv`, and the XMLTV coax writes for it is the airing read from
  its name instead of the provider's programs. Concretely:
  - Saving a group as an event group sets every channel whose main stream is in it to guide mode `xmltv` and
    drops any Gracenote station (the same one-source rule as `config.one_guide`), through `ConfigStore.update`.
    The save confirms first with the count of channels that lose a station. Untagging changes no channel.
  - A new channel added from an event group starts as `xmltv` (not the usual Gracenote default with a tvg-id hint).
  - The Channels page shows these channels as XMLTV, with "event" as the source note, never as a third mapping.

### Keeping Channels DVR in step (app/channels_dvr.py `Syncer`)

- A provider refresh already triggers a sync that compares the M3U text and the event fingerprint.
- New: a clock tick in the Syncer, every 5 minutes, recomputes each added lineup's M3U and pushes it when the
  text changed. This covers events ending and midnight without scheduling exact timers. A slot disappears at
  most 5 minutes after its end.
- When the set of listed channels changes, the guide is downloaded too (existing rule for "enabled channels
  changed").
- The tick must be cheap: it reads cached catalogs only, never the provider or Channels DVR.

### Provider refresh

How quickly a slot gets its new event depends on the provider's *Refresh every (hours)* (24 by default). The
Groups dialog shows a hint under an event toggle when the provider refreshes less often than every 4 hours,
suggesting a shorter interval. No automatic change to the interval.

## Testing

Per CLAUDE.md, proportionate:

- events.py: bare time in a zone, date without zone, own zone kept, untimed, idle, past, later day, past
  midnight, untagged channel unchanged (existing tests pass untouched).
- output.py: shown/hidden table, stable numbering with hidden neighbors, non-event channels never hidden.
- xmltv.py: provider programs dropped for event channels, hidden event channels still in the XMLTV.
- Syncer: the tick pushes when a slot's end passes and not otherwise (frozen `events.clock`).
- Auto-match: no Gracenote suggestion and no backups for event channels.
- UI: Groups dialog rendered at phone and desktop width against a real server with scratch data (AGENTS.md
  "Layout checks"); jsdom check that save sends `event_groups`.
- Live: one look at the Events lineup in Channels DVR on the production server after a deploy the maintainer
  approves, against the real TPS PPV and NFL Game Pass groups.

## Docs

- README: Event channels section gets "Event groups" (the tag, the zone, shown and hidden rules, the lineup
  split advice); "Names coax does not read" notes the event group exception.
- AGENTS.md: Event channels and Channels DVR integration sections.
- CLAUDE.md section 4: the per-group tag and zone as a deliberate exception to "no knobs".

## Build order

Two stages, each shippable and checked on its own: (1) slot groups end to end (config, parser, M3U filter,
XMLTV, sync tick, Auto-match, UI, docs); (2) team groups and schedule sources (ESPN first, then the optional
TheSportsDB key).

## Left to the builder

Control styling in the dialog, helper names, the untimed filler text, the exact tick mechanism inside the Syncer,
commit split (one change per commit: config, parser, output, xmltv, sync tick, auto-match, UI, docs).
