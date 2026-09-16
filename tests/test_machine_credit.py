"""machine_credit unit test — plain python, no NATS, no docker.
Run: python tests/test_machine_credit.py
Covers: the envelope KAX signs to buy runtime for a machine (Agent-Kax #661)
is accepted only with an integer amount_minor in (0, cap]; floats, bools,
zero, negatives and over-cap are refused with a named reason; a valid one
credits the wallet, hash-chains the row and names the signer; and an
envelope with a type the manager does not know is refused rather than
treated as a job (which would wake the machine on an empty prompt).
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


def test_amount_validation():
    cap = manager.MACHINE_CREDIT_MAX_MINOR
    ok = lambda v: manager.machine_credit_amount({"amount_minor": v})  # noqa: E731
    assert ok(1) == (1, None)
    assert ok(cap) == (cap, None)
    assert ok(cap + 1) == (None, "bad_credit_amount")
    assert ok(0) == (None, "bad_credit_amount")
    assert ok(-5) == (None, "bad_credit_amount")
    # a float is the cross-language hazard #513 pinned: Python prints 1.0
    # where V8 prints 1 and the signature never verifies — refuse it outright
    assert ok(1.0) == (None, "bad_credit_amount")
    assert ok(True) == (None, "bad_credit_amount")
    assert ok("5") == (None, "bad_credit_amount")
    assert manager.machine_credit_amount({}) == (None, "bad_credit_amount")


def test_credit_lands_in_the_wallet_and_chain():
    w = manager.Wallets()
    before = w.balance("fc-99")
    row = w.apply("fc-99", 2_500_000, "machine_credit", signer="kax-backend", credit_id="abc")
    assert w.balance("fc-99") == before + 2_500_000
    assert isinstance(row, int)
    # the chain moved and the ledger row names the signer and the reason
    last = json.loads(open(manager.LEDGER).read().strip().splitlines()[-1])
    assert last["event"] == "credit" and last["reason"] == "machine_credit"
    assert last["signer"] == "kax-backend" and last["minor"] == 2_500_000
    assert last["host"] == manager.HOST and len(last["chain"]) == 64


def test_unknown_type_is_not_a_job():
    assert manager.envelope_kind({"type": "machine_create"}) == "machine_create"
    assert manager.envelope_kind({"type": "credit_grant"}) == "credit_grant"
    assert manager.envelope_kind({"type": "machine_credit"}) == "machine_credit"
    assert manager.envelope_kind({"prompt": "hi"}) == "job"
    assert manager.envelope_kind({"type": "teleport"}) is None
    assert manager.envelope_kind({"type": 7}) is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all machine_credit tests passed")
