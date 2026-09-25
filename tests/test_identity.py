"""The identity announcement says how to reach the machine — plain python.
Run: python tests/test_identity.py   (needs the bridge's deps: nats-py, websockets, cryptography, coincurve)
Agent-Kax#664: an owner holding only a machine's pubkey sent NIP-59 gift wraps
to relay.ninja-portal.com and was refused, because the bridge reads kind-4
NIP-04 DMs on public relays and nothing said so. `.identity` now names the
envelope and the relays, from the same list the bridge subscribes to.
"""
import importlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bridge"))

PUB = "0a80e5ec1165e07c7c684f5aa3dea1822066dc092268e722f632cf56a572708d"


def load(relays_env=None):
    if relays_env is None:
        os.environ.pop("KAX_NOSTR_RELAYS", None)
    else:
        os.environ["KAX_NOSTR_RELAYS"] = relays_env
    import bridge
    return importlib.reload(bridge)


def test_payload_names_envelope_and_relays():
    b = load()
    p = b.identity_payload("spacechild-t1", PUB)
    assert p["machine"] == "spacechild-t1" and p["nostr_pubkey"] == PUB, "existing consumers read these two"
    assert p["dm"] == {"kind": 4, "encryption": "nip04",
                       "relays": ["wss://relay.damus.io", "wss://nos.lol", "wss://relay.primal.net"],
                       "accepts": "bound_owner_only"}, p
    assert p["dm"]["relays"] == b.RELAYS, "announced relays are the ones the readers watch"
    assert "relay.ninja-portal.com" not in " ".join(p["dm"]["relays"])


def test_relays_follow_the_env_and_ignore_blanks():
    b = load(" wss://nos.lol , ,wss://relay.example ")
    assert b.RELAYS == ["wss://nos.lol", "wss://relay.example"], b.RELAYS
    assert b.identity_payload("m", PUB)["dm"]["relays"] == b.RELAYS
    b.identity_payload("m", PUB)["dm"]["relays"].append("x")
    assert b.RELAYS == ["wss://nos.lol", "wss://relay.example"], "the payload is a copy"
    load()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("all identity tests passed")
