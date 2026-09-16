"""started_at unit test — plain python, no docker, no firecracker.
Run: python tests/test_started_at.py
Covers: a re-adopted firecracker machine's start time comes from the
pidfile's mtime (the file written at spawn), not from `now`; docker's
RFC 3339 nanosecond timestamps parse; and a machine with no evidence
bills from now (zero), never negative.
"""
import json
import os
import sys
import tempfile
import time

BASE = tempfile.mkdtemp()
os.environ["KAX_BASE"] = BASE
os.makedirs(os.path.join(BASE, "manager"), exist_ok=True)
json.dump({}, open(os.path.join(BASE, "manager", "trusted_keys.json"), "w"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import manager  # noqa: E402


def test_fc_pidfile_mtime_is_the_start():
    mid = "fc-test"
    manager.entries[mid] = {"runtime": "firecracker", "slot": 9}
    d = manager.fc_backend.fc_dir(mid)
    os.makedirs(d, exist_ok=True)
    pidfile = os.path.join(d, "firecracker.pid")
    open(pidfile, "w").write("12345")
    seven_min_ago = time.time() - 420
    os.utime(pidfile, (seven_min_ago, seven_min_ago))
    got = manager.started_at(mid, now=lambda: 0.0)
    assert abs(got - seven_min_ago) < 1.0, (got, seven_min_ago)
    # and the bill that follows is ~7 minutes, not -0.0
    secs = round(time.time() - got, 1)
    assert 415 <= secs <= 425, secs
    assert manager.debit_for_runtime(secs) < 0


def test_docker_timestamp_parses():
    ts = manager.parse_docker_ts("2026-09-16T11:00:30.123456789Z")
    assert abs(ts - 1789556430.123456) < 0.001, ts
    ts2 = manager.parse_docker_ts("2026-09-16T11:00:30.5+00:00")
    assert abs(ts2 - 1789556430.5) < 0.001, ts2


def test_no_evidence_falls_back_to_now():
    mid = "ghost-container"
    manager.entries[mid] = {}
    # docker is not on this box / container does not exist -> exception path
    got = manager.started_at(mid, now=lambda: 4242.0)
    assert got == 4242.0, got


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all started_at tests passed")
