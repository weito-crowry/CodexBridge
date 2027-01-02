from __future__ import annotations

from PySide6.QtWidgets import QApplication

from codex_bridge.console.workflow_saved_run_dialog import (
    SavedWorkflowRevision,
    SavedWorkflowRunDialog,
)


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _revision(*, input_schema_json: str | None = None) -> SavedWorkflowRevision:
    return SavedWorkflowRevision(
        definition_id="00000000-0000-4000-8000-000000000001",
        revision=2,
        document_name="Historical recipe",
        has_contract=input_schema_json is not None,
        max_live_codex_jobs=3,
        input_schema_json=input_schema_json,
    )


def test_saved_run_dialog_displays_the_pinned_revision_and_contract_schema(
    tmp_path,
) -> None:
    _app()
    dialog = SavedWorkflowRunDialog(
        _revision(input_schema_json='{"type": "object", "properties": {}}'),
        [str(tmp_path)],
    )
    assert dialog.name_label.text() == "Historical recipe"
    assert dialog.revision_label.text() == "2"
    assert dialog.job_profile_label.text() == "3"
    assert dialog.contract_schema_group.isVisible() is False
    dialog.show()
    assert dialog.contract_schema_group.isVisible()
    assert '"type": "object"' in dialog.contract_schema_view.toPlainText()
    dialog.force_close()


def test_saved_run_dialog_requires_an_absolute_existing_workspace(tmp_path) -> None:
    _app()
    dialog = SavedWorkflowRunDialog(_revision(), [])
    dialog.workspace_edit.setText(str(tmp_path / "missing"))
    assert dialog.collect_input() == (None, "workspace_invalid")

    dialog.workspace_edit.setText(str(tmp_path))
    assert dialog.collect_input() == (
        {"workspace_root": str(tmp_path.resolve()), "input": {}},
        None,
    )
    dialog.force_close()


def test_saved_run_dialog_rejects_duplicate_keys_nonfinite_and_non_object_input(tmp_path) -> None:
    _app()
    dialog = SavedWorkflowRunDialog(_revision(), [])
    dialog.workspace_edit.setText(str(tmp_path))
    cases = (
        ('{"x": 1, "x": 2}', "input_invalid"),
        ('{"x": NaN}', "input_invalid"),
        ("[1, 2]", "input_object_required"),
    )
    for source, expected_error in cases:
        dialog.input_editor.setPlainText(source)
        payload, error = dialog.collect_input()
        assert payload is None
        assert error == expected_error
    dialog.force_close()


def test_saved_run_dialog_rejects_input_above_client_request_budget(tmp_path) -> None:
    _app()
    dialog = SavedWorkflowRunDialog(_revision(), [])
    dialog.workspace_edit.setText(str(tmp_path))
    dialog.input_editor.setPlainText('{"value":"' + "x" * (96 * 1024) + '"}')
    assert dialog.collect_input() == (None, "request_too_large")
    dialog.force_close()


def test_saved_run_dialog_debug_start_is_opt_in_and_carries_initial_breakpoints(tmp_path) -> None:
    _app()
    dialog = SavedWorkflowRunDialog(_revision(), [])
    dialog.workspace_edit.setText(str(tmp_path))
    payload, error = dialog.collect_input()
    assert error is None
    assert payload == {"workspace_root": str(tmp_path.resolve()), "input": {}}

    dialog.debug_enabled.setChecked(True)
    dialog.initial_breakpoints_editor.setPlainText(
        '[{"node_pointer":"/do/0/agent","scope":"do"},'
        '{"node_pointer":"/do/1/agent","enabled":false}]'
    )
    payload, error = dialog.collect_input()
    assert error is None
    assert payload is not None
    assert payload["debug"] == {
        "enabled": True,
        "initial_breakpoints": [
            {"node_pointer": "/do/0/agent", "scope": "do", "enabled": True},
            {"node_pointer": "/do/1/agent", "enabled": False},
        ],
    }

    dialog.initial_breakpoints_editor.setPlainText(
        '[{"node_pointer":"/do/0/agent"},{"node_pointer":"/do/0/agent"}]'
    )
    payload, error = dialog.collect_input()
    assert payload is None
    assert error == "debug_options_invalid"
    dialog.force_close()


def test_saved_run_dialog_closes_without_contract_schema_when_contract_is_absent() -> None:
    _app()
    dialog = SavedWorkflowRunDialog(_revision(), [])
    dialog.show()
    assert dialog.contract_schema_group.isHidden()
    dialog.force_close()
