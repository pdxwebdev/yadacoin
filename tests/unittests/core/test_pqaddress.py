import hashlib

import pytest
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core import pqaddress


def synthetic_public_key(seed=1):
    return bytes((index * 37 + seed) % 256 for index in range(1952))


def test_encode_decode_roundtrip():
    public_key = synthetic_public_key()
    address = pqaddress.encode_pq_address(public_key)
    assert address.startswith("yada1")
    assert len(address) <= 90
    decoded = pqaddress.decode_pq_address(address)
    assert decoded["version"] == pqaddress.PQ_ADDRESS_VERSION
    assert decoded["hrp"] == "yada"
    assert decoded["key_hash"] == pqaddress.pq_public_key_hash(public_key).hex()
    assert pqaddress.verify_pq_address(address, public_key)
    assert not pqaddress.verify_pq_address(address, synthetic_public_key(2))


def test_hash_is_domain_separated_sha256():
    public_key = synthetic_public_key()
    expected = hashlib.sha256(b"yadacoin/pq-address/v1\x00" + public_key).hexdigest()
    assert pqaddress.pq_public_key_hash(public_key).hex() == expected
    assert pqaddress.pq_public_key_hash(public_key.hex()).hex() == expected


def test_uppercase_is_accepted_but_mixed_case_is_not():
    address = pqaddress.encode_pq_address(synthetic_public_key())
    assert pqaddress.is_pq_address(address.upper())
    index = next(i for i, char in enumerate(address) if char.isalpha())
    mixed = address[:index] + address[index].upper() + address[index + 1 :]
    assert not pqaddress.is_pq_address(mixed)


def test_bad_checksum_and_payload_are_rejected():
    address = pqaddress.encode_pq_address(synthetic_public_key())
    mutated = address[:-1] + ("q" if address[-1] != "q" else "p")
    assert not pqaddress.is_pq_address(mutated)
    assert not pqaddress.is_pq_address(address.replace("yada1", "yada2"))
    assert not pqaddress.is_pq_address("")
    assert not pqaddress.is_pq_address("yada1")
    assert not pqaddress.is_pq_address("yada1" + "q" * 100)


def test_wrong_key_and_payload_types_are_rejected():
    with pytest.raises(pqaddress.PQAddressError):
        pqaddress.pq_public_key_hash(b"short")
    with pytest.raises(pqaddress.PQAddressError):
        pqaddress.pq_public_key_hash(None)
    with pytest.raises(pqaddress.PQAddressError):
        pqaddress.pq_public_key_hash("zz")
    with pytest.raises(pqaddress.PQAddressError):
        pqaddress.encode_pq_address(synthetic_public_key(), version=2)
    with pytest.raises(pqaddress.PQAddressError):
        pqaddress.decode_pq_address(None)


def test_config_accepts_pq_and_legacy_addresses():
    from yadacoin.core.config import Config

    public_key = synthetic_public_key()
    address = pqaddress.encode_pq_address(public_key)
    assert Config.address_is_valid(address)
    legacy = str(
        P2PKHBitcoinAddress.from_pubkey(
            PrivateKey.from_int(12345).public_key.format(compressed=True)
        )
    )
    assert Config.address_is_valid(legacy)
    assert not Config.address_is_valid("not-an-address")


def test_address_key_type_and_upgrade_sequence():
    public_key = synthetic_public_key()
    pq = pqaddress.encode_pq_address(public_key)
    legacy = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"
    assert pqaddress.address_key_type(pq) == "pq"
    assert pqaddress.address_key_type(legacy) == "secp"
    assert pqaddress.validate_upgrade_sequence([legacy, pq, pq])
    with pytest.raises(pqaddress.PQAddressError):
        pqaddress.validate_upgrade_sequence([pq, legacy])
