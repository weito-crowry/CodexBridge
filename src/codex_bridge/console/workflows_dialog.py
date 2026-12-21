from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent, QFontDatabase
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr
from .workflow_execution_v2_widget import WorkflowExecutionV2Widget
from .workflow_graph_widget import WorkflowExecutionGraphWidget
from .workflow_messages import workflow_error_message
from .workflow_status_presentation import workflow_run_status_presentation

_MAX_WORKFLOW_YAML_BYTES = 64 * 1024
_KNOWN_WORKER_STATES = frozenset({"unknown", "not_started", "running", "completed", "failed"})
_SAFE_STATE = re.compile(r"^[a-zA-Z0-9_.-]{1,48}$")
_KNOWN_CODEX_JOB_STATES = frozenset(
    {"PREPARED", "MAYBE_SENT", "ACCEPTED", "RUNNING", "SUCCEEDED", "FAILED"}
)
_SAFE_JOB_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:\[\]-]{1,128}$", re.ASCII)
_MAX_JOB_LIST_ITEM_CHARS = 768
_SECRET_KEY_PARTS = ("authorization", "token", "api_key", "secret", "password")
_PATH_KEY_PARTS = ("path", "workspace_root", "cwd", "working_directory")
_WINDOWS_PATH = re.compile(r"(?i)\b[A-Z]:\\[^\r\n\"'<>|]+")
_WINDOWS_FORWARD_PATH = re.compile(r"(?i)\b[A-Z]:/[^\r\n\"'<>|]+")
_UNC_PATH = re.compile(r"(?<![A-Za-z0-9])\\\\[^\r\n\"'<>|]+")
_FILE_URI = re.compile(r"(?i)\bfile:[/\\]{2,}[^\r\n\"'<>|]+")
_POSIX_PATH = re.compile(r"(?<![:/A-Za-z0-9])/(?!/)[^\r\n\"'<>|]+")
_BEARER_VALUE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_AUTH_HEADER = re.compile(r"(?i)\bauthorization\s*:\s*[^\r\n,]+")
_SECRET_ASSIGNMENT = re.compile(r"(?i)\b(?:token|api[_-]?key|password|secret)\s*[:=]\s*\S+")


def workflow_status_label(
    status: object,
    business_status: object = None,
    *,
    verified: bool = True,
) -> str:
    return workflow_run_status_presentation(
        status,
        business_status,
        verified=verified,
    ).label


def _display_identifier(value: object) -> str:
    if not isinstance(value, str) or not value:
        return tr("Not available")
    if (
        len(value) > 128
        or any(character in value for character in "\r\n\t/\\")
        or _BEARER_VALUE.search(value)
        or _AUTH_HEADER.search(value)
        or _SECRET_ASSIGNMENT.search(value)
    ):
        return tr("Not available")
    return value


def _format_workflow_row(row: Mapping[str, object]) -> tuple[str, str] | None:
    workflow_id = row.get("workflow_id")
    if not isinstance(workflow_id, str):
        return None
    displayed_id = _display_identifier(workflow_id)
    if displayed_id == tr("Not available"):
        return None
    short_id = (
        displayed_id if len(displayed_id) <= 20 else f"{displayed_id[:10]}…{displayed_id[-8:]}"
    )
    text = tr(
        "{p0} · {p1} · started {p2} · updated {p3}",
        p0=short_id,
        p1=(
            workflow_status_label(
                row.get("status"),
                row.get("business_status"),
                verified=row.get("status_verified") is not False,
            )
        ),
        p2=_display_identifier(row.get("created_at")),
        p3=_display_identifier(row.get("updated_at")),
    )
    return workflow_id, text


def _safe_state(value: object) -> str:
    if isinstance(value, bool):
        return tr("Yes") if value else tr("No")
    if isinstance(value, str) and value in _KNOWN_WORKER_STATES and _SAFE_STATE.fullmatch(value):
        return value
    return tr("Unknown")


def _business_status_detail_label(value: object) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return tr("Business status: not set")
    if isinstance(value, str):
        return tr("Business status: {p0}", p0=tr(_display_identifier(value.strip().upper())))
    return tr("Business status: {p0}", p0=tr("Unknown"))


