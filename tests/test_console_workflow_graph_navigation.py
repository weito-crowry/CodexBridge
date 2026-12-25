from __future__ import annotations

from typing import Any, Literal

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import (
    QColor,
    QImage,
    QMouseEvent,
    QPainter,
    QPalette,
    QTextCursor,
    QWheelEvent,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsScene,
    QStyleOptionGraphicsItem,
    QWidget,
)

from codex_bridge.console.appearance import theme_for_scheme
from codex_bridge.console.workflow_definition_graph_widget import WorkflowDefinitionGraphWidget
from codex_bridge.console.workflow_definition_session import DefinitionEditingSession
from codex_bridge.console.workflow_definitions_dialog import (
    WorkflowDefinitionEditorWidget,
    WorkflowDefinitionListWidget,
)
from codex_bridge.console.workflow_graph_navigation import (
    DEFAULT_WORKFLOW_GRAPH_GRID_SPACING,
    WORKFLOW_GRAPH_GRID_SPACING_KEY,
    WORKFLOW_GRAPH_GRID_SPACINGS,
    WORKFLOW_GRAPH_GRID_VISIBLE_KEY,
    WORKFLOW_GRAPH_NAVIGATION_MODE_KEY,
    WORKFLOW_GRAPH_SNAP_ENABLED_KEY,
    WorkflowGraphNavigationView,
    snap_workflow_graph_coordinate,
    workflow_graph_grid_render_spacing,
)
from codex_bridge.console.workflow_graph_widget import WorkflowExecutionGraphWidget

GraphKind = Literal["definition", "execution"]


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _render_definition_node(item: Any) -> QImage:
    bounds = item.boundingRect()
    image = QImage(
        int(bounds.width()) + 8,
        int(bounds.height()) + 8,
        QImage.Format.Format_ARGB32,
    )
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.translate(4.0, 4.0)
    item.paint(painter, QStyleOptionGraphicsItem())
    painter.end()
    return image


def _count_image_color(image: QImage, color: QColor) -> int:
    return sum(
        image.pixelColor(x, y).rgba() == color.rgba()
        for y in range(image.height())
        for x in range(image.width())
    )


def _definition_source() -> str:
    return "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: navigation, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - first: {set: {value: one}}",
            "  - second: {set: {value: two}}",
            "",
        )
    )


def _mixed_size_definition_source() -> str:
    return "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: arrange, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - choose:",
            "      switch:",
            '        - alpha: {when: "${ .route }", then: alpha}',
            '        - beta: {when: "${ .route }", then: beta}',
            "        - default: {then: gamma}",
            "  - alpha: {set: {value: 1}}",
            "  - beta: {set: {value: 2}}",
            "  - gamma: {set: {value: 3}}",
            "",
        )
    )


def _execution_snapshot(*, run_id: str = "run-one", version: int = 1) -> dict[str, Any]:
    nodes = [
        {
            "node_id": "/do/0/first",
            "operation": "set",
            "parent_scope": "/do",
            "order": 0,
            "state": "not_started",
            "completion_observed": False,
            "executions": [],
        },
        {
            "node_id": "/do/1/second",
            "operation": "set",
            "parent_scope": "/do",
            "order": 1,
            "state": "not_started",
            "completion_observed": False,
            "executions": [],
        },
    ]
    return {
        "schema_version": 1,
        "workflow_id": "workflow-one",
        "run_id": run_id,
        "workflow_status": "running",
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "latest_event_id": 0,
        "snapshot_version": f"sha256:{version:064x}",
        "truncated": False,
        "counts": {"nodes": 2, "edges": 2, "executions": 0},
        "nodes": nodes,
        "edges": [
            {"source": "@scope:/do:entry", "target": "/do/0/first", "kind": "scope_entry"},
            {"source": "/do/0/first", "target": "/do/1/second", "kind": "sequence"},
        ],
    }


def _make_widget(kind: GraphKind, settings: QSettings) -> QWidget:
    widget: QWidget
    if kind == "definition":
        definition = WorkflowDefinitionGraphWidget(navigation_settings=settings)
        assert definition.set_source(_definition_source())
        widget = definition
    else:
        execution = WorkflowExecutionGraphWidget(navigation_settings=settings)
        assert execution.set_snapshot("workflow-one", _execution_snapshot())
        widget = execution
    widget.resize(1_020, 700)
    widget.show()
    _app().processEvents()
    return widget


@pytest.mark.parametrize("kind", ("definition", "execution"))
def test_initial_graph_layout_is_grid_aligned_and_independent_of_grid_settings(
    tmp_path, kind: GraphKind
) -> None:
    _app()
    baseline = _make_widget(
        kind,
        QSettings(str(tmp_path / f"{kind}-layout-default.ini"), QSettings.Format.IniFormat),
    )
    configured_settings = QSettings(
        str(tmp_path / f"{kind}-layout-grid-settings.ini"), QSettings.Format.IniFormat
    )
    configured_settings.setValue(WORKFLOW_GRAPH_GRID_VISIBLE_KEY, True)
    configured_settings.setValue(WORKFLOW_GRAPH_GRID_SPACING_KEY, 50)
    configured_settings.setValue(WORKFLOW_GRAPH_SNAP_ENABLED_KEY, True)
    configured = _make_widget(kind, configured_settings)

    def layout_signature(widget: QWidget) -> dict[str, tuple[float, float, float, float]]:
        if isinstance(widget, WorkflowDefinitionGraphWidget):
            items = tuple(
                item
                for display_id, item in widget._display_items.items()
                if not display_id.startswith(("@scope:", "@loop:"))
            )
        else:
            assert isinstance(widget, WorkflowExecutionGraphWidget)
            items = widget.node_items.values()
        signature: dict[str, tuple[float, float, float, float]] = {}
        for item in items:
            position = item.pos()
            bounds = item.boundingRect()
            signature[str(item.data(0))] = (
                position.x(),
                position.y(),
                bounds.width(),
                bounds.height(),
            )
            assert position.x() % DEFAULT_WORKFLOW_GRAPH_GRID_SPACING == 0
            assert position.y() % DEFAULT_WORKFLOW_GRAPH_GRID_SPACING == 0
            assert bounds.width() % DEFAULT_WORKFLOW_GRAPH_GRID_SPACING == 0
            assert bounds.height() % DEFAULT_WORKFLOW_GRAPH_GRID_SPACING == 0
        return signature

    baseline_signature = layout_signature(baseline)
    configured_signature = layout_signature(configured)
    assert baseline_signature == configured_signature
    assert any(values[0] < 0 for values in baseline_signature.values())

    toolbar = baseline.graph_navigation_toolbar
    toolbar.grid_visible_action.trigger()
    toolbar.grid_spacing_actions[50].trigger()
    if kind == "definition":
        assert isinstance(baseline, WorkflowDefinitionGraphWidget)
        baseline.set_read_only(False)
        baseline.set_layout_editing_enabled(True)
        assert toolbar.snap_action is not None and toolbar.snap_action.isEnabled()
        toolbar.snap_action.trigger()
    _app().processEvents()
    assert layout_signature(baseline) == baseline_signature

    baseline.close()
    configured.close()


def test_definition_first_small_drag_does_not_correct_initial_layout_offset(tmp_path) -> None:
    _app()
    settings = QSettings(
        str(tmp_path / "definition-first-grid-drag.ini"), QSettings.Format.IniFormat
    )
    settings.setValue(WORKFLOW_GRAPH_SNAP_ENABLED_KEY, True)
    widget = _make_widget("definition", settings)
    assert isinstance(widget, WorkflowDefinitionGraphWidget)
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    item = widget.node_items["/do/0/first"]
    before = QPointF(item.pos())
    assert before.x() % DEFAULT_WORKFLOW_GRAPH_GRID_SPACING == 0
    assert before.y() % DEFAULT_WORKFLOW_GRAPH_GRID_SPACING == 0
    _select_node(widget, "definition", "/do/0/first")

    widget._apply_layout_preview_delta(
        {"/do/0/first": before},
        "/do/0/first",
        QPointF(3.0, -4.0),
        temporary_snap_disable=False,
    )

    assert item.pos() == before
    assert not widget._layout_preview_positions
    assert not widget._layout_preview_changed
    widget.close()


def _make_arrangement_widget(tmp_path, settings_name: str) -> WorkflowDefinitionGraphWidget:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / f"{settings_name}.ini"), QSettings.Format.IniFormat
        ),
        presentation_mode="v2",
    )
    assert widget.set_source(_mixed_size_definition_source())
    widget.resize(1_020, 700)
    widget.show()
    widget.set_read_only(False)
    widget.set_edit_controls_expanded(True)
    snap_action = widget.graph_navigation_toolbar.snap_action
    assert snap_action is not None and snap_action.isEnabled()
    snap_action.trigger()
    assert snap_action.isChecked()
    _app().processEvents()
    return widget


def _select_layout_group(widget: WorkflowDefinitionGraphWidget, pointers: tuple[str, ...]) -> None:
    assert widget._replace_node_selection(set(pointers))
    assert widget._selected_node_pointers == set(pointers)


def _move_layout_preview(
    widget: WorkflowDefinitionGraphWidget, pointers: tuple[str, ...], delta: QPointF
) -> tuple[dict[str, QPointF], dict[str, QPointF]]:
    _select_layout_group(widget, pointers)
    start_positions = widget._movable_selected_positions()
    before_states = widget._capture_layout_preview_states(start_positions)
    assert set(start_positions).issubset(before_states)
    widget._apply_layout_preview_delta(
        start_positions,
        (widget.current_scope_pointer, pointers[0]),
        delta,
        temporary_snap_disable=True,
    )
    widget._finish_layout_preview(before_states)
    return (
        {
            pointer: QPointF(before_states[(widget.current_scope_pointer, pointer)].position)
            for pointer in pointers
        },
        {pointer: QPointF(widget.node_items[pointer].pos()) for pointer in pointers},
    )


def _place_layout_nodes(
    widget: WorkflowDefinitionGraphWidget, positions: dict[str, tuple[float, float]]
) -> None:
    for pointer, (x, y) in positions.items():
        widget.node_items[pointer].setPos(QPointF(x, y))
    widget._refresh_layout_preview_geometry()
    widget._sync_layout_arrangement_controls()


def _select_node(widget: QWidget, kind: GraphKind, node_id: str) -> None:
    if kind == "definition":
        assert isinstance(widget, WorkflowDefinitionGraphWidget)
        assert widget.select_node(node_id)
    else:
        assert isinstance(widget, WorkflowExecutionGraphWidget)
        widget.select_node(node_id)


