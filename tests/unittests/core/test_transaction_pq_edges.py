import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.chain import CHAIN
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.transaction import (
    Input,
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
    txn.pq_public_key = ""
    txn.transaction_signature = ""
    txn.hash = "ab" * 32
    txn.public_key_hash = ""
    txn.prerotated_key_hash = ""
    txn.twice_prerotated_key_hash = ""
    txn.prev_public_key_hash = ""
    txn.inception_public_key_hash = ""
    txn.relationship = ""
    return txn


def test_normalize_pq_public_key_validation():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([1]) * 32)
    assert Transaction._normalize_pq_public_key(public_key.hex().upper()) == (
        public_key.hex()
    )
    assert Transaction._normalize_pq_public_key("") == ""
    with pytest.raises(InvalidTransactionException, match="hex encoded"):
        Transaction._normalize_pq_public_key("zz")
    with pytest.raises(InvalidTransactionException, match="1952 bytes"):
        Transaction._normalize_pq_public_key("aa")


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


def test_sign_pq_input_witnesses_requires_keys():
    private_key, _ = pqcrypto.pq_keypair_from_seed(bytes([3]) * 32)
    txn = _txn()
    txn.inputs = [Input("a" * 64)]
    with pytest.raises(InvalidTransactionException, match="version 8"):
        _txn(version=7).sign_pq_input_witnesses("ab" * 32, {})
    with pytest.raises(InvalidTransactionException, match="missing PQ private key"):
        txn.sign_pq_input_witnesses("ab" * 32, {})
    txn.sign_pq_input_witnesses("ab" * 32, {"a" * 64: private_key})
    assert txn.inputs[0].witness["public_key"]


def test_verify_pq_input_witnesses_rejects_invalid_cases():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([4]) * 32)
    other_key, other_public = pqcrypto.pq_keypair_from_seed(bytes([5]) * 32)
    address = encode_pq_address(public_key)
    input_id = "b" * 64
    txn = _txn()
    txn.inputs = [Input(input_id)]
    txn.sign_pq_input_witnesses("ab" * 32, {input_id: private_key})

    assert txn.verify_pq_input_witnesses("ab" * 32, {input_id: address})
    with pytest.raises(InvalidTransactionException, match="version 8"):
        _txn(version=7).verify_pq_input_witnesses("ab" * 32, {})
    with pytest.raises(InvalidTransactionException, match="missing output address"):
        txn.verify_pq_input_witnesses("ab" * 32, {})
    with pytest.raises(InvalidTransactionException, match="does not spend a PQ output"):
        txn.verify_pq_input_witnesses(
            "ab" * 32, {input_id: "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"}
        )
    with pytest.raises(InvalidTransactionException, match="no PQ witness"):
        txn.inputs[0].witness = None
        txn.verify_pq_input_witnesses("ab" * 32, {input_id: address})
    txn.sign_pq_input_witnesses("ab" * 32, {input_id: other_key})
    with pytest.raises(InvalidTransactionException, match="invalid PQ witness"):
        txn.verify_pq_input_witnesses("ab" * 32, {input_id: address})


def test_pq_key_from_bytes_and_commitment_helpers():
    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([6]) * 32)
    assert Transaction._pq_key_from_bytes(None) is None
    assert Transaction._pq_key_from_bytes("zz") is None
    assert Transaction._pq_key_from_bytes("aa") is None
    assert Transaction._pq_key_from_bytes(public_key) == public_key
    assert Transaction._pq_key_from_bytes(public_key.hex()) == public_key

    tx = {
        "id": "tx1",
        "inception_public_key_hash": "inc",
        "public_key_hash": "pkh",
        "pq_public_key": public_key.hex(),
        "relationship": {},
    }
    assert Transaction._pq_commitment_from_tx(tx) == (
        public_key,
        "inc",
        "pkh",
        "tx1",
    )
    rel_tx = _txn()
    rel_tx.transaction_signature = "tx2"
    rel_tx.inception_public_key_hash = "inc"
    rel_tx.public_key_hash = "pkh"
    from yadacoin.core.identityannouncement import IdentityAnnouncement

    rel = object.__new__(IdentityAnnouncement)
    rel.pq_public_key = public_key.hex()
    rel_tx.relationship = rel
    assert Transaction._pq_commitment_from_tx(rel_tx)[0] == public_key
    assert Transaction._pq_commitment_from_tx({}) is None
    with pytest.raises(
        InvalidTransactionSignatureException, match="conflicting ML-DSA"
    ):
        Transaction._pq_commitment_from_tx(
            {
                "pq_public_key": public_key.hex(),
                "relationship": {
                    "identity": {"pq_public_key": bytes([7] * 1952).hex()}
                },
            }
        )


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


