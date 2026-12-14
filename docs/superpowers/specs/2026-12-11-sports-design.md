# Sports: every game, everywhere, a channel for each one you follow

Status: design, not built. Written Dec 11, 2026 from a brainstorm with the maintainer.

## Goal

coax indexes every sports game it can find in the world. A **Sports** page shows them by sport, league and team.
The user follows a league, a cup, a club or a team. For every followed game, coax creates a **game channel**:
a synthetic channel that exists only for that game. It appears 24 hours before the start and is gone at the
first refresh after the game ends. It plays the game from the best source coax has, FastChannels first, then
HDHomeRun, then IPTV. The user never needs to know which channel or provider carries the game. A followed game
with no source is shown as such on the Sports page and gets no channel.

coax only makes guide listings. It never schedules recordings. A Channels DVR pass that matches a listing
records it the normal way (to be verified, see "Recording").

## What this replaces

These settled decisions change. Each needs the maintainer's go, recorded in CLAUDE.md section 4 when it ships.

- **"A game is listed once, on the kind Settings picks" (Dec 8).** Replaced. A followed game always gets its own
  game channel, even when a team channel or a national channel in the lineup carries it. Settings > Sports
  schedules > *Games on team and event channels* goes away.
- **Event slot groups and team groups decide what is listed.** No longer. Slot channels and team channels leave
  the playlists (D1). They stay in config and stay sources for game channels.
- **No knobs.** Follows are a deliberate exception, asked for by the maintainer, like event-group tags.
- **Backups come only from selected groups.** Not for game channels: they draw from every group of every
  provider switched on (D2), because they must find streams the user never added (Peacock and Paramount+ event
  rows, IPTV country channels). The guard against wrong matches (the Polish Comedy Central lesson) is the match
  itself: a stream counts only when both teams and the start time agree. Auto-match keeps its rule.

## The Sports page

A top-level page, beside Channels and Guide. It looks like the approved mockup,
[2026-12-11-sports-page-mockup.png](2026-12-11-sports-page-mockup.png), with one change: the search box spans the
top of the page, above the tabs. The mockup is the Schedule view, which is the default view. One page, two
views (Schedule and Browse), one shared sports list on the left,
and a short help line at the top saying what the two controls do.

**Sports** have fixed labels:

- *American Football*: NFL, NCAA, CFL, UFL.
- *Unamerican Football*: what everyone outside the US calls football. "Soccer" is never a sport title.
- Basketball, Hockey, Baseball, Cricket, Rugby League, Rugby Union, Australian Rules, Tennis, Golf, Motorsport,
  Combat, Cycling, Darts, Snooker, Handball, Volleyball, Kabaddi, Lacrosse, Field Hockey, Water Polo, Netball,
  Gaelic Games, Athletics, Badminton, Table Tennis, Winter Sports, Equestrian, Gymnastics, Shooting, Climbing,
  Water Sports, Weightlifting, Extreme Sports, Esports, Multi-sport (Olympics, Commonwealth Games).
- Every sport a source carries has a label (Dec 12, 2026): ESPN's 17 sports, TheSportsDB's 37 but Gambling
  (Skiing, Skating and Wintersports are Winter Sports), and JustWatch's 13 sport types (its three esports types are
  Esports).

**Two controls, named for what they do:**

- **Pin** (sports only). Keeps a sport at the top of the sports list, under *Pinned sports*. It changes this page
  only and never adds anything to the guide. The page opens on today with the pinned sports.
- **Add to guide** (a switch on a league, cup, club or team; never on a sport). Gives each of its games its own
  channel in Channels DVR from 24 hours before the start until it ends. The switch reads *Add to guide* when off
  and *In guide* when on.
  - A league or cup: every game of it.
  - A club or team: every game it plays in any competition. Wrexham's league games, FA Cup, EFL Cup and friendlies
    all come from one switch, cups added later included.
  - Switching it off removes those game channels at the next refresh.

