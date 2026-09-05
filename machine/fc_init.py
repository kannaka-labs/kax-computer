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
"""
import ctypes
import os
import signal
import subprocess
import sys
import time

DATA_DEV = "/dev/vdb"
HOME = "/home/kax"
ENV_FILE = os.path.join(HOME, ".kax", "env")
AGENT = ["/usr/local/bin/python3", "/usr/local/bin/fc_agent.py"]
RUNTIME = ["/usr/local/bin/python3", "/runtime.py"]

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
