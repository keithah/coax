# open-epg.com United States guide: evaluation

Evaluated Dec 8, 2026 against production coax 1.2.1-2 and its Channels DVR, read-only. No code or config was changed.
File: `https://www.open-epg.com/files/unitedstates.xml.gz`, downloaded once and parsed with Python's stdlib
(`gzip` + `xml.etree.iterparse`, `-I`).

## Verdict

The data is good, but adding it today would do little, and almost nothing for the "No guide" FastChannels rows.

- **Accuracy is excellent.** 98 of 101 Channels DVR airings in a 4-hour window had the same start and title in
  open-epg, across cable networks and Bay Area locals. Times are UTC and correct. The 3 misses were one channel
  compared against the wrong feed: TCM Pacific, which matches `TCMWest.us` exactly.
- **It would not reach the rows that need it.** On the Guide page, a provider stream row only gets programs from
  its own provider's XMLTV (by its `tvg_id`), from event airings, or from a Channels DVR station
  (`browse._stream_rows`). A Settings XMLTV source is never consulted for stream rows. FastChannels streams also
  have no `tvg_id`. Adding the URL in Settings therefore fills **0** of the 1,048 FastChannels "No guide" rows.
- **coax channels gain nothing.** Production has 45 enabled channels. 29 already show a guide, and the other 16
  are NFL Game Pass event slots, where open-epg only has "No EVENT Today" placeholders.
- **If coax were changed to match FastChannels rows to it by name** (code would be needed), it would cover
  **337 of 1,048** FastChannels "No guide" rows (32%): all the TVE networks and about half of Fubo. Local Now's
  local-news and FAST streams are mostly not in the file. Name matching also hits East/West ambiguity (46 of 348
  matches had more than one candidate).
- **Thin metadata and a short horizon:** about 2 days ahead, no categories, no programme images, no new/live
  flags, and almost no episode numbers. The site says the US file is still being reworked. Downloads are capped
  at 20 per file per day.

Recommendation: do not add it as a coax feature now. It is only worth revisiting together with a deliberate
change that lets stream rows borrow a schedule from a standalone XMLTV source by name. Even then it beats nothing
only for networks that have no Gracenote station in the user's Channels DVR, and the networks it covers mostly
do have one.

## 1. The file

| | |
| --- | --- |
| Size | 43.4 MB gzip, 310 MB XML |
| `Last-Modified` | Mon Dec 7, 2026 17:16 UTC (downloaded Dec 8 07:59 UTC, about 15 h old) |
| Generator | `Open-EPG Visual Processor v1.0` |
| Channels | 20,513 (20,163 with programmes) |
| Programmes | 1,160,088 |
| Range | Dec 5 23:30 UTC to Dec 10 17:00 UTC. Nearly every channel starts Dec 6 or 7 and ends Dec 9: about 1 day back and about 2 days ahead of the build ("up to 2 days of listing", per the site) |
| Time zone | every timestamp `+0000` |
| Parse | 17 s, about 140 MB RSS on this Mac (streaming) |

**Ids.** The ids are IPTV-style `tvg-id`s with a `.us` suffix, such as `ComedyCentral.us`, `KTVUDT.us`,
`CBSKPIXSanFranciscoCA.us`, `TCMWest.us` and `EspnplusEvent156.us`. They are not Gracenote/TMS station ids, and
call signs appear only inside some ids. Each channel has one `display-name`, which also ends in `.us`
(`ABC Billings, MT.us`, a defect), plus an icon on `images.open-epg.com`. Many networks appear several times
(East, West, HDTV and other variants: 7 Bloomberg ids, 6 TNT ids). These ids match the provider's (TPS's)
`tvg_id`s exactly for the US channels checked (`NFLNetwork.us`, `GolfChannel.us`, `TNT.us` and others), so the two
probably share an upstream source.

**Placeholders.** 9,561 of the channels with programmes are placeholders (at least half their airings are filler
by `match.is_filler`, "No EVENT Today", or a single repeated title). These are mostly event slots (ESPN+, DAZN,
Flo, NCAA, "V3", "DKO", "ART"). That leaves 10,602 channels with real schedules.

**Per-programme richness.**

