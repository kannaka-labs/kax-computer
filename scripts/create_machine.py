#!/usr/bin/env python3
"""Onboard a new KAX machine on this host: mint a budgeted virtual key,
create the (hibernated) container, and add it to the manager roster.
The running manager picks it up on the next roster mtime check — no restart.

Usage (on the machine host, as a user in the docker group):
  python3 create_machine.py --id agent002 [--budget 1.0] [--rpm 30] [--tpm 20000]
                            [--model agent-brain] [--idle 120] [--cpus 1] [--memory 1g]

A service machine (docs/SERVICE-MACHINES.md) runs one long-lived command
instead of the runtime, is a Firecracker microVM only, gets no LLM key unless
--service-llm, and is created stopped:
  python3 create_machine.py --id plant7-scada --runtime firecracker --service
                            --service-cmd '["/usr/local/bin/node","app/dist/index.js"]'
                            --service-port 5000 [--service-image node22]
                            [--service-health /api/health] [--service-name NAME]
                            [--service-host-port N] [--service-env-file FILE]
                            [--service-llm] [--cpus 1] [--memory 768m] [--disk 4G]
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
import service as service_kind  # noqa: E402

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
    service=None,
    disk=None,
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

    if service is not None:
        return _provision_service(mid, home, service, runtime, budget, rpm, tpm, model, cpus, memory, disk)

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


def _provision_service(mid, home, service, runtime, budget, rpm, tpm, model, cpus, memory, disk):
    """A service machine: a microVM that runs service["cmd"] for as long as it
    is up. `service` holds cmd, port and optionally name, image, health,
    host_port, env (a dict for the service's environment) and llm. Returns
    the virtual key when llm was asked for, else None: a service that never
    calls a model holds no key to leak."""
    if runtime != "firecracker":
        # A service is reached at a fixed address behind a host port, and it
        # listens for traffic from outside its own trust: that takes the
        # stable slot IP and the KVM boundary only a microVM has.
        raise ValueError("a service machine must use --runtime firecracker")
    roster = json.load(open(ROSTER_PATH)) if os.path.exists(ROSTER_PATH) else {}
    slot = fc_backend.free_slot(roster)
    host_port = service.get("host_port") or service_kind.free_host_port(roster, slot)
    if host_port in service_kind.host_ports(roster):
        raise ValueError(f"host port {host_port} is already held by another service machine")
    block = service_kind.service_block(
        name=service.get("name") or mid, cmd=service.get("cmd"), port=service.get("port"),
        host_port=host_port, image=service.get("image"), health=service.get("health"),
        llm=service.get("llm"))
    extra = dict(service.get("env") or {})
    for k, v in extra.items():
        if k.startswith("KAX_SERVICE_") or "\n" in str(v):
            raise ValueError(f"service env {k}: reserved name or multi-line value")
    os.makedirs(os.path.join(home, "data"), exist_ok=True)
    env = dict(extra)
    env.update({"KAX_AGENT_ID": mid, "KAX_SERVICE_NAME": block["name"],
                "KAX_SERVICE_CMD": json.dumps(block["cmd"])})
    vkey = None
    if block["llm"]:
        vkey = mint_key(mid, budget, rpm, tpm, model)
        env.update({"KAX_GATEWAY": f"http://{GATEWAY_TENANT_IP}:4000/v1",
                    "KAX_API_KEY": vkey, "KAX_MODEL": model})
    entry = fc_backend.create(mid, slot, env, vcpus=max(1, int(float(cpus))), mem_mib=_mem_mib(memory),
                              home_size=disk or fc_backend.HOME_DISK_SIZE,
                              rootfs=fc_backend.service_rootfs(block["image"]))
    # Created stopped: the application is not on the disk yet, and the rules
    # that isolate its tap are applied by root (kax-fc-net) after this.
    entry["service"] = dict(block, stopped=True)
    roster[mid] = entry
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
    p.add_argument("--service", action="store_true",
                   help="a service machine: one long-lived command, firecracker only (docs/SERVICE-MACHINES.md)")
    p.add_argument("--service-cmd", default=None, help="the command, as a JSON argv array or a string (no shell)")
    p.add_argument("--service-port", type=int, default=None, help="the TCP port the service listens on in the guest")
    p.add_argument("--service-image", default=None,
                   help="a named service rootfs (fc/services/<name>.ext4); default is the shared machine rootfs")
    p.add_argument("--service-health", default=None, help="URL path for the health GET, e.g. /api/health")
    p.add_argument("--service-name", default=None, help="name shown in the fleet snapshot (default: the machine id)")
    p.add_argument("--service-host-port", type=int, default=None,
                   help="loopback port on this host (default: 18000 + slot)")
    p.add_argument("--service-env-file", default=None, help="KEY=VALUE lines for the service's environment")
    p.add_argument("--service-llm", action="store_true",
                   help="mint a virtual key and let the guest reach the gateway (default: no key, no gateway)")
    p.add_argument("--disk", default=None, help="data disk size for a firecracker machine, e.g. 4G (default 2G)")
    a = p.parse_args()
    scada_key = open(a.scada_key_file).read().strip() if a.scada_key_file else None
    svc = None
    if a.service:
        if not a.service_cmd or a.service_port is None:
            sys.exit("--service needs --service-cmd and --service-port")
        try:
            svc_env = service_kind.parse_env(open(a.service_env_file).read()) if a.service_env_file else {}
        except ValueError as e:
            sys.exit(str(e))
        svc = {"cmd": a.service_cmd, "port": a.service_port, "image": a.service_image,
               "health": a.service_health, "name": a.service_name, "host_port": a.service_host_port,
               "env": svc_env, "llm": a.service_llm}
    try:
        vkey = provision(a.id, a.budget, a.rpm, a.tpm, a.model, a.idle, a.cpus, a.memory, a.runtime,
                         brain=a.brain, desk=a.desk, scada_url=a.scada_url, scada_key=scada_key,
                         service=svc, disk=a.disk)
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))
    if svc:
        entry = json.load(open(ROSTER_PATH))[a.id]
        s = entry["service"]
        print(f"service machine {a.id} created (stopped)")
        print(f"  microvm:   slot {entry['slot']} tap={fc_backend.slot_tap(entry['slot'])} "
              f"vcpus={entry['vcpus']} mem={entry['mem_mib']}MiB image={s['image'] or 'shared rootfs'}")
        print(f"  service:   {s['name']} port {s['port']} -> 127.0.0.1:{s['host_port']} on this host")
        print(f"  key:       {vkey[:14] + '...' if vkey else 'none (no LLM key was asked for)'}")
        print("  next:      sudo systemctl restart kax-fc-net     (isolates the tap; the manager will not start it before)")
        print(f"             sudo bash scripts/service_install.sh {a.id} <app.tar.gz>")
        print(f"             python3 scripts/service_ctl.py start {a.id}")
        return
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
