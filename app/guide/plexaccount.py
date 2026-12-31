"""The one Plex sign-in: Connect to Plex.

Everything coax does with Plex uses the same sign-in. It is plex.tv's (app.plexserver.connect.Connector): coax asks
for a code, the browser signs in on app.plex.tv, coax polls until plex.tv hands over the token. Then:

- the token is kept (plexguide.save_account), because Plex's guide service answers its lineup and station lists
  only to a signed-in account and the guide is read again every day. This alone needs no container and no setting:
  somebody with a Plex account who wants its guide data in Kodi or Jellyfin runs no Plex server at all;
- where coax serves on demand titles to Plex, `setup(token)` sets that server up (claim, name, control libraries).

Disconnect (app.server) forgets the token and takes the server out of the account.
"""
import logging
import threading

from app.guide import plexguide
from app.plexserver import connect

log = logging.getLogger("coax.guide")


class Account(connect.Connector):
    """`setup(token)` sets up the Plex server and returns its message, or None when there is no Plex server to set
    up; it may raise connect.ConnectError. `on_done()` runs once signed in (a guide refresh, so the matching
    starts), also when the server could not be set up."""

    def __init__(self, data_dir, session=None, on_done=None, setup=None, plex_tv=connect.PLEX_TV, undo_setup=None):
        super().__init__(lambda: {}, data_dir, session=session, plex_tv=plex_tv, on_done=on_done)
        self.setup = setup
        self.undo_setup = undo_setup   # undoes setup()'s claim through the SERVER's connector (see _undo_finish)
        self._undo_lock = threading.Lock()   # serializes _undo_finish bodies (check + sign_out + undo + stamp)
        self._undone = set()                 # finish attempts already undone (per attempt, never overwritten)
        self._attempt_gen = {}               # finish attempt -> generation its finish started at (scoped undo)
        self._finish_attempt = 0
        self._tls = threading.local()        # the attempt THIS poll thread's finish() ran (poll's undo carry)

    def _undo_finish(self, attempt=None):
        # Our finish() sets up through the Plex server's connector (a different instance
        # whose disconnect() is the undo that matters, plus forgetting the kept token).
        # Attempt-keyed and serialized: finish()'s except path and poll()'s post-check
        # can both reach here for one superseded connect — undo exactly once FOR THAT
        # ATTEMPT (a later attempt whose claim lands after this undo must still undo),
        # and never two undos concurrently (the second sign_out would wipe a pin
        # created in between). poll() calls with no attempt: the one this thread's
        # finish() ran (thread-local), never "the latest". And if a NEWER attempt has
        # already started, this stale undo is a no-op: its sign_out would wipe the
        # newer connect's pin and token, which was never disconnected. The stamp is
        # set only on success, so a failed undo_setup stays retryable by the other caller.
        with self._undo_lock:
            with self._lock:
                if attempt is None:
                    # poll()'s post-check carries the attempt THIS thread's finish() ran.
                    # No thread-local attempt (this thread never ran finish): no-op —
                    # never fall back to "the latest", which may be an innocent connect.
                    attempt = getattr(self._tls, "attempt", None)
                    if attempt is None:
                        return None
                if attempt in self._undone or attempt < self._finish_attempt:
                    return None
            # Scoped sign-out: forget the token and cancel only pins registered at or
            # before this attempt's starting generation. A pin registered after the
            # Disconnect that superseded this attempt (a fresh Connect, which has not
            # reached finish() yet so the attempt guard cannot see it) must survive.
            # NO generation bump: deleting this attempt's pin already supersedes its
            # poll (pin-missing), and a global bump would falsely supersede the fresh
            # post-Disconnect Connect's start/poll as well.
            with self._lock:
                gen0 = self._attempt_gen.get(attempt, self._gen)
                for pid in [k for k, v in self._pins.items() if v.get("gen", 0) <= gen0]:
                    del self._pins[pid]
            plexguide.forget_account()
            result = self.undo_setup() if self.undo_setup is not None else None
            with self._lock:
                self._undone.add(attempt)
            return result

    def finish(self, token):
        # Attempt registration likewise waits out an in-flight undo: a connect that
        # registers during undo_setup must not be silently undone by it.
        with self._undo_lock:
            with self._lock:
                gen0 = self._gen
                self._finish_attempt += 1
                attempt = self._finish_attempt
                self._attempt_gen[attempt] = gen0
                for old in [k for k in self._attempt_gen if k < attempt - 2]:
                    del self._attempt_gen[old]
        self._tls.attempt = attempt   # poll()'s post-check undo resolves to THIS attempt
        plexguide.save_account(token)
        try:
            message = self.setup(token) if self.setup is not None else None
        except connect.ConnectError as exc:
            with self._lock:
                superseded = self._gen != gen0
            if superseded:
                try:
                    self._undo_finish(attempt)
                except Exception:  # noqa: BLE001 - reporting the supersession still matters most
                    log.exception("Plex: undoing a superseded Connect setup failed")
                raise connect.ConnectError("This sign-in was superseded by Disconnect. Press Connect again.") from None
            if self.on_done is not None:
                self.on_done()      # poll() only runs it after a clean finish; the sign-in itself worked
            raise connect.ConnectError("Signed in to Plex, but the Coax server could not be set up: %s" % exc) from None
        return message or "Signed in to Plex."

    def sign_out(self):
        """Forget the token. The "coax" device stays listed in the Plex account until removed there.
        Also supersedes any in-flight Connect poll (generation bump + pin cancel): a poll
        finishing after this must not re-save the token or re-claim the sidecar."""
        with self._lock:
            self._gen += 1
            self._pins.clear()
        plexguide.forget_account()
        log.info("Plex: the kept sign-in was forgotten")
