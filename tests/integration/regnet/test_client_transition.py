import json
import os
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon about"
)


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def _password_origin():
    directory = (
        Path(__file__).resolve().parents[3]
        / "plugins"
        / "passwordrotation"
        / "static"
        / "mobile"
    )
    handler = partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class Origin:
        url = f"http://127.0.0.1:{server.server_port}"

        def close(self):
            server.shutdown()
            server.server_close()

    return Origin()


def _height(page, node):
    return page.evaluate(f"async () => (await fetch('{node.url}/get-height')).json()")


def _open_password(page, node, origin):
    page.goto(f"{origin.url}/index.html")
    return _height(page, node)


def _wait_height(page, node, minimum, timeout=90):
    deadline = time.time() + timeout
    info = None
    while time.time() < deadline:
        info = _height(page, node)
        if int(info.get("height", -1)) >= minimum:
            return info
        time.sleep(0.5)
    raise AssertionError(f"height {minimum} not observed: {info}")


def _create_vault_and_incept(page, node, username):
    page.click('[data-tab="vault"]')
    page.fill("#nodeUrl", node.url)
    page.fill("#username", username)
    page.fill("#secondFactor", "browser-second-factor")
    page.fill("#mnemonic", MNEMONIC)
    page.click("#saveVaultBtn")
    page.wait_for_function(
        "document.querySelector('#alert').textContent.includes('Vault saved')"
    )
    broadcast = []

    def capture(request):
        if request.method == "POST" and "/transaction" in request.url:
            broadcast.append(json.loads(request.post_data or "{}"))

    page.on("request", capture)
    with page.expect_response(
        lambda response: "/transaction" in response.url
        and response.request.method == "POST",
        timeout=60000,
    ):
        page.click("#inceptionBtn")
    assert broadcast, page.locator("#alert").inner_text()
    payload = broadcast[-1]
    assert isinstance(payload, list) and payload
    return payload[0]


def _capture_post(page, suffix):
    captured = []

    def capture(request):
        if request.method == "POST" and request.url.endswith(suffix):
            captured.append(json.loads(request.post_data or "{}"))

    page.on("request", capture)
    return captured


def _txn_username(txn):
    rel = txn.get("relationship")
    if isinstance(rel, str):
        try:
            rel = json.loads(rel)
        except ValueError:
            rel = {}
    return (rel or {}).get("identity", {}).get("username")


def _wait_mempool_username(cluster, db_index, username, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for txn in cluster.db(db_index)["miner_transactions"].find():
            if _txn_username(txn) == username:
                return True
        time.sleep(0.5)
    return False


def _wait_block_username(cluster, indexes, db_index, username, timeout=60):
    if isinstance(indexes, int):
        indexes = [indexes]
    deadline = time.time() + timeout
    while time.time() < deadline:
        if any(
            _block_has_username(cluster, index, db_index, username) for index in indexes
        ):
            return True
        time.sleep(1)
    return False


def _block_has_username(cluster, index, db_index, username):
    block = cluster.db(db_index)["blocks"].find_one({"index": index})
    if not block:
        return False
    for txn in block.get("transactions", []):
        if isinstance(txn, dict) and _txn_username(txn) == username:
            return True
    return False


def test_password_client_switches_to_v8_at_fork(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    node = cluster.nodes[4]

    origin = _password_origin()
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        height_info = _open_password(page, node, origin)
        assert height_info["height"] < V8
        assert height_info["v8_activation_height"] == V8

        inception = _create_vault_and_incept(page, node, "browser.transition")
        assert inception["version"] == 7
        assert _wait_mempool_username(cluster, 4, "browser.transition")

        cluster.mine(count=1, timeout=120)

        cluster.mine(count=1, timeout=120)
        cluster.wait_converged(timeout=30)
        fork_info = _wait_height(page, node, V8)
        assert fork_info["height"] >= V8
        fork_block = cluster.db(4)["blocks"].find_one({"index": V8})
        fork_txns = [t for t in fork_block["transactions"] if isinstance(t, dict)]
        assert any(t.get("version") == 8 for t in fork_txns)

        offchain = _capture_post(page, "/password-rotation/offchain")
        page.reload()
        page.click('[data-tab="auth"]')
        with page.expect_response(
            lambda response: response.url.endswith("/password-rotation/offchain")
            and response.request.method == "POST",
            timeout=30000,
        ) as response_info:
            page.click("#registerSiteBtn")
        assert response_info.value.status == 200, response_info.value.text()
        assert offchain, "client did not POST an off-chain site transaction"
        root = offchain[0]["txn"]
        assert root["version"] == 8
        assert "public_key_hash" not in root
        assert root["rotations"][0]["public_key_hash"].startswith("yada1")
        assert root["rotations"][0]["prev_public_key_hash"].startswith("yada1")
        assert root["public_key"] == root["pq_public_key"]
        assert not errors, errors
        browser.close()
    origin.close()


def test_password_client_born_v8(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=2, timeout=120)
    node = cluster.nodes[4]

    origin = _password_origin()
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        _open_password(page, node, origin)
        height_info = _wait_height(page, node, V8)
        assert height_info["height"] == V8
        assert height_info["v8_activation_height"] == V8

        inception = _create_vault_and_incept(page, node, "browser.bornv8")
        assert inception["version"] == 8
        assert "public_key_hash" not in inception
        assert inception["rotations"][0]["public_key_hash"].startswith("yada1")
        assert inception["public_key"] == inception["pq_public_key"]
        assert _wait_mempool_username(cluster, 4, "browser.bornv8")

        cluster.mine(count=2, timeout=120)
        assert _wait_block_username(
            cluster, [V8 + 1, V8 + 2], 4, "browser.bornv8"
        ), cluster.tips()

        offchain = _capture_post(page, "/password-rotation/offchain")
        page.reload()
        page.click('[data-tab="auth"]')
        with page.expect_response(
            lambda response: response.url.endswith("/password-rotation/offchain")
            and response.request.method == "POST",
            timeout=30000,
        ) as response_info:
            page.click("#registerSiteBtn")
        response = response_info.value
        assert response.status == 200, response.text()
        assert offchain and offchain[0]["txn"]["version"] == 8
        page.wait_for_function(
            "document.querySelector('#alert').textContent.includes('Registered')",
            timeout=30000,
        )

        verify = _capture_post(page, "/password-rotation/verify")
        with page.expect_response(
            lambda response: response.url.endswith("/password-rotation/verify")
            and response.request.method == "POST",
            timeout=60000,
        ) as verify_info:
            page.click("#signinRotateBtn")
        assert verify_info.value.status == 200, verify_info.value.text()
        assert verify and verify[0]["txn"]["version"] == 8
        browser.close()
    origin.close()


def test_password_v8_propagates_to_peer(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(harness, "NODE_INDICES", (1, 4))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=2, timeout=120)
    node = cluster.nodes[4]

    origin = _password_origin()
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        _open_password(page, node, origin)
        inception = _create_vault_and_incept(page, node, "browser.peerv8")
        assert inception["version"] == 8
        assert _wait_mempool_username(cluster, 4, "browser.peerv8")
        cluster.mine(count=2, timeout=120)
        assert _wait_block_username(
            cluster, [V8 + 1, V8 + 2], 1, "browser.peerv8", timeout=90
        ), cluster.tips()
        browser.close()
    origin.close()
