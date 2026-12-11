"""Command-line runner for the triple implementation integration scenarios."""

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

from tests.integration import engine


def parse_override(raw):
    key, separator, value = raw.partition("=")
    if not separator or not key:
        raise argparse.ArgumentTypeError(f"override must be KEY=VALUE: {raw!r}")
    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = value
    return key, parsed


def atomic_write(path, payload):
    if not path:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True, default=str)
    os.replace(temporary, path)


COUNT_KEYS = ("passed", "failed", "skipped", "running")


def _recount(state):
    counts = {key: 0 for key in COUNT_KEYS}
    for scenario in state["scenarios"].values():
        status = scenario.get("status", "running")
        counts[status] = counts.get(status, 0) + 1
        for step in scenario.get("steps", []):
            if step.get("status") == "expected_error":
                pass
    state["counts"] = counts
    statuses = [item.get("status") for item in state["scenarios"].values()]
    if any(status == "failed" for status in statuses):
        state["status"] = "failed"
    elif any(status == "running" for status in statuses) or not statuses:
        state["status"] = "running"
    elif statuses and all(status == "skipped" for status in statuses):
        state["status"] = "skipped"
    elif statuses:
        state["status"] = "passed"
    state["updated_at"] = time.time()


class StateWriter:
    def __init__(self, state_path, events_path, run_id):
        self.state_path = Path(state_path) if state_path else None
        self.events_path = Path(events_path) if events_path else None
        self.state = {
            "run_id": run_id,
            "status": "running",
            "started_at": time.time(),
            "updated_at": time.time(),
            "finished_at": None,
            "duration_ms": 0,
            "counts": {key: 0 for key in COUNT_KEYS},
            "scenarios": {},
        }
        if self.events_path:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.state_path, self.state)

    def __call__(self, event):
        if self.events_path:
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, default=str) + "\n")
        scenario_id = event.get("scenario")
        kind = event.get("type")
        if kind == "scenario_started" and scenario_id:
            self.state["scenarios"][scenario_id] = {
                "id": scenario_id,
                "title": event.get("title", ""),
                "features": event.get("features", []),
                "config": event.get("config", {}),
                "status": "running",
                "started_at": event.get("at"),
                "finished_at": None,
                "duration_ms": 0,
                "steps": [],
                "notes": [],
                "error": None,
            }
        elif kind == "step_started" and scenario_id:
            scenario = self.state["scenarios"].setdefault(
                scenario_id,
                {
                    "id": scenario_id,
                    "title": "",
                    "features": [],
                    "config": {},
                    "status": "running",
                    "started_at": event.get("at"),
                    "finished_at": None,
                    "duration_ms": 0,
                    "steps": [],
                    "notes": [],
                    "error": None,
                },
            )
            scenario["steps"].append(
                {
                    "index": event.get("index"),
                    "action": event.get("action"),
                    "name": event.get("name"),
                    "status": "running",
                    "duration_ms": 0,
                    "message": "",
                }
            )
        elif kind == "step_finished" and scenario_id:
            scenario = self.state["scenarios"].get(scenario_id)
            if scenario is None:
                return
            for index, step in enumerate(scenario["steps"]):
                if step.get("index") == event.get("index"):
                    scenario["steps"][index] = {
                        "index": event.get("index"),
                        "action": event.get("action"),
                        "name": event.get("name"),
                        "status": event.get("status"),
                        "duration_ms": event.get("duration_ms", 0),
                        "message": event.get("message", ""),
                        "output": event.get("output"),
                    }
                    break
            else:
                scenario["steps"].append(
                    {
                        "index": event.get("index"),
                        "action": event.get("action"),
                        "name": event.get("name"),
                        "status": event.get("status"),
                        "duration_ms": event.get("duration_ms", 0),
                        "message": event.get("message", ""),
                        "output": event.get("output"),
                    }
                )
        elif kind == "scenario_finished" and scenario_id:
            scenario = self.state["scenarios"].setdefault(
                scenario_id,
                {
                    "id": scenario_id,
                    "title": "",
                    "features": [],
                    "config": {},
                    "steps": [],
                    "notes": [],
                },
            )
            scenario["status"] = event.get("status", "failed")
            scenario["finished_at"] = event.get("at")
            scenario["duration_ms"] = event.get("duration_ms", 0)
            scenario["error"] = event.get("reason")
        elif kind == "note":
            for scenario in self.state["scenarios"].values():
                scenario.setdefault("notes", []).append(event.get("message", ""))
        _recount(self.state)
        atomic_write(self.state_path, self.state)

    def finalize(self, results):
        for result in results:
            scenario = self.state["scenarios"].get(result["id"])
            if scenario is None:
                continue
            scenario["status"] = result["status"]
            scenario["error"] = result.get("error")
            scenario["duration_ms"] = result.get("duration_ms", 0)
            scenario["finished_at"] = result.get("finished_at")
            scenario["steps"] = result.get("steps", [])
        _recount(self.state)
        self.state["finished_at"] = time.time()
        self.state["duration_ms"] = int(
            (self.state["finished_at"] - self.state["started_at"]) * 1000
        )
        if self.state["status"] == "running":
            self.state["status"] = "failed"
        atomic_write(self.state_path, self.state)


