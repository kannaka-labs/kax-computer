# Service machines

A service machine is a KAX Computer whose job is to run one long-lived network
service: a web application, an API, a directory of static files. It is the
third kind of machine, beside the container and the microVM that wake for a
signed message and hibernate again.

First tenants: `plant7-scada` (the 0xSCADA server of the AlarmState plant, one
Node 22 process) and `plant7-esco` (the ESCO Automation Studio workstation, a
directory of static files). Both are worked through at the end.

## What it is, and what it is not

It is a Firecracker microVM, like any `--runtime firecracker` machine: its own
guest kernel, a read-only root filesystem, a private ext4 data disk, a slot
that fixes its tap device, IP and vsock CID, a wallet, and a line in the fleet
snapshot. What differs:

| | ordinary machine | service machine |
|---|---|---|
| runs | `runtime.py`: inbox, LLM, outbox | one command, kept running |
| lifetime | wakes for a job, hibernates when idle | up until stopped or out of credit |
| wake envelopes | answered | refused: `service_machine_has_no_runtime` |
| LLM key | always | only with `--service-llm` |
| billing | runtime charged at hibernate | runtime charged every minute it runs |
| reached | never (it only calls the gateway) | on `127.0.0.1:<host_port>` of its host |
| may open connections | to the gateway | to nothing |
| created by | operator or a signed `machine_create` | the host operator only |

It is not a container, and it cannot be one. A service is reached at a fixed
address behind a host port, and it listens to traffic that comes from outside
its own trust; that needs the slot's stable IP and the KVM boundary, which
only the microVM has. `create_machine.py` refuses `--service` with any other
runtime.

It is not created from the bus. A service machine holds a host port and a
firewall rule that only root on the host can apply, so a `machine_create`
envelope that carries a `service` key is refused
(`service_create_is_operator_only`).

It is not a job runner. Keeping both (a service that also answers wakes) was
not trivial: the runtime and the service would share one disk, one wallet and
one idle rule. A wake addressed to a service machine is refused with a ledger
row; `credit_grant` and `machine_credit` envelopes still land, which is how
its wallet is filled.

## The isolation it has

- **KVM, without the jailer.** The guest runs under Firecracker started
  directly by the manager's user. The jailer (chroot, cgroups, seccomp around
  the VMM process itself) is still on the roadmap, as for every microVM here.
  A guest that escaped Firecracker would be that user on the host.
- **No egress.** The tenant network is docker-internal, and on top of that
  `kax-fc-net` hooks a chain first in INPUT, FORWARD and DOCKER-USER that,
  for each service machine's tap, drops any packet that claims a source
  address other than the slot's own, accepts replies to connections the host
  opened, and drops everything else. The guest cannot reach the host's other
  ports, another machine, the encoder relay, or the gateway. With
  `--service-llm` one more rule admits new TCP connections to the gateway and
  nothing else. Rules match the tap, which a guest cannot forge. IPv6 from a
  service tap is dropped outright.
- **Fail closed.** `kax-fc-net` writes `/run/kax-fc-net.state` after the rules
  are in place. The manager does not start a service machine whose tap is not
  listed there with the mode its roster entry asks for
  (`firewall_not_applied` in `service_ctl.py status`), and stops one that is
  running if the listing goes away.
- **Inbound on loopback only.** The manager listens on
  `127.0.0.1:<host_port>` and relays TCP to the guest. Nothing in this repo
  listens on any other address. Publishing it further is a separate act by
  the operator (below).
- **An unprivileged process in the guest.** The service runs as uid/gid 10001
  with no supplementary groups, in its own session, with a clean environment.
  The root filesystem is read-only and has no setuid binaries; the data disk
  is mounted `nosuid,nodev`. The application directory and the env file are
  root's; the service can read the first and not the second.
- **What is shared.** The guest kernel image and the rootfs image are shared
  read-only with other machines. The layer-2 bridge is shared with every
  tenant: the rules above stop a service guest from talking IP to anyone, but
  like any guest on that bridge it can still send ARP. The anti-spoof rule
  means it cannot finish a handshake under another address; it could still
  disrupt a neighbour's ARP cache. That is true of every microVM on the host
  today and is not made worse by this kind.