def _click_definition_node(
    widget: WorkflowDefinitionGraphWidget,
    node_id: str,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    item = widget.node_items[node_id]
    position = widget.graph_view.mapFromScene(item.sceneBoundingRect().center())
    QTest.mouseClick(
        widget.graph_view.viewport(),
        Qt.MouseButton.LeftButton,
        modifiers,
        position,
    )
    _app().processEvents()


def _drag_graph_view(
    view: WorkflowGraphNavigationView,
    start: QPoint,
    end: QPoint,
    *,
    press_modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    move_modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, press_modifiers, start)
    _send_left_drag_move(view, end, move_modifiers)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    _app().processEvents()


def _send_left_drag_move(
    view: WorkflowGraphNavigationView,
    position: QPoint,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    move_event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(position),
        QPointF(view.viewport().mapToGlobal(position)),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        modifiers,
    )
    QApplication.sendEvent(view.viewport(), move_event)


def _node_position(widget: QWidget, kind: GraphKind, node_id: str) -> QPoint:
    if kind == "definition":
        assert isinstance(widget, WorkflowDefinitionGraphWidget)
        item = widget.node_items[node_id]
    else:
        assert isinstance(widget, WorkflowExecutionGraphWidget)
        item = widget._node_items[node_id]
    return widget.graph_view.mapFromScene(item.sceneBoundingRect().center())


def _send_wheel(
    view: Any,
    position: QPoint,
    delta: int,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    event = QWheelEvent(
        QPointF(position),
        QPointF(view.viewport().mapToGlobal(position)),
        QPoint(0, 0),
        QPoint(0, delta),
        Qt.MouseButton.NoButton,
        modifiers,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(view.viewport(), event)


def _expand_scene_for_scroll(widget: QWidget) -> None:
    view = widget.graph_view
    view.scene().setSceneRect(QRectF(-1_500.0, -1_500.0, 3_000.0, 3_000.0))
    view.reset_transform_to(1.0, user_adjusted=False)
    view.centerOn(0.0, 0.0)
    _app().processEvents()


@pytest.mark.parametrize("kind", ("definition", "execution"))
def test_graph_navigation_mode_persists_and_fit_selection_tracks_graph_selection(
    tmp_path, kind: GraphKind
) -> None:
    _app()
    settings_path = tmp_path / f"{kind}-settings.ini"
    settings = QSettings(str(settings_path), QSettings.Format.IniFormat)
    widget = _make_widget(kind, settings)
    toolbar = widget.graph_navigation_toolbar
    view = widget.graph_view

    assert toolbar.mode_buttons["select"].isChecked()
    assert not toolbar.fit_selection_button.isEnabled()
    toolbar.mode_buttons["scroll"].click()
    assert view.navigation_mode == "scroll"
    assert toolbar.mode_buttons["scroll"].isChecked()
    assert settings.value(WORKFLOW_GRAPH_NAVIGATION_MODE_KEY) == "scroll"

    _select_node(widget, kind, "/do/0/first")
    assert toolbar.fit_selection_button.isEnabled()
    selected_bounds = view.selection_bounds()
    assert selected_bounds is not None
    toolbar.fit_selection_button.click()
    _app().processEvents()
    assert view.navigation_mode == "scroll"
    assert view.zoom_level > 0
    toolbar.fit_all_button.click()
    assert not view._user_adjusted_view
    fitted_graph = view.mapFromScene(view.scene().itemsBoundingRect()).boundingRect()
    assert view.viewport().rect().adjusted(-2, -2, 2, 2).contains(fitted_graph)

    widget.close()
    settings.sync()
    restored = _make_widget(kind, QSettings(str(settings_path), QSettings.Format.IniFormat))
    assert restored.graph_view.navigation_mode == "scroll"
    assert restored.graph_navigation_toolbar.mode_buttons["scroll"].isChecked()
    restored.close()


@pytest.mark.parametrize("kind", ("definition", "execution"))
@pytest.mark.parametrize("mode", ("select", "hand", "scroll"))
def test_ctrl_wheel_zoom_is_cursor_anchored_in_every_mode(
    tmp_path, kind: GraphKind, mode: str
) -> None:
    _app()
    widget = _make_widget(
        kind, QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    )
    view = widget.graph_view
    view.set_navigation_mode(mode)
    _expand_scene_for_scroll(widget)
    position = QPoint(view.viewport().width() * 2 // 3, view.viewport().height() // 2)
    before_anchor = view.mapToScene(position)
    _send_wheel(view, position, 120, Qt.KeyboardModifier.ControlModifier)
    _app().processEvents()

    after_anchor = view.mapToScene(position)
    assert view.zoom_level == pytest.approx(1.15, rel=0.01)
    assert abs(after_anchor.x() - before_anchor.x()) <= 2.0
    assert abs(after_anchor.y() - before_anchor.y()) <= 2.0
    assert widget.graph_navigation_toolbar.zoom_label.text() == "115%"
    widget.close()


@pytest.mark.parametrize("kind", ("definition", "execution"))
@pytest.mark.parametrize("mode", ("select", "hand"))
def test_select_and_hand_modes_keep_regular_wheel_zoom(
    tmp_path, kind: GraphKind, mode: str
) -> None:
    _app()
    widget = _make_widget(
        kind, QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    )
    view = widget.graph_view
    view.set_navigation_mode(mode)
    _expand_scene_for_scroll(widget)
    before = view.zoom_level

    _send_wheel(view, view.viewport().rect().center(), 120)

    assert view.zoom_level > before
    assert widget.graph_navigation_toolbar.zoom_label.text() != "100%"
    widget.close()


@pytest.mark.parametrize("kind", ("definition", "execution"))
def test_scroll_mode_wheel_scrolls_vertically_and_shift_wheel_horizontally(
    tmp_path, kind: GraphKind
) -> None:
    _app()
    widget = _make_widget(
        kind, QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    )
    view = widget.graph_view
    view.set_navigation_mode("scroll")
    _expand_scene_for_scroll(widget)
    position = view.viewport().rect().center()
    vertical_before = view.verticalScrollBar().value()
    horizontal_before = view.horizontalScrollBar().value()
    zoom_before = view.zoom_level

    _send_wheel(view, position, -120)
    vertical_after = view.verticalScrollBar().value()
    _send_wheel(view, position, -120, Qt.KeyboardModifier.ShiftModifier)
    horizontal_after = view.horizontalScrollBar().value()

    assert vertical_after != vertical_before
    assert horizontal_after != horizontal_before
    assert view.zoom_level == zoom_before
    widget.close()


@pytest.mark.parametrize("kind", ("definition", "execution"))
def test_select_mode_clicks_edge_and_hand_click_keeps_edge_selection(
    tmp_path, kind: GraphKind
) -> None:
    _app()
    widget = _make_widget(
        kind, QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    )
    view = widget.graph_view
    edge_items = [item for item in widget._edge_items if item.data(8) is not None]
    assert edge_items
    edge_item = edge_items[-1]
    identity = edge_item.data(8)
    point = edge_item.path().pointAtPercent(0.5)
    position = view.mapFromScene(point)
    view.set_navigation_mode("select")
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=position)
    _app().processEvents()

    assert widget._selected_edge == identity
    assert widget.graph_navigation_toolbar.fit_selection_button.isEnabled()
    view.set_navigation_mode("hand")
    QTest.mouseClick(
        view.viewport(),
        Qt.MouseButton.LeftButton,
        pos=view.viewport().rect().topLeft() + QPoint(5, 5),
    )
    assert widget._selected_edge == identity
    widget.close()


@pytest.mark.parametrize("kind", ("definition", "execution"))
@pytest.mark.parametrize("mode", ("select", "hand", "scroll"))
@pytest.mark.parametrize("gesture", ("space-left", "middle"))
def test_temporary_pan_works_in_every_mode_and_keeps_selection(
    tmp_path, kind: GraphKind, mode: str, gesture: str
) -> None:
    _app()
    widget = _make_widget(
        kind, QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    )
    view = widget.graph_view
    _expand_scene_for_scroll(widget)
    _select_node(widget, kind, "/do/0/first")
    view.set_navigation_mode(mode)
    center = view.viewport().rect().center()
    before = view.mapToScene(center)

    if gesture == "space-left":
        QTest.keyPress(view, Qt.Key.Key_Space)
        button = Qt.MouseButton.LeftButton
    else:
        button = Qt.MouseButton.MiddleButton
    QTest.mousePress(view.viewport(), button, pos=center)
    QTest.mouseMove(view.viewport(), center + QPoint(72, 48), delay=10)
    QTest.mouseRelease(view.viewport(), button, pos=center + QPoint(72, 48))
    if gesture == "space-left":
        QTest.keyRelease(view, Qt.Key.Key_Space)
    _app().processEvents()

    after = view.mapToScene(view.viewport().rect().center())
    assert (after - before).manhattanLength() > 10.0
    assert view.selection_bounds() is not None
    if kind == "definition":
        assert isinstance(widget, WorkflowDefinitionGraphWidget)
        assert widget._selected_pointer == "/do/0/first"
    else:
        assert isinstance(widget, WorkflowExecutionGraphWidget)
        assert widget._selected_node_id == "/do/0/first"
    widget.close()


@pytest.mark.parametrize("kind", ("definition", "execution"))
def test_hand_click_does_not_change_selection_but_select_mode_does(
    tmp_path, kind: GraphKind
) -> None:
    _app()
    widget = _make_widget(
        kind, QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    )
    view = widget.graph_view
    _select_node(widget, kind, "/do/0/first")
    view.set_navigation_mode("hand")
    QTest.mouseClick(
        view.viewport(), Qt.MouseButton.LeftButton, pos=_node_position(widget, kind, "/do/1/second")
    )
    _app().processEvents()
    if kind == "definition":
        assert isinstance(widget, WorkflowDefinitionGraphWidget)
        assert widget._selected_pointer == "/do/0/first"
    else:
        assert isinstance(widget, WorkflowExecutionGraphWidget)
        assert widget._selected_node_id == "/do/0/first"

    view.set_navigation_mode("select")
    QTest.mouseClick(
        view.viewport(), Qt.MouseButton.LeftButton, pos=_node_position(widget, kind, "/do/1/second")
    )
    _app().processEvents()
    if kind == "definition":
        assert isinstance(widget, WorkflowDefinitionGraphWidget)
        assert widget._selected_pointer == "/do/1/second"
    else:
        assert isinstance(widget, WorkflowExecutionGraphWidget)
        assert widget._selected_node_id == "/do/1/second"
    widget.close()


def test_space_and_escape_shortcuts_stay_scoped_to_graph_view(tmp_path) -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    )
    assert widget.set_source(_definition_source())
    widget.set_read_only(False)
    widget.show()
    _app().processEvents()
    assert widget.select_node("/do/0/first")
    editor = widget.property_editor
    editor.setReadOnly(False)
    editor.setFocus()
    QTest.keyClick(editor, Qt.Key.Key_Space)
    QTest.keyClick(editor, Qt.Key.Key_Escape)

    assert editor.toPlainText().startswith(" ")
    assert not widget.graph_view._space_pressed
    assert widget._selected_pointer == "/do/0/first"
    widget.close()


def test_execution_same_run_update_keeps_manual_zoom_selection_and_new_run_refits(tmp_path) -> None:
    _app()
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    widget = WorkflowExecutionGraphWidget(navigation_settings=settings)
    widget.resize(1_020, 700)
    widget.show()
    assert widget.set_snapshot("workflow-one", _execution_snapshot())
    _app().processEvents()
    view = widget.graph_view
    _expand_scene_for_scroll(widget)
    view.zoom_by(1.4)
    widget.select_node("/do/0/first")
    transform = view.transform()
    horizontal = view.horizontalScrollBar().value()
    vertical = view.verticalScrollBar().value()

    assert widget.set_snapshot("workflow-one", _execution_snapshot(version=2))
    assert view.transform() == transform
    assert view.horizontalScrollBar().value() == horizontal
    assert view.verticalScrollBar().value() == vertical
    assert widget._selected_node_id == "/do/0/first"

    assert widget.set_snapshot("workflow-one", _execution_snapshot(run_id="run-two", version=3))
    assert widget._selected_node_id is None
    assert not view._user_adjusted_view
    widget.close()


@pytest.mark.parametrize("kind", ("definition", "execution"))
def test_graph_grid_defaults_persist_and_restore_without_execution_snap_control(
    tmp_path, kind: GraphKind
) -> None:
    _app()
    settings_path = tmp_path / f"{kind}-grid-settings.ini"
    settings = QSettings(str(settings_path), QSettings.Format.IniFormat)
    widget = _make_widget(kind, settings)
    toolbar = widget.graph_navigation_toolbar
    view = widget.graph_view

    assert not view.grid_visible
    assert view.grid_spacing == DEFAULT_WORKFLOW_GRAPH_GRID_SPACING
    assert not view.snap_enabled
    assert not toolbar.grid_visible_action.isChecked()
    assert tuple(toolbar.grid_spacing_actions) == WORKFLOW_GRAPH_GRID_SPACINGS
    assert toolbar.grid_spacing_actions[DEFAULT_WORKFLOW_GRAPH_GRID_SPACING].isChecked()
    assert (toolbar.snap_action is not None) is (kind == "definition")
    if kind == "definition":
        assert toolbar.snap_action is not None
        assert not toolbar.snap_action.isEnabled()
        widget.set_read_only(False)
        widget.set_layout_editing_enabled(True)
        assert toolbar.snap_action.isEnabled()
        toolbar.snap_action.trigger()
        assert view.snap_enabled
        assert not view.grid_visible
        assert snap_workflow_graph_coordinate(26.0, view.grid_spacing) == 20.0
        assert settings.value(WORKFLOW_GRAPH_SNAP_ENABLED_KEY, type=bool)
    else:
        assert toolbar.snap_action is None
        assert not hasattr(widget, "layout_arrangement_button")

    toolbar.grid_visible_action.trigger()
    toolbar.grid_spacing_actions[50].trigger()
    assert view.grid_visible
    assert view.grid_spacing == 50
    assert settings.value(WORKFLOW_GRAPH_GRID_VISIBLE_KEY, type=bool)
    assert settings.value(WORKFLOW_GRAPH_GRID_SPACING_KEY, type=int) == 50
    widget.close()

    restored_settings = QSettings(str(settings_path), QSettings.Format.IniFormat)
    restored = _make_widget(kind, restored_settings)
    assert restored.graph_view.grid_visible
    assert restored.graph_view.grid_spacing == 50
    assert restored.graph_view.snap_enabled is (kind == "definition")
    assert (restored.graph_navigation_toolbar.snap_action is not None) is (kind == "definition")
    restored.close()


@pytest.mark.parametrize("kind", ("definition", "execution"))
def test_grid_settings_do_not_change_scene_items_bounds_selection_or_zoom(
    tmp_path, kind: GraphKind
) -> None:
    _app()
    widget = _make_widget(
        kind, QSettings(str(tmp_path / f"{kind}-grid-invariants.ini"), QSettings.Format.IniFormat)
    )
    _select_node(widget, kind, "/do/0/first")
    view = widget.graph_view
    scene = view.scene()
    assert scene is not None
    view.zoom_by(1.25)
    toolbar = widget.graph_navigation_toolbar
    if kind == "definition":
        assert toolbar.snap_action is not None
        widget.set_read_only(False)
        widget.set_layout_editing_enabled(True)
    item_count = len(scene.items())
    scene_rect = scene.sceneRect()
    scene_bounds = scene.itemsBoundingRect()
    selection_bounds = view.selection_bounds()
    zoom_level = view.zoom_level
    horizontal_scroll = view.horizontalScrollBar().value()
    vertical_scroll = view.verticalScrollBar().value()

    toolbar.grid_visible_action.trigger()
    toolbar.grid_spacing_actions[10].trigger()
    if kind == "definition":
        assert toolbar.snap_action is not None
        toolbar.snap_action.trigger()
    _app().processEvents()

    assert len(scene.items()) == item_count
    assert scene.sceneRect() == scene_rect
    assert scene.itemsBoundingRect() == scene_bounds
    assert view.selection_bounds() == selection_bounds
    assert view.zoom_level == zoom_level
    assert view.horizontalScrollBar().value() == horizontal_scroll
    assert view.verticalScrollBar().value() == vertical_scroll
    assert view.grid_visible and view.grid_spacing == 10
    if kind == "definition":
        assert isinstance(widget, WorkflowDefinitionGraphWidget)
        assert widget._selected_pointer == "/do/0/first"
    else:
        assert isinstance(widget, WorkflowExecutionGraphWidget)
        assert widget._selected_node_id == "/do/0/first"
    widget.close()


@pytest.mark.parametrize(
    ("coordinate", "spacing", "expected"),
    ((26.0, 10, 30.0), (-26.0, 10, -30.0), (31.0, 20, 40.0), (-31.0, 20, -40.0)),
)
def test_snap_coordinate_is_pure_and_handles_negative_scene_units(
    coordinate: float, spacing: int, expected: float
) -> None:
    assert snap_workflow_graph_coordinate(coordinate, spacing) == expected
    assert snap_workflow_graph_coordinate(coordinate, 15) == coordinate


def test_grid_render_spacing_thins_only_drawing_interval() -> None:
    assert workflow_graph_grid_render_spacing(10, 1.0) == 10
    assert workflow_graph_grid_render_spacing(10, 0.25) == 40
    assert workflow_graph_grid_render_spacing(20, 0.1) == 100
    assert WORKFLOW_GRAPH_GRID_SPACINGS == (10, 20, 50, 100)


@pytest.mark.parametrize("kind", ("definition", "execution"))
def test_grid_settings_remain_compact_on_small_graph_widget(tmp_path, kind: GraphKind) -> None:
    _app()
    widget = _make_widget(
        kind, QSettings(str(tmp_path / f"{kind}-small-grid.ini"), QSettings.Format.IniFormat)
    )
    widget.resize(620, 440)
    _app().processEvents()
    toolbar = widget.graph_navigation_toolbar

    assert toolbar.grid_button.isVisible()
    assert toolbar.grid_button.width() <= 40
    assert toolbar.grid_button.menu() is toolbar.grid_menu
    assert widget.graph_view.isVisible()
    widget.close()


@pytest.mark.parametrize("dark_theme", (False, True))
def test_grid_background_draws_on_negative_scene_coordinates_for_both_themes(
    dark_theme: bool,
) -> None:
    _app()
    scene = QGraphicsScene()
    scene.setSceneRect(QRectF(-1_000.0, -1_000.0, 2_000.0, 2_000.0))
    view = WorkflowGraphNavigationView(scene, minimum_zoom=0.05, maximum_zoom=8.0)
    view.resize(340, 300)
    palette = QPalette()
    if dark_theme:
        palette.setColor(QPalette.ColorRole.Base, QColor("#202020"))
        palette.setColor(QPalette.ColorRole.Window, QColor("#202020"))
        palette.setColor(QPalette.ColorRole.Mid, QColor("#e0e0e0"))
    else:
        palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
        palette.setColor(QPalette.ColorRole.Window, QColor("#ffffff"))
        palette.setColor(QPalette.ColorRole.Mid, QColor("#404040"))
    view.setPalette(palette)
    view.set_grid_spacing(20)
    view.set_grid_visible(True)
    view.show()
    view.reset_transform_to(1.0, user_adjusted=False)
    view.centerOn(0.0, 0.0)
    _app().processEvents()

    image = view.viewport().grab().toImage()
    line_point = view.mapFromScene(QPointF(-20.0, 5.0))
    gap_point = view.mapFromScene(QPointF(-10.0, 5.0))
    line_color = image.pixelColor(line_point)
    gap_color = image.pixelColor(gap_point)
    assert line_color != gap_color
    assert (line_color.red() > gap_color.red()) is dark_theme

    view.reset_transform_to(0.25, user_adjusted=True)
    view.centerOn(50.0, -35.0)
    _app().processEvents()
    zoomed_image = view.viewport().grab().toImage()
    zoomed_line = zoomed_image.pixelColor(view.mapFromScene(QPointF(-40.0, 5.0)))
    zoomed_gap = zoomed_image.pixelColor(view.mapFromScene(QPointF(-20.0, 5.0)))
    assert zoomed_line != zoomed_gap
    assert scene.items() == []
    view.close()


def test_definition_ctrl_click_adds_and_removes_nodes_and_restores_single_editing(
    tmp_path,
) -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / "definition-multiselect.ini"), QSettings.Format.IniFormat
        )
    )
    assert widget.set_source(_definition_source())
    widget.resize(1_020, 700)
    widget.show()
    widget.set_read_only(False)
    _app().processEvents()

    _click_definition_node(widget, "/do/0/first")
    assert widget._selected_pointer == "/do/0/first"
    assert not widget.property_editor.isReadOnly()
    _click_definition_node(widget, "/do/1/second", Qt.KeyboardModifier.ControlModifier)
    assert widget._selected_pointer is None
    assert widget._selected_node_pointers == {"/do/0/first", "/do/1/second"}
    assert len(widget.graph_scene.selectedItems()) == 2
    assert widget.property_editor.isReadOnly()
    assert not widget.apply_button.isEnabled()
    assert not widget.shape_preset_combo.isEnabled()
    assert not widget.open_child_scope_button.isEnabled()
    assert widget.graph_navigation_toolbar.fit_selection_button.isEnabled()

    _click_definition_node(widget, "/do/0/first", Qt.KeyboardModifier.ControlModifier)
    assert widget._selected_node_pointers == {"/do/1/second"}
    assert widget._selected_pointer == "/do/1/second"
    assert not widget.property_editor.isReadOnly()

    edge_item = next(item for item in widget._edge_items if item.data(0) == "sequence")
    edge_selection = edge_item.data(8)
    edge_position = widget.graph_view.mapFromScene(edge_item.path().pointAtPercent(0.5))
    QTest.mouseClick(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=edge_position)
    _app().processEvents()
    assert widget._selected_edge == edge_selection
    assert not widget.graph_scene.selectedItems()
    _click_definition_node(widget, "/do/0/first", Qt.KeyboardModifier.ControlModifier)
    assert widget._selected_edge is None
    assert widget._selected_node_pointers == {"/do/0/first"}
    QTest.keyClick(widget.graph_view, Qt.Key.Key_Escape)
    _app().processEvents()
    assert not widget.graph_scene.selectedItems()
    assert widget._selected_node_pointers == set()
    assert widget._selected_pointer is None
    assert widget.property_editor.isReadOnly()
    widget.close()


