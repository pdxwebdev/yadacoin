"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

# KEL announcement-transaction helpers shared by plugins that publish a
# relationship via a KEL rotation (v7 UNCONFIRMED+CONFIRMING pairs and the
# height-gated v8 fused rotation).  Extracted from the fileannouncement
# plugin so secretvault (and other plugins) can anchor records on chain
# without depending on each other.

import asyncio
import hashlib
import time
from logging import getLogger
from typing import Optional

from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey as CoincurvePrivateKey

from yadacoin.core import pqcrypto
from yadacoin.core.chain import CHAIN
from yadacoin.core.dualrotation import KELRotationElement
from yadacoin.core.keyeventlog import KeyEventFlag, KeyEventLog, classify_key_event_flag
from yadacoin.core.keyrotation import NodeKeyRotationManager, derive_secure_path
from yadacoin.core.pqaddress import is_pq_address
from yadacoin.core.pqcrypto import pq_seed_from_material
from yadacoin.core.pqkeychain import pq_kel_key
from yadacoin.core.pqv8 import build_pq_multi_rotation_txn
from yadacoin.core.transaction import NotEnoughMoneyException, Transaction

app_log = getLogger("tornado.application")


class KelAnnouncementError(Exception):
    """Raised when a KEL announcement transaction cannot be built/broadcast."""


async def _broadcast(config, txn: Transaction):
    await config.mongo.async_db.miner_transactions.replace_one(
        {"id": txn.transaction_signature}, txn.to_dict(), upsert=True
    )
    confirming = getattr(txn, "confirming_txn", None)
    if confirming is not None:
        await config.mongo.async_db.miner_transactions.replace_one(
            {"id": confirming.transaction_signature},
            confirming.to_dict(),
            upsert=True,
        )
    successor = getattr(txn, "v8_successor", None)
    if successor is not None:
        await config.mongo.async_db.miner_transactions.replace_one(
            {"id": successor.transaction_signature},
            successor.to_dict(),
            upsert=True,
        )
    peer = getattr(config, "peer", None)
    node_shared = getattr(config, "nodeShared", None)
    node_client = getattr(config, "nodeClient", None)
    if not peer or not node_shared:
        return
    try:
        confirming = getattr(txn, "confirming_txn", None)
        package = [txn]
        if confirming is not None:
            package.append(confirming)
        successor = getattr(txn, "v8_successor", None)
        if successor is not None:
            package.append(successor)
        payload = (
            {"transactions": [item.to_dict() for item in package]}
            if len(package) > 1
            else {"transaction": txn.to_dict()}
        )
        async for peer_stream in peer.get_sync_peers():
            await node_shared.write_params(peer_stream, "newtxn", payload)
            if node_client and getattr(peer_stream.peer, "protocol_version", 1) > 1:
                for item in package:
                    node_client.retry_messages[
                        (
                            peer_stream.peer.rid,
                            "newtxn",
                            item.transaction_signature,
                        )
                    ] = payload
    except Exception as exc:
        app_log.warning("file announcement broadcast failed: %s", exc)


def _pq_master(config, second_factor):
    seed = _as_str(getattr(config, "seed", ""))
    if not seed or not second_factor:
        raise KelAnnouncementError("missing seed/second factor for PQ KEL")
    return pq_seed_from_material(seed, second_factor)


def _pq_keys(config, second_factor, index, count=4):
    master = _pq_master(config, second_factor)
    return [
        pq_kel_key(master, second_factor, index + offset) for offset in range(count)
    ]


def _pq_to_material(key):
    private_key, public_key, address = key
    return {
        "private_key": private_key,
        "public_key": public_key,
        "public_key_hex": public_key.hex(),
        "address": address,
    }


def _key_pub_addr(key):
    pub = CoincurvePrivateKey(key["private_key"]).public_key.format(compressed=True)
    return pub.hex(), str(P2PKHBitcoinAddress.from_pubkey(pub))