Pins and guide choices are saved on the server, in coax's config, so every device sees the same page.

**Search (top of the page, full width).** Finds teams and leagues across every sport; each result has its *Add to
guide* switch. Picking a team opens its schedule; picking a league opens Browse at it.

**Sports list (left).** *Pinned sports*, then *All sports*, each with the selected day's game count and a pin
button. At phone width it becomes a row of chips.

**Schedule view (like livesportsontv.com).**
- A day strip: today and the next 13 days (14 days in all), scrolling. A game in progress shows *LIVE*.
- The selected sport's games of that day, grouped by league, in start order: leagues in the guide first, then the
  rest. Each league header shows its country (and *cup*) and carries its *Add to guide* switch.
- Each game: local start time, the teams, the networks carrying it, and a badge per provider that has it
  (FastChannels, HDHomeRun, your IPTV providers, or a highlighted *No source*). Games without a source
  are shown, never hidden. Hovering or tapping the badges lists the ranked sources and why each matched.
- A game in the guide says so under the teams: *Channel 6003 from Fri 15:00*, or in red *In guide when a source is
  found*, or *Over the 50 limit*.
- Tapping a team opens its own schedule across every competition, with its *Add to guide* switch.

**Every game opens.** Clicking any game opens its panel:
- **Live now, with a source:** a *Watch* button opens coax's watch page (`#/watch/<row>?provider=&stream_id=`) on
  the game's best stream (HD before 4K), under the usual line rules (a TV or a recording wins the line).
- **Not started:** a *Record* button. It puts that one game in the guide (a guide entry of kind *game*, counted in
  the 50 cap like any other) and asks coax to record it. coax holds the request; when the game channel is in
  Channels DVR's guide (from 24 hours before the start, after the playlist and guide sync), coax schedules the
  recording in Channels DVR on that channel, and retries until Channels DVR has it. The panel and the game row show
  where it stands: *Record requested*, *Recording scheduled*, or in red *Could not schedule* with the reason.
  Cancelling removes the request (and the Channels DVR recording, if coax made one).
- **Ended, or no source:** the panel says so; *Record* still works for a game with no source yet (it is scheduled
  once a source is found, if before the start).

coax schedules a recording only when the user presses *Record*; *Add to guide* never records (a Channels DVR pass
may).

**Browse view.** It keeps phase 1's tree look (rows that open in place, crests, weekly counts), with the
*Add to guide* switches added. Sport, then country (*International* first: UEFA Champions League, FIFA World Cup, the Ashes),
then league or cup (marked *league* or *cup*), then club or team, each with its *Add to guide* switch and its game
count in the next 14 days. Sport rows only offer *Pin*.

**The counter.** At the top right of both views: *12 of 50 game channels in the next 24 h*.

**The 50 cap.** At most 50 game channels at any one time (under way or starting in the next 24 hours). A switch
that would take the known schedule over 50 at any moment is refused with the reason, shown next to the switch: Channels DVR lists only the first 750
channels of a source and takes time to sync each change, and a playlist of hundreds of short-lived channels makes
the guide slow and unusable. The message names the fullest moment's 24 hours and the count (for example "Saturday 12:00 to Sunday
12:00 would have 63 game channels").

## Game channels

**Lifetime.** A followed game gets a game channel when its start is 24 hours away or less. It stays until the
first refresh after its expected end. The expected end is the start plus a per-sport length (football 2 h,
American football 3.5 h, cricket by format, tennis and golf as day blocks), plus the existing `OVERTIME` (1 h).
A game ESPN marks final ends at the next refresh after that, never sooner than the expected end minus the
overtime (a viewer can still be watching the post-game).

