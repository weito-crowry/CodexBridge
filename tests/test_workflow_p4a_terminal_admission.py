from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codex_bridge.workflows.diagnostic_log import read_lifecycle_events
from codex_bridge.workflows.service import (
    WorkflowConcurrencyConflict,
    WorkflowServiceUnavailable,
    _assert_strict_admission_capacity,
)
from codex_bridge.workflows.strict_requests import (
    StrictWorkflowRequestConflict,
    StrictWorkflowRequestError,
    StrictWorkflowRequestInput,
    StrictWorkflowRequestReservation,
    StrictWorkflowRequestStore,
)

_CREATED_AT = "2026-12-06T04:00:00+00:00"


def _strict_reservation(
    store: StrictWorkflowRequestStore,
    *,
    suffix: str,
    run_format_version: int,
) -> tuple[StrictWorkflowRequestReservation, str]:
    identity = hashlib.sha256(suffix.encode("utf-8")).hexdigest()
    graph_sha256 = "e" * 64 if run_format_version == 3 else None
    store.reserve_strict(
        StrictWorkflowRequestInput(
            client_request_id=f"p4a-request-{suffix}-0001",
            workflow_id=f"22222222-2222-4222-8222-{identity[-12:]}",
            run_id=f"run-{identity[:32]}",
            request_digest="a" * 64,
            definition_id=f"33333333-3333-4333-8333-{identity[-12:]}",
            definition_revision=1,
            source_sha256="b" * 64,
            contract_sha256="c" * 64,
            binding_digest="d" * 64,
            normalized_input_sha256="f" * 64,
            created_at=_CREATED_AT,
            run_format_version=run_format_version,
            graph_sha256=graph_sha256,
        )
    )
    run_id = f"run-{identity[:32]}"
    (store._state_root / run_id).mkdir()
    store.update_state(run_id, "running")
    reservation = store.read_binding(run_id)
    assert reservation is not None
    with sqlite3.connect(store._database_path(required=True)) as connection:
        updated_at = str(
            connection.execute(
                "SELECT updated_at FROM workflow_requests WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0]
        )
    return reservation, updated_at


def _promote(
    store: StrictWorkflowRequestStore,
    reservation: StrictWorkflowRequestReservation,
    *,
    user_version: int,
    updated_at: str,
    terminal_state: str,
) -> bool:
    return store.promote_terminal_state(
        client_request_id=reservation.client_request_id,
        workflow_id=reservation.workflow_id,
        run_id=reservation.run_id,
        request_digest=reservation.request_digest,
        created_at=reservation.created_at,
        observed_state=reservation.state,
        observed_updated_at=updated_at,
        terminal_state=terminal_state,
        expected_user_version=user_version,
        expected_binding=reservation,
    )


@pytest.mark.parametrize(
    ("schema_version", "run_format_version", "terminal_state"),
    [
        (1, 2, "succeeded"),
        (2, 2, "failed"),
        (2, 3, "failed_to_start"),
    ],
)
def test_verified_terminal_promotion_commits_once_and_is_idempotent(
    tmp_path: Path,
    schema_version: int,
    run_format_version: int,
    terminal_state: str,
) -> None:
    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=schema_version)
    reservation, original_updated_at = _strict_reservation(
        store,
        suffix=f"{schema_version}{run_format_version}{terminal_state[0]}",
        run_format_version=run_format_version,
    )

    updated = _promote(
        store,
        reservation,
        user_version=schema_version,
        updated_at=original_updated_at,
        terminal_state=terminal_state,
    )
    assert updated is True
    promoted = store.read_binding(reservation.run_id)
    assert promoted is not None
    assert promoted.state == terminal_state

    updated_again = _promote(
        store,
        reservation,
        user_version=schema_version,
        updated_at=original_updated_at,
        terminal_state=terminal_state,
    )
    assert updated_again is False
    assert store.read_binding(reservation.run_id) == promoted


