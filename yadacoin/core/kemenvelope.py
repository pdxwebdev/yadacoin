"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

from __future__ import annotations

# Hybrid post-quantum key envelope (X25519 + ML-KEM-768 + HKDF-SHA256 +
# AES-256-GCM).  Shared by the P2P session cipher, keymanager data-key
# wrap/unwrap and secretvault record sealing.  Reuses the primitive set
# already mandatory at the v8/PQ fork.

import base64
import hashlib
import os
from dataclasses import dataclass
from typing import Optional, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

try:  # ML-KEM-768 is mandatory at the v8/PQ fork; keep import soft for v7 nodes.
    from cryptography.hazmat.primitives.asymmetric import mlkem as _mlkem
except Exception:  # pragma: no cover - older cryptography without ML-KEM
    _mlkem = None

ENVELOPE_VERSION = 1
NONCE_SIZE = 12
DEK_SIZE = 32
KEM_ALGORITHM = "ML-KEM-768"

# Domain-separated HKDF labels.  Never reuse a session label for data keys.
_HKDF_INFO_HYBRID_BASE = b"yadacoin-kem-envelope-v1"
_HKDF_INFO_CONTEXT_PREFIX = b"yadacoin-kem-envelope-v1:"


class KEMUnavailableError(RuntimeError):
    """Raised when ML-KEM-768 support is missing from the cryptography build."""


def kem_available() -> bool:
    return _mlkem is not None


def _require_kem():
    if _mlkem is None:
        raise KEMUnavailableError(
            "ML-KEM-768 support is unavailable in this cryptography build"
        )


@dataclass
class HybridKeypair:
    """A recipient keypair usable for hybrid wrapping."""

    x25519_private: X25519PrivateKey
    x25519_public_b64: str
    kem_private: object | None
    kem_public_b64: str

    def public_dict(self) -> dict:
        return {
            "x25519_public": self.x25519_public_b64,
            "mlkem_public": self.kem_public_b64,
            "kem_algorithm": KEM_ALGORITHM,
        }


def generate_hybrid_keypair() -> HybridKeypair:
    """Generate an ephemeral recipient keypair (X25519 + ML-KEM-768)."""
    _require_kem()
    x_priv = X25519PrivateKey.generate()
    x_pub = x_priv.public_key().public_bytes_raw()
    kem_priv = _mlkem.MLKEM768PrivateKey.generate()
    kem_pub = kem_priv.public_key().public_bytes_raw()
    return HybridKeypair(
        x25519_private=x_priv,
        x25519_public_b64=base64.b64encode(x_pub).decode("ascii"),
        kem_private=kem_priv,
        kem_public_b64=base64.b64encode(kem_pub).decode("ascii"),
    )


def _second_factor_for_config(config) -> str:
    kel_manager = getattr(config, "kel_manager", None)
    sf = getattr(kel_manager, "_second_factor", "") or ""
    if sf:
        return sf
    sf_path = (
        os.environ.get("SECOND_FACTOR_FILE", "")
        or getattr(config, "second_factor_file", "")
        or ""
    )
    if sf_path:
        try:
            with open(sf_path, "r", encoding="utf-8") as handle:
                text = handle.read().strip()
            if text:
                return text
        except Exception:
            pass
    return os.environ.get("SECOND_FACTOR", "") or ""


def recipient_seed_material_from_config(config) -> bytes:
    """Resolve the identity seed material used for recipient derivation.

    Prefers the live KEL manager PQ seed; otherwise derives from the node
    seed + SECOND_FACTOR (kel manager, SECOND_FACTOR_FILE, config
    ``second_factor_file`` or the SECOND_FACTOR env var).  Returns ``b""``
    when no seed is available.
    """
    kel_manager = getattr(config, "kel_manager", None)
    pq_seed = getattr(kel_manager, "_pq_seed", None) if kel_manager else None
    if isinstance(pq_seed, (bytes, bytearray)) and pq_seed:
        return bytes(pq_seed)
    seed = str(getattr(config, "seed", "") or "")
    if not seed:
        return b""
    second_factor = _second_factor_for_config(config)
    if not second_factor:
        # Fail closed: silently deriving with an empty second factor would
        # weaken the identity seed derivation.
        return b""
    from yadacoin.core import pqcrypto

    return pqcrypto.pq_seed_from_material(seed, second_factor)


def recipient_keypair_from_seed_material(material: bytes) -> HybridKeypair:
    """Deterministically derive the hybrid recipient keypair from seed material.

    The derivation is domain-separated and matches the data-key/vault
    recipient used by keymanager and secretvault: same identity seed ->
    same keypair, so nothing has to be stored and the identity can always
    re-derive it.
    """
    _require_kem()
    if not material:
        raise ValueError("seed material must not be empty")
    event_material = bytes(material)
    x_priv_bytes = hashlib.sha256(
        b"yadacoin-kem-recipient-x25519-v1:" + event_material
    ).digest()
    kem_seed = hashlib.sha512(
        b"yadacoin-kem-recipient-mlkem-v1:" + event_material
    ).digest()
    kem_priv = _mlkem.MLKEM768PrivateKey.from_seed_bytes(kem_seed)
    return keypair_from_private_bytes(x_priv_bytes, kem_priv)