## The pieces

| file | role |
|---|---|
| `manager/service.py` | roster block, supervisor, billing arithmetic, forwarder, health, public status |
| `manager/manager.py` | runs the supervisor and forwarder on its loop; snapshot; refusals |
| `machine/fc_init.py` | PID 1: with `KAX_SERVICE_CMD` set, supervises the service instead of the runtime |
| `machine/fc_agent.py` | vsock agent: `service_status`, `service_log_tail`, `service_stop` |
| `machine/services/<name>/Dockerfile` | what a named rootfs image contains |
| `machine/services/static_server.py` | dependency-free static file server, in every service image |
| `scripts/fc_build_service_rootfs.sh` | build a named rootfs image |
| `scripts/create_machine.py --service` | create one (stopped) and record it in the roster |
| `scripts/service_install.sh` | put an application, env, or one file on its data disk |
| `scripts/service_ctl.py` | stop, start, status, logs |
| `scripts/fc_service_firewall.py` | generate the firewall rules from the roster (installed as `kax-fc-service-rules`) |
| `scripts/fc_host_setup.sh` | installs the above into `kax-fc-net` |

## The roster entry

```json
"plant7-scada": {
 "runtime": "firecracker", "slot": 3, "vcpus": 1, "mem_mib": 768,
 "service": {
  "name": "plant7-scada",
  "cmd": ["/usr/local/bin/node", "app/dist/index.js"],
  "port": 5000,
  "host_port": 18003,
  "image": "node22",
  "health": "/api/health",
  "llm": false,
  "stopped": true
 }
}
```

`host_port` defaults to 18000 + slot. `image` is `null` for the shared machine
rootfs. `stopped` is the operator's mark: present and true, the manager keeps
the machine down; absent, it keeps it up. `cmd` is recorded for the reader;
the copy the guest runs is `KAX_SERVICE_CMD` in the env file on its data disk.
`health` may be edited in the roster by hand (the manager re-reads the file
when it changes); nothing else in the block should be.

## Images: software in the image, application on the disk

The base rootfs has Python and the kannaka binary and no Node. A service that
needs more gets a named image, built from `machine/services/<name>/Dockerfile`:

```sh
bash scripts/fc_build_service_rootfs.sh node22     # -> /srv/kax/fc/services/node22.ext4
bash scripts/fc_build_service_rootfs.sh static     # -> /srv/kax/fc/services/static.ext4
```

It needs docker and no root, like `fc_build_rootfs.sh`. An image must provide
`/usr/local/bin/python3` (init and the agent run on it); the script adds
`/sbin/init`, the agent and `/usr/local/bin/static_server.py`. There is no
ENTRYPOINT and no tini: `fc_init.py` is PID 1.

The application is **not** baked into the image. It is shipped on the data
disk, under `app/`, by `service_install.sh`. One way, chosen because one image
then serves many machines, an application update never rebuilds or re-points a
rootfs, the image holds nothing private, and the previous application stays
on the disk as `app.prev/` for a hand rollback. The cost is that the bundle
must be built for the image it will run on: for `node22` that is Debian
bookworm, glibc, x86_64, Node 22, so `node_modules` with native addons must be
installed or rebuilt in `node:22-bookworm-slim` on x86_64, not on a laptop.

The data disk, as the guest sees it at `/home/kax` (the service's working
directory and HOME):

```
/home/kax/            root:10001, mode 1775: the service may create here, not rename root's entries
  .kax/env            root, 0600: KAX_* lines for init, every other line for the service
  app/                root, read-only to the service: what service_install.sh unpacked
  app.prev/           the application before the last install
  data/               the service's own: databases, uploads
  log/service.log     root: stdout and stderr, 8 MiB, one older file kept as service.log.1
```

## Create

On the machine host, as the manager's user:

