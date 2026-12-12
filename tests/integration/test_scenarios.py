import asyncio

import pytest

from tests.integration import engine
from yadacoin.core.chain import CHAIN

SCENARIOS = engine.discover_scenarios()
ACTIVE = [
    spec
    for spec in SCENARIOS
    if not spec.get("blocked_by")
    and engine.scenario_availability(spec)[0]
    and not (spec.get("requires_mldsa") and not engine.mldsa_available())
]
UNAVAILABLE = [
    spec
    for spec in SCENARIOS
    if not spec.get("blocked_by") and not engine.scenario_availability(spec)[0]
]


@pytest.mark.parametrize("spec", ACTIVE, ids=[spec["id"] for spec in ACTIVE])
def test_active_scenario_passes(spec):
    result = asyncio.run(engine.run_scenario(spec))
    assert result["status"] == "passed", result.get("error")


def test_unavailable_scenarios_skip_with_reason():
    for spec in UNAVAILABLE:
        result = asyncio.run(engine.run_scenario(spec))
        assert result["status"] == "skipped"
        assert "feature unavailable" in result["error"]


def test_pending_scenarios_skip_with_reason():
    pending = [spec for spec in SCENARIOS if spec.get("blocked_by")]
    assert pending
    for spec in pending:
        result = asyncio.run(engine.run_scenario(spec))
        assert result["status"] == "skipped"
        assert spec["blocked_by"] in result["error"]


def test_fork_overrides_are_restored_after_failure():
    if not engine.feature_available("multi_rotation"):
        pytest.skip("multi-rotation code is not present on this branch")
    spec = engine.find_scenario("fork-schedule-invalid")
    original = CHAIN.PQ_SIGNATURE_FORK
    result = asyncio.run(
        engine.run_scenario(spec, overrides={"PQ_SIGNATURE_FORK": original + 1})
    )
    assert result["status"] == "failed"
    assert CHAIN.PQ_SIGNATURE_FORK == original


def test_expected_error_does_not_end_scenario():
    if not engine.feature_available("revocation"):
        pytest.skip("revocation code is not present on this branch")
    spec = {
        "id": "expected-error-continues",
        "title": "expected errors do not stop later steps",
        "steps": [
            {"action": "identity.create", "id": "alice"},
            {
                "action": "revocation.build",
                "grant_transaction_id": "bad grant id",
                "expect_error": "grant_transaction_id is invalid",
            },
            {"action": "assert.equal", "actual": "$height", "expected": 0},
        ],
    }
    result = asyncio.run(engine.run_scenario(spec))
    assert result["status"] == "passed", result.get("error")
    assert len(result["steps"]) == 3


def test_unknown_action_is_rejected():
    spec = {
        "id": "broken",
        "title": "broken",
        "steps": [{"action": "does.not.exist"}],
    }
    with pytest.raises(engine.ScenarioError):
        engine.validate_scenario(spec)


def test_expected_error_step_is_recorded():
    spec = {
        "id": "expected-error",
        "title": "expected error",
        "steps": [
            {
                "action": "identity.create",
                "expect_error": "identity.create requires id",
            }
        ],
    }
    result = asyncio.run(engine.run_scenario(spec))
    assert result["status"] == "passed"
    assert result["steps"][0]["status"] == "expected_error"


def test_unexpected_error_step_fails():
    spec = {
        "id": "unexpected-error",
        "title": "unexpected error",
        "steps": [{"action": "identity.create"}],
    }
    result = asyncio.run(engine.run_scenario(spec))
    assert result["status"] == "failed"
    assert "requires id" in result["error"]
