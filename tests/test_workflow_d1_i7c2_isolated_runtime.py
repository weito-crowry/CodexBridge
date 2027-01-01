from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

import codex_bridge.workflows.service as service_module
import codex_bridge.workflows.worker as worker_module
from codex_bridge.workflows import manager as manager_module
from codex_bridge.workflows import startup_diagnostics as diagnostics_module
from codex_bridge.workflows.codex_job_adapter import CodexJobAdapter
from codex_bridge.workflows.contracts import ContractOutputInvalid, sha256_json
from codex_bridge.workflows.debug_api import WorkflowDebugService
from codex_bridge.workflows.debug_profiles import DebugProfileStore
from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
from codex_bridge.workflows.interpreter import SAFE_CODEX_JOB_PROMPT
from codex_bridge.workflows.manager import (
    WorkflowManagerError,
    WorkflowWorkerManager,
    WorkflowWorkerStatus,
)
from codex_bridge.workflows.service import (
    WorkflowReconciliationRequired,
    WorkflowRequestConflict,
    WorkflowService,
    WorkflowServiceUnavailable,
    _find_workflow,
    _inspect_run,
)
from codex_bridge.workflows.strict_definition_repository import StrictWorkflowDefinitionRepository
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_executor import _execution_checkpoint_binding
from codex_bridge.workflows.strict_manifest import StrictWorkflowSnapshotVerifier
from codex_bridge.workflows.strict_output import (
    DerivedOutputBindingMismatch,
    validate_strict_workflow_output,
)
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from tests.test_workflow_d1_i7b_variable_runtime import _contract, _reserved_adapter, _source
from tests.test_workflow_recovery_analyzer import _logical_snapshot


def _prepared_definition(
    state_root: Path,
    *,
    output: str = "${ {} }",
    tasks: list[dict[str, Any]] | None = None,
) -> tuple[StrictWorkflowDefinitionStore, Any, dict[str, Any]]:
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    contract = _contract()
    input_schema = contract["input_schema"]
    assert isinstance(input_schema, dict)
    input_schema["properties"] = {"value": {"type": "integer"}}
    revision = definitions.create(
        mutation_request_id="i7c2-definition-create-0001",
        source_yaml=_source(tasks, output=output),
        max_live_codex_jobs=1,
        contract=contract,
    )
    return definitions, revision, contract


def _strict_projection_fixture(
    tmp_path: Path,
    *,
    include_startup: bool,
) -> tuple[Any, Path, str, Any, WorkflowWorkerStatus]:
    adapter, run_dir = _reserved_adapter(tmp_path, output="${ {} }")
    workflow_id = str(adapter.checkpoint_identity["workflow_id"])
    row = _find_workflow(run_dir.parent, workflow_id)
    assert row is not None
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "running", "exit_code": None, "error_code": None}),
        encoding="utf-8",
    )
    if include_startup:
        (run_dir / "start-worker.json").write_text(
            json.dumps(
                {
                    "mode": "start",
                    "pid": 25371,
                    "run_dir": str(run_dir),
                    "workflow_id": workflow_id,
                    "creation_time_100ns": 123456,
                    "image_path": "worker.exe",
                }
            ),
            encoding="utf-8",
        )
    worker_status = WorkflowWorkerStatus(
        run_id=run_dir.name,
        state="running",
        pid=43210,
        returncode=None,
    )
    return adapter, run_dir, workflow_id, row, worker_status


def _write_projection_dbos_rows(run_dir: Path, rows: list[tuple[str, str]]) -> None:
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT NOT NULL, status TEXT NOT NULL)"
        )
        connection.executemany("INSERT INTO workflow_status VALUES (?, ?)", rows)


def _inspect_strict_projection(
    run_dir: Path,
    row: Any,
    worker_status: WorkflowWorkerStatus | None,
):
    return _inspect_run(
        run_dir.parent,
        row,
        allowed_roots=(str(run_dir.parent.parent / "workspace"),),
        worker_status=worker_status,
    )


def _write_success_terminal(adapter: Any, run_dir: Path, workflow_id: str) -> None:
    (run_dir / "strict-terminal.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "status": "succeeded",
                "reason_code": None,
                "run_id": run_dir.name,
                "workflow_id": workflow_id,
                "binding_identity": adapter.checkpoint_identity,
                "result": {},
            }
        ),
        encoding="utf-8",
    )


def _manager(state_root: Path, workspace: Path, *, enabled: bool) -> WorkflowWorkerManager:
    return WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace.resolve()),),
        python_executable=sys.executable,
        frozen=False,
        graceful_shutdown_seconds=0.5,
        enable_isolated_strict_runtime=enabled,
    )


@pytest.mark.asyncio
async def test_default_strict_admission_stays_disabled_without_allocating_a_run(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _definitions, revision, _contract_value = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=False)
    service = WorkflowService(manager, codex_bridge_port=18001)

    with pytest.raises(WorkflowServiceUnavailable):
        await service.start_saved_workflow(
            repository=StrictWorkflowDefinitionRepository(state_root),
            definition_id=revision.definition_id,
            revision=revision.revision,
            client_request_id="i7c2-disabled-request-01",
            input_data={"value": 1},
            workspace_root=str(workspace.resolve()),
        )

    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        count = connection.execute("SELECT COUNT(*) FROM workflow_requests").fetchone()[0]
    assert count == 0
    assert not tuple(state_root.glob("run-*"))


