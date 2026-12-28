"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

from collections.abc import Sequence
from enum import Enum
from hashlib import sha256
from typing import TYPE_CHECKING

from bitcoin.wallet import P2PKHBitcoinAddress

from yadacoin.core.branchannouncement import BranchAnnouncement
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.dualrotation import (
    all_rotation_hash_values,
    document_kel_fields,
    mongo_field_clauses,
)
from yadacoin.core.locationrecovery import verify_proof as verify_recovery_proof
from yadacoin.core.recoveryannouncement import (
    RecoveryAnnouncement,
    RecoveryProof,
    RecoveryTransition,
)
from yadacoin.core.revocationannouncement import RevocationAnnouncement
from yadacoin.core.transaction import Transaction

if TYPE_CHECKING:
    from yadacoin.core.block import Block


def public_key_address(public_key):
    """Address for a secp256k1 or ML-DSA public key.

    v8 KEL entries use 1952-byte ML-DSA keys and ``yada1`` addresses; legacy
    keys keep their P2PKH addresses.
    """
    raw = bytes.fromhex(public_key)
    if len(raw) == 1952:
        from yadacoin.core.pqaddress import encode_pq_address

        return encode_pq_address(raw)
    return str(P2PKHBitcoinAddress.from_pubkey(raw))


class KELException(Exception):
    """Base KEL exception.

    Appends the offending transaction's id (its ``transaction_signature``) to
    the error message so failures can be traced back to the exact key-event
    transaction during debugging.  *txn* may be a
    :class:`~yadacoin.core.transaction.Transaction` object, a raw
    transaction_signature string, or ``None``.
    """

    def __init__(self, message, txn=None):
        if txn is not None and not isinstance(txn, str):
            txn = getattr(txn, "transaction_signature", None)
        if txn:
            message = f"{message} (txn={txn})"
        super().__init__(message)


class KELExceptionMissingInceptionKeyEvent(KELException):
    pass


class KELExceptionMissingUnconfirmedKeyEvent(KELException):
    pass


class KELExceptionMissingConfirmingKeyEvent(KELException):
    pass


class KeyEventTransactionRelationshipException(KELException):
    pass


class KELExceptionPreviousKeyHashReferenceMissing(KELException):
    pass


class PublicKeyMismatchException(Exception):
    pass


class KeyEventFieldsNotPopulatedException(KELException):
    pass


class KeyEventChainStatus(Enum):
    ONCHAIN = "onchain"
    MEMPOOL = "mempool"


class KeyEventFlag(Enum):
    CONFIRMING = "confirming"
    INCEPTION = "inception"
    UNCONFIRMED = "unconfirmed"


class BlocksQueryFields(Enum):
    TWICE_PREROTATED_KEY_HASH = "transactions.twice_prerotated_key_hash"
    PREROTATED_KEY_HASH = "transactions.prerotated_key_hash"
    PUBLIC_KEY_HASH = "transactions.public_key_hash"
    PREV_PUBLIC_KEY_HASH = "transactions.prev_public_key_hash"


class MempoolQueryFields(Enum):
    TWICE_PREROTATED_KEY_HASH = "twice_prerotated_key_hash"
    PREROTATED_KEY_HASH = "prerotated_key_hash"
    PUBLIC_KEY_HASH = "public_key_hash"
    PREV_PUBLIC_KEY_HASH = "prev_public_key_hash"


class KeyEventLogQueryFields(Enum):
    ANCHOR_PUBLIC_KEY = "anchor_public_key"  # global (non-branch) auth ratchet
    BRANCH_INCEPTION_PUBLIC_KEY_HASH = "branch_inception_public_key_hash"
    INCEPTION_PUBLIC_KEY_HASH = "inception_public_key_hash"  # main-chain KEL
    TWICE_PREROTATED_KEY_HASH = "twice_prerotated_key_hash"
    PREROTATED_KEY_HASH = "prerotated_key_hash"
    PUBLIC_KEY_HASH = "public_key_hash"
    PREV_PUBLIC_KEY_HASH = "prev_public_key_hash"


def _blocks_kel_or(enum_name, value):
    """Match a KEL hash on canonical rotations[] or a legacy tx root."""
    field = BlocksQueryFields[enum_name].value.split(".", 1)[1]
    return {"$or": mongo_field_clauses("transactions", field, value)}


def _mempool_kel_or(enum_name, value):
    field = MempoolQueryFields[enum_name].value
    return {"$or": mongo_field_clauses("", field, value)}


class KeyEventException(Exception):
    pass


class KeyEventPrerotatedKeyHashException(KeyEventException):
    pass


class KeyEventSingleOutputException(KeyEventException):
    pass


class MissingKeyEventParameterException(KeyEventException):
    pass


class FatalKeyEventException(Exception):
    def __init__(self, message, other_txn_to_delete=None):
        super().__init__(message)
        self.other_txn_to_delete = other_txn_to_delete


class DoesNotSpendEntirelyToPrerotatedKeyHashException(FatalKeyEventException):
    pass


class KELSelfSendException(DoesNotSpendEntirelyToPrerotatedKeyHashException):
    """Tx outputs include its own public_key_hash instead of the prerotated_key_hash."""


class KELLogUnbuildableException(DoesNotSpendEntirelyToPrerotatedKeyHashException):
    """Key event log exists on-chain but could not be reconstructed."""


class KELDoesNotSpendAllUTXOsException(
    DoesNotSpendEntirelyToPrerotatedKeyHashException
):
    """Tx does not spend all available UTXOs for this key (on-chain + mempool)."""


class KELMissingParentUTXOException(DoesNotSpendEntirelyToPrerotatedKeyHashException):
    """Tx has inputs but no matching UTXOs found on-chain or in the mempool."""


class KELExceptionPredecessorNotYetInMempool(KELException):
    """Confirming entry's predecessor is committed on-chain (via prerotated commitments)
    but has not arrived in the mempool yet. Transient — retry when predecessor is present.
    """


# ── Location-recovery (KEL_RECOVERY_FORK) ────────────────────────────────────


class KELRecoveryException(KELException):
    """Base class for failures specific to location-recovery KEL delegation."""


class KELRecoveryNotActivatedException(KELRecoveryException):
    """{"recovers": ...} or {"recovery": ...} appeared before KEL_RECOVERY_FORK."""


class KELRecoveryMalformedProofException(KELRecoveryException):
    """Recovery proof is missing required fields or has wrong types."""


class KELRecoveryInvalidProofException(KELRecoveryException):
    """Schnorr verification failed, or the commitment does not match the
    announced witness hash."""


class KELRecoveryAnnouncementMissingException(KELRecoveryException):
    """No active {"recovery": witnessHash} announcement was found in the
    previous KEL for the recovers-inception to consume."""


class KELRecoveryAlreadyConsumedException(KELRecoveryException):
    """The previous KEL has already been recovered once — it is sealed."""


class KELRecoveryUnknownPreviousKELException(KELRecoveryException):
    """The recovers-inception's prev_public_key_hash does not match the
    public_key_hash of any on-chain KEL tip."""


def get_recovery_announcement_witness_hash(txn: Transaction):
    """If *txn* is a recovery announcement, return its witnessHash.

    A recovery announcement is any KEL transaction whose relationship has
    been parsed into a RecoveryAnnouncement instance by
    Transaction.__init__.  The chain only treats it as the active
    announcement after the fork height (callers should gate on
    CHAIN.KEL_RECOVERY_FORK).
    """
    rel = getattr(txn, "relationship", None)
    if isinstance(rel, RecoveryAnnouncement):
        return rel.witness_hash
    if isinstance(rel, RecoveryTransition):
        return rel.announcement.witness_hash
    return None


def get_recovers_proof(txn: Transaction):
    """If *txn* is a recovers-inception, return its proof dict.

    The proof has the shape {commitment, R, s} — all hex strings.  Returns
    None when the txn is not a recovers-inception.
    """
    rel = getattr(txn, "relationship", None)
    if isinstance(rel, RecoveryProof):
        return {"commitment": rel.commitment, "R": rel.R, "s": rel.s}
    if isinstance(rel, RecoveryTransition):
        p = rel.proof
        return {"commitment": p.commitment, "R": p.R, "s": p.s}
    return None


def is_recovery_announcement(txn: Transaction) -> bool:
    return get_recovery_announcement_witness_hash(txn) is not None


def is_recovers_inception(txn: Transaction) -> bool:
    """A recovers-inception has both prev_public_key_hash AND a {recovers: ...}
    relationship.  This is the only KEL transaction that legally carries both.
    """
    return bool(txn.prev_public_key_hash) and get_recovers_proof(txn) is not None


def is_identity_announcement_inception(txn: Transaction) -> bool:
    """An identity-announcement inception carries an IdentityAnnouncement (or
    RotationAnnouncement) in its relationship field.  This is the only non-recovers
    case where a KEL inception is permitted to have a non-empty relationship.
    """
    from yadacoin.core.identityannouncement import IdentityAnnouncement
    from yadacoin.core.rotationannouncement import RotationAnnouncement

    rel = getattr(txn, "relationship", None)
    return isinstance(rel, (IdentityAnnouncement, RotationAnnouncement))


def kel_txn_allowed_at_height(txn, block_index) -> bool:
    """Return whether a KEL transaction may enter a block at *block_index*.

    BranchAnnouncement transactions are consensus-rejected before their fork
    heights (transaction.py verify_branch_announcement_payload).  They can be
    queued in the mempool and advertised during P2P handshakes before the fork,
    so block-generation KEL walks and coinbase parenting must ignore them until
    the target height allows them rather than treating them as invalid chains.
    """
    if block_index is None:
        return True
    try:
        height = int(block_index)
    except (TypeError, ValueError):
        return True
    rel = getattr(txn, "relationship", None)
    if isinstance(rel, BranchAnnouncement):
        if height < CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK:
            return False
        if getattr(rel, "branch_type", "") and height < CHAIN.KEL_BRANCH_TYPE_FORK:
            return False
        if (
            getattr(rel, "identity_announcement", "")
            and height < CHAIN.KEL_BRANCH_IDENTITY_FORK
        ):
            return False
    return True


def is_branch_announcement(txn: Transaction) -> bool:
    """True when *txn* carries a BranchAnnouncement relationship, or the
    legacy off-chain string marker ``peer-kel-branch`` (read-tolerant)."""
    rel = getattr(txn, "relationship", None)
    if isinstance(rel, BranchAnnouncement):
        return True
    if isinstance(rel, str) and rel == "peer-kel-branch":
        return True
    return False


def get_branch_commit(txn: Transaction):
    """Return the first public peer-branch signer address (addr(Kp0)) or None.

    For a BranchAnnouncement this is ``relationship.prerotated_key_hash``.
    Legacy ``peer-kel-branch`` string bridges have no structured commit.
    """
    rel = getattr(txn, "relationship", None)
    if isinstance(rel, BranchAnnouncement):
        return rel.prerotated_key_hash
    return None


def get_branch_commit_next(txn: Transaction):
    """Return the next peer-branch hop (addr(Kp1)) or None.

    For a BranchAnnouncement this is ``relationship.twice_prerotated_key_hash``.
    """
    rel = getattr(txn, "relationship", None)
    if isinstance(rel, BranchAnnouncement):
        return rel.twice_prerotated_key_hash
    return None


def is_branch_link(previous, current) -> bool:
    """True when *current* is a branch root committed by *previous*.

    A branch root names the announcing KEL entry as its predecessor and its
    first two signing keys must equal the signed BranchAnnouncement commits.
    This is an additional child alongside the announcing chain's normal
    hash-linked rotation.
    """
    if previous is None or current is None:
        return False
    commit = get_branch_commit(previous)
    commit_next = get_branch_commit_next(previous)
    if not commit or not commit_next:
        return False
    if not getattr(previous, "public_key_hash", None):
        return False
    return (
        getattr(current, "prev_public_key_hash", None)
        == getattr(previous, "public_key_hash", None)
        and getattr(current, "public_key_hash", None) == commit
        and getattr(current, "prerotated_key_hash", None) == commit_next
    )


class IdentityChainView:
    """Deterministic chain view for identity resolution.

    Only signed KEL transactions from confirmed blocks below the block under
    validation, earlier candidate blocks, the current block batch and (for
    mempool submission checks only) the mempool are visible.  The node-local
    ``key_event_log`` collection is never consulted.
    """

    def __init__(
        self,
        *,
        block_index=None,
        batch_txns=None,
        extra_blocks=None,
        use_mempool=False,
    ):
        self.block_index = int(block_index) if block_index is not None else None
        self.batch_txns = []
        for txn in batch_txns or ():
            if isinstance(txn, dict):
                txn = Transaction.from_dict(txn)
            if txn is not None:
                self.batch_txns.append(txn)
        self.extra_blocks = []
        for block in extra_blocks or ():
            index = getattr(block, "index", None)
            if index is None:
                continue
            if self.block_index is not None and int(index) >= self.block_index:
                continue
            self.extra_blocks.append(block)
        self.fork_indices = {int(b.index) for b in self.extra_blocks}
        self.use_mempool = bool(use_mempool)
        self._cache = {}

    def _batch(self, predicate):
        for txn in self.batch_txns:
            try:
                if predicate(txn):
                    return txn
            except Exception:
                continue
        return None

    def _extra(self, predicate):
        for block in self.extra_blocks:
            for txn in getattr(block, "transactions", None) or ():
                try:
                    if predicate(txn):
                        return txn
                except Exception:
                    continue
        return None

    def _index_filter(self):
        if self.block_index is None:
            return None
        query = {"$lt": self.block_index}
        if self.fork_indices:
            query["$nin"] = sorted(self.fork_indices)
        return query

    async def _query_field(self, field, value):
        clause = _blocks_kel_or(field.upper(), value)
        match = dict(clause)
        index_query = self._index_filter()
        if index_query is not None:
            match["index"] = index_query
        pipeline = [
            {"$match": match},
            {"$unwind": "$transactions"},
            {"$match": clause},
            {"$sort": {"index": -1}},
            {"$limit": 1},
        ]
        rows = await Config().mongo.async_db.blocks.aggregate(pipeline).to_list(
            length=1
        )
        if not rows:
            return None
        return Transaction.from_dict(rows[0]["transactions"])

    async def _query_relationship(self, field_path, value, predicate):
        query = {field_path: value}
        index_query = self._index_filter()
        if index_query is not None:
            query["index"] = index_query
        cursor = Config().mongo.async_db.blocks.find(query, {"transactions": 1})
        async for doc in cursor:
            for stored in doc.get("transactions") or ():
                txn = Transaction.from_dict(stored)
                if predicate(txn):
                    return txn
        if self.use_mempool:
            cursor = Config().mongo.async_db.miner_transactions.find(
                {field_path.replace("transactions.", ""): value}
            )
            async for doc in cursor:
                txn = Transaction.from_dict(doc)
                if predicate(txn):
                    return txn
        return None

    async def find_by_field(self, field, value):
        if not value:
            return None
        key = (field, value)
        if key in self._cache:
            return self._cache[key]

        def _matches(txn):
            parts = _kel_entry_parts(txn)
            for entry in parts or (txn,):
                if getattr(entry, field, None) == value:
                    return True
            return getattr(txn, field, None) == value

        candidate = self._batch(_matches)
        if candidate is None:
            candidate = self._extra(_matches)
        if candidate is None:
            candidate = await self._query_field(field, value)
        self._cache[key] = candidate
        return candidate

    async def find_by_pkh(self, pkh):
        return await self.find_by_field("public_key_hash", pkh)

    async def find_by_branch_commit(self, address):
        if not address:
            return None
        key = ("branch_commit", address)
        if key in self._cache:
            return self._cache[key]

        def matches(txn):
            rel = getattr(txn, "relationship", None)
            return isinstance(rel, BranchAnnouncement) and address in (
                rel.prerotated_key_hash,
                rel.twice_prerotated_key_hash,
            )

        candidate = self._batch(matches)
        if candidate is None:
            candidate = self._extra(matches)
        if candidate is None:
            candidate = await self._query_relationship(
                "transactions.relationship.branch.prerotated_key_hash",
                address,
                matches,
            )
        if candidate is None:
            candidate = await self._query_relationship(
                "transactions.relationship.branch.twice_prerotated_key_hash",
                address,
                matches,
            )
        self._cache[key] = candidate
        return candidate

    async def revocations_for(self, announcement_id):
        if not announcement_id:
            return []

        def matches(txn):
            rel = getattr(txn, "relationship", None)
            return (
                isinstance(rel, RevocationAnnouncement)
                and rel.grant_transaction_id == announcement_id
            )

        found = []
        for txn in self.batch_txns:
            if matches(txn):
                found.append(txn)
        for block in self.extra_blocks:
            for txn in getattr(block, "transactions", None) or ():
                if matches(txn):
                    found.append(txn)
        query = {
            "transactions.relationship.revocation.grant_transaction_id": announcement_id
        }
        index_query = self._index_filter()
        if index_query is not None:
            query["index"] = index_query
        cursor = Config().mongo.async_db.blocks.find(query, {"transactions": 1})
        async for doc in cursor:
            for stored in doc.get("transactions") or ():
                txn = Transaction.from_dict(stored)
                if matches(txn):
                    found.append(txn)
        if self.use_mempool:
            cursor = Config().mongo.async_db.miner_transactions.find(
                {"relationship.revocation.grant_transaction_id": announcement_id}
            )
            async for doc in cursor:
                txn = Transaction.from_dict(doc)
                if matches(txn):
                    found.append(txn)
        return found


def _kel_entry_parts(txn):
    rotations = getattr(txn, "rotations", None) or ()
    return list(rotations) + [txn]


def _kel_chain_fields(txn):
    entry = txn.rotations[0] if getattr(txn, "rotations", None) else txn
    return entry


def _kel_entry_for_pkh(txn, pkh):
    for entry in getattr(txn, "rotations", None) or ():
        if getattr(entry, "public_key_hash", None) == pkh:
            return entry
    if getattr(txn, "public_key_hash", None) == pkh:
        return txn
    return None


def _branch_commits(txn):
    rel = getattr(txn, "relationship", None)
    if isinstance(rel, BranchAnnouncement):
        return rel.prerotated_key_hash, rel.twice_prerotated_key_hash
    return None, None


MAX_IDENTITY_WALK = 10000


async def resolve_kel_identity(txn, *, view=None, use_mempool=False):
    """Resolve the canonical identity root of *txn* from signed KEL ancestry.

    Returns ``{"root", "announcements", "branch", "view"}`` or None.
    Branch roots are accepted only through ``is_branch_link`` (a signed
    BranchAnnouncement commitment); no local branch database is consulted.
    """
    view = view or IdentityChainView(use_mempool=use_mempool)
    current = txn
    seen = set()
    announcements = []
    branch = False
    while current is not None:
        for entry in _kel_entry_parts(current):
            pkh = getattr(entry, "public_key_hash", None) or ""
            if not pkh:
                return None
            entry_public_key = getattr(entry, "public_key", None)
            if not entry_public_key and entry is current:
                entry_public_key = getattr(current, "public_key", None)
            if entry_public_key:
                try:
                    if pkh != public_key_address(entry_public_key):
                        return None
                except Exception:
                    return None
        fields = _kel_chain_fields(current)
        sig = getattr(current, "transaction_signature", None)
        if sig:
            if sig in seen:
                return None
            seen.add(sig)
        prev = getattr(fields, "prev_public_key_hash", None) or ""
        if not prev:
            return {
                "root": getattr(fields, "public_key_hash", None),
                "announcements": announcements,
                "branch": branch,
                "view": view,
            }
        parent = await view.find_by_pkh(prev)
        if parent is None:
            return None
        parent_fields = _kel_entry_for_pkh(parent, prev)
        if parent_fields is None:
            return None
        commit, commit_next = _branch_commits(parent)
        if (
            commit
            and commit_next
            and getattr(fields, "prev_public_key_hash", None) == prev
            and getattr(fields, "public_key_hash", None) == commit
            and getattr(fields, "prerotated_key_hash", None) == commit_next
        ):
            announcements.append(parent)
            branch = True
        elif not (
            getattr(parent_fields, "public_key_hash", None) == prev
            and getattr(parent_fields, "prerotated_key_hash", None)
            == getattr(fields, "public_key_hash", None)
            and getattr(parent_fields, "twice_prerotated_key_hash", None)
            == getattr(fields, "prerotated_key_hash", None)
        ):
            return None
        current = parent
        if len(seen) > MAX_IDENTITY_WALK:
            return None


