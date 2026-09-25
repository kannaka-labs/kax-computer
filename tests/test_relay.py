"""relay unit test — plain python, no NATS.  Run: python tests/test_relay.py
Covers: ASK lines are parsed with a cap, self-asks and blanks dropped, junk
ids refused; only depth-0 replies may ask; unknown depth fails closed; the
ask and answer envelopes verify under the signer's key, carry the relay
block and the right depth, and the answer goes back to the asker.
"""
import json
import os
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import relay  # noqa: E402


def test_extract_asks():
    r = ("Sure. I will check with the others.\n"
         "ASK fc-03: what is the load on your host?\n"
         "ask AGENT001: are you awake?\n"
         "ASK me-01: this is a self ask and must be dropped\n"
         "ASK third-one: over the cap\n"
         "ASK bad.id: dots are not a machine\n"
         "ASK fc-04:    \n")
    asks = relay.extract_asks(r, "me-01")
    assert asks == [{"to": "fc-03", "question": "what is the load on your host?"},
                    {"to": "agent001", "question": "are you awake?"}], asks
    assert relay.extract_asks("no asks here", "x") == []
    assert relay.extract_asks(None, "x") == []
    assert relay.extract_asks("ASK bad.id: hi", "x") == []


def test_depth_policy():
    assert relay.may_ask(0) is True
    assert relay.may_ask(1) is False
    assert relay.may_ask(2) is False
    assert relay.depth_of({"depth": 0}) == 0
    assert relay.depth_of({"depth": 2}) == 2
    assert relay.depth_of(None) == 1, "no record -> fail closed"
    assert relay.depth_of({}) == 1
    assert relay.depth_of({"depth": True}) == 1
    assert relay.depth_of({"depth": -3}) == 1
    assert relay.relay_meta_from_envelope({"prompt": "hi"}) == {"depth": 0, "relay": None}
    m = relay.relay_meta_from_envelope({"relay": {"kind": "ask", "depth": 1, "from": "a", "ask_id": "x"}})
    assert m["depth"] == 1 and m["relay"]["from"] == "a"


def test_envelopes_sign_and_route():
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()

    def verify(env):
        base = json.dumps({k: v for k, v in env.items() if k != "sig"}, sort_keys=True, separators=(",", ":")).encode()
        pub.verify(bytes.fromhex(env["sig"]), base)  # raises on failure

    ask = relay.ask_envelope("manager-skywave", priv, "spacechild-t1", {"to": "agent001", "question": "are you awake?"})
    verify(ask)
    assert ask["machine"] == "agent001"
    assert ask["prompt"].startswith("Question from machine spacechild-t1: ")
    assert ask["relay"] == {"kind": "ask", "from": "spacechild-t1", "ask_id": ask["id"], "depth": 1}
    assert isinstance(ask["ts"], int)

    ans = relay.answer_envelope("manager-skywave", priv, "agent001", ask["relay"], "Yes, awake.")
    verify(ans)
    assert ans["machine"] == "spacechild-t1", "the answer goes back to the asker"
    assert ans["prompt"].startswith(f"Answer from machine agent001 to your question ({ask['id']}): Yes, awake.")
    assert ans["relay"]["depth"] == 2 and ans["relay"]["kind"] == "answer"
    # a huge reply is truncated, not refused — and the truncation is visible
    big = relay.answer_envelope("s", priv, "agent001", ask["relay"], "x" * 10000)
    assert len(big["prompt"]) < 4200
    assert big["prompt"].endswith(" [answer clipped at 4000 of 10000 chars]"), big["prompt"][-60:]
    exact = relay.answer_envelope("s", priv, "agent001", ask["relay"], "y" * 4000)
    assert exact["prompt"].endswith("y" * 4000) and "clipped" not in exact["prompt"]




def test_pending_asks_answer_and_expire():
    class Clock:
        t = 1_000_000.0

        def __call__(self):
            return self.t
    clk = Clock()
    p = relay.PendingAsks(now=clk, timeout_s=600)
    p.add("a1", "spacechild-t1", "agent001")
    p.add("a2", "spacechild-t1", "ghost-zz")
    assert len(p) == 2
    assert p.answered("a1") is True and p.answered("a1") is False, "answered once, then unknown"
    assert p.expired() == [], "nothing has aged out yet"
    clk.t += 601
    gone = p.expired()
    assert [g["ask_id"] for g in gone] == ["a2"] and gone[0]["to"] == "ghost-zz"
    assert len(p) == 0 and p.expired() == []
    priv = Ed25519PrivateKey.generate()
    env = relay.timeout_envelope("manager-skywave", priv, gone[0], 601)
    assert env["machine"] == "spacechild-t1" and env["relay"]["depth"] == 2 and env["relay"]["kind"] == "timeout"
    assert "No answer from machine ghost-zz" in env["prompt"] and "601 seconds" in env["prompt"]
    assert relay.may_ask(relay.depth_of(relay.relay_meta_from_envelope(env))) is False




def test_pending_asks_survive_a_restart():
    import tempfile, os as _os
    path = _os.path.join(tempfile.mkdtemp(), "pending.json")

    class Clock:
        t = 2_000_000.0

        def __call__(self):
            return self.t
    clk = Clock()
    p = relay.PendingAsks(now=clk, timeout_s=600, path=path)
    p.add("k1", "fc-02", "fc-05")
    p.add("k2", "fc-02", "ghost-zz")
    p.answered("k1")
    # "restart": a fresh instance from the same file
    q = relay.PendingAsks(now=clk, timeout_s=600, path=path)
    assert len(q) == 1 and q.answered("k1") is False, "answered asks stay closed across restart"
    clk.t += 601
    gone = q.expired()
    assert [g["ask_id"] for g in gone] == ["k2"], "an ask opened before the restart still times out"
    r = relay.PendingAsks(now=clk, timeout_s=600, path=path)
    assert len(r) == 0, "the expiry was persisted too"
    # a corrupt file is an empty set, not a crash
    open(path, "w").write("{not json")
    assert len(relay.PendingAsks(now=clk, path=path)) == 0


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all relay tests passed")
