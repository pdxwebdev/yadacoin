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


def test_height_aware_v8_kel_builder_and_branch_parallel_keys():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    current = _secp(11)
    k0 = _secp(1)
    k1 = _secp(2)
    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x6B]) * 32
    manager._second_factor = "sf"
    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        )
    )

    built = asyncio.run(
        manager.build_v8_kel_rotation(
            secp_private_hex=current[0].to_hex(),
            secp_public_hex=current[1],
            secp_address=current[2],
            prev_public_key_hash=k1[2],
            inception_public_key_hash=k0[2],
            rotation_index=5,
        )
    )
    assert built["rotation_index"] == 5
    assert built["transition"].version == 7
    assert built["successor"].version == 8
    assert built["transition"].prerotated_key_hash == built["pq_keys"][0][2]
    assert built["successor"].public_key_hash == built["pq_keys"][0][2]
    KeyEvent(built["transition"]).verify_fields()
    KeyEvent(built["successor"]).verify_fields()
    assert pqcrypto.mldsa_verify(
        built["successor"].transaction_signature,
        built["successor"].hash.encode("utf-8"),
        built["pq_keys"][0][1],
    )

    branch = asyncio.run(
        manager.build_v8_kel_rotation(
            secp_private_hex=current[0].to_hex(),
            secp_public_hex=current[1],
            secp_address=current[2],
            prev_public_key_hash=k1[2],
            inception_public_key_hash=k0[2],
            rotation_index=5,
            branch_peer="peer-branch",
        )
    )
    assert branch["pq_keys"][0][2] != built["pq_keys"][0][2]

    manager.config.LatestBlock.block.index = CHAIN.KEL_MULTI_ROTATION_FORK - 1
    with pytest.raises(RuntimeError, match="activation fork"):
        asyncio.run(
            manager.build_v8_kel_rotation(
                secp_private_hex=current[0].to_hex(),
                secp_public_hex=current[1],
                secp_address=current[2],
                prev_public_key_hash=k1[2],
                inception_public_key_hash=k0[2],
                rotation_index=5,
            )
        )


def test_v8_builder_guard_paths():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = None
    manager._second_factor = "sf"
    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        )
    )
    assert manager.pq_kel_keys_at(0) == []
    assert manager.pq_kel_keys_at(-1) == []
    assert manager.pq_kel_keys_for_branch("", 0) == []
    assert manager.pq_kel_keys_for_branch("peer", 0) == []

    current = _secp(12)
    with pytest.raises(RuntimeError, match="derivation is unavailable"):
        asyncio.run(
            manager.build_v8_kel_rotation(
                secp_private_hex=current[0].to_hex(),
                secp_public_hex=current[1],
                secp_address=current[2],
                prev_public_key_hash="",
                inception_public_key_hash="",
                rotation_index=0,
            )
        )

    manager.config.LatestBlock.block.index = "bad"
    assert not manager._v8_kel_height_active()