@pytest.mark.parametrize("scheme", ("light", "dark"))
def test_definition_single_and_multi_selection_frames_are_clear_and_distinct_from_edge_endpoints(
    tmp_path, scheme: str
) -> None:
    application = _app()
    original_palette = application.palette()
    application.setPalette(theme_for_scheme(scheme).make_palette())
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / f"selection-frame-{scheme}.ini"), QSettings.Format.IniFormat
        )
    )
    try:
        assert widget.set_source(_definition_source())
        widget.resize(1_020, 700)
        widget.show()
        widget.set_read_only(False)
        application.processEvents()
        first = widget.node_items["/do/0/first"]
        second = widget.node_items["/do/1/second"]

        _click_definition_node(widget, "/do/0/first")
        palette = application.palette()
        selected_color = palette.color(QPalette.ColorRole.LinkVisited)
        endpoint_color = palette.color(QPalette.ColorRole.Highlight)
        single_selected_pixels = _count_image_color(_render_definition_node(first), selected_color)
        assert single_selected_pixels > 0

        _click_definition_node(widget, "/do/1/second", Qt.KeyboardModifier.ControlModifier)
        multi_selected_pixels = _count_image_color(_render_definition_node(second), selected_color)
        assert multi_selected_pixels > 0

        edge_item = next(item for item in widget._edge_items if item.data(0) == "sequence")
        assert widget.select_edge(edge_item.data(8))
        endpoint_pixels = _count_image_color(_render_definition_node(first), endpoint_color)
        assert endpoint_pixels > 0
        assert _count_image_color(_render_definition_node(first), selected_color) == 0
        assert single_selected_pixels > endpoint_pixels * 1.5
    finally:
        widget.close()
        application.setPalette(original_palette)


