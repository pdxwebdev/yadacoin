import pytest


def test_playwright_smoke():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_content("<title>lab-smoke</title><h1>ok</h1>")
        assert page.title() == "lab-smoke"
        assert page.locator("h1").inner_text() == "ok"
        browser.close()
