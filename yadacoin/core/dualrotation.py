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
        {public_key_hash: Kn+1, prerotated_key_hash: Kn+2,
         twice_prerotated_key_hash: Kn+3},                        # unconfirmed
        {public_key_hash: Kn+2, prerotated_key_hash: Kn+3,
         twice_prerotated_key_hash: Kn+4, public_key: Kn+2,
         signature: sig(Kn+2, txn.hash)},                         # confirming
    ]

Element 0 mirrors the transaction-level ``public_key_hash`` /
``prerotated_key_hash`` / ``twice_prerotated_key_hash`` scalars so every
existing KEL index and query keeps working unchanged.  Elements after 0 must
reveal their own ``public_key`` and carry their own ``signature`` over the
transaction hash — without that, a stolen Kn+1 key could advance the KEL two
steps on its own and silently discard Kn+2, which is exactly what
pre-rotation exists to prevent.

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

    def __init__(
        self,
        public_key_hash: str = "",
        prerotated_key_hash: str = "",
        twice_prerotated_key_hash: str = "",
        public_key: str = "",
        signature: str = "",
    ):
        self.public_key_hash = public_key_hash or ""
        self.prerotated_key_hash = prerotated_key_hash or ""
        self.twice_prerotated_key_hash = twice_prerotated_key_hash or ""
        # Only meaningful for elements after index 0: the revealed key for
        # that step and its signature over the transaction hash.
        self.public_key = public_key or ""
        self.signature = signature or ""

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        data = {field: getattr(self, field) for field in self.HASH_FIELDS}
        if self.public_key:
            data["public_key"] = self.public_key
        if self.signature:
            data["signature"] = self.signature
        return data

    def to_string(self, include_signature: bool = True) -> str:
        """Deterministic preimage fragment for this element.

        Field names are included so a value can never shift between fields
        and still produce the same hash.

        ``include_signature`` is False when building the transaction hash:
        element signatures sign that hash, so they cannot be part of it.
        """
        parts = [f"{field}={getattr(self, field)}" for field in self.HASH_FIELDS]
        if self.public_key:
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
            # Element 0 is the transaction's own signer; its key material and
            # signature live in the top-level public_key/transaction_signature.
            if self.public_key or self.signature:
                raise ValueError(
                    "rotation[0] must not carry public_key or signature; "
                    "the transaction signature covers the first rotation"
                )
            return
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
        el.to_string(include_signature=include_signatures) for el in rotations or []
    )


def validate_rotations(rotations, max_rotations: int, reveals_keys: bool = True):
    """Structural + hash-link validation for a v8 rotations array.

    Raises ValueError with a consensus-consumable message.
    """
    if not rotations:
        raise ValueError("rotations array is required for a multi-rotation txn")
    if len(rotations) < 2:
        raise ValueError(
            f"rotations array must contain at least two rotations "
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
            if index > 0 and not element.matches_public_key():
                raise ValueError(
                    f"rotation[{index}].public_key does not hash to public_key_hash"
                )
    return True