async def announcement_is_revoked(announcement_txn, identity_root, view):
    ann_id = getattr(announcement_txn, "transaction_signature", None)
    if not ann_id:
        return False
    for revocation in await view.revocations_for(ann_id):
        info = await resolve_kel_identity(revocation, view=view)
        if info and info["root"] == identity_root and not info["branch"]:
            return True
    return False


async def resolve_authorized_identity(txn, *, view=None, use_mempool=False):
    info = await resolve_kel_identity(txn, view=view, use_mempool=use_mempool)
    if info is None:
        return None
    for announcement in info["announcements"]:
        if await announcement_is_revoked(announcement, info["root"], info["view"]):
            return None
    return info


async def address_is_owned_by_identity(address, identity_root, view):
    if not address or not identity_root:
        return False
    if address == identity_root:
        return True
    if ("identity_owner", address, identity_root) in view._cache:
        return view._cache[("identity_owner", address, identity_root)]
    candidate = await view.find_by_pkh(address)
    if candidate is None:
        candidate = await view.find_by_field("prerotated_key_hash", address)
    if candidate is None:
        candidate = await view.find_by_field("twice_prerotated_key_hash", address)
    if candidate is None:
        candidate = await view.find_by_branch_commit(address)
    result = False
    if candidate is not None:
        info = await resolve_kel_identity(candidate, view=view)
        result = bool(info and info["root"] == identity_root)
    view._cache[("identity_owner", address, identity_root)] = result
    return result


async def identity_root_of_txn(txn, view):
    """Identity root used for spent-input conflict detection."""
    if getattr(txn, "are_kel_fields_populated", lambda: False)():
        info = await resolve_kel_identity(txn, view=view)
        return info["root"] if info else None
    try:
        return public_key_address(txn.public_key)
    except Exception:
        return None


def is_branch_root_entry(txn: Transaction) -> bool:
    """Forward-looking: first on-chain branch-lineage entry.

    A branch-root entry's public_key_hash equals the announcement's
    relationship.prerotated_key_hash (addr(Kp0)) and its prev_public_key_hash
    equals the announcement's confirming public_key_hash.  Detection of the
    confirming sibling is left to callers; this helper only checks whether
    the txn looks like a branch-lineage root (non-empty
    branch_public_key_hash_path with counter semantics deferred).
    """
    path = getattr(txn, "branch_public_key_hash_path", None)
    if path:
        return True
    return False


def iter_key_event_txns(txn: Transaction) -> list:
    """Key event transactions to verify for *txn*.

    A legacy rotation is a single key event.  A version 8 multi-rotation
    transaction is one transaction that contains two or more key events, so it
    expands into legacy-shaped halves.  Verification of those halves then reuses
    ``KeyEvent.verify`` and the ``verify_base_and_unconfirmed`` /
    ``verify_unconfirmed_and_confirming`` hash-link rules without a second
    implementation of the pre-rotation invariants.

    A version 8 fused transaction expands into its key-event entries
    (element 0 carries the inputs and outputs, later elements are bare key
    reveals); every other transaction returns ``[txn]`` unchanged.
    """
    expand = getattr(txn, "expand_multi_rotation_events", None)
    if callable(expand) and getattr(txn, "rotations", None):
        halves = expand()
        if halves:
            return halves
    return [txn]


def _augment_hash_collection(hash_collection, halves):
    """Return a copy of *hash_collection* that also indexes *halves*.

    The fused transaction is stored in the collection under its element-0
    scalars.  Registering the expanded halves under their own scalars lets
    the existing per-entry lookup paths (e.g. the ``prerotated_key_hash``
    -> confirming-entry lookup) find the confirming half without changing
    any lookup semantics.  Keys already occupied by the fused transaction
    itself (element 0 is stored under the same scalars) are left untouched.
    """
    merged = KELHashCollection()
    if hash_collection is not None:
        merged.twice_prerotated_key_hashes = dict(
            hash_collection.twice_prerotated_key_hashes
        )
        merged.prerotated_key_hashes = dict(hash_collection.prerotated_key_hashes)
        merged.public_key_hashes = dict(hash_collection.public_key_hashes)
        merged.prev_public_key_hashes = dict(hash_collection.prev_public_key_hashes)
    for half in halves:
        try:
            merged.add(half)
        except KELHashCollectionException:
            # Key already present (the fused transaction occupies the
            # element-0 key spaces); the existing entry serves lookups.
            pass
    return merged


def find_active_recovery_witness_hash(log):
    """Return the most recent witnessHash announced in *log*.

    Walks the supplied KEL forward and returns the witnessHash from the LAST
    transaction that carries a {"recovery": ...} relationship.  A newer
    announcement supersedes any older one (per the design: only the latest
    announcement is honoured at recovery time).  Returns None when the log
    contains no announcements.
    """
    latest = None
    for entry_txn in log:
        h = get_recovery_announcement_witness_hash(entry_txn)
        if h:
            latest = h
    return latest


def synthesized_rotation_index(txn: Transaction):
    """Rotation index for a synthesized half of a fused v8 transaction.

    Returns the integer index (0-based, 0 = unconfirmed half) when *txn* is a
    half produced by ``Transaction.expand_multi_rotation_events``, otherwise
    ``None``.  Strict type checks keep MagicMock doubles in legacy tests
    taking the normal path.
    """
    if getattr(txn, "_synthesized_from_rotation", False) is not True:
        return None
    index = getattr(txn, "_rotation_index", None)
    if not isinstance(index, int) or isinstance(index, bool):
        return None
    return index


def rotation_sibling_parent(txn: Transaction):
    """Previous synthesized half of a fused v8 transaction, or ``None``."""
    index = synthesized_rotation_index(txn)
    if not index:
        return None
    siblings = getattr(txn, "_rotation_siblings", None)
    if not isinstance(siblings, (list, tuple)):
        return None
    if index - 1 >= len(siblings):
        return None
    return siblings[index - 1]


def looks_like_confirming_key_event(txn: Transaction) -> bool:
    """True when *txn* has the structural shape of a CONFIRMING key event.

    Coinbases are unconfirmed KEL tips (reward + optional masternode shares).
    Transaction.from_dict clears coinbase; callers that load from blocks must
    set it via Block.is_coinbase before classify_key_event_flag.
    """
    index = synthesized_rotation_index(txn)
    if index is not None:
        # Expanded confirming halves of a fused transaction carry no outputs
        # of their own; they are confirming events by construction (even when
        # the expanded transaction is a fused coinbase).
        return index > 0
    if getattr(txn, "coinbase", False):
        return False
    rotations = getattr(txn, "rotations", None)
    if isinstance(rotations, (list, tuple)) and rotations:
        # Fused v8 transactions carry their own confirming half; a single-step
        # flat element is classified by its output shape below (value-bearing
        # spends with several outputs are unconfirmed).
        if len(rotations) > 1:
            return True
    if txn.relationship:
        return False
    if len(txn.outputs) != 1:
        return False
    if txn.outputs[0].to != txn.prerotated_key_hash:
        return False
    return True


def classify_key_event_flag(txn: Transaction) -> KeyEventFlag:
    if not txn.prev_public_key_hash or is_recovers_inception(txn):
        return KeyEventFlag.INCEPTION
    if looks_like_confirming_key_event(txn):
        return KeyEventFlag.CONFIRMING
    return KeyEventFlag.UNCONFIRMED


def branch_root_fork_active(block_index=None) -> bool:
    """True when consensus on-chain branch-root links are active.

    Uses the explicit block height when verifying a block and the next block
    height for mempool work.  Fails closed when no height can be determined.
    """
    if block_index is not None:
        try:
            height = int(block_index)
        except (TypeError, ValueError):
            return False
    else:
        try:
            height = int(Config().LatestBlock.block.index) + 1
        except Exception:
            return False
    return height >= CHAIN.KEL_TREE_SPENDING_FORK


def kel_hash_links_ok(previous: Transaction, current: Transaction) -> None:
    """Raise KELException if *current* does not hash-link to *previous*."""
    if previous.public_key_hash != current.prev_public_key_hash:
        raise KELException(
            "Mismatch: previous.public_key_hash does not match current.prev_public_key_hash",
            txn=current,
        )
    if is_branch_link(previous, current):
        return
    if previous.prerotated_key_hash != current.public_key_hash:
        raise KELException(
            "Mismatch: previous.prerotated_key_hash does not match current.public_key_hash",
            txn=current,
        )
    if previous.twice_prerotated_key_hash != current.prerotated_key_hash:
        raise KELException(
            "Mismatch: previous.twice_prerotated_key_hash does not match current.prerotated_key_hash",
            txn=current,
        )


def kel_successor_flag_allowed(
    prev_flag: KeyEventFlag, next_flag: KeyEventFlag
) -> bool:
    """Return True if *next_flag* may immediately follow *prev_flag* in a chain."""
    if next_flag == KeyEventFlag.INCEPTION:
        return False
    if prev_flag == KeyEventFlag.UNCONFIRMED:
        # Unconfirmed must be followed immediately by confirming only.
        return next_flag == KeyEventFlag.CONFIRMING
    # INCEPTION or CONFIRMING may be followed by CONFIRMING or UNCONFIRMED.
    return next_flag in (KeyEventFlag.CONFIRMING, KeyEventFlag.UNCONFIRMED)


def verify_kel_step(
    previous: Transaction,
    current,
    *,
    previous_onchain: bool = False,
    latest_entry=None,
) -> None:
    """Pairwise KEL link check used by block generation root-walk.

    ``current`` may be a list of transactions (e.g. the expanded halves of a
    version 8 multi-rotation transaction, as produced by
    ``iter_key_event_txns``); each consecutive pair in the list is then
    validated in turn, so block root-walks validate fused steps with the
    same hash-link rules as legacy steps.  A bare transaction is expanded
    the same way; legacy transactions expand to themselves.

    Validates hash links, flag succession, and flag-specific field shape on
    each entry.  Does not consult mempool or key_event_log.
    """
    if previous is None:
        raise KELException("verify_kel_step requires a previous entry", txn=current)

    if isinstance(current, (list, tuple)):
        steps = list(current)
    else:
        steps = iter_key_event_txns(current)

    prev_entry = previous
    for step in steps:
        _verify_kel_step_single(
            prev_entry,
            step,
            previous_onchain=previous_onchain,
            latest_entry=latest_entry,
        )
        prev_entry = step


def _verify_kel_step_single(
    previous: Transaction,
    current: Transaction,
    *,
    previous_onchain: bool = False,
    latest_entry=None,
) -> None:
    """Single-pair KEL link check; see verify_kel_step."""
    prev_flag = classify_key_event_flag(previous)
    curr_flag = classify_key_event_flag(current)

    if not is_branch_link(previous, current) and not kel_successor_flag_allowed(
        prev_flag, curr_flag
    ):
        raise KELException(
            f"Invalid KEL succession: {prev_flag.value} -> {curr_flag.value}",
            txn=current,
        )

    kel_hash_links_ok(previous, current)

    ke = KeyEvent(
        current,
        flag=curr_flag,
        status=KeyEventChainStatus.MEMPOOL,
    )
    if curr_flag == KeyEventFlag.CONFIRMING:
        tip = latest_entry if latest_entry is not None else previous
        ke.verify_confirming(tip, onchain=False)
    elif curr_flag == KeyEventFlag.UNCONFIRMED:
        ke.verify_unconfirmed()
    elif curr_flag == KeyEventFlag.INCEPTION:
        ke.verify_inception(onchain=False)


async def get_latest_onchain_tip_for_txn(txn: Transaction):
    """Return the latest on-chain KEL tip this *txn* should extend, or None.

    Strictly on-chain (``onchain_only=True``).  Used for mempool-root detection
    during block generation.
    """
    if not txn.prev_public_key_hash:
        return None
    pub = getattr(txn, "public_key", None) or ""
    if pub:
        try:
            tip = await KeyEventLog.get_latest(pub, onchain_only=True)
            if tip is not None:
                return tip
        except Exception:
            pass
    try:
        return await KeyEventLog.get_latest(
            address=txn.prev_public_key_hash, onchain_only=True
        )
    except Exception:
        return None


async def is_mempool_kel_root(txn: Transaction, block_index=None) -> tuple:
    """Return ``(is_root, onchain_parent_txn_or_None)`` for block generation.

    Roots are:
      * INCEPTION / recovers-inception (no on-chain parent required), or
      * direct child of the **latest** on-chain KEL tip for that key
        (``parent.public_key_hash == txn.prev_public_key_hash`` and parent
        has no on-chain child).

    Mempool and ``key_event_log`` are ignored.
    """
    flag = classify_key_event_flag(txn)
    if flag == KeyEventFlag.INCEPTION or is_recovers_inception(txn):
        return True, None

    if not txn.prev_public_key_hash:
        return False, None

    ke = KeyEvent(
        txn,
        flag=flag,
        status=KeyEventChainStatus.MEMPOOL,
    )
    parent_result = await ke.get_onchain_parent()
    if not parent_result or not parent_result.get("key_event"):
        return False, None

    parent_ke = parent_result["key_event"]
    parent_txn = parent_ke.txn

    if parent_txn.public_key_hash != txn.prev_public_key_hash:
        return False, None

    if is_branch_link(parent_txn, txn):
        # A branch root is the first use of a committed branch key. It may
        # coexist with the announcing chain's normal confirming child.
        if not branch_root_fork_active(block_index):
            return False, None
        existing = await IdentityChainView().find_by_pkh(txn.public_key_hash)
        if existing is not None and getattr(
            existing, "transaction_signature", None
        ) != getattr(txn, "transaction_signature", None):
            return False, None
    else:
        # Parent must be the latest on-chain tip (no on-chain child).
        onchain_child = await parent_ke.get_onchain_child()
        if onchain_child is not None:
            child_txn = getattr(onchain_child, "txn", onchain_child)
            if getattr(child_txn, "transaction_signature", None) != getattr(
                txn, "transaction_signature", None
            ):
                return False, None

    try:
        verify_kel_step(parent_txn, txn, previous_onchain=True, latest_entry=parent_txn)
    except Exception:
        return False, None

    return True, parent_txn


def is_kel_chain_complete(entries) -> bool:
    """True if *entries* (root-first) form a complete mempool KEL chain."""
    if not entries:
        return False
    flags = [classify_key_event_flag(t) for t in entries]
    # Never two unconfirmed in a row
    for a, b in zip(flags, flags[1:]):
        if a == KeyEventFlag.UNCONFIRMED and b == KeyEventFlag.UNCONFIRMED:
            return False
        if a == KeyEventFlag.UNCONFIRMED and b != KeyEventFlag.CONFIRMING:
            return False
    tip_flag = flags[-1]
    if tip_flag == KeyEventFlag.CONFIRMING:
        return True
    # Lone inception is complete
    if len(entries) == 1 and tip_flag == KeyEventFlag.INCEPTION:
        return True
    return False


def walk_unique_confirming_extension(base_tip, candidates):
    """Return the confirming tip of the unique complete chain extending *base_tip*.

    ``None`` when there is no extension, the walk is ambiguous, or it does not
    end on CONFIRMING.  Used so a block coinbase is parented after operator
    announcements instead of forking the same KEL slot.
    """
    if base_tip is None:
        return None
    tip_pkh = getattr(base_tip, "public_key_hash", None) or ""
    if not isinstance(tip_pkh, str) or not tip_pkh:
        return None

    children_of = {}
    for txn in candidates or []:
        prev = getattr(txn, "prev_public_key_hash", None) or ""
        if not isinstance(prev, str) or not prev:
            continue
        if not getattr(txn, "are_kel_fields_populated", lambda: False)():
            continue
        children_of.setdefault(prev, []).append(txn)

    prev = base_tip
    chain = []
    seen = set()
    previous_onchain = True
    while len(chain) < 64:
        prev_pkh = getattr(prev, "public_key_hash", None) or ""
        if not isinstance(prev_pkh, str) or not prev_pkh:
            break
        try:
            prev_flag = classify_key_event_flag(prev)
        except Exception:
            break
        kids = []
        for kid in children_of.get(prev_pkh, []):
            sig = getattr(kid, "transaction_signature", None)
            if not sig or sig in seen:
                continue
            try:
                kid_flag = classify_key_event_flag(kid)
            except Exception:
                continue
            if is_branch_link(prev, kid):
                continue
            if not kel_successor_flag_allowed(prev_flag, kid_flag):
                continue
            try:
                verify_kel_step(
                    prev,
                    kid,
                    previous_onchain=previous_onchain,
                    latest_entry=prev,
                )
            except Exception:
                continue
            kids.append(kid)
        if len(kids) != 1:
            break
        nxt = kids[0]
        seen.add(nxt.transaction_signature)
        chain.append(nxt)
        prev = nxt
        previous_onchain = False

    if not is_kel_chain_complete(chain):
        return None
    return chain[-1]


async def mempool_confirming_extension(
    base_tip, config=None, candidates=None, block_index=None
):
    """Mempool confirming tip that uniquely extends *base_tip*, or None."""
    if block_index is None and config is not None:
        try:
            block_index = int(config.LatestBlock.block.index) + 1
        except Exception:
            block_index = None
    if candidates is None:
        config = config or Config()
        try:
            mongo = getattr(config, "mongo", None)
            db = getattr(mongo, "async_db", None) if mongo is not None else None
            coll = getattr(db, "miner_transactions", None) if db is not None else None
            if coll is None:
                return None
            loaded = []
            cursor = coll.find(
                {
                    "$or": [
                        {"prev_public_key_hash": {"$exists": True, "$nin": [None, ""]}},
                        {
                            "rotations.0.prev_public_key_hash": {
                                "$exists": True,
                                "$nin": [None, ""],
                            }
                        },
                    ]
                }
            )
            async for doc in cursor:
                if not isinstance(doc, dict):
                    continue
                try:
                    txn = Transaction.from_dict(doc)
                except Exception:
                    continue
                if txn.are_kel_fields_populated():
                    loaded.append(txn)
            candidates = loaded
        except Exception:
            return None
    if block_index is not None and candidates:
        candidates = [
            txn for txn in candidates if kel_txn_allowed_at_height(txn, block_index)
        ]
    try:
        return walk_unique_confirming_extension(base_tip, candidates)
    except Exception:
        return None


