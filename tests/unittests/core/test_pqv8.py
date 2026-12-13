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
