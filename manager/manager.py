"""KAX Machine Manager v0.4 — roster of machines, signed wakes, usage ledger.

One manager process supervises every machine in roster.json:
- subscribes KAX.machine.*.inbox (one wildcard subscription)
- verifies Ed25519-signed job envelopes (see SECURITY in README)
- wakes the target container, pumps its outbox back to NATS
- meters lifecycle + jobs into the usage ledger (JSONL)

Roster (/srv/kax/manager/roster.json): {"<machine-id>": {}} — container and
home dir are by convention: kax-machine-<id>, /srv/kax/machines/<id>/home.
The file is re-read when its mtime changes, so `create_machine.py` onboarding
needs no manager restart.

Envelope v1: {v, machine, id, ts, prompt, signer, sig}
sig = Ed25519 (hex) by a key in trusted_keys.json, over canonical JSON
(sorted keys, compact separators) of the envelope minus sig.
"""
import asyncio
import glob
import json
import os
import subprocess
import time

import nats
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

BASE = os.environ.get("KAX_BASE", "/srv/kax")
ROSTER_PATH = f"{BASE}/manager/roster.json"
TRUSTED_KEYS_PATH = f"{BASE}/manager/trusted_keys.json"
LEDGER = f"{BASE}/ledger.jsonl"
NATS_URL = os.environ.get("KANNAKA_NATS_URL", "nats://swarm.ninja-portal.com:4222")
MAX_SKEW_S = 60
DEDUPE_WINDOW_S = 600

TRUSTED = {
    name: Ed25519PublicKey.from_public_bytes(bytes.fromhex(hexkey))
    for name, hexkey in json.load(open(TRUSTED_KEYS_PATH)).items()
}
seen_ids = {}  # job id -> ts


def home_of(mid):
    return f"{BASE}/machines/{mid}/home"


def container_of(mid):
    return f"kax-machine-{mid}"


class Roster:
    def __init__(self):
        self.mtime = 0
        self.machines = {}  # id -> state dict
        self.reload()

    def reload(self):
        try:
            mtime = os.path.getmtime(ROSTER_PATH)
        except OSError:
            return
        if mtime == self.mtime:
            return
        self.mtime = mtime
        data = json.load(open(ROSTER_PATH))
        for mid in data:
            if mid not in self.machines:
                self.machines[mid] = {"was_running": container_running(mid), "run_started": None}
                os.makedirs(os.path.join(home_of(mid), "outbox", "sent"), exist_ok=True)
                print(f"[manager] roster: watching {mid}", flush=True)
        for mid in list(self.machines):
            if mid not in data:
                del self.machines[mid]
                print(f"[manager] roster: dropped {mid}", flush=True)


def ledger(event, machine=None, **kw):
    row = {"ts": round(time.time(), 3), "machine": machine, "event": event}
    row.update(kw)
    with open(LEDGER, "a") as f:
        f.write(json.dumps(row) + "\n")


def verify(raw, subject_mid, roster):
    """Return (envelope, None) if authentic and addressed to a rostered machine, else (None, reason)."""
    try:
        env = json.loads(raw)
    except Exception:
        return None, "not_json"
    if not isinstance(env, dict) or env.get("v") != 1:
        return None, "bad_version"
    sig = env.get("sig")
    signer = env.get("signer")
    if not sig or signer not in TRUSTED:
        return None, "unsigned_or_unknown_signer"
    mid = env.get("machine")
    if mid != subject_mid:
        return None, "subject_machine_mismatch"
    if mid not in roster.machines:
        return None, "unknown_machine"
    ts = env.get("ts")
    if not isinstance(ts, (int, float)) or abs(time.time() - ts) > MAX_SKEW_S:
        return None, "stale_or_future_ts"
    jid = str(env.get("id", ""))
    if not jid:
        return None, "missing_id"
    now = time.time()
    for k in [k for k, v in seen_ids.items() if now - v > DEDUPE_WINDOW_S]:
        del seen_ids[k]
    if jid in seen_ids:
        return None, "replayed_id"
    base_obj = {k: v for k, v in env.items() if k != "sig"}
    base = json.dumps(base_obj, sort_keys=True, separators=(",", ":")).encode()
    try:
        TRUSTED[signer].verify(bytes.fromhex(sig), base)
    except (InvalidSignature, ValueError):
        return None, "bad_signature"
    seen_ids[jid] = now
    return env, None


