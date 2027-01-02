from __future__ import annotations

from typing import Any

from PySide6.QtCore import QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsEllipseItem,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
)

from codex_bridge.console.i18n import initialize_language, language, tr
from codex_bridge.console.workflow_graph_layout import parse_workflow_layout_snapshot
from codex_bridge.console.workflow_graph_presentation import (
    WorkflowEdgeSelection,
    default_node_shape,
    shape_port_point,
    workflow_edge_selection_at,
)
from codex_bridge.console.workflow_graph_widget import WorkflowExecutionGraphWidget


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _assert_scope_label_follows_marker(
    widget: WorkflowExecutionGraphWidget, virtual_id: str
) -> QGraphicsEllipseItem:
    marker = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsEllipseItem) and item.data(0) == virtual_id
    )
    label = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsSimpleTextItem) and item.data(0) == virtual_id
    )
    assert label.pos() == QPointF(marker.pos().x() + 18.0, marker.pos().y() + 1.0)
    return marker


def _snapshot(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": 1,
        "workflow_id": "workflow-one",
        "run_id": "run-one",
        "workflow_status": "running",
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "latest_event_id": 8,
        "snapshot_version": "sha256:" + "1" * 64,
        "truncated": False,
        "counts": {"nodes": 1, "edges": 3, "executions": 3},
        "nodes": [
            {
                "node_id": "/do/0/loop",
                "operation": "for",
                "parent_scope": "/do/0",
                "order": 0,
                "state": "unknown",
                "completion_observed": False,
                "executions": [
                    {
                        "execution_id": "execution-1",
                        "task_identity": "do[0].loop[0]",
                        "state": "running",
                        "started_at": "2026-11-17T00:00:00Z",
                        "completed_at": None,
                        "completion_observed": False,
                        "observation_complete": False,
                        "evidence_sources": ["node_events"],
                        "evidence_conflict": False,
                        "job_id": "job-one",
                        "thread_id": "C:\\Users\\secret\\thread-1",
                        "turn_id": "turn-one",
                    },
                    {
                        "execution_id": "execution-2",
                        "task_identity": "do[0].loop[1]",
                        "state": "unknown",
                        "started_at": None,
                        "completed_at": None,
                        "completion_observed": False,
                        "observation_complete": False,
                        "evidence_sources": [],
                        "evidence_conflict": False,
                        "job_id": "job-two",
                    },
                    {
                        "execution_id": "execution-3",
                        "task_identity": "do[0].loop[2]",
                        "state": "succeeded",
                        "started_at": "2026-11-17T00:00:02Z",
                        "completed_at": "2026-11-17T00:00:03Z",
                        "completion_observed": True,
                        "observation_complete": True,
                        "evidence_sources": ["codex_job_ledger"],
                        "evidence_conflict": False,
                        "job_id": "job-three",
                        "turn_id": "sk-proj-1234567890abcdefghijklmnop",
                    },
                ],
            }
        ],
        "edges": [
            {
                "source": "@scope:/do/0:entry",
                "target": "/do/0/loop",
                "kind": "scope_entry",
            },
            {
                "source": "/do/0/loop",
                "target": "@scope:/do/0:exit",
                "kind": "scope_exit",
            },
            {
                "source": "@scope:/do/0:exit",
                "target": "@scope:/do/0:entry",
                "kind": "loop_repeat",
            },
        ],
    }
    value.update(overrides)
    return value


def _loop_snapshot(
    mode: str = "for",
    *,
    child_state: str = "succeeded",
    child_completion: bool = True,
    owner_state: str = "unknown",
    owner_completion: bool = False,
    nested: bool = False,
) -> dict[str, Any]:
    outer_id = "/do/0/outer"
    outer_scope = f"{outer_id}/do"
    inner_id = f"{outer_scope}/0/inner"
    inner_scope = f"{inner_id}/do"
    child_id = f"{inner_scope}/0/leaf" if nested else f"{outer_scope}/0/leaf"
    after_id = "/do/1/after"

    def node(
        node_id: str,
        operation: str,
        parent_scope: str,
        order: int,
        state: str,
        completed: bool,
        **metadata: Any,
    ) -> dict[str, Any]:
        return {
            "node_id": node_id,
            "operation": operation,
            "parent_scope": parent_scope,
            "order": order,
            "state": state,
            "completion_observed": completed,
            "executions": [],
            **metadata,
        }

    nodes = [
        node(
            outer_id,
            mode,
            "/do",
            0,
            owner_state,
            owner_completion,
            child_scope=outer_scope,
        ),
        node(
            after_id,
            "set",
            "/do",
            1,
            "not_started",
            False,
        ),
    ]
    if nested:
        nodes.extend(
            (
                node(
                    inner_id,
                    "while",
                    outer_scope,
                    0,
                    "unknown",
                    False,
                    child_scope=inner_scope,
                ),
                node(child_id, "set", inner_scope, 0, child_state, child_completion),
            )
        )
    else:
        nodes.append(node(child_id, "set", outer_scope, 0, child_state, child_completion))

    edges: list[dict[str, str]] = [
        {"source": "@scope:/do:entry", "target": outer_id, "kind": "scope_entry"},
        {
            "source": outer_id,
            "target": f"@scope:{outer_scope}:entry",
            "kind": "loop_body",
            "label": "enter body",
        },
        {
            "source": outer_id,
            "target": after_id,
            "kind": "loop_exit",
            "label": "zero iterations",
        },
        {
            "source": f"@scope:{outer_scope}:entry",
            "target": inner_id if nested else child_id,
            "kind": "scope_entry",
        },
    ]
    if nested:
        edges.extend(
            (
                {
                    "source": inner_id,
                    "target": f"@scope:{inner_scope}:entry",
                    "kind": "loop_body",
                },
                {
                    "source": f"@scope:{inner_scope}:entry",
                    "target": child_id,
                    "kind": "scope_entry",
                },
                {
                    "source": child_id,
                    "target": f"@scope:{inner_scope}:exit",
                    "kind": "scope_exit",
                },
                {
                    "source": f"@scope:{inner_scope}:exit",
                    "target": child_id,
                    "kind": "loop_repeat",
                    "label": "continue",
                },
            )
        )
    else:
        edges.extend(
            (
                {
                    "source": child_id,
                    "target": f"@scope:{outer_scope}:exit",
                    "kind": "scope_exit",
                },
                {
                    "source": f"@scope:{outer_scope}:exit",
                    "target": child_id,
                    "kind": "loop_repeat",
                    "label": "continue",
                },
                {
                    "source": f"@scope:{outer_scope}:exit",
                    "target": after_id,
                    "kind": "loop_exit",
                    "label": "break",
                },
            )
        )
    edges.append({"source": after_id, "target": "@scope:/do:exit", "kind": "scope_exit"})
    return {
        "schema_version": 1,
        "workflow_id": "workflow-one",
        "run_id": "loop-run",
        "workflow_status": "running",
        "coverage": "complete",
        "coverage_reason": None,
        "latest_event_id": 1,
        "snapshot_version": "sha256:" + "3" * 64,
        "truncated": False,
        "counts": {"nodes": len(nodes), "edges": len(edges), "executions": 0},
        "nodes": nodes,
        "edges": edges,
    }


