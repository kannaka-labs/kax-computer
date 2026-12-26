#!/usr/bin/python3
"""PID 1 of a build-runner microVM.

One job per machine: mount the job's disk on /work, run its command as an
ordinary user with a time limit, send what it prints to the console (the
host reads that), say how it ended, and reset. The reset is what ends the
firecracker process on the host. The machine has no network and holds no
secret; the root disk is read-only and shared.
"""
import base64
import ctypes
import json
import os
import select
import signal
import stat
import subprocess
import sys
import time

WORK_DEV = "/dev/vdb"
WORK = "/work"
RATTLE_DEV = "/dev/vdc"  # only on Rattle jobs: the compiler, Bazel and the proved libraries
RATTLE = "/opt/rattle"
BAZEL_ROOT = f"{WORK}/.bazel"
RATTLE_MODULE = """module(name = "project")

bazel_dep(name = "rattle")
local_path_override(
    module_name = "rattle",
    path = "/opt/rattle/src/rattle",
)
"""
MARK = "\x1eKAXRUN"
LINUX_REBOOT_CMD_RESTART = 0x01234567
MS_RDONLY, MS_NOSUID, MS_NODEV, MS_REMOUNT, MS_BIND = 1, 2, 4, 32, 4096
libc = ctypes.CDLL(None, use_errno=True)
libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p]


def mount(src, tgt, fstype, flags=0, data=""):
    os.makedirs(tgt, exist_ok=True)
    if libc.mount(src.encode(), tgt.encode(), fstype.encode(), flags, data.encode() or None) != 0:
        err = ctypes.get_errno()
        if err != 16:  # EBUSY: the kernel mounted it already
            return os.strerror(err)
    return None


def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()


def finish(code, note=""):
    out(f"\n{MARK}-EXIT {code} {note}\n")
    libc.sync()
    if note in ("done", "timeout") and os.path.isdir(STUDIO):
        send_files()
    for m in (BAZEL_ROOT, RATTLE, STUDIO):
        libc.umount2(m.encode(), 0)
    libc.umount2(WORK.encode(), 0)
    libc.sync()
    libc.reboot(LINUX_REBOOT_CMD_RESTART)
    time.sleep(30)


def kill_everything():
    """Ends whatever the job left running. PID 1 is this program."""
    for _ in range(3):
        for name in os.listdir("/proc"):
            if name.isdigit() and int(name) != 1:
                try:
                    with open(f"/proc/{name}/status") as fh:
                        uid = next((l.split()[1] for l in fh if l.startswith("Uid:")), "0")
                    if uid == "1000":
                        os.kill(int(name), signal.SIGKILL)
                except (OSError, StopIteration):
                    pass
        time.sleep(0.2)


def set_up_rattle():
    """Rattle's disk, read-only, and Bazel's output over it on the job's disk.

    The disk has opt/ (Rattle, Bazel, the default lockfile), seen at
    /opt/rattle, and bazel/, an output root in which Rattle's libraries are
    already proved. That one is seen at /work/.bazel with a writable layer
    on the job's disk, so the job reuses every proof and copies nothing. A
    Bazel module without a lockfile gets the disk's, so its dependencies
    resolve with no network; a project with a BUILD.bazel but no MODULE.bazel
    gets a module that has Rattle as @rattle."""
    ro = "/run/rattle-ro"
    problem = mount(RATTLE_DEV, ro, "squashfs", MS_RDONLY)
    if problem:
        return f"the Rattle disk could not be opened: {problem}"
    problem = mount(f"{ro}/opt", RATTLE, "", MS_BIND)
    if not problem:
        problem = mount("", RATTLE, "", MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV)
    if problem:
        return f"the Rattle folder could not be made: {problem}"
    layer = f"{WORK}/.rattle"
    for d in ("up", "wk", "tmp"):
        os.makedirs(f"{layer}/{d}", exist_ok=True)
    os.makedirs(BAZEL_ROOT, exist_ok=True)
    for d in (layer, f"{layer}/up", f"{layer}/tmp", BAZEL_ROOT):
        os.chown(d, 1000, 1000)
    opts = f"lowerdir={ro}/bazel,upperdir={layer}/up,workdir={layer}/wk"
    # metacopy: a change of mode or time copies up only the metadata, not the file
    problem = mount("overlay", BAZEL_ROOT, "overlay", MS_NOSUID | MS_NODEV, opts + ",metacopy=on")
    if problem:
        problem = mount("overlay", BAZEL_ROOT, "overlay", MS_NOSUID | MS_NODEV, opts)
    if problem:
        return f"Bazel's folder could not be made: {problem}"
    project = f"{WORK}/project"
    made = []
    if os.path.exists(f"{project}/BUILD.bazel") and not os.path.exists(f"{project}/MODULE.bazel"):
        with open(f"{project}/MODULE.bazel", "w") as fh:
            fh.write(RATTLE_MODULE)
        made.append(f"{project}/MODULE.bazel")
    for root, dirs, files in os.walk(project):
        dirs[:] = [d for d in dirs if not d.startswith((".", "bazel-"))]
        if "MODULE.bazel" in files and "MODULE.bazel.lock" not in files:
            with open(f"{RATTLE}/MODULE.bazel.lock", "rb") as src, open(f"{root}/MODULE.bazel.lock", "wb") as dst:
                dst.write(src.read())
            made.append(f"{root}/MODULE.bazel.lock")
    for name in made:
        os.chown(name, 1000, 1000)
    return None


