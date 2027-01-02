from __future__ import annotations

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsPathItem,
    QLabel,
    QPushButton,
    QSplitter,
    QWidget,
)

from codex_bridge.console.appearance import theme_for_scheme
from codex_bridge.console.history_data import TimelineEntry
from codex_bridge.console.v2.appearance import stylesheet_for_v2_theme
from codex_bridge.console.v2.shell import V2Header
from codex_bridge.console.v2.workflow_widgets import WorkflowWorkspacePage
from codex_bridge.console.widgets import HistoryPane
from codex_bridge.console.workflow_definition_graph_widget import WorkflowDefinitionGraphWidget
from codex_bridge.console.workflow_definition_session import DefinitionEditingSession
from codex_bridge.console.workflow_definitions_dialog import (
    WorkflowDefinitionEditorWidget,
    WorkflowDefinitionListWidget,
)
from codex_bridge.console.workflow_execution_v2_widget import WorkflowExecutionV2Widget
from tests.test_console_conversation import _process_layout
from tests.test_console_workflow_execution_projection import _snapshot_payload


def _app() -> QApplication:
    application = QApplication.instance()
    return application if application is not None else QApplication([])


def _contrast_ratio(foreground: str, background: str) -> float:
    def luminance(color: str) -> float:
        values = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [
            value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
            for value in values
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    first, second = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (first + 0.05) / (second + 0.05)


def test_v2_user_message_right_aligns_header_body_copy_and_metadata(fake_clipboard) -> None:
    application = _app()
    pane = HistoryPane(presentation_mode="v2", center_content_max_width=960)
    user_text = "A long Japanese message that wraps across the available bubble width. " * 16
    entry = TimelineEntry(
        "turn-1",
        "user-1",
        "User",
        "You",
        user_text,
        "received",
        ("source: composer",),
        started_at_ms=1_797_350_400_000,
    )
    pane.set_timeline((entry,), turn_statuses={"turn-1": "completed"})
    pane.resize(1_000, 520)
    pane.show()
    _process_layout(application)

    row = pane._timeline_row_widgets[("card", "turn-1", "user-1")]
    container = row.findChild(QFrame, "conversationUserMessageContainer")
    assert container is not None

    def assert_header_is_compact_and_right_edge_aligned(message_container: QFrame) -> None:
        marker = message_container.findChild(QLabel, "conversationRoleMarker")
        title = message_container.findChild(QLabel, "conversationMessageKind")
        timestamp = message_container.findChild(QLabel, "conversationTimestamp")
        copy = message_container.findChild(QPushButton, "conversationCopyMessageButton")
        assert (
            marker is not None and title is not None and timestamp is not None and copy is not None
        )
        assert marker.geometry().right() < title.geometry().left()
        assert title.geometry().right() < timestamp.geometry().left()
        header = message_container.layout().itemAt(0).layout()
        assert header is not None
        stretch_items = [
            index
            for index in range(header.count())
            if header.itemAt(index).spacerItem() is not None
        ]
        assert stretch_items == [0]
        spinner = message_container.findChild(QWidget, "historyRunningSpinner")
        if spinner is None:
            assert 0 <= copy.geometry().left() - timestamp.geometry().right() <= 18
        else:
            assert 0 <= spinner.geometry().left() - timestamp.geometry().right() <= 18
            assert 0 <= copy.geometry().left() - spinner.geometry().right() <= 18
        assert copy.geometry().right() >= message_container.width() - 4

    assert_header_is_compact_and_right_edge_aligned(container)
    for object_name in (
        "conversationRoleMarker",
        "conversationMessageKind",
        "conversationTimestamp",
        "conversationCopyMessageButton",
        "conversationUserBubble",
        "conversationMetadata",
        "conversationTurnMetadata",
    ):
        assert container.findChild(QWidget, object_name) is not None
    turn_header = pane._timeline_row_widgets[("header", "turn-1")]
    assert turn_header.isHidden()
    turn_metadata = container.findChild(QLabel, "conversationTurnMetadata")
    assert turn_metadata is not None and "completed" in turn_metadata.text()
    assert container.geometry().right() >= row.width() - 4
    bubble = container.findChild(QFrame, "conversationUserBubble")
    body = container.findChild(QWidget, "conversationTextBody")
    assert bubble is not None and bubble.width() <= 760
    assert body is not None and body.height() > body.fontMetrics().height()

    copy_button = container.findChild(QPushButton, "conversationCopyMessageButton")
    assert copy_button is not None
    copy_button.click()
    assert fake_clipboard.text() == user_text

    pane.set_mode("Details")
    turn_header = pane._timeline_row_widgets[("header", "turn-1")]
    assert not turn_header.isHidden()
    pane.set_mode("Messages")
    turn_header = pane._timeline_row_widgets[("header", "turn-1")]
    assert turn_header.isHidden()

    pane.set_timeline(
        (
            entry,
            TimelineEntry("turn-1", "agent-1", "Agent", "Codex", "Answer", None, ()),
        )
    )
    _process_layout(application)
    agent = pane._timeline_row_widgets[("card", "turn-1", "agent-1")]
    assert agent.findChild(QWidget, "conversationUserMessageContainer") is None
    assert agent.geometry().left() <= row.geometry().left() + 4
    agent_header = agent.layout().itemAt(0).layout()
    assert agent_header is not None
    agent_stretches = [
        index
        for index in range(agent_header.count())
        if agent_header.itemAt(index).spacerItem() is not None
    ]
    agent_copy = agent.findChild(QPushButton, "conversationCopyMessageButton")
    assert agent_copy is not None and len(agent_stretches) == 1
    assert agent_stretches[0] > 1
    assert agent_header.indexOf(agent_copy) > agent_stretches[0]

    short_entry = TimelineEntry(
        "turn-2",
        "user-2",
        "User",
        "You",
        "Hi",
        None,
        (),
        started_at_ms=1_797_350_400_000,
    )
    pane.set_mode("Conversation")
    pane.set_timeline((short_entry,), turn_statuses={"turn-2": "completed"})
    _process_layout(application)
    short_row = pane._timeline_row_widgets[("card", "turn-2", "user-2")]
    short_container = short_row.findChild(QFrame, "conversationUserMessageContainer")
    short_metadata = short_row.findChild(QLabel, "conversationTurnMetadata")
    assert short_container is not None and short_metadata is not None
    assert_header_is_compact_and_right_edge_aligned(short_container)
    assert short_metadata.wordWrap()
    assert short_metadata.alignment() & Qt.AlignmentFlag.AlignRight
    contents_rect = short_metadata.contentsRect()
    wrapped_bounds = short_metadata.fontMetrics().boundingRect(
        contents_rect,
        int(Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignRight),
        short_metadata.text(),
    )
    if (
        short_metadata.fontMetrics().horizontalAdvance(short_metadata.text())
        > contents_rect.width()
    ):
        assert (
            short_metadata.heightForWidth(short_metadata.width())
            > short_metadata.fontMetrics().height()
        )
    assert wrapped_bounds.height() <= contents_rect.height()
    assert wrapped_bounds.right() <= contents_rect.right()

    pane.resize(420, 520)
    pane.set_timeline((entry,), turn_statuses={"turn-1": "completed"})
    _process_layout(application)
    narrow_row = pane._timeline_row_widgets[("card", "turn-1", "user-1")]
    narrow_container = narrow_row.findChild(QFrame, "conversationUserMessageContainer")
    assert narrow_container is not None
    assert_header_is_compact_and_right_edge_aligned(narrow_container)
    assert narrow_container.width() <= narrow_row.width()
    narrow_copy = narrow_container.findChild(QPushButton, "conversationCopyMessageButton")
    assert narrow_copy is not None
    narrow_copy.click()
    assert fake_clipboard.text() == user_text
    pane.close()


def test_definition_graph_resize_fit_is_v2_opt_in_and_preserves_manual_pan_zoom() -> None:
    application = _app()
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: resize, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n" + "".join(f"  - node-{index}: {{set: {{value: {index}}}}}\n" for index in range(14))
    )

    v1 = WorkflowDefinitionGraphWidget()
    v1.resize(620, 440)
    v1.show()
    _process_layout(application)
    assert v1.set_source(source)
    _process_layout(application)
    v1_transform = v1.graph_view.transform()
    v1.resize(1_000, 700)
    _process_layout(application)
    assert v1.graph_view.transform() == v1_transform
    v1.close()

    v2 = WorkflowDefinitionGraphWidget(presentation_mode="v2")
    v2.set_v2_presentation(True)
    v2.resize(620, 440)
    v2.show()
    _process_layout(application)
    assert v2.set_source(source)
    _process_layout(application)
    fitted_graph_top = v2.graph_scene.itemsBoundingRect().adjusted(-35, -35, 35, 35).top()
    initial_visible_top = (
        v2.graph_view.mapToScene(v2.graph_view.viewport().rect()).boundingRect().top()
    )
    v2.resize(1_000, 700)
    _process_layout(application)
    resized_visible_top = (
        v2.graph_view.mapToScene(v2.graph_view.viewport().rect()).boundingRect().top()
    )
    assert initial_visible_top > fitted_graph_top + 40
    assert resized_visible_top < initial_visible_top - 40
    assert abs(resized_visible_top - fitted_graph_top) < 20

    view = v2.graph_view
    view.zoom_by(1.5)
    manual_transform = view.transform()
    center = view.viewport().rect().center()
    before_pan = view.mapToScene(center)
    QTest.mousePress(view.viewport(), Qt.MouseButton.MiddleButton, pos=center)
    QTest.mouseMove(view.viewport(), center + QPoint(70, 45), delay=10)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.MiddleButton, pos=center + QPoint(70, 45))
    _process_layout(application)
    after_pan = view.mapToScene(view.viewport().rect().center())
    assert after_pan != before_pan
    assert view._user_adjusted_view
    pan_center = after_pan
    v2.resize(1_100, 760)
    _process_layout(application)
    assert view.transform() == manual_transform
    resized_center = view.mapToScene(view.viewport().rect().center())
    assert abs(resized_center.x() - pan_center.x()) < 120
    assert abs(resized_center.y() - pan_center.y()) < 120
    v2.close()


