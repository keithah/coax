# Plex Live spike notes (S1)

Date: 2026-12-14 · Branch: `feat/dvr-hdhr-provider` · Prep: `.superpowers/sdd/2026-12-14-plex-spike-prep.md`
Spike host (private LAN); spike instances only (the spike coax instance and the spike Plex sidecar).
Production instance/sources untouched throughout (verified by container ID/StartedAt/config mtime).
Tokens/identity values never recorded here.

## Env (redacted booleans/statuses only)

| Check | State |
|---|---|
| E1 Phase 0 build (`/livetv/*`) | YES — spike image (an older build, pre-dating the livetv fixes) serves 200 + 36 programmes (livetv routes unaffected by those fixes) |
| E2 Sidecar up | YES — spike Plex sidecar healthy, `GET /identity` 200 |
| E3 Sidecar claimed | YES — `claimed=1`; `PlexOnlineToken` present (value never printed); `Preferences.xml` present |
| E4 `plex.enabled` + identity | Config YES; facade was DOWN (no 32499 listener) until `PLEX=1` recreate (below) |
| E5 `plex.live_enabled` | YES `true` |
| E6 Sacrificial lineup opted in | YES after fix — the sacrificial test lineup (15 members, start 5000) now has a `plex: {}` block; the production and other lineups have none |
| E7 Base reachable from sidecar | YES via the LAN (container-IP/name path fails: disjoint docker networks; base_url uses the LAN so provisioning works) |
| E9 `COAX_PLEX_DEBUG=1` | YES in spike env |
| Facade | After fix: `GET /api/plex/status` → `enabled=true, running=true, port=32499, claimed=true, connected=true, cert_ok=true, sections_ok=false` (sidecar has 0 sections yet). Log: `Plex: serving Coax on port 32499`. Caveat: `/plex-control` not mounted in spike (control videos cannot be made) — follow-up decision |

### Facade-down root cause + fix (spike only)

`PLEX` env var unset in the spike coax instance → `config.plex_available()` false →
`start_plex` never called (`app/main.py` gate), no listener, silently by design.
Fix applied with maintainer approval 2026-12-14: recreated the spike coax instance identical
(image/ports/mounts/network/restart) plus `PLEX=1`; the previous instance was kept stopped as
a rollback. Spike config backed up before opt-in (host-side backup, unnamed). Opt-in added via
ConfigStore-backed `PUT /api/config` (never direct file edit).

## S1.0 prerequisites (spike surfaces, GET-only)

- `GET /livetv/<test-lineup>.xml` → 200, 22 `<channel>`, **36 `<programme>`** (not the empty shell)
- `GET /livetv/<test-lineup>.m3u` → 200, 22 entries
- `GET /hdhr/<test-lineup>/discover.json` → 200, `TunerCount=10` (global-sum wart confirmed), DeviceID present, FriendlyName names the spike test device
- `GET /hdhr/<test-lineup>/lineup.json` → 200, 22 entries (GuideNumbers incl. 1205, 1206, 402, 5000, 6000…)

## S1.1 sidecar-direct inventory (GET-only, token in env only)

| Endpoint | Status | Result (names/counts only) |
|---|---|---|
| `GET /identity` | 200 | `claimed=1` |
| `GET /media/providers` | 200 XML + 200 JSON | 1 provider: `com.plexapp.plugins.library` only; sidecar honours `Accept: application/json` |
| `GET /media/grabbers/devices` | 200 | `size=0`, 0 devices — clean slate |
| `GET /livetv/dvrs` | 200 | `size=0`, 0 DVRs |
| `GET /library/sections` | 200 | `size=0`, 0 sections (no recordings library yet) |
| `GET /media/subscriptions` | 200 | `size=0` (no passes/schedules baseline) |

No existing-DVR import source exists on this sidecar (S1.3 needs a throwaway DVR created first, maintainer decision B6).

## S1.2–S1.5 — NOT YET RUN

Provisioning (S1.2 POST device/DVR, reloadGuide, channelmap PUT), import
capturability (S1.3), facade merge + real client (S1.4), no-Pass/two-lineup/
ordering (S1.5) remain open. They create/delete DVRs on the spike sidecar and
need explicit maintainer go-ahead per prep §6 B5/B6. Encoder note for S1.2:
URL-encode the WHOLE `lineup=` value (raw `#` never reaches PMS — plan fixed
2026-12-14 in `docs/superpowers/plans/2026-12-14-plex-live-plan.md`).

## Decision table D1–D8 (filled from spike evidence so far)

| # | Question | Verdict |
|---|---|---|
| D1 | Sidecar-direct provision + tune works (S1.2)? | UNKNOWN — S1.2 not run; seams + clean slate confirmed |
| D2 | Merged provider surfaces Live TV on real client (S1.4)? | UNKNOWN — prototype not approved/run (B5) |
| D3 | No absolute sidecar URLs beyond Location (S1.4)? | UNKNOWN — no livetv playlist captured yet |
| D4 | Recordings library capturable/reusable (S1.3)? | UNKNOWN — sidecar has 0 sections; needs throwaway DVR first (B6) |
| D5 | Passes/schedules capturable (S1.3)? | UNKNOWN — subscriptions empty at baseline |
| D6 | Two lineups' GuideNumbers coexist (S1.5)? | UNKNOWN |
| D7 | Live tune needs no Plex Pass (S1.5)? | UNKNOWN — account Pass status unstated (B4) |
| D8 | Recording needs Plex Pass (S1.5)? | UNKNOWN |

Kill criteria K1–K3 unchanged from plan. GO/NO-GO: pending S1.2+.
