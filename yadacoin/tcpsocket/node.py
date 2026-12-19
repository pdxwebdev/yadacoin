"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import asyncio
import base64
import secrets
import time
from uuid import uuid4

from coincurve import verify_signature
from tornado.iostream import StreamClosedError

from yadacoin.core.block import Block
from yadacoin.core.blockchain import Blockchain
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.dualrotation import document_kel_field
from yadacoin.core.identity import Identity
from yadacoin.core.keyeventlog import (
    KELExceptionPredecessorNotYetInMempool,
    KELExceptionPreviousKeyHashReferenceMissing,
    KELLogUnbuildableException,
)
from yadacoin.core.keyrotation import NodeKeyRotationManager
from yadacoin.core.peer import (
    Group,
    Peer,
    Pool,
    Seed,
    SeedGateway,
    ServiceProvider,
    User,
)
from yadacoin.core.processingqueue import (
    BlockProcessingQueueItem,
    TransactionProcessingQueueItem,
)
from yadacoin.core.transaction import (
    MissingInputTransactionException,
    TotalValueMismatchException,
    Transaction,
)
from yadacoin.enums.modes import MODES
from yadacoin.enums.peertypes import PEER_TYPES
from yadacoin.tcpsocket.base import (
    BaseRPC,
    ProtocolVersionTooLowError,
    RPCSocketClient,
    RPCSocketServer,
    SessionCipher,
)


def _node_doc_kel_field(doc, field: str) -> str:
    if not isinstance(doc, dict):
        return ""
    value = document_kel_field(doc, field)
    if value:
        return value
    txn = doc.get("txn")
    if isinstance(txn, dict):
        return document_kel_field(txn, field) or ""
    return ""


class NodeServerDisconnectTracker:
    by_host = {}
    by_reason = {}

    def to_dict(self):
        return {"by_host": self.by_host, "by_reason": self.by_reason}


class NodeServerNewTxnTracker:
    by_host = {}

    def to_dict(self):
        return {"by_host": self.by_host}


class NodeClientDisconnectTracker:
    by_host = {}
    by_reason = {}

    def to_dict(self):
        return {"by_host": self.by_host, "by_reason": self.by_reason}


class NodeClientNewTxnTracker:
    by_host = {}

    def to_dict(self):
        return {"by_host": self.by_host}