@pytest.mark.asyncio
async def test_enabled_strict_admission_does_not_prepare_missing_request_storage(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    revision = definitions.create(
        mutation_request_id="i7c2-unprepared-definition-001",
        source_yaml=_source(),
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )

    with pytest.raises(WorkflowServiceUnavailable):
        await service.start_saved_workflow(
            repository=StrictWorkflowDefinitionRepository(state_root),
            definition_id=revision.definition_id,
            revision=revision.revision,
            client_request_id="i7c2-unprepared-request-001",
            input_data={},
            workspace_root=str(workspace.resolve()),
        )

    assert not (state_root / "requests.sqlite").exists()
    assert not tuple(state_root.glob("run-*"))
    assert manager.get_status("run-0123456789abcdef0123456789abcdef") is None
    await manager.shutdown()


@pytest.mark.asyncio
async def test_codex_job_admission_stays_disabled_without_internal_job_opt_in(
    tmp_path: Path,
) -> None:
    adapter, existing_run = _reserved_adapter(
        tmp_path,
        tasks=[
            {
                "calculate": {
                    "call": "codex-job",
                    "with": {"prompt": SAFE_CODEX_JOB_PROMPT},
                }
            }
        ],
        output="${ {} }",
    )
    manifest = adapter._verified_manifest
    assert manifest is not None
    state_root = existing_run.parent
    workspace = existing_run.parent.parent / "workspace"
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    with pytest.raises(WorkflowServiceUnavailable):
        await service.start_saved_workflow(
            repository=StrictWorkflowDefinitionRepository(state_root),
            definition_id=manifest.definition_id,
            revision=manifest.definition_revision,
            client_request_id="i7c2-codex-job-gate-001",
            input_data={},
            workspace_root=manifest.workspace_root,
        )

    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        stored_request_ids = {
            str(row[0])
            for row in connection.execute("SELECT client_request_id FROM workflow_requests")
        }
    assert "i7c2-codex-job-gate-001" not in stored_request_ids
    assert tuple(state_root.glob("run-*")) == (existing_run,)
    await manager.shutdown()


@pytest.mark.asyncio
async def test_manager_rejects_disabled_invalid_snapshot_and_workspace_before_spawn(
    tmp_path: Path,
) -> None:
    adapter, run_dir = _reserved_adapter(tmp_path)
    workspace = run_dir.parent.parent / "workspace"
    alternate_workspace = run_dir.parent.parent / "alternate-workspace"
    alternate_workspace.mkdir()
    state_root = run_dir.parent

    disabled_manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace.resolve()),),
        python_executable=sys.executable,
        frozen=False,
        graceful_shutdown_seconds=0.5,
    )
    with pytest.raises(WorkflowManagerError):
        await disabled_manager.start_worker(
            run_dir,
            mode="start",
            workspace_root=workspace,
            strict_runtime=True,
        )
    assert not tuple(run_dir.glob("worker-config-*.json"))
    assert disabled_manager.get_status(run_dir.name) is None
    await disabled_manager.shutdown()

    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace.resolve()), str(alternate_workspace.resolve())),
        python_executable=sys.executable,
        frozen=False,
        graceful_shutdown_seconds=0.5,
        enable_isolated_strict_runtime=True,
    )
    try:
        with pytest.raises(WorkflowManagerError):
            await manager.start_worker(
                run_dir,
                mode="start",
                workspace_root=alternate_workspace,
                max_live_codex_jobs=adapter.max_live_codex_jobs,
                strict_runtime=True,
            )
        assert not tuple(run_dir.glob("worker-config-*.json"))
        assert manager.get_status(run_dir.name) is None

        (run_dir / "input.json").write_text('{"changed":true}', encoding="utf-8")
        with pytest.raises(WorkflowManagerError):
            await manager.start_worker(
                run_dir,
                mode="start",
                workspace_root=workspace,
                max_live_codex_jobs=adapter.max_live_codex_jobs,
                strict_runtime=True,
            )
        assert not tuple(run_dir.glob("worker-config-*.json"))
        assert manager.get_status(run_dir.name) is None
    finally:
        await manager.shutdown()


def test_worker_entry_rejects_strict_run_without_private_runtime_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import worker_entry

    adapter, run_dir = _reserved_adapter(tmp_path)
    manifest = adapter._verified_manifest
    assert manifest is not None
    config_path = run_dir / "worker-config-legacy.json"
    _write = {
        "version": 1,
        "mode": "start",
        "workspace_root": manifest.workspace_root,
        "allowed_roots": [manifest.workspace_root],
        "shutdown_file": f"worker-shutdown-{'a' * 32}.request",
    }
    config_path.write_text(json.dumps(_write), encoding="utf-8")
    monkeypatch.setattr(
        worker_entry,
        "missing_workflow_dependencies",
        lambda: pytest.fail("dependency import gate ran before strict config rejection"),
    )

    assert (
        worker_entry.main(
            [
                "--mode",
                "start",
                "--run-dir",
                str(run_dir),
                "--config",
                str(config_path),
            ]
        )
        == 2
    )
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 2, "error_code": "invalid_config"}
    assert not (run_dir / "start-worker.json").exists()
    assert not (run_dir / "start-worker-identity.json").exists()


@pytest.mark.asyncio
async def test_committed_reservation_is_preserved_when_failure_prevents_worker_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _definitions, revision, _contract_value = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    reserve = service_module._reserve_prepared_strict_run
    committed: list[str] = []

    def reserve_then_lose_ack(*args: Any, **kwargs: Any) -> Any:
        result = reserve(*args, **kwargs)
        committed.append(result.reservation.run_id)
        raise OSError("injected post-commit failure")

    monkeypatch.setattr(service_module, "_reserve_prepared_strict_run", reserve_then_lose_ack)
    with pytest.raises(service_module.WorkflowReconciliationRequired) as caught:
        await service.start_saved_workflow(
            repository=StrictWorkflowDefinitionRepository(state_root),
            definition_id=revision.definition_id,
            revision=revision.revision,
            client_request_id="i7c2-post-reserve-fail-001",
            input_data={"value": 1},
            workspace_root=str(workspace.resolve()),
        )
    assert len(committed) == 1
    assert caught.value.snapshot.run_id == committed[0]
    assert caught.value.snapshot.workflow_id
    assert caught.value.snapshot.status == "needs_reconciliation"
    assert not (state_root / committed[0] / "worker-entry-status.json").exists()
    assert manager.get_status(committed[0]) is None
    await manager.shutdown()


@pytest.mark.asyncio
async def test_worker_launch_failure_returns_verified_reservation_ids_without_reader_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _definitions, revision, _contract_value = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )

    async def fail_worker_start(*_args: Any, **_kwargs: Any) -> Any:
        raise WorkflowManagerError("injected worker launch failure")

    async def fail_snapshot_read(*_args: Any, **_kwargs: Any) -> Any:
        raise WorkflowServiceUnavailable("injected snapshot reader failure")

    monkeypatch.setattr(manager, "start_worker", fail_worker_start)
    monkeypatch.setattr(service, "_snapshot_for_row", fail_snapshot_read)

    with pytest.raises(WorkflowReconciliationRequired) as caught:
        await service.start_saved_workflow(
            repository=StrictWorkflowDefinitionRepository(state_root),
            definition_id=revision.definition_id,
            revision=revision.revision,
            client_request_id="i7c2-worker-launch-fail-01",
            input_data={"value": 1},
            workspace_root=str(workspace.resolve()),
        )

    snapshot = caught.value.snapshot
    assert snapshot.run_id
    assert snapshot.workflow_id
    assert snapshot.status == "needs_reconciliation"
    assert snapshot._strict_metadata is not None
    assert snapshot._strict_metadata.binding_digest == revision.binding_digest
    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        state = connection.execute(
            "SELECT state FROM workflow_requests WHERE client_request_id = ?",
            ("i7c2-worker-launch-fail-01",),
        ).fetchone()[0]
    assert state == "needs_reconciliation"
    assert manager.get_status(snapshot.run_id) is None
    await manager.shutdown()


