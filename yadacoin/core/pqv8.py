"""PQ-only version 8 transaction construction and verification."""

from yadacoin.core import pqcrypto
import hashlib
from yadacoin.core.chain import CHAIN
from yadacoin.core.transaction import (
    UNITS_PER_COIN,
    Input,
    InvalidTransactionException,
    NotEnoughMoneyException,
    Output,
    Transaction,
    amount_units,
)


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
    public_key_hash="",
    prerotated_key_hash="",
    twice_prerotated_key_hash="",
    rotations=None,
    counter=None,
    inception_public_key_hash=None,
    relationship_hash=None,
):
    """Build and sign a v8 transaction with one ML-DSA transaction signature.

    Every v8 transaction carries non-empty flat precommitment fields.  Passing
    explicit KEL hash/rotation fields keeps that rotation step; a plain spend
    gets a single-step root element whose ``public_key_hash`` is the signer's
    PQ address and whose ``prerotated_key_hash`` / ``twice_prerotated_key_hash``
    are the next two keys derived from the signer's ML-DSA seed.
    """
    input_items = []
    for item in inputs:
        txn_id = item["id"] if isinstance(item, dict) else item
        input_item = Input(txn_id)
        if isinstance(item, dict) and item.get("input_txn") is not None:
            input_item.input_txn = item["input_txn"]
        input_items.append(input_item)
    output_items = [
        Output(
            to=item["to"] if isinstance(item, dict) else item.to,
            value=item["value"] if isinstance(item, dict) else item.value,
        )
        for item in outputs
    ]
    if relationship_hash is None:
        relationship_hash = ""
        if relationship:
            import hashlib

            raw = (
                relationship.to_string()
                if hasattr(relationship, "to_string")
                else relationship
            )
            relationship_hash = hashlib.sha256(raw.encode()).hexdigest()
    rotation_items = None
    if rotations:
        from yadacoin.core.dualrotation import KELRotationElement

        rotation_items = KELRotationElement.from_list(rotations)
        if rotation_items and not rotation_items[0].public_key:
            rotation_items[0].public_key = _public_hex(public_key)
    elif public_key_hash or prerotated_key_hash or twice_prerotated_key_hash:
        from yadacoin.core.dualrotation import KELRotationElement

        resolved_pkh = public_key_hash
        if not resolved_pkh:
            from yadacoin.core.pqaddress import encode_pq_address

            resolved_pkh = encode_pq_address(bytes.fromhex(_public_hex(public_key)))
        if not prerotated_key_hash or not twice_prerotated_key_hash:
            derived_pre, derived_twice = pqcrypto.pq_precommitment_addresses(
                private_key, 2
            )
            prerotated_key_hash = prerotated_key_hash or derived_pre
            twice_prerotated_key_hash = (
                twice_prerotated_key_hash or derived_twice
            )
        rotation_items = [
            KELRotationElement(
                public_key_hash=resolved_pkh,
                prerotated_key_hash=prerotated_key_hash,
                twice_prerotated_key_hash=twice_prerotated_key_hash,
                prev_public_key_hash=prev_public_key_hash,
                public_key=_public_hex(public_key),
            )
        ]
    else:
        from yadacoin.core.dualrotation import KELRotationElement
        from yadacoin.core.pqaddress import encode_pq_address

        pre_addr, twice_addr = pqcrypto.pq_precommitment_addresses(private_key, 2)
        rotation_items = [
            KELRotationElement(
                public_key_hash=encode_pq_address(
                    bytes.fromhex(_public_hex(public_key))
                ),
                prerotated_key_hash=pre_addr,
                twice_prerotated_key_hash=twice_addr,
                prev_public_key_hash=prev_public_key_hash,
                public_key=_public_hex(public_key),
            )
        ]
    txn = Transaction(
        txn_time=txn_time,
        relationship=relationship,
        relationship_hash=relationship_hash,
        public_key=_public_hex(public_key),
        fee=fee,
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
        prev_public_key_hash=prev_public_key_hash,
        inputs=input_items,
        outputs=output_items,
        rotations=rotation_items,
        counter=counter,
        inception_public_key_hash=inception_public_key_hash,
    )
    hash_value = await txn.generate_hash()
    txn.sign_pq_transaction(hash_value, private_key, public_key)
    txn.hash = hash_value
    return txn


async def verify_pq_v8_transaction(txn, input_output_addresses=None):
    """Verify the v8 transaction signature over the whole transaction.

    Inputs are authorized by the transaction signer; there are no per-input
    signatures. ``input_output_addresses`` is accepted for compatibility and
    is not used.
    """
    hash_value = await txn.generate_hash()
    if txn.hash and txn.hash != hash_value:
        raise ValueError("transaction hash does not match its payload")
    if not txn.verify_pq_transaction_signature(hash_value):
        raise ValueError("invalid v8 transaction signature")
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
    from yadacoin.core.dualrotation import KELRotationElement
    from yadacoin.core.pqaddress import encode_pq_address

    output_items = [
        Output(
            to=item["to"] if isinstance(item, dict) else item.to,
            value=item["value"] if isinstance(item, dict) else item.value,
        )
        for item in outputs
    ]
    pub_bytes = bytes.fromhex(_public_hex(public_key))
    pre_addr, twice_addr = pqcrypto.pq_precommitment_addresses(private_key, 2)
    rotation_item = KELRotationElement(
        public_key_hash=encode_pq_address(pub_bytes),
        prerotated_key_hash=pre_addr,
        twice_prerotated_key_hash=twice_addr,
        prev_public_key_hash="",
        public_key=_public_hex(public_key),
    )
    txn = Transaction(
        txn_time=txn_time,
        public_key=_public_hex(public_key),
        fee=fee,
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
        inputs=[],
        outputs=output_items,
        coinbase=True,
        rotations=[rotation_item],
    )
    hash_value = await txn.generate_hash()
    txn.sign_pq_transaction(hash_value, private_key, public_key)
    txn.hash = hash_value
    return txn