class KeyEvent:
    def __init__(
        self,
        txn: Transaction = None,
        flag: KeyEventFlag = None,
        status: KeyEventChainStatus = None,
        path: str = None,
    ):
        if not txn or not isinstance(txn, Transaction):
            raise MissingKeyEventParameterException(
                "Transaction parameter is invalid or missing"
            )
        self.txn = txn
        self.flag = flag
        self.status = status
        self.path = path
        self.config = Config()

    def enforce_key_type_transition(self):
        """Reject a secp KEL entry after the parent tip upgraded to PQ."""
        prev = getattr(self.txn, "prev_public_key_hash", "") or ""
        if not prev:
            return
        from yadacoin.core.pqaddress import address_key_type

        if address_key_type(prev) != "pq":
            return
        for field in (
            "public_key_hash",
            "prerotated_key_hash",
            "twice_prerotated_key_hash",
        ):
            value = getattr(self.txn, field, "") or ""
            if address_key_type(value) != "pq":
                raise KeyEventException(
                    f"{field} must remain a yada1 PQ address after the KEL "
                    "upgraded from secp to PQ"
                )

    def verify_fields(self, prev_public_key_hash_required=False):
        if not Config().address_is_valid(self.txn.twice_prerotated_key_hash):
            raise KeyEventException("twice_prerotated_key_hash is not a valid hash")

        if not Config().address_is_valid(self.txn.prerotated_key_hash):
            raise KeyEventException("prerotated_key_hash is not a valid hash")

        if not Config().address_is_valid(self.txn.public_key_hash):
            raise KeyEventException("public_key_hash is not a valid hash")

        expected_public_key_hash = public_key_address(self.txn.public_key)
        if self.txn.public_key_hash != expected_public_key_hash:
            raise KeyEventException(
                "public_key_hash does not match the P2PKH address of public_key"
            )

        if prev_public_key_hash_required:  # optional for inception
            if not Config().address_is_valid(self.txn.prev_public_key_hash):
                raise KeyEventException("prev_public_key_hash is not a valid hash")

    def verify_inception(self, onchain=False):
        self.verify_fields(prev_public_key_hash_required=False)

        if len(self.txn.outputs) != 1:
            raise KeyEventSingleOutputException(
                f"{self.flag.value.upper()} key event should only have a single output"
            )
        if self.txn.outputs[0].to != self.txn.prerotated_key_hash:
            raise KeyEventPrerotatedKeyHashException(
                f"{self.flag.value.upper()} key event output should equal the prerotated_key_hash"
            )
        if (
            self.txn.relationship != ""
            and not is_recovers_inception(self.txn)
            and not is_identity_announcement_inception(self.txn)
        ):
            raise KeyEventTransactionRelationshipException(
                f"{self.flag.value.upper()} key event attempts to populate relationship field. This is not allowed."
            )

        if (onchain and self.status == KeyEventChainStatus.MEMPOOL) or (
            not onchain and self.status == KeyEventChainStatus.ONCHAIN
        ):
            raise KeyEventException("not a valid inception key event. Invalid status.")

    async def verify_recovery_inception(
        self, onchain=False, block_index=None, batch_txns=None, use_mempool=False
    ):
        """Validate a {"recovers": ...} inception that delegates ownership from
        a previous KEL whose keys were lost.

        A recovery inception is structurally an inception transaction (single
        output to its own prerotated_key_hash, no smart-contract relationship)
        with two extra constraints:

        * ``prev_public_key_hash`` MUST be the ``public_key_hash`` of the on-chain
          tip of some previous KEL (the "delegator" KEL).
        * ``relationship`` MUST contain ``{"recovers": {commitment, R, s}}``.
          The Schnorr proof is verified against the latest ``{"recovery": ...}``
          announcement in the delegator KEL, with the delegator's tip
          public_key_hash bound into the Fiat-Shamir challenge to prevent
          replay across KELs.

        Single-use semantics: once any recovery successor exists on-chain for
        the delegator KEL, no second recovery is permitted (the delegator KEL
        is sealed).
        """
        # Basic field validation — all four KEL hash fields required.
        self.verify_fields(prev_public_key_hash_required=True)

        if len(self.txn.outputs) != 1:
            raise KeyEventSingleOutputException(
                "RECOVERY inception key event should only have a single output"
            )
        if self.txn.outputs[0].to != self.txn.prerotated_key_hash:
            raise KeyEventPrerotatedKeyHashException(
                "RECOVERY inception key event output should equal the prerotated_key_hash"
            )

        proof = get_recovers_proof(self.txn)
        if proof is None:
            raise KELRecoveryMalformedProofException(
                "recovers inception missing well-formed {commitment, R, s} proof"
            )

        # Blocks accepted before CHECK_KEL_PREV_HASH_FORK (e.g. block 597214) may
        # reference a delegator KEL that cannot be found on-chain.  Skip the full
        # delegator-lookup and proof-verification for those legacy blocks.
        if block_index is not None and block_index < CHAIN.CHECK_KEL_PREV_HASH_FORK:
            return

        # Look up the delegator KEL's tip transaction by its public_key_hash
        # (== our prev_public_key_hash).
        #
        # Priority order:
        #   1. Current block's transactions (batch_txns) — the delegator KEL tip
        #      may be in the same block as the recovery inception, not yet on-chain.
        #   2. On-chain (blocks collection) — the normal case.
        #   3. Mempool (miner_transactions) — ONLY when validating a mempool
        #      submission (block_index is None).  Block verification must never
        #      trust unconfirmed mempool entries for the delegator.
        config = Config()
        delegator_tip_txn = None
        delegator_in_mempool = False

        # 1. Check the block being validated first.
        if batch_txns:
            for btxn in batch_txns:
                if btxn.public_key_hash == self.txn.prev_public_key_hash:
                    delegator_tip_txn = btxn
                    break

        # 2. Check on-chain.
        if delegator_tip_txn is None:
            cursor = config.mongo.async_db.blocks.aggregate(
                [
                    {
                        "$match": _blocks_kel_or(
                            "PUBLIC_KEY_HASH", self.txn.prev_public_key_hash
                        )
                    },
                    {"$unwind": "$transactions"},
                    {
                        "$match": _blocks_kel_or(
                            "PUBLIC_KEY_HASH", self.txn.prev_public_key_hash
                        )
                    },
                    {"$limit": 1},
                ]
            )
            rows = await cursor.to_list(length=1)
            if rows:
                delegator_tip_txn = Transaction.from_dict(rows[0]["transactions"])

        # 3. For mempool submissions (use_mempool=True), always check the
        #    miner_transactions collection.  delegator_in_mempool is set only
        #    when the delegator is confirmed to be there — it is never inferred
        #    from batch_txns, which can represent block-level data.
        if use_mempool:
            mempool_doc = await config.mongo.async_db.miner_transactions.find_one(
                _mempool_kel_or("PUBLIC_KEY_HASH", self.txn.prev_public_key_hash)
            )
            if mempool_doc:
                delegator_in_mempool = True
                if delegator_tip_txn is None:
                    delegator_tip_txn = Transaction.from_dict(mempool_doc)

        if delegator_tip_txn is None:
            raise KELRecoveryUnknownPreviousKELException(
                "recovery references prev_public_key_hash with no on-chain or mempool KEL entry",
                txn=self.txn,
            )

        # Reconstruct the delegator's full on-chain KEL and confirm the
        # referenced entry really is its tip (latest entry with no successor).
        # Use segment_only=True so the backward walk stops at a recovers-inception
        # boundary, building only the delegator's own KEL segment rather than
        # walking all the way back to the original KEL's inception.  The full
        # log (not just the tip) is required below to scan every entry for a
        # {"recovery": ...} announcement.
        delegator_log = await KeyEventLog.get_latest(
            delegator_tip_txn.public_key,
            onchain_only=not delegator_in_mempool,
            follow_recovery=False,
            segment_only=True,
        )
        if not delegator_log:
            raise KELRecoveryUnknownPreviousKELException(
                "could not reconstruct delegator KEL",
                txn=self.txn,
            )
        if delegator_log[-1].public_key_hash != self.txn.prev_public_key_hash:
            raise KELRecoveryUnknownPreviousKELException(
                "recovery does not point to the delegator KEL's latest entry",
                txn=self.txn,
            )

        # Single-use: reject if a recovery successor already exists on-chain or in mempool.
        # Exception: allow a second recovery when the same commitment (witness hash) is
        # reused — the Schnorr proof is still bound to prev_public_key_hash, so cross-KEL
        # replay is impossible even when the commitment is shared across recovery events.
        existing_successor = await KeyEventLog.find_recovery_successor(
            self.txn.prev_public_key_hash, onchain_only=False
        )
        if existing_successor and (
            existing_successor.transaction_signature != self.txn.transaction_signature
        ):
            existing_proof = get_recovers_proof(existing_successor)
            if existing_proof is None or existing_proof.get("commitment") != proof.get(
                "commitment"
            ):
                raise KELRecoveryAlreadyConsumedException(
                    "delegator KEL has already been recovered; it is sealed",
                    txn=self.txn,
                )

        # Resolve the active witness hash from the latest announcement in the
        # delegator KEL.  No announcement → no recovery permitted.
        announced_witness_hash = find_active_recovery_witness_hash(delegator_log)
        if not announced_witness_hash:
            raise KELRecoveryAnnouncementMissingException(
                "delegator KEL has no {recovery: witnessHash} announcement",
                txn=self.txn,
            )

        # Bind the proof's commitment to the announced witness hash:
        #   witnessHash == SHA-256(commitment_compressed_bytes)
        try:
            commitment_bytes = bytes.fromhex(proof["commitment"])
        except ValueError as exc:
            raise KELRecoveryMalformedProofException(
                f"recovers proof commitment is not valid hex: {exc}",
                txn=self.txn,
            )
        if sha256(commitment_bytes).hexdigest() != announced_witness_hash.lower():
            raise KELRecoveryInvalidProofException(
                "recovers proof commitment does not match announced witnessHash",
                txn=self.txn,
            )

        # Verify the Schnorr proof, binding the delegator's tip pkh into the
        # Fiat-Shamir challenge so the proof cannot be replayed against any
        # other KEL.
        if not verify_recovery_proof(
            commitment_hex=proof["commitment"],
            R_hex=proof["R"],
            s_hex=proof["s"],
            prev_key_hash=self.txn.prev_public_key_hash,
        ):
            raise KELRecoveryInvalidProofException(
                "Schnorr verification failed for recovers proof",
                txn=self.txn,
            )

        if (onchain and self.status == KeyEventChainStatus.MEMPOOL) or (
            not onchain and self.status == KeyEventChainStatus.ONCHAIN
        ):
            raise KeyEventException(
                "not a valid recovery inception key event. Invalid status."
            )

    def verify_unconfirmed(self):
        self.verify_fields(prev_public_key_hash_required=True)
        if (
            not self.txn.relationship
            and len(self.txn.outputs) == 1
            and self.txn.outputs[0].to == self.txn.prerotated_key_hash
            and not self.txn.coinbase  # may send only to itelf in rare circumstances
        ):
            raise KeyEventException(
                f"not a valid unconfirmed key event. invalid relationship, outputs, or prerotated_key_hash. txn={self.txn.transaction_signature}"
            )

        if is_branch_announcement(self.txn) and isinstance(
            self.txn.relationship, BranchAnnouncement
        ):
            self.verify_branch_announcement_payload()

        if self.status != KeyEventChainStatus.MEMPOOL:
            raise KeyEventException(
                "not a valid unconfirmed key event. Invalid status."
            )

    def verify_branch_announcement_payload(self):
        """Validate BranchAnnouncement relationship payload on an unconfirmed.

        Does not alter main pre/twice pairing — only checks both peer commit
        addresses and that neither collides with main-line hashes.
        """
        commit = get_branch_commit(self.txn)
        commit_next = get_branch_commit_next(self.txn)
        if not commit or not isinstance(commit, str):
            raise KeyEventException(
                "branch announcement missing prerotated_key_hash commit"
            )
        if not commit_next or not isinstance(commit_next, str):
            raise KeyEventException(
                "branch announcement missing twice_prerotated_key_hash commit"
            )
        if not Config().address_is_valid(commit):
            raise KeyEventException(
                f"branch announcement prerotated_key_hash is not a valid "
                f"address: {commit!r}"
            )
        if not Config().address_is_valid(commit_next):
            raise KeyEventException(
                f"branch announcement twice_prerotated_key_hash is not a valid "
                f"address: {commit_next!r}"
            )
        if commit == commit_next:
            raise KeyEventException(
                "branch announcement prerotated_key_hash and "
                "twice_prerotated_key_hash must differ"
            )

        main_hashes = {
            self.txn.public_key_hash,
            self.txn.prerotated_key_hash,
            self.txn.twice_prerotated_key_hash,
        }
        if commit in main_hashes or commit_next in main_hashes:
            raise KeyEventException(
                "branch announcement commit collides with a main-line key hash"
            )
        from yadacoin.core.branchannouncement import normalize_branch_type

        branch_type = getattr(self.txn.relationship, "branch_type", "") or ""
        if getattr(self.txn.relationship, "to_dict", None):
            raw_type = (self.txn.relationship.to_dict() or {}).get("type")
            if raw_type:
                branch_type = raw_type
        if branch_type:
            try:
                normalize_branch_type(branch_type)
            except ValueError as exc:
                raise KeyEventException(str(exc)) from exc

    def verify_confirming(self, latest_entry, onchain=False):
        self.verify_fields(prev_public_key_hash_required=True)

        if synthesized_rotation_index(self.txn) is not None:
            # Synthesized halves of a fused v8 transaction carry no outputs;
            # the single-output rule is relaxed for them (the unconfirmed
            # half carries the transaction's outputs).
            pass
        else:
            if len(self.txn.outputs) != 1:
                raise KeyEventSingleOutputException(
                    f"{self.flag.value.upper()} key event should only have a single output"
                )
            if (
                self.txn.outputs[0].to != self.txn.prerotated_key_hash
                and self.txn.outputs[0].to != latest_entry.prerotated_key_hash
            ):
                raise KeyEventPrerotatedKeyHashException(
                    f"{self.flag.value.upper()} key event output should equal the prerotated_key_hash"
                )
        if self.txn.relationship != "" and not is_recovers_inception(self.txn):
            raise KeyEventTransactionRelationshipException(
                f"{self.flag.value.upper()} key event attempts to populate relationship field. This is not allowed."
            )

        if (onchain and self.status == KeyEventChainStatus.MEMPOOL) or (
            not onchain and self.status == KeyEventChainStatus.ONCHAIN
        ):
            raise KeyEventException("not a valid confirming key event. Invalid status.")

    async def verify(
        self,
        batch_txns=None,
        block_index=None,
        use_mempool=False,
        allow_offchain_parent=None,
        extra_blocks=None,
    ):
        halves = iter_key_event_txns(self.txn)
        if len(halves) > 1:  # pragma: no cover - live regnet covers fused verification
            # A fused version 8 transaction verifies as its expansion: every
            # synthesized half is checked with the same rules as a legacy
            # single-rotation transaction, and consecutive halves are held to
            # the hash-link rules.
            for half in halves:
                await KeyEvent(
                    half,
                    flag=classify_key_event_flag(half),
                    status=self.status,
                    path=self.path,
                ).verify(
                    batch_txns=batch_txns,
                    block_index=block_index,
                    use_mempool=use_mempool,
                    allow_offchain_parent=allow_offchain_parent,
                    extra_blocks=extra_blocks,
                )
            for previous_half, next_half in zip(halves, halves[1:]):
                kel_hash_links_ok(previous_half, next_half)
            return

        if extra_blocks is None:
            extra_blocks = []
        # When verifying historical block data the predecessor must exist
        # on-chain; off-chain key_event_log entries are not a valid parent.
        # Default: allow when use_mempool is True (P2P / mempool path),
        # disallow when block_index is provided (block verification path).
        if allow_offchain_parent is None:
            allow_offchain_parent = use_mempool and block_index is None
        address = public_key_address(self.txn.public_key)
        if address != self.txn.public_key_hash:
            raise PublicKeyMismatchException(
                "transaction public_key does not correspond to public_key_hash"
            )
        self.enforce_key_type_transition()

        # Short-circuit for recovers-inception.  The generic predecessor
        # existence check below would fail because the recovering device's K_0
        # is brand-new and has no prior on-chain parent keyed by its own pkh.
        # All validation (delegator KEL lookup, Schnorr proof, single-use
        # invariant) is handled inside verify_recovery_inception().
        if is_recovers_inception(self.txn):
            await self.verify_recovery_inception(
                block_index=block_index, batch_txns=batch_txns, use_mempool=use_mempool
            )
            return

        # Only enforce the expired-key-event check for blocks at or above the
        # fork height.  Blocks accepted before this check was introduced (e.g.
        # block 597214) must still sync successfully, so we skip the check when
        # block_index is below CHECK_KEL_EXPIRED_SEND_FORK.  A None block_index
        # means the call came from mempool validation, where the check always
        # applies.
        if block_index is None or block_index >= CHAIN.CHECK_KEL_EXPIRED_SEND_FORK:
            if await self.sends_to_past_kel_entry(block_index=block_index):
                await self.config.mongo.async_db.miner_transactions.delete_one(
                    {"id": self.txn.transaction_signature}
                )
                raise KELException(
                    "Unconfirmed key event sends to an expired key event. Removing.",
                    txn=self.txn,
                )

        # Non-inception key events: enforce predecessor-existence rules.
        # Confirming entries (single output to prerotated_key_hash, no relationship) allow
        # one level of mempool chaining — their parent may be an unconfirmed entry in the
        # mempool.  Unconfirmed entries (carry relationship data or non-standard outputs)
        # always require an on-chain parent.
        if self.txn.prev_public_key_hash:
            # Derive classification from flag if already set, otherwise from txn properties.
            if self.flag is not None:
                is_confirming = self.flag == KeyEventFlag.CONFIRMING
            else:
                is_confirming = looks_like_confirming_key_event(self.txn)

            parent = await self.get_onchain_parent()
            if parent and parent.get("key_event"):
                _entry_fields = (
                    self.txn.rotations[0]
                    if getattr(self.txn, "rotations", None)
                    else self.txn
                )
                self.txn._branch_root_link = is_branch_link(
                    parent["key_event"].txn, _entry_fields
                )
                if self.txn._branch_root_link and not branch_root_fork_active(
                    block_index
                ):
                    raise KELException(
                        "Branch root key event not allowed before fork height "
                        f"{CHAIN.KEL_TREE_SPENDING_FORK}",
                        txn=self.txn,
                    )
            if not parent:
                if is_confirming:
                    if use_mempool:
                        # Confirming entries may chain off an unconfirmed mempool parent.
                        parent = await self.config.mongo.async_db.miner_transactions.find_one(
                            _mempool_kel_or(
                                "PUBLIC_KEY_HASH", self.txn.prev_public_key_hash
                            )
                        )
                        if parent:
                            return
                    if not parent:
                        if batch_txns:
                            parent = next(
                                (
                                    t
                                    for t in batch_txns
                                    if t.public_key_hash
                                    == self.txn.prev_public_key_hash
                                    or getattr(
                                        t,
                                        "confirming_public_key_hash",
                                        None,
                                    )
                                    == self.txn.prev_public_key_hash
                                ),
                                None,
                            )
                            if parent:
                                return
                    if not parent:
                        if extra_blocks:
                            for block in extra_blocks:
                                if (
                                    block_index is not None
                                    and getattr(block, "index", None) is not None
                                    and block.index > block_index
                                ):
                                    continue
                                for t in block.transactions:
                                    if (
                                        t.public_key_hash
                                        == self.txn.prev_public_key_hash
                                    ):
                                        return
                    # Also accept a parent already stored in key_event_log
                    # (sent in a previous delta gossip round).
                    if allow_offchain_parent:
                        kel_parent = (
                            await self.config.mongo.async_db.key_event_log.find_one(
                                {"public_key_hash": self.txn.prev_public_key_hash}
                            )
                        )
                        if kel_parent:
                            return
                    if not parent:
                        raise KELExceptionPredecessorNotYetInMempool(
                            "Confirming key event rejected: predecessor key event not found "
                            "on-chain or in the mempool.",
                            txn=self.txn,
                        )
                else:
                    if batch_txns:
                        parent = next(
                            (
                                t
                                for t in batch_txns
                                if t.public_key_hash == self.txn.prev_public_key_hash
                                or getattr(
                                    t,
                                    "confirming_public_key_hash",
                                    None,
                                )
                                == self.txn.prev_public_key_hash
                            ),
                            None,
                        )
                        if parent:
                            return
                    if use_mempool:
                        # Also allow parent already in the mempool (e.g. inception
                        # not yet mined — practical for long block times).
                        parent = await self.config.mongo.async_db.miner_transactions.find_one(
                            _mempool_kel_or(
                                "PUBLIC_KEY_HASH", self.txn.prev_public_key_hash
                            )
                        )
                        if parent:
                            return
                    # Also accept a parent already stored in key_event_log
                    # (sent in a previous delta gossip round).
                    if allow_offchain_parent:
                        kel_parent = (
                            await self.config.mongo.async_db.key_event_log.find_one(
                                {"public_key_hash": self.txn.prev_public_key_hash}
                            )
                        )
                        if kel_parent:
                            return
                    if extra_blocks:
                        for block in extra_blocks:
                            if (
                                block_index is not None
                                and getattr(block, "index", None) is not None
                                and block.index > block_index
                            ):
                                continue
                            for t in block.transactions:
                                if t.public_key_hash == self.txn.prev_public_key_hash:
                                    return
                    raise KELException(
                        "Unconfirmed key event rejected: predecessor key event is not yet "
                        "confirmed on-chain or present in the mempool.",
                        txn=self.txn,
                    )

        if await self.txn.is_already_onchain(
            block_index=block_index, extra_blocks=extra_blocks
        ):
            raise KELException("Key event is already onchain", txn=self.txn)

    async def sends_to_past_kel_entry(self, block_index=None):
        return False  # we're no longer checking past KEL entries

    async def get_onchain_parent(self):
        """Return the on-chain KEL parent of this entry, if any.

        When ``prev_public_key_hash`` is set, prefer
        ``public_key_hash == prev`` (direct hop).  Fallback hash-link match
        (parent.pre == our pkh or parent.twice == our pre) is accepted only
        if the parent's ``public_key_hash`` equals our prev — so a skipped-key
        coinbase cannot attach to a grandparent via twice alone.

        When prev is empty (inception / legacy callers), use the hash-link
        query only.
        """
        parent = rotation_sibling_parent(self.txn)
        if parent is not None:
            return {
                "key_event": KeyEvent(
                    parent,
                    flag=classify_key_event_flag(parent),
                    status=KeyEventChainStatus.MEMPOOL,
                )
            }

        config = Config()
        prev = self.txn.prev_public_key_hash or ""
        result = None

        if prev:
            res = config.mongo.async_db.blocks.aggregate(
                [
                    {
                        "$match": _blocks_kel_or(
                            "PUBLIC_KEY_HASH",
                            prev,
                        )
                    },
                    {"$unwind": "$transactions"},
                    {
                        "$match": _blocks_kel_or(
                            "PUBLIC_KEY_HASH",
                            prev,
                        )
                    },
                    {"$limit": 1},
                ]
            )
            result = await res.to_list(length=None)

        if not result:
            res = config.mongo.async_db.blocks.aggregate(
                [
                    {
                        "$match": {
                            "$or": [
                                _blocks_kel_or(
                                    "TWICE_PREROTATED_KEY_HASH",
                                    self.txn.prerotated_key_hash,
                                ),
                                _blocks_kel_or(
                                    "PREROTATED_KEY_HASH",
                                    self.txn.public_key_hash,
                                ),
                                _blocks_kel_or(
                                    "PREROTATED_KEY_HASH",
                                    prev,
                                ),
                            ]
                        }
                    },
                    {"$unwind": "$transactions"},
                    {
                        "$match": {
                            "$or": [
                                _blocks_kel_or(
                                    "TWICE_PREROTATED_KEY_HASH",
                                    self.txn.prerotated_key_hash,
                                ),
                                _blocks_kel_or(
                                    "PREROTATED_KEY_HASH",
                                    self.txn.public_key_hash,
                                ),
                                _blocks_kel_or(
                                    "PREROTATED_KEY_HASH",
                                    prev,
                                ),
                            ]
                        }
                    },
                    {"$limit": 1},
                ]
            )
            result = await res.to_list(length=None)

        if result:
            from yadacoin.core.block import Block

            txn = Transaction.from_dict(result[0]["transactions"])
            # When the child declares a prev, the parent must be that address.
            # A fused v8 parent is resolved to the matching rotation element:
            # the first half can carry a relationship (e.g. a branch
            # announcement), while the last half is the normal KEL tip.
            if prev and getattr(txn, "rotations", None):
                halves = iter_key_event_txns(txn)
                match = next(
                    (half for half in halves if half.public_key_hash == prev),
                    None,
                )
                if match is not None:
                    txn = match
                elif txn.public_key_hash != prev:
                    return None
            elif prev and txn.public_key_hash != prev:
                return None
            try:
                block_proxy = type(
                    "BlockProxy",
                    (),
                    {"public_key": result[0].get("public_key", "")},
                )()
                txn.coinbase = Block.is_coinbase(block_proxy, txn)
            except Exception:
                txn.coinbase = False
            key_event = KeyEvent(
                txn,
                flag=classify_key_event_flag(txn),
                status=KeyEventChainStatus.ONCHAIN,
            )
            return {"key_event": key_event}
        return None

    async def get_mempool_parent(self):
        """Return the mempool parent entry for this key event, or None.

        Checks miner_transactions for an entry whose twice_prerotated_key_hash
        matches our prerotated_key_hash, or whose prerotated_key_hash matches
        our public_key_hash.  Used when the parent entry has been broadcast to
        the mempool but not yet mined (e.g. inception not yet on-chain).
        """
        parent = rotation_sibling_parent(self.txn)
        if parent is not None:
            return {
                "key_event": KeyEvent(
                    parent,
                    flag=classify_key_event_flag(parent),
                    status=KeyEventChainStatus.MEMPOOL,
                )
            }

        config = Config()
        doc = await config.mongo.async_db.miner_transactions.find_one(
            {
                "$or": [
                    _mempool_kel_or(
                        "TWICE_PREROTATED_KEY_HASH",
                        self.txn.prerotated_key_hash,
                    ),
                    _mempool_kel_or(
                        "PREROTATED_KEY_HASH",
                        self.txn.public_key_hash,
                    ),
                ]
            }
        )
        if doc:
            txn = Transaction.from_dict(doc)
            key_event = KeyEvent(
                txn,
                flag=classify_key_event_flag(txn),
                status=KeyEventChainStatus.MEMPOOL,
            )
            return {"key_event": key_event}
        return None

    def _txn_is_kel_child(
        self, txn, exclude_txn_sig=None, direct_only=False, include_branch=False
    ):
        """True if *txn* links as a KEL child of this entry (not self).

        When ``direct_only`` is True, only ``prev_public_key_hash == our
        public_key_hash`` counts.  Used for same-block batch checks where a
        single direct child is valid and prerotated/twice hop matches would
        false-positive on unconfirmed+confirming pairs.

        Branch-root children are excluded unless ``include_branch`` is set;
        they occupy a committed branch slot rather than the normal next slot.
        """
        if txn is None:
            return False
        if not include_branch and is_branch_link(self.txn, txn):
            return False
        pkh = self.txn.public_key_hash or ""
        pre = self.txn.prerotated_key_hash or ""
        twice = self.txn.twice_prerotated_key_hash or ""
        try:
            sig = txn.transaction_signature
            if sig == self.txn.transaction_signature:
                return False
            if exclude_txn_sig and sig == exclude_txn_sig:
                return False
        except Exception:
            pass
        t_pkh = getattr(txn, "public_key_hash", None) or ""
        if t_pkh and t_pkh == pkh:
            return False
        t_prev = getattr(txn, "prev_public_key_hash", None) or ""
        t_pre = getattr(txn, "prerotated_key_hash", None) or ""
        if pkh and t_prev == pkh:
            return True
        if direct_only:
            return False
        if pre and (t_pkh == pre or t_prev == pre):
            return True
        if twice and (t_prev == twice or t_pre == twice):
            return True
        return False

    def _key_event_from_child_txn(self, txn, block_public_key=None):
        from yadacoin.core.block import Block

        try:
            block_proxy = type(
                "BlockProxy",
                (),
                {"public_key": block_public_key or ""},
            )()
            txn.coinbase = Block.is_coinbase(block_proxy, txn)
        except Exception:
            txn.coinbase = False
        return KeyEvent(
            txn,
            flag=classify_key_event_flag(txn),
            status=KeyEventChainStatus.ONCHAIN,
        )

    async def get_onchain_child(
        self,
        block_index=None,
        batch_txns=None,
        extra_blocks=None,
        exclude_txn_sig=None,
    ):
        """Return an on-chain KEL child of this entry, if any.

        A child is any confirmed entry that claims this entry as predecessor
        (``prev_public_key_hash == our public_key_hash``) or that occupies the
        next committed hop (``public_key_hash == our prerotated_key_hash``).

        Also treats corrupt jump entries as children: if something on-chain
        has ``prev`` equal to our ``prerotated`` or ``twice_prerotated``, the
        tip was already wrongly extended.  That must never happen on a valid
        chain; detecting it here rejects further extensions (and gap-fill)
        of a corrupted parent rather than treating the jump as legitimate.

        When verifying an inbound / fork chain, pass ``extra_blocks`` (and
        optional ``batch_txns`` / ``block_index``). Heights covered by
        ``extra_blocks`` are treated as replaced by the fork view — children
        that exist only on the local losing branch must not reject the inbound
        KEL extension.

        Same-block ``batch_txns``: a single direct child is valid (the entry
        under verification). Only a *second* distinct direct child in that
        batch is treated as a conflict.
        """
        if extra_blocks is None:
            extra_blocks = []
        if batch_txns is None:
            batch_txns = []

        pkh = self.txn.public_key_hash or ""
        pre = self.txn.prerotated_key_hash or ""
        twice = self.txn.twice_prerotated_key_hash or ""
        or_clauses = []
        if pkh:
            or_clauses.append(_blocks_kel_or("PREV_PUBLIC_KEY_HASH", pkh))
        if pre:
            or_clauses.append(_blocks_kel_or("PUBLIC_KEY_HASH", pre))
            or_clauses.append(_blocks_kel_or("PREV_PUBLIC_KEY_HASH", pre))
        if twice:
            or_clauses.append(_blocks_kel_or("PREV_PUBLIC_KEY_HASH", twice))
            or_clauses.append(_blocks_kel_or("PREROTATED_KEY_HASH", twice))
        if not or_clauses and not batch_txns and not extra_blocks:
            return None

        # Same-block batch: a single direct child is valid. Only two or more
        # distinct direct children of this parent in the batch is a conflict.
        batch_children_by_sig = {}
        for t in batch_txns:
            if self._txn_is_kel_child(t, direct_only=True):
                sig = getattr(t, "transaction_signature", None)
                if sig is not None:
                    batch_children_by_sig[sig] = t
        if len(batch_children_by_sig) >= 2:
            for sig, t in batch_children_by_sig.items():
                if exclude_txn_sig and sig == exclude_txn_sig:
                    continue
                return self._key_event_from_child_txn(t)
            # Fallback: return any (should not happen if exclude is one of them)
            return self._key_event_from_child_txn(
                next(iter(batch_children_by_sig.values()))
            )

        fork_indices = set()
        for block in extra_blocks:
            idx = getattr(block, "index", None)
            if idx is not None:
                fork_indices.add(idx)
            if block_index is not None and idx is not None and idx > block_index:
                # Future inbound blocks are not yet committed relative to
                # the entry under verification.
                continue
            # Prior fork heights: any child is a real extension on the inbound
            # chain. Same height as the block under verification is handled via
            # batch_txns (multi-child rule); skip double-counting here.
            same_height = (
                block_index is not None and idx is not None and idx == block_index
            )
            if same_height:
                continue
            for txn in getattr(block, "transactions", None) or []:
                if self._txn_is_kel_child(txn, exclude_txn_sig=exclude_txn_sig):
                    return self._key_event_from_child_txn(
                        txn, getattr(block, "public_key", None)
                    )

        if not or_clauses:
            return None

        config = Config()
        pipeline = [
            {"$match": {"$or": or_clauses}},
            {"$unwind": "$transactions"},
            {"$match": {"$or": or_clauses}},
            {"$limit": 20},
        ]
        res = config.mongo.async_db.blocks.aggregate(pipeline)
        result = await res.to_list(length=None)
        for row in result or []:
            # Heights present in the inbound fork are replaced; skip them.
            if row.get("index") in fork_indices:
                continue
            if (
                block_index is not None
                and row.get("index") is not None
                and row["index"] >= block_index
            ):
                # Same-height children are batch_txns; later heights are not
                # yet committed relative to the block under verification.
                # Mempool (block_index is None) still sees the full chain.
                continue

            txn = Transaction.from_dict(row["transactions"])
            if not self._txn_is_kel_child(txn, exclude_txn_sig=exclude_txn_sig):
                continue
            return self._key_event_from_child_txn(txn, row.get("public_key", ""))
        return None