class NodeRPC(BaseRPC):
    retry_messages = {}

    async def paid_media(self, body, stream):
        from plugins.fileannouncement.relay import handle_paid_media

        await handle_paid_media(self, body, stream)

    async def paid_media_result(self, body, stream):
        from plugins.fileannouncement.relay import handle_paid_media_result

        handle_paid_media_result(body)

    # In-flight "please resend your KEL from scratch" requests, keyed by a
    # per-request uuid.  Shared across server/client instances — request ids
    # are globally unique so there's no cross-talk risk.  See
    # _request_peer_kel_resync / request_kel_resync / kel_resync_response.
    _kel_resync_waiters: dict = {}
    # Same pattern for identity-announcement pulls — see
    # _request_peer_identity_announcement / request_identity_announcement /
    # identity_announcement_response.
    _ia_resync_waiters: dict = {}
    # Pending re-auth callbacks fired when a resync response arrives while
    # the read loop was blocked inside the original handler.  Keyed by the
    # same request id as the corresponding _*_waiters entry.  See
    # _request_peer_kel_resync / _request_peer_identity_announcement.
    _resync_reauth: dict = {}

    def __init__(self):
        super(NodeRPC, self).__init__()
        self.config = Config()

    config = None

    async def _own_main_kel_k0(self) -> str:
        """Return this node's main-KEL K0 public key, or ""."""
        from yadacoin.core.identityannouncement import IdentityAnnouncement

        username = getattr(self.config, "username", "") or ""
        own_identity = await IdentityAnnouncement.get_by_username(
            username, include_mempool=True
        )
        return (
            (own_identity or {}).get("public_key")
            or getattr(self.config, "kel_anchor_public_key", None)
            or ""
        )

    async def _get_pending_kel_chain(self) -> list:
        """Return pending *main-KEL* mempool transactions for this node only.

        Used on reconnect so the peer can learn our unmined main rotations
        (including BranchAnnouncement pairs).  Must NOT dump every mempool
        branch announcement or foreign KEL — that path previously ballooned
        to dozens of txns and stalled handshake under sequential verify.
        """
        manager = getattr(self.config, "kel_manager", None)
        if not manager:
            return []

        from bitcoin.wallet import P2PKHBitcoinAddress

        from yadacoin.core.keyeventlog import KeyEventLog

        k0_pub = await self._own_main_kel_k0()
        if not k0_pub:
            return []

        try:
            main_inception_pkh = str(
                P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(k0_pub))
            )
        except Exception:
            main_inception_pkh = ""

        # Prefer tagged main-chain tip inception when available
        try:
            latest = await KeyEventLog.get_latest(k0_pub, onchain_only=False)
            if latest is not None:
                tagged = getattr(latest, "inception_public_key_hash", None)
                if tagged:
                    main_inception_pkh = tagged
        except Exception:
            pass

        or_clauses = [
            {
                "public_key": k0_pub,
                "public_key_hash": {"$exists": True, "$ne": ""},
            },
            {
                "public_key": k0_pub,
                "rotations.public_key_hash": {"$exists": True, "$ne": ""},
            },
        ]
        if main_inception_pkh:
            # Later main rotations (and BranchAnnouncement) are signed by K_n,
            # not K0 — select via main inception tag only.
            or_clauses.append(
                {
                    "inception_public_key_hash": main_inception_pkh,
                    "public_key_hash": {"$exists": True, "$ne": ""},
                }
            )
            or_clauses.append(
                {
                    "inception_public_key_hash": main_inception_pkh,
                    "rotations.public_key_hash": {"$exists": True, "$ne": ""},
                }
            )

        docs = await self.config.mongo.async_db.miner_transactions.find(
            {"$or": or_clauses},
            {"_id": 0},
        ).to_list(length=None)

        seen = set()
        out = []
        for d in docs or []:
            tid = d.get("id")
            if not tid or tid in seen:
                continue
            # Skip entries tagged as non-main branch lineage
            if d.get("branch_public_key_hash_path"):
                continue
            seen.add(tid)
            out.append(d)
        return out

    async def _main_kel_tip_pkh_for_public_key(self, k0_pub: str) -> str:
        """Latest main-KEL ``public_key_hash`` we know for *k0_pub*.

        Prefers the blockchain (+ own mempool via ``get_latest``).  Falls
        back to the peer main-KEL cache in ``key_event_log`` for entries
        not yet present on our local chain.
        """
        if not k0_pub:
            return ""
        from yadacoin.core.keyeventlog import KeyEventLog

        try:
            latest = await KeyEventLog.get_latest(k0_pub, onchain_only=False)
            if latest is not None and getattr(latest, "public_key_hash", None):
                return latest.public_key_hash
        except Exception:
            pass

        try:
            from bitcoin.wallet import P2PKHBitcoinAddress

            inception_pkh = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(k0_pub)))
        except Exception:
            inception_pkh = ""
        if not inception_pkh:
            return ""
        try:
            cached = await self.config.mongo.async_db.key_event_log.find_one(
                {
                    "main_kel_cache": True,
                    "inception_public_key_hash": inception_pkh,
                },
                sort=[("counter", -1)],
            )
            if cached and cached.get("public_key_hash"):
                return cached["public_key_hash"]
            # Untagged cache tip: highest time / insertion order fallback
            cached = await self.config.mongo.async_db.key_event_log.find_one(
                {
                    "main_kel_cache": True,
                    "inception_public_key_hash": inception_pkh,
                },
                sort=[("timestamp", -1)],
            )
            if cached and cached.get("public_key_hash"):
                return cached["public_key_hash"]
        except Exception:
            pass
        return ""

    async def _peer_main_kel_tip_pkh(self, stream=None, peer=None) -> str:
        """Latest main-KEL tip pkh we already hold for the remote peer."""
        from yadacoin.core.identityannouncement import IdentityAnnouncement

        peer = peer or (getattr(stream, "peer", None) if stream is not None else None)
        if peer is None:
            return ""
        try:
            k0 = getattr(stream, "_peer_k0", None) if stream is not None else None
            if not k0:
                _ia_id = getattr(peer, "identity_announcement", None)
                if _ia_id:
                    try:
                        _doc = await IdentityAnnouncement.get_by_transaction_id(_ia_id)
                        k0 = (_doc or {}).get("public_key")
                    except Exception:
                        k0 = None
                if not k0:
                    username = (
                        getattr(getattr(peer, "identity", None), "username", "") or ""
                    )
                    if username:
                        try:
                            _doc = await IdentityAnnouncement.get_by_username(
                                username, include_mempool=True
                            )
                            k0 = (_doc or {}).get("public_key")
                        except Exception:
                            k0 = None
            return await self._main_kel_tip_pkh_for_public_key(k0 or "")
        except Exception:
            return ""

    async def _get_kel_anchor_chain(self) -> list:
        """Return our complete main KEL (rare — explicit full resync only).

        Handshake must not call this.  Use ``_get_kel_chain_for_peer`` so
        peers receive a tip delta instead of tens of thousands of entries.
        """
        from yadacoin.core.keyeventlog import KeyEventLog

        k0_pub = await self._own_main_kel_k0()
        if not k0_pub:
            return []

        try:
            kel = await KeyEventLog.build_from_public_key(k0_pub)
        except Exception as exc:
            self.config.app_log.debug("_get_kel_anchor_chain: KEL build error: %s", exc)
            return []
        if not kel:
            return []
        return [ke.to_dict() for ke in kel]

    async def _get_kel_chain_for_peer(
        self,
        latest_kel_pkh: str = "",
        *,
        need_anchor: bool = False,
        full: bool = False,
    ) -> list:
        """Main-KEL payload for handshake / resync — never the full history
        unless *full* (rare recovery).

        * ``latest_kel_pkh`` — tip the remote already has of *our* main KEL;
          only entries after that tip are sent (plus our mempool pending).
        * ``need_anchor`` — first contact / new peer branch: include the
          single tip entry that establishes K_n (and mempool inception if
          still unconfirmed).  Does **not** dump the entire on-chain walk.
        * ``full`` — last-resort complete chain (explicit resync when the
          peer cannot locate inception any other way).
        """
        from yadacoin.core.keyeventlog import KeyEventLog

        if full:
            return await self._get_kel_anchor_chain()

        k0_pub = await self._own_main_kel_k0()
        if not k0_pub:
            return await self._get_pending_kel_chain()

        pending = await self._get_pending_kel_chain()
        seen = {d.get("id") for d in pending if d.get("id")}
        out = list(pending)

        def _append_txn(txn) -> None:
            if txn is None:
                return
            raw = txn.to_dict() if hasattr(txn, "to_dict") else txn
            if not isinstance(raw, dict):
                return
            tid = raw.get("id")
            if not tid or tid in seen:
                return
            seen.add(tid)
            out.append(raw)

        # Peer already has a tip of our chain.  Do NOT full-walk the KEL.
        # Handshake only needs pending mempool + optional anchor; catch-up of
        # long on-chain history is block sync, not connect payload.
        if latest_kel_pkh:
            return out

        if need_anchor:
            try:
                inception = await KeyEventLog.get_inception(k0_pub, onchain_only=False)
            except Exception:
                inception = None
            # Always include inception on first-contact / resync so the peer
            # can satisfy _has_kel before block sync.  One txn, not the full
            # history.
            if inception is not None:
                _append_txn(inception)
            try:
                tip = await KeyEventLog.get_latest(k0_pub, onchain_only=False)
            except Exception:
                tip = None
            if tip is not None:
                _append_txn(tip)

        return out

    async def _resolve_block_for_txn(self, txn, block_cache=None):
        """Load the local Block that contains *txn*, if any.

        ``Transaction.from_dict`` always clears ``coinbase``; only
        ``Block.is_coinbase(block, txn)`` (via verify with ``block=``) can
        reclassify a mined coinbase.  Results are cached by block hash when
        *block_cache* is provided (KEL chains often share one block).
        """
        try:
            block_doc = await self.config.mongo.async_db.blocks.find_one(
                {"transactions.id": txn.transaction_signature},
                {"_id": 0},
            )
        except Exception:
            return None
        if not block_doc:
            return None
        cache_key = block_doc.get("hash") or block_doc.get("index")
        if block_cache is not None and cache_key in block_cache:
            return block_cache[cache_key]
        try:
            block = await Block.from_dict(block_doc)
        except Exception as exc:
            self.config.app_log.debug(
                "_resolve_block_for_txn: Block.from_dict failed: %s", exc
            )
            return None
        if block_cache is not None and cache_key is not None:
            block_cache[cache_key] = block
        return block

    @staticmethod
    def _is_coinbase_shaped(txn) -> bool:
        """True when a txn looks like a coinbase without a Block to prove it.

        Coinbases never belong in the mempool.  Without a containing block we
        still refuse input-less value-bearing KEL steps so they cannot pollute
        miner_transactions.
        """
        if txn.inputs:
            return False
        try:
            return any(float(o.value) > 0 for o in (txn.outputs or []))
        except Exception:
            return not txn.inputs

    async def _accept_peer_kel_chain(self, txn_list: list) -> None:
        """Reconcile a peer's main-KEL bootstrap without blocking handshake.

        Blockchain is authoritative.  Already-confirmed and coinbase entries
        are ignored.  Only a brand-new peer *inception* (empty
        ``prev_public_key_hash``) may enter ``miner_transactions`` so it can
        be mined.  Every other unconfirmed main-KEL step is cached in
        ``key_event_log`` (``main_kel_cache=True``) for handshake resolution
        until block sync catches up.  Crypto verify runs in the background.
        """
        if not txn_list or not isinstance(txn_list, list):
            return
        parsed = []
        for txn_dict in txn_list:
            if not txn_dict or not isinstance(txn_dict, dict):
                continue
            try:
                parsed.append(Transaction.from_dict(txn_dict))
            except Exception as exc:
                self.config.app_log.debug(
                    "_accept_peer_kel_chain: parse error: %s", exc
                )
        if not parsed:
            return
        parsed.sort(key=lambda t: (1 if t.prev_public_key_hash else 0, t.time or 0))
        to_mempool, to_cache = await self._reconcile_peer_kel(parsed)
        await self._store_peer_kel_inceptions(to_mempool)
        await self._store_peer_kel_cache(to_cache)
        self.config.app_log.info(
            "Bootstrap: reconciled peer KEL — mempool_inception=%d "
            "cache=%d skipped=%d (of %d).",
            len(to_mempool),
            len(to_cache),
            len(parsed) - len(to_mempool) - len(to_cache),
            len(parsed),
        )
        try:
            asyncio.get_running_loop().create_task(self._verify_peer_kel_chain(parsed))
        except RuntimeError:
            await self._verify_peer_kel_chain(parsed)

    async def _reconcile_peer_kel(self, parsed):
        """Split peer KEL into (mempool inceptions, key_event_log cache).

        Skips anything already on our local chain or coinbase-shaped.
        """
        to_mempool = []
        to_cache = []
        block_cache = {}
        for t in parsed:
            block = await self._resolve_block_for_txn(t, block_cache)
            if block is not None:
                t.coinbase = Block.is_coinbase(block, t)
                continue
            if t.coinbase or self._is_coinbase_shaped(t):
                t.coinbase = True
                continue
            # Brand-new identity: only empty-prev inception belongs in mempool
            # so the network can mine the peer's identity announcement.
            if not t.prev_public_key_hash:
                to_mempool.append(t)
            else:
                to_cache.append(t)
        return to_mempool, to_cache

    async def _store_peer_kel_inceptions(self, parsed) -> None:
        """Persist brand-new peer inceptions into the mempool only."""
        if not parsed:
            return
        try:
            from pymongo import ReplaceOne

            ops = [
                ReplaceOne(
                    {"id": t.transaction_signature},
                    await t.mempool_doc(),
                    upsert=True,
                )
                for t in parsed
            ]
            await self.config.mongo.async_db.miner_transactions.bulk_write(
                ops, ordered=False
            )
        except Exception as exc:
            self.config.app_log.debug(
                "_accept_peer_kel_chain: mempool bulk_write fallback: %s", exc
            )
            for t in parsed:
                try:
                    await self._store_mempool_txn(t)
                except Exception as exc2:
                    self.config.app_log.debug(
                        "_accept_peer_kel_chain: mempool store error: %s", exc2
                    )

    async def _store_peer_kel_cache(self, parsed) -> None:
        """Cache unconfirmed non-inception peer main-KEL steps in key_event_log.

        Preferred resolution order elsewhere is blocks → this cache.  Never
        writes peer rotations into ``miner_transactions``.
        """
        if not parsed:
            return
        from bitcoin.wallet import P2PKHBitcoinAddress

        for i, t in enumerate(parsed):
            try:
                inception_pkh = getattr(t, "inception_public_key_hash", None) or ""
                if not inception_pkh and t.public_key and not t.prev_public_key_hash:
                    inception_pkh = t.public_key_hash or str(
                        P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(t.public_key))
                    )
                if not inception_pkh and t.public_key:
                    try:
                        inception_pkh = str(
                            P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(t.public_key))
                        )
                    except Exception:
                        inception_pkh = t.public_key_hash or ""
                counter = getattr(t, "counter", None)
                if counter is None:
                    counter = i
                doc = {
                    "main_kel_cache": True,
                    "id": t.transaction_signature,
                    "inception_public_key_hash": inception_pkh or "",
                    "public_key": t.public_key,
                    "public_key_hash": t.public_key_hash,
                    "prev_public_key_hash": t.prev_public_key_hash or "",
                    "prerotated_key_hash": t.prerotated_key_hash,
                    "counter": counter,
                    "txn": t.to_dict(),
                    "timestamp": time.time(),
                }
                await self.config.mongo.async_db.key_event_log.replace_one(
                    {
                        "main_kel_cache": True,
                        "public_key_hash": t.public_key_hash,
                    },
                    doc,
                    upsert=True,
                )
            except Exception as exc:
                self.config.app_log.debug(
                    "_accept_peer_kel_chain: cache store error: %s", exc
                )

    async def _purge_mempool_txn(self, txn) -> None:
        try:
            await self.config.mongo.async_db.miner_transactions.delete_one(
                {"id": txn.transaction_signature}
            )
        except Exception:
            pass

    async def _purge_peer_kel_cache_txn(self, txn) -> None:
        try:
            await self.config.mongo.async_db.key_event_log.delete_one(
                {
                    "main_kel_cache": True,
                    "id": txn.transaction_signature,
                }
            )
        except Exception:
            pass

    async def _verify_peer_kel_chain(self, parsed) -> None:
        """Best-effort crypto/KEL check after handshake; never disconnects.

        Resolves each txn against local blocks so coinbases classify correctly
        via ``verify(..., block=)``.  Confirmed / coinbase / clearly-invalid
        entries are purged from mempool and from the main-KEL cache.

        Missing inputs or KEL predecessors are *not* purged: either side may
        lag the chain, and full UTXO resolution is not useful for bootstrap
        cache.  Keep the entry for handshake until block sync catches up.
        """
        check_max_inputs = (
            self.config.LatestBlock.block.index > CHAIN.CHECK_MAX_INPUTS_FORK
        )
        check_masternode_fee = (
            self.config.LatestBlock.block.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK
        )
        check_kel = self.config.LatestBlock.block.index >= CHAIN.CHECK_KEL_FORK
        check_dynamic_nodes = (
            self.config.LatestBlock.block.index >= CHAIN.DYNAMIC_NODES_FORK
        )
        check_branch_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK
        )
        check_credential_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK
        )
        check_multi_rotation = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK
        )
        block_cache = {}
        for i, txn in enumerate(parsed):
            if i and i % 25 == 0:
                await asyncio.sleep(0)
            block = await self._resolve_block_for_txn(txn, block_cache)
            if block is not None:
                txn.coinbase = Block.is_coinbase(block, txn)
                await self._purge_mempool_txn(txn)
                await self._purge_peer_kel_cache_txn(txn)
                continue
            if self._is_coinbase_shaped(txn):
                txn.coinbase = True
                await self._purge_mempool_txn(txn)
                await self._purge_peer_kel_cache_txn(txn)
                continue
            try:
                await txn.verify(
                    check_max_inputs=check_max_inputs,
                    check_masternode_fee=check_masternode_fee,
                    check_kel=check_kel,
                    check_dynamic_nodes=check_dynamic_nodes,
                    check_branch_announcement=check_branch_announcement,
                    check_credential_announcement=check_credential_announcement,
                    check_multi_rotation=check_multi_rotation,
                    mempool=True,
                    batch_txns=parsed,
                    block=block,
                )
            except (
                MissingInputTransactionException,
                KELExceptionPredecessorNotYetInMempool,
                KELExceptionPreviousKeyHashReferenceMissing,
                KELLogUnbuildableException,
            ) as exc:
                # Peer/local may be unsynced — input/parent not on our chain yet.
                self.config.app_log.debug(
                    "_accept_peer_kel_chain: verify deferred (missing chain "
                    "context): %s",
                    exc,
                )
                continue
            except TotalValueMismatchException:
                await self._purge_mempool_txn(txn)
                await self._purge_peer_kel_cache_txn(txn)
                continue
            except Exception as exc:
                self.config.app_log.debug(
                    "_accept_peer_kel_chain: verify error: %s", exc
                )
                await self._purge_mempool_txn(txn)
                await self._purge_peer_kel_cache_txn(txn)

    # Max ratchet txns on the handshake hot path. Larger gaps use chunked
    # branch_sync_* after tips are advertised — never a full dump.
    PEER_BRANCH_HANDSHAKE_DELTA_LIMIT = 32
    PEER_BRANCH_SYNC_CHUNK = 32
    # Must match NodeKeyRotationManager.PEER_BRANCH_EPOCH_STEPS.
    PEER_BRANCH_EPOCH_STEPS = 100

    @staticmethod
    def _append_kel_txn(out: list, seen: set, txn) -> None:
        if txn is None:
            return
        raw = (
            txn
            if isinstance(txn, dict)
            else (txn.to_dict() if hasattr(txn, "to_dict") else None)
        )
        if not isinstance(raw, dict):
            return
        tid = raw.get("id") or raw.get("hash") or ""
        if tid and tid in seen:
            return
        if tid:
            seen.add(tid)
        out.append(raw)

    async def _advance_peer_ratchet(self, peer_branch_key, branch_type=""):
        """Height-aware ratchet advance.

        Returns ``(auth_priv, auth_pub, conf_priv, conf_pub, twice, new, pq_pair)``.
        At v8 the U/C secp pair is still used for link/transcript fields, while
        the ML-DSA signer is PQ(N) from the fused v8 successor.
        """
        manager = self.config.kel_manager
        if (
            isinstance(manager, NodeKeyRotationManager)
            and manager._v8_kel_height_active()
        ):
            built = await manager.advance_peer_auth_ratchet_v8(
                peer_branch_key, branch_type=branch_type
            )
            pq_pair = (built["pq_keys"][0][0], built["pq_keys"][0][1])
            return (
                "",
                built["transition"].public_key,
                "",
                built["confirming"].public_key,
                built["transition"].twice_prerotated_key_hash,
                built["is_new_branch"],
                pq_pair,
            )
        (
            auth_priv,
            auth_pub,
            conf_priv,
            conf_pub,
            twice,
            is_new,
        ) = await manager.advance_peer_auth_ratchet(
            peer_branch_key, branch_type=branch_type
        )
        return (
            auth_priv,
            auth_pub,
            conf_priv,
            conf_pub,
            twice,
            is_new,
            manager._branch_pq_keypair_for_signing(peer_branch_key),
        )

    async def _peer_branch_handshake_payload(
        self,
        peer_branch_key: str,
        *,
        is_new_branch: bool,
        peer_after_pkh: str,
        tip_pkh: str,
        peer_latest_kel_pkh: str = "",
        peer_reported_branch_inception: str = "",
    ) -> dict:
        """Build ratchet_chain + kel_chain + branch meta for one handshake side.

        When the peer is on a stale epoch (unknown tip / old inception), reset
        the delta base and always ship BranchAnnouncement + confirming + bridge
        so they abandon the old ratchet.
        """
        mgr = self.config.kel_manager
        bundle = await mgr.peer_branch_wire_bundle(peer_branch_key)
        branch_inception = bundle.get("branch_inception_pkh") or (
            await mgr.peer_branch_inception_public_key_hash(peer_branch_key)
        )

        after_pkh = peer_after_pkh or ""
        stale_tip = False
        if after_pkh and branch_inception:
            if not await mgr.peer_branch_contains_pkh(branch_inception, after_pkh):
                after_pkh = ""
                stale_tip = True
        peer_branch_mismatch = bool(
            peer_reported_branch_inception
            and branch_inception
            and peer_reported_branch_inception != branch_inception
        )
        force_announce = bool(
            is_new_branch or stale_tip or peer_branch_mismatch or not after_pkh
        )
        if force_announce:
            after_pkh = ""

        ratchet_chain, delta_eof, _ = await self._peer_branch_ratchet_delta(
            branch_inception,
            after_pkh=after_pkh,
            tip_pkh=tip_pkh or "",
            return_meta=True,
        )
        ratchet_chain = list(ratchet_chain or [])

        bridge_txn = bundle.get("bridge_txn")
        if force_announce and bridge_txn and isinstance(bridge_txn, dict):
            bridge_id = bridge_txn.get("id") or ""
            if bridge_id and not any(
                (t.get("id") if isinstance(t, dict) else None) == bridge_id
                for t in ratchet_chain
            ):
                ratchet_chain.insert(0, bridge_txn)

        if not ratchet_chain and branch_inception:
            tip_proof, _, _ = await self._peer_branch_ratchet_delta(
                branch_inception,
                after_pkh="",
                tip_pkh=tip_pkh or "",
                return_meta=True,
            )
            if tip_proof:
                ratchet_chain = list(tip_proof)

        kel_chain = await self._get_kel_chain_for_peer(
            peer_latest_kel_pkh if not force_announce else "",
            need_anchor=force_announce,
        )
        kel_chain = list(kel_chain or [])
        seen = {d.get("id") for d in kel_chain if isinstance(d, dict) and d.get("id")}
        if force_announce:
            self._append_kel_txn(kel_chain, seen, bundle.get("announcement_txn"))
            self._append_kel_txn(kel_chain, seen, bundle.get("confirming_txn"))

        return {
            "branch_inception_pkh": branch_inception or "",
            "branch_generation": int(bundle.get("branch_generation") or 0),
            "supersedes_branch_inception_pkh": bundle.get(
                "supersedes_branch_inception_pkh"
            )
            or "",
            "ratchet_chain": ratchet_chain,
            "kel_chain": kel_chain,
            "branch_sync_needed": not delta_eof,
            "force_announce": force_announce,
            "after_pkh_used": after_pkh,
        }

    async def _note_remote_branch_epoch(
        self,
        stream,
        *,
        branch_inception_pkh: str = "",
        branch_generation=None,
        supersedes_branch_inception_pkh: str = "",
    ) -> None:
        """Remember the peer's active branch epoch; GC local copy of superseded."""
        if branch_inception_pkh:
            stream._peer_branch_inception_pkh = branch_inception_pkh
        if branch_generation is not None:
            try:
                stream._peer_branch_generation = int(branch_generation)
            except (TypeError, ValueError):
                stream._peer_branch_generation = 0
        old = supersedes_branch_inception_pkh or ""
        if old and old != branch_inception_pkh:
            try:
                await self.config.mongo.async_db.key_event_log.update_many(
                    {"branch_inception_public_key_hash": old},
                    {"$set": {"superseded": True}},
                )
                await self.config.mongo.async_db.key_event_log.delete_many(
                    {
                        "branch_inception_public_key_hash": old,
                        "counter": {"$gt": 0},
                    }
                )
            except Exception as exc:
                self.config.app_log.debug(
                    "_note_remote_branch_epoch: GC old branch %s: %s",
                    old[:16],
                    exc,
                )

    @staticmethod
    def _branch_doc_pkh(d):
        return _node_doc_kel_field(d, "public_key_hash")

    @staticmethod
    def _branch_doc_pre(d):
        return _node_doc_kel_field(d, "prerotated_key_hash")

    @staticmethod
    def _branch_doc_prev(d):
        return _node_doc_kel_field(d, "prev_public_key_hash")

    @staticmethod
    def _branch_doc_ctr(d):
        try:
            return int((d or {}).get("counter") or 0)
        except (TypeError, ValueError):
            return 0

    async def _peer_branch_parent_doc(self, branch_inception_pkh: str, child_doc):
        """Parent of *child_doc* via prev_public_key_hash (one indexed read)."""
        prev_pkh = self._branch_doc_prev(child_doc)
        if not prev_pkh:
            return None
        child_pkh = self._branch_doc_pkh(child_doc)
        # Prefer parent whose prerotated points at child.
        cursor = self.config.mongo.async_db.key_event_log.find(
            {
                "branch_inception_public_key_hash": branch_inception_pkh,
                "public_key_hash": prev_pkh,
            },
            {"_id": 0},
        )
        cands = await cursor.to_list(length=8)
        if not cands:
            return None
        for cand in cands:
            if self._branch_doc_pre(cand) == child_pkh:
                return cand
        return max(cands, key=self._branch_doc_ctr)

    async def _peer_branch_child_doc(self, branch_inception_pkh: str, parent_doc):
        """Child of *parent_doc* via prerotated_key_hash (one indexed read)."""
        next_pkh = self._branch_doc_pre(parent_doc)
        if not next_pkh:
            return None
        parent_pkh = self._branch_doc_pkh(parent_doc)
        cursor = self.config.mongo.async_db.key_event_log.find(
            {
                "branch_inception_public_key_hash": branch_inception_pkh,
                "public_key_hash": next_pkh,
            },
            {"_id": 0},
        )
        cands = await cursor.to_list(length=8)
        if not cands:
            return None
        for cand in cands:
            if self._branch_doc_prev(cand) == parent_pkh:
                return cand
        return max(cands, key=self._branch_doc_ctr)

    async def _peer_branch_doc_by_pkh(self, branch_inception_pkh: str, pkh: str):
        """Load one branch doc by public_key_hash (prefer highest counter)."""
        if not branch_inception_pkh or not pkh:
            return None
        q = {
            "branch_inception_public_key_hash": branch_inception_pkh,
            "public_key_hash": pkh,
            "superseded": {"$ne": True},
        }
        return await self.config.mongo.async_db.key_event_log.find_one(
            q,
            {"_id": 0},
            sort=[("counter", -1)],
        )

    async def _peer_branch_ratchet_delta(
        self,
        branch_inception_pkh: str,
        after_pkh: str = "",
        tip_pkh: str = "",
        limit: int = None,
        return_meta: bool = False,
    ):
        """Ordered peer-branch ratchet txns — successors after *after_pkh* only.

        Does **not** load the full branch history.  Caps output at *limit*;
        larger gaps use :meth:`branch_sync_request`.

        When *return_meta* is True returns ``(txns, eof, resolved_tip_pkh)``.
        """
        if limit is None:
            limit = self.PEER_BRANCH_HANDSHAKE_DELTA_LIMIT
        if not branch_inception_pkh:
            empty = ([], True, "")
            return empty if return_meta else []

        tip_doc = None
        if tip_pkh:
            tip_doc = await self._peer_branch_doc_by_pkh(branch_inception_pkh, tip_pkh)
        if tip_doc is None:
            tip_doc = await self.config.kel_manager._peer_branch_tip_by_hash_link(
                branch_inception_pkh
            )
        if tip_doc is None:
            empty = ([], True, "")
            return empty if return_meta else []

        resolved_tip = self._branch_doc_pkh(tip_doc)
        if after_pkh and after_pkh == resolved_tip:
            empty = ([], True, resolved_tip)
            return empty if return_meta else []

        # Walk backward from tip until after_pkh (exclusive), capped at limit.
        chain_rev = []
        cur = tip_doc
        seen = set()
        truncated = False
        while cur is not None:
            cid = cur.get("id") or id(cur)
            if cid in seen:
                break
            seen.add(cid)
            # Bridge (counter 0) is not part of the epoch wire chain.
            if self._branch_doc_ctr(cur) == 0 and not (
                after_pkh and self._branch_doc_pkh(cur) == after_pkh
            ):
                break
            pkh = self._branch_doc_pkh(cur)
            if after_pkh and pkh == after_pkh:
                break
            txn = cur.get("txn")
            if txn:
                chain_rev.append(txn if isinstance(txn, dict) else txn)
            if len(chain_rev) >= limit:
                parent = await self._peer_branch_parent_doc(branch_inception_pkh, cur)
                if parent is not None and self._branch_doc_ctr(parent) > 0:
                    parent_pkh = self._branch_doc_pkh(parent)
                    if not after_pkh or parent_pkh != after_pkh:
                        truncated = True
                break
            parent = await self._peer_branch_parent_doc(branch_inception_pkh, cur)
            if parent is None:
                break
            # Bridge is permanent root — stop before including it unless after_pkh.
            if self._branch_doc_ctr(parent) == 0:
                break
            cur = parent

        out = list(reversed(chain_rev))
        eof = not truncated

        # Tip-only / bridge-only branches: walking stops at counter 0 and
        # yields [].  Peer still needs the tip txn to authorize the signing
        # key when they have no local copy (first contact or after_pkh miss).
        if not out and tip_doc and tip_doc.get("txn"):
            if not after_pkh or after_pkh != resolved_tip:
                out = [tip_doc.get("txn")]
                eof = True

        if return_meta:
            return out, eof, resolved_tip
        return out

    async def _local_peer_branch_tip_pkh(self, peer_branch_key: str) -> str:
        """Tip pkh we store for *our* branch toward this peer (empty if none)."""
        if not peer_branch_key:
            return ""
        branch = await self.config.kel_manager.peer_branch_inception_public_key_hash(
            peer_branch_key
        )
        if not branch:
            return ""
        tip = await self.config.kel_manager._peer_branch_tip_by_hash_link(branch)
        return self._branch_doc_pkh(tip) if tip else ""

    async def _stored_remote_branch_tip_pkh(self, peer_branch_key: str) -> str:
        """Last tip pkh we stored for the *remote* peer's branch toward us."""
        if not peer_branch_key:
            return ""
        # Remote entries are tagged branch_peer = our identity announcement id
        # when they send us their branch; also look up by their IA as branch_peer
        # on docs we wrote while ingesting their ratchet_chain.
        doc = await self.config.mongo.async_db.key_event_log.find_one(
            {"branch_peer": peer_branch_key},
            sort=[("counter", -1)],
            projection={"public_key_hash": 1, "rotations": 1, "txn": 1},
        )
        if not doc:
            return ""
        return self._branch_doc_pkh(doc)

    # ── KEL compact resync ─────────────────────────────────────────────────
    #
    # Handshake only exchanges tip deltas / K_n anchors.  If a peer's
    # inception still cannot be found locally, either side may ask for a
    # compact resync (inception + tip + pending, optionally sliced after
    # latest_kel_pkh).  Full history is last-resort only.

    async def _request_peer_kel_resync(self, stream, reauth_cb=None) -> None:
        """Ask the peer to resend a compact main KEL.  Non-blocking — sends
        the request and returns immediately so the stream's read loop stays
        free to dispatch the peer's response.  When the response arrives,
        ``kel_resync_response`` ingests it and fires *reauth_cb* (if any)
        to re-run the handshake.

        This must NOT await the response inline: ``handle_stream`` dispatches
        handlers via ``await getattr(self, method)(body, stream)``
        (base.py:409), so blocking inside a handler deadlocks the read loop
        — the peer's response would sit in the socket buffer unread until
        this handler returns, which it never does because it's waiting for
        that same response."""
        req_id = str(uuid4())
        self._kel_resync_waiters[req_id] = True
        if reauth_cb:
            self._resync_reauth[req_id] = reauth_cb
        latest_kel_pkh = await self._peer_main_kel_tip_pkh(stream=stream)
        await self.write_params(
            stream,
            "request_kel_resync",
            {"id": req_id, "latest_kel_pkh": latest_kel_pkh},
        )

    async def request_kel_resync(self, body, stream):
        """Peer could not find our inception — send compact main KEL.

        Prefer delta after their ``latest_kel_pkh``; otherwise inception
        (if still mempool) + K_n tip + our pending.  Full history only when
        they explicitly set ``full=True`` (legacy recovery).
        """
        params = body.get("params", {})
        req_id = params.get("id", "")
        latest_kel_pkh = params.get("latest_kel_pkh", "") or ""
        full = bool(params.get("full"))
        kel_chain = await self._get_kel_chain_for_peer(
            latest_kel_pkh,
            need_anchor=True,
            full=full,
        )

        await self.write_params(
            stream, "kel_resync_response", {"id": req_id, "kel_chain": kel_chain}
        )
        self.config.app_log.info(
            "  [>]   kel_resync_response sent (%d entries, full=%s)",
            len(kel_chain),
            full,
        )

    async def kel_resync_response(self, body, stream):
        """Ingest the peer's KEL and fire any pending re-auth callback."""
        params = body.get("params", {})
        req_id = params.get("id", "")
        kel_chain = params.get("kel_chain") or []
        self._kel_resync_waiters.pop(req_id, None)
        if kel_chain:
            await self._accept_peer_kel_chain(kel_chain)
        reauth_cb = self._resync_reauth.pop(req_id, None)
        if reauth_cb:
            await reauth_cb(kel_chain)

    # ── identity-announcement pull ─────────────────────────────────────────

    async def _request_peer_identity_announcement(
        self, stream, txn_id: str, reauth_cb=None
    ) -> None:
        """Ask peer for a missing identity-announcement txn. Non-blocking."""
        req_id = str(uuid4())
        self._ia_resync_waiters[req_id] = True
        if reauth_cb:
            self._resync_reauth[req_id] = reauth_cb
        await self.write_params(
            stream,
            "request_identity_announcement",
            {"id": req_id, "txn_id": txn_id or ""},
        )

    async def request_identity_announcement(self, body, stream):
        """Peer is missing our IA — look up by txn_id and respond."""
        params = body.get("params", {}) or {}
        req_id = params.get("id", "")
        txn_id = params.get("txn_id", "") or ""
        txn = None
        if txn_id:
            txn = await self.config.mongo.async_db.miner_transactions.find_one(
                {"id": txn_id}, {"_id": 0}
            )
            if not txn:
                async for doc in self.config.mongo.async_db.blocks.aggregate(
                    [
                        {"$match": {"transactions.id": txn_id}},
                        {"$unwind": "$transactions"},
                        {"$match": {"transactions.id": txn_id}},
                        {"$replaceRoot": {"newRoot": "$transactions"}},
                        {"$limit": 1},
                    ]
                ):
                    txn = doc
                    break
        await self.write_params(
            stream,
            "identity_announcement_response",
            {"id": req_id, "txn": txn or {}},
        )

    async def identity_announcement_response(self, body, stream):
        """Ingest peer IA txn and fire pending re-auth callback."""
        params = body.get("params", {}) or {}
        req_id = params.get("id", "")
        txn = params.get("txn") or {}
        if req_id not in self._ia_resync_waiters and req_id not in self._resync_reauth:
            return
        self._ia_resync_waiters.pop(req_id, None)
        if txn and txn.get("id"):
            await self._accept_peer_kel_chain([txn])
        reauth_cb = self._resync_reauth.pop(req_id, None)
        if reauth_cb:
            await reauth_cb(txn)

    # ── end identity-announcement pull ─────────────────────────────────────

    async def getblocks(self, body, stream):
        # get blocks should be done only by syncing peers
        params = body.get("params")
        start_index = int(params.get("start_index", 0))
        end_index = min(
            int(params.get("end_index", 0)), start_index + CHAIN.MAX_BLOCKS_PER_MESSAGE
        )
        blocks = self.config.mongo.async_db.blocks.find(
            {
                "$and": [
                    {"index": {"$gte": start_index}},
                    {"index": {"$lte": end_index}},
                ]
            },
            {"_id": 0},
        ).sort([("index", 1)])
        result = await blocks.to_list(length=CHAIN.MAX_BLOCKS_PER_MESSAGE)

        message = {"blocks": result, "start_index": start_index}
        await self.write_result(stream, "blocksresponse", message, body["id"])
        if stream.peer.protocol_version > 1:
            self.retry_messages[
                (stream.peer.rid, "blocksresponse", start_index, body["id"])
            ] = message

    async def service_provider_request(self, body, stream):
        payload = body.get("params", {})
        if not payload.get("seed_gateway"):
            return
        seed_gateway = SeedGateway.from_dict(payload.get("seed_gateway"))
        if (
            self.config.peer.__class__ == SeedGateway
            and self.config.peer.identity.username_signature
            == seed_gateway.identity.username_signature
        ):
            service_provider = None
            for x, service_provider in self.config.nodeServer.inbound_streams[
                ServiceProvider.__name__
            ].items():
                break

            if not service_provider:
                return
            payload[service_provider.peer.source_property] = (
                service_provider.peer.to_dict()
            )
            scheme = "wss" if service_provider.peer.http_protocol == "https" else "ws"
            payload[service_provider.peer.source_property][
                "websocket_host"
            ] = f"{scheme}://{service_provider.peer.http_host}:{service_provider.peer.http_port}"
            return await self.write_params(stream, "service_provider_request", payload)
        payload2 = payload.copy()
        payload2.setdefault(
            self.config.peer.source_property, self.config.peer.to_dict()
        )
        async for peer_stream in self.config.peer.get_service_provider_request_peers(
            stream.peer, payload
        ):
            try:
                await self.write_params(
                    peer_stream, "service_provider_request", payload2
                )
            except:
                await peer_stream.write_params("service_provider_request", payload2)

    def _kel_broadcast_groups(self, txns):
        from yadacoin.core.keyeventlog import KeyEventFlag, classify_key_event_flag

        by_pkh = {}
        for txn in txns:
            pkh = getattr(txn, "public_key_hash", None) or ""
            if pkh and pkh not in by_pkh:
                by_pkh[pkh] = txn
        used = set()
        groups = []
        for txn in txns:
            sig = getattr(txn, "transaction_signature", None)
            if not sig or sig in used:
                continue
            try:
                flag = classify_key_event_flag(txn)
            except Exception:
                flag = None
            if flag != KeyEventFlag.CONFIRMING:
                continue
            parent = by_pkh.get(getattr(txn, "prev_public_key_hash", None) or "")
            if parent is None or not getattr(parent, "transaction_signature", None):
                used.add(sig)
                continue
            groups.append([parent, txn])
            used.add(parent.transaction_signature)
            used.add(sig)
        for txn in txns:
            sig = getattr(txn, "transaction_signature", None)
            if not sig or sig in used:
                continue
            groups.append([txn])
        return groups

    def _newtxn_payload(self, txns):
        if len(txns) == 1:
            return {"transaction": txns[0].to_dict()}
        return {"transactions": [txn.to_dict() for txn in txns]}

    async def _accept_txn_package(self, raw_items, body, stream):
        from pymongo import ReplaceOne
        from pymongo.errors import BulkWriteError

        txns = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            txns.append(Transaction.from_dict(item))
        if not txns:
            return
        for txn in txns:
            if txn.coinbase or self._is_coinbase_shaped(txn):
                self.config.app_log.warning(
                    "Rejecting coinbase transaction in newtxn package: %s",
                    txn.transaction_signature,
                )
                await self._confirm_txn_ids(
                    stream, [t.transaction_signature for t in txns], body
                )
                return
        missing = []
        for txn in txns:
            existing = await self.config.mongo.async_db.miner_transactions.find_one(
                {"id": txn.transaction_signature}
            )
            if not existing:
                missing.append(txn)
        if not missing:
            await self._confirm_txn_ids(
                stream, [txn.transaction_signature for txn in txns], body
            )
            return
        check_max_inputs = (
            self.config.LatestBlock.block.index > CHAIN.CHECK_MAX_INPUTS_FORK
        )
        check_masternode_fee = (
            self.config.LatestBlock.block.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK
        )
        check_kel = self.config.LatestBlock.block.index >= CHAIN.CHECK_KEL_FORK
        check_dynamic_nodes = (
            self.config.LatestBlock.block.index >= CHAIN.DYNAMIC_NODES_FORK
        )
        check_branch_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK
        )
        check_credential_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK
        )
        check_multi_rotation = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK
        )
        for txn in missing:
            try:
                await txn.verify(
                    check_input_spent=True,
                    check_max_inputs=check_max_inputs,
                    check_masternode_fee=check_masternode_fee,
                    check_kel=check_kel,
                    check_dynamic_nodes=check_dynamic_nodes,
                    check_branch_announcement=check_branch_announcement,
                    check_credential_announcement=check_credential_announcement,
                    check_multi_rotation=check_multi_rotation,
                    mempool=True,
                    batch_txns=txns,
                )
            except Exception as exc:
                self.config.app_log.warning(
                    "newtxn package rejected; pair left intact: %s (%s)",
                    txn.transaction_signature,
                    exc,
                )
                await self._confirm_txn_ids(
                    stream, [t.transaction_signature for t in txns], body
                )
                return
        ops = []
        for txn in missing:
            ops.append(
                ReplaceOne(
                    {"id": txn.transaction_signature},
                    await txn.mempool_doc(),
                    upsert=True,
                )
            )
        try:
            await self.config.mongo.async_db.miner_transactions.bulk_write(
                ops, ordered=True
            )
        except BulkWriteError as exc:
            self.config.app_log.warning(
                "newtxn package store rejected; KEL slot occupied: %s",
                exc.details.get("writeErrors"),
            )
            await self._confirm_txn_ids(
                stream, [t.transaction_signature for t in txns], body
            )
            return
        await self._confirm_txn_ids(
            stream, [txn.transaction_signature for txn in txns], body
        )
        try:
            await self._broadcast_txn_package(txns)
        except Exception as exc:
            self.config.app_log.warning("newtxn package relay failed: %s", exc)
        for txn in txns:
            await self.config.notifier.notify_new_transaction(txn)

    async def _confirm_txn_ids(self, stream, txn_ids, body):
        if stream.peer.protocol_version > 3:
            await self.write_result(
                stream,
                "newtxn_confirmed",
                {"transaction_ids": list(txn_ids)},
                body["id"],
            )
        elif stream.peer.protocol_version > 2 and len(txn_ids) == 1:
            await self.write_result(
                stream,
                "newtxn_confirmed",
                {"transaction_id": txn_ids[0]},
                body["id"],
            )
        for txn_id in txn_ids:
            await self.config.mongo.async_db.txn_tracking.update_one(
                {"rid": stream.peer.rid},
                {
                    "$set": {
                        "host": stream.peer.host,
                        f"transactions.{txn_id}": int(time.time()),
                    }
                },
                upsert=True,
            )

    async def _broadcast_txn_package(self, txns):
        payload = self._newtxn_payload(txns)
        sigs = [txn.transaction_signature for txn in txns if txn.transaction_signature]

        async def _send(peer_stream, retry_store):
            if peer_stream.peer.protocol_version > 1:
                for sig in sigs:
                    retry_store[(peer_stream.peer.rid, "newtxn", sig)] = payload
            await self.write_params(peer_stream, "newtxn", payload)

        async for peer_stream in self.config.peer.get_inbound_streams():
            await _send(peer_stream, self.retry_messages)
        for peer_stream in await self.config.peer.get_outbound_streams():
            await _send(peer_stream, self.config.nodeClient.retry_messages)

    async def newtxn(self, body, stream):
        """
        Handles incoming new transactions and ensures they are valid before processing.

        - Verifies if the transaction already exists in the mempool to prevent duplicates.
        - Checks for double-spending by ensuring none of the transaction inputs have been used before.
        - Tracks incoming transactions per host and transaction ID for monitoring.
        - Immediately stores the sender in `txn_tracking` to prevent re-sending the transaction to them.
        - Adds the transaction to the processing queue if all validations pass.
        - If the transaction involves a known WebSocket user, forwards it to the appropriate peer.

        ### Protocol version handling:
        - `protocol_version > 2`: The node confirms transactions by returning the full transaction payload.
        - `protocol_version > 3`: The node optimizes transaction confirmation by returning only `transaction_id`.

        The method ensures efficient transaction propagation across the network while reducing unnecessary database queries.
        """
        payload = body.get("params", {})
        packaged = payload.get("transactions")
        if isinstance(packaged, list) and packaged:
            await self._accept_txn_package(packaged, body, stream)
            return
        transaction = payload.get("transaction")
        txn = None

        if transaction:
            txn = Transaction.from_dict(transaction)
        elif payload.get("hash"):
            txn = Transaction.from_dict(payload)

        if txn is None:
            self.config.app_log.info(
                "[NEW_TXN] No valid transaction received, ignoring request."
            )
            return

        txn_id = txn.transaction_signature

        existing_txn = await self.config.mongo.async_db.miner_transactions.find_one(
            {"id": txn_id}
        )
        if existing_txn:
            self.config.app_log.warning(
                f"Transaction {txn_id} already in mempool! Ignoring."
            )
            await self._confirm_newtxn(stream, txn, body)
            return

        if txn.are_kel_fields_populated() and await txn.is_already_in_mempool():
            self.config.app_log.warning(
                f"KEL Transaction {txn_id} already in mempool! Ignoring."
            )
            return

        input_ids = [input_item.id for input_item in txn.inputs]
        existing_input_txn = (
            await self.config.mongo.async_db.miner_transactions.find_one(
                {"public_key": txn.public_key, "inputs.id": {"$in": input_ids}}
            )
        )
        if existing_input_txn:
            self.config.app_log.warning(
                f"Duplicate transaction detected for {txn_id}! Ignoring."
            )
            return

        if (
            self.config.LatestBlock.block.index >= CHAIN.XEGGEX_HACK_FORK
            and self.config.LatestBlock.block.index < CHAIN.CHECK_KEL_FORK
        ) or (self.config.LatestBlock.block.index >= CHAIN.XEGGEX_HACK_FORK_2):
            remove = False
            if (
                txn.public_key
                == "02fd3ad0e7a613672d9927336d511916e15c507a1fab225ed048579e9880f15fed"
            ):
                remove = True
            if not remove:
                for output in txn.outputs:
                    if output.to == "1Kh8tcPNxJsDH4KJx4TzLbqWwihDfhFpzj":
                        remove = True
                        break
            if remove:
                self.config.app_log.info(
                    f"New txn rejected: Xeggex wallet has been frozen."
                )
                return

        self.newtxn_tracker.by_host[stream.peer.host] = (
            self.newtxn_tracker.by_host.get(stream.peer.host, 0) + 1
        )

        self.config.processing_queues.transaction_queue.add(
            TransactionProcessingQueueItem(txn, stream)
        )
        await self._confirm_newtxn(stream, txn, body)

        await self.config.notifier.notify_new_transaction(txn)

        if MODES.WEB.value not in self.config.modes:
            return

        ws_users = self.config.websocketServer.inbound_streams[User.__name__]

        peer_stream = None
        if txn.requested_rid in ws_users:
            peer_stream = ws_users[txn.requested_rid]

        if txn.requester_rid in ws_users:
            peer_stream = ws_users[txn.requester_rid]

        if txn.rid in ws_users:
            peer_stream = ws_users[txn.rid]

        for output in txn.outputs:
            if output.to in ws_users:
                peer_stream = ws_users[output.to]

        if peer_stream:
            await peer_stream.newtxn(body, source="tcpsocket")

    async def process_transaction_queue(self):
        mempool_transactions = []

        async for txn in (
            self.config.mongo.async_db.miner_transactions.find(
                {"relationship.smart_contract": {"$exists": False}}
            )
            .sort([("fee", -1), ("time", 1)])
            .limit(1000)
        ):
            try:
                mempool_transactions.append(Transaction.from_dict(txn))
            except Exception as e:
                self.config.app_log.error(f"Failed to process mempool txn: {e}")

        transactions = [
            x.transaction
            for x in self.config.processing_queues.transaction_queue.queue.values()
        ] + mempool_transactions

        if (
            self.config.LatestBlock.block.index + 1
            >= CHAIN.ALLOW_SAME_BLOCK_SPENDING_FORK
        ):
            items_indexed = {x.transaction_signature: x for x in transactions}
            for txn in transactions:
                for input_item in txn.inputs:
                    if input_item.id in items_indexed:
                        input_item.input_txn = items_indexed[input_item.id]
                        items_indexed[input_item.id].spent_in_txn = txn

        item = self.config.processing_queues.transaction_queue.pop()
        i = 0  # max loops
        to_retry = []
        while item:
            if item.retry_time and item.retry_time < int(time.time()):
                to_retry.append(item)
                item = self.config.processing_queues.transaction_queue.pop()
                if not item:
                    break
            self.config.processing_queues.transaction_queue.inc_num_items_processed()
            await self.process_transaction_queue_item(item)

            i += 1
            if i >= 100:
                self.config.app_log.info(
                    "process_transaction_queue: max loops exceeded, exiting"
                )
                return

            item = self.config.processing_queues.transaction_queue.pop()

        if hasattr(self.config, "transaction_retry_seconds"):
            transaction_retry_seconds = self.config.transaction_retry_seconds
        else:
            transaction_retry_seconds = 60
        for retry_item in to_retry:
            self.config.processing_queues.transaction_queue.add(
                TransactionProcessingQueueItem(
                    retry_item.transaction,
                    retry_item.stream,
                    int(time.time()) + transaction_retry_seconds,
                ),
                ignore_last_popped=True,
            )

    async def process_transaction_queue_item(self, item):
        """
        Processes each transaction from the queue, verifies it, and propagates it to unconfirmed peers.

        - Runs transaction verification with the latest validation rules.
        - Stores the transaction in `miner_transactions` if valid.
        - Checks `txn_tracking` in MongoDB to avoid sending to already confirmed peers.
        - Sends transaction to inbound and outbound peers who have not yet confirmed it.
        """
        txn = item.transaction

        # from_dict clears coinbase; resolve containing block to classify.
        block = await self._resolve_block_for_txn(txn)
        if block is not None:
            txn.coinbase = Block.is_coinbase(block, txn)
        elif self._is_coinbase_shaped(txn):
            txn.coinbase = True

        # Coinbases are block-only.  Never enter miner_transactions.
        if txn.coinbase:
            self.config.app_log.warning(
                f"Rejecting coinbase transaction submitted to mempool: {txn.transaction_signature}"
            )
            await self._purge_mempool_txn(txn)
            return

        check_max_inputs = False
        if self.config.LatestBlock.block.index > CHAIN.CHECK_MAX_INPUTS_FORK:
            check_max_inputs = True

        check_masternode_fee = False
        if self.config.LatestBlock.block.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK:
            check_masternode_fee = True

        check_kel = False
        if self.config.LatestBlock.block.index >= CHAIN.CHECK_KEL_FORK:
            check_kel = True

        check_dynamic_nodes = False
        if self.config.LatestBlock.block.index >= CHAIN.DYNAMIC_NODES_FORK:
            check_dynamic_nodes = True

        check_branch_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK
        )
        check_credential_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK
        )
        check_multi_rotation = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK
        )
        try:
            await txn.verify(
                check_input_spent=True,
                check_max_inputs=check_max_inputs,
                check_masternode_fee=check_masternode_fee,
                check_kel=check_kel,
                check_dynamic_nodes=check_dynamic_nodes,
                check_branch_announcement=check_branch_announcement,
                check_credential_announcement=check_credential_announcement,
                check_multi_rotation=check_multi_rotation,
                mempool=True,
                block=block,
            )
        except (
            MissingInputTransactionException,
            KELExceptionPredecessorNotYetInMempool,
            KELExceptionPreviousKeyHashReferenceMissing,
            KELLogUnbuildableException,
        ):
            # Transient: prerequisite txn may not have arrived yet. Store in mempool so
            # it is available once the prerequisite is present (same behaviour as local node).
            self.config.app_log.warning(
                f"process_transaction_queue_item, transient error — holding in mempool: {txn.transaction_signature}"
            )
            if not await self._store_mempool_txn(txn):
                return
            await self._broadcast_newtxn(txn)
            return
        except Exception as e:
            await Transaction.handle_exception(e, txn)
            return

        if self.config.LatestBlock.block.index >= CHAIN.TXN_V3_FORK:
            if not hasattr(txn, "version"):
                return
            if int(txn.version) < 3:
                return

        if await self.config.mongo.async_db.blocks.find_one(
            {"transactions.id": txn.transaction_signature}
        ):
            return

        if not await self._store_mempool_txn(txn):
            return

        await self._broadcast_newtxn(txn)

    async def _store_mempool_txn(self, txn):
        from pymongo.errors import DuplicateKeyError

        try:
            await txn.upsert_mempool()
        except DuplicateKeyError:
            self.config.app_log.warning(
                f"KEL slot already occupied, not storing {txn.transaction_signature}"
            )
            return False
        return True

    async def _confirm_newtxn(self, stream, txn, body):
        txn_id = txn.transaction_signature
        if stream.peer.protocol_version > 3:
            await self.write_result(
                stream, "newtxn_confirmed", {"transaction_id": txn_id}, body["id"]
            )
        elif stream.peer.protocol_version > 2:
            await self.write_result(
                stream, "newtxn_confirmed", {"transaction": txn.to_dict()}, body["id"]
            )

        await self.config.mongo.async_db.txn_tracking.update_one(
            {"rid": stream.peer.rid},
            {
                "$set": {
                    "host": stream.peer.host,
                    f"transactions.{txn_id}": int(time.time()),
                }
            },
            upsert=True,
        )

    async def _broadcast_newtxn(self, txn):
        confirmed_peers = await self.config.mongo.async_db.txn_tracking.find(
            {f"transactions.{txn.transaction_signature}": {"$exists": True}}
        ).to_list(length=None)

        confirmed_rids = {peer["rid"] for peer in confirmed_peers}

        payload = {"transaction": txn.to_dict()}

        async for peer_stream in self.config.peer.get_inbound_streams():
            if peer_stream.peer.rid in confirmed_rids:
                self.config.app_log.debug(
                    f"Skipping {peer_stream.peer.rid} - already confirmed."
                )
                continue
            await self.write_params(peer_stream, "newtxn", payload)
            if peer_stream.peer.protocol_version > 1:
                self.retry_messages[
                    (peer_stream.peer.rid, "newtxn", txn.transaction_signature)
                ] = payload

        for peer_stream in await self.config.peer.get_outbound_streams():
            if peer_stream.peer.rid in confirmed_rids:
                self.config.app_log.debug(
                    f"Skipping {peer_stream.peer.rid} - already confirmed."
                )
                continue
            await self.write_params(peer_stream, "newtxn", payload)
            if peer_stream.peer.protocol_version > 1:
                self.config.nodeClient.retry_messages[
                    (peer_stream.peer.rid, "newtxn", txn.transaction_signature)
                ] = payload

    async def newtxn_confirmed(self, body, stream):
        """
        Handles transaction confirmation received from a peer.

        - Extracts the confirmed transaction ID from the response.
        - Supports both protocol versions:
          - If `protocol_version > 3`, confirmation contains only `transaction_id`.
          - If `protocol_version > 2`, confirmation contains full transaction data.
        - Removes the transaction from the retry queue if it was previously pending.
        - Marks the peer as a confirmed receiver of the transaction to avoid redundant processing.

        This method ensures efficient tracking of confirmed transactions and prevents unnecessary retransmissions.
        """

        result = body.get("result", {})

        txn_ids = list(result.get("transaction_ids") or [])
        txn_id = result.get("transaction_id")
        if txn_id:
            txn_ids.append(txn_id)

        if not txn_ids and result.get("transaction"):
            txn = Transaction.from_dict(result.get("transaction"))
            txn_ids.append(txn.transaction_signature)

        if not txn_ids:
            self.config.app_log.warning(
                "[NEW_TXN_CONFIRM] Received confirmation without a transaction ID!"
            )
            return

        for txn_id in txn_ids:
            retry_key = (stream.peer.rid, "newtxn", txn_id)
            self.retry_messages.pop(retry_key, None)
            self.config.nodeServer.retry_messages.pop(retry_key, None)
            self.config.nodeClient.retry_messages.pop(retry_key, None)
            await self.config.mongo.async_db.txn_tracking.update_one(
                {"rid": stream.peer.rid},
                {
                    "$set": {
                        "host": stream.peer.host,
                        f"transactions.{txn_id}": int(time.time()),
                    }
                },
                upsert=True,
            )
            self.config.app_log.info(
                f"[NEW_TXN_CONFIRM] Transaction {txn_id} confirmed by peer {stream.peer.rid}. Peer added to confirmed list."
            )

    PQ_AUTH_SCHEME = "mldsa65"

    def _pq_only_auth_active(self) -> bool:
        try:
            return (
                int(
                    getattr(getattr(self.config.LatestBlock, "block", None), "index", 0)
                    or 0
                )
                >= CHAIN.PQ_SIGNATURE_FORK
            )
        except (TypeError, ValueError):
            return False

    def _sign_auth(self, private_hex, transcript, pq_pair, pq_only):
        from yadacoin.core import pqcrypto as _pqc

        if pq_only:
            if not pq_pair:
                raise ValueError("ML-DSA handshake key is unavailable")
            return _pqc.mldsa_sign(transcript.encode("utf-8"), pq_pair[0])
        return NodeKeyRotationManager._sign(private_hex, transcript, pq_keypair=False)

    def _verify_auth(self, signature, transcript, secp_public, expected_pq, pq_only):
        from yadacoin.core import pqcrypto as _pqc

        if pq_only:
            if expected_pq is None:
                return False
            return _pqc.mldsa_verify(
                signature, transcript.encode("utf-8"), bytes(expected_pq)
            )
        return _pqc.verify_any(
            signature,
            transcript.encode("utf-8"),
            bytes(secp_public),
            allow_hybrid=False,
        )

    async def enforce_p2p_pq_auth(self, height):
        """Drop non-ML-DSA sessions once PQ handshake auth is mandatory."""
        try:
            if int(height) < CHAIN.PQ_SIGNATURE_FORK:
                return
        except (TypeError, ValueError):
            return
        streams = list(getattr(self, "inbound_streams", {}).values())
        streams += list(getattr(self, "outbound_streams", {}).values())
        seen = set()
        for item in streams:
            if isinstance(item, dict):
                continue
            if id(item) in seen:
                continue
            seen.add(id(item))
            if getattr(item, "auth_pq_only", False):
                continue
            await self.remove_peer(
                item, reason="ML-DSA handshake required at fork; reconnecting"
            )

    async def enforce_p2p_kem(self, height):
        """Drop legacy X25519 sessions once ML-KEM is mandatory."""
        try:
            if not CHAIN.ml_kem_fork_active(height):
                return
        except (TypeError, ValueError):
            return
        streams = list(getattr(self, "inbound_streams", {}).values())
        streams += list(getattr(self, "outbound_streams", {}).values())
        seen = set()
        for item in streams:
            if isinstance(item, dict):
                continue
            if id(item) in seen:
                continue
            seen.add(id(item))
            cipher = getattr(item, "session_cipher", None)
            if cipher is None or getattr(cipher, "hybrid", False):
                continue
            await self.remove_peer(item, reason="ML-KEM required at fork; reconnecting")

    async def newblock(self, body, stream):
        """
        Handles the reception of a new block from a peer node.

        - Extracts block data from the received payload.
        - Sends a confirmation response (`newblock_confirmed`) back to the sender.
        - Checks if the block already exists in the database to prevent redundant processing.
        - Adds the block to the processing queue if it's new.
        - Supports both protocol versions:
          - If `protocol_version > 3`, confirmation contains only `block_hash` and `block_index`.
          - If `protocol_version > 1`, confirmation contains the full payload.

        This method ensures efficient block propagation by preventing duplicate processing
        and reducing unnecessary load on the node.
        """
        payload = body.get("params", {}).get("payload", {})

        if not payload.get("block"):
            self.config.app_log.info("[NEW_BLOCK] Received newblock, but no payload")
            return

        block_index = payload["block"].get("index")
        block_hash = payload["block"].get("hash")
        await self.enforce_p2p_kem(block_index)
        await self.enforce_p2p_pq_auth(block_index)

        try:
            if block_index is not None:
                if not getattr(stream.peer, "block", None) or int(block_index) >= int(
                    getattr(stream.peer.block, "index", 0)
                ):
                    stream.peer.block = await Block.from_dict(payload["block"])
                if int(block_index) > int(self.config.LatestBlock.block.index):
                    stream.synced = False
        except Exception:
            pass

        if stream.peer.protocol_version > 3:
            confirm_message = {"block_hash": block_hash, "block_index": block_index}
        elif stream.peer.protocol_version > 1:
            confirm_message = body.get("params", {})

        await self.config.nodeShared.write_result(
            stream, "newblock_confirmed", confirm_message, body["id"]
        )

        existing_block = await self.config.mongo.async_db.blocks.find_one(
            {"index": block_index, "hash": block_hash}
        )

        if existing_block:
            self.config.app_log.warning(
                f"[NEW_BLOCK] Block {block_index} already exists in DB, skipping processing."
            )
            return

        self.config.processing_queues.block_queue.add(
            BlockProcessingQueueItem(Blockchain(payload.get("block")), stream, body)
        )

    async def newblock_confirmed(self, body, stream):
        """
        Handles block confirmation messages received from peer nodes.

        - Extracts block hash and index from the response.
        - Supports both protocol versions:
          - If `protocol_version > 3`, confirmation contains only `block_hash` and `block_index`.
          - If `protocol_version > 1 , confirmation contains a full block payload.
        - Removes the corresponding entry from the retry queue if it was pending.

        This method improves synchronization and prevents redundant retry attempts.
        """

        payload = body.get("result", {})

        block_hash = payload.get("block_hash")
        payload.get("block_index")

        if block_hash is None and payload.get("payload"):
            block = await Block.from_dict(payload.get("payload").get("block"))
            block_hash = block.hash
            block.index

        if not block_hash:
            self.config.app_log.warning(
                "[NEW_BLOCK_CONFIRM] Received confirmation without a block hash!"
            )
            return

        retry_key = (stream.peer.rid, "newblock", block_hash)
        if retry_key in self.retry_messages:
            del self.retry_messages[retry_key]

    async def ensure_previous_block(self, block, stream):
        have_prev = await self.ensure_previous_on_blockchain(block)
        if not have_prev:
            have_prev = await self.ensure_previous_in_consensus(block)
            if not have_prev:
                await self.write_params(
                    stream,
                    "getblock",
                    {"hash": block.prev_hash, "index": block.index - 1},
                )
                return False
        return True

    async def ensure_previous_on_blockchain(self, block):
        return await self.config.mongo.async_db.blocks.find_one(
            {"hash": block.prev_hash}
        )

    async def ensure_previous_in_consensus(self, block):
        return await self.config.mongo.async_db.consensus.find_one(
            {"block.hash": block.prev_hash}
        )

    async def fill_gap(self, end_index, stream, first_block=None):
        """Fetch history needed to connect an unlinked inbound tip/batch.

        Index-contiguous chains can still be hash-divergent (forks). The old
        early-return when ``end_index - 1 <= local_tip + 1`` skipped those
        entirely. Always pull an overlapping window ending just before the
        failed block, and seed a parent ``getblock`` when we have the tip.
        """
        our_index = int(self.config.LatestBlock.block.index)
        end = max(0, int(end_index) - 1)
        max_batch = int(CHAIN.MAX_BLOCKS_PER_MESSAGE)

        if first_block is not None and getattr(first_block, "prev_hash", None):
            try:
                await self.config.nodeShared.write_params(
                    stream,
                    "getblock",
                    {
                        "hash": first_block.prev_hash,
                        "index": int(first_block.index) - 1,
                    },
                )
            except Exception:
                pass

        # Peer blocks at heights we already have (hash fork) plus any gap.
        start = max(0, end - max_batch + 1)
        if start > our_index:
            start = max(0, our_index - max_batch + 1)
        if end < our_index:
            # Ensure the window reaches our tip so competing blocks at shared
            # heights are included, not only a hole below the fork.
            end = our_index

        if start > end:
            return

        await self.config.nodeShared.write_params(
            stream,
            "getblocks",
            {"start_index": int(start), "end_index": int(end)},
        )

    async def send_mempool(self, peer_stream):
        # Mempool verify needs a complete local chain; skip until we are synced
        # with outbound peers so we do not reject valid tip-state transactions.
        if not await Peer.is_synced():
            self.config.app_log.debug("send_mempool: skipping, node not synced yet")
            return

        check_max_inputs = False
        if self.config.LatestBlock.block.index > CHAIN.CHECK_MAX_INPUTS_FORK:
            check_max_inputs = True

        check_masternode_fee = False
        if self.config.LatestBlock.block.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK:
            check_masternode_fee = True

        check_kel = False
        if self.config.LatestBlock.block.index >= CHAIN.CHECK_KEL_FORK:
            check_kel = True

        check_dynamic_nodes = False
        if self.config.LatestBlock.block.index >= CHAIN.DYNAMIC_NODES_FORK:
            check_dynamic_nodes = True

        check_branch_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK
        )
        check_credential_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK
        )
        check_multi_rotation = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK
        )
        block_cache = {}
        relayable = []
        async for x in self.config.mongo.async_db.miner_transactions.find({}):
            txn = Transaction.from_dict(x)
            block = await self._resolve_block_for_txn(txn, block_cache)
            if block is not None:
                txn.coinbase = Block.is_coinbase(block, txn)
                # Confirmed txns never belong in mempool / newtxn relay.
                await self._purge_mempool_txn(txn)
                continue
            if txn.coinbase or self._is_coinbase_shaped(txn):
                await self._purge_mempool_txn(txn)
                continue
            relayable.append(txn)
        for group in self._kel_broadcast_groups(relayable):
            try:
                for txn in group:
                    await txn.verify(
                        check_max_inputs=check_max_inputs,
                        check_masternode_fee=check_masternode_fee,
                        check_kel=check_kel,
                        check_dynamic_nodes=check_dynamic_nodes,
                        check_branch_announcement=check_branch_announcement,
                        check_credential_announcement=check_credential_announcement,
                        check_multi_rotation=check_multi_rotation,
                        mempool=True,
                        batch_txns=group,
                    )
            except Exception as e:
                sig = group[0].transaction_signature if group else ""
                self.config.app_log.debug(f"send_mempool: skipping {sig}: {e}")
                continue
            payload = self._newtxn_payload(group)
            await self.write_params(peer_stream, "newtxn", payload)
            if peer_stream.peer.protocol_version > 1:
                for txn in group:
                    self.retry_messages[
                        (peer_stream.peer.rid, "newtxn", txn.transaction_signature)
                    ] = payload

    async def send_mempool_to_sync_peers(self):
        """Push mempool once the node is fully synced with outbound peers."""
        if not await Peer.is_synced():
            return
        async for peer_stream in self.config.peer.get_sync_peers():
            await self.send_mempool(peer_stream)

    async def send_block_to_peers(self, block):
        async for peer_stream in self.config.peer.get_sync_peers():
            if (
                hasattr(peer_stream.peer, "block")
                and peer_stream.peer.block.index > block.index + 100
            ):
                continue
            await self.send_block_to_peer(block, peer_stream)

    async def send_block_to_peer(self, block, peer_stream):
        payload = {"payload": {"block": block.to_dict()}}
        await self.write_params(peer_stream, "newblock", payload)
        if peer_stream.peer.protocol_version > 1:
            self.retry_messages[(peer_stream.peer.rid, "newblock", block.hash)] = (
                payload
            )

    async def get_next_block(self, block, peer_stream):
        """We should get another block, but only from a specific peer"""
        peer_id = getattr(peer_stream.peer, "rid", "Unknown")
        self.config.app_log.info(
            f"Requesting next block {block.index + 1} from peer {peer_id}"
        )

        try:
            await self.write_params(peer_stream, "getblock", {"index": block.index + 1})
        except Exception as e:
            self.config.app_log.error(
                f"Error requesting next block from peer {peer_id}: {e}"
            )

    async def getblock(self, body, stream):
        # get blocks should be done only by syncing peers
        params = body.get("params")
        block_hash = params.get("hash")
        block_index = params.get("index")
        block = await self.config.mongo.async_db.blocks.find_one(
            {"hash": block_hash}, {"_id": 0}
        )
        if not block:
            block = await self.config.mongo.async_db.consensus.find_one(
                {"block.hash": block_hash}, {"_id": 0}
            )
            if block:
                block = block["block"]
            else:
                block = await self.config.mongo.async_db.blocks.find_one(
                    {"index": block_index}, {"_id": 0}
                )
        if block:
            message = {"block": block}
            await self.write_result(stream, "blockresponse", message, body["id"])
            if stream.peer.protocol_version > 1:
                self.retry_messages[
                    (stream.peer.rid, "blockresponse", block["hash"], body["id"])
                ] = message
        else:
            await self.write_result(stream, "blockresponse", {}, body["id"])

    async def blocksresponse(self, body, stream):
        """
        Handles the response containing blockchain blocks from a peer node.

        - Extracts block data from the received response.
        - Sends a minimal confirmation (`blocksresponse_confirmed`) containing only `start_index`.
        - Processes received blocks and ensures they fit within the node's blockchain.
        - Builds forward and backward chains to maintain network synchronization.
        - Reduces unnecessary data transfer by avoiding sending large payloads.

        This method improves synchronization efficiency and prevents excessive network load.
        """
        result = body.get("result")
        blocks = result.get("blocks")

        if stream.peer.protocol_version > 1:
            start_index = body.get("result", {}).get("start_index", None)
            await self.write_result(
                stream,
                "blocksresponse_confirmed",
                {"start_index": start_index},
                body["id"],
            )

        if not blocks:
            self.config.app_log.info(f"blocksresponse, no blocks, {stream.peer.host}")
            self.config.consensus.syncing = False
            peer_block = getattr(stream.peer, "block", None)
            peer_index = getattr(peer_block, "index", None) if peer_block else None
            our_index = self.config.LatestBlock.block.index
            try:
                peer_ahead = peer_index is not None and int(peer_index) > int(our_index)
            except (TypeError, ValueError):
                peer_ahead = False
            was_synced = bool(getattr(stream, "synced", False))
            stream.synced = not peer_ahead
            # Auth-time send_mempool is deferred until sync; push once caught up.
            if stream.synced and not was_synced:
                await self.send_mempool_to_sync_peers()
            return

        self.config.consensus.syncing = True
        blocks = [
            await Block.from_dict(x)
            for x in blocks
            if isinstance(x, dict) and x.get("hash")
        ]
        if not blocks:
            self.config.app_log.warning(
                "blocksresponse contained no valid block hashes from %s",
                stream.peer.host,
            )
            self.config.consensus.syncing = False
            return
        first_inbound_block = blocks[0]
        stream.peer.block = blocks[-1]
        stream.synced = False
        forward_blocks_chain = await self.config.consensus.build_remote_chain(
            blocks[-1]
        )
        (
            backward_blocks,
            status,
        ) = await self.config.consensus.build_backward_from_block_to_fork(
            first_inbound_block, [], stream
        )

        if not status:
            # Keep unconnected tips so parent getblock / overlapping getblocks
            # can complete the fork walk instead of discarding the batch.
            try:
                for inbound in blocks:
                    await self.config.consensus.insert_consensus_block(
                        inbound, stream.peer
                    )
            except Exception:
                pass
            await self.fill_gap(
                first_inbound_block.index, stream, first_block=first_inbound_block
            )
            self.config.consensus.syncing = False
            return False

        forward_blocks = blocks + forward_blocks_chain.init_blocks[1:]
        inbound_blockchain = Blockchain(
            sorted(
                list(backward_blocks) + list(forward_blocks),
                key=lambda x: x.index,
            ),
            partial=True,
        )

        self.config.processing_queues.block_queue.add(
            BlockProcessingQueueItem(inbound_blockchain, stream, body)
        )
        self.config.consensus.syncing = False

    async def blocksresponse_confirmed(self, body, stream):
        """
        Handles confirmation of received block responses.

        - Extracts the `start_index` from the response.
        - Removes the corresponding entry from the retry queue to prevent duplicate processing.

        This method ensures proper acknowledgment of received block sync responses.
        """
        params = body.get("result")
        start_index = params.get("start_index")

        if (
            stream.peer.rid,
            "blocksresponse",
            start_index,
            body["id"],
        ) in self.retry_messages:
            del self.retry_messages[
                (stream.peer.rid, "blocksresponse", start_index, body["id"])
            ]

    async def blockresponse(self, body, stream):
        # get blocks should be done only by syncing peers
        result = body.get("result", {})
        if stream.peer.protocol_version > 1:
            await self.config.nodeShared.write_result(
                stream, "blockresponse_confirmed", body.get("result", {}), body["id"]
            )

        raw_block = result.get("block")
        if not isinstance(raw_block, dict) or not raw_block.get("hash"):
            self.config.app_log.info(f"blockresponse, no block, {stream.peer.host}")
            return
        await self.enforce_p2p_kem(raw_block.get("index"))
        await self.enforce_p2p_pq_auth(raw_block.get("index"))

        self.config.processing_queues.block_queue.add(
            BlockProcessingQueueItem(Blockchain(raw_block), stream, body)
        )

    async def blockresponse_confirmed(self, body, stream):
        result = body.get("result")
        raw_block = result.get("block")
        if not isinstance(raw_block, dict) or not raw_block.get("hash"):
            if (
                stream.peer.rid,
                "blockresponse",
                "",
                body["id"],
            ) in self.retry_messages:
                del self.retry_messages[
                    (stream.peer.rid, "blockresponse", "", body["id"])
                ]
            return
        block = await Block.from_dict(result.get("block"))
        if (
            stream.peer.rid,
            "blockresponse",
            block.hash,
            body["id"],
        ) in self.retry_messages:
            del self.retry_messages[
                (stream.peer.rid, "blockresponse", block.hash, body["id"])
            ]

    async def connect(self, body, stream):
        params = body.get("params")
        if not params.get("peer"):
            stream.close()
            return {}

        generic_peer = Peer.from_dict(params.get("peer"))
        min_major, min_minor, min_patch = self.config.min_supported_version
        peer_major, peer_minor, peer_patch = generic_peer.node_version

        self.config.app_log.info(
            f"Incoming connection from {generic_peer.host}:{generic_peer.port} | "
            f"Peer Version: {peer_major}.{peer_minor}.{peer_patch} | "
            f"Node Version: {'.'.join(map(str, self.config.node_version))} | "
            f"Min Supported Version: {'.'.join(map(str, self.config.min_supported_version))}"
        )

        if (
            peer_major < min_major
            or (peer_major == min_major and peer_minor < min_minor)
            or (
                peer_major == min_major
                and peer_minor == min_minor
                and peer_patch < min_patch
            )
        ):
            self.config.app_log.warning(
                f"Peer {generic_peer.host}:{generic_peer.port} rejected "
                f"(version {peer_major}.{peer_minor}.{peer_patch} < {'.'.join(map(str, self.config.min_supported_version))})"
            )

            await self.write_params(
                stream,
                "disconnect",
                {"reason": "Version too old, please upgrade to latest release."},
            )
            stream.close()
            return
        identity_announcement = params["identity_announcement"]
        from pymongo.errors import DuplicateKeyError as _DuplicateKeyError

        try:
            await self.config.mongo.async_db.miner_transactions.replace_one(
                {"id": identity_announcement["id"]},
                identity_announcement,
                upsert=True,
            )
        except _DuplicateKeyError:
            self.config.app_log.warning(
                "Rejecting peer %s:%s: identity announcement %s occupies an "
                "existing key event slot",
                generic_peer.host,
                generic_peer.port,
                identity_announcement.get("id"),
            )
            stream.close()
            return
        generic_peer.identity = Identity(
            public_key=identity_announcement["public_key"],
            username=identity_announcement["relationship"]["identity"]["username"],
            username_signature=identity_announcement["relationship"]["identity"][
                "username_signature"
            ],
        )

        peerCls = None
        if isinstance(self.config.peer, Seed):
            if generic_peer.identity.username_signature in self.config.seeds:
                peerCls = Seed
            elif generic_peer.identity.username_signature in self.config.seed_gateways:
                peerCls = SeedGateway

        elif isinstance(self.config.peer, SeedGateway):
            if generic_peer.identity.username_signature in self.config.seeds:
                peerCls = Seed
            else:
                peerCls = ServiceProvider

        elif isinstance(self.config.peer, ServiceProvider):
            if generic_peer.identity.username_signature in self.config.seed_gateways:
                peerCls = SeedGateway
            elif generic_peer.peer_type == PEER_TYPES.USER.value:
                peerCls = User
            elif generic_peer.peer_type == PEER_TYPES.POOL.value:
                peerCls = Pool

        elif isinstance(self.config.peer, User):
            peerCls = User

        elif isinstance(self.config.peer, Pool):
            peerCls = User
        else:
            self.config.app_log.error("inbound peer is not defined, disconnecting")
            stream.close()
            return {}

        if not peerCls:
            self.config.app_log.error("unknown peer type")
            self.config.app_log.error(generic_peer)
            self.config.app_log.error(params.get("peer"))
            stream.close()
            return {}

        try:
            stream.peer = peerCls.from_dict(params.get("peer"))
        except:
            self.config.app_log.error("invalid peer identity")
            stream.close()
            return {}

        limit = self.config.peer.__class__.type_limit(peerCls)
        self.config.app_log.info(
            f"limit num peers {limit}, currently at {len(self.config.nodeServer.inbound_streams[peerCls.__name__])}"
        )
        if (
            len(self.config.nodeServer.inbound_pending[peerCls.__name__])
            + len(self.config.nodeServer.inbound_streams[peerCls.__name__])
        ) >= limit:
            if not self.config.peer.is_linked_peer(stream.peer):
                self.config.app_log.info("sent capacity message, stream closed")
                await self.write_result(stream, "capacity", {}, body["id"])
                await self.remove_peer(stream)
                return {}

        if (
            generic_peer.rid
            in self.config.nodeServer.inbound_pending[stream.peer.__class__.__name__]
        ):
            await self.remove_peer(
                stream,
                close=False,
                reason=f"{generic_peer.rid} in nodeServer.inbound_pending",
            )
            return {}

        if (
            generic_peer.rid
            in self.config.nodeServer.inbound_streams[stream.peer.__class__.__name__]
        ):
            await self.remove_peer(
                stream,
                close=False,
                reason=f"{generic_peer.rid} in nodeServer.inbound_streams",
            )
            return {}

        if (
            generic_peer.rid
            in self.config.nodeClient.outbound_pending[stream.peer.__class__.__name__]
        ):
            await self.remove_peer(
                stream,
                close=False,
                reason=f"{generic_peer.rid} in nodeServer.outbound_pending",
            )
            return

        if (
            generic_peer.rid
            in self.config.nodeClient.outbound_streams[stream.peer.__class__.__name__]
        ):
            await self.remove_peer(
                stream,
                close=False,
                reason=f"{generic_peer.rid} in nodeServer.outbound_streams",
            )
            return

        try:
            result = verify_signature(
                base64.b64decode(stream.peer.identity.username_signature),
                stream.peer.identity.username.encode(),
                bytes.fromhex(stream.peer.identity.public_key),
            )
            if result:
                self.config.app_log.info(
                    "new {} peer is valid".format(stream.peer.__class__.__name__)
                )
        except:
            self.config.app_log.error("invalid peer identity signature")
            stream.close()
            return {}

        stream._peer_key = stream.peer.rid
        self.config.nodeServer.inbound_streams[peerCls.__name__][
            stream._peer_key
        ] = stream
        # Store the peer's ECDH public key for session cipher derivation
        stream._peer_ecdh_pub = params.get("ecdh_public_key", "")
        # Store the latest ratchet PKH the connecting peer reports having for
        # our chain so challenge can send only the delta they're missing.
        stream._client_latest_ratchet_pkh = params.get("latest_ratchet_pkh", "")
        # Tip of *our* main KEL the client already has — compact kel_chain delta.
        stream._client_latest_kel_pkh = params.get("latest_kel_pkh", "") or ""
        # Accept the peer's compact main-KEL bootstrap if provided.
        kel_chain_list = params.get("kel_chain") or []
        if kel_chain_list:
            try:
                await self._accept_peer_kel_chain(kel_chain_list)
            except Exception as e:
                self.config.app_log.error(
                    f"Failed to accept peer KEL chain from {stream.peer.host}: {e}"
                )
        self.config.app_log.info(
            "Connected to {}: {}".format(
                stream.peer.__class__.__name__,
                stream.peer.identity.username or "(blank)",
            )
        )
        await self._handle_kel_connect(stream, params)
        return {}

    def ensure_protocol_version(self, body, stream):
        params = body.get("params", {})
        peer = params.get("peer", {})
        protocol_version = peer.get("protocol_version", 1)
        stream.peer.protocol_version = protocol_version
        if protocol_version < 5:
            raise ProtocolVersionTooLowError(
                f"Peer {stream.peer.host} is using protocol version {protocol_version}; "
                "version 5+ is required (KEL enforcement). "
                "The peer's key may be compromised — refusing connection."
            )

    async def disconnect(self, body, stream):
        params = body.get("params", {})
        if params.get("reason"):
            self.disconnect_tracker.by_host[stream.peer.host] = (
                self.disconnect_tracker.by_host.get(stream.peer.host, 0) + 1
            )
            self.disconnect_tracker.by_reason[params.get("reason")] = (
                self.disconnect_tracker.by_reason.get(params.get("reason"), 0) + 1
            )
            self.config.app_log.info(f"disconnect: {params.get('reason')}")
        await self.remove_peer(stream, reason="NodeRPC disconnect")

    async def route(self, body, stream):
        # check if rid in peers
        # if rid is in the list, decrypt
        # find the decrypted rid in peer list
        # route the resulting transaction if rid is found
        # if not found, check the websocket peers for rid
        # forward to websocket if rid is found
        # if not found in websockets, rerturn not found
        params = body.get("params")
        route = params["route"]
        if isinstance(self.config.peer, Seed):
            if isinstance(stream.peer, SeedGateway):
                # Being routed out to seed layer from user node
                for rid, peer_stream in self.config.nodeServer.inbound_streams[
                    Seed.__name__
                ].items():
                    if peer_stream == stream:
                        continue
                    await BaseRPC().write_params(peer_stream, "route", params)

                for rid, peer_stream in self.config.nodeClient.outbound_streams[
                    Seed.__name__
                ].items():
                    if peer_stream == stream:
                        continue
                    await BaseRPC().write_params(peer_stream, "route", params)
            elif isinstance(stream.peer, Seed):
                # Being routed in from seed. We should be in the route selector
                for rid, peer_stream in self.config.nodeServer.inbound_streams[
                    SeedGateway.__name__
                ].items():
                    if peer_stream == stream:
                        continue
                    await BaseRPC().write_params(peer_stream, "route", params)

        elif isinstance(self.config.peer, SeedGateway):
            if isinstance(stream.peer, Seed):
                for rid, peer_stream in self.config.nodeServer.inbound_streams[
                    ServiceProvider.__name__
                ].items():
                    if peer_stream == stream:
                        continue
                    await BaseRPC().write_params(peer_stream, "route", params)

            elif isinstance(stream.peer, ServiceProvider):
                for rid, peer_stream in self.config.nodeClient.outbound_streams[
                    Seed.__name__
                ].items():
                    if peer_stream == stream:
                        continue
                    await BaseRPC().write_params(peer_stream, "route", params)

        elif isinstance(self.config.peer, ServiceProvider):
            if isinstance(stream.peer, SeedGateway):
                for rid, peer_stream in self.config.nodeServer.inbound_streams[
                    User.__name__
                ].items():
                    if peer_stream == stream:
                        continue
                    await BaseRPC().write_params(peer_stream, "route", params)

                ws_stream = await self.get_ws_stream(route)
                if ws_stream:
                    await BaseRPC().write_params(peer_stream, "route", params)

            elif isinstance(stream.peer, User):
                for rid, peer_stream in self.config.nodeClient.outbound_streams[
                    SeedGateway.__name__
                ].items():
                    if peer_stream == stream:
                        continue
                    await BaseRPC().write_params(peer_stream, "route", params)

        elif isinstance(self.config.peer, User):
            if isinstance(stream.peer, ServiceProvider):
                ws_stream = await self.get_ws_stream(route)
                if ws_stream:
                    await ws_stream.route(body, source="tcpsocket")

    # ── KEL single-connect helpers ────────────────────────────────────────────

    @staticmethod
    def _auth_transcript(
        client_ecdh_pub: str,
        server_ecdh_pub: str,
        client_kel_tip_pkh: str,
        server_kel_tip_pkh: str,
        challenge: str,
        client_kem_pub: str = "",
        server_kem_ct: str = "",
        auth_scheme: str = "",
    ) -> str:
        """Deterministic mutual-auth preimage signed by both peers.

        Binds both ephemeral ECDH public keys, both branch tips, and a
        server-issued random challenge so signatures cannot be replayed
        across connections (even if ECDH material were reused).
        Field order is fixed; empty strings are allowed for missing tips.
        """
        client_kem_pub = client_kem_pub if isinstance(client_kem_pub, str) else ""
        server_kem_ct = server_kem_ct if isinstance(server_kem_ct, str) else ""
        fields = [
            client_ecdh_pub or "",
            server_ecdh_pub or "",
            client_kel_tip_pkh or "",
            server_kel_tip_pkh or "",
            challenge or "",
        ]
        if client_kem_pub and server_kem_ct:
            fields.extend([client_kem_pub, server_kem_ct])
        auth_scheme = auth_scheme if isinstance(auth_scheme, str) else ""
        if auth_scheme:
            fields.append(auth_scheme)
        return "|".join(fields)

    async def _verified_branch_pq_key(self, branch_inception_pkh):
        if not branch_inception_pkh:
            return None
        from yadacoin.core import pqcrypto as _pqc

        try:
            doc = await self.config.mongo.async_db.key_event_log.find_one(
                {
                    "branch_inception_public_key_hash": branch_inception_pkh,
                    "pq_commitment_verified": True,
                },
                {"pq_public_key": 1},
                sort=[("counter", 1)],
            )
        except Exception:
            return None
        raw = str((doc or {}).get("pq_public_key") or "").strip()
        try:
            value = bytes.fromhex(raw)
        except ValueError:
            return None
        return value if len(value) == _pqc.PQ_PUBLIC_KEY_SIZE else None

    async def _find_pq_branch_announcement(self, branch_inception_pkh):
        """Find a locally cached, identity-authorized branch PQ commitment.

        This intentionally avoids broad block/mempool scans on the handshake
        path.  First-contact announcements arrive in the peer's KEL chain;
        later reconnects use the verified commitment persisted on the branch
        root document.
        """
        if not branch_inception_pkh:
            return None
        from yadacoin.core.transaction import Transaction
        from yadacoin.core.keyeventlog import is_branch_announcement

        try:
            root_doc = await self.config.mongo.async_db.key_event_log.find_one(
                {"branch_inception_public_key_hash": branch_inception_pkh},
                {"announcement_txn": 1, "txn": 1},
                sort=[("counter", 1), ("timestamp", 1)],
            )
        except Exception:
            root_doc = None
        candidates = []
        if root_doc:
            candidates.append(root_doc.get("announcement_txn"))
        try:
            cursor = self.config.mongo.async_db.key_event_log.find(
                {
                    "main_kel_cache": True,
                    "txn.relationship.branch.prerotated_key_hash": branch_inception_pkh,
                },
                {"txn": 1},
            ).limit(5)
            async for doc in cursor:
                candidates.append(doc.get("txn"))
        except Exception:
            pass
        for raw in candidates:
            if not raw:
                continue
            try:
                txn = Transaction.from_dict(raw)
            except Exception:
                continue
            if not is_branch_announcement(txn):
                continue
            rel = getattr(txn, "relationship", None)
            if getattr(rel, "prerotated_key_hash", "") == branch_inception_pkh:
                if getattr(rel, "pq_public_key", ""):
                    return txn
        return None

    async def _peer_identity_doc(self, stream):
        from yadacoin.core.identityannouncement import IdentityAnnouncement

        identity_doc = None
        ia_id = getattr(stream.peer, "identity_announcement", None)
        if ia_id:
            identity_doc = await IdentityAnnouncement.get_by_transaction_id(ia_id)
            if identity_doc is None:
                # Do not fall back to a same-name announcement; that would let a
                # peer substitute a freshly created commitment for the pinned one.
                return {"missing": True, "identity": {}}
            return identity_doc
        username = getattr(stream.peer.identity, "username", "") or ""
        return await IdentityAnnouncement.get_by_username(
            username, include_mempool=True
        )

    async def _peer_pq_commitment(self, stream, identity_doc):
        """Return (commitment, conflict) for a peer identity.

        A commitment may be carried by the identity announcement itself or by
        a prior on-chain KEL transaction containing top-level pq_public_key.
        Mempool transactions are deliberately excluded: only confirmed blocks
        are used as the pre-activation root of trust.
        """
        cached = getattr(stream, "_pq_commitment_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2:
            return cached

        from yadacoin.core import pqcrypto as _pqc
        from bitcoin.wallet import P2PKHBitcoinAddress

        def _pq_bytes(value):
            try:
                raw = bytes.fromhex(str(value or "").strip())
            except (TypeError, ValueError):
                return None
            return raw if len(raw) == _pqc.PQ_PUBLIC_KEY_SIZE else None

        identity = (identity_doc or {}).get("identity") or {}
        public_key = (identity_doc or {}).get("public_key") or ""
        candidates = set()
        direct = _pq_bytes(identity.get("pq_public_key", ""))
        if direct:
            candidates.add(direct)

        try:
            pkh = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key)))
        except Exception:
            pkh = ""

        if pkh:
            try:
                cursor = (
                    self.config.mongo.async_db.blocks.find(
                        {
                            "transactions.inception_public_key_hash": pkh,
                            "transactions.pq_public_key": {"$ne": ""},
                        },
                        {"index": 1, "transactions": 1},
                    )
                    .sort("index", 1)
                    .limit(8)
                )
                async for block_doc in cursor:
                    for txn in block_doc.get("transactions") or []:
                        if txn.get("inception_public_key_hash") != pkh:
                            continue
                        found = _pq_bytes(txn.get("pq_public_key", ""))
                        if found:
                            candidates.add(found)
                        if len(candidates) > 1:
                            break
                    if len(candidates) > 1:
                        break
            except Exception:
                self.config.app_log.debug("pq: unable to query KEL PQ commitment")

        if len(candidates) > 1:
            result = (None, True)
        elif candidates:
            result = (next(iter(candidates)), False)
        else:
            result = (None, False)
        stream._pq_commitment_cache = result
        return result

    def _verify_announcement_signature(self, txn) -> bool:
        """Verify a KEL announcement as v7-secp or v8-ML-DSA only."""
        from yadacoin.core import pqcrypto as _pqc

        try:
            message = txn.hash.encode("utf-8")
            public = bytes.fromhex(txn.public_key)
        except (AttributeError, TypeError, ValueError):
            return False
        if getattr(txn, "version", None) == 8:
            return _pqc.mldsa_verify(txn.transaction_signature, message, public)
        return _pqc.verify_any(
            txn.transaction_signature, message, public, allow_hybrid=False
        )

    async def _handshake_pq_expected(
        self,
        stream,
        identity_doc,
        branch_inception_pkh,
        kel_chain,
        peer_username,
    ):
        # Return the committed ML-DSA key expected in a transcript, None for
        # a legacy peer, or False after disconnecting a non-compliant peer.
        from yadacoin.core import pqcrypto as _pqc
        from yadacoin.core.keyeventlog import is_branch_announcement as _is_branch_ann
        from yadacoin.core.transaction import Transaction

        def _pq_bytes(value):
            try:
                raw = bytes.fromhex(str(value or "").strip())
            except (TypeError, ValueError):
                return None
            return raw if len(raw) == _pqc.PQ_PUBLIC_KEY_SIZE else None

        if (identity_doc or {}).get("missing"):
            if _pqc.pq_policy() == "required":
                await self.remove_peer(
                    stream,
                    reason="handshake: pinned identity announcement is unavailable",
                )
                return False
            return None
        identity_pq, commitment_conflict = await self._peer_pq_commitment(
            stream, identity_doc
        )
        if commitment_conflict:
            await self.remove_peer(
                stream,
                reason="handshake: conflicting ML-DSA identity commitments",
            )
            return False

        announcement = None
        for raw in kel_chain or []:
            try:
                txn = (
                    raw if isinstance(raw, Transaction) else Transaction.from_dict(raw)
                )
            except Exception:
                continue
            if not _is_branch_ann(txn):
                continue
            rel = getattr(txn, "relationship", None)
            rel_pkh = getattr(rel, "prerotated_key_hash", "")
            if branch_inception_pkh and rel_pkh and rel_pkh != branch_inception_pkh:
                continue
            if getattr(rel, "pq_public_key", ""):
                announcement = txn
                break

        cached_branch_pq = await self._verified_branch_pq_key(branch_inception_pkh)
        if cached_branch_pq:
            return cached_branch_pq
        if announcement is None and branch_inception_pkh:
            announcement = await self._find_pq_branch_announcement(branch_inception_pkh)

        if announcement is not None:
            rel = getattr(announcement, "relationship", None)
            branch_pq = _pq_bytes(getattr(rel, "pq_public_key", ""))
            if not self._verify_announcement_signature(announcement):
                await self.remove_peer(
                    stream,
                    reason="handshake: branch PQ commitment failed signature check",
                )
                return False
            return branch_pq

        if identity_pq:
            return identity_pq
        if _pqc.pq_policy() == "required":
            await self.remove_peer(
                stream,
                reason="handshake: peer has no ML-DSA commitment",
            )
            return False
        return None

    async def _enforce_pq_commitments(
        self,
        stream,
        parsed_ratchet,
        identity_doc,
        branch_inception_pkh,
        peer_username,
    ):
        """Enforce ML-DSA commitments for an authenticated ratchet chain.

        A hybrid signature that carries an attacker-chosen ML-DSA key proves
        nothing about the sender.  The ML-DSA key must therefore be committed
        by the identity/branch announcement before it is accepted.  Returns
        True when authentication may continue, False after remove_peer().
        """
        from yadacoin.core import pqcrypto as _pqc
        from yadacoin.core.keyeventlog import is_branch_announcement as _is_branch_ann

        try:
            _pq_live = (
                int(
                    getattr(getattr(self.config.LatestBlock, "block", None), "index", 0)
                    or 0
                )
                >= CHAIN.PQ_COMMITMENT_FORK
            )
        except Exception:
            _pq_live = False
        if not _pq_live:
            stream._pq_expected_branch_key = ""
            stream._pq_identity_key = ""
            return True

        def _pq_bytes(value):
            try:
                raw = bytes.fromhex(str(value or "").strip())
            except (TypeError, ValueError):
                return None
            return raw if len(raw) == _pqc.PQ_PUBLIC_KEY_SIZE else None

        if (identity_doc or {}).get("missing"):
            if _pqc.pq_policy() == "required":
                await self.remove_peer(
                    stream,
                    reason="handshake: pinned identity announcement is unavailable",
                )
                return False
            return None
        identity_pq, commitment_conflict = await self._peer_pq_commitment(
            stream, identity_doc
        )
        if commitment_conflict:
            await self.remove_peer(
                stream,
                reason="ratchet: conflicting ML-DSA identity commitments",
            )
            return False

        branch_pq_hex = ""
        branch_announcement = None
        branch_commitment_verified = False
        for txn in parsed_ratchet:
            if not _is_branch_ann(txn):
                continue
            rel = getattr(txn, "relationship", None)
            rel_pq = str(getattr(rel, "pq_public_key", "") or "").lower()
            if rel_pq:
                branch_pq_hex = rel_pq
                branch_announcement = txn
                break

        if not branch_pq_hex and branch_inception_pkh:
            cached_branch_pq = await self._verified_branch_pq_key(branch_inception_pkh)
            if cached_branch_pq:
                branch_pq_hex = cached_branch_pq.hex()
                branch_commitment_verified = True
        if not branch_pq_hex and branch_inception_pkh:
            try:
                root_doc = await self.config.mongo.async_db.key_event_log.find_one(
                    {"branch_inception_public_key_hash": branch_inception_pkh},
                    {
                        "pq_public_key": 1,
                        "pq_commitment_verified": 1,
                        "txn": 1,
                        "announcement_txn": 1,
                    },
                    sort=[("counter", 1), ("timestamp", 1)],
                )
            except Exception:
                root_doc = None
            if root_doc and root_doc.get("pq_commitment_verified"):
                branch_pq_hex = str(root_doc.get("pq_public_key") or "").lower()
                branch_commitment_verified = bool(branch_pq_hex)
            elif root_doc:
                if root_doc.get("announcement_txn"):
                    try:
                        from yadacoin.core.transaction import Transaction as _AnnTxn

                        candidate = _AnnTxn.from_dict(root_doc["announcement_txn"])
                        rel = getattr(candidate, "relationship", None)
                        rel_pq = str(getattr(rel, "pq_public_key", "") or "").lower()
                        if rel_pq:
                            branch_announcement = candidate
                            branch_pq_hex = rel_pq
                    except Exception:
                        branch_announcement = None
            if not branch_pq_hex:
                candidate = await self._find_pq_branch_announcement(
                    branch_inception_pkh
                )
                if candidate is not None:
                    rel = getattr(candidate, "relationship", None)
                    branch_pq_hex = str(getattr(rel, "pq_public_key", "") or "").lower()
                    branch_announcement = candidate

        branch_pq = _pq_bytes(branch_pq_hex)
        if (
            branch_pq
            and identity_pq
            and branch_announcement is None
            and not branch_commitment_verified
        ):
            await self.remove_peer(
                stream,
                reason="ratchet: missing identity-authorized branch ML-DSA commitment",
            )
            return False
        policy = _pqc.pq_policy()

        if branch_pq and not identity_pq:
            await self.remove_peer(
                stream,
                reason=(
                    "ratchet: branch ML-DSA commitment is not anchored by "
                    "the identity announcement"
                ),
            )
            return False

        if policy == "required" and not identity_pq:
            await self.remove_peer(
                stream,
                reason="ratchet: peer identity announcement has no ML-DSA commitment",
            )
            return False

        if not identity_pq and not branch_pq:
            if parsed_ratchet and policy != "off":
                hybrid_count = sum(
                    1
                    for txn in parsed_ratchet
                    if _pqc.is_hybrid_signature(txn.transaction_signature)
                )
                if hybrid_count:
                    self.config.app_log.info(
                        "ratchet: peer %s sent %d/%d hybrid signatures without an "
                        "ML-DSA commitment; accepting for transition only",
                        peer_username,
                        hybrid_count,
                        len(parsed_ratchet),
                    )
            return True

        # When a branch key exists, the announcement is a main-identity
        # transaction that authorizes that branch key.  Verify that linkage
        # before trusting the branch key for the off-chain chain.
        if branch_pq and identity_pq and branch_announcement is not None:
            if not self._verify_announcement_signature(branch_announcement):
                await self.remove_peer(
                    stream,
                    reason="ratchet: branch announcement signature invalid",
                )
                return False
            branch_commitment_verified = True
        if branch_pq and not branch_commitment_verified:
            await self.remove_peer(
                stream,
                reason="ratchet: missing identity-authorized branch ML-DSA commitment",
            )
            return False

        stream._pq_expected_branch_key = branch_pq.hex() if branch_pq else ""
        stream._pq_identity_key = identity_pq.hex() if identity_pq else ""

        for txn in parsed_ratchet:
            is_announcement = _is_branch_ann(txn)
            expected = identity_pq if is_announcement else (branch_pq or identity_pq)
            if expected is None:
                await self.remove_peer(
                    stream,
                    reason="ratchet: no ML-DSA commitment for chain entry",
                )
                return False
            if not self._verify_announcement_signature(txn):
                await self.remove_peer(
                    stream,
                    reason="ratchet: ML-DSA commitment/signature mismatch",
                )
                return False
        return True

    async def _process_ratchet_auth(
        self,
        stream,
        ratchet_chain,
        ratchet_public_key,
        latest_ratchet_pkh="",
        confirming_public_key="",
        _retried=False,
    ):
        """Verify, store, and anchor-check a peer's ratchet_chain.

        Returns (peer_k0, has_kel, anchor_source, anchor_counter) on success.
        Calls remove_peer and returns None on failure.

        If the peer's inception can't be found locally on the first pass,
        actively asks the peer (over this same stream) to resend its
        complete KEL from scratch and retries once — see
        _request_peer_kel_resync — before giving up.  This covers the case
        where the inception simply hasn't propagated to us yet (a startup
        race, or it's already on-chain in a block we haven't synced).
        """
        from bitcoin.wallet import P2PKHBitcoinAddress

        from yadacoin.core.identityannouncement import IdentityAnnouncement as _IApeer
        from yadacoin.core.keyeventlog import KeyEvent as _KE
        from yadacoin.core.transaction import Transaction as _Txn

        peer_username = getattr(stream.peer.identity, "username", stream.peer.host)

        check_max_inputs = (
            self.config.LatestBlock.block.index > CHAIN.CHECK_MAX_INPUTS_FORK
        )
        check_masternode_fee = (
            self.config.LatestBlock.block.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK
        )
        check_kel = self.config.LatestBlock.block.index >= CHAIN.CHECK_KEL_FORK
        check_dynamic_nodes = (
            self.config.LatestBlock.block.index >= CHAIN.DYNAMIC_NODES_FORK
        )

        check_branch_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK
        )
        check_credential_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK
        )
        check_multi_rotation = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK
        )
        parsed_ratchet = []
        for txn_dict in ratchet_chain:
            try:
                parsed_ratchet.append(_Txn.from_dict(txn_dict))
            except Exception as exc:
                await self.remove_peer(stream, reason=f"ratchet: malformed txn — {exc}")
                return None

        _identity_doc = await _IApeer.get_by_username(
            getattr(stream.peer.identity, "username", "") or "", include_mempool=True
        )
        _peer_k0 = (_identity_doc or {}).get("public_key") or (
            parsed_ratchet[0].public_key if parsed_ratchet else None
        )

        # Anchor to the on-chain identity announcement if this peer is
        # configured with one.  This overrides any username-based lookup so the
        # KEL is verified against the authoritative inception transaction.
        _ia_id = getattr(stream.peer, "identity_announcement", None)
        if _ia_id:
            _anchor_doc = await _IApeer.get_by_transaction_id(_ia_id)
            if not _anchor_doc:
                # We don't have the peer's identity-announcement transaction
                # locally.  Instead of disconnecting, actively ask the peer
                # to send it to us over this same stream.  The request is
                # non-blocking — we return None here to unblock the read
                # loop, and the response handler will ingest the txn and
                # re-run the handshake via a callback.
                if not _retried:
                    self.config.app_log.warning(
                        "ratchet: identity_announcement %s not found locally "
                        "— requesting it from peer %s",
                        _ia_id,
                        peer_username,
                    )

                    async def _ia_reauth(_txn, _stream=stream):
                        await self._process_ratchet_auth(
                            _stream,
                            ratchet_chain,
                            ratchet_public_key,
                            latest_ratchet_pkh,
                            confirming_public_key=confirming_public_key,
                            _retried=True,
                        )

                    await self._request_peer_identity_announcement(
                        stream, _ia_id, reauth_cb=_ia_reauth
                    )
                    return None
                await self.remove_peer(
                    stream, reason="ratchet: identity_announcement txn not found"
                )
                return None
            _identity_doc = _anchor_doc
            _anchor_pub = _anchor_doc.get("public_key")
            if not _anchor_pub:
                await self.remove_peer(
                    stream, reason="ratchet: identity_announcement missing public_key"
                )
                return None
            _peer_k0 = _anchor_pub

        for i, txn in enumerate(parsed_ratchet):
            try:
                await txn.verify(
                    check_max_inputs=check_max_inputs,
                    check_masternode_fee=check_masternode_fee,
                    check_kel=False,
                    check_dynamic_nodes=check_dynamic_nodes,
                    check_branch_announcement=check_branch_announcement,
                    check_credential_announcement=check_credential_announcement,
                    check_multi_rotation=check_multi_rotation,
                    mempool=True,
                    batch_txns=parsed_ratchet,
                )
            except (
                MissingInputTransactionException,
                KELExceptionPredecessorNotYetInMempool,
                KELExceptionPreviousKeyHashReferenceMissing,
                KELLogUnbuildableException,
            ) as exc:
                # Off-chain ratchet / peer KEL may spend outs we have not
                # synced yet.  Signature + batch structure still matter;
                # full UTXO resolution is not required to authorize the tip.
                self.config.app_log.debug(
                    "ratchet: txn [%d] verify deferred (missing chain " "context): %s",
                    i,
                    exc,
                )
            except Exception as exc:
                await self.remove_peer(
                    stream, reason=f"ratchet: invalid txn [{i}] — {exc}"
                )
                return None

        # Peer branch keyspace: branch_inception_public_key_hash = addr(Kp0).
        # Resolve from the incoming chain / known tip of *this* peer branch only.
        # Never take branch_inception from a bare public_key_hash lookup of
        # ``latest_ratchet_pkh`` alone — that field is often the *local* side's
        # tip hint and would merge foreign branches (signing key "not authorized").
        from yadacoin.core.keyeventlog import is_branch_announcement as _is_branch_ann

        _branch_inception_pkh = None
        if parsed_ratchet:
            for t in parsed_ratchet:
                _is_bridge = _is_branch_ann(t) or (
                    getattr(t, "relationship", "") == "peer-kel-branch"
                )
                if _is_bridge or not t.prev_public_key_hash:
                    _branch_inception_pkh = t.public_key_hash
                    break
            if not _branch_inception_pkh:
                first = parsed_ratchet[0]
                # Delta-only: recover branch via parent or self already on disk.
                for _pkh in (
                    first.prev_public_key_hash,
                    first.public_key_hash,
                ):
                    if not _pkh:
                        continue
                    _hit = await self.config.mongo.async_db.key_event_log.find_one(
                        {
                            "public_key_hash": _pkh,
                            "branch_inception_public_key_hash": {
                                "$exists": True,
                                "$ne": "",
                            },
                        }
                    )
                    if _hit and _hit.get("branch_inception_public_key_hash"):
                        _branch_inception_pkh = _hit["branch_inception_public_key_hash"]
                        break
                if not _branch_inception_pkh:
                    _branch_inception_pkh = first.public_key_hash
        if not _branch_inception_pkh and latest_ratchet_pkh:
            # Tip hint only when it already sits on a stored peer branch.
            _existing_by_tip = await self.config.mongo.async_db.key_event_log.find_one(
                {
                    "public_key_hash": latest_ratchet_pkh,
                    "branch_inception_public_key_hash": {"$exists": True, "$ne": ""},
                }
            )
            if _existing_by_tip:
                _branch_inception_pkh = _existing_by_tip.get(
                    "branch_inception_public_key_hash"
                )

        # Empty ratchet_chain (tip-only reconnect): recover branch from the
        # signing key already on disk, or from branch_inception_pkh stashed
        # on the stream by request_sig / sig_response.
        if not _branch_inception_pkh:
            _hint_branch = getattr(stream, "_peer_branch_inception_pkh", "") or ""
            if _hint_branch:
                _branch_inception_pkh = _hint_branch
        if not _branch_inception_pkh and ratchet_public_key:
            from bitcoin.wallet import P2PKHBitcoinAddress as _P2PKH_early

            try:
                _sign_pkh_early = str(
                    _P2PKH_early.from_pubkey(bytes.fromhex(ratchet_public_key))
                )
            except Exception:
                _sign_pkh_early = ""
            if _sign_pkh_early:
                _by_sign = await self.config.mongo.async_db.key_event_log.find_one(
                    {
                        "public_key_hash": _sign_pkh_early,
                        "branch_inception_public_key_hash": {
                            "$exists": True,
                            "$ne": "",
                        },
                    },
                    sort=[("counter", -1)],
                )
                if _by_sign:
                    _branch_inception_pkh = _by_sign.get(
                        "branch_inception_public_key_hash"
                    )

        if not await self._enforce_pq_commitments(
            stream,
            parsed_ratchet,
            _identity_doc,
            _branch_inception_pkh,
            peer_username,
        ):
            return None

        # Next counter only for brand-new ids — never renumber existing entries.
        _existing_tip = None
        if _branch_inception_pkh:
            _existing_tip = await self.config.mongo.async_db.key_event_log.find_one(
                {"branch_inception_public_key_hash": _branch_inception_pkh},
                sort=[("counter", -1)],
            )
        if _existing_tip:
            _next_counter = int(_existing_tip.get("counter") or 0) + 1
        else:
            _next_counter = 0 if parsed_ratchet else 1

        # Peer's main-chain inception pkh when we know their identity K0
        _peer_main_inception_pkh = ""
        if _peer_k0:
            try:
                from bitcoin.wallet import P2PKHBitcoinAddress as _P2PKH2

                _peer_main_inception_pkh = str(
                    _P2PKH2.from_pubkey(bytes.fromhex(_peer_k0))
                )
            except Exception:
                _peer_main_inception_pkh = ""

        for txn in parsed_ratchet:
            # BranchAnnouncement (or legacy peer-kel-branch string) marks the
            # off-chain branch root / bridge; keep it in key_event_log rather
            # than treating empty-prev inceptions as mempool main-KEL only.
            _is_bridge = _is_branch_ann(txn) or (
                getattr(txn, "relationship", "") == "peer-kel-branch"
            )
            if not txn.prev_public_key_hash and not _is_bridge:
                await self._store_mempool_txn(txn)
            else:
                if not _branch_inception_pkh:
                    _branch_inception_pkh = txn.public_key_hash
                _sig = txn.transaction_signature
                _prior = None
                if _sig:
                    _prior = await self.config.mongo.async_db.key_event_log.find_one(
                        {
                            "branch_inception_public_key_hash": _branch_inception_pkh,
                            "id": _sig,
                        }
                    )
                if _prior is not None:
                    # Already stored — refresh payload, keep durable counter.
                    await self.config.mongo.async_db.key_event_log.replace_one(
                        {
                            "branch_inception_public_key_hash": _branch_inception_pkh,
                            "id": _sig,
                        },
                        {
                            "counter": _prior.get("counter", 0),
                            "id": _sig,
                            "branch_inception_public_key_hash": _branch_inception_pkh,
                            "inception_public_key_hash": _peer_main_inception_pkh
                            or _prior.get("inception_public_key_hash")
                            or "",
                            "public_key": txn.public_key,
                            "public_key_hash": txn.public_key_hash,
                            "prerotated_key_hash": txn.prerotated_key_hash,
                            "txn": txn.to_dict(),
                            "pq_public_key": getattr(
                                stream, "_pq_expected_branch_key", ""
                            ),
                            "pq_commitment_verified": bool(
                                getattr(stream, "_pq_expected_branch_key", "")
                            ),
                            "timestamp": time.time(),
                        },
                        upsert=True,
                    )
                    continue
                await self.config.mongo.async_db.key_event_log.replace_one(
                    {
                        "branch_inception_public_key_hash": _branch_inception_pkh,
                        "id": _sig,
                    },
                    {
                        "counter": _next_counter,
                        "id": _sig,
                        "branch_inception_public_key_hash": _branch_inception_pkh,
                        "inception_public_key_hash": _peer_main_inception_pkh,
                        "public_key": txn.public_key,
                        "public_key_hash": txn.public_key_hash,
                        "prerotated_key_hash": txn.prerotated_key_hash,
                        "txn": txn.to_dict(),
                        "pq_public_key": getattr(stream, "_pq_expected_branch_key", ""),
                        "pq_commitment_verified": bool(
                            getattr(stream, "_pq_expected_branch_key", "")
                        ),
                        "timestamp": time.time(),
                    },
                    upsert=True,
                )
                _next_counter += 1

        # Tip for auth: prefer entry matching signing (+ confirming) key;
        # else last incoming chain entry; else max-counter on the branch.
        _anchor_key_event = None
        _anchor_counter = 0
        try:
            _signing_pkh_probe = str(
                P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(ratchet_public_key))
            )
        except Exception:
            _signing_pkh_probe = ""
        _conf_pkh_probe = ""
        if confirming_public_key:
            try:
                _conf_pkh_probe = str(
                    P2PKHBitcoinAddress.from_pubkey(
                        bytes.fromhex(confirming_public_key)
                    )
                )
            except Exception:
                _conf_pkh_probe = ""

        if _branch_inception_pkh and _signing_pkh_probe:
            _q = {
                "branch_inception_public_key_hash": _branch_inception_pkh,
                "public_key_hash": _signing_pkh_probe,
            }
            if _conf_pkh_probe:
                _q["prerotated_key_hash"] = _conf_pkh_probe
            _doc = await self.config.mongo.async_db.key_event_log.find_one(
                _q, {"_id": 0}, sort=[("counter", -1)]
            )
            if _doc is None and _conf_pkh_probe:
                _doc = await self.config.mongo.async_db.key_event_log.find_one(
                    {
                        "branch_inception_public_key_hash": _branch_inception_pkh,
                        "public_key_hash": _signing_pkh_probe,
                    },
                    {"_id": 0},
                    sort=[("counter", -1)],
                )
            if _doc and _doc.get("txn"):
                _anchor_key_event = _KE(_Txn.from_dict(_doc["txn"]))
                _anchor_counter = _doc.get("counter", 0)

        if _anchor_key_event is None and parsed_ratchet:
            _match = None
            if _signing_pkh_probe:
                for t in reversed(parsed_ratchet):
                    if t.public_key_hash == _signing_pkh_probe:
                        if (
                            not _conf_pkh_probe
                            or (t.prerotated_key_hash or "") == _conf_pkh_probe
                        ):
                            _match = t
                            break
            _anchor_key_event = _KE(_match or parsed_ratchet[-1])

        if _anchor_key_event is None and _branch_inception_pkh:
            _doc = await self.config.mongo.async_db.key_event_log.find_one(
                {"branch_inception_public_key_hash": _branch_inception_pkh},
                {"_id": 0},
                sort=[("counter", -1)],
            )
            if _doc and _doc.get("txn"):
                _anchor_key_event = _KE(_Txn.from_dict(_doc["txn"]))
                _anchor_counter = _doc.get("counter", 0)

        # Tip-only reconnect: no chain and no branch yet — still authorize if
        # a stored tip matches sign (+ optional confirming prerotated).
        if _anchor_key_event is None and _signing_pkh_probe and not parsed_ratchet:
            _q_tip = {"public_key_hash": _signing_pkh_probe}
            if _conf_pkh_probe:
                _q_tip["prerotated_key_hash"] = _conf_pkh_probe
            _doc = await self.config.mongo.async_db.key_event_log.find_one(
                {
                    **_q_tip,
                    "branch_inception_public_key_hash": {"$exists": True, "$ne": ""},
                },
                {"_id": 0},
                sort=[("counter", -1)],
            )
            if _doc is None and _conf_pkh_probe:
                _doc = await self.config.mongo.async_db.key_event_log.find_one(
                    {
                        "public_key_hash": _signing_pkh_probe,
                        "branch_inception_public_key_hash": {
                            "$exists": True,
                            "$ne": "",
                        },
                    },
                    {"_id": 0},
                    sort=[("counter", -1)],
                )
            if _doc and _doc.get("txn"):
                _anchor_key_event = _KE(_Txn.from_dict(_doc["txn"]))
                _anchor_counter = _doc.get("counter", 0)
                if not _branch_inception_pkh:
                    _branch_inception_pkh = _doc.get("branch_inception_public_key_hash")

        _has_kel = bool(_anchor_key_event)
        if not _has_kel and _peer_k0:
            _has_kel = bool(
                await self.config.mongo.async_db.miner_transactions.find_one(
                    {
                        "public_key": _peer_k0,
                        "$or": [
                            {"rotations.0.prev_public_key_hash": ""},
                            {"prev_public_key_hash": ""},
                        ],
                    }
                )
                or await self.config.mongo.async_db.blocks.find_one(
                    {
                        "transactions": {
                            "$elemMatch": {
                                "public_key": _peer_k0,
                                "$or": [
                                    {"rotations.0.prev_public_key_hash": ""},
                                    {"prev_public_key_hash": ""},
                                ],
                            }
                        }
                    }
                )
            )

        if not _has_kel and _peer_k0:
            # Main-KEL cache may hold inception before block sync / mempool.
            _has_kel = bool(
                await self.config.mongo.async_db.key_event_log.find_one(
                    {
                        "main_kel_cache": True,
                        "public_key": _peer_k0,
                        "prev_public_key_hash": "",
                    }
                )
                or await self.config.mongo.async_db.key_event_log.find_one(
                    {
                        "main_kel_cache": True,
                        "txn.public_key": _peer_k0,
                        "txn.prev_public_key_hash": "",
                    }
                )
            )

        if not _has_kel:
            if not _retried and _peer_k0:
                self.config.app_log.warning(
                    "ratchet: no local KEL inception for %s — requesting a "
                    "compact KEL resync before giving up  (peer=%s)",
                    _peer_k0,
                    peer_username,
                )

                async def _kel_reauth(_kel_chain, _stream=stream):
                    if _kel_chain:
                        await self._process_ratchet_auth(
                            _stream,
                            _kel_chain,
                            ratchet_public_key,
                            latest_ratchet_pkh,
                            confirming_public_key=confirming_public_key,
                            _retried=True,
                        )

                await self._request_peer_kel_resync(stream, reauth_cb=_kel_reauth)
                return None
            await self.remove_peer(
                stream,
                reason="ratchet: no KEL inception found — peer must send inception in connect",
            )
            return None

        # Username check
        getattr(stream.peer.identity, "username", "")
        if _identity_doc:
            _ia_pub = (_identity_doc or {}).get("public_key", "")
            if _ia_pub and _peer_k0 and _ia_pub != _peer_k0:
                await self.remove_peer(stream, reason="ratchet: username/K0 mismatch")
                return None

        # Signing key authorization against the peer-branch tip.
        #
        # Protocol after advance_peer_auth_ratchet (sign-once per handshake):
        #   tip.public_key_hash     = addr(signing key for this step)
        #   tip.prerotated_key_hash = addr(next / confirming)
        # Handshake signs with ratchet_public_key == tip.public_key_hash.
        # Confirming must match tip.prerotated when the tip commits a next hop.
        signing_address = _signing_pkh_probe or str(
            P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(ratchet_public_key))
        )
        tip_txn = getattr(_anchor_key_event, "txn", None) if _anchor_key_event else None
        tip_pkh = getattr(tip_txn, "public_key_hash", "") or ""
        tip_pre = getattr(tip_txn, "prerotated_key_hash", "") or ""
        authenticated = bool(
            tip_txn is not None and signing_address and signing_address == tip_pkh
        )
        conf_address = _conf_pkh_probe
        if authenticated and confirming_public_key:
            if not conf_address:
                try:
                    conf_address = str(
                        P2PKHBitcoinAddress.from_pubkey(
                            bytes.fromhex(confirming_public_key)
                        )
                    )
                except Exception:
                    conf_address = ""
            # Only enforce confirming match when the tip commits a next hop.
            if tip_pre and (not conf_address or conf_address != tip_pre):
                authenticated = False
        if not authenticated:
            await self.remove_peer(
                stream,
                reason=(
                    "ratchet: signing key not authorized by KEL "
                    f"(sign={signing_address} tip={tip_pkh} "
                    f"conf={conf_address or '-'} tip_pre={tip_pre or '-'} "
                    f"branch={_branch_inception_pkh or '-'} "
                    f"chain_n={len(parsed_ratchet)})"
                ),
            )
            return None

        _anchor_source = "ratchet" if _anchor_key_event else "inception"
        self.config.app_log.info(
            "  [OK]   KEL verified via %s anchor  (tip=%d, peer=%s)",
            _anchor_source,
            _anchor_counter,
            peer_username,
        )
        return (_peer_k0, _has_kel, _anchor_source, _anchor_counter)

    async def _handle_kel_connect(self, stream, params):
        """Server-side: process KEL connect (phase 1 of 2).

        Receives client ECDH pub + ratchet data, stores ratchet chain, sends
        'connected' plaintext (server ECDH pub only), activates session cipher,
        then sends encrypted 'request_sig' asking client to cross-sign.
        """
        peer_host = stream.peer.host
        peer_username = getattr(stream.peer.identity, "username", peer_host)

        self.config.app_log.info(
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "  KEL Auth (ECDH exchange)  <  %s (%s)\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            peer_username,
            peer_host,
        )

        peer_ecdh_pub = params.get("ecdh_public_key", "")
        peer_kem_pub = params.get("kem_public_key", "")
        ratchet_chain = params.get("ratchet_chain") or []
        latest_ratchet_pkh = params.get("latest_ratchet_pkh", "")

        if not peer_ecdh_pub:
            return await self.remove_peer(
                stream, reason="connect: missing ecdh_public_key"
            )
        _kem_required = CHAIN.ml_kem_fork_active(
            getattr(getattr(self.config.LatestBlock, "block", None), "index", 0) or 0
        )
        if _kem_required and not peer_kem_pub:
            return await self.remove_peer(
                stream, reason="connect: ML-KEM required at this height"
            )
        _kem_shared = None
        _server_kem_ct = ""
        if peer_kem_pub:
            if not SessionCipher.kem_available():
                return await self.remove_peer(
                    stream, reason="connect: ML-KEM unavailable on this node"
                )
            try:
                _server_kem_ct, _kem_shared = SessionCipher.encapsulate(peer_kem_pub)
            except Exception as exc:
                return await self.remove_peer(
                    stream, reason=f"connect: invalid ML-KEM public key — {exc}"
                )
        stream._client_kem_pub = peer_kem_pub
        stream._server_kem_ct = _server_kem_ct

        # Store ratchet chain into key_event_log (no signature verification yet —
        # we haven't exchanged nonces, so there's nothing meaningful to sign yet).
        # We'll fully authenticate in sig_response.
        parsed_ratchet = []
        from yadacoin.core.identityannouncement import IdentityAnnouncement as _IApeer
        from yadacoin.core.transaction import Transaction as _Txn

        for txn_dict in ratchet_chain:
            try:
                parsed_ratchet.append(_Txn.from_dict(txn_dict))
            except Exception as exc:
                return await self.remove_peer(
                    stream, reason=f"connect: malformed ratchet txn — {exc}"
                )

        _peer_ia = await _IApeer.get_by_username(
            getattr(stream.peer.identity, "username", "") or "", include_mempool=True
        )
        _peer_k0 = (_peer_ia or {}).get("public_key") or (
            parsed_ratchet[0].public_key if parsed_ratchet else None
        )

        # Anchor to the on-chain identity announcement if this peer is
        # configured with one; walk the KEL from the anchor to its most current
        # entry and use that as the KEL anchor for tip discovery below.
        _ia_id = getattr(stream.peer, "identity_announcement", None)
        if _ia_id:
            _anchor_doc = await _IApeer.get_by_transaction_id(_ia_id)
            if _anchor_doc:
                _anchor_pub = _anchor_doc.get("public_key")
                if _anchor_pub:
                    _peer_k0 = _anchor_pub

        # Client tip from the chain they just sent (hash order), not max counter
        # — corrupted counters previously selected a stale foreign tip.
        # Reconnects send empty ratchet_chain + my_tip_pkh instead of a dump.
        _client_kel_tip_pkh = ""
        if parsed_ratchet:
            _client_kel_tip_pkh = parsed_ratchet[-1].public_key_hash or ""
        if not _client_kel_tip_pkh:
            _client_kel_tip_pkh = params.get("my_tip_pkh") or ""

        # Generate server ECDH keypair
        _ecdh_priv, _ecdh_pub = SessionCipher.generate_keypair()

        # Derive session cipher — hold it, activate AFTER sending 'connected'
        _session_cipher = (
            SessionCipher.derive(_ecdh_priv, peer_ecdh_pub, "", kem_shared=_kem_shared)
            if peer_ecdh_pub
            else None
        )

        # Send 'connected' PLAINTEXT (client needs server_ecdh_pub to derive cipher)
        await self.write_params(
            stream,
            "connected",
            {
                "peer": self.config.peer.to_dict(),
                "ecdh_public_key": _ecdh_pub,
                "kem_ciphertext": _server_kem_ct,
                "kem_algorithm": (
                    SessionCipher.KEM_ALGORITHM if _server_kem_ct else ""
                ),
                "identity_announcement": self.config.inception.to_dict(),
            },
        )

        # Activate session cipher — all subsequent messages are encrypted
        if _session_cipher:
            stream.session_cipher = _session_cipher
            self.config.app_log.info(
                "  [OK]   P2P session cipher: %s",
                "X25519+ML-KEM-768" if _kem_shared is not None else "X25519",
            )

        # Build server's auth material for the encrypted request_sig.
        # Advances *this peer's own branch* of our off-chain ratchet — not
        # the global chain — so nothing generated for other peers is ever
        # exposed here, and nothing generated here leaks to other peers.
        # Prefer identity_announcement (KEL-anchored peers); fall back to the
        # inline username_signature for legacy peers without an IA id.
        _peer_branch_key = stream.peer.identity_announcement or (
            stream.peer.identity.username_signature
            if stream.peer.identity is not None
            else ""
        )
        # Sign-once: mint one new peer-branch step per handshake.  Do not reuse
        # a tip key across sessions.  Growth is bounded by prune epochs + deltas.
        try:
            (
                _auth_priv,
                _auth_pub,
                _conf_priv,
                _conf_pub,
                tpkh,
                _is_new_branch,
                _server_pq_pair,
            ) = await self._advance_peer_ratchet(_peer_branch_key)
        except NodeKeyRotationManager.PeerBranchAdvanceRateLimited as exc:
            return await self.remove_peer(
                stream, reason=f"connect: peer-branch rate/size limit — {exc}"
            )

        # Mutual-auth transcript: both ECDH pubs + both branch tips + challenge.
        # Server tip is addr(signing key) — never max(counter).
        from bitcoin.wallet import P2PKHBitcoinAddress as _P2PKH_tip

        _branch_inception_pkh = (
            await self.config.kel_manager.peer_branch_inception_public_key_hash(
                _peer_branch_key
            )
        )
        _server_kel_tip_pkh = (
            str(_P2PKH_tip.from_pubkey(bytes.fromhex(_auth_pub))) if _auth_pub else ""
        )

        _auth_challenge = secrets.token_hex(16)
        _pq_only = self._pq_only_auth_active()
        _server_auth_scheme = self.PQ_AUTH_SCHEME if _pq_only else ""
        if _pq_only and not _server_pq_pair:
            return await self.remove_peer(
                stream, reason="request_sig: ML-DSA branch key unavailable"
            )
        stream._server_auth_scheme = _server_auth_scheme
        stream._auth_pq_only = _pq_only
        _auth_transcript = self._auth_transcript(
            peer_ecdh_pub,
            _ecdh_pub,
            _client_kel_tip_pkh,
            _server_kel_tip_pkh,
            _auth_challenge,
            client_kem_pub=peer_kem_pub,
            server_kem_ct=_server_kem_ct,
            auth_scheme=_server_auth_scheme,
        )
        _server_signed = self._sign_auth(
            _auth_priv, _auth_transcript, _server_pq_pair, _pq_only
        )
        _server_conf_signed = (
            self._sign_auth(_conf_priv, _auth_transcript, _server_pq_pair, _pq_only)
            if _conf_priv
            else None
        )

        # Tip of the client's main KEL we already hold — client sends only delta.
        _client_main_kel_tip = await self._peer_main_kel_tip_pkh(stream=stream)
        # Tip of *our* main KEL the client reported on connect.
        _client_latest_kel_pkh = (
            getattr(stream, "_client_latest_kel_pkh", "")
            or params.get("latest_kel_pkh", "")
            or ""
        )
        _client_reported_branch = params.get("branch_inception_pkh") or ""

        # Client's latest_ratchet_pkh = tip of *our* branch they already hold.
        # Stale epoch / reroot → force BranchAnnouncement + bridge + full short delta.
        _hs = await self._peer_branch_handshake_payload(
            _peer_branch_key,
            is_new_branch=_is_new_branch,
            peer_after_pkh=latest_ratchet_pkh or "",
            tip_pkh=_server_kel_tip_pkh,
            peer_latest_kel_pkh=_client_latest_kel_pkh,
            peer_reported_branch_inception=_client_reported_branch,
        )
        _branch_inception_pkh = _hs["branch_inception_pkh"] or _branch_inception_pkh
        _srv_ratchet_chain = _hs["ratchet_chain"]

        # Store state needed by sig_response handler
        stream._peer_ecdh_pub = peer_ecdh_pub
        stream._peer_k0 = _peer_k0
        stream._server_ecdh_pub = _ecdh_pub
        stream._client_kel_tip_pkh_expected = _client_kel_tip_pkh
        stream._server_kel_tip_pkh = _server_kel_tip_pkh
        stream._auth_challenge = _auth_challenge
        stream._auth_transcript = _auth_transcript
        stream._connect_ratchet_chain = ratchet_chain
        stream._connect_latest_ratchet_pkh = latest_ratchet_pkh

        # Send encrypted 'request_sig'
        request_payload = {
            # Server proves its identity over the mutual transcript before
            # the client signs the same preimage back.
            "server_signed": _server_signed,
            "server_confirming_signed": _server_conf_signed,
            "ratchet_public_key": _auth_pub,
            "confirming_public_key": _conf_pub,
            "ratchet_chain": _srv_ratchet_chain,
            "server_kel_tip_pkh": _server_kel_tip_pkh,
            "server_ecdh_pub": _ecdh_pub,
            "client_kel_tip_pkh": _client_kel_tip_pkh,
            "auth_challenge": _auth_challenge,
            "server_auth_scheme": _server_auth_scheme,
            "server_pq_public_key": (
                _server_pq_pair[1].hex() if _server_pq_pair else ""
            ),
            # What we now have of client's off-chain branch (tip hint)
            "latest_ratchet_pkh": _client_kel_tip_pkh,
            # What we have of client's *main* KEL so they send only the delta
            "latest_kel_pkh": _client_main_kel_tip,
            "branch_inception_pkh": _branch_inception_pkh,
            "branch_generation": _hs["branch_generation"],
            "supersedes_branch_inception_pkh": _hs["supersedes_branch_inception_pkh"],
            # Peer must chunk-sync if handshake delta was truncated.
            "branch_sync_needed": _hs["branch_sync_needed"],
        }
        if _hs.get("kel_chain"):
            request_payload["kel_chain"] = _hs["kel_chain"]

        stream._peer_branch_inception_pkh = _branch_inception_pkh or ""
        await self.write_params(stream, "request_sig", request_payload)
        self.config.app_log.info(
            "  [>]   request_sig sent (encrypted)  (peer=%s, new_branch=%s, "
            "force_announce=%s, gen=%s)",
            peer_username,
            _is_new_branch,
            _hs.get("force_announce"),
            _hs.get("branch_generation"),
        )

    async def connected(self, body, stream):
        """Client-side handler: processes server's 'connected' (ECDH-only, phase 1 of 2).

        Derives session cipher from server's ECDH pub.  All subsequent messages
        are encrypted.  Waits for 'request_sig' to complete mutual auth.
        """
        stream.message_queue.pop("connect", None)
        self.ensure_protocol_version(body, stream)
        params = body.get("params", {})

        server_ecdh_pub = params.get("ecdh_public_key", "")
        if not server_ecdh_pub:
            return await self.remove_peer(
                stream, reason="connected: missing ecdh_public_key"
            )
        server_kem_ct = params.get("kem_ciphertext", "")
        _kem_required = CHAIN.ml_kem_fork_active(
            getattr(getattr(self.config.LatestBlock, "block", None), "index", 0) or 0
        )
        if _kem_required and not server_kem_ct:
            return await self.remove_peer(
                stream, reason="connected: ML-KEM required at this height"
            )
        _kem_shared = None
        if server_kem_ct:
            _kem_priv = getattr(stream, "_kem_priv", None)
            if _kem_priv is None:
                return await self.remove_peer(
                    stream, reason="connected: unexpected ML-KEM ciphertext"
                )
            try:
                _kem_shared = SessionCipher.decapsulate(_kem_priv, server_kem_ct)
            except Exception as exc:
                return await self.remove_peer(
                    stream, reason=f"connected: invalid ML-KEM ciphertext — {exc}"
                )
        stream._server_kem_ct = server_kem_ct

        # Derive session cipher — all subsequent traffic (including request_sig) will be encrypted
        _ecdh_priv = getattr(stream, "_ecdh_priv", None)
        if _ecdh_priv:
            stream.session_cipher = SessionCipher.derive(
                _ecdh_priv, server_ecdh_pub, "", kem_shared=_kem_shared
            )
            self.config.app_log.info(
                "  [>]   P2P session cipher: %s",
                "X25519+ML-KEM-768" if _kem_shared is not None else "X25519",
            )
        from yadacoin.core.identity import Identity

        # Store server's ECDH pub so request_sig handler can build the client nonce
        stream._server_ecdh_pub = server_ecdh_pub
        identity_announcement = params["identity_announcement"]
        await self.config.mongo.async_db.miner_transactions.replace_one(
            {"id": identity_announcement["id"]}, identity_announcement, upsert=True
        )
        identity = params["identity_announcement"]["relationship"]["identity"]
        # Keep stream._peer_key (set at TCP connect) as the outbound map key —
        # do not let a post-handshake identity refresh change rid-based lookup.
        stream.peer.identity = Identity(
            public_key=params["identity_announcement"]["public_key"],
            username=identity["username"],
            username_signature=identity["username_signature"],
        )
        if identity_announcement.get("id"):
            stream.peer.identity_announcement = identity_announcement["id"]
        peer_username = getattr(stream.peer.identity, "username") or stream.peer.host
        self.config.app_log.info(
            "  [>]   session cipher derived, awaiting encrypted request_sig  (%s)",
            peer_username,
        )

    async def request_sig(self, body, stream):
        """Client-side handler: receives encrypted auth challenge from server.

        Verifies the server signed the mutual transcript
        (client_ecdh | server_ecdh | client_tip | server_tip | challenge),
        then signs the same preimage with the client's ratchet key.
        """
        params = body.get("params", {})
        peer_host = stream.peer.host
        peer_username = getattr(stream.peer.identity, "username", peer_host)

        server_signed = params.get("server_signed", "")
        server_conf_signed = params.get("server_confirming_signed", "")
        ratchet_public_key = params.get("ratchet_public_key", "")
        confirming_public_key = params.get("confirming_public_key", "")
        ratchet_chain = params.get("ratchet_chain") or []
        server_kel_tip_pkh = params.get("server_kel_tip_pkh", "")
        latest_ratchet_pkh = params.get("latest_ratchet_pkh", "")
        server_ecdh_pub = params.get("server_ecdh_pub", "") or getattr(
            stream, "_server_ecdh_pub", ""
        )
        client_kel_tip_pkh = params.get("client_kel_tip_pkh", "")
        auth_challenge = params.get("auth_challenge", "")

        if not server_signed or not ratchet_public_key:
            return await self.remove_peer(
                stream, reason="request_sig: missing server auth fields"
            )
        if not auth_challenge or not server_ecdh_pub:
            return await self.remove_peer(
                stream, reason="request_sig: missing auth challenge or server ECDH"
            )

        # Rebuild and verify mutual transcript
        _client_ecdh_pub = getattr(stream, "_ecdh_pub_sent", "") or ""
        server_auth_scheme = params.get("server_auth_scheme", "")
        _pq_only = self._pq_only_auth_active()
        if _pq_only and server_auth_scheme != self.PQ_AUTH_SCHEME:
            return await self.remove_peer(
                stream, reason="request_sig: ML-DSA handshake required at fork"
            )
        stream._server_auth_scheme = server_auth_scheme
        _auth_transcript = self._auth_transcript(
            _client_ecdh_pub,
            server_ecdh_pub,
            client_kel_tip_pkh,
            server_kel_tip_pkh,
            auth_challenge,
            client_kem_pub=getattr(stream, "_kem_pub_sent", "") or "",
            server_kem_ct=getattr(stream, "_server_kem_ct", "") or "",
            auth_scheme=server_auth_scheme,
        )

        try:
            _pq_live = (
                int(
                    getattr(getattr(self.config.LatestBlock, "block", None), "index", 0)
                    or 0
                )
                >= CHAIN.PQ_COMMITMENT_FORK
            )
        except Exception:
            _pq_live = False
        _identity_doc = await self._peer_identity_doc(stream)
        if _pq_live or _pq_only:
            _expected_pq = await self._handshake_pq_expected(
                stream,
                _identity_doc,
                params.get("branch_inception_pkh") or "",
                params.get("kel_chain") or [],
                peer_username,
            )
            if _expected_pq is False:
                return
        else:
            _expected_pq = None
        if _pq_only and _expected_pq is None:
            _fallback = params.get("server_pq_public_key") or ""
            try:
                _raw = bytes.fromhex(_fallback)
            except (TypeError, ValueError):
                _raw = b""
            if len(_raw) == 1952:
                _expected_pq = _raw
                self.config.app_log.warning(
                    "request_sig: using uncommitted server ML-DSA handshake key"
                )
        _server_sig_ok = self._verify_auth(
            server_signed,
            _auth_transcript,
            bytes.fromhex(ratchet_public_key),
            _expected_pq,
            _pq_only,
        )
        if not _server_sig_ok:
            return await self.remove_peer(
                stream, reason="request_sig: server signature invalid"
            )
        self.config.app_log.info(
            "  [OK]   Server cross-signature verified  (%s, auth=%s)",
            peer_username,
            "ML-DSA-65" if _pq_only else "legacy/hybrid",
        )

        if server_conf_signed and confirming_public_key:
            _server_conf_ok = self._verify_auth(
                server_conf_signed,
                _auth_transcript,
                bytes.fromhex(confirming_public_key),
                _expected_pq,
                _pq_only,
            )
            if not _server_conf_ok:
                return await self.remove_peer(
                    stream, reason="request_sig: server confirming signature invalid"
                )
            self.config.app_log.info("  [OK]   Server confirming signature verified")

        # Accept server's pending KEL chain (incl. BranchAnnouncement on reroot)
        server_kel_chain = params.get("kel_chain") or []
        if server_kel_chain:
            try:
                await self._accept_peer_kel_chain(server_kel_chain)
            except Exception as exc:
                return await self.remove_peer(
                    stream, reason=f"request_sig: failed to accept server KEL — {exc}"
                )

        await self._note_remote_branch_epoch(
            stream,
            branch_inception_pkh=params.get("branch_inception_pkh") or "",
            branch_generation=params.get("branch_generation"),
            supersedes_branch_inception_pkh=params.get(
                "supersedes_branch_inception_pkh"
            )
            or "",
        )

        # Verify server's KEL authorization (same key that signed the transcript).
        # Use server_kel_tip_pkh — NOT latest_ratchet_pkh (that is our tip hint
        # back to the server for the response delta).
        result = await self._process_ratchet_auth(
            stream,
            ratchet_chain,
            ratchet_public_key,
            server_kel_tip_pkh,
            confirming_public_key=confirming_public_key,
        )
        if result is None:
            return  # remove_peer already called

        if params.get("branch_sync_needed"):
            stream._branch_sync_needed = True
            stream._peer_branch_inception_pkh = params.get("branch_inception_pkh") or ""
            # Stale after_pkh must not drive chunk sync on a new epoch.
            _sync_after = latest_ratchet_pkh or ""
            _srv_branch = params.get("branch_inception_pkh") or ""
            if _sync_after and _srv_branch:
                if not await self.config.kel_manager.peer_branch_contains_pkh(
                    _srv_branch, _sync_after
                ):
                    _sync_after = ""
            stream._local_branch_tip_for_sync = _sync_after

        # Sign-once: client advances its peer-branch ratchet for this handshake.
        _peer_branch_key = stream.peer.identity_announcement or (
            stream.peer.identity.username_signature
            if stream.peer.identity is not None
            else ""
        )
        try:
            (
                _auth_priv,
                _auth_pub,
                _conf_priv,
                _conf_pub,
                tpkh,
                _is_new_branch,
                _client_pq_pair,
            ) = await self._advance_peer_ratchet(_peer_branch_key)
        except NodeKeyRotationManager.PeerBranchAdvanceRateLimited as exc:
            return await self.remove_peer(
                stream, reason=f"request_sig: peer-branch rate/size limit — {exc}"
            )
        _client_pq_only = self._pq_only_auth_active()
        if _client_pq_only and not _client_pq_pair:
            return await self.remove_peer(
                stream, reason="request_sig: ML-DSA client key unavailable"
            )
        _client_signed = self._sign_auth(
            _auth_priv, _auth_transcript, _client_pq_pair, _client_pq_only
        )
        _client_conf_signed = (
            self._sign_auth(
                _conf_priv, _auth_transcript, _client_pq_pair, _client_pq_only
            )
            if _conf_priv
            else None
        )

        from bitcoin.wallet import P2PKHBitcoinAddress as _P2PKH_cli

        _client_sign_pkh = (
            str(_P2PKH_cli.from_pubkey(bytes.fromhex(_auth_pub))) if _auth_pub else ""
        )
        _server_latest_kel_pkh = params.get("latest_kel_pkh", "") or ""
        _hs = await self._peer_branch_handshake_payload(
            _peer_branch_key,
            is_new_branch=_is_new_branch,
            peer_after_pkh=latest_ratchet_pkh or "",
            tip_pkh=_client_sign_pkh,
            peer_latest_kel_pkh=_server_latest_kel_pkh,
            peer_reported_branch_inception=params.get("branch_inception_pkh") or "",
        )
        _branch_inception_pkh = _hs["branch_inception_pkh"]

        sig_response_payload = {
            "client_signed": _client_signed,
            "client_confirming_signed": _client_conf_signed,
            "ratchet_public_key": _auth_pub,
            "confirming_public_key": _conf_pub,
            "ratchet_chain": _hs["ratchet_chain"],
            # Tip of server's main KEL we hold — server can delta next time
            "latest_kel_pkh": await self._peer_main_kel_tip_pkh(stream=stream),
            "branch_inception_pkh": _branch_inception_pkh,
            "branch_generation": _hs["branch_generation"],
            "supersedes_branch_inception_pkh": _hs["supersedes_branch_inception_pkh"],
            "branch_sync_needed": _hs["branch_sync_needed"],
            "my_tip_pkh": _client_sign_pkh,
            "client_auth_scheme": (self.PQ_AUTH_SCHEME if _client_pq_only else ""),
            "client_pq_public_key": (
                _client_pq_pair[1].hex() if _client_pq_pair else ""
            ),
        }
        stream._auth_pq_only = _client_pq_only
        if _hs.get("kel_chain"):
            sig_response_payload["kel_chain"] = _hs["kel_chain"]

        await self.write_params(stream, "sig_response", sig_response_payload)
        self.config.app_log.info(
            "  [>]   sig_response sent (encrypted)  (%s, new_branch=%s, "
            "force_announce=%s, gen=%s)",
            peer_username,
            _is_new_branch,
            _hs.get("force_announce"),
            _hs.get("branch_generation"),
        )

    async def sig_response(self, body, stream):
        """Server-side handler: verifies client's cross-signature and completes mutual auth.

        Client must sign the same mutual transcript the server signed in
        request_sig.  Verify that, authorize the signing ratchet key via the
        peer branch tip, then mark both sides authenticated.
        """
        params = body.get("params", {})
        peer_host = stream.peer.host
        peer_username = getattr(stream.peer.identity, "username", peer_host)

        client_signed = params.get("client_signed", "")
        client_conf_signed = params.get("client_confirming_signed", "")
        ratchet_public_key = params.get("ratchet_public_key", "")
        confirming_public_key = params.get("confirming_public_key", "")
        ratchet_chain = params.get("ratchet_chain") or []

        if not client_signed or not ratchet_public_key:
            return await self.remove_peer(
                stream, reason="sig_response: missing auth fields"
            )

        # Accept the client's KEL anchor entry (sent on first-ever contact,
        # reroot BranchAnnouncement, or mempool-pending chain) so the upcoming
        # _process_ratchet_auth call below has something to validate the
        # client's bridge entry's on-chain parent against.
        client_kel_chain = params.get("kel_chain") or []
        if client_kel_chain:
            await self._accept_peer_kel_chain(client_kel_chain)

        await self._note_remote_branch_epoch(
            stream,
            branch_inception_pkh=params.get("branch_inception_pkh") or "",
            branch_generation=params.get("branch_generation"),
            supersedes_branch_inception_pkh=params.get(
                "supersedes_branch_inception_pkh"
            )
            or "",
        )

        # Reconstruct the mutual transcript from stream state set at connect.
        # Prefer the cached preimage; rebuild if missing (defensive).
        _auth_transcript = getattr(stream, "_auth_transcript", "") or ""
        if not _auth_transcript:
            _auth_transcript = self._auth_transcript(
                getattr(stream, "_peer_ecdh_pub", "") or "",
                getattr(stream, "_server_ecdh_pub", "") or "",
                getattr(stream, "_client_kel_tip_pkh_expected", "") or "",
                getattr(stream, "_server_kel_tip_pkh", "") or "",
                getattr(stream, "_auth_challenge", "") or "",
                client_kem_pub=getattr(stream, "_client_kem_pub", "") or "",
                server_kem_ct=getattr(stream, "_server_kem_ct", "") or "",
                auth_scheme=getattr(stream, "_server_auth_scheme", "") or "",
            )
        if not getattr(stream, "_auth_challenge", ""):
            return await self.remove_peer(
                stream, reason="sig_response: missing auth challenge on stream"
            )

        _pq_only = self._pq_only_auth_active()
        if _pq_only and params.get("client_auth_scheme") != self.PQ_AUTH_SCHEME:
            return await self.remove_peer(
                stream, reason="sig_response: ML-DSA handshake required at fork"
            )
        try:
            _pq_live = (
                int(
                    getattr(getattr(self.config.LatestBlock, "block", None), "index", 0)
                    or 0
                )
                >= CHAIN.PQ_COMMITMENT_FORK
            )
        except Exception:
            _pq_live = False
        _identity_doc = await self._peer_identity_doc(stream)
        if _pq_live or _pq_only:
            _expected_pq = await self._handshake_pq_expected(
                stream,
                _identity_doc,
                params.get("branch_inception_pkh") or "",
                client_kel_chain,
                peer_username,
            )
            if _expected_pq is False:
                return
        else:
            _expected_pq = None
        if _pq_only and _expected_pq is None:
            _fallback = params.get("client_pq_public_key") or ""
            try:
                _raw = bytes.fromhex(_fallback)
            except (TypeError, ValueError):
                _raw = b""
            if len(_raw) == 1952:
                _expected_pq = _raw
                self.config.app_log.warning(
                    "sig_response: using uncommitted client ML-DSA handshake key"
                )
        _client_sig_ok = self._verify_auth(
            client_signed,
            _auth_transcript,
            bytes.fromhex(ratchet_public_key),
            _expected_pq,
            _pq_only,
        )
        if not _client_sig_ok:
            return await self.remove_peer(
                stream, reason="sig_response: client signature invalid"
            )
        stream.auth_pq_only = _pq_only
        self.config.app_log.info(
            "  [OK]   Client cross-signature verified  (%s, auth=%s)",
            peer_username,
            "ML-DSA-65" if _pq_only else "legacy/hybrid",
        )

        if client_conf_signed and confirming_public_key:
            _client_conf_ok = self._verify_auth(
                client_conf_signed,
                _auth_transcript,
                bytes.fromhex(confirming_public_key),
                _expected_pq,
                _pq_only,
            )
            if not _client_conf_ok:
                return await self.remove_peer(
                    stream, reason="sig_response: client confirming signature invalid"
                )
            self.config.app_log.info("  [OK]   Client confirming signature verified")

        # Full KEL auth verification — authorize the key that signed the
        # transcript (ratchet_public_key = current tip signer), not the
        # confirming/next hop alone.
        #
        # Merge connect-time chain with sig_response delta.  Client advances
        # *after* connect and puts the new tip only in sig_response; using
        # connect alone left sign == tip_pre of the stale tip.
        _connect_latest_ratchet_pkh = getattr(stream, "_connect_latest_ratchet_pkh", "")
        _merged_ratchet = []
        _seen_ids = set()
        for _src in (
            getattr(stream, "_connect_ratchet_chain", None) or [],
            ratchet_chain or [],
        ):
            for _txn in _src:
                if not isinstance(_txn, dict):
                    continue
                _tid = _txn.get("id") or _txn.get("hash") or ""
                if _tid and _tid in _seen_ids:
                    continue
                if _tid:
                    _seen_ids.add(_tid)
                _merged_ratchet.append(_txn)
        result = await self._process_ratchet_auth(
            stream,
            _merged_ratchet,
            ratchet_public_key,
            _connect_latest_ratchet_pkh,
            confirming_public_key=confirming_public_key,
        )
        if result is None:
            return  # remove_peer already called

        stream.authenticated = True
        stream.peer.authenticated = True
        self.config.app_log.info(
            "  [OK]   %s mutually authenticated via cross-signing\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            peer_username,
        )
        await self.write_params(stream, "authenticated", {})
        await self.send_block_to_peer(self.config.LatestBlock.block, stream)
        await self.get_next_block(self.config.LatestBlock.block, stream)
        await self.send_mempool(stream)
        if params.get("branch_sync_needed"):
            await self._request_branch_sync_if_needed(
                stream,
                branch_inception_pkh=params.get("branch_inception_pkh") or "",
                after_pkh=getattr(stream, "_connect_latest_ratchet_pkh", "") or "",
            )

    async def branch_sync_request(self, body, stream):
        """Serve a bounded forward chunk of our peer-branch after *after_pkh*."""
        params = body.get("params") or {}
        branch_inception_pkh = params.get("branch_inception_pkh") or ""
        after_pkh = params.get("after_pkh") or ""
        tip_pkh = params.get("want_tip_pkh") or params.get("tip_pkh") or ""
        try:
            limit = int(params.get("limit") or self.PEER_BRANCH_SYNC_CHUNK)
        except (TypeError, ValueError):
            limit = self.PEER_BRANCH_SYNC_CHUNK
        limit = max(1, min(limit, self.PEER_BRANCH_SYNC_CHUNK))

        # Only serve *our* branch for this peer relationship.
        _peer_branch_key = getattr(stream.peer, "identity_announcement", None) or (
            stream.peer.identity.username_signature
            if getattr(stream.peer, "identity", None) is not None
            else ""
        )
        our_branch = (
            await self.config.kel_manager.peer_branch_inception_public_key_hash(
                _peer_branch_key
            )
        )
        if not branch_inception_pkh:
            branch_inception_pkh = our_branch
        if our_branch and branch_inception_pkh != our_branch:
            # Peer still on a superseded epoch — point them at the active root
            # and serve from genesis of the new branch (empty after_pkh).
            self.config.app_log.warning(
                "branch_sync_request: branch mismatch from %s "
                "(got %s want %s) — serving new epoch from root",
                getattr(stream.peer, "host", "?"),
                branch_inception_pkh,
                our_branch,
            )
            branch_inception_pkh = our_branch
            after_pkh = ""
            bundle = await self.config.kel_manager.peer_branch_wire_bundle(
                _peer_branch_key
            )
            entries = []
            if bundle.get("bridge_txn"):
                entries.append(bundle["bridge_txn"])
            await self.write_params(
                stream,
                "branch_sync_response",
                {
                    "branch_inception_pkh": our_branch,
                    "branch_generation": bundle.get("branch_generation") or 0,
                    "supersedes_branch_inception_pkh": bundle.get(
                        "supersedes_branch_inception_pkh"
                    )
                    or "",
                    "after_pkh": "",
                    "entries": entries,
                    "next_after_pkh": (
                        (entries[-1].get("public_key_hash") if entries else "") or ""
                    ),
                    "eof": False,
                    "tip_pkh": tip_pkh or "",
                    "error": "branch_rerooted",
                    "kel_chain": [
                        t
                        for t in (
                            bundle.get("announcement_txn"),
                            bundle.get("confirming_txn"),
                        )
                        if t
                    ],
                },
            )
            return

        entries, eof, resolved_tip = await self._peer_branch_ratchet_delta(
            branch_inception_pkh,
            after_pkh=after_pkh,
            tip_pkh=tip_pkh,
            limit=limit,
            return_meta=True,
        )
        next_after = ""
        if entries:
            next_after = entries[-1].get("public_key_hash") or ""
        await self.write_params(
            stream,
            "branch_sync_response",
            {
                "branch_inception_pkh": branch_inception_pkh,
                "after_pkh": after_pkh,
                "entries": entries,
                "next_after_pkh": next_after,
                "eof": eof,
                "tip_pkh": resolved_tip,
            },
        )

    async def branch_sync_response(self, body, stream):
        """Ingest a chunk of peer-branch entries (verify-once, tip advance)."""
        params = body.get("params") or {}
        _err = params.get("error")
        if _err and _err != "branch_rerooted":
            self.config.app_log.warning(
                "branch_sync_response error from %s: %s",
                getattr(stream.peer, "host", "?"),
                _err,
            )
            return
        if _err == "branch_rerooted":
            self.config.app_log.info(
                "branch_sync_response: peer rerooted branch to %s (gen=%s)",
                (params.get("branch_inception_pkh") or "")[:16],
                params.get("branch_generation"),
            )
            kel = params.get("kel_chain") or []
            if kel:
                try:
                    await self._accept_peer_kel_chain(kel)
                except Exception as exc:
                    self.config.app_log.warning(
                        "branch_sync_response: reroot kel_chain accept failed: %s",
                        exc,
                    )
            await self._note_remote_branch_epoch(
                stream,
                branch_inception_pkh=params.get("branch_inception_pkh") or "",
                branch_generation=params.get("branch_generation"),
                supersedes_branch_inception_pkh=params.get(
                    "supersedes_branch_inception_pkh"
                )
                or "",
            )

        entries = params.get("entries") or []
        if entries:
            # Verify-once each entry and store; do not re-walk prior history.
            await self._ingest_branch_sync_entries(stream, entries)

        if params.get("eof"):
            return
        # Request next chunk
        next_after = params.get("next_after_pkh") or ""
        if not next_after and entries:
            next_after = entries[-1].get("public_key_hash") or ""
        if not next_after:
            return
        await self.write_params(
            stream,
            "branch_sync_request",
            {
                "branch_inception_pkh": params.get("branch_inception_pkh") or "",
                "after_pkh": next_after,
                "want_tip_pkh": params.get("tip_pkh") or "",
                "limit": self.PEER_BRANCH_SYNC_CHUNK,
            },
        )

    async def _ingest_branch_sync_entries(self, stream, entries: list) -> None:
        """Verify-once and store peer-branch entries without full re-auth."""
        from yadacoin.core.transaction import Transaction as _Txn

        parsed = []
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            try:
                parsed.append(_Txn.from_dict(raw))
            except Exception as exc:
                self.config.app_log.debug(
                    "_ingest_branch_sync_entries: parse error: %s", exc
                )
        if not parsed:
            return
        # Store via the same path as connect-time ratchet ingest in
        # _process_ratchet_auth (key_event_log), without requiring tip sig.
        check_max_inputs = (
            self.config.LatestBlock.block.index > CHAIN.CHECK_MAX_INPUTS_FORK
        )
        check_masternode_fee = (
            self.config.LatestBlock.block.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK
        )
        check_dynamic_nodes = (
            self.config.LatestBlock.block.index >= CHAIN.DYNAMIC_NODES_FORK
        )
        check_branch_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK
        )
        check_credential_announcement = (
            self.config.LatestBlock.block.index >= CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK
        )
        check_multi_rotation = (
            self.config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK
        )
        for i, txn in enumerate(parsed):
            try:
                await txn.verify(
                    check_max_inputs=check_max_inputs,
                    check_masternode_fee=check_masternode_fee,
                    check_kel=False,
                    check_dynamic_nodes=check_dynamic_nodes,
                    check_branch_announcement=check_branch_announcement,
                    check_credential_announcement=check_credential_announcement,
                    check_multi_rotation=check_multi_rotation,
                    mempool=True,
                    batch_txns=parsed,
                )
            except (
                MissingInputTransactionException,
                KELExceptionPredecessorNotYetInMempool,
                KELExceptionPreviousKeyHashReferenceMissing,
                KELLogUnbuildableException,
            ):
                pass
            except Exception as exc:
                self.config.app_log.warning(
                    "_ingest_branch_sync_entries: invalid txn [%d]: %s", i, exc
                )
                return

        _peer_branch_key = getattr(stream.peer, "identity_announcement", None) or (
            stream.peer.identity.username_signature
            if getattr(stream.peer, "identity", None) is not None
            else ""
        )
        branch_pkh = ""
        first = parsed[0]
        for _pkh in (first.prev_public_key_hash, first.public_key_hash):
            if not _pkh:
                continue
            hit = await self.config.mongo.async_db.key_event_log.find_one(
                {
                    "public_key_hash": _pkh,
                    "branch_inception_public_key_hash": {"$exists": True, "$ne": ""},
                }
            )
            if hit:
                branch_pkh = hit.get("branch_inception_public_key_hash") or ""
                break
        if not branch_pkh:
            branch_pkh = first.public_key_hash or ""

        existing_tip = await self.config.mongo.async_db.key_event_log.find_one(
            {"branch_inception_public_key_hash": branch_pkh},
            sort=[("counter", -1)],
        )
        next_counter = int((existing_tip or {}).get("counter") or 0) + 1
        for txn in parsed:
            tid = txn.transaction_signature
            already = await self.config.mongo.async_db.key_event_log.find_one(
                {"id": tid}
            )
            if already:
                continue
            raw = txn.to_dict()
            doc = {
                "counter": next_counter,
                "branch_inception_public_key_hash": branch_pkh,
                "branch_peer": _peer_branch_key,
                "id": tid,
                "public_key": txn.public_key,
                "public_key_hash": txn.public_key_hash,
                "prerotated_key_hash": txn.prerotated_key_hash,
                "txn": raw,
                "timestamp": time.time(),
            }
            await self.config.mongo.async_db.key_event_log.replace_one(
                {
                    "branch_inception_public_key_hash": branch_pkh,
                    "id": tid,
                },
                doc,
                upsert=True,
            )
            note = getattr(self.config.kel_manager, "note_peer_branch_added", None)
            if note:
                note(branch_pkh, _peer_branch_key, 1)
            next_counter += 1

    async def _request_branch_sync_if_needed(
        self, stream, branch_inception_pkh: str = "", after_pkh: str = ""
    ):
        """Ask peer for the next chunk of their branch after a truncated delta."""
        if not branch_inception_pkh and not after_pkh:
            return
        await self.write_params(
            stream,
            "branch_sync_request",
            {
                "branch_inception_pkh": branch_inception_pkh,
                "after_pkh": after_pkh,
                "limit": self.PEER_BRANCH_SYNC_CHUNK,
            },
        )

    # ── end KEL cross-signing helpers ─────────────────────────────────────────

    async def authenticated(self, body, stream):
        stream.message_queue.pop("sig_response", None)
        stream.authenticated = True
        peer_host = stream.peer.host
        peer_username = getattr(stream.peer.identity, "username", peer_host)
        self.config.app_log.info(
            "  [OK]   %s mutually authenticated via cross-signing\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            peer_username,
        )
        await self.send_mempool(stream)
        params = (body or {}).get("params") or {}
        if getattr(stream, "_branch_sync_needed", False) or params.get(
            "branch_sync_needed"
        ):
            await self._request_branch_sync_if_needed(
                stream,
                branch_inception_pkh=getattr(stream, "_peer_branch_inception_pkh", "")
                or params.get("branch_inception_pkh")
                or "",
                after_pkh=getattr(stream, "_local_branch_tip_for_sync", "") or "",
            )

    async def get_ws_stream(self, route):
        if MODES.WEB.value not in self.config.modes:
            return False

        ws_users = self.config.websocketServer.inbound_streams[User.__name__]
        if not ws_users:
            return False

        group = None
        for rid in route.split(":"):
            if rid in self.config.websocketServer.inbound_streams[Group.__name__]:
                group = self.config.websocketServer.inbound_streams[Group.__name__][rid]
            if group and rid in group:
                return group[rid]


