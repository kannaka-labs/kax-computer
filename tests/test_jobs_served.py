"""seed_jobs_served unit test — plain python.
Run: python tests/test_jobs_served.py
Covers: the counter a manager starts with is the ledger's lifetime job_out
count per machine (not zero), garbage lines and rows without a machine are
skipped, and a missing ledger seeds an empty table.
"""
import json
import os
import sys
import tempfile

BASE = tempfile.mkdtemp()
os.environ["KAX_BASE"] = BASE
os.makedirs(os.path.join(BASE, "manager"), exist_ok=True)
json.dump({}, open(os.path.join(BASE, "manager", "trusted_keys.json"), "w"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import manager  # noqa: E402


def test_seed_counts_lifetime_job_out_rows():
    path = os.path.join(BASE, "ledger.jsonl")
    rows = [
        {"event": "manager_start", "machine": None},
        {"event": "job_out", "machine": "fc-01"},
        {"event": "job_in", "machine": "fc-01"},
        {"event": "job_out", "machine": "fc-01"},
        {"event": "manager_start", "machine": None},          # a restart
        {"event": "job_out", "machine": "agent001"},
        {"event": "job_out", "machine": None},                # no machine: skipped
    ]
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
        f.write("not json at all\n")
    got = manager.seed_jobs_served(path)
    assert got == {"fc-01": 2, "agent001": 1}, got


def test_missing_ledger_seeds_empty():
    assert manager.seed_jobs_served(os.path.join(BASE, "nope.jsonl")) == {}


if __name__ == "__main__":
    test_seed_counts_lifetime_job_out_rows()
    test_missing_ledger_seeds_empty()
    print("all jobs_served tests passed")
