"""Unit tests for yadacoin.core.pqcrypto (ML-DSA-65 hybrid signatures)."""

import base64
import os

import pytest

from yadacoin.core import pqcrypto

pytestmark = pytest.mark.skipif(
    not pqcrypto.mldsa_available(), reason="OpenSSL build lacks ML-DSA support"
)


def _secp_keypair():
    from coincurve import PrivateKey

    priv = PrivateKey()
    return priv.to_hex(), priv.public_key.format(compressed=True)


@pytest.fixture()
def node_keypair():
    priv, pub = pqcrypto.pq_keypair_from_material("test mnemonic seed phrase", "sf")
    return priv, pub


def test_hkdf_derivation_deterministic():
    a = pqcrypto.pq_seed_from_material("seed", "sf")
    b = pqcrypto.pq_seed_from_material("seed", "sf")
    c = pqcrypto.pq_seed_from_material("seed", "other")
    assert a == b and a != c and len(a) == 32


def test_keypair_from_seed_sizes(node_keypair):
    priv, pub = node_keypair
    assert len(pub) == pqcrypto.PQ_PUBLIC_KEY_SIZE


def test_hybrid_sign_verify_roundtrip(node_keypair):
    pq_priv, pq_pub = node_keypair
    secp_priv, secp_pub = _secp_keypair()
    msg = b"hello post-quantum world"
    sig = pqcrypto.hybrid_sign(msg, secp_priv, pq_priv, pq_pub)
    assert pqcrypto.is_hybrid_signature(sig)
    assert pqcrypto.verify_hybrid(sig, msg, secp_pub)
    assert not pqcrypto.verify_hybrid(sig, b"tampered", secp_pub)


def test_verify_hybrid_rejects_wrong_committed_key(node_keypair):
    pq_priv, pq_pub = node_keypair
    _, other_pub = pqcrypto.pq_keypair_from_seed(os.urandom(32))
    secp_priv, secp_pub = _secp_keypair()
    msg = b"commit me"
    sig = pqcrypto.hybrid_sign(msg, secp_priv, pq_priv, pq_pub)
    assert not pqcrypto.verify_hybrid(sig, msg, secp_pub, expected_pq_public=other_pub)
    assert pqcrypto.verify_hybrid(sig, msg, secp_pub, expected_pq_public=pq_pub)


def test_verify_hybrid_rejects_wrong_secp_key(node_keypair):
    pq_priv, pq_pub = node_keypair
    secp_priv, _ = _secp_keypair()
    _, other_secp_pub = _secp_keypair()
    msg = b"secp binding"
    sig = pqcrypto.hybrid_sign(msg, secp_priv, pq_priv, pq_pub)
    assert not pqcrypto.verify_hybrid(sig, msg, other_secp_pub)


def test_envelope_roundtrip_and_tamper(node_keypair):
    pq_priv, pq_pub = node_keypair
    secp_priv, secp_pub = _secp_keypair()
    sig_b64 = pqcrypto.hybrid_sign(b"msg", secp_priv, pq_priv, pq_pub)
    raw = base64.b64decode(sig_b64)
    parts = pqcrypto.decode_envelope(raw)
    assert parts is not None
    secp_sig, env_pub, pq_sig = parts
    assert env_pub == pq_pub
    # Flip one byte in the pq signature; verification must fail
    tampered = bytearray(raw)
    tampered[-1] ^= 0x01
    assert pqcrypto.decode_envelope(
        bytes(tampered)
    ) is None or not pqcrypto.verify_hybrid(
        base64.b64encode(bytes(tampered)).decode(), b"msg", secp_pub
    )


def test_decode_envelope_rejects_garbage():
    assert pqcrypto.decode_envelope(b"") is None
    assert pqcrypto.decode_envelope(b"YPQ1" + b"\x00" * 10) is None
    assert not pqcrypto.is_hybrid_signature("")
    assert not pqcrypto.is_hybrid_signature("!!!not-base64!!!")


def test_verify_any_legacy_and_hybrid(node_keypair):
    pq_priv, pq_pub = node_keypair
    secp_priv, secp_pub = _secp_keypair()
    msg = b"legacy compatibility"

    from coincurve import PrivateKey

    legacy_sig = base64.b64encode(PrivateKey.from_hex(secp_priv).sign(msg)).decode()
    assert pqcrypto.verify_any(legacy_sig, msg, secp_pub, policy="optional")
    assert not pqcrypto.verify_any(legacy_sig, msg, secp_pub, policy="required")

    hybrid = pqcrypto.hybrid_sign(msg, secp_priv, pq_priv, pq_pub)
    assert pqcrypto.verify_any(hybrid, msg, secp_pub, policy="required")
    assert not pqcrypto.verify_any(hybrid, b"other", secp_pub, policy="required")


