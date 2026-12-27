from __future__ import annotations

import gc
import weakref
from collections import Counter
from pathlib import Path

from PySide6.QtCore import QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPathStroker, QPalette, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsEllipseItem,
    QGraphicsPathItem,
    QGraphicsSimpleTextItem,
    QGraphicsTextItem,
    QMessageBox,
)

from codex_bridge.console.i18n import initialize_language, language, tr
from codex_bridge.console.workflow_definition_graph_model import (
    WorkflowDefinitionGraph,
    WorkflowGraphNode,
    parse_workflow_definition_graph,
)
from codex_bridge.console.workflow_definition_graph_widget import WorkflowDefinitionGraphWidget
from codex_bridge.console.workflow_definitions_dialog import WorkflowDefinitionsDialog
from codex_bridge.console.workflow_graph_layout import parse_workflow_layout_snapshot
from codex_bridge.console.workflow_graph_presentation import (
    shape_port_point,
    switch_parallel_branch_layout,
    switch_primary_edge_index,
    workflow_custom_port_anchor,
    workflow_edge_selection_identities,
    workflow_standard_port_anchor,
)
from codex_bridge.console.workflow_graph_widget import WorkflowExecutionGraphWidget
from codex_bridge.workflows.definition_layout_projection import (
    definition_layout_edge_display_endpoints_by_scope,
)


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _load_editable_graph(source: str) -> WorkflowDefinitionsDialog:
    dialog = WorkflowDefinitionsDialog()
    definition_id = "00000000-0000-4000-8000-000000000001"
    payload: dict[str, object] = {
        "definition_id": definition_id,
        "revision": 1,
        "etag": '"workflow-definition-v2-' + "a" * 64 + '"',
        "source_yaml": source,
        "max_live_codex_jobs": 1,
        "document_name": "Graph",
    }
    dialog.set_definition_rows(
        [{"definition_id": definition_id, "document_name": "Graph", "latest_revision": 1}],
        None,
        append=False,
    )
    assert dialog.load_revision(
        payload,
        definition_id=definition_id,
        latest_revision=1,
        selected_revision=1,
    )
    dialog.set_saved_run_availability(bridge_ready=True, busy=False)
    dialog.show()
    dialog.draft_tabs.setCurrentWidget(dialog.graph_widget)
    _app().processEvents()
    return dialog


def _sample_while_source(max_iterations: int = 3) -> str:
    return "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: Sample-While, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - initialize-iteration: {set: {value: 0}}",
            "  - while-loop:",
            "      metadata:",
            "        codexbridge-loop:",
            "          version: 1",
            "          mode: while",
            '          condition: "${ $cbvars.workflow.iteration < 4 }"',
            f"          max_iterations: {max_iterations}",
            "      do:",
            "        - increment-iteration: {set: {value: 1}}",
            "  - result: {set: {value: 1}}",
            "",
        )
    )


def _simple_graph_source(tasks: list[str]) -> str:
    lines = [
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
        "evaluate: {language: jq, mode: strict}",
        "do:",
    ]
    lines.extend(f"  - {task}" for task in tasks)
    return "\n".join(lines) + "\n"


def _apply_graph_property(
    dialog: WorkflowDefinitionsDialog,
    *,
    node_pointer: str,
    property_path: tuple[str | int, ...],
    fragment: str,
) -> None:
    widget = dialog.graph_widget
    assert widget.select_node(node_pointer)
    property_item = next(
        widget.property_list.item(index)
        for index in range(widget.property_list.count())
        if widget.property_list.item(index).data(Qt.ItemDataRole.UserRole) == property_path
    )
    widget.property_list.setCurrentItem(property_item)
    widget.property_editor.setPlainText(fragment)
    assert widget.has_unapplied_property_fragment
    widget.apply_button.click()
    QApplication.processEvents()


def _set_user_adjusted_graph_view(widget: WorkflowDefinitionGraphWidget) -> tuple[object, QPointF]:
    view = widget.graph_view
    view.reset_transform_to(1.37, user_adjusted=True)
    QApplication.processEvents()
    horizontal = view.horizontalScrollBar()
    vertical = view.verticalScrollBar()
    horizontal.setValue((horizontal.minimum() + horizontal.maximum()) // 2)
    vertical.setValue((vertical.minimum() + vertical.maximum()) // 2)
    return view.transform(), view.mapToScene(view.viewport().rect().center())


def _assert_graph_view_preserved(
    widget: WorkflowDefinitionGraphWidget,
    state: tuple[object, QPointF],
    *,
    user_adjusted: bool = True,
) -> None:
    transform, scene_center = state
    assert widget.graph_view.transform() == transform
    current_center = widget.graph_view.mapToScene(widget.graph_view.viewport().rect().center())
    assert abs(current_center.x() - scene_center.x()) < 0.5
    assert abs(current_center.y() - scene_center.y()) < 0.5
    assert widget.graph_view._user_adjusted_view is user_adjusted


def test_saved_layout_baseline_applies_by_scope_and_preview_undo_returns_to_baseline() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - loop:",
            '      for: {in: "${ .items }", each: item}',
            "      do:",
            "        - inside: {set: {value: 1}}",
            "  - after: {set: {value: 2}}",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    loop = next(node for node in model.nodes if node.name == "loop")
    child = next(node for node in model.nodes if node.name == "inside")
    after = next(node for node in model.nodes if node.name == "after")
    child_scope = loop.child_scope
    assert child_scope is not None and child.scope_pointer == child_scope
    widget.select_node(loop.pointer)
    before_transform = widget.graph_view.transform()

    layout = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                loop.pointer: {"x": 200, "y": 300, "shape": "diamond"},
                after.pointer: {"x": 500, "y": 640},
            },
            child_scope: {child.pointer: {"x": -90, "y": 160, "shape": "hexagon"}},
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 0, layout) == "applied"
    assert widget._selected_pointer == loop.pointer
    assert widget.graph_view.transform() == before_transform
    assert widget.node_items[loop.pointer].pos() == QPointF(200, 300)
    assert widget.node_items[loop.pointer]._shape == "diamond"
    assert widget.node_items[after.pointer].pos() == QPointF(500, 640)

    widget.open_child_scope_button.click()
    assert widget.current_scope_pointer == child_scope
    assert widget.node_items[child.pointer].pos() == QPointF(-90, 160)
    assert widget.node_items[child.pointer]._shape == "hexagon"
    assert ("/do", loop.pointer) in widget._saved_layout_nodes
    assert (child_scope, child.pointer) in widget._saved_layout_nodes

    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    assert widget.select_node(child.pointer)
    baseline_position = widget.node_items[child.pointer].pos()
    before = widget._capture_layout_preview_states({child.pointer: baseline_position})
    preview_position = baseline_position + QPointF(40, 20)
    assert widget._apply_layout_preview_positions({child.pointer: preview_position})
    widget._finish_layout_preview(before)

    assert widget.undo_layout_preview()
    assert widget.node_items[child.pointer].pos() == baseline_position
    assert (widget.current_scope_pointer, child.pointer) not in widget._layout_preview_positions
    assert widget.redo_layout_preview()
    assert widget.node_items[child.pointer].pos() == preview_position
    dialog.force_close()


def test_v2_layout_metadata_survives_gui_coordinate_preview_round_trip() -> None:
    _app()
    dialog = _load_editable_graph(
        _simple_graph_source(["first: {set: {value: 1}}", "second: {set: {value: 2}}"])
    )
    widget = dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    node = next(item for item in model.nodes if item.name == "first")
    edge_values = tuple(
        (item.source, item.target, item.kind, item.label or "") for item in model.edges
    )
    edge = next(
        item
        for item in workflow_edge_selection_identities(edge_values)
        if item.source == node.pointer
    )
    port_id = "44444444-4444-4444-8444-444444444444"
    baseline = {
        "schema_version": 2,
        "scopes": {"/do": {node.pointer: {"x": 200, "y": 300, "shape": "diamond"}}},
        "custom_ports_by_scope": {"/do": {node.pointer: {port_id: {"u": 0.2, "v": 0.8}}}},
        "edge_endpoint_overrides_by_scope": {
            "/do": {edge.canonical_key: {"source": f"custom:{port_id}", "target": "standard:north"}}
        },
    }
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    assert widget.apply_saved_layout_baseline(definition_id, 1, 3, baseline) == "applied"
    assert (
        widget._saved_layout_snapshot()["custom_ports_by_scope"]
        == baseline["custom_ports_by_scope"]
    )

    widget.set_layout_editing_enabled(True)
    assert widget.select_node(node.pointer)
    before = widget._capture_layout_preview_states({node.pointer: QPointF(200, 300)})
    assert widget._apply_layout_preview_positions({node.pointer: QPointF(260, 340)})
    widget._finish_layout_preview(before)
    preview = widget.layout_preview_snapshot()
    assert preview is not None
    assert preview["schema_version"] == 2
    assert preview["scopes"]["/do"][node.pointer]["x"] == 260.0
    assert preview["custom_ports_by_scope"] == baseline["custom_ports_by_scope"]
    assert (
        preview["edge_endpoint_overrides_by_scope"] == baseline["edge_endpoint_overrides_by_scope"]
    )
    assert widget.undo_layout_preview()
    undone = widget.layout_preview_snapshot()
    assert undone is not None and undone["scopes"]["/do"][node.pointer]["x"] == 200.0
    assert undone["custom_ports_by_scope"] == baseline["custom_ports_by_scope"]
    assert (
        undone["edge_endpoint_overrides_by_scope"] == baseline["edge_endpoint_overrides_by_scope"]
    )
    assert widget.redo_layout_preview()
    redone = widget.layout_preview_snapshot()
    assert redone is not None and redone["scopes"]["/do"][node.pointer]["x"] == 260.0
    assert redone["custom_ports_by_scope"] == baseline["custom_ports_by_scope"]
    assert (
        redone["edge_endpoint_overrides_by_scope"] == baseline["edge_endpoint_overrides_by_scope"]
    )

    second = next(item for item in model.nodes if item.name == "second")
    _apply_graph_property(
        dialog,
        node_pointer=second.pointer,
        property_path=second.properties[0].path,
        fragment="3",
    )
    projected_preview = widget.layout_preview_snapshot()
    assert projected_preview is not None
    assert projected_preview["custom_ports_by_scope"] == baseline["custom_ports_by_scope"]
    assert (
        projected_preview["edge_endpoint_overrides_by_scope"]
        == baseline["edge_endpoint_overrides_by_scope"]
    )
    dialog.force_close()


def test_layout_endpoint_overrides_render_both_sides_and_invalid_side_falls_back_unchanged() -> (
    None
):
    _app()
    dialog = _load_editable_graph(
        _simple_graph_source(["first: {set: {value: 1}}", "second: {set: {value: 2}}"])
    )
    widget = dialog.graph_widget
    model = widget.model
    definition_id = dialog.current_definition_id
    assert model is not None and model.error is None and definition_id is not None
    source = next(item for item in model.nodes if item.name == "first")
    target = next(item for item in model.nodes if item.name == "second")
    edge = next(item for item in model.edges if item.source == source.pointer)
    identity = next(
        item
        for item in workflow_edge_selection_identities(
            tuple(
                (value.source, value.target, value.kind, value.label or "") for value in model.edges
            )
        )
        if item.source == edge.source and item.target == edge.target and item.kind == edge.kind
    )
    port_id = "44444444-4444-4444-8444-444444444444"
    custom_ports = {"/do": {source.pointer: {port_id: {"u": 0.2, "v": 0.8}}}}

    def route() -> QGraphicsPathItem:
        return next(
            item
            for item in widget._edge_items
            if isinstance(item, QGraphicsPathItem) and item.data(8) == identity
        )

    source_item = widget.node_items[source.pointer]
    target_item = widget.node_items[target.pointer]
    source_anchor = workflow_custom_port_anchor(
        source_item.shape(), source_item.sceneBoundingRect(), 0.2, 0.8
    )
    assert source_anchor is not None

    source_only = {
        "schema_version": 2,
        "scopes": {"/do": {source.pointer: {"x": 180, "y": 280, "shape": "diamond"}}},
        "custom_ports_by_scope": custom_ports,
        "edge_endpoint_overrides_by_scope": {
            "/do": {identity.canonical_key: {"source": f"custom:{port_id}"}}
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 4, source_only) == "applied"
    source_item = widget.node_items[source.pointer]
    target_item = widget.node_items[target.pointer]
    source_anchor = workflow_custom_port_anchor(
        source_item.shape(), source_item.sceneBoundingRect(), 0.2, 0.8
    )
    assert source_anchor is not None
    auto = widget._edge_geometry(source.pointer, target.pointer, widget._visible_items, edge.kind)
    assert route().data(4) == source_anchor.point
    assert route().data(5) == auto.end

    both_sides = {
        **source_only,
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                identity.canonical_key: {
                    "source": f"custom:{port_id}",
                    "target": "standard:east",
                }
            }
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 5, both_sides) == "applied"
    target_item = widget.node_items[target.pointer]
    target_anchor = workflow_standard_port_anchor(
        target_item.shape(), target_item.sceneBoundingRect(), target_item._shape, "standard:east"
    )
    assert target_anchor is not None
    assert route().data(4) == source_anchor.point
    assert route().data(5) == target_anchor.point

    invalid_source = {
        **both_sides,
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                identity.canonical_key: {
                    "source": "standard:vertex:ellipse:0",
                    "target": "standard:east",
                }
            }
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 6, invalid_source) == "applied"
    auto = widget._edge_geometry(source.pointer, target.pointer, widget._visible_items, edge.kind)
    assert route().data(4) == auto.start
    assert route().data(5) == target_anchor.point
    assert (
        widget._saved_layout_snapshot()["edge_endpoint_overrides_by_scope"]
        == invalid_source["edge_endpoint_overrides_by_scope"]
    )
    dialog.force_close()


