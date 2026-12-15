import asyncio
from types import SimpleNamespace

import pytest
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core import pqcrypto
from yadacoin.core.chain import CHAIN
from yadacoin.core.keyeventlog import KeyEvent, KeyEventException
from yadacoin.core.keyrotation import NodeKeyRotationManager
from yadacoin.core.pqaddress import validate_upgrade_sequence
from yadacoin.core.pqkeychain import pq_kel_key
from yadacoin.core.transaction import Output, Transaction


def _secp(index):
    private = PrivateKey(bytes([index]) * 32)
    public = private.public_key.format(compressed=True)
    return private, public.hex(), str(P2PKHBitcoinAddress.from_pubkey(public))


def _pq(index):
    private, public, address = pq_kel_key("kel-transition", "sf", index)
    return private, public.hex(), address


def _base(version, pub, public_key_hash, pre, twice, prev, inception, to):
    return Transaction(
        txn_time=1700000000,
        version=version,
        public_key=pub,
        pq_public_key=pub if version == 8 else "",
        public_key_hash=public_key_hash,
        prerotated_key_hash=pre,
        twice_prerotated_key_hash=twice,
        prev_public_key_hash=prev,
        inception_public_key_hash=inception,
        inputs=[],
        outputs=[Output(to, 0)],
    )


def test_masternode_kel_secp_to_pq_transition_on_same_kel():
    k0 = _secp(1)
    k1 = _secp(2)
    k2 = _secp(3)
    p0 = _pq(0)
    p1 = _pq(1)
    p2 = _pq(2)
    p3 = _pq(3)

    # v7 secp rotation: current secp key authorizes PQ precommitments.
    transition = _base(7, k2[1], k2[2], p0[2], p1[2], k1[2], k0[2], p0[2])
    transition.hash = asyncio.run(transition.generate_hash())
    transition.transaction_signature = NodeKeyRotationManager._sign(
        k2[0].to_hex(), transition.hash
    )
    KeyEvent(transition).verify_fields()
    assert validate_upgrade_sequence([k2[2], p0[2], p1[2]]) is True

    # Next entry is v8 PQ-only on the same KEL, extending the secp tip.
    pq_entry = _base(8, p0[1], p0[2], p1[2], p2[2], k2[2], k0[2], p1[2])
    pq_entry.hash = asyncio.run(pq_entry.generate_hash())
    pq_entry.transaction_signature = pqcrypto.mldsa_sign(
        pq_entry.hash.encode("utf-8"), p0[0]
    )
    KeyEvent(pq_entry).verify_fields()
    KeyEvent(pq_entry).enforce_key_type_transition()

    # A second v8 entry stays PQ and is linked to the prior PQ entry.
    next_entry = _base(8, p1[1], p1[2], p2[2], p3[2], p0[2], k0[2], p2[2])
    next_entry.hash = asyncio.run(next_entry.generate_hash())
    next_entry.transaction_signature = pqcrypto.mldsa_sign(
        next_entry.hash.encode("utf-8"), p1[0]
    )
    KeyEvent(next_entry).verify_fields()
    KeyEvent(next_entry).enforce_key_type_transition()

    # Once PQ is active, a secp entry on the same KEL is a downgrade.
    downgrade = _base(7, k2[1], k2[2], k1[2], k0[2], p0[2], k0[2], k1[2])
    with pytest.raises(KeyEventException, match="must remain a yada1 PQ address"):
        KeyEvent(downgrade).enforce_key_type_transition()


def test_parallel_rotation_counter_transition_uses_shared_index():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    k0 = _secp(1)
    k1 = _secp(2)
    current = _secp(9)
    counter = 5

    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x5A]) * 32
    manager._second_factor = "sf"
    pq = manager.pq_kel_keys_at(counter, 3)
    assert len(pq) == 3
    assert pq[0][2] == pq_kel_key(bytes([0x5A]) * 32, "sf", counter)[2]
    assert pq[1][2] == pq_kel_key(bytes([0x5A]) * 32, "sf", counter + 1)[2]
    assert pq[0][2] != pq_kel_key(bytes([0x5A]) * 32, "sf", counter - 1)[2]

    transition = _base(
        7, current[1], current[2], pq[0][2], pq[1][2], k1[2], k0[2], pq[0][2]
    )
    transition.hash = asyncio.run(transition.generate_hash())
    transition.transaction_signature = NodeKeyRotationManager._sign(
        current[0].to_hex(), transition.hash
    )
    KeyEvent(transition).verify_fields()

    successor = _base(
        8,
        pq[0][1].hex(),
        pq[0][2],
        pq[1][2],
        pq[2][2],
        current[2],
        k0[2],
        pq[1][2],
    )
    successor.hash = asyncio.run(successor.generate_hash())
    successor.transaction_signature = pqcrypto.mldsa_sign(
        successor.hash.encode("utf-8"), pq[0][0]
    )
    KeyEvent(successor).verify_fields()
    KeyEvent(successor).enforce_key_type_transition()
