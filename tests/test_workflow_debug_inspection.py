from __future__ import annotations

import hashlib
import os
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows import debug_inspection as debug_inspection_module
from codex_bridge.workflows import debug_jq_preview as debug_jq_preview_module
from codex_bridge.workflows import debug_runtime as debug_runtime_module
from codex_bridge.workflows.contracts import parse_strict_json
from codex_bridge.workflows.debug_inspection import (
    DebugInspectionAccessDenied,
    DebugInspectionConflict,
    DebugInspectionDatabaseMissing,
    DebugInspectionStorageUnavailable,
    DebugInspectionStore,
    _identity_sha256,
    _snapshot_record,
    inspect_paused_debug_visit,
    record_pre_inspection_snapshot,
)
from codex_bridge.workflows.debug_jq_preview import (
    JqPreviewResult,
    preview_debug_snapshot,
    preview_paused_debug_visit,
)
from codex_bridge.workflows.debug_runtime import (
    WorkflowDebugBoundary,
    open_debug_boundary_if_enabled,
)
from codex_bridge.workflows.debug_session_store import DebugSessionStore
from codex_bridge.workflows.execution_checkpoints import (
    ExecutionCheckpointRunBinding,
    ExecutionCheckpointStore,
    VersionedControlPayload,
)

_ROOT_ID = "r4-d-inspect-root"
_CHILD_ID = "r4-d-inspect-child"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _binding(
    workflow_id: str = _ROOT_ID, *, run_id: str | None = None
) -> ExecutionCheckpointRunBinding:
    actual_run_id = "run-" + _digest(workflow_id)[:32] if run_id is None else run_id
    return ExecutionCheckpointRunBinding(
        run_id=actual_run_id,
        workflow_id=workflow_id,
        execution_id=actual_run_id,
        definition_id="33333333-3333-4333-8333-333333333333",
        definition_revision=4,
        source_sha256=_digest("source"),
        contract_sha256=_digest("contract"),
        binding_digest=_digest("binding-" + actual_run_id),
        normalized_input_sha256=_digest("input-" + actual_run_id),
    )


def _payload(
    *,
    node_pointer: str = "/do/0/agent",
    task_identity: str = "do[0].agent",
    iteration_vector: list[int] | None = None,
    ordinal: int = 1,
    scope: str = "do",
) -> dict[str, Any]:
    return {
        "task_identity": task_identity,
        "operation": "call",
        "node_pointer": node_pointer,
        "iteration_vector": [] if iteration_vector is None else iteration_vector,
        "ordinal": ordinal,
        "scope": scope,
        "control_version": 1,
        "effective_input": {"value": 2, "items": list(range(101))},
        "variables": {
            "scope": {
                "count": 3,
                "password": "never-return-this",
                "environment": {"OPENAI_API_KEY": "never-return-this-either"},
            },
            "context": {"prior": "kept"},
            "input": {"value": 2},
            "phases": {"operation": {"count": 3, "secret_token": "masked", "input": {"value": 2}}},
        },
        "control": {
            "state": "before_action",
            "scope": scope,
            "node_pointer": node_pointer,
            "task_ordinal": ordinal,
        },
    }


def _new_store(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    *,
    target_workflow_id: str,
) -> DebugSessionStore:
    run_directory.mkdir(parents=True, exist_ok=True)
    return DebugSessionStore.initialize_new_database(
        run_directory,
        binding,
        target_workflow_id=target_workflow_id,
    )


def _record_paused(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    payload: dict[str, Any],
    *,
    target_workflow_id: str,
) -> tuple[DebugSessionStore, str, int]:
    store = _new_store(run_directory, binding, target_workflow_id=target_workflow_id)
    store.add_breakpoint(payload["node_pointer"], expected_revision=0)
    invocation = debug_runtime_module._node_invocation_identity(binding, payload)
    plan = store.prepare_boundary_visit(invocation)
    assert plan.capture_snapshot
    record_pre_inspection_snapshot(
        run_directory,
        binding,
        target_workflow_id=target_workflow_id,
        visit_key=plan.visit_key,
        identity_sha256=plan.identity_sha256,
        session_revision=plan.recorded_revision,
        invocation=invocation,
        payload=payload,
    )
    visit = store.record_boundary_visit(invocation, expected_revision=plan.expected_revision)
    assert visit.should_pause
    return store, visit.visit_key, visit.session_revision


