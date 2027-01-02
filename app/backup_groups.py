"""Which provider streams take part in Auto-match and backup reviews."""


def picked_streams(provider, streams, allowed=None):
    """Picked groups, plus FastChannels' own network feeds. Free streaming groups still need a pick."""
    selected = set(provider.get("groups") or [])
    fc = provider.get("type") == "fastchannels"
    from app import backups
    if allowed is not None:
        from app.guide import match
    for stream in streams:
        group = stream.get("group") or ""
        if group not in selected and not (fc and not backups.FAST.search(group)):
            continue
        if allowed is not None:
            country = match.country(stream.get("name"), group)
            if country and country not in allowed:
                continue
        yield stream
