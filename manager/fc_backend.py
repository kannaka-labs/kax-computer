"""Firecracker backend for KAX machines — the microVM twin of `docker create /
start / stop / inspect`.

A Firecracker machine is:
  /srv/kax/fc/vmlinux, rootfs.ext4      shared guest kernel + read-only rootfs
                                        (built from the kax-machine image by
                                        scripts/fc_build_rootfs.sh)
  /srv/kax/machines/<id>/fc/home.ext4   the machine's private data disk
                                        (/home/kax in the guest: inbox, outbox,
                                        memory, .kax/env) — built from the host
                                        home dir at create time
  /srv/kax/machines/<id>/fc/config.json firecracker config (tap, vsock, drives)
  /srv/kax/machines/<id>/home/          the HOST side of the mailbox: the
                                        manager writes inbox/, reads outbox/,
                                        exactly as it does for a container

What a container gets from a bind mount, a microVM gets from a shim: for each
running machine a thread connects to the guest agent over vsock and mirrors
host inbox/*.json into the guest and guest outbox/*.json back out. manager.py
and runtime.py are unchanged by the runtime choice.

Slots: each machine owns one slot (0..SLOTS-1) for life. The slot fixes its
tap (kaxtap<slot>, pre-created on the tenant bridge by kax-fc-net.service and
owned by the manager's user, so no root is needed at runtime), its IP
(IP_BASE + slot + 1 on the tenant subnet), its guest CID (3 + slot) and MAC.

Lifecycle: running == the firecracker process is alive. The guest powers
itself off when the runtime hibernates (idle) and the process exits; the
manager sees that exactly as it sees a stopped container. stop() asks the
guest to shut down cleanly (Ctrl-Alt-Del -> init) and kills after a timeout.
While a machine is running its data disk belongs to the guest; the host copy
of home/memory is refreshed from the disk (debugfs, no mount, no root) after
each hibernate so host_memory keeps aggregating the same directory.
"""
import glob
import http.client
import json
import os
import signal
import socket
import subprocess
import threading
import time

BASE = os.environ.get("KAX_BASE", "/srv/kax")
FC_DIR = os.environ.get("KAX_FC_DIR", f"{BASE}/fc")
KERNEL = os.environ.get("KAX_FC_KERNEL", f"{FC_DIR}/vmlinux")
ROOTFS = os.environ.get("KAX_FC_ROOTFS", f"{FC_DIR}/rootfs.ext4")
# Named read-only rootfs images for service machines (docs/SERVICE-MACHINES.md),
# built by scripts/fc_build_service_rootfs.sh.
SERVICE_ROOTFS_DIR = os.environ.get("KAX_FC_SERVICE_ROOTFS_DIR", f"{FC_DIR}/services")
FIRECRACKER = os.environ.get("KAX_FIRECRACKER_BIN", "/usr/local/bin/firecracker")
MKFS = os.environ.get("KAX_MKFS_EXT4", "/usr/sbin/mkfs.ext4")
DEBUGFS = os.environ.get("KAX_DEBUGFS", "/usr/sbin/debugfs")
SLOTS = int(os.environ.get("KAX_FC_SLOTS", "16"))
TAP_PREFIX = os.environ.get("KAX_FC_TAP_PREFIX", "kaxtap")
IP_BASE = os.environ.get("KAX_FC_IP_BASE", "172.19.100.0")
NETMASK = os.environ.get("KAX_FC_NETMASK", "255.255.0.0")
GATEWAY_IP = os.environ.get("KAX_FC_GATEWAY_IP", "172.19.0.1")  # the bridge; unused on an internal net
AGENT_PORT = 5000
HOME_DISK_SIZE = os.environ.get("KAX_FC_HOME_SIZE", "2G")
STOP_TIMEOUT_S = 15


def home_of(mid):
    return f"{BASE}/machines/{mid}/home"


def fc_dir(mid):
    return f"{BASE}/machines/{mid}/fc"


def slot_ip(slot):
    a, b, c, d = (int(x) for x in IP_BASE.split("."))
    n = (a << 24 | b << 16 | c << 8 | d) + slot + 1
    return f"{n >> 24 & 255}.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"


def slot_cid(slot):
    return 3 + slot


def slot_mac(slot):
    return f"AA:FC:00:00:00:{slot:02X}"


def slot_tap(slot):
    return f"{TAP_PREFIX}{slot}"