async def build_pq_multi_rotation_txn(
    *,
    tip,
    seed_material,
    second_factor,
    outputs,
    inputs=None,
    rotations=2,
    fee=0.0,
    masternode_fee=0.0,
    relationship="",
    txn_time=0,
    start_index=0,
    spending_addresses=None,
    prev_public_key_hash=None,
    inception_public_key_hash=None,
    counter=None,
):
    """Build a v8 fused KEL transaction from the deterministic PQ key chain.

    For a consensus on-chain branch root pass ``tip=None`` and
    ``prev_public_key_hash`` equal to the announcing ``BranchAnnouncement``
    transaction's ``public_key_hash``.  The first two derived keys must match
    the branch commitment (``prerotated_key_hash`` /
    ``twice_prerotated_key_hash``).  Subsequent branch spends use the branch
    tip as ``tip`` and link normally.
    """
    import hashlib

    from yadacoin.core.dualrotation import KELRotationElement
    from yadacoin.core.pqkeychain import pq_kel_key

    if rotations < 2:
        raise ValueError("PQ multi-rotation requires at least 2 rotations")
    if rotations > CHAIN.MAX_ROTATIONS_PER_TXN:
        raise ValueError(
            "PQ rotations exceed CHAIN.MAX_ROTATIONS_PER_TXN "
            f"({rotations} > {CHAIN.MAX_ROTATIONS_PER_TXN})"
        )
    keys = [
        pq_kel_key(seed_material, second_factor, start_index + offset)
        for offset in range(rotations + 2)
    ]
    tip_pkh = getattr(tip, "public_key_hash", "") or ""
    if prev_public_key_hash is not None:
        previous_key_hash = prev_public_key_hash
    else:
        previous_key_hash = tip_pkh
    elements = []
    for index in range(rotations):
        _current_priv, _current_pub, current_addr = keys[index]
        _next_priv, _next_pub, next_addr = keys[index + 1]
        _twice_priv, _twice_pub, twice_addr = keys[index + 2]
        elements.append(
            KELRotationElement(
                public_key_hash=current_addr,
                prerotated_key_hash=next_addr,
                twice_prerotated_key_hash=twice_addr,
                public_key=keys[index][1].hex(),
                prev_public_key_hash=previous_key_hash,
            )
        )
        previous_key_hash = current_addr
    tip_counter = getattr(tip, "counter", None)
    inception = (
        inception_public_key_hash
        or getattr(tip, "inception_public_key_hash", None)
        or tip_pkh
    )
    input_items = list(inputs or [])
    out_list = []
    if input_items:
        if len({item.id for item in input_items}) != len(input_items):
            raise InvalidTransactionException("Duplicate input id")
        owned = set(spending_addresses or ())
        owned.update(element.public_key_hash for element in elements)
        if tip_pkh:
            owned.add(tip_pkh)
        if previous_key_hash:
            owned.add(previous_key_hash)
        change = -amount_units(fee) - amount_units(masternode_fee)
        change -= sum(amount_units(o["value"]) for o in outputs)
        for item in input_items:
            credit = sum(
                amount_units(out.value, historical=True)
                for out in getattr(item.input_txn, "outputs", ())
                if out.to in owned
            )
            if not credit:
                raise NotEnoughMoneyException("Input has no owned outputs")
            change += credit
        if change < 0:
            raise NotEnoughMoneyException("not enough money")
        out_list.append(
            Output(to=elements[0].prerotated_key_hash, value=change / UNITS_PER_COIN)
        )
    for item in outputs:
        out_list.append(Output(to=item["to"], value=float(item["value"])))
    relationship_hash = ""
    if relationship:
        raw = (
            relationship.to_string()
            if hasattr(relationship, "to_string")
            else relationship
        )
        relationship_hash = hashlib.sha256(raw.encode()).hexdigest()
    txn = Transaction(
        txn_time=int(txn_time),
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
        public_key=keys[0][1].hex(),
        inputs=input_items,
        outputs=out_list,
        fee=float(fee),
        masternode_fee=float(masternode_fee),
        relationship=relationship,
        relationship_hash=relationship_hash,
        counter=(
            counter
            if counter is not None
            else ((int(tip_counter) + 1) if tip_counter is not None else None)
        ),
        inception_public_key_hash=inception,
        rotations=elements,
    )
    hash_value = await txn.generate_hash()
    txn.sign_pq_transaction(hash_value, keys[0][0], keys[0][1])
    for index, element in enumerate(elements):
        if index == 0:
            continue
        element.signature = pqcrypto.mldsa_sign(
            hash_value.encode("utf-8"), keys[index][0]
        )
    txn.hash = hash_value
    txn.validate_rotations_structure()
    txn.verify_rotation_signatures()
    return txn
