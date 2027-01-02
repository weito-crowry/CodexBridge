from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from codex_bridge.workflows import debug_session_store as debug_session_store_module
from codex_bridge.workflows.contracts import parse_strict_json
from codex_bridge.workflows.debug_session_store import (
    DebugSessionBinding,
    DebugSessionBindingMismatch,
    DebugSessionClosed,
    DebugSessionConflict,
    DebugSessionDatabaseMissing,
    DebugSessionNotFound,
    DebugSessionSchemaError,
    DebugSessionStaleRevision,
    DebugSessionStorageUnavailable,
    DebugSessionStore,
    InitialDebugBreakpoint,
)
from codex_bridge.workflows.execution_checkpoints import (
    ExecutionCheckpointRunBinding,
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
)

_ROOT_WORKFLOW_ID = "22222222-2222-4222-8222-222222222222"
_CHILD_WORKFLOW_ID = "44444444-4444-4444-8444-444444444444"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _binding() -> ExecutionCheckpointRunBinding:
    run_id = "run-11111111111111111111111111111111"
    return ExecutionCheckpointRunBinding(
        run_id=run_id,
        workflow_id=_ROOT_WORKFLOW_ID,
        execution_id=run_id,
        definition_id="33333333-3333-4333-8333-333333333333",
        definition_revision=4,
        source_sha256=_digest("source"),
        contract_sha256=_digest("contract"),
        binding_digest=_digest("binding"),
        normalized_input_sha256=_digest("input"),
    )


def _identity(
    invocation_id: str,
    *,
    node_pointer: str = "/steps/0",
    execution_id: str | None = None,
) -> NodeInvocationIdentity:
    binding = _binding()
    return NodeInvocationIdentity(
        execution_id=binding.execution_id if execution_id is None else execution_id,
        definition_id=binding.definition_id,
        definition_revision=binding.definition_revision,
        node_pointer=node_pointer,
        iteration_vector=(0,),
        invocation_id=invocation_id,
        ordinal=0,
        scope="workflow",
    )


def _store(
    run_directory: Path,
    *,
    binding: ExecutionCheckpointRunBinding | None = None,
    target_workflow_id: str = _ROOT_WORKFLOW_ID,
) -> DebugSessionStore:
    return DebugSessionStore.initialize_new_database(
        run_directory,
        _binding() if binding is None else binding,
        target_workflow_id=target_workflow_id,
    )


def _pause_on_first_visit(store: DebugSessionStore) -> tuple[str, int]:
    session = store.read_session()
    breakpoint = store.add_breakpoint("/steps/0", expected_revision=session.revision)
    visit = store.record_boundary_visit(
        _identity("first"), expected_revision=breakpoint.session_revision
    )
    assert visit.should_pause
    return visit.visit_key, visit.session_revision


def test_initialization_binding_schema_and_reopen_roundtrip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    session = store.read_session()
    assert session.state == "ACTIVE"
    assert session.revision == 0
    assert store.read_binding() == DebugSessionBinding(_binding(), _ROOT_WORKFLOW_ID)

    reopened = DebugSessionStore.open_existing(
        tmp_path, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID
    )
    assert reopened.read_session() == session
    with sqlite3.connect(tmp_path / "debug_session.sqlite") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)


def test_initial_breakpoints_are_committed_with_initial_session(tmp_path: Path) -> None:
    store = DebugSessionStore.initialize_new_database(
        tmp_path,
        _binding(),
        target_workflow_id=_ROOT_WORKFLOW_ID,
        initial_breakpoints=(InitialDebugBreakpoint("/do/0/agent", scope="do", enabled=True),),
    )

    session, breakpoints = store.read_state()

    assert session.state == "ACTIVE"
    assert session.revision == 0
    assert len(breakpoints) == 1
    assert breakpoints[0].node_pointer == "/do/0/agent"
    assert breakpoints[0].scope == "do"
    assert breakpoints[0].enabled is True


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
        ("workflow_id", "55555555-5555-4555-8555-555555555555"),
        ("execution_id", "run-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"),
        ("definition_id", "66666666-6666-4666-8666-666666666666"),
        ("definition_revision", 5),
        ("source_sha256", _digest("other source")),
        ("contract_sha256", _digest("other contract")),
        ("binding_digest", _digest("other binding")),
        ("normalized_input_sha256", _digest("other input")),
    ],
)
def test_every_root_binding_field_must_match(tmp_path: Path, field: str, value: object) -> None:
    _store(tmp_path)
    wrong = replace(_binding(), **{field: value})
    with pytest.raises(DebugSessionBindingMismatch):
        DebugSessionStore.open_existing(tmp_path, wrong, target_workflow_id=_ROOT_WORKFLOW_ID)