def test_graph_draws_virtual_scope_edges_and_keeps_unknown_distinct() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()

    assert widget.set_snapshot("workflow-one", _snapshot())

    assert widget.graph_scene.items()
    assert widget.node_items["/do/0/loop"].state == "unknown"
    assert widget.node_items["/do/0/loop"].visual_shape == "loop_start"
    assert widget.node_items["/do/0/loop"].toolTip() == "for · /do/0/loop · unknown"
    assert "omits loop mode or child scope" in widget.graph_status_label.text()
    assert widget.metadata_label.text().find("partial") >= 0
    assert widget.metadata_label.text().find("workflow_not_confirmed") >= 0
    assert any(
        isinstance(item, QGraphicsSimpleTextItem) and "Scope:" in item.text()
        for item in widget.graph_scene.items()
    )
    assert len(widget.edge_items) == 3
    assert len(widget.virtual_node_items) == 2
    for virtual_id in widget.virtual_node_items:
        _assert_scope_label_follows_marker(widget, virtual_id)
    assert len(widget.graph_scene.items()) <= 2048


def test_execution_graph_applies_saved_positions_and_shapes_before_building_edges() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    assert widget.set_snapshot("workflow-one", _snapshot())
    layout = parse_workflow_layout_snapshot(
        {
            "schema_version": 1,
            "scopes": {
                "/do/0": {
                    "/do/0/loop": {"x": -320.0, "y": 240.0, "shape": "diamond"},
                    "@scope:/do/0:entry": {"x": -500.0, "y": 80.0},
                    "@scope:/do/0:exit": {"x": -30.0, "y": 420.0},
                }
            },
        }
    )
    assert layout is not None
    widget.set_observation_states({"/do/0/loop": "observed_completed"})
    widget.graph_view.reset_transform_to(1.35, user_adjusted=True)
    transform_before = widget.graph_view.transform()
    widget.select_node("/do/0/loop")

    widget.set_layout_baseline(("definition-one", 1), layout)

    node = widget.node_items["/do/0/loop"]
    assert node.pos() == QPointF(-320.0, 240.0)
    assert node.visual_shape == "diamond"
    assert node.observation_state == "observed_completed"
    assert node.isSelected()
    assert widget.graph_view.transform() == transform_before
    assert widget.virtual_node_items["@scope:/do/0:entry"].pos() == QPointF(-500.0, 80.0)
    assert widget.virtual_node_items["@scope:/do/0:exit"].pos() == QPointF(-30.0, 420.0)
    entry_marker = _assert_scope_label_follows_marker(widget, "@scope:/do/0:entry")
    exit_marker = _assert_scope_label_follows_marker(widget, "@scope:/do/0:exit")
    entry_edge = next(item for item in widget.edge_items if item.data(1) == "@scope:/do/0:entry")
    exit_edge = next(item for item in widget.edge_items if item.data(2) == "@scope:/do/0:exit")
    assert entry_marker.sceneBoundingRect().contains(entry_edge.data(4))
    assert exit_marker.sceneBoundingRect().contains(exit_edge.data(5))
    endpoint = entry_edge.data(5)
    assert isinstance(endpoint, QPointF)
    assert node.sceneBoundingRect().contains(endpoint)

    next_layout = parse_workflow_layout_snapshot(
        {
            "schema_version": 1,
            "scopes": {
                "/do/0": {
                    "/do/0/loop": {"x": 80.0, "y": 160.0},
                    "@scope:/do/0:entry": {"x": 760.0, "y": -230.0},
                    "@scope:/do/0:exit": {"x": 1180.0, "y": 540.0},
                }
            },
        }
    )
    assert next_layout is not None
    widget.set_layout_baseline(("definition-one", 2), next_layout)
    assert widget.virtual_node_items["@scope:/do/0:entry"].pos() == QPointF(760.0, -230.0)
    assert widget.virtual_node_items["@scope:/do/0:exit"].pos() == QPointF(1180.0, 540.0)
    _assert_scope_label_follows_marker(widget, "@scope:/do/0:entry")
    _assert_scope_label_follows_marker(widget, "@scope:/do/0:exit")


def test_scope_marker_labels_follow_saved_endpoints_through_loop_toggle() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    outer_id = "/do/0/outer"
    snapshot = _loop_snapshot(nested=True)
    assert widget.set_snapshot("workflow-one", snapshot)
    layout = parse_workflow_layout_snapshot(
        {
            "schema_version": 1,
            "scopes": {
                "/do": {
                    "@scope:/do:entry": {"x": -760.0, "y": 120.0},
                    "@scope:/do:exit": {"x": 1540.0, "y": 940.0},
                }
            },
        }
    )
    assert layout is not None
    widget.set_layout_baseline(("definition-one", 1), layout)

    for expanded in (False, True, False, True):
        if expanded:
            widget._toggle_loop(outer_id)
            widget._toggle_loop(f"{outer_id}/do/0/inner")
        else:
            if outer_id in widget._expanded_loop_ids:
                widget._toggle_loop(outer_id)
        entry_marker = _assert_scope_label_follows_marker(widget, "@scope:/do:entry")
        exit_marker = _assert_scope_label_follows_marker(widget, "@scope:/do:exit")
        assert entry_marker.pos() == QPointF(-760.0, 120.0)
        assert exit_marker.pos() == QPointF(1540.0, 940.0)


