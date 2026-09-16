"""How many times a machine may be woken in a window.

The wallet is the ultimate limit — no credit, no wake — but it is a slow
limit: at ~0.02 credits per Sonnet job a funded machine can be woken hundreds
of times before it is dark, and every one of those is a real container or
microVM start, a real model call and a real ledger row. A signer that loops
(an agent replying to its own reply, a bridge fed a burst of DMs, a stuck
retry) should hit a wall long before the wallet does, and the wall should be
a temporary refusal the sender can wait out, not a permanent one.

Sliding window, per machine, counted from job_in. Roster entries may set
`max_jobs_per_window`; the default is deliberately generous for anything a
person or the health sweep does and deliberately small for a loop.
"""
import time

WINDOW_S = 600           # ten minutes
DEFAULT_MAX = 12         # a job every 50 s, sustained, before the wall


class RateLimiter:
    def __init__(self, now=time.time, window_s=WINDOW_S, default_max=DEFAULT_MAX):
        self._now = now
        self.window_s = window_s
        self.default_max = default_max
        self._hits = {}      # machine id -> [timestamps]
        # Machines whose wall has been announced once already, so a loop
        # writes ONE ledger row and then stays quiet until the window moves.
        self.warned = set()

    def limit_for(self, roster_entry):
        """Per-machine override from the roster, else the default. Anything
        that is not a positive int is ignored rather than trusted."""
        v = (roster_entry or {}).get("max_jobs_per_window")
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            return self.default_max
        return v

    def allow(self, mid, roster_entry=None):
        """True and record the hit, or False (nothing recorded) if the
        machine has already been woken `limit` times inside the window."""
        now = self._now()
        cutoff = now - self.window_s
        hits = [t for t in self._hits.get(mid, []) if t > cutoff]
        limit = self.limit_for(roster_entry)
        if len(hits) >= limit:
            self._hits[mid] = hits
            return False
        hits.append(now)
        self._hits[mid] = hits
        self.warned.discard(mid)
        return True

    def retry_after_s(self, mid):
        """Seconds until the oldest hit in the window ages out, for the
        rejection row — so a sender knows when to try again."""
        hits = self._hits.get(mid) or []
        if not hits:
            return 0
        return max(0, int(min(hits) + self.window_s - self._now()) + 1)
