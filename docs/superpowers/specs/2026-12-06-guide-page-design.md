# Guide page: design

Status: draft for approval. "Decided" means the maintainer said it. "Proposed" is a call made while writing this, open to change.

## Why

Answer "where is this playing?" in one place, across every provider and Channels DVR, and act on the answer. Today
coax downloads each provider's whole XMLTV guide and keeps only the programs of channels already set to XMLTV. The
Channels DVR guide covers only what is already in Channels DVR.

## Goals

- **Decided:** one Guide page with guide data from all providers, and from the enabled channels of Channels DVR
  (every source there, Gracenote data included).
- **Decided:** search, filter, and a grid, modeled on the Channels DVR web guide.
- **Decided:** a stream found here that is not in coax yet can be added from the result.

## Non-goals (proposed)

- Recording, reminders, or playing video from this page.
- Editing guide data, or sending guides of streams that were not added to Channels DVR.
- Changing what the lineup M3U and XMLTV files contain, other than through a channel the user adds here.

It fails if it opens provider streams or extra provider connections, slows or breaks the existing guide refresh, or
shows a guessed schedule as if it were certain.

## Approaches

1. **Search first:** a list of airings, each with every place to watch it. Simplest, good on a phone, no browsing.
2. **Search plus grid (picked):** the same list plus a channel by time grid. More UI work. Picked because the maintainer likes
   how Channels DVR does it.
3. **Small and in memory:** picked groups and 48 hours only, no index. Misses later airings, and its memory use grows
   with each provider.

1 and 2 need a searchable index on disk. The maintainer was told that picking either one accepts SQLite here. The "No database"
decision in CLAUDE.md is about On demand and still holds there.

## The page

A new **Guide** entry in the sidebar, after Channels. `#/guide` currently redirects to Channels (`app.js`); that
redirect goes away.

```
Guide                                         [<] [Today] [3:00 PM] [>]
[ search            x ] [Source: All] [Collection] [Favorites] [HD] [clear]
[ Grid | Airings (12) ]   [ ] Include groups I haven't picked
----------------------------------------------------------------------
Today            | 3:00 PM       | 3:30 PM       | 4:00 PM
206 CBS          | NFL Football: Ravens at Bills          coax
5.1 WJZ          | NFL Football: Ravens at Bills          HDHomeRun
CBS Baltimore    | NFL Football  (matched by name)        Provider B  [+]
```

- **Grid** (decided): logo, number and time columns, a line at the current time, day and time controls, like Channels
  DVR. Rows load as you scroll. The channel column and time row stay in view.
- **Row order** (proposed): the user's channels by number, then provider streams by provider, group and name.
- **Search** (proposed): one box, ignoring case and accents. Every word must match. In the grid it keeps rows whose
  channel name or number matches, or that have a matching program in the visible hours. **Airings** lists every current
  and upcoming match at any time, soonest first. Its count shows beside the grid, so a match next Sunday is not missed.
- **Airings** (proposed): one entry per airing, with every place to watch underneath: *On your channels*,
  *In Channels DVR*, *Available from providers*. Two airings are one entry only when they start within 5 minutes of each
  other (a repeat or a West feed is its own entry) and one of these holds: the same Gracenote program id; the same title
  and the same episode title or matchup; or the same title on the same channel by the matched station rules below.
  Otherwise they stay apart, so two regional games both titled "NFL Football" never merge. Event airings are compared by
  their listed start, not the 15 minutes earlier that coax writes to the guide (`START_PAD`).
- **Source** (decided: modeled on the Channels DVR filter): All sources, then Channels DVR's sources and coax's
  providers under separate headings, because one service can be in both.
- **Collection, Favorites, HD** (proposed): Channels DVR's own values, so the first two keep only Channels DVR rows.
  HD also keeps provider streams whose name says HD or better. A filter the DVR does not supply data for is left out.
- **Groups** (proposed): provider rows come from picked groups. The checkbox adds the rest. Off by default, so adult and
  foreign groups stay out.
- **Phone** (proposed): at 900 px or less the grid becomes a list of channels with what is on now and next at the chosen
  time. Airings works the same at every width.

Clicking a program opens its details (title, episode, time, description, picture) and the places to watch it.

## Where programs come from

| Row | Programs, first that has any |
| --- | --- |
| Channels DVR channel | its Channels DVR guide, then a matched station |
| coax channel in Channels DVR | its Channels DVR guide, then its own guide as in the next row, then a matched station; shown once, as the coax channel |
| coax channel not in Channels DVR | its station if a DVR channel has it, its XMLTV id, then its event entries |
| Provider stream | its provider's XMLTV by tvg-id, then event names, then a matched station |

- **Enabled only** (decided): channels hidden or turned off in Channels DVR are left out.
- **No doubles** (proposed): coax's own sources are recognized by `channels_dvr.device_id`. With All sources, a stream
  already on an enabled coax channel is not a row of its own. With its provider selected it is, tagged with the channel.
- **Event groups** (proposed): a channel or stream in a tagged event group uses event entries only, never the provider's
  programs, the same as the guide coax sends to Channels DVR.
- **Turned off** (proposed): a coax channel hidden in Channels DVR, or only in lineups switched off, is left out, and
  its streams do not come back as rows of their own under All sources. A stream whose only coax channel is disabled
  stays a provider row, tagged "Added, turned off", with **Turn on** in place of Add channel, so no duplicate is made.
- **Filler** (proposed): some guides carry no real programs, only the channel's name and an hour ("US: FOX Sports 1 FHD
  @ 11PM", seen in the maintainer's screenshot). A program whose title, without a time and quality words, is the channel's own
  name counts as no program: not searchable, and the row may use a matched station instead. With an episode name it is a
  program, as on a channel with a single show, unless that is also the channel's name or only a time.
