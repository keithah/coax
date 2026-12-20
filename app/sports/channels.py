"""The live game channels: which followed game holds which number of the pool, stored, and the channel each one is
(docs/superpowers/specs/2026-12-11-sports-design.md, "Game channels", "Where game channels plug in", D5, D7).

plan() runs after every sports index refresh and every change of the guide follows. It keeps each stored game
channel while its game is still followed and not past its end (a game keeps its number for life; a game ESPN
marked final ends without the overtime, guide.end), drops it at the first plan after, and gives each newly due game (from its start minus 24 hours) the number guide.plan gives it,
planned around the stored ones. A stored game is judged by its own stored league and teams when the index no longer
lists it (the index drops a game three hours after its start; an unreadable index reads as no games), so a channel
never goes away mid-game. A stored game the index now lists under another key (a better source's copy took it over,
index.renamed) is that game: it keeps its number and channel id under the new key, never a second channel. Streams are read again from the index at each plan: a game with no source keeps its
channel with no streams.

Stored in <data>/sports-channels.json (data, never config): {"channels": {number: assignment}, "notified": {game
key: end}, "next_id": int}, the second the games already reported to the bell as left out (each once), the third
the next hub channel id to hand out.

Identity: each number has the uuid game-<n> and the tvg-id coax-game-<n>, so its playlist address never changes;
each game has its own numeric channel id (channel_id, from FIRST_ID up, never reused, kept for the game's life),
so Smart Standby blocks, failure clocks and resume state never pass from one game to the next on the same number,
and the engines, which take only numeric channel ids, treat a game channel like any other.
"""

import copy
import datetime
import json
import logging
import os
import re
import shutil
import threading
import time

from app import config as configmod
from app.guide import events

from . import common, guide
from .match import is_uhd

log = logging.getLogger("coax.sports.channels")

FILE = "sports-channels.json"
GROUP = "Sports Events"    # the M3U group, and the Channel collection coax keeps of the game channels
FIRST_ID = 900000000    # far above any config channel id
OVERFLOW = ("%s (%s) was left out of the guide: after a schedule change there would be more than %d game channels "
            "in 24 hours, and the games placed first keep theirs.")
_lock = threading.Lock()
_owed = False   # the last guide rebuild after a change failed: the next plan tries it again


def path():
    return os.path.join(configmod.DATA_DIR, FILE)


def _recovered_next_id():
    """A safe next_id floor when the stored counter is lost: above every channel id history files
    show was ever handed out, so ids are never reused (that would pass blocks/history between games)."""
    floor = FIRST_ID
    try:
        folder = os.path.join(configmod.DATA_DIR, "cache", "history")
        for name in os.listdir(folder):
            m = re.fullmatch(r"(\d+)\.jsonl", name)
            if m:
                floor = max(floor, int(m.group(1)) + 1)
    except OSError:
        pass
    return floor