def _run_one_debug_boundary(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    payload: dict[str, Any],
    *,
    target_workflow_id: str,
    checkpoint_invocation_domain: str | None = None,
) -> tuple[str, int, list[Any]]:
    store = _new_store(run_directory, binding, target_workflow_id=target_workflow_id)
    store.add_breakpoint(payload["node_pointer"], expected_revision=0)
    snapshots: list[Any] = []
    receive_count = 0

    def recv(*, topic: str, timeout_seconds: float) -> Any:
        nonlocal receive_count
        receive_count += 1
        assert topic.startswith("codexbridge.debug.boundary.v1:")
        if receive_count == 1:
            return None
        session = store.read_session()
        assert session.state == "PAUSED"
        assert session.current_visit_key is not None
        inspection = inspect_paused_debug_visit(
            run_directory,
            binding,
            target_workflow_id=target_workflow_id,
            visit_key=session.current_visit_key,
            expected_revision=session.revision,
        )
        snapshots.append(inspection)
        command = store.record_permission_command(
            session.current_visit_key,
            "CONTINUE",
            expected_revision=session.revision,
            idempotency_key="r4-d-test-command",
        )
        return parse_strict_json(command.payload_json)

    boundary = WorkflowDebugBoundary(
        store,
        binding,
        target_workflow_id=target_workflow_id,
        recv=recv,
        checkpoint_invocation_domain=checkpoint_invocation_domain,
    )
    boundary.before_node(payload)
    session = store.read_session()
    assert session.current_visit_key is not None
    return session.current_visit_key, session.revision - 1, snapshots


def test_interpreter_pre_snapshot_preserves_effective_input_variables_and_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding = _binding()
    payload = _payload()
    store = _new_store(tmp_path, binding, target_workflow_id=binding.workflow_id)
    store.add_breakpoint(payload["node_pointer"], expected_revision=0)
    captured: list[dict[str, Any]] = []
    inspection_values: list[Any] = []
    receive_count = 0

    def recv(*, topic: str, timeout_seconds: float) -> Any:
        nonlocal receive_count
        receive_count += 1
        if receive_count == 1:
            return None
        session = store.read_session()
        assert session.current_visit_key is not None
        inspection_values.append(
            inspect_paused_debug_visit(
                tmp_path,
                binding,
                target_workflow_id=binding.workflow_id,
                visit_key=session.current_visit_key,
                expected_revision=session.revision,
            )
        )
        command = store.record_permission_command(
            session.current_visit_key,
            "CONTINUE",
            expected_revision=session.revision,
            idempotency_key="r4-d-interpreter-test",
        )
        return parse_strict_json(command.payload_json)

    boundary = WorkflowDebugBoundary(
        store, binding, target_workflow_id=binding.workflow_id, recv=recv
    )

    def hook(pre_payload: Any) -> None:
        captured.append(dict(pre_payload))
        boundary.before_node(pre_payload)

    definition = {
        "document": {"dsl": "1.0.3", "namespace": "test", "name": "debug", "version": "1.0.0"},
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"agent": {"call": "codexbridge-agent", "with": {}}}],
    }
    from codex_bridge.workflows import interpreter as interpreter_module
    from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
    from codex_bridge.workflows.interpreter import Interpreter

    monkeypatch.setattr(interpreter_module, "validate_agent_wire", lambda *_args: object())
    contract = compile_contract(
        {
            "contract_version": 1,
            "input_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "additionalProperties": True,
            },
            "output_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "additionalProperties": True,
            },
            "variables": [],
        }
    )
    Interpreter(
        definition,
        _strict_contract_override=contract,
        _d6_agent_action_handler=lambda *_args: {"accepted": True},
        _allow_d6_calls=True,
        debug_boundary_hook=hook,
    ).run({"value": 2})
    assert len(captured) == 1
    assert len(inspection_values) == 1
    inspection = inspection_values[0]
    assert inspection.available
    assert inspection.snapshot is not None
    data = inspection.snapshot.data
    actual = captured[0]
    assert data["effective_input"] == actual["effective_input"]
    assert data["variables"] == actual["variables"]
    assert data["control"] == {"version": actual["control_version"], "state": actual["control"]}
    assert data["node_identity"]["node_pointer"] == actual["node_pointer"]
    assert data["node_identity"]["iteration_vector"] == actual["iteration_vector"]
    assert data["variables"]["phases"]["operation"] == actual["variables"]["phases"]["operation"]
    jq_input = preview_debug_snapshot(inspection, "$input")
    assert jq_input.status == "ok"
    assert jq_input.outputs == (data["variables"]["phases"]["operation"]["input"],)


