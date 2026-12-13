import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.chain import CHAIN
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.pqsignature import PQSignatureProof
from yadacoin.core.tokenoperation import (
    MAX_UINT128,
    TokenLedger,
    TokenOperation,
    TokenOperationException,
    TokenPermit,
    _is_valid_address,
    validate_token_relationship,
)
from yadacoin.core.tokenstate import TokenState

ADDR = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"
ADDR2 = "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2"
TOKEN = "aa" * 32
TXN = "bb" * 32
TXN2 = "cc" * 32


def create_op():
    return TokenOperation(
        "create",
        name="Edge",
        symbol="EDG",
        decimals=0,
        max_supply="1000",
        minter=ADDR,
    )


def minted(amount="100"):
    ledger = TokenLedger()
    ledger.apply(create_op(), ADDR, block_index=1, txn_id=TOKEN)
    ledger.apply(
        TokenOperation("mint", token_id=TOKEN, to=ADDR, amount=amount),
        ADDR,
        block_index=2,
        txn_id=TXN,
    )
    return ledger


def test_validation_edge_paths():
    assert not _is_valid_address("")
    with patch(
        "yadacoin.core.config.Config.address_is_valid",
        side_effect=Exception("boom"),
    ):
        assert not _is_valid_address(ADDR)
    for transfers in ("no", [], ["no"], [{"to": ADDR}]):
        with pytest.raises(TokenOperationException):
            TokenOperation("transfer", token_id=TOKEN, transfers=transfers)
    with pytest.raises(TokenOperationException):
        TokenOperation("create", name="x" * 65, symbol="X", decimals=0)
    with pytest.raises(TokenOperationException):
        TokenOperation("create", name="X", symbol="X", decimals=0, paused="no")
    with pytest.raises(TokenOperationException):
        TokenOperation("burn", token_id=TOKEN, amount="1", extra=1)
    with pytest.raises(TokenOperationException):
        TokenPermit(
            token_id=TOKEN,
            owner=ADDR,
            spender=ADDR2,
            value="1",
            nonce=0,
            expires_at_block=1,
        )
    with pytest.raises(TokenOperationException):
        TokenPermit(
            token_id=TOKEN,
            owner=ADDR,
            spender=ADDR2,
            value="1",
            nonce=1,
            expires_at_block=1,
            version=2,
        )
    with pytest.raises(TokenOperationException):
        TokenPermit(
            token_id=TOKEN,
            owner=ADDR,
            spender=ADDR2,
            value="1",
            nonce=1,
            expires_at_block=1,
            domain="other",
        )
    permit = TokenPermit(
        token_id=TOKEN,
        owner=ADDR,
        spender=ADDR2,
        value="1",
        nonce=1,
        expires_at_block=1,
    )
    assert TokenPermit.from_dict(permit) is permit
    with pytest.raises(TokenOperationException):
        TokenPermit.from_dict(None)
    assert permit.__eq__("x") is NotImplemented
    assert permit == TokenPermit(
        token_id=TOKEN,
        owner=ADDR,
        spender=ADDR2,
        value="1",
        nonce=1,
        expires_at_block=1,
    )
    assert hash(permit) == hash(permit.to_string())
    op = create_op()
    assert op != "x"
    assert hash(op) == hash(op.to_string())
    assert "TokenOperation" in repr(op)
    with pytest.raises(TokenOperationException):
        TokenOperation.from_dict(None)
    with pytest.raises(TokenOperationException):
        TokenOperation.from_dict({"token_id": TOKEN})
    assert validate_token_relationship(None, 8, 627000) is None


def test_permit_preimage_and_errors():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    owner = encode_pq_address(public_key)
    permit = TokenPermit(
        token_id=TOKEN,
        owner=owner,
        spender=ADDR,
        value="10",
        nonce=1,
        expires_at_block=10,
    )
    proof = PQSignatureProof.sign(permit.signing_bytes(), private_key)
    op = TokenOperation(
        "transfer_with_permit",
        token_id=TOKEN,
        owner=owner,
        transfers=[{"to": ADDR, "amount": "0"}],
        permit=permit.to_dict(),
        proof=proof.to_dict(),
    )
    assert "transfer_with_permit" in op.to_string()


def test_ledger_edge_paths():
    ledger = minted()
    assert ledger.token_exists(TOKEN)
    with pytest.raises(TokenOperationException):
        ledger._get_token("ff" * 32)
    events = ledger.apply(
        TokenOperation(
            "transfer",
            token_id=TOKEN,
            transfers=[{"to": ADDR2, "amount": "0"}],
        ),
        ADDR,
        block_index=3,
        txn_id=TXN2,
    )
    assert events == []
    events = ledger.apply(
        TokenOperation(
            "transfer",
            token_id=TOKEN,
            transfers=[{"to": ADDR2, "amount": "100"}],
        ),
        ADDR,
        block_index=4,
        txn_id="dd" * 32,
    )
    assert "TokenEvent" in repr(events[0])
    assert ledger.balance_of(TOKEN, ADDR) == 0
    with pytest.raises(TokenOperationException):
        ledger.apply(
            TokenOperation(
                "transfer",
                token_id=TOKEN,
                transfers=[{"to": ADDR2, "amount": "1"}],
            ),
            ADDR,
            block_index=5,
            txn_id="ab" * 32,
        )
    pause = ledger.apply(
        TokenOperation("pause", token_id=TOKEN),
        ADDR,
        block_index=5,
        txn_id="ee" * 32,
    )
    ledger.reverse(pause)
    assert not ledger.get_token(TOKEN)["paused"]


