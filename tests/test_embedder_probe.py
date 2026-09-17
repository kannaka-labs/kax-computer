"""The fleet snapshot carries an embedder probe and the log says when it flips
— plain python. Run: python tests/test_embedder_probe.py
Every store is ollama-encoded since 2026-09-17; a machine whose kannaka
cannot reach the relay thinks without memory silently, so this is the only
signal the fleet has.
"""
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout

BASE = tempfile.mkdtemp()
os.environ["KAX_BASE"] = BASE
os.makedirs(os.path.join(BASE, "manager"), exist_ok=True)
json.dump({}, open(os.path.join(BASE, "manager", "trusted_keys.json"), "w"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import manager  # noqa: E402

URLS = {"relay": "http://172.19.0.251:11434", "host": "http://172.18.0.1:11434", "unset": ""}


def test_probe_reports_each_configured_endpoint():
    calls = []

    def opener(url, timeout):
        calls.append(url)
        return 200 if "172.18" in url else 500

    manager._embedder_last.clear()
    buf = io.StringIO()
    with redirect_stdout(buf):
        out = manager.embedder_probe(URLS, opener=opener)
    assert set(out) == {"relay", "host"}, out          # the empty one is skipped
    assert out["host"]["ok"] is True and out["relay"]["ok"] is False
    assert all(u.endswith("/api/tags") for u in calls)
    assert "ms" in out["relay"] and out["relay"]["url"] == URLS["relay"]
    log = buf.getvalue()
    assert "embedder relay" in log and "DOWN" in log and "embedder host" in log and "UP" in log


def test_log_only_on_state_change():
    manager._embedder_last.clear()
    ok = lambda url, timeout: 200  # noqa: E731
    with redirect_stdout(io.StringIO()):
        manager.embedder_probe({"relay": URLS["relay"]}, opener=ok)
    buf = io.StringIO()
    with redirect_stdout(buf):
        manager.embedder_probe({"relay": URLS["relay"]}, opener=ok)
    assert buf.getvalue() == ""
    buf = io.StringIO()

    def boom(url, timeout):
        raise OSError("connection refused")

    with redirect_stdout(buf):
        out = manager.embedder_probe({"relay": URLS["relay"]}, opener=boom)
    assert out["relay"]["ok"] is False and "DOWN" in buf.getvalue()


if __name__ == "__main__":
    test_probe_reports_each_configured_endpoint()
    test_log_only_on_state_change()
    print("ok test_embedder_probe")
