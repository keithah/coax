"""Backup stream suggestions: other feeds of a channel across every provider's catalog.

Ported from reference/dispatcharr_backup_streams.py (find_backups and its helpers) with the same matching
rules. Nothing here is specific to one provider or one channel:

* Provider prefixes such as "US|" and quality words such as HD, FHD, 4K and RAW are ignored, so
  "US| CNN FHD" matches "CNN HD".
* East and West/Pacific/Mountain/Central feeds are never mixed. A name without a region counts as East.
* A channel with a call sign in its name, such as "(WNBC)", only matches streams with that call sign.
* Strong evidence ("sure"): the same name, the same call sign, or the same provider guide ID (tvg-id).
  Similar names are offered as weaker suggestions.

Entry point: suggest(channel, catalogs).
"""
import collections
import difflib
from decimal import Decimal
import re
import unicodedata

MAX_SUGGESTIONS = 10

QUALITY = {"HD", "FHD", "UHD", "4K", "8K", "SD", "RAW", "HEVC", "H265", "H264", "HDR", "1080P", "720P",
           "2160P", "1080", "720", "60FPS", "50FPS", "30FPS", "FPS", "BACKUP", "ALT", "VIP", "LIVE",
           "FEED", "MULTI", "AUDIO", "SDR"}
REGIONS = {"EAST": "EAST", "EASTERN": "EAST", "WEST": "WEST", "WESTERN": "WEST", "PACIFIC": "WEST",
           "MOUNTAIN": "MOUNTAIN", "CENTRAL": "CENTRAL"}
# Words that don't change which channel it is ("FOX NEWS CHANNEL" = "FOX NEWS").
FILLER = {"CHANNEL", "NETWORK", "TV", "THE"}
GLUED = re.compile(r"([A-Z]{3,}?)(TV|CHANNEL|NETWORK)")
_ANY_GLUED = re.compile(r"[A-Z]{3}(?:TV|CHANNEL|NETWORK)\b")   # one search before the word by word split
_SPACED_PLUS = re.compile(r"\s\+\s")
_DOUBLED = re.compile(r"([A-Z])\1+")
# Also a bare country word, as some panels write it: "USA  NFL RED ZONE" (two spaces), "US NFL RedZone" ("USA Network"
# keeps its USA: one space after USA is the name)
PREFIX = re.compile(r"^(?:[^|]{0,20}\||\s*[A-Za-z]{2,4}(?:\.[A-Za-z])?\s*:|\s*USA\s{2,}|\s*US\s+(?=\S))\s*")
# A panel's one-letter source tag: "US Cooking Channel (S)". Never (E), (W) or (P): those name the coast ("HBO (W)").
TAG = re.compile(r"\s*\((?![EWP]\))[A-Z]\)\s*$", re.I)
PAREN_CODE = re.compile(r"\(([A-Z][A-Z0-9]{2,7})(?:-[A-Z0-9]{1,4})?\)")
# Free ad-supported services: their look-alikes ("NHL" for NHL Network) are backups only by Gracenote station.
FAST = re.compile(r"\b(?:pluto|tubi|xumo|samsung|plex(?: ?tv)?|roku|stirr|lg channels|freevee|freestream|local now"
                  r"|watchfree|tcl|whale|vidaa|zeam|prime free|peacock live)\b", re.I)
SIMILAR = 0.82        # name similarity needed to offer a weaker candidate
SIMILAR_SHORT = 0.9   # stricter for short names (CNN vs CNNI)

# Scores, 0..1. Sure matches are always above every similar-name match.
SCORE_SAME_NAME = 1.0
SCORE_CALL_SIGN = 0.97
SCORE_SAME_TVG = 0.95
SCORE_TVG_OTHER_NUMBER = 0.6
SCORE_FILLER_ONLY = 0.6
# Rank conflicting or ambiguous feeds alongside weak matches, even on an exact name.
REVIEW_SCORE_CAP = 0.6
SCORE_SIMILAR_MAX = 0.85
QUALITY_STEP = 0.005  # tiny penalty per quality rank so better feeds sort first within a reason


