from __future__ import annotations

from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget

from codex_bridge.console.appearance import theme_for_scheme
from codex_bridge.console.history_data import TimelineEntry
from codex_bridge.console.v2.appearance import stylesheet_for_v2_theme
from codex_bridge.console.v2.shell import V2Header
from codex_bridge.console.v2.workflow_widgets import WorkflowWorkspacePage
from codex_bridge.console.widgets import HistoryPane
from codex_bridge.console.workflow_definition_session import DefinitionEditingSession
from codex_bridge.console.workflow_definitions_dialog import (
    WorkflowDefinitionEditorWidget,
    WorkflowDefinitionListWidget,
)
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

    short_entry = TimelineEntry("turn-2", "user-2", "User", "You", "Hi", None, ())
    pane.set_mode("Conversation")
    pane.set_timeline((short_entry,), turn_statuses={"turn-2": "completed"})
    _process_layout(application)
    short_row = pane._timeline_row_widgets[("card", "turn-2", "user-2")]
    short_container = short_row.findChild(QFrame, "conversationUserMessageContainer")
    short_metadata = short_row.findChild(QLabel, "conversationTurnMetadata")
    assert short_container is not None and short_metadata is not None
    assert short_metadata.height() >= short_metadata.fontMetrics().height()
    assert (
        short_metadata.fontMetrics().horizontalAdvance(short_metadata.text())
        <= short_metadata.width()
    )
    pane.close()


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
    assert workspace.run_details_panel.isHidden()
    workspace.run_details_toggle_button.click()
    assert not workspace.run_details_panel.isHidden()
    workspace.run_details_tabs.setCurrentIndex(1)
    workspace.run_details_toggle_button.click()
    workspace.run_details_toggle_button.click()
    assert workspace.run_details_tabs.currentIndex() == 1
    assert workspace.graph_tabs.currentWidget() is workspace.graph_page
    workspace.close()


def test_v2_definition_graph_fits_small_main_window_without_clipping() -> None:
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
        visible_graph = graph_view.mapFromScene(
            editor.graph_widget.graph_scene.itemsBoundingRect()
        ).boundingRect()
        assert graph_view.viewport().rect().adjusted(-2, -2, 2, 2).contains(visible_graph)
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
