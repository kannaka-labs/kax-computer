"""fleet unit test — plain python, no framework, no NATS.
Run: python tests/test_fleet.py
Covers: a foreign snapshot teaches ownership and our own does not; a foreign
event row teaches, a hostless row does not; ownership expires after
FLEET_TTL_S; and classify_unknown says 'foreign' for another host's machine
and 'ghost' for nobody's — the distinction the manager rejects on.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import fleet  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def test_snapshot_learns_foreign_not_own():
    clk = Clock()
    f = fleet.Fleet("skywave", now=clk)
    assert f.learn_snapshot({"host": "skywave", "machines": {"fc-01": {}}}) == 0
    assert f.owner_of("fc-01") is None, "own snapshot must not claim anything"
    assert f.learn_snapshot({"host": "debain2", "machines": {"fc-02": {}, "fc-03": {}}}) == 2
    assert f.owner_of("fc-02") == "debain2"
    assert f.classify_unknown("fc-02") == "foreign"
    assert f.classify_unknown("agent999") == "ghost"
    # a list-shaped machines field is tolerated too
    assert f.learn_snapshot({"host": "o3", "machines": ["gg-01"]}) == 1
    assert f.owner_of("gg-01") == "o3"
    # malformed input teaches nothing and does not raise
    assert f.learn_snapshot(None) == 0
    assert f.learn_snapshot({"machines": {"x": {}}}) == 0


def test_event_row_learns_only_with_foreign_host():
    clk = Clock()
    f = fleet.Fleet("skywave", now=clk)
    assert f.learn_event("fc-04", {"event": "job_in", "host": "debain2"}) is True
    assert f.owner_of("fc-04") == "debain2"
    # a pre-0.12 row carries no host: not a claim
    assert f.learn_event("fc-05", {"event": "job_in"}) is False
    assert f.classify_unknown("fc-05") == "ghost"
    # our own rows are not claims either
    assert f.learn_event("fc-01", {"event": "job_in", "host": "skywave"}) is False
    assert f.owner_of("fc-01") is None


def test_ownership_expires():
    clk = Clock()
    f = fleet.Fleet("skywave", now=clk)
    f.learn_snapshot({"host": "debain2", "machines": {"fc-02": {}}})
    clk.t += fleet.FLEET_TTL_S - 1
    assert f.owner_of("fc-02") == "debain2", "just inside the TTL is still owned"
    clk.t += 2
    assert f.owner_of("fc-02") is None, "a host silent past the TTL no longer owns anything"
    assert f.classify_unknown("fc-02") == "ghost"
    # a fresh claim revives it
    f.learn_event("fc-02", {"event": "wake", "host": "debain2"})
    assert f.classify_unknown("fc-02") == "foreign"


def test_snapshot_teaches_brain_and_peers_lists_live_foreigners():
    clk = Clock()
    f = fleet.Fleet("skywave", now=clk)
    f.learn_snapshot({"host": "debain2", "machines": {
        "fc-03": {"brain": "kannaka-brain"}, "fc-02": {"brain": "agent-brain"}, "fc-09": {}}})
    assert f.brain_of("fc-03") == "kannaka-brain"
    assert f.brain_of("fc-09") is None, "no brain announced -> None, not a guess"
    assert f.brain_of("fc-01") is None, "our own / unknown machine has no foreign brain"
    assert f.peers() == [
        {"id": "fc-02", "host": "debain2", "brain": "agent-brain"},
        {"id": "fc-03", "host": "debain2", "brain": "kannaka-brain"},
        {"id": "fc-09", "host": "debain2", "brain": None},
    ]
    # own snapshot teaches nothing, so our machines never appear as foreign peers
    f.learn_snapshot({"host": "skywave", "machines": {"fc-01": {"brain": "agent-brain"}}})
    assert all(p["id"] != "fc-01" for p in f.peers())
    # a host silent past the TTL takes its machines (and their brains) with it
    clk.t += fleet.FLEET_TTL_S + 1
    assert f.peers() == []
    assert f.brain_of("fc-03") is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all fleet tests passed")