@pytest.mark.asyncio
async def test_strict_saved_start_failure_uses_startup_diagnostic_without_changing_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _definitions, revision, _contract_value = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    calls: list[str] = []

    async def fail_worker_start(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("start")
        raise WorkflowManagerError("diagnostic secret marker")

    monkeypatch.setattr(manager, "start_worker", fail_worker_start)
    arguments = {
        "repository": StrictWorkflowDefinitionRepository(state_root),
        "definition_id": revision.definition_id,
        "revision": revision.revision,
        "client_request_id": "i206-strict-start-failure-001",
        "input_data": {"value": 1},
        "workspace_root": str(workspace.resolve()),
    }
    try:
        with pytest.raises(WorkflowReconciliationRequired) as caught:
            await service.start_saved_workflow(**arguments)

        snapshot = caught.value.snapshot
        assert snapshot.status == "needs_reconciliation"
        run_dir = state_root / snapshot.run_id
        diagnostic_path = run_dir / "startup-diagnostic.json"
        document = json.loads(diagnostic_path.read_text(encoding="utf-8"))
        assert [(event["stage"], event["phase"]) for event in document["stages"]] == [
            ("request_reserved", "started"),
            ("request_reserved", "completed"),
            ("starting_state_persisted", "started"),
            ("starting_state_persisted", "completed"),
            ("manager_validation", "started"),
        ]
        assert document["failure"] == {
            "stage": "manager_validation",
            "exception_class": "WorkflowManagerError",
            "reason": "exception",
            "at_utc": document["failure"]["at_utc"],
            "worker_config_write_completed": False,
            "worker_spawned": False,
        }
        assert "diagnostic secret marker" not in diagnostic_path.read_text(encoding="utf-8")
        with sqlite3.connect(state_root / "requests.sqlite") as connection:
            state = connection.execute(
                "SELECT state FROM workflow_requests WHERE client_request_id = ?",
                ("i206-strict-start-failure-001",),
            ).fetchone()[0]
        assert state == "needs_reconciliation"

        with pytest.raises(WorkflowReconciliationRequired) as replay:
            await service.start_saved_workflow(**arguments)
        assert replay.value.snapshot.run_id == snapshot.run_id
        assert replay.value.snapshot.status == "needs_reconciliation"
        assert calls == ["start"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_strict_saved_diagnostic_write_failure_keeps_original_start_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _definitions, revision, _contract_value = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )

    async def fail_worker_start(*_args: Any, **_kwargs: Any) -> Any:
        raise WorkflowManagerError("expected launch failure")

    def fail_diagnostic_write(*_args: Any, **_kwargs: Any) -> bool:
        raise OSError("diagnostic persistence failure")

    monkeypatch.setattr(manager, "start_worker", fail_worker_start)
    monkeypatch.setattr(diagnostics_module, "_write_diagnostic_exclusive", fail_diagnostic_write)
    try:
        with pytest.raises(WorkflowReconciliationRequired) as caught:
            await service.start_saved_workflow(
                repository=StrictWorkflowDefinitionRepository(state_root),
                definition_id=revision.definition_id,
                revision=revision.revision,
                client_request_id="i206-strict-diagnostic-write-failure-001",
                input_data={"value": 1},
                workspace_root=str(workspace.resolve()),
            )

        assert caught.value.snapshot.status == "needs_reconciliation"
        assert not (state_root / caught.value.snapshot.run_id / "startup-diagnostic.json").exists()
        with sqlite3.connect(state_root / "requests.sqlite") as connection:
            state = connection.execute(
                "SELECT state FROM workflow_requests WHERE client_request_id = ?",
                ("i206-strict-diagnostic-write-failure-001",),
            ).fetchone()[0]
        assert state == "needs_reconciliation"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_point", "expected_stage", "config_written"),
    [
        ("config", "worker_config_write", False),
        ("spawn", "worker_spawn", True),
    ],
)
async def test_strict_saved_manager_failures_record_config_and_spawn_stages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
    expected_stage: str,
    config_written: bool,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _definitions, revision, _contract_value = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )

    if failure_point == "config":

        def fail_config_write(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("config secret marker")

        monkeypatch.setattr(manager_module, "_write_private_json", fail_config_write)
    else:

        async def fail_spawn(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("spawn secret marker")

        monkeypatch.setattr(manager_module.asyncio, "create_subprocess_exec", fail_spawn)

    try:
        with pytest.raises(WorkflowReconciliationRequired) as caught:
            await service.start_saved_workflow(
                repository=StrictWorkflowDefinitionRepository(state_root),
                definition_id=revision.definition_id,
                revision=revision.revision,
                client_request_id=f"i206-strict-{failure_point}-failure-001",
                input_data={"value": 1},
                workspace_root=str(workspace.resolve()),
            )
        run_dir = state_root / caught.value.snapshot.run_id
        diagnostic_path = run_dir / "startup-diagnostic.json"
        document = json.loads(diagnostic_path.read_text(encoding="utf-8"))
        assert document["failure"]["stage"] == expected_stage
        assert document["failure"]["worker_config_write_completed"] is config_written
        assert document["failure"]["worker_spawned"] is False
        assert "secret marker" not in diagnostic_path.read_text(encoding="utf-8")
        assert caught.value.snapshot.status == "needs_reconciliation"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_strict_saved_readiness_failure_records_spawned_worker_without_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _definitions, revision, _contract_value = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    calls: list[str] = []

    async def record_spawn(*_args: Any, **_kwargs: Any) -> object:
        diagnostic = diagnostics_module.current_startup_diagnostic()
        assert diagnostic is not None
        diagnostic.begin(diagnostics_module.WorkflowStartupStage.WORKER_CONFIG_WRITE)
        diagnostic.complete_if_active(diagnostics_module.WorkflowStartupStage.WORKER_CONFIG_WRITE)
        diagnostic.begin(diagnostics_module.WorkflowStartupStage.WORKER_SPAWN)
        diagnostic.mark_worker_spawned(True)
        diagnostic.complete_if_active(diagnostics_module.WorkflowStartupStage.WORKER_SPAWN)
        calls.append("spawn")
        return object()

    async def fail_readiness(_row: Any, **_kwargs: Any) -> str:
        raise RuntimeError("readiness secret marker")

    monkeypatch.setattr(manager, "start_worker", record_spawn)
    monkeypatch.setattr(service, "_wait_for_worker_start", fail_readiness)
    try:
        with pytest.raises(WorkflowReconciliationRequired) as caught:
            await service.start_saved_workflow(
                repository=StrictWorkflowDefinitionRepository(state_root),
                definition_id=revision.definition_id,
                revision=revision.revision,
                client_request_id="i206-strict-readiness-failure-001",
                input_data={"value": 1},
                workspace_root=str(workspace.resolve()),
            )
        diagnostic_path = state_root / caught.value.snapshot.run_id / "startup-diagnostic.json"
        document = json.loads(diagnostic_path.read_text(encoding="utf-8"))
        assert document["failure"]["stage"] == "worker_readiness_wait"
        assert document["failure"]["exception_class"] == "RuntimeError"
        assert document["failure"]["worker_config_write_completed"] is True
        assert document["failure"]["worker_spawned"] is True
        assert "readiness secret marker" not in diagnostic_path.read_text(encoding="utf-8")
        assert caught.value.snapshot.status == "needs_reconciliation"
        assert calls == ["spawn"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_opted_in_service_runs_reserved_v2_replays_and_worker_recovers(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    definitions, revision, contract = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    arguments = {
        "repository": StrictWorkflowDefinitionRepository(state_root),
        "definition_id": revision.definition_id,
        "revision": revision.revision,
        "client_request_id": "i7c2-isolated-request-0001",
        "input_data": {"value": 1},
        "workspace_root": str(workspace.resolve()),
    }
    try:
        started = await service.start_saved_workflow(**arguments)
        assert started.status in {"starting", "running", "succeeded"}
        assert not (state_root / started.run_id / "startup-diagnostic.json").exists()
        for _ in range(100):
            current = await service.get_workflow(started.workflow_id)
            if current.terminal:
                break
            await asyncio.sleep(0.05)
        assert current.status == "succeeded"
        assert current.worker_state == "completed"
        terminal_message_path = state_root / started.run_id / "terminal-message.json"
        terminal_message_payload = json.loads(terminal_message_path.read_text(encoding="utf-8"))
        assert terminal_message_payload["message"] == "Workflow completed."
        assert current.terminal_message == terminal_message_payload["message"]
        tasks = await service.get_workflow_tasks(started.workflow_id)
        events = await service.get_workflow_task_events(started.workflow_id, after_id=7, limit=10)
        assert tasks["coverage"] == "partial"
        assert tasks["coverage_reason"] == "workflow_not_confirmed"
        assert tasks["counts"]["executions"] == 0
        assert events["events"] == []
        assert events["next_after_id"] == 7
        assert events["coverage_reason"] == "workflow_not_confirmed"
        result_snapshot = await service.get_result(started.workflow_id)
        assert result_snapshot.result == {
            "workflow_id": started.workflow_id,
            "run_id": started.run_id,
            "status": "succeeded",
            "result": {},
            "run_format_version": 2,
            "contract_version": 1,
            "contract_sha256": revision.contract_sha256,
            "binding_digest": revision.binding_digest,
        }
        assert result_snapshot.workflow._strict_metadata is not None
        assert not (state_root / started.run_id / "result.json").exists()

        replayed = await service.start_saved_workflow(**arguments)
        assert replayed.run_id == started.run_id
        assert replayed.workflow_id == started.workflow_id
        assert replayed.status == "succeeded"
        assert replayed.terminal_message == current.terminal_message
        with pytest.raises(WorkflowRequestConflict):
            await service.start_saved_workflow(**{**arguments, "input_data": {"value": 2}})
        definitions.update(
            definition_id=revision.definition_id,
            expected_revision=revision.revision,
            mutation_request_id="i7c2-definition-update-0001",
            source_yaml=_source(output="${ {} }") + "# revision two\n",
            max_live_codex_jobs=1,
            contract=contract,
        )
        with pytest.raises(WorkflowRequestConflict):
            await service.start_saved_workflow(**{**arguments, "revision": 2})
    finally:
        await manager.shutdown()

    # A new worker process attaches to the already completed DBOS workflow;
    # it does not allocate a request, rewrite the manifest, or run legacy OWS.
    run_dir = state_root / started.run_id
    manifest_bytes = (run_dir / "manifest.json").read_bytes()
    recovery_manager = _manager(state_root, workspace, enabled=True)
    try:
        handle = await recovery_manager.start_worker(
            run_dir,
            mode="recover",
            workspace_root=workspace,
            max_live_codex_jobs=1,
            strict_runtime=True,
        )
        recovered = await handle.wait(60)
        assert recovered.state == "completed"
        assert (run_dir / "manifest.json").read_bytes() == manifest_bytes
        assert json.loads((run_dir / "strict-terminal.json").read_text())["status"] == "succeeded"
    finally:
        await recovery_manager.shutdown()
    recovered_snapshot = await service.get_workflow(started.workflow_id)
    assert recovered_snapshot.terminal_message == terminal_message_payload["message"]
    assert json.loads((run_dir / "terminal-message.json").read_text()) == terminal_message_payload


@pytest.mark.asyncio
async def test_derived_to_final_output_passes_worker_inspector_and_preserves_source(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    contract = _contract()
    input_schema = contract["input_schema"]
    output_schema = contract["output_schema"]
    assert isinstance(input_schema, dict)
    assert isinstance(output_schema, dict)
    contract["input_schema"] = {
        **input_schema,
        "properties": {"value": {"type": "integer"}},
        "required": ["value"],
    }
    contract["output_schema"] = {
        **output_schema,
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"],
    }
    contract["variables"] = []
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    revision = definitions.create(
        mutation_request_id="i7c2-derived-output-definition-001",
        source_yaml=_source(
            [
                {"prepare": {"set": "${ . }"}},
                {"summarize": {"set": "${ {answer: .value} }"}},
            ]
        ),
        max_live_codex_jobs=1,
        contract=contract,
    )
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )

    async def wait_terminal(workflow_id: str):
        current = None
        for _ in range(300):
            current = await service.get_workflow(workflow_id)
            if current.terminal:
                return current
            await asyncio.sleep(0.05)
        assert current is not None and current.terminal
        return current

    try:
        source = await service.start_saved_workflow(
            repository=StrictWorkflowDefinitionRepository(state_root),
            definition_id=revision.definition_id,
            revision=revision.revision,
            client_request_id="i7c2-derived-output-source-001",
            input_data={"value": 1},
            workspace_root=str(workspace.resolve()),
        )
        source_snapshot = await wait_terminal(source.workflow_id)
        assert source_snapshot.status == "succeeded"
        assert source_snapshot.terminal is True
        source_run_dir = state_root / source.run_id
        source_result = await service.get_result(source.workflow_id)
        assert source_result.result is not None
        assert source_result.result["result"] == {"answer": 1}

        verified_source = StrictWorkflowSnapshotVerifier(
            state_root, (str(workspace.resolve()),)
        ).verify_reserved(source.run_id)
        assert verified_source._definition is not None
        source_store = ExecutionCheckpointStore.open_read_only(
            source_run_dir,
            _execution_checkpoint_binding(verified_source.manifest),
        )
        records = source_store.list_checkpoints(limit=100)
        prepare_pre = next(
            item
            for item in records
            if item.kind == "PRE" and item.invocation.node_pointer == "/do/0/prepare"
        )
        summarize_pre = next(
            item
            for item in records
            if item.kind == "PRE" and item.invocation.node_pointer == "/do/1/summarize"
        )
        assert prepare_pre.effective_input is not None
        profile_store = DebugProfileStore(state_root, (str(workspace.resolve()),))
        profile = profile_store.save(
            revision.definition_id,
            revision.revision,
            "derived-output-final-profile",
            0,
            "derived-output-final-input-pin-001",
            {
                "action": "pin",
                "address": {
                    "calls": [],
                    "node_pointer": prepare_pre.invocation.node_pointer,
                    "iteration_vector": list(prepare_pre.invocation.iteration_vector),
                    "scope": prepare_pre.invocation.scope,
                    "ordinal": prepare_pre.invocation.ordinal,
                    "kind": "PRE",
                },
                "value": prepare_pre.effective_input.value,
            },
        )

        def invocation_value(invocation: Any) -> dict[str, Any]:
            return {
                **asdict(invocation),
                "iteration_vector": list(invocation.iteration_vector),
            }

        debug = WorkflowDebugService(state_root, (str(workspace.resolve()),))
        final_payload = {
            "workflow_id": source.workflow_id,
            "run_id": source.run_id,
            "profile_id": profile.profile_id,
            "profile_revision": profile.revision,
            "mode": "to",
            "invocation": invocation_value(summarize_pre.invocation),
        }
        preview = debug.request("preview", final_payload)
        assert preview["unresolved"] == []
        final_execution = debug.prepare_derived(
            {
                **final_payload,
                "client_request_id": "i7c2-derived-output-final-plan-001",
            }
        ).execution
        definition = verified_source._definition.definition
        compiled_contract = verified_source._definition.contract
        assert compiled_contract is not None
        final_result = {
            "partial": True,
            "mode": "to",
            "source_run_id": source.run_id,
            "plan_digest": final_execution["plan_digest"],
            "output": {"answer": 1},
        }
        expected_plan_binding = sha256_json(final_execution)
        assert (
            validate_strict_workflow_output(
                final_result,
                contract=compiled_contract,
                definition=definition,
                derived_execution=final_execution,
                derived_execution_sha256=expected_plan_binding,
            )
            == final_result
        )

        mid_payload = {
            **final_payload,
            "client_request_id": "i7c2-derived-output-mid-plan-001",
            "mode": "single",
            "invocation": invocation_value(prepare_pre.invocation),
        }
        mid_execution = debug.prepare_derived(mid_payload).execution
        mid_result = {
            "partial": True,
            "mode": "single",
            "source_run_id": source.run_id,
            "plan_digest": mid_execution["plan_digest"],
            "output": {"value": 1},
        }
        assert (
            validate_strict_workflow_output(
                mid_result,
                contract=compiled_contract,
                definition=definition,
                derived_execution=mid_execution,
                derived_execution_sha256=sha256_json(mid_execution),
            )
            == mid_result
        )

        for invalid_wrapper in (
            {**final_result, "partial": False},
            {**final_result, "mode": "single"},
            {**final_result, "source_run_id": "run-00000000000000000000000000000000"},
            {**final_result, "plan_digest": "0" * 64},
            {key: value for key, value in final_result.items() if key != "output"},
            {**final_result, "unbound": True},
        ):
            with pytest.raises(DerivedOutputBindingMismatch):
                validate_strict_workflow_output(
                    invalid_wrapper,
                    contract=compiled_contract,
                    definition=definition,
                    derived_execution=final_execution,
                    derived_execution_sha256=expected_plan_binding,
                )
        with pytest.raises(DerivedOutputBindingMismatch):
            validate_strict_workflow_output(
                final_result,
                contract=compiled_contract,
                definition=definition,
                derived_execution=final_execution,
                derived_execution_sha256="0" * 64,
            )
        with pytest.raises(ContractOutputInvalid):
            validate_strict_workflow_output(
                {**final_result, "output": {"answer": "invalid"}},
                contract=compiled_contract,
                definition=definition,
                derived_execution=final_execution,
                derived_execution_sha256=expected_plan_binding,
            )
        with pytest.raises(ContractOutputInvalid):
            validate_strict_workflow_output(
                {"answer": "invalid"},
                contract=compiled_contract,
                definition=definition,
                derived_execution=None,
                derived_execution_sha256=None,
            )

        source_before = {
            path.name: _logical_snapshot(path) for path in source_run_dir.glob("*.sqlite")
        }
        started = await service.workflow_debug(
            "start",
            {
                **final_payload,
                "client_request_id": "i7c2-derived-output-start-001",
                "expected_preview_digest": preview["preview_digest"],
            },
        )
        assert "run_id" in started, (preview, started)
        derived_snapshot = await wait_terminal(started["workflow_id"])
        assert derived_snapshot.status == "succeeded"
        assert derived_snapshot.terminal is True
        assert derived_snapshot.worker_state == "completed"
        derived_run_dir = state_root / started["run_id"]
        terminal = json.loads((derived_run_dir / "strict-terminal.json").read_text())
        assert terminal["status"] == "succeeded"
        assert terminal["result"] == {
            **final_result,
            "plan_digest": started["plan_digest"],
        }
        derived_manifest = (
            StrictWorkflowSnapshotVerifier(state_root, (str(workspace.resolve()),))
            .verify_reserved(started["run_id"])
            .manifest
        )
        assert derived_manifest.derived_execution_sha256 == expected_plan_binding
        public_result = await service.get_result(started["workflow_id"])
        assert public_result.workflow.status == "succeeded"
        assert public_result.workflow.terminal is True
        assert public_result.result is not None
        assert public_result.result["result"] == terminal["result"]
        assert public_result.result["result"]["source_run_id"] == source.run_id
        assert public_result.result["result"]["mode"] == "to"
        assert public_result.result["result"]["output"] == {"answer": 1}
        assert {
            path.name: _logical_snapshot(path) for path in source_run_dir.glob("*.sqlite")
        } == source_before
        source_after = await service.get_result(source.workflow_id)
        assert source_after.result is not None
        assert source_after.result["result"] == {"answer": 1}
    finally:
        await manager.shutdown()


def test_strict_publication_windows_remain_pending_until_entry_completes(
    tmp_path: Path,
) -> None:
    adapter, run_dir, workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    _write_projection_dbos_rows(run_dir, [(workflow_id, "SUCCESS")])

    dbos_terminal = _inspect_strict_projection(run_dir, row, worker_status)
    assert dbos_terminal.status == "running"
    assert dbos_terminal.result is None
    assert dbos_terminal._strict_metadata is not None
    assert dbos_terminal._strict_metadata.reason_code is None

    _write_success_terminal(adapter, run_dir, workflow_id)
    strict_terminal = _inspect_strict_projection(run_dir, row, worker_status)
    assert strict_terminal.status == "running"
    assert strict_terminal.result is None

    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    completed = _inspect_strict_projection(run_dir, row, worker_status)
    assert completed.status == "succeeded"
    assert completed.result is not None
    assert completed.result["result"] == {}


def test_output_contract_failure_is_terminal_when_dbos_root_succeeded(tmp_path: Path) -> None:
    adapter, run_dir, workflow_id, row, _worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    _write_projection_dbos_rows(run_dir, [(workflow_id, "SUCCESS")])
    with pytest.raises(ContractOutputInvalid):
        worker_module._strict_terminal_envelope(
            adapter,
            run_id=run_dir.name,
            status="succeeded",
            reason_code=None,
            result={"unexpected": True},
        )
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "failed", "exit_code": 1, "error_code": "worker_exit_nonzero"}),
        encoding="utf-8",
    )
    (run_dir / "strict-terminal.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "status": "failed",
                "reason_code": "output_contract_violation",
                "run_id": run_dir.name,
                "workflow_id": workflow_id,
                "binding_identity": adapter.checkpoint_identity,
            }
        ),
        encoding="utf-8",
    )

    inspection = _inspect_strict_projection(
        run_dir,
        row,
        WorkflowWorkerStatus(
            run_id=run_dir.name,
            state="failed",
            pid=43210,
            returncode=1,
        ),
    )

    assert inspection.status == "failed"
    assert inspection.worker_state == "failed"
    assert inspection._strict_metadata is not None
    assert inspection._strict_metadata.reason_code == "output_contract_violation"


