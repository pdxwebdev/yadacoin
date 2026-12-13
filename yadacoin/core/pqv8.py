"""PQ-only version 8 transaction construction and verification."""

from yadacoin.core.chain import CHAIN
from yadacoin.core.transaction import Input, Output, Transaction


def _public_hex(public_key):
    if isinstance(public_key, bytes):
        return public_key.hex()
    return str(public_key)


async def build_pq_v8_transaction(
    *,
    inputs,
    outputs,
    private_key,
    public_key,
    relationship="",
    fee=0,
    txn_time=0,
    prev_public_key_hash="",
):
    """Build and sign a v8 transaction with ML-DSA input witnesses."""
    input_items = []
    input_keys = {}
    for item in inputs:
        txn_id = item["id"] if isinstance(item, dict) else item
        input_items.append(Input(txn_id))
        if isinstance(item, dict):
            input_keys[txn_id] = item["private_key"]
    output_items = [
        Output(
            to=item["to"] if isinstance(item, dict) else item.to,
            value=item["value"] if isinstance(item, dict) else item.value,
        )
        for item in outputs
    ]
    txn = Transaction(
        txn_time=txn_time,
        relationship=relationship,
        public_key=_public_hex(public_key),
        fee=fee,
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
        prev_public_key_hash=prev_public_key_hash,
        pq_public_key=_public_hex(public_key),
        inputs=input_items,
        outputs=output_items,
    )
    hash_value = await txn.generate_hash()
    txn.sign_pq_transaction(hash_value, private_key, public_key)
    txn.sign_pq_input_witnesses(hash_value, input_keys)
    txn.hash = hash_value
    return txn


async def verify_pq_v8_transaction(txn, input_output_addresses):
    """Verify the transaction signature and every input witness."""
    hash_value = await txn.generate_hash()
    if txn.hash and txn.hash != hash_value:
        raise ValueError("transaction hash does not match its payload")
    if not txn.verify_pq_transaction_signature(hash_value):
        raise ValueError("invalid v8 transaction signature")
    txn.verify_pq_input_witnesses(hash_value, input_output_addresses)
    return True


async def build_pq_v8_coinbase(
    *,
    outputs,
    private_key,
    public_key,
    txn_time=0,
    fee=0,
):
    """Build and sign the single v8 coinbase transaction."""
    output_items = [
        Output(
            to=item["to"] if isinstance(item, dict) else item.to,
            value=item["value"] if isinstance(item, dict) else item.value,
        )
        for item in outputs
    ]
    txn = Transaction(
        txn_time=txn_time,
        public_key=_public_hex(public_key),
        fee=fee,
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
        pq_public_key=_public_hex(public_key),
        inputs=[],
        outputs=output_items,
        coinbase=True,
    )
    hash_value = await txn.generate_hash()
    txn.sign_pq_transaction(hash_value, private_key, public_key)
    txn.hash = hash_value
    return txn
