"""brain-family unit test — plain python, no gateway, no docker.
Run: python tests/test_brain_family.py
Covers: the manager reads a machine's model from its env text (quoted or
bare, missing -> None); the runtime's fleet note puts kin first for a
kannaka-brain machine, lists everyone for a Claude machine, always carries
the ASK instruction, and is empty when a job carries no peers (an old
manager) so nothing changes for that machine.
"""
import os
import sys
import tempfile

BASE = tempfile.mkdtemp()
os.environ["KAX_BASE"] = BASE
os.makedirs(os.path.join(BASE, "manager"), exist_ok=True)
open(os.path.join(BASE, "manager", "trusted_keys.json"), "w").write("{}")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import manager  # noqa: E402

# runtime.py needs a gateway + key at import and lays out its home dir
os.environ.setdefault("KAX_GATEWAY", "http://127.0.0.1:1/v1")
os.environ.setdefault("KAX_API_KEY", "sk-test")
os.environ["KAX_HOME"] = os.path.join(BASE, "home")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine"))
import runtime  # noqa: E402

PEERS = [
    {"id": "fc-04", "host": "debain2", "brain": "kannaka-brain-v1"},
    {"id": "fc-05", "host": "debain2", "brain": "kannaka-brain-v3"},
    {"id": "agent001", "host": "skywave", "brain": "agent-brain"},
    {"id": "fc-09", "host": "debain2", "brain": None},
    "garbage", {"host": "x"},
]


def test_parse_env_model():
    assert manager.parse_env_model("HOME=/home/kax\nKAX_MODEL=kannaka-brain-v1\nKAX_AGENT_ID=fc-04\n") == "kannaka-brain-v1"
    assert manager.parse_env_model('KAX_MODEL="agent-brain"\n') == "agent-brain"
    assert manager.parse_env_model("KAX_MODEL=\n") is None
    assert manager.parse_env_model("KAX_AGENT_ID=fc-01\n") is None
    assert manager.parse_env_model("") is None


def test_kannaka_machine_sees_kin_first():
    note = runtime.peers_note(PEERS, model="kannaka-brain")
    assert note.startswith("Machines in this fleet that think with an open-weight Kannaka brain like yours: "
                           "fc-04 (kannaka-brain-v1, on debain2), fc-05 (kannaka-brain-v3, on debain2)."), note
    assert "Other machines: agent001 (agent-brain, on skywave), fc-09 (unknown brain, on debain2)." in note
    assert "ASK <machine-id>: <question>" in note
    assert "garbage" not in note


def test_kannaka_machine_with_no_kin_is_told_so():
    note = runtime.peers_note([{"id": "agent001", "host": "skywave", "brain": "agent-brain"}],
                              model="kannaka-brain-v3")
    assert "like yours: none right now." in note, note
    assert "Other machines: agent001" in note


def test_claude_machine_lists_everyone():
    note = runtime.peers_note(PEERS, model="agent-brain")
    assert note.startswith("Other machines in this fleet: fc-04 (kannaka-brain-v1, on debain2), "), note
    assert "like yours" not in note
    assert "ASK <machine-id>" in note


def test_relay_note_names_the_message():
    a = runtime.relay_note("Answer from machine fc-05 to your question (abc): The code name is Triptych.")
    assert a.startswith("This message is the answer") and "Do not repeat it" in a and "ASK" in a
    t = runtime.relay_note("No answer from machine fc-05 to your question (abc) within 600s.")
    assert t.startswith("The machine you asked did not answer") and "Do not ask again" in t
    assert runtime.relay_note("Which machines are your kin?") == ""
    assert runtime.relay_note("") == "" and runtime.relay_note(None) == ""
    # an ordinary prompt that merely mentions the phrase mid-sentence is not a relay
    assert runtime.relay_note("Tell me about the phrase 'Answer from machine'.") == ""


def test_outbox_record_names_the_model():
    ok = runtime.outbox_record("j1", "hello", {"total_tokens": 9}, elapsed_s=1.5, model="kannaka-brain-v1", agent="fc-04")
    assert ok == {"id": "j1", "agent": "fc-04", "model": "kannaka-brain-v1", "reply": "hello",
                  "usage": {"total_tokens": 9}, "elapsed_s": 1.5}, ok
    err = runtime.outbox_record("j2", "[machine error] timed out", {}, error="timed out", model="agent-brain", agent="fc-01")
    assert err == {"id": "j2", "agent": "fc-01", "model": "agent-brain", "reply": "[machine error] timed out",
                   "usage": {}, "error": "timed out"}, err
    # the defaults are the machine's own env
    assert runtime.outbox_record("j3", "x", None)["model"] == runtime.MODEL
    assert runtime.outbox_record("j3", "x", None)["usage"] == {}


def test_own_model_note_only_for_kannaka_brains():
    assert runtime.own_model_note("kannaka-brain") == "You yourself think with the open-weight brain 'kannaka-brain'. "
    assert runtime.own_model_note("kannaka-brain-v3").endswith("'kannaka-brain-v3'. ")
    assert runtime.own_model_note("agent-brain") == ""
    assert runtime.own_model_note("claude-sonnet-4-5") == ""


def test_no_peers_changes_nothing():
    assert runtime.peers_note(None) == ""
    assert runtime.peers_note([]) == ""
    assert runtime.peers_note(["garbage", {"host": "x"}]) == ""


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all brain_family tests passed")