def test_live_worker_projects_pre_dbos_startup_as_starting(tmp_path: Path) -> None:
    _adapter, run_dir, _workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )

    inspection = _inspect_strict_projection(run_dir, row, worker_status)

    assert inspection.status == "starting"
    assert inspection.worker_state == "running"
    assert inspection.result is None
    assert inspection._strict_metadata is not None
    assert inspection._strict_metadata.reason_code is None


@pytest.mark.parametrize("worker_state", ["missing", "exited", "other_run"])
def test_pre_dbos_startup_requires_live_same_run_manager_status(
    tmp_path: Path,
    worker_state: str,
) -> None:
    _adapter, run_dir, _workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    if worker_state == "missing":
        current_worker_status = None
    elif worker_state == "exited":
        current_worker_status = WorkflowWorkerStatus(
            run_id=run_dir.name,
            state="failed",
            pid=worker_status.pid,
            returncode=1,
        )
    else:
        current_worker_status = WorkflowWorkerStatus(
            run_id="run-" + "f" * 32,
            state="running",
            pid=worker_status.pid,
            returncode=None,
        )

    inspection = _inspect_strict_projection(run_dir, row, current_worker_status)

    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


def test_success_projection_rereads_worker_entry_after_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, run_dir, workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    _write_projection_dbos_rows(run_dir, [(workflow_id, "SUCCESS")])
    _write_success_terminal(adapter, run_dir, workflow_id)
    status_path = run_dir / "worker-entry-status.json"
    completed_status = json.dumps(
        {"state": "completed", "exit_code": 0, "error_code": None}
    ).encode()
    read_status_count = 0
    validation_count = 0
    read_regular_file = service_module._read_regular_file
    validate_output = service_module.validate_strict_workflow_output

    def read_with_entry_publish(path: Path, *, limit: int) -> bytes:
        nonlocal read_status_count
        if path == status_path:
            read_status_count += 1
            if read_status_count == 2:
                return completed_status
        return read_regular_file(path, limit=limit)

    def count_output_validation(*args: Any, **kwargs: Any) -> Any:
        nonlocal validation_count
        validation_count += 1
        return validate_output(*args, **kwargs)

    monkeypatch.setattr(service_module, "_read_regular_file", read_with_entry_publish)
    monkeypatch.setattr(
        service_module,
        "validate_strict_workflow_output",
        count_output_validation,
    )
    inspection = _inspect_strict_projection(run_dir, row, worker_status)

    assert read_status_count == 2
    assert validation_count == 1
    assert inspection.status == "succeeded"
    assert inspection.result is not None


