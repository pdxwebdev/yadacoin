import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from yadacoin.core.dualrotation import KELRotationElement
from yadacoin.core.transaction import (
    InvalidTransactionException,
    Transaction,
)


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def __aiter__(self):
        self._iter = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


def _config(docs=None, find_one=None):
    return SimpleNamespace(
        mongo=SimpleNamespace(
            async_db=SimpleNamespace(
                blocks=SimpleNamespace(find=lambda *a, **k: _Cursor(docs or [])),
                miner_transactions=SimpleNamespace(
                    find_one=AsyncMock(return_value=find_one)
                ),
            )
        )
    )


def _txn():
    txn = object.__new__(Transaction)
    txn.version = 8
    txn.config = _config()
    txn.transaction_signature = "me"
    txn.public_key = "pk"
    txn.public_key_hash = "pkh"
    txn.prerotated_key_hash = ""
    txn.twice_prerotated_key_hash = ""
    txn.prev_public_key_hash = ""
    txn.rotations = []
    txn.relationship = ""
    return txn


def test_claim_and_grant_reference_lookup_paths():
    txn = _txn()
    claim = {
        "id": "claim-tx",
        "relationship": {"claim": {"claim_id": "c", "claim_version": 1}},
    }
    credential = {
        "id": "cred-tx",
        "relationship": {"credential": {"claim": "c"}},
    }
    extra = SimpleNamespace(index=1, transactions=[claim, credential])
    assert asyncio.run(
        txn._references_claim(
            "claim-tx", batch_txns=[claim], extra_blocks=[extra], block_index=5
        )
    )
    assert asyncio.run(
        txn._find_grant(
            "cred-tx", batch_txns=[credential], extra_blocks=[extra], block_index=5
        )
    )
    txn.config = _config(docs=[{"index": 2, "transactions": [claim, credential]}])
    assert asyncio.run(txn._references_claim("claim-tx", block_index=5))
    assert asyncio.run(txn._find_grant("cred-tx", block_index=5))


def test_claim_reference_and_unique_claim():
    txn = _txn()
    txn.relationship = SimpleNamespace(claim_transaction_id="claim-tx", claim="c")
    claim = {
        "id": "claim-tx",
        "relationship": {"claim": {"claim_id": "c", "claim_version": 1}},
    }
    asyncio.run(txn.assert_claim_reference(batch_txns=[claim]))
    with pytest.raises(InvalidTransactionException, match="not a confirmed claim"):
        asyncio.run(txn.assert_claim_reference(batch_txns=[]))

    txn.relationship = SimpleNamespace(claim_id="c", claim_version=1)
    duplicate = {
        "id": "other",
        "transaction_signature": "other",
        "public_key": "pk2",
        "relationship": {"claim": {"claim_id": "c", "claim_version": 1}},
    }
    with patch.object(
        Transaction, "_issuer_identity_tag", AsyncMock(return_value="tag")
    ):
        with pytest.raises(InvalidTransactionException, match="Duplicate claim"):
            asyncio.run(txn.assert_unique_claim(batch_txns=[duplicate]))
        asyncio.run(
            txn.assert_unique_claim(
                batch_txns=[
                    {"id": "x", "relationship": {"claim": {"claim_id": "d"}}},
                    duplicate | {"id": "me", "transaction_signature": "me"},
                ]
            )
        )


def test_kel_slot_taken_paths():
    txn = _txn()
    txn.rotations = [KELRotationElement("a", "b", "c")]
    txn.public_key_hash = "a"
    txn.prev_public_key_hash = "prev"
    find_one = AsyncMock(return_value=None)
    txn.config.mongo.async_db.miner_transactions.find_one = find_one
    assert not asyncio.run(txn.is_kel_slot_taken())

    find_one.return_value = None
    find_one.side_effect = [None, None, {"id": "hit"}]
    assert asyncio.run(txn.is_kel_slot_taken())

    txn.rotations = []
    txn.public_key_hash = ""
    assert not asyncio.run(txn.is_kel_slot_taken())


def test_claim_id_helpers():
    claim = {
        "id": "claim-tx",
        "relationship": {"claim": {"claim_id": "c", "claim_version": 1}},
    }
    assert Transaction._claim_id_of(claim) == "c"
    assert Transaction._claim_announcement_of(claim) == {
        "claim_id": "c",
        "claim_version": 1,
    }
    assert Transaction._claim_id_of({"relationship": {"claim": {}}}) is None
    assert Transaction._claim_announcement_of({"relationship": {}}) is None


def test_claim_lookup_reaches_extra_blocks():
    txn = _txn()
    claim = {
        "id": "claim-tx",
        "relationship": {"claim": {"claim_id": "c", "claim_version": 1}},
    }
    extra = SimpleNamespace(index=1, transactions=[claim])
    assert asyncio.run(
        txn._references_claim("claim-tx", extra_blocks=[extra], block_index=None)
    )
    credential = {
        "id": "cred-tx",
        "relationship": {"credential": {"claim": "c"}},
    }
    extra.transactions = [credential]
    assert asyncio.run(
        txn._find_grant("cred-tx", extra_blocks=[extra], block_index=None)
    )


def test_kel_slot_skips_empty_key_hash():
    txn = _txn()
    txn.rotations = [KELRotationElement("a", "", "c")]
    txn.public_key_hash = "a"
    txn.prev_public_key_hash = "prev"
    txn.config.mongo.async_db.miner_transactions.find_one = AsyncMock(return_value=None)
    assert not asyncio.run(txn.is_kel_slot_taken())


def test_claim_reference_skips_wrong_extra_txn():
    txn = _txn()
    txn.relationship = SimpleNamespace(claim_transaction_id="claim-tx", claim="c")
    extra = SimpleNamespace(
        index=1,
        transactions=[
            {
                "id": "other",
                "relationship": {"claim": {"claim_id": "c", "claim_version": 1}},
            }
        ],
    )
    with pytest.raises(InvalidTransactionException, match="not a confirmed claim"):
        asyncio.run(txn.assert_claim_reference(extra_blocks=[extra], block_index=5))
