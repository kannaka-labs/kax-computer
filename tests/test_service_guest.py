"""Service machines, guest half (machine/fc_init.py, machine/fc_agent.py) —
no VM. Run: python -m pytest tests/test_service_guest.py
Covers: how init reads the service command and builds the service's clean
environment; the restart plan (backoff, then giving up after five quick
failures); the size-capped log; the agent's control role over a socketpair
(status, a bounded log tail, a stop that signals init only after answering);
and, on Linux only, the supervise loop itself against real child processes
(spawned as the test's own user: dropping to the service uid needs root, so
that one line is not exercised here).
"""
import ctypes
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine"))
import fc_agent  # noqa: E402

# fc_init binds libc at import, which is PID 1's business on Linux. Where
# there is no libc to bind (a Windows dev box) give it a stand-in for the
# import only.
_real_cdll = ctypes.CDLL
if sys.platform == "win32":
    ctypes.CDLL = lambda *a, **k: types.SimpleNamespace(
        mount=types.SimpleNamespace(), umount2=types.SimpleNamespace())
try:
    import fc_init  # noqa: E402
finally:
    ctypes.CDLL = _real_cdll


# ---------------------------------------------------------------- init: pure parts

def test_service_argv():
    assert fc_init.service_argv({}) is None                      # an ordinary machine
    assert fc_init.service_argv({"KAX_SERVICE_CMD": "  "}) is None
    assert fc_init.service_argv({"KAX_SERVICE_CMD": '["/usr/local/bin/node", "app/dist/index.js"]'}) \
        == ["/usr/local/bin/node", "app/dist/index.js"]
    assert fc_init.service_argv({"KAX_SERVICE_CMD": "python3 srv.py 'a b'"}) == ["python3", "srv.py", "a b"]
    for bad in ("[]", '["a", 1]', '[""]', "[not json"):
        try:
            fc_init.service_argv({"KAX_SERVICE_CMD": bad})
            assert False, f"accepted {bad}"
        except ValueError:
            pass


def test_service_env_is_clean():
    os.environ["KAX_TEST_LEAK"] = "from-init"
    try:
        env = fc_init.service_env({
            "PORT": "5000", "HOME": "/root", "NODE_ENV": "production", "KAX_AGENT_ID": "plant7-scada",
            "KAX_SERVICE_CMD": '["node"]', "KAX_SERVICE_NAME": "plant7-scada"})
    finally:
        del os.environ["KAX_TEST_LEAK"]
    assert env["HOME"] == fc_init.HOME                   # the data disk, whatever the file says
    assert env["PORT"] == "5000" and env["NODE_ENV"] == "production"
    assert env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert not [k for k in env if k.startswith("KAX_SERVICE_")]
    assert "KAX_TEST_LEAK" not in env                    # nothing of init's own environment
    assert env["KAX_AGENT_ID"] == "plant7-scada"


def test_restart_plan_backs_off_then_gives_up():
    rapid, waits = 0, []
    for _ in range(fc_init.SERVICE_MAX_RAPID):
        rapid, delay = fc_init.restart_plan(0.5, rapid)
        waits.append(delay)
    assert waits == [2, 4, 8, 16, None]
    # an exit after a long run is not a quick failure: restart soon, count cleared
    assert fc_init.restart_plan(3600, 4) == (0, 1)
    assert fc_init.restart_plan(fc_init.SERVICE_RAPID_S - 1, 0) == (1, 2)


def test_capped_log_keeps_at_most_two_files():
    d = tempfile.mkdtemp()
    path = os.path.join(d, "service.log")
    out = fc_init.CappedLog(path, cap=1000)
    for i in range(100):
        out.write((f"line {i:04d} " + "x" * 89 + "\n").encode())     # 100 bytes each, 10 kB in all
    out.close()
    assert sorted(os.listdir(d)) == ["service.log", "service.log.1"]
    assert os.path.getsize(path) <= 1000 and os.path.getsize(path + ".1") <= 1000
    assert open(path).read().rstrip().splitlines()[-1].startswith("line 0099")
    # reopening appends and still counts what is already there
    out = fc_init.CappedLog(path, cap=1000)
    out.write(b"y" * 900)
    out.close()
    assert os.path.getsize(path) <= 1000


def test_status_file_is_replaced_whole():
    path = os.path.join(tempfile.mkdtemp(), "kax-service.json")
    fc_init.write_service_status({"state": "running", "pid": 7}, path)
    fc_init.write_service_status({"state": "backoff", "pid": None}, path)
    assert json.load(open(path)) == {"state": "backoff", "pid": None}
    assert not os.path.exists(path + ".tmp")


# ---------------------------------------------------------------- agent: control role

