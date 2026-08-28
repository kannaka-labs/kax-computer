#!/usr/bin/env python3
"""Verify the wallet event hash chain in the usage ledger.

Recomputes chain = sha256(prev_chain + canonical(row-without-chain)) over every
credit/debit row in ledger order and compares with the recorded values and the
head stored in wallets.json. Exit 0 = intact, 1 = tampered/broken.
"""
import hashlib
import json
import os
import sys

BASE = os.environ.get("KAX_BASE", "/srv/kax")
chain = "0" * 64
rows = 0
for line in open(f"{BASE}/ledger.jsonl"):
    row = json.loads(line)
    if row.get("event") not in ("credit", "debit"):
        continue
    recorded = row.pop("chain", None)
    base = json.dumps(row, sort_keys=True, separators=(",", ":"))
    chain = hashlib.sha256((chain + base).encode()).hexdigest()
    rows += 1
    if recorded != chain:
        print(f"CHAIN BROKEN at wallet event #{rows}: {row}")
        sys.exit(1)
head = json.load(open(f"{BASE}/manager/wallets.json"))["chain"]
if head != chain:
    print(f"HEAD MISMATCH: wallets.json={head[:16]}... ledger={chain[:16]}...")
    sys.exit(1)
print(f"chain intact: {rows} wallet events, head {chain[:16]}...")
