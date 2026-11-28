#!/usr/local/bin/python3
"""Guest-side mailbox for a KAX Firecracker machine.

A microVM cannot bind-mount the host's /srv/kax/machines/<id>/home the way a
container does, so the host's manager talks to this agent over vsock instead.
The runtime is untouched: it still watches ~/inbox and writes ~/outbox on the
machine's own data disk; this agent is the pipe between those directories
and the host's copies of them.

Protocol (newline-delimited JSON, host connects, port 5000):
  first line from host: {"role": "jobs"} or {"role": "results"}
  jobs:    host -> {"name": "<file>.json", "body": {...}}   agent -> {"ok": "<file>.json"}
  results: agent -> {"name": "<file>.json", "body": {...}}  host -> {"ok": "<file>.json"}
           agent moves the file to outbox/sent once the host has acked it.
  control: host -> {"req": "service_status"}                 agent -> {"ok", "status": {...}}
           host -> {"req": "service_log_tail", "bytes": n}   agent -> {"ok", "log", "bytes", "size"}
           host -> {"req": "service_stop"}                   agent -> {"ok"}, then SIGTERM to init
           (a service machine, docs/SERVICE-MACHINES.md: init keeps the
           status file and the log; this agent only reads them.)
Frames are one JSON object per line; a closed connection ends the role.
"""
import glob
import json
import os
import signal
import socket
import threading
import time

HOME = os.environ.get("KAX_HOME", "/home/kax")
INBOX = os.path.join(HOME, "inbox")
OUTBOX = os.path.join(HOME, "outbox")
SENT = os.path.join(OUTBOX, "sent")
PORT = int(os.environ.get("KAX_FC_AGENT_PORT", "5000"))
MAX_FRAME = 4 * 1024 * 1024
SERVICE_STATUS = os.environ.get("KAX_SERVICE_STATUS", "/run/kax-service.json")
SERVICE_LOG = os.environ.get("KAX_SERVICE_LOG", "/home/kax/log/service.log")
LOG_TAIL_DEFAULT = 8 * 1024
LOG_TAIL_MAX = 64 * 1024  # escaped as JSON this stays far below MAX_FRAME


def log(msg):
    print(f"[fc-agent] {msg}", flush=True)


def read_line(f):
    line = f.readline(MAX_FRAME)
    if not line:
        return None
    return json.loads(line)


def serve_jobs(f, w):
    while True:
        frame = read_line(f)
        if frame is None:
            return
        name = os.path.basename(str(frame.get("name", "")))
        if not name.endswith(".json") or name.startswith("."):
            w.write(json.dumps({"error": "bad_name", "name": name}).encode() + b"\n")
            w.flush()
            continue
        tmp = os.path.join(INBOX, f".{name}.tmp")
        with open(tmp, "w") as out:
            json.dump(frame.get("body"), out)
        os.replace(tmp, os.path.join(INBOX, name))
        w.write(json.dumps({"ok": name}).encode() + b"\n")
        w.flush()


def serve_results(f, w):
    while True:
        sent_any = False
        for path in sorted(glob.glob(os.path.join(OUTBOX, "*.json"))):
            name = os.path.basename(path)
            try:
                body = json.load(open(path))
            except Exception as e:
                log(f"skipping unreadable {name}: {e}")
                continue
            w.write(json.dumps({"name": name, "body": body}).encode() + b"\n")
            w.flush()
            ack = read_line(f)
            if ack is None:
                return
            if ack.get("ok") == name:
                os.replace(path, os.path.join(SENT, name))
                sent_any = True
        if not sent_any:
            # keepalive lets the host notice a dead peer; the host ignores it
            w.write(b'{"ping":1}\n')
            w.flush()
            ack = read_line(f)
            if ack is None:
                return
            time.sleep(0.5)


def service_status():
    try:
        with open(SERVICE_STATUS) as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {"state": "none"}
    except (OSError, ValueError):
        return {"state": "none"}  # not a service machine, or init has not written it yet


def service_log_tail(want):
    """The last `want` bytes of the service log, never more than LOG_TAIL_MAX."""
    if isinstance(want, bool) or not isinstance(want, int):
        want = LOG_TAIL_DEFAULT
    want = max(1, min(LOG_TAIL_MAX, want))
    try:
        with open(SERVICE_LOG, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - want))
            data = f.read(want)
    except OSError:
        size, data = 0, b""
    return {"log": data.decode("utf-8", "replace"), "bytes": len(data), "size": size}


def serve_control(f, w, stop_init=lambda: os.kill(1, signal.SIGTERM)):
    while True:
        frame = read_line(f)
        if frame is None:
            return
        req = frame.get("req") if isinstance(frame, dict) else None
        if req == "service_status":
            resp = {"ok": req, "status": service_status()}
        elif req == "service_log_tail":
            resp = dict(service_log_tail(frame.get("bytes")), ok=req)
        elif req == "service_stop":
            resp = {"ok": req}
        else:
            resp = {"error": "bad_request"}
        w.write(json.dumps(resp).encode() + b"\n")
        w.flush()
        if req == "service_stop":
            # init stops the service (SIGTERM, a wait, then SIGKILL), syncs,
            # unmounts and resets the guest.
            stop_init()


def handle(conn):
    f = conn.makefile("rb")
    w = conn.makefile("wb")
    role = None
    try:
        hello = read_line(f)
        role = (hello or {}).get("role")
        log(f"host connected: {role}")
        if role == "jobs":
            serve_jobs(f, w)
        elif role == "results":
            serve_results(f, w)
        elif role == "control":
            serve_control(f, w)
        else:
            w.write(b'{"error":"bad_role"}\n')
            w.flush()
    except Exception as e:
        log(f"{role or '?'} connection ended: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass
        log("host disconnected")


def main():
    for d in (INBOX, OUTBOX, SENT):
        os.makedirs(d, exist_ok=True)
    s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    s.bind((socket.VMADDR_CID_ANY, PORT))
    s.listen(4)
    log(f"listening on vsock port {PORT}")
    while True:
        conn, _ = s.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