class KELHashCollectionException(Exception):
    pass


class KELResult(Sequence):
    """Ordered KEL plus the set of addresses that have appeared in it.

    ``build_from_public_key`` returns one of these instead of a bare list so
    that consumers (e.g. ``KeyEvent.verify``) can test membership in the KEL's
    address space in O(1) without re-scanning the log.  It is a
    :class:`collections.abc.Sequence` over the underlying transaction list, so
    existing call sites that use ``kel[-1]``, ``len(kel)``, ``for e in kel``,
    and list comprehensions keep working unchanged.
    """

    __slots__ = ("_log", "addresses")

    def __init__(self, log, addresses=None):
        self._log = log
        if addresses is None:
            addresses = KeyEventLog.addresses_from_log(log)
        self.addresses = (
            addresses if isinstance(addresses, frozenset) else frozenset(addresses)
        )

    def __getitem__(self, index):
        return self._log[index]

    def __len__(self):
        return len(self._log)

    def __iter__(self):
        return iter(self._log)

    def __eq__(self, other):
        if isinstance(other, KELResult):
            return self._log == other._log
        if isinstance(other, list):
            return self._log == other
        return NotImplemented

    def __hash__(self):
        return hash(tuple(self._log))

    def __repr__(self):
        return f"KELResult(len={len(self._log)}, addresses={len(self.addresses)})"


class KELHashCollection:
    def __init__(self):
        self.twice_prerotated_key_hashes = {}
        self.prerotated_key_hashes = {}
        self.public_key_hashes = {}
        self.prev_public_key_hashes = {}

    @classmethod
    async def init_async(cls, block: "Block", verify_only=False):
        self = cls()
        self.config = Config()
        for transaction in block.transactions[:]:
            try:
                self.add(transaction)
            except KELHashCollectionException as e:
                if verify_only:
                    raise e
                self.config.app_log.info(f"Txn removed from block: {e}")
                block.transactions.remove(transaction)
                await self.config.mongo.async_db.miner_transactions.delete_one(
                    {"id": transaction.transaction_signature}
                )
                continue
            for half in iter_key_event_txns(transaction):
                if half is transaction:
                    continue
                try:
                    self.add(half)
                except KELHashCollectionException:
                    # The fused transaction's root scalars already occupy the
                    # element-0 keys; only non-overlapping confirming halves are
                    # needed for parent lookup.
                    pass
        return self

    def add(self, transaction):
        if transaction.twice_prerotated_key_hash:
            if (
                transaction.twice_prerotated_key_hash
                in self.twice_prerotated_key_hashes
            ):
                raise KELHashCollectionException(
                    "Duplication key event in mempool. Removing. (twice_prerotated_key_hash)"
                )
            self.twice_prerotated_key_hashes[transaction.twice_prerotated_key_hash] = (
                transaction
            )

        if transaction.prerotated_key_hash:
            if transaction.prerotated_key_hash in self.prerotated_key_hashes:
                raise KELHashCollectionException(
                    "Duplication key event in mempool. Removing. (prerotated_key_hash)"
                )
            self.prerotated_key_hashes[transaction.prerotated_key_hash] = transaction

        if transaction.public_key_hash:
            if transaction.public_key_hash in self.public_key_hashes:
                raise KELHashCollectionException(
                    "Duplication key event in mempool. Removing. (public_key_hash)"
                )
            self.public_key_hashes[transaction.public_key_hash] = transaction

        existing_prev = self.prev_public_key_hashes.get(
            transaction.prev_public_key_hash
        )
        branch_exempt = (
            is_branch_root_entry(transaction)
            or getattr(transaction, "_branch_root_link", False)
            or is_branch_link(
                self.public_key_hashes.get(transaction.prev_public_key_hash),
                transaction,
            )
        )
        if transaction.prev_public_key_hash:
            # Branch roots share their predecessor with normal-line structure
            # (the branch root names the announcing entry while the announcement
            # also confirms the next main key); exclude verified branch links
            # from the blunt uniqueness rule.
            if (
                not is_recovers_inception(transaction)
                and not branch_exempt
                and existing_prev is not None
            ):
                raise KELHashCollectionException(
                    "Duplication key event in mempool. Removing. (prev_public_key_hash)"
                )
            if not is_recovers_inception(transaction) and not branch_exempt:
                self.prev_public_key_hashes[transaction.prev_public_key_hash] = (
                    transaction
                )


