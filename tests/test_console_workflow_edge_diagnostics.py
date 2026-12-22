from __future__ import annotations

import json
from typing import Any

from PySide6.QtWidgets import QApplication, QGraphicsPathItem

from codex_bridge.console import workflow_edge_diagnostics as diagnostics
from codex_bridge.console.workflow_definition_graph_widget import WorkflowDefinitionGraphWidget
from codex_bridge.console.workflow_graph_presentation import WorkflowEdgeSelection
from codex_bridge.console.workflow_graph_widget import WorkflowExecutionGraphWidget

_DEFINITION_SOURCE = "\n".join(
    (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: EdgeDiag, version: 1.0.0}",
        "evaluate: {language: jq, mode: strict}",
        "do:",
        "  - alpha: {set: {value: 1}}",
        "  - beta: {set: {value: 2}}",
    )
)


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _execution_snapshot() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "workflow_id": "workflow-one",
        "run_id": "run-one",
        "workflow_status": "running",
        "coverage": "complete",
        "coverage_reason": None,
        "latest_event_id": 1,
        "snapshot_version": "sha256:" + "1" * 64,
        "truncated": False,
        "counts": {"nodes": 2, "edges": 2, "executions": 0},
        "nodes": [
            {
                "node_id": "/do/0/alpha",
                "operation": "set",
                "parent_scope": "/do",
                "order": 0,
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            },
            {
                "node_id": "/do/1/beta",
                "operation": "set",
                "parent_scope": "/do",
                "order": 1,
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            },
        ],
        "edges": [
            {
                "source": "@scope:/do:entry",
                "target": "/do/0/alpha",
                "kind": "scope_entry",
            },
            {"source": "/do/0/alpha", "target": "/do/1/beta", "kind": "sequence"},
        ],
    }


def _edge_paths(widget: WorkflowDefinitionGraphWidget | WorkflowExecutionGraphWidget):
    return [
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and isinstance(item.data(8), WorkflowEdgeSelection)
    ]


def test_edge_diagnostics_are_disabled_by_default(monkeypatch) -> None:
    _app()
    monkeypatch.delenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, raising=False)
    records: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_write_record", records.append)
    widget = WorkflowExecutionGraphWidget()
    assert widget.set_snapshot("workflow-one", _execution_snapshot())

    assert widget.select_edge(widget.edge_items[0].data(8))
    widget.graph_view.zoom_by(1.1)
    widget.select_edge(None)
    _app().processEvents()

    assert records == []
    widget.close()


def test_definition_edge_diagnostics_capture_selection_lifecycle_and_nonselected_edges(
    monkeypatch,
) -> None:
    app = _app()
    monkeypatch.setenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, "1")
    records: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_write_record", records.append)
    widget = WorkflowDefinitionGraphWidget()
    assert widget.set_source(_DEFINITION_SOURCE)
    paths = _edge_paths(widget)
    assert len(paths) >= 2
    selected = paths[0].data(8)
    other = next(item for item in paths[1:] if item.data(8) != selected)
    hidden_fingerprint = diagnostics._selection_identity(other.data(8))["fingerprint"]

    assert widget.select_edge(selected)
    app.processEvents()
    widget.graph_view.zoom_by(1.1)
    other.setVisible(False)
    widget.clear_edge_selection()
    app.processEvents()
    assert widget.set_source(_DEFINITION_SOURCE.replace("beta", "gamma"))
    app.processEvents()

    events = [str(record["event"]) for record in records]
    assert "set_source.before" in events
    assert "set_source.after" in events
    assert "rebuild.before" in events
    assert "rebuild.after" in events
    assert "selection.before" in events
    assert "selection.after" in events
    assert "selection.after_event_loop" in events
    assert "zoom" in events
    selection_before = next(
        record
        for record in records
        if record["event"] == "selection.before" and record["graph"] == "definition"
    )
    assert selection_before["edge_paths"]
    path_state = selection_before["edge_paths"][0]
    assert path_state["scene_member"] is True
    assert path_state["visible"] is True
    assert isinstance(path_state["effective_opacity"], float)
    assert path_state["pen"] is not None
    assert {"color", "width", "style"} <= set(path_state["pen"])
    assert "path_elements" in path_state
    assert "path_bounds" in path_state
    assert "z" in path_state
    assert selection_before["matching_item_count"] >= 2
    clear_before = [
        record
        for record in records
        if record["event"] == "selection.before" and record["target_edge"] is not None
    ][-1]
    assert any(
        item["identity"]["fingerprint"] == hidden_fingerprint and item["visible"] is False
        for item in clear_before["edge_paths"]
    )
    serialized = json.dumps(records, ensure_ascii=False)
    assert "/do/0/alpha" not in serialized
    assert "value: 1" not in serialized
    widget.close()


def test_execution_edge_diagnostics_capture_selection_zoom_and_run_change(monkeypatch) -> None:
    app = _app()
    monkeypatch.setenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, "1")
    records: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_write_record", records.append)
    widget = WorkflowExecutionGraphWidget()
    snapshot = _execution_snapshot()
    assert widget.set_snapshot("workflow-one", snapshot)
    paths = _edge_paths(widget)
    assert paths
    selected = paths[0].data(8)

    assert widget.select_edge(selected)
    app.processEvents()
    widget.graph_view.zoom_by(1.1)
    widget.select_node(None)
    app.processEvents()
    assert widget.select_edge(selected)
    other_run = dict(snapshot, run_id="run-two", snapshot_version="sha256:" + "2" * 64)
    assert widget.set_snapshot("workflow-one", other_run)

    events = [str(record["event"]) for record in records]
    assert "selection.before" in events
    assert "selection.after" in events
    assert "selection.after_event_loop" in events
    assert "zoom" in events
    assert "run_change.before" in events
    assert "run_change.after" in events
    run_change_after = next(record for record in records if record["event"] == "run_change.after")
    assert run_change_after["selected_edge"] is None
    assert run_change_after["target_edge"] is not None
    serialized = json.dumps(records, ensure_ascii=False)
    assert "/do/0/alpha" not in serialized
    widget.close()
