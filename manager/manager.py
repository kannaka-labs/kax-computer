"""KAX Machine Manager v0.11 — roster, signed wakes, usage ledger, credit wallets.

One manager process supervises every machine in roster.json:
- subscribes KAX.machine.*.inbox (one wildcard subscription)
- verifies Ed25519-signed job envelopes (see SECURITY in README)
- wakes the target container or microVM, pumps its outbox back to NATS
- meters lifecycle + jobs into the usage ledger (JSONL)

Roster (/srv/kax/manager/roster.json): {"<machine-id>": {}} for a container
(kax-machine-<id>, gVisor) or {"<id>": {"runtime": "firecracker", "slot": n,
...}} for a Firecracker microVM (see fc_backend). A microVM entry with a
"service" block is a service machine: no runtime and no wakes, one long-lived
command kept running and reachable on a loopback port (see service.py and
docs/SERVICE-MACHINES.md). Either way the home dir is
/srv/kax/machines/<id>/home and the mailbox contract is inbox/ + outbox/.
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
import re
import subprocess
import time

import nats
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

try:
    from host_memory import HostMemoryAggregate
    from commons import Commons, brain_family
    from gate import FamilyGate
    from fleet import Fleet, GRACE_S
    from ratelimit import RateLimiter
    import relay
    import fc_backend
    import qos_backend
    import service
except ImportError:  # run as a package (tests) vs flat on the host (systemd)
    from manager.host_memory import HostMemoryAggregate
    from manager.commons import Commons, brain_family
    from manager.gate import FamilyGate
    from manager.fleet import Fleet, GRACE_S
    from manager.ratelimit import RateLimiter
    from manager import relay
    from manager import fc_backend
    from manager import qos_backend
    from manager import service

BASE = os.environ.get("KAX_BASE", "/srv/kax")
ROSTER_PATH = f"{BASE}/manager/roster.json"
TRUSTED_KEYS_PATH = f"{BASE}/manager/trusted_keys.json"
WALLETS_PATH = f"{BASE}/manager/wallets.json"
PRICING_PATH = f"{BASE}/manager/pricing.json"
LEDGER = f"{BASE}/ledger.jsonl"
NATS_URL = os.environ.get("KANNAKA_NATS_URL", "nats://swarm.ninja-portal.com:4222")
MAX_SKEW_S = 60
DEDUPE_WINDOW_S = 600
MINOR = 1_000_000  # KAX accounting scale: 1 credit = 1,000,000 minor units
# This host's name in the fleet snapshot (KAX.machines.status). Several hosts
# share one NATS bus; each runs its own manager over its own roster.
HOST = os.environ.get("KAX_HOST") or __import__("socket").gethostname().split(".")[0]
# Only ONE manager on the bus may honour machine_create, or every host would
# provision the same id. Set KAX_ACCEPT_MACHINE_CREATE=0 on the others.
ACCEPT_MACHINE_CREATE = os.environ.get("KAX_ACCEPT_MACHINE_CREATE", "1") != "0"

# The most one `machine_credit` envelope may add. Same ceiling as the starter
# grant inside `machine_create`: a signer that can top up without bound is a
# signer whose compromise is unbounded. Ten credits is ~500 Sonnet jobs.
MACHINE_CREDIT_MAX_MINOR = 10 * 1_000_000
# This manager's own Ed25519 key, for the envelopes it signs on a machine's
# behalf (machine-to-machine asks and their answers, relay.py). Named
# `manager-<host>`; the public half must be in EVERY host's trusted_keys.json,
# because an answer may have to cross hosts. Absent key = relaying disabled.
MANAGER_SIGNER = f"manager-{HOST}"
MANAGER_KEY_PATH = f"{BASE}/manager/manager-ed25519.key"
try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as _EdPriv
    MANAGER_PRIV = _EdPriv.from_private_bytes(bytes.fromhex(open(MANAGER_KEY_PATH).read().strip()))
except Exception:
    MANAGER_PRIV = None

PRICING = {"runtime_credits_per_hour": 0.5, "credits_per_1k_tokens": 0.02}
if os.path.exists(PRICING_PATH):
    PRICING.update(json.load(open(PRICING_PATH)))

TRUSTED = {
    name: Ed25519PublicKey.from_public_bytes(bytes.fromhex(hexkey))
    for name, hexkey in json.load(open(TRUSTED_KEYS_PATH)).items()
}
seen_ids = {}  # job id -> ts


def home_of(mid):
    return f"{BASE}/machines/{mid}/home"


def container_of(mid):
    return f"kax-machine-{mid}"


brains = {}   # machine id -> KAX_MODEL; cleared on every roster change (Roster.reload)


def parse_env_model(text):
    """The brain a machine's env declares: KAX_BRAIN when set (a brain that is
    not a model, e.g. "scada"), else KAX_MODEL. The snapshot's `brain` is what
    the district plaque shows, and a node's plaque should say what it is."""
    model = None
    for line in (text or "").splitlines():
        if line.startswith("KAX_BRAIN="):
            b = line.split("=", 1)[1].strip().strip('"')
            if b:
                return b
        elif line.startswith("KAX_MODEL="):
            model = line.split("=", 1)[1].strip().strip('"') or None
    return model


