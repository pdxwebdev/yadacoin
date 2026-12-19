import asyncio
import hashlib
import os
import time
from types import SimpleNamespace

import pytest

from tests.integration.regnet import harness

pytestmark = pytest.mark.skipif(
    os.environ.get("YADA_REGNET") != "1",
    reason="set YADA_REGNET=1 to run live regnet scenarios",
)

START = 624428
V8 = 624430
FORKS = {
    "KEL_MULTI_ROTATION_FORK": V8,
    "KEL_ROTATION_PAIR_REMOVAL_FORK": 10**9,
    "TOKEN_OPERATIONS_FORK": V8,
    "PQ_COMMITMENT_FORK": V8,
    "PQ_SIGNATURE_FORK": V8,
    "ML_KEM_FORK": V8,
    "CREDENTIAL_CLAIMS_FORK": V8,
}


def _pq_token_txn(seed_byte, name="Endpoint Token"):
    from yadacoin.core import pqcrypto
    from yadacoin.core.config import Config
    from yadacoin.core.tokenoperation import TokenOperation
    from yadacoin.core.transaction import Transaction

    Config.generate()
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([seed_byte]) * 32)
    operation = TokenOperation(
        "create", name=name, symbol="EPT", decimals=0, max_supply="10"
    )
    txn = Transaction(
        txn_time=int(time.time()),
        version=8,
        public_key=public_key.hex(),
        pq_public_key=public_key.hex(),
        relationship=operation,
        inputs=[],
        outputs=[],
    )
    txn.relationship_hash = hashlib.sha256(operation.to_string().encode()).hexdigest()
    txn.hash = asyncio.run(txn.generate_hash())
    txn.transaction_signature = pqcrypto.mldsa_sign(
        txn.hash.encode("utf-8"), private_key
    )
    return txn


def _pq_rotation_txn(seed="endpoint-rotation", second_factor="sf"):
    from yadacoin.core import pqcrypto
    from yadacoin.core.config import Config
    from yadacoin.core.pqkeychain import pq_kel_key
    from yadacoin.core.pqv8 import build_pq_multi_rotation_txn

    Config.generate()
    keys = [pq_kel_key(seed, second_factor, i) for i in range(4)]
    tip = SimpleNamespace(
        public_key_hash=keys[0][2],
        counter=0,
        inception_public_key_hash=keys[0][2],
    )
    txn = asyncio.run(
        build_pq_multi_rotation_txn(
            tip=tip,
            seed_material=seed,
            second_factor=second_factor,
            outputs=[{"to": keys[1][2], "value": 0}],
            rotations=2,
            start_index=0,
        )
    )
    txn.prev_public_key_hash = ""
    if txn.rotations:
        txn.rotations[0].prev_public_key_hash = ""
    txn.inception_public_key_hash = keys[0][2]
    txn.hash = asyncio.run(txn.generate_hash())
    txn.transaction_signature = pqcrypto.mldsa_sign(
        txn.hash.encode("utf-8"), keys[0][0]
    )
    txn.rotations[1].signature = pqcrypto.mldsa_sign(
        txn.hash.encode("utf-8"), keys[1][0]
    )
    return txn


def test_transaction_endpoint_rejects_pq_before_activation(regnet, monkeypatch):
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    txn = _pq_token_txn(101, "Before Activation")
    response = cluster.post_json(
        4, "/transaction?username_signature=probe", txn.to_dict()
    )
    assert response["status"] is False
    assert "not activated" in response["message"]


def test_transaction_endpoint_accepts_pq_after_activation(regnet, monkeypatch):
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=3, timeout=120)
    txn = _pq_token_txn(102, "Endpoint Accepted")
    response = cluster.post_json(
        4, "/transaction?username_signature=probe", txn.to_dict()
    )
    assert isinstance(response, list) or response.get("hash")
    assert cluster.db(4)["miner_transactions"].count_documents({"hash": txn.hash}) == 1

    cluster.mine(count=2, timeout=120)
    cluster.wait_converged(timeout=60)
    block = cluster.db(4)["blocks"].find_one(
        {"transactions.hash": txn.hash}, {"index": 1}
    )
    assert block is not None
    assert cluster.db(4)["token_state"].count_documents({}) >= 1


def test_transaction_endpoint_duplicate_pq_payload(regnet, monkeypatch):
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=3, timeout=120)
    txn = _pq_token_txn(103, "Endpoint Duplicate")
    first = cluster.post_json(4, "/transaction?username_signature=probe", txn.to_dict())
    assert isinstance(first, list) or first.get("hash")
    second = cluster.post_json(
        4, "/transaction?username_signature=probe", txn.to_dict()
    )
    assert (
        isinstance(second, list) or second.get("hash") or second.get("status") is False
    )


def test_transaction_endpoint_accepts_pq_multi_rotation(regnet, monkeypatch):
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=3, timeout=120)
    txn = _pq_rotation_txn()
    response = cluster.post_json(
        4, "/transaction?username_signature=probe", txn.to_dict()
    )
    assert isinstance(response, list) or response.get("hash")
    assert cluster.db(4)["miner_transactions"].count_documents({"hash": txn.hash}) == 1