def _load():
    corrupt = False
    try:
        with open(path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        log.exception("could not read %s; no game channels until the next plan", path())
        data = {}
        corrupt = True
    if not isinstance(data, dict):
        data = {}
    if corrupt:
        try:
            shutil.copyfile(path(), path() + ".bad")   # kept for inspection; never silently overwritten
        except OSError:
            pass
    next_id = data.get("next_id")
    if not (isinstance(next_id, int) and next_id > FIRST_ID):
        next_id = _recovered_next_id()
    else:
        next_id = max(next_id, _recovered_next_id()) if corrupt else next_id
    return {"channels": data.get("channels") if isinstance(data.get("channels"), dict) else {},
            "notified": data.get("notified") if isinstance(data.get("notified"), dict) else {},
            "next_id": next_id}


def _renamed(stored):
    """The stored game channels with every game under the key the index has for it now (index.renamed)."""
    from . import index
    now = index.renamed([p["key"] for a in stored.values() for p in a.get("parts") or []])
    for a in stored.values() if now else ():
        a["game_key"] = now.get(a.get("game_key"), a.get("game_key"))
        for p in a.get("parts") or []:
            p["key"] = now.get(p["key"], p["key"])
    return stored


def held():
    """{game key: number} of every part of every stored game channel, for guide.plan."""
    return {p["key"]: int(n) for n, a in _renamed(_load()["channels"]).items() for p in a.get("parts") or []}


def _stored_parts(a):
    """A stored game channel's parts as index games, for when the index no longer lists them."""
    league = a.get("league") or {}
    # The channel key stays fixed even when an earlier part takes over the channel description.
    parts = a.get("parts") or []
    return [{"key": p["key"], "sport": a.get("sport"), "league_key": league.get("key"), "league": league,
             "start": p["start"], "stop": p.get("stop"), "final": bool(p.get("final")),
             **({"main_start": p["main_start"]} if p.get("main_start") else {}),
             **({"guide_stop": p["guide_stop"]} if p.get("guide_stop") else {}),
             "title": p.get("title") or a.get("name") or "",
             "details": p.get("info") or (a.get("info", {}) if len(parts) == 1 else {}),
             "teams": a.get("teams") or [], "sources": (a.get("candidates") or a.get("streams") or []) if i == 0 else []}
            for i, p in enumerate(parts)]


def with_stored(games, stored=None):
    """The index games plus the parts of stored game channels the index no longer lists, so the page and the pool
    plan from the same games. stored defaults to the stored game channels."""
    stored = _renamed(_load()["channels"]) if stored is None else stored
    known = {g["key"] for g in games}
    missing = [p for a in stored.values() for p in _stored_parts(a) if p["key"] not in known]
    if missing:
        from . import index
        closed = index.closed()
        missing = [p for p in missing if p["key"] not in closed]
    return list(games) + missing


def _streams(parts, config, fc_catalogs=None, candidates=None):
    """The parts' sources once each as {provider, stream_id}, in the matched order (proven sources first, then
    provider priority). Skip even a lone UHD source.
    Such feeds are often refused to the device with an error picture that plays as good video (Fubo's
    "Unable to stream in 4K"), so no failover leaves it, and the tune's provider priority put one first. A stream
    disabled on a config channel is left out (Dec 2026 review): match excludes disabled refs when it runs, but its
    answer is snapshotted here, so a stream disabled mid-hour stayed playable until the next match."""
    off = {(str(s.get("provider")), str(s.get("stream_id")))
           for ch in config.get("channels") or [] for s in ch.get("streams") or [] if s.get("disabled")}
    from app.providers import catalog
    fc_catalogs = {} if fc_catalogs is None else fc_catalogs
    fc = {str(p["id"]) for p in config.get("providers") or [] if p.get("type") == "fastchannels"}
    seen, found, proven, named_keys = set(), [], set(), set()
    proof_at, guess_at = {}, {}
    named = False
    for pi, g in enumerate(parts):
        for i, s in enumerate(g.get("sources") or []):
            k = (str(s.get("provider")), str(s.get("stream_id")))
            if s.get("stream_id") in (None, "") or k in off or is_uhd(s):
                continue
            if s.get("evidence") is True:
                proven.add(k)
                proof_at.setdefault(k, (pi, i))
                named_keys.add(k)
            elif "evidence" in s:
                guess_at.setdefault(k, (pi, i))
                named_keys.add(k)
            named = named or "evidence" in s
            if k in seen:
                continue
            seen.add(k)
            found.append(s)
    # Keep the order match.find ranked (proof before guesses, then provider priority). Stored refs carry no
    # name and arrive in the plan's order already, so an all-stored list keeps it too. A grouped card has
    # several parts, each ranked separately: merge their named sources across parts by evidence (a proof in
    # any part counts for that stream) and provider priority, keeping match's within-part order as the
    # tie-breaker. Unproven stored refs keep their stored order ahead of fresh guesses (CodeRabbit reviews).
    if named and len(parts) > 1:
        order = {str(p.get("id")): i for i, p in enumerate(config.get("providers") or [])}
        pos = {id(s): i for i, s in enumerate(found)}

        def merge_key(s):
            k = (str(s.get("provider")), str(s.get("stream_id")))
            if k in proven:
                return 0, order.get(k[0], len(order)), proof_at.get(k, (len(parts), 0))
            if k not in named_keys:
                return 1, pos[id(s)]
            return 2, order.get(k[0], len(order)), guess_at.get(k, (len(parts), 0))

        found.sort(key=merge_key)
    refs = [{"provider": s.get("provider"), "stream_id": str(s.get("stream_id"))} for s in found]
    # Keep matched refs for rechecking stored games even after they leave the index.
    if candidates is not None:
        candidates.extend(refs)
    playable = []
    for ref in refs:
        pid = str(ref["provider"])
        if pid in fc:
            if pid not in fc_catalogs:
                rows = (catalog.load(pid) or {}).get("streams") or []
                fc_catalogs[pid] = {str(r["stream_id"]) for r in rows if not r.get("fc_state")} if rows else None
            ids = fc_catalogs[pid]
            if ids is not None and ref["stream_id"] not in ids:
                continue
        playable.append(ref)
    return playable


def _name(g, parts):
    teams = [t.get("name") for t in g.get("teams") or [] if t.get("name")]
    if len(teams) == 2:
        return "%s v %s" % (teams[1], teams[0])     # teams are [away, home]: the home side first
    title = parts[0].get("title") or ""
    if len(parts) > 1:    # a card is named for the event, not its first part
        title = re.sub(r"[\s:|-]+$", "", common._CARD_PART.sub("", title)).strip() or title
    return title


def _when(epoch, config):
    try:
        return datetime.datetime.fromtimestamp(epoch, common._zone(config)).strftime("%a %b %-d %H:%M")
    except Exception:  # noqa: BLE001 - the time is only for the message
        return time.strftime("%b %d %H:%M", time.localtime(epoch))


def plan(config, now=None, health=None, games=None):
    """Store the game channels due now, and return {number: assignment}. health (a FeedHealth) gets one bell note
    per chosen game left out; games (index games) default to the index's followed games. When the stored channels
    change, the lineups' XMLTV files are rebuilt from their last full refresh (xmltv.refresh_events), so a game
    channel added since is in the guide that Xtream and HDHomeRun clients read, not only in the playlist.
    Never raises."""
    now = time.time() if now is None else now
    with _lock:
        before = _load()["channels"]
        try:
            out = _plan(config or {}, now, health, games)
        except Exception:  # noqa: BLE001 - the stored channels stay as they were
            log.exception("game channel plan failed")
            return before
    global _owed
    if out != before or _owed:
        try:
            from app.guide import xmltv
            xmltv.refresh_events(config or {})
            _owed = False
        except Exception:  # noqa: BLE001 - the next plan tries again
            _owed = True
            log.exception("could not add the game channels to the guide")
    return out


def _lead(key, members):
    """The game a unit (a game, or a fight card's parts) is named and enriched for: the one of its key, else the first."""
    parts = sorted((g for g, _ in members), key=lambda g: (g["start"], g["key"]))
    return next((g for g in parts if g["key"] == key), parts[0])


def _plan(config, now, health, games):
    state = _load()
    old = copy.deepcopy(state)
    stored = _renamed(state["channels"])
    if games is None:
        from . import index
        games = index.followed(*guide.follows(config), guide.picks(config))
    games = with_stored(games, stored)
    hold = {p["key"]: int(n) for n, a in stored.items() for p in a.get("parts") or []}
    owner = {p["key"]: a["game_key"] for a in stored.values() for p in a.get("parts") or []}
    ids = {a["game_key"]: a["channel_id"] for a in stored.values() if isinstance(a.get("channel_id"), int)}
    next_id = state["next_id"]
    planned = guide.plan(games, config, now, held=hold)

    units = {}
    for g in games:
        p = planned.get(g["key"])
        if p and p["state"] != "no_time":       # an untimed game: no channel, and no bell (nothing was left out)
            units.setdefault(p.get("card") or g["key"], []).append((g, p))
    channels, notified = {}, {k: e for k, e in state["notified"].items() if e > now}
    from . import plugins
    info = plugins.enrich(config, [g for members in units.values() for g, _ in members])   # local reads only, never a request
    fc_catalogs = {}
    for key, members in units.items():
        parts = sorted((g for g, _ in members), key=lambda g: (g["start"], g["key"]))
        p = members[0][1]
        lead = _lead(key, members)
        end = max(guide.end(g) for g in parts)
        number = p["channel"]
        if number is None:
            if key not in notified and health is not None:
                text = OVERFLOW % (_name(lead, parts), _when(lead["start"], config), guide.LIMIT)
                health.note("overflow", _name(lead, parts), text, now)
                notified[key] = end
            continue
        game_key = next((owner[g["key"]] for g in parts if g["key"] in owner), key)
        if p["from"] > now and not any(g["key"] in owner for g in parts):
            continue    # not due yet
        logo = next((t.get("logo") for t in reversed(lead.get("teams") or []) if t.get("logo")), "") or ""
        league = lead.get("league") or {}
        # A PPV has no home team. Use its artwork on the channel as well as on the program.
        if not lead.get("teams"):
            logo = info.get(lead["key"], {}).get("image") or league.get("logo") or ""
        held_entry = stored.get(str(number))
        if held_entry is not None and held_entry.get("game_key") != game_key and held_entry.get("end", 0) > now:
            channels[str(number)] = held_entry    # a retained postponed game still holds this number: keep its entry
            continue
        cid = ids.get(game_key)
        if cid is None:
            cid, next_id = next_id, next_id + 1
        candidates = []
        streams = _streams(parts, config, fc_catalogs, candidates)
        channels[str(number)] = {
            **({"candidates": candidates} if candidates != streams else {}),
            "game_key": game_key, "channel_id": cid, "from": p["from"], "end": end, "by": p["by"], "name": _name(lead, parts),
            "logo": logo, "league": {"key": lead.get("league_key"), "name": league.get("name"),
                                     **({"logo": league["logo"]} if league.get("logo") else {})},
            "sport": lead.get("sport"), "teams": [{f: t.get(f) for f in ("key", "name", "logo")}
                                                  for t in lead.get("teams") or []],
            "start": parts[0]["start"], "stop": lead.get("stop"),
            # "final" is stored so the early end holds once the index no longer lists the game
            "parts": [{"key": g["key"], "title": g.get("title") or "", "start": g["start"], "stop": g.get("stop"),
                       **({"main_start": g["main_start"]} if g.get("main_start") else {}),
                       **({"guide_stop": g["guide_stop"]} if g.get("guide_stop") else {}),
                       **({"info": info[g["key"]]} if len(parts) > 1 and g["key"] in info else {}),
                       **({"final": True} if g.get("final") else {})} for g in parts],
            "streams": streams, **({"info": info[lead["key"]]} if lead["key"] in info else {})}
    state = {"channels": channels, "notified": notified, "next_id": next_id}
    if state != old:
        try:
            configmod.atomic_write(path(), json.dumps(state, sort_keys=True).encode("utf-8"))
        except OSError:
            log.exception("could not write %s", path())
    return channels


def _seeded_path():
    return os.path.join(configmod.DATA_DIR, "sports-seeded.json")


def _seeded_teams():
    """Team keys already seeded from event groups (one-time migration memory, its own file next to the
    stored game channels): a team the user unfollows stays unfollowed across restarts and saves."""
    try:
        with open(_seeded_path(), encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get("teams") or []) if isinstance(data, dict) else set()
    except (OSError, ValueError):
        return set()


def seed_follows(store):
    """Seed Sports guide follows from existing team event groups (D1 migration, Dec 2026 review).

    D1 removed slot/team channels from every output, but nothing carried an existing teams setup over: a
    lineup silently lost those channels with no game channels in their place until the user re-followed by
    hand. For each teams-tagged group: the league key comes from the index alias table (the tag's ESPN path
    or tsdb id), and each channel in the group whose name matches exactly one of that league's index teams
    (events._same_team levels, as team_state matches) becomes a team follow. Slots tags carry no league, so
    they seed nothing. Each team seeds ONCE: seeded keys are remembered in sports-seeded.json, so unfollowing
    a seeded team is never undone by the next save or restart (RevEngine review). Returns how many follows
    were added. Never raises."""
    added = []
    try:
        with _lock:
            return _seed_follows(store, added)
    except Exception:  # noqa: BLE001 - seeding never stops coax; the next cycle retries
        log.exception("sports follow seeding failed")
    return 0


def _seed_follows(store, added):
    cfg = store.get()
    entries = ((cfg.get("sports") or {}).get("guide") or [])
    seeded = _seeded_teams()
    have = {(e.get("kind"), e.get("key")) for e in entries if isinstance(e, dict)}
    from . import index as sports_index
    league_keys = {}
    resolved = set()
    for ch in cfg.get("channels") or []:
        try:
            tag, stream = events._event_stream(cfg, ch)
        except Exception:  # noqa: BLE001 - one bad channel never stops the seeding
            continue
        if not tag or tag.get("kind") != "teams":
            continue
        ref = tag.get("league") or ""
        source, ref_id = ("thesportsdb", ref.split(":", 1)[1]) if ref.startswith("tsdb:") else ("espn", ref)
        if not ref_id:
            continue
        league_key = league_keys.get((source, ref_id))
        if league_key is None:
            league_key = sports_index.league_key_for(source, ref_id) or ""
            league_keys[(source, ref_id)] = league_key
        if not league_key:
            continue
        league = sports_index.league(league_key)
        if not league:
            continue
        name = ch.get("name") or (stream or {}).get("name") or ""
        team_key = None
        for level in (0, 1):
            hits = [t for t in league["teams"] if events._same_team(name, t.get("name") or "", level)]
            if len(hits) == 1:
                team_key = hits[0]["key"]
                break
            if len(hits) > 1:
                break
        if team_key:
            resolved.add(team_key)
            if team_key not in seeded and ("team", team_key) not in have:
                added.append(team_key)
    if added:
        # Through the same LIMIT gate the UI follows use (RevEngine review): seeded follows must not silently
        # exceed what the planner can place (which would raise overflow notes for games nobody chose). Teams
        # are added in sorted order until the gate refuses; refused ones are not remembered, so a later cycle
        # (games ended, room freed) can still seed them.
        accepted = []
        for k in sorted(added):
            trial = dict(cfg)
            trial["sports"] = dict(cfg.get("sports") or {},
                                   guide=list(entries) + [{"kind": "team", "key": x} for x in accepted + [k]])
            games = sports_index.followed(*guide.follows(trial), guide.picks(trial))
            if guide.check(games, cfg, trial, time.time()):
                log.info("sports: seeding stopped at %s: the guide's game-channel limit", k)
                break
            accepted.append(k)
        added = accepted
    count = 0
    if added:
        def mutate(c):
            guide_list = c.setdefault("sports", {}).setdefault("guide", [])
            known = {(e.get("kind"), e.get("key")) for e in guide_list if isinstance(e, dict)}
            fresh = [k for k in added if ("team", k) not in known]
            for k in fresh:
                guide_list.append({"kind": "team", "key": k})
            return len(fresh)
        count = store.update(mutate) or 0
        if count:
            log.info("sports: followed %d team(s) from existing team channels (%s)", count, ", ".join(added))
    # Remember every team this pass resolved that is in the guide now (seeded now or followed by hand):
    # seeding is once per team, so an unfollow is never undone by a later save or restart. Teams the LIMIT
    # gate refused are not remembered: a later cycle seeds them when room frees.
    remembered = seeded | (resolved & ({k for kind, k in have if kind == "team"} | set(added)))
    if remembered != seeded:
        try:
            configmod.atomic_write(_seeded_path(), json.dumps({"teams": sorted(remembered)}).encode("utf-8"))
        except OSError:
            log.exception("could not remember the seeded sports teams")
    return count


def channel(number, a):
    """The channel dict of one stored game channel, shaped like a config channel."""
    n = int(number)
    ch = configmod.default_channel()
    ch.update({"id": str(a["channel_id"]), "uuid": "game-%d" % n, "number": str(n), "name": a.get("name") or "",
               "logo": a.get("logo") or "", "group": GROUP, "enabled": True,
               "streams": [dict(s) for s in a.get("streams") or []]})
    ch["guide"].update({"mode": "xmltv", "xmltv_id": "coax-game-%d" % n})
    ch["game"] = {"key": a["game_key"], "start": a.get("start"), "end": a.get("end"), "sport": a.get("sport"),
                  "league": a.get("league"), "teams": a.get("teams") or [], "parts": a.get("parts") or [],
                  "info": a.get("info") or {}}
    ch["game_number"] = n
    return ch


def channels(config=None, now=None):
    """The live game channels (stored, from reached, end not passed), by number. config is unused for now: the
    stored plan already reflects it."""
    now = time.time() if now is None else now
    return [channel(n, a) for n, a in sorted(_load()["channels"].items(), key=lambda kv: int(kv[0]))
            if a.get("from", 0) <= now < a.get("end", 0) and isinstance(a.get("channel_id"), int)]


def find(config=None, uuid=None, id=None, now=None):
    """The live game channel with this uuid (game-<n>) or channel id (its channel_id), else None."""
    return next((c for c in channels(config, now) if (uuid is not None and c["uuid"] == str(uuid))
                 or (id is not None and c["id"] == str(id))), None)