def test_definition_empty_drag_selects_movable_nodes_as_a_range(tmp_path) -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / "definition-range.ini"), QSettings.Format.IniFormat
        )
    )
    assert widget.set_source(_definition_source())
    widget.resize(1_020, 700)
    widget.show()
    _app().processEvents()
    view = widget.graph_view
    assert widget.select_node("/do/0/first")
    second_rect = widget.node_items["/do/1/second"].sceneBoundingRect()
    start = view.mapFromScene(second_rect.topLeft() - QPointF(18.0, 18.0))
    end = view.mapFromScene(second_rect.bottomRight() + QPointF(18.0, 18.0))

    _drag_graph_view(
        view,
        start,
        end,
        press_modifiers=Qt.KeyboardModifier.ControlModifier,
    )

    assert widget._selected_node_pointers == {"/do/0/first", "/do/1/second"}
    assert len(view.scene().selectedItems()) == 2
    assert widget._selected_pointer is None
    assert widget.property_editor.isReadOnly()
    widget.close()


def test_definition_group_move_keeps_relative_positions_and_updates_edge_references(
    tmp_path,
) -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / "definition-move.ini"), QSettings.Format.IniFormat
        )
    )
    source = _definition_source()
    assert widget.set_source(source)
    widget.resize(1_020, 700)
    widget.show()
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    _app().processEvents()
    _click_definition_node(widget, "/do/0/first")
    _click_definition_node(widget, "/do/1/second", Qt.KeyboardModifier.ControlModifier)
    first = widget.node_items["/do/0/first"]
    second = widget.node_items["/do/1/second"]
    first_before = first.pos()
    second_before = second.pos()
    relative_before = second_before - first_before
    edge_index = next(
        index
        for index, edge in enumerate(widget.model.edges)
        if edge.source == "/do/0/first" and edge.target == "/do/1/second"
    )
    edge_item = next(item for item in widget._edge_items if item.data(7) == edge_index)
    arrow_item = widget._edge_arrow_items[edge_index]
    edge_start_before = QPointF(edge_item.data(4))
    edge_end_before = QPointF(edge_item.data(5))
    arrow_start_before = arrow_item.path().elementAt(0)
    start = widget.graph_view.mapFromScene(first.sceneBoundingRect().center())
    end = start + QPoint(54, 34)
    expected_delta = widget.graph_view.mapToScene(end) - widget.graph_view.mapToScene(start)

    _drag_graph_view(widget.graph_view, start, end)

    assert (first.pos() - first_before).manhattanLength() == pytest.approx(
        expected_delta.manhattanLength(), abs=0.1
    )
    assert (second.pos() - second_before).manhattanLength() == pytest.approx(
        expected_delta.manhattanLength(), abs=0.1
    )
    assert (second.pos() - first.pos()).manhattanLength() == pytest.approx(
        relative_before.manhattanLength(), abs=0.1
    )
    actual_delta = first.pos() - first_before
    assert (QPointF(edge_item.data(4)) - edge_start_before).manhattanLength() == pytest.approx(
        actual_delta.manhattanLength(), abs=0.1
    )
    assert (QPointF(edge_item.data(5)) - edge_end_before).manhattanLength() == pytest.approx(
        actual_delta.manhattanLength(), abs=0.1
    )
    arrow_start_after = arrow_item.path().elementAt(0)
    expected_arrow_start = QPointF(arrow_start_before.x, arrow_start_before.y) + actual_delta
    assert arrow_start_after.x == pytest.approx(expected_arrow_start.x(), abs=0.1)
    assert arrow_start_after.y == pytest.approx(expected_arrow_start.y(), abs=0.1)
    assert edge_item.scene() is widget.graph_scene
    assert arrow_item.scene() is widget.graph_scene
    assert widget.model.source_yaml == source
    assert "session-only preview" in widget.status_label.text()
    assert widget._selected_node_pointers == {"/do/0/first", "/do/1/second"}
    widget.close()


def test_layout_history_groups_multiple_drag_moves_and_preserves_current_selection(
    tmp_path,
) -> None:
    widget = _make_arrangement_widget(tmp_path, "layout-history-group-drag")
    pointers = ("/do/0/choose", "/do/1/alpha")
    _select_layout_group(widget, pointers)
    before = {pointer: QPointF(widget.node_items[pointer].pos()) for pointer in pointers}
    endpoint_ids = ("@scope:/do:entry", "@scope:/do:exit")
    endpoint_layout_ids = {
        (widget.current_scope_pointer, display_id) for display_id in endpoint_ids
    }
    endpoints_before = {
        display_id: QPointF(widget._visible_items[display_id].pos()) for display_id in endpoint_ids
    }
    edge_index = next(
        index
        for index, edge in enumerate(widget.model.edges)
        if edge.source == pointers[0] and edge.target == pointers[1]
    )
    edge = next(item for item in widget._edge_items if item.data(7) == edge_index)
    route_before = tuple(edge.data(6))
    view = widget.graph_view
    start = view.mapFromScene(widget.node_items[pointers[0]].sceneBoundingRect().center())
    positions = (start + QPoint(34, 18), start + QPoint(53, 32), start + QPoint(72, 44))

    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    for position in positions:
        _send_left_drag_move(view, position)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=positions[-1])
    _app().processEvents()

    after = {pointer: QPointF(widget.node_items[pointer].pos()) for pointer in pointers}
    route_after = tuple(edge.data(6))
    assert after != before
    assert route_after != route_before
    assert len(widget._layout_undo_stack) == 1
    assert not widget._layout_redo_stack
    scoped_pointers = {(widget.current_scope_pointer, pointer) for pointer in pointers}
    assert scoped_pointers.issubset(widget._layout_preview_positions)
    assert endpoint_layout_ids.issubset(widget._layout_preview_positions)
    endpoints_after = {
        display_id: QPointF(widget._visible_items[display_id].pos()) for display_id in endpoint_ids
    }

    _select_layout_group(widget, ("/do/2/beta",))
    selected = set(widget._selected_node_pointers)
    assert widget.undo_layout_preview()
    assert {pointer: widget.node_items[pointer].pos() for pointer in pointers} == before
    assert tuple(edge.data(6)) == route_before
    assert widget._selected_node_pointers == selected
    assert not scoped_pointers.intersection(widget._layout_preview_positions)
    assert not endpoint_layout_ids.intersection(widget._layout_preview_positions)
    assert {
        display_id: widget._visible_items[display_id].pos() for display_id in endpoint_ids
    } == endpoints_before

    assert widget.redo_layout_preview()
    assert {pointer: widget.node_items[pointer].pos() for pointer in pointers} == after
    assert tuple(edge.data(6)) == route_after
    assert scoped_pointers.issubset(widget._layout_preview_positions)
    assert endpoint_layout_ids.issubset(widget._layout_preview_positions)
    assert {
        display_id: widget._visible_items[display_id].pos() for display_id in endpoint_ids
    } == endpoints_after
    widget.close()


