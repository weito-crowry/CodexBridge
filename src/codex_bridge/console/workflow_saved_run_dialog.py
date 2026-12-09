from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent, QFontDatabase
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr

_MAX_SAVED_RUN_INPUT_BYTES = 96 * 1024


@dataclass(frozen=True, slots=True)
class SavedWorkflowRevision:
    definition_id: str
    revision: int
    document_name: str
    has_contract: bool
    max_live_codex_jobs: int
    input_schema_json: str | None


def saved_workflow_run_error_message(code: str) -> str:
    return tr(
        {
            "forbidden": "Saved workflow run was not authorized",
            "workflow_not_found": "Saved workflow definition was not found",
            "workflow_definition_not_found": "Saved workflow definition was not found",
            "not_found": "Saved workflow definition was not found",
            "workflow_input_invalid": "Workflow input does not match the saved contract",
            "workflow_capacity_reached": "Workflow capacity is reached",
            "workflow_resource_limit": "Workflow input exceeds the server resource limit",
            "payload_too_large": "Saved run request exceeded the size limit",
            "request_id_conflict": "Saved run request ID conflicts with an earlier request",
            "workflow_needs_reconciliation": "Saved run result is unknown and needs reconciliation",
            "workflow_worker_not_ready": (
                "Saved run result is unknown because worker startup failed"
            ),
            "workflow_service_unavailable": (
                "Saved run result may be unknown because the service is unavailable"
            ),
            "workflow_contract_unavailable": (
                "Saved run result may be unknown because the contract service is unavailable"
            ),
            "bridge_not_ready": "Saved run result may be unknown because Bridge was not ready",
            "invalid_workflow_request": "Saved workflow run request is invalid",
            "invalid": "Saved workflow run request is invalid",
            "workflow_not_authorized": "Saved workflow run was not authorized",
            "timeout": "Saved run result is unknown after a timeout",
            "network_error": "Saved run result is unknown after a connection failure",
            "invalid_json": "Saved run response was invalid; the run may have started",
            "invalid_response": "Saved run response was invalid; the run may have started",
            "response_too_large": (
                "Saved run response exceeded the size limit; the run may have started"
            ),
            "request_too_large": "Saved run request exceeded the size limit",
            "invalid_request": "Saved run request is invalid",
            "http_error": "Saved run result may be unknown after a server error",
        }.get(code, "Saved workflow run request failed")
    )


