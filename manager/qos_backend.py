"""QuantumOS runtime backend for the KAX manager.

Two QuantumOS microVMs have run on debain2 since 2026-09-06, booted through
the PVH entry, with `qos_serial.py` exposing each guest's serial console as a
Unix socket. docs/QUANTUMOS.md has said since then that they "are not KAX
machines yet". This is the backend that makes one.

WHAT IS DIFFERENT ABOUT THIS RUNTIME, because it is not a third flavour of
the same thing:

  container / firecracker   the guest runs machine/runtime.py, which reads
                            ~/inbox, thinks, and writes ~/outbox itself. The
                            manager only delivers a file and wakes the box.

  quantumos                 there is NO agent inside. The guest is a kernel
                            at a qsh prompt. It has no vsock, no virtio and
                            no filesystem the manager shares — only a serial
                            console. So the manager does the round trip
                            itself: one qsh line in, bytes to the next prompt
                            out, and it writes the result into the machine's
                            outbox so the EXISTING pump returns it to NATS.

That last point is the whole design. Rather than teach the result path a new
shape, this backend makes a QuantumOS guest look, from outbox onward, exactly
like every other machine.

LIFECYCLE is systemd, not the manager: `quantumos@<name>.service` supervises
the Firecracker process (Restart=on-failure), so start/stop here are unit
operations. A machine whose unit is stopped is hibernated in the billing
sense, the same as an exited container.

Roster entry:

    "<id>": {"runtime": "quantumos", "instance": "qos-01"}

`instance` names the systemd unit and the socket in /srv/qos; it defaults to
the machine id when absent.

SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import json
import os
import subprocess
import time

QOS_DIR = os.environ.get("KAX_QOS_DIR", "/srv/qos")

# One qsh line is capped at 400 bytes and may not contain a newline
# (docs/QUANTUMOS.md, measured on debain2). Prompts longer than this are
# refused rather than silently truncated: a half-sent command to a kernel
# prompt is worse than no command.
QSH_LINE_MAX = 400

# Round trips measured at 0.6-0.8 s on debain2. The ceiling is generous
# because a wedged console must fail, not hang the manager loop.
QSH_TIMEOUT_S = float(os.environ.get("KAX_QOS_TIMEOUT_S", "15"))


def is_quantumos(entry):
    return isinstance(entry, dict) and entry.get("runtime") == "quantumos"


def instance_of(mid, entry=None):
    """The qos instance name for a machine id (defaults to the id)."""
    if isinstance(entry, dict):
        n = entry.get("instance")
        if n:
            return str(n)
    return mid


def sock_path(name, d=None):
    return os.path.join(d or QOS_DIR, f"{name}.sock")


def pid_path(name, d=None):
    return os.path.join(d or QOS_DIR, f"{name}.pid")


def log_path(name, d=None):
    return os.path.join(d or QOS_DIR, f"{name}.log")


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


class QuantumOSBackend:
    """Lifecycle and job round trip for QuantumOS microVMs."""

    def __init__(self, log=lambda m: None, qos_dir=QOS_DIR):
        self.log = log
        self.dir = qos_dir

    # ---------------------------------------------------------- lifecycle

    def running(self, name):
        """Running == the supervisor is alive AND the console socket exists.

        Both halves matter. A live pid with no socket is a supervisor that
        has not finished binding (or has lost it), and reporting that as
        'running' would send a job at a console nothing can reach.
        """
        p = pid_path(name, self.dir)
        s = sock_path(name, self.dir)
        if not os.path.exists(p) or not os.path.exists(s):
            return False
        try:
            return _pid_alive(int(open(p).read().strip()))
        except (ValueError, OSError):
            return False

    def start(self, name):
        subprocess.run(["systemctl", "start", f"quantumos@{name}.service"],
                       capture_output=True)
        # The unit spawns Firecracker and then binds the socket; a job sent
        # into that window would find no console. Wait for the socket
        # rather than for the pid — the socket is the thing jobs need.
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.running(name):
                return True
            time.sleep(0.25)
        self.log(f"quantumos {name}: started but no console socket after 20s")
        return False

    def stop(self, name):
        subprocess.run(["systemctl", "stop", f"quantumos@{name}.service"],
                       capture_output=True)

    def started_at(self, name):
        """Boot time for billing, from the supervisor pidfile — the same
        source firecracker.pid serves for microVMs."""
        try:
            return os.path.getmtime(pid_path(name, self.dir))
        except OSError:
            return None

    # ------------------------------------------------------------ jobs

    def qsh(self, name, line, timeout=QSH_TIMEOUT_S):
        """Send one qsh line, return everything up to the next prompt.

        Delegates to scripts/qos/qos_serial.py rather than reimplementing
        the prompt regex: one definition of where a reply ends, and the
        operator's manual path and the manager's automated one exercise
        the same code.
        """
        if "\n" in line or "\r" in line:
            raise ValueError("a qsh line may not contain a newline")
        if len(line.encode()) > QSH_LINE_MAX:
            raise ValueError(f"qsh line exceeds {QSH_LINE_MAX} bytes")
        here = os.path.dirname(os.path.abspath(__file__))
        script = os.path.join(here, os.pardir, "scripts", "qos", "qos_serial.py")
        r = subprocess.run(
            ["python3", os.path.normpath(script), "--name", name,
             "--dir", self.dir, "--send", line, "--timeout", str(timeout)],
            capture_output=True, text=True, timeout=timeout + 10)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or "qsh send failed").strip()[:200])
        return r.stdout

    def run_job(self, name, job):
        """One job -> one qsh line -> one result dict.

        A job's `prompt` IS the qsh command. There is no model here and no
        pretence of one: this runtime exposes a kernel prompt, and the
        honest contract is that the caller is driving qsh directly.
        """
        prompt = (job.get("prompt") or "").strip()
        if not prompt:
            return {"ok": False, "error": "empty prompt"}
        try:
            out = self.qsh(name, prompt)
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
        return {"ok": True, "runtime": "quantumos", "instance": name,
                "command": prompt, "output": out}

    def deliver(self, mid, name, jid, job, home_dir):
        """Run the job and write the reply where the outbox pump expects it.

        This is the seam that keeps QuantumOS from needing its own result
        path: from the outbox onward a QuantumOS machine is indistinguishable
        from a container. Written via a temp file and os.replace so the pump
        can never observe a half-written reply — the same discipline the
        inbox delivery uses.
        """
        result = self.run_job(name, job)
        result["id"] = jid
        outbox = os.path.join(home_dir, "outbox")
        os.makedirs(outbox, exist_ok=True)
        tmp = os.path.join(outbox, f".{jid}.tmp")
        with open(tmp, "w") as f:
            json.dump(result, f)
        os.replace(tmp, os.path.join(outbox, f"{jid}.json"))
        return result