def test_register_and_sign_with_node_key(node_keypair):
    pq_priv, pq_pub = node_keypair
    secp_priv, secp_pub = _secp_keypair()
    msg = b"node level"
    pqcrypto.register_node_pq_key(pq_priv, pq_pub)
    try:
        sig = pqcrypto.sign_with_node_key(msg, secp_priv)
        assert sig is not None and pqcrypto.is_hybrid_signature(sig)
        assert pqcrypto.verify_hybrid(sig, msg, secp_pub, expected_pq_public=pq_pub)
        assert pqcrypto.node_pq_public_key() == pq_pub
        assert pqcrypto.node_pq_public_key_hex() == pq_pub.hex()
    finally:
        pqcrypto.unregister_node_pq_key()
    assert pqcrypto.sign_with_node_key(msg, secp_priv) is None
    assert pqcrypto.node_pq_public_key() is None


class TestHybridTransactionIntegration:
    """End-to-end: hybrid-signed transaction passes Transaction.verify_signature."""

    def test_hybrid_txn_signature_verifies(self):
        from bitcoin.wallet import P2PKHBitcoinAddress

        from yadacoin.core.transaction import Transaction

        priv = "01" * 32  # valid secp256k1 private key scalar
        from coincurve import PrivateKey

        pub_hex = PrivateKey.from_hex(priv).public_key.format(compressed=True).hex()
        pq_priv, pq_pub = pqcrypto.pq_keypair_from_material("integration seed", "sf")

        txn = Transaction(public_key=pub_hex, inputs=[], outputs=[])
        txn.hash = "ab" * 32
        txn.transaction_signature = pqcrypto.hybrid_sign(
            txn.hash.encode("utf-8"), priv, pq_priv, pq_pub
        )
        address = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(pub_hex)))
        txn.verify_signature(address)  # must not raise

        txn.transaction_signature = pqcrypto.hybrid_sign(
            b"different message", priv, pq_priv, pq_pub
        )
        from yadacoin.core.transaction import InvalidTransactionSignatureException

        try:
            txn.verify_signature(address)
            assert False, "expected InvalidTransactionSignatureException"
        except InvalidTransactionSignatureException:
            pass


def test_identity_and_branch_announcements_commit_pq_key():
    from yadacoin.core.branchannouncement import BranchAnnouncement
    from yadacoin.core.identityannouncement import IdentityAnnouncement

    _, pq_pub = pqcrypto.pq_keypair_from_material("announce", "sf")
    pq_hex = pq_pub.hex()
    identity = IdentityAnnouncement(
        username="example.com",
        username_signature="c2ln",  # signature binding is checked separately
        pq_public_key=pq_hex,
    )
    assert IdentityAnnouncement.from_dict(identity.to_dict()).pq_public_key == pq_hex
    assert pq_hex in identity.to_string()

    branch = BranchAnnouncement(
        prerotated_key_hash="addr1",
        twice_prerotated_key_hash="addr2",
        type="peer",
        identity_announcement="txid",
        pq_public_key=pq_hex,
    )
    assert BranchAnnouncement.from_dict(branch.to_dict()).pq_public_key == pq_hex
    assert pq_hex in branch.to_string()

    with __import__("pytest").raises(ValueError):
        IdentityAnnouncement(
            username="example.com",
            username_signature="c2ln",
            pq_public_key="00" * 10,
        )


def test_branch_pq_keys_are_distinct_and_deterministic():
    master = pqcrypto.pq_seed_from_material("branch-master", "sf")
    a1 = pqcrypto.branch_pq_keypair_from_seed(master, "branch-a")
    a2 = pqcrypto.branch_pq_keypair_from_seed(master, "branch-a")
    b = pqcrypto.branch_pq_keypair_from_seed(master, "branch-b")
    assert a1[1] == a2[1]
    assert a1[1] != b[1]


