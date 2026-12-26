#!/usr/bin/env python3
"""The build runner: runs a builder customer's project in a fresh microVM.

One job, one Firecracker machine, started by the jailer (its own chroot,
user, PID namespace and cgroup), with no network device at all. The machine
gets two disks: the shared read-only toolchain disk, and a throwaway disk
holding the job's files. What the job prints comes back on the serial
console. When the job ends, the guest resets, the firecracker process exits
and the job's disk and chroot are deleted.

Requests arrive over HTTP on a unix socket (the tunnel to the wallet service
ends there), signed with a shared key:

  POST /run   {"files": [{"path", "content", "encoding"}], "command", "timeout_s"}
  GET  /health

  X-Runner-Time: unix seconds    X-Runner-Sig: hex HMAC-SHA256(key, time + "\n" + body)

Stdlib only. Runs as root (the jailer needs it); the VMs never do.
"""
import base64
import hashlib
import hmac
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid

BASE = os.environ.get("KAX_RUNNER_BASE", "/srv/kax/runner")
SOCKET = os.environ.get("KAX_RUNNER_SOCKET", "/run/kax-runner/http.sock")
KEY_FILE = os.environ.get("KAX_RUNNER_KEY_FILE", "/etc/kax-runner/key")
KERNEL = os.environ.get("KAX_RUNNER_KERNEL", "/srv/kax/fc/vmlinux")
ROOTFS = os.environ.get("KAX_RUNNER_ROOTFS", f"{BASE}/rootfs.ext4")
FIRECRACKER = os.environ.get("KAX_FIRECRACKER_BIN", "/usr/local/bin/firecracker")
JAILER = os.environ.get("KAX_JAILER_BIN", "/usr/local/bin/jailer")
MKFS = os.environ.get("KAX_MKFS_EXT4", "/usr/sbin/mkfs.ext4")
JAIL_UID = int(os.environ.get("KAX_RUNNER_UID", "64900"))
JAIL_GID = int(os.environ.get("KAX_RUNNER_GID", "64900"))
SLOTS = int(os.environ.get("KAX_RUNNER_SLOTS", "4"))
VCPUS = int(os.environ.get("KAX_RUNNER_VCPUS", "2"))
MEM_MIB = int(os.environ.get("KAX_RUNNER_MEM_MIB", "2048"))
WORK_SIZE = os.environ.get("KAX_RUNNER_WORK_SIZE", "1G")
# Rattle projects (a MODULE.bazel or BUILD.bazel anywhere) also get the Rattle
# disk: the compiler, Bazel and the libraries already proved, read-only.
RATTLE_DISK = os.environ.get("KAX_RUNNER_RATTLE_DISK", f"{BASE}/rattle.sqfs")
RATTLE_VCPUS = int(os.environ.get("KAX_RUNNER_RATTLE_VCPUS", "4"))
RATTLE_MEM_MIB = int(os.environ.get("KAX_RUNNER_RATTLE_MEM_MIB", "4096"))
RATTLE_WORK_SIZE = os.environ.get("KAX_RUNNER_RATTLE_WORK_SIZE", "4G")
# Film projects (a .blood file at the top in Bloodshot's namespace) start from
# a disk of their own, with Bloodshot, Blood and a software Vulkan driver. What
# they leave in out/ comes back with the answer. One film at a time: each needs
# four cores and about 1 GB of the host's disk while it runs.
FILM_DISK = os.environ.get("KAX_RUNNER_FILM_DISK", f"{BASE}/bloodshot.sqfs")
FILM_VCPUS = int(os.environ.get("KAX_RUNNER_FILM_VCPUS", "4"))
FILM_MEM_MIB = int(os.environ.get("KAX_RUNNER_FILM_MEM_MIB", "6144"))
FILM_WORK_SIZE = os.environ.get("KAX_RUNNER_FILM_WORK_SIZE", "5G")
FILM_SLOTS = int(os.environ.get("KAX_RUNNER_FILM_SLOTS", "1"))
FILM_MIN_FREE = os.environ.get("KAX_RUNNER_FILM_MIN_FREE", "3G")
MAX_RESULT_FILES = 12
MAX_RESULT_BYTES = 6 * 1024 * 1024
# What a film may hand back. Anything else in out/ stays in the machine.
RESULT_TYPES = {".mp4": "video/mp4", ".png": "image/png", ".jpg": "image/jpeg", ".wav": "audio/wav"}
MAX_TIMEOUT_S = int(os.environ.get("KAX_RUNNER_MAX_TIMEOUT_S", "300"))
MAX_OUTPUT = int(os.environ.get("KAX_RUNNER_MAX_OUTPUT", str(256 * 1024)))
MAX_BODY = 8 * 1024 * 1024
MAX_FILES = 500
CLOCK_SKEW_S = 120
MARK = "\x1eKAXRUN"