def test_expanded_loop_descendants_use_the_visible_root_scope_layout_key() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    snapshot = _loop_snapshot(nested=True)
    assert widget.set_snapshot("workflow-one", snapshot)
    root_scope = "/do"
    outer_id = "/do/0/outer"
    outer_scope = f"{outer_id}/do"
    inner_id = f"{outer_scope}/0/inner"
    leaf_id = f"{inner_id}/do/0/leaf"
    layout = parse_workflow_layout_snapshot(
        {
            "schema_version": 1,
            "scopes": {
                root_scope: {
                    f"@loop:{outer_id}:start": {"x": 120.0, "y": 60.0, "shape": "hexagon"},
                    leaf_id: {"x": 480.0, "y": 520.0},
                },
                outer_scope: {leaf_id: {"x": 900.0, "y": 900.0}},
            },
        }
    )
    assert layout is not None
    widget.set_layout_baseline(("definition-one", 1), layout)

    widget._toggle_loop(outer_id)
    widget._toggle_loop(inner_id)

    assert widget.node_items[outer_id].pos() == QPointF(120.0, 60.0)
    assert widget.node_items[outer_id].visual_shape == "hexagon"
    assert widget.node_items[leaf_id].pos() == QPointF(480.0, 520.0)
    assert widget.node_items[leaf_id].pos() != QPointF(900.0, 900.0)
    widget._toggle_loop(outer_id)
    assert leaf_id not in widget.node_items
    widget._toggle_loop(outer_id)
    assert widget.node_items[leaf_id].pos() == QPointF(480.0, 520.0)


def test_execution_graph_node_text_contrasts_in_light_and_dark_themes() -> None:
    app = _app()
    prior_palette = app.palette()
    widget = WorkflowExecutionGraphWidget()
    assert widget.set_snapshot("workflow-one", _snapshot())
    node = widget.node_items["/do/0/loop"]
    node.setSelected(True)
    try:
        for window_color, palette_text, expect_light_text in (
            ("#202124", "#ffffff", True),
            ("#ffffff", "#101010", False),
        ):
            palette = QPalette(prior_palette)
            palette.setColor(QPalette.ColorRole.Window, QColor(window_color))
            palette.setColor(QPalette.ColorRole.Text, QColor(palette_text))
            app.setPalette(palette)
            image = QImage(240, 96, QImage.Format.Format_ARGB32)
            image.fill(QColor("#ffffff"))
            painter = QPainter(image)
            widget.graph_scene.render(
                painter,
                QRectF(0, 0, 240, 96),
                node.sceneBoundingRect(),
            )
            painter.end()
            if expect_light_text:
                contrasting_pixels = sum(
                    1
                    for y in range(8, 68)
                    for x in range(8, 220)
                    if all(channel > 220 for channel in image.pixelColor(x, y).getRgb()[:3])
                )
            else:
                contrasting_pixels = sum(
                    1
                    for y in range(8, 68)
                    for x in range(8, 220)
                    if all(channel < 85 for channel in image.pixelColor(x, y).getRgb()[:3])
                )
            assert contrasting_pixels >= 20
    finally:
        widget.close()
        app.setPalette(prior_palette)


def test_graph_details_show_each_execution_and_redact_untrusted_text() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    secret_identity = "task <script>alert(1)</script> Bearer abcdef /home/user/private"
    snapshot = _snapshot()
    snapshot["nodes"][0]["executions"][0]["task_identity"] = secret_identity
    snapshot["nodes"][0]["executions"][0]["thread_id"] = "C:\\Users\\secret\\thread-1"
    snapshot["nodes"][0]["attributes"] = {"prompt": "raw prompt must not be retained"}
    snapshot["nodes"][0]["task_name"] = "raw YAML task name"
    snapshot["nodes"][0]["executions"][0]["raw_yaml"] = "raw YAML must not be retained"

    assert widget.set_snapshot("workflow-one", snapshot)
    widget.select_node("/do/0/loop")

    detail = widget.detail_view.toPlainText()
    assert all(f"execution-{index}" in detail for index in range(1, 4))
    assert all(f"job-{name}" in detail for name in ("one", "two", "three"))
    assert "C:\\Users" not in detail and "thread-1" not in detail
    assert "sk-proj-1234567890abcdefghijklmnop" not in detail
    assert "abcdef" not in detail
    assert "<script>" not in detail
    assert "private" not in detail
    assert "prompt must not be retained" not in detail
    assert "attributes" not in widget._node_records["/do/0/loop"]
    assert "raw_yaml" not in widget._node_records["/do/0/loop"]["executions"][0]
    assert "completion" in detail.lower() or "完了" in detail


def test_graph_event_history_is_safe_sorted_deduplicated_and_bounded() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    assert widget.set_snapshot("workflow-one", _snapshot())
    events = [
        {
            "event_id": event_id,
            "event_type": "task_started",
            "node_id": "/do/0/loop",
            "task_identity": "secret task identity is not shown",
            "execution_id": f"execution-{event_id}",
            "occurred_at": "2026-11-17T00:00:00Z",
            "source": "interpreter",
            "metadata": {"iteration_ordinal": event_id, "operation": "for"},
        }
        for event_id in range(1, 181)
    ]
    first_page = {
        "schema_version": 1,
        "workflow_id": "workflow-one",
        "run_id": "run-one",
        "events": events[:100],
        "next_after_id": 100,
        "has_more": True,
        "truncated": False,
        "coverage": "partial",
        "coverage_reason": "journal_missing",
        "latest_event_id": 200,
    }
    second_page = dict(first_page, events=events[100:], next_after_id=180)

    assert widget.set_events(first_page)
    assert widget.set_events(second_page)
    assert widget.set_events(second_page)
    assert not widget.set_events(dict(second_page, run_id="run-two"))
    assert not widget.set_events(dict(second_page, schema_version=2))
    assert widget.event_cursor == 180
    assert widget.event_list.count() == 150
    assert widget.older_event_count == 30
    assert widget.event_list.item(0).text().find("31") >= 0
    assert all("secret task identity" not in widget.event_list.item(i).text() for i in range(150))
    assert "partial" in widget.metadata_label.text()
    assert (
        "truncated" in widget.metadata_label.text().lower()
        or "省略" in widget.metadata_label.text()
    )
    assert widget.set_events(
        {
            "schema_version": 1,
            "workflow_id": "workflow-one",
            "run_id": "run-one",
            "events": [],
            "next_after_id": 180,
            "has_more": False,
            "truncated": False,
            "coverage": "unavailable",
            "coverage_reason": "journal_missing",
            "latest_event_id": 0,
        }
    )
    assert "180/0" in widget.metadata_label.text()


