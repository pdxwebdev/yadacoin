import base64
import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.block import Block
from yadacoin.core.chain import CHAIN


def test_pq_block_sign_and_verify():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK
    block.hash = "block-hash"
    block.sign_pq_block(private_key, public_key)
    assert block.public_key == public_key.hex()
    assert block.verify_pq_block_signature()
    block.verify_signature(None)
    block.hash = "other-hash"
    assert not block.verify_pq_block_signature()
    with pytest.raises(Exception):
        block.verify_signature(None)


def test_pq_block_signature_requires_activation():
    private_key, _ = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK - 1
    block.hash = "block-hash"
    with pytest.raises(Exception):
        block.sign_pq_block(private_key)


def test_pq_coinbase_matching_and_version_rule():
    from yadacoin.core.transaction import Output, Transaction

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    from yadacoin.core.pqaddress import encode_pq_address

    address = encode_pq_address(public_key)
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK
    block.public_key = public_key.hex()
    coinbase = Transaction(
        public_key=public_key.hex(),
        inputs=[],
        outputs=[{"to": address, "value": 1}],
        version=CHAIN.MULTI_ROTATION_TXN_VERSION,
        coinbase=True,
    )
    assert Block.is_coinbase(block, coinbase)
    assert Block.coinbase_version_allowed(block.index, coinbase)
    coinbase.version = 7
    assert not Block.coinbase_version_allowed(block.index, coinbase)
    assert Block.coinbase_version_allowed(block.index - 1, coinbase)


