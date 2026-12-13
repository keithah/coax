Channels DVR monitoring fixtures (tests/test_dvrmon.py).

`dvr.json`, `dvr_activity.json`, `devices.json`, `clients_info.json`, `guide_channels.json` and `guide_now.json` keep the
shapes read from a real Channels DVR on 2026-12-12 (GET /dvr, /dvr/activity, /devices, /dvr/clients/info,
/dvr/guide/channels, /devices/ANY/guide/now), trimmed, with made-up names and documentation addresses.

Synthetic, not captured (that DVR had no jobs and no file playback that day): the extra activity lines in `dvr.json`
(HDHomeRun live, recording playback, web player, recording job), `api_v1_jobs.json`, `dvr_jobs.json` and the
`device_status_*.json` answers of the Channels app on port 57000. Their shapes follow the formats Tracearr
(github.com/write-erase/Tracearr) documents for these endpoints. NOW in every file is 1797114000.
