"""XMLTV guide refresh.

refresh(config) downloads every provider's XMLTV source (gzip or plain), parses it
with a streaming iterparse that clears each element after use, and writes one file
per lineup, /data/cache/xmltv-<lineup_id>.xml, holding only the channels that
enabled coax channels with guide mode "xmltv" or "both" point at, and FastChannels' programs for the
Gracenote station of every other channel when FastChannels carries a channel with it (the guide where
Gracenote is not used). Channel ids are rewritten to coax-<channel id> in both <channel id> and
<programme channel>. Channels in an event group never take the provider's programs: slot channels get
airings read from the stream's name (app.guide.events), as do other channels with no guide of their own whose
name is an event. refresh_events(config) redoes only the game channels' part of the existing files, with no
download.

It also caches every channel id and display name each provider offers, in
/data/cache/xmltv-ids-<provider_id>.json, for the UI picker.

Failures are contained: a provider that fails to download or parse keeps its old
id cache, and any lineup that needs that provider keeps its old guide file.
"""

from contextlib import contextmanager
import datetime
import errno
import gzip
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import traceback
import time
import xml.etree.ElementTree as ET
from xml.parsers import expat
import zlib

from app import guide

log = logging.getLogger("coax.guide.xmltv")

_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def _xml_text(value):
    """A name or logo for the guide file: characters XML 1.0 forbids removed (a strict reader rejects the
    whole file over one such character in a channel name or icon)."""
    return _XML_BAD.sub("", str(value or ""))


def _icon_url(value):
    """An icon/logo URL safe to emit: http(s) only, no whitespace/control/surrogate chars
    ("" otherwise: a junk scheme from a provider/DVR image field is dropped, not emitted)."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        return ""
    return value if value.lower().startswith(("http://", "https://")) else ""

GZIP_MAGIC = b"\x1f\x8b"
DOWNLOAD_TIMEOUT = (15, 120)      # connect, read (seconds)
DOWNLOAD_LIMIT = 512 * 1024 * 1024   # overall byte cap on a guide download (see download())
GUIDE_MODES = ("xmltv", "both")

_refresh_lock = threading.Lock()


# ----------------------------------------------------------------------
# Small seams that tests replace
# ----------------------------------------------------------------------

def provider_xmltv_url(provider):
    """The XMLTV URL for a provider, from app.providers when it is available."""
    try:
        from app import providers
        return providers.xmltv_url(provider) or ""
    except (ImportError, AttributeError):
        # Providers module not ready: fall back to an explicitly configured URL.
        return (provider.get("xmltv_url") or "").strip()


def download(url, dest_path, user_agent=None, provider=None):
    """Stream `url` into `dest_path`. Raises on HTTP or network errors.

    A provider's guide is fetched through that provider's own path, the same way its panel and streams are: the
    guide is one of the addresses a provider sees, and reaching it from a different exit is exactly the split the
    egress setting exists to avoid. No provider (a standalone source) goes direct, as before.
    """
    import requests   # lazy so the module imports without it in minimal test setups

    headers = {"User-Agent": user_agent or __import__("app").USER_AGENT}
    proxies = None
    if provider:
        try:
            from app.providers import net
            proxies = net.proxies_for(provider.get("id"), kind=provider.get("type"))
        except Exception:  # noqa: BLE001 - a route lookup must never stop a guide refresh
            proxies = None
    with requests.get(url, headers=headers, stream=True, timeout=DOWNLOAD_TIMEOUT,
                      proxies=proxies) as response:
        response.raise_for_status()
        # Overall bounds, not just per-recv: a trickling or endless body otherwise holds the
        # refresh (and its lock) forever and fills the disk. Real guides are tens of MB.
        deadline = time.monotonic() + 900
        size = 0
        with open(dest_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=256 * 1024):
                if chunk:
                    size += len(chunk)
                    if size > DOWNLOAD_LIMIT:
                        raise OSError("guide download is larger than %d bytes; refusing it" % DOWNLOAD_LIMIT)
                    if time.monotonic() > deadline:
                        raise OSError("guide download took too long (overall deadline exceeded)")
                    f.write(chunk)


# ----------------------------------------------------------------------
# Paths and file helpers
# ----------------------------------------------------------------------

def guide_path(lineup_id):
    return os.path.join(guide.cache_dir(), f"xmltv-{guide.check_id(lineup_id, 'lineup id')}.xml")


def ids_path(provider_id):
    return os.path.join(guide.cache_dir(),
                        f"xmltv-ids-{guide.check_id(provider_id, 'provider id')}.json")


def _atomic_replace(tmp_path, final_path):
    with open(tmp_path, "rb+") as f:
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, final_path)


def _write_json_atomic(path, data):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=True)   # ascii: a surrogate id must not crash the strict UTF-8 write
        _atomic_replace(tmp, path)
    except BaseException:
        _unlink(tmp)
        raise


def _same_file(path, other):
    """True when two files already on disk hold identical bytes (chunked, so a whole guide is never
    read into memory at once). A missing or unreadable file is never the same."""
    try:
        if os.path.getsize(path) != os.path.getsize(other):
            return False
    except OSError:
        return False
    try:
        with open(path, "rb") as a, open(other, "rb") as b:
            while True:
                chunk_a, chunk_b = a.read(256 * 1024), b.read(256 * 1024)
                if chunk_a != chunk_b:
                    return False
                if not chunk_a:
                    return True
    except OSError:
        return False


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def load_ids(provider_id):
    """Cached picker list for a provider, or None if it was never fetched."""
    try:
        with open(ids_path(provider_id), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def open_source(path):
    """Open a downloaded XMLTV file as a binary stream, gunzipping by magic bytes."""
    with open(path, "rb") as f:
        magic = f.read(2)
    if magic == GZIP_MAGIC:
        return gzip.open(path, "rb")
    return open(path, "rb")


# ----------------------------------------------------------------------
# Planning: which provider ids feed which coax channels and lineups
# ----------------------------------------------------------------------

def _channel_provider(channel):
    """Provider whose XMLTV a channel uses: guide.xmltv_provider, else its first stream's."""
    g = channel.get("guide") or {}
    pid = (g.get("xmltv_provider") or "").strip()
    if not pid:
        streams = channel.get("streams") or []
        pid = (streams[0].get("provider") or "") if streams else ""
    return pid


def fastchannels_stations(config, streams, keep=None):
    """{station: (provider id, XMLTV id)} of the FastChannels streams with a Gracenote station, the first provider's
    first: FastChannels' native guide has their programs. A stream FastChannels flags (fc_state: DRM, inactive and so
    on) counts only for a station no other stream has. streams(provider id) gives a provider's streams, None without
    one; with keep(provider id, XMLTV id), only the streams it keeps count."""
    out, flagged = {}, {}
    for provider in config.get("providers") or []:
        if provider.get("type") != "fastchannels" or provider.get("enabled", True) is False:
            continue
        pid = str(provider.get("id"))
        for stream in streams(pid) or ():
            station, tvg_id = str(stream.get("station_id") or "").strip(), str(stream.get("tvg_id") or "").strip()
            if station and tvg_id and (keep is None or keep(pid, tvg_id)):
                (flagged if stream.get("fc_state") else out).setdefault(station, (pid, tvg_id))
    for station, pick in flagged.items():
        out.setdefault(station, pick)
    return out