@pytest.mark.parametrize(
    ("exit_code", "error_code"),
    [(1, None), (None, "worker_error")],
)
def test_success_projection_uses_latest_running_entry_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int | None,
    error_code: str | None,
) -> None:
    adapter, run_dir, workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    _write_projection_dbos_rows(run_dir, [(workflow_id, "SUCCESS")])
    _write_success_terminal(adapter, run_dir, workflow_id)
    status_path = run_dir / "worker-entry-status.json"
    latest_running_status = json.dumps(
        {"state": "running", "exit_code": exit_code, "error_code": error_code}
    ).encode()
    read_status_count = 0
    read_regular_file = service_module._read_regular_file

    def read_with_changed_entry(path: Path, *, limit: int) -> bytes:
        nonlocal read_status_count
        if path == status_path:
            read_status_count += 1
            if read_status_count == 2:
                return latest_running_status
        return read_regular_file(path, limit=limit)

    monkeypatch.setattr(service_module, "_read_regular_file", read_with_changed_entry)
    inspection = _inspect_strict_projection(run_dir, row, worker_status)

    assert read_status_count == 2
    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


@pytest.mark.parametrize("latest_state", ["failed", "missing", "corrupt"])
def test_success_projection_rejects_failed_missing_or_corrupt_reread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    latest_state: str,
) -> None:
    adapter, run_dir, workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    _write_projection_dbos_rows(run_dir, [(workflow_id, "SUCCESS")])
    _write_success_terminal(adapter, run_dir, workflow_id)
    status_path = run_dir / "worker-entry-status.json"
    latest_status = {
        "failed": json.dumps(
            {"state": "failed", "exit_code": 1, "error_code": "worker_error"}
        ).encode(),
        "corrupt": b'{"state":',
    }.get(latest_state)
    read_status_count = 0
    read_regular_file = service_module._read_regular_file

    def read_with_invalid_entry(path: Path, *, limit: int) -> bytes:
        nonlocal read_status_count
        if path == run_dir / "strict-terminal.json" and latest_state == "missing":
            status_path.unlink()
        if path == status_path:
            read_status_count += 1
            if read_status_count == 2 and latest_status is not None:
                return latest_status
        return read_regular_file(path, limit=limit)

    monkeypatch.setattr(service_module, "_read_regular_file", read_with_invalid_entry)
    inspection = _inspect_strict_projection(run_dir, row, worker_status)

    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


