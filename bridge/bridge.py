"""KAX Nostr bridge v0.7 — owner DMs a machine over Nostr; the bridge wakes it.

Flow:
  owner (npub) --NIP-04 DM--> machine's nostr pubkey  [on public relays]
        │  bridge verifies event sig + owner match + freshness + dedupe
        ▼
  bridge signs a KAX wake envelope (Ed25519, signer "bridge-nostr")
        │  publishes KAX.machine.<id>.inbox on the swarm bus
        ▼  machine wakes, thinks, replies on .outbox
  bridge DMs the reply back to the owner (NIP-04)

Keys held HOST-SIDE only (never inside a tenant container). Bindings in
bindings.json: {"<machine-id>": {"machine_priv": hex, "owner_pub": hex}}.

NIP-59 trap ([[dm-bridge-replay-nip59-trap]]): the relay cursor is wall-clock
`since`, never an event's created_at; every event id is also deduped so a
relay replay can't double-wake. Replies are throttled (nos.lol rejects bursts).
"""
import asyncio
import json
import os
import time
import uuid

import nats
import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import nostr_lib as nl

BASE = os.environ.get("KAX_BASE", "/srv/kax")
BRIDGE_DIR = f"{BASE}/bridge"
BINDINGS_PATH = f"{BRIDGE_DIR}/bindings.json"
ED25519_KEY_PATH = f"{BRIDGE_DIR}/bridge-ed25519.key"
RELAYS = [u.strip() for u in os.environ.get(
    "KAX_NOSTR_RELAYS", "wss://relay.damus.io,wss://nos.lol,wss://relay.primal.net").split(",") if u.strip()]
NATS_URL = os.environ.get("KANNAKA_NATS_URL", "nats://swarm.ninja-portal.com:4222")
# The signer name this bridge puts in the wake envelopes it signs. Each host
# runs its own bridge with its own Ed25519 key, so each needs its own entry in
# that host's trusted_keys.json — a second bridge signing as "bridge-nostr"
# with a different key would fail bad_signature on every wake.
SIGNER = os.environ.get("KAX_BRIDGE_SIGNER", "bridge-nostr")
DM_MAX_SKEW_S = 300           # accept DMs within 5 min of now
REPLY_MIN_INTERVAL_S = 2.0    # throttle outbound DMs per relay


def log(*a):
    print("[bridge]", *a, flush=True)


class Bindings:
    def __init__(self):
        self.mtime = 0
        self.by_machine = {}
        self.by_owner_pub = {}     # owner_pub -> machine-id
        self.machine_pub = {}      # machine-id -> machine nostr pubkey
        self.reload()

    def reload(self):
        try:
            mtime = os.path.getmtime(BINDINGS_PATH)
        except OSError:
            return
        if mtime == self.mtime:
            return
        self.mtime = mtime
        data = json.load(open(BINDINGS_PATH))
        self.by_machine = data
        self.by_owner_pub = {v["owner_pub"]: mid for mid, v in data.items()}
        self.machine_pub = {mid: nl.pubkey_of(v["machine_priv"]) for mid, v in data.items()}
        log("bindings:", {mid: self.machine_pub[mid] for mid in data})

    def all_machine_pubs(self):
        return list(self.machine_pub.values())


def identity_payload(machine, pubkey, relays=None):
    """What `.identity` says: the machine's public key AND how to reach it.

    The key alone was not an address. An owner who had only the key sent a
    NIP-59 gift wrap to relay.ninja-portal.com, which refused it (that relay
    takes sealed mail only for the constellation's own keys, correctly), and
    the path was reported as broken end to end (Agent-Kax#664). The bridge
    reads neither that envelope nor (by default) that relay: it watches the relays below, for kind-4 NIP-04 DMs,
    from the bound owner only. So the announcement names the envelope and the
    relays, taken from the same RELAYS list the readers subscribe to, so the
    two cannot disagree."""
    return {
        "machine": machine,
        "nostr_pubkey": pubkey,
        "dm": {"kind": 4, "encryption": "nip04",
               "relays": list(RELAYS if relays is None else relays),
               "accepts": "bound_owner_only"},
    }


def ed_sign_wake(ed_priv, machine, prompt):
    env = {"v": 1, "machine": machine, "id": str(uuid.uuid4()),
           "ts": round(time.time(), 3), "prompt": prompt, "signer": SIGNER}
    base = json.dumps(env, sort_keys=True, separators=(",", ":")).encode()
    env["sig"] = ed_priv.sign(base).hex()
    return env


async def relay_reader(url, bindings, on_dm):
    """Subscribe to kind-4 DMs addressed to any bound machine pubkey.

    Re-issues the REQ whenever the set of watched pubkeys changes (a new
    binding lands), so `bind_owner.py` needs no bridge restart. The relay-side
    filter is the thing that must track bindings — reloading them only in the
    handler isn't enough, since the relay won't forward events we didn't ask for.
    """
    while True:
        try:
            async with websockets.connect(url, open_timeout=15, ping_interval=30) as ws:
                watched = None
                async def resubscribe():
                    nonlocal watched
                    pubs = bindings.all_machine_pubs()
                    watched = set(pubs)
                    if pubs:
                        since = int(time.time()) - 60
                        await ws.send(json.dumps(
                            ["REQ", "kax", {"kinds": [4], "#p": pubs, "since": since}]))
                    log(f"{url} watching {len(pubs)} pubkey(s)")
                await resubscribe()
                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5)
                    except asyncio.TimeoutError:
                        bindings.reload()
                        if set(bindings.all_machine_pubs()) != watched:
                            await resubscribe()
                        continue
                    msg = json.loads(raw)
                    if msg[0] == "EVENT" and len(msg) >= 3:
                        await on_dm(msg[2], url)
        except Exception as e:
            log(f"relay {url} error: {e}; reconnecting in 10s")
            await asyncio.sleep(10)