def _rel_hash(relationship):
    if not relationship:
        return ""
    if hasattr(relationship, "to_string") and callable(relationship.to_string):
        preimage = relationship.to_string()
    else:
        preimage = relationship
    return hashlib.sha256(preimage.encode()).digest().hex()


def _as_str(value):
    return value if isinstance(value, str) else ""


def _kel_material(config):
    mgr = getattr(config, "kel_manager", None)
    k0 = getattr(mgr, "_k0", None) if mgr is not None else None
    second_factor = _as_str(
        getattr(mgr, "_second_factor", None) if mgr is not None else ""
    )
    if k0 and second_factor:
        return k0, second_factor
    raise KelAnnouncementError(
        "node KEL is not initialized; file announcements require key rotation continuity"
    )


def _k0_from_seed(config, second_factor):
    """Re-derive K0 the same way NodeKeyRotationManager and keyrotation handlers do."""
    seed = _as_str(getattr(config, "seed", ""))
    if not seed or not second_factor:
        return None
    from bip32utils import BIP32Key
    from mnemonic import Mnemonic

    entropy = Mnemonic("english").to_entropy(seed)
    root = BIP32Key.fromEntropy(entropy)
    return derive_secure_path(root.PrivateKey(), root.ChainCode(), second_factor)


def _walk_to_address(start_key, second_factor, target_addr, max_steps=512):
    """Derive forward from *start_key* until P2PKH matches *target_addr*."""
    cur = start_key
    pub, addr = _key_pub_addr(cur)
    if addr == target_addr:
        return cur, pub, addr
    for _ in range(max_steps):
        cur = derive_secure_path(cur["private_key"], cur["chain_code"], second_factor)
        pub, addr = _key_pub_addr(cur)
        if addr == target_addr:
            return cur, pub, addr
    return None, None, None


async def _find_confirming_for(config, unconfirmed_txn) -> Optional[object]:
    """Find CONFIRMING sibling of *unconfirmed_txn* on-chain or in mempool."""
    tip_pkh = getattr(unconfirmed_txn, "public_key_hash", None) or ""
    tip_prerot = getattr(unconfirmed_txn, "prerotated_key_hash", None) or ""
    if not tip_pkh or not tip_prerot:
        return None
    from yadacoin.core.dualrotation import mongo_transaction_match

    query = mongo_transaction_match(
        "",
        {
            "prev_public_key_hash": tip_pkh,
            "public_key_hash": tip_prerot,
        },
    )
    try:
        doc = await config.mongo.async_db.miner_transactions.find_one(query)
        if doc:
            txn = Transaction.from_dict(doc)
            if classify_key_event_flag(txn) == KeyEventFlag.CONFIRMING:
                return txn
    except Exception:
        pass
    try:
        pipeline = [
            {
                "$match": {
                    "$or": [
                        {"transactions.rotations.prev_public_key_hash": tip_pkh},
                        {"transactions.prev_public_key_hash": tip_pkh},
                    ]
                }
            },
            {"$unwind": "$transactions"},
            {
                "$match": {
                    "$and": [
                        {
                            "$or": [
                                {
                                    "transactions.rotations.prev_public_key_hash": tip_pkh
                                },
                                {"transactions.prev_public_key_hash": tip_pkh},
                            ]
                        },
                        {
                            "$or": [
                                {"transactions.rotations.public_key_hash": tip_prerot},
                                {"transactions.public_key_hash": tip_prerot},
                            ]
                        },
                    ]
                }
            },
            {"$limit": 1},
        ]
        async for row in config.mongo.async_db.blocks.aggregate(pipeline):
            txn = Transaction.from_dict(row["transactions"])
            if classify_key_event_flag(txn) == KeyEventFlag.CONFIRMING:
                return txn
    except Exception:
        pass
    return None