def test_graph_scene_is_bounded_and_same_snapshot_reuses_items_and_view_state() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    nodes = [
        {
            "node_id": f"/do/0/task-{index}",
            "operation": "set",
            "parent_scope": f"/do/{index // 8}",
            "order": index,
            "state": "not_started",
            "completion_observed": False,
            "executions": [],
        }
        for index in range(300)
    ]
    edges = [
        {
            "source": f"/do/0/task-{index % 300}",
            "target": f"/do/0/task-{(index + 1) % 300}",
            "kind": "sequence",
        }
        for index in range(1100)
    ]
    snapshot = _snapshot(
        nodes=nodes,
        edges=edges,
        counts={"nodes": 300, "edges": 1100, "executions": 0},
    )

    assert widget.set_snapshot("workflow-one", snapshot)
    assert len(widget.node_items) == 256
    assert len(widget.edge_items) <= 1024
    assert widget.omitted_graph_count > 0
    node_item = widget.node_items["/do/0/task-0"]
    widget.select_node("/do/0/task-0")
    widget.graph_view.scale(1.25, 1.25)
    transform = widget.graph_view.transform()
    scroll = widget.graph_view.horizontalScrollBar().value()

    updated = dict(snapshot)
    updated["snapshot_version"] = "sha256:" + "2" * 64
    updated_nodes = [dict(node) for node in nodes]
    updated_nodes[0] = dict(updated_nodes[0], state="running")
    updated["nodes"] = updated_nodes
    assert widget.set_snapshot("workflow-one", updated)

    assert widget.node_items["/do/0/task-0"] is node_item
    assert widget.selected_node_id == "/do/0/task-0"
    assert widget.graph_view.transform() == transform
    assert widget.graph_view.horizontalScrollBar().value() == scroll


def test_same_snapshot_version_does_not_rebuild_graph() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    payload = _snapshot()
    assert widget.set_snapshot("workflow-one", payload)
    scene_items = tuple(widget.graph_scene.items())
    node_item = widget.node_items["/do/0/loop"]

    assert widget.set_snapshot("workflow-one", dict(payload))

    assert tuple(widget.graph_scene.items()) == scene_items
    assert widget.node_items["/do/0/loop"] is node_item


def test_graph_never_turns_unknown_or_unavailable_coverage_into_success() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    snapshot = _snapshot(
        workflow_status="needs_reconciliation",
        coverage="unavailable",
        coverage_reason="journal_missing",
        truncated=True,
        counts={"nodes": 2, "edges": 5, "executions": 5},
    )

    assert widget.set_snapshot("workflow-one", snapshot)

    label = widget.metadata_label.text()
    assert "needs_reconciliation" in label
    assert "Coverage: unavailable" in label
    assert "journal_missing" in label
    assert "success" not in label.lower()
    assert "Truncated items: 5" in label or "省略項目数: 5" in label


def test_graph_displays_unicode_node_names_and_rejects_invalid_snapshot_identity() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    snapshot = _snapshot()
    node = dict(snapshot["nodes"][0], node_id="/do/0/日本語のタスク")
    snapshot["nodes"] = [node]
    snapshot["edges"] = []

    assert widget.set_snapshot("workflow-one", snapshot)
    assert "日本語のタスク" in widget.node_items["/do/0/日本語のタスク"].toolTip()
    assert not widget.set_snapshot("workflow-one", _snapshot(snapshot_version="sha256:bad"))
    assert not widget.set_snapshot("workflow-one", _snapshot(workflow_status=[]))
    bad_edge = _snapshot()
    bad_edge["edges"] = [{"source": "/do/0/missing", "target": "/do/0/loop", "kind": "sequence"}]
    assert not widget.set_snapshot("workflow-one", bad_edge)
    assert widget.snapshot_identity is not None


def test_execution_graph_uses_definition_alias_and_keeps_observed_display_name_separate() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    snapshot = _snapshot()
    node = dict(
        snapshot["nodes"][0],
        task_name="internal_task",
        definition_display_name="日本語で子taskを処理する 🌱",
        display_name="runtime observation must not replace alias",
    )
    snapshot["nodes"] = [node]
    snapshot["edges"] = []
    snapshot["counts"] = {"nodes": 1, "edges": 0, "executions": 3}

    assert widget.set_snapshot("workflow-one", snapshot)
    item = widget.node_items["/do/0/loop"]
    assert item.task_name == "internal_task"
    assert item.definition_display_name == "日本語で子taskを処理する 🌱"
    assert f"{tr('Internal task name')}: internal_task" in item.toolTip()
    assert f"{tr('Display name')}: 日本語で子taskを処理する 🌱" in item.toolTip()
    assert "runtime observation must not replace alias" not in item.toolTip()
    assert "日本語で子taskを処理する 🌱" in widget.node_list.item(0).text()
    widget.select_node("/do/0/loop")
    assert f"{tr('Internal task name')}: internal_task" in widget.detail_view.toPlainText()
    assert f"{tr('Display name')}: 日本語で子taskを処理する 🌱" in widget.detail_view.toPlainText()

    legacy = _snapshot()
    legacy["snapshot_version"] = "sha256:" + "2" * 64
    legacy["edges"] = []
    legacy["counts"] = {"nodes": 1, "edges": 0, "executions": 3}
    assert widget.set_snapshot("workflow-one", legacy)
    assert widget.node_items["/do/0/loop"].definition_display_name is None


def test_run_graph_does_not_guess_loop_shapes_from_unrecognized_operations() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    snapshot = _snapshot()
    snapshot["nodes"] = [dict(snapshot["nodes"][0], operation="custom-operation")]
    snapshot["edges"] = []
    snapshot["counts"] = {"nodes": 1, "edges": 0, "executions": 3}

    assert widget.set_snapshot("workflow-one", snapshot)

    node = widget.node_items["/do/0/loop"]
    assert node.visual_shape == "rounded_rectangle"
    assert node._toggle is None
    assert widget.graph_status_label.text() == ""


