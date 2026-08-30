"""HostMemoryAggregate unit test — plain python, no framework, no real kannaka.

Run: python tests/test_host_memory.py
Covers: aggregation across stores, the single-writer skip for running
machines (stale flag, cached numbers preserved), the rollup throttle (a
change remembers once; the next change inside the interval stays silent),
roster departure pruning, and that a rollup writes to the HOST store (no
KANNAKA_DATA_DIR override) while status reads target the machine store.
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
from host_memory import HostMemoryAggregate  # noqa: E402

FAKE = r"""
import json, os, sys
log = os.environ["FAKE_LOG"]
with open(log, "a") as f:
    f.write(json.dumps({"args": sys.argv[1:],
                        "data_dir": os.environ.get("KANNAKA_DATA_DIR")}) + "\n")
if sys.argv[1] == "status":
    store = os.environ.get("KANNAKA_DATA_DIR", "")
    counts = json.loads(os.environ["FAKE_COUNTS"])
    for mid, n in counts.items():
        if mid in store:
            print(json.dumps({"active_memories": n, "consciousness_level": "stirring"}))
            sys.exit(0)
    print(json.dumps({"active_memories": 0, "consciousness_level": "dormant"}))
"""


def main():
    with tempfile.TemporaryDirectory() as base:
        for mid in ("alpha", "beta"):
            store = os.path.join(base, "machines", mid, "home", "memory")
            os.makedirs(store)
            open(os.path.join(store, "kannaka.hrm"), "w").write("x")
        # gamma has a dir but NO kannaka.hrm: the probe must not spawn (and
        # so must not scaffold) — it reports an honest zero instead.
        os.makedirs(os.path.join(base, "machines", "gamma", "home", "memory"))
        fake = os.path.join(base, "fake_kannaka.py")
        open(fake, "w").write(FAKE)
        log = os.path.join(base, "calls.jsonl")
        os.environ["FAKE_LOG"] = log
        os.environ["FAKE_COUNTS"] = json.dumps({"alpha": 7, "beta": 3})

        h = HostMemoryAggregate(base=base, kannaka_bin=[sys.executable, fake],
                                refresh_s=0)

        # 1. Aggregation: two idle machines sum, none stale; the storeless
        # machine reads zero WITHOUT a status spawn.
        snap = h.refresh({"alpha": False, "beta": False, "gamma": False})
        assert snap["total_memories"] == 10, snap
        assert snap["machines"]["gamma"] == {"memories": 0, "level": "dormant", "stale": False}
        assert not any("gamma" in (json.loads(l)["data_dir"] or "")
                       for l in open(log) if '"status"' in l), "no probe without a .hrm"
        assert snap["machines"]["alpha"] == {"memories": 7, "level": "stirring", "stale": False}

        # 2. A change rolls up into the HOST store exactly once...
        calls = [json.loads(l) for l in open(log)]
        remembers = [c for c in calls if c["args"][0] == "remember"]
        # First sightings of alpha and beta (real counts) roll up; gamma's
        # empty first sighting deliberately does NOT — the host remembers
        # minds forming, not absences.
        assert len(remembers) == 2, remembers
        assert not any("gamma" in c["args"][1] for c in remembers)
        assert all(c["data_dir"] is None for c in remembers), "rollup must hit the HOST store"
        statuses = [c for c in calls if c["args"][0] == "status"]
        assert all(c["data_dir"] and os.path.join("home", "memory") in c["data_dir"] for c in statuses)

        # ...and the throttle silences the next change inside the interval.
        os.environ["FAKE_COUNTS"] = json.dumps({"alpha": 8, "beta": 3})
        h.refresh({"alpha": False, "beta": False, "gamma": False})
        remembers2 = [json.loads(l) for l in open(log) if "remember" in l]
        assert len(remembers2) == 2, "throttled change must not re-remember"
        # But the COUNT still updates even when the rollup is throttled.
        assert h.snapshot_block()["machines"]["alpha"]["memories"] == 8

        # 3. Single-writer rule: a running machine is skipped, marked stale,
        # its cached numbers preserved.
        os.environ["FAKE_COUNTS"] = json.dumps({"alpha": 99, "beta": 3})
        snap = h.refresh({"alpha": True, "beta": False, "gamma": False})
        assert snap["machines"]["alpha"]["stale"] is True
        assert snap["machines"]["alpha"]["memories"] == 8, "cache, not a live read"

        # 4. A machine leaving the roster leaves the aggregate.
        snap = h.refresh({"beta": False})
        assert "alpha" not in snap["machines"]
        assert snap["total_memories"] == 3

    print("host_memory: all assertions passed")


if __name__ == "__main__":
    main()
