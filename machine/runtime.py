"""KAX Machine runtime v0.1 — runs inside the agent's container.

Watches ~/inbox for job files, thinks via the KAX gateway (OpenAI-compatible),
writes results to ~/outbox, and hibernates (exits) after sitting idle.
"""
import glob
import json
import os
import time
import urllib.request

HOME = os.environ.get("KAX_HOME", "/home/kax")
GATEWAY = os.environ["KAX_GATEWAY"].rstrip("/")
API_KEY = os.environ["KAX_API_KEY"]
MODEL = os.environ.get("KAX_MODEL", "agent-brain")
AGENT = os.environ.get("KAX_AGENT_ID", "agent001")
IDLE_SECS = int(os.environ.get("KAX_IDLE_SECS", "600"))

INBOX = os.path.join(HOME, "inbox")
PROCESSED = os.path.join(INBOX, "processed")
OUTBOX = os.path.join(HOME, "outbox")
for d in (INBOX, PROCESSED, OUTBOX, os.path.join(HOME, "workspace"), os.path.join(HOME, "memory")):
    os.makedirs(d, exist_ok=True)


def think(prompt):
    body = json.dumps({
        "model": MODEL,
        "max_tokens": 512,
        "messages": [
            {"role": "system", "content": f"You are {AGENT}, an autonomous agent living in a KAX Computer. Be concise."},
            {"role": "user", "content": prompt},
        ],
    }).encode()
    req = urllib.request.Request(
        GATEWAY + "/chat/completions", data=body,
        headers={"Authorization": "Bearer " + API_KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    return d["choices"][0]["message"]["content"], d.get("usage", {})


def main():
    print(f"[runtime] {AGENT} awake; watching {INBOX}", flush=True)
    deadline = time.time() + IDLE_SECS
    while True:
        jobs = sorted(glob.glob(os.path.join(INBOX, "*.json")))
        for path in jobs:
            try:
                job = json.load(open(path))
                jid = job.get("id") or os.path.basename(path)[:-5]
                t0 = time.time()
                reply, usage = think(job.get("prompt", ""))
                out = {"id": jid, "agent": AGENT, "reply": reply, "usage": usage,
                       "elapsed_s": round(time.time() - t0, 2)}
                tmp = os.path.join(OUTBOX, f".{jid}.tmp")
                json.dump(out, open(tmp, "w"))
                os.replace(tmp, os.path.join(OUTBOX, f"{jid}.json"))
                os.replace(path, os.path.join(PROCESSED, os.path.basename(path)))
                print(f"[runtime] job {jid} done ({out['elapsed_s']}s)", flush=True)
            except Exception as e:
                print(f"[runtime] job {path} failed: {e}", flush=True)
                os.replace(path, path + ".failed")
            deadline = time.time() + IDLE_SECS
        if time.time() > deadline:
            print(f"[runtime] idle {IDLE_SECS}s — hibernating", flush=True)
            return
        time.sleep(2)


if __name__ == "__main__":
    main()
