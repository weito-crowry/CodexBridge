from __future__ import annotations

from pathlib import Path
from uuid import UUID

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QTransform
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsPathItem

from codex_bridge.console.workflow_definition_graph_model import parse_workflow_definition_graph
from codex_bridge.console.workflow_definition_graph_widget import WorkflowDefinitionGraphWidget
from codex_bridge.console.workflow_graph_presentation import (
    WorkflowEdgeSelection,
    shape_port_point,
    workflow_custom_port_coordinates,
    workflow_edge_selection_identities,
    workflow_standard_port_candidates,
)
from codex_bridge.workflows import definition_api, definition_layouts
from codex_bridge.workflows.definition_layout_projection import (
    definition_layout_edge_display_endpoints_by_scope,
)
from codex_bridge.workflows.definitions import WorkflowDefinitionRepository

_APP: QApplication | None = None


def _app() -> QApplication:
    global _APP
    instance = QApplication.instance()
    if isinstance(instance, QApplication):
        _APP = instance
    elif _APP is None:
        _APP = QApplication([])
    return _APP


def _source(body: list[str]) -> str:
    return "\n".join(
        [
            "document: {dsl: 1.0.3, namespace: codexbridge, name: ports, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            *[f"  {line}" for line in body],
        ]
    )


def _widget(source: str, layout: dict[str, object] | None = None) -> WorkflowDefinitionGraphWidget:
    _app()
    widget = WorkflowDefinitionGraphWidget()
    assert widget.set_source(source)
    widget.resize(1000, 700)
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    widget.set_layout_source_eligible(True)
    if layout is None:
        layout = {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": {},
            "edge_endpoint_overrides_by_scope": {},
        }
    assert widget.apply_saved_layout_baseline("test-definition", 1, 1, layout) == "applied"
    widget.show()
    QApplication.processEvents()
    return widget


def _edge(widget: WorkflowDefinitionGraphWidget, *, kind: str = "sequence") -> QGraphicsPathItem:
    return next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == kind
        and isinstance(item.data(8), WorkflowEdgeSelection)
        and not item.data(8).is_trunk
    )


