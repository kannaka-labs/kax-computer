"""Recalled memories reach the prompt oldest first, dated, undated last — plain
python. Run: python tests/test_runtime_memory.py
The memory benchmark's answer stage (kannaka-bench phase 2) showed a model
given unordered, undated excerpts picks the older of two conflicting facts;
the runtime now orders and stamps them and tells the model the latest wins.
"""
import os
import sys
import tempfile

os.environ.setdefault("KAX_HOME", tempfile.mkdtemp())
os.environ.setdefault("KAX_GATEWAY", "http://127.0.0.1:1/v1")
os.environ.setdefault("KAX_API_KEY", "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine"))
import runtime  # noqa: E402

NOW = 1789000000.0  # fixed clock for the labels


def test_oldest_first_dated_undated_last():
    mems = [
        {"content": "I was asked: pre-approval? | I replied: $400,000", "age_hours": 2.0},
        {"content": "I was asked: pre-approval? | I replied: $350,000", "age_hours": 50.0},
        {"content": "no date on this one"},
        {"content": "   "},
    ]
    lines = runtime.recall_lines(mems, now=NOW)
    assert len(lines) == 3, lines
    assert "$350,000" in lines[0] and "$400,000" in lines[1], lines
    assert lines[2].startswith("- [undated] no date"), lines
    assert lines[0].startswith("- [" + runtime.when_label(50.0, NOW) + "] "), lines
    assert runtime.when_label(50.0, NOW) < runtime.when_label(2.0, NOW)


def test_kannaka_brain_reply_still_stripped(monkeypatch=None):
    old = runtime.MODEL
    runtime.MODEL = "kannaka-brain-v3"
    try:
        lines = runtime.recall_lines([{"content": "I was asked: the code name? | I replied: Triptych", "age_hours": 1}], now=NOW)
    finally:
        runtime.MODEL = old
    assert lines == ["- [" + runtime.when_label(1, NOW) + "] Earlier I was asked about: the code name?"], lines


def test_recall_context_uses_the_json_line():
    runtime.kannaka_cli = lambda args, timeout=30: 'noise\n[{"content":"a","age_hours":3},{"content":"b","age_hours":1}]\n'
    out = runtime.recall_context("q")
    assert out.splitlines()[0].endswith("] a") and out.splitlines()[1].endswith("] b"), out
    runtime.kannaka_cli = lambda args, timeout=30: ""
    assert runtime.recall_context("q") == ""


if __name__ == "__main__":
    test_oldest_first_dated_undated_last()
    test_kannaka_brain_reply_still_stripped()
    test_recall_context_uses_the_json_line()
    print("ok test_runtime_memory")
