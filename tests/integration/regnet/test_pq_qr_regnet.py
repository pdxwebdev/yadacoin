import asyncio
import json
import os
import time

import pytest

from tests.integration.regnet import browser_config
from tests.integration.regnet import harness

pytestmark = pytest.mark.skipif(
    os.environ.get("YADA_REGNET") != "1",
    reason="set YADA_REGNET=1 to run live regnet scenarios",
)

START = browser_config.START
V8 = browser_config.V8
FORKS = browser_config.FORKS


def test_pq_v8_spend_from_coinbase_funding(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    from yadacoin.core import pqcrypto
    from yadacoin.core.pqaddress import encode_pq_address
    from yadacoin.core.pqv8 import build_pq_v8_transaction, verify_pq_v8_transaction

    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=2, timeout=120)
    node = cluster.nodes[4]
    db = cluster.db(4)
    cfg = json.loads(node.path.read_text())
    sf = (harness.REGNET_DIR / "second_factor4").read_text().strip()
    master_seed = pqcrypto.pq_seed_from_material(cfg["seed"], sf)
    master_priv, master_pub = pqcrypto.pq_keypair_from_seed(master_seed)
    master_addr = encode_pq_address(master_pub)

    coin = None
    for block in db.blocks.find(sort=[("index", -1)]).limit(4):
        for txn in block.get("transactions", []):
            if isinstance(txn, dict) and any(
                out.get("to") == master_addr for out in txn.get("outputs", [])
            ):
                coin = txn
                break
        if coin:
            break
    assert coin is not None, "node coinbase output not found"

    test_priv, test_pub = pqcrypto.pq_keypair_from_seed(b"q" * 32)
    test_addr = encode_pq_address(test_pub)

    async def _sign(priv, pub, parent_id, outputs):
        txn = await build_pq_v8_transaction(
            inputs=[{"id": parent_id}],
            outputs=outputs,
            private_key=priv,
            public_key=pub,
            txn_time=int(time.time()),
        )
        await verify_pq_v8_transaction(txn)
        return txn

    fund = asyncio.run(
        _sign(
            master_priv,
            master_pub,
            coin["id"],
            [{"to": test_addr, "value": 12.5}],
        )
    )
    response = cluster.post_json(
        4, "/transaction?username_signature=probe", fund.to_dict()
    )
    assert not (
        isinstance(response, dict) and response.get("status") is False
    ), response
    cluster.mine(count=2, timeout=120)
    assert any(
        isinstance(t, dict)
        and fund.transaction_signature in {t.get("id"), t.get("transaction_signature")}
        for b in db.blocks.find({"index": {"$gte": V8}})
        for t in b.get("transactions", [])
    ), "funding v8 transaction was not mined"

    recipient_priv, recipient_pub = pqcrypto.pq_keypair_from_seed(b"r" * 32)
    recipient_addr = encode_pq_address(recipient_pub)
    spend = asyncio.run(
        _sign(
            test_priv,
            test_pub,
            fund.transaction_signature,
            [{"to": recipient_addr, "value": 12.5}],
        )
    )
    response = cluster.post_json(
        4, "/transaction?username_signature=probe", spend.to_dict()
    )
    assert not (
        isinstance(response, dict) and response.get("status") is False
    ), response
    cluster.mine(count=2, timeout=120)
    assert any(
        isinstance(t, dict)
        and spend.transaction_signature in {t.get("id"), t.get("transaction_signature")}
        for b in db.blocks.find({"index": {"$gte": V8}})
        for t in b.get("transactions", [])
    ), "PQ v8 spend was not mined"