class NodeSocketServer(RPCSocketServer, NodeRPC):
    retry_messages = {}
    disconnect_tracker = NodeServerDisconnectTracker()
    newtxn_tracker = NodeServerNewTxnTracker()

    def __init__(self):
        super(NodeSocketServer, self).__init__()
        self.config = Config()


class NodeSocketClient(RPCSocketClient, NodeRPC):
    retry_messages = {}
    disconnect_tracker = NodeClientDisconnectTracker()
    newtxn_tracker = NodeClientNewTxnTracker()

    def __init__(self):
        super(NodeSocketClient, self).__init__()
        self.config = Config()

    def _kem_offer_active(self) -> bool:
        try:
            height = int(self.config.LatestBlock.block.index)
        except (AttributeError, TypeError, ValueError):
            return False
        return CHAIN.ml_kem_fork_active(height)

    async def connect(self, peer: Peer):
        try:
            stream = await super(NodeSocketClient, self).connect(peer)
            if not stream:
                self.config.app_log.info(
                    "NodeSocketClient.connect: skipping %s %s — super().connect returned None",
                    peer.__class__.__name__,
                    getattr(peer, peer.id_attribute),
                )
                return

            # Generate ephemeral ECDH + ML-KEM keypairs
            _ecdh_priv, _ecdh_pub = SessionCipher.generate_keypair()
            stream._ecdh_priv = _ecdh_priv
            _kem_priv = None
            _kem_pub = ""
            if SessionCipher.kem_available() and self._kem_offer_active():
                _kem_priv, _kem_pub = SessionCipher.generate_kem_keypair()
            stream._kem_priv = _kem_priv
            stream._kem_pub_sent = _kem_pub

            # Auth keys are used in request_sig/sig_response (encrypted), not here

            # Store our ECDH pub so request_sig handler can reconstruct the server nonce
            stream._ecdh_pub_sent = _ecdh_pub

            connect_payload = {
                "peer": self.config.peer.to_dict(),
                "ecdh_public_key": _ecdh_pub,
                "kem_public_key": _kem_pub,
                "kem_algorithm": SessionCipher.KEM_ALGORITHM if _kem_pub else "",
                # No signatures in phase 1 — auth happens in encrypted request_sig/sig_response
            }

            # Tip/delta only — never dump the full peer-branch on connect.
            # latest_ratchet_pkh = tip of *server's* branch we already hold
            #   (so they send only successors).
            # my_tip_pkh / ratchet_chain empty: server learns our tip in
            #   request_sig/sig_response; first contact may include bridge only.
            _peer_branch_key = peer.identity_announcement or (
                peer.identity.username_signature if peer.identity is not None else ""
            )
            _branch_inception_pkh = (
                await self.config.kel_manager.peer_branch_inception_public_key_hash(
                    _peer_branch_key
                )
            )
            _is_first_contact = bool(_peer_branch_key) and not _branch_inception_pkh
            connect_payload["ratchet_chain"] = []
            # What we already have of *their* branch toward us.
            _their_tip = await self._stored_remote_branch_tip_pkh(_peer_branch_key)
            if _their_tip:
                connect_payload["latest_ratchet_pkh"] = _their_tip
            # Our tip for this peer branch (gap detection / their after_pkh).
            _my_tip = await self._local_peer_branch_tip_pkh(_peer_branch_key)
            if _my_tip:
                connect_payload["my_tip_pkh"] = _my_tip
            if _branch_inception_pkh:
                connect_payload["branch_inception_pkh"] = _branch_inception_pkh
                if _is_first_contact or not _my_tip:
                    bridge = await self.config.mongo.async_db.key_event_log.find_one(
                        {
                            "branch_inception_public_key_hash": _branch_inception_pkh,
                            "counter": 0,
                        }
                    )
                    if bridge and bridge.get("txn"):
                        connect_payload["ratchet_chain"] = [bridge["txn"]]

            # Tip of the server's main KEL we already hold so they never send
            # their entire history on reconnect.
            _server_main_kel_tip = await self._peer_main_kel_tip_pkh(peer=peer)
            if _server_main_kel_tip:
                connect_payload["latest_kel_pkh"] = _server_main_kel_tip

            # Compact main KEL: K_n anchor on first contact, else pending only.
            kel_chain = await self._get_kel_chain_for_peer(
                _server_main_kel_tip or "",
                need_anchor=_is_first_contact,
            )
            if kel_chain:
                connect_payload["kel_chain"] = kel_chain
            if not hasattr(self.config, "inception") or not self.config.inception:
                await self.remove_peer(
                    stream, reason="connect: node still initializing"
                )
                return
            connect_payload["identity_announcement"] = self.config.inception.to_dict()
            await self.write_params(stream, "connect", connect_payload)
            asyncio.create_task(self.send_keepalive(stream))
            await self.wait_for_data(stream)
        except StreamClosedError:
            Config().app_log.error(
                "Cannot connect to {}: {}".format(
                    peer.__class__.__name__, peer.to_json()
                )
            )

    async def capacity(self, body, stream):
        self.config.nodeClient.outbound_ignore[stream.peer.__class__.__name__][
            stream.peer.identity.username_signature
        ] = time.time()
        self.config.app_log.warning(
            "{} at full capacity: {}".format(
                stream.peer.__class__.__name__, stream.peer.to_json()
            )
        )
