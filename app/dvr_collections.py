"""Channel collections: a lineup's groups as Channels DVR Channel Collections, kept current by coax.

A lineup lists the groups it puts in Channels DVR (lineup["collections"]); cfg["dvr_collections"] records, per group
name, the DVR collection coax writes to: "mine" (coax made it) or "shared" (the user's, coax adds to it). A collection
holds `coax-<channel id>` entries, the channel ids of the lineup M3U.

Ownership is by slug and by the entries coax added (the state file, {slug: [entries]}), never by name. In any
collection coax only ever removes what it added: an entry that was there before coax would add it is never claimed.
A record also keeps the collection's name as it was when coax linked it ("name"). A slug whose collection now has
another name is not coax's to touch (the user renamed it, or Channels DVR is another server whose slug happens to
match): coax forgets the record and makes no call on it. A collection coax made is deleted only while every entry in
it is coax's; otherwise coax takes out its own entries and leaves the collection to the user.

DVR endpoints (probed 2026-12-03; PUT merges, so coax sends {"items": [...]} only and never rewrites other fields):
  GET    /dvr/collections/channels            [{slug, name, items, keywords?, categories?, genres?, ...}]
  POST   /dvr/collections/channels/new        {name, items} -> the new collection with its slug
  PUT    /dvr/collections/channels/{slug}     {"items": [...]}
  DELETE /dvr/collections/channels/{slug}
"""

import json
import logging
import os

from app import channels_dvr
from app import config as configmod
from app.guide import output

log = logging.getLogger("coax.dvr")

STATE_FILE = "dvr_collections.json"
PATH = "/dvr/collections/channels"


def entry(channel_id):
    return "coax-%s" % channel_id


def _same(a, b):
    return (a or "").strip().casefold() == (b or "").strip().casefold()


def label(name, rec):
    """The name of the DVR collection a record writes to."""
    return "%s (coax)" % name if rec.get("separate") else name


def linked(cur, name, rec):
    """True while the DVR collection under a record's slug is still the one coax linked (the same name)."""
    return _same(cur.get("name"), rec.get("name") or label(name, rec))


def desired(cfg):
    """Group name -> coax entries, over every lineup in Channels DVR that switches the group on (lineups in config
    order, then M3U order, no duplicates). A group switched on with no channels maps to []."""
    out = {}
    for lineup in cfg.get("lineups") or []:
        groups = lineup.get("collections") or []
        if not lineup.get("dvr") or not groups:
            continue
        listed = output.dvr_rows(cfg, output.grouped(cfg, lineup["id"]))   # its own group, and its TV lineup's when numbered from it
        for name in groups:
            entries = out.setdefault(name, [])
            for ch, names in listed:
                e = entry(ch.get("id"))
                if name in names and e not in entries:
                    entries.append(e)
    games(cfg, out)
    return out


def games(cfg, out):
    """The game channels' collection (app.sports.channels.GROUP), kept for every lineup in Channels DVR that lists
    them while anything is in the sports guide, without a switch: made at the first sync, added to when the user
    already has one by that name, kept empty between games, and taken away (coax's own) once nothing is followed. Entries are the game channels' own ids (coax-game-<n>)."""
    from app.sports import channels
    lineups = [l for l in cfg.get("lineups") or [] if l.get("dvr") and output.carries_games(l)]
    if not lineups or not (cfg.get("sports") or {}).get("guide"):     # nothing followed: no collection
        return
    entries = out.setdefault(channels.GROUP, [])
    for lineup in lineups:
        for ch, _number, _name in output.dvr_rows(cfg, output.games(cfg, lineup)):
            e = output.tvg_id(ch)
            if e not in entries:
                entries.append(e)


