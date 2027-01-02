from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast
from uuid import uuid4

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr

Json = dict[str, Any]
_DEBUG_STATES = frozenset({"ACTIVE", "PAUSED", "PERMIT_RECORDED", "CLOSED"})
_COMMAND_REJECTED_CODES = frozenset(
    {
        "debug_binding_mismatch",
        "debug_invalid",
        "debug_not_found",
        "debug_revision_conflict",
        "debug_unsupported",
    }
)


@dataclass(frozen=True, slots=True)
class _DebugRequest:
    key: str
    operation: str
    run_id: str
    execution_id: str | None
    selection_generation: int
    expected_revision: int | None = None
    visit_key: str | None = None
    command: str | None = None
    idempotency_key: str | None = None
    breakpoint_id: str | None = None


class WorkflowRunDebugPanel(QWidget):
    """Run-bound R4 controls embedded in the existing Workflow detail area."""

    debug_markers_changed = Signal(object, object, object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._client: Any = None
        self._ready: Callable[[], tuple[bool, str | None]] = lambda: (False, None)
        self._run_id: str | None = None
        self._execution_id: str | None = None
        self._selected_node_pointer: str | None = None
        self._selection_generation = 0
        self._active = False
        self._state: Json | None = None
        self._inspection: Json | None = None
        self._requests: dict[str, _DebugRequest] = {}
        self._latest_state_key: str | None = None
        self._mutation_key: str | None = None
        self._preview_key: str | None = None
        self._retry_commands: dict[tuple[str, str | None], _DebugRequest] = {}
        self._waiting_commands: dict[tuple[str, str | None], tuple[str, int]] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        self.identity = QLabel(tr("Select a Workflow run."), self)
        self.identity.setWordWrap(True)
        layout.addWidget(self.identity)

        state_form = QFormLayout()
        self.state_label = QLabel("—", self)
        self.revision_label = QLabel("—", self)
        self.visit_label = QLabel("—", self)
        for label in (self.state_label, self.revision_label, self.visit_label):
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setWordWrap(True)
        state_form.addRow(tr("Debug state"), self.state_label)
        state_form.addRow(tr("Session revision"), self.revision_label)
        state_form.addRow(tr("Paused visit"), self.visit_label)
        layout.addLayout(state_form)
        self.paused_node_label = QLabel(tr("Paused node: none"), self)
        self.paused_node_label.setWordWrap(True)
        self.paused_node_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.paused_node_label)

        controls = QHBoxLayout()
        self.refresh_button = QPushButton(tr("Refresh debug state"), self)
        self.refresh_button.clicked.connect(self.refresh)
        self.step_button = QPushButton(tr("Step"), self)
        self.step_button.clicked.connect(lambda: self._send_command("STEP"))
        self.continue_button = QPushButton(tr("Continue"), self)
        self.continue_button.clicked.connect(lambda: self._send_command("CONTINUE"))
        self.retry_button = QPushButton(tr("Retry command (same identity)"), self)
        self.retry_button.clicked.connect(self.retry_command)
        controls.addWidget(self.refresh_button)
        controls.addWidget(self.step_button)
        controls.addWidget(self.continue_button)
        controls.addWidget(self.retry_button)
        layout.addLayout(controls)

        self.breakpoints = QTreeWidget(self)
        self.breakpoints.setHeaderLabels([tr("Breakpoint"), tr("Scope"), tr("Enabled")])
        self.breakpoints.setRootIsDecorated(False)
        self.breakpoints.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.breakpoints.itemSelectionChanged.connect(self._update_actions)
        self.breakpoints.setMinimumHeight(80)
        layout.addWidget(self.breakpoints, 1)

        breakpoint_controls = QHBoxLayout()
        self.node_pointer = QLabel(tr("Selected node: none"), self)
        self.node_pointer.setWordWrap(True)
        self.node_pointer.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.scope_edit = QLineEdit(self)
        self.scope_edit.setPlaceholderText(tr("Optional invocation scope"))
        self.scope_edit.setAccessibleName(tr("Optional invocation scope"))
        self.add_breakpoint_button = QPushButton(tr("Add selected node"), self)
        self.add_breakpoint_button.clicked.connect(self.add_breakpoint)
        self.toggle_breakpoint_button = QPushButton(tr("Toggle breakpoint"), self)
        self.toggle_breakpoint_button.clicked.connect(self.toggle_breakpoint)
        self.remove_breakpoint_button = QPushButton(tr("Remove breakpoint"), self)
        self.remove_breakpoint_button.clicked.connect(self.remove_breakpoint)
        breakpoint_controls.addWidget(self.node_pointer, 2)
        breakpoint_controls.addWidget(self.scope_edit, 1)
        breakpoint_controls.addWidget(self.add_breakpoint_button)
        breakpoint_controls.addWidget(self.toggle_breakpoint_button)
        breakpoint_controls.addWidget(self.remove_breakpoint_button)
        layout.addLayout(breakpoint_controls)

        self.inspect_tabs = QTabWidget(self)
        self.input_view = self._read_only_json_view("workflowPausedInput")
        self.variables_view = self._read_only_json_view("workflowPausedVariables")
        self.control_view = self._read_only_json_view("workflowPausedControl")
        self.preview_view = self._read_only_json_view("workflowJqPreviewOutput")
        self.inspect_tabs.addTab(self.input_view, tr("Paused input"))
        self.inspect_tabs.addTab(self.variables_view, tr("Variables"))
        self.inspect_tabs.addTab(self.control_view, tr("Control"))
        self.inspect_tabs.addTab(self.preview_view, tr("jq preview"))
        layout.addWidget(self.inspect_tabs, 2)

        preview_row = QHBoxLayout()
        self.preview_expression = QLineEdit(self)
        self.preview_expression.setPlaceholderText(tr("jq expression"))
        self.preview_expression.setAccessibleName(tr("jq expression"))
        self.preview_button = QPushButton(tr("Preview"), self)
        self.preview_button.clicked.connect(self.preview)
        preview_row.addWidget(self.preview_expression, 1)
        preview_row.addWidget(self.preview_button)
        layout.addLayout(preview_row)

        self.status = QLabel(tr("Select a Workflow run."), self)
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self._render()

    @staticmethod
    def _read_only_json_view(object_name: str) -> QPlainTextEdit:
        view = QPlainTextEdit()
        view.setObjectName(object_name)
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        return view

    def bind(self, client: Any, readiness: Callable[[], tuple[bool, str | None]]) -> None:
        self._client = client
        self._ready = readiness
        client.workflow_succeeded.connect(self._request_succeeded)
        client.workflow_failed.connect(self._request_failed)

    def shutdown(self) -> None:
        self._active = False
        self._selection_generation += 1
        self._state = None
        self._inspection = None
        if self._client is not None:
            for signal, handler in (
                (self._client.workflow_succeeded, self._request_succeeded),
                (self._client.workflow_failed, self._request_failed),
            ):
                disconnect = getattr(signal, "disconnect", None)
                if callable(disconnect):
                    try:
                        disconnect(handler)
                    except (RuntimeError, TypeError):
                        pass
        self._requests.clear()
        self._latest_state_key = None
        self._mutation_key = None
        self._preview_key = None
        self._emit_markers()
        self._render()

    def activate(self, active: bool) -> None:
        self._active = active
        if active and self._run_id is not None and self._state is None:
            self.refresh()
        self._update_actions()

    def select(
        self,
        run_id: str | None,
        execution_id: str | None,
        node_pointer: str | None,
    ) -> None:
        target_changed = (run_id, execution_id) != (self._run_id, self._execution_id)
        if target_changed:
            self._selection_generation += 1
            self._run_id = run_id
            self._execution_id = execution_id
            self._state = None
            self._inspection = None
            self._latest_state_key = None
            self._mutation_key = None
            self._preview_key = None
            self._emit_markers()
        self._selected_node_pointer = node_pointer
        if run_id is None:
            self.status.setText(tr("Select a Workflow run."))
        elif target_changed:
            self.status.setText(tr("Loading debug state…"))
            if self._active:
                self.refresh()
        self._render()

    def refresh(self) -> None:
        if not self._active or self._run_id is None:
            return
        expected_revision = self._state_revision()
        visit_key = self._visit_key()
        context = self._new_request("state", expected_revision, visit_key)
        self._latest_state_key = context.key
        self._dispatch(
            context,
            lambda token: self._client.get_control_workflow_debug_state(
                context.run_id,
                token,
                key=context.key,
                execution_id=context.execution_id,
            ),
        )
        self._update_actions()

    def add_breakpoint(self) -> None:
        if (
            self._state is None
            or not isinstance(self._selected_node_pointer, str)
            or not self._selected_node_pointer
            or self._selected_node_pointer.startswith("@scope:")
        ):
            return
        scope = self.scope_edit.text().strip() or None
        context = self._new_request("breakpoint_add", self._state_revision(), None)
        payload: dict[str, object] = {
            "node_pointer": self._selected_node_pointer,
            "expected_revision": context.expected_revision,
            "enabled": True,
        }
        if scope is not None:
            payload["scope"] = scope
        self._dispatch(
            context,
            lambda token: self._client.post_control_workflow_debug(
                context.run_id,
                "breakpoints",
                token,
                payload,
                key=context.key,
                execution_id=context.execution_id,
            ),
        )

    def toggle_breakpoint(self) -> None:
        item = self.breakpoints.currentItem()
        context = self._breakpoint_context("breakpoint_enable", item)
        if item is None or context is None:
            return
        enabled = item.data(0, Qt.ItemDataRole.UserRole + 1) is not True
        payload = {"enabled": enabled, "expected_revision": context.expected_revision}
        self._dispatch(
            context,
            lambda token: self._client.patch_control_workflow_debug_breakpoint(
                context.run_id,
                cast(str, context.breakpoint_id),
                token,
                payload,
                key=context.key,
                execution_id=context.execution_id,
            ),
        )

    def remove_breakpoint(self) -> None:
        context = self._breakpoint_context("breakpoint_remove", self.breakpoints.currentItem())
        if context is None:
            return
        payload = {"expected_revision": context.expected_revision}
        self._dispatch(
            context,
            lambda token: self._client.delete_control_workflow_debug_breakpoint(
                context.run_id,
                cast(str, context.breakpoint_id),
                token,
                payload,
                key=context.key,
                execution_id=context.execution_id,
            ),
        )

    def preview(self) -> None:
        if not self._can_inspect_visit():
            return
        expression = self.preview_expression.text()
        if not expression.strip():
            self.status.setText(tr("Enter a jq expression to preview."))
            return
        self.preview_view.clear()
        context = self._new_request("preview", self._state_revision(), self._visit_key())
        self._preview_key = context.key
        self._dispatch(
            context,
            lambda token: self._client.post_control_workflow_debug(
                context.run_id,
                "preview",
                token,
                {
                    "visit_key": context.visit_key,
                    "expected_revision": context.expected_revision,
                    "expression": expression,
                },
                key=context.key,
                execution_id=context.execution_id,
            ),
        )
        self._update_actions()

    def retry_command(self) -> None:
        target = self._target_key()
        retry = self._retry_commands.get(target) if target is not None else None
        if retry is None or not self._active:
            return
        context = self._new_request(
            "command_retry",
            retry.expected_revision,
            retry.visit_key,
            command=retry.command,
            idempotency_key=retry.idempotency_key,
        )
        self._send_command_request(context)

    def _send_command(self, command: str) -> None:
        if not self._can_send_command() or self._state is None:
            return
        context = self._new_request(
            "command",
            self._state_revision(),
            self._visit_key(),
            command=command,
            idempotency_key=uuid4().hex,
        )
        self._send_command_request(context)

    def _send_command_request(self, context: _DebugRequest) -> None:
        self._dispatch(
            context,
            lambda token: self._client.post_control_workflow_debug(
                context.run_id,
                "commands",
                token,
                {
                    "command": context.command,
                    "visit_key": context.visit_key,
                    "expected_revision": context.expected_revision,
                    "idempotency_key": context.idempotency_key,
                },
                key=context.key,
                execution_id=context.execution_id,
            ),
        )

    def _breakpoint_context(
        self, operation: str, item: QTreeWidgetItem | None
    ) -> _DebugRequest | None:
        if item is None or self._state is None:
            return None
        breakpoint_id = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(breakpoint_id, str):
            return None
        return self._new_request(operation, self._state_revision(), None, breakpoint_id)

    def _new_request(
        self,
        operation: str,
        expected_revision: int | None,
        visit_key: str | None,
        breakpoint_id: str | None = None,
        *,
        command: str | None = None,
        idempotency_key: str | None = None,
    ) -> _DebugRequest:
        return _DebugRequest(
            "workflow-run-debug-" + uuid4().hex,
            operation,
            cast(str, self._run_id),
            self._execution_id,
            self._selection_generation,
            expected_revision,
            visit_key,
            command,
            idempotency_key,
            breakpoint_id,
        )

    def _dispatch(self, context: _DebugRequest, send: Callable[[str], bool]) -> None:
        ready, token = self._ready()
        if not ready or not token or self._client is None:
            self._drop_dispatch_tracking(context)
            self.status.setText(tr("Workflow debug controls are unavailable."))
            self._render()
            return
        if context.operation.startswith("breakpoint_") or context.operation in {
            "command",
            "command_retry",
        }:
            self._mutation_key = context.key
        self._requests[context.key] = context
        try:
            dispatched = send(token)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            self._dispatch_outcome_unknown(context)
        else:
            if not dispatched:
                self._dispatch_did_not_start(context)
        self._update_actions()

    def _drop_dispatch_tracking(self, context: _DebugRequest) -> None:
        self._requests.pop(context.key, None)
        if self._mutation_key == context.key:
            self._mutation_key = None
        if self._preview_key == context.key:
            self._preview_key = None
        if self._latest_state_key == context.key:
            self._latest_state_key = None

    def _dispatch_did_not_start(self, context: _DebugRequest) -> None:
        self._drop_dispatch_tracking(context)
        target = (context.run_id, context.execution_id)
        if context.operation == "command":
            retry = self._retry_commands.get(target)
            if retry is not None and retry.idempotency_key == context.idempotency_key:
                self._retry_commands.pop(target, None)
            self.status.setText(tr("Command request was not started; no command was sent."))
        elif context.operation == "command_retry":
            self.status.setText(
                tr("Retry request was not started; the original command identity is retained.")
            )
        elif context.operation == "state" and self._selection_matches(context):
            self._state = None
            self._inspection = None
            self._emit_markers()
            self.status.setText(tr("Workflow debug state is unavailable."))
        elif context.operation == "preview":
            self.status.setText(tr("jq preview is unavailable."))
        else:
            self.status.setText(tr("Workflow debug controls are unavailable."))
        self._render()

    def _dispatch_outcome_unknown(self, context: _DebugRequest) -> None:
        self._drop_dispatch_tracking(context)
        if context.operation in {"command", "command_retry"}:
            self._remember_command_retry(context)
            if self._selection_matches(context) and self._active:
                self._inspection = None
                self.status.setText(
                    tr("Command result is unknown; retry with the original command identity.")
                )
                self.refresh()
        elif context.operation.startswith("breakpoint_"):
            if self._selection_matches(context) and self._active:
                self._state = None
                self._inspection = None
                self.status.setText(tr("Breakpoint result is unknown; refreshing debug state."))
                self.refresh()
        elif context.operation == "state" and self._selection_matches(context):
            self._state = None
            self._inspection = None
            self.status.setText(tr("Workflow debug state is unavailable."))
            self._emit_markers()
            self._render()
        elif context.operation == "preview" and self._selection_matches(context):
            self.status.setText(tr("jq preview is unavailable."))
        elif self._selection_matches(context):
            self.status.setText(tr("Workflow debug controls are unavailable."))
        self._render()

    def _request_succeeded(self, key: str, status_code: int, payload: object) -> None:
        context = self._requests.pop(key, None)
        if context is None:
            return
        if self._mutation_key == key:
            self._mutation_key = None
        if self._preview_key == key:
            self._preview_key = None
        if context.operation in {"command", "command_retry"}:
            confirmed = self._command_response_confirmed(context, status_code, payload)
            if confirmed:
                self._mark_command_accepted(context)
            else:
                self._remember_command_retry(context)
            if not self._selection_matches(context) or not self._active:
                if self._target_key() == (context.run_id, context.execution_id):
                    self._render()
                    if self._active:
                        self.refresh()
                return
            if confirmed:
                self.status.setText(
                    tr(
                        "Permission was recorded and delivery was accepted; "
                        "Workflow resumption is not confirmed."
                    )
                )
            else:
                self.status.setText(
                    tr("Command result is unknown; retry with the original command identity.")
                )
            self.refresh()
            return
        if not self._selection_matches(context) or not self._active:
            if context.operation.startswith("breakpoint_") and self._active:
                self.refresh()
            return
        if context.operation == "state":
            if key != self._latest_state_key:
                return
            self._latest_state_key = None
            state = _parse_state(payload, context.run_id, context.execution_id)
            if status_code != 200 or state is None:
                self._state = None
                self._inspection = None
                self.status.setText(tr("Workflow debug state is unavailable."))
                self._emit_markers()
                self._render()
                return
            prior_revision = self._state_revision()
            if prior_revision is not None and cast(int, state["revision"]) < prior_revision:
                self.refresh()
                return
            self._state = state
            self._inspection = None
            target = self._target_key()
            retry = self._retry_commands.get(target) if target is not None else None
            if (
                target is not None
                and retry is not None
                and (
                    state.get("state") != "PAUSED"
                    or state.get("current_visit_key") != retry.visit_key
                )
            ):
                self._retry_commands.pop(target, None)
            waiting = self._waiting_commands.get(self._target_key() or ("", None))
            visit_key = self._visit_key()
            if waiting is not None and (state.get("state") != "PAUSED" or visit_key != waiting[0]):
                self._waiting_commands.pop(self._target_key() or ("", None), None)
            self._emit_markers()
            self._render()
            if self._can_inspect_visit():
                self._request_inspection()
            return
        if context.operation in {"breakpoint_add", "breakpoint_enable", "breakpoint_remove"}:
            if not self._revision_matches(context):
                self.refresh()
                return
            self.status.setText(tr("Breakpoint change saved; refreshing debug state."))
            self.refresh()
            return
        if context.operation == "inspect":
            if not self._visit_revision_matches(context):
                self.refresh()
                return
            inspection = _parse_inspection(payload, context)
            expected_target = (
                self._state.get("target_workflow_id") if self._state is not None else None
            )
            if (
                inspection is not None
                and inspection.get("available") is True
                and inspection.get("target_workflow_id") != expected_target
            ):
                inspection = None
            if inspection is None:
                self._inspection = None
                self.status.setText(
                    tr("Paused visit information is unavailable; controls are disabled.")
                )
            elif inspection.get("available") is not True:
                self._inspection = None
                reason = inspection.get("reason")
                self.status.setText(
                    tr("Paused visit information is unavailable: {reason}").format(
                        reason=_safe_code(reason)
                    )
                )
            else:
                self._inspection = inspection
                self.status.setText(tr("Paused visit data loaded."))
            self._emit_markers()
            self._render()
            return
        if context.operation == "preview":
            if not self._visit_revision_matches(context):
                self.refresh()
                return
            if not isinstance(payload, Mapping):
                self.status.setText(tr("jq preview response was invalid."))
            else:
                self.preview_view.setPlainText(_json_text(dict(payload)))
                status = payload.get("status")
                error_code = payload.get("error_code")
                if status == "success":
                    self.status.setText(tr("jq preview completed."))
                else:
                    self.status.setText(
                        tr("jq preview returned {error}").format(error=_safe_code(error_code))
                    )
        self._render()

    def _request_failed(self, key: str, status_code: int, code: str) -> None:
        context = self._requests.pop(key, None)
        if context is None:
            return
        if self._mutation_key == key:
            self._mutation_key = None
        if self._preview_key == key:
            self._preview_key = None
        if context.operation in {"command", "command_retry"}:
            target = (context.run_id, context.execution_id)
            if code == "debug_send_failed":
                self._remember_command_retry(context)
                if self._selection_matches(context) and self._active:
                    self.status.setText(
                        tr(
                            "Permission was recorded, but delivery failed. "
                            "Retry with the same command identity."
                        )
                    )
                    self._render()
                elif self._target_key() == target:
                    self._render()
                    if self._active:
                        self.refresh()
                return
            if code in _COMMAND_REJECTED_CODES:
                retry = self._retry_commands.get(target)
                if retry is not None and retry.idempotency_key == context.idempotency_key:
                    self._retry_commands.pop(target, None)
                if self._selection_matches(context) and self._active:
                    self._inspection = None
                    self.status.setText(
                        tr("Debug state changed; refreshing before another operation.")
                    )
                    self.refresh()
                elif self._target_key() == target:
                    self._render()
                    if self._active:
                        self.refresh()
                return
            self._remember_command_retry(context)
            if self._selection_matches(context) and self._active:
                self._inspection = None
                self.status.setText(
                    tr("Command result is unknown; retry with the original command identity.")
                )
                self.refresh()
            elif self._target_key() == target:
                self._render()
                if self._active:
                    self.refresh()
            return
        if not self._selection_matches(context) or not self._active:
            return
        if context.operation == "state":
            if key != self._latest_state_key:
                return
            self._latest_state_key = None
            self._state = None
            self._inspection = None
            self._emit_markers()
            self.status.setText(
                tr("This run has no debug session.")
                if status_code == 404 or code == "debug_not_found"
                else tr("Workflow debug state is unavailable.")
            )
        elif code in {"debug_revision_conflict", "debug_preview_stale"} or status_code == 409:
            self._inspection = None
            self.status.setText(tr("Debug state changed; refreshing before another operation."))
            self.refresh()
        elif context.operation.startswith("breakpoint_"):
            self._state = None
            self._inspection = None
            self.status.setText(tr("Breakpoint result is unknown; refreshing debug state."))
            self.refresh()
        elif context.operation == "preview":
            self.status.setText(
                tr("jq preview is no longer available for this visit.")
                if code == "debug_preview_stale"
                else tr("jq preview is unavailable.")
            )
        elif context.operation == "inspect":
            self._inspection = None
            self.status.setText(
                tr("Paused visit information is unavailable; controls are disabled.")
            )
        else:
            self.status.setText(tr("Workflow debug controls are unavailable."))
        self._render()

    @staticmethod
    def _command_response_confirmed(
        context: _DebugRequest, status_code: int, payload: object
    ) -> bool:
        return (
            status_code == 200
            and isinstance(payload, Mapping)
            and payload.get("visit_key") == context.visit_key
            and payload.get("command") == context.command
            and payload.get("command_state") == "PERMIT_RECORDED"
            and payload.get("send_status") == "accepted"
            and type(payload.get("recorded_revision")) is int
            and context.expected_revision is not None
            and payload.get("recorded_revision") == context.expected_revision + 1
        )

    def _remember_command_retry(self, context: _DebugRequest) -> None:
        self._retry_commands[(context.run_id, context.execution_id)] = context

    def _mark_command_accepted(self, context: _DebugRequest) -> None:
        target = (context.run_id, context.execution_id)
        self._retry_commands.pop(target, None)
        if context.visit_key is not None and context.expected_revision is not None:
            self._waiting_commands[target] = (context.visit_key, context.expected_revision)

    def _request_inspection(self) -> None:
        if not self._can_inspect_visit():
            return
        context = self._new_request("inspect", self._state_revision(), self._visit_key())
        self.status.setText(tr("Loading paused visit data…"))
        self._dispatch(
            context,
            lambda token: self._client.post_control_workflow_debug(
                context.run_id,
                "inspect",
                token,
                {
                    "visit_key": context.visit_key,
                    "expected_revision": context.expected_revision,
                },
                key=context.key,
                execution_id=context.execution_id,
            ),
        )

    def _selection_matches(self, context: _DebugRequest) -> bool:
        return (
            self._run_id == context.run_id
            and self._execution_id == context.execution_id
            and self._selection_generation == context.selection_generation
        )

    def _revision_matches(self, context: _DebugRequest) -> bool:
        return self._state is not None and self._state_revision() == context.expected_revision

    def _visit_revision_matches(self, context: _DebugRequest) -> bool:
        return (
            self._revision_matches(context)
            and self._visit_key() == context.visit_key
            and self._state is not None
            and self._state.get("state") == "PAUSED"
        )

    def _can_inspect_visit(self) -> bool:
        return (
            self._active
            and self._run_id is not None
            and self._state is not None
            and self._state.get("state") == "PAUSED"
            and bool(self._visit_key())
            and self._state_revision() is not None
        )

    def _can_send_command(self) -> bool:
        target = self._target_key()
        waiting = self._waiting_commands.get(target) if target is not None else None
        return (
            self._can_inspect_visit()
            and self._inspection is not None
            and self._inspection.get("available") is True
            and self._mutation_key is None
            and (target is None or target not in self._retry_commands)
            and (target is None or not self._command_request_pending(target))
            and (waiting is None or waiting[0] != self._visit_key())
        )

    def _command_request_pending(self, target: tuple[str, str | None]) -> bool:
        return any(
            context.operation in {"command", "command_retry"}
            and (context.run_id, context.execution_id) == target
            for context in self._requests.values()
        )

    def _state_revision(self) -> int | None:
        if self._state is None:
            return None
        value = self._state.get("revision")
        return value if type(value) is int and value >= 0 else None

    def _visit_key(self) -> str | None:
        if self._state is None:
            return None
        value = self._state.get("current_visit_key")
        return value if isinstance(value, str) else None

    def _target_key(self) -> tuple[str, str | None] | None:
        if self._run_id is None:
            return None
        return self._run_id, self._execution_id

    def _emit_markers(self) -> None:
        run_id = self._run_id
        execution_id = self._execution_id
        pointers = tuple(
            item.get("node_pointer")
            for item in (self._state or {}).get("breakpoints", [])
            if isinstance(item, Mapping) and isinstance(item.get("node_pointer"), str)
        )
        paused_pointer: str | None = None
        if self._inspection is not None and self._inspection.get("available") is True:
            data = self._inspection.get("data")
            identity = data.get("node_identity") if isinstance(data, Mapping) else None
            pointer = identity.get("node_pointer") if isinstance(identity, Mapping) else None
            if isinstance(pointer, str):
                paused_pointer = pointer
        self.debug_markers_changed.emit(run_id, execution_id, pointers, paused_pointer)

    def _render(self) -> None:
        if self._run_id is None:
            self.identity.setText(tr("Select a Workflow run."))
        else:
            child = (
                tr("Child execution: {execution_id}").format(execution_id=self._execution_id)
                if self._execution_id is not None
                else tr("Root execution")
            )
            self.identity.setText(
                tr("Run: {run_id} · {target}").format(run_id=self._run_id, target=child)
            )
        if self._state is None:
            self.state_label.setText("—")
            self.revision_label.setText("—")
            self.visit_label.setText("—")
            self.breakpoints.clear()
            self.input_view.clear()
            self.variables_view.clear()
            self.control_view.clear()
            self.preview_view.clear()
            self.paused_node_label.setText(tr("Paused node: none"))
        else:
            self.state_label.setText(tr(cast(str, self._state.get("state", "unknown"))))
            revision = self._state_revision()
            self.revision_label.setText("—" if revision is None else str(revision))
            visit_key = self._visit_key()
            self.visit_label.setText(visit_key or tr("None"))
            selected = self.breakpoints.currentItem()
            selected_id = selected.data(0, Qt.ItemDataRole.UserRole) if selected else None
            self.breakpoints.clear()
            values = self._state.get("breakpoints", [])
            if isinstance(values, list):
                for breakpoint in values:
                    if not isinstance(breakpoint, Mapping):
                        continue
                    breakpoint_id = breakpoint.get("breakpoint_id")
                    pointer = breakpoint.get("node_pointer")
                    scope = breakpoint.get("scope")
                    enabled = breakpoint.get("enabled")
                    if not isinstance(breakpoint_id, str) or not isinstance(pointer, str):
                        continue
                    item = QTreeWidgetItem(
                        [
                            pointer,
                            scope if isinstance(scope, str) else tr("Any scope"),
                            tr("Yes") if enabled is True else tr("No"),
                        ]
                    )
                    item.setData(0, Qt.ItemDataRole.UserRole, breakpoint_id)
                    item.setData(0, Qt.ItemDataRole.UserRole + 1, enabled is True)
                    self.breakpoints.addTopLevelItem(item)
                    if breakpoint_id == selected_id:
                        self.breakpoints.setCurrentItem(item)
            if self._inspection is not None and self._inspection.get("available") is True:
                data = self._inspection.get("data")
                if isinstance(data, Mapping):
                    self.input_view.setPlainText(_json_text(data.get("effective_input")))
                    self.variables_view.setPlainText(_json_text(data.get("variables")))
                    self.control_view.setPlainText(_json_text(data.get("control")))
                    identity = data.get("node_identity")
                    if isinstance(identity, Mapping):
                        pointer = identity.get("node_pointer")
                        scope = identity.get("scope")
                        if isinstance(pointer, str) and isinstance(scope, str):
                            self.paused_node_label.setText(
                                tr("Paused node: {node_pointer} · scope {scope}").format(
                                    node_pointer=pointer,
                                    scope=scope,
                                )
                            )
            else:
                self.input_view.clear()
                self.variables_view.clear()
                self.control_view.clear()
                self.preview_view.clear()
                self.paused_node_label.setText(
                    tr("Paused node is unavailable until visit inspection succeeds.")
                    if self._state.get("state") == "PAUSED"
                    else tr("Paused node: none")
                )
        if self._selected_node_pointer:
            self.node_pointer.setText(
                tr("Selected node: {node_pointer}").format(node_pointer=self._selected_node_pointer)
            )
        else:
            self.node_pointer.setText(tr("Selected node: none"))
        target = self._target_key()
        has_retry = target is not None and target in self._retry_commands
        if has_retry:
            self.retry_button.setToolTip(
                tr("Retry uses the original visit, revision, and idempotency key.")
            )
        self.retry_button.setVisible(has_retry)
        self._update_actions()

    def _update_actions(self, *_args: object) -> None:
        ready, token = self._ready()
        selected = self.breakpoints.currentItem()
        selected_breakpoint = selected is not None
        state_open = self._state is not None and self._state.get("state") != "CLOSED"
        busy = self._mutation_key is not None
        target = self._target_key()
        retry = target is not None and target in self._retry_commands
        self.refresh_button.setEnabled(bool(ready and token and self._run_id))
        self.add_breakpoint_button.setEnabled(
            bool(
                ready
                and token
                and state_open
                and not busy
                and self._selected_node_pointer
                and not self._selected_node_pointer.startswith("@scope:")
            )
        )
        self.scope_edit.setEnabled(bool(state_open and not busy))
        self.toggle_breakpoint_button.setEnabled(
            bool(ready and token and state_open and not busy and selected_breakpoint)
        )
        self.remove_breakpoint_button.setEnabled(
            bool(ready and token and state_open and not busy and selected_breakpoint)
        )
        can_command = self._can_send_command()
        self.step_button.setEnabled(bool(ready and token and can_command))
        self.continue_button.setEnabled(bool(ready and token and can_command))
        self.retry_button.setVisible(bool(retry))
        self.retry_button.setEnabled(bool(ready and token and retry and not busy))
        self.preview_button.setEnabled(
            bool(ready and token and self._can_inspect_visit() and self._inspection is not None)
        )
        self.preview_expression.setEnabled(
            self.preview_button.isEnabled() and self._preview_key is None
        )
        self.preview_button.setEnabled(
            self.preview_button.isEnabled() and self._preview_key is None
        )


