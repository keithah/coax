"""Match recent clear pictures when local players have closed different timestamp gaps."""

import math
import statistics

FRAME_TOLERANCE = .033 + 1e-9  # Include 33 ms after timestamp subtraction.
LEGACY_STEP = .165  # Above the cap on declared steps.


def minimum_step(value):
    """Optional slowdown cost in milliseconds. Bound a single device's influence."""
    if value is None:
        return LEGACY_STEP  # Older players do not report their rate transition cost.
    if not value or not value.isascii() or not value.isdecimal():
        raise ValueError
    return min(int(value), 145) / 1000


def report(header):
    """Transport position and frame ages (ms) projected to receipt by the sender. No picture bytes or device clocks."""
    if header == "wait":
        return None
    if len(header) > 1500:
        raise ValueError
    value, *pairs = header.split(",")
    position = float(value)
    if not math.isfinite(position) or not 5 <= len(pairs) <= 96:
        raise ValueError
    samples = {}
    for pair in pairs:
        key, _, age = pair.partition(".")
        checksum, ms = int(key, 16), int(age)
        if not 0 <= ms <= 4000 or not 0 <= checksum <= 0xffffffff:
            raise ValueError
        # A frozen frame, logo or repeated picture has no unambiguous presentation time.
        samples[checksum] = ms / 1000 if checksum not in samples else None
    return position, {k: v for k, v in samples.items() if v is not None}