def _drag(widget: WorkflowDefinitionGraphWidget, start: QPoint, end: QPoint) -> None:
    viewport = widget.graph_view.viewport()
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
    QApplication.sendEvent(
        viewport,
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(end),
            QPointF(viewport.mapToGlobal(end)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=end)
    QApplication.processEvents()


def _handle(
    widget: WorkflowDefinitionGraphWidget,
    *,
    kind: str,
    key: str | None = None,
    side: str | None = None,
):
    return next(
        handle
        for handle in widget._port_overlay_handles
        if handle.kind == kind
        and (key is None or handle.key == key)
        and (side is None or handle.side == side)
    )


def _api_canonical_layout(
    widget: WorkflowDefinitionGraphWidget, layout: dict[str, object]
) -> dict[str, object]:
    graph = _api_graph(widget)
    valid_nodes = definition_api._layout_nodes_by_scope(graph)
    display_endpoints = definition_layout_edge_display_endpoints_by_scope(graph)
    valid_edges = definition_api._layout_edges_by_scope(graph, valid_nodes, display_endpoints)
    return definition_layouts._canonicalize_write_layout(
        layout, valid_nodes, valid_edges, display_endpoints
    )


def _api_graph(widget: WorkflowDefinitionGraphWidget) -> dict[str, object]:
    model = widget.model
    assert model is not None
    return {
        "scopes": [
            {
                "scope_pointer": scope.pointer,
                "parent_scope": scope.parent_pointer,
                "owner_node": scope.owner_node,
                "entry_node": f"@scope:{scope.pointer}:entry",
                "exit_node": f"@scope:{scope.pointer}:exit",
            }
            for scope in model.scopes
        ],
        "nodes": [
            {
                "node_id": node.pointer,
                "parent_scope": node.scope_pointer,
                "operation": node.operation,
                "attributes": (
                    {"metadata": {"codexbridge-loop": {"mode": node.loop_mode}}}
                    if node.loop_mode is not None
                    else {}
                ),
            }
            for node in model.nodes
        ],
        "edges": [
            {
                "source": edge.source,
                "target": edge.target,
                "kind": edge.kind,
                "label": edge.label or "",
            }
            for edge in model.edges
        ],
    }


def test_graph_edit_port_handles_are_scoped_to_the_edit_mode() -> None:
    port_id = "11111111-1111-4111-8111-111111111111"
    source = _source(["- first: {set: {value: 1}}", "- second: {set: {value: 2}}"])
    widget = _widget(
        source,
        {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": {"/do": {"/do/0/first": {port_id: {"u": 0.2, "v": 0.8}}}},
            "edge_endpoint_overrides_by_scope": {},
        },
    )
    assert widget.select_node("/do/0/first")
    kinds = {handle.kind for handle in widget._port_overlay_handles}
    assert kinds == {"standard", "custom"}
    assert any(handle.key == f"custom:{port_id}" for handle in widget._port_overlay_handles)

    widget.set_read_only(True)
    assert not widget._port_overlay_handles
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    assert any(handle.key == f"custom:{port_id}" for handle in widget._port_overlay_handles)
    widget.close()


def test_custom_port_context_add_drag_cancel_undo_and_redo() -> None:
    source = _source(["- first: {set: {value: 1}}", "- second: {set: {value: 2}}"])
    widget = _widget(source)
    assert widget.select_node("/do/0/first")
    item = widget._display_items["/do/0/first"]
    local_click = QPointF(item.boundingRect().right() - 2.0, item.boundingRect().center().y())
    click = widget.graph_view.mapFromScene(item.mapToScene(local_click))
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.RightButton, pos=click)
    QApplication.processEvents()
    menu = widget.graph_view._active_context_menu
    assert menu is not None
    add_action = next(
        action
        for action in menu.actions()
        if action.objectName() == "workflowDefinitionAddCustomPort"
    )
    add_action.trigger()
    QApplication.processEvents()

    custom = [handle for handle in widget._port_overlay_handles if handle.kind == "custom"]
    assert len(custom) == 1
    port_id = custom[0].key.removeprefix("custom:")
    UUID(port_id)
    saved = widget.layout_preview_snapshot()
    assert saved is not None
    added_coordinates = saved["custom_ports_by_scope"]["/do"]["/do/0/first"][port_id]
    assert added_coordinates["u"] > 0.5
    assert len(widget._layout_undo_stack) == 1

    start = widget.graph_view.mapFromScene(custom[0].point)
    item = widget._display_items["/do/0/first"]
    target_scene = item.mapToScene(
        QPointF(item.boundingRect().left() + 1.0, item.boundingRect().center().y())
    )
    target = widget.graph_view.mapFromScene(target_scene)
    QTest.mousePress(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QApplication.sendEvent(
        widget.graph_view.viewport(),
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(target),
            QPointF(widget.graph_view.viewport().mapToGlobal(target)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    QTest.keyClick(widget.graph_view, Qt.Key.Key_Escape)
    QApplication.processEvents()
    canceled = widget.layout_preview_snapshot()
    assert canceled is not None
    assert canceled["custom_ports_by_scope"]["/do"]["/do/0/first"][port_id] == added_coordinates
    assert len(widget._layout_undo_stack) == 1

    moved_handle = _handle(widget, kind="custom", key=f"custom:{port_id}")
    start = widget.graph_view.mapFromScene(moved_handle.point)
    _drag(widget, start, target)
    moved = widget.layout_preview_snapshot()
    assert moved is not None
    moved_coordinates = moved["custom_ports_by_scope"]["/do"]["/do/0/first"][port_id]
    assert moved_coordinates != added_coordinates
    assert len(widget._layout_undo_stack) == 2
    assert widget.layout_preview_dirty

    assert widget.undo_layout_preview()
    undone = widget.layout_preview_snapshot()
    assert undone is not None
    assert undone["custom_ports_by_scope"]["/do"]["/do/0/first"][port_id] == added_coordinates
    assert widget.redo_layout_preview()
    redone = widget.layout_preview_snapshot()
    assert redone is not None
    assert redone["custom_ports_by_scope"]["/do"]["/do/0/first"][port_id] == moved_coordinates
    widget.close()


def test_custom_port_move_updates_connected_edge_geometry() -> None:
    port_id = "b1111111-1111-4111-8111-111111111111"
    selection_layout = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {"/do": {"/do/0/first": {port_id: {"u": 1.0, "v": 0.5}}}},
        "edge_endpoint_overrides_by_scope": {},
    }
    source = _source(["- first: {set: {value: 1}}", "- second: {set: {value: 2}}"])
    widget = _widget(source, selection_layout)
    edge = _edge(widget)
    selection = edge.data(8)
    widget._layout_preview_edge_endpoint_overrides_by_scope = {
        "/do": {selection.canonical_key: {"source": f"custom:{port_id}"}}
    }
    widget._rebuild_preserving_layout_selection()
    assert widget.select_node("/do/0/first")
    edge = _edge(widget)
    handle = _handle(widget, kind="custom", key=f"custom:{port_id}")
    assert edge.data(4) == handle.point

    item = widget._display_items["/do/0/first"]
    target_scene = item.mapToScene(
        QPointF(item.boundingRect().left() + 1.0, item.boundingRect().center().y())
    )
    _drag(
        widget,
        widget.graph_view.mapFromScene(handle.point),
        widget.graph_view.mapFromScene(target_scene),
    )
    edge = _edge(widget)
    moved_handle = _handle(widget, kind="custom", key=f"custom:{port_id}")
    assert edge.data(4) == moved_handle.point
    assert (
        widget.layout_preview_snapshot()["edge_endpoint_overrides_by_scope"]["/do"][
            selection.canonical_key
        ]["source"]
        == f"custom:{port_id}"
    )
    assert widget.select_edge(selection)
    endpoint = _handle(widget, kind="endpoint", side="source")
    assert endpoint.point == moved_handle.point
    source_item = widget._display_items[endpoint.display_id]
    east = next(
        point
        for kind, key, point in widget._port_candidates_for_display(
            endpoint.display_id, source_item
        )
        if kind == "standard" and key == "standard:east"
    )
    _drag(
        widget,
        widget.graph_view.mapFromScene(endpoint.point),
        widget.graph_view.mapFromScene(east),
    )
    assert (
        widget.layout_preview_snapshot()["edge_endpoint_overrides_by_scope"]["/do"][
            selection.canonical_key
        ]["source"]
        == "standard:east"
    )
    widget.close()


def test_virtual_port_handles_follow_loop_and_scope_display_owners() -> None:
    loop_start_port = "a1111111-1111-4111-8111-111111111111"
    loop_end_port = "a2222222-2222-4222-8222-222222222222"
    root_entry_port = "a3333333-3333-4333-8333-333333333333"
    root_exit_port = "a4444444-4444-4444-8444-444444444444"
    child_entry_port = "a5555555-5555-4555-8555-555555555555"
    child_exit_port = "a6666666-6666-4666-8666-666666666666"
    child_node_port = "a7777777-7777-4777-8777-777777777777"
    source = _source(
        [
            "- before: {set: {value: 1}}",
            "- loop:",
            "    metadata:",
            "      codexbridge-loop:",
            "        version: 1",
            "        mode: while",
            '        condition: "${ $cbvars.workflow.iteration < 4 }"',
            "        max_iterations: 4",
            "    do:",
            "      - child: {set: {value: 1}}",
            "- after: {set: {value: 2}}",
        ]
    )
    widget = _widget(source)
    model = widget.model
    assert model is not None
    loop = next(node for node in model.nodes if node.loop_mode == "while")
    assert loop.child_scope is not None
    child_scope = loop.child_scope
    child = next(node for node in model.nodes if node.scope_pointer == child_scope)
    loop_start = f"@loop:{loop.pointer}:start"
    loop_end = f"@loop:{loop.pointer}:end"
    root_entry = "@scope:/do:entry"
    root_exit = "@scope:/do:exit"
    child_entry = f"@scope:{child_scope}:entry"
    child_exit = f"@scope:{child_scope}:exit"
    widget._layout_preview_custom_ports_by_scope = {
        "/do": {
            loop_start: {loop_start_port: {"u": 0.3, "v": 0.7}},
            loop_end: {loop_end_port: {"u": 0.7, "v": 0.3}},
            root_entry: {root_entry_port: {"u": 0.2, "v": 0.7}},
            root_exit: {root_exit_port: {"u": 0.8, "v": 0.3}},
        },
        child_scope: {
            child_entry: {child_entry_port: {"u": 0.2, "v": 0.7}},
            child_exit: {child_exit_port: {"u": 0.8, "v": 0.3}},
            child.pointer: {child_node_port: {"u": 0.35, "v": 0.65}},
        },
    }
    widget._expanded_loop_pointers.add(loop.pointer)
    widget._rebuild(preserve_view=True)

    repeat_item = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and item.data(0) == "loop_repeat"
    )
    selection = repeat_item.data(8)
    assert widget.select_edge(selection)
    selected_repeat = _edge(widget, kind="loop_repeat")
    assert selected_repeat.data(9) == (loop_end, loop_start)
    assert _handle(widget, kind="custom", key=f"custom:{loop_end_port}").display_id == loop_end
    assert _handle(widget, kind="custom", key=f"custom:{loop_start_port}").display_id == loop_start

    root_entry_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "scope_entry"
        and item.data(1) == root_entry
    )
    assert widget.select_edge(root_entry_edge.data(8))
    assert _handle(widget, kind="custom", key=f"custom:{root_entry_port}").display_id == root_entry
    root_exit_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "scope_exit"
        and item.data(2) == root_exit
    )
    assert widget.select_edge(root_exit_edge.data(8))
    assert _handle(widget, kind="custom", key=f"custom:{root_exit_port}").display_id == root_exit

    widget.current_scope_pointer = child_scope
    widget._rebuild(preserve_view=True)
    assert widget.select_edge(selection)
    child_repeat = _edge(widget, kind="loop_repeat")
    assert child_repeat.data(9) == (child.pointer, child.pointer)
    assert (
        _handle(widget, kind="custom", key=f"custom:{child_node_port}").display_id == child.pointer
    )

    child_entry_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "scope_entry"
        and item.data(1) == child_entry
    )
    assert widget.select_edge(child_entry_edge.data(8))
    assert (
        _handle(widget, kind="custom", key=f"custom:{child_entry_port}").display_id == child_entry
    )
    child_exit_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "scope_exit"
        and item.data(2) == child_exit
    )
    assert widget.select_edge(child_exit_edge.data(8))
    assert _handle(widget, kind="custom", key=f"custom:{child_exit_port}").display_id == child_exit
    assert (
        _api_canonical_layout(widget, widget.layout_preview_snapshot())
        == widget.layout_preview_snapshot()
    )
    widget.close()