- **Matched station** (proposed): looked up only for rows without programs of their own. The same Gracenote station
  id, else exactly one station with the same call sign or the same name by the rules of `app/backups.py` (East and
  West kept apart, and here also alternate feeds and "Live" channels). Stricter than backup suggestions, which ignore
  country prefixes:
  - never a similar name, and never the same guide id alone;
  - a stream whose name or group is marked with a country outside the Auto-match regions matches nothing;
  - a broadcast network's bare name (CBS, FOX, NBC) matches nothing, because its stations differ by city. Those need a
    call sign.

  Matches by name or call sign are labeled "matched by name" everywhere they show.
- **No programs at all:** the row stays, findable by name, and says "No guide".
- Providers switched off are not shown.

## Adding from a result

Both use what exists today, and the normal sync sends the change to Channels DVR.

- **Add channel** (decided) opens a small dialog: name, lineup (the default one preselected) and the guide the channel
  will get. Proposed: the guide preselected is the one that supplied the programs on the page: the XMLTV id, or the matched
  Gracenote station. With neither it is the usual default, and a stream in an event group keeps its event guide. The user sees it and presses Add, so nothing is approved
  silently. A channel still has one guide source. If the chosen lineup does not use that source, the dialog says so.
- **Add as backup** (proposed in the conversation, not objected to) opens a channel picker with likely matches first,
  and appends the stream at the end. It never switches what is playing.
- A stream from a group that is not picked can be added. The group stays unpicked.
- After either action the row updates in place, without losing search, filters or scroll position.

## Index and refresh

- **Files** (proposed): one SQLite file per source in `/data/cache`, written as a new temp file and renamed over the old
  one. A failed source keeps its last copy and never affects another. No WAL: appdata can be on a network or FUSE file
  system. The files can be rebuilt, so they stay out of backups, and `cleanup.py` removes those of deleted sources.
- **Kept:** programs from 3 hours ago to as far ahead as the source supplies, at most 14 days.
- **Providers:** filled during the existing XMLTV refresh from the same download. No new provider request. Adding a
  channel can trigger a full refresh seconds later, so a provider whose index is under 4 hours old is not indexed again.
  All ids in the file are indexed, so picking a group later needs no new download. An index error is logged and never stops or
  changes a lineup's guide.
- **Channels DVR:** read in the background every 4 hours on its own timer, never per search, page view, added channel or guide
  refresh. One device and one day at a time, which keeps memory low. The rule in AGENTS.md against
  `/devices/ANY/guide` (12 to 45 MB) stands. A read that fails, or gives no program at all for the enabled channels, keeps the last copy
  and is tried again after 15 minutes.
- **Age:** the page shows when each source was last read, and which one failed. Without a Channels DVR URL or with the
  DVR down, it works with what it has and says so.

## Constraints

- Never open a stream, probe a feed or take a provider line from this page.
- Low-power hosts: stream the parsing, keep memory bounded. Search and scrolling are answered from the index, paged.
  Target: under a second on a catalog of about 56,000 streams. Not measured yet.
- No new settings. Times use coax's time zone.
- Credentials never reach the index, the logs or the page (stream URLs are not stored in it).
- Vanilla JS, no build step, no new dependency.

## What Channels DVR answers

Read on a live server with GET requests only.

- **`/devices`** lists every source with its channels: `ID` (an HDHomeRun channel has none, and its `GuideNumber` is its
  id), `GuideNumber`, `GuideName`, `Station`, `Logo`, `HD`. A channel is enabled when it is not `Hidden`, its `Enabled`
  is not 0, and its device is not `Disabled`. An HDHomeRun also has `DeviceAuth`, a secret that is never stored or logged.
  How a favorite is marked was not seen: a `Favorite` field is read if there is one, else favorites are not known.
- **`/devices/<device id>/guide?time=<epoch>&duration=<seconds>`** honors both values. A day of one device was 0.3
  to 1.3 MB and took under 0.1 s, with programs 14 days ahead. It is read one device and one day at a time.
  Devices that are disabled or have no enabled channel are not asked. `/devices/ANY/guide` is never read.
- **A guide row** has a `Channel` (`ChannelID` is the id above, and `CallSign` is only found here) and `Airings`, which
  can be null. Rows without a `ChannelID`, or of a channel that is not enabled, are skipped. An airing that crosses from
  one day to the next is in both answers and is stored once.
- **An airing's `Source`** is `tms` (Gracenote), `xmltv:<name>` or `placeholder`. Placeholders are made-up hours and are
  dropped. The filler rule applies to everything else that is not `tms`.
- **`ProgramID`** names one episode, game or movie only for `tms` ids that start with `EP` or `MV`, so only those are
  kept. `SH` ids are shared by different programs, such as "Paid Programming" on two stations.
- **`/dvr/collections/channels`**: `items` are channel ids in the same form for every kind of source. A collection made
  only of rules has no items and gives no members here.
- SQLite in coax's image has FTS5.

## Tests

- Unit tests with small fixtures: indexing, a failed source keeping its copy, filler, matching (East and West, two
  candidates, other countries, bare network names), merging airings, doubles, turned off channels, event groups, and lineup XMLTV output unchanged.
- The page in Node against a fake fetch, then rendered at phone and desktop size with a real server and scratch data.
- One timing and memory run with a generated catalog and guide of realistic size.

## Left to the builder

Table layout, API shapes, how rows are loaded while scrolling, exact styling within coax's look, and module names.
README and AGENTS.md are updated with the feature. Work starts on a new branch from `main`.