def _display_job_identifier(value: object) -> str:
    displayed = _display_identifier(value)
    if displayed == tr("Not available") or not _SAFE_JOB_IDENTIFIER.fullmatch(displayed):
        return tr("Not available")
    return displayed


def _display_codex_job_state(value: object) -> str:
    if isinstance(value, str) and value in _KNOWN_CODEX_JOB_STATES:
        return value
    return tr("Unknown")


def _codex_job_list_item(index: int, job: Mapping[str, object]) -> str:
    displayed = tr(
        "Job {p0}: task identity {p1} · state {p2} · job ID {p3} · thread ID {p4} · turn ID {p5}",
        p0=index,
        p1=_display_job_identifier(job.get("task_identity")),
        p2=_display_codex_job_state(job.get("state")),
        p3=_display_job_identifier(job.get("job_id")),
        p4=_display_job_identifier(job.get("thread_id")),
        p5=_display_job_identifier(job.get("turn_id")),
    )
    return displayed[:_MAX_JOB_LIST_ITEM_CHARS]


def _redact_result(value: object, *, key: str = "") -> object:
    normalized_key = key.casefold().replace("-", "_")
    if any(part in normalized_key for part in _SECRET_KEY_PARTS + _PATH_KEY_PARTS):
        return tr("[redacted]")
    if isinstance(value, Mapping):
        return {
            str(child_key): _redact_result(child_value, key=str(child_key))
            for child_key, child_value in value.items()
        }
    if isinstance(value, list):
        return [_redact_result(child) for child in value]
    if isinstance(value, str):
        sanitized = _AUTH_HEADER.sub(tr("[redacted]"), value)
        sanitized = _SECRET_ASSIGNMENT.sub(tr("[redacted]"), sanitized)
        sanitized = _BEARER_VALUE.sub(tr("[redacted]"), sanitized)
        sanitized = _WINDOWS_PATH.sub(tr("[path hidden]"), sanitized)
        sanitized = _WINDOWS_FORWARD_PATH.sub(tr("[path hidden]"), sanitized)
        sanitized = _UNC_PATH.sub(tr("[path hidden]"), sanitized)
        sanitized = _FILE_URI.sub(tr("[path hidden]"), sanitized)
        return _POSIX_PATH.sub(tr("[path hidden]"), sanitized)
    return value


def _extract_final_text(payload: object) -> str | None:
    current = payload
    for _depth in range(8):
        if not isinstance(current, Mapping):
            return None
        final_text = current.get("final_text")
        if isinstance(final_text, str):
            return final_text
        current = current.get("result")
    return None