def test_success_terminal_with_invalid_output_is_not_pending_while_entry_runs(
    tmp_path: Path,
) -> None:
    adapter, run_dir, workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    _write_projection_dbos_rows(run_dir, [(workflow_id, "SUCCESS")])
    _write_success_terminal(adapter, run_dir, workflow_id)
    terminal_path = run_dir / "strict-terminal.json"
    terminal = json.loads(terminal_path.read_text(encoding="utf-8"))
    terminal["result"] = 7
    terminal_path.write_text(json.dumps(terminal), encoding="utf-8")

    inspection = _inspect_strict_projection(run_dir, row, worker_status)

    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


def test_success_terminal_rejects_nonzero_completed_worker_entry(tmp_path: Path) -> None:
    adapter, run_dir, workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    _write_projection_dbos_rows(run_dir, [(workflow_id, "SUCCESS")])
    _write_success_terminal(adapter, run_dir, workflow_id)
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 1, "error_code": None}),
        encoding="utf-8",
    )

    inspection = _inspect_strict_projection(run_dir, row, worker_status)

    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


@pytest.mark.parametrize(
    "database_state",
    ["malformed", "wrong_workflow", "multiple_rows", "unexpected_status", "unrelated_table"],
)
def test_live_worker_does_not_mask_invalid_dbos_state(
    tmp_path: Path,
    database_state: str,
) -> None:
    _adapter, run_dir, workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    database = run_dir / "dbos.sqlite"
    if database_state == "malformed":
        database.write_bytes(b"not a sqlite database")
    elif database_state == "wrong_workflow":
        _write_projection_dbos_rows(run_dir, [("99999999-9999-4999-8999-999999999999", "PENDING")])
    elif database_state == "multiple_rows":
        _write_projection_dbos_rows(
            run_dir,
            [(workflow_id, "PENDING"), (workflow_id, "RUNNING")],
        )
    elif database_state == "unexpected_status":
        _write_projection_dbos_rows(run_dir, [(workflow_id, "NOT_A_DBOS_STATE")])
    else:
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE unrelated (value TEXT)")

    inspection = _inspect_strict_projection(run_dir, row, worker_status)

    assert inspection.status == "needs_reconciliation"


