import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import is_pq_address
from yadacoin.core.pqkeychain import (
    pq_kel_key,
    pq_kel_precommitments,
    pq_kel_seed,
)


def test_pq_kel_seed_is_deterministic_and_indexed():
    a = pq_kel_seed("mnemonic", "pin", 0)
    b = pq_kel_seed("mnemonic", "pin", 0)
    c = pq_kel_seed("mnemonic", "pin", 1)
    assert len(a) == 32
    assert a == b
    assert a != c
    with pytest.raises(ValueError):
        pq_kel_seed("mnemonic", "pin", -1)
    with pytest.raises(ValueError):
        pq_kel_seed("mnemonic", "pin", True)


def test_pq_kel_key_and_precommitments():
    private_key, public_key, address = pq_kel_key("mnemonic", "pin", 0)
    assert pqcrypto.mldsa_public_key_bytes(private_key) == public_key
    assert is_pq_address(address)
    current, nxt, twice = pq_kel_precommitments("mnemonic", "pin", 0)
    assert current == address
    assert len({current, nxt, twice}) == 3
    assert all(is_pq_address(item) for item in (current, nxt, twice))


def test_pq_kel_seed_accepts_bytes_and_rejects_other_types():
    assert pq_kel_seed(b"mnemonic", "pin", 0) == pq_kel_seed("mnemonic", "pin", 0)
    with pytest.raises(ValueError):
        pq_kel_seed(123, "pin", 0)