def test_child_target_is_bound_separately_from_root_workflow(tmp_path: Path) -> None:
    store = _store(tmp_path, target_workflow_id=_CHILD_WORKFLOW_ID)
    assert store.read_binding() == DebugSessionBinding(_binding(), _CHILD_WORKFLOW_ID)
    child_identity = _identity("child-first", execution_id="run-cccccccccccccccccccccccccccccccc")
    visit = store.record_boundary_visit(child_identity, expected_revision=0)
    assert visit.status == "OBSERVED"

    with pytest.raises(DebugSessionBindingMismatch):
        DebugSessionStore.open_existing(tmp_path, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID)


def test_missing_and_invalid_schema_fail_closed_without_repair(tmp_path: Path) -> None:
    with pytest.raises(DebugSessionDatabaseMissing):
        DebugSessionStore.open_existing(tmp_path, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID)
    assert not (tmp_path / "debug_session.sqlite").exists()

    _store(tmp_path)
    database = tmp_path / "debug_session.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version=2")
    with pytest.raises(DebugSessionSchemaError):
        DebugSessionStore.open_existing(tmp_path, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID)
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)


def test_breakpoint_add_remove_enable_disable_are_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    added = store.add_breakpoint("/steps/0", expected_revision=0)
    assert added.changed and added.enabled is True and added.session_revision == 1
    duplicate = store.add_breakpoint("/steps/0", expected_revision=0)
    assert not duplicate.changed and duplicate.session_revision == 1
    assert len(store.list_breakpoints()) == 1

    disabled = store.disable_breakpoint(added.breakpoint_id, expected_revision=1)
    assert disabled.changed and disabled.enabled is False and disabled.session_revision == 2
    disabled_again = store.disable_breakpoint(added.breakpoint_id, expected_revision=1)
    assert not disabled_again.changed and disabled_again.session_revision == 2
    enabled = store.enable_breakpoint(added.breakpoint_id, expected_revision=2)
    assert enabled.changed and enabled.enabled is True and enabled.session_revision == 3

    removed = store.remove_breakpoint(added.breakpoint_id, expected_revision=3)
    assert removed.changed and removed.enabled is None and removed.session_revision == 4
    removed_again = store.remove_breakpoint(added.breakpoint_id, expected_revision=0)
    assert not removed_again.changed and removed_again.session_revision == 4
    assert store.list_breakpoints() == ()


def test_stale_revision_and_unexpected_visit_are_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first_visit_key, revision = _pause_on_first_visit(store)
    with pytest.raises(DebugSessionStaleRevision):
        store.add_breakpoint("/steps/1", expected_revision=revision - 1)
    with pytest.raises(DebugSessionConflict):
        store.record_boundary_visit(_identity("unexpected"), expected_revision=revision)
    with pytest.raises(DebugSessionStaleRevision):
        store.record_permission_command(
            _digest("different visit"),
            "CONTINUE",
            expected_revision=revision,
            idempotency_key="wrong-visit",
        )
    assert store.read_session().current_visit_key == first_visit_key


