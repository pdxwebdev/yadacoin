import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import (
    decode_pq_address,
    encode_pq_address,
    ml_dsa_public_key_hash,
)
from yadacoin.core.pqkeychain import pq_kel_key, pq_kel_seed


def test_node_and_kel_derivations_are_domain_separated():
    seed = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"
    second_factor = "audit-second-factor"
    node_seed = pqcrypto.pq_seed_from_material(seed, second_factor)
    kel_seed = pq_kel_seed(seed, second_factor, 0)
    assert node_seed != kel_seed
    assert len(node_seed) == 32
    assert len(kel_seed) == 32
    assert pqcrypto.pq_seed_from_material(seed, second_factor) == node_seed
    assert pq_kel_seed(seed, second_factor, 0) == kel_seed
    assert pq_kel_seed(seed, second_factor, 1) != kel_seed
    assert pq_kel_seed(seed, second_factor + "x", 0) != kel_seed


def test_pq_key_and_address_shapes():
    private_key, public_key, address = pq_kel_key("audit", "sf", 7)
    assert private_key is not None
    assert len(public_key) == 1952
    assert address == encode_pq_address(public_key)
    decoded = decode_pq_address(address)
    assert decoded["version"] == 1
    assert decoded["key_hash"] == ml_dsa_public_key_hash(public_key).hex()


def test_pq_address_version_is_not_secp():
    _, public_key, address = pq_kel_key("audit-2", "sf", 0)
    assert address.startswith("yada1")
    assert decode_pq_address(address)["version"] == 1
    with pytest.raises(Exception):
        decode_pq_address(address.replace("yada1", "bc1", 1))