def test_layout_history_discards_drag_that_returns_to_its_start_positions(tmp_path) -> None:
    widget = _make_arrangement_widget(tmp_path, "layout-history-return-to-start")
    pointer = "/do/0/choose"
    _select_layout_group(widget, (pointer,))
    item = widget.node_items[pointer]
    before = QPointF(item.pos())
    view = widget.graph_view
    start = view.mapFromScene(item.sceneBoundingRect().center())
    moved = start + QPoint(72, 44)

    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    _send_left_drag_move(view, moved)
    assert view._node_move_press_scene is not None
    return_to_start = view.mapFromScene(view._node_move_press_scene)
    _send_left_drag_move(view, return_to_start)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=return_to_start)
    _app().processEvents()

    assert item.pos() == before
    assert (widget.current_scope_pointer, pointer) not in widget._layout_preview_positions
    assert not widget._layout_undo_stack
    assert not widget._layout_redo_stack
    widget.close()


def test_layout_history_undoes_and_redoes_alignment_and_distribution(tmp_path) -> None:
    widget = _make_arrangement_widget(tmp_path, "layout-history-alignment")
    aligned_pointers = ("/do/0/choose", "/do/1/alpha")
    _select_layout_group(widget, aligned_pointers)
    before_alignment = {
        pointer: QPointF(widget.node_items[pointer].pos()) for pointer in aligned_pointers
    }

    assert widget._apply_layout_arrangement("align_left")
    after_alignment = {
        pointer: QPointF(widget.node_items[pointer].pos()) for pointer in aligned_pointers
    }
    assert after_alignment != before_alignment
    assert len(widget._layout_undo_stack) == 1
    assert widget.undo_layout_preview()
    assert {pointer: widget.node_items[pointer].pos() for pointer in aligned_pointers} == (
        before_alignment
    )
    assert not {
        (widget.current_scope_pointer, pointer) for pointer in aligned_pointers
    }.intersection(widget._layout_preview_positions)
    assert widget.redo_layout_preview()
    assert {pointer: widget.node_items[pointer].pos() for pointer in aligned_pointers} == (
        after_alignment
    )

    distribution_pointers = ("/do/1/alpha", "/do/2/beta", "/do/3/gamma")
    _place_layout_nodes(
        widget,
        {
            distribution_pointers[0]: (-300.0, 300.0),
            distribution_pointers[1]: (20.0, 300.0),
            distribution_pointers[2]: (500.0, 300.0),
        },
    )
    for pointer in distribution_pointers:
        identity = (widget.current_scope_pointer, pointer)
        widget._layout_preview_positions[identity] = QPointF(widget.node_items[pointer].pos())
    _select_layout_group(widget, distribution_pointers)
    before_distribution = {
        pointer: QPointF(widget.node_items[pointer].pos()) for pointer in distribution_pointers
    }

    assert widget._apply_layout_arrangement("distribute_horizontal")
    after_distribution = {
        pointer: QPointF(widget.node_items[pointer].pos()) for pointer in distribution_pointers
    }
    assert after_distribution != before_distribution
    assert widget.undo_layout_preview()
    assert {
        pointer: widget.node_items[pointer].pos() for pointer in distribution_pointers
    } == before_distribution
    assert all(
        (widget.current_scope_pointer, pointer) in widget._layout_preview_positions
        for pointer in distribution_pointers
    )
    assert widget.redo_layout_preview()
    assert {
        pointer: widget.node_items[pointer].pos() for pointer in distribution_pointers
    } == after_distribution
    widget.close()


def test_layout_history_skips_noop_alignment_and_clears_redo_on_new_move(tmp_path) -> None:
    widget = _make_arrangement_widget(tmp_path, "layout-history-noop-branch")
    aligned_pointers = ("/do/0/choose", "/do/1/alpha")
    _select_layout_group(widget, aligned_pointers)
    positions_before = {
        pointer: QPointF(widget.node_items[pointer].pos()) for pointer in aligned_pointers
    }

    assert not widget._apply_layout_arrangement("align_horizontal_center")
    assert not widget._layout_undo_stack
    assert not widget.layout_undo_button.isEnabled()
    assert {
        pointer: widget.node_items[pointer].pos() for pointer in aligned_pointers
    } == positions_before

    pointer = "/do/0/choose"
    before, after = _move_layout_preview(widget, (pointer,), QPointF(20.0, 0.0))
    assert after[pointer] != before[pointer]
    assert widget.undo_layout_preview()
    assert widget._layout_redo_stack

    _select_layout_group(widget, aligned_pointers)
    assert not widget._apply_layout_arrangement("align_horizontal_center")
    assert widget._layout_redo_stack

    _move_layout_preview(widget, (pointer,), QPointF(0.0, 20.0))
    assert len(widget._layout_undo_stack) == 1
    assert not widget._layout_redo_stack
    assert not widget.redo_layout_preview()
    widget.close()


def test_layout_history_is_limited_to_the_latest_one_hundred_operations(tmp_path) -> None:
    widget = _make_arrangement_widget(tmp_path, "layout-history-limit")
    pointer = "/do/0/choose"
    _select_layout_group(widget, (pointer,))
    item = widget.node_items[pointer]
    initial = QPointF(item.pos())

    for _ in range(101):
        start_positions = widget._movable_selected_positions()
        before_states = widget._capture_layout_preview_states(start_positions)
        identity = (widget.current_scope_pointer, pointer)
        target = {
            identity: QPointF(
                start_positions[identity].x() + 20.0,
                start_positions[identity].y(),
            )
        }
        assert widget._apply_layout_preview_positions(target)
        widget._finish_layout_preview(before_states)

    assert len(widget._layout_undo_stack) == 100
    final = QPointF(item.pos())
    for _ in range(100):
        assert widget.undo_layout_preview()
    assert item.pos() == QPointF(initial.x() + 20.0, initial.y())
    assert len(widget._layout_redo_stack) == 100
    for _ in range(100):
        assert widget.redo_layout_preview()
    assert item.pos() == final
    widget.close()


def test_layout_history_controls_are_gated_and_edit_exit_finishes_active_drag(tmp_path) -> None:
    widget = _make_arrangement_widget(tmp_path, "layout-history-edit-gates")
    pointer = "/do/0/choose"
    _move_layout_preview(widget, (pointer,), QPointF(20.0, 0.0))
    assert widget.layout_undo_button.isEnabled()
    assert widget.layout_undo_shortcut.isEnabled()

    widget.set_layout_editing_enabled(False)
    assert widget._layout_undo_stack
    assert not widget.layout_undo_button.isEnabled()
    assert not widget.undo_layout_preview()
    widget.set_layout_editing_enabled(True)
    assert widget.layout_undo_button.isEnabled()

    widget.set_read_only(True)
    assert not widget.layout_undo_button.isEnabled()
    assert not widget.undo_layout_preview()
    widget.set_read_only(False)
    assert widget.layout_undo_button.isEnabled()

    widget._property_fragment_baseline = "baseline"
    widget.property_editor.setPlainText("changed")
    widget._update_property_controls()
    assert widget.has_unapplied_property_fragment
    assert not widget.layout_undo_button.isEnabled()
    assert not widget.undo_layout_preview()
    widget._property_fragment_baseline = widget.property_editor.toPlainText()
    widget._update_property_controls()
    assert widget.layout_undo_button.isEnabled()

    item = widget.node_items[pointer]
    view = widget.graph_view
    start = view.mapFromScene(item.sceneBoundingRect().center())
    end = start + QPoint(70, 42)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    _send_left_drag_move(view, end)
    assert view.node_move_gesture_active
    assert not widget.layout_undo_button.isEnabled()
    widget.set_layout_editing_enabled(False)
    assert not view.node_move_gesture_active
    assert len(widget._layout_undo_stack) == 2
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    widget.set_layout_editing_enabled(True)
    assert widget.layout_undo_button.isEnabled()
    assert widget.undo_layout_preview()
    widget.mark_source_stale()
    assert not widget._layout_undo_stack
    assert not widget._layout_redo_stack
    assert not widget.layout_undo_button.isEnabled()
    assert not widget.undo_layout_preview()
    widget.close()


@pytest.mark.parametrize("change", ("source", "shape", "scope"))
def test_layout_history_is_invalidated_by_source_scope_or_shape_change(
    tmp_path, change: str
) -> None:
    if change == "scope":
        source = "\n".join(
            (
                "document: {dsl: 1.0.3, namespace: codexbridge, name: history, version: 1.0.0}",
                "evaluate: {language: jq, mode: strict}",
                "do:",
                "  - loop:",
                '      for: {in: "${ .items }", each: item}',
                "      do:",
                "        - child: {set: {value: one}}",
                "  - after: {set: {value: done}}",
                "",
            )
        )
        pointer = "/do/1/after"
    else:
        source = _mixed_size_definition_source()
        pointer = "/do/0/choose"
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / f"layout-history-invalidate-{change}.ini"), QSettings.Format.IniFormat
        ),
        presentation_mode="v2",
    )
    assert widget.set_source(source)
    widget.resize(1_020, 700)
    widget.show()
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    _app().processEvents()
    _move_layout_preview(widget, (pointer,), QPointF(20.0, 0.0))
    assert widget._layout_undo_stack

    if change == "source":
        assert widget.set_source(source.replace("name: arrange", "name: arrange-updated"))
    elif change == "shape":
        widget.select_node(pointer)
        index = widget.shape_preset_combo.findData("rounded_rectangle")
        assert index >= 0
        widget._shape_preset_changed(index)
    else:
        assert widget.select_node("/do/0/loop")
        widget._open_selected_child_scope()
        assert widget.current_scope_pointer != "/do"

    assert not widget._layout_undo_stack
    assert not widget._layout_redo_stack
    assert not widget.layout_undo_button.isEnabled()
    assert not widget.undo_layout_preview()
    widget.close()