def test_legacy_dbos_reader_keeps_missing_workflow_table_behavior(tmp_path: Path) -> None:
    database = tmp_path / "dbos.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT)")

    assert (
        service_module._read_dbos_status(
            database,
            "22222222-2222-4222-8222-222222222222",
        )
        is None
    )
    with pytest.raises(ValueError, match="status table is unavailable"):
        service_module._read_dbos_status(
            database,
            "22222222-2222-4222-8222-222222222222",
            reject_incomplete_schema=True,
        )


@pytest.mark.parametrize("worker_state", ["missing", "exited", "other_run"])
def test_terminal_publication_pending_requires_live_same_run_manager_status(
    tmp_path: Path,
    worker_state: str,
) -> None:
    _adapter, run_dir, workflow_id, row, worker_status = _strict_projection_fixture(
        tmp_path,
        include_startup=True,
    )
    _write_projection_dbos_rows(run_dir, [(workflow_id, "SUCCESS")])
    if worker_state == "missing":
        current_worker_status = None
    elif worker_state == "exited":
        current_worker_status = WorkflowWorkerStatus(
            run_id=run_dir.name,
            state="completed",
            pid=worker_status.pid,
            returncode=0,
        )
    else:
        current_worker_status = WorkflowWorkerStatus(
            run_id="run-" + "f" * 32,
            state="running",
            pid=worker_status.pid,
            returncode=None,
        )

    inspection = _inspect_strict_projection(run_dir, row, current_worker_status)

    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


def test_strict_result_reader_revalidates_bound_terminal_and_ignores_legacy_result(
    tmp_path: Path,
) -> None:
    adapter, run_dir = _reserved_adapter(tmp_path, output="${ {} }")
    workflow_id = adapter.checkpoint_identity["workflow_id"]
    assert isinstance(workflow_id, str)
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    (run_dir / "start-worker.json").write_text(
        json.dumps(
            {
                "mode": "start",
                "pid": 1234,
                "run_dir": str(run_dir),
                "workflow_id": workflow_id,
                "creation_time_100ns": 1,
                "image_path": "worker.exe",
                "timestamp_utc": "2026-11-26T00:00:00+00:00",
                "argv": [],
            }
        ),
        encoding="utf-8",
    )
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT NOT NULL, status TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (workflow_id,))
    (run_dir / "result.json").write_text(
        json.dumps({"workflow_id": workflow_id, "result": {"fake": "legacy"}}),
        encoding="utf-8",
    )
    (run_dir / "strict-terminal.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "status": "succeeded",
                "reason_code": None,
                "run_id": run_dir.name,
                "workflow_id": workflow_id,
                "binding_identity": adapter.checkpoint_identity,
                "result": 7,
            }
        ),
        encoding="utf-8",
    )

    row = _find_workflow(run_dir.parent, workflow_id)
    assert row is not None
    inspection = _inspect_run(
        run_dir.parent,
        row,
        allowed_roots=(str(run_dir.parent.parent / "workspace"),),
    )

    assert inspection.status == "failed"
    assert inspection.result is None
    assert inspection._strict_metadata is not None
    assert inspection._strict_metadata.reason_code == "output_contract_violation"


@pytest.mark.asyncio
async def test_corrupt_request_source_row_replay_retains_authoritative_run_ids(
    tmp_path: Path,
) -> None:
    adapter, run_dir = _reserved_adapter(tmp_path)
    manifest = adapter._verified_manifest
    assert manifest is not None
    with sqlite3.connect(run_dir.parent / "requests.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_request_sources SET source_sha256 = ? WHERE run_id = ?",
            ("0" * 64, run_dir.name),
        )
    manager = _manager(
        run_dir.parent,
        run_dir.parent.parent / "workspace",
        enabled=False,
    )
    service = WorkflowService(manager, codex_bridge_port=18001)

    with pytest.raises(WorkflowReconciliationRequired) as caught:
        await service.start_saved_workflow(
            repository=StrictWorkflowDefinitionRepository(run_dir.parent),
            definition_id=manifest.definition_id,
            revision=manifest.definition_revision,
            client_request_id="i7b-variable-request-0001",
            input_data={},
            workspace_root=manifest.workspace_root,
        )

    assert caught.value.snapshot.run_id == run_dir.name
    assert caught.value.snapshot.workflow_id == manifest.workflow_id
    assert caught.value.snapshot.status == "needs_reconciliation"