class SavedWorkflowRunDialog(QDialog):
    submitted = Signal(object)
    retry_requested = Signal()
    unknown_discard_requested = Signal()
    closed = Signal()

    def __init__(
        self,
        definition: SavedWorkflowRevision,
        allowed_roots: Sequence[str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.definition = definition
        self._allowed_roots = tuple(allowed_roots)
        self._in_flight = False
        self._outcome_unknown = False
        self._force_close = False
        self._closed_emitted = False

        self.setWindowTitle(tr("Run saved workflow revision"))
        self.setModal(True)
        self.resize(760, 650)

        layout = QVBoxLayout(self)
        details = QFormLayout()
        self.name_label = QLabel(definition.document_name, self)
        self.name_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.id_label = QLabel(definition.definition_id, self)
        self.id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.revision_label = QLabel(str(definition.revision), self)
        self.job_profile_label = QLabel(str(definition.max_live_codex_jobs), self)
        details.addRow(tr("Workflow name"), self.name_label)
        details.addRow(tr("Definition ID"), self.id_label)
        details.addRow(tr("Saved revision"), self.revision_label)
        details.addRow(tr("Job profile"), self.job_profile_label)
        layout.addLayout(details)

        workspace_row = QHBoxLayout()
        self.workspace_edit = QLineEdit(self)
        self.workspace_edit.setPlaceholderText(tr("Choose an existing workspace folder"))
        self.workspace_browse_button = QPushButton(tr("Browse…"), self)
        self.workspace_browse_button.clicked.connect(self._choose_workspace)
        workspace_row.addWidget(self.workspace_edit, 1)
        workspace_row.addWidget(self.workspace_browse_button)
        layout.addWidget(QLabel(tr("Workspace"), self))
        layout.addLayout(workspace_row)

        layout.addWidget(QLabel(tr("JSON input"), self))
        self.input_editor = QPlainTextEdit(self)
        self.input_editor.setPlainText("{}")
        self.input_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.input_editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        layout.addWidget(self.input_editor, 2)

        self.contract_schema_group = QWidget(self)
        contract_layout = QVBoxLayout(self.contract_schema_group)
        contract_layout.setContentsMargins(0, 0, 0, 0)
        self.contract_schema_title = QLabel(tr("Saved contract input schema"), self)
        self.contract_schema_view = QPlainTextEdit(self)
        self.contract_schema_view.setReadOnly(True)
        self.contract_schema_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.contract_schema_view.setFont(
            QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        )
        if definition.has_contract and definition.input_schema_json is not None:
            self.contract_schema_view.setPlainText(definition.input_schema_json)
            contract_layout.addWidget(self.contract_schema_title)
            contract_layout.addWidget(self.contract_schema_view)
            layout.addWidget(self.contract_schema_group, 1)
        else:
            self.contract_schema_group.hide()

        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.retry_button = QPushButton(tr("Retry same run request"), self)
        self.retry_button.setVisible(False)
        self.retry_button.clicked.connect(self.retry_requested.emit)
        self.start_button = QPushButton(tr("Start saved run"), self)
        self.start_button.clicked.connect(self._submit)
        self.close_button = QPushButton(tr("Close"), self)
        self.close_button.clicked.connect(self.reject)
        buttons.addStretch(1)
        buttons.addWidget(self.retry_button)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)

    def collect_input(self) -> tuple[dict[str, object] | None, str | None]:
        workspace = self._workspace_root()
        if workspace is None:
            return None, "workspace_invalid"
        source = self.input_editor.toPlainText()
        try:
            raw_size = len(source.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            return None, "input_invalid"
        if raw_size > _MAX_SAVED_RUN_INPUT_BYTES:
            return None, "request_too_large"
        try:
            value = json.loads(
                source,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_json_constant,
            )
            if type(value) is not dict:
                return None, "input_object_required"
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, RecursionError):
            return None, "input_invalid"
        if len(encoded) > _MAX_SAVED_RUN_INPUT_BYTES:
            return None, "request_too_large"
        return {"workspace_root": workspace, "input": value}, None

    def set_submitting(self) -> None:
        self._in_flight = True
        self._outcome_unknown = False
        self._set_editable(False)
        self.retry_button.setVisible(False)
        self.start_button.setEnabled(False)
        self.close_button.setEnabled(False)
        self.status_label.setText(tr("Starting the saved Workflow…"))

    def set_unknown(self, *, retry_allowed: bool, message: str) -> None:
        self._in_flight = False
        self._outcome_unknown = True
        self._set_editable(False)
        self.start_button.setEnabled(False)
        self.retry_button.setVisible(retry_allowed)
        self.retry_button.setEnabled(retry_allowed)
        self.close_button.setEnabled(True)
        self.status_label.setText(message)

    def set_failure(self, code: str) -> None:
        self._in_flight = False
        self._outcome_unknown = False
        self._set_editable(True)
        self.retry_button.setVisible(False)
        self.start_button.setEnabled(True)
        self.close_button.setEnabled(True)
        self.status_label.setText(saved_workflow_run_error_message(code))

    def set_retry_allowed(self, allowed: bool) -> None:
        if self._outcome_unknown:
            self.retry_button.setEnabled(allowed)
            self.retry_button.setVisible(allowed)

    def accept_run(self) -> None:
        self._in_flight = False
        self._outcome_unknown = False
        self._force_close = True
        self.status_label.setText(tr("Workflow request accepted"))
        super().accept()
        self._emit_closed_once()

    def _submit(self) -> None:
        payload, error = self.collect_input()
        if error is not None or payload is None:
            self.status_label.setText(_input_error_message(error or "input_invalid"))
            return
        self.submitted.emit(payload)

    def _choose_workspace(self) -> None:
        initial_directory = next((root for root in self._allowed_roots if Path(root).is_dir()), "")
        directory = QFileDialog.getExistingDirectory(
            self,
            tr("Choose Codex workspace"),
            initial_directory,
        )
        if directory:
            self.workspace_edit.setText(directory)

    def _workspace_root(self) -> str | None:
        raw = self.workspace_edit.text().strip()
        if not raw:
            return None
        try:
            path = Path(raw).expanduser()
            if not path.is_absolute() or not path.is_dir():
                return None
            return str(path.resolve())
        except (OSError, RuntimeError, ValueError):
            return None

    def _set_editable(self, editable: bool) -> None:
        self.workspace_edit.setEnabled(editable)
        self.workspace_browse_button.setEnabled(editable)
        self.input_editor.setReadOnly(not editable)

    def reject(self) -> None:
        self.close()

    def force_close(self) -> None:
        self._force_close = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._force_close:
            super().closeEvent(event)
            event.accept()
            self._emit_closed_once()
            return
        if self._in_flight:
            self.status_label.setText(
                tr("Wait for the saved run request to finish or for its result to become unknown.")
            )
            event.ignore()
            return
        if self._outcome_unknown:
            answer = QMessageBox.question(
                self,
                tr("Saved run result is unknown"),
                tr(
                    "A run may still be active. Check the workflow list before starting "
                    "another run. Close and discard this retry request?"
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.unknown_discard_requested.emit()
        super().closeEvent(event)
        event.accept()
        self._emit_closed_once()

    def _emit_closed_once(self) -> None:
        if self._closed_emitted:
            return
        self._closed_emitted = True
        self.closed.emit()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(value)


def _input_error_message(code: str) -> str:
    return tr(
        {
            "workspace_invalid": "Choose an absolute path to an existing workspace folder",
            "input_object_required": "Workflow input must be a JSON object",
            "input_invalid": (
                "Workflow input must be valid JSON without duplicate keys or nonfinite numbers"
            ),
            "request_too_large": "Workflow input exceeds the request size limit",
        }.get(code, "Workflow input is invalid")
    )
