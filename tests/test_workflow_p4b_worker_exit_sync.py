from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from codex_bridge.workflows.manager import (
    WorkflowManagerError,
    WorkflowWorkerManager,
    _ManagedWorker,
    _WorkerLifecycleEvent,
)
from codex_bridge.workflows.service import (
    WorkflowService,
    _initialize_write_connection,
    _request_row_generation,
    _RequestRow,
    _RunInspection,
)
from codex_bridge.workflows.strict_request_terminal import transition_request_state_cas
from codex_bridge.workflows.strict_requests import (
    StrictWorkflowRequestConflict,
    StrictWorkflowRequestInput,
    StrictWorkflowRequestReservation,
    StrictWorkflowRequestStore,
)

_CREATED_AT = "2026-12-06T04:00:00+00:00"


def _strict_request(
    store: StrictWorkflowRequestStore,
    *,
    suffix: str,
) -> StrictWorkflowRequestReservation:
    identity = hashlib.sha256(suffix.encode("utf-8")).hexdigest()
    store.reserve_strict(
        StrictWorkflowRequestInput(
            client_request_id=f"p4b-request-{suffix}-0001",
            workflow_id=f"22222222-2222-4222-8222-{identity[-12:]}",
            run_id=f"run-{identity[:32]}",
            request_digest="a" * 64,
            definition_id=f"33333333-3333-4333-8333-{identity[-12:]}",
            definition_revision=1,
            source_sha256="b" * 64,
            contract_sha256="c" * 64,
            binding_digest="d" * 64,
            normalized_input_sha256="e" * 64,
            created_at=_CREATED_AT,
            run_format_version=2,
        )
    )
    reservation = store.read_binding(f"run-{identity[:32]}")
    assert reservation is not None
    (store._state_root / reservation.run_id).mkdir()
    store.update_state(reservation.run_id, "running")
    reservation = store.read_binding(reservation.run_id)
    assert reservation is not None
    return reservation


def _updated_at(store: StrictWorkflowRequestStore, run_id: str) -> str:
    with sqlite3.connect(store._database_path(required=True)) as connection:
        row = connection.execute(
            "SELECT updated_at FROM workflow_requests WHERE run_id = ?", (run_id,)
        ).fetchone()
    assert row is not None
    return str(row[0])


