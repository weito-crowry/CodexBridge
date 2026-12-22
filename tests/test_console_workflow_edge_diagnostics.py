from __future__ import annotations

import gc
import json
import weakref
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsPathItem, QGraphicsScene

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


def _execution_switch_snapshot() -> dict[str, Any]:
    snapshot = _execution_snapshot()
    branch_targets = ("/do/1/first", "/do/2/second", "/do/3/fallback")
    snapshot["nodes"] = [
        {
            "node_id": "/do/0/choose",
            "operation": "switch",
            "parent_scope": "/do",
            "order": 0,
            "state": "unknown",
            "completion_observed": False,
            "executions": [],
        },
        *(
            {
                "node_id": node_id,
                "operation": "set",
                "parent_scope": "/do",
                "order": index + 1,
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            }
            for index, node_id in enumerate(branch_targets)
        ),
    ]
    snapshot["edges"] = [
        {
            "source": "/do/0/choose",
            "target": node_id,
            "kind": "branch",
            "label": label,
        }
        for node_id, label in zip(branch_targets, ("first", "second", "fallback"), strict=True)
    ]
    snapshot["counts"] = {"nodes": 4, "edges": 3, "executions": 0}
    return snapshot


def _definition_switch_source() -> str:
    return "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: EdgeDiag, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - choose:",
            "      switch:",
            '        - first: {when: "${ .route }", then: alpha}',
            '        - second: {when: "${ .route }", then: beta}',
            "        - default: {then: fallback}",
            "  - alpha: {set: {value: 1}}",
            "  - beta: {set: {value: 2}}",
            "  - fallback: {set: {value: 3}}",
        )
    )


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


def test_edge_diagnostics_trace_base_events_and_compare_scene_indexes(monkeypatch) -> None:
    app = _app()
    monkeypatch.setenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, "1")
    records: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_write_record", records.append)
    widget = WorkflowDefinitionGraphWidget()
    assert widget.set_source(_DEFINITION_SOURCE)
    widget.show()
    app.processEvents()
    paths = [
        item
        for item in _edge_paths(widget)
        if type(item).__name__ == "_DiagnosticWorkflowEdgePathItem"
    ]
    assert paths
    target = paths[0].data(8)
    assert isinstance(target, WorkflowEdgeSelection)
    point = paths[0].path().pointAtPercent(0.5)
    viewport_point = widget.graph_view.mapFromScene(point)

    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=viewport_point)
    app.processEvents()

    events = [str(record["event"]) for record in records]
    for event in (
        "mouse.press.before_base",
        "mouse.press.after_base",
        "mouse.release.before_base",
        "mouse.release.after_base",
    ):
        assert event in events
    assert widget._selected_edge == target

    for index_method in (
        QGraphicsScene.ItemIndexMethod.BspTreeIndex,
        QGraphicsScene.ItemIndexMethod.NoIndex,
    ):
        widget.graph_scene.setItemIndexMethod(index_method)
        assert widget.clear_edge_selection() is None
        assert widget.select_edge(target)
        diagnostic = records[-2]
        assert diagnostic["event"] == "selection.before"
        assert diagnostic["retained_edge_path_count"] == len(
            widget.graph_view._workflow_edge_diagnostic_refs
        )
        assert diagnostic["retained_scene_member_missing_from_index_count"] == 0
        assert (
            diagnostic["retained_scene_member_count"]
            == diagnostic["retained_scene_index_member_count"]
        )
        assert all(
            item["scene_member"] is True and item["scene_index_member"] is True
            for item in diagnostic["retained_edge_paths"]
        )

    widget.close()


def test_edge_diagnostics_record_actual_scene_detach_and_retained_wrapper(monkeypatch) -> None:
    _app()
    monkeypatch.setenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, "1")
    records: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_write_record", records.append)
    widget = WorkflowDefinitionGraphWidget()
    assert widget.set_source(_DEFINITION_SOURCE)
    item = next(
        path
        for path in _edge_paths(widget)
        if type(path).__name__ == "_DiagnosticWorkflowEdgePathItem"
    )
    selection = item.data(8)
    pointer = diagnostics._cpp_pointer(item)
    assert pointer is not None

    widget.graph_scene.removeItem(item)
    diagnostics.record_workflow_edge_diagnostics(
        widget.graph_view,
        graph="definition",
        event="probe.after_remove",
        target=selection,
        include_retained_edge_paths=True,
    )

    scene_change_records = [
        record for record in records if record["event"] == "edge_item.scene_change"
    ]
    assert [record["phase"] for record in scene_change_records] == ["before", "after"]
    before, after = scene_change_records
    assert before["item_cpp_pointer"] == after["item_cpp_pointer"] == hex(pointer)
    assert before["previous_scene_member"] is True
    assert before["current_scene_member"] is True
    assert after["previous_scene_member"] is False
    assert after["current_scene_member"] is False
    retained = records[-1]
    matching = next(
        path for path in retained["retained_edge_paths"] if path["cpp_pointer"] == hex(pointer)
    )
    assert matching["wrapper_valid"] is True
    assert matching["scene_member"] is False
    assert matching["scene_index_member"] is False

    other_scene = QGraphicsScene()
    other_scene.addItem(item)
    diagnostics.record_workflow_edge_diagnostics(
        widget.graph_view,
        graph="definition",
        event="probe.after_scene_change",
        target=selection,
        include_retained_edge_paths=True,
    )
    moved = next(
        path for path in records[-1]["retained_edge_paths"] if path["cpp_pointer"] == hex(pointer)
    )
    assert moved["scene_member"] is False
    assert moved["scene_index_member"] is False
    assert moved["attached_scene_member"] is True
    assert moved["attached_scene_index_member"] is True
    other_scene.removeItem(item)
    widget.close()


