from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QGraphicsPathItem, QMessageBox, QWidget

from codex_bridge.console.i18n import tr
from codex_bridge.console.workflow_definition_session import DefinitionEditingSession
from codex_bridge.console.workflow_definitions_dialog import (
    WorkflowDefinitionEditorWidget,
    WorkflowDefinitionListWidget,
    WorkflowDefinitionsDialog,
)
from codex_bridge.console.workflow_graph_presentation import WorkflowEdgeSelection


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _revision_payload(
    definition_id: str, revision: int, *, contract: dict[str, object] | None = None
) -> dict[str, object]:
    payload: dict[str, object] = {
        "definition_id": definition_id,
        "revision": revision,
        "etag": '"workflow-definition-v2-' + "a" * 64 + '"',
        "source_yaml": "document:\n  name: original\n",
        "max_live_codex_jobs": 2,
        "document_name": "original",
        "created_at": "2026-12-01T00:00:00+00:00",
        "source_sha256": "b" * 64,
        "canonical_sha256": "c" * 64,
    }
    if contract is not None:
        payload["contract"] = contract
        payload["contract_version"] = 2
        payload["contract_sha256"] = "d" * 64
        payload["binding_digest"] = "e" * 64
    return payload


def test_saved_definitions_dialog_lists_and_deduplicates_pages() -> None:
    _app()
    dialog = WorkflowDefinitionsDialog()
    assert isinstance(dialog, QDialog)
    assert isinstance(dialog.editor, QWidget)
    assert not isinstance(dialog.editor, QDialog)
    assert dialog.editor.draft_tabs.currentIndex() == 0
    rows = [
        {
            "definition_id": "definition-one",
            "document_name": "Recipe A",
            "latest_revision": 3,
            "updated_at": "2026-12-01T00:00:00+00:00",
        },
        {
            "definition_id": "definition-two",
            "document_name": "Recipe B",
            "latest_revision": 1,
            "updated_at": "2026-12-02T00:00:00+00:00",
        },
    ]
    dialog.set_definition_rows(rows, "v1:next", append=False)
    dialog.set_definition_rows(
        [rows[1], {**rows[0], "document_name": "changed"}], None, append=True
    )

    assert dialog.splitter.count() == 2
    assert dialog.definition_list.count() == 2
    assert dialog.load_more_button.isEnabled() is False
    assert dialog.definition_list.item(0).data(Qt.ItemDataRole.UserRole) == "definition-one"
    dialog.force_close()


def test_definition_editor_accepts_job_limit_ten() -> None:
    _app()
    dialog = WorkflowDefinitionsDialog()
    dialog.begin_new_draft()

    assert dialog.job_count_spin.maximum() == 10
    dialog.job_count_spin.setValue(10)
    assert dialog.job_count_spin.value() == 10
    assert dialog.session.draft.max_live_codex_jobs == 10

    dialog.force_close()


def test_rejected_list_selection_restore_is_invalidated_by_rebuild_and_hide() -> None:
    app = _app()
    definition_list = WorkflowDefinitionListWidget()
    rows = [
        {
            "definition_id": definition_id,
            "document_name": definition_id,
            "latest_revision": 1,
            "updated_at": "2026-12-01T00:00:00+00:00",
        }
        for definition_id in ("definition-one", "definition-two", "definition-three")
    ]
    definition_list.set_definition_rows(rows, None, append=False)
    definition_list.select_list_definition("definition-one")
    definition_list.show()
    app.processEvents()

    def reject_selection(_definition_id: str) -> None:
        definition_list.select_list_definition("definition-one")

    definition_list.definition_selected.connect(reject_selection)
    second_item = definition_list._item_for_definition("definition-two")
    assert second_item is not None
    QTest.mouseClick(
        definition_list.definition_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=definition_list.definition_list.visualItemRect(second_item).center(),
    )
    assert definition_list._selection_restore_timer.isActive()

    definition_list.definition_selected.disconnect(reject_selection)
    definition_list.set_definition_rows([rows[0], rows[2]], None, append=False)
    third_item = definition_list._item_for_definition("definition-three")
    assert third_item is not None
    QTest.mouseClick(
        definition_list.definition_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=definition_list.definition_list.visualItemRect(third_item).center(),
    )
    app.processEvents()

    assert not definition_list._selection_restore_timer.isActive()
    assert definition_list.selected_definition_id == "definition-three"
    current_item = definition_list.definition_list.currentItem()
    assert current_item is not None
    assert current_item.data(Qt.ItemDataRole.UserRole) == "definition-three"
    assert [
        item.data(Qt.ItemDataRole.UserRole)
        for item in definition_list.definition_list.selectedItems()
    ] == ["definition-three"]

    definition_list.select_list_definition("definition-one")
    definition_list.definition_selected.connect(reject_selection)
    definition_list.set_definition_rows(rows, None, append=False)
    second_item = definition_list._item_for_definition("definition-two")
    assert second_item is not None
    QTest.mouseClick(
        definition_list.definition_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=definition_list.definition_list.visualItemRect(second_item).center(),
    )
    assert definition_list._selection_restore_timer.isActive()
    definition_list.hide()
    assert not definition_list._selection_restore_timer.isActive()
    app.processEvents()
    assert definition_list.selected_definition_id == "definition-one"
    definition_list.close()


