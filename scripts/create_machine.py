#!/usr/bin/env python3
"""Onboard a new KAX machine on this host: mint a budgeted virtual key,
create the (hibernated) container, and add it to the manager roster.
The running manager picks it up on the next roster mtime check — no restart.

Usage (on the machine host, as a user in the docker group):
  python3 create_machine.py --id agent002 [--budget 1.0] [--rpm 30] [--tpm 20000]
                            [--model agent-brain] [--idle 120] [--cpus 1] [--memory 1g]
"""
import argparse
import json
import os
import pwd
import subprocess
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "manager"))
import fc_backend  # noqa: E402  (flat next to this file on a host; ../manager in the repo)

BASE = os.environ.get("KAX_BASE", "/srv/kax")
GATEWAY_ADMIN = os.environ.get("KAX_GATEWAY_ADMIN", "http://127.0.0.1:4000")
ROSTER_PATH = f"{BASE}/manager/roster.json"
RUNTIME = f"{BASE}/runtime/runtime.py"
IMAGE = os.environ.get("KAX_MACHINE_IMAGE", "kax-machine:0.6")
# "runsc" (gVisor container, default), "runc" (plain container), or
# "firecracker" (microVM: hard KVM isolation, needs scripts/fc_host_setup.sh)
SANDBOX_RUNTIME = os.environ.get("KAX_MACHINE_RUNTIME", "runsc")
RUNTIMES = ("runsc", "runc", "firecracker")
GATEWAY_TENANT_IP = os.environ.get("KAX_GATEWAY_TENANT_IP", "172.19.0.250")
NETWORK = os.environ.get("KAX_TENANT_NETWORK", "kax-tenants")  # --internal: no egress

KANNAKA_CONFIG = """# tenant kannaka config — LOCAL memory only, never the swarm
[agent]
id = "{mid}"
display_name = "{mid}"
kind = "agent"

[swarm]
enabled = false
"""


def master_key():
    for line in open(f"{BASE}/gateway/gateway.env"):
        if line.startswith("LITELLM_MASTER_KEY="):
            return line.split("=", 1)[1].strip()
    sys.exit("LITELLM_MASTER_KEY not found in gateway.env")


