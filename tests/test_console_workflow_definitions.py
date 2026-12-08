from __future__ import annotations

import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codex_bridge.console.workflow_definitions_dialog import WorkflowDefinitionsDialog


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

    dialog.contract_editor.setReadOnly(False)
    dialog.contract_editor.clear()
    payload, error = dialog.draft_payload()
    assert payload is None
    assert error == "contract_required"
    dialog.force_close()


def test_saved_revision_run_button_requires_clean_loaded_revision_and_ready_bridge() -> None:
    _app()
    dialog = WorkflowDefinitionsDialog()
    definition_id = "00000000-0000-4000-8000-000000000001"
    dialog.set_saved_run_availability(bridge_ready=True, busy=False)
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.load_revision(
        _revision_payload(definition_id, 2),
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=2,
    )
    assert dialog.run_saved_revision_button.isEnabled()
    dialog.yaml_editor.appendPlainText("# draft")
    assert dialog.is_dirty
    assert not dialog.run_saved_revision_button.isEnabled()
    dialog.yaml_editor.setPlainText("document:\n  name: original\n")
    assert dialog.run_saved_revision_button.isEnabled()
    dialog.set_definition_busy(True)
    assert not dialog.run_saved_revision_button.isEnabled()
    dialog.set_definition_busy(False)
    dialog.set_mutation_state(in_flight=True)
    assert not dialog.run_saved_revision_button.isEnabled()
    dialog.clear_mutation_state()
    dialog.set_saved_run_availability(bridge_ready=False, busy=False)
    assert not dialog.run_saved_revision_button.isEnabled()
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
