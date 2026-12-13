import base64

import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.pqsignature import PQSignatureError, PQSignatureProof
from yadacoin.core.transaction import Input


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


def test_input_witness_roundtrip_and_hash_shape():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    proof = PQSignatureProof.sign(b"hash", private_key, public_key)
    inp = Input("prev-txn-id", witness=proof.to_dict())
    assert inp.to_dict()["witness"] == proof.to_dict()
    restored = Input.from_dict(inp.to_dict())
    assert restored.to_dict() == inp.to_dict()
    assert "witness" not in Input("prev-txn-id").to_dict()


def test_pq_signature_proof_rejects_bad_values():
    with pytest.raises(PQSignatureError):
        PQSignatureProof("", "sig")
    with pytest.raises(PQSignatureError):
        PQSignatureProof("00", "")
    with pytest.raises(PQSignatureError):
        PQSignatureProof("00", "sig").address
    with pytest.raises(PQSignatureError):
        PQSignatureProof.from_dict(None)