def test_definition_graph_node_edge_and_multi_selection_preserve_viewport() -> None:
    application = _app()
    widget = WorkflowDefinitionGraphWidget(presentation_mode="v2")
    widget.resize(1_000, 700)
    widget.show()
    _process_layout(application)
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: selection, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n"
        "  - first: {set: {value: 1}}\n"
        "  - second: {set: {value: 2}}\n"
        "  - choose:\n"
        "      switch:\n"
        "        - one: {when: '${ .route }', then: first}\n"
        "        - default: {then: second}\n"
    )
    assert widget.set_source(source)
    QTest.qWait(15)
    _process_layout(application)

    view = widget.graph_view
    initial_transform = view.transform()
    initial_center = view.mapToScene(view.viewport().rect().center())
    node_positions = {pointer: item.pos() for pointer, item in widget._display_items.items()}
    edge_paths = {
        item.data(7): item.path()
        for item in widget._edge_items
        if isinstance(item, QGraphicsPathItem)
    }

    first = widget.node_items["/do/0/first"]
    first_position = view.mapFromScene(first.sceneBoundingRect().center())
    if view.viewport().rect().contains(first_position):
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=first_position)
    else:
        assert widget.select_node("/do/0/first")
    QTest.qWait(15)
    _process_layout(application)
    assert view.transform() == initial_transform
    center = view.mapToScene(view.viewport().rect().center())
    assert abs(center.x() - initial_center.x()) <= 1.0
    assert abs(center.y() - initial_center.y()) <= 1.0

    edge = next(
        item
        for item in widget._edge_items
        if isinstance(item, QGraphicsPathItem) and item.data(8) is not None
    )
    assert widget.select_edge(edge.data(8))
    QTest.qWait(15)
    _process_layout(application)
    assert view.transform() == initial_transform
    center = view.mapToScene(view.viewport().rect().center())
    assert abs(center.x() - initial_center.x()) <= 1.0
    assert abs(center.y() - initial_center.y()) <= 1.0

    assert widget._replace_node_selection({"/do/0/first", "/do/1/second"})
    QTest.qWait(15)
    _process_layout(application)
    assert view.transform() == initial_transform
    center = view.mapToScene(view.viewport().rect().center())
    assert abs(center.x() - initial_center.x()) <= 1.0
    assert abs(center.y() - initial_center.y()) <= 1.0
    assert {
        pointer: item.pos() for pointer, item in widget._display_items.items()
    } == node_positions
    assert {
        item.data(7): item.path()
        for item in widget._edge_items
        if isinstance(item, QGraphicsPathItem)
    } == edge_paths

    widget.set_read_only(True)
    assert widget.select_node("/do/0/first")
    assert widget.property_editor.isReadOnly()
    assert not widget.apply_button.isEnabled()
    QTest.qWait(15)
    _process_layout(application)
    assert view.transform() == initial_transform
    center = view.mapToScene(view.viewport().rect().center())
    assert abs(center.x() - initial_center.x()) <= 1.0
    assert abs(center.y() - initial_center.y()) <= 1.0

    widget.set_read_only(False)
    assert widget.select_node("/do/2/choose")
    assert view.fit_selection()
    selected_bounds = view.selection_bounds()
    assert selected_bounds is not None
    selected_viewport_bounds = view.mapFromScene(selected_bounds).boundingRect()
    assert view.viewport().rect().contains(selected_viewport_bounds)
    QTest.qWait(15)
    _process_layout(application)
    selected_viewport_bounds = view.mapFromScene(selected_bounds).boundingRect()
    assert view.viewport().rect().contains(selected_viewport_bounds)
    view.fit_all()
    all_graph_bounds = view.mapFromScene(widget.graph_scene.itemsBoundingRect()).boundingRect()
    assert view.viewport().rect().contains(all_graph_bounds)
    widget.close()


