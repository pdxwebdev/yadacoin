"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import base64
import binascii
import hashlib
import json
import time
from decimal import Decimal, getcontext, localcontext
from logging import getLogger

import pyrx
from bitcoin.signmessage import BitcoinMessage, VerifyMessage
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve.utils import verify_signature

import yadacoin.core.config
from yadacoin.core.chain import CHAIN
from yadacoin.core.branchannouncement import BranchAnnouncement
from yadacoin.core.config import Config
from yadacoin.core.dualrotation import (
    document_kel_field,
    document_kel_fields,
    mongo_field_clauses,
)
from yadacoin.core.keyeventlog import (
    DoesNotSpendEntirelyToPrerotatedKeyHashException,
    KELExceptionPreviousKeyHashReferenceMissing,
    KELHashCollection,
    KeyEvent,
    KeyEventChainStatus,
    KeyEventFieldsNotPopulatedException,
    KeyEventLog,
)
from yadacoin.core.keyrotation import NodeKeyRotationManager
from yadacoin.core.latestblock import LatestBlock
from yadacoin.core.nodestester import NodesTester
from yadacoin.core.recoveryannouncement import RecoveryProof, RecoveryTransition
from yadacoin.core.transaction import (
    UNITS_PER_COIN,
    InvalidTransactionException,
    Output,
    TotalValueMismatchException,
    Transaction,
    TransactionAddressInvalidException,
    amount_units,
)


class XeggexAccountFrozenException(Exception):
    pass


def quantize_eight(value):
    with localcontext() as ctx:
        ctx.prec = len(str(value)) + 8
        if value == -0.0:
            value = 0.0
        value = Decimal(value)
        value = value.quantize(Decimal("0.00000000"))
        return value


class CoinbaseRule1(Exception):
    pass


class CoinbaseRule2(Exception):
    pass


class CoinbaseRule3(Exception):
    pass


class CoinbaseRule4(Exception):
    pass


class RelationshipRule1(Exception):
    pass


class RelationshipRule2(Exception):
    pass


class FastGraphRule1(Exception):
    pass


class FastGraphRule2(Exception):
    pass


def _kel_chain_tip(entry):
    rotations = getattr(entry, "rotations", None)
    if isinstance(rotations, (list, tuple)) and rotations:
        halves = entry.expand_multi_rotation_events()
        if halves:
            return halves[-1]
    return entry


def _branch_commit_pair(relationship):
    """Return (commit, commit_next) from a BranchAnnouncement or stored dict."""
    if isinstance(relationship, dict):
        relationship = relationship.get(BranchAnnouncement.RELATIONSHIP_KEY)
    if isinstance(relationship, BranchAnnouncement):
        return (
            relationship.prerotated_key_hash,
            relationship.twice_prerotated_key_hash,
        )
    if isinstance(relationship, dict):
        return (
            relationship.get("prerotated_key_hash"),
            relationship.get("twice_prerotated_key_hash"),
        )
    return None, None


def _tree_value_totals(txn):
    """Return (coinbase_output_units, fee_units) at/after the tree fork."""
    if txn.coinbase:
        if txn.fee or txn.masternode_fee:
            raise InvalidTransactionException("Coinbase cannot charge fees")
        return sum(amount_units(o.value) for o in txn.outputs), 0
    fees = amount_units(txn.fee) + amount_units(txn.masternode_fee)
    if not txn.inputs and (fees or any(o.value for o in txn.outputs)):
        raise InvalidTransactionException("Unfunded outputs or fees")
    return 0, fees


