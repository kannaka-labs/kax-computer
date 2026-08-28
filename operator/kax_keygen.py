"""Generate the KAX operator Ed25519 keypair (once). Private key -> ~/.kannaka/kax-operator.key"""
import os
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

path = os.path.expanduser("~/.kannaka/kax-operator.key")
if os.path.exists(path):
    raw = bytes.fromhex(open(path).read().strip())
    priv = Ed25519PrivateKey.from_private_bytes(raw)
    print("existing key loaded")
else:
    priv = Ed25519PrivateKey.generate()
    raw = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())
    with open(path, "w") as f:
        f.write(raw.hex())
    print("new key generated ->", path)
pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
print("public:", pub.hex())
