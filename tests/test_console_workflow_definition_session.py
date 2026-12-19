from __future__ import annotations

from codex_bridge.console.workflow_definition_session import (
    DefinitionDraftValue,
    DefinitionEditingSession,
)
from codex_bridge.console.workflow_definitions_dialog import WorkflowDefinitionsDialog


def test_v1_dialog_edits_the_injected_common_session() -> None:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    session = DefinitionEditingSession()
    dialog = WorkflowDefinitionsDialog(session=session)
    dialog.begin_new_draft()
    dialog.yaml_editor.setPlainText("document:\n  name: shared\n")
    app.processEvents()

    assert session.draft.source_yaml == "document:\n  name: shared\n"
    assert session.is_dirty

    dialog.force_close()


def test_definition_session_tracks_dirty_against_baseline_and_graph_fragment() -> None:
    session = DefinitionEditingSession()
    session.begin_new_draft()

    assert not session.is_dirty

    session.set_draft(
        DefinitionDraftValue(
            source_yaml="document:\n  name: draft\n",
            max_live_codex_jobs=2,
            has_contract=True,
            contract_json='{"input_schema": {"type": "object"}}',
        )
    )
    assert session.is_dirty

    session.set_draft(session.baseline)
    assert not session.is_dirty
    session.set_graph_fragment_pending(True)
    assert session.is_dirty
    assert session.snapshot().graph_fragment_pending


def test_definition_session_ignores_crlf_lf_only_dirty_difference_and_keeps_raw_values() -> None:
    session = DefinitionEditingSession()
    source = "document:\r\n  name: saved\r\ndo:\r\n  - step: {set: {value: 1}}\r\n"
    line_normalized = source.replace("\r\n", "\n")
    etag = '"workflow-definition-v2-' + "e" * 64 + '"'
    session.load_revision(
        definition_id="00000000-0000-4000-8000-000000000001",
        latest_revision=1,
        selected_revision=1,
        etag=etag,
        draft=DefinitionDraftValue(source),
        document_name="saved",
        input_schema_json=None,
    )

    session.set_draft(DefinitionDraftValue(line_normalized))
    assert not session.is_dirty
    assert session.baseline is not None
    assert session.baseline.source_yaml == source
    assert session.draft.source_yaml == line_normalized
    assert session.etag == etag

    session.set_draft(DefinitionDraftValue(line_normalized + "# actual edit\n"))
    assert session.is_dirty


def test_latest_revision_refresh_keeps_selected_revision_and_edit_draft() -> None:
    session = DefinitionEditingSession()
    original = DefinitionDraftValue(
        source_yaml="document:\n  name: old\n",
        max_live_codex_jobs=1,
        has_contract=False,
        contract_json="",
    )
    session.load_revision(
        definition_id="00000000-0000-4000-8000-000000000001",
        latest_revision=3,
        selected_revision=2,
        etag='"workflow-definition-v2-' + "a" * 64 + '"',
        draft=original,
        document_name="old",
        input_schema_json=None,
    )

    assert session.selected_revision_read_only
    assert not session.is_dirty

    edited = DefinitionDraftValue(
        source_yaml="document:\n  name: local edit\n",
        max_live_codex_jobs=1,
        has_contract=False,
        contract_json="",
    )
    session.set_draft(edited)
    session.update_latest_revision(4)

    snapshot = session.snapshot()
    assert snapshot.selected_revision == 2
    assert snapshot.latest_revision == 4
    assert snapshot.draft == edited
    assert snapshot.read_only
    assert session.is_dirty


def test_definition_session_save_requires_latest_revision_and_no_fragment_or_busy_state() -> None:
    session = DefinitionEditingSession()
    session.load_revision(
        definition_id="00000000-0000-4000-8000-000000000001",
        latest_revision=2,
        selected_revision=2,
        etag='"workflow-definition-v2-' + "b" * 64 + '"',
        draft=DefinitionDraftValue("document:\n  name: saved\n", 1, False, ""),
        document_name="saved",
        input_schema_json=None,
    )
    assert session.can_save

    session.set_graph_fragment_pending(True)
    assert not session.can_save
    session.set_graph_fragment_pending(False)

    session.set_definition_busy(True)
    assert not session.can_save
    session.set_definition_busy(False)

    session.update_latest_revision(3)
    assert session.selected_revision_read_only
    assert not session.can_save


def test_definition_session_rejects_duplicate_contract_keys_and_non_finite_numbers() -> None:
    session = DefinitionEditingSession()
    session.begin_new_draft()
    session.set_draft(
        DefinitionDraftValue(
            source_yaml="document:\n  name: test\n",
            has_contract=True,
            contract_json='{"x": 1, "x": 2}',
        )
    )
    assert session.draft_payload() == (None, "invalid_contract_json")

    session.set_draft(
        DefinitionDraftValue(
            source_yaml="document:\n  name: test\n",
            has_contract=True,
            contract_json='{"x": NaN}',
        )
    )
    assert session.draft_payload() == (None, "invalid_contract_json")


def test_definition_session_marks_validation_stale_after_source_changes() -> None:
    session = DefinitionEditingSession()
    session.begin_new_draft()
    session.set_draft(DefinitionDraftValue("document:\n  name: checked\n"))
    fingerprint = session.draft_fingerprint()
    assert session.apply_validation_response(
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
        fingerprint=fingerprint,
    )
    assert session.snapshot().validation_status == "validated"

    session.set_draft(DefinitionDraftValue("document:\n  name: edited\n"))
    assert session.snapshot().validation_status == "stale"
    assert not session.apply_validation_response(
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
        fingerprint=fingerprint,
    )


def test_definition_session_loads_only_matching_revision_with_valid_etag() -> None:
    session = DefinitionEditingSession()
    definition_id = "00000000-0000-4000-8000-000000000001"
    payload = {
        "definition_id": definition_id,
        "revision": 2,
        "etag": '"workflow-definition-v2-' + "c" * 64 + '"',
        "source_yaml": "document:\n  name: saved\n",
        "max_live_codex_jobs": 2,
        "document_name": "saved",
    }
    assert session.load_revision_payload(
        payload,
        definition_id=definition_id,
        latest_revision=3,
        selected_revision=2,
    )
    assert session.read_only
    assert not session.is_dirty

    invalid = dict(payload, etag="unvalidated")
    assert not session.load_revision_payload(
        invalid,
        definition_id=definition_id,
        latest_revision=3,
        selected_revision=2,
    )
    assert session.etag == payload["etag"]


def test_definition_session_discard_restores_baseline_or_clears_new_draft() -> None:
    session = DefinitionEditingSession()
    baseline = DefinitionDraftValue("document:\n  name: baseline\n")
    session.load_revision(
        definition_id="00000000-0000-4000-8000-000000000001",
        latest_revision=1,
        selected_revision=1,
        etag='"workflow-definition-v2-' + "d" * 64 + '"',
        draft=baseline,
        document_name="baseline",
        input_schema_json=None,
    )
    session.set_draft(DefinitionDraftValue("edited"))
    session.set_graph_fragment_pending(True)
    session.discard_draft()
    assert session.draft == baseline
    assert not session.is_dirty
    assert session.current_definition_id == "00000000-0000-4000-8000-000000000001"

    session.begin_new_draft()
    session.set_draft(DefinitionDraftValue("new"))
    session.discard_draft()
    assert session.draft_kind == "none"
    assert session.current_definition_id is None
