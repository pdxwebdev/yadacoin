"""Run Playwright browser tests with the lab state/event contract."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from tests.integration import browser_catalog
from tests.integration.regnet import browser_config

REPO = Path(__file__).resolve().parents[2]


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    temp.replace(path)


def _event(handle, payload):
    payload = {"at": time.time(), **payload}
    handle.write(json.dumps(payload, sort_keys=True) + "\n")
    handle.flush()


def _parse_overrides(values):
    cleaned = {}
    for value in values:
        key, _, raw = value.partition("=")
        try:
            cleaned[key] = json.loads(raw)
        except ValueError:
            cleaned[key] = raw
    return cleaned


def _environment(overrides):
    start = int(overrides.get("height") or browser_config.START)
    v8 = int(overrides.get("KEL_MULTI_ROTATION_FORK") or start + 1)
    forks = dict(browser_config.FORKS)
    forks["KEL_MULTI_ROTATION_FORK"] = v8
    for key in list(forks):
        if key in overrides:
            forks[key] = int(overrides[key])
    env = dict(os.environ)
    env.update(
        {
            "YADA_REGNET": "1",
            "YADA_BROWSER_START_HEIGHT": str(start),
            "YADA_BROWSER_V8_HEIGHT": str(v8),
            "REGNET_LAB_FORKS": json.dumps(forks, sort_keys=True),
            "YADA_REGNET_FORK_OVERRIDES": json.dumps(forks, sort_keys=True),
            "PYTHONPATH": f"{REPO}:{env.get('PYTHONPATH', '')}",
        }
    )
    return env


def _run_test(test, env):
    started = time.time()
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            test["nodeid"],
            "-q",
            "--disable-warnings",
        ],
        cwd=str(REPO),
        env=env,
    )
    duration = int((time.time() - started) * 1000)
    status = "passed" if process.returncode == 0 else "failed"
    if process.returncode == 5:
        status = "skipped"
    return status, duration


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--events-file", required=True)
    parser.add_argument("--test", action="append", required=True)
    parser.add_argument("--override", action="append", default=[])
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    tests = []
    for test_id in args.test:
        test = browser_catalog.get_test(test_id)
        if test is None:
            raise SystemExit(f"unknown browser test: {test_id}")
        tests.append(test)

    state = {
        "run_id": args.run_id,
        "kind": "browser",
        "status": "running",
        "started_at": time.time(),
        "updated_at": time.time(),
        "counts": {"total": len(tests), "passed": 0, "failed": 0, "skipped": 0},
        "scenarios": {},
    }
    _write_json(args.state_file, state)
    env = _environment(_parse_overrides(args.override))

    events_path = Path(args.events_file)
    events_path.parent.mkdir(parents=True, exist_ok=True)
    with events_path.open("a", encoding="utf-8") as events:
        for test in tests:
            entry = {
                "id": test["id"],
                "title": test["title"],
                "status": "running",
                "steps": [],
            }
            state["scenarios"][test["id"]] = entry
            state["updated_at"] = time.time()
            _write_json(args.state_file, state)
            _event(
                events,
                {
                    "type": "scenario_started",
                    "scenario": test["id"],
                    "title": test["title"],
                },
            )
            _event(
                events,
                {
                    "type": "step_started",
                    "scenario": test["id"],
                    "action": "pytest",
                    "name": test["nodeid"],
                },
            )
            status, duration = _run_test(test, env)
            entry.update(
                {
                    "status": status,
                    "duration_ms": duration,
                    "steps": [
                        {
                            "action": "pytest",
                            "name": test["nodeid"],
                            "status": status,
                            "duration_ms": duration,
                        }
                    ],
                }
            )
            state["counts"][status] += 1
            state["updated_at"] = time.time()
            _write_json(args.state_file, state)
            _event(
                events,
                {
                    "type": "step_finished",
                    "scenario": test["id"],
                    "action": "pytest",
                    "status": status,
                    "duration_ms": duration,
                },
            )
            _event(
                events,
                {
                    "type": "scenario_finished",
                    "scenario": test["id"],
                    "status": status,
                },
            )

    state["status"] = "failed" if state["counts"]["failed"] else "passed"
    state["duration_ms"] = int((time.time() - state["started_at"]) * 1000)
    state["updated_at"] = time.time()
    _write_json(args.state_file, state)
    return 0 if state["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
