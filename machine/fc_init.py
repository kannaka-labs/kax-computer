#!/usr/local/bin/python3
"""PID 1 of a KAX Firecracker machine.

The rootfs is the kax-machine image (read-only, shared by every microVM on
the host); the machine's own state — /home/kax with inbox, outbox, memory —
is its private ext4 data disk on /dev/vdb. Networking comes from the kernel
(`ip=` on the command line), so the image needs no iproute2.

Boot: mount the pseudo-filesystems and the data disk, export the machine's
environment from <data>/.kax/env, start the vsock agent (the host's mailbox
into and out of this VM), then run the runtime. When the runtime hibernates
(exits) — or the host sends Ctrl-Alt-Del — sync, unmount, and power off; the
firecracker process on the host exits with the VM, which is how the manager
sees "hibernated".

A service machine (docs/SERVICE-MACHINES.md) has KAX_SERVICE_CMD in its env
file instead of a runtime to run. Init then starts that command as an
unprivileged user in the data disk, restarts it with backoff when it exits,
gives up after SERVICE_MAX_RAPID quick failures in a row, keeps its output in
a size-capped log, and never powers off on idle: only a stop from the host
ends the VM.
"""
import ctypes
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time

DATA_DEV = "/dev/vdb"
HOME = "/home/kax"
ENV_FILE = os.path.join(HOME, ".kax", "env")
AGENT = ["/usr/local/bin/python3", "/usr/local/bin/fc_agent.py"]
RUNTIME = ["/usr/local/bin/python3", "/runtime.py"]

# Service machines. The uid is a number, not a name: an image needs no passwd
# entry for it. scripts/service_install.sh uses the same gid.
SERVICE_UID = SERVICE_GID = 10001
SERVICE_STATUS = "/run/kax-service.json"
SERVICE_LOG = os.path.join(HOME, "log", "service.log")
SERVICE_LOG_BYTES = 8 * 1024 * 1024   # per file; one older file is kept
SERVICE_STOP_WAIT_S = 10              # below the host's 15 s kill timeout
SERVICE_RAPID_S = 60                  # an exit sooner than this is a quick failure
SERVICE_MAX_RAPID = 5
SERVICE_BACKOFF_MAX_S = 30
MS_NOSUID, MS_NODEV, MS_REMOUNT = 2, 4, 32

LINUX_REBOOT_CMD_CAD_OFF = 0
# With `reboot=k` on the command line a restart goes through the i8042 reset,
# which Firecracker treats as the guest shutting down: the VMM exits. A
# POWER_OFF merely halts the vCPU and leaves the firecracker process alive.
LINUX_REBOOT_CMD_RESTART = 0x01234567
MS_RDONLY, MS_NOATIME = 1, 1 << 10
EBUSY = 16
libc = ctypes.CDLL(None, use_errno=True)
libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                       ctypes.c_ulong, ctypes.c_char_p]
libc.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]


def log(msg):
    print(f"[init] {msg}", flush=True)


def mount(src, tgt, fstype, flags=0, data=""):
    # The mount(2) syscall directly: PID 1 is root, but the image's setuid
    # /usr/bin/mount is owned by the unprivileged build user (files are
    # extracted without root), so exec'ing it would DROP privileges.
    try:
        os.makedirs(tgt, exist_ok=True)
    except OSError:
        pass
    r = libc.mount(src.encode(), tgt.encode(), fstype.encode(), flags, data.encode() or None)
    if r == 0:
        return True
    err = ctypes.get_errno()
    if err == EBUSY:
        return True  # already mounted (e.g. devtmpfs by the kernel)
    log(f"mount {tgt} ({fstype}) failed: errno {err} {os.strerror(err)}")
    return False


def load_env():
    env = {}
    try:
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
    except FileNotFoundError:
        log(f"no {ENV_FILE}; runtime will run with defaults")
    os.environ.update(env)
    return env