```sh
python3 scripts/create_machine.py --id <id> --runtime firecracker --service \
    --service-cmd '<JSON argv array, or a string>' --service-port <n> \
    [--service-image <name>] [--service-health <path>] [--service-name <name>] \
    [--service-host-port <n>] [--service-env-file <file>] [--service-llm] \
    [--cpus 1] [--memory 1g] [--disk 2G]
sudo systemctl restart kax-fc-net     # applies the firewall rules for the new tap
```

The command is an argv list. A string is split shell-style and never run by a
shell. Relative paths resolve in `/home/kax`. The port must be 1024 or above:
the service is not root. The machine is created **stopped** and without an LLM
key. The env file is `KEY=VALUE` lines; names starting `KAX_SERVICE_` are
reserved.

The service's environment is exactly: `PATH=/usr/local/bin:/usr/bin:/bin`,
`USER`, `LOGNAME`, `HOME=/home/kax`, and every line of the env file except
`KAX_SERVICE_*`. Nothing else is inherited.

## Install an application

The machine must be stopped. `service_install.sh` runs as root because it
loop-mounts the disk image; it takes a lock the manager honours, and refuses a
machine that is running or not marked stopped.

```sh
python3 scripts/service_ctl.py stop <id>
sudo bash scripts/service_install.sh <id> <app.tar.gz>              # -> app/
sudo bash scripts/service_install.sh <id> --env <file>              # replace the service's variables
sudo bash scripts/service_install.sh <id> --put <file> <path>       # one file, 0640 root:service
```

The tarball's top level becomes `app/`. It may hold files, directories and
symlinks; a hard link, a device, an absolute path, a `..` component or more
bytes than the disk has free is refused before anything is written. Files are
installed root-owned with setuid bits and group/other write removed. `--env`
keeps the `KAX_*` lines written at create time and replaces the rest; the
copy of the env file under `/srv/kax/machines/<id>/home/.kax/` is the
create-time original and is not updated.

## Start, look, stop

```sh
python3 scripts/service_ctl.py start  <id>
python3 scripts/service_ctl.py status <id>
python3 scripts/service_ctl.py logs   <id> [--bytes 20000]
python3 scripts/service_ctl.py stop   <id>
```

`start` and `stop` edit the `stopped` mark in the roster, the control file the
manager already re-reads on change; they need no bus and no signing key. The
manager acts on its next pass (two seconds). A stop is clean: Ctrl-Alt-Del to
the guest, init sends the service's process group SIGTERM, waits up to 10 s,
kills what is left, syncs, unmounts and resets; the host kills the VM only if
that takes more than 15 s.

`status` prints what the roster wants, whether the VM is up, what the guest
says about the service process, the health GET, the wallet, the loopback
address, and whether the firewall rules for its tap are applied. `logs` asks
the guest for the tail (64 KiB at most); when the VM is down it reads the log
off the disk image with `debugfs`, without mounting it.

In the guest, init restarts the service when it exits: after a second if it
had run for a minute or more, after 2, 4, 8 and 16 s if it keeps dying
sooner. The fifth quick failure in a row is the last: the state becomes
`failed`, the snapshot says `up: false`, and the VM **stays up, and billed,**
so the log can be read. Stop and start it to try again.

On the host, the manager restarts a VM that exits on its own: after 5 s, then
10, 20, up to 300, forgetting the count once it has stayed up two minutes.

The reasons a service machine is down, as `status` and the manager's log give
them: `stopped_by_operator`, `insufficient_balance`, `firewall_not_applied`,
`install_in_progress`, `restart_backoff`.

## Publish

