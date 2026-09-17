"""Local-brain gate (v0.16): at most N open-weight jobs in flight per host.

The kannaka-brain machines on a host share one CPU ollama. Two of them
thinking at once do not finish in the same time — each gets half the cores
and both take twice as long (OLLAMA_NUM_PARALLEL splits the KV cache and the
threads), and three asked together on 2026-09-16 turned 45 s replies into a
420 s runtime timeout billed as a dead machine. The nightly sweep learned to
serialize; this makes it structural: a job for a gated family waits in the
manager until a slot is free, is delivered (and the machine woken) then, and
the slot is released when the reply is pumped out of the outbox — or after
timeout_s if nothing ever comes back, so a machine that dies mid-job cannot
hold the family hostage.

Queued, not rejected: the wallet and rate limits already said yes; the job
simply starts later. A `job_queued` ledger row (with how many are ahead)
says so, and `job_in` keeps marking the moment of actual delivery.
"""
import asyncio
import collections
import time


class FamilyGate:
    def __init__(self, limit=1, timeout_s=480, now=time.time, log=print):
        self.limit = max(1, int(limit))
        self.timeout_s = timeout_s
        self._now = now
        self.log = log
        self.holds = {}                    # job id -> (machine, started)
        self.waiters = collections.deque()  # (job id, machine, asyncio.Event)

    # -- bookkeeping --------------------------------------------------------

    def expire(self):
        """Drop holds older than timeout_s. Returns the job ids dropped."""
        stale = [j for j, (m, t0) in self.holds.items() if self._now() - t0 > self.timeout_s]
        for j in stale:
            m, t0 = self.holds.pop(j)
            self.log(f"[gate] {m}: job {j} held a slot {self._now() - t0:.0f}s with no reply; released")
        if stale:
            self._wake()
        return stale

    def in_flight(self):
        self.expire()
        return len(self.holds)

    def ahead(self):
        """How many jobs a new arrival would wait behind (0 = starts now)."""
        self.expire()
        return max(0, len(self.holds) + len(self.waiters) - self.limit + 1) if self.busy() else 0

    def busy(self):
        return len(self.holds) >= self.limit or bool(self.waiters)

    # -- the gate ------------------------------------------------------------

    async def acquire(self, jid, mid):
        """Hold a slot for (jid, mid); waits FIFO while the family is full.
        Returns the seconds waited."""
        self.expire()
        t0 = self._now()
        if not self.busy():
            self.holds[jid] = (mid, t0)
            return 0.0
        ev = asyncio.Event()
        self.waiters.append((jid, mid, ev))
        await ev.wait()
        self.holds[jid] = (mid, self._now())
        return self._now() - t0

    def release(self, jid):
        """The reply for jid is out (or it failed). Frees its slot and wakes
        the next waiter. Unknown ids are a no-op — most job_out rows belong
        to machines that were never gated."""
        if self.holds.pop(jid, None) is None:
            return False
        self._wake()
        return True

    def _wake(self):
        while self.waiters and len(self.holds) < self.limit:
            jid, mid, ev = self.waiters.popleft()
            # reserve the slot for the waiter now, so a burst of releases
            # cannot wake more waiters than there are slots
            self.holds[jid] = (mid, self._now())
            ev.set()
