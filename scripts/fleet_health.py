#!/usr/bin/env python3
"""Nightly fleet health round-trip: wake every machine in the fleet, one at a
time, with one tiny signed job, and record how long each hop took.

  fleet_health.py [--only id,id] [--wait 480] [--dry-run]

Why serial: the local-model machines on a host share one CPU and one ollama
with the served brain; fired together they time out (2026-09-16, three of
three). One at a time they answer in 100-400 s. Sonnet machines take ~10 s.

Learns the fleet from what the hosts already publish (KAX.machines.status,
every 60 s from each host) rather than from a roster file, so it covers
every host without knowing them. Skips machines with a zero balance — a
wake there is a rejection, not a measurement.

Signs as `fleet-health` with the key at $KAX_BASE/health/fleet-health.key;
that name must be in every host's trusted_keys.json. Appends one JSON row
per run to $KAX_BASE/health/log.jsonl and publishes the same row to
KAX.fleet.health so the district can show it. Never prints a key.
"""
import asyncio
import json
import os
import sys
import time
import uuid

import nats
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

BASE = os.environ.get("KAX_BASE", "/srv/kax")
KEY_PATH = f"{BASE}/health/fleet-health.key"
LOG_PATH = f"{BASE}/health/log.jsonl"
NATS_URL = os.environ.get("KANNAKA_NATS_URL", "nats://swarm.ninja-portal.com:4222")
SIGNER = "fleet-health"
PROMPT = ("Fleet health ping. Reply with exactly one short line: the word OK, "
          "then the model that powers you, then the host you run on.")

args = sys.argv[1:]
WAIT = int(args[args.index("--wait") + 1]) if "--wait" in args else 480
ONLY = set(args[args.index("--only") + 1].split(",")) if "--only" in args else None
DRY = "--dry-run" in args

priv = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(open(KEY_PATH).read().strip()))


def envelope(machine):
    env = {"v": 1, "machine": machine, "id": str(uuid.uuid4()), "ts": int(time.time()),
           "prompt": PROMPT, "signer": SIGNER}
    base = json.dumps(env, sort_keys=True, separators=(",", ":")).encode()
    env["sig"] = priv.sign(base).hex()
    return env


async def learn_fleet(nc, seconds=75):
    """One snapshot per host arrives within a minute; wait a little longer."""
    fleet = {}
    got = set()

    async def on_snap(msg):
        try:
            s = json.loads(msg.data.decode())
        except Exception:
            return
        host = s.get("host") or "?"
        got.add(host)
        for mid, st in (s.get("machines") or {}).items():
            if st.get("kind") == "service":
                continue  # a service machine takes no jobs; a ping would only be refused
            fleet[mid] = {"host": host, "balance_minor": st.get("balance_minor", 0),
                          "running": bool(st.get("running"))}

    sub = await nc.subscribe("KAX.machines.status", cb=on_snap)
    t0 = time.time()
    while time.time() - t0 < seconds:
        await asyncio.sleep(1)
        if len(got) >= 2 and time.time() - t0 > 20:
            break
    await sub.unsubscribe()
    return fleet


async def ping(nc, mid):
    env = envelope(mid)
    res = {"machine": mid, "id": env["id"], "wake_s": None, "reply_s": None,
           "tokens": None, "ok": False, "error": None}
    done = asyncio.Event()
    t0 = time.time()

    async def on_event(msg):
        try:
            ev = json.loads(msg.data.decode())
        except Exception:
            return
        e = ev.get("event")
        if e == "machine_start" and res["wake_s"] is None:
            res["wake_s"] = round(time.time() - t0, 1)
        elif e == "job_out" and ev.get("id") == env["id"]:
            res["tokens"] = ev.get("tokens")
        elif e == "job_rejected" and ev.get("reason") not in ("unknown_machine", "unsigned_or_unknown_signer"):
            res["error"] = "rejected:" + str(ev.get("reason"))
            done.set()

    async def on_outbox(msg):
        try:
            body = json.loads(msg.data.decode())
        except Exception:
            return
        if body.get("id") != env["id"]:
            return
        res["reply_s"] = round(time.time() - t0, 1)
        # The reply usually lands before the ledger's job_out row is mirrored,
        # and we unsubscribe on reply — so take the count from the runtime's
        # own usage block rather than waiting for the event.
        usage = body.get("usage") or {}
        if isinstance(usage, dict) and usage.get("total_tokens") is not None:
            res["tokens"] = usage.get("total_tokens")
        reply = str(body.get("reply") or "")
        res["reply"] = reply[:160]
        res["ok"] = "OK" in reply.upper() and not reply.startswith("[machine error]")
        if not res["ok"]:
            res["error"] = reply[:120]
        done.set()

    s1 = await nc.subscribe(f"KAX.machine.{mid}.events", cb=on_event)
    s2 = await nc.subscribe(f"KAX.machine.{mid}.outbox", cb=on_outbox)
    await nc.flush()
    if DRY:
        print(f"  would ping {mid}")
    else:
        await nc.publish(f"KAX.machine.{mid}.inbox", json.dumps(env).encode())
        await nc.flush()
        try:
            await asyncio.wait_for(done.wait(), WAIT)
        except asyncio.TimeoutError:
            res["error"] = f"no reply within {WAIT}s"
    await s1.unsubscribe()
    await s2.unsubscribe()
    return res


async def main():
    kv = {}
    for p in (os.path.expanduser("~/.kannaka-nats.env"),):
        if os.path.exists(p):
            kv = dict(l.strip().split("=", 1) for l in open(p) if "=" in l and not l.startswith("#"))
    user = os.environ.get("NATS_USER") or kv.get("NATS_USER")
    pw = os.environ.get("NATS_PASSWORD") or kv.get("NATS_PASSWORD")
    nc = await nats.connect(NATS_URL, user=user, password=pw)

    fleet = await learn_fleet(nc)
    order = sorted(fleet)
    if ONLY:
        order = [m for m in order if m in ONLY]
    run = {"ts": int(time.time()), "signer": SIGNER, "fleet_size": len(fleet), "results": []}
    print(f"fleet: {len(fleet)} machine(s) from {len({v['host'] for v in fleet.values()})} host(s); pinging {len(order)} serially", flush=True)
    for mid in order:
        info = fleet[mid]
        if info["balance_minor"] <= 0:
            run["results"].append({"machine": mid, "host": info["host"], "skipped": "zero balance"})
            print(f"  {mid:14s} skipped (zero balance)", flush=True)
            continue
        r = await ping(nc, mid)
        r["host"] = info["host"]
        run["results"].append(r)
        print(f"  {mid:14s} {info['host']:9s} wake={r['wake_s']} reply={r['reply_s']} tokens={r['tokens']} "
              f"{'OK' if r['ok'] else 'FAIL: ' + str(r['error'])}", flush=True)
    run["ok"] = sum(1 for r in run["results"] if r.get("ok"))
    run["failed"] = sum(1 for r in run["results"] if not r.get("ok") and "skipped" not in r)
    if not DRY:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(run) + "\n")
        await nc.publish("KAX.fleet.health", json.dumps(run).encode())
        await nc.flush()
    print(f"done: ok={run['ok']} failed={run['failed']} of {len(order)}", flush=True)
    await nc.close()

asyncio.run(main())
