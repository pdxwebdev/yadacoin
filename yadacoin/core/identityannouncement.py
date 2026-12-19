"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Identity announcements — embedded in KEL inception transactions.

Relationship field layout
--------------------------

Inception:
    {"identity": {"username": "...", ...}}

Uniqueness contract
-------------------
``username`` MUST be unique across the entire chain and the mempool.
``Transaction.verify()`` enforces this.  Blank usernames are rejected at
startup and during validation.
"""

import base64
from enum import Enum
from typing import Optional

from coincurve import verify_signature


def is_valid_dns_username(username: str) -> bool:
    """Return True if ``username`` is a valid lower-case DNS domain name.

    Delegates the domain-format check to the ``validators`` library (already a
    project dependency).  ``validators.domain`` does not restrict the TLD, but
    it is case-insensitive, so an explicit lower-case check is added here.
    """
    if not username or username != username.lower():
        return False
    import validators

    return bool(validators.domain(username))


class IdentityType(str, Enum):
    """Type of identity announced at inception."""

    DNS = "dns"
    IPFS = "ipfs"
    TOR = "tor"
    EMAIL = "email"
    DID = "did"
    SOCIAL = "social"


class IdentityAnnouncement:
    """Node identity announcement stored once at inception under the ``"identity"`` key."""

    RELATIONSHIP_KEY = "identity"

    def __init__(
        self,
        username: str,
        username_signature: str,
        identity_type: str = IdentityType.DNS.value,
        pq_public_key: str = "",
    ):
        if not username or not username.strip():
            raise ValueError("username is required and must not be blank")
        if not username_signature:
            raise ValueError("username_signature is required")
        if identity_type not in {t.value for t in IdentityType}:
            raise ValueError(
                f"identity_type must be one of {[t.value for t in IdentityType]}"
            )

        # A DNS identity must be a valid lower-case domain name.  If the
        # username does not satisfy that, downgrade the announcement to a
        # social identity instead of rejecting outright.
        if identity_type == IdentityType.DNS.value and not is_valid_dns_username(
            username
        ):
            identity_type = IdentityType.SOCIAL.value

        pq_public_key = (pq_public_key or "").strip().lower()
        if pq_public_key:
            try:
                pq_bytes = bytes.fromhex(pq_public_key)
            except ValueError as exc:
                raise ValueError("pq_public_key must be hex encoded") from exc
            if len(pq_bytes) != 1952:
                raise ValueError(
                    "pq_public_key must be a 1952-byte ML-DSA-65 public key"
                )

        self.username = username.strip()
        self.username_signature = username_signature
        self.identity_type = identity_type
        self.pq_public_key = pq_public_key

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        d = {
            "username": self.username,
            "username_signature": self.username_signature,
            "identity_type": self.identity_type,
        }
        if self.pq_public_key:
            d["pq_public_key"] = self.pq_public_key
        return d

    def to_string(self) -> str:
        """String used for hashing / signing purposes (minimal fields only)."""
        preimage = (
            self.get_string(self.username)
            + self.get_string(self.username_signature)
            + self.get_string(self.identity_type)
        )
        if self.pq_public_key:
            preimage += self.get_string(self.pq_public_key)
        return preimage

    @staticmethod
    def get_string(value) -> str:
        """Helper to safely convert value to string (add if not already present)."""
        if isinstance(value, (int, float)):
            return str(value)
        return str(value) if value is not None else ""

    @staticmethod
    def from_dict(data: dict) -> "IdentityAnnouncement":
        """Create from the inner dict (the value of the ``"identity"`` key)."""
        if not isinstance(data, dict):
            raise ValueError("data must be a dict")
        required = {"username", "username_signature"}
        missing = required - set(data.keys())
        if missing:
            raise ValueError(f"Missing required fields: {missing}")
        return IdentityAnnouncement(
            username=data["username"],
            username_signature=data["username_signature"],
            identity_type=data.get("identity_type", IdentityType.DNS.value),
            pq_public_key=data.get("pq_public_key", ""),
        )

    @staticmethod
    def from_relationship(rel: dict) -> "IdentityAnnouncement":
        """Create from the full relationship dict (must have an ``"identity"`` key)."""
        if IdentityAnnouncement.RELATIONSHIP_KEY not in rel:
            raise ValueError("relationship does not contain an 'identity' key")
        ia = IdentityAnnouncement.from_dict(rel[IdentityAnnouncement.RELATIONSHIP_KEY])
        return ia

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    def verify_username_signature(self, public_key_hex: str) -> bool:
        """Return True if ``username_signature`` is valid for ``username``.

        Announcements carrying an ML-DSA commitment must use a hybrid
        username signature bound to that exact ML-DSA key.  Legacy announcements
        continue to use secp256k1 until the PQ fork.
        """
        try:
            raw = bytes.fromhex(public_key_hex)
            message = self.username.encode("utf-8")
            if len(raw) == 1952:
                from yadacoin.core.pqcrypto import mldsa_verify

                return mldsa_verify(self.username_signature, message, raw)
            return verify_signature(
                base64.b64decode(self.username_signature), message, raw
            )
        except Exception:
            return False

    async def verify(
        self,
        public_key: str,
        exclude_txn_sig: str = "",
        extra_blocks=None,
        use_mempool: bool = True,
        below_index=None,
        batch_txns=None,
    ) -> None:
        """Validate this identity announcement during transaction verification.

        Performs, in order: username-signature check against ``public_key``,
        blank-username rejection, DNS-domain enforcement for ``dns`` identities,
        and chain/mempool username-uniqueness.  Raises
        ``InvalidTransactionException`` on the first failure.
        """
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.config import Config
        from yadacoin.core.transaction import InvalidTransactionException

        if not self.verify_username_signature(public_key):
            raise InvalidTransactionException(
                "Identity announcement: username_signature does not match public_key"
            )
        if not self.username:
            raise InvalidTransactionException(
                "Identity announcement: username must not be blank"
            )
        if self.identity_type == IdentityType.DNS.value and not is_valid_dns_username(
            self.username
        ):
            raise InvalidTransactionException(
                f"Identity announcement: username '{self.username}' is not a "
                f"valid DNS domain for a 'dns' identity type"
            )
        try:
            from yadacoin.core.keyeventlog import public_key_address

            public_key_hash = public_key_address(public_key)
        except Exception as exc:
            raise InvalidTransactionException(
                "Identity announcement: invalid public key"
            ) from exc

        existing_pq = False
        existing_same_key = False
        if self.pq_public_key:
            existing_pq = await IdentityAnnouncement.exists_public_key(
                public_key_hash,
                require_pq=True,
                exclude_txn_sig=exclude_txn_sig,
                use_mempool=use_mempool,
                extra_blocks=extra_blocks,
                below_index=below_index,
                batch_txns=batch_txns,
            )
            if existing_pq:
                raise InvalidTransactionException(
                    "Identity announcement: this key already has an ML-DSA commitment"
                )

            existing_same_key = await IdentityAnnouncement.exists_public_key(
                public_key_hash,
                require_pq=False,
                exclude_txn_sig=exclude_txn_sig,
                use_mempool=use_mempool,
                extra_blocks=extra_blocks,
                below_index=below_index,
                batch_txns=batch_txns,
            )
            if existing_same_key:
                if below_index is not None:
                    effective_height = int(below_index)
                else:
                    latest = getattr(
                        getattr(Config(), "LatestBlock", None), "block", None
                    )
                    try:
                        effective_height = int(getattr(latest, "index", 0) or 0) + 1
                    except (TypeError, ValueError):
                        effective_height = 0
                if effective_height >= CHAIN.PQ_SIGNATURE_FORK:
                    raise InvalidTransactionException(
                        "Identity announcement: ML-DSA migration closed at PQ activation"
                    )

        already_claimed = await IdentityAnnouncement.exists_username(
            self.username,
            exclude_txn_sig=exclude_txn_sig,
            use_mempool=use_mempool,
            extra_blocks=extra_blocks,
            below_index=below_index,
            batch_txns=batch_txns,
        )
        if already_claimed and not (self.pq_public_key and existing_same_key):
            raise InvalidTransactionException(
                f"Identity announcement: username '{self.username}' is already claimed"
            )

    # ------------------------------------------------------------------
    # Chain / mempool lookup
    # ------------------------------------------------------------------

    @staticmethod
    async def get_by_transaction_id(
        txn_id: str, include_mempool: bool = True, config=None
    ) -> Optional[dict]:
        """Return the inception transaction dict for the given transaction id
        (``transaction_signature``), or None.

        Searches confirmed blocks first, then the mempool if
        ``include_mempool`` is True.  The result mirrors ``get_by_username``::

            {
                "public_key": <K0 public key of the inception txn>,
                "identity": {username, username_signature, identity_type, ...},
                "source": "blockchain" | "mempool",
                "txn": <full txn dict>,
            }
        """
        from yadacoin.core.config import Config

        if config is None:
            config = Config()

        doc = await config.mongo.async_db.miner_transactions.find_one(
            {"id": txn_id}, {"_id": 0}
        )
        if doc:
            identity_data = (doc.get("relationship") or {}).get("identity") or {}
            return {
                "public_key": doc.get("public_key", ""),
                "identity": identity_data,
                "source": "mempool",
                "txn": doc,
            }

        if not include_mempool:
            return None

        pipeline = [
            {"$match": {"transactions.id": txn_id}},
            {"$unwind": "$transactions"},
            {"$match": {"transactions.id": txn_id}},
            {"$replaceRoot": {"newRoot": "$transactions"}},
            {"$limit": 1},
        ]
        async for doc in config.mongo.async_db.blocks.aggregate(pipeline):
            identity_data = (doc.get("relationship") or {}).get("identity") or {}
            return {
                "public_key": doc.get("public_key", ""),
                "identity": identity_data,
                "source": "blockchain",
                "txn": doc,
            }

        return None

    @staticmethod
    async def get_by_username(
        username: str, include_mempool: bool = True
    ) -> Optional[dict]:
        """Return the inception transaction dict for a given username, or None.

        Searches confirmed blocks first, then the mempool if
        ``include_mempool`` is True.
        """
        from yadacoin.core.config import Config

        config = Config()

        query = {
            "transactions.relationship.identity.username": username,
        }

        # Check blockchain first
        pipeline = [
            {"$match": query},
            {"$unwind": "$transactions"},
            {"$match": {"transactions.relationship.identity.username": username}},
            {"$replaceRoot": {"newRoot": "$transactions"}},
            {"$limit": 1},
        ]
        async for doc in config.mongo.async_db.blocks.aggregate(pipeline):
            identity_data = (doc.get("relationship") or {}).get("identity") or {}
            return {
                "public_key": doc.get("public_key", ""),
                "identity": identity_data,
                "source": "blockchain",
                "txn": doc,
            }

        if not include_mempool:
            return None

        # Fall back to mempool
        doc = await config.mongo.async_db.miner_transactions.find_one(
            {"relationship.identity.username": username}, {"_id": 0}
        )
        if doc:
            identity_data = (doc.get("relationship") or {}).get("identity") or {}
            return {
                "public_key": doc.get("public_key", ""),
                "identity": identity_data,
                "source": "mempool",
                "txn": doc,
            }

        return None

    @staticmethod
    async def get_by_username_signature(
        username_signature: str, include_mempool: bool = True, config=None
    ) -> Optional[dict]:
        """Return the inception transaction for a username_signature, or None.

        Searches confirmed blocks first, then the mempool if
        ``include_mempool`` is True.  Result shape matches ``get_by_username``.
        """
        from yadacoin.core.config import Config

        if config is None:
            config = Config()

        sig = (username_signature or "").replace(" ", "+")
        query = {
            "transactions.relationship.identity.username_signature": sig,
        }

        pipeline = [
            {"$match": query},
            {"$unwind": "$transactions"},
            {"$match": {"transactions.relationship.identity.username_signature": sig}},
            {"$replaceRoot": {"newRoot": "$transactions"}},
            {"$limit": 1},
        ]
        async for doc in config.mongo.async_db.blocks.aggregate(pipeline):
            identity_data = (doc.get("relationship") or {}).get("identity") or {}
            return {
                "public_key": doc.get("public_key", ""),
                "identity": identity_data,
                "source": "blockchain",
                "txn": doc,
            }

        if not include_mempool:
            return None

        doc = await config.mongo.async_db.miner_transactions.find_one(
            {"relationship.identity.username_signature": sig}, {"_id": 0}
        )
        if doc:
            identity_data = (doc.get("relationship") or {}).get("identity") or {}
            return {
                "public_key": doc.get("public_key", ""),
                "identity": identity_data,
                "source": "mempool",
                "txn": doc,
            }

        return None

    @staticmethod
    def _txn_claims_username(txn, username: str, exclude_txn_sig: str = "") -> bool:
        if (
            exclude_txn_sig
            and getattr(txn, "transaction_signature", None) == exclude_txn_sig
        ):
            return False
        rel = getattr(txn, "relationship", None)
        if isinstance(rel, IdentityAnnouncement):
            return rel.username == username
        if isinstance(rel, dict):
            identity = rel.get(IdentityAnnouncement.RELATIONSHIP_KEY) or rel.get(
                "identity"
            )
            if isinstance(identity, dict):
                return identity.get("username") == username
        return False

    @staticmethod
    async def exists_public_key(
        public_key_hash: str,
        require_pq: bool = False,
        exclude_txn_sig: str = "",
        config=None,
        use_mempool: bool = True,
        extra_blocks=None,
        below_index=None,
        batch_txns=None,
    ) -> bool:
        """Return True if a matching identity announcement already exists."""
        from yadacoin.core.config import Config

        if config is None:
            config = Config()
        if extra_blocks is None:
            extra_blocks = []
        if batch_txns is None:
            batch_txns = []

        def _matches_tx(tx):
            if isinstance(tx, dict):
                rel = (tx.get("relationship") or {}).get("identity") or {}
                from yadacoin.core.dualrotation import document_kel_field

                pkh = document_kel_field(tx, "public_key_hash")
                tx_id = tx.get("id") or ""
                rel_pq = rel.get("pq_public_key", "") if isinstance(rel, dict) else ""
            else:
                rel_obj = getattr(tx, "relationship", None)
                if not isinstance(rel_obj, IdentityAnnouncement):
                    return False
                rel_pq = rel_obj.pq_public_key
                pkh = getattr(tx, "public_key_hash", None)
                tx_id = getattr(tx, "transaction_signature", "")
            if pkh != public_key_hash:
                return False
            if exclude_txn_sig and tx_id == exclude_txn_sig:
                return False
            if require_pq:
                return bool(rel_pq)
            return True

        for tx in batch_txns:
            if _matches_tx(tx):
                return True

        fork_indices = set()
        for block in extra_blocks:
            try:
                fork_indices.add(int(getattr(block, "index", None)))
            except (TypeError, ValueError):
                continue
        for block in extra_blocks:
            try:
                height = int(getattr(block, "index", None))
            except (TypeError, ValueError):
                height = None
            if (
                below_index is not None
                and height is not None
                and height >= int(below_index)
            ):
                continue
            for tx in getattr(block, "transactions", []) or []:
                if _matches_tx(tx):
                    return True

        query = {
            "$or": [
                {"transactions.rotations.0.public_key_hash": public_key_hash},
                {"transactions.public_key_hash": public_key_hash},
            ]
        }
        if require_pq:
            query["transactions.relationship.identity.pq_public_key"] = {
                "$exists": True,
                "$ne": "",
            }
        if below_index is not None:
            query["index"] = {"$lt": int(below_index)}
        cursor = config.mongo.async_db.blocks.find(
            query, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            if int(doc.get("index", -1)) in fork_indices:
                continue
            for tx in doc.get("transactions") or []:
                if isinstance(tx, dict) and _matches_tx(tx):
                    return True

        if use_mempool:
            query = {
                "$or": [
                    {"rotations.0.public_key_hash": public_key_hash},
                    {"public_key_hash": public_key_hash},
                ]
            }
            if require_pq:
                query["relationship.identity.pq_public_key"] = {
                    "$exists": True,
                    "$ne": "",
                }
            if exclude_txn_sig:
                query["id"] = {"$ne": exclude_txn_sig}
            result = await config.mongo.async_db.miner_transactions.find_one(query)
            if result:
                return True
        return False

    @staticmethod
    async def exists_username(
        username: str,
        exclude_txn_sig: str = "",
        config=None,
        use_mempool: bool = True,
        extra_blocks=None,
        below_index=None,
        batch_txns=None,
    ) -> bool:
        """Return True if ``username`` is already claimed.

        During block verification / reorg, pass ``below_index`` (current block
        height) so only confirmed blocks strictly below that height count, and
        pass ``batch_txns`` / ``extra_blocks`` for the candidate chain.

        Heights covered by ``extra_blocks`` are replaced by the inbound fork
        view: a claim that exists only on the local losing branch at those
        heights must not block the inbound identity announcement.
        """
        from yadacoin.core.config import Config

        if config is None:
            config = Config()
        if extra_blocks is None:
            extra_blocks = []
        if batch_txns is None:
            batch_txns = []

        fork_indices = set()
        for block in extra_blocks:
            idx = getattr(block, "index", None)
            if idx is not None:
                fork_indices.add(int(idx))

        # Candidate chain first: same-block batch, then prior inbound blocks.
        for txn in batch_txns:
            if IdentityAnnouncement._txn_claims_username(
                txn, username, exclude_txn_sig
            ):
                return True

        for block in extra_blocks:
            idx = getattr(block, "index", None)
            if (
                below_index is not None
                and idx is not None
                and int(idx) >= int(below_index)
            ):
                continue
            for txn in getattr(block, "transactions", []) or []:
                if IdentityAnnouncement._txn_claims_username(
                    txn, username, exclude_txn_sig
                ):
                    return True

        # Local chain: skip heights replaced by the inbound fork.
        chain_query = {"transactions.relationship.identity.username": username}
        if below_index is not None:
            chain_query["index"] = {"$lt": int(below_index)}
        cursor = config.mongo.async_db.blocks.find(
            chain_query, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            idx = doc.get("index")
            if idx is not None and int(idx) in fork_indices:
                continue
            for t in doc.get("transactions") or []:
                if not isinstance(t, dict):
                    continue
                if exclude_txn_sig and t.get("id") == exclude_txn_sig:
                    continue
                identity = (t.get("relationship") or {}).get("identity") or {}
                if isinstance(identity, dict) and identity.get("username") == username:
                    return True

        if use_mempool:
            mempool_query = {"relationship.identity.username": username}
            if exclude_txn_sig:
                mempool_query["id"] = {"$ne": exclude_txn_sig}
            result = await config.mongo.async_db.miner_transactions.find_one(
                mempool_query
            )
            return bool(result)
        return False
