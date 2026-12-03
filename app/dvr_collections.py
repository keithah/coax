"""Channel collections: a lineup's groups as Channels DVR Channel Collections, kept current by coax.

A lineup lists the groups it puts in Channels DVR (lineup["collections"]); cfg["dvr_collections"] records, per group
name, the DVR collection coax writes to: "mine" (coax made it, its items are all coax's) or "shared" (the user's, coax
adds to it). A collection holds `coax-<channel id>` entries, the channel ids of the lineup M3U.

Ownership is by slug and by the entries coax added (the state file, {slug: [entries]}), never by name. In a shared
collection coax only ever removes what it added: an entry that was there before coax would add it is never claimed.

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


def desired(cfg):
    """Group name -> coax entries, over every lineup in Channels DVR that switches the group on (lineups in config
    order, then M3U order, no duplicates). A group switched on with no channels maps to []."""
    out = {}
    for lineup in cfg.get("lineups") or []:
        groups = lineup.get("collections") or []
        if not lineup.get("dvr") or not groups:
            continue
        listed = output.listed_channels(cfg, lineup["id"])
        for name in groups:
            entries = out.setdefault(name, [])
            for ch in listed:
                e = entry(ch.get("id"))
                if (ch.get("group") or "") == name and e not in entries:
                    entries.append(e)
    return out


def find_clash(dvr_cols, name):
    """The DVR collection whose name matches `name` (case-insensitive, spaces trimmed), or None."""
    for c in dvr_cols or []:
        if _same(c.get("name"), name):
            return c
    return None


def merge(current, added, want):
    """(items, entries coax owns afterwards) for one collection. Entries coax did not add stay; coax's own stay while
    wanted; wanted ones missing go at the end. Order is kept, so an unchanged group never rewrites the collection."""
    appended = [e for e in want if e not in current]
    items = [e for e in current if e not in added or e in want] + appended
    return items, [e for e in added if e in want and e in current] + appended


def plan(cfg, dvr_cols, state):
    """The DVR calls that bring every recorded collection in line with the config, and the state after them.

    Ops, in order: {"op": "create", "name", "body"}, {"op": "put", "slug", "body", "added": [..] or None (forget the
    slug)}, {"op": "delete", "slug"}, {"op": "forget", "name"} (drop the record; no DVR call). A group switched on
    with no record is skipped: the record is made when the user switches it on, after the name clash question."""
    want = desired(cfg)
    records = cfg.get("dvr_collections") or {}
    by_slug = {str(c.get("slug")): c for c in dvr_cols or []}
    new_state = {k: list(v) for k, v in (state or {}).items()}
    ops = []
    for name, rec in records.items():
        slug = rec.get("slug") or ""
        mine = rec.get("mode") == "mine"
        cur = by_slug.get(slug) if slug else None
        added = new_state.get(slug, [])
        if name not in want:                      # switched off everywhere
            if cur is not None:
                if mine:
                    ops.append({"op": "delete", "slug": slug})
                else:
                    items, _ = merge(cur.get("items") or [], added, [])
                    if items != (cur.get("items") or []):
                        ops.append({"op": "put", "slug": slug, "body": {"items": items}, "added": None,
                                    "prev": list(added), "want": []})
            new_state.pop(slug, None)
            ops.append({"op": "forget", "name": name})
            continue
        if cur is None:
            new_state.pop(slug, None)
            if mine:                              # coax's collection is gone: make it again
                label = "%s (coax)" % name if rec.get("separate") else name
                ops.append({"op": "create", "name": name, "body": {"name": label, "items": list(want[name])}})
            else:                                 # the user deleted theirs: forget it, a new switch-on asks again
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
    again asks again)."""
    def mutate(c):
        records = c.setdefault("dvr_collections", {})
        if expect is not None and records.get(name) != expect:
            return False
        if rec is None:
            records.pop(name, None)
            for lineup in c.get("lineups") or []:
                if name in (lineup.get("collections") or []):
                    lineup["collections"] = [g for g in lineup["collections"] if g != name]
        else:
            records[name] = rec
        return True
    return store.update(mutate)


