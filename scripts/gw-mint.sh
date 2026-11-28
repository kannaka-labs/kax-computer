#!/bin/bash
# gw-mint.sh <alias> <target-model> <alias-model>...   -> key saved to ~/.<alias>-brain-key (0600), never printed
# Runs on debain2 (lives there as ~/bin/gw-mint.sh). The alias names go in the key's models list as well as
# its aliases map: without that the gateway answers 403 for the alias (found 2026-11-21, fixed by hand then).
set -e; umask 077
A=$1; T=$2; shift 2
MK=$(grep -hE '^LITELLM_MASTER_KEY=' /srv/kax/gateway/gateway.env | head -1 | cut -d= -f2- | tr -d '"'"'")
[ ${#MK} -ge 8 ]
F=$HOME/.$A-brain-key
if [ ! -s "$F" ]; then
  BODY=$(python3 - "$A" "$T" "$@" <<'EOF'
import sys,json
a,t,*names=sys.argv[1:]
print(json.dumps({"key_alias":a,"models":[t,*names],"aliases":{n:t for n in names},"max_budget":50,"budget_duration":"30d","rpm_limit":20,"metadata":{"tier":"internal","purpose":"app AI off Replit"}}))
EOF
)
  curl -s -m 20 -H "Authorization: Bearer $MK" -H 'Content-Type: application/json' -d "$BODY" http://127.0.0.1:4000/key/generate \
    | python3 -c 'import sys,json; d=json.load(sys.stdin); k=d.get("key"); open(sys.argv[1],"w").write(k+"\n") if k else sys.exit("mint failed: "+json.dumps(d)[:200])' "$F"
  echo "minted $A"
fi
K=$(cat "$F"); echo "$A key len=${#K}"
ask() { # model, extra-json
  local t0=$(date +%s)
  curl -s -m 300 -H "Authorization: Bearer $K" -H 'Content-Type: application/json' http://127.0.0.1:4000/v1/chat/completions \
    -d "{\"model\":\"$1\",\"max_tokens\":120,\"messages\":[{\"role\":\"system\",\"content\":\"$3\"},{\"role\":\"user\",\"content\":\"$4\"}]$2}" \
    | python3 -c 'import sys,json; d=json.load(sys.stdin); print("  served by:", d.get("model"), "| reply:", (d["choices"][0]["message"]["content"] if "choices" in d else json.dumps(d)[:220]).replace("\n"," ")[:220])'
  echo "  $1 took $(( $(date +%s) - t0 ))s"
}
ask "$1" "" "You are a concise assistant." "Say hello in five words."
ask "$1" ",\"response_format\":{\"type\":\"json_object\"}" "Reply only with a JSON object with keys mood (string) and score (number 0-1)." "I slept well and feel curious today."
