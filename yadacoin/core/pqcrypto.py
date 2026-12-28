"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""
from __future__ import annotations


"""
Post-quantum hybrid signatures: ML-DSA-65 (FIPS 204) + secp256k1.

Why hybrid
----------
secp256k1 signatures are forgeable by a cryptographically relevant quantum
computer (Shor's algorithm). ML-DSA-65 (Module-Lattice, NIST security
category 3) is believed quantum-resistant. A hybrid signature requires BOTH
components to verify, so:

* classical adversaries must still break secp256k1 (no regression), and
* quantum adversaries must additionally break ML-DSA-65.

Envelope format (raw bytes, base64-encoded for transport)::

    b"YPQ1"                                 magic, 4 bytes
    public_key      1952 bytes              ML-DSA-65 public key
    secp_sig_len    2 bytes big-endian
    secp_sig        secp_sig_len bytes      DER-encoded ECDSA signature
    pq_sig          3309 bytes              ML-DSA-65 signature

Both signatures are produced over the *same* message bytes the legacy code
path uses (``message.encode("utf-8")`` at call sites), so hybrid signatures are
a drop-in replacement for the signature field.

Trust model
-----------
The ML-DSA public key embedded in the envelope lets any verifier check the
ML-DSA part without extra round trips. Embedding alone does NOT bind that
key to the signer's identity: a quantum attacker who can forge secp256k1
could mint a fresh ML-DSA keypair and sign with it. Full post-quantum
authentication therefore requires the ML-DSA public key to be committed
*before* quantum adversaries exist — see docs/post_quantum.md. This module
supports that via ``expected_pq_public``: when set, the envelope's embedded
key MUST equal the committed key or verification fails. Nodes publish their
commitment in key_event_log entries and identity announcements.

Rollout policy is controlled by the ``YADACOIN_PQ_POLICY`` environment
variable (or ``Config.pq_policy``):

* ``off``      — legacy secp256k1-only signatures (default behaviour for
                 verification; nodes still sign hybrid if a PQ key is set)
* ``optional`` — verify hybrid signatures when present; accept legacy
* ``required`` — for ratchet compatibility checks, reject peers/chains
                 that do not present valid hybrid signatures

A node signs hybrid whenever its PQ key is available, regardless of policy;
policy only gates *verification strictness*.
"""

import base64
import binascii
import hashlib
import hmac
import logging
import os

_log = logging.getLogger(__name__)

MAGIC = b"YPQ1"
PQ_PUBLIC_KEY_SIZE = 1952  # ML-DSA-65
PQ_SIGNATURE_SIZE = 3309   # ML-DSA-65
_SEED_INFO = b"yadacoin/mldsa-65/v1"
_HKDF_SALT = b"yadacoin-pq-v1"

# Registered by the node at startup (see NodeKeyRotationManager). When set,
# NodeKeyRotationManager._sign produces hybrid signatures transparently.
_NODE_PQ_PRIVATE_KEY = None
_NODE_PQ_PUBLIC_KEY = None


def node_pq_keypair():
    """Return the process-wide node ML-DSA keypair, if registered."""
    if _NODE_PQ_PRIVATE_KEY is None or _NODE_PQ_PUBLIC_KEY is None:
        return None
    return _NODE_PQ_PRIVATE_KEY, _NODE_PQ_PUBLIC_KEY


def pq_seed_from_material_bytes(seed_material: bytes, second_factor: bytes | str = b"") -> bytes:
    """Derive the 32-byte ML-DSA master seed from raw bytes.

    Kept separate from the BIP39 text helper so callers can avoid retaining
    mnemonic material when they already operate on raw entropy bytes.
    """
    if isinstance(second_factor, str):
        second_factor_bytes = second_factor.encode("utf-8")
    else:
        second_factor_bytes = bytes(second_factor)
    return _hkdf_sha256(
        bytes(seed_material) + b":" + second_factor_bytes,
        _HKDF_SALT,
        _SEED_INFO,
        32,
    )


def branch_pq_keypair_from_seed(seed32: bytes, subject: bytes | str):
    """Derive an independent ML-DSA-65 pair for a pseudonymous context.

    The branch key is not derivable from the corresponding secp256k1 private
    key.  It is derived from the node's ML-DSA master seed and a public,
    context string such as the peer identity announcement id.
    """
    if isinstance(subject, str):
        subject_bytes = subject.encode("utf-8")
    else:
        subject_bytes = bytes(subject)
    if not subject_bytes:
        raise ValueError("branch PQ context must not be empty")
    seed = _hkdf_sha256(
        bytes(seed32),
        b"yadacoin-pq-branch-v1",
        subject_bytes,
        32,
    )
    return pq_keypair_from_seed(seed)