def sync(store, state_path, call=None):
    """Run plan() on the current config against the DVR. State and records are saved after each call, so a failure
    halfway leaves nothing that the next run would misread. Returns {"ok", "error", "changed"}; never raises.
    Callers hold the Syncer's collections_lock, as the API does around a switch, so the two never interleave."""
    call = call or channels_dvr._call
    cfg = store.get()
    result = {"ok": True, "error": "", "changed": 0}
    if not cfg.get("dvr_collections") and not desired(cfg):
        return result
    state = load_state(state_path)
    try:
        listed = call(cfg, "GET", PATH)
        wanted = desired(cfg)
        on = [n for n, r in (cfg.get("dvr_collections") or {}).items() if r.get("slug") and n in wanted]
        if not isinstance(listed, list) or (on and not listed):
            # An empty or broken answer while groups are on is not "they are all gone": acting on it would forget
            # every record and make duplicates. Change nothing and try again next pass. Once those groups are
            # switched off, an empty list is believed, so a real "deleted them all" can always be cleared.
            raise channels_dvr.DvrError("Channels DVR listed no Channel collections; nothing was changed. If you "
                                        "deleted them, switch those groups off")
        ops, final = plan(cfg, listed, state)
        records = cfg.get("dvr_collections") or {}
        for op in ops:
            kind = op["op"]
            if kind == "create":
                made = call(cfg, "POST", PATH + "/new", op["body"]) or {}
                slug = str(made.get("slug") or "")
                if not slug:
                    raise channels_dvr.DvrError("Channels DVR did not return the new collection's id")
                if not _set_record(store, op["name"], dict(records[op["name"]], slug=slug), expect=records[op["name"]]):
                    call(cfg, "DELETE", "%s/%s" % (PATH, slug), missing_ok=True)   # the user answered meanwhile
                    continue
                state[slug] = list(op["body"]["items"])
                final[slug] = list(op["body"]["items"])
                log.info("Channel collection %r created in Channels DVR (%d channels)", op["body"]["name"],
                         len(op["body"]["items"]))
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
                    # Claim what coax is about to add before writing it: a write that lands but whose answer is
                    # lost still leaves coax's entries recorded as coax's (never one that was already there).
                    state[slug] = list(dict.fromkeys(list(op["prev"]) + [e for e in items if e not in current]))
                    _save_state(state_path, state)
                    call(cfg, "PUT", "%s/%s" % (PATH, slug), {"items": items})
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


def _create(cfg, call, label):
    made = call(cfg, "POST", PATH + "/new", {"name": label, "items": []}) or {}
    slug = str(made.get("slug") or "")
    if not slug:
        raise channels_dvr.DvrError("Channels DVR did not return the new collection's id")
    log.info("Channel collection %r created in Channels DVR", label)
    return slug


def new_record(cfg, name, clash=None, call=None):
    """The dvr_collections record for a group switched on with no record yet. A collection of the user's with the
    same name raises Clash unless `clash` answers it: "shared" adds to theirs, "mine" makes "<name> (coax)".
    Without a clash, coax makes a collection named after the group. Items come with the next sync."""
    call = call or channels_dvr._call
    ours = {str(r.get("slug")) for r in (cfg.get("dvr_collections") or {}).values() if r.get("slug")}
    # A collection another group already writes to is never "yours": two names sharing one would fight over it.
    theirs = find_clash([c for c in call(cfg, "GET", PATH) or [] if str(c.get("slug")) not in ours], name)
    if theirs is not None:
        if clash == "shared":
            return {"mode": "shared", "slug": str(theirs.get("slug"))}
        if clash != "mine":
            raise Clash(theirs)
        return {"mode": "mine", "slug": _create(cfg, call, "%s (coax)" % name), "separate": True}
    return {"mode": "mine", "slug": _create(cfg, call, name)}


def change_mode(cfg, store, path, name, mode, call=None):
    """Move a group from the user's collection to coax's own, or back: take coax's entries out of the old one
    (delete it when it was coax's), then record the new one. Returns the new record."""
    call = call or channels_dvr._call
    rec = (cfg.get("dvr_collections") or {}).get(name)
    if rec is None or rec.get("mode") == mode:
        return rec
    slug = rec.get("slug") or ""
    new = None
    if mode == "shared":
        ours = {str(r.get("slug")) for r in (cfg.get("dvr_collections") or {}).values() if r.get("slug")}
        theirs = find_clash([c for c in call(cfg, "GET", PATH) or [] if str(c.get("slug")) not in ours], name)
        if theirs is None:                    # no collection of the user's by that name: nothing to add to
            raise channels_dvr.DvrError("Channels DVR has no collection of yours named %s" % name, 400)
        new = {"mode": "shared", "slug": str(theirs.get("slug"))}
    # The old collection is cleaned up before anything new is made, so a failure here leaves no orphan: the record
    # stays as it was and the next sync puts coax's entries back where they were.
    state = load_state(path)
    if slug:
        if rec.get("mode") == "mine":
            call(cfg, "DELETE", "%s/%s" % (PATH, slug), missing_ok=True)
        else:
            cur = call(cfg, "GET", "%s/%s" % (PATH, slug), missing_ok=True)
            if isinstance(cur, dict):
                added = state.get(slug, [])
                items = [e for e in cur.get("items") or [] if e not in added]
                if items != (cur.get("items") or []):
                    call(cfg, "PUT", "%s/%s" % (PATH, slug), {"items": items})
        if slug in state:
            state.pop(slug)
            _save_state(path, state)
    if new is None:
        new = {"mode": "mine", "slug": _create(cfg, call, "%s (coax)" % name), "separate": True}
    _set_record(store, name, new)
    return new
