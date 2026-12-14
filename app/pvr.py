"""Kodi PVR server API (/pvr/v1): pure logic behind the thin handlers in app/server.py.

Read-only JSON for the pvr.coax addon: lineups, channels (numbers/groups verbatim from
app.guide.output, so they cannot drift from the M3U), windowed EPG from the guide indexes
(Browser.programmes) and capabilities. No network reads happen here: catalog data comes
through the caller's lookup (the server's CatalogCache, fed from the on-disk catalogs).
"""

import logging

log = logging.getLogger("coax.pvr")


def lineups(cfg):
    return []


def channels(cfg, lineup_id, catalog_lookup=None, output=None):
    return []


def epg(cfg, lineup_id, programmes, channel_uid=None, output=None):
    return []


def capabilities(cfg, catalogs=None):
    return {}