_PQ_PRECOMMIT_SALT = b"yadacoin-pq-precommit-v1"


def _pq_private_seed32(private_key) -> bytes:
    """Return the 32-byte ML-DSA seed for a private key object or raw bytes."""
    raw = None
    if hasattr(private_key, "private_bytes_raw"):
        raw = bytes(private_key.private_bytes_raw())
    elif hasattr(private_key, "private_bytes"):
        raw = bytes(private_key.private_bytes())
    elif isinstance(private_key, (bytes, bytearray, memoryview)):
        raw = bytes(private_key)
    if raw is None:
        raise ValueError("unsupported ML-DSA private key")
    if len(raw) >= 32:
        return raw[:32]
    raise ValueError("ML-DSA private seed must be at least 32 bytes")


def pq_precommitment_keypairs(private_key, count: int = 2):
    """Derive the next ``count`` precommitted ML-DSA keys in the signer chain.

    Each child seed is HKDF-derived from the previous seed with a dedicated
    domain, so every v8 signer key has deterministic, non-empty next/twice
    precommitment addresses (``prerotated_key_hash`` / ``twice_prerotated_key_hash``).
    """
    if count < 0:
        raise ValueError("count must be non-negative")
    from yadacoin.core.pqaddress import encode_pq_address

    cur = _pq_private_seed32(private_key)
    out = []
    for _ in range(count):
        cur = _hkdf_sha256(cur, _PQ_PRECOMMIT_SALT, b"next", 32)
        priv, pub = pq_keypair_from_seed(cur)
        out.append((priv, pub, encode_pq_address(pub)))
    return out


def pq_precommitment_addresses(private_key, count: int = 2):
    """Return the next ``count`` precommitted PQ addresses for ``private_key``."""
    return [entry[2] for entry in pq_precommitment_keypairs(private_key, count)]


def pq_chain_keypair_at(root_private_key, index: int):
    """Return the ML-DSA keypair at ``index`` in the deterministic signer chain.

    Index 0 is the root key itself; each next index is the HKDF-derived child of
    the previous key, matching :func:`pq_precommitment_keypairs`.
    """
    if index < 0:
        raise ValueError("index must be non-negative")
    seed = _pq_private_seed32(root_private_key)
    for _ in range(int(index)):
        seed = _hkdf_sha256(seed, _PQ_PRECOMMIT_SALT, b"next", 32)
    return pq_keypair_from_seed(seed)


def pq_chain_precommitment_addresses(root_private_key, index: int, count: int = 2):
    """Addresses of the next ``count`` precommitted keys after chain ``index``."""
    from yadacoin.core.pqaddress import encode_pq_address

    out = []
    for offset in range(1, int(count) + 1):
        _priv, pub = pq_chain_keypair_at(root_private_key, int(index) + offset)
        out.append(encode_pq_address(pub))
    return out


def normalize_ml_dsa_public_key(value) -> bytes | None:
    """Return a 1952-byte ML-DSA-65 public key from hex/bytes, or None."""
    if value in (None, ""):
        return None
    try:
        raw = bytes.fromhex(value) if isinstance(value, str) else bytes(value)
    except (TypeError, ValueError):
        return None
    return raw if len(raw) == PQ_PUBLIC_KEY_SIZE else None


def mldsa_available() -> bool:
    try:
        from cryptography.hazmat.backends.openssl.backend import backend

        return bool(backend.mldsa_supported())
    except Exception:
        return False


def pq_policy(explicit: str | None = None) -> str:
    policy = (explicit or os.environ.get("YADACOIN_PQ_POLICY") or "optional")
    policy = str(policy).strip().lower()
    return policy if policy in ("off", "optional", "required") else "optional"


# ---------------------------------------------------------------------------
# Key derivation
# ---------------------------------------------------------------------------

def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    # RFC 5869 HKDF with SHA-256, implemented with stdlib primitives.
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = b""
    t = b""
    i = 1
    while len(okm) < length:
        t = hmac.new(prk, t + info + bytes([i]), hashlib.sha256).digest()
        okm += t
        i += 1
    return okm[:length]


