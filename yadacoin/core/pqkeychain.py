"""Deterministic post-quantum key chains for KEL rotations."""

import hashlib
import hmac

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import encode_pq_address

PQ_KEL_SALT = b"yadacoin-pq-kel-v1"
PQ_KEL_INFO = b"yadacoin/pq-kel/v1"


def _seed_material_bytes(seed_material):
    if isinstance(seed_material, bytes):
        return seed_material
    if isinstance(seed_material, str):
        return seed_material.encode("utf-8")
    raise ValueError("seed_material must be bytes or string")


def pq_kel_seed(seed_material, second_factor, index):
    """Derive a 32-byte ML-DSA seed for rotation *index*."""
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise ValueError("rotation index must be a non-negative integer")
    ikm = (
        _seed_material_bytes(seed_material) + b":" + str(second_factor).encode("utf-8")
    )
    info = PQ_KEL_INFO + b":" + str(index).encode("ascii")
    prk = hmac.new(PQ_KEL_SALT, ikm, hashlib.sha256).digest()
    blocks = b""
    counter = 1
    while len(blocks) < 32:
        blocks += hmac.new(prk, info + bytes([counter]), hashlib.sha256).digest()
        counter += 1
    return blocks[:32]


def pq_kel_key(seed_material, second_factor, index):
    """Return (private_key, public_key, yada1_address) for a rotation index."""
    seed = pq_kel_seed(seed_material, second_factor, index)
    private_key, public_key = pqcrypto.pq_keypair_from_seed(seed)
    return private_key, public_key, encode_pq_address(public_key)


def pq_kel_precommitments(seed_material, second_factor, start_index=0):
    """Return current, next and twice-next rotation addresses."""
    return [
        pq_kel_key(seed_material, second_factor, start_index + offset)[2]
        for offset in range(3)
    ]
