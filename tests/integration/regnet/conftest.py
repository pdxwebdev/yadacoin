from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.integration.regnet.harness import RegnetCluster

RUN_LOG_ROOT = Path(os.environ.get("YADA_INTEG_LOGS", "/tmp/kilo/integ"))


def pytest_configure(config):
    config.addinivalue_line("markers", "regnet: live regnet integration scenario")


pytestmark = pytest.mark.skipif(
    os.environ.get("YADA_REGNET") != "1",
    reason="set YADA_REGNET=1 to run live regnet integration scenarios",
)


@pytest.fixture
def regnet(request):
    """Yields a factory: regnet(start_height, drop_migration=False, forks=None) -> cluster.

    The cluster is prepared at ``start_height`` (nodes stopped), started, and
    stopped on teardown.
    """
    clusters = []

    def factory(
        start_height: int,
        drop_migration: bool = False,
        forks: dict | None = None,
        window: int | None = None,
    ) -> RegnetCluster:
        log_dir = RUN_LOG_ROOT / request.node.name
        cluster = RegnetCluster(log_dir)
        if forks is None:
            raw = os.environ.get("REGNET_LAB_FORKS", "").strip()
            forks = json.loads(raw) if raw else {}
        cluster.forks = dict(forks)
        cluster.prepare(start_height, drop_migration=drop_migration, window=window)
        clusters.append(cluster)
        return cluster

    yield factory
    for cluster in clusters:
        cluster.stop()
