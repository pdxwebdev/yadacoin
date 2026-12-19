import os

import pytest

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("YADA_REGNET") != "1",
        reason="set YADA_REGNET=1 to run live regnet scenarios",
    ),
    pytest.mark.skipif(
        os.environ.get("YADA_REGNET_FULL") != "1",
        reason="full-cluster KEL bootstrap pending; set YADA_REGNET_FULL=1 to attempt",
    ),
]

START = 604990


def test_crossing_branch_announcement_fork_converges(regnet):
    fork = START + 10
    cluster = regnet(
        start_height=START,
        forks={"KEL_BRANCH_ANNOUNCEMENT_FORK": fork},
        window=5000,
    )
    cluster.start()
    cluster.mine(count=20)
    height, _ = cluster.wait_converged()
    assert height == START - 1 + 20
    assert height > fork


def test_migration_fork_marker_present_no_truncation_on_restart(regnet):
    start = START
    fork = start + 5
    cluster = regnet(
        start_height=start,
        forks={"KEL_PROTOCOL_REVERIFY_FORK": fork},
        window=5000,
    )
    cluster.start()
    cluster.mine(count=20)
    before = cluster.wait_converged()
    assert before[0] == start - 1 + 20
    cluster.stop()
    cluster.start()
    after = cluster.wait_converged()
    assert after == before
    for i in (1, 2, 3, 4):
        marker = cluster.db(i)["migrations"].find_one(
            {"_id": f"fork_reverify_{fork}", "complete": True}
        )
        assert marker is not None


@pytest.mark.xfail(
    strict=True,
    reason="known hazard: fork_reverify_605075 re-runs when its marker is absent and "
    "truncates blocks from the configured reverify height on every restart",
)
def test_migration_marker_absent_truncates_on_restart(regnet):
    start = START
    start_fork = start + 5
    cluster = regnet(
        start_height=start,
        forks={"KEL_PROTOCOL_REVERIFY_FORK": start_fork},
        window=5000,
    )
    cluster.start()
    cluster.mine(count=20)
    cluster.wait_converged()
    cluster.stop()
    for i in (1, 2, 3, 4):
        cluster.db(i)["migrations"].delete_many({"_id": f"fork_reverify_{start_fork}"})
    cluster.start()
    height, _ = cluster.tips()[4]
    assert height == start - 1 + 20
