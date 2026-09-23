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

# Guests reach the host's ollama through the socat relay on the tenant network
# (kax-tenants is a docker-internal network; 172.18.0.1 is unreachable from it).
ENCODER_URL = os.environ.get("KAX_ENCODER_URL", "http://172.19.0.251:11434")
ENCODER_MODEL = os.environ.get("KAX_ENCODER_MODEL", "all-minilm")
ENCODER_DIM = os.environ.get("KAX_ENCODER_DIM", "384")
# The 0xSCADA edge, when a machine's brain is "scada": pinned on the tenant
# network like the gateway (.250) and the encoder (.251). docs/RUN2-scada-desk.md.
SCADA_TENANT_IP = os.environ.get("KAX_SCADA_TENANT_IP", "172.19.0.252")

KANNAKA_CONFIG = """# tenant kannaka config — LOCAL memory only, never the swarm
[agent]
id = "{mid}"
display_name = "{mid}"
kind = "agent"

[swarm]
enabled = false

# A fresh store would otherwise default to the hash encoder: on LongMemEval that
# is hit@5 0.53 vs 0.93 with all-minilm (kannaka-bench, 2026-09-17). The fleet's
# existing stores were re-encoded the same day; new ones start here.
[encoder]
kind = "ollama"
base_url = "{encoder_url}"
model = "{encoder_model}"
dim = {encoder_dim}
"""


def kannaka_config(mid, encoder_url=None, encoder_model=None, encoder_dim=None):
    return KANNAKA_CONFIG.format(mid=mid, encoder_url=encoder_url or ENCODER_URL,
                                 encoder_model=encoder_model or ENCODER_MODEL, encoder_dim=encoder_dim or ENCODER_DIM)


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
    brain=None,
    desk=None,
    scada_url=None,
    scada_key=None,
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
    # kannaka reads <KANNAKA_DATA_DIR>/config.toml — the data dir is home/memory,
    # so a config under home/.kannaka was never read (every machine created
    # before 2026-09-17 ran on defaults). Write it where it is read.
    with open(os.path.join(home, "memory", "config.toml"), "w") as f:
        f.write(kannaka_config(mid))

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
           ]
    if brain:
        # A brain that is not a model (runtime.py KAX_BRAIN). For "scada" the
        # edge lives on the tenant network at a pinned IP, like the gateway,
        # reached by name via /etc/hosts since gVisor has no embedded DNS.
        cmd += ["-e", f"KAX_BRAIN={brain}"]
        if brain == "scada":
            cmd += ["--add-host", f"scada-edge:{SCADA_TENANT_IP}",
                    "-e", f"KAX_SCADA_URL={scada_url or 'http://scada-edge:5000'}"]
            if scada_key:
                cmd += ["-e", f"KAX_SCADA_API_KEY={scada_key}"]
    cmd += [IMAGE, "python", "/runtime.py"]
    subprocess.run(cmd, check=True, capture_output=True)

    # The roster entry is what the manager announces about this machine that
    # its env does not say: a desk is a room in the city (Agent-Kax Run 2).
    roster[mid] = {"desk": desk} if desk else {}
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
    p.add_argument("--brain", default=None, choices=("scada",),
                   help="a brain that is not a model: scada = answer from a 0xSCADA edge (no gateway calls)")
    p.add_argument("--desk", default=None,
                   help="a city room id the machine has a desk in (e.g. scada); announced in the fleet snapshot")
    p.add_argument("--scada-url", default=None, help="edge URL as seen from the tenant network (default http://scada-edge:5000)")
    p.add_argument("--scada-key-file", default=None, help="file holding a read-scoped 0xSCADA API key")
    a = p.parse_args()
    scada_key = open(a.scada_key_file).read().strip() if a.scada_key_file else None
    try:
        vkey = provision(a.id, a.budget, a.rpm, a.tpm, a.model, a.idle, a.cpus, a.memory, a.runtime,
                         brain=a.brain, desk=a.desk, scada_url=a.scada_url, scada_key=scada_key)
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
