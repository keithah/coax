"""The "events" guide source: the airings that provider stream names and cached schedules give, for every
stream of every provider switched on, whether or not the stream is in a coax channel. The Guide page searches
it. Cached files only: no provider, ESPN or Channels DVR request is made here."""

import logging
import os

from app import guide
from app.guide import events, index

log = logging.getLogger("coax.guide.eventindex")


def schedules():
    """{name: time written} of the cached schedules and team lists, which a guide refresh downloads."""
    try:
        with os.scandir(guide.cache_dir()) as files:
            return {f.name: f.stat().st_mtime_ns for f in files if f.name.startswith(("espn-", "sportsdb-"))}
    except OSError:         # no folder yet, or a file went away
        return {}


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
    failed, first = 0, None
    logins = guide.Logins(config)
    with index.Writer("events", now=now.timestamp(), logins=logins) as writer:
        memo = {}

        def add(key, name, airing):
            if airing is not None:
                writer.channel(key, {"name": name})
                writer.program(key, airing["start"].timestamp(), airing["stop"].timestamp(),
                               airing["title"], airing["subtitle"], airing["desc"], airing["image"])

        for provider in config.get("providers") or []:
            if provider.get("enabled", True) is False:
                continue
            pid = provider.get("id")
            streams = (catalog.load(pid) or {}).get("streams") or []
            memo["names"] = events.record_names(config, pid)
            for stream in streams:
                try:
                    name = logins.text(stream.get("name"))
                    airing = events.stream_airing(config, provider, stream, now=now, memo=memo)
                    if airing and name != stream.get("name"):
                        # The time is the lineup's, which reads the name with its URL. The words are read without: a URL
                        # cut into title and teams could not be recognized in the Writer.
                        words = events.stream_airing(config, provider, {**stream, "name": name}, now=now, memo=memo)
                        airing = words and {**words, "start": airing["start"], "stop": airing["stop"]}
                    add(f"{pid}/{stream.get('stream_id')}", name, airing)
                except Exception as e:  # noqa: BLE001 - one stream never stops the rebuild
                    failed += 1
                    if first is None:
                        first = f"{type(e).__name__}: {e}"
        # A team channel's own name says its team, so it has an entry of its own (browse._coax_programs).
        for ch in config.get("channels") or []:
            try:
                add(channel_key(ch.get("id")), ch.get("name") or "", events.channel_airing(config, ch, now=now, memo=memo))
            except Exception as e:  # noqa: BLE001
                failed += 1
                if first is None:
                    first = f"{type(e).__name__}: {e}"
        if failed:
            log.warning("event index: %d streams skipped after an error (first: %s)", failed, index._redact(first))
            if not writer.programs:     # an empty index here says nothing is on: the old one stays
                raise RuntimeError("%d streams failed" % failed)
        count = writer.commit(empty=True)
    index.note("events", "")
    return count


def channel_key(channel_id):
    """The key of a coax channel's own entry. A stream's is "<provider>/<stream id>"."""
    return "c:%s" % channel_id


def inputs(config):
    """What the index reads in the config: when it changes, the index is built again at once. A team channel's name
    and main stream count, other channels do not."""
    providers = config.get("providers") or []
    teams = {str(p.get("id")) for p in providers
             if any(isinstance(t, dict) and t.get("kind") == "teams" for t in (p.get("event_groups") or {}).values())}
    channels = []
    for ch in config.get("channels") or [] if teams else []:
        ref = events.main_ref(config, ch)
        if ref and str(ref.get("provider")) in teams:
            channels.append((ch.get("id"), ch.get("name"), ch.get("logo"), ref.get("provider"), ref.get("stream_id")))
    return (config.get("timezone"), channels,
            [(p.get("id"), p.get("enabled", True), p.get("groups"), p.get("event_groups")) for p in providers])
