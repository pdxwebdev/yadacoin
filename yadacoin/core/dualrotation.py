"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Multi-rotation key event transactions (transaction version 8).

Today a single KEL advance costs two transactions: an *unconfirmed* entry
signed by Kn+1 that carries the spend, and a *confirming* entry signed by
Kn+2 that commits Kn+3/Kn+4 (``transactionutils._send_with_kel``).  Version 8
fuses that pair into one transaction whose ``rotations`` array holds one
element per key event step::

    rotations = [
        {prev_public_key_hash: Kn, public_key_hash: Kn+1,
         prerotated_key_hash: Kn+2, twice_prerotated_key_hash: Kn+3},
        {prev_public_key_hash: Kn+1, public_key_hash: Kn+2,
         prerotated_key_hash: Kn+3, twice_prerotated_key_hash: Kn+4,
         public_key: Kn+2, signature: sig(Kn+2, txn.hash)},
    ]

The four key-hash fields live only inside ``rotations[]`` elements on the v8
wire/JSON schema (the transaction root is the envelope).  In memory the
``Transaction`` keeps mirrored scalar attributes derived from element 0 so
existing KEL walkers keep working; the hash preimage is unchanged and still
includes those mirrored values plus ``rotations_to_string``.  Elements after 0
must reveal their own ``public_key`` and carry their own ``signature`` over the
transaction hash — without that, a stolen Kn+1 key could advance the KEL two
steps on its own and silently discard Kn+2, which is exactly what pre-rotation
exists to prevent.

A single-element ``rotations`` array is also valid for a standalone one-step
v8 KEL event (for example a hardware-wallet PQ inception or a confirming step
signed by the next pre-rotated key).  Fused advances use two elements.

