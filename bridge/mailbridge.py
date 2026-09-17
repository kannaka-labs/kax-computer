"""KAX Mail Bridge (v0.16) — email a machine, and it writes back.

The mail host's membrane (kannaka-memory tools/mail, ADR-0062) publishes
every message that lands in <machine>@ninja-portal.com as one JetStream
event on KANNAKA.mail.<machine>.inbound (stream KANNAKA_MAIL_V2). This
bridge, one per host, runs a durable pull consumer per rostered machine that
has a mailbox credential (/srv/kax/mail/<machine>.env), turns each message
into a SIGNED job (signer mail-bridge-<host>, so the ledger says the mail
door was used) exactly as the Nostr bridge does for owner DMs, and — when the
reply comes out of the machine's outbox — sends it back to the sender BY
EMAIL from the machine's own address, threaded onto the original.

What it will not do (mail_core.py decides, before any wake is paid): wake a
machine for a bounce or a robot; auto-reply to our own fleet's addresses
(two auto-repliers would ping-pong forever); answer more than one message per
sender per minute per machine.

A JetStream message is acked only after the job is on the bus; a message
the bridge declines is acked at once (it is delivered mail, not lost mail —
the mailbox keeps it). Outbound delivery beyond ninja-portal.com depends on
the relay provider; until then Stalwart queues and eventually bounces, which
the bridge logs and the membrane sees as a bounce and drops.
"""
import asyncio
import json
import os
import smtplib
import ssl
import sys
import time
import uuid

import nats
from nats.js.api import ConsumerConfig, DeliverPolicy, AckPolicy
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mail_core as mc  # noqa: E402

BASE = os.environ.get("KAX_BASE", "/srv/kax")
MAIL_DIR = f"{BASE}/mail"
KEY_PATH = os.environ.get("KAX_MAIL_BRIDGE_KEY", f"{BASE}/bridge/mail-bridge-ed25519.key")
ROSTER_PATH = f"{BASE}/manager/roster.json"
NATS_URL = os.environ.get("KANNAKA_NATS_URL", "nats://swarm.ninja-portal.com:4222")
HOST = os.environ.get("KAX_HOST") or __import__("socket").gethostname().split(".")[0].replace("nick-", "").replace("debain1", "skywave")
SIGNER = os.environ.get("KAX_MAIL_BRIDGE_SIGNER", f"mail-bridge-{HOST}")
STREAM = os.environ.get("MAIL_STREAM", "KANNAKA_MAIL_V2")
SENDER_MIN_GAP_S = float(os.environ.get("KAX_MAIL_SENDER_GAP_S", "60"))
PENDING_TTL_S = 30 * 60


def log(*a):
    print("[mailbridge]", *a, flush=True)


def load_env(path):
    out = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'\"")
    return out


def mailboxes():
    """machine id -> env dict, for rostered machines that have a credential."""
    try:
        roster = set(json.load(open(ROSTER_PATH)).keys())
    except Exception:
        roster = set()
    out = {}
    if not os.path.isdir(MAIL_DIR):
        return out
    for name in sorted(os.listdir(MAIL_DIR)):
        if not name.endswith(".env"):
            continue
        mid = name[:-4]
        if roster and mid not in roster:
            continue
        env = load_env(os.path.join(MAIL_DIR, name))
        if env.get("KANNAKA_MAIL_USER") and env.get("KANNAKA_MAIL_PASS"):
            out[mid] = env
    return out


def signed_job(ed_priv, machine, prompt):
    env = {"v": 1, "machine": machine, "id": str(uuid.uuid4()),
           "ts": round(time.time(), 3), "prompt": prompt, "signer": SIGNER}
    base = json.dumps(env, sort_keys=True, separators=(",", ":")).encode()
    env["sig"] = ed_priv.sign(base).hex()
    return env