**Numbers.** Game channels are numbered from 6000 in every lineup (D5). The range 6000 to 6299 is reserved, not
listed: a number is in the playlist only while a game holds it. No followed game in the window means no game
channel at all. Each number has a fixed channel id (`coax-game-<n>`) and a fixed tvg-id. A game takes the lowest
free number when it enters its window and holds it to the end. The 50 cap keeps it far from running out. The pool
never moves, so no renumber and no whole-guide refresh is ever needed for game channels: Channels DVR files guide
programs by channel number (Dec 9), and with fixed numbers each number's programs stay right.

**Name and guide entry.**
- Channel name: the matchup and league, short ("Wrexham v Bolton", logo of the league or home team).
- Guide program: title, subtitle, description, image and category chosen so a Channels DVR pass can match it.
  The exact form follows from the recording check below. Working draft: title is the league
  ("EFL Championship"), subtitle the matchup, categories "Sports event" and the sport, the two team names in the
  description.
- Before the start, the channel shows the game as upcoming; it plays nothing worth watching until there is a
  live source.

**Which lineup.** Game channels go into every lineup that is switched on and lists XMLTV (D3). Gracenote-only
lineups cannot carry custom programs and get none.

**Never in config.** Game channels are built from the sports index and the follows on every read, like borrowed
streams today. They are not written to `config["channels"]`.

## Schedule sources

Every source sits behind one interface, like `espn_games` and `sportsdb_games` in `app/guide/schedule.py`: a
list of games for a league and a day, each with an id, league, start, teams, home logo, and broadcasters by
country. Each source fails soft on its own (`FAIL_SECONDS`). An empty answer never replaces a good one.

1. **ESPN** (free, in use). US leagues, about 200 football competitions, rugby, cricket, F1, tennis, golf.
   Broadcasters are US network short names (`Fox`, `CBS`, `Peacock`, `Paramount+`, `ESPN+`).
2. **TheSportsDB** (in use as an optional second source with the user's own key; the maintainer's key is premium
   since Dec 12, 2026). Premium (https://www.thesportsdb.com/documentation, /pricing): 100 requests a minute (free
   30), v1 with larger lists, and v2 (header `X-API-KEY`). Measured Dec 12: `eventsday.php?d=` answers every game of
   the day in every sport (1229 on Saturday Dec 12, 1212 on Dec 13; cap 1500, free 3), so leagues ESPN does not
   cover need no per-league schedule request; `eventstv.php?d=` answers the day's TV listings (99 rows on Dec 12;
   cap 1500) where v2 `filter/tv/day` stops at 100. Broadcasters are channel names per country ("DAZN Spain",
   "J Sports 2" in Japan). This is the main path to IPTV country channels for Australia, India and Europe. With a
   free key coax uses its few schedule rows only. The request gate spaces a premium key 0.7 s apart (free 2.1 s).
3. **JustWatch Sports** (new). sports.justwatch.com per country (`/us`, `/es`, `/au`, `/in`, `/gb`, `/de` ...),
   sport, league and team. Its pages run on `apis.justwatch.com/graphql` (`SportEvent` objects with `startAt`,
   `offers`, `packageId`, `technicalName`, `clearName`). Broadcasters are packages per country (Peacock, Kayo,
   JioHotstar, DAZN, Movistar Plus+). robots.txt allows everything. It is an unofficial API: its terms may not
   allow this use, and its schema can change without notice. Brought in whole: every country, sport and league
   it lists. Its per-country packages add the streaming services
   (Kayo, JioHotstar, DAZN) that TheSportsDB's channel listings may not name.
4. **Later, only if gaps remain:** livesoccertv.com (football, every country's channels), wheresthematch.com
   (UK, all sports), futbolenlatv.es (Spain, all sports). Scraping is fragile and their terms may forbid it.

**Storage.** One SQLite file, `/data/cache/sports.db`, like the guide index: it can always be rebuilt and is in
no backup. Follows are the only user data and live in `config.json`.

**Refresh.** The next 7 days, on the existing schedule refresh (`REFRESH_SECONDS`), spread over the hour so a
low-power host never fetches every source at once. JustWatch is read per country and sport, not per game.

## One identity per game and team

The same match appears in several sources under different names ("FC Wrexham" on JustWatch, "Wrexham" on ESPN).

- **Teams:** a canonical team record with every source's id and name, matched on name (with the existing
  `_same_team` rules), sport and country. A follow is saved against the canonical team, so it survives a source
  renaming a team or going away (lesson 50).
