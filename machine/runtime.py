"""KAX Machine runtime v0.6 — runs inside the agent's container.

Watches ~/inbox for job files, recalls relevant memories from the machine's
local kannaka HRM store, thinks via the KAX gateway (OpenAI-compatible),
remembers the exchange, writes results to ~/outbox, and hibernates (exits)
after sitting idle. Memory lives in ~/memory and survives hibernation.
Kannaka is optional: if the binary is missing, the machine still thinks.
"""
import glob
import json
import os
import subprocess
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


def kannaka_cli(args, timeout=30):
    """Run the local kannaka binary; returns stdout or '' (memory is optional)."""
    try:
        r = subprocess.run(["kannaka"] + args, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def recall_context(prompt):
    out = kannaka_cli(["recall", prompt[:400], "--top-k", "3"])
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if line.startswith("["):
            try:
                mems = json.loads(line)
                return "\n".join(f"- {m['content']}" for m in mems if m.get("content"))
            except Exception:
                return ""
    return ""


def remember(prompt, reply):
    kannaka_cli(["remember",
                 f"I was asked: {prompt[:300]} | I replied: {reply[:300]}",
                 "--importance", "0.6"])


def think(prompt):
    system = (f"You are {AGENT}, an autonomous agent living in a KAX Computer. "
              "Unlike a stateless assistant, you DO have persistent memory: a local "
              "holographic (kannaka HRM) store in your machine's home directory that "
              "survives hibernation. Trust it. Be concise.")
    memories = recall_context(prompt)
    if memories:
        system += "\n\nRelevant memories recalled for this job:\n" + memories
    body = json.dumps({
        "model": MODEL,
        "max_tokens": 512,
        "messages": [
            {"role": "system", "content": system},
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
                remember(job.get("prompt", ""), reply)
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