def test_execution_edge_diagnostics_trace_mouse_base_events(monkeypatch) -> None:
    app = _app()
    monkeypatch.setenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, "1")
    records: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_write_record", records.append)
    widget = WorkflowExecutionGraphWidget()
    assert widget.set_snapshot("workflow-one", _execution_snapshot())
    widget.show()
    app.processEvents()
    item = next(
        path
        for path in _edge_paths(widget)
        if type(path).__name__ == "_DiagnosticWorkflowEdgePathItem"
    )
    target = item.data(8)
    assert isinstance(target, WorkflowEdgeSelection)
    viewport_point = widget.graph_view.mapFromScene(item.path().pointAtPercent(0.5))

    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=viewport_point)
    app.processEvents()

    event_pairs = {(str(record["graph"]), str(record["event"])) for record in records}
    for event in (
        "mouse.press.before_base",
        "mouse.press.after_base",
        "mouse.release.before_base",
        "mouse.release.after_base",
    ):
        assert ("execution", event) in event_pairs
    assert widget._selected_edge == target
    widget.close()


def test_execution_edge_diagnostics_track_switch_trunk_and_branches(monkeypatch) -> None:
    _app()
    monkeypatch.setenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, "1")
    records: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_write_record", records.append)
    widget = WorkflowExecutionGraphWidget()
    assert widget.set_snapshot("workflow-one", _execution_switch_snapshot())

    diagnostics.record_workflow_edge_diagnostics(
        widget.graph_view,
        graph="execution",
        event="switch.snapshot",
        include_retained_edge_paths=True,
    )

    record = records[-1]
    identities = [
        item["identity"] for item in record["retained_edge_paths"] if item["wrapper_valid"] is True
    ]
    assert sum(identity["kind"] == "switch_trunk" for identity in identities) == 1
    assert sum(identity["kind"] == "branch" for identity in identities) == 3
    assert record["retained_scene_member_missing_from_index_count"] == 0
    widget.close()


def test_definition_edge_diagnostics_track_switch_trunk_and_branches(monkeypatch) -> None:
    _app()
    monkeypatch.setenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, "1")
    records: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_write_record", records.append)
    widget = WorkflowDefinitionGraphWidget()
    assert widget.set_source(_definition_switch_source())

    diagnostics.record_workflow_edge_diagnostics(
        widget.graph_view,
        graph="definition",
        event="switch.snapshot",
        include_retained_edge_paths=True,
    )

    record = records[-1]
    identities = [
        item["identity"] for item in record["retained_edge_paths"] if item["wrapper_valid"] is True
    ]
    assert sum(identity["kind"] == "switch_trunk" for identity in identities) == 1
    assert sum(identity["kind"] == "branch" for identity in identities) == 3
    assert record["retained_scene_member_missing_from_index_count"] == 0
    widget.close()


def test_definition_graph_retains_edge_path_wrappers_until_rebuild(monkeypatch) -> None:
    _app()
    monkeypatch.setenv(diagnostics.DIAGNOSTICS_ENVIRONMENT_VARIABLE, "1")
    widget = WorkflowDefinitionGraphWidget()
    assert widget.set_source(_definition_switch_source())

    paths = [item for item in _edge_paths(widget) if item.data(0) != "edge_arrowhead"]
    assert len(paths) == len(widget._edge_items)
    assert sum(item.data(8).is_trunk for item in paths) == 1
    assert sum(item.data(8).kind == "branch" for item in paths) == 3
    path_refs = [weakref.ref(item) for item in paths]
    del paths
    gc.collect()

    retained = [item_ref() for item_ref in path_refs]
    assert all(item is not None for item in retained)
    assert all(item.scene() is widget.graph_scene for item in retained if item is not None)
    assert all(
        any(item is retained_item for retained_item in widget._edge_items)
        for item in retained
        if item is not None
    )

    assert widget.set_source(_DEFINITION_SOURCE)
    rebuilt_paths = [item for item in _edge_paths(widget) if item.data(0) != "edge_arrowhead"]
    assert len(rebuilt_paths) == len(widget._edge_items)
    assert all(item.scene() is widget.graph_scene for item in widget._edge_items)
    widget.close()
