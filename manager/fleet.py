"""Who else is on this bus, and which machines are theirs.

Several hosts share one NATS bus, each running its own manager over its own
roster, and every manager subscribes to the same `KAX.machine.*.inbox`
wildcard. So a job for a machine on debain2 is also delivered to skywave's
manager, which does not have it in its roster and — before this module —
rejected it with `unknown_machine`: a ledger row and a `job_rejected` event a
moment before the right host woke the machine. Harmless to the job, but noise
in every ledger, and fatal to any consumer that treats `job_rejected` as final
(the first council listener did, and quit after seven seconds with five
machines booting).

The fix is not to stop rejecting unknown machines — the rejection is a real
signal when nobody owns the id (a signed ghost was how v0.4 proved the roster
check). It is to know the difference between "not mine" and "nobody's".

A manager learns what the other hosts own from what they already publish:
the fleet snapshot every host puts on `KAX.machines.status` (host + machine
list, every 60 s) and every row a host mirrors onto `KAX.machine.<id>.events`
(each carrying `host`). Anything another host has claimed within FLEET_TTL_S
is theirs; a job for it is dropped silently. Anything nobody has claimed is
still rejected as `unknown_machine` — after a short grace period, so a wake
that the owning host answers within a couple of seconds is recognised as
theirs even if this manager has just restarted and has not yet seen a
snapshot.
"""
import time

FLEET_TTL_S = 300      # 5 snapshot intervals; a host silent this long is gone
GRACE_S = 6            # the owning host flushes its job_in event on a 2 s loop tick; leave room for that plus a bus hop


class Fleet:
    def __init__(self, own_host, now=time.time):
        self.own_host = own_host
        self._now = now
        self._owner = {}   # machine id -> (host, last_seen)
        self._brain = {}   # machine id -> the model it thinks with, if its host said
        self._service = set()   # machine ids their host announced as service machines

    # --- learning -----------------------------------------------------------

    def learn_snapshot(self, snap):
        """A KAX.machines.status payload from any host. Own host is ignored —
        our roster is the authority for our machines, not our own echo."""
        host = snap.get("host") if isinstance(snap, dict) else None
        if not host or host == self.own_host:
            return 0
        machines = snap.get("machines") or {}
        ids = machines.keys() if isinstance(machines, dict) else machines
        n = 0
        for mid in ids:
            if isinstance(mid, str) and mid:
                self._owner[mid] = (host, self._now())
                n += 1
                ent = machines.get(mid) if isinstance(machines, dict) else None
                if isinstance(ent, dict) and isinstance(ent.get("brain"), str):
                    self._brain[mid] = ent["brain"]
                # A service machine answers no job, so it is nobody's peer.
                if isinstance(ent, dict) and ent.get("kind") == "service":
                    self._service.add(mid)
                else:
                    self._service.discard(mid)
        return n

    def learn_event(self, mid, row):
        """A KAX.machine.<mid>.events row. Only rows that name a foreign host
        teach anything; a row without `host` (pre-0.12 manager) is not a claim."""
        host = row.get("host") if isinstance(row, dict) else None
        if not host or host == self.own_host or not mid:
            return False
        self._owner[mid] = (host, self._now())
        return True

    # --- asking -------------------------------------------------------------

    def owner_of(self, mid):
        """The foreign host that most recently claimed `mid`, or None."""
        ent = self._owner.get(mid)
        if not ent:
            return None
        host, seen = ent
        if self._now() - seen > FLEET_TTL_S:
            del self._owner[mid]
            return None
        return host

    def brain_of(self, mid):
        """The model a foreign machine thinks with, as its host last announced."""
        return self._brain.get(mid) if self.owner_of(mid) else None

    def peers(self):
        """Every live foreign machine as {id, host, brain}, sorted by id — what
        a job carries so a machine knows who else it could ASK, and which of
        them share its kind of brain."""
        out = []
        for mid in sorted(self._owner):
            host = self.owner_of(mid)
            if host and mid not in self._service:
                out.append({"id": mid, "host": host, "brain": self._brain.get(mid)})
        return out

    def classify_unknown(self, mid):
        """For an id that is NOT in our roster: 'foreign' if another host
        owns it, else 'ghost'. Ghosts are the ones worth rejecting out loud."""
        return "foreign" if self.owner_of(mid) else "ghost"