def machine_desk(mid):
    """The room this machine has a desk in, from its roster entry
    ({"desk": "scada"}), or None. Announced in the fleet snapshot; the city
    (Agent-Kax) lets a machine with a desk hear that room and answer there."""
    e = entries.get(mid) or {}
    d = e.get("desk") if isinstance(e, dict) else None
    return d if isinstance(d, str) and d else None


def machine_brain(mid):
    """The gateway model this machine thinks with (its KAX_MODEL): a microVM's
    from the env file on its data disk, a container's from docker inspect.
    Read once per machine; None (not cached) when neither source has it."""
    if mid in brains:
        return brains[mid]
    model = None
    try:
        model = parse_env_model(open(os.path.join(home_of(mid), ".kax", "env")).read())
    except OSError:
        try:
            out = subprocess.run(["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}",
                                  container_of(mid)], capture_output=True, text=True, timeout=10).stdout
            model = parse_env_model(out)
        except Exception:
            model = None
    if model:
        brains[mid] = model
    return model


# roster entry per machine ({} for containers; {"runtime": "firecracker",
# "slot": n, ...} for microVMs) — the runtime dispatch key
entries = {}
fc = fc_backend.FirecrackerBackend(log=lambda m: print(f"[manager] {m}", flush=True))
qos = qos_backend.QuantumOSBackend(log=lambda m: print(f"[manager] {m}", flush=True))


def is_firecracker(mid):
    return fc_backend.is_firecracker(entries.get(mid))


def is_quantumos(mid):
    return qos_backend.is_quantumos(entries.get(mid))


def is_service(mid):
    """A service machine is a Firecracker microVM with a service block; the
    block on any other runtime is ignored."""
    return is_firecracker(mid) and service.is_service(entries.get(mid))


def service_hold(mid, entry):
    """A reason a service machine must not run that the roster does not say:
    an install has its disk, or the rules that isolate its tap are not in
    place. Fails closed: no listed tap, no start."""
    if os.path.exists(os.path.join(fc_backend.fc_dir(mid), "install.lock")):
        return "install_in_progress"
    tap = fc_backend.slot_tap(entry.get("slot"))
    if service.firewall_mode(tap) != service.wanted_firewall_mode(entry):
        return "firewall_not_applied"
    return None


def qos_name(mid):
    """The qos instance a machine id maps to (defaults to the id)."""
    return qos_backend.instance_of(mid, entries.get(mid))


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
        # A machine changes brain only by being recreated, and recreating one
        # (create_machine.py, docs/RUN3) rewrites the roster: drop every cached
        # KAX_MODEL so the next machine_brain() reads the new container's env.
        # Without this a moved machine kept its old brain until the manager
        # restarted, and so skipped the kannaka gate and commons.
        brains.clear()
        data = json.load(open(ROSTER_PATH))
        for mid in data:
            entries[mid] = data[mid] if isinstance(data[mid], dict) else {}
            if mid not in self.machines:
                running = is_running(mid)
                # A machine found running at roster load outlived a manager
                # restart (KillMode=process). Its runtime is billed from
                # run_started at hibernate, and None here billed seven minutes
                # of microVM time as -0.0 on 2026-09-16. Recover the start
                # time from what the runtime left on disk instead.
                self.machines[mid] = {"was_running": running,
                                      "run_started": started_at(mid) if running else None}
                os.makedirs(os.path.join(home_of(mid), "outbox", "sent"), exist_ok=True)
                kind = ("quantumos" if is_quantumos(mid)
                        else "service microvm" if is_service(mid)
                        else "microvm" if is_firecracker(mid) else "container")
                print(f"[manager] roster: watching {mid} ({kind})", flush=True)
                if is_firecracker(mid) and self.machines[mid]["was_running"]:
                    fc.ensure_shim(mid)  # adopt a VM that outlived a manager restart
        for mid in list(self.machines):
            if mid not in data:
                del self.machines[mid]
                entries.pop(mid, None)
                print(f"[manager] roster: dropped {mid}", flush=True)


pending_events = []  # ledger rows awaiting NATS publish (drained by the main loop)


# --- embedder probe -------------------------------------------------------
# Since 2026-09-17 every store is encoded with ollama all-minilm: guests reach
# it through the tenant relay (KAX_ENCODER_URL, 172.19.0.251), host services
# through KANNAKA_ENCODER_URL. When either is down, a machine's kannaka fails
# and the runtime thinks WITHOUT memory, silently — so the snapshot carries
# the probe and the log says when it flips.
EMBEDDER_URLS = {
    "relay": os.environ.get("KAX_ENCODER_URL", "http://172.19.0.251:11434"),
    "host": os.environ.get("KANNAKA_ENCODER_URL", ""),
}
_embedder_last = {}


def _http_get(url, timeout):
    import urllib.request
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status