def test_switch_without_model_edges_does_not_create_a_display_route() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    snapshot = _snapshot(
        nodes=[
            {
                "node_id": "/do/0/choose",
                "operation": "switch",
                "parent_scope": "/do",
                "order": 0,
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            }
        ],
        edges=[],
        counts={"nodes": 1, "edges": 0, "executions": 0},
    )

    assert widget.set_snapshot("workflow-one", snapshot)

    assert widget.edge_items == []
    assert not any(item.data(0) == "switch_trunk" for item in widget.graph_scene.items())


def test_initial_graph_scale_stays_readable_and_user_zoom_survives_structure_refresh() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    widget.resize(960, 620)
    widget.show()
    snapshot = _snapshot()
    assert widget.set_snapshot("workflow-one", snapshot)
    assert 0.75 <= widget.graph_view.transform().m11() <= 1.0

    widget.graph_view.zoom_by(1.2)
    transform = widget.graph_view.transform()
    updated = dict(snapshot)
    updated["snapshot_version"] = "sha256:" + "5" * 64
    updated_nodes = list(snapshot["nodes"])
    updated_nodes.append(
        {
            "node_id": "/do/1/after",
            "operation": "set",
            "parent_scope": "/do",
            "order": 1,
            "state": "not_started",
            "completion_observed": False,
            "executions": [],
        }
    )
    updated["nodes"] = updated_nodes
    updated["counts"] = {"nodes": 2, "edges": len(snapshot["edges"]), "executions": 3}
    assert widget.set_snapshot("workflow-one", updated)
    assert widget.graph_view.transform() == transform
    widget.close()


def test_clicking_a_graph_node_selects_its_execution_details() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    widget.graph_view.set_navigation_mode("select")
    widget.resize(900, 650)
    assert widget.set_snapshot("workflow-one", _snapshot())
    widget.show()
    QApplication.processEvents()
    item = widget.node_items["/do/0/loop"]
    point = widget.graph_view.mapFromScene(item.mapToScene(QPointF(100.0, 25.0)))

    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=point)

    assert widget.selected_node_id == "/do/0/loop"
    assert "execution-1" in widget.detail_view.toPlainText()
    widget.close()


def test_expanded_loop_modes_keep_repeat_and_zero_iteration_routes_on_shape_outlines() -> None:
    _app()
    for mode in ("for", "while", "repeat-until"):
        widget = WorkflowExecutionGraphWidget()
        snapshot = _loop_snapshot(mode)
        assert widget.set_snapshot("workflow-one", snapshot)
        outer_id = "/do/0/outer"
        child_id = f"{outer_id}/do/0/leaf"
        start = widget.node_items[outer_id]
        assert outer_id in widget._loop_end_items
        assert start.visual_shape == "loop_start"
        assert child_id not in widget.node_items
        widget._toggle_loop(outer_id)
        for item in (*widget.node_items.values(), *widget._loop_end_items.values()):
            assert item.pos().x() % 20 == 0
            assert item.pos().y() % 20 == 0
            assert item.boundingRect().width() % 20 == 0
            assert item.boundingRect().height() % 20 == 0

        start = widget.node_items[outer_id]
        end = widget._loop_end_items[outer_id]
        assert start.visual_shape == default_node_shape(mode)
        assert end.visual_shape == "loop_end"
        assert child_id in widget.node_items
        assert mode in start.toolTip()
        repeat = next(item for item in widget.edge_items if "loop repeat" in item.toolTip())
        expected_target = start if mode in {"for", "while"} else widget.node_items[child_id]
        expected_start = shape_port_point(end.shape(), end.sceneBoundingRect(), "left")
        expected_end = shape_port_point(
            expected_target.shape(), expected_target.sceneBoundingRect(), "left"
        )
        assert repeat.data(4) == expected_start
        assert repeat.data(5) == expected_end
        points = repeat.data(6)
        assert all(
            abs(first[0] - second[0]) < 0.01 or abs(first[1] - second[1]) < 0.01
            for first, second in zip(points, points[1:], strict=False)
        )
        child = widget.node_items[child_id]
        exit_start = shape_port_point(child.shape(), child.sceneBoundingRect(), "bottom")
        exit_end = shape_port_point(end.shape(), end.sceneBoundingRect(), "top")
        scope_exit = next(
            item
            for item in widget.edge_items
            if "scope exit" in item.toolTip() and item.data(4) == exit_start
        )
        assert scope_exit.data(5) == exit_end
        assert any(
            "zero iterations" in item.text()
            for item in widget.graph_scene.items()
            if isinstance(item, QGraphicsSimpleTextItem)
        )
        assert any(
            "break" in item.text()
            for item in widget.graph_scene.items()
            if isinstance(item, QGraphicsSimpleTextItem)
        )
        assert any(
            "continue" in item.text()
            for item in widget.graph_scene.items()
            if isinstance(item, QGraphicsSimpleTextItem)
        )


def test_repeated_loop_toggle_and_snapshot_refresh_leave_no_stale_graph_items() -> None:
    _app()
    for mode in ("for", "repeat-until"):
        widget = WorkflowExecutionGraphWidget()
        snapshot = _loop_snapshot(mode)
        assert widget.set_snapshot("workflow-one", snapshot)
        loop_id = "/do/0/outer"
        after_id = "/do/1/after"
        widget.select_node(after_id)
        detail_before = widget.detail_view.toPlainText()
        widget.graph_view.scale(1.12, 1.12)
        transform_before = widget.graph_view.transform()

        for update_number in range(6):
            widget._toggle_loop(loop_id)
            assert widget.selected_node_id == after_id
            assert widget.detail_view.toPlainText() == detail_before
            assert widget.graph_view.transform() == transform_before
            assert loop_id in widget.node_items
            assert loop_id in widget._loop_end_items
            assert (
                len(
                    [
                        item
                        for item in widget.graph_scene.items()
                        if isinstance(item, QGraphicsPathItem)
                        and item.data(0) == "loop_repeat"
                        and item.data(1) == f"@scope:{loop_id}/do:exit"
                    ]
                )
                == 1
            )
            edge_indexes = [item.data(7) for item in widget.edge_items]
            assert len(edge_indexes) == len(set(edge_indexes))

            updated = dict(snapshot)
            updated["snapshot_version"] = "sha256:" + f"{update_number + 5:064x}"
            updated["nodes"] = [
                dict(node, state="running", completion_observed=False)
                if node["node_id"] == f"{loop_id}/do/0/leaf"
                else dict(node)
                for node in snapshot["nodes"]
            ]
            assert widget.set_snapshot("workflow-one", updated)
            assert loop_id in widget.node_items
            assert loop_id in widget._loop_end_items
            assert widget.selected_node_id == after_id
            assert widget.detail_view.toPlainText() == detail_before
            assert widget.graph_view.transform() == transform_before
        widget.close()