async def _broadcast_confirming_only(config, confirming: Transaction):
    await config.mongo.async_db.miner_transactions.replace_one(
        {"id": confirming.transaction_signature}, confirming.to_dict(), upsert=True
    )
    peer = getattr(config, "peer", None)
    node_shared = getattr(config, "nodeShared", None)
    node_client = getattr(config, "nodeClient", None)
    if not peer or not node_shared:
        return
    try:
        async for peer_stream in peer.get_sync_peers():
            payload = {"transaction": confirming.to_dict()}
            await node_shared.write_params(peer_stream, "newtxn", payload)
            if node_client and getattr(peer_stream.peer, "protocol_version", 1) > 1:
                node_client.retry_messages[
                    (
                        peer_stream.peer.rid,
                        "newtxn",
                        confirming.transaction_signature,
                    )
                ] = payload
    except Exception as exc:
        app_log.warning("confirming KEL broadcast failed: %s", exc)


async def _synthesize_confirming(config, unconfirmed, k0, second_factor):
    """Build+broadcast CONFIRMING sibling for a stuck UNCONFIRMED tip."""
    child_addr = getattr(unconfirmed, "prerotated_key_hash", None) or ""
    gc_addr = getattr(unconfirmed, "twice_prerotated_key_hash", None) or ""
    tip_pkh = getattr(unconfirmed, "public_key_hash", None) or ""
    if not child_addr or not gc_addr or not tip_pkh:
        raise KelAnnouncementError(
            "UNCONFIRMED KEL tip is missing rotation hashes; cannot auto-confirm"
        )
    child, child_pub, child_got = _walk_to_address(k0, second_factor, child_addr)
    if child is None or child_got != child_addr:
        raise KelAnnouncementError(
            "cannot derive confirming signer for UNCONFIRMED KEL tip"
        )
    grandchild = derive_secure_path(
        child["private_key"], child["chain_code"], second_factor
    )
    _gpub, g_got = _key_pub_addr(grandchild)
    if g_got != gc_addr:
        raise KelAnnouncementError(
            "derived grandchild does not match UNCONFIRMED twice_prerotated_key_hash"
        )
    great_grandchild = derive_secure_path(
        grandchild["private_key"], grandchild["chain_code"], second_factor
    )
    _ggc_pub, ggc_addr = _key_pub_addr(great_grandchild)
    inception_pkh = getattr(unconfirmed, "inception_public_key_hash", None) or tip_pkh
    counter = int(getattr(unconfirmed, "counter", 0) or 0) + 1
    confirming = Transaction(
        txn_time=int(time.time()),
        public_key=child_pub,
        outputs=[{"to": gc_addr, "value": 0.0}],
        inputs=[],
        fee=0.0,
        masternode_fee=0.0,
        version=7,
        prerotated_key_hash=gc_addr,
        twice_prerotated_key_hash=ggc_addr,
        public_key_hash=child_addr,
        prev_public_key_hash=tip_pkh,
        relationship="",
        relationship_hash="",
        rid="",
        dh_public_key="",
        counter=counter,
        inception_public_key_hash=inception_pkh,
    )
    await _sign_kel_txn(confirming, child["private_key"], fee=0.0)
    unconfirmed.confirming_txn = confirming
    await _broadcast(config, unconfirmed)
    app_log.info(
        "fileannouncement: auto-broadcast CONFIRMING KEL for stuck tip %s → %s",
        tip_pkh[:16],
        (
            confirming.transaction_signature[:24]
            if confirming.transaction_signature
            else ""
        ),
    )
    return confirming


async def _ordered_kel(config, k0_pub):
    kel = await KeyEventLog.build_from_public_key(k0_pub)
    if not kel:
        return []
    # build_from_public_key may append mempool out of counter order
    try:
        return sorted(
            list(kel),
            key=lambda t: (
                int(getattr(t, "counter", 0) or 0),
                0 if classify_key_event_flag(t) == KeyEventFlag.CONFIRMING else 1,
            ),
        )
    except Exception:
        return list(kel)


