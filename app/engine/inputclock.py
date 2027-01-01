"""Passive input timing shared by the HLS and MPEG-TS fetchers."""


class InputClock:
    def __init__(self, log):
        self.log = log
        self.revision = 0
        self.primed = False
        self.previous = None
        self.sequence = 0

    def switch(self):
        self.revision += 1
        self.sequence = 0
        self.previous = None

    def pause(self):
        # Backpressure intentionally stops the fetcher.
        self.previous = None

    def accepted(self, now, threshold, queued):
        """A usable segment or advancing program time, before enqueue.
        Retries never move this clock. One record per gap, plus the
        baseline for each source. The stderr pipe identifies the process.
        """
        # A fresh engine can fill and run empty long before its first
        # ten-minute status. The previous engine's empty latch needs evidence.
        if not self.primed and queued >= 2:
            self.primed = True
            self.log("@primed")
        start, self.previous = self.previous, now
        if start is None:
            if self.sequence:
                return
            start = now
        elif now - start <= threshold:
            return
        self.sequence += 1
        self.log("@input %d %d %.6f %.6f %.3f" % (
            self.revision, self.sequence, start, now, max(0, queued)))


class HlsReserve:
    """Writer observations. Only a half-full queue rearms an exhaustion."""

    def __init__(self, log):
        self.log = log
        self.empty = False

    def observe(self, queued, lead, target):
        if self.empty:
            if queued >= target / 2:
                self.empty = False
                self.log("@refilled")
        elif queued <= 0 and lead <= 0.2:
            self.empty = True
            self.log("@depleted")