def free_slot(roster):
    """Lowest slot no firecracker machine in the roster holds."""
    used = {e.get("slot") for e in roster.values()
            if isinstance(e, dict) and e.get("runtime") == "firecracker"}
    for s in range(SLOTS):
        if s not in used:
            return s
    raise RuntimeError(f"no free firecracker slot ({SLOTS} in use)")


def is_firecracker(entry):
    return isinstance(entry, dict) and entry.get("runtime") == "firecracker"


def service_rootfs(image):
    """The rootfs a service machine boots: a named image, or the shared one."""
    return f"{SERVICE_ROOTFS_DIR}/{image}.ext4" if image else ROOTFS


# ---------------------------------------------------------------- create

def write_env(mid, env):
    d = os.path.join(home_of(mid), ".kax")
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    path = os.path.join(d, "env")
    with open(path, "w") as f:
        for k, v in env.items():
            f.write(f"{k}={v}\n")
    os.chmod(path, 0o600)


def build_home_disk(mid, size=HOME_DISK_SIZE):
    """Populate the machine's data disk from its host home dir. Unprivileged:
    mkfs.ext4 -d needs no mount and no root."""
    os.makedirs(fc_dir(mid), exist_ok=True)
    out = os.path.join(fc_dir(mid), "home.ext4")
    tmp = out + ".tmp"
    if os.path.exists(tmp):
        os.unlink(tmp)
    subprocess.run(["truncate", "-s", size, tmp], check=True)
    subprocess.run([MKFS, "-q", "-F", "-L", "kaxhome", "-d", home_of(mid), tmp],
                   check=True, capture_output=True, text=True)
    os.replace(tmp, out)
    return out


def write_config(mid, slot, vcpus=1, mem_mib=1024, rootfs=None):
    d = fc_dir(mid)
    os.makedirs(d, exist_ok=True)
    cfg = {
        "boot-source": {
            "kernel_image_path": KERNEL,
            "boot_args": ("console=ttyS0 reboot=k panic=1 pci=off quiet loglevel=4 "
                          f"ip={slot_ip(slot)}::{GATEWAY_IP}:{NETMASK}:{mid}:eth0:off "
                          "root=/dev/vda ro init=/sbin/init"),
        },
        "drives": [
            {"drive_id": "rootfs", "path_on_host": rootfs or ROOTFS,
             "is_root_device": True, "is_read_only": True},
            {"drive_id": "home", "path_on_host": os.path.join(d, "home.ext4"),
             "is_root_device": False, "is_read_only": False},
        ],
        "network-interfaces": [
            {"iface_id": "eth0", "guest_mac": slot_mac(slot), "host_dev_name": slot_tap(slot)},
        ],
        "vsock": {"guest_cid": slot_cid(slot), "uds_path": os.path.join(d, "v.sock")},
        "machine-config": {"vcpu_count": int(vcpus), "mem_size_mib": int(mem_mib)},
    }
    path = os.path.join(d, "config.json")
    tmp = path + ".tmp"
    json.dump(cfg, open(tmp, "w"), indent=1)
    os.replace(tmp, path)
    return path


def create(mid, slot, env, vcpus=1, mem_mib=1024, home_size=HOME_DISK_SIZE, rootfs=None):
    """Create a hibernated firecracker machine from an existing host home dir
    (inbox/outbox/memory/.kannaka already laid out by create_machine)."""
    if os.path.exists(os.path.join(fc_dir(mid), "home.ext4")):
        raise RuntimeError(f"firecracker machine {mid} already exists")
    for p in (KERNEL, rootfs or ROOTFS, FIRECRACKER):
        if not os.path.exists(p):
            raise RuntimeError(f"firecracker host not set up: missing {p}")
    write_env(mid, env)
    build_home_disk(mid, home_size)
    write_config(mid, slot, vcpus, mem_mib, rootfs)
    return {"runtime": "firecracker", "slot": slot, "vcpus": int(vcpus), "mem_mib": int(mem_mib)}


# ---------------------------------------------------------------- vsock

