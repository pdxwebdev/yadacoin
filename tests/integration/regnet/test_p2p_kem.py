import os
import time

import pytest

from tests.integration.regnet import harness

pytestmark = pytest.mark.skipif(
    os.environ.get("YADA_REGNET") != "1",
    reason="set YADA_REGNET=1 to run live regnet scenarios",
)

START = 624419
KEM_FORK = 624420
FORKS = {
    "KEL_MULTI_ROTATION_FORK": KEM_FORK,
    "KEL_ROTATION_PAIR_REMOVAL_FORK": 10**9,
    "TOKEN_OPERATIONS_FORK": KEM_FORK,
    "PQ_COMMITMENT_FORK": KEM_FORK,
    "PQ_SIGNATURE_FORK": KEM_FORK,
    "ML_KEM_FORK": KEM_FORK,
    "CREDENTIAL_CLAIMS_FORK": KEM_FORK,
}


def test_p2p_sessions_use_mlkem_after_fork(regnet):
    cluster = regnet(start_height=START, forks=FORKS, window=2000)
    cluster.start()
    cluster.mine(count=8, timeout=120)
    cluster.wait_converged(timeout=60)
    cluster.stop()
    cluster.start()
    deadline = time.time() + 45
    modes = {}
    while time.time() < deadline:
        modes = {}
        for index in (1, 2, 3, 4):
            log = (cluster.log_dir / f"node{index}.log").read_text(errors="ignore")
            modes[index] = "X25519+ML-KEM-768" in log and "auth=ML-DSA-65" in log
        if all(modes.values()):
            break
        time.sleep(1)
    assert all(modes.values()), f"not all peers negotiated ML-KEM: {modes}"
