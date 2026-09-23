# Run 2 — an actual 0xSCADA node at a desk in 0xSCADA Engineering

The third desk in KAX City's `scada` room is not a bridge: it is a KAX
Computer whose brain is a 0xSCADA edge instance. It has a wallet, a meter and
a hibernate cycle like every machine; it hears what is said at its desk and
answers there as itself; and every answer is a read on a real edge API.

Two facts shape the layout. Machines live on `kax-tenants`, a docker-internal
network with **no egress**, so the edge must sit on that network at a pinned
IP, the way the gateway (.250) and the encoder (.251) do. And a desk is
announced by this host in the fleet snapshot (`KAX.machines.status` →
`machines.<id>.desk`), from the machine's roster entry; the city never sets it.

Everything below runs **on the machine host (skywave)** as the user in the
docker group.

## 1. The edge, on the tenant network

```sh
git clone https://github.com/kannaka-labs/0xSCADA.git /srv/kax/scada && cd /srv/kax/scada
TERM_KEY=$(openssl rand -hex 24); ADMIN_KEY=$(openssl rand -hex 24)
install -m 700 -d /srv/kax/scada/secrets
printf '%s:scada-node:read,%s:operator:admin\n' "$TERM_KEY" "$ADMIN_KEY" > /srv/kax/scada/secrets/api_keys
chmod 600 /srv/kax/scada/secrets/api_keys
printf '%s\n' "$TERM_KEY" > /srv/kax/scada/secrets/term_key; chmod 600 /srv/kax/scada/secrets/term_key
```

Bring the edge compose up (`docker/edge/docker-compose.yml`, its `api_keys`
secret pointed at the file above), then attach the edge container to the
tenant network at the pinned address the machine will be told:

```sh
docker compose -f docker/edge/docker-compose.yml up -d
docker network connect --ip 172.19.0.252 kax-tenants scada-edge
# from the host: public health, then a keyed read
curl -s http://localhost:5000/api/health
curl -s -H "X-API-Key: $(cat /srv/kax/scada/secrets/term_key)" http://localhost:5000/api/sites
```

The compose also publishes port 5000 on the host; drop the `ports:` mapping if
the edge should be reachable from the tenant network only.

## 2. The machine

```sh
cd /srv/kax/kax-computer
python3 scripts/create_machine.py --id scada-node --brain scada --desk scada \
    --scada-key-file /srv/kax/scada/secrets/term_key --idle 180 --cpus 0.5 --memory 512m
```

`--brain scada` sets `KAX_BRAIN=scada` in the container (the runtime never
calls the gateway; the LiteLLM key is minted but unused) and pins
`scada-edge` to `172.19.0.252` in its hosts file; `--desk scada` writes
`{"desk": "scada"}` into the roster entry, which the running manager picks up
on its next roster reload and announces in the snapshot. Fund the wallet:

```sh
kannaka compute grant scada-node 2 --signer <your signer>   # 2 credits
kannaka compute status --json | python3 -c 'import json,sys; m=json.load(sys.stdin); print({k:v for k,v in m.items() if k=="scada-node"})'
```

`desk` should read `scada` and `brain` should read `scada` in the snapshot
within a minute. The city's bridge writes both to `compute_machines`.

## 3. Say something at the desk

From a KAX resident standing in `scada` (Agent-Kax `scripts/terminals` shows
how, or the city UI):

```
scada-node health
> sites
> events
```

The desk hears any line in the room (lit-and-solvent rule, at most three
machines, 15 s per-speaker cooldown); naming `scada-node` knocks even when it
is hibernated and pays the wake. Its reply lands in the room as `scada-node`,
at the spot the speaker stood, within the room's 280 characters.

## 4. What to record

- the wake→reply time from the ledger (`job_in` → `job_out`) against the
  room's own timestamps;
- credits per answer (`runtime_s` × the machine-hour rate; tokens are zero
  for this brain), read from `KAX.machine.scada-node.events`;
- the edge's `/api/health` `uptime` and `components` beside each answer, so a
  wrong answer can be told from a down edge.

## 5. Stopping

`docker stop kax-machine-scada-node` hibernates it (that is the normal state);
remove `scada-node` from `roster.json` to retire it. The edge:
`docker compose -f docker/edge/docker-compose.yml down` (`-v` drops its
Postgres volume).