def send_reply(env, msg):
    host = env.get("KANNAKA_MAIL_HOST", "mail.ninja-portal.com")
    port = int(env.get("KANNAKA_MAIL_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as s:
        s.login(env["KANNAKA_MAIL_USER"], env["KANNAKA_MAIL_PASS"])
        s.send_message(msg)


async def main():
    ed_priv = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(open(KEY_PATH).read().strip()))
    user, pw = os.environ["NATS_USER"], os.environ["NATS_PASSWORD"]
    nc = await nats.connect(NATS_URL, user=user, password=pw, name=f"kax-mail-bridge-{HOST}",
                            max_reconnect_attempts=-1)
    js = nc.jetstream()
    boxes = mailboxes()
    log(f"host {HOST}; signer {SIGNER}; mailboxes: {sorted(boxes)}")

    pending = {}          # job id -> (machine id, payload, at)
    last_from = {}        # (machine, sender) -> ts

    async def on_reply(msg):
        d = json.loads(msg.data.decode())
        jid = str(d.get("id"))
        route = pending.pop(jid, None)
        if not route:
            return
        mid, payload, _ = route
        reply = d.get("reply") or ""
        if not reply.strip() or reply.startswith("[machine error]"):
            log(f"{mid}: no usable reply for job {jid[:8]}; nothing sent")
            return
        env = boxes.get(mid) or mailboxes().get(mid)
        if not env:
            return
        m = mc.reply_message(payload, reply, env["KANNAKA_MAIL_USER"], mid)
        try:
            await asyncio.to_thread(send_reply, env, m)
            log(f"{mid}: replied by mail to {m['To']} ({m['Subject'][:50]!r})")
        except Exception as e:
            log(f"{mid}: reply mail FAILED to {m['To']}: {type(e).__name__}: {str(e)[:120]}")

    await nc.subscribe("KAX.machine.*.outbox", cb=on_reply)

    async def consume(mid, env):
        subject = f"KANNAKA.mail.{mid}.inbound"
        durable = f"mail-{mid}"
        cfg = ConsumerConfig(durable_name=durable, filter_subject=subject,
                             deliver_policy=DeliverPolicy.ALL, ack_policy=AckPolicy.EXPLICIT,
                             ack_wait=120, max_deliver=5)
        try:
            sub = await js.pull_subscribe(subject, durable=durable, stream=STREAM, config=cfg)
        except Exception as e:
            log(f"{mid}: consumer failed: {type(e).__name__}: {str(e)[:160]}")
            return
        log(f"{mid}: consuming {subject} as {durable}")
        while True:
            try:
                msgs = await sub.fetch(5, timeout=20)
            except nats.errors.TimeoutError:
                continue
            except Exception as e:
                log(f"{mid}: fetch failed: {type(e).__name__}: {str(e)[:120]}")
                await asyncio.sleep(5)
                continue
            for m in msgs:
                try:
                    payload = json.loads(m.data.decode())
                except Exception:
                    await m.ack()
                    continue
                sender = ((payload.get("from") or {}).get("address") or "").lower()
                if not mc.should_deliver(payload):
                    log(f"{mid}: dropped robot/bounce from {sender or '?'}")
                    await m.ack()
                    continue
                now = time.time()
                if now - last_from.get((mid, sender), 0) < SENDER_MIN_GAP_S:
                    log(f"{mid}: {sender} wrote again within {SENDER_MIN_GAP_S:.0f}s; delivered later")
                    await m.nak(delay=SENDER_MIN_GAP_S)
                    continue
                last_from[(mid, sender)] = now
                for k in [k for k, (_, _, at) in pending.items() if now - at > PENDING_TTL_S]:
                    pending.pop(k, None)
                job = signed_job(ed_priv, mid, mc.job_prompt(payload, env["KANNAKA_MAIL_USER"]))
                answer, why = mc.should_answer(payload)
                if answer:
                    pending[job["id"]] = (mid, payload, now)
                await nc.publish(f"KAX.machine.{mid}.inbox", json.dumps(job).encode())
                await nc.flush()
                await m.ack()
                log(f"{mid}: mail from {sender} (auth={payload.get('from_authenticated')}) -> job {job['id'][:8]}"
                    + ("" if answer else f"; no auto-reply ({why})"))

    tasks = [asyncio.create_task(consume(mid, env)) for mid, env in boxes.items()]
    if not tasks:
        log("no mailboxes; idle")
        while True:
            await asyncio.sleep(60)
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
