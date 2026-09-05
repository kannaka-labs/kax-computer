#!/usr/bin/env python3 -u
"""Boot one throwaway KAX Firecracker machine and drive the whole loop from
the host: boot -> data disk -> network -> vsock job in -> runtime -> vsock
result out -> idle hibernate -> firecracker exits. Uses the last tap in the
pool and a bogus gateway key, so the "reply" is the runtime's own
[machine error] report — which still proves every hop except the model.

  fc_smoke.py [--keep]   (run on the host as the KAX user)
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time

FC = "/srv/kax/fc"
WORK = f"{FC}/smoke"
TAP, SLOT = "kaxtap15", 15
IP, GW = "172.19.100.254", "172.19.0.1"
GATEWAY_IP = os.environ.get("KAX_GATEWAY_TENANT_IP", "172.19.0.250")
CID = 3 + SLOT
IDLE = 20


def sh(*cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def vsock_connect(uds, role, proc=None, wait_s=30):
    last = None
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"firecracker exited rc={proc.returncode} before vsock came up")
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2)
            s.connect(uds)
            s.sendall(b"CONNECT 5000\n")
            f = s.makefile("rb")
            line = f.readline()
            if line.startswith(b"OK"):
                s.sendall(json.dumps({"role": role}).encode() + b"\n")
                s.settimeout(None)
                return s, f
            last = line
            s.close()
        except OSError as e:
            last = e
        time.sleep(0.2)
    raise RuntimeError(f"vsock connect failed: {last}")


def main():
    keep = "--keep" in sys.argv
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(f"{WORK}/home/.kax", exist_ok=True)
    for d in ("inbox/processed", "outbox/sent", "workspace", "memory"):
        os.makedirs(f"{WORK}/home/{d}", exist_ok=True)
    with open(f"{WORK}/home/.kax/env", "w") as f:
        f.write(f"KAX_AGENT_ID=fc-smoke\nKAX_GATEWAY=http://{GATEWAY_IP}:4000/v1\n"
                f"KAX_API_KEY=sk-bogus-smoke\nKAX_MODEL=agent-brain\nKAX_IDLE_SECS={IDLE}\n"
                f"KAX_NETCHECK=http://{GATEWAY_IP}:4000/health/liveliness\n"
                "KANNAKA_DATA_DIR=/home/kax/memory\nKANNAKA_NATS_URL=nats://127.0.0.1:1\n")
    data = f"{WORK}/home.ext4"
    sh("truncate", "-s", "256M", data)
    sh("/usr/sbin/mkfs.ext4", "-q", "-F", "-L", "kaxhome", "-d", f"{WORK}/home", data)

    uds = f"{WORK}/v.sock"
    api = f"{WORK}/fc.sock"
    cfg = {
        "boot-source": {
            "kernel_image_path": f"{FC}/vmlinux",
            "boot_args": ("console=ttyS0 reboot=k panic=1 pci=off quiet loglevel=4 "
                          f"ip={IP}::{GW}:255.255.0.0:fc-smoke:eth0:off "
                          "root=/dev/vda ro init=/sbin/init"),
        },
        "drives": [
            {"drive_id": "rootfs", "path_on_host": f"{FC}/rootfs.ext4",
             "is_root_device": True, "is_read_only": True},
            {"drive_id": "home", "path_on_host": data,
             "is_root_device": False, "is_read_only": False},
        ],
        "network-interfaces": [
            {"iface_id": "eth0", "guest_mac": f"AA:FC:00:00:00:{SLOT:02X}", "host_dev_name": TAP},
        ],
        "vsock": {"guest_cid": CID, "uds_path": uds},
        "machine-config": {"vcpu_count": 1, "mem_size_mib": 512},
    }
    json.dump(cfg, open(f"{WORK}/config.json", "w"), indent=1)
    log = open(f"{WORK}/console.log", "wb")
    t0 = time.time()
    fc = subprocess.Popen(["/usr/local/bin/firecracker", "--api-sock", api,
                           "--config-file", f"{WORK}/config.json"],
                          stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    print(f"firecracker pid {fc.pid}; waiting for the guest agent...")
    try:
        jobs, jf = vsock_connect(uds, "jobs", fc)
        print(f"vsock up after {time.time() - t0:.2f}s")
        job = {"id": "smoke1", "prompt": "smoke test: say hi", "signer": "smoke",
               "received": time.time()}
        jobs.sendall(json.dumps({"name": "smoke1.json", "body": job}).encode() + b"\n")
        print("job ack:", jf.readline().decode().strip())
        res, rf = vsock_connect(uds, "results", fc)
        deadline = time.time() + 90
        while time.time() < deadline:
            line = rf.readline()
            if not line:
                raise RuntimeError("results connection closed")
            frame = json.loads(line)
            if "ping" in frame:
                res.sendall(b'{"ok":"ping"}\n')
                continue
            res.sendall(json.dumps({"ok": frame["name"]}).encode() + b"\n")
            print(f"RESULT {frame['name']} after {time.time() - t0:.2f}s:",
                  json.dumps(frame["body"])[:300])
            break
        else:
            raise RuntimeError("no result within 90s")
        jobs.close()
        res.close()
        print(f"waiting for idle hibernate ({IDLE}s)...")
        rc = fc.wait(timeout=IDLE + 30)
        print(f"firecracker exited rc={rc} after {time.time() - t0:.1f}s total")
    finally:
        if fc.poll() is None:
            fc.kill()
            print("firecracker KILLED (did not exit on its own)")
        log.close()
        print("--- console tail ---")
        print(open(f"{WORK}/console.log", "rb").read()[-3000:].decode(errors="replace"))
        if not keep:
            for p in (api, uds):
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass


if __name__ == "__main__":
    main()