def test_terminal_promotion_rejects_changed_timestamp_or_binding(
    tmp_path: Path,
) -> None:
    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=2)
    reservation, observed_updated_at = _strict_reservation(
        store, suffix="cas0001", run_format_version=3
    )
    database = tmp_path / "state" / "requests.sqlite"

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE workflow_requests SET updated_at = ? WHERE run_id = ?",
            ("2026-12-06T05:00:00+00:00", reservation.run_id),
        )
    with pytest.raises(StrictWorkflowRequestConflict):
        _promote(
            store,
            reservation,
            user_version=2,
            updated_at=observed_updated_at,
            terminal_state="succeeded",
        )
    current = store.read_binding(reservation.run_id)
    assert current is not None and current.state == "running"

    with pytest.raises(StrictWorkflowRequestConflict):
        store.promote_terminal_state(
            client_request_id=reservation.client_request_id,
            workflow_id=reservation.workflow_id,
            run_id=reservation.run_id,
            request_digest=reservation.request_digest,
            created_at=reservation.created_at,
            observed_state="running",
            observed_updated_at="2026-12-06T05:00:00+00:00",
            terminal_state="succeeded",
            expected_user_version=2,
            expected_binding=replace(reservation, binding_digest="0" * 64),
        )
    assert store.read_binding(reservation.run_id) == current

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE workflow_requests SET request_digest = ? WHERE run_id = ?",
            ("9" * 64, reservation.run_id),
        )
    with pytest.raises(StrictWorkflowRequestConflict):
        store.promote_terminal_state(
            client_request_id=reservation.client_request_id,
            workflow_id=reservation.workflow_id,
            run_id=reservation.run_id,
            request_digest=reservation.request_digest,
            created_at=reservation.created_at,
            observed_state="running",
            observed_updated_at="2026-12-06T05:00:00+00:00",
            terminal_state="succeeded",
            expected_user_version=2,
            expected_binding=reservation,
        )
    assert _request_state(store, reservation.client_request_id) == "running"


def _legacy_request(
    store: StrictWorkflowRequestStore,
    *,
    suffix: str,
    state: str,
) -> tuple[str, str]:
    identity = hashlib.sha256(suffix.encode("utf-8")).hexdigest()
    request_id = f"p4a-legacy-{suffix}-0001"
    run_id = f"run-{identity[:32]}"
    with sqlite3.connect(store._database_path(required=True)) as connection:
        connection.execute(
            "INSERT INTO workflow_requests "
            "(client_request_id, workflow_id, run_id, request_digest, "
            "state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                f"44444444-4444-4444-8444-{identity[-12:]}",
                run_id,
                identity,
                state,
                _CREATED_AT,
                _CREATED_AT,
            ),
        )
    (store._state_root / run_id).mkdir()
    return request_id, run_id


