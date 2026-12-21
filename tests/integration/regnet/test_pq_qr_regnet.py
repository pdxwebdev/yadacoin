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


def test_pq_v8_single_rotation_wallet_init_is_mined(regnet, monkeypatch):
    from yadacoin.core import pqcrypto
    from yadacoin.core.pqaddress import encode_pq_address
    from yadacoin.core.pqkeychain import pq_kel_key
    from yadacoin.core.pqv8 import build_pq_v8_transaction

    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=2, timeout=120)
    node = cluster.nodes[4]
    db = cluster.db(4)
    sf = (harness.REGNET_DIR / "second_factor4").read_text().strip()
    seed = b"wallet-init-seed".ljust(32, b"\x00")
    priv, pub = pqcrypto.pq_keypair_from_seed(seed)
    address = encode_pq_address(pub)
    _p1, _pub1, pre = pq_kel_key(seed, sf, 1)
    _p2, _pub2, twice = pq_kel_key(seed, sf, 2)

    init = asyncio.run(
        build_pq_v8_transaction(
            inputs=[],
            outputs=[{"to": pre, "value": 0}],
            private_key=priv,
            public_key=pub,
            txn_time=int(time.time()),
            public_key_hash=address,
            prerotated_key_hash=pre,
            twice_prerotated_key_hash=twice,
            prev_public_key_hash="",
        )
    )
    flat = init.to_dict()
    assert "rotations" not in flat
    assert flat["public_key_hash"] == address
    assert flat["prerotated_key_hash"] == pre
    assert flat["twice_prerotated_key_hash"] == twice
    assert flat["prev_public_key_hash"] == ""
    response = cluster.post_json(
        4, "/transaction?username_signature=probe", flat
    )
    assert not (
        isinstance(response, dict) and response.get("status") is False
    ), response
    cluster.mine(count=2, timeout=120)
    stored = None
    for block in db.blocks.find({"index": {"$gte": V8}}):
        for txn in block.get("transactions", []):
            if isinstance(txn, dict) and txn.get("id") == init.transaction_signature:
                stored = txn
                break
        if stored:
            break
    assert stored is not None, "single-rotation wallet init was not mined"
    assert stored.get("version") == 8
    assert "rotations" not in stored
    for field in (
        "public_key_hash",
        "prerotated_key_hash",
        "twice_prerotated_key_hash",
        "prev_public_key_hash",
    ):
        assert field in stored, (field, stored)
    assert stored["public_key_hash"] == address
    assert stored["prev_public_key_hash"] == ""