def _parse_state(payload: object, run_id: str, execution_id: str | None) -> Json | None:
    if not isinstance(payload, Mapping):
        return None
    if payload.get("run_id") != run_id or payload.get("execution_id") != execution_id:
        return None
    revision = payload.get("revision")
    state = payload.get("state")
    target_workflow_id = payload.get("target_workflow_id")
    visit_key = payload.get("current_visit_key")
    breakpoints = payload.get("breakpoints")
    if (
        type(revision) is not int
        or revision < 0
        or not isinstance(state, str)
        or state not in _DEBUG_STATES
        or not isinstance(target_workflow_id, str)
        or (visit_key is not None and not isinstance(visit_key, str))
        or not isinstance(breakpoints, list)
    ):
        return None
    return cast(Json, dict(payload))


def _parse_inspection(payload: object, context: _DebugRequest) -> Json | None:
    if not isinstance(payload, Mapping) or type(payload.get("available")) is not bool:
        return None
    if payload.get("available") is False:
        reason = payload.get("reason")
        return {"available": False, "reason": _safe_code(reason)}
    if (
        payload.get("run_id") != context.run_id
        or payload.get("execution_id") != context.execution_id
        or payload.get("visit_key") != context.visit_key
        or payload.get("session_revision") != context.expected_revision
    ):
        return None
    data = payload.get("data")
    identity = data.get("node_identity") if isinstance(data, Mapping) else None
    if (
        not isinstance(data, Mapping)
        or not isinstance(identity, Mapping)
        or not isinstance(identity.get("node_pointer"), str)
        or not isinstance(identity.get("scope"), str)
        or not isinstance(payload.get("target_workflow_id"), str)
        or identity.get("execution_id") != payload.get("target_workflow_id")
    ):
        return None
    return cast(Json, dict(payload))


def _json_text(value: object) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return tr("Value is unavailable.")


def _safe_code(value: object) -> str:
    if isinstance(value, str) and value and len(value) <= 64:
        return value
    return "unavailable"
