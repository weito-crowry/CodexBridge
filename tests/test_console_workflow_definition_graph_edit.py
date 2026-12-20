from __future__ import annotations

from collections import Counter
from pathlib import Path

from PySide6.QtCore import QRectF, QSettings, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsPathItem, QGraphicsTextItem, QMessageBox

from codex_bridge.console.i18n import initialize_language, language
from codex_bridge.console.workflow_definitions_dialog import WorkflowDefinitionsDialog
from codex_bridge.console.workflow_graph_presentation import shape_connection_points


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

    path_items = {
        (
            str(item.data(0)),
            str(item.data(1)),
            str(item.data(2)),
            str(item.data(3)),
        ): item
        for item in widget.graph_scene.items()
        if isinstance(item, QGraphicsPathItem)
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
        start, end = shape_connection_points(
            source_item.shape(),
            source_item.sceneBoundingRect(),
            target_item.shape(),
            target_item.sceneBoundingRect(),
        )
        path = path_items[edge_key].path()
        actual_start = path.elementAt(0)
        actual_end = path.elementAt(path.elementCount() - 1)
        assert (actual_start.x, actual_start.y) == (start.x(), start.y())
        assert (actual_end.x, actual_end.y) == (end.x(), end.y())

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