def keypair_from_private_bytes(
    x25519_private_bytes: bytes, kem_private: object
) -> HybridKeypair:
    """Rebuild a recipient keypair from its private components."""
    _require_kem()
    x_priv = X25519PrivateKey.from_private_bytes(bytes(x25519_private_bytes))
    x_pub = x_priv.public_key().public_bytes_raw()
    kem_pub = kem_private.public_key().public_bytes_raw()
    return HybridKeypair(
        x25519_private=x_priv,
        x25519_public_b64=base64.b64encode(x_pub).decode("ascii"),
        kem_private=kem_private,
        kem_public_b64=base64.b64encode(kem_pub).decode("ascii"),
    )


def _derive_wrap_key(
    x25519_shared: bytes, kem_shared: bytes, context: bytes
) -> bytes:
    """HKDF-SHA256 over X25519_shared || ML-KEM_shared, salted by context."""
    ikm = bytes(x25519_shared) + bytes(kem_shared)
    info = _HKDF_INFO_HYBRID_BASE
    if context:
        info = _HKDF_INFO_CONTEXT_PREFIX + bytes(context)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=bytes(context or b""),
        info=info,
    ).derive(ikm)


def wrap(
    plaintext: bytes,
    recipient_x25519_public_b64: str,
    recipient_mlkem_public_b64: str,
    context: bytes = b"",
) -> dict:
    """Wrap ``plaintext`` to a hybrid recipient public key.

    Returns a JSON-serialisable envelope::

        {
          "version": 1,
          "kem_algorithm": "ML-KEM-768",
          "ephemeral_x25519": "<b64>",
          "kem_ciphertext": "<b64>",
          "nonce": "<b64 12 bytes>",
          "ciphertext": "<b64 AES-256-GCM ct+tag>",
        }

    ``context`` is bound as AAD and as the HKDF salt: a wrong context fails to
    decrypt.
    """
    _require_kem()
    if not plaintext:
        raise ValueError("plaintext must not be empty")
    if not recipient_x25519_public_b64 or not recipient_mlkem_public_b64:
        raise ValueError("recipient hybrid public key is incomplete")

    eph_x_priv = X25519PrivateKey.generate()
    eph_x_pub = eph_x_priv.public_key().public_bytes_raw()

    peer_x_pub = X25519PublicKey.from_public_bytes(
        base64.b64decode(recipient_x25519_public_b64)
    )
    x_shared = eph_x_priv.exchange(peer_x_pub)

    peer_kem_pub = _mlkem.MLKEM768PublicKey.from_public_bytes(
        base64.b64decode(recipient_mlkem_public_b64)
    )
    kem_shared, kem_ct = peer_kem_pub.encapsulate()

    wrap_key = _derive_wrap_key(x_shared, kem_shared, context or b"")
    nonce = os.urandom(NONCE_SIZE)
    ct = AESGCM(wrap_key).encrypt(nonce, bytes(plaintext), bytes(context or b""))
    return {
        "version": ENVELOPE_VERSION,
        "kem_algorithm": KEM_ALGORITHM,
        "ephemeral_x25519": base64.b64encode(eph_x_pub).decode("ascii"),
        "kem_ciphertext": base64.b64encode(kem_ct).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ct).decode("ascii"),
    }


def unwrap(
    envelope: dict,
    recipient: HybridKeypair,
    context: bytes = b"",
) -> bytes:
    """Reverse of :func:`wrap`.  Raises on tamper, wrong key, or wrong context."""
    _require_kem()
    if not isinstance(envelope, dict):
        raise ValueError("envelope must be a dict")
    if int(envelope.get("version") or 0) != ENVELOPE_VERSION:
        raise ValueError("unsupported envelope version")
    if envelope.get("kem_algorithm") != KEM_ALGORITHM:
        raise ValueError("unsupported KEM algorithm")
    if recipient.kem_private is None:
        raise ValueError("recipient has no ML-KEM private key")

    eph_x_pub = X25519PublicKey.from_public_bytes(
        base64.b64decode(envelope["ephemeral_x25519"])
    )
    x_shared = recipient.x25519_private.exchange(eph_x_pub)

    kem_ct = base64.b64decode(envelope["kem_ciphertext"])
    kem_shared = recipient.kem_private.decapsulate(kem_ct)

    wrap_key = _derive_wrap_key(x_shared, kem_shared, context or b"")
    nonce = base64.b64decode(envelope["nonce"])
    ct = base64.b64decode(envelope["ciphertext"])
    if len(nonce) != NONCE_SIZE:
        raise ValueError("invalid nonce length")
    return AESGCM(wrap_key).decrypt(nonce, ct, bytes(context or b""))


def wrap_bytes(
    plaintext: bytes,
    recipient_x25519_public_b64: str,
    recipient_mlkem_public_b64: str,
    context: bytes = b"",
) -> bytes:
    """Wrap and return the envelope serialised as canonical JSON bytes."""
    import json

    envelope = wrap(
        plaintext,
        recipient_x25519_public_b64,
        recipient_mlkem_public_b64,
        context,
    )
    return json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")


def unwrap_bytes(
    raw: bytes,
    recipient: HybridKeypair,
    context: bytes = b"",
) -> bytes:
    """Parse a JSON envelope produced by :func:`wrap_bytes` and unwrap it."""
    import json

    return unwrap(json.loads(raw.decode("utf-8")), recipient, context)