def test_v2_run_history_panel_is_hidden_toggleable_and_preserves_editor_state() -> None:
    application = _app()
    workspace = WorkflowWorkspacePage()
    editor = WorkflowDefinitionEditorWidget(
        session=DefinitionEditingSession(),
        definition_list_widget=WorkflowDefinitionListWidget(),
        default_tab="graph",
        presentation_mode="v2",
    )
    workspace.set_definitions_editor(editor)
    workspace.resize(1_100, 760)
    workspace.show()
    _process_layout(application)
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: history-toggle, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: before}}\n"
    )
    editor.begin_new_draft()
    editor.yaml_editor.setPlainText(source)
    assert editor.graph_widget.set_source(source)
    workspace.set_workflows(
        [{"workflow_id": "workflow-ui-a", "status": "succeeded", "updated_at": "2026-12-26"}],
        selected_workflow_id="workflow-ui-a",
    )
    QTest.qWait(15)
    _process_layout(application)

    view = editor.graph_widget.graph_view
    view.zoom_by(1.25)
    initial_zoom = view.transform()
    initial_center = view.mapToScene(view.viewport().rect().center())
    initial_editor_height = editor.height()
    initial_graph_view_height = view.viewport().height()
    assert workspace.history_panel.isHidden()
    history_action = workspace.command_surface.command_actions["show_history"]
    assert not history_action.isChecked()
    assert workspace.history_panel_toggle_button.isHidden()
    assert workspace.workflow_list.topLevelItemCount() == 1
    assert workspace.definitions_splitter.sizes()[1] == 0
    assert editor.height() >= workspace.definitions_splitter.height() - 2

    history_action.trigger()
    QTest.qWait(15)
    _process_layout(application)
    assert not workspace.history_panel.isHidden()
    assert workspace.history_panel.height() > 0
    assert editor.height() < initial_editor_height
    assert view.viewport().height() < initial_graph_view_height
    assert view.transform() == initial_zoom
    center = view.mapToScene(view.viewport().rect().center())
    assert abs(center.x() - initial_center.x()) <= 8.0
    assert abs(center.y() - initial_center.y()) <= 8.0
    current_item = workspace.workflow_list.currentItem()
    assert current_item is not None
    assert current_item.data(0, Qt.ItemDataRole.UserRole) == "workflow-ui-a"
    assert editor.yaml_editor.toPlainText() == source
    assert editor.graph_widget.model is not None
    assert not editor.graph_widget._read_only

    opened_editor_height = editor.height()
    history_action.trigger()
    QTest.qWait(15)
    _process_layout(application)
    assert workspace.history_panel.isHidden()
    assert workspace.definitions_splitter.sizes()[1] == 0
    assert editor.height() > opened_editor_height
    assert view.viewport().height() > initial_graph_view_height - 1
    assert view.transform() == initial_zoom
    center = view.mapToScene(view.viewport().rect().center())
    assert abs(center.x() - initial_center.x()) <= 8.0
    assert abs(center.y() - initial_center.y()) <= 8.0
    current_item = workspace.workflow_list.currentItem()
    assert current_item is not None
    assert current_item.data(0, Qt.ItemDataRole.UserRole) == "workflow-ui-a"
    assert editor.yaml_editor.toPlainText() == source
    workspace.close()