def clean(name):
    """Upper-case name without a provider prefix like "US|"; folds superscripts (ᴿᴬᵂ -> RAW)."""
    s = unicodedata.normalize("NFKC", name or "")
    return TAG.sub("", PREFIX.sub("", s)).upper()


def _name_parts(s):
    # "Crime + Investigation" is Crime & Investigation; a "+" ending a name stays PLUS (AMC+ is not AMC)
    if "+" in s:
        s = _SPACED_PLUS.sub(" AND ", s)
    words = re.findall(r"[A-Z0-9]+", s.replace("&", " AND ").replace("+", " PLUS "))
    region, key = "EAST", []
    for w in words:
        if w in REGIONS:
            region = REGIONS[w]
        elif w not in QUALITY:
            key.append(w)
    if _ANY_GLUED.search(s):
        # "SUNDANCETV" is Sundance TV ("HGTV", "MTV" are too short to split); its TV counts as a word, so "NBATV" is
        # to "NBA Channel" what "NBA TV" is (filler_only)
        key = [part for m, w in ((GLUED.fullmatch(w), w) for w in key) for part in (m.groups() if m else (w,))]
    core = [w for w in key if w not in FILLER] or key
    return core, region, words, key


def describe(name):
    s = clean(name)
    code = None
    for m in PAREN_CODE.finditer(s):
        if m.group(1) not in QUALITY and m.group(1) not in REGIONS:
            code = m.group(1)
            break
    core, region, words, key = _name_parts(s)
    words = set(words)
    words.update(key)
    q = 3
    if "FHD" in words or "1080P" in words or "1080" in words:
        q = 0
    elif "HD" in words:
        q = 1
    elif "UHD" in words or "4K" in words:
        q = 2
    if "RAW" in words:
        q = 4
    if "SD" in words:
        q = 5
    compact = "".join(core)
    # "ESPN News" is ESPNews: a letter doubled where two words meet is read once (only for names this long)
    squeezed = _DOUBLED.sub(r"\1", compact)   # letters only: Fox Sports 1 is never Fox Sports 11
    return dict(key=tuple(sorted(core)), compact=compact, region=region, code=code, q=q,
                squeezed=squeezed if len(squeezed) >= 6 else compact,
                words=words, nums=tuple(re.findall(r"\d+", compact)))


def tvg_key(t):
    """Provider guide ID without country tags and punctuation: "CNN.us", "US-CNN" -> "cnn"."""
    t = unicodedata.normalize("NFKC", t or "").strip().lower()
    t = re.sub(r"\.[a-z]{2,3}$", "", t)
    t = re.sub(r"^[a-z]{2,3}\s*[-|:]\s*", "", t)
    t = re.sub(r"[^a-z0-9]", "", t)
    return t if len(t) >= 3 else ""


def similarity(a, b):
    """Best of character similarity and word overlap between two described names."""
    if not a["compact"] or not b["compact"]:
        return 0.0
    sm = difflib.SequenceMatcher(None, a["compact"], b["compact"])
    r = sm.ratio() if sm.real_quick_ratio() >= SIMILAR and sm.quick_ratio() >= SIMILAR else 0.0
    ka, kb = set(a["key"]), set(b["key"])
    j = len(ka & kb) / len(ka | kb) if ka | kb else 0.0
    return max(r, j)


def filler_only(a, b):
    """Described names equal only through two different CHANNEL, NETWORK or TV words, on one short word: "NFL
    Channel" is not NFL Network, "NBA TV" is not The NBA Channel. A bare name is the same channel ("USA" is USA
    Network, "AMC" is AMC TV); FAST look-alikes such as Pluto's "NHL" are left to the FAST rule."""
    kind = FILLER - {"THE"}             # "The CW" is the CW
    ka, kb = a["words"] & kind, b["words"] & kind
    return a["key"] == b["key"] and len(a["key"]) == 1 and len(a["compact"]) <= 4 and ka and kb and ka != kb