class Block(object):
    # Memory optimization
    __slots__ = (
        "_identity_views",
        "app_log",
        "config",
        "mongo",
        "version",
        "time",
        "index",
        "prev_hash",
        "nonce",
        "transactions",
        "txn_hashes",
        "merkle_root",
        "verify_merkle_root",
        "hash",
        "public_key",
        "signature",
        "special_min",
        "target",
        "special_target",
        "header",
        "private_key",
        "pool_settlement_meta",
    )

    @classmethod
    async def init_async(
        cls,
        version=1,
        block_time=0,
        block_index=-1,
        prev_hash="",
        nonce: str = "",
        transactions=None,
        block_hash="",
        merkle_root="",
        public_key="",
        signature="",
        special_min: bool = False,
        header="",
        target: int = 0,
        special_target: int = 0,
    ):
        self = cls()
        self.config = Config()
        self.app_log = getLogger("tornado.application")
        self.version = version
        self.time = int(block_time)
        self.index = block_index
        self.prev_hash = prev_hash
        self.nonce = nonce
        # txn_hashes = self.get_transaction_hashes()
        # self.set_merkle_root(txn_hashes)
        self.merkle_root = merkle_root
        self.verify_merkle_root = ""
        self.hash = block_hash
        self.public_key = public_key
        self.signature = signature
        self.special_min = special_min
        self.target = target
        self.special_target = special_target
        if target == 0:
            # Same call as in new block check - but there's a circular reference here.
            latest_block = LatestBlock.block
            if not latest_block:
                self.target = CHAIN.MAX_TARGET
            else:
                if self.index >= CHAIN.FORK_10_MIN_BLOCK:
                    self.target = await CHAIN.get_target_10min(latest_block, self)
                else:
                    self.target = await CHAIN.get_target(self.index, latest_block, self)
            self.special_target = self.target
            # TODO: do we need recalc special target here if special min?
        self.header = header
        self.private_key = None
        self.pool_settlement_meta = None

        self.transactions = []
        for txn in transactions or []:
            transaction = Transaction.ensure_instance(txn)
            transaction.coinbase = Block.is_coinbase(self, transaction)
            self.transactions.append(transaction)

        return self

    async def copy(self):
        block = await Block.from_json(self.to_json())
        block.pool_settlement_meta = getattr(self, "pool_settlement_meta", None)
        return block

    @staticmethod
    async def _maybe_attach_pool_settlement(
        block, config, pending_txns, triplet, coinbase_txn
    ):
        """Attach template pool settlement if enabled; never fail block build."""
        block.pool_settlement_meta = None
        if not (
            getattr(config, "pool_payout", False)
            and getattr(config, "pp", None) is not None
            and coinbase_txn is not None
        ):
            return
        try:
            block.pool_settlement_meta = await config.pp.attach_template_settlement(
                pending_txns, triplet, coinbase_txn, block_time=block.time
            )
        except Exception as exc:
            config.app_log.warning(
                "Block.generate: template pool settlement skipped: %s", exc
            )

    @classmethod
    async def generate(
        cls,
        transactions=None,
        force_version=None,
        index=0,
        force_time=None,
        prev_hash=None,
        nonce=None,
        target=0,
    ):
        config = Config()
        if force_version is None:
            version = CHAIN.get_version_for_height(index)
        else:
            version = force_version
        if force_time:
            xtime = int(force_time)
        else:
            xtime = int(time.time())
        index = int(index)
        if index == 0:
            prev_hash = ""
        elif prev_hash is None and index != 0:
            prev_hash = LatestBlock.block.hash

        transaction_objs = []
        used_sigs = []
        used_inputs = {}
        pending_txns = []

        block_reward = CHAIN.get_block_reward(index)

        block = await cls.init_async(
            version=version,
            block_time=xtime,
            block_index=index,
            prev_hash=prev_hash,
            target=target,
        )

        await block.check_xeggex_hack()
        if nonce:
            block.nonce = str(nonce)

        if index >= CHAIN.KEL_MULTI_ROTATION_FORK:  # pragma: no cover - live regnet
            triplet = None
        else:
            triplet = await config.kel_manager.advance_block_ratchet(block=block)

        # Template-only coinbase confirming KEL step (no preceding block-reanchor
        # U/C pair). Parent must be the on-chain KEL tip (see advance_block_ratchet).
        if (
            triplet is not None
            and getattr(triplet, "coinbase_confirming", None) is not None
        ):
            pending_txns.append(triplet.coinbase_confirming)

        if transactions is not None:
            transactions = [Transaction.from_dict(txn) for txn in transactions]
        else:
            transactions = [
                txn
                async for txn in config.mongo.async_db.miner_transactions.find(
                    {"relationship.smart_contract": {"$exists": False}}
                )
                .sort([("fee", -1), ("time", 1)])
                .limit(1000)
            ]
            transactions = [Transaction.from_dict(txn) for txn in transactions]
        pending_txns.extend(transactions)

        tree_rules = index >= CHAIN.KEL_TREE_SPENDING_FORK
        if not tree_rules:
            coinbase_txn = await block.pay_masternodes(pending_txns, triplet, block_reward)
            if coinbase_txn is not None:
                pending_txns.append(coinbase_txn)

            # Legacy templates can extend the coinbase KEL with pool settlement.
            await Block._maybe_attach_pool_settlement(
                block, config, pending_txns, triplet, coinbase_txn
            )

        if config.LatestBlock.block.index + 1 >= CHAIN.ALLOW_SAME_BLOCK_SPENDING_FORK:
            items_indexed = {x.transaction_signature: x for x in pending_txns}
            for txn in pending_txns:
                for input_item in txn.inputs:
                    if input_item.id in items_indexed:
                        input_item.input_txn = items_indexed[input_item.id]
                        items_indexed[input_item.id].spent_in_txn = txn

        if config.log_level == "DEBUG":
            for txn in pending_txns:
                config.app_log.debug(f"Pending txn: {txn.to_json()}")

        # Build complete KEL chains from on-chain roots only; drop incomplete
        # members from the candidate set and the mempool before per-txn verify.
        if index >= CHAIN.CHECK_KEL_FORK:
            await Block.select_kel_chains_for_block(
                pending_txns,
                block_index=index,
                max_transactions=999 if tree_rules else 1000,
            )

        await Block.validate_transactions(
            block, pending_txns, transaction_objs, used_sigs, used_inputs, index, xtime
        )

        if tree_rules:
            # The v8 coinbase is independent of the KEL. Sign it once, after
            # selection, so rejected and deferred transactions pay no fees.
            transaction_objs = transaction_objs[:999]
            removed = {t.transaction_signature for t in transactions} - {
                t.transaction_signature for t in transaction_objs
            }
            while removed:
                removed = {
                    t.transaction_signature for t in transaction_objs
                    if any(i.id in removed for i in t.inputs)
                }
                transaction_objs = [t for t in transaction_objs if t.transaction_signature not in removed]
            coinbase_txn = await block.pay_masternodes(transaction_objs, triplet, block_reward)
            if coinbase_txn is not None:
                transaction_objs.append(coinbase_txn)
            # V8 coinbases are independent of the KEL; pool settlement is a
            # plain ML-DSA payout spending the v8 coinbase outputs.
            await Block._maybe_attach_pool_settlement(
                block, config, transaction_objs, triplet, coinbase_txn
            )
        block.transactions = transaction_objs

        txn_hashes = block.get_transaction_hashes()
        block.set_merkle_root(txn_hashes)
        block.header = block.generate_header()
        return block

    async def check_xeggex_hack(self):
        index = self.index
        config = Config()
        if (index >= CHAIN.XEGGEX_HACK_FORK and index < CHAIN.CHECK_KEL_FORK) or (
            index >= CHAIN.XEGGEX_HACK_FORK_2
        ):
            for txn in self.transactions[:]:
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
                    config.app_log.info(
                        f"Txn removed from block: Xeggex wallet has been frozen."
                    )
                    self.transactions.remove(txn)

    async def _miner_pq_chain_tip(self, root_address):
        """Return the latest on-chain v8 miner-chain entry for this node."""
        import inspect

        try:
            db = getattr(getattr(self.config, "mongo", None), "async_db", None)
            blocks = getattr(db, "blocks", None)
            if blocks is None:
                return None
            query = {
                "transactions": {
                    "$elemMatch": {
                        "version": 8,
                        "inception_public_key_hash": root_address,
                    }
                }
            }
            result = blocks.find_one(query, sort=[("index", -1)])
            if not inspect.isawaitable(result):
                return None
            doc = await result
        except Exception:
            return None
        if not doc:
            return None
        best = None
        for txn in doc.get("transactions") or []:
            if not isinstance(txn, dict):
                continue
            if txn.get("version") != 8:
                continue
            if txn.get("inception_public_key_hash") != root_address:
                continue
            if txn.get("counter") is None:
                continue
            if best is None or int(txn["counter"]) > int(best["counter"]):
                best = txn
        return best

    async def pay_masternodes(self, tranaction_objs, triplet, block_reward):
        """Build the coinbase transaction.

        ``triplet`` is a :class:`ReanchorTriplet` from the key rotation manager
        which provides the KEL fields and signing key for the coinbase,
        continuing the key derivation lineage from the re-anchor pair.
        """
        from yadacoin.core import pqcrypto as _pqcrypto
        from yadacoin.core.keyrotation import KelMiningRatchetNotReady

        index = self.index
        # Regenerate the coinbase now that all post-build transaction filtering
        # has completed. Transactions may have been removed after the coinbase
        # was first generated (Xeggex freeze, KEL failures, etc.), so the
        # original fee_sum / masternode_fee_sum baked into that coinbase may be
        # too large.  Recompute from the surviving non-coinbase transactions and
        # rebuild the coinbase in-place.
        if index >= CHAIN.PAY_MASTER_NODES_FORK:
            if index >= CHAIN.KEL_MULTI_ROTATION_FORK:
                from types import SimpleNamespace

                from yadacoin.core.pqaddress import encode_pq_address

                pair = self.config.kel_manager.node_pq_keypair()
                if not pair:
                    raise KelMiningRatchetNotReady(
                        "v8 coinbase requires an ML-DSA node key"
                    )
                pq_priv, pq_pub = pair
                root_address = encode_pq_address(pq_pub)
                tip = await self._miner_pq_chain_tip(root_address)
                if tip is not None:
                    chain_index = int(tip.get("counter") or 0) + 2
                    prev_pkh = (
                        tip.get("confirming_public_key_hash")
                        or tip.get("prerotated_key_hash")
                        or ""
                    )
                    expected = (
                        tip.get("confirming_prerotated_key_hash")
                        or tip.get("twice_prerotated_key_hash")
                        or ""
                    )
                else:
                    chain_index = 0
                    prev_pkh = ""
                    expected = ""
                chain_priv, chain_pub = _pqcrypto.pq_chain_keypair_at(
                    pq_priv, chain_index
                )
                miner_address = encode_pq_address(chain_pub)
                if prev_pkh and expected and miner_address != expected:
                    # Stored counters are metadata and can lag the key index
                    # (fused v8 entries / legacy retags). Resolve the next key
                    # index from the committed hash link instead.
                    resolved = None
                    for candidate in range(
                        max(1, chain_index + 1), chain_index + 17
                    ):
                        cand_priv, cand_pub = _pqcrypto.pq_chain_keypair_at(
                            pq_priv, candidate
                        )
                        cand_address = encode_pq_address(cand_pub)
                        if cand_address == expected:
                            resolved = (candidate, cand_priv, cand_pub)
                            break
                    if resolved is not None:
                        candidate, cand_priv, cand_pub = resolved
                        _prev_priv, prev_pub = _pqcrypto.pq_chain_keypair_at(
                            pq_priv, candidate - 1
                        )
                        if encode_pq_address(prev_pub) == prev_pkh:
                            chain_index = candidate
                            chain_priv, chain_pub = cand_priv, cand_pub
                            miner_address = expected
                if prev_pkh and expected and miner_address != expected:
                    raise KelMiningRatchetNotReady(
                        "v8 miner PQ chain link mismatch: "
                        f"expected {expected}, derived {miner_address}"
                    )
                confirming_priv, confirming_pub = _pqcrypto.pq_chain_keypair_at(
                    pq_priv, chain_index + 1
                )
                precommit_1, precommit_2, precommit_3 = (
                    _pqcrypto.pq_chain_precommitment_addresses(
                        pq_priv, chain_index, 3
                    )
                )
                triplet = SimpleNamespace(
                    coinbase_prerotated=precommit_1,
                    coinbase_twice_prerotated=precommit_2,
                    coinbase_public_key_hash=miner_address,
                    coinbase_prev_public_key_hash=prev_pkh,
                    coinbase_counter=chain_index,
                    coinbase_inception_public_key_hash=root_address,
                    coinbase_precommitment_hashes=(
                        precommit_1,
                        precommit_2,
                        precommit_3,
                    ),
                    confirming_public_key=confirming_pub.hex(),
                    confirming_private_key=confirming_priv,
                    confirming_address=encode_pq_address(confirming_pub),
                    signer_public_key=chain_pub.hex(),
                    signer_private_key=chain_priv,
                )
            if triplet is None or not getattr(triplet, "coinbase_prerotated", None):
                raise KelMiningRatchetNotReady(
                    "pay_masternodes requires a complete ReanchorTriplet "
                    "(coinbase_prerotated); got incomplete/empty ratchet package"
                )
            if not getattr(triplet, "signer_public_key", None) or not getattr(
                triplet, "signer_private_key", None
            ):
                raise KelMiningRatchetNotReady(
                    "pay_masternodes requires triplet signer keys"
                )

            non_coinbase = [t for t in tranaction_objs if not t.coinbase]
            fee_sum = sum(float(t.fee) for t in non_coinbase)
            masternode_fee_sum = 0.0
            if index >= CHAIN.CHECK_MASTERNODE_FEE_FORK:
                masternode_fee_sum = sum(float(t.masternode_fee) for t in non_coinbase)

            # Only nodes with a resolved identity can receive coinbase MN
            # payments.  IA-only bootstrap/dynamic nodes still in
            # NodesTester.successful_nodes with identity=None must not shrink
            # the divisor or leave the miner at 90% with zero MN outputs
            # (verify then sees coinbase_sum+masternode_sum = 0.9*reward).
            def _reward_address(identity):
                public_key = getattr(identity, "public_key", None) if identity else None
                if not public_key:
                    return None
                try:
                    raw = bytes.fromhex(public_key)
                except (TypeError, ValueError):
                    return None
                if len(raw) == 1952:
                    from yadacoin.core.pqaddress import encode_pq_address

                    return encode_pq_address(raw)
                try:
                    return str(P2PKHBitcoinAddress.from_pubkey(raw))
                except Exception:
                    return None

            reward_nodes = []
            for n in NodesTester.successful_nodes or []:
                identity = getattr(n, "identity", None)
                address = _reward_address(identity)
                if not address:
                    continue
                reward_nodes.append((n, address))
            self_output = None
            updated_outputs = []
            if index >= CHAIN.KEL_TREE_SPENDING_FORK:
                reward = amount_units(block_reward)
                fees = sum(amount_units(t.fee) for t in non_coinbase)
                mn_fees = sum(amount_units(t.masternode_fee) for t in non_coinbase)
                miner = reward + fees + mn_fees
                if reward_nodes:
                    pool = reward // 10 + mn_fees
                    miner -= pool
                    share, remainder = divmod(pool, len(reward_nodes))
                    for i, (_, address) in enumerate(reward_nodes):
                        value = (share + (i < remainder)) / UNITS_PER_COIN
                        updated_outputs.append(Output(to=address, value=value))
                self_output = Output(to=triplet.coinbase_prerotated, value=miner / UNITS_PER_COIN)
            elif reward_nodes:
                self_output = Output.from_dict(
                    {
                        "value": (block_reward * 0.9) + fee_sum,
                        "to": triplet.coinbase_prerotated,
                    }
                )

                masternode_reward_divided = (
                    block_reward * 0.1 + masternode_fee_sum
                ) / len(reward_nodes)
                for _successful_node, reward_address in reward_nodes:
                    updated_outputs.append(
                        Output.from_dict(
                            {
                                "value": float(masternode_reward_divided),
                                "to": reward_address,
                            }
                        )
                    )
            else:
                self_output = Output.from_dict(
                    {
                        "value": block_reward + fee_sum + masternode_fee_sum,
                        "to": triplet.coinbase_prerotated,
                    }
                )

            updated_outputs.append(self_output)
            block_time = getattr(self, "time", None)
            new_coinbase = Transaction(
                txn_time=int(block_time) if block_time else int(time.time()),
                version=(
                    CHAIN.MULTI_ROTATION_TXN_VERSION
                    if index >= CHAIN.KEL_MULTI_ROTATION_FORK
                    else 7
                ),
                outputs=updated_outputs,
                coinbase=True,
            )
        else:
            return

        new_coinbase.public_key = triplet.signer_public_key
        self.public_key = triplet.signer_public_key
        if index < CHAIN.KEL_MULTI_ROTATION_FORK:
            new_coinbase.prerotated_key_hash = triplet.coinbase_prerotated
            new_coinbase.twice_prerotated_key_hash = triplet.coinbase_twice_prerotated
            new_coinbase.public_key_hash = triplet.coinbase_public_key_hash
            new_coinbase.prev_public_key_hash = triplet.coinbase_prev_public_key_hash
            if getattr(triplet, "coinbase_counter", None) is not None:
                new_coinbase.counter = triplet.coinbase_counter
            if getattr(triplet, "coinbase_inception_public_key_hash", None):
                new_coinbase.inception_public_key_hash = (
                    triplet.coinbase_inception_public_key_hash
                )
            new_coinbase.template_kel = True
        else:
            from yadacoin.core.dualrotation import KELRotationElement

            precommit_1, precommit_2, precommit_3 = (
                triplet.coinbase_precommitment_hashes
            )
            new_coinbase.public_key_hash = (
                triplet.coinbase_public_key_hash or self_output.to
            )
            new_coinbase.prerotated_key_hash = precommit_1
            new_coinbase.twice_prerotated_key_hash = precommit_2
            new_coinbase.prev_public_key_hash = (
                getattr(triplet, "coinbase_prev_public_key_hash", "") or ""
            )
            if getattr(triplet, "coinbase_counter", None) is not None:
                new_coinbase.counter = triplet.coinbase_counter
            if getattr(triplet, "coinbase_inception_public_key_hash", None):
                new_coinbase.inception_public_key_hash = (
                    triplet.coinbase_inception_public_key_hash
                )
            confirming_address = (
                getattr(triplet, "confirming_address", None) or precommit_1
            )
            new_coinbase.rotations = [
                KELRotationElement(
                    public_key_hash=new_coinbase.public_key_hash,
                    prerotated_key_hash=precommit_1,
                    twice_prerotated_key_hash=precommit_2,
                    prev_public_key_hash=new_coinbase.prev_public_key_hash,
                    public_key=triplet.signer_public_key,
                ),
                KELRotationElement(
                    public_key_hash=confirming_address,
                    prerotated_key_hash=precommit_2,
                    twice_prerotated_key_hash=precommit_3,
                    prev_public_key_hash=new_coinbase.public_key_hash,
                    public_key=getattr(triplet, "confirming_public_key", "")
                    or "",
                ),
            ]
            new_coinbase.confirming_prev_public_key_hash = (
                new_coinbase.public_key_hash
            )
            new_coinbase.confirming_public_key_hash = confirming_address
            new_coinbase.confirming_prerotated_key_hash = precommit_2
            new_coinbase.confirming_twice_prerotated_key_hash = precommit_3
            new_coinbase.confirming_public_key = getattr(
                triplet, "confirming_public_key", ""
            ) or ""
            new_coinbase.template_kel = True
        self_output.to = triplet.coinbase_prerotated

        new_coinbase.hash = await new_coinbase.generate_hash()
        if index >= CHAIN.KEL_MULTI_ROTATION_FORK:
            new_coinbase.transaction_signature = _pqcrypto.mldsa_sign(
                new_coinbase.hash.encode("utf-8"),
                triplet.signer_private_key,
            )
            if len(new_coinbase.rotations) > 1:
                confirming_priv = getattr(
                    triplet, "confirming_private_key", None
                )
                if confirming_priv is not None:
                    confirming_sig = _pqcrypto.mldsa_sign(
                        new_coinbase.hash.encode("utf-8"), confirming_priv
                    )
                    new_coinbase.rotations[1].signature = confirming_sig
                    new_coinbase.confirming_signature = confirming_sig
        else:
            new_coinbase.transaction_signature = NodeKeyRotationManager._sign(
                triplet.signer_private_key,
                new_coinbase.hash,
                pq_keypair=False,
            )
        return new_coinbase

    @staticmethod
    def _protect_template_kel_cascade(failed_txn, linked_txn) -> bool:
        """True if *linked_txn* must not be cascade-removed when *failed_txn* fails.

        Mining template KEL (coinbase + confirming + optional payout U/C) must
        not be stripped because an unrelated mempool KEL failed.  Failures
        inside the template chain still cascade among themselves.
        """
        linked_is_template = bool(
            getattr(linked_txn, "coinbase", False)
            or getattr(linked_txn, "template_kel", False)
        )
        if not linked_is_template:
            return False
        failed_is_template = bool(
            getattr(failed_txn, "coinbase", False)
            or getattr(failed_txn, "template_kel", False)
        )
        # Protect template members from non-template failures.
        return not failed_is_template

    @staticmethod
    def duplicate_kel_root_slot(txns):
        """Return the first pair of KEL roots sharing a public_key_hash.

        A KEL root (inception-shaped entry) has an empty
        ``prev_public_key_hash``.  Two roots for one key are two different
        key event logs for the same key, which is exactly the fork the
        unique-slot rule forbids.  Non-root slots are already rejected by the
        one-direct-child check in ``_verify``.  Coinbase entries are handled
        by the exactly-one-coinbase check.
        """
        seen = {}
        for txn in txns or []:
            if getattr(txn, "coinbase", False):
                continue
            if getattr(txn, "prev_public_key_hash", None):
                continue
            if not txn.are_kel_fields_populated():
                continue
            pkh = getattr(txn, "public_key_hash", None) or ""
            if not pkh:
                continue
            prior = seen.get(pkh)
            if prior is not None:
                return prior, txn
            seen[pkh] = txn
        return None

    @staticmethod
    def find_kel_linked_group(txn: Transaction, candidates) -> list:
        """Return every transaction in *candidates* that is transitively
        linked to *txn* via the prerotated_key_hash/twice_prerotated_key_hash
        double-commitment used throughout the KEL/ratchet chain — one
        entry's ``twice_prerotated_key_hash`` names the address the *next*
        entry commits to as its own ``prerotated_key_hash`` (the
        "unconfirmed"/"confirming" pre-commitment check).

        This used to be assumed to pair up at most one "unconfirmed" entry
        with a single "confirming" entry.  Peer-branch bridges
        (``NodeKeyRotationManager._ensure_peer_branch_ready``/
        ``advance_peer_auth_ratchet``) and multi-step re-anchor triplets
        (``_queue_reanchor`` plus its chained coinbase-confirming entry) now
        link arbitrarily many entries this same way — bridge -> branch step
        1 -> branch step 2 -> ... — so a KEL failure on any one entry must
        cascade through the *entire* chain, not just one hop.  The walk
        below is a plain BFS over that relation, symmetric in both
        directions, so it finds the whole connected component regardless of
        which entry in the chain actually failed.

        *txn* is always included in the returned list (even with no other
        linked entries), so callers can iterate the result uniformly.
        """

        def _linked(a, b):
            return (
                a.twice_prerotated_key_hash
                and a.twice_prerotated_key_hash == b.prerotated_key_hash
            ) or (
                b.twice_prerotated_key_hash
                and b.twice_prerotated_key_hash == a.prerotated_key_hash
            )

        group = {id(txn): txn}
        frontier = [txn]
        while frontier:
            current = frontier.pop()
            for candidate in candidates:
                if id(candidate) in group:
                    continue
                if _linked(current, candidate):
                    group[id(candidate)] = candidate
                    frontier.append(candidate)
        return list(group.values())

    async def remove_transaction(
        self, txn: Transaction, hash_collection: KELHashCollection = None
    ):
        """Remove *txn* — and every other transaction transitively KEL-linked
        to it (see ``find_kel_linked_group``) — from both this block's
        candidate list and the mempool.

        ``hash_collection`` is accepted for backwards compatibility with
        existing callers but is no longer required: the search now walks
        ``self.transactions`` directly so it isn't limited to a single hop.
        """
        linked_group = self.find_kel_linked_group(txn, self.transactions)
        for linked_txn in linked_group:
            label = "Txn" if linked_txn is txn else "Linked txn"
            self.config.app_log.info(
                f"Fatal - {label} removed from block: {linked_txn.transaction_signature}"
            )
            await self.config.mongo.async_db.miner_transactions.delete_one(
                {"id": linked_txn.transaction_signature}
            )
            if linked_txn in self.transactions:
                self.transactions.remove(linked_txn)

    @staticmethod
    def tag_kel_chain_entries(chain, onchain_parent=None):
        """Stamp inception_public_key_hash and counter on in-memory KEL entries.

        Block generation loads mempool txns via ``from_dict`` before any KEL walk
        has tagged them. Double-spend and tip-auth need these fields on the
        objects that enter ``validate_transactions`` / the mined block.

        *onchain_parent* is the latest on-chain tip when *chain[0]* extends it;
        ``None`` means *chain[0]* is an inception / recovers-inception root.
        Existing tags are preserved when already set; counters advance from the
        last known tagged counter in the parent→chain sequence.
        """
        if not chain:
            return

        if onchain_parent is not None:
            inception_pkh = getattr(
                onchain_parent, "inception_public_key_hash", None
            ) or getattr(onchain_parent, "public_key_hash", None)
            parent_counter = getattr(onchain_parent, "counter", None)
            next_counter = parent_counter + 1 if parent_counter is not None else None
        else:
            root = chain[0]
            inception_pkh = getattr(root, "inception_public_key_hash", None) or getattr(
                root, "public_key_hash", None
            )
            next_counter = 0

        if not inception_pkh:
            return

        for entry in chain:
            existing_inc = getattr(entry, "inception_public_key_hash", None)
            if existing_inc:
                if existing_inc != inception_pkh:
                    # Do not retag across KEL boundaries.
                    return
                inception_pkh = existing_inc
            else:
                entry.inception_public_key_hash = inception_pkh

            rotations = getattr(entry, "rotations", None)
            span = (
                len(rotations)
                if isinstance(rotations, (list, tuple)) and rotations
                else 1
            )
            existing_c = getattr(entry, "counter", None)
            if existing_c is not None:
                next_counter = existing_c + span
            else:
                if next_counter is not None:
                    entry.counter = next_counter
                    next_counter = next_counter + span

    @staticmethod
    def clear_untrusted_kel_tags(txns):
        """Drop peer/mempool inception tags so local derivation is authoritative."""
        if not txns:
            return
        for txn in txns:
            if hasattr(txn, "inception_public_key_hash"):
                txn.inception_public_key_hash = None
            if hasattr(txn, "counter"):
                txn.counter = None

    @staticmethod
    async def _find_kel_parent(prev, extra_blocks=None, block_index=None):
        if not prev:
            return None
        found = None
        found_index = -1
        for block in extra_blocks or []:
            idx = getattr(block, "index", None)
            if block_index is not None and idx is not None and idx >= block_index:
                continue
            if idx is not None and idx < found_index:
                continue
            for txn in getattr(block, "transactions", None) or []:
                are_kel = getattr(txn, "are_kel_fields_populated", None)
                if not are_kel or not txn.are_kel_fields_populated():
                    continue
                if prev not in (
                    getattr(txn, "public_key_hash", None),
                    getattr(txn, "prerotated_key_hash", None),
                ):
                    continue
                if getattr(txn, "inception_public_key_hash", None):
                    found = txn
                    found_index = idx if idx is not None else found_index
        if found is not None:
            return found
        from yadacoin.core.config import Config
        from yadacoin.core.transaction import Transaction

        config = Config()
        mongo = getattr(getattr(config, "mongo", None), "async_db", None)
        if mongo is None:
            return None
        doc = await mongo.blocks.find_one(
            {
                "$or": [
                    *mongo_field_clauses("transactions", "public_key_hash", prev),
                    *mongo_field_clauses("transactions", "prerotated_key_hash", prev),
                ]
            },
            sort=[("index", -1)],
        )
        if not isinstance(doc, dict):
            return None
        for raw in doc.get("transactions") or []:
            if prev in (
                document_kel_field(raw, "public_key_hash"),
                document_kel_field(raw, "prerotated_key_hash"),
            ):
                return Transaction.from_dict(raw)
        return None

    @staticmethod
    async def ensure_kel_tags(
        txns, *, clear_untrusted=False, extra_blocks=None, block_index=None
    ):
        """Ensure KEL txns carry inception_public_key_hash and counter in-memory.

        Used at block insert (and generation) so persisted block documents
        always store these fields for double-spend / tip lookup. Walks KEL
        chains inside *txns* the same way as generation: inception roots, or
        direct children of the latest on-chain tip. Existing tags are kept
        unless *clear_untrusted* is True (peer/mempool path).
        """
        if clear_untrusted:
            Block.clear_untrusted_kel_tags(txns)
        if not txns:
            return

        from yadacoin.core.keyeventlog import (
            KeyEventFlag,
            classify_key_event_flag,
            is_mempool_kel_root,
            is_recovers_inception,
            kel_successor_flag_allowed,
            verify_kel_step,
        )

        kel_candidates = []
        for txn in txns:
            are_kel = getattr(txn, "are_kel_fields_populated", None)
            if not are_kel or not txn.are_kel_fields_populated():
                continue
            if getattr(txn, "is_plain_precommitted_v8", lambda: False)():
                continue
            kel_candidates.append(txn)

        if not kel_candidates:
            return

        children_of = {}
        for txn in kel_candidates:
            prev = getattr(txn, "prev_public_key_hash", None) or ""
            children_of.setdefault(prev, []).append(txn)

        claimed = set()
        roots = []
        root_parents = {}
        for txn in kel_candidates:
            try:
                if block_index is None:
                    is_root, parent = await is_mempool_kel_root(txn)
                else:
                    is_root, parent = await is_mempool_kel_root(
                        txn, block_index=block_index
                    )
            except Exception:
                is_root, parent = False, None
            if is_root:
                roots.append(txn)
                root_parents[txn.transaction_signature] = parent

        rooted = {root.transaction_signature for root in roots}
        for txn in kel_candidates:
            if txn.transaction_signature in rooted:
                continue
            prev = getattr(txn, "prev_public_key_hash", None) or ""
            if not prev:
                continue
            try:
                parent = await Block._find_kel_parent(
                    prev, extra_blocks=extra_blocks, block_index=block_index
                )
            except Exception:
                parent = None
            if parent is None or not getattr(parent, "inception_public_key_hash", None):
                continue
            roots.append(txn)
            root_parents[txn.transaction_signature] = parent
            rooted.add(txn.transaction_signature)

        for root in roots:
            if root.transaction_signature in claimed:
                continue
            chain = [root]
            prev = _kel_chain_tip(root)
            prev_flag = classify_key_event_flag(root)
            while True:
                kids = [
                    k
                    for k in children_of.get(prev.public_key_hash, [])
                    if k.transaction_signature not in claimed
                    and k.transaction_signature != prev.transaction_signature
                    and k not in chain
                ]
                if not kids:
                    break
                valid_kids = []
                for kid in kids:
                    kid_flag = classify_key_event_flag(kid)
                    if not kel_successor_flag_allowed(prev_flag, kid_flag):
                        continue
                    try:
                        verify_kel_step(prev, kid, previous_onchain=False)
                        valid_kids.append(kid)
                    except Exception:
                        continue
                if len(valid_kids) != 1:
                    break
                nxt = valid_kids[0]
                chain.append(nxt)
                prev = _kel_chain_tip(nxt)
                prev_flag = classify_key_event_flag(nxt)

            Block.tag_kel_chain_entries(
                chain, onchain_parent=root_parents.get(root.transaction_signature)
            )
            for m in chain:
                claimed.add(m.transaction_signature)

        # Remaining unclaimed KEL entries: stamp from any already-tagged sibling
        # in a linked group (template coinbase/settlement often already tagged).
        for txn in kel_candidates:
            if txn.transaction_signature in claimed:
                continue
            if (
                getattr(txn, "inception_public_key_hash", None) is not None
                and getattr(txn, "counter", None) is not None
            ):
                claimed.add(txn.transaction_signature)
                continue
            group = Block.find_kel_linked_group(txn, kel_candidates)
            # Prefer a member that already has inception as seed for ordering.
            seed = None
            for g in group:
                if getattr(g, "inception_public_key_hash", None):
                    seed = g
                    break
            if seed is None:
                # Inception-shaped untagged root: use public_key_hash.
                flag = classify_key_event_flag(txn)
                if flag == KeyEventFlag.INCEPTION or is_recovers_inception(txn):
                    Block.tag_kel_chain_entries([txn], onchain_parent=None)
                    claimed.add(txn.transaction_signature)
                continue
            by_pkh = {
                getattr(g, "public_key_hash", None): g
                for g in group
                if getattr(g, "public_key_hash", None)
            }
            starts = [
                g
                for g in group
                if getattr(g, "prev_public_key_hash", None) not in by_pkh
            ]
            if not starts:
                starts = [seed]
            ordered = []
            seen = set()
            queue = list(starts)
            while queue:
                cur = queue.pop(0)
                if id(cur) in seen:
                    continue
                seen.add(id(cur))
                ordered.append(cur)
                pre = getattr(cur, "prerotated_key_hash", None)
                cur_pkh = getattr(cur, "public_key_hash", None)
                for g in group:
                    if id(g) in seen:
                        continue
                    if (
                        getattr(g, "prev_public_key_hash", None) == cur_pkh
                        and getattr(g, "public_key_hash", None) == pre
                    ):
                        queue.append(g)
            for g in group:
                if id(g) not in seen:
                    ordered.append(g)
            Block.tag_kel_chain_entries(ordered, onchain_parent=None)
            for g in ordered:
                claimed.add(g.transaction_signature)

    @staticmethod
    async def select_kel_chains_for_block(
        txns, block_index=None, max_transactions=1000
    ):
        """Partition and filter KEL candidates for block generation.

        1. Collect KEL candidates (``are_kel_fields_populated``).
        2. Find mempool roots (inception, or direct child of latest on-chain tip).
        3. Walk each root forward inside *txns* with pairwise ``verify_kel_step``.
        4. Accept only complete chains; drop incomplete/orphan KEL members from
           *txns* and delete them from ``miner_transactions``.
        5. Respect *max_transactions* total block size: if a complete chain would
           push the candidate set over the limit, keep the longest prefix that
           still ends on a CONFIRMING entry (or a lone INCEPTION).  Deferred
           tail members stay in the mempool for the next block (not failed).
        6. Stamp ``inception_public_key_hash`` / ``counter`` on accepted members
           so block-generation double-spend and tip-auth see KEL identity.

        Non-KEL transactions are left untouched.  Returns
        ``(accepted_kel_txns, rejected_kel_txns)``.
        """
        from yadacoin.core.keyeventlog import (
            KeyEventFlag,
            classify_key_event_flag,
            is_kel_chain_complete,
            is_mempool_kel_root,
            is_recovers_inception,
            kel_successor_flag_allowed,
            kel_txn_allowed_at_height,
            verify_kel_step,
        )

        config = Config()

        kel_candidates = []
        for txn in txns:
            if not getattr(txn, "are_kel_fields_populated", None):
                continue
            if not txn.are_kel_fields_populated():
                continue
            if getattr(txn, "is_plain_precommitted_v8", lambda: False)():
                continue
            kel_candidates.append(txn)

        if not kel_candidates:
            return [], []

        if block_index is not None:
            blocked = [
                t
                for t in kel_candidates
                if not kel_txn_allowed_at_height(t, block_index)
            ]
            if blocked:
                blocked_sigs = set()
                blocked_by_slot = {}
                for t in blocked:
                    blocked_sigs.add(t.transaction_signature)
                    blocked_by_slot[
                        (
                            getattr(t, "public_key_hash", "") or "",
                            getattr(t, "prerotated_key_hash", "") or "",
                        )
                    ] = t.transaction_signature
                # Defer each blocked branch announcement's direct confirming
                # child too (it hash-links to that announcement).  Never defer
                # further KEL descendants: a stale pre-fork announcement can
                # occupy the same slot as the next coinbase template, and
                # following its prev links would strip the real coinbase.
                for t in kel_candidates:
                    if t.transaction_signature in blocked_sigs:
                        continue
                    if getattr(t, "coinbase", False) or getattr(
                        t, "template_kel", False
                    ):
                        continue
                    slot = (
                        getattr(t, "prev_public_key_hash", "") or "",
                        getattr(t, "public_key_hash", "") or "",
                    )
                    if slot in blocked_by_slot:
                        blocked_sigs.add(t.transaction_signature)
                for t in kel_candidates:
                    if t.transaction_signature in blocked_sigs:
                        config.app_log.info(
                            "select_kel_chains_for_block: deferring pre-fork KEL "
                            f"txn {t.transaction_signature[:24]}... "
                            f"(block {block_index} below fork height)"
                        )
                        if t in txns:
                            txns.remove(t)
                kel_candidates = [
                    t
                    for t in kel_candidates
                    if t.transaction_signature not in blocked_sigs
                ]
                if not kel_candidates:
                    return [], []

        # Index children by prev_public_key_hash for forward walks.
        children_of = {}
        by_sig = {}
        for txn in kel_candidates:
            by_sig[txn.transaction_signature] = txn
            prev = txn.prev_public_key_hash or ""
            children_of.setdefault(prev, []).append(txn)

        claimed = set()  # transaction_signature
        accepted = []
        rejected = []
        deferred = []  # valid chain tail deferred to next block (stay in mempool)

        arrival = {}
        try:
            async for doc in config.mongo.async_db.miner_transactions.find(
                {"id": {"$in": [t.transaction_signature for t in kel_candidates]}},
                {"id": 1, "first_seen": 1, "_id": 1},
            ):
                seen = doc.get("first_seen")
                if seen is None and doc.get("_id") is not None:
                    seen = doc["_id"].generation_time.timestamp()
                arrival[doc["id"]] = seen
        except Exception as exc:
            config.app_log.warning(
                f"select_kel_chains_for_block: arrival lookup failed: {exc}"
            )

        def _arrival_key(t):
            return (
                arrival.get(t.transaction_signature) or float("inf"),
                t.transaction_signature,
            )

        async def _drop_slot_duplicate(member, winner):
            sig = member.transaction_signature
            if sig in claimed or sig == winner.transaction_signature:
                return
            claimed.add(sig)
            rejected.append(member)
            config.app_log.info(
                f"select_kel_chains_for_block: dropping duplicate KEL slot entry "
                f"{sig[:24]}... (earlier arrival {winner.transaction_signature[:24]}... kept)"
            )
            try:
                await config.mongo.async_db.failed_transactions.insert_one(
                    {
                        "reason": "KELSlotDuplicate",
                        "message": "duplicate KEL slot; earlier arrival kept",
                        "first_seen": arrival.get(sig),
                        "txn": member.to_dict(),
                    }
                )
            except Exception as exc:
                config.app_log.warning(
                    f"select_kel_chains_for_block: failed_transactions insert failed: {exc}"
                )
            try:
                await config.mongo.async_db.miner_transactions.delete_one({"id": sig})
            except Exception as exc:
                config.app_log.warning(
                    f"select_kel_chains_for_block: mempool delete failed: {exc}"
                )

        # Capacity: non-KEL already in the candidate set consume slots.
        kel_sigs = {t.transaction_signature for t in kel_candidates}
        non_kel_count = sum(1 for t in txns if t.transaction_signature not in kel_sigs)
        # Slots remaining for KEL entries after non-KEL are reserved.
        if max_transactions is None or max_transactions < 0:
            max_transactions = 1000

        def _slots_left():
            return max(0, max_transactions - non_kel_count - len(accepted))

        def _longest_fitting_prefix(chain):
            """Longest root-first prefix that is complete and fits in remaining slots."""
            slots = _slots_left()
            if slots <= 0:
                return []
            # Prefer full chain when it fits and is complete.
            if len(chain) <= slots and is_kel_chain_complete(chain):
                return list(chain)
            # Otherwise walk back to the last confirming tip within budget.
            limit = min(len(chain), slots)
            for end in range(limit, 0, -1):
                prefix = chain[:end]
                if is_kel_chain_complete(prefix):
                    return prefix
            return []

        def _is_template_kel(m):
            # Coinbase unconfirmed, coinbase_confirming, and template pool
            # payout U/C pairs are block-local — never discard/defer them.
            return bool(
                getattr(m, "coinbase", False) or getattr(m, "template_kel", False)
            )

        async def _defer(members, reason):
            """Omit from this block but leave in mempool for a later block."""
            for m in members:
                sig = m.transaction_signature
                if sig in claimed:  # pragma: no cover
                    continue
                if _is_template_kel(m):
                    # Template KEL steps must stay in the candidate set.
                    claimed.add(sig)
                    if m not in accepted:
                        accepted.append(m)
                    continue
                claimed.add(sig)
                deferred.append(m)
                config.app_log.info(
                    f"select_kel_chains_for_block: deferring KEL txn "
                    f"{sig[:24]}... to next block ({reason})"
                )

        async def _discard(members, reason):
            for m in members:
                sig = m.transaction_signature
                if sig in claimed:
                    continue
                # Block-local coinbase / coinbase_confirming / template payout
                # are not mempool entries and must stay in the candidate set.
                if _is_template_kel(m):
                    claimed.add(sig)
                    if m not in accepted:
                        accepted.append(m)
                    config.app_log.debug(
                        f"select_kel_chains_for_block: keeping template KEL txn "
                        f"{sig[:24]}... despite: {reason}"
                    )
                    continue
                claimed.add(sig)
                rejected.append(m)
                config.app_log.info(
                    f"select_kel_chains_for_block: discarding KEL txn "
                    f"{sig[:24]}... ({reason})"
                )
                try:
                    await config.mongo.async_db.failed_transactions.insert_one(
                        {
                            "reason": "KELChainDiscard",
                            "message": str(reason),
                            "first_seen": arrival.get(sig),
                            "txn": m.to_dict(),
                        }
                    )
                except Exception as exc:
                    config.app_log.warning(
                        f"select_kel_chains_for_block: failed_transactions "
                        f"insert failed: {exc}"
                    )
                try:
                    await config.mongo.async_db.miner_transactions.delete_one(
                        {"id": sig}
                    )
                except Exception as exc:
                    config.app_log.warning(
                        f"select_kel_chains_for_block: mempool delete failed: {exc}"
                    )

        # Coinbase / payout templates that extend the same prev as a mempool
        # announcement would otherwise fork and KELChainDiscard the announcement.
        template_prevs = {
            t.prev_public_key_hash
            for t in kel_candidates
            if _is_template_kel(t) and getattr(t, "prev_public_key_hash", None)
        }

        # Identify roots first.
        roots = []
        root_parents = {}  # sig -> onchain parent txn or None
        for txn in kel_candidates:
            try:
                if block_index is None:
                    is_root, parent = await is_mempool_kel_root(txn)
                else:
                    try:
                        is_root, parent = await is_mempool_kel_root(
                            txn, block_index=block_index
                        )
                    except TypeError:
                        is_root, parent = await is_mempool_kel_root(txn)
            except Exception as exc:
                config.app_log.warning(
                    f"select_kel_chains_for_block: root check failed for "
                    f"{txn.transaction_signature[:24]}...: {exc}"
                )
                is_root, parent = False, None
            if is_root:
                roots.append(txn)
                root_parents[txn.transaction_signature] = parent

        roots_by_slot = {}
        for root in roots:
            if root.is_kel_slot_scoped() and not _is_template_kel(root):
                roots_by_slot.setdefault(
                    (root.prev_public_key_hash or "", root.public_key_hash), []
                ).append(root)
        for group in roots_by_slot.values():
            if len(group) > 1:
                group.sort(key=_arrival_key)
                for loser in group[1:]:
                    await _drop_slot_duplicate(loser, group[0])
        roots = [r for r in roots if r.transaction_signature not in claimed]

        for root in roots:
            if root.transaction_signature in claimed:
                continue

            chain = [root]
            prev = _kel_chain_tip(root)
            prev_flag = classify_key_event_flag(root)
            # If root is inception, validate its own shape.
            if (
                prev_flag == KeyEventFlag.INCEPTION or is_recovers_inception(root)
            ) and not getattr(root, "coinbase", False):
                try:
                    from yadacoin.core.keyeventlog import KeyEvent, KeyEventChainStatus

                    ke = KeyEvent(
                        root,
                        flag=KeyEventFlag.INCEPTION,
                        status=KeyEventChainStatus.MEMPOOL,
                    )
                    if is_recovers_inception(root):
                        ke.verify_fields(prev_public_key_hash_required=False)
                    else:
                        ke.verify_inception(onchain=False)
                except Exception as exc:
                    await _discard([root], f"invalid inception root: {exc}")
                    continue

            walk_failed = False
            while True:
                kids = [
                    k
                    for k in children_of.get(prev.public_key_hash, [])
                    if k.transaction_signature not in claimed
                    and k.transaction_signature != prev.transaction_signature
                    and k not in chain
                ]
                if not kids:
                    break
                # Evaluate each candidate successor; require exactly one valid.
                valid_kids = []
                for kid in kids:
                    kid_flag = classify_key_event_flag(kid)
                    if not kel_successor_flag_allowed(prev_flag, kid_flag):
                        continue
                    try:
                        verify_kel_step(prev, kid, previous_onchain=False)
                        valid_kids.append(kid)
                    except Exception:
                        continue
                if not valid_kids:
                    # Kids exist but none are valid successors — stop walk;
                    # invalid kids become orphans and are discarded later.
                    break
                if len(valid_kids) > 1:
                    template_kids = [k for k in valid_kids if _is_template_kel(k)]
                    mempool_kids = [k for k in valid_kids if not _is_template_kel(k)]
                    # One mempool successor sharing a slot with this block's
                    # coinbase/payout template is not an invalid announcement.
                    # Leave it in the mempool; the next template is parented
                    # after the complete pair.
                    if (
                        template_kids
                        and len(mempool_kids) == 1
                        and not any(_is_template_kel(m) for m in chain)
                    ):
                        await _defer(
                            chain + mempool_kids,
                            "KEL slot taken by block template; retry next block",
                        )
                        walk_failed = False
                        chain = []
                        break
                    # Ambiguous fork in mempool.
                    if template_kids:
                        walk_failed = True
                        chain.extend(valid_kids)
                        break
                    ranked = sorted(valid_kids, key=_arrival_key)
                    for loser in ranked[1:]:
                        await _drop_slot_duplicate(loser, ranked[0])
                    valid_kids = ranked[:1]
                nxt = valid_kids[0]
                chain.append(nxt)
                prev = _kel_chain_tip(nxt)
                prev_flag = classify_key_event_flag(nxt)

            if not chain:
                continue

            if walk_failed or not is_kel_chain_complete(chain):
                # Also pull any unclaimed kids we didn't walk into discard set
                # when the chain is incomplete at UNCONFIRMED tip.
                await _discard(chain, "incomplete or invalid KEL chain")
                continue

            prefix = _longest_fitting_prefix(chain)
            if not prefix:
                # No complete prefix fits — defer entire chain to next block.
                await _defer(chain, "block transaction limit; no complete prefix fits")
                continue

            if (
                not _is_template_kel(prefix[0])
                and prefix[0].prev_public_key_hash in template_prevs
            ):
                await _defer(
                    chain,
                    "KEL slot taken by block template; retry next block",
                )
                continue

            # Stamp inception/counter on the kept prefix before verify/double-spend.
            Block.tag_kel_chain_entries(
                prefix, onchain_parent=root_parents.get(root.transaction_signature)
            )
            for m in prefix:
                claimed.add(m.transaction_signature)
                accepted.append(m)

            tail = chain[len(prefix) :]
            if tail:
                await _defer(
                    tail,
                    f"block transaction limit; kept {len(prefix)} of {len(chain)} "
                    f"ending on confirming",
                )

        # Orphans: KEL candidates never claimed as part of a complete chain.
        for txn in kel_candidates:
            if txn.transaction_signature not in claimed:
                await _discard([txn], "orphan KEL (not reached from a root)")

        # Mutate txns: remove rejected (failed) and deferred (next block).
        remove_sigs = {t.transaction_signature for t in rejected} | {
            t.transaction_signature for t in deferred
        }
        if remove_sigs:
            for txn in list(txns):
                if txn.transaction_signature in remove_sigs:
                    txns.remove(txn)

        return accepted, rejected

    @staticmethod
    async def record_input_spends(txn, spent_by_id):
        """One parent can pay several identities. Each may spend its share once."""
        ids = set()
        for item in txn.inputs:
            if item.id in ids:
                raise InvalidTransactionException("double spend: duplicate input")
            ids.add(item.id)
            for prior in spent_by_id.get(item.id, ()):
                current_root = getattr(txn, "_identity_root", None)
                prior_root = getattr(prior, "_identity_root", None)
                if (
                    isinstance(current_root, str)
                    and current_root
                    and isinstance(prior_root, str)
                    and prior_root
                ):
                    if current_root == prior_root:
                        raise InvalidTransactionException("double spend in block")
                    continue  # pragma: no cover - py3.9 omits continue line event
                try:
                    conflict = (
                        txn.public_key == prior.public_key
                        or await KeyEventLog.kel_spend_conflict(
                            txn.public_key,
                            prior.public_key,
                            inception_a=getattr(txn, "inception_public_key_hash", None),
                            inception_b=getattr(prior, "inception_public_key_hash", None),
                            onchain_only=True,
                        )
                    )
                except Exception as exc:
                    raise InvalidTransactionException(
                        "Cannot rule out a KEL double spend"
                    ) from exc
                if conflict:
                    raise InvalidTransactionException("double spend in block")

        # A rejected candidate must not reserve any of its other inputs.
        for input_id in ids:
            spent_by_id.setdefault(input_id, []).append(txn)

    @staticmethod
    async def validate_transactions(
        block, txns, transaction_objs, used_sigs, used_inputs, index, xtime
    ):
        # SHOULD ONLY EVER BE USED FOR BLOCK GENERATION,
        # NEVER FOR BLOCK VALIDATION
        # (since mempool state is not relevant for validation and
        # can be manipulated by attackers to cause valid transactions to be rejected)
        config = Config()
        used_inputs_by_id = {}
        for (input_id, _), prior in used_inputs.items():
            used_inputs_by_id.setdefault(input_id, []).append(prior)
        # Use a minimal block proxy so Transaction.verify() calls
        # has_key_event_log(block=proxy, mempool=False), mirroring Block.verify()'s
        # on-chain-only check.  Transactions whose KEL parent is only in the mempool
        # (not on-chain and not in txns) will raise
        # KELExceptionPreviousKeyHashReferenceMissing, which is caught below as a
        # transient skip — keeping the txn in the mempool for the next block cycle.
        # This prevents the block factory from embedding a transaction that
        # Block.verify() will later reject, which would silently drop a winning block.
        if index >= CHAIN.ALLOW_SAME_BLOCK_SPENDING_FORK:
            items_indexed = {x.transaction_signature: x for x in txns}
            for txn in txns:
                for input_item in txn.inputs:
                    if input_item.id in items_indexed:
                        input_item.input_txn = items_indexed[input_item.id]
                        items_indexed[input_item.id].spent_in_txn = txn

        # Track takedown targets seen so far in this block to enforce the
        # one-takedown-per-transaction rule at block-generation time.
        seen_takedown_targets: set = set()
        if index >= CHAIN.CONTENT_TAKEDOWN_FORK:
            from yadacoin.core.contenttakedown import (
                ContentTakedownAnnouncement as _CTA,
            )

            for txn in txns[:]:
                if not isinstance(txn.relationship, _CTA):
                    continue
                target_id = txn.relationship.transaction_id
                # Also reject if a takedown for this target is already on-chain.
                already_onchain = await config.mongo.async_db.blocks.find_one(
                    {
                        "transactions.relationship.content_takedown.transaction_id": target_id
                    },
                    {"_id": 1},
                )
                if target_id in seen_takedown_targets or already_onchain:
                    config.app_log.info(
                        f"Duplicate content takedown for {target_id!r} removed from block candidate."
                    )
                    txns.remove(txn)
                    continue
                seen_takedown_targets.add(target_id)

        for transaction_obj in txns[:]:
            try:
                if transaction_obj.transaction_signature in used_sigs:
                    raise InvalidTransactionException(
                        "duplicate transaction found and removed"
                    )
                check_max_inputs = False
                if index > CHAIN.CHECK_MAX_INPUTS_FORK:
                    check_max_inputs = True

                check_masternode_fee = False
                if index >= CHAIN.CHECK_MASTERNODE_FEE_FORK:
                    check_masternode_fee = True

                check_kel = False
                if index >= CHAIN.CHECK_KEL_FORK:
                    check_kel = True

                check_dynamic_nodes = False
                if index >= CHAIN.DYNAMIC_NODES_FORK:
                    check_dynamic_nodes = True

                check_content_takedown = index >= CHAIN.CONTENT_TAKEDOWN_FORK
                check_branch_announcement = index >= CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK
                check_credential_announcement = (
                    index >= CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK
                )
                check_multi_rotation = index >= CHAIN.KEL_MULTI_ROTATION_FORK

                await transaction_obj.verify(
                    check_max_inputs=check_max_inputs,
                    check_masternode_fee=check_masternode_fee,
                    check_kel=check_kel,
                    check_dynamic_nodes=check_dynamic_nodes,
                    check_content_takedown=check_content_takedown,
                    check_branch_announcement=check_branch_announcement,
                    check_credential_announcement=check_credential_announcement,
                    check_multi_rotation=check_multi_rotation,
                    block=block,
                    mempool=False,
                    batch_txns=txns,
                )
                # KEL chain assembly is done in select_kel_chains_for_block
                # before this loop.  Do not re-run KeyEventLog.init_async
                # (9-scenario) during generate.
                for output in transaction_obj.outputs:
                    if not config.address_is_valid(output.to):
                        raise TransactionAddressInvalidException(
                            "Output address is invalid"
                        )
                used_sigs.append(transaction_obj.transaction_signature)
            except (KELExceptionPreviousKeyHashReferenceMissing,) as e:
                # Transient: KEL inception not yet on-chain/in mempool; skip this
                # txn for this block cycle but leave it in the mempool for next time.
                # Remove from txns so it cannot act as a phantom batch_txns sibling
                # for any subsequent transaction in this same validation pass.
                config.app_log.warning(
                    f"validate_transactions transient KEL skip: {e} | txn={transaction_obj.transaction_signature}"
                )
                linked_group = Block.find_kel_linked_group(transaction_obj, txns)
                for linked_txn in linked_group:
                    if (
                        linked_txn is not transaction_obj
                        and Block._protect_template_kel_cascade(
                            transaction_obj, linked_txn
                        )
                    ):
                        continue
                    if linked_txn.coinbase:
                        config.app_log.warning(
                            f"validate_transactions transient KEL skip: linked coinbase txn removed from block: {linked_txn.transaction_signature}"
                        )
                    if linked_txn in txns:
                        txns.remove(linked_txn)

                    if linked_txn in transaction_objs:
                        transaction_objs.remove(linked_txn)

                    if linked_txn is not transaction_obj:
                        config.app_log.info(
                            f"KEL cascade: linked txn removed from block: "
                            f"{linked_txn.transaction_signature}"
                        )
                if transaction_obj in txns:
                    txns.remove(transaction_obj)

                if transaction_obj in transaction_objs:
                    transaction_objs.remove(transaction_obj)
                continue
            except Exception as e:
                await Transaction.handle_exception(e, transaction_obj)
                # Remove from txns so subsequent transactions cannot use this
                # failed transaction as a phantom batch_txns sibling. Also
                # cascade to every other txn transitively KEL-linked to it
                # via the prerotated_key_hash/twice_prerotated_key_hash
                # double-commitment chain — peer-branch bridges and
                # multi-step re-anchor triplets can link more than a single
                # unconfirmed/confirming pair now, so one failing entry can
                # orphan an arbitrarily long chain of siblings, not just one.
                linked_group = Block.find_kel_linked_group(transaction_obj, txns)
                for linked_txn in linked_group:
                    if (
                        linked_txn is not transaction_obj
                        and Block._protect_template_kel_cascade(
                            transaction_obj, linked_txn
                        )
                    ):
                        continue
                    if linked_txn.coinbase:
                        config.app_log.warning(
                            f"validate_transactions permanent KEL skip: linked coinbase txn removed from block: {linked_txn.transaction_signature}"
                        )
                    if linked_txn in txns:
                        txns.remove(linked_txn)

                    if linked_txn in transaction_objs:
                        transaction_objs.remove(linked_txn)

                    if linked_txn is not transaction_obj:
                        config.app_log.info(
                            f"KEL cascade: linked txn removed from block: "
                            f"{linked_txn.transaction_signature}"
                        )
                        await config.mongo.async_db.miner_transactions.delete_one(
                            {"id": linked_txn.transaction_signature}
                        )
                if (
                    transaction_obj.spent_in_txn
                    and transaction_obj.spent_in_txn in transaction_objs
                ):
                    transaction_objs.remove(transaction_obj.spent_in_txn)
                if transaction_obj.spent_in_txn in txns:
                    txns.remove(transaction_obj.spent_in_txn)
                await config.mongo.async_db.miner_transactions.delete_one(
                    {"id": transaction_obj.transaction_signature}
                )
                continue
            try:
                if int(index) > CHAIN.CHECK_TIME_FROM and (
                    int(transaction_obj.time) > int(xtime) + CHAIN.TIME_TOLERANCE
                ):
                    await config.mongo.async_db.miner_transactions.delete_many(
                        {"id": transaction_obj.transaction_signature}
                    )
                    raise InvalidTransactionException(
                        "Block embeds txn too far in the future {} {}".format(
                            xtime, transaction_obj.time
                        )
                    )

                if transaction_obj.inputs:
                    input_ids = [x.id for x in transaction_obj.inputs]
                    if any((uid, transaction_obj.public_key) in used_inputs for uid in input_ids):
                        raise InvalidTransactionException("double spend in block")
                    # The tree verifier already checked the candidate's chain view.
                    is_input_spent = index < CHAIN.KEL_TREE_SPENDING_FORK and await config.BU.is_input_spent(
                        input_ids,
                        transaction_obj.public_key,
                        spender_inception=getattr(
                            transaction_obj, "inception_public_key_hash", None
                        ),
                    )
                    if is_input_spent:
                        if transaction_obj.public_key == config.public_key:
                            # Silently discard this node's own duplicate transaction —
                            # inputs are already confirmed on-chain (e.g. a reorg caused
                            # a second payout to be created while the first was rolling
                            # back). The original payout succeeded; recording a failure
                            # here produces a false negative in the payout UI.
                            await config.mongo.async_db.miner_transactions.delete_many(
                                {"id": transaction_obj.transaction_signature}
                            )
                            if transaction_obj in txns:
                                txns.remove(transaction_obj)
                            continue
                        raise InvalidTransactionException(
                            f"Transaction has inputs already spent: {transaction_obj.transaction_signature}"
                        )
                    await Block.record_input_spends(transaction_obj, used_inputs_by_id)
                    for input_id in input_ids:
                        used_inputs[(input_id, transaction_obj.public_key)] = transaction_obj

            except Exception as e:
                await Transaction.handle_exception(e, transaction_obj)
                continue

            transaction_objs.append(transaction_obj)

    def header_public_key(self):
        if int(self.index) < CHAIN.KEL_MULTI_ROTATION_FORK:
            return self.public_key
        public_key = str(self.public_key or "")
        try:
            raw = bytes.fromhex(public_key)
        except (TypeError, ValueError):
            raw = public_key.encode("utf-8")
        digest = hashlib.sha256(
            b"yadacoin/pq-block-header/v1" + raw
        ).hexdigest()
        return "00" + digest

    def generate_header(self):
        if int(self.version) < 3:
            return (
                str(self.version)
                + str(self.time)
                + self.header_public_key()
                + str(self.index)
                + self.prev_hash
                + "{nonce}"
                + str(self.special_min)
                + str(self.target)
                + self.merkle_root
            )
        else:
            # version 3 block do not contain special_min anymore and have target as 64 hex string
            # print("target", block.target)
            # TODO: somewhere, target is calc with a / and result is float instead of int.
            return (
                str(self.version)
                + str(self.time)
                + self.header_public_key()
                + str(self.index)
                + self.prev_hash
                + "{nonce}"
                + hex(int(self.target))[2:].rjust(64, "0")
                + self.merkle_root
            )

    def set_merkle_root(self, txn_hashes):
        self.merkle_root = self.get_merkle_root(txn_hashes)

    def get_merkle_root(self, txn_hashes):
        hashes = []
        for i in range(0, len(txn_hashes), 2):
            txn1 = txn_hashes[i]
            try:
                txn2 = txn_hashes[i + 1]
            except IndexError:
                txn2 = ""
            hashes.append(hashlib.sha256((txn1 + txn2).encode("utf-8")).digest().hex())
        if len(hashes) > 1:
            return self.get_merkle_root(hashes)
        else:
            return hashes[0]

    @staticmethod
    def _coerce_target(value):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and value:
            return int(value, 16)
        raise TypeError("int() can't convert non-string with explicit base")

    @classmethod
    async def from_dict(cls, block):
        if isinstance(block, Block):
            return block
        raw_target = block.get("target")
        target = cls._coerce_target(raw_target)
        raw_special = block.get("special_target", 0)
        if raw_special == 0:
            raw_special = raw_target
        special_target = cls._coerce_target(raw_special)

        return await cls.init_async(
            version=block.get("version"),
            block_time=block.get("time"),
            block_index=block.get("index"),
            public_key=block.get("public_key"),
            prev_hash=block.get("prevHash"),
            nonce=block.get("nonce"),
            block_hash=block.get("hash"),
            transactions=block.get("transactions"),
            merkle_root=block.get("merkleRoot"),
            signature=block.get("id"),
            special_min=block.get("special_min"),
            header=block.get("header", ""),
            target=target,
            special_target=special_target,
        )

    @classmethod
    async def from_json(cls, block_json):
        return await cls.from_dict(json.loads(block_json))

    def get_coinbase(self):
        for txn in self.transactions:
            if Block.is_coinbase(self, txn):
                return txn

    @staticmethod
    def is_coinbase(block, txn):
        try:
            public = bytes.fromhex(block.public_key)
            if len(public) == 1952:
                from yadacoin.core.pqaddress import encode_pq_address

                block_address = encode_pq_address(public)
            else:
                block_address = str(P2PKHBitcoinAddress.from_pubkey(public))
        except Exception:
            return False
        output_tos = [x.to for x in txn.outputs]
        prerotated = getattr(txn, "prerotated_key_hash", None) or ""
        return (
            block.public_key == txn.public_key
            and len(txn.inputs) == 0
            and (
                block_address in output_tos or (prerotated and prerotated in output_tos)
            )
        )

    @staticmethod
    def coinbase_version_allowed(index, coinbase):
        if int(index) < CHAIN.KEL_MULTI_ROTATION_FORK:
            return True
        return int(getattr(coinbase, "version", 0) or 0) == (
            CHAIN.MULTI_ROTATION_TXN_VERSION
        )

    async def generate_hash_from_header(self, height, header, nonce):
        if not hasattr(Block, "pyrx"):
            Block.pyrx = pyrx.PyRX()
        seed_hash = binascii.unhexlify(
            "4181a493b397a733b083639334bc32b407915b9a82b7917ac361816f0a1f5d4d"
        )  # sha256(yadacoin65000)
        if height >= CHAIN.BLOCK_V5_FORK:
            bh = Block.pyrx.get_rx_hash(
                header.encode().replace(b"{nonce}", binascii.unhexlify(nonce)),
                seed_hash,
                height,
            )
            hh = binascii.hexlify(bh).decode()
            return hh
        elif height >= CHAIN.RANDOMX_FORK:
            header = header.format(nonce=nonce)
            bh = Block.pyrx.get_rx_hash(header, seed_hash, height)
            hh = binascii.hexlify(bh).decode()
            return hh
        else:
            header = header.format(nonce=nonce)
            return (
                hashlib.sha256(hashlib.sha256(header.encode("utf-8")).digest())
                .digest()[::-1]
                .hex()
            )

    async def verify(self, extra_blocks=None):
        previous = getcontext().prec
        try:
            return await self._verify(extra_blocks)
        finally:
            getcontext().prec = previous

    async def _verify(self, extra_blocks=None):
        if extra_blocks is None:
            extra_blocks = []
        getcontext().prec = 8
        if int(self.version) != int(CHAIN.get_version_for_height(self.index)):
            raise Exception(
                "Wrong version for block height",
                self.version,
                CHAIN.get_version_for_height(self.index),
            )

        # Validate block does not exceed 1000 transactions (post dynamic-nodes fork only)
        if self.index >= CHAIN.DYNAMIC_NODES_FORK and len(self.transactions) > 1000:
            raise Exception(
                f"Block contains {len(self.transactions)} transactions, maximum is 1000"
            )

        if CHAIN.v8_precommitments_required(self.index):
            for txn in self.transactions:
                if (
                    getattr(txn, "version", None)
                    == CHAIN.MULTI_ROTATION_TXN_VERSION
                    and not (
                        getattr(txn, "public_key_hash", None)
                        and getattr(txn, "prerotated_key_hash", None)
                        and getattr(txn, "twice_prerotated_key_hash", None)
                    )
                ):
                    raise Exception(
                        "Version 8 transaction requires non-empty precommitment fields"
                    )
        if self.index >= CHAIN.KEL_TREE_SPENDING_FORK:
            for txn in self.transactions:
                txn.coinbase = Block.is_coinbase(self, txn)
        coinbase_count = sum(1 for t in self.transactions if t.coinbase)
        if coinbase_count != 1:
            raise Exception(
                f"Block must contain exactly one coinbase transaction, found {coinbase_count}"
            )
        coinbase = self.get_coinbase()
        if (
            coinbase is not None
            and not self.coinbase_version_allowed(  # pragma: no cover
                self.index, coinbase
            )
        ):
            raise Exception(
                "Only version 8 coinbase transactions are allowed at/after activation"
            )

        if int(self.index) >= CHAIN.KEL_UNIQUE_SLOT_FORK:
            duplicate_roots = Block.duplicate_kel_root_slot(self.transactions)
            if duplicate_roots is not None:
                raise Exception(
                    "Block contains two KEL roots for one key event slot: "
                    f"{duplicate_roots[0].transaction_signature} and "
                    f"{duplicate_roots[1].transaction_signature}"
                )

        txns = self.get_transaction_hashes()
        verify_merkle_root = self.get_merkle_root(txns)
        if verify_merkle_root != self.merkle_root:
            raise Exception("Invalid block merkle root")

        header = self.generate_header()
        hashtest = await self.generate_hash_from_header(
            self.index, header, str(self.nonce)
        )
        if self.hash != hashtest:
            getLogger("tornado.application").warning(
                "Verify error hashtest {} header {} nonce {}".format(
                    hashtest, header, self.nonce
                )
            )
            raise Exception("Invalid block hash")

        public_key_bytes = bytes.fromhex(self.public_key)
        if (  # pragma: no cover - live regnet covers v8 block verification
            int(self.index) >= CHAIN.KEL_MULTI_ROTATION_FORK
            and len(public_key_bytes) == 1952
        ):
            from yadacoin.core.pqaddress import encode_pq_address

            address = encode_pq_address(public_key_bytes)
        else:
            address = str(P2PKHBitcoinAddress.from_pubkey(public_key_bytes))
        self.verify_signature(address)

        for txn in self.transactions:
            if hasattr(txn, "_require_pq_commitments_allowed"):
                txn._require_pq_commitments_allowed(int(self.index))

        if self.index >= CHAIN.PQ_SIGNATURE_FORK:  # pragma: no cover - live regnet
            for txn in self.transactions:
                if txn.requires_pq_signature():
                    try:
                        txn_pq_raw = bytes.fromhex(txn.public_key or "")
                    except (TypeError, ValueError):
                        txn_pq_raw = b""
                    if len(txn_pq_raw) == 1952:
                        expected_pq = txn_pq_raw
                    else:
                        expected_pq = await txn.pq_committed_public_key(
                            batch_txns=self.transactions,
                            block=self,
                        )
                    if expected_pq is None:
                        raise Exception(
                            "KEL transaction has no ML-DSA public key"
                        )
                    txn_public_bytes = bytes.fromhex(txn.public_key)
                    if (
                        getattr(txn, "version", None)
                        == CHAIN.MULTI_ROTATION_TXN_VERSION
                        and len(txn_public_bytes) == 1952
                    ):
                        from yadacoin.core.pqaddress import encode_pq_address

                        _tx_address = encode_pq_address(txn_public_bytes)
                    else:
                        _tx_address = str(
                            P2PKHBitcoinAddress.from_pubkey(txn_public_bytes)
                        )
                    txn.verify_signature(
                        _tx_address,
                        hash_value=txn.hash,
                        require_pq=True,
                        expected_pq_public=expected_pq,
                    )

        if self.index >= CHAIN.ALLOW_SAME_BLOCK_SPENDING_FORK:
            items_indexed = {x.transaction_signature: x for x in self.transactions}
            for txn in self.transactions:
                for input_item in txn.inputs:
                    if input_item.id in items_indexed:
                        input_item.input_txn = items_indexed[input_item.id]
                        items_indexed[input_item.id].spent_in_txn = txn

        # verify reward
        coinbase_sum = 0
        fee_sum = 0
        masternode_fee_sum = 0.0
        masternode_sums = {}
        for txn in self.transactions:
            if int(self.index) >= CHAIN.TXN_V3_FORK and int(txn.version) < 3:
                raise Exception(
                    "block contains transaction with version too old for this height"
                )

            if self.index >= CHAIN.SMART_CONTRACT_REMOVAL_FORK:
                if (
                    isinstance(txn.relationship, dict)
                    and "smart_contract" in txn.relationship
                ):
                    raise Exception(
                        "smart contract transactions are not allowed after SMART_CONTRACT_REMOVAL_FORK"
                    )
                if await txn.contract_generated:
                    raise Exception(
                        "contract-generated transactions are not allowed after SMART_CONTRACT_REMOVAL_FORK"
                    )

            if int(self.index) > CHAIN.CHECK_TIME_FROM and (
                int(txn.time) > int(self.time) + CHAIN.TIME_TOLERANCE
            ):
                pass  # enforced in validate_transactions; verify() is also called by block_factory on its own in-progress block

            if self.index >= CHAIN.CHECK_KEL_FORK:
                # check if this transaction public key is listed in any KEL
                # if it is, check if it's a valid key event

                # KEL may only advance by the direct next hop of the current
                # tip.  A parent already has a child ⇒ this entry is a second
                # extension (fork / gap under corrupt history) and must be
                # rejected.  Skips are never valid chain motion.  Full pre/twice
                # alignment for non-coinbase stays in KeyEventLog; coinbase
                # gets explicit parent link checks here.
                #
                # Parent resolution must include same-block siblings and
                # extra_blocks (sync batch): during integrate, prior blocks in
                # the batch are not yet in Mongo, so a Mongo-only lookup false-
                # negatives "no parent" on valid continuous chains.
                if txn.are_kel_fields_populated() and txn.prev_public_key_hash:
                    prev_pkh = txn.prev_public_key_hash
                    parent_fields = None  # dict with pkh/pre/twice

                    def _fields_from_txn_obj(t):
                        return {
                            "public_key_hash": getattr(t, "public_key_hash", None)
                            or "",
                            "prerotated_key_hash": getattr(
                                t, "prerotated_key_hash", None
                            )
                            or "",
                            "twice_prerotated_key_hash": getattr(
                                t, "twice_prerotated_key_hash", None
                            )
                            or "",
                            "transaction_signature": getattr(
                                t, "transaction_signature", None
                            ),
                            "relationship": getattr(t, "relationship", None),
                        }

                    # 1) Same-block sibling parent
                    for s in self.transactions:
                        if s.transaction_signature == txn.transaction_signature:
                            continue
                        if getattr(s, "public_key_hash", None) == prev_pkh:
                            parent_fields = _fields_from_txn_obj(s)
                            break

                    # 2) Prior blocks in this verify batch (not yet persisted)
                    if parent_fields is None and extra_blocks:
                        for eb in extra_blocks:
                            eb_idx = getattr(eb, "index", None)
                            if eb_idx is not None and eb_idx >= self.index:
                                continue
                            for s in getattr(eb, "transactions", []) or []:
                                if getattr(s, "public_key_hash", None) == prev_pkh:
                                    parent_fields = _fields_from_txn_obj(s)
                                    break
                            if parent_fields is not None:
                                break

                    # Heights covered by the inbound fork are replaced; do not
                    # treat local content at those indices as the live KEL.
                    fork_indices = set()
                    for eb in extra_blocks or []:
                        eb_idx = getattr(eb, "index", None)
                        if eb_idx is not None:
                            fork_indices.add(int(eb_idx))

                    # 3) Confirmed chain in Mongo (skip fork-replaced heights)
                    if parent_fields is None:
                        parent_cursor = self.config.mongo.async_db.blocks.find(
                            {
                                "index": {"$lt": self.index},
                                "$or": mongo_field_clauses(
                                    "transactions", "public_key_hash", prev_pkh
                                ),
                            },
                            {
                                "index": 1,
                                "transactions": {
                                    "$elemMatch": {
                                        "$or": mongo_field_clauses(
                                            "", "public_key_hash", prev_pkh
                                        )
                                    }
                                },
                            },
                        )
                        async for parent_doc in parent_cursor:
                            pidx = parent_doc.get("index")
                            if pidx is not None and int(pidx) in fork_indices:
                                continue
                            if parent_doc.get("transactions"):
                                pt = parent_doc["transactions"][0]
                                matched = document_kel_fields(
                                    pt, prev_pkh
                                ) or document_kel_fields(pt)
                                parent_fields = {
                                    "public_key_hash": matched["public_key_hash"],
                                    "prerotated_key_hash": matched[
                                        "prerotated_key_hash"
                                    ],
                                    "twice_prerotated_key_hash": matched[
                                        "twice_prerotated_key_hash"
                                    ],
                                    "transaction_signature": pt.get("id"),
                                    "relationship": pt.get("relationship"),
                                }
                                break

                    if parent_fields is not None:
                        if txn.coinbase:
                            if (
                                parent_fields["prerotated_key_hash"]
                                != txn.public_key_hash
                            ):
                                raise Exception(
                                    "Coinbase skips or jumps KEL tip: parent "
                                    f"{prev_pkh} prerotated "
                                    f"{parent_fields['prerotated_key_hash']} != "
                                    f"coinbase public_key_hash {txn.public_key_hash}"
                                )
                            if (
                                parent_fields["twice_prerotated_key_hash"]
                                and parent_fields["twice_prerotated_key_hash"]
                                != txn.prerotated_key_hash
                            ):
                                raise Exception(
                                    "Coinbase KEL hash-link broken: parent "
                                    f"twice_prerotated "
                                    f"{parent_fields['twice_prerotated_key_hash']} "
                                    f"!= coinbase prerotated {txn.prerotated_key_hash}"
                                )
                        # Parent may have at most one direct child.  Direct means
                        # prev == parent.pkh or pkh == parent.pre.  Do not treat
                        # the same-block confirming hop (prev == this.pkh) as a
                        # second child of parent — that is the legal U→C pair.
                        parent_pre = parent_fields["prerotated_key_hash"]
                        parent_pkh = parent_fields["public_key_hash"] or prev_pkh
                        self_sig = txn.transaction_signature

                        branch_pkh, branch_next = _branch_commit_pair(
                            parent_fields.get("relationship")
                        )
                        is_branch = bool(
                            branch_pkh
                            and branch_pkh == txn.public_key_hash
                            and branch_next == txn.prerotated_key_hash
                            and self.index >= CHAIN.KEL_TREE_SPENDING_FORK
                        )

                        def _is_direct_child_of_parent(t):
                            if getattr(t, "transaction_signature", None) == self_sig:
                                return False
                            t_pkh = getattr(t, "public_key_hash", None) or ""
                            t_prev = getattr(t, "prev_public_key_hash", None) or ""
                            if t_prev == parent_pkh:
                                return True
                            if parent_pre and t_pkh == parent_pre:
                                return True
                            return False

                        already_extended = False
                        for s in self.transactions:
                            if _is_direct_child_of_parent(s):
                                already_extended = True
                                break
                        if not already_extended and extra_blocks:
                            for eb in extra_blocks:
                                eb_idx = getattr(eb, "index", None)
                                if eb_idx is not None and eb_idx >= self.index:
                                    continue
                                for s in getattr(eb, "transactions", []) or []:
                                    if _is_direct_child_of_parent(s):
                                        already_extended = True
                                        break
                                if already_extended:
                                    break
                        if not already_extended:
                            child_or = mongo_field_clauses(
                                "transactions", "prev_public_key_hash", parent_pkh
                            )
                            if parent_pre:
                                child_or.extend(
                                    mongo_field_clauses(
                                        "transactions", "public_key_hash", parent_pre
                                    )
                                )
                            child_cursor = self.config.mongo.async_db.blocks.find(
                                {
                                    "index": {"$lt": self.index},
                                    "$or": child_or,
                                },
                                {"index": 1, "transactions": 1},
                            )
                            async for child_doc in child_cursor:
                                cidx = child_doc.get("index")
                                if cidx is not None and int(cidx) in fork_indices:
                                    continue
                                # Confirm a real direct child txn (not self).
                                for ct in child_doc.get("transactions") or []:
                                    if not isinstance(ct, dict):
                                        continue
                                    if self_sig and ct.get("id") == self_sig:
                                        continue
                                    t_pkh = (
                                        document_kel_field(ct, "public_key_hash") or ""
                                    )
                                    t_prev = (
                                        document_kel_field(ct, "prev_public_key_hash")
                                        or ""
                                    )
                                    if t_prev == parent_pkh or (
                                        parent_pre and t_pkh == parent_pre
                                    ):
                                        already_extended = True
                                        break
                                if already_extended:
                                    break
                        if already_extended and not is_branch:
                            raise Exception(
                                "KEL parent is not tip (second extension rejected): "
                                f"parent {prev_pkh} already extended"
                            )
                    elif txn.coinbase:
                        raise Exception(
                            "Coinbase prev_public_key_hash has no on-chain parent "
                            f"KEL entry: {prev_pkh}"
                        )

                if self.index >= CHAIN.CHECK_KEL_SPENDS_ENTIRELY_FORK:
                    await txn.verify_kel_output_rules(block=self)
                elif txn.are_kel_fields_populated():
                    if txn.public_key_hash in [output.to for output in txn.outputs]:
                        raise DoesNotSpendEntirelyToPrerotatedKeyHashException(
                            "Key event transactions must spent entire remaining balance to prerotated_key_hash."
                        )

                has_kel = await txn.has_key_event_log(block=self)
                if has_kel and not txn.are_kel_fields_populated():
                    raise KeyEventFieldsNotPopulatedException(
                        "Transaction has a KEL but key event fields are not populated."
                    )
                if not has_kel and txn.prev_public_key_hash:
                    # The parent KEL entry may live in a sibling transaction
                    # of this same in-progress block (common when an inception
                    # and its first rotation are mined together, or when a
                    # batch of rotations queue up in the mempool).  Treat the
                    # presence of a sibling whose prerotated_key_hash or
                    # twice_prerotated_key_hash matches this txn's address as
                    # a valid KEL ancestor so that block generation does not
                    # fatally exit on transient mempool ordering.
                    for sibling in self.transactions:
                        if sibling.transaction_signature == txn.transaction_signature:
                            continue
                        sibling_rel = getattr(sibling, "relationship", None)
                        if (
                            sibling.prerotated_key_hash == txn.public_key_hash
                            or sibling.twice_prerotated_key_hash == txn.public_key_hash
                            or (
                                isinstance(sibling_rel, BranchAnnouncement)
                                and txn.public_key_hash
                                in (
                                    sibling_rel.prerotated_key_hash,
                                    sibling_rel.twice_prerotated_key_hash,
                                )
                            )
                        ):
                            has_kel = True
                            break
                    if extra_blocks and not has_kel:
                        for extra_block in extra_blocks:
                            if (
                                getattr(extra_block, "index", None) is not None
                                and extra_block.index > self.index
                            ):
                                continue
                            for sibling in extra_block.transactions:
                                if (
                                    sibling.transaction_signature
                                    == txn.transaction_signature
                                ):
                                    continue
                                sibling_rel = getattr(sibling, "relationship", None)
                                if (
                                    sibling.prerotated_key_hash == txn.public_key_hash
                                    or sibling.twice_prerotated_key_hash
                                    == txn.public_key_hash
                                    or (
                                        isinstance(sibling_rel, BranchAnnouncement)
                                        and txn.public_key_hash
                                        in (
                                            sibling_rel.prerotated_key_hash,
                                            sibling_rel.twice_prerotated_key_hash,
                                        )
                                    )
                                ):
                                    has_kel = True
                                    break
                            if has_kel:
                                break

                if has_kel:
                    kel_hash_collection = await KELHashCollection.init_async(
                        self, verify_only=True
                    )
                    txn_key_event = KeyEvent(txn, status=KeyEventChainStatus.MEMPOOL)
                    await txn_key_event.verify(
                        batch_txns=self.transactions,
                        block_index=self.index,
                        extra_blocks=extra_blocks,
                    )
                    await KeyEventLog.init_async(
                        txn_key_event,
                        kel_hash_collection,
                        block_index=self.index,
                        batch_txns=self.transactions,
                        use_mempool=False,
                        extra_blocks=extra_blocks,
                    )
                elif isinstance(txn.relationship, (RecoveryProof, RecoveryTransition)):
                    # A recovers-inception is signed by a brand-new K_0 whose signing
                    # key has no prior KEL — has_key_event_log returns False and the
                    # sibling-match heuristic also finds nothing.  But it carries
                    # prev_public_key_hash pointing at the lost KEL's tip and embeds
                    # the Schnorr proof that authorises the delegation.  Route it
                    # through the same pipeline; KeyEventLog.init_async has its own
                    # recovers short-circuit that calls verify_recovery_inception().
                    kel_hash_collection = await KELHashCollection.init_async(
                        self, verify_only=True
                    )
                    txn_key_event = KeyEvent(txn, status=KeyEventChainStatus.MEMPOOL)
                    await txn_key_event.verify(
                        batch_txns=self.transactions, block_index=self.index
                    )
                    await KeyEventLog.init_async(
                        txn_key_event,
                        kel_hash_collection,
                        block_index=self.index,
                        batch_txns=self.transactions,
                        use_mempool=False,
                        extra_blocks=extra_blocks,
                    )
                elif txn.prev_public_key_hash:
                    raise KELExceptionPreviousKeyHashReferenceMissing(
                        f"Key event claims to have a key event log by specifying prev_public_key_hash, but no key event log found. ({txn.prev_public_key_hash})"
                    )

            if self.index >= CHAIN.KEL_TREE_SPENDING_FORK:
                _coinbase_add, _fee_add = _tree_value_totals(txn)
                coinbase_sum += _coinbase_add
                fee_sum += _fee_add
            elif txn.coinbase:
                if self.index >= CHAIN.PAY_MASTER_NODES_FORK:
                    # Miner share may be paid to the block public_key address
                    # and/or the coinbase KEL prerotated_key_hash (KEL rotation
                    # pays to the next key while the block is still signed by
                    # the current key).  Count either as miner share so the
                    # 90/10 split verifies.  All other coinbase outputs count
                    # as masternode payments; fee/reward totals are still
                    # enforced below.
                    miner_targets = {address}
                    if txn.prerotated_key_hash:
                        miner_targets.add(txn.prerotated_key_hash)
                    for output in txn.outputs:
                        if float(output.value) < 0:
                            raise Exception("Coinbase output value cannot be negative")
                        if output.to in miner_targets:
                            coinbase_sum += float(output.value)
                        else:
                            if output.to not in masternode_sums:
                                masternode_sums[output.to] = 0
                            masternode_sums[output.to] += output.value
                else:
                    for output in txn.outputs:
                        if float(output.value) < 0:
                            raise Exception("Coinbase output value cannot be negative")
                        coinbase_sum += float(output.value)
            elif await txn.contract_generated:
                if self.index >= CHAIN.TXN_V3_FORK_CHECK_MINER_SIGNATURE:
                    result = verify_signature(
                        base64.b64decode(txn.miner_signature),
                        hashlib.sha256(txn.transaction_signature.encode())
                        .hexdigest()
                        .encode(),
                        bytes.fromhex(self.public_key),
                    )
                    if not result:
                        raise Exception("block signature1 is invalid")
                    contract_txn = await txn.get_generating_contract()
                    await contract_txn.relationship.verify_generation(
                        self,
                        txn,
                        [
                            x
                            for x in self.transactions
                            if x.transaction_signature != txn.transaction_signature
                        ],
                    )
                fee_sum += float(txn.fee)
                if self.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK:
                    masternode_fee_sum += float(txn.masternode_fee)
            else:
                if not txn.inputs and any(float(o.value) > 0 for o in txn.outputs):
                    raise Exception(
                        "Non-coinbase transaction with no inputs and non-zero outputs is not allowed"
                    )
                fee_sum += float(txn.fee)
                if self.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK:
                    masternode_fee_sum += float(txn.masternode_fee)

            if (
                self.index >= CHAIN.XEGGEX_HACK_FORK
                and self.index < CHAIN.CHECK_KEL_FORK
            ) or (self.index >= CHAIN.XEGGEX_HACK_FORK_2):
                if (
                    txn.public_key
                    == "02fd3ad0e7a613672d9927336d511916e15c507a1fab225ed048579e9880f15fed"
                ):
                    raise XeggexAccountFrozenException("Xeggex wallet has been frozen.")

                for output in txn.outputs:
                    if output.to == "1Kh8tcPNxJsDH4KJx4TzLbqWwihDfhFpzj":
                        raise XeggexAccountFrozenException(
                            "Xeggex wallet has been frozen."
                        )

        reward = CHAIN.get_block_reward(self.index)

        if self.index >= CHAIN.KEL_TREE_SPENDING_FORK:
            if coinbase_sum != amount_units(reward) + fee_sum:
                raise TotalValueMismatchException("Coinbase must equal reward plus funded fees")
            return

        # if Decimal(str(fee_sum)[:10]) != Decimal(str(coinbase_sum)[:10]) - Decimal(str(reward)[:10]):
        """
        KO for block 13949
        0.02099999 50.021 50.0
        Integrate block error 1 ('Coinbase output total does not equal block reward + transaction fees', 0.020999999999999998, 0.021000000000000796)
        """

        if self.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK:
            masternode_sum = sum(x for x in masternode_sums.values())

            if quantize_eight(fee_sum + masternode_fee_sum) != quantize_eight(
                (coinbase_sum + masternode_sum) - reward
            ):
                if (
                    quantize_eight(coinbase_sum - fee_sum)
                    == quantize_eight(reward * 0.9)
                    and masternode_sum
                    == 0  # there was a bug where the block reward was still 90% for the miner even if no masternodes were present
                ):
                    return
                raise TotalValueMismatchException(
                    "Masternode output totals do not equal block reward + masternode transaction fees",
                    float(quantize_eight(fee_sum + masternode_fee_sum)),
                    float(quantize_eight((coinbase_sum + masternode_sum) - reward)),
                )

        elif self.index >= CHAIN.PAY_MASTER_NODES_FORK:
            masternode_sum = sum(x for x in masternode_sums.values())
            if quantize_eight(fee_sum) != quantize_eight(
                (coinbase_sum + masternode_sum) - reward
            ):
                raise TotalValueMismatchException(
                    "Coinbase output total does not equal block reward + transaction fees",
                    fee_sum,
                    (coinbase_sum - reward),
                )

        else:
            if quantize_eight(fee_sum) != quantize_eight(coinbase_sum - reward):
                raise TotalValueMismatchException(
                    "Coinbase output total does not equal block reward + transaction fees",
                    fee_sum,
                    (coinbase_sum - reward),
                )

    def sign_pq_block(self, private_key, public_key=None):
        """Sign the block hash with ML-DSA and set the block public key."""
        from yadacoin.core import pqcrypto as _pqc

        if getattr(self, "index", 0) < CHAIN.KEL_MULTI_ROTATION_FORK:
            raise Exception("PQ block signatures require the activation fork")
        public = (
            bytes(public_key)
            if public_key is not None
            else _pqc.mldsa_public_key_bytes(private_key)
        )
        self.public_key = public.hex()
        self.signature = _pqc.mldsa_sign(self.hash.encode("utf-8"), private_key)
        return self

    def verify_pq_block_signature(self):
        from yadacoin.core import pqcrypto as _pqc

        try:
            public = bytes.fromhex(self.public_key)
        except (TypeError, ValueError):
            return False
        return _pqc.mldsa_verify(self.signature, self.hash.encode("utf-8"), public)

    def verify_signature(self, address):
        from yadacoin.core import pqcrypto as _pqc

        if getattr(self, "index", 0) >= CHAIN.KEL_MULTI_ROTATION_FORK:
            if not self.verify_pq_block_signature():
                raise Exception("block signature1 is invalid")
            return

        if _pqc.is_hybrid_signature(self.signature):
            raise Exception(
                "hybrid block signatures are not allowed; use secp256k1 before "
                "the v8 fork and ML-DSA-65 at/after it"
            )
        if getattr(self, "index", 0) >= CHAIN.PQ_SIGNATURE_FORK:
            raise Exception("block signature is not post-quantum (PQ activation)")
        try:
            result = verify_signature(
                base64.b64decode(self.signature),
                self.hash.encode("utf-8"),
                bytes.fromhex(self.public_key),
            )
            if not result:
                raise Exception("block signature1 is invalid")
        except Exception:  # pragma: no cover
            try:
                result = VerifyMessage(
                    address,
                    BitcoinMessage(self.hash.encode("utf-8"), magic=""),
                    self.signature,
                )
                if not result:
                    raise
            except Exception:
                raise Exception("block signature2 is invalid")

    def get_transaction_hashes(self):
        """Returns a sorted list of tx hash, so the merkle root is constant across nodes"""
        return sorted([str(x.hash) for x in self.transactions], key=str.lower)

    async def _verify_legacy_save(self):
        await self.verify()
        try:
            await Block.ensure_kel_tags(self.transactions)
        except Exception as exc:
            raise Exception(
                "Block.save: ensure_kel_tags failed at height {}: {}".format(
                    self.index, exc
                )
            ) from exc
        used_block_inputs_by_id = {}
        for txn in self.transactions:
            if txn.inputs:
                await Block.record_input_spends(txn, used_block_inputs_by_id)
                is_input_spent = await yadacoin.core.config.CONFIG.BU.is_input_spent(
                    [x.id for x in txn.inputs],
                    txn.public_key,
                    spender_inception=getattr(txn, "inception_public_key_hash", None),
                )
                if is_input_spent:
                    raise Exception("double spend", [x.id for x in txn.inputs])

    async def save(self):
        if self.index >= CHAIN.KEL_TREE_SPENDING_FORK:
            from yadacoin.core.blockchain import Blockchain

            if not await Blockchain.test_block(self):
                raise InvalidTransactionException("Invalid block")
        else:
            await self._verify_legacy_save()
        res = await self.config.mongo.async_db.blocks.find_one(
            {"index": (int(self.index) - 1)}
        )
        if (res and res["hash"] == self.prev_hash) or self.index == 0:
            await self.config.mongo.async_db.blocks.replace_one(
                {"index": self.index}, self.to_dict(), upsert=True
            )
        else:
            raise Exception(
                "Block rejected: prev_hash {} does not match previous block hash {}".format(
                    self.prev_hash, res["hash"] if res else "no previous block found"
                )
            )

    def to_dict(self):
        try:
            return {
                "version": self.version,
                "time": int(self.time),
                "index": self.index,
                "public_key": self.public_key,
                "prevHash": self.prev_hash,
                "nonce": self.nonce,
                "transactions": [x.to_dict() for x in self.transactions],
                "hash": self.hash,
                "merkleRoot": self.merkle_root,
                "special_min": self.special_min,
                "target": hex(self.target)[2:].rjust(64, "0"),
                "special_target": hex(self.special_target)[2:].rjust(64, "0"),
                "header": self.header,
                "id": self.signature,
            }
        except Exception as e:
            print(e)
            print("target", self.target, "spec", self.special_target)

    def to_json(self):
        return json.dumps(self.to_dict(), indent=4)

    def in_the_future(self):
        """Tells wether the block is too far away in the future"""
        return int(self.time) > time.time() + CHAIN.TIME_TOLERANCE