def test_saved_definitions_dialog_close_confirmation_and_force_close_contract(
    monkeypatch,
) -> None:
    _app()
    dialog = WorkflowDefinitionsDialog()
    dialog.begin_new_draft()
    dialog.yaml_editor.setPlainText("document:\n  name: Keep draft\n")
    prompts: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args: prompts.append(args) or QMessageBox.StandardButton.No,
    )
    dialog.show()

    assert not dialog.close()
    assert dialog.isVisible()
    assert dialog.editor.is_dirty
    assert len(prompts) == 1
    assert prompts[0][1] == "Discard unsaved definition"

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.Yes,
    )
    assert dialog.close()
    assert not dialog.isVisible()

    forced = WorkflowDefinitionsDialog()
    forced.begin_new_draft()
    forced.yaml_editor.setPlainText("document:\n  name: Force close\n")

    def reject_confirmation(*_args: object) -> None:
        raise AssertionError("force_close asked for confirmation")

    monkeypatch.setattr(QMessageBox, "question", reject_confirmation)
    forced.show()
    forced.force_close()
    assert not forced.isVisible()


def test_saved_definition_new_draft_keeps_yaml_and_optional_contract_semantics() -> None:
    _app()
    dialog = WorkflowDefinitionsDialog()
    dialog.begin_new_draft()
    source = "document:\n  name: exact text\n# keep spacing\n"
    dialog.yaml_editor.setPlainText(source)

    payload, error = dialog.draft_payload()
    assert error is None
    assert payload == {"source_yaml": source, "max_live_codex_jobs": 1}
    assert dialog.is_dirty

    dialog.contract_checkbox.setChecked(True)
    contract_text = '{\n  "future_field": {"keep": true}\n}\n'
    dialog.contract_editor.setPlainText(contract_text)
    payload, error = dialog.draft_payload()
    assert error is None
    assert payload is not None
    assert payload["contract"] == {"future_field": {"keep": True}}
    assert json.loads(json.dumps(payload["contract"])) == {"future_field": {"keep": True}}
    assert dialog.current_definition_id is None
    dialog.force_close()


def test_saved_definition_revision_is_read_only_and_contract_cannot_be_removed() -> None:
    _app()
    dialog = WorkflowDefinitionsDialog()
    definition_id = "00000000-0000-4000-8000-000000000001"
    dialog.set_definition_rows(
        [
            {
                "definition_id": definition_id,
                "document_name": "Recipe",
                "latest_revision": 2,
                "updated_at": "2026-12-02T00:00:00+00:00",
            }
        ],
        None,
        append=False,
    )
    contract = {"version": 1, "future_contract_field": "preserve"}
    assert dialog.load_revision(
        _revision_payload(definition_id, 1, contract=contract),
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=1,
    )
    assert dialog.yaml_editor.isReadOnly()
    assert dialog.revision_spin.value() == 1
    assert dialog.latest_revision_label.text() == "2"
    assert dialog.etag == '"workflow-definition-v2-' + "a" * 64 + '"'

    saved_contract_text = dialog.contract_editor.toPlainText()
    dialog.contract_editor.setReadOnly(False)
    dialog.contract_editor.clear()
    assert dialog.contract_editor.toPlainText() == saved_contract_text
    payload, error = dialog.draft_payload()
    assert error is None
    assert payload is not None and payload["contract"] == contract
    dialog.force_close()


