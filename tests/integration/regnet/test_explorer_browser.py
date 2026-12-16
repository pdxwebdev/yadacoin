import os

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


def test_explorer_renders_fork_block(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(start_height=START, forks=FORKS, window=5000)
    cluster.start()
    cluster.mine(count=2, timeout=120)
    node = cluster.nodes[4]

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{node.url}/chain-explorer/")
        page.wait_for_function(
            "document.querySelector('body').innerText.includes('624,429')",
            timeout=30000,
        )
        page.get_by_text(f"#{V8:,}", exact=True).first.click()
        page.wait_for_function(
            "document.querySelector('body').innerText.includes('Block 624,429')",
            timeout=30000,
        )
        text = page.locator("body").inner_text()
        assert "TRANSACTIONS" in text
        assert "PAYLOAD" in text
        assert "VERSION" in text
        assert not errors, errors
        browser.close()
