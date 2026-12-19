"""Catalog for the Playwright browser suite used by the integration lab."""

import importlib.util

BROWSER_TESTS = [
    {
        "id": "browser-lab-smoke",
        "title": "Lab: Playwright smoke",
        "description": "Launch Chromium and render a local page; validates the lab browser provider.",
        "nodeid": (
            "tests/integration/regnet/test_browser_smoke.py::test_playwright_smoke"
        ),
        "tags": ["lab", "smoke", "playwright"],
    },
    {
        "id": "browser-password-transition",
        "title": "Password: v7 inception to v8 site",
        "description": (
            "Create a v7 password identity before the fork, cross it, then "
            "register a site as a v8 yada1 transaction."
        ),
        "nodeid": (
            "tests/integration/regnet/test_client_transition.py::"
            "test_password_client_switches_to_v8_at_fork"
        ),
        "tags": ["password", "fork", "playwright"],
    },
    {
        "id": "browser-password-born-v8",
        "title": "Password: born v8 and rotate",
        "description": (
            "Create and mine a v8 password inception, register a site, then "
            "sign in and rotate the site password on mobile dimensions."
        ),
        "nodeid": (
            "tests/integration/regnet/test_client_transition.py::"
            "test_password_client_born_v8"
        ),
        "tags": ["password", "v8", "mobile", "playwright"],
    },
    {
        "id": "browser-scroller-pay",
        "title": "Scroller: node-paid purchase after fork",
        "description": (
            "Serve the real scroller demo on a post-fork node and assert the "
            "node-pay button calls /send-transaction."
        ),
        "nodeid": (
            "tests/integration/regnet/test_scroller_browser.py::"
            "test_scroller_node_payment_uses_server_spend"
        ),
        "tags": ["scroller", "fork", "mobile", "playwright"],
    },
    {
        "id": "browser-node-announce-v8",
        "title": "Node announce: unlock and v8 broadcast",
        "description": (
            "Unlock the node announcement page with the node key and submit "
            "a v8 announcement from the real form."
        ),
        "nodeid": (
            "tests/integration/regnet/test_node_announce_browser.py::"
            "test_node_announcement_v8_from_ui"
        ),
        "tags": ["nodeapi", "v8", "mobile", "playwright"],
    },
    {
        "id": "browser-derived-child-pq",
        "title": "Keyrotation: PQ derived child",
        "description": (
            "Upgrade the node KEL, authorize the next PQ signer, and verify "
            "the derived-child response and staged v8 rotation."
        ),
        "nodeid": (
            "tests/integration/regnet/test_derived_child_browser.py::"
            "test_derived_child_pq_contract_from_browser"
        ),
        "tags": ["keyrotation", "v8", "mobile", "playwright"],
    },
    {
        "id": "browser-pq-qr-scan",
        "title": "PQ QR: browser scanner reassembly",
        "description": (
            "Fed 23 YADA-PQ1 frames through the real jsQR/capture path and "
            "verify the app reassembles the ML-DSA key and yada1 address."
        ),
        "nodeid": (
            "tests/integration/regnet/test_pq_qr_scanner_browser.py::"
            "test_pq_frames_scan_through_real_browser_capture"
        ),
        "tags": ["pq", "qr", "playwright"],
    },
    {
        "id": "browser-explorer-fork-block",
        "title": "Explorer: render the fork block on mobile",
        "description": (
            "Load the chain explorer at the activation height and open the "
            "first v8 block detail."
        ),
        "nodeid": (
            "tests/integration/regnet/test_explorer_browser.py::"
            "test_explorer_renders_fork_block"
        ),
        "tags": ["explorer", "v8", "mobile", "playwright"],
    },
    {
        "id": "browser-multi-node-propagation",
        "title": "Password: v8 propagation to a peer",
        "description": (
            "Create a v8 password identity through node 4's browser UI and "
            "verify node 1 observes the transaction."
        ),
        "nodeid": (
            "tests/integration/regnet/test_client_transition.py::"
            "test_password_v8_propagates_to_peer"
        ),
        "tags": ["password", "multi-node", "playwright"],
    },
]


def playwright_available():
    return importlib.util.find_spec("playwright") is not None


def list_tests():
    available = playwright_available()
    return [
        {
            **test,
            "kind": "browser",
            "available": available,
            "unavailable_reason": (
                "" if available else "install playwright and its chromium browser"
            ),
            "features": test["tags"],
            "pending": False,
        }
        for test in BROWSER_TESTS
    ]


def get_test(test_id):
    for test in BROWSER_TESTS:
        if test["id"] == test_id:
            return test
    return None
