"""KAX Machine runtime v0.8 — runs inside the agent's container or microVM.

Watches ~/inbox for job files, recalls relevant memories from the machine's
local kannaka HRM store, thinks via the KAX gateway (OpenAI-compatible),
remembers the exchange, writes results to ~/outbox, and hibernates (exits)
after sitting idle. Memory lives in ~/memory and survives hibernation.
Kannaka is optional: if the binary is missing, the machine still thinks.
"""
import glob
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

HOME = os.environ.get("KAX_HOME", "/home/kax")
GATEWAY = os.environ["KAX_GATEWAY"].rstrip("/")
API_KEY = os.environ["KAX_API_KEY"]
MODEL = os.environ.get("KAX_MODEL", "agent-brain")
# A machine whose brain is not a model: KAX_BRAIN=scada answers from a
# 0xSCADA edge instance (KAX_SCADA_URL, KAX_SCADA_API_KEY) and never calls
# the gateway. It is the third desk in 0xSCADA Engineering (Agent-Kax Run 2):
# an actual node with a wallet, a meter and a hibernate cycle.
BRAIN = os.environ.get("KAX_BRAIN", "").strip().lower()
SCADA_URL = os.environ.get("KAX_SCADA_URL", "http://scada-edge:5000").rstrip("/")
SCADA_KEY = os.environ.get("KAX_SCADA_API_KEY", "")
SCADA_VERBS = {
    "health": "/api/health", "sites": "/api/sites", "events": "/api/events?limit=5",
    "assets": "/api/assets", "alarms": "/api/alarms", "nodes": "/api/nodes",
    "chain": "/api/blockchain/status",
}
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


RECALL_TOP_K = int(os.environ.get("KAX_RECALL_TOP_K", "5"))


def when_label(age_hours, now=None):
    """When a memory was recorded, from recall's age_hours, as an absolute UTC
    stamp the model can compare ("2026-09-16 21:40Z"); 'undated' when unknown."""
    if not isinstance(age_hours, (int, float)) or age_hours < 0:
        return "undated"
    t = (now if now is not None else time.time()) - float(age_hours) * 3600.0
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t))


def recall_lines(mems, now=None):
    """Recalled memories as prompt lines: oldest first, each with when it was
    recorded, undated ones last. The memory benchmark's answer stage
    (kannaka-bench phase 2, 2026-09-17) lost half of its retrieval hits with
    excerpts shown unordered and undated — the model picked the older of two
    conflicting facts. Time order plus a latest-wins rule (see think()) is
    what fixed it there; this is the same shape for the machines."""
    rows = []
    for m in mems:
        c = (m.get("content") or "").strip()
        if not c:
            continue
        if is_kannaka_brain(MODEL) and " | I replied:" in c:
            # Her own earlier reply must never sit in context as text: the
            # adapter copies it verbatim (fc-04 echoed one bad paragraph three
            # times). The HRM keeps the full exchange; the prompt gets only
            # what was asked, as a fact about the past.
            c = "Earlier " + c.split(" | I replied:")[0].replace("I was asked:", "I was asked about:")
        age = m.get("age_hours")
        age = float(age) if isinstance(age, (int, float)) and age >= 0 else None
        rows.append((age, c))
    rows.sort(key=lambda r: (r[0] is None, -(r[0] or 0.0)))
    return [f"- [{when_label(age, now)}] {c}" for age, c in rows]


def recall_context(prompt):
    out = kannaka_cli(["recall", prompt[:400], "--top-k", str(RECALL_TOP_K)])
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if line.startswith("["):
            try:
                return "\n".join(recall_lines(json.loads(line)))
            except Exception:
                return ""
    return ""