def test_v2_definition_details_and_node_inspector_preserve_graph_and_draft() -> None:
    _app()
    editor = WorkflowDefinitionEditorWidget(
        session=DefinitionEditingSession(),
        definition_list_widget=WorkflowDefinitionListWidget(),
        default_tab="graph",
        presentation_mode="v2",
    )
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: ui7c3, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: before}}\n"
    )
    editor.begin_new_draft()
    editor.yaml_editor.setPlainText(source)
    assert editor.graph_widget.set_source(source)
    editor.graph_widget.select_node("/do/0/first")
    selected_pointer = editor.graph_widget._selected_pointer
    presentation = editor.v2_presentation
    assert presentation is not None
    editor.resize(1_100, 750)
    editor.show()
    _process_layout(_app())
    assert selected_pointer == "/do/0/first"
    assert editor.draft_tabs.currentWidget() is editor.graph_widget
    assert presentation.definition_details_tabs.isHidden()
    assert editor.graph_widget.properties_panel.isHidden()
    assert editor.graph_widget.edit_controls_panel is not None
    assert editor.graph_widget.edit_controls_panel.isHidden()
    graph_size = editor.graph_widget.graph_view.size()
    assert graph_size.width() > 700 and graph_size.height() > 280

    presentation.graph_edit_toggle_button.click()
    _process_layout(_app())
    assert not editor.graph_widget.edit_controls_panel.isHidden()
    assert editor.graph_widget.graph_view.height() > 180
    presentation.graph_edit_toggle_button.click()
    _process_layout(_app())
    assert editor.graph_widget.edit_controls_panel.isHidden()

    presentation.definition_details_toggle_button.click()
    _process_layout(_app())
    assert not presentation.definition_details_tabs.isHidden()
    assert presentation.definition_details_tabs.height() > 0
    presentation.definition_details_toggle_button.click()
    editor.graph_widget.set_node_details_expanded(True)
    _process_layout(_app())
    assert not editor.graph_widget.properties_panel.isHidden()
    editor.graph_widget.set_node_details_expanded(False)
    assert editor.graph_widget.properties_panel.isHidden()
    assert editor.yaml_editor.toPlainText() == source
    assert editor.graph_widget._selected_pointer == selected_pointer

    presentation.show_yaml_details()
    _process_layout(_app())
    assert not presentation.definition_details_tabs.isHidden()
    assert (
        presentation.definition_details_tabs.currentWidget()
        is presentation.definition_details_tabs.widget(1)
    )
    assert editor.yaml_editor.toPlainText() == source
    editor.close()


