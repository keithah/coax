"""Providers: Xtream Codes and M3U catalogs, the on-disk cache, and the refresh scheduler.

Public surface:
  catalog.refresh(provider) / catalog.load(provider_id)
  stream_url(provider, line, stream_id)
  xmltv_url(provider)
  scheduler.start(get_config)
"""

from . import catalog, m3u, scheduler, xtream
from .net import ProviderError

__all__ = ["catalog", "m3u", "scheduler", "xtream", "ProviderError",
           "stream_url", "xmltv_url", "test_connection", "stream_format", "usable_lines",
           "is_enabled"]


def _kind(provider):
    return (provider.get("type") or "xtream").lower()


def is_enabled(item):
    """Providers and lines are enabled unless "enabled" is explicitly false."""
    return isinstance(item, dict) and item.get("enabled", True) is not False


def usable_lines(provider):
    """The provider's enabled lines, in configured order."""
    return [line for line in (provider or {}).get("lines") or [] if is_enabled(line)]


def stream_format(provider, stream):
    """Engine format for one stream. HLS comes first: MPEG-TS is used only when HLS is not possible.

    - a stream whose address is a playlist (.m3u8) is HLS, whatever the provider's setting;
    - an MPEG-TS address with an HLS form (Xtream /live/ addresses) is HLS unless the provider is set to
      MPEG-TS (the HLS engine asks for its .m3u8 form);
    - any other MPEG-TS address is MPEG-TS (nothing else can play it);
    - anything else follows the provider's setting.

    `stream` may be a catalog stream dict, a channel's stream ref or a stream id (looked up in the cache).
    """
    provider = provider or {}
    if _kind(provider) in ("hdhomerun", "dvrhdhr"):
        return "ts"   # the tuner (direct, or through Channels DVR) only sends MPEG-TS
    if _kind(provider) == "fastchannels":
        from . import fastchannels
        if isinstance(provider, fastchannels.TuneSnapshot):
            # A plain preview always plays as HLS. The catalog may already describe a newer bridge.
            sid = stream.get("stream_id") if isinstance(stream, dict) else stream
            return fastchannels.routed_format(provider, sid) or "hls"
    fmt, url = "", ""
    if isinstance(stream, dict) and not stream.get("format") and not stream.get("url") \
            and stream.get("stream_id") not in (None, ""):
        stream = str(stream["stream_id"])   # a channel's stream ref: look the stream up in the catalog
    if isinstance(stream, dict):
        fmt, url = stream.get("format") or "", stream.get("url") or ""
    elif stream is not None:
        if _kind(provider) == "fastchannels":
            routed = fastchannels.routed_format(provider, stream)
            if routed:
                return routed
        cached = catalog.find_stream(provider.get("id"), str(stream)) or {}
        fmt, url = cached.get("format") or "", cached.get("url") or ""
    if _kind(provider) == "fastchannels":
        # Catalog entries know the selected transport. A bare preview URL is HLS,
        # even when it resembles an Xtream stream. Older Charon URLs identify TS.
        if not fmt and url and "/play/charon/" in url.partition("?")[0]:
            fmt = m3u.stream_format_for_url(url)
        return "ts" if str(fmt).lower() == "ts" else "hls"
    if not fmt and url:
        fmt = m3u.stream_format_for_url(url)
    chosen = provider.get("format") or "hls"
    if fmt == "ts" and (chosen == "ts" or not m3u.has_hls_form(url)):
        return "ts"
    if fmt == "hls" or fmt == "ts":
        return "hls"
    return provider.get("format") or ""


def stream_url(provider, line, stream_id):
    """Build the playable URL for one stream on one line.

    Xtream: {server}/live/{username}/{password}/{stream_id}.ts with the line's credentials.
    M3U: the cached URL, with the line's optional regex search/replace applied.
    Raises ProviderError when an M3U stream is not in the cache, or when the line's search
    pattern does not match the URL (so the caller skips that line).
    """
    if _kind(provider) == "m3u":
        stream = catalog.find_stream(provider.get("id"), stream_id)
        if not stream or not stream.get("url"):
            raise ProviderError("stream %s not found in the catalog of provider %s"
                                % (stream_id, provider.get("id")))
        return m3u.apply_line_rewrite(stream["url"], line)
    if _kind(provider) == "fastchannels":
        from . import fastchannels
        return fastchannels.stream_url(provider, stream_id, line)
    if _kind(provider) == "hdhomerun":
        from . import hdhomerun
        return hdhomerun.stream_url(provider, stream_id)
    if _kind(provider) == "dvrhdhr":
        from . import dvrhdhr
        return dvrhdhr.stream_url(provider, stream_id)
    return xtream.stream_url(provider, line, stream_id)


def xmltv_url(provider):
    """The provider's XMLTV URL: xmltv_url if set, else Xtream xmltv.php, else empty."""
    explicit = (provider.get("xmltv_url") or "").strip()
    if explicit:
        return explicit
    if _kind(provider) == "fastchannels":
        from . import fastchannels
        return fastchannels.guide_url(provider)
    if _kind(provider) == "xtream" and provider.get("lines"):
        return xtream.xmltv_url(provider)
    return ""


def test_connection(provider):
    """Check a provider for the "test connection" button. Returns a dict; never raises.

    Xtream: account info (status, expiry, connections). M3U: downloads and counts streams.
    """
    try:
        if _kind(provider) == "m3u":
            rows, diagnostics = m3u.live_rows(provider)
            return {"ok": True, "streams": len(rows), **diagnostics}
        if _kind(provider) == "fastchannels":
            from . import fastchannels
            return fastchannels.test_connection(provider)
        if _kind(provider) == "hdhomerun":
            from . import hdhomerun
            return hdhomerun.test_connection(provider)
        if _kind(provider) == "dvrhdhr":
            from . import dvrhdhr
            return dvrhdhr.test_connection(provider)
        info = xtream.account_info(provider)
        info["expires"] = xtream.expiry(info["exp_date"])   # Unix seconds, or None (none reported, or not a date)
        info["ok"] = info["status"].lower() == "active"
        if not info["ok"]:
            info["error"] = "account status is %s" % info["status"]
        return info
    except ProviderError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        from .net import redact, secrets_of
        return {"ok": False, "error": redact("unexpected error: %s" % exc, secrets_of(provider))}
