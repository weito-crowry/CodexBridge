from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent, QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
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

from ..config import WorkflowProjectConfig
from .i18n import tr
from .workflow_definition_messages import saved_workflow_run_error_message
from .workflow_definition_session import SavedWorkflowRevision

_MAX_SAVED_RUN_INPUT_BYTES = 96 * 1024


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
        *,
        projects: Sequence[WorkflowProjectConfig] = (),
    ) -> None:
        super().__init__(parent)
        self.definition = definition
        self._allowed_roots = tuple(allowed_roots)
        project = next(
            (item for item in projects if item.id == definition.project_id),
            None,
        )
        self._project_workspaces = project.workspaces if project is not None else ()
        self._in_flight = False
        self._outcome_unknown = False
        self._available = True
        self._retry_allowed = False
        self._force_close = False
        self._closed_emitted = False

        self.setWindowTitle(tr("Run saved workflow revision"))
        self.setModal(True)
        self.resize(760, 730)

        layout = QVBoxLayout(self)
        details = QFormLayout()
        self.name_label = QLabel(definition.title or definition.document_name, self)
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
        self.workspace_label = QLabel(tr("Workspace"), self)
        self.project_workspace_selector = QComboBox(self)
        self.project_workspace_selector.setObjectName("savedWorkflowProjectWorkspace")
        self.project_workspace_selector.setAccessibleName(tr("Workspace"))
        for workspace in self._project_workspaces:
            self.project_workspace_selector.addItem(
                f"{workspace.name} — {workspace.path}",
                workspace.id,
            )
            self.project_workspace_selector.setItemData(
                self.project_workspace_selector.count() - 1,
                workspace.path,
                Qt.ItemDataRole.ToolTipRole,
            )
        self.project_workspace_selector.setVisible(bool(self._project_workspaces))
        self.workspace_edit = QLineEdit(self)
        self.workspace_edit.setPlaceholderText(tr("Choose an existing workspace folder"))
        self.workspace_browse_button = QPushButton(tr("Browse…"), self)
        self.workspace_browse_button.clicked.connect(self._choose_workspace)
        workspace_row.addWidget(self.workspace_edit, 1)
        workspace_row.addWidget(self.workspace_browse_button)
        layout.addWidget(self.workspace_label)
        layout.addWidget(self.project_workspace_selector)
        layout.addLayout(workspace_row)
        self.workspace_edit.setVisible(not self._project_workspaces)
        self.workspace_browse_button.setVisible(not self._project_workspaces)
        self.workspace_label.setVisible(True)

        layout.addWidget(QLabel(tr("JSON input"), self))
        self.input_editor = QPlainTextEdit(self)
        self.input_editor.setPlainText("{}")
        self.input_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.input_editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        layout.addWidget(self.input_editor, 2)

        self.debug_enabled = QCheckBox(tr("Start in debug mode"), self)
        self.debug_enabled.setObjectName("savedWorkflowDebugEnabled")
        self.debug_enabled.toggled.connect(self._debug_options_toggled)
        layout.addWidget(self.debug_enabled)
        self.initial_breakpoints_label = QLabel(tr("Initial breakpoints JSON"), self)
        layout.addWidget(self.initial_breakpoints_label)
        self.initial_breakpoints_editor = QPlainTextEdit(self)
        self.initial_breakpoints_editor.setObjectName("savedWorkflowInitialBreakpoints")
        self.initial_breakpoints_editor.setPlainText("[]")
        self.initial_breakpoints_editor.setMaximumHeight(76)
        self.initial_breakpoints_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.initial_breakpoints_editor.setFont(
            QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        )
        self.initial_breakpoints_editor.setEnabled(False)
        layout.addWidget(self.initial_breakpoints_editor)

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
        project_workspace_id = self.project_workspace_selector.currentData()
        if self._project_workspaces:
            if not isinstance(project_workspace_id, str):
                return None, "workspace_invalid"
            selection: dict[str, object] = {
                "project_id": self.definition.project_id,
                "workspace_id": project_workspace_id,
            }
        else:
            workspace = self._workspace_root()
            if workspace is None:
                return None, "workspace_invalid"
            selection = {"workspace_root": workspace}
        if not self._project_workspaces and not selection.get("workspace_root"):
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
        selection["input"] = value
        if self.debug_enabled.isChecked():
            breakpoints, breakpoint_error = self._initial_breakpoints()
            if breakpoint_error is not None or breakpoints is None:
                return None, breakpoint_error or "debug_options_invalid"
            selection["debug"] = {
                "enabled": True,
                "initial_breakpoints": breakpoints,
            }
        return selection, None

    def _initial_breakpoints(self) -> tuple[list[dict[str, object]] | None, str | None]:
        source = self.initial_breakpoints_editor.toPlainText()
        try:
            if len(source.encode("utf-8", errors="strict")) > _MAX_SAVED_RUN_INPUT_BYTES:
                return None, "request_too_large"
            value = json.loads(
                source,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, RecursionError):
            return None, "debug_options_invalid"
        if type(value) is not list:
            return None, "debug_options_invalid"
        result: list[dict[str, object]] = []
        identities: set[tuple[str, str | None]] = set()
        for item in value:
            if (
                type(item) is not dict
                or set(item) - {"node_pointer", "scope", "enabled"}
                or "node_pointer" not in item
            ):
                return None, "debug_options_invalid"
            node_pointer = item["node_pointer"]
            scope = item.get("scope")
            enabled = item.get("enabled", True)
            if (
                type(node_pointer) is not str
                or not node_pointer
                or len(node_pointer) > 4096
                or node_pointer.strip() != node_pointer
                or (scope is not None and type(scope) is not str)
                or (
                    type(scope) is str
                    and (not scope or len(scope) > 4096 or scope.strip() != scope)
                )
                or type(enabled) is not bool
            ):
                return None, "debug_options_invalid"
            identity = (node_pointer, scope)
            if identity in identities:
                return None, "debug_options_invalid"
            identities.add(identity)
            breakpoint: dict[str, object] = {
                "node_pointer": node_pointer,
                "enabled": enabled,
            }
            if scope is not None:
                breakpoint["scope"] = scope
            result.append(breakpoint)
        return result, None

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
        self._retry_allowed = retry_allowed
        self._set_editable(False)
        self.start_button.setEnabled(False)
        self.retry_button.setVisible(retry_allowed)
        self.retry_button.setEnabled(retry_allowed and self._available)
        self.close_button.setEnabled(True)
        self.status_label.setText(message)

    def set_failure(self, code: str) -> None:
        self._in_flight = False
        self._outcome_unknown = False
        self._set_editable(True)
        self.retry_button.setVisible(False)
        self.start_button.setEnabled(self._available)
        self.close_button.setEnabled(True)
        self.status_label.setText(saved_workflow_run_error_message(code))

    def set_retry_allowed(self, allowed: bool) -> None:
        self._retry_allowed = allowed
        if self._outcome_unknown:
            self.retry_button.setEnabled(allowed and self._available)
            self.retry_button.setVisible(allowed)

    def set_available(self, available: bool) -> None:
        self._available = available
        if self._in_flight:
            return
        if self._outcome_unknown:
            self.start_button.setEnabled(False)
            self.retry_button.setEnabled(available and self._retry_allowed)
        else:
            self.start_button.setEnabled(available)

    def accept_run(self) -> None:
        self._in_flight = False
        self._outcome_unknown = False
        self._force_close = True
        self.status_label.setText(tr("Workflow request accepted"))
        super().accept()
        self._emit_closed_once()

    def _submit(self) -> None:
        if not self._available or self._in_flight or self._outcome_unknown:
            return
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
        self.project_workspace_selector.setEnabled(editable)
        self.input_editor.setReadOnly(not editable)
        self.debug_enabled.setEnabled(editable)
        self.initial_breakpoints_editor.setReadOnly(not editable)
        self.initial_breakpoints_editor.setEnabled(editable and self.debug_enabled.isChecked())

    def _debug_options_toggled(self, enabled: bool) -> None:
        self.initial_breakpoints_editor.setEnabled(enabled and not self._in_flight)

    def reject(self) -> None:
        self.close()

    def force_close(self) -> None:
        self._force_close = True
        self.close()

    def confirm_console_exit(self) -> bool:
        if not self._in_flight and not self._outcome_unknown:
            return True
        answer = QMessageBox.question(
            self,
            tr("Unresolved saved run request"),
            tr(
                "The saved run may still be active on the server. Exiting does not cancel it, "
                "and the retry information will not be preserved after Console exits. Exit now?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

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
            "debug_options_invalid": (
                "Initial breakpoints must be a JSON array of unique node pointer and scope objects"
            ),
        }.get(code, "Workflow input is invalid")
    )