def test_debug_inspection_snapshot_is_write_once_and_restart_idempotent(tmp_path: Path) -> None:
    binding = _binding()
    payload = _payload()
    invocation = debug_runtime_module._node_invocation_identity(binding, payload)
    visit_key = _digest("visit")
    identity_sha = _identity_sha256(invocation)
    record = _snapshot_record(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        identity_sha256=identity_sha,
        session_revision=2,
        invocation=invocation,
        payload=payload,
        checkpoint_invocation_domain=None,
    )
    store = DebugInspectionStore.open_or_initialize(
        tmp_path, binding, target_workflow_id=binding.workflow_id
    )

    def interrupt(stage: str) -> None:
        if stage == "after_snapshot_insert":
            raise RuntimeError("secret payload must not appear")

    with pytest.raises(DebugInspectionStorageUnavailable) as error:
        store.write(record, fault_injector=interrupt)
    assert "secret payload" not in str(error.value)
    reopened = DebugInspectionStore.open_or_initialize(
        tmp_path, binding, target_workflow_id=binding.workflow_id
    )
    with pytest.raises(DebugInspectionDatabaseMissing):
        reopened.read(visit_key)
    assert reopened.write(record)
    assert not reopened.write(record)
    assert reopened.read(visit_key) == record

    changed = _snapshot_record(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        identity_sha256=identity_sha,
        session_revision=2,
        invocation=invocation,
        payload={**payload, "effective_input": {"value": "changed"}},
        checkpoint_invocation_domain=None,
    )
    with pytest.raises(DebugInspectionConflict):
        reopened.write(changed)


def test_inspection_store_reparse_guard_preserves_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding = _binding()
    database = tmp_path / "debug_inspection.sqlite"
    sentinel = b"existing run asset"
    database.write_bytes(sentinel)
    original_guard = debug_inspection_module._is_symlink_or_junction

    def report_reparse_point(path: Path) -> bool:
        return path == database or original_guard(path)

    monkeypatch.setattr(debug_inspection_module, "_is_symlink_or_junction", report_reparse_point)
    with pytest.raises(DebugInspectionStorageUnavailable):
        DebugInspectionStore.open_or_initialize(
            tmp_path,
            binding,
            target_workflow_id=binding.workflow_id,
        )
    assert database.read_bytes() == sentinel


