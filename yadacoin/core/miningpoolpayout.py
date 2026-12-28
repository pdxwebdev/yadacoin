"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

from logging import getLogger
from time import time
from yadacoin.core import pqcrypto as _pqcrypto

from bitcoin.wallet import P2PKHBitcoinAddress

from yadacoin.core.block import Block
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.transaction import NotEnoughMoneyException, Transaction


class NonMatchingDifficultyException(Exception):
    pass


class PartialPayoutException(Exception):
    pass


class PoolPayer(object):
    """Pool miner settlement.

    Payouts are **template-only**: settled inside a block the pool is mining.
    If the template loses, the payout never happened.  No mempool KEL
    rotation is created for payouts (that would race the mining U/C pair).
    """

    def __init__(self):
        self.config = Config()
        self.app_log = getLogger("tornado.application")

    def pool_inception_address(self):
        """Stable pool identity: P2PKH of the KEL inception public key."""
        inception = getattr(self.config, "inception", None)
        if inception is not None and getattr(inception, "public_key", None):
            return str(
                P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(inception.public_key))
            )
        return None

    def pool_pq_keypair(self):
        """Return ``(private_bytes, public_bytes)`` for the node ML-DSA key."""
        kel_manager = getattr(self.config, "kel_manager", None)
        get_pair = getattr(kel_manager, "node_pq_keypair", None)
        if not callable(get_pair):
            return None
        try:
            pair = get_pair()
        except Exception:
            return None
        try:
            priv, pub = pair
        except Exception:
            return None
        if isinstance(pub, str):
            try:
                pub = bytes.fromhex(pub)
            except ValueError:
                return None
        if not isinstance(pub, (bytes, bytearray)) or not pub:
            return None
        if isinstance(priv, str):
            try:
                priv = bytes.fromhex(priv)
            except ValueError:
                return None
        return priv, bytes(pub)

    def pool_pq_public_key(self):
        """Hex ML-DSA public key for this pool node, or None."""
        pair = self.pool_pq_keypair()
        if pair is not None:
            return pair[1].hex()
        fallback = getattr(self.config, "ml_dsa_public_key", None)
        if isinstance(fallback, (bytes, bytearray)):
            return bytes(fallback).hex()
        if isinstance(fallback, str) and fallback:
            try:
                bytes.fromhex(fallback)
            except ValueError:
                return None
            return fallback.lower()
        return None

    def pool_pq_address(self):
        """``yada1...`` address of this pool node's ML-DSA key, or None."""
        public_hex = self.pool_pq_public_key()
        if not public_hex:
            return None
        try:
            from yadacoin.core.pqaddress import encode_pq_address

            return encode_pq_address(bytes.fromhex(public_hex))
        except Exception:
            return None

    @staticmethod
    def _coinbase_version(coinbase):
        if coinbase is None:
            return None
        try:
            return int(getattr(coinbase, "version", None))
        except (TypeError, ValueError):
            return None

    def _is_v8_coinbase(self, coinbase):
        return self._coinbase_version(coinbase) == CHAIN.MULTI_ROTATION_TXN_VERSION

    def pool_reward_value(self, coinbase):
        """Pool self-output value on a coinbase (not masternode outs).

        V8 coinbases are plain ML-DSA transactions paying the node PQ address;
        legacy KEL coinbases tag the self-output with ``prerotated_key_hash``.
        """
        if not coinbase or not coinbase.outputs:
            return 0.0
        prerotated = getattr(coinbase, "prerotated_key_hash", None) or ""
        if self._is_v8_coinbase(coinbase):
            target = prerotated or self.pool_pq_address()
            if not target:
                return 0.0
            return sum(
                float(o.value)
                for o in coinbase.outputs
                if str(o.to) == target
            )
        if not prerotated:
            return 0.0
        return sum(float(o.value) for o in coinbase.outputs if str(o.to) == prerotated)

    def is_pool_won_coinbase(self, coinbase):
        """True when this coinbase is a pool win with reward value."""
        if not coinbase:
            return False
        if self._is_v8_coinbase(coinbase):
            pool_pub = self.pool_pq_public_key()
            pool_addr = self.pool_pq_address()
            pub = str(getattr(coinbase, "public_key", "")).lower()
            inc = str(getattr(coinbase, "inception_public_key_hash", "") or "")
            if pool_pub and pub == pool_pub:
                return self.pool_reward_value(coinbase) > 0
            if pool_addr and inc == pool_addr:
                return self.pool_reward_value(coinbase) > 0
            return False
        inception_addr = self.pool_inception_address()
        if not inception_addr:
            return False
        tagged = getattr(coinbase, "inception_public_key_hash", None) or ""
        if tagged != inception_addr:
            return False
        return self.pool_reward_value(coinbase) > 0

    async def already_used(self, txn, signer_public_key):
        """True if this coinbase is already spent by any same-KEL key.

        Pass the pool inception tag so tip keys that are not yet resolvable
        on-chain still conflict with prior same-KEL spends of this coinbase.
        """
        if not signer_public_key or not txn:
            return False
        if self._is_v8_coinbase(txn):
            inception = (
                getattr(txn, "inception_public_key_hash", None)
                or self.pool_pq_address()
            )
        else:
            inception = (
                getattr(txn, "inception_public_key_hash", None)
                or self.pool_inception_address()
            )
        return await self.config.BU.is_input_spent(
            txn.transaction_signature,
            signer_public_key,
            inc_mempool=False,
            spender_inception=inception,
        )

    async def get_same_kel_spent_coinbase_ids(self, coinbase_ids):
        """Return coinbase ids already spent on-chain.

        Legacy v7 coinbases are paid by template KEL U txns tagged with this
        pool's ``inception_public_key_hash``.  V8 coinbases are paid by plain
        v8 transactions with no KEL tag, so any v8 input spending the id counts.
        """
        inception_addr = self.pool_inception_address()
        pool_pq_pub = self.pool_pq_public_key()
        if (not inception_addr and not pool_pq_pub) or not coinbase_ids:
            return set()

        spent = set()
        ids = [cid for cid in coinbase_ids if cid]
        chunk_size = 500
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i : i + chunk_size]
            txn_clauses = []
            if inception_addr:
                txn_clauses.append(
                    {"transactions.inception_public_key_hash": inception_addr}
                )
            if pool_pq_pub:
                txn_clauses.append(
                    {"transactions.version": CHAIN.MULTI_ROTATION_TXN_VERSION}
                )
            txn_match = {"transactions.inputs.id": {"$in": chunk}}
            if len(txn_clauses) == 1:
                txn_match.update(txn_clauses[0])
            else:
                txn_match["$or"] = txn_clauses
            outer_clauses = []
            for clause in txn_clauses:
                stripped = {
                    k[len("transactions.") :]: v
                    for k, v in clause.items()
                    if k.startswith("transactions.")
                }
                stripped["inputs.id"] = {"$in": chunk}
                outer_clauses.append(
                    {"transactions": {"$elemMatch": stripped}}
                )
            outer_match = (
                outer_clauses[0]
                if len(outer_clauses) == 1
                else {"$or": outer_clauses}
            )
            cursor = self.config.mongo.async_db.blocks.aggregate(
                [
                    {"$match": outer_match},
                    {"$unwind": "$transactions"},
                    {"$match": txn_match},
                    {"$unwind": "$transactions.inputs"},
                    {"$match": {"transactions.inputs.id": {"$in": chunk}}},
                    {"$group": {"_id": "$transactions.inputs.id"}},
                ]
            )
            async for row in cursor:
                cid = row.get("_id")
                if cid:
                    spent.add(cid)
        return spent

    async def collect_settlement_batches(
        self, signer_public_key, exclude_coinbase_ids=None, coinbase_version=None
    ):
        """Collect all unpaid ready coinbases, chunked by payout_frequency.

        Each batch is ``payout_frequency`` won blocks (one settlement
        transaction for v8, one U/C pair for legacy v7).  When behind, returns
        multiple batches so one template can settle ``n * payout_frequency``
        unpaid wins.

        Already-paid wins are detected on-chain, not via the ``share_payout``
        collection watermark — so historically settled blocks cannot exhaust
        ``max_ready`` before unpaid wins are reached.

        ``coinbase_version`` restricts settlement to one coinbase format so
        legacy KEL coinbases (spendable only by KEL payouts) are never mixed
        into a v8 ML-DSA payout batch.

        Returns list of ``(coinbases, miner_outputs, settled_indexes)``.
        """
        exclude_coinbase_ids = set(exclude_coinbase_ids or [])
        inception_addr = self.pool_inception_address()
        pool_pq_pub = self.pool_pq_public_key()
        v8_version = CHAIN.MULTI_ROTATION_TXN_VERSION
        want_v7 = coinbase_version is None or coinbase_version == 7
        want_v8 = coinbase_version is None or coinbase_version == v8_version
        if not (
            (want_v7 and inception_addr) or (want_v8 and pool_pq_pub)
        ):
            return []

        freq = max(1, int(getattr(self.config, "payout_frequency", 6) or 6))
        max_batches = int(
            getattr(self.config, "max_payout_batches_per_block", 20) or 20
        )

        won_rows = []
        if want_v7 and inception_addr:
            won_match = {
                "index": {"$lt": CHAIN.KEL_MULTI_ROTATION_FORK},
                "transactions": {
                    "$elemMatch": {
                        "inputs.0": {"$exists": False},
                        "inception_public_key_hash": inception_addr,
                    }
                },
            }
            unwind_match = {
                "transactions.inputs.0": {"$exists": False},
                "transactions.inception_public_key_hash": inception_addr,
                "$expr": {"$eq": ["$public_key", "$transactions.public_key"]},
            }
            won_cursor = self.config.mongo.async_db.blocks.aggregate(
                [
                    {"$match": won_match},
                    {"$unwind": "$transactions"},
                    {"$match": unwind_match},
                    {"$sort": {"index": 1}},
                    {
                        "$project": {
                            "_id": 0,
                            "index": 1,
                            "id": 1,
                            "hash": 1,
                            "coinbase_version": "$transactions.version",
                            "coinbase_id": {
                                "$ifNull": [
                                    "$transactions.id",
                                    "$transactions.transaction_signature",
                                ]
                            },
                        }
                    },
                ]
            )
            async for row in won_cursor:
                won_rows.append(row)

        pool_pq_addr = self.pool_pq_address() if want_v8 else None
        if want_v8 and pool_pq_pub and pool_pq_addr:
            v8_owner = {
                "$or": [
                    {"public_key": pool_pq_pub},
                    {"inception_public_key_hash": pool_pq_addr},
                ]
            }
            won_match = {
                "index": {"$gte": CHAIN.KEL_MULTI_ROTATION_FORK},
                "transactions": {
                    "$elemMatch": {
                        "inputs.0": {"$exists": False},
                        "version": v8_version,
                        **v8_owner,
                    }
                },
            }
            unwind_match = {
                "transactions.inputs.0": {"$exists": False},
                "transactions.version": v8_version,
                "$or": [
                    {"transactions.public_key": pool_pq_pub},
                    {"transactions.inception_public_key_hash": pool_pq_addr},
                ],
                "$expr": {"$eq": ["$public_key", "$transactions.public_key"]},
            }
            won_cursor = self.config.mongo.async_db.blocks.aggregate(
                [
                    {"$match": won_match},
                    {"$unwind": "$transactions"},
                    {"$match": unwind_match},
                    {"$sort": {"index": 1}},
                    {
                        "$project": {
                            "_id": 0,
                            "index": 1,
                            "id": 1,
                            "hash": 1,
                            "coinbase_version": "$transactions.version",
                            "coinbase_id": {
                                "$ifNull": [
                                    "$transactions.id",
                                    "$transactions.transaction_signature",
                                ]
                            },
                        }
                    },
                ]
            )
            async for row in won_cursor:
                won_rows.append(row)

        won_rows.sort(key=lambda r: r.get("index", 0))

        spent_ids = await self.get_same_kel_spent_coinbase_ids(
            [r.get("coinbase_id") for r in won_rows]
        )

        ready_blocks = []
        latest_index = self.config.LatestBlock.block.index
        max_ready = freq * max_batches
        for row in won_rows:
            coinbase_id = row.get("coinbase_id")
            if coinbase_id and coinbase_id in spent_ids:
                continue
            if coinbase_id and coinbase_id in exclude_coinbase_ids:
                continue
            if (row.get("index", 0) + freq) > latest_index:
                continue
            row_version = row.get("coinbase_version")
            if (
                coinbase_version is not None
                and row_version is not None
                and int(row_version) != coinbase_version
            ):
                continue

            won_block = await self.config.mongo.async_db.blocks.find_one(
                {
                    "index": row["index"],
                    "id": row["id"],
                    "hash": row["hash"],
                }
            )
            if not won_block:
                continue
            won_block = await Block.from_dict(won_block)
            coinbase = won_block.get_coinbase()
            if not self.is_pool_won_coinbase(coinbase):
                continue
            if (
                coinbase_version is not None
                and self._coinbase_version(coinbase) != coinbase_version
            ):
                continue
            # Belt-and-suspenders: local share_payout row or spent input check.
            if await self.already_used(coinbase, signer_public_key):
                await self.config.mongo.async_db.shares.delete_many(
                    {"index": won_block.index}
                )
                continue
            existing = await self.config.mongo.async_db.share_payout.find_one(
                {"index": won_block.index}
            )
            if existing and existing.get("txn"):
                continue

            ready_blocks.append(won_block)
            if len(ready_blocks) >= max_ready:
                break

        # Filter to payable entries first, then chunk into full *freq* batches.
        payable = []  # (block, coinbase, shares, reward_value)
        for block in ready_blocks:
            coinbase = block.get_coinbase()
            try:
                shares = await self.get_share_list_for_height(block.index)
                if not shares:
                    continue
            except Exception as e:
                self.app_log.warning("collect_settlement shares: %s", e)
                continue
            reward_value = self.pool_reward_value(coinbase)
            # is_pool_won_coinbase already requires reward_value > 0.
            payable.append((block, coinbase, shares, reward_value))

        n_batches = len(payable) // freq
        if n_batches <= 0:
            return []

        batches = []
        pool_take = self.config.pool_take
        for b in range(n_batches):
            chunk = payable[b * freq : (b + 1) * freq]
            outputs = {}
            coinbases = []
            settled_indexes = []
            for block, coinbase, shares, reward_value in chunk:
                total_payout = reward_value - (reward_value * pool_take)
                coinbases.append(coinbase)
                settled_indexes.append(block.index)
                for address, x in shares.items():
                    if address not in outputs:
                        outputs[address] = 0.0
                    outputs[address] += total_payout * x["payout_share"]
            batches.append((coinbases, outputs, settled_indexes))

        return batches

    async def collect_settlement(self, signer_public_key, exclude_coinbase_ids=None):
        """Back-compat: first settlement batch only."""
        batches = await self.collect_settlement_batches(
            signer_public_key, exclude_coinbase_ids=exclude_coinbase_ids
        )
        if not batches:
            return [], {}, []
        return batches[0]

    def _derive_key_material(self, priv_hex, cc_hex, second_factor):
        from yadacoin.core.keyrotation import _CoincurvePrivateKey, derive_secure_path

        nxt = derive_secure_path(
            bytes.fromhex(priv_hex), bytes.fromhex(cc_hex), second_factor
        )
        pub_bytes = _CoincurvePrivateKey(nxt["private_key"]).public_key.format(
            compressed=True
        )
        addr = str(P2PKHBitcoinAddress.from_pubkey(pub_bytes))
        return {
            "private_key": nxt["private_key"].hex(),
            "chain_code": nxt["chain_code"].hex(),
            "public_key": pub_bytes.hex(),
            "address": addr,
        }

    async def build_template_payout_pair(
        self,
        coinbase_txn,
        coinbases,
        miner_outputs,
        *,
        signer_pub,
        signer_priv,
        signer_pkh,
        prerotated,
        twice,
        prev_pkh,
        confirming_pub,
        confirming_priv,
        confirming_pkh,
        confirming_pre,
        confirming_twice,
        tip_counter,
        inception,
        batch_txns_for_auth,
        fee=0.0001,
        spend_template_coinbase=False,
        txn_time=None,
    ):
        """Build one template-only KEL U/C payout pair at a derived tip."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager
        from yadacoin.core.transaction import Input, Output

        if not coinbases or not miner_outputs:
            return None, None

        my_address = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(signer_pub)))
        if my_address != signer_pkh:
            self.app_log.warning(
                "build_template_payout_pair: signer address mismatch %s != %s",
                my_address,
                signer_pkh,
            )
            return None, None

        outputs_list = [Output(to=prerotated, value=0.0)]
        for address, value in miner_outputs.items():
            if value > 0:
                outputs_list.append(Output(to=address, value=float(value)))
        if len(outputs_list) < 2:
            return None, None

        input_ids = [cb.transaction_signature for cb in coinbases]
        if spend_template_coinbase and coinbase_txn is not None:
            if coinbase_txn.transaction_signature not in input_ids:
                input_ids.append(coinbase_txn.transaction_signature)
        inputs_list = [Input(signature=i) for i in input_ids]

        payout_u_counter = (tip_counter + 1) if tip_counter is not None else None
        payout_c_counter = (tip_counter + 2) if tip_counter is not None else None
        # Must not exceed block.time + TIME_TOLERANCE (settlement can take >10s).
        if txn_time is None:
            txn_time = int(time())
        else:
            txn_time = int(txn_time)

        unconfirmed = Transaction(
            txn_time=txn_time,
            version=7,
            public_key=signer_pub,
            inputs=inputs_list,
            outputs=outputs_list,
            fee=float(fee),
            masternode_fee=0.0,
            prerotated_key_hash=prerotated,
            twice_prerotated_key_hash=twice,
            public_key_hash=signer_pkh,
            prev_public_key_hash=prev_pkh,
            relationship="",
            relationship_hash="",
            rid="",
            dh_public_key="",
            counter=payout_u_counter,
            inception_public_key_hash=inception,
        )

        # Value credit: these inputs are already filtered as pool-won KEL
        # coinbases (or this template's coinbase).  Do not rely on
        # sum_inputs/is_same_kel for the unused tip key (not on-chain yet).
        miner_total = sum(float(v) for v in miner_outputs.values())
        needed = miner_total + float(fee)

        parents_by_id = {cb.transaction_signature: cb for cb in coinbases}
        if coinbase_txn is not None:
            parents_by_id[coinbase_txn.transaction_signature] = coinbase_txn

        input_sum = 0.0
        evaluated = []
        for inp in list(unconfirmed.inputs):
            parent = parents_by_id.get(inp.id)
            if parent is None:
                parent = await self.config.BU.get_transaction_by_id(
                    inp.id, instance=True
                )
            if parent is None:
                self.app_log.warning(
                    "build_template_payout_pair: missing parent for input %s",
                    getattr(inp, "id", "?")[:16],
                )
                continue
            if not hasattr(parent, "outputs"):
                parent = Transaction.from_dict(parent)
            inp.input_txn = parent

            if parent is coinbase_txn or (
                coinbase_txn is not None
                and getattr(parent, "transaction_signature", None)
                == coinbase_txn.transaction_signature
            ):
                # This template's coinbase: credit outs to its prerotated.
                credited = float(self.pool_reward_value(parent))
            else:
                credited = float(self.pool_reward_value(parent))
                if credited <= 0:
                    # Fallback: sum positive outs (legacy-shaped coinbase).
                    credited = sum(
                        float(o.value)
                        for o in (parent.outputs or [])
                        if float(getattr(o, "value", 0) or 0) > 0
                    )

            if credited <= 0:
                self.app_log.warning(
                    "build_template_payout_pair: zero credit for input %s "
                    "pre=%s outs=%s",
                    getattr(inp, "id", "?")[:16],
                    getattr(parent, "prerotated_key_hash", None),
                    [(str(o.to), o.value) for o in (parent.outputs or [])],
                )
                continue

            input_sum += credited
            evaluated.append(inp)

        if input_sum + 1e-12 < needed:
            raise NotEnoughMoneyException(
                f"template payout inputs {input_sum} < miner+fee {needed} "
                f"(coinbases={len(coinbases)} evaluated={len(evaluated)} "
                f"signer={my_address})"
            )

        unconfirmed.inputs = evaluated if evaluated else list(unconfirmed.inputs)
        # input_sum >= needed is guaranteed by the NotEnoughMoneyException guard.
        unconfirmed.outputs[0].value = float(input_sum - needed)

        unconfirmed.hash = await unconfirmed.generate_hash()
        unconfirmed.transaction_signature = NodeKeyRotationManager._sign(
            signer_priv,
            unconfirmed.hash,
            pq_keypair=False,
        )
        unconfirmed.template_kel = True

        confirming = Transaction(
            txn_time=txn_time,
            version=7,
            public_key=confirming_pub,
            inputs=[],
            outputs=[Output(to=confirming_pre, value=0.0)],
            fee=0.0,
            masternode_fee=0.0,
            prerotated_key_hash=confirming_pre,
            twice_prerotated_key_hash=confirming_twice,
            public_key_hash=confirming_pkh,
            prev_public_key_hash=signer_pkh,
            relationship="",
            relationship_hash="",
            rid="",
            dh_public_key="",
            counter=payout_c_counter,
            inception_public_key_hash=inception,
        )
        confirming.hash = await confirming.generate_hash()
        confirming.transaction_signature = NodeKeyRotationManager._sign(
            confirming_priv,
            confirming.hash,
            pq_keypair=False,
        )
        confirming.template_kel = True
        return unconfirmed, confirming

    async def build_v8_template_payout(
        self,
        coinbase_txn,
        coinbases,
        miner_outputs,
        *,
        pool_pub,
        pool_priv,
        pool_address,
        fee=0.0001,
        spend_template_coinbase=False,
        txn_time=None,
        prev_public_key_hash="",
        counter=None,
        inception_public_key_hash=None,
        prerotated_key_hash=None,
        twice_prerotated_key_hash=None,
        change_address=None,
        rotations=None,
        confirming_private_key=None,
    ):
        """Build one template-only v8 ML-DSA payout transaction.

        The pool's v8 coinbases pay its own PQ address.  Spending them is a
        plain v8 transfer signed by the node ML-DSA key: inputs are the won
        coinbases (+ this template's coinbase for the first batch), outputs are
        the miner payouts plus change back to the pool PQ address.
        """
        from yadacoin.core.pqv8 import build_pq_v8_transaction
        from yadacoin.core.transaction import UNITS_PER_COIN, amount_units

        if not coinbases or not miner_outputs or not pool_address:
            return None

        input_ids = [cb.transaction_signature for cb in coinbases]
        if spend_template_coinbase and coinbase_txn is not None:
            if coinbase_txn.transaction_signature not in input_ids:
                input_ids.append(coinbase_txn.transaction_signature)
        miner_units = []
        for address, value in miner_outputs.items():
            units = int(round(float(value) * UNITS_PER_COIN))
            if units > 0:
                miner_units.append((address, units))
        if not miner_units:
            return None

        input_units = sum(
            amount_units(self.pool_reward_value(cb), historical=True)
            for cb in coinbases
        )
        if spend_template_coinbase and coinbase_txn is not None:
            input_units += amount_units(
                self.pool_reward_value(coinbase_txn), historical=True
            )
        fee_units = amount_units(fee)
        miner_total_units = sum(units for _, units in miner_units)
        needed_units = miner_total_units + fee_units
        if input_units < needed_units:
            raise NotEnoughMoneyException(
                f"v8 template payout inputs {input_units} < miner+fee "
                f"{needed_units} (coinbases={len(coinbases)})"
            )
        change_units = input_units - needed_units

        output_items = []
        if change_units > 0:
            output_items.append(
                {
                    "to": change_address or pool_address,
                    "value": change_units / UNITS_PER_COIN,
                }
            )
        for address, units in miner_units:
            output_items.append(
                {
                    "to": address,
                    "value": units / UNITS_PER_COIN,
                }
            )

        parents = {cb.transaction_signature: cb for cb in coinbases}
        if coinbase_txn is not None:
            parents.setdefault(coinbase_txn.transaction_signature, coinbase_txn)
        input_items = [
            {"id": input_id, "input_txn": parents.get(input_id)}
            for input_id in input_ids
        ]
        if txn_time is None:
            txn_time = int(time())
        else:
            txn_time = int(txn_time)
        from yadacoin.core import pqcrypto

        if not prerotated_key_hash or not twice_prerotated_key_hash:
            derived_pre, derived_twice = pqcrypto.pq_precommitment_addresses(
                pool_priv, 2
            )
            prerotated_key_hash = prerotated_key_hash or derived_pre
            twice_prerotated_key_hash = (
                twice_prerotated_key_hash or derived_twice
            )
        txn = await build_pq_v8_transaction(
            inputs=input_items,
            outputs=output_items,
            private_key=pool_priv,
            public_key=pool_pub,
            relationship="",
            fee=float(fee),
            txn_time=txn_time,
            prev_public_key_hash=prev_public_key_hash,
            public_key_hash=pool_address,
            prerotated_key_hash=prerotated_key_hash,
            twice_prerotated_key_hash=twice_prerotated_key_hash,
            counter=counter,
            inception_public_key_hash=inception_public_key_hash,
            rotations=rotations,
        )
        if rotations and len(txn.rotations) > 1 and confirming_private_key:
            confirming_sig = pqcrypto.mldsa_sign(
                txn.hash.encode("utf-8"), confirming_private_key
            )
            txn.rotations[1].signature = confirming_sig
            txn.confirming_signature = confirming_sig
        txn.template_kel = True
        return txn

    async def _bump_coinbase_for_settlement_fees(
        self, coinbase_txn, triplet, batch_count, fee=0.0001, pq_keypair=None
    ):
        """Add settlement payout fees to the template coinbase miner output.

        ``Block.pay_masternodes`` runs before template settlement is attached, so
        those fees are not in the original coinbase.  Mutates and re-signs
        ``coinbase_txn`` in place so later spends (first batch) see the correct
        ``pool_reward_value``.
        """
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        if not coinbase_txn or batch_count <= 0:
            return coinbase_txn
        total_fee = float(batch_count) * float(fee)
        if total_fee <= 0:
            return coinbase_txn
        is_v8 = self._is_v8_coinbase(coinbase_txn)
        signer_priv = getattr(triplet, "signer_private_key", None) if triplet else None
        if not is_v8 and (not isinstance(signer_priv, str) or not signer_priv):
            return coinbase_txn
        keypair = pq_keypair
        if is_v8 and keypair is None:
            keypair = self.pool_pq_keypair()
        if is_v8 and not keypair:
            return coinbase_txn
        prerotated = getattr(coinbase_txn, "prerotated_key_hash", None) or ""
        pool_address = self.pool_pq_address() if is_v8 else None
        target = None
        for output in coinbase_txn.outputs or []:
            if is_v8:
                if pool_address and str(output.to) == pool_address:
                    target = output
                    break
                if prerotated and str(output.to) == prerotated:
                    target = output
                    break
            elif prerotated and str(output.to) == prerotated:
                target = output
                break
        if target is None and coinbase_txn.outputs:
            target = coinbase_txn.outputs[-1]
        if target is None:
            return coinbase_txn
        try:
            target.value = float(target.value) + total_fee
            coinbase_txn.hash = await coinbase_txn.generate_hash()
            if is_v8:
                coinbase_txn.sign_pq_transaction(
                    coinbase_txn.hash, keypair[0], keypair[1]
                )
                if getattr(coinbase_txn, "rotations", None) and len(
                    coinbase_txn.rotations
                ) > 1:
                    from yadacoin.core import pqcrypto as _pqcrypto

                    confirm_priv, _confirm_pub = _pqcrypto.pq_chain_keypair_at(
                        keypair[0], 1
                    )
                    confirm_sig = _pqcrypto.mldsa_sign(
                        coinbase_txn.hash.encode("utf-8"), confirm_priv
                    )
                    coinbase_txn.rotations[1].signature = confirm_sig
                    coinbase_txn.confirming_signature = confirm_sig
            else:
                coinbase_txn.transaction_signature = NodeKeyRotationManager._sign(
                    signer_priv,
                    coinbase_txn.hash,
                    pq_keypair=False,
                )
        except Exception as exc:
            self.app_log.warning("_bump_coinbase_for_settlement_fees failed: %s", exc)
            # Best-effort undo so a partial bump never leaves inconsistent value.
            try:
                target.value = float(target.value) - total_fee
            except Exception:
                pass
        return coinbase_txn

    async def _attach_v8_template_settlement(
        self, pending_txns, coinbase_txn, block_time=None
    ):
        """Attach template-only plain v8 ML-DSA payout transactions.

        V8 coinbases are non-KEL transfers to the node's PQ address; the pool
        spends them with one or more plain v8 payouts (miner outputs + change
        back to the pool PQ address).  No KEL U/C pair or second factor is
        involved.
        """
        keypair = self.pool_pq_keypair()
        pool_address = self.pool_pq_address()
        if not keypair or not pool_address:
            self.app_log.warning(
                "attach_template_settlement(v8): pool PQ key unavailable"
            )
            return None
        from yadacoin.core import pqcrypto as _pqcrypto
        from yadacoin.core.pqaddress import encode_pq_address

        root_priv, root_pub = keypair
        cb_counter = getattr(coinbase_txn, "counter", None)
        cb_pkh = getattr(coinbase_txn, "public_key_hash", "") or ""
        cb_pre = getattr(coinbase_txn, "prerotated_key_hash", "") or ""
        chain_mode = cb_counter is not None and bool(cb_pkh) and bool(cb_pre)
        if chain_mode:
            cb_index = int(cb_counter)
            cb_keypair = _pqcrypto.pq_chain_keypair_at(root_priv, cb_index)
            if _pqcrypto.mldsa_public_key_bytes(cb_keypair[0]).hex() != str(
                getattr(coinbase_txn, "public_key", "")
            ).lower():
                raise RuntimeError(
                    "v8 coinbase signing key does not match miner PQ chain index"
                )
            root_inception = (
                getattr(coinbase_txn, "inception_public_key_hash", None)
                or pool_address
            )
            next_payout_index = cb_index + 2
            payout_prev_pkh = (
                getattr(coinbase_txn, "confirming_public_key_hash", None)
                or cb_pre
            )
            expected_next_signer = (
                getattr(coinbase_txn, "confirming_prerotated_key_hash", None)
                or getattr(coinbase_txn, "twice_prerotated_key_hash", None)
                or ""
            )
        else:
            cb_keypair = keypair
            root_inception = None
            next_payout_index = None
            payout_prev_pkh = ""
            expected_next_signer = None
        snapshot_outputs = [
            (output, float(output.value))
            for output in (coinbase_txn.outputs or [])
        ]
        snapshot_hash = getattr(coinbase_txn, "hash", None)
        snapshot_sig = getattr(coinbase_txn, "transaction_signature", None)
        original_len = len(pending_txns)
        try:
            batches = await self.collect_settlement_batches(
                root_pub.hex(),
                exclude_coinbase_ids={coinbase_txn.transaction_signature},
                coinbase_version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            )
            if not batches:
                return None

            settlement_fee = 0.0001
            await self._bump_coinbase_for_settlement_fees(
                coinbase_txn,
                None,
                len(batches),
                fee=settlement_fee,
                pq_keypair=cb_keypair,
            )
            payout_txns = []
            for batch_i, (coinbases, miner_outputs, settled_indexes) in enumerate(
                batches
            ):
                if chain_mode:
                    signer_index = next_payout_index
                    signer_priv, signer_pub = _pqcrypto.pq_chain_keypair_at(
                        root_priv, signer_index
                    )
                    confirm_priv, confirm_pub = _pqcrypto.pq_chain_keypair_at(
                        root_priv, signer_index + 1
                    )
                    signer_address = encode_pq_address(signer_pub)
                    if (
                        expected_next_signer
                        and signer_address != expected_next_signer
                    ):
                        raise RuntimeError(
                            "v8 payout PQ chain link mismatch: expected "
                            f"{expected_next_signer}, derived {signer_address}"
                        )
                    precommit_1, precommit_2, precommit_3 = (
                        _pqcrypto.pq_chain_precommitment_addresses(
                            root_priv, signer_index, 3
                        )
                    )
                    rotations = [
                        {
                            "public_key_hash": signer_address,
                            "prerotated_key_hash": precommit_1,
                            "twice_prerotated_key_hash": precommit_2,
                            "prev_public_key_hash": payout_prev_pkh,
                            "public_key": signer_pub.hex(),
                        },
                        {
                            "public_key_hash": precommit_1,
                            "prerotated_key_hash": precommit_2,
                            "twice_prerotated_key_hash": precommit_3,
                            "prev_public_key_hash": signer_address,
                            "public_key": confirm_pub.hex(),
                        },
                    ]
                    txn = await self.build_v8_template_payout(
                        coinbase_txn,
                        coinbases,
                        miner_outputs,
                        pool_pub=signer_pub,
                        pool_priv=signer_priv,
                        pool_address=signer_address,
                        fee=settlement_fee,
                        spend_template_coinbase=(batch_i == 0),
                        txn_time=block_time,
                        prev_public_key_hash=payout_prev_pkh,
                        counter=signer_index,
                        inception_public_key_hash=root_inception,
                        prerotated_key_hash=precommit_1,
                        twice_prerotated_key_hash=precommit_2,
                        change_address=precommit_1,
                        rotations=rotations,
                        confirming_private_key=confirm_priv,
                    )
                    payout_prev_pkh = precommit_1
                    expected_next_signer = precommit_2
                    next_payout_index = signer_index + 2
                else:
                    txn = await self.build_v8_template_payout(
                        coinbase_txn,
                        coinbases,
                        miner_outputs,
                        pool_pub=root_pub,
                        pool_priv=root_priv,
                        pool_address=pool_address,
                        fee=settlement_fee,
                        spend_template_coinbase=(batch_i == 0),
                        txn_time=block_time,
                    )
                if txn is None:
                    raise RuntimeError(
                        "v8 template payout builder returned None at batch %d"
                        % batch_i
                    )
                payout_txns.append((txn, settled_indexes))

            items = {t.transaction_signature: t for t in pending_txns}
            items[coinbase_txn.transaction_signature] = coinbase_txn
            all_indexes = []
            payout_ids = []
            for txn, settled_indexes in payout_txns:
                items[txn.transaction_signature] = txn
                for inp in txn.inputs:
                    if inp.id in items:
                        inp.input_txn = items[inp.id]
                        items[inp.id].spent_in_txn = txn
                pending_txns.append(txn)
                all_indexes.extend(settled_indexes)
                payout_ids.append(txn.transaction_signature)
            self.app_log.info(
                "template pool settlement attached: mode=v8 batches=%d indexes=%s",
                len(payout_ids),
                all_indexes,
            )
            return {
                "settled_indexes": all_indexes,
                "payout_txn_ids": payout_ids,
                "confirming_txn_ids": [],
                "payout_txn_id": payout_ids[0],
                "confirming_txn_id": None,
            }
        except NotEnoughMoneyException as e:
            self.app_log.debug("template settlement skipped: %s", e)
        except Exception as e:
            self.app_log.warning("template settlement failed: %s", e)
        # Roll back template mutations so a failed attach never leaves an
        # inflated coinbase or partially appended payouts.
        del pending_txns[original_len:]
        for output, value in snapshot_outputs:
            output.value = value
        if snapshot_hash is not None:
            coinbase_txn.hash = snapshot_hash
        if snapshot_sig is not None:
            coinbase_txn.transaction_signature = snapshot_sig
        return None

    async def attach_template_settlement(
        self, pending_txns, triplet, coinbase_txn, block_time=None
    ):
        """Attach template-only payout transactions (catch-up batches).

        Each batch settles ``payout_frequency`` unpaid won blocks.  V8
        coinbases use plain ML-DSA payouts; legacy coinbases use chained KEL
        U/C pairs:

          coinbase U/C → payout0 U/C → payout1 U/C → …

        Returns metadata with all settled indexes and payout txn ids, or None.
        """
        if not getattr(self.config, "pool_payout", False):
            return None
        if not coinbase_txn:
            return None
        if self._is_v8_coinbase(coinbase_txn):
            return await self._attach_v8_template_settlement(
                pending_txns, coinbase_txn, block_time=block_time
            )
        if not triplet:
            return None

        from yadacoin.core.keyrotation import _read_second_factor

        try:
            signer_for_spent = (
                getattr(triplet, "kn2_public_key", None) or triplet.signer_public_key
            )
            batches = await self.collect_settlement_batches(
                signer_for_spent,
                exclude_coinbase_ids={coinbase_txn.transaction_signature},
                coinbase_version=7,
            )
            if not batches:
                return None

            second_factor = _read_second_factor()
            if not second_factor:
                self.app_log.warning(
                    "attach_template_settlement: SECOND_FACTOR missing"
                )
                return None
            if not getattr(triplet, "kn2_private_key", None) or not getattr(
                triplet, "kn2_chain_code", None
            ):
                self.app_log.warning(
                    "attach_template_settlement: triplet missing kn2 material"
                )
                return None

            confirming_parent = getattr(triplet, "coinbase_confirming", None)
            if confirming_parent is None:
                return None

            # Coinbase is built before settlement. Each payout U carries a fee
            # (default 0.0001) that verify() folds into fee_sum, so the miner
            # self-output must include those fees or TotalValueMismatchException
            # fires (fees > coinbase_sum - reward). Bump and re-sign in place
            # before building spends so pool_reward_value credits the full amount.
            # Only after preflight so a failed attach never leaves an inflated coinbase.
            settlement_fee = 0.0001
            await self._bump_coinbase_for_settlement_fees(
                coinbase_txn, triplet, len(batches), fee=settlement_fee
            )

            inception = (
                getattr(triplet, "coinbase_inception_public_key_hash", None)
                or getattr(confirming_parent, "inception_public_key_hash", None)
                or getattr(coinbase_txn, "inception_public_key_hash", None)
                or None
            )
            # Ensure template KEL parents carry the inception tag for tip-auth.
            if inception:
                if not getattr(coinbase_txn, "inception_public_key_hash", None):
                    coinbase_txn.inception_public_key_hash = inception
                if not getattr(confirming_parent, "inception_public_key_hash", None):
                    confirming_parent.inception_public_key_hash = inception

            cur_signer = {
                "private_key": triplet.kn2_private_key,
                "chain_code": triplet.kn2_chain_code,
                "public_key": triplet.kn2_public_key,
                "address": triplet.kn2_address or triplet.coinbase_twice_prerotated,
            }
            prev_pkh = triplet.coinbase_prerotated  # Kn+1
            tip_counter = getattr(confirming_parent, "counter", None)
            batch_auth = [coinbase_txn, confirming_parent]

            all_indexes = []
            payout_ids = []
            confirming_ids = []

            for batch_i, (coinbases, miner_outputs, settled_indexes) in enumerate(
                batches
            ):
                kn_c = self._derive_key_material(
                    cur_signer["private_key"], cur_signer["chain_code"], second_factor
                )
                kn_c_pre = self._derive_key_material(
                    kn_c["private_key"], kn_c["chain_code"], second_factor
                )
                kn_c_twice = self._derive_key_material(
                    kn_c_pre["private_key"], kn_c_pre["chain_code"], second_factor
                )

                unconfirmed, confirming = await self.build_template_payout_pair(
                    coinbase_txn,
                    coinbases,
                    miner_outputs,
                    signer_pub=cur_signer["public_key"],
                    signer_priv=cur_signer["private_key"],
                    signer_pkh=cur_signer["address"],
                    prerotated=kn_c["address"],
                    twice=kn_c_pre["address"],
                    prev_pkh=prev_pkh,
                    confirming_pub=kn_c["public_key"],
                    confirming_priv=kn_c["private_key"],
                    confirming_pkh=kn_c["address"],
                    confirming_pre=kn_c_pre["address"],
                    confirming_twice=kn_c_twice["address"],
                    tip_counter=tip_counter,
                    inception=inception,
                    batch_txns_for_auth=batch_auth,
                    spend_template_coinbase=(batch_i == 0),
                    txn_time=block_time,
                )
                if unconfirmed is None:
                    break

                items = {t.transaction_signature: t for t in pending_txns}
                items[coinbase_txn.transaction_signature] = coinbase_txn
                items[unconfirmed.transaction_signature] = unconfirmed
                for inp in unconfirmed.inputs:
                    if inp.id in items:
                        inp.input_txn = items[inp.id]
                        items[inp.id].spent_in_txn = unconfirmed
                pending_txns.append(unconfirmed)
                if confirming is not None:
                    pending_txns.append(confirming)

                all_indexes.extend(settled_indexes)
                payout_ids.append(unconfirmed.transaction_signature)
                if confirming is not None:
                    confirming_ids.append(confirming.transaction_signature)

                batch_auth.extend(
                    [x for x in (unconfirmed, confirming) if x is not None]
                )
                prev_pkh = kn_c["address"]
                tip_counter = getattr(confirming, "counter", None)
                cur_signer = kn_c_pre

            if not payout_ids:
                return None

            self.app_log.info(
                "template pool settlement attached: batches=%d indexes=%s",
                len(payout_ids),
                all_indexes,
            )
            return {
                "settled_indexes": all_indexes,
                "payout_txn_ids": payout_ids,
                "confirming_txn_ids": confirming_ids,
                "payout_txn_id": payout_ids[0],
                "confirming_txn_id": confirming_ids[0] if confirming_ids else None,
            }
        except NotEnoughMoneyException as e:
            self.app_log.debug("template settlement skipped: %s", e)
            return None
        except Exception as e:
            self.app_log.warning("template settlement failed: %s", e)
            return None

    async def record_template_settlement(self, meta, block):
        """After a template wins, record share_payout rows for settled heights."""
        if not meta or not meta.get("settled_indexes"):
            return
        payout_ids = list(meta.get("payout_txn_ids") or [])
        if meta.get("payout_txn_id") and meta["payout_txn_id"] not in payout_ids:
            payout_ids.insert(0, meta["payout_txn_id"])
        txn_docs = {}
        for t in block.transactions:
            if t.transaction_signature in payout_ids:
                txn_docs[t.transaction_signature] = t.to_dict()
        primary = None
        for pid in payout_ids:
            if pid in txn_docs:
                primary = txn_docs[pid]
                break
        for index in meta["settled_indexes"]:
            await self.config.mongo.async_db.share_payout.update_one(
                {"index": index},
                {
                    "$set": {
                        "index": index,
                        "txn": primary,
                        "payout_txn_ids": payout_ids,
                        "block_index": block.index,
                        "block_hash": block.hash,
                    }
                },
                upsert=True,
            )
            await self.config.mongo.async_db.shares.delete_many({"index": index})

    async def do_payout(self, already_paid_height=None):
        """Deprecated mempool path — payouts are template-only now."""
        self.app_log.info(
            "do_payout: mempool payout disabled; settlement is attached to "
            "mining templates when the pool wins a block"
        )
        return None

    async def get_share_list_for_height(self, index):
        raw_shares = []
        async for x in self.config.mongo.async_db.shares.find(
            {"index": index, "address": {"$ne": None}}
        ).sort([("index", 1)]):
            raw_shares.append(x)
        if not raw_shares:
            return False
        total_difficulty = self.get_difficulty([x for x in raw_shares])
        shares = {}
        for share in raw_shares:
            address = share["address"].split(".")[0]
            if not self.config.address_is_valid(address):
                await self.config.mongo.async_db.shares.delete_many(
                    {"address": address}
                )
                raise Exception(
                    "get_share_list_for_height invalid address: {}, removing related shares".format(
                        address
                    )
                )

            if address not in shares:
                shares[address] = {
                    "blocks": [],
                }
            shares[address]["blocks"].append(share)

        add_up = 0
        for address, item in shares.items():
            test_difficulty = self.get_difficulty(item["blocks"])
            shares[address]["payout_share"] = float(test_difficulty) / float(
                total_difficulty
            )
            add_up += test_difficulty

        if add_up == total_difficulty:
            return shares
        else:
            raise NonMatchingDifficultyException()

    def get_difficulty(self, blocks):
        difficulty = 0
        for block in blocks:
            target = int(block["hash"], 16)
            difficulty += CHAIN.MAX_TARGET - target
        return difficulty