- **Games:** two sources' games are one game when they share both teams and start within `CLOCK_NEAR`
  (30 min), using `_same_game`. The merged game keeps every source's broadcasters.
- **Leagues and cups:** canonical records the same way; ESPN's soccer team ids are already global across
  competitions, which makes team follows across cups straightforward for football.

## From a game to a stream

The step that makes game channels play. The 5-day check on Dec 11 showed guide matching alone is not enough:
it found 1 of 14 NFL games on FastChannels, though FastChannels carries the network for all 14, because many
FastChannels networks have no guide data (Fubo's CBS row: 0 programs).

**Candidates, all of them, then ranked:**

1. **Broadcaster to stream.** A mapping from each source's broadcaster vocabulary to streams in the provider
   catalogs:
   - ESPN network short names and TheSportsDB channel names map to Gracenote stations by call sign and name
     (the existing `gracenote.py` and Auto-match rules), then to every stream of that station on every provider;
   - streaming packages (Peacock, Paramount+, Kayo) map to the provider groups that carry them
     (FastChannels' Peacock and Paramount+ groups), where the game is found by name;
   - country matters: "Fox Footy" is an Australian channel; a US "Fox" is not it.
2. **Event rows and slots by name.** FastChannels event rows ("Arsenal v. Bournemouth", "Serie A - Lazio vs.
   AS Roma") and IPTV event slots, matched with the existing slot-name parsing (`events.parse`) and `_same_game`.
3. **Guide programs.** Any stream whose guide shows the two teams within the window, through the guide index.
4. **Games without two sides** (a card, a race, a tournament; Dec 12, 2026): an event row or guide program whose
   event text has every word of the game's event name (its title up to the first ":" or " - ", "UFC 335" of
   "UFC 335: Oliveira vs. Lopes", when that is two words or more) and whose time falls within the game, from 30
   minutes before its start to its end (a fight card 7 hours; a countdown or weigh-in show is never the card).
   Untimed games and one-word names match nothing; two-team games keep rules 2 and 3 only.

**Order:** provider priority (the Providers page order; the maintainer's is FastChannels, HDHomeRun, IPTV),
then a channel of the game's network before an event slot, then the user's audio language (Spanish and English
feeds of the same match).

**At tune time:** the hub plays the first candidate whose provider has a free line and fails over down the list
like any channel, with Smart Standby blocks respected. A game channel and a lineup channel playing the same
stream use two lines (the ah4c model, no fan-out).

**No source:** a followed game with no candidate at its start minus 24 hours is shown highlighted on the Sports
page and gets no channel. It is checked again on every refresh, and gets its channel as soon as a source shows up
(an event slot often names its game only hours ahead).

## Where game channels plug in

Every reader of a channel list, and what it does with game channels:

| Reader | Game channels |
| --- | --- |
| `output.m3u`, lineup XMLTV | Listed, with the fixed pool numbers and tvg-ids |
| `hdhr.py` (HDHomeRun for Plex) | Listed |
| `xcapi.py` (Xtream Codes output) | Listed |
| DVR sync | Pushes the playlist when a game channel comes or goes |
| `dvr_collections` | Left out (they come and go) |
| Hub `tune`, `_candidates`, `_rank`, failover | Candidates from "From a game to a stream" instead of `ch["streams"]` |
| Hub `check_lent`, `_stream_no`, Status card | A game channel shows its game, its source, and a count of candidates |
| Smart Standby | Blocks apply to the streams, as for any channel; no promotion (nothing to reorder) |
| Channels page, Auto-match | Left out |
| Guide page (`browse`) | Listed under a *Games* filter |

## Followed game overflow

The schedule can change after a follow (a cup tie drawn, a rescheduled match), so the count at some moment can go over 50 even
though the follow was allowed. Then the games that came in last lose: a game holds its number once it has one,
and among games without one, a team follow beats a league or cup follow, then earlier start, then provider
priority. Games left out are shown on the Sports page as *Over the 50 limit*, and a bell notification says which.

## Recording

Not verified. Whether a Channels DVR pass on a team or a league catches game channel listings depends on how
Channels DVR matches custom XMLTV programs (title, series id, team metadata from Gracenote). Before the feature is
promised:

1. Read the Channels DVR docs and forum on custom XMLTV passes and sports.
2. One live test on the maintainer's go (it touches the DVR): a pass on a test listing, then a second game of
   the same team.
3. If team passes need Gracenote, test whether a Gracenote program id on the XMLTV program (coax already pairs
   Gracenote airings with ESPN games, `AIRING_NEAR`) makes Channels DVR treat it as the real airing.

### Record (built Dec 12, phase 4)

- **One game in the guide.** *Record* always adds a guide entry of kind `game` (`config.sports.guide`,
  `app.sports.guide.picks`), even beside a league or team follow, so taking that follow out keeps the channel the
  recording is on (the pool would give the number to another game): chosen like any follow, "by" `game`, counted in the 50 cap
  and refused with the 409 like a switch, ranked after team and league follows in an overflow, followed under a
  better source's key (`index.renamed`). A motorsport session a league is not followed for still records.
- **Held requests** live in `<data>/sports-record.json` (never config): per game key `state` (`held`,
  `scheduled`, `failed`), `start`, `end`, `added` (Record made the guide entry), `job_id` (the Channels DVR job
  coax made; empty for one the DVR already had, which coax never deletes) and `error`. Dropped after the game's
  end, with the guide entry Record added (the DVR syncer's passes and the hourly sports pass).
- **Scheduling** (`channels_dvr.schedule`, run by `Syncer._record` after every pass, the tick included, and after
  the new game channels' one-minute guide check): the program starting at the game's (part's) start on
  `coax-game-<n>` in the lineup's `GET /devices/M3U-<source>/guide`; a job already there for that time and channel
  (`GET /dvr/jobs`) is kept; else `POST /dvr/jobs/new` with `{Name: airing.Title, Time: airing.Time - padding.start,
  Duration: airing.Duration + padding.start + padding.end, Channels: [the DVR's channel number], Airing: the guide's
  airing}`, padding from `GET /dvr`. That is the body Channels DVR's own web UI sends for one airing (read from its
  admin bundle, `airing-*.js` and `PassEditor-*.js`, Dec 12). A failure is stored on the request, logged once per
  reason, and tried again at the next pass.
- **Cancel** deletes the job coax made (`DELETE /dvr/jobs/<id>`, a 404 counting as done, as the web UI does), then
  the request and the guide entry Record added. Channels DVR out of reach: 502, the request stays.
- **API.** `POST /api/sports/record {key, on}`; every game payload carries `record`: `null` or
  `{state, error}`.
- **Not yet checked live:** the POST and DELETE have not been sent to a real Channels DVR (a write; it waits for
  the maintainer's go). Whether a Channels DVR pass on a team or league catches game channel listings is still the
  open check above.

## Phases

Each phase ships and is tested offline on its own.

1. **Index and read-only Sports page.** Sources behind one interface (ESPN, TheSportsDB, JustWatch), `sports.db`, canonical teams and games, the tree, source badges with *No source* highlighted. No
   follows, no channels. Tested against recorded source answers (fixtures), and a dry run against the
   production catalogs over the API.
2. **Schedule and Browse views, Pin and Add to guide, the cap.** The page above, as in the approved mockup,
   replaces phase 1's tree page; pins and guide choices saved in config; the index widened to 14 days; game
   sources never default to 4K (HD or lower first); the 50 cap check and its message; overflow ranking.
   Every game opens a panel; *Watch* for a live game with a source. Still no channels.
3. **Game channels.** The pool, the outputs, the hub's candidate list, DVR sync, Status. Offline end to end:
   real hub, real engine, local feeds standing in for a FastChannels event row and an IPTV country channel.
4. **Recording check** (above), then the guide entry's final form, then the *Record* button: held requests,
   scheduling in Channels DVR once the game channel is in its guide, status on the row, cancel. The Channels DVR
   call that schedules one airing is checked against its API first (a live test on the maintainer's go).
5. **More sources** if the Sports page still shows many *No source* games: livesoccertv, wheresthematch,
   futbolenlatv.

## From Sportarr (reviewed Dec 11, 2026)

[Sportarr](https://github.com/Sportarr/Sportarr) is a Sonarr-style downloader and IPTV DVR for sports. It is
GPL-3.0: coax takes ideas only, never its code, regexes, word lists or team tables. It reads TheSportsDB only
through its own hosted service (sportarr.net), which coax does not use. Phase 1 as built already matches it on
canonical teams with source ids (`alias`), structured broadcast rows with a country, proof ranked before guesses,
replay words and other squads. What is left, by phase:

**Phase 2 (Schedule and Browse, Add to guide, the cap)**
- **Session filter on motorsport follows (D6).** An F1 league with every practice session is about 6 game
  channels a weekend. A motorsport league follow has a session filter (practice, sprint, qualifying, race; all on
  by default), and the 50 cap counts only the sessions picked. A fight card is one game channel; its parts
  (early prelims, prelims, main card) stay separate programs on that channel (Dec 9 rule).
- **Team follows need no discovery step.** Sportarr finds a team's leagues once and misses new cups. coax matches
  games by the team's source ids under its canonical key, so a new cup tie follows with no extra step. Teamless
  sports (motorsport, golf, tennis, combat, cycling, darts) have only league follows.
- **TV listings for followed games.** Done (Dec 12): the day's listings come from v1 `eventstv.php?d=` (premium
  cap 1500) instead of v2 `filter/tv/day` (cap 100). If a day is ever cut short, the per-event route is v2
  `lookup/event_tv/<idEvent>` (documented), paced, followed games only.
- **Golf and tennis across sources.** Golf: done (Dec 12), a TheSportsDB round joins the ESPN tournament that spans
  it (`index._join_rounds`). Tennis: ESPN lists the tournament, TheSportsDB untimed single matches under another
  tournament name, so they are not joined. ESPN's golf `endDate` is the last day's 00:00 Eastern; the index moves
  it to the end of that day so the final round stays on the tournament.

**Phase 3 (game channels)**
- **Event rows that name another match are left out**, even when a network or package route would offer them; a
  doubtful one counts as an ordinary stream. Pin it with a test.
- **iptv-org channel ids** (`iptv-org/database` `data/channels.csv`, Unlicense, one row per country:
  `ESPN.us`, `ESPN.au`): a join key between TheSportsDB channel names with a country and IPTV streams that have no
  Gracenote station. Fuzzy names only propose an id; the id and the country decide. Credit it in the README.
- **Stamped event rows in untagged groups.** D2 reads groups the user never tagged, so names like
  `| Salt Lake vs. St. Louis (2026-10-24 21:25:10)` have no zone. Vote per provider and group: the zone in which
  most stamps land 75 min before to 15 min after a game they name wins (try both readings in a fall-back hour);
  names that tied zones send to different games are doubtful. The same vote can suggest the zone in the Groups
  dialog. Tagged groups keep the user's zone (Dec 3 decision).
- **Pacing.** One pacer per source host shared by every caller: widen the gap on a 429 (its Retry-After, else
  2 s, at most 5 s), narrow it after 20 clean answers; a pass stops for 15 minutes after a 429.

**Phase 4 (guide entry)**
- **Spoiler-free text.** A game channel's description never carries a write-up that can name the winner. Sportarr's
  form: `{Home} vs {Away} · {League} {Season} · Round {N} · {Venue}`, parts left out when missing. League as the
  series title fits the working draft above.

## Decisions (Dec 11, 2026)

- **D1.** Slot channels and team channels leave the playlists once game channels exist. They stay in config as
  sources. **D1 = always hidden (maintainer, Dec 11):** a slot or team channel is in no output, whatever its event
  is doing; a game appears only as a game channel from the Sports page.
- **D2.** Game channels draw from every group of every provider switched on; a stream counts only on a full match
  (both teams and the start time).
- **D3.** Game channels go into every lineup that is switched on and sends XMLTV.
- **D4.** TheSportsDB with a paid key, TV listings included (the maintainer is getting a key). ESPN and
  JustWatch beside it; listing sites later if gaps remain.
- **D5.** Game channel numbers 6000 to 6299 are reserved. Only numbers holding a game are listed.
- **D6.** A motorsport league follow has a session filter (practice, sprint, qualifying, race). A deliberate
  exception to the no-knobs rule, asked for by the maintainer. The rest of "From Sportarr" is approved.
- **D7.** A fight card is one game channel, counted once in the 50 cap; its parts are separate programs on it.
- **The 50 cap** is at most 50 game channels at any one time (under way or starting in the next 24 hours), not 50
  starts in a day: counting only starts let 50 games under way sit beside 50 starting within a day.
- **Page (Dec 11, after mockups).** The approved mockup: two views, Schedule and Browse; *Pin* for sports (page
  only), *Add to guide* for leagues, cups, clubs and teams; search across the top. Pins and guide choices saved on
  the server. The day strip covers 14 days. The page opens on today with the pinned sports. Games without a source
  are shown, highlighted.
- **Page follow-ups (Dec 12, from the maintainer).** Only sports, leagues and clubs with games in the 14 days are
  listed; an *Off-season* switch (off by default) lists the rest, marked, from ESPN's league list (the WNBA in
  December), and a league alone from the address always shows. Search filters the shown view by whole words or a
  word's start and by country ("US" is the United States, never "Augsburg"). A day's leagues are closed until
  opened, kept as left. A league's or club's name opens it alone at `#/sports/browse?league=<key>` or `?team=<key>`.
  Leagues and clubs have a pin too (config `sports.favorites`, page only): pinned ones come first under
  *Favorites*. An opened league in Browse lists its games, then its clubs (WWE and other teamless events). A Filters
  menu holds Off-season and, per dimension (sports, regions, countries, leagues, teams), Show all, Only show or
  Never show (config `sports.filter`, page only, never the guide); an item is listed only when every dimension lets
  it through. Every country the index files under has a region (`app/sports/regions.py`, unknown ones "Other").
- **4K.** Game sources rank HD and lower before 4K; a 4K stream plays only when nothing else carries the game.
- **Watch and Record (Dec 11).** Every game opens; a live game offers *Watch* in coax, an upcoming one *Record*,
  which coax holds until the game channel is in Channels DVR's guide and then schedules. This changes the earlier
  "coax never schedules recordings": it does, but only for a game the user pressed *Record* on.

## Measured on Dec 11, 2026 (production, read-only, over the API)

The next 5 days of ESPN-listed games in 15 leagues, against FastChannels' catalog (1,126 streams, 65 one-game
event rows) and guide (18,809 programs): FastChannels carries the network for 104 of 237 games, including every
NFL game and every Premier League, Serie A, LaLiga and Women's Super League match. What it lacks is mostly
ESPN+, B1G+, SECN+, regional networks and team apps: those games fall to IPTV or have no source.