def test_inspect_refuses_wrong_binding_target_visit_and_resumed_session(tmp_path: Path) -> None:
    binding = _binding()
    payload = _payload()
    store, visit_key, revision = _record_paused(
        tmp_path, binding, payload, target_workflow_id=binding.workflow_id
    )
    result = inspect_paused_debug_visit(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        expected_revision=revision,
    )
    assert result.available
    with pytest.raises(DebugInspectionAccessDenied):
        inspect_paused_debug_visit(
            tmp_path,
            replace(binding, source_sha256=_digest("wrong")),
            target_workflow_id=binding.workflow_id,
            visit_key=visit_key,
            expected_revision=revision,
        )
    with pytest.raises(DebugInspectionAccessDenied):
        inspect_paused_debug_visit(
            tmp_path,
            binding,
            target_workflow_id="other-target",
            visit_key=visit_key,
            expected_revision=revision,
        )
    with pytest.raises(DebugInspectionAccessDenied):
        inspect_paused_debug_visit(
            tmp_path,
            binding,
            target_workflow_id=binding.workflow_id,
            visit_key=_digest("other-visit"),
            expected_revision=revision,
        )
    store.close(expected_revision=revision)
    with pytest.raises(DebugInspectionAccessDenied):
        inspect_paused_debug_visit(
            tmp_path,
            binding,
            target_workflow_id=binding.workflow_id,
            visit_key=visit_key,
            expected_revision=revision,
        )


def test_inspection_redacts_secrets_and_environment_values(tmp_path: Path) -> None:
    binding = _binding()
    _, _, snapshots = _run_one_debug_boundary(
        tmp_path,
        binding,
        _payload(),
        target_workflow_id=binding.workflow_id,
    )
    assert snapshots
    inspection = snapshots[0]
    assert inspection.available
    assert inspection.snapshot is not None
    data = inspection.snapshot.data
    assert data["variables"]["scope"]["password"] == "[REDACTED]"
    assert data["variables"]["scope"]["environment"] == "[REDACTED]"
    assert data["variables"]["phases"]["operation"]["secret_token"] == "[REDACTED]"
    encoded = inspection.snapshot._payload_json
    assert "never-return-this" not in encoded
    assert "OPENAI_API_KEY" not in encoded


def test_snapshot_limits_return_safe_unavailable_reason(tmp_path: Path) -> None:
    binding = _binding()
    payload = _payload()
    payload["variables"]["scope"]["huge"] = "x" * 70_000
    _, visit_key, revision = _record_paused(
        tmp_path, binding, payload, target_workflow_id=binding.workflow_id
    )
    result = inspect_paused_debug_visit(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        expected_revision=revision,
    )
    assert not result.available
    assert result.unavailable_reason == "snapshot_limit_exceeded"


def test_snapshot_array_limit_returns_safe_unavailable_reason(tmp_path: Path) -> None:
    binding = _binding()
    payload = _payload()
    payload["variables"]["scope"]["huge"] = list(range(1_001))
    _, visit_key, revision = _record_paused(
        tmp_path, binding, payload, target_workflow_id=binding.workflow_id
    )
    result = inspect_paused_debug_visit(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        expected_revision=revision,
    )
    assert not result.available
    assert result.unavailable_reason == "snapshot_limit_exceeded"


def test_snapshot_depth_limit_returns_safe_unavailable_reason(tmp_path: Path) -> None:
    binding = _binding()
    payload = _payload()
    deep: dict[str, Any] = {"end": True}
    for index in range(33):
        deep = {f"level_{index}": deep}
    payload["variables"]["scope"]["deep"] = deep
    _, visit_key, revision = _record_paused(
        tmp_path, binding, payload, target_workflow_id=binding.workflow_id
    )
    result = inspect_paused_debug_visit(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        expected_revision=revision,
    )
    assert not result.available
    assert result.unavailable_reason == "snapshot_limit_exceeded"