def _control(requests):
    host, guest = socket.socketpair()
    stopped = []
    gf, gw = guest.makefile("rb"), guest.makefile("wb")
    t = threading.Thread(target=fc_agent.serve_control, args=(gf, gw, lambda: stopped.append(time.time())))
    t.start()
    hf = host.makefile("rb")
    replies = []
    for req in requests:
        host.sendall(json.dumps(req).encode() + b"\n")
        replies.append((json.loads(hf.readline()), list(stopped)))
    host.shutdown(socket.SHUT_RDWR)
    t.join(5)
    for f in (hf, gf, gw):
        f.close()
    host.close()
    guest.close()
    return replies, stopped


def test_agent_control_role(monkeypatch):
    d = tempfile.mkdtemp()
    status, logf = os.path.join(d, "status.json"), os.path.join(d, "service.log")
    monkeypatch.setattr(fc_agent, "SERVICE_STATUS", status)
    monkeypatch.setattr(fc_agent, "SERVICE_LOG", logf)

    replies, stopped = _control([{"req": "service_status"}, {"req": "service_log_tail"}])
    assert replies[0][0] == {"ok": "service_status", "status": {"state": "none"}}   # not a service machine
    assert replies[1][0] == {"ok": "service_log_tail", "log": "", "bytes": 0, "size": 0}
    assert stopped == []

    json.dump({"state": "running", "pid": 71, "since": 1.5, "restarts": 0}, open(status, "w"))
    open(logf, "wb").write(b"A" * 200_000 + b"the last line\n")
    replies, stopped = _control([
        {"req": "service_status"},
        {"req": "service_log_tail", "bytes": 14},
        {"req": "service_log_tail", "bytes": 10_000_000},      # asks for more than the cap
        {"req": "service_log_tail", "bytes": "all"},           # not a number: the default
        {"req": "rm -rf"}, ["not", "an", "object"],
        {"req": "service_stop"},
    ])
    assert replies[0][0]["status"]["state"] == "running"
    assert replies[1][0]["log"] == "the last line\n" and replies[1][0]["size"] == 200_014
    assert replies[2][0]["bytes"] == fc_agent.LOG_TAIL_MAX
    assert len(json.dumps(replies[2][0])) < fc_agent.MAX_FRAME
    assert replies[3][0]["bytes"] == fc_agent.LOG_TAIL_DEFAULT
    assert replies[4][0] == {"error": "bad_request"} and replies[5][0] == {"error": "bad_request"}
    assert replies[6][0] == {"ok": "service_stop"}
    assert len(stopped) == 1                                    # init signalled once, and only by the stop


# ---------------------------------------------------------------- init: the supervise loop

def _supervise(monkeypatch, code, stop_when):
    """Run fc_init.run_service against a real child. Returns (status, log)."""
    import subprocess
    d = tempfile.mkdtemp()
    monkeypatch.setattr(fc_init, "HOME", d)
    monkeypatch.setattr(fc_init, "SERVICE_STATUS", os.path.join(d, "status.json"))
    monkeypatch.setattr(fc_init, "SERVICE_LOG", os.path.join(d, "service.log"))
    monkeypatch.setattr(fc_init, "SERVICE_BACKOFF_MAX_S", 0.05)
    monkeypatch.setattr(fc_init, "SERVICE_STOP_WAIT_S", 5)
    monkeypatch.setattr(fc_init, "prepare_service_disk", lambda: None)
    monkeypatch.setattr(fc_init, "spawn_service", lambda argv, env: subprocess.Popen(
        argv, cwd=d, env=dict(env, PATH=os.environ["PATH"]), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True))
    stopping = {"now": False}
    seen = []

    def watch():
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                st = json.load(open(fc_init.SERVICE_STATUS))
            except (OSError, ValueError):
                st = {}
            try:
                text = open(fc_init.SERVICE_LOG).read()
            except OSError:
                text = ""
            if stop_when(st, text):
                seen.append(st)
                break
            time.sleep(0.05)
        stopping["now"] = True

    t = threading.Thread(target=watch)
    t.start()
    fc_init.run_service({"KAX_SERVICE_NAME": "svc", "MARK": "from-env-file"}, "svc",
                        [sys.executable, "-c", code], stopping)
    t.join(35)
    return seen, json.load(open(fc_init.SERVICE_STATUS)), open(fc_init.SERVICE_LOG).read()


def test_supervise_gives_up_after_quick_failures(monkeypatch):
    if not hasattr(os, "killpg"):
        pytest.skip("the supervise loop is Linux process management")
    seen, final, text = _supervise(
        monkeypatch, "import os,sys; print('boom', os.environ['MARK']); sys.exit(3)",
        lambda st, text: st.get("state") == "failed")
    assert seen and seen[0]["last_exit"] == 3 and seen[0]["restarts"] == fc_init.SERVICE_MAX_RAPID - 1
    assert text.count("boom from-env-file") == fc_init.SERVICE_MAX_RAPID
    assert "giving up" in text and "restart in" in text
    assert final["state"] == "stopping" and final["pid"] is None


