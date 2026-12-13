import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.pqsignature import PQSignatureProof
from yadacoin.core.tokenoperation import (
    TokenLedger,
    TokenOperation,
    TokenOperationException,
    TokenPermit,
)

CREATE = "aa" * 32
MINT = "bb" * 32
CLAIM = "cc" * 32
SPENDER = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"


def owner_key():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    return private_key, encode_pq_address(public_key)


def setup_ledger():
    private_key, owner = owner_key()
    ledger = TokenLedger()
    ledger.apply(
        TokenOperation(
            "create",
            name="Permit",
            symbol="PRM",
            decimals=0,
            max_supply="1000",
            minter=owner,
        ),
        owner,
        block_index=1,
        txn_id=CREATE,
    )
    ledger.apply(
        TokenOperation("mint", token_id=CREATE, to=owner, amount="1000"),
        owner,
        block_index=2,
        txn_id=MINT,
    )
    return ledger, private_key, owner


def permit_op(
    private_key,
    owner,
    *,
    amount="100",
    value="500",
    nonce=1,
    expires=100,
    spender=SPENDER
):
    permit = TokenPermit(
        token_id=CREATE,
        owner=owner,
        spender=spender,
        value=value,
        nonce=nonce,
        expires_at_block=expires,
    )
    proof = PQSignatureProof.sign(permit.signing_bytes(), private_key)
    return TokenOperation(
        "transfer_with_permit",
        token_id=CREATE,
        owner=owner,
        transfers=[{"to": SPENDER, "amount": amount}],
        permit=permit.to_dict(),
        proof=proof.to_dict(),
    )


def test_transfer_with_permit_moves_balance_and_consumes_nonce():
    ledger, private_key, owner = setup_ledger()
    op = permit_op(private_key, owner)
    events = ledger.apply(op, SPENDER, block_index=10, txn_id="ff" * 32)
    assert ledger.balance_of(CREATE, owner) == 900
    assert ledger.balance_of(CREATE, SPENDER) == 100
    assert ledger.permit_nonces[CREATE][owner] == 1
    ledger.reverse(events)
    assert ledger.balance_of(CREATE, owner) == 1000
    assert ledger.balance_of(CREATE, SPENDER) == 0
    assert owner not in ledger.permit_nonces.get(CREATE, {})


def test_permit_replay_expiry_wrong_spender_and_value():
    ledger, private_key, owner = setup_ledger()
    op = permit_op(private_key, owner)
    ledger.apply(op, SPENDER, block_index=10, txn_id="ff" * 32)
    with pytest.raises(TokenOperationException):
        ledger.apply(op, SPENDER, block_index=11, txn_id="ee" * 32)
    with pytest.raises(TokenOperationException):
        ledger.apply(
            permit_op(private_key, owner, nonce=2),
            "other",
            block_index=12,
            txn_id="dd" * 32,
        )
    with pytest.raises(TokenOperationException):
        ledger.apply(
            permit_op(private_key, owner, nonce=2, expires=9),
            SPENDER,
            block_index=12,
            txn_id="cc" * 32,
        )
    with pytest.raises(TokenOperationException):
        ledger.apply(
            permit_op(private_key, owner, nonce=2, value="1"),
            SPENDER,
            block_index=12,
            txn_id="bb" * 32,
        )


def test_permit_proof_is_bound_to_owner_and_payload():
    ledger, private_key, owner = setup_ledger()
    op = permit_op(private_key, owner)
    data = op.to_dict()
    data["permit"]["value"] = "1"
    with pytest.raises(TokenOperationException):
        TokenOperation.from_dict(data)
    data = op.to_dict()
    data["proof"]["signature"] = data["proof"]["signature"][:-2] + "AA"
    with pytest.raises(TokenOperationException):
        TokenOperation.from_dict(data)


def test_permit_no_allowance_state():
    ledger, private_key, owner = setup_ledger()
    assert not hasattr(ledger, "allowances")
    assert not hasattr(ledger, "allowance_of")


def test_token_relationship_fork_and_version_gate():
    from yadacoin.core.chain import CHAIN
    from yadacoin.core.tokenoperation import validate_token_relationship

    ledger, private_key, owner = setup_ledger()
    op = permit_op(private_key, owner)
    with pytest.raises(TokenOperationException):
        validate_token_relationship(op, 8, CHAIN.TOKEN_OPERATIONS_FORK - 1)
    with pytest.raises(TokenOperationException):
        validate_token_relationship(op, 7, CHAIN.TOKEN_OPERATIONS_FORK)
    validate_token_relationship(op, 8, CHAIN.TOKEN_OPERATIONS_FORK)


def test_ledger_and_events_serialize_roundtrip():
    from yadacoin.core.tokenoperation import TokenEvent

    ledger, private_key, owner = setup_ledger()
    op = permit_op(private_key, owner)
    events = ledger.apply(op, SPENDER, block_index=10, txn_id="ff" * 32)
    restored = TokenLedger.from_dict(ledger.to_dict())
    assert restored.to_dict() == ledger.to_dict()
    rebuilt = [TokenEvent.from_dict(event.to_dict()) for event in events]
    restored.reverse(rebuilt)
    assert restored.balance_of(CREATE, owner) == 1000