def names_agree(a, b):
    """A shared word, or a rename that keeps the start ("MS NOW" and "MSNBC", never "FX" and "FOX")."""
    return bool(set(a["key"]) & set(b["key"])) or (
        len(a["compact"]) >= 2 and a["compact"][:2] == b["compact"][:2]
        and difflib.SequenceMatcher(None, a["compact"], b["compact"]).ratio() >= 0.5)


def _same_name(a, b):
    return bool(a["key"]) and (a["key"] == b["key"] or a["compact"] == b["compact"] or a["squeezed"] == b["squeezed"])


OTHER_COAST = "same name, other coast feed"
FAST_COPY = "same name on a free streaming service"


def find_backups(ref_names, ref_tvgs, current_ids, streams):
    """[(stream, reason, sure, best)] for other feeds of this channel, best first.

    ref_names:   the channel name followed by the first enabled stream name on an enabled provider.
    ref_tvgs:    normalized guide IDs of the channel and that same primary stream.
    current_ids: ids of streams already on the channel (skipped).
    streams:     dicts with "id", "name", "_d" (describe(name)) and "_tvg" (tvg_key(tvg_id)).
    best is the name similarity used for a similar-name match, else None.
    """
    refs = [describe(n) for n in ref_names if n]
    if not refs:
        return []
    region = refs[0]["region"]
    codes = {r["code"] for r in refs if r["code"]}
    nums = {r["nums"] for r in refs}
    out = []
    for st in streams:
        if st["id"] in current_ids:
            continue
        if st.get("_fast"):
            # A free streaming copy ("Nickelodeon Pluto TV") is the channel only through its Gracenote station; by the
            # same name it is offered to review, never checked.
            fd = st.get("_dfast")
            if fd and fd["region"] == region and any(_same_name(fd, r) for r in refs):
                out.append((True, fd["q"], st["name"], st, FAST_COPY, False, None))
            continue
        d = st["_d"]
        if d["region"] != region:
            # Never mixed as a sure match; the same network's other coast feed is offered to review, never checked
            # (an Animal Planet West channel with only East feeds elsewhere).
            if not codes and any(_same_name(d, r) for r in refs):
                out.append((True, d["q"], st["name"], st, OTHER_COAST, False, None))
            continue
        same_nums = d["nums"] in nums
        why, sure, best = None, False, None
        if codes:
            # channels with a call sign in their name only match that call sign
            hit = next((c for c in sorted(codes) if c in d["words"]), None)
            whole = clean(st["name"]).strip()
            if hit and re.fullmatch(re.escape(hit) + r"-?DT?(?:[2-9]|\d{2,})", whole, re.I):
                hit = None   # "KTLA-D2", "WCBS-DT2": the station's subchannel, another channel ("KTLA-FHD" stays)
            if hit:
                why, sure = f"same call sign {hit}", True
        elif any(_same_name(d, r) for r in refs):
            same = [r for r in refs if _same_name(d, r)]
            if all(filler_only(r, d) for r in same):
                why = "same name apart from Channel, Network or TV"
            else:
                why, sure = "same name", True
        elif st["_tvg"] and st["_tvg"] in ref_tvgs:
            # Providers reuse one dummy guide ID on unrelated channels (CBS and KUNP), so the names must agree too.
            if not same_nums:
                why = "same guide ID, different number"
            elif any(names_agree(r, d) for r in refs):
                why, sure = "same guide ID", True
            else:
                why = "same guide ID, different name"
        elif same_nums:
            best = max(similarity(r, d) for r in refs)
            need = SIMILAR_SHORT if min(len(d["compact"]), len(refs[0]["compact"])) < 6 else SIMILAR
            if best >= need:
                why = f"similar name ({int(best * 100)}%)"
            else:
                best = None
        if why:
            out.append((not sure, d["q"], st["name"], st, why, sure, best))
    out.sort(key=lambda x: x[:3])
    return [(st, why, sure, best) for _, _, _, st, why, sure, best in out]


STATION_WHY = "same Gracenote station"


