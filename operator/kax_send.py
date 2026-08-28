"""Sign and publish a KAX machine job: python kax_send.py <machine> "<prompt>" [--tamper|--stale|--replay-id ID]

Envelope v1: {v, machine, id, ts, prompt, signer, sig}
sig = Ed25519 over canonical JSON (sorted keys, compact) of the envelope minus sig.
"""
import asyncio, json, os, sys, time, uuid
import nats
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

machine = sys.argv[1]
prompt = sys.argv[2]
opts = sys.argv[3:]

raw = bytes.fromhex(open(os.path.expanduser("~/.kannaka/kax-operator.key")).read().strip())
priv = Ed25519PrivateKey.from_private_bytes(raw)

env = {
    "v": 1,
    "machine": machine,
    "id": str(uuid.uuid4()) if "--replay-id" not in opts else opts[opts.index("--replay-id") + 1],
    "ts": round(time.time(), 3) if "--stale" not in opts else round(time.time() - 3600, 3),
    "prompt": prompt,
    "signer": "operator-nick",
}
base = json.dumps(env, sort_keys=True, separators=(",", ":")).encode()
env["sig"] = priv.sign(base).hex()
if "--tamper" in opts:
    env["prompt"] = prompt + " HAHA INJECTED"
if "--unsigned" in opts:
    del env["sig"]

async def main():
    kv = dict(l.split("=", 1) for l in open(os.path.expanduser("~/.kannaka-nats.env")).read().strip().splitlines())
    async def err(e): print("ERR:", e)
    nc = await nats.connect("nats://swarm.ninja-portal.com:4222",
                            user=kv["NATS_USER"], password=kv["NATS_PASSWORD"], error_cb=err)
    await nc.publish(f"KAX.machine.{machine}.inbox", json.dumps(env).encode())
    await nc.flush()
    print(f"published id={env['id']} opts={opts or 'clean'}")
    await nc.close()

asyncio.run(main())