def test_permit_ledger_edges_and_nonce_reverse():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    owner = encode_pq_address(public_key)
    ledger = TokenLedger()
    ledger.apply(
        TokenOperation(
            "create",
            name="PermitEdge",
            symbol="PE",
            decimals=0,
            max_supply="1000",
            minter=owner,
        ),
        owner,
        block_index=1,
        txn_id=TOKEN,
    )
    ledger.apply(
        TokenOperation("mint", token_id=TOKEN, to=owner, amount="100"),
        owner,
        block_index=2,
        txn_id=TXN,
    )

    def permit(nonce, amount="1", expires=100):
        p = TokenPermit(
            token_id=TOKEN,
            owner=owner,
            spender=ADDR,
            value=amount,
            nonce=nonce,
            expires_at_block=expires,
        )
        proof = PQSignatureProof.sign(p.signing_bytes(), private_key)
        return TokenOperation(
            "transfer_with_permit",
            token_id=TOKEN,
            owner=owner,
            transfers=[{"to": ADDR, "amount": amount}],
            permit=p.to_dict(),
            proof=proof.to_dict(),
        )

    first = ledger.apply(permit(1, "0"), ADDR, block_index=3, txn_id=TXN2)
    assert ledger.permit_nonces[TOKEN][owner] == 1
    second = ledger.apply(permit(2, "1"), ADDR, block_index=4, txn_id="dd" * 32)
    ledger.reverse(second)
    assert ledger.permit_nonces[TOKEN][owner] == 1
    ledger.reverse(first)
    assert owner not in ledger.permit_nonces.get(TOKEN, {})
    with pytest.raises(TokenOperationException):
        ledger.apply(permit(3, "1000"), ADDR, block_index=5, txn_id="ee" * 32)


def test_token_state_edge_paths():
    async def run():
        from tests.unittests.core.test_tokenstate import FakeDB, make_block

        private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
        address = encode_pq_address(public_key)
        db = FakeDB()
        state = TokenState(db)
        await state.save()
        block = make_block(private_key, public_key, address)
        await state.apply_block(block)
        await state.save()
        loaded = TokenState(db)
        await loaded.load()
        assert loaded.ledger.get_token(TOKEN)

        bad = SimpleNamespace(public_key="zz", version=8, relationship=create_op())
        with pytest.raises(ValueError):
            TokenState._actor(bad)
        bad.public_key = "00"
        with pytest.raises(ValueError):
            TokenState._actor(bad)

        non_token = SimpleNamespace(
            index=CHAIN.TOKEN_OPERATIONS_FORK,
            transactions=[SimpleNamespace(relationship=None, version=8)],
        )
        await state.validate_block(non_token)
        await state.apply_block(non_token)
        below = make_block(private_key, public_key, address, index=1)
        assert await state.apply_block(below) == []
        with pytest.raises(ValueError):
            await state.validate_block(below)
        wrong_version = make_block(
            private_key, public_key, address, index=CHAIN.TOKEN_OPERATIONS_FORK
        )
        wrong_version.transactions[0].version = 7
        with pytest.raises(ValueError):
            await state.validate_block(wrong_version)
        with pytest.raises(ValueError):
            await state.apply_block(wrong_version)

    asyncio.run(run())


def test_limit_edges():
    ledger = TokenLedger()
    ledger.apply(
        TokenOperation("create", name="Limit", symbol="LIM", decimals=0, minter=ADDR),
        ADDR,
        block_index=1,
        txn_id=TOKEN,
    )
    ledger.apply(
        TokenOperation(
            "mint",
            token_id=TOKEN,
            to=ADDR,
            amount=str(MAX_UINT128),
        ),
        ADDR,
        block_index=2,
        txn_id=TXN,
    )
    with pytest.raises(TokenOperationException):
        ledger.apply(
            TokenOperation("mint", token_id=TOKEN, to=ADDR, amount="1"),
            ADDR,
            block_index=3,
            txn_id=TXN2,
        )
    ledger.tokens[TOKEN]["total_supply"] = 0
    with pytest.raises(TokenOperationException):
        ledger.apply(
            TokenOperation("burn", token_id=TOKEN, amount="1"),
            ADDR,
            block_index=4,
            txn_id="dd" * 32,
        )


def test_permit_operation_mismatch_edges():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    owner = encode_pq_address(public_key)
    permit = TokenPermit(
        token_id=TOKEN,
        owner=owner,
        spender=ADDR,
        value="1",
        nonce=1,
        expires_at_block=10,
    )
    proof = PQSignatureProof.sign(permit.signing_bytes(), private_key)
    with pytest.raises(TokenOperationException):
        TokenOperation(
            "transfer_with_permit",
            token_id="ff" * 32,
            owner=owner,
            transfers=[{"to": ADDR, "amount": "1"}],
            permit=permit.to_dict(),
            proof=proof.to_dict(),
        )
    with pytest.raises(TokenOperationException):
        TokenOperation(
            "transfer_with_permit",
            token_id=TOKEN,
            owner=ADDR,
            transfers=[{"to": ADDR, "amount": "1"}],
            permit=permit.to_dict(),
            proof=proof.to_dict(),
        )


def test_delta_balance_negative_guard():
    ledger = TokenLedger()
    with pytest.raises(TokenOperationException):
        ledger._delta_balance([], "direct", TOKEN, TXN, 1, ADDR, -1)
