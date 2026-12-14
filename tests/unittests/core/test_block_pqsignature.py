import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.block import Block
from yadacoin.core.chain import CHAIN


def test_pq_block_sign_and_verify():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK
    block.hash = "block-hash"
    block.sign_pq_block(private_key, public_key)
    assert block.public_key == public_key.hex()
    assert block.verify_pq_block_signature()
    block.verify_signature(None)
    block.hash = "other-hash"
    assert not block.verify_pq_block_signature()
    with pytest.raises(Exception):
        block.verify_signature(None)


def test_pq_block_signature_requires_activation():
    private_key, _ = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK - 1
    block.hash = "block-hash"
    with pytest.raises(Exception):
        block.sign_pq_block(private_key)


def test_pq_coinbase_matching_and_version_rule():
    from yadacoin.core.transaction import Output, Transaction

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    from yadacoin.core.pqaddress import encode_pq_address

    address = encode_pq_address(public_key)
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK
    block.public_key = public_key.hex()
    coinbase = Transaction(
        public_key=public_key.hex(),
        inputs=[],
        outputs=[{"to": address, "value": 1}],
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
        coinbase=True,
    )
    assert Block.is_coinbase(block, coinbase)
    assert Block.coinbase_version_allowed(block.index, coinbase)
    coinbase.version = 7
    assert not Block.coinbase_version_allowed(block.index, coinbase)
    assert Block.coinbase_version_allowed(block.index - 1, coinbase)


def test_v8_coinbase_is_single_pq_transaction(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from yadacoin.core.nodestester import NodesTester
    from yadacoin.core.pqaddress import encode_pq_address

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    monkeypatch.setattr(NodesTester, "successful_nodes", [], raising=False)
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK
    block.time = 1700000000
    block.config = SimpleNamespace(
        kel_manager=SimpleNamespace(node_pq_keypair=lambda: (private_key, public_key))
    )
    coinbase = asyncio.run(block.pay_masternodes([], None, 100))
    assert coinbase.version == CHAIN.MULTI_ROTATION_TXN_VERSION
    assert coinbase.public_key == public_key.hex()
    assert coinbase.pq_public_key == public_key.hex()
    assert coinbase.inputs == []
    assert coinbase.outputs[0].to == encode_pq_address(public_key)
    assert pqcrypto.mldsa_verify(
        coinbase.transaction_signature,
        coinbase.hash.encode("utf-8"),
        public_key,
    )
    assert block.public_key == public_key.hex()
    assert Block.is_coinbase(block, coinbase)
    assert Block.coinbase_version_allowed(block.index, coinbase)
