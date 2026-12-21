from types import SimpleNamespace

import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.dualrotation import KELRotationElement
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.tokenoperation import TokenOperation
from yadacoin.core.transaction import (
    InvalidRelationshipHashException,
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
    txn.time = 1700000000
    txn.dh_public_key = ""
    txn.rid = ""
    txn.relationship = ""
    txn.relationship_hash = ""
    txn.fee = 0.0
    txn.masternode_fee = 0.0
    txn.requester_rid = ""
    txn.requested_rid = ""
    txn.public_key_hash = ""
    txn.prerotated_key_hash = ""
    txn.twice_prerotated_key_hash = ""
    txn.prev_public_key_hash = ""
    txn.inception_public_key_hash = ""
    txn.rotations = []
    return txn


def test_tx_id_and_commitment_relationship_branch():
    assert Transaction._tx_id({"id": "d"}) == "d"
    assert Transaction._tx_id(SimpleNamespace(transaction_signature="o")) == "o"

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([61]) * 32)
    from yadacoin.core.identityannouncement import IdentityAnnouncement

    rel = object.__new__(IdentityAnnouncement)
    txn = _txn()
    txn.relationship = rel
    txn.public_key = public_key.hex()
    txn.public_key_hash = "pkh"

    async def _empty(*args, **kwargs):
        if False:
            yield None

    txn.config = SimpleNamespace(
        mongo=SimpleNamespace(
            async_db=SimpleNamespace(
                blocks=SimpleNamespace(find=lambda *a, **k: _empty()),
                miner_transactions=SimpleNamespace(find=lambda *a, **k: _empty()),
            )
        ),
        LatestBlock=SimpleNamespace(block=SimpleNamespace(index=0)),
        app_log=SimpleNamespace(debug=lambda *a, **k: None),
    )
    import asyncio

    assert asyncio.run(txn.pq_committed_public_key()) == public_key


def test_verify_signature_v8_bytes_and_invalid_key():
    import asyncio

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([62]) * 32)
    txn = _txn()
    txn.sign_pq_transaction("ab" * 32, private_key, public_key)
    txn.verify_signature(None, "ab" * 32, expected_pq_public=public_key)
    with pytest.raises(InvalidTransactionSignatureException, match="valid ML-DSA"):
        txn.verify_signature(None, "ab" * 32, expected_pq_public="zz")

    legacy = _txn(version=7)
    legacy.public_key = "zz"
    legacy.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(block=SimpleNamespace(index=0))
    )
    with pytest.raises(InvalidTransactionException, match="not a valid address key"):
        asyncio.run(legacy.verify())


def test_generate_hash_token_relationship_branch():
    from coincurve import PrivateKey

    txn = _txn()
    txn.public_key = (
        PrivateKey(bytes([64]) * 32).public_key.format(compressed=True).hex()
    )
    txn.relationship = TokenOperation("create", name="Token", symbol="TKN", decimals=0)
    txn.relationship_hash = "00" * 32
    import asyncio

    with pytest.raises(InvalidRelationshipHashException):
        asyncio.run(txn.generate_hash())


def test_rotation_structure_and_signature_failures():
    from yadacoin.core.transaction import KELRotationElement as TxnElement

    from yadacoin.core.pqkeychain import pq_kel_key

    keys = [pq_kel_key("rotation-helper", "", i) for i in range(4)]
    txn = _txn()
    txn.rotations = [
        TxnElement(
            keys[0][2],
            keys[1][2],
            keys[2][2],
            public_key=keys[0][1].hex(),
            prev_public_key_hash="tip",
        ),
        TxnElement(
            keys[1][2],
            keys[2][2],
            keys[3][2],
            public_key=keys[1][1].hex(),
            signature="s",
            prev_public_key_hash=keys[0][2],
        ),
    ]
    txn.public_key_hash = "different"
    txn.prerotated_key_hash = keys[1][2]
    txn.twice_prerotated_key_hash = keys[2][2]
    with pytest.raises(ValueError, match="must mirror"):
        txn.validate_rotations_structure()

    txn = _txn()
    txn.rotations = [
        TxnElement("a", "b", "c"),
        TxnElement("b", "c", "d", public_key="", signature=""),
    ]
    with pytest.raises(
        InvalidTransactionSignatureException, match="missing its public_key"
    ):
        txn.verify_rotation_signatures("ab" * 32)

    txn.rotations[1] = TxnElement("b", "c", "d", public_key="zz", signature="s")
    with pytest.raises(
        InvalidTransactionSignatureException, match="invalid public key"
    ):
        txn.verify_rotation_signatures("ab" * 32)

    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([63]) * 32)
    txn.rotations[1] = TxnElement(
        "b",
        "c",
        "d",
        public_key=public_key.hex(),
        signature="AAAA",
    )
    with pytest.raises(
        InvalidTransactionSignatureException, match="ML-DSA signature did not verify"
    ):
        txn.verify_rotation_signatures("ab" * 32)


def test_detached_signature_invalid_inputs():
    assert not Transaction._verify_detached_signature("!!", b"m", "zz")
    assert not Transaction._verify_detached_signature("AAAA", b"m", "zz")


def test_relationship_helpers():
    from yadacoin.core.credentialannouncement import CredentialAnnouncement

    assert Transaction._credential_announcement_of(None) is None
    rel = object.__new__(CredentialAnnouncement)
    assert (
        Transaction._credential_announcement_of({"relationship": {"credential": {}}})
        == {}
    )
    assert Transaction._credential_announcement_of({"relationship": rel}) is rel
    assert Transaction._credential_expiry(SimpleNamespace(expires=5)) is None