def test_pq_committed_public_key_paths():
    import asyncio
    from types import SimpleNamespace

    from yadacoin.core.identityannouncement import IdentityAnnouncement

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([31]) * 32)
    other_private, other_public = pqcrypto.pq_keypair_from_seed(bytes([32]) * 32)

    coinbase = _txn()
    coinbase.coinbase = True
    coinbase.pq_public_key = public_key.hex()
    assert asyncio.run(coinbase.pq_committed_public_key()) == public_key

    no_inception = _txn()
    assert asyncio.run(no_inception.pq_committed_public_key()) is None

    own = _txn()
    own.inception_public_key_hash = "inc"
    own.public_key_hash = "pkh"
    own.transaction_signature = "self"
    own.pq_public_key = public_key.hex()
    own.config = _pq_committed_config()
    from unittest.mock import MagicMock

    own.app_log = MagicMock()
    assert asyncio.run(own.pq_committed_public_key()) == public_key

    conflicting = _txn()
    conflicting.inception_public_key_hash = "inc"
    conflicting.public_key_hash = "pkh"
    conflicting.transaction_signature = "other"
    conflicting.pq_public_key = other_public.hex()
    with pytest.raises(
        InvalidTransactionSignatureException, match="multiple conflicting"
    ):
        asyncio.run(own.pq_committed_public_key(batch_txns=[conflicting]))

    block = SimpleNamespace(
        index=1,
        transactions=[
            {
                "id": "blocktx",
                "inception_public_key_hash": "inc",
                "pq_public_key": other_public.hex(),
            }
        ],
    )
    with pytest.raises(
        InvalidTransactionSignatureException, match="multiple conflicting"
    ):
        asyncio.run(own.pq_committed_public_key(block=block))

    db_block = {
        "transactions": [
            {
                "id": "dbtx",
                "inception_public_key_hash": "inc",
                "pq_public_key": other_public.hex(),
            }
        ]
    }
    own.config = _pq_committed_config(blocks=_Collection([db_block]))
    with pytest.raises(
        InvalidTransactionSignatureException, match="multiple conflicting"
    ):
        asyncio.run(own.pq_committed_public_key())

    own.config = _pq_committed_config(
        mempool=_Collection(
            [
                {
                    "id": "self",
                    "inception_public_key_hash": "inc",
                    "pq_public_key": other_public.hex(),
                },
                {
                    "id": "mempool",
                    "inception_public_key_hash": "inc",
                    "pq_public_key": other_public.hex(),
                },
            ]
        )
    )
    with pytest.raises(
        InvalidTransactionSignatureException, match="multiple conflicting"
    ):
        asyncio.run(own.pq_committed_public_key())

    own.config = _pq_committed_config(blocks=_Collection(error=RuntimeError("db")))
    assert asyncio.run(own.pq_committed_public_key()) == public_key
    own.app_log.debug.assert_called()

    own.config = _pq_committed_config()
    rel = object.__new__(IdentityAnnouncement)
    rel.pq_public_key = public_key.hex()
    own.relationship = rel
    own.pq_public_key = ""
    assert asyncio.run(own.pq_committed_public_key()) == public_key

    own.relationship = ""
    own.pq_public_key = public_key.hex()
    own.config = _pq_committed_config(latest=CHAIN.PQ_SIGNATURE_FORK)
    with pytest.raises(InvalidTransactionSignatureException, match="confirmed before"):
        asyncio.run(own.pq_committed_public_key())


