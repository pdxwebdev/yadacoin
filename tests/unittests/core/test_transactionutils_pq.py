from types import SimpleNamespace

import pytest

from yadacoin.core.transactionutils import _pq_migration_material


def test_pq_migration_material_disabled(monkeypatch):
    monkeypatch.delenv("YADACOIN_PQ_ENROLL", raising=False)
    assert _pq_migration_material(SimpleNamespace(kel_manager=None)) == ("", False)


def test_pq_migration_material_requires_key(monkeypatch):
    monkeypatch.setenv("YADACOIN_PQ_ENROLL", "yes")
    with pytest.raises(RuntimeError, match="no ML-DSA key"):
        _pq_migration_material(SimpleNamespace(kel_manager=None))
    manager = SimpleNamespace(_pq_private_key=None, ml_dsa_public_key="aa" * 1952)
    with pytest.raises(RuntimeError, match="no ML-DSA key"):
        _pq_migration_material(SimpleNamespace(kel_manager=manager))


def test_pq_migration_material_returns_pair(monkeypatch):
    monkeypatch.setenv("YADACOIN_PQ_ENROLL", "true")
    manager = SimpleNamespace(_pq_private_key=b"private", ml_dsa_public_key="aa" * 1952)
    public_hex, pair = _pq_migration_material(SimpleNamespace(kel_manager=manager))
    assert public_hex == "aa" * 1952
    assert pair == (b"private", bytes.fromhex("aa" * 1952))
