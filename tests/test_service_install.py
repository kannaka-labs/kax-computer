"""scripts/service_install.sh against a real ext4 image on a loop device.
Run as root on Linux: python -m pytest tests/test_service_install.py
Skipped anywhere else (it mounts), so CI does not run it; it was run by hand
in a root Linux shell when the script was written and should be again when
the script changes. No firecracker and no KVM: the "machine" is a scratch
directory with a roster, a data disk built the way fc_backend builds one,
and, for the running check, a sleep that calls itself firecracker.
Covers: an application install (root-owned, no setuid, no group/other
write), the previous app kept once, every refusal (not stopped, running,
locked, traversal, absolute path, hard link, too big, bad env, reserved
names, a symlink planted on the disk), the env merge, a single-file put,
and that the disk is unmounted and the lock gone afterwards, pass or fail.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile

import pytest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "service_install.sh")
MID = "svc-test"

pytestmark = pytest.mark.skipif(
    not (sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0
         and shutil.which("losetup") and os.path.exists("/usr/sbin/mkfs.ext4")),
    reason="needs root on Linux with losetup and mkfs.ext4 (it loop-mounts a scratch disk)")


class Scratch:
    def __init__(self, stopped=True, size="64M"):
        self.base = tempfile.mkdtemp(prefix="kax-install-test.")
        self.fc = os.path.join(self.base, "machines", MID, "fc")
        home = os.path.join(self.base, "machines", MID, "home")
        os.makedirs(self.fc)
        os.makedirs(os.path.join(home, ".kax"))
        os.makedirs(os.path.join(home, "data"))
        with open(os.path.join(home, ".kax", "env"), "w") as f:
            f.write('KAX_AGENT_ID=svc-test\nKAX_SERVICE_CMD=["node"]\nPORT=1\nOLD=gone\n')
        self.disk = os.path.join(self.fc, "home.ext4")
        subprocess.run(["truncate", "-s", size, self.disk], check=True)
        subprocess.run(["/usr/sbin/mkfs.ext4", "-q", "-F", "-L", "kaxhome", "-d", home, self.disk], check=True)
        os.makedirs(os.path.join(self.base, "manager"))
        svc = {"name": MID, "cmd": ["node"], "port": 1, "host_port": 18000}
        if stopped:
            svc["stopped"] = True
        json.dump({MID: {"runtime": "firecracker", "slot": 0, "service": svc}},
                  open(os.path.join(self.base, "manager", "roster.json"), "w"))

    def run(self, *args):
        r = subprocess.run(["bash", SCRIPT, *args], capture_output=True, text=True,
                           env=dict(os.environ, KAX_BASE=self.base))
        # whatever happened, the disk is not left mounted and the lock is gone
        assert subprocess.run(["losetup", "-j", self.disk], capture_output=True, text=True).stdout == "", r
        return r

    def locked(self):
        return os.path.exists(os.path.join(self.fc, "install.lock"))

    def look(self):
        """Mount the disk read-only and return (mountpoint, unmount)."""
        mnt = tempfile.mkdtemp(prefix="kax-look.")
        subprocess.run(["mount", "-o", "loop,ro", self.disk, mnt], check=True)
        return mnt, lambda: (subprocess.run(["umount", mnt], check=True), os.rmdir(mnt))

    def plant(self, fn):
        """Do something to the disk as the tenant could have while it ran."""
        mnt = tempfile.mkdtemp(prefix="kax-plant.")
        subprocess.run(["mount", "-o", "loop", self.disk, mnt], check=True)
        try:
            fn(mnt)
        finally:
            subprocess.run(["umount", mnt], check=True)
            os.rmdir(mnt)


def _tar(path, members):
    """members: (name, kind, payload). kind: file, exec, setuid, dir, symlink, hardlink, fifo."""
    with tarfile.open(path, "w:gz") as t:
        for name, kind, payload in members:
            info = tarfile.TarInfo(name)
            info.uid = info.gid = 4242
            info.uname = info.gname = "builder"
            if kind == "dir":
                info.type, info.mode = tarfile.DIRTYPE, 0o777
                t.addfile(info)
            elif kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, payload
                t.addfile(info)
            elif kind == "hardlink":
                info.type, info.linkname = tarfile.LNKTYPE, payload
                t.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                t.addfile(info)
            else:
                data = payload.encode() if isinstance(payload, str) else payload
                info.size = len(data)
                info.mode = {"file": 0o666, "exec": 0o777, "setuid": 0o6755}[kind]
                t.addfile(info, io.BytesIO(data))
    return path


def _mode(path):
    return os.lstat(path).st_mode & 0o7777


def test_app_install_then_replace():
    s = Scratch()
    d = tempfile.mkdtemp()
    first = _tar(os.path.join(d, "app1.tar.gz"), [
        ("dist", "dir", None), ("dist/index.js", "file", "console.log('v1')"),
        ("node_modules/.bin/tool", "exec", "#!/bin/sh\n"), ("bin/su", "setuid", "x"),
        ("current", "symlink", "/etc"), ("rel", "symlink", "dist/index.js")])
    r = s.run(MID, first)
    assert r.returncode == 0, r.stderr
    assert "installed" in r.stdout and not s.locked()
    mnt, done = s.look()
    try:
        assert open(os.path.join(mnt, "app", "dist", "index.js")).read() == "console.log('v1')"
        for root, dirs, files in os.walk(os.path.join(mnt, "app")):
            for name in dirs + files:
                st = os.lstat(os.path.join(root, name))
                assert (st.st_uid, st.st_gid) == (0, 0), name            # not the tarball's 4242
                if not os.path.islink(os.path.join(root, name)):
                    assert not st.st_mode & 0o6022, (name, oct(st.st_mode))   # no setuid/setgid, no group/other write
                    assert st.st_mode & 0o004, name                      # the service can read it
        assert _mode(os.path.join(mnt, "app", "dist")) == 0o755
        assert _mode(os.path.join(mnt, "app", "node_modules", ".bin", "tool")) == 0o755
        assert os.readlink(os.path.join(mnt, "app", "current")) == "/etc"     # kept as a link, never followed
        assert os.stat("/etc").st_uid == 0 and not os.path.exists("/etc/index.js")
        assert not os.path.exists(os.path.join(mnt, "app.prev"))
    finally:
        done()

    second = _tar(os.path.join(d, "app2.tar.gz"), [("dist/index.js", "file", "console.log('v2')")])
    assert s.run(MID, second).returncode == 0
    mnt, done = s.look()
    try:
        assert open(os.path.join(mnt, "app", "dist", "index.js")).read() == "console.log('v2')"
        assert open(os.path.join(mnt, "app.prev", "dist", "index.js")).read() == "console.log('v1')"
        assert not os.path.exists(os.path.join(mnt, "app.new"))
        assert open(os.path.join(mnt, ".kax", "env")).read().startswith("KAX_AGENT_ID=svc-test")   # untouched
    finally:
        done()


def test_bad_tarballs_are_refused_and_change_nothing():
    s = Scratch()
    d = tempfile.mkdtemp()
    good = _tar(os.path.join(d, "good.tar.gz"), [("dist/index.js", "file", "keep me")])
    assert s.run(MID, good).returncode == 0
    cases = {
        "traversal": [("dist/ok.js", "file", "x"), ("../escape.js", "file", "x")],
        "deep-traversal": [("a/b/../../../escape.js", "file", "x")],
        "absolute": [("/etc/kax-escape", "file", "x")],
        "hardlink": [("a", "file", "x"), ("b", "hardlink", "a")],
        "fifo": [("pipe", "fifo", None)],
        "too-big": [("blob", "file", os.urandom(1024) * (80 * 1024))],      # 80 MB into a 64 MB disk
    }
    for name, members in cases.items():
        r = s.run(MID, _tar(os.path.join(d, name + ".tar.gz"), members))
        assert r.returncode == 1, (name, r.stdout, r.stderr)
        assert "service_install:" in r.stderr and not s.locked(), name
    assert not os.path.exists("/etc/kax-escape")
    assert not os.path.exists(os.path.join(tempfile.gettempdir(), "escape.js"))
    notatar = os.path.join(d, "not.tar.gz")
    open(notatar, "w").write("this is not a tarball")
    assert s.run(MID, notatar).returncode == 1
    mnt, done = s.look()
    try:
        assert open(os.path.join(mnt, "app", "dist", "index.js")).read() == "keep me"
        assert sorted(os.listdir(mnt)) == [".kax", "app", "data", "lost+found"]
    finally:
        done()


def test_refuses_a_machine_that_is_not_down():
    d = tempfile.mkdtemp()
    tarball = _tar(os.path.join(d, "a.tar.gz"), [("x", "file", "x")])

    s = Scratch(stopped=False)
    r = s.run(MID, tarball)
    assert r.returncode == 1 and "not a service machine marked stopped" in r.stderr

    s = Scratch()
    fake = subprocess.Popen(["bash", "-c", "exec -a firecracker sleep 60"])
    try:
        open(os.path.join(s.fc, "firecracker.pid"), "w").write(str(fake.pid))
        r = s.run(MID, tarball)
        assert r.returncode == 1 and "still running" in r.stderr
    finally:
        fake.kill()
        fake.wait()
    # a stale pidfile (that pid is gone now) does not block
    assert s.run(MID, tarball).returncode == 0

    s = Scratch()
    open(os.path.join(s.fc, "install.lock"), "w").write("1")
    r = s.run(MID, tarball)
    assert r.returncode == 1 and "install.lock exists" in r.stderr
    assert os.path.exists(os.path.join(s.fc, "install.lock"))       # someone else's lock is not ours to remove
    os.unlink(os.path.join(s.fc, "install.lock"))

    for args in ((), (MID,), ("Bad_Id", tarball), (MID, "--frobnicate", tarball), (MID, tarball, "extra"),
                 ("no-such-machine", tarball), (MID, os.path.join(d, "missing.tar.gz"))):
        assert s.run(*args).returncode in (1, 2), args


def test_env_keeps_inits_lines_and_replaces_the_rest():
    s = Scratch()
    d = tempfile.mkdtemp()
    env = os.path.join(d, "scada.env")
    open(env, "w").write("# plant7\nPORT=5000\nHOST=0.0.0.0\n\nNATS_URL=nats://127.0.0.1:1\nSECRET_VALUE=do-not-print\n")
    r = s.run(MID, "--env", env)
    assert r.returncode == 0, r.stderr
    assert "do-not-print" not in r.stdout + r.stderr                 # names are echoed, values never
    assert "SECRET_VALUE" in r.stdout
    mnt, done = s.look()
    try:
        path = os.path.join(mnt, ".kax", "env")
        assert open(path).read().splitlines() == [
            "KAX_AGENT_ID=svc-test", 'KAX_SERVICE_CMD=["node"]',
            "PORT=5000", "HOST=0.0.0.0", "NATS_URL=nats://127.0.0.1:1", "SECRET_VALUE=do-not-print"]
        st = os.lstat(path)
        assert (st.st_uid, st.st_gid, st.st_mode & 0o777) == (0, 0, 0o600)
        assert not os.path.exists(path + ".new")
    finally:
        done()
    for bad in ('KAX_SERVICE_CMD=["sh","-c","id"]\n', "KAX_API_KEY=x\n", "PORT=1\nthis is not an assignment\n",
                "1BAD=x\n"):
        open(env, "w").write(bad)
        r = s.run(MID, "--env", env)
        assert r.returncode == 1 and not s.locked(), bad
    mnt, done = s.look()
    try:
        assert "PORT=5000" in open(os.path.join(mnt, ".kax", "env")).read()     # refusals changed nothing
    finally:
        done()


def test_put_one_file_and_never_through_a_symlink():
    s = Scratch()
    d = tempfile.mkdtemp()
    keys = os.path.join(d, "api_keys")
    open(keys, "w").write("k1:plant:read\n")
    r = s.run(MID, "--put", keys, "secrets/api_keys")
    assert r.returncode == 0, r.stderr
    mnt, done = s.look()
    try:
        st = os.lstat(os.path.join(mnt, "secrets", "api_keys"))
        assert (st.st_uid, st.st_gid, st.st_mode & 0o7777) == (0, 10001, 0o640)
    finally:
        done()

    outside = tempfile.mkdtemp(prefix="kax-outside.")

    def tenant(mnt):
        os.symlink(outside, os.path.join(mnt, "trap"))                  # a directory link out of the disk
        os.symlink(os.path.join(outside, "victim"), os.path.join(mnt, "data", "link"))
    s.plant(tenant)
    for dest in ("trap/api_keys", "trap/deeper/api_keys", "data/link"):
        r = s.run(MID, "--put", keys, dest)
        assert r.returncode == 1, (dest, r.stdout)
    assert os.listdir(outside) == []                                    # nothing was written outside the disk
    for dest in ("../api_keys", "/etc/api_keys", ".kax/env", "app/x", "log/service.log", "a//b", "a/./b", ""):
        assert s.run(MID, "--put", keys, dest).returncode in (1, 2), dest
    assert not s.locked()
