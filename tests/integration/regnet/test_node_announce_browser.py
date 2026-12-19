import json
import os
import time
from urllib.parse import urlparse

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


def _fund_p0_from_coinbase(cluster, node):
    import asyncio
    import time

    from yadacoin.core import pqcrypto
    from yadacoin.core.dualrotation import KELRotationElement
    from yadacoin.core.pqaddress import encode_pq_address
    from yadacoin.core.pqkeychain import pq_kel_key
    from yadacoin.core.pqv8 import build_pq_multi_rotation_txn
    from yadacoin.core.transaction import Input, Output, Transaction

    cfg = json.loads(node.path.read_text())
    second_factor = (harness.REGNET_DIR / "second_factor4").read_text().strip()
    seed = pqcrypto.pq_seed_from_material(cfg["seed"], second_factor)
    master_priv, master_pub = pqcrypto.pq_keypair_from_seed(seed)
    master_addr = encode_pq_address(master_pub)
    faucet_seed = pqcrypto.pq_seed_from_material(cfg["seed"] + ":faucet", second_factor)
    p1, p2, p3 = [pq_kel_key(faucet_seed, second_factor, i) for i in (1, 2, 3)]
    target = pq_kel_key(seed, second_factor, 3)[2]
    db = cluster.db(4)

    def _mined(txid):
        for block in db.blocks.find({"index": {"$gte": V8}}):
            for txn in block.get("transactions", []):
                if isinstance(txn, dict) and txid in {
                    txn.get("id"),
                    txn.get("transaction_signature"),
                }:
                    return True
        return False

    coin = None
    for block in db.blocks.find(sort=[("index", -1)]).limit(3):
        for txn in block.get("transactions", []):
            if not isinstance(txn, dict):
                continue
            if any(o.get("to") == master_addr for o in txn.get("outputs", [])):
                coin = txn
                break
        if coin:
            break
    assert coin is not None, "no coinbase output"

    rotations = [
        KELRotationElement(
            master_addr, p1[2], p2[2], prev_public_key_hash=""
        ),
        KELRotationElement(
            p1[2],
            p2[2],
            p3[2],
            p1[1].hex(),
            prev_public_key_hash=master_addr,
        ),
    ]
    inception = Transaction(
        txn_time=int(time.time()),
        version=8,
        public_key=master_pub.hex(),
        pq_public_key=master_pub.hex(),
        public_key_hash=master_addr,
        prerotated_key_hash=p1[2],
        twice_prerotated_key_hash=p2[2],
        prev_public_key_hash="",
        inception_public_key_hash=master_addr,
        inputs=[Input(signature=coin["id"])],
        outputs=[Output(p1[2], 12.5)],
        fee=0.0,
        relationship="",
        relationship_hash="",
        rotations=rotations,
    )
    inception.hash = asyncio.run(inception.generate_hash())
    inception.transaction_signature = pqcrypto.mldsa_sign(
        inception.hash.encode("utf-8"), master_priv
    )
    rotations[1].signature = pqcrypto.mldsa_sign(inception.hash.encode("utf-8"), p1[0])
    response = cluster.post_json(
        4, "/transaction?username_signature=probe", inception.to_dict()
    )
    assert not (
        isinstance(response, dict) and response.get("status") is False
    ), response
    cluster.mine(count=2, timeout=120)
    assert _mined(inception.transaction_signature), "funding inception not mined"

    confirming_tip = Transaction.from_dict(
        inception.to_dict()
    ).expand_multi_rotation_events()[-1]
    spend = asyncio.run(
        build_pq_multi_rotation_txn(
            tip=confirming_tip,
            seed_material=faucet_seed,
            second_factor=second_factor,
            outputs=[{"to": target, "value": 12.5}],
            inputs=[Input(signature=inception.transaction_signature)],
            rotations=2,
            start_index=2,
        )
    )
    response = cluster.post_json(
        4, "/transaction?username_signature=probe", spend.to_dict()
    )
    assert not (
        isinstance(response, dict) and response.get("status") is False
    ), response
    cluster.mine(count=2, timeout=120)
    assert _mined(spend.transaction_signature), "p0 funding spend not mined"


def test_node_announcement_v8_from_ui(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    from coincurve import PrivateKey

    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    monkeypatch.setenv(
        "YADA_REGNET_CONFIG_OVERRIDES",
        json.dumps({"DYNAMIC_NODES_COLLATERAL_AMOUNT": 12.5}),
    )
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=2, timeout=120)
    node = cluster.nodes[4]
    _fund_p0_from_coinbase(cluster, node)
    config = json.loads(node.path.read_text())
    parsed = urlparse(node.url)
    collateral_key = PrivateKey(os.urandom(32))
    from bitcoin.wallet import P2PKHBitcoinAddress

    collateral_address = str(
        P2PKHBitcoinAddress.from_pubkey(
            collateral_key.public_key.format(compressed=True)
        )
    )

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{node.url}/node-announce")
        page.fill("#node_wif", config["private_key"])
        page.click("#unlockBtn")
        page.wait_for_selector("#authOkBanner", state="visible", timeout=30000)
        page.fill("#host", parsed.hostname or "127.0.0.1")
        page.fill("#port", str(parsed.port or 9031))
        page.fill("#http_host", parsed.hostname or "127.0.0.1")
        page.fill("#http_port", str(parsed.port or 9031))
        page.fill("#collateral_address", collateral_address)
        with page.expect_response(
            lambda response: response.url.endswith("/node-announce")
            and response.request.method == "POST",
            timeout=60000,
        ) as response_info:
            page.click(".btn-submit")
        body = response_info.value.json()
        assert body.get("status") == "success", body
        txid = body.get("transaction_signature")
        assert txid

        deadline = time.time() + 60
        while time.time() < deadline:
            doc = cluster.db(4)["miner_transactions"].find_one(
                {"id": txid},
                projection={"version": 1, "public_key_hash": 1, "rotations": 1},
            )
            if doc:
                break
            time.sleep(1)
        else:
            raise AssertionError("announcement not found in mempool")
        assert doc["version"] == 8, doc
        from yadacoin.core.dualrotation import document_kel_field

        assert document_kel_field(doc, "public_key_hash").startswith("yada1"), doc

        cluster.mine(count=2, timeout=120)
        deadline = time.time() + 60
        mined_txn = None
        while time.time() < deadline:
            for block in cluster.db(4)["blocks"].find({"index": {"$gte": V8}}):
                for txn in block.get("transactions", []):
                    if not isinstance(txn, dict):
                        continue
                    if txid in {
                        txn.get("id"),
                        txn.get("transaction_signature"),
                    }:
                        mined_txn = txn
                        deadline = 0
                        break
                if deadline == 0:
                    break
            if deadline == 0:
                break
            time.sleep(1)
        assert mined_txn is not None, "announcement was not mined"
        assert any(
            output.get("to") == collateral_address
            and float(output.get("value") or 0) == 12.5
            for output in mined_txn.get("outputs", [])
        ), mined_txn.get("outputs")
        assert not errors, errors
        browser.close()