class WorkflowManagementDialog(QDialog):
    """A nonmodal, read-only view over the existing workflow control API."""

    workflow_selected = Signal(str)
    selection_cleared = Signal()
    refresh_requested = Signal()
    start_requested = Signal()
    result_requested = Signal()
    graph_visibility_changed = Signal(bool)
    saved_definitions_requested = Signal()
    saved_definitions_close_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Workflow management"))
        self.setModal(False)
        self.resize(900, 760)
        self._current_workflow_id: str | None = None
        self._graph_tab_active = False
        self._saved_definitions_open = False

        root = QVBoxLayout(self)
        self.bridge_state_label = QLabel(tr("Bridge unavailable"), self)
        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        root.addWidget(self.bridge_state_label)
        root.addWidget(self.status_label)

        self.content_scroll_area = QScrollArea(self)
        self.content_scroll_area.setWidgetResizable(True)
        content = QWidget(self.content_scroll_area)
        content_layout = QVBoxLayout(content)

        upper = QHBoxLayout()
        list_group = QGroupBox(tr("Workflow list"), content)
        list_layout = QVBoxLayout(list_group)
        self.workflow_list = QListWidget(list_group)
        self.workflow_list.currentItemChanged.connect(self._selection_changed)
        list_layout.addWidget(self.workflow_list)
        upper.addWidget(list_group, 1)

        detail_group = QGroupBox(tr("Selected workflow details"), content)
        detail_form = QFormLayout(detail_group)
        self.detail_labels = {
            key: QLabel(tr("Not available"), detail_group)
            for key in (
                "workflow_id",
                "status",
                "business_status",
                "created_at",
                "updated_at",
                "job_id",
                "thread_id",
                "worker_state",
                "terminal",
                "error",
            )
        }
        for key, label in (
            ("workflow_id", tr("Workflow ID")),
            ("status", tr("Status")),
            ("business_status", tr("Business status")),
            ("created_at", tr("Started")),
            ("updated_at", tr("Updated")),
            ("job_id", tr("Job ID")),
            ("thread_id", tr("Codex thread ID")),
            ("worker_state", tr("Worker state")),
            ("terminal", tr("Terminal")),
            ("error", tr("Error classification")),
        ):
            self.detail_labels[key].setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            detail_form.addRow(label, self.detail_labels[key])
        upper.addWidget(detail_group, 2)
        content_layout.addLayout(upper, 2)

        self.jobs_group = QGroupBox(tr("Codex jobs"), content)
        jobs_layout = QVBoxLayout(self.jobs_group)
        self.job_list = QListWidget(self.jobs_group)
        self.job_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.job_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.job_list.setWordWrap(False)
        self.job_list.setMaximumHeight(96)
        jobs_layout.addWidget(self.job_list)
        self.jobs_group.setVisible(False)
        content_layout.addWidget(self.jobs_group)

        self.result_tabs = QTabWidget(content)
        result_group = QGroupBox(tr("Result"), self.result_tabs)
        result_layout = QVBoxLayout(result_group)
        result_layout.addWidget(QLabel(tr("Final text"), result_group))
        self.final_text_view = QPlainTextEdit(result_group)
        self.final_text_view.setReadOnly(True)
        self.final_text_view.setMaximumHeight(110)
        result_layout.addWidget(self.final_text_view)
        result_layout.addWidget(QLabel(tr("Complete JSON result"), result_group))
        self.result_json = QPlainTextEdit(result_group)
        self.result_json.setReadOnly(True)
        self.result_json.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.result_json.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        result_layout.addWidget(self.result_json, 1)
        self.result_tabs.addTab(result_group, tr("Result"))
        self.graph_stack = QStackedWidget(self.result_tabs)
        self.graph_widget = WorkflowExecutionGraphWidget(self.graph_stack)
        self.graph_v2_widget = WorkflowExecutionV2Widget(self.graph_stack)
        self.graph_stack.addWidget(self.graph_widget)
        self.graph_stack.addWidget(self.graph_v2_widget)
        self.result_tabs.addTab(self.graph_stack, tr("Execution graph"))
        # Keep the combined Result/Graph page within the regular dialog height.
        self.result_tabs.setMaximumHeight(380)
        self.result_tabs.currentChanged.connect(self._result_tab_changed)
        content_layout.addWidget(self.result_tabs, 3)
        self.content_scroll_area.setWidget(content)
        root.addWidget(self.content_scroll_area, 1)

        button_rows = QVBoxLayout()
        button_rows.setContentsMargins(0, 0, 0, 0)
        button_rows.setSpacing(0)
        primary_buttons = QHBoxLayout()
        primary_buttons.setContentsMargins(0, 0, 0, 0)
        secondary_buttons = QHBoxLayout()
        secondary_buttons.setContentsMargins(0, 0, 0, 0)
        self.refresh_button = QPushButton(tr("Update"), self)
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        self.saved_definitions_button = QPushButton(tr("Saved definitions"), self)
        self.saved_definitions_button.clicked.connect(self.saved_definitions_requested.emit)
        self.start_button = QPushButton(tr("New run"), self)
        self.start_button.clicked.connect(self.start_requested.emit)
        self.result_button = QPushButton(tr("Show result"), self)
        self.result_button.setEnabled(False)
        self.result_button.clicked.connect(self.result_requested.emit)
        self.copy_button = QPushButton(tr("Copy full ID"), self)
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self.copy_selected_id)
        self.close_button = QPushButton(tr("Close"), self)
        self.close_button.clicked.connect(self.close)
        primary_buttons.addWidget(self.refresh_button)
        primary_buttons.addWidget(self.saved_definitions_button)
        primary_buttons.addWidget(self.start_button)
        primary_buttons.addStretch(1)
        secondary_buttons.addWidget(self.result_button)
        secondary_buttons.addWidget(self.copy_button)
        secondary_buttons.addStretch(1)
        secondary_buttons.addWidget(self.close_button)
        button_rows.addLayout(primary_buttons)
        button_rows.addLayout(secondary_buttons)
        root.addLayout(button_rows)

    @property
    def selected_workflow_id(self) -> str | None:
        return self._current_workflow_id

    @property
    def graph_tab_active(self) -> bool:
        return self._graph_tab_active

    def _result_tab_changed(self, index: int) -> None:
        active = index == 1
        if active == self._graph_tab_active:
            return
        self._graph_tab_active = active
        self.graph_visibility_changed.emit(active)

    def set_bridge_ready(self, ready: bool) -> None:
        self.bridge_state_label.setText(
            tr("Bridge ready for workflows") if ready else tr("Bridge unavailable")
        )
        if not ready:
            self.start_button.setEnabled(False)

    def set_start_enabled(self, enabled: bool) -> None:
        self.start_button.setEnabled(enabled)

    def set_definitions_enabled(self, enabled: bool) -> None:
        self.saved_definitions_button.setEnabled(enabled)

    def set_saved_definitions_open(self, opened: bool) -> None:
        self._saved_definitions_open = opened

    def show_execution_schema(self, version: int) -> None:
        self.graph_stack.setCurrentIndex(1 if version == 2 else 0)

    def set_message(self, message: str) -> None:
        self.status_label.setText(message)

    def set_workflows(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        selected_workflow_id: str | None = None,
    ) -> bool:
        target_rows: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        for row in rows[:50]:
            if not isinstance(row, Mapping):
                continue
            formatted = _format_workflow_row(row)
            if formatted is None:
                continue
            workflow_id, text = formatted
            if workflow_id in seen_ids:
                continue
            seen_ids.add(workflow_id)
            target_rows.append((workflow_id, text))

        current = self._current_workflow_id
        target_ids = [workflow_id for workflow_id, _text in target_rows]
        target_id_set = set(target_ids)
        selected: str | None
        if selected_workflow_id in target_id_set:
            selected = selected_workflow_id
        elif current in target_id_set:
            selected = current
        else:
            selected = target_ids[0] if target_ids else None

        old_items = [self.workflow_list.item(index) for index in range(self.workflow_list.count())]
        old_ids = [
            item.data(Qt.ItemDataRole.UserRole)
            if isinstance(item.data(Qt.ItemDataRole.UserRole), str)
            else None
            for item in old_items
        ]
        old_text_by_id = {
            item_id: item.text()
            for item_id, item in zip(old_ids, old_items, strict=True)
            if isinstance(item_id, str)
        }
        target_text_by_id = dict(target_rows)
        scrollbar = self.workflow_list.verticalScrollBar()
        scroll_value = scrollbar.value()
        selected_row_changed = (
            selected == current
            and isinstance(selected, str)
            and old_text_by_id.get(selected) != target_text_by_id.get(selected)
        )

        if old_ids == target_ids:
            items_by_id = {
                item_id: item
                for item_id, item in zip(old_ids, old_items, strict=True)
                if isinstance(item_id, str)
            }
            text_changed = False
            for workflow_id, text in target_rows:
                item = items_by_id[workflow_id]
                if item.text() != text:
                    item.setText(text)
                    text_changed = True
            if selected != self._current_workflow_id:
                previous_blocked = self.workflow_list.blockSignals(True)
                try:
                    if selected is None:
                        self.workflow_list.setCurrentRow(-1)
                    else:
                        self.workflow_list.setCurrentItem(items_by_id[selected])
                finally:
                    self.workflow_list.blockSignals(previous_blocked)
                self._apply_selection(selected)
            elif not text_changed:
                return False
            if scrollbar.value() != scroll_value:
                scrollbar.setValue(scroll_value)
            return selected_row_changed

        existing_items_by_id: dict[str, QListWidgetItem] = {}
        for item_id, item in zip(old_ids, old_items, strict=True):
            if isinstance(item_id, str) and item_id not in existing_items_by_id:
                existing_items_by_id[item_id] = item

        previous_blocked = self.workflow_list.blockSignals(True)
        try:
            while self.workflow_list.count():
                self.workflow_list.takeItem(0)
            target_items: dict[str, QListWidgetItem] = {}
            for index, (workflow_id, text) in enumerate(target_rows):
                target_item = existing_items_by_id.get(workflow_id)
                if target_item is None:
                    target_item = QListWidgetItem(text)
                elif target_item.text() != text:
                    target_item.setText(text)
                target_item.setData(Qt.ItemDataRole.UserRole, workflow_id)
                self.workflow_list.insertItem(index, target_item)
                target_items[workflow_id] = target_item
            if selected is None:
                self.workflow_list.setCurrentRow(-1)
            else:
                self.workflow_list.setCurrentItem(target_items[selected])
        finally:
            self.workflow_list.blockSignals(previous_blocked)
        scrollbar.setValue(scroll_value)
        self._apply_selection(selected)
        return selected_row_changed

    def _selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        workflow_id = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        self._apply_selection(workflow_id if isinstance(workflow_id, str) else None)

    def _apply_selection(self, workflow_id: str | None) -> None:
        if workflow_id == self._current_workflow_id:
            return
        self._current_workflow_id = workflow_id
        copy_enabled = workflow_id is not None
        if self.copy_button.isEnabled() != copy_enabled:
            self.copy_button.setEnabled(copy_enabled)
        if self.result_button.isEnabled():
            self.result_button.setEnabled(False)
        self.clear_detail()
        self.clear_result()
        self.graph_widget.clear_data()
        self.graph_v2_widget.clear_data()
        if workflow_id is not None:
            self.workflow_selected.emit(workflow_id)
        else:
            self.selection_cleared.emit()

    def clear_selection(self) -> None:
        previous_blocked = self.workflow_list.blockSignals(True)
        try:
            self.workflow_list.clearSelection()
            self.workflow_list.setCurrentRow(-1)
        finally:
            self.workflow_list.blockSignals(previous_blocked)
        self._apply_selection(None)

    def clear_detail(self) -> None:
        for label in self.detail_labels.values():
            placeholder = tr("Not available")
            if label.text() != placeholder:
                label.setText(placeholder)
        self._sync_job_items([])
        if not self.jobs_group.isHidden():
            self.jobs_group.setVisible(False)

    def clear_result(self) -> None:
        if self.final_text_view.toPlainText():
            self.final_text_view.clear()
        if self.result_json.toPlainText():
            self.result_json.clear()

    def set_detail(self, detail: Mapping[str, object], *, error_code: str | None = None) -> None:
        status = detail.get("status")
        values = {
            "workflow_id": _display_identifier(detail.get("workflow_id")),
            "status": workflow_status_label(status, detail.get("business_status")),
            "business_status": _business_status_detail_label(detail.get("business_status")),
            "created_at": _display_identifier(detail.get("created_at")),
            "updated_at": _display_identifier(detail.get("updated_at")),
            "job_id": _display_identifier(detail.get("job_id")),
            "thread_id": _display_identifier(detail.get("thread_id")),
            "worker_state": _safe_state(detail.get("worker_state")),
            "terminal": _safe_state(detail.get("terminal")),
        }
        for key, value in values.items():
            label = self.detail_labels[key]
            if label.text() != value:
                label.setText(value)
        failure_state = status in {"failed", "failed_to_start", "needs_reconciliation", "unknown"}
        classification = error_code or (str(status) if failure_state else "")
        error_text = workflow_error_message(classification) if classification else tr("None")
        if self.detail_labels["error"].text() != error_text:
            self.detail_labels["error"].setText(error_text)
        max_jobs = detail.get("max_live_codex_jobs")
        two_job_workflow = type(max_jobs) is int and max_jobs == 2
        jobs_visible = not self.jobs_group.isHidden()
        if jobs_visible != two_job_workflow:
            self.jobs_group.setVisible(two_job_workflow)
        jobs = detail.get("jobs")
        job_texts: list[str] = []
        if two_job_workflow and isinstance(jobs, list):
            for index, job in enumerate(jobs[:2], start=1):
                if isinstance(job, Mapping):
                    job_texts.append(_codex_job_list_item(index, job))
        self._sync_job_items(job_texts)
        result_enabled = status == "succeeded"
        if self.result_button.isEnabled() != result_enabled:
            self.result_button.setEnabled(result_enabled)

    def _sync_job_items(self, texts: Sequence[str]) -> None:
        for index, text in enumerate(texts):
            if index < self.job_list.count():
                item = self.job_list.item(index)
                if item.text() != text:
                    item.setText(text)
            else:
                self.job_list.addItem(text)
        while self.job_list.count() > len(texts):
            self.job_list.takeItem(self.job_list.count() - 1)

    def set_error_classification(self, code: str) -> None:
        self.detail_labels["error"].setText(workflow_error_message(code))

    def set_result(self, payload: object) -> None:
        safe_payload = _redact_result(payload)
        json_text = json.dumps(safe_payload, ensure_ascii=False, indent=2)
        final_text = _extract_final_text(payload)
        final_text_display = str(_redact_result(final_text)) if final_text is not None else ""
        if self.result_json.toPlainText() != json_text:
            self.result_json.setPlainText(json_text)
        if self.final_text_view.toPlainText() != final_text_display:
            self.final_text_view.setPlainText(final_text_display)

    def copy_selected_id(self) -> None:
        application = QApplication.instance()
        if self._current_workflow_id is None or not isinstance(application, QApplication):
            return
        application.clipboard().setText(self._current_workflow_id)
        self.set_message(tr("Full workflow ID copied"))

    def reject(self) -> None:
        if self._saved_definitions_open:
            self.saved_definitions_close_requested.emit()
            return
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._saved_definitions_open:
            event.ignore()
            self.saved_definitions_close_requested.emit()
            return
        super().closeEvent(event)