The forwarder binds `127.0.0.1` only. To publish a service, put a reverse
proxy the operator already trusts in front of that port; exposure beyond the
host (skywave is reachable only through tunnels) is that proxy's and that
tunnel's business and is outside this repo. With nginx on the same host, or
on the far end of a tunnel that lands on the host's loopback, declare
`upstream plant7_scada { server 127.0.0.1:18003; }` and, inside the `server`
block for the public name, `location /scada/ { proxy_pass http://plant7_scada;
proxy_http_version 1.1; proxy_set_header Host $host; proxy_set_header
X-Forwarded-For $proxy_add_x_forwarded_for; proxy_set_header X-Forwarded-Proto
$scheme; proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection
$connection_upgrade; proxy_read_timeout 3600s; }`, with `map $http_upgrade
$connection_upgrade { default upgrade; '' close; }` in the `http` block. The
`Upgrade` and `Connection` pair is what lets a WebSocket through, and the long
read timeout keeps an idle one open. `proxy_pass` has no path, so the request
path reaches the service unchanged: the service must itself serve under
`/scada/` (`BASE_PATH`), and a static service under its `STATIC_PREFIX`.

## Billing

A service machine pays the same price per machine-hour as any machine
(`runtime_credits_per_hour` in `pricing.json`, 0.5 by default), from its own
wallet. The difference is when: an ordinary machine is charged once, when it
hibernates; a service machine never hibernates, so it is charged every 60 s
while its VM runs, and for the remainder when it stops. The row is the one a
hibernate writes, so the hash chain, `verify_chain.py` and the city's mirror
see nothing new:

```json
{"ts": 1795900060.412, "machine": "plant7-scada", "host": "skywave", "event": "debit",
 "reason": "runtime", "minor": -8333, "balance_minor": 4991667, "runtime_s": 60.0,
 "chain": "<sha256 hex>"}
```

At the default price that is 8,333 minor units a minute, 0.5 credits an hour,
12 credits a day, for each service machine, whether or not anyone is using it.

The time already charged is kept in `manager/service_billing.json` and written
before the debit it covers. A manager that restarts while the VM runs charges
the gap in one row and never the same second twice; one that dies between the
write and the debit loses that one charge. A VM found dead when the manager
starts is not charged for the unknown stretch before it died.

When the wallet reaches zero the manager stops the machine and logs
`machine_suspended`, as for any machine; the disk survives. A signed top-up
(`kax_send.py <id> --grant N`, or a `machine_credit`) makes the balance
positive and the manager starts it again on its next pass.

## Status

The 60 s snapshot on `KAX.machines.status` gains two keys, for service
machines only:

```json
"plant7-scada": {
 "running": true, "balance_minor": 4991667, "jobs_served": 0, "brain": null, "desk": null,
 "kind": "service",
 "service": {"name": "plant7-scada", "port": 5000, "up": true, "since": 1795899801.2,
             "restarts": 0, "health": {"ok": true, "ms": 4}}
}
```

`up` is whether the service process is running in the guest, `since` when it
started, `restarts` how often init restarted it since boot plus how often the
manager restarted the VM since the manager started. `health` is one HTTP GET
of the configured path through the forwarder with a 2 s timeout (`ok` for a
2xx or 3xx), or `null` with no path configured or the machine down. `port` is
the guest's port. No address and no host port appear: the snapshot is public.

The five existing keys are unchanged, so a consumer that picks fields by name
sees an ordinary machine that is running and has served no jobs. That is what
the city's mirror does (`Agent-Kax`, `constellationBridge.ts`, as read in a
checkout on 2026-11-28: it takes `running`, `balance_minor`, `jobs_served`,
`brain`, `desk` by name and ignores the rest), and what `manager/fleet.py` does on other hosts, which also leaves
service machines out of the peers a machine can `ASK`. The nightly
`fleet_health.py` skips them.

## Worked example: plant7-scada

The 0xSCADA server: one Node 22 process, production build, HTTP and WebSocket
on one port, a SQLite file, 300 to 500 MB of memory, no egress. The bundle
(built `dist` and production `node_modules` for x86_64 bookworm) comes from
the application's own build; the entry point is whatever that bundle starts
with, shown here as `app/dist/index.js`.

`scada.env` (names; set the values for the deployment):

