# Live DRM from FastChannels

Use this option with an existing FastChannels server that advertises `playback` on its external player v1 API. Disney TVE is the initial target. coax does not install FastChannels or manage its accounts.

1. In FastChannels, enable external tuners, select the channel feed and copy the token. Make sure the channels are active and eligible for the external tuner catalog.
2. In coax, open **Providers → Add provider → FastChannels**. Enter the server base URL and **External tuner token**. Use a trusted network or HTTPS. Treat the server config and backups as secrets.
3. Test the connection, save, choose groups and add the new streams to your lineup. Select these streams first for channels where you want live DRM. Refresh after changing the feed. A disabled feed can legitimately return an empty catalog.

Use a separate provider for this option. The external feed uses source and channel ID pairs, so existing numeric stream references do not migrate. The token switches the entire provider to live DRM and disables legacy sync, preview, bridge and clear playback for that provider. Recording and external XMLTV import are outside this integration. Leave existing providers unchanged. To undo the setup, remove the external streams and their provider. Clearing the token restores legacy mode and requires a catalog refresh.

## Player contract

The catalog advertises only supported systems. Reading the lineup does not start a stream. Initial descriptors assume Disney TVE's HLS and FairPlay `{SKD-ID}` because v1 discovery supplies neither the stream type nor the content ID rule.

Request the coax manifest first for each tune. coax calls `POST /api/external-player/v1/playback` once for that start. It keeps addresses in memory for that user, device, channel and system. Start again after restarting coax or changing credentials. The bearer token goes only to the external API. Player requests carry no FastChannels bearer token.

- The manifest returns a redirect. External FairPlay includes `X-Coax-Content-ID` on the redirect. With `?as=json` the response contains `location`, the resolved `kind` and FairPlay's `content_id`. Prefer the resolved values. HLS requires a redirect to a public playlist or a public playlist URL. Widevine also accepts DASH, including a self-contained MPD served by FastChannels.
- For FairPlay, get the certificate from coax. Use everything after `skd://` for `{SKD-ID}`, the entire URI for `{SKD}`, or the named query value for `{SKD-PARAM:name}`. POST the raw SPC to coax's license URL with the complete URI in `X-FC-Key-URI`. The response is raw CKC. No `req_data` or wrapping is needed.
- For Widevine, POST the raw challenge to coax and use the raw license. Renew on the same license URL.
- Playback failures preserve FastChannels' HTTP status and recognized error code. Check the token for 401 and the external tuner switch for 503. For `sign_in_needed` or `not_in_plan`, check the account in FastChannels. Refresh the feed for `not_available` or `retired`. Try another system for `drm_not_available`. A malformed playback response gives `provider_error`.
