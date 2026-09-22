"""Tests for the QuantumOS runtime backend.

Everything here runs without systemd, Firecracker or a guest: the parts
under test are the predicate, the instance mapping, the liveness rule, the
qsh line guards, and the outbox write. The parts that genuinely need a
machine (a real qsh round trip) are not faked into looking tested.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import qos_backend  # noqa: E402


def test_is_quantumos_only_matches_the_runtime_key():
    assert qos_backend.is_quantumos({"runtime": "quantumos"})
    assert not qos_backend.is_quantumos({"runtime": "firecracker"})
    assert not qos_backend.is_quantumos({})
    # A container's roster entry is {} and must never be mistaken for one.
    assert not qos_backend.is_quantumos(None)
    assert not qos_backend.is_quantumos("quantumos")


def test_instance_defaults_to_machine_id():
    assert qos_backend.instance_of("fc-02", {"runtime": "quantumos"}) == "fc-02"
    assert qos_backend.instance_of("m1", {"runtime": "quantumos", "instance": "qos-01"}) == "qos-01"
    assert qos_backend.instance_of("m1", None) == "m1"
    # An empty instance is not a name; fall back rather than build "/srv/qos/.sock".
    assert qos_backend.instance_of("m1", {"instance": ""}) == "m1"


def test_running_requires_both_pid_and_socket():
    """A live pid with no socket is a supervisor that has not bound yet.
    Reporting that as running would send a job at a console nothing reaches."""
    with tempfile.TemporaryDirectory() as d:
        b = qos_backend.QuantumOSBackend(qos_dir=d)
        # Deliberately NOT touching qos_backend.QOS_DIR. The backend must
        # honour the dir it was constructed with; an earlier version read
        # the module global here and this test passed only because it had
        # been mutated — a test that hid the bug it should have caught.
        name = "qos-t"
        assert not b.running(name)  # nothing at all

        open(os.path.join(d, f"{name}.pid"), "w").write(str(os.getpid()))
        assert not b.running(name)  # pid alive, no socket -> NOT running

        open(os.path.join(d, f"{name}.sock"), "w").write("")
        assert b.running(name)  # both present

        # A dead pid is not running even with the socket file left behind.
        open(os.path.join(d, f"{name}.pid"), "w").write("999999")
        assert not b.running(name)

        # A corrupt pidfile must be false, not an exception.
        open(os.path.join(d, f"{name}.pid"), "w").write("not-a-pid")
        assert not b.running(name)


def test_qsh_refuses_newlines_and_oversized_lines():
    """One prompt per line is the console contract. A half-sent command to
    a kernel prompt is worse than no command, so these refuse rather than
    truncate — and they refuse BEFORE any socket work."""
    b = qos_backend.QuantumOSBackend()
    for bad in ("imprint a\nb", "imprint a\r\nb"):
        try:
            b.qsh("qos-01", bad)
            assert False, "newline should have been refused"
        except ValueError as e:
            assert "newline" in str(e)
    try:
        b.qsh("qos-01", "x" * (qos_backend.QSH_LINE_MAX + 1))
        assert False, "oversized line should have been refused"
    except ValueError as e:
        assert "exceeds" in str(e)


def test_run_job_rejects_an_empty_prompt_without_touching_the_console():
    b = qos_backend.QuantumOSBackend()
    r = b.run_job("qos-01", {"prompt": "   "})
    assert r["ok"] is False and "empty" in r["error"]


def test_run_job_reports_a_failed_round_trip_as_a_result_not_an_exception():
    """A wedged console must fail the job, never the manager loop."""
    b = qos_backend.QuantumOSBackend()

    def boom(name, line, timeout=None):
        raise RuntimeError("console gone")

    b.qsh = boom
    r = b.run_job("qos-01", {"prompt": "ps"})
    assert r["ok"] is False
    assert "console gone" in r["error"]


def test_deliver_writes_an_atomic_outbox_reply():
    """From outbox onward a QuantumOS machine must be indistinguishable
    from a container, and the pump must never see a partial file."""
    with tempfile.TemporaryDirectory() as home:
        b = qos_backend.QuantumOSBackend()
        b.qsh = lambda name, line, timeout=None: "FIELD: winner=\"x\" slot=0\nqsh> "
        out = b.deliver("m1", "qos-01", "job7", {"prompt": "recall x"}, home)

        assert out["ok"] is True
        path = os.path.join(home, "outbox", "job7.json")
        assert os.path.exists(path)
        got = json.load(open(path))
        assert got["id"] == "job7"
        assert got["runtime"] == "quantumos"
        assert got["instance"] == "qos-01"
        assert got["command"] == "recall x"
        assert "winner" in got["output"]
        # no temp file left behind
        assert not [f for f in os.listdir(os.path.join(home, "outbox")) if f.startswith(".")]


def _run():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for f in fns:
        try:
            f()
            print(f"PASS {f.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {f.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_run())