```
PORT=5000
HOST=0.0.0.0
NODE_ENV=production
SCADA_PROFILE=plant
BASE_PATH=/scada
FRAME_ANCESTORS=<the origins allowed to frame it>
PLANT_PUBLIC_READ=<as the game requires>
API_KEYS=<key:name:scope+scope,...>
TRUST_PROXY=1
SQLITE_DATABASE_PATH=/home/kax/data/scada.db
NATS_URL=nats://127.0.0.1:1
```

`NATS_URL` is set on purpose to an address nothing answers on. The
application's default is a live bus, and although the firewall would drop the
attempt, a service that never tries is better than one that is stopped from
succeeding. `HOST=0.0.0.0` is right inside the guest: the only way to that
port is the manager's forwarder.

```sh
bash scripts/fc_build_service_rootfs.sh node22
python3 scripts/create_machine.py --id plant7-scada --runtime firecracker --service \
    --service-image node22 \
    --service-cmd '["/bin/sh","-c","cd /home/kax/app && exec /usr/local/bin/node dist/server/index.cjs"]' \
    --service-port 5000 --service-health /healthz --service-env-file scada.env \
    --memory 768m --disk 4G
sudo systemctl restart kax-fc-net
sudo bash scripts/service_install.sh plant7-scada scada-bundle.tar.gz
# fund its wallet from the operator seat: kax_send.py plant7-scada --grant <credits>
python3 scripts/service_ctl.py start plant7-scada
python3 scripts/service_ctl.py status plant7-scada
```

What the first real run on skywave (2026-11-28) settled:

- The service starts in `/home/kax`, one directory above `app/`. 0xSCADA looks
  for its built client under the working directory, so the command changes
  into `app/` first. The command is fixed at create time (`KAX_SERVICE_CMD`);
  `service_install.sh --env` cannot change it.
- 0xSCADA takes its keys from `API_KEYS` in the environment; it has no key
  file option.
- Build the bundle in `node:22-bookworm` and run
  `npm rebuild sqlite3 --build-from-source` after `npm ci --omit=dev`: the
  prebuilt `sqlite3` binary needs glibc 2.38 and the image has 2.36.
- Pack it with `tar --hard-dereference`: npm leaves hard links in
  `node_modules`, and `service_install.sh` refuses a tarball that has one.
- `/healthz` is answered outside the base path and without a key.

The health path must be one the server answers 2xx on without a key; check it
with `curl` against the loopback port once it is up and correct the roster if
it differs.

## Worked example: plant7-esco

The ESCO Automation Studio workstation is a directory of static files. It
needs no Node: `static_server.py` serves `app/` under a URL prefix, GET and
HEAD only, with no directory listing and no way out of the root.

`esco.env`:

```
PORT=8080
HOST=0.0.0.0
STATIC_ROOT=app
STATIC_PREFIX=/esco/
```

```sh
bash scripts/fc_build_service_rootfs.sh static
python3 scripts/create_machine.py --id plant7-esco --runtime firecracker --service \
    --service-image static \
    --service-cmd '["/usr/local/bin/python3","/usr/local/bin/static_server.py"]' \
    --service-port 8080 --service-health /esco/ --service-env-file esco.env \
    --memory 256m --disk 512M
sudo systemctl restart kax-fc-net
sudo bash scripts/service_install.sh plant7-esco esco-static.tar.gz    # index.html at the tarball's top level
python3 scripts/service_ctl.py start plant7-esco
```

HTML is sent `Cache-Control: no-cache` (an update shows at once), everything
else `public, max-age=3600` with an ETag. Range requests are not supported.

## What was and was not verified

Verified by unit tests with fakes (`tests/test_service_*.py`,
`tests/test_static_server.py`), and by running the guest's process
supervision, the drop to the service uid, the disk ownership pass and
`service_install.sh` for real in a root Linux shell against a scratch ext4
image. Not verified, because it needs KVM, Firecracker, docker or root on the
host: a service machine actually booting, the image builds, the vsock control
role end to end, the forwarder reaching a guest across the tenant bridge, and
the iptables rules. The pull request that added this kind lists them by risk.