| Element | Share of programmes |
| --- | --- |
| `title` | 100% |
| `desc` | 87% (season/episode and air date are often folded into the text, e.g. "S9 E913 — June 20, 2017 - …") |
| `sub-title` | 18% |
| `episode-num` | 0.5%, `xmltv_ns` only (no `dd_progid`, no `onscreen`) |
| `category`, `icon`, `new`, `live`, `previously-shown`, `rating`, `date` | none |

Without `dd_progid`, Channels DVR cannot tie airings to series, so a recording rule cannot follow a series. With
no new/live flags, "new episodes only" rules do not work.

## 2. Coverage on production

Method: for each row, an exact id match (case-insensitive) on the stream's or channel's `tvg_id`, then
`backups.tvg_key` (coax's country-tag-insensitive id key), then coax's own name key `backups.describe(name)`
(compact plus region) against open-epg's display names, with the `.us` suffix stripped. Only open-epg channels
with real schedules count as covered. The lineup comes from `/api/channels`, the stream rows from
`/api/guide/grid` (1 hour, every row, Dec 8 08:00 UTC), and the `tvg_id`s from `/api/catalog/streams`. No URLs
or logins were read or kept.

| Set | Rows | Covered | By id | By name | Matched only a placeholder |
| --- | --- | --- | --- | --- | --- |
| coax channels, enabled | 45 | 27 (60%) | 25 | 2 | 1 |
| coax channels with a Gracenote station | 6 | 4 | 4 | 0 | 1 |
| coax channels without a station id | 39 | 23 | 21 | 2 | 0 |
| FastChannels rows, all | 1,059 | 348 (33%) | 0 (no `tvg_id`) | 348 | 70 |
| **FastChannels rows showing "No guide"** | **1,048** | **337 (32%)** | 0 | 337 | 70 |
| TPS (p1) stream rows with "No guide" | 23,726 | 637 (2.7%) | 26 (+276 by `tvg_key`) | 335 | 718 |
| PIA (p2) stream rows with "No guide" | 133 | 9 | 2 by `tvg_key` | 7 | 0 |

Notes:

- **The coax channels already have guides.** All 23 non-event channels without a station id already show
  `how: own` on the Guide page, from TPS's own XMLTV, whose ids are the same as open-epg's. The 16 that open-epg
  does not cover are NFL Game Pass event slots, which coax fills from the stream names.
- **FastChannels by group** (matched / rows): Discovery TVE 15/15, FOX TVE 7/8, AMC TVE 4/4, A+E TVE 3/4,
  Fubo TV 249/479, Local Now 70/547, C-SPAN 0/2. Misses are mostly Local Now's local-news streams ("KHOU 11 News
  Houston TX", "WAVE Louisville KY"), Fubo's alternates and test feeds, and FAST originals.
- **Name ambiguity:** 46 of the 348 FastChannels matches have more than one candidate (A&E: `AAndE.us`,
  `AAndEHDEast.us` and `AAndENetwork.us`; Discovery: three ids). East and West feeds are 3 hours apart, so a
  wrong pick is a wrong schedule, not just a different id (see TCM below). coax's rule "unclear evidence is no
  match" would drop most of these.
- **TPS's "No guide" rows** are almost all foreign, so a US file does not help them. Most `.us`-tagged ones
  match only placeholder event channels.

## Accuracy spot check

Compared with Channels DVR's own guide (`/devices/<id>/guide`, read-only) for Dec 8 18:00 to 22:00 UTC, across
22 channels: DIRECTV STREAM networks, HDHomeRun locals, and coax's own channels in Channels DVR.

| Channel (Channels DVR) | open-epg id | Airings | Same start | Same start and title |
| --- | --- | --- | --- | --- |
| C-SPAN | `CSPAN.us` | 2 | 2 | 2 |
| BBC America | `BBCAmerica.us` | 2 | 2 | 2 |
| IFC | `IFC.us` | 8 | 8 | 8 |
| Reelz | `ReelzChannel.us` | 6 | 6 | 6 |
| NewsNation | `NewsNation.us` | 4 | 4 | 4 |
| Destination America | `DestinationAmerica.us` | 8 | 8 | 8 |
| MotorTrend | `MotorTrend.us` | 4 | 4 | 4 |
| CBS Sports Network | `CBSSportsNetwork.us` | 3 | 3 | 3 |
| Bloomberg | `BloombergTV.us` | 3 | 3 | 3 |
| KTVU, KRON, KPIX, KGO, KQED, KNTV (Bay Area locals) | `<CALL>DT.us` and the `<NET><CALL>SanFrancisco…` ids | 32 | 32 | 32 |
| ESPN, TNT, History, Comedy Central, HGTV, Discovery | `ESPN.us` and others | 26 | 26 | 26 |
| TCM (Pacific feed in Channels DVR) | `TCM.us` (East) | 3 | 1 | 0 |
| **Total** | | **101** | **99** | **98** |

TCM against `TCMWest.us` lines up exactly ("Miss Pacific Fleet" at 18:30 UTC, "Two Guys From Texas" at 21:00
UTC), so the source was right and the id choice was wrong: the East/West risk above. The local stations'
duplicate ids (`KTVUDT.us` and `FOXKTVUSanFranciscoOaklandCA.us`) carry identical schedules. Movie titles drop
the year ("Galaxy Quest" against "Galaxy Quest (1999)"). Time zones are handled correctly: every time is UTC
and matches Channels DVR to the minute.

## Metadata compared with Gracenote

The same airings as the spot check, restricted to those Channels DVR has from Gracenote (`Source: tms`: the
DIRECTV STREAM networks, the HDHomeRun locals and coax's ESPN). That is 78 airings, each matched to open-epg by
start time.

| Field | Gracenote | open-epg |
| --- | --- | --- |
| Short description | 75 | 78 |
| Long description (different from the short one) | 62 | 0 |
| Program image (poster or banner, `tmsimg`) | **78** | **0** |
| Categories (Movie, Episode, Sports event...) | 78 | 0 |
| Genres | 78 | 0 |
| Series id / program id (`SH…`, `EP…`, `MV…`) | 73 / 78 | 0 / 0 |
| New / Live / HD / CC tags | 78 | 0 |
| Original air date | 77 | 0 (sometimes written inside the description) |
| Release year | 77 | 0 (movie titles lose the year: "Galaxy Quest" against "Galaxy Quest (1999)") |
| Season and episode number | 53 | 6 (inside the description, "S9 E913 — …") |
| Episode title | 40 | 14 |
| Cast / directors | 57 / 8 | 0 / 0 |
| Content rating | 52 | 0 |

Medians: description 84 characters (Gracenote) against 97 (open-epg). The descriptions are often word for word
Gracenote's, short or long (IFC's "Night Court", CBS Sports HQ, ESPN), which suggests the upstream is
Gracenote-derived. Elsewhere they are a different summary ("Galaxy Quest", "The Price Is Right").

**Images:** open-epg has channel logos only, one per channel on `images.open-epg.com`. Programmes have none:
no posters, no episode stills. There are 13,969 distinct logos for 20,513 channels: 667 channels use
`nologo.png`, and network logos are shared across stations (one PBS logo on 233 channels).

What this means in Channels DVR, for a channel guided by open-epg:
- the guide shows titles and a line of description, with no artwork;
- no series id or program id, so a "record series" pass cannot group airings, and there is no "new only";
- no Movie/Sports category, so the Movies and Sports views stay empty;
- no ratings, so parental controls have nothing to filter on.

For comparison, TPS's own XMLTV, which already guides coax's 23 non-Gracenote channels, carries season and
episode numbers and the episode title (Channels DVR builds ids like `Cold Case/S6E9` from it). It is richer than
open-epg for those channels, though it has no images either.

## 3. Using it in coax as it is

Adding it under Settings > XMLTV sources works mechanically:

- **Download:** `requests` stream with a 120 s read timeout per chunk; 43 MB is fine. **gzip** is detected by magic
  bytes (`xmltv.open_source`). **Parse** is streaming `iterparse` with `clear()`, so memory is fine.
- **Refresh:** coax refreshes every guide source every 12 h (`scheduler.GUIDE_REFRESH_HOURS`), or sooner if the
  source's `refresh_hours` is lower (default 24, minimum 1). Every full guide rebuild (a settings change, or newly
  listed channels, through the Channels DVR sync) downloads every source again. open-epg allows **20 downloads
  per file per day** and warns that "auto-ban scripts" ban clients that keep downloading. A day of heavy channel
  editing could reach the limit (not measured). A 429 leaves the lineup on its previous guide, but repeated
  downloads risk a ban. The site asks for one download a day, around 20:00 CET.
