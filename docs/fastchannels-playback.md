# Live DRM from FastChannels

Use an existing FastChannels server that advertises `playback` on the external player v1 API. Install and manage FastChannels separately. Use HTTPS or a trusted home network. Treat the config and backups as secrets.

## Migrate an existing provider

1. Back up the coax data folder. In FastChannels, enable external tuners, select the intended feed and copy its token.
2. Edit the **existing** FastChannels provider in coax. Enter the **External tuner token** and check **Keep existing channels, guide sync and bridges with the token**.
3. Test the connection, save and refresh the catalog. Check a clear channel, a bridged channel and each DRM system you use. Refresh again after changing the external feed.
4. To revert, clear the token, save and refresh. A legacy server must still support your old playback methods.

Live DRM joins the numeric channel references to the external feed using the exact source and channel ID saved by the existing sync. Names and numbers are never used for that match. A newly added channel may need an initial sync followed by a catalog refresh. Channels outside the feed lose their live DRM option. An empty feed does not erase clear channels or bridge assignments.

This mode retains the existing admin sync, guide, bridge and recording paths. The external feed only limits live DRM. It does not restrict ordinary bridge or clear playback. Stored recordings still need their original provider and stream. For a FairPlay recording, coax can supply a missing key URI when the recorded playlists contain exactly one. With key rotation, the player must supply the URI.

## Use only the external feed

Add a separate FastChannels provider, enter the server URL and token, and leave **Keep existing channels** unchecked. Test and save, select groups and add streams. This provider uses source and channel IDs and skips admin sync, preview and bridge discovery. It supplies live DRM only. Use this option when the external feed should be the entire catalog.

## Player contract

The catalog advertises only supported systems. Reading the lineup does not start a stream. Initial descriptors default to HLS and FairPlay `{SKD-ID}` because v1 discovery supplies neither the stream type nor the content ID rule.

Request the coax manifest first for each tune. coax calls `POST /api/external-player/v1/playback` once for that start. It keeps addresses in memory for that user, device, channel and system. Start again after restarting coax or changing credentials. The bearer token goes only to the external API. Player requests carry no FastChannels bearer token.

- The manifest returns a redirect. External FairPlay includes `X-Coax-Content-ID` on the redirect. With `?as=json` the response contains `location`, the resolved `kind` and FairPlay's `content_id`. Prefer the resolved values. HLS requires a redirect to a public playlist or a public playlist URL. Widevine also accepts DASH, including manifests served by FastChannels. The relay keeps signed refresh URLs and supported caption templates in memory for the current tune.
- For FairPlay, get the certificate from coax. Use everything after `skd://` for `{SKD-ID}`, the entire URI for `{SKD}`, or the named query value for `{SKD-PARAM:name}`. POST the raw SPC to coax's license URL with the complete URI in `X-FC-Key-URI`. The response is raw CKC. No `req_data` or wrapping is needed.
- For Widevine, POST the raw challenge to coax and use the raw license. Renew on the same license URL.
- Playback failures preserve FastChannels' HTTP status and recognized error code. Check the token for 401 and the external tuner switch for 503. For `sign_in_needed` or `not_in_plan`, check the account in FastChannels. Refresh the feed for `not_available` or `retired`. Try another system for `drm_not_available`. A malformed playback response gives `provider_error`.