def _catalog_streams(pid):
    from app.providers import catalog
    return (catalog.load(pid) or {}).get("streams")


def _listed_ids():
    """keep(provider id, XMLTV id) for fastchannels_stations: the id is among the channels the provider's guide listed
    at its last download (xmltv-ids-<id>.json, the list the Guide page's index comes from), or that guide was never
    read. A saved id the feed no longer has (a channel FastChannels dropped or disabled) would give no programs."""
    listed = {}

    def keep(pid, xmltv_id):
        if pid not in listed:
            data = load_ids(pid)
            channels = data.get("channels") if isinstance(data, dict) else None
            listed[pid] = None if not isinstance(channels, list) else {
                c.get("id") for c in channels if isinstance(c, dict)}
        return listed[pid] is None or xmltv_id in listed[pid]
    return keep


def build_plan(config, extra=None, routes=None, tv_excluded=None):
    """Work out what each provider must supply. A channel whose guide is not an XMLTV id the lineup uses takes
    FastChannels' programs for its station, when FastChannels has a channel with it. In a lineup that sends the station
    too, the source is registered in Channels DVR with Gracenote preferred (channels_dvr).

    Returns (needs, lineup_providers):
      needs: {provider_id: {xmltv_id: [coax channel id, ...]}}
      lineup_providers: {lineup_id: set of provider ids its guide depends on}
    FastChannels' programs for a station are a bonus: a lineup does not depend on them (a failed FastChannels leaves
    those channels without programs this round, not the lineup's old file), and extra, a dict when given, gets
    {provider_id: set of xmltv ids} of those only needed for them. routes, a dict when given, gets
    {(provider_id, xmltv_id, coax channel id): set of lineup ids that asked for it}: one channel can have its XMLTV
    id in one lineup and FastChannels' programs for its station in another, and each lineup gets only its own.
    tv_excluded, when given, gets the excluded ids per lineup for the event and fill passes. Only use
    cached TV numbers here because Settings also builds this plan.
    """
    from app.guide import output
    channels = {}
    for ch in config.get("channels") or []:
        try:
            channels[int(ch.get("id"))] = ch
        except (TypeError, ValueError):
            continue
    needs = {}
    lineup_providers = {}
    fallback = None
    own = set()         # (provider id, xmltv id) some channel's own guide needs
    bonus = set()       # ... and those only a station's FastChannels programs need
    for lineup in config.get("lineups") or []:
        deps = lineup_providers.setdefault(str(lineup.get("id")), set())
        excluded = output.tv_only_exclusions(config, lineup)
        if tv_excluded is not None:
            tv_excluded[str(lineup.get("id"))] = excluded
        # An xmltv or both lineup uses every channel's XMLTV id; otherwise the channel's own mode decides.
        lineup_wants_xmltv = lineup.get("guide") in GUIDE_MODES
        for cid in lineup.get("channels") or []:
            try:
                ch = channels.get(int(cid))
            except (TypeError, ValueError):
                continue
            if not ch or not ch.get("enabled", True) or str(ch["id"]) in excluded:
                continue
            g = ch.get("guide") or {}
            xmltv_id = (g.get("xmltv_id") or "").strip()
            is_own = (lineup_wants_xmltv or g.get("mode") in GUIDE_MODES) and xmltv_id
            if is_own:
                pid = _channel_provider(ch)
            else:
                if fallback is None:
                    # An id FastChannels' guide listed last time first; for a station with none (a channel new to its
                    # guide is not in the last list yet), any of its ids, or it waits a refresh for its programs.
                    fallback = fastchannels_stations(config, _catalog_streams)
                    fallback.update(fastchannels_stations(config, _catalog_streams, _listed_ids()))
                pid, xmltv_id = fallback.get((g.get("station_id") or "").strip(), ("", ""))
            if not pid or _is_event_channel(config, ch):
                continue    # an event channel's guide is coax's airing from its name, never the provider's programs
            if is_own:
                deps.add(pid)
                own.add((pid, xmltv_id))
            else:
                bonus.add((pid, xmltv_id))
            coax_ids = needs.setdefault(pid, {}).setdefault(xmltv_id, [])
            if int(ch["id"]) not in coax_ids:
                coax_ids.append(int(ch["id"]))
            if routes is not None:
                routes.setdefault((pid, xmltv_id, int(ch["id"])), set()).add(str(lineup.get("id")))
    if extra is not None:
        for pid, xmltv_id in bonus - own:
            extra.setdefault(pid, set()).add(xmltv_id)
    return needs, lineup_providers


def _is_event_channel(config, ch):
    from app.guide import output
    return output.source_only(config, ch)


# ----------------------------------------------------------------------
# Streaming parse
# ----------------------------------------------------------------------

class _GameRewriteError(Exception):
    """A game entry could not be built or written during the strict events rewrite."""


class _NotXmltv(ValueError):
    """The guide root is missing or has the wrong element name."""


class _DamagedFragment(OSError):
    """A previous write failed. Never copy the partial guide."""


def _write_error(exc):
    """Describe local I/O failures without including filenames or upstream data."""
    if isinstance(exc, _GameRewriteError):
        return "could not add games: " + _write_error(exc.__cause__)
    if isinstance(exc, (_DamagedFragment, _NotXmltv)):
        return str(exc)  # Our own messages, with no text from the file.
    if isinstance(exc, ET.ParseError):
        code = getattr(exc, "code", None)
        reason = expat.errors.messages.get(code) if isinstance(code, int) else None
        match getattr(exc, "position", None):
            case (int(line), int(column)):
                return f"{reason or 'invalid XML'} at line {line}, column {column}"
        return reason or "invalid XML"
    if isinstance(exc, OSError) and isinstance(exc.errno, int) and exc.errno in errno.errorcode:
        return os.strerror(exc.errno)
    return type(exc).__name__


def _error_trace(exc):
    """Location only. Exception text, source lines and file paths can include private data."""
    frames = traceback.walk_tb(exc.__traceback__)
    return " > ".join(f"{frame.f_globals.get('__name__', '?')}.{frame.f_code.co_name}:{line}"
                      for frame, line in frames)


@contextmanager
def _source_file(action):
    """Describe local file errors without changing network or decompression errors."""
    from app.guide import index
    try:
        yield
    except OSError as exc:
        if (index.is_http_error(exc) or isinstance(exc, gzip.BadGzipFile)
                or (exc.errno is None and exc.filename is None and exc.filename2 is None)):
            raise
        raise OSError(f"could not {action}: {_write_error(exc)}") from exc


