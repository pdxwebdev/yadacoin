import os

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
    cluster.mine(count=30, timeout=120)
    height, _ = cluster.wait_converged(timeout=60)
    assert height == START - 1 + 30
    assert height >= V8 + 1

    blocks = cluster.db(4)["blocks"]
    tip = blocks.find_one({"index": height})
    assert len(tip["public_key"]) // 2 == 1952
    assert tip["transactions"][0]["version"] == 8
    assert len(tip["transactions"][0]["pq_public_key"]) // 2 == 1952
    assert tip["transactions"][0]["outputs"][0]["to"].startswith("yada1")
