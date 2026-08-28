# Deployment — current state and bootstrap runbook

## Where this runs today (2026-08-28)

Host **skywave** (`nick-debain1`, 10.30.0.20, Debian 13, 6 cores/16GiB/120GB),
one of two lab VMs on AE0RM's Proxmox behind Cloudflare Zero Trust (org
`ae0rm`) — WARP must be connected to reach it; `ssh debain1`. Control plane
(Komodo core + cloudflared tunnel) is on **groundwave** (10.30.0.10).
⚠ The cloudflared container on groundwave is the only door in.
⚠ No backups on these VMs yet — treat as lab.

## Host layout (`/srv/kax`, owned by `nick`)

```
/srv/kax/
  ledger.jsonl                  # usage ledger (append-only JSONL)
  runtime/runtime.py            # shared machine runtime (mounted ro into machines)
  manager/
    manager.py                  # v0.4 roster manager
    create_machine.py           # onboarding script
    roster.json                 # {"agent001": {}, ...}
    trusted_keys.json           # {"operator-nick": "<ed25519 pub hex>"}
  gateway/
    config.yaml                 # LiteLLM model list (agent-brain -> anthropic haiku)
    gateway.env                 # SECRETS: ANTHROPIC_API_KEY, LITELLM_MASTER_KEY, DATABASE_URL (0600)
    pgdata/                     # kax-pg postgres volume
  machines/<id>/home/           # persistent home per machine -> /home/kax
    inbox[/processed] outbox[/sent] workspace memory
```

## Containers (docker network `kax-net`)

| name | image | notes |
|---|---|---|
| `kax-gateway` | ghcr.io/berriai/litellm:main-stable | `-p 127.0.0.1:4000:4000`, `--config /app/config.yaml`; ⚠ DB-mode boot ~195s |
| `kax-pg` | postgres:16-alpine | no published ports; litellm virtual-key DB |
| `kax-machine-<id>` | python:3.12-slim | `--user <uid>:<gid> --cpus N --memory N --pids-limit 256`, **no restart policy** (stopped = hibernated) |
| `komodo-periphery` | ghcr.io/moghtech/komodo-periphery:2 | outbound ws → groundwave:9120; keys `/srv/komodo/keys` |

## Services

`kax-manager.service` (systemd, User=nick,
`EnvironmentFile=/home/nick/.kannaka-nats.env` for NATS creds, ExecStart
`/home/nick/kax-venv/bin/python /srv/kax/manager/manager.py`). venv needs
`nats-py` + `cryptography`.

`kannaka-swarm.service` — the host's own kannaka fleet node (`skywave`).

## NATS

Swarm bus `nats://swarm.ninja-portal.com:4222`, creds `~/.kannaka-nats.env`
(`NATS_USER`/`NATS_PASSWORD`; source of truth on O1). Subjects:
`KAX.machine.<id>.inbox` / `.outbox`. ⚠ The bus permits anonymous publish —
signed envelopes are the actual gate (unsigned wakes are impossible), but
flooding still costs manager CPU + ledger lines.

## Operator seat

Windows dev box. Ed25519 private key `~/.kannaka/kax-operator.key` (32-byte
hex). `operator/kax_send.py` signs and publishes. To authorize another signer:
add `"name": "<pub hex>"` to `trusted_keys.json` on the host (manager rereads
trusted keys only at start — restart `kax-manager`).

## Bootstrap a fresh host (order matters)

1. docker + user in docker group; `/srv/kax` tree owned by that user;
   `kax-net` docker network.
2. `kax-pg`, then `kax-gateway` with `gateway.env` (wait for
   `/health/liveliness`, ~195s in DB mode).
3. venv with nats-py + cryptography; deploy `manager/`, `runtime/`,
   `trusted_keys.json`, empty `roster.json` (`{}`); install + start
   `systemd/kax-manager.service`.
4. Onboard machines with `create_machine.py` (mints key, creates container,
   updates roster — the live manager picks it up on mtime change).
5. Smoke: `kax_send.py <id> "hello"` from the operator seat; expect a reply on
   `.outbox` in ~5s cold and ledger rows job_in→wake→machine_start→job_out.

## Verified behaviors (don't re-derive)

- Attack battery green: unsigned / tampered / stale-ts / replayed-id all
  rejected without waking; clean signed round trip 2.7–5s.
- Budget 429 after overspend, model scoping 403, per-key spend tracking.
- Hibernate: runtime exits 0 after `KAX_IDLE_SECS` idle; home persists;
  ledger gets `machine_hibernate{runtime_s}`.