class _LineupWriter:
    """Collects <channel> and <programme> fragments for one lineup in temp files."""

    def __init__(self, folder, lineup_id, tv_excluded=frozenset()):
        self.lineup_id = lineup_id
        self.damaged = False
        self.damage_reason = ""
        self.tv_excluded = tv_excluded
        self.channels = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder,
                                                    prefix=".tmp-ch-", suffix=".xml", delete=False)
        self.channels_path = self.channels.name
        try:
            self.programmes = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder,
                                                          prefix=".tmp-pr-", suffix=".xml", delete=False)
        except BaseException:
            try:
                self.channels.close()
            finally:
                _unlink(self.channels_path)
            raise
        self.programmes_path = self.programmes.name
        self.channel_count = 0
        self.programme_count = 0
        self.listed = set()        # coax channel ids with a <channel> element
        self.covered = set()       # coax channel ids with at least one program

    def finish(self, final_path):
        """Assemble the lineup file and move it into place atomically, unless it is already there byte for byte.

        An unchanged guide keeps its old file (and mtime): replacing it anyway would look like a fresh
        guide to every mtime-keyed consumer — the livetv programmes cache key, the live syncer's
        snapshot — and churn one more rebuild and provisioning out of a refresh that changed nothing.
        """
        if self.damaged:
            raise _DamagedFragment(self.damage_reason or "could not recover the partial lineup guide write")
        self.channels.close()
        self.programmes.close()
        folder = os.path.dirname(final_path)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-xmltv-", suffix=".xml")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
                out.write('<tv generator-info-name="coax">\n')
                for part in (self.channels_path, self.programmes_path):
                    with open(part, encoding="utf-8") as f:
                        shutil.copyfileobj(f, out)
                out.write("</tv>\n")
            if not _same_file(tmp, final_path):
                _atomic_replace(tmp, final_path)
            _unlink(tmp)      # already gone after os.replace; a no-op then
        except BaseException:
            _unlink(tmp)
            raise
        finally:
            self.discard()

    def stage_fragment(self, text, coax_id, *, programme):
        """A failed local write invalidates this stage. Keep parsing for the other lineups."""
        if self.damaged:
            return
        try:
            if programme:
                self.programmes.write(text)
                self.programme_count += 1
                self.covered.add(coax_id)
            else:
                self.channels.write(text)
                self.channel_count += 1
                self.listed.add(coax_id)
        except OSError as exc:
            self.damaged = True
            self.damage_reason = _write_error(exc)

    def absorb(self, stage):
        """Append a staging writer's fragments (one source's, read to its end) and its counts; discards the stage.
        A copy failure midway (disk full) truncates both fragments back to the pre-absorb
        positions before re-raising: a partial fragment must never reach finish()."""
        try:
            if stage.damaged:
                raise _DamagedFragment("incomplete guide fragment from staging: " + stage.damage_reason)
            try:
                stage.channels.close()
                stage.programmes.close()
            except OSError:
                stage.damaged = True
                raise
            with self._append():
                for part, out in ((stage.channels_path, self.channels), (stage.programmes_path, self.programmes)):
                    with open(part, encoding="utf-8") as f:
                        shutil.copyfileobj(f, out)
            self.channel_count += stage.channel_count
            self.programme_count += stage.programme_count
            self.listed |= stage.listed
            self.covered |= stage.covered
        finally:
            stage.discard()

    def checkpoint(self):
        """Fragment positions and counts before appending a source or a single channel."""
        return (self.channels.tell(), self.programmes.tell(), self.channel_count, self.programme_count)

    @contextmanager
    def _append(self, coax_id=None):
        """Allow publication only after a complete write or a complete rollback.

        Both tell and seek can flush buffered writes and fail on a full disk.
        A staged source updates its channel sets only after the copy succeeds.
        """
        if self.damaged:
            raise _DamagedFragment("lineup guide fragment is damaged")
        unlist = coax_id is not None and coax_id not in self.listed
        self.damaged = True
        mark = self.checkpoint()
        try:
            yield
        except Exception:
            cpos, ppos, self.channel_count, self.programme_count = mark
            self.channels.seek(cpos)
            self.channels.truncate(cpos)
            self.programmes.seek(ppos)
            self.programmes.truncate(ppos)
            if unlist:
                self.listed.discard(coax_id)
            self.damaged = False
            raise
        self.damaged = False

    def fill_channel(self, coax_id, ch, lines, source):
        """Write one optional schedule. A failed rollback disqualifies only this lineup."""
        if self.damaged:
            return False
        try:
            with self._append(coax_id):
                if coax_id not in self.listed:
                    _add_channel(self, coax_id, ch)
                for line in lines:
                    self.programmes.write(line)
                    self.programme_count += 1
        except Exception as exc:  # noqa: BLE001 - a failed write leaves this channel whole or not at all
            reason = _write_error(exc)
            if self.damaged:
                self.damage_reason = "could not recover the partial lineup fill: " + reason
            log.warning("%s listings not added for channel %s (%s) in lineup %s: %s",
                        source, coax_id, ch.get("name"), self.lineup_id, reason)
            return False
        self.covered.add(coax_id)
        return True

    def discard(self):
        for f in (self.channels, self.programmes):
            if not f.closed:
                try:
                    f.close()
                except OSError as exc:
                    log.warning("Could not close discarded guide fragment: %s", _write_error(exc))
        _unlink(self.channels_path)
        _unlink(self.programmes_path)


def _scrub_icons(elem):
    """Every <icon> under elem through _icon_url: a valid src is rewritten clean, an invalid one drops the element."""
    for parent in list(elem.iter()):
        for child in list(parent):
            if child.tag == "icon":
                clean = _icon_url(child.get("src") or "")
                if clean:
                    child.set("src", _xml_text(clean))
                else:
                    parent.remove(child)


def _serialize(elem, coax_id, attribute):
    """Copy of a top-level element with its channel reference renamed to coax-<id>."""
    elem.set(attribute, f"coax-{coax_id}")
    _scrub_icons(elem)
    elem.tail = "\n"
    return "  " + ET.tostring(elem, encoding="unicode")


def parse_source(stream, wanted, route, sink=None):
    """Stream one XMLTV document.

    wanted: {xmltv_id: [coax channel id, ...]}
    route:  {(xmltv_id, coax channel id): [_LineupWriter, ...]}, the lineups that asked for that id on that channel
    Returns (available, found) where available is the picker list
    [{"id", "names", "icon"}] and found is the set of wanted xmltv ids seen.
    sink: an optional app.guide.index.Sink; it sees every top-level element before _serialize renames it.
    """
    available, seen_ids, found = [], {}, set()
    depth = 0
    root = None
    for event, elem in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            if root is None:
                root = elem
            depth += 1
            continue
        depth -= 1
        if depth != 1:
            continue   # only top-level <channel> and <programme> matter
        if sink is not None and elem.tag in ("channel", "programme"):
            sink.element(elem)
        if elem.tag == "channel":
            xid = elem.get("id") or ""
            if xid:
                names = [(n.text or "").strip() for n in elem.findall("display-name")]
                names = [n for n in names if n]
                if xid not in seen_ids:
                    icon = elem.find("icon")
                    seen_ids[xid] = {"id": xid, "names": names,
                                     "icon": _icon_url(icon.get("src", "") if icon is not None else "")}
                    available.append(seen_ids[xid])
                else:
                    have = seen_ids[xid]["names"]
                    have.extend(n for n in names if n not in have)
            if xid in wanted:
                found.add(xid)
                for coax_id in wanted[xid]:
                    text = _serialize(elem, coax_id, "id")
                    for writer in route.get((xid, coax_id), ()):
                        writer.stage_fragment(text, coax_id, programme=False)
        elif elem.tag == "programme":
            xid = elem.get("channel") or ""
            if xid in wanted:
                for coax_id in wanted[xid]:
                    text = _serialize(elem, coax_id, "channel")
                    for writer in route.get((xid, coax_id), ()):
                        writer.stage_fragment(text, coax_id, programme=True)
        # Free the element and drop it from the root so memory stays bounded.
        elem.clear()
        if root is not None:
            root.clear()
    if root is None or root.tag != "tv":
        raise _NotXmltv("not an XMLTV document (root element is not <tv>)")
    return available, found


