"""failure_text + agent-brain identity unit test — plain python, no gateway.
Run: python tests/test_failure_text.py
Covers (#38): a job that fails on an HTTP error from the gateway reports the
gateway's own explanation, not just the status line — including the
LiteLLM-wrapped provider error, where the useful sentence is the innermost
"message" — with anything key-shaped redacted and the length bounded; a body
that is not JSON is kept as text; a non-HTTP failure is unchanged. And the
agent-brain identity line names the model gateway/config.yaml actually pins,
so the alias cannot move again without this file going red.
"""
import io
import os
import re
import sys
import tempfile
import urllib.error

os.environ.setdefault("KAX_GATEWAY", "http://127.0.0.1:1/v1")
os.environ.setdefault("KAX_API_KEY", "sk-test")
os.environ["KAX_HOME"] = os.path.join(tempfile.mkdtemp(), "home")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine"))
import runtime  # noqa: E402

REPO = os.path.join(os.path.dirname(__file__), "..")


def http_error(code, body, reason="Bad Request"):
    return urllib.error.HTTPError("http://kax-gateway:4000/v1/chat/completions", code, reason,
                                  {}, io.BytesIO(body.encode()))


# What LiteLLM returns when the Anthropic account is out of credit (2026-09-26,
# agent001): the provider's JSON arrives escaped inside LiteLLM's own message.
LITELLM_CREDIT = (
    '{"error":{"message":"litellm.BadRequestError: AnthropicException - '
    '{\\"type\\":\\"error\\",\\"error\\":{\\"type\\":\\"invalid_request_error\\",'
    '\\"message\\":\\"Your credit balance is too low to access the Anthropic API. '
    'Please go to Plans & Billing to upgrade or purchase credits.\\"}}'
    '. Received Model Group=agent-brain\\nAvailable Model Group Fallbacks=None",'
    '"type":null,"param":null,"code":"400"}}')


CREDIT_SENTENCE = ("Your credit balance is too low to access the Anthropic API. "
                   "Please go to Plans & Billing to upgrade or purchase credits.")


def test_litellm_wrapped_provider_error_reports_the_innermost_message():
    text = runtime.failure_text(http_error(400, LITELLM_CREDIT))
    # Exactly the provider's sentence: not the status line (what #38 was about)
    # and not LiteLLM's wrapper, whose escaped JSON buries it.
    assert text == "HTTP 400 from the gateway: " + CREDIT_SENTENCE, text


def test_a_failed_job_writes_the_gateway_explanation_to_the_outbox():
    """End to end through main(): the job file goes in, think() hits the
    gateway's 400, and the outbox record carries the reason in both fields."""
    import json

    def think_fails(*_a, **_k):
        raise http_error(400, LITELLM_CREDIT)

    saved = runtime.think, runtime.IDLE_SECS
    runtime.think, runtime.IDLE_SECS = think_fails, -1  # one pass over the inbox, then return
    try:
        job = os.path.join(runtime.INBOX, "j-credit.json")
        json.dump({"id": "j-credit", "prompt": "hello"}, open(job, "w"))
        runtime.main()
        out = json.load(open(os.path.join(runtime.OUTBOX, "j-credit.json")))
    finally:
        runtime.think, runtime.IDLE_SECS = saved
    assert out["reply"] == "[machine error] HTTP 400 from the gateway: " + CREDIT_SENTENCE, out
    assert out["error"] == "HTTP 400 from the gateway: " + CREDIT_SENTENCE, out
    assert os.path.exists(job + ".failed")


def test_plain_json_error_message_is_used():
    text = runtime.failure_text(http_error(401, '{"error":{"message":"Authentication Error, invalid key"}}',
                                           "Unauthorized"))
    assert text == "HTTP 401 from the gateway: Authentication Error, invalid key", text


def test_string_error_and_detail_shapes():
    assert runtime.failure_text(http_error(404, '{"error":"model not found"}')) == \
        "HTTP 404 from the gateway: model not found"
    assert runtime.failure_text(http_error(422, '{"detail":"max_tokens: field required"}')) == \
        "HTTP 422 from the gateway: max_tokens: field required"


def test_non_json_body_is_kept_as_text_and_whitespace_collapsed():
    text = runtime.failure_text(http_error(502, "<html>\n  Bad   Gateway\n</html>", "Bad Gateway"))
    assert text == "HTTP 502 from the gateway: <html> Bad Gateway </html>", text


def test_empty_body_falls_back_to_the_reason():
    assert runtime.failure_text(http_error(503, "", "Service Unavailable")) == \
        "HTTP 503 from the gateway (Service Unavailable)"


