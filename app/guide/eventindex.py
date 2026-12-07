"""The "events" guide source: the airings that provider stream names and cached schedules give, for every
stream of every provider switched on, whether or not the stream is in a coax channel. The Guide page searches
it. Cached files only: no provider, ESPN or Channels DVR request is made here."""

import logging

from app import guide
from app.guide import events, index

log = logging.getLogger("coax.guide.eventindex")


def rebuild(config, now=None):
    """Build the "events" index from the provider catalogs. Returns the program count, 0 when it failed. Never
    raises: a failure is logged and noted, and the old index stays."""
    try:
        return _rebuild(config, now or events.clock())
    except Exception as e:  # noqa: BLE001 - the guide never stops over its event index
        log.exception("event index not built")
        index.note("events", f"event index not built: {index.error_text(e)}")
        return 0


def _rebuild(config, now):
    from app.providers import catalog
    memo = {}
    failed, first = 0, None
    logins = guide.Logins(config)
    with index.Writer("events", now=now.timestamp(), logins=logins) as writer:
        for provider in config.get("providers") or []:
            if provider.get("enabled", True) is False:
                continue
            pid = provider.get("id")
            streams = (catalog.load(pid) or {}).get("streams") or []
            for stream in streams:
                try:
                    # Before it is read: a URL cut into title and teams could not be recognized in the Writer.
                    name = logins.text(stream.get("name"))
                    if name != stream.get("name"):
                        stream = {**stream, "name": name}
                    airing = events.stream_airing(config, provider, stream, now=now, memo=memo)
                    if airing is None:
                        continue
                    key = f"{pid}/{stream.get('stream_id')}"
                    writer.channel(key, {"name": name})
                    writer.program(key, airing["start"].timestamp(), airing["stop"].timestamp(),
                                   airing["title"], airing["subtitle"], airing["desc"], airing["image"])
                except Exception as e:  # noqa: BLE001 - one stream never stops the rebuild
                    failed += 1
                    if first is None:
                        first = f"{type(e).__name__}: {e}"
        count = writer.commit()
    if failed:
        log.warning("event index: %d streams skipped after an error (first: %s)", failed, index._redact(first))
    index.note("events", "")
    return count
