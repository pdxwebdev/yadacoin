import json

from tests.integration import browser_catalog, browser_runner


def test_browser_catalog_contract():
    tests = browser_catalog.list_tests()
    ids = {test["id"] for test in tests}
    assert "browser-password-transition" in ids
    assert "browser-password-born-v8" in ids
    assert "browser-scroller-pay" in ids
    assert all(test["kind"] == "browser" for test in tests)


def test_browser_runner_emits_lab_state_and_events(tmp_path, monkeypatch):
    state = tmp_path / "run.state.json"
    events = tmp_path / "run.events.jsonl"
    monkeypatch.setattr(browser_runner, "_run_test", lambda test, env: ("passed", 11))
    code = browser_runner.main(
        [
            "--run-id",
            "browser-test-run",
            "--state-file",
            str(state),
            "--events-file",
            str(events),
            "--test",
            "browser-password-transition",
            "--override",
            "KEL_MULTI_ROTATION_FORK=700000",
        ]
    )
    assert code == 0
    payload = json.loads(state.read_text())
    assert payload["status"] == "passed"
    assert payload["kind"] == "browser"
    assert payload["counts"]["passed"] == 1
    entry = payload["scenarios"]["browser-password-transition"]
    assert entry["status"] == "passed"
    assert entry["steps"][0]["action"] == "pytest"
    event_types = [json.loads(line)["type"] for line in events.read_text().splitlines()]
    assert event_types == [
        "scenario_started",
        "step_started",
        "step_finished",
        "scenario_finished",
    ]


def test_browser_runner_marks_failure(tmp_path, monkeypatch):
    state = tmp_path / "run.state.json"
    events = tmp_path / "run.events.jsonl"
    monkeypatch.setattr(browser_runner, "_run_test", lambda test, env: ("failed", 3))
    code = browser_runner.main(
        [
            "--run-id",
            "browser-test-fail",
            "--state-file",
            str(state),
            "--events-file",
            str(events),
            "--test",
            "browser-password-transition",
        ]
    )
    assert code == 1
    payload = json.loads(state.read_text())
    assert payload["status"] == "failed"
    assert payload["counts"]["failed"] == 1
