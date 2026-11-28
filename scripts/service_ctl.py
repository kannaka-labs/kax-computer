#!/usr/bin/env python3
"""Operate a KAX service machine on this host (docs/SERVICE-MACHINES.md).

  service_ctl.py stop   <id>            mark it stopped; the manager shuts it down cleanly
  service_ctl.py start  <id>            clear the mark; the manager starts it
  service_ctl.py status <id>            roster, VM, service process, wallet, health
  service_ctl.py logs   <id> [--bytes N]   the tail of the service's output (at most 64 KiB)

Run as the user the manager runs as. stop and start edit the roster, which
the manager re-reads when its mtime changes: the same control file
create_machine.py writes, so nothing here needs the bus or a signing key.
status and logs ask the guest agent directly over the machine's vsock socket;
when the VM is down, logs reads the log off the data disk without mounting it.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "manager"))
import fc_backend  # noqa: E402  (flat next to this file on a host; ../manager in the repo)
import service  # noqa: E402

BASE = os.environ.get("KAX_BASE", "/srv/kax")
ROSTER_PATH = f"{BASE}/manager/roster.json"
WALLETS_PATH = f"{BASE}/manager/wallets.json"
LOG_ON_DISK = "/log/service.log"
LOG_TAIL_MAX = 64 * 1024


def load_roster():
    return json.load(open(ROSTER_PATH))


def service_entry(roster, mid):
    entry = roster.get(mid)
    if not (fc_backend.is_firecracker(entry) and service.is_service(entry)):
        raise SystemExit(f"{mid} is not a service machine in {ROSTER_PATH}")
    return entry


def set_stopped(mid, stopped):
    """Flip the roster mark. Returns True if it changed."""
    roster = load_roster()
    svc = service_entry(roster, mid)["service"]
    if bool(svc.get("stopped")) == stopped:
        return False
    if stopped:
        svc["stopped"] = True
    else:
        svc.pop("stopped", None)
    tmp = ROSTER_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(roster, f, indent=1)
    os.replace(tmp, ROSTER_PATH)
    return True


def tail_from_disk(mid, want):
    """The log's tail read from a stopped machine's data disk with debugfs:
    no mount and no root, as fc_backend reads a hibernated machine's memory."""
    disk = os.path.join(fc_backend.fc_dir(mid), "home.ext4")
    r = subprocess.run([fc_backend.DEBUGFS, "-R", f"cat {LOG_ON_DISK}", disk], capture_output=True)
    if r.returncode != 0:
        return ""
    return r.stdout[-want:].decode("utf-8", "replace")


def status(mid):
    entry = service_entry(load_roster(), mid)
    svc = entry["service"]
    running = fc_backend.FirecrackerBackend(log=lambda m: None).running(mid)
    guest = None
    if running:
        try:
            guest = (fc_backend.control(mid, {"req": "service_status"}) or {}).get("status")
        except (OSError, RuntimeError, ValueError) as e:
            guest = {"state": f"agent unreachable: {e}"}
    try:
        balance = json.load(open(WALLETS_PATH))["machines"].get(mid, 0)
    except (OSError, ValueError, KeyError):
        balance = None
    health = None
    if running and svc.get("health"):
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{svc['host_port']}{svc['health']}", timeout=2) as r:
                ok = 200 <= r.status < 400
        except (OSError, urllib.error.URLError, ValueError):
            ok = False
        health = {"ok": ok, "ms": round((time.perf_counter() - t0) * 1000)}
    tap = fc_backend.slot_tap(entry.get("slot"))
    return {
        "machine": mid,
        "wanted": "stopped" if svc.get("stopped") else "running",
        "vm_running": running,
        "service": guest,
        "health": health,
        "balance_minor": balance,
        "listen": f"127.0.0.1:{svc['host_port']}",
        "guest": f"{fc_backend.slot_ip(entry['slot'])}:{svc['port']}",
        "firewall": {"applied": service.firewall_mode(tap), "wanted": service.wanted_firewall_mode(entry)},
        "install_lock": os.path.exists(os.path.join(fc_backend.fc_dir(mid), "install.lock")),
    }


def main():
    p = argparse.ArgumentParser(description="Operate a KAX service machine on this host.")
    p.add_argument("action", choices=("stop", "start", "status", "logs"))
    p.add_argument("id", help="machine id")
    p.add_argument("--bytes", type=int, default=8192, help="how much of the log to show (at most 65536)")
    a = p.parse_args()
    if a.action in ("stop", "start"):
        changed = set_stopped(a.id, a.action == "stop")
        if a.action == "stop":
            print(f"{a.id}: marked stopped" if changed else f"{a.id}: already marked stopped")
            print("  the manager stops it within a few seconds; status shows vm_running false when it is down")
        else:
            print(f"{a.id}: marked to run" if changed else f"{a.id}: already marked to run")
            print("  the manager starts it if its wallet is positive and its firewall rules are applied; see status")
    elif a.action == "status":
        print(json.dumps(status(a.id), indent=1))
    else:
        service_entry(load_roster(), a.id)
        want = max(1, min(LOG_TAIL_MAX, a.bytes))
        try:
            reply = fc_backend.control(a.id, {"req": "service_log_tail", "bytes": want}) or {}
            text = reply.get("log", "")
        except (OSError, RuntimeError, ValueError):
            text = tail_from_disk(a.id, want)
        sys.stdout.write(text if text.endswith("\n") or not text else text + "\n")


if __name__ == "__main__":
    main()
