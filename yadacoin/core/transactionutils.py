"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import asyncio
import hashlib
import time
from yadacoin.core import pqcrypto as _pqcrypto


def _pq_migration_material(config):
    if __import__("os").environ.get("YADACOIN_PQ_ENROLL", "").lower() not in (
        "1",
        "true",
        "yes",
    ):
        return "", False
    manager = getattr(config, "kel_manager", None)
    private_key = getattr(manager, "_pq_private_key", None)
    public_hex = getattr(manager, "ml_dsa_public_key", "") if manager else ""
    if not private_key or not public_hex:
        raise RuntimeError("YADACOIN_PQ_ENROLL=1 but this node has no ML-DSA key")
    return public_hex, (private_key, bytes.fromhex(public_hex))


from yadacoin.core.chain import CHAIN


class TU(object):  # Transaction Utilities
    @classmethod
    def hash(cls, message):
        return hashlib.sha256(message.encode("utf-8")).digest().hex()

    @classmethod
    def generate_rid(cls, config, username_signature):
        username_signatures = sorted(
            [str(config.username_signature), str(username_signature)], key=str.lower
        )
        return (
            hashlib.sha256(
                (str(username_signatures[0]) + str(username_signatures[1])).encode(
                    "utf-8"
                )
            )
            .digest()
            .hex()
        )

    @classmethod
    def _node_has_active_kel(cls, config):
        kel_manager = getattr(config, "kel_manager", None)
        if kel_manager is None:
            return False
        if getattr(kel_manager, "_k0", None):
            return True
        return bool(
            getattr(config, "kel_anchor_private_key", None)
            and getattr(config, "kel_anchor_public_key", None)
            and getattr(config, "kel_anchor_chain_code", None)
        )

    @classmethod
    async def _resolve_kel_spend_tip(cls, config, kel_manager, onchain_only=None):
        """Return ``(latest_txn, tip_key_dict, tip_pub_hex)`` for operator spend.

        Prefer K0-based tip lookup (on-chain, then mempool). Derive tip key
        material from K0 + counter so we are not tied to a stale kel_anchor.
        """
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CcPrivateKey

        from yadacoin.core.keyeventlog import KeyEventLog
        from yadacoin.core.keyrotation import _read_second_factor, derive_secure_path

        second_factor = (
            getattr(kel_manager, "_second_factor", None) or _read_second_factor()
        )
        k0 = getattr(kel_manager, "_k0", None)

        lookup_keys = []
        if k0 and k0.get("private_key") is not None:
            k0_pub = (
                CcPrivateKey(k0["private_key"]).public_key.format(compressed=True).hex()
            )
            lookup_keys.append(k0_pub)
        inception = getattr(config, "inception", None)
        if inception is not None and getattr(inception, "public_key", None):
            lookup_keys.append(inception.public_key)
        if getattr(config, "kel_anchor_public_key", None):
            lookup_keys.append(config.kel_anchor_public_key)
        if getattr(config, "public_key", None):
            lookup_keys.append(config.public_key)

        # de-dupe preserving order
        seen = set()
        ordered = []
        for pk in lookup_keys:
            if pk and pk not in seen:
                seen.add(pk)
                ordered.append(pk)

        latest = None
        for pk in ordered:
            # Prefer on-chain tip; fall back to mempool so we can extend a tip
            # that is confirmed only in miner_transactions.
            modes = (onchain_only,) if onchain_only is not None else (True, False)
            for mode in modes:
                try:
                    tip = await KeyEventLog.get_latest(public_key=pk, onchain_only=mode)
                except Exception:
                    tip = None
                if tip is not None and getattr(tip, "public_key_hash", None):
                    latest = tip
                    break
            if latest is not None:
                break

        if latest is None:
            # Last resort: inception tag / config.inception object itself.
            if inception is not None and getattr(inception, "public_key_hash", None):
                latest = inception
            else:
                return None, None, None

        tip_pkh = getattr(latest, "public_key_hash", None) or ""
        tip_pub = getattr(latest, "public_key", None) or ""

        def _addr_of(key_dict):
            return str(
                P2PKHBitcoinAddress.from_pubkey(
                    CcPrivateKey(key_dict["private_key"]).public_key.format(
                        compressed=True
                    )
                )
            )

        def _pub_of(key_dict):
            return (
                CcPrivateKey(key_dict["private_key"])
                .public_key.format(compressed=True)
                .hex()
            )

        # Derive tip key from K0 by walking until address matches tip pkh.
        tip_key = None
        if k0 and k0.get("private_key") is not None and second_factor and tip_pkh:
            cur = {
                "private_key": k0["private_key"],
                "chain_code": k0["chain_code"],
            }
            # Bound walk: KEL depth rarely exceeds a few thousand.
            for _ in range(4096):
                if _addr_of(cur) == tip_pkh:
                    tip_key = cur
                    tip_pub = _pub_of(cur)
                    break
                cur = derive_secure_path(
                    cur["private_key"], cur["chain_code"], second_factor
                )

        if tip_key is None:
            # Fall back to kel_anchor if it matches tip pkh.
            if (
                getattr(config, "kel_anchor_private_key", None)
                and getattr(config, "kel_anchor_chain_code", None)
                and getattr(config, "kel_anchor_address", None) == tip_pkh
            ):
                tip_key = {
                    "private_key": bytes.fromhex(config.kel_anchor_private_key),
                    "chain_code": bytes.fromhex(config.kel_anchor_chain_code),
                }
                tip_pub = config.kel_anchor_public_key or tip_pub

        if tip_key is None:
            return latest, None, tip_pub

        return latest, tip_key, tip_pub

    @classmethod
    async def _broadcast_mempool(cls, config, transaction):
        from pymongo.errors import DuplicateKeyError

        from yadacoin.core.transaction import InvalidTransactionException

        try:
            await config.mongo.async_db.miner_transactions.insert_one(
                await transaction.mempool_doc()
            )
        except DuplicateKeyError as exc:
            raise InvalidTransactionException(
                "Transaction already in mempool or occupies an existing key event slot"
            ) from exc
        try:
            from yadacoin.core.keyeventlog import KeyEventLog

            for out in getattr(transaction, "outputs", None) or []:
                to = getattr(out, "to", None)
                if not to:
                    continue
                inception = await KeyEventLog.inception_for_address(to)
                if not inception:
                    continue
                await KeyEventLog._stamp_output_inception(to, inception)
        except Exception:
            pass
        if not hasattr(config, "peer") or config.peer is None:
            return
        async for peer_stream in config.peer.get_sync_peers():
            await config.nodeShared.write_params(
                peer_stream, "newtxn", {"transaction": transaction.to_dict()}
            )
            if peer_stream.peer.protocol_version > 1:
                config.nodeClient.retry_messages[
                    (
                        peer_stream.peer.rid,
                        "newtxn",
                        transaction.transaction_signature,
                    )
                ] = {"transaction": transaction.to_dict()}

    @classmethod
    async def send(
        cls,
        config,
        to,
        value,
        from_address=True,
        inputs=None,
        dry_run=False,
        exact_match=False,
        outputs=None,
    ):
        """Node-signed spend for operator / unlock sessions.

        When the node has an active KEL tip, builds an unconfirmed+confirming
        key-event money pair (plain BIP32 transfers fail KeyEvent.verify for
        tip addresses). Otherwise uses legacy BIP32 keys.
        """
        from yadacoin.core.transaction import (
            NotEnoughMoneyException,
            TooManyInputsException,
            Transaction,
        )

        if outputs:
            for output in outputs:
                output["value"] = float(output["value"])
        else:
            outputs = [{"to": to, "value": value}]

        if not inputs:
            inputs = []

        if cls._node_has_active_kel(config):
            try:
                if config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK:
                    return await cls._send_with_kel_v8(
                        config,
                        to=to,
                        value=value,
                        inputs=inputs,
                        dry_run=dry_run,
                        exact_match=exact_match,
                        outputs=outputs,
                    )
                return await cls._send_with_kel(
                    config,
                    to=to,
                    value=value,
                    inputs=inputs,
                    dry_run=dry_run,
                    exact_match=exact_match,
                    outputs=outputs,
                )
            except NotEnoughMoneyException:
                return {"status": "error", "message": "not enough money"}
            except TooManyInputsException as e:
                return {"status": "error", "message": str(e)}
            except Exception as e:
                try:
                    config.app_log.exception("TU.send KEL spend failed: %s", e)
                except Exception:
                    pass
                return {
                    "status": "error",
                    "error": "invalid transaction",
                    "message": str(e),
                }

        public_key = getattr(config, "public_key", None) or ""
        private_key = getattr(config, "private_key", None) or ""
        spend_from = from_address
        if spend_from is True or spend_from is None or spend_from is False:
            spend_from = getattr(config, "address", None)
        if (
            spend_from
            and spend_from != getattr(config, "address", None)
            and hasattr(config, "mongo")
            and config.mongo is not None
        ):
            try:
                child = await config.mongo.async_db.child_keys.find_one(
                    {"address": spend_from}
                )
            except Exception:
                child = None
            if child and child.get("public_key") and child.get("private_key"):
                public_key = child["public_key"]
                private_key = child["private_key"]

        if not public_key or not private_key:
            return {
                "status": "error",
                "message": "node signing keys are not configured",
            }

        try:
            transaction = await Transaction.generate(
                fee=0.00,
                public_key=public_key,
                private_key=private_key,
                inputs=inputs,
                outputs=outputs,
                exact_match=exact_match,
            )
        except NotEnoughMoneyException:
            return {"status": "error", "message": "not enough money"}
        except Exception:
            raise

        check_max_inputs = False
        if config.LatestBlock.block.index > CHAIN.CHECK_MAX_INPUTS_FORK:
            check_max_inputs = True

        check_masternode_fee = False
        if config.LatestBlock.block.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK:
            check_masternode_fee = True

        check_kel = False
        if config.LatestBlock.block.index >= CHAIN.CHECK_KEL_FORK:
            check_kel = True
        check_multi_rotation = (
            config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK
        )

        try:
            await transaction.verify(
                check_max_inputs=check_max_inputs,
                check_masternode_fee=check_masternode_fee,
                check_kel=check_kel,
                check_input_spent=True,
                check_multi_rotation=check_multi_rotation,
                mempool=True,
            )
        except TooManyInputsException as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            try:
                config.app_log.exception("TU.send verify failed: %s", e)
            except Exception:
                pass
            return {
                "status": "error",
                "error": "invalid transaction",
                "message": str(e),
            }

        if not dry_run:
            await cls._broadcast_mempool(config, transaction)
        return transaction.to_dict()

    @classmethod
    async def _send_with_kel_v8(
        cls,
        config,
        to,
        value,
        inputs=None,
        dry_run=False,
        exact_match=False,
        outputs=None,
    ):
        """Post-fork operator spend from an already-upgraded v8/PQ KEL tip.

        The tip must already be a v8 entry.  The spend itself is a fused v8
        KEL transaction signed by the tip's prerotated ML-DSA key, so it also
        advances the PQ chain by two rotations.  Pre-fork or not-yet-upgraded
        tips fall back to the legacy U/C pair.
        """
        import time as _time

        from yadacoin.core.keyeventlog import KeyEventLog
        from yadacoin.core.pqkeychain import pq_kel_key
        from yadacoin.core.pqv8 import build_pq_multi_rotation_txn
        from yadacoin.core.transaction import (
            UNITS_PER_COIN,
            Input,
            NotEnoughMoneyException,
            TooManyInputsException,
            amount_units,
        )

        fee = 0.0
        if not outputs:
            outputs = [{"to": to, "value": float(value)}]
        payment_total = sum(amount_units(o["value"]) for o in outputs) + amount_units(fee)
        if payment_total <= 0:
            raise ValueError("payment value must be positive")

        kel_manager = config.kel_manager
        raw_latest, _tip_key, _tip_pub = await cls._resolve_kel_spend_tip(
            config, kel_manager
        )
        if raw_latest is None:
            raise RuntimeError("no KEL tip found — cannot build operator spend")
        if getattr(raw_latest, "version", None) != CHAIN.MULTI_ROTATION_TXN_VERSION:
            return await cls._send_with_kel(
                config,
                to=to,
                value=value,
                inputs=inputs,
                dry_run=dry_run,
                exact_match=exact_match,
                outputs=outputs,
            )

        raw_counter = getattr(raw_latest, "counter", None)
        if raw_counter is None:
            raise RuntimeError("v8 KEL tip has no rotation counter")

        fused_halves = []
        expand = getattr(raw_latest, "expand_multi_rotation_events", None)
        if callable(expand):
            expanded = expand()
            if isinstance(expanded, (list, tuple)) and expanded:
                fused_halves = list(expanded)
        is_fused = bool(fused_halves)
        if is_fused:
            latest = fused_halves[-1]
            start_index = int(raw_counter)
        else:
            latest = raw_latest
            start_index = int(raw_counter) - 1

        tip_pkh = getattr(latest, "public_key_hash", "") or ""
        tip_pre = getattr(latest, "prerotated_key_hash", "") or ""
        if not tip_pkh or not tip_pre:
            raise RuntimeError("v8 KEL tip missing address commitments")

        second_factor = getattr(kel_manager, "_second_factor", None) or ""
        seed = getattr(kel_manager, "_pq_seed", None)
        if not second_factor or not seed:
            raise RuntimeError("PQ KEL seed material is unavailable")
        expected_pre = pq_kel_key(seed, second_factor, start_index)[2]
        if expected_pre != tip_pre:
            raise RuntimeError(
                f"derived PQ signer {expected_pre} != tip.prerotated_key_hash "
                f"{tip_pre} (SECOND_FACTOR or PQ chain out of sync)"
            )

        tree_rules = config.LatestBlock.block.index + 1 >= CHAIN.KEL_TREE_SPENDING_FORK
        if tree_rules:
            kel_addresses = set(await KeyEventLog.spending_addresses(raw_latest))
            kel_addresses.update(
                await KeyEventLog.get_kel_addresses(address=tip_pkh)
            )
            kel_addresses.update(
                {tip_pre, latest.twice_prerotated_key_hash}
            )
        else:
            kel_addresses = await KeyEventLog.get_kel_addresses(
                address=tip_pkh, onchain_only=True
            )
        if is_fused and not tree_rules:
            kel_address_set = set(kel_addresses or ())
            for entry in (raw_latest, *fused_halves):
                for attr in (
                    "public_key_hash",
                    "prerotated_key_hash",
                    "twice_prerotated_key_hash",
                    "prev_public_key_hash",
                ):
                    value = getattr(entry, attr, None)
                    if isinstance(value, str) and value:
                        kel_address_set.add(value)
            kel_addresses = frozenset(kel_address_set)
        elif not kel_addresses:
            kel_addresses = frozenset({tip_pkh, tip_pre})

        utxo_result = await config.BU.get_unspent_outputs(
            tip_pkh,
            amount_needed=payment_total / UNITS_PER_COIN,
            min_value=0,
            max_utxos=CHAIN.MAX_INPUTS,
        )
        unspent = list(utxo_result.get("unspent_utxos") or [])
        if inputs:
            unspent = inputs
        if not unspent:
            raise NotEnoughMoneyException("not enough money")

        input_objs = []
        input_sum = 0
        seen = set()
        for u in unspent:
            uid = u.get("id") or u.get("transaction_signature")
            if not uid or uid in seen:
                continue  # pragma: no cover - py3.9 omits continue line event
            seen.add(uid)
            parent = await config.BU.get_transaction_by_id(uid, instance=True)
            if parent is None:
                continue
            credited = 0
            for out in parent.outputs or []:
                if float(out.value) <= 0:
                    continue
                if str(out.to) in kel_addresses:
                    credited += amount_units(out.value, historical=True)
            if credited <= 0:
                continue
            inp = Input(signature=uid)
            inp.input_txn = parent
            input_sum += credited
            input_objs.append(inp)
            if input_sum >= payment_total:
                break
        if input_sum < payment_total:
            raise NotEnoughMoneyException("not enough money")
        if len(input_objs) > CHAIN.MAX_INPUTS:
            raise TooManyInputsException(
                f"too many inputs: {len(input_objs)} > {CHAIN.MAX_INPUTS}"
            )

        txn = await build_pq_multi_rotation_txn(
            tip=latest,
            seed_material=seed,
            second_factor=second_factor,
            outputs=outputs,
            inputs=input_objs,
            spending_addresses=kel_addresses,
            rotations=CHAIN.MAX_ROTATIONS_PER_TXN,
            fee=float(fee),
            txn_time=int(_time.time()),
            start_index=start_index,
        )

        await txn.verify(
            check_max_inputs=config.LatestBlock.block.index
            > CHAIN.CHECK_MAX_INPUTS_FORK,
            check_masternode_fee=config.LatestBlock.block.index
            >= CHAIN.CHECK_MASTERNODE_FEE_FORK,
            check_kel=config.LatestBlock.block.index >= CHAIN.CHECK_KEL_FORK,
            check_input_spent=True,
            check_multi_rotation=True,
            mempool=True,
        )
        if not dry_run:
            await cls._broadcast_mempool(config, txn)
        result = txn.to_dict()
        result["status"] = "ok"
        return result

    @classmethod
    async def _send_with_kel(
        cls,
        config,
        to,
        value,
        inputs=None,
        dry_run=False,
        exact_match=False,
        outputs=None,
    ):
        """KEL money spend extending the on-chain tip with a complete U/C pair.

        Hash-link rules require the next entry to be signed by the tip's
        *prerotated* key (Kn+1), not the tip key (Kn)::

            tip.public_key_hash      == U.prev_public_key_hash
            tip.prerotated_key_hash  == U.public_key_hash
            tip.twice_prerotated     == U.prerotated_key_hash

        Incomplete or mis-linked pairs are discarded at block time
        (``KELChainDiscard``).
        """
        import time as _time

        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CcPrivateKey

        from yadacoin.core.keyeventlog import KeyEventLog, verify_kel_step
        from yadacoin.core.keyrotation import NodeKeyRotationManager, derive_secure_path
        from yadacoin.core.transaction import (
            UNITS_PER_COIN,
            Input,
            NotEnoughMoneyException,
            Output,
            TooManyInputsException,
            Transaction,
            amount_units,
        )

        fee = 0.0
        if not outputs:
            outputs = [{"to": to, "value": float(value)}]
        payment_total = sum(amount_units(o["value"]) for o in outputs) + amount_units(fee)
        if payment_total <= 0:
            raise ValueError("payment value must be positive")

        kel_manager = config.kel_manager
        second_factor = getattr(kel_manager, "_second_factor", None) or ""
        if not second_factor:
            from yadacoin.core.keyrotation import _read_second_factor

            second_factor = _read_second_factor()
        if not second_factor:
            raise RuntimeError("SECOND_FACTOR required for KEL operator spend")

        # Resolve tip from K0 / inception — kel_anchor_* can lag or jump ahead of
        # the real chain after partial spends and must not be the sole lookup key.
        latest, tip_key, tip_pub = await cls._resolve_kel_spend_tip(config, kel_manager)
        if latest is None:
            raise RuntimeError(
                "no KEL tip found (on-chain or mempool) — cannot build operator spend pair"
            )
        if tip_key is None:
            raise RuntimeError(
                "KEL tip found but could not derive matching tip key material "
                f"(tip pkh={getattr(latest, 'public_key_hash', None)}) — "
                "check SECOND_FACTOR / kel_manager K0"
            )

        tip_pkh = getattr(latest, "public_key_hash", None) or ""
        tip_pre = getattr(latest, "prerotated_key_hash", None) or ""
        tip_twice = getattr(latest, "twice_prerotated_key_hash", None) or ""
        tip_counter = getattr(latest, "counter", None)
        inception = getattr(latest, "inception_public_key_hash", None) or tip_pkh
        if not tip_pkh or not tip_pre or not tip_twice:
            raise RuntimeError("KEL tip missing public_key_hash / prerotated hashes")

        # Verify tip_key material matches tip.public_key_hash.
        tip_addr = str(
            P2PKHBitcoinAddress.from_pubkey(
                CcPrivateKey(tip_key["private_key"]).public_key.format(compressed=True)
            )
        )
        if tip_addr != tip_pkh:
            raise RuntimeError(
                f"derived tip key address {tip_addr} != tip.public_key_hash {tip_pkh}"
            )

        # Kn+1 = tip prerotated (signs unconfirmed), Kn+2 = tip twice (confirming),
        # Kn+3 / Kn+4 derived for confirming pre/twice.
        kn1 = derive_secure_path(
            tip_key["private_key"], tip_key["chain_code"], second_factor
        )
        kn1_obj = CcPrivateKey(kn1["private_key"])
        kn1_pub = kn1_obj.public_key.format(compressed=True).hex()
        kn1_pkh = str(
            P2PKHBitcoinAddress.from_pubkey(kn1_obj.public_key.format(compressed=True))
        )
        if kn1_pkh != tip_pre:
            raise RuntimeError(
                f"derived Kn+1 {kn1_pkh} != tip.prerotated_key_hash {tip_pre} "
                "(SECOND_FACTOR or kel_anchor material out of sync)"
            )

        kn2 = derive_secure_path(kn1["private_key"], kn1["chain_code"], second_factor)
        kn2_obj = CcPrivateKey(kn2["private_key"])
        kn2_pub = kn2_obj.public_key.format(compressed=True).hex()
        kn2_pkh = str(
            P2PKHBitcoinAddress.from_pubkey(kn2_obj.public_key.format(compressed=True))
        )
        if kn2_pkh != tip_twice:
            raise RuntimeError(
                f"derived Kn+2 {kn2_pkh} != tip.twice_prerotated_key_hash {tip_twice}"
            )

        kn3 = derive_secure_path(kn2["private_key"], kn2["chain_code"], second_factor)
        kn3_obj = CcPrivateKey(kn3["private_key"])
        kn3_pkh = str(
            P2PKHBitcoinAddress.from_pubkey(kn3_obj.public_key.format(compressed=True))
        )
        kn4 = derive_secure_path(kn3["private_key"], kn3["chain_code"], second_factor)
        kn4_pkh = str(
            P2PKHBitcoinAddress.from_pubkey(
                CcPrivateKey(kn4["private_key"]).public_key.format(compressed=True)
            )
        )

        # UTXOs across full KEL identity; spend authorized by Kn+1 tip prerotated.
        kel_addresses = await KeyEventLog.get_kel_addresses(
            address=tip_pkh, onchain_only=True
        )
        if not kel_addresses:
            kel_addresses = frozenset({tip_pkh, tip_pre, tip_twice})

        utxo_result = await config.BU.get_unspent_outputs(
            tip_pkh,
            amount_needed=payment_total / UNITS_PER_COIN,
            min_value=0,
            max_utxos=CHAIN.MAX_INPUTS,
        )
        unspent = list(utxo_result.get("unspent_utxos") or [])
        if inputs:
            unspent = inputs
        if not unspent:
            raise NotEnoughMoneyException("not enough money")

        input_objs = []
        input_sum = 0
        seen = set()
        for u in unspent:
            uid = u.get("id") or u.get("transaction_signature")
            if not uid or uid in seen:
                continue  # pragma: no cover - py3.9 omits continue line event
            seen.add(uid)
            parent = await config.BU.get_transaction_by_id(uid, instance=True)
            if parent is None:
                continue
            credited = 0
            for out in parent.outputs or []:
                if float(out.value) <= 0:
                    continue
                if str(out.to) in kel_addresses:
                    credited += amount_units(out.value, historical=True)
            if credited <= 0:
                continue
            inp = Input(signature=uid)
            inp.input_txn = parent
            input_sum += credited
            input_objs.append(inp)
            if input_sum >= payment_total:
                break

        if input_sum < payment_total:
            raise NotEnoughMoneyException("not enough money")
        if len(input_objs) > CHAIN.MAX_INPUTS:
            raise TooManyInputsException(
                f"too many inputs: {len(input_objs)} > {CHAIN.MAX_INPUTS}"
            )

        change = (input_sum - payment_total) / UNITS_PER_COIN
        # Change + 0-value link to Kn+2 (U.prerotated must equal tip.twice).
        out_list = [Output(to=kn2_pkh, value=change if change > 0 else 0.0)]
        for o in outputs:
            out_list.append(Output(to=o["to"], value=float(o["value"])))

        _migration_pq_key, _migration_pq_pair = _pq_migration_material(config)

        txn_time = int(_time.time())
        u_counter = (int(tip_counter) + 1) if tip_counter is not None else None
        c_counter = (int(tip_counter) + 2) if tip_counter is not None else None

        # Unconfirmed: signed by Kn+1, extends tip.
        unconfirmed = Transaction(
            txn_time=txn_time,
            version=7,
            public_key=kn1_pub,
            inputs=input_objs,
            outputs=out_list,
            fee=float(fee),
            masternode_fee=0.0,
            prerotated_key_hash=kn2_pkh,
            twice_prerotated_key_hash=kn3_pkh,
            public_key_hash=kn1_pkh,
            prev_public_key_hash=tip_pkh,
            relationship="",
            relationship_hash="",
            rid="",
            dh_public_key="",
            counter=u_counter,
            inception_public_key_hash=inception,
        )
        unconfirmed.hash = await unconfirmed.generate_hash()
        unconfirmed.transaction_signature = NodeKeyRotationManager._sign(
            kn1["private_key"].hex(),
            unconfirmed.hash,
            pq_keypair=False,
        )

        # Confirming: signed by Kn+2, single out to Kn+3.
        confirming = Transaction(
            txn_time=txn_time,
            version=7,
            public_key=kn2_pub,
            inputs=[],
            outputs=[Output(to=kn3_pkh, value=0.0)],
            fee=0.0,
            masternode_fee=0.0,
            prerotated_key_hash=kn3_pkh,
            twice_prerotated_key_hash=kn4_pkh,
            public_key_hash=kn2_pkh,
            prev_public_key_hash=kn1_pkh,
            relationship="",
            relationship_hash="",
            rid="",
            dh_public_key="",
            counter=c_counter,
            inception_public_key_hash=inception,
        )
        confirming.hash = await confirming.generate_hash()
        confirming.transaction_signature = NodeKeyRotationManager._sign(
            kn2["private_key"].hex(),
            confirming.hash,
            pq_keypair=False,
        )

        # Fail fast if pair would be discarded at block selection.
        verify_kel_step(latest, unconfirmed, previous_onchain=True, latest_entry=latest)
        verify_kel_step(
            unconfirmed, confirming, previous_onchain=False, latest_entry=unconfirmed
        )

        check_max_inputs = config.LatestBlock.block.index > CHAIN.CHECK_MAX_INPUTS_FORK
        check_masternode_fee = (
            config.LatestBlock.block.index >= CHAIN.CHECK_MASTERNODE_FEE_FORK
        )
        check_kel = config.LatestBlock.block.index >= CHAIN.CHECK_KEL_FORK
        check_multi_rotation = (
            config.LatestBlock.block.index >= CHAIN.KEL_MULTI_ROTATION_FORK
        )

        await unconfirmed.verify(
            check_max_inputs=check_max_inputs,
            check_masternode_fee=check_masternode_fee,
            check_kel=check_kel,
            check_input_spent=True,
            check_multi_rotation=check_multi_rotation,
            mempool=True,
            batch_txns=[unconfirmed, confirming],
        )
        await confirming.verify(
            check_max_inputs=check_max_inputs,
            check_masternode_fee=check_masternode_fee,
            check_kel=check_kel,
            check_multi_rotation=check_multi_rotation,
            mempool=True,
            batch_txns=[unconfirmed, confirming],
        )

        if not dry_run:
            await cls._broadcast_mempool(config, unconfirmed)
            await cls._broadcast_mempool(config, confirming)
            # After U/C land on-chain tip becomes Kn+2; keep anchor ahead for next spend.
            try:
                config.kel_anchor_private_key = kn2["private_key"].hex()
                config.kel_anchor_chain_code = kn2["chain_code"].hex()
                config.kel_anchor_public_key = kn2_pub
                config.kel_anchor_address = kn2_pkh
            except Exception:
                pass

        result = unconfirmed.to_dict()
        result["confirming"] = confirming.to_dict()
        result["status"] = "ok"
        return result

    @classmethod
    async def build_multi_rotation_txn(
        cls,
        tip,
        keys,
        outputs,
        inputs=None,
        fee=0.0,
        masternode_fee=0.0,
        relationship="",
        txn_time=None,
    ):
        """Build one version 8 transaction that advances the KEL ``len(keys) - 2`` steps.

        ``keys`` is the forward-derived key chain starting at the key that
        signs the first rotation, i.e. the tip's *prerotated* key::

            keys[0] == Kn+1   (transaction signer)
            keys[1] == Kn+2   (first confirming element)
            ...

        Element *i* commits ``addr(keys[i])`` / ``addr(keys[i+1])`` /
        ``addr(keys[i+2])``; elements after 0 also reveal their public key and
        sign the transaction hash, which is what keeps a stolen Kn+1 from
        rotating the KEL without Kn+2.

        Deprecated test-only helper: it signs a version-8 transaction with
        secp256k1 keys, which is invalid on production networks.  Use
        ``yadacoin.core.pqv8.build_pq_multi_rotation_txn`` for real v8
        transactions.
        """
        import time as _time

        from bitcoin.wallet import P2PKHBitcoinAddress
        from yadacoin.core.config import Config

        if getattr(Config(), "network", "") != "regnet":
            raise ValueError(
                "legacy build_multi_rotation_txn is regnet test-only; "
                "use yadacoin.core.pqv8.build_pq_multi_rotation_txn"
            )
        from coincurve import PrivateKey as CcPrivateKey

        from yadacoin.core.chain import CHAIN
        from yadacoin.core.dualrotation import KELRotationElement
        from yadacoin.core.keyrotation import NodeKeyRotationManager
        from yadacoin.core.transaction import Output, Transaction

        rotations = len(keys) - 2
        if rotations < 2:
            raise ValueError(
                "multi-rotation requires at least 2 rotations (4 derived keys)"
            )
        if rotations > CHAIN.MAX_ROTATIONS_PER_TXN:
            raise ValueError(
                f"multi-rotation exceeds CHAIN.MAX_ROTATIONS_PER_TXN "
                f"({rotations} > {CHAIN.MAX_ROTATIONS_PER_TXN})"
            )

        def _material(index):
            key = CcPrivateKey(keys[index]["private_key"])
            formatted = key.public_key.format(compressed=True)
            return formatted.hex(), str(P2PKHBitcoinAddress.from_pubkey(formatted))

        tip_pkh = getattr(tip, "public_key_hash", None) or ""
        elements = []
        previous_key_hash = tip_pkh
        for index in range(rotations):
            public_key, public_key_hash = _material(index)
            _pre_key, prerotated_key_hash = _material(index + 1)
            _twice_key, twice_prerotated_key_hash = _material(index + 2)
            element = KELRotationElement(
                public_key_hash=public_key_hash,
                prerotated_key_hash=prerotated_key_hash,
                twice_prerotated_key_hash=twice_prerotated_key_hash,
                public_key=public_key,
                prev_public_key_hash=previous_key_hash,
            )
            elements.append(element)
            previous_key_hash = public_key_hash
        first = elements[0]
        tip_counter = getattr(tip, "counter", None)
        inception = getattr(tip, "inception_public_key_hash", None) or tip_pkh
        txn_inputs = list(inputs or [])

        # Same shape as the legacy unconfirmed half: change (or a zero-value
        # link) to the first prerotated key, plus the caller's payments.  The
        # fused transaction carries the confirming step's key reveal only — no
        # second output is required, since element[i].twice_prerotated_key_hash
        # already commits the key two steps ahead.
        payment_total = sum(float(o["value"]) for o in outputs) + float(fee)
        input_sum = sum(
            float(out.value)
            for inp in txn_inputs
            for out in (getattr(inp, "input_txn", None).outputs or [])
            if getattr(inp, "input_txn", None) is not None
        )
        change = float(input_sum - payment_total)
        out_list = []
        if txn_inputs:
            out_list.append(
                Output(
                    to=first.prerotated_key_hash, value=change if change > 0 else 0.0
                )
            )
        for o in outputs:
            out_list.append(Output(to=o["to"], value=float(o["value"])))

        relationship_hash = ""
        if relationship:  # pragma: no cover - exercised by live send path
            import hashlib

            raw = (
                relationship.to_string()
                if hasattr(relationship, "to_string")
                else relationship
            )
            relationship_hash = hashlib.sha256(raw.encode()).digest().hex()

        txn = Transaction(
            txn_time=int(txn_time or _time.time()),
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key=_material(0)[0],
            inputs=txn_inputs,
            outputs=out_list,
            fee=float(fee),
            masternode_fee=float(masternode_fee),
            relationship=relationship,
            relationship_hash=relationship_hash,
            counter=(int(tip_counter) + 1) if tip_counter is not None else None,
            inception_public_key_hash=inception,
            rotations=elements,
        )
        txn.hash = await txn.generate_hash()
        txn.transaction_signature = NodeKeyRotationManager._sign(
            (
                keys[0]["private_key"].hex()
                if isinstance(keys[0]["private_key"], bytes)
                else keys[0]["private_key"]
            ),
            txn.hash,
        )
        for index, element in enumerate(elements):
            if index == 0:
                continue
            private_key = keys[index]["private_key"]
            element.signature = NodeKeyRotationManager._sign(
                private_key.hex() if isinstance(private_key, bytes) else private_key,
                txn.hash,
            )
        # Element signatures are not part of the hash (they sign it), so the
        # hash computed above stays valid.
        txn.validate_rotations_structure()
        txn.verify_rotation_signatures()
        return txn

    @classmethod
    async def clean_mempool(cls, config):
        if not hasattr(config, "last_mempool_clean"):
            config.last_mempool_clean = 0

        await config.mongo.async_db.failed_transactions.delete_many(
            {"txn.time": {"$lte": time.time() - 60 * 60 * 24 * 30}}
        )

        to_delete = []
        txns_to_clean = config.mongo.async_db.miner_transactions.find(
            {"time": {"$gte": config.last_mempool_clean}}
        )
        async for txn_to_clean in txns_to_clean:
            for x in txn_to_clean.get("inputs"):
                if await config.BU.is_input_spent(x["id"], txn_to_clean["public_key"]):
                    to_delete.append(
                        {
                            "reason": "MempoolCleaner: Input already spent",
                            "txn": txn_to_clean,
                        }
                    )
                    continue
            if await config.mongo.async_db.blocks.find_one(
                {"transactions.id": txn_to_clean["id"]}
            ):
                to_delete.append(
                    {
                        "reason": "MempoolCleaner: Transaction already in blockchain",
                        "txn": txn_to_clean,
                    }
                )

        txns_to_clean = config.mongo.async_db.miner_transactions.find(
            {
                "time": {"$lte": time.time() - 60 * 60 * 24},
                "never_expire": {"$ne": True},
            }
        )
        async for txn_to_clean in txns_to_clean:
            to_delete.append(  # pragma: no cover
                {"reason": "MempoolCleaner: Transaction expired", "txn": txn_to_clean}
            )

        for txn in to_delete:
            await config.mongo.async_db.failed_transactions.insert_one(txn)
            await config.mongo.async_db.miner_transactions.delete_many(
                {"id": txn["txn"]["id"]}
            )

        config.last_mempool_clean = time.time()

    @classmethod
    async def _onchain_kel_tip_pkh(cls, config, inception_pkh):
        pipeline = [
            {"$match": {"transactions.inception_public_key_hash": inception_pkh}},
            {"$unwind": "$transactions"},
            {"$match": {"transactions.inception_public_key_hash": inception_pkh}},
            {"$sort": {"transactions.counter": -1}},
            {"$limit": 1},
            {
                "$project": {
                    "_id": 0,
                    "pkh": {
                        "$ifNull": [
                            "$transactions.rotations.0.public_key_hash",
                            "$transactions.public_key_hash",
                        ]
                    },
                }
            },
        ]
        rows = await config.mongo.async_db.blocks.aggregate(pipeline).to_list(
            length=None
        )
        return rows[0].get("pkh") if rows else None

    @classmethod
    async def clean_unreachable_kel_mempool(cls, config, grace_seconds=3600):
        """Remove KEL mempool entries that cannot be reached from the on-chain tip.

        For each inception with counter-tagged mempool entries, an entry is
        reachable when its prev_public_key_hash is the on-chain tip (or an
        already-reachable mempool entry), or when it is a root (no prev, or a
        recovery inception).  Entries that stay unreachable past the grace
        period are moved to failed_transactions.  The grace period lets
        out-of-order pairs arrive before their predecessor.
        """
        coll = config.mongo.async_db.miner_transactions
        inceptions = await coll.distinct(
            "inception_public_key_hash",
            {
                "inception_public_key_hash": {"$nin": [None, ""]},
                "counter": {"$ne": None},
            },
        )
        cutoff = time.time() - grace_seconds
        removed = 0
        for inception_pkh in inceptions:
            entries = [
                d
                async for d in coll.find(
                    {
                        "inception_public_key_hash": inception_pkh,
                        "counter": {"$ne": None},
                    }
                )
            ]
            if not entries:
                continue
            tip_pkh = await cls._onchain_kel_tip_pkh(config, inception_pkh)
            reachable_pkhs = {tip_pkh} if tip_pkh else set()
            reachable_sigs = set()
            changed = True
            while changed:
                changed = False
                for d in entries:
                    sig = d.get("id")
                    if sig in reachable_sigs:
                        continue
                    from yadacoin.core.dualrotation import document_kel_field

                    prev = document_kel_field(d, "prev_public_key_hash") or ""
                    rel = d.get("relationship")
                    root = not prev or (isinstance(rel, dict) and "recovers" in rel)
                    if root or prev in reachable_pkhs:
                        reachable_sigs.add(sig)
                        pkh = document_kel_field(d, "public_key_hash") or ""
                        if pkh:
                            reachable_pkhs.add(pkh)
                        changed = True
            for d in entries:
                if d.get("id") in reachable_sigs:
                    continue
                seen = d.get("time") or d.get("first_seen") or 0
                if seen > cutoff:
                    continue
                await config.mongo.async_db.failed_transactions.insert_one(
                    {
                        "reason": "MempoolCleaner: unreachable KEL entry",
                        "txn": d,
                        "first_seen": d.get("first_seen") or d.get("time"),
                    }
                )
                await coll.delete_many({"id": d.get("id")})
                removed += 1
        if removed:
            config.app_log.info(
                f"[CLEANER] Removed {removed} unreachable KEL mempool entries."
            )
        return removed

    @classmethod
    async def clean_txn_tracking(cls, config):
        """
        Removes old transaction confirmations from `txn_tracking` that are older than 24 hours.

        - Ensures that peers are not storing unnecessary old transaction confirmations.
        - Runs after `clean_mempool` to synchronize data cleanup.
        - If all transactions under a peer (`rid`) are too old, the entry is deleted entirely.
        """

        cutoff_time = int(time.time()) - 60 * 60 * 24

        async for doc in config.mongo.async_db.txn_tracking.find():
            updated_transactions = {
                txn_id: timestamp
                for txn_id, timestamp in doc["transactions"].items()
                if timestamp > cutoff_time
            }

            if updated_transactions:
                await config.mongo.async_db.txn_tracking.update_one(
                    {"rid": doc["rid"]},
                    {"$set": {"transactions": updated_transactions}},
                )
            else:
                await config.mongo.async_db.txn_tracking.delete_one({"rid": doc["rid"]})

        config.app_log.info(f"[CLEANER] Removed old transaction confirmations.")

    @classmethod
    async def rebroadcast_mempool(cls, config, include_zero=False, send_to_all=False):
        """
        Rebroadcasts transactions from the mempool to peers who have not yet confirmed them.

        - Runs every 3 minutes to ensure new peers receive transactions.
        - Uses `txn_tracking` in MongoDB to avoid sending transactions to peers who already confirmed them.
        - Can include zero-value transactions if `include_zero=True`.

        This ensures efficient transaction propagation while minimizing redundant data transfer.
        """

        from yadacoin.core.transaction import Transaction

        query = {"outputs.value": {"$gt": 0}}
        if include_zero:
            query = {}

        async for txn in config.mongo.async_db.miner_transactions.find(query):
            x = Transaction.from_dict(txn)

            confirmed_peers = await config.mongo.async_db.txn_tracking.find(
                {f"transactions.{x.transaction_signature}": {"$exists": True}}
            ).to_list(length=None)

            confirmed_rids = {peer["rid"] for peer in confirmed_peers}

            async for peer_stream in config.peer.get_sync_peers():
                if peer_stream.peer.rid in confirmed_rids and not send_to_all:
                    config.app_log.debug(
                        f"[MEMPOOL] Skipping {peer_stream.peer.rid} - already confirmed."
                    )
                    continue

                await config.nodeShared.write_params(
                    peer_stream, "newtxn", {"transaction": x.to_dict()}
                )

                if peer_stream.peer.protocol_version > 1:
                    config.nodeClient.retry_messages[
                        (peer_stream.peer.rid, "newtxn", x.transaction_signature)
                    ] = {"transaction": x.to_dict()}

                await asyncio.sleep(1)

    @classmethod
    async def rebroadcast_failed(cls, config, id):
        from yadacoin.core.transaction import Transaction

        async for txn in config.mongo.async_db.failed_transactions.find(
            {"txn.id": id.replace(" ", "+")}
        ):
            x = Transaction.from_dict(txn["txn"])
            async for peer_stream in config.peer.get_sync_peers():
                await config.nodeShared.write_params(
                    peer_stream, "newtxn", {"transaction": x.to_dict()}
                )
                if peer_stream.peer.protocol_version > 1:
                    config.nodeClient.retry_messages[
                        (peer_stream.peer.rid, "newtxn", x.transaction_signature)
                    ] = {"transaction": x.to_dict()}
                time.sleep(0.1)

    @classmethod
    async def get_current_smart_contract_txns(cls, config, start_index):
        return config.mongo.async_db.blocks.aggregate(
            [
                {
                    "$match": {
                        "transactions": {
                            "$elemMatch": {
                                "relationship.smart_contract.expiry": {
                                    "$gt": start_index
                                }
                            }
                        }
                    }
                },
                {"$unwind": "$transactions"},
                {
                    "$match": {
                        "transactions.relationship.smart_contract.expiry": {
                            "$gt": start_index
                        }
                    }
                },
                {"$sort": {"transactions.time": 1}},
            ]
        )

    @classmethod
    async def get_expired_smart_contract_txns(cls, config, start_index):
        return config.mongo.async_db.blocks.aggregate(
            [
                {
                    "$match": {
                        "transactions.relationship.smart_contract.expiry": start_index
                    }
                },
                {"$unwind": "$transactions"},
                {
                    "$match": {
                        "transactions.relationship.smart_contract.expiry": start_index
                    }
                },
                {"$sort": {"index": 1, "transactions.time": 1}},
            ]
        )

    @classmethod
    async def get_trigger_txns(
        cls, config, smart_contract_txn, start_index=None, end_index=None
    ):
        match = {
            "$and": [
                {
                    "transactions": {
                        "$elemMatch": {
                            "relationship.smart_contract": {"$exists": False}
                        }
                    }
                },
                {
                    "transactions": {
                        "$elemMatch": {
                            "public_key": {
                                "$ne": smart_contract_txn.relationship.identity.public_key
                            }
                        }
                    }
                },
            ],
            "transactions.requested_rid": smart_contract_txn.requested_rid,
        }
        if start_index and end_index:
            match["index"] = {"$gte": start_index, "$lt": end_index}
        match2 = {
            "transactions.relationship.smart_contract": {"$exists": False},
            "transactions.requested_rid": smart_contract_txn.requested_rid,
            "transactions.public_key": {
                "$ne": smart_contract_txn.relationship.identity.public_key
            },
        }
        trigger_txn_blocks = config.mongo.async_db.blocks.aggregate(
            [
                {"$match": match},
                {"$unwind": "$transactions"},
                {"$match": match2},
                {"$sort": {"transactions.fee": -1, "transactions.time": 1}},
            ]
        )
        async for x in trigger_txn_blocks:
            yield x

    @classmethod
    def get_transaction_objs_list(cls, transaction_objs):
        return [y for x in list(transaction_objs.values()) for y in x]

    @classmethod
    async def combine_oldest_transactions(cls, config):
        address = config.kel_anchor_address
        combined_address = config.combined_address
        config.app_log.info("Combining oldest transactions process started.")
        total_value = 0
        oldest_transactions = []
        pending_used_inputs = {}

        # Check for transactions already in mempool
        mempool_txns = await config.mongo.async_db.miner_transactions.find(
            {"outputs.to": address}
        ).to_list(None)

        for txn in mempool_txns:
            for input_tx in txn["inputs"]:
                pending_used_inputs[input_tx["id"]] = txn["_id"]

        # Retrieve oldest transactions
        async for txn in config.BU.get_wallet_unspent_transactions_for_dusting(address):
            if txn["id"] not in pending_used_inputs:
                oldest_transactions.append(txn)
                if len(oldest_transactions) >= 100:
                    break

        config.app_log.info(
            "Found {} oldest transactions for combination.".format(
                len(oldest_transactions)
            )
        )

        # Additional check: if the number of transactions is less than 100, do not generate a transaction
        if len(oldest_transactions) < 100:
            config.app_log.info("Insufficient number of transactions to combine.")
            return

        for txn in oldest_transactions:
            for output in txn["outputs"]:
                if output["to"] == address:
                    total_value += float(output["value"])

        config.app_log.info(
            "Total value of oldest transactions: {}.".format(total_value)
        )

        try:
            result = await cls.send(
                config=config,
                to=combined_address,
                value=total_value,
                from_address=address,
                inputs=oldest_transactions,
                exact_match=False,
            )
            if "status" in result and result["status"] == "error":
                config.app_log.error(
                    "Error combining oldest transactions: {}".format(result["message"])
                )
            else:
                config.app_log.info("Successfully combined oldest transactions.")
        except Exception as e:
            config.app_log.error(
                "Error combining oldest transactions: {}".format(str(e))
            )