async def _next_kel_signer(config):
    """Return K_{n+1} material that must sign the next UNCONFIRMED KEL event.

    If the tip is UNCONFIRMED (confirming sibling missing or not yet visible),
    locate or synthesize the CONFIRMING rotation so announcements can continue
    without waiting for the user to mine/retry.
    """
    k0, second_factor = _kel_material(config)
    seeded = _k0_from_seed(config, second_factor)
    if seeded is not None:
        k0 = seeded
    k0_pub, _k0_addr = _key_pub_addr(k0)
    kel = await _ordered_kel(config, k0_pub)
    if not kel:
        raise KelAnnouncementError(
            "no key event log found for this node; cannot rotate for continuity"
        )
    latest = kel[-1]
    if classify_key_event_flag(latest) == KeyEventFlag.UNCONFIRMED:
        confirming = await _find_confirming_for(config, latest)
        if confirming is None:
            confirming = await _synthesize_confirming(config, latest, k0, second_factor)
        latest = confirming
        kel2 = await _ordered_kel(config, k0_pub)
        if kel2 and classify_key_event_flag(kel2[-1]) != KeyEventFlag.UNCONFIRMED:
            latest = kel2[-1]

    if classify_key_event_flag(latest) == KeyEventFlag.UNCONFIRMED:
        raise KelAnnouncementError(
            "KEL tip is still UNCONFIRMED after auto-confirm attempt; "
            "wait for the confirming rotation to propagate, then retry"
        )

    target = latest.prerotated_key_hash

    if target and is_pq_address(target):
        master = _pq_master(config, second_factor)
        hint = int(getattr(latest, "counter", 0) or 0)
        found = None
        for index in range(max(0, hint - 8), hint + 128):
            key = pq_kel_key(master, second_factor, index)
            if key[2] == target:
                found = (index, key)
                break
        if found is None:
            raise KelAnnouncementError(
                "cannot locate PQ KEL index for prerotated_key_hash"
            )
        index, signer_key = found
        keys = _pq_keys(config, second_factor, index, 4)
        inception_pkh = (
            getattr(latest, "inception_public_key_hash", None) or kel[0].public_key_hash
        )
        return {
            "pq_mode": True,
            "pq_index": index,
            "pq_signer": _pq_to_material(keys[0]),
            "pq_child": _pq_to_material(keys[1]),
            "pq_grandchild": _pq_to_material(keys[2]),
            "pq_great_grandchild": _pq_to_material(keys[3]),
            "signer_pub": signer_key[1].hex(),
            "signer_addr": signer_key[2],
            "prev_public_key_hash": latest.public_key_hash,
            "inception_public_key_hash": inception_pkh,
            "counter": int(getattr(latest, "counter", 0) or 0) + 1,
            "tip_counter": int(getattr(latest, "counter", 0) or 0),
            "latest_tip_pkh": target,
            "second_factor": second_factor,
        }

    signer, signer_pub, signer_addr = None, None, None

    # Prefer the live kel_anchor when it already is the pre-committed next signer.
    anchor_addr = _as_str(getattr(config, "kel_anchor_address", ""))
    anchor_priv = _as_str(getattr(config, "kel_anchor_private_key", ""))
    anchor_cc = _as_str(getattr(config, "kel_anchor_chain_code", ""))
    if target and anchor_addr == target and anchor_priv and anchor_cc:
        try:
            signer = {
                "private_key": bytes.fromhex(anchor_priv),
                "chain_code": bytes.fromhex(anchor_cc),
            }
            signer_pub, signer_addr = _key_pub_addr(signer)
        except Exception:
            signer = None

    if signer is None:
        signer, signer_pub, signer_addr = _walk_to_address(k0, second_factor, target)
    if signer is None or signer_addr != target:
        raise KelAnnouncementError(
            "derived next signer does not match KEL prerotated_key_hash"
        )
    child = derive_secure_path(
        signer["private_key"], signer["chain_code"], second_factor
    )
    grandchild = derive_secure_path(
        child["private_key"], child["chain_code"], second_factor
    )
    great_grandchild = derive_secure_path(
        grandchild["private_key"], grandchild["chain_code"], second_factor
    )
    inception_pkh = (
        getattr(latest, "inception_public_key_hash", None) or kel[0].public_key_hash
    )
    next_counter = int(getattr(latest, "counter", 0) or 0) + 1
    return {
        "signer": signer,
        "signer_pub": signer_pub,
        "signer_addr": signer_addr,
        "child": child,
        "grandchild": grandchild,
        "great_grandchild": great_grandchild,
        "prev_public_key_hash": latest.public_key_hash,
        "inception_public_key_hash": inception_pkh,
        "counter": next_counter,
        "second_factor": second_factor,
    }


