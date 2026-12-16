"""Feed health: when a stream causes real trouble, coax fixes the channel's order and leaves it there.

Rules, in short:
- Only real trouble counts. Problems coax absorbs (stalls the reserve covers, refills, catch-ups) are normal
  for IPTV and are ignored.
- Real trouble on a stream:
    desync       its sound is seconds off its picture (content check after a switch)  -> blocked at once
    placeholder  the provider served an offline slate instead of the channel           -> blocked at once
    drm          its segments need a DRM license (FairPlay, Widevine, PlayReady)        -> blocked at once
    dead         it stopped working and another stream of the channel took over         -> blocked
    frozen / novideo  coax had to restart or retune it; 3 times within an hour         -> blocked
  A stream that dies while no other stream of the channel works is not blocked (that is the provider or the
  network, not the stream).
- A blocked stream is not tuned for 12 hours, then 24 hours, then 3 days if it keeps doing it within a week
  (out of sync: 24 hours, then 3 days). Nothing is ever deleted. If every stream of a channel is blocked,
  coax still plays the least bad one.
- When a stream is blocked, the channel's saved order changes once: the blocked stream goes to the bottom,
  and if it was the main stream, the best working stream becomes the main stream (the one that has played
  cleanly the longest; a stream that never played ranks below one that has). Everything else keeps its place.
- No trouble, no change. Nothing moves back when a block ends; the order stays until the next real problem.
- A FastChannels (FC) main stream is never moved down: FC has unlimited slots and IPTV providers have few. A
  troubled FC main stream is paused (blocked) as usual and the backup plays meanwhile; when the block ends coax
  tries FC first again. No other stream is promoted over it.
- A main stream from the highest-priority provider (first on the Providers page) among the channel's enabled
  streams is never moved below a stream from a lower-priority provider: only a stream of its own provider may take
  over, and the main then stays right behind it. A channel with streams from one provider only is not affected.
- Each block is one entry under the bell, with Undo (restores the order and lifts the block).

State: <data>/cache/feedhealth.json; bell: <data>/notifications.json. Never raises.
"""

import copy
import json
import logging
import os
import threading
import time

log = logging.getLogger("coax.health")

HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * DAY
INSTANT = {"desync", "placeholder", "drm"}
REPEATED = {"frozen", "novideo"}
REPEAT_COUNT = 3
REPEAT_WINDOW = HOUR
DEAD_REPEAT = 3             # a stream that died while another took over: blocked the 3rd time within 6 hours
PROVEN_MINUTES = 10         # clean minutes that make a stream checked (as does a passed sync check)
DEAD_CONFIRM = 600          # a "dead" stream is blocked if another stream of the channel takes over within 10 min
SAME_KIND_GAP = 120
BLOCKS = [12 * HOUR, DAY, 3 * DAY]
DESYNC_BLOCKS = [DAY, 3 * DAY]
MAX_NOTES = 200

TEXT = {"desync": "its audio was out of sync with the video",
        "placeholder": "the provider showed an offline screen instead of the channel",
        "drm": "it is DRM-protected, which coax cannot play",
        "dead": "it stopped working 3 times in 6 hours while another stream was working",
        "frozen": "it froze 3 times in an hour", "novideo": "it sent no video 3 times in an hour"}


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, type(default)):
            return data
        log.error("%s has the wrong shape; starting without it (the file is kept as %s.bad)", path, path)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        # A corrupt feedhealth.json silently wiped every block and strike; a corrupt notifications.json the
        # whole bell. Never silent: say so, and keep the unreadable file beside the original for forensics.
        log.error("%s could not be read (%s); starting without it (kept as %s.bad)", path, exc, path)
    try:
        os.replace(path, path + ".bad")
    except OSError:
        pass
    return default