def test_step_pauses_at_next_visit_and_replay_does_not_pause_again(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first_visit_key, revision = _pause_on_first_visit(store)
    command = store.record_permission_command(
        first_visit_key,
        "STEP",
        expected_revision=revision,
        idempotency_key="step-request-1",
    )
    assert store.read_session().state == "PERMIT_RECORDED"
    assert command.recorded_revision == revision + 1

    next_visit = store.record_boundary_visit(
        _identity("second", node_pointer="/steps/1"),
        expected_revision=command.recorded_revision,
    )
    assert next_visit.should_pause
    assert next_visit.status == "PAUSED"
    with pytest.raises(DebugSessionStaleRevision):
        store.record_permission_command(
            first_visit_key,
            "STEP",
            expected_revision=revision,
            idempotency_key="step-request-1",
        )

    replay = store.record_boundary_visit(
        _identity("second", node_pointer="/steps/1"),
        expected_revision=command.recorded_revision,
    )
    assert replay.replay
    assert replay.status == "PAUSED"
    assert replay.should_pause

    first_replay = store.record_boundary_visit(_identity("first"), expected_revision=revision)
    assert first_replay.replay
    assert first_replay.status == "PASSED"
    assert not first_replay.should_pause


def test_continue_stops_only_on_enabled_breakpoint(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first_visit_key, revision = _pause_on_first_visit(store)
    command = store.record_permission_command(
        first_visit_key,
        "CONTINUE",
        expected_revision=revision,
        idempotency_key="continue-request-1",
    )
    next_visit = store.record_boundary_visit(
        _identity("second", node_pointer="/steps/1"),
        expected_revision=command.recorded_revision,
    )
    assert next_visit.status == "OBSERVED"
    assert not next_visit.should_pause


def test_same_permission_idempotency_key_reuses_fixed_send_key_after_reopen(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    visit_key, revision = _pause_on_first_visit(store)
    command = store.record_permission_command(
        visit_key,
        "CONTINUE",
        expected_revision=revision,
        idempotency_key="continue-request-1",
    )
    reopened = DebugSessionStore.open_existing(
        tmp_path, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID
    )
    retry = reopened.record_permission_command(
        visit_key,
        "CONTINUE",
        expected_revision=revision,
        idempotency_key="continue-request-1",
    )
    assert retry == command
    assert reopened.read_pending_permission_command() == command
    assert reopened.read_session().state == "PERMIT_RECORDED"
    payload = parse_strict_json(command.payload_json)
    assert payload["command"] == "CONTINUE"
    assert payload["target_workflow_id"] == _ROOT_WORKFLOW_ID
    assert payload["send_idempotency_key"] == command.send_idempotency_key

    with pytest.raises(DebugSessionConflict):
        reopened.record_permission_command(
            visit_key,
            "STEP",
            expected_revision=revision,
            idempotency_key="continue-request-1",
        )
    with pytest.raises(DebugSessionConflict):
        reopened.record_permission_command(
            visit_key,
            "CONTINUE",
            expected_revision=command.recorded_revision,
            idempotency_key="different-request-key",
        )


def test_competing_breakpoint_cas_writes_have_one_winner(tmp_path: Path) -> None:
    store = _store(tmp_path)

    def add(pointer: str) -> object:
        try:
            return store.add_breakpoint(pointer, expected_revision=0)
        except DebugSessionStaleRevision as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(add, ("/steps/0", "/steps/1")))
    assert sum(not isinstance(item, DebugSessionStaleRevision) for item in results) == 1
    assert sum(isinstance(item, DebugSessionStaleRevision) for item in results) == 1
    assert store.read_session().revision == 1
    assert len(store.list_breakpoints()) == 1


def test_competing_permission_commands_allow_one_command_for_a_visit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    visit_key, revision = _pause_on_first_visit(store)

    def permit(command: Literal["STEP", "CONTINUE"]) -> object:
        try:
            return store.record_permission_command(
                visit_key,
                command,
                expected_revision=revision,
                idempotency_key=f"request-{command.lower()}",
            )
        except DebugSessionStaleRevision as error:
            return error
        except DebugSessionConflict as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(permit, ("STEP", "CONTINUE")))
    rejected = (DebugSessionConflict, DebugSessionStaleRevision)
    assert sum(not isinstance(item, rejected) for item in results) == 1
    assert sum(isinstance(item, rejected) for item in results) == 1
    assert store.read_session().state == "PERMIT_RECORDED"
    assert store.read_pending_permission_command().command in {"STEP", "CONTINUE"}


def test_failed_write_rolls_back_and_reopen_keeps_visit_paused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    visit_key, revision = _pause_on_first_visit(store)

    def fail(stage: str) -> None:
        if stage == "after_command_write":
            raise RuntimeError("private command sentinel")

    with pytest.raises(DebugSessionStorageUnavailable) as error:
        store.record_permission_command(
            visit_key,
            "CONTINUE",
            expected_revision=revision,
            idempotency_key="retry-after-crash",
            _fault_injector=fail,
        )
    assert "private command sentinel" not in str(error.value)

    reopened = DebugSessionStore.open_existing(
        tmp_path, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID
    )
    assert reopened.read_session().state == "PAUSED"
    with pytest.raises(DebugSessionNotFound):
        reopened.read_pending_permission_command()
    committed = reopened.record_permission_command(
        visit_key,
        "CONTINUE",
        expected_revision=revision,
        idempotency_key="retry-after-crash",
    )
    assert committed.send_idempotency_key


def test_malformed_command_json_fails_closed_without_value_leakage(tmp_path: Path) -> None:
    store = _store(tmp_path)
    visit_key, revision = _pause_on_first_visit(store)
    store.record_permission_command(
        visit_key,
        "CONTINUE",
        expected_revision=revision,
        idempotency_key="malformed-json-test",
    )
    with sqlite3.connect(tmp_path / "debug_session.sqlite") as connection:
        connection.execute(
            "UPDATE permission_commands SET command_json = ?",
            ('{"private":"malformed-json-sentinel"',),
        )

    with pytest.raises(DebugSessionStorageUnavailable) as error:
        store.read_pending_permission_command()
    assert "malformed-json-sentinel" not in str(error.value)


def test_malformed_binding_json_is_rejected_without_value_leakage(tmp_path: Path) -> None:
    _store(tmp_path)
    with sqlite3.connect(tmp_path / "debug_session.sqlite") as connection:
        connection.execute(
            "UPDATE run_binding SET binding_json = ?",
            ("{binding-sentinel",),
        )

    with pytest.raises(DebugSessionBindingMismatch) as error:
        DebugSessionStore.open_existing(tmp_path, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID)
    assert "binding-sentinel" not in str(error.value)


def test_existing_run_assets_are_unchanged(tmp_path: Path) -> None:
    checkpoint_store = ExecutionCheckpointStore.initialize_new_database(tmp_path, _binding())
    protected = tmp_path / "execution_checkpoints.sqlite"
    user_asset = tmp_path / "user-owned.bin"
    user_asset.write_bytes(b"keep-this-run-asset\x00\xff")
    before = {protected.name: protected.read_bytes(), user_asset.name: user_asset.read_bytes()}

    _store(tmp_path)

    after = {protected.name: protected.read_bytes(), user_asset.name: user_asset.read_bytes()}
    assert after == before
    assert checkpoint_store.read_binding() == _binding()


def test_database_symlink_is_rejected_without_touching_target(tmp_path: Path) -> None:
    target = tmp_path / "existing.sqlite"
    target.write_bytes(b"preserve-target")
    run_directory = tmp_path / "run"
    run_directory.mkdir()
    database = run_directory / "debug_session.sqlite"
    try:
        database.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"file symlink unavailable: {exc}")

    with pytest.raises(DebugSessionConflict):
        DebugSessionStore.initialize_new_database(
            run_directory, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID
        )
    assert target.read_bytes() == b"preserve-target"


