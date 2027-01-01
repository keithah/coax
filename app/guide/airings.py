"""Gracenote airings for any part of coax that wants a program's Gracenote description, picture or program id (the
sports game channels are one: app.sports.airings). Callers never pick or know the backend.

Which Gracenote guide is read is a coax setting, gracenote.guide (Settings > Guide > Gracenote details), off by
default: "channels_dvr" (the Channels DVR guide, index "dvr", app.guide.dvrguide) or "plex" (each Plex guide source,
index "xmltv-<id>" of an xmltv_sources entry with a plex lineup, app.guide.plexguide). A new Gracenote guide is one
entry in BACKENDS and its name in config.GRACENOTE_GUIDES. Nothing is downloaded here: the guide indexes are the
cache, filled by their own timers.

From the Channels DVR guide only Gracenote's own airings count (they have a program id): its guide also lists
custom sources, and coax's own channels coming back. Plex's guide carries Plex ids only, so none is asked of it.
A copy of the Channels DVR guide made from another server (the address changed) is never read.
"""

import logging

from app.guide import dvrguide, index

log = logging.getLogger("coax.guide.airings")


def _channels_dvr(config):
    return [(dvrguide.SOURCE, True)] if dvrguide._url(config) else []


def _plex(config):
    return [("xmltv-%s" % src["id"], False) for src in config.get("xmltv_sources") or []
            if isinstance(src, dict) and isinstance(src.get("plex"), dict) and src.get("id")]


# gracenote.guide -> config -> [(index source, whether an airing needs a program id)]
BACKENDS = {"channels_dvr": _channels_dvr, "plex": _plex}


def selected(config):
    """The gracenote.guide setting: a BACKENDS name, or "" when off."""
    name = str((config.get("gracenote") or {}).get("guide") or "")
    return name if name in BACKENDS else ""


def guides(config):
    """[(index source, whether an airing needs a program id)] of the selected Gracenote guide; [] when off or when
    the selected one is not set up (no Channels DVR address, no Plex guide source)."""
    name = selected(config)
    return BACKENDS[name](config) if name else []


def _open(config, source):
    reader = index.open_reader(source)
    if reader is not None and source == dvrguide.SOURCE and not dvrguide.is_of(reader.origin, config):
        reader.close()
        return None
    return reader


def search(config, asks, seconds, limit=20):
    """Airings for each ask, from every Gracenote guide. asks: {key: (words, start)}, words as index.Reader.search
    takes them. Returns {key: [(guide rank, guide source, Program)]} of the airings that start within `seconds` of
    the ask's start and are Gracenote's own (a program id where the guide has them), guide order then start.
    Never raises: a guide that cannot be read gives nothing."""
    out = {}
    for rank, (source, need_id) in enumerate(guides(config)):
        try:
            reader = _open(config, source)
        except Exception:  # noqa: BLE001
            log.exception("guide %s not read for Gracenote airings", source)
            continue
        if reader is None:
            continue
        with reader:
            channels = list(reader.channels())
            if not channels:
                continue
            for key, (words, start) in asks.items():
                for p in reader.search(words, channels, start - seconds, start + seconds, limit, fresh_only=True):
                    if abs(p.start - start) <= seconds and (p.program_id or not need_id):
                        out.setdefault(key, []).append((rank, source, p))
    return out