def pq_seed_from_material(seed: str, second_factor: str = "") -> bytes:
    """Derive the 32-byte ML-DSA seed from the node's existing secrets.

    Uses the same two secrets as the K0 KEL anchor (BIP39 seed + SECOND_FACTOR)
    so no new backup material is required. Domain-separated from the BIP32
    derivation used for K0.
    """
    ikm = (str(seed) + ":" + str(second_factor or "")).encode("utf-8")
    return _hkdf_sha256(ikm, _HKDF_SALT, _SEED_INFO, 32)


def pq_keypair_from_seed(seed32: bytes):
    """Return (MLDSA65PrivateKey, public_key_bytes) from a 32-byte seed."""
    from cryptography.hazmat.primitives.asymmetric import mldsa

    if len(seed32) != 32:
        raise ValueError("ML-DSA-65 seed must be exactly 32 bytes")
    private_key = mldsa.MLDSA65PrivateKey.from_seed_bytes(seed32)
    return private_key, private_key.public_key().public_bytes_raw()


def pq_keypair_from_material(seed: str, second_factor: str = ""):
    return pq_keypair_from_seed(pq_seed_from_material(seed, second_factor))


# ---------------------------------------------------------------------------
# Node-level registration (used by NodeKeyRotationManager._sign)
# ---------------------------------------------------------------------------

def register_node_pq_key(private_key, public_key_bytes: bytes) -> None:
    global _NODE_PQ_PRIVATE_KEY, _NODE_PQ_PUBLIC_KEY
    _NODE_PQ_PRIVATE_KEY = private_key
    _NODE_PQ_PUBLIC_KEY = bytes(public_key_bytes)


def unregister_node_pq_key() -> None:
    global _NODE_PQ_PRIVATE_KEY, _NODE_PQ_PUBLIC_KEY
    _NODE_PQ_PRIVATE_KEY = None
    _NODE_PQ_PUBLIC_KEY = None


def node_ml_dsa_public_key() -> bytes | None:
    return _NODE_PQ_PUBLIC_KEY


def node_ml_dsa_public_key_hex() -> str:
    return _NODE_PQ_PUBLIC_KEY.hex() if _NODE_PQ_PUBLIC_KEY else ""


# ---------------------------------------------------------------------------
# Envelope encode / decode
# ---------------------------------------------------------------------------

def encode_envelope(secp_sig: bytes, pq_public: bytes, pq_sig: bytes) -> bytes:
    if len(pq_public) != PQ_PUBLIC_KEY_SIZE:
        raise ValueError("invalid ML-DSA-65 public key length")
    if len(pq_sig) != PQ_SIGNATURE_SIZE:
        raise ValueError("invalid ML-DSA-65 signature length")
    if len(secp_sig) > 0xFFFF:
        raise ValueError("secp256k1 signature too large")
    return (
        MAGIC
        + pq_public
        + len(secp_sig).to_bytes(2, "big")
        + secp_sig
        + pq_sig
    )


def decode_envelope(raw: bytes):
    """Return (secp_sig, pq_public, pq_sig) or None if not a hybrid envelope."""
    try:
        if not raw.startswith(MAGIC):
            return None
        off = len(MAGIC)
        pq_public = raw[off : off + PQ_PUBLIC_KEY_SIZE]
        off += PQ_PUBLIC_KEY_SIZE
        secp_len = int.from_bytes(raw[off : off + 2], "big")
        off += 2
        secp_sig = raw[off : off + secp_len]
        off += secp_len
        pq_sig = raw[off:]
        if (
            secp_len == 0
            or len(pq_public) != PQ_PUBLIC_KEY_SIZE
            or len(secp_sig) != secp_len
            or len(pq_sig) != PQ_SIGNATURE_SIZE
            or off + PQ_SIGNATURE_SIZE != len(raw)
        ):
            return None
        return secp_sig, pq_public, pq_sig
    except Exception:
        return None


def _try_b64decode(value: str):
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def is_hybrid_signature(signature_b64: str) -> bool:
    if not isinstance(signature_b64, str):
        return False
    raw = _try_b64decode(signature_b64)
    return raw is not None and decode_envelope(raw) is not None


# ---------------------------------------------------------------------------
# Signing / verification
# ---------------------------------------------------------------------------