def test_loop_body_custom_endpoint_tracks_the_displayed_loop_marker_when_toggled() -> None:
    _app()
    dialog = _load_editable_graph(_sample_while_source())
    widget = dialog.graph_widget
    model = widget.model
    definition_id = dialog.current_definition_id
    assert model is not None and model.error is None and definition_id is not None
    loop = next(node for node in model.nodes if node.name == "while-loop")
    body = next(
        edge for edge in model.edges if edge.source == loop.pointer and edge.kind == "loop_body"
    )
    loop_return = next(edge for edge in model.edges if edge.kind == "loop_repeat")
    child_scope = loop.child_scope
    assert child_scope is not None
    child = next(node for node in model.nodes if node.scope_pointer == child_scope)
    edge_identities = workflow_edge_selection_identities(
        tuple((value.source, value.target, value.kind, value.label or "") for value in model.edges)
    )
    body_identity = next(
        item
        for item in edge_identities
        if item.source == body.source and item.target == body.target and item.kind == body.kind
    )
    return_identity = next(
        item
        for item in edge_identities
        if item.source == loop_return.source
        and item.target == loop_return.target
        and item.kind == loop_return.kind
    )
    child_scope_entry = next(
        edge for edge in model.edges if edge.kind == "scope_entry" and edge.target == child.pointer
    )
    child_scope_exit = next(
        edge for edge in model.edges if edge.kind == "scope_exit" and edge.source == child.pointer
    )
    child_scope_entry_identity = next(
        item
        for item in edge_identities
        if item.source == child_scope_entry.source
        and item.target == child_scope_entry.target
        and item.kind == child_scope_entry.kind
    )
    child_scope_exit_identity = next(
        item
        for item in edge_identities
        if item.source == child_scope_exit.source
        and item.target == child_scope_exit.target
        and item.kind == child_scope_exit.kind
    )
    start_port_id = "55555555-5555-4555-8555-555555555555"
    end_port_id = "66666666-6666-4666-8666-666666666666"
    child_entry_port_id = "88888888-8888-4888-8888-888888888888"
    child_exit_port_id = "99999999-9999-4999-8999-999999999999"
    child_node_source_port_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    child_node_target_port_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    loop_start_id = f"@loop:{loop.pointer}:start"
    loop_end_id = f"@loop:{loop.pointer}:end"
    child_entry_id = f"@scope:{child_scope}:entry"
    child_exit_id = f"@scope:{child_scope}:exit"
    layout = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {
            "/do": {
                loop_start_id: {start_port_id: {"u": 0.3, "v": 0.7}},
                loop_end_id: {end_port_id: {"u": 0.7, "v": 0.3}},
            },
            child_scope: {
                child_entry_id: {child_entry_port_id: {"u": 0.2, "v": 0.7}},
                child_exit_id: {child_exit_port_id: {"u": 0.8, "v": 0.3}},
                child.pointer: {
                    child_node_source_port_id: {"u": 0.25, "v": 0.75},
                    child_node_target_port_id: {"u": 0.75, "v": 0.25},
                },
            },
        },
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                body_identity.canonical_key: {
                    "source": f"custom:{start_port_id}",
                    "target": f"custom:{end_port_id}",
                },
                return_identity.canonical_key: {
                    "source": f"custom:{end_port_id}",
                    "target": f"custom:{start_port_id}",
                },
            },
            child_scope: {
                return_identity.canonical_key: {
                    "source": f"custom:{child_exit_port_id}",
                    "target": f"custom:{child_node_target_port_id}",
                },
                child_scope_entry_identity.canonical_key: {
                    "source": f"custom:{child_entry_port_id}",
                    "target": f"custom:{child_node_source_port_id}",
                },
                child_scope_exit_identity.canonical_key: {
                    "source": f"custom:{child_node_target_port_id}",
                    "target": f"custom:{child_exit_port_id}",
                },
            },
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 1, layout) == "applied"
    parsed_layout = parse_workflow_layout_snapshot(layout)
    assert parsed_layout is not None
    execution = WorkflowExecutionGraphWidget()
    assert execution.set_snapshot("workflow-one", _run_snapshot_from_model(model))
    execution.set_layout_baseline(("workflow-one", 1), parsed_layout)

    def assert_body_route() -> None:
        item = next(
            edge_item
            for edge_item in widget._edge_items
            if isinstance(edge_item, QGraphicsPathItem) and edge_item.data(8) == body_identity
        )
        source_id, target_id = item.data(9)
        source_item = widget._display_items[source_id]
        target_item = widget._display_items[target_id]
        source_anchor = workflow_custom_port_anchor(
            widget._item_path(source_item), source_item.sceneBoundingRect(), 0.3, 0.7
        )
        assert source_anchor is not None
        assert item.data(4) == source_anchor.point
        if target_id == loop_end_id:
            target_anchor = workflow_custom_port_anchor(
                widget._item_path(target_item), target_item.sceneBoundingRect(), 0.7, 0.3
            )
            assert target_anchor is not None
            assert item.data(5) == target_anchor.point
        else:
            base_geometry = widget._edge_geometry(
                source_id, target_id, widget._visible_items, "loop_body"
            )
            assert item.data(5) == base_geometry.end

    def assert_return_route() -> None:
        item = next(
            edge_item
            for edge_item in widget._edge_items
            if isinstance(edge_item, QGraphicsPathItem) and edge_item.data(8) == return_identity
        )
        source_id, target_id = item.data(9)
        source_item = widget._display_items[source_id]
        target_item = widget._display_items[target_id]
        source_anchor = workflow_custom_port_anchor(
            widget._item_path(source_item), source_item.sceneBoundingRect(), 0.7, 0.3
        )
        target_anchor = workflow_custom_port_anchor(
            widget._item_path(target_item), target_item.sceneBoundingRect(), 0.3, 0.7
        )
        assert source_id == f"@loop:{loop.pointer}:end"
        assert target_id == loop_start_id
        assert source_anchor is not None and target_anchor is not None
        assert item.data(4) == source_anchor.point
        assert item.data(5) == target_anchor.point

    def assert_child_scope_return_route() -> None:
        item = next(
            edge_item
            for edge_item in widget._edge_items
            if isinstance(edge_item, QGraphicsPathItem) and edge_item.data(8) == return_identity
        )
        source_id, target_id = item.data(9)
        source_item = widget._display_items[source_id]
        target_item = widget._display_items[target_id]
        source_anchor = workflow_custom_port_anchor(
            widget._item_path(source_item), source_item.sceneBoundingRect(), 0.8, 0.3
        )
        target_anchor = workflow_custom_port_anchor(
            widget._item_path(target_item), target_item.sceneBoundingRect(), 0.75, 0.25
        )
        assert source_id == child_exit_id
        assert target_id == child.pointer
        assert source_anchor is not None and target_anchor is not None
        assert item.data(4) == source_anchor.point
        assert item.data(5) == target_anchor.point

    def assert_child_scope_route(
        identity: object,
        source_id: str,
        target_id: str,
        source_uv: tuple[float, float],
        target_uv: tuple[float, float],
    ) -> None:
        item = next(
            edge_item
            for edge_item in widget._edge_items
            if isinstance(edge_item, QGraphicsPathItem) and edge_item.data(8) == identity
        )
        actual_source_id, actual_target_id = item.data(9)
        source_item = widget._display_items[actual_source_id]
        target_item = widget._display_items[actual_target_id]
        source_anchor = workflow_custom_port_anchor(
            widget._item_path(source_item), source_item.sceneBoundingRect(), *source_uv
        )
        target_anchor = workflow_custom_port_anchor(
            widget._item_path(target_item), target_item.sceneBoundingRect(), *target_uv
        )
        assert (actual_source_id, actual_target_id) == (source_id, target_id)
        assert source_anchor is not None and target_anchor is not None
        assert item.data(4) == source_anchor.point
        assert item.data(5) == target_anchor.point

    assert_body_route()
    assert_return_route()
    execution_return = next(
        edge_item
        for edge_item in execution._edge_items
        if isinstance(edge_item, QGraphicsPathItem) and edge_item.data(8) == return_identity
    )
    execution_source_id, execution_target_id = execution_return.data(9)
    assert execution_source_id == loop_end_id
    assert execution_target_id == loop_start_id
    execution_source = execution._loop_end_items[loop.pointer]
    execution_target = execution._node_items[loop.pointer]
    expected_execution_source = workflow_custom_port_anchor(
        execution._item_path(execution_source), execution_source.sceneBoundingRect(), 0.7, 0.3
    )
    expected_execution_target = workflow_custom_port_anchor(
        execution._item_path(execution_target), execution_target.sceneBoundingRect(), 0.3, 0.7
    )
    assert expected_execution_source is not None and expected_execution_target is not None
    assert execution_return.data(4) == expected_execution_source.point
    assert execution_return.data(5) == expected_execution_target.point
    assert widget.select_node(loop.pointer)
    widget.open_child_scope_button.click()
    assert widget.current_scope_pointer == child_scope
    assert_child_scope_return_route()
    assert_child_scope_route(
        child_scope_entry_identity,
        child_entry_id,
        child.pointer,
        (0.2, 0.7),
        (0.25, 0.75),
    )
    assert_child_scope_route(
        child_scope_exit_identity,
        child.pointer,
        child_exit_id,
        (0.75, 0.25),
        (0.8, 0.3),
    )
    widget._go_up()
    widget._toggle_loop(loop.pointer)
    assert loop.pointer in widget._expanded_loop_pointers
    assert_body_route()
    assert_return_route()
    widget._toggle_loop(loop.pointer)
    assert loop.pointer not in widget._expanded_loop_pointers
    assert_body_route()
    assert_return_route()
    dialog.force_close()
    execution.deleteLater()
    _app().processEvents()