def test_unavailable_snapshot_rechecks_concurrent_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding = _binding()
    payload = _payload()
    payload["variables"]["scope"]["large"] = "x" * 70_000
    store, visit_key, revision = _record_paused(
        tmp_path, binding, payload, target_workflow_id=binding.workflow_id
    )
    assert (
        DebugInspectionStore.open_read_only(
            tmp_path, binding, target_workflow_id=binding.workflow_id
        )
        .read(visit_key)
        .status
        == "unavailable"
    )
    original_read = DebugInspectionStore.read

    def close_after_read(current_store: DebugInspectionStore, current_visit: str) -> Any:
        value = original_read(current_store, current_visit)
        store.close(expected_revision=revision)
        return value

    monkeypatch.setattr(DebugInspectionStore, "read", close_after_read)
    with pytest.raises(DebugInspectionAccessDenied):
        inspect_paused_debug_visit(
            tmp_path,
            binding,
            target_workflow_id=binding.workflow_id,
            visit_key=visit_key,
            expected_revision=revision,
        )


def test_jq_error_rechecks_concurrent_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding = _binding()
    store, visit_key, revision = _record_paused(
        tmp_path, binding, _payload(), target_workflow_id=binding.workflow_id
    )

    def close_after_preview(
        _inspection: Any,
        _expression: str,
        *,
        timeout_seconds: float = 2.0,
    ) -> JqPreviewResult:
        store.close(expected_revision=revision)
        return JqPreviewResult("error", (), "syntax_error")

    monkeypatch.setattr(debug_jq_preview_module, "preview_debug_snapshot", close_after_preview)
    result = preview_paused_debug_visit(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        expected_revision=revision,
        expression=".[",
    )
    assert result.error_code == "visit_not_paused"


def test_existing_ped_checkpoint_is_referenced_without_copying_values(tmp_path: Path) -> None:
    binding = _binding()
    payload = _payload()
    checkpoint_store = ExecutionCheckpointStore.initialize_new_database(tmp_path, binding)
    from codex_bridge.workflows.debug_inspection import _checkpoint_identity

    checkpoint_identity = _checkpoint_identity(
        binding, payload, "codexbridge.strict-v2-ped-invocation.v1"
    )
    checkpoint_store.append_pre(
        checkpoint_identity,
        effective_input=payload["effective_input"],
        variables=payload["variables"],
        control=VersionedControlPayload(payload["control_version"], payload["control"]),
        input_origin="EXECUTED",
    )
    _, _, snapshots = _run_one_debug_boundary(
        tmp_path,
        binding,
        payload,
        target_workflow_id=binding.workflow_id,
        checkpoint_invocation_domain="codexbridge.strict-v2-ped-invocation.v1",
    )
    assert snapshots and snapshots[0].available
    assert snapshots[0].snapshot is not None
    with sqlite3.connect(tmp_path / "debug_inspection.sqlite") as connection:
        row = connection.execute(
            "SELECT source_kind, payload_json, checkpoint_sha256 FROM snapshots"
        ).fetchone()
    assert row is not None
    assert row[0] == "checkpoint"
    assert row[1] is None
    assert row[2] == checkpoint_store.get_checkpoint(checkpoint_identity, "PRE").checkpoint_sha256
    assert snapshots[0].snapshot.data["effective_input"] == payload["effective_input"]


def test_for_while_switch_and_child_snapshot_identities_remain_separate(tmp_path: Path) -> None:
    snapshots = []
    cases = [
        ("for", "/do/0/loop/do/0/body", "do[0].loop.body", [0], 1, _binding()),
        ("while", "/do/1/loop/do/0/body", "do[1].loop.body", [1], 2, _binding()),
        ("switch", "/do/2/case/0/task", "do[2].case[0].task", [], 3, _binding()),
    ]
    for name, pointer, task, vector, ordinal, binding in cases:
        directory = tmp_path / f"root-{name}"
        _, _, captured = _run_one_debug_boundary(
            directory,
            binding,
            _payload(
                node_pointer=pointer,
                task_identity=task,
                iteration_vector=vector,
                ordinal=ordinal,
                scope=name,
            ),
            target_workflow_id=binding.workflow_id,
        )
        snapshots.append(captured[0].snapshot)

    child_binding = _binding(run_id="run-r4-d-child")
    _, _, child_capture = _run_one_debug_boundary(
        tmp_path / "child",
        child_binding,
        _payload(
            node_pointer="/do/0/child/0",
            task_identity="do[0].child[0]",
            ordinal=1,
            scope="child",
        ),
        target_workflow_id=_CHILD_ID,
    )
    child_snapshot = child_capture[0].snapshot
    assert child_snapshot is not None
    assert child_snapshot.run_id == child_binding.run_id
    assert child_snapshot.target_workflow_id == _CHILD_ID
    assert len({snapshot.visit_key for snapshot in snapshots if snapshot is not None}) == 3
    assert all(snapshot is not None for snapshot in snapshots)