def ecdsa_sign_hedged(message: bytes, secp_private_hex: str) -> bytes:
    """DER-encoded secp256k1 signature, hedged with 32 bytes of OS entropy."""
    from coincurve import PrivateKey
    from coincurve._libsecp256k1 import ffi as _ffi

    nonce_data = _ffi.from_buffer(os.urandom(32))
    key = PrivateKey.from_hex(secp_private_hex)
    return key.sign(message, custom_nonce=(_ffi.NULL, nonce_data))


def hybrid_sign(message: bytes, secp_private_hex: str,
                pq_private_key, pq_public_bytes: bytes) -> str:
    secp_sig = ecdsa_sign_hedged(message, secp_private_hex)
    pq_sig = pq_private_key.sign(message)
    return base64.b64encode(encode_envelope(secp_sig, pq_public_bytes, pq_sig)).decode(
        "utf-8"
    )



def mldsa_public_key_bytes(private_key) -> bytes:
    """Return the raw ML-DSA-65 public key for a private key object."""
    return private_key.public_key().public_bytes_raw()


def mldsa_sign(message: bytes, private_key) -> str:
    """Sign bytes with ML-DSA-65 and return a base64 signature string."""
    return base64.b64encode(private_key.sign(bytes(message))).decode("ascii")


def mldsa_verify(
    signature_b64: str, message: bytes, public_key: bytes
) -> bool:
    """Verify a base64 ML-DSA-65 signature against a raw public key."""
    try:
        from cryptography.hazmat.primitives.asymmetric import mldsa

        signature = base64.b64decode(signature_b64, validate=True)
        public = mldsa.MLDSA65PublicKey.from_public_bytes(bytes(public_key))
        public.verify(signature, bytes(message))
        return True
    except Exception:
        return False

def sign_with_node_key(message: bytes, secp_private_hex: str) -> str | None:
    """Hybrid-sign if a node PQ key is registered, else None."""
    if _NODE_PQ_PRIVATE_KEY is None or _NODE_PQ_PUBLIC_KEY is None:
        return None
    try:
        return hybrid_sign(message, secp_private_hex, _NODE_PQ_PRIVATE_KEY,
                           _NODE_PQ_PUBLIC_KEY)
    except Exception:
        _log.exception("pqcrypto: ML-DSA signing failed; refusing to emit a legacy signature")
        raise


def _secp_verify(secp_sig: bytes, message: bytes, secp_public: bytes) -> bool:
    from coincurve import verify_signature

    try:
        return bool(verify_signature(secp_sig, message, secp_public))
    except Exception:
        return False


def _pq_verify(pq_sig: bytes, message: bytes, pq_public: bytes) -> bool:
    try:
        from cryptography.hazmat.primitives.asymmetric import mldsa

        key = mldsa.MLDSA65PublicKey.from_public_bytes(pq_public)
        key.verify(pq_sig, message)
        return True
    except Exception:
        return False


def verify_hybrid(signature_b64: str, message: bytes, secp_public: bytes,
                  expected_pq_public: bytes | None = None) -> bool:
    """Verify a hybrid envelope. Both components must pass.

    If ``expected_pq_public`` is supplied, the envelope's embedded ML-DSA key
    must match it exactly (commitment check). Otherwise the embedded key is
    used, which proves internal consistency but not identity binding.
    """
    raw = _try_b64decode(signature_b64 or "")
    if raw is None:
        return False
    parts = decode_envelope(raw)
    if parts is None:
        return False
    secp_sig, pq_public, pq_sig = parts
    if expected_pq_public is not None and bytes(expected_pq_public) != pq_public:
        return False
    if not _secp_verify(secp_sig, message, secp_public):
        return False
    return _pq_verify(pq_sig, message, pq_public)


def verify_any(signature_b64: str, message: bytes, secp_public: bytes,
               expected_pq_public: bytes | None = None,
               policy: str | None = None,
               allow_hybrid: bool = True) -> bool:
    """Verify either a legacy secp256k1 signature or a hybrid envelope.

    ``policy`` (see module docstring): "off" | "optional" | "required".
    """
    pol = pq_policy(policy)
    if is_hybrid_signature(signature_b64):
        if not allow_hybrid:
            return False
        return verify_hybrid(signature_b64, message, secp_public,
                             expected_pq_public=expected_pq_public)
    if pol == "required":
        return False
    return _secp_verify(_try_b64decode(signature_b64 or "") or b"", message,
                        secp_public)