def test_property_draft_reprojection_preserves_parent_child_and_endpoint_layout() -> None:
    _app()
    dialog = _load_editable_graph(_sample_while_source())
    widget = dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    loop = next(node for node in model.nodes if node.name == "while-loop")
    child = next(node for node in model.nodes if node.name == "increment-iteration")
    child_scope = loop.child_scope
    assert child_scope is not None and child.scope_pointer == child_scope
    loop_start = f"@loop:{loop.pointer}:start"
    loop_end = f"@loop:{loop.pointer}:end"
    root_child_position = QPointF(460, 300)
    direct_child_position = QPointF(-340, 560)
    baseline = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                "@scope:/do:entry": {"x": -260, "y": -120},
                "@scope:/do:exit": {"x": 760, "y": 920},
                loop_start: {"x": 240, "y": 80, "shape": "diamond"},
                loop_end: {"x": 360, "y": 740, "shape": "hexagon"},
                child.pointer: {
                    "x": root_child_position.x(),
                    "y": root_child_position.y(),
                    "shape": "ellipse",
                },
            },
            child_scope: {
                f"@scope:{child_scope}:entry": {"x": -520, "y": 40},
                f"@scope:{child_scope}:exit": {"x": -100, "y": 760},
                child.pointer: {
                    "x": direct_child_position.x(),
                    "y": direct_child_position.y(),
                    "shape": "rounded_rectangle",
                },
            },
        },
    }
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    assert widget.apply_saved_layout_baseline(definition_id, 1, 5, baseline) == "applied"
    widget._expanded_loop_pointers.add(loop.pointer)
    widget._rebuild(preserve_view=True)
    assert widget._display_items[loop_start].pos() == QPointF(240, 80)
    assert widget._display_items[loop_end].pos() == QPointF(360, 740)
    assert widget._display_items[child.pointer].pos() == root_child_position
    saved_snapshot = widget._saved_layout_snapshot()

    _apply_graph_property(
        dialog,
        node_pointer=loop.pointer,
        property_path=("metadata", "codexbridge-loop", "max_iterations"),
        fragment="4",
    )

    assert "max_iterations: 4" in dialog.yaml_editor.toPlainText()
    assert dialog.is_dirty
    assert widget.saved_layout_loaded and widget.saved_layout_revision == 5
    assert widget._draft_layout_projection_active
    assert not widget.layout_source_eligible
    assert widget.layout_preview_snapshot() == saved_snapshot
    assert widget._display_items[loop_start].pos() == QPointF(240, 80)
    assert widget._display_items[loop_start]._shape == "diamond"
    assert widget._display_items[loop_end].pos() == QPointF(360, 740)
    assert widget._display_items[loop_end]._shape == "hexagon"
    assert widget._display_items[child.pointer].pos() == root_child_position
    assert widget._display_items[child.pointer]._shape == "ellipse"

    widget.current_scope_pointer = child_scope
    widget._rebuild(preserve_view=True)
    assert widget._display_items[child.pointer].pos() == direct_child_position
    assert widget._display_items[child.pointer]._shape == "rounded_rectangle"
    assert widget._display_items[f"@scope:{child_scope}:entry"].pos() == QPointF(-520, 40)
    assert widget._display_items[f"@scope:{child_scope}:exit"].pos() == QPointF(-100, 760)
    assert widget._draft_layout_entries[("/do", child.pointer)]["x"] == root_child_position.x()
    assert (
        widget._draft_layout_entries[(child_scope, child.pointer)]["x"] == direct_child_position.x()
    )

    new_baseline = {
        "schema_version": 1,
        "scopes": {
            "/do": {loop_start: {"x": 900, "y": 180}},
            child_scope: {child.pointer: {"x": -900, "y": 280}},
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 2, 1, new_baseline) == "applied"
    assert not widget._draft_layout_projection_active
    assert widget.saved_layout_revision == 1
    widget.current_scope_pointer = "/do"
    widget._rebuild(preserve_view=True)
    assert widget._display_items[loop_start].pos() == QPointF(900, 180)
    widget.current_scope_pointer = child_scope
    widget._rebuild(preserve_view=True)
    assert widget._display_items[child.pointer].pos() == QPointF(-900, 280)
    dialog.force_close()


def test_property_apply_preserves_user_view_and_selected_property_path() -> None:
    _app()
    dialog = _load_editable_graph(_sample_while_source())
    widget = dialog.graph_widget
    model = widget.model
    definition_id = dialog.current_definition_id
    assert model is not None and model.error is None
    assert definition_id is not None
    loop = next(node for node in model.nodes if node.name == "while-loop")
    assert (
        widget.apply_saved_layout_baseline(definition_id, 1, 0, {"schema_version": 1, "scopes": {}})
        == "applied"
    )
    view_state = _set_user_adjusted_graph_view(widget)
    property_path = ("metadata", "codexbridge-loop", "max_iterations")

    _apply_graph_property(
        dialog,
        node_pointer=loop.pointer,
        property_path=property_path,
        fragment="4",
    )

    assert "max_iterations: 4" in dialog.yaml_editor.toPlainText()
    assert widget._selected_pointer == loop.pointer
    assert widget._selected_display_id == f"@loop:{loop.pointer}:start"
    assert widget._selected_property is not None
    assert widget._selected_property.path == property_path
    assert widget.property_editor.toPlainText() == "4"
    assert not widget.has_unapplied_property_fragment
    _assert_graph_view_preserved(widget, view_state)
    dialog.force_close()


def test_yaml_reprojection_preserves_child_scope_loop_selection_property_and_view() -> None:
    _app()
    source = _sample_while_source()
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    definition_id = dialog.current_definition_id
    assert model is not None and model.error is None
    assert definition_id is not None
    loop = next(node for node in model.nodes if node.name == "while-loop")
    child = next(node for node in model.nodes if node.name == "increment-iteration")
    child_scope = loop.child_scope
    assert child_scope is not None
    assert (
        widget.apply_saved_layout_baseline(definition_id, 1, 0, {"schema_version": 1, "scopes": {}})
        == "applied"
    )

    widget._toggle_loop(loop.pointer)
    assert loop.pointer in widget._expanded_loop_pointers
    assert widget.select_node(loop.pointer)
    assert widget.open_child_scope_button.isEnabled()
    widget.open_child_scope_button.click()
    assert widget.current_scope_pointer == child_scope
    assert widget.select_node(child.pointer)
    property_path = child.properties[0].path
    property_item = next(
        widget.property_list.item(index)
        for index in range(widget.property_list.count())
        if widget.property_list.item(index).data(Qt.ItemDataRole.UserRole) == property_path
    )
    widget.property_list.setCurrentItem(property_item)
    view_state = _set_user_adjusted_graph_view(widget)

    changed_source = source.replace(
        "do:\n  - initialize-iteration",
        "do:\n  - before-loop: {set: {value: -1}}\n  - initialize-iteration",
        1,
    )
    assert changed_source != source
    dialog.yaml_editor.setPlainText(changed_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()

    changed_model = widget.model
    assert changed_model is not None and changed_model.error is None
    changed_loop = next(node for node in changed_model.nodes if node.name == "while-loop")
    changed_child = next(node for node in changed_model.nodes if node.name == "increment-iteration")
    changed_scope = changed_loop.child_scope
    assert changed_scope is not None and changed_child.scope_pointer == changed_scope
    assert changed_scope != child_scope
    assert widget.current_scope_pointer == changed_scope
    assert changed_loop.pointer in widget._expanded_loop_pointers
    assert widget._selected_pointer == changed_child.pointer
    assert widget._selected_display_id == changed_child.pointer
    assert widget._selected_property is not None
    assert widget._selected_property.path == property_path
    _assert_graph_view_preserved(widget, view_state)

    widget.current_scope_pointer = "/do"
    widget._rebuild(preserve_view=True)
    assert f"@loop:{changed_loop.pointer}:start" in widget._display_items
    dialog.force_close()


def test_reprojection_preserves_virtual_endpoint_and_removed_scope_returns_to_root() -> None:
    _app()
    source = _sample_while_source()
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    definition_id = dialog.current_definition_id
    assert model is not None and model.error is None
    assert definition_id is not None
    assert (
        widget.apply_saved_layout_baseline(definition_id, 1, 0, {"schema_version": 1, "scopes": {}})
        == "applied"
    )
    loop = next(node for node in model.nodes if node.name == "while-loop")
    initial_scope = loop.child_scope
    assert initial_scope is not None
    assert widget.select_node(loop.pointer)
    assert widget.open_child_scope_button.isEnabled()
    widget.open_child_scope_button.click()
    entry_display_id = f"@scope:{initial_scope}:entry"
    assert entry_display_id in widget._display_items
    widget._select_display_item(entry_display_id)
    assert widget._selected_display_id == entry_display_id
    view_state = _set_user_adjusted_graph_view(widget)

    reordered_source = source.replace(
        "do:\n  - initialize-iteration",
        "do:\n  - before-loop: {set: {value: -1}}\n  - initialize-iteration",
        1,
    )
    dialog.yaml_editor.setPlainText(reordered_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()
    changed_model = widget.model
    assert changed_model is not None and changed_model.error is None
    changed_loop = next(node for node in changed_model.nodes if node.name == "while-loop")
    changed_scope = changed_loop.child_scope
    assert changed_scope is not None and changed_scope != initial_scope
    assert widget.current_scope_pointer == changed_scope
    assert widget._selected_display_id == f"@scope:{changed_scope}:entry"
    _assert_graph_view_preserved(widget, view_state)

    loop_removed_source = _simple_graph_source(
        [
            "initialize-iteration: {set: {value: 0}}",
            "result: {set: {value: 1}}",
        ]
    )
    dialog.yaml_editor.setPlainText(loop_removed_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()
    assert widget.model is not None and widget.model.error is None
    assert widget.current_scope_pointer == "/do"
    assert widget._selected_display_id is None
    assert not widget._selected_node_pointers
    _assert_graph_view_preserved(widget, view_state)
    dialog.force_close()


def test_yaml_draft_reprojection_keeps_semantic_layout_and_excludes_changed_items() -> None:
    _app()
    source = _simple_graph_source(
        [
            "alpha: {set: {value: 1}}",
            "beta: {set: {value: 2}}",
            "rename-me: {set: {value: 3}}",
            "type-change: {set: {value: 4}}",
            "ambiguous: {set: {value: 5}}",
            "removed: {set: {value: 6}}",
        ]
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    baseline_positions = {
        node.name: QPointF(-7000 - index * 300, 7100 + index * 250)
        for index, node in enumerate(model.nodes)
    }
    baseline = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                node.pointer: {
                    "x": baseline_positions[node.name].x(),
                    "y": baseline_positions[node.name].y(),
                    "shape": "ellipse",
                }
                for node in model.nodes
            }
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 4, baseline) == "applied"

    changed_source = _simple_graph_source(
        [
            "beta: {set: {value: 22}}",
            "rename-me-new: {set: {value: 3}}",
            "type-change: {call: {workflow: other}}",
            "ambiguous: {set: {value: 51}}",
            "ambiguous: {set: {value: 52}}",
            "added: {set: {value: 7}}",
            "alpha: {set: {value: 1}}",
        ]
    )
    dialog.yaml_editor.setPlainText(changed_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()

    changed_model = widget.model
    assert changed_model is not None and changed_model.error is None
    nodes_by_name: dict[str, list[WorkflowGraphNode]] = {}
    for node in changed_model.nodes:
        nodes_by_name.setdefault(node.name, []).append(node)
    beta = nodes_by_name["beta"][0]
    assert widget._display_items[beta.pointer].pos() == baseline_positions["beta"]
    assert widget._display_items[beta.pointer]._shape == "ellipse"
    assert (
        widget._display_items[nodes_by_name["alpha"][0].pointer].pos()
        == baseline_positions["alpha"]
    )
    for changed_name in ("rename-me-new", "type-change", "added"):
        changed_position = widget._display_items[nodes_by_name[changed_name][0].pointer].pos()
        assert all(changed_position != prior for prior in baseline_positions.values())
    assert len(nodes_by_name["ambiguous"]) == 2
    assert all(
        all(
            widget._display_items[node.pointer].pos() != prior
            for prior in baseline_positions.values()
        )
        for node in nodes_by_name["ambiguous"]
    )
    assert all(node.name != "removed" for node in changed_model.nodes)
    assert widget.saved_layout_loaded and widget.saved_layout_revision == 4
    assert widget._draft_layout_projection_active
    assert not widget.layout_source_eligible
    assert widget.layout_preview_snapshot() == widget._saved_layout_snapshot()
    dialog.force_close()


def test_reprojected_multi_selection_uses_semantics_and_clears_ambiguous_changes() -> None:
    _app()
    source = _simple_graph_source(
        [
            "alpha: {set: {value: 1}}",
            "beta: {set: {value: 2}}",
            "gamma: {set: {value: 3}}",
            "ambiguous: {set: {value: 4}}",
        ]
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    definition_id = dialog.current_definition_id
    assert model is not None and model.error is None
    assert definition_id is not None
    assert (
        widget.apply_saved_layout_baseline(definition_id, 1, 0, {"schema_version": 1, "scopes": {}})
        == "applied"
    )
    prior = {node.name: node.pointer for node in model.nodes}
    assert widget._replace_node_selection({prior["alpha"], prior["beta"], prior["ambiguous"]})
    view_state = _set_user_adjusted_graph_view(widget)

    reordered_source = _simple_graph_source(
        [
            "gamma: {set: {value: 3}}",
            "ambiguous: {set: {value: 4}}",
            "alpha: {set: {value: 1}}",
            "beta: {set: {value: 2}}",
        ]
    )
    dialog.yaml_editor.setPlainText(reordered_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()
    reordered_model = widget.model
    assert reordered_model is not None and reordered_model.error is None
    current = {node.name: node.pointer for node in reordered_model.nodes}
    assert widget._selected_node_pointers == {
        current["alpha"],
        current["beta"],
        current["ambiguous"],
    }
    _assert_graph_view_preserved(widget, view_state)

    changed_source = _simple_graph_source(
        [
            "gamma: {set: {value: 3}}",
            "alpha: {call: {workflow: alpha}}",
            "beta-renamed: {set: {value: 2}}",
            "ambiguous: {set: {value: 4}}",
            "ambiguous: {set: {value: 5}}",
        ]
    )
    dialog.yaml_editor.setPlainText(changed_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()
    assert not widget._selected_node_pointers
    assert widget._selected_display_id is None
    assert widget._selected_pointer is None

    changed_model = widget.model
    assert changed_model is not None and changed_model.error is None
    gamma = next(node for node in changed_model.nodes if node.name == "gamma")
    assert widget.select_node(gamma.pointer)
    deleted_source = _simple_graph_source(
        [
            "alpha: {call: {workflow: alpha}}",
            "beta-renamed: {set: {value: 2}}",
            "ambiguous: {set: {value: 4}}",
            "ambiguous: {set: {value: 5}}",
        ]
    )
    dialog.yaml_editor.setPlainText(deleted_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()
    assert not widget._selected_node_pointers
    assert widget._selected_pointer is None
    _assert_graph_view_preserved(widget, view_state)
    dialog.force_close()


def test_reprojection_different_revision_fits_but_same_revision_keeps_explicit_fit_state() -> None:
    _app()
    source = _simple_graph_source(["first: {set: {value: 1}}", "second: {set: {value: 2}}"])
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    assert (
        widget.apply_saved_layout_baseline(definition_id, 1, 0, {"schema_version": 1, "scopes": {}})
        == "applied"
    )
    first_model = widget.model
    assert first_model is not None and first_model.error is None
    first_pointer = next(node.pointer for node in first_model.nodes if node.name == "first")
    assert widget.select_node(first_pointer)
    _set_user_adjusted_graph_view(widget)

    second_source = source.replace("value: 1", "value: 10")
    assert widget.set_source(second_source, layout_source_identity=(definition_id, 2))
    assert widget._selected_pointer is None
    assert not widget.graph_view._user_adjusted_view

    widget.graph_view.fit_graph()
    fit_transform = widget.graph_view.transform()
    assert not widget.graph_view._user_adjusted_view
    third_source = second_source.replace("value: 10", "value: 11")
    assert widget.set_source(third_source, layout_source_identity=(definition_id, 2))
    assert widget.graph_view.transform() == fit_transform
    assert not widget.graph_view._user_adjusted_view
    dialog.force_close()


def test_existing_layout_preview_survives_draft_reprojection_and_can_be_discarded() -> None:
    _app()
    source = _simple_graph_source(["first: {set: {value: 1}}"])
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    pointer = "/do/0/first"
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    baseline = {
        "schema_version": 1,
        "scopes": {"/do": {pointer: {"x": 180, "y": 260, "shape": "diamond"}}},
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 3, baseline) == "applied"
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: QPointF(180, 260)})
    preview_position = QPointF(520, 640)
    assert widget._apply_layout_preview_positions({pointer: preview_position})
    widget._finish_layout_preview(before)

    changed_source = source.replace("value: 1", "value: 2")
    dialog.yaml_editor.setPlainText(changed_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()
    assert widget._display_items[pointer].pos() == preview_position
    assert widget.layout_preview_dirty
    assert widget._draft_layout_preview_dirty
    assert widget.saved_layout_revision == 3

    assert dialog.discard_layout_preview()
    assert widget._display_items[pointer].pos() == QPointF(180, 260)
    assert not widget.layout_preview_dirty
    assert not widget._draft_layout_preview_dirty
    assert widget.saved_layout_loaded and widget.saved_layout_revision == 3

    dialog.discard_draft()
    dialog._refresh_graph_if_visible()
    assert widget.model is not None and widget.model.source_yaml == source
    assert not widget._draft_layout_projection_active
    assert widget.apply_saved_layout_baseline(definition_id, 1, 3, baseline) == "applied"
    assert widget._display_items[pointer].pos() == QPointF(180, 260)
    dialog.force_close()


def test_invalid_yaml_intermediate_keeps_layout_for_next_valid_draft() -> None:
    _app()
    source = _simple_graph_source(["first: {set: {value: 1}}"])
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    pointer = "/do/0/first"
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    baseline = {
        "schema_version": 1,
        "scopes": {"/do": {pointer: {"x": 340, "y": -220, "shape": "ellipse"}}},
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 2, baseline) == "applied"
    assert widget.select_node(pointer)

    dialog.yaml_editor.setPlainText("document: {name: graph}\ndo: [\n")
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()
    assert widget.model is not None and widget.model.error is not None
    assert widget.saved_layout_loaded and widget.saved_layout_revision == 2
    assert widget._selected_pointer is None

    corrected_source = source.replace("value: 1", "value: 2")
    dialog.yaml_editor.setPlainText(corrected_source)
    dialog._graph_refresh_timer.stop()
    dialog._refresh_graph_if_visible()
    assert widget.model is not None and widget.model.error is None
    assert widget._display_items[pointer].pos() == QPointF(340, -220)
    assert widget._display_items[pointer]._shape == "ellipse"
    assert widget.saved_layout_loaded and widget.saved_layout_revision == 2
    assert widget._selected_pointer is None
    dialog.force_close()


def test_saved_layout_rejects_invalid_coordinates_and_shapes_without_partial_apply() -> None:
    _app()
    source = "document:\n  name: graph\ndo:\n  - first: {set: {value: 1}}\n"
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    node = model.nodes[0]
    assert (
        widget.apply_saved_layout_baseline(
            "00000000-0000-4000-8000-000000000001",
            1,
            0,
            {
                "schema_version": 1,
                "scopes": {node.scope_pointer: {node.pointer: {"x": True, "y": 20}}},
            },
        )
        == "invalid"
    )
    assert not widget._saved_layout_nodes
    dialog.force_close()


def test_layout_preview_shape_auto_restore_discard_and_reset_are_distinct() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - loop:",
            '      for: {in: "${ .items }", each: item}',
            "      do:",
            "        - inside: {set: {value: 1}}",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    loop = next(node for node in model.nodes if node.name == "loop")
    child = next(node for node in model.nodes if node.name == "inside")
    assert child.scope_pointer == loop.child_scope
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    baseline = {
        "schema_version": 1,
        "scopes": {
            "/do": {loop.pointer: {"x": 180, "y": 240, "shape": "diamond"}},
            child.scope_pointer: {child.pointer: {"x": -120, "y": 360, "shape": "hexagon"}},
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 8, baseline) == "applied"
    widget.set_layout_editing_enabled(True)
    assert widget.select_node(loop.pointer)
    loop_display_id = widget._selected_display_id
    assert loop_display_id is not None
    baseline_position = widget.node_items[loop.pointer].pos()
    automatic_index = widget.shape_preset_combo.findData("")
    widget.shape_preset_combo.setCurrentIndex(automatic_index)

    automatic_snapshot = widget.layout_preview_snapshot()
    assert automatic_snapshot is not None
    automatic_scopes = automatic_snapshot["scopes"]
    assert automatic_scopes["/do"][f"@loop:{loop.pointer}:start"] == {
        "x": baseline_position.x(),
        "y": baseline_position.y(),
    }
    assert automatic_scopes[child.scope_pointer][child.pointer] == {
        "x": -120.0,
        "y": 360.0,
        "shape": "hexagon",
    }
    assert widget.layout_preview_dirty
    loop_identity = (widget.current_scope_pointer, loop_display_id)
    assert widget._shape_overrides[loop_identity] is None
    widget.reset_shape_button.click()
    assert not widget.layout_preview_dirty
    assert loop_identity not in widget._shape_overrides

    widget.shape_preset_combo.setCurrentIndex(automatic_index)
    assert widget.reset_layout_preview()
    reset_snapshot = widget.layout_preview_snapshot()
    assert reset_snapshot == {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {},
        "edge_endpoint_overrides_by_scope": {},
    }
    assert widget.layout_preview_dirty
    assert widget.discard_layout_preview()
    assert widget.layout_preview_snapshot() == widget._saved_layout_snapshot()
    assert widget.saved_layout_revision == 8
    assert widget._selected_pointer == loop.pointer
    dialog.force_close()


def test_flow_direction_reflows_only_automatic_positions_and_routes_edges() -> None:
    _app()
    source = (
        "document:\n  name: graph\ndo:\n"
        "  - first: {set: {value: 1}}\n  - second: {set: {value: 2}}\n"
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    first, second = (node.pointer for node in widget.model.nodes)  # type: ignore[union-attr]
    baseline_position = QPointF(880.0, -240.0)
    baseline = {
        "schema_version": 1,
        "scopes": {"/do": {first: {"x": 880, "y": -240, "shape": "diamond"}}},
    }
    assert (
        widget.apply_saved_layout_baseline(dialog.current_definition_id or "", 1, 2, baseline)
        == "applied"
    )
    widget.set_layout_editing_enabled(True)
    initial_automatic_position = QPointF(widget._display_items[second].pos())

    widget.set_flow_direction_state("left_to_right", 1)
    manual_item = widget._display_items[first]
    automatic_item = widget._display_items[second]
    assert manual_item.pos() == baseline_position
    assert automatic_item.pos() != initial_automatic_position
    edge = next(item for item in widget._edge_items if item.data(1) == first)
    points = edge.data(6)
    assert isinstance(points, tuple)
    assert manual_item.shape().contains(
        QPointF(points[0][0] - manual_item.pos().x(), points[0][1] - manual_item.pos().y())
    )

    widget.set_flow_direction_state("right_to_left", 2)
    manual_item = widget._display_items[first]
    assert manual_item.pos() == baseline_position
    edge = next(item for item in widget._edge_items if item.data(1) == first)
    points = edge.data(6)
    assert isinstance(points, tuple)
    assert manual_item.shape().contains(
        QPointF(points[0][0] - manual_item.pos().x(), points[0][1] - manual_item.pos().y())
    )
    dialog.force_close()


def test_explicit_flow_relayout_preserves_shapes_and_supports_undo_redo() -> None:
    _app()
    source = (
        "document:\n  name: graph\ndo:\n"
        "  - first: {set: {value: 1}}\n  - second: {set: {value: 2}}\n"
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    pointer = widget.model.nodes[0].pointer  # type: ignore[union-attr]
    baseline = {
        "schema_version": 1,
        "scopes": {"/do": {pointer: {"x": 880, "y": -240, "shape": "diamond"}}},
    }
    assert (
        widget.apply_saved_layout_baseline(dialog.current_definition_id or "", 1, 2, baseline)
        == "applied"
    )
    widget.set_layout_editing_enabled(True)
    widget.set_flow_direction_state("left_to_right", 1)
    assert widget.select_node(pointer)
    saved_position = QPointF(widget._display_items[pointer].pos())

    assert widget.reset_layout_coordinates_preview()
    reset_position = QPointF(widget._display_items[pointer].pos())
    assert reset_position != saved_position
    assert widget.layout_preview_dirty
    preview = widget.layout_preview_snapshot()
    assert preview is not None
    entry = preview["scopes"]["/do"][pointer]  # type: ignore[index]
    assert entry["shape"] == "diamond"
    assert (entry["x"], entry["y"]) == (reset_position.x(), reset_position.y())
    assert widget.undo_layout_preview()
    assert widget._display_items[pointer].pos() == saved_position
    assert widget.layout_preview_snapshot() == widget._saved_layout_snapshot()
    assert widget.redo_layout_preview()
    assert widget._display_items[pointer].pos() == reset_position
    assert widget.layout_preview_snapshot() == preview
    assert widget.discard_layout_preview()
    assert not widget.layout_preview_dirty
    assert widget._display_items[pointer].pos() == saved_position
    dialog.force_close()


def test_flow_direction_controls_require_eligible_source_without_layout_baseline() -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(presentation_mode="v2")
    assert widget.set_source("document:\n  name: graph\ndo:\n  - first: {set: {value: 1}}\n")
    assert widget.flow_direction_combo is not None
    assert widget.flow_direction_save_button is not None
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    widget.set_flow_direction_state("top_to_bottom", 0, loaded=True)
    assert not widget.saved_layout_loaded

    requests: list[tuple[str, int]] = []
    widget.flow_direction_save_requested.connect(
        lambda direction, version: requests.append((direction, version))
    )
    widget.flow_direction_combo.setCurrentIndex(
        widget.flow_direction_combo.findData("left_to_right")
    )
    assert not widget.flow_direction_combo.isEnabled()
    assert not widget.flow_direction_save_button.isEnabled()

    widget.set_layout_source_eligible(True)
    assert widget.flow_direction_combo.isEnabled()
    assert widget.flow_direction_save_button.isEnabled()
    widget.set_layout_source_eligible(False)
    assert not widget.flow_direction_combo.isEnabled()
    assert not widget.flow_direction_save_button.isEnabled()
    widget.flow_direction_save_button.click()
    assert requests == []
    widget.close()


def test_flow_direction_controls_are_graph_edit_only_and_save_explicitly() -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(presentation_mode="v2")
    assert widget.set_source("document:\n  name: graph\ndo:\n  - first: {set: {value: 1}}\n")
    assert widget.flow_direction_combo is not None
    assert widget.flow_direction_save_button is not None
    assert [
        widget.flow_direction_combo.itemData(index)
        for index in range(widget.flow_direction_combo.count())
    ] == ["top_to_bottom", "left_to_right", "right_to_left"]
    widget.set_read_only(False)
    widget.set_layout_source_eligible(True)
    widget.set_flow_direction_state("top_to_bottom", 0, loaded=True)
    widget.set_layout_editing_enabled(True)
    requests: list[tuple[str, int]] = []
    widget.flow_direction_save_requested.connect(
        lambda direction, version: requests.append((direction, version))
    )
    widget.flow_direction_combo.setCurrentIndex(
        widget.flow_direction_combo.findData("left_to_right")
    )
    assert widget.flow_direction_save_button.isEnabled()
    widget.flow_direction_save_button.click()
    assert requests == [("left_to_right", 0)]
    widget.set_flow_direction_state("top_to_bottom", 0, loaded=True, saving=True, apply=False)
    assert not widget.flow_direction_combo.isEnabled()
    widget.set_flow_direction_save_failed()
    assert widget.flow_direction_combo.currentData() == "top_to_bottom"
    widget.set_read_only(True)
    assert not widget.flow_direction_combo.isEnabled()
    widget.close()


def test_shape_only_preview_snapshot_includes_current_real_node_coordinates() -> None:
    _app()
    dialog = _load_editable_graph("document:\n  name: graph\ndo:\n  - first: {set: {value: 1}}\n")
    widget = dialog.graph_widget
    pointer = "/do/0/first"
    definition_id = dialog.current_definition_id
    assert definition_id is not None
    assert (
        widget.apply_saved_layout_baseline(definition_id, 1, 0, {"schema_version": 1, "scopes": {}})
        == "applied"
    )
    widget.set_layout_editing_enabled(True)
    assert widget.select_node(pointer)
    current_position = widget.node_items[pointer].pos()
    widget.shape_preset_combo.setCurrentIndex(widget.shape_preset_combo.findData("ellipse"))

    snapshot = widget.layout_preview_snapshot()
    assert snapshot is not None
    assert snapshot["scopes"]["/do"][pointer] == {
        "x": current_position.x(),
        "y": current_position.y(),
        "shape": "ellipse",
    }
    dialog.force_close()


def test_v2_layout_toolbar_exposes_save_discard_reset_and_busy_state() -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(presentation_mode="v2")
    source = "document:\n  name: graph\ndo:\n  - first: {set: {value: 1}}\n"
    assert widget.set_source(source)
    widget.set_read_only(False)
    widget.set_layout_source_eligible(True)
    pointer = "/do/0/first"
    baseline = {
        "schema_version": 1,
        "scopes": {"/do": {pointer: {"x": 120, "y": 240, "shape": "ellipse"}}},
    }
    assert (
        widget.apply_saved_layout_baseline("00000000-0000-4000-8000-000000000099", 1, 3, baseline)
        == "applied"
    )
    widget.set_layout_editing_enabled(True)
    assert widget.layout_persistence_button is not None
    assert widget.layout_save_action is not None
    assert widget.layout_discard_action is not None
    assert widget.layout_reset_action is not None
    assert widget.layout_refresh_action is not None
    assert not widget.layout_save_action.isEnabled()
    assert widget.layout_reset_action.isEnabled()

    assert widget.reset_layout_preview()
    assert widget.layout_preview_dirty
    assert widget.layout_save_action.isEnabled()
    assert widget.layout_discard_action.isEnabled()
    assert not widget.layout_reset_action.isEnabled()
    save_requests: list[None] = []
    widget.layout_save_requested.connect(lambda: save_requests.append(None))
    widget.layout_save_action.trigger()
    assert save_requests == [None]
    widget.set_saved_layout_request_state(saving=True)
    assert not widget._layout_preview_editable()
    assert not widget.layout_save_action.isEnabled()
    assert not widget.layout_discard_action.isEnabled()
    assert not widget.layout_reset_action.isEnabled()
    assert not widget.layout_refresh_action.isEnabled()

    widget.set_saved_layout_request_state(saving=False)
    widget.discard_layout_preview()
    assert not widget.layout_preview_dirty
    assert widget.saved_layout_revision == 3
    widget.close()


def test_add_node_is_one_undoable_source_preserving_edit() -> None:
    _app()
    source = "\n".join(
        (
            'document: {dsl: 1.0.3, namespace: codexbridge, name: "graph 🌟", version: 1.0.0}',
            "evaluate: {language: jq, mode: strict}",
            "# keep this comment byte-for-byte",
            "do:",
            "  - first: {set: {value: before, unknown: keep}}",
            "",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    assert widget.select_node("/do/0/first")

    assert widget.add_task_with_template("second", "set")
    changed = dialog.yaml_editor.toPlainText()
    assert changed != source
    assert "# keep this comment byte-for-byte" in changed
    assert "unknown: keep" in changed
    assert "second:" in changed
    assert widget._selected_pointer == "/do/1/second"

    dialog.yaml_editor.undo()
    assert dialog.yaml_editor.toPlainText() == source
    dialog.yaml_editor.redo()
    assert dialog.yaml_editor.toPlainText() == changed
    dialog.force_close()


def test_add_command_call_node_uses_bounded_argv_template() -> None:
    import yaml

    from codex_bridge.console.workflow_definition_graph_edit import default_call_arguments_yaml

    _app()
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: before}}\n"
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    template = default_call_arguments_yaml("codexbridge-command")
    assert widget.add_task_with_template(
        "run-command",
        "call",
        call_target="codexbridge-command",
        call_arguments_yaml=template,
    )
    edited = yaml.safe_load(dialog.yaml_editor.toPlainText())
    command_spec = edited["do"][1]["run-command"]
    assert command_spec["call"] == "codexbridge-command"
    assert command_spec["with"]["operation"] == "execute"
    assert command_spec["with"]["argv"][0] == "powershell"
    assert command_spec["with"]["timeout_seconds"] == 60
    assert command_spec["with"]["output_limit_bytes"] == 4096
    dialog.force_close()


def test_graph_property_editor_can_edit_agent_cwd_with_japanese_path() -> None:
    _app()
    source = _simple_graph_source(
        [
            "agent: {call: codexbridge-agent, with: {provider: codex, "
            'session: {mode: new}, options: {cwd: "D:/old"}, prompt: "hello"}}'
        ]
    )
    dialog = _load_editable_graph(source)

    _apply_graph_property(
        dialog,
        node_pointer="/do/0/agent",
        property_path=("with", "options", "cwd"),
        fragment='"D:/作業/別worktree"',
    )

    model = dialog.graph_widget.model
    assert model is not None
    assert "D:/作業/別worktree" in model.source_yaml
    dialog.force_close()


def test_graph_property_initialization_is_silent_but_user_edit_emits_draft_changed() -> None:
    _app()
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - sample: {set: {value: before}}\n"
    )
    dialog = _load_editable_graph(source)
    graph = dialog.graph_widget
    draft_changes: list[None] = []
    property_text_changes: list[None] = []
    graph.draft_changed.connect(lambda: draft_changes.append(None))
    graph.property_editor.textChanged.connect(lambda: property_text_changes.append(None))

    assert graph.set_source(source)
    assert draft_changes == []
    assert property_text_changes == []
    assert graph.select_node("/do/0/sample")
    assert draft_changes == []
    assert property_text_changes == []

    graph.property_editor.setFocus()
    graph.property_editor.selectAll()
    QTest.keyClicks(graph.property_editor, "after")
    assert draft_changes
    assert property_text_changes
    assert graph.has_unapplied_property_fragment
    dialog.force_close()


def test_root_exit_terminal_message_editor_applies_discards_and_removes_setting() -> None:
    _app()
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "# preserve this comment\n"
        "do:\n  - sample: {set: {value: 1}}\n"
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    exit_pointer = "@scope:/do:exit"
    assert exit_pointer in widget.node_items
    assert widget.select_node(exit_pointer)
    assert widget._selected_pointer == exit_pointer
    assert widget.terminal_message_panel.isVisible()
    assert dialog.yaml_editor.toPlainText() == source
    widget.set_read_only(True)
    assert widget.terminal_message_template_editor.isReadOnly()
    assert not widget.apply_terminal_message_button.isEnabled()
    widget.set_read_only(False)
    widget.mark_source_stale()
    assert widget.terminal_message_template_editor.isReadOnly()
    assert not widget.apply_terminal_message_button.isEnabled()
    assert widget.set_source(source)
    widget.set_read_only(False)
    assert widget.select_node(exit_pointer)

    widget.terminal_message_template_editor.setPlainText("Reviewed {{status}}")
    widget.terminal_message_bindings_editor.setPlainText(
        'status:\n  from: "${ $business_status }"\n  format: text\n'
    )
    assert widget.has_unapplied_property_fragment
    assert not widget.select_node("/do/0/sample")
    assert widget._selected_pointer == exit_pointer
    assert widget.terminal_message_template_editor.toPlainText() == "Reviewed {{status}}"
    assert dialog.yaml_editor.toPlainText() == source
    widget.apply_terminal_message_button.click()
    applied = dialog.yaml_editor.toPlainText()
    assert applied != source
    assert "# preserve this comment" in applied
    assert "codexbridge-terminal-message" in applied
    assert "@scope:/do:exit" == widget._selected_pointer

    widget.terminal_message_template_editor.setPlainText("Unapplied replacement")
    assert widget.has_unapplied_property_fragment
    widget.discard_terminal_message_button.click()
    assert not widget.has_unapplied_property_fragment
    assert widget.terminal_message_template_editor.toPlainText() == "Reviewed {{status}}"
    assert widget.select_node("/do/0/sample")
    assert widget._selected_pointer == "/do/0/sample"
    assert widget.select_node(exit_pointer)

    widget.remove_terminal_message_button.click()
    removed = dialog.yaml_editor.toPlainText()
    assert "codexbridge-terminal-message" not in removed
    assert "# preserve this comment" in removed

    nested_source = source.replace(
        "  - sample: {set: {value: 1}}",
        "  - group:\n      do:\n        - sample: {set: {value: 1}}",
    )
    dialog.force_close()
    nested_dialog = _load_editable_graph(nested_source)
    nested_widget = nested_dialog.graph_widget
    assert nested_widget.select_node("/do/0/group")
    nested_widget.open_child_scope_button.click()
    assert nested_widget.current_scope_pointer == "/do/0/group/do"
    assert "@scope:/do/0/group/do:exit" not in nested_widget.node_items
    assert not nested_widget.select_node("@scope:/do/0/group/do:exit")
    nested_dialog.force_close()


def test_graph_node_label_is_retained_and_readable_in_light_and_dark_themes() -> None:
    app = _app()
    prior_palette = app.palette()
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\ndo:\n  - sample: {set: {value: 1}}\n"
    )
    dialog = _load_editable_graph(source)
    node = dialog.graph_widget.node_items["/do/0/sample"]
    labels = [item for item in node.childItems() if isinstance(item, QGraphicsTextItem)]
    assert len(labels) == 1
    label = labels[0]
    try:
        cursor = QTextCursor(label.document())
        cursor.select(QTextCursor.SelectionType.Document)
        assert cursor.charFormat().foreground().color().name() == "#172a3b"

        for window_color, palette_text in (("#202124", "#ffffff"), ("#ffffff", "#101010")):
            palette = QPalette(prior_palette)
            palette.setColor(QPalette.ColorRole.Window, QColor(window_color))
            palette.setColor(QPalette.ColorRole.Text, QColor(palette_text))
            app.setPalette(palette)
            image = QImage(240, 96, QImage.Format.Format_ARGB32)
            image.fill(QColor("#ffffff"))
            painter = QPainter(image)
            dialog.graph_widget.graph_scene.render(
                painter,
                QRectF(0, 0, 240, 96),
                node.sceneBoundingRect(),
            )
            painter.end()
            dark_pixels = sum(
                1
                for y in range(8, 68)
                for x in range(8, 210)
                if (
                    image.pixelColor(x, y).red() < 100
                    and image.pixelColor(x, y).green() < 100
                    and image.pixelColor(x, y).blue() < 130
                )
            )
            assert dark_pixels >= 8
    finally:
        dialog.force_close()
        app.setPalette(prior_palette)


def test_definition_display_name_is_editable_and_keeps_internal_pointer_identity() -> None:
    _app()
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: alias, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - internal_task: {metadata: {display_name: "日本語の長い表示名を折り返し表示"}, set: {value: 1}}
"""
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    pointer = "/do/0/internal_task"
    assert widget.select_node(pointer)
    item = widget.node_items[pointer]
    assert "日本語の長い表示名を折り返し表示" in item.toolTip()
    assert "internal_task" in item.toolTip()
    assert "internal_task" in widget.node_identity_label.text()
    assert "日本語の長い表示名を折り返し表示" in widget.node_identity_label.text()
    assert widget.display_name_button.isEnabled()
    assert widget.clear_display_name_button.isEnabled()

    widget.structure_edit_requested.emit(
        "set_display_name",
        {"node_pointer": pointer, "display_name": "子issueを順番に処理"},
        dialog.yaml_editor.toPlainText(),
    )
    changed = dialog.yaml_editor.toPlainText()
    changed_graph = parse_workflow_definition_graph(changed)
    assert changed_graph.error is None
    assert changed_graph.node(pointer).name == "internal_task"
    assert changed_graph.node(pointer).display_name == "子issueを順番に処理"

    widget.structure_edit_requested.emit(
        "set_display_name",
        {"node_pointer": pointer, "display_name": None},
        changed,
    )
    cleared = parse_workflow_definition_graph(dialog.yaml_editor.toPlainText())
    assert cleared.error is None
    assert cleared.node(pointer).name == "internal_task"
    assert cleared.node(pointer).display_name is None
    dialog.force_close()


def test_rename_dispatch_updates_explicit_reference_and_rejects_stale_source() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - first: {set: {value: 1}, future: keep}",
            "  - second: {set: {value: 2}, then: first}",
            "",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget

    widget.structure_edit_requested.emit(
        "rename_task",
        {"node_pointer": "/do/0/first", "new_name": "renamed"},
        source,
    )
    changed = dialog.yaml_editor.toPlainText()
    assert '"renamed":' in changed
    assert 'then: "renamed"' in changed
    assert "future: keep" in changed
    assert widget._selected_pointer == "/do/0/renamed"

    widget.structure_edit_requested.emit("delete_task", {"node_pointer": "/do/0/renamed"}, source)
    assert dialog.yaml_editor.toPlainText() == changed
    assert widget._stale
    dialog.force_close()


def test_unapplied_property_fragment_blocks_save_run_and_selection(monkeypatch) -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - first: {set: {value: before}}",
            "  - second: {set: {value: other}}",
            "",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    assert widget.select_node("/do/0/first")
    property_item = next(
        widget.property_list.item(index)
        for index in range(widget.property_list.count())
        if widget.property_list.item(index).data(Qt.ItemDataRole.UserRole) == ("set", "value")
    )
    widget.property_list.setCurrentItem(property_item)
    widget.property_editor.setPlainText("unapplied value")

    assert dialog.is_dirty
    assert dialog.draft_payload() == (None, "unapplied_graph_fragment")
    assert not dialog.validate_button.isEnabled()
    assert not dialog.save_revision_button.isEnabled()
    assert not dialog.run_saved_revision_button.isEnabled()
    assert not widget.add_node_button.isEnabled()
    assert not widget.select_node("/do/0/second")
    assert widget._selected_pointer == "/do/0/first"
    widget.refresh()
    assert widget.model is not None and widget.model.source_yaml == source

    widget.discard_fragment_button.click()
    assert not dialog.is_dirty
    assert dialog.run_saved_revision_button.isEnabled()
    assert dialog.draft_payload()[1] is None

    widget.property_editor.setPlainText("another local value")
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    assert dialog.confirm_discard("switching definitions")
    assert not widget.has_unapplied_property_fragment
    assert not dialog.is_dirty
    dialog.force_close()


def test_switch_case_edit_uses_the_same_source_patch_path() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - choose:",
            "      switch:",
            "        - ready:",
            '            when: "${ .ready }"',
            "            then: continue",
            "        - default:",
            "            then: exit",
            "",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    assert widget.select_node("/do/0/choose")
    assert widget.branch_list.count() == 2
    assert widget.add_case_button.isEnabled()

    widget.structure_edit_requested.emit(
        "edit_switch_case",
        {
            "node_pointer": "/do/0/choose",
            "case_index": 0,
            "when_expression": "${ .ready == true }",
            "target": "exit",
        },
        source,
    )
    changed = dialog.yaml_editor.toPlainText()
    assert 'when: "${ .ready == true }"' in changed
    assert "then: exit" in changed
    assert dialog.is_dirty
    dialog.force_close()


def test_loop_shapes_inline_nested_bodies_and_session_shape_presets_keep_source_unchanged() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - plain: {set: {value: 1}}",
            "  - choose:",
            "      switch:",
            "        - ready: {when: '${ .ready }', then: continue}",
            "        - default: {then: continue}",
            "  - outer:",
            '      for: {in: "${ .items }", each: item}',
            "      do:",
            "        - middle:",
            "            metadata:",
            "              codexbridge-loop:",
            "                version: 1",
            "                mode: while",
            '                condition: "${ true }"',
            "            do:",
            "              - repeat:",
            "                  metadata:",
            "                    codexbridge-loop:",
            "                      version: 1",
            "                      mode: repeat-until",
            '                      condition: "${ true }"',
            "                  do:",
            "                    - leaf: {set: {value: 2}}",
            "",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    plain_pointer = "/do/0/plain"
    switch_pointer = "/do/1/choose"
    outer_pointer = "/do/2/outer"
    middle_pointer = f"{outer_pointer}/do/0/middle"
    repeat_pointer = f"{middle_pointer}/do/0/repeat"
    leaf_pointer = f"{repeat_pointer}/do/0/leaf"

    assert (
        widget.node_items[plain_pointer]
        .shape()
        .contains(
            widget.node_items[plain_pointer].mapFromScene(
                widget.node_items[plain_pointer].sceneBoundingRect().center()
            )
        )
    )
    assert widget.node_items[plain_pointer]._shape == "rounded_rectangle"
    assert widget.node_items[switch_pointer]._shape == "diamond"
    assert widget.node_items[outer_pointer]._shape == "loop_start"
    assert all(not pointer.startswith("@loop:") for pointer in widget.node_items)

    assert widget.select_node(outer_pointer)
    original_source = dialog.yaml_editor.toPlainText()
    widget.shape_preset_combo.setCurrentIndex(widget.shape_preset_combo.findData("hexagon"))
    assert widget.node_items[outer_pointer]._shape == "hexagon"
    assert dialog.yaml_editor.toPlainText() == original_source
    widget.reset_shape_button.click()
    assert widget.node_items[outer_pointer]._shape == "loop_start"
    assert dialog.yaml_editor.toPlainText() == original_source
    assert f"@loop:{outer_pointer}:start" in widget._display_items
    assert f"@loop:{outer_pointer}:end" in widget._display_items
    assert leaf_pointer not in widget.node_items
    collapsed_end = widget._display_items[f"@loop:{outer_pointer}:end"]
    assert collapsed_end._shape == "loop_end"
    collapsed_body_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "loop_body"
        and item.data(1) == outer_pointer
    )
    assert collapsed_body_edge.data(4) == shape_port_point(
        widget._display_items[f"@loop:{outer_pointer}:start"].shape(),
        widget._display_items[f"@loop:{outer_pointer}:start"].sceneBoundingRect(),
        "bottom",
    )
    assert collapsed_body_edge.data(5) == shape_port_point(
        collapsed_end.shape(), collapsed_end.sceneBoundingRect(), "top"
    )

    widget._toggle_loop(outer_pointer)
    assert middle_pointer in widget.node_items
    assert f"@loop:{outer_pointer}:start" in widget._display_items
    assert f"@loop:{outer_pointer}:end" in widget._display_items
    assert widget.node_items[middle_pointer]._shape == "loop_start"
    widget._toggle_loop(middle_pointer)
    middle_end = widget._display_items[f"@loop:{middle_pointer}:end"]
    middle_start = widget._display_items[f"@loop:{middle_pointer}:start"]
    middle_end_labels = [
        item.toPlainText()
        for item in middle_end.childItems()
        if isinstance(item, QGraphicsTextItem)
    ]
    middle_start_labels = [
        item.toPlainText()
        for item in middle_start.childItems()
        if isinstance(item, QGraphicsTextItem)
    ]
    assert any(
        "condition" in label.lower() and "before body" in label.lower()
        for label in middle_start_labels
    )
    assert not any("before body" in label.lower() for label in middle_end_labels)
    assert any("loop end" in label.lower() for label in middle_end_labels)
    assert repeat_pointer in widget.node_items
    assert f"@loop:{middle_pointer}:end" in widget._display_items
    widget._toggle_loop(repeat_pointer)
    assert leaf_pointer in widget.node_items
    repeat_end = widget._display_items[f"@loop:{repeat_pointer}:end"]
    repeat_labels = [
        item.toPlainText()
        for item in repeat_end.childItems()
        if isinstance(item, QGraphicsTextItem)
    ]
    assert any("condition" in label.lower() and "true" in label.lower() for label in repeat_labels)
    assert dialog.yaml_editor.toPlainText() == original_source

    assert widget.select_node(middle_pointer)
    condition_item = next(
        widget.property_list.item(index)
        for index in range(widget.property_list.count())
        if widget.property_list.item(index).data(Qt.ItemDataRole.UserRole)
        == ("metadata", "codexbridge-loop", "condition")
    )
    widget.property_list.setCurrentItem(condition_item)
    widget.property_editor.setPlainText("${ false }")
    assert widget.has_unapplied_property_fragment
    widget._toggle_loop(middle_pointer)
    assert middle_pointer in widget._expanded_loop_pointers
    assert dialog.yaml_editor.toPlainText() == original_source
    widget.discard_fragment_button.click()
    assert not widget.has_unapplied_property_fragment
    dialog.force_close()


def test_expanded_definition_loop_edges_attach_to_the_matching_loop_outlines() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - empty_for:",
            '      for: {in: "${ .items }", each: item}',
            "      do: []",
            "  - single_while:",
            "      metadata:",
            "        codexbridge-loop:",
            "          version: 1",
            "          mode: while",
            '          condition: "${ .again }"',
            "      do:",
            "        - only: {set: {value: 1}, then: exit}",
            "  - outer_for:",
            '      for: {in: "${ .items }", each: item}',
            "      do:",
            "        - inner_repeat:",
            "            metadata:",
            "              codexbridge-loop:",
            "                version: 1",
            "                mode: repeat-until",
            '                condition: "${ .done }"',
            "            do:",
            "              - break_control:",
            "                  call: codexbridge-loop-control",
            "                  with: {operation: break}",
            "              - continue_control:",
            "                  call: codexbridge-loop-control",
            "                  with: {operation: continue}",
            "  - after: {set: {value: 2}}",
            "",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None

    empty_for = "/do/0/empty_for"
    single_while = "/do/1/single_while"
    only = f"{single_while}/do/0/only"
    outer_for = "/do/2/outer_for"
    inner_repeat = f"{outer_for}/do/0/inner_repeat"
    break_control = f"{inner_repeat}/do/0/break_control"
    continue_control = f"{inner_repeat}/do/1/continue_control"
    after = "/do/3/after"
    pointers = (empty_for, single_while, outer_for, inner_repeat)
    for pointer in pointers:
        widget._toggle_loop(pointer)
    assert f"@loop:{empty_for}:start" in widget._display_items
    assert f"@loop:{empty_for}:end" in widget._display_items
    for display_id, item in widget._display_items.items():
        if display_id.startswith(("@scope:", "@loop:")):
            continue
        assert item.pos().x() % 20 == 0
        assert item.pos().y() % 20 == 0
        assert item.boundingRect().width() % 20 == 0
        assert item.boundingRect().height() % 20 == 0

    path_items = {
        (
            str(item.data(0)),
            str(item.data(1)),
            str(item.data(2)),
            str(item.data(3)),
        ): item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and item.data(0) != "edge_arrowhead"
    }
    expanded_child_entries = {
        f"@scope:{model.node(pointer).child_scope}:entry" for pointer in pointers
    }
    expected_edge_keys = [
        (edge.kind, edge.source, edge.target, edge.label or "")
        for edge in model.edges
        if not (edge.kind == "scope_entry" and edge.source in expanded_child_entries)
    ]
    assert Counter(path_items.keys()) == Counter(expected_edge_keys)

    def assert_path(edge_key: tuple[str, str, str, str], source_id: str, target_id: str) -> None:
        source_item = widget._display_items.get(source_id) or widget.node_items[source_id]
        target_item = widget._display_items.get(target_id) or widget.node_items[target_id]
        edge_item = path_items[edge_key]
        kind = edge_key[0]
        if kind == "loop_repeat":
            start = shape_port_point(source_item.shape(), source_item.sceneBoundingRect(), "left")
            end = shape_port_point(target_item.shape(), target_item.sceneBoundingRect(), "left")
        elif kind == "loop_exit" and source_id.endswith(":start"):
            start = shape_port_point(source_item.shape(), source_item.sceneBoundingRect(), "right")
            end = shape_port_point(target_item.shape(), target_item.sceneBoundingRect(), "top")
        else:
            start = shape_port_point(source_item.shape(), source_item.sceneBoundingRect(), "bottom")
            end = shape_port_point(target_item.shape(), target_item.sceneBoundingRect(), "top")
        actual_start = edge_item.data(4)
        actual_end = edge_item.data(5)
        assert isinstance(actual_start, QPointF) and abs(actual_start.x() - start.x()) < 0.01
        assert abs(actual_start.y() - start.y()) < 0.01
        assert isinstance(actual_end, QPointF) and abs(actual_end.x() - end.x()) < 0.01
        assert abs(actual_end.y() - end.y()) < 0.01
        route_points = edge_item.data(6)
        assert all(
            abs(first[0] - second[0]) < 0.01 or abs(first[1] - second[1]) < 0.01
            for first, second in zip(route_points, route_points[1:], strict=False)
        )

    def loop_start(pointer: str) -> str:
        return f"@loop:{pointer}:start"

    def loop_end(pointer: str) -> str:
        return f"@loop:{pointer}:end"

    routes = (
        (
            ("loop_body", empty_for, f"@scope:{empty_for}/do:entry", ""),
            loop_start(empty_for),
            loop_end(empty_for),
        ),
        (
            ("loop_exit", empty_for, single_while, "zero iterations"),
            loop_start(empty_for),
            single_while,
        ),
        (
            ("loop_exit", f"@scope:{empty_for}/do:exit", single_while, "continue"),
            loop_end(empty_for),
            single_while,
        ),
        (
            ("loop_body", single_while, f"@scope:{single_while}/do:entry", ""),
            loop_start(single_while),
            only,
        ),
        (("scope_exit", only, f"@scope:{single_while}/do:exit", ""), only, loop_end(single_while)),
        (
            ("loop_repeat", only, only, "next iteration"),
            loop_end(single_while),
            loop_start(single_while),
        ),
        (
            ("loop_repeat", f"@scope:{single_while}/do:exit", only, "repeat"),
            loop_end(single_while),
            loop_start(single_while),
        ),
        (
            ("loop_exit", f"@scope:{single_while}/do:exit", outer_for, "continue"),
            loop_end(single_while),
            outer_for,
        ),
        (
            ("loop_exit", single_while, outer_for, "zero iterations"),
            loop_start(single_while),
            outer_for,
        ),
        (
            ("loop_body", outer_for, f"@scope:{outer_for}/do:entry", ""),
            loop_start(outer_for),
            inner_repeat,
        ),
        (
            ("loop_repeat", inner_repeat, inner_repeat, "next iteration"),
            loop_end(outer_for),
            loop_start(outer_for),
        ),
        (
            ("loop_repeat", f"@scope:{outer_for}/do:exit", inner_repeat, "repeat"),
            loop_end(outer_for),
            loop_start(outer_for),
        ),
        (
            ("loop_exit", f"@scope:{outer_for}/do:exit", after, "continue"),
            loop_end(outer_for),
            after,
        ),
        (
            ("loop_body", inner_repeat, f"@scope:{inner_repeat}/do:entry", ""),
            loop_start(inner_repeat),
            break_control,
        ),
        (("sequence", break_control, continue_control, ""), break_control, continue_control),
        (
            ("scope_exit", continue_control, f"@scope:{inner_repeat}/do:exit", ""),
            continue_control,
            loop_end(inner_repeat),
        ),
        (
            ("loop_repeat", continue_control, break_control, "next iteration"),
            loop_end(inner_repeat),
            break_control,
        ),
        (
            (
                "loop_repeat",
                f"@scope:{inner_repeat}/do:exit",
                break_control,
                "until condition is false",
            ),
            loop_end(inner_repeat),
            break_control,
        ),
        (
            (
                "loop_exit",
                f"@scope:{inner_repeat}/do:exit",
                f"@scope:{outer_for}/do:exit",
                "until condition or limit",
            ),
            loop_end(inner_repeat),
            loop_end(outer_for),
        ),
    )
    for edge_key, source_id, target_id in routes:
        assert_path(edge_key, source_id, target_id)

    assert model.node(break_control).control_kind == "break"
    assert model.node(continue_control).control_kind == "continue"
    dialog.force_close()


def test_collapsed_loop_exit_and_repeat_edges_keep_real_paths_in_both_graphs() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: collapsed, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - empty-for:",
            '      for: {in: "${ .items }", each: item}',
            "      do: []",
            "  - for-loop:",
            '      for: {in: "${ .items }", each: item}',
            "      do:",
            "        - for-child: {set: {value: 1}}",
            "  - while-loop:",
            "      metadata:",
            "        codexbridge-loop: {version: 1, mode: while, condition: '${ true }'}",
            "      do:",
            "        - while-child: {set: {value: 2}}",
            "  - repeat-loop:",
            "      metadata:",
            "        codexbridge-loop: {version: 1, mode: repeat-until, condition: '${ true }'}",
            "      do:",
            "        - repeat-child: {set: {value: 3}}",
            "  - result: {set: {done: true}}",
            "",
        )
    )
    model = parse_workflow_definition_graph(source)
    assert model.error is None
    dialog = _load_editable_graph(source)
    definition = dialog.graph_widget
    execution = WorkflowExecutionGraphWidget()
    assert execution.set_snapshot("workflow-one", _run_snapshot_from_model(model))
    node_by_name = {node.name: node for node in model.nodes}

    for loop_name, mode in (
        ("empty-for", "for"),
        ("for-loop", "for"),
        ("while-loop", "while"),
        ("repeat-loop", "repeat-until"),
    ):
        loop = node_by_name[loop_name]
        assert loop.loop_mode == mode
        child_scope = loop.child_scope
        assert child_scope is not None
        child_nodes = next(
            scope.node_pointers for scope in model.scopes if scope.pointer == child_scope
        )
        loop_edges = [
            (index, edge)
            for index, edge in enumerate(model.edges)
            if edge.source == loop.pointer
            or edge.source == f"@scope:{child_scope}:exit"
            or edge.target in {f"@scope:{child_scope}:entry", f"@scope:{child_scope}:exit"}
            or edge.source in child_nodes
            or edge.target in child_nodes
        ]

        for widget in (definition, execution):
            end_item = (
                definition._display_items[f"@loop:{loop.pointer}:end"]
                if widget is definition
                else execution._loop_end_items[loop.pointer]
            )
            start_item = widget.node_items[loop.pointer]
            rendered_by_index = {
                item.data(7): item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsPathItem) and isinstance(item.data(7), int)
            }
            rendered_edge_items = [
                item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsPathItem) and isinstance(item.data(7), int)
            ]
            assert len(rendered_by_index) == len(rendered_edge_items)
            body_index, body_edge = next(
                (index, edge) for index, edge in loop_edges if edge.kind == "loop_body"
            )
            body = rendered_by_index[body_index]
            assert (body.data(1), body.data(2)) == (body_edge.source, body_edge.target)
            assert body.data(4) == shape_port_point(
                start_item.shape(), start_item.sceneBoundingRect(), "bottom"
            )
            assert body.data(5) == shape_port_point(
                end_item.shape(), end_item.sceneBoundingRect(), "top"
            )

            continuation_edge = next(
                (
                    (index, edge)
                    for index, edge in loop_edges
                    if edge.kind == "loop_exit" and edge.source == f"@scope:{child_scope}:exit"
                ),
                None,
            )
            assert continuation_edge is not None
            continuation_index, continuation_model_edge = continuation_edge
            continuation = rendered_by_index[continuation_index]
            assert (continuation.data(1), continuation.data(2)) == (
                continuation_model_edge.source,
                continuation_model_edge.target,
            )
            source_shape = end_item.shape()
            target_item = widget.node_items[continuation_model_edge.target]
            source_local = end_item.mapFromScene(continuation.data(4))
            target_local = target_item.mapFromScene(continuation.data(5))
            assert source_shape.contains(source_local)
            assert target_item.shape().contains(target_local)

            repeat_edges = [
                (index, edge) for index, edge in loop_edges if edge.kind == "loop_repeat"
            ]
            if child_nodes:
                assert len(repeat_edges) == 2
                repeat_index, repeat_model_edge = next(
                    (index, edge)
                    for index, edge in repeat_edges
                    if edge.source == f"@scope:{child_scope}:exit"
                )
                repeat = rendered_by_index[repeat_index]
                assert (repeat.data(1), repeat.data(2)) == (
                    repeat_model_edge.source,
                    repeat_model_edge.target,
                )
                assert repeat.data(4) == shape_port_point(
                    end_item.shape(), end_item.sceneBoundingRect(), "left"
                )
                assert repeat.data(5) == shape_port_point(
                    start_item.shape(), start_item.sceneBoundingRect(), "left"
                )
                hidden_body_repeat = next(
                    index for index, edge in repeat_edges if edge.source in child_nodes
                )
                assert hidden_body_repeat not in rendered_by_index
            else:
                assert repeat_edges == []

    dialog.force_close()


def test_definition_layout_display_resolver_matches_rendered_loop_and_child_edges() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: resolver, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - loop:",
            '      for: {in: "${ .items }", each: item}',
            "      do:",
            "        - child: {set: {value: 1}}",
            "  - after: {set: {done: true}}",
            "",
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = parse_workflow_definition_graph(source)
    assert model.error is None
    projected_graph: dict[str, object] = {
        "nodes": [
            {
                "node_id": node.pointer,
                "task_name": node.name,
                "operation": node.operation,
                "parent_scope": node.scope_pointer,
                "attributes": {},
            }
            for node in model.nodes
        ],
        "scopes": [
            {
                "scope_pointer": scope.pointer,
                "parent_scope": scope.parent_pointer,
                "owner_node": scope.owner_node,
                "child_task_ids": list(scope.node_pointers),
                "entry_node": f"@scope:{scope.pointer}:entry",
                "exit_node": f"@scope:{scope.pointer}:exit",
            }
            for scope in model.scopes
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
    expected_by_scope = definition_layout_edge_display_endpoints_by_scope(projected_graph)

    def rendered_edges() -> dict[str, set[tuple[str, str]]]:
        result: dict[str, set[tuple[str, str]]] = {}
        for item in widget.graph_scene.items():
            if not isinstance(item, QGraphicsPathItem) or not isinstance(item.data(7), int):
                continue
            selection = item.data(8)
            endpoints = item.data(9)
            assert isinstance(endpoints, tuple) and len(endpoints) == 2
            result.setdefault(selection.canonical_key, set()).add(endpoints)
        return result

    parent_scope = "/do"
    collapsed = rendered_edges()
    loop = next(node for node in model.nodes if node.loop_mode is not None)
    widget._expanded_loop_pointers.add(loop.pointer)
    widget._rebuild(preserve_view=True)
    expanded = rendered_edges()
    parent_rendered: dict[str, set[tuple[str, str]]] = {}
    for state in (collapsed, expanded):
        for edge_key, pairs in state.items():
            parent_rendered.setdefault(edge_key, set()).update(pairs)
    assert parent_rendered == {
        edge_key: set(endpoints) for edge_key, endpoints in expected_by_scope[parent_scope].items()
    }

    assert loop.child_scope is not None
    widget.current_scope_pointer = loop.child_scope
    widget._rebuild(preserve_view=True)
    assert rendered_edges() == {
        edge_key: set(endpoints)
        for edge_key, endpoints in expected_by_scope[loop.child_scope].items()
    }
    dialog.force_close()


def test_definition_graph_renders_in_english_and_japanese_light_and_dark_themes(tmp_path) -> None:
    app = _app()
    prior_language = language()
    prior_palette = app.palette()
    settings = QSettings(str(tmp_path / "language.ini"), QSettings.Format.IniFormat)
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - sample: {set: {value: 1}}\n"
    )
    try:
        for selected_language, expected_label in (
            ("en", "Automatic shape"),
            ("ja-JP", "既定形状"),
        ):
            settings.setValue("language", selected_language)
            initialize_language(settings, system_locale="en_US")
            dialog = _load_editable_graph(source)
            widget = dialog.graph_widget
            assert widget.shape_preset_combo is not None
            assert widget.shape_preset_combo.findText(expected_label) >= 0
            for window_color, text_color in (("#202124", "#ffffff"), ("#ffffff", "#101010")):
                palette = QPalette(prior_palette)
                palette.setColor(QPalette.ColorRole.Window, QColor(window_color))
                palette.setColor(QPalette.ColorRole.Text, QColor(text_color))
                app.setPalette(palette)
                image = QImage(420, 180, QImage.Format.Format_ARGB32)
                image.fill(QColor("#ffffff"))
                painter = QPainter(image)
                widget.graph_scene.render(painter, QRectF(0.0, 0.0, 420.0, 180.0))
                painter.end()
                colored_pixels = sum(
                    1
                    for y in range(image.height())
                    for x in range(image.width())
                    if image.pixelColor(x, y) != QColor("#ffffff")
                )
                assert colored_pixels > 100
            dialog.force_close()
    finally:
        settings.setValue("language", prior_language)
        initialize_language(settings, system_locale="en_US")
        app.setPalette(prior_palette)


def test_japanese_alias_fixture_renders_in_definition_and_execution_graphs(tmp_path) -> None:
    app = _app()
    prior_language = language()
    prior_palette = app.palette()
    settings = QSettings(str(tmp_path / "language-alias.ini"), QSettings.Format.IniFormat)
    fixture = Path(__file__).parent / "fixtures" / "workflow-display-names.yaml"
    source = fixture.read_text(encoding="utf-8-sig")
    model = parse_workflow_definition_graph(source)
    assert model.error is None
    dialog = _load_editable_graph(source)
    definition_widget = dialog.graph_widget
    execution_widget = WorkflowExecutionGraphWidget()
    assert execution_widget.set_snapshot("workflow-one", _run_snapshot_from_model(model))
    switch_pointer = "/do/1/choose"
    assert "入力に応じて分岐する" in definition_widget.node_items[switch_pointer].toolTip()
    assert "入力に応じて分岐する" in execution_widget.node_items[switch_pointer].toolTip()

    try:
        for selected_language in ("en", "ja-JP"):
            settings.setValue("language", selected_language)
            initialize_language(settings, system_locale="en_US")
            for window_color, text_color in (("#202124", "#ffffff"), ("#ffffff", "#101010")):
                palette = QPalette(prior_palette)
                palette.setColor(QPalette.ColorRole.Window, QColor(window_color))
                palette.setColor(QPalette.ColorRole.Text, QColor(text_color))
                app.setPalette(palette)
                for widget in (definition_widget, execution_widget):
                    image = QImage(720, 480, QImage.Format.Format_ARGB32)
                    image.fill(QColor("#ffffff"))
                    painter = QPainter(image)
                    widget.graph_scene.render(
                        painter,
                        QRectF(0.0, 0.0, 720.0, 480.0),
                        widget.graph_scene.itemsBoundingRect(),
                    )
                    painter.end()
                    colored_pixels = sum(
                        1
                        for y in range(image.height())
                        for x in range(image.width())
                        if image.pixelColor(x, y) != QColor("#ffffff")
                    )
                    assert colored_pixels > 100
    finally:
        dialog.force_close()
        settings.setValue("language", prior_language)
        initialize_language(settings, system_locale="en_US")
        app.setPalette(prior_palette)


def test_d5_repair_and_d7_process_issues_recipes_expand_from_their_real_source() -> None:
    _app()
    root = Path(__file__).resolve().parents[1]
    fixtures = (
        (
            root / "docs/workflow-design/phases/d5-i5-repair-loop-recipe/definition.yaml",
            "repeat-until",
        ),
        (
            root / "docs/workflow-design/phases/d7-i1-multi-issue-pure-recipe/root.yaml",
            "process-issues",
        ),
    )
    for source_path, loop_name in fixtures:
        source = source_path.read_text(encoding="utf-8")
        dialog = _load_editable_graph(source)
        widget = dialog.graph_widget
        assert widget.model is not None
        loop = next(
            node
            for node in widget.model.nodes
            if node.name == loop_name or node.loop_mode == loop_name
        )
        assert loop.child_scope is not None
        ancestors = sorted(
            (
                node
                for node in widget.model.nodes
                if node.child_scope is not None
                and (
                    loop.scope_pointer == node.child_scope
                    or loop.scope_pointer.startswith(node.child_scope + "/")
                )
            ),
            key=lambda node: len(node.pointer),
        )
        for ancestor in ancestors:
            widget._toggle_loop(ancestor.pointer)
        assert widget.node_items[loop.pointer]._shape == "loop_start"
        widget._toggle_loop(loop.pointer)
        assert f"@loop:{loop.pointer}:start" in widget._display_items
        assert f"@loop:{loop.pointer}:end" in widget._display_items
        assert all(not key.startswith("@loop:") for key in widget.node_items)
        assert dialog.yaml_editor.toPlainText() == source
        dialog.force_close()


def _switch_source(
    case_rows: tuple[tuple[str, str, bool], ...], *, leading_targets: tuple[str, ...] = ()
) -> str:
    lines = [
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
        "evaluate: {language: jq, mode: strict}",
        "do:",
    ]
    lines.extend(f"  - {target}: {{set: {{value: 0}}}}" for target in leading_targets)
    lines.extend(("  - choose:", "      switch:"))
    if not case_rows:
        lines.append("        []")
    for name, target, is_default in case_rows:
        if is_default:
            lines.append(f"        - {name}: {{then: {target}}}")
        else:
            lines.append(f'        - {name}: {{when: "${{ .route }}", then: {target}}}')
    target_names = dict.fromkeys(target for _name, target, _default in case_rows)
    for target_name in target_names:
        if target_name in leading_targets:
            continue
        lines.append(f"  - {target_name}: {{set: {{value: 1}}, then: finish}}")
    if any(target_name not in leading_targets for target_name in target_names):
        lines.append("  - finish: {set: {complete: true}}")
    return "\n".join((*lines, ""))


def _run_snapshot_from_model(model: WorkflowDefinitionGraph) -> dict[str, object]:
    nodes: list[dict[str, object]] = []
    for node in model.nodes:
        record: dict[str, object] = {
            "node_id": node.pointer,
            "operation": node.operation,
            "task_name": node.name,
            "parent_scope": node.scope_pointer,
            "order": node.order,
            "state": "unknown",
            "completion_observed": False,
            "executions": [],
        }
        if node.display_name is not None:
            record["definition_display_name"] = node.display_name
        if node.loop_mode is not None:
            record["loop_mode"] = node.loop_mode
        if node.child_scope is not None:
            record["child_scope"] = node.child_scope
        nodes.append(record)
    edges: list[dict[str, str]] = []
    for edge in model.edges:
        record = {"source": edge.source, "target": edge.target, "kind": edge.kind}
        if edge.label is not None:
            record["label"] = edge.label
        edges.append(record)
    return {
        "schema_version": 1,
        "workflow_id": "workflow-one",
        "run_id": "switch-run",
        "workflow_status": "running",
        "coverage": "complete",
        "coverage_reason": None,
        "latest_event_id": 1,
        "snapshot_version": "sha256:" + "9" * 64,
        "truncated": False,
        "counts": {"nodes": len(nodes), "edges": len(edges), "executions": 0},
        "nodes": nodes,
        "edges": edges,
    }


def _route_intersects_rect(points: tuple[tuple[float, float], ...], rect: QRectF) -> bool:
    obstacle = rect.adjusted(-2.0, -2.0, 2.0, 2.0)
    for first, second in zip(points, points[1:], strict=False):
        if abs(first[1] - second[1]) < 0.01:
            if (
                obstacle.top() <= first[1] <= obstacle.bottom()
                and max(first[0], second[0]) >= obstacle.left()
                and min(first[0], second[0]) <= obstacle.right()
            ):
                return True
        elif abs(first[0] - second[0]) < 0.01:
            if (
                obstacle.left() <= first[0] <= obstacle.right()
                and max(first[1], second[1]) >= obstacle.top()
                and min(first[1], second[1]) <= obstacle.bottom()
            ):
                return True
    return False


def test_switch_route_shape_depends_on_visible_edge_count_in_both_graphs() -> None:
    _app()
    variants = (
        ("zero cases", (), 0, ()),
        ("one case", (("default", "after", True),), 1, ()),
        ("one upstream target", (("default", "before", True),), 1, ("before",)),
        (
            "two targets",
            (("case-a", "target-a", False), ("default", "target-b", True)),
            2,
            (),
        ),
        (
            "two cases to one target",
            (("case-a", "shared", False), ("default", "shared", True)),
            2,
            (),
        ),
        (
            "two branches with an upstream target",
            (("case-a", "before", False), ("default", "after", True)),
            2,
            ("before",),
        ),
        (
            "three targets",
            (
                ("case-a", "target-a", False),
                ("case-b", "target-b", False),
                ("default", "target-c", True),
            ),
            3,
            (),
        ),
        (
            "four targets",
            (
                ("case-a", "target-a", False),
                ("case-b", "target-b", False),
                ("case-c", "target-c", False),
                ("default", "target-d", True),
            ),
            4,
            (),
        ),
        (
            "four cases to one target",
            (
                ("case-a", "shared", False),
                ("case-b", "shared", False),
                ("case-c", "shared", False),
                ("default", "shared", True),
            ),
            4,
            (),
        ),
        (
            "repeated labels at separate targets",
            (
                ("same", "target-a", False),
                ("same", "target-b", False),
                ("same", "target-c", False),
                ("default", "target-d", True),
            ),
            4,
            (),
        ),
        (
            "six targets",
            (
                ("case-a", "target-a", False),
                ("case-b", "target-b", False),
                ("case-c", "target-c", False),
                ("case-d", "target-d", False),
                ("case-e", "target-e", False),
                ("default", "target-f", True),
            ),
            6,
            (),
        ),
        (
            "six cases to one target",
            (
                ("case-a", "shared", False),
                ("case-b", "shared", False),
                ("case-c", "shared", False),
                ("case-d", "shared", False),
                ("case-e", "shared", False),
                ("default", "shared", True),
            ),
            6,
            (),
        ),
    )
    for _title, case_rows, case_count, leading_targets in variants:
        source = _switch_source(case_rows, leading_targets=leading_targets)
        model = parse_workflow_definition_graph(source)
        assert model.error is None
        switch = next(node for node in model.nodes if node.operation == "switch")
        model_edges = [
            edge
            for edge in model.edges
            if edge.source == switch.pointer and edge.kind in {"branch", "fallthrough"}
        ]
        assert sum(edge.kind == "branch" for edge in model_edges) == case_count
        assert len(model_edges) == (1 if case_count == 0 else case_count)

        dialog = _load_editable_graph(source)
        definition = dialog.graph_widget
        execution = WorkflowExecutionGraphWidget()
        assert execution.set_snapshot("workflow-one", _run_snapshot_from_model(model))
        run_switch = execution.node_items[switch.pointer]

        definition_entry = next(
            item
            for item in definition.graph_scene.items()
            if isinstance(item, QGraphicsEllipseItem) and item.data(0) == "@scope:/do:entry"
        )
        definition_exit = next(
            item
            for item in definition.graph_scene.items()
            if isinstance(item, QGraphicsEllipseItem) and item.data(0) == "@scope:/do:exit"
        )
        first_definition = definition.node_items[model.nodes[0].pointer]
        last_definition = definition.node_items[model.nodes[-1].pointer]
        assert (
            definition_entry.sceneBoundingRect().bottom()
            < first_definition.sceneBoundingRect().top()
        )
        assert (
            definition_exit.sceneBoundingRect().top() > last_definition.sceneBoundingRect().bottom()
        )
        assert (
            abs(
                definition_entry.sceneBoundingRect().center().x()
                - first_definition.sceneBoundingRect().center().x()
            )
            < 0.01
        )
        definition_axis = first_definition.sceneBoundingRect().center().x()

        run_entry = execution.virtual_node_items["@scope:/do:entry"]
        run_exit = execution.virtual_node_items["@scope:/do:exit"]
        first_run = execution.node_items[model.nodes[0].pointer]
        last_run = execution.node_items[model.nodes[-1].pointer]
        assert run_entry.sceneBoundingRect().bottom() < first_run.sceneBoundingRect().top()
        assert run_exit.sceneBoundingRect().top() > last_run.sceneBoundingRect().bottom()
        run_axis = first_run.sceneBoundingRect().center().x()
        for real_items in (
            tuple(
                item
                for display_id, item in definition._display_items.items()
                if not display_id.startswith(("@scope:", "@loop:"))
            ),
            tuple(execution.node_items.values()),
        ):
            assert real_items
            for item in real_items:
                assert item.pos().x() % 20 == 0
                assert item.pos().y() % 20 == 0
                assert item.boundingRect().width() % 20 == 0
                assert item.boundingRect().height() % 20 == 0

        definition_paths = [
            item
            for item in definition.graph_scene.items()
            if isinstance(item, QGraphicsPathItem)
            and item.data(1) == switch.pointer
            and item.data(0) in {"branch", "fallthrough"}
        ]
        run_paths = [
            item
            for item in execution.edge_items
            if item.data(1) == switch.pointer and item.data(0) in {"branch", "fallthrough"}
        ]
        assert len(definition_paths) == len(model_edges)
        assert len(run_paths) == len(model_edges)
        expected_edge_records = Counter(
            (edge.kind, edge.source, edge.target, edge.label or "") for edge in model_edges
        )
        for paths in (definition_paths, run_paths):
            assert (
                Counter((item.data(0), item.data(1), item.data(2), item.data(3)) for item in paths)
                == expected_edge_records
            )
            assert [
                (item.data(0), item.data(1), item.data(2), item.data(3))
                for item in sorted(paths, key=lambda item: item.data(7))
            ] == [(edge.kind, edge.source, edge.target, edge.label or "") for edge in model_edges]

        distinct_targets = tuple(dict.fromkeys(edge.target for edge in model_edges))
        expected_centers, parallel_groups = switch_parallel_branch_layout(
            [node.pointer for node in model.nodes if node.scope_pointer == switch.scope_pointer],
            [(edge.source, edge.target, edge.kind) for edge in model.edges],
            [switch.pointer],
            center_x=definition_axis,
        )
        has_parallel_join = any(set(group) == set(distinct_targets) for group in parallel_groups)
        if has_parallel_join:
            definition_targets = [definition.node_items[target] for target in distinct_targets]
            run_targets = [execution.node_items[target] for target in distinct_targets]
            for target_items in (definition_targets, run_targets):
                target_centers = [item.sceneBoundingRect().center() for item in target_items]
                assert len({round(point.x(), 2) for point in target_centers}) == len(
                    distinct_targets
                )
                assert len({round(point.y(), 2) for point in target_centers}) == 1
            for target in distinct_targets:
                assert (
                    abs(
                        definition.node_items[target].sceneBoundingRect().center().x()
                        - expected_centers[target]
                    )
                    < 0.01
                )
                assert (
                    abs(
                        execution.node_items[target].sceneBoundingRect().center().x()
                        - expected_centers[target]
                    )
                    < 0.01
                )
            primary_index = switch_primary_edge_index([edge.kind for edge in model_edges])
            assert primary_index is not None
            primary_target = model_edges[primary_index].target
            assert (
                abs(
                    definition.node_items[primary_target].sceneBoundingRect().center().x()
                    - definition_axis
                )
                < 0.01
            )
            assert (
                abs(
                    execution.node_items[primary_target].sceneBoundingRect().center().x() - run_axis
                )
                < 0.01
            )
            for widget, axis in ((definition, definition_axis), (execution, run_axis)):
                for node_id, item in widget.node_items.items():
                    if node_id not in distinct_targets:
                        assert abs(item.sceneBoundingRect().center().x() - axis) < 0.01
        else:
            assert all(
                abs(item.sceneBoundingRect().center().x() - definition_axis) < 0.01
                for item in definition.node_items.values()
            )
            assert all(
                abs(item.sceneBoundingRect().center().x() - run_axis) < 0.01
                for item in (*execution.node_items.values(), *execution.virtual_node_items.values())
            )

        for widget, paths, trunk_items in (
            (
                definition,
                definition_paths,
                [
                    item
                    for item in definition.graph_scene.items()
                    if isinstance(item, QGraphicsPathItem)
                    and item.data(0) == "switch_trunk"
                    and item.data(1) == switch.pointer
                ],
            ),
            (
                execution,
                run_paths,
                [
                    item
                    for item in execution.graph_scene.items()
                    if isinstance(item, QGraphicsPathItem)
                    and item.data(0) == "switch_trunk"
                    and item.data(1) == switch.pointer
                ],
            ),
        ):
            switch_item = (
                definition.node_items[switch.pointer] if widget is definition else run_switch
            )
            switch_bounds = switch_item.sceneBoundingRect()
            expected_bottom = shape_port_point(
                switch_item.shape(), switch_item.sceneBoundingRect(), "bottom"
            )
            node_items = definition.node_items if widget is definition else execution.node_items
            split_items = [
                item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsEllipseItem)
                and item.data(0) == "switch_split"
                and item.data(1) == switch.pointer
            ]
            split_point: QPointF | None = None
            if len(model_edges) >= 3:
                assert len(trunk_items) == 1
                stem = trunk_items[0]
                assert stem.brush().style() == Qt.BrushStyle.NoBrush
                actual_stem_start = stem.path().elementAt(0)
                actual_split = stem.path().elementAt(1)
                assert abs(actual_stem_start.x - expected_bottom.x()) < 0.01
                assert abs(actual_stem_start.y - expected_bottom.y()) < 0.01
                assert abs(actual_split.x - actual_stem_start.x) < 0.01
                assert 15.0 <= actual_split.y - actual_stem_start.y <= 30.0
                stem_route = (
                    (actual_stem_start.x, actual_stem_start.y),
                    (actual_split.x, actual_split.y),
                )
                assert all(
                    node_id == switch.pointer
                    or not _route_intersects_rect(stem_route, obstacle.sceneBoundingRect())
                    for node_id, obstacle in node_items.items()
                )
                assert len(split_items) == 1
                assert (
                    split_items[0].sceneBoundingRect().center()
                    - QPointF(actual_split.x, actual_split.y)
                ).manhattanLength() < 0.01
                assert abs(actual_split.x - switch_bounds.center().x()) < 0.01
                split_point = QPointF(actual_split.x, actual_split.y)
            else:
                assert trunk_items == []
                assert split_items == []
                if len(model_edges) == 2:
                    primary_index = switch_primary_edge_index([edge.kind for edge in model_edges])
                    assert primary_index is not None
                    model_edge_indexes = [
                        index
                        for index, edge in enumerate(model.edges)
                        if edge.source == switch.pointer and edge.kind in {"branch", "fallthrough"}
                    ]
                    path_by_edge_index = {item.data(7): item for item in paths}
                    primary_path = path_by_edge_index[model_edge_indexes[primary_index]]
                    side_path = path_by_edge_index[model_edge_indexes[1 - primary_index]]
                    primary_start = primary_path.data(4)
                    side_start = side_path.data(4)
                    assert (primary_start - expected_bottom).manhattanLength() < 0.01
                    expected_sides = (
                        shape_port_point(switch_item.shape(), switch_bounds, "left"),
                        shape_port_point(switch_item.shape(), switch_bounds, "right"),
                    )
                    assert any(
                        (side_start - expected_side).manhattanLength() < 0.01
                        for expected_side in expected_sides
                    )
                elif len(model_edges) == 1:
                    route_start = paths[0].data(4)
                    assert (route_start - expected_bottom).manhattanLength() < 0.01
                else:
                    assert paths == []

            for edge_item in paths:
                assert edge_item.brush().style() == Qt.BrushStyle.NoBrush
                route = edge_item.data(6)
                if split_point is not None:
                    assert abs(route[0][0] - split_point.x()) < 0.01
                    assert abs(route[0][1] - split_point.y()) < 0.01
                else:
                    valid_source_points = (
                        expected_bottom,
                        shape_port_point(switch_item.shape(), switch_bounds, "left"),
                        shape_port_point(switch_item.shape(), switch_bounds, "right"),
                    )
                    assert any(
                        abs(route[0][0] - point.x()) < 0.01 and abs(route[0][1] - point.y()) < 0.01
                        for point in valid_source_points
                    )
                assert all(
                    abs(first[0] - second[0]) < 0.01 or abs(first[1] - second[1]) < 0.01
                    for first, second in zip(route, route[1:], strict=False)
                )
                target_id = edge_item.data(2)
                node_items = definition.node_items if widget is definition else execution.node_items
                for node_id, obstacle in node_items.items():
                    if node_id in {switch.pointer, target_id}:
                        continue
                    assert not _route_intersects_rect(route, obstacle.sceneBoundingRect())
                if isinstance(target_id, str) and not target_id.startswith("@scope:"):
                    target_item = widget.node_items[target_id]
                    target_point = edge_item.data(5)
                    stroker = QPainterPathStroker()
                    stroker.setWidth(1.0)
                    outline = stroker.createStroke(target_item.shape())
                    local_target = target_item.mapFromScene(target_point)
                    assert outline.contains(local_target)

            arrow_items = [
                item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsPathItem)
                and item.data(0) == "edge_arrowhead"
                and item.data(1) in {"branch", "fallthrough"}
                and item.data(2) == switch.pointer
            ]
            assert len(arrow_items) == len(model_edges)
            assert all(item.brush().style() != Qt.BrushStyle.NoBrush for item in arrow_items)

            expected_labels = [tr(edge.label) for edge in model_edges if edge.label]
            if expected_labels:
                if widget is definition:
                    label_items = [
                        item
                        for item in definition._scene_text_items
                        if item.toPlainText() in set(expected_labels)
                    ]
                else:
                    label_items = [
                        item
                        for item in execution.graph_scene.items()
                        if isinstance(item, QGraphicsSimpleTextItem)
                        and item.text() in set(expected_labels)
                    ]
                assert Counter(
                    item.toPlainText() if widget is definition else item.text()
                    for item in label_items
                ) == Counter(expected_labels)
                node_items = list(
                    definition._display_items.values()
                    if widget is definition
                    else execution.node_items.values()
                )
                assert all(
                    not label.sceneBoundingRect().intersects(node.sceneBoundingRect())
                    for label in label_items
                    for node in node_items
                )
                assert all(
                    not first.sceneBoundingRect().intersects(second.sceneBoundingRect())
                    for index, first in enumerate(label_items)
                    for second in label_items[index + 1 :]
                )

        if case_count in {4, 6} and case_rows[0][1] == "shared":
            endpoints = {(item.data(5).x(), item.data(5).y()) for item in definition_paths}
            assert len(endpoints) == case_count
            run_endpoints = {(item.data(5).x(), item.data(5).y()) for item in run_paths}
            assert len(run_endpoints) == case_count
        dialog.force_close()


def test_switch_source_overrides_split_from_shared_trunk_and_all_independent_edges_drop_it() -> (
    None
):
    _app()
    source = _switch_source(
        (
            ("case-a", "target-a", False),
            ("case-b", "target-b", False),
            ("default", "target-c", True),
        )
    )
    dialog = _load_editable_graph(source)
    widget = dialog.graph_widget
    model = widget.model
    definition_id = dialog.current_definition_id
    assert model is not None and model.error is None and definition_id is not None
    switch = next(node for node in model.nodes if node.operation == "switch")
    raw_edges = tuple(
        (edge.source, edge.target, edge.kind, edge.label or "") for edge in model.edges
    )
    all_identities = workflow_edge_selection_identities(raw_edges)
    branch_pairs = [
        (edge, identity)
        for edge, identity in zip(model.edges, all_identities, strict=True)
        if edge.source == switch.pointer and edge.kind in {"branch", "fallthrough"}
    ]
    assert len(branch_pairs) == 3
    first_edge, first_identity = branch_pairs[0]
    second_edge, second_identity = branch_pairs[1]
    source_port_id = "66666666-6666-4666-8666-666666666666"
    target_port_id = "77777777-7777-4777-8777-777777777777"
    second_target = next(node for node in model.nodes if node.pointer == second_edge.target)
    baseline = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {
            "/do": {
                switch.pointer: {source_port_id: {"u": 0.25, "v": 0.75}},
                second_target.pointer: {target_port_id: {"u": 0.8, "v": 0.35}},
            }
        },
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                first_identity.canonical_key: {"source": f"custom:{source_port_id}"},
                second_identity.canonical_key: {"target": f"custom:{target_port_id}"},
            }
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 1, baseline) == "applied"

    def route(identity: object) -> QGraphicsPathItem:
        return next(
            item
            for item in widget._edge_items
            if isinstance(item, QGraphicsPathItem) and item.data(8) == identity
        )

    switch_item = widget.node_items[switch.pointer]
    source_anchor = workflow_custom_port_anchor(
        switch_item.shape(), switch_item.sceneBoundingRect(), 0.25, 0.75
    )
    target_item = widget.node_items[second_target.pointer]
    target_anchor = workflow_custom_port_anchor(
        target_item.shape(), target_item.sceneBoundingRect(), 0.8, 0.35
    )
    assert source_anchor is not None and target_anchor is not None
    assert route(first_identity).data(4) == source_anchor.point
    assert route(second_identity).data(5) == target_anchor.point
    assert len(widget._switch_trunk_items) == 1
    trunk = widget._switch_trunk_items[switch.pointer]
    trunk_points = trunk.data(6)
    assert isinstance(trunk_points, tuple)
    split_point = QPointF(*trunk_points[-1])
    assert route(second_identity).data(4) == split_point
    assert route(branch_pairs[2][1]).data(4) == split_point

    all_independent = {
        **baseline,
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                identity.canonical_key: {"source": f"custom:{source_port_id}"}
                for _edge, identity in branch_pairs
            }
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 2, all_independent) == "applied"
    assert widget._switch_trunk_items == {}
    assert widget._switch_split_items == {}
    for _edge, identity in branch_pairs:
        assert route(identity).data(4) == source_anchor.point
    dialog.force_close()


def test_nested_switches_keep_local_junctions_and_route_only_model_edges() -> None:
    _app()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: nested, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - outer_loop:",
            '      for: {in: "${ .outer_items }", each: outer_item}',
            "      do:",
            "        - outer_switch:",
            "            switch:",
            '              - outer-a: {when: "${ .route }", then: inner_loop}',
            '              - outer-b: {when: "${ .route }", then: inner_loop}',
            "              - default: {then: outer_after}",
            "        - inner_loop:",
            '            for: {in: "${ .inner_items }", each: inner_item}',
            "            do:",
            "              - inner_switch:",
            "                  switch:",
            '                    - inner-a: {when: "${ .route }", then: inner_target_a}',
            '                    - inner-b: {when: "${ .route }", then: inner_target_b}',
            "                    - default: {then: inner_target_b}",
            "              - inner_target_a: {set: {value: 1}}",
            "              - inner_target_b: {set: {value: 2}}",
            "        - outer_after: {set: {value: 3}}",
            "",
        )
    )
    model = parse_workflow_definition_graph(source)
    assert model.error is None
    outer_loop = next(node for node in model.nodes if node.name == "outer_loop")
    inner_loop = next(node for node in model.nodes if node.name == "inner_loop")
    switches = [node for node in model.nodes if node.operation == "switch"]
    assert len(switches) == 2

    dialog = _load_editable_graph(source)
    definition = dialog.graph_widget
    execution = WorkflowExecutionGraphWidget()
    assert execution.set_snapshot("workflow-one", _run_snapshot_from_model(model))
    for widget in (definition, execution):
        widget.graph_view.zoom_by(1.12)
        zoom_before_expand = widget.graph_view.transform().m11()
        widget._toggle_loop(outer_loop.pointer)
        widget._toggle_loop(inner_loop.pointer)
        assert abs(widget.graph_view.transform().m11() - zoom_before_expand) < 0.001
        if widget is definition:
            items = list(definition._display_items.values())
        else:
            items = [
                *execution.node_items.values(),
                *execution._loop_end_items.values(),
                *execution.virtual_node_items.values(),
            ]
        loop_axis = widget.node_items[outer_loop.pointer].sceneBoundingRect().center().x()
        assert all(abs(item.sceneBoundingRect().center().x() - loop_axis) < 0.01 for item in items)
        for switch in switches:
            model_edges = [
                edge
                for edge in model.edges
                if edge.source == switch.pointer and edge.kind in {"branch", "fallthrough"}
            ]
            paths = [
                item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsPathItem)
                and item.data(0) in {"branch", "fallthrough"}
                and item.data(1) == switch.pointer
            ]
            assert len(paths) == len(model_edges)
            switch_item = widget.node_items[switch.pointer]
            trunk = next(
                item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsPathItem)
                and item.data(0) == "switch_trunk"
                and item.data(1) == switch.pointer
            )
            start = trunk.path().elementAt(0)
            split = trunk.path().elementAt(1)
            expected_start = shape_port_point(
                switch_item.shape(), switch_item.sceneBoundingRect(), "bottom"
            )
            assert abs(start.x - expected_start.x()) < 0.01
            assert abs(start.y - expected_start.y()) < 0.01
            assert abs(split.x - switch_item.sceneBoundingRect().center().x()) < 0.01
            assert 15.0 <= split.y - start.y <= 30.0
            stem_route = ((start.x, start.y), (split.x, split.y))
            assert all(
                node_id == switch.pointer
                or not _route_intersects_rect(stem_route, obstacle.sceneBoundingRect())
                for node_id, obstacle in widget.node_items.items()
            )
            for path in paths:
                route = path.data(6)
                assert abs(route[0][0] - split.x) < 0.01
                assert abs(route[0][1] - split.y) < 0.01
                target_id = path.data(2)
                for node_id, obstacle in widget.node_items.items():
                    if node_id not in {switch.pointer, target_id}:
                        assert not _route_intersects_rect(route, obstacle.sceneBoundingRect())
    dialog.force_close()


def _definition_edge_viewport_point(
    widget: WorkflowDefinitionGraphWidget,
    item: QGraphicsPathItem,
) -> QPoint:
    points = item.data(6)
    assert isinstance(points, tuple) and len(points) >= 2
    segments = list(zip(points[:-1], points[1:], strict=True))
    start, end = max(
        segments,
        key=lambda pair: (pair[1][0] - pair[0][0]) ** 2 + (pair[1][1] - pair[0][1]) ** 2,
    )
    first = widget.graph_view.mapFromScene(QPointF(*start))
    second = widget.graph_view.mapFromScene(QPointF(*end))
    return QPoint(round((first.x() + second.x()) / 2), round((first.y() + second.y()) / 2))


def _click_definition_edge(
    widget: WorkflowDefinitionGraphWidget,
    item: QGraphicsPathItem,
) -> None:
    QTest.mouseClick(
        widget.graph_view.viewport(),
        Qt.MouseButton.LeftButton,
        pos=_definition_edge_viewport_point(widget, item),
    )
    QApplication.processEvents()


def test_definition_edge_path_references_survive_collection_and_rebuild() -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget()
    widget.resize(1000, 650)
    source = _switch_source(
        (("alpha", "shared", False), ("beta", "shared", False), ("gamma", "other", True))
    )
    assert widget.set_source(source)
    widget.show()
    QApplication.processEvents()

    paths = [
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(8) is not None
        and item.data(0) != "edge_arrowhead"
    ]
    assert len(paths) == len(widget._edge_items)
    trunk = next(item for item in paths if item.data(0) == "switch_trunk")
    branch = next(item for item in paths if item.data(0) == "branch" and item.data(3) == "beta")
    assert any(item is trunk for item in widget._edge_items)
    identity = branch.data(8)
    branch_ref = weakref.ref(branch)
    del branch, paths
    gc.collect()

    branch = branch_ref()
    assert branch is not None
    assert branch.scene() is widget.graph_scene
    assert any(item is branch for item in widget._edge_items)
    _click_definition_edge(widget, branch)
    assert widget._selected_edge == identity
    assert branch.scene() is widget.graph_scene
    assert branch.isVisible()

    changed_source = source.replace("beta", "delta")
    assert widget.set_source(changed_source)
    assert widget._selected_edge is None
    rebuilt_paths = [
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(8) is not None
        and item.data(0) != "edge_arrowhead"
    ]
    assert len(rebuilt_paths) == len(widget._edge_items)
    assert all(item.scene() is widget.graph_scene for item in widget._edge_items)
    assert all(item.data(8) != identity for item in widget._edge_items)
    widget.close()


def test_definition_edge_line_arrow_label_and_switch_trunk_selection() -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget()
    widget.resize(1000, 650)
    source = _switch_source(
        (("alpha", "shared", False), ("beta", "shared", False), ("gamma", "other", True))
    )
    assert widget.set_source(source)
    widget.show()
    QApplication.processEvents()

    edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "branch"
        and item.data(3) == "alpha"
    )
    identity = edge.data(8)
    _click_definition_edge(widget, edge)
    assert widget._selected_edge == identity
    assert "${ .route }" in widget.property_editor.toPlainText()
    assert "shared" in widget.node_identity_label.text()
    assert "Connection source" in widget.node_identity_label.text()
    assert widget.property_editor.isReadOnly()
    assert not widget.apply_button.isEnabled()
    assert widget._display_items["/do/0/choose"]._edge_endpoint_highlight
    assert widget._display_items["/do/1/shared"]._edge_endpoint_highlight
    assert not widget._display_items["/do/2/other"]._edge_endpoint_highlight

    arrow = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "edge_arrowhead"
        and item.data(8) == identity
    )
    arrow_position = widget.graph_view.mapFromScene(arrow.sceneBoundingRect().center())
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=arrow_position)
    assert widget._selected_edge == identity
    label = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsTextItem) and item.data(8) == identity
    )
    label_position = widget.graph_view.mapFromScene(label.sceneBoundingRect().center())
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=label_position)
    assert widget._selected_edge == identity
    pan_start = _definition_edge_viewport_point(widget, edge)
    QTest.mousePress(widget.graph_view.viewport(), Qt.MouseButton.MiddleButton, pos=pan_start)
    QTest.mouseMove(widget.graph_view.viewport(), pan_start + QPoint(36, 24), 80)
    QTest.mouseRelease(
        widget.graph_view.viewport(),
        Qt.MouseButton.MiddleButton,
        pos=pan_start + QPoint(36, 24),
    )
    assert widget._selected_edge == identity

    node_position = widget.graph_view.mapFromScene(
        widget._display_items["/do/0/choose"].sceneBoundingRect().center()
    )
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=node_position)
    assert widget._selected_edge is None
    assert widget._selected_pointer == "/do/0/choose"

    trunk = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and item.data(0) == "switch_trunk"
    )
    _click_definition_edge(widget, trunk)
    assert widget._selected_edge is not None and widget._selected_edge.is_trunk
    assert widget.graph_navigation_toolbar.fit_selection_button.isEnabled()
    trunk_bounds = widget.graph_view.selection_bounds()
    assert trunk_bounds is not None and trunk_bounds.contains(trunk.sceneBoundingRect())
    details = widget.property_editor.toPlainText()
    assert "alpha" in details and "beta" in details and "gamma" in details
    split = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsEllipseItem) and item.data(0) == "switch_split"
    )
    split_position = widget.graph_view.mapFromScene(split.sceneBoundingRect().center())
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=split_position)
    assert widget._selected_edge is not None and widget._selected_edge.is_trunk

    QTest.keyClick(widget.graph_view, Qt.Key.Key_Escape)
    assert widget._selected_edge is None
    assert widget.select_edge(identity)
    blank_position = next(
        QPoint(x, y)
        for y in range(4, widget.graph_view.viewport().height(), 12)
        for x in range(4, widget.graph_view.viewport().width(), 12)
        if not widget._node_hit_at(QPoint(x, y)) and widget._edge_selection_at(QPoint(x, y)) is None
    )
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=blank_position)
    assert widget._selected_edge is None
    widget.close()


def test_definition_edge_highlights_loop_display_endpoint() -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - before: {set: {value: 0}}",
            "  - loop:",
            '      for: {in: "${ .items }", each: item}',
            "      do:",
            "        - inside: {set: {value: 1}}",
            "        - after: {set: {value: 2}}",
        )
    )
    assert widget.set_source(source)
    assert widget.model is not None
    widget.set_read_only(False)
    loop = next(node for node in widget.model.nodes if node.name == "loop")
    before = next(node for node in widget.model.nodes if node.name == "before")
    edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "sequence"
        and item.data(1) == before.pointer
    )
    assert edge.data(9) == (before.pointer, f"@loop:{loop.pointer}:start")
    assert widget.select_node(loop.pointer)
    assert widget.open_child_scope_button.isEnabled()
    assert widget.select_edge(edge.data(8))
    assert not widget.open_child_scope_button.isEnabled()
    assert widget._display_items[f"@loop:{loop.pointer}:start"]._edge_endpoint_highlight
    assert widget._display_items[before.pointer]._edge_endpoint_highlight
    assert widget.select_node(loop.pointer)
    assert widget.open_child_scope_button.isEnabled()
    assert widget.select_edge(edge.data(8))
    assert not widget.open_child_scope_button.isEnabled()

    assert loop.child_scope is not None
    widget.current_scope_pointer = loop.child_scope
    widget._rebuild()
    assert widget._selected_edge is None
    assert widget.node_identity_label.text() == tr("Select a node")
    assert widget.property_editor.toPlainText() == ""
    assert widget.property_editor.isReadOnly()
    assert not widget.open_child_scope_button.isEnabled()
    child_edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and item.data(0) == "sequence"
    )
    assert widget.select_edge(child_edge.data(8))
    widget._go_up()
    assert widget._selected_edge is None
    assert widget.node_identity_label.text() == tr("Select a node")
    assert widget.property_editor.toPlainText() == ""
    assert not widget.open_child_scope_button.isEnabled()
    assert widget.select_node(before.pointer)
    assert not widget.property_editor.isReadOnly()
    assert widget.apply_button.isEnabled()
    widget.close()


def test_definition_duplicate_raw_edge_identity_selects_exact_case_condition() -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - choose:",
            "      switch:",
            "        - same: {when: \"${ .route == 'first' }\", then: shared}",
            "        - same: {when: \"${ .route == 'second' }\", then: shared}",
            "        - other: {when: \"${ .route == 'other' }\", then: tail}",
            "  - shared: {set: {value: 1}}",
            "  - tail: {set: {value: 2}}",
        )
    )
    assert widget.set_source(source)
    branch_edges = [
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
        and item.data(0) == "branch"
        and item.data(3) == "same"
    ]
    assert len(branch_edges) == 2
    first, second = sorted(branch_edges, key=lambda item: item.data(7))
    assert first.data(1) == second.data(1)
    assert first.data(2) == second.data(2)
    assert first.data(8) != second.data(8)
    assert (first.data(8).occurrence, second.data(8).occurrence) == (0, 1)

    assert widget.select_edge(second.data(8))
    assert "${ .route == 'second' }" in widget.property_editor.toPlainText()
    widget.close()


def test_definition_edge_selection_keeps_dirty_property_and_terminal_message() -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget()
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - first: {set: {value: before}}",
            "  - second: {set: {value: after}}",
        )
    )
    assert widget.set_source(source)
    widget.set_read_only(False)
    widget.resize(1000, 650)
    widget.show()
    QApplication.processEvents()
    edge = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and item.data(0) == "sequence"
    )
    assert widget.select_node("/do/0/first")
    property_item = next(
        widget.property_list.item(index)
        for index in range(widget.property_list.count())
        if widget.property_list.item(index).data(Qt.ItemDataRole.UserRole) == ("set", "value")
    )
    widget.property_list.setCurrentItem(property_item)
    widget.property_editor.setPlainText("unapplied property")
    _click_definition_edge(widget, edge)
    assert widget._selected_edge is None
    assert widget._selected_pointer == "/do/0/first"
    assert widget.property_editor.toPlainText() == "unapplied property"

    widget.clear_unapplied_property_fragment()
    exit_pointer = "@scope:/do:exit"
    assert widget.select_node(exit_pointer)
    widget.terminal_message_template_editor.setPlainText("unapplied terminal message")
    assert widget._terminal_message_dirty
    _click_definition_edge(widget, edge)
    assert widget._selected_edge is None
    assert widget._selected_pointer == exit_pointer
    assert widget.terminal_message_template_editor.toPlainText() == "unapplied terminal message"
    assert not widget.set_source(source)
    assert widget.model is not None and widget.model.source_yaml == source
    widget.close()


def test_scope_endpoints_follow_the_flow_axis_in_definition_and_execution_graphs() -> None:
    _app()
    source = _switch_source((("default", "finish", True),))
    model = parse_workflow_definition_graph(source)
    assert model.error is None
    first_pointer = model.nodes[0].pointer
    last_pointer = model.nodes[-1].pointer

    dialog = _load_editable_graph(source)
    definition = dialog.graph_widget
    execution = WorkflowExecutionGraphWidget()
    assert execution.set_snapshot("workflow-one", _run_snapshot_from_model(model))

    directions = {
        "top_to_bottom": ("top", "bottom", "x"),
        "left_to_right": ("left", "right", "y"),
        "right_to_left": ("right", "left", "y"),
        "bottom_to_top": ("bottom", "top", "x"),
    }
    for direction, (entry_input, exit_output, alignment_axis) in directions.items():
        definition._flow_direction = direction
        definition._rebuild(preserve_view=True)
        execution.set_flow_direction_for_definition("workflow-one", direction)

        for widget, nodes in (
            (definition, definition.node_items),
            (execution, execution.node_items),
        ):
            entry_id = "@scope:/do:entry"
            exit_id = "@scope:/do:exit"
            entry = next(
                item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsEllipseItem) and item.data(0) == entry_id
            )
            exit_item = next(
                item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsEllipseItem) and item.data(0) == exit_id
            )
            first = nodes[first_pointer]
            last = nodes[last_pointer]
            entry_center = entry.sceneBoundingRect().center()
            exit_center = exit_item.sceneBoundingRect().center()
            first_center = first.sceneBoundingRect().center()
            last_center = last.sceneBoundingRect().center()
            if alignment_axis == "x":
                assert abs(entry_center.x() - first_center.x()) < 0.01
                assert abs(exit_center.x() - last_center.x()) < 0.01
            else:
                assert abs(entry_center.y() - first_center.y()) < 0.01
                assert abs(exit_center.y() - last_center.y()) < 0.01

            if direction == "left_to_right":
                assert entry.sceneBoundingRect().right() < first.sceneBoundingRect().left()
                assert exit_item.sceneBoundingRect().left() > last.sceneBoundingRect().right()
            elif direction == "right_to_left":
                assert entry.sceneBoundingRect().left() > first.sceneBoundingRect().right()
                assert exit_item.sceneBoundingRect().right() < last.sceneBoundingRect().left()
            elif direction == "top_to_bottom":
                assert entry.sceneBoundingRect().bottom() < first.sceneBoundingRect().top()
                assert exit_item.sceneBoundingRect().top() > last.sceneBoundingRect().bottom()
            else:
                assert entry.sceneBoundingRect().top() > first.sceneBoundingRect().bottom()
                assert exit_item.sceneBoundingRect().bottom() < last.sceneBoundingRect().top()

            entry_edge = next(
                item
                for item in widget._edge_items
                if item.data(0) == "scope_entry" and item.data(1) == entry_id
            )
            exit_edge = next(
                item
                for item in widget._edge_items
                if item.data(0) == "scope_exit" and item.data(2) == exit_id
            )
            assert entry.sceneBoundingRect().contains(entry_edge.data(4))
            assert exit_item.sceneBoundingRect().contains(exit_edge.data(5))
            assert entry_edge.data(5) == shape_port_point(
                first.shape(), first.sceneBoundingRect(), entry_input
            )
            assert exit_edge.data(4) == shape_port_point(
                last.shape(), last.sceneBoundingRect(), exit_output
            )
            for edge, destination in ((entry_edge, first), (exit_edge, exit_item)):
                arrow = next(
                    item
                    for item in widget.graph_scene.items()
                    if isinstance(item, QGraphicsPathItem)
                    and item.data(0) == "edge_arrowhead"
                    and item.data(1) == edge.data(0)
                    and item.data(2) == edge.data(1)
                    and item.data(3) == edge.data(2)
                )
                arrow_tip = arrow.path().elementAt(0)
                edge_tip = edge.data(5)
                assert abs(arrow_tip.x - edge_tip.x()) < 0.01
                assert abs(arrow_tip.y - edge_tip.y()) < 0.01
                assert destination.sceneBoundingRect().contains(edge_tip)

            for marker_id, marker, node in (
                (entry_id, entry, first),
                (exit_id, exit_item, last),
            ):
                label_id = marker_id if widget is execution else f"{marker_id}:label"
                label = next(
                    item
                    for item in widget.graph_scene.items()
                    if isinstance(item, (QGraphicsSimpleTextItem, QGraphicsTextItem))
                    and item.data(0) == label_id
                )
                assert not label.sceneBoundingRect().intersects(marker.sceneBoundingRect())
                assert not label.sceneBoundingRect().intersects(node.sceneBoundingRect())

        definition._refresh_layout_preview_geometry()
        entry = definition._visible_items["@scope:/do:entry"]
        exit_item = definition._visible_items["@scope:/do:exit"]
        first = definition.node_items[first_pointer]
        last = definition.node_items[last_pointer]
        if alignment_axis == "x":
            assert (
                abs(entry.sceneBoundingRect().center().x() - first.sceneBoundingRect().center().x())
                < 0.01
            )
            assert (
                abs(
                    exit_item.sceneBoundingRect().center().x()
                    - last.sceneBoundingRect().center().x()
                )
                < 0.01
            )
        else:
            assert (
                abs(entry.sceneBoundingRect().center().y() - first.sceneBoundingRect().center().y())
                < 0.01
            )
            assert (
                abs(
                    exit_item.sceneBoundingRect().center().y()
                    - last.sceneBoundingRect().center().y()
                )
                < 0.01
            )

    definition_id = dialog.current_definition_id
    assert definition_id is not None
    manual_entries = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                "@scope:/do:entry": {"x": 124.0, "y": -456.0},
                "@scope:/do:exit": {"x": 980.0, "y": 640.0},
            }
        },
    }
    assert definition.apply_saved_layout_baseline(definition_id, 1, 2, manual_entries) == "applied"
    manual_layout = parse_workflow_layout_snapshot(manual_entries)
    assert manual_layout is not None
    execution.set_layout_baseline(("workflow-one", 1), manual_layout)
    for direction in directions:
        definition._flow_direction = direction
        definition._rebuild(preserve_view=True)
        definition._refresh_layout_preview_geometry()
        execution.set_flow_direction_for_definition("workflow-one", direction)
        for item in (
            definition._visible_items["@scope:/do:entry"],
            execution.virtual_node_items["@scope:/do:entry"],
        ):
            assert item.pos() == QPointF(124.0, -456.0)
        for item in (
            definition._visible_items["@scope:/do:exit"],
            execution.virtual_node_items["@scope:/do:exit"],
        ):
            assert item.pos() == QPointF(980.0, 640.0)

    dialog.force_close()


def test_loop_start_and_end_connect_to_directional_outlines_in_both_graphs() -> None:
    _app()
    source = _sample_while_source()
    model = parse_workflow_definition_graph(source)
    assert model.error is None
    loop = next(node for node in model.nodes if node.name == "while-loop")
    start_id = f"@loop:{loop.pointer}:start"
    end_id = f"@loop:{loop.pointer}:end"

    dialog = _load_editable_graph(source)
    definition = dialog.graph_widget
    execution = WorkflowExecutionGraphWidget()
    assert execution.set_snapshot("workflow-one", _run_snapshot_from_model(model))
    directions = {
        "top_to_bottom": ("bottom", "top", "x"),
        "left_to_right": ("right", "left", "y"),
        "right_to_left": ("left", "right", "y"),
        "bottom_to_top": ("top", "bottom", "x"),
    }

    for direction, (output_port, input_port, axis) in directions.items():
        definition._flow_direction = direction
        definition._rebuild(preserve_view=True)
        execution.set_flow_direction_for_definition("workflow-one", direction)
        definition_start = definition._display_items[start_id]
        definition_end = definition._display_items[end_id]
        execution_start = execution.node_items[loop.pointer]
        execution_end = execution._loop_end_items[loop.pointer]

        for widget, start, end in (
            (definition, definition_start, definition_end),
            (execution, execution_start, execution_end),
        ):
            start_center = start.sceneBoundingRect().center()
            end_center = end.sceneBoundingRect().center()
            if axis == "x":
                assert abs(start_center.x() - end_center.x()) < 0.01
            else:
                assert abs(start_center.y() - end_center.y()) < 0.01
            edge = next(
                item
                for item in widget._edge_items
                if item.data(0) == "loop_body" and item.data(1) == loop.pointer
            )
            assert edge.data(4) == shape_port_point(
                start.shape(), start.sceneBoundingRect(), output_port
            )
            assert edge.data(5) == shape_port_point(
                end.shape(), end.sceneBoundingRect(), input_port
            )
            arrow = next(
                item
                for item in widget.graph_scene.items()
                if isinstance(item, QGraphicsPathItem)
                and item.data(0) == "edge_arrowhead"
                and item.data(1) == "loop_body"
                and item.data(2) == loop.pointer
            )
            assert arrow.path().elementAt(0).x == edge.data(5).x()
            assert arrow.path().elementAt(0).y == edge.data(5).y()

    dialog.force_close()
