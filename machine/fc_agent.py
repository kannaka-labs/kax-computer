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
Frames are one JSON object per line; a closed connection ends the role.
"""
import glob
import json
import os
import socket
import threading
import time

HOME = os.environ.get("KAX_HOME", "/home/kax")
INBOX = os.path.join(HOME, "inbox")
OUTBOX = os.path.join(HOME, "outbox")
SENT = os.path.join(OUTBOX, "sent")
PORT = int(os.environ.get("KAX_FC_AGENT_PORT", "5000"))
MAX_FRAME = 4 * 1024 * 1024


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