def test_pq_commitments_allowed_gate():
    txn = _txn()
    txn.pq_public_key = "aa"
    txn._require_pq_commitments_allowed(CHAIN.PQ_COMMITMENT_FORK)
    with pytest.raises(InvalidTransactionException, match="not activated"):
        txn._require_pq_commitments_allowed(CHAIN.PQ_COMMITMENT_FORK - 1)


def test_pq_commitment_batch_block_and_db_branches():
    import asyncio
    from types import SimpleNamespace

    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([71]) * 32)
    _, other_public = pqcrypto.pq_keypair_from_seed(bytes([72]) * 32)

    own = _txn()
    own.inception_public_key_hash = "inc"
    own.public_key_hash = "pkh"
    own.transaction_signature = "self"
    own.pq_public_key = public_key.hex()
    own.config = _pq_committed_config()
    own.app_log = __import__("unittest.mock").mock.MagicMock()

    self_tx = _txn()
    self_tx.inception_public_key_hash = "inc"
    self_tx.public_key_hash = "pkh"
    self_tx.transaction_signature = "self"
    self_tx.pq_public_key = other_public.hex()
    assert asyncio.run(own.pq_committed_public_key(batch_txns=[own])) == public_key

    nonmatching = _txn()
    nonmatching.inception_public_key_hash = "other"
    nonmatching.pq_public_key = other_public.hex()
    assert (
        asyncio.run(own.pq_committed_public_key(batch_txns=[nonmatching])) == public_key
    )

    bad_block = SimpleNamespace(index="bad", transactions=[])
    assert asyncio.run(own.pq_committed_public_key(block=bad_block)) == public_key

    prior_dict = {
        "id": "prior",
        "inception_public_key_hash": "inc",
        "pq_public_key": other_public.hex(),
    }
    with pytest.raises(
        InvalidTransactionSignatureException, match="multiple conflicting"
    ):
        asyncio.run(
            own.pq_committed_public_key(
                block=SimpleNamespace(index=5, transactions=[prior_dict]),
                extra_blocks=[SimpleNamespace(index=4, transactions=[])],
            )
        )

    empty_db = _pq_committed_config(blocks=_Collection([]))
    own.config = empty_db
    assert (
        asyncio.run(
            own.pq_committed_public_key(
                extra_blocks=[SimpleNamespace(index=3, transactions=[])]
            )
        )
        == public_key
    )

    own.config = _pq_committed_config(
        blocks=_Collection([{"transactions": [nonmatching]}])
    )
    assert asyncio.run(own.pq_committed_public_key()) == public_key


def test_verify_signature_hybrid_paths():
    import asyncio
    import base64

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
    txn.verify_signature(None, "ab" * 32, require_pq=False)

    txn.public_key = "zz"
    with pytest.raises(
        InvalidTransactionSignatureException, match="signature did not verify"
    ):
        txn.verify_signature(None, "ab" * 32, require_pq=False)

    txn = _txn(version=7)
    txn.transaction_signature = base64.b64encode(b"legacy").decode()
    with pytest.raises(InvalidTransactionSignatureException, match="not post-quantum"):
        txn.verify_signature(
            None, "ab" * 32, require_pq=True, expected_pq_public=pq_public
        )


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


def test_pq_commitment_nonmatching_block_and_bad_latest():
    import asyncio
    from types import SimpleNamespace

    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([82]) * 32)
    _, other_public = pqcrypto.pq_keypair_from_seed(bytes([83]) * 32)
    own = _txn()
    own.inception_public_key_hash = "inc"
    own.public_key_hash = "pkh"
    own.transaction_signature = "self"
    own.pq_public_key = public_key.hex()
    own.config = _pq_committed_config()
    own.app_log = __import__("unittest.mock").mock.MagicMock()

    nonmatching = {
        "id": "other",
        "inception_public_key_hash": "other",
        "pq_public_key": other_public.hex(),
    }
    assert (
        asyncio.run(
            own.pq_committed_public_key(
                block=SimpleNamespace(index=5, transactions=[nonmatching])
            )
        )
        == public_key
    )

    own.config.LatestBlock = SimpleNamespace(block=SimpleNamespace(index="bad"))
    assert asyncio.run(own.pq_committed_public_key()) == public_key
