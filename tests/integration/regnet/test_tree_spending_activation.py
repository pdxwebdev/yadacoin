import os

import pytest

from tests.integration.regnet import harness

pytestmark = pytest.mark.skipif(
    os.environ.get("YADA_REGNET") != "1",
    reason="set YADA_REGNET=1 to run live regnet scenarios",
)

START = 626990
FORK = 627000
FORKS = {
    "KEL_TREE_SPENDING_FORK": FORK,
    "KEL_MULTI_ROTATION_FORK": FORK,
    "KEL_ROTATION_PAIR_REMOVAL_FORK": 10**9,
    "TOKEN_OPERATIONS_FORK": FORK,
    "PQ_COMMITMENT_FORK": FORK,
    "PQ_SIGNATURE_FORK": FORK,
    "ML_KEM_FORK": FORK,
    "CREDENTIAL_CLAIMS_FORK": FORK,
}


def test_tree_spending_fork_four_node_soak(regnet):
    """Mine a real four-node cluster across the identity-tree activation."""
    cluster = regnet(start_height=START, forks=FORKS, window=2000)
    cluster.start()
    cluster.mine(count=12, timeout=180)
    height, tip = cluster.wait_converged(timeout=60)
    assert height == START - 1 + 12
    assert height > FORK
    for index in harness.NODE_INDICES:
        block = cluster.db(index)["blocks"].find_one(
            {"index": height}, projection={"hash": 1}
        )
        assert block is not None and block["hash"] == tip
