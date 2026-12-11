import json
import subprocess
import sys

from tests.integration import engine


def test_runner_writes_live_state_and_events(tmp_path):
    state_path = tmp_path / "state.json"
    events_path = tmp_path / "events.jsonl"
    command = [
        sys.executable,
        "-m",
        "tests.integration.runner",
        "--scenario",
        "generic-smoke",
        "--state-file",
        str(state_path),
        "--events-file",
        str(events_path),
        "--run-id",
        "test-run",
        "--quiet",
    ]
    process = subprocess.run(
        command,
        cwd=str(engine.REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert process.returncode == 0, process.stderr
    state = json.loads(state_path.read_text())
    assert state["run_id"] == "test-run"
    assert state["status"] == "passed"
    scenario = state["scenarios"]["generic-smoke"]
    assert scenario["status"] == "passed"
    assert scenario["steps"]
    events = [
        json.loads(line)
        for line in events_path.read_text().splitlines()
        if line.strip()
    ]
    assert events[0]["type"] == "scenario_started"
    assert events[-1]["type"] == "scenario_finished"


def test_runner_reports_failures_with_nonzero_exit(tmp_path):
    pack = tmp_path / "pack"
    pack.mkdir()
    spec = {
        "id": "failing-scenario",
        "title": "Failing scenario",
        "steps": [
            {"action": "assert.equal", "actual": 1, "expected": 2},
        ],
    }
    (pack / "failing.json").write_text(json.dumps(spec))
    state_path = tmp_path / "state.json"
    command = [
        sys.executable,
        "-m",
        "tests.integration.runner",
        "--scenario",
        "failing-scenario",
        "--scenario-dir",
        str(pack),
        "--state-file",
        str(state_path),
        "--quiet",
    ]
    process = subprocess.run(
        command,
        cwd=str(engine.REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert process.returncode == 1
    state = json.loads(state_path.read_text())
    assert state["status"] == "failed"


def test_external_scenario_pack_needs_no_code_changes(tmp_path):
    pack = tmp_path / "pack"
    pack.mkdir()
    spec = {
        "id": "custom-extensibility",
        "title": "Custom scenario from an external pack",
        "config": {"height": 7},
        "steps": [
            {"action": "identity.create", "id": "alice"},
            {"action": "assert.equal", "actual": "$height", "expected": 7},
            {
                "action": "assert.equal",
                "actual": "$config.custom_flag",
                "expected": "on",
            },
        ],
    }
    (pack / "custom-extensibility.json").write_text(json.dumps(spec))
    state_path = tmp_path / "state.json"
    command = [
        sys.executable,
        "-m",
        "tests.integration.runner",
        "--scenario",
        "custom-extensibility",
        "--scenario-dir",
        str(pack),
        "--override",
        'custom_flag="on"',
        "--state-file",
        str(state_path),
        "--quiet",
    ]
    process = subprocess.run(
        command,
        cwd=str(engine.REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert process.returncode == 0, process.stderr
    state = json.loads(state_path.read_text())
    assert state["status"] == "passed"