def vsock_open(uds, role, timeout=2):
    """Connect to the guest agent through firecracker's vsock UDS and declare
    a role. Returns (socket, reader). Raises OSError/RuntimeError if the
    guest is not (yet) listening."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(uds)
        s.sendall(f"CONNECT {AGENT_PORT}\n".encode())
        f = s.makefile("rb")
        line = f.readline()
        if not line.startswith(b"OK"):
            raise RuntimeError(f"vsock: {line.decode(errors='replace').strip() or 'closed'}")
        s.sendall(json.dumps({"role": role}).encode() + b"\n")
        s.settimeout(None)
        return s, f
    except Exception:
        s.close()
        raise


def send_frame(sock, obj):
    sock.sendall(json.dumps(obj).encode() + b"\n")


def read_frame(reader):
    line = reader.readline(4 * 1024 * 1024)
    if not line:
        return None
    return json.loads(line)


def control(mid, req, timeout=2.0):
    """One request to the guest agent's control role, one reply (or None if
    the guest hung up). Used for a service machine's status, log tail and
    clean stop. Raises OSError/RuntimeError when the guest is not listening."""
    s, f = vsock_open(os.path.join(fc_dir(mid), "v.sock"), "control", timeout=timeout)
    try:
        s.settimeout(timeout)
        send_frame(s, req)
        return read_frame(f)
    finally:
        f.close()
        s.close()


def push_jobs(sock, reader, inbox, processed, stop):
    """Host inbox -> guest. A file is moved to processed/ only once the guest
    has acked it, so nothing is lost if the connection drops mid-push."""
    os.makedirs(processed, exist_ok=True)
    while not stop.is_set():
        for path in sorted(glob.glob(os.path.join(inbox, "*.json"))):
            name = os.path.basename(path)
            try:
                body = json.load(open(path))
            except Exception:
                continue  # half-written by the manager; next pass
            send_frame(sock, {"name": name, "body": body})
            ack = read_frame(reader)
            if ack is None:
                return
            if ack.get("ok") == name:
                os.replace(path, os.path.join(processed, name))
        stop.wait(0.5)


def pull_results(sock, reader, outbox, stop):
    """Guest outbox -> host outbox (the manager pumps it to NATS from there).
    The guest sends pings when idle; a 60s silence means the peer is gone."""
    sock.settimeout(60)
    while not stop.is_set():
        try:
            frame = read_frame(reader)
        except socket.timeout:
            return
        if frame is None:
            return
        if "ping" in frame:
            send_frame(sock, {"ok": "ping"})
            continue
        name = os.path.basename(str(frame.get("name", "")))
        if not name.endswith(".json") or name.startswith("."):
            continue
        tmp = os.path.join(outbox, f".{name}.tmp")
        json.dump(frame.get("body"), open(tmp, "w"))
        os.replace(tmp, os.path.join(outbox, name))
        send_frame(sock, {"ok": name})


# ---------------------------------------------------------------- lifecycle

class _UDSHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self._uds = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(self._uds)
        self.sock = s


def _pid_alive(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"firecracker" in f.read()
    except OSError:
        return False


class FirecrackerBackend:
    def __init__(self, log=print):
        self.log = log
        self._procs = {}   # mid -> Popen we spawned (reaped by its shim)
        self._shims = {}   # mid -> Thread
        self._lock = threading.Lock()

    # --- state

    def pid(self, mid):
        try:
            return int(open(os.path.join(fc_dir(mid), "firecracker.pid")).read().strip())
        except (OSError, ValueError):
            return None

    def running(self, mid):
        pid = self.pid(mid)
        return pid is not None and _pid_alive(pid)

    # --- start / stop

    def start(self, mid):
        """Boot the machine (no-op if running). Returns True if it was started.
        The process is detached in its own session so it outlives the manager
        (KillMode=process on the unit); on restart the manager re-adopts it
        via the pidfile."""
        with self._lock:
            if self.running(mid):
                self.ensure_shim(mid)
                return False
            d = fc_dir(mid)
            cfg = os.path.join(d, "config.json")
            if not os.path.exists(cfg):
                raise RuntimeError(f"{mid}: no firecracker config at {cfg}")
            for sock_name in ("fc.sock", "v.sock"):
                try:
                    os.unlink(os.path.join(d, sock_name))
                except FileNotFoundError:
                    pass
            console = open(os.path.join(d, "console.log"), "wb")
            proc = subprocess.Popen(
                [FIRECRACKER, "--api-sock", os.path.join(d, "fc.sock"), "--config-file", cfg],
                stdin=subprocess.DEVNULL, stdout=console, stderr=subprocess.STDOUT,
                start_new_session=True, cwd=d)
            console.close()
            with open(os.path.join(d, "firecracker.pid"), "w") as f:
                f.write(str(proc.pid))
            self._procs[mid] = proc
            self.ensure_shim(mid)
            return True

    def stop(self, mid, timeout=STOP_TIMEOUT_S):
        """Ask the guest to shut down (Ctrl-Alt-Del -> init syncs, unmounts,
        resets), then kill if it lingers. Returns True if it was running."""
        pid = self.pid(mid)
        if pid is None or not _pid_alive(pid):
            return False
        try:
            c = _UDSHTTP(os.path.join(fc_dir(mid), "fc.sock"))
            c.request("PUT", "/actions", body=json.dumps({"action_type": "SendCtrlAltDel"}),
                      headers={"Content-Type": "application/json"})
            c.getresponse().read()
            c.close()
        except Exception as e:
            self.log(f"[fc] {mid}: SendCtrlAltDel failed ({e}); killing")
        t = time.time() + timeout
        while _pid_alive(pid) and time.time() < t:
            time.sleep(0.2)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            self.log(f"[fc] {mid}: killed after {timeout}s")
        return True

    # --- shim

    def ensure_shim(self, mid):
        t = self._shims.get(mid)
        if t is not None and t.is_alive():
            return
        pid = self.pid(mid)
        if pid is None:
            return
        t = threading.Thread(target=self._shim, args=(mid, pid), name=f"fc-shim-{mid}", daemon=True)
        self._shims[mid] = t
        t.start()

    def _shim(self, mid, pid):
        d = fc_dir(mid)
        uds = os.path.join(d, "v.sock")
        home = home_of(mid)
        inbox, processed = os.path.join(home, "inbox"), os.path.join(home, "inbox", "processed")
        outbox = os.path.join(home, "outbox")
        os.makedirs(os.path.join(outbox, "sent"), exist_ok=True)
        connected_once = False
        while _pid_alive(pid):
            try:
                js, jr = vsock_open(uds, "jobs")
                rs, rr = vsock_open(uds, "results")
            except Exception:
                time.sleep(0.3)
                continue
            if not connected_once:
                self.log(f"[fc] {mid}: guest agent up (pid {pid})")
                connected_once = True
            stop = threading.Event()
            t1 = threading.Thread(target=self._guard, args=(push_jobs, (js, jr, inbox, processed, stop), stop), daemon=True)
            t2 = threading.Thread(target=self._guard, args=(pull_results, (rs, rr, outbox, stop), stop), daemon=True)
            t1.start()
            t2.start()
            while t1.is_alive() and t2.is_alive() and _pid_alive(pid):
                time.sleep(0.5)
            stop.set()
            for s in (js, rs):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()
            t1.join(5)
            t2.join(5)
        proc = self._procs.pop(mid, None)
        if proc is not None:
            proc.wait()
        try:
            os.unlink(os.path.join(d, "firecracker.pid"))
        except FileNotFoundError:
            pass
        try:
            self.sync_memory_out(mid)
        except Exception as e:
            self.log(f"[fc] {mid}: memory sync failed: {e}")
        self.log(f"[fc] {mid}: exited")

    def _guard(self, fn, args, stop):
        try:
            fn(*args)
        except Exception as e:
            if not stop.is_set():
                self.log(f"[fc] {fn.__name__}: {e}")
        finally:
            stop.set()

    # --- memory

    def sync_memory_out(self, mid):
        """Refresh host home/memory from the (now idle) data disk so the
        host's memory aggregate keeps reading the same directory it does for
        containers. debugfs reads the image without mounting it."""
        if self.running(mid):
            return False
        disk = os.path.join(fc_dir(mid), "home.ext4")
        if not os.path.exists(disk):
            return False
        home = home_of(mid)
        if not os.path.isdir(os.path.join(home, "memory")):
            return False  # a service machine keeps no kannaka store to mirror
        tmp = os.path.join(home, ".memory-sync")
        subprocess.run(["rm", "-rf", tmp], check=True)
        os.makedirs(tmp)
        r = subprocess.run([DEBUGFS, "-R", f"rdump /memory {tmp}", disk],
                           capture_output=True, text=True)
        src = os.path.join(tmp, "memory")
        if r.returncode != 0 or not os.path.isdir(src):
            subprocess.run(["rm", "-rf", tmp])
            raise RuntimeError(f"debugfs rdump: {r.stderr.strip()[:200]}")
        old = os.path.join(home, ".memory-old")
        subprocess.run(["rm", "-rf", old])
        cur = os.path.join(home, "memory")
        if os.path.isdir(cur):
            os.rename(cur, old)
        os.rename(src, cur)
        subprocess.run(["rm", "-rf", old, tmp])
        return True
