import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from coincurve import PrivateKey, verify_signature

from yadacoin.core import pqcrypto
from yadacoin.core.chain import CHAIN
from yadacoin.core.keyrotation import NodeKeyRotationManager

_PRIV = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
_PUB = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"


def _manager(commitments=None, signatures=None, latest=0):
    manager = object.__new__(NodeKeyRotationManager)
    manager.config = SimpleNamespace(
        pq_commitments_active=commitments,
        pq_signatures_active=signatures,
        LatestBlock=SimpleNamespace(block=SimpleNamespace(index=latest)),
        app_log=MagicMock(),
    )
    manager._pq_private_key = None
    manager.pq_public_key = ""
    manager._pq_seed = None
    manager._branch_pq_keys = {}
    manager._second_factor = "sf"
    return manager


def test_pq_activation_overrides_and_env(monkeypatch):
    manager = _manager(commitments=True, signatures=False)
    assert manager._pq_commitments_active() is True
    assert manager._pq_signatures_active() is False

    manager = _manager(latest=CHAIN.PQ_COMMITMENT_FORK)
    assert manager._pq_commitments_active() is True
    manager.config.LatestBlock = SimpleNamespace(block=SimpleNamespace(index="bad"))
    assert manager._pq_commitments_active() is False
    assert manager._pq_signatures_active() is False

    monkeypatch.setenv("YADACOIN_PQ_COMMITMENTS", "1")
    assert manager._pq_commitments_active() is True
    monkeypatch.setenv("YADACOIN_PQ_SIGNATURES", "1")
    assert manager._pq_signatures_active() is True
    assert manager._pq_protocol_active() is True


def test_pq_migration_key_and_pair(monkeypatch):
    monkeypatch.delenv("YADACOIN_PQ_ENROLL", raising=False)
    manager = _manager(commitments=True)
    assert manager._pq_migration_key() == ""
    assert manager._pq_migration_keypair() is False

    monkeypatch.setenv("YADACOIN_PQ_ENROLL", "1")
    manager = _manager(commitments=False)
    monkeypatch.setattr(NodeKeyRotationManager, "_TEST_MODE", True, raising=False)
    with pytest.raises(RuntimeError, match="before PQ_COMMITMENT_FORK"):
        manager._pq_migration_key()

    manager = _manager(commitments=True)
    with pytest.raises(RuntimeError, match="no ML-DSA key"):
        manager._pq_migration_key()

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([41]) * 32)
    manager._pq_private_key = private_key
    manager.pq_public_key = public_key.hex()
    assert manager._pq_migration_key() == public_key.hex()
    assert manager._pq_migration_keypair() == (private_key, public_key)
    assert manager.node_pq_keypair() == (private_key, public_key)


def test_main_and_branch_pq_keypairs(monkeypatch):
    manager = _manager(commitments=False)
    assert manager._main_pq_keypair_for_signing() is False
    assert manager._branch_pq_keypair_for_signing("peer") is False

    manager = _manager(commitments=True)
    assert manager._main_pq_keypair_for_signing() is False

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([42]) * 32)
    pqcrypto.register_node_pq_key(private_key, public_key)
    try:
        assert manager._main_pq_keypair_for_signing() == (private_key, public_key)
    finally:
        pqcrypto.unregister_node_pq_key()

    assert manager._branch_pq_keypair("") is None
    assert manager._branch_pq_keypair("peer") is None
    manager._pq_seed = bytes([43]) * 32
    pair = manager._branch_pq_keypair("peer")
    assert pair and manager._branch_pq_public_key(pair) == pair[1].hex()
    assert manager._branch_pq_keypair("peer") is pair
    assert manager._branch_pq_keypair_for_signing("peer") == pair
    assert manager._branch_pq_public_key(None) == ""


def test_sign_secp_and_hybrid_paths():
    signature = NodeKeyRotationManager._sign(_PRIV, "message", pq_keypair=False)
    assert verify_signature(
        base64.b64decode(signature), b"message", bytes.fromhex(_PUB)
    )

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([44]) * 32)
    hybrid = NodeKeyRotationManager._sign(
        _PRIV, "message", pq_keypair=(private_key, public_key)
    )
    assert pqcrypto.verify_hybrid(
        hybrid, b"message", bytes.fromhex(_PUB), expected_pq_public=public_key
    )


def test_node_pq_keypair_none_and_signing_failure():
    manager = _manager()
    assert manager.node_pq_keypair() is None

    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([81]) * 32)
    from types import SimpleNamespace

    with patch(
        "yadacoin.core.pqcrypto.hybrid_sign", side_effect=RuntimeError("sign fail")
    ), patch(
        "yadacoin.core.keyrotation.Config",
        return_value=SimpleNamespace(app_log=MagicMock()),
    ):
        with pytest.raises(RuntimeError, match="sign fail"):
            NodeKeyRotationManager._sign(
                _PRIV, "message", pq_keypair=(private_key, public_key)
            )