# ----------------------------------------------------------------------
# Refresh
# ----------------------------------------------------------------------

def refresh(config, wait=True):
    """Refresh every lineup's XMLTV file and the per-provider picker caches.

    Never raises for provider problems. Returns a summary:
      {"providers": {pid: {"ok": bool, "error": str, "channels": n, "missing": [ids]}},
       "lineups": {lineup_id: {"ok": bool, "error": str, "channels": n, "programmes": n}},
       "finished_at": iso}
    Without wait it returns when the lineup files are in place, and the search indexes are built in a thread.
    """
    from app.guide import index
    sinks, good = [], []        # sinks: (provider id, search index) of each source read to its end
    try:
        with _refresh_lock:
            summary, failed = _refresh(config, sinks)
            good = [sink for pid, sink in sinks if pid not in failed]
            index.hand_over(good)
    finally:
        for _, sink in sinks:
            if sink not in good:
                sink.discard()
    # After the lineup files and without the lock: refresh_events and the next refresh do not wait for the search.
    if good and not wait:
        try:
            threading.Thread(target=index.commit_all, args=(good,), name="guide-index-build", daemon=True).start()
            _match_plex(config)
            _fill_zap2it(config)
            return summary
        except RuntimeError as e:
            log.warning("no thread for the search index, the refresh waits for it: %s", e)
    index.commit_all(good)
    _match_plex(config)
    _fill_zap2it(config)
    return summary


def _match_plex(config):
    """Start the job that finds the channels' Plex stations (app.guide.plexjob), while plex_guide is switched on. It
    reads the channels' own programs from the search indexes; one still being built is read at the next refresh."""
    if (config.get("plex_guide") or {}).get("enabled"):
        try:
            from app.guide import plexjob
            plexjob.run_later(config)
        except Exception:  # noqa: BLE001 - a bonus: never fails a refresh
            log.exception("Plex matching not started")


def _fill_zap2it(config):
    """Download the zap2it lineups that are due, in the background; the guide is rebuilt when they are in."""
    try:
        from app.guide import zap2it
        from app.providers import scheduler
        zap2it.fill_later(config, scheduler.request_guide)
    except Exception:  # noqa: BLE001 - a bonus: never fails a refresh
        log.exception("zap2it fill not started")


