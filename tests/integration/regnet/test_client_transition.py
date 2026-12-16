import json
import os

import pytest

from tests.integration.regnet import harness

pytestmark = pytest.mark.skipif(
    os.environ.get("YADA_REGNET") != "1",
    reason="set YADA_REGNET=1 to run live regnet scenarios",
)

START = 624428
V8 = START + 1
FORKS = {
    "KEL_MULTI_ROTATION_FORK": V8,
    "KEL_ROTATION_PAIR_REMOVAL_FORK": 10**9,
    "TOKEN_OPERATIONS_FORK": V8,
    "PQ_COMMITMENT_FORK": V8,
    "PQ_SIGNATURE_FORK": V8,
    "ML_KEM_FORK": V8,
    "CREDENTIAL_CLAIMS_FORK": V8,
}

MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon about"
)


def test_password_client_switches_to_v8_at_fork(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")

    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    node = cluster.nodes[4]

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{node.url}/password-rotation/mobile/index.html")

        height_info = page.evaluate("async () => (await fetch('/get-height')).json()")
        assert height_info["v8_activation_height"] == V8

        page.click('[data-tab="vault"]')
        page.fill("#nodeUrl", node.url)
        page.fill("#username", "browser.transition")
        page.fill("#secondFactor", "browser-second-factor")
        page.fill("#mnemonic", MNEMONIC)
        page.click("#saveVaultBtn")
        page.wait_for_function(
            "document.querySelector('#alert').textContent.includes('Vault saved')"
        )

        broadcast = []

        def capture_broadcast(request):
            if request.method == "POST" and "/transaction" in request.url:
                broadcast.append(json.loads(request.post_data or "{}"))

        page.on("request", capture_broadcast)
        with page.expect_response(
            lambda response: "/transaction" in response.url
            and response.request.method == "POST",
            timeout=30000,
        ):
            page.click("#inceptionBtn")
        assert broadcast, page.locator("#alert").inner_text()
        payload = broadcast[-1]
        assert isinstance(payload, list) and payload
        assert payload[0]["version"] == 7

        cluster.mine(count=1, timeout=120)
        pre_fork = cluster.db(4)["blocks"].find_one({"index": START})
        assert pre_fork is not None
        txns = [txn for txn in pre_fork["transactions"] if isinstance(txn, dict)]

        assert any(txn.get("version") == 7 for txn in txns), [
            (txn.get("version"), txn.get("relationship")) for txn in txns
        ]

        cluster.mine(count=1, timeout=120)
        cluster.wait_converged(timeout=30)
        fork_block = cluster.db(4)["blocks"].find_one({"index": V8})
        fork_txns = [txn for txn in fork_block["transactions"] if isinstance(txn, dict)]
        assert any(txn.get("version") == 8 for txn in fork_txns), [
            (txn.get("version"), txn.get("public_key_hash")) for txn in fork_txns
        ]

        offchain_posts = []

        def capture(request):
            if request.method == "POST" and request.url.endswith(
                "/password-rotation/offchain"
            ):
                offchain_posts.append(json.loads(request.post_data or "{}"))

        page.on("request", capture)
        page.reload()
        page.click('[data-tab="auth"]')
        page.click("#registerSiteBtn")
        page.wait_for_function(
            "document.querySelector('#alert').textContent.length > 0",
            timeout=30000,
        )
        assert offchain_posts, "client did not POST an off-chain site transaction"
        root = offchain_posts[0]["txn"]
        assert root["version"] == 8
        assert root["public_key_hash"].startswith("yada1")
        assert root["public_key"] == root["pq_public_key"]
        assert not errors, errors
        browser.close()