def by_priority(streams, rank, added):
    """Place the refs being added by provider priority (rank: provider id -> place on the Providers page, 0 first).

    Each added ref goes ahead of the first existing ref from a lower-priority provider, so a match from the top
    provider becomes the main stream. Existing refs keep their order (a hand order stays). Used when a channel gains
    streams (Auto-match apply), never for a hand reorder."""
    last = len(rank)
    pos = lambda r: rank.get(r.get("provider"), last)
    fresh = sorted((r for r in streams if (r["provider"], str(r["stream_id"])) in added), key=pos)
    old = [r for r in streams if (r["provider"], str(r["stream_id"])) not in added]
    out = []
    while fresh and old:
        out.append(fresh.pop(0) if pos(fresh[0]) < pos(old[0]) else old.pop(0))
    return out + old + fresh


def fc_groups(providers, catalogs):
    """{(provider id, stream id): (provider id, streams in its group, the group's place among the provider's selected
    groups)} for the streams of the FastChannels providers. catalogs: {provider id: catalog}, the whole catalogs. A
    stream FastChannels says cannot play ("fc_state") counts in its group and is left out: it is never moved."""
    out = {}
    for p in providers:
        if p.get("type") != "fastchannels":
            continue
        pid = str(p["id"])
        streams = [s for s in (catalogs.get(p["id"]) or {}).get("streams") or [] if isinstance(s, dict)]
        sizes = collections.Counter(s.get("group") or "" for s in streams)
        place = {g: i for i, g in enumerate(p.get("groups") or [])}
        for s in streams:
            if s.get("fc_state"):
                continue
            group = s.get("group") or ""
            out[(pid, str(s.get("stream_id")))] = (pid, sizes[group], place.get(group, len(place)))
    return out


def own_group_first(items, info):
    """The FastChannels streams of one channel in group order: the channel's own group first, then the provider's
    selected groups in the user's order. FastChannels says nothing of who owns a channel, so its own group is the
    smallest that carries it: a network's own service has a few channels ("ESPN": ESPN, ACC Network), a TV service
    hundreds. info(item) is fc_groups' entry of an item, None for any other stream. Each provider's streams trade
    places among themselves only: every other item stays where it is."""
    out, held = list(items), collections.defaultdict(list)
    for i, item in enumerate(out):
        found = info(item)
        if found:
            held[found[0]].append((found[1:], i, item))
    for group in held.values():
        own = min(h[0] for h in group)   # every stream of that group: a group can have the channel twice
        for (_, i, _), (_, _, item) in zip(group, sorted(group, key=lambda h: (h[0] != own, h[0][1]))):
            out[i] = item
    return out


def _score(why, best, q):
    if why == "same name":
        base = SCORE_SAME_NAME
    elif why.startswith("same call sign") or why == STATION_WHY:
        base = SCORE_CALL_SIGN
    elif why == "same guide ID":
        base = SCORE_SAME_TVG
    elif why.startswith("same guide ID"):
        base = SCORE_TVG_OTHER_NUMBER
    elif why.startswith("same name apart") or why in (OTHER_COAST, FAST_COPY):
        base = SCORE_FILLER_ONLY
    else:
        base = SCORE_SIMILAR_MAX * (best or 0.0)
    return round(max(0.0, min(1.0, base - QUALITY_STEP * q)), 3)


def _norm(value):
    return " ".join(unicodedata.normalize("NFKC", str(value if value is not None else "")).upper().split())


def _aliases(*groups):
    return {word: group[0] for group in groups for word in group}


_LANG = _aliases(("EN", "ENG", "ENGLISH"), ("ES", "SPA", "SPANISH", "ESPAÑOL"),
                 ("FR", "FRA", "FRE", "FRENCH"), ("DE", "DEU", "GER", "GERMAN"),
                 ("PT", "POR", "PORTUGUESE"), ("IT", "ITA", "ITALIAN"))
_COUNTRY = _aliases(("US", "USA", "UNITED STATES"), ("CA", "CAN", "CANADA"),
                    ("GB", "GBR", "UK", "UNITED KINGDOM"), ("MX", "MEX", "MEXICO"),
                    ("ES", "ESP", "SPAIN"), ("FR", "FRA", "FRANCE"), ("DE", "DEU", "GERMANY"),
                    ("AU", "AUS", "AUSTRALIA"))