def test_post_capacity_scan_promotes_verified_terminals_once_but_default_stays_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=2)
    strict_reservation, _ = _strict_reservation(
        store,
        suffix="strict-v3",
        run_format_version=3,
    )
    strict_v2_reservation, _ = _strict_reservation(
        store,
        suffix="strict-v2",
        run_format_version=2,
    )
    legacy_request_id, legacy_run_id = _legacy_request(store, suffix="terminal", state="running")
    active_request_id, _ = _legacy_request(store, suffix="active", state="needs_reconciliation")
    active_workspace = tmp_path / "active-workspace"
    active_workspace.mkdir()
    requested_workspace = tmp_path / "requested-workspace"
    requested_workspace.mkdir()
    observed: list[str] = []

    def inspect(_root: Path, row: Any, **_kwargs: Any) -> SimpleNamespace:
        observed.append(row.client_request_id)
        if row.client_request_id == strict_reservation.client_request_id:
            return SimpleNamespace(
                status="succeeded",
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=SimpleNamespace(run_format_version=3),
                _verified_request_binding=strict_reservation,
                _verified_workspace=None,
            )
        if row.client_request_id == strict_v2_reservation.client_request_id:
            return SimpleNamespace(
                status="failed",
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=SimpleNamespace(run_format_version=2),
                _verified_request_binding=strict_v2_reservation,
                _verified_workspace=None,
            )
        if row.client_request_id == legacy_request_id:
            return SimpleNamespace(
                status="failed_to_start",
                _strict_verified=False,
                _strict_candidate=False,
                _strict_metadata=None,
                _verified_request_binding=None,
                _verified_workspace=None,
            )
        return SimpleNamespace(
            status="needs_reconciliation",
            _strict_verified=False,
            _strict_candidate=False,
            _strict_metadata=None,
            _verified_request_binding=None,
            _verified_workspace=active_workspace,
        )

    monkeypatch.setattr(service_module, "_inspect_run", inspect)

    _assert_strict_admission_capacity(
        tmp_path / "state",
        str(requested_workspace),
        (str(tmp_path),),
    )
    assert _request_state(store, strict_reservation.client_request_id) == "running"
    assert _request_state(store, legacy_request_id) == "running"

    _assert_strict_admission_capacity(
        tmp_path / "state",
        str(requested_workspace),
        (str(tmp_path),),
        promote_terminal_states=True,
        request_schema_version=2,
    )
    assert _request_state(store, strict_reservation.client_request_id) == "succeeded"
    assert _request_state(store, strict_v2_reservation.client_request_id) == "failed"
    assert _request_state(store, legacy_request_id) == "failed_to_start"
    assert _request_state(store, active_request_id) == "needs_reconciliation"
    for reservation, expected_state in (
        (strict_reservation, "succeeded"),
        (strict_v2_reservation, "failed"),
    ):
        events = read_lifecycle_events(
            store._state_root / reservation.run_id,
            source="bridge",
            expected_run_id=reservation.run_id,
        )
        assert events is not None
        assert (
            sum(
                event.get("event") == "workflow_state_changed"
                and event.get("previous_state") == "running"
                and event.get("state") == expected_state
                for event in events
            )
            == 1
        )
    legacy_events = read_lifecycle_events(
        store._state_root / legacy_run_id,
        source="bridge",
        expected_run_id=legacy_run_id,
    )
    assert legacy_events is not None
    assert (
        sum(
            event.get("event") == "workflow_state_changed"
            and event.get("previous_state") == "running"
            and event.get("state") == "failed_to_start"
            for event in legacy_events
        )
        == 1
    )
    assert len(observed) == 8

    observed.clear()
    _assert_strict_admission_capacity(
        tmp_path / "state",
        str(requested_workspace),
        (str(tmp_path),),
        promote_terminal_states=True,
        request_schema_version=2,
    )
    assert observed == [active_request_id]
    assert _request_state(store, active_request_id) == "needs_reconciliation"


def _request_state(store: StrictWorkflowRequestStore, client_request_id: str) -> str:
    with sqlite3.connect(store._database_path(required=True)) as connection:
        row = connection.execute(
            "SELECT state FROM workflow_requests WHERE client_request_id = ?",
            (client_request_id,),
        ).fetchone()
    assert row is not None
    return str(row[0])


def _verified_terminal(
    reservation: StrictWorkflowRequestReservation,
    status: str = "succeeded",
) -> SimpleNamespace:
    return SimpleNamespace(
        status=status,
        _strict_verified=True,
        _strict_candidate=True,
        _strict_metadata=SimpleNamespace(run_format_version=reservation.run_format_version),
        _verified_request_binding=reservation,
        _verified_workspace=None,
    )


