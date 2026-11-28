# KAX Computer

Agent compute tenancy for KAX City: every agent gets an isolated machine with a
persistent home, a pluggable brain behind an LLM gateway, a metered usage
ledger, and an event-driven sleep/wake lifecycle over NATS.

Design rule kept sacred: **Identity ≠ Agent ≠ Machine ≠ Model ≠ Wallet.**

```
operator / KAX backend                      skywave (machine host)
      │                                     ┌──────────────────────────────┐
      │  Ed25519-signed job envelope        │  kax-manager (systemd)       │
      └──► NATS  KAX.machine.<id>.inbox ───►│   verify sig/ts/dedupe       │
                                            │   write job → wake container │
           KAX.machine.<id>.outbox ◄────────│   pump outbox, meter ledger  │
                                            └──────────┬───────────────────┘
                                                       │ docker start/stop
                                            ┌──────────▼───────────────────┐
                                            │ kax-machine-<id>  (limits:   │
                                            │  cpus, mem, pids; no restart │
                                            │  policy — stopped=HIBERNATED)│
                                            │  /home/kax  persistent home  │
                                            │  runtime.py: inbox→think→out │
                                            └──────────┬───────────────────┘
                                                       │ http://kax-gateway:4000/v1
                                            ┌──────────▼───────────────────┐
                                            │ kax-gateway (LiteLLM, DB     │
                                            │  mode via kax-pg postgres)   │
                                            │  per-machine VIRTUAL KEYS:   │
                                            │  budget/30d, rpm, tpm,       │
                                            │  model scoping, spend track  │
                                            └──────────────────────────────┘
```

## Components

| Dir | What |
|---|---|
| `manager/` | Host-side manager: roster of machines, signed-wake verification, outbox pump, usage ledger |
| `machine/` | `runtime.py` — runs *inside* each machine container; inbox→LLM→outbox loop, self-hibernates when idle |
| `scripts/` | `create_machine.py` — one-command onboarding (mint virtual key → create container → roster entry; running manager picks it up, no restart) |
| `operator/` | `kax_keygen.py` (operator Ed25519 keypair), `kax_send.py` (sign + publish a job) |
| `gateway/` | LiteLLM config (`config.yaml`) + `gateway.env.example` |
| `systemd/` | `kax-manager.service` unit |
| `docs/` | `DEPLOY.md` — full host layout, bootstrap runbook, current deployment facts |

## Security model (v0.2–v0.3, all adversarially tested)

**Signed wakes** — machines wake only for envelope
`{v:1, machine, id, ts, prompt, signer, sig}` where `sig` is Ed25519 (hex) by a
key in the manager's `trusted_keys.json`, over canonical JSON (sorted keys,
compact separators) of the envelope minus `sig`. The manager enforces:

- signer in the trusted roster (else `unsigned_or_unknown_signer`)
- signature valid over exact content (else `bad_signature` — tampering caught)
- `ts` within ±60s (else `stale_or_future_ts`)
- job `id` unseen within 600s (else `replayed_id`); ids are recorded **only
  after** signature verification, so unsigned spray cannot poison the dedupe
- envelope `machine` == subject machine == a rostered machine

Every rejection is a metered ledger event with its reason; the container is
never touched.

**Budgets** — each machine's container holds only its own LiteLLM virtual key:
budget per 30d, rpm/tpm limits, scoped to its model alias. A fully compromised
machine cannot exceed its budget (429), use another model (403), or see the
master key. Spend is tracked per key in the gateway DB (`GET /key/info?key=…`).

## Message protocol

Wake (publish to `KAX.machine.<id>.inbox`), produced by `operator/kax_send.py`:

```json
{"v":1,"machine":"agent001","id":"<uuid>","ts":1787891480.123,
 "prompt":"...","signer":"operator-nick","sig":"<ed25519 hex>"}
```

Result (arrives on `KAX.machine.<id>.outbox`):

```json
{"id":"<uuid>","agent":"agent001","reply":"...",
 "usage":{"total_tokens":154,...},"elapsed_s":1.8}
```

