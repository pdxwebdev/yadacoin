import pytest
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core import pqcrypto
from yadacoin.core.dualrotation import KELRotationElement, validate_rotations
from yadacoin.core.pqaddress import (
    PQAddressError,
    encode_pq_address,
    validate_upgrade_sequence,
)


def _secp(index):
    public_key = PrivateKey(bytes([index]) * 32).public_key.format(compressed=True)
    return public_key.hex(), str(P2PKHBitcoinAddress.from_pubkey(public_key))


def _pq(index):
    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([index]) * 32)
    return public_key.hex(), encode_pq_address(public_key)


def _element(pkh, prerotated, twice, public_key="", signature="", prev=""):
    return KELRotationElement(
        public_key_hash=pkh,
        prerotated_key_hash=prerotated,
        twice_prerotated_key_hash=twice,
        public_key=public_key,
        signature=signature,
        prev_public_key_hash=prev,
    )


def test_upgrade_sequence_marks_transition():
    secp_pub, secp_addr = _secp(1)
    _, pq_addr = _pq(2)
    assert validate_upgrade_sequence([secp_addr, secp_addr]) is False
    assert validate_upgrade_sequence([secp_addr, pq_addr]) is True
    assert validate_upgrade_sequence([pq_addr]) is True


def test_downgrade_precommitment_is_rejected():
    secp_pub, secp_addr = _secp(1)
    _, pq_addr = _pq(2)
    with pytest.raises(PQAddressError, match="secp precommitment after PQ"):
        validate_upgrade_sequence([pq_addr, secp_addr])


def test_secp_to_pq_upgrade_rotation_is_allowed():
    secp_pub, secp_addr = _secp(1)
    pq2_pub, pq2_addr = _pq(2)
    _, pq3_addr = _pq(3)
    _, pq4_addr = _pq(4)
    rotations = [
        _element(secp_addr, pq2_addr, pq3_addr, public_key=secp_pub),
        _element(
            pq2_addr,
            pq3_addr,
            pq4_addr,
            public_key=pq2_pub,
            signature="s",
            prev=secp_addr,
        ),
    ]
    assert validate_rotations(rotations, max_rotations=2)


def test_pq_inception_rotation_is_allowed():
    pq2_pub, pq2_addr = _pq(2)
    pq3_pub, pq3_addr = _pq(3)
    _, pq4_addr = _pq(4)
    _, pq5_addr = _pq(5)
    rotations = [
        _element(pq2_addr, pq3_addr, pq4_addr, public_key=pq2_pub),
        _element(
            pq3_addr,
            pq4_addr,
            pq5_addr,
            public_key=pq3_pub,
            signature="s",
            prev=pq2_addr,
        ),
    ]
    assert validate_rotations(rotations, max_rotations=2)


def test_pq_to_secp_downgrade_rotation_is_rejected():
    _, secp_addr = _secp(1)
    _, pq2_addr = _pq(2)
    pq3_pub, pq3_addr = _pq(3)
    _, pq4_addr = _pq(4)
    rotations = [
        _element(pq2_addr, pq3_addr, pq4_addr),
        _element(
            pq3_addr,
            pq4_addr,
            secp_addr,
            public_key=pq3_pub,
            signature="s",
            prev=pq2_addr,
        ),
    ]
    with pytest.raises(PQAddressError, match="secp precommitment after PQ"):
        validate_rotations(rotations, max_rotations=2)


def test_revealed_key_must_match_precommitted_hash():
    secp_pub, secp_addr = _secp(1)
    _, pq2_addr = _pq(2)
    _, pq3_addr = _pq(3)
    _, pq4_addr = _pq(4)
    rotations = [
        _element(secp_addr, pq2_addr, pq3_addr),
        _element(
            pq2_addr,
            pq3_addr,
            pq4_addr,
            public_key=secp_pub,
            signature="s",
            prev=secp_addr,
        ),
    ]
    with pytest.raises(ValueError, match="does not hash to public_key_hash"):
        validate_rotations(rotations, max_rotations=2)
