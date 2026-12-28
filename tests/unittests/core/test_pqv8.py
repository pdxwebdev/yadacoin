import asyncio

import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.pqv8 import build_pq_v8_transaction, verify_pq_v8_transaction


def test_pq_v8_transaction_build_and_verify():
    sender_private, sender_public = pqcrypto.pq_keypair_from_seed(bytes([1]) * 32)
    recipient_address = encode_pq_address(
        pqcrypto.pq_keypair_from_seed(bytes([3]) * 32)[1]
    )

    txn = asyncio.run(
        build_pq_v8_transaction(
            inputs=[{"id": "aa" * 32}],
            outputs=[{"to": recipient_address, "value": 1}],
            private_key=sender_private,
            public_key=sender_public,
        )
    )
    assert txn.hash
    assert txn.public_key == sender_public.hex()
    assert txn.inputs[0].to_dict() == {"id": "aa" * 32}
    assert asyncio.run(verify_pq_v8_transaction(txn))
    txn.hash = "00" * 32
    with pytest.raises(ValueError):
        asyncio.run(verify_pq_v8_transaction(txn))


def test_pq_v8_coinbase_matches_block():
    from yadacoin.core.block import Block
    from yadacoin.core.pqv8 import build_pq_v8_coinbase

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([4]) * 32)
    address = encode_pq_address(public_key)
    coinbase = asyncio.run(
        build_pq_v8_coinbase(
            outputs=[{"to": address, "value": 1}],
            private_key=private_key,
            public_key=public_key,
        )
    )
    block = Block()
    block.index = 627000
    block.public_key = public_key.hex()
    assert Block.is_coinbase(block, coinbase)
    assert Block.coinbase_version_allowed(block.index, coinbase)
    assert coinbase.verify_pq_transaction_signature(coinbase.hash)


def test_build_pq_multi_rotation_txn():
    from types import SimpleNamespace

    from yadacoin.core.pqkeychain import pq_kel_key
    from yadacoin.core.pqv8 import build_pq_multi_rotation_txn

    _priv, _pub, tip_addr = pq_kel_key("kel-seed", "pin", 10)
    tip = SimpleNamespace(
        public_key_hash=tip_addr,
        counter=5,
        inception_public_key_hash=tip_addr,
    )
    recipient = encode_pq_address(pqcrypto.pq_keypair_from_seed(bytes([7]) * 32)[1])
    txn = asyncio.run(
        build_pq_multi_rotation_txn(
            tip=tip,
            seed_material="kel-seed",
            second_factor="pin",
            outputs=[{"to": recipient, "value": 1}],
            rotations=2,
        )
    )
    assert len(txn.rotations) == 2
    assert all(element.public_key_hash.startswith("yada1") for element in txn.rotations)
    assert txn.verify_pq_transaction_signature(txn.hash)
    assert txn.verify_rotation_signatures()
    asyncio.run(txn._verify_multi_rotation(txn.hash, None, True))


def test_pq_v8_builder_error_and_hex_paths():
    from types import SimpleNamespace

    from yadacoin.core.pqv8 import (
        _public_hex,
        build_pq_multi_rotation_txn,
        build_pq_v8_transaction,
    )

    assert _public_hex("abcd") == "abcd"
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([1]) * 32)
    with pytest.raises(ValueError):
        asyncio.run(
            build_pq_multi_rotation_txn(
                tip=SimpleNamespace(),
                seed_material="x",
                second_factor="y",
                outputs=[],
                rotations=1,
            )
        )
    with pytest.raises(ValueError):
        asyncio.run(
            build_pq_multi_rotation_txn(
                tip=SimpleNamespace(),
                seed_material="x",
                second_factor="y",
                outputs=[],
                rotations=5,
            )
        )
    txn = asyncio.run(
        build_pq_v8_transaction(
            inputs=[],
            outputs=[],
            private_key=private_key,
            public_key=public_key,
        )
    )
    txn.transaction_signature = "bad"
    with pytest.raises(ValueError):
        asyncio.run(verify_pq_v8_transaction(txn, {}))


