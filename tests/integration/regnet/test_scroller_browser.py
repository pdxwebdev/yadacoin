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


def test_scroller_node_payment_uses_server_spend(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")

    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=2, timeout=120)
    node = cluster.nodes[4]

    item = {
        "transaction_id": "scroller-item",
        "file_id": "file-1",
        "price": "1",
        "public_key_hash": "yada1scrollercreator",
        "filename": "clip.mp4",
        "mime_type": "video/mp4",
        "title": "Transition clip",
    }
    sent = []

    def route_handler(route):
        url = route.request.url
        if "/api/v1/public/videos" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": True, "results": [item]}),
            )
        elif "/api/v1/public/me" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"authenticated": True, "username": "node"}),
            )
        elif "/api/v1/public/purchase/invoice" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {"status": True, "amount": 1, "address": "yada1creator"}
                ),
            )
        elif url.endswith("/send-transaction"):
            sent.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": "ok", "version": 8}),
            )
        elif "/api/v1/public/" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": True, "results": []}),
            )
        else:
            route.continue_()

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", route_handler)
        page.goto(f"{node.url}/file-announcements/demo/yadascroller/")
        page.wait_for_selector(".slide", timeout=30000)
        page.click("#rail-buy")
        page.wait_for_selector("#buy-node", state="visible", timeout=30000)
        with page.expect_request(
            lambda request: request.url.endswith("/send-transaction"),
            timeout=30000,
        ):
            page.locator("#buy-node").dispatch_event("click")
        assert sent == [{"address": "yada1scrollercreator", "value": 1}]
        height_info = page.evaluate("async () => (await fetch('/get-height')).json()")
        assert height_info["v8_activation_height"] == V8
        assert height_info["height"] >= V8
        assert not errors, errors
        browser.close()