_CONFLICTS = ("Different language", "Different time shift", "Different region", "Different country")
_AMBIGUOUS = "Multiple feed variants"
MAIN_MISSING = "Main stream unavailable"


def _members(value, aliases):
    items = frozenset(aliases.get(v.strip()) for v in re.split(r"[,;/|+]", _norm(value)))
    return items if None not in items else None


def _evidence(stream):
    feed = stream.get("feed") or {}
    alias = _norm(feed.get("alias"))
    while alias and alias.rsplit(" ", 1)[-1].strip("()[]") in QUALITY:
        alias = alias.rpartition(" ")[0]
    # Only explicit trailing markers, never fuzzy comparisons of the provider's spelling.
    marker = re.search(r"(?:^|[ (\[])([A-ZÑ]+|[+-]\d+(?:\.\d+)?)[)\]]?$", alias)
    tag = marker[1] if marker else ""
    language = feed.get("language") or (tag if len(tag) > 3 or alias.endswith((")", "]")) else "")
    # A bare region must be added to the display name. "Central" in "Comedy Central"
    # is part of the name, while "(Central)" is an explicit marker in its own right.
    region = _norm(feed.get("region"))
    if not region and tag in REGIONS:
        name = _norm(clean(stream.get("name")))
        if alias.endswith((")", "]")) or tag not in name.split():
            region = tag
    shift = _norm(feed.get("shift"))
    if not shift and tag.startswith(("+", "-")):
        shift = tag
    hours = Decimal(shift) if re.fullmatch(r"[+-]?(?:\d{1,2}(?:\.\d+)?|\.\d+)", shift) else None
    return (_members(language, _LANG), hours, REGIONS.get(region), _members(feed.get("country"), _COUNTRY))


def _conflict(a, b):
    for label, x, y in zip(_CONFLICTS, a, b):
        if x is None or y is None:
            continue
        different = x.isdisjoint(y) if isinstance(x, frozenset) else x != y
        if different:
            return label
    return ""


def _variants(column):
    known = set(column) - {None}
    if len(known) < 2:
        return False
    # An English feed and a bilingual feed carrying English can be quality copies.
    return not isinstance(next(iter(known)), frozenset) or not frozenset.intersection(*known)


def _key(ref):
    return str(ref.get("provider")), str(ref.get("stream_id"))


class Candidates:
    """Index one catalog pass. Main streams can be outside the picked groups."""
    def __init__(self, catalogs, providers=None, lookup=None):
        self.enabled = ({str(p["id"]) for p in providers if p.get("enabled", True)}
                        if providers is not None else None)
        self.lookup = lookup
        self.by_key = {}
        groups = collections.defaultdict(list)
        for pid, catalog in (catalogs or {}).items():
            if self.enabled is not None and str(pid) not in self.enabled:
                continue
            for s in (catalog or {}).get("streams") or []:
                if not isinstance(s, dict) or s.get("stream_id") in (None, ""):
                    continue
                name = s.get("name") or ""
                key = (str(pid), str(s["stream_id"]))
                st = dict(id=key, name=name, provider=key[0], stream_id=key[1], group=s.get("group") or "",
                          _d=describe(name), _tvg=tvg_key(s.get("tvg_id")), _source=s, _feed=_evidence(s),
                          _station=str(s.get("station_id") or "").strip(), _fast=bool(FAST.search(s.get("group") or "")))
                if st["_fast"]:
                    st["_dfast"] = describe(FAST.sub(" ", name))
                self.by_key[key] = st
                groups[key[0], st["_d"]["key"], st["_d"]["region"]].append(st)
        for group in groups.values():
            if len(group) < 2:
                continue
            variants = {s["_feed"] for s in group}
            if not any(_variants(column) for column in zip(*variants)):
                continue
            ids = collections.defaultdict(set)
            for st in group:
                ids[_norm(st["_source"].get("tvg_id"))].add(st["_feed"])
            for st in group:
                gid = _norm(st["_source"].get("tvg_id"))
                st["_variants"] = variants
                st["_unique"] = gid if len(ids[gid]) == 1 else ""

    def primary(self, channel):
        for ref in channel.get("streams") or []:
            pid, sid = _key(ref)
            if ref.get("disabled") or self.enabled is not None and pid not in self.enabled:
                continue
            if self.lookup:
                return self.lookup(pid, sid) or {}
            return self.by_key.get((pid, sid), {}).get("_source", {})
        return {}


