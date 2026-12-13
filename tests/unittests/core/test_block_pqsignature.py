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
