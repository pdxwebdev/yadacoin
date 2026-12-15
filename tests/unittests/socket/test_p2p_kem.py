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