def test_v2_run_workspace_keeps_execution_graph_primary_and_details_reopenable() -> None:
    _app()
    workspace = WorkflowWorkspacePage()
    execution = workspace.graph_v2_widget
    assert execution.set_snapshot("workflow-root", _snapshot_payload())
    selected_scope = execution.selected_scope_identity
    assert selected_scope is not None
    assert len(execution.snapshot.scopes) == 2
    assert execution.detail_tabs.isHidden()
    assert not execution.details_toggle_button.isHidden()
    assert workspace.graph_tabs.currentWidget() is workspace.graph_page
    assert workspace.graph_tab_active

    execution.set_details_expanded(True)
    assert not execution.detail_tabs.isHidden()
    execution.detail_tabs.setCurrentIndex(2)
    execution.set_details_expanded(False)
    execution.set_details_expanded(True)
    assert execution.detail_tabs.currentIndex() == 2
    assert execution.selected_scope_identity == selected_scope
    assert workspace.graph_tab_active

    assert workspace.graph_tabs.count() == 1
    assert workspace.debug_tabs.isHidden()
    assert workspace.debug_tabs.count() == 2
    assert workspace.debug_tabs.widget(1) is workspace.run_debug_panel
    workspace.debug_button.click()
    assert not workspace.debug_tabs.isHidden()
    workspace.debug_tabs.setCurrentWidget(workspace.run_debug_panel)
    assert workspace.run_debug_panel._active
    workspace._debug_run_id = execution.snapshot.run_id
    workspace._debug_selected("child-01", "/do/0/work", (0,))
    assert workspace.run_debug_panel._run_id == "run-01"
    assert workspace.run_debug_panel._execution_id == "child-01"
    workspace._debug_selected("unverified-child", "/do/0/work", (0,))
    assert workspace.run_debug_panel._execution_id is None
    workspace.debug_button.click()
    assert workspace.debug_tabs.isHidden()
    assert workspace.run_details_panel.isHidden()
    workspace.run_details_toggle_button.click()
    assert not workspace.run_details_panel.isHidden()
    workspace.run_details_tabs.setCurrentIndex(1)
    workspace.run_details_toggle_button.click()
    workspace.run_details_toggle_button.click()
    assert workspace.run_details_tabs.currentIndex() == 1
    assert workspace.graph_tabs.currentWidget() is workspace.graph_page
    workspace.close()