@pytest.mark.parametrize("blocked_name", ["run-directory", "debug_session.sqlite"])
def test_reparse_point_guard_rejects_before_database_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked_name: str
) -> None:
    run_directory = tmp_path / "run"
    run_directory.mkdir()
    blocked = run_directory if blocked_name == "run-directory" else run_directory / blocked_name
    original = debug_session_store_module._is_symlink_or_junction
    monkeypatch.setattr(
        debug_session_store_module,
        "_is_symlink_or_junction",
        lambda path: path == blocked or original(path),
    )

    error_type = (
        DebugSessionStorageUnavailable if blocked_name == "run-directory" else DebugSessionConflict
    )
    with pytest.raises(error_type):
        DebugSessionStore.initialize_new_database(
            run_directory, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID
        )
    assert not (run_directory / "debug_session.sqlite").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction behavior")
def test_run_directory_junction_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    junction = tmp_path / "run-junction"
    completed = subprocess.run(
        ["cmd.exe", "/d", "/c", f'mklink /J "{junction}" "{target}"'],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip("junction creation is unavailable")

    with pytest.raises(DebugSessionStorageUnavailable):
        DebugSessionStore.initialize_new_database(
            junction, _binding(), target_workflow_id=_ROOT_WORKFLOW_ID
        )
    assert list(target.iterdir()) == []


def test_close_is_terminal_and_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    closed = store.close(expected_revision=0)
    assert closed.state == "CLOSED" and closed.revision == 1
    assert store.close(expected_revision=0) == closed
    with pytest.raises(DebugSessionClosed):
        store.add_breakpoint("/steps/0", expected_revision=1)
    with pytest.raises(DebugSessionClosed):
        store.record_boundary_visit(_identity("after-close"), expected_revision=1)