def shutdown(procs, code=0):
    for p in procs:
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
    t = time.time() + 5
    for p in procs:
        while p and p.poll() is None and time.time() < t:
            time.sleep(0.1)
    for p in procs:
        if p and p.poll() is None:
            p.kill()
    libc.sync()
    if libc.umount2(HOME.encode(), 0) != 0:
        log(f"umount {HOME}: errno {ctypes.get_errno()}")
    libc.sync()
    log("shutting down (guest reset -> firecracker exits)")
    libc.reboot(LINUX_REBOOT_CMD_RESTART)
    os._exit(code)  # unreachable when the reboot succeeds


# ---------------------------------------------------------------- service

def service_argv(env):
    """The command a service machine runs, or None for an ordinary machine.
    A JSON array of strings, or a string split shell-style; no shell runs."""
    raw = (env.get("KAX_SERVICE_CMD") or "").strip()
    if not raw:
        return None
    argv = json.loads(raw) if raw.startswith("[") else shlex.split(raw)
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ValueError("KAX_SERVICE_CMD must be a non-empty list of non-empty strings")
    return argv


def service_env(env):
    """A clean environment for the service: a PATH, the data disk as HOME,
    and every variable of the env file except init's own KAX_SERVICE_*.
    Nothing of init's environment leaks in."""
    out = {"PATH": "/usr/local/bin:/usr/bin:/bin", "USER": "kax", "LOGNAME": "kax"}
    out.update({k: v for k, v in env.items() if not k.startswith("KAX_SERVICE_")})
    out["HOME"] = HOME
    return out


def restart_plan(ran_s, rapid):
    """After the service exits: (quick failures in a row, seconds to wait
    before the restart). A wait of None means give up. An exit after a long
    run restarts in a second and clears the count; quick failures wait 2, 4,
    8, 16 s and the fifth in a row is the last."""
    rapid = rapid + 1 if ran_s < SERVICE_RAPID_S else 0
    if rapid >= SERVICE_MAX_RAPID:
        return rapid, None
    return rapid, min(SERVICE_BACKOFF_MAX_S, 2 ** rapid)


class CappedLog:
    """Append-only log that never holds more than two files of `cap` bytes:
    when the current file would pass the cap it becomes <path>.1, replacing
    the one before."""

    def __init__(self, path, cap=SERVICE_LOG_BYTES):
        self.path, self.cap = path, cap
        self._lock = threading.Lock()
        self._f = open(path, "ab")
        self._size = os.path.getsize(path)

    def write(self, data):
        with self._lock:
            if self._size and self._size + len(data) > self.cap:
                self._f.close()
                os.replace(self.path, self.path + ".1")
                self._f = open(self.path, "ab")
                self._size = 0
            self._f.write(data)
            self._f.flush()
            self._size += len(data)

    def note(self, msg):
        log(msg)
        self.write(f"[init] {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}\n".encode())

    def close(self):
        with self._lock:
            self._f.close()


def write_service_status(status, path=None):
    path = path or SERVICE_STATUS
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(status, f)
    os.replace(tmp, path)


def prepare_service_disk():
    """Ownership on the data disk. The top directory is root's, group-writable
    by the service and sticky, so the service can make its own files there
    but cannot rename or replace what root owns: .kax (the env file), log,
    and app (what service_install.sh unpacked)."""
    mount(DATA_DEV, HOME, "ext4", MS_REMOUNT | MS_NOSUID | MS_NODEV | MS_NOATIME)
    os.chown(HOME, 0, SERVICE_GID)
    os.chmod(HOME, 0o1775)
    kax = os.path.join(HOME, ".kax")
    os.makedirs(kax, exist_ok=True)
    for root, dirs, files in os.walk(kax):
        for name in [root] + [os.path.join(root, f) for f in files]:
            os.lchown(name, 0, 0)
    os.chmod(kax, 0o700)
    logdir = os.path.dirname(SERVICE_LOG)
    if os.path.islink(logdir):
        os.unlink(logdir)
    os.makedirs(logdir, exist_ok=True)
    os.chown(logdir, 0, 0)
    os.chmod(logdir, 0o755)
    data = os.path.join(HOME, "data")
    if not os.path.lexists(data):
        os.mkdir(data)
        os.chown(data, SERVICE_UID, SERVICE_GID)
    marker = os.path.join(kax, "owned")
    if os.path.exists(marker):
        return
    # First boot: the disk was built on the host as the host's user. Hand the
    # service everything that is not root's to keep.
    for top in os.listdir(HOME):
        if top in (".kax", "log", "app", "app.prev", "lost+found"):
            continue
        path = os.path.join(HOME, top)
        os.lchown(path, SERVICE_UID, SERVICE_GID)
        if os.path.isdir(path) and not os.path.islink(path):
            for root, dirs, files in os.walk(path):
                for name in dirs + files:
                    os.lchown(os.path.join(root, name), SERVICE_UID, SERVICE_GID)
    open(marker, "w").close()