def test_nested_loops_open_independently_and_execution_updates_keep_view_and_selection() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    snapshot = _loop_snapshot(nested=True)
    assert widget.set_snapshot("workflow-one", snapshot)
    outer_id = "/do/0/outer"
    inner_id = f"{outer_id}/do/0/inner"
    child_id = f"{inner_id}/do/0/leaf"
    assert inner_id not in widget.node_items

    widget._toggle_loop(outer_id)
    assert inner_id in widget.node_items
    assert inner_id in widget._loop_end_items
    widget._toggle_loop(inner_id)
    assert child_id in widget.node_items
    assert inner_id in widget._loop_end_items

    widget.select_node(child_id)
    widget.graph_view.scale(1.2, 1.2)
    transform = widget.graph_view.transform()
    updated = dict(snapshot)
    updated["snapshot_version"] = "sha256:" + "4" * 64
    updated["nodes"] = [
        dict(node, state="running", completion_observed=False)
        if node["node_id"] == child_id
        else node
        for node in snapshot["nodes"]
    ]
    assert widget.set_snapshot("workflow-one", updated)
    assert widget._expanded_loop_ids == {outer_id, inner_id}
    assert widget.selected_node_id == child_id
    assert widget.graph_view.transform() == transform
    assert widget.node_items[child_id].state == "running"

    widget._toggle_loop(outer_id)
    assert inner_id not in widget.node_items
    widget._toggle_loop(outer_id)
    assert child_id in widget.node_items
    assert widget._expanded_loop_ids == {outer_id, inner_id}


def test_loop_toggle_preserves_visible_selection_and_falls_back_to_nearest_visible_parent() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    snapshot = _loop_snapshot(nested=True)
    assert widget.set_snapshot("workflow-one", snapshot)
    outer_id = "/do/0/outer"
    inner_id = f"{outer_id}/do/0/inner"
    child_id = f"{inner_id}/do/0/leaf"
    after_id = "/do/1/after"
    widget._toggle_loop(outer_id)
    widget._toggle_loop(inner_id)
    widget.graph_view.scale(1.15, 1.15)
    transform = widget.graph_view.transform()
    emitted: list[str] = []

    widget.select_node(after_id)
    sibling_details = widget.detail_view.toPlainText()
    widget.node_selected.connect(emitted.append)
    widget._toggle_loop(inner_id)
    assert widget.selected_node_id == after_id
    assert widget.detail_view.toPlainText() == sibling_details
    assert emitted == []
    assert widget.graph_view.transform() == transform

    widget._toggle_loop(inner_id)
    widget.select_node(child_id)
    widget._toggle_loop(inner_id)
    assert widget.selected_node_id == inner_id
    assert "while" in widget.detail_view.toPlainText().lower()
    assert emitted[-1] == inner_id
    assert widget.graph_view.transform() == transform

    widget._toggle_loop(outer_id)
    assert widget.selected_node_id == outer_id
    assert "for" in widget.detail_view.toPlainText().lower()
    assert emitted[-1] == outer_id
    assert widget.graph_view.transform() == transform


def test_folded_loop_status_aggregates_observed_children_without_assuming_success() -> None:
    _app()
    for child_state, child_completed, expected in (
        ("failed", True, "failed"),
        ("running", False, "running"),
        ("succeeded", True, "unknown"),
    ):
        widget = WorkflowExecutionGraphWidget()
        assert widget.set_snapshot(
            "workflow-one",
            _loop_snapshot(
                child_state=child_state,
                child_completion=child_completed,
                owner_state="unknown",
                owner_completion=False,
            ),
        )
        loop = widget.node_items["/do/0/outer"]
        loop_end = widget._loop_end_items["/do/0/outer"]
        assert loop.child_count == 1
        assert loop.display_state_override == expected
        assert loop_end.child_count == 1
        assert loop_end.child_summary == loop.child_summary
        assert loop_end.display_state_override == expected
        assert "/do/0/outer/do/0/leaf" not in widget.node_items


def test_inline_loop_endpoints_share_the_existing_virtual_node_display_limit() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    nodes: list[dict[str, Any]] = []
    for index in range(40):
        loop_id = f"/do/{index}/loop"
        child_scope = f"{loop_id}/do"
        nodes.extend(
            (
                {
                    "node_id": loop_id,
                    "operation": "for",
                    "parent_scope": "/do",
                    "order": index,
                    "state": "unknown",
                    "completion_observed": False,
                    "child_scope": child_scope,
                    "executions": [],
                },
                {
                    "node_id": f"{child_scope}/0/leaf",
                    "operation": "set",
                    "parent_scope": child_scope,
                    "order": 0,
                    "state": "unknown",
                    "completion_observed": False,
                    "executions": [],
                },
            )
        )
    assert widget.set_snapshot(
        "workflow-one",
        _snapshot(nodes=nodes, edges=[], counts={"nodes": len(nodes), "edges": 0, "executions": 0}),
    )

    selected_id = "/do/39/loop"
    widget.select_node(selected_id)
    selected_details = widget.detail_view.toPlainText()
    widget.graph_view.scale(1.1, 1.1)
    transform = widget.graph_view.transform()

    for index in range(40):
        widget._toggle_loop(f"/do/{index}/loop")

    assert len(widget._loop_end_items) == 32
    assert set(widget._loop_end_items) == {
        loop_id
        for loop_id in (f"/do/{index}/loop" for index in range(40))
        if loop_id in widget.node_items
    }
    assert widget._loop_display_limit > 0
    assert "display limit" in widget.graph_status_label.text()
    assert widget.selected_node_id == selected_id
    assert widget.detail_view.toPlainText() == selected_details
    assert widget.graph_view.transform() == transform


