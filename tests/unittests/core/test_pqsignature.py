import base64

import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.pqsignature import PQSignatureError, PQSignatureProof


def test_pq_signature_proof_roundtrip():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    address = encode_pq_address(public_key)
    message = b"transaction-or-permit-hash"
    proof = PQSignatureProof.sign(message, private_key, public_key)
    assert proof.address == address
    assert proof.verify(message, address)
    assert not proof.verify(message + b"x", address)
    assert not proof.verify(
        message,
        encode_pq_address(pqcrypto.pq_keypair_from_seed(bytes(range(1, 33)))[1]),
    )
    assert PQSignatureProof.from_dict(proof.to_dict()).to_dict() == proof.to_dict()
    assert len(base64.b64decode(proof.signature)) == 3309


def test_pq_signature_proof_rejects_bad_values():
    with pytest.raises(PQSignatureError):
        PQSignatureProof("", "sig")
    with pytest.raises(PQSignatureError):
        PQSignatureProof("00", "")
    with pytest.raises(PQSignatureError):
        PQSignatureProof("00", "sig").address
    with pytest.raises(PQSignatureError):
        PQSignatureProof.from_dict(None)


def test_v8_transaction_level_pq_signature():
    from yadacoin.core.chain import CHAIN
    from yadacoin.core.transaction import Transaction

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    txn = Transaction(
        public_key=public_key.hex(),
        inputs=[],
        outputs=[],
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
    )
    txn.sign_pq_transaction("v8-hash", private_key, public_key)
    assert txn.public_key == public_key.hex()
    assert txn.verify_pq_transaction_signature("v8-hash")
    assert not txn.verify_pq_transaction_signature("wrong-hash")
    other = pqcrypto.pq_keypair_from_seed(bytes(range(1, 33)))[1]
    assert not txn.verify_pq_transaction_signature("v8-hash", other.hex())


def test_v8_verify_signature_uses_mldsa_path():
    from yadacoin.core.chain import CHAIN
    from yadacoin.core.transaction import Transaction

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    txn = Transaction(
        public_key=public_key.hex(),
        inputs=[],
        outputs=[],
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
    )
    txn.sign_pq_transaction("verify-hash", private_key, public_key)
    txn.verify_signature(None, "verify-hash")
    with pytest.raises(Exception):
        txn.verify_signature(None, "wrong-hash")


def test_pq_signature_error_paths():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    proof = PQSignatureProof.sign(b"message", private_key, public_key)
    assert not proof.verify(b"message", "not-a-pq-address")
    bad = PQSignatureProof("zz", proof.signature)
    assert not bad.verify(b"message")
    assert PQSignatureProof.from_dict(proof) is proof
    assert "PQSignatureProof" in repr(proof)