def reap(pid_wanted=None):
    """PID 1 reaps every orphan. Returns the exit code of `pid_wanted` if it
    was among them, else None."""
    code = None
    try:
        while True:
            pid, status = os.waitpid(-1, os.WNOHANG)
            if pid == 0:
                break
            if pid == pid_wanted:
                code = os.waitstatus_to_exitcode(status)
    except ChildProcessError:
        pass
    return code


def kill_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


def pump(stream, out):
    for chunk in iter(lambda: stream.read1(65536), b""):
        out.write(chunk)


def spawn_service(argv, env):
    """Start the service as the unprivileged service user, in its own session
    (so the whole process group can be signalled), with the data disk as its
    working directory and both output streams on one pipe."""
    return subprocess.Popen(
        argv, cwd=HOME, env=env, user=SERVICE_UID, group=SERVICE_GID, extra_groups=[],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True)


def run_service(env, mid, argv, stopping):
    """Supervise the service until the host asks for a stop. Returns with the
    service and everything it spawned dead."""
    prepare_service_disk()
    out = CappedLog(SERVICE_LOG)
    clean = service_env(env)
    status = {"name": env.get("KAX_SERVICE_NAME") or mid, "state": "starting", "pid": None,
              "since": None, "restarts": 0, "last_exit": None, "last_exit_at": None}
    write_service_status(status)
    rapid = 0
    proc = None
    while not stopping["now"]:
        started = time.time()
        try:
            proc = spawn_service(argv, clean)
        except (OSError, subprocess.SubprocessError) as e:
            proc, code = None, 127
            out.note(f"service failed to start: {e}")
        else:
            threading.Thread(target=pump, args=(proc.stdout, out), daemon=True).start()
            status.update(state="running", pid=proc.pid, since=round(started, 3))
            write_service_status(status)
            out.note(f"service started: pid {proc.pid}")
            code = None
            while code is None and not stopping["now"]:
                code = reap(proc.pid)
                if code is None:
                    time.sleep(0.5)
            if code is None:
                break  # stop requested; the service is still running
            proc.returncode = code
            kill_group(proc.pid, signal.SIGKILL)  # nothing it spawned may hold the port
            proc = None
        rapid, delay = restart_plan(time.time() - started, rapid)
        status.update(pid=None, since=None, last_exit=code, last_exit_at=round(time.time(), 3))
        if delay is None:
            status["state"] = "failed"
            write_service_status(status)
            out.note(f"service exited with {code}; {rapid} quick failures in a row, giving up. "
                     "The machine stays up so the host can read this log; stop and start it to try again.")
            while not stopping["now"]:
                reap()
                time.sleep(0.5)
            break
        status["state"] = "backoff"
        write_service_status(status)
        out.note(f"service exited with {code}; restart in {delay}s")
        until = time.time() + delay
        while time.time() < until and not stopping["now"]:
            reap()
            time.sleep(0.2)
        status["restarts"] += 1
    status.update(state="stopping", pid=None, since=None)
    write_service_status(status)
    if proc is not None:
        out.note(f"stop requested: SIGTERM, then up to {SERVICE_STOP_WAIT_S}s")
        kill_group(proc.pid, signal.SIGTERM)
        until = time.time() + SERVICE_STOP_WAIT_S
        code = None
        while code is None and time.time() < until:
            code = reap(proc.pid)
            if code is None:
                time.sleep(0.1)
        if code is None:
            out.note("service did not exit in time: SIGKILL")
        kill_group(proc.pid, signal.SIGKILL)
        proc.returncode = code if code is not None else -signal.SIGKILL
    if os.getpid() == 1:
        # Anything the service left in another session would hold the data
        # disk busy at unmount. As PID 1 this reaches every process but init.
        try:
            os.kill(-1, signal.SIGKILL)
        except OSError:
            pass
    out.close()


