import os
import time

import pytest

from tests.integration.regnet import browser_config
from tests.integration.regnet import harness

pytestmark = pytest.mark.skipif(
    os.environ.get("YADA_REGNET") != "1",
    reason="set YADA_REGNET=1 to run live regnet scenarios",
)


def test_lab_ui_runs_browser_test(regnet, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(harness, "NODE_INDICES", (4,))
    monkeypatch.setattr(harness, "PYTHON", "/home/t/yadacoin/venv/bin/python")
    monkeypatch.setattr(harness, "MINING_NODE", 4)
    cluster = regnet(
        start_height=browser_config.START,
        forks=browser_config.FORKS,
        window=5000,
    )
    cluster.start()
    node = cluster.nodes[4]

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{node.url}/integration-lab")
        page.fill("#filter", "browser-lab-smoke")
        page.wait_for_selector("input[value='browser-lab-smoke']", timeout=30000)
        page.check("input[value='browser-lab-smoke']")
        page.click("#run-selected")

        deadline = time.time() + 120
        status = None
        while time.time() < deadline:
            rows = page.locator("#runs-body tr", has_text="Lab: Playwright smoke")
            if rows.count():
                text = rows.first.inner_text()
                if "passed" in text:
                    status = "passed"
                    break
                if "failed" in text:
                    status = "failed"
                    break
            time.sleep(1)
        assert status == "passed", page.locator("#runs-body").inner_text()
        page.locator("#runs-body tr", has_text="Lab: Playwright smoke").first.click()
        page.wait_for_function(
            "document.querySelector('#detail-meta').innerText.includes('passed')",
            timeout=30000,
        )
        steps = page.locator("#steps").inner_text()
        assert "browser-lab-smoke" in steps or "Lab: Playwright smoke" in steps
        assert "pytest" in steps
        logs = page.locator("#log").inner_text()
        assert "scenario_finished" in logs
        assert not errors, errors
        browser.close()