def test_require_pq_rejects_legacy_signature():
    from coincurve import PrivateKey

    from yadacoin.core.transaction import (
        InvalidTransactionSignatureException,
        Transaction,
    )

    priv = "01" * 32
    pub_hex = PrivateKey.from_hex(priv).public_key.format(compressed=True).hex()
    txn = Transaction(public_key=pub_hex, inputs=[], outputs=[])
    txn.hash = "ab" * 32
    txn.transaction_signature = base64.b64encode(
        PrivateKey.from_hex(priv).sign(txn.hash.encode("utf-8"))
    ).decode("utf-8")
    try:
        txn.verify_signature("unused", require_pq=True)
        assert False, "legacy signature must be rejected when PQ is required"
    except InvalidTransactionSignatureException:
        pass


def test_kel_commitment_lookup_from_inception_batch():
    from bitcoin.wallet import P2PKHBitcoinAddress
    from coincurve import PrivateKey

    from yadacoin.core.identityannouncement import IdentityAnnouncement
    from yadacoin.core.transaction import Transaction

    parent_priv = "01" * 32
    child_priv = "02" * 32
    parent_pub = PrivateKey.from_hex(parent_priv).public_key.format(compressed=True)
    child_pub = PrivateKey.from_hex(child_priv).public_key.format(compressed=True)
    parent_pkh = str(P2PKHBitcoinAddress.from_pubkey(parent_pub))
    pq_priv, pq_pub = pqcrypto.pq_keypair_from_material("kel-commitment", "sf")
    pq_hex = pq_pub.hex()

    inception = Transaction(
        public_key=parent_pub.hex(),
        inputs=[],
        outputs=[],
        relationship=IdentityAnnouncement(
            username="example.com",
            username_signature="c2ln",
            pq_public_key=pq_hex,
        ),
    )
    inception.public_key_hash = parent_pkh
    inception.hash = "12" * 32
    child = Transaction(
        public_key=child_pub.hex(),
        inputs=[],
        outputs=[],
        inception_public_key_hash=parent_pkh,
    )
    child.hash = "34" * 32
    child.transaction_signature = pqcrypto.hybrid_sign(
        child.hash.encode("utf-8"), child_priv, pq_priv, pq_pub
    )
    import asyncio

    expected = asyncio.run(child.pq_committed_public_key(batch_txns=[inception]))
    assert expected == pq_pub
    child.verify_signature(
        "unused",
        hash_value=child.hash,
        require_pq=True,
        expected_pq_public=expected,
    )


def test_self_committed_kel_key_is_used():
    from coincurve import PrivateKey

    from yadacoin.core.transaction import Transaction

    priv = "03" * 32
    pub = PrivateKey.from_hex(priv).public_key.format(compressed=True).hex()
    _, pq_pub = pqcrypto.pq_keypair_from_seed(b"1" * 32)
    tx = Transaction(
        public_key=pub,
        inputs=[],
        outputs=[],
        prev_public_key_hash="parent",
        prerotated_key_hash="next",
        twice_prerotated_key_hash="next2",
        public_key_hash="self",
        inception_public_key_hash="inception",
        pq_public_key=pq_pub.hex(),
    )
    import asyncio

    assert asyncio.run(tx.pq_committed_public_key()) == pq_pub


def test_conflicting_kel_commitments_are_rejected():
    from coincurve import PrivateKey

    from yadacoin.core.transaction import (
        InvalidTransactionSignatureException,
        Transaction,
    )

    priv = "04" * 32
    pub = PrivateKey.from_hex(priv).public_key.format(compressed=True).hex()
    _, pq1 = pqcrypto.pq_keypair_from_seed(b"a" * 32)
    _, pq2 = pqcrypto.pq_keypair_from_seed(b"b" * 32)
    first = Transaction(
        public_key=pub,
        inputs=[],
        outputs=[],
        prev_public_key_hash="prev",
        prerotated_key_hash="n1",
        twice_prerotated_key_hash="n1b",
        public_key_hash="self1",
        inception_public_key_hash="same",
        pq_public_key=pq1.hex(),
    )
    second = Transaction(
        public_key=pub,
        inputs=[],
        outputs=[],
        prev_public_key_hash="prev",
        prerotated_key_hash="n2",
        twice_prerotated_key_hash="n2b",
        public_key_hash="self2",
        inception_public_key_hash="same",
        pq_public_key=pq2.hex(),
    )
    import asyncio

    with pytest.raises(InvalidTransactionSignatureException):
        asyncio.run(first.pq_committed_public_key(batch_txns=[first, second]))


