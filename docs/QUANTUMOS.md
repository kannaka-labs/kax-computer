# QuantumOS microVMs on the KAX host

Two QuantumOS instances run on debain2 as Firecracker microVMs (2026-09-06), booted
through the PVH entry added in flaukowski/QuantumOS PR #234. They still have no vsock
and no virtio, so the manager's mailbox cannot reach them. What they have is a serial
console, and `scripts/qos/qos_serial.py` turns that into a Unix socket per instance.

**They ARE KAX machines now** (`manager/qos_backend.py`): the `quantumos` runtime kind
drives that socket directly. Because there is no agent inside the guest to read an
inbox, the manager does the round trip itself — one qsh line in, bytes to the next
prompt out — and writes the reply into the machine's `outbox`, from which the ordinary
pump returns it to NATS. From `outbox` onward a QuantumOS machine is indistinguishable
from a container, which is why nothing downstream needed to change.

Roster entry: `"<id>": {"runtime": "quantumos", "instance": "qos-01"}`.

```
/srv/qos/kernel.elf         ELF64 kernel with the PVH note (build/x86_64/kernel.elf)
/srv/qos/qos-01.json        Firecracker config (1 vCPU, 128 MiB, no drives, logger=Error)
/srv/qos/qos-01.sock        serial console (qsh) — clients read/write raw bytes
/srv/qos/qos-01.log         everything the guest printed
systemd: quantumos@qos-01   ExecStart=qos_serial.py --name qos-01 --config ... (Restart=on-failure)
```

Drive a shell command and read up to the next prompt:

```sh
python3 /srv/qos/qos_serial.py --name qos-01 --send "imprint the field remembers qos-01"
python3 /srv/qos/qos_serial.py --name qos-01 --send "recall thx fjeld remxmbers qos-01"
# FIELD: winner="the field remembers qos-01" slot=0 score=16148 n=1
```

## Over the bus

`scripts/qos/qos_nats_bridge.py` (`qos-bridge.service`, kax-venv, creds from `~/.kannaka-nats.env`)
serves every socket in `/srv/qos`:

```
KAX.qos.<name>.cmd      request/reply {"line": "<qsh line>"} -> {"name","line","reply","elapsed_s"}
KAX.qos.<name>.status   every 60 s {"name","up","pid","log_bytes","ts"}
KAX.qos.list            request/reply -> {"instances": [...], "status": [...]}
```

Measured 2026-09-06 from debain2: imprint/recall round trips of 0.6-0.8 s per command on both
instances. Commands are serialised per instance (one prompt per console); a line is capped at
400 bytes and may not contain a newline.

## Where this goes

- ~~A `quantumos` runtime kind in the manager~~ — **done**, see above. The field
  (`imprint`/`recall`) as a second, phase-preserving memory backend for the HRM-native
  inference experiments (kannaka-grid spec, sub-project 7) is the next step on top of it.
- Networking/storage inside Firecracker need virtio-mmio drivers in QuantumOS (it has
  rtl8139 and ATA, both PCI/legacy, which Firecracker does not emulate). A driver is
  proposed in kannaka-labs/QuantumOS#237 on top of the netdev seam in #236; until it is
  verified, the serial console remains the only way in, which is what this backend uses.
