import pytest

from yadacoin.core.chain import CHAIN


@pytest.fixture(autouse=True)
def restore_forks():
    CHAIN.reset_fork_overrides()
    yield
    CHAIN.reset_fork_overrides()


def test_overrides_refused_off_regnet():
    with pytest.raises(ValueError, match="only allowed on regnet"):
        CHAIN.apply_fork_overrides({"KEL_MULTI_ROTATION_FORK": 5}, "mainnet")
    with pytest.raises(ValueError, match="only allowed on regnet"):
        CHAIN.apply_fork_overrides({"KEL_MULTI_ROTATION_FORK": 5}, "testnet")
    assert CHAIN.KEL_MULTI_ROTATION_FORK == 627000


def test_unknown_fork_name_rejected():
    with pytest.raises(ValueError, match="unknown fork constant"):
        CHAIN.apply_fork_overrides({"NOT_A_FORK": 5}, "regnet")


@pytest.mark.parametrize("value", [-1, True, "5", 1.5])
def test_invalid_values_rejected(value):
    with pytest.raises(ValueError):
        CHAIN.apply_fork_overrides({"KEL_MULTI_ROTATION_FORK": value}, "regnet")
    assert CHAIN.KEL_MULTI_ROTATION_FORK == 627000


def test_apply_and_reset_round_trip():
    applied = CHAIN.apply_fork_overrides(
        {"KEL_MULTI_ROTATION_FORK": 12, "KEL_PROTOCOL_REVERIFY_FORK": 34}, "regnet"
    )
    assert applied == {"KEL_MULTI_ROTATION_FORK": 12, "KEL_PROTOCOL_REVERIFY_FORK": 34}
    assert CHAIN.multi_rotation_fork_active(12)
    assert not CHAIN.multi_rotation_fork_active(11)
    CHAIN.reset_fork_overrides()
    assert CHAIN.KEL_MULTI_ROTATION_FORK == 627000
    assert CHAIN.KEL_PROTOCOL_REVERIFY_FORK == 605075


def test_pq_ordering_violation_is_rolled_back():
    before = CHAIN.PQ_SIGNATURE_FORK
    with pytest.raises(ValueError, match="at or after"):
        CHAIN.apply_fork_overrides(
            {"PQ_COMMITMENT_FORK": 100, "PQ_SIGNATURE_FORK": 50}, "regnet"
        )
    assert CHAIN.PQ_SIGNATURE_FORK == before
    assert CHAIN.PQ_COMMITMENT_FORK == 627000


def test_env_loader(monkeypatch):
    monkeypatch.delenv(CHAIN.FORK_OVERRIDE_ENV, raising=False)
    assert CHAIN.load_env_fork_overrides("regnet") == {}
    monkeypatch.setenv(CHAIN.FORK_OVERRIDE_ENV, '{"TOKEN_OPERATIONS_FORK": 7}')
    assert CHAIN.load_env_fork_overrides("regnet") == {"TOKEN_OPERATIONS_FORK": 7}
    assert CHAIN.TOKEN_OPERATIONS_FORK == 7
    with pytest.raises(ValueError, match="only allowed on regnet"):
        CHAIN.load_env_fork_overrides("mainnet")


def test_ml_kem_fork_gate():
    assert CHAIN.ml_kem_fork_active(CHAIN.ML_KEM_FORK)
    assert not CHAIN.ml_kem_fork_active(CHAIN.ML_KEM_FORK - 1)
    assert not CHAIN.ml_kem_fork_active(None)
    assert not CHAIN.ml_kem_fork_active("bad")


def test_all_fork_constants_are_listed():
    names = CHAIN.fork_constant_names()
    for expected in (
        "KEL_BRANCH_ANNOUNCEMENT_FORK",
        "KEL_MULTI_ROTATION_FORK",
        "KEL_ROTATION_PAIR_REMOVAL_FORK",
        "KEL_PROTOCOL_REVERIFY_FORK",
        "TOKEN_OPERATIONS_FORK",
        "PQ_COMMITMENT_FORK",
        "PQ_SIGNATURE_FORK",
        "ML_KEM_FORK",
    ):
        assert expected in names


def test_regnet_config_override_loads(monkeypatch):
    original = CHAIN.DYNAMIC_NODES_COLLATERAL_AMOUNT
    monkeypatch.setenv(
        "YADA_REGNET_CONFIG_OVERRIDES",
        '{"DYNAMIC_NODES_COLLATERAL_AMOUNT": 0.5}',
    )
    try:
        applied = CHAIN.load_env_regnet_config_overrides("regnet")
        assert applied == {"DYNAMIC_NODES_COLLATERAL_AMOUNT": 0.5}
        assert CHAIN.DYNAMIC_NODES_COLLATERAL_AMOUNT == 0.5
        assert CHAIN.load_env_regnet_config_overrides("mainnet") == {}
    finally:
        CHAIN.DYNAMIC_NODES_COLLATERAL_AMOUNT = original


@pytest.mark.parametrize(
    "payload",
    [
        '{"NOT_ALLOWED": 1}',
        '{"DYNAMIC_NODES_COLLATERAL_AMOUNT": true}',
        '{"DYNAMIC_NODES_COLLATERAL_AMOUNT": "1"}',
        '{"DYNAMIC_NODES_COLLATERAL_AMOUNT": -1}',
    ],
)
def test_regnet_config_override_rejects_invalid(monkeypatch, payload):
    monkeypatch.setenv("YADA_REGNET_CONFIG_OVERRIDES", payload)
    with pytest.raises(ValueError):
        CHAIN.load_env_regnet_config_overrides("regnet")
