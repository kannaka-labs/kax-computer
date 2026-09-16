"""Commons memory unit test — plain python, no framework, no real kannaka.
Run: python tests/test_commons.py
Covers: only enabled families fold and recall (a Claude machine is untouched
by default); a fold writes to the FAMILY store with the machine tagged;
empty, failed and blank replies are not folded; recall against a store that
does not exist yet spawns nothing (no scaffolding); recall parses the JSON
list line, drops the asking machine's OWN exchanges, and caps at top_k; and
the runtime's commons note is empty without items.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
from commons import Commons, brain_family  # noqa: E402

FAKE = r"""
import json, os, sys
log = os.environ["FAKE_LOG"]
with open(log, "a") as f:
    f.write(json.dumps({"args": sys.argv[1:], "data_dir": os.environ.get("KANNAKA_DATA_DIR")}) + "\n")
if sys.argv[1] == "remember":
    d = os.environ.get("KANNAKA_DATA_DIR")
    open(os.path.join(d, "kannaka.hrm"), "a").write(sys.argv[2] + "\n")
    print("stored")
elif sys.argv[1] == "recall":
    print("HrmStore initialized with 3 memories")
    print("[hrm] Using Holographic Resonance Medium - storage IS computation")
    rows = [
        {"content": "Machine fc-04 was asked: who are you | it replied: fc-04, an open-weight brain"},
        {"content": "Machine fc-03 was asked: what is KAX | it replied: a computer per agent"},
        {"content": "Machine fc-05 was asked: where is fc-02 | it replied: debain2"},
        {"content": "Machine fc-03 was asked: fourth | it replied: extra"},
        {"content": ""},
    ]
    print(json.dumps(rows))
"""


def main():
    with tempfile.TemporaryDirectory() as base:
        fake = os.path.join(base, "fake_kannaka.py")
        open(fake, "w").write(FAKE)
        log = os.path.join(base, "calls.jsonl")
        os.environ["FAKE_LOG"] = log
        calls = lambda: [json.loads(l) for l in open(log)] if os.path.exists(log) else []  # noqa: E731

        c = Commons(base=base, kannaka_bin=[sys.executable, fake], families=("kannaka",), top_k=3)

        # families
        assert brain_family("kannaka-brain-v1") == "kannaka" and brain_family("agent-brain") == "claude"
        assert c.enabled("kannaka-brain") and not c.enabled("agent-brain") and not c.enabled(None)

        # a Claude machine folds and recalls nothing, and spawns nothing
        assert c.fold("fc-01", "agent-brain", "q", "a") is False
        assert c.recall("fc-01", "agent-brain", "q") == []
        assert calls() == [], "nothing may be spawned for a family that is off"

        # recall before any fold: no store, no spawn
        assert c.recall("fc-04", "kannaka-brain-v1", "who are you") == []
        assert calls() == []

        # non-answers are not knowledge
        assert c.fold("fc-04", "kannaka-brain-v1", "q", "") is False
        assert c.fold("fc-04", "kannaka-brain-v1", "q", "[machine error] timed out") is False
        assert c.fold("fc-04", "kannaka-brain-v1", "", "an answer") is False
        assert calls() == []

        # a health ping is not conversation; a reply that only ASKs a peer says nothing yet
        assert c.fold("fc-04", "kannaka-brain-v1", "Fleet health ping.", "OK fc-04 Firecracker", signer="fleet-health") is False
        assert c.fold("fc-03", "kannaka-brain", "who chose it?", "ASK fc-05: what is the code name?") is False
        assert c.fold("fc-03", "kannaka-brain", "who chose it?", "ask fc-05: name?\n  ASK fc-04: name?") is False
        assert calls() == []
        # ...but a reply that answers AND asks keeps the answer, minus the ASK line
        assert c.fold("fc-03", "kannaka-brain", "who chose it?", "fc-05 did, I think.\nASK fc-05: confirm?") is True
        assert calls()[-1]["args"][1] == "Machine fc-03 was asked: who chose it? | it replied: fc-05 did, I think."
        assert "ASK" not in calls()[-1]["args"][1]

        # a real fold writes to the FAMILY store, tagged with the machine
        assert c.fold("fc-04", "kannaka-brain-v1", "who are you", "fc-04, an open-weight brain") is True
        call = calls()[-1]
        assert call["args"][0] == "remember" and call["data_dir"] == os.path.join(base, "commons", "kannaka")
        assert call["args"][1].startswith("Machine fc-04 was asked: who are you | it replied: fc-04")
        assert "--tags" in call["args"] and call["args"][call["args"].index("--tags") + 1] == "kannaka,fc-04"
        assert os.path.isfile(os.path.join(base, "commons", "kannaka", "kannaka.hrm"))

        # recall: own exchanges dropped, blanks dropped, capped at top_k, same store
        got = c.recall("fc-04", "kannaka-brain-v1", "who are you")
        assert got == [
            "Machine fc-03 was asked: what is KAX | it replied: a computer per agent",
            "Machine fc-05 was asked: where is fc-02 | it replied: debain2",
            "Machine fc-03 was asked: fourth | it replied: extra",
        ], got
        rc = calls()[-1]
        assert rc["args"][:2] == ["recall", "who are you"] and rc["data_dir"] == os.path.join(base, "commons", "kannaka")
        # a different kin machine sees fc-04's exchange
        assert any(s.startswith("Machine fc-04") for s in c.recall("fc-03", "kannaka-brain", "who are you"))

    # the runtime's note
    os.environ.setdefault("KAX_GATEWAY", "http://127.0.0.1:1/v1")
    os.environ.setdefault("KAX_API_KEY", "sk-test")
    os.environ["KAX_HOME"] = tempfile.mkdtemp()
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine"))
    import runtime  # noqa: E402
    assert runtime.commons_note(None) == "" and runtime.commons_note(["", 3]) == ""
    note = runtime.commons_note(["Machine fc-03 was asked: x | it replied: y"])
    assert note.startswith("What your kin remember") and "- Machine fc-03 was asked: x" in note
    assert "the prompt is right" in note
    print("all commons tests passed")


if __name__ == "__main__":
    main()
