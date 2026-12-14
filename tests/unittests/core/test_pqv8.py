import asyncio

import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.pqv8 import build_pq_v8_transaction, verify_pq_v8_transaction


def test_pq_v8_transaction_build_and_verify():
    sender_private, sender_public = pqcrypto.pq_keypair_from_seed(bytes([1]) * 32)
    input_private, input_public = pqcrypto.pq_keypair_from_seed(bytes([2]) * 32)
    sender_address = encode_pq_address(sender_public)
    input_address = encode_pq_address(input_public)
    recipient_address = encode_pq_address(
        pqcrypto.pq_keypair_from_seed(bytes([3]) * 32)[1]
    )

    txn = asyncio.run(
        build_pq_v8_transaction(
            inputs=[{"id": "aa" * 32, "private_key": input_private}],
            outputs=[{"to": recipient_address, "value": 1}],
            private_key=sender_private,
            public_key=sender_public,
        )
    )
    assert txn.hash
    assert txn.public_key == sender_public.hex()
    assert asyncio.run(verify_pq_v8_transaction(txn, {"aa" * 32: input_address}))
    with pytest.raises(Exception):
        asyncio.run(verify_pq_v8_transaction(txn, {"aa" * 32: sender_address}))
    txn.hash = "00" * 32
    with pytest.raises(ValueError):
        asyncio.run(verify_pq_v8_transaction(txn, {"aa" * 32: input_address}))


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
        outputs=[SimpleNamespace(value=5.0, to=encode_pq_address(input_public))]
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
        )
    )
    assert sorted(out.value for out in txn.outputs) == [1.0, 4.0]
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


def test_v8_verify_rejects_missing_or_invalid_input_witness():
    from types import SimpleNamespace

    from yadacoin.core.transaction import Output, Transaction

    block = SimpleNamespace(index=627000, public_key="")

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    address = encode_pq_address(public_key)
    recipient = encode_pq_address(pqcrypto.pq_keypair_from_seed(bytes([10]) * 32)[1])
    parent = Transaction(
        txn_time=1,
        public_key=public_key.hex(),
        outputs=[Output(address, 2)],
        version=7,
    )
    parent.transaction_signature = "11" * 32

    def build_child():
        child = asyncio.run(
            build_pq_v8_transaction(
                inputs=[
                    {"id": parent.transaction_signature, "private_key": private_key}
                ],
                outputs=[{"to": recipient, "value": 2}],
                private_key=private_key,
                public_key=public_key,
            )
        )
        child.inputs[0].input_txn = parent
        return child

    child = build_child()
    asyncio.run(child.verify(block=block))

    missing = build_child()
    missing.inputs[0].witness = None
    with pytest.raises(Exception):
        asyncio.run(missing.verify(block=block))

    invalid = build_child()
    invalid.inputs[0].witness["public_key"] = pqcrypto.pq_keypair_from_seed(
        bytes([11]) * 32
    )[1].hex()
    with pytest.raises(Exception):
        asyncio.run(invalid.verify(block=block))