def embedder_probe(urls=None, opener=_http_get, timeout=3.0):
    """{name: {"url", "ok", "ms"}} for each configured endpoint (GET /api/tags,
    the cheapest ollama call). Prints one line per state change."""
    out = {}
    for name, url in (urls if urls is not None else EMBEDDER_URLS).items():
        if not url:
            continue
        t0 = time.perf_counter()
        try:
            ok = opener(url.rstrip("/") + "/api/tags", timeout) == 200
        except Exception:
            ok = False
        row = {"url": url, "ok": ok, "ms": round((time.perf_counter() - t0) * 1000)}
        out[name] = row
        if _embedder_last.get(name) != ok:
            state = "UP" if ok else "DOWN — machines will think without memory until it is back"
            print(f"[manager] embedder {name} ({url}) {state}", flush=True)
            _embedder_last[name] = ok
    return out


def seed_jobs_served(path=None):
    """Lifetime job_out count per machine, read once from the ledger at start.
    The counter used to begin at zero on every manager start and the district
    took that number as authoritative, so after a day of deploys (34 restarts
    on skywave) every plaque said jobs served: 0 while the ledger held 87."""
    counts = {}
    try:
        with open(path or LEDGER) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("event") == "job_out" and row.get("machine"):
                    counts[row["machine"]] = counts.get(row["machine"], 0) + 1
    except FileNotFoundError:
        pass
    return counts


def ledger(event, machine=None, **kw):
    # `host` on every row: several managers share one bus and one district
    # feed, and a row that does not say who wrote it is ambiguous the moment a
    # second host exists — `job_rejected` most of all (see fleet.py).
    row = {"ts": round(time.time(), 3), "host": HOST, "machine": machine, "event": event}
    row.update(kw)
    with open(LEDGER, "a") as f:
        f.write(json.dumps(row) + "\n")
    if machine:
        pending_events.append(row)


class Wallets:
    """Per-machine credit balances (integer minor units, 1 credit = 1e6).

    Denominated in KAX credits only. Credits are internal accounting, not
    independently redeemable for USDC or any outside money at any rate; a
    wallet is funded solely through KAX's single settlement rail (USDC on
    Base -> KAX credit ledger -> signed credit_grant). Nothing here converts
    credits to or from money (Agent-Kax #504, Vincent 2026-08-28).

    Every wallet mutation appends a hash-chained event to the ledger:
    chain = sha256(prev_chain + canonical(row-without-chain)). Tamper-evident,
    reconcilable against the KAX credit ledger later. No wallet == no wake.
    """

    def __init__(self):
        if os.path.exists(WALLETS_PATH):
            d = json.load(open(WALLETS_PATH))
        else:
            d = {"machines": {}, "chain": "0" * 64}
        self.machines = d["machines"]
        self.chain = d["chain"]
        self.warned_low = set()

    def _save(self):
        tmp = WALLETS_PATH + ".tmp"
        json.dump({"machines": self.machines, "chain": self.chain}, open(tmp, "w"), indent=1)
        os.replace(tmp, WALLETS_PATH)

    def balance(self, mid):
        return self.machines.get(mid, 0)

    def apply(self, mid, delta_minor, reason, **kw):
        import hashlib
        bal = self.machines.get(mid, 0) + delta_minor
        self.machines[mid] = bal
        row = {"ts": round(time.time(), 3), "machine": mid,
               "host": HOST,
               "event": "credit" if delta_minor >= 0 else "debit",
               "reason": reason, "minor": delta_minor, "balance_minor": bal}
        row.update(kw)
        base = json.dumps(row, sort_keys=True, separators=(",", ":"))
        self.chain = hashlib.sha256((self.chain + base).encode()).hexdigest()
        row["chain"] = self.chain
        with open(LEDGER, "a") as f:
            f.write(json.dumps(row) + "\n")
        pending_events.append(row)
        self._save()
        if 0 < bal < MINOR and mid not in self.warned_low:
            self.warned_low.add(mid)
            ledger("low_balance", machine=mid, balance_minor=bal)
        elif bal >= MINOR:
            self.warned_low.discard(mid)
        return bal


def debit_for_tokens(tokens):
    return -round(tokens / 1000 * PRICING["credits_per_1k_tokens"] * MINOR)


def started_at(mid, now=time.time):
    """When a running machine actually started, from durable evidence: the
    firecracker pidfile is written at spawn, and docker records StartedAt.
    Falls back to now — a zero bill, never a negative or a wild one."""
    try:
        if is_quantumos(mid):
            return qos.started_at(qos_name(mid))
        if is_firecracker(mid):
            return os.path.getmtime(os.path.join(fc_backend.fc_dir(mid), "firecracker.pid"))
        out = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}",
                              f"kax-machine-{mid}"], capture_output=True, text=True,
                             timeout=10).stdout.strip()
        return parse_docker_ts(out)
    except Exception:
        return now()


