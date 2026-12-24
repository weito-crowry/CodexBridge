from __future__ import annotations

from pathlib import Path

import pytest

from codex_bridge.workflows.definition_layouts import WorkflowDefinitionLayoutStore
from codex_bridge.workflows.definitions import DefinitionRepositoryUnavailable
from codex_bridge.workflows.execution_layout_pins import (
    ExecutionLayoutPin,
    WorkflowExecutionLayoutPinStore,
)

_DEFINITION_ID = "00000000-0000-4000-8000-000000000101"
_VALID_NODES = {"/do": {"/do/0/work"}}


def _save_layout(state_root: Path, expected: int, x: int = 40) -> int:
    saved = WorkflowDefinitionLayoutStore(state_root).save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=expected,
        layout={
            "schema_version": 1,
            "scopes": {"/do": {"/do/0/work": {"x": x, "y": 60}}},
        },
        valid_nodes_by_scope=_VALID_NODES,
    )
    return saved.layout_revision


def _pin(
    store: WorkflowExecutionLayoutPinStore,
    execution_id: str,
    *,
    definition_id: str = _DEFINITION_ID,
) -> ExecutionLayoutPin:
    return store.pin_latest(
        execution_id=execution_id,
        workflow_id=f"workflow-{execution_id}",
        definition_id=definition_id,
        definition_revision=1,
    )


def test_pin_is_immutable_for_an_execution_and_next_execution_reads_new_revision(
    tmp_path: Path,
) -> None:
    pins = WorkflowExecutionLayoutPinStore(tmp_path)
    assert _save_layout(tmp_path, 0) == 1

    first = _pin(pins, "run-first")
    assert first.state == "pinned"
    assert first.layout_revision == 1

    assert _save_layout(tmp_path, 1, 80) == 2
    resumed = _pin(pins, "run-first")
    next_run = _pin(pins, "run-next")
    assert resumed.layout_revision == 1
    assert next_run.layout_revision == 2


def test_revision_zero_is_an_explicit_pin_even_after_a_layout_is_saved(tmp_path: Path) -> None:
    pins = WorkflowExecutionLayoutPinStore(tmp_path)
    first = _pin(pins, "run-empty")
    assert first.state == "pinned"
    assert first.layout_revision == 0

    assert _save_layout(tmp_path, 0) == 1
    resumed = _pin(pins, "run-empty")
    later_run = _pin(pins, "run-with-layout")
    assert resumed.layout_revision == 0
    assert later_run.layout_revision == 1


def test_d6_child_has_an_independent_execution_pin(tmp_path: Path) -> None:
    pins = WorkflowExecutionLayoutPinStore(tmp_path)
    assert _save_layout(tmp_path, 0) == 1
    root = _pin(pins, "root-run")
    assert root.layout_revision == 1

    assert _save_layout(tmp_path, 1, 80) == 2
    child = _pin(pins, "child-run")
    assert child.layout_revision == 2


def test_layout_store_failure_is_persisted_as_unavailable(tmp_path: Path, monkeypatch) -> None:
    def fail(_self: WorkflowDefinitionLayoutStore, _definition_id: str, _revision: int) -> int:
        raise OSError("layout store unavailable")

    monkeypatch.setattr(WorkflowDefinitionLayoutStore, "latest_revision_number", fail)
    pins = WorkflowExecutionLayoutPinStore(tmp_path)
    first = _pin(pins, "run-unavailable")
    assert first.state == "unavailable"
    assert first.layout_revision is None

    monkeypatch.undo()
    assert _save_layout(tmp_path, 0) == 1
    resumed = _pin(pins, "run-unavailable")
    assert resumed.state == "unavailable"
    assert resumed.layout_revision is None


def test_read_of_missing_pin_store_does_not_create_it(tmp_path: Path) -> None:
    state_root = tmp_path / "missing-state"
    pins = WorkflowExecutionLayoutPinStore(state_root)
    result = pins.get(
        execution_id="legacy-run",
        workflow_id="workflow-legacy",
        definition_id=_DEFINITION_ID,
        definition_revision=1,
    )
    assert result is None
    assert not state_root.exists()


def test_pin_store_write_failure_leaves_no_row_for_projection_to_identify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "unwritable-state"
    pins = WorkflowExecutionLayoutPinStore(state_root)

    def fail_path(*, create: bool) -> Path | None:
        assert create is True
        raise DefinitionRepositoryUnavailable("pin storage is unavailable")

    monkeypatch.setattr(pins, "_database_path", fail_path)
    with pytest.raises(DefinitionRepositoryUnavailable):
        _pin(pins, "run-without-persisted-pin")

    monkeypatch.undo()
    assert (
        pins.get(
            execution_id="run-without-persisted-pin",
            workflow_id="workflow-run-without-persisted-pin",
            definition_id=_DEFINITION_ID,
            definition_revision=1,
        )
        is None
    )