def test_jq_preview_uses_pre_phase_bindings_and_bounds_errors(tmp_path: Path) -> None:
    binding = _binding()
    payload = _payload()
    store, visit_key, revision = _record_paused(
        tmp_path, binding, payload, target_workflow_id=binding.workflow_id
    )
    inspection = inspect_paused_debug_visit(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        expected_revision=revision,
    )
    result = preview_debug_snapshot(inspection, ".value + $count")
    assert result.status == "ok"
    assert result.outputs == (5,)
    assert result.input_binding == "effective_input"
    assert result.variables_binding == "variables.phases.operation"
    assert (
        preview_debug_snapshot(inspection, ".[", timeout_seconds=2.0).error_code == "syntax_error"
    )
    assert preview_debug_snapshot(inspection, "env").error_code == "expression_unsafe"
    assert preview_debug_snapshot(inspection, "$ENV").error_code == "expression_unsafe"
    assert preview_debug_snapshot(inspection, r'"\(env)"').error_code == "expression_unsafe"
    assert preview_debug_snapshot(inspection, r'"\($ENV)"').error_code == "expression_unsafe"
    assert (
        preview_debug_snapshot(
            inspection, r'"\(if .value == 2 then "\($ENV)" else "" end)"'
        ).error_code
        == "expression_unsafe"
    )
    assert preview_debug_snapshot(inspection, '"env $ENV"').outputs == ("env $ENV",)
    assert preview_debug_snapshot(inspection, r'"\\(env) \\($ENV)"').outputs == (r"\(env) \($ENV)",)
    assert preview_debug_snapshot(inspection, ".items[]").error_code == "output_limit_exceeded"
    assert (
        preview_debug_snapshot(inspection, 'error("private message")').error_code
        == "evaluation_error"
    )
    assert preview_debug_snapshot(inspection, "x" * 4_097).error_code == "expression_limit_exceeded"
    assert (
        preview_debug_snapshot(inspection, ".value", timeout_seconds=0.001).error_code == "timeout"
    )

    still_paused = preview_paused_debug_visit(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        expected_revision=revision,
        expression=".value",
    )
    assert still_paused.status == "ok"
    session = store.read_session()
    store.record_permission_command(
        visit_key,
        "CONTINUE",
        expected_revision=session.revision,
        idempotency_key="r4-d-preview-resume",
    )
    resumed = preview_paused_debug_visit(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit_key,
        expected_revision=revision,
        expression=".value",
    )
    assert resumed.error_code == "visit_not_paused"
    assert store.read_session().state == "PERMIT_RECORDED"


def test_jq_preview_worker_environment_excludes_user_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("R4_D_PREVIEW_SECRET", "must-not-be-inherited")
    environment = debug_jq_preview_module._preview_child_environment()
    assert environment["PATH"] == os.defpath
    assert "R4_D_PREVIEW_SECRET" not in environment
    assert set(environment) <= {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}


def test_non_debug_boundary_creates_no_inspection_store(tmp_path: Path) -> None:
    binding = _binding()
    assert (
        open_debug_boundary_if_enabled(
            tmp_path,
            binding,
            target_workflow_id=binding.workflow_id,
            current_workflow_id=binding.workflow_id,
        )
        is None
    )
    assert not (tmp_path / "debug_inspection.sqlite").exists()
    assert not (tmp_path / "debug_session.sqlite").exists()