def test_workflow_execution_evidence_layout_defaults_to_v1_presentation() -> None:
    application = _app()
    v1 = WorkflowExecutionV2Widget()
    v1.resize(900, 560)
    v1.show()
    _process_layout(application)
    assert not v1.detail_tabs.isHidden()
    assert v1.details_toggle_button.isHidden()
    v1_splitter = v1.findChild(QSplitter, "workflowExecutionInspectorSplitter")
    assert v1_splitter is not None
    v1_sizes = v1_splitter.sizes()
    assert v1_sizes[0] > v1_sizes[1] > 0
    v1_ratio = v1_sizes[0] / v1_sizes[1]

    v2 = WorkflowExecutionV2Widget(presentation_mode="v2")
    v2.resize(900, 560)
    v2.show()
    _process_layout(application)
    assert v2.detail_tabs.isHidden()
    assert not v2.details_toggle_button.isHidden()
    v2.set_details_expanded(True)
    _process_layout(application)
    v2_splitter = v2.findChild(QSplitter, "workflowExecutionInspectorSplitter")
    assert v2_splitter is not None
    v2_sizes = v2_splitter.sizes()
    assert v2_sizes[0] > v2_sizes[1] > 0
    assert v2_sizes[0] / v2_sizes[1] > v1_ratio + 0.5
    v1.close()
    v2.close()


