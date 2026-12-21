import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.chain import CHAIN
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.transaction import (
    InvalidTransactionException,
    InvalidTransactionSignatureException,
    Transaction,
)


def _txn(version=8):
    txn = object.__new__(Transaction)
    txn.version = version
    txn.coinbase = False
    txn.inputs = []
    txn.outputs = []
    txn.public_key = ""
    txn.transaction_signature = ""
    txn.hash = "ab" * 32
    txn.public_key_hash = ""
    txn.prerotated_key_hash = ""
    txn.twice_prerotated_key_hash = ""
    txn.prev_public_key_hash = ""
    txn.inception_public_key_hash = ""
    txn.relationship = ""
    return txn


def test_sign_and_verify_pq_transaction_signature():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([2]) * 32)
    txn = _txn()
    txn.sign_pq_transaction("ab" * 32, private_key, public_key)
    assert txn.public_key == public_key.hex()
    assert txn.verify_pq_transaction_signature("ab" * 32)
    assert not txn.verify_pq_transaction_signature("cd" * 32)
    with pytest.raises(InvalidTransactionException, match="valid ML-DSA"):
        txn.verify_pq_transaction_signature("ab" * 32, expected_public_key="zz")
    with pytest.raises(InvalidTransactionException, match="version 8"):
        _txn(version=7).sign_pq_transaction("ab" * 32, private_key)
    with pytest.raises(InvalidTransactionException, match="version 8"):
        _txn(version=7).verify_pq_transaction_signature("ab" * 32)


def test_version_and_pq_requirement_helpers():
    txn = _txn()
    txn.coinbase = True
    assert txn.requires_pq_signature()
    txn.coinbase = False
    assert not txn.requires_pq_signature()
    txn.public_key_hash = "pkh"
    assert txn.requires_pq_signature()
    with pytest.raises(InvalidTransactionException, match="unsupported"):
        txn9 = _txn(version=9)
        txn9._require_supported_version()
    with pytest.raises(
        InvalidTransactionException, match="invalid transaction version"
    ):
        bad = _txn()
        bad.version = "x"
        bad._require_supported_version()
    assert Transaction._tx_matches_inception({"inception_public_key_hash": "i"}, "i")
    assert Transaction._tx_matches_inception({"public_key_hash": "i"}, "i")
    obj = _txn()
    obj.public_key_hash = "i"
    assert Transaction._tx_matches_inception(obj, "i")


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)
        self._iter = None

    def __aiter__(self):
        self._iter = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


class _Collection:
    def __init__(self, docs=None, error=None):
        self.docs = docs or []
        self.error = error

    def find(self, *args, **kwargs):
        if self.error:
            raise self.error
        return _Cursor(self.docs)


def _pq_committed_config(blocks=None, mempool=None, latest=0):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    return SimpleNamespace(
        mongo=SimpleNamespace(
            async_db=SimpleNamespace(
                blocks=blocks or _Collection(),
                miner_transactions=mempool or _Collection(),
            )
        ),
        LatestBlock=SimpleNamespace(block=SimpleNamespace(index=latest)),
        app_log=MagicMock(),
    )


def test_pq_commitments_allowed_gate():
    txn = _txn()
    assert txn._require_pq_commitments_allowed(CHAIN.PQ_COMMITMENT_FORK) is None
    assert txn._require_pq_commitments_allowed(CHAIN.PQ_COMMITMENT_FORK - 1) is None


def test_verify_signature_rejects_hybrid_always():
    from coincurve import PrivateKey

    secp_priv = "08" * 32
    secp_public = PrivateKey.from_hex(secp_priv).public_key.format(compressed=True)
    pq_private, pq_public = pqcrypto.pq_keypair_from_seed(bytes([73]) * 32)
    hybrid = pqcrypto.hybrid_sign(
        ("ab" * 32).encode(), secp_priv, pq_private, pq_public
    )
    txn = _txn(version=7)
    txn.public_key = secp_public.hex()
    txn.transaction_signature = hybrid
    with pytest.raises(
        InvalidTransactionSignatureException, match="hybrid signatures are not allowed"
    ):
        txn.verify_signature(None, "ab" * 32, require_pq=False)


def test_issuer_identity_tag_and_verify_time():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from coincurve import PrivateKey

    txn = _txn()
    public_key = PrivateKey(bytes([74]) * 32).public_key.format(compressed=True)
    with patch(
        "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
        new=__import__("unittest.mock").mock.AsyncMock(return_value=SimpleNamespace()),
    ), patch(
        "yadacoin.core.keyeventlog.KeyEventLog._inception_tag",
        return_value="tag",
    ):
        assert asyncio.run(txn._issuer_identity_tag(public_key.hex())) == "tag"
    with patch(
        "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
        new=__import__("unittest.mock").mock.AsyncMock(side_effect=RuntimeError("no")),
    ):
        assert asyncio.run(txn._issuer_identity_tag(public_key.hex()))
        assert asyncio.run(txn._issuer_identity_tag("zz")) == "zz"
    assert Transaction._verify_time(None) > 0
    assert Transaction._verify_time(SimpleNamespace(time="bad")) > 0