def test_layout_history_shortcuts_are_graph_focus_scoped_and_support_both_redo_keys(
    tmp_path,
) -> None:
    widget = _make_arrangement_widget(tmp_path, "layout-history-shortcuts")
    pointer = "/do/0/choose"
    before, after = _move_layout_preview(widget, (pointer,), QPointF(20.0, 0.0))
    item = widget.node_items[pointer]

    assert widget.select_node("/do/1/alpha")
    property_item = next(
        widget.property_list.item(index)
        for index in range(widget.property_list.count())
        if widget.property_list.item(index).data(Qt.ItemDataRole.UserRole) == ("set", "value")
    )
    widget.property_list.setCurrentItem(property_item)
    property_editor = widget.property_editor
    property_before = property_editor.toPlainText()
    property_editor.moveCursor(QTextCursor.MoveOperation.End)
    property_editor.insertPlainText(" ")
    assert widget.has_unapplied_property_fragment
    assert not widget.layout_undo_button.isEnabled()
    property_editor.setFocus()
    QTest.keyClick(property_editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    _app().processEvents()
    assert property_editor.toPlainText() == property_before
    assert not widget.has_unapplied_property_fragment
    assert item.pos() == after[pointer]

    widget.graph_view.setFocus()
    QTest.keyClick(widget.graph_view, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert item.pos() == before[pointer]
    QTest.keyClick(widget.graph_view, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    assert item.pos() == after[pointer]
    QTest.keyClick(widget.graph_view, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert item.pos() == before[pointer]
    QTest.keyClick(
        widget.graph_view,
        Qt.Key.Key_Z,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    assert item.pos() == after[pointer]
    widget.close()


@pytest.mark.parametrize(
    ("mode", "gesture"),
    (("select", "space-left"), ("hand", "left"), ("select", "middle")),
)
def test_definition_pan_gestures_do_not_move_selected_node_group(
    tmp_path, mode: str, gesture: str
) -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / f"pan-{mode}-{gesture}.ini"), QSettings.Format.IniFormat
        )
    )
    assert widget.set_source(_definition_source())
    widget.resize(1_020, 700)
    widget.show()
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    _app().processEvents()
    _click_definition_node(widget, "/do/0/first")
    _click_definition_node(widget, "/do/1/second", Qt.KeyboardModifier.ControlModifier)
    view = widget.graph_view
    view.set_navigation_mode(mode)
    before = {pointer: item.pos() for pointer, item in widget._node_items.items()}
    start = view.mapFromScene(widget.node_items["/do/0/first"].sceneBoundingRect().center())
    end = start + QPoint(48, 36)
    button = Qt.MouseButton.MiddleButton if gesture == "middle" else Qt.MouseButton.LeftButton

    if gesture == "space-left":
        QTest.keyPress(view, Qt.Key.Key_Space)
    QTest.mousePress(view.viewport(), button, pos=start)
    QTest.mouseMove(view.viewport(), end, delay=10)
    QTest.mouseRelease(view.viewport(), button, pos=end)
    if gesture == "space-left":
        QTest.keyRelease(view, Qt.Key.Key_Space)
    _app().processEvents()

    assert {pointer: item.pos() for pointer, item in widget._node_items.items()} == before
    assert widget._selected_node_pointers == {"/do/0/first", "/do/1/second"}
    widget.close()


def test_definition_switch_trunk_and_branch_geometry_follow_group_preview(tmp_path) -> None:
    _app()
    source = _mixed_size_definition_source()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / "definition-switch-move.ini"), QSettings.Format.IniFormat
        )
    )
    assert widget.set_source(source)
    widget.resize(1_020, 700)
    widget.show()
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    _app().processEvents()
    _click_definition_node(widget, "/do/0/choose")
    _click_definition_node(widget, "/do/1/alpha", Qt.KeyboardModifier.ControlModifier)
    assert widget._selected_node_pointers == {"/do/0/choose", "/do/1/alpha"}

    trunk = widget._switch_trunk_items["/do/0/choose"]
    split = widget._switch_split_items["/do/0/choose"]
    alpha_index = next(
        index
        for index, edge in enumerate(widget.model.edges)
        if edge.source == "/do/0/choose" and edge.label == "alpha"
    )
    beta_index = next(
        index
        for index, edge in enumerate(widget.model.edges)
        if edge.source == "/do/0/choose" and edge.label == "beta"
    )
    alpha_edge = next(item for item in widget._edge_items if item.data(7) == alpha_index)
    beta_edge = next(item for item in widget._edge_items if item.data(7) == beta_index)
    beta_target = widget.node_items[widget.model.edges[beta_index].target]
    beta_target_before = beta_target.pos()
    alpha_arrow = widget._edge_arrow_items[alpha_index]
    beta_arrow = widget._edge_arrow_items[beta_index]
    alpha_label = widget._edge_label_items[alpha_index]
    beta_before = tuple(beta_edge.data(6))
    trunk_before = tuple(trunk.data(6))
    split_before = split.sceneBoundingRect().center()
    alpha_before = tuple(alpha_edge.data(6))
    arrow_before = alpha_arrow.sceneBoundingRect().center()
    label_before = alpha_label.pos()
    start = widget.graph_view.mapFromScene(
        widget.node_items["/do/0/choose"].sceneBoundingRect().center()
    )
    end = start + QPoint(48, 36)
    delta = widget.graph_view.mapToScene(end) - widget.graph_view.mapToScene(start)

    _drag_graph_view(widget.graph_view, start, end)

    trunk_after = tuple(trunk.data(6))
    for before_point, after_point in zip(trunk_before, trunk_after, strict=True):
        assert after_point[0] == pytest.approx(before_point[0] + delta.x(), abs=0.1)
        assert after_point[1] == pytest.approx(before_point[1] + delta.y(), abs=0.1)
    split_after = split.sceneBoundingRect().center()
    assert split_after.x() == pytest.approx(split_before.x() + delta.x(), abs=0.1)
    assert split_after.y() == pytest.approx(split_before.y() + delta.y(), abs=0.1)
    alpha_after = tuple(alpha_edge.data(6))
    assert alpha_after[0][0] == pytest.approx(alpha_before[0][0] + delta.x(), abs=0.1)
    assert alpha_after[0][1] == pytest.approx(alpha_before[0][1] + delta.y(), abs=0.1)
    assert alpha_after[-1][0] == pytest.approx(alpha_before[-1][0] + delta.x(), abs=0.1)
    assert alpha_after[-1][1] == pytest.approx(alpha_before[-1][1] + delta.y(), abs=0.1)
    beta_after = tuple(beta_edge.data(6))
    assert beta_target.pos() == beta_target_before
    assert beta_after[0][0] == pytest.approx(beta_before[0][0] + delta.x(), abs=0.1)
    assert beta_after[0][1] == pytest.approx(beta_before[0][1] + delta.y(), abs=0.1)
    beta_endpoint = QPointF(*beta_after[-1])
    beta_target_bounds = beta_target.sceneBoundingRect()
    assert beta_target_bounds.adjusted(-0.1, -0.1, 0.1, 0.1).contains(beta_endpoint)
    beta_tip = beta_arrow.path().elementAt(0)
    assert beta_tip.x == pytest.approx(beta_endpoint.x(), abs=0.1)
    assert beta_tip.y == pytest.approx(beta_endpoint.y(), abs=0.1)
    arrow_after = alpha_arrow.sceneBoundingRect().center()
    assert arrow_after.x() == pytest.approx(arrow_before.x() + delta.x(), abs=0.1)
    assert arrow_after.y() == pytest.approx(arrow_before.y() + delta.y(), abs=0.1)
    assert alpha_label.pos().x() == pytest.approx(label_before.x() + delta.x(), abs=0.1)
    assert alpha_label.pos().y() == pytest.approx(label_before.y() + delta.y(), abs=0.1)
    assert all(
        item.scene() is widget.graph_scene
        for item in (trunk, split, alpha_edge, beta_edge, alpha_arrow, alpha_label)
    )
    widget.close()


@pytest.mark.parametrize(
    ("snap_enabled", "grid_visible", "alt_held"),
    ((False, False, False), (True, False, False), (True, True, False), (True, False, True)),
)
def test_definition_move_snaps_delta_independently_of_grid_and_alt(
    tmp_path, snap_enabled: bool, grid_visible: bool, alt_held: bool
) -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / f"snap-{snap_enabled}-{grid_visible}-{alt_held}.ini"),
            QSettings.Format.IniFormat,
        )
    )
    assert widget.set_source(_definition_source())
    widget.resize(1_020, 700)
    widget.show()
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    _app().processEvents()
    toolbar = widget.graph_navigation_toolbar
    assert toolbar.snap_action is not None
    if snap_enabled:
        toolbar.snap_action.trigger()
    if grid_visible:
        toolbar.grid_visible_action.trigger()
    first = widget.node_items["/do/0/first"]
    second = widget.node_items["/do/1/second"]
    first.setPos(QPointF(-103.0, 17.0))
    second.setPos(QPointF(143.0, 131.0))
    _click_definition_node(widget, "/do/0/first")
    _click_definition_node(widget, "/do/1/second", Qt.KeyboardModifier.ControlModifier)
    first_before = first.pos()
    second_before = second.pos()
    relative_before = second_before - first_before
    start = widget.graph_view.mapFromScene(first.sceneBoundingRect().center())
    end = start + QPoint(73, 47)
    raw_delta = widget.graph_view.mapToScene(end) - widget.graph_view.mapToScene(start)
    spacing = widget.graph_view.grid_spacing
    expected_first = (
        QPointF(
            round((first_before.x() + raw_delta.x()) / spacing) * spacing,
            round((first_before.y() + raw_delta.y()) / spacing) * spacing,
        )
        if snap_enabled and not alt_held
        else first_before + raw_delta
    )
    expected_delta = expected_first - first_before

    _drag_graph_view(
        widget.graph_view,
        start,
        end,
        move_modifiers=(
            Qt.KeyboardModifier.AltModifier if alt_held else Qt.KeyboardModifier.NoModifier
        ),
    )

    assert first.pos().x() == pytest.approx(expected_first.x(), abs=0.1)
    assert first.pos().y() == pytest.approx(expected_first.y(), abs=0.1)
    assert second.pos().x() == pytest.approx(second_before.x() + expected_delta.x(), abs=0.1)
    assert second.pos().y() == pytest.approx(second_before.y() + expected_delta.y(), abs=0.1)
    assert (second.pos() - first.pos()).x() == pytest.approx(relative_before.x(), abs=0.1)
    assert (second.pos() - first.pos()).y() == pytest.approx(relative_before.y(), abs=0.1)
    if snap_enabled and not alt_held:
        assert first.pos().x() / spacing == pytest.approx(round(first.pos().x() / spacing))
        assert first.pos().y() / spacing == pytest.approx(round(first.pos().y() / spacing))
    assert widget.graph_view.grid_visible is grid_visible
    assert widget.graph_view.snap_enabled is snap_enabled
    assert widget.model.source_yaml == _definition_source()
    widget.close()


