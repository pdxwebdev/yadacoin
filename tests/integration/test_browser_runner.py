import json
import subprocess
from pathlib import Path

from tests.integration import browser_artifacts, browser_catalog, browser_runner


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


def test_browser_runner_records_artifacts_without_chromium(tmp_path, monkeypatch):
    state = tmp_path / "run.state.json"
    events = tmp_path / "run.events.jsonl"
    seen = {}

    def fake_run(command, **kwargs):
        artifacts = Path(kwargs["env"]["YADA_BROWSER_ARTIFACTS"])
        seen["command"] = command
        seen["env"] = kwargs["env"]
        (artifacts / "screenshot.png").write_bytes(b"png")
        return subprocess.CompletedProcess(command, 1, stdout="FAILED smoke\n")

    monkeypatch.setattr(browser_runner.subprocess, "run", fake_run)
    code = browser_runner.main(
        [
            "--run-id",
            "browser-artifact-run",
            "--state-file",
            str(state),
            "--events-file",
            str(events),
            "--test",
            "browser-password-transition",
        ]
    )
    assert code == 1
    expected_dir = tmp_path / "browser-artifact-run.artifacts"
    assert expected_dir.is_dir()
    payload = json.loads(state.read_text())
    assert payload["artifacts_dir"] == str(expected_dir)
    assert seen["env"]["YADA_BROWSER_ARTIFACTS"] == str(expected_dir)
    assert "tests.integration.browser_artifacts" in seen["command"]
    artifacts = payload["artifacts"]
    assert all(Path(item).is_file() for item in artifacts)
    names = {Path(item).name for item in artifacts}
    assert "screenshot.png" in names
    assert "browser-password-transition.pytest.log" in names
    log = (expected_dir / "browser-password-transition.pytest.log").read_text()
    assert "FAILED smoke" in log
    entry = payload["scenarios"]["browser-password-transition"]
    assert entry["status"] == "failed"
    assert set(entry["artifacts"]) == set(artifacts)
    lines = [json.loads(line) for line in events.read_text().splitlines()]
    assert [line["type"] for line in lines] == [
        "scenario_started",
        "step_started",
        "step_finished",
        "scenario_finished",
    ]
    assert lines[0]["artifacts_dir"] == str(expected_dir)
    assert set(lines[2]["artifacts"]) == set(artifacts)
    assert set(lines[3]["artifacts"]) == set(artifacts)


def test_browser_runner_accepts_explicit_artifacts_dir(tmp_path, monkeypatch):
    state = tmp_path / "run.state.json"
    events = tmp_path / "run.events.jsonl"
    artifacts = tmp_path / "custom-artifacts"
    monkeypatch.setattr(browser_runner, "_run_test", lambda test, env: ("passed", 4))
    code = browser_runner.main(
        [
            "--run-id",
            "browser-explicit-artifacts",
            "--state-file",
            str(state),
            "--events-file",
            str(events),
            "--artifacts-dir",
            str(artifacts),
            "--test",
            "browser-password-transition",
        ]
    )
    assert code == 0
    assert artifacts.is_dir()
    payload = json.loads(state.read_text())
    assert payload["artifacts_dir"] == str(artifacts)
    assert payload["artifacts"] == []


def test_browser_artifacts_capture_failure_without_chromium(tmp_path, monkeypatch):
    monkeypatch.setenv("YADA_BROWSER_ARTIFACTS", str(tmp_path / "artifacts"))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/example.py::test_fail (call)")
    browser_artifacts.reset()

    class FakeTracing:
        def __init__(self):
            self.started = False

        def start(self, **kwargs):
            self.started = True

        def stop(self, path=None):
            if path:
                Path(path).write_bytes(b"zip")

    class FakeContext:
        def __init__(self):
            self.tracing = FakeTracing()

    class FakePage:
        def __init__(self, context):
            self.context = context

        def is_closed(self):
            return False

        def screenshot(self, path, full_page=False):
            Path(path).write_bytes(b"png")

    context = FakeContext()
    page = FakePage(context)
    browser_artifacts.track_page(page)
    assert context.tracing.started is True
    captured = browser_artifacts.capture_failure()
    assert all(Path(item).is_file() for item in captured)
    assert any(item.endswith(".png") for item in captured)
    assert any(item.endswith(".zip") for item in captured)
    browser_artifacts.reset()