def _refresh(config, sinks):
    """(the summary, the ids of the sources that failed). Adds to sinks."""
    from app.guide import output
    folder = guide.cache_dir()
    os.makedirs(folder, exist_ok=True)
    bonus, routes, tv_excluded = {}, {}, {}
    output.prepare_tv_numbers(config)
    needs, lineup_providers = build_plan(config, bonus, routes, tv_excluded)
    summary = {"providers": {}, "lineups": {}, "finished_at": ""}

    writers = {}
    fragment_failures = {}   # lineup id -> safe reason a required fragment could not be created or copied
    for lineup_id in lineup_providers:
        try:
            guide.check_id(lineup_id, "lineup id")
        except ValueError as e:
            summary["lineups"][lineup_id] = {"ok": False, "error": str(e)}
            continue
        try:
            writers[lineup_id] = _LineupWriter(folder, lineup_id, tv_excluded[lineup_id])
        except OSError as exc:
            fragment_failures[lineup_id] = "could not create guide fragments: " + _write_error(exc)

    failed = set()
    try:
        sources = list(config.get("providers") or [])
        for src in config.get("xmltv_sources") or []:
            # A standalone guide feed behaves like a provider that only has an XMLTV URL.
            entry = {"id": src.get("id"), "name": src.get("name"), "type": "m3u",
                     "xmltv_url": src.get("url") or "", "lines": []}
            if isinstance(src.get("plex"), dict):
                # Plex's guide: not downloaded, written by app.guide.plexguide from the stations in use
                from app.guide import plexguide
                entry.update(plex=src["plex"], plex_token=plexguide.account_token(),
                             xmltv_url=plexguide.address(src["plex"], needs.get(str(src.get("id")), {}),
                                                         str(src.get("id") or "")))
            sources.append(entry)
        for provider in sources:
            pid = str(provider.get("id") or "")
            result = {"ok": False, "error": "", "channels": 0, "missing": []}
            summary["providers"][pid] = result
            try:
                guide.check_id(pid, "provider id")
                off = provider.get("enabled", True) is False
                url = "" if off else provider_xmltv_url(provider)
                if not url:
                    # Nothing to fetch (no URL, or the provider is switched off): its channels have no XMLTV guide,
                    # but the rest of the lineup still does.
                    why = "switched off" if off else "no XMLTV URL"
                    result.update(ok=True, error=why, missing=sorted(set(needs.get(pid, {})) - bonus.get(pid, set())))
                    if result["missing"]:
                        # a provider switched off on purpose is not a problem worth a warning
                        log.log(logging.INFO if off else logging.WARNING,
                                "provider %s: %s; %d channels using it get no XMLTV guide",
                                pid, why, len(result["missing"]))
                    continue
                wanted = needs.get(pid, {})
                # Each source writes into its own staging files, added to the lineups only once it is read to its end:
                # a parse that fails partway leaves nothing behind, so a bonus source (FastChannels' programs for a
                # station) never holds back a lineup, and one the lineup depends on keeps its old file (failed below).
                by_lineup = {}
                for xid, coax_ids in wanted.items():
                    for coax_id in coax_ids:
                        for lineup_id in routes.get((pid, xid, coax_id), ()):
                            if lineup_id in writers and lineup_id not in fragment_failures:
                                by_lineup.setdefault(lineup_id, []).append((xid, coax_id))
                stages = {}
                route = {}
                try:
                    for lineup_id, keys in by_lineup.items():
                        try:
                            stage = stages[lineup_id] = _LineupWriter(folder, lineup_id)
                        except OSError as exc:
                            reason = _write_error(exc)
                            if pid in lineup_providers[lineup_id]:
                                fragment_failures[lineup_id] = f"could not stage {pid}: {reason}"
                            else:
                                log.warning("Could not stage guide from provider %s for lineup %s: %s", pid, lineup_id, reason)
                            continue
                        for key in keys:
                            route.setdefault(key, []).append(stage)
                    available, found = _fetch_and_parse(url, provider, wanted, route, folder, sinks)
                    for lineup_id, stage in stages.items():
                        if stage.damage_reason:
                            continue  # reported in finally, even if parsing also failed
                        # The source was read successfully. A local copy failure belongs to
                        # one lineup, and a rolled-back bonus source can simply be omitted.
                        writer = writers[lineup_id]
                        try:
                            writer.absorb(stage)
                        except Exception as exc:
                            action = "stage" if stage.damaged else "copy"
                            reason = _write_error(exc)
                            if writer.damaged or pid in lineup_providers[lineup_id]:
                                fragment_failures[lineup_id] = f"could not {action} {pid}: {reason}"
                            else:
                                log.warning("Could not %s provider %s into lineup %s: %s", action, pid, lineup_id, reason)
                finally:
                    for lineup_id, stage in stages.items():
                        stage.discard()
                        if stage.damage_reason:
                            reason = "incomplete guide fragment from staging: " + stage.damage_reason
                            if pid in lineup_providers[lineup_id]:
                                fragment_failures[lineup_id] = f"could not stage {pid}: {reason}"
                            else:
                                log.warning("Could not stage provider %s into lineup %s: %s", pid, lineup_id, reason)
                with _source_file("save the XMLTV channel list"):
                    _write_json_atomic(ids_path(pid), {
                        "provider": pid,
                        "fetched_at": _now(),
                        "channels": sorted(available, key=lambda c: c["id"].lower()),
                    })
                # A station's FastChannels programs are a bonus: one FastChannels has none for is not missing.
                result.update(ok=True, channels=len(available),
                              missing=sorted(set(wanted) - found - bonus.get(pid, set())))
                if result["missing"]:
                    log.warning("XMLTV for provider %s lacks %d channel ids: %s", pid,
                                len(result["missing"]), ", ".join(result["missing"][:10]))
            except Exception as e:   # one provider never stops the others
                from app.guide import index
                if isinstance(e, (gzip.BadGzipFile, EOFError, zlib.error)):
                    result["error"] = "invalid or truncated compressed XMLTV guide"
                elif isinstance(e, ET.ParseError):
                    result["error"] = _write_error(e)
                else:
                    result["error"] = index.error_text(e)
                log.warning("XMLTV refresh failed for provider %s: %s", pid, result["error"])
                index.note(f"xmltv-{pid}", result["error"])
                failed.add(pid)

        # A provider a lineup needs but that is not configured counts as failed too.
        configured = set(summary["providers"])
        for lineup_id, deps in lineup_providers.items():
            failed |= {pid for pid in deps if pid not in configured}

        from app.guide import events, schedule
        schedule.refresh(config)    # team schedules: the only place they are fetched, before the entries read them
        # Channels DVR's guide, read at most once for every lineup; a scoreboard day read in the last 2 hours from disk
        event_guide = events.Guide(config, espn=events.Espn(fresh=events.RESOLVE_RETRY))
        events.resolve(config, guide=event_guide)   # slot names to real games, before the entries read them
        written = {}
        for lineup_id in lineup_providers:
            if lineup_id in summary["lineups"]:  # invalid id
                continue
            errors = [fragment_failures[lineup_id]] if lineup_id in fragment_failures else []
            for pid in sorted(lineup_providers[lineup_id] & failed):
                reason = summary["providers"].get(pid, {}).get("error") or "not configured"
                errors.append(f"{pid}: {reason}")
            if errors:
                reason = "guide not updated: " + "; ".join(errors)
                log.warning("XMLTV for lineup %s: %s", lineup_id, reason)
                if lineup_id in writers:
                    writers[lineup_id].discard()
                summary["lineups"][lineup_id] = {"ok": False, "error": reason}
                continue
            writer = writers[lineup_id]
            try:
                action = "add events"
                _add_events(config, lineup_id, writer, event_guide)
                action = "add games"
                _add_games(config, lineup_id, writer)
            except Exception as e:  # noqa: BLE001 - one lineup's bad write discards only its own guide
                reason = f"guide not updated: could not {action}: {_write_error(e)}"
                log.warning("XMLTV for lineup %s: %s (%s)", lineup_id, reason, _error_trace(e))
                writer.discard()
                summary["lineups"][lineup_id] = {"ok": False, "error": reason}
                continue
            written[lineup_id] = writer
        # Fill gaps only in lineups being written. The local DVR index is the last resort.
        _add_zap2it(config, written)
        _add_plex(config, written)
        from app.guide import dvrguide
        with dvrguide.xmltv_publication(config, lineup_providers) as waiting:
            gaps = _fill_empty_stations(config, written)
            for lineup_id, writer in written.items():
                try:
                    writer.finish(guide_path(lineup_id))
                    if gaps is not None:
                        if lineup_id in gaps:
                            waiting[lineup_id] = gaps[lineup_id]
                        else:
                            waiting.pop(lineup_id, None)
                    summary["lineups"][lineup_id] = {
                        "ok": True, "error": "", "channels": writer.channel_count,
                        "programmes": writer.programme_count}
                except Exception as e:
                    reason = "guide not updated: could not publish XMLTV: " + _write_error(e)
                    log.warning("Could not write XMLTV for lineup %s: %s (%s)", lineup_id, reason, _error_trace(e))
                    summary["lineups"][lineup_id] = {"ok": False, "error": reason}
    finally:
        for writer in writers.values():
            writer.discard()
    summary["finished_at"] = _now()
    return summary, failed


def _add_channel(writer, coax_id, ch):
    """The <channel> element of a channel only a fill has programs for."""
    if coax_id in writer.listed:
        return
    elem = ET.Element("channel", {"id": ""})
    ET.SubElement(elem, "display-name").text = _xml_text(ch.get("name"))
    if _icon_url(ch.get("logo")):
        ET.SubElement(elem, "icon", {"src": _xml_text(_icon_url(ch.get("logo")))})
    writer.channels.write(_serialize(elem, coax_id, "id"))
    writer.channel_count += 1
    writer.listed.add(coax_id)


def _add_zap2it(config, writers):
    """The zap2it listings (Settings > Guide) for a channel with a station that got no programs from any other guide
    in a lineup. A bonus: a channel is written whole or not at all, and a failure changes no lineup."""
    from app.guide import zap2it
    if not zap2it.lineups(config):
        return
    try:
        listed = zap2it.listings(config)
        channels = {str(ch.get("id")): ch for ch in config.get("channels") or []}
        for lineup in config.get("lineups") or []:
            writer = writers.get(str(lineup.get("id")))
            if writer is None:
                continue
            for cid in lineup.get("channels") or []:
                if str(cid) in writer.tv_excluded:
                    continue
                ch = channels.get(str(cid))
                if not ch or not ch.get("enabled", True) or _is_event_channel(config, ch):
                    continue
                events = listed.get(str((ch.get("guide") or {}).get("station_id") or "").strip())
                try:
                    coax_id = int(cid)
                except (TypeError, ValueError):
                    continue
                if not events or coax_id in writer.covered:
                    continue
                try:    # all of the channel is built before any of it is written
                    lines = [_serialize(e, coax_id, "channel") for e in map(zap2it.programme_xml, events)
                             if e is not None]
                except Exception as e:  # noqa: BLE001
                    log.warning("zap2it listings of %s not added: %s", ch.get("name"), type(e).__name__)
                    continue
                if not lines:
                    continue
                writer.fill_channel(coax_id, ch, lines, "zap2it")
    except Exception as e:  # noqa: BLE001
        log.warning("zap2it guide not added: %s", type(e).__name__)