def test_key_shaped_strings_are_redacted():
    body = '{"error":{"message":"bad key sk-live_ABCdef123456 sent as Bearer eyJhbGciOi.xyz"}}'
    text = runtime.failure_text(http_error(401, body, "Unauthorized"))
    assert "sk-live_ABCdef123456" not in text and "eyJhbGciOi" not in text, text
    assert text.count("[redacted]") == 2, text


def test_hosts_and_urls_are_redacted():
    """#40 review F1: an upstream api_base (#41 adds a LAN one from env) must
    not reach an owner's DM or a room line through a connection error."""
    body = ('{"error":{"message":"litellm.APIConnectionError: Connection error. '
            'api_base=http://10.30.0.30:4000/v1 (also tried 192.168.1.7:11434)"}}')
    text = runtime.failure_text(http_error(500, body, "Internal Server Error"))
    assert "10.30.0.30" not in text and "192.168.1.7" not in text and "http://" not in text, text
    assert text.count("[host]") == 2, text


def test_more_credential_shapes_are_redacted():
    body = ('{"error":{"message":"rejected Authorization: Basic dXNlcjpwYXNz; '
            'x-api-key: abc123secret; api_key=zzz999"}}')
    text = runtime.failure_text(http_error(401, body, "Unauthorized"))
    for secret in ("dXNlcjpwYXNz", "abc123secret", "zzz999"):
        assert secret not in text, (secret, text)


def test_control_characters_are_stripped_on_both_paths():
    """#40 review F3: no terminal escapes into the [runtime] log line."""
    http = runtime.failure_text(http_error(400, '{"error":{"message":"bad \\u001b[31mred\\u0007 thing"}}'))
    other = runtime.failure_text(RuntimeError("bad \x1b[31mred\x07 thing"))
    for text in (http, other):
        assert not re.search(r"[\x00-\x1f\x7f]", text), repr(text)
    assert other == "bad [31mred thing", repr(other)


def test_non_http_failures_are_sanitized_and_capped_too():
    """#40 review F2: URLError, KeyError from reply_from, JSON errors take the
    non-HTTP path and write to the same outbox fields."""
    long = runtime.failure_text(Exception("x" * 2000))
    assert len(long) == runtime.FAILURE_TEXT_MAX, len(long)
    url = runtime.failure_text(urllib.error.URLError("[Errno 111] refused by http://10.30.0.30:4000/v1"))
    assert "10.30.0.30" not in url and "[host]" in url, url


def test_the_body_read_is_bounded():
    """#40 review F4: a proxy's HTML error page can be large; read at most 64 KiB."""
    class RecordingBody(io.BytesIO):
        asked = None

        def read(self, n=-1):
            RecordingBody.asked = n
            return super().read(n)

    err = urllib.error.HTTPError("http://kax-gateway:4000/v1/chat/completions", 502, "Bad Gateway",
                                 {}, RecordingBody(b"<html>" + b"x" * 200000 + b"</html>"))
    text = runtime.failure_text(err)
    assert RecordingBody.asked == runtime.FAILURE_BODY_READ_MAX == 65536, RecordingBody.asked
    assert len(text) <= len("HTTP 502 from the gateway: ") + runtime.FAILURE_TEXT_MAX


def test_length_is_bounded():
    text = runtime.failure_text(http_error(400, '{"error":{"message":"%s"}}' % ("x" * 5000)))
    assert len(text) <= len("HTTP 400 from the gateway: ") + runtime.FAILURE_TEXT_MAX, len(text)


def test_non_http_failure_is_unchanged():
    assert runtime.failure_text(TimeoutError("timed out")) == "timed out"
    assert runtime.failure_text(ValueError("bad job")) == "bad job"


def test_agent_brain_identity_names_the_pinned_model():
    cfg = open(os.path.join(REPO, "gateway", "config.yaml"), encoding="utf-8").read()
    m = re.search(r"model_name:\s*agent-brain\s*\n\s*litellm_params:\s*\n\s*model:\s*(\S+)", cfg)
    assert m, "agent-brain entry not found in gateway/config.yaml"
    pinned = m.group(1)  # e.g. anthropic/claude-haiku-4-5
    fam = re.search(r"claude-([a-z]+)-(\d+)-(\d+)", pinned)
    assert fam, f"unexpected agent-brain model id {pinned!r}; update this test and brain_identity together"
    family, version = fam.group(1).capitalize(), f"{fam.group(2)}.{fam.group(3)}"
    ident = runtime.brain_identity("agent-brain")
    assert f"Claude {family} {version}" in ident, (pinned, ident)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("all failure_text tests passed")