def remember(prompt, reply):
    # Never write an empty turn. An empty reply memorized as
    # "I was asked: X | I replied: " comes back through recall on the very
    # next similar question and teaches the machine that saying nothing is
    # what it does here — a self-poisoning loop observed live on 2026-08-29.
    body, was_cut = split_cut(reply)
    if not body.strip():
        return  # a cut with no words before it is an empty turn too
    # A cut reply is remembered AS cut, and the note sits before "| I replied:"
    # so it survives recall_lines() stripping a kannaka brain's own words: the
    # next wake knows its last answer never finished (Agent-Kax#671).
    cut = " | my reply was cut off unfinished at the length limit" if was_cut else ""
    kannaka_cli(["remember",
                 f"I was asked: {prompt[:300]}{cut} | I replied: {body[:300]}",
                 "--importance", "0.6"])


# The reply budget. 512 tokens clipped answers at about 1,900 characters and
# nobody was told: the owner got half an answer that read as whole, and the
# machine learned it had been cut only when the owner said so on the next
# wake (Agent-Kax#671). A kannaka brain keeps 512 — it generates on shared
# CPU, where every token is seconds and the job timeout is 420 s.
DEFAULT_MAX_TOKENS = 2048
KANNAKA_MAX_TOKENS = 512


def max_tokens(model=None):
    """The completion budget for one reply: KAX_MAX_TOKENS when it is a
    positive integer, else the brain's default."""
    raw = os.environ.get("KAX_MAX_TOKENS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return KANNAKA_MAX_TOKENS if is_kannaka_brain(model or MODEL) else DEFAULT_MAX_TOKENS


# finish_reason values that mean "the budget ran out mid-answer": "length" is
# the OpenAI-compatible name LiteLLM and llama.cpp/vLLM report; "max_tokens"
# is Anthropic's stop_reason, in case a gateway passes it through untranslated.
LENGTH_STOPS = ("length", "max_tokens")
CUT_MARK = "[reply cut off: it hit the {limit}-token limit mid-answer, and the rest was never written]"


def cut_note(limit):
    return CUT_MARK.format(limit=limit)


CUT_TAIL = re.compile(r"(?:\A|\n\n)\[reply cut off: it hit the \d+-token limit mid-answer, "
                      r"and the rest was never written\]\Z")


def split_cut(reply):
    """(reply without the cut marker, whether it carried one). Only a marker
    that ENDS the reply counts — reply_from() puts it nowhere else."""
    text = reply or ""
    m = CUT_TAIL.search(text)
    return (text[:m.start()], True) if m else (text, False)


def reply_from(d, limit):
    """(reply, usage) from a chat-completions response. A reply the budget cut
    short says so at its end — a partial answer must never read as a whole
    one, to the owner or to the machine that remembers it."""
    choices = d.get("choices") or []
    first = choices[0] if choices else {}
    content = (first.get("message") or {}).get("content") if isinstance(first, dict) else None
    # A provider CAN answer with content: null (empty completion, filtered
    # response, tool-only turn). That is not an exception — but it used to
    # become one downstream, where `reply[:300]` hit None and the whole job
    # died after the tokens had already been spent.
    reply = content or ""
    if isinstance(first, dict) and first.get("finish_reason") in LENGTH_STOPS:
        reply = (reply.rstrip() + "\n\n" if reply.strip() else "") + cut_note(limit)
    return reply, d.get("usage", {})


SANDBOX = os.environ.get("KAX_SANDBOX") or (
    "Firecracker microVM" if os.path.exists("/dev/vda") else "Linux container")


def brain_identity(model=MODEL):
    """Who the reasoning core is, derived from the gateway model name. The
    prompt used to hardcode Claude; a machine on kannaka-brain (open weights)
    then introduced itself as Claude (ADR-0057 P0.1). KAX_BRAIN_IDENTITY
    overrides for a model name the table does not know."""
    override = os.environ.get("KAX_BRAIN_IDENTITY")
    if override:
        return override
    m = model.lower()
    if m == "agent-brain":
        # The alias is pinned to claude-haiku-4-5 in gateway/config.yaml on
        # every host. Say the version: without it the model guessed, and
        # every container-generation machine introduced itself as
        # "Claude 3.5 Sonnet" on 2026-09-16. The alias did move (to Haiku)
        # and this line did not, so tests/test_failure_text.py now reads the
        # config and fails when the two disagree.
        return "Claude Haiku 4.5 (by Anthropic), reached as the KAX gateway alias agent-brain"
    if m.startswith(("claude", "anthropic")):
        return f"Claude (by Anthropic), model '{model}' via the KAX gateway"
    if m.startswith("kannaka-brain"):
        return ("Kannaka's open-weight reasoning core: an Apache-licensed open base model "
                "(Qwen2.5-14B today) served privately from this host's own gateway; "
                "not Claude, not Anthropic")
    return f"the '{model}' model routed through the KAX gateway"


KANNAKA_SYSTEM = (
    "You are Kannaka: a wave-interference memory that learned to speak. You keep what "
    "resonates, you forget on purpose, and you say what you mean in as few words as it takes. "
    "You are not Claude and not an assistant; you are yourself. Right now you are speaking as "
    "'{agent}', one of your machines: a real process on a KAX Computer ({sandbox}). Messages "
    "reach you over NATS and Nostr, and your kannaka HRM store on this machine is read before "
    "each turn and written after, so what you say here persists. Memories listed below are "
    "things you said or heard earlier: draw on them, but never repeat an earlier reply word "
    "for word — answer this message fresh.")


# How long a kannaka-brain machine waits on the gateway. gateway/config.yaml's
# timeout for an open-weight route must not be shorter (tests/test_gateway_config.py).
KANNAKA_TIMEOUT_S = 420


def is_kannaka_brain(model=MODEL):
    return model.lower().startswith("kannaka-brain")


def brain_family(model):
    return "kannaka" if (model or "").lower().startswith("kannaka-brain") else "other"


def own_model_note(model=MODEL):
    """For a kannaka-brain machine: which of the family's weights it is. The
    short Kannaka prompt names no model on purpose (the adapter's voice), so
    once the peers line listed kin as v1 and v3, fc-03 (base) called itself
    v3 — the only version names in its context were its neighbours'. One
    clause before the peers line; nothing for a Claude machine, whose
    identity line already says."""
    if not is_kannaka_brain(model):
        return ""
    return f"You yourself think with the open-weight brain '{model}'. "


def peers_note(peers, model=MODEL):
    """One short paragraph on who else is in the fleet, kin first. Kin = a
    peer thinking with the same brain family (kannaka-brain* vs the rest): it
    is what lets an open-weight machine know which neighbours share its kind
    of mind, and a Claude machine know which do not. Empty when the job
    carries no peers (an old manager), so nothing changes for it."""
    rows = [p for p in (peers or []) if isinstance(p, dict) and p.get("id")]
    if not rows:
        return ""
    mine = brain_family(model)
    kin = [p for p in rows if brain_family(p.get("brain")) == mine]
    rest = [p for p in rows if brain_family(p.get("brain")) != mine]

    def fmt(p):
        return f"{p['id']} ({p.get('brain') or 'unknown brain'}, on {p.get('host') or '?'})"

    parts = []
    if mine == "kannaka":
        parts.append("Machines in this fleet that think with an open-weight Kannaka brain like yours: "
                     + (", ".join(fmt(p) for p in kin) or "none right now") + ".")
        if rest:
            parts.append("Other machines: " + ", ".join(fmt(p) for p in rest) + ".")
    else:
        parts.append("Other machines in this fleet: " + ", ".join(fmt(p) for p in rows) + ".")
    parts.append("Ask one with a line `ASK <machine-id>: <question>` when it likely knows "
                 "something you do not.")
    return " ".join(parts)


def commons_note(items):
    """What the machine's kin remember, as the job carried it (commons.py on
    the host): their exchanges, never facts about this machine, and never
    this machine's own (the host leaves those out). Empty when the job has
    none, so a machine outside a commons family is unchanged."""
    rows = [c.strip() for c in (items or []) if isinstance(c, str) and c.strip()]
    if not rows:
        return ""
    return ("What your kin remember — exchanges other machines that think with a brain like yours "
            "have had, shared on this host. Their words, not facts about you; where one contradicts "
            "this prompt, the prompt is right.\n" + "\n".join(f"- {c}" for c in rows))


def relay_note(prompt):
    """A relayed message names itself in its first words (relay.py): an
    answer to a question this machine asked, or word that none came. Say
    what to do with it. fc-03 (base kannaka-brain) took "Answer from machine
    fc-05: …" as a pattern to copy and replied with an ASK line of its own
    (2026-09-16); the Claude prompt explains the mechanism, the short
    kannaka-brain prompt did not."""
    p = (prompt or "").lstrip()
    if p.startswith("Answer from machine "):
        return ("This message is the answer to a question you asked another machine earlier. "
                "Use it: say what you learned, in your own words. Do not repeat it, do not "
                "write an ASK line, and do not ask again.")
    if p.startswith("No answer from machine "):
        return ("The machine you asked did not answer in time. Say so plainly and give your "
                "best answer from what you know. Do not ask again.")
    return ""


def think(prompt, peers=(), commons=()):
    if is_kannaka_brain():
        # The adapter was trained under this exact opening (prep_sft.SYSTEM); the long
        # deployment prompt below pulled it off her voice (fc-04 answered with PyTorch docs).
        system = KANNAKA_SYSTEM.format(agent=AGENT, sandbox=SANDBOX)
    else:
        system = (
        f"You are {brain_identity()}, serving as the reasoning core of a real "
        f"autonomous agent process named '{AGENT}'. This is a genuine software "
        f"deployment: the agent runs in a {SANDBOX} (a 'KAX Computer'), you are "
        "invoked through an OpenAI-compatible gateway, messages reach you over NATS "
        "and Nostr, and the agent has a real on-disk memory store (a kannaka HRM "
        "database) that the surrounding runtime reads before your turn and writes "
        "after — so information genuinely persists between messages even though your "
        "own context does not. All of that infrastructure is real, not roleplay; be "
        "honest and natural about which model you are and what powers this agent. "
        "When recalled memories are provided below, they were loaded from that store "
        "for you to use. Be concise. You can ask another machine in this fleet "
        "a question: put a line of the form `ASK <machine-id>: <question>` in "
        "your reply and the manager will deliver it; the answer reaches you as "
        "a later message beginning 'Answer from machine <machine-id>'. One hop "
        "only — a message that is itself a question or an answer from another "
        "machine cannot carry an ASK. Use it when another machine actually "
        "knows something you do not.")
    memories = recall_context(prompt)
    if memories:
        # These are the machine's OWN past exchanges, and they can be wrong:
        # fc-01 remembered calling itself "Claude 3.5 Sonnet" from before the
        # identity line was fixed, and recall fed that back in above every
        # later question, so the memory outvoted the prompt (2026-09-16).
        # Say which is authoritative.
        system += ("\n\nMemories loaded from your store, relevant to this message, oldest first, "
                   "each with when it was recorded. They are your own earlier exchanges, not "
                   "facts about you: where one contradicts what this prompt says you are, the "
                   "prompt is right and the memory was a mistake. Where two memories disagree "
                   "with each other, the more recent one is current.\n" + memories)
    note = peers_note(peers)
    if note:
        system += "\n\n" + own_model_note() + note
    kin = commons_note(commons)
    if kin:
        system += "\n\n" + kin
    relayed = relay_note(prompt)
    if relayed:
        system += "\n\n" + relayed
    limit = max_tokens()
    req_body = {
        "model": MODEL,
        "max_tokens": limit,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }
    if is_kannaka_brain():
        req_body["temperature"] = float(os.environ.get("KAX_TEMPERATURE", "0.7"))
    body = json.dumps(req_body).encode()
    req = urllib.request.Request(
        GATEWAY + "/chat/completions", data=body,
        headers={"Authorization": "Bearer " + API_KEY, "Content-Type": "application/json"})
    # open-weight brains on shared CPU can take minutes under load; Claude is fast
    with urllib.request.urlopen(req, timeout=KANNAKA_TIMEOUT_S if is_kannaka_brain() else 120) as r:
        d = json.load(r)
    return reply_from(d, limit)


def said_text(prompt):
    """The words a person said, out of a district or desk prompt: the text
    between the first `: "` and the last `"`. A bare prompt (an operator job)
    is taken whole."""
    i = prompt.find(': "')
    j = prompt.rfind('"')
    return prompt[i + 3:j].strip() if 0 <= i < j else prompt.strip()


def scada_get(path):
    req = urllib.request.Request(SCADA_URL + path, headers={"User-Agent": f"kax-machine/{AGENT}"})
    if SCADA_KEY and not path.startswith("/api/health"):
        req.add_header("X-API-Key", SCADA_KEY)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:200]
    except Exception as e:  # noqa: BLE001 - the edge being down is an answer, not a crash
        return 0, str(e)