def test_saved_revision_run_button_requires_clean_loaded_revision_and_ready_bridge() -> None:
    _app()
    dialog = WorkflowDefinitionsDialog()
    definition_id = "00000000-0000-4000-8000-000000000001"
    dialog.set_saved_run_availability(bridge_ready=True, busy=False)
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == tr(
        "Load a saved definition revision before running it"
    )
    assert dialog.load_revision(
        _revision_payload(definition_id, 2),
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=2,
    )
    assert dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == ""
    dialog.set_saved_run_availability(
        bridge_ready=True,
        busy=False,
        reason="definition_selection_mismatch",
    )
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == tr(
        "Select the saved definition that is currently loaded"
    )
    dialog.set_saved_run_availability(bridge_ready=True, busy=False)
    assert dialog.run_saved_revision_button.isEnabled()
    dialog.yaml_editor.appendPlainText("# draft")
    assert dialog.is_dirty
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == tr(
        "Save or discard draft changes before running the saved revision"
    )
    dialog.yaml_editor.setPlainText("document:\n  name: original\n")
    assert dialog.run_saved_revision_button.isEnabled()
    dialog.set_definition_busy(True)
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == tr(
        "Wait for the saved revision to finish loading"
    )
    dialog.set_definition_busy(False)
    dialog.set_mutation_state(in_flight=True)
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == tr(
        "Resolve the pending definition save before running"
    )
    dialog.clear_mutation_state()
    dialog.set_saved_run_availability(bridge_ready=False, busy=False)
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == tr("Bridge unavailable")
    dialog.set_saved_run_availability(
        bridge_ready=False,
        busy=False,
        reason="authentication_unavailable",
    )
    assert dialog.run_saved_revision_button.toolTip() == tr("Bridge authentication is unavailable")
    dialog.set_saved_run_availability(bridge_ready=True, busy=True)
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == tr(
        "A saved revision run is already in progress"
    )
    dialog.force_close()


def test_graph_tab_drills_into_scope_and_applies_one_undoable_yaml_value() -> None:
    app = _app()
    dialog = WorkflowDefinitionsDialog()
    dialog.begin_new_draft()
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: "graph 🌟", version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - outer:
      do:
        - inner: {set: {value: before, unknown: keep}}
