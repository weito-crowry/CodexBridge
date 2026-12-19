from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsTextItem, QMessageBox

from codex_bridge.console.workflow_definitions_dialog import WorkflowDefinitionsDialog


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