class KeyEventLog:
    base_key_event: KeyEvent = None
    unconfirmed_key_event: KeyEvent = None
    confirming_key_event: KeyEvent = None
    path: str = None

    @staticmethod
    async def init_async(
        key_event: KeyEvent = None,
        hash_collection: KELHashCollection = None,
        block_index: int = None,
        batch_txns=None,
        use_mempool=False,
        extra_blocks=None,
    ):
        self = KeyEventLog()
        self.config = Config()

        if extra_blocks is None:
            extra_blocks = []

        # A fused version 8 transaction contributes one key-event entry per
        # expanded element.  Verify each synthesized half on its own, then
        # check the pairwise hash links, then fall through to the normal
        # single-entry logic with the unconfirmed half and a hash collection
        # that also indexes the synthesized halves so the confirming half is
        # found through the usual lookups.
        halves = iter_key_event_txns(key_event.txn)
        if len(halves) > 1:  # pragma: no cover - live regnet covers fused verification
            hash_collection = _augment_hash_collection(hash_collection, halves)
            for half in halves:
                await KeyEvent(
                    half,
                    flag=classify_key_event_flag(half),
                    status=key_event.status,
                ).verify(
                    batch_txns=batch_txns,
                    block_index=block_index,
                    use_mempool=use_mempool,
                    extra_blocks=extra_blocks,
                )
            for prev_half, next_half in zip(halves, halves[1:]):
                verify_kel_step(
                    prev_half, next_half, previous_onchain=False, latest_entry=prev_half
                )
            key_event = KeyEvent(
                halves[0],
                flag=key_event.flag,
                status=key_event.status,
                path=key_event.path,
            )

        # Recovery short-circuit: a {"recovers": ...} inception is a brand new
        # KEL whose only structural link to the prior KEL is via
        # prev_public_key_hash + the embedded ZKP.  Validate it specially so
        # the normal parent/child / hash-collection checks do not reject it.
        if is_recovers_inception(key_event.txn):
            latest_index = self.config.LatestBlock.block.index
            if latest_index < CHAIN.KEL_RECOVERY_FORK:
                raise KELRecoveryNotActivatedException(
                    "KEL recovery is not yet active at this block height"
                )
            await key_event.verify_recovery_inception(
                block_index=block_index, batch_txns=batch_txns, use_mempool=use_mempool
            )
            key_event.flag = KeyEventFlag.INCEPTION
            key_event.path = "recovery"
            self.base_key_event = key_event
            self.path = "recovery"
            return self

        # step 1: if transaction is tracked on-chain in an existing key event log
        result = await key_event.get_onchain_parent()
        # Only look for a mempool parent when there is no on-chain parent and
        # this is not an inception (prev_public_key_hash must be set).
        mempool_result = None
        if not result and key_event.txn.prev_public_key_hash:
            mempool_result = await key_event.get_mempool_parent()
        # Only the tip of key_event.txn's own KEL is ever needed below (every
        # use is entire_log[-1]), so get_latest is used instead of rebuilding
        # the whole chain.
        latest_entry = await KeyEventLog.get_latest(key_event.txn.public_key)
        branch_link = bool(
            result
            and result["key_event"]
            and is_branch_link(result["key_event"].txn, key_event.txn)
        )
        if branch_link and not branch_root_fork_active(block_index):
            raise FatalKeyEventException(
                "Branch root key event not allowed before fork height "
                f"{CHAIN.KEL_TREE_SPENDING_FORK}"
            )
        if result and result["key_event"]:
            # step 1.1: If found, check that this entry is the latest entry, if not, raise exception
            if branch_link:
                existing_branch = await IdentityChainView(
                    block_index=block_index,
                    batch_txns=batch_txns,
                    extra_blocks=extra_blocks,
                    use_mempool=bool(use_mempool and block_index is None),
                ).find_by_pkh(key_event.txn.public_key_hash)
                if existing_branch is not None and getattr(
                    existing_branch, "transaction_signature", None
                ) != getattr(key_event.txn, "transaction_signature", None):
                    raise FatalKeyEventException(
                        "branch root key is already used on chain.",
                        other_txn_to_delete=hash_collection.prerotated_key_hashes.get(
                            key_event.txn.twice_prerotated_key_hash
                        ),
                    )
                onchain_child = None
            else:
                onchain_child = await result["key_event"].get_onchain_child(
                    block_index=block_index,
                    batch_txns=batch_txns,
                    extra_blocks=extra_blocks,
                    exclude_txn_sig=getattr(key_event.txn, "transaction_signature", None),
                )
            if onchain_child:
                # Parent already extended on-chain.  Allow only the identical
                # already-on-chain entry (re-validation); any other child means
                # this txn would skip or fork the KEL tip.
                same_entry = (
                    key_event.txn.twice_prerotated_key_hash
                    == onchain_child.txn.twice_prerotated_key_hash
                    and key_event.txn.prerotated_key_hash
                    == onchain_child.txn.prerotated_key_hash
                    and key_event.txn.public_key_hash
                    == onchain_child.txn.public_key_hash
                )
                if not same_entry:
                    raise FatalKeyEventException(
                        "key_event.txn has onchain parent that already has an onchain child.",
                        other_txn_to_delete=hash_collection.prerotated_key_hashes.get(  # get the confirming key event if present
                            key_event.txn.twice_prerotated_key_hash
                        ),
                    )

            # check if public key hash and prev public key hash match
            if (
                result["key_event"].txn.public_key_hash
                != key_event.txn.prev_public_key_hash
            ):
                raise FatalKeyEventException(
                    "key_event.txn onchain parent public_key_hash does not equal key_event.txn.prev_public_key_hash",
                    other_txn_to_delete=hash_collection.prerotated_key_hashes.get(  # get the confirming key event if present
                        key_event.txn.twice_prerotated_key_hash
                    ),
                )

            # step 1.2: if not onchain child is found then check if it's confirming or unconfirmed

            # assign confirming key event and flag
            if key_event.txn.prev_public_key_hash and (
                looks_like_confirming_key_event(key_event.txn)
                or (
                    not key_event.txn.relationship
                    and not getattr(key_event.txn, "coinbase", False)
                    and len(key_event.txn.outputs) == 1
                    and latest_entry
                    and key_event.txn.outputs[0].to == latest_entry.prerotated_key_hash
                )
            ):
                key_event.flag = KeyEventFlag.CONFIRMING
                key_event.path = "1"
                self.confirming_key_event = key_event

                # assign inception/onchain key event and flag
                result["key_event"].path = "1"
                self.base_key_event = result["key_event"]
                self.path = "1"

            # assign unconfirmed key event and flag
            else:
                past_key_event = await key_event.sends_to_past_kel_entry(
                    block_index=block_index
                )
                if past_key_event:
                    raise FatalKeyEventException(
                        "Unconfirmed key event sends to past key event.",
                        other_txn_to_delete=hash_collection.prerotated_key_hashes.get(  # get the confirming key event if present
                            key_event.txn.twice_prerotated_key_hash
                        ),
                    )
                parent_event = result["key_event"]
                key_event.flag = KeyEventFlag.UNCONFIRMED
                key_event.path = "1.5"
                self.unconfirmed_key_event = key_event
                parent_event.path = "1.5"
                self.base_key_event = parent_event
                self.path = "1.5"

                # assign confirming key event and flag
                if (
                    key_event.txn.twice_prerotated_key_hash
                    in hash_collection.prerotated_key_hashes
                ):
                    self.confirming_key_event = KeyEvent(
                        hash_collection.prerotated_key_hashes[
                            key_event.txn.twice_prerotated_key_hash
                        ],
                        KeyEventFlag.CONFIRMING,
                        KeyEventChainStatus.MEMPOOL,
                        "1",
                    )
                else:
                    raise FatalKeyEventException(
                        "No confirming key event present in hash_collection.",
                        other_txn_to_delete=hash_collection.prerotated_key_hashes.get(  # get the confirming key event if present
                            key_event.txn.twice_prerotated_key_hash
                        ),
                    )

        # step 1.5: mempool parent found — inception (or previous rotation) not yet mined.
        # Allows chaining KEL entries in the mempool before the parent is confirmed on-chain.
        # Skip if the hash_collection already has a non-inception entry at
        # key_event.txn.prerotated_key_hash — that means step 2.2 (hash_collection path)
        # should handle it instead (e.g. unconfirmed + confirming in the same block).
        elif (
            mempool_result
            and mempool_result["key_event"]
            and not (
                key_event.txn.prerotated_key_hash
                in hash_collection.twice_prerotated_key_hashes
                and hash_collection.twice_prerotated_key_hashes[
                    key_event.txn.prerotated_key_hash
                ].prev_public_key_hash
            )
        ):
            parent_event = mempool_result["key_event"]

            if parent_event.txn.public_key_hash != key_event.txn.prev_public_key_hash:
                raise FatalKeyEventException(
                    "key_event.txn mempool parent public_key_hash does not equal key_event.txn.prev_public_key_hash",
                    other_txn_to_delete=hash_collection.prerotated_key_hashes.get(
                        key_event.txn.twice_prerotated_key_hash
                    ),
                )

            if key_event.txn.prev_public_key_hash and (
                looks_like_confirming_key_event(key_event.txn)
                or (
                    not key_event.txn.relationship
                    and not getattr(key_event.txn, "coinbase", False)
                    and len(key_event.txn.outputs) == 1
                    and latest_entry
                    and key_event.txn.outputs[0].to == latest_entry.prerotated_key_hash
                )
            ):
                # If the mempool parent is itself an UNCONFIRMED key event
                # (it carries a relationship), then key_event is the confirming
                # child of that unconfirmed event, not the direct confirming
                # child of the base.  The lineage is
                # base -> unconfirmed(parent) -> confirming(key_event).  Thread
                # the parent in as the unconfirmed_key_event and resolve the
                # grandparent as the base so the standard scenarios apply.
                if (
                    parent_event.flag == KeyEventFlag.UNCONFIRMED
                    or parent_event.txn.relationship
                ):
                    parent_event.flag = KeyEventFlag.UNCONFIRMED
                    parent_event.path = "1.5b"
                    key_event.flag = KeyEventFlag.CONFIRMING
                    key_event.path = "1.5b"
                    self.unconfirmed_key_event = parent_event
                    self.confirming_key_event = key_event
                    grandparent = await parent_event.get_onchain_parent()
                    if not grandparent and use_mempool:
                        grandparent = await parent_event.get_mempool_parent()

                    if not grandparent and batch_txns:
                        grandparent = next(
                            (
                                t
                                for t in batch_txns
                                if t.public_key_hash
                                == parent_event.txn.prev_public_key_hash
                            ),
                            None,
                        )
                    if grandparent and grandparent["key_event"]:
                        grandparent["key_event"].path = "1.5b"
                        self.base_key_event = grandparent["key_event"]
                        self.path = "1.5b"
                    else:
                        raise FatalKeyEventException(
                            f"Unconfirmed key event has no on-chain or mempool base key event. {key_event.txn.transaction_signature}",
                            other_txn_to_delete=hash_collection.prerotated_key_hashes.get(
                                key_event.txn.twice_prerotated_key_hash
                            ),
                        )
                else:
                    key_event.flag = KeyEventFlag.CONFIRMING
                    key_event.path = "1.5"
                    self.confirming_key_event = key_event
                    parent_event.path = "1.5"
                    self.base_key_event = parent_event
                    self.path = "1.5"
            else:
                past_key_event = await key_event.sends_to_past_kel_entry(
                    block_index=block_index
                )
                if past_key_event:
                    raise FatalKeyEventException(
                        "Unconfirmed key event sends to past key event.",
                        other_txn_to_delete=hash_collection.prerotated_key_hashes.get(
                            key_event.txn.twice_prerotated_key_hash
                        ),
                    )

                key_event.flag = KeyEventFlag.UNCONFIRMED
                key_event.path = "1.6"
                self.unconfirmed_key_event = key_event
                parent_event.path = "1.6"
                self.base_key_event = parent_event

                if (
                    key_event.txn.twice_prerotated_key_hash
                    in hash_collection.prerotated_key_hashes
                ):
                    self.confirming_key_event = KeyEvent(
                        hash_collection.prerotated_key_hashes[
                            key_event.txn.twice_prerotated_key_hash
                        ],
                        KeyEventFlag.CONFIRMING,
                        KeyEventChainStatus.MEMPOOL,
                        "1.5",
                    )
                else:
                    raise FatalKeyEventException(
                        "No confirming key event present in hash_collection.",
                        other_txn_to_delete=hash_collection.prerotated_key_hashes.get(
                            key_event.txn.twice_prerotated_key_hash
                        ),
                    )

        # step 2: If onchain parent not found
        # Check within this hash_collection for an off-chain parent
        elif (
            key_event.txn.public_key_hash not in hash_collection.prerotated_key_hashes
            and key_event.txn.prerotated_key_hash
            not in hash_collection.twice_prerotated_key_hashes
            and key_event.txn.public_key_hash
            not in hash_collection.twice_prerotated_key_hashes
            and not key_event.txn.prev_public_key_hash
        ):
            # step 2.1 if parent is not found, this is an inception key event
            # assign inception key event and flag
            key_event.flag = KeyEventFlag.INCEPTION
            key_event.path = "2.1"
            self.base_key_event = key_event
            self.path = "2.1"
        else:
            # step 2.2 if parent is not found in blockchain, this should be a confirming key event
            # with an unconfirmed key event in the mempool as well.
            #
            # Historically we rejected the case where the grandparent (an
            # inception or previous confirming) was also present in the
            # same hash_collection.  That restriction is no longer valid:
            # the block-generation fixpoint cleanup pass intentionally
            # admits inception + unconfirmed + confirming triplets in a
            # single block, and the lookup below (prerotated_key_hash in
            # twice_prerotated_key_hashes) still selects the correct
            # unconfirmed parent in that case.

            # Figure out if this event looks like a confirming event by its own
            # txn properties: no relationship, single output that ends at its
            # prerotated_key_hash.  Hash-collection cross-links can be
            # ambiguous in long chains (a txn can appear on both sides
            # simultaneously), so we use txn-properties to choose the role.
            looks_confirming = looks_like_confirming_key_event(key_event.txn)

            if looks_confirming and (
                key_event.txn.prerotated_key_hash
                in hash_collection.twice_prerotated_key_hashes
            ):
                key_event.flag = KeyEventFlag.CONFIRMING
                key_event.path = "2.2"
                self.confirming_key_event = key_event

                unconfirmed_key_event = KeyEvent(
                    hash_collection.twice_prerotated_key_hashes[
                        key_event.txn.prerotated_key_hash
                    ],
                    KeyEventFlag.UNCONFIRMED,
                    KeyEventChainStatus.MEMPOOL,
                    "2.2",
                )

                self.unconfirmed_key_event = unconfirmed_key_event
                self.path = "2.2"
                result = await unconfirmed_key_event.get_onchain_parent()
                if result and result["key_event"]:
                    result["key_event"].path = "2.2"
                    self.base_key_event = result["key_event"]
                else:
                    # Check batch_txns for the parent — it may be in the same
                    # block being validated, not yet on-chain.
                    parent_in_batch = None
                    if batch_txns:
                        parent_in_batch = next(
                            (
                                t
                                for t in batch_txns
                                if t.public_key_hash
                                == unconfirmed_key_event.txn.prev_public_key_hash
                            ),
                            None,
                        )
                    if parent_in_batch:
                        self.base_key_event = KeyEvent(
                            parent_in_batch,
                            flag=classify_key_event_flag(parent_in_batch),
                            status=KeyEventChainStatus.MEMPOOL,
                            path="2.2",
                        )
                    elif use_mempool and block_index is None:
                        mempool_base = await unconfirmed_key_event.get_mempool_parent()
                        if mempool_base and mempool_base["key_event"]:
                            mempool_base["key_event"].path = "2.2"
                            self.base_key_event = mempool_base["key_event"]
                        else:
                            raise KELException(
                                "No on-chain or mempool key event found for unconfirmed key event.",
                                txn=key_event.txn,
                            )
                    elif extra_blocks:
                        parent_in_extra_blocks = None
                        for block in extra_blocks:
                            if (
                                block_index is not None
                                and getattr(block, "index", None) is not None
                                and block.index > block_index
                            ):
                                continue
                            for t in block.transactions:
                                if (
                                    t.public_key_hash
                                    == unconfirmed_key_event.txn.prev_public_key_hash
                                ):
                                    parent_in_extra_blocks = t
                                    break
                            if parent_in_extra_blocks:
                                break
                        if parent_in_extra_blocks:
                            self.base_key_event = KeyEvent(
                                parent_in_extra_blocks,
                                flag=classify_key_event_flag(parent_in_extra_blocks),
                                status=KeyEventChainStatus.MEMPOOL,
                                path="2.2",
                            )
                    else:
                        raise KELException(
                            "No on-chain key event found for unconfirmed key event.",
                            txn=key_event.txn,
                        )

            elif (
                key_event.txn.twice_prerotated_key_hash
                in hash_collection.prerotated_key_hashes
            ):
                # This is an unconfirmed rotation whose confirming child is
                # present in the same hash_collection.
                key_event.flag = KeyEventFlag.UNCONFIRMED
                key_event.path = "2.5"
                self.unconfirmed_key_event = key_event
                self.path = "2.5"

                confirming_txn = hash_collection.prerotated_key_hashes[
                    key_event.txn.twice_prerotated_key_hash
                ]
                self.confirming_key_event = KeyEvent(
                    confirming_txn,
                    KeyEventFlag.CONFIRMING,
                    KeyEventChainStatus.MEMPOOL,
                    "2.5",
                )

                if (
                    key_event.txn.prerotated_key_hash
                    in hash_collection.twice_prerotated_key_hashes
                ):
                    parent_txn = hash_collection.twice_prerotated_key_hashes[
                        key_event.txn.prerotated_key_hash
                    ]
                    self.base_key_event = KeyEvent(
                        parent_txn,
                        flag=classify_key_event_flag(parent_txn),
                        status=KeyEventChainStatus.MEMPOOL,
                        path="2.5",
                    )
                else:
                    # Check batch_txns for the parent — it may be in the same
                    # block being validated, not yet tracked in hash_collection.
                    parent_in_batch = None
                    if batch_txns:
                        parent_in_batch = next(
                            (
                                t
                                for t in batch_txns
                                if t.public_key_hash
                                == key_event.txn.prev_public_key_hash
                            ),
                            None,
                        )
                    if parent_in_batch:
                        self.base_key_event = KeyEvent(
                            parent_in_batch,
                            flag=classify_key_event_flag(parent_in_batch),
                            status=KeyEventChainStatus.MEMPOOL,
                            path="2.5",
                        )
                    elif use_mempool and block_index is None:
                        mempool_base = await key_event.get_mempool_parent()
                        if mempool_base and mempool_base["key_event"]:
                            mempool_base["key_event"].path = "2.5"
                            self.base_key_event = mempool_base["key_event"]
                        else:
                            raise KELException(
                                "No on-chain or mempool key event found for unconfirmed key event.",
                                txn=key_event.txn,
                            )
                    elif extra_blocks:
                        parent_in_extra_blocks = None
                        for block in extra_blocks:
                            if (
                                block_index is not None
                                and getattr(block, "index", None) is not None
                                and block.index > block_index
                            ):
                                continue
                            for t in block.transactions:
                                if (
                                    t.public_key_hash
                                    == key_event.txn.prev_public_key_hash
                                ):
                                    parent_in_extra_blocks = t
                                    break
                            if parent_in_extra_blocks:
                                break
                        if parent_in_extra_blocks:
                            self.base_key_event = KeyEvent(
                                parent_in_extra_blocks,
                                flag=classify_key_event_flag(parent_in_extra_blocks),
                                status=KeyEventChainStatus.MEMPOOL,
                                path="2.5",
                            )
                    else:
                        raise KELException(
                            "No on-chain key event found for unconfirmed key event.",
                            txn=key_event.txn,
                        )

            elif not getattr(key_event.txn, "coinbase", False):
                raise KELException(
                    "No onchain key event for unconfirmed key event.",
                    txn=key_event.txn,
                )

            else:
                raise FatalKeyEventException(
                    "No unconfirmed or confirming key event present in hash_collection.",
                    other_txn_to_delete=hash_collection.prerotated_key_hashes.get(
                        key_event.txn.twice_prerotated_key_hash
                    ),
                )

        # check that KEL is one of five scenarios.
        # 1. Inception
        if (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.INCEPTION
            and self.base_key_event.status == KeyEventChainStatus.MEMPOOL
            and not self.unconfirmed_key_event
            and not self.confirming_key_event
        ):
            self.base_key_event.verify_inception()

        # 2. Inception and confirming
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.INCEPTION
            and self.base_key_event.status == KeyEventChainStatus.ONCHAIN
            and not self.unconfirmed_key_event
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            # we don't need to check if the onchain key event is an inception or not.
            # If prev_hash has is not set, then it must be an inception which is enforced by rule 1
            self.base_key_event.verify_inception(onchain=True)
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 3. onchain confirming and confirming
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.CONFIRMING
            and self.base_key_event.status == KeyEventChainStatus.ONCHAIN
            and not self.unconfirmed_key_event
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            self.base_key_event.verify_confirming(latest_entry, onchain=True)
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 3b. Onchain unconfirmed base + confirming (mempool).
        # Occurs in fork scenarios where the unconfirmed event was already mined
        # (along with its original confirming pair) in a different block at the same
        # height.  The on-chain unconfirmed base has already been validated; only the
        # incoming confirming event needs to be checked.
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.UNCONFIRMED
            and self.base_key_event.status == KeyEventChainStatus.ONCHAIN
            and not self.unconfirmed_key_event
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 4. Inception, unconfirmed, and confirming
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.INCEPTION
            and self.base_key_event.status == KeyEventChainStatus.ONCHAIN
            and self.unconfirmed_key_event
            and self.unconfirmed_key_event.flag == KeyEventFlag.UNCONFIRMED
            and self.unconfirmed_key_event.status == KeyEventChainStatus.MEMPOOL
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            self.base_key_event.verify_inception(onchain=True)
            self.unconfirmed_key_event.verify_unconfirmed()
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 5. Onchain confirming, unconfirmed, and confirming
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.CONFIRMING
            and self.base_key_event.status == KeyEventChainStatus.ONCHAIN
            and self.unconfirmed_key_event
            and self.unconfirmed_key_event.flag == KeyEventFlag.UNCONFIRMED
            and self.unconfirmed_key_event.status == KeyEventChainStatus.MEMPOOL
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            self.base_key_event.verify_confirming(latest_entry, onchain=True)
            self.unconfirmed_key_event.verify_unconfirmed()
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 6. Mempool inception + confirming (mempool) — inception not yet mined
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.INCEPTION
            and self.base_key_event.status == KeyEventChainStatus.MEMPOOL
            and not self.unconfirmed_key_event
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            self.base_key_event.verify_inception()
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 7. Mempool inception + unconfirmed (mempool) + confirming (mempool)
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.INCEPTION
            and self.base_key_event.status == KeyEventChainStatus.MEMPOOL
            and self.unconfirmed_key_event
            and self.unconfirmed_key_event.flag == KeyEventFlag.UNCONFIRMED
            and self.unconfirmed_key_event.status == KeyEventChainStatus.MEMPOOL
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            self.base_key_event.verify_inception()
            self.unconfirmed_key_event.verify_unconfirmed()
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 8. Mempool confirming base (prev rotation unconfirmed/not yet mined) + confirming (mempool)
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.CONFIRMING
            and self.base_key_event.status == KeyEventChainStatus.MEMPOOL
            and not self.unconfirmed_key_event
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            self.base_key_event.verify_confirming(latest_entry)
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 9. Mempool confirming base + unconfirmed (mempool) + confirming (mempool)
        elif (
            self.base_key_event
            and self.base_key_event.flag == KeyEventFlag.CONFIRMING
            and self.base_key_event.status == KeyEventChainStatus.MEMPOOL
            and self.unconfirmed_key_event
            and self.unconfirmed_key_event.flag == KeyEventFlag.UNCONFIRMED
            and self.unconfirmed_key_event.status == KeyEventChainStatus.MEMPOOL
            and self.confirming_key_event
            and self.confirming_key_event.flag == KeyEventFlag.CONFIRMING
            and self.confirming_key_event.status == KeyEventChainStatus.MEMPOOL
        ):
            self.base_key_event.verify_confirming(latest_entry)
            self.unconfirmed_key_event.verify_unconfirmed()
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 10. Branch root: signed BranchAnnouncement is the base and the
        # branch's first entry is an unconfirmed spend with its confirming
        # sibling in the same batch/mempool.
        elif (
            self.base_key_event
            and self.unconfirmed_key_event
            and self.confirming_key_event
            and is_branch_link(
                self.base_key_event.txn, self.unconfirmed_key_event.txn
            )
        ):
            if self.base_key_event.status == KeyEventChainStatus.MEMPOOL:
                self.base_key_event.verify_unconfirmed()  # pragma: no cover - mempool-base branch scenario
            self.unconfirmed_key_event.verify_unconfirmed()
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        # 11. Branch root that is itself confirming-shaped (single-output
        # rotation) with an unconfirmed announcing base.
        elif (  # pragma: no cover - mempool-base branch scenario
            self.base_key_event
            and self.confirming_key_event
            and not self.unconfirmed_key_event
            and is_branch_link(
                self.base_key_event.txn, self.confirming_key_event.txn
            )
        ):  # pragma: no cover
            if self.base_key_event.status == KeyEventChainStatus.MEMPOOL:
                self.base_key_event.verify_unconfirmed()
            self.confirming_key_event.verify_confirming(latest_entry)
            self.verify_links()

        else:
            raise KELException(
                "Invalid KEL scenario",
                txn=(
                    self.confirming_key_event.txn
                    if self.confirming_key_event
                    else (self.base_key_event.txn if self.base_key_event else None)
                ),
            )
        return self

    def verify_links(self):
        if (
            self.base_key_event
            and self.unconfirmed_key_event
            and self.confirming_key_event
        ):
            self.verify_base_and_unconfirmed()
            self.verify_unconfirmed_and_confirming()
            return

        if self.base_key_event and self.confirming_key_event:
            self.verify_base_and_confirming()
            return

    def verify_base_and_unconfirmed(self):
        if is_branch_link(
            self.base_key_event.txn, self.unconfirmed_key_event.txn
        ):
            return
        if (
            self.base_key_event.txn.twice_prerotated_key_hash
            != self.unconfirmed_key_event.txn.prerotated_key_hash
        ):
            raise KELException(
                "Mismatch: base_key_event.txn.twice_prerotated_key_hash does not match unconfirmed_key_event.txn.prerotated_key_hash",
                txn=self.base_key_event.txn,
            )
        if (
            self.base_key_event.txn.prerotated_key_hash
            != self.unconfirmed_key_event.txn.public_key_hash
        ):
            raise KELException(
                "Mismatch: base_key_event.txn.prerotated_key_hash does not match unconfirmed_key_event.txn.public_key_hash",
                txn=self.base_key_event.txn,
            )
        if (
            self.base_key_event.txn.public_key_hash
            != self.unconfirmed_key_event.txn.prev_public_key_hash
        ):
            raise KELException(
                "Mismatch: base_key_event.txn.public_key_hash does not match unconfirmed_key_event.txn.prev_public_key_hash",
                txn=self.base_key_event.txn,
            )

    def verify_unconfirmed_and_confirming(self):
        if (
            self.unconfirmed_key_event.txn.twice_prerotated_key_hash
            != self.confirming_key_event.txn.prerotated_key_hash
        ):
            raise KELException(
                "Mismatch: unconfirmed_key_event.txn.twice_prerotated_key_hash does not match confirming_key_event.txn.prerotated_key_hash",
                txn=self.unconfirmed_key_event.txn,
            )
        if (
            self.unconfirmed_key_event.txn.prerotated_key_hash
            != self.confirming_key_event.txn.public_key_hash
        ):
            raise KELException(
                "Mismatch: unconfirmed_key_event.txn.prerotated_key_hash does not match confirming_key_event.txn.public_key_hash",
                txn=self.unconfirmed_key_event.txn,
            )
        if (
            self.unconfirmed_key_event.txn.public_key_hash
            != self.confirming_key_event.txn.prev_public_key_hash
        ):
            raise KELException(
                "Mismatch: unconfirmed_key_event.txn.public_key_hash does not match confirming_key_event.txn.prev_public_key_hash",
                txn=self.unconfirmed_key_event.txn,
            )

    def verify_base_and_confirming(self):
        if is_branch_link(
            self.base_key_event.txn, self.confirming_key_event.txn
        ):
            return
        if (
            self.base_key_event.txn.twice_prerotated_key_hash
            != self.confirming_key_event.txn.prerotated_key_hash
        ):
            raise KELException(
                "Mismatch: base_key_event.txn.twice_prerotated_key_hash does not match confirming_key_event.txn.prerotated_key_hash",
                txn=self.base_key_event.txn,
            )
        if (
            self.base_key_event.txn.prerotated_key_hash
            != self.confirming_key_event.txn.public_key_hash
        ):
            raise KELException(
                "Mismatch: base_key_event.txn.prerotated_key_hash does not match confirming_key_event.txn.public_key_hash",
                txn=self.base_key_event.txn,
            )
        if (
            self.base_key_event.txn.public_key_hash
            != self.confirming_key_event.txn.prev_public_key_hash
        ):
            raise KELException(
                "Mismatch: base_key_event.txn.public_key_hash does not match confirming_key_event.txn.prev_public_key_hash",
                txn=self.base_key_event.txn,
            )

    @staticmethod
    async def find_recovery_successor(public_key_hash, onchain_only=False):
        """Return the recovers-inception that succeeds the KEL whose tip is
        *public_key_hash*, or None.

        The successor is uniquely identified by:
          * ``prev_public_key_hash == public_key_hash``
          * a well-formed ``{"recovers": ...}`` relationship

        Searches the mempool first (unless *onchain_only*), then on-chain
        blocks.  Checking mempool first ensures that a pending recovery whose
        KEL tip is still unconfirmed is found correctly after multiple
        consecutive recoveries.  Returns the Transaction object or None.
        """
        config = Config()

        if not onchain_only:
            mempool_cursor = config.mongo.async_db.miner_transactions.find(
                _mempool_kel_or("PREV_PUBLIC_KEY_HASH", public_key_hash)
            )
            async for doc in mempool_cursor:
                txn = Transaction.from_dict(doc)
                if is_recovers_inception(txn):
                    txn.mempool = True
                    return txn

        cursor = config.mongo.async_db.blocks.aggregate(
            [
                {"$match": _blocks_kel_or("PREV_PUBLIC_KEY_HASH", public_key_hash)},
                {"$unwind": "$transactions"},
                {"$match": _blocks_kel_or("PREV_PUBLIC_KEY_HASH", public_key_hash)},
            ]
        )
        rows = await cursor.to_list(length=None)
        for row in rows:
            txn = Transaction.from_dict(row["transactions"])
            if is_recovers_inception(txn):
                return txn

        return None

    @staticmethod
    async def build_from_public_key(
        public_key,
        onchain_only=False,
        follow_recovery=True,
    ):
        """Build the ordered KEL for *public_key*.

        When *onchain_only* is True the forward-walk stops at the confirmed
        blockchain tip: mempool entries are never appended.  This is important
        for output-routing validation so that a pending (unconfirmed) rotation
        sitting in the mempool is never mistaken for the "latest" KEL entry.

        When *follow_recovery* is True (default) the forward-walk crosses
        ``{"recovers": ...}`` recovery boundaries: once the natural rotation
        chain exhausts, the search looks for a recovers-inception whose
        ``prev_public_key_hash`` equals the current tip's ``public_key_hash``
        and continues walking into the new KEL.  Set False when validating a
        recovery itself (to avoid feedback loops) or when consumers want only
        the segment up to the first recovery boundary.
        """
        config = Config()

        log = await KeyEventLog.get_log(
            public_key=public_key,
            onchain_only=onchain_only,
            follow_recovery=follow_recovery,
        )

        result = KELResult(log)
        if hasattr(config, "key_log_debug") and config.key_log_debug:
            config.app_log.debug(
                "build_from_public_key done public_key=%s log_len=%d addresses=%d",
                public_key[:16],
                len(log),
                len(result.addresses),
            )

        return result

    @staticmethod
    def addresses_from_log(log):
        """Collect every address field that appears on KEL entries in *log*."""
        addresses = set()
        for txn in log or []:
            for field in (
                "public_key_hash",
                "prerotated_key_hash",
                "twice_prerotated_key_hash",
                "prev_public_key_hash",
            ):
                for val in all_rotation_hash_values(txn, field):
                    if isinstance(val, str) and val:
                        addresses.add(val)
        return frozenset(addresses)

    @staticmethod
    async def get_branch_tree_docs(inception_pkh):
        """Return off-chain branch docs (``key_event_log``) under *inception_pkh*.

        Branch docs (roots and ratchet entries) carry
        ``inception_public_key_hash`` pointing at the main identity inception
        and ``branch_inception_public_key_hash`` naming the branch root key.
        Superseded branch roots and their entries are excluded. Nested
        branches are followed to a fixed point through the branch commit
        addresses so the whole identity tree is walked.
        """
        if not inception_pkh:
            return []
        config = Config()
        if getattr(config, "mongo", None) is None:
            return []
        collection = config.mongo.async_db.key_event_log
        docs = {}
        branch_roots = {inception_pkh}
        expanded = set()

        async def _load(query):
            try:
                rows = await collection.find(query).to_list(2000)
            except Exception:
                return
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                if row.get("superseded") is True:
                    continue
                key = (
                    row.get("branch_inception_public_key_hash") or "",
                    int(row.get("counter") or 0),
                    row.get("id") or row.get("public_key_hash") or "",
                )
                docs[key] = row
                for field in (
                    "branch_inception_public_key_hash",
                    "branch_commit",
                    "branch_commit_next",
                ):
                    val = row.get(field)
                    if isinstance(val, str) and val:
                        branch_roots.add(val)

        await _load({"inception_public_key_hash": inception_pkh})
        for _ in range(8):
            pending = sorted(branch_roots - expanded)
            if not pending:
                break
            expanded.update(pending)
            await _load({"branch_inception_public_key_hash": {"$in": pending}})
            await _load({"inception_public_key_hash": {"$in": pending}})
        docs_list = list(docs.values())
        revoked = await KeyEventLog.get_revoked_branch_inceptions(
            inception_pkh, docs_list
        )
        if revoked:
            branch_ids = {
                row.get("branch_inception_public_key_hash") or ""
                for row in docs_list
            }
            address_to_branch = {}
            for row in docs_list:
                bid = row.get("branch_inception_public_key_hash") or ""
                if not bid:
                    continue
                for field in (
                    "public_key_hash",
                    "prerotated_key_hash",
                    "twice_prerotated_key_hash",
                ):
                    val = row.get(field)
                    if isinstance(val, str) and val:
                        address_to_branch[val] = bid
            parent = {}
            for row in docs_list:
                bid = row.get("branch_inception_public_key_hash") or ""
                if not bid:
                    continue
                candidate = row.get("inception_public_key_hash") or ""
                if candidate not in branch_ids:
                    candidate = ""
                txn = row.get("txn")
                if isinstance(txn, dict):
                    signer = txn.get("public_key_hash") or ""
                    if not signer and txn.get("public_key"):
                        try:
                            from bitcoin.wallet import P2PKHBitcoinAddress

                            signer = str(
                                P2PKHBitcoinAddress.from_pubkey(
                                    bytes.fromhex(str(txn.get("public_key")))
                                )
                            )
                        except Exception:
                            signer = ""
                    parent_bid = address_to_branch.get(signer) if signer else ""
                    if parent_bid and parent_bid != bid:
                        candidate = parent_bid
                if candidate:
                    parent[bid] = candidate
            filtered = []
            for row in docs_list:
                bid = row.get("branch_inception_public_key_hash") or ""
                seen = set()
                cur = bid
                is_revoked = False
                while cur and cur not in seen:
                    if cur in revoked:
                        is_revoked = True
                        break
                    seen.add(cur)
                    nxt = parent.get(cur) or ""
                    cur = "" if (not nxt or nxt == inception_pkh) else nxt
                if not is_revoked:
                    filtered.append(row)
            return filtered
        return docs_list

    @staticmethod
    async def get_revoked_branch_inceptions(inception_pkh, docs=None):
        """Branch root keys (``prerotated_key_hash``) revoked on-chain/mempool.

        A ``RevocationAnnouncement`` whose reference resolves to a
        ``BranchAnnouncement`` transaction revokes that branch root. Matching
        branch docs and all nested descendants are excluded from the identity
        tree.
        """
        config = Config()
        if getattr(config, "mongo", None) is None:
            return set()
        db = config.mongo.async_db
        references = set()
        try:
            cursor = db.blocks.find(
                {"transactions.relationship.revocation": {"$exists": True}},
                {"transactions": 1},
            )
            async for block in cursor:
                for txn in block.get("transactions") or []:
                    rel = txn.get("relationship")
                    if not isinstance(rel, dict):
                        continue
                    inner = rel.get("revocation")
                    if isinstance(inner, dict) and inner.get("grant_transaction_id"):
                        references.add(str(inner["grant_transaction_id"]))
        except Exception:
            pass
        try:
            cursor = db.miner_transactions.find(
                {"relationship.revocation": {"$exists": True}},
                {"relationship": 1, "id": 1, "transaction_signature": 1},
            )
            async for txn in cursor:
                rel = txn.get("relationship")
                if not isinstance(rel, dict):
                    continue
                inner = rel.get("revocation")
                if isinstance(inner, dict) and inner.get("grant_transaction_id"):
                    references.add(str(inner["grant_transaction_id"]))
        except Exception:
            pass
        if not references:
            return set()
        referenced = {}

        async def _collect(query, id_fields):
            try:
                cursor = db.blocks.find(query, {"transactions": 1})
            except Exception:
                return
            try:
                async for block in cursor:
                    for txn in block.get("transactions") or []:
                        tid = txn.get("id") or txn.get("transaction_signature") or ""
                        if tid in references:
                            referenced[tid] = txn
            except Exception:
                pass

        await _collect({"transactions.id": {"$in": sorted(references)}}, None)
        try:
            cursor = db.miner_transactions.find(
                {"id": {"$in": sorted(references)}},
                {"relationship": 1, "id": 1, "transaction_signature": 1},
            )
            async for txn in cursor:
                tid = txn.get("id") or txn.get("transaction_signature") or ""
                if tid in references:
                    referenced[tid] = txn
        except Exception:
            pass
        revoked = set()
        for txn in referenced.values():
            rel = txn.get("relationship")
            if not isinstance(rel, dict):
                continue
            inner = rel.get("branch")
            if not isinstance(inner, dict):
                continue
            kp0 = inner.get("prerotated_key_hash")
            if isinstance(kp0, str) and kp0:
                revoked.add(kp0)
        return revoked

    @staticmethod
    def branch_tree_addresses_from_docs(docs):
        """Collect every address that appears in a branch tree doc."""
        addresses = set()
        for doc in docs or []:
            if not isinstance(doc, dict):
                continue
            for field in (
                "public_key_hash",
                "prerotated_key_hash",
                "twice_prerotated_key_hash",
                "prev_public_key_hash",
                "branch_commit",
                "branch_commit_next",
                "confirming_public_key_hash",
            ):
                val = doc.get(field)
                if isinstance(val, str) and val:
                    addresses.add(val)
        return frozenset(addresses)

    @staticmethod
    async def is_identity_tree_tip(address, inception_pkh):
        """Local branch discovery only. This is not spending authority.

        The live tip is the highest-counter non-superseded doc for a branch;
        its ``public_key_hash`` is the current signer and its
        ``prerotated_key_hash`` the precommitted next key.
        """
        if not address or not inception_pkh:
            return False
        docs = await KeyEventLog.get_branch_tree_docs(inception_pkh)
        if not docs:
            return False
        tips = {}
        for doc in docs:
            branch = doc.get("branch_inception_public_key_hash") or ""
            if not branch:
                continue
            counter = int(doc.get("counter") or 0)
            current = tips.get(branch)
            if current is None or counter >= current[0]:
                tips[branch] = (counter, doc)
        for _counter, doc in tips.values():
            if address in (
                doc.get("public_key_hash"),
                doc.get("prerotated_key_hash"),
            ):
                return True
        return False

    @staticmethod
    async def get_kel_addresses(
        address=None,
        public_key=None,
        onchain_only=True,
        follow_recovery=True,
    ):
        """Return all wallet addresses belonging to the KEL for *address*/*public_key*.

        Used by balance and UTXO aggregation so any KEL entry address reports the
        full identity balance (cross-key spending can unlock prior entries).
        When the address is not part of a KEL, returns ``frozenset({address})``.

        Resolves via ``get_inception`` so funded ``prerotated_key_hash`` addresses
        (not only current signer ``public_key_hash``) still expand to the full KEL.
        """
        if not address and not public_key:
            return frozenset()
        if not address and public_key:
            try:
                address = public_key_address(public_key)
            except Exception:
                return frozenset()

        try:
            log = await KeyEventLog.get_log(
                public_key=public_key,
                address=address,
                onchain_only=onchain_only,
                follow_recovery=follow_recovery,
            )
        except Exception:
            return frozenset({address}) if address else frozenset()

        if not log:
            return frozenset({address}) if address else frozenset()

        addresses = set(KeyEventLog.addresses_from_log(log))
        if address:
            addresses.add(address)
        if onchain_only:
            return frozenset(addresses)
        # Include local branch addresses for discovery, not ledger validation.
        try:
            tree_inception = None
            for entry in log:
                ip = getattr(entry, "inception_public_key_hash", None)
                if ip:
                    tree_inception = ip
                    break
            if not tree_inception:
                tree_inception = getattr(
                    log[0], "inception_public_key_hash", None
                ) or getattr(log[0], "public_key_hash", None)
            if tree_inception:
                branch_docs = await KeyEventLog.get_branch_tree_docs(
                    tree_inception
                )
                addresses |= KeyEventLog.branch_tree_addresses_from_docs(
                    branch_docs
                )
        except Exception:
            pass
        return frozenset(addresses)

    @staticmethod
    async def get_log(
        public_key=None,
        address=None,
        onchain_only=False,
        follow_recovery=True,
    ):
        """Return the ordered KEL for *public_key* or *address*.

        Prefers inception resolution so any KEL address field (signer,
        prerotated, twice-prerotated) can load the full tagged log.
        """
        config = Config()
        if not public_key and not address:
            return []

        inception_pkh = None
        try:
            inception = await KeyEventLog.get_inception(
                public_key=public_key,
                address=address,
                onchain_only=onchain_only,
                follow_recovery=follow_recovery,
            )
            if inception is not None:
                inception_pkh = getattr(
                    inception, "inception_public_key_hash", None
                ) or getattr(inception, "public_key_hash", None)
        except Exception:
            inception_pkh = None

        if not inception_pkh:
            latest = await KeyEventLog.get_latest(
                public_key=public_key, address=address, onchain_only=onchain_only
            )
            if latest is None:
                return []
            inception_pkh = getattr(
                latest, "inception_public_key_hash", None
            ) or getattr(latest, "public_key_hash", None)
        if not inception_pkh:
            return []
        cursor = config.mongo.async_db.blocks.aggregate(
            [
                {"$match": {"transactions.inception_public_key_hash": inception_pkh}},
                {
                    "$project": {
                        "transactions": {
                            "$filter": {
                                "input": "$transactions",
                                "as": "txn",
                                "cond": {
                                    "$eq": [
                                        "$$txn.inception_public_key_hash",
                                        inception_pkh,
                                    ]
                                },
                            }
                        }
                    }
                },
                {"$unwind": "$transactions"},
                {"$sort": {"transactions.counter": 1}},
            ]
        )
        rows = await cursor.to_list(length=None)
        log = [Transaction.from_dict(row["transactions"]) for row in rows]

        if not onchain_only:
            mempool_cursor = config.mongo.async_db.miner_transactions.find(
                {"inception_public_key_hash": inception_pkh}
            )
            async for doc in mempool_cursor:
                log.append(Transaction.from_dict(doc))

        return KeyEventLog.collapse_duplicate_inceptions(log)

    @staticmethod
    def collapse_duplicate_inceptions(log):
        """Return a distinct KEL, ignoring historical duplicate inceptions.

        Pre-fork chain data accepted multiple empty-prev inceptions for the
        same identity. Extra roots are not rotations; consumers that used
        ``len(log)`` as derivation depth then walked once per duplicate.
        Real rotations still have a ``prev_public_key_hash``.

        Prefer the longest hash-linked chain from an empty-prev root so
        each ``public_key_hash`` appears once. Fall back to first-inception
        plus distinct hashes when links cannot be reconstructed.
        """
        if not log:
            return log

        def _field(txn, name):
            if isinstance(txn, dict):
                val = txn.get(name)
            else:
                val = getattr(txn, name, None)
            return val or ""

        def _prev(txn):
            return _field(txn, "prev_public_key_hash")

        def _pkh(txn):
            return _field(txn, "public_key_hash")

        collapsed_simple = []
        seen_inception = False
        seen_pkh = set()
        for txn in log:
            if not _prev(txn):
                if seen_inception:
                    continue
                seen_inception = True
            k = _pkh(txn)
            if k:
                if k in seen_pkh:
                    continue
                seen_pkh.add(k)
            collapsed_simple.append(txn)

        roots = []
        seen_root_pkh = set()
        children = {}
        for txn in log:
            prev = _prev(txn)
            pkh = _pkh(txn)
            if not prev:
                if pkh and pkh in seen_root_pkh:
                    continue
                if pkh:
                    seen_root_pkh.add(pkh)
                roots.append(txn)
                continue
            children.setdefault(prev, []).append(txn)

        def walk(start):
            chain = [start]
            seen = set()
            start_pkh = _pkh(start)
            if start_pkh:
                seen.add(start_pkh)
            cur = start
            while True:
                nxts = children.get(_pkh(cur)) or []
                chosen = None
                for n in nxts:
                    npkh = _pkh(n)
                    if npkh and npkh in seen:
                        continue
                    chosen = n
                    break
                if chosen is None:
                    break
                chain.append(chosen)
                npkh = _pkh(chosen)
                if npkh:
                    seen.add(npkh)
                cur = chosen
            return chain

        if roots and any(_pkh(r) for r in roots):
            best = []
            for root in roots:
                chain = walk(root)
                if len(chain) > len(best):
                    best = chain
            if len(best) > 1 or len(collapsed_simple) <= 1:
                return best

        return collapsed_simple

    @staticmethod
    def _inception_tag(value):
        """Normalize an inception tag or inception-bearing object to a string."""
        if value is None:
            return None
        if isinstance(value, str):
            return value or None
        tag = getattr(value, "inception_public_key_hash", None)
        if isinstance(tag, str) and tag:
            return tag
        pkh = getattr(value, "public_key_hash", None)
        if isinstance(pkh, str) and pkh:
            return pkh
        return None

    @staticmethod
    async def spending_addresses(txn, *, block_index=None, batch_txns=None, extra_blocks=None):
        """Revealed signers on the spend's signed predecessor path.

        A commitment to a future key is not proof that its owner joined this
        identity. Neither local branch logs nor unsigned inception/counter tags
        are part of this walk. The block validator verifies each event's signatures.
        """
        address = public_key_address(txn.public_key)
        if not txn.are_kel_fields_populated():
            return frozenset({address})

        candidates = {}
        replaced = set()

        def add_candidate(entry):
            tip = entry.rotations[-1] if entry.rotations else entry
            if tip.public_key_hash:
                candidates[tip.public_key_hash] = entry

        for block in extra_blocks or ():
            replaced.add(block.index)
            if block_index is None or block.index < block_index:
                for entry in block.transactions:
                    add_candidate(entry)
        for entry in batch_txns or ():
            add_candidate(entry)

        bounds = {}
        if block_index is not None:
            bounds["$lt"] = block_index
        if replaced:
            bounds["$nin"] = sorted(replaced)
        addresses = set()
        current = txn
        while True:
            for event in current.rotations or (current,):
                signer = event.public_key_hash
                if not signer or signer != public_key_address(event.public_key):
                    raise KELException("KEL spend requires a revealed signer", txn=txn)
                if signer in addresses:
                    raise KELException("Repeated signer in spending history", txn=txn)
                addresses.add(signer)

            prev = current.prev_public_key_hash
            if not prev:
                return frozenset(addresses)
            parent = candidates.get(prev)
            if parent is None:
                query = _blocks_kel_or("PUBLIC_KEY_HASH", prev)
                if bounds:
                    query["index"] = bounds
                row = await Config().mongo.async_db.blocks.find_one(
                    query,
                    {"transactions": {"$elemMatch": _mempool_kel_or("PUBLIC_KEY_HASH", prev)}},
                    sort=[("index", -1)],
                )
                if not row or not row.get("transactions"):
                    raise KELException("Missing signed spending ancestor", txn=txn)
                parent = Transaction.from_dict(row["transactions"][0])

            tip = parent.rotations[-1] if parent.rotations else parent
            if is_recovers_inception(current):
                if tip.public_key_hash != prev:
                    raise KELException("Unlinked recovery predecessor", txn=txn)
            else:
                kel_hash_links_ok(tip, current)
            current = parent

    @staticmethod
    async def is_same_kel(public_key_hash_a, public_key_hash_b, onchain_only=False):
        """Return True if *public_key_a* and *public_key_b* are in the same
        KEL (i.e., share the same inception), False otherwise.

        This is a convenience wrapper around ``get_inception`` that avoids
        building the full KELs for both keys.
        """
        inception_a = await KeyEventLog.get_inception(
            address=public_key_hash_a, onchain_only=onchain_only
        )
        inception_b = await KeyEventLog.get_inception(
            address=public_key_hash_b, onchain_only=onchain_only
        )
        if inception_a is None or inception_b is None:
            return False
        root = KeyEventLog._inception_tag(inception_a)
        return bool(root and root == KeyEventLog._inception_tag(inception_b))

    @staticmethod
    async def kel_spend_conflict(
        public_key_a,
        public_key_b,
        inception_a=None,
        inception_b=None,
        onchain_only=True,
    ):
        """True when two spenders conflict for the same UTXO input id.

        Same public key always conflicts. Distinct keys conflict only when they
        share a KEL inception.

        On-chain / address resolution is authoritative when both sides resolve.
        Inception tags are used only when resolution cannot prove same/distinct
        (e.g. pool tip keys not yet on-chain). Callers must strip untrusted
        peer/mempool tags and derive local tags before relying on this path.
        """
        if not public_key_a or not public_key_b:
            return False
        if public_key_a == public_key_b:
            return True

        tag_a = KeyEventLog._inception_tag(inception_a)
        tag_b = KeyEventLog._inception_tag(inception_b)

        try:
            addr_a = public_key_address(public_key_a)
        except Exception:
            addr_a = None
        try:
            addr_b = public_key_address(public_key_b)
        except Exception:
            addr_b = None

        if addr_a and addr_a == addr_b:
            return True
        if not (addr_a or tag_a) or not (addr_b or tag_b):
            return False

        # Resolve each side independently. A missing tip can use its locally
        # derived tag; a failed lookup must not turn into permission to spend.
        async def identity(address, tag):
            if not address:
                return tag
            entry = await KeyEventLog.get_inception(
                address=address, onchain_only=onchain_only
            )
            return KeyEventLog._inception_tag(entry) or tag or address

        a = await identity(addr_a, tag_a)
        b = await identity(addr_b, tag_b)
        return bool(a and a == b)

    @staticmethod
    async def get_latest(
        public_key=None,
        address=None,
        onchain_only=False,
        follow_recovery=True,
        segment_only=False,
    ):
        """Return the latest (tip) KEL entry for *public_key* — the mirror
        image of ``get_inception``.

        Locates the entry whose own ``public_key_hash`` equals this key's
        address (checking ``blocks`` then ``miner_transactions``, exactly
        like a single step of the forward walk).  If that entry is already
        tagged with ``inception_public_key_hash``/``counter``, the tip is
        fetched directly via :meth:`_latest_from_inception_tag` — a single
        sorted query, no walking required.

        If the entry has not been tagged yet, ``get_inception`` is used to
        walk back to the true inception, the KEL is then walked forward and
        tagged end to end (the same bookkeeping ``build_from_public_key``
        performs), and the last entry reached is returned.  Once this has
        run once for a given KEL, every subsequent ``get_latest`` call for
        any key in that KEL hits the fast path above.
        """
        config = Config()
        if address is None:
            address = public_key_address(public_key)

        result = config.mongo.async_db.blocks.aggregate(
            [
                {
                    "$match": _blocks_kel_or("PUBLIC_KEY_HASH", address),
                },
                {"$unwind": "$transactions"},
                {
                    "$match": _blocks_kel_or("PUBLIC_KEY_HASH", address),
                },
            ]
        )
        res = await result.to_list(length=1)
        if res:
            txn = Transaction.from_dict(res[0]["transactions"])
        else:
            if onchain_only:
                return None
            result_mempool = await config.mongo.async_db.miner_transactions.find_one(
                _mempool_kel_or("PUBLIC_KEY_HASH", address),
            )
            if not result_mempool:
                return None
            txn = Transaction.from_dict(result_mempool)
            txn.mempool = True

        if (
            getattr(txn, "inception_public_key_hash", None)
            and getattr(txn, "counter", None) is not None
        ):
            if hasattr(config, "key_log_debug") and config.key_log_debug:
                config.app_log.debug(
                    "get_latest public_key=%s address=%s already tagged "
                    "inception_public_key_hash=%s counter=%s — fast lookup",
                    public_key[:16],
                    address,
                    txn.inception_public_key_hash,
                    txn.counter,
                )
            latest = await KeyEventLog._latest_from_inception_tag(
                txn.inception_public_key_hash, onchain_only=onchain_only
            )
            if latest is not None:
                walked = await KeyEventLog._walk_forward(
                    latest, public_key, onchain_only=onchain_only
                )
                return walked
            # Tag existed but the sorted lookup came up empty (shouldn't
            # normally happen) — fall through to the slow path below.

        if hasattr(config, "key_log_debug") and config.key_log_debug:
            config.app_log.debug(
                "get_latest public_key=%s address=%s untagged — walking back "
                "via get_inception to orient and tag the KEL",
                public_key[:16],
                address,
            )
        inception = await KeyEventLog.get_inception(
            public_key,
            onchain_only=onchain_only,
            follow_recovery=follow_recovery,
            segment_only=segment_only,
        )
        if inception is None:
            return txn

        if hasattr(config, "key_log_debug") and config.key_log_debug:
            config.app_log.debug(
                "get_latest public_key=%s inception_tagged=%s — walking forward "
                "and tagging every entry",
                public_key[:16],
                bool(getattr(inception, "inception_public_key_hash", None)),
            )
        return await KeyEventLog._walk_forward(
            inception,
            public_key,
            onchain_only=onchain_only,
            follow_recovery=follow_recovery,
        )

    @staticmethod
    async def _walk_forward(
        start_entry, public_key, onchain_only=False, follow_recovery=True
    ):
        """Walk forward from *start_entry* via ``prerotated_key_hash`` links,
        tagging any untagged successors until the chain is exhausted.

        If *start_entry* is not yet tagged (no ``inception_public_key_hash``),
        it is tagged as the inception (counter=0) before the walk begins.
        Already-tagged same-inception successors are followed (not stopped
        on) so the true tip is reached even when intermediate entries were
        tagged earlier.  Untagged successors are tagged with
        ``start_entry.counter + 1``, ``+ 2``, etc.

        Returns the final tip entry reached (which may be *start_entry*
        itself if there are no successors).
        """
        config = Config()
        inception_pkh = getattr(start_entry, "inception_public_key_hash", None)
        counter = getattr(start_entry, "counter", None)

        if inception_pkh is None or counter is None:
            inception_pkh = start_entry.public_key_hash
            start_entry.inception_public_key_hash = inception_pkh
            start_entry.counter = 0
            await KeyEventLog._tag_kel_entry_in_mongo(start_entry)
            counter = 0

        txn = start_entry
        forward_iter = 0
        visited = set()  # public_key_hash — cycle guard

        while True:
            forward_iter += 1
            pkh = getattr(txn, "public_key_hash", None)
            if pkh:
                if pkh in visited:
                    break
                visited.add(pkh)
            address = txn.prerotated_key_hash

            result = config.mongo.async_db.blocks.aggregate(
                [
                    {
                        "$match": _blocks_kel_or("PUBLIC_KEY_HASH", address),
                    },
                    {"$unwind": "$transactions"},
                    {
                        "$match": _blocks_kel_or("PUBLIC_KEY_HASH", address),
                    },
                ]
            )
            res = await result.to_list(length=1)
            if res:
                candidate = Transaction.from_dict(res[0]["transactions"])
                candidate_inception = getattr(
                    candidate, "inception_public_key_hash", None
                )
                if (
                    candidate_inception is not None
                    and candidate_inception != inception_pkh
                ):
                    if hasattr(config, "key_log_debug") and config.key_log_debug:
                        config.app_log.debug(
                            "_walk_forward iter=%d address=%s "
                            "different_inception=%s — stop",
                            forward_iter,
                            address,
                            candidate_inception[:16],
                        )
                    break
                # Same-inception successors (tagged or not) continue the chain.
                # Stopping on already-tagged entries left get_latest stuck on a
                # stale tip when counters were tagged out of order, which made
                # mining parent coinbase off a non-tip key and skip counters.
                if candidate_inception is None:
                    counter += 1
                    candidate.inception_public_key_hash = inception_pkh
                    candidate.counter = counter
                    await KeyEventLog._tag_kel_entry_in_mongo(candidate)
                    if hasattr(config, "key_log_debug") and config.key_log_debug:
                        config.app_log.debug(
                            "_walk_forward iter=%d address=%s "
                            "found_onchain txn=%s counter=%d",
                            forward_iter,
                            address,
                            candidate.transaction_signature[:16],
                            counter,
                        )
                else:
                    tagged_c = getattr(candidate, "counter", None)
                    if tagged_c is not None:
                        counter = tagged_c
                    if hasattr(config, "key_log_debug") and config.key_log_debug:
                        config.app_log.debug(
                            "_walk_forward iter=%d address=%s "
                            "already_tagged counter=%s — continue",
                            forward_iter,
                            address,
                            tagged_c,
                        )
                txn = candidate
                continue

            if not onchain_only:
                result_mempool = (
                    await config.mongo.async_db.miner_transactions.find_one(
                        _mempool_kel_or("PUBLIC_KEY_HASH", address),
                    )
                )
                if result_mempool:
                    candidate = Transaction.from_dict(result_mempool)
                    candidate.mempool = True
                    candidate_inception = getattr(
                        candidate, "inception_public_key_hash", None
                    )
                    if (
                        candidate_inception is not None
                        and candidate_inception != inception_pkh
                    ):
                        if hasattr(config, "key_log_debug") and config.key_log_debug:
                            config.app_log.debug(
                                "_walk_forward iter=%d address=%s "
                                "mempool different_inception=%s — stop",
                                forward_iter,
                                address,
                                candidate_inception[:16],
                            )
                        break
                    if candidate_inception is None:
                        counter += 1
                        candidate.inception_public_key_hash = inception_pkh
                        candidate.counter = counter
                        await KeyEventLog._tag_kel_entry_in_mongo(candidate)
                        if hasattr(config, "key_log_debug") and config.key_log_debug:
                            config.app_log.debug(
                                "_walk_forward iter=%d address=%s "
                                "found_mempool txn=%s counter=%d",
                                forward_iter,
                                address,
                                candidate.transaction_signature[:16],
                                counter,
                            )
                    else:
                        tagged_c = getattr(candidate, "counter", None)
                        if tagged_c is not None:
                            counter = tagged_c
                        if hasattr(config, "key_log_debug") and config.key_log_debug:
                            config.app_log.debug(
                                "_walk_forward iter=%d address=%s "
                                "mempool already_tagged counter=%s — continue",
                                forward_iter,
                                address,
                                tagged_c,
                            )
                    txn = candidate
                    continue

            if follow_recovery:
                successor = await KeyEventLog.find_recovery_successor(
                    txn.public_key_hash, onchain_only=onchain_only
                )
                if successor is not None:
                    counter += 1
                    successor.inception_public_key_hash = inception_pkh
                    successor.counter = counter
                    await KeyEventLog._tag_kel_entry_in_mongo(successor)
                    if hasattr(config, "key_log_debug") and config.key_log_debug:
                        config.app_log.debug(
                            "_walk_forward iter=%d address=%s "
                            "follow_recovery successor=%s counter=%d",
                            forward_iter,
                            address,
                            successor.transaction_signature[:16],
                            counter,
                        )
                    txn = successor
                    continue

            if hasattr(config, "key_log_debug") and config.key_log_debug:
                config.app_log.debug(
                    "_walk_forward iter=%d address=%s chain_exhausted",
                    forward_iter,
                    address,
                )
            break

        return txn

    @staticmethod
    async def _latest_from_inception_tag(inception_pkh, onchain_only=False):
        """Return the highest-``counter`` entry tagged with *inception_pkh*.

        Checks ``blocks`` (confirmed, sorted by ``counter`` descending) and,
        unless *onchain_only*, ``miner_transactions`` (mempool) — returning
        whichever of the two has the higher counter.  This is the fast path
        ``get_latest`` uses once a KEL has been fully tagged: no walking is
        needed, just one sorted query per collection.

        Entries with a non-empty ``branch_public_key_hash_path`` are ignored so
        peer-branch lineage cannot steal the main tip via shared inception and
        counter values.  Legacy missing/empty path means main chain.
        """
        config = Config()
        latest = None

        # Main tip only: empty / missing branch_public_key_hash_path.
        main_path_or = {
            "$or": [
                {"transactions.branch_public_key_hash_path": {"$exists": False}},
                {"transactions.branch_public_key_hash_path": None},
                {"transactions.branch_public_key_hash_path": []},
                {"transactions.branch_public_key_hash_path": ""},
            ]
        }

        cursor = config.mongo.async_db.blocks.aggregate(
            [
                {"$match": {"transactions.inception_public_key_hash": inception_pkh}},
                {"$unwind": "$transactions"},
                {
                    "$match": {
                        "transactions.inception_public_key_hash": inception_pkh,
                        **main_path_or,
                    }
                },
                {"$sort": {"transactions.counter": -1}},
                {"$limit": 1},
            ]
        )
        rows = await cursor.to_list(length=1)
        if rows:
            candidate = Transaction.from_dict(rows[0]["transactions"])
            # Tagged tips must carry a counter; incomplete tags are ignored.
            if getattr(candidate, "counter", None) is not None:
                latest = candidate

        if not onchain_only:
            mempool_txn = await config.mongo.async_db.miner_transactions.find_one(
                {
                    "inception_public_key_hash": inception_pkh,
                    "counter": {"$exists": True, "$ne": None},
                    "$or": [
                        {"branch_public_key_hash_path": {"$exists": False}},
                        {"branch_public_key_hash_path": None},
                        {"branch_public_key_hash_path": []},
                        {"branch_public_key_hash_path": ""},
                    ],
                },
                sort=[("counter", -1)],
            )
            if mempool_txn:
                mempool_txn = Transaction.from_dict(mempool_txn)
                mempool_txn.mempool = True
                mc = getattr(mempool_txn, "counter", None)
                lc = getattr(latest, "counter", None) if latest is not None else None
                if mc is not None and (latest is None or lc is None or mc > lc):
                    latest = mempool_txn

        return latest

    @staticmethod
    async def _is_onchain_hashlink_tip_candidate(txn):
        """O(1) checks that *txn* is a plausible on-chain hash-link tip.

        Indexed lookups only (no full KEL walk):

        1. **Local tip** — no on-chain child of any kind: direct next hop
           (``pkh == our pre`` / ``prev == our pkh``) or a corrupt jump that
           already used our ``pre`` / ``twice`` as ``prev``.  A valid chain
           never has the latter; if it does, max-counter is untrustworthy.
        2. **Immediate parent hash-link** — if ``prev`` is set, that parent
           exists on-chain with ``parent.pre == txn.pkh`` and
           ``parent.twice == txn.pre`` (only legal next hop).

        Candidates parented off an unmined address fail (2) → full walk.
        Candidates that are not actually tip fail (1) → full walk.
        Healthy tips pass both → accept without O(depth) work.
        """
        if txn is None:
            return False
        pkh = getattr(txn, "public_key_hash", None) or ""
        pre = getattr(txn, "prerotated_key_hash", None) or ""
        twice = getattr(txn, "twice_prerotated_key_hash", None) or ""
        prev = getattr(txn, "prev_public_key_hash", None) or ""
        if not pkh or not pre:
            return False

        config = Config()
        self_id = getattr(txn, "transaction_signature", None)

        child_or = [
            _blocks_kel_or("PUBLIC_KEY_HASH", pre),
            _blocks_kel_or("PREV_PUBLIC_KEY_HASH", pkh),
            _blocks_kel_or("PREV_PUBLIC_KEY_HASH", pre),
        ]
        if twice:
            child_or.append(_blocks_kel_or("PREV_PUBLIC_KEY_HASH", twice))

        child_cursor = config.mongo.async_db.blocks.aggregate(
            [
                {"$match": {"$or": child_or}},
                {"$unwind": "$transactions"},
                {"$match": {"$or": child_or}},
                {"$limit": 1},
            ]
        )
        child_rows = await child_cursor.to_list(length=1)
        if child_rows:
            child = child_rows[0].get("transactions") or {}
            child_pkhs = set(all_rotation_hash_values(child, "public_key_hash"))
            if child.get("id") != self_id and pkh not in child_pkhs:
                return False

        if not prev:
            # Inception tip: only valid if nothing extends it (checked above).
            return True

        parent_cursor = config.mongo.async_db.blocks.aggregate(
            [
                {
                    "$match": _blocks_kel_or(
                        "PUBLIC_KEY_HASH",
                        prev,
                    )
                },
                {"$unwind": "$transactions"},
                {
                    "$match": _blocks_kel_or(
                        "PUBLIC_KEY_HASH",
                        prev,
                    )
                },
                {"$limit": 1},
            ]
        )
        parent_rows = await parent_cursor.to_list(length=1)
        if not parent_rows:
            # Parent address never mined as a KEL entry — not a legal tip.
            return False
        parent = parent_rows[0].get("transactions") or {}
        parent_fields = document_kel_fields(parent, prev)
        if parent_fields is None:
            return False
        if parent_fields["prerotated_key_hash"] != pkh:
            return False
        parent_twice = parent_fields["twice_prerotated_key_hash"] or ""
        if parent_twice and parent_twice != pre:
            return False
        return True

    @staticmethod
    async def _walk_onchain_hashlink_tip(public_key, follow_recovery=False):
        """Full O(depth) tip resolution: inception → on-chain hash-link walk."""
        inception = await KeyEventLog.get_inception(
            public_key,
            onchain_only=True,
            follow_recovery=follow_recovery,
            segment_only=not follow_recovery,
        )
        if inception is None:
            return None
        return await KeyEventLog._walk_forward(
            inception,
            public_key,
            onchain_only=True,
            follow_recovery=follow_recovery,
        )

    @staticmethod
    async def get_onchain_hashlink_tip(public_key, follow_recovery=False):
        """Return the true on-chain KEL tip for mining / tip-sensitive paths.

        **Fast path (O(1) queries):** max-``counter`` main entry for this
        KEL's inception, validated with
        :meth:`_is_onchain_hashlink_tip_candidate` (no children + immediate
        parent hash-link).  Healthy chains hit this path.

        **Slow path (O(depth)):** only when the candidate is missing,
        untagged, or fails validation (counter jumped ahead of the
        hash-linked tip, parented off unmined twice, etc.) — inception +
        :meth:`_walk_forward` on-chain only.

        Never consults mempool or ``key_event_log``.  Never trusts
        max-counter alone (counters can lie; hash-links define the tip).
        """
        config = Config()
        try:
            address = public_key_address(public_key)
        except Exception:
            return await KeyEventLog._walk_onchain_hashlink_tip(
                public_key, follow_recovery=follow_recovery
            )

        seed_cursor = config.mongo.async_db.blocks.aggregate(
            [
                {
                    "$match": _blocks_kel_or(
                        "PUBLIC_KEY_HASH",
                        address,
                    )
                },
                {"$unwind": "$transactions"},
                {
                    "$match": _blocks_kel_or(
                        "PUBLIC_KEY_HASH",
                        address,
                    )
                },
                {"$limit": 1},
            ]
        )
        seed_rows = await seed_cursor.to_list(length=1)
        inception_pkh = None
        if seed_rows:
            seed = Transaction.from_dict(seed_rows[0]["transactions"])
            inception_pkh = getattr(seed, "inception_public_key_hash", None)

        if not inception_pkh:
            return await KeyEventLog._walk_onchain_hashlink_tip(
                public_key, follow_recovery=follow_recovery
            )

        candidate = await KeyEventLog._latest_from_inception_tag(
            inception_pkh, onchain_only=True
        )
        if candidate is not None:
            try:
                ok = await KeyEventLog._is_onchain_hashlink_tip_candidate(candidate)
            except Exception as exc:
                if hasattr(config, "app_log") and config.app_log:
                    config.app_log.debug(
                        "get_onchain_hashlink_tip: candidate check error %s",
                        exc,
                    )
                ok = False
            if ok:
                if hasattr(config, "key_log_debug") and config.key_log_debug:
                    config.app_log.debug(
                        "get_onchain_hashlink_tip: fast path tip=%s counter=%s",
                        getattr(candidate, "public_key_hash", "")[:16],
                        getattr(candidate, "counter", None),
                    )
                return candidate
            if hasattr(config, "app_log") and config.app_log:
                config.app_log.info(
                    "get_onchain_hashlink_tip: max-counter candidate "
                    "pkh=%s counter=%s failed tip checks — full hash-link walk",
                    getattr(candidate, "public_key_hash", ""),
                    getattr(candidate, "counter", None),
                )

        return await KeyEventLog._walk_onchain_hashlink_tip(
            public_key, follow_recovery=follow_recovery
        )

    @staticmethod
    async def _load_inception_by_tag(inception_pkh, onchain_only=False):
        """Load the inception (counter 0) txn tagged with *inception_pkh*."""
        config = Config()
        if not inception_pkh or getattr(config, "mongo", None) is None:
            return None
        try:
            inception_doc = await config.mongo.async_db.blocks.find_one(
                {
                    "transactions.inception_public_key_hash": inception_pkh,
                    "transactions.counter": 0,
                },
                {"transactions": 1},
            )
        except Exception:
            inception_doc = None
        if isinstance(inception_doc, dict) and inception_doc.get("transactions"):
            matching = [
                t
                for t in inception_doc["transactions"]
                if t.get("inception_public_key_hash") == inception_pkh
                and t.get("counter") == 0
            ]
            if matching:
                inception = Transaction.from_dict(matching[0])
                inception.inception_public_key_hash = inception_pkh
                return inception
        if not onchain_only:
            try:
                mem = await config.mongo.async_db.miner_transactions.find_one(
                    {
                        "inception_public_key_hash": inception_pkh,
                        "counter": 0,
                    }
                )
            except Exception:
                mem = None
            if isinstance(mem, dict):
                inception = Transaction.from_dict(mem)
                inception.mempool = True
                inception.inception_public_key_hash = inception_pkh
                return inception
        return None

    @staticmethod
    async def get_inception(
        public_key=None,
        address=None,
        onchain_only=False,
        follow_recovery=True,
        segment_only=False,
    ):
        """Return the inception transaction for *public_key*.

        Fast path: if any entry for this public_key already has
        ``inception_public_key_hash`` set, query for ``counter == 0`` on
        that tag and return the inception directly.

        Slow path: walk backward via ``prev_public_key_hash`` to find the
        inception.  The caller is responsible for tagging the full KEL after
        the forward walk.
        """
        config = Config()
        if not public_key and not address:
            raise ValueError("Either public_key or address must be provided")
        if getattr(config, "mongo", None) is None:
            return None
        if not address:
            address = public_key_address(public_key)

        if hasattr(config, "key_log_debug") and config.key_log_debug:
            config.app_log.debug(
                "get_inception: public_key=%s address=%s onchain_only=%s",
                public_key[:16] if public_key else None,
                address,
                onchain_only,
            )

        tagged = await config.mongo.async_db.blocks.find_one(
            {
                "$or": [
                    _blocks_kel_or(
                        "PUBLIC_KEY_HASH",
                        address,
                    ),
                    _blocks_kel_or(
                        "PREROTATED_KEY_HASH",
                        address,
                    ),
                    _blocks_kel_or(
                        "TWICE_PREROTATED_KEY_HASH",
                        address,
                    ),
                ],
                "transactions.inception_public_key_hash": {"$exists": True},
            },
            {"transactions": 1},
        )
        if isinstance(tagged, dict) and tagged.get("transactions"):
            tagged_txns = [
                t
                for t in tagged["transactions"]
                if any(
                    address in set(all_rotation_hash_values(t, field))
                    for field in (
                        "public_key_hash",
                        "prerotated_key_hash",
                        "twice_prerotated_key_hash",
                    )
                )
                and t.get("inception_public_key_hash")
            ]
            inception_pkh = None
            if not tagged_txns:
                if hasattr(config, "key_log_debug") and config.key_log_debug:
                    config.app_log.debug(
                        "get_inception: fast_path block matched but no transaction has inception_public_key_hash"
                    )
                tagged = None
            else:
                tagged_txn = tagged_txns[0]
                inception_pkh = tagged_txn.get("inception_public_key_hash")
                if hasattr(config, "key_log_debug") and config.key_log_debug:
                    config.app_log.debug(
                        "get_inception: fast_path tagged_txn=%s inception_pkh=%s",
                        tagged_txn.get("transaction_signature", "?")[:16],
                        inception_pkh[:16] if inception_pkh else None,
                    )
            if inception_pkh:
                inception_doc = await config.mongo.async_db.blocks.find_one(
                    {
                        "transactions.inception_public_key_hash": inception_pkh,
                        "transactions.counter": 0,
                    },
                    {"transactions": 1},
                )
                if isinstance(inception_doc, dict) and inception_doc.get(
                    "transactions"
                ):
                    matching_txns = [
                        t
                        for t in inception_doc["transactions"]
                        if t.get("inception_public_key_hash") == inception_pkh
                        and t.get("counter") == 0
                    ]
                    if not matching_txns:
                        if hasattr(config, "key_log_debug") and config.key_log_debug:
                            config.app_log.debug(
                                "get_inception: fast_path no matching inception txn found in block"
                            )
                        inception = None
                    else:
                        inception = Transaction.from_dict(matching_txns[0])
                        inception.inception_public_key_hash = inception_pkh
                        if hasattr(config, "key_log_debug") and config.key_log_debug:
                            config.app_log.debug(
                                "get_inception: fast_path returning inception txn=%s public_key=%s",
                                inception.transaction_signature[:16],
                                (
                                    inception.public_key[:16]
                                    if inception.public_key
                                    else None
                                ),
                            )
                    if inception is not None:
                        return inception

        # Fast path via mempool commitments. A key referenced only by a
        # mempool entry (as public_key_hash, prerotated_key_hash, or
        # twice_prerotated_key_hash) still belongs to the KEL of that entry's
        # inception tag.  Only applicable when mempool is in scope.
        if not onchain_only:
            tagged_mempool = await config.mongo.async_db.miner_transactions.find_one(
                {
                    "$or": [
                        _mempool_kel_or("PUBLIC_KEY_HASH", address),
                        _mempool_kel_or("PREROTATED_KEY_HASH", address),
                        _mempool_kel_or("TWICE_PREROTATED_KEY_HASH", address),
                    ],
                    "inception_public_key_hash": {"$exists": True, "$ne": ""},
                }
            )
            inception_pkh = (
                tagged_mempool.get("inception_public_key_hash")
                if tagged_mempool
                else None
            )
            if inception_pkh:
                inception_doc = await config.mongo.async_db.blocks.find_one(
                    {
                        "transactions.inception_public_key_hash": inception_pkh,
                        "transactions.counter": 0,
                    },
                    {"transactions": 1},
                )
                if isinstance(inception_doc, dict) and inception_doc.get(
                    "transactions"
                ):
                    matching_txns = [
                        t
                        for t in inception_doc["transactions"]
                        if t.get("inception_public_key_hash") == inception_pkh
                        and t.get("counter") == 0
                    ]
                    if matching_txns:
                        inception = Transaction.from_dict(matching_txns[0])
                        inception.inception_public_key_hash = inception_pkh
                        return inception
                inception_mempool = (
                    await config.mongo.async_db.miner_transactions.find_one(
                        {
                            "inception_public_key_hash": inception_pkh,
                            "counter": 0,
                        }
                    )
                )
                if inception_mempool:
                    inception = Transaction.from_dict(inception_mempool)
                    inception.mempool = True
                    inception.inception_public_key_hash = inception_pkh
                    return inception

            # Wallet discovery only. Nodes need not share a branch log.
            try:
                branch_doc = await config.mongo.async_db.key_event_log.find_one(
                    {
                        "$or": [
                            {"public_key_hash": address},
                            {"prerotated_key_hash": address},
                            {"branch_commit": address},
                            {"branch_commit_next": address},
                        ],
                        "inception_public_key_hash": {"$exists": True, "$ne": ""},
                    }
                )
            except Exception:
                branch_doc = None
            if isinstance(branch_doc, dict):
                branch_inc = branch_doc.get("inception_public_key_hash")
                if branch_inc and branch_inc != address:
                    inception = await KeyEventLog._load_inception_by_tag(branch_inc)
                    if inception is not None:
                        return inception

        if hasattr(config, "key_log_debug") and config.key_log_debug:
            config.app_log.debug("get_inception: fast_path miss, walking backward")

        while True:
            result = config.mongo.async_db.blocks.aggregate(
                [
                    {
                        "$match": _blocks_kel_or("PUBLIC_KEY_HASH", address),
                    },
                    {"$unwind": "$transactions"},
                    {
                        "$match": _blocks_kel_or("PUBLIC_KEY_HASH", address),
                    },
                ]
            )
            res = await result.to_list(length=1)
            if res:
                txn = Transaction.from_dict(res[0]["transactions"])
                if hasattr(config, "key_log_debug") and config.key_log_debug:
                    config.app_log.debug(
                        "get_inception: slow_path onchain txn=%s public_key=%s prev_pkh=%s",
                        txn.transaction_signature[:16],
                        txn.public_key[:16] if txn.public_key else None,
                        (
                            txn.prev_public_key_hash[:16]
                            if txn.prev_public_key_hash
                            else None
                        ),
                    )
                if not txn.prev_public_key_hash or (
                    segment_only and is_recovers_inception(txn)
                ):
                    await config.mongo.async_db.blocks.update_one(
                        {"transactions.id": txn.transaction_signature},
                        {
                            "$set": {
                                "transactions.$[elem].inception_public_key_hash": txn.public_key_hash,
                                "transactions.$[elem].counter": 0,
                            }
                        },
                        array_filters=[{"elem.id": txn.transaction_signature}],
                    )
                    if hasattr(config, "key_log_debug") and config.key_log_debug:
                        config.app_log.debug(
                            "get_inception: slow_path returning inception (onchain, no prev_pkh)"
                        )
                    return txn
                address = txn.prev_public_key_hash
            else:
                if onchain_only:
                    if hasattr(config, "key_log_debug") and config.key_log_debug:
                        config.app_log.debug(
                            "get_inception: slow_path onchain_only miss"
                        )
                    return None
                result_mempool = (
                    await config.mongo.async_db.miner_transactions.find_one(
                        _mempool_kel_or("PUBLIC_KEY_HASH", address),
                    )
                )
                if not result_mempool:
                    if hasattr(config, "key_log_debug") and config.key_log_debug:
                        config.app_log.debug("get_inception: slow_path mempool miss")
                    return None
                txn = Transaction.from_dict(result_mempool)
                txn.mempool = True
                if hasattr(config, "key_log_debug") and config.key_log_debug:
                    config.app_log.debug(
                        "get_inception: slow_path mempool txn=%s public_key=%s prev_pkh=%s",
                        txn.transaction_signature[:16],
                        txn.public_key[:16] if txn.public_key else None,
                        (
                            txn.prev_public_key_hash[:16]
                            if txn.prev_public_key_hash
                            else None
                        ),
                    )
                if not txn.prev_public_key_hash or (
                    segment_only and is_recovers_inception(txn)
                ):
                    if hasattr(config, "key_log_debug") and config.key_log_debug:
                        config.app_log.debug(
                            "get_inception: slow_path returning inception (mempool, no prev_pkh)"
                        )
                    if txn.public_key != public_key:
                        if hasattr(config, "key_log_debug") and config.key_log_debug:
                            config.app_log.debug(
                                "get_inception: slow_path mempool inception public_key=%s does not match requested public_key=%s — discarding",
                                txn.public_key[:32] if txn.public_key else None,
                                public_key[:32] if public_key else None,
                            )
                        return None
                    await config.mongo.async_db.miner_transactions.update_one(
                        {"id": txn.transaction_signature},
                        {
                            "$set": {
                                "inception_public_key_hash": txn.public_key_hash,
                                "counter": 0,
                            }
                        },
                    )
                    return txn
                address = txn.prev_public_key_hash

    @staticmethod
    async def _tag_kel_entry_in_mongo(entry):
        """Persist the node-side KEL bookkeeping fields for *entry* so that
        future ``build_from_public_key`` walks can use them as short-cuts.

        Writes ``inception_public_key_hash``, ``counter``, and optional
        ``branch_public_key_hash_path`` to whichever collection holds the
        canonical copy of the transaction: ``miner_transactions`` for mempool
        entries, ``blocks`` for confirmed entries.  ``key_event_log`` is
        intentionally excluded because it can contain inter-anchor rotations
        whose counters would be out of sequence with the main KEL.
        """
        config = Config()
        try:
            set_fields = {
                "inception_public_key_hash": entry.inception_public_key_hash,
                "counter": entry.counter,
            }
            path = getattr(entry, "branch_public_key_hash_path", None)
            if path is not None:
                set_fields["branch_public_key_hash_path"] = path
            if getattr(entry, "mempool", False):
                await config.mongo.async_db.miner_transactions.update_one(
                    {"id": entry.transaction_signature},
                    {"$set": set_fields},
                )
            else:
                block_set = {
                    f"transactions.$[elem].{k}": v for k, v in set_fields.items()
                }
                await config.mongo.async_db.blocks.update_one(
                    {"transactions.id": entry.transaction_signature},
                    {"$set": block_set},
                    array_filters=[{"elem.id": entry.transaction_signature}],
                )
            await KeyEventLog.ensure_output_tags([entry])
        except Exception:
            pass

    @staticmethod
    async def ensure_output_tags(log):
        inception = None
        for txn in log or []:
            inception = getattr(txn, "inception_public_key_hash", None) or (
                txn.get("inception_public_key_hash") if isinstance(txn, dict) else None
            )
            if inception:
                break
        if not inception:
            return None
        for txn in log or []:
            inc = getattr(txn, "inception_public_key_hash", None) or (
                txn.get("inception_public_key_hash") if isinstance(txn, dict) else None
            )
            inc = inc or inception
            for field in (
                "public_key_hash",
                "prerotated_key_hash",
                "twice_prerotated_key_hash",
            ):
                for address in all_rotation_hash_values(txn, field):
                    if address:
                        await KeyEventLog._stamp_output_inception(address, inc)
        return inception

    @staticmethod
    async def inception_for_address(address):
        if not address:
            return None
        config = Config()
        fields = (
            "public_key_hash",
            "prerotated_key_hash",
            "twice_prerotated_key_hash",
        )
        projection = {
            "transactions": 1,
        }
        for field in fields:
            queries = (
                {
                    f"transactions.rotations.0.{field}": address,
                    "transactions.inception_public_key_hash": {"$gt": ""},
                },
                {
                    f"transactions.{field}": address,
                    "transactions.inception_public_key_hash": {"$gt": ""},
                },
            )
            for query in queries:
                doc = await config.mongo.async_db.blocks.find_one(query, projection)
                inception = KeyEventLog._inception_on_matching_txn(
                    (doc or {}).get("transactions") or [], field, address
                )
                if inception:
                    return inception
        for field in fields:
            doc = await config.mongo.async_db.miner_transactions.find_one(
                {
                    "$or": [
                        {f"rotations.0.{field}": address},
                        {field: address},
                    ],
                    "inception_public_key_hash": {"$gt": ""},
                }
            )
            if isinstance(doc, dict):
                if address in set(all_rotation_hash_values(doc, field)):
                    inception = doc.get("inception_public_key_hash")
                    if inception:
                        return inception
        return None

    @staticmethod
    def _inception_on_matching_txn(transactions, field, address):
        for txn in transactions or []:
            if not isinstance(txn, dict):
                continue
            if address not in set(all_rotation_hash_values(txn, field)):
                continue
            inception = txn.get("inception_public_key_hash")
            if inception:
                return inception
        return None

    @staticmethod
    async def _stamp_output_inception(address, inception):
        config = Config()
        await config.mongo.async_db.blocks.update_many(
            {"transactions.outputs.to": address},
            {
                "$set": {
                    "transactions.$[txn].outputs.$[out].inception_public_key_hash": inception
                }
            },
            array_filters=[{"txn.outputs.to": address}, {"out.to": address}],
        )
        await config.mongo.async_db.miner_transactions.update_many(
            {"outputs.to": address},
            {"$set": {"outputs.$[out].inception_public_key_hash": inception}},
            array_filters=[{"out.to": address}],
        )

    @staticmethod
    async def clear_output_tags_for_reorg(min_index):
        config = Config()
        addresses = set()
        fields = (
            "public_key_hash",
            "prerotated_key_hash",
            "twice_prerotated_key_hash",
        )
        async for block in config.mongo.async_db.blocks.find(
            {"index": {"$gte": min_index}},
            {"transactions": 1},
        ):
            for txn in block.get("transactions") or []:
                for field in fields:
                    for val in all_rotation_hash_values(txn, field):
                        if val:
                            addresses.add(val)
        return addresses

    @staticmethod
    async def apply_reorg_output_tag_clear(addresses):
        config = Config()
        for address in addresses or []:
            if await KeyEventLog.inception_for_address(address):
                continue
            await config.mongo.async_db.blocks.update_many(
                {"transactions.outputs.to": address},
                {
                    "$unset": {
                        "transactions.$[txn].outputs.$[out].inception_public_key_hash": ""
                    }
                },
                array_filters=[{"txn.outputs.to": address}, {"out.to": address}],
            )
            await config.mongo.async_db.miner_transactions.update_many(
                {"outputs.to": address},
                {"$unset": {"outputs.$[out].inception_public_key_hash": ""}},
                array_filters=[{"out.to": address}],
            )

    @staticmethod
    async def stamp_known_block_outputs(index, transactions):
        config = Config()
        addresses = []
        for txn in transactions or []:
            outputs = getattr(txn, "outputs", None)
            if outputs is None and isinstance(txn, dict):
                outputs = txn.get("outputs") or []
            for out in outputs or []:
                to = getattr(out, "to", None) or (
                    out.get("to") if isinstance(out, dict) else None
                )
                if to:
                    addresses.append(to)
        if not addresses:
            return
        for address in set(addresses):
            inception = await KeyEventLog.inception_for_address(address)
            if not inception:
                continue
            await config.mongo.async_db.blocks.update_one(
                {"index": index, "transactions.outputs.to": address},
                {
                    "$set": {
                        "transactions.$[txn].outputs.$[out].inception_public_key_hash": inception
                    }
                },
                array_filters=[{"txn.outputs.to": address}, {"out.to": address}],
            )