STUDIO = "/opt/bloodshot"  # only on the film disk
OUT_MAX = 6 * 1024 * 1024


def set_up_studio():
    """Bloodshot's folder, writable: a layer on the job's own disk over the shared read-only copy."""
    layer = f"{WORK}/.studio"
    for d in ("up", "wk", "tmp", "cache"):
        os.makedirs(f"{layer}/{d}", exist_ok=True)
    for d in (layer, f"{layer}/up", f"{layer}/tmp", f"{layer}/cache"):
        os.chown(d, 1000, 1000)
    os.chmod(f"{layer}/cache", 0o700)
    problem = mount("overlay", STUDIO, "overlay", MS_NOSUID | MS_NODEV,
                    f"lowerdir={STUDIO},upperdir={layer}/up,workdir={layer}/wk")
    return problem


def send_files():
    """The finished files in out/, printed after the job is over. Links are not followed."""
    folder, left = f"{WORK}/project/out", OUT_MAX
    try:
        dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    for name in sorted(os.listdir(dfd))[:12]:
        if not all(c.isascii() and (c.isalnum() or c in "._-") for c in name):
            continue
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except OSError:
            continue
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > left:
                continue
            data = fh.read(left)
            left -= len(data)
        out(f"\n{MARK}-FILE {name} {len(data)}\n{base64.b64encode(data).decode()}\n{MARK}-FILEEND\n")


def as_builder(nproc=256):
    import resource
    resource.setrlimit(resource.RLIMIT_NPROC, (nproc, nproc))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.setgid(1000)
    os.setgroups([])
    os.setuid(1000)
    os.setsid()


def main():
    mount("proc", "/proc", "proc")
    mount("sysfs", "/sys", "sysfs")
    mount("devtmpfs", "/dev", "devtmpfs")
    mount("tmpfs", "/tmp", "tmpfs", MS_NOSUID | MS_NODEV, "size=256m,mode=1777")
    mount("tmpfs", "/run", "tmpfs", MS_NOSUID | MS_NODEV, "size=16m")
    problem = mount(WORK_DEV, WORK, "ext4", MS_NOSUID | MS_NODEV)
    if problem:
        out(f"{MARK}-BEGIN\nThe job's disk could not be opened: {problem}\n")
        finish(125, "setup")
    # The disk was made by the host's runner user; the job owns it here.
    for root, dirs, files in os.walk(WORK):
        for name in [root] + [os.path.join(root, n) for n in dirs + files]:
            try:
                os.lchown(name, 1000, 1000)
            except OSError:
                pass
    try:
        with open(f"{WORK}/job.json") as f:
            job = json.load(f)
        command, limit = str(job["command"]), max(1, min(int(job["timeout_s"]), 600))
    except Exception as e:
        out(f"{MARK}-BEGIN\nThe job could not be read: {e}\n")
        finish(125, "setup")

    film = os.path.isdir(STUDIO)
    if film:
        problem = set_up_studio()
        if problem:
            out(f"{MARK}-BEGIN\nBloodshot's folder could not be made: {problem}\n")
            finish(125, "setup")
    rattle = not film and os.path.exists(RATTLE_DEV)
    if rattle:
        problem = set_up_rattle()
        if problem:
            out(f"{MARK}-BEGIN\n{problem}\n")
            finish(125, "setup")
    env = {
        "PATH": ("/opt/rattle/bin:" if rattle else "") + "/opt/py/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": f"{WORK}/home", "USER": "builder", "LANG": "C.UTF-8", "TERM": "dumb",
        "CARGO_HOME": f"{WORK}/home/.cargo", "CARGO_NET_OFFLINE": "true", "CARGO_TERM_COLOR": "never",
        "PIP_NO_INDEX": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
        "TMPDIR": f"{WORK}/.rattle/tmp" if rattle else "/tmp", "KAX_RUNNER": "1",
        # Foundry: never fetch a compiler or anything else; use the one installed
        "FOUNDRY_OFFLINE": "true", "FOUNDRY_SOLC": "/usr/local/bin/solc", "FOUNDRY_DISABLE_NIGHTLY_WARNING": "1",
        "FOUNDRY_CACHE_PATH": f"{WORK}/home/.foundry-cache",
    }
    if film:
        own = f"{WORK}/.studio"
        env.update({"TMPDIR": f"{own}/tmp", "XDG_CACHE_HOME": f"{own}/tmp", "XDG_RUNTIME_DIR": f"{own}/tmp",
                    "BLOOD_CACHE_DIR": f"{own}/cache", "WGPU_HOME": "/opt/wgpu-29"})
    out(f"{MARK}-BEGIN\n")
    started = time.time()
    p = subprocess.Popen(["/bin/sh", "-c", command], cwd=f"{WORK}/project", env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         preexec_fn=(lambda: as_builder(2048)) if rattle or film else as_builder)
    timed_out = False
    fd = p.stdout.fileno()
    while True:
        left = limit - (time.time() - started)
        if left <= 0:
            timed_out = True
            break
        ready, _, _ = select.select([fd], [], [], min(left, 1.0))
        if ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            # Our own marker cannot be forged from inside the job's output.
            out(chunk.decode("utf-8", "replace").replace("\x1e", ""))
    if timed_out:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        kill_everything()
        finish(124, "timeout")
    code = p.wait()
    kill_everything()  # anything it left in the background
    finish(code if code >= 0 else 128 - code, "done")


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:  # PID 1 must never just die: say so and reset
        try:
            out(f"\ninit failed: {e!r}\n")
        finally:
            finish(125, "setup")