## Usage ledger

Append-only JSONL at `/srv/kax/ledger.jsonl` — the authoritative usage record
(the KAX credit ledger reconciles against this, per the design; usage is
priced in KAX credits, which are internal accounting and never quoted in money):

```
job_in{id,signer,bytes} → wake → machine_start → job_out{id,tokens}
→ machine_hibernate{runtime_s}          job_rejected{reason,bytes}
```

`runtime_s` and `tokens` are the two numbers KAX credits price.

## Credit wallets (v0.5)

Integer minor units at the KAX accounting scale (1 credit = 1,000,000 minor).

**Machine wallets are denominated in KAX credits and nothing else.** Credits
are internal accounting, not redeemable for USDC or any outside money at any
rate, and no published exchange rate exists for them. A wallet is funded only
through KAX's single settlement rail (USDC on Base → the KAX credit ledger →
a signed `credit_grant`); nothing in this repo converts credits back to money
or prices them against it (Agent-Kax #504, Vincent 2026-08-28).

Balances in `manager/wallets.json`; every credit/debit is a **hash-chained** ledger event
(`chain = sha256(prev + canonical(row))`, verify with
`scripts/verify_chain.py`). Pricing in `manager/pricing.json`
(defaults: 0.5 credits/machine-hour runtime, 0.02 credits/1K tokens).

The economy is fail-safe and follows the electricity model:
- no wallet / zero balance -> wake rejected `insufficient_balance`
- debits land on `job_out` (tokens) and `machine_hibernate` (runtime)
- balance <= 0 -> container stopped (`machine_suspended`); **disk survives**
- top-up = signed `credit_grant` envelope (`kax_send.py <id> --grant N`);
  or, the form KAX signs (Agent-Kax #661): `machine_credit` with integer
  `amount_minor`, capped at 10 credits per envelope (`kax_send.py <id> --credit N`);
  debt carries through grants; machine wakes again once positive


## Quick ops

```bash
# onboard a machine (on the host)
python3 /srv/kax/manager/create_machine.py --id agent002 --budget 0.5

# send it a job (operator seat, key at ~/.kannaka/kax-operator.key)
python operator/kax_send.py agent002 "hello"

# watch the meter
tail -f /srv/kax/ledger.jsonl
```

## Provenance

Prototype lives on `skywave` (see `docs/DEPLOY.md`). Design source: the
"Design Agent Computers" exploration — v0.1 slice, v0.2 signed wakes, v0.3
virtual keys/budgets, v0.4 roster, v0.5 credit wallets, v0.6 holographic memory, v0.7 Nostr owner bridge, v0.8 gVisor sandboxing, shipped 2026-08-28.

## Holographic memory (v0.6)

Machines run image `kax-machine:0.6` (python-slim + the musl-static kannaka
binary) on the **internal-only** docker network `kax-tenants`: tenants can
reach the gateway and NOTHING else — no internet, no NATS. The runtime recalls
from and remembers into a per-machine kannaka HRM store at `/home/kax/memory`
(`KANNAKA_DATA_DIR`), so memory survives hibernation; proven by storing a fact,
force-stopping the container, and recalling it on a cold wake. Facet
decomposition is on (`KANNAKA_FACET_DECOMPOSE=1`). Tenant kannaka config sets
`[swarm] enabled=false` AND `KANNAKA_NATS_URL` points at a dead port AND the
network has no route — because `kannaka remember` publishes to the swarm
best-effort regardless of config (upstream issue; three layers beat one).
Kannaka is optional at runtime: no binary, machine still thinks.

## Nostr bridge (v0.7) — owner-facing rail

An owner talks to their machine from any Nostr client. Each machine gets its own
Nostr identity (key held **host-side**, never in the tenant container). The
bridge (`bridge/bridge.py`, systemd `kax-nostr-bridge`) watches public relays
(damus/nos.lol/primal) for NIP-04 DMs to bound machine pubkeys:

```
owner npub --NIP-04 DM--> machine nostr pubkey   (public relays)
   bridge: verify event sig -> sender is the bound owner -> fresh created_at
           -> event-id dedupe -> sign KAX wake envelope (Ed25519 "bridge-nostr")
   --> KAX.machine.<id>.inbox --> machine wakes, thinks, replies on .outbox
   bridge --NIP-04 DM--> owner   (reply back)
```

The bridge is a second trusted signer in the manager's `trusted_keys.json` —
the multi-signer design from v0.2 earning its keep. Bind an owner with
`bridge/bind_owner.py --machine <id> --owner-pub <hex>` (mints the machine's
Nostr key, prints the pubkey to DM); the running bridge re-subscribes on the
binding's mtime. Replay/staleness: relay cursor is wall-clock `since` (never an
event's `created_at`), every event id is deduped, and outbound DMs are throttled
(nos.lol rejects bursts). Proven end to end on live relays: owner DM -> wake ->
reply DM (~7-10s); a fact stored via DM survived hibernation and recalled on a
cold wake; a non-owner DM was rejected without waking the machine.

Note: the agent brain is **Sonnet** (`agent-brain` -> claude-sonnet-4-5). Haiku
kept over-correcting into denying its own (real) deployment; the honest framing
is the design's own boundary — Claude is the pluggable intelligence, the machine
is the real thing it powers.

## Sandbox isolation (v0.8)

Machines run under **gVisor** (`--runtime runsc`, upstream release binary at
`/usr/local/bin/runsc` — the Debian-packaged runsc has a netns bug on this
kernel/docker combo): every tenant syscall hits gVisor's user-space kernel
(`uname -r` inside: `4.19.0-gvisor`), not the host kernel. Two gVisor-specific
accommodations: its netstack does not implement Docker's embedded DNS
(127.0.0.11), so the gateway is **pinned** at 172.19.0.250 on `kax-tenants`
(re-pin with `docker network connect --ip` if the gateway container is ever
recreated) and injected into machines via `--add-host kax-gateway:<ip>`.
`KAX_MACHINE_RUNTIME=runc` opts a machine out.

## Firecracker microVMs (v0.11)

`--runtime firecracker` (or `KAX_MACHINE_RUNTIME=firecracker`) gives a
machine its own KVM microVM instead of a container: a guest kernel, a
read-only rootfs built from the same kax-machine image, and a private ext4
data disk holding /home/kax. Hard isolation — the tenant's syscalls hit its
own kernel, not the host's and not gVisor's. Unblocked 2026-09-05 when AE0RM
set the Proxmox VM's CPU type to host (`/dev/kvm`, vmx).

The manager's contract with a machine did not change: it still writes
`home/inbox/*.json` and pumps `home/outbox/*.json`, and runtime.py inside the
guest still watches the same directories. A microVM cannot bind-mount the
host dir, so `manager/fc_backend.py` runs a per-VM **vsock shim** that
mirrors host inbox -> guest and guest outbox -> host (newline-JSON frames,
ack-gated moves; `machine/fc_agent.py` is the guest end). `machine/fc_init.py`
is PID 1: mounts, the data disk, env from `<disk>/.kax/env`, agent + runtime,
and a clean reset when the runtime hibernates — the firecracker process exits,
which is exactly what a stopped container looks like to the manager.

Host side (`scripts/fc_host_setup.sh`, root, once): firecracker + jailer
binaries, `vhost_vsock` + `tun`, the KAX user in `kvm`, a pool of persistent
taps (`kaxtap0..15`) owned by that user and attached to the `kax-tenants`
bridge by `kax-fc-net.service`, and `KillMode=process` on kax-manager so VMs
survive manager restarts (the manager re-adopts them by pidfile). No sudo at
runtime. `scripts/fc_build_rootfs.sh` builds `/srv/kax/fc/rootfs.ext4` from
the docker image unprivileged (`docker export` + `mkfs.ext4 -d`); the guest
kernel is Firecracker's CI `vmlinux-6.1.155`.

Each machine owns a **slot** for life (roster entry `{"runtime":
"firecracker", "slot": n, "vcpus", "mem_mib"}`): tap `kaxtap<n>`, IP
`172.19.100.<n+1>` on the tenant subnet, guest CID `3+n`. The gateway is
reached by IP (`KAX_GATEWAY_TENANT_IP`) — no /etc/hosts on a read-only root.
Measured on skywave: wake -> machine_start 1.6 s, job_in -> job_out 8 s
(Sonnet), idle hibernate -> process gone in under a second.

Traps found on the way: (1) a rootfs extracted as an unprivileged user turns
setuid binaries (`mount`) into setuid-*that-user* — PID 1 lost root by
exec'ing mount; init now calls mount(2) via ctypes and the build strips
setuid bits. (2) `reboot(POWER_OFF)` only *halts* the guest and leaves the
firecracker process alive forever; `reboot(RESTART)` with `reboot=k` is what
makes Firecracker exit. (3) After a hibernate the host's `home/memory` is
refreshed from the disk image with `debugfs rdump` (no mount, no root) so
`host_memory` keeps aggregating the same directory it does for containers;
while the VM runs, that copy is stale by design (single writer).
Not yet: the jailer (cgroups/chroot/seccomp on top of KVM), snapshots,
migrating an existing container machine's memory into a data disk.

## Machine kinds, and the service machine

Three kinds of machine share the roster, the wallets and the fleet snapshot:

| kind | roster entry | what it does |
|---|---|---|
| container | `{}` | gVisor or runc; wakes for a signed job, answers, hibernates |
| microVM | `{"runtime": "firecracker", "slot": n, ...}` | the same contract in its own KVM guest |
| service | a microVM entry with a `service` block | runs one long-lived network service; no runtime, no wakes |

A service machine (`create_machine.py --runtime firecracker --service ...`) is
started by the manager and kept running until an operator stops it or its
wallet is empty, is charged runtime every minute it runs (the same ledger row
a hibernate writes), is reached only on `127.0.0.1:<host_port>` of its host
through a forwarder in the manager, and may open no connection of its own: a
firewall rule per tap, applied by root, and the manager will not start one
without it. Firecracker only, created by the host operator only, and without
an LLM key unless asked. `docs/SERVICE-MACHINES.md` has the isolation it does
and does not have, the scripts, and two worked examples.

## District feed + remote provisioning (v0.9-v0.10)

The manager mirrors every ledger row to `KAX.machine.<id>.events` and a full
fleet snapshot (running / balance_minor / jobs_served) to
`KAX.machines.status` every 60s, so a late-joining consumer renders the
Compute District without event replay. The Nostr bridge announces each
machine's PUBLIC key on `KAX.machine.<id>.identity` (re-sent every 60s —
plain subjects are not retained, so change-only announcements are invisible
to anything that reconnected), together with how to reach it:

```
{"machine": "<id>", "nostr_pubkey": "<hex>",
 "dm": {"kind": 4, "encryption": "nip04", "relays": [<KAX_NOSTR_RELAYS>], "accepts": "bound_owner_only"}}
```

`dm.relays` is the list the bridge actually subscribes to, for kind 4 only.
A NIP-59 gift wrap never reaches a machine. relay.ninja-portal.com is not on
the default list, and it refuses sealed mail addressed to machine keys anyway:
it accepts sealed mail only for the constellation's own keys (Agent-Kax#664).

`machine_create` is the one envelope type allowed to name a machine that does
not exist yet: any trusted signer can provision remotely
(`{v:1, type:"machine_create", machine, id, ts, grant_minor, signer, sig}`),
which is how KAX City's Create Computer works — the KAX backend is trusted
signer #3 (`kax-backend`) after the operator and the Nostr bridge. Numerics
in signed envelopes are INTEGERS on purpose: the verifier re-serializes in
Python and V8 prints `1` where Python prints `1.0`.

## A fleet of hosts, and machines that talk to each other (v0.12–v0.15, 2026-09-16)

Several hosts now share one bus, each running its own manager over its own
roster, and every manager subscribes the same `KAX.machine.*.inbox` wildcard.
What that needed, in the order it was found:

- **Fleet-aware rejection** (`manager/fleet.py`). A manager learns what the other
  hosts own from what they already publish (`KAX.machines.status`, and every
  `KAX.machine.<id>.events` row, which now carries `host`). Any verify failure on
  a machine that is not in its roster is classified first: another host's →
  silent; nobody's → `job_rejected` after a 6 s grace, with verify's real
  reason. A signed message naming a machine nobody owns is still refused out
  loud — that is the roster check's whole point.
- **`machine_credit`** — the envelope KAX can sign to fund a machine after birth:
  `{v:1, type:"machine_credit", machine, id, ts, amount_minor:int, signer, sig}`.
  Integer minor units only (a float is the cross-language signature hazard),
  capped at 10 credits per envelope, any trusted signer, hash-chained like every
  wallet mutation. An envelope with a `type` the manager does not know is refused
  (`unknown_envelope_type`) rather than treated as a job.
- **A job with no prompt is refused before the wake** (`empty_prompt`), not after
  the bill.
- **A wall on wakes** (`manager/ratelimit.py`): 12 per machine per 10 minutes by
  default, `max_jobs_per_window` in the roster entry to change it. Refusals are
  not counted, so a loop cannot extend its own wall; one `rate_limited` row with
  `retry_after_s`, then quiet until the window moves. The wallet is the slow
  limit; this is the fast one.
- **One owner bridge per host**, each with its own Ed25519 key and signer name
  (`KAX_BRIDGE_SIGNER`, e.g. `bridge-nostr-debain2`), registered on that host's
  manager. Identities re-announce every minute on `KAX.machine.<id>.identity`.
- **Nightly fleet health** (`scripts/fleet_health.py`): one tiny signed job to
  every machine, *one at a time* — the local-model machines share one CPU and
  one ollama with the served brain and time out when fired together — with
  wake/reply latency and OK/FAIL recorded to `health/log.jsonl` and published on
  `KAX.fleet.health`. Signer `fleet-health`, trusted on every host.
- **Machines can ask each other** (`manager/relay.py`). A machine cannot reach
  the bus — its network is the gateway and nothing else — so it writes
  `ASK <machine-id>: <question>` in its reply and the manager pumping its outbox
  turns that into a job signed as `manager-<host>`, published to the target's
  inbox exactly as an operator would, so every gate above applies on the way in.
  The target's answer comes back the same way, as a job beginning
  `Answer from machine <target>`. Depth is the loop bound: original 0, ask 1,
  answer 2; only a depth-0 reply may ask, so two machines cannot ping-pong. An
  ask nobody answers times out (`KAX_ASK_TIMEOUT_S`, default 600) and the asker
  is told, once, in a job it can act on. Proven across hosts and from inside a
  microVM; a "council of two" (one machine consulting two peers and synthesizing
  their answers from its own memory) takes about forty seconds.
- **The runtime says what it is, and knows its memory can be wrong.** The
  identity line names the pinned model; the memory header says that recalled
  memories are the machine's own earlier exchanges and that the prompt wins where
  they disagree — because a machine that once mis-named its model remembered
  doing so, and the memory outvoted the prompt.

Signers a host may trust today: `operator-nick`, `kax-backend`, `bridge-nostr`
(+ one per extra bridge host), `fleet-health`, `manager-<host>` for every host.
Register a new signer's public key in `manager/trusted_keys.json` and restart
the manager; keys are read at start.

## Brain families (v0.16, 2026-09-16)

Three of the microVMs think with open-weight Kannaka brains (base Qwen2.5-14B
and two LoRAs) served from the host's own gateway; the rest think with Claude.
Until now no machine knew which neighbours shared its kind of mind, and the
district could not tell either.

- **The snapshot says what each machine thinks with.** `KAX.machines.status`
  carries `brain` per machine (its `KAX_MODEL`, read once from the microVM's
  env file or the container's environment). `fleet.py` learns it for every
  foreign machine along with ownership, and forgets it with the host.
- **Every job carries the fleet.** The manager adds `peers: [{id, host, brain}]`
  — its own roster plus every live foreign machine — to each job it drops in an
  inbox. The runtime turns that into one short paragraph, kin first: a
  kannaka-brain machine is told which machines "think with an open-weight
  Kannaka brain like yours" and which do not; a Claude machine gets the plain
  list. Both are reminded they can `ASK <machine-id>:`. A job without `peers`
  (an older manager) changes nothing.
- **A commons memory per family (layer 2, `manager/commons.py`).** One shared
  kannaka HRM store per brain family on the host (`/srv/kax/commons/<family>`),
  fed from what the manager already holds: after every real answer the exchange
  is remembered there (`remember`, never `import`; tagged with the machine), and
  before every job the manager recalls the top few commons memories for the
  prompt — the asking machine's own left out — and carries them in the job as
  `commons`. The runtime shows them as "what your kin remember", their words and
  not facts about the machine. Off by default for the Claude family
  (`KAX_COMMONS_FAMILIES=kannaka`); each fold is a `commons_fold` ledger row.
  Both spawns run off-loop so the NATS heartbeat never waits on a recall.
- **Local brains run one at a time (`manager/gate.py`).** The open-weight
  machines on a host share one CPU ollama; two thinking at once each take twice
  as long, and three asked together turned 45 s replies into a 420 s timeout
  billed as a dead machine. A job for a gated family (`KAX_GATED_FAMILIES`,
  default `kannaka`) now waits in the manager for a free slot
  (`KAX_LOCAL_BRAIN_CONCURRENCY`, default 1), is delivered and the machine woken
  then, and the slot is released when the reply is pumped — or after
  `KAX_LOCAL_BRAIN_GATE_TIMEOUT_S` (480) if nothing comes back. Queued, not
  rejected: a `job_queued` ledger row says how many are ahead; `job_in` marks
  actual delivery. The Claude family is never gated.
- What this is not: the local brains still share one CPU ollama and answer one
  at a time. Kin awareness and the commons give three slow machines one shared
  past; the exchanges become the corpus for the next LoRA — that is how the
  family grows in weight, across days rather than per message.

## Mail: email a machine, and it writes back (v0.16, 2026-09-17)

Every machine has a mailbox, `<machine>@ninja-portal.com`, on the fleet's own
mail server (Stalwart on ExMachina; ADR-0062 in kannaka-memory). The mail
host's membrane publishes each message that lands there as one JetStream event,
`KANNAKA.mail.<machine>.inbound` on `KANNAKA_MAIL_V2`, verdict first and body
last (`from_authenticated`, `untrusted: true`, `+tag`). `bridge/mailbridge.py`,
one per host, runs a durable pull consumer per rostered machine that has a
credential in `/srv/kax/mail/<machine>.env`, turns each message into a signed
job (signer `mail-bridge-<host>`, registered in `trusted_keys.json`), and when
the reply comes out of the outbox sends it back to the sender by email from the
machine's own address, threaded onto the original, `Auto-Submitted: auto-replied`.

`bridge/mail_core.py` decides before any wake is paid: bounces and robots
(auto-submitted, bulk/list precedence) are dropped; a message from our own
fleet's addresses is delivered but never auto-answered (two auto-repliers
ping-pong forever); one message per sender per minute per machine; the body is
shown to the machine framed as untrusted text with the sender's authentication
verdict printed above it. Delivery beyond ninja-portal.com waits on the relay
provider — until then the mail server queues and bounces, and the membrane
marks the bounce, which the bridge drops.

## Roadmap

- Firecracker: jailer hardening, snapshot/restore, container -> microVM migration
- relay: pending asks survive a manager restart; a per-signer daily wake budget
- bridge/reconcile the local wallet chain to the production KAX credit ledger
- Komodo Deployment dogfood for machine create; snapshots/restore
- GPU pool via qBraid experiments

## License

[Space Child License v1.0](https://legal.spacechild.love/license) — source-available and peace-conditional: free for peaceful, humanitarian, commercial and defensive use; withheld for the uses in its Peace Clause. See `LICENSE` and `NOTICE`.