"""
    dialog.yaml_editor.setPlainText(source)
    assert dialog.graph_widget.model is None
    dialog.show()

    dialog.draft_tabs.setCurrentWidget(dialog.graph_widget)
    app.processEvents()
    graph_widget = dialog.graph_widget
    assert graph_widget.model is not None
    assert graph_widget.model.source_yaml == source
    assert any(isinstance(item, QGraphicsPathItem) for item in graph_widget.graph_scene.items())
    zoom_before = graph_widget.graph_view.zoom_level
    graph_widget.graph_view.zoom_by(1.2)
    assert graph_widget.graph_view.zoom_level > zoom_before
    outer_item = graph_widget.node_items["/do/0/outer"]
    outer_center = graph_widget.graph_view.mapFromScene(outer_item.sceneBoundingRect().center())
    QTest.mouseClick(
        graph_widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=outer_center
    )
    assert "outer" in graph_widget.node_identity_label.text()
    view = graph_widget.graph_view
    QTest.mousePress(view.viewport(), Qt.MouseButton.MiddleButton, pos=QPoint(30, 30))
    assert view.cursor().shape() == Qt.CursorShape.ClosedHandCursor
    QTest.mouseMove(view.viewport(), QPoint(44, 42))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.MiddleButton, pos=QPoint(44, 42))
    assert view.cursor().shape() != Qt.CursorShape.ClosedHandCursor
    fingerprint = dialog.draft_fingerprint()
    assert dialog.set_validation_result(
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
        fingerprint=fingerprint,
    )
    graph_widget.select_node("/do/0/outer")
    graph_widget.open_child_scope_button.click()
    assert graph_widget.current_scope_pointer == "/do/0/outer/do"
    graph_widget.select_node("/do/0/outer/do/0/inner")

    property_item = next(
        graph_widget.property_list.item(index)
        for index in range(graph_widget.property_list.count())
        if graph_widget.property_list.item(index).data(Qt.ItemDataRole.UserRole) == ("set", "value")
    )
    graph_widget.property_list.setCurrentItem(property_item)
    graph_widget.property_editor.setPlainText("after")
    dialog.draft_tabs.setCurrentIndex(0)
    assert dialog.draft_tabs.currentWidget() is graph_widget
    assert graph_widget.discard_fragment_button.isEnabled()
    graph_widget.discard_fragment_button.click()
    assert graph_widget.property_editor.toPlainText() == "before"
    graph_widget.property_editor.setPlainText("after")
    graph_widget.apply_button.click()
    QTest.qWait(180)

    changed = source.replace("value: before", "value: after")
    assert dialog.yaml_editor.toPlainText() == changed
    assert "unknown: keep" in dialog.yaml_editor.toPlainText()
    assert dialog.is_dirty
    assert "stale" in dialog.validation_label.text().lower()
    dialog.yaml_editor.undo()
    assert dialog.yaml_editor.toPlainText() == source
    dialog.force_close()


def test_graph_property_editor_obeys_read_only_revision_and_unknown_save_lock() -> None:
    app = _app()
    dialog = WorkflowDefinitionsDialog()
    definition_id = "00000000-0000-4000-8000-000000000001"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - update: {set: {value: before}}
"""
    payload = _revision_payload(definition_id, 1)
    payload["source_yaml"] = source
    dialog.set_definition_rows(
        [{"definition_id": definition_id, "latest_revision": 2}], None, append=False
    )
    assert dialog.load_revision(
        payload,
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=1,
    )
    dialog.show()
    dialog.draft_tabs.setCurrentWidget(dialog.graph_widget)
    app.processEvents()

    assert dialog.graph_widget.apply_button.isEnabled() is False
    dialog.force_close()
    dialog = WorkflowDefinitionsDialog()
    dialog.begin_new_draft()
    dialog.yaml_editor.setPlainText(source)
    dialog.show()
    dialog.draft_tabs.setCurrentWidget(dialog.graph_widget)
    app.processEvents()
    dialog.set_mutation_state(unknown=True, retry_allowed=True)
    dialog.graph_widget.select_node("/do/0/update")
    item = dialog.graph_widget.property_list.item(0)
    if item is not None:
        dialog.graph_widget.property_list.setCurrentItem(item)
    assert dialog.graph_widget.apply_button.isEnabled() is False
    dialog.clear_mutation_state()
    dialog.set_definition_busy(True)
    assert dialog.graph_widget.apply_button.isEnabled() is False
    dialog.set_definition_busy(False)
    dialog.set_saved_run_availability(bridge_ready=True, busy=True)
    assert dialog.graph_widget.apply_button.isEnabled() is False
    dialog.force_close()


def test_historical_revision_guards_mutations_but_keeps_layout_refresh_available() -> None:
    app = _app()
    editor = WorkflowDefinitionEditorWidget(
        session=DefinitionEditingSession(),
        definition_list_widget=WorkflowDefinitionListWidget(),
        default_tab="graph",
        presentation_mode="v2",
    )
    definition_id = "00000000-0000-4000-8000-000000000003"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - update: {set: {value: before}}