- **Horizon:** about 2 days ahead. Channels DVR would show this source's channels with 1 to 2 days of guide,
  against about 14 days from Gracenote.
- **Search index:** coax indexes the whole source into `/data/cache/guide-xmltv-<id>.db` (all 20,513 channels,
  1.16M programmes, descriptions cut at 400 characters), not just the channels in use. The index size was not
  measured (no index was built). Expect hundreds of MB, rebuilt on every refresh at least 4 hours after the last
  build. On a low-power host this is the main cost.
- **Who can use it:** only a coax channel set to XMLTV mode with this source picked as its `xmltv_provider`
  (Channels page > Guide dialog; the picker lists the source's ids and names, the names with the stray `.us`).
  Under the settled rule "a channel's guide is one source", that is only right for channels with no Gracenote
  station, and on production every such channel already has a guide.
- **What stops it from helping the "No guide" rows:** stream rows never read standalone XMLTV sources
  (`browse._stream_rows`: own provider XMLTV by `tvg_id`, events, or a Channels DVR station). FastChannels
  streams have no `tvg_id`, and open-epg's ids are not Gracenote stations, so `dvr.stations.find` cannot use
  them either. Filling those rows from this file would need new matching code (name to XMLTV-source channel) and
  a policy for East/West ambiguity. That is a build, not a setting.

## 4. Terms and cadence (from open-epg.com)

Pages read: home, FAQ (`/app/page.php?p=faq`), guides (`/app/guides.php`), privacy. `/terms` and `/about`
return 404.

- **No license or terms of use are published.** Nothing addresses redistribution or commercial use. The data
  source is not named. The site is run by an unnamed operator ("© 2022-2026 Open-EPG.com", support on Telegram).
- Free with no account: "forever free", "0 €". Donations are optional.
- Limit: "the limit is 20 downloads per file per day". FAQ: "Don't keep hammering the file because eventually you
  will get banned by auto-ban scripts."
- Cadence: "Each guide holds up to 2 days of listing and is built at least 2 times a day, grab it around 20:00
  CET." The FAQ says all guides are generated in GMT.
- Stability: home page news, Dec 6, "'unitedstates' has been merged!!!", and Dec 7, "Still messing a lot with
  USA, hang in there... it'll take some time but we'll get it right....". The US file's ids and contents may
  still change.

The unnamed upstream, with no license, matters for coax specifically. coax is a public MIT project, and the
schedules closely track Gracenote's (identical titles and times). Shipping open-epg as a default or documented
source would point users at data of unclear provenance. A user can still add any URL themselves today.

## FastChannels' native guide (the free fallback)

Read-only from production FastChannels (Dec 8, 2026 15:08 UTC). `native_output_enabled`
is on. The built-in `default` feed serves `/feeds/default/native/m3u` (497 channels, `tvg-id` set) and
`/feeds/default/native/epg.xml` (39 MB, served in 0.4 s). It covers every channel enabled in FastChannels,
Gracenote ones included.

**Ids line up with coax.** A native channel id is `<source_name>.<source_channel_id>` (`fubo.19534`,
`aenetworks_tve.aetv`). coax's `fastchannels.resolve` builds the same string as the stream's `tvg_id`. The catch,
already found by the FastChannels guide session: coax only learns it at the first tune, from
`/api/channels/<id>/preview`. FastChannels' channel list has no `source_channel_id`; the `stream_url` tail matches
it for 468 of 497 channels, but not Fox's or Local Now's. Of coax's 1,059 FastChannels streams, 468 are in the
native feed, and 388 of those have a real schedule. 132 of coax's 165 streams with a Gracenote id are covered.
Streams not enabled in FastChannels are not in the feed. coax's FastChannels sync turns a channel on when coax
uses it.

**Horizon and fields, per source** (days ahead of now to each channel's last programme):

| Source | Channels | Days ahead (median, range) | Fields |
| --- | --- | --- | --- |
| fubo | 449 (441 with programmes, 72 single-title) | 5.0 (5.0 to 10.1) | icon 100%, desc 96%, series id 76%, date 76%, **`dd_progid` 63%** (Gracenote program ids), rating 63%, sub-title 44%, season/episode 37%, categories |
| aenetworks_tve | 4 | 2.6 (to 5.1) | desc, rating, series id 97%, sub-title 82%, season/episode 78%, icon 51%, categories |
| amcn_tve | 4 | 2.6 | desc, sub-title and season/episode 63%, categories; no icons or ids |
| fox_tve | 5 (4 with programmes) | 0.9 (to 1.6) | desc, icon, series id, Fox's own episode id |
| discovery_tve | 11 | 0.4 | desc, sub-title, icon, rating; no ids |
| localnow | 24 | 0.2 | desc, icon, Local Now's own ids |

Neither open-epg nor the native feed has new/live flags. Fubo, most of FastChannels, is good: 5 days, posters
and Gracenote program ids on most airings. Discovery, Fox and Local Now cover hours, not days. In a gap of that
kind, a source with 2 days, such as open-epg for the Discovery networks, beats the native feed on horizon but has
no images.

## Not done

- No coax index was built from the file, so the index size and build time are estimates.
- FastChannels name matches were not checked against a reference schedule; they have no Channels DVR guide to
  compare with. The networks they match were checked through the same ids on DIRECTV STREAM and coax channels.
- Only one 4-hour window was spot-checked. Day-2 accuracy and behavior after the Dec 7 rework were not tracked.

## Gracenote's free listings site (zap2it): first look, stopped early

Looked at Dec 8, 2026: `https://tvlistings.gracenote.com/grid-affiliates.html?aid=orbebb`. Requests made: the
page, its main script (`affgrid…js`) and `robots.txt`, one each. **No listings data was requested.**

**Why it stopped.** The site's `robots.txt` disallows the whole site for AI agents by name: `ClaudeBot`,
`Claude-Web`, `anthropic-ai`, `GPTBot`, `ChatGPT-User`, `PerplexityBot` and others. It has no rule for other
user agents. An AI fetch tool also got 403 on every page. So the evaluation did not pull a sample, did not
measure coverage, and did not read the site's terms (they are on the same host).

**What the script shows** (from the one script download):
- **Providers for a postal code:** `GET /gapzap_webapi/api/Providers/getPostalCodeProviders/<country>/<postal>/…`.
  It returns headends (cable, satellite, antenna) with a `headendId` and a `lineupId`.
- **Grid:** `GET /api/grid?lineupId=…&timespan=<hours>&headendId=…&country=…&device=…&postalCode=…&time=<unix>&pref=…&aid=…&languagecode=…`.
  The page loads it in 3- or 6-hour chunks.
- **Programme detail:** `POST /api/program/overviewDetails` (by TMS id), plus `POST /api/tmsOvdDetails`.
- No login: the page sends an empty `token` when the user is not signed in.

**What is known from elsewhere:**
- FastChannels' guide cache uses the same grid (`sslgrid`), with tvtv.us as its fallback. It keeps 3 days and
  gets 429s after about 400 requests in a few minutes (the FastChannels guide session's reading of FastChannels'
  source).
- The data is Gracenote's, with TMS program ids and station ids.

**Assessment, with the terms unread:**
- **Quality:** the same data as Channels DVR's guide, with no account. On quality alone it is the best free
  source.
- **Load:** a whole lineup at 6 hours per request is about 56 requests for 14 days, per lineup. That is under
  the 429 threshold FastChannels sees, but it is an undocumented web API. The site can change it or block it at
  any time, and it is already blocking AI agents and fetch tools.
- **Terms:** unknown until someone reads them in a browser. If they forbid automated access or reuse, the
  spec's anti-goal (no scraping against a site's terms) rules it out of coax. It could then at most be a
  documented, user-supplied XMLTV from a third-party grabber, like any standalone source.

**Next step (the maintainer's):** read the site's terms of use in a browser (the footer link on the grid page)
and say whether automated use is allowed. Only then is a sample run worth doing, and it would be run as coax
would run it, not by an AI agent, which the site's `robots.txt` bars.

### jef/zap2xml (read on GitHub, Dec 8)

`https://github.com/jef/zap2xml`: MIT, TypeScript, about 370 lines, 137 stars, last push Nov 18, 2026 (release
v2.2.0, July 2025). It turns the same grid into XMLTV. No listings were fetched to check it.

- **Request:** `GET <base>/api/grid` with `lineupId`, `headendId`, `postalCode`, `country`, `timezone`,
  `time`, `timespan=6`, `pref=16,128`, `aid=orbebb`, `device=X`, `userId=-`. 6 hours per request (its comment:
  "Gracenote allows up to 6 hours per request"), up to 360 hours (15 days) per run.
- **How it fetches:** all chunks at once (60 parallel requests for 15 days), a user agent picked at random from
  seven browser strings, a run every 6 hours in Docker, no retry or backoff, one lineup per run.
- **Channel ids:** `<channel id>` is the Gracenote station id (`channelId`, e.g. `19629`), with the call sign
  and channel number as display names and the station logo from `zap2it.tmsimg.com`. A coax channel with a station
  would map by station id exactly, with no name matching.
- **Programme fields:** title, sub-title, short description, rating, `new` / `live` / `premiere` /
  `last-chance` / `previously-shown`, stereo and CC, season and episode (`onscreen`, `common`, `xmltv_ns`),
  `dd_progid` (the TMS id), and a programme image from `zpmc.tmsimg.com/assets/<id>.jpg`, a public address that
  players can load. There are no categories or genres (the grid's `filter` values are not written), and no cast.
  Close to Gracenote quality, and far above open-epg.

### Sample run (pyzap2xml, CC0 commit `4e50ce3`, run by the maintainer, Dec 8 16:03 UTC)

The maintainer ran it once from their own terminal: the antenna lineup (`USA-lineupId-DEFAULT`) for their
postal code, 48 hours, 8 requests one at a time, Los Angeles zone. The output is 7.3 MB with no errors.

| | |
| --- | --- |
| Channels | 201: Bay Area antenna stations and their subchannels, e.g. `19571` KTVUDT, `24344` KQEDDT |
| Programmes | 13,323 |
| Range | Dec 8 12:00 to Dec 10 22:00 UTC (the 48 hours asked for, plus the airing in progress); times in UTC |
| Ids | Gracenote station ids, identical to Channels DVR's (`19571` is KTVUDT in both) |

**Fields per programme:**

| Field | Share |
| --- | --- |
| `dd_progid` (Gracenote program id) | 100% |
| `icon` (public `zpmc.tmsimg.com` image) | 99% |
| `desc` | 91% |
| `previously-shown` | 86% |
| `rating` | 50% |
| season and episode (`onscreen`, `common`, `xmltv_ns`) | 43% |
| `sub-title` | 42% |
| `new` | 13% |
| `live` | 4% |
| `category`, cast | none (the grid does not give them) |

**Accuracy against Channels DVR** (HDHomeRun, all 12 stations, Dec 8 18:00 to 22:00 UTC): **74 of 74 airings
match** on start, stop, title and Gracenote program id. All 19 airings Channels DVR marks New are `new` here
too. The images are Gracenote's own artwork. Here they are 2:3 posters (`_v13_`), where Channels DVR shows
16:9 (`_h9_`). 32 of 74 are the same programme image, and the others are the series' art rather than the
episode's.

**Coverage gap in this version:** it only handles the antenna lineup, because it hard-codes `headendId`. coax's
six channels with a station are all cable networks (ESPN, ESPN2, ESPNews, ESPN8, Fox UHD, FS1 4K), and none of
them are in the antenna lineup. A port needs cable and satellite lineups too: the headend derived from the
lineup id, as jef/zap2xml's `getHeadendId` does, and the postal-code provider list to pick a lineup.

**Verdict:** the same data as Channels DVR's Gracenote guide, to the minute and to the program id, with public
images, for free. With the port's fixes (cable and satellite lineups, up to 14 days, pacing and backoff) it is
the best fallback found. It beats Schedules Direct on cost and open-epg on everything. What it still lacks is
categories, which need the optional per-series detail requests.