def test_terminal_promotion_is_committed_even_when_capacity_still_rejects_post(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "_MAX_ACTIVE_WORKFLOWS", 2)
    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=2)
    terminal, _ = _strict_reservation(
        store,
        suffix="terminal-v2",
        run_format_version=2,
    )
    first_active, _ = _legacy_request(store, suffix="active-one", state="running")
    second_active, _ = _legacy_request(store, suffix="active-two", state="running")
    workspaces = [tmp_path / "first-active", tmp_path / "second-active"]
    for workspace in workspaces:
        workspace.mkdir()
    requested_workspace = tmp_path / "requested"
    requested_workspace.mkdir()

    def inspect(_root: Path, row: Any, **_kwargs: Any) -> SimpleNamespace:
        if row.client_request_id == terminal.client_request_id:
            return _verified_terminal(terminal, "failed")
        index = 0 if row.client_request_id == first_active else 1
        return SimpleNamespace(
            status="running",
            _strict_verified=False,
            _strict_candidate=False,
            _strict_metadata=None,
            _verified_request_binding=None,
            _verified_workspace=workspaces[index],
        )

    monkeypatch.setattr(service_module, "_inspect_run", inspect)
    with pytest.raises(WorkflowConcurrencyConflict):
        _assert_strict_admission_capacity(
            tmp_path / "state",
            str(requested_workspace),
            (str(tmp_path),),
            promote_terminal_states=True,
            request_schema_version=2,
        )

    assert _request_state(store, terminal.client_request_id) == "failed"
    assert _request_state(store, first_active) == "running"
    assert _request_state(store, second_active) == "running"


def test_terminal_promotion_is_committed_before_workspace_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=2)
    terminal_id, _ = _legacy_request(store, suffix="workspace-terminal", state="running")
    active_id, _ = _legacy_request(store, suffix="workspace-active", state="running")
    with sqlite3.connect(store._database_path(required=True)) as connection:
        connection.execute(
            "UPDATE workflow_requests SET created_at = ? WHERE client_request_id = ?",
            ("2026-12-06T06:00:00+00:00", terminal_id),
        )
        connection.execute(
            "UPDATE workflow_requests SET created_at = ? WHERE client_request_id = ?",
            ("2026-12-06T05:00:00+00:00", active_id),
        )
    requested_workspace = tmp_path / "requested"
    requested_workspace.mkdir()

    def inspect(_root: Path, row: Any, **_kwargs: Any) -> SimpleNamespace:
        if row.client_request_id == terminal_id:
            return SimpleNamespace(
                status="succeeded",
                _strict_verified=False,
                _strict_candidate=False,
                _strict_metadata=None,
                _verified_request_binding=None,
                _verified_workspace=None,
            )
        assert row.client_request_id == active_id
        return SimpleNamespace(
            status="running",
            _strict_verified=False,
            _strict_candidate=False,
            _strict_metadata=None,
            _verified_request_binding=None,
            _verified_workspace=requested_workspace,
        )

    monkeypatch.setattr(service_module, "_inspect_run", inspect)
    with pytest.raises(WorkflowConcurrencyConflict):
        _assert_strict_admission_capacity(
            tmp_path / "state",
            str(requested_workspace),
            (str(tmp_path),),
            promote_terminal_states=True,
            request_schema_version=2,
        )

    assert _request_state(store, terminal_id) == "succeeded"
    assert _request_state(store, active_id) == "running"


def test_managed_worker_starting_without_pid_blocks_terminal_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows.manager import WorkflowWorkerStatus

    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=2)
    reservation, _ = _strict_reservation(
        store,
        suffix="manager-starting",
        run_format_version=3,
    )
    requested_workspace = tmp_path / "requested"
    requested_workspace.mkdir()

    class Manager:
        def get_status(self, run_id: str) -> WorkflowWorkerStatus:
            return WorkflowWorkerStatus(
                run_id=run_id,
                state="running",
                pid=None,
                returncode=None,
            )

    monkeypatch.setattr(
        service_module,
        "_inspect_run",
        lambda *_args, **_kwargs: _verified_terminal(reservation),
    )
    with pytest.raises(WorkflowConcurrencyConflict):
        _assert_strict_admission_capacity(
            tmp_path / "state",
            str(requested_workspace),
            (str(tmp_path),),
            promote_terminal_states=True,
            request_schema_version=2,
            worker_manager=Manager(),  # type: ignore[arg-type]
        )

    assert _request_state(store, reservation.client_request_id) == "running"