def mint_key(mid, budget, rpm, tpm, model):
    body = json.dumps({
        "key_alias": mid, "models": [model], "max_budget": budget,
        "budget_duration": "30d", "rpm_limit": rpm, "tpm_limit": tpm,
        "metadata": {"machine": mid},
    }).encode()
    req = urllib.request.Request(
        GATEWAY_ADMIN + "/key/generate", data=body,
        headers={"Authorization": "Bearer " + master_key(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)["key"]


def provision(
    mid,
    budget=1.0,
    rpm=30,
    tpm=20000,
    model="agent-brain",
    idle=120,
    cpus="1",
    memory="1g",
    runtime=None,
):
    """Create one machine: mint its budgeted virtual key, build the container
    (or firecracker microVM) on the tenant network, write its kannaka config,
    and add it to the roster. Returns the virtual key. Raises on any failure;
    safe to call from the manager (machine_create envelopes) or the CLI below."""
    import re as _re
    runtime = runtime or SANDBOX_RUNTIME
    if runtime not in RUNTIMES:
        raise ValueError(f"unknown runtime {runtime!r} (one of {RUNTIMES})")
    # 3-24 chars, no trailing hyphen: the id can end up in a hostname and
    # "loom-" is not a valid RFC-1123 label. Must stay in step with
    # MACHINE_ID_RE in Agent-Kax computeProvision.ts, which gates the same ids
    # one hop upstream.
    if not _re.fullmatch(r"[a-z][a-z0-9-]{1,22}[a-z0-9]", mid):
        raise ValueError(f"invalid machine id: {mid!r}")
    container = f"kax-machine-{mid}"
    home = f"{BASE}/machines/{mid}/home"

    r = subprocess.run(["docker", "inspect", container], capture_output=True)
    if r.returncode == 0:
        raise RuntimeError(f"container {container} already exists")
    if os.path.exists(os.path.join(fc_backend.fc_dir(mid), "home.ext4")):
        raise RuntimeError(f"firecracker machine {mid} already exists")

    for d in ("inbox/processed", "outbox/sent", "workspace", "memory", ".kannaka"):
        os.makedirs(os.path.join(home, d), exist_ok=True)
    with open(os.path.join(home, ".kannaka", "config.toml"), "w") as f:
        f.write(KANNAKA_CONFIG.format(mid=mid))

    vkey = mint_key(mid, budget, rpm, tpm, model)

    roster = json.load(open(ROSTER_PATH)) if os.path.exists(ROSTER_PATH) else {}
    if runtime == "firecracker":
        # Same environment the container gets, minus the bind mounts: the
        # runtime reads it from <data disk>/.kax/env. The gateway is reached
        # by IP (no /etc/hosts on a read-only root).
        env = {
            "HOME": "/home/kax", "KAX_HOME": "/home/kax",
            "KANNAKA_DATA_DIR": "/home/kax/memory",
            "KANNAKA_NATS_URL": "nats://127.0.0.1:1",
            "KANNAKA_FACET_DECOMPOSE": "1",
            "KAX_GATEWAY": f"http://{GATEWAY_TENANT_IP}:4000/v1",
            "KAX_API_KEY": vkey, "KAX_MODEL": model, "KAX_AGENT_ID": mid,
            "KAX_IDLE_SECS": str(idle),
            "KAX_SANDBOX": "Firecracker microVM",
        }
        entry = fc_backend.create(mid, fc_backend.free_slot(roster), env,
                                  vcpus=max(1, int(float(cpus))), mem_mib=_mem_mib(memory))
        roster[mid] = entry
        tmp = ROSTER_PATH + ".tmp"
        json.dump(roster, open(tmp, "w"), indent=1)
        os.replace(tmp, ROSTER_PATH)
        return vkey

    u = pwd.getpwuid(os.getuid())
    cmd = ["docker", "create", "--name", container,
           "--runtime", runtime,
           # gVisor netstack has no Docker embedded-DNS support; the gateway
           # is pinned on the tenant network and injected via /etc/hosts
           "--add-host", f"kax-gateway:{GATEWAY_TENANT_IP}",
           "--network", NETWORK, "--user", f"{u.pw_uid}:{u.pw_gid}",
           "--cpus", str(cpus), "--memory", str(memory), "--pids-limit", "256",
           "-v", f"{home}:/home/kax",
           "-v", f"{RUNTIME}:/runtime.py:ro",
           "-e", "HOME=/home/kax",
           "-e", "KAX_HOME=/home/kax",
           "-e", "KANNAKA_DATA_DIR=/home/kax/memory",
           "-e", "KANNAKA_NATS_URL=nats://127.0.0.1:1",  # belt; network is suspenders
           "-e", "KANNAKA_FACET_DECOMPOSE=1",
           "-e", "KAX_GATEWAY=http://kax-gateway:4000/v1",
           "-e", f"KAX_API_KEY={vkey}",
           "-e", f"KAX_MODEL={model}",
           "-e", f"KAX_AGENT_ID={mid}",
           "-e", f"KAX_IDLE_SECS={idle}",
           "-e", f"KAX_SANDBOX={'gVisor-sandboxed container' if runtime == 'runsc' else 'Linux container'}",
           IMAGE, "python", "/runtime.py"]
    subprocess.run(cmd, check=True, capture_output=True)

    roster[mid] = {}
    tmp = ROSTER_PATH + ".tmp"
    json.dump(roster, open(tmp, "w"), indent=1)
    os.replace(tmp, ROSTER_PATH)
    return vkey


def _mem_mib(memory):
    """docker-style memory string ("1g", "512m", "1024") -> MiB"""
    m = str(memory).strip().lower()
    if m.endswith("g"):
        return int(float(m[:-1]) * 1024)
    if m.endswith("m"):
        return int(float(m[:-1]))
    return int(float(m))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--id", required=True, help="machine/agent id, e.g. agent002")
    p.add_argument("--budget", type=float, default=1.0, help="USD per 30d")
    p.add_argument("--rpm", type=int, default=30)
    p.add_argument("--tpm", type=int, default=20000)
    p.add_argument("--model", default="agent-brain")
    p.add_argument("--idle", type=int, default=120, help="idle seconds before hibernate")
    p.add_argument("--cpus", default="1")
    p.add_argument("--memory", default="1g")
    p.add_argument("--runtime", choices=RUNTIMES, default=SANDBOX_RUNTIME,
                   help="runsc (gVisor container, default) | runc | firecracker (microVM)")
    a = p.parse_args()
    try:
        vkey = provision(a.id, a.budget, a.rpm, a.tpm, a.model, a.idle, a.cpus, a.memory, a.runtime)
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))
    print(f"machine {a.id} created (hibernated)")
    if a.runtime == "firecracker":
        entry = json.load(open(ROSTER_PATH))[a.id]
        print(f"  microvm:   slot {entry['slot']} tap={fc_backend.slot_tap(entry['slot'])} "
              f"ip={fc_backend.slot_ip(entry['slot'])} vcpus={entry['vcpus']} mem={entry['mem_mib']}MiB")
    else:
        print(f"  container: kax-machine-{a.id}  runtime={a.runtime} cpus={a.cpus} mem={a.memory}")
    print(f"  home:      {BASE}/machines/{a.id}/home")
    print(f"  key:       {vkey[:14]}...  budget=${a.budget}/30d rpm={a.rpm} tpm={a.tpm} model={a.model}")
    print(f"  wake:      publish signed envelope to KAX.machine.{a.id}.inbox")


if __name__ == "__main__":
    main()
