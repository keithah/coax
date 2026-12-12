"""Gracenote airings from the guides coax already keeps, for any part of coax that wants a program's Gracenote
description, picture or program id (the sports game channels are one: app.sports.airings).

The Gracenote guides are the Channels DVR guide (index "dvr", app.guide.dvrguide) and each Plex guide source
(index "xmltv-<id>" of an xmltv_sources entry with a plex lineup, app.guide.plexguide). Nothing is downloaded here:
the guide indexes are the cache, filled by their own timers. A new Gracenote guide is one line in guides().

From the Channels DVR guide only Gracenote's own airings count (they have a program id): its guide also lists
custom sources, and coax's own channels coming back. Plex's guide carries Plex ids only, so none is asked of it.
A copy of the Channels DVR guide made from another server (the address changed) is never read.
"""

import logging

from app.guide import dvrguide, index

log = logging.getLogger("coax.guide.airings")


def guides(config):
    """[(index source, whether an airing needs a program id)] of the Gracenote guides coax keeps, best first."""
    out = [(dvrguide.SOURCE, True)] if dvrguide._url(config) else []
    for src in config.get("xmltv_sources") or []:
        if isinstance(src.get("plex"), dict) and src.get("id"):
            out.append(("xmltv-%s" % src["id"], False))
    return out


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
                for p in reader.search(words, channels, start - seconds, start + seconds, limit):
                    if abs(p.start - start) <= seconds and (p.program_id or not need_id):
                        out.setdefault(key, []).append((rank, source, p))
    return out