async def main():
    os.makedirs(BRIDGE_DIR, exist_ok=True)
    ed_priv = Ed25519PrivateKey.from_private_bytes(
        bytes.fromhex(open(ED25519_KEY_PATH).read().strip()))
    bindings = Bindings()

    user, pw = os.environ["NATS_USER"], os.environ["NATS_PASSWORD"]

    async def err_cb(e):
        log("nats error:", e)

    nc = await nats.connect(NATS_URL, user=user, password=pw, error_cb=err_cb,
                            max_reconnect_attempts=-1)
    log(f"connected NATS; Ed25519 signer '{SIGNER}'")

    seen_events = {}            # event id -> ts (replay dedupe)
    pending = {}               # wake job id -> (owner_pub, machine_priv, relay_url)
    relay_last_send = {}       # relay url -> ts (throttle)

    async def send_dm(relay_url, machine_priv, owner_pub, text):
        # throttle per relay (nos.lol rejects bursts)
        wait = REPLY_MIN_INTERVAL_S - (time.time() - relay_last_send.get(relay_url, 0))
        if wait > 0:
            await asyncio.sleep(wait)
        relay_last_send[relay_url] = time.time()
        ev = nl.dm_event(machine_priv, owner_pub, text)
        # fresh connection per reply — avoids stale sockets and websockets
        # version differences in connection-state introspection
        for target in (relay_url, "wss://relay.primal.net", "wss://relay.damus.io"):
            try:
                async with websockets.connect(target, open_timeout=15) as ws:
                    await ws.send(json.dumps(["EVENT", ev]))
                    await asyncio.sleep(0.5)   # let the relay ingest before close
                log(f"DM reply sent via {target}")
                return
            except Exception as e:
                log(f"DM send failed via {target}: {e}")
        log("DM reply FAILED on all relays")

    async def on_reply(msg):
        d = json.loads(msg.data.decode())
        jid = str(d.get("id"))
        route = pending.pop(jid, None)
        if not route:
            return
        owner_pub, machine_priv, relay_url = route
        await send_dm(relay_url, machine_priv, owner_pub, d.get("reply", ""))

    await nc.subscribe("KAX.machine.*.outbox", cb=on_reply)

    async def on_dm(ev, relay_url):
        bindings.reload()
        if not nl.verify_event(ev):
            log("rejected DM: bad event signature")
            return
        eid = ev["id"]
        now = time.time()
        for k in [k for k, v in seen_events.items() if now - v > 3600]:
            del seen_events[k]
        if eid in seen_events:
            return                      # replay
        seen_events[eid] = now
        if abs(now - ev["created_at"]) > DM_MAX_SKEW_S:
            log("rejected DM: stale created_at")
            return
        owner_pub = ev["pubkey"]
        mid = bindings.by_owner_pub.get(owner_pub)
        if not mid:
            log(f"rejected DM: sender {owner_pub[:12]} is not a bound owner")
            return
        machine_priv = bindings.by_machine[mid]["machine_priv"]
        try:
            plaintext = nl.nip04_decrypt(machine_priv, owner_pub, ev["content"])
        except Exception as e:
            log(f"DM decrypt failed: {e}")
            return
        env = ed_sign_wake(ed_priv, mid, plaintext)
        pending[env["id"]] = (owner_pub, machine_priv, relay_url)
        await nc.publish(f"KAX.machine.{mid}.inbox", json.dumps(env).encode())
        await nc.flush()
        log(f"owner {owner_pub[:12]} -> {mid}: wake published (job {env['id'][:8]})")

    async def announce_identities():
        """Tell the constellation each machine's Nostr pubkey — the public
        address an owner DMs. Re-announced on binding change, and unconditionally
        every 60s so a Compute District consumer that reconnected still learns
        the pubkey within a minute (these are plain subjects, not retained — a
        late joiner would otherwise miss the change-only announcement). The
        pubkey is public by construction; the private key never leaves this
        host."""
        last = {}
        tick = 0
        while True:
            try:
                bindings.reload()
                # Every tick, every binding. The docstring above promised a
                # late joiner the pubkey within a minute; the code re-sent
                # unchanged bindings only every five, and two listeners on
                # 2026-09-16 each sat in that gap and concluded nothing was
                # published. Three small messages a minute is the right price.
                force = True
                sent = 0
                for mid, pub in bindings.machine_pub.items():
                    if force or last.get(mid) != pub:
                        await nc.publish(
                            f"KAX.machine.{mid}.identity",
                            json.dumps(identity_payload(mid, pub)).encode())
                        last[mid] = pub
                        sent += 1
                await nc.flush()
                if sent:
                    log(f"announced {sent} machine identit{'y' if sent == 1 else 'ies'}")
            except Exception as e:
                log(f"identity announce failed: {e!r}")
            tick += 1
            await asyncio.sleep(60)

    readers = [asyncio.create_task(relay_reader(u, bindings, on_dm)) for u in RELAYS]
    readers.append(asyncio.create_task(announce_identities()))
    await asyncio.gather(*readers)


if __name__ == "__main__":
    asyncio.run(main())