def test_pq_v8_builder_change_and_relationship():
    from types import SimpleNamespace

    from yadacoin.core.pqkeychain import pq_kel_key
    from yadacoin.core.pqv8 import build_pq_multi_rotation_txn

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([1]) * 32)
    input_private, input_public = pqcrypto.pq_keypair_from_seed(bytes([2]) * 32)
    recipient = encode_pq_address(pqcrypto.pq_keypair_from_seed(bytes([3]) * 32)[1])
    _tip_priv, _tip_pub, tip_addr = pq_kel_key("kel-seed", "pin", 10)
    input_txn = SimpleNamespace(
        outputs=[
            SimpleNamespace(value=2.0, to=tip_addr),
            SimpleNamespace(value=3.0, to=tip_addr),
            SimpleNamespace(value=90.0, to=encode_pq_address(input_public)),
        ]
    )
    tip = SimpleNamespace(
        public_key_hash=tip_addr,
        counter=5,
        inception_public_key_hash=tip_addr,
    )
    txn = asyncio.run(
        build_pq_multi_rotation_txn(
            tip=tip,
            seed_material="kel-seed",
            second_factor="pin",
            inputs=[
                __import__("yadacoin.core.transaction", fromlist=["Input"]).Input(
                    "aa" * 32, input_txn=input_txn
                )
            ],
            outputs=[{"to": recipient, "value": 1.0}],
            relationship="claim",
            fee=0.1,
            masternode_fee=0.2,
        )
    )
    assert sorted(out.value for out in txn.outputs) == [1.0, 3.7]
    assert txn.relationship_hash


def test_pq_v8_simple_builder_with_input_txn_and_relationship():
    from types import SimpleNamespace

    from yadacoin.core.pqv8 import build_pq_v8_transaction

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([1]) * 32)
    input_private, input_public = pqcrypto.pq_keypair_from_seed(bytes([2]) * 32)
    input_txn = SimpleNamespace(
        outputs=[SimpleNamespace(value=5.0, to=encode_pq_address(input_public))]
    )
    txn = asyncio.run(
        build_pq_v8_transaction(
            inputs=[
                {
                    "id": "aa" * 32,
                    "private_key": input_private,
                    "input_txn": input_txn,
                }
            ],
            outputs=[],
            private_key=private_key,
            public_key=public_key,
            relationship="claim",
        )
    )
    assert txn.relationship_hash


def test_v8_signature_authorizes_every_input():
    from types import SimpleNamespace

    from yadacoin.core.transaction import Output, Transaction

    block = SimpleNamespace(index=627000, public_key="")
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    address = encode_pq_address(public_key)
    recipient = encode_pq_address(pqcrypto.pq_keypair_from_seed(bytes([10]) * 32)[1])

    parents = []
    for index in range(2):
        parent = Transaction(
            txn_time=1,
            public_key=public_key.hex(),
            outputs=[Output(address, 1)],
            version=7,
        )
        parent.transaction_signature = f"{index}" * 64
        parents.append(parent)

    child = asyncio.run(
        build_pq_v8_transaction(
            inputs=[{"id": parent.transaction_signature} for parent in parents],
            outputs=[{"to": recipient, "value": 2}],
            private_key=private_key,
            public_key=public_key,
        )
    )
    for input_item, parent in zip(child.inputs, parents):
        input_item.input_txn = parent
    assert all(set(item.to_dict()) == {"id"} for item in child.inputs)

    asyncio.run(child.verify(block=block))

    child.transaction_signature = "AAAA"
    with pytest.raises(Exception):
        asyncio.run(child.verify(block=block))


def test_v8_can_spend_v7_secp_output_without_input_signature():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from coincurve import PrivateKey

    from bitcoin.wallet import P2PKHBitcoinAddress

    from yadacoin.core.transaction import Input, Output, Transaction

    secp_priv = PrivateKey(bytes([31]) * 32)
    secp_pub = secp_priv.public_key.format(compressed=True)
    secp_addr = str(P2PKHBitcoinAddress.from_pubkey(secp_pub))
    parent = Transaction(
        txn_time=1,
        version=7,
        public_key=secp_pub.hex(),
        outputs=[Output(secp_addr, 2)],
    )
    parent.transaction_signature = "11" * 32

    pq_priv, pq_pub = pqcrypto.pq_keypair_from_seed(bytes([32]) * 32)
    recipient = encode_pq_address(pq_pub)
    child = Transaction(
        txn_time=2,
        version=8,
        public_key=pq_pub.hex(),
        inputs=[Input(parent.transaction_signature, input_txn=parent)],
        outputs=[Output(recipient, 2)],
    )
    child.hash = asyncio.run(child.generate_hash())
    child.transaction_signature = pqcrypto.mldsa_sign(
        child.hash.encode("utf-8"), pq_priv
    )
    block = SimpleNamespace(index=627000, public_key="")
    with patch.object(
        Transaction,
        "_output_owned_by_kel_spender",
        AsyncMock(return_value=True),
    ):
        asyncio.run(child.verify(block=block))

    child.transaction_signature = "AAAA"
    with pytest.raises(Exception):
        with patch.object(
            Transaction,
            "_output_owned_by_kel_spender",
            AsyncMock(return_value=True),
        ):
            asyncio.run(child.verify(block=block))