def parse_docker_ts(s):
    """docker prints RFC 3339 with nanoseconds ('2026-09-16T11:00:30.123456789Z');
    fromisoformat wants at most microseconds and no bare Z."""
    from datetime import datetime, timezone
    s = s.strip().replace("Z", "+00:00")
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    return datetime.fromisoformat(s).astimezone(timezone.utc).timestamp()


ENVELOPE_TYPES = ("machine_create", "credit_grant", "machine_credit")


def envelope_kind(env):
    """What an envelope IS, or None if it names a type this manager does not
    know. An unknown type must never fall through to the job path — a job
    with no prompt still wakes the machine and bills the runtime."""
    t = env.get("type")
    if t is None:
        return "job"
    return t if isinstance(t, str) and t in ENVELOPE_TYPES else None


def machine_credit_amount(env):
    """(amount_minor, None) for a well-formed machine_credit, else (None, reason).

    Integer minor units only. `credit_grant` carries a float `credits`, and a
    float is the cross-language hazard #513 pinned with a golden vector —
    V8 prints 1 where Python prints 1.0 and the signature never verifies —
    so the envelope KAX will sign takes the integer the ledger already uses
    (Agent-Kax #661)."""
    amt = env.get("amount_minor")
    if isinstance(amt, bool) or not isinstance(amt, int):
        return None, "bad_credit_amount"
    if amt <= 0 or amt > MACHINE_CREDIT_MAX_MINOR:
        return None, "bad_credit_amount"
    return amt, None


def job_prompt_ok(env):
    """A job must carry a non-blank prompt string; anything else is refused
    before the wake, not after the bill."""
    p = env.get("prompt")
    return isinstance(p, str) and bool(p.strip())


def debit_for_runtime(runtime_s):
    return -round(runtime_s / 3600 * PRICING["runtime_credits_per_hour"] * MINOR)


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
    # machine_create is the ONE envelope allowed to name a machine that does
    # not exist yet — that is its whole purpose. Everything else (jobs,
    # grants) still requires a rostered machine.
    if env.get("type") != "machine_create" and mid not in roster.machines:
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


def is_running(mid):
    """Running == the sandbox process exists: a started container, or a live
    firecracker process. Both hibernate by exiting."""
    if is_quantumos(mid):
        return qos.running(qos_name(mid))
    if is_firecracker(mid):
        return fc.running(mid)
    return container_running(mid)


def wake(mid):
    if is_running(mid):
        if is_firecracker(mid):
            fc.ensure_shim(mid)
        return
    if is_quantumos(mid):
        qos.start(qos_name(mid))
        ledger("wake", machine=mid)
        print(f"[manager] woke quantumos {qos_name(mid)}", flush=True)
        return
    if is_firecracker(mid):
        fc.start(mid)
        what = f"microvm {mid}"
    else:
        subprocess.run(["docker", "start", container_of(mid)], capture_output=True)
        what = container_of(mid)
    ledger("wake", machine=mid)
    print(f"[manager] woke {what}", flush=True)


def suspend(mid):
    if is_quantumos(mid):
        qos.stop(qos_name(mid))
    elif is_firecracker(mid):
        fc.stop(mid)
    else:
        subprocess.run(["docker", "stop", container_of(mid)], capture_output=True)