def test_v8_coinbase_is_single_pq_transaction(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from yadacoin.core.nodestester import NodesTester
    from yadacoin.core.pqaddress import encode_pq_address

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    monkeypatch.setattr(NodesTester, "successful_nodes", [], raising=False)
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK
    block.time = 1700000000
    block.config = SimpleNamespace(
        kel_manager=SimpleNamespace(node_pq_keypair=lambda: (private_key, public_key))
    )
    coinbase = asyncio.run(block.pay_masternodes([], None, 100))
    assert coinbase.version == CHAIN.MULTI_ROTATION_TXN_VERSION
    assert coinbase.public_key == public_key.hex()
    # V8 transactions always carry non-empty flat precommitments; the coinbase
    # is a fused two-rotation event (unconfirmed + confirming half).
    assert len(coinbase.rotations) == 2
    assert coinbase.public_key_hash == encode_pq_address(public_key)
    assert coinbase.prerotated_key_hash.startswith("yada1")
    assert coinbase.twice_prerotated_key_hash.startswith("yada1")
    assert coinbase.confirming_public_key_hash.startswith("yada1")
    assert coinbase.confirming_prerotated_key_hash.startswith("yada1")
    assert coinbase.confirming_twice_prerotated_key_hash.startswith("yada1")
    assert coinbase.prev_public_key_hash == ""
    assert coinbase.inception_public_key_hash == encode_pq_address(public_key)
    assert coinbase.outputs[-1].to == coinbase.prerotated_key_hash
    serialized = coinbase.to_dict()
    assert "rotations" not in serialized
    assert serialized["public_key"] == public_key.hex()
    assert serialized["public_key_hash"] == encode_pq_address(public_key)
    assert serialized["prerotated_key_hash"] == coinbase.prerotated_key_hash
    assert serialized["twice_prerotated_key_hash"] == coinbase.twice_prerotated_key_hash
    assert (
        serialized["confirming_public_key_hash"]
        == coinbase.confirming_public_key_hash
    )
    assert coinbase.rotations[1].signature
    assert coinbase.confirming_signature == coinbase.rotations[1].signature
    assert coinbase.inputs == []
    assert coinbase.outputs[0].to == coinbase.prerotated_key_hash
    assert pqcrypto.mldsa_verify(
        coinbase.transaction_signature,
        coinbase.hash.encode("utf-8"),
        public_key,
    )
    assert block.public_key == public_key.hex()
    assert Block.is_coinbase(block, coinbase)
    assert Block.coinbase_version_allowed(block.index, coinbase)


def test_pq_block_signature_invalid_public_key():
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK
    block.hash = "block-hash"
    block.public_key = "zz"
    block.signature = "sig"
    assert not block.verify_pq_block_signature()


def test_legacy_hybrid_block_signature_before_v8(monkeypatch):
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    secp_priv = "08" * 32
    from coincurve import PrivateKey

    secp_public = PrivateKey.from_hex(secp_priv).public_key.format(compressed=True)
    pq_private, pq_public = pqcrypto.pq_keypair_from_seed(bytes([51]) * 32)
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK - 1
    block.hash = "block-hash"
    block.public_key = secp_public.hex()
    block.signature = pqcrypto.hybrid_sign(
        b"block-hash", secp_priv, pq_private, pq_public
    )
    with pytest.raises(Exception, match="hybrid block signatures are not allowed"):
        block.verify_signature(None)


def test_non_pq_block_signature_at_pq_gate(monkeypatch):
    from coincurve import PrivateKey

    monkeypatch.setattr(CHAIN, "KEL_MULTI_ROTATION_FORK", 100)
    monkeypatch.setattr(CHAIN, "PQ_SIGNATURE_FORK", 50)
    private_key = PrivateKey.from_hex("08" * 32)
    block = Block()
    block.index = 60
    block.hash = "block-hash"
    block.public_key = private_key.public_key.format(compressed=True).hex()
    block.signature = base64.b64encode(private_key.sign(b"block-hash")).decode()
    with pytest.raises(Exception, match="not post-quantum"):
        block.verify_signature(None)


def test_v8_coinbase_requires_node_pq_key(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from yadacoin.core.keyrotation import KelMiningRatchetNotReady
    from yadacoin.core.nodestester import NodesTester

    monkeypatch.setattr(NodesTester, "successful_nodes", [], raising=False)
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK
    block.config = SimpleNamespace(
        kel_manager=SimpleNamespace(node_pq_keypair=lambda: None)
    )
    with pytest.raises(KelMiningRatchetNotReady, match="ML-DSA node key"):
        asyncio.run(block.pay_masternodes([], None, 100))


def test_invalid_legacy_hybrid_block_signature():
    from coincurve import PrivateKey

    secp_priv = "08" * 32
    secp_public = PrivateKey.from_hex(secp_priv).public_key.format(compressed=True)
    pq_private, pq_public = pqcrypto.pq_keypair_from_seed(bytes([52]) * 32)
    block = Block()
    block.index = CHAIN.KEL_MULTI_ROTATION_FORK - 1
    block.hash = "block-hash"
    block.public_key = secp_public.hex()
    block.signature = pqcrypto.hybrid_sign(
        b"different-message", secp_priv, pq_private, pq_public
    )
    with pytest.raises(Exception, match="hybrid block signatures are not allowed"):
        block.verify_signature(None)


def _header_test_block(index, public_key):
    block = Block()
    block.index = index
    block.version = 5
    block.time = 1798175427
    block.public_key = public_key
    block.prev_hash = "11" * 32
    block.target = int(
        "0000001a3e30ff8acd2900000000000000000000000000000000000000000000", 16
    )
    block.merkle_root = "22" * 32
    return block


def test_pq_block_header_commits_to_public_key_fixed_width():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes(range(32)))
    block = _header_test_block(CHAIN.KEL_MULTI_ROTATION_FORK, public_key.hex())
    header = block.generate_header()
    assert len(header.encode("utf-8")) == 282
    assert len(header.encode("utf-8")) <= 408
    assert header.index("{nonce}") == 147
    assert len(block.header_public_key()) == 66
    assert block.header_public_key() != public_key.hex()
    assert header == block.generate_header()


def test_pq_block_header_hashes_non_hex_public_key():
    block = _header_test_block(CHAIN.KEL_MULTI_ROTATION_FORK, "not-hex")
    assert len(block.header_public_key()) == 66
    assert block.header_public_key().startswith("00")


def test_prefork_block_header_keeps_public_key_inline():
    from coincurve import PrivateKey

    public_key = (
        PrivateKey.from_hex("08" * 32).public_key.format(compressed=True).hex()
    )
    block = _header_test_block(CHAIN.KEL_MULTI_ROTATION_FORK - 1, public_key)
    header = block.generate_header()
    assert len(header.encode("utf-8")) == 282
    assert public_key in header
    assert header.index("{nonce}") == 147
    assert block.header_public_key() == public_key
