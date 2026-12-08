# Guide settings, guide output for other players, and enrichment: design

Status: approved by the maintainer (Dec 8, 2026). Other countries (UK) tested Dec 8: Gracenote has the lineups
and stations, the free listings grid serves no schedules for them (see Countries under the zap2it follow-up). Background measurements are in
[docs/open-epg-evaluation.md](../../open-epg-evaluation.md).

## Intent

coax's guide today is built for Channels DVR, which shows Gracenote for every channel that carries a station
id. The maintainer wants coax's guide to also work in players that have no Gracenote: Kodi, Jellyfin, Emby and
the like, which only read an M3U plus an XMLTV file. The same work also gives a fallback in case coax ever loses
Gracenote through Channels DVR. In those players, the guide is only as good as the XMLTV coax sends. That is
often poor: the XMLTV coax serves today for the production lineup (39 channels, 1,617 programmes) has titles and
descriptions only, with 0% images, categories, episode numbers or new/live flags.

So there are three parts:
1. a **Guide** section in Settings that gathers the guide sources and the guide's output;
2. **every channel's programmes in the XMLTV coax serves**, from the best free source each channel has: the
   provider's XMLTV, or FastChannels' native `epg.xml`;
3. **enrichment**: filling in missing artwork, categories and episode details from a free, keyless public
   database, so a poor provider guide still looks right in Kodi or Jellyfin.

## Goals