def import_all(store, call=None):
    """Lineups that import every group (collections_all): each group of theirs not switched on yet, and not switched
    off by hand there (collections_off), is switched on, a group that appeared since too. A name Channels DVR
    already has is added to, so the channels the user put there stay; else coax makes the collection. Returns how
    many groups it switched on. Raises DvrError."""
    call = call or channels_dvr._call
    count = 0
    for lineup_id in [l["id"] for l in store.get().get("lineups") or [] if l.get("dvr") and l.get("collections_all")]:
        cfg = store.get()
        lineup = output.find_lineup(cfg, lineup_id)
        if lineup is None:
            continue
        skip = set(lineup.get("collections") or []) | set(lineup.get("collections_off") or [])
        for name in dict.fromkeys(g for _ch, names in output.grouped(cfg, lineup_id) for g in names):
            if name in skip:
                continue
            cfg = store.get()
            current = output.find_lineup(cfg, lineup_id)
            if not current or not current.get("dvr") or not current.get("collections_all"):
                break
            if name in (current.get("collections") or []) or name in (current.get("collections_off") or []):
                continue
            created = set()
            rec = None if name in (cfg.get("dvr_collections") or {}) else new_record(cfg, name, "shared", call, created)

            def mutate(c, name=name, rec=rec):
                target = output.find_lineup(c, lineup_id)
                if (not target or not target.get("dvr") or not target.get("collections_all")
                        or name in (target.get("collections_off") or []) or name in (target.get("collections") or [])):
                    return False
                if rec is None and name not in (c.get("dvr_collections") or {}):
                    return False
                target["collections"] = list(target.get("collections") or []) + [name]
                if rec is not None:
                    c.setdefault("dvr_collections", {}).setdefault(name, rec)
                return True
            count += bool(store.update(mutate))
            if rec and rec["slug"] in created:
                # An edit during the POST can cancel the import or claim the group with another slug.
                path = "%s/%s" % (PATH, rec["slug"])
                if any(r.get("slug") == rec["slug"] for r in (store.get().get("dvr_collections") or {}).values()):
                    continue
                try:
                    cur = call(cfg, "GET", path, missing_ok=True)
                    if not isinstance(cur, dict) or not linked(cur, name, rec) or cur.get("items") != []:
                        continue
                    records = store.get().get("dvr_collections") or {}
                    if not any(r.get("slug") == rec["slug"] for r in records.values()):
                        call(cfg, "DELETE", path, missing_ok=True)
                except channels_dvr.DvrError:
                    log.warning("Channel collections: could not clean up an unclaimed collection after import")
    return count


def find_clash(dvr_cols, name):
    """The DVR collection whose name matches `name` (case-insensitive, spaces trimmed), or None."""
    for c in dvr_cols or []:
        if _same(c.get("name"), name):
            return c
    return None


def theirs(cfg, dvr_cols):
    """The DVR collections that no group of coax writes to."""
    ours = {str(r.get("slug")) for r in (cfg.get("dvr_collections") or {}).values() if r.get("slug")}
    return [c for c in dvr_cols or [] if str(c.get("slug")) not in ours]


def listing(cfg, call):
    """GET the Channel collections, checked: a list of objects that each have a slug. Anything else raises DvrError,
    so a broken answer is never read as "these collections are gone" or "there is no clash"."""
    cols = call(cfg, "GET", PATH)
    if not isinstance(cols, list) or not all(isinstance(c, dict) and str(c.get("slug") or "") for c in cols):
        raise channels_dvr.DvrError("Channels DVR answered the Channel collections list with something coax cannot "
                                    "read; nothing was changed")
    return cols


def create(cfg, call, name, items, before, created=None):
    """POST a new collection and return its slug. If the answer is lost, list again and adopt the collection with
    that name that was not there before (`before`: the slugs listed before the POST), so a retry never makes a
    second one."""
    try:
        made = call(cfg, "POST", PATH + "/new", {"name": name, "items": list(items)})
    except channels_dvr.DvrError:
        try:
            cols = listing(cfg, call)
        except channels_dvr.DvrError:
            cols = []
        for c in cols:
            if str(c.get("slug")) not in before and _same(c.get("name"), name):
                log.info("Channel collection %r created in Channels DVR (its answer was lost)", name)
                return str(c.get("slug"))
        raise
    slug = str(made.get("slug") or "") if isinstance(made, dict) else ""
    if not slug:
        raise channels_dvr.DvrError("Channels DVR did not return the new collection's id")
    log.info("Channel collection %r created in Channels DVR (%d channels)", name, len(items))
    if created is not None:   # an adopted slug is never ours to discard after a canceled import
        created.add(slug)
    return slug