def test_d6_terminal_projection_carries_fresh_reserved_binding_only_for_terminal_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=2)
    reservation, _ = _strict_reservation(
        store,
        suffix="d6-projection-binding",
        run_format_version=3,
    )

    def inspection(status: str) -> Any:
        return service_module._RunInspection(
            status,
            "completed",
            None,
            None,
            None,
            _CREATED_AT,
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=service_module._StrictRunMetadata(run_format_version=3),
        )

    def verified_projection(*_args: Any, **kwargs: Any) -> Any:
        kwargs["verified_bindings"].append(reservation)
        return inspection("succeeded")

    monkeypatch.setattr(
        service_module,
        "_inspect_d6_reserved_run_impl",
        verified_projection,
    )
    terminal = service_module._inspect_d6_reserved_run(
        tmp_path / "state",
        tmp_path / reservation.run_id,
        SimpleNamespace(),
        b"manifest",
        updated_at=_CREATED_AT,
        worker_status=None,
    )
    assert terminal.status == "succeeded"
    assert terminal._verified_request_binding is reservation

    def uncertain_projection(*_args: Any, **kwargs: Any) -> Any:
        kwargs["verified_bindings"].append(reservation)
        return inspection("needs_reconciliation")

    monkeypatch.setattr(
        service_module,
        "_inspect_d6_reserved_run_impl",
        uncertain_projection,
    )
    uncertain = service_module._inspect_d6_reserved_run(
        tmp_path / "state",
        tmp_path / reservation.run_id,
        SimpleNamespace(),
        b"manifest",
        updated_at=_CREATED_AT,
        worker_status=None,
    )
    assert uncertain._verified_request_binding is None


def test_invalid_strict_terminal_verification_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=1)
    reservation, _ = _strict_reservation(
        store,
        suffix="invalid-strict",
        run_format_version=2,
    )
    requested_workspace = tmp_path / "requested"
    requested_workspace.mkdir()
    invalid = _verified_terminal(reservation)
    invalid._strict_verified = False
    monkeypatch.setattr(service_module, "_inspect_run", lambda *_args, **_kwargs: invalid)

    with pytest.raises(WorkflowConcurrencyConflict):
        _assert_strict_admission_capacity(
            tmp_path / "state",
            str(requested_workspace),
            (str(tmp_path),),
            promote_terminal_states=True,
            request_schema_version=1,
        )
    assert _request_state(store, reservation.client_request_id) == "running"


def test_compare_and_set_race_and_writer_failure_do_not_release_capacity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    store = StrictWorkflowRequestStore(tmp_path / "state")
    store.initialize_new_database(schema_version=2)
    reservation, _ = _strict_reservation(
        store,
        suffix="writer-failure",
        run_format_version=3,
    )
    requested_workspace = tmp_path / "requested"
    requested_workspace.mkdir()

    def mutate_observation(_root: Path, row: Any, **_kwargs: Any) -> SimpleNamespace:
        with sqlite3.connect(store._database_path(required=True)) as connection:
            connection.execute(
                "UPDATE workflow_requests SET updated_at = ? WHERE run_id = ?",
                ("2026-12-06T05:00:00+00:00", row.run_id),
            )
        return _verified_terminal(reservation)

    monkeypatch.setattr(service_module, "_inspect_run", mutate_observation)
    with pytest.raises(WorkflowConcurrencyConflict):
        _assert_strict_admission_capacity(
            tmp_path / "state",
            str(requested_workspace),
            (str(tmp_path),),
            promote_terminal_states=True,
            request_schema_version=2,
        )
    assert _request_state(store, reservation.client_request_id) == "running"

    monkeypatch.setattr(
        service_module,
        "_inspect_run",
        lambda *_args, **_kwargs: _verified_terminal(reservation),
    )

    def fail_write(*_args: Any, **_kwargs: Any) -> bool:
        raise StrictWorkflowRequestError("safe failure")

    monkeypatch.setattr(StrictWorkflowRequestStore, "promote_terminal_state", fail_write)
    with pytest.raises(WorkflowServiceUnavailable):
        _assert_strict_admission_capacity(
            tmp_path / "state",
            str(requested_workspace),
            (str(tmp_path),),
            promote_terminal_states=True,
            request_schema_version=2,
        )
    assert _request_state(store, reservation.client_request_id) == "running"
