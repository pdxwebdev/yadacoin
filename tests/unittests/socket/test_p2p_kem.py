import base64

import pytest

from yadacoin.tcpsocket.base import SessionCipher
from yadacoin.tcpsocket.node import NodeRPC


pytestmark = pytest.mark.skipif(
    not SessionCipher.kem_available(), reason="cryptography lacks ML-KEM"
)


def test_ml_kem_roundtrip_and_hybrid_derivation():
    kem_priv, kem_pub = SessionCipher.generate_kem_keypair()
    ct, shared = SessionCipher.encapsulate(kem_pub)
    assert len(base64.b64decode(kem_pub)) == 1184
    assert len(base64.b64decode(ct)) == 1088
    assert len(shared) == 32
    assert SessionCipher.decapsulate(kem_priv, ct) == shared

    alice_priv, alice_pub = SessionCipher.generate_keypair()
    bob_priv, bob_pub = SessionCipher.generate_keypair()
    alice = SessionCipher.derive(alice_priv, bob_pub, "token", kem_shared=shared)
    bob = SessionCipher.derive(bob_priv, alice_pub, "token", kem_shared=shared)
    assert alice.encrypt(b"hello") == bob.encrypt(b"hello")

    legacy_a = SessionCipher.derive(alice_priv, bob_pub, "token")
    legacy_b = SessionCipher.derive(bob_priv, alice_pub, "token")
    assert legacy_a.encrypt(b"hello") == legacy_b.encrypt(b"hello")
    assert legacy_a.encrypt(b"hello") != alice.encrypt(b"hello")


def test_auth_transcript_binds_kem_material():
    legacy = NodeRPC._auth_transcript("c", "s", "ctip", "stip", "challenge")
    hybrid = NodeRPC._auth_transcript(
        "c",
        "s",
        "ctip",
        "stip",
        "challenge",
        client_kem_pub="kem-pub",
        server_kem_ct="kem-ct",
    )
    assert legacy != hybrid
    assert "kem-pub" in hybrid and "kem-ct" in hybrid
    assert (
        NodeRPC._auth_transcript(
            "c", "s", "ctip", "stip", "challenge", client_kem_pub="kem-pub"
        )
        == legacy
    )
    changed = NodeRPC._auth_transcript(
        "c",
        "s",
        "ctip",
        "stip",
        "challenge",
        client_kem_pub="other",
        server_kem_ct="kem-ct",
    )
    assert changed != hybrid


def test_legacy_session_is_dropped_when_kem_becomes_mandatory():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from yadacoin.core.chain import CHAIN

    rpc = object.__new__(NodeRPC)
    rpc.remove_peer = AsyncMock()
    legacy = SimpleNamespace(session_cipher=SimpleNamespace(hybrid=False))
    hybrid = SimpleNamespace(session_cipher=SimpleNamespace(hybrid=True))
    rpc.inbound_streams = {"legacy": legacy, "hybrid": hybrid}
    rpc.outbound_streams = {"legacy": legacy}

    asyncio.run(rpc.enforce_p2p_kem(CHAIN.ML_KEM_FORK))
    assert rpc.remove_peer.await_count == 1
    assert rpc.remove_peer.await_args.args[0] is legacy

    rpc.remove_peer.reset_mock()
    asyncio.run(rpc.enforce_p2p_kem(CHAIN.ML_KEM_FORK - 1))
    rpc.remove_peer.assert_not_awaited()


def test_hybrid_auth_session_is_dropped_when_pq_auth_is_mandatory():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from yadacoin.core.chain import CHAIN

    rpc = object.__new__(NodeRPC)
    rpc.remove_peer = AsyncMock()
    legacy = SimpleNamespace(auth_pq_only=False)
    pq = SimpleNamespace(auth_pq_only=True)
    rpc.inbound_streams = {"legacy": legacy, "pq": pq}
    rpc.outbound_streams = {}

    asyncio.run(rpc.enforce_p2p_pq_auth(CHAIN.PQ_SIGNATURE_FORK))
    assert rpc.remove_peer.await_count == 1
    assert rpc.remove_peer.await_args.args[0] is legacy

    rpc.remove_peer.reset_mock()
    asyncio.run(rpc.enforce_p2p_pq_auth(CHAIN.PQ_SIGNATURE_FORK - 1))
    rpc.remove_peer.assert_not_awaited()


def test_ml_dsa_only_handshake_signature_helpers():
    from types import SimpleNamespace

    from yadacoin.core import pqcrypto
    from yadacoin.core.chain import CHAIN

    rpc = object.__new__(NodeRPC)
    rpc.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.PQ_SIGNATURE_FORK)
        )
    )
    assert rpc._pq_only_auth_active()
    rpc.config.LatestBlock.block.index = CHAIN.PQ_SIGNATURE_FORK - 1
    assert not rpc._pq_only_auth_active()

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([77]) * 32)
    pair = (private_key, public_key)
    transcript = "client|server|tips|challenge|kem|mldsa65"
    signature = rpc._sign_auth("", transcript, pair, True)
    assert pqcrypto.mldsa_verify(signature, transcript.encode("utf-8"), public_key)
    assert rpc._verify_auth(signature, transcript, b"", public_key, True)
    _, other = pqcrypto.pq_keypair_from_seed(bytes([78]) * 32)
    assert not rpc._verify_auth(signature, transcript, b"", other, True)
    assert not rpc._verify_auth(signature, transcript + "x", b"", public_key, True)


def test_client_kem_offer_is_gated_to_fork():
    from types import SimpleNamespace

    from yadacoin.core.chain import CHAIN
    from yadacoin.tcpsocket.node import NodeSocketClient

    rpc = object.__new__(NodeSocketClient)
    rpc.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(block=SimpleNamespace(index=CHAIN.ML_KEM_FORK - 1))
    )
    assert rpc._kem_offer_active() is False
    rpc.config.LatestBlock.block.index = CHAIN.ML_KEM_FORK
    assert rpc._kem_offer_active() is True