def test_pq_commitment_changes_v7_hash():
    from coincurve import PrivateKey

    from yadacoin.core.transaction import Transaction

    priv = "05" * 32
    pub = PrivateKey.from_hex(priv).public_key.format(compressed=True).hex()
    _, pq_pub = pqcrypto.pq_keypair_from_seed(b"hash-test" + b"\x00" * 23)
    common = dict(public_key=pub, inputs=[], outputs=[], version=7)
    legacy = Transaction(**common)
    committed = Transaction(**common, pq_public_key=pq_pub.hex())
    import asyncio

    legacy_hash = asyncio.run(legacy.generate_hash())
    committed_hash = asyncio.run(committed.generate_hash())
    assert legacy_hash != committed_hash


def test_pq_signature_requirement_is_v8_only():
    from coincurve import PrivateKey

    from yadacoin.core.chain import CHAIN
    from yadacoin.core.transaction import Transaction

    priv = "06" * 32
    pub = PrivateKey.from_hex(priv).public_key.format(compressed=True).hex()
    kel = dict(
        public_key=pub,
        inputs=[],
        outputs=[],
        public_key_hash="a" * 40,
        prerotated_key_hash="b" * 40,
    )
    legacy = Transaction(version=7, **kel)
    fused = Transaction(version=CHAIN.MULTI_ROTATION_TXN_VERSION, **kel)
    assert legacy.requires_pq_signature() is False
    assert fused.requires_pq_signature() is True
    coinbase = Transaction(coinbase=True, public_key=pub, inputs=[], outputs=[])
    assert coinbase.requires_pq_signature() is True


def test_hybrid_signature_rejected_on_v7():
    import asyncio

    from coincurve import PrivateKey

    from yadacoin.core.transaction import (
        InvalidTransactionException,
        Transaction,
    )

    priv = "07" * 32
    pub = PrivateKey.from_hex(priv).public_key.format(compressed=True).hex()
    pq_priv, pq_pub = pqcrypto.pq_keypair_from_material("v7 reject", "sf")
    txn = Transaction(
        public_key=pub,
        inputs=[],
        outputs=[],
        version=7,
        public_key_hash="a" * 40,
        prerotated_key_hash="b" * 40,
    )
    txn.transaction_signature = pqcrypto.hybrid_sign(b"x", priv, pq_priv, pq_pub)
    with pytest.raises(InvalidTransactionException, match="version 8"):
        asyncio.run(txn.verify())


def test_unknown_transaction_versions_are_rejected():
    import asyncio

    from coincurve import PrivateKey

    from yadacoin.core.transaction import (
        InvalidTransactionException,
        Transaction,
    )

    priv = "08" * 32
    pub = PrivateKey.from_hex(priv).public_key.format(compressed=True).hex()
    txn = Transaction(public_key=pub, inputs=[], outputs=[], version=9)
    with pytest.raises(
        InvalidTransactionException, match="unsupported transaction version"
    ):
        asyncio.run(txn.verify())


def test_raw_mldsa_sign_verify():
    import base64

    seed = bytes(range(32))
    private_key, public_key = pqcrypto.pq_keypair_from_seed(seed)
    message = b"yadacoin pq-only v8 witness"

    signature = pqcrypto.mldsa_sign(message, private_key)
    assert len(base64.b64decode(signature)) == 3309
    assert pqcrypto.mldsa_verify(signature, message, public_key)
    assert not pqcrypto.mldsa_verify(signature, message + b"x", public_key)
    assert not pqcrypto.mldsa_verify(
        signature, message, pqcrypto.pq_keypair_from_seed(bytes(range(1, 33)))[1]
    )
    assert not pqcrypto.mldsa_verify("not-base64", message, public_key)
    assert pqcrypto.mldsa_public_key_bytes(private_key) == public_key


def test_node_key_lifecycle_and_seed_variants():
    pqcrypto.unregister_node_pq_key()
    assert pqcrypto.node_pq_keypair() is None
    assert pqcrypto.node_pq_public_key() is None
    assert pqcrypto.node_pq_public_key_hex() == ""
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([7]) * 32)
    pqcrypto.register_node_pq_key(private_key, public_key)
    assert pqcrypto.node_pq_keypair() == (private_key, public_key)
    assert pqcrypto.node_pq_public_key() == public_key
    assert pqcrypto.node_pq_public_key_hex() == public_key.hex()
    pqcrypto.unregister_node_pq_key()

    assert pqcrypto.pq_seed_from_material_bytes(b"seed", b"sf") == (
        pqcrypto.pq_seed_from_material("seed", "sf")
    )
    with pytest.raises(ValueError, match="branch PQ context"):
        pqcrypto.branch_pq_keypair_from_seed(bytes(32), "")
    assert pqcrypto.branch_pq_keypair_from_seed(bytes(32), b"ctx")[1]
    assert pqcrypto.branch_pq_keypair_from_seed(bytes(32), "ctx")[1]


