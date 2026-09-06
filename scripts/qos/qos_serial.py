#!/usr/bin/env python3
"""Supervise one QuantumOS microVM on Firecracker and expose its serial console
as a Unix socket -- the seam a KAX backend (or an operator) drives qsh through.

  qos_serial.py --name qos-01 --config /srv/qos/qos-01.json [--dir /srv/qos]

Runs `firecracker --no-api --config-file <config>` with the guest's COM1 on the
child's stdio. Everything the guest prints goes to <dir>/<name>.log and to every
connected client; every byte a client sends goes to the guest. One prompt per
line: send "recall a cxt sxt on thx mat\\n" and read until the next "qsh>".

  qos_serial.py --name qos-01 --send "imprint a cat sat on the mat"   # client mode

Firecracker 1.16 has serial_out_path but no serial input path, so stdin is the
only way into COM1; this process is what keeps that pipe open for the microVM's
lifetime. Exits when Firecracker exits (guest halt or kill).
"""
from __future__ import annotations

import argparse
import os
import re
import select
import socket
import subprocess
import sys
import time
from pathlib import Path

PROMPT = re.compile(rb"qsh\x1b\[90m> \x1b\[0m|qsh> ")


def serve(name: str, config: Path, d: Path, firecracker: str) -> int:
    d.mkdir(parents=True, exist_ok=True)
    sock_path, log_path = d / f"{name}.sock", d / f"{name}.log"
    if sock_path.exists():
        sock_path.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    os.chmod(sock_path, 0o660)
    srv.listen(8)
    srv.setblocking(False)
    log = open(log_path, "ab", buffering=0)
    vm = subprocess.Popen([firecracker, "--no-api", "--config-file", str(config)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    (d / f"{name}.pid").write_text(str(vm.pid))
    clients: list[socket.socket] = []
    log.write(f"\n=== {name} started {time.strftime('%Y-%m-%dT%H:%M:%S')} firecracker pid {vm.pid}\n".encode())
    try:
        while vm.poll() is None:
            rl, _, _ = select.select([srv, vm.stdout] + clients, [], [], 1.0)
            for r in rl:
                if r is srv:
                    c, _ = srv.accept()
                    c.setblocking(False)
                    clients.append(c)
                elif r is vm.stdout:
                    data = os.read(vm.stdout.fileno(), 65536)
                    if not data:
                        break
                    log.write(data)
                    for c in list(clients):
                        try:
                            c.sendall(data)
                        except OSError:
                            clients.remove(c)
                            c.close()
                else:
                    try:
                        data = r.recv(4096)
                    except OSError:
                        data = b""
                    if not data:
                        clients.remove(r)
                        r.close()
                        continue
                    vm.stdin.write(data)
                    vm.stdin.flush()
    finally:
        rc = vm.poll()
        if rc is None:
            vm.terminate()
            try:
                vm.wait(10)
            except subprocess.TimeoutExpired:
                vm.kill()
        log.write(f"\n=== {name} exited rc={vm.returncode} {time.strftime('%Y-%m-%dT%H:%M:%S')}\n".encode())
        for c in clients:
            c.close()
        srv.close()
        sock_path.unlink(missing_ok=True)
        (d / f"{name}.pid").unlink(missing_ok=True)
    return vm.returncode or 0


def send(name: str, d: Path, line: str, timeout: float) -> str:
    """Client: write one command line, return everything up to the next prompt."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(d / f"{name}.sock"))
    s.settimeout(0.5)
    # drain anything pending, then send
    try:
        while s.recv(65536):
            pass
    except socket.timeout:
        pass
    s.sendall((line.rstrip("\n") + "\n").encode())
    buf, t0 = b"", time.time()
    while time.time() - t0 < timeout:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk
        if PROMPT.search(buf[-64:]):
            break
    s.close()
    text = re.sub(rb"\x1b\[[0-9;]*m", b"", buf).decode(errors="replace")
    return text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", required=True)
    ap.add_argument("--config", help="Firecracker JSON (server mode)")
    ap.add_argument("--dir", default=os.environ.get("QOS_DIR", "/srv/qos"))
    ap.add_argument("--firecracker", default=os.environ.get("FIRECRACKER_BIN", "firecracker"))
    ap.add_argument("--send", help="client mode: one qsh command line")
    ap.add_argument("--timeout", type=float, default=30.0)
    a = ap.parse_args(argv)
    if a.send is not None:
        out = send(a.name, Path(a.dir), a.send, a.timeout)
        sys.stdout.write(out)
        return 0
    if not a.config:
        ap.error("--config is required in server mode")
    return serve(a.name, Path(a.config), Path(a.dir), a.firecracker)


if __name__ == "__main__":
    sys.exit(main())