def test_terminal_promotion_supports_existing_schema_zero_requests(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    database = state_root / "requests.sqlite"
    connection = sqlite3.connect(database)
    _initialize_write_connection(connection)
    request_id = "p4b-legacy-request-0001"
    workflow_id = "44444444-4444-4444-8444-0123456789ab"
    run_id = "run-0123456789abcdef0123456789abcdef"
    request_digest = "a" * 64
    connection.execute(
        "INSERT INTO workflow_requests "
        "(client_request_id, workflow_id, run_id, request_digest, state, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'running', ?, ?)",
        (request_id, workflow_id, run_id, request_digest, _CREATED_AT, _CREATED_AT),
    )
    connection.commit()
    connection.close()

    changed = StrictWorkflowRequestStore(state_root).promote_terminal_state(
        client_request_id=request_id,
        workflow_id=workflow_id,
        run_id=run_id,
        request_digest=request_digest,
        created_at=_CREATED_AT,
        observed_state="running",
        observed_updated_at=_CREATED_AT,
        terminal_state="succeeded",
        expected_user_version=0,
        expected_binding=None,
    )

    assert changed is True
    with sqlite3.connect(database) as connection:
        state = connection.execute(
            "SELECT state FROM workflow_requests WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
    assert state == "succeeded"


def test_recovery_state_cas_rejects_old_exit_generation_and_reactivates_fresh_row(
    tmp_path: Path,
) -> None:
    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=2)
    reservation = _strict_request(store, suffix="recover-cas")
    observed_updated_at = _updated_at(store, reservation.run_id)

    promoted = store.promote_terminal_state(
        client_request_id=reservation.client_request_id,
        workflow_id=reservation.workflow_id,
        run_id=reservation.run_id,
        request_digest=reservation.request_digest,
        created_at=reservation.created_at,
        observed_state=reservation.state,
        observed_updated_at=observed_updated_at,
        terminal_state="succeeded",
        expected_user_version=2,
        expected_binding=reservation,
    )
    assert promoted is True

    with pytest.raises(StrictWorkflowRequestConflict):
        transition_request_state_cas(
            store._state_root,
            client_request_id=reservation.client_request_id,
            workflow_id=reservation.workflow_id,
            run_id=reservation.run_id,
            request_digest=reservation.request_digest,
            created_at=reservation.created_at,
            observed_state=reservation.state,
            observed_updated_at=observed_updated_at,
            target_state="starting",
            expected_user_version=2,
            expected_binding=reservation,
            allow_terminal_reactivation=True,
        )

    terminal = store.read_binding(reservation.run_id)
    assert terminal is not None and terminal.state == "succeeded"
    terminal_updated_at = _updated_at(store, reservation.run_id)
    reactivated = transition_request_state_cas(
        store._state_root,
        client_request_id=terminal.client_request_id,
        workflow_id=terminal.workflow_id,
        run_id=terminal.run_id,
        request_digest=terminal.request_digest,
        created_at=terminal.created_at,
        observed_state=terminal.state,
        observed_updated_at=terminal_updated_at,
        target_state="starting",
        expected_user_version=2,
        expected_binding=terminal,
        allow_terminal_reactivation=True,
    )
    assert reactivated is True
    current = store.read_binding(reservation.run_id)
    assert current is not None and current.state == "starting"
    reactivated_updated_at = _updated_at(store, reservation.run_id)
    assert reactivated_updated_at != terminal_updated_at

    assert transition_request_state_cas(
        store._state_root,
        client_request_id=current.client_request_id,
        workflow_id=current.workflow_id,
        run_id=current.run_id,
        request_digest=current.request_digest,
        created_at=current.created_at,
        observed_state=current.state,
        observed_updated_at=reactivated_updated_at,
        target_state="starting",
        expected_user_version=2,
        expected_binding=current,
        refresh_generation=True,
    )
    assert _updated_at(store, reservation.run_id) != reactivated_updated_at


class _FakeProcess:
    def __init__(self, pid: int = 43120) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self._exited = asyncio.Event()

    async def wait(self) -> int:
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode

    def finish(self, returncode: int) -> None:
        self.returncode = returncode
        self._exited.set()


def _legacy_request_row(state_root: Path) -> _RequestRow:
    state_root.mkdir(parents=True)
    database = state_root / "requests.sqlite"
    connection = sqlite3.connect(database)
    _initialize_write_connection(connection)
    request_id = "p4b-legacy-request-0001"
    workflow_id = "44444444-4444-4444-8444-0123456789ab"
    run_id = "run-0123456789abcdef0123456789abcdef"
    request_digest = "a" * 64
    connection.execute(
        "INSERT INTO workflow_requests "
        "(client_request_id, workflow_id, run_id, request_digest, state, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'running', ?, ?)",
        (request_id, workflow_id, run_id, request_digest, _CREATED_AT, _CREATED_AT),
    )
    connection.commit()
    connection.close()
    run_dir = state_root / run_id
    run_dir.mkdir()
    _write_legacy_manifest(run_dir)
    return _RequestRow(
        client_request_id=request_id,
        workflow_id=workflow_id,
        run_id=run_id,
        request_digest=request_digest,
        state="running",
        created_at=_CREATED_AT,
        updated_at=_CREATED_AT,
    )


def _managed_exit_event(
    state_root: Path,
    row: _RequestRow,
    *,
    launch_id: str,
    returncode: int,
    state: str,
) -> tuple[WorkflowWorkerManager, _WorkerLifecycleEvent]:
    manager = WorkflowWorkerManager(state_root=state_root)
    run_dir = state_root / row.run_id
    process = _FakeProcess()
    process.finish(returncode)
    record = _ManagedWorker(
        run_dir=run_dir,
        mode="start",
        live=False,
        shutdown_file=run_dir / "shutdown.request",
        launch_id=launch_id,
        workflow_id=row.workflow_id,
        request_digest=row.request_digest,
    )
    record.process = process  # type: ignore[assignment]
    record.returncode = returncode
    record.state = state  # type: ignore[assignment]
    manager._records[row.run_id] = record
    event = _WorkerLifecycleEvent(
        phase="exited",
        run_dir=run_dir,
        run_id=row.run_id,
        workflow_id=row.workflow_id,
        request_digest=row.request_digest,
        run_format_version=None,
        strict_run_verified=False,
        launch_id=launch_id,
        pid=process.pid,
        returncode=returncode,
        state=state,  # type: ignore[arg-type]
    )
    return manager, event


def _write_legacy_manifest(run_dir: Path) -> None:
    (run_dir / "manifest.json").write_text('{"control":{"codex_job_live":false}}', encoding="utf-8")


@pytest.mark.asyncio
async def test_worker_exit_wait_is_independent_of_terminal_sync_and_shutdown_drains_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _FakeProcess()

    async def create_process(*_args: object, **_kwargs: object) -> _FakeProcess:
        return process

    monkeypatch.setattr(
        "codex_bridge.workflows.manager.asyncio.create_subprocess_exec", create_process
    )
    manager = WorkflowWorkerManager(
        state_root=tmp_path / "state", python_executable=sys.executable, frozen=False
    )
    sync_started = asyncio.Event()
    sync_finished = asyncio.Event()
    observed = []

    async def sync_exit(event: object) -> None:
        observed.append(event)
        sync_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            sync_finished.set()

    manager.set_lifecycle_handler(sync_exit)
    run_dir = manager.create_run_directory()
    _write_legacy_manifest(run_dir)
    handle = await manager.start_worker(run_dir, mode="start")
    process.finish(7)

    status = await asyncio.wait_for(handle.wait(timeout_seconds=1), timeout=2)
    await asyncio.wait_for(sync_started.wait(), timeout=1)
    assert status.returncode == 7
    assert status.state == "failed"
    assert len(observed) == 1

    await asyncio.wait_for(manager.shutdown(), timeout=15)
    assert sync_finished.is_set()
    assert not manager._lifecycle_sync_tasks


@pytest.mark.asyncio
async def test_recovery_lifecycle_notification_precedes_worker_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    process = _FakeProcess()

    async def sync_recovery(event: _WorkerLifecycleEvent) -> None:
        assert event.phase == "recovering"
        order.append("recovery-state-cas")

    async def create_process(*_args: object, **_kwargs: object) -> _FakeProcess:
        order.append("spawn")
        return process

    monkeypatch.setattr(
        "codex_bridge.workflows.manager.asyncio.create_subprocess_exec", create_process
    )
    manager = WorkflowWorkerManager(
        state_root=tmp_path / "state", python_executable=sys.executable, frozen=False
    )
    manager.set_lifecycle_handler(sync_recovery)
    run_dir = manager.create_run_directory()
    _write_legacy_manifest(run_dir)

    handle = await manager.start_worker(run_dir, mode="recover")
    assert order == ["recovery-state-cas", "spawn"]
    process.finish(0)
    await handle.wait(timeout_seconds=1)


@pytest.mark.asyncio
async def test_recovery_cas_noop_refuses_spawn_and_restores_previous_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    row = _legacy_request_row(state_root)
    manager = WorkflowWorkerManager(
        state_root=state_root, python_executable=sys.executable, frozen=False
    )
    previous = _ManagedWorker(
        run_dir=state_root / row.run_id,
        mode="start",
        live=False,
        shutdown_file=state_root / row.run_id / "shutdown.request",
        launch_id="7" * 32,
        workflow_id=row.workflow_id,
        request_digest=row.request_digest,
        state="failed",
        returncode=1,
    )
    manager._records[row.run_id] = previous
    service = WorkflowService(manager, codex_bridge_port=18001)

    async def reject_activation(*_args: object, **_kwargs: object) -> bool:
        return False

    spawn_calls: list[bool] = []

    async def create_process(*_args: object, **_kwargs: object) -> _FakeProcess:
        spawn_calls.append(True)
        return _FakeProcess()

    monkeypatch.setattr(service, "_transition_request_row", reject_activation)
    monkeypatch.setattr(
        "codex_bridge.workflows.manager.asyncio.create_subprocess_exec", create_process
    )

    with pytest.raises(WorkflowManagerError):
        await manager.start_worker(state_root / row.run_id, mode="recover")

    assert spawn_calls == []
    assert manager._records[row.run_id] is previous
    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        state = connection.execute(
            "SELECT state FROM workflow_requests WHERE run_id = ?", (row.run_id,)
        ).fetchone()[0]
    assert state == row.state


@pytest.mark.asyncio
async def test_terminal_projection_cas_rejects_a_newer_ledger_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    state_root = tmp_path / "state"
    row = _legacy_request_row(state_root)
    manager = WorkflowWorkerManager(state_root=state_root)
    service = WorkflowService(manager, codex_bridge_port=18001)
    current_row = replace(row, updated_at="2026-12-06T04:01:00+00:00")
    monkeypatch.setattr(
        service_module,
        "_find_request_lifecycle_by_run_id",
        lambda *_args: (current_row, 0),
    )

    async def worker_generation_is_current(*_args: object) -> bool:
        return True

    monkeypatch.setattr(service, "_worker_generation_is_current", worker_generation_is_current)
    promote_calls: list[bool] = []
    monkeypatch.setattr(
        service_module,
        "_promote_inspected_terminal_state",
        lambda *_args, **_kwargs: promote_calls.append(True) or True,
    )
    inspection = _RunInspection(
        "succeeded",
        "completed",
        None,
        None,
        None,
        "projection-file-mtime",
        _strict_verified=True,
        _request_generation=_request_row_generation(row),
    )

    changed = await service._transition_request_row(
        row,
        "succeeded",
        require_binding=False,
        inspection=inspection,
    )

    assert changed is False
    assert promote_calls == []
    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        state = connection.execute(
            "SELECT state FROM workflow_requests WHERE run_id = ?", (row.run_id,)
        ).fetchone()[0]
    assert state == "running"


@pytest.mark.asyncio
async def test_terminal_projection_uses_ledger_generation_not_projection_mtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    state_root = tmp_path / "state"
    row = _legacy_request_row(state_root)
    manager = WorkflowWorkerManager(state_root=state_root)
    service = WorkflowService(manager, codex_bridge_port=18001)
    calls: list[tuple[_RequestRow, _RunInspection, int]] = []

    async def worker_generation_is_current(*_args: object) -> bool:
        return True

    def promote(
        _root: Path,
        observed_row: _RequestRow,
        inspection: _RunInspection,
        *,
        expected_user_version: int,
    ) -> bool:
        calls.append((observed_row, inspection, expected_user_version))
        return True

    monkeypatch.setattr(service, "_worker_generation_is_current", worker_generation_is_current)
    monkeypatch.setattr(service_module, "_promote_inspected_terminal_state", promote)
    inspection = _RunInspection(
        "succeeded",
        "completed",
        None,
        None,
        None,
        "projection-file-mtime",
        _strict_verified=True,
        _request_generation=_request_row_generation(row),
    )

    changed = await service._transition_request_row(
        row,
        "succeeded",
        require_binding=False,
        inspection=inspection,
    )

    assert changed is True
    assert calls == [(row, inspection, 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("projected_state", "returncode", "worker_state", "expected_state"),
    [
        ("succeeded", 0, "completed", "succeeded"),
        ("failed", 0, "completed", "failed"),
        ("failed_to_start", 7, "failed", "failed_to_start"),
        ("needs_reconciliation", 0, "completed", "running"),
    ],
)
async def test_worker_exit_sync_uses_projection_not_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    projected_state: str,
    returncode: int,
    worker_state: str,
    expected_state: str,
) -> None:
    from codex_bridge.workflows import service as service_module

    state_root = tmp_path / "state"
    row = _legacy_request_row(state_root)
    manager, event = _managed_exit_event(
        state_root,
        row,
        launch_id="1" * 32,
        returncode=returncode,
        state=worker_state,
    )
    service = WorkflowService(manager, codex_bridge_port=18001)
    published: list[tuple[str, str, str]] = []
    service.set_terminal_publisher(
        lambda thread_id, turn_id, status: published.append((thread_id, turn_id, status))
    )
    monkeypatch.setattr(
        service_module,
        "_inspect_run",
        lambda _root, candidate, **_kwargs: _RunInspection(
            projected_state,
            worker_state,
            None,
            None,
            None,
            candidate.updated_at,
        ),
    )

    await service._on_worker_lifecycle(event)

    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        state = connection.execute(
            "SELECT state FROM workflow_requests WHERE run_id = ?", (row.run_id,)
        ).fetchone()[0]
    assert state == expected_state
    event_status = {
        "succeeded": "completed",
        "failed": "failed",
        "failed_to_start": "failed",
    }.get(projected_state)
    if event_status is None:
        assert published == []
    else:
        from codex_bridge.workflows.monitoring import workflow_thread_id, workflow_turn_id

        assert published == [
            (workflow_thread_id(row.workflow_id), workflow_turn_id(row.run_id), event_status)
        ]


@pytest.mark.asyncio
async def test_old_launch_exit_cannot_promote_request_after_recovery_generation_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    state_root = tmp_path / "state"
    row = _legacy_request_row(state_root)
    manager, event = _managed_exit_event(
        state_root,
        row,
        launch_id="4" * 32,
        returncode=0,
        state="completed",
    )
    current = manager._records[row.run_id]
    current.launch_id = "5" * 32
    current.process = _FakeProcess(pid=43121)  # type: ignore[assignment]
    current.returncode = None
    current.state = "running"
    service = WorkflowService(manager, codex_bridge_port=18001)
    monkeypatch.setattr(
        service_module,
        "_inspect_run",
        lambda _root, candidate, **_kwargs: _RunInspection(
            "succeeded", "completed", None, None, None, candidate.updated_at
        ),
    )

    await service._on_worker_lifecycle(event)

    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        state = connection.execute(
            "SELECT state FROM workflow_requests WHERE run_id = ?", (row.run_id,)
        ).fetchone()[0]
    assert state == "running"


@pytest.mark.asyncio
async def test_worker_exit_event_maps_blocked_business_status_to_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows.monitoring import workflow_thread_id, workflow_turn_id

    state_root = tmp_path / "state"
    row = _legacy_request_row(state_root)
    manager, event = _managed_exit_event(
        state_root,
        row,
        launch_id="7" * 32,
        returncode=0,
        state="completed",
    )
    service = WorkflowService(manager, codex_bridge_port=18001)
    published: list[tuple[str, str, str]] = []
    service.set_terminal_publisher(
        lambda thread_id, turn_id, status: published.append((thread_id, turn_id, status))
    )
    monkeypatch.setattr(
        service_module,
        "_inspect_run",
        lambda _root, candidate, **_kwargs: _RunInspection(
            "succeeded",
            "completed",
            None,
            None,
            {"business_status": "BLOCKED"},
            candidate.updated_at,
        ),
    )

    await service._on_worker_lifecycle(event)

    assert published == [
        (workflow_thread_id(row.workflow_id), workflow_turn_id(row.run_id), "failed")
    ]


@pytest.mark.asyncio
async def test_worker_exit_without_a_request_row_is_a_noop(tmp_path: Path) -> None:
    state_root = tmp_path / "empty-state"
    state_root.mkdir()
    manager = WorkflowWorkerManager(state_root=state_root)
    service = WorkflowService(manager, codex_bridge_port=18001)
    run_id = "run-0123456789abcdef0123456789abcdef"
    run_dir = state_root / run_id
    run_dir.mkdir()
    event = _WorkerLifecycleEvent(
        phase="exited",
        run_dir=run_dir,
        run_id=run_id,
        workflow_id=None,
        request_digest=None,
        run_format_version=None,
        strict_run_verified=False,
        launch_id="6" * 32,
        pid=43122,
        returncode=0,
        state="completed",
    )

    await service._on_worker_lifecycle(event)

    assert not (state_root / "requests.sqlite").exists()


@pytest.mark.asyncio
async def test_recovery_reactivates_terminal_legacy_and_strict_rows_with_fresh_cas(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows import service as service_module

    legacy_root = tmp_path / "legacy"
    legacy_row = _legacy_request_row(legacy_root)
    legacy_store = StrictWorkflowRequestStore(legacy_root)
    assert legacy_store.promote_terminal_state(
        client_request_id=legacy_row.client_request_id,
        workflow_id=legacy_row.workflow_id,
        run_id=legacy_row.run_id,
        request_digest=legacy_row.request_digest,
        created_at=legacy_row.created_at,
        observed_state="running",
        observed_updated_at=legacy_row.updated_at,
        terminal_state="succeeded",
        expected_user_version=0,
        expected_binding=None,
    )
    legacy_manager = WorkflowWorkerManager(state_root=legacy_root)
    legacy_service = WorkflowService(legacy_manager, codex_bridge_port=18001)
    legacy_event = _WorkerLifecycleEvent(
        phase="recovering",
        run_dir=legacy_root / legacy_row.run_id,
        run_id=legacy_row.run_id,
        workflow_id=legacy_row.workflow_id,
        request_digest=legacy_row.request_digest,
        run_format_version=None,
        strict_run_verified=False,
        launch_id="2" * 32,
        pid=None,
        returncode=None,
        state="running",
    )

    await legacy_service._on_worker_lifecycle(legacy_event)

    with sqlite3.connect(legacy_root / "requests.sqlite") as connection:
        legacy_state = connection.execute(
            "SELECT state FROM workflow_requests WHERE run_id = ?", (legacy_row.run_id,)
        ).fetchone()[0]
    assert legacy_state == "starting"

    strict_store = StrictWorkflowRequestStore(tmp_path / "strict")
    strict_store.initialize_new_database(schema_version=2)
    reservation = _strict_request(strict_store, suffix="recover-terminal")
    observed_updated_at = _updated_at(strict_store, reservation.run_id)
    assert strict_store.promote_terminal_state(
        client_request_id=reservation.client_request_id,
        workflow_id=reservation.workflow_id,
        run_id=reservation.run_id,
        request_digest=reservation.request_digest,
        created_at=reservation.created_at,
        observed_state=reservation.state,
        observed_updated_at=observed_updated_at,
        terminal_state="succeeded",
        expected_user_version=2,
        expected_binding=reservation,
    )
    strict_root = strict_store._state_root
    strict_row, _ = service_module._find_request_lifecycle_by_run_id(
        strict_root, reservation.run_id
    )
    assert strict_row is not None
    strict_manager = WorkflowWorkerManager(state_root=strict_root)
    strict_service = WorkflowService(strict_manager, codex_bridge_port=18001)
    strict_event = _WorkerLifecycleEvent(
        phase="recovering",
        run_dir=strict_root / reservation.run_id,
        run_id=reservation.run_id,
        workflow_id=reservation.workflow_id,
        request_digest=reservation.request_digest,
        run_format_version=2,
        strict_run_verified=True,
        launch_id="3" * 32,
        pid=None,
        returncode=None,
        state="running",
    )

    await strict_service._on_worker_lifecycle(strict_event)

    strict_current = strict_store.read_binding(reservation.run_id)
    assert strict_current is not None and strict_current.state == "starting"


@pytest.mark.asyncio
async def test_late_startup_state_transition_does_not_overwrite_terminal_row(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    row = _legacy_request_row(state_root)
    store = StrictWorkflowRequestStore(state_root)
    assert store.promote_terminal_state(
        client_request_id=row.client_request_id,
        workflow_id=row.workflow_id,
        run_id=row.run_id,
        request_digest=row.request_digest,
        created_at=row.created_at,
        observed_state="running",
        observed_updated_at=row.updated_at,
        terminal_state="succeeded",
        expected_user_version=0,
        expected_binding=None,
    )
    manager = WorkflowWorkerManager(state_root=state_root)
    service = WorkflowService(manager, codex_bridge_port=18001)

    await service._transition_state(
        row.run_id,
        "needs_reconciliation",
        previous_state="starting",
        workflow_id=row.workflow_id,
    )

    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        state = connection.execute(
            "SELECT state FROM workflow_requests WHERE run_id = ?", (row.run_id,)
        ).fetchone()[0]
    assert state == "succeeded"