def main():
    log("kax firecracker machine booting")
    mount("proc", "/proc", "proc")
    mount("sysfs", "/sys", "sysfs")
    mount("devtmpfs", "/dev", "devtmpfs")
    mount("devpts", "/dev/pts", "devpts")
    mount("tmpfs", "/tmp", "tmpfs", 0, "mode=1777")
    mount("tmpfs", "/run", "tmpfs")

    # data disk: wait briefly for the virtio device, then mount rw
    for _ in range(50):
        if os.path.exists(DATA_DEV):
            break
        time.sleep(0.1)
    if not mount(DATA_DEV, HOME, "ext4", MS_NOATIME):
        log(f"FATAL: cannot mount {DATA_DEV} on {HOME}")
        shutdown([], 1)

    env = load_env()
    mid = env.get("KAX_AGENT_ID", "kax-machine")
    try:
        with open("/proc/sys/kernel/hostname", "w") as f:
            f.write(mid)
    except OSError:
        pass
    os.environ.setdefault("HOME", HOME)
    os.environ.setdefault("KAX_HOME", HOME)
    os.environ.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")

    if env.get("KAX_NETCHECK"):
        import urllib.request
        try:
            with urllib.request.urlopen(env["KAX_NETCHECK"], timeout=5) as r:
                log(f"netcheck {env['KAX_NETCHECK']} -> {r.status}")
        except Exception as e:
            log(f"netcheck {env['KAX_NETCHECK']} FAILED: {e}")

    # Ctrl-Alt-Del from the host (firecracker SendCtrlAltDel) -> SIGINT here
    libc.reboot(LINUX_REBOOT_CMD_CAD_OFF)
    stopping = {"now": False}

    def on_stop(signum, frame):
        stopping["now"] = True

    signal.signal(signal.SIGINT, on_stop)
    signal.signal(signal.SIGTERM, on_stop)

    try:
        argv = service_argv(env)
    except ValueError as e:
        log(f"FATAL: {e}")
        shutdown([], 1)
    if argv:
        # The mailbox roles still answer (the host's shim connects to them),
        # but a service machine has no inbox: keep those directories off the
        # service's disk.
        agent = subprocess.Popen(AGENT, cwd="/", env=dict(
            os.environ, KAX_HOME="/run/kax-mailbox",
            KAX_SERVICE_STATUS=SERVICE_STATUS, KAX_SERVICE_LOG=SERVICE_LOG))
        log(f"{mid} up as a service machine: agent pid {agent.pid}, command {argv[0]}")
        run_service(env, mid, argv, stopping)
        log("stop requested by host")
        shutdown([agent], 0)

    agent = subprocess.Popen(AGENT, cwd=HOME)
    runtime = subprocess.Popen(RUNTIME, cwd=HOME)
    log(f"{mid} up: agent pid {agent.pid}, runtime pid {runtime.pid}")

    while runtime.poll() is None and not stopping["now"]:
        # PID 1 reaps orphans
        try:
            while True:
                pid, _ = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    break
                if pid == runtime.pid:
                    runtime.returncode = 0
                    break
        except ChildProcessError:
            pass
        time.sleep(0.5)
    log("runtime exited" if not stopping["now"] else "stop requested by host")
    shutdown([runtime, agent], 0)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # PID 1 must never die
        log(f"init crashed: {e}")
        sys.stdout.flush()
        shutdown([], 1)