def test_execution_graph_renders_in_english_and_japanese_light_and_dark_themes(tmp_path) -> None:
    app = _app()
    prior_language = language()
    prior_palette = app.palette()
    settings = QSettings(str(tmp_path / "language.ini"), QSettings.Format.IniFormat)
    try:
        for selected_language in ("en", "ja-JP"):
            settings.setValue("language", selected_language)
            initialize_language(settings, system_locale="en_US")
            widget = WorkflowExecutionGraphWidget()
            assert widget.set_snapshot("workflow-one", _loop_snapshot("while"))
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
    finally:
        settings.setValue("language", prior_language)
        initialize_language(settings, system_locale="en_US")
        app.setPalette(prior_palette)


def _switch_snapshot(targets: tuple[str, ...] = ("one", "two", "three")) -> dict[str, Any]:
    node_ids = {
        target: f"/do/{index + 1}/{target}" for index, target in enumerate(dict.fromkeys(targets))
    }
    nodes = [
        {
            "node_id": "/do/0/choose",
            "operation": "switch",
            "parent_scope": "/do",
            "order": 0,
            "state": "unknown",
            "completion_observed": False,
            "executions": [],
        }
    ]
    nodes.extend(
        {
            "node_id": node_id,
            "operation": "set",
            "parent_scope": "/do",
            "order": index + 1,
            "state": "unknown",
            "completion_observed": False,
            "executions": [],
        }
        for index, node_id in enumerate(node_ids.values())
    )
    edges = [
        {
            "source": "/do/0/choose",
            "target": node_ids[target],
            "kind": "branch",
            "label": f"case-{index + 1}",
        }
        for index, target in enumerate(targets)
    ]
    return _snapshot(
        nodes=nodes,
        edges=edges,
        counts={"nodes": len(nodes), "edges": len(edges), "executions": 0},
    )


def _edge_viewport_point(
    widget: WorkflowExecutionGraphWidget,
    item: QGraphicsPathItem,
    *,
    offset_px: float = 0.0,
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
    dx = second.x() - first.x()
    dy = second.y() - first.y()
    length = max(1.0, (dx * dx + dy * dy) ** 0.5)
    return QPoint(
        round((first.x() + second.x()) / 2.0 - dy * offset_px / length),
        round((first.y() + second.y()) / 2.0 + dx * offset_px / length),
    )


def _click_execution_edge(
    widget: WorkflowExecutionGraphWidget,
    item: QGraphicsPathItem,
    *,
    offset_px: float = 0.0,
) -> None:
    QTest.mouseClick(
        widget.graph_view.viewport(),
        Qt.MouseButton.LeftButton,
        pos=_edge_viewport_point(widget, item, offset_px=offset_px),
    )
    QApplication.processEvents()


def test_execution_edge_line_arrow_label_node_priority_and_escape() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    widget.graph_view.set_navigation_mode("select")
    widget.resize(1000, 650)
    assert widget.set_snapshot("workflow-one", _switch_snapshot())
    widget.show()
    QApplication.processEvents()
    emitted: list[str] = []
    widget.node_selected.connect(emitted.append)

    edge = next(item for item in widget.edge_items if item.data(3) == "case-1")
    identity = edge.data(8)
    _click_execution_edge(widget, edge)
    assert widget._selected_edge == identity
    assert widget.selected_node_id is None
    assert widget.node_list.currentRow() == -1
    assert "case-1" in widget.detail_view.toPlainText()
    assert "Not available" in widget.detail_view.toPlainText()
    assert emitted == []
    source = widget.node_items["/do/0/choose"]
    target = widget.node_items["/do/1/one"]
    other_target = widget.node_items["/do/2/two"]
    assert source._edge_endpoint_highlight and target._edge_endpoint_highlight
    assert not other_target._edge_endpoint_highlight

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
        if isinstance(item, QGraphicsSimpleTextItem) and item.data(8) == identity
    )
    label_position = widget.graph_view.mapFromScene(label.sceneBoundingRect().center())
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=label_position)
    assert widget._selected_edge == identity
    assert emitted == []

    node_position = widget.graph_view.mapFromScene(source.sceneBoundingRect().center())
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=node_position)
    assert widget.selected_node_id == "/do/0/choose"
    assert widget._selected_edge is None
    assert emitted == ["/do/0/choose"]

    _click_execution_edge(widget, edge)
    assert widget._selected_edge == identity
    QTest.keyClick(widget.graph_view, Qt.Key.Key_Escape)
    assert widget._selected_edge is None
    assert widget.detail_view.toPlainText() == ""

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


