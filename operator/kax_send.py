"""Sign and publish KAX machine messages.

Job:    python kax_send.py <machine> "<prompt>" [--tamper|--stale|--unsigned|--replay-id ID]
Grant:  python kax_send.py <machine> --grant <credits>
Credit: python kax_send.py <machine> --credit <minor>      (integer minor units, the KAX-signable form)

Envelope v1 (job):   {v, machine, id, ts, prompt, signer, sig}
Envelope v1 (grant): {v, type:"credit_grant", machine, id, ts, credits, signer, sig}
Envelope v1 (credit): {v, type:"machine_credit", machine, id, ts, amount_minor:int, signer, sig}
sig = Ed25519 over canonical JSON (sorted keys, compact) of the envelope minus sig.
"""
import asyncio, json, os, sys, time, uuid
import nats
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

machine = sys.argv[1]
args = sys.argv[2:]

raw = bytes.fromhex(open(os.path.expanduser("~/.kannaka/kax-operator.key")).read().strip())
priv = Ed25519PrivateKey.from_private_bytes(raw)

if "--credit" in args:
    env = {
        "v": 1, "type": "machine_credit", "machine": machine,
        "id": str(uuid.uuid4()), "ts": int(time.time()),
        "amount_minor": int(args[args.index("--credit") + 1]),
        "signer": "operator-nick",
    }
    opts = ["credit", env["amount_minor"]]
elif "--grant" in args:
    env = {
        "v": 1, "type": "credit_grant", "machine": machine,
        "id": str(uuid.uuid4()), "ts": round(time.time(), 3),
        "credits": float(args[args.index("--grant") + 1]),
        "signer": "operator-nick",
    }
    opts = ["grant", env["credits"]]
else:
    prompt, opts = args[0], args[1:]
    env = {
        "v": 1, "machine": machine,
        "id": str(uuid.uuid4()) if "--replay-id" not in opts else opts[opts.index("--replay-id") + 1],
        "ts": round(time.time(), 3) if "--stale" not in opts else round(time.time() - 3600, 3),
        "prompt": prompt,
        "signer": "operator-nick",
    }

base = json.dumps(env, sort_keys=True, separators=(",", ":")).encode()
env["sig"] = priv.sign(base).hex()
if "--tamper" in args:
    env["prompt"] = env.get("prompt", "") + " HAHA INJECTED"
if "--unsigned" in args:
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