def review_peers(streams):
    """Keep only duplicate name/region groups, sharing one list across all their stream ids."""
    groups = collections.defaultdict(list)
    for stream in streams.values():
        core, region, _, _ = _name_parts(clean(stream.get("name") or ""))
        groups[tuple(sorted(core)), region].append(stream)
    return {str(stream["stream_id"]): group for group in groups.values() if len(group) > 1
            for stream in group if "stream_id" in stream}


def review_candidate(entry, pid, sid, picked):
    """Describe only the selected members of the target's same-name group."""
    streams = entry.get("by_id", {})
    if sid not in streams:
        return None
    # Picks can change without replacing the catalog. A previously held stream outside
    # today's picks still needs its own evidence checked against the full primary.
    target = streams[sid]
    groups = entry.get("review_peers")
    if groups is None:  # Older entries still need all same-name variants checked.
        groups = review_peers(streams)
    peers = list(picked(groups.get(sid, [target])))
    if target not in peers:
        peers = [target]
    return Candidates({pid: {"streams": peers}}).by_key.get((pid, sid))


def needs_review(why):
    return why in _CONFLICTS or why in (_AMBIGUOUS, MAIN_MISSING)


def _verified(why):
    if why == STATION_WHY:
        return True
    if why.startswith("same call sign "):
        from app.guide import match
        return match._is_broadcast(why.split()[-1])
    return False


def review_reason(channel, primary, st, why):
    if why in (OTHER_COAST, FAST_COPY) or why.startswith("same guide ID, different number"):
        return ""
    guide = channel.get("guide") or {}
    reference = _evidence(primary)
    conflict = _conflict(reference, st["_feed"])
    if conflict:
        return conflict
    if "_variants" not in st or _verified(why):
        return ""
    gid = _norm(primary.get("tvg_id") or channel.get("tvg_id") or guide.get("xmltv_id"))
    if gid and gid == st["_unique"]:
        return ""
    remaining = [other for other in st["_variants"] if not _conflict(reference, other)]
    if any(_variants(column) for column in zip(*remaining)) or (
            len(remaining) > 1 and any(x is None and y is not None for x, y in zip(st["_feed"], reference))):
        return _AMBIGUOUS
    return ""