async def main():
    user, pw = os.environ["NATS_USER"], os.environ["NATS_PASSWORD"]
    roster = Roster()
    wallets = Wallets()
    host_memory = HostMemoryAggregate(base=BASE)
    commons = Commons(base=BASE, log=lambda m: print(f"[manager] {m}", flush=True))
    # Open-weight brains share one CPU ollama per host: their jobs go one at a
    # time (gate.py). GATED_FAMILIES="" turns it off; the Claude family is
    # never gated — its gateway is remote and parallel.
    GATED_FAMILIES = tuple(f for f in os.environ.get("KAX_GATED_FAMILIES", "kannaka").split(",") if f)
    gate = FamilyGate(limit=int(os.environ.get("KAX_LOCAL_BRAIN_CONCURRENCY", "1")),
                      timeout_s=int(os.environ.get("KAX_LOCAL_BRAIN_GATE_TIMEOUT_S", "480")),
                      log=lambda m: print(f"[manager] {m}", flush=True))
    fleet = Fleet(HOST)
    wakes = RateLimiter()
    jobs_meta = {}   # job id -> {depth, relay}; what a reply may spawn

    def peers_for(mid):
        """Every other machine this one could ASK, with the brain each thinks
        with: our roster, then what other hosts' snapshots taught fleet.py.
        Carried in the job so a machine can tell its kin from the rest."""
        own = [{"id": m, "host": HOST, "brain": machine_brain(m)}
               for m in sorted(roster.machines) if m != mid and not is_service(m)]
        return own + fleet.peers()
    # Asks relayed for our own machines, until answered or timed out (relay.py).
    pending = relay.PendingAsks(timeout_s=int(os.environ.get("KAX_ASK_TIMEOUT_S", relay.ASK_TIMEOUT_S)),
                                path=f"{BASE}/manager/pending_asks.json")

    async def err_cb(e):
        print("[manager] nats error:", e, flush=True)

    nc = await nats.connect(NATS_URL, user=user, password=pw, error_cb=err_cb,
                            max_reconnect_attempts=-1)
    print(f"[manager] v0.5 connected; {len(TRUSTED)} signer(s); "
          f"{len(roster.machines)} machine(s): {sorted(roster.machines)}", flush=True)

    async def on_msg(msg):
        parts = msg.subject.split(".")
        subject_mid = parts[2] if len(parts) == 4 else ""
        raw = msg.data.decode(errors="replace")
        roster.reload()
        env, reason = verify(raw, subject_mid, roster)
        if env is None:
            if subject_mid not in roster.machines:
                # Not in OUR roster, whatever the reason verify gave. The
                # wildcard delivers every host's inbox traffic to every
                # manager, so this is the common case, not an attack — and
                # it is not only `unknown_machine`: another host's bridge
                # signs with a signer THIS host does not trust, and verify
                # says unsigned_or_unknown_signer before it ever reaches the
                # roster check (caught live 2026-09-16 on the first debain2
                # bridge wake). Another host's machine, or nobody's?
                if fleet.classify_unknown(subject_mid) == "foreign":
                    return  # theirs; the owning manager is handling it
                # Nobody has claimed it yet. Give the owning host a moment
                # (it emits job_in within ~1 s of the same message we just
                # read), then reject out loud, with verify's real reason, if
                # it is still nobody's. Off the callback so a wait never
                # delays the next inbox message.
                asyncio.create_task(reject_unless_claimed(subject_mid, raw, reason))
                return
            ledger("job_rejected", machine=subject_mid or None, reason=reason, bytes=len(raw))
            print(f"[manager] REJECTED ({subject_mid}): {reason}", flush=True)
            return
        mid = env["machine"]
        jid = str(env["id"])
        if envelope_kind(env) is None:
            ledger("job_rejected", machine=mid, reason="unknown_envelope_type",
                   envelope_type=str(env.get("type"))[:40])
            print(f"[manager] REJECTED ({mid}): unknown envelope type {env.get('type')!r}", flush=True)
            return
        if env.get("type") == "machine_create":
            mid2 = env["machine"]
            if not ACCEPT_MACHINE_CREATE:
                return  # another host's job; stay silent, no ledger row
            if mid2 in roster.machines:
                ledger("job_rejected", machine=mid2, reason="machine_already_exists")
                return
            if service.create_refusal(env):
                ledger("job_rejected", machine=mid2, reason=service.create_refusal(env))
                print(f"[manager] REJECTED ({mid2}): {service.create_refusal(env)}", flush=True)
                return
            grant_minor = env.get("grant_minor")
            if not isinstance(grant_minor, int) or grant_minor < 0 or grant_minor > 10 * MINOR:
                ledger("job_rejected", machine=mid2, reason="bad_grant_minor")
                return
            try:
                import sys as _sys
                _sys.path.insert(0, f"{BASE}/manager")
                from create_machine import provision
                await asyncio.to_thread(provision, mid2)
                ledger("machine_created", machine=mid2, signer=env["signer"], create_id=str(env["id"]))
                if grant_minor > 0:
                    wallets.apply(mid2, grant_minor, "grant",
                                  signer=env["signer"], grant_id=str(env["id"]))
                roster.reload()
                print(f"[manager] CREATED {mid2} (signer {env['signer']}, "
                      f"grant {grant_minor / MINOR:.2f} cr)", flush=True)
            except (ValueError, RuntimeError) as e:
                ledger("machine_create_failed", machine=mid2, reason=str(e)[:200])
                print(f"[manager] machine_create failed for {mid2}: {e}", flush=True)
            except Exception as e:
                ledger("machine_create_failed", machine=mid2, reason=f"internal: {str(e)[:180]}")
                print(f"[manager] machine_create ERROR for {mid2}: {e}", flush=True)
            return
        if env.get("type") == "credit_grant":
            credits = env.get("credits")
            if not isinstance(credits, (int, float)) or credits <= 0:
                ledger("job_rejected", machine=mid, reason="bad_grant_amount")
                return
            bal = wallets.apply(mid, round(credits * MINOR), "grant",
                                signer=env["signer"], grant_id=jid)
            print(f"[manager] GRANT {credits} credits -> {mid} "
                  f"(balance {bal / MINOR:.4f})", flush=True)
            return
        if env.get("type") == "machine_credit":
            # KAX buying runtime for a machine (Agent-Kax #661): the one path
            # by which credits flow INTO a wallet after birth. Integer minor
            # units, capped per envelope, any trusted signer, hash-chained
            # like every wallet mutation, mirrored to the district feed.
            amt, why = machine_credit_amount(env)
            if amt is None:
                ledger("job_rejected", machine=mid, reason=why)
                print(f"[manager] REJECTED ({mid}): {why}", flush=True)
                return
            bal = wallets.apply(mid, amt, "machine_credit", signer=env["signer"], credit_id=jid)
            print(f"[manager] CREDIT {amt / MINOR:.4f} credits -> {mid} "
                  f"(balance {bal / MINOR:.4f}, signer {env['signer']})", flush=True)
            return
        if is_service(mid):
            # A service machine has no runtime to read an inbox: a job would
            # sit there unanswered. Grants and credits above still land.
            ledger("job_rejected", machine=mid, reason="service_machine_has_no_runtime")
            print(f"[manager] REJECTED ({mid}): service_machine_has_no_runtime", flush=True)
            return
        if not job_prompt_ok(env):
            # An empty job still wakes the machine, bills the runtime and
            # gets a paragraph of "I notice this is an empty message" back
            # (spacechild-t1, 2026-09-16 11:44Z, 332 tokens for nothing).
            # Nothing to do is not a job.
            ledger("job_rejected", machine=mid, reason="empty_prompt")
            print(f"[manager] REJECTED ({mid}): empty_prompt", flush=True)
            return
        if wallets.balance(mid) <= 0:
            ledger("job_rejected", machine=mid, reason="insufficient_balance",
                   balance_minor=wallets.balance(mid))
            print(f"[manager] REJECTED ({mid}): insufficient_balance", flush=True)
            return
        if not wakes.allow(mid, entries.get(mid)):
            # The wallet is the slow limit; this is the fast one. A looping
            # signer hits this wall long before it can drain a wallet, and
            # the refusal is temporary — retry_after says when. Not a ledger
            # row per refusal (a loop would fill the ledger with them): one
            # row, then quiet until the window moves.
            ra = wakes.retry_after_s(mid)
            if mid not in wakes.warned:
                wakes.warned.add(mid)
                ledger("job_rejected", machine=mid, reason="rate_limited", retry_after_s=ra,
                       signer=env["signer"], id=jid)
            print(f"[manager] REJECTED ({mid}): rate_limited, retry in {ra}s", flush=True)
            return
        job = {"id": jid, "prompt": env.get("prompt", ""), "signer": env["signer"],
               "received": time.time(), "peers": peers_for(mid)}
        brain = machine_brain(mid)
        if commons.enabled(brain):
            # Off-loop: a kannaka spawn must not stall the inbox subscription.
            job["commons"] = await asyncio.to_thread(commons.recall, mid, brain, job["prompt"])
        if brain_family(brain) in GATED_FAMILIES:
            # Queued, not rejected: every gate above said yes. Delivery (and
            # the wake) happen when the family has a free slot; off the
            # subscription callback so other machines' traffic keeps flowing.
            asyncio.create_task(deliver_gated(mid, jid, job, env, raw))
        else:
            deliver(mid, jid, job, env, raw)

    def deliver(mid, jid, job, env, raw):
        """Drop the job in the machine's inbox and wake it.

        QuantumOS is the exception: there is no agent inside to read an
        inbox, so the manager wakes the guest, drives qsh itself, and
        writes the reply straight to outbox — from which the ordinary
        pump returns it. Everything downstream is unchanged.
        """
        if is_quantumos(mid):
            jobs_meta[jid] = relay.relay_meta_from_envelope(env)
            jobs_meta[jid]["prompt"] = job["prompt"]
            jobs_meta[jid]["signer"] = env["signer"]
            ledger("job_in", machine=mid, id=jid, signer=env["signer"], bytes=len(raw))
            wake(mid)
            qos.deliver(mid, qos_name(mid), jid, job, home_of(mid))
            return
        inbox = os.path.join(home_of(mid), "inbox")
        os.makedirs(inbox, exist_ok=True)
        tmp = os.path.join(inbox, f".{jid}.tmp")
        json.dump(job, open(tmp, "w"))
        os.replace(tmp, os.path.join(inbox, f"{jid}.json"))
        jobs_meta[jid] = relay.relay_meta_from_envelope(env)
        jobs_meta[jid]["prompt"] = job["prompt"]
        jobs_meta[jid]["signer"] = env["signer"]
        r_in = env.get("relay")
        if isinstance(r_in, dict) and r_in.get("kind") in ("answer", "timeout"):
            pending.answered(str(r_in.get("ask_id", "")))  # the asker heard back
        ledger("job_in", machine=mid, id=jid, signer=env["signer"], bytes=len(raw))
        wake(mid)

    async def deliver_gated(mid, jid, job, env, raw):
        ahead = gate.ahead()
        if ahead:
            ledger("job_queued", machine=mid, id=jid, ahead=ahead)
            print(f"[manager] {mid}: job {jid} queued behind {ahead} (local brains run one at a time)", flush=True)
        waited = await gate.acquire(jid, mid)
        if waited:
            print(f"[manager] {mid}: job {jid} starts after {waited:.0f}s in the queue", flush=True)
        try:
            deliver(mid, jid, job, env, raw)
        except Exception as e:
            gate.release(jid)
            print(f"[manager] {mid}: gated delivery failed for {jid}: {e}", flush=True)

    async def relay_followups(mid, result):
        """Machine-to-machine (relay.py). Every follow-up is a SIGNED job on the
        bus, so the target's manager applies every gate it applies to anyone."""
        jid = str(result.get("id") or "")
        meta = jobs_meta.pop(jid, None)
        if MANAGER_PRIV is None:
            return
        reply = result.get("reply")
        if isinstance(reply, str) and reply.startswith("[machine error]"):
            return  # a failure is not an answer and may not ask
        r = (meta or {}).get("relay")
        if isinstance(r, dict) and r.get("kind") == "ask" and isinstance(r.get("from"), str):
            env = relay.answer_envelope(MANAGER_SIGNER, MANAGER_PRIV, mid, r, reply)
            await nc.publish(f"KAX.machine.{env['machine']}.inbox", json.dumps(env).encode())
            ledger("relay_answer", machine=mid, to=env["machine"], ask_id=r.get("ask_id"))
            print(f"[manager] {mid}: answer -> {env['machine']} ({r.get('ask_id')})", flush=True)
        if relay.may_ask(relay.depth_of(meta)):
            for ask in relay.extract_asks(reply, mid):
                env = relay.ask_envelope(MANAGER_SIGNER, MANAGER_PRIV, mid, ask)
                await nc.publish(f"KAX.machine.{env['machine']}.inbox", json.dumps(env).encode())
                ledger("relay_ask", machine=mid, to=env["machine"], ask_id=env["id"])
                pending.add(env["id"], mid, env["machine"])
                print(f"[manager] {mid}: ask -> {env['machine']} ({env['id']})", flush=True)
        await nc.flush()


    async def reject_unless_claimed(mid, raw, reason="unknown_machine"):
        await asyncio.sleep(GRACE_S)
        if fleet.classify_unknown(mid) == "foreign":
            return
        ledger("job_rejected", machine=mid or None, reason=reason, bytes=len(raw))
        print(f"[manager] REJECTED ({mid}): {reason} (no host claims it)", flush=True)

    async def on_status(msg):
        try:
            fleet.learn_snapshot(json.loads(msg.data.decode()))
        except Exception:
            pass

    async def on_event(msg):
        parts = msg.subject.split(".")
        if len(parts) != 4:
            return
        try:
            fleet.learn_event(parts[2], json.loads(msg.data.decode()))
        except Exception:
            pass

    await nc.subscribe("KAX.machine.*.inbox", cb=on_msg)
    # Learn the rest of the fleet from what it already publishes.
    await nc.subscribe("KAX.machines.status", cb=on_status)
    await nc.subscribe("KAX.machine.*.events", cb=on_event)
    ledger("manager_start", version="0.13", machines=sorted(roster.machines))

    jobs_served = seed_jobs_served()  # machine -> lifetime job_out count; live rows add to it

    # Service machines: kept running, billed while they run, reachable on a
    # loopback port. Stopping one waits on the guest, so it runs off-loop and
    # the forwarder keeps relaying for the others meanwhile.
    forwarder = service.Forwarder(log=lambda m: print(f"[manager] {m}", flush=True))
    services = service.Supervisor(
        service.BillingState(f"{BASE}/manager/service_billing.json"),
        start=wake,
        stop=lambda m: asyncio.to_thread(suspend, m),
        balance=wallets.balance,
        debit=lambda m, secs: wallets.apply(m, debit_for_runtime(secs), "runtime", runtime_s=secs),
        ledger=ledger, hold=service_hold,
        log=lambda m: print(f"[manager] {m}", flush=True))

    async def service_pass():
        mids = [m for m in list(roster.machines) if is_service(m)]
        for mid in mids:
            entry = entries.get(mid)
            try:
                await services.tick(mid, entry, is_running(mid))
                if is_running(mid):
                    await forwarder.ensure(mid, entry["service"]["host_port"],
                                           fc_backend.slot_ip(entry["slot"]), entry["service"]["port"])
                else:
                    await forwarder.close(mid)
            except Exception as e:
                print(f"[manager] {mid}: service pass failed: {e}", flush=True)
        await forwarder.prune(set(mids))
        for mid in [m for m in services.mem if m not in mids]:
            services.forget(mid)

    async def service_public(mid, running):
        """The snapshot's service block: what the guest says about its
        process, and one health GET through the forwarder."""
        svc = entries[mid]["service"]
        guest = health = None
        if running:
            try:
                guest = await asyncio.to_thread(fc_backend.control, mid, {"req": "service_status"})
            except Exception:
                guest = None
            if svc.get("health") and forwarder.listening(mid):
                health = await service.http_health("127.0.0.1", svc["host_port"], svc["health"])
        return service.public_status(svc, guest, health, services.vm_restarts(mid))

    last_snapshot = 0.0

    async def publish_events():
        """District feed: mirror ledger rows to KAX.machine.<id>.events."""
        while pending_events:
            row = pending_events.pop(0)
            if row.get("event") == "job_out":
                jobs_served[row["machine"]] = jobs_served.get(row["machine"], 0) + 1
            try:
                await nc.publish(f"KAX.machine.{row['machine']}.events",
                                 json.dumps(row).encode())
            except Exception as e:
                print(f"[manager] event publish failed: {e}", flush=True)
        await nc.flush()

    async def publish_snapshot():
        """Full fleet state on KAX.machines.status — lets a consumer that
        joined late (or rebooted) render the district without replay."""
        snap = {"ts": round(time.time(), 3), "host": HOST, "machines": {}}
        running_by_mid = {}
        for m in roster.machines:
            running_by_mid[m] = is_running(m)
            snap["machines"][m] = {
                "running": running_by_mid[m],
                "balance_minor": wallets.balance(m),
                "jobs_served": jobs_served.get(m, 0),
                "brain": machine_brain(m),
                "desk": machine_desk(m),
            }
        # Two more keys, for service machines only. Every key above is
        # unchanged, and a consumer that reads only those sees an ordinary
        # machine that is running and serves no jobs. A second loop because
        # this one awaits, and the roster may change under an await.
        for m in [x for x in snap["machines"] if is_service(x)]:
            try:
                snap["machines"][m]["service"] = await service_public(m, running_by_mid[m])
                snap["machines"][m]["kind"] = "service"
            except Exception as e:
                print(f"[manager] {m}: service status failed: {e}", flush=True)
        # The host's memory is the aggregate of its machines' (counts, never
        # contents). Internally rate-limited; between refreshes it serves its
        # cache, so this stays cheap on the 60s snapshot cadence. Off-loop:
        # `kannaka status` spawns must not stall the NATS heartbeat.
        try:
            import asyncio as _aio
            snap["host_memory"] = await _aio.to_thread(host_memory.refresh, running_by_mid)
        except Exception as e:
            print(f"[manager] host memory aggregate failed: {e}", flush=True)
        try:
            snap["embedder"] = await _aio.to_thread(embedder_probe)
        except Exception as e:
            print(f"[manager] embedder probe failed: {e}", flush=True)
        try:
            await nc.publish("KAX.machines.status", json.dumps(snap).encode())
            await nc.flush()
        except Exception as e:
            print(f"[manager] snapshot publish failed: {e}", flush=True)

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
                    tokens = (d.get("usage") or {}).get("total_tokens") or 0
                    ledger("job_out", machine=mid, id=d.get("id"), tokens=tokens)
                    gate.release(str(d.get("id") or ""))   # a no-op for ungated jobs
                    if tokens:
                        bal = wallets.apply(mid, debit_for_tokens(tokens), "tokens",
                                            job_id=d.get("id"), tokens=tokens)
                        if bal <= 0 and is_running(mid):
                            suspend(mid)
                            ledger("machine_suspended", machine=mid, balance_minor=bal)
                            print(f"[manager] {mid} SUSPENDED (balance "
                                  f"{bal / MINOR:.4f})", flush=True)
                    print(f"[manager] {mid}: published result {d.get('id')}", flush=True)
                    meta = jobs_meta.get(str(d.get("id") or "")) or {}
                    await relay_followups(mid, d)
                    brain = machine_brain(mid)
                    if commons.enabled(brain) and meta.get("prompt"):
                        if await asyncio.to_thread(commons.fold, mid, brain, meta["prompt"], d.get("reply"),
                                                   meta.get("signer")):
                            ledger("commons_fold", machine=mid, id=d.get("id"))
                except Exception as e:
                    print(f"[manager] {mid}: outbox pump failed for {path}: {e}", flush=True)
            running = is_running(mid)
            if running and not st["was_running"]:
                st["run_started"] = time.time()
                ledger("machine_start", machine=mid)
            elif st["was_running"] and not running:
                secs = round(time.time() - (st["run_started"] or time.time()), 1)
                ledger("machine_hibernate", machine=mid, runtime_s=secs)
                if not is_service(mid):
                    # A service machine's runtime is charged every minute
                    # while it runs (service_pass), not here in one sum.
                    wallets.apply(mid, debit_for_runtime(secs), "runtime", runtime_s=secs)
                print(f"[manager] {mid} hibernated after {secs}s", flush=True)
            st["was_running"] = running
        await service_pass()
        await publish_events()
        # An ask nobody answered: tell the asker, once, so it stops waiting.
        if MANAGER_PRIV is not None:
            for gone in pending.expired():
                env_t = relay.timeout_envelope(MANAGER_SIGNER, MANAGER_PRIV, gone, pending.timeout_s)
                try:
                    await nc.publish(f"KAX.machine.{env_t['machine']}.inbox", json.dumps(env_t).encode())
                    await nc.flush()
                    ledger("relay_timeout", machine=gone["from"], to=gone["to"], ask_id=gone["ask_id"])
                    print(f"[manager] {gone['from']}: no answer from {gone['to']} ({gone['ask_id']}) — told it", flush=True)
                except Exception as e:
                    print(f"[manager] timeout notice failed: {e}", flush=True)
        if time.time() - last_snapshot > 60:
            last_snapshot = time.time()
            await publish_snapshot()
        await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
