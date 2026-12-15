import os
import time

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


def test_v8_single_node_production(regnet, monkeypatch):
    """Mine across a future v8 activation height on one real node."""
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)

    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=5, timeout=120)
    height, _ = cluster.wait_converged(timeout=30)
    assert height == START - 1 + 5

    blocks = cluster.db(4)["blocks"]
    assert blocks.find_one({"index": V8 - 1})["transactions"][0]["version"] == 7
    for index in (V8, V8 + 1):
        block = blocks.find_one({"index": index})
        assert len(block["public_key"]) // 2 == 1952
        assert block["transactions"][0]["version"] == 8
        assert len(block["transactions"][0]["pq_public_key"]) // 2 == 1952
        assert block["transactions"][0]["outputs"][0]["to"].startswith("yada1")


def test_v8_four_node_soak(regnet):
    """Mine across activation with all four nodes and assert TCP convergence."""
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=9, timeout=120)

    import asyncio
    import hashlib

    from yadacoin.core import pqcrypto
    from yadacoin.core.config import Config
    from yadacoin.core.tokenoperation import TokenOperation
    from yadacoin.core.transaction import Transaction

    Config.generate()
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([91]) * 32)
    operation = TokenOperation(
        "create", name="Soak Token", symbol="SOAK", decimals=0, max_supply="1000"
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
    cluster.db(4)["miner_transactions"].insert_one(txn.to_dict())

    cluster.mine(count=21, timeout=120)
    height, _ = cluster.wait_converged(timeout=60)
    assert height == START - 1 + 30
    assert height >= V8 + 1

    blocks = cluster.db(4)["blocks"]
    tip = blocks.find_one({"index": height})
    assert len(tip["public_key"]) // 2 == 1952
    assert tip["transactions"][0]["version"] == 8
    assert len(tip["transactions"][0]["pq_public_key"]) // 2 == 1952
    assert tip["transactions"][0]["outputs"][0]["to"].startswith("yada1")
    for node_index in (1, 2, 3, 4):
        assert cluster.db(node_index)["token_state"].count_documents({}) >= 1