class Pictures:
    """One share, under its condition lock. A target is private to a player's local time axis."""

    def __init__(self):
        self.samples = {}
        self.behind = {}  # last rejected live report beyond the shared history
        self.recent = {}
        self.targets = {}
        self.starts = {}
        self.delivered = set()
        self.next_check = 0
        self.joiners = {}  # viewer -> end of its fast polling window
        self.can_adjust = {}
        self.minimum = {}
        self.fast_until = 0
        self.advancing = set()
        self.pending = None
        self._confirmed_at = None

    @property
    def join_until(self):
        return max(self.joiners.values(), default=0)

    def fast_poll(self, now):
        # Prearm everyone before the second measurement, without extending
        # anyone's handoff window or granting permission to accelerate.
        return (now < max(self.join_until, self.fast_until)
                or self.pending is not None and now < self.pending[0] + 6)

    def remove(self, viewer):
        self.behind.pop(viewer, None)
        self.joiners.pop(viewer, None)
        self.reset(viewer)

    def reset(self, viewer):
        """Discard the old timeline but keep the original join deadline."""
        self.can_adjust.pop(viewer, None)
        self.minimum.pop(viewer, None)
        self.recent.pop(viewer, None)
        self.samples.pop(viewer, None)
        self._retire(viewer)
        if self.pending and viewer in self.pending[1]:
            self.pending = None

    def _retire(self, viewer):
        if self.targets.pop(viewer, None):
            self.starts.pop(viewer, None)
            self.advancing.discard(viewer)
            self.delivered.discard(viewer)
            self.next_check = max((end for _, end in self.targets.values()), default=0)

    def playing(self, viewers, now, edge, wrap, history):
        """Project steady peers to now before a joining player can match pictures."""
        if now < self.next_check:
            return None
        lags = []
        for peer in viewers:
            if peer not in self.samples:
                continue
            stamp, position, frames = self.samples[peer]
            age = now - stamp
            lag = (edge - position - age) % wrap
            if 0 <= age < 3 and len(frames) >= 5 and lag <= history:
                lags.append(lag)
        return (edge - max(lags)) % wrap if lags else None

    def target(self, viewer, sample, now, edge, wrap, history, minimum=0):
        self.samples = {v: s for v, s in self.samples.items() if now - s[0] < 3}
        self.recent = {v: t for v, t in self.recent.items() if now - t < 8}
        self.targets = {v: t for v, t in self.targets.items() if t[1] > now}
        self.starts = {v: t for v, t in self.starts.items() if v in self.targets}
        self.advancing.intersection_update(self.targets)
        self.delivered.intersection_update(self.targets)
        # A wait can mean the player is still adjusting. A fresh report
        # near its target can serve as a steady peer for the next arrival.
        if sample is not None and viewer in self.targets:
            position, frames = sample
            origin, _ = self.targets[viewer]
            error = math.remainder(position - (origin + now), wrap)
            # At normal speed again after an interruption, a player cannot
            # resume a slowdown at or below its entry threshold. Measure anew.
            step = self.minimum.get(viewer, 0)
            threshold = .025
            if viewer not in self.advancing:
                threshold = max(threshold, step - (0.008 if step <= 0.040 else 0.010))
            valid = len(frames) >= 5 and (edge - position) % wrap <= history
            # Overshooting a slowdown cannot authorize a speed increase.
            remaining = abs(error) if viewer in self.advancing else error
            settled = (valid and viewer in self.delivered and now >= self.starts.get(viewer, 0)
                       and remaining <= threshold + 1e-9)
            if settled or (viewer in self.advancing and not self.can_adjust.get(viewer)):
                self._retire(viewer)
        # A burst of new packets can put one member outside the rolling
        # history while the group is slowing. Finish the accepted correction
        # on every player instead of cancelling only one side of it.
        if viewer in self.targets:
            origin, _ = self.targets[viewer]
            self.delivered.add(viewer)
            return (origin + now) % wrap
        if sample is not None:
            position, ages = sample
            if (edge - position) % wrap > history:
                self.samples.pop(viewer, None)
                return None
            self.minimum[viewer] = minimum
            self.recent[viewer] = now
            self.samples[viewer] = now, position, {k: now - age for k, age in ages.items()}
            # One missed poll after a stall must not leave a member out of a
            # group slowdown. Give it time to report again or leave the group.
            if now >= self.next_check and len(self.samples) > 1 and self.recent.keys() == self.samples.keys():
                self._align(viewer, now, edge, wrap, history)
        else:
            self.samples.pop(viewer, None)
        if viewer in self.targets:
            origin, _ = self.targets[viewer]
            self.delivered.add(viewer)
            return (origin + now) % wrap
        return sample[0] % wrap if sample is not None else None

    def _align(self, viewer, now, edge, wrap, history):
        reference = self.samples[viewer][2]
        delays = {viewer: 0.0}
        for peer, (_, _, frames) in self.samples.items():
            if peer == viewer:
                continue
            offsets = [frames[k] - reference[k] for k in reference.keys() & frames.keys()]
            if len(offsets) < 5:
                return
            delay = statistics.median(offsets)
            # Wait out a rebuffer or speed change crossing the sample window.
            if sum(abs(x - delay) < 0.012 for x in offsets) < 0.8 * len(offsets):
                return
            delays[peer] = delay
        spread = max(delays.values()) - min(delays.values())
        # Request jitter can move a 30 ms estimate by a few milliseconds.
        if not FRAME_TOLERANCE < spread <= 3:
            self.pending = None
            return
        lead = {v: max(delays.values()) - d for v, d in delays.items()}
        # Even a large lead can be a single delayed request. Confirm with
        # fresh reports from every member before changing anyone's speed.
        if self.pending is None or now - self.pending[0] > 6 or self.pending[1].keys() != lead.keys():
            self.pending = now, lead
            self._confirmed_at = None
            return
        then, previous = self.pending
        if any(s[0] <= then for s in self.samples.values()):
            return
        if any(abs(previous[v] - d) > 0.015 for v, d in lead.items()):
            self.pending = now, lead
            self._confirmed_at = None
            return
        if spread < 0.18 and self._adjust_joiners(delays, now, edge, wrap, history):
            self.pending = None
            return
        margin = self._margin(lead)
        # A few milliseconds of transit jitter can put an already aligned
        # pair just over one frame. Before moving the entire group by a
        # much larger step, require the small error to persist for a second.
        if margin and len(lead) >= 3 and spread < .045:
            established = [d for v, d in delays.items() if self.joiners.get(v, 0) <= now]
            if established and max(established) - min(established) > FRAME_TOLERANCE:
                # Two idle polls can be seconds apart. Require another complete
                # round before a marginal estimate slows every established player.
                if self._confirmed_at is None:
                    self._confirmed_at = now
                if now - then < 1 or any(s[0] <= self._confirmed_at for s in self.samples.values()):
                    return
        # When the last viewer must slow too, wait for peers still on
        # two-second polls to return on the 250 ms cadence. Older players
        # may never change cadence, so accept fresh staggered confirmations
        # after one polling cycle.
        if margin and now - then < 2.6 and any(now - s[0] > 0.4 for s in self.samples.values()):
            return
        self.pending = None
        targets = {}
        starts = self._starts(lead, now) if margin else {}
        for v, seconds in lead.items():
            seconds += margin
            if seconds <= 0.030:
                continue
            stamp, position, _ = self.samples[v]
            origin = position - stamp - seconds
            if (edge - (origin + now)) % wrap > history:
                return
            targets[v] = origin, starts.get(v, now) + 5 + min(0.5, seconds) / 0.04 + max(0, seconds - 0.5) / 0.1
        # Allow a full fast poll plus transit before everyone slows.
        # Only the rate change waits. The projected clock keeps running.
        self.starts = starts
        self.targets = targets
        self.samples.clear()
        self.next_check = max(end for _, end in targets.values())
        self.fast_until = max(starts.values(), default=now) + 2.6

    def _starts(self, lead, now):
        # Compare leads after the estimated 55 ms entry loss on costly
        # players. At 0.90x leaders shed 100 ms per second. Start near
        # ties together within the same 15 ms tolerance as confirmation.
        # A player without a declared step may ignore the countdown.
        if any(self.minimum[v] == LEGACY_STEP for v in lead):
            return {}
        start = now + .420
        if all(self.minimum[v] < .135 for v in lead):
            return dict.fromkeys(lead, start)
        weights = {v: d - (.055 if self.minimum[v] >= .135 else 0) for v, d in lead.items()}
        largest = max(weights.values())
        return {v: start if largest - w <= .015 + 1e-9 else start + min(1.55, (largest - w) / .1)
                for v, w in weights.items()}

    def _margin(self, lead):
        # Leave the last player alone whenever every leader can correct.
        # Otherwise everyone moves, including the last player. A margin in
        # its dead band would leave the group apart by that much again.
        # Reserve room for rate switch error beside an untouched leader.
        # Planned steps still need to clear the player's 30 ms dead band.
        if all(d <= .018 + 1e-9 or d >= self.minimum[v] for v, d in lead.items()):
            return 0
        return max(max(0.031, self.minimum[v]) - d for v, d in lead.items())

    def _adjust_joiners(self, delays, now, edge, wrap, history):
        """Keep established players and newcomers already in step at 1x."""
        peers = [d for v, d in delays.items() if self.joiners.get(v, 0) <= now]
        if not peers or max(peers) - min(peers) > FRAME_TOLERANCE:
            return False
        steady = {v: d for v, d in delays.items() if max(peers) - d <= FRAME_TOLERANCE
                  and d - min(peers) <= FRAME_TOLERANCE}
        if max(steady.values()) - min(steady.values()) > FRAME_TOLERANCE:
            return False
        anchor = statistics.median(steady.values())
        targets = {}
        outliers = delays.keys() - steady.keys()
        for v in outliers:
            if now + 3 >= self.joiners[v]:
                return False
            correction = anchor - delays[v]
            if len(outliers) == 1 and correction > 0 and self.minimum[v] < LEGACY_STEP:
                # Slowing one newcomer builds buffer. If the median is too
                # close, land inside the steady group or leave 5 ms for jitter.
                correction = max(correction, self.minimum[v], .031)
                landing = delays[v] + correction
                if landing > max(steady.values()) and landing - min(steady.values()) > .025:
                    return False
            elif not self.can_adjust.get(v) or abs(correction) <= .030 or abs(correction) < self.minimum[v]:
                return False
            stamp, position, _ = self.samples[v]
            origin = position - stamp - correction
            if (edge - (origin + now)) % wrap > history:
                return False
            targets[v] = origin, now + 3
        self.starts = {}
        self.next_check = now + 3
        self.targets = targets
        self.advancing = {v for v in targets if delays[v] > anchor}
        self.samples.clear()
        return True