def suggest(channel, catalogs, limit=MAX_SUGGESTIONS, *, providers=None, index=None):
    """Suggest backups in confidence order, using only the first enabled stream as feed evidence.

    channel is a config channel with streams (provider and stream_id), name and
    optional guide and tvg_id. catalogs maps provider ids to catalogs with streams.
    Pass the config providers to exclude disabled providers from both candidates
    and primary selection. Without it all providers are eligible. A prebuilt
    Candidates index replaces both catalogs and providers.

    Return up to limit dictionaries with provider, stream_id, name, group, score,
    reason and sure. Streams already on the channel are excluded.
    """
    channel = channel or {}
    index = index or Candidates(catalogs, providers)
    primary = index.primary(channel)
    streams = index.by_key.values()
    current = set()
    for ref in channel.get("streams") or []:
        if isinstance(ref, dict) and ref.get("provider") is not None and ref.get("stream_id") is not None:
            current.add((str(ref["provider"]), str(ref["stream_id"])))

    ref_names = [channel.get("name") or ""] + [primary.get("name")]
    if not ref_names[0]:
        # No channel name: fall back to the first current stream's name as the main reference.
        ref_names = ref_names[1:]
    guide = channel.get("guide") if isinstance(channel.get("guide"), dict) else {}
    ref_tvgs = {t for t in [tvg_key(channel.get("tvg_id")), tvg_key(guide.get("xmltv_id"))]
                + [tvg_key(primary.get("tvg_id"))] if t}

    # The same Gracenote station is the same channel whatever the name says (FastChannels carries the station).
    station = str(guide.get("station_id") or "").strip()
    by_station = [(st, STATION_WHY, True, None) for st in streams
                  if station and st["_station"] == station and st["id"] not in current]
    taken = {st["id"] for st, _, _, _ in by_station}
    # A stream named only by the station's call sign ("WABC-DT", "KTLA-HD": an antenna tuner's rows) is that station,
    # and so is one whose name carries it ("US| ABC 7 NEW YORK (WABC)", for a channel started from the tuner). Read
    # like the guide matcher: "WCBS-DT2" is the subchannel WCBS-2, never WCBS.
    from app.guide import match   # here, not at the top: match imports this module
    calls = {c for c in (match._call(guide.get("call_sign")), match._read(channel.get("name") or "").call)
             if c and match._is_broadcast(c)}
    bases = {c.split("-")[0] for c in calls}

    def call_of(name):
        whole = match._call(name)
        if whole in calls:
            return whole
        # A full read only for a name with one of the call signs in it: a cold read of every catalog name is slow.
        read = match._read(name).call if any(b in name.upper() for b in bases) else ""
        return read if read in calls else None
    by_call = [(st, f"same call sign {call_of(st['name'])}", True, None) for st in streams
               if calls and st["id"] not in current | taken and call_of(st["name"])]
    taken |= {st["id"] for st, _, _, _ in by_call}
    found = by_station + by_call + find_backups(ref_names, ref_tvgs, current | taken, streams)
    results = []
    for st, why, sure, best in found:
        reason = review_reason(channel, primary, st, why)
        score = _score(why, best, st["_d"]["q"])
        results.append({"provider": st["provider"], "stream_id": st["stream_id"], "name": st["name"],
                        "group": st["group"], "score": min(score, REVIEW_SCORE_CAP) if reason else score,
                        "reason": reason or why, "sure": sure and not reason})
    results.sort(key=lambda r: (not r["sure"], -r["score"]))
    return results[:max(0, int(limit))]


IPTV = ("xtream", "m3u")


FEEDS = 2   # a channel's stream and one backup


def fill_iptv(results, providers, name, have=()):
    """Suggestions where IPTV only fills the gap to FEEDS feeds: FastChannels and tuner feeds (the channel's own and
    the sure suggestions) count first, so with two of them no IPTV stream is suggested, with one a single one. Read
    from a lineup kept by hand: FastChannels feeds and one IPTV copy at most, the extra copies removed (the others are
    the same feed under another quality word or panel). The IPTV ones kept are from the highest providers on the
    Providers page, one per provider before a second from any (another panel fails apart), the copy named just the
    channel ("US: ESPN" over "US: ESPN FHD") first, then the best score. Doubtful suggestions stay as they are. providers: the config's providers, in Providers page order. have: provider
    ids of the channel's streams."""
    types = {str(p["id"]): p.get("type") for p in providers}
    rank = {str(p["id"]): i for i, p in enumerate(providers)}
    is_iptv = lambda pid: types.get(str(pid)) in IPTV
    iptv = lambda r: is_iptv(r["provider"]) and r.get("sure")
    feeds = len(list(have)) + sum(1 for r in results if r.get("sure") and not is_iptv(r["provider"]))
    own = describe(name or "")["compact"]

    def order(r):
        d = describe(r["name"])
        return rank.get(str(r["provider"]), len(rank)), d["compact"] != own or d["q"] != 3, -r["score"]
    ranked = sorted((r for r in results if iptv(r)), key=order)
    seen = {str(p) for p in have if is_iptv(p)}   # a provider already on the channel counts (no second copy before a free one)
    firsts = [r for r in ranked if not (str(r["provider"]) in seen or seen.add(str(r["provider"])))]
    keep = (firsts + [r for r in ranked if r not in firsts])[:max(0, FEEDS - feeds)]   # another panel before a 2nd copy
    return [r for r in results if not iptv(r) or r in keep]