def test_edge_endpoint_snap_uses_screen_distance_and_prefers_standard_ties() -> None:
    port_id = "22222222-2222-4222-8222-222222222222"
    source = _source(["- first: {set: {value: 1}}", "- second: {set: {value: 2}}"])
    model_layout = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {"/do": {"/do/0/first": {port_id: {"u": 1.0, "v": 0.5}}}},
        "edge_endpoint_overrides_by_scope": {},
    }
    widget = _widget(source, model_layout)
    widget.graph_view.setTransform(QTransform.fromScale(0.62, 0.62))
    edge = _edge(widget)
    selection = edge.data(8)
    assert widget.select_edge(selection)
    endpoint = _handle(widget, kind="endpoint", side="source")
    source_item = widget._display_items[endpoint.display_id]
    east = next(
        point
        for kind, key, point in widget._port_candidates_for_display(
            endpoint.display_id, source_item
        )
        if kind == "standard" and key == "standard:east"
    )
    start = widget.graph_view.mapFromScene(endpoint.point)
    cancel_target = widget.graph_view.mapFromScene(east)
    QTest.mousePress(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QApplication.sendEvent(
        widget.graph_view.viewport(),
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(cancel_target),
            QPointF(widget.graph_view.viewport().mapToGlobal(cancel_target)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    QTest.keyClick(widget.graph_view, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert widget.layout_preview_snapshot()["edge_endpoint_overrides_by_scope"] == {}

    endpoint = _handle(widget, kind="endpoint", side="source")
    target = widget.graph_view.mapFromScene(east) + QPoint(11, 0)
    start = widget.graph_view.mapFromScene(endpoint.point)
    _drag(widget, start, target)
    preview = widget.layout_preview_snapshot()
    assert preview is not None
    assert (
        preview["edge_endpoint_overrides_by_scope"]["/do"][selection.canonical_key]["source"]
        == "standard:east"
    )
    assert _api_canonical_layout(widget, preview) == preview
    assert widget.undo_layout_preview()
    assert widget.layout_preview_snapshot()["edge_endpoint_overrides_by_scope"] == {}
    assert widget.redo_layout_preview()

    widget._reconnect_edge_automatically(selection, "source")
    endpoint = _handle(widget, kind="endpoint", side="source")
    start = widget.graph_view.mapFromScene(endpoint.point)
    target = widget.graph_view.mapFromScene(east) + QPoint(13, 0)
    _drag(widget, start, target)
    preview = widget.layout_preview_snapshot()
    assert preview is not None
    assert preview["edge_endpoint_overrides_by_scope"] == {}
    reloaded = _widget(source, preview)
    assert reloaded._saved_layout_snapshot() == preview
    reloaded.close()
    widget.close()


def test_endpoint_release_position_controls_commit_after_candidate_moves() -> None:
    source = _source(["- first: {set: {value: 1}}", "- second: {set: {value: 2}}"])
    selection = WorkflowEdgeSelection("/do/0/first", "/do/1/second", "sequence", "", 0)
    baseline = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {},
        "edge_endpoint_overrides_by_scope": {
            "/do": {selection.canonical_key: {"source": "standard:north"}}
        },
    }
    widget = _widget(source, baseline)
    widget.graph_view.setTransform(QTransform.fromScale(0.62, 0.62))
    assert widget.select_edge(selection)
    endpoint = _handle(widget, kind="endpoint", side="source")
    item = widget._display_items[endpoint.display_id]
    east = next(
        point
        for kind, key, point in widget._port_candidates_for_display(endpoint.display_id, item)
        if kind == "standard" and key == "standard:east"
    )
    valid = widget.graph_view.mapFromScene(east) + QPoint(11, 0)
    outside = next(
        position
        for position in (
            QPoint(0, 0),
            QPoint(widget.graph_view.viewport().width() - 1, 0),
            QPoint(0, widget.graph_view.viewport().height() - 1),
            QPoint(
                widget.graph_view.viewport().width() - 1,
                widget.graph_view.viewport().height() - 1,
            ),
        )
        if widget._nearest_port_candidate(endpoint.display_id, item, position) is None
    )
    assert widget._nearest_port_candidate(endpoint.display_id, item, valid) == "standard:east"

    initial_snapshot = widget.layout_preview_snapshot()
    initial_history_size = len(widget._layout_undo_stack)
    initial_dirty = widget.layout_preview_dirty
    start = widget.graph_view.mapFromScene(endpoint.point)
    viewport = widget.graph_view.viewport()
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
    QApplication.sendEvent(
        viewport,
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(valid),
            QPointF(viewport.mapToGlobal(valid)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    moved_snapshot = widget.layout_preview_snapshot()
    assert moved_snapshot is not None
    assert (
        moved_snapshot["edge_endpoint_overrides_by_scope"]["/do"][selection.canonical_key]["source"]
        == "standard:east"
    )
    QApplication.sendEvent(
        viewport,
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(outside),
            QPointF(viewport.mapToGlobal(outside)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=outside)
    QApplication.processEvents()
    assert widget.layout_preview_snapshot() == initial_snapshot
    assert len(widget._layout_undo_stack) == initial_history_size
    assert widget.layout_preview_dirty == initial_dirty
    widget.close()

    outside_widget = _widget(source, baseline)
    outside_widget.graph_view.setTransform(QTransform.fromScale(0.62, 0.62))
    assert outside_widget.select_edge(selection)
    outside_endpoint = _handle(outside_widget, kind="endpoint", side="source")
    outside_item = outside_widget._display_items[outside_endpoint.display_id]
    outside_position = next(
        position
        for position in (
            QPoint(0, 0),
            QPoint(outside_widget.graph_view.viewport().width() - 1, 0),
            QPoint(0, outside_widget.graph_view.viewport().height() - 1),
            QPoint(
                outside_widget.graph_view.viewport().width() - 1,
                outside_widget.graph_view.viewport().height() - 1,
            ),
        )
        if (
            outside_widget._nearest_port_candidate(
                outside_endpoint.display_id, outside_item, position
            )
            is None
        )
    )
    outside_baseline = outside_widget.layout_preview_snapshot()
    outside_start = outside_widget.graph_view.mapFromScene(outside_endpoint.point)
    QTest.mousePress(
        outside_widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=outside_start
    )
    QTest.mouseRelease(
        outside_widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=outside_position
    )
    QApplication.processEvents()
    assert outside_widget.layout_preview_snapshot() == outside_baseline
    assert not outside_widget._layout_undo_stack
    assert not outside_widget.layout_preview_dirty
    outside_widget.close()

    valid_widget = _widget(source)
    valid_widget.graph_view.setTransform(QTransform.fromScale(0.62, 0.62))
    assert valid_widget.select_edge(selection)
    valid_endpoint = _handle(valid_widget, kind="endpoint", side="source")
    valid_item = valid_widget._display_items[valid_endpoint.display_id]
    valid_widget.graph_view.centerOn(valid_item)
    valid_widget.graph_view._user_adjusted_view = True
    valid_east = next(
        point
        for kind, key, point in valid_widget._port_candidates_for_display(
            valid_endpoint.display_id, valid_item
        )
        if kind == "standard" and key == "standard:east"
    )
    valid_position = valid_widget.graph_view.mapFromScene(valid_east) + QPoint(11, 0)
    valid_viewport = valid_widget.graph_view.viewport()
    QTest.mousePress(
        valid_viewport,
        Qt.MouseButton.LeftButton,
        pos=valid_widget.graph_view.mapFromScene(valid_endpoint.point),
    )
    QApplication.sendEvent(
        valid_viewport,
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(valid_position),
            QPointF(valid_viewport.mapToGlobal(valid_position)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    current_item = valid_widget._display_items[valid_endpoint.display_id]
    current_east = next(
        point
        for kind, key, point in valid_widget._port_candidates_for_display(
            valid_endpoint.display_id, current_item
        )
        if kind == "standard" and key == "standard:east"
    )
    release_position = valid_widget.graph_view.mapFromScene(current_east) + QPoint(11, 0)
    assert (
        valid_widget._nearest_port_candidate(
            valid_endpoint.display_id, current_item, release_position
        )
        == "standard:east"
    )
    QTest.mouseRelease(valid_viewport, Qt.MouseButton.LeftButton, pos=release_position)
    QApplication.processEvents()
    committed_snapshot = valid_widget.layout_preview_snapshot()
    assert committed_snapshot is not None
    assert (
        committed_snapshot["edge_endpoint_overrides_by_scope"]["/do"][selection.canonical_key][
            "source"
        ]
        == "standard:east"
    )
    assert len(valid_widget._layout_undo_stack) == 1
    assert valid_widget.layout_preview_dirty

    valid_endpoint = _handle(valid_widget, kind="endpoint", side="source")
    valid_item = valid_widget._display_items[valid_endpoint.display_id]
    south = next(
        point
        for kind, key, point in valid_widget._port_candidates_for_display(
            valid_endpoint.display_id, valid_item
        )
        if kind == "standard" and key == "standard:south"
    )
    start = valid_widget.graph_view.mapFromScene(valid_endpoint.point)
    south_position = valid_widget.graph_view.mapFromScene(south)
    QTest.mousePress(valid_widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QApplication.sendEvent(
        valid_widget.graph_view.viewport(),
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(south_position),
            QPointF(valid_widget.graph_view.viewport().mapToGlobal(south_position)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    QTest.keyClick(valid_widget.graph_view, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert valid_widget.layout_preview_snapshot() == committed_snapshot
    assert len(valid_widget._layout_undo_stack) == 1
    assert valid_widget.layout_preview_dirty
    valid_widget.close()


def test_custom_port_context_delete_and_edge_menu_reset_both_sides() -> None:
    port_id = "55555555-5555-4555-8555-555555555555"
    source = _source(["- first: {set: {value: 1}}", "- second: {set: {value: 2}}"])
    widget = _widget(
        source,
        {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": {"/do": {"/do/0/first": {port_id: {"u": 0.2, "v": 0.7}}}},
            "edge_endpoint_overrides_by_scope": {},
        },
    )
    edge = _edge(widget)
    selection = edge.data(8)
    widget._layout_preview_edge_endpoint_overrides_by_scope = {
        "/do": {
            selection.canonical_key: {
                "source": f"custom:{port_id}",
                "target": "standard:north",
            }
        }
    }
    widget._rebuild_preserving_layout_selection()
    widget.select_node("/do/0/first")
    custom = _handle(widget, kind="custom", key=f"custom:{port_id}")
    click = widget.graph_view.mapFromScene(custom.point)
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.RightButton, pos=click)
    QApplication.processEvents()
    menu = widget.graph_view._active_context_menu
    assert menu is not None
    delete_action = next(
        action
        for action in menu.actions()
        if action.objectName() == "workflowDefinitionDeleteCustomPort"
    )
    delete_action.trigger()
    QApplication.processEvents()
    snapshot = widget.layout_preview_snapshot()
    assert snapshot is not None
    assert snapshot["custom_ports_by_scope"] == {}
    assert snapshot["edge_endpoint_overrides_by_scope"]["/do"][selection.canonical_key] == {
        "target": "standard:north"
    }

    widget._layout_preview_edge_endpoint_overrides_by_scope = {
        "/do": {
            selection.canonical_key: {
                "source": "standard:east",
                "target": "standard:west",
            }
        }
    }
    widget._rebuild_preserving_layout_selection()
    edge = _edge(widget)
    midpoint = edge.path().pointAtPercent(0.5)
    click = widget.graph_view.mapFromScene(midpoint)
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.RightButton, pos=click)
    QApplication.processEvents()
    menu = widget.graph_view._active_context_menu
    assert menu is not None
    reset_action = next(
        action
        for action in menu.actions()
        if action.objectName() == "workflowDefinitionBothAutoPort"
    )
    reset_action.trigger()
    snapshot = widget.layout_preview_snapshot()
    assert snapshot is not None
    assert snapshot["edge_endpoint_overrides_by_scope"] == {}
    widget.close()


def test_auto_reconnect_and_custom_delete_only_clear_matching_owner_sides() -> None:
    port_id = "33333333-3333-4333-8333-333333333333"
    source = _source(
        [
            "- choose:",
            "    switch:",
            "      - alpha: {when: \"${ .route == 'alpha' }\", then: left}",
            "      - beta: {when: \"${ .route == 'beta' }\", then: right}",
            "- left: {set: {value: 1}}",
            "- right: {set: {value: 2}}",
            "- tail: {set: {value: 3}}",
        ]
    )
    widget = _widget(
        source,
        {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": {"/do": {"/do/0/first": {port_id: {"u": 0.2, "v": 0.7}}}},
            "edge_endpoint_overrides_by_scope": {},
        },
    )
    first_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "branch"
        and item.data(1) == "/do/0/choose"
        and item.data(2) == "/do/1/left"
    )
    first_selection = first_edge.data(8)
    second_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "branch"
        and item.data(1) == "/do/0/choose"
        and item.data(2) == "/do/2/right"
    )
    second_selection = second_edge.data(8)
    other_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "sequence"
        and item.data(1) == "/do/2/right"
    )
    other_selection = other_edge.data(8)
    widget._layout_preview_custom_ports_by_scope = {
        "/do": {
            "/do/0/choose": {port_id: {"u": 0.2, "v": 0.7}},
            "/do/2/right": {port_id: {"u": 0.3, "v": 0.6}},
        },
        "/do/0/choose/do": {"/do/0/choose/do/0/child": {port_id: {"u": 0.4, "v": 0.5}}},
    }
    widget._layout_preview_edge_endpoint_overrides_by_scope = {
        "/do": {
            first_selection.canonical_key: {
                "source": f"custom:{port_id}",
                "target": "standard:north",
            },
            second_selection.canonical_key: {"source": f"custom:{port_id}"},
            other_selection.canonical_key: {"source": f"custom:{port_id}"},
        },
        "/do/0/choose/do": {first_selection.canonical_key: {"target": f"custom:{port_id}"}},
    }
    widget.select_edge(first_selection)
    widget._reconnect_edge_automatically(first_selection, "source")
    overrides = widget.layout_preview_snapshot()["edge_endpoint_overrides_by_scope"]
    assert overrides["/do"][first_selection.canonical_key] == {"target": "standard:north"}
    assert overrides["/do"][second_selection.canonical_key] == {"source": f"custom:{port_id}"}
    assert overrides["/do/0/choose/do"][first_selection.canonical_key] == {
        "target": f"custom:{port_id}"
    }

    widget._delete_custom_port("/do/0/choose", port_id)
    state = widget.layout_preview_snapshot()
    assert state is not None
    ports = state["custom_ports_by_scope"]
    assert "/do/0/choose" not in ports["/do"]
    assert ports["/do"]["/do/2/right"][port_id]["u"] == 0.3
    assert ports["/do/0/choose/do"]["/do/0/choose/do/0/child"][port_id]["u"] == 0.4
    edges = state["edge_endpoint_overrides_by_scope"]
    assert edges["/do"][first_selection.canonical_key] == {"target": "standard:north"}
    assert second_selection.canonical_key not in edges["/do"]
    assert edges["/do"][other_selection.canonical_key] == {"source": f"custom:{port_id}"}
    assert edges["/do/0/choose/do"][first_selection.canonical_key] == {
        "target": f"custom:{port_id}"
    }
    assert widget.undo_layout_preview()
    restored = widget.layout_preview_snapshot()
    assert restored is not None
    assert restored["custom_ports_by_scope"]["/do"]["/do/0/choose"][port_id]["u"] == 0.2
    assert widget.redo_layout_preview()
    widget.close()


def test_custom_delete_clears_all_projected_edges_and_saves_canonical_layout(
    tmp_path: Path,
) -> None:
    source = _source(
        [
            "- before:",
            "    call: codex-job",
            '    with: {prompt: "layout delete API test"}',
            "- loop:",
            '    for: {in: "${ .items }", each: item}',
            "    do:",
            "      - child_a: {set: {value: 1}}",
            "      - child_b: {set: {value: 2}}",
            "- after: {set: {value: 3}}",
        ]
    )
    model = parse_workflow_definition_graph(source)
    loop = next(node for node in model.nodes if node.operation == "for")
    assert loop.child_scope is not None
    child_scope = loop.child_scope
    child_a, child_b = (node for node in model.nodes if node.scope_pointer == child_scope)
    child_entry = f"@scope:{child_scope}:entry"
    child_exit = f"@scope:{child_scope}:exit"
    root_entry = "@scope:/do:entry"
    root_exit = "@scope:/do:exit"
    loop_start = f"@loop:{loop.pointer}:start"
    loop_end = f"@loop:{loop.pointer}:end"
    before = next(node.pointer for node in model.nodes if node.name == "before")
    after = next(node.pointer for node in model.nodes if node.name == "after")
    selections = workflow_edge_selection_identities(
        tuple((edge.source, edge.target, edge.kind, edge.label or "") for edge in model.edges)
    )

    def edge(source_id: str, target_id: str, kind: str, label: str = "") -> str:
        return next(
            selection.canonical_key
            for selection in selections
            if (selection.source, selection.target, selection.kind, selection.label)
            == (source_id, target_id, kind, label)
        )

    loop_body_key = edge(loop.pointer, child_entry, "loop_body")
    hidden_child_exit_key = edge(child_b.pointer, child_exit, "scope_exit")
    loop_repeat_key = edge(child_exit, child_a.pointer, "loop_repeat", "repeat")
    loop_continue_key = edge(child_exit, after, "loop_exit", "continue")
    child_sequence_key = edge(child_a.pointer, child_b.pointer, "sequence")
    root_entry_key = edge(root_entry, before, "scope_entry")
    root_exit_key = edge(after, root_exit, "scope_exit")

    end_port = "4f2d1446-c778-4f4d-b0f1-e4b76254b3a1"
    start_port = "81a816c7-f5a9-43cf-a3e3-55336d3d7977"
    root_child_port = "8ebbe5fa-8612-4afb-9f88-68cf3fa19f4c"
    child_port = "2b262952-bca9-45c4-9d1a-a0caeaa78765"
    root_entry_port = "8b83c417-0f8d-4604-ae71-c67887f27bdc"
    root_exit_port = "fd7a4630-12d0-4c4d-b4b1-2bc7f9869d83"
    child_entry_port = "fe074d71-178d-4ccc-9a46-716fd4f7d4f7"
    child_exit_port = "388ee14a-ff75-4b3b-9284-931dd47183eb"
    initial = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {
            "/do": {
                loop_start: {start_port: {"u": 0.2, "v": 0.7}},
                loop_end: {end_port: {"u": 0.8, "v": 0.3}},
                child_a.pointer: {root_child_port: {"u": 0.3, "v": 0.8}},
                root_entry: {root_entry_port: {"u": 0.2, "v": 0.7}},
                root_exit: {root_exit_port: {"u": 0.8, "v": 0.3}},
            },
            child_scope: {
                child_a.pointer: {child_port: {"u": 0.25, "v": 0.75}},
                child_entry: {child_entry_port: {"u": 0.2, "v": 0.7}},
                child_exit: {child_exit_port: {"u": 0.8, "v": 0.3}},
            },
        },
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                loop_body_key: {"source": f"custom:{start_port}", "target": f"custom:{end_port}"},
                hidden_child_exit_key: {"target": f"custom:{end_port}"},
                loop_repeat_key: {"source": f"custom:{end_port}"},
                loop_continue_key: {"source": f"custom:{end_port}"},
                child_sequence_key: {"source": f"custom:{root_child_port}"},
                root_entry_key: {"source": f"custom:{root_entry_port}"},
                root_exit_key: {"target": f"custom:{root_exit_port}"},
            },
            child_scope: {child_sequence_key: {"source": f"custom:{child_port}"}},
        },
    }
    widget = _widget(source, initial)
    assert _api_canonical_layout(widget, initial) == initial
    all_endpoints = definition_layout_edge_display_endpoints_by_scope(_api_graph(widget))
    assert any(pair[1] == loop_end for pair in all_endpoints["/do"][loop_body_key])
    assert any(pair[1] == loop_end for pair in all_endpoints["/do"][hidden_child_exit_key])
    assert any(pair[0] == loop_end for pair in all_endpoints["/do"][loop_repeat_key])

    repository = WorkflowDefinitionRepository(tmp_path / "workflow-state")
    created = repository.create(
        mutation_request_id="port-delete-loop-layout",
        source_yaml=source,
        max_live_codex_jobs=1,
    )

    widget._expanded_loop_pointers.add(loop.pointer)
    widget._rebuild(preserve_view=True)
    displayed_edges = {item.data(8).canonical_key: item.data(9) for item in widget._edge_items}
    assert displayed_edges[loop_body_key][1] != loop_end
    widget._delete_custom_port(loop_end, end_port)
    expanded_deleted = widget.layout_preview_snapshot()
    assert expanded_deleted is not None
    assert loop_end not in expanded_deleted["custom_ports_by_scope"]["/do"]
    expanded_overrides = expanded_deleted["edge_endpoint_overrides_by_scope"]["/do"]
    assert expanded_overrides[loop_body_key] == {"source": f"custom:{start_port}"}
    for edge_key in (hidden_child_exit_key, loop_repeat_key, loop_continue_key):
        assert edge_key not in expanded_overrides
    assert expanded_overrides[child_sequence_key] == {"source": f"custom:{root_child_port}"}
    assert expanded_deleted["edge_endpoint_overrides_by_scope"][child_scope][
        child_sequence_key
    ] == {"source": f"custom:{child_port}"}
    assert widget.undo_layout_preview()
    assert widget.layout_preview_snapshot() == initial

    widget._expanded_loop_pointers.remove(loop.pointer)
    widget._rebuild(preserve_view=True)
    collapsed_edges = {item.data(8).canonical_key: item.data(9) for item in widget._edge_items}
    assert collapsed_edges[loop_body_key][1] == loop_end
    widget._delete_custom_port(loop_end, end_port)
    assert widget.undo_layout_preview()
    assert widget.layout_preview_snapshot() == initial
    assert widget.redo_layout_preview()
    deleted = widget.layout_preview_snapshot()
    assert deleted == expanded_deleted
    assert _api_canonical_layout(widget, deleted) == deleted

    saved = definition_api._save_definition_layout(
        repository,
        created.definition_id,
        created.revision,
        0,
        deleted,
        enable_d6=False,
    )
    reloaded = definition_api._get_definition_layout(
        repository,
        created.definition_id,
        created.revision,
        None,
        enable_d6=False,
    )
    assert saved.layout_revision == 1
    assert saved.layout == deleted
    assert reloaded.layout == deleted
    widget.close()

    preserved_widget = _widget(source, initial)
    preserved_widget._layout_preview_edge_endpoint_overrides_by_scope = {
        scope: {key: dict(value) for key, value in edges.items()}
        for scope, edges in initial["edge_endpoint_overrides_by_scope"].items()
    }
    preserved_widget._layout_preview_edge_endpoint_overrides_by_scope["/do"][loop_body_key][
        "source"
    ] = f"custom:{end_port}"
    preserved_widget._layout_preview_edge_endpoint_overrides_by_scope[child_scope][
        child_sequence_key
    ]["source"] = f"custom:{end_port}"
    preserved_widget._delete_custom_port(loop_end, end_port)
    preserved = preserved_widget.layout_preview_snapshot()
    assert preserved is not None
    assert preserved["edge_endpoint_overrides_by_scope"]["/do"][loop_body_key] == {
        "source": f"custom:{end_port}"
    }
    assert preserved["edge_endpoint_overrides_by_scope"][child_scope][child_sequence_key] == {
        "source": f"custom:{end_port}"
    }
    preserved_widget.close()


def test_switch_trunk_is_not_editable_but_selected_raw_branch_has_source_handle() -> None:
    source = _source(
        [
            "- choose:",
            "    switch:",
            "      - alpha: {when: \"${ .route == 'alpha' }\", then: left}",
            "      - beta: {when: \"${ .route == 'beta' }\", then: right}",
            "      - gamma: {when: \"${ .route == 'gamma' }\", then: tail}",
            "- left: {set: {value: 1}}",
            "- right: {set: {value: 2}}",
            "- tail: {set: {value: 3}}",
        ]
    )
    widget = _widget(source)
    trunk = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and item.data(0) == "switch_trunk"
    )
    assert widget.select_edge(trunk.data(8))
    assert widget._selected_edge is not None and widget._selected_edge.is_trunk
    assert widget._port_overlay_handles == []
    trunk_screen = widget.graph_view.mapFromScene(trunk.path().pointAtPercent(0.5))
    widget._show_graph_context_menu(
        trunk_screen, widget.graph_view.viewport().mapToGlobal(trunk_screen)
    )
    assert widget.graph_view._active_context_menu is None

    branch = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "branch"
        and item.data(1) == "/do/0/choose"
    )
    selection = branch.data(8)
    assert widget.select_edge(selection)
    source_handle = _handle(widget, kind="endpoint", side="source")
    source_item = widget._display_items[source_handle.display_id]
    expected = shape_port_point(
        widget._item_path(source_item), source_item.sceneBoundingRect(), "bottom"
    )
    assert source_handle.point == expected
    east = next(
        point
        for kind, key, point in widget._port_candidates_for_display(
            source_handle.display_id, source_item
        )
        if kind == "standard" and key == "standard:east"
    )
    widget.graph_view.centerOn(source_item)
    widget.graph_view._user_adjusted_view = True
    viewport = widget.graph_view.viewport()
    initial_target = widget.graph_view.mapFromScene(east) + QPoint(11, 0)
    QTest.mousePress(
        viewport, Qt.MouseButton.LeftButton, pos=widget.graph_view.mapFromScene(source_handle.point)
    )
    QApplication.sendEvent(
        viewport,
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(initial_target),
            QPointF(viewport.mapToGlobal(initial_target)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    current_source_item = widget._display_items[source_handle.display_id]
    current_east = next(
        point
        for kind, key, point in widget._port_candidates_for_display(
            source_handle.display_id, current_source_item
        )
        if kind == "standard" and key == "standard:east"
    )
    release_target = widget.graph_view.mapFromScene(current_east) + QPoint(11, 0)
    assert (
        widget._nearest_port_candidate(
            source_handle.display_id, current_source_item, release_target
        )
        == "standard:east"
    )
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=release_target)
    QApplication.processEvents()
    preview = widget.layout_preview_snapshot()
    assert preview is not None
    assert (
        preview["edge_endpoint_overrides_by_scope"]["/do"][selection.canonical_key]["source"]
        == "standard:east"
    )
    assert _handle(widget, kind="endpoint", side="source").point == east
    assert any(item.data(0) == "switch_trunk" for item in widget.graph_scene.items())
    widget.close()


def test_shape_projection_candidates_and_read_only_revision_behavior() -> None:
    source = _source(["- first: {set: {value: 1}}", "- second: {set: {value: 2}}"])
    widget = _widget(source)
    item = widget._display_items["/do/0/first"]
    path = widget._item_path(item)
    bounds = item.boundingRect()
    projected = workflow_custom_port_coordinates(
        path, bounds, QPointF(bounds.right() + 80.0, bounds.center().y())
    )
    assert projected is not None and projected[0] > 0.98
    assert projected[1] == 0.5
    center_projected = workflow_custom_port_coordinates(path, bounds, bounds.center())
    assert center_projected is not None
    assert center_projected[0] == 0.5 and center_projected[1] < 0.1
    candidates = workflow_standard_port_candidates(path, item.sceneBoundingRect(), item._shape)
    assert {candidate.key for candidate in candidates} >= {
        "standard:north",
        "standard:east",
        "standard:south",
        "standard:west",
    }
    widget.set_read_only(True)
    widget.set_layout_editing_enabled(True)
    assert widget._port_overlay_handles == []
    widget.close()
