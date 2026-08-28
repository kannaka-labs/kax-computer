"""Minimal Nostr primitives for the KAX bridge: NIP-01 events + NIP-04 DMs.

Uses coincurve (libsecp256k1) for Schnorr/ECDH. Hex x-only pubkeys everywhere
(no bech32). Public relays independently verify our event signatures, which
keeps this implementation honest.
"""
import base64
import hashlib
import json
import os
import time

import coincurve
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def gen_privkey():
    return coincurve.PrivateKey().to_hex()


def pubkey_of(priv_hex):
    """x-only pubkey hex for a private key."""
    comp = coincurve.PrivateKey(bytes.fromhex(priv_hex)).public_key.format(compressed=True)
    return comp[1:33].hex()


def _serialize(pubkey, created_at, kind, tags, content):
    return json.dumps([0, pubkey, created_at, kind, tags, content],
                      separators=(",", ":"), ensure_ascii=False).encode()


def sign_event(priv_hex, kind, content, tags=None, created_at=None):
    tags = tags or []
    created_at = created_at or int(time.time())
    pub = pubkey_of(priv_hex)
    eid = hashlib.sha256(_serialize(pub, created_at, kind, tags, content)).hexdigest()
    sig = coincurve.PrivateKey(bytes.fromhex(priv_hex)).sign_schnorr(bytes.fromhex(eid))
    return {"id": eid, "pubkey": pub, "created_at": created_at,
            "kind": kind, "tags": tags, "content": content, "sig": sig.hex()}


def verify_event(ev):
    try:
        eid = hashlib.sha256(_serialize(ev["pubkey"], ev["created_at"], ev["kind"],
                                        ev["tags"], ev["content"])).hexdigest()
        if eid != ev["id"]:
            return False
        return coincurve.PublicKeyXOnly(bytes.fromhex(ev["pubkey"])).verify(
            bytes.fromhex(ev["sig"]), bytes.fromhex(eid))
    except Exception:
        return False


def _shared_key(priv_hex, peer_pub_hex):
    # NIP-04: shared secret is the RAW x coordinate of the ECDH point (unhashed)
    point = coincurve.PublicKey(bytes.fromhex("02" + peer_pub_hex)).multiply(
        bytes.fromhex(priv_hex))
    return point.format(compressed=True)[1:33]


def nip04_encrypt(priv_hex, peer_pub_hex, plaintext):
    key = _shared_key(priv_hex, peer_pub_hex)
    iv = os.urandom(16)
    padder = padding.PKCS7(128).padder()
    data = padder.update(plaintext.encode()) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = enc.update(data) + enc.finalize()
    return base64.b64encode(ct).decode() + "?iv=" + base64.b64encode(iv).decode()


def nip04_decrypt(priv_hex, peer_pub_hex, content):
    ct_b64, iv_b64 = content.split("?iv=")
    key = _shared_key(priv_hex, peer_pub_hex)
    dec = Cipher(algorithms.AES(key), modes.CBC(base64.b64decode(iv_b64))).decryptor()
    data = dec.update(base64.b64decode(ct_b64)) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(data) + unpadder.finalize()).decode()


def dm_event(priv_hex, peer_pub_hex, plaintext):
    """Build a signed kind-4 DM event to peer."""
    return sign_event(priv_hex, 4, nip04_encrypt(priv_hex, peer_pub_hex, plaintext),
                      tags=[["p", peer_pub_hex]])