def build_catalog(directories):
    catalog = []
    seen = set()
    for directory in directories or [None]:
        if directory is not None and not Path(directory).is_dir():
            raise engine.ScenarioError(f"scenario directory not found: {directory}")
        for spec in engine.discover_scenarios(directory):
            if spec["id"] in seen:
                raise engine.ScenarioError(
                    f"duplicate scenario id across directories: {spec['id']}"
                )
            seen.add(spec["id"])
            catalog.append(spec)
    return catalog


def select_scenarios(args, catalog):
    if args.scenario:
        by_id = {spec["id"]: spec for spec in catalog}
        missing = [item for item in args.scenario if item not in by_id]
        if missing:
            raise engine.ScenarioError(f"unknown scenario: {', '.join(missing)}")
        scenarios = [by_id[item] for item in args.scenario]
    elif args.all:
        scenarios = [
            item
            for item in catalog
            if args.include_pending or not item.get("blocked_by")
        ]
    else:
        raise engine.ScenarioError("select --scenario ID or --all")
    if not scenarios:
        raise engine.ScenarioError("no scenarios selected")
    return scenarios


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run YadaCoin integration scenarios")
    parser.add_argument("--scenario", action="append", default=[])
    parser.add_argument(
        "--scenario-dir",
        action="append",
        default=[],
        help="additional scenario directory (repeatable)",
    )
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--include-pending", action="store_true")
    parser.add_argument("--override", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--state-file")
    parser.add_argument("--events-file")
    parser.add_argument("--run-id")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    if args.list:
        try:
            catalog = build_catalog(args.scenario_dir)
        except engine.ScenarioError as exc:
            print(f"runner: {exc}", file=sys.stderr)
            return 2
        payload = [engine.scenario_metadata(spec) for spec in catalog]
        print(json.dumps(payload, indent=2))
        return 0

    try:
        overrides = dict(parse_override(value) for value in args.override)
        catalog = build_catalog(args.scenario_dir)
        scenarios = select_scenarios(args, catalog)
    except (engine.ScenarioError, argparse.ArgumentTypeError) as exc:
        print(f"runner: {exc}", file=sys.stderr)
        return 2

    run_id = args.run_id or (
        f"run-{int(time.time())}-{random.randint(0x1000, 0xFFFF):04x}"
    )
    writer = StateWriter(args.state_file, args.events_file, run_id)
    results = []
    for spec in scenarios:
        if not args.quiet:
            print(f"runner: {spec['id']} ... ", end="", flush=True)
        result = engine.run_scenario_sync(
            spec,
            overrides=overrides,
            emit=writer,
            include_pending=args.include_pending,
        )
        results.append(result)
        if not args.quiet:
            print(result["status"])
    writer.finalize(results)

    passed = sum(1 for result in results if result["status"] == "passed")
    failed = sum(1 for result in results if result["status"] == "failed")
    skipped = sum(1 for result in results if result["status"] == "skipped")
    if args.json:
        print(json.dumps(results, indent=2, default=str))
    elif not args.quiet:
        print(
            f"runner: {passed} passed, {failed} failed, {skipped} skipped "
            f"({run_id})"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