- **G1 Guide section.** A Settings tab, "Guide". At the top, a summary card says **where the guide comes from and
  what the fallback is**, in the order coax uses them, with live counts and state (the maintainer's call). Lines
  for things that are off or not set up are dimmed, with a link to the card below that turns them on. Text
  sketch:

  ```
  Where your guide comes from
  Channels DVR        Gracenote, for 6 channels with a station          Connected
    Fallback 1        Schedules Direct (Gracenote by station)           Not set up
    Fallback 2        FastChannels by station: 151 stations             (only when FastChannels is on)
    Fallback 3        Each channel's own guide:
                        TPS XMLTV            23 channels, 2 days ahead
                        FastChannels native  388 channels, 5 days ahead   (only when FastChannels is on)
                        Standalone sources   none
    No guide          16 channels (event slots get airings from their names)
  Extras              Artwork and episode details (TVmaze)              Off
  Other players       Kodi, Jellyfin: M3U and XMLTV addresses
  ```

  - **When Channels DVR is not connected,** the first line says so, and Fallback 1 is what players get first.
  - **The order is the rule for each channel,** for the XMLTV coax serves: Schedules Direct when logged in and
    the channel has a station; then FastChannels' programmes for that station id, when FastChannels carries it;
    then the channel's own XMLTV id (its provider's, FastChannels' native, or a standalone source); then nothing. Enrichment only fills gaps in whatever was chosen.
  - **Channels DVR itself** uses Gracenote by station whenever the line carries one, as today.

  Below the summary, the tab holds:
  - **Sources:** each provider's XMLTV, with its status (last refresh, channels, programmes, days ahead), read-only;
    FastChannels providers say "FastChannels native guide". Anything about FastChannels (its rows, the
    native-output note) shows only when a FastChannels provider exists and is switched on (the maintainer's call).
    The **Standalone XMLTV sources** card moves here from
    General, unchanged.
  - **Schedules Direct (optional):** the login, the account's lineups and their status (G6).
  - **Enrichment:** the switch from G4 and its status (titles matched, waiting, last run). Attribution to the
    data source.
  - **For other players:** per lineup, the M3U and XMLTV addresses to paste into Kodi (IPTV Simple Client) or
    Jellyfin (Live TV), with a copy button, and a one-line note on which lineup guide mode to use.
  - The Auto-match region stays where it is (it is about matching, not about the guide's output).
- **G2 FastChannels: built in the FastChannels guide integration session** (branch
  `claude/fastchannels-guide-011539`, not pushed, commits `8ae5f3e` native feed, `a95f361` Guide page,
  `e9c7bda` lineup XMLTV, `abaca12` an outage never holds a lineup back). As built:
  - **Guide page order** (`browse._coax_programs`, `_stream_rows`):
    1. Channels DVR for the channel's copy or station;
    2. the channel's own XMLTV id;
    3. event airings;
    4. FastChannels by the channel's station id (`how="fastchannels"`);
    5. a station matched by name.
  - **Lineup XMLTV** (`xmltv.build_plan`): a channel with no XMLTV id gets FastChannels' programmes for its
    station, under `coax-<id>`. This is a "bonus" source: it never joins `lineup_providers`, so a FastChannels
    failure never keeps a lineup's old file, and stations FastChannels lacks are not logged as missing.

  Everything in this design slots into that order; it does not set its own. Original plan, for the record: As of Dec 8 that
  session, on the maintainer's go, is building:
  - FastChannels' native guide, falling back to `/epg.xml` when native output is off;
  - on the Guide page, FastChannels' programmes for a station Channels DVR has no programmes for;
  - in coax's lineup XMLTV, FastChannels' programmes for every channel with a station FastChannels carries,
    on any provider, matched by station id. That is Fallback 2 above.

  That work owns `app/providers/fastchannels.py`, `app/fcsync.py`, the Guide page's FastChannels rows and the
  station fill in the lineup XMLTV. This design builds nothing for FastChannels. It only assumes that
  FastChannels channels reach the lineup XMLTV through their provider XMLTV like any provider's, and the Guide
  tab shows whatever status that work exposes. Notes passed on to that work, for reference: For a FastChannels provider, coax's provider XMLTV is FastChannels'
  native `epg.xml` instead of `/epg.xml`, with no setting. Its channel ids are `<source_name>.<source_channel_id>`,
  the same string `fastchannels.resolve` already stores. For the lineup XMLTV this is a URL swap:
  - The FastChannels sync resolves every channel coax uses (`fcsync.py`, `resolve` per wanted channel).
  - `fcsync.fill_guides` then gives those channels that XMLTV id.
  - The native feed only carries channels that are on in FastChannels, and coax turns on the ones it uses.

  *Builder's call (mine), settled:*
  - Take the feed from FastChannels' `/api/feeds`: the built-in feed (slug `default`), its `native_epg_url`.
  - When native output is off (404, or no native URL), use `/epg.xml` as today and say so on the Guide tab ("turn
    on native output in FastChannels for the guide of its Gracenote channels").
  - coax never writes FastChannels' settings.
- **Out of scope here: the Guide page's FastChannels stream rows.** Their "No guide" rows need ids at catalog time,
  before any tune (FastChannels' `/api/channels` has no `source_channel_id`). That stays with the FastChannels
  guide integration work, not this design.
- **G3 Every channel has programmes in the XMLTV coax serves.** Built **after** the FastChannels session's
  station fill lands, and in the same place in the code, so there is one per-channel order (above), not two. A
  channel with a Gracenote station that neither Schedules Direct nor FastChannels covers gets programmes from its
  main stream's own XMLTV id (its provider's `tvg_id`), when that source has them. The channel's guide setting does not change: it stays one source, the
  station. This only fills the XMLTV file, which Channels DVR ignores for a channel with a station id.
- **G4 Enrichment**, on everything coax writes into a lineup XMLTV (Channels DVR's file included):
  - It **only fills empty fields**. It never replaces or edits what the source sent.
  - **Show level**, from an exact title match: the show's image as the programme `icon`, `category` from the show's
    type and genres (mapped to the categories Kodi, Jellyfin and Channels DVR recognize: Movie, Series, Sports,
    News, Kids and others), and a `series-id`.
  - **Episode level**, only when the programme has season and episode numbers (`xmltv_ns` or `onscreen`, or
    "S6 E9" read from the description) or a sub-title that exactly equals an episode title of the matched show:
    the episode's image, `episode-num` in `xmltv_ns` and `onscreen` when missing, and `previously-shown` with the
    original air date when it aired before the programme's date, or `new` when it first airs that day.
  - Source: **TVmaze** (no key; data CC BY-SA 4.0, attributed in the README and on the Guide tab).
- **G5 No slowdown.** Writing a lineup file never waits for the network. Enrichment reads only a local cache;
  titles not yet in the cache are queued and looked up in the background, and appear in the next refresh.
- **G6 Schedules Direct, optional.** For users who pay for it, a Schedules Direct login on the Guide tab.
  Schedules Direct is Gracenote data under a personal license, and it uses **the same station ids** coax already
  stores. With a login:
  - **Lineups:** the user adds their own Schedules Direct lineups on the tab (country and postal code, then a
    lineup). An account allows only a few lineups and lineup changes, so coax changes lineups only on the user's
    click.
  - **Programmes:** every channel with a station gets its programmes from Schedules Direct in the lineup XMLTV.
    That covers channels with no stream guide too, so this is G3 at Gracenote quality, for any player. It comes
    first; FastChannels by station and the stream's own guide (G3) fill only where Schedules Direct has nothing.
  - **Images:** Schedules Direct's artwork needs the account's token, so a player cannot load it directly. coax
    serves it from its own cache at a coax address that has no login in it.
  - **Login handling:** the login is stored like a provider login: masked in the UI and logs, and never in an
    address. The password is kept only in the hashed form the API takes.
  - **Without a login,** nothing changes. Schedules Direct programmes skip enrichment (they already have
    everything).

## Non-goals

- Movies (TMDB needs an API key per installation), TheTVDB (paid), and site scrapers
  (zap2it/tvlistings, tvtv, iptv-org grabbers: against the sites' terms, and fragile). open-epg is not built in or
  recommended; a user may add it as a standalone source, as any URL.
- Changing what Channels DVR gets for a channel with a station: Gracenote stays first there.
- Channels DVR features in other players (tuner sharing, recording extension); Kodi and Jellyfin get the same
  M3U and streams.
- Fixing short horizons at the source (Discovery, Fox and Local Now in FastChannels cover hours). That is
  FastChannels' scraper work.

## Anti-goals (a failure even if it technically works)

- **Wrong artwork or episodes.** A wrong poster or episode is worse than none (`match.py`: "unclear evidence is
  no match"). Ambiguous titles are left alone.
- A guide refresh that is slower, or that fails because TVmaze is down or slow.
- A new connection on a provider line. Enrichment only contacts TVmaze, never the provider.
- Hammering TVmaze: it limits clients to about 20 calls per 10 seconds (verify before building).
- Knobs beyond the opt-in switches on the Guide tab (enrichment, the other-players guide) and the optional Schedules Direct login.

## Constraints

- Python stdlib server, plain ES-module UI, works at phone width (CLAUDE.md, AGENTS.md "Layout checks").
- Cache in `/data/cache` (rebuildable, in no backup), like the guide index. JSON or SQLite: the builder's call.
- Low-power hosts: the first fill is a few thousand titles, then only new ones.
- Logs never print provider addresses or logins; TVmaze lookups carry only titles.
- One change at a time: G1, G3, G4 and G6 each land as their own commits and can be tested apart.
- Schedules Direct data is under the user's own personal license: coax serves it only to that user's players,
  and never puts it in the repo, logs or test fixtures.
- A settled decision is amended, with the maintainer's go: Channels DVR stays the default platform, and other
  players are supported through opt-in guide output. CLAUDE.md is updated to say so.
- By default coax uses only guide data it already reads: Channels DVR, the providers' XMLTV and FastChannels.
  Fallbacks 2 and 3 use that data and are on by default. New sources (Schedules Direct, later Plex) and
  enrichment are opt-in.

## Approaches

1. **Enrich inside coax's lineup XMLTV writer, from a cache, with a background fetcher** (recommended). The
   writer (`xmltv._LineupWriter`, via `_serialize`) already copies every programme coax serves; it adds missing
   elements from the cache. A background thread looks up queued titles at TVmaze's pace. It's small, it touches
   one place, every output (Channels DVR, Kodi, Jellyfin) gets it, and the source data stays untouched.
2. **Enrich in the guide index (SQLite) and build the XMLTV from the index.** One store for the Guide page and
   the output, but it rewrites how lineup files are produced. A larger change for no gain the player would see.
3. **A separate enrichment service or sidecar.** Rejected: "No spaghetti: no sidecar tools, no extra layers."
4. **Per-user API keys** (TMDB, TheTVDB) for richer movie and episode data. Rejected for now: key fields are
   knobs, TheTVDB is paid, and most users would never fill them in. TMDB for movies can be revisited.

## Decided so far (by the maintainer, in conversation)

- **Everything here is opt-in.** By default coax keeps using the guide data it already has, exactly as today.
  These features make the guide better on request, especially when Channels DVR is not connected. Channels DVR
  stays the default platform; Kodi, Jellyfin and others are supported through opt-in guide output. CLAUDE.md's
  "Channels DVR is the platform" rule gets that one-line amendment when this lands.
- Enrichment is off by default.

- FastChannels' native `epg.xml` is the guide for FastChannels; each IPTV provider's own XMLTV is its guide.
- The concern is players without Gracenote (Kodi, Jellyfin and others), and poor XMLTV from bad providers.
- Paid sources are never required. Schedules Direct is supported as an optional login for those who pay for
  it (G6).
- Anything about FastChannels on the Guide tab shows only when a FastChannels provider exists and is switched on.
- The FastChannels guide integration session owns coax's FastChannels support; this design does not overlap it.
- There will be a Guide section in Settings for this.

## Open: the maintainer's decisions

1. ~~Go on Kodi and Jellyfin.~~ Decided: yes, as opt-in (see Decided so far).
2. ~~Enrichment switch.~~ Decided: off by default, opt-in.
3. ~~G3 switch.~~ Settled by "by default we use existing guide data": no switch. Fallbacks 2 and 3 use data
   coax already reads, like the FastChannels session's station fill.
4. **G3 scope.** Channels DVR only ignores the XMLTV for channels whose M3U line carries `tvc-guide-stationid`
   (a station in a `gracenote`, `both` or `per-channel` lineup). Draft:
   - Kodi and Jellyfin users point at the same lineup as Channels DVR, with no second lineup.
   - G3 fills only channels that send a station, so Channels DVR sees no change.
   - A Gracenote channel still waiting for a station (unmatched) gets no programmes in either player.
   - The alternative: also fill unmatched channels from their stream's guide. Kodi gains a guide for them, but
     Channels DVR then shows the provider's guide on those channels instead of none.
5. **G4 go/no-go bar.** Draft:
   - The spike runs offline on the development Mac. It reads production's lineup XMLTV and FastChannels' native
     feed, read-only, both already fetched once for the evaluation. It makes a few hundred cached TVmaze calls and
     no provider calls.
   - Go if a hand check of 30 matches finds **no** wrong match, and at least **half** of the unique titles that
     lack an image get a show-level match.
   - If the bar is missed, G4 and the Guide tab's Enrichment card are dropped.

6. **Where the Gracenote-quality sources go.** Schedules Direct and the zap2it port cover every station, at
   Gracenote quality; FastChannels covers about 150 stations. Draft:
   - In the lineup XMLTV, a channel with a station and no XMLTV id takes them **before** FastChannels.
   - FastChannels still fills any station they lack.
   - Both are "bonus" sources like FastChannels: a failure never holds a lineup back.
   - This edits the FastChannels session's `build_plan` step once that branch is merged, so it is done after the
     merge, not beside it.
   - The alternative is after FastChannels. It is simpler, but FastChannels' shorter horizons (hours for Discovery
     and Local Now) would win over 14 days of Gracenote.
7. **Schedules Direct as a station-search fallback.** With a login, Schedules Direct can also list stations by
   lineup. Auto-match and the station picker could then work without Channels DVR's `/tms` endpoints, which is
   the other half of "losing Gracenote". Draft: not in this design; a follow-up once G6 works.

## Left to the builder

- G6: verify Schedules Direct's current API, its terms for third-party clients, and its limits (lineups per
  account, lineup changes per day, requests per day, how many days ahead, whether schedules can be requested
  only for stations in the account's lineups) before planning. Use its change hashes so a refresh only fetches
  what changed.

- The cache format and location, how often the background fetcher runs, and how long a "not found" title waits
  before it is retried.
- The exact matching rules, within the anti-goals: normalized exact title; the unique TVmaze show with that
  name, or the one whose network or web channel matches the channel's name when several share it; else no match.
- The genre-to-category map.
- The Guide tab's layout. It must work at phone width and follow the existing Settings cards.
- G3 is best effort: a borrowed source that fails never holds a lineup's file back. "Main stream" means
  `fcsync._main_ref` (the first stream that is switched on). Event entries are not enriched.
- Before building G3, verify that Channels DVR ignores XMLTV programmes for a line with `tvc-guide-stationid`.
- Tests: offline fixtures for the writer (a programme with every field kept, one filled, one ambiguous title
  left alone), the fetcher's pacing, and a refresh with TVmaze unreachable. A jsdom check of the Guide tab.

## Before building G4: measure

Before any code for G4, run one offline spike. Take the unique titles in production's lineup XMLTV and
FastChannels' native guide, look them up at TVmaze once (cached, a few hundred calls at its pace), and report
the share matched at show level, the share matched at episode level, and a hand check of 30 matches for wrong
ones. G4 is worth building only if the hand check shows no wrong matches and the show-level rate is useful. Set
that bar with the maintainer.

## Follow-ups (not in this design)

- **Plex sign-in as a guide source** (the maintainer's call: a follow-up). The idea is to sign in with a Plex
  account on the Guide tab and use Plex's live TV guide, which is Gracenote data and free with an account. In the
  summary card it would be another Gracenote fallback, beside Schedules Direct. To settle in its own design:
  - **Terms:** Plex's guide service is not a documented public API, so Plex's terms for using it outside Plex
    need checking first.
  - **Plex Pass:** whether the guide needs one.
  - **Ids:** whether the guide exposes Gracenote station ids, so channels map by station as with Schedules
    Direct, or only Plex's own channel ids.
  - **Order:** if both are set up, which comes first.
  - **Existing Plex pieces:** coax's on demand server already uses the `coax-plex` sidecar's identity. Whether a
    guide sign-in can reuse that account link or needs its own plex.tv sign-in (a PIN flow).
- **Schedules Direct station search** (open decision 7).
- **Gracenote's free listings site (zap2it), to evaluate** (the maintainer asked for it as an evaluation
  follow-up). The page is `https://tvlistings.gracenote.com/grid-affiliates.html?aid=orbebb`. It's the public grid
  that zap2it became: Gracenote data by station id, about 14 days, with images, free and with no account. To
  settle before any design:
  - **The site's terms** for automated use. The anti-goals here rule out scraping against a site's terms.
  - **Rate limits:** FastChannels' guide cache already uses the same grid (`sslgrid`) and gets 429s after about
    400 requests in a few minutes.
  - **Stability:** how often the grid's format and parameters change.
  - **Coverage:** lineups by postal code, the same station ids as coax's. It could fill both the guide and
    station search without Channels DVR.
  - **Reuse:** whether coax should read it directly, or reuse FastChannels' cache. That cache only fetches
    stations FastChannels itself uses, so it is not a bulk guide.
  - **jef/zap2xml** (MIT, about 370 lines of TypeScript) already does this. The maintainer asked to incorporate
    it. Options:
    - **Port it into coax** (recommended, once the terms allow it): a Python module of about 150 lines, credited in
      the README and THIRD_PARTY_NOTICES like ah4c and WonkVOD. It would be an opt-in Guide tab source: postal code
      plus lineup, keyed by Gracenote station id, so it slots into the order next to Schedules Direct.
      Programme images are public `tmsimg` addresses that players load directly. Port the data mapping, not the
      way it fetches:
      - a browser user agent picked at random, as zap2xml does (the maintainer's call, Dec 8; coax already
        hard-codes a player's user agent for providers);
      - chunks fetched one at a time and paced, with backoff on 429, not 60 at once;
      - a run once or twice a day, keeping the last good file when a run fails.
      **Base for the port (the maintainer's pick, Dec 8): `~nwgh/pyzap2xml`** (`https://git.sr.ht/~nwgh/pyzap2xml`).
      - **What it is:** 206 lines, Python stdlib only (`urllib`, `json`), translated from jef/zap2xml. It writes the
        same fields: station-id channels, new and live flags, season and episode, `dd_progid`, programme images. It
        fetches 6-hour chunks one at a time with one fixed Firefox user agent. Its docstring says it was written
        for Jellyfin.
      - **License, which matters:** the current version is **AGPL-3.0** (commit `26f4877`, "Relicense", Nov 12,
        2026). AGPL code cannot go into MIT coax without making coax AGPL. The version before it, commit `4e50ce3`
        (Aug 24, 2026), is **CC0 1.0**, and `pyzap2xml.py` is byte-identical in both. The port must start from
        `4e50ce3`, and take nothing added after the relicense.
      - **Credit:** credit it and jef/zap2xml (MIT, whose notice it derives from) in the README and
        THIRD_PARTY_NOTICES. It may be worth telling its author that coax uses the CC0 version, since they chose
        copyleft since.

      **Compared with `daniel-widrick/zap2it-GuideScraping`** (MIT, 478 lines, stdlib, last push Apr 2026):
      - **It has what pyzap2xml lacks:** a lineup finder by postal code (`gapzap_webapi/api/Providers/getPostalCodeProviders`,
        giving `headendId`, `lineupId` and `device`, so cable and satellite work), categories from the grid's own
        `filter` field with no extra requests, several postal codes in one run, and a pause between requests.
      - **What not to take:**
        - It always logs in with a zap2it account. That is a knob, and pointless: the token goes to `zapTocken`
          (a typo) while requests send the empty `zapToken`, and pyzap2xml shows no login is needed.
        - It **turns off TLS certificate checks** (`CERT_NONE`, `check_hostname = False`).
        - Its 3-hour chunks double the requests.
        - Its `dd_progid` is rebuilt from the series id; take the grid's own program id instead.
      - **The port takes both, credited:** the grid-to-XMLTV mapping, flags and fixed user agent from pyzap2xml
        `4e50ce3` (CC0); the lineup finder, categories and multi-location loop from zap2it-GuideScraping (MIT).
        No login, TLS checks on, 6-hour chunks, paced, backoff on 429.

      **Lineups (the maintainer's call, Dec 8):** cable, satellite and antenna, and **any number of lineups, not
      only the user's own postal code**. The Guide tab adds a lineup by country and postal code, then a pick from
      that place's providers, and can hold several. Each lineup is fetched once per refresh, and channels map by
      station id across all of them.

      **Countries:** the site's own country picker offers only **USA and CAN** (read from its script, Dec 8; no
      other country codes appear there). Tested Dec 8 for the UK:
      - Gracenote has the UK. Through Channels DVR, `/tms/lineups/GBR/SW1A` (the outward postcode; the full
        postcode is refused) lists 12 lineups: Freeview, Virgin, Freesat, Freesat from Sky, Sky Q, Astra FTA,
        EE TV, Freely, TalkTalk, two virtual "United Kingdom" lineups and a local antenna one.
        `/dvr/guide/stations/GBR-1000014-DEFAULT` lists Freeview's 164 stations with station ids (BBC1LDN
        30644, ITV1LON 17468, C4 17155). `/tms/stations/<id>` is a name search: an id returns `[]`.
      - The free grid serves no UK schedules. `/api/grid` with `country=GBR&postalCode=SW1A` and those lineup ids
        (headend, device and `pref` varied, run by the maintainer) answers 400 "No lineups are available for this
        ZIP or postal code", or with `pref=16,128` "No channels available".
      So UK and other channels cannot come from this source. For them:
      - Channels DVR's Gracenote: a UK lineup added there as a source downloads its full guide, which coax
        already reads by station id (needs Channels DVR connected);
      - Schedules Direct, if its international coverage includes them (verify; G6);
      - Plex's guide (the Plex sign-in follow-up), if it serves UK lineups (verify);
      - the provider's XMLTV;
      - a standalone XMLTV source the user adds, such as open-epg's country files, with the trade-offs in the
        evaluation.

      Other Python references: `daniel-widrick/zap2it-GuideScraping` (MIT, 108 stars, last push Apr
      2026) and `arantius/zap2xml-py` (MIT, 2020). Read for the data mapping only; credit whichever is used.
      `GnatGoSplat/zap2xml` (Python, 1,791 lines, a port of the original Perl `zap2xml.pl`, last push Jul 2025)
      has **no license**, so none of its code may be copied into coax. It is useful only to read for what it shows:
      - **Grid:** the same `api/grid` call.
      - **Per series:** one `POST api/program/overviewDetails` request per series, cached on disk. That adds the
        fields the grid lacks: `category` (genres), `credits` (cast), `star-rating`, `date`, `length`. jef/zap2xml
        has none of these.
      - **Pacing:** a sleep between requests and up to 3 retries.

      If coax wants categories (which Kodi and Jellyfin use for their filters and colors), it adds one detail
      request per new series, cached by series id and paced. That is more requests on the first run, and few after.
    - **Run zap2xml beside coax** and add its file as a standalone XMLTV source. That works today without code,
      but its ids are station ids, so coax would still need the by-station lookup. Shipping it in the compose files
      is a sidecar, which the project rules forbid; a user can still run it on their own.
    - **Embed the TypeScript.** Rejected: it would add Node to the image.
  - **Terms:** the maintainer read the site's terms on Dec 8, 2026 and found automated use fine. The site's
    `robots.txt` still bars AI agents by name, so an AI agent never fetches listings for testing. Sample data
    comes from a run the maintainer starts, or from coax itself once built.
