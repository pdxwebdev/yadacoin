import pytest
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core import pqcrypto
from yadacoin.core.keyeventlog import KeyEvent, KeyEventException, public_key_address
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.transaction import Output, Transaction


def _pq(index):
    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([index]) * 32)
    return public_key, encode_pq_address(public_key)


def test_public_key_address_is_type_aware():
    secp_pub = PrivateKey(bytes([1]) * 32).public_key.format(compressed=True)
    assert public_key_address(secp_pub.hex()) == str(
        P2PKHBitcoinAddress.from_pubkey(secp_pub)
    )
    pq_pub, pq_addr = _pq(2)
    assert public_key_address(pq_pub.hex()) == pq_addr


def test_pq_key_event_fields_verify():
    pq_pub, pq_addr = _pq(3)
    _, prerotated = _pq(4)
    _, twice = _pq(5)
    txn = Transaction(
        txn_time=1700000000,
        version=8,
        public_key=pq_pub.hex(),
        pq_public_key=pq_pub.hex(),
        public_key_hash=pq_addr,
        prerotated_key_hash=prerotated,
        twice_prerotated_key_hash=twice,
        outputs=[Output(prerotated, 1)],
    )
    KeyEvent(txn).verify_fields()


def test_pq_key_event_hash_mismatch_is_rejected():
    pq_pub, _ = _pq(3)
    _, other_addr = _pq(6)
    _, prerotated = _pq(4)
    _, twice = _pq(5)
    txn = Transaction(
        txn_time=1700000000,
        version=8,
        public_key=pq_pub.hex(),
        pq_public_key=pq_pub.hex(),
        public_key_hash=other_addr,
        prerotated_key_hash=prerotated,
        twice_prerotated_key_hash=twice,
        outputs=[Output(prerotated, 1)],
    )
    with pytest.raises(KeyEventException, match="does not match"):
        KeyEvent(txn).verify_fields()


def _transition_txn(prev, pkh, prerotated, twice):
    pq_pub, _ = _pq(9)
    return Transaction(
        txn_time=1700000000,
        version=8,
        public_key=pq_pub.hex(),
        pq_public_key=pq_pub.hex(),
        prev_public_key_hash=prev,
        public_key_hash=pkh,
        prerotated_key_hash=prerotated,
        twice_prerotated_key_hash=twice,
        outputs=[],
    )


def test_pq_tip_requires_pq_precommitments():
    _, pq2 = _pq(2)
    _, pq3 = _pq(3)
    _, pq4 = _pq(4)
    txn = _transition_txn(pq2, pq3, pq4, pq2)
    KeyEvent(txn).enforce_key_type_transition()


def test_pq_tip_rejects_secp_downgrade():
    secp_pub = PrivateKey(bytes([1]) * 32).public_key.format(compressed=True)
    secp_addr = str(P2PKHBitcoinAddress.from_pubkey(secp_pub))
    _, pq2 = _pq(2)
    _, pq3 = _pq(3)
    txn = _transition_txn(pq2, secp_addr, pq3, pq2)
    with pytest.raises(KeyEventException, match="must remain a yada1 PQ address"):
        KeyEvent(txn).enforce_key_type_transition()


def test_secp_tip_may_upgrade_to_pq():
    secp_pub = PrivateKey(bytes([1]) * 32).public_key.format(compressed=True)
    secp_addr = str(P2PKHBitcoinAddress.from_pubkey(secp_pub))
    _, pq2 = _pq(2)
    _, pq3 = _pq(3)
    txn = _transition_txn(secp_addr, pq2, pq3, pq2)
    KeyEvent(txn).enforce_key_type_transition()


def test_pq_fused_rotation_halves_verify_as_kel_events():
    import asyncio
    from types import SimpleNamespace

    from yadacoin.core.pqkeychain import pq_kel_key
    from yadacoin.core.pqv8 import build_pq_multi_rotation_txn

    seed = "pq-kel-half-seed"
    second_factor = "sf"
    start_index = 3
    tip_address = pq_kel_key(seed, second_factor, start_index)[2]
    tip = SimpleNamespace(
        public_key_hash=tip_address,
        counter=0,
        inception_public_key_hash=tip_address,
    )
    recipient = _pq(20)[1]
    txn = asyncio.run(
        build_pq_multi_rotation_txn(
            tip=tip,
            seed_material=seed,
            second_factor=second_factor,
            outputs=[{"to": recipient, "value": 1}],
            rotations=2,
            start_index=start_index,
        )
    )
    halves = txn.expand_multi_rotation_events()
    assert len(halves) == 2
    for half in halves:
        KeyEvent(half).verify_fields()
    assert halves[0].prerotated_key_hash == halves[1].public_key_hash
    assert halves[0].twice_prerotated_key_hash == halves[1].prerotated_key_hash