def _add_plex(config, writers):
    """Plex's guide as an enrichment (the plex_guide setting, opt in): a channel that got no programs from its own
    guide in a lineup, and has a Plex station (guide.plex_key), gets that station's. Run after every source was
    parsed, so "no programs" is known, and after the event airings (a channel with one keeps it). Only today is read
    here; the other days are read afterwards (fill_later) and the guide is then rebuilt. A bonus like FastChannels'
    programs for a station: Plex failing changes no lineup."""
    if not (config.get("plex_guide") or {}).get("enabled"):
        return
    channels = {}
    for ch in config.get("channels") or []:
        try:
            channels[int(ch.get("id"))] = ch
        except (TypeError, ValueError):
            continue
    from app.guide import plexjob
    found = None
    wants = {}      # grid key: [(coax channel id, channel, writer)]
    for lineup in config.get("lineups") or []:
        writer = writers.get(str(lineup.get("id")))
        if writer is None:
            continue
        for cid in lineup.get("channels") or []:
            if str(cid) in writer.tv_excluded:
                continue
            try:
                ch = channels.get(int(cid))
            except (TypeError, ValueError):
                continue
            if found is None:
                found = plexjob.load()      # what the matching job found; a station set by hand wins
            key = plexjob.station_of(ch, found) if ch else ""
            if not key or not ch.get("enabled", True) or int(cid) in writer.covered or _is_event_channel(config, ch):
                continue
            users = wants.setdefault(key, [])
            if not any(c == int(cid) and w is writer for c, _, w in users):
                users.append((int(cid), ch, writer))
    if not wants:
        return
    from app.guide import plexguide
    try:
        listed, left = plexguide.listings(wants)
        for key, users in wants.items():
            programs = listed.get(key) or []
            for coax_id, ch, writer in users:
                if not programs:
                    continue
                lines = (_serialize(plexguide.programme_xml(key, p), coax_id, "channel") for p in programs)
                writer.fill_channel(coax_id, ch, lines, "Plex")   # whole or not at all, as for zap2it
        if left:
            plexguide.fill_later({"id": plexguide.ENRICH}, list(wants), _plex_filled)
    except Exception as e:  # noqa: BLE001 - a bonus: never the reason a lineup is not written
        log.warning("Plex guide not added: %s", type(e).__name__)


def stamp(ts):
    """XMLTV timestamp: YYYYMMDDHHMMSS +0000."""
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))


def index_programme(p, xmltv_channel_id, *, dvr_fill=False):
    """Serialize one indexed programme. A DVR fill has Gracenote ids even without season numbers."""
    from app.guide import index

    attrs = {
        "start": stamp(p.start),
        "stop": stamp(p.stop),
        "channel": xmltv_channel_id,
    }
    elem = ET.Element("programme", attrs)

    ET.SubElement(elem, "title").text = _xml_text(p.title)

    if p.subtitle:
        ET.SubElement(elem, "sub-title").text = _xml_text(p.subtitle)

    if p.desc:
        ET.SubElement(elem, "desc").text = _xml_text(p.desc)

    if dvr_fill:
        for genre in p.genres.splitlines():
            ET.SubElement(elem, "category").text = _xml_text(genre)

    if _icon_url(p.image):
        ET.SubElement(elem, "icon", {"src": _xml_text(_icon_url(p.image))})

    # Episode numbers.
    # episode format: "season.episode" (1-based, either part may be absent → "").
    if p.episode:
        parts = p.episode.split(".", 1)
        raw_season = parts[0] if parts else ""
        raw_ep = parts[1] if len(parts) > 1 else ""

        has_season = raw_season.isascii() and raw_season.isdecimal() and len(raw_season) <= 9 \
            and int(raw_season) > 0   # season 0 (S00 specials) has no xmltv_ns season part
        has_episode = raw_ep.isascii() and raw_ep.isdecimal() and len(raw_ep) <= 9 \
            and int(raw_ep) > 0   # episode 0 would emit a -1 index the reader then drops

        if has_season or has_episode:
            # xmltv_ns: 0-based, "season.episode." with blanks for unknowns.
            ns_season = str(int(raw_season) - 1) if has_season else ""
            ns_ep = str(int(raw_ep) - 1) if has_episode else ""
            ET.SubElement(elem, "episode-num", {"system": "xmltv_ns"}).text = f"{ns_season}.{ns_ep}."

            # onscreen: S02E05 or E05.
            if has_season and has_episode:
                onscreen = "S%02dE%02d" % (int(raw_season), int(raw_ep))
            elif has_episode:
                onscreen = "E%02d" % int(raw_ep)
            else:
                onscreen = None
            if onscreen:
                ET.SubElement(elem, "episode-num", {"system": "onscreen"}).text = onscreen

    if (p.episode or dvr_fill) and index.one_program_id(p.program_id):
        ET.SubElement(elem, "episode-num", {"system": "dd_progid"}).text = _xml_text(p.program_id)
    return elem


def _fill_empty_stations(config, writers):
    """A guide may declare a station without giving any programs. Only fill those declarations.
    The DVR index keeps episode and movie ids only for Gracenote airings, so an XMLTV program
    sent to the DVR can never feed back into this file. Return missing stations by lineup,
    or None if the channel list could not be built and the previous gaps should be kept."""
    from app.guide import dvrguide
    try:
        channels = {str(ch["id"]): ch for ch in config.get("channels") or []}
        wants = {}
        for writer in writers.values():
            for cid in sorted(writer.listed - writer.covered):
                ch = channels.get(str(cid))
                if not ch or not ch.get("enabled", True) or str(cid) in writer.tv_excluded:
                    continue
                g = ch.get("guide") or {}
                station = str(g.get("station_id") or "").strip()
                if station and g.get("mode") == "gracenote" and not _is_event_channel(config, ch):
                    wants.setdefault(station, []).append((cid, writer))
        try:
            schedules = dvrguide.schedules_for_xmltv(config, wants)
        except Exception as exc:  # noqa: BLE001 - every wanted station still needs a later fill
            log.warning("DVR station lookup failed: %s", type(exc).__name__)
            schedules = {}
        gaps = {}
        for station in wants.keys() - schedules.keys():
            for _, writer in wants[station]:
                gaps.setdefault(writer.lineup_id, set()).add(station)
        for station, programs in schedules.items():
            for cid, writer in wants[station]:
                lines = (_serialize(index_programme(p, f"coax-{cid}", dvr_fill=True), cid, "channel")
                         for p in programs)
                if not writer.fill_channel(cid, channels[str(cid)], lines, "DVR"):
                    gaps.setdefault(writer.lineup_id, set()).add(station)
        return gaps
    except Exception as exc:  # noqa: BLE001 - this optional fill cannot hold up a lineup
        log.warning("DVR listings not added: %s", type(exc).__name__)