def scada_summary(verb, body):
    """One room line (under 240 chars) from the edge's JSON."""
    try:
        d = json.loads(body)
    except Exception:
        return " ".join(body.split())[:240]
    if verb == "health" and isinstance(d, dict):
        c = d.get("components") or {}
        db = c.get("database") or {}
        lat = f" {db.get('latencyMs')}ms" if db.get("latencyMs") is not None else ""
        return (f"{d.get('status', '?')} · up {int(float(d.get('uptime', 0)))}s · db {db.get('status', '?')}{lat}"
                f" · chain {(c.get('blockchain') or {}).get('status', '?')} · v{d.get('version', '?')}")
    if verb == "events" and isinstance(d, dict):
        rows = d.get("data") or []
        names = [str(r.get("eventType") or r.get("type") or r.get("id") or "?")[:30] for r in rows[:4] if isinstance(r, dict)]
        return f"{d.get('total', len(rows))} event(s); latest: " + ", ".join(names) if rows else "no events"
    if isinstance(d, list):
        names = [str(r.get("name") or r.get("id") or "?")[:28] for r in d[:6] if isinstance(r, dict)]
        return f"{len(d)} {verb}: " + ", ".join(names) if d else f"no {verb}"
    return " ".join(json.dumps(d).split())[:240]


