from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QFontDatabase, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr
from .workflow_definition_graph_edit import (
    WorkflowGraphStructureEdit,
    add_graph_task,
    add_switch_case,
    delete_graph_task,
    delete_switch_case,
    edit_switch_case,
    move_graph_task,
    rename_graph_task,
    set_graph_continuation,
    set_switch_case_target,
)
from .workflow_definition_graph_model import apply_node_property_fragment
from .workflow_definition_graph_widget import WorkflowDefinitionGraphWidget
from .workflow_saved_run_dialog import SavedWorkflowRevision

_MAX_SOURCE_YAML_BYTES = 64 * 1024
_MAX_HTTP_REQUEST_BYTES = 128 * 1024
_SAFE_ETAG = re.compile(r'^"workflow-definition-v[12]-[0-9a-f]{64}"\Z', re.ASCII)
_SAFE_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


def workflow_definition_error_message(code: str) -> str:
    key = {
        "forbidden": "Saved definition request was not authorized",
        "not_found": "Saved definition was not found",
        "invalid": "Saved definition request is invalid",
        "mutation_conflict": "Saved definition mutation conflicts with an earlier request",
        "precondition_failed": "Saved definition changed on the server; reload it before saving",
        "precondition_required": "The current saved revision is required to create a new revision",
        "workflow_contract_invalid": "The workflow contract is invalid",
        "workflow_contract_required": "A workflow contract is required for this definition",
        "workflow_contract_unavailable": "Workflow contract storage is unavailable",
        "payload_too_large": "Saved definition request exceeded the size limit",
        "response_too_large": "Saved definition response exceeded the size limit",
        "request_too_large": "Saved definition request exceeded the size limit",
        "unapplied_graph_fragment": (
            "Apply or discard the property fragment before validating or saving"
        ),
        "timeout": "Saved definition request timed out",
        "network_error": "Saved definition connection failed",
        "invalid_json": "Saved definition response was invalid",
        "invalid_response": "Saved definition response was invalid",
        "http_error": "Saved definition request failed",
        "internal": "Saved definition request failed",
        "repository_unavailable": "Saved definition storage is unavailable",
        "invalid_source": "Workflow YAML is not valid UTF-8 text",
        "source_too_large": "Workflow YAML exceeds 64 KiB",
        "invalid_profile": "Maximum live Codex jobs must be between 1 and 3",
        "contract_required": "A workflow contract is required",
        "invalid_contract_json": "Workflow contract must be a JSON object",
        "invalid_request": "Saved definition request is invalid",
    }.get(code, "Saved definition request failed")
    return tr(key)


