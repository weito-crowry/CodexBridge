from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from codex_bridge.workflows import service as service_module
from codex_bridge.workflows.service import (
    WorkflowConcurrencyConflict,
    WorkflowSnapshot,
    _assert_strict_admission_capacity,
    _list_running_workflows,
    _RequestRow,
)
from codex_bridge.workflows.strict_requests import (
    StrictWorkflowRequestInput,
    StrictWorkflowRequestStore,
)


def _reserve_running(
    store: StrictWorkflowRequestStore,
    label: str,
    *,
    updated_at: str,
) -> SimpleNamespace:
    identity = hashlib.sha256(label.encode("utf-8")).hexdigest()
    workflow_id = f"22222222-2222-4222-8222-{identity[-12:]}"
    run_id = f"run-{identity[:32]}"
    store.reserve_strict(
        StrictWorkflowRequestInput(
            client_request_id=f"occupancy-{label}-0001",
            workflow_id=workflow_id,
            run_id=run_id,
            request_digest="a" * 64,
            definition_id=f"33333333-3333-4333-8333-{identity[-12:]}",
            definition_revision=1,
            source_sha256="b" * 64,
            contract_sha256="c" * 64,
            binding_digest="d" * 64,
            normalized_input_sha256="f" * 64,
            created_at="2026-12-06T04:00:00+00:00",
            run_format_version=3,
            graph_sha256="e" * 64,
        )
    )
    (store._state_root / run_id).mkdir()
    store.update_state(run_id, "running")
    with sqlite3.connect(store._database_path(required=True)) as connection:
        connection.execute(
            "UPDATE workflow_requests SET updated_at=? WHERE run_id=?",
            (updated_at, run_id),
        )
    return SimpleNamespace(workflow_id=workflow_id, run_id=run_id)


def test_capacity_counts_live_execution_actors_and_keeps_reconciliation_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_module, "_MAX_ACTIVE_WORKFLOWS", 2)
    state_root = tmp_path / "state"
    store = StrictWorkflowRequestStore(state_root)
    store.initialize_new_database(schema_version=2)
    stale = _reserve_running(
        store,
        "stale",
        updated_at="2026-12-06T04:03:00+00:00",
    )
    active_one = _reserve_running(
        store,
        "active-one",
        updated_at="2026-12-06T04:02:00+00:00",
    )
    active_two = _reserve_running(
        store,
        "active-two",
        updated_at="2026-12-06T04:01:00+00:00",
    )
    workspaces = [tmp_path / "workspace-one", tmp_path / "workspace-two", tmp_path / "request"]
    for workspace in workspaces:
        workspace.mkdir()
    inspection_by_run = {
        stale.run_id: SimpleNamespace(
            status="needs_reconciliation",
            _execution_occupied=False,
            _verified_workspace=None,
        ),
        active_one.run_id: SimpleNamespace(
            status="running",
            _execution_occupied=True,
            _verified_workspace=workspaces[0],
        ),
        active_two.run_id: SimpleNamespace(
            status="needs_reconciliation",
            _execution_occupied=False,
            _verified_workspace=None,
        ),
    }
    monkeypatch.setattr(
        service_module,
        "_inspect_run",
        lambda _root, row, **_kwargs: inspection_by_run[row.run_id],
    )

    _assert_strict_admission_capacity(state_root, str(workspaces[2]), (str(tmp_path),))
    stale_row = store.read_binding(stale.run_id)
    assert stale_row is not None and stale_row.state == "running"

    inspection_by_run[active_two.run_id] = SimpleNamespace(
        status="running",
        _execution_occupied=True,
        _verified_workspace=workspaces[1],
    )
    with pytest.raises(WorkflowConcurrencyConflict):
        _assert_strict_admission_capacity(state_root, str(workspaces[2]), (str(tmp_path),))


def test_running_projection_scans_past_nonoccupied_reconciliation_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    store = StrictWorkflowRequestStore(state_root)
    store.initialize_new_database(schema_version=2)
    stale = _reserve_running(
        store,
        "stale",
        updated_at="2026-12-06T04:03:00+00:00",
    )
    active_one = _reserve_running(
        store,
        "active-one",
        updated_at="2026-12-06T04:02:00+00:00",
    )
    active_two = _reserve_running(
        store,
        "active-two",
        updated_at="2026-12-06T04:01:00+00:00",
    )
    projection = {
        stale.run_id: ("needs_reconciliation", False),
        active_one.run_id: ("needs_reconciliation", True),
        active_two.run_id: ("running", True),
    }

    def snapshot(
        _root: Path,
        row: _RequestRow,
        *,
        allowed_roots: tuple[str, ...] = (),
        worker_status: object = None,
    ) -> WorkflowSnapshot:
        del allowed_roots, worker_status
        workflow_id = row.workflow_id
        run_id = row.run_id
        status, occupied = projection[run_id]
        return WorkflowSnapshot(
            workflow_id=workflow_id,
            run_id=run_id,
            status=status,
            created_at="2026-12-06T04:00:00+00:00",
            updated_at="2026-12-06T04:00:00+00:00",
            worker_state="unknown",
            terminal=False,
            _execution_occupied=occupied,
        )

    monkeypatch.setattr(service_module, "_snapshot", snapshot)
    running = _list_running_workflows(state_root, 2)
    assert {item.run_id for item in running} == {active_one.run_id, active_two.run_id}