def test_normalize_and_seed_length_errors():
    assert pqcrypto.normalize_pq_public_key(None) is None
    assert pqcrypto.normalize_pq_public_key("") is None
    assert pqcrypto.normalize_pq_public_key("zz") is None
    assert pqcrypto.normalize_pq_public_key(b"aa") is None
    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([8]) * 32)
    assert pqcrypto.normalize_pq_public_key(public_key) == public_key
    assert pqcrypto.normalize_pq_public_key(public_key.hex()) == public_key
    with pytest.raises(ValueError, match="exactly 32 bytes"):
        pqcrypto.pq_keypair_from_seed(b"short")


def test_envelope_validation_errors(node_keypair):
    _, public_key = node_keypair
    secp_priv, secp_pub = _secp_keypair()
    message = b"envelope"
    signature = base64.b64decode(
        pqcrypto.hybrid_sign(message, secp_priv, *node_keypair)
    )
    assert pqcrypto.decode_envelope(signature) is not None
    with pytest.raises(ValueError, match="invalid ML-DSA-65 public key length"):
        pqcrypto.encode_envelope(b"sig", b"short", b"x" * pqcrypto.PQ_SIGNATURE_SIZE)
    with pytest.raises(ValueError, match="invalid ML-DSA-65 signature length"):
        pqcrypto.encode_envelope(b"sig", public_key, b"short")
    with pytest.raises(ValueError, match="secp256k1 signature too large"):
        pqcrypto.encode_envelope(
            b"x" * 65536, public_key, b"x" * pqcrypto.PQ_SIGNATURE_SIZE
        )
    assert pqcrypto.decode_envelope(b"not-envelope") is None
    assert pqcrypto.decode_envelope(None) is None
    assert not pqcrypto.is_hybrid_signature(None)
    assert not pqcrypto.is_hybrid_signature("not-base64")
    assert not pqcrypto.verify_hybrid("not-base64", message, secp_pub)


def test_hybrid_verify_policy_paths(node_keypair):
    secp_priv, secp_pub = _secp_keypair()
    message = b"policy"
    pq_private, pq_public = node_keypair
    signature = pqcrypto.hybrid_sign(message, secp_priv, pq_private, pq_public)
    assert pqcrypto.verify_hybrid(
        signature, message, secp_pub, expected_pq_public=pq_public
    )
    _, other_public = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    assert not pqcrypto.verify_hybrid(
        signature, message, secp_pub, expected_pq_public=other_public
    )
    assert not pqcrypto.verify_any(signature, message, secp_pub, allow_hybrid=False)
    assert not pqcrypto.verify_any(
        base64.b64encode(b"legacy").decode(),
        message,
        secp_pub,
        policy="required",
    )
    assert pqcrypto.sign_with_node_key(message, secp_priv) is None
    pqcrypto.register_node_pq_key(pq_private, pq_public)
    try:
        assert pqcrypto.sign_with_node_key(message, secp_priv)
    finally:
        pqcrypto.unregister_node_pq_key()


def test_pq_seed_second_factor_string_and_platform_failures(monkeypatch):
    assert pqcrypto.pq_seed_from_material_bytes(b"seed", "sf") == (
        pqcrypto.pq_seed_from_material("seed", "sf")
    )
    from cryptography.hazmat.backends.openssl.backend import backend

    monkeypatch.setattr(
        backend,
        "mldsa_supported",
        lambda: (_ for _ in ()).throw(RuntimeError("unsupported")),
    )
    assert pqcrypto.mldsa_available() is False
    assert pqcrypto._secp_verify(b"bad", b"message", b"bad") is False
    assert not pqcrypto.verify_hybrid(
        base64.b64encode(b"not-envelope").decode(), b"message", b"pub"
    )


def test_sign_with_node_key_propagates_signing_failure():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([11]) * 32)
    pqcrypto.register_node_pq_key(private_key, public_key)
    try:
        with pytest.raises(Exception):
            pqcrypto.sign_with_node_key(b"message", "zz")
    finally:
        pqcrypto.unregister_node_pq_key()