def _add_events(config, lineup_id, writer, event_guide=None):
    """Airings read from event channels' stream names (app.guide.events): channels outside an event group with
    no guide of their own or whose XMLTV id got no programs (slot and team channels are left out). A failure
    leaves them out and keeps the rest of the guide."""
    from app.guide import events
    try:
        channels, programs = events.entries(config, lineup_id, covered=writer.covered, listed=writer.listed,
                                            guide=event_guide, tv_excluded=writer.tv_excluded)
    except Exception:  # noqa: BLE001
        log.exception("event guide entries for lineup %s failed", lineup_id)
        return
    # A slot or team channel is in no output (output.source_only): no <channel> and no programs for it.
    hidden = {"coax-%s" % ch.get("id") for ch in config.get("channels") or [] if _is_event_channel(config, ch)}
    channels = [c for c in channels if c.get("id") not in hidden]
    programs = [p for p in programs if p.get("channel") not in hidden]
    _written_ch = _written_pr = 0
    _failed_ch = set()
    _written_pr_cids = set()
    for elem, out in [(c, writer.channels) for c in channels] + [(p, writer.programmes) for p in programs]:
        elem.tail = "\n"
        if out is writer.programmes and elem.get("channel") in _failed_ch:
            continue   # its <channel> never landed: an orphan programme would reference nothing
        try:
            text = ET.tostring(elem, encoding="unicode")
        except Exception:  # noqa: BLE001 - one bad element must not abort the whole lineup guide
            log.exception("event guide element for lineup %s could not be written; skipped", lineup_id)
            if out is writer.channels:
                _failed_ch.add(elem.get("id"))
            continue
        try:
            out.write("  " + text)
        except Exception:  # noqa: BLE001 - a failed write aborts this writer's publish downstream
            if out is writer.channels:
                _failed_ch.add(elem.get("id"))
            raise
        if out is writer.channels:
            _written_ch += 1
            _cid = str(elem.get("id") or "")
            if _cid.startswith("coax-") and _cid[5:].isascii() and _cid[5:].isdecimal() \
                    and len(_cid[5:]) <= 18:
                writer.listed.add(int(_cid[5:]))   # dedup for later fills, as parse_source does
        else:
            _written_pr += 1
            _written_pr_cids.add(elem.get("channel"))
    writer.channel_count += _written_ch
    writer.programme_count += _written_pr
    for cid in _written_pr_cids:    # only programmes actually written mark their channel covered
        cid = str(cid or "")
        if cid.startswith("coax-") and cid[5:].isascii() and cid[5:].isdecimal() \
                and len(cid[5:]) <= 18:
            writer.covered.add(int(cid[5:]))


SPORT_CATEGORY = {"Unamerican Football": "Soccer"}   # the sports index's label, as guides name the genre


def _upcoming_name(game, name):
    from app.sports.common import league_label
    label = league_label(game)
    if name == (game.get("league") or {}).get("name"):
        return name
    if not label or not name or re.match(re.escape(label) + r"(?=\W|$)", name, re.I):
        return name
    return "%s - %s" % (label, name)


def _countdown(seconds):
    """How long until a game, in words ("2h 15m", "3d 2h", "45m"), for an Upcoming title: the channel appears
    24 hours ahead, so days count down too. Whole minutes, never negative."""
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = seconds // 60
    if days:
        return "%dd %dh" % (days, hours) if hours else "%dd" % days
    if hours:
        return "%dh %02dm" % (hours, minutes) if minutes else "%dh" % hours
    return "%dm" % minutes


def game_entries(config, lineup_id, now=None):
    """XMLTV channel and program elements of the live game channels a lineup lists (output.games): (channels,
    programs). From the channel's start, 24 hours ahead, to the game an Upcoming program (it says when the game
    starts, in coax's zone, and that the stream opens then: a source may answer 503 until the start), then the game
    itself, or each part of a fight card as its own program (D7), to the channel's end."""
    from app.guide import events, output
    from app.sports import channels as games, guide as sports
    lineup = output.find_lineup(config, lineup_id)
    if lineup is None or not output.carries_games(lineup) or output.lineup_direct_hls(config, lineup_id):
        return [], []   # an all-HLS lineup carries no games in its playlist (games() agrees)
    zone = events._zone(config)
    when = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc)  # noqa: E731
    chans, programs = [], []
    for ch in games.channels(config, now):
        g, cid, logo = ch["game"], "game-%d" % ch["game_number"], ch.get("logo") or ""
        elem = ET.Element("channel", {"id": "coax-" + cid})
        events._text(elem, "display-name", ch.get("name") or "")
        if _icon_url(logo):
            events._text(elem, "icon", None, src=_icon_url(logo))
        chans.append(elem)
        league = (g.get("league") or {}).get("name") or ch.get("name") or ""
        cats = [c for c in ("Sports event", SPORT_CATEGORY.get(g.get("sport"), g.get("sport"))) if c]
        start = g.get("start") or 0
        kickoff = when(start).astimezone(zone).strftime("%a %b %-d, %-I:%M %p")
        sides = [t["name"] for t in g.get("teams") or [] if t.get("name")]
        teams = " v ".join(reversed(sides)) if len(sides) == 2 else ""   # [away, home]: home first
        about = "%s, %s." % (teams, league) if teams else "%s." % (ch.get("name") or league)
        info = g.get("info") or {}      # an enricher's (app.sports.plugins): Gracenote's description and picture
        if info.get("desc"):
            about = "%s %s" % (about, info["desc"]) if teams else info["desc"]
        picture = info.get("image") or logo
        parts = sorted(g.get("parts") or [{"key": g.get("key"), "start": start}], key=lambda p: p["start"])
        matchup = teams
        if g.get("sport") == "Combat" and not teams and len(parts) == 1:
            matchup = events.fight_subtitle(ch.get("name") or "", info.get("desc") or "")
        # Title-only guide cells can truncate the end, so put the matchup before the countdown.
        # Its sports grid can show the subtitle alone. Keep both teams in both fields so neither view
        # reads only "National Basketball Association". The description keeps the league. Without two
        # named teams, use the event or card part's title, which may itself name both sides.
        soon_title = "Starts in %s · %s" % (_countdown(start - (now or time.time())), kickoff)
        upcoming = matchup or ch.get("name") or league
        if upcoming:
            soon_title = "%s · %s" % (_upcoming_name(g, upcoming), soon_title)
        soon = events._program(cid, when(start - sports.AHEAD), when(start), soon_title,
                               "Starts %s. The stream opens at the start; until then this channel may show "
                               "nothing. %s" % (kickoff, about), picture)
        events._text(soon, "sub-title", upcoming, lang="en")
        programs.append(events._order(soon))
        for i, part in enumerate(parts):
            stop = parts[i + 1]["start"] if i + 1 < len(parts) else g.get("end") or start
            if stop <= part["start"]:
                continue
            name = (part.get("title") or ch.get("name") or "") if len(parts) > 1 else ch.get("name") or ""
            part_info = part.get("info") or {}
            part_desc = part_info.get("desc") or (name if len(parts) > 1 else about)
            elem = events._program(cid, when(part["start"]), when(stop), name, part_desc,
                                   part_info.get("image") or picture)
            subtitle = part.get("title") if len(parts) > 1 else ""
            events._text(elem, "sub-title", subtitle or matchup or name or league, lang="en")
            for cat in cats:
                events._text(elem, "category", cat, lang="en")
            events._text(elem, "episode-num", "episode/" + str(part.get("key") or g.get("key")), system="coax")
            events._text(elem, "live", None)
            events._text(elem, "new", None)
            programs.append(events._order(elem))
    return chans, programs


