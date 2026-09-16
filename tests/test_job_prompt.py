"""job_prompt_ok unit test — plain python.  Run: python tests/test_job_prompt.py
A job with no prompt used to wake the machine, bill the runtime and get a
paragraph about the empty message back. It is refused before the wake now.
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


def test_empty_prompt_is_not_a_job():
    assert manager.job_prompt_ok({"prompt": "hi"}) is True
    assert manager.job_prompt_ok({"prompt": ""}) is False
    assert manager.job_prompt_ok({"prompt": "   \n"}) is False
    assert manager.job_prompt_ok({}) is False
    assert manager.job_prompt_ok({"prompt": 42}) is False


if __name__ == "__main__":
    test_empty_prompt_is_not_a_job()
    print("ok test_empty_prompt_is_not_a_job")