@pytest.mark.parametrize(
    ("operation", "axis", "edge"),
    (
        ("align_left", "horizontal", "left"),
        ("align_horizontal_center", "horizontal", "center"),
        ("align_right", "horizontal", "right"),
        ("align_top", "vertical", "top"),
        ("align_vertical_center", "vertical", "center"),
        ("align_bottom", "vertical", "bottom"),
    ),
)
def test_definition_layout_alignment_uses_group_scene_bounds_without_snap(
    tmp_path, operation: str, axis: str, edge: str
) -> None:
    widget = _make_arrangement_widget(tmp_path, operation)
    source = widget.model.source_yaml
    pointers = ("/do/0/choose", "/do/1/alpha", "/do/2/beta")
    try:
        _select_layout_group(widget, pointers)
        _place_layout_nodes(
            widget,
            {
                "/do/0/choose": (-373.25, -87.5),
                "/do/1/alpha": (-18.5, 145.25),
                "/do/2/beta": (279.75, -219.25),
            },
        )
        before_positions = {pointer: widget.node_items[pointer].pos() for pointer in pointers}
        before_bounds = {
            pointer: widget.node_items[pointer].sceneBoundingRect() for pointer in pointers
        }
        if axis == "horizontal":
            values = {
                "left": min(rect.left() for rect in before_bounds.values()),
                "center": (
                    min(rect.left() for rect in before_bounds.values())
                    + max(rect.right() for rect in before_bounds.values())
                )
                / 2.0,
                "right": max(rect.right() for rect in before_bounds.values()),
            }
        else:
            values = {
                "top": min(rect.top() for rect in before_bounds.values()),
                "center": (
                    min(rect.top() for rect in before_bounds.values())
                    + max(rect.bottom() for rect in before_bounds.values())
                )
                / 2.0,
                "bottom": max(rect.bottom() for rect in before_bounds.values()),
            }
        target = values[edge]
        action = widget.layout_arrangement_actions[operation]
        assert action.isEnabled()
        action.trigger()

        for pointer in pointers:
            item = widget.node_items[pointer]
            bounds = item.sceneBoundingRect()
            if axis == "horizontal":
                actual = {
                    "left": bounds.left(),
                    "center": bounds.center().x(),
                    "right": bounds.right(),
                }[edge]
                assert item.pos().y() == pytest.approx(before_positions[pointer].y())
            else:
                actual = {
                    "top": bounds.top(),
                    "center": bounds.center().y(),
                    "bottom": bounds.bottom(),
                }[edge]
                assert item.pos().x() == pytest.approx(before_positions[pointer].x())
            assert actual == pytest.approx(target)
        assert widget._selected_node_pointers == set(pointers)
        assert {(widget.current_scope_pointer, pointer) for pointer in pointers}.issubset(
            widget._layout_preview_positions
        )
        assert widget.graph_view.snap_enabled
        assert widget.model is not None and widget.model.source_yaml == source
        assert "session-only preview" in widget.status_label.text()
    finally:
        widget.close()


@pytest.mark.parametrize(
    ("operation", "axis"),
    (("distribute_horizontal", "horizontal"), ("distribute_vertical", "vertical")),
)
def test_definition_layout_distribution_uses_node_sizes_and_keeps_endpoints_fixed(
    tmp_path, operation: str, axis: str
) -> None:
    widget = _make_arrangement_widget(tmp_path, operation)
    source = widget.model.source_yaml
    pointers = ("/do/0/choose", "/do/1/alpha", "/do/2/beta")
    positions = (
        {
            "/do/0/choose": (-520.5, -121.25),
            "/do/1/alpha": (-80.25, 93.5),
            "/do/2/beta": (470.75, -207.5),
        }
        if axis == "horizontal"
        else {
            "/do/0/choose": (-241.5, -430.25),
            "/do/1/alpha": (13.25, -35.5),
            "/do/2/beta": (273.75, 360.5),
        }
    )
    try:
        _select_layout_group(widget, pointers)
        _place_layout_nodes(widget, positions)
        before_positions = {pointer: widget.node_items[pointer].pos() for pointer in pointers}
        before_bounds = {
            pointer: widget.node_items[pointer].sceneBoundingRect() for pointer in pointers
        }
        ordered = sorted(
            pointers,
            key=lambda pointer: (
                before_positions[pointer].x()
                if axis == "horizontal"
                else before_positions[pointer].y(),
                pointer,
            ),
        )
        start_edge = (
            before_bounds[ordered[0]].left()
            if axis == "horizontal"
            else before_bounds[ordered[0]].top()
        )
        end_edge = (
            before_bounds[ordered[-1]].right()
            if axis == "horizontal"
            else before_bounds[ordered[-1]].bottom()
        )
        extents = sum(
            before_bounds[pointer].width()
            if axis == "horizontal"
            else before_bounds[pointer].height()
            for pointer in ordered
        )
        expected_gap = (end_edge - start_edge - extents) / (len(ordered) - 1)
        assert expected_gap >= 0.0
        action = widget.layout_arrangement_actions[operation]
        assert action.isEnabled()
        action.trigger()

        after_bounds = {
            pointer: widget.node_items[pointer].sceneBoundingRect() for pointer in pointers
        }
        gaps = [
            (
                after_bounds[right].left() - after_bounds[left].right()
                if axis == "horizontal"
                else after_bounds[right].top() - after_bounds[left].bottom()
            )
            for left, right in zip(ordered, ordered[1:], strict=False)
        ]
        assert gaps == pytest.approx([expected_gap] * (len(ordered) - 1))
        assert widget.node_items[ordered[0]].pos() == before_positions[ordered[0]]
        assert widget.node_items[ordered[-1]].pos() == before_positions[ordered[-1]]
        for pointer in pointers:
            if axis == "horizontal":
                assert widget.node_items[pointer].pos().y() == pytest.approx(
                    before_positions[pointer].y()
                )
            else:
                assert widget.node_items[pointer].pos().x() == pytest.approx(
                    before_positions[pointer].x()
                )
        assert widget._selected_node_pointers == set(pointers)
        assert {(widget.current_scope_pointer, pointer) for pointer in pointers}.issubset(
            widget._layout_preview_positions
        )
        assert widget.graph_view.snap_enabled
        assert widget.model is not None and widget.model.source_yaml == source
    finally:
        widget.close()


@pytest.mark.parametrize("axis", ("horizontal", "vertical"))
def test_definition_layout_distribution_uses_pointer_tie_break_for_equal_positions(
    tmp_path, axis: str
) -> None:
    widget = _make_arrangement_widget(tmp_path, f"arrangement-tie-{axis}")
    pointers = ("/do/0/choose", "/do/1/alpha", "/do/2/beta", "/do/3/gamma")
    positions = (
        {
            "/do/0/choose": (-600.0, -200.0),
            "/do/1/alpha": (0.0, 100.0),
            "/do/2/beta": (0.0, -150.0),
            "/do/3/gamma": (1_000.0, 40.0),
        }
        if axis == "horizontal"
        else {
            "/do/0/choose": (-200.0, -600.0),
            "/do/1/alpha": (-100.0, 0.0),
            "/do/2/beta": (100.0, 0.0),
            "/do/3/gamma": (250.0, 1_000.0),
        }
    )
    operation = "distribute_horizontal" if axis == "horizontal" else "distribute_vertical"
    try:
        _select_layout_group(widget, pointers)
        _place_layout_nodes(widget, positions)
        before = {pointer: widget.node_items[pointer].pos() for pointer in pointers}
        before_bounds = {
            pointer: widget.node_items[pointer].sceneBoundingRect() for pointer in pointers
        }
        ordered = sorted(
            pointers,
            key=lambda pointer: (
                before[pointer].x() if axis == "horizontal" else before[pointer].y(),
                pointer,
            ),
        )
        assert ordered == [
            "/do/0/choose",
            "/do/1/alpha",
            "/do/2/beta",
            "/do/3/gamma",
        ]
        first_edge = (
            before_bounds[ordered[0]].left()
            if axis == "horizontal"
            else before_bounds[ordered[0]].top()
        )
        last_edge = (
            before_bounds[ordered[-1]].right()
            if axis == "horizontal"
            else before_bounds[ordered[-1]].bottom()
        )
        total_extent = sum(
            before_bounds[pointer].width()
            if axis == "horizontal"
            else before_bounds[pointer].height()
            for pointer in ordered
        )
        gap = (last_edge - first_edge - total_extent) / (len(ordered) - 1)
        action = widget.layout_arrangement_actions[operation]
        assert action.isEnabled()
        action.trigger()

        after = {pointer: widget.node_items[pointer].pos() for pointer in pointers}
        after_bounds = {
            pointer: widget.node_items[pointer].sceneBoundingRect() for pointer in pointers
        }
        assert after[ordered[0]] == before[ordered[0]]
        assert after[ordered[-1]] == before[ordered[-1]]
        assert (
            after["/do/1/alpha"].x() < after["/do/2/beta"].x()
            if axis == "horizontal"
            else after["/do/1/alpha"].y() < after["/do/2/beta"].y()
        )
        actual_gaps = [
            (
                after_bounds[right].left() - after_bounds[left].right()
                if axis == "horizontal"
                else after_bounds[right].top() - after_bounds[left].bottom()
            )
            for left, right in zip(ordered, ordered[1:], strict=False)
        ]
        assert actual_gaps == pytest.approx([gap] * (len(ordered) - 1))
    finally:
        widget.close()


def test_definition_layout_menu_tracks_selection_protection_and_negative_spacing(
    tmp_path,
) -> None:
    widget = _make_arrangement_widget(tmp_path, "arrangement-availability")
    pointers = ("/do/0/choose", "/do/1/alpha", "/do/2/beta")
    try:
        button = widget.layout_arrangement_button
        assert button is not None
        assert not button.isEnabled()
        assert all(not action.isEnabled() for action in widget.layout_arrangement_actions.values())

        _select_layout_group(widget, pointers[:1])
        assert not button.isEnabled()
        assert all(not action.isEnabled() for action in widget.layout_arrangement_actions.values())

        _select_layout_group(widget, pointers[:2])
        assert button.isEnabled()
        assert all(
            widget.layout_arrangement_actions[operation].isEnabled()
            for operation in ("align_left", "align_horizontal_center", "align_right")
        )
        assert all(
            not widget.layout_arrangement_actions[operation].isEnabled()
            for operation in ("distribute_horizontal", "distribute_vertical")
        )
        widget.set_read_only(True)
        assert not button.isEnabled()
        widget.set_read_only(False)
        assert button.isEnabled()
        widget.mark_source_stale()
        assert not button.isEnabled()

        source = widget.model.source_yaml
        assert widget.set_source(source)
        assert not button.isEnabled()
        widget.select_node("/do/1/alpha")
        fragment = widget.property_editor.toPlainText()
        widget.property_editor.setPlainText(fragment + " ")
        assert widget.has_unapplied_property_fragment
        assert not widget._layout_preview_editable()
        assert not button.isEnabled()
    finally:
        widget.close()


