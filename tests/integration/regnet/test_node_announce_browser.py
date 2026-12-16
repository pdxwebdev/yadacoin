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


def test_node_announcement_v8_from_ui(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    from coincurve import PrivateKey

    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    monkeypatch.setenv(
        "YADA_REGNET_CONFIG_OVERRIDES",
        json.dumps({"DYNAMIC_NODES_COLLATERAL_AMOUNT": 0.0}),
    )
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=2, timeout=120)
    node = cluster.nodes[4]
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
                {"id": txid}, projection={"version": 1, "public_key_hash": 1}
            )
            if doc:
                break
            time.sleep(1)
        else:
            raise AssertionError("announcement not found in mempool")
        assert doc["version"] == 8, doc
        assert doc["public_key_hash"].startswith("yada1"), doc

        cluster.mine(count=2, timeout=120)
        deadline = time.time() + 60
        while time.time() < deadline:
            for block in cluster.db(4)["blocks"].find({"index": {"$gte": V8}}):
                for txn in block.get("transactions", []):
                    if not isinstance(txn, dict):
                        continue
                    if txid in {
                        txn.get("id"),
                        txn.get("transaction_signature"),
                    }:
                        deadline = 0
                        break
                if deadline == 0:
                    break
            if deadline == 0:
                break
            time.sleep(1)
        else:
            raise AssertionError("announcement was not mined")
        assert not errors, errors
        browser.close()
