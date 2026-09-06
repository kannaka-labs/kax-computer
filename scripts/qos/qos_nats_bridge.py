#!/usr/bin/env python3
"""NATS bridge for the QuantumOS microVMs: any agent on the bus can drive a qsh
console by subject, and the instances announce themselves.

  KAX.qos.<name>.cmd     request/reply — payload {"line": "recall a cxt sxt on thx mat"}
                         (or the raw line as text); reply {"name", "line", "reply", "elapsed_s"}
  KAX.qos.<name>.status  every STATUS_EVERY seconds — {"name", "up", "pid", "log_bytes", "ts"}
  KAX.qos.list           request/reply — {"instances": [names with a live socket]}

One process serves every /srv/qos/<name>.sock. Credentials from ~/.kannaka-nats.env
(NATS_USER / NATS_PASSWORD) like the KAX manager. Commands run one at a time per
instance (a serial console has one prompt).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import nats

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qos_serial import send  # noqa: E402

QOS_DIR = Path(os.environ.get("QOS_DIR", "/srv/qos"))
NATS_URL = os.environ.get("KANNAKA_NATS_URL", "nats://swarm.ninja-portal.com:4222")
STATUS_EVERY = int(os.environ.get("QOS_STATUS_EVERY", "60"))
CMD_TIMEOUT = float(os.environ.get("QOS_CMD_TIMEOUT", "30"))
MAX_LINE = 400


def log(msg):
    print(f"[qos-bridge {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def instances() -> list[str]:
    return sorted(p.stem for p in QOS_DIR.glob("*.sock"))


def status_of(name: str) -> dict:
    pid = None
    try:
        pid = int((QOS_DIR / f"{name}.pid").read_text().strip())
    except (OSError, ValueError):
        pass
    up = pid is not None and Path(f"/proc/{pid}").exists()
    log_bytes = (QOS_DIR / f"{name}.log").stat().st_size if (QOS_DIR / f"{name}.log").exists() else 0
    return {"name": name, "up": up, "pid": pid, "log_bytes": log_bytes, "ts": time.time()}


def load_creds() -> tuple[str, str]:
    user, pw = os.environ.get("NATS_USER"), os.environ.get("NATS_PASSWORD")
    envf = Path.home() / ".kannaka-nats.env"
    if (not user or not pw) and envf.exists():
        for line in envf.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                v = v.strip().strip('"').strip("'")
                if k.strip() == "NATS_USER":
                    user = v
                elif k.strip() == "NATS_PASSWORD":
                    pw = v
    if not user or not pw:
        sys.exit("NATS_USER / NATS_PASSWORD missing (env or ~/.kannaka-nats.env)")
    return user, pw


async def main() -> int:
    user, pw = load_creds()
    nc = await nats.connect(NATS_URL, user=user, password=pw, name="qos-bridge",
                            max_reconnect_attempts=-1, reconnect_time_wait=5)
    locks: dict[str, asyncio.Lock] = {}

    async def on_cmd(msg):
        name = msg.subject.split(".")[2]
        try:
            body = json.loads(msg.data.decode())
            line = body.get("line") if isinstance(body, dict) else str(body)
        except ValueError:
            line = msg.data.decode(errors="replace")
        line = (line or "").strip().replace("\r", "")[:MAX_LINE]
        if not line or "\n" in line or name not in instances():
            await msg.respond(json.dumps({"name": name, "error": "bad line or unknown instance", "instances": instances()}).encode())
            return
        lock = locks.setdefault(name, asyncio.Lock())
        t0 = time.time()
        async with lock:
            try:
                reply = await asyncio.get_running_loop().run_in_executor(None, send, name, QOS_DIR, line, CMD_TIMEOUT)
            except Exception as e:  # socket gone mid-command
                reply = f"error: {e}"
        await msg.respond(json.dumps({"name": name, "line": line, "reply": reply, "elapsed_s": round(time.time() - t0, 2)}).encode())
        log(f"{name}: {line[:50]!r} -> {len(reply)} bytes in {time.time() - t0:.1f}s")

    async def on_list(msg):
        await msg.respond(json.dumps({"instances": instances(), "status": [status_of(n) for n in instances()]}).encode())

    await nc.subscribe("KAX.qos.*.cmd", cb=on_cmd)
    await nc.subscribe("KAX.qos.list", cb=on_list)
    log(f"connected {NATS_URL}; instances {instances()}")
    while True:
        for n in instances():
            try:
                await nc.publish(f"KAX.qos.{n}.status", json.dumps(status_of(n)).encode())
            except Exception as e:
                log(f"status publish failed: {e}")
        await asyncio.sleep(STATUS_EVERY)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