def _drop_zero_self_change(txn, prerotated_addr):
    txn.outputs = [
        o
        for o in txn.outputs
        if not (float(o.value) == 0.0 and o.to != prerotated_addr)
    ]


async def _sign_kel_txn(txn, priv_bytes, fee=0.0):
    if fee and float(fee) > 0:
        txn.fee = float(fee)
        try:
            await txn.do_money()
        except NotEnoughMoneyException as exc:
            raise KelAnnouncementError(
                "not enough money to pay transaction fee"
            ) from exc
        _drop_zero_self_change(txn, txn.prerotated_key_hash)
    txn.hash = await txn.generate_hash()
    txn.transaction_signature = NodeKeyRotationManager._sign(priv_bytes.hex(), txn.hash)
    return txn


async def _generate_txn(config, relationship, fee=0.0):
    """Build an UNCONFIRMED+CONFIRMING KEL pair so the announcement rotates the key."""
    height = int(
        getattr(getattr(config, "LatestBlock", None), "block", None).index
        if getattr(getattr(config, "LatestBlock", None), "block", None)
        else 0
    )
    if CHAIN.multi_rotation_fork_active(height):
        return await _generate_v8_txn(config, relationship, fee)
    keys = await _next_kel_signer(config)
    child_pub, child_addr = _key_pub_addr(keys["child"])
    _gc_pub, gc_addr = _key_pub_addr(keys["grandchild"])
    _ggc_pub, ggc_addr = _key_pub_addr(keys["great_grandchild"])
    now = int(time.time())

    unconfirmed = Transaction(
        txn_time=now,
        public_key=keys["signer_pub"],
        outputs=[{"to": child_addr, "value": 0.0}],
        inputs=[],
        fee=float(fee or 0.0),
        masternode_fee=0.0,
        version=7,
        prerotated_key_hash=child_addr,
        twice_prerotated_key_hash=gc_addr,
        public_key_hash=keys["signer_addr"],
        prev_public_key_hash=keys["prev_public_key_hash"],
        relationship=relationship,
        relationship_hash=_rel_hash(relationship),
        rid="",
        dh_public_key="",
        counter=keys["counter"],
        inception_public_key_hash=keys["inception_public_key_hash"],
    )
    await _sign_kel_txn(unconfirmed, keys["signer"]["private_key"], fee=fee)

    confirming = Transaction(
        txn_time=now,
        public_key=child_pub,
        outputs=[{"to": gc_addr, "value": 0.0}],
        inputs=[],
        fee=0.0,
        masternode_fee=0.0,
        version=7,
        prerotated_key_hash=gc_addr,
        twice_prerotated_key_hash=ggc_addr,
        public_key_hash=child_addr,
        prev_public_key_hash=keys["signer_addr"],
        relationship="",
        relationship_hash="",
        rid="",
        dh_public_key="",
        counter=keys["counter"] + 1,
        inception_public_key_hash=keys["inception_public_key_hash"],
    )
    await _sign_kel_txn(confirming, keys["child"]["private_key"], fee=0.0)

    unconfirmed.confirming_txn = confirming
    return unconfirmed