def test_supervise_stops_a_running_service_with_sigterm(monkeypatch):
    if not hasattr(os, "killpg"):
        pytest.skip("the supervise loop is Linux process management")
    code = ("import signal,sys,time\n"
            "signal.signal(signal.SIGTERM, lambda *a: (print('clean exit', flush=True), sys.exit(0)))\n"
            "print('listening', flush=True)\n"
            "time.sleep(60)\n")
    t0 = time.time()
    # stop only once it has said it is up: its SIGTERM handler is installed by then
    seen, final, text = _supervise(monkeypatch, code,
                                   lambda st, text: st.get("state") == "running" and "listening" in text)
    assert seen and isinstance(seen[0]["pid"], int) and seen[0]["since"] >= t0 - 1
    assert time.time() - t0 < 20                 # it did not wait out the sleep
    assert "listening" in text and "clean exit" in text and "SIGKILL" not in text
    assert final["state"] == "stopping"
    try:
        os.kill(seen[0]["pid"], 0)
        assert False, "the service must be gone when run_service returns"
    except OSError:
        pass


def _as_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


def test_spawn_drops_to_the_service_user(monkeypatch):
    if not _as_root():
        pytest.skip("dropping to the service uid needs root (run in a root shell on Linux to exercise it)")
    d = tempfile.mkdtemp()
    os.chmod(d, 0o755)
    monkeypatch.setattr(fc_init, "HOME", d)
    code = ("import os, json; print(json.dumps([os.getuid(), os.geteuid(), os.getgid(), os.getgroups(), "
            "os.getcwd(), os.environ.get('HOME'), sorted(os.environ)]))")
    # the real interpreter, not a venv link under a home the service user cannot enter
    proc = fc_init.spawn_service([os.path.realpath(sys.executable), "-I", "-c", code],
                                 fc_init.service_env({"PORT": "5000"}))
    out = json.loads(proc.communicate(timeout=20)[0])
    assert out[:4] == [fc_init.SERVICE_UID, fc_init.SERVICE_UID, fc_init.SERVICE_GID, []]
    assert out[4] == os.path.realpath(d) and out[5] == d
    assert set(out[6]) - {"LC_CTYPE"} == {"HOME", "LOGNAME", "PATH", "PORT", "USER"}   # nothing inherited from init
    assert os.getsid(0) != proc.pid                                  # its own session, so its group can be signalled


def test_disk_ownership_on_first_boot(monkeypatch):
    if not _as_root():
        pytest.skip("chown needs root (run in a root shell on Linux to exercise it)")
    d = tempfile.mkdtemp()
    for sub in (".kax", "app/dist", "data/db", "extra"):
        os.makedirs(os.path.join(d, sub))
    for f in (".kax/env", "app/dist/index.js", "data/db/scada.db", "extra/note"):
        open(os.path.join(d, f), "w").write("x")
    os.symlink("/etc/passwd", os.path.join(d, "extra", "link"))
    for root, dirs, files in os.walk(d):
        for name in dirs + files:
            os.lchown(os.path.join(root, name), 1000, 1000)            # as the host's build user left it
    os.lchown(os.path.join(d, "app"), 0, 0)
    os.lchown(os.path.join(d, "app", "dist", "index.js"), 0, 0)
    monkeypatch.setattr(fc_init, "HOME", d)
    monkeypatch.setattr(fc_init, "SERVICE_LOG", os.path.join(d, "log", "service.log"))
    monkeypatch.setattr(fc_init, "mount", lambda *a, **k: True)
    fc_init.prepare_service_disk()
    own = lambda p: (os.lstat(os.path.join(d, p)).st_uid, os.lstat(os.path.join(d, p)).st_gid)  # noqa: E731
    mode = lambda p: os.lstat(os.path.join(d, p)).st_mode & 0o7777  # noqa: E731
    svc = (fc_init.SERVICE_UID, fc_init.SERVICE_GID)
    assert own("") == (0, fc_init.SERVICE_GID) and mode("") == 0o1775   # sticky: root's entries cannot be renamed
    assert own(".kax") == (0, 0) and mode(".kax") == 0o700 and own(".kax/env") == (0, 0)
    assert own("log") == (0, 0) and mode("log") == 0o755
    assert own("data") == svc and own("data/db/scada.db") == svc and own("extra/note") == svc
    assert own("extra/link") == svc
    assert os.stat("/etc/passwd").st_uid == 0                         # the link was chowned, not what it points to
    assert own("app") == (0, 0) and own("app/dist/index.js") == (0, 0)  # the installed app stays root's
    assert os.path.exists(os.path.join(d, ".kax", "owned"))
    # a later boot does not walk the disk again
    os.lchown(os.path.join(d, "extra", "note"), 1234, 1234)
    fc_init.prepare_service_disk()
    assert own("extra/note") == (1234, 1234)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn) and not fn.__code__.co_argcount:
            fn()
            print("ok ", name)