"""
    payload = _revision_payload(definition_id, 1)
    payload["source_yaml"] = source
    editor.set_definition_rows(
        [{"definition_id": definition_id, "latest_revision": 2}], None, append=False
    )
    assert editor.load_revision(
        payload,
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=1,
    )
    editor.show()
    editor.draft_tabs.setCurrentWidget(editor.graph_widget)
    editor._refresh_graph_if_visible()
    QTest.qWait(150)
    widget = editor.graph_widget
    presentation = editor.v2_presentation
    assert presentation is not None
    edit_button = presentation.graph_edit_toggle_button
    pointer = "/do/0/update"

    assert editor._selected_revision_read_only
    assert widget._read_only
    assert not edit_button.isEnabled()
    assert not edit_button.isChecked()
    assert not widget.layout_editing_enabled
    edit_button.click()
    edit_button.setChecked(True)
    presentation.set_graph_edit_controls_expanded(True)
    assert not edit_button.isChecked()
    assert not widget.layout_editing_enabled
    assert widget.layout_source_eligible
    assert widget.layout_refresh_action is not None
    assert widget.layout_refresh_action.isEnabled()
    assert not widget._layout_preview_editable()
    assert widget.select_node(pointer)
    item = widget.node_items[pointer]
    view = widget.graph_view
    view.centerOn(item.sceneBoundingRect().center())
    app.processEvents()
    start = view.mapFromScene(item.sceneBoundingRect().center())
    end = start + QPoint(80, 50)
    original_position = item.pos()
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(end),
        QPointF(view.viewport().mapToGlobal(end)),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    app.sendEvent(view.viewport(), move)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    app.processEvents()
    assert item.pos() == original_position
    prop = widget.property_list.item(0)
    assert prop is not None
    path = prop.data(Qt.ItemDataRole.UserRole)
    assert isinstance(path, tuple)
    widget.property_list.setCurrentItem(prop)
    widget.property_editor.setPlainText("value: changed\n")
    assert widget.property_editor.toPlainText() == "before"
    assert not widget.has_unapplied_property_fragment

    widget._select_display_item("@scope:/do:exit")
    terminal_baseline = widget._terminal_message_baseline
    assert terminal_baseline is not None
    widget.terminal_message_template_editor.setPlainText("blocked terminal message")
    assert widget.terminal_message_template_editor.toPlainText() == terminal_baseline[0]
    assert not widget._terminal_message_dirty
    widget._apply_terminal_message()
    widget._discard_terminal_message()

    editor.yaml_editor.setPlainText(source + "# blocked\n")
    assert editor.yaml_editor.toPlainText() == source
    assert not editor.is_dirty
    widget._layout_reset_all_preview = True
    identity = (widget.current_scope_pointer, pointer)
    widget._layout_preview_positions[identity] = QPointF(820, 640)
    widget._sync_layout_persistence_controls()
    assert widget.layout_save_action is not None and not widget.layout_save_action.isEnabled()
    assert widget.layout_discard_action is not None and not widget.layout_discard_action.isEnabled()
    assert widget.layout_reset_action is not None and not widget.layout_reset_action.isEnabled()
    assert not widget._apply_layout_preview_positions({pointer: QPointF(900, 700)})
    assert not widget._apply_layout_arrangement("align_left")
    assert not widget.reset_layout_preview()
    assert not widget.discard_layout_preview()
    assert not widget.undo_layout_preview()
    assert not widget.redo_layout_preview()
    saved_shape_index = widget.shape_preset_combo.currentIndex()
    widget.shape_preset_combo.setCurrentIndex(widget.shape_preset_combo.findData("hexagon"))
    assert widget.shape_preset_combo.currentIndex() == saved_shape_index
    widget._reset_selected_shape()
    assert item.pos() == original_position
    assert widget._layout_preview_positions[identity] == QPointF(820, 640)
    assert widget._layout_reset_all_preview
    edge_item = next(
        item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem) and item.data(8) is not None
    )
    edge_selection = edge_item.data(8)
    assert isinstance(edge_selection, WorkflowEdgeSelection)
    assert widget.select_edge(edge_selection)
    assert widget._selected_edge == edge_selection

    editor._apply_graph_property(pointer, path, "value: blocked\n", source)
    editor._apply_graph_structure_edit("add_task", {}, source)
    assert not editor._apply_source_candidate(source, source + "# blocked\n", pointer)
    assert editor.yaml_editor.toPlainText() == source
    assert not widget._stale

    latest_payload = _revision_payload(definition_id, 2)
    latest_payload["source_yaml"] = source
    assert editor.load_revision(
        latest_payload,
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=2,
    )
    app.processEvents()
    assert not editor._selected_revision_read_only
    assert not widget._read_only
    assert not editor.yaml_editor.isReadOnly()
    assert edit_button.isEnabled()
    assert not edit_button.isChecked()
    assert not widget.layout_editing_enabled
    assert widget.layout_source_eligible
    assert not widget._layout_preview_editable()
    edit_button.click()
    assert edit_button.isChecked()
    assert widget.layout_editing_enabled
    assert widget._layout_preview_editable()

    historical_payload = _revision_payload(definition_id, 1)
    historical_payload["source_yaml"] = source
    assert editor.load_revision(
        historical_payload,
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=1,
    )
    app.processEvents()
    assert editor._selected_revision_read_only
    assert not edit_button.isEnabled()
    assert not edit_button.isChecked()
    assert not widget.layout_editing_enabled

    assert editor.load_revision(
        latest_payload,
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=2,
    )
    app.processEvents()
    assert not editor._selected_revision_read_only
    assert edit_button.isEnabled()
    assert not edit_button.isChecked()
    assert not widget.layout_editing_enabled
    editor._graph_refresh_timer.stop()
    editor.close()


def test_graph_editor_translation_keys_exist_in_japanese_locale() -> None:
    locale_path = (
        Path(__file__).resolve().parents[1] / "src/codex_bridge/console/locales/ja-JP.json"
    )
    locale = json.loads(locale_path.read_text(encoding="utf-8"))

    assert locale["Graph editor"] == "グラフ編集"
    assert locale["Apply property to YAML"] == "propertyをYAMLへ適用"
    assert locale["Open child scope"] == "子scopeを開く"
    assert locale["Validating saved definition…"] == "保存済み定義を検証中…"
    assert locale["Definition validation succeeded"] == "定義の検証に成功しました"
    assert locale["Bridge authentication is unavailable"] == "Bridgeの認証を利用できません"
    assert (
        locale["Save or discard draft changes before running the saved revision"]
        == "保存済みrevisionを実行する前にdraft変更を保存または破棄してください"
    )
    assert all(
        key in locale
        for key in (
            "Creating workflow definition…",
            "Saving workflow definition…",
            "Starting saved revision…",
            "Definition validation completed with errors",
            "Definition validation response was invalid",
            "Definition validation failed: {p0}",
            "Validation was interrupted",
            "Saved revision run accepted",
            "Saved revision run failed: {p0}",
            "Saved revision execution is disabled",
            "The definition editor has unapplied changes",
            "Apply or discard pending graph changes before running",
            "Open the Workflow definitions view to run a saved revision",
            "The definition editing session is closed",
            "Select the saved definition that is currently loaded",
            "Wait for the saved definition request to finish",
            "Wait for definition validation to finish",
            "Load a saved definition revision before running it",
            "The selected saved revision has no usable identity",
            "Resolve the pending definition save before running",
            "Wait for the saved revision to finish loading",
            "Wait for definition synchronization to finish",
            "Refresh the definition before running it",
            "A saved revision run is already in progress",
            "Saved revision execution is unavailable",
        )
    )


def test_empty_new_draft_shows_yaml_prompt_in_graph_tab() -> None:
    app = _app()
    dialog = WorkflowDefinitionsDialog()
    dialog.begin_new_draft()
    dialog.show()
    dialog.draft_tabs.setCurrentWidget(dialog.graph_widget)
    app.processEvents()

    assert dialog.graph_widget.model is not None
    assert dialog.graph_widget.model.error == "empty_source"
    assert dialog.graph_widget.status_label.text() == tr("Enter Workflow YAML to build the graph")
    dialog.force_close()


def test_saved_definition_validation_fingerprint_becomes_stale_after_edit() -> None:
    _app()
    dialog = WorkflowDefinitionsDialog()
    dialog.begin_new_draft()
    dialog.yaml_editor.setPlainText("document:\n  name: validation\n")
    fingerprint = dialog.draft_fingerprint()
    result = {
        "valid": True,
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
        "max_live_codex_jobs": 1,
    }

    assert dialog.set_validation_result(result, fingerprint=fingerprint)
    assert "Validated" in dialog.validation_label.text()
    dialog.yaml_editor.appendPlainText("# changed")
    assert "stale" in dialog.validation_label.text().lower()
    assert not dialog.set_validation_result(result, fingerprint=fingerprint)
    dialog.force_close()
