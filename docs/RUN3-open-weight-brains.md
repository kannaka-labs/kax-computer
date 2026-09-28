# Run 3 — moving machines off agent-brain onto the open-weight brain

`agent-brain` is `anthropic/claude-haiku-4-5`. When the Anthropic account has
no credit, every machine on it answers every job with a 400 (#38): the wake
works, the container starts, and the model call is refused before a token is
generated. This runbook moves a machine onto `kannaka-brain-7b-v1`, the
fleet brain in `kannaka-library/brain/registry.json`, and back again once the
credit returns.

Everything below runs **on skywave** as the user in the docker group, unless
it says otherwise.

## Read this first: capacity

The open-weight brain is one CPU ollama on debain2. It answers **one request
at a time** (`OLLAMA_NUM_PARALLEL=1` when last checked, 2026-09-10), and it already serves debain2's own
kannaka machines (fc-03, fc-04, fc-05) and the rogue citizens. The README's
"Local brains run one at a time" section records three machines asked
together turning 45 s replies into 420 s timeouts. `manager/gate.py` queues
the brains **on its own host**. It cannot see debain2's queue, so skywave
machines added here compete with debain2's own work unqueued.

So:

1. **Try debain2's machines first.** fc-03, fc-04 and fc-05 already think
   with kannaka brains and do take signed jobs: an operator wake of fc-03 on
   2026-09-26 was answered and billed within about four minutes. They just
   log nothing until the commons recall returns (#39), so wait minutes, not
   seconds, before calling one dead. If three open-weight machines are
   enough, no move is needed at all.
2. **Move one or two machines, not all six.** Start with `agent001`. Watch
   its reply times before adding a second: the `elapsed_s` in its outbox
   records on skywave, or debain2's ollama and gateway latency. Not debain2's
   gate, which never sees skywave's jobs (they reach debain2 gateway to
   gateway).
3. **Do not repoint the `agent-brain` alias** at the open-weight model. It is
   one line and moves everything at once, but every machine on it would keep
   the Claude system prompt and introduce itself as Claude Haiku 4.5, which is
   the ADR-0057 P0.1 failure, and all of them would land in the single queue
   at once.

## Which machines this covers

Container machines only (`docker inspect kax-machine-<id>` succeeds):
`agent001`, `agent002`, `agent003`, `kannaka-01` and `spacechild-t1` on the
2026-09-26 roster.

**Not `fc-01`.** A Firecracker machine keeps its memory on
`fc/<id>/home.ext4`, and `create_machine.py` refuses to create a machine
while that file exists. Recreating fc-01 would mean deleting its memory. Its
model lives in `.kax/env` on that data disk, and changing it in place is not
covered here.

## 1. Give the gateway a route to the brain

Add to `/srv/kax/gateway/gateway.env` (0600):

```sh
KANNAKA_BRAIN_API_BASE=http://<debain2 gateway, reachable from skywave>/v1
KANNAKA_BRAIN_API_KEY=<a key debain2's gateway accepts for kannaka-brain-7b-v1>
```

The base is either debain2's gateway over the LAN, or
`https://ninja-portal.com/v1` (`brain-tunnel.service`). The public URL answers
`401` without a key, which is a quick liveness check from anywhere. Check that
the gateway container itself can reach the base: `kax-gateway` has egress, the
machines do not.

Deploy the `config.yaml` from this PR to `/srv/kax/gateway/config.yaml` and
restart the gateway. In DB mode it takes about 195 s to boot (DEPLOY.md), so
wait for it.

Verify through **skywave's** gateway, with the master key:

```sh
MK=$(grep ^LITELLM_MASTER_KEY= /srv/kax/gateway/gateway.env | cut -d= -f2-)
time curl -s http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer $MK" -H 'Content-Type: application/json' \
  -d '{"model":"kannaka-brain-7b-v1","max_tokens":64,"messages":[{"role":"user","content":"Say one short sentence."}]}'
```

Expect an answer in tens of seconds, not milliseconds. A 400 or 401 here is
the gateway-to-debain2 leg. Fix that before touching any machine.

## 2. Move one machine

A container's environment is fixed at `docker create`, and each machine's
virtual key is minted for exactly one model (`create_machine.mint_key` sends
`"models": [model]`). Changing `KAX_MODEL` alone would trade the 400 for a key
error. So the move is: remove the container, then provision it again with the
tested script. The home directory, and with it the machine's memory, is kept
(`os.makedirs(..., exist_ok=True)`). The wallet is keyed by machine id in the
ledger, not by the virtual key. The Nostr owner binding lives in the bridge's
`bindings.json` and is not touched.

```sh
M=agent001
C=kax-machine-$M
# Derived here, not in step 1 of this runbook: in a new shell an unset $MK
# makes every admin call a silent 401.
MK=$(grep ^LITELLM_MASTER_KEY= /srv/kax/gateway/gateway.env | cut -d= -f2-)

# 0. The machine must be hibernated (not running a job).
docker inspect -f '{{.State.Running}}' $C          # expect: false

# 1. Record everything it was built with, so nothing is lost silently.
docker inspect $C > /srv/kax/machines/$M/pre-run3.json
docker inspect -f '{{.Config.Image}} {{.HostConfig.Runtime}} {{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' $C
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' $C | grep '^KAX_'
OLD_KEY=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' $C | sed -n 's/^KAX_API_KEY=//p')
curl -s "http://127.0.0.1:4000/key/info?key=$OLD_KEY" -H "Authorization: Bearer $MK"   # max_budget, rpm_limit, tpm_limit

# 2. Recreate on the open-weight brain with the SAME image, runtime, cpus,
#    memory, idle and key limits as recorded above.
docker rm $C
cd /srv/kax/kax-computer && KAX_MACHINE_IMAGE=<image> python3 scripts/create_machine.py \
  --id $M --model kannaka-brain-7b-v1 \
  --runtime <runtime> --cpus <cpus> --memory <memory> --idle <idle> \
  --budget <max_budget> --rpm <rpm_limit> --tpm <tpm_limit>

# 3. Retire the old key, and check that it really went: an unauthorised call
#    returns an error body, not deleted_keys.
curl http://127.0.0.1:4000/key/delete -H "Authorization: Bearer $MK" \
  -H 'Content-Type: application/json' -d "{\"keys\":[\"$OLD_KEY\"]}"   # expect "deleted_keys"
```

`NanoCpus` is CPUs × 10⁹ and `Memory` is bytes: convert them back to the
flag forms (`1`, `1g`). The roster entry is rewritten as `{}`, which is what it
already was for a machine without a desk. A machine **with** a desk needs
`--desk <room>`.

**What `create_machine.py` cannot carry over.** It sets a fixed list of
environment variables. Anything else set on the old container is dropped,
for example `KAX_MAX_TOKENS` (#35), `KAX_TEMPERATURE`, `KAX_BRAIN_IDENTITY`,
or an extra `--add-host`. **If `pre-run3.json` shows any of those, stop.**
This runbook doesn't cover that machine. It also rewrites
`home/memory/config.toml` with the current encoder defaults. The memory store
itself is untouched.

**If step 2 fails after `docker rm`** (the gateway still booting, which takes
about 195 s in DB mode, or `docker create` failing), the machine is on the
roster with no container, and a key may already be minted:

1. Re-run `create_machine.py` with `--model agent-brain` and the recorded
   flags, to put the machine back as it was.
2. Check `curl -s http://127.0.0.1:4000/key/list -H "Authorization: Bearer $MK"`
   for a stray key aliased `$M`, and delete any that no container uses.

The running manager picks up the new brain without a restart: rewriting the
roster clears its cached `KAX_MODEL` for every machine (`Roster.reload`,
`tests/test_brain_cache.py`).

## 3. Verify

- The next fleet snapshot shows `brain: kannaka-brain-7b-v1` for the machine
  (the manager reads `KAX_MODEL` from the container environment).
- An operator wake returns an answer with non-empty `usage`. Note that
  `wake_machine` waits at most 15 s and a CPU answer takes longer, so a
  "no reply" there is not a failure. Watch `KAX.machine.<id>.events` for
  `job_out`, or check that `jobsServed` rose and that the outbox record's
  `model` is `kannaka-brain-7b-v1`.
- The reply does not claim to be Claude. A kannaka-brain machine gets the
  Kannaka prompt and `own_model_note`, not `brain_identity()`.

## 4. Back to agent-brain

Once the Anthropic account has credit, run the same move with
`--model agent-brain`, and retire the kannaka key the same way. Test first
with the curl in step 1, using `"model":"agent-brain"`.