slots = threading.BoundedSemaphore(SLOTS)
film_slots = threading.BoundedSemaphore(FILM_SLOTS)
seen_sigs = {}  # signature -> time, so one signed request runs once
seen_lock = threading.Lock()


def log(msg):
    print(f"[runner] {msg}", flush=True)


# ---- the request ----------------------------------------------------------

class Refused(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def check_signature(key, ts_header, sig_header, body, now=None):
    now = time.time() if now is None else now
    try:
        ts = int(ts_header or "")
    except ValueError:
        raise Refused(401, "unsigned", "missing or bad signature")
    if abs(now - ts) > CLOCK_SKEW_S:
        raise Refused(401, "stale", "signature too old")
    want = hmac.new(key, str(ts).encode() + b"\n" + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, (sig_header or "").strip().lower()):
        raise Refused(401, "bad_signature", "missing or bad signature")
    with seen_lock:
        for s, t in list(seen_sigs.items()):
            if now - t > 2 * CLOCK_SKEW_S:
                del seen_sigs[s]
        if want in seen_sigs:
            raise Refused(409, "replayed", "this request was already run")
        seen_sigs[want] = now


SAFE_PART = re.compile(r"^[A-Za-z0-9._@+-][A-Za-z0-9._@+ -]*$")


FILM_NAMESPACE = re.compile(rb"^[ \t]*namespace[ \t]+bloodshot\.", re.M)


def is_film(files):
    return any("/" not in p and p.endswith(".blood") and FILM_NAMESPACE.search(d) for p, d in files)


def check_job(job):
    if not isinstance(job, dict):
        raise Refused(400, "bad_job", "the job must be an object")
    command = job.get("command")
    if not isinstance(command, str) or not command.strip() or len(command) > 2000:
        raise Refused(400, "bad_command", "give a command to run")
    try:
        timeout_s = int(job.get("timeout_s", 60))
    except (TypeError, ValueError):
        raise Refused(400, "bad_timeout", "timeout_s must be a number of seconds")
    timeout_s = max(5, min(timeout_s, MAX_TIMEOUT_S))
    files = job.get("files")
    if not isinstance(files, list) or not files:
        raise Refused(400, "no_files", "the project has no files")
    if len(files) > MAX_FILES:
        raise Refused(400, "too_many_files", f"at most {MAX_FILES} files")
    out = []
    for f in files:
        path = f.get("path") if isinstance(f, dict) else None
        if not isinstance(path, str) or len(path) > 300:
            raise Refused(400, "bad_path", "a file has no usable path")
        parts = path.strip("/").split("/")
        if not parts or any(p in ("", ".", "..") or not SAFE_PART.match(p) for p in parts):
            raise Refused(400, "bad_path", f"cannot use the path {path[:80]!r}")
        content = f.get("content", "")
        if not isinstance(content, str):
            raise Refused(400, "bad_file", f"{path}: content must be text")
        data = base64.b64decode(content, validate=True) if f.get("encoding") == "base64" else content.encode()
        out.append(("/".join(parts), data))
    rattle = any(p.rsplit("/", 1)[-1] in ("MODULE.bazel", "BUILD.bazel") for p, _ in out) and os.path.exists(RATTLE_DISK)
    film = not rattle and is_film(out) and os.path.exists(FILM_DISK)
    return {"command": command, "timeout_s": timeout_s, "files": out, "rattle": rattle, "film": film}


# ---- the machine ----------------------------------------------------------

def make_work_disk(job, disk_path, size):
    stage = tempfile.mkdtemp(prefix="stage-", dir=BASE)
    try:
        project = os.path.join(stage, "project")
        os.makedirs(project)
        os.makedirs(os.path.join(stage, "home"))
        for path, data in job["files"]:
            target = os.path.join(project, path)
            # every part was checked above; this only guards against mistakes in that check
            if not os.path.realpath(target).startswith(os.path.realpath(project) + os.sep):
                raise Refused(400, "bad_path", path)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(data)
        with open(os.path.join(stage, "job.json"), "w") as fh:
            json.dump({"command": job["command"], "timeout_s": job["timeout_s"]}, fh)
        with open(disk_path, "wb") as fh:
            fh.truncate(size)
        subprocess.run([MKFS, "-q", "-F", "-L", "kaxwork", "-d", stage, disk_path], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def parse_size(s):
    units = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
    return int(s[:-1]) * units[s[-1]] if s[-1] in units else int(s)


def machine_size(rattle=False, film=False):
    """The machine's cores, memory in MiB and work disk in bytes."""
    if rattle:
        return RATTLE_VCPUS, RATTLE_MEM_MIB, parse_size(RATTLE_WORK_SIZE)
    if film:
        return FILM_VCPUS, FILM_MEM_MIB, parse_size(FILM_WORK_SIZE)
    return VCPUS, MEM_MIB, parse_size(WORK_SIZE)


def machine_config(rattle=False, film=False):
    vcpus, mem_mib, _ = machine_size(rattle, film)
    drives = [
        {"drive_id": "root", "path_on_host": "/rootfs.ext4", "is_root_device": True, "is_read_only": True},
        {"drive_id": "work", "path_on_host": "/work.ext4", "is_root_device": False, "is_read_only": False},
    ]
    if rattle:  # the guest sees it as /dev/vdc
        drives.append({"drive_id": "rattle", "path_on_host": "/rattle.sqfs", "is_root_device": False, "is_read_only": True})
    return {
        "boot-source": {
            "kernel_image_path": "/vmlinux",
            "boot_args": "console=ttyS0 reboot=k panic=1 pci=off quiet loglevel=0 random.trust_cpu=on init=/sbin/init",
        },
        "drives": drives,
        "machine-config": {"vcpu_count": vcpus, "mem_size_mib": mem_mib, "smt": False},
        # No network device: the job cannot reach anything.
    }


def read_console(text):
    """Splits what the guest printed into the job's output and its exit."""
    begin = text.find(MARK + "-BEGIN\n")
    body = text[begin + len(MARK) + 7:] if begin >= 0 else ""
    m = re.search(re.escape(MARK) + r"-EXIT (-?\d+) (\w+)", body)
    if not m:
        return body, None, "crashed"
    out = body[: m.start()]
    if out.endswith("\n"):
        out = out[:-1]
    return out, int(m.group(1)), m.group(2)


def read_results(text):
    """The files a film left, printed by the guest after the job's exit.

    The job cannot print the mark, so nothing before the exit counts. Names,
    kinds and sizes are checked again here: the guest is not trusted."""
    end = re.search(re.escape(MARK) + r"-EXIT -?\d+ \w+\n", text)
    if not end:
        return []
    found, left = [], MAX_RESULT_BYTES
    block = re.escape(MARK) + r"-FILE ([A-Za-z0-9][A-Za-z0-9._-]{0,99}) (\d{1,8})\n([A-Za-z0-9+/=]*)\n" + re.escape(MARK) + r"-FILEEND"
    for m in re.finditer(block, text[end.end():]):
        name, size = m.group(1), int(m.group(2))
        kind = RESULT_TYPES.get(os.path.splitext(name)[1].lower())
        if not kind or not size or size > left or len(found) >= MAX_RESULT_FILES or any(f["name"] == name for f in found):
            continue
        try:
            if len(base64.b64decode(m.group(3), validate=True)) != size:
                continue
        except ValueError:
            continue
        left -= size
        found.append({"name": name, "type": kind, "size": size, "content": m.group(3)})
    return found


def run_job(job):
    jid = uuid.uuid4().hex[:16]
    jail_base = os.path.join(BASE, "jail")
    chroot = os.path.join(jail_base, "firecracker", jid, "root")
    os.makedirs(chroot, mode=0o700)
    started = time.time()
    proc = None
    try:
        rattle = job.get("rattle", False)
        film = job.get("film", False)
        vcpus, mem_mib, work_size = machine_size(rattle, film)
        # A film's files come after its output, as base64.
        console_max = MAX_OUTPUT + 4096 + (MAX_RESULT_BYTES * 3 // 2 if film else 0)
        make_work_disk(job, os.path.join(chroot, "work.ext4"), work_size)
        os.link(KERNEL, os.path.join(chroot, "vmlinux")) if same_fs(KERNEL, chroot) else shutil.copy(KERNEL, os.path.join(chroot, "vmlinux"))
        os.link(FILM_DISK if film else ROOTFS, os.path.join(chroot, "rootfs.ext4"))
        if rattle:
            os.link(RATTLE_DISK, os.path.join(chroot, "rattle.sqfs"))
        with open(os.path.join(chroot, "config.json"), "w") as fh:
            json.dump(machine_config(rattle, film), fh)
        for n in ("work.ext4", "config.json"):
            os.chown(os.path.join(chroot, n), JAIL_UID, JAIL_GID)
        cmd = [JAILER, "--id", jid, "--exec-file", FIRECRACKER, "--uid", str(JAIL_UID), "--gid", str(JAIL_GID),
               "--chroot-base-dir", jail_base, "--new-pid-ns", "--cgroup-version", "2",
               "--cgroup", f"cpu.max={vcpus * 100000} 100000",
               "--cgroup", f"memory.max={(mem_mib + 256) * 1024 * 1024}",
               "--cgroup", "pids.max=64",
               "--resource-limit", f"fsize={work_size + (100 << 20)}", "--resource-limit", "no-file=256",
               "--", "--config-file", "/config.json", "--no-api", "--level", "Error"]
        # The jailer forks into a new PID namespace and its first process
        # exits at once; the machine has ended when its console (our pipe)
        # closes, which happens when the firecracker process exits.
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        cut = False
        deadline = started + job["timeout_s"] + 45  # boot, plus the guest's own clean end
        buf = bytearray()

        def pump():
            nonlocal cut
            for chunk in iter(lambda: proc.stdout.read1(65536), b""):
                if len(buf) < console_max:
                    buf.extend(chunk)
                else:
                    cut = True
        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        while reader.is_alive() and time.time() < deadline:
            reader.join(0.2)
        killed = reader.is_alive()
        if killed:
            kill_machine(chroot, jid)
            reader.join(5)
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
        text = bytes(buf).decode("utf-8", "replace").replace("\r\n", "\n")
        output, code, ended = read_console(text)
        if killed:
            ended = "timeout" if ended == "crashed" else ended
            code = 124 if code is None else code
        if len(output) > MAX_OUTPUT or cut:
            output = output[:MAX_OUTPUT] + "\n[output cut: too long]"
        result = {"job_id": jid, "exit_code": code, "ended": ended, "output": output,
                  "duration_ms": int((time.time() - started) * 1000)}
        if film:
            result["files"] = read_results(text)
        return result
    finally:
        if proc and proc.poll() is None:
            proc.kill()
        kill_machine(chroot, jid)
        shutil.rmtree(os.path.join(jail_base, "firecracker", jid), ignore_errors=True)
        cg = f"/sys/fs/cgroup/firecracker/{jid}"
        if os.path.isdir(cg):
            try:
                os.rmdir(cg)
            except OSError:
                pass


def kill_machine(chroot, jid):
    """Ends the job's firecracker process, if it is still alive."""
    try:
        with open(os.path.join(chroot, "firecracker.pid")) as fh:
            pid = int(fh.read().strip())
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            cmdline = fh.read()
    except (OSError, ValueError):
        return
    # the pid must still be this job's machine, not a reused number
    if b"firecracker" in cmdline and jid.encode() in cmdline:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass
        for _ in range(50):
            if not os.path.exists(f"/proc/{pid}"):
                break
            time.sleep(0.1)


def same_fs(a, b):
    return os.stat(a).st_dev == os.stat(b).st_dev


# ---- the server -----------------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "kax-runner/1"

    def log_message(self, fmt, *args):
        pass

    def reply(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            free = slots._value  # noqa: SLF001 - the count of idle slots
            return self.reply(200, {"ok": True, "slots": SLOTS, "free": free})
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/run":
            return self.reply(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                raise Refused(413, "too_large", "the project is too large to run")
            body = self.rfile.read(n)
            check_signature(self.server.key, self.headers.get("X-Runner-Time"), self.headers.get("X-Runner-Sig"), body)
            job = check_job(json.loads(body))
        except Refused as e:
            return self.reply(e.status, {"error": e.code, "message": e.message})
        except (ValueError, json.JSONDecodeError):
            return self.reply(400, {"error": "bad_json", "message": "the request is not valid JSON"})
        if not slots.acquire(blocking=False):
            return self.reply(429, {"error": "busy", "message": "Every runner is busy. Try again in a minute."})
        film = False
        try:
            if job["film"]:
                film = film_slots.acquire(blocking=False)
                if not film:
                    raise Refused(429, "busy", "Another film is being made. Try again in a few minutes.")
                if shutil.disk_usage(BASE).free < parse_size(FILM_MIN_FREE):
                    raise Refused(429, "busy", "The build machines are short of disk for a film. Try again in a few minutes.")
            result = run_job(job)
            log(f"job {result['job_id']}: {result['ended']} exit={result['exit_code']} {result['duration_ms']}ms files={len(job['files'])}")
            self.reply(200, result)
        except Refused as e:
            self.reply(e.status, {"error": e.code, "message": e.message})
        except Exception as e:  # noqa: BLE001
            log(f"job failed to start: {e!r}")
            self.reply(500, {"error": "runner_error", "message": "The runner could not start the job."})
        finally:
            if film:
                film_slots.release()
            slots.release()


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        sock, _ = super().get_request()
        return sock, ("unix", 0)


def main():
    with open(KEY_FILE, "rb") as fh:
        key = fh.read().strip()
    if len(key) < 32:
        sys.exit("runner key too short")
    os.makedirs(os.path.join(BASE, "jail"), exist_ok=True)
    # leftovers from a run that was cut off
    shutil.rmtree(os.path.join(BASE, "jail", "firecracker"), ignore_errors=True)
    for d in os.listdir(BASE):
        if d.startswith("stage-"):
            shutil.rmtree(os.path.join(BASE, d), ignore_errors=True)
    os.makedirs(os.path.dirname(SOCKET), exist_ok=True)
    if os.path.exists(SOCKET):
        os.unlink(SOCKET)
    srv = UnixServer(SOCKET, Handler)
    srv.key = key
    os.chmod(SOCKET, 0o660)
    gid = int(os.environ.get("KAX_RUNNER_SOCKET_GID", "0"))
    if gid:
        # the tunnel's user reaches the socket through this group; systemd
        # makes the directory afresh, owned by root, on every start
        os.chown(os.path.dirname(SOCKET), 0, gid)
        os.chmod(os.path.dirname(SOCKET), 0o750)
        os.chown(SOCKET, 0, gid)
    log(f"listening on {SOCKET}: {SLOTS} slots of {VCPUS} vCPU / {MEM_MIB} MiB, no network")
    srv.serve_forever()


if __name__ == "__main__":
    main()
