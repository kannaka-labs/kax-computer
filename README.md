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
(Stripe/KAX credits reconcile against this, per the design):

```
job_in{id,signer,bytes} → wake → machine_start → job_out{id,tokens}
→ machine_hibernate{runtime_s}          job_rejected{reason,bytes}
```

`runtime_s` and `tokens` are the two numbers KAX credits price.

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
virtual keys/budgets, v0.4 roster, shipped 2026-08-28.

## Roadmap

- v0.5: ledger → KAX credit debits (hash-chained ledger peg), machine
  suspend on zero balance (electricity model: disk survives)
- Komodo Deployment dogfood for machine create; snapshots/restore
- Firecracker isolation for untrusted tenants; GPU pool via qBraid experiments
