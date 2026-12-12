"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Trust anchor resolution.

The application pins exactly one identity announcement transaction ID: the
Center Identity root. Resolving it through its key event log gives the root's
current signing key, so key rotation does not require an app update.

If the anchor itself must change, the previous root signs a rotation statement::

    {"version": 1,
     "previous_anchor": "<identity txn id>",
     "new_anchor": "<identity txn id>",
     "signature": "<base64 signature by the previous anchor key>"}

Applications verify the statement against the previous anchor's key and then
pin ``new_anchor``.
"""

import base64
import json

from coincurve import PrivateKey, verify_signature

ROTATION_VERSION = 1
_ROTATION_KEYS = ("version", "previous_anchor", "new_anchor")


class TrustAnchorError(ValueError):
    pass


def _canonical_json_bytes(doc) -> bytes:
    return json.dumps(
        doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _valid_anchor(value) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= 256
        and not any(ch.isspace() for ch in value)
    )


def rotation_payload_bytes(doc: dict) -> bytes:
    return _canonical_json_bytes({key: doc[key] for key in _ROTATION_KEYS})


def sign_anchor_rotation(previous_anchor, new_anchor, private_key_hex) -> dict:
    if not _valid_anchor(previous_anchor) or not _valid_anchor(new_anchor):
        raise TrustAnchorError("anchors must be identity announcement txn ids")
    unsigned = {
        "version": ROTATION_VERSION,
        "previous_anchor": previous_anchor,
        "new_anchor": new_anchor,
    }
    signature = PrivateKey(bytes.fromhex(private_key_hex)).sign(
        rotation_payload_bytes(unsigned)
    )
    return {**unsigned, "signature": base64.b64encode(signature).decode("ascii")}


def verify_anchor_rotation(doc: dict, previous_public_key_hex: str) -> bool:
    if not isinstance(doc, dict) or doc.get("version") != ROTATION_VERSION:
        return False
    if not _valid_anchor(doc.get("previous_anchor")) or not _valid_anchor(
        doc.get("new_anchor")
    ):
        return False
    if not previous_public_key_hex:
        return False
    try:
        signature = base64.b64decode(doc.get("signature") or "", validate=True)
        return bool(
            verify_signature(
                signature,
                rotation_payload_bytes(doc),
                bytes.fromhex(previous_public_key_hex),
            )
        )
    except Exception:
        return False


async def resolve_anchor_public_key(
    mongo, identity_announcement_id: str, onchain_only: bool = True
):
    """Return the current KEL signing key for a pinned identity announcement."""
    if not _valid_anchor(identity_announcement_id):
        raise TrustAnchorError("anchor must be an identity announcement txn id")
    doc = await mongo.async_db.blocks.find_one(
        {"transactions.id": identity_announcement_id},
        {"transactions": 1},
    )
    identity_txn = None
    for stored in (doc or {}).get("transactions") or []:
        if (
            stored.get("id") or stored.get("transaction_signature")
        ) == identity_announcement_id:
            identity_txn = stored
            break
    if identity_txn is None:
        raise TrustAnchorError(
            f"anchor {identity_announcement_id!r} is not a confirmed transaction"
        )
    relationship = identity_txn.get("relationship")
    if not isinstance(relationship, dict) or "identity" not in relationship:
        raise TrustAnchorError(
            f"anchor {identity_announcement_id!r} is not an identity announcement"
        )
    public_key = identity_txn.get("public_key")
    if not public_key:
        raise TrustAnchorError("anchor identity announcement has no public key")

    from yadacoin.core.keyeventlog import KeyEventLog

    inception = await KeyEventLog.get_inception(
        public_key=public_key, onchain_only=onchain_only
    )
    if inception is None:
        raise TrustAnchorError("anchor public key has no key event log")
    latest = await KeyEventLog.get_latest(
        public_key=public_key, onchain_only=onchain_only
    )
    entry = latest or inception
    current = getattr(entry, "public_key", None)
    if not current:
        raise TrustAnchorError("anchor key event log has no current public key")
    return current