def for_lineup(stations, catalogs, used=(), first=(), allowed=None, progress=None, groups=None):
    """Streams for the stations of a real TV lineup that no channel has yet (Auto-match the other way round: from
    the lineup to the catalogs).

    stations: [{"number", "name", "ids": [(station_id, call_sign)]}], one per network (its SD and HD stations).
    catalogs: as suggest() takes them. used: (provider, stream_id) pairs already on a channel, never offered.
    first: provider ids whose streams go ahead of the others (FastChannels). allowed: country codes; a stream
    marked with another country is left out (None: every stream). groups: fc_groups' answer, for the order of
    FastChannels streams of one station (own_group_first).

    Returns [{"number", "name", "station_id", "call_sign", "sure": [...], "doubt": [...]}] for the stations with a
    candidate, suggest()'s dicts in each list, a stream in one station only (the first that is sure of it).
    """
    from app.guide import match
    if allowed is not None:
        catalogs = {pid: dict(cat, streams=[s for s in (cat or {}).get("streams") or []
                                            if match.country(s.get("name"), s.get("group")) in (None, *allowed)])
                    for pid, cat in (catalogs or {}).items()}
    def priority(candidate):
        # A name match under another SD/HD id can score higher than the actual station.
        why = candidate["reason"]
        return candidate["sure"], why == STATION_WHY, _verified(why), candidate["score"]

    order = {pid: i for i, pid in enumerate(catalogs or {})}
    taken, out = {(str(p), str(s)) for p, s in used}, []
    index = Candidates(catalogs)
    for n, st in enumerate(stations, 1):
        if progress:
            progress(n)
        found = {}
        for sid, call in st["ids"]:
            virtual = {"name": st["name"], "streams": [], "guide": {"station_id": sid, "call_sign": call}}
            for cand in suggest(virtual, catalogs, limit=1000, index=index):   # all of them: the first-provider order comes after
                key = (cand["provider"], cand["stream_id"])
                if key not in taken and (key not in found or priority(cand) > priority(found[key][0])):
                    found[key] = (cand, sid, call)
        if not found:
            continue
        # The station has no primary feed. A verified station or broadcast call can settle
        # a disagreement among name matches, but conflicting verified feeds still need review.
        proposed = [c for c, _, _ in found.values() if c["sure"]]
        verified = [c for c in proposed if _verified(c["reason"])]

        def ambiguous(items):
            feeds = [index.by_key[_key(c)]["_feed"] for c in items]
            return any(_variants(column) for column in zip(*feeds))

        if ambiguous(proposed):
            keep = {_key(c) for c in verified} if not ambiguous(verified) else set()
            for c in proposed:
                if _key(c) not in keep:
                    c.update(sure=False, score=min(c["score"], REVIEW_SCORE_CAP), reason=_AMBIGUOUS)
        ranked = sorted(found.values(), key=lambda f: (f[0]["provider"] not in first, order.get(f[0]["provider"], 99),
                                                       -f[0]["score"]))
        if groups:
            # Only the sure ones: a doubtful match in a small group is no sign of the channel's own.
            ranked = own_group_first(ranked, lambda f: f[0].get("sure") and groups.get((f[0]["provider"], f[0]["stream_id"])))
        sure = [f for f in ranked if f[0].get("sure")]
        best = (sure or ranked)[0]
        taken.update((f[0]["provider"], f[0]["stream_id"]) for f in sure)
        out.append({"number": st["number"], "name": st["name"], "station_id": best[1], "call_sign": best[2],
                    "ids": st["ids"], "pacific": st.get("pacific") or (), "east": st.get("east") or "",
                    "sure": [f[0] for f in sure], "doubt": [f[0] for f in ranked if not f[0].get("sure")]})
    # A stream a later station is sure of is no doubtful match of an earlier one.
    for f in out:
        f["doubt"] = [c for c in f["doubt"] if (c["provider"], c["stream_id"]) not in taken]
    return [f for f in out if f["sure"] or f["doubt"]]
