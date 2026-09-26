"""brain-cache unit test — plain python, no docker, no NATS.
Run: python tests/test_brain_cache.py
Covers (#41 review F1): machine_brain() caches each machine's KAX_MODEL, and
moving a machine to another brain (docker rm + create_machine.py, RUN3)
rewrites the roster. A roster change must drop that cache, or the running
manager keeps treating the moved machine as its old brain: it skips the
kannaka gate, gets no commons, and announces the old brain in the snapshot.
An unchanged roster keeps the cache (no docker inspect per snapshot).
"""
import json
import os
import sys
import tempfile
import time

BASE = tempfile.mkdtemp()
os.environ["KAX_BASE"] = BASE
os.makedirs(os.path.join(BASE, "manager"), exist_ok=True)
open(os.path.join(BASE, "manager", "trusted_keys.json"), "w").write("{}")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import manager  # noqa: E402

manager.is_running = lambda mid: False  # no docker here; a hibernated machine


def write_roster(data, bump):
    path = manager.ROSTER_PATH
    json.dump(data, open(path, "w"))
    t = time.time() + bump
    os.utime(path, (t, t))


def test_a_roster_change_drops_the_brain_cache():
    write_roster({"agent001": {}}, bump=0)
    r = manager.Roster()
    manager.brains["agent001"] = "agent-brain"
    # RUN3 step 2: create_machine.py rewrites the roster after the new container exists.
    write_roster({"agent001": {}}, bump=10)
    r.reload()
    assert "agent001" not in manager.brains, manager.brains


def test_an_unchanged_roster_keeps_the_cache():
    write_roster({"agent002": {}}, bump=20)
    r = manager.Roster()
    manager.brains["agent002"] = "kannaka-brain-7b-v1"
    r.reload()  # same mtime: nothing re-read
    assert manager.brains.get("agent002") == "kannaka-brain-7b-v1", manager.brains


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("all brain_cache tests passed")