def _add_games(config, lineup_id, writer, strict=False):
    """The game channels' elements (game_entries) into a lineup's writer. A failure leaves them out and keeps the
    rest of the guide, or with strict raises (the caller then keeps the old file)."""
    try:
        chans, programs = game_entries(config, lineup_id)
    except Exception:  # noqa: BLE001
        if strict:
            raise
        log.exception("game channel guide entries for lineup %s failed", lineup_id)
        return
    _written_ch = _written_pr = 0
    _failed_ch = set()
    for elem, out in [(c, writer.channels) for c in chans] + [(p, writer.programmes) for p in programs]:
        elem.tail = "\n"
        if out is writer.programmes and elem.get("channel") in _failed_ch:
            continue   # its <channel> never landed: skip the orphan programme too
        try:
            text = ET.tostring(elem, encoding="unicode")
        except Exception:  # noqa: BLE001 - strict callers keep their old file; others skip the one bad element
            if strict:
                raise
            log.exception("game guide element for lineup %s could not be written; skipped", lineup_id)
            if out is writer.channels:
                _failed_ch.add(elem.get("id"))
            continue
        out.write("  " + text)   # write errors abort this writer (no partial fragment is published)
        if out is writer.channels:
            _written_ch += 1
        else:
            _written_pr += 1
    writer.channel_count += _written_ch
    writer.programme_count += _written_pr


def refresh_events(config):
    """Rebuild the game channels' part of every lineup's XMLTV file without downloading anything: each existing
    file is read back, the game channels' <channel> and <programme> elements (coax-game-<n>) are dropped, fresh
    ones (game_entries) are added, and stale entries for event sources and excluded TV-lineup only channels
    are dropped. Everything else is kept as written. A lineup with no file yet waits for the next full refresh.
    Never raises for one lineup's problem; a failure keeps its old file.

    Returns {"lineups": {lineup_id: {"ok": bool, "programmes": n}}} (n counts every programme in the file;
    "error" is added on failure)."""
    with _refresh_lock:
        summary = {"lineups": {}}
        for lineup in config.get("lineups") or []:
            lineup_id = str(lineup.get("id"))
            try:
                path = guide_path(lineup_id)
            except ValueError:
                continue
            if not os.path.exists(path):
                continue
            try:
                summary["lineups"][lineup_id] = {"ok": True, "programmes": _rewrite_events(config, lineup_id, path)}
            except Exception as e:  # noqa: BLE001 - one lineup never stops the others; its old file stays
                reason = "guide not updated: could not rewrite events: " + _write_error(e)
                cause = e.__cause__ if isinstance(e, _GameRewriteError) else e
                log.warning("XMLTV events for lineup %s: %s (%s)", lineup_id, reason, _error_trace(cause))
                summary["lineups"][lineup_id] = {"ok": False, "programmes": 0, "error": reason}
        return summary


def _rewrite_events(config, lineup_id, path):
    """Copy the lineup's file without its game channels' elements (and a slot or team channel's, from an older
    file), add the game channels' fresh ones, replace it atomically. Returns the number of programmes written."""
    from app.guide import output
    lineup = output.find_lineup(config, lineup_id) or {}
    by_id = {str(ch.get("id")): ch for ch in config.get("channels") or []}
    drop = {f"coax-{cid}" for cid in output.tv_only_exclusions(config, lineup)}
    for cid in lineup.get("channels") or []:
        ch = by_id.get(str(cid))
        if ch is not None and _is_event_channel(config, ch):
            drop.add(f"coax-{ch.get('id')}")
    writer = _LineupWriter(os.path.dirname(path), lineup_id)
    try:
        depth, root = 0, None
        with open(path, "rb") as stream:
            for event, elem in ET.iterparse(stream, events=("start", "end")):
                if event == "start":
                    if root is None:
                        root = elem
                    depth += 1
                    continue
                depth -= 1
                if depth != 1:
                    continue
                if elem.tag == "channel" and elem.get("id") not in drop and not _game(elem.get("id")):
                    _scrub_icons(elem)
                    elem.tail = "\n"
                    writer.channels.write("  " + ET.tostring(elem, encoding="unicode"))
                    writer.channel_count += 1
                elif elem.tag == "programme" and elem.get("channel") not in drop and not _game(elem.get("channel")):
                    _scrub_icons(elem)
                    elem.tail = "\n"
                    writer.programmes.write("  " + ET.tostring(elem, encoding="unicode"))
                    writer.programme_count += 1
                elem.clear()
                root.clear()
        if root is None or root.tag != "tv":
            raise _NotXmltv("not an XMLTV document (root element is not <tv>)")
        try:
            _add_games(config, lineup_id, writer, strict=True)
        except Exception as exc:
            raise _GameRewriteError() from exc
        writer.finish(path)
        return writer.programme_count
    finally:
        writer.discard()


def _game(xid):
    return (xid or "").startswith("coax-game-")


def _fetch_and_parse(url, provider, wanted, route, folder, sinks):
    """Download to a temp file, then parse it. The temp file is always removed.

    If parsing fails partway, fragments already written to route's writers are harmless: they are the caller's
    staging writers for this source, discarded on failure. The provider's search index is fed from the same parse
    and added to sinks only when it finishes, for the caller to commit or discard; a failure there never reaches the
    guide.
    """
    from app.guide import index
    with _source_file("create the XMLTV download file"):
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-dl-", suffix=".xml")
    try:
        with _source_file("close the XMLTV temporary file"):
            os.close(fd)
        if provider.get("plex"):
            from app.guide import plexguide
            with _source_file("build the Plex guide"):
                if plexguide.build(tmp, provider, wanted, token=provider.get("plex_token") or ""):
                    # days beyond today are still to read: in the background, and the guide is rebuilt when they are in
                    plexguide.fill_later(provider, list(wanted), _plex_filled)
        else:
            try:
                with _source_file("write the XMLTV download"):
                    download(url, tmp, __import__("app").USER_AGENT, provider)
            except Exception as exc:
                plain = _fastchannels_plain(provider, url, exc)
                if not plain:
                    raise
                with _source_file("write the plain XMLTV download"):
                    download(plain, tmp, __import__("app").USER_AGENT, provider)
                from app.providers import fastchannels
                # Remembering which URL to try next time is optional. We already have the guide.
                try:
                    fastchannels.set_plain_guide(provider, True)
                except OSError as save_error:
                    log.warning("Could not save the FastChannels guide preference for %s: %s",
                                provider.get("id"), _write_error(save_error))
                url = plain
        sink = index.provider_sink(str(provider.get("id")), url, provider, [s for _, s in sinks])
        try:
            with _source_file("read the XMLTV download"), open_source(tmp) as stream:
                result = parse_source(stream, wanted, route, sink)
        except BaseException:
            if sink is not None:
                sink.discard()
            raise
        if sink is not None:
            sinks.append((str(provider.get("id")), sink))
        else:
            index.parsed_ok(provider.get("id"))
        return result
    finally:
        _unlink(tmp)


def _plex_filled(source_id):
    """A Plex guide source's fill stored new days: have the scheduler rebuild the guide, with the config of then."""
    from app.providers import scheduler
    log.info("Plex guide %s: more days are in; the guide is rebuilt next", source_id)
    scheduler.request_guide()


def _fastchannels_plain(provider, url, exc):
    """FastChannels' plain guide when its native one answered 404 (native output switched off since the catalog was
    last read), else ""."""
    if (provider.get("type") or "").lower() != "fastchannels":
        return ""
    from app.providers import fastchannels
    return fastchannels.plain_guide_after(provider, url, exc)


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def empty_document():
    """A valid empty XMLTV document, for lineups that were never refreshed."""
    return '<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n'