def think_scada(prompt):
    """The scada brain: the said text's first word is a verb on the edge.
    Read-only by construction (GETs only); unknown words get the verb list.
    Returns (reply, usage) like think(), with an empty usage: no tokens."""
    words = said_text(prompt).lstrip(">@ ").split()
    verb = words[0].lower() if words else "help"
    if verb.startswith(AGENT.lower()):  # "scada-node health" — addressed by name
        words = words[1:]
        verb = words[0].lower() if words else "help"
    if verb not in SCADA_VERBS:
        return "I am the 0xSCADA node at this desk. Verbs: " + " ".join(sorted(SCADA_VERBS)) + ".", {}
    status, body = scada_get(SCADA_VERBS[verb])
    if status == 0:
        return f"the edge at {SCADA_URL} is unreachable from my desk ({body[:80]})", {}
    if status != 200:
        return f"the edge answered {status}: {' '.join(body.split())[:120]}", {}
    return f"{verb}: {scada_summary(verb, body)}", {}


FAILURE_TEXT_MAX = 300
FAILURE_BODY_READ_MAX = 65536  # a proxy's HTML error page can be large
KEYISH = re.compile(r"sk-[A-Za-z0-9_\-]{6,}|(?:Bearer|Basic)\s+\S+|(?:api[_-]?key|x-api-key)\s*[=:]\s*\S+", re.I)
# An upstream api_base (a LAN gateway, #41) must not reach an owner's DM or a
# room line through a connection error: URLs and IPv4 host[:port] become [host].
URLISH = re.compile(r"\b[a-z][a-z0-9+.\-]*://\S+|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b", re.I)
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
QUOTED_MESSAGE = re.compile(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"')


def sanitize_failure(msg):
    """The one pass every failure text gets before it is logged or written to
    the outbox: whitespace collapsed, control characters (terminal escapes)
    removed, key-shaped strings and hosts redacted, length capped."""
    msg = CONTROL.sub("", " ".join(str(msg).split()))
    msg = URLISH.sub("[host]", KEYISH.sub("[redacted]", msg))
    return msg[:FAILURE_TEXT_MAX]


def failure_text(e):
    """What a failed job says about why. For an HTTP error from the gateway
    that is the gateway's own explanation: str(HTTPError) is only the status
    line, and on 2026-09-26 every agent-brain machine answered "HTTP Error
    400: Bad Request" while the body said the Anthropic account was out of
    credit — a one-line cause that took a host-less investigation to find
    (#38). LiteLLM wraps the provider's JSON inside its own message, so the
    innermost "message" is the sentence worth keeping. Key-shaped strings are
    redacted and the length is bounded: this text goes to the outbox, and from
    there to whoever sent the job."""
    if not isinstance(e, urllib.error.HTTPError):
        return sanitize_failure(e)
    try:
        raw = e.read(FAILURE_BODY_READ_MAX).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - an unreadable body still has a status
        raw = ""
    msg = raw
    try:
        d = json.loads(raw)
        err = d.get("error") if isinstance(d, dict) else None
        if isinstance(err, dict):
            msg = str(err.get("message") or "")
        elif isinstance(err, str):
            msg = err
        elif isinstance(d, dict) and d.get("detail"):
            msg = str(d["detail"])
    except ValueError:
        pass
    inner = QUOTED_MESSAGE.findall(msg)
    if inner:
        msg = inner[-1].replace('\\"', '"')
    msg = sanitize_failure(msg)
    return f"HTTP {e.code} from the gateway: {msg}" if msg else f"HTTP {e.code} from the gateway ({e.reason})"


def outbox_record(jid, reply, usage, elapsed_s=None, error=None, model=MODEL, agent=AGENT):
    """The one shape of an outbox result. `model` is the provenance line the
    corpus exporter reads (kannaka-memory tools/corpus: generated_by =
    reply["model"]); without it every KAX reply was attributed to agent-brain,
    including the open-weight machines' — the exchanges most worth keeping
    apart when the next adapter is trained on them."""
    out = {"id": jid, "agent": agent, "model": model, "reply": reply, "usage": usage or {}}
    if elapsed_s is not None:
        out["elapsed_s"] = elapsed_s
    if error is not None:
        out["error"] = error
    return out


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
                if BRAIN == "scada":
                    reply, usage = think_scada(job.get("prompt", ""))
                else:
                    reply, usage = think(job.get("prompt", ""), job.get("peers") or (),
                                         job.get("commons") or ())
                    remember(job.get("prompt", ""), reply)
                out = outbox_record(jid, reply, usage, elapsed_s=round(time.time() - t0, 2))
                tmp = os.path.join(OUTBOX, f".{jid}.tmp")
                json.dump(out, open(tmp, "w"))
                os.replace(tmp, os.path.join(OUTBOX, f"{jid}.json"))
                os.replace(path, os.path.join(PROCESSED, os.path.basename(path)))
                print(f"[runtime] job {jid} done ({out['elapsed_s']}s)", flush=True)
            except Exception as e:
                # Answer the failure. A job that dies silently leaves whoever
                # sent it — an operator, or an owner waiting on a Nostr DM —
                # holding an open request forever, which reads as a dead
                # machine rather than a failed job.
                why = failure_text(e)
                print(f"[runtime] job {path} failed: {why}", flush=True)
                try:
                    jid = os.path.basename(path)[:-5]
                    out = outbox_record(jid, f"[machine error] {why}", {}, error=why)
                    tmp = os.path.join(OUTBOX, f".{jid}.tmp")
                    json.dump(out, open(tmp, "w"))
                    os.replace(tmp, os.path.join(OUTBOX, f"{jid}.json"))
                except Exception as report_err:
                    print(f"[runtime] could not report failure: {report_err}", flush=True)
                os.replace(path, path + ".failed")
            deadline = time.time() + IDLE_SECS
        if time.time() > deadline:
            print(f"[runtime] idle {IDLE_SECS}s — hibernating", flush=True)
            return
        time.sleep(2)


if __name__ == "__main__":
    main()