def merge(current, added, want):
    """(items, entries coax owns afterwards) for one collection. Entries coax did not add stay; coax's own stay while
    wanted; wanted ones missing go at the end. Order is kept, so an unchanged group never rewrites the collection."""
    appended = [e for e in want if e not in current]
    items = [e for e in current if e not in added or e in want] + appended
    return items, [e for e in added if e in want and e in current] + appended


def plan(cfg, dvr_cols, state, want=None):
    """The DVR calls that bring every recorded collection in line with the config, and the state after them.

    Ops, in order: {"op": "create", "name", "body"}, {"op": "put", "slug", "body", "added": [..] or None (forget the
    slug)}, {"op": "delete", "slug"}, {"op": "forget", "name"} (drop the record; no DVR call). A group switched on
    with no record is skipped: the record is made when the user switches it on, after the name clash question."""
    want = desired(cfg) if want is None else want
    records = cfg.get("dvr_collections") or {}
    by_slug = {str(c.get("slug")): c for c in dvr_cols or []}
    others = theirs(cfg, dvr_cols)
    new_state = {k: list(v) for k, v in (state or {}).items()}
    ops = []
    for name, rec in records.items():
        slug = rec.get("slug") or ""
        mine = rec.get("mode") == "mine"
        cur = by_slug.get(slug) if slug else None
        if cur is not None and not linked(cur, name, rec):
            # Renamed, or another Channels DVR: not the collection coax linked. Leave it alone and forget it.
            new_state.pop(slug, None)
            ops.append({"op": "forget", "name": name})
            continue
        added = new_state.get(slug, [])
        if name not in want:                      # switched off everywhere
            if cur is not None:
                current = cur.get("items") or []
                if mine and all(e in added for e in current):
                    ops.append({"op": "delete", "slug": slug})
                else:                             # the user's, or coax's with entries the user added: take out ours
                    items, _ = merge(current, added, [])
                    if items != current:
                        ops.append({"op": "put", "slug": slug, "body": {"items": items}, "added": None,
                                    "prev": list(added), "want": []})
            new_state.pop(slug, None)
            ops.append({"op": "forget", "name": name})
            continue
        if cur is None:
            new_state.pop(slug, None)
            if mine and find_clash(others, label(name, rec)) is None:   # coax's collection is gone: make it again
                ops.append({"op": "create", "name": name, "body": {"name": label(name, rec), "items": list(want[name])}})
            else:   # the user deleted theirs, or made one by that name: forget it, a new switch-on asks again
                ops.append({"op": "forget", "name": name})
            continue
        current = list(cur.get("items") or [])
        items, new_add = merge(current, added, want[name])
        if items != current:
            ops.append({"op": "put", "slug": slug, "body": {"items": items}, "added": new_add,
                        "prev": list(added), "want": list(want[name])})
        new_state[slug] = new_add
    return ops, new_state


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.exception("could not read %s; starting with no record of coax's collection entries", path)
        return {}


