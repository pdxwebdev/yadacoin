import base64
import hashlib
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


def test_derived_child_pq_contract_from_browser(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    from bitcoin.wallet import P2PKHBitcoinAddress
    from coincurve import PrivateKey

    from yadacoin.core import pqcrypto
    from yadacoin.core.pqkeychain import pq_kel_key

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
    second_factor = (harness.REGNET_DIR / "second_factor4").read_text().strip()
    seed = pqcrypto.pq_seed_from_material(config["seed"], second_factor)

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{node.url}/")

        unlock = page.request.post(
            f"{node.url}/unlock", data={"key_or_wif": config["private_key"]}
        )
        assert unlock.status == 200, unlock.text()
        token = unlock.json()["token"]
        collateral = str(
            P2PKHBitcoinAddress.from_pubkey(
                PrivateKey(os.urandom(32)).public_key.format(compressed=True)
            )
        )
        announce = page.request.post(
            f"{node.url}/node-announce",
            headers={"Authorization": f"Bearer {token}"},
            data={
                "host": parsed.hostname or "127.0.0.1",
                "port": parsed.port or 9031,
                "http_host": parsed.hostname or "127.0.0.1",
                "http_port": parsed.port or 9031,
                "http_protocol": "http",
                "collateral_address": collateral,
                "fee": 0,
            },
        )
        assert announce.status == 200, announce.text()
        assert announce.json()["status"] == "success"

        cluster.mine(count=2, timeout=120)
        candidates = []
        for block in cluster.db(4)["blocks"].find({"index": {"$gte": V8}}):
            for txn in block.get("transactions", []):
                if not (
                    isinstance(txn, dict)
                    and txn.get("version") == 8
                    and txn.get("counter") is not None
                ):
                    continue
                from yadacoin.core.dualrotation import document_kel_field

                if not str(
                    document_kel_field(txn, "prerotated_key_hash") or ""
                ).startswith("yada1"):
                    continue
                candidates.append(txn)
        assert candidates, "v8 KEL successor was not mined"
        successor = max(candidates, key=lambda item: int(item["counter"]))
        index = (
            int(successor["counter"])
            if successor.get("rotations")
            else int(successor["counter"]) - 1
        )
        signer = pq_kel_key(seed, second_factor, index)
        from yadacoin.core.dualrotation import document_kel_field

        assert signer[2] == (
            document_kel_field(successor, "twice_prerotated_key_hash")
            if successor.get("rotations")
            else document_kel_field(successor, "prerotated_key_hash")
        )
        challenge = hashlib.sha256(signer[1].hex().encode("utf-8")).digest()
        signature = base64.b64encode(signer[0].sign(challenge)).decode("ascii")
        derived = page.request.post(
            f"{node.url}/key-rotation/derived-child-key",
            data={
                "pq_public_key": signer[1].hex(),
                "second_factor": second_factor,
                "pq_signature": signature,
            },
        )
        assert derived.status == 200, derived.text()
        body = derived.json()
        assert body["status"] is True
        assert body["pq"] is True
        assert body["prev_pq_address"] == signer[2]
        assert body["prerotated_address"].startswith("yada1")
        assert len(bytes.fromhex(body["prerotated_private_key"])) == 32
        cluster.mine(count=2, timeout=120)
        found = False
        for block in cluster.db(4)["blocks"].find({"index": {"$gte": V8}}):
            for txn in block.get("transactions", []):
                if isinstance(txn, dict) and body["transaction_id"] in {
                    txn.get("id"),
                    txn.get("transaction_signature"),
                }:
                    found = True
                    break
            if found:
                break
        assert found, "derived-child rotation was not mined"
        assert not errors, errors
        context.close()
        browser.close()