class StartWorkflowDialog(QDialog):
    """Collects a YAML file and workspace path for a single workflow request."""

    submitted = Signal(str, object)

    def __init__(
        self,
        allowed_roots: Sequence[str] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("New workflow run"))
        self.setModal(True)
        self.resize(680, 340)
        self._allowed_roots = tuple(allowed_roots)
        self._workflow_yaml: str | None = None
        self._request_id: str | None = None
        self._payload: dict[str, object] | None = None
        self._request_in_flight = False
        self._outcome_unknown = False
        self._submission_allowed = True
        self._force_close = False

        layout = QVBoxLayout(self)
        form = QFormLayout()
        yaml_row = QHBoxLayout()
        self.yaml_path_edit = QLineEdit(self)
        self.yaml_path_edit.setPlaceholderText(tr("Choose a .yaml or .yml file"))
        self.yaml_path_edit.textChanged.connect(self._load_yaml_file)
        yaml_row.addWidget(self.yaml_path_edit, 1)
        self.yaml_browse_button = QPushButton(tr("Browse…"), self)
        self.yaml_browse_button.clicked.connect(self._choose_yaml_file)
        yaml_row.addWidget(self.yaml_browse_button)
        form.addRow(tr("Workflow YAML"), yaml_row)

        workspace_row = QHBoxLayout()
        self.workspace_path_edit = QLineEdit(self)
        self.workspace_path_edit.setPlaceholderText(tr("Choose an existing absolute folder"))
        self.workspace_path_edit.textChanged.connect(self._update_preview)
        workspace_row.addWidget(self.workspace_path_edit, 1)
        self.workspace_browse_button = QPushButton(tr("Browse…"), self)
        self.workspace_browse_button.clicked.connect(self._choose_workspace)
        workspace_row.addWidget(self.workspace_browse_button)
        form.addRow(tr("Codex workspace"), workspace_row)
        self.job_count_combo = QComboBox(self)
        self.job_count_combo.addItem(tr("1 Codex job"), 1)
        self.job_count_combo.addItem(tr("2 Codex jobs"), 2)
        self.job_count_combo.currentIndexChanged.connect(self._update_job_count_notice)
        form.addRow(tr("Number of Codex jobs"), self.job_count_combo)
        self.input_preview = QLabel("{}", self)
        form.addRow(tr("JSON input"), self.input_preview)
        layout.addLayout(form)

        self.job_count_notice = QLabel(
            tr("Two Codex jobs run sequentially; job 2 starts after job 1 completes."), self
        )
        self.job_count_notice.setWordWrap(True)
        self.job_count_notice.setVisible(False)
        layout.addWidget(self.job_count_notice)

        self.preview_label = QLabel(tr("Select a YAML file and workspace folder."), self)
        self.preview_label.setWordWrap(True)
        layout.addWidget(self.preview_label)
        self.error_label = QLabel("", self)
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        self.submit_button = QPushButton(tr("Run workflow"), self)
        self.submit_button.setEnabled(False)
        self.submit_button.clicked.connect(self.submit)
        self.retry_button = QPushButton(tr("Retry same request"), self)
        self.retry_button.setVisible(False)
        self.retry_button.clicked.connect(self.retry_same_request)
        self.cancel_button = QPushButton(tr("Close"), self)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addStretch(1)
        buttons.addWidget(self.retry_button)
        buttons.addWidget(self.submit_button)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

    @property
    def has_unknown_outcome(self) -> bool:
        return self._outcome_unknown and self._payload is not None

    def present(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _update_job_count_notice(self, *_args: object) -> None:
        self.job_count_notice.setVisible(self.job_count_combo.currentData() == 2)

    def set_retry_allowed(self, allowed: bool) -> None:
        if self.has_unknown_outcome:
            self.retry_button.setVisible(allowed)
            self.retry_button.setEnabled(allowed and self._submission_allowed)

    def set_submission_enabled(self, allowed: bool) -> None:
        self._submission_allowed = allowed
        if self._payload is None:
            self._update_preview()
        elif self.has_unknown_outcome:
            self.retry_button.setEnabled(allowed and self.retry_button.isVisible())

    def _choose_yaml_file(self) -> None:
        filename, _selected_filter = QFileDialog.getOpenFileName(
            self,
            tr("Choose workflow YAML"),
            "",
            tr("YAML files (*.yaml *.yml)"),
        )
        if filename:
            self.yaml_path_edit.setText(filename)

    def _choose_workspace(self) -> None:
        initial_directory = next((root for root in self._allowed_roots if Path(root).is_dir()), "")
        directory = QFileDialog.getExistingDirectory(
            self,
            tr("Choose Codex workspace"),
            initial_directory,
        )
        if directory:
            self.workspace_path_edit.setText(directory)

    def _load_yaml_file(self, filename: str) -> None:
        self._workflow_yaml = None
        self.error_label.clear()
        if not filename:
            self._update_preview()
            return
        path = Path(filename)
        if path.suffix.casefold() not in {".yaml", ".yml"} or not path.is_file():
            self.error_label.setText(tr("Choose an existing .yaml or .yml file"))
            self._update_preview()
            return
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_WORKFLOW_YAML_BYTES + 1)
        except OSError:
            self.error_label.setText(tr("Workflow YAML could not be read"))
            self._update_preview()
            return
        if len(raw) > _MAX_WORKFLOW_YAML_BYTES:
            self.error_label.setText(tr("Workflow YAML exceeds 64 KiB"))
            self._update_preview()
            return
        try:
            self._workflow_yaml = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            self.error_label.setText(tr("Workflow YAML must be UTF-8"))
            self._update_preview()
            return
        self._update_preview()

    def _workspace_root(self) -> str | None:
        raw = self.workspace_path_edit.text().strip()
        if not raw:
            return None
        try:
            path = Path(raw).expanduser()
            if not path.is_absolute() or not path.is_dir():
                return None
            return str(path.resolve())
        except (OSError, RuntimeError, ValueError):
            return None

    def _update_preview(self, *_args: object) -> None:
        if self._payload is not None:
            return
        filename = self.yaml_path_edit.text().strip()
        workspace = self._workspace_root()
        if self._workflow_yaml is None or workspace is None:
            self.preview_label.setText(
                tr("Select a valid YAML file and existing workspace folder.")
            )
            self.submit_button.setEnabled(False)
            return
        self.preview_label.setText(
            tr("Workflow file: {p0}\nCodex workspace: {p1}", p0=Path(filename).name, p1=workspace)
        )
        self.submit_button.setEnabled(self._submission_allowed)

    def submit(self) -> None:
        if not self._submission_allowed or self._request_in_flight:
            return
        if self._payload is not None:
            self.retry_same_request()
            return
        self._load_yaml_file(self.yaml_path_edit.text().strip())
        workspace = self._workspace_root()
        if self._workflow_yaml is None or workspace is None:
            self._update_preview()
            return
        self._request_id = str(uuid4())
        self._payload = {
            "client_request_id": self._request_id,
            "workflow_yaml": self._workflow_yaml,
            "input": {},
            "workspace_root": workspace,
        }
        if self.job_count_combo.currentData() == 2:
            self._payload["max_live_codex_jobs"] = 2
        self._freeze_input()
        self._send_saved_request()

    def _freeze_input(self) -> None:
        for widget in (
            self.yaml_path_edit,
            self.yaml_browse_button,
            self.workspace_path_edit,
            self.workspace_browse_button,
            self.job_count_combo,
            self.submit_button,
        ):
            widget.setEnabled(False)

    def _send_saved_request(self) -> None:
        if self._request_id is not None and self._payload is not None:
            self._request_in_flight = True
            self._outcome_unknown = False
            self.cancel_button.setEnabled(False)
            self.error_label.setText(tr("Sending workflow request…"))
            self.retry_button.setVisible(False)
            self.submitted.emit(self._request_id, dict(self._payload))

    def retry_same_request(self) -> None:
        if (
            not self._submission_allowed
            or self._request_in_flight
            or self._request_id is None
            or self._payload is None
        ):
            return
        self._send_saved_request()

    def show_request_failure(
        self, code: str, *, outcome_unknown: bool, retry_allowed: bool
    ) -> None:
        self._request_in_flight = False
        self._outcome_unknown = outcome_unknown
        self.error_label.setText(workflow_error_message(code))
        if outcome_unknown:
            if retry_allowed:
                self.error_label.setText(
                    tr(
                        "Send result is unknown. Update the list and do not start a new run. "
                        "You may retry this same request ID and payload."
                    )
                )
            else:
                self.error_label.setText(
                    tr("Send result is unknown. Update the list and do not start a new run.")
                )
        self.retry_button.setVisible(retry_allowed)
        self.retry_button.setEnabled(retry_allowed and self._submission_allowed)
        self.cancel_button.setEnabled(not self._request_in_flight)

    def show_request_accepted(self) -> None:
        self._request_in_flight = False
        self._outcome_unknown = False
        self.error_label.setText(tr("Workflow request accepted"))
        self.accept()

    def force_close(self) -> None:
        self._force_close = True
        self.close()

    def reject(self) -> None:
        if not self._force_close:
            if self._request_in_flight:
                return
            if self._outcome_unknown:
                if not self._confirm_unknown_outcome_close():
                    return
                self._force_close = True
        super().reject()

    def _confirm_unknown_outcome_close(self) -> bool:
        answer = QMessageBox.question(
            self,
            tr("Unresolved workflow request"),
            tr(
                "Closing this dialog does not cancel the request sent to the server. "
                "Any job it started may continue. Check the workflow list before starting "
                "another run."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def confirm_console_exit(self) -> bool:
        if not self._request_in_flight and not self._outcome_unknown:
            return True
        answer = QMessageBox.question(
            self,
            tr("Unresolved workflow request"),
            tr(
                "The workflow request may already have started a server-side run. "
                "Exiting does not cancel it, and the retry information will not be "
                "preserved after Console exits. Exit now?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._force_close:
            super().closeEvent(event)
            return
        if self._request_in_flight:
            event.ignore()
            return
        if self._outcome_unknown:
            if not self._confirm_unknown_outcome_close():
                event.ignore()
                return
            self._force_close = True
        super().closeEvent(event)
