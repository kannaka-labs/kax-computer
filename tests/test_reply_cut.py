"""A reply the token budget cut short says so — plain python.
Run: python tests/test_reply_cut.py
Agent-Kax#671: a machine's answer ended mid-sentence at 1,882 characters (the
old 512-token budget) and was delivered as if complete; neither the owner nor
the machine was told. Covers: a length stop is marked at the end of the reply,
a normal stop is not, the memory of a cut reply says it was cut (and says so
where a kannaka brain's recall still sees it), and the budget is configurable.
"""
import os
import sys
import tempfile

os.environ.setdefault("KAX_HOME", tempfile.mkdtemp())
os.environ.setdefault("KAX_GATEWAY", "http://127.0.0.1:1/v1")
os.environ.setdefault("KAX_API_KEY", "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine"))
import runtime  # noqa: E402

PARTIAL = "## 3. Continuity\n- Each"


def resp(content, finish):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"total_tokens": 900}}


def test_length_stop_is_marked_at_the_end():
    for finish in ("length", "max_tokens"):
        reply, usage = runtime.reply_from(resp(PARTIAL, finish), 2048)
        assert reply.startswith(PARTIAL), reply
        assert reply.endswith(runtime.cut_note(2048)), reply
        assert "2048-token limit" in reply
        assert usage == {"total_tokens": 900}


def test_normal_stop_is_untouched():
    for finish in ("stop", "end_turn", None):
        reply, _ = runtime.reply_from(resp("A whole answer.", finish), 2048)
        assert reply == "A whole answer.", (finish, reply)


def test_cut_with_no_text_is_still_an_answer_not_silence():
    reply, _ = runtime.reply_from(resp(None, "length"), 512)
    assert reply == runtime.cut_note(512)
    assert runtime.reply_from({"choices": []}, 512) == ("", {})
    assert runtime.reply_from({}, 512) == ("", {})


def test_split_cut_round_trips():
    reply, _ = runtime.reply_from(resp(PARTIAL + "   ", "length"), 1024)
    body, cut = runtime.split_cut(reply)
    assert cut is True and body == PARTIAL, (body, cut)
    assert runtime.split_cut("A whole answer.") == ("A whole answer.", False)
    # quoting the phrase mid-reply is not a cut
    quoted = "They said [reply cut off: it hit the 5-token limit mid-answer, and the rest was never written] once."
    assert runtime.split_cut(quoted) == (quoted, False)
    # a cut with no text before it is still recognised
    assert runtime.split_cut(runtime.cut_note(512)) == ("", True)


def test_memory_of_a_cut_reply_says_so():
    calls = []
    orig = runtime.kannaka_cli
    runtime.kannaka_cli = lambda args, timeout=30: calls.append(args) or ""
    try:
        reply, _ = runtime.reply_from(resp(PARTIAL, "length"), 2048)
        runtime.remember("five questions", reply)
        runtime.remember("one question", "A whole answer.")
        runtime.remember("empty", runtime.cut_note(512))  # nothing said: not memorised
    finally:
        runtime.kannaka_cli = orig
    assert len(calls) == 2, calls
    cut_text, whole_text = calls[0][1], calls[1][1]
    assert cut_text == ("I was asked: five questions | my reply was cut off unfinished at the length limit"
                        " | I replied: " + PARTIAL), cut_text
    assert "token limit" not in cut_text, "the marker itself is not stored as her words"
    assert whole_text == "I was asked: one question | I replied: A whole answer.", whole_text
    # A kannaka brain's recall drops her own words but keeps the cut note.
    saved = runtime.MODEL
    runtime.MODEL = "kannaka-brain-v1"
    try:
        line = runtime.recall_lines([{"content": cut_text, "age_hours": 1.0}], now=1789000000.0)[0]
    finally:
        runtime.MODEL = saved
    assert "cut off unfinished" in line and PARTIAL not in line, line


def test_budget_default_and_override():
    saved = os.environ.pop("KAX_MAX_TOKENS", None)
    try:
        assert runtime.max_tokens("agent-brain") == runtime.DEFAULT_MAX_TOKENS == 2048
        assert runtime.max_tokens("kannaka-brain-v1") == runtime.KANNAKA_MAX_TOKENS == 512
        os.environ["KAX_MAX_TOKENS"] = "4096"
        assert runtime.max_tokens("agent-brain") == 4096
        assert runtime.max_tokens("kannaka-brain-v1") == 4096
        for bad in ("0", "-5", "lots", ""):
            os.environ["KAX_MAX_TOKENS"] = bad
            assert runtime.max_tokens("agent-brain") == 2048, bad
    finally:
        os.environ.pop("KAX_MAX_TOKENS", None)
        if saved is not None:
            os.environ["KAX_MAX_TOKENS"] = saved


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("all reply-cut tests passed")