class WorkflowDefinitionsDialog(QDialog):
    """Editor for immutable saved workflow definition revisions."""

    refresh_requested = Signal()
    load_more_requested = Signal()
    new_definition_requested = Signal()
    definition_selected = Signal(str)
    revision_requested = Signal(str, int)
    latest_requested = Signal()
    reload_requested = Signal()
    validate_requested = Signal()
    save_requested = Signal()
    retry_requested = Signal()
    discard_pending_requested = Signal()
    close_requested = Signal()
    run_saved_revision_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Saved workflow definitions"))
        self.setModal(False)
        self.resize(1120, 760)
        self._suppress_changes = False
        self._rows: dict[str, dict[str, object]] = {}
        self._has_more = False
        self._current_definition_id: str | None = None
        self._latest_revision = 0
        self._selected_revision = 0
        self._etag: str | None = None
        self._draft_kind = "none"
        self._baseline: tuple[str, int, bool, str] | None = None
        self._contract_is_saved = False
        self._selected_revision_read_only = False
        self._latest_available = False
        self._mutation_in_flight = False
        self._unknown_mutation = False
        self._definition_busy = False
        self._bridge_ready = False
        self._saved_start_busy = False
        self._document_name: str | None = None
        self._input_schema_json: str | None = None
        self._force_close = False

        root = QVBoxLayout(self)
        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        left = QWidget(self.splitter)
        left_layout = QVBoxLayout(left)
        list_group = QGroupBox(tr("Saved definitions"), left)
        list_layout = QVBoxLayout(list_group)
        self.definition_list = QListWidget(list_group)
        self.definition_list.currentItemChanged.connect(self._selection_changed)
        list_layout.addWidget(self.definition_list, 1)
        list_buttons = QHBoxLayout()
        self.update_button = QPushButton(tr("Update"), list_group)
        self.update_button.clicked.connect(self.refresh_requested.emit)
        self.load_more_button = QPushButton(tr("Load more"), list_group)
        self.load_more_button.clicked.connect(self.load_more_requested.emit)
        self.new_button = QPushButton(tr("New definition"), list_group)
        self.new_button.clicked.connect(self.new_definition_requested.emit)
        list_buttons.addWidget(self.update_button)
        list_buttons.addWidget(self.load_more_button)
        list_layout.addLayout(list_buttons)
        list_layout.addWidget(self.new_button)
        left_layout.addWidget(list_group)
        self.splitter.addWidget(left)

        right = QWidget(self.splitter)
        right_layout = QVBoxLayout(right)
        identity_group = QGroupBox(tr("Definition revision"), right)
        identity_form = QFormLayout(identity_group)
        self.definition_id_label = QLabel(tr("Not available"), identity_group)
        self.definition_id_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.revision_spin = QSpinBox(identity_group)
        self.revision_spin.setRange(1, 1)
        self.revision_spin.setEnabled(False)
        self.revision_spin.valueChanged.connect(self._revision_changed)
        self.latest_revision_label = QLabel(tr("Not available"), identity_group)
        self.latest_button = QPushButton(tr("Latest"), identity_group)
        self.latest_button.clicked.connect(self.latest_requested.emit)
        revision_row = QHBoxLayout()
        revision_row.addWidget(self.revision_spin)
        revision_row.addWidget(self.latest_button)
        identity_form.addRow(tr("Definition ID"), self.definition_id_label)
        identity_form.addRow(tr("Selected revision"), revision_row)
        identity_form.addRow(tr("Latest revision"), self.latest_revision_label)
        right_layout.addWidget(identity_group)

        metadata_group = QGroupBox(tr("Read-only metadata"), right)
        metadata_form = QFormLayout(metadata_group)
        self.metadata_labels: dict[str, QLabel] = {}
        for key, label in (
            ("document_name", tr("Document name")),
            ("created_at", tr("Created")),
            ("source_sha256", tr("Source SHA-256")),
            ("canonical_sha256", tr("Canonical SHA-256")),
            ("contract", tr("Contract metadata")),
        ):
            value = QLabel(tr("Not available"), metadata_group)
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.metadata_labels[key] = value
            metadata_form.addRow(label, value)
        right_layout.addWidget(metadata_group)

        edit_group = QGroupBox(tr("Draft"), right)
        edit_layout = QVBoxLayout(edit_group)
        settings_row = QHBoxLayout()
        settings_row.addWidget(QLabel(tr("Maximum live Codex jobs"), edit_group))
        self.job_count_spin = QSpinBox(edit_group)
        self.job_count_spin.setRange(1, 3)
        self.job_count_spin.valueChanged.connect(self._draft_changed)
        settings_row.addWidget(self.job_count_spin)
        settings_row.addStretch(1)
        self.contract_checkbox = QCheckBox(tr("Provide contract"), edit_group)
        self.contract_checkbox.toggled.connect(self._contract_toggled)
        settings_row.addWidget(self.contract_checkbox)
        edit_layout.addLayout(settings_row)

        self.yaml_editor = QPlainTextEdit(edit_group)
        self.yaml_editor.setPlaceholderText(tr("Enter workflow YAML"))
        self.yaml_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.yaml_editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.yaml_editor.textChanged.connect(self._draft_changed)
        edit_layout.addWidget(QLabel(tr("Workflow YAML"), edit_group))
        edit_layout.addWidget(self.yaml_editor, 3)

        self.contract_editor = QPlainTextEdit(edit_group)
        self.contract_editor.setPlaceholderText(tr("Optional workflow contract JSON"))
        self.contract_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.contract_editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.contract_editor.textChanged.connect(self._draft_changed)
        edit_layout.addWidget(QLabel(tr("Workflow contract JSON"), edit_group))
        edit_layout.addWidget(self.contract_editor, 2)

        self.draft_tabs = QTabWidget(right)
        self.draft_tabs.addTab(edit_group, tr("YAML and contract"))
        self.graph_widget = WorkflowDefinitionGraphWidget(self.draft_tabs)
        self.draft_tabs.addTab(self.graph_widget, tr("Graph editor"))
        self.draft_tabs.currentChanged.connect(self._draft_tab_changed)
        self.graph_widget.refresh_requested.connect(self._refresh_graph_if_visible)
        self.graph_widget.apply_requested.connect(self._apply_graph_property)
        self.graph_widget.structure_edit_requested.connect(self._apply_graph_structure_edit)
        self.graph_widget.draft_changed.connect(self._draft_changed)
        self.graph_widget.yaml_fallback_requested.connect(
            lambda: self.draft_tabs.setCurrentIndex(0)
        )
        self._graph_refresh_timer = QTimer(self)
        self._graph_refresh_timer.setSingleShot(True)
        self._graph_refresh_timer.setInterval(160)
        self._graph_refresh_timer.timeout.connect(self._refresh_graph_if_visible)
        self.yaml_editor.textChanged.connect(self._graph_yaml_changed)
        right_layout.addWidget(self.draft_tabs, 1)

        self.validation_label = QLabel(tr("Not validated"), right)
        self.validation_label.setWordWrap(True)
        right_layout.addWidget(self.validation_label)
        run_row = QHBoxLayout()
        self.run_saved_revision_button = QPushButton(tr("Run saved revision"), right)
        self.run_saved_revision_button.clicked.connect(self.run_saved_revision_requested.emit)
        run_row.addWidget(self.run_saved_revision_button)
        run_row.addStretch(1)
        right_layout.addLayout(run_row)
        actions = QHBoxLayout()
        self.validate_button = QPushButton(tr("Validate"), right)
        self.validate_button.clicked.connect(self.validate_requested.emit)
        self.create_button = QPushButton(tr("Create definition"), right)
        self.create_button.clicked.connect(self.save_requested.emit)
        self.save_revision_button = QPushButton(tr("Save revision"), right)
        self.save_revision_button.clicked.connect(self.save_requested.emit)
        self.retry_button = QPushButton(tr("Retry same save"), right)
        self.retry_button.clicked.connect(self.retry_requested.emit)
        self.retry_button.setVisible(False)
        self.discard_pending_button = QPushButton(tr("Discard pending save"), right)
        self.discard_pending_button.clicked.connect(self.discard_pending_requested.emit)
        self.discard_pending_button.setVisible(False)
        self.reload_button = QPushButton(tr("Reload / Discard"), right)
        self.reload_button.clicked.connect(self.reload_requested.emit)
        for button in (
            self.validate_button,
            self.create_button,
            self.save_revision_button,
            self.retry_button,
            self.discard_pending_button,
            self.reload_button,
        ):
            actions.addWidget(button)
        right_layout.addLayout(actions)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        root.addWidget(self.splitter, 1)

        footer = QHBoxLayout()
        self.close_button = QPushButton(tr("Close"), self)
        self.close_button.clicked.connect(self.close)
        footer.addStretch(1)
        footer.addWidget(self.close_button)
        root.addLayout(footer)
        self._clear_editor()

    @property
    def current_definition_id(self) -> str | None:
        return self._current_definition_id

    @property
    def latest_revision(self) -> int:
        return self._latest_revision

    @property
    def selected_revision(self) -> int:
        return self._selected_revision

    @property
    def etag(self) -> str | None:
        return self._etag

    @property
    def is_new_draft(self) -> bool:
        return self._draft_kind == "new"

    @property
    def is_dirty(self) -> bool:
        if self.graph_widget.has_unapplied_property_fragment:
            return True
        if self._draft_kind == "none" or self._baseline is None:
            return False
        return self._draft_value() != self._baseline

    @property
    def mutation_locked(self) -> bool:
        return self._mutation_in_flight or self._unknown_mutation

    @property
    def definition_busy(self) -> bool:
        return self._definition_busy

    def set_status(self, message: str) -> None:
        self.status_label.setText(message)

    def set_definition_rows(
        self,
        rows: Sequence[Mapping[str, object]],
        next_cursor: str | None,
        *,
        append: bool,
    ) -> None:
        prior_id = self._current_definition_id
        self._suppress_changes = True
        if not append:
            self._rows.clear()
            self.definition_list.clear()
        for row in rows:
            definition_id = row.get("definition_id")
            if not isinstance(definition_id, str):
                continue
            saved = dict(row)
            self._rows[definition_id] = saved
            name = row.get("document_name")
            latest = row.get("latest_revision")
            updated = row.get("updated_at")
            verification_status = row.get("verification_status")
            identity_text = definition_id
            if verification_status == "unverified":
                identity_text += f"\n{tr('Summary not freshly verified')}"
            elif verification_status == "revision_verified":
                identity_text += f"\n{tr('Latest revision verified')}"
            item_text = tr(
                "{p0} · revision {p1} · updated {p2}\n{p3}",
                p0=name if isinstance(name, str) else tr("Unnamed definition"),
                p1=latest if type(latest) is int else "?",
                p2=updated if isinstance(updated, str) else tr("Not available"),
                p3=identity_text,
            )
            existing_item = self._item_for_definition(definition_id)
            if existing_item is not None:
                existing_item.setText(item_text)
                continue
            item = QListWidgetItem(item_text)
            item.setData(Qt.ItemDataRole.UserRole, definition_id)
            self.definition_list.addItem(item)
        if not append and prior_id is not None:
            self._select_list_item(prior_id)
        self._has_more = bool(next_cursor)
        self.load_more_button.setEnabled(self._has_more and not self.mutation_locked)
        self._suppress_changes = False

    def select_list_definition(self, definition_id: str | None) -> None:
        self._suppress_changes = True
        self._select_list_item(definition_id)
        self._suppress_changes = False

    def _select_list_item(self, definition_id: str | None) -> None:
        for index in range(self.definition_list.count()):
            item = self.definition_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == definition_id:
                self.definition_list.setCurrentItem(item)
                return
        if definition_id is None:
            self.definition_list.setCurrentRow(-1)

    def _item_for_definition(self, definition_id: str) -> QListWidgetItem | None:
        for index in range(self.definition_list.count()):
            item = self.definition_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == definition_id:
                return item
        return None

    def row_for(self, definition_id: str) -> Mapping[str, object] | None:
        return self._rows.get(definition_id)

    def begin_new_draft(self) -> None:
        self._current_definition_id = None
        self._latest_revision = 0
        self._selected_revision = 0
        self._etag = None
        self._draft_kind = "new"
        self._contract_is_saved = False
        self._selected_revision_read_only = False
        self._latest_available = False
        self._document_name = None
        self._input_schema_json = None
        self._baseline = ("", 1, False, "")
        self._suppress_changes = True
        self._clear_editor()
        self.definition_id_label.setText(tr("New definition"))
        self.latest_revision_label.setText(tr("Not saved"))
        self.revision_spin.setEnabled(False)
        self._set_metadata(None)
        self.definition_list.setCurrentRow(-1)
        self._suppress_changes = False
        self.validation_label.setText(tr("Not validated"))
        self.set_status(tr("New definition draft"))
        self._update_editor_state()

    def load_revision(
        self,
        payload: Mapping[str, object],
        *,
        definition_id: str,
        latest_revision: int,
        selected_revision: int,
    ) -> bool:
        if not self._valid_revision_payload(
            payload,
            definition_id=definition_id,
            latest_revision=latest_revision,
            selected_revision=selected_revision,
        ):
            return False
        source = payload.get("source_yaml")
        profile = payload.get("max_live_codex_jobs")
        etag = payload.get("etag")
        if not isinstance(source, str) or type(profile) is not int or not isinstance(etag, str):
            return False
        has_contract = "contract" in payload
        contract_text = (
            json.dumps(payload["contract"], ensure_ascii=False, indent=2) if has_contract else ""
        )
        self._current_definition_id = definition_id
        self._latest_revision = latest_revision
        self._selected_revision = selected_revision
        self._etag = etag
        self._draft_kind = "loaded"
        self._contract_is_saved = has_contract
        self._selected_revision_read_only = selected_revision < latest_revision
        self._latest_available = False
        document_name = payload.get("document_name")
        self._document_name = document_name if isinstance(document_name, str) else None
        contract_value = payload.get("contract")
        input_schema = (
            contract_value.get("input_schema") if isinstance(contract_value, Mapping) else None
        )
        try:
            self._input_schema_json = (
                json.dumps(input_schema, ensure_ascii=False, indent=2, allow_nan=False)
                if input_schema is not None
                else None
            )
        except (TypeError, ValueError, RecursionError):
            self._input_schema_json = None
        self._baseline = (source, profile, has_contract, contract_text)
        self._suppress_changes = True
        self.definition_id_label.setText(definition_id)
        self.latest_revision_label.setText(str(latest_revision))
        self.revision_spin.setRange(1, latest_revision)
        self.revision_spin.setValue(selected_revision)
        self.revision_spin.setEnabled(latest_revision > 1)
        self.yaml_editor.setPlainText(source)
        self.job_count_spin.setValue(profile)
        self.contract_checkbox.setChecked(has_contract)
        self.contract_checkbox.setEnabled(not has_contract)
        self.contract_editor.setPlainText(contract_text)
        self._set_metadata(payload)
        self._suppress_changes = False
        self.validation_label.setText(tr("Not validated"))
        self.set_status(tr("Saved revision loaded"))
        self._update_editor_state()
        return True

    def set_latest_revision(self, revision: int) -> None:
        if type(revision) is int and revision >= 1:
            self._latest_revision = revision
            self.latest_revision_label.setText(str(revision))
            self.revision_spin.setRange(1, revision)
            self.revision_spin.setEnabled(revision > 1)
            self._selected_revision_read_only = self._selected_revision < revision
            self._update_editor_state()

    def set_latest_available(self, available: bool) -> None:
        self._latest_available = available
        self._update_editor_state()

    def set_definition_busy(self, busy: bool) -> None:
        self._definition_busy = busy
        self._update_editor_state()

    def set_saved_run_availability(self, *, bridge_ready: bool, busy: bool) -> None:
        self._bridge_ready = bridge_ready
        self._saved_start_busy = busy
        self._update_editor_state()

    def saved_run_revision(self) -> SavedWorkflowRevision | None:
        if (
            self._draft_kind != "loaded"
            or self._current_definition_id is None
            or self._selected_revision < 1
            or self._document_name is None
            or self.is_dirty
            or self.mutation_locked
            or self._definition_busy
            or not self._bridge_ready
            or self._saved_start_busy
        ):
            return None
        return SavedWorkflowRevision(
            definition_id=self._current_definition_id,
            revision=self._selected_revision,
            document_name=self._document_name,
            has_contract=self._contract_is_saved,
            max_live_codex_jobs=self.job_count_spin.value(),
            input_schema_json=self._input_schema_json,
        )

    def restore_revision_selector(self) -> None:
        self._suppress_changes = True
        if self._selected_revision > 0:
            self.revision_spin.setValue(self._selected_revision)
        self._suppress_changes = False

    def has_discardable_draft(self) -> bool:
        return self.is_dirty

    def confirm_discard(self, action: str) -> bool:
        if not self.is_dirty:
            return True
        answer = QMessageBox.question(
            self,
            tr("Discard unsaved definition"),
            tr("Discard the unsaved definition draft before {p0}?", p0=action),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self.graph_widget.clear_unapplied_property_fragment()
        self._update_editor_state()
        return True

    def discard_draft(self) -> None:
        self.graph_widget.clear_unapplied_property_fragment()
        if self._draft_kind == "new":
            self._draft_kind = "none"
            self._baseline = None
            self._clear_editor()
            self._current_definition_id = None
            self._latest_revision = 0
            self._selected_revision = 0
            self._etag = None
            self._selected_revision_read_only = False
            self._contract_is_saved = False
            self._document_name = None
            self._input_schema_json = None
            self.definition_id_label.setText(tr("Not available"))
            self.latest_revision_label.setText(tr("Not available"))
            self._set_metadata(None)
        elif self._baseline is not None:
            source, profile, has_contract, contract_text = self._baseline
            self._set_draft_value((source, profile, has_contract, contract_text))
        self.validation_label.setText(tr("Not validated"))
        self._update_editor_state()

    def reload_payload(self) -> tuple[str, int] | None:
        if self._current_definition_id is None or self._selected_revision < 1:
            return None
        return self._current_definition_id, self._selected_revision

    def draft_payload(self) -> tuple[dict[str, object] | None, str | None]:
        if self.graph_widget.has_unapplied_property_fragment:
            return None, "unapplied_graph_fragment"
        source_yaml = self.yaml_editor.toPlainText()
        try:
            source_size = len(source_yaml.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            return None, "invalid_source"
        if source_size > _MAX_SOURCE_YAML_BYTES:
            return None, "source_too_large"
        profile = self.job_count_spin.value()
        if type(profile) is not int or not 1 <= profile <= 3:
            return None, "invalid_profile"
        payload: dict[str, object] = {
            "source_yaml": source_yaml,
            "max_live_codex_jobs": profile,
        }
        if self.contract_checkbox.isChecked():
            raw_contract = self.contract_editor.toPlainText()
            if not raw_contract.strip():
                return None, "contract_required"
            try:
                contract = json.loads(
                    raw_contract,
                    object_pairs_hook=_unique_object,
                    parse_constant=_reject_json_constant,
                )
            except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
                return None, "invalid_contract_json"
            if not isinstance(contract, dict):
                return None, "invalid_contract_json"
            payload["contract"] = contract
        try:
            encoded_size = len(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
        except (UnicodeEncodeError, TypeError, ValueError, RecursionError):
            return None, "invalid_request"
        if encoded_size > _MAX_HTTP_REQUEST_BYTES - 128:
            return None, "request_too_large"
        return payload, None

    def draft_fingerprint(self) -> str:
        payload, error = self.draft_payload()
        material: object
        if error is not None or payload is None:
            material = [
                self.yaml_editor.toPlainText(),
                self.job_count_spin.value(),
                self.contract_checkbox.isChecked(),
                self.contract_editor.toPlainText(),
            ]
        else:
            material = payload
        encoded = json.dumps(material, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def set_validation_result(
        self,
        payload: object,
        *,
        fingerprint: str,
    ) -> bool:
        if fingerprint != self.draft_fingerprint():
            self.validation_label.setText(tr("Validation result is stale"))
            return False
        if not isinstance(payload, Mapping) or payload.get("valid") is not True:
            self.validation_label.setText(tr("Validation response was invalid"))
            return False
        source_hash = payload.get("source_sha256")
        canonical_hash = payload.get("canonical_sha256")
        if (
            not isinstance(source_hash, str)
            or not _SAFE_SHA256.fullmatch(source_hash)
            or not isinstance(canonical_hash, str)
            or not _SAFE_SHA256.fullmatch(canonical_hash)
            or payload.get("max_live_codex_jobs") != self.job_count_spin.value()
        ):
            self.validation_label.setText(tr("Validation response was invalid"))
            return False
        self.validation_label.setText(
            tr(
                "Validated · source {p0} · canonical {p1}",
                p0=source_hash[:12],
                p1=canonical_hash[:12],
            )
        )
        return True

    def set_validation_error(self, code: str) -> None:
        self.validation_label.setText(workflow_definition_error_message(code))

    def set_mutation_state(
        self,
        *,
        in_flight: bool = False,
        unknown: bool = False,
        retry_allowed: bool = False,
    ) -> None:
        self._mutation_in_flight = in_flight
        self._unknown_mutation = unknown
        self.retry_button.setVisible(unknown and retry_allowed)
        self.discard_pending_button.setVisible(unknown)
        if in_flight:
            self.set_status(tr("Saving definition…"))
        elif unknown:
            self.set_status(
                tr("Save result is unknown. Retry the same save or discard it explicitly.")
            )
        self._update_editor_state()

    def clear_mutation_state(self) -> None:
        self.set_mutation_state()

    def set_request_status(self, text: str) -> None:
        self.set_status(text)

    def _selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if self._suppress_changes or current is None:
            return
        definition_id = current.data(Qt.ItemDataRole.UserRole)
        if isinstance(definition_id, str):
            self.definition_selected.emit(definition_id)

    def _revision_changed(self, revision: int) -> None:
        if (
            self._suppress_changes
            or self._current_definition_id is None
            or revision == self._selected_revision
        ):
            return
        self.revision_requested.emit(self._current_definition_id, revision)

    def _latest_clicked(self) -> None:
        self.latest_requested.emit()

    def _contract_toggled(self, checked: bool) -> None:
        self.contract_editor.setEnabled(checked)
        self._draft_changed()

    def _draft_changed(self, *_args: object) -> None:
        if self._suppress_changes:
            return
        if self.validation_label.text().startswith(tr("Validated")):
            self.validation_label.setText(tr("Validation result is stale"))
        self._update_editor_state()

    def _graph_is_visible(self) -> bool:
        return self.isVisible() and self.draft_tabs.currentWidget() is self.graph_widget

    def _draft_tab_changed(self, _index: int) -> None:
        if (
            self.draft_tabs.currentWidget() is not self.graph_widget
            and self.graph_widget.has_unapplied_property_fragment
        ):
            self.draft_tabs.setCurrentWidget(self.graph_widget)
            self.graph_widget.status_label.setText(
                tr("Apply or discard the property fragment first")
            )
            return
        if self._graph_is_visible():
            self._refresh_graph_if_visible()

    def _graph_yaml_changed(self) -> None:
        model = self.graph_widget.model
        source = self.yaml_editor.toPlainText()
        if model is not None and model.source_yaml != source:
            self.graph_widget.mark_source_stale()
        if self._graph_is_visible():
            self._graph_refresh_timer.start()

    def _refresh_graph_if_visible(self) -> None:
        if not self._graph_is_visible() or self._draft_kind == "none":
            return
        source = self.yaml_editor.toPlainText()
        model = self.graph_widget.model
        if model is None or model.source_yaml != source:
            self.graph_widget.set_source(source)
        self.graph_widget.set_read_only(
            self._draft_kind == "none"
            or self._selected_revision_read_only
            or self.mutation_locked
            or self._definition_busy
            or self._saved_start_busy
        )

    def _apply_graph_property(
        self,
        node_pointer: str,
        property_path: object,
        fragment: str,
        expected_source: str,
    ) -> None:
        if (
            self.graph_widget.model is None
            or self._selected_revision_read_only
            or self.mutation_locked
            or self._definition_busy
            or self._saved_start_busy
            or not isinstance(property_path, tuple)
            or self.yaml_editor.toPlainText() != expected_source
        ):
            self.graph_widget.mark_source_stale()
            return
        result = apply_node_property_fragment(
            self.graph_widget.model,
            node_pointer,
            property_path,
            fragment,
            current_source=self.yaml_editor.toPlainText(),
        )
        if result.source is None:
            self.graph_widget.status_label.setText(
                tr("Property was not applied · {p0}", p0=result.error or "invalid edit")
            )
            return
        self.graph_widget.clear_unapplied_property_fragment()
        self._apply_source_candidate(expected_source, result.source, node_pointer)

    def _apply_graph_structure_edit(
        self, action: str, raw_payload: object, expected_source: str
    ) -> None:
        model = self.graph_widget.model
        current_source = self.yaml_editor.toPlainText()
        if (
            model is None
            or not isinstance(raw_payload, Mapping)
            or model.source_yaml != expected_source
            or current_source != expected_source
            or self.graph_widget.has_unapplied_property_fragment
            or self._selected_revision_read_only
            or self.mutation_locked
            or self._definition_busy
            or self._saved_start_busy
        ):
            self.graph_widget.mark_source_stale()
            return
        payload = raw_payload
        node_pointer = payload.get("node_pointer")
        result: WorkflowGraphStructureEdit
        if action == "add_task":
            scope_pointer = payload.get("scope_pointer")
            fragment = payload.get("task_fragment")
            after_pointer = payload.get("after_node_pointer")
            if (
                not isinstance(scope_pointer, str)
                or not isinstance(fragment, str)
                or (after_pointer is not None and not isinstance(after_pointer, str))
            ):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = add_graph_task(
                model,
                scope_pointer,
                fragment,
                after_node_pointer=after_pointer,
                current_source=current_source,
            )
        elif action == "delete_task" and isinstance(node_pointer, str):
            result = delete_graph_task(model, node_pointer, current_source=current_source)
        elif action == "move_task" and isinstance(node_pointer, str):
            direction = payload.get("direction")
            if not isinstance(direction, str):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = move_graph_task(model, node_pointer, direction, current_source=current_source)
        elif action == "rename_task" and isinstance(node_pointer, str):
            new_name = payload.get("new_name")
            if not isinstance(new_name, str):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = rename_graph_task(model, node_pointer, new_name, current_source=current_source)
        elif action == "set_continuation" and isinstance(node_pointer, str):
            directive = payload.get("directive")
            if not isinstance(directive, str):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = set_graph_continuation(
                model, node_pointer, directive, current_source=current_source
            )
        elif action == "add_switch_case" and isinstance(node_pointer, str):
            case_name = payload.get("case_name")
            expression = payload.get("when_expression")
            target = payload.get("target")
            if (
                not isinstance(case_name, str)
                or (expression is not None and not isinstance(expression, str))
                or not isinstance(target, str)
            ):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = add_switch_case(
                model,
                node_pointer,
                case_name,
                when_expression=expression,
                target=target,
                current_source=current_source,
            )
        elif action == "edit_switch_case" and isinstance(node_pointer, str):
            case_index = payload.get("case_index")
            expression = payload.get("when_expression")
            target = payload.get("target")
            if (
                type(case_index) is not int
                or (expression is not None and not isinstance(expression, str))
                or not isinstance(target, str)
            ):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = edit_switch_case(
                model,
                node_pointer,
                case_index,
                when_expression=expression,
                target=target,
                current_source=current_source,
            )
        elif action == "delete_switch_case" and isinstance(node_pointer, str):
            case_index = payload.get("case_index")
            if type(case_index) is not int:
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = delete_switch_case(
                model, node_pointer, case_index, current_source=current_source
            )
        elif action == "set_switch_case_target" and isinstance(node_pointer, str):
            case_index = payload.get("case_index")
            target = payload.get("target")
            if type(case_index) is not int or not isinstance(target, str):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = set_switch_case_target(
                model,
                node_pointer,
                case_index,
                target,
                current_source=current_source,
            )
        else:
            self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
            return
        if result.source is None:
            self.graph_widget.status_label.setText(
                tr("Graph edit was not applied · {p0}", p0=result.error or "unsupported edit")
            )
            return
        if result.source == current_source:
            self.graph_widget.status_label.setText(tr("Graph edit made no changes"))
            return
        self._apply_source_candidate(current_source, result.source, result.selected_pointer)

    def _apply_source_candidate(
        self, expected_source: str, candidate: str, selected_pointer: str | None
    ) -> bool:
        if self.yaml_editor.toPlainText() != expected_source:
            self.graph_widget.mark_source_stale()
            return False
        if candidate == expected_source:
            return True
        prefix = 0
        limit = min(len(expected_source), len(candidate))
        while prefix < limit and expected_source[prefix] == candidate[prefix]:
            prefix += 1
        suffix = 0
        max_suffix = min(len(expected_source) - prefix, len(candidate) - prefix)
        while (
            suffix < max_suffix
            and expected_source[len(expected_source) - suffix - 1]
            == candidate[len(candidate) - suffix - 1]
        ):
            suffix += 1
        old_end = len(expected_source) - suffix
        new_end = len(candidate) - suffix
        cursor = QTextCursor(self.yaml_editor.document())
        cursor.beginEditBlock()
        cursor.setPosition(_qt_cursor_position(expected_source, prefix))
        cursor.setPosition(
            _qt_cursor_position(expected_source, old_end), QTextCursor.MoveMode.KeepAnchor
        )
        cursor.insertText(candidate[prefix:new_end])
        cursor.endEditBlock()
        if self.yaml_editor.toPlainText() != candidate:
            self.graph_widget.mark_source_stale()
            self.graph_widget.status_label.setText(tr("Graph edit could not be applied exactly"))
            return False
        self._graph_refresh_timer.stop()
        if not self.graph_widget.set_source(candidate):
            self.graph_widget.mark_source_stale()
            return False
        updated_model = self.graph_widget.model
        if selected_pointer is not None:
            if updated_model is not None and selected_pointer in {
                scope.pointer for scope in updated_model.scopes
            }:
                self.graph_widget.current_scope_pointer = selected_pointer
                self.graph_widget.refresh()
            else:
                self.graph_widget.select_node(selected_pointer)
        self.graph_widget.set_read_only(
            self._draft_kind == "none"
            or self._selected_revision_read_only
            or self.mutation_locked
            or self._definition_busy
            or self._saved_start_busy
        )
        self._update_editor_state()
        return True

    def _draft_value(self) -> tuple[str, int, bool, str]:
        return (
            self.yaml_editor.toPlainText(),
            self.job_count_spin.value(),
            self.contract_checkbox.isChecked(),
            self.contract_editor.toPlainText(),
        )

    def _set_draft_value(self, value: tuple[str, int, bool, str]) -> None:
        source, profile, has_contract, contract_text = value
        self._suppress_changes = True
        self.yaml_editor.setPlainText(source)
        self.job_count_spin.setValue(profile)
        self.contract_checkbox.setChecked(has_contract)
        self.contract_editor.setPlainText(contract_text)
        self._suppress_changes = False
        self._update_editor_state()

    def _clear_editor(self) -> None:
        self.yaml_editor.clear()
        self.job_count_spin.setValue(1)
        self.contract_checkbox.setChecked(False)
        self.contract_checkbox.setEnabled(True)
        self.contract_editor.clear()
        self.contract_editor.setEnabled(False)

    def _set_metadata(self, payload: Mapping[str, object] | None) -> None:
        if payload is None:
            for label in self.metadata_labels.values():
                label.setText(tr("Not available"))
            return
        for key in ("document_name", "created_at"):
            value = payload.get(key)
            self.metadata_labels[key].setText(
                value if isinstance(value, str) else tr("Not available")
            )
        for key in ("source_sha256", "canonical_sha256"):
            value = payload.get(key)
            self.metadata_labels[key].setText(
                value
                if isinstance(value, str) and _SAFE_SHA256.fullmatch(value)
                else tr("Not available")
            )
        contract_parts = []
        for key in ("contract_version", "contract_sha256", "binding_digest"):
            value = payload.get(key)
            if type(value) is int and key == "contract_version":
                contract_parts.append(f"v{value}")
            elif isinstance(value, str) and _SAFE_SHA256.fullmatch(value):
                contract_parts.append(f"{key}: {value[:12]}")
        self.metadata_labels["contract"].setText(
            " · ".join(contract_parts) if contract_parts else tr("No saved contract metadata")
        )

    @staticmethod
    def _valid_revision_payload(
        payload: Mapping[str, object],
        *,
        definition_id: str,
        latest_revision: int,
        selected_revision: int,
    ) -> bool:
        source = payload.get("source_yaml")
        profile = payload.get("max_live_codex_jobs")
        etag = payload.get("etag")
        revision = payload.get("revision")
        if (
            payload.get("definition_id") != definition_id
            or type(revision) is not int
            or revision != selected_revision
            or not 1 <= selected_revision <= latest_revision
            or not isinstance(source, str)
            or not isinstance(profile, int)
            or type(profile) is not int
            or not 1 <= profile <= 3
            or not isinstance(etag, str)
            or not _SAFE_ETAG.fullmatch(etag)
        ):
            return False
        try:
            if len(source.encode("utf-8", errors="strict")) > _MAX_SOURCE_YAML_BYTES:
                return False
            if "contract" in payload:
                json.dumps(payload["contract"], allow_nan=False)
        except (UnicodeEncodeError, TypeError, ValueError, RecursionError):
            return False
        return isinstance(payload.get("document_name"), str)

    def _update_editor_state(self) -> None:
        graph_fragment_pending = self.graph_widget.has_unapplied_property_fragment
        editable = (
            self._draft_kind != "none"
            and not self._selected_revision_read_only
            and not self.mutation_locked
            and not self._definition_busy
            and not self._saved_start_busy
        )
        self.yaml_editor.setReadOnly(not editable)
        self.job_count_spin.setEnabled(editable)
        self.contract_checkbox.setEnabled(editable and not self._contract_is_saved)
        self.contract_editor.setReadOnly(not editable)
        self.contract_editor.setEnabled(editable and self.contract_checkbox.isChecked())
        can_validate = (
            self._draft_kind != "none"
            and not self.mutation_locked
            and not self._definition_busy
            and not graph_fragment_pending
        )
        self.validate_button.setEnabled(can_validate)
        self.create_button.setVisible(self._draft_kind == "new")
        self.create_button.setEnabled(
            self._draft_kind == "new" and editable and not graph_fragment_pending
        )
        self.save_revision_button.setVisible(self._draft_kind == "loaded")
        self.save_revision_button.setEnabled(
            self._draft_kind == "loaded" and editable and not graph_fragment_pending
        )
        self.reload_button.setEnabled(self._draft_kind != "none" and not self.mutation_locked)
        self.new_button.setEnabled(not self.mutation_locked)
        self.update_button.setEnabled(not self.mutation_locked)
        self.definition_list.setEnabled(not self.mutation_locked)
        self.latest_button.setEnabled(
            self._draft_kind == "loaded"
            and (self._selected_revision != self._latest_revision or self._latest_available)
            and not self.mutation_locked
            and not self._definition_busy
        )
        self.revision_spin.setEnabled(
            self._draft_kind == "loaded"
            and self._latest_revision > 1
            and not self.mutation_locked
            and not self._definition_busy
        )
        self.load_more_button.setEnabled(self._has_more and not self.mutation_locked)
        self.run_saved_revision_button.setEnabled(self.saved_run_revision() is not None)
        self.graph_widget.set_read_only(not editable)
        if self._graph_is_visible():
            model = self.graph_widget.model
            if model is None or model.source_yaml != self.yaml_editor.toPlainText():
                self._graph_refresh_timer.start()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._force_close:
            super().closeEvent(event)
            return
        if self.mutation_in_flight:
            answer = QMessageBox.question(
                self,
                tr("Save is still in progress"),
                tr("Cancel the save request and keep the same request available to retry later?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.close_requested.emit()
        elif self.is_dirty and not self.confirm_discard(tr("closing this dialog")):
            event.ignore()
            return
        elif self.is_dirty:
            self.close_requested.emit()
        super().closeEvent(event)

    @property
    def mutation_in_flight(self) -> bool:
        return self._mutation_in_flight

    def force_close(self) -> None:
        self._force_close = True
        self.close()

    def prepare_open(self) -> None:
        self._force_close = False


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate contract field")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(value)


def _qt_cursor_position(text: str, python_index: int) -> int:
    return len(text[:python_index].encode("utf-16-le")) // 2
