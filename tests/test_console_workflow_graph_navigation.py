from __future__ import annotations

from typing import Any, Literal

import pytest
from PySide6.QtCore import QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import QColor, QPalette, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsScene, QWidget

from codex_bridge.console.workflow_definition_graph_widget import WorkflowDefinitionGraphWidget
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


def _select_node(widget: QWidget, kind: GraphKind, node_id: str) -> None:
    if kind == "definition":
        assert isinstance(widget, WorkflowDefinitionGraphWidget)
        assert widget.select_node(node_id)
    else:
        assert isinstance(widget, WorkflowExecutionGraphWidget)
        widget.select_node(node_id)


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
        toolbar.snap_action.trigger()
        assert view.snap_enabled
        assert not view.grid_visible
        assert snap_workflow_graph_coordinate(26.0, view.grid_spacing) == 20.0
        assert settings.value(WORKFLOW_GRAPH_SNAP_ENABLED_KEY, type=bool)
    else:
        assert toolbar.snap_action is None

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
    item_count = len(scene.items())
    scene_rect = scene.sceneRect()
    scene_bounds = scene.itemsBoundingRect()
    selection_bounds = view.selection_bounds()
    zoom_level = view.zoom_level
    horizontal_scroll = view.horizontalScrollBar().value()
    vertical_scroll = view.verticalScrollBar().value()

    toolbar = widget.graph_navigation_toolbar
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