def _save_state(path, state):
    configmod.atomic_write(path, json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8"))


def _set_record(store, name, rec, expect=None):
    """Write (or with rec None drop) a group's record. With `expect`, only while the record is still that one: an
    answer the user gave meanwhile wins over what the sync planned from the config it read. Dropping a record also
    switches the group off in every lineup, so a switch never shows on with nothing behind it (switching it on
    again asks again). Returns False, writing nothing, when the record is not `expect` or nothing would change."""
    def unchanged(c):
        records = c.get("dvr_collections") or {}
        if expect is not None and records.get(name) != expect:
            return True
        if rec is None:
            return name not in records and not any(name in (l.get("collections") or []) for l in c.get("lineups") or [])
        return records.get(name) == rec

    if unchanged(store.get()):
        return False

    def mutate(c):
        if unchanged(c):
            return False
        records = c.setdefault("dvr_collections", {})
        if rec is None:
            records.pop(name, None)
            for lineup in c.get("lineups") or []:
                if name in (lineup.get("collections") or []):
                    lineup["collections"] = [g for g in lineup["collections"] if g != name]
        else:
            records[name] = rec
        return True
    return store.update(mutate)


def _put(cfg, call, state_path, state, slug, prev, current, items):
    """PUT a collection's items. Coax's new entries are claimed before the write, so a write that lands but whose
    answer is lost still leaves them coax's; if the write fails, the collection is read again and only what landed
    stays claimed (an entry that never reached the DVR is never coax's, or a later hand entry would be taken out)."""
    new = [e for e in items if e not in current]
    state[slug] = list(dict.fromkeys(list(prev) + new))
    _save_state(state_path, state)
    try:
        call(cfg, "PUT", "%s/%s" % (PATH, slug), {"items": items})
    except channels_dvr.DvrError:
        try:
            after = call(cfg, "GET", "%s/%s" % (PATH, slug), missing_ok=True)
            landed = set(after.get("items") or []) if isinstance(after, dict) else set()
        except channels_dvr.DvrError:
            landed = set()
        state[slug] = list(dict.fromkeys(list(prev) + [e for e in new if e in landed]))
        _save_state(state_path, state)
        raise


def sync(store, state_path, call=None):
    """Run plan() on the current config against the DVR. State and records are saved after each call, so a failure
    halfway leaves nothing that the next run would misread. Returns {"ok", "error", "changed"}; never raises.
    Callers hold the Syncer's collections_lock, as the API does around a switch, so the two never interleave."""
    call = call or channels_dvr._call
    result = {"ok": True, "error": "", "changed": 0}
    try:
        result["changed"] += import_all(store, call)
    except Exception as exc:  # noqa: BLE001 - the groups already on are still kept current below
        log.warning("Channel collections: could not switch new groups on: %s", exc)
        result.update(ok=False, error="could not switch new groups on: %s" % exc)   # shown; the next pass retries
    cfg = store.get()
    wanted = desired(cfg)
    if not cfg.get("dvr_collections") and not wanted:
        return result
    state = load_state(state_path)
    try:
        from app.sports.channels import GROUP
        if GROUP in wanted and GROUP not in (cfg.get("dvr_collections") or {}):     # games: no switch, no question
            rec = new_record(cfg, GROUP, "shared", call)
            store.update(lambda c: c.setdefault("dvr_collections", {}).setdefault(GROUP, rec) is rec)
            cfg = store.get()
            result["changed"] += 1
        listed = listing(cfg, call)
        on = [n for n, r in (cfg.get("dvr_collections") or {}).items() if r.get("slug") and n in wanted]
        if on and not listed:
            # An empty answer while groups are on is not "they are all gone": acting on it would forget every
            # record and make duplicates. Change nothing and try again next pass. Once those groups are switched
            # off, an empty list is believed, so a real "deleted them all" can always be cleared.
            raise channels_dvr.DvrError("Channels DVR listed no Channel collections; nothing was changed. If you "
                                        "deleted them, switch those groups off")
        before = {str(c.get("slug")) for c in listed}
        ops, final = plan(cfg, listed, state, want=wanted)
        records = cfg.get("dvr_collections") or {}
        for op in ops:
            kind = op["op"]
            if kind == "create":
                name = op["body"]["name"]
                slug = create(cfg, call, name, op["body"]["items"], before)
                before.add(slug)
                new = dict(records[op["name"]], slug=slug, name=name)
                if not _set_record(store, op["name"], new, expect=records[op["name"]]):
                    call(cfg, "DELETE", "%s/%s" % (PATH, slug), missing_ok=True)   # the user answered meanwhile
                    continue
                state[slug] = list(op["body"]["items"])
                final[slug] = list(op["body"]["items"])
            elif kind == "put":
                slug = op["slug"]
                # Merge against the collection as it is now, not as the pass read it, so an entry added by hand
                # meanwhile stays. The DVR has no conditional write; this narrows the window to one request.
                fresh = call(cfg, "GET", "%s/%s" % (PATH, slug), missing_ok=True)
                if not isinstance(fresh, dict):     # deleted meanwhile: the next pass sees it gone
                    if op["added"] is not None and slug in state:
                        final[slug] = state[slug]   # claim nothing that was not written
                    else:                           # being cleaned up, or never claimed: keep no claim at all
                        state.pop(slug, None)
                        final.pop(slug, None)
                    continue
                current = list(fresh.get("items") or [])
                items, owned = merge(current, op["prev"], op["want"])
                if items != current:
                    _put(cfg, call, state_path, state, slug, op["prev"], current, items)
                if op["added"] is None:
                    state.pop(slug, None)
                    final.pop(slug, None)
                else:
                    state[slug] = owned
                    final[slug] = owned
            elif kind == "delete":
                call(cfg, "DELETE", "%s/%s" % (PATH, op["slug"]), missing_ok=True)
                state.pop(op["slug"], None)
                log.info("Channel collection %s deleted from Channels DVR", op["slug"])
            elif kind == "forget":
                _set_record(store, op["name"], None, expect=records[op["name"]])
                continue
            result["changed"] += 1
            _save_state(state_path, state)
        if final != load_state(state_path):
            _save_state(state_path, final)
    except channels_dvr.DvrError as exc:
        result.update(ok=False, error=exc.message)
        log.warning("Channel collections sync failed: %s", exc.message)
    except Exception as exc:  # noqa: BLE001 - the syncer must never raise
        result.update(ok=False, error=str(exc))
        log.exception("Channel collections sync failed")
    return result


# ------------------------------------------------------------ switching a group on, and changing the answer

class Clash(Exception):
    """A group is switched on for the first time and the user already has a collection with its name."""

    def __init__(self, collection):
        super().__init__("Channels DVR already has a collection named %s" % collection.get("name"))
        self.collection = collection


def state_path(store):
    return os.path.join(os.path.dirname(store.path), STATE_FILE)


def new_record(cfg, name, clash=None, call=None, created=None):
    """The dvr_collections record for a group switched on with no record yet. A collection of the user's with the
    same name raises Clash unless `clash` answers it: "shared" adds to theirs, "mine" makes "<name> (coax)".
    Without a clash, coax makes a collection named after the group. Items come with the next sync."""
    call = call or channels_dvr._call
    cols = listing(cfg, call)
    before = {str(c.get("slug")) for c in cols}
    # A collection another group already writes to is never "yours": two names sharing one would fight over it.
    found = find_clash(theirs(cfg, cols), name)
    if found is not None:
        if clash == "shared":
            return {"mode": "shared", "slug": str(found.get("slug")), "name": found.get("name") or name}
        if clash != "mine":
            raise Clash(found)
        sep = "%s (coax)" % name
        return {"mode": "mine", "slug": create(cfg, call, sep, [], before), "separate": True, "name": sep}
    return {"mode": "mine", "slug": create(cfg, call, name, [], before, created), "name": name}


def change_mode(cfg, store, path, name, mode, call=None):
    """Move a group from the user's collection to coax's own, or back: take coax's entries out of the old one
    (delete it when coax made it and nothing of the user's is in it), then record the new one. Returns the record."""
    call = call or channels_dvr._call
    rec = (cfg.get("dvr_collections") or {}).get(name)
    if rec is None or rec.get("mode") == mode:
        return rec
    slug = rec.get("slug") or ""
    cols = listing(cfg, call)
    before = {str(c.get("slug")) for c in cols}
    new = None
    if mode == "shared":
        found = find_clash(theirs(cfg, cols), name)
        if found is None:                     # no collection of the user's by that name: nothing to add to
            raise channels_dvr.DvrError("Channels DVR has no collection of yours with this group's name", 400)
        new = {"mode": "shared", "slug": str(found.get("slug")), "name": found.get("name") or name}
    # The old collection is cleaned up before anything new is made, so a failure here leaves no orphan: the record
    # stays as it was and the next sync puts coax's entries back where they were.
    state = load_state(path)
    if slug:
        cur = call(cfg, "GET", "%s/%s" % (PATH, slug), missing_ok=True)
        if isinstance(cur, dict) and linked(cur, name, rec):
            added = state.get(slug, [])
            current = cur.get("items") or []
            if rec.get("mode") == "mine" and all(e in added for e in current):
                call(cfg, "DELETE", "%s/%s" % (PATH, slug), missing_ok=True)
            else:
                items = [e for e in current if e not in added]
                if items != current:
                    call(cfg, "PUT", "%s/%s" % (PATH, slug), {"items": items})
        if slug in state:
            state.pop(slug)
            _save_state(path, state)
    if new is None:
        sep = "%s (coax)" % name
        new = {"mode": "mine", "slug": create(cfg, call, sep, [], before), "separate": True, "name": sep}
    _set_record(store, name, new)
    return new