def _save(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("could not save %s: %s", path, exc)


def _key(stream):
    return (str(stream.get("provider")), str(stream.get("stream_id")))


def _name(store, key):
    """'stream 174571 (Provider A)' using the provider's name."""
    try:
        p = next((x for x in store.get().get("providers") or [] if str(x.get("id")) == key[0]), None)
        return "stream %s (%s)" % (key[1], (p or {}).get("name") or key[0])
    except Exception:  # noqa: BLE001
        return "stream %s" % key[1]


def _cap(text):
    return text[:1].upper() + text[1:]


def _when(epoch):
    """'Dec 4 at 3:05 PM' in coax's time zone."""
    t = time.localtime(epoch)
    return "%s %d at %d:%02d %s" % (time.strftime("%b", t), t.tm_mday, (t.tm_hour % 12) or 12, t.tm_min,
                                    "AM" if t.tm_hour < 12 else "PM")


def _hours(seconds):
    return "%d hours" % (seconds // HOUR) if seconds < 2 * DAY else "%d days" % (seconds // DAY)


class FeedHealth:
    def __init__(self, store, data_dir):
        self.store = store
        self.path = os.path.join(data_dir, "cache", "feedhealth.json")
        self.npath = os.path.join(data_dir, "notifications.json")
        self.lock = threading.RLock()
        data = _load(self.path, {})
        self.feeds = data.get("feeds") if isinstance(data.get("feeds"), dict) else {}
        self.notes = _load(self.npath, [])
        self.pending = {}           # channel -> (troubled stream, stream switched to, time): promote once proven

    # -- state ------------------------------------------------------------------------------

    @staticmethod
    def _k(ch, key):
        return "%s|%s|%s" % (ch, key[0], key[1])

    def _rec(self, ch, key):
        rec = self.feeds.setdefault(self._k(ch, key), {})
        for f in ("ev", "good", "blocks"):
            rec.setdefault(f, [])
        return rec

    def _persist(self, now):
        for k in list(self.feeds):
            rec = self.feeds[k]
            rec["ev"] = [e for e in rec.get("ev", []) if now - e[0] < WEEK]
            rec["good"] = [g for g in rec.get("good", []) if now - g[0] < WEEK]
            rec["blocks"] = [b for b in rec.get("blocks", []) if now - b[0] < WEEK or b[1] > now]
            if not rec["ev"] and not rec["good"] and not rec["blocks"] and (rec.get("ok") is None or now - rec["ok"] >= WEEK):
                del self.feeds[k]
        _save(self.path, {"feeds": self.feeds})

    def rename(self, provider_id, renamed, now=None):
        """The provider gave streams new ids (same URL): their blocks, strikes and proven time follow them."""
        now = now or time.time()
        pid = str(provider_id)
        with self.lock:
            moved = 0
            for k in list(self.feeds):
                ch, p, sid = k.split("|", 2)
                new = renamed.get(sid) if p == pid else None
                if new and self._k(ch, (pid, new)) not in self.feeds:
                    self.feeds[self._k(ch, (pid, new))] = self.feeds.pop(k)
                    moved += 1
            follow = lambda key: (pid, renamed[key[1]]) if key and key[0] == pid and key[1] in renamed else key  # noqa: E731
            for ch, (old, new, t) in list(self.pending.items()):
                self.pending[ch] = (follow(old), follow(new), t)
            if moved:
                self._persist(now)
            return moved

    def blocked_until(self, ch, key, now=None):
        now = now or time.time()
        rec = self.feeds.get(self._k(ch, key)) or {}
        return max((b[1] for b in rec.get("blocks", []) if b[1] > now), default=0)

    def block_info(self, ch, key, now=None):
        """The block on a stream now: {"until": epoch, "kind", "why"}, or None."""
        now = now or time.time()
        with self.lock:
            rec = self.feeds.get(self._k(ch, key)) or {}
            live = [b for b in rec.get("blocks", []) if b[1] > now]
        if not live:
            return None
        b = max(live, key=lambda x: x[1])
        return {"until": b[1], "kind": b[2], "why": TEXT.get(b[2], "")}

    def unblock(self, ch, key, now=None):
        """Lift every block on a stream now; its strikes are cleared so it is not blocked again at once."""
        now = now or time.time()
        with self.lock:
            rec = self.feeds.get(self._k(ch, key))
            if not rec or not any(b[1] > now for b in rec.get("blocks", [])):
                return False
            rec["blocks"] = [[b[0], min(b[1], now), b[2]] for b in rec["blocks"]]
            self._forgive(ch, key, rec)
            self._persist(now)
            return True

    def _forgive(self, ch, key, rec):
        """Clear a stream's strikes (unblocked or undone by hand), including the confirmed deaths that would
        block it again at its next failure."""
        rec["ev"] = []
        rec.pop("confirmed", None)
        self._unmark_drm(key)
        p = self.pending.get(str(ch))
        if p and tuple(key) in (tuple(p[0]), tuple(p[1])):
            del self.pending[str(ch)]

    def _unmark_drm(self, key):
        """A FastChannels stream coax marked DRM-protected (fastchannels.mark_drm) is unmarked with its block."""
        try:
            p = next((x for x in self.store.get().get("providers") or [] if str(x.get("id")) == str(key[0])), None)
            if (p or {}).get("type") == "fastchannels":
                from app.providers import fastchannels
                fastchannels.unmark_drm(p, key[1])
        except Exception:  # noqa: BLE001 - feed health never takes coax down
            log.exception("feed health: could not clear the DRM mark of %s", key)

    def is_blocked(self, ch, key, now=None):
        return self.blocked_until(ch, key, now) > 0

    def _clean(self, ch, key, now):
        rec = self.feeds.get(self._k(ch, key)) or {}
        return sum(m for t, m in rec.get("good", []) if now - t < WEEK)

    def _strikes(self, ch, key, now):
        rec = self.feeds.get(self._k(ch, key)) or {}
        return sum(1 for t, _ in rec.get("ev", []) if now - t < WEEK)

    # -- signals from the hub -----------------------------------------------------------------

    # Config writes (store.update: deepcopy, validate, fsync) never run under self.lock: the hub takes that
    # lock under the hub lock while sorting tunes, so a slow disk during an outage storm would stall every
    # tune behind a config fsync. Decisions under the lock append thunks; callers run them after releasing it.
    # Each thunk's mutate re-reads the config and re-checks its preconditions, so a decision overtaken by a
    # concurrent change lands as no change, never as a wrong one.

    def _run_deferred(self, deferred):
        for thunk in deferred:
            try:
                thunk()
            except Exception:  # noqa: BLE001 - feed health never takes coax down
                log.exception("feed health deferred write failed")

    def problem(self, ch, key, kind, detail="", now=None):
        """Real trouble on a stream. Absorbed problems are never reported here."""
        now = now or time.time()
        deferred = []
        with self.lock:
            rec = self._rec(ch, key)
            if any(k == kind and now - t < SAME_KIND_GAP for t, k in rec["ev"]):
                return
            rec["ev"].append([now, kind])
            if kind in INSTANT:
                self._block(ch, key, kind, detail, now, deferred)
            # REPEATED kinds (frozen, novideo) are recorded for ranking only. They come from the hub's own
            # retunes, which also happen when every stream is down, so they never block a stream on their own;
            # a stream that dies while another takes over is blocked through switched() instead.
            self._persist(now)
        self._run_deferred(deferred)

    def switched(self, ch, old, new, now=None):
        """The channel left `old` for `new`: if `old` just died, it is the stream's fault, not the network's."""
        now = now or time.time()
        if old is None or old == new:
            return
        deferred = []
        with self.lock:
            rec = self.feeds.get(self._k(ch, old)) or {}
            if any(k == "dead" and now - t < DEAD_CONFIRM for t, k in rec.get("ev", [])):
                rec = self._rec(ch, old)
                c = [t for t in rec.get("confirmed", []) if now - t < 6 * HOUR]
                if not c or now - c[-1] >= DEAD_CONFIRM:
                    c.append(now)
                rec["confirmed"] = c
                if len(c) >= DEAD_REPEAT:
                    self._block(ch, old, "dead", "", now, deferred)
                else:
                    self.pending[str(ch)] = (old, new, now)
                    self._try_promote(ch, now, deferred)
                self._persist(now)
        self._run_deferred(deferred)

    def good(self, ch, key, minutes, now=None):
        now = now or time.time()
        deferred = []
        with self.lock:
            self._rec(ch, key)["good"].append([now, minutes])
            self._try_promote(ch, now, deferred)
            self._persist(now)
        self._run_deferred(deferred)

    def verified(self, ch, key, now=None):
        """The stream passed the sync check (before or after a switch)."""
        now = now or time.time()
        deferred = []
        with self.lock:
            self._rec(ch, key)["ok"] = now
            self._try_promote(ch, now, deferred)
            self._persist(now)
        self._run_deferred(deferred)

    def _try_promote(self, ch, now, deferred):
        """After trouble, the stream coax switched to moves ahead of the troubled one, once it is proven
        (passed the sync check or played 10 minutes cleanly). Nothing else ever moves it back. Never a game channel:
        its streams are not in config, so there is nothing to reorder (and no config write)."""
        if self._channel(self.store.get(), ch) is None:
            self.pending.pop(str(ch), None)
            return
        p = self.pending.get(str(ch))
        if p is None:
            return
        old, new, t = p
        if now - t > HOUR:
            del self.pending[str(ch)]
            return
        if self.is_blocked(ch, new, now) or not self._proven(ch, new, now):
            return
        del self.pending[str(ch)]
        done = {}

        def mutate(cfg):
            chan = self._channel(cfg, ch)
            if chan is None:
                return None
            streams = chan.get("streams") or []
            keys = [_key(s) for s in streams]
            if old not in keys or new not in keys or keys.index(new) < keys.index(old):
                return None
            if len(set(keys)) != len(keys):
                return None   # duplicated refs: key-based reordering would delete copies — leave the order alone
            if self._fc_main(cfg, ch) == old:
                return None   # an FC main stream is never moved down
            if self._top_main(cfg, ch) == old and new[0] != old[0]:
                return None   # a top-priority main is never moved below a lower-priority provider's stream
            if any(s.get("disabled") for s in streams if _key(s) == new):
                return None   # disabled by hand since: never promoted
            i = keys.index(old)
            order = [k for k in keys if k != new]
            order.insert(i, new)
            by = {_key(s): s for s in streams}
            chan["streams"] = [by[k] for k in order]
            done.update(old=keys, new=order, name=chan.get("name"))
            return True

        def promote_write():
            try:
                if not self.store.update(mutate):
                    return
            except Exception:  # noqa: BLE001
                log.exception("could not reorder streams")
                return
            keys, order = done["old"], done["new"]
            if order[0] != keys[0]:
                text = ("%s is now the main stream. The previous main stream had connection problems, and this one has "
                        "been stable. coax will keep this order until another problem occurs."
                        % _cap(_name(self.store, new)))
            else:
                text = ("Moved %s ahead of %s because the second one had connection problems and the first has been "
                        "stable." % (_name(self.store, new), _name(self.store, old)))
            log.warning("[%s] %s", done["name"], text)
            with self.lock:
                self._note("promoted" if order[0] != keys[0] else "reordered", ch, done["name"], new, text,
                           {"order": [list(k) for k in keys], "after": [list(k) for k in order], "block": None}, now)
        deferred.append(promote_write)

    RANK_W = {"desync": 100.0, "drm": 100.0, "placeholder": 20.0, "dead": 10.0, "novideo": 8.0, "frozen": 5.0,
              "avsplit": 1.0, "stall": 0.5, "keepalive": 0.5}

    def rank(self, ch, key, now=None):
        """How bad a stream has been: blocked first, then weighted problems of the last day (fading by half
        every 6 hours; sound off its picture outweighs everything), minus clean playback. Lower is better."""
        now = now or time.time()
        with self.lock:
            rec = self.feeds.get(self._k(ch, key)) or {}
            bad = 0.0
            for t, k in rec.get("ev", []):
                if now - t < DAY:
                    bad += self.RANK_W.get(k, 1.0) * 0.5 ** ((now - t) / (6 * HOUR))
            good = min(self._clean(ch, key, now), 600) / 60.0
            return (1 if self.is_blocked(ch, key, now) else 0, round(bad - good, 3))

    def _proven(self, ch, key, now):
        rec = self.feeds.get(self._k(ch, key)) or {}
        ok = rec.get("ok")
        return self._clean(ch, key, now) >= PROVEN_MINUTES or (ok is not None and now - ok < WEEK)

    # older callers
    def fail(self, ch, key, now=None):
        self.problem(ch, key, "dead", now=now)

    def desync(self, ch, key, seconds, ahead, now=None):
        self.problem(ch, key, "desync", "%.0f seconds %s its picture" % (seconds, "ahead of" if ahead else "behind"), now)

    # -- the fix ------------------------------------------------------------------------------------

    @staticmethod
    def _channel(cfg, ch):
        return next((c for c in cfg.get("channels") or [] if str(c.get("id")) == str(ch)), None)

    @classmethod
    def _fc_main(cls, cfg, ch):
        """The channel's main stream (first enabled one) if it comes from a FastChannels provider, else None."""
        chan = cls._channel(cfg, ch)
        main = next((s for s in (chan or {}).get("streams") or [] if not s.get("disabled")), None)
        if main is None:
            return None
        p = next((x for x in cfg.get("providers") or [] if str(x.get("id")) == str(main.get("provider"))), None)
        return _key(main) if p is not None and p.get("type") == "fastchannels" else None

    @classmethod
    def _top_main(cls, cfg, ch):
        """The channel's main stream if its provider ranks highest (first on the Providers page) among the channel's
        enabled streams on switched-on providers and at least one of them is from a lower-ranked provider, else None."""
        chan = cls._channel(cfg, ch)
        rank = {str(x.get("id")): i for i, x in enumerate(cfg.get("providers") or []) if x.get("enabled", True)}
        live = [s for s in (chan or {}).get("streams") or [] if not s.get("disabled")
                and str(s.get("provider")) in rank]
        if not live:
            return None
        main, mine = live[0], [rank[str(s.get("provider"))] for s in live]
        top = rank[str(main.get("provider"))]
        return _key(main) if top == min(mine) and top < max(mine) else None

    def _block(self, ch, key, kind, detail, now, deferred):
        try:
            chan = self._channel(self.store.get(), ch)
            if chan is None:    # a game channel (app/sports/channels.py): its streams live there, never in config
                from app.sports import channels as games
                chan = games.find(self.store.get(), id=str(ch))
            # Blocking only moves playback to another stream, so a channel with one enabled stream is left alone.
            if chan is None or len([s for s in chan.get("streams") or [] if not s.get("disabled")]) < 2:
                return
            # A game channel tuned before its game: an offline placeholder is what a slot shows until then. A
            # block would last 12 hours, the whole game.
            start = (chan.get("game") or {}).get("start")
            if kind == "placeholder" and start and now < start:
                return
            if self.is_blocked(ch, key, now):
                return
            rec = self._rec(ch, key)
            ladder = DESYNC_BLOCKS if kind == "desync" else BLOCKS
            prior = sum(1 for b in rec["blocks"] if now - b[0] < WEEK and (b[2] == "desync") == (kind == "desync"))
            dur = ladder[min(prior, len(ladder) - 1)]
            rec["blocks"].append([now, now + dur, kind])
            if chan.get("game"):
                # Not in config: the block alone moves playback; no reorder, so no Undo.
                text = "Blocked %s for %s because %s." % (_name(self.store, key), _hours(dur), TEXT.get(kind, kind))
                text = text[0].upper() + text[1:]
                log.warning("[%s] %s", chan.get("name"), text)
                self._note("blocked", ch, chan.get("name"), key, text, None, now)
                return
            self._fix_order(ch, key, kind, detail, dur, now, deferred)
        except Exception:  # noqa: BLE001 - feed health never takes coax down
            log.exception("feed health block failed")

    def _fix_order(self, ch, bad, kind, detail, dur, now, deferred):
        done = {}

        def mutate(cfg):
            chan = self._channel(cfg, ch)
            if chan is None:
                return None
            streams = chan.get("streams") or []
            keys = [_key(s) for s in streams]
            if bad not in keys:
                return None
            # Disabled by hand, or on a switched-off provider: never the main stream that plays; they keep their places.
            gone = {str(p.get("id")) for p in cfg.get("providers") or [] if not p.get("enabled", True)}
            off = {_key(s) for s in streams if s.get("disabled") or str(s.get("provider")) in gone}
            live = [k for k in keys if k not in off]
            working = [k for k in live if not self.is_blocked(ch, k, now)]
            blocked = sorted([k for k in live if k not in working], key=lambda k: self.blocked_until(ch, k, now))
            order = working + blocked
            fc = self._fc_main(cfg, ch)
            top = None if fc is not None else self._top_main(cfg, ch)
            if fc is not None:
                # FC main stays first even while paused; tuning skips it until the block ends.
                order = [fc] + [k for k in order if k != fc]
            elif live and live[0] not in working:
                # Only a checked stream (passed the sync check, or played cleanly) may become the main stream.
                proven = [k for k in working if self._proven(ch, k, now)]
                if top is not None:
                    # A top-priority main is never moved below a lower-priority provider's stream.
                    proven = [k for k in proven if k[0] == top[0]]
                if proven:
                    best = min(proven, key=lambda k: (-self._clean(ch, k, now), self._strikes(ch, k, now), keys.index(k)))
                    order = [best] + [k for k in working if k != best] + blocked
                    if top is not None:
                        order = [best, top] + [k for k in order if k not in (best, top)]
                else:
                    order = live   # nothing checked to take over: keep the order; tuning skips the blocked stream
            # Disabled streams keep their places; only the enabled ones are rearranged around them.
            rest = iter(order)
            new = [k if k in off else next(rest) for k in keys]
            if fc is None and top is not None and order and order[0] == top:
                fc = top   # kept first while paused: told like a paused FC main
            done.update(old=keys, new=new, name=chan.get("name"), fc=fc,
                        main_old=live[0] if live else None, main_new=order[0] if order else None)
            if len(set(keys)) != len(keys):
                # Duplicated refs: key-based rebuilds delete copies and merge flags — the block
                # stands but the stored streams stay exactly as they are (no reorder, no move).
                done.update(new=keys, main_new=done["main_old"])
                return True
            if new == keys:
                return True
            by = {_key(s): s for s in streams}
            chan["streams"] = [by[k] for k in new]
            return True

        def fix_write():
            if not self.store.update(mutate):
                return
            old, new = done["old"], done["new"]
            why = TEXT.get(kind, kind)
            if kind == "desync" and detail:
                why = "its audio was %s" % detail.replace("its picture", "the video")
            main_old, main_new = done["main_old"], done["main_new"]
            if done["fc"] is not None and bad == done["fc"]:
                text = ("%s is paused until %s because %s; the backup plays meanwhile. coax goes back to it after "
                        "that." % (_cap(_name(self.store, bad)), _when(now + dur), why))
            else:
                text = "Blocked %s for %s because %s." % (_name(self.store, bad), _hours(dur), why)
                text = text[0].upper() + text[1:]
            if main_new != main_old:
                text += " %s is now the main stream." % _cap(_name(self.store, main_new))
            log.warning("[%s] %s", done["name"], text)
            with self.lock:
                self._note("promoted" if main_new != main_old else "blocked", ch, done["name"], bad, text,
                           {"order": [list(k) for k in old], "after": [list(k) for k in new],
                            "block": [now, now + dur, kind]}, now)
        deferred.append(fix_write)

    # -- the bell -----------------------------------------------------------------------------------

    def _note(self, kind, ch, name, key, text, undo, now):
        nid = str(int(now * 1000))
        while any(n["id"] == nid for n in self.notes):
            nid = str(int(nid) + 1)
        self.notes.insert(0, {"id": nid, "t": now, "kind": kind, "channel_id": ch, "channel": name,
                              "provider": key[0], "stream_id": key[1], "text": text, "undo": undo,
                              "undone": False, "read": False})
        del self.notes[MAX_NOTES:]
        _save(self.npath, self.notes)

    def note(self, kind, name, text, now=None):
        """A bell note that is not about one stream (no Undo): the sports game channels' overflow."""
        with self.lock:
            self._note(kind, "", name, ("", ""), text, None, time.time() if now is None else now)

    def list(self):
        with self.lock:
            return {"items": copy.deepcopy(self.notes), "unread": sum(1 for n in self.notes if not n.get("read"))}

    def mark_read(self):
        with self.lock:
            for n in self.notes:
                n["read"] = True
            _save(self.npath, self.notes)
            return self.list()

    def dismiss(self, nid):
        with self.lock:
            n0 = len(self.notes)
            self.notes = [n for n in self.notes if n["id"] != str(nid)]
            if len(self.notes) == n0:
                raise KeyError(nid)
            _save(self.npath, self.notes)
            return self.list()

    def clear(self):
        with self.lock:
            self.notes = []
            _save(self.npath, self.notes)
            return self.list()

    def undo(self, nid):
        with self.lock:
            note = next((n for n in self.notes if n["id"] == str(nid)), None)
            if note is None or note.get("undone") or not note.get("undo"):
                raise KeyError(nid)
            order = [tuple(x) for x in note["undo"].get("order") or []]
            after = note["undo"].get("after")   # the order this change left (notes from before 1.0.6-7 have none)
            channel_id, prov, sid = note["channel_id"], note["provider"], note["stream_id"]

        def mutate(cfg):
            chan = self._channel(cfg, channel_id)
            if chan is None:
                return None
            streams = chan.get("streams") or []
            if sorted(order) != sorted(_key(s) for s in streams):
                return "changed"
            if after is not None and [tuple(x) for x in after] != [_key(s) for s in streams]:
                return "reordered"   # restoring the old order would undo a newer drag or change
            by = {_key(s): s for s in streams}
            chan["streams"] = [by[k] for k in order]
            return True
        r = self.store.update(mutate)   # outside the lock: the write fsyncs config.json (see _run_deferred)
        if not r:
            raise KeyError(nid)
        if r == "changed":
            raise ValueError("the channel's streams have changed since then, so the old order cannot be restored")
        if r == "reordered":
            raise ValueError("the channel's streams were reordered since then, so the old order is not restored; "
                             "drag them on the Status card instead")
        with self.lock:
            note = next((n for n in self.notes if n["id"] == str(nid)), None)
            if note is None or note.get("undone"):
                raise KeyError(nid)
            key = (prov, sid)
            rec = self.feeds.get(self._k(channel_id, key))
            if rec:
                now = time.time()
                blk = (note.get("undo") or {}).get("block", "legacy")
                if blk is None:
                    pass   # a promotion note created no block: undoing it lifts nothing
                elif blk == "legacy":
                    # Notes from before block identity was recorded: all blocks lift, as before.
                    rec["blocks"] = [[b[0], min(b[1], now), b[2]] for b in rec.get("blocks", [])]
                    self._forgive(channel_id, key, rec)
                else:
                    # Cap only the block this note created; forgive (clear strikes) only when no
                    # other live block remains, so a fresh block is never lifted by an old note.
                    rec["blocks"] = [[b[0], min(b[1], now) if (b[0] == blk[0] and b[2] == blk[2]) else b[1], b[2]]
                                     for b in rec.get("blocks", [])]
                    if not any(b[1] > now for b in rec["blocks"]):
                        self._forgive(channel_id, key, rec)
            note["undone"] = True
            note["read"] = True
            _save(self.npath, self.notes)
            self._persist(time.time())
            return note
