"""The "events" guide source: the airings that provider stream names and cached schedules give, for every
stream of every provider switched on, whether or not the stream is in a coax channel. The Guide page searches
it. Cached files only: no provider, ESPN or Channels DVR request is made here."""

import functools
import logging
import os
import re

from app import guide
from app.guide import events, index

log = logging.getLogger("coax.guide.eventindex")


def _stamp(st):
    return st.st_ino, st.st_mtime_ns, st.st_size


@functools.lru_cache(maxsize=1)
def _read_details(path, stamp):
    """Read once per sports index, also for the rebuild that follows a change."""
    from app.sports import index as sports
    return sports.event_details()


def _details():
    from app.sports import index as sports
    path = sports.path()
    try:
        st = os.stat(path)
    except OSError:
        return {}
    return _read_details(path, _stamp(st))


def schedules(config):
    """Compare the details the events use. Sports rewrites its index even when only the refresh time changed."""
    # _fill_matchups only reads guides of enabled providers, never standalone XMLTV sources.
    guides = {"guide-xmltv-%s.db" % p.get("id") for p in config.get("providers") or []
              if p.get("enabled", True) is not False}
    try:
        with os.scandir(guide.cache_dir()) as files:
            stamps = {f.name: _stamp(f.stat()) for f in files
                      if f.name.startswith(("espn-", "sportsdb-")) or f.name in guides}
    except OSError:         # no folder yet, or a file went away
        stamps = {}
    stamps["sports.db"] = _details()
    return stamps


def rebuild(config, now=None):
    """Build the "events" index from the provider catalogs. Returns the program count, 0 when it failed. Never
    raises: a failure is logged and noted, and the old index stays."""
    try:
        return _rebuild(config, now or events.clock())
    except Exception as e:  # noqa: BLE001 - the guide never stops over its event index
        log.exception("event index not built")
        index.note("events", f"event index not built: {index.error_text(e)}")
        return 0


def _matchup(title):
    """Keep the entire matchup or named pre-show, including its segment, year and language.
    Providers move 'Prelims' or 'Buy-In' before and after the title."""
    text = events._key(title)
    part = re.search(r"\b(?:early prelims|prelims|buy in)\b", text)
    if part:
        text = (text[:part.start()].strip() + " " + text[part.end():].strip()).strip()
    text = re.sub(r"\bv\b", "vs", text)
    if (not part and " vs " not in text) or len({w for w in text.split() if w.isalpha() and w != "vs"}) < 2:
        return None
    return text, part[0] if part else ""


def _fill_matchups(pending, channels):
    """One local scan per provider for name-only listings. A pre-show feed may open early.
    Fill the text and picture only, never change a time, program id or source."""
    if not pending:
        return
    wanted = {key for key, *_ in pending}
    spans = []
    for start in sorted({int(airing["start"].timestamp()) for _, airing, *_ in pending}):
        if spans and start - 3600 <= spans[-1][1]:
            spans[-1] = (spans[-1][0], start + 3600)
        else:
            spans.append((start - 3600, start + 3600))

    @functools.lru_cache(maxsize=8192)
    def wanted_title(title):
        return _matchup(title) in wanted

    matches = {}
    for pid, ids in channels.items():
        reader = index.open_reader("xmltv-%s" % pid)
        if reader is None:
            continue
        with reader:
            for p in reader.starting(spans, ids, lambda title, _: wanted_title(title), fresh_only=True):
                if p.subtitle or events._REPLAY.search(p.title) or events._REPLAY.match((p.desc or "").lstrip()):
                    continue
                matches.setdefault(_matchup(p.title), []).append(p)
    for key, airing, logo, *_ in pending:
        start = airing["start"].timestamp()
        near = 3600 if key[1] else events.CLOCK_NEAR.total_seconds()
        hits = [p for p in matches.get(key, ()) if abs(p.start - start) <= near]
        if len({p.start for p in hits}) == 1:
            airing["desc"] = next((p.desc for p in hits if p.desc and events._key(p.desc) != events._key(p.title)),
                                  airing["desc"])
            if not airing["image"] or airing["image"] == logo:
                airing["image"] = next((p.image for p in hits if p.image), airing["image"])


def _rebuild(config, now):
    from app.providers import catalog
    failures = []
    logins = guide.Logins(config)
    with index.Writer("events", now=now.timestamp(), logins=logins) as writer:
        memo = {"event_details": _details()}
        pending, channels = [], {}

        def add(key, name, airing):
            if airing is not None:
                writer.channel(key, {"name": name})
                writer.program(key, airing["start"].timestamp(), airing["stop"].timestamp(),
                               airing["title"], airing["subtitle"], airing["desc"], airing["image"],
                               genres=airing["categories"])

        for provider in config.get("providers") or []:
            if provider.get("enabled", True) is False:
                continue
            pid = provider.get("id")
            loaded = {}
            memo["names"] = events.record_names(config, pid, loaded)
            streams = loaded["streams"] if "streams" in loaded else (catalog.load(pid) or {}).get("streams") or []
            channels[pid] = set()
            for stream in streams:
                try:
                    if stream.get("tvg_id"):
                        channels[pid].add(str(stream["tvg_id"]))
                    name = logins.text(stream.get("name"))
                    airing = events.stream_airing(config, provider, stream, now=now, memo=memo)
                    if airing and name != stream.get("name"):
                        # The time is the lineup's, which reads the name with its URL. The words are read without: a URL
                        # cut into title and teams could not be recognized in the Writer.
                        words = events.stream_airing(config, provider, {**stream, "name": name}, now=now, memo=memo)
                        airing = words and {**words, "start": airing["start"], "stop": airing["stop"]}
                    key = f"{pid}/{stream.get('stream_id')}"
                    if (airing and not airing["subtitle"] and airing["title"] == airing["desc"]
                            and airing["stop"] > now and (airing["start"] - now).total_seconds() <= 86400
                            and (match := _matchup(airing["title"]))):
                        pending.append((match, airing, stream.get("logo"), key, name))
                    else:
                        add(key, name, airing)
                except Exception as e:  # noqa: BLE001 - one stream never stops the rebuild
                    failures.append(f"{type(e).__name__}: {e}")
        try:
            _fill_matchups(pending, channels)
        except Exception as e:  # noqa: BLE001 - still index every name if a provider guide is damaged
            log.warning("event descriptions not read from provider guides: %s", index.error_text(e))
        for _, airing, _, key, name in pending:
            add(key, name, airing)
        # A team channel's own name says its team, so it has an entry of its own (browse._coax_programs).
        for ch in config.get("channels") or []:
            try:
                add(channel_key(ch.get("id")), ch.get("name") or "", events.channel_airing(config, ch, now=now, memo=memo))
            except Exception as e:  # noqa: BLE001
                failures.append(f"{type(e).__name__}: {e}")
        if failures:
            log.warning("event index: %d streams skipped after an error (first: %s)", len(failures),
                        index._redact(failures[0]))
            if not writer.programs:     # an empty index here says nothing is on: the old one stays
                raise RuntimeError("%d streams failed" % len(failures))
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