def test_pq_v8_builder_canonical_single_and_explicit_rotations():
    from yadacoin.core.dualrotation import KELRotationElement
    from yadacoin.core.pqkeychain import pq_kel_key

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    address = encode_pq_address(public_key)
    _p, _pub, pre = pq_kel_key("seed", "sf", 1)
    _p2, _pub2, twice = pq_kel_key("seed", "sf", 2)

    single = asyncio.run(
        build_pq_v8_transaction(
            inputs=[],
            outputs=[],
            private_key=private_key,
            public_key=public_key,
            public_key_hash=address,
            prerotated_key_hash=pre,
            twice_prerotated_key_hash=twice,
            prev_public_key_hash="1Prev",
        )
    )
    assert len(single.rotations) == 1
    serialized = single.to_dict()
    assert serialized["public_key_hash"] == address
    assert serialized["prev_public_key_hash"] == "1Prev"
    assert "rotations" not in serialized
    assert serialized["confirming_public_key_hash"] == ""
    assert serialized["confirming_public_key"] == ""
    assert serialized["confirming_signature"] == ""
    asyncio.run(single._verify_multi_rotation(single.hash, None, True))
    restored = __import__(
        "yadacoin.core.transaction", fromlist=["Transaction"]
    ).Transaction.from_dict(serialized)
    assert asyncio.run(restored.generate_hash()) == single.hash
    assert restored.rotations[0].prev_public_key_hash == "1Prev"

    derived = asyncio.run(
        build_pq_v8_transaction(
            inputs=[],
            outputs=[],
            private_key=private_key,
            public_key=public_key,
            prerotated_key_hash=pre,
            twice_prerotated_key_hash=twice,
        )
    )
    assert derived.rotations[0].public_key_hash == address

    explicit_rotations = [
        KELRotationElement(
            public_key_hash=address,
            prerotated_key_hash=pre,
            twice_prerotated_key_hash=twice,
            prev_public_key_hash="",
        ),
        KELRotationElement(
            public_key_hash=pre,
            prerotated_key_hash=twice,
            twice_prerotated_key_hash=address,
            public_key=public_key.hex(),
            prev_public_key_hash=address,
        ),
    ]
    multi = asyncio.run(
        build_pq_v8_transaction(
            inputs=[],
            outputs=[],
            private_key=private_key,
            public_key=public_key,
            rotations=explicit_rotations,
        )
    )
    assert len(multi.rotations) == 2
    multi_dict = multi.to_dict()
    assert "rotations" not in multi_dict
    assert multi_dict["public_key_hash"] == address
    assert multi_dict["confirming_prev_public_key_hash"] == address
    assert multi_dict["confirming_public_key_hash"] == pre
    assert multi_dict["confirming_public_key"] == public_key.hex()


def test_v8_builder_derives_missing_precommitment_hashes():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([23]) * 32)
    address = encode_pq_address(public_key)
    pre_addr, twice_addr = pqcrypto.pq_precommitment_addresses(private_key, 2)
    txn = asyncio.run(
        build_pq_v8_transaction(
            inputs=[],
            outputs=[],
            private_key=private_key,
            public_key=public_key,
            public_key_hash=address,
            prerotated_key_hash=pre_addr,
        )
    )
    assert txn.prerotated_key_hash == pre_addr
    assert txn.twice_prerotated_key_hash == twice_addr
    txn2 = asyncio.run(
        build_pq_v8_transaction(
            inputs=[],
            outputs=[],
            private_key=private_key,
            public_key=public_key,
            public_key_hash=address,
        )
    )
    assert txn2.prerotated_key_hash == pre_addr
    assert txn2.twice_prerotated_key_hash == twice_addr
