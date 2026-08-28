#!/usr/bin/env python3
"""Bind a machine to an owner's Nostr identity (run on the bridge host).

  python3 bind_owner.py --machine agent001 --owner-pub <hex-x-only-pubkey>

Mints the machine's own Nostr keypair (held host-side, never in the container),
records the binding, and prints the machine's npub-equivalent hex pubkey the
owner should DM. The running bridge picks up the new binding on file mtime.
"""
import argparse
import json
import os

import nostr_lib as nl

BASE = os.environ.get("KAX_BASE", "/srv/kax")
BINDINGS_PATH = f"{BASE}/bridge/bindings.json"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--machine", required=True)
    p.add_argument("--owner-pub", required=True, help="owner x-only pubkey hex (64 chars)")
    a = p.parse_args()
    owner = a.owner_pub.strip().lower()
    if len(owner) != 64:
        raise SystemExit("owner-pub must be 64-char x-only hex (decode npub first)")

    bindings = json.load(open(BINDINGS_PATH)) if os.path.exists(BINDINGS_PATH) else {}
    if a.machine in bindings:
        machine_priv = bindings[a.machine]["machine_priv"]  # keep existing identity
    else:
        machine_priv = nl.gen_privkey()
    bindings[a.machine] = {"machine_priv": machine_priv, "owner_pub": owner}

    os.makedirs(os.path.dirname(BINDINGS_PATH), exist_ok=True)
    tmp = BINDINGS_PATH + ".tmp"
    json.dump(bindings, open(tmp, "w"), indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, BINDINGS_PATH)

    print(f"bound {a.machine} <- owner {owner[:16]}...")
    print(f"  machine nostr pubkey (owner DMs this): {nl.pubkey_of(machine_priv)}")


if __name__ == "__main__":
    main()