def test_v2_definition_graph_stays_in_small_main_window_and_scrolls_when_needed() -> None:
    from tests.test_console_composer_v2_layout import _close_fake_v2_window
    from tests.test_console_v2_main_window import (
        FakeSettings,
        _make_v2_workflow_ready,
        _window,
    )

    application = _app()
    window, _client, runtime, _probe, _settings = _window("v2", appearance_settings=FakeSettings())
    try:
        window.resize(900, 600)
        window.show()
        _make_v2_workflow_ready(runtime)
        window.workflow_button.click()
        feature = window._workflow_feature
        feature.navigation.definitions_button.click()
        editor = feature.definition_editor
        source = (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: compact, version: 1.0.0}\n"
            "evaluate: {language: jq, mode: strict}\n"
            "do:\n  - first: {set: {value: before}}\n"
            "  - second: {set: {value: after}}\n"
        )
        editor.begin_new_draft()
        editor.yaml_editor.setPlainText(source)
        assert editor.graph_widget.set_source(source)
        for _ in range(3):
            application.processEvents()

        graph_view = editor.graph_widget.graph_view
        assert graph_view.height() <= graph_view.parentWidget().height()
        graph_bounds = editor.graph_widget.graph_scene.itemsBoundingRect()
        viewport = graph_view.viewport().rect()
        if graph_bounds.height() * graph_view._minimum_zoom > viewport.height():
            scroll_bar = graph_view.verticalScrollBar()
            assert scroll_bar.maximum() > scroll_bar.minimum()
        else:
            visible_graph = graph_view.mapFromScene(graph_bounds).boundingRect()
            assert viewport.adjusted(-2, -2, 2, 2).contains(visible_graph)
    finally:
        _close_fake_v2_window(window, runtime, application)


def test_v1_workflow_editor_layout_remains_tabbed_and_navigation_toggle_is_distinct() -> None:
    _app()
    editor = WorkflowDefinitionEditorWidget(
        session=DefinitionEditingSession(),
        definition_list_widget=WorkflowDefinitionListWidget(),
    )
    assert editor.draft_tabs.count() == 2
    assert not editor.draft_tabs.tabBar().isHidden()
    assert not editor.graph_widget.properties_panel.isHidden()
    assert editor.graph_widget.graph_view.minimumWidth() == 300
    assert editor.graph_widget.graph_view.minimumHeight() == 240
    editor.close()

    header = V2Header()
    states: list[bool] = []
    header.navigation_toggled.connect(states.append)
    navigation = header.navigation_toggle_button
    assert navigation.text() != header.settings_button.text()
    assert navigation.isChecked()
    navigation.click()
    assert states == [False]
    assert not navigation.isChecked()
    navigation.click()
    assert states == [False, True]
    header.close()


def test_v2_navigation_toggle_theme_states_have_contrasting_colors() -> None:
    for scheme in ("light", "dark"):
        theme = theme_for_scheme(scheme)
        stylesheet = stylesheet_for_v2_theme(theme)
        selector = "QToolButton#v2NavigationToggle"
        for state in ("", ":hover", ":pressed", ":checked", ":disabled"):
            assert f"{selector}{state}" in stylesheet
        assert (
            _contrast_ratio(theme.tokens.text.name(), theme.tokens.alternate_surface.name()) >= 4.5
        )
        assert _contrast_ratio(theme.tokens.text.name(), theme.tokens.button_hover.name()) >= 4.5
        assert (
            _contrast_ratio(theme.tokens.selection_text.name(), theme.tokens.selection.name())
            >= 4.5
        )
        assert (
            _contrast_ratio(
                theme.tokens.disabled_text.name(), theme.tokens.alternate_surface.name()
            )
            >= 3.0
        )