def test_execution_edge_hit_radius_is_zoom_independent_and_drag_does_not_select() -> None:
    _app()
    scene = QGraphicsScene()
    scene.setSceneRect(QRectF(0.0, -100.0, 300.0, 200.0))
    view = QGraphicsView(scene)
    view.resize(640, 420)
    first_identity = WorkflowEdgeSelection("a", "b", "sequence", "", 0)
    second_identity = WorkflowEdgeSelection("z", "b", "sequence", "", 0)
    path = QPainterPath(QPointF(0.0, 0.0))
    path.lineTo(300.0, 0.0)
    first = QGraphicsPathItem(path)
    first.setData(6, ((0.0, 0.0), (300.0, 0.0)))
    first.setData(8, first_identity)
    scene.addItem(first)
    second = QGraphicsPathItem(path)
    second.setData(6, ((0.0, 0.0), (300.0, 0.0)))
    second.setData(8, second_identity)
    scene.addItem(second)
    view.show()
    QApplication.processEvents()
    for factor in (0.55, 2.6):
        view.resetTransform()
        view.scale(factor, factor)
        center = view.mapFromScene(QPointF(150.0, 0.0))
        assert (
            workflow_edge_selection_at(view, center + QPoint(0, 5), (first,), ()) == first_identity
        )
        assert workflow_edge_selection_at(view, center + QPoint(0, 7), (first,), ()) is None
    center = view.mapFromScene(QPointF(150.0, 0.0))
    assert workflow_edge_selection_at(view, center, (first, second), ()) == first_identity
    label = QGraphicsSimpleTextItem("label")
    label.setData(8, second_identity)
    label.setPos(145.0, -6.0)
    scene.addItem(label)
    label_center = view.mapFromScene(label.sceneBoundingRect().center())
    assert workflow_edge_selection_at(view, label_center, (first, second), ()) == second_identity
    view.close()

    widget = WorkflowExecutionGraphWidget()
    widget.resize(1000, 650)
    assert widget.set_snapshot("workflow-one", _switch_snapshot())
    widget.show()
    QApplication.processEvents()
    edge = next(item for item in widget.edge_items if item.data(3) == "case-1")
    widget._fit_initial_view()
    _click_execution_edge(widget, edge)
    selected = widget._selected_edge
    start = _edge_viewport_point(widget, edge)
    end = start + QPoint(48, 36)
    QTest.mousePress(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(widget.graph_view.viewport(), end, 80)
    QTest.mouseRelease(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    assert widget._selected_edge == selected
    widget.close()


def test_execution_switch_trunk_branches_duplicate_endpoints_and_refresh_identity() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    widget.graph_view.set_navigation_mode("select")
    widget.resize(1000, 650)
    snapshot = _switch_snapshot(("shared", "shared", "other"))
    assert widget.set_snapshot("workflow-one", snapshot)
    widget.show()
    QApplication.processEvents()
    trunk = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and item.data(0) == "switch_trunk"
    )
    _click_execution_edge(widget, trunk)
    assert widget._selected_edge is not None and widget._selected_edge.is_trunk
    assert widget.graph_navigation_toolbar.fit_selection_button.isEnabled()
    trunk_bounds = widget.graph_view.selection_bounds()
    assert trunk_bounds is not None and trunk_bounds.contains(trunk.sceneBoundingRect())
    assert "Switch branches" in widget.detail_view.toPlainText()
    assert all(item._edge_endpoint_highlight for item in widget.node_items.values())

    branch_edges = [item for item in widget.edge_items if item.data(0) == "branch"]
    assert branch_edges[0].data(1) == branch_edges[1].data(1)
    assert branch_edges[0].data(2) == branch_edges[1].data(2)
    assert branch_edges[0].data(8) != branch_edges[1].data(8)
    assert branch_edges[0].data(8).occurrence == 0
    assert branch_edges[1].data(8).occurrence == 0
    _click_execution_edge(widget, branch_edges[1])
    assert widget._selected_edge == branch_edges[1].data(8)
    assert widget.node_items["/do/1/shared"]._edge_endpoint_highlight
    assert not widget.node_items["/do/2/other"]._edge_endpoint_highlight

    refreshed = dict(snapshot)
    refreshed["snapshot_version"] = "sha256:" + "2" * 64
    assert widget.set_snapshot("workflow-one", refreshed)
    assert widget._selected_edge == branch_edges[1].data(8)
    other_run = dict(refreshed)
    other_run["run_id"] = "run-two"
    other_run["snapshot_version"] = "sha256:" + "3" * 64
    assert widget.set_snapshot("workflow-one", other_run)
    assert widget._selected_edge is None
    widget.close()


def test_execution_edge_selection_clears_when_loop_fold_hides_edge() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    before_id = "/do/0/before"
    loop_id = "/do/1/loop"
    child_scope = f"{loop_id}/do"
    first_id = f"{child_scope}/0/first"
    second_id = f"{child_scope}/1/second"
    nodes = [
        {
            "node_id": before_id,
            "operation": "set",
            "parent_scope": "/do",
            "order": 0,
            "state": "unknown",
            "completion_observed": False,
            "executions": [],
        },
        {
            "node_id": loop_id,
            "operation": "for",
            "parent_scope": "/do",
            "order": 1,
            "state": "unknown",
            "completion_observed": False,
            "child_scope": child_scope,
            "executions": [],
        },
        *[
            {
                "node_id": node_id,
                "operation": "set",
                "parent_scope": child_scope,
                "order": index,
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            }
            for index, node_id in enumerate((first_id, second_id))
        ],
    ]
    edges = [
        {"source": before_id, "target": loop_id, "kind": "sequence"},
        {"source": loop_id, "target": f"@scope:{child_scope}:entry", "kind": "loop_body"},
        {"source": first_id, "target": second_id, "kind": "sequence"},
        {"source": second_id, "target": loop_id, "kind": "loop_exit"},
    ]
    assert widget.set_snapshot(
        "workflow-one",
        _snapshot(
            nodes=nodes,
            edges=edges,
            counts={"nodes": len(nodes), "edges": len(edges), "executions": 0},
        ),
    )
    incoming_edge = next(item for item in widget.edge_items if item.data(1) == before_id)
    assert incoming_edge.data(9) == (before_id, f"@loop:{loop_id}:start")
    assert widget.select_edge(incoming_edge.data(8))
    assert widget.node_items[before_id]._edge_endpoint_highlight
    assert widget.node_items[loop_id]._edge_endpoint_highlight

    widget._toggle_loop(loop_id)
    child_edge = next(item for item in widget.edge_items if item.data(1) == first_id)
    child_identity = child_edge.data(8)
    assert widget.select_edge(child_identity)
    widget._toggle_loop(loop_id)
    assert widget._selected_edge is None
    assert not any(item.data(8) == child_identity for item in widget.graph_scene.items())


def test_debug_markers_preserve_graph_selection_and_viewport() -> None:
    _app()
    widget = WorkflowExecutionGraphWidget()
    assert widget.set_snapshot("workflow-one", _snapshot())
    widget.graph_view.reset_transform_to(1.15, user_adjusted=True)
    widget.select_node("/do/0/loop")
    transform = widget.graph_view.transform()
    horizontal = widget.graph_view.horizontalScrollBar().value()
    vertical = widget.graph_view.verticalScrollBar().value()

    widget.set_debug_markers(("/do/0/loop", "/do/1/agent"), "/do/0/loop")

    marker = widget.node_items["/do/0/loop"]
    assert marker.debug_breakpoint
    assert marker.debug_paused
    assert widget._selected_node_id == "/do/0/loop"
    assert widget.graph_view.transform() == transform
    assert widget.graph_view.horizontalScrollBar().value() == horizontal
    assert widget.graph_view.verticalScrollBar().value() == vertical

    widget.set_debug_markers((), None)
    assert not marker.debug_breakpoint
    assert not marker.debug_paused
