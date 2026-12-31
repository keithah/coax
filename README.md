<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/coax-wordmark-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/brand/coax-wordmark-light.svg">
    <img alt="coax" src="assets/brand/coax-wordmark-light.svg" height="72">
  </picture>
</h1>

> **Not affiliated with Fancy Bits, LLC.** coax is an independent, unofficial project. It is not affiliated with, endorsed by, sponsored by, or supported by Fancy Bits, LLC or Channels DVR. Fancy Bits and Channels DVR will not provide support for coax; please do not contact them about it. Channels DVR is a trademark of Fancy Bits, LLC. All other trademarks and product names are the property of their respective owners and are used here only to describe compatibility.

> [!NOTE]
> **coax has a new maintainer.** coax was created by [@mackid1993](https://github.com/mackid1993), who has
> handed the project to [@keithah](https://github.com/keithah). Keith maintains coax with the original author's
> authorization and is responsible for its code, releases and direction from here on. This repository is the
> official home of coax and carries its complete history. See [Maintainers](#maintainers).

coax is designed specifically for [Channels DVR](https://getchannels.com/). It is a small,
self-hosted IPTV appliance: you give it your IPTV playlists (Xtream Codes logins or M3U URLs), and it gives
your DVR a steady tuner stream for each channel, an M3U with Gracenote station IDs, and an optional XMLTV
guide.

It does one job and is built once: no auto-update, no code downloaded at runtime, no telemetry, no database
server. Everything you set lives in one folder, `./data`.

> **Home network first.** On your LAN and over Tailscale coax asks for no login, unless you turn on *Require
> sign-in at home*. From anywhere else it asks for a user name and password, and the supported way in from outside is a Cloudflare Tunnel (see
> [Remote access](#remote-access)). Your provider passwords are in its config. Never port-forward 7780.

> [!IMPORTANT]
> **coax is built for HLS. Use a source that offers HLS.** Most of what keeps playback smooth depends on it:
> refetching missed video, a full one-minute reserve, and [Smart Standby](#smart-standby) checking every backup
> before switching so a bad one it detects is never shown. coax supports MPEG-TS and every effort has been
> made to make it work well, but on TS these recovery features are heavily reduced: the reserve is about 20 seconds, video lost
> in an outage is gone, and a bad backup can only be judged after viewers have seen it. If your source only
> offers MPEG-TS, you are better off finding one that offers HLS than relying on coax to make up for it. See
> [HLS or MPEG-TS](#hls-or-mpeg-ts) for the full comparison.

## Contents

- [Screenshots](#screenshots)
- [Features](#features)
- [Run it without a VPN](#run-it-without-a-vpn)
- [Run it with a VPN (Gluetun)](#run-it-with-a-vpn-gluetun)
- [Run it without Compose](#run-it-without-compose)
- [First run](#first-run)
- [Settings reference](#settings-reference)
  - [Mail server](#mail-server)
- [How playback stays smooth](#how-playback-stays-smooth)
  - [The reserve](#the-reserve)
  - [Keepalive](#keepalive)
  - [The message on screen](#the-message-on-screen)
  - [Offline placeholders and failover](#offline-placeholders-and-failover)
  - [Shared streams](#shared-streams)
  - [Tuner sharing](#tuner-sharing)
  - [Recovery](#recovery)
  - [Smart Standby](#smart-standby)
- [FastChannels](#fastchannels)
- [HDHomeRun](#hdhomerun)
- [HLS or MPEG-TS](#hls-or-mpeg-ts)
- [Recordings](#recordings)
- [Recordings of protected channels](#recordings-of-protected-channels)
- [Guide](#guide)
- [Sports](#sports)
- [Event channels](#event-channels)
- [Video on demand](#video-on-demand)
- [On demand in Plex](#on-demand-in-plex)
- [On demand in Jellyfin](#on-demand-in-jellyfin)
- [On demand in Emby](#on-demand-in-emby)
- [Live TV in Jellyfin](#live-tv-in-jellyfin)
- [Live TV in Emby](#live-tv-in-emby)
- [Live TV in Kodi](#live-tv-in-kodi)
- [Users](#users)
- [Client apps](#client-apps)
- [GPU transcoding](#gpu-transcoding)
  - [Presets](#presets)
  - [How the GPU is used](#how-the-gpu-is-used)
  - [Refilling the reserve (3% slower)](#refilling-the-reserve-3-slower)
  - [Intel](#intel)
  - [AMD](#amd)
  - [NVIDIA](#nvidia)
  - [Unraid](#unraid)
- [Remote access](#remote-access)
- [Updating](#updating)
- [Data folder](#data-folder)
  - [Automatic cleanup](#automatic-cleanup)
- [Troubleshooting](#troubleshooting)
  - [Check that it's working](#check-that-its-working)
  - [What coax can't fix](#what-coax-cant-fix)
  - [Report a problem](#report-a-problem)
- [Building from source](#building-from-source)
- [Credits](#credits)
- [Acknowledgments](#acknowledgments)
- [Maintainers](#maintainers)
- [Contributing](#contributing)
- [License](#license)

## Screenshots

Channel names, providers and logos below are made up for the demo.

| | |
|---|---|
| ![Channels](assets/screenshots/channels.png) | ![Status](assets/screenshots/status.png) |
| **Channels**: the lineup Channels DVR has, with streams in failover order, guide matching and backups in one pass | **Status**: live channels, transcoding, real-time and reserve, and what coax corrected |
| ![Lineups](assets/screenshots/lineups.png) | ![Providers](assets/screenshots/providers.png) |
| **Lineups**: one Channels DVR source each, added with one click | **Providers**: Xtream or M3U, several lines, group picker |
| ![Logs](assets/screenshots/logs.png) | ![Settings](assets/screenshots/settings.png) |
| **Logs**: live, filterable | **Settings**: addresses, transcoding, Auto-match region, backups |

## Features

- **Xtream Codes and M3U providers**, several side by side, with test connection and scheduled refresh.
- **FastChannels as a provider**: its TVE and FAST channels play without using your IPTV lines, with your IPTV provider as the backup. Each service you sign in to there has its own stream limit. See [FastChannels](#fastchannels).
- **HDHomeRun as a provider**: your antenna channels first, with FastChannels and IPTV as backups. See [HDHomeRun](#hdhomerun).
- **Provider priority**: the order of the Providers page decides which provider's stream plays first and which
  ones back it up (for example HDHomeRun, then FastChannels, then IPTV).
- **Group selection** like Dispatcharr: pick which provider groups to bring in from a searchable checklist.
- **Connection pools**: several lines (logins) per provider, each with its own max streams. A tune takes the
  first stream of the channel that has a free line, across providers.
- **Backup streams per channel**, mixed across providers, with automatic failover in the stream engine (with
  transcoding on, or from an antenna channel) and suggested matches (same name, call sign, or provider guide ID).
- **Shared streams**: viewers of the same stream use one provider line, also from two channels (a network and the game it
  is airing), and whether they came through Channels DVR, Plex or an app. See [Shared streams](#shared-streams).
- **Smart Standby**: switches to a backup only on real trouble, tries the least troubled backup first, blocks
  streams that keep failing for a while (never deletes them), and moves the stream that proves stable ahead of
  the troubled one (to the top when the troubled one was the main stream). Changes appear under the bell with
  Undo. A 4K/UHD feed is never chosen automatically, by failover or for a sports game; one you put on a channel
  by hand still plays there. See [Smart Standby](#smart-standby).
- **Never gives up on a stream.** While Channels DVR is connected, coax keeps recovering: a frozen engine is
  restarted, a stream with no video is retuned (alternating to another free line of the provider when there is one),
  and null packets hold the connection open in between, so a recording keeps going. Streams that failed recently
  are tried last, and each channel's 10-minute health lines are kept in `data/cache/history/`.
- **One-click Add to Channels DVR**: each lineup becomes a Channels DVR source with your choice of guide data,
  numbering and logos. **Automatic sync** pushes every later change to the DVR within seconds and
  downloads the guide when it changes, so you never press *Refresh* in Channels DVR.
- **Channel collections**: switch on any of a lineup's groups and coax keeps a Channels DVR Channel collection with
  its channels, adding and removing them as the group changes. coax never removes a channel you put in a
  collection yourself; switching a group off deletes a collection coax made, unless you added channels of your own
  to it. The Sports page's game channels (group *Sports Events*) get their collection without a switch: coax makes
  it while anything is in the sports guide, keeps it current as games come and go, and adds to yours if you already
  have one by that name.
- **IPTV apps and Plex**: an Xtream Codes login for TiviMate and similar apps, and each lineup as an HDHomeRun
  tuner for Plex Live TV. See [Settings reference](#settings-reference).
- **Gracenote guide data** through Channels DVR's own station search, with one-click suggestions and a
  *Deep search* for names that are hard to find, or **XMLTV** from your provider. Channels with no programs of
  their own can be filled from Plex's guide for Kodi, Jellyfin and other players (*Plex guide data*).
- **A Guide page** to find where something is on: one grid and one search across your channels, Channels DVR and
  your providers, with a stream you find there added as a channel or a backup on the spot. See [Guide](#guide).
- **Guide data for event channels**: the numbered sports and PPV channels whose name changes with each game
  ("NHL 01: Devils vs. Golden Knights @ 30 Oct 06:00 PM ET") get a real, recordable airing, matched to the
  game's Gracenote listing in Channels DVR when your guide has it, else to ESPN's scoreboards. A provider's group
  of event slots or team channels is a source only: its games reach your players as game channels from the
  [Sports](#sports) page. Built on ideas
  from [epg3r](https://github.com/maddox/epg3r) by Jon Maddox and [Teamarr](https://github.com/Pharaoh-Labs/teamarr).
  See [Event channels](#event-channels).
- **Transcoding (recommended)** to one fixed format (1080p or 720p, 60/30/50/25 fps, AAC stereo or Dolby
  Digital 5.1 audio) on Intel or AMD graphics (VAAPI), NVIDIA (NVENC), or the CPU. It is also what makes
  automatic failover possible.
- **Video on demand**: your providers' movies and series in **Plex**, through coax's own Plex server (named
  Coax, in every official Plex app), or in Channels DVR's own library, listed in Movies and TV Shows (so search
  finds them), each labeled with the provider group it came from. Adding a lot of titles to Channels DVR
  makes it slow and unstable (tens of thousands can freeze it), so use Plex, Jellyfin or Emby for big groups. On the **On demand** page you search the
  catalog and pick single movies and shows for Plex, Channels DVR or both, or add a whole group with **Add all**
  and let it keep up with the provider. No transcoding, no remuxing, no ffmpeg: coax only relays the provider's
  file, byte for byte, so it goes through coax's VPN and counts against your provider's lines. Jellyfin and Emby
  work too, with a Movies and a TV Shows library. See [Video on demand](#video-on-demand), [On demand in Plex](#on-demand-in-plex),
  [On demand in Jellyfin](#on-demand-in-jellyfin) and [On demand in Emby](#on-demand-in-emby).
- **Optional VPN** for all provider traffic using Gluetun.
- A web UI with a live Status page: sessions, viewers, line usage, throughput, and the log. Each playing
  channel lists all its streams, with **Switch** to move to another one now, **Disable** to stop using one, and
  a grip to drag them into a new order. **Stop stream** on a channel or an on demand play ends it at once and
  frees its provider line. The sidebar shows the public IP address coax uses, with its country
  and city, so you can see your VPN exit at a glance. The UI works on a phone too.

**User agent.** coax always identifies itself to providers as `TiviMate/5.1.6 (Android 12)`. This is
hard-coded and the same for every provider; it is not a setting.

## Run it without a VPN

You need Docker with Docker Compose on a machine on the same network as your Channels DVR server.

Make a folder named `coax`, save `docker-compose.yml` and `.env` in it, and run `docker compose up -d` there.
The compose file needs no editing; every setting is a variable with a default, so it runs with an empty
`.env`. Portainer users: paste the compose file into a stack and put the variables in its Environment
variables section.

<details>
<summary><code>docker-compose.yml</code></summary>

```yaml
services:
  # GitHub home for this project with setup instructions: https://github.com/keithah/coax
  coax: # This compose file needs no editing. Put your values in .env (or the Environment variables section of Portainer).
    image: ghcr.io/keithah/coax:${TAG:-latest} # latest is the newest release. Set TAG to a version (an image tag) to freeze one
    container_name: ${CONTAINER_NAME:-coax}
    runtime: ${DOCKER_RUNTIME:-runc} # GPU transcoding on NVIDIA only. Set DOCKER_RUNTIME=nvidia. Requires the NVIDIA driver and NVIDIA Container Toolkit on the host
    devices:
      - ${GPU_DEVICE:-/dev/null} # GPU transcoding on Intel or AMD only. Set GPU_DEVICE=/dev/dri. The default /dev/null always exists and does nothing
    ports:
      - ${HOST_PORT:-7780}:7780 # Port for the web UI and the streams. Base URL in coax Settings must use this port
      - 7782:7782 # The same over https, for Settings > Access > Secure address at home. Nothing listens there while that is off. coax gives out addresses with this port, so it cannot be another one: if something else here uses 7782, remove this line
      - ${PLEX_PORT:-32499}:${PLEX_PORT:-32499} # On demand in Plex only: coax's own Plex server. Plex apps connect here. Unused until Plex is switched on in coax Settings
      - 65001:65001/udp # HDHomeRun discovery for an app given coax's address. For apps that find coax by themselves, add docker-compose.discovery.yml (Linux). Apps always ask on 65001, so leave as is
    environment:
      - TZ=${TZ:-Etc/UTC} # Your timezone, for log timestamps and the daily backup, for example America/New_York
      - NVIDIA_VISIBLE_DEVICES=${NVIDIA_VISIBLE_DEVICES:-all} # NVIDIA only. all, or one GPU's UUID. Does nothing unless DOCKER_RUNTIME=nvidia
      - NVIDIA_DRIVER_CAPABILITIES=${NVIDIA_DRIVER_CAPABILITIES:-compute,video,utility} # NVIDIA only. Leave at the default
      - PLEX=${PLEX:-0} # On demand in Plex: 1 = on (also starts the coax-plex container below), 0 = off (the default). Off hides every Plex option in coax
    volumes:
      - ${HOST_DIR:-.}/data:/data # Everything coax keeps (settings, backups, caches) goes in a data folder inside HOST_DIR. Created on first start; coax fixes its ownership itself
      - ${CHANNELS_DVR_IMPORTS:-/dev/null}:/imports # Video on demand only. Set CHANNELS_DVR_IMPORTS to the Imports folder inside Channels DVR's recordings folder. The default /dev/null always exists and leaves video on demand off
      - ${HOST_DIR:-.}/coax-plex/config:/plex-identity:ro # On demand in Plex only: the coax-plex container's config (its certificate and server id), read-only
      - ${HOST_DIR:-.}/coax-plex/control-media:/plex-control # On demand in Plex only: coax makes the two tiny control videos the coax-plex container needs here, on its own
      - ${JELLYFIN_FOLDER:-/dev/null}:/jellyfin # On demand in Jellyfin only. Set JELLYFIN_FOLDER to a folder for coax's .strm files and mount the same folder into Jellyfin (see the README). The default /dev/null always exists and leaves it off
      - ${EMBY_FOLDER:-/dev/null}:/emby # On demand in Emby only. Set EMBY_FOLDER to a folder for coax's .strm files and mount the same folder into Emby (see the README). The default /dev/null always exists and leaves it off
      - ${RECORDINGS_FOLDER:-/dev/null}:/recordings # Recordings of protected channels only. Set RECORDINGS_FOLDER to a folder with room. The default /dev/null always exists and leaves recording off. Outside /data, so backups stay small
    restart: unless-stopped
    networks:
      - default
      - egress # Settings > VPN and WARP only: reaches the endpoint containers of docker-compose.endpoints.yml by name. Unused without them

  # On demand in Plex only. A small official Plex Media Server that gives coax a real Plex identity: it is claimed with your
  # Plex account (Connect to Plex in coax Settings), holds the certificate and checks who may see the titles. It never
  # stores or plays your titles; coax serves them on its own Plex port (PLEX_PORT, 32499).
  # OFF by default: set PLEX=1 in .env and run docker compose up -d to start it. Nothing to uncomment here.
  # Its identity server URL in coax Settings: http://coax-plex:32400 (this compose file's network), or
  # http://<this host's LAN IP>:33400 (or your PLEX_IDENTITY_PORT).
  coax-plex:
    image: plexinc/pms-docker:latest # Not pinned on purpose: it talks to Plex's servers, so take Plex's fixes
    container_name: ${PLEX_CONTAINER_NAME:-coax-plex}
    hostname: Coax # The server's name in Plex. Keep it Coax
    deploy:
      replicas: ${PLEX:-0} # 0 = off (the default), 1 = on. Set PLEX=1 in .env for on demand in Plex
    ports:
      - ${PLEX_IDENTITY_PORT:-33400}:32400 # Its admin address, for coax only: http://<host>:33400. Never forward it to the internet
    environment:
      - TZ=${TZ:-Etc/UTC} # Your timezone
      - ADVERTISE_IP=${ADVERTISE_IP} # Optional. On Connect, coax tells Plex where the apps find it (Base URL's host and the Plex port). Only to override that, for example http://192.168.1.50:32499
      - ALLOWED_NETWORKS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16 # Lets coax claim it (Connect to Plex). coax switches it off once connected, because Plex lets anyone on these networks in without signing in. Leave as is
      - PLEX_CLAIM=${PLEX_CLAIM} # Only if Connect to Plex in coax Settings cannot claim the server: a token from https://www.plex.tv/claim (valid 4 minutes). Empty it again afterwards
      - PLEX_UID=${PLEX_UID:-1000} # Owner of its config files. 1000 is coax's own user, so coax can read the certificate
      - PLEX_GID=${PLEX_GID:-1000} # Group of its config files. 1000 is coax's own group
    volumes:
      - ${HOST_DIR:-.}/coax-plex/config:/config # Its Plex settings, claim and certificate. Created on first start
      - ${HOST_DIR:-.}/coax-plex/control-media:/control-media:ro # The two tiny control videos for the Coax Movies and Coax TV Shows libraries. coax makes them
    restart: unless-stopped

networks:
  # Settings > VPN and WARP only. The network the endpoint containers (docker-compose.endpoints.yml) join, so coax
  # reaches them by name (gluetun-a:1080) and nothing is published to the LAN. Created here, so there is nothing to
  # create or edit by hand; it does nothing until those containers exist. Docker picks its subnet, so it never
  # clashes with another network on this host.
  egress:
    name: ${EGRESS_NETWORK:-coax-egress} # Its name. docker-compose.endpoints.yml must use the same name
```

</details>

<details>
<summary><code>.env</code></summary>

```sh
# =====================================================================================================
# coax settings for docker-compose.yml (coax without a VPN)
# =====================================================================================================
# How to use this file:
#   1. Save it in the same folder as docker-compose.yml and name it exactly .env (with the dot).
#   2. Change the values you need. Every value has a default, so a line you leave empty still works.
#   3. Start coax from that folder with:  docker compose up -d
#   4. Open http://<this-machine>:7780 (or the HOST_PORT you chose) in a browser.
#
# This file only controls the container. Your providers, channels, lineups, guide and transcoding
# are all set in the coax web UI and saved in the data folder, not here.
# After changing this file, run  docker compose up -d  again to apply it.
# =====================================================================================================


# ----- TAG -------------------------------------------------------------------------------------------
# Which coax version to run.
#   latest  = always the newest release; "docker compose pull" picks up updates.
#   a version number (an image tag) freezes coax on that version until you change it.
# Default: latest
TAG=latest


# ----- CONTAINER_NAME --------------------------------------------------------------------------------
# The name Docker gives the coax container (what you see in "docker ps" and in Unraid/Portainer).
# Only change it if you already have a container called coax.
# Default: coax
CONTAINER_NAME=coax


# ----- HOST_PORT -------------------------------------------------------------------------------------
# The port on this machine for the coax web UI and the streams Channels DVR plays.
# The Base URL you enter in coax Settings must use this same port, for example http://192.168.1.10:7780
# Only change it if something else on this machine already uses 7780.
# Default: 7780
HOST_PORT=7780


# ----- HOST_DIR --------------------------------------------------------------------------------------
# The folder on this machine that belongs to coax. Type only the folder, without /data at the end:
# coax adds /data itself and keeps everything there (settings, backups, caches). Examples:
#   Linux:     HOST_DIR=/opt/coax                  ->  files in /opt/coax/data
#   Unraid:    HOST_DIR=/mnt/user/appdata/coax     ->  files in /mnt/user/appdata/coax/data
#   Synology:  HOST_DIR=/volume1/docker/coax       ->  files in /volume1/docker/coax/data
# With PLEX=1 the coax-plex container keeps its files in a coax-plex folder here too.
# Leave it empty to keep coax's files in a data folder next to this file.
# The folder is created on first start, and coax fixes its ownership by itself.
# Back this folder up; it is everything coax knows.
# Default: the folder this file is in (so ./data)
HOST_DIR=


# ----- TZ --------------------------------------------------------------------------------------------
# Your timezone, used for log timestamps and for when the daily backup runs.
# Use a name from this list: https://en.wikipedia.org/wiki/List_of_tz_database_time_zones
# Examples: America/New_York, America/Chicago, America/Denver, America/Los_Angeles, Europe/London
# Default: Etc/UTC
TZ=


# ----- GPU_DEVICE (Intel or AMD graphics) ------------------------------------------------------------
# Lets coax use an Intel or AMD GPU for transcoding (recommended whenever you have one).
#   /dev/dri   = use the Intel or AMD GPU. Then turn on Transcode in coax Settings.
#   empty      = no Intel/AMD GPU. Leave it empty if you have no GPU or an NVIDIA GPU.
# Empty means /dev/null, a harmless placeholder (Docker needs a device that exists).
# Default: /dev/null
GPU_DEVICE=


# ----- DOCKER_RUNTIME (NVIDIA graphics) --------------------------------------------------------------
# Lets coax use an NVIDIA GPU for transcoding.
#   nvidia  = use the NVIDIA GPU. Requires the NVIDIA driver and the NVIDIA Container Toolkit on this
#             machine (on Unraid: the Nvidia Driver plugin). Then turn on Transcode in coax Settings.
#   empty   = Docker's normal runtime (runc). Leave it empty for Intel, AMD or no GPU.
# Do not set both: Intel/AMD uses GPU_DEVICE above, NVIDIA uses this one.
# Default: runc
DOCKER_RUNTIME=


# ----- CHANNELS_DVR_IMPORTS (video on demand) --------------------------------------------------------
# Lets coax put your providers' movies and series into Channels DVR's library (Movies and
# TV Shows). Only needed for that; live TV works without it. See "Video on demand" in the README.
# Type the Imports folder inside Channels DVR's recordings folder, as this machine sees it:
#   1. In the Channels DVR web page, open Settings and find the storage location of your recordings.
#   2. Inside that folder is a folder named Imports (with Movies, TV and Videos in it). Use its full path.
#   3. If Channels DVR runs in Docker, use the folder on this machine that is mapped to that location.
# Examples:
#   Unraid:    CHANNELS_DVR_IMPORTS=/mnt/user/TV/DVR/Imports
#   Synology:  CHANNELS_DVR_IMPORTS=/volume1/TV/DVR/Imports
# Channels DVR on another machine: share its Imports folder over the network, mount the share on this
# machine, and use the mount's path. coax only writes inside Imports/Movies/.coax and Imports/TV/.coax.
# Empty means /dev/null, a harmless placeholder (Docker needs a path that exists) that leaves it off.
# Default: /dev/null
CHANNELS_DVR_IMPORTS=


# ----- PLEX (on demand in Plex) ----------------------------------------------------------------------
# Lets coax show your providers' movies and series in Plex, as its own Plex server named Coax. Only
# needed for that; live TV and Channels DVR work without it. See "On demand in Plex" in the README.
#   1  = also start the coax-plex container: a small official Plex Media Server that gives coax its
#        Plex identity. It never stores or plays your titles; coax serves them on PLEX_PORT.
#   0  = no Plex: the coax-plex container is not started and coax hides every Plex option.
# After PLEX=1, run  docker compose up -d , then in coax Settings switch Plex on, save and press
# Connect to Plex: coax claims the server for your Plex account and tells Plex where the apps find it.
# Default: 0
PLEX=0


# ----- PLEX_PORT (on demand in Plex) -----------------------------------------------------------------
# The port where the Plex apps reach coax's Plex server, the same number on this machine and inside coax.
# If you change it, type the same port as Port in coax Settings > Outputs > Plex.
# Default: 32499
PLEX_PORT=32499


# ----- PLEX_IDENTITY_PORT (on demand in Plex) --------------------------------------------------------
# The port on this machine for the coax-plex container's admin address. Only coax uses it.
# In coax Settings the identity server URL is http://coax-plex:32400, or
# http://<this machine's LAN IP>:33400 (with this port).
# Never forward it to the internet.
# Default: 33400
PLEX_IDENTITY_PORT=33400


# ----- ADVERTISE_IP (on demand in Plex, optional) ----------------------------------------------------
# Leave it empty: on Connect, coax tells Plex where the apps find it (Base URL's host and the Plex
# port). Only to override that, the full address, for example http://192.168.1.50:32499
# Default: empty
ADVERTISE_IP=


# ----- PLEX_CLAIM (on demand in Plex) ----------------------------------------------------------------
# Only if Connect to Plex in coax Settings cannot claim the server: a claim token from
# https://www.plex.tv/claim (valid 4 minutes). Start coax-plex once with it, then empty it again.
# Default: empty
PLEX_CLAIM=


# ----- JELLYFIN_FOLDER (on demand in Jellyfin) -------------------------------------------------------
# Lets coax show your providers' movies and series in Jellyfin. Only needed for that; live TV works
# without it. See "On demand in Jellyfin" in the README.
# A shared folder: coax writes its .strm files here, in a Movies and a TV Shows folder, and Jellyfin reads them.
# Mount the same folder into your Jellyfin container too (read-only is enough), at the path you type
# as "Folder (Jellyfin)" in coax Settings (/media/coax unless changed). Examples:
#   Linux:     JELLYFIN_FOLDER=/opt/coax-jellyfin
#   Unraid:    JELLYFIN_FOLDER=/mnt/user/appdata/coax-jellyfin
# Empty means /dev/null, a harmless placeholder (Docker needs a path that exists) that leaves it off.
# Default: /dev/null
JELLYFIN_FOLDER=


# ----- EMBY_FOLDER (on demand in Emby) ---------------------------------------------------------------
# Lets coax show your providers' movies and series in Emby. Only needed for that; live TV works
# without it. See "On demand in Emby" in the README.
# A shared folder: coax writes its .strm files here, in a Movies and a TV Shows folder, and Emby reads them.
# Mount the same folder into your Emby container too (read-only is enough), at the path you type
# as "Folder (Emby)" in coax Settings (/media/coax unless changed). Examples:
#   Linux:     EMBY_FOLDER=/opt/coax-emby
#   Unraid:    EMBY_FOLDER=/mnt/user/appdata/coax-emby
# Empty means /dev/null, a harmless placeholder (Docker needs a path that exists) that leaves it off.
# Default: /dev/null
EMBY_FOLDER=


# ----- RECORDINGS_FOLDER (recordings of protected channels) -------------------------------------------
# Where coax saves recordings of protected (DRM) channels. Only needed for that; live TV works
# without it. See "Recordings of protected channels" in the README.
# Give it a folder with room. coax takes over an empty folder Docker created for it. A folder that
# already holds something must be owned by user 1000 (coax) or be writable by its group, which cannot
# be root. It is outside coax's data folder, so backups stay small.
# Empty means /dev/null, a harmless placeholder (Docker needs a path that exists) that leaves it off.
# Default: /dev/null
RECORDINGS_FOLDER=


# ----- EGRESS_NETWORK (Settings > VPN and WARP) ------------------------------------------------------
# The name of the network coax creates for the VPN and WARP endpoint containers of
# docker-compose.endpoints.yml. It does nothing until those containers exist. Change it only if the name is
# taken, and then set the same name in the endpoints' own .env.
# Default: coax-egress
EGRESS_NETWORK=


# ----- COMPOSE_FILE (HDHomeRun discovery, Linux only) ------------------------------------------------
# Lets Plex and other HDHomeRun apps find coax by themselves, like real HDHomeRun hardware. Without it
# they find coax only when you type its address. Save docker-compose.discovery.yml next to
# docker-compose.yml, remove the # in front of the line below, and set DISCOVERY_PARENT and
# DISCOVERY_BROADCAST. Every docker compose command in this folder then uses both files. Needs Linux
# (not Docker Desktop on a Mac or Windows). Keep it commented out otherwise: an empty COMPOSE_FILE stops
# docker compose. Portainer stacks and Unraid's Compose Manager ignore it (see the README).
#COMPOSE_FILE=docker-compose.yml:docker-compose.discovery.yml


# ----- DISCOVERY_PARENT (HDHomeRun discovery, Linux only) --------------------------------------------
# The host's network card on your LAN, for docker-compose.discovery.yml. "ip route" shows it after "dev"
# on the default line, for example eth0 or enp3s0. Unused without that file.
# Default: none
DISCOVERY_PARENT=


# ----- DISCOVERY_BROADCAST (HDHomeRun discovery, Linux only) -----------------------------------------
# Your LAN's broadcast address, for docker-compose.discovery.yml. Copy it, do not work it out:
# "ip -4 addr show eth0" (your DISCOVERY_PARENT card) prints it after "brd", for example 192.168.1.255.
# coax's listen-only card takes it as its only address, so it hears the searches of apps on a Mac too.
# The card never answers ARP, so a wrong value cannot take another device's address; discovery just
# stays off. Unused without that file.
# Default: none
DISCOVERY_BROADCAST=
```

</details>

| Variable | Default | What it does |
| --- | --- | --- |
| `TAG` | `latest` | Image version. `latest` is the newest release; set a release number to freeze one. |
| `CONTAINER_NAME` | `coax` | Container name. |
| `HOST_PORT` | `7780` | Port for the web UI and the streams. Base URL in coax Settings must use it. |
| `HOST_DIR` | the compose folder | The folder for coax on the host, without `/data` (for example `/opt/coax`, `/mnt/user/appdata/coax` on Unraid, `/volume1/docker/coax` on Synology). coax keeps everything in a `data` folder inside it. |
| `TZ` | `Etc/UTC` | Your timezone, for log timestamps and the daily backup. |
| `GPU_DEVICE`, `DOCKER_RUNTIME` | `/dev/null`, `runc` | GPU transcoding. See [GPU transcoding](#gpu-transcoding). |
| `CHANNELS_DVR_IMPORTS` | `/dev/null` (off) | Channels DVR's Imports folder, for your providers' movies and series. See [Video on demand](#video-on-demand). |
| `PLEX` | `0` (off) | `1` also starts the `coax-plex` container. See [On demand in Plex](#on-demand-in-plex). |
| `ADVERTISE_IP` | empty | Optional. Overrides the address Plex apps are given for coax (coax sets it itself on Connect). |
| `PLEX_PORT`, `PLEX_IDENTITY_PORT` | `32499`, `33400` | The port Plex apps use for coax, and the `coax-plex` admin page. |
| `PLEX_CLAIM` | empty | A claim token from [plex.tv/claim](https://www.plex.tv/claim), only if Connect to Plex in coax Settings cannot claim the server. |
| `JELLYFIN_FOLDER` | `/dev/null` (off) | The folder for coax's `.strm` files, mounted into Jellyfin too. See [On demand in Jellyfin](#on-demand-in-jellyfin). |
| `COMPOSE_FILE`, `DISCOVERY_PARENT`, `DISCOVERY_BROADCAST` | unset, empty, empty | Optional, Linux only. HDHomeRun discovery: see below. |


**HDHomeRun discovery (optional, Linux only).** Apps look for HDHomeRun tuners two ways: a broadcast on UDP port
65001, which every HDHomeRun app sends, and SSDP (UDP 1900), the UPnP search Plex also sends. On Docker's bridge
network neither works: the broadcast reaches coax but its answer is lost on the way back, and the SSDP search never
reaches coax. So the apps list coax only when you type its address. `docker-compose.discovery.yml` fixes that: it
gives coax a second, listen-only network card on your LAN (macvlan) whose only address is your LAN's broadcast
address. That way it hears every kind of search, to 255.255.255.255 (apps on Linux and Windows), to the LAN's
broadcast address (apps on a Mac) and to the SSDP group, takes no free address on your LAN and changes no other
connection: the answer goes out the normal way, from the host's address. Save it next to `docker-compose.yml`, and
in `.env` remove the `#` in front of `COMPOSE_FILE=docker-compose.yml:docker-compose.discovery.yml`, set
`DISCOVERY_PARENT` to the host's LAN card (`ip route` shows it after `dev` on the default line, for example `eth0`)
and `DISCOVERY_BROADCAST` to the LAN's broadcast address (`ip -4 addr show eth0` prints it after `brd`, for example
`192.168.1.255`). Then `docker compose up -d`. If you keep a `docker-compose.override.yml`, add it to
`COMPOSE_FILE` too. With a VPN, use `docker-compose.vpn-discovery.yml` instead (see
[Run it with a VPN](#run-it-with-a-vpn-gluetun)).

The same discovery interface carries mDNS (DNS-SD) on UDP port 5353, which the Kodi add-on and coax's [client apps](#client-apps) use
to find coax as `_coax._tcp.local`. On Docker's bridge or a VPN network, multicast does not reach coax, so automatic
discovery needs one of those discovery compose files. Without it, set coax's address by hand in Kodi or the app.

A tool that names the compose file itself ignores `COMPOSE_FILE`, so the file goes in by hand there, with
`DISCOVERY_PARENT` and `DISCOVERY_BROADCAST` set in the tool's environment variables:

- **Unraid's Compose Manager:** paste the whole file into the stack's override file (*Edit Stack*, then the
  override). If the override already has lines, merge the file's `services: coax:` lines into it.
- **Portainer:** for a stack from a Git repository, add the file under *Additional paths*. For a stack typed into
  the web editor, merge the file's `services: coax:` lines into coax's service and add its `networks:` section.

**Channels DVR searches for HDHomeRun tuners too.** coax never answers the Channels DVR set in Settings: it already
reaches coax through its own M3U source, and an HDHomeRun source would list every channel twice, without coax's
Gracenote stations and guide. A second Channels DVR that coax does not know may still list coax as a tuner in its
Sources: remove that source there.

Where it cannot work, type coax's address in the app instead:

- **Docker Desktop on a Mac or Windows:** macvlan needs Linux. Docker Desktop runs containers in a hidden virtual
  machine, so no card of coax's is ever on your LAN.
- **A host with a macvlan or ipvlan network for the whole LAN** (Unraid's custom `br0` network, for example):
  Docker refuses a second network inside the same range ("Pool overlaps with other one on this address space").
- **An app on the same machine as coax:** a macvlan card does not hear its own host.

The card answers no ARP and announces nothing; the one thing it sends is the usual IGMP join for the SSDP group.
Tested on Docker 29, with apps on Linux and a Mac finding coax, with and without the VPN. Not tested yet:

- Plex actually adding coax this way (Plex sends the searches and coax answers them, but setup was not run).
- An app on Windows.
- Networks whose switches filter multicast (IGMP snooping), where SSDP may not reach coax while UDP 65001 still does.
- Older Docker or Docker Compose versions.
- Unraid's Compose Manager and Portainer.
- A Channels DVR on another machine being ignored.

<details>
<summary><code>docker-compose.discovery.yml</code></summary>

```yaml
# HDHomeRun discovery for docker-compose.yml (coax without a VPN), on Linux hosts.
#
# Plex and other HDHomeRun apps look for tuners with a broadcast on UDP port 65001. On Docker's bridge network the
# broadcast reaches coax but its answer is lost on the way back, so apps never list coax by themselves (typing
# coax's address still works without this file). This file gives coax a second, listen-only network card on your
# LAN (macvlan) that hears the searches, the UDP 65001 one real tuners answer and SSDP (UDP 1900); the answer goes
# out the normal way, from the host's address.
#
# The card's only address is your LAN's broadcast address, as a single address (/32), so it hears searches sent
# to 255.255.255.255 (apps on Linux and Windows), to the LAN's broadcast address (apps on a Mac) and to the SSDP
# group. It takes no free address on your LAN, adds no route to it, never answers ARP, and every other connection
# to coax keeps using the published ports. The Channels DVR set in coax Settings is never answered (it has coax
# by M3U already).
#
# Use it by naming both files in .env (see COMPOSE_FILE, DISCOVERY_PARENT and DISCOVERY_BROADCAST in
# .env.example), then run docker compose up -d as usual. macvlan needs Linux: not Docker Desktop on a Mac or
# Windows. This file needs no editing.

services:
  coax:
    networks:
      discovery:
        ipv4_address: ${DISCOVERY_BROADCAST:?set DISCOVERY_BROADCAST to your LAN's broadcast address, for example 192.168.1.255 (ip -4 addr shows it after brd)}
        driver_opts:
          com.docker.network.endpoint.sysctls: net.ipv4.conf.IFNAME.arp_ignore=8 # Listen-only, this card only: never answer ARP, so even a mistyped DISCOVERY_BROADCAST cannot take a device's address
    sysctls:
      - net.ipv4.conf.all.rp_filter=2 # The answer leaves by another card than the question came in on; a strict host default would drop the question

networks:
  discovery:
    driver: macvlan
    driver_opts:
      parent: ${DISCOVERY_PARENT:?set DISCOVERY_PARENT to the host network card on your LAN, for example eth0} # The host's LAN card (ip route shows it after "dev" on the default line)
      com.docker.network.advertise_addr_nmsgs: "0" # Never announce the address on the LAN when coax starts
    ipam:
      config:
        - subnet: ${DISCOVERY_BROADCAST:?set DISCOVERY_BROADCAST to your LAN's broadcast address, for example 192.168.1.255 (ip -4 addr shows it after brd)}/32 # One address and no gateway: coax's traffic keeps its normal route
```

</details>

Open `http://<this-host>:7780` and continue with [First run](#first-run).

Docker creates the data folder on first start. If it ends up owned by root, coax fixes that itself: the
container starts as root only long enough to `chown` `/data` to uid 1000, then runs coax as uid 1000.

## Run it with a VPN (Gluetun)

`docker-compose.vpn.yml` runs [Gluetun](https://github.com/qdm12/gluetun) (MIT license, by qdm12) on its
`latest` tag and puts coax in Gluetun's network, so all of coax's traffic (provider logins, playlists,
guides, streams) goes through your VPN. If the tunnel drops, Gluetun blocks traffic rather than leaking it,
and streams stop until it reconnects.

Make a folder named `coax`, save `docker-compose.vpn.yml` and `.env` in it, fill in `.env`, keep it private
(`chmod 600 .env`), and run `docker compose -f docker-compose.vpn.yml up -d` there. The compose file needs no
editing.

<details>
<summary><code>docker-compose.vpn.yml</code></summary>

```yaml
services:
  # GitHub home for this project with setup instructions: https://github.com/keithah/coax
  # Gluetun (https://github.com/qdm12/gluetun, MIT) carries all of coax's traffic through your VPN. Its setup guide: https://github.com/qdm12/gluetun-wiki
  # This compose file needs no editing. Put your values in .env (or the Environment variables section of Portainer).
  gluetun:
    image: qmcgaw/gluetun:latest # Not pinned on purpose: Gluetun is your VPN and firewall, so take its security fixes
    container_name: ${VPN_CONTAINER_NAME:-coax-gluetun}
    cap_add:
      - NET_ADMIN
    devices:
      - /dev/net/tun:/dev/net/tun
    ports:
      - ${HOST_PORT:-7780}:7780 # coax shares Gluetun's network, so coax's port is published here. Base URL in coax Settings must use this port
      - 7782:7782 # The same over https, published here for the same reason, for Settings > Access > Secure address at home. Nothing listens there while that is off. coax gives out addresses with this port, so it cannot be another one: if something else here uses 7782, remove this line
      - ${PLEX_PORT:-32499}:${PLEX_PORT:-32499} # On demand in Plex only: coax's own Plex server, published here for the same reason. LAN traffic from the Plex apps, not VPN traffic. Unused until Plex is switched on in coax Settings
      - 65001:65001/udp # HDHomeRun discovery, published here for the same reason, for an app given coax's address. For apps that find coax by themselves, add docker-compose.vpn-discovery.yml (Linux). Apps always ask on 65001, so leave as is
    environment:
      # ── Your LAN ────────────────────────────────────────────────────────────
      - FIREWALL_OUTBOUND_SUBNETS=${LAN_SUBNETS:?set LAN_SUBNETS in .env} # Your LAN, for example 192.168.1.0/24, so coax can reach Channels DVR. Required
      - FIREWALL_INPUT_PORTS=7780,7782,${PLEX_PORT:-32499},65001 # Lets your LAN in: 7780 for coax's web UI and streams, 7782 for HTTPS, PLEX_PORT (32499) for coax's Plex server, 65001 for HDHomeRun discovery. LAN traffic (Channels DVR, browsers, the Plex apps), not VPN traffic. Leave as is
      # ── VPN ─────────────────────────────────────────────────────────────────
      # Set VPN_SERVICE_PROVIDER and VPN_TYPE, then the values your provider's page lists:
      # https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers. Leave the rest empty; Gluetun ignores empty values.
      - VPN_SERVICE_PROVIDER=${VPN_SERVICE_PROVIDER:?set VPN_SERVICE_PROVIDER in .env} # Your VPN, as named on its Gluetun page: mullvad, protonvpn, nordvpn, surfshark, private internet access, windscribe, ... Required
      - VPN_TYPE=${VPN_TYPE} # openvpn or wireguard. Empty means openvpn. Not every provider supports wireguard
      # OpenVPN
      - OPENVPN_USER=${OPENVPN_USER} # Your provider's OpenVPN or service username (often not your account login; see its Gluetun page)
      - OPENVPN_PASSWORD=${OPENVPN_PASSWORD} # Your provider's OpenVPN or service password
      - OPENVPN_PROTOCOL=${OPENVPN_PROTOCOL} # udp or tcp. Empty means udp
      # WireGuard
      - WIREGUARD_PRIVATE_KEY=${WIREGUARD_PRIVATE_KEY} # [Interface] PrivateKey from your provider's WireGuard config
      - WIREGUARD_ADDRESSES=${WIREGUARD_ADDRESSES} # [Interface] Address, for example 10.64.12.34/32. Needed by most providers
      - WIREGUARD_PRESHARED_KEY=${WIREGUARD_PRESHARED_KEY} # [Peer] PresharedKey. Only if your provider uses one
      - WIREGUARD_PUBLIC_KEY=${WIREGUARD_PUBLIC_KEY} # [Peer] PublicKey. Only for VPN_SERVICE_PROVIDER=custom (a VPN Gluetun has no page for)
      - WIREGUARD_ENDPOINT_IP=${WIREGUARD_ENDPOINT_IP} # [Peer] Endpoint IP. Only for custom. Must be an IP address, not a hostname
      - WIREGUARD_ENDPOINT_PORT=${WIREGUARD_ENDPOINT_PORT} # [Peer] Endpoint port. Only for custom, or if your provider's page asks for it
      # DNS through the VPN (OpenVPN and WireGuard). Set both to use your VPN provider's DNS server, so lookups stay in the tunnel
      - DNS_UPSTREAM_RESOLVER_TYPE=${DNS_UPSTREAM_RESOLVER_TYPE} # plain to use DNS_UPSTREAM_PLAIN_ADDRESSES. Empty means Gluetun's encrypted DNS (DNS over TLS to Cloudflare)
      - DNS_UPSTREAM_PLAIN_ADDRESSES=${DNS_UPSTREAM_PLAIN_ADDRESSES} # Your VPN provider's DNS server WITH the port, IP:53, for example 10.255.255.1:53. Gluetun refuses a bare IP. Never a LAN address: that leaks DNS outside the tunnel
      # Gluetun's DNS content filters, off on purpose: their block lists can block IPTV provider, guide and logo domains, which breaks playback
      - BLOCK_MALICIOUS=${BLOCK_MALICIOUS:-off} # Malware and phishing block list. Gluetun's own default is on; coax turns it off because it can block IPTV hosts
      - BLOCK_SURVEILLANCE=${BLOCK_SURVEILLANCE:-off} # Tracking and telemetry block list
      - BLOCK_ADS=${BLOCK_ADS:-off} # Ad block list. Can block ad-inserted (SSAI) streams and some guide and logo servers
      # Server choice (optional). Comma separated; the names are on your provider's Gluetun page
      - SERVER_COUNTRIES=${SERVER_COUNTRIES} # For example Netherlands
      - SERVER_REGIONS=${SERVER_REGIONS} # For example Europe
      - SERVER_CITIES=${SERVER_CITIES} # For example Amsterdam
      - SERVER_HOSTNAMES=${SERVER_HOSTNAMES} # One exact server, for example nl-ams-wg-001
      - TZ=${TZ:-Etc/UTC} # Your timezone, for Gluetun's log timestamps
    restart: unless-stopped

  coax:
    image: ghcr.io/keithah/coax:${TAG:-latest} # latest is the newest release. Set TAG to a version (an image tag) to freeze one
    container_name: ${CONTAINER_NAME:-coax}
    network_mode: service:gluetun # All of coax's traffic goes through Gluetun. No ports here; they are on the gluetun service
    depends_on:
      - gluetun
    runtime: ${DOCKER_RUNTIME:-runc} # GPU transcoding on NVIDIA only. Set DOCKER_RUNTIME=nvidia. Requires the NVIDIA driver and NVIDIA Container Toolkit on the host
    devices:
      - ${GPU_DEVICE:-/dev/null} # GPU transcoding on Intel or AMD only. Set GPU_DEVICE=/dev/dri. The default /dev/null always exists and does nothing
    environment:
      - TZ=${TZ:-Etc/UTC} # Your timezone, for log timestamps and the daily backup, for example America/New_York
      - NVIDIA_VISIBLE_DEVICES=${NVIDIA_VISIBLE_DEVICES:-all} # NVIDIA only. all, or one GPU's UUID. Does nothing unless DOCKER_RUNTIME=nvidia
      - NVIDIA_DRIVER_CAPABILITIES=${NVIDIA_DRIVER_CAPABILITIES:-compute,video,utility} # NVIDIA only. Leave at the default
      - PLEX=${PLEX:-0} # On demand in Plex: 1 = on (also starts the coax-plex container below), 0 = off (the default). Off hides every Plex option in coax
    volumes:
      - ${HOST_DIR:-.}/data:/data # Everything coax keeps (settings, backups, caches) goes in a data folder inside HOST_DIR. Created on first start; coax fixes its ownership itself
      - ${CHANNELS_DVR_IMPORTS:-/dev/null}:/imports # Video on demand only. Set CHANNELS_DVR_IMPORTS to the Imports folder inside Channels DVR's recordings folder. The default /dev/null always exists and leaves video on demand off
      - ${HOST_DIR:-.}/coax-plex/config:/plex-identity:ro # On demand in Plex only: the coax-plex container's config (its certificate and server id), read-only
      - ${HOST_DIR:-.}/coax-plex/control-media:/plex-control # On demand in Plex only: coax makes the two tiny control videos the coax-plex container needs here, on its own
      - ${JELLYFIN_FOLDER:-/dev/null}:/jellyfin # On demand in Jellyfin only. Set JELLYFIN_FOLDER to a folder for coax's .strm files and mount the same folder into Jellyfin (see the README). The default /dev/null always exists and leaves it off
      - ${EMBY_FOLDER:-/dev/null}:/emby # On demand in Emby only. Set EMBY_FOLDER to a folder for coax's .strm files and mount the same folder into Emby (see the README). The default /dev/null always exists and leaves it off
      - ${RECORDINGS_FOLDER:-/dev/null}:/recordings # Recordings of protected channels only. Set RECORDINGS_FOLDER to a folder with room. The default /dev/null always exists and leaves recording off. Outside /data, so backups stay small
    restart: unless-stopped

  # On demand in Plex only. A small official Plex Media Server that gives coax a real Plex identity: it is claimed with your
  # Plex account (Connect to Plex in coax Settings), holds the certificate and checks who may see the titles. It never
  # stores or plays your titles; coax serves them on its own Plex port (PLEX_PORT, 32499).
  # OFF by default: set PLEX=1 in .env and run docker compose up -d to start it. Nothing to uncomment here.
  # In this VPN file it does NOT go through Gluetun: it sits on its own network and talks only to Plex's servers
  # (plex.tv); your IPTV provider never sees it. Plex's servers see your home address, as with any Plex server.
  # coax lives inside Gluetun's network, so its identity server URL in coax Settings is
  # http://<this host's LAN IP>:33400 (or your PLEX_IDENTITY_PORT).
  coax-plex:
    image: plexinc/pms-docker:latest # Not pinned on purpose: it talks to Plex's servers, so take Plex's fixes
    container_name: ${PLEX_CONTAINER_NAME:-coax-plex}
    hostname: Coax # The server's name in Plex. Keep it Coax
    deploy:
      replicas: ${PLEX:-0} # 0 = off (the default), 1 = on. Set PLEX=1 in .env for on demand in Plex
    ports:
      - ${PLEX_IDENTITY_PORT:-33400}:32400 # Its admin address, for coax only: http://<host>:33400. Never forward it to the internet
    environment:
      - TZ=${TZ:-Etc/UTC} # Your timezone
      - ADVERTISE_IP=${ADVERTISE_IP} # Optional. On Connect, coax tells Plex where the apps find it (Base URL's host and the Plex port). Only to override that, for example http://192.168.1.50:32499
      - ALLOWED_NETWORKS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16 # Lets coax claim it (Connect to Plex). coax switches it off once connected, because Plex lets anyone on these networks in without signing in. Leave as is
      - PLEX_CLAIM=${PLEX_CLAIM} # Only if Connect to Plex in coax Settings cannot claim the server: a token from https://www.plex.tv/claim (valid 4 minutes). Empty it again afterwards
      - PLEX_UID=${PLEX_UID:-1000} # Owner of its config files. 1000 is coax's own user, so coax can read the certificate
      - PLEX_GID=${PLEX_GID:-1000} # Group of its config files. 1000 is coax's own group
    volumes:
      - ${HOST_DIR:-.}/coax-plex/config:/config # Its Plex settings, claim and certificate. Created on first start
      - ${HOST_DIR:-.}/coax-plex/control-media:/control-media:ro # The two tiny control videos for the Coax Movies and Coax TV Shows libraries. coax makes them
    restart: unless-stopped
```

</details>

<details>
<summary><code>.env</code></summary>

```sh
# =====================================================================================================
# coax + Gluetun settings for docker-compose.vpn.yml (coax behind a VPN)
# =====================================================================================================
# How to use this file:
#   1. Save it in the same folder as docker-compose.vpn.yml and name it exactly .env (with the dot).
#   2. Fill in the REQUIRED values (LAN_SUBNETS, VPN_SERVICE_PROVIDER) and the values your VPN needs.
#   3. Keep it private, it holds your VPN keys and passwords:  chmod 600 .env
#   4. Start from that folder with:  docker compose -f docker-compose.vpn.yml up -d
#   5. Open http://<this-machine>:7780 (or the HOST_PORT you chose) in a browser.
#
# Gluetun (https://github.com/qdm12/gluetun) is the VPN container. All of coax's traffic goes through it,
# and if the VPN drops, Gluetun blocks traffic instead of leaking it.
# VPN values left empty are ignored by Gluetun, so only fill in what your VPN provider needs.
# If the stack will not start, run  docker logs coax-gluetun  ; Gluetun says exactly which value is wrong.
#
# This file only controls the containers. Providers, channels, lineups, guide and transcoding are set
# in the coax web UI. After changing this file, run the up -d command again to apply it.
# =====================================================================================================


# #####################################################################################################
# PART 1: coax
# #####################################################################################################

# ----- TAG -------------------------------------------------------------------------------------------
# Which coax version to run.
#   latest  = always the newest release; "docker compose pull" picks up updates.
#   a version number (an image tag) freezes coax on that version until you change it.
# (Gluetun always runs its latest version on purpose, so it keeps getting security fixes.)
# Default: latest
TAG=latest


# ----- CONTAINER_NAME and VPN_CONTAINER_NAME ---------------------------------------------------------
# The names Docker gives the two containers (what you see in "docker ps" and in Unraid/Portainer).
# Only change them if you already have containers with these names.
# Defaults: coax and coax-gluetun
CONTAINER_NAME=coax
VPN_CONTAINER_NAME=coax-gluetun


# ----- HOST_PORT -------------------------------------------------------------------------------------
# The port on this machine for the coax web UI and the streams Channels DVR plays. Because coax lives
# inside Gluetun's network, this port is published on the Gluetun container; that is normal.
# The Base URL you enter in coax Settings must use this same port, for example http://192.168.1.10:7780
# Default: 7780
HOST_PORT=7780


# ----- HOST_DIR --------------------------------------------------------------------------------------
# The folder on this machine that belongs to coax. Type only the folder, without /data at the end:
# coax adds /data itself and keeps everything there (settings, backups, caches). Examples:
#   Linux:     HOST_DIR=/opt/coax                  ->  files in /opt/coax/data
#   Unraid:    HOST_DIR=/mnt/user/appdata/coax     ->  files in /mnt/user/appdata/coax/data
#   Synology:  HOST_DIR=/volume1/docker/coax       ->  files in /volume1/docker/coax/data
# With PLEX=1 the coax-plex container keeps its files in a coax-plex folder here too.
# Leave it empty to keep coax's files in a data folder next to this file.
# The folder is created on first start, and coax fixes its ownership by itself. Back it up.
# Default: the folder this file is in (so ./data)
HOST_DIR=


# ----- TZ --------------------------------------------------------------------------------------------
# Your timezone, used by both containers for log timestamps and by coax for the daily backup.
# Use a name from this list: https://en.wikipedia.org/wiki/List_of_tz_database_time_zones
# Examples: America/New_York, America/Chicago, America/Denver, America/Los_Angeles, Europe/London
# Default: Etc/UTC
TZ=


# ----- GPU_DEVICE (Intel or AMD graphics) ------------------------------------------------------------
# Lets coax use an Intel or AMD GPU for transcoding (recommended whenever you have one).
#   /dev/dri   = use the Intel or AMD GPU. Then turn on Transcode in coax Settings.
#   empty      = no Intel/AMD GPU. Leave it empty if you have no GPU or an NVIDIA GPU.
# Empty means /dev/null, a harmless placeholder (Docker needs a device that exists).
# Default: /dev/null
GPU_DEVICE=


# ----- DOCKER_RUNTIME (NVIDIA graphics) --------------------------------------------------------------
# Lets coax use an NVIDIA GPU for transcoding.
#   nvidia  = use the NVIDIA GPU. Requires the NVIDIA driver and the NVIDIA Container Toolkit on this
#             machine (on Unraid: the Nvidia Driver plugin). Then turn on Transcode in coax Settings.
#   empty   = Docker's normal runtime (runc). Leave it empty for Intel, AMD or no GPU.
# Do not set both: Intel/AMD uses GPU_DEVICE above, NVIDIA uses this one.
# Default: runc
DOCKER_RUNTIME=


# ----- CHANNELS_DVR_IMPORTS (video on demand) --------------------------------------------------------
# Lets coax put your providers' movies and series into Channels DVR's library (Movies and
# TV Shows). Only needed for that; live TV works without it. See "Video on demand" in the README.
# Type the Imports folder inside Channels DVR's recordings folder, as this machine sees it:
#   1. In the Channels DVR web page, open Settings and find the storage location of your recordings.
#   2. Inside that folder is a folder named Imports (with Movies, TV and Videos in it). Use its full path.
#   3. If Channels DVR runs in Docker, use the folder on this machine that is mapped to that location.
# Examples:
#   Unraid:    CHANNELS_DVR_IMPORTS=/mnt/user/TV/DVR/Imports
#   Synology:  CHANNELS_DVR_IMPORTS=/volume1/TV/DVR/Imports
# Channels DVR on another machine: share its Imports folder over the network, mount the share on this
# machine, and use the mount's path. coax only writes inside Imports/Movies/.coax and Imports/TV/.coax.
# Empty means /dev/null, a harmless placeholder (Docker needs a path that exists) that leaves it off.
# Default: /dev/null
CHANNELS_DVR_IMPORTS=


# ----- PLEX (on demand in Plex) ----------------------------------------------------------------------
# Lets coax show your providers' movies and series in Plex, as its own Plex server named Coax. Only
# needed for that; live TV and Channels DVR work without it. See "On demand in Plex" in the README.
#   1  = also start the coax-plex container: a small official Plex Media Server that gives coax its
#        Plex identity. It never stores or plays your titles; coax serves them on PLEX_PORT.
#   0  = no Plex: the coax-plex container is not started and coax hides every Plex option.
# After PLEX=1, run  docker compose up -d , then in coax Settings switch Plex on, save and press
# Connect to Plex: coax claims the server for your Plex account and tells Plex where the apps find it.
# Default: 0
PLEX=0


# ----- PLEX_PORT (on demand in Plex) -----------------------------------------------------------------
# The port where the Plex apps reach coax's Plex server, the same number on this machine and inside coax.
# Because coax lives inside Gluetun's network, this port is published on the Gluetun container and
# allowed in its firewall. That is LAN traffic from the Plex apps, not VPN traffic.
# If you change it, type the same port as Port in coax Settings > Outputs > Plex.
# Default: 32499
PLEX_PORT=32499


# ----- PLEX_IDENTITY_PORT (on demand in Plex) --------------------------------------------------------
# The port on this machine for the coax-plex container's admin address. Only coax uses it.
# coax lives inside Gluetun's network, so in coax Settings the identity server URL is
# http://<this machine's LAN IP>:33400 (with this port).
# Never forward it to the internet.
# Default: 33400
PLEX_IDENTITY_PORT=33400


# ----- ADVERTISE_IP (on demand in Plex, optional) ----------------------------------------------------
# Leave it empty: on Connect, coax tells Plex where the apps find it (Base URL's host and the Plex
# port). Only to override that, the full address, for example http://192.168.1.50:32499
# Default: empty
ADVERTISE_IP=


# ----- PLEX_CLAIM (on demand in Plex) ----------------------------------------------------------------
# Only if Connect to Plex in coax Settings cannot claim the server: a claim token from
# https://www.plex.tv/claim (valid 4 minutes). Start coax-plex once with it, then empty it again.
# Default: empty
PLEX_CLAIM=


# ----- JELLYFIN_FOLDER (on demand in Jellyfin) -------------------------------------------------------
# Lets coax show your providers' movies and series in Jellyfin. Only needed for that; live TV works
# without it. See "On demand in Jellyfin" in the README.
# A shared folder: coax writes its .strm files here, in a Movies and a TV Shows folder, and Jellyfin reads them.
# Mount the same folder into your Jellyfin container too (read-only is enough), at the path you type
# as "Folder (Jellyfin)" in coax Settings (/media/coax unless changed). Examples:
#   Linux:     JELLYFIN_FOLDER=/opt/coax-jellyfin
#   Unraid:    JELLYFIN_FOLDER=/mnt/user/appdata/coax-jellyfin
# Empty means /dev/null, a harmless placeholder (Docker needs a path that exists) that leaves it off.
# Default: /dev/null
JELLYFIN_FOLDER=


# ----- EMBY_FOLDER (on demand in Emby) ---------------------------------------------------------------
# Lets coax show your providers' movies and series in Emby. Only needed for that; live TV works
# without it. See "On demand in Emby" in the README.
# A shared folder: coax writes its .strm files here, in a Movies and a TV Shows folder, and Emby reads them.
# Mount the same folder into your Emby container too (read-only is enough), at the path you type
# as "Folder (Emby)" in coax Settings (/media/coax unless changed). Examples:
#   Linux:     EMBY_FOLDER=/opt/coax-emby
#   Unraid:    EMBY_FOLDER=/mnt/user/appdata/coax-emby
# Empty means /dev/null, a harmless placeholder (Docker needs a path that exists) that leaves it off.
# Default: /dev/null
EMBY_FOLDER=


# ----- RECORDINGS_FOLDER (recordings of protected channels) -------------------------------------------
# Where coax saves recordings of protected (DRM) channels. Only needed for that; live TV works
# without it. See "Recordings of protected channels" in the README.
# Give it a folder with room. coax takes over an empty folder Docker created for it. A folder that
# already holds something must be owned by user 1000 (coax) or be writable by its group, which cannot
# be root. It is outside coax's data folder, so backups stay small.
# Empty means /dev/null, a harmless placeholder (Docker needs a path that exists) that leaves it off.
# Default: /dev/null
RECORDINGS_FOLDER=


# #####################################################################################################
# PART 2: your network (REQUIRED)
# #####################################################################################################

# ----- LAN_SUBNETS (REQUIRED) ------------------------------------------------------------------------
# Your home network, so coax can reach Channels DVR and your browser can reach coax. Without it,
# Gluetun's firewall blocks your LAN and nothing works. The stack refuses to start if this is empty.
# Write it as a network range, not a single address. If your devices are 192.168.1.x, use 192.168.1.0/24.
# Several networks: separate with commas, for example 192.168.1.0/24,10.0.10.0/24
# It must not overlap the VPN's own addresses (for example WIREGUARD_ADDRESSES below).
LAN_SUBNETS=


# #####################################################################################################
# PART 3: your VPN provider (REQUIRED)
# #####################################################################################################
# Find your provider on this list and open its page. It lists exactly which values below it needs:
#   https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers

# ----- VPN_SERVICE_PROVIDER (REQUIRED) ---------------------------------------------------------------
# Your VPN, written exactly as on its Gluetun page, in lowercase. Examples:
#   mullvad, protonvpn, nordvpn, surfshark, private internet access, windscribe, ivpn, airvpn
# Use custom ONLY for a WireGuard VPN that has no Gluetun page; then fill in all six WIREGUARD_ values.
# The stack refuses to start if this is empty.
VPN_SERVICE_PROVIDER=


# ----- VPN_TYPE --------------------------------------------------------------------------------------
# Which VPN protocol to use:
#   openvpn    = fill in the OpenVPN section below.
#   wireguard  = fill in the WireGuard section below. Usually faster. Not every provider supports it.
# Empty means openvpn. Must be wireguard when VPN_SERVICE_PROVIDER is custom.
VPN_TYPE=


# #####################################################################################################
# PART 4a: OpenVPN (only when VPN_TYPE is openvpn or empty; otherwise leave this section empty)
# #####################################################################################################

# ----- OPENVPN_USER and OPENVPN_PASSWORD -------------------------------------------------------------
# Your provider's OpenVPN login. Careful: many providers (NordVPN, Surfshark, ProtonVPN, ...) use a
# separate "service" or "manual setup" username and password for this, NOT the login for their website.
# Your provider's Gluetun page says where to find it.
OPENVPN_USER=
OPENVPN_PASSWORD=


# ----- OPENVPN_PROTOCOL ------------------------------------------------------------------------------
# udp or tcp. Use udp unless your provider or network needs tcp.
# Default: udp
OPENVPN_PROTOCOL=


# #####################################################################################################
# PART 4b: WireGuard (only when VPN_TYPE is wireguard; otherwise leave this section empty)
# #####################################################################################################
# Generate a WireGuard config file on your provider's website (often under "manual setup" or
# "WireGuard configuration") and copy the values from it. A config file looks like:
#   [Interface]
#   PrivateKey = ...        ->  WIREGUARD_PRIVATE_KEY
#   Address = 10.64.12.34/32 ->  WIREGUARD_ADDRESSES
#   DNS = 10.64.0.1         ->  see the DNS section below (add :53)
#   [Peer]
#   PublicKey = ...         ->  WIREGUARD_PUBLIC_KEY      (custom only)
#   PresharedKey = ...      ->  WIREGUARD_PRESHARED_KEY   (only if present)
#   Endpoint = 1.2.3.4:51820 ->  WIREGUARD_ENDPOINT_IP and WIREGUARD_ENDPOINT_PORT (custom only)

# ----- WIREGUARD_PRIVATE_KEY -------------------------------------------------------------------------
# [Interface] PrivateKey. Needed by every provider. Keep it secret.
WIREGUARD_PRIVATE_KEY=


# ----- WIREGUARD_ADDRESSES ---------------------------------------------------------------------------
# [Interface] Address, including the /32, for example 10.64.12.34/32. Needed by most providers.
# If the config lists an IPv4 and an IPv6 address, use only the IPv4 one.
WIREGUARD_ADDRESSES=


# ----- WIREGUARD_PRESHARED_KEY -----------------------------------------------------------------------
# [Peer] PresharedKey. Only if your config file has this line (for example Windscribe). Otherwise empty.
WIREGUARD_PRESHARED_KEY=


# ----- WIREGUARD_PUBLIC_KEY, WIREGUARD_ENDPOINT_IP, WIREGUARD_ENDPOINT_PORT (custom only) -------------
# Only needed when VPN_SERVICE_PROVIDER is custom. Built-in providers fill these in themselves.
#   WIREGUARD_PUBLIC_KEY     = [Peer] PublicKey
#   WIREGUARD_ENDPOINT_IP    = [Peer] Endpoint, the part BEFORE the colon. Must be an IP address, not a
#                              hostname. If your config shows a hostname, look up its IP address.
#   WIREGUARD_ENDPOINT_PORT  = [Peer] Endpoint, the part AFTER the colon, for example 51820.
#                              (Some built-in providers' pages also ask for this one.)
WIREGUARD_PUBLIC_KEY=
WIREGUARD_ENDPOINT_IP=
WIREGUARD_ENDPOINT_PORT=


# #####################################################################################################
# PART 5: DNS (optional, works with OpenVPN and WireGuard)
# #####################################################################################################
# DNS turns names (like your provider's server) into addresses. You have two choices; both keep DNS
# inside the VPN tunnel, so your internet provider never sees your lookups:
#
#   A. Leave both lines empty: Gluetun uses its built-in encrypted DNS (DNS over TLS to Cloudflare).
#
#   B. Use your VPN provider's own DNS server: set BOTH lines below.
#        DNS_UPSTREAM_RESOLVER_TYPE=plain
#        DNS_UPSTREAM_PLAIN_ADDRESSES=10.64.0.1:53
#
# For B, the address MUST end in :53 (the DNS port). Gluetun refuses to start on a bare IP address and
# its log says "not an ip:port". Wrong: 10.64.0.1   Right: 10.64.0.1:53
# The IP is the DNS line of your WireGuard config file, or in your provider's help pages.
# NEVER use your router or any LAN address (like 192.168.1.1:53): that sends every lookup outside the
# VPN tunnel, which is a DNS leak.
#
# With choice B, Gluetun's log shows a warning like:
#   WARN [dns] DNS server address 10.64.0.1 is not in local subnets, make sure to specify it in
#   FIREWALL_OUTBOUND_SUBNETS as 10.64.0.1/32
# Ignore it. Your VPN provider's DNS server is reached through the tunnel, which is what you want.
# Do NOT add that address to LAN_SUBNETS: that would send DNS outside the tunnel, a DNS leak.
# To confirm DNS works, look for "leak check report" and "Public IP address" a few lines later in the log.

# ----- DNS_UPSTREAM_RESOLVER_TYPE --------------------------------------------------------------------
# plain = use the address in DNS_UPSTREAM_PLAIN_ADDRESSES (choice B).
# Empty = Gluetun's encrypted DNS (choice A). Gluetun ignores the address below unless this is plain.
DNS_UPSTREAM_RESOLVER_TYPE=


# ----- DNS_UPSTREAM_PLAIN_ADDRESSES ------------------------------------------------------------------
# Your VPN provider's DNS server as IP:53, for example 10.64.0.1:53. The :53 is required.
# Several servers: separate with commas, for example 10.64.0.1:53,10.64.0.2:53
DNS_UPSTREAM_PLAIN_ADDRESSES=


# #####################################################################################################
# PART 6: server choice (optional)
# #####################################################################################################
# Pick where your VPN connects. Leave all empty to let Gluetun choose. Use the exact names listed on your
# provider's Gluetun page; several values are separated with commas. Not every provider supports every
# option. For streaming, a server close to your IPTV provider's servers usually works best.

# Country, for example Netherlands or United States
SERVER_COUNTRIES=

# Region, for example Europe (the meaning depends on the provider)
SERVER_REGIONS=

# City, for example Amsterdam or New York
SERVER_CITIES=

# One exact server, for example nl-ams-wg-001 (pins the VPN to that server every time)
SERVER_HOSTNAMES=


# ----- COMPOSE_FILE (HDHomeRun discovery, Linux only) ------------------------------------------------
# Lets Plex and other HDHomeRun apps find coax by themselves, like real HDHomeRun hardware. Without it
# they find coax only when you type its address. Save docker-compose.vpn-discovery.yml next to
# docker-compose.vpn.yml, remove the # in front of the line below, and set DISCOVERY_PARENT and
# DISCOVERY_BROADCAST. Every docker compose command in this folder then uses both files (no -f needed).
# Needs Linux (not Docker Desktop on a Mac or Windows). Keep it commented out otherwise: an empty
# COMPOSE_FILE stops docker compose. Portainer stacks and Unraid's Compose Manager ignore it (see the
# README).
#COMPOSE_FILE=docker-compose.vpn.yml:docker-compose.vpn-discovery.yml


# ----- DISCOVERY_PARENT (HDHomeRun discovery, Linux only) --------------------------------------------
# The host's network card on your LAN, for docker-compose.vpn-discovery.yml. "ip route" shows it after
# "dev" on the default line, for example eth0 or enp3s0. Unused without that file.
# Default: none
DISCOVERY_PARENT=


# ----- DISCOVERY_BROADCAST (HDHomeRun discovery, Linux only) -----------------------------------------
# Your LAN's broadcast address, for docker-compose.vpn-discovery.yml. Copy it, do not work it out:
# "ip -4 addr show eth0" (your DISCOVERY_PARENT card) prints it after "brd", for example 192.168.1.255.
# The listen-only card takes it as its only address, so it hears the searches of apps on a Mac too.
# The card never answers ARP, so a wrong value cannot take another device's address; discovery just
# stays off. Unused without that file.
# Default: none
DISCOVERY_BROADCAST=
```

</details>

Everything from the table above applies, plus:

1. **`LAN_SUBNETS`** (required): your LAN, for example `192.168.1.0/24`, passed to Gluetun as
   `FIREWALL_OUTBOUND_SUBNETS`. Without it Gluetun's firewall blocks the LAN and coax cannot reach Channels
   DVR, so the compose file refuses to start without it. It must not overlap the VPN's own address range.
2. **VPN.** Gluetun builds the tunnel from these variables; there are no config files to mount. Set
   `VPN_SERVICE_PROVIDER` (required) and `VPN_TYPE`, then fill in what your provider's page in the
   [provider setup list](https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers) asks for, and leave
   the rest empty:
   - **OpenVPN:** usually `OPENVPN_USER` and `OPENVPN_PASSWORD`. Many providers use a separate service login
     for this, not your account login; the provider's page says where to find it.
   - **WireGuard:** usually `WIREGUARD_PRIVATE_KEY` and `WIREGUARD_ADDRESSES` from a WireGuard config you
     generate on the provider's website.
   - **Server choice** (optional): `SERVER_COUNTRIES`, `SERVER_REGIONS`, `SERVER_CITIES` or
     `SERVER_HOSTNAMES`, using the names on the provider's page.
   - **DNS** (optional): left empty, Gluetun uses its built-in encrypted DNS (DNS over TLS to Cloudflare)
     inside the tunnel. To use your VPN provider's own DNS server instead, set `DNS_UPSTREAM_RESOLVER_TYPE=plain`
     and `DNS_UPSTREAM_PLAIN_ADDRESSES` to that server **with the port** (`IP:53`, for example
     `10.255.255.1:53`; Gluetun refuses a bare IP). The address is the `DNS` line of a WireGuard config, or in
     the provider's help pages. Never use a LAN or router address: that sends DNS outside the tunnel. Gluetun
     then logs `DNS server address ... is not in local subnets`; ignore it, and do not add that address to
     `LAN_SUBNETS`.
   - **A VPN Gluetun has no page for:** `VPN_SERVICE_PROVIDER=custom`, `VPN_TYPE=wireguard`, and all six
     `WIREGUARD_` values from its WireGuard config (`WIREGUARD_ENDPOINT_IP` must be an IP address). See
     Gluetun's [custom provider page](https://github.com/qdm12/gluetun-wiki/blob/main/setup/providers/custom.md).
3. **DNS filters.** Gluetun can block domains from lists of malware, tracking and ad hosts. These lists
   can catch IPTV provider, guide and logo servers, so the compose file turns all three off
   (`BLOCK_MALICIOUS`, `BLOCK_SURVEILLANCE`, `BLOCK_ADS`; Gluetun itself turns the malware list on by
   default). To turn one on, add it to `.env`, for example `BLOCK_MALICIOUS=on`.
4. **Ports.** coax shares Gluetun's network, so `HOST_PORT` (and `PLEX_PORT`, for
   [On demand in Plex](#on-demand-in-plex)) is published on the `gluetun` service, and Gluetun's firewall lets
   your LAN in on both (`FIREWALL_INPUT_PORTS`).

5. **HDHomeRun discovery** (optional, Linux only). `docker-compose.vpn-discovery.yml` does for the VPN setup what
   [`docker-compose.discovery.yml`](#run-it-without-a-vpn) does without one: coax shares Gluetun's network, so
   the listen-only card goes on the `gluetun` service, and Gluetun's own `/iptables/post-rules.txt` lets the two
   searches (UDP 65001 and SSDP, UDP 1900) in on every card but the tunnel. The answers go to your LAN the way
   `LAN_SUBNETS` already allows, never through the VPN. Save it next to `docker-compose.vpn.yml`, and in `.env`
   remove the `#` in front of `COMPOSE_FILE=docker-compose.vpn.yml:docker-compose.vpn-discovery.yml` and set
   `DISCOVERY_PARENT` and `DISCOVERY_BROADCAST` as described there. With `COMPOSE_FILE` set, run `docker compose
   up -d` without `-f`. The same limits apply (Linux only, not beside a whole-LAN macvlan network). In Compose
   Manager or Portainer, add the file the same way, but merge its `services: gluetun:` lines into Gluetun's service
   (never coax's: coax has no network of its own here) and add both its `networks:` and `configs:` sections; without
   `configs:` discovery stays off. Its `configs:` needs Docker Compose 2.23.1 or newer.

<details>
<summary><code>docker-compose.vpn-discovery.yml</code></summary>

```yaml
# HDHomeRun discovery for docker-compose.vpn.yml (coax with a VPN), on Linux hosts.
#
# The same as docker-compose.discovery.yml, for the VPN setup: coax shares Gluetun's network, so the listen-only
# card goes on the gluetun service, and Gluetun's firewall is told to let the searches in on it. Plex and other
# HDHomeRun apps then find coax by themselves: the UDP 65001 search real tuners answer, SSDP (UDP 1900), and mDNS
# (UDP 5353, the Kodi add-on). The answers are unicast to whoever asked, so Gluetun's LAN rule already lets them
# out.
#
# The card's only address is your LAN's broadcast address, as a single address (/32), so it hears searches sent
# to 255.255.255.255 (apps on Linux and Windows), to the LAN's broadcast address (apps on a Mac) and to the SSDP
# group. It takes no free address on your LAN, adds no route to it, never answers ARP, and every other
# connection keeps using the published ports. The answer goes out to your LAN the way Gluetun already allows
# (LAN_SUBNETS), never through the VPN. The Channels DVR set in coax Settings is never answered (it has coax by
# M3U already).
#
# Use it by naming both files in .env (see COMPOSE_FILE, DISCOVERY_PARENT and DISCOVERY_BROADCAST in
# .env.vpn.example), then run docker compose up -d as usual. macvlan needs Linux: not Docker Desktop on a Mac or
# Windows. This file needs no editing.

services:
  gluetun:
    networks:
      default: {} # Gluetun's usual network, kept
      discovery:
        ipv4_address: ${DISCOVERY_BROADCAST:?set DISCOVERY_BROADCAST to your LAN's broadcast address, for example 192.168.1.255 (ip -4 addr shows it after brd)}
        driver_opts:
          com.docker.network.endpoint.sysctls: net.ipv4.conf.IFNAME.arp_ignore=8 # Listen-only, this card only: never answer ARP, so even a mistyped DISCOVERY_BROADCAST cannot take a device's address
    sysctls:
      - net.ipv4.conf.all.rp_filter=2 # The answer leaves by another card than the question came in on; a strict host default would drop the question
    configs:
      - source: discovery-firewall
        target: /iptables/post-rules.txt # Gluetun's own way to add firewall rules: it reads this file at start

configs:
  discovery-firewall:
    content: |
      iptables -A INPUT -p udp -m multiport --dports 1900,65001,5353 ! -i tun0 -j ACCEPT

networks:
  discovery:
    driver: macvlan
    driver_opts:
      parent: ${DISCOVERY_PARENT:?set DISCOVERY_PARENT to the host network card on your LAN, for example eth0} # The host's LAN card (ip route shows it after "dev" on the default line)
      com.docker.network.advertise_addr_nmsgs: "0" # Never announce the address on the LAN when coax starts
    ipam:
      config:
        - subnet: ${DISCOVERY_BROADCAST:?set DISCOVERY_BROADCAST to your LAN's broadcast address, for example 192.168.1.255 (ip -4 addr shows it after brd)}/32 # One address and no gateway: coax's traffic keeps its normal route
```

</details>

Everything else about Gluetun (options, health checks, troubleshooting) is in the
[Gluetun wiki](https://github.com/qdm12/gluetun-wiki).

## Choosing the path (VPN and WARP)

> With `docker-compose.vpn.yml`, all of coax's traffic already leaves through that one Gluetun, so there is
> nothing to choose and nothing to add here. Choosing a path per provider is for the regular `docker-compose.yml`
> with the endpoints below.

coax can send provider traffic through a VPN or Cloudflare WARP, and it decides **per provider**: one IPTV panel
can be fast through Mullvad and hopeless through WARP, while another is the reverse. Every request for a provider
uses that provider's own endpoint or, while one of its streams is playing, that stream's route, so no provider is
reached from two addresses at once. A stream keeps the address it was tuned on until it moves to another provider's
stream: a Switch or an HLS failover takes that provider's route, and an MPEG-TS failover keeps its own (see below).

This is a setting, not a second compose file. Endpoints are sidecars you run; coax only talks to their SOCKS port,
so adding a path never means changing how coax itself is deployed.

Make a folder for the endpoints (not coax's own folder), save `docker-compose.endpoints.yml` and `.env` in it, fill
in `.env`, keep it private (`chmod 600 .env`), and once coax is running, run
`docker compose -f docker-compose.endpoints.yml up -d` there. The compose file needs no editing.

<details>
<summary><code>docker-compose.endpoints.yml</code></summary>

```yaml
# Endpoints for coax's Settings > VPN and WARP page.
#
# coax never starts or stops these containers. It only talks to each one's SOCKS port (and, for Gluetun, its
# control server), measures every provider against every endpoint, and keeps each provider on its own best path.
# Bring them up here, then add one row per container in coax Settings with the matching port. Start coax first:
# its compose file creates the network these containers join. Put your values in .env (.env.endpoints.example);
# this file needs no editing.
#
#   docker compose -f docker-compose.endpoints.yml up -d
#
# One Gluetun per VPN provider or location. Repeat the whole `gluetun-a` block as `gluetun-b`, `gluetun-c`, ...
# with that provider's credentials. Every copy keeps SOCKS on 1080 and control on 8000 inside its own container;
# coax tells them apart by name (gluetun-a:1080, gluetun-b:1080). Each is a separate exit, so coax can keep one
# IPTV panel on Mullvad NL and another on WARP.
#
# Ports are bound to 0.0.0.0 inside this file's network, NOT published to the LAN: coax reaches them by service
# name (gluetun-a:1080), although its container is in another compose project. Publish one on the host's loopback
# instead only if coax runs on the host rather than in Docker.
#
# A SOCKS proxy listening on the LAN is an open relay, so this file never publishes these ports to the LAN. The one
# exception is WARP's SOCKS port on the host's loopback (127.0.0.1), for a coax that runs on the host.
# Gluetun's SOCKS5 server is off by default and must be switched on with SOCKS5_ENABLED=on.

services:
  # --- VPN endpoint A: any provider Gluetun supports ---------------------------------------------------
  gluetun-a:
    image: qmcgaw/gluetun:latest # Not pinned on purpose: this is your VPN and firewall, so take its security fixes
    container_name: coax-gluetun-a
    cap_add:
      - NET_ADMIN
    devices:
      - /dev/net/tun:/dev/net/tun
    environment:
      - TZ=${TZ:-Etc/UTC}
      # ---- the VPN itself ------------------------------------------------------------------------------
      - VPN_SERVICE_PROVIDER=${VPN_A_PROVIDER:?set VPN_A_PROVIDER, for example mullvad}
      - VPN_TYPE=${VPN_A_TYPE:-wireguard}      # wireguard (recommended) or openvpn
      - WIREGUARD_PRIVATE_KEY=${VPN_A_WG_KEY}
      - WIREGUARD_ADDRESSES=${VPN_A_WG_ADDRESS}
      - OPENVPN_USER=${VPN_A_OVPN_USER}
      - OPENVPN_PASSWORD=${VPN_A_OVPN_PASSWORD}
      # ---- where it connects (this is the "country / city / server" coax shows) -------------------------
      - SERVER_COUNTRIES=${VPN_A_COUNTRY:-Netherlands}
      - SERVER_CITIES=${VPN_A_CITY:-}
      - SERVER_HOSTNAMES=${VPN_A_SERVER:-}
      # ---- DNS, inside the tunnel ------------------------------------------------------------------------
      # coax sends provider names to this container to resolve (socks5h), so this is the DNS your providers are
      # looked up with.
      - DNS_UPSTREAM_RESOLVER_TYPE=${VPN_A_DNS_TYPE} # plain to use VPN_A_DNS_ADDRESSES. Empty means Gluetun's encrypted DNS (DNS over TLS to Cloudflare)
      - DNS_UPSTREAM_PLAIN_ADDRESSES=${VPN_A_DNS_ADDRESSES} # Your VPN provider's DNS server WITH the port, IP:53, for example 10.64.0.1:53. Gluetun refuses a bare IP. Never a LAN address: that leaks DNS outside the tunnel
      # ---- coax's access --------------------------------------------------------------------------------
      # Gluetun's SOCKS5 server, which is what coax sends provider traffic through. Off by default upstream.
      - SOCKS5_ENABLED=on
      - SOCKS5_LISTENING_ADDRESS=:1080
      # Who may use this exit, by source address. The port is published nowhere and Docker keeps bridge networks
      # apart, so containers on other Docker networks cannot reach it; this host and containers with
      # network_mode: host can (from the network's gateway). The egress network's subnet is Docker's pick, so the
      # default is Docker's first address pools (172.16.0.0/12), which leaves out the usual 192.168.x and 10.x LAN
      # addresses.
      - SOCKS5_ALLOWED_CIDRS=${SOCKS5_ALLOWED_CIDRS:-172.16.0.0/12} # If Docker gave coax-egress a subnet outside it (hosts with many networks get 192.168.x), Test this endpoint shows the exit IP but every provider unreachable: set this to that subnet (docker network inspect coax-egress), and check it again after coax's network is recreated
      - HTTP_CONTROL_SERVER_ADDRESS=:8000
      - HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE={"auth":"apikey","apikey":"${COAX_CONTROL_KEY:?set COAX_CONTROL_KEY}"}
      # Optional. coax only uses this container's SOCKS and control ports (answers to those pass the firewall), so
      # nothing here needs the LAN; set it only if something in this namespace must reach a LAN address.
      - FIREWALL_OUTBOUND_SUBNETS=${LAN_SUBNETS:-}
      # Gluetun's block lists can block IPTV hosts and CDNs, which breaks playback.
      - BLOCK_MALICIOUS=${BLOCK_MALICIOUS:-off} # Malware and phishing block list. Gluetun's own default is on; coax turns it off because it can block IPTV hosts
      - BLOCK_SURVEILLANCE=${BLOCK_SURVEILLANCE:-off} # Tracking and telemetry block list
      - BLOCK_ADS=${BLOCK_ADS:-off} # Ad block list. Can block ad-inserted (SSAI) streams and some guide and logo servers
    restart: unless-stopped
    networks:
      - egress

  # --- A second VPN endpoint: copy the block above -----------------------------------------------------
  # gluetun-b:
  #   ... same, with the same network and VPN_B_* variables

  # --- Cloudflare WARP ----------------------------------------------------------------------------------
  # Official Cloudflare client (MASQUE), exposing SOCKS5. No account needed; WARP_LICENSE_KEY is optional and
  # only unlocks WARP+. It has no control server: coax measures its SOCKS path directly, and the path's own
  # score is the evidence that it works.
  warp:
    image: caomingjun/warp:2026.6.880.0-2.12.0
    container_name: coax-warp
    restart: unless-stopped
    device_cgroup_rules:
      - 'c 10:200 rwm'      # the tun device, for runc versions that drop the rule
    devices:
      - /dev/net/tun:/dev/net/tun
    ports:
      - 127.0.0.1:1082:1080  # SOCKS5 on the host loopback, only for a coax running on the host (not in Docker)
    environment:
      - WARP_SLEEP=2
      - WARP_LICENSE_KEY=${WARP_LICENSE_KEY:-}   # optional, WARP+ only
      - GOST_ARGS=-L :1080
    cap_add:
      - MKNOD
      - AUDIT_WRITE
      - NET_ADMIN
    sysctls:
      # IPv4 only. With IPv6 on, WARP sends a dual-stack host (a provider's panel) over IPv6 and an IPv4-only one
      # (its video CDN) over IPv4, so one account is seen from two addresses at once while it is being watched.
      - net.ipv6.conf.all.disable_ipv6=1
      - net.ipv4.conf.all.src_valid_mark=1
    volumes:
      - ./warp-data:/var/lib/cloudflare-warp   # its registration; delete it to register again
    networks:
      - egress

networks:
  # The network coax's own docker-compose.yml creates (its `egress` network), so coax reaches these containers by
  # service name. Start coax first; nothing needs to be created by hand. Every container on it can use these exits
  # (WARP's proxy has no allow list at all), so put only coax and its endpoints on it. A `docker compose down` in
  # coax's folder removes the network while these containers are stopped: run up -d here again afterwards.
  #
  # docker-compose.vpn.yml already sends all of coax's traffic through its own Gluetun, so it has no use for these
  # endpoints and does not create this network.
  egress:
    name: ${EGRESS_NETWORK:-coax-egress} # The same name as in coax's .env (EGRESS_NETWORK)
    external: true
```

</details>

<details>
<summary><code>.env</code></summary>

```sh
# =====================================================================================================
# Endpoint settings for docker-compose.endpoints.yml (Settings > VPN and WARP)
# =====================================================================================================
# How to use this file:
#   1. Make a folder for the endpoints (not coax's own folder: coax has its own .env), save
#      docker-compose.endpoints.yml and this file in it, and name this file exactly .env (with the dot).
#   2. Fill in the REQUIRED values (VPN_A_PROVIDER, COAX_CONTROL_KEY) and the values your VPN needs.
#   3. Keep it private, it holds your VPN keys and passwords:  chmod 600 .env
#   4. Start coax first (its compose file creates the network these containers join), then start these
#      from this folder with:  docker compose -f docker-compose.endpoints.yml up -d
#   5. In coax, open Settings > VPN and WARP and add one row per container (see the README).
#
# Gluetun (https://github.com/qdm12/gluetun) is the VPN container. VPN values left empty are ignored by
# Gluetun, so only fill in what your VPN provider needs. If it will not start, run
#   docker logs coax-gluetun-a
# and Gluetun says exactly which value is wrong.
# =====================================================================================================


# #####################################################################################################
# PART 1: the network shared with coax
# #####################################################################################################

# ----- EGRESS_NETWORK --------------------------------------------------------------------------------
# The network coax's docker-compose.yml creates for these containers. Leave it empty unless you changed it
# in coax's own .env: it must be the same in both files.
# Default: coax-egress
EGRESS_NETWORK=


# #####################################################################################################
# PART 2: VPN endpoint A (REQUIRED)
# #####################################################################################################
# Find your provider on this list and open its page. It lists exactly which values below it needs:
#   https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers
# A second VPN provider or location is a copy of the gluetun-a block in the compose file, with VPN_B_ values.

# ----- VPN_A_PROVIDER (REQUIRED) ---------------------------------------------------------------------
# Your VPN, written exactly as on its Gluetun page, in lowercase. Examples:
#   mullvad, protonvpn, nordvpn, surfshark, private internet access, windscribe, ivpn, airvpn
# The container refuses to start if this is empty.
VPN_A_PROVIDER=


# ----- VPN_A_TYPE ------------------------------------------------------------------------------------
# wireguard (recommended, usually faster) or openvpn. Fill in the matching section below.
# Default: wireguard
VPN_A_TYPE=


# ----- VPN_A_WG_KEY and VPN_A_WG_ADDRESS (WireGuard only) --------------------------------------------
# From a WireGuard config file made on your provider's website (often under "manual setup"):
#   [Interface] PrivateKey  ->  VPN_A_WG_KEY      (keep it secret)
#   [Interface] Address     ->  VPN_A_WG_ADDRESS  (with the /32; only the IPv4 one if two are listed)
VPN_A_WG_KEY=
VPN_A_WG_ADDRESS=


# ----- VPN_A_OVPN_USER and VPN_A_OVPN_PASSWORD (OpenVPN only) ----------------------------------------
# Your provider's OpenVPN login. Many providers use a separate "service" or "manual setup" username and
# password for this, NOT the login for their website. Your provider's Gluetun page says where to find it.
VPN_A_OVPN_USER=
VPN_A_OVPN_PASSWORD=


# ----- VPN_A_COUNTRY, VPN_A_CITY, VPN_A_SERVER -------------------------------------------------------
# Where this endpoint connects, using the exact names on your provider's Gluetun page. This is only the
# starting point: coax's "Apply location now" can change it later without a restart.
#   VPN_A_COUNTRY  for example Netherlands or United States (default: Netherlands)
#   VPN_A_CITY     for example Amsterdam (empty = any city)
#   VPN_A_SERVER   one exact server, for example nl-ams-wg-001 (empty = any server)
VPN_A_COUNTRY=
VPN_A_CITY=
VPN_A_SERVER=


# ----- VPN_A_DNS_TYPE and VPN_A_DNS_ADDRESSES (optional) ---------------------------------------------
# The DNS your providers' names are looked up with (coax resolves them through this container). Both
# choices keep DNS inside the VPN tunnel:
#   A. Leave both empty: Gluetun's built-in encrypted DNS (DNS over TLS to Cloudflare).
#   B. Your VPN provider's own DNS server: set BOTH lines.
#        VPN_A_DNS_TYPE=plain
#        VPN_A_DNS_ADDRESSES=10.64.0.1:53
# For B, the address MUST end in :53. Gluetun refuses a bare IP address ("not an ip:port").
# The IP is the DNS line of your WireGuard config file, or in your provider's help pages.
# NEVER use your router or any LAN address (like 192.168.1.1:53): that is a DNS leak.
# Gluetun then warns "DNS server address ... is not in local subnets"; ignore it, the server is reached
# through the tunnel, which is what you want.
VPN_A_DNS_TYPE=
VPN_A_DNS_ADDRESSES=


# #####################################################################################################
# PART 3: coax's access (REQUIRED)
# #####################################################################################################

# ----- COAX_CONTROL_KEY (REQUIRED) -------------------------------------------------------------------
# The API key for Gluetun's control server. coax uses it to read the tunnel state and exit IP and to
# change the location. Make up a long random string (for example: openssl rand -hex 24) and type the
# same key into the endpoint's row in coax Settings. The container refuses to start if this is empty.
COAX_CONTROL_KEY=


# ----- SOCKS5_ALLOWED_CIDRS (optional) ---------------------------------------------------------------
# The addresses Gluetun lets use its exit. The default, 172.16.0.0/12, covers the subnets Docker hands out
# first; a host with many Docker networks gives later ones from 192.168.x. If Test this endpoint in coax
# shows the exit IP but every provider unreachable, check which subnet Docker gave the network
# (docker network inspect coax-egress, under IPAM) and put that subnet here, for example 192.168.32.0/20.
# Check it again whenever coax's network is recreated (a docker compose down in coax's folder): Docker may
# hand out another one. Never a whole LAN range: anything in it could use this VPN exit.
# Default: 172.16.0.0/12
SOCKS5_ALLOWED_CIDRS=


# ----- LAN_SUBNETS (optional) ------------------------------------------------------------------------
# coax only uses this container's SOCKS and control ports, so nothing here needs your LAN. Set it only
# if something in this container's network must reach a LAN address, as a range like 192.168.1.0/24.
LAN_SUBNETS=


# #####################################################################################################
# PART 4: Cloudflare WARP (optional)
# #####################################################################################################

# ----- WARP_LICENSE_KEY ------------------------------------------------------------------------------
# Only for WARP+. Free WARP needs no account and no key. After changing it, delete the warp-data folder
# next to the compose file so WARP registers again.
WARP_LICENSE_KEY=


# #####################################################################################################
# PART 5: other
# #####################################################################################################

# ----- TZ --------------------------------------------------------------------------------------------
# Your timezone, for log timestamps, for example America/New_York.
# Default: Etc/UTC
TZ=
```

</details>

1. Start the endpoints. `docker-compose.endpoints.yml` has a Gluetun block (copy it once per VPN provider or
   location, each with its own provider credentials) and a WARP block. They join a Docker network that coax's own
   `docker-compose.yml` creates, `coax-egress` (`EGRESS_NETWORK`, the same in both `.env` files if you change it), so
   start coax first; nothing is created or edited by hand. A `docker compose down` in coax's folder removes the
   network while the endpoints are stopped; run their `up -d` again afterwards. coax reaches
   them as `gluetun-a:1080` and `coax-warp:1080`. Nothing is published to the LAN, because a SOCKS
   proxy there would be an open relay; WARP's port is published on the host loopback only, for a coax that runs on
   the host. Gluetun's SOCKS server is off by default; the file switches it on (`SOCKS5_ENABLED=on`) and limits it to
   Docker's first address pools (`SOCKS5_ALLOWED_CIDRS`, default `172.16.0.0/12`). No port is published and Docker keeps
   bridge networks apart, so containers on other Docker networks cannot reach it; containers on `coax-egress`, this
   host and containers with `network_mode: host` can, so keep only coax and its endpoints on `coax-egress`. If Docker
   gave `coax-egress` a subnet outside that range (a host with many Docker networks gets 192.168.x), *Test this
   endpoint* shows the exit IP but every provider unreachable: set `SOCKS5_ALLOWED_CIDRS` to the network's subnet
   (`docker network inspect coax-egress`), and check it again whenever coax's network is recreated.
2. Open *Settings* > *VPN and WARP* and add one row per container: its SOCKS address (`gluetun-a:1080`), and for
   Gluetun its control server address (`http://gluetun-a:8000`) plus the API key from your compose file. A WARP row
   needs only its SOCKS address, because WARP has no control server.
3. Press **Test this endpoint** on a row to check that one path. For Gluetun it reads the tunnel state, the exit IP
   and the provider it is really on, so a wrong API key or a bad country shows up as that, not as an unrelated
   stream failure. For WARP it reads Cloudflare's own trace through the tunnel, where `warp=on` or `warp=plus`
   means traffic is really leaving by WARP and `warp=off` means the container is up but not tunnelled. Either way it
   then measures every provider through that path.
4. Press **Test paths** to measure everything, then choose one of three ways to decide:
   - **Automatic**: each provider is kept on whichever path measured best for it.
   - **Fixed**: the per-provider choice is left exactly as set.
   - **Send every provider through** one endpoint: the "just put everything on the one that won" case. It beats
     automatic picking, because measuring and then pinning one path is a decision, not an input to a decision. Any
     provider can still be given its own path, or kept direct, per provider.
5. For Gluetun, **Apply location now** changes the country, city or server over the container's control server,
   with no restart. Leaving a field empty sends an explicit empty list, which is how "Auto" clears an old country;
   sending nothing at all would leave the previous location in place. The provider and tunnel type are read back
   from the container and repeated, never invented: coax only ever changes server selection.

### How a path is scored

A path is not ranked by download speed. An IPTV panel publishes at 1.00x real time, so a stream breaks when the
*fetch times wander*, not when bandwidth is low: a path averaging 40 Mbit/s that hitches every few seconds is worse
than a steady 12 Mbit/s one. The score is therefore:

| Part | Weight | What it measures |
| --- | --- | --- |
| Video | 70% | Real video segments of one of that provider's channels, fetched through the path and timed against their own length: how many times faster than real time they arrive (the slower of two counts). The panel and the video usually live on different hosts, so a path can answer the panel quickly and still starve the stream: measured in production, the path with the best panel score fetched 4-second segments at 0.2x to 0.8x real time, while direct and WARP fetched them at 6x to 22x. A path under 1.5x can never be picked. Direct is measured the same way every round, and it is the default: a provider only moves to a VPN or WARP endpoint when that endpoint's video is clearly faster than direct's (by 0.3x real time or more on its slower segment). When direct already gets the video at 4x real time or better, it stays direct, whatever the panel timings say. Only when no video can be sampled (an MPEG-TS provider) does the whole score decide, with a 12% margin. Video is most of the score on purpose: the CDN is what a viewer's stream is fetched from, so the panel's own timings only separate paths whose video is alike. The Settings table shows where each provider's video comes from (the CDN host the sample downloaded from, and its city and country), with the panel's place underneath. The sample borrows an idle line the way an on demand play does, so a tune that needs the line stops it and takes the line at once; with every line busy, video is left out of that round and the other parts are re-weighted. |
| Consistency | 13.5% | Jitter between repeated small requests, in absolute milliseconds. Jitter near the time a segment takes to fetch is what drains the reserve. |
| *History* | — | Each score is the median of the last few rounds, not one reading: measured against live panels, the same path scored 0.136 one round and 0.552 the next, so a single sample decides nothing. Hover a score to see how many rounds back it and what the latest round alone said. |
| First byte | 7.5% | Time to first byte, including DNS and TLS, because that is what you wait for at a tune. |
| Headroom | 6% | A burst read of the provider's own playlist, judged against that provider's stream bitrate when a channel is playing, so "enough for this panel" is the question, not "as much as possible". The read ignores its own first 128 KiB (at most half a second), because DNS, TCP, TLS and slow start are all in the head of a download and would otherwise be charged to the path: measured against a live panel, timing the head reported 3.1 Mbit/s for a path that sustained about 1980 Mbit/s. When a panel returns too little to judge, headroom is left out and the other parts are re-weighted, rather than scoring a path zero for an answer nobody measured. |
| Recovery | 3% | How fast the path answers after a request is deliberately broken mid-flight. Providers do hiccup; the path that recovers in 200 ms costs no reserve. |

The parts are shown with every score (hover a cell), so a ranking is explained rather than asserted. Two things the
measurement never does: it never opens a second connection on a line you are watching (the video sample only uses a
line nobody holds, and gives it up the moment a tune wants it); and it exercises one endpoint at a time, so no
provider is ever reached from two addresses at once. While a provider is playing, only the route it plays on is
measured. Rounds run every 6 hours (*Measure every* in Settings), since each one logs in to every panel from every
exit.

A failed path takes strikes and a doubling cooldown rather than being removed, endpoints that fail are skipped, and
a provider with nothing reachable stays **direct** instead of being pinned to a path that has not answered.

Gluetun's location starts from its own environment (`SERVER_COUNTRIES`, `SERVER_CITIES`, `SERVER_HOSTNAMES`), and
can then be changed at runtime through its control server by **Apply location now**. That works because
`PUT /v1/vpn/settings` merges only what is sent, and an explicitly empty list clears a filter while an absent
key leaves it alone. A container still needs to exist per VPN provider: the provider name and the tunnel type
cannot be changed from coax. WARP's only setting is its optional WARP+ license key (`WARP_LICENSE_KEY` on its
container, which needs its data folder deleted to register again). A new pick for a provider applies at its next
tune. A playing stream changes address only when it moves to another provider's stream (a Switch, or an HLS
failover), and then leaves by that provider's route; coming back to its own provider takes its own route again (or,
if that provider started playing elsewhere meanwhile, the route it plays on there). The
MPEG-TS engine cannot change address on a failover: it reaches a backup on another provider by its own route, and
skips backups on a provider that is playing elsewhere by another route.

## Run it without Compose

Compose is the supported way to run coax. If you only have plain `docker`, these commands build exactly what the
compose files build. Set the values in the first lines, then paste the whole block into a shell in the folder
where coax should keep its files. Leave out the `coax-plex` lines (and `PLEX=1`) if you don't want
[On demand in Plex](#on-demand-in-plex); coax then hides every Plex option.

**Without a VPN**

```sh
TZ=America/New_York   # your time zone
PLEX=1                # 1 = on demand in Plex (starts coax-plex), 0 = no Plex

docker network create coax
docker network create coax-egress   # for the VPN and WARP endpoints (Choosing the path)

docker run -d --name coax --network coax --restart unless-stopped \
  -p 7780:7780 -p 7782:7782 -p 32499:32499 -p 65001:65001/udp \
  -e TZ="$TZ" -e PLEX="$PLEX" \
  -v "$PWD/data:/data" \
  -v "$PWD/coax-plex/config:/plex-identity:ro" \
  -v "$PWD/coax-plex/control-media:/plex-control" \
  ghcr.io/keithah/coax:latest
docker network connect coax-egress coax

[ "$PLEX" = 1 ] && docker run -d --name coax-plex --hostname Coax --network coax --restart unless-stopped \
  -p 33400:32400 \
  -e TZ="$TZ" -e ALLOWED_NETWORKS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16 -e PLEX_UID=1000 -e PLEX_GID=1000 \
  -v "$PWD/coax-plex/config:/config" \
  -v "$PWD/coax-plex/control-media:/control-media:ro" \
  plexinc/pms-docker:latest
```

The identity server URL in coax Settings is `http://coax-plex:32400`.

**With a VPN (Gluetun)**

Gluetun's settings depend on your VPN; the lines below are for a WireGuard provider, and the
[Gluetun wiki](https://github.com/qdm12/gluetun-wiki) lists what yours needs. coax shares Gluetun's network, so
its ports are published on Gluetun. `coax-plex` is not attached to Gluetun: it talks to Plex directly, never
through the VPN.

```sh
TZ=America/New_York        # your time zone
PLEX=1                     # 1 = on demand in Plex (starts coax-plex), 0 = no Plex
LAN_SUBNETS=192.168.1.0/24 # your home network, so your devices can reach coax
VPN_SERVICE_PROVIDER=      # for example mullvad, windscribe or custom
WIREGUARD_PRIVATE_KEY=     # from your VPN provider
WIREGUARD_ADDRESSES=       # from your VPN provider

docker network create coax

docker run -d --name coax-gluetun --network coax --restart unless-stopped \
  --cap-add NET_ADMIN --device /dev/net/tun:/dev/net/tun \
  -p 7780:7780 -p 7782:7782 -p 32499:32499 -p 65001:65001/udp \
  -e TZ="$TZ" -e FIREWALL_OUTBOUND_SUBNETS="$LAN_SUBNETS" -e FIREWALL_INPUT_PORTS=7780,7782,32499,65001 \
  -e VPN_SERVICE_PROVIDER="$VPN_SERVICE_PROVIDER" -e VPN_TYPE=wireguard \
  -e WIREGUARD_PRIVATE_KEY="$WIREGUARD_PRIVATE_KEY" -e WIREGUARD_ADDRESSES="$WIREGUARD_ADDRESSES" \
  -e BLOCK_MALICIOUS=off -e BLOCK_SURVEILLANCE=off -e BLOCK_ADS=off \
  qmcgaw/gluetun:latest

docker run -d --name coax --network container:coax-gluetun --restart unless-stopped \
  -e TZ="$TZ" -e PLEX="$PLEX" \
  -v "$PWD/data:/data" \
  -v "$PWD/coax-plex/config:/plex-identity:ro" \
  -v "$PWD/coax-plex/control-media:/plex-control" \
  ghcr.io/keithah/coax:latest

[ "$PLEX" = 1 ] && docker run -d --name coax-plex --hostname Coax --network coax --restart unless-stopped \
  -p 33400:32400 \
  -e TZ="$TZ" -e ALLOWED_NETWORKS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16 -e PLEX_UID=1000 -e PLEX_GID=1000 \
  -v "$PWD/coax-plex/config:/config" \
  -v "$PWD/coax-plex/control-media:/control-media:ro" \
  plexinc/pms-docker:latest
```

Behind the VPN, coax reaches `coax-plex` through your home network: the identity server URL in coax Settings is
`http://<this host's LAN IP>:33400`, and that address must be inside `LAN_SUBNETS`.

To add GPU transcoding, video on demand in Channels DVR, Jellyfin or Emby, or recordings of protected channels, add the matching option to the `coax` line
(the compose files show each one): `--device /dev/dri` or `--runtime nvidia`, `-v <Imports folder>:/imports`,
`-v <Jellyfin folder>:/jellyfin`, `-v <Emby folder>:/emby`, `-v <recordings folder>:/recordings`. To update, `docker pull` each image, then remove and run the containers again
with the same commands; everything coax keeps is in `data`.

## First run

1. **Settings.** Set the *Base URL* to the address your DVR uses to reach coax, for example
   `http://192.168.1.50:7780` (use the host's LAN IP, not `localhost`). Set the *DVR server URL* to your
   Channels DVR, for example `http://192.168.1.60:8089`. coax needs it for Gracenote search, tuner sharing,
   recordings, event channel guide data, its channels on the Guide page, video on demand and the one-click Add to
   Channels DVR.
2. **Providers.** Add a provider:
   - *Xtream Codes*: the server URL (`http://host:port`) and a username and password.
   - *M3U*: the playlist URL, and optionally an XMLTV URL.

   Press *Test connection*. Pick the *Stream format* (HLS unless the provider only offers MPEG-TS; see
   [HLS or MPEG-TS](#hls-or-mpeg-ts)) and how often coax refreshes the provider's channel list (*Refresh every
   (hours)*, 24 by default; 0 means only when you press *Refresh*). An Xtream provider's card shows the plan
   expiry the provider reports, in yellow in the last week and red once it has passed.

   The switch on a provider's card turns it off without deleting it: coax stops refreshing it, tuning it,
   downloading its guide and suggesting its streams as backups. A channel with a stream on another provider
   plays from that one; a channel whose streams are all on the switched-off provider leaves the lineups until
   you switch it back on. A stream already playing from it keeps playing until the next tune.
3. **Lines.** Add one line per login you have with that provider and set *Max streams* to what your plan
   allows (0 means unlimited, for M3U providers without a limit). If you have three logins on one service, add
   three lines; coax spreads tunes across them. *Total stream limit* caps the provider across all its lines
   (0 means only the per-line limits apply). Channel list and guide downloads use a line nobody is watching
   when there is one, so they only share a login with a playing stream when every line is in use.
4. **Groups.** coax fetches the provider's live groups. Tick the ones you want (search helps with large
   lists). Only streams in these groups are offered when adding channels, and only they are suggested as
   backups by Auto-match. Optionally turn on *auto add* to
   add new streams in those groups as disabled channels at each refresh. A group can also be marked
   *Only list if the TV lineup carries it*. This applies when the channel's main stream (the first enabled stream
   on an enabled provider in saved order) belongs to that group, even if you later deselect the group.
   Each lineup lists the channel only if its TV lineup (for example Xfinity) carries it. With no TV lineup
   selected, the channel stays out. Its streams remain available for Sports events and game channels.
   When this setting or a move between provider groups adds or removes channels, coax refreshes the
   lineup's XMLTV guide in the background.
   Select a lineup on the Channels page to see its exclusions under *Off / not sent* as *Not in the TV lineup*.
   *All lineups* shows that reason only when no lineup sends the channel.
   If a stream disappears from the catalog, coax remembers its last known provider group across restarts.
   Removing the stream from all channels clears that memory. A backup keeps the settings, but a fresh
   installation needs the catalog to identify groups. Streams with unknown groups follow the usual listing rules.
5. **Channels.** The list opens on *In Channels DVR*: every lineup coax sends, game channels included, in DVR number order. Each channel row shows the channel's streams as provider pills in their saved order, with the stream that plays first marked (coax tries HDHomeRun tuners, then FastChannels, then IPTV, then saved order within a type, with Sling, DirecTV and Fubo in the order of the [Limits page](#fastchannels), skipping disabled, vanished and blocked streams; game channels keep their own order, see [Sports](#sports)). For example, *Raccoon News* might show Alpha TV first, then Beta IPTV. Hover a pill to see its stream; a disabled or vanished stream is marked as such. Game channels are read-only rows that link to the Sports page. Tabs with counts hold the rest: *Event sources* for slot and team channels marked *Source only*, *Off / not sent* with the reason each channel is not sent (switched off, only on providers switched off, in no lineup, only in lineups switched off, or *Not in the TV lineup*), and read-only *Other tuners* for channels Channels DVR has from other sources. A channel in two lineups has two rows, one for each lineup, and selecting either selects the channel. A lineup split into an MPEG-TS and an HLS source is still one list of rows; each channel is checked against the source it is in. Press **+ Add channels** to open the catalog as a panel over the list, tick streams and press **Add selected**; new channels appear in the list at once. A plain click on a row (not its checkbox) opens its side panel: drag its streams into order, use *Play first*, disable or remove a stream, or open its guide, name and number, lineups, or Add backup dialogs. Saving a stream order never switches a stream that is playing. To reorder the channels themselves, pick *Coax order* in the sort menu; drag handles show only there.

   **Checked against Channels DVR.** The status line under the tabs says when the page last checked Channels DVR, or that it was not checked, with the reason when Channels DVR did not answer. Nothing is marked different until a check succeeds. If a switched-on lineup is not added to Channels DVR, the header names it. If Channels DVR differs from coax (a channel missing there, or another number, name or station, or an extra channel there), the header counts the differences and offers a **Sync** button for that lineup, the same sync as on the Lineups page. Extras left by a retired part source (a split part the lineup no longer serves) count as differences but offer no Sync on their own — Sync reloads the parts the lineup serves now and cannot remove a retired source; delete that source in Channels DVR to clear it. The page changes nothing in Channels DVR by itself. A row that needs a look carries one badge, in this order: *DVR differs*, *Guide doubt*, *Stream vanished*, *No backup*, *To review*.

   **Catalog logos.** If a logo fails to load, coax looks for a replacement only when the stream has no guide ID and its name ends in a hyphen followed by a four-letter US call sign starting with K or W. The replacement must be a single clear match from the same provider. Otherwise the catalog shows initials. Your saved channel logo stays unchanged.

   **Use a provider first.** Select channels and choose *Use <provider> first* for a provider that is switched on. A preview lists every change with the old first stream and the new first stream, with a checkbox each; nothing changes until you press *Apply*. If a channel already has a playable stream from that provider, that stream moves to the top, and the preview lets you pick another when there is more than one. Otherwise, where the provider's catalog gives station ids (FastChannels today) and the channel has no stream from that provider, if its picked groups hold a stream with the channel's Gracenote station, that stream is added at the top, and the preview lets you pick another match when there is more than one. For the other providers today, whose catalogs carry no Gracenote station ids (their tvg-id is not one), *Use <provider> first* only moves streams the channel already has. Names are never used to match here. A channel with neither is left alone and listed as no match among the skipped channels, where you can run Auto-match on them. A disabled stream is never chosen to play first and is never re-enabled.

   On wider screens, switch from *List* to *Grid*. The grid has one column per provider that is switched on. A filled cell shows the stream that would play first from that provider, marked when it already plays first; clicking it saves that stream first at once. An empty cell on a channel with no stream from that provider shows **+** only where the provider's catalog gives station ids (FastChannels today) and a station match exists, which adds that stream first. The column header runs *Use <provider> first* on the selection, with the same preview.

   **Auto-match** suggests a Gracenote station and backup streams for the selected channels, or for every
   channel shown in the current tab. Suggestions are only held, never applied for you: they appear under **To review**, sure ones
   already checked, and stay there through reloads, other devices and restarts until you press **Save**, which
   applies only the checked ones, or **Discard**. Unchecked suggestions stay to review after a Save. A channel
   that already has a guide, or that you marked *Left as is*, gets backup suggestions only. The filters above the
   table (*Needs attention*, *Unmatched guide*, *No backups*, *To review*, *Left as is*) and the counters at the top count the current tab within the chosen lineup and group; *Other tuners* ignores the filters and search. If nothing to review is on this tab in the chosen lineup, pressing *To review* takes you to the tab that holds it in the chosen lineup. *No backups* counts only backups that can play (not disabled, not vanished from the provider).

   What Auto-match trusts, learned from real lineups:
   - **Provider guide ids are checked against the name.** Providers reuse one guide id on unrelated channels (one
     lineup had the same id on a CBS, an NBC Sports and a local station). A shared id makes a sure backup only
     when the names agree: a shared word, or a rename that keeps the start (*MS NOW* and *MSNBC*, never *FX* and
     *FOX*). Otherwise it is suggested unchecked.
   - **Look-alikes on free streaming services** (groups named Pluto, Tubi, Samsung, Xumo, Plex, Local Now, Peacock
     Live and similar) are often a different channel with a similar name (*NHL* for NHL Network). Their streams are
     suggested as backups only through the channel's own Gracenote station or call sign, never by a
     similar name or a shared guide id. FastChannels TVE and
     Fubo groups are matched by name as usual.
   - **Channel, Network and TV are not always filler.** *NFL Channel* and *NFL Network* are suggested unchecked,
     while *USA* and *USA Network* are the same channel.
   - **Call signs.** A call sign in the name (*CBS 2 WCBS New York*, *NBC WNBC*, *(KSHB)*) is searched first. A call
     sign that is only a guess (a bare word beside a network name, or the provider's guide id) is taken, when the name
     names a network, only by a station of that network, so *NBC 4* with a provider id for WABC never matches WABC, and it never
     beats a station with the exact name.
   - **Retired Gracenote records** (*DNU*, *Channel Not Available*, *No longer available*) are never offered. A
     streaming-only record with a channel's short name ranks after the real channel, and a network's national
     record (no schedule of its own) last.

   Saved backups follow the **provider priority**, the order of the Providers page (move a provider with the
   up and down arrows on its card). A match from a higher provider goes ahead of the channel's streams from
   lower ones, so with an HDHomeRun first, FastChannels second and IPTV last, a local channel plays from the
   antenna and fails over to FastChannels, then IPTV (except in Channels DVR when the antenna is the channel's first
   stream and Channels DVR has that tuner; see [HDHomeRun](#hdhomerun)). Streams you ordered by hand, in the side panel or the streams dialog, keep their order.
6. **Guide.** Each channel uses one guide source, never two:
   - **Gracenote**: coax searches Channels DVR's station database and suggests the best match with a
     confidence score, stations in your *Auto-match region* first and US English feeds ahead of other
     languages when the match is otherwise equal (foreign-language feeds are labeled). Channels DVR then uses
     its own guide data for that channel. Best when it matches. If a station cannot be found, tick *Deep
     search* in the guide dialog: it tries many spellings of the name (NYC for New York, + for Plus,
     run-together words, fewer words) and is slower.
   - **XMLTV**: use the provider's guide for that channel; pick the XMLTV channel id from the list.
   - **None**: no guide data.

   Gracenote is the default: a new channel starts as Gracenote, and the provider's tvg-id is kept only as a
   hint for Auto-match until a station is picked. A channel you set to XMLTV stays XMLTV. Picking a Gracenote
   station clears the channel's XMLTV id, and picking an XMLTV id clears its station. Auto-match works the
   same way: a matched station replaces the XMLTV id.
7. **Lineups.** A default lineup holds all channels. Add more lineups if you want separate sources in the
   DVR (for example kids or sports). The switch on a lineup's card turns it off: its playlist is served empty,
   so Channels DVR drops its channels, and they come back with the same numbers when you switch it on.
   A lineup's id comes from its name. Coax refuses a new lineup whose id would share a Channels DVR
   source with another lineup (an id taken from the name gets a number appended instead), and refuses
   edits that would newly collide. Source keys ignore every character but letters and digits, so
   `news-hls`, `news_hls` and `newshls` are one source, as are a split lineup and one named like its
   HLS part (`news` beside `news-hls`); delete one lineup and recreate it under another id instead
   (a lineup's id cannot be changed). A config that already has such a pair
   still loads; edits that do not change the collision still save.
   To number a lineup like your cable or satellite box, edit it and pick a lineup under *Use a TV provider's
   channel numbers* (the cable, satellite and streaming lineups Gracenote lists for your Auto-match region, such as
   Xfinity or DIRECTV). Numbers are then handed out in this order:
   - **HDHomeRun channels keep the tuner's own numbers** (2.1, 4.1 ...). The switch *HDHomeRun channels keep the
     tuner's numbers* turns that off, and they are numbered like every other channel.
   - **A channel the TV lineup carries takes its number there**, found by Gracenote station, then call sign, then
     name. The name covers a network the lineup lists under another station (a West coast lineup has TNT's
     Pacific feed, your channel the East one) and a channel with no station yet (FOX Sports 1 is FS1). When the
     lineup has the network's SD and HD feeds on two numbers (Xfinity puts CNN on 56 and CNN HD on 1111), the
     channel takes the HD one, whichever feed it is.
   - **A second channel on one number** (two feeds of FS1) takes the first free number after it, never a number
     the TV lineup uses for something else.
   - **A channel the lineup does not carry** stands beside the channel most like it there, on the first
     free number after it: the local station of its network (FOX's own station beside your FOX affiliate), else a
     station sharing a word of its name (AccuWeather beside The Weather Channel, ESPN8 The Ocho beside ESPN). In
     a crowded part of the lineup the first free number can be some way after it.
   - **Every other channel** (a channel like nothing in the lineup, and the event slot and team channels, which are never listed but hold their numbers) goes into its own block, numbered in coax order from *Number other channels from*. Left empty, the
     block starts at the next thousand after the TV lineup's highest number, and one thousand further when that
     number is in the last 200 of its thousand (a lineup ending at 1500 gives 2000, one ending at 1800 gives
     3000), so the lineup can grow without reaching the block. Set a number to keep the block where it is.

   The channels numbered from the TV lineup are also a group of their own, named after it ("Xfinity San
   Francisco lineup"): switch it on under *Channel collections* (step 8) like any other group, and Channels DVR
   gets a collection of exactly those channels beside the ones for your groups.

   Event slot and team channels are never listed but keep their numbers, so tagging or untagging an event group
   moves nobody else. This replaces
   *Start numbering at*, and it only shows in Channels DVR while the source uses coax numbers (not
   *Ignore playlist numbers*, step 8). On the *In Channels DVR* tab, a lineup that numbers channels itself (a start number, a TV provider's numbers when they can be read, or Channels DVR's own numbering) shows the sent number in a read-only box, with *Start number*, the TV lineup's name, or *DVR numbers* under it; change it on the Lineups page. Other rows show and edit the channel's own number. A channel can be in several lineups, with a row in each. coax rereads the lineup's numbers weekly, so a provider renumbering reaches Channels DVR on
   its own.
8. **Add each lineup to Channels DVR.** On the *Lineups* page, press **Add to Channels DVR** on a lineup and
   pick:
   - **Guide data**: Gracenote, XMLTV, or Gracenote with XMLTV as the fallback.
   - **Channel numbers**: use coax's numbers, or let Channels DVR number them from a start you choose.
   - **Channel logos**: coax's logos or the guide's.
   - **Source name**: how it appears in the DVR's Sources list.

   To fill a lineup with what the TV provider carries, press **Match** (with the TV lineup's name) on the lineup's
   card. coax goes through the TV lineup's channels you do not have yet and looks for a stream of each: in
   FastChannels first, then in the picked groups of your other providers, and only among streams of the TV lineup's
   own country. A sure match (the same Gracenote station, call sign or name) becomes a channel in the lineup,
   switched on, with every sure stream as a backup. A doubtful match is added switched off and listed under **To review** on the Channels page with its
   confidence, and plays nowhere until you switch it on (or tick *Reviewed* in its Guide dialog to leave it off). Channels you already have are not
   changed, and pressing Match again adds only what is new. Switch off the channels you do not care for
   afterwards.

   Every coax source tells Channels DVR it has 6 tuners. coax holds each provider to its own line limits itself:
   a channel tuned while every line its streams could use is taken, backups included, plays a 10-second screen
   that says "We've reached our stream limit", then ends. Stop another stream and tune again.

   coax creates the custom source in Channels DVR for you (MPEG-TS, coax's M3U and XMLTV addresses), loads its
   channels and starts a guide download. You do not need to open Channels DVR's settings.

   **It stays in sync on its own.** After that, every change you make in coax (adding, removing, renaming or
   renumbering channels, new guide matches, logos) is pushed to Channels DVR a few seconds later: coax refreshes
   the source and, when channels or guide ids changed, downloads the guide again. The same happens when a
   provider's channel list refresh renumbers a lineup sorted by provider number. There is no *Refresh* button to
   press in Channels DVR. *Sync now* on the lineup card forces it, and the card shows when it last synced.

   When a channel gets a new number, or a channel lands on a number another channel used to have, coax also asks
   Channels DVR to refresh its whole guide. Channels DVR keeps guide data by channel number, so without that a
   renumbered Gracenote channel shows no programs (or the old channel's): reloading the source does not fix it. If
   that refresh does not go through, the lineup card says so, and coax tries again every 5 minutes.

   **Channel collections.** Channels DVR's Channel collections are the channel tabs its apps show (Settings >
   Channel Collections, applied to clients in Client Settings). Once a lineup is in Channels DVR, open *Channel
   collections* on its card: it lists the lineup's groups (the provider's grouping, or your own group names, and the
   TV lineup's own group when the lineup takes a TV provider's channel numbers) with
   how many channels each has. Switch a group on and coax makes a collection with the group's name and keeps it
   current with every sync: channels that join the group are added, channels that leave it or are switched off
   are taken out. Two lineups that switch on the same group share one collection.

   **Import every group** at the top of that list switches every group on, and each new group as it appears (a
   group you add later, the TV lineup's own group). A collection you already have with a group's name gets the
   channels added and keeps yours, without asking; otherwise coax makes one. Switch a single group off and it
   stays off. Switching *Import every group* off changes nothing that is already on.

   If Channels DVR already has a collection with that name (letter case and spaces aside), coax asks once:
   **Add to your collection** (the default) or **Make a separate one**, named "<group> (coax)". It remembers the
   answer, and you can change it later: *Make a separate one* on a group added to your collection, *Add to your
   collection instead* on a separate one. In any collection, coax only ever removes the channels it added:
   channels you put there by hand, coax's channels included, stay, and so do its name and rules. Switching a group
   off takes coax's channels out; a collection coax made is deleted only when nothing of yours is in it. Renaming
   a group is a new group: the old name stays switched on with 0 channels until you switch it off.

   coax knows a collection by its id and by the name it had when coax linked it. If you rename a collection, or
   coax is pointed at another Channels DVR, coax no longer treats it as its own: it leaves it alone and switches
   that group off. It does the same when you delete your own collection, or when coax's was deleted and a
   collection of yours now has its name. When the last lineup in Channels DVR that switches a group on leaves, the
   group is switched off too. Switching a group on again asks again. One exception: if Channels DVR lists no
   collections at all while groups are on, coax changes nothing (an empty answer is not proof they are gone);
   switch those groups off to clear them. Backups include coax's record of the channels it added.

   To add a source by hand instead, use *Custom Channels* with stream format
   **MPEG-TS**, the source URL `http://<coax-host>:7780/output/m3u/<lineup>.m3u`, and, for XMLTV guide data,
   `http://<coax-host>:7780/output/xmltv/<lineup>.xml`. A source added by hand is not kept in sync. In `/output/m3u`,
   [antenna channels](#hdhomerun) can point at the tuner of the Channels DVR set in Settings. For another DVR or any
   other player, use `http://<coax-host>:7780/livetv/<lineup>.m3u`, which plays everything through coax.

The *Status* page shows live sessions, viewers, which line each channel holds, refresh results, and the log.

Each playing channel's card lists every stream of the channel in its saved order, with its name, provider,
group and stream id (hover a cut-off name to see it in full). The stream playing is marked *Playing now*;
*Blocked* means Smart Standby is resting it: the pill shows the time left, hovering it shows why, and clicking
it unblocks the stream at once. *Disabled* means you turned it off.

- **Switch** moves playback to that stream right away. With transcoding off, coax probes the other stream's
  format first (one segment, or a few seconds of MPEG-TS) and keeps playing if its codec, resolution, frame rate
  or audio format does not match the stream playing now, since the picture would freeze until a retune. The
  sample is read on a connection of its own: another line, or the line playing when its *Max streams* is 2 or
  more and one is free. Where there is none (one line with one connection, or no limit set), or the
  Switch had to stop a browser *Watch* for its line, the switch goes ahead unchecked, as before, and a stream
  whose format cannot be probed still switches (see
  [Offline placeholders and failover](#offline-placeholders-and-failover)).
  An antenna stream is refused there on a channel that started without transcoding, because coax always converts it.
- **Disable** turns a stream off without removing it: it stays listed (dimmed), but coax never tunes it, never
  uses it as a backup and never moves it up. Disabling the stream that is playing moves the channel to the
  next enabled stream at once (with transcoding off, when a spare line can be read, coax probes that stream
  first and stays on the disabled stream until the next tune when the switch would freeze the picture). Untick it to use the stream again. One stream of each channel always stays
  enabled. The same checkbox is in the channel's stream editor on the *Channels* page. An antenna channel saved
  twice (from the tuner and through Channels DVR) is one stream here, and *Disable* covers both.
- **Drag** a stream by its grip (or focus the grip and press Alt with the up or down arrow) to change the
  channel's order. It is saved when you let go; the stream playing now keeps playing. The first enabled
  stream is the main one for the next tune, and at a failover coax tries the backups by score (below), using
  this order to break ties. Smart Standby still moves a stream that causes real trouble, as it does after any reorder.

Use these when a stream is bad in a way coax cannot see, most often sound off the picture. coax does not
detect that: no check tells a feed whose sound is off from a good one reliably enough to act on. A feed that is
out of sync is almost always built that way by the provider, so it plays the same in any player (try it in VLC)
and tends to stay that way. Disable it and coax will not use it again.

### Channels DVR monitoring

With your Channels DVR set in Settings, the Status page also shows what Channels DVR itself is doing, not only
the channels coax serves. *Now playing* has one card for each channel coax is streaming: the program's artwork
and progress, then each device watching it with its own *Stop*, address and internet provider. Anything else
Channels DVR plays (recordings, videos, other sources' channels) has a card of its own beside them; several viewers
of one channel share a card, and each viewer is counted once. A *DVR* card beside it lists what is recording now, what is
coming up in the next 24 hours, how many tuners are in use and how much disk space is free.

- **Position, pause and Stop** come from the Channels app on the device itself (port 57000). coax can only
  reach devices on your local network, so a device away from home shows what it plays but has no position and
  no Stop. The web player in a browser cannot be stopped from coax either.
- **Stop** on a recording ends it now. The part already recorded is kept.
- **Skip** on an upcoming recording from a series pass skips that one airing; the series pass stays, and
  **Unskip** brings the airing back. **Cancel** removes a one-time recording.

The *DVR* page in the sidebar is the history: total sessions, hours watched, devices and the top channel for the
last 24 hours, 7 days, 30 days or year, hours watched per day, the top devices and channels, and every session,
searchable and filtered by device. coax reads Channels DVR every 10 seconds to build it and keeps one year of
history in `dvr-history.jsonl` in the data folder.

## Settings reference

The *Settings* page, in six sections picked from the menu beside it (above it on narrower screens): **General**,
**Guide**, **Transcode**, **Outputs**, **VPN** and **Access**. Outputs is where channels and on demand titles go: Channels DVR,
Kodi, Plex, Jellyfin and Emby, any number of them at once. A board at the top has an on/off switch for each platform but
Kodi, which needs none, with each platform's settings below it. The Plex, Jellyfin and Emby switches cover both their on demand and Live TV features;
switching one off clears both. The menu shows what three sections are set to: the transcode format, which outputs are on,
and whether the VPN is on with how many of its endpoints are switched on. One *Save* covers every section. Everything is
saved in `data/config.json`.

| Section | Setting | What it does |
| --- | --- | --- |
| General | Base URL | Required. The address written into the M3U stream links and the video on demand files. Must be reachable from the DVR. |
| Outputs | Channels DVR | The Channels DVR switch in the Outputs board (on by default). Off is a pause: coax stops syncing lineups (and refuses *Add to Channels DVR*), stops extending recordings, and adds no on demand titles to Channels DVR; the lineup playlists are still served, and what is already in Channels DVR stays. Switched back on, it pushes what changed meanwhile. |
| Outputs | DVR server URL | In the Channels DVR card. Your Channels DVR, `http://IP:8089`. Needed for Gracenote search, tuner sharing, recordings, event channels, Channels DVR's channels on the Guide page, video on demand and Add to Channels DVR. |
| Outputs | Channels DVR backups, maintenance, clients and Trash | Four cards that read your Channels DVR and, for an admin, change it. Each has its own Refresh, and nothing here is part of Save. **Backups** lists the backups Channels DVR keeps: *Back up now* makes one, and each can be downloaded, deleted or restored; *Restore from file* restores a backup you pick from this device. A restore restarts Channels DVR and cuts every recording in progress, so coax asks first and then says whether the DVR came back. **Maintenance** has a button for each upkeep job of Channels DVR (scan personal media, prune removed media, reindex search, update movie info, update audio fingerprints, fetch guide updates, download the whole guide again, refresh virtual channels, refresh station logos, reprocess commercials, clear the streaming cache). A button only starts the job; Channels DVR does the work. Downloading the whole guide again and clearing the cache ask first. *Move missing content to Trash* moves the listed items whose file is gone, and leaves alone a file that is back on disk. **Clients** lists every device Channels DVR knows. Click one to see its settings beside the global ones, rename it, remove it, set one setting or put it back to its default, pick its sidebar (15 items at most), type its channel collections, copy every setting from another client or from the global settings, or reset its settings (the sidebar and channel collections are kept). **Trash** is a list only: empty it or bring files back in Channels DVR. A manager sees the lists without the buttons. |
| Outputs | Kodi | The address and each lineup's ID to type in the `pvr.coax` add-on. There is nothing to switch on. See [Live TV in Kodi](#live-tv-in-kodi). |
| General | Recordings | Limit saved recordings by age in days or total size in GB. Zero disables that limit. Cleanup runs daily and after a recording ends. |
| General | Time zone | For the backup schedule, log times and the Guide page. Empty means the `TZ` variable, else UTC. |
| General | Port | The port coax listens on inside the container (7780). Takes effect after a restart; leave it unless you know you need it, and change `HOST_PORT` instead. |
| General | Auto-match region | Country and postal code. Auto-match only trusts Gracenote stations in these areas' lineups. Add several if you watch channels from several countries. The [Guide](#guide) page matches by name only for these countries. |
| Guide | Standalone XMLTV sources | Extra guide feeds for the per-channel XMLTV picker, each with its own refresh interval, besides each provider's own feed. |
| General | Backups | Daily backup on or off, the time (03:30 by default) and how many to keep (14). Backups hold every setting, provider, channel and lineup, plus Smart Standby history, the bell, each channel's stream history, the Channels DVR viewing history, the game channels' numbers and Record requests, Plex's resume points and watched marks, and the accounts with what each may watch (see [Users](#users)). *Back up now*, *Restore* (which backs up the current state first), *Download* and delete are on the same card. |
| Transcode | Transcode | `off` (the default, passthrough) or one fixed format such as `1080p60` (recommended). Antenna channels that play through coax are converted even when off. See [GPU transcoding](#gpu-transcoding). |
| General | Sports schedules | *TheSportsDB API key* (optional): adds leagues ESPN does not cover and is a fallback when ESPN is down, and describes event slots no league covers. A paid (premium) key adds every game of the day and TV listings by country. See [Sports](#sports) and [Event channels](#event-channels). |
| Transcode | Always send Dolby Digital 5.1 (640 kbps) | Transcoding only. Every channel goes out as Dolby Digital 5.1; off means AAC stereo at 192 kbps. See [Presets](#presets). |
| Transcode | Audio language | Transcoding only. The language coax plays when a channel carries it; otherwise the provider's main track. |
| Transcode | Quality limits for coax's apps | The most a live stream may use, one choice for Home and one for Away: no limit (the default), a picture height or a bitrate. See [Quality limits](#quality-limits). |
| Outputs | Plex | Serve on demand titles to Plex (off by default), the identity server URL (the `coax-plex` admin address, `http://IP:33400`, required when on), the identity folder (`/plex-identity`, where the compose file mounts `coax-plex`'s config) and the port Plex apps use (32499). **Connect to Plex** is the one Plex sign-in for everything coax does with Plex. It works without the Plex server: coax keeps the sign-in to read Plex's guide (*Plex guide data*, below). With the Plex server switched on, the same sign-in claims the server for your Plex account and sets it up. **Disconnect** forgets the sign-in and takes Coax out of your Plex account (a coax started without the Plex server cannot remove it: Coax stays listed in your Plex account until you remove it there, or press Disconnect once the Plex server is set up). The status line shows the port, the certificate, the connection, the libraries and the metadata progress (*Plex details looked up*). *Convert for apps that cannot play a title as it is* (on by default), *Always convert old formats* (off by default) and *Also convert 4K, HDR and Dolby Vision video* decide whether coax converts for apps that cannot play a title directly. See [On demand in Plex](#on-demand-in-plex). |
| Outputs | Plex guide data | *Fill channels without programs from Plex's guide* (off by default). It needs **Connect to Plex** (any Plex account; no Plex server) and an Auto-match region. After each guide refresh coax looks for each channel's Plex station by call sign and name, and keeps it only when the station lists the same shows at the same time as the channel's own guide. A channel that got no programs from its own guide in a lineup then gets that station's programs in the lineup's XMLTV, for Kodi, Jellyfin and any other player that reads it. A channel with programs of its own is left alone. The card lists what was matched. |
| Guide | Free Gracenote listings | Lineups from the public listings grid that zap2it became (United States and Canada, no account). Pick a country, type a postal code, press *Find lineups* and add your cable, satellite or antenna lineup; add as many as you like, then save. A channel with a Gracenote station and no programs from another guide then gets that station's next 14 days in the XMLTV coax serves to Kodi, Jellyfin and other players. Each lineup is downloaded in the background twice a day, and at once when a channel gets a station it carries. A failed download keeps the listings already there and is tried again after an hour. Channels DVR keeps using its own Gracenote guide, and the Guide page's search does not include these programs. It is an unofficial web address that the site can change or block at any time. |
| Outputs | Jellyfin | Put on demand titles in Jellyfin (off by default): the Jellyfin URL (required when on), and either **Connect to Jellyfin** (Quick Connect, no key needed) or an API key (never shown again in full); the folder as coax sees it (`/jellyfin`, where the compose file mounts `JELLYFIN_FOLDER`) and as Jellyfin sees it (`/media/coax` by default). **Disconnect** forgets the Quick Connect sign-in, *Check folder* tests that coax can write the folder, and *Sync now* updates Jellyfin at once. See [On demand in Jellyfin](#on-demand-in-jellyfin). *Serve live channels to Jellyfin* (off by default) is separate: same URL and credential (an API key or a Quick Connect sign-in is accepted, but a Quick Connect token may lack the *ManageLiveTV* permission and Jellyfin refuses provisioning then — use an API key if that happens), one tuner and coax-XMLTV guide per lineup added from the Lineups page, kept in step automatically. Off is a pause: the tuners stay in Jellyfin. See [Live TV in Jellyfin](#live-tv-in-jellyfin). |
| Outputs | Emby | Put on demand titles in Emby (off by default): the Emby URL and API key (both required when on; the key is never shown again in full), the folder as coax sees it (`/emby`, where the compose file mounts `EMBY_FOLDER`) and as Emby sees it (`/media/coax` by default). *Check folder* tests that coax can write the folder, and *Sync now* updates Emby at once. See [On demand in Emby](#on-demand-in-emby). *Serve live channels to Emby* (off by default) is separate and uses the same URL and API key: one tuner and coax-XMLTV guide per lineup added from the Lineups page, kept in step automatically; off is a pause. See [Live TV in Emby](#live-tv-in-emby). A lineup added to a live destination carries a block on the lineup in `config.json` (`lineups[].jellyfin` or `lineups[].emby`: `{tuner_id, guide_id, name, added_at, dest_url}`); its presence is the opt-in, and coax only ever removes the tuner and guide whose ids it recorded there. |
| Users page | Users | Who may sign in: each user's name, password and role, what they may watch, profiles and PINs, *App password* for IPTV apps, devices, Block and [invite links](#users). From coax's own apps a signed-in user can change their own password and email address; nobody signs in with the email, and coax sends mail only for invites and for *Send a test*, through the mail server you set up. See [Users](#users). |
| Access | Require sign-in at home | Off by default. On, browsers, coax's own apps and the Kodi add-on sign in on your home network and Tailscale too. It needs an account first. See [Remote access](#remote-access). |
| Access | Collect captions | Off by default, admins only. On, coax's own apps send the closed captions of every channel they play, shown or not, to teach coax to find ads. To find the ads of protected channels, the apps send their captions to coax also with this off: it then writes none down, and holds the last words in memory only while the channel plays. With it on, the channel, the time and the words are kept for 14 days in `captions` in the data folder, not who watched, and nothing leaves your server. |
| Access | Devices | The devices signed in to coax's own apps and the Kodi add-on, with their account and when each was last used. *Revoke* signs one out, *Link a TV* opens the page where you type a TV's code. See [Client apps](#client-apps). |
| Access | Tunnel | The Cloudflare Tunnel for reaching coax from anywhere without opening a port. See [Remote access](#remote-access). |
| Access | Secure address at home | An `https` address for your home network, on your own Cloudflare domain. See [https at home](#https-at-home). |
| Access | Mail server | Optional, admins only: lets coax mail an invite link and check the email address of the person accepting it. See [Mail server](#mail-server). |
| VPN | VPN and WARP | Where provider traffic leaves by, per provider. Add one endpoint per Gluetun container (one per VPN provider or location) and one for WARP, each with its SOCKS address; *Test this endpoint* proves the tunnel, its exit IP and, for WARP, that Cloudflare reports `warp=on`, then measures each provider through it. *Apply location now* moves a Gluetun to another country, city or server without a restart. *Test paths* measures every provider against every endpoint, one at a time. *Automatic* keeps each provider on its own best path, *Fixed* keeps your choice, and *Send every provider through* pins one path for everything. *Measure every* sets how often a round runs (6 hours by default). A new pick applies at the next tune; a playing stream keeps its address until it moves to another provider's stream (a Switch, or an HLS failover), which leaves by that provider's route. See [Choosing the path](#choosing-the-path-vpn-and-warp). |

The **Guide** section shows where each channel's guide comes from. *Where your guide comes from* lists the sources in
the order coax tries them: Channels DVR's Gracenote stations, each channel's own XMLTV guide, FastChannels by station,
and the channels that have no guide at all, each with a count. A channel counts as having a guide only when
its feed has programs for it that have not ended; a feed not read yet counts as having them. *Guide sources* lists every
XMLTV feed coax reads for a channel's own guide or for FastChannels by station (a provider's, a FastChannels native
guide or a standalone source), with when it was last read, how many programs it holds and how many days ahead it goes
for the channels that use it (a warning when none of them has programs left), how many of its channels' XMLTV ids it has
no real programs left for (a placeholder or only the channel's own name every hour counts as none, as for No guide), and
any error it reported. After a source's address changes, its figures are the old feed's until the next guide refresh,
and its row says so. *Standalone XMLTV sources* is on the same section.

**Kodi, Jellyfin and Emby.** *For other players* in the Outputs section shows each lineup's M3U (the `/livetv` address), XMLTV and HDHomeRun
addresses, and the Xtream Codes server address, each with a copy button. Kodi (IPTV Simple Client), Jellyfin and Emby (Live TV) read a playlist and a guide address; use the
same lineup you use for Channels DVR. A channel shows programs in those players when its guide is an XMLTV id, or when
FastChannels has programs for its station. If the XMLTV file lists a Gracenote channel but still has no programs for
it after the other guide sources run, coax checks the saved Channels DVR guide for that exact station. It fills the
empty listing with Gracenote episodes and movies that have individual program IDs. It never copies XMLTV programs
back from the DVR.

**IPTV apps (Xtream Codes).** Apps such as TiviMate, IPTVX and IPTV Smarters can add coax as an Xtream Codes
server. On your home network and Tailscale the server address is coax's address (`http://<coax>:7780`), with any
user name and password. Away from home, through the Cloudflare Tunnel, the server address is the tunnel's address and
the login is an account's name with its *app password*: on the Users page, open the user and press *App password*,
which makes one and shows it once. A person can also make their own on the [welcome page](#users). The account's own password never works here, because an app puts its password in every stream
address and playlist it saves, and the account's own password can do everything its role allows; an app password only
plays channels and reads the guide. Making a new one or Revoke stops the old one in every app. Plays through it are
listed in Logs > Audit. The app gets every channel of the
lineups that are switched on that its user may watch (see [Users](#users)), each once, sorted into its group, with
the lineups' guide. On your home network an app password picks that user's channels; any other login gets the
default user's. Streams play through coax
like a Channels DVR tune, so they use your provider lines the same way. Live channels only: no on demand or
catch-up through this.

**Plex (HDHomeRun).** coax shows each lineup as an HDHomeRun tuner for Plex Live TV, or Emby and Jellyfin set up
with an HDHomeRun tuner. It answers the same network searches real HDHomeRun hardware and tuner emulators do (UDP port 65001 and SSDP), so with
[HDHomeRun discovery](#run-it-without-a-vpn) set up, Plex's Live TV & DVR > Set up Plex DVR lists every lineup that
is switched on, named "coax" and the lineup's name. Plex finds the channels and brings its own guide. Without it,
or if Plex does not list them (Plex on the same machine as coax, or on another network), type coax's address yourself:
`<coax>:7780` adds the first lineup that is switched on, and `http://<coax>:7780/hdhr/<lineup id>` any lineup (the
lineup id is in the lineup's M3U address). Home network only.

Per-provider settings (stream format, refresh interval, lines and stream limits, groups, auto add, video on
demand) are on the *Providers* page; see [First run](#first-run).

### Mail server

Optional. In Settings > Access > Mail server, enter your mail provider's host, port, user name, password and a *From
address*, and press *Save*. Port 465 is encrypted from the start; any other port has to offer STARTTLS, or coax does
not send. The password is never shown again, and it is hidden in problem reports and, when it has 6 or more
characters, in the log. If you change the host, port or user name, coax forgets the saved password, so it is never
sent to a server you did not type it for: enter it again. Only admins can see or change these settings. To try them, type an address under *To* and press
*Send a test*, which saves the settings first.

With a passed test:

- **Email it** appears on an invite that has an email address, both in the dialog and in *Waiting invites*. coax mails
  the person a new link, built from coax's current address, and the old link stops working. The end date stays the
  same. This is how to fix an invite whose link died because the free tunnel's address changed.
- **Verify email on invites** can be switched on. Each new invite then needs an email address. The person accepting it
  presses a button to get a six-digit code at that address and types it in; a code works for 10 minutes and 5 tries,
  and at most 3 are sent per invite in an hour. So a link passed on to someone else is not enough. Invites without an
  email address, made before the switch was on, need no code.

Changing any mail server setting asks for a new test; the switch stays as it was. While it is on and the settings have
not passed a test (after a change, or when a later test failed), no new codes are sent, so **invites with an email
address cannot be accepted until a test passes or you switch *Verify email on invites* off**. A person who already has
a code that has not run out can still use it.

## How playback stays smooth

IPTV feeds are uneven. Segments arrive late, a provider stalls, refuses a request, restarts a channel, or
swaps a dead channel for a black "offline" clip. coax's stream engine absorbs this so Channels DVR gets a
steady stream at real time, the way an HDMI encoder delivers one. Every tune runs its own engine process on
one provider line; the engine holds the cushion and the hub keeps the connection alive around it.

### The reserve

- **The cushion lives in coax, not in the players.** On HLS the engine joins about 60 seconds back in the
  provider's playlist (at least 3 segments, or the whole playlist if it is shorter), so you watch about a
  minute behind live. It sends about 4 seconds ahead to Channels DVR and keeps the rest as its reserve. On
  MPEG-TS the reserve is the burst of recent video the provider sends on connect, usually about 20 seconds.
- **When the provider is late,** the reserve keeps video flowing. When it catches up, HLS downloads the
  segments it missed and the reserve refills.
- **Paced by timestamps.** Video leaves coax at exactly real time, timed by each frame's timestamp rather
  than by bytes, including through a switch to a backup with a different bitrate or frame rate.
- **A drained reserve.** If the provider falls behind for longer than the reserve covers, the log shows
  `reserve: empty` (HLS) or `reserve empty` (MPEG-TS), and video arrives only as fast as the provider sends
  it. This is the line that matches visible buffering. With transcoding off, the HLS reserve comes back on
  a retune, and the MPEG-TS reserve through a fresh connection's burst. With transcoding on, coax refills
  it by playing slightly slower; see [Refilling the reserve](#refilling-the-reserve-3-slower).

### Keepalive

Whenever the engine has no video to send for 2 seconds (3 on MPEG-TS), it sends MPEG-TS null packets, which
every player discards, so Channels DVR keeps the connection and a recording keeps going. The log shows
`sending keepalive packets` and then `video flowing again after Ns`. Occasional short gaps are normal.

### The message on screen
When a channel fails to tune, or its stream stops and coax has nothing else to play, coax shows a message in place of
the picture. It gives the reason, such as `The source answered HTTP 403 (Forbidden).`, and one of these:

- **Retune this channel to switch to its backup stream.** coax checked that a backup sends video. The failed stream is
  skipped for a while, so the next tune starts on the backup.
- **This channel has a backup stream, but coax cannot check it now.** The backup needs a line that is in use, and coax
  never opens a second connection on one.
- **No backup source was found.** coax keeps trying the stream, and the picture comes back by itself when it does. After
  a failed tune the message then says **The channel is back** and asks for a retune, since the stream's format can differ
  from the message's and freeze the player.

At a tune the message comes after about 7 seconds when the channel has no other stream. With backups it comes once coax
has tried them, which can be later than Channels DVR waits. There is no message while Channels DVR records the channel
(this needs the Channels DVR address in Settings). A recording that starts on a channel that already fails can hold a
few seconds of it, until coax sees the recording. A 4K HEVC stream that stops shows none, since making one takes too
much CPU, and neither does a stream in a format coax cannot make itself, such as VC-1 video. Such a stream plays
normally; only the message is missing. If another viewer on the same Channels DVR is on the channel, a retune can rejoin
the failed stream, because Channels DVR shares its tuner. Lineups served as HLS and a tune refused because every line is
in use show no message.

### Offline placeholders and failover

Two feeds of the same channel are separate encodes that can run minutes apart, and providers do not send the
clock time needed to line them up, so a switch to a backup always jumps forward or back in the program.
coax therefore stays on the feed you are watching through anything it can ride out, and switches only as a
last resort.

**Failover needs transcoding.** With transcoding on, coax sends one fixed format whatever the feed, so a switch
to a backup is seamless. With transcoding off, the provider's stream reaches Channels untouched, and a backup
often uses a different audio format (AAC on one, Dolby on the other) or frame rate. Players set their decoders
up when a stream starts, so that change freezes the picture until you retune. With transcoding off, coax
therefore switches to a backup on its own only while a channel has not shown any picture yet (a stream that
is dead when you tune): no player has set anything up at that point. After the first picture it never does: wherever the table below says coax switches to the next
stream, with transcoding off it keeps retrying the stream you tuned instead. An antenna channel playing through coax
is the exception: it is always converted, so it fails over with transcoding off too. A new tune still starts on the
best stream, so a blocked or recently failed stream is skipped then. **Switch** on the Status page still works:
coax probes the other stream's format first and stays where it is when that format differs from the stream
playing now (another codec, resolution, frame rate or audio format): the Status page says why, and the picture
does not freeze. A probe that cannot read the stream still switches, as
before, so the picture may freeze and need a retune. The sample goes out on a connection of its own (another line, or
the line playing when its *Max streams* is 2 or more and one is free): with one line of one connection, a line
with no limit set, or a line taken from a browser *Watch*, there is none to read it on and the switch is not
checked.

| Situation | What coax does |
| --- | --- |
| Late segments, stalls, stale playlists, provider restarts, refused or timed-out requests | Keeps retrying the same feed. On HLS, video that comes back within about a minute is fetched from the playlist, so you continue where you were. Busy answers (429, 503, 509) back off, honoring `Retry-After` up to 30 seconds. |
| Video is lost on HLS: a broken segment is skipped, or an outage outlasts the provider's playlist | The timeline continues across the gap: the picture moves on instead of freezing with silence. |
| The provider's playlist ends (HLS), often right after a burst of proxy errors | Stays on the feed while the reserve lasts, since this is usually a passing hiccup. If the reserve runs low it switches to the next stream without blocking anything. Only an ended playlist that lasts a full minute counts as an offline placeholder, which blocks the stream. |
| The provider redirects to its offline placeholder (MPEG-TS) | Switches to the next stream at once, blocks the stream, and never plays the placeholder. |
| Most segments in the playlist need a DRM license (FairPlay, Widevine, PlayReady; HLS) | coax cannot decrypt it. A FastChannels stream that one of your DRM bridges lists plays through the bridge from then on. For any other, coax switches to the next stream at once, blocks the stream, and writes it to the Status page's timeline. It does not switch back to it for 10 minutes, on any failover; if every stream is DRM, it stays on the feed and checks it again every few seconds. A DRM stretch of half the provider's playlist or less inside a clear feed does not count. Plain AES-128 encryption plays as usual. |
| The connection keeps ending after a few seconds (MPEG-TS) | Keeps reconnecting while the reserve lasts; switches to the next stream only when it runs low. Nothing is blocked. |
| No new video for 60 seconds | Switches to the next stream. It switches sooner when the reserve is nearly empty: on HLS after about three segments (at least 12 seconds), on MPEG-TS after about 8 seconds. |
| The feed's audio and video timestamps start more than 3 seconds apart | On HLS, keeps playing it for up to 30 seconds while it tries the next stream, then switches. On MPEG-TS, a backup like this is passed over at connect time. With no other stream it plays anyway. |
| Slower than real time for 5 minutes | Switches to the next stream. On HLS that means below 0.75x while the reserve drains; on MPEG-TS, below 0.85x with the reserve nearly empty. A feed that is slow but keeps the reserve up never triggers a switch. |
| A backup answers busy (429, 503, 509) when coax checks it | Not held against the backup (the provider may still count the stream just left); coax tries the next backup, and asks again a few seconds later if none answered. A backup that is still busy the fourth time in a row is treated as not answering. |
| No backup on the channel | Keeps retrying the same feed until the provider comes back. |
| Signal errors on an antenna channel coax plays | Switches to a backup that sends video. See [HDHomeRun](#hdhomerun). |
| Sound off its picture with matching timestamps | Not detected. Use **Switch** and **Disable** on the Status page. |

- **Order.** Backups are tried by [Smart Standby](#smart-standby) score, least troubled first, with the
  order the channel's streams are saved in breaking ties. A stream that failed recently, on any channel,
  is tried last, both for a new tune and for failover. That includes a stream that died while you watched with
  transcoding off: coax stays on it, but tuning the channel again starts on a backup. Among the rest, HDHomeRun
  streams come first, then FastChannels, then IPTV, with score and saved order deciding inside each type. A game
  channel keeps its own order instead (see [Sports](#sports)).
  Disabled streams are skipped, and streams Smart Standby has blocked are tried last. A failed feed is left
  alone for 1, 2, 4, 8, then 10 minutes, so a channel whose feeds are all down waits instead of hopping between
  dead feeds.
- **Before switching,** coax checks that the backup answers with a real stream, not the placeholder. Once on
  a backup it stays there as long as it works.
- **Across providers.** A backup on another provider is only offered while that provider has a free line,
  and after a switch coax holds that line for the channel. The Status page shows which stream is playing.
- **At the switch,** timestamps continue where the old feed stopped and the new remuxer starts before the
  old one finishes, so the output does not pause.

### Shared streams

When someone tunes a channel whose stream is already playing, coax adds them to that stream instead of opening it a
second time. It takes no extra provider line. NFL Network and the channel of the game it is airing are one connection,
and so are Channels DVR and Plex on the same channel.

- A viewer gets the stream their own channel would have started on, never a lower choice because someone else has it
  open. A game channel is less strict: it takes any stream known to have the game.
- The new viewer starts a few seconds behind live, out of what coax has already received.
- The stream runs until the last viewer leaves. A viewer whose connection is too slow, or who pauses for long while
  others watch, is disconnected without disturbing the others.
- The Status page shows one card with everyone on it. *Stop stream* and *Switch* act on all of them.
- When Channels DVR tunes a channel to record it, it gets a stream of its own; if no line is free, it shares. Others can
  still join the recording's stream, and a *Switch* then changes the recording too.
- A viewer with a quality limit shares too: coax makes the smaller version from the shared stream, for them alone.
- Not shared: a stream sent as HLS with a viewer who gets MPEG-TS, the Guide page's
  browser player, and protected channels in coax's apps.

### Tuner sharing

Channels DVR shares one tuner, one connection to coax, between every device watching the same channel. A
device that joins later starts at the newest video Channels DVR has, so it cannot use a cushion built up in
the first player. coax keeps the cushion on its side and sizes what it hands out to the devices watching:

1. Every 2 seconds the engine asks Channels DVR (`/dvr/activity`) how many devices are reading the channel.
   It finds the channel by looking up coax's M3U in Channels DVR's sources; if that source is out of date,
   coax asks Channels DVR to refresh it, the same as the *Refresh* button.
2. **A device joins:** coax sends an extra 5 seconds out of the reserve at once. Channels DVR passes it to
   every device on the tuner, so the newcomer starts with a cushion and the others gain one too. This
   happens on every join, including a device coming back.
3. **A device leaves:** nothing is taken back, so the devices still watching keep their cushion.
4. **The floor.** On HLS, head starts stop once the reserve is down to about 20 seconds (two 10-second
   segments), which is what riding out a late segment and failing over needs. On MPEG-TS the total head
   start is capped at the burst depth minus 12 seconds, usually 8 to 14 seconds.
5. **The rebuild.** On HLS, once no device has joined for 2 minutes and the reserve is under 30 seconds,
   coax sends video about 1% slower than real time until the reserve is back to 30 seconds. The players'
   extra cushion moves back into the reserve without the output ever pausing. 1% is too small to see or hear.

Example on an HLS channel with 10-second segments:

| What happens | Lead in the players | Reserve in coax |
| --- | --- | --- |
| TV tunes the channel | 4 s | 56 s |
| Laptop joins | 9 s | 51 s |
| Laptop leaves | 9 s | 51 s |
| Laptop joins again | 14 s | 46 s |
| More joins over the evening | up to 40 s | down to the 20 s floor |
| No joins for 2 minutes, reserve under 30 s | eases down by about 1% | rebuilds to 30 s |

Tuner sharing needs the *DVR server URL* in Settings. Without it, or if coax cannot find the channel in
Channels DVR, every device gets the single-viewer head start and playback is otherwise the same. Keep tuner
sharing on in Channels DVR.

### Recovery

The hub watches each engine from outside and never gives up while Channels DVR is connected:

- **Engine stopped:** restarted on the same line, resuming its timeline from where it stopped.
- **Engine frozen:** no bytes at all for 25 seconds after video has flowed. coax kills it and starts a new one.
- **No real video for 90 seconds** (only keepalive): coax retunes with a fresh engine. Every second retune
  in a row moves to another free line of the same provider when there is one.
- **Between engines** the hub sends null packets itself, so the connection and any recording stay open.
- **Backoff.** The first restart waits 1 second, and each further restart within 10 minutes doubles the
  wait, up to 15 seconds.

The Status page marks a channel as *Unsteady feed* when its last 10-minute summary shows two or more
switches or 30 seconds or more of keepalive. Each channel's 10-minute summaries are kept in
`data/cache/history/`.


### Smart Standby

Pick the streams for a channel; Smart Standby decides which one plays. It watches every stream of every channel,
switches only on real trouble, and keeps the channel's order arranged so the next tune starts on the stream that
has proven itself. It is built for an appliance you leave alone: it acts only on real trouble, never deletes
anything, and reports every change under the **bell**.

**1. Normal IPTV wobble is ignored.** Stalls the reserve covers, catch-ups, refills and A/V holds are what IPTV
does. Smart Standby rides them out and changes nothing. A shaky stream that coax keeps smooth stays where it is.

**2. Backups are tried best first.** Every stream has a score from its last day: each problem counts (an offline
slate most, then a dead stream, no video, a freeze), older problems fade, and clean playback counts in its favor.
When coax has to leave a stream, it tries the others in score order, least bad first, and blocked streams last.
Before switching it confirms the backup is answering; one that is not is skipped for now. If no backup answers,
coax stays on the current stream and keeps retrying.

**3. Bad streams sit out, they are not deleted.** A stream is blocked (not tuned, last on failover) when:

| Trouble | Blocked |
| --- | --- |
| Offline slate from the provider instead of the channel | At once: 12 hours, then 24 hours, then 3 days |
| It stopped working while another stream of the channel worked | The 3rd time within 6 hours: same ladder |
| coax had to restart or retune it (frozen, or no video for 90 seconds) | Never on its own; it only lowers the stream's score |

The ladder climbs when a stream keeps causing trouble within a week. A stream that stops working while every
other stream of the channel is down too is not blocked, since that is the provider or the network. Neither is a
stream that fails during a burst of the provider's proxy errors (HTTP 407), which hit the whole line, not one
stream. If every
stream of a channel is blocked, coax still plays the least bad one. Click a *Blocked* pill on the Status page to
lift a block early.

**4. The stable stream moves up, once.** When coax leaves a troubled stream for one that plays 10 minutes
cleanly, that stream moves ahead of the troubled one in the channel's saved order. If the troubled one was the
main stream, the stable one becomes the main stream, so the next tune starts on it. A blocked main stream is
replaced the same way, by the stream with the most clean playback. A stream that has never played cleanly never
becomes the main stream. One exception follows the provider priority: a main stream from the channel's
highest-priority provider never moves below a stream from a lower-priority provider. While it is blocked, the
backup plays and the next tune after the block starts on it again; only a stable stream of the same provider can
take its place.

**5. No trouble, no change.** The order stays put until the next real trouble. A stream that recovers, or whose
block ends, does not move back on its own, so channels do not flip back and forth.

**6. Every change is under the bell.** Each entry says what happened, to which stream and why, with **Undo**
(restores the order and lifts the block), an **X** to dismiss it, and **Clear all**. Reading, dismissing and
clearing are your own: the other managers' bells stay as they were, though at home without a sign-in everyone shares
one bell. Undo counts for everyone. A channel with one stream is never changed, and neither is a channel with only one
stream left enabled. A disabled stream never becomes the main stream.

The bell is for managers and admins. It also tells them how a
[recording of a protected channel](#recordings-of-protected-channels) they started ended.
An admin can send a message from it with **Send a message** (up to 280 characters). A message is for everyone, not
only for managers. Today it shows in the web UI's bell, which managers and admins have, for 7 days, or until an admin
presses **Delete for everyone**.

**With transcoding off,** coax does not fail over on its own once a channel is playing, so Smart Standby mostly works at the next tune:
the channel starts on the best stream, and offline slates still block a stream at once. Blocks for streams
that stop working while another takes over, and moving a stable stream up, follow failovers, so they need
transcoding on (or a **Switch** by hand).

**What Smart Standby cannot see.** A feed whose sound is off its picture plays without errors, so Smart Standby
treats it as healthy. Use **Switch** and **Disable** on the Status page for it (see [First run](#first-run)).

History is kept in `data/cache/feedhealth.json` and the bell's list in `data/notifications.json`.

## FastChannels

FastChannels is a separate app you run yourself. It collects free TVE and FAST channels from many sources and serves them from your own machine. It uses none of your IPTV lines, so put it ahead of your IPTV provider in the provider priority (the order of the Providers page) and the IPTV provider becomes the backup: a channel plays from FastChannels, and if that stream fails, coax moves to the IPTV stream the way it does for any other backup. Failing over from FastChannels to a backup stream while a channel plays needs transcoding on: in passthrough the engine plays only the one stream it was tuned to (*Switch* on the Status page still moves it by hand).

**Add it.** On Providers, press *Add provider*, choose *FastChannels* and enter its address, for example `http://192.168.1.60:5523`. FastChannels must answer without a sign-in. There are no lines to set up. *Test connection* reports the channel count. Its sources show up as groups: tick the ones you want, then add channels with + Add channels on the Channels page like any other provider's.

**Stream limits.** A source you sign in to allows only so many streams at once, so coax counts what it plays from each one. Press *Limits* on the FastChannels card to see and change them. Each source shows how it signs in: *Direct* is a subscription to the service itself (Sling, DirecTV, Fubo, Peacock, HBO Max, Paramount+), *TVE* is a network's own site opened with a TV provider's login (CBS, ESPN, FOX One, NFL and every source named TVE), and *Free* needs no sign-in. FastChannels does not say which is which, so coax goes by the source's name; change it if it is wrong. Direct sources start at 2 streams each, TVE sources at 4, and free ones have no limit. Enter 0 for no limit.

Viewers on one [shared stream](#shared-streams) count as one. When a source is full, coax plays the channel's next stream. If every stream of the channel is full, the player gets the stream limit message. Sling, DirecTV and Fubo carry many of the same channels, so coax fills them in the order on that page, whatever order they have on the channel, and moves to the next one when the first is full. Blocked streams still come last, a failover ranks by Smart Standby's score first, and game channels keep their own order. Some channels Sling allows on only one device at a time: ESPN, ESPN2, ESPNEWS, ESPNU, Disney Channel, Disney Jr., Disney XD, Freeform, Discovery Turbo, SEC Network, SEC Network+, ACC Network and ACC Network Extra. coax never plays those from Sling and marks the stream *Never played*.

Protected channels count too, although their video goes from the service straight to the app: a channel being recorded counts once for as long as that runs, however many recordings of it are in progress, and a play in a coax app from its start. A play keeps its place until the app says it has stopped or that device plays something else. coax cannot see when an app that does not report its plays stops, so there it is until the device plays something else, or for 4 hours; the same goes for an app that ends without saying so. What you watch in the service's own app is not counted. TVE sources that share one TV provider login are counted one by one, not together.

**What the catalog shows.** Only channels FastChannels marks as playable are listed: active, approved or still waiting for review in FastChannels, not a duplicate, HLS, and not DRM. A channel in review needs no visit to FastChannels: FastChannels keeps such a channel switched off, and adding it to coax switches it on there, which FastChannels counts as the review; removing it switches it off again. One that is already on in FastChannels plays as it is and stays in its review list. If a channel you already use stops qualifying (FastChannels marks it inactive, sends it back for review, and so on), coax keeps it on the channel and keeps tuning it. The stream shows FastChannels' reason as a warning, and normal failover and Smart Standby handle it if it really stops playing. A DRM channel is marked *DRM, no bridge* when FastChannels has no bridge for it, or *DRM via bridge* when FastChannels plays it through its bridge. coax plays FastChannels' plain route, which never goes through a bridge, so neither plays there, and coax never turns either on in FastChannels. The exception is a channel one of your own DRM bridges plays (below).

**DRM bridges.** In the FastChannels provider, choose *Add bridge* for each tuner. Enter the full playlist URL and the number of simultaneous tunes it supports. Existing bridge addresses appear with `/channels.m3u8` appended. For example, use `http://wv:8765/channels.m3u8` with eight tunes and `http://fc:5523/feeds/peacock/m3u/charon/mixed` with two. Configure the feeds upstream so they cover separate channels. coax uses the first matching playlist if both list the same channel. A bridge lists only channels that are switched on in FastChannels, so coax turns on a bridged channel one of your channels uses, unless FastChannels switched it off for a stated reason.

Use the same scheme, hostname, port and base path for FastChannels and its feed URLs. Default ports may be omitted. This keeps IDs from unrelated servers separate. coax matches FastChannels feed streams by channel ID and name, checking the source when present. Other playlists use number and name. Ambiguous matches are skipped. HLS and MPEG-TS can coexist. Leave *Stream format* on *Auto* for mixed playlists. For a TS-only bridge with extensionless URLs or Xtream-style `/live/` paths, select *MPEG-TS*. An explicit `.m3u8` playlist always uses HLS. The guide still comes from FastChannels. A bridged channel missing from every playlist stays out of the catalog. An existing channel shows *not on the DRM bridge*.

Each bridge has its own tune limit. Plain FastChannels streams use no bridge slots. A backup is offered only while its bridge has a free tune. coax counts the slot once the engine reports the switch. Simultaneous failovers can compete for the last slot before that report. If a bridge fails or returns an empty playlist during refresh, coax keeps its previous matches where no healthy playlist matched. *Test connection* reports the failure. Remove a bridge from the provider to stop using it.

**DRM FastChannels has not caught.** FastChannels only learns that a channel is DRM from its stream audit or, with a bridge on, a check of each new channel. Until then it lists the channel as playable (on Fubo, for example, most channels). When coax tunes one and finds it DRM-protected and one of your DRM bridges lists it, coax plays it through that bridge and does not block it (checked again about once a week, by the first tune after the mark below lapses). The channel's playlist has to be read once to find out, so the first tune can start on a backup. If no bridge lists it, coax switches to a backup, blocks the stream like any Smart Standby block, and marks the channel *DRM, no bridge* itself: from the next catalog refresh it is left out of the catalog (a channel that uses it keeps it, with the warning) and, unless you have a DRM bridge, coax does not turn it on in FastChannels. With one it does, because a bridge lists only the channels that are on there. The mark lapses after a week, so a channel FastChannels stops encrypting comes back by itself; one that is still DRM is found again at its next tune. While the stream is still blocked, *Unblock* on the Status page clears the mark too. When a catalog refresh finds that a DRM bridge now lists the stream, for example after you add a bridge, coax plays it there and ends the block itself. Running FastChannels' own stream audit on the source flags them all up front.

**Read every hour.** FastChannels runs on your own server, so coax reads its channel list every hour whatever *Refresh every (hours)* says (0 still means only when you press Refresh). A channel you turn on in FastChannels, or a game channel it adds, is in the catalog within the hour and can be a source for a game on the Sports page. These hourly reads do not rebuild the guide; it keeps its own schedule.

**Its guide.** coax reads FastChannels' native guide (Settings > Native Feed Output > *Enable native feeds* in FastChannels), which has programs for every channel FastChannels serves, those with a Gracenote station included. FastChannels' plain guide leaves those out, so coax only falls back to it while native output is off.

**Channels turn on by themselves.** FastChannels only serves channels that are switched on. When a channel uses a FastChannels stream, coax turns that channel on in FastChannels. When nothing uses it any more, coax turns it off again, but only if coax was the one that turned it on. A channel you turned on yourself is never turned off by coax. Deleting the FastChannels provider in coax, or switching it off, turns off what coax turned on there. If FastChannels switches off a channel coax needs, coax turns it back on and writes the reason FastChannels gave to the Logs page. The provider card shows how many channels coax has turned on, or the last problem it had talking to FastChannels, which it retries by itself. It also names a source your channels use when FastChannels had a problem with it, and the likely cause, and a channel's stream list says when its source stopped listing the channel in FastChannels' last checks. When a FastChannels stream fails, the timeline on the Status page also shows why, if FastChannels' log has a line for that channel: for example, the channel is gone at its source, your plan does not include it, or the sign-in has expired. coax says this in its own words; the full message is in FastChannels' log. A channel that was just turned on has no guide data until FastChannels' next scrape.

**Matching and order.** Auto-match pairs a FastChannels channel with the IPTV channel that has the same Gracenote station first, then by name, and puts the saved streams in the provider priority order: the order of the Providers page, which you set with the up and down arrows on each provider (for example an HDHomeRun first, FastChannels second, IPTV last). Your own order always wins: if you drag the IPTV stream above FastChannels, it stays there. Smart Standby never moves a FastChannels main stream down, nor a main stream from your highest-priority provider below a lower-priority one. When it blocks one, the IPTV backup plays until the block ends, then the next tune starts on FastChannels again.

**The direct route.** FastChannels redirects each stream to its source's own servers, and coax fetches them itself, so FastChannels always uses the *direct* route, never a VPN or proxy (one exception, for coax's own apps: [How channels play](#client-apps)): those servers expect your own address, and some only answer from the country they serve. coax never measures FastChannels through an endpoint, and a route picked for it on Settings is not used.

**Moving to coax from FastChannels' own source in Channels DVR.**

1. Add the FastChannels provider, pick its groups, add the channels you want and review Auto-match.
2. Push the lineup to Channels DVR.
3. Remove FastChannels' own source from Channels DVR. FastChannels' default feed now also carries the channels coax turned on, so leaving that source in would show each channel twice.

## HDHomeRun

coax can read an HDHomeRun antenna tuner on your network, so your local channels come first and FastChannels or IPTV back them up.

**Add it.** On Providers, press *Add provider*, choose *HDHomeRun* and enter the tuner's address, for example `http://192.168.1.50`. coax reads its channel list (`/lineup.json`); copy-protected (DRM) channels are left out. Every channel lands in one group, *HDHomeRun*, already selected. Move the provider to the top with the arrows on its card, so Auto-match puts its streams first.

**Channels DVR as the tuner source.** If Channels DVR has the HDHomeRun, leave it there. With Channels DVR set in Settings, coax keeps one managed provider, *Channels DVR tuners*, with the channels of its tuners (hidden and disabled ones skipped), usable as sports sources and backups like any tuner. It follows the DVR URL. Switch it off if you might want it again. Deleting it stops automatic creation. You can still add the tuner directly by its own address. If you also added the tuner directly, coax uses the path through Channels DVR for every channel both have, and the direct provider's card reads *Used through Channels DVR* (coax learns which tuner it is when it reads the direct provider, at the next start if it has not yet). Turn Channels DVR off and the direct path is used again. Auto-match treats the two as one stream.

**Who plays the antenna.**

- **Channels DVR plays its own tuner itself** when the antenna is the stream coax would tune first and Channels DVR has that tuner. coax tries an antenna before FastChannels and IPTV whatever order they are saved in (a game channel keeps its stored order). The playlist coax gives it points at Channels DVR's own stream address, whatever *Transcode* says. The video never passes through coax, so restarting coax does not touch it, and coax cannot fail it over to a backup.
- **Every other player gets the channel from coax** (coax's own apps, Kodi, Plex, Xtream apps and the `/livetv` playlists, and Channels DVR when it does not have the tuner). coax converts the tuner's MPEG-2 to H.264 whatever *Transcode* says (at the preset in Settings, or `1080p60` when it is off), so it can fail over to a FastChannels or IPTV backup and keep sending the same format. The exception is an app of coax that decodes MPEG-2 itself: it gets the antenna as it is sent while *Transcode* is off, and asks for the converted stream only when it cannot play that. A computer too slow to transcode can play the antenna only in such an app. A session that started on the antenna stays converted after it moves to a backup, so it can still fail over. With *Transcode* off, a channel that started unconverted on another provider's feed does not fail over once it has shown a picture.

A failover between the tuner and an HLS backup changes coax's stream engine, so the picture stops for a few seconds. The output clock carries over. From the tuner to HLS, the backup joins only as far behind live as the viewer was, so nothing is replayed. From HLS to the tuner, the reserve is lost and the viewer skips forward to live.

**Signal.** The Status card of an antenna channel shows *Signal* and *Quality* with *No errors*, or a *Signal errors* badge. Where Channels DVR plays its own tuner, the card shows what Channels DVR reports, if it reports it. Each tuner provider's card has an *Antenna signal* list: per channel, the strength and quality last read from a directly added tuner, and the lowest and average quality and share of time with errors over 7 days. The 7-day figures are collected only while coax plays the channel.

**Signal errors** move a viewer who is watching through coax to another stream of the channel. coax first checks that the backup is sending video (on a free connection); if none is, the viewer stays and coax waits a minute before acting again. Low strength or quality alone never switches, and a stream you picked with *Switch* is left alone. To [Smart Standby](#smart-standby) it counts as a stream that stopped working, so the third time in 6 hours blocks the antenna for that channel.

**Its tuners.** An HDHomeRun has two to four tuners. On refresh, coax reads the tuner count from `/discover.json` for a directly added tuner. For tuners managed by Channels DVR, it adds the counts from `/devices` when every tuner reports one. Once coax uses all the known tuners on a provider, the next tune falls back to another stream if available.

**Its guide.** The tuner gives channel names and numbers only, no guide ids. Auto-match finds the Gracenote station by call sign (WABC-DT, for example), which works well for local stations.

## HLS or MPEG-TS

Xtream-style providers usually offer each channel two ways:

- **HLS** (`.m3u8`): a playlist of short video files (segments, usually 10 seconds each), with about the
  last minute of them kept available.
- **MPEG-TS** (`.ts`): one continuous stream over a single connection, starting with a short burst of
  recent video.

**Use HLS if your provider offers it.** Set it with *Stream format* on the provider (HLS is the default).
Either way coax sends **MPEG-TS** to Channels DVR, so the DVR source's stream format stays MPEG-TS; only what
coax reads from the provider differs.

One exception: a lineup can carry *Serve HLS channels as their own HLS source* (with transcoding off). Its
channels whose main stream is an HLS playlist — FastChannels and its DRM bridge above all — then go to Channels
DVR as a second, HLS source named after the lineup, served from coax's own master playlists over the engine's
segment store, so their extra audio tracks and subtitles reach clients (coax's MPEG-TS output cannot carry
them). The rest of the lineup stays in its MPEG-TS source, numbers unchanged across both. A lineup whose every
channel qualifies is a single HLS source. Switch the option off and the lineup is one MPEG-TS source again.

| | HLS (recommended) | MPEG-TS |
| --- | --- | --- |
| Reserve | about 56 s (a 60 s join minus the 4 s player head start) | about 20 s (what the provider bursts on connect) |
| Provider hiccup | Missed segments are fetched again from the playlist; nothing is lost if they are still listed (usually about a minute) | Only the reserve covers it; video from an outage longer than the reconnect overlap is lost |
| Reconnects | Continue the same timeline | Usually seamless (the overlap is removed), but the provider can land on a different timeline, which shows as a small skip or repeat |
| Extra head start per joining device | 5 s each, up to about 40 s in total | 5 s each, capped at about 8 to 14 s so failover keeps its headroom |
| Delay behind live | about 60 s | about 20 s |
| Recording extension past the scheduled end | about 105 s | about 65 to 80 s |
| [Smart Standby](#smart-standby): backup confirmed answering before a switch | Yes | Yes |
| Smart Standby: sound off its picture | Not detected; disable the stream on the Status page | Not detected; disable the stream on the Status page |
| Smart Standby: blocking, reordering, new main stream | Yes | Yes |
| Log prefix | `[hlsloop stream]` | `[tsloop stream]` |

- **Xtream providers.** coax builds Xtream stream addresses as
  `http://provider/live/<user>/<pass>/<id>.ts`. With *Stream format* on HLS, the engine reads the same
  channel as `<id>.m3u8` and logs `input: provider stream URL is MPEG-TS; using its HLS form`. That is
  normal.
- **M3U providers.** HLS comes first; MPEG-TS is used only when HLS is not possible. A stream whose URL ends
  in `.m3u8` is always read as HLS. An Xtream-style `/live/` address ending in `.ts` (or with no extension) is
  read through its HLS form while the provider is set to HLS, and as MPEG-TS only when it is set to MPEG-TS.
  Any other `.ts` URL, and the short Xtream form `/<user>/<pass>/<id>` without `/live/` and without an
  extension, has no HLS form and is read as MPEG-TS. Other URLs follow the provider's *Stream format*.
- **Wrong format.** If the HLS engine gets something other than a playlist, the log shows
  `response is not an m3u8 playlist`; set the provider to MPEG-TS. If the MPEG-TS engine gets a playlist, it
  logs `this stream URL is HLS; set the provider format to HLS for it`.

The MPEG-TS engine also:

- **Stitches reconnects.** A reconnect re-sends video that was already sent; coax drops the overlap per
  video frame and resumes on a picture the player can start from. coax finds that picture itself by reading
  the video (H.264 and HEVC), so it does not depend on the provider marking keyframes, which many providers do
  not. If a reconnect lands too far behind to catch up, it replays a short stretch instead of freezing.
- **Refreshes a drifting feed.** A provider that delivers slightly slower than real time for a long time
  gets a fresh connection for a new burst, at most once every 5 minutes (sooner if the reserve is nearly
  empty). This can cause the occasional small skip.
- **Reads floods at playback speed.** An offline channel that serves a recorded clip far faster than real
  time is read at playback speed, with at most 60 seconds queued.

## Recordings

The engine runs a little behind the provider's live edge: that is the reserve. Channels DVR starts and stops
recordings by the clock, so without help the last minute of a program would still be inside coax when the
recording stops, and the ending would be cut off. coax handles this:

- **It extends the recording in Channels DVR,** the same as editing its end time, by the engine's measured
  delay **plus 45 seconds** for the provider itself running behind the broadcast (IPTV providers usually run
  about 20 to 40 seconds behind). That is about 105 seconds for HLS and about 65 to 80 seconds for
  MPEG-TS, never more than 3 minutes.
- **Your padding is kept.** The extension is added on top of whatever end padding the recording or its pass
  already has.
- **Only recordings made through coax.** coax asks Channels DVR which recordings use coax's source and this
  channel. Recordings from any other source (an antenna, another provider, TV Everywhere) are never
  touched, even on the same channel.
- **Once per recording.** Each recording's original length is saved in `data/cache/`, so a restart
  mid-recording does not add the extension twice.
- **Watching while recording is fine.** The stream itself is not changed for a recording.
- **Recordings keep going through problems.** Keepalive packets and the hub's [recovery](#recovery) hold the
  connection open while coax rides out an outage or restarts an engine.

The log line is `recording: <show> on ch N extended by Ns on top of its own padding (...)`, and Channels DVR
shows the later end time. This needs the *DVR server URL* in Settings. If your provider runs more than
about 45 seconds behind the broadcast, add a little end padding for those channels yourself.

## Recordings of protected channels

coax's own [client apps](#client-apps) can record a protected (DRM) FastChannels channel. This is separate from
Channels DVR, which is not affected. coax does not come with an app, and this works only through the client API.

- **What is stored:** the source's encrypted segments, exactly as sent. coax does not decrypt them, holds no keys
  and cannot play a recording itself.
- **Where:** in the recordings folder, set with `RECORDINGS_FOLDER` in `.env`. coax takes over an empty folder
  Docker created for it. A folder that already holds something must be owned by user 1000 (coax) or be writable by
  its group, which cannot be root. It is outside the data folder, so it is not in backups. When less than 5 GB is free on it, a recording stops and
  keeps what it saved.
- **How long they are kept:** for good, unless you set a limit in Settings > General > Recordings: *Delete after
  (days)* and *Keep at most (GB)*, 0 for none. coax then deletes the oldest finished recordings to stay within them,
  after each recording and once a day, whoever made them. Limits from versions that ignored these fields stay off on upgrade or restore. Set them in Settings to turn them on. A recording still being made is never deleted. If the oldest finished recording is playing, size cleanup waits for a later pass before deleting newer ones. A file that cannot be deleted still counts toward the size limit, so cleanup tries the next oldest.
- **Which channels, and where they play:** coax saves one copy, and which one depends on the source.
  - One stream for both FairPlay (Apple) and Widevine (Android, Chrome): the recording plays on every device. When
    a channel has several FastChannels streams, coax tries those that may be like this first.
  - Two separate streams: coax saves the Widevine one. It plays on Android and in Chrome, never on an iPhone, iPad or
    Apple TV. When the Widevine stream does not answer, coax tries the channel's next
    FastChannels stream, and without one the recording is refused and can be tried again.
  - FairPlay only, or a Widevine stream in a form coax cannot read: it plays on Apple devices only.
  - Neither in a form coax can read: refused, with the reason.
- **Who:** every signed-in user sees and plays every recording of a channel they may watch, and their own; a manager or an admin also sees who made it. Starting
  one takes the Recorder role or higher, and only its owner or an admin can stop or delete it (a stop keeps what is saved). A recording runs from now until a
  set time, at most 12 hours ahead, or without one until 2 minutes after the program on now ends. At home, while *Require
  sign-in at home* is off, any app can record with no account, and can list, play, stop and delete every recording,
  everyone's included. A device signed in as a user, the default user included, records as that user. With it
  on, an app has to sign in before it can record.
- **Playing it:** each play asks the source for a license, so a recording plays only as long as the source keeps
  licensing it. How long that is depends on the source. A recording the source has refused on two plays is listed
  as no longer licensed, not deleted. coax can tell only when FastChannels passes the refusal on, which it does
  not do for FairPlay.
- **On your source account:** a channel being recorded is one more stream while it runs, however many recordings
  of it are in progress. It uses none of your provider lines.

## Guide

The *Guide* page answers "where is this on?" in one place. It shows three kinds of channels together:

- your coax channels that are turned on
- every enabled channel of Channels DVR, whatever its source (an antenna, TV Everywhere, another playlist)
- the streams of the provider groups you picked, whether or not you added them. *Include groups I haven't picked*
  shows the rest.

A channel that is both in coax and in Channels DVR is listed once, and so is a stream that is already on one of your
channels. Pick its provider under *All sources* to see the stream itself, marked with the channel it is on. What you
hid in Channels DVR stays hidden here, and so do a provider that is switched off and a channel that is only in
lineups switched off.

**Grid** lists the channels with three hours of programs. The menus at the top go to another day or time, up to two
weeks ahead if the guide goes that far. On a narrow screen it is a list with what is on now and next. Drag the right
edge of the channel column to make it wider; this browser remembers the width.

You can filter by source, by what Channels DVR knows (its collections and favorites), by quality and by group.
*Quality* (4K, FHD or better, HD or better, SD) goes by Channels DVR's HD flag where it has one, else by the name
("FHD", "4K" and the like), so a provider's "4K" stream that is really 1080p still counts as 4K. *Groups* shows only
the channels and streams in the groups you tick: your coax channel groups and the providers' groups. Channels DVR
channels have no group, so they are left out while one is ticked. This browser remembers the groups you tick, also
after a reload; a group that is gone is dropped.

**Search** starts at two characters, ignores case and accents and looks for every word you type, in channel names and
numbers and in the titles and episode names of programs. A program without an episode name is also searched by its
description, so a result can have the word only there. The grid keeps the channels that match, by name or by a program
in the hours shown. **Airings** lists the programs that match, from now to as far as the guides go, soonest first, each
with the places to watch it: *On your channels*, *In Channels DVR* and *Available from providers*. So a search for
"raccoon bowl" finds next Sunday's game too. A broad search is read as you scroll: its count ends in a plus (*300+*) and
grows. When it matches too many programs to list, the page says there are more. Click a program for its details and every place.

The same airing on several channels is one entry only when the guides make it clear that it is the same. When they do
not, you see two entries rather than one that sends you to the wrong channel.

### Where the programs come from

| Channel | Its programs |
| --- | --- |
| In Channels DVR | Channels DVR's own guide, Gracenote data included. A coax channel without programs there uses its own guide, as in the next row |
| In coax, not in Channels DVR | the guide set on the channel: its Gracenote station when a Channels DVR channel has the same one, else its XMLTV id. Without either, the event in its stream's name |
| A provider's stream | the provider's XMLTV guide, else the event in its name (see [Event channels](#event-channels)), else the Channels DVR channel with the same Gracenote station |

Channels and streams in a group you marked as an event group only use their event guide.

**Guide from FastChannels.** With a [FastChannels](#fastchannels) provider added, a Gracenote station that no Channels
DVR channel has programs for (one on a hidden channel, or not in your Channels DVR lineups at all) takes FastChannels'
programs when FastChannels carries a channel with that station, whichever provider the channel or stream is on. The page
says *guide from FastChannels*. Channels DVR's programs for the station always come first, and FastChannels' come ahead
of a station matched by name. FastChannels carries about 150 such stations (A&E, AMC, Discovery, HGTV, Food Network,
FS1 and others), not ESPN, CNN or local stations.

The same programs go into each lineup's XMLTV file, for a channel whose guide is its Gracenote station, so an app that
reads only the XMLTV (Kodi, or a lineup set to XMLTV) has a guide for it too. Where the lineup also sends the station,
coax adds its source to Channels DVR with Gracenote as the preferred guide. If FastChannels is down when the guide is
refreshed, those channels go without its programs until the next refresh; the rest of the lineup's guide is not held
back.

**Matched by name.** Many streams come without a guide. If exactly one station among your Channels DVR channels has
the same name or call sign, coax shows that station's programs for the stream and says *matched by name*. A Channels
DVR channel without programs is treated the same way. It is a good guess, not a fact, so check it before you record
something. coax does not guess when the name could be more than one station. East and West feeds are kept apart, and
so are alternate feeds (*Alt*) and channels with *Live* in the name. A broadcast network's name alone matches nothing,
because its stations differ by city. Neither does a stream marked with a country, in its name or group, that is not in
your *Auto-match region* (the United States when none is set).

**No guide.** The channel has no programs: the provider sends none for it, or only the channel's own name every hour, and
no station fits. It is still listed, and you can find it by name and add it. *Nothing listed at this time* means it has
a guide, with nothing in these hours.

### Adding what you find

A provider's stream that is not on a channel yet has two buttons, in the grid (there as icons, a plus and a stack), in
Airings and in a program's details:

- **Add channel** asks for a name, a lineup and the guide. The guide that supplied the programs on the page is already
  picked. If the lineup does not use that kind of guide, the dialog says so.
- **Add as backup** lists your channels, the likely ones first, and puts the stream last among the streams of the one you
  pick. What is playing does not change.

A stream whose channel is turned off has **Turn on** instead of Add channel. The row changes in place, and the
automatic sync sends the change to Channels DVR like any other. Adding a stream from a group you did not pick does not
pick the group.

### Watching in the browser

A channel or stream that can play has a play button beside its name. It opens the *Watch* dialog and plays; clicking
a program opens the same dialog without playing. The dialog shows the channel, what is on now and the channel's
*Feeds*, then the player. *Prev* and *Next* go through the rows on the page without closing it. Click a feed to play it:

| Row | Feeds | Where it plays from |
| --- | --- | --- |
| A Channels DVR channel | one | Channels DVR, as a TV gets it. It uses a Channels DVR tuner, not a provider line |
| A coax channel | *Default*, when Channels DVR has the channel | Channels DVR, as a TV gets it, so it shares the tuner with a TV already on that channel |
| | then each of its enabled streams | coax, on a free line of that stream's provider |
| A provider's stream | that stream | coax, on a free line of its provider |

A stream through coax only ever takes a free line: never a second connection on a line in use, and never a line
from a TV or a recording. When every line of the provider is busy, the player says so. When a TV or a recording needs
the line (a tune, a line move, a *Switch*), coax stops the watch and gives the line to it, and the player says the
line was needed. A watch through coax is not a channel: Smart Standby, the stream history and recording extensions
never see it. The Status page lists it as *Watch:* and the channel's name, with its line. When the stream sends no
video for 20 seconds, the watch ends instead of retuning.

The *Default* feed is the exception. To coax it is a Channels DVR tune like any other, so coax cannot stop it for a TV.
While it plays, a TV or a recording on another channel of the same provider can find no free line. When that provider
has one line, the dialog says so under *Default*. Play one of the channel's own streams instead and it gives way.

The buttons under the feeds:

- **Play here** plays in the dialog. **Full screen** plays and fills the screen.
- **Dock** moves the player to a corner of the page (the bottom of the screen on a phone), where it keeps playing while
  you scroll, search and filter. *Open* brings it back into the dialog.
- **Open in new tab** plays in a tab of its own with nothing but the player; the dialog's player stops.
- **Open in VLC** downloads a small playlist (*channel name.m3u*) with coax's own address for this feed, in
  MPEG-TS. VLC, or any player that opens `.m3u` files, plays it. It has no provider login in it, it uses the *Base
  URL* from Settings, and it holds a line like any watch while it plays.

One player per tab: Watch on another row replaces what plays. Closing the player, leaving the page or closing the tab
ends the stream and gives the line back at once.

coax hands the browser H.264 video (or HEVC, when the browser says it plays HEVC) and AAC stereo sound. An H.264
picture is passed through as it is, and so is HEVC up to 1080p to such a browser; if that browser then cannot play it, the player
starts again with the picture converted, and converts HEVC until the page is reloaded. Anything else (MPEG-2 from an antenna, HEVC elsewhere) is converted, at most 1080p, on the GPU when coax has one, else on the CPU. Surround
sound is mixed down to stereo, and a stream without sound gets silence. The line under the player says how it plays,
and *Stats* shows the resolution, the frame rate, the source's video codec, the bitrate, the buffer and dropped frames.

The player uses the browser's Media Source Extensions, with no plug-in: current Chrome, Edge, Firefox and Safari on a
computer, and iPhone and iPad with iOS 17.1 or later (Managed Media Source). A browser without them says it cannot
play video here.

### How fresh it is

A provider's guide comes from the download coax already makes for your lineups, with the full guide refresh: every 12
hours (sooner when an XMLTV source asks), after a scheduled refresh of a provider's channel list, when the XMLTV
sources change, when a TV-only group edit changes a lineup's channels, and when a lineup in Channels DVR
needs its whole guide again. *Refresh* on the Providers page also requests a guide refresh if a change
in provider groups changes which channels the TV-only rule leaves out.
A copy less than 4 hours old is kept. Channels DVR's guide is read every 4 hours, so
a change there can take that long to show; after a read that failed or gave no programs, coax tries again in 15
minutes. Events in stream names are read again every hour, after each channel list refresh and when coax downloads
new schedules. The page shows how old the guides of Channels DVR, your providers and your XMLTV sources are, and which
one could not be read; coax then keeps showing the last copy.

The files the page searches can be hundreds of megabytes for a very large guide (see `guide-<source>.db` under
`cache/`): a new one is written beside the old one, so a refresh needs that space twice for a moment, and the file of a
provider that is switched off stays on disk until the provider is deleted. To keep room for
your lineups' own guide, coax stops writing a new file when less than 500 MB of the volume is free: the page then says
"not enough disk space" and keeps showing the last copy. The last step of a new file can still use some of those 500 MB.

Apart from *Watch*, nothing on this page opens a stream or uses a provider line.

## Sports

The *Sports* page shows the games of today and the next 13 days. Only sports, leagues and clubs with games in those
14 days are listed.

The search box across the top filters what the view shows, ignoring case and accents. It matches whole words or the
start of a word, so "us" finds the US Open but not Augsburg. A country's name or short form (US, USA, America, UK,
England, España) shows that country's leagues and clubs. Under the view, matches in other sports and on other days
are listed. Press Esc or clear the box to go back.

**Filters**, beside the search, opens a menu:

- **Off-season**, off by default; the *Browse* tab carries the same switch above its tree. Turned on, the page
  also lists sports and leagues with no games in the next 14 days, marked *Off-season*: the WNBA in December, for
  example. coax knows these leagues from ESPN's league list, so they can be pinned and added to the guide before
  their season starts; a league added that way waits for its games, and its clubs appear under it once it has
  games again.
- **Sports, Regions, Countries, Leagues and cups, Teams and clubs.** Each is *Show all* (the default), *Only show*
  the ones you check, or *Never show* them. Something is listed only when every one of them lets it through, so
  *Never show* Europe hides every European league and club, and *Only show* two teams leaves just their games, in
  any competition. International competitions, such as the Champions League, belong to the *International* region:
  they stay listed, without the clubs of a hidden country. Leagues and teams are found with a search box in the menu, by name, sport and country.

The filter applies to Schedule, Browse, the list of sports and their counts, and the search. A pinned sport, league
or club that the filter hides stays hidden. The filter is saved in coax, so every device sees the same page, and it
never changes your guide: a league or club in your guide keeps its game channels even when the page hides it.

The page has two views and a list of sports on the left (a row of chips on a phone):

- **Schedule** opens on today. Pick a day in the strip and a sport in the list to see that day's leagues, with your
  pinned clubs and leagues first under *Favorites*, then the leagues in your guide. Each league is closed until you
  open it with its arrow, and the page keeps it as you left it. Each game shows its start time in your time zone
  (*LIVE* while it is on) and its teams.
- **Browse** lists a sport's competitions by country, then league or cup, with the number of games each has in the
  next 14 days. A league is listed under one country, even when some of its games are played abroad (the AHL's
  games in Canada), and a competition of clubs from several countries is International. International competitions
  come first, after your pinned leagues and clubs. An opened league lists
  its games, then its clubs. Events without teams, such as a WWE show, a UFC card or a golf tournament, are listed
  too. An opened club lists all of its games.

If coax can't refresh your Sports settings, you may still see the previous list of games. Some buttons
may be temporarily unavailable. Tap *Retry* to get the latest settings and games.

Tap a league's or a club's name, in either view or in the search results, to see it alone in Browse: all of its
games, in every competition it plays in, so a club's cup game shows up next to its league games. The page's address
names it (`#/sports/browse?league=...` or `?team=...`), so the browser's Back button returns to where you were and
the address can be bookmarked. A league opened that way is shown even in its off-season.

Each game row leads with the networks carrying it (the US ones; every country's when none is US), then a
badge per channel that has it, on one line (the FastChannels service, such as Peacock, or your provider's
name, then the channel), or a highlighted *No source* when nothing carries it. Scroll the line sideways when it
does not fit. Tap or hover the badges to see every source, best first, and why coax thinks it carries the game. An event without two teams (a fight card, a race, a golf tournament) is found by its
name: a stream or guide listing named for it (*UFC 335*, *Grant Thornton Invitational*) with a time during the
event. A tuner channel whose name is a call sign (*KTVU*) counts for its
network (FOX): coax reads the call sign to network map from your Gracenote lineup index.

A game carried only on a streaming service or pay-per-view (a WWE premium live event on Netflix, a PPV fight) lands
like any other game: on the row, with its networks named, and its sources ranked. A 4K/UHD feed is never picked
automatically, so a game carried only in 4K reads *No source* here even though the feed exists. A game between two
sides is found in your providers' Netflix or PPV groups when a stream there names both. An event without two sides is
found only by a stream or guide listing named for it. A dated PPV feed can say *Haney vs. Paro* when the schedule
says *Devin Haney vs Liam Paro*. A numbered card still needs its number. For a slot like *8pm AEW Worlds End*,
coax uses the group's time zone and the day that name first appeared on the slot.
*Watch* plays it live through a provider line, on the stream its game channel starts on, and *Add to guide* (or *Record*) puts it on its own game channel
like the rest. A schedule coax reads (ESPN, JustWatch Sports or
TheSportsDB) puts the game on the page; playing it needs a stream for it in a provider you have switched on, and
without one the row reads *No source*.

There are two controls, and they do different things:

- **Pin** on a sport keeps that sport at the top of the list under *Pinned sports*, and the page opens on your
  first pinned sport that has games. Select **Pinned sports** to see the day’s games for all your pinned sports together.
  Pin on a league or a club shows it first, under *Favorites*. A pinned sport,
  league or club with no games in the next 14 days is hidden while *Off-season* is off. Pins only change this page
  and add nothing to your guide.
- **Add to guide** (a switch on a league, a cup, a club or a team; never on a whole sport) gives each of its games
  its own channel in Channels DVR, from 24 hours before the start until the game ends. A league or cup brings every
  game of it; a team brings every game it plays, in any competition. Under each game the page says which channel it
  gets and from when, or *In guide when a source is found* when none of your sources carries it yet. Switching it
  off removes those channels at the next refresh. Pins and switches are saved in coax, so every device sees the same
  page.

New game channels group alphabetically by the league label shown in the guide, then by start time.
Coax leaves gaps for later additions. Existing channels keep their numbers, so a new game can appear
outside its group if no number fits between the surrounding leagues.

**Which stream a game channel plays.** Your own channels whose guide lists the game (both teams, starting within
half an hour of it) come first, lowest channel number first, then every other source as backups: those confirmed by a
dated name or a guide listing, then those picked only by their network or package, each in the provider priority order. A game that is on
keeps its first stream while that stream is still matched or listed, or is an antenna. A game channel
tunes and fails over in that order, with blocked and recently failed streams last. The guide read is Channels DVR's,
and a channel's XMLTV listing; without Channels DVR, only XMLTV channels can come first. 4K and disabled streams
are left out. So is a station picked only because its network has the game, when its guide shows another game or
another show at that time: Fox can have three games at once, and your Fox station has one of them. If the first of
these streams is an antenna that Channels DVR has, Channels DVR plays its own tuner and the game does not fail over there (see [HDHomeRun](#hdhomerun)).

**What a game channel shows in the guide.** Both the title and subtitle name the teams so you can see the
matchup in the Channels DVR grid. The game description includes the league. For boxing, MMA and other
fight cards, the subtitle shows the fighters when the title or main event names them. Separate prelims
and main cards keep their own titles. Other events show their names, including race sessions. Before the
game, an *Upcoming* program shows the league and matchup first ("NFL - Bills v Bears · Starts in 2h 15m · Sat Dec 13, 3:00 PM").
With a Gracenote guide picked under Settings > Guide > *Gracenote details*
(your Channels DVR's guide, or your Plex guide sources), a game that guide also lists (an airing that names both
teams and starts within half an hour of the game) takes that listing's description and picture. For an event
without two teams, the competition and event name must agree, including the session. Nothing extra is downloaded for it, and the
listing's own program id is never written into coax's guide, so a Channels DVR pass for the original airing does not
also record the game channel.

**Pay-per-view fight times.** When a provider's XMLTV guide lists the live broadcast of the whole event
or main card, coax uses the end time from that listing. It ignores estimates added to fill missing times.
For a DAZN fight, coax also checks DAZN's public US schedule as needed during a Sports refresh. A matching
listing may give only the main broadcast start, or both start and end times. The schedule can be unavailable.

Without a scheduled end or final result, coax allows four hours from the start of the main broadcast.
Earlier listed coverage stays in the guide. If the undercard starts at 2 PM and the main broadcast at
5 PM, the guide shows coverage from 2 PM to 9 PM, regardless of when the fighters walk to the ring.
If only the whole event's start is known, coax allows seven hours from then. A later Sports refresh
replaces either estimate with a listed end time, even if it's earlier.

ESPN and TheSportsDB fill in missing descriptions and pictures on the game and its *Upcoming* program.
Along with the venue, a game can show the teams' records and rankings, the football week or the playoff round.
MMA cards list bouts and weight classes. Wrestling cards list whole matchups and skip unannounced opponents.
When a schedule update leaves out a picture, description or venue, coax keeps it for the same matchup and start.
Matching listings in a provider's downloaded guide can also fill gaps. After kickoff, these updates leave the
game's stream choices alone.

ESPN team games can use a matchup picture tied to that game's ID. The channel keeps its team logo.
A card with no teams uses its picture as the channel logo, falling back to the league badge when available.
Prelims and main cards can each have their own
description and picture on a shared channel. When new details arrive, coax
asks Channels DVR to download the updated guide even if the channel and start time stayed the same.

With a TheSportsDB key, coax checks events on now or starting in the next 24 hours for missing artwork,
descriptions and venues. It uses the event ID when available. Otherwise it searches by the public schedule
name and date. Only one result with the same sport, participants or named event, and a start within half an
hour counts. Each sports refresh can check up to 12 games in your guide and four other events. Coax keeps
the answers and waits six hours before checking the same listing again.

For US fight cards that TheSportsDB lists without a time, coax checks [TrillerTV's schedule](https://www.trillertv.com/schedule/).
It uses the broadcast time and any missing artwork only when one show matches the promotion, full title and
Eastern date, and the show's page confirms the time and title.

**Every game opens.** Tap a game to see its artwork and schedule details, its teams, its sources, best first, and the *Add to guide* switches of its
league and teams. A game on now with a source has *Watch*, which plays it in the browser.

**Record.** A game that has not started has *Record*, however far ahead it is. coax then does two things:

- It puts that one game in the guide on its own, even when a league or team switch already brings it, so switching
  that off later keeps the recording's channel. It gets a game channel like any other and counts toward the daily
  limit below.
- It holds the request until the game's channel is in Channels DVR's guide (from 24 hours before the start). Then it
  schedules that one game in Channels DVR, the same way Channels DVR's own web page records a program, with your
  default padding. If Channels DVR already has a recording of that program (from a pass, for example), coax leaves
  that one as it is. If scheduling fails, coax tries again every few minutes.

The panel and the game's row show where the request stands: a ring while it waits, a filled dot once it is scheduled,
or a dashed ring and, in the panel, the reason in red when Channels DVR refused it. *Cancel recording* takes the
request back. It also removes the recording coax made in Channels DVR, and the game's own place in the guide (a league
or team switch that brings it stays). A request ends with its game. Held requests are kept in coax's data folder and survive a restart. coax schedules
a recording only when you press *Record*: *Add to guide* never records, but a Channels DVR pass can catch game
channels.

**Motorsport sessions.** A race weekend is several sessions, and each one is a game of its own: Formula 1 with
every practice is about six channels a weekend. Under a motorsport league that is in the guide, four boxes pick
which sessions get a channel: *Practice*, *Sprint* (with its own qualifying), *Qualifying* and *Race*. All four are
on to start with. Only the sessions you pick count toward the daily limit below.

**Why 100 game channels a day (the limit can be changed).** coax keeps the game channels to 100 for each day,
counted by the local date of each game's start in your Settings time zone; the count starts over at midnight. The
*Game channels a day* box at the top of the Sports page sets the number (1 to 300). The counter beside it shows how
many game channels there are for today. Channels DVR lists only the first 750 channels of a source and takes time to
sync each change, so hundreds of channels would make the guide slow and unusable. A switch that would take a day in
the known schedule past the limit is refused, and the page says why next to the switch, naming the local day and
its count (for example "Saturday 00:00 to Sunday 00:00 would have 63 game channels"). A game that would go past the
limit reads *Over the 100 a day limit* (with your limit's number). Game channels use numbers 6000 through 6599
from 24 hours before kickoff through the end of the game. When games on adjacent days need all 600 numbers at
once, the Sports page and the bell explain why a game has no number even if each day fits its limit.

The schedules come from ESPN's public scoreboards and JustWatch Sports, which also says which channels and services
carry a game. With a TheSportsDB key in **Settings > Sports schedules**, TheSportsDB adds the leagues the other two do
not cover. Its free key (`123`) answers only a few games a day; a paid (premium) key answers every game of the day,
over a thousand a day across every sport, and adds TheSportsDB's TV listings by country (for example *DAZN Spain*, *Sky Sports*
in the United Kingdom), which coax uses to find the channels that carry a game. When the same game comes from more
than one place it is listed once; a golf tournament, which ESPN lists once for all its days and TheSportsDB round by
round, is one game with both. Tennis is listed by each source on its own (ESPN lists the tournament, TheSportsDB the
single matches). coax checks for new games on its own
every hour, never while you browse, and keeps the last good schedule when a source does not answer.

Every sport these sources carry has a place in the list, which shows your pinned sports and the sports with games
that day: American Football, Unamerican Football (what everyone outside the US calls football), Basketball, Hockey,
Baseball, Cricket, Rugby League, Rugby Union, Australian Rules, Tennis, Golf, Motorsport, Combat, Cycling, Darts,
Snooker, Handball, Volleyball, Kabaddi, Lacrosse, Field Hockey, Water Polo, Netball, Gaelic Games, Athletics,
Badminton, Table Tennis, Winter Sports (skiing, biathlon, ski jumping and skating), Equestrian, Gymnastics,
Shooting, Climbing, Water Sports, Weightlifting, Extreme Sports, Esports and Multi-sport (the Olympics and the
Commonwealth Games).

## Event channels

Many providers carry live sports and pay-per-view events on numbered channels that exist for one event at a
time: `NHL 01: New Jersey Devils vs. Vegas Golden Knights @ 30 Oct 06:00 PM ET` today, `NHL 01: NO EVENT`
tomorrow. They have no Gracenote station and rarely a useful XMLTV entry, so Channels DVR shows them blank and
nothing on them can be recorded.

The approach comes from [epg3r](https://github.com/maddox/epg3r) by Jon Maddox, reimplemented in coax (no code
copied): reading an event from the channel's name alone, what an empty slot looks like, one listing per game
across channels through an `episode/` id, marking airings live, new and *Sports*, league titles and game
lengths, and starting an airing 15 minutes early. [Credits](#credits) lists every idea taken from it.

When a channel has no guide data of its own (no Gracenote station, and no XMLTV id or one the provider's XMLTV
has no programs for), coax reads the name its main stream has in the provider's channel list right now. If that
name is an event, the lineup's XMLTV gets an airing for it.

Guide search also uses the Sports schedule to fill in a dated event's description and artwork when a single game
matches the stream and its name still agrees. A time labeled `London` follows the UK's daylight saving changes.

For a matchup listed by name alone, Guide search checks the downloaded provider guides for a description and
picture. The title must match, with only one start within half an hour. A Buy-In or prelims feed can open up
to an hour early, and only a listing for that same part of the show counts. The feed keeps its advertised time.

**Matched to your own Gracenote guide.** coax looks the game up in Channels DVR's guide: the upcoming NFL, MLB,
NBA, NHL, WNBA, MLS and college football and basketball games on the sources you already have in Channels DVR,
with the same Gracenote data Channels DVR shows for them (matching games to your guide is coax's own). Team
names are compared word by word, so "Devils" is the New Jersey Devils, initials count ("NY Jets", "KC"), and a small misspelling ("Clevland") still matches when
nothing matches exactly. When the same two teams play there at the time the name gives, the airing takes Gracenote's own title (*NFL Football*), matchup (*Baltimore Ravens at Buffalo
Bills*), description, picture, start and end. That is also how a name with a time but no day
(`NFL | 02 - 1pm Ravens at Bills`) gets its airing: Channels DVR's guide says which day that game is. This
needs the *DVR server URL* in Settings, and asks Channels DVR once per guide rebuild, only when a lineup has an
event channel.

**Streaming and pay-per-view games** (ESPN+, SECN+, Peacock and the like, which no TV guide lists) are looked
up on ESPN's public scoreboards, which list games by league whoever streams them: college football, basketball,
volleyball, soccer, hockey, field hockey, baseball, softball and lacrosse, the US pro leagues, the main soccer
leagues and UFC. A slot of no known league whose two teams play there at the name's time takes ESPN's league as
its title (*NCAA Women's Volleyball*), ESPN's matchup, the venue and the home team's logo. On one provider's
event slots this matched about two in three ESPN+ and Disney+ games. Events that are not two-team games (a cross
country meet, a horse race, a golf round) keep the airing their name gives.

**Games no guide or scoreboard lists** (an out-of-market game only the provider carries) are read from the name
alone, when it has a date, a time and a time zone. Airings from a name or from ESPN start 15 minutes before the
listed time, so a recording catches the pregame and an early start (a Gracenote listing keeps its own times). A league channel shows as *NHL Hockey* with the matchup as
the episode, like Gracenote shows it; any other event is titled with its own name. The airing runs for the
league's usual game length (from 2 hours for MLS to 3 hours 45 minutes for college football; 3 hours for any
other event). When both teams are ones Gracenote has named in your guide's games, the airing carries their
Gracenote team ids, so a team pass in Channels DVR records it. coax remembers every team it has seen in
`data/cache/gracenote-teams.json`, so the list fills in over a season and a team stays known after its last
game in your guide has passed. Its picture is the home team's logo from ESPN's
public team list (the league's logo when the team is not found); coax keeps each league's list for a week in
`data/cache/espn-teams-<league>.json`.

For both:

- **Recordable, and recorded once.** The airing is marked live and new, filed under *Sports*, and carries an
  episode id that is the same on every channel showing that event. When three channels carry the same game
  (the home feed, the away feed, a backup), Channels DVR lists it once and records it once. A Spanish
  broadcast, a women's game or game 2 of a doubleheader counts as a separate event.
- **Before and after.** The hours before the event are one program an hour, titled with the start on both coasts
  and the event (*6:00 PM PST / 9:00 PM EST: ...*, with the day when it is not today), a countdown under it
  (*Starts in 3 h*), and the event's description and artwork. These rows carry no genre, so Channels DVR does not
  list them as sports programs. After the event the guide lists nothing, and a channel with nothing on (`NO EVENT`, `TBD`, a slot
  number with no event after it) gets no program, so the guide never shows an empty slot as a program.
- **Kept up to date.** The guide is rebuilt after each refresh of the provider's channel list, and when an
  event changed, coax has Channels DVR download the guide again. How quickly a new event appears depends on
  the provider's *Refresh every (hours)* setting (24 by default); a few hours suits a provider whose event
  channels change through the day.

Names coax does not read, on purpose:

- **A time with no day that your guide does not have** (last week's `1pm Titans at Bengals`). Providers leave a
  game's name on a channel long after it ended; reading it as today would put last week's game on tonight.
- **A date and time with no time zone** (`2026-10-30 13:00:00`). The numbers do not say which clock they are on,
  so coax does not guess: a wrong zone would put the airing, and the recording, hours off.
- **A `start: ... stop: ...` window**, whose stop is the provider's block length rather than the game's end.

An [event group](#event-groups) is the exception to all three: you tell coax what time zone its names are in,
and it reads them. Everywhere else those channels stay as they were. Any channel that is not an event channel is never changed, and a channel
with a Gracenote station, or an XMLTV id the provider has programs for, keeps that guide. Lineups set to
*Gracenote* guide data only take no XMLTV, so they get none of this.

### Event groups

Some providers put all their event slots in one group (`NFL Game Pass`, `ESPN+ PPV`), and their names often
give only a time: `NFL Game Pass 01: 10:30am Ravens at Bills`, or `19:30 Arsenal vs Chelsea`, with no day and no
time zone. In **Providers > Groups**, each selected group has an event type: **Off**, **Slots** or **Teams**
(below). Choose **Slots** for a group of slots and set the time zone the provider's names are written in
(Eastern, Central, Mountain, Pacific, UK, Central Europe or UTC). You must choose a time zone before saving.

**The channels of an event group are sources only.** They are not sent to Channels DVR or to any other player:
they are in no playlist, guide file, HDHomeRun or Xtream Codes list and no channel collection, whatever is on
them. Their games reach your players from the [Sports](#sports) page instead: add a league or a team to the guide
there, and each game gets its own game channel, played from whichever of your sources carries it, these streams
included. Game channels skip streams labeled 4K, UHD or 2160. If those are the only feeds, the game shows
*No source*. When a service blocks 4K playback on a device, it can send an error message as video.
That video keeps playing, so it won't trigger failover.

What tagging a group gives you is the [Guide](#guide) page: coax reads each slot's name on the group's
clock, looks the game up, and the Guide page lists and searches what every slot has on. The Channels page lists them on its *Event sources* tab, tagged *Source only*. They keep their places in a lineup's numbering, so tagging or untagging a group
moves no other channel.

coax also reads each group's stream names and says so when a group looks like event slots or team channels:
**Looks like event slots**, with what it counted and a **Use** button. Nothing is tagged until you press Use and
save. It goes by the names, never by the group's name alone: at least half of them have to be slots (an event with
a date or time, a matchup, or a slot with nothing on), and a group of 24/7 channels or replays is left alone. The
time zone is filled in only when the names state one (`ET`, `PT`); when they do not, you choose it, and coax does
not save the group without one.

- **Every channel stays Gracenote or XMLTV.** Choosing Slots moves the group's channels to XMLTV, which
  drops their Gracenote station, so coax asks first when any channel would lose one. A channel added later from
  an event group starts as XMLTV. Tagging needs the provider's categories: refresh a new provider first.
- **Names are read on the group's clock.** A bare time (`10:30am`, `19:30`), a date and time with no zone, and
  the start of a `start: ... stop:` window all count. A zone in the name itself still wins. A bare time has no
  day, so its day is the day coax first saw that exact name on that slot (kept in
  `data/cache/event-names.json`): last week's name does not turn into tonight's game, and a slot that keeps a
  stale name stays on its old day. A name that changes is a new event and starts again from today. A time that
  was already over when the name appeared, and comes round again within 12 hours, is the next day's: `1am` posted
  at 10pm is tonight's 1am, not last night's.
- **A slot has a program only when something is on.** The Guide page lists a slot's event when it is today (by
  coax's own time zone) or airing now. `NO EVENT`, `24/7`, a bare slot number (`EVENT 26`, `PPV 07`,
  `[PPV EVENT 37]`, or `ESPN+ 12` in a group of `ESPN+` slots), finished events, events on a later day and slots
  with no name have none. A game stays listed an hour past its expected end (overtime, delays). A name coax
  cannot read, or one with no time (`NFL Game Pass 03: Bills`), shows that name for as long as the provider keeps
  it there, because something is probably on.
- **The program is coax's reading, never the provider's programs.** Matching to your Gracenote guide and ESPN
  works as above.
- **Slot names are looked up as they appear.** After each provider refresh (the only time slot names change), each
  settings or channel change, and each full guide refresh, coax takes each slot whose name says a game is on in the next 48 hours (or started up
  to 6 hours ago) and looks it up: your Gracenote guide first, then ESPN's
  scoreboards, the league's own when the label names one. A name with two teams and no time
  (`PPV 07: 49ers vs Seahawks`) matches when exactly one game of those teams falls in that window; a name with one
  team and a time (`NFL 04: Seahawks 8pm`) matches that team's game within 30 minutes of it. A match gives the
  slot the game's real title, matchup, venue, kickoff in your time zone, start and picture. A team channel's game
  is built the same way.
- **Answers are kept.** A name is asked about once;
  a name nothing matched is asked again at the next refresh at least 2 hours later, and a renamed slot at once. A scoreboard day read in the
  last 2 hours is read from disk. Parts of a fight card (early prelims, prelims, main card) and a multiview are
  separate programs, so a recording of one never stands in for another. A UFC slot's description says who is
  fighting, from ESPN's UFC scoreboard: the main event first, then the other bouts from the top of the card
  down with their weight classes (a champion's five-round fight at their weight is marked as a title fight),
  and the venue. A slot for one part of the card lists that part's bouts, and a long card is cut short with a
  count of the rest. The card is found by its number in the name (`UFC 334`), else by a fighter's name, else as
  the only UFC card of those days when the name names no fighters; when none fits, the entry keeps its name alone. A
  weigh-in or press conference a day or more before its numbered card lists that card's fighters too, once
  coax has read the card's day. With a
  TheSportsDB key in Settings, an event that only its name describes (a boxing card, a fight night) takes
  TheSportsDB's description, picture and venue when it lists the event that day. Each full guide rebuild checks
  up to six new names and rechecks up to two. At least one recheck is reserved for a name TheSportsDB missed.
  From a day before a timed event until six hours after its start, coax can check again after six hours, even
  if it found the event earlier. That lets late additions to a fight card reach the guide. A timed slot for a numbered
  BKB card checks [BKB's schedule](https://bkbbareknuckle.com/schedule/) first for the headliners and venue.
  The card number, date and any fighters named in the slot must agree. A fight card neither
  knows (bare knuckle, PFL, RIZIN, the boxing promoters) is looked up in the [WhoFights](https://whofights.com)
  list, a volunteer's public feed of upcoming cards: it gives the card's full name, promotion and venue, needs no
  key, is read as one list a few times a day (no event name is sent), and is simply skipped when it does not
  answer. An MMA card (Ares, PFL, regional shows worldwide) lists who is fighting from
  [Sherdog](https://www.sherdog.com)'s public pages: its list of upcoming cards a few times a day, then the page
  of each card a slot names (a few per guide rebuild), with no key and no event name sent. Sherdog is a website,
  not a data service, so when its pages change coax keeps the cards it already read and new ones stay as their
  names until coax is updated. coax reads a website's `robots.txt` once a day and leaves alone the pages it asks
  not to be read. Sherdog is asked before WhoFights. A show on [TrillerTV](https://www.trillertv.com)
  (wrestling, bare knuckle and other pay-per-views) takes the promotion's own description, poster and venue from
  TrillerTV's schedule and the show's page, read the same way; it is asked after Sherdog and before WhoFights. A
  race night on [FloRacing](https://www.floracing.com) (USAC, dirt and drag racing) takes its full name, venue and
  picture from FloRacing's event page, found through the site's list of events once a day; a name that fits
  many events (a series raced all season, with no place in the name) is left alone.
- **Kept current.** Slot names only stay current if the provider's channel list does, so the dialog suggests a
  *Refresh every (hours)* of 4 or less on the provider.
- **Auto-match leaves them alone.** Event channels get no station and no backups, and the Channels page, on its *Event sources* tab, shows
  *XMLTV · event* and does not count them as unmatched.

#### Team groups

Some providers give each team its own channel (`Buffalo Bills`, `Arsenal`) that only has something on when the
team plays. For such a group, choose **Teams** instead of **Slots** in **Providers > Groups** and pick the
league. The leagues offered are the ones ESPN's public scoreboards cover; with a TheSportsDB key (below) the
list also has TheSportsDB's leagues.

- **Its game on game days.** On a day its team plays, the Guide page lists the game on the channel. Like a
  slot, the channel itself is a source only.
- **Matched by name.** The channel's name is matched against the league's team list (before that list is
  saved, against the teams in the saved games). A name that matches no team, or more than one, has no game, and
  the log names it so you can see something is off.
- **Schedules come from ESPN.** coax reads ESPN's public scoreboards for yesterday, today and tomorrow. They
  are unofficial and can change or go away; when ESPN does not answer, the last copy coax saved is used. The
  schedules are fetched only with the full guide refresh: every 12 hours (sooner when an XMLTV source asks),
  after a scheduled refresh of a provider's channel list, when the XMLTV sources change, when TV-only
  groups change a lineup's channels, and when a lineup in Channels DVR needs its whole guide again
  (its channels or guide settings changed). Everything else only reads the saved copies.
- **TheSportsDB (optional).** Paste a key in **Settings > Sports schedules** to add the leagues ESPN does not
  cover, and to fill in a league and day that ESPN does not answer for and coax has no copy of. TheSportsDB
  spells some teams its own way (`Brighton and Hove Albion`), so on such a day the team is matched loosely. The key is saved in the config, is never shown
  again (the field only says one is saved) and is never written to the logs. With a key, coax also asks
  TheSportsDB about event slots that only their name describes (the name is sent to it) for a description, a
  picture and the venue.
- The Slots notes above about the Gracenote station and the confirmation apply to teams too.

## Video on demand

Most providers also have a large library of movies and series. coax can show the ones you choose in two places,
and each title can go to either or both:

- **Plex** (recommended): coax serves them as its own Plex server, named Coax, to every official Plex app.
  Nothing is imported, so a whole group of tens of thousands of titles is there at once and Plex stays fast. See
  [On demand in Plex](#on-demand-in-plex).
- **Channels DVR**: coax puts them into Channels DVR's own library, under **Movies** and **TV Shows** next to
  your recordings and your own media, where Channels DVR's search finds them, each labeled with its provider
  group. They get artwork and descriptions and remember where you stopped. They never appear in the guide.

> [!WARNING]
> **Adding a lot of titles to Channels DVR makes it slow and unstable.** Every movie screen and every new movie makes Channels
> DVR walk its whole movie list, so tens of thousands of titles make it crawl (at about 92,000 movies, adding a
> couple of dozen at once took minutes each, and its apps waited behind them). Keep Channels DVR to hand-picked
> titles and small groups, and use Plex, Jellyfin or Emby for big groups.

You choose in two ways, on the **On demand** page, with the **Channels**, **Plex**, **Jellyfin** and **Emby**
boxes next to *Add* saying where the titles go (Plex, Jellyfin and Emby show once they are switched on in
Settings):

- **Pick titles one by one.** Search the catalog, check a movie or a show, press *Add* and *Save*. Good for
  watching one title soon: only what you pick goes to Channels DVR, ahead of anything else coax is adding or
  removing, and a pick for Plex is there at once.
- **Add all** for a whole group, with a switch for each destination. Every title in the group goes there, and so
  does everything the provider adds to it later. In Channels DVR a large group takes hours to add, keeps
  Channels DVR busy meanwhile and slows it down for good once it is in: use Plex, Jellyfin or Emby for it.
  With three or more destinations shown, the switches are compact pills: **C**, **P**, **J** and **E**.

**Passthrough only.** Video on demand is never transcoded or remuxed, and ffmpeg is not involved at all. coax is
only a relay: the Channels app asks coax for the movie, coax fetches the provider's file over its own connection
(through the VPN, if you use one) and hands the bytes on exactly as the provider sends them. coax sits in the
middle for two reasons: your provider's address and login stay out of Channels DVR and go through the VPN, and
coax can count the movie against your provider's lines like a channel (live TV and recordings come first). The
Transcode setting applies to live TV only.

**Setting it up for Channels DVR** (for Plex, see [On demand in Plex](#on-demand-in-plex))

1. Give coax Channels DVR's **Imports** folder: set `CHANNELS_DVR_IMPORTS` in the `.env` to the `Imports`
   folder inside the folder where Channels DVR keeps its recordings, then run `docker compose up -d`. If Channels
   DVR runs on another machine, share that folder over the network and mount it on the coax machine first.
   coax (uid 1000) needs to be able to write in `Imports/Movies` and `Imports/TV`. It never changes an owner:
   the folders and files it makes are open to every user (folders 777, files 666), so whatever user Channels
   DVR or your other tools run as can still manage them. The *On demand* page says so when the folder is
   missing or not writable.
2. Set the *Base URL* and the *DVR server URL* in coax Settings (they are needed for live TV anyway).
3. On the **Providers** page, press **On demand groups** on a provider and check the movie and series groups to
   make available. This adds nothing to Channels DVR by itself: it decides which groups the On demand page
   shows, so the groups you never want (other languages, adult content) stay out of the catalog. Groups the
   provider adds later start unavailable.
4. Open the **On demand** page and pick titles, or switch on *Add all* for a group.

**The On demand page.** It works like the Channels page:

- **Groups** on the left, with the number of titles in each and an *Add all* switch for each destination,
  *Channels*, *Plex*, *Jellyfin* and *Emby* (on a phone, the *Groups* button). With three or more shown the
  switches become small *C*, *P*, *J* and *E* buttons so the group names still fit; hover or focus one to see
  which it is.
  Click a group to show only its titles.
- The **Catalog** lists every title in the available groups, newest first. Each row shows the year, the
  group, the copy's quality (*DV*, *4K* or *HD*, from the provider's labels; a copy without one counts as HD) and
  where it stands: *In Channels*, *Pending* (saved, on its way), *Hand-picked* or *Add all* for Channels DVR,
  *In Plex* or *Plex · Add all* for Plex, *In Jellyfin* or *Jellyfin · Add all* for Jellyfin, and *In Emby* or
  *Emby · Add all* for Emby. Search ignores
  case, accents and a leading *The*, *A* or *An*, and matches the year too (`heat 1995`). Filters: Movies, TV
  Shows or both, provider, group, and *Not added*, *Added* (saved for any destination), *In Channels*, *In Plex*,
  *In Jellyfin* or *In Emby*.
- The **Content** list shows everything that is or will be in one of the destinations, including every title of
  an *Add all* group. A title that *Add all* sends to every destination is grayed out without a checkbox: an
  *Add all* group is all or nothing, so to remove its titles switch *Add all* off. A title *Add all* sends to one
  of them can still be picked for the others. Hand-picked titles can be checked and removed. Filters:
  *Hand-picked*, *Add all*, *Pending*, *Duplicates* and *Unsaved*.
- Check rows, click a row, Shift-click for a range, *Select this page*, or *Select all that match* for every page at
  once. The **Channels**, **Plex**, **Jellyfin** and **Emby** boxes next to *Add* (and *Remove*) say where the change goes:
  one or several. Only the destinations switched on in Settings, Outputs are offered, and when Plex
  is on but not connected yet, or Jellyfin or Emby cannot be reached, the page links to Settings. The page remembers your
  last choice; the first time it starts on Plex when Plex is switched on in Settings, else on Channels. *Add* and
  *Remove* go into your unsaved changes: a bar shows what is to be added and removed in each with **Save** and
  **Dismiss**. Nothing reaches any destination until you press Save. When
  thousands of titles are headed for Channels DVR, the page warns that this makes Channels DVR slow and unstable and points
  to Plex, Jellyfin or Emby. The unsaved changes are kept in coax as you
  work, so a reload, another device or a restart never loses them; another open window shows the newest copy
  instead of saving over it. A change to a title the provider has stopped offering is dropped, and the page says so.
- **Hand-picks go first.** Saved picks are added before anything an *Add all* group is still importing, so a
  movie never waits behind a long import.
- **Duplicates.** The same movie is often offered more than once. Of the copies with the same title, language
  and quality, coax keeps only the best one (an HD copy listed twice shows once, in every group either copy was
  in). HD, 4K and 4K Dolby Vision copies, and copies in another language, are separate titles, and you can pick
  more than one of them. The page tags them *Duplicate* and the save bar says how many of the titles to add are
  another copy. Channels DVR lists
  copies as one title under Movies, and each copy carries its own group's label; a 4K or Dolby Vision copy
  has it in its name (*Heat (4K)*, *Heat (4K Dolby Vision)*). Within *Add all* groups
  the same title in two groups is added once and labeled with both.
- A hand-picked show brings all its episodes and keeps getting new ones; removing it removes them all.
- Switching *Add all* for Channels DVR on asks first, with the number of movies, shows and episodes and about
  how long they take (from the speeds measured below; movies go in more slowly as the movie library grows), and
  warns when the group is large. The group's hand-picked titles become part of it. Switching it off asks first
  too: every title of the group leaves Channels DVR, including titles you had picked by hand before. The *Plex*,
  *Jellyfin* and *Emby* switches turn on at once, without asking; switching *Jellyfin* or *Emby* off asks first,
  with the counts, since their titles leave with their watch history. Each switch only changes its own
  destination.
- The page also shows the library's progress (titles being added, TMDB details still to fill in, the last
  sync), **Sync now**, and a warning when the Imports folder is not connected or Channels DVR answers with an
  error.

**How titles get into Channels DVR.** coax creates each title through Channels DVR's own API, with the
provider's name, year, artwork, plot and TMDB id, instead of waiting for Channels DVR's folder scanner (which
looks every title up one after another, about two seconds a movie). Hand-picked titles go first, then movies,
newest first, then the shows and their episodes. Each title is visible and playable as soon as it is added, with its labels.

**Channels DVR stays usable meanwhile.** Channels DVR saves titles largely one at a time, and each new movie
costs it more as its movie library grows. Sending it more at once does not make it faster: the extra requests
only queue inside Channels DVR, every app waits behind them (long enough to disconnect), and it starts
answering *busy*. So coax lets at most 4 changes (new titles, labels, removals, TMDB matches) into Channels
DVR at once, starting with 2. A slow answer (over 12 seconds) or a *busy* answer halves that and pauses for 15
seconds; a run of quick answers lets it climb back. A title that gets no answer is never added twice: on the
next sync coax first looks for the item Channels DVR made anyway and takes it in.

How fast that is depends on your Channels DVR server. Measured on a real server: movies go in at about 95 a
minute into an empty library, slowing steadily as the movie library grows (about 45 a minute at 92,000
movies), and episodes at about 110 a minute. A provider with about 92,000 movies and 39,000 episodes takes
about a day and a half to add in full, and Channels DVR then works through its own processing of the new titles
for hours more. Hand-picking titles, or Add all for a few groups, keeps this short. Large libraries also make
Channels DVR's own Movies screen slower to open: it reads its whole movie list for each view, so tens of
thousands of movies mean a few seconds per screen. For big groups use [Plex](#on-demand-in-plex) instead.

Series need one request to the provider per show for its episode list, so they come in batches, newest shows
first: about every 300 shows (or every 10 minutes) the batch goes to Channels DVR. A sync reads episode lists
for up to half an hour, then carries on 15 minutes later (an hour later if the provider starts refusing), until
every show is in. The On demand page shows how many series are still to read.

**Filling in the details.** Providers' metadata is often thin: a name and a poster, sometimes not even a year.
coax fills the gaps in two steps:

1. **Before a title goes to Channels DVR**, coax looks it up on TMDB itself (through Channels DVR's built-in TMDB
   search, so no API key is needed) and picks the result with the same name and year; the provider's own TMDB id
   wins when it has one. What the provider lacks (poster, description, year, genres, TMDB id) is taken from TMDB,
   so a title has its poster and description the moment it appears.
2. **After the titles are added**, coax has Channels DVR match each movie and show on TMDB, a few at a time,
   shows first. Channels DVR then fetches the rest: runtime, cast, content rating and background art, and for a
   show every episode's title, description and runtime. This waits while titles are being added, so the two do
   not compete for Channels DVR, and on a large library it takes many hours. Until a movie's turn comes its
   runtime shows as 1 second. The On demand page shows how many titles are still waiting. A title with no match keeps
   the details from step 1.

**How it looks in Channels DVR.** Every title carries a Channels DVR label named after the provider and the
group it came from (for example *My Provider · New Releases*; an episode, its show's), so you can filter by group
or build your own Smart Rule on it. coax makes no collections or sections: a collection of tens of thousands of
titles is slow to open. Any collection or section coax finds that it made itself is deleted on the next sync
(only those coax made), and titles in Channels DVR without their labels get them in the background, at the
same gentle pace as new titles; the On demand page shows *labeling titles in Channels DVR (N of M)* meanwhile.
Labels you add yourself are kept. The titles are listed in Movies and TV
Shows next to your own media:
Channels DVR's search only finds titles listed there, and a provider with tens of thousands of titles is
unusable without search.

**Staying up to date.** coax syncs on *Save*, on *Sync now*, and on the provider's refresh schedule
(*Refresh every (hours)*, at least 12 hours apart; a provider set to 0 syncs only on *Save* and *Sync now*).
Titles the provider adds to an *Add all* group appear, new episodes of a hand-picked show appear, and titles the
provider removes are removed. A list that suddenly has less than half its titles is treated as a provider hiccup
and ignored, unless the provider keeps answering that way for three days. Switch *Add all* off, or make a group
unavailable on the Providers page, and its titles go away. A hand-picked title you delete
inside Channels DVR (for a show: all its episodes) stops being a pick, so coax does not add it back; titles of
an *Add all* group you delete there are not added back either. A provider
switched off keeps its library (watch state and resume included) but does not sync or play until it is back
on. Nothing else in Channels DVR is touched: coax only writes inside `Imports/Movies/.coax` and
`Imports/TV/.coax` (the dot keeps Channels DVR's scanner out of them), one folder per movie. The files stay
there because Channels DVR plays a title, and keeps it, only while its file exists.

**How it plays.** Each title is a Channels DVR *Stream File*: a small text file holding a coax address, never the
provider's (your login stays out of Channels DVR). When you press play, the Channels app asks coax, and coax
fetches the file from the provider through its own connection (and the VPN, if you use one) and passes the
bytes on exactly as they are. There is no transcoding and no remuxing: 4K, HDR, Dolby Vision and Atmos reach
your player untouched. A movie downloads much faster than it plays, so the player keeps its own buffer and the
reserve that live TV needs is not used.

**Provider connections.** A movie uses one of your provider's connections while it plays, like a channel, and
never more than one, however the player reads the file:

- The Channels app opens several connections to coax for one movie: one at the start, one to read the file's
  index at its end, and a burst of them when you fast forward. coax turns these into a single connection to the
  provider: a new read closes the old provider connection first, a burst of seeks connects only for the last
  one, and the index (read once and kept in memory) is answered by coax itself.
- If the provider answers "too many connections" right after a seek (it has not yet noticed the old connection
  close), coax retries for a few seconds.
- A line is held only while it's needed, for every player: it goes back at once when the app reports a stop, 8 seconds
  after the reads end when the app reports a pause, and 45 seconds after the reads end when the app says nothing. The next
  read takes a line again. A player with a lot buffered can keep playing with no line in use and no card on the Status page.
- **Live TV and recordings come first.** If every line is busy and a channel is tuned or a recording starts,
  coax stops the movie to free its line.
- When no line is free, the movie does not start. On the Status page every movie or episode playing has its
  own card next to the channels (title, viewer, provider and line, bitrate, time playing and data sent), and it
  counts in the line usage like a channel. **Stop stream** on its card ends the play and frees the line.

Movies and episodes play from coax's Base URL, so they play on your home network. Outside it they play only if
the device can reach coax.

**M3U providers.** In an M3U playlist, movies and episodes are told apart from live channels by their address
(a video file such as `.mkv` or `.mp4`, or a `/movie/` or `/series/` path). They are kept out of the channel
catalog and offered under **On demand** instead. An entry whose name has `S01E02` (or `1x02`) is an episode;
the others are movies.

## On demand in Plex

coax can be a Plex server of its own. It shows up as **Coax** in every official Plex app (Apple TV, Roku, phones,
smart TVs, the web), with two libraries: **Movies** (every movie you send to Plex on the **On demand** page, from
every provider) and **TV Shows** (every show). Each title carries real genres (Plex's own, else the
provider's, plus any group of it that is a genre, such as Comedy), so a library's genre list browses by genre. This is the way to go for big groups:
nothing is imported anywhere, so a group of tens of thousands of titles is in Plex as soon as its *Add all*
switch is on, and browsing stays fast. Titles you pick for Plex appear at Plex's next refresh after *Save*. When
a provider has a title in HD, 4K and 4K Dolby Vision, each copy is a title of its own, labeled *Heat (4K)* and
*Heat (4K Dolby Vision)* (the HD copy keeps the plain name), each with its own watched state; copies in another
language are titles of their own too. coax fills in posters, summaries, ratings and cast from Plex's own metadata service as it
matches each title, a few at a time in the background, starting with what you open.

**How it works.** A Plex app needs a real Plex server: one claimed with your Plex account, with Plex's own
certificate, that Plex's servers know about. coax gets that from a small companion container, `coax-plex`: an
official, unmodified Plex Media Server whose only jobs are that identity, its certificate and checking who may
see the titles. It never stores, scans or plays your titles. coax reads its certificate and server id (its
config folder is mounted into coax read-only), answers the Plex apps itself on port 32499 with the catalog,
artwork and details, and asks `coax-plex` whether each app's Plex account may see Movies, TV Shows or
both. Plex apps play the provider's file as it is (Direct Play): coax relays it byte for byte, like
every other on demand play, through the VPN if you use one, and it counts against your provider's lines (live TV
and recordings come first). Where you stopped and what you watched are kept by coax.

**Converting for apps that cannot play a file as is.** Some Plex apps cannot play every file directly: Plex in a
web browser does not take MKV, DTS, TrueHD, E-AC-3, HEVC or Dolby Vision, and a desktop app may ask for a
conversion too. coax converts for them itself, as a Plex Media Server would: it keeps the picture as it is when the
app can take it (H.264, or HEVC when the app says so) and only turns the sound into AAC stereo; the picture is
converted to H.264 only when it has to be (a codec the app cannot play, or a lower quality picked in the app), on
the graphics card when coax has one (the same Intel/AMD or NVIDIA detection as live TV transcoding), else on the
CPU. HDR and Dolby Vision become SDR when the picture is converted. A conversion still reads the title once,
through coax, on one provider line like any other play; a seek restarts it at the new point, it reads at about twice real time after a quick start, and one that nobody
watches is stopped within a minute. Apps that play the file directly (Apple TV and most TV apps) are not affected.

Direct play always comes first; coax converts only for an app that cannot play the title as it is. Converting is
on by default and can be switched off on the Plex card in Settings (*Convert for apps that cannot play a title as it
is*), for a server without a GPU or anyone who never wants it: such an app then says it cannot play the title. Re-encoding
the picture of a 4K, HDR or Dolby Vision title is heavy work, so it also needs *Also convert 4K, HDR and Dolby
Vision video*; while that is off, such a title is not converted and the app says so.

A title's file is read once, the first time it's played, so that play can take a second or two longer. Browsing never reads a file or opens a line.

**Always convert old formats** (off by default) is for files many players cannot read at all, an old AVI for example, where they just show an error. It applies to every Plex app and costs GPU or CPU time while a title converts. It only applies to coax's Plex server: Jellyfin and Emby decide this for themselves.

- **Never converted:** H.264, HEVC (H.265, including HDR and Dolby Vision), AV1, VP9 and VVC (H.266) video in MKV, WebM, MP4, M4V, MOV, TS (M2TS) or MPG.
- **Everything else is converted.**

**Setting it up**

1. **Start `coax-plex`.** In the `.env`, set `PLEX=1` and run `docker compose up -d` (with
   `-f docker-compose.vpn.yml` for the VPN compose). Its files go in a `coax-plex` folder inside `HOST_DIR`, next
   to coax's `data` folder; Docker and coax make everything in it, including the two tiny control videos the
   Coax Movies and Coax TV Shows libraries need. This also publishes port 32499 (`PLEX_PORT`) for coax.
2. **Switch it on in coax.** In coax *Settings*, under **Plex**, fill in the identity server URL
   (`http://<this-host>:33400`), keep the identity folder `/plex-identity` and the port 32499, switch on
   *Serve on demand titles to Plex* and save.
3. **Connect to Plex.** On the same card, press **Connect to Plex**. A Plex sign-in page opens in a new tab: sign
   in with your Plex account and allow coax. Back in coax the card says *Connected* within a few seconds (it
   waits up to five minutes for you). coax then claims `coax-plex` for your account, names it **Coax** and
   creates its two control libraries, **Coax Movies** (`/control-media/movies`) and **Coax TV Shows**
   (`/control-media/tv`). Your Plex sign-in is used for these steps only and is never stored or logged. Pressing
   it again on a server that is already claimed only checks the name and the control libraries. Connecting also
   clears `coax-plex`'s allowed networks: `ALLOWED_NETWORKS` in the compose file only lets coax claim it, and
   once claimed Plex would let anyone on those networks in without signing in.

   > [!NOTE]
   > **With the VPN compose, Plex shows a Security Alert** ("Another device is attempting to sign in using your
   > Plex account") with an address and city that are not yours. That device is coax: it runs inside Gluetun, so
   > its sign-in request reaches Plex from your VPN's address. Press **Sign In**. The `coax-plex` container
   > itself is not behind the VPN.
4. **Share it, if you like.** The two control libraries are the keys: an account that can see *Coax Movies* sees
   the Coax server's Movies, and one that can see *Coax TV Shows* sees its TV Shows. To
   share with your household, share these two libraries with them (or grant them to managed users in Plex
   Home), as with any Plex server.
5. **Pick titles.** On the **On demand** page, check *Plex* next to *Add* and add titles, or switch on a group's
   *Plex* *Add all*. Save, and they are in the Coax server in your Plex apps.

The status line on the Plex card shows whether coax's Plex server is running and on which port, whether the
certificate was found, whether it is connected to your Plex account and how far
the details from Plex have come (*Plex details looked up: 12,400 of 92,000 titles*). coax looks up Plex's own
posters, summaries and cast for every title in the background, a few at a time; whatever a Plex app opens is
looked up first, so what you browse already has them.

**Watching in a web browser?** Chrome, Edge and other Chromium browsers ask before app.plex.tv may reach a server
on your network. In the site settings of app.plex.tv, allow **Local network access**, then reload. The Plex apps (Apple TV, Roku, phones, smart TVs) need nothing.

If Connect cannot claim the server, claiming by hand still works: get a token at
[plex.tv/claim](https://www.plex.tv/claim), put it in `PLEX_CLAIM`, run `docker compose up -d` again within 4
minutes, empty `PLEX_CLAIM` again, then press Connect to Plex for the name and the control libraries.

Plex apps reach coax on your home network at Base URL's host and port 32499 (coax tells Plex on Connect). Never forward the `coax-plex` admin port
(33400) to the internet.

**Taking titles out.** Turning a group's *Plex* *Add all* off, or removing a hand-pick, takes those titles out
of the Coax server at once (a title another group still sends stays, without that group's genre). Switching off *Serve on demand titles to Plex* in Settings stops coax's Plex server
right away: every Coax library disappears from the Plex apps.

### Uninstalling (Plex)

1. In coax *Settings*, under **Plex**, press **Disconnect from Plex**. Coax leaves your Plex account and the Plex
   apps stop showing it. Nothing in your own Plex server changes.
2. Switch off *Serve on demand titles to Plex* and save.
3. Stop and remove the `coax-plex` container (turn it off in the `.env` and run `docker compose up -d`, or
   `docker rm -f coax-plex`), then delete its folder, `coax-plex` inside `HOST_DIR`.

## On demand in Jellyfin

coax can also put the titles you send to Jellyfin into your own Jellyfin server. Jellyfin plays a `.strm` file
(a small text file holding a video address) like any other video, so coax writes one for each movie and episode
into a folder that both containers share, and makes the libraries itself through Jellyfin's API: two libraries,
*Movies* with every movie you send to Jellyfin and *TV Shows* with every show, from all your providers together.
You still choose by group on the **On demand** page (*Add all*, or single titles); the group only decides what
goes, not where it lands. Jellyfin keeps one library per name, so if you already have a library called *Movies*,
coax's is *Movies (coax)*. Jellyfin looks the titles up on its own (posters, plots, cast) the way it does for any
library.

**How it works.** Each `.strm` file holds coax's own address (your Base URL, `/vod/...`), never the provider's,
so your provider login stays out of Jellyfin and every play goes through coax: through the VPN if you use one,
counted against your provider's lines (live TV and recordings come first), byte for byte with no transcoding.
The folder holds a Movies and a TV Shows folder:

```
Movies/Heat (1995)/Heat (1995).strm
Movies/Heat (1995) [4K]/Heat (1995) [4K].strm
Movies/Heat (1995) [4K Dolby Vision]/Heat (1995) [4K Dolby Vision].strm
Movies/Heat (1995) - FR/Heat (1995) - FR.strm
TV Shows/Lost (2004)/Season 01/Lost (2004) - S01E01.strm
```

The HD, 4K and 4K Dolby Vision copies of a movie or show are separate titles, each in its own folder: the HD copy
under the plain name, the others with *[4K]* or *[4K Dolby Vision]* after it. A copy in another language than most
of the provider's titles is a title of its own, with the language after its name. A title in two groups is there
once. coax makes each library with chapter
images and trickplay previews off: both read every video from start to end, and for coax that would mean holding a
provider line for every movie in the library. When you turn a group off for Jellyfin (its *Add all* switch, or its
last hand-pick), its titles leave the two libraries. coax only ever removes files and libraries it made: nothing
outside its folder, and no library of yours, even one that points at its folder.

coax writes the files after *Save* and *Add all* on the **On demand** page, after a provider refresh, whenever a
provider's movie and series lists change, and when you press *Sync now* in Settings. Series need their episode
lists, which coax reads from the provider a few at a time, never while the Channels DVR sync reads them. A big
group can take more than one pass; Settings shows how many series are still to read. After changes coax asks
Jellyfin to scan its libraries, at most once every five minutes.

**Setting it up**

1. **Pick a folder for the files** on the machine running coax, for example `/opt/coax-jellyfin`, and set
   `JELLYFIN_FOLDER` to it in the `.env`. Run `docker compose up -d` (with `-f docker-compose.vpn.yml` for the VPN
   compose): coax sees it as `/jellyfin`.
2. **Mount the same folder into Jellyfin**, read-only is enough, for example at `/media/coax`:
   `- /opt/coax-jellyfin:/media/coax:ro` under `volumes:` of your Jellyfin container. If Jellyfin runs on
   another machine, share the folder over the network and mount it there.
3. **Connect coax to Jellyfin.** In coax *Settings*, under **Jellyfin**, type the Jellyfin URL (for example
   `http://192.168.1.50:8096`) and press **Connect to Jellyfin**. coax shows a Quick Connect code: enter it in a
   Jellyfin app signed in as an administrator (*Quick Connect* in the user menu). coax keeps the sign-in it gets.
   If Quick Connect is off in your Jellyfin, make an API key instead (*Dashboard*, *API Keys*, the plus button,
   name it `coax`) and paste it into *API key*.
4. **Switch it on in coax.** On the same card, fill in the folder as coax sees it (`/jellyfin`) and as Jellyfin
   sees it (`/media/coax`), switch it on and save. *Check folder* confirms Jellyfin sees coax's files. The status
   line shows whether coax reaches Jellyfin, its libraries and files, and the last sync.
5. **Pick titles.** On the **On demand** page, check *Jellyfin* next to *Add* and add titles, or switch on a
   group's *Jellyfin* *Add all*. Save, and they show up in Jellyfin after its scan.

With the VPN compose, coax reaches Jellyfin on your LAN through `LAN_SUBNETS`, like Channels DVR. Jellyfin and its
apps play the files from coax's Base URL, so that address must work from wherever Jellyfin and its apps run.

Jellyfin decides how each title plays: directly when the app can, otherwise it converts the title itself, on its
own hardware. Whether and how it converts (hardware acceleration, who may transcode) is set in Jellyfin's
dashboard, not in coax.

### Uninstalling (Jellyfin)

1. In coax *Settings*, under **Jellyfin**, switch it off and save. Switched off is a pause: the files and
   libraries stay until you remove them.
2. Press **Remove coax's libraries and files from Jellyfin** and confirm. coax deletes the libraries it made
   and the `.strm` files it wrote, with the folders they leave empty. Any other library in Jellyfin, and any
   other file in the folder, stays.
3. Press **Disconnect** on the Jellyfin card (or, if you used an API key, delete the `coax` key in Jellyfin,
   *Dashboard*, *API Keys*). Then remove the folder's mount from Jellyfin's
   container, empty `JELLYFIN_FOLDER` in coax's `.env` and delete the folder.

## On demand in Emby

Emby works the same way as [Jellyfin](#on-demand-in-jellyfin) (Jellyfin started as a copy of Emby): coax writes a
`.strm` file for each movie and episode into a folder both containers share, and makes the same two libraries,
*Movies* and *TV Shows*, through Emby's API, with the same folders as Jellyfin (a 4K or Dolby Vision copy is a
title of its own, *[4K]* or *[4K Dolby Vision]*). Each file holds coax's own address, so every play goes
through coax. Chapter images, video preview thumbnails and intro detection are off in coax's libraries: each reads
every video through and would hold a provider line for it. Emby, Jellyfin, Plex and Channels DVR are chosen apart
on the **On demand** page: a title can go to any of them.

Emby's own apps on phones and game consoles need Emby Premiere for full playback; coax does not.

**Setting it up**

1. **Pick a folder for the files** on the machine running coax, for example `/opt/coax-emby`, and set
   `EMBY_FOLDER` to it in the `.env`. Run `docker compose up -d` (with `-f docker-compose.vpn.yml` for the VPN
   compose): coax sees it as `/emby`.
2. **Mount the same folder into Emby**, read-only is enough, for example at `/media/coax`:
   `- /opt/coax-emby:/media/coax:ro` under `volumes:` of your Emby container. If Emby runs on another machine,
   share the folder over the network and mount it there.
3. **Make an API key in Emby**: *Dashboard*, *API Keys* (under *Advanced*), *New API Key*, name it `coax`.
4. **Switch it on in coax.** In coax *Settings*, under **Emby**, type the Emby URL (for example
   `http://192.168.1.50:8096`), paste the API key, fill in the folder as coax sees it (`/emby`) and as Emby sees
   it (`/media/coax`), switch it on and save. *Check folder* confirms Emby sees coax's files. The status line
   shows whether coax reaches Emby, its libraries and files, and the last sync.
5. **Pick titles.** On the **On demand** page, check *Emby* next to *Add* and add titles, or switch on a group's
   *Emby* *Add all*. Save, and they show up in Emby after its scan.

With the VPN compose, coax reaches Emby on your LAN through `LAN_SUBNETS`, like Channels DVR. Emby and its apps
play the files from coax's Base URL, so that address must work from wherever Emby and its apps run.

Emby decides how each title plays: directly when the app can, otherwise it converts the title itself, on its own
hardware. Whether and how it converts is set in Emby's dashboard, not in coax.

### Uninstalling (Emby)

1. In coax *Settings*, under **Emby**, switch it off and save. Switched off is a pause: the files and libraries
   stay until you remove them.
2. Press **Remove coax's libraries and files from Emby** and confirm. coax deletes the libraries it made and the
   `.strm` files it wrote, with the folders they leave empty. Any other library in Emby, and any other file in
   the folder, stays.
3. Delete the `coax` key in Emby (*Dashboard*, *API Keys*). Then remove the folder's mount from Emby's container,
   empty `EMBY_FOLDER` in coax's `.env` and delete the folder.

## Live TV in Jellyfin

Coax can put your lineups into Jellyfin as live TV, managed from coax the same way as Channels DVR: one click
on a lineup's card (*Add to Jellyfin live TV*), then coax keeps that tuner and its guide in step automatically
whenever you change the lineup. This is separate from on demand titles above: live TV has its own switch and
shares nothing with the `.strm` libraries except the server URL and its Jellyfin credential (API key or
Quick Connect sign-in).

**Setting it up**

1. **Switch live TV on.** In coax *Settings*, under **Jellyfin**, switch on *Serve live channels to Jellyfin* and
   save. It uses the same URL and the same Jellyfin credential as on demand: saving accepts an **API key** or a
   **Quick Connect** sign-in — but a Quick Connect token may lack the *ManageLiveTV* permission, in which case
   Jellyfin refuses provisioning when coax tries to set up a lineup's tuner and guide. If that happens, make
   an API key in Jellyfin's *Dashboard*, *API Keys*, paste it into *API key*, and save again (a saved API
   key takes precedence over the Quick Connect token; clear it to go back to Quick Connect).
2. **Add your lineups.** On the **Lineups** page, press *Add to Jellyfin live TV* on each lineup you want there.
   Coax makes one M3U tuner per lineup (named *coax \<lineup\>*, unlimited simultaneous streams, viewers share
   one pull) and one XMLTV guide scoped to that tuner. Your channel numbers are the tuner's numbers, and the
   guide is coax's XMLTV only — Jellyfin's own guide data is never used for coax channels. Guide programs
   usually appear within a minute or two (the card says *Provisioning…* until they do).
3. **Let your Jellyfin users watch live TV.** Each Jellyfin user needs Live TV enabled for them in Jellyfin's
   dashboard (*Users*, then the user's permissions). Coax does not manage Jellyfin users.

**Things to know**

- **Overlapping lineups.** If two live lineups in Jellyfin share a channel, Jellyfin matches guide programs to
  only one of its tuners for that channel, so some channels can show the wrong programs. The add dialog warns
  you and names the channels; split your lineups so each channel is in only one Jellyfin-live lineup.
- **Another guide provider can shadow coax.** If something else in Jellyfin provides guide data for *all*
  tuners, Jellyfin may prefer it for coax's channels. The lineup card warns you (*may shadow coax's guide*);
  coax scopes its own guide to its tuner and leaves the other provider alone — scope or remove it in Jellyfin's
  dashboard if programs go missing.
- **Changing the Base URL re-provisions the tuner and can orphan Jellyfin timers and recordings** made against
  it. Re-check your scheduled recordings after changing coax's Base URL.
- **Switching live TV off is a pause.** The tuners and guides stay in Jellyfin; coax just stops syncing them.
  *Sync live now* (on the Jellyfin card) pushes pending changes at once.
- **Removing a lineup deletes only what coax made.** *Remove* on the lineup card deletes that lineup's tuner
  and guide from Jellyfin and nothing else. Deleting the lineup itself queues the same removal (it runs on
  the next sync pass while live TV is on; while live TV is off it waits).

## Live TV in Emby

The same, in Emby: one-click *Add to Emby live TV* per lineup, one M3U tuner and one coax-XMLTV guide per
lineup, kept in step automatically, with the same overlap and shadowing warnings, the same Base URL caution,
and the same pause-on-switch-off and Remove-only-what-coax-made rules as [Live TV in Jellyfin](#live-tv-in-jellyfin).
It uses the same Emby URL and API key as on demand.

One Emby fact to know once: coax provisions the tuner and guide with the API key, but Emby only honors
timers and recordings with Emby Premiere (single timers are cancelled and series timers are not created
without it); scheduling stays in Emby's dashboard — coax does not write timers.

## Live TV in Kodi

The Kodi add-on `pvr.coax`, a separate project, gives Kodi coax's channels, channel groups and guide. It uses the same
[client API](#client-apps) as coax's own apps. One add-on instance is one coax lineup, with the same channel numbers
and groups as the lineup's M3U. Keep the add-on up to date.

**Setting it up.** In the add-on's settings, *Server URL* is coax's address and *Lineup ID* one of the IDs in the Kodi
card of Settings > Outputs. With an empty Server URL the add-on finds coax by itself on your home network when
[discovery](#run-it-without-a-vpn) is set up, and with an empty Lineup ID it takes the first lineup that is switched
on. The Base URL in coax's Settings must be set.

**Signing in.** At home the add-on needs no account while *Require sign-in at home* is off. With that switch on, and
away from home through the Cloudflare Tunnel, it signs in with an account's name and password, and a *Viewer* account
is enough (it lists the channels that account may watch). Type the Server URL yourself then: the add-on never sends a password to an address it found by itself. Kodi
is then one of the devices in Settings > Access, where you can sign it out.

**How channels play.** Kodi plays channels as coax's own apps do, see [Client apps](#client-apps). A channel that has
only Widevine needs a Widevine CDM on the device: Kodi has one on Android, and other devices need it installed.

Kodi can also read a lineup's playlist and guide with its *IPTV Simple Client*, without the add-on: use the addresses
in *For other players* in Settings > Outputs.

## Users

The **Users** page (admins only) is for sharing coax with family and friends. Each person gets an account, and you
choose what they may watch. An account signs in to the web pages, coax's [client apps](#client-apps) and, with an
app password, IPTV apps.

**Adding someone.** Press *Add user* and give a name, a password and a [role](#remote-access). The first account is
an admin. For friends, *Viewer* is the usual choice. Away from home they reach coax through the Cloudflare Tunnel.

**Inviting someone.** Instead of making the account yourself, you can send a link and let the person pick their own
name and password. Press *Invite* on the Users page and fill in a name for them (they can change it), their email
address (optional), a role, and what they may watch, chosen as below. An admin account has to exist first, and the
[Base URL](#settings-reference) has to be set when no [Cloudflare Tunnel](#remote-access) is connected. Press
*Create*, then *Copy* the link, or *Share* it where the browser can. **coax shows the link only once.** A link makes
one account and ends after 7 days; up to 50 can be waiting.
*Waiting invites*, below the users, lists them with who made each one and when it ends; *Revoke* stops one. Blocking
or deleting the admin who made an invite, or lowering their role, ends it too.

The link uses the tunnel's address when the [Cloudflare Tunnel](#remote-access) is connected, and the Base URL
otherwise. **Without a tunnel the link only works on your home network**, and the dialog says so. The address is fixed
when the invite is made: with the free tunnel it changes at every restart, so links already sent stop working.

**What the invited person does.** They open the link, choose a user name and a password of at least 8 characters, and
press *Accept*. That makes the account, signs the browser in and opens the welcome page.

**The welcome page** shows the server address to type into an app, and the ways to watch:

- **iPhone, iPad, Apple TV:** the app, installed through TestFlight. Enter the server address and sign in with the
  name and password, or use the code sign-in.
- **IPTV apps** (TiviMate and the like): an Xtream Codes login with the server address, the user name and an app
  password, which *Make an app password* creates and shows once. A new one replaces the old one. Admins can also
  make and revoke it on the Users page.
- **A TV or app that shows a code:** type that code on the welcome page to sign it in to the account.

To come back to it later, open `/welcome.html` at coax's address. Away from home, or with *Require sign-in at home* on,
it asks you to sign in first. At home without that switch it only works in a browser that is still signed in, such as
the one that accepted the invite.

**What they may watch.** Under *Access*, leave *All lineups* checked, or check only the lineups to share. *Cut
channels* takes single channels away from that person. *Add channels* gives single channels from lineups you did not
check. On their main profile, managers and admins see every channel, except ones cut from that profile; these choices
apply to their other profiles. A game channel comes with the lineup that carries it. Someone with a
limit does not get the source-only channels of event groups, and on the Guide page does not get the search over your
providers' streams or your Channels DVR channels.

A change counts from the next request. A stream that is playing may go on until the app asks coax for something
again. These limits apply to [recordings](#recordings-of-protected-channels) too: someone does not see another user's
recording of a channel they may not watch. The recordings they made themselves stay theirs to play.

**The default user** stands for people at home who do not sign in: an app that picks a profile without signing in, a
TV linked at home without a sign-in, and an IPTV app at home with a login that is not an app password. You can rename
it and set its role, lineups and profiles, but it has no password and cannot be blocked or deleted. On a fresh setup
it is an Admin. All unsigned home devices share its 50-device limit. Adding another device signs out the least recently used one. Lower it to Viewer if devices at home should only watch. Changing its role keeps its devices
signed in. A lower role holds from their next request. Raising the role also raises the limit for apps
that picked a profile directly at home with this version. Linked TVs keep their chosen limits. Older apps
may need to sign out and pick a profile again because their saved tokens do not distinguish the two cases.
Browsers at home without a sign-in, Channels DVR and player addresses do not go by the default user: they stay open.
A home device already on an account belongs to the account it first picked: one that had since switched to another
account is on the first one, with the lower of the two accounts' rights. Check each user's devices.

**Profiles** are for a *Who's watching* screen inside one account, and an app shows only that account's profiles.
Every account has a main profile with the account's role, and up to 10 profiles in all. A profile you add can
only have less: at most Recorder
(or Viewer), and fewer channels through its own *Cut channels*. A profile does not list, play or delete
recordings of the channels cut from it. Admins manage everyone's profiles on the Users page;
a user manages their own from an app, on a device that has the main profile open with the account's full rights.
Removing a profile signs its devices out.

**PINs.** A profile can have a PIN of 4 to 8 digits, at least 6 when it is a Manager or an Admin. A device needs it
to switch to that profile. **Set one on the main profile** if another profile is meant to limit someone: without it,
anyone on that account can switch to the main profile and leave the limit behind. A device opened with a PIN has all
the rights of that profile, even if it was linked or signed in with fewer, until it switches profile or the PIN is
changed or removed. A TV linked from such a device with a lower role picked is held to that role. Without a PIN,
switching never gives a device a higher role than it was linked or signed in with. It can give more channels: a
profile's channel limits hold only if every other profile that can play a channel it cannot, the main one included,
has a PIN. A PIN
never signs in to coax. After 10 wrong PINs an address waits 15 minutes; so do every device of the account they came
from, and every device that wants that profile.

**Devices.** Open a user to see their devices, with the profile open on each and when it was last used. *Rename* it
or *Sign out*; something it is playing may go on until it is stopped. Changing a user's password or role, or deleting
the user, signs out all of their devices and browsers. A device not used for 180 days has to sign in again, and so does
a user's device used longest ago once that user has more than 50.

**Block.** The *Blocked* switch signs a user out everywhere and stops them signing in, and their app password stops
working away from home. (At home, IPTV apps accept any login, so theirs is treated as the default user's.) Nothing is
deleted. After you unblock them, each device signs in again.

**At home, anyone can still play any channel without signing in.** These limits are enforced away from home and for
every play by an app or device signed in as a user; a browser sign-in is ignored at home while *Require sign-in at home*
is off. At home without a sign-in, anyone can also use the web pages as an admin, and a PIN keeps honest people out and nobody else. Turn on *Require sign-in at home* (Settings > Access) to make
browsers, coax's apps and Kodi sign in there too. Stream addresses, playlists, guides and HDHomeRun at home stay
open even then, and IPTV apps at home stay open without a login: they get the channels of the default user, or of the
user whose app password they use.
The playlist and guide addresses of your lineups also list every channel name, whoever reads
them.

**Backups and restore.** Backups include the accounts: names, roles, what each may watch and profiles, with
passwords and PINs as hashes only, and not who is signed in. Waiting invites are not included. Restoring onto a coax with no accounts brings the
backup's accounts, which is what rebuilding a server needs. A coax with at least one account keeps its own, so a
restore there never brings back a deleted user or undoes a block. If you delete every account and then restore, they
come back, and restoring the copy coax saved just before does not remove them again.

## Client apps

coax has an API for its own apps on phones, TVs and computers: `/client/v1`. coax does not come with an app. An app signs in with it, lists your
lineups, channels and guide, plays live channels and makes
[recordings of protected channels](#recordings-of-protected-channels). On demand is not part of it. The API is written
down in [docs/client-api/openapi.yaml](docs/client-api/openapi.yaml) for anyone building an app. The
[Kodi add-on](#live-tv-in-kodi) uses it too. Channels DVR, Plex, Jellyfin, Emby and IPTV apps do not, and nothing about
them depends on it.

**Finding coax.** An app on your home network can find coax by itself when
[discovery](#run-it-without-a-vpn) is set up. Otherwise type coax's address, or away from home the Cloudflare Tunnel's
address.

**Signing in.** Each device signs in once and then has a key of its own, never your password. An app can sign in with
an account's name and password. What it may do is the account's role (see [Remote access](#remote-access)), and what
it may watch is set on the [Users](#users) page.

**Linking a TV.** Instead of typing a password with a remote, the TV shows a 6-character code. On a phone or computer
open *Settings > Access > Link a TV* (or `/link.html` on coax's address), type the code and choose what the TV may do.
Signed in, the TV joins your account, with at most your own role. **At home without a sign-in the TV always joins the
default user**, and the page asks for that user's PIN when its main profile has one. To put a TV on someone's account,
sign in on the TV with their name and password, open the link page through the Cloudflare Tunnel and sign in there as
them, or turn on *Require sign-in at home*. On a computer the page also shows a QR code that opens it on your phone,
with the code typed so far; an app can show one that does the same. The code is only filled in: check that it is the
one on the TV, then press *Link this TV*. The TV starts a few seconds later. A code works once and for 10 minutes.

**Profiles.** A device shows the profiles of its own account and switches between them, with the PIN where a profile
has one. See [Users](#users).

At home, while *Require sign-in at home* is off, an app needs no password at all: it picks one of the default user's
profiles, with its PIN if it has one, and can do at most what the default user may. Anyone on your home network can
change everything in coax from a browser then, PINs included.

**Devices.** The Users page lists each user's devices, and Settings > Access > Devices lists them all. *Sign out* or
*Revoke* ends one; something it is playing may go on until it is stopped.

**How channels play.** A channel plays through coax like a Channels DVR tune, on one of your provider lines, with the
reserve and recovery. It goes out as MPEG-TS, or as HLS when a lineup serves it that way (see
[HLS or MPEG-TS](#hls-or-mpeg-ts)); an app that only plays HLS cannot play the others. The Base URL in Settings must be
set.

An encrypted FastChannels stream can also play straight from its source, when FastChannels has everything the player
needs: Widevine, or FairPlay with its certificate. For each of the two an app is offered the first of the channel's streams
that has it, so a backup can bring the one the main stream lacks. A source with both is offered
both ways when FastChannels redirects to both manifests; one that FastChannels serves itself is not offered. coax passes the certificate
and the keys between FastChannels and the app, so this works away from home without reaching FastChannels, and the
video goes from the source to the player. An app gets these in the order of the
channel's streams, the main stream first: each at the place of the first stream that has it, and coax's own clear stream
at the place of the first one coax can play. When a DRM bridge plays that same stream, the encrypted one comes before
the bridge's clear one: a player that supports the encryption uses no bridge tune, and any other player gets the clear stream.

Some sources refuse a player because of where it is. A FairPlay or Widevine channel therefore has a second
way to play, if Settings > VPN and WARP is on and has a WARP endpoint: the same encrypted stream, with coax reading its playlists and video through WARP
and sending them on. It is tried when the direct one fails, or first for a viewer coax knows to be in another country than the
WARP endpoint. That is decided when the app loads its channel list, so after a trip the old order can stay until the next load. A
viewer on Tailscale counts as at home: the direct one is first. The country is Cloudflare's for a viewer through the tunnel;
another address is looked up at ipinfo.io or ip-api.com, as for the Status page. coax's own stream keeps its place in the order above. The
stream through WARP uses your upload at home and keeps to the quality limits in Settings. FastChannels itself and the keys stay on the
direct route. WARP usually leaves from your own region, so it does not make a source think you are in another country.

A play straight from the source uses no provider line and has no reserve or failover. The Status
page shows it as *direct (DRM)*.

**What an app reports.** While something plays, coax's apps tell your coax server every 30 seconds, and at each change, what
it is, how far it is, and how well it plays: picture size, bitrate, buffer, measured speed, stalls, dropped frames and errors.
The names are those of CMCD, the industry's standard for player figures. The Status page shows it with the account and the
device, for encrypted and other channels alike and for recordings. A play leaves the page when the app says it is over, or
after 90 seconds without a report. The figures go only to your coax server, are kept only while the play is on, and never
make coax switch a stream. A figure the player does not know is left out. An app that does not report yet shows a play
straight from the source until 2 minutes after its last key.

## GPU transcoding

**Turn transcoding on.** It is off by default only so coax works on any machine out of the box. Unless coax
runs on very weak hardware, set a preset on the *Settings* page. With a GPU the extra load is small (see
[How the GPU is used](#how-the-gpu-is-used)).

Transcoding is what makes coax fully stable, because it is the only way coax can:

- **Keep one format for every feed,** so it can fail over to a backup on its own. A backup with a different
  frame rate, resolution or audio format does not make Channels DVR (Apple TV in particular) freeze, drop
  frames or drift the audio.
- **Keep one audio format,** whatever the provider does with its audio (see *Audio* under [Presets](#presets)).
- **Refill the reserve on its own** after a long outage (see [Refilling the reserve](#refilling-the-reserve-3-slower)).

Without it, coax never fails over automatically, except from an antenna channel, which is always converted (see [Offline placeholders and failover](#offline-placeholders-and-failover)),
and a drained reserve only comes back on a retune (on MPEG-TS, also through a fresh connection's burst when the
provider drifts behind).

The costs are GPU time (or CPU time without a GPU), a little picture quality, and a few seconds more delay
behind live.

**Transcode on input** is a switch on a provider's card: that provider's streams play through the transcoder
(`1080p60`) with the global setting off, so they keep failover and one output format. It does nothing while the
global setting is on, and antenna tuners do not have it, because they are always converted.

**Unusual formats** are converted even with the setting off, because many players cannot decode them: DTS or LATM sound with
no ordinary track beside it, and VC-1, VVC or VP9 video. coax reads the format before it sends anything, so the player gets
one format from the start (`1080p60`). H.264, HEVC and ordinary sound pass
through untouched. AV1 video is not converted, because that is too much work: with the setting off, coax goes to the
channel's backup, or shows *AV1 video is not supported* when there is none.
Lineups served as HLS are not converted either, and the browser player converts for itself.

coax uses the first encoder that works: Intel or AMD graphics through VAAPI, then NVIDIA NVENC, then the CPU.
The image build fails if its `ffmpeg` lacks `h264_vaapi` or `h264_nvenc`, so both are always present.

### Presets

Pick one on the *Settings* page, under *Transcode*. Every channel leaves coax in that format.

| Preset | Output | Video bitrate |
| --- | --- | --- |
| `off` | passed through untouched (default) | as the provider sends it |
| `1080p60` | 1080p, 59.94 fps | 6 Mbps |
| `1080p30` | 1080p, 29.97 fps | 4.5 Mbps |
| `720p60` | 720p, 59.94 fps | 4.5 Mbps |
| `720p30` | 720p, 29.97 fps | 3 Mbps |
| `1080p50`, `1080p25`, `720p50`, `720p25` | the same for 50 Hz countries | |

- **Which frame rate?** The highest one your channels use. 60 suits sports, news and most US broadcast
  channels; a 30 fps channel just shows each frame twice. 30 is fine for mostly movies and entertainment and
  is easier on weak hardware, but 60 fps sports will look choppier. In 50 Hz countries (Europe, the UK,
  Australia and others) use 50 or 25, since 60 or 30 there makes motion judder.
- **Which size?** 1080p with a GPU, 720p on weak hardware or when encoding on the CPU. The bitrates match what
  IPTV providers typically send.
- **Audio.** Two settings under Transcode decide what Channels DVR gets, the same for every channel and every
  second:
  - **Always send Dolby Digital 5.1 (640 kbps)**, for providers with Dolby audio: every channel goes out as Dolby
    Digital 5.1 at 640 kbps, the most Dolby Digital allows, so your receiver never switches formats. Stereo
    channels and stereo ads are upmixed to 5.1 (dialog to the center, ambience to the surrounds), the way your
    receiver's own upmixer (Neural:X, Dolby Surround) would: it never sees stereo, so it cannot do it itself.
    The upmix adds no LFE channel, so upmixed ads do not drive the subwoofer hot; your receiver's bass
    management still sends the low bass to it. Off (the default): AAC stereo at 192 kbps.
  - **Audio language**: when a channel carries that language, coax plays it; otherwise the provider's main
    track. The list has every ISO 639-2 language, the most spoken first.

  Both apply to channels tuned after you save. coax picks the channel's track (your language, else the
  provider's main one; never an audio-description track when there is another) and keeps it through stereo
  ads. It reads each track's codec from the audio itself, not only from what the provider's stream table
  says, since providers mislabel tracks. Dolby audio is decoded at the provider's own levels, without the
  dynamic range compression ffmpeg would otherwise apply, so the volume does not ride up and down.

  Whatever the provider does with its audio, the encoder does not restart and the sound does not drop: a switch
  between 5.1 and stereo for ads, a different codec for an ad (Dolby to AAC and back), the audio moving to
  another track, a track that stops, a backup with other audio. coax cuts the provider's audio into frames and
  gives ffmpeg one input per exact format, each fed silence when it is not playing, so the decoder and its
  filters never see a change. Every stream gets the common ones (Dolby Digital 2.0 and 5.1, Dolby Digital Plus
  2.0 and 5.1, AAC stereo at 48 and 44.1 kHz, HE-AAC), plus any other format it shows when you tune (MPEG
  audio, DTS, AAC 5.1 and others). A rare format that first appears mid-stream is decoded by a small helper
  ffmpeg and plays through a PCM input, also without a restart. Providers that send fMP4 instead of MPEG-TS get
  the provider's audio converted directly. If audio stops reaching the encoder for a few seconds while the
  provider is still sending it, coax restarts the encoder at the next keyframe on the best track. Audio is
  re-encoded rather than copied, so the 3% refill and the timing correction keep working. Passthrough sends
  the provider's audio untouched.

  This costs a little CPU: the extra audio inputs are decoded all the time, even while silent, and the upmix
  runs continuously. Measured: about 1.5 to 2% of one core per transcoded channel on a modern CPU. Very
  low-power hardware will feel it more.
- Interlaced sources are deinterlaced.

### Quality limits

*Settings > Transcode > Quality limits for coax's apps* sets the most a live stream may use: a picture height
(1080p, 720p or 480p) or a bitrate (12 down to 1 Mbps). There is one choice for Home and one for Away.

- **A bitrate is everything the stream uses,** sound included, averaged over any 10 seconds. A height is only a
  ceiling: a smaller picture is never enlarged.
- **Home** applies only to devices signed in to coax's apps. Channels DVR and everything else at home are never
  limited. **Away** applies to every live stream an app plays outside your home network, IPTV apps with an app password
  included. A device connected through Tailscale counts as at home.
- **A device can choose less** in its app, never more than the limit set here.
- **It adapts.** When a viewer's connection cannot keep up, coax goes down a step (smaller picture, lower bitrate,
  below 3 Mbps half the frame rate) and comes back up a step after each calm minute. A step the connection could not hold is
  tried again later, after 10 minutes at most.
  The change happens in the running stream, without a new connection to the provider. Pausing does not lower the quality.
- **A limit is of one viewer, never of the stream.** coax takes the stream from the provider once, at full quality, and
  encodes it again for the viewer who has the limit. Everyone else on the same stream keeps full quality.
- **A change you save reaches the streams playing now.** Nobody else notices. A viewer who had no
  limit sees the last few seconds again; only when their sound or picture has to change format does the app have to connect
  again.
- **Every limited viewer costs one encode,** even with Transcode off, and on top of the stream's own encode with Transcode
  on. The sound keeps one format for the whole stream: Dolby Digital 5.1 when that setting is on and the limit is
  at least 3 Mbps or 720p, else AAC stereo.
- **Closed captions stay.** The captions carried in the picture (CEA-608 and 708) are in the limited version too. A separate
  subtitle track of the provider's (DVB subtitles, for one) is not, as with any transcoded channel.
- **Not limited:** on demand titles, *Watch* in the browser (at home and away, also when you open it in VLC), and channels a
  device plays straight from the source because they are encrypted.
- A limited device gets live channels as MPEG-TS, never as HLS: coax serves HLS as the provider's own video, which nothing
  can hold to a limit. With an Away limit, the playlist of a lineup set to direct HLS therefore does not play outside your home.

### How the GPU is used

With a GPU, the whole transcode stays on it: decoding, deinterlacing, frame rate, scaling and encoding.

- **Intel or AMD (VAAPI):** `-hwaccel vaapi` decoding, `deinterlace_vaapi`, `scale_vaapi`, and `h264_vaapi`.
- **NVIDIA:** CUDA decoding, `bwdif_cuda`, `scale_cuda`, and `h264_nvenc`.
- **CPU:** `libx264` (`veryfast`). Encoding 1080p60 on the CPU takes most of a modern core per stream, and
  small machines cannot keep up; use a 720p preset there.

If GPU decoding fails on a stream (some codecs or profiles), coax decodes that stream on the CPU and keeps
encoding on the GPU, and logs `transcode: GPU decoding failed on this stream, decoding on the CPU instead
(encoding stays on the GPU)`. The image uses Jellyfin's ffmpeg build, which has the full set of VAAPI and
CUDA filters.

### Refilling the reserve (3% slower)

> [!IMPORTANT]
> **With transcoding on, playback runs 3% slower for a while after a provider problem.** If the reserve stays
> below half for 75 seconds on HLS or 60 seconds on MPEG-TS (about 30 s and 10 s; not in the first 90 seconds
> after tuning or switching feeds, and at least a minute after the last change), video and audio play 3%
> slower together, with the audio pitch unchanged, until the reserve is back to three quarters (about 45 s on
> HLS, 16 s on MPEG-TS). The rest of the time video plays at its real speed.

- **Two clean switches per refill.** The encoder is restarted once when the slowdown starts and once when it
  ends, with the speed set from the first frame. Nothing is changed in a running encoder, so audio and video
  cannot drift apart. Each restart begins at the next picture a decoder can start from, keeps the output
  timeline continuous and corrects for where the audio sits in the stream, so the picture does not pause.
- **Works without provider keyframes.** Many providers do not mark keyframes, or start HLS segments in the
  middle of a group of pictures. coax does not rely on either: it finds start points by reading the video
  itself (H.264 and HEVC), and on HLS it works out where the restarted encoder begins from the timestamps it
  has already fed in. If no start point turns up within 10 seconds, it restarts anyway rather than wait.
- **Refill rate:** about 1.8 s of reserve per minute, so a refill takes about 8 to 17 minutes on HLS (up to
  about 26 minutes from empty) and 3 to 5 minutes on MPEG-TS.
- **What you might see:** while it runs, a 60 fps source repeats one frame about twice a second. On a smooth,
  fast camera pan that can show as a tiny hitch.
- **Transcoding only:** without transcoding the audio is copied as is, and slowing it would mean stretching its
  timestamps, which causes crackle or drift.

<details>
<summary><b>Why 3%</b></summary>

The rate is a trade-off between refilling quickly and staying below what people can notice.

- **Motion.** In lab experiments, people comparing two moving patterns side by side can just tell speeds apart
  when they differ by roughly 5 to 10% (McKee, 1981; De Bruyn and Orban, 1988). That is the best case: ideal
  conditions and direct comparison. Judging one speed on its own, as a TV viewer does, is harder. 3% sits below
  the best-case threshold.
- **Speech.** Listeners notice a change in speaking tempo at about 5%, and slowdowns are harder to notice than
  speedups (Quene, 2007). Pitch is corrected, so voices do not drop in pitch.
- **Broadcast precedent.** For decades, 50 Hz countries played 24 fps films at 25 fps, which is 4.2% faster, to
  hundreds of millions of viewers. The faster motion went largely unnoticed; the raised pitch was what people
  noticed, and pitch-corrected versions drew few complaints. Broadcast profanity-delay units such as Eventide's
  BD600 rebuild their delay the same way, at a rate their maker describes as subtle and transparent.
- **Where it can show.** Music is less forgiving: tempo changes of around 3% can be noticed, and trained
  musicians notice smaller changes than other listeners. A second screen showing the same channel in real time
  drifts away by about 1.8 s a minute. And someone who knows the slowdown is on and is watching for it may
  believe they see it; the fair test is a blind comparison.

3% stays under the motion and speech thresholds and under both broadcast precedents, and it refills quickly
enough that a refill is usually over in under 20 minutes. The figures come from the cited studies and are
approximate.

</details>

The log shows `playing 3 percent slower, pitch unchanged` when a refill starts and `back to real speed` when it
ends, and the Status page shows the same.

**Which encoder is in use.** When a transcoding stream starts, the log (Status page, or
`docker logs coax`) shows one of:

```
transcoding with Intel/AMD graphics (VAAPI)
transcoding with NVIDIA graphics (NVENC)
transcoding with the CPU (no hardware encoder found)
```

coax looks for a GPU when it starts. If it finds one, it checks it again every 15 minutes, when a stream starts, and uses
the CPU while the GPU is gone. For up to 15 minutes after a GPU disappears, transcoded channels may fail to start; a
stream already playing on the CPU stays there until the next tune. If coax finds no GPU, it does not look again until
it restarts, so restart coax after adding one.

### Intel

The image includes `intel-media-va-driver-non-free` (Broadwell and newer) and `i965-va-driver` (older
chips). Set `GPU_DEVICE=/dev/dri` in `.env`:

| Variable | Default | Intel or AMD | NVIDIA |
| --- | --- | --- | --- |
| `GPU_DEVICE` | `/dev/null` | `/dev/dri` | leave at the default |
| `DOCKER_RUNTIME` | `runc` | leave at the default | `nvidia` |
| `NVIDIA_VISIBLE_DEVICES` | `all` | leave at the default | `all`, or one GPU's UUID |
| `NVIDIA_DRIVER_CAPABILITIES` | `compute,video,utility` | leave at the default | leave at the default |

coax runs as uid 1000 and adds the group that owns `/dev/dri/renderD128` by itself at start. Check the GPU
from inside the container:

```sh
docker exec coax vainfo --display drm --device /dev/dri/renderD128
```

### AMD

Same as Intel: `GPU_DEVICE=/dev/dri`. The image includes `mesa-va-drivers` (radeonsi). `vainfo` should list
`VAProfileH264*` entries with `VAEntrypointEncSlice`.

### NVIDIA

Install the NVIDIA driver and the
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
on the host, then set `DOCKER_RUNTIME=nvidia` in `.env`. `NVIDIA_VISIBLE_DEVICES` and
`NVIDIA_DRIVER_CAPABILITIES` already default to every GPU and the capabilities NVENC needs. Check with
`docker exec coax nvidia-smi`.

### Unraid

- **Intel or AMD:** the iGPU driver must be loaded on the host (Intel GPU TOP plugin, or `modprobe i915` /
  `amdgpu` in the go file). In the container template add a *Device* with value `/dev/dri`. If transcoding
  still uses the CPU, add `--group-add=<GID>` to *Extra Parameters*, using the GID from
  `stat -c %g /dev/dri/renderD128` in the Unraid terminal. (Compose Manager users: just use the compose
  file and `.env` above.)
- **NVIDIA:** install the *Nvidia Driver* plugin, then in the template add `--runtime=nvidia` to *Extra
  Parameters*. The image's `NVIDIA_VISIBLE_DEVICES=all` exposes every GPU; to pick one, add the variable
  `NVIDIA_VISIBLE_DEVICES` with the GPU UUID shown in the plugin.
- Map `/data` to a folder under `/mnt/user/appdata/coax`. Ownership is fixed automatically on start.

## Remote access

coax decides who has to sign in by the address a request comes from. Requests from your home network (the
private ranges 10.x, 172.16-31.x, 192.168.x, link-local and IPv6 local addresses) and from Tailscale
(100.64.0.0/10) do not sign in and can do everything, unless you turn on *Require sign-in at home* (below).
Everything else signs in with a user name and password. No header a client sends can make a request count as local.
Another web page cannot show coax inside a frame, so a dashboard can link to coax but not embed it.
A request also has to ask for coax by a home name to count as local: its IP address, a name without a dot
(`http://tower:7780`), a name ending in `.local`, `.lan`, `.home`, `.internal`, `.home.arpa`, `.localdomain` or
`.ts.net`, or the name in the Base URL. Under any other name coax asks for a sign-in, at home too. Without this, a web
page on another site could point a name of its own at coax's address and act as you through your browser.
If your usual custom name starts asking for a login after an upgrade, open coax by its LAN IP address.
Set the Base URL in Settings to your usual name if every player and the DVR can reach it there.

**Accounts.** On the [Users](#users) page, add an account, or send an invite, for each person who will use coax from
outside or in one of its [client apps](#client-apps). The first account is an admin, and an admin stays as long as there are other
accounts. Until there is an account, nobody can get in from outside. The last account of all can be deleted with the
tunnel off, and coax then works as before the first one. Changing an account's password or role, blocking it or deleting it
signs that person out everywhere, their devices included. A new account never takes over what an earlier one of its
name had signed in. Accounts are kept in `users.json`, apart from your settings; backups include it (see
[Users](#users) for what a restore does with it).
A sign-in lasts 30 days from the last visit. After 10 wrong passwords from one address, that address waits 15
minutes. For IPv6 the whole /64 network counts as one address, so devices sharing it wait together.

**Roles.** What an account can do is its role:

| Role | What it can do |
| --- | --- |
| Viewer | The Guide and Watch, and see and play [recordings of protected channels](#recordings-of-protected-channels) in coax's own apps |
| Recorder | What a Viewer can, and start recordings of protected channels in coax's own apps, and stop or delete their own |
| Manager | Every page and most settings: channels, lineups, matching, guide sources, provider groups. Not deleting these, adding a provider or changing its address, changing the Base URL, the port or the Channels DVR address, seeing or changing provider logins, downloading, deleting or restoring backups, connecting Plex, Jellyfin or Emby, stopping recordings or doing maintenance in Channels DVR, downloading the log, Settings > VPN, Settings > Access, the Users page or the audit |
| Admin | Everything |

**Require sign-in at home.** Turn it on in Settings > Access when not everyone on your home network should be able to
change coax. Browsers, coax's own apps and the Kodi add-on then sign in at home and over Tailscale too, so be sure you
know an admin's password first. Channels DVR, Plex, Jellyfin, Emby, HDHomeRun apps, IPTV apps at home and every playlist, guide
and stream address keep working without an account. *Open in VLC* does not: VLC cannot sign in. Restoring a backup
leaves the switch as it is.

**Devices at home without a sign-in.** While sign-in at home is off, a client app picks a profile without signing
in, and that device keeps working away from home. A device added this way can do at most what the
[default user](#users) may, and the same goes for a TV linked on the *Link a TV* page without a sign-in. A home device
already on an account belongs to the account it first picked: one that had since switched to another account is on the
first one, with the lower of the two accounts' rights. Check each user's devices. The default user's role does not
limit browsers at home.

**App passwords.** An account can also have an app password (*App password* on the Users page, or *Make an app password* on the [welcome page](#users)), for IPTV apps away
from home through the tunnel (see [IPTV apps](#settings-reference)). It only plays channels and reads the guide; it never
signs in to coax. Changing the account's password keeps the app password, so the account's TV apps keep working;
Revoke or Make a new one stops it. Wrong app passwords have their own 10-in-15-minutes limit, so an app still
retrying an old one never locks the web sign-in. If you change a password because it leaked, revoke the app
password too. With the free tunnel the address changes every time it restarts, so apps need it typed again; an
account tunnel keeps its address.

**Cloudflare Tunnel.** coax runs a Cloudflare Tunnel itself, so it can be reached from anywhere without opening a
port on your router and without another container. Turn it on in Settings > Access > Tunnel (it needs at least
one account first):

- **Free.** No Cloudflare account. coax gets a random `https://<words>.trycloudflare.com` address and shows it on
  the card. The address changes every time coax or the tunnel restarts, and Cloudflare offers it for testing, with
  no uptime promise.
- **Your Cloudflare account.** A fixed address on your own domain. Create an API token in the Cloudflare
  dashboard (My Profile > API Tokens) with *Account > Cloudflare Tunnel > Edit*, *Zone > Zone > Read* and *Zone > DNS > Edit*
  for the domain, paste it, type the hostname (for example `coax.example.com`) and press **Test**, which checks the token
  and the hostname without changing anything. **Connect** creates a tunnel named `coax-<hostname>` (or reuses it),
  points it at coax and adds the DNS record. coax never changes a DNS record it did not create (its own record is
  pointed at the new tunnel if the tunnel was replaced); without DNS
  permission it shows the record to add by hand. A restore from a backup never changes the tunnel settings.

The token and the tunnel's own secret are kept in the config, masked in the UI and in logs. The tunnel reaches
coax on port 7781 inside the container, which listens on 127.0.0.1 only: every request on it signs in (an IPTV
app's Xtream Codes requests with an app password instead), wherever it comes from, and coax reads the visitor's address from the `CF-Connecting-IP` header there, and only there, for the
Status page and the audit. With the Gluetun compose file the tunnel's connection goes through the VPN, so remote
access is down while the VPN is.

**What works from outside.** The web UI and Watch in the browser, once signed in, as far as the account's role goes,
IPTV apps with an app password, and coax's own [client apps](#client-apps). Channels DVR, the playlist and guide
addresses, stream addresses in other players, *Open in VLC* and on demand files are fetched by apps that cannot sign
in, so they work on your LAN and over Tailscale only.

**Watching through Cloudflare.** Cloudflare's terms let it limit or switch off a site that serves mostly video
through its network without one of its paid video products. Watch through the tunnel is at your own risk; over
Tailscale the video never touches Cloudflare.

**Audit.** Logs > Audit lists every sign-in, failed sign-in (a wrong PIN too), sign-out, change (anything that saves,
switches or deletes, with the address that was used and its result), accepted invite, wrong or ended invite link, wrong
emailed invite code, Watch play and IPTV app play from
outside, and every device that is linked, added or revoked, with the user and where they came from. What coax's own apps play is not listed.
Sign-ins turned away by the 10-wrong-passwords limit are not listed one by one.
Requests from your network without a sign-in show as `local`, with the device's name when it has one. Request contents (which can
hold provider passwords) are never written. The log is `audit.jsonl` in the data folder; past 5 MB it starts over
and keeps the previous file as `audit.jsonl.1`.

**Do not port-forward 7780 or 7782.** Docker usually keeps a visitor's public address, which coax would make sign in, but
some setups show Docker's own private address instead, and then the whole internet would look like your home
network. Use the tunnel or Tailscale.

**Do not put a reverse proxy in front of 7780** (nginx, Caddy, Traefik, Nginx Proxy Manager) unless you turn on
*Require sign-in at home* first. coax sees the proxy's address, which is on your home network, so everyone the proxy
lets through counts as at home and can do everything. A proxy that sends `X-Forwarded-For` or `X-Real-IP` is treated
as outside and has to sign in; many send neither unless told to. The tunnel needs no proxy.

### https at home

Browsers allow a page to do some things only at an `https` address, such as playing protected video. coax can have one
for your home network, with a real certificate, so no browser warns about it. Your video stays at home: it goes
straight from coax to your device, never through Cloudflare. The plain `http` address keeps working exactly as before,
for Channels DVR and everything else.

**What you need.** Your own domain at Cloudflare, connected under Settings > Access > Tunnel (*Your Cloudflare
account*), whose API token coax uses here too. The Base URL under Settings > General has to hold coax's address on your
network, best as an IP address like `http://192.168.1.50:7780`: coax cannot see that address from inside its container.
And port 7782 has to be published, as the compose files here do. If yours is older, add the line (see
[Updating](#updating)).

**Turn it on** in Settings > Access > *Secure address at home*. coax suggests a name beside the tunnel's, like
`coax-home.example.com`. It adds a DNS record that points the name at coax's home address, gets a certificate from
[Let's Encrypt](https://letsencrypt.org) and answers at `https://coax-home.example.com:7782`. It renews the certificate
itself, long before it ends and without interrupting anybody who is watching. The tunnel can be switched off
afterwards; the API token has to stay.

**What becomes public.** Anyone can look the name up in DNS and see coax's address on your home network, like
`192.168.1.50`. The name also appears in the public logs that list every certificate. Neither lets anybody reach coax
from outside your home. Turning it off removes the DNS record; the certificate logs are permanent.

**Who gets in** is decided exactly as at the `http` address: free at home, unless you turned on *Require sign-in at
home*.

**When it does not work**, the card says why:

- *The API token needs Zone > DNS > Edit*: give the token that permission in the Cloudflare dashboard.
- *The name already has a record*: coax never changes a DNS record it did not make. Pick another name, or delete the
  record in Cloudflare yourself.
- *coax may not remove the DNS record*: the API token was replaced or taken out before the old name was switched off.
  Delete that record in Cloudflare yourself.
- *Cloudflare or Let's Encrypt cannot be reached*: coax tries again by itself, first after an hour, then less often. A
  certificate you already have keeps working meanwhile. *Try again* on the card tries at once.
- *This browser cannot open it*: either port 7782 is not published, or your router blocks public names that lead to home
  addresses, which many do as "DNS rebind protection". Allow the name in the router's settings, or use another DNS
  server on that device. The name also needs your internet connection to be looked up.

coax keeps a copy of channel logos so its own apps and web interface can load them away from home.
If a channel has no logo, coax uses its Gracenote station’s logo when available. In coax’s apps, a rewind
mark in the top right means coax has seen a stream from that source with rewind support.
If coax cannot copy a logo, the original `http` address may still be blocked on an `https` page.

## Updating

coax is built to need as few updates as possible: it is meant to be set up once and left alone, so new
releases are rare on purpose. A long gap since the last release does not mean the project is abandoned. It
never updates itself; updating is a deliberate step:

1. Read the release notes in the first post of the [coax thread](https://community.getchannels.com/t/47483) on the Channels DVR forum.
2. Back up `./data` (it is small), or press *Back up now* in Settings.
3. On `TAG=latest`, just pull. If you froze a version, change `TAG` in `.env` to the new one.
4. Compare your saved `docker-compose.yml` (and `docker-compose.vpn.yml`) with the ones in this README and copy
   over any new lines. A feature can need one: [https at home](#https-at-home) needs the `7782:7782` port, and on the
   VPN setup `7782` in Gluetun's `FIREWALL_INPUT_PORTS`. HDHomeRun discovery needs the `65001:65001/udp` port, and on the
   VPN setup `65001` in Gluetun's `FIREWALL_INPUT_PORTS`. Your `.env` stays as it is.
5. `docker compose pull && docker compose up -d` (add `-f docker-compose.vpn.yml` for the VPN setup).
6. Check the version at the bottom of the sidebar in the web UI (above the page on a phone, or the first lines
   of `docker logs coax`).

Gluetun is deliberately not pinned: it is your VPN and firewall, so `docker compose pull` keeps its security
fixes current.

## Data folder

Everything coax keeps is in the one bind mount, `./data` on the host, `/data` in the container:

```
data/
  config.json            all settings, providers, lines, channels, lineups (mode 0600, has passwords)
  config.json.bak        the previous config.json, one rolling backup
  backups/               daily and manual backups (.tar.gz)
  notifications.json     the bell's list
  dvr-history.jsonl      a year of what Channels DVR played, for the DVR page
  suggestions.json       Auto-match suggestions waiting for Save or Discard
  ondemand-draft.json    On demand page changes waiting for Save or Dismiss
  automatch.json         the last finished Auto-match
  users.json             accounts, roles, what each may watch and profiles (mode 0600, passwords and PINs as hashes)
  invites.json           invite links waiting to be accepted (mode 0600, links as hashes only; not in backups)
  users.json.bak, devices.json.bak, sessions.json.bak
                         a copy of the account files, made before coax first rewrote them (mode 0600)
  users-migrating.json   which account became which user, kept so recordings found later get their owners
  sessions.json          who is signed in with a browser (mode 0600; not in backups)
  devices.json           devices signed in to coax's own apps (mode 0600, keys as hashes only; not in backups)
  server.json            this server's id, how coax's own apps know it, and a secret key (mode 0600; not in backups)
  audit.jsonl            sign-ins, devices, changes and plays (audit.jsonl.1 is the one before; not in backups)
  cache/
    logos/                    channel logos and copies with the rewind mark
    catalog-<provider>.json   last good catalog for each provider
    xmltv-<lineup>.xml        generated guide for each lineup
    xmltv-ids-<provider>.json XMLTV channel ids offered in the Guide picker
    guide-<source>.db         what the Guide page searches, one file for each guide (hundreds of megabytes
                              for a very large one); coax makes them again when they are gone
    gracenote-index-*.json    Gracenote stations for each Auto-match region
    feedhealth.json           Smart Standby history and blocks
    espn-teams-<league>.json  ESPN's team names and logos, for event channels; read again after a week
    espn-days.json            ESPN's scoreboards the last guide rebuild read, for event channels
    gracenote-teams.json      Gracenote team ids seen in Channels DVR's guide, for event channels
    vod-<provider>*.json      each provider's movie and series lists, group summary and episode lists
    vod-<provider>-titles.json, vod-state.json
                              video on demand titles and what coax created in Channels DVR
    history/<channel>.jsonl   each channel's 10-minute stream summaries
    hlsloop-jobs-<channel>.json, tsloop-jobs-<channel>.json
                              original length of recordings coax extended; dropped after 24 hours
```

To move coax to another machine, copy the folder. To start over, stop coax and delete `config.json`.
coax runs as uid 1000. At each start the container changes the owner of `/data` to 1000:1000 if anything in
it is owned by someone else. If you run the container with `user:` set, it skips that step, and you have to
make the folder writable yourself (`sudo chown -R 1000:1000 data`).

### Automatic cleanup

coax deletes files it does not need anymore so the data folder does not grow forever. The cleanup runs once when
coax starts and then every 24 hours. It only ever touches the files listed here, and only coax's own files:

| What | Where | Deleted when |
| --- | --- | --- |
| Engine state files (`hlsloop-*`, `tsloop-*`), one per tuned channel | `/tmp` inside the container | not written for 24 hours. A playing channel rewrites its file several times a second, so a live stream is never affected. |
| Half-written temporary files (`.tmp*`, `*.tmp`) | `cache/` | older than 24 hours |
| Recording jobs (`hlsloop-jobs-*`, `tsloop-jobs-*`) | `cache/` | older than 24 hours |
| Provider catalog and XMLTV id lists (`catalog-<id>.json`, `xmltv-ids-<id>.json`) | `cache/` | the provider or XMLTV source was deleted, and the file is older than 24 hours |
| Provider guides for the Guide page (`guide-xmltv-<id>.db`) | `cache/` | the provider or XMLTV source was deleted, and the file is older than 24 hours |
| Lineup guides (`xmltv-<lineup>.xml`) | `cache/` | the lineup was deleted, and the file is older than 24 hours |
| Channel health history (`history/<channel>.jsonl`) | `cache/history/` | the channel was deleted (after 24 hours), or the file was not written for 30 days |
| Gracenote region index (`gracenote-index-*.json`) | `cache/` | not updated for 30 days; it is rebuilt the next time it is needed |
| Recordings of protected channels | the recordings folder | only with a limit set in Settings > General > Recordings: older than *Delete after (days)*, or the oldest finished ones while all of them together are over *Keep at most (GB)*. Also checked after each recording. |
| Channel logos coax keeps a copy of (`logos/`) | `cache/` | nobody asked for it in 30 days. A logo that is asked for is fetched again every week, and kept as it is when that fails. |
| Stored segments of a channel in a lineup that hands Channels DVR HLS (`hlsseg/<channel>/`) | `hlsseg/` | the channel was not played for 24 hours. A playing channel adds a segment every few seconds, so a live stream is never affected. |

It never deletes `config.json`, `config.json.bak`, backups (those follow the backup *keep* setting),
or anything that belongs to a provider, lineup or channel you still have. Everything it removes is a cache coax
can rebuild, except recordings, which go only by the limits you set. When it deletes something, the log says
`cleanup: removed N old files`, and names each recording. There is no other setting for it.

## Troubleshooting

- **The DVR cannot play a channel.** Check that the Base URL uses the coax host's LAN IP and that the DVR can
  open `http://<coax-host>:7780/healthz` (it returns `ok`).
- **"We've reached our stream limit" on tune.** Every line of every stream on that channel is busy. Stop another
  stream, add a line, raise max streams if your plan allows it, or add backup streams from another provider. The Status page shows
  which channel holds each line.
- **Channels flagged as missing after a refresh.** The provider removed or renumbered that stream. Pick a new
  stream for the channel; coax never deletes channels on its own.
- **No guide data.** Gracenote needs a correct *DVR server URL*. A lineup added with **Add to Channels DVR**
  gets coax's XMLTV address automatically; a source added by hand needs it entered in Channels DVR.
- **Permission denied on `/data`.** See [Data folder](#data-folder).
- **GPU not used.** Look for the `transcoding with ...` line in the log, run `vainfo` or `nvidia-smi` as
  shown under [GPU transcoding](#gpu-transcoding), and check `GPU_DEVICE` or `DOCKER_RUNTIME` in `.env`.
- **VPN: coax cannot reach the DVR.** Check `LAN_SUBNETS` in `.env` (passed to Gluetun as
  `FIREWALL_OUTBOUND_SUBNETS`).
- **No automatic failover.** With transcoding off coax switches to a backup on its own only before a channel
  shows its first picture; turn on a
  *Transcode* preset. See [Offline placeholders and failover](#offline-placeholders-and-failover).
- **Video on demand titles do not appear.** Open the *On demand* page: it says when the Imports folder is not
  mounted or not writable, or when the *DVR server URL* or *Base URL* is missing, and shows progress. A title
  only goes to Channels DVR when it is hand-picked and saved, or its group has *Add all* on. The catalog is
  empty until a group is made available under *On demand groups* on the Providers page.
- **Every tune fails with `response is not an m3u8 playlist`.** The provider sends MPEG-TS; set its *Stream
  format* to MPEG-TS. See [HLS or MPEG-TS](#hls-or-mpeg-ts).
- **Viewer head start or recording extension missing.** Both need the *DVR server URL*. The log explains
  lines starting with `viewer buffer: off` or `viewer buffer: waiting`.
- **Infuse is slow, stuck indexing or crashes on a big Coax library.** Infuse's *Library Mode* copies every title
  into a local index on the device, which Firecore recommends for small or medium libraries; a provider's on
  demand catalog easily holds 100,000 titles. In Infuse, edit the Coax share and turn off *Library Mode* on its
  *Advanced* tab (*Direct Mode*, which Firecore recommends for large libraries, fetches titles as you browse).
  Or keep Library Mode and leave Coax's libraries you do not need unchecked under *Settings > Library*. coax
  answers Library Mode's background sync from what it already knows and never starts a file lookup for it, so
  the sync does not hold provider lines. See
  Firecore's [Streaming from Plex, Emby, and Jellyfin](https://support.firecore.com/hc/en-us/articles/360006462093).

### Check that it's working

Tune a channel and open the Status page or the log (`docker logs coax`). Engine lines start with
`[hlsloop stream]` or `[tsloop stream]`.

| | Healthy | Look closer if you see |
| --- | --- | --- |
| HLS | The channel found in Channels DVR, the occasional `catching up N segments`, and a `status:` line every 10 minutes with a full reserve | `reserve: empty` often, repeated `switching to stream`, or `fetch loop stuck` |
| MPEG-TS | `first video received`, and a `status:` line every 10 minutes with a reserve around 15 to 25 s and few errors | `reserve empty` often, repeated `switching to stream`, or a stuck reader |

Common lines:

| Message | Meaning |
| --- | --- |
| `viewer buffer: this stream is Channels DVR <source> ch N` | coax found this channel in Channels DVR. |
| `viewer buffer: N viewers on Channels DVR ch N, sent the new viewer a Ns head start` | Another device joined. `reserve at its floor` (HLS) or `head start dropped` (MPEG-TS) means there was not room for the full 5 seconds. |
| `viewer buffer: Channels DVR source <source> is out of date, refreshing it` | The DVR's copy of coax's M3U was stale, so coax refreshed it. |
| `catching up N segments` / `playlist stale Ns, re-resolving` | The provider stalled; the reserve covered it. |
| `provider restarted the channel, rejoining at the live edge` | The provider restarted the channel. |
| `...; switching to stream <id>` | Failover to that stream (coax names streams by their stream id). |
| `stream <id> failed; not using it again for Ns` | A feed failed and is skipped for that long. |
| `audio and video are Ns apart in this feed; holding it back` | The provider sent audio and video out of step. |
| `skipped segment N` | A segment could not be downloaded in time. |
| `stream error (...); reconnect N in Ns` | MPEG-TS: the connection dropped. Normal once in a while. |
| `engine sent nothing for 25s; restarting it on the same line` | The hub restarted a frozen engine. |
| `no video for Ns; showing a message: ...` | The channel had nothing to play, so coax put the reason on screen. |
| `no video for 90s; retuning ...` | The hub retuned a stream that carried only keepalive. |
| `status: ...` | A summary every 10 minutes: reserve, retries, switches and keepalive time. |

### What coax can't fix

- **A switch to a backup jumps forward or back in the program.** Feeds of the same channel can run minutes
  apart. A provider that restarts a channel can cause the same jump without any switch.
- **A provider outage longer than the reserve** on a channel with no working backup. The picture freezes;
  when the provider comes back coax recovers on its own, but video from the outage is lost.
- **Feeds with a different resolution, frame rate or audio format** freeze or upset the player at a switch
  when transcoding is off, which is why coax then switches on its own only before the first picture, and
  **Switch** probes the other stream first and refuses one whose format differs; a stream that cannot be
  probed still switches, and one line per provider has nothing spare to read the sample on. Transcoding hides
  this.
- **A drained reserve** only comes back on a retune unless transcoding is on (MPEG-TS can also top it up with
  a fresh connection).
- **A bad feed that keeps running,** for example audio slightly out of sync. coax cannot detect it on its
  own; press **Switch** on another stream of the channel on the Status page, and **Disable** the bad one.
- **Problems after coax,** such as a device's Wi-Fi dropping out for longer than its head start.
- **Connection limits.** Providers often count a stream as active for a short time after the last request,
  so a failover or retune can briefly look like two connections. If every connection on your account is
  busy at that moment, the switch may have to wait.
- **MPEG-TS only:** video from an outage longer than the reconnect overlap is lost, a reconnect onto a
  different provider timeline shows a small skip or repeat, and the cushion is about 20 s instead of 60 s.

### Report a problem

The flag button at the bottom of the sidebar opens a new GitHub issue with your coax version, what kinds of
provider you use, the latest log lines and a picture of the page you were on. Both the log and the picture are
included unless you untick them, and you can delete lines from the log first. coax sends nothing itself: GitHub
opens in your browser, and the picture and the full log are saved to your downloads for you to drag into the issue.

Before they leave coax, logins, tokens, cookies, keys, web addresses, IP addresses and your provider's name are
removed (a line with a sign-in header or cookie is cut there). FastChannels and HDHomeRun are named; any other provider is listed only as *IPTV*. Channel and group names stay, so look over both
before you post: issues are public.

A coax app can send a report too. It waits on your server, the bell shows it, and you open it, look it over and
post it: nothing reaches GitHub until you do. Press **Mark as posted** once the issue is there, and coax deletes
the report (an admin can also discard one). coax keeps at most 20 for 30 days, and takes no more from an account with five still waiting. A viewer sends only their own device's log; the server's log is added by coax and only a manager sees it.

## Building from source

```sh
scripts/build-image.sh <version>     # stamps the version and builds coax:<version>
python -m unittest discover tests    # tests run on Python 3.11 or newer
```

`scripts/stamp-version.sh <version>` writes the version into `app/VERSION`; `scripts/build-image.sh` runs it
and then `docker build`. Without a version it stamps `dev-<commit>`, and a plain `docker build` without a stamp
shows `dev`. The version appears at the bottom of the sidebar in the web UI (above the page on a phone) and in the first log lines.

Every build input is pinned: the `python:3.13-slim-trixie` base image by digest, Debian packages from a fixed
[snapshot.debian.org](https://snapshot.debian.org/) date (`DEBIAN_SNAPSHOT` in the Dockerfile), Python
packages by exact version and SHA-256 (`requirements.txt`, installed with `--require-hashes`), and GitHub
Actions by commit SHA.

## Credits

- The stream engine (`app/engine/hlsloop.py`, `app/engine/tsloop.py`) comes from
  the original author's `channels-dvr-iptv-tools` project (no longer public),
  where it ran in production as Dispatcharr stream profiles.
- The tuner handoff to Channels DVR (`app/hub.py`: one connection, one engine, one line slot; copy with a
  flush after every chunk; stop the engine before freeing its slot) and the one-click "Add to Channels DVR"
  and source refresh (`app/channels_dvr.py`) are adapted from
  [ah4c (Android HDMI for Channels)](https://github.com/sullrich/ah4c) by sullrich and contributors,
  ported from its Go code (`main.go`, `m3uintegration.go`). ah4c is released under an MIT-style license,
  Copyright 2023 Fancy Bits, LLC.
- Guide data for event channels (`app/guide/events.py`) borrows from
  [epg3r](https://github.com/maddox/epg3r) by Jon Maddox. No code was copied: coax reimplements these ideas from
  epg3r, written in Go, in its own Python. Every concept taken from it:
  - reading an event channel from its name alone: the slot label (`NHL 01:`), then the date, time and time
    zone, then trailing notes, each piece classified on its own;
  - what "nothing on" looks like: `NO EVENT`, `TBD`, an empty slot, and a far-future sentinel date
    (`2098 12 31`);
  - `EST` meaning New York all year (providers never write `EDT`), month-first dates in the Americas and Hawaii,
    day-first dates elsewhere when both orders work (UTC and GMT use the group’s date order, or month-first without a regional group),
    and the year that puts the date nearest today;
  - a time with no day is not today (providers keep a finished game's name on the slot);
  - a `start: ... stop: ...` window is not a time: it names no zone, and its stop is the provider's block
    length;
  - feed notes (`Home`, `Away`, `In-Arena`, `Panthers Broadcast`) are the same game on another feed;
  - one listing per game across channels, through an episode id that starts with `episode/`, which Channels
    DVR uses as the airing's identity;
  - that identity being the day, read in one time zone, plus the two sides in sorted order, never the minute;
  - marking airings live and new, with the *Sports event* and *Sports* categories and HDTV quality, and
    sending Gracenote team ids as `<team-id system="tms">`;
  - league airing titles like Gracenote's (*NFL Football* with the matchup as the episode), each league's
    Gracenote series, and its usual game length (the one piece of data taken from epg3r: its short league
    table of titles, genres and game lengths);
  - starting an airing read from a name 15 minutes before the listed time;
  - team logos from ESPN's public logo server.

  Not from epg3r: its team list, Gracenote id file, ESPN logo ids, artwork, fonts and test playlists are not
  used. The events are read from your own provider's channel names; the Gracenote listings, series ids and team
  ids come from your own Channels DVR; team logos and streaming games come from ESPN's public team lists and
  scoreboards (`site.api.espn.com`, images on `a.espncdn.com`). Matching games to Channels DVR's guide and to
  ESPN's scoreboards, placing a name with no date that way, the team name matching, and never guessing a time
  zone are coax's own.
- Event channels (`app/guide/events.py`) also borrow from
  [Teamarr](https://github.com/Pharaoh-Labs/teamarr) by Pharaoh Labs (AGPL-3.0). No code was copied: coax
  reimplements these ideas in its own Python, with its own patterns and word lists. Every concept taken from it:
  - a fight card's early prelims, prelims and main card are separate programs, and a multiview is its own;
  - keeping a game listed for an hour past its expected end, for overtime and delays;
  - a slot label and number with nothing after it (`EVENT 26`, `PPV 07`) and `24/7` mean nothing is on;
  - a stream is matched to a real fixture from a schedule (ESPN, TheSportsDB) before it gets the game's details.

  How a slot name is looked up (Gracenote first, then ESPN) and one listing per game across team and event
  channels are coax's own.
- coax's Plex server (`app/plexserver/`) adapts the design of
  [WonkVOD](https://github.com/WonkWorks/wonkvod) by Evan Cash / WonkWorks (MIT): a virtual Plex server whose identity,
  certificate and access checks come from a small claimed Plex Media Server beside it, with two control
  libraries granting Movies and TV Shows. coax's code is its own Python, written from what WonkVOD's Go code
  shows of the Plex app protocol. WonkVOD's license is in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- The free Gracenote listings (`app/guide/zap2it.py`) port the request and XMLTV mapping of
  [pyzap2xml](https://git.sr.ht/~nwgh/pyzap2xml) by nwgh, from its CC0 version (commit `4e50ce3`; later versions are
  AGPL and nothing is taken from them), itself translated from [jef/zap2xml](https://github.com/jef/zap2xml) (MIT). The
  lineup finder and categories follow [zap2it-GuideScraping](https://github.com/daniel-widrick/zap2it-GuideScraping) by
  Daniel Widrick (MIT). Licenses are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- The QR code on the Link a TV page is drawn by
  [qrcode-generator](https://github.com/kazuhikoarase/qrcode-generator) 2.0.4 by Kazuhiko Arase (MIT), included unchanged
  in `app/web/vendor/`. Its license is in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Provider ingest, group selection, connection limits and refresh follow the behavior of
  [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr).
- [Gluetun](https://github.com/qdm12/gluetun) by qdm12 (MIT), used unmodified as a separate container.
- [FFmpeg](https://ffmpeg.org/), [Requests](https://requests.readthedocs.io/) and
  [cryptography](https://cryptography.io/).

## Acknowledgments

Thank you to these projects. Each of them did work that made coax's Plex server better: coax learned from
them, and took no code from any of them.

- [plex-gateway](https://github.com/InfinityPacer/plex-gateway) by InfinityPacer (GPL-3.0): its documentation of
  how Infuse's background library sync walks a library item by item led to coax's sync guard.
- [Plezy](https://github.com/edde746/plezy) by edde746 (GPL-3.0),
  [python-plexapi](https://github.com/pkkid/python-plexapi) (BSD-3-Clause) and
  [PlexKodiConnect](https://github.com/croneter/PlexKodiConnect) by croneter (GPL-2.0): their source showed which
  requests real Plex clients send and which fields they read.
- The community [Plex API spec](https://github.com/LukeHagar/plex-api-spec) (MIT), an OpenAPI description of Plex
  Media Server, used as a reference.

What the image and the compose files bring along:

- [Jellyfin's ffmpeg build](https://github.com/jellyfin/jellyfin-ffmpeg) (GPL-3.0), installed unmodified as the
  image's `ffmpeg` and `ffprobe` for live TV transcoding and Plex conversions.
- The official [Plex Media Server image](https://github.com/plexinc/pms-docker) (`plexinc/pms-docker`), used
  unmodified as the separate `coax-plex` identity container. It is not part of the coax image; Plex Media Server
  is Plex's own software under Plex's terms.
- The [Inter](https://github.com/rsms/inter) and [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono)
  fonts (SIL Open Font License) in the web UI, with their licenses in `app/web/vendor/fonts/`.

## Maintainers

- **Maintainer:** [@keithah](https://github.com/keithah), since November 2026.
- **Original author:** [@mackid1993](https://github.com/mackid1993), who created and developed coax.

In November 2026 the original author handed coax over to Keith and authorized him to maintain, develop and
release it. The full commit history is preserved here. The original copyright notice in [LICENSE](LICENSE)
stays in place, as the MIT License requires; later contributions are copyright their respective authors.

## Contributing

Bug reports, feature requests and pull requests are welcome. Please
[open an issue on GitHub](https://github.com/keithah/coax/issues) for bugs and ideas: it is easier to track than a
forum thread. Remove logins, stream URLs and provider names from anything you post.

See [CONTRIBUTING.md](CONTRIBUTING.md) for what to include and how to send a pull request. Forks and remixes are
welcome too.

## License

[MIT](LICENSE). Copyright (c) 2026 mackid1993.