See docs/kel_dual_rotation_v8.md for the fork plan and the open items.
"""

FIELD_SEPARATOR = ";"
ELEMENT_SEPARATOR = "|"


class KELRotationElement:
    """One key event step inside a version 8 ``rotations`` array."""

    ELEMENT_KEY = "rotations"
    HASH_FIELDS = (
        "public_key_hash",
        "prerotated_key_hash",
        "twice_prerotated_key_hash",
    )
    # Serialized on every element, but outside the hash fragment so existing v8
    # preimages stay stable.  Element 0 mirrors Transaction.prev_public_key_hash
    # in that preimage; later elements are validated against the previous
    # element's public_key_hash.
    PREV_FIELD = "prev_public_key_hash"
    SERIALIZED_FIELDS = (PREV_FIELD,) + HASH_FIELDS

    def __init__(
        self,
        public_key_hash: str = "",
        prerotated_key_hash: str = "",
        twice_prerotated_key_hash: str = "",
        public_key: str = "",
        signature: str = "",
        prev_public_key_hash: str = "",
    ):
        self.public_key_hash = public_key_hash or ""
        self.prerotated_key_hash = prerotated_key_hash or ""
        self.twice_prerotated_key_hash = twice_prerotated_key_hash or ""
        self.prev_public_key_hash = prev_public_key_hash or ""
        # Only meaningful for elements after index 0: the revealed key for
        # that step and its signature over the transaction hash.
        self.public_key = public_key or ""
        self.signature = signature or ""

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        data = {
            "prev_public_key_hash": self.prev_public_key_hash,
            **{field: getattr(self, field) for field in self.HASH_FIELDS},
        }
        if self.public_key:
            data["public_key"] = self.public_key
        if self.signature:
            data["signature"] = self.signature
        return data

    def to_string(
        self, include_signature: bool = True, include_public_key: bool = True
    ) -> str:
        """Deterministic preimage fragment for this element.

        Field names are included so a value can never shift between fields
        and still produce the same hash.

        ``include_signature`` is False when building the transaction hash:
        element signatures sign that hash, so they cannot be part of it.
        ``include_public_key`` is False for element 0 in that preimage because
        the signer public key is already the leading transaction-hash field.
        """
        parts = [f"{field}={getattr(self, field)}" for field in self.HASH_FIELDS]
        if self.public_key and include_public_key:
            parts.append(f"public_key={self.public_key}")
        if self.signature and include_signature:
            parts.append(f"signature={self.signature}")
        return FIELD_SEPARATOR.join(parts)

    @staticmethod
    def from_dict(data) -> "KELRotationElement":
        if isinstance(data, KELRotationElement):
            return data
        if not isinstance(data, dict):
            raise ValueError("rotation element must be a dict")
        return KELRotationElement(
            public_key_hash=data.get("public_key_hash", ""),
            prerotated_key_hash=data.get("prerotated_key_hash", ""),
            twice_prerotated_key_hash=data.get("twice_prerotated_key_hash", ""),
            public_key=data.get("public_key", ""),
            signature=data.get("signature", ""),
            prev_public_key_hash=data.get("prev_public_key_hash", ""),
        )

    @classmethod
    def from_list(cls, items) -> list:
        if not items:
            return []
        if not isinstance(items, (list, tuple)):
            raise ValueError("rotations must be a list")
        return [cls.from_dict(item) for item in items]

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate(self, index: int, reveals_key: bool = True):
        """Structural check for a single element.  Raises ValueError."""
        if not isinstance(self.prev_public_key_hash, str):
            raise ValueError(f"rotation[{index}].prev_public_key_hash must be a string")
        for field in self.HASH_FIELDS:
            value = getattr(self, field)
            if not isinstance(value, str):
                raise ValueError(f"rotation[{index}].{field} must be a string")
            if not value:
                raise ValueError(f"rotation[{index}].{field} is required")
        if len({getattr(self, f) for f in self.HASH_FIELDS}) != 3:
            raise ValueError(
                f"rotation[{index}] commits the same key hash twice "
                "(an entry cannot prerotate to itself)"
            )
        if index == 0:
            # Element 0 carries the transaction signer's public_key; its
            # signature remains the top-level transaction_signature/id.
            if reveals_key and not self.public_key:
                raise ValueError(
                    "rotation[0] must carry the transaction signer public_key"
                )
            if self.signature:
                raise ValueError(
                    "rotation[0] must not carry a signature; "
                    "the transaction signature covers the first rotation"
                )
            return
        if not self.prev_public_key_hash:
            raise ValueError(
                f"rotation[{index}].prev_public_key_hash is required for "
                "elements after the first rotation"
            )
        if reveals_key and not self.public_key:
            raise ValueError(
                f"rotation[{index}] must reveal its public_key — a later "
                "rotation without a key reveal proves nothing about key control"
            )
        if reveals_key and not self.signature:
            raise ValueError(
                f"rotation[{index}] must carry a signature over the " "transaction hash"
            )
        if not reveals_key and (self.public_key or self.signature):
            raise ValueError(
                f"rotation[{index}] must not carry public_key or signature"
            )
        return True

    def matches_public_key(self) -> bool:
        """True when the revealed key hashes to ``public_key_hash``."""
        if not self.public_key or not self.public_key_hash:
            return False
        from yadacoin.core.pqaddress import (
            address_key_type,
            encode_pq_address,
        )

        try:
            if address_key_type(self.public_key_hash) == "pq":
                return (
                    encode_pq_address(bytes.fromhex(self.public_key))
                    == self.public_key_hash
                )
            return address_of_pubkey(self.public_key) == self.public_key_hash
        except (TypeError, ValueError):
            return False


def address_of_pubkey(public_key_hex: str) -> str:
    from bitcoin.wallet import P2PKHBitcoinAddress

    return str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key_hex)))


def rotations_to_string(rotations, include_signatures: bool = False) -> str:
    """Canonical preimage fragment for the whole array (empty when absent).

    Element signatures sign the transaction hash, so they are excluded from
    that hash by default.
    """
    return ELEMENT_SEPARATOR.join(
        el.to_string(
            include_signature=include_signatures,
            include_public_key=(index > 0),
        )
        for index, el in enumerate(rotations or [])
    )


def validate_rotations(
    rotations,
    max_rotations: int,
    reveals_keys: bool = True,
    min_rotations: int = 2,
):
    """Structural + hash-link validation for a v8 rotations array.

    Raises ValueError with a consensus-consumable message.
    """
    if not rotations:
        raise ValueError("rotations array is required for a multi-rotation txn")
    if len(rotations) < min_rotations:
        raise ValueError(
            f"rotations array must contain at least {min_rotations} rotations "
            f"(got {len(rotations)})"
        )
    if len(rotations) > max_rotations:
        raise ValueError(
            f"rotations array exceeds the maximum of {max_rotations} rotations"
        )
    for index, element in enumerate(rotations):
        element.validate(index, reveals_key=reveals_keys and index > 0)
    seen_key_hashes = set()
    for index, element in enumerate(rotations):
        if element.public_key_hash in seen_key_hashes:
            raise ValueError(
                f"rotation[{index}].public_key_hash repeats an earlier rotation"
            )
        seen_key_hashes.add(element.public_key_hash)
    for previous, current in zip(rotations, rotations[1:]):
        if previous.prerotated_key_hash != current.public_key_hash:
            raise ValueError(
                "rotations are not linked: "
                f"rotation[i].prerotated_key_hash "
                f"({previous.prerotated_key_hash}) != "
                f"rotation[i+1].public_key_hash ({current.public_key_hash})"
            )
        if previous.twice_prerotated_key_hash != current.prerotated_key_hash:
            raise ValueError(
                "rotations are not linked: "
                f"rotation[i].twice_prerotated_key_hash "
                f"({previous.twice_prerotated_key_hash}) != "
                f"rotation[i+1].prerotated_key_hash ({current.prerotated_key_hash})"
            )
        if current.prev_public_key_hash != previous.public_key_hash:
            raise ValueError(
                "rotations are not linked: "
                f"rotation[i+1].prev_public_key_hash "
                f"({current.prev_public_key_hash}) != "
                f"rotation[i].public_key_hash ({previous.public_key_hash})"
            )
    from yadacoin.core.pqaddress import validate_upgrade_sequence

    for element in rotations:
        validate_upgrade_sequence(
            [
                element.public_key_hash,
                element.prerotated_key_hash,
                element.twice_prerotated_key_hash,
            ]
        )
    if reveals_keys:
        for index, element in enumerate(rotations):
            if not element.matches_public_key():
                raise ValueError(
                    f"rotation[{index}].public_key does not hash to public_key_hash"
                )
    return True


def first_rotation_dict(document):
    """Return the first rotation element of a transaction dict/object, if any."""
    if isinstance(document, dict):
        rotations = document.get("rotations") or []
        if rotations and isinstance(rotations[0], dict):
            return rotations[0]
        return None
    rotations = getattr(document, "rotations", None) or []
    if not rotations:
        return None
    first = rotations[0]
    return first.to_dict() if hasattr(first, "to_dict") else None


def document_kel_field(document, field: str, default=""):
    """Read a KEL scalar from either canonical ``rotations[0]`` or legacy root.

    Canonical v8 documents only carry the four hashes inside rotations[].
    Legacy/raw v7 documents (and transitional v8 root-field documents still in
    Mongo during rollout) keep them at the root.  For ``prev_public_key_hash``
    an empty value in rotations[0] is meaningful (inception), so an explicit
    key in rotations[0] wins over the root.
    """
    if isinstance(document, dict):
        first = first_rotation_dict(document)
        if first is not None and field in first:
            value = first.get(field)
            if value is not None:
                return value
        value = document.get(field)
        return default if value is None else value
    first = first_rotation_dict(document)
    if first is not None and field in first:
        value = first.get(field)
        if value is not None:
            return value
    value = getattr(document, field, None)
    return default if value is None else value


def all_rotation_hash_values(document, field: str):
    """Yield every value of *field* across primary, confirming, and legacy data."""
    confirming_field = f"confirming_{field}"
    if isinstance(document, dict):
        value = document.get(field)
        if value:
            yield value
        value = document.get(confirming_field)
        if value:
            yield value
        rotations = document.get("rotations") or []
        for element in rotations:
            if isinstance(element, dict):
                value = element.get(field)
                if value:
                    yield value
        return
    value = getattr(document, field, None)
    if value:
        yield value
    value = getattr(document, confirming_field, None)
    if value:
        yield value
    rotations = getattr(document, "rotations", None) or []
    for element in rotations:
        if isinstance(element, dict):
            value = element.get(field)
        else:
            value = getattr(element, field, None)
        if value:
            yield value


def mongo_field_clauses(prefix: str, field: str, value):
    """``$or`` clauses matching a KEL hash on primary, confirming, or legacy."""
    root = f"{prefix}.{field}" if prefix else field
    confirming = (
        f"{prefix}.confirming_{field}" if prefix else f"confirming_{field}"
    )
    rotated = f"{prefix}.rotations.{field}" if prefix else f"rotations.{field}"
    return [{root: value}, {confirming: value}, {rotated: value}]


def mongo_transaction_match(prefix: str, conditions: dict):
    """Build a filter matching a tx whose KEL fields satisfy *conditions*.

    ``conditions`` maps field names (including the four KEL hash fields) to
    expected values.  For block documents (``prefix="transactions"``) this uses
    ``$elemMatch`` so all conditions apply to the same transaction; canonical
    v8 fields are checked inside one rotation element, with a legacy root
    fallback.  For single-transaction collections pass ``prefix=""``.
    """
    if not conditions:
        return {}
    hash_fields = set(KELRotationElement.SERIALIZED_FIELDS)
    hash_conds = {k: v for k, v in conditions.items() if k in hash_fields}
    other_conds = {k: v for k, v in conditions.items() if k not in hash_fields}
    confirming_conds = {
        f"confirming_{field}": value for field, value in hash_conds.items()
    }
    rotation_or = [
        dict(hash_conds),
        dict(confirming_conds),
        {"rotations": {"$elemMatch": dict(hash_conds)}},
    ]
    if prefix:
        tx_conditions = dict(other_conds)
        if hash_conds:
            tx_conditions["$or"] = rotation_or
        return {prefix: {"$elemMatch": tx_conditions}}
    if other_conds and hash_conds:
        return {"$and": [dict(other_conds), {"$or": rotation_or}]}
    if other_conds:
        return dict(other_conds)
    return {"$or": rotation_or}


def document_kel_fields(document, public_key_hash=None):
    """Return the four KEL hashes for a matching rotation element or root.

    With *public_key_hash*, selects the rotation element whose
    ``public_key_hash`` matches.  Returns None if rotations exist but none
    matches; falls back to the first rotation/legacy root when unspecified or
    when the document carries only legacy root fields.
    """
    def _flat(document):
        if isinstance(document, dict):
            return {
                "prev_public_key_hash": document.get("prev_public_key_hash", "")
                or "",
                "public_key_hash": document.get("public_key_hash", "") or "",
                "prerotated_key_hash": document.get("prerotated_key_hash", "")
                or "",
                "twice_prerotated_key_hash": document.get(
                    "twice_prerotated_key_hash", ""
                )
                or "",
            }
        return {
            "prev_public_key_hash": getattr(document, "prev_public_key_hash", "")
            or "",
            "public_key_hash": getattr(document, "public_key_hash", "") or "",
            "prerotated_key_hash": getattr(document, "prerotated_key_hash", "")
            or "",
            "twice_prerotated_key_hash": getattr(
                document, "twice_prerotated_key_hash", ""
            )
            or "",
        }

    def _confirming(document):
        if isinstance(document, dict):
            return {
                "prev_public_key_hash": document.get(
                    "confirming_prev_public_key_hash", ""
                )
                or "",
                "public_key_hash": document.get("confirming_public_key_hash", "")
                or "",
                "prerotated_key_hash": document.get(
                    "confirming_prerotated_key_hash", ""
                )
                or "",
                "twice_prerotated_key_hash": document.get(
                    "confirming_twice_prerotated_key_hash", ""
                )
                or "",
            }
        return {
            "prev_public_key_hash": getattr(
                document, "confirming_prev_public_key_hash", ""
            )
            or "",
            "public_key_hash": getattr(document, "confirming_public_key_hash", "")
            or "",
            "prerotated_key_hash": getattr(
                document, "confirming_prerotated_key_hash", ""
            )
            or "",
            "twice_prerotated_key_hash": getattr(
                document, "confirming_twice_prerotated_key_hash", ""
            )
            or "",
        }

    primary = _flat(document)
    confirming = _confirming(document)
    has_flat = bool(primary["public_key_hash"] and not getattr(document, "rotations", None))
    if isinstance(document, dict) and not document.get("rotations"):
        has_flat = bool(primary["public_key_hash"])
    if has_flat:
        if public_key_hash is None:
            return primary
        if primary["public_key_hash"] == public_key_hash:
            return primary
        if confirming["public_key_hash"] == public_key_hash:
            return confirming
        return None

    if isinstance(document, dict):
        rotations = document.get("rotations") or []
    else:
        rotations = getattr(document, "rotations", None) or []
    if rotations:
        chosen = None
        for element in rotations:
            if isinstance(element, dict):
                if (
                    public_key_hash is None
                    or element.get("public_key_hash") == public_key_hash
                ):
                    chosen = element
                    break
            else:
                if (
                    public_key_hash is None
                    or getattr(element, "public_key_hash", None) == public_key_hash
                ):
                    chosen = element
                    break
        if chosen is None:
            return None
        return {
            field: (
                chosen.get(field, "") or ""
                if isinstance(chosen, dict)
                else getattr(chosen, field, "") or ""
            )
            for field in KELRotationElement.SERIALIZED_FIELDS
        }
    if public_key_hash is not None:
        root_pkh = (
            document.get("public_key_hash", "")
            if isinstance(document, dict)
            else getattr(document, "public_key_hash", "")
        )
        if root_pkh != public_key_hash:
            return None
    if isinstance(document, dict):
        return {
            field: document.get(field, "") or ""
            for field in KELRotationElement.SERIALIZED_FIELDS
        }
    return {
        field: getattr(document, field, "") or ""
        for field in KELRotationElement.SERIALIZED_FIELDS
    }