def test_definition_layout_distribution_disables_negative_gap_and_preserves_positions(
    tmp_path,
) -> None:
    widget = _make_arrangement_widget(tmp_path, "arrangement-negative-gap")
    pointers = ("/do/0/choose", "/do/1/alpha", "/do/2/beta")
    try:
        _select_layout_group(widget, pointers)
        _place_layout_nodes(
            widget,
            {
                "/do/0/choose": (-10.0, -20.0),
                "/do/1/alpha": (5.0, 140.0),
                "/do/2/beta": (30.0, 300.0),
            },
        )
        before = {pointer: widget.node_items[pointer].pos() for pointer in pointers}
        horizontal = widget.layout_arrangement_actions["distribute_horizontal"]
        vertical = widget.layout_arrangement_actions["distribute_vertical"]
        assert not horizontal.isEnabled()
        assert vertical.isEnabled()
        assert not widget._apply_layout_arrangement("distribute_horizontal")
        assert {pointer: widget.node_items[pointer].pos() for pointer in pointers} == before
        assert "without overlap" in widget.status_label.text()
    finally:
        widget.close()


def test_definition_layout_arrangement_accepts_loop_endpoint_in_mixed_selection(
    tmp_path,
) -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / "arrangement-loop-virtual.ini"), QSettings.Format.IniFormat
        ),
        presentation_mode="v2",
    )
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: arrange, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            '  - repeat: {for: {in: "${ .items }", each: item}, '
            'do: [{set: {value: "${ .item }"}}]}',
            "  - finish: {set: {value: done}}",
            "",
        )
    )
    try:
        assert widget.set_source(source)
        widget.resize(1_020, 700)
        widget.show()
        widget.set_read_only(False)
        widget.set_edit_controls_expanded(True)
        _app().processEvents()
        loop_item = widget.node_items["/do/0/repeat"]
        finish_item = widget.node_items["/do/1/finish"]
        assert widget._movable_node_item("/do/0/repeat") is None
        loop_item.setSelected(True)
        finish_item.setSelected(True)
        _app().processEvents()
        assert len(widget.graph_scene.selectedItems()) == 2
        assert set(widget._movable_selected_positions()) == {
            ("/do", "@loop:/do/0/repeat:start"),
            ("/do", "/do/1/finish"),
        }
        assert widget.layout_arrangement_button is not None
        assert widget.layout_arrangement_button.isEnabled()
    finally:
        widget.close()


def test_definition_alignment_preview_updates_switch_edges_and_preserves_session_layout(
    tmp_path,
) -> None:
    widget = _make_arrangement_widget(tmp_path, "arrangement-switch-geometry")
    source = widget.model.source_yaml
    pointers = ("/do/0/choose", "/do/1/alpha", "/do/2/beta")
    try:
        _select_layout_group(widget, pointers)
        _place_layout_nodes(
            widget,
            {
                "/do/0/choose": (120.0, -170.0),
                "/do/1/alpha": (-240.0, 140.0),
                "/do/2/beta": (310.0, 40.0),
            },
        )
        trunk = widget._switch_trunk_items["/do/0/choose"]
        split = widget._switch_split_items["/do/0/choose"]
        branch_index = next(
            index
            for index, edge in enumerate(widget.model.edges)
            if edge.source == "/do/0/choose" and edge.label == "beta"
        )
        branch = next(item for item in widget._edge_items if item.data(7) == branch_index)
        arrow = widget._edge_arrow_items[branch_index]
        label = widget._edge_label_items[branch_index]
        trunk_before = tuple(trunk.data(6))
        split_before = split.sceneBoundingRect().center()
        branch_before = tuple(branch.data(6))
        arrow_before = arrow.sceneBoundingRect().center()
        label_before = label.pos()

        widget.layout_arrangement_actions["align_left"].trigger()
        _app().processEvents()

        assert tuple(trunk.data(6)) != trunk_before
        assert split.sceneBoundingRect().center() != split_before
        assert tuple(branch.data(6)) != branch_before
        assert arrow.sceneBoundingRect().center() != arrow_before
        assert label.pos() != label_before
        assert all(
            item.scene() is widget.graph_scene for item in (trunk, split, branch, arrow, label)
        )
        assert widget._selected_node_pointers == set(pointers)
        assert {(widget.current_scope_pointer, pointer) for pointer in pointers}.issubset(
            widget._layout_preview_positions
        )
        assert widget.model is not None and widget.model.source_yaml == source
        assert "session-only preview" in widget.status_label.text()

        trunk_after = tuple(trunk.data(6))
        split_after = split.sceneBoundingRect().center()
        branch_after = tuple(branch.data(6))
        arrow_after = arrow.sceneBoundingRect().center()
        label_after = label.pos()
        assert widget.undo_layout_preview()
        assert tuple(trunk.data(6)) == trunk_before
        assert split.sceneBoundingRect().center() == split_before
        assert tuple(branch.data(6)) == branch_before
        assert arrow.sceneBoundingRect().center() == arrow_before
        assert label.pos() == label_before
        assert widget._selected_node_pointers == set(pointers)

        assert widget.redo_layout_preview()
        assert tuple(trunk.data(6)) == trunk_after
        assert split.sceneBoundingRect().center() == split_after
        assert tuple(branch.data(6)) == branch_after
        assert arrow.sceneBoundingRect().center() == arrow_after
        assert label.pos() == label_after
        assert widget._selected_node_pointers == set(pointers)
    finally:
        widget.close()


def test_v2_graph_edit_toggle_gates_movement_and_cancels_an_active_drag() -> None:
    application = _app()
    editor = WorkflowDefinitionEditorWidget(
        session=DefinitionEditingSession(),
        definition_list_widget=WorkflowDefinitionListWidget(),
        default_tab="graph",
        presentation_mode="v2",
    )
    editor.begin_new_draft()
    source = _definition_source()
    editor.yaml_editor.setPlainText(source)
    widget = editor.graph_widget
    assert widget.set_source(source)
    editor.resize(1_020, 700)
    editor.show()
    application.processEvents()
    presentation = editor.v2_presentation
    assert presentation is not None
    assert not widget.layout_editing_enabled
    assert widget.graph_navigation_toolbar.snap_action is not None
    assert not widget.graph_navigation_toolbar.snap_action.isEnabled()
    assert widget.layout_arrangement_button is not None
    assert not widget.layout_arrangement_button.isEnabled()

    _click_definition_node(widget, "/do/0/first")
    _click_definition_node(widget, "/do/1/second", Qt.KeyboardModifier.ControlModifier)
    first = widget.node_items["/do/0/first"]
    second = widget.node_items["/do/1/second"]
    first_before = first.pos()
    second_before = second.pos()
    start = widget.graph_view.mapFromScene(first.sceneBoundingRect().center())
    _drag_graph_view(widget.graph_view, start, start + QPoint(80, 55))
    assert first.pos() == first_before
    assert second.pos() == second_before
    assert widget._selected_node_pointers == {"/do/0/first", "/do/1/second"}

    presentation.graph_edit_toggle_button.click()
    assert widget.layout_editing_enabled
    assert widget.graph_navigation_toolbar.snap_action.isEnabled()
    assert widget.layout_arrangement_button.isEnabled()
    assert widget.layout_arrangement_actions["align_left"].isEnabled()
    assert not widget.layout_arrangement_actions["distribute_horizontal"].isEnabled()
    assert widget._selected_node_pointers == {"/do/0/first", "/do/1/second"}
    start = widget.graph_view.mapFromScene(first.sceneBoundingRect().center())
    _drag_graph_view(widget.graph_view, start, start + QPoint(80, 55))
    assert first.pos() != first_before
    assert second.pos() != second_before
    assert second.pos() - first.pos() == second_before - first_before

    start = widget.graph_view.mapFromScene(first.sceneBoundingRect().center())
    QTest.mousePress(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    _send_left_drag_move(widget.graph_view, start + QPoint(45, 32))
    interrupted_position = first.pos()
    assert interrupted_position != first_before
    presentation.graph_edit_toggle_button.setChecked(False)
    assert not widget.layout_editing_enabled
    assert not widget.graph_navigation_toolbar.snap_action.isEnabled()
    assert not widget.layout_arrangement_button.isEnabled()
    assert all(not action.isEnabled() for action in widget.layout_arrangement_actions.values())
    _send_left_drag_move(widget.graph_view, start + QPoint(115, 78))
    QTest.mouseRelease(
        widget.graph_view.viewport(),
        Qt.MouseButton.LeftButton,
        pos=start + QPoint(115, 78),
    )
    assert first.pos() == interrupted_position
    assert widget._selected_node_pointers == {"/do/0/first", "/do/1/second"}

    start = widget.graph_view.mapFromScene(first.sceneBoundingRect().center())
    _drag_graph_view(widget.graph_view, start, start + QPoint(80, 55))
    assert first.pos() == interrupted_position
    assert widget.model.source_yaml == source
    editor.close()


def test_definition_read_only_dirty_edits_and_loop_boundaries_block_node_movement(
    tmp_path,
) -> None:
    _app()
    widget = WorkflowDefinitionGraphWidget(
        navigation_settings=QSettings(
            str(tmp_path / "definition-move-protection.ini"), QSettings.Format.IniFormat
        )
    )
    source = _definition_source()
    assert widget.set_source(source)
    widget.resize(1_020, 700)
    widget.show()
    _app().processEvents()
    item = widget.node_items["/do/0/first"]
    before = item.pos()
    start = widget.graph_view.mapFromScene(item.sceneBoundingRect().center())
    _drag_graph_view(widget.graph_view, start, start + QPoint(60, 40))
    assert item.pos() == before
    assert not widget._layout_preview_positions

    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    _click_definition_node(widget, "/do/0/first")
    fragment_text = widget.property_editor.toPlainText()
    widget.property_editor.setPlainText(fragment_text + " ")
    assert widget.has_unapplied_property_fragment
    before = item.pos()
    start = widget.graph_view.mapFromScene(item.sceneBoundingRect().center())
    _drag_graph_view(widget.graph_view, start, start + QPoint(60, 40))
    _click_definition_node(widget, "/do/1/second", Qt.KeyboardModifier.ControlModifier)
    assert item.pos() == before
    assert widget.has_unapplied_property_fragment
    assert widget.property_editor.toPlainText() == fragment_text + " "
    assert widget._selected_node_pointers == {"/do/0/first"}

    loop_source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: loopmove, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            '  - repeat: {for: {in: "${ .items }", each: item}, '
            'do: [{set: {value: "${ .item }"}}]}',
            "  - finish: {set: {value: done}}",
            "",
        )
    )
    widget.clear_unapplied_property_fragment()
    assert widget.set_source(loop_source)
    widget.set_read_only(False)
    assert widget._movable_node_item("/do/0/repeat") is None
    assert widget._movable_node_item("@scope:/do:exit") is not None
    widget.close()
