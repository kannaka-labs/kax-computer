"""Commons memory (v0.16, layer 2 of brain families): one shared kannaka HRM
store per brain family on this host, so what one open-weight machine learns,
its kin can recall.

The machines' own stores stay theirs (host_memory.py never reads them, and
this module does not either). The commons is fed from what the MANAGER
already holds in its hands: the prompt it delivered and the reply it pumped
out of the outbox. After every real answer the exchange is remembered into
the family's commons store on the host — `remember`, never `import`, because
import dedupes on an id it then drops — and before every job the manager
recalls the top few commons memories for the prompt and carries them in the
job, where the runtime shows them to the machine as "what your kin remember".

Per host, per family: fc-03/04/05 share one store on debain2 today. A
Claude-family commons is possible (KAX_COMMONS_FAMILIES=kannaka,claude) but
off by default: those machines do not need it and every fold is a subprocess.

Both operations are blocking subprocesses (a `kannaka` spawn, ~1-2 s against
a small store); the manager runs them off-loop with asyncio.to_thread so
neither stalls the NATS heartbeat.
"""
import json
import os
import subprocess

FAMILIES = tuple(f for f in os.environ.get("KAX_COMMONS_FAMILIES", "kannaka").split(",") if f)
TOP_K = int(os.environ.get("KAX_COMMONS_TOP_K", "3"))
IMPORTANCE = os.environ.get("KAX_COMMONS_IMPORTANCE", "0.6")
# Signers whose jobs are not conversation: the nightly sweep asks every
# machine for "OK" — folding that would fill the commons with pings.
SKIP_SIGNERS = frozenset(s for s in os.environ.get("KAX_COMMONS_SKIP_SIGNERS", "fleet-health").split(",") if s)


def knowledge(reply):
    """The part of a reply worth remembering: everything but ASK lines. A
    reply that is only an ASK (the machine deferred to a peer) says nothing
    yet — the peer's answer is the knowledge, and it is folded on its own."""
    lines = [l for l in (reply or "").splitlines() if not l.strip().upper().startswith("ASK ")]
    return "\n".join(lines).strip()


def brain_family(model):
    """Same rule as machine/runtime.py: the open-weight Kannaka brains are one
    family, everything else (Claude through the gateway) is the other."""
    return "kannaka" if (model or "").lower().startswith("kannaka-brain") else "claude"


class Commons:
    def __init__(self, base="/srv/kax", kannaka_bin=None, families=FAMILIES, log=print,
                 top_k=TOP_K, timeout_s=30):
        self.base = base
        self.kannaka_bin = kannaka_bin or [os.path.expanduser("~/.local/bin/kannaka")]
        self.families = tuple(families)
        self.log = log
        self.top_k = top_k
        self.timeout_s = timeout_s

    def store(self, family):
        return os.path.join(self.base, "commons", family)

    def enabled(self, brain):
        return brain_family(brain) in self.families

    # -- writing: after a real answer ----------------------------------------

    def fold(self, mid, brain, prompt, reply, signer=None):
        """Remember one exchange into the family's commons. Returns True when
        a memory was written. Empty or failed replies are not knowledge and
        are not folded (an empty turn remembered teaches silence — the same
        self-poisoning loop the runtime guards against); neither is a health
        ping (SKIP_SIGNERS) nor a reply that only asked a peer."""
        if not self.enabled(brain) or signer in SKIP_SIGNERS:
            return False
        prompt = (prompt or "").strip()
        reply = (reply or "").strip()
        if not prompt or not reply or reply.startswith("[machine error]"):
            return False
        reply = knowledge(reply)
        if not reply:
            return False
        family = brain_family(brain)
        store = self.store(family)
        os.makedirs(store, exist_ok=True)
        text = f"Machine {mid} was asked: {prompt[:300]} | it replied: {reply[:400]}"
        env = dict(os.environ, KANNAKA_DATA_DIR=store)
        try:
            r = subprocess.run(self.kannaka_bin + ["remember", text, "--importance", IMPORTANCE,
                                                   "--category", "commons", "--tags", f"{family},{mid}"],
                               env=env, capture_output=True, text=True, timeout=self.timeout_s)
            if r.returncode != 0:
                self.log(f"[commons] fold failed for {mid}: {r.stderr.strip()[:200]}")
                return False
            return True
        except Exception as e:
            self.log(f"[commons] fold failed for {mid}: {e}")
            return False

    # -- reading: before a job ------------------------------------------------

    def recall(self, mid, brain, prompt):
        """The commons memories that resonate with this prompt, as plain
        strings for the job — a machine's OWN exchanges are left out (it
        already has them), so what comes back is what its kin said."""
        if not self.enabled(brain):
            return []
        prompt = (prompt or "").strip()
        family = brain_family(brain)
        store = self.store(family)
        # Recall against a dir with no store would scaffold one (host_memory
        # learned this with `status`); nothing folded yet means nothing to recall.
        if not prompt or not os.path.isfile(os.path.join(store, "kannaka.hrm")):
            return []
        env = dict(os.environ, KANNAKA_DATA_DIR=store)
        try:
            r = subprocess.run(self.kannaka_bin + ["recall", prompt[:400], "--top-k", str(self.top_k + 2)],
                               env=env, capture_output=True, text=True, timeout=self.timeout_s)
        except Exception as e:
            self.log(f"[commons] recall failed for {mid}: {e}")
            return []
        own = f"Machine {mid} was asked:"
        out = []
        for line in reversed(r.stdout.strip().splitlines()):
            line = line.strip()
            if not line.startswith("["):
                continue
            try:
                mems = json.loads(line)
            except ValueError:
                return []
            for m in mems:
                c = (m.get("content") or "").strip() if isinstance(m, dict) else ""
                if c and not c.startswith(own):
                    out.append(c)
            break
        return out[: self.top_k]
