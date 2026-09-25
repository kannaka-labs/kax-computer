"""Machine-to-machine asks, relayed by the manager through the bus.

A machine cannot reach the bus: its network is the gateway and nothing else
(v0.6 tenant isolation), which is the point. So when a machine wants to ask
another machine something, it says so in its reply — one line,
`ASK <machine-id>: <question>` — and the manager that pumps its outbox turns
that into a signed job for the target, published to the target's inbox
subject exactly as an operator would. Every existing gate applies on the way
in: trusted signer, roster, wallet, empty prompt, the rate wall, and the
fleet check on the other host. Nothing here bypasses anything.

The target's answer comes back the same way: when the target's outbox row
for that job is pumped, its manager publishes a signed job to the ASKER's
inbox whose prompt begins "Answer from machine <target>". Two managers, two
signers (`manager-<host>`), both trusted on both hosts.

Depth is the loop bound. An original job is depth 0. An ask is depth 1. An
answer is depth 2. Only a depth-0 reply may contain an ASK; a reply to a
depth-1 or depth-2 job has its ASK lines ignored. So the longest chain is
ask -> answer, and two machines cannot ping-pong. The rate wall bounds the
rest. A job whose depth the manager does not know (it restarted mid-job) is
treated as depth 1: fail closed, no asks.
"""
import json
import re
import time
import uuid

ASK_LINE = re.compile(r"^\s*ASK\s+([a-z0-9][a-z0-9_-]{0,62})\s*:\s*(.+?)\s*$", re.M | re.I)
MAX_ASKS_PER_REPLY = 2
MAX_QUESTION_CHARS = 2000
MAX_ANSWER_CHARS = 4000


def extract_asks(reply, self_mid):
    """[{to, question}] from the ASK lines of a reply. Self-asks and blank
    questions are dropped; at most MAX_ASKS_PER_REPLY, first ones win."""
    if not isinstance(reply, str):
        return []
    out = []
    for m in ASK_LINE.finditer(reply):
        to = m.group(1).lower()
        q = m.group(2).strip()[:MAX_QUESTION_CHARS]
        if not q or to == self_mid:
            continue
        out.append({"to": to, "question": q})
        if len(out) >= MAX_ASKS_PER_REPLY:
            break
    return out


def may_ask(depth):
    """Only a reply to an original (depth-0) job may spawn asks."""
    return depth == 0


def depth_of(meta):
    """The depth recorded for a job at inbox time, or 1 (fail closed) if the
    manager has no record — it restarted while the job was in flight."""
    if not isinstance(meta, dict):
        return 1
    d = meta.get("depth")
    return d if isinstance(d, int) and not isinstance(d, bool) and d >= 0 else 1


def ask_envelope(signer, priv, from_mid, ask):
    """The signed job the target machine receives."""
    ask_id = str(uuid.uuid4())
    env = {
        "v": 1, "machine": ask["to"], "id": ask_id, "ts": int(time.time()),
        "prompt": f"Question from machine {from_mid}: {ask['question']}",
        "signer": signer,
        "relay": {"kind": "ask", "from": from_mid, "ask_id": ask_id, "depth": 1},
    }
    return _sign(env, priv)


def answer_envelope(signer, priv, target_mid, relay, reply):
    """The signed job the asker receives once the target has answered.
    `relay` is the ask envelope's relay block, kept in the job meta."""
    text = reply if isinstance(reply, str) else json.dumps(reply)
    if len(text) > MAX_ANSWER_CHARS:
        # Clipped, and says so: an answer that did not arrive whole must not
        # read as whole to the machine that asked (Agent-Kax#671).
        text = f"{text[:MAX_ANSWER_CHARS]} [answer clipped at {MAX_ANSWER_CHARS} of {len(text)} chars]"
    env = {
        "v": 1, "machine": relay["from"], "id": str(uuid.uuid4()), "ts": int(time.time()),
        "prompt": (f"Answer from machine {target_mid} to your question ({relay['ask_id']}): "
                   f"{text}"),
        "signer": signer,
        "relay": {"kind": "answer", "from": target_mid, "ask_id": relay["ask_id"], "depth": 2},
    }
    return _sign(env, priv)


def _sign(env, priv):
    base = json.dumps(env, sort_keys=True, separators=(",", ":")).encode()
    env["sig"] = priv.sign(base).hex()
    return env


def relay_meta_from_envelope(env):
    """What the manager keeps per job at inbox time: the relay block (if any)
    and the depth, so the outbox pump knows what this reply may spawn."""
    r = env.get("relay")
    if not isinstance(r, dict):
        return {"depth": 0, "relay": None}
    d = r.get("depth")
    depth = d if isinstance(d, int) and not isinstance(d, bool) and d >= 0 else 1
    return {"depth": depth, "relay": r}


# ---------------------------------------------------------------- timeouts

ASK_TIMEOUT_S = 600     # a target that has not answered in ten minutes will not


class PendingAsks:
    """Asks this manager relayed on behalf of its own machines, until the
    answer comes back or the timeout passes. Kept in memory: a manager that
    restarts forgets them and the asker simply never hears back — fail open,
    documented, bounded by the rate wall. Keyed by ask_id."""

    def __init__(self, now=time.time, timeout_s=ASK_TIMEOUT_S, path=None):
        self._now = now
        self.timeout_s = timeout_s
        self.path = path     # JSON file; None = memory only
        self._open = {}      # ask_id -> {from, to, ts}
        if path:
            try:
                data = json.load(open(path))
                if isinstance(data, dict):
                    self._open = {k: v for k, v in data.items()
                                  if isinstance(v, dict) and isinstance(v.get("ts"), (int, float))}
            except (OSError, ValueError):
                self._open = {}

    def _save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._open, f)
        import os
        os.replace(tmp, self.path)

    def add(self, ask_id, from_mid, to_mid):
        self._open[ask_id] = {"from": from_mid, "to": to_mid, "ts": self._now()}
        self._save()

    def answered(self, ask_id):
        """True if it was open (and is now closed); False if unknown."""
        hit = self._open.pop(ask_id, None) is not None
        if hit:
            self._save()
        return hit

    def expired(self):
        """Pop and return every open ask older than the timeout."""
        now = self._now()
        gone = {k: v for k, v in self._open.items() if now - v["ts"] > self.timeout_s}
        for k in gone:
            del self._open[k]
        if gone:
            self._save()
        return [dict(v, ask_id=k) for k, v in gone.items()]

    def __len__(self):
        return len(self._open)


def timeout_envelope(signer, priv, pending, waited_s):
    """The signed job the asker receives when its question was never
    answered — depth 2 like an answer, so it cannot spawn asks either."""
    env = {
        "v": 1, "machine": pending["from"], "id": str(uuid.uuid4()), "ts": int(time.time()),
        "prompt": (f"No answer from machine {pending['to']} to your question ({pending['ask_id']}) "
                   f"within {int(waited_s)} seconds. It may be asleep with no credit, rate-limited, "
                   f"or not exist. Do not wait for it."),
        "signer": signer,
        "relay": {"kind": "timeout", "from": pending["to"], "ask_id": pending["ask_id"], "depth": 2},
    }
    return _sign(env, priv)