async def _generate_v8_txn(config, relationship, fee=0.0):
    """Height-gated v8 KEL rotation for file announcements."""
    from types import SimpleNamespace

    keys = await _next_kel_signer(config)
    now = int(time.time())
    if keys.get("pq_mode"):
        tip = SimpleNamespace(
            public_key_hash=keys["latest_tip_pkh"],
            counter=keys["tip_counter"],
            inception_public_key_hash=keys["inception_public_key_hash"],
        )
        txn = await build_pq_multi_rotation_txn(
            tip=tip,
            seed_material=_pq_master(config, keys["second_factor"]),
            second_factor=keys["second_factor"],
            outputs=[{"to": keys["pq_child"]["address"], "value": 0.0}],
            rotations=2,
            fee=0.0,
            masternode_fee=0.0,
            relationship=relationship,
            txn_time=now,
            start_index=keys["pq_index"],
        )
        txn.counter = keys["counter"]
        return txn

    sf = keys["second_factor"]
    pq = _pq_keys(config, sf, keys["counter"], 4)
    p0, p1, p2, p3 = pq
    child = keys["child"]
    child_pub, child_addr = _key_pub_addr(child)
    inception_pkh = keys["inception_public_key_hash"]

    unconfirmed = Transaction(
        txn_time=now,
        public_key=keys["signer_pub"],
        outputs=[{"to": child_addr, "value": 0.0}],
        inputs=[],
        fee=float(fee or 0.0),
        masternode_fee=0.0,
        version=7,
        prerotated_key_hash=child_addr,
        twice_prerotated_key_hash=p0[2],
        public_key_hash=keys["signer_addr"],
        prev_public_key_hash=keys["prev_public_key_hash"],
        relationship=relationship,
        relationship_hash=_rel_hash(relationship),
        rid="",
        dh_public_key="",
        counter=keys["counter"],
        inception_public_key_hash=inception_pkh,
    )
    await _sign_kel_txn(unconfirmed, keys["signer"]["private_key"], fee=fee)

    confirming = Transaction(
        txn_time=now,
        public_key=child_pub,
        outputs=[{"to": p0[2], "value": 0.0}],
        inputs=[],
        fee=0.0,
        masternode_fee=0.0,
        version=7,
        prerotated_key_hash=p0[2],
        twice_prerotated_key_hash=p1[2],
        public_key_hash=child_addr,
        prev_public_key_hash=keys["signer_addr"],
        relationship="",
        relationship_hash="",
        rid="",
        dh_public_key="",
        counter=keys["counter"] + 1,
        inception_public_key_hash=inception_pkh,
    )
    await _sign_kel_txn(confirming, child["private_key"], fee=0.0)

    rotations = [
        KELRotationElement(
            public_key_hash=p0[2],
            prerotated_key_hash=p1[2],
            twice_prerotated_key_hash=p2[2],
            public_key=p0[1].hex(),
            prev_public_key_hash=child_addr,
        ),
        KELRotationElement(
            public_key_hash=p1[2],
            prerotated_key_hash=p2[2],
            twice_prerotated_key_hash=p3[2],
            public_key=p1[1].hex(),
            prev_public_key_hash=p0[2],
        ),
    ]
    successor = Transaction(
        txn_time=now,
        version=8,
        public_key=p0[1].hex(),
        pq_public_key=p0[1].hex(),
        prev_public_key_hash=child_addr,
        inception_public_key_hash=inception_pkh,
        inputs=[],
        outputs=[{"to": p1[2], "value": 0.0}],
        counter=keys["counter"] + 2,
        rotations=rotations,
    )
    successor.hash = await successor.generate_hash()
    successor.transaction_signature = pqcrypto.mldsa_sign(
        successor.hash.encode("utf-8"), p0[0]
    )
    rotations[1].signature = pqcrypto.mldsa_sign(successor.hash.encode("utf-8"), p1[0])
    unconfirmed.confirming_txn = confirming
    unconfirmed.v8_successor = successor
    return unconfirmed