def test_persisted_pure_strict_run_has_no_external_shutdown_ownership(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.manager import _persisted_live_run_directories

    adapter, run_dir = _reserved_adapter(tmp_path)
    with sqlite3.connect(run_dir.parent / "requests.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_requests SET state = 'running' WHERE run_id = ?",
            (run_dir.name,),
        )

    persisted, complete = _persisted_live_run_directories(
        run_dir.parent,
        allowed_roots=(str(run_dir.parent.parent / "workspace"),),
    )

    assert persisted == ()
    assert complete
    assert adapter.checkpoint_identity["workflow_id"]


def test_strict_shutdown_ownership_checks_verified_workflow_and_request_key(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "codex_jobs.sqlite"
    adapter = CodexJobAdapter(database_path)
    workflow_id = "7b000000-0000-4000-8000-000000000101"
    run_dir = tmp_path / "run-00000000000000000000000000000001"
    run_dir.mkdir()
    prepared = adapter.prepare_job(
        workflow_id,
        "do[0].calculate",
        SAFE_CODEX_JOB_PROMPT,
        run_dir,
        port=18001,
    )
    assert adapter.claim_post(prepared["job_id"])
    adapter.mark_accepted(
        prepared["job_id"],
        "thread-12345678",
        "turn-12345678",
        "in_progress",
    )

    turns, complete = CodexJobAdapter.read_shutdown_ownership(
        database_path,
        expected_workflow_id=workflow_id,
        expected_task_identities=("do[0].calculate",),
    )
    wrong_turns, wrong_complete = CodexJobAdapter.read_shutdown_ownership(
        database_path,
        expected_workflow_id="7b000000-0000-4000-8000-000000000102",
        expected_task_identities=("do[0].calculate",),
    )
    wrong_identity_turns, wrong_identity_complete = CodexJobAdapter.read_shutdown_ownership(
        database_path,
        expected_workflow_id=workflow_id,
        expected_task_identities=("do[0].unrelated",),
    )

    assert turns == {("thread-12345678", "turn-12345678")}
    assert complete
    assert wrong_turns == set()
    assert not wrong_complete
    assert wrong_identity_turns == set()
    assert not wrong_identity_complete


@pytest.mark.asyncio
async def test_authorized_strict_codex_job_uses_existing_adapter_and_service_reads_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dbos import DBOS, SetWorkflowID

    from codex_bridge.workflows import strict_executor, worker
    from codex_bridge.workflows.codex_job_adapter import CodexJobAdapter
    from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
    from codex_bridge.workflows.interpreter import validate_workflow
    from codex_bridge.workflows.strict_executor import (
        _execution_checkpoint_binding,
        _initialize_execution_checkpoint_store_for_new_strict_run,
    )
    from codex_bridge.workflows.worker import _dbos_config

    tasks = [
        {
            "outer": {
                "do": [
                    {
                        "calculate": {
                            "call": "codex-job",
                            "with": {"prompt": SAFE_CODEX_JOB_PROMPT},
                        }
                    }
                ]
            }
        }
    ]
    adapter, run_dir = _reserved_adapter(
        tmp_path,
        tasks=tasks,
        output="${ {} }",
    )
    assert adapter._verified_manifest is not None
    assert _initialize_execution_checkpoint_store_for_new_strict_run(
        run_dir,
        adapter._verified_manifest,
    )
    assert adapter.pinned_definition is not None
    validate_workflow(
        adapter.pinned_definition,
        codex_job_live=True,
        max_live_codex_jobs=1,
        strict_contract=adapter.compiled_contract,
    )
    calls: list[str] = []

    class FakeCodexHTTPClient:
        def __init__(self, *, port: int) -> None:
            assert port == 18001
            self.port = port
            calls.append("client")

        def preflight(self) -> None:
            calls.append("preflight")

        def create_thread(self, request: dict[str, Any]) -> dict[str, Any]:
            assert request["prompt"] == SAFE_CODEX_JOB_PROMPT
            calls.append("create")
            return {
                "thread_id": "thread-12345678",
                "turn_id": "turn-12345678",
                "state": "in_progress",
            }

        def observe_thread(self, thread_id: str, turn_id: str) -> dict[str, Any]:
            assert thread_id == "thread-12345678"
            assert turn_id == "turn-12345678"
            calls.append("observe")
            return {
                "status": {"state": "completed"},
                "turns": [{"id": turn_id, "status": "completed"}],
                "items": [
                    {
                        "turn_id": turn_id,
                        "item": {
                            "type": "agentMessage",
                            "phase": "final_answer",
                            "text": "isolated fake response",
                        },
                    }
                ],
            }

    monkeypatch.setattr(worker, "CodexHTTPClient", FakeCodexHTTPClient)
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "18001")
    dbos_config = _dbos_config(run_dir / "dbos.sqlite")
    DBOS(config=dbos_config)
    DBOS.launch()
    try:
        with SetWorkflowID(str(adapter.checkpoint_identity["workflow_id"])):
            handle = DBOS.start_workflow(
                strict_executor.execute_strict_ows_workflow,
                run_dir.name,
                str(run_dir.parent),
                [str(run_dir.parent.parent / "workspace")],
                "authorized_codex",
            )
        try:
            result = handle.get_result()
        except strict_executor.StrictWorkflowExecutionError as error:
            pytest.fail(
                f"strict Codex job failed with safe reason: {error.reason_code}; "
                f"fake calls: {calls}"
            )
    finally:
        DBOS.destroy()

    assert result["status"] == "succeeded"
    assert result["result"] == {}
    assert calls == ["client", "preflight", "create", "client", "observe"]
    checkpoint_store = ExecutionCheckpointStore.open_read_only(
        run_dir,
        _execution_checkpoint_binding(adapter._verified_manifest),
    )
    checkpoints = checkpoint_store.list_checkpoints(limit=10)
    assert [(item.kind, item.invocation.node_pointer) for item in checkpoints] == [
        ("PRE", "/do/0/outer"),
        ("PRE", "/do/0/outer/do/0/calculate"),
        ("POST", "/do/0/outer/do/0/calculate"),
        ("POST", "/do/0/outer"),
    ]
    assert all(item.effective_output is not None for item in checkpoints if item.kind == "POST")
    turns, complete = CodexJobAdapter.read_shutdown_ownership(
        run_dir / "codex_jobs.sqlite",
        expected_workflow_id=str(adapter.checkpoint_identity["workflow_id"]),
    )
    assert turns == set()
    assert complete
    from codex_bridge.workflows.interpreter import _non_looped_codex_job_task_identities

    with sqlite3.connect(run_dir / "codex_jobs.sqlite") as connection:
        stored_task_identities = tuple(
            row[0] for row in connection.execute("SELECT task_identity FROM jobs ORDER BY rowid")
        )
    assert stored_task_identities == _non_looped_codex_job_task_identities(
        adapter.pinned_definition
    )
    (run_dir / "strict-terminal.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "status": "succeeded",
                "reason_code": None,
                "run_id": run_dir.name,
                "workflow_id": str(adapter.checkpoint_identity["workflow_id"]),
                "binding_identity": result["binding"],
                "result": result["result"],
            }
        ),
        encoding="utf-8",
    )

    workflow_id = str(adapter.checkpoint_identity["workflow_id"])
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    (run_dir / "start-worker.json").write_text(
        json.dumps(
            {
                "mode": "start",
                "pid": 1234,
                "run_dir": str(run_dir),
                "workflow_id": workflow_id,
                "creation_time_100ns": 1,
                "image_path": "worker.exe",
                "timestamp_utc": "2026-11-26T00:00:00+00:00",
                "argv": [],
            }
        ),
        encoding="utf-8",
    )
    workspace = run_dir.parent.parent / "workspace"
    service = WorkflowService(
        _manager(run_dir.parent, workspace, enabled=True), codex_bridge_port=18001
    )

    workflow = await service.get_workflow(workflow_id)
    result_snapshot = await service.get_result(workflow_id)

    assert workflow.status == "succeeded", (
        workflow.worker_state,
        workflow.jobs,
        workflow._strict_metadata.reason_code if workflow._strict_metadata else None,
    )
    assert result_snapshot.workflow.status == "succeeded"
    assert result_snapshot.result == {
        "workflow_id": workflow_id,
        "run_id": run_dir.name,
        "status": "succeeded",
        "result": {},
        "run_format_version": 2,
        "contract_version": 1,
        "contract_sha256": adapter._verified_manifest.contract_sha256,
        "binding_digest": adapter._verified_manifest.binding_digest,
    }
