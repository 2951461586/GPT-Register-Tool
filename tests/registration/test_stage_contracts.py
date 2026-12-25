"""D9: explicit per-stage input/output contracts for the registration workflow."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from sms_tool.registration.handlers import RegistrationEmailWorkflow
from sms_tool.registration.runtime import RegistrationRuntimeState
from sms_tool.registration.stage_contracts import (
    PRODUCTION_STAGE_ORDER,
    STAGE_CONTRACTS,
    STAGE_FIELD_SPECS,
    STAGE_MODULES,
    contract_for,
)
from sms_tool.registration.stage_runner import RegistrationStageRunner
from sms_tool.registration.state import RegistrationState, RegistrationStateMachine


def _runtime_fields() -> set[str]:
    state = RegistrationRuntimeState()
    names: set[str] = set()
    for group in ("resources", "identity", "auth", "otp", "account", "outcome", "stage_local"):
        names.update(vars(getattr(state, group)).keys())
    return names


def test_every_production_stage_declares_a_contract_with_existing_fields():
    fields = _runtime_fields()
    for state in PRODUCTION_STAGE_ORDER:
        contract = STAGE_CONTRACTS[state]
        assert contract.reads, state
        assert contract.writes, state
        assert set(contract.reads) <= fields, (state, set(contract.reads) - fields)
        assert set(contract.writes) <= fields, (state, set(contract.writes) - fields)


def test_every_declared_state_maps_to_a_real_stage_module():
    for state, module_name in STAGE_MODULES.items():
        assert state in STAGE_CONTRACTS
        assert (Path(__file__).resolve().parents[2] / "sms_tool" / "registration" / f"{module_name}.py").is_file()


def test_stage_module_runtime_attribute_accesses_are_covered_by_its_contracts():
    """A stage module may not grow a runtime field access outside its contracts."""
    root = Path(__file__).resolve().parents[2] / "sms_tool" / "registration"
    covered: dict[str, set[str]] = {}
    for state, module_name in STAGE_MODULES.items():
        reads, writes = STAGE_FIELD_SPECS[state]
        bucket = covered.setdefault(module_name, set())
        bucket.update(reads)
        bucket.update(writes)

    for module_name, fields in covered.items():
        tree = ast.parse((root / f"{module_name}.py").read_text(encoding="utf-8"))
        aliases = {"s", "runtime", "runtime_state"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute) and node.value.attr == "runtime":
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        aliases.add(target.id)
        used: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
                if not node.attr.startswith("_"):
                    used.add(node.attr)
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "runtime"
            ):
                if not node.attr.startswith("_"):
                    used.add(node.attr)
        assert used <= fields, f"{module_name} accesses undeclared runtime fields: {sorted(used - fields)}"


def test_inputs_and_outputs_are_frozen_dataclass_snapshots():
    runtime = RegistrationRuntimeState(username="user@example.test", password="pw")
    inputs = runtime.stage_inputs(RegistrationState.USER_REGISTER)
    outputs = runtime.stage_outputs(RegistrationState.USER_REGISTER)

    assert type(inputs).__name__ == "UserRegisterInputs"
    assert type(outputs).__name__ == "UserRegisterOutputs"
    assert inputs.username == "user@example.test"
    assert inputs.password == "pw"
    assert set(outputs.__slots__) == set(contract_for(RegistrationState.USER_REGISTER).writes)
    with pytest.raises(FrozenInstanceError):
        inputs.username = "other@example.test"  # type: ignore[misc]


def test_runner_records_the_stage_io_around_the_handler():
    runtime = RegistrationRuntimeState(username="before@example.test")
    runner = RegistrationStageRunner(
        runtime, RegistrationStateMachine(lambda *_: None), runtime=runtime, record_stage_io=True
    )
    calls: list[str] = []

    def handler() -> None:
        calls.append("ran")
        runtime.existing_account = True

    runner.run_stage(RegistrationState.USER_REGISTER, handler)

    assert calls == ["ran"]
    io = runner.last_stage_io
    assert io is not None
    assert io.stage is RegistrationState.USER_REGISTER
    assert io.inputs.username == "before@example.test"
    assert io.outputs.existing_account is True


def test_workflow_runner_is_wired_to_the_shared_runtime():
    from unittest.mock import Mock

    workflow = RegistrationEmailWorkflow(RegistrationStateMachine(lambda *_: None), operations=Mock())
    assert workflow.stage_runner.runtime is workflow.runtime
    workflow.runtime.username = "wired@example.test"
    assert workflow.runtime.stage_inputs(RegistrationState.FINALIZE).username == "wired@example.test"


def test_runner_without_runtime_stays_compatible():
    runner = RegistrationStageRunner(object(), RegistrationStateMachine(lambda *_: None))
    value: Any = runner.run_stage(RegistrationState.USER_REGISTER, lambda: "ok")
    assert value == "ok"
    assert runner.last_stage_io is None


def test_single_stage_fields_live_in_stage_local_not_cross_stage_groups():
    runtime = RegistrationRuntimeState()
    stage_local_fields = {
        "signup_dump",
        "signup_lane",
        "reg_response",
        "otp_issued_after",
        "otp_send_dump",
        "oauth_result",
    }
    cross_stage_fields: set[str] = set()
    for group in ("resources", "identity", "auth", "otp", "account", "outcome"):
        cross_stage_fields.update(vars(getattr(runtime, group)).keys())

    assert stage_local_fields <= set(vars(runtime.stage_local))
    assert stage_local_fields.isdisjoint(cross_stage_fields)
    # The flat compatibility view still addresses the same storage.
    runtime.otp_send_dump = {"k": 1}
    assert runtime.stage_local.otp_send_dump == {"k": 1}
    runtime.stage_local.signup_lane = "login"
    assert runtime.signup_lane == "login"
    # Cross-stage fields stayed in their original groups.
    assert hasattr(runtime.otp, "otp_external_url")
    assert hasattr(runtime.account, "access_token")
    assert hasattr(runtime.account, "oauth_refresh_token")