def container_running(mid):
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", container_of(mid)],
                       capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "true"


def wake(mid):
    if not container_running(mid):
        subprocess.run(["docker", "start", container_of(mid)], capture_output=True)
        ledger("wake", machine=mid)
        print(f"[manager] woke {container_of(mid)}", flush=True)


async def main():
    user, pw = os.environ["NATS_USER"], os.environ["NATS_PASSWORD"]
    roster = Roster()

    async def err_cb(e):
        print("[manager] nats error:", e, flush=True)

    nc = await nats.connect(NATS_URL, user=user, password=pw, error_cb=err_cb,
                            max_reconnect_attempts=-1)
    print(f"[manager] v0.4 connected; {len(TRUSTED)} signer(s); "
          f"{len(roster.machines)} machine(s): {sorted(roster.machines)}", flush=True)

    async def on_msg(msg):
        parts = msg.subject.split(".")
        subject_mid = parts[2] if len(parts) == 4 else ""
        raw = msg.data.decode(errors="replace")
        roster.reload()
        env, reason = verify(raw, subject_mid, roster)
        if env is None:
            ledger("job_rejected", machine=subject_mid or None, reason=reason, bytes=len(raw))
            print(f"[manager] REJECTED ({subject_mid}): {reason}", flush=True)
            return
        mid = env["machine"]
        jid = str(env["id"])
        job = {"id": jid, "prompt": env.get("prompt", ""), "signer": env["signer"],
               "received": time.time()}
        inbox = os.path.join(home_of(mid), "inbox")
        os.makedirs(inbox, exist_ok=True)
        tmp = os.path.join(inbox, f".{jid}.tmp")
        json.dump(job, open(tmp, "w"))
        os.replace(tmp, os.path.join(inbox, f"{jid}.json"))
        ledger("job_in", machine=mid, id=jid, signer=env["signer"], bytes=len(raw))
        wake(mid)

    await nc.subscribe("KAX.machine.*.inbox", cb=on_msg)
    ledger("manager_start", version="0.4", machines=sorted(roster.machines))

    while True:
        roster.reload()
        for mid, st in roster.machines.items():
            outbox = os.path.join(home_of(mid), "outbox")
            sent_dir = os.path.join(outbox, "sent")
            for path in sorted(glob.glob(os.path.join(outbox, "*.json"))):
                try:
                    payload = open(path, "rb").read()
                    await nc.publish(f"KAX.machine.{mid}.outbox", payload)
                    await nc.flush()
                    os.replace(path, os.path.join(sent_dir, os.path.basename(path)))
                    d = json.loads(payload)
                    ledger("job_out", machine=mid, id=d.get("id"),
                           tokens=(d.get("usage") or {}).get("total_tokens"))
                    print(f"[manager] {mid}: published result {d.get('id')}", flush=True)
                except Exception as e:
                    print(f"[manager] {mid}: outbox pump failed for {path}: {e}", flush=True)
            running = container_running(mid)
            if running and not st["was_running"]:
                st["run_started"] = time.time()
                ledger("machine_start", machine=mid)
            elif st["was_running"] and not running:
                secs = round(time.time() - (st["run_started"] or time.time()), 1)
                ledger("machine_hibernate", machine=mid, runtime_s=secs)
                print(f"[manager] {mid} hibernated after {secs}s", flush=True)
            st["was_running"] = running
        await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
