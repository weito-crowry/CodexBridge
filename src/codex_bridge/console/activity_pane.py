from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont, QPalette
from PySide6.QtWidgets import (
    QGridLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .command_output import CommandOutputWidget
from .common.activity_state import ActivityAcceptance, ActivityRow, ActivityState
from .common.activity_state import activity_row as activity_row
from .common.approval_controller import ApprovalContext, ApprovalController
from .i18n import tr
from .process_monitor import ProcessMonitorWidget

_EFFECTIVE_SANDBOX_MODES = {
    "danger-full-access",
    "external-sandbox",
    "read-only",
    "workspace-write",
}
_EFFECTIVE_APPROVAL_POLICIES = {"never", "on-request", "untrusted"}
_EFFECTIVE_APPROVALS_REVIEWERS = {"auto_review", "guardian_subagent", "user"}


def _safe_text(value: object, limit: int = 16_384) -> str:
    return value[:limit] if isinstance(value, str) else ""


class ActivityPane(QWidget):
    approval_decision_requested = Signal(object, str)
    pending_state_changed = Signal(bool, str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        process_monitor: ProcessMonitorWidget | None = None,
        activity_state: ActivityState | None = None,
        approval_controller: ApprovalController | None = None,
        approval_context_provider: Callable[[], ApprovalContext] | None = None,
        show_approval_controls: bool = True,
        show_pending_details: bool = False,
    ) -> None:
        super().__init__(parent)
        self._show_approval_controls = show_approval_controls
        self._show_pending_details = show_pending_details
        self.state_label = QLabel(tr("not_loaded"))
        self.state_label.setWordWrap(True)
        self.last_turn_label = QLabel("")
        self.last_turn_label.setTextFormat(Qt.TextFormat.PlainText)
        self.last_turn_label.setWordWrap(True)
        state_header = QLabel(tr("Current state"))
        self.sandbox_mode_label = QLabel(tr("Sandbox: Unknown"))
        self.sandbox_mode_label.setObjectName("effectiveSandboxMode")
        self.approval_policy_label = QLabel(tr("Approval policy: Unknown"))
        self.approval_policy_label.setObjectName("effectiveApprovalPolicy")
        self.approvals_reviewer_label = QLabel(tr("Approvals reviewer: Unknown"))
        self.approvals_reviewer_label.setObjectName("effectiveApprovalsReviewer")
        self._effective_access_section = QWidget()
        self._effective_access_section.setObjectName("effectiveThreadAccess")
        effective_access_layout = QVBoxLayout(self._effective_access_section)
        effective_access_layout.setContentsMargins(0, 0, 0, 0)
        effective_access_layout.setSpacing(1)
        for access_label in (
            self.sandbox_mode_label,
            self.approval_policy_label,
            self.approvals_reviewer_label,
        ):
            access_label.setTextFormat(Qt.TextFormat.PlainText)
            access_label.setWordWrap(True)
            effective_access_layout.addWidget(access_label)
        self._sandbox_mode_default_font = QFont(self.sandbox_mode_label.font())
        self.pending_label = QLabel("")
        self.pending_label.setTextFormat(Qt.TextFormat.PlainText)
        self.pending_label.setWordWrap(True)
        self._pending_header = QLabel(tr("Pending request"))
        self.approval_details_label = QLabel("")
        self.approval_details_label.setObjectName("approvalDetails")
        self.approval_details_label.setTextFormat(Qt.TextFormat.PlainText)
        self.approval_details_label.setWordWrap(True)
        self.approval_control_message = QLabel("")
        self.approval_control_message.setObjectName("approvalControlMessage")
        self.approval_control_message.setWordWrap(True)
        self._approval_feedback = QLabel("")
        self._approval_feedback.setObjectName("approvalFeedback")
        self._approval_feedback.setWordWrap(True)
        self.approval_buttons: dict[str, QPushButton] = {}
        button_layout = QGridLayout()
        for label, decision, name in (
            (tr("Allow once"), "accept", "allowOnce"),
            (tr("Allow for session"), "acceptForSession", "allowForSession"),
            (tr("Decline"), "decline", "decline"),
            (tr("Cancel"), "cancel", "cancel"),
        ):
            button = QPushButton(label)
            button.setObjectName(name)
            button.clicked.connect(
                lambda _checked=False, decision=decision: self._request_approval_decision(decision)
            )
            self.approval_buttons[decision] = button
            index = len(self.approval_buttons)
            button_layout.addWidget(button, index // 2, index % 2)
        self.approval_buttons_widget = QWidget()
        self.approval_buttons_widget.setLayout(button_layout)
        self.allow_once_button = self.approval_buttons["accept"]
        self.allow_for_session_button = self.approval_buttons["acceptForSession"]
        self.decline_button = self.approval_buttons["decline"]
        self.cancel_button = self.approval_buttons["cancel"]
        self._approval_controller = approval_controller or ApprovalController()
        self._approval_context_provider = approval_context_provider
        self._pending_request_label = ""
        self._state_section = QWidget()
        state_layout = QVBoxLayout(self._state_section)
        state_layout.setContentsMargins(0, 0, 0, 0)
        state_layout.addWidget(state_header)
        state_layout.addWidget(self.state_label)
        state_layout.addWidget(self.last_turn_label)
        state_layout.addWidget(self._effective_access_section)
        state_layout.addWidget(self._pending_header)
        state_layout.addWidget(self.pending_label)
        state_layout.addWidget(self.approval_details_label)
        state_layout.addWidget(self.approval_buttons_widget)
        state_layout.addWidget(self.approval_control_message)
        state_layout.addWidget(self._approval_feedback)
        self.approval_details_label.hide()
        self.approval_buttons_widget.hide()
        self.approval_control_message.hide()
        self._approval_feedback.hide()
        self._state_section.hide()
        self.activity_list = QListWidget()
        self.activity_list.setObjectName("activityList")
        self._activity_header = QLabel(tr("Recent activities"))
        self._activity_header.setObjectName("recentActivitiesHeader")
        self.command_output_header = QLabel(tr("Read-only command output"))
        self.command_output_header.setObjectName("commandOutputHeader")
        self.command_output = CommandOutputWidget()
        self.process_monitor = process_monitor or ProcessMonitorWidget()
        self._activity_state = activity_state or ActivityState()
        self._activity_state.set_callbacks(
            on_command_activity=self.command_output.append_activity,
            on_process_activity=self.process_monitor.append_activity,
            on_process_id=self.process_monitor.set_app_server_os_pid,
            on_reset_views=self._reset_activity_views,
            on_change=self._activity_state_changed,
        )
        self._render_activity_rows()
        layout = QVBoxLayout(self)
        layout.addWidget(self._state_section)
        layout.addWidget(self._activity_header)
        layout.addWidget(self.activity_list, 1)
        layout.addWidget(self.process_monitor)
        layout.addWidget(self.command_output_header)
        layout.addWidget(self.command_output, 1)

    def set_snapshot(self, snapshot: Mapping[str, object], *, reset: bool = False) -> None:
        context = self._approval_context(snapshot)
        snapshot_thread_id = snapshot.get("thread_id")
        if (
            context.selected_thread_id is not None
            and isinstance(snapshot_thread_id, str)
            and snapshot_thread_id
            and snapshot_thread_id != context.selected_thread_id
        ):
            return
        if reset:
            self._approval_controller.clear_pending()
        if not self._activity_state.apply_snapshot(snapshot, reset=reset):
            return
        if not self._approval_controller.apply_snapshot(
            snapshot,
            selected_thread_id=context.selected_thread_id,
            selection_generation=context.selection_generation,
            bridge_generation=context.bridge_generation,
            control_available=context.control_available,
            closing=context.closing,
        ):
            return
        state = _safe_text(snapshot.get("state"), 128) or "not_loaded"
        self.state_label.setText(tr(state))
        last = snapshot.get("last_turn")
        if isinstance(last, Mapping):
            attention = tr(" · attention required") if last.get("needs_attention") else ""
            self.last_turn_label.setText(
                tr(
                    "Last turn: {p0}{p1} · {p2} · {p3}",
                    p0=tr(_safe_text(last.get("status"), 32)),
                    p1=attention,
                    p2=_safe_text(last.get("reason"), 64),
                    p3=_safe_text(last.get("evidence"), 16),
                )
            )
        else:
            self.last_turn_label.clear()
        self._set_effective_access(snapshot, state)
        pending = snapshot.get("pending_request")
        pending_label = self._approval_controller.state.pending_label
        if isinstance(pending, Mapping):
            self._pending_header.show()
            self.pending_label.show()
            label = pending_label
            summary = _safe_text(pending.get("summary"), 2_000) or _safe_text(
                pending.get("reason"), 2_000
            )
            self.pending_label.setText(f"{label}\n{summary}".strip())
            if self._approval_controller.state.has_approval or self._show_pending_details:
                self.approval_details_label.setText(self._approval_details(pending, snapshot))
                self.approval_details_label.show()
            else:
                self.approval_details_label.clear()
                self.approval_details_label.hide()
        else:
            self._pending_header.hide()
            self.pending_label.hide()
            self.pending_label.setText("")
            self.approval_details_label.clear()
            self.approval_details_label.hide()
        self._state_section.show()
        self._sync_approval_controls()
        self._set_pending_request_state(pending_label)

    def _approval_context(self, snapshot: Mapping[str, object]) -> ApprovalContext:
        if self._approval_context_provider is not None:
            return self._approval_context_provider()
        thread_id = snapshot.get("thread_id")
        if not isinstance(thread_id, str) or not thread_id:
            pending = snapshot.get("pending_request")
            pending_thread_id = pending.get("thread_id") if isinstance(pending, Mapping) else None
            thread_id = (
                pending_thread_id
                if isinstance(pending_thread_id, str) and pending_thread_id
                else self._activity_state.thread_id
            )
        current = self._approval_controller.state
        return ApprovalContext(
            selected_thread_id=thread_id,
            selection_generation=current.selection_generation,
            bridge_generation=current.bridge_generation,
            control_available=current.control_available,
            managed_control_available=current.control_available,
            control_token_available=current.control_available,
        )

    def _set_pending_request_state(self, label: str) -> None:
        if label == self._pending_request_label:
            return
        self._pending_request_label = label
        self.pending_state_changed.emit(bool(label), label)

    @property
    def approval_request_id(self) -> int | str | None:
        return self._approval_controller.state.request_id

    def set_control_available(self, available: bool) -> None:
        self._approval_controller.set_control_available(available)
        self._sync_approval_controls()

    def set_approval_busy(self, busy: bool) -> None:
        self._approval_controller.set_busy(busy)
        self._sync_approval_controls()

    def set_approval_feedback(self, message: str) -> None:
        self._approval_controller.set_feedback(message)
        self._sync_approval_controls()

    def mark_approval_resolved(self, message: str | None = None) -> None:
        self._approval_controller.mark_resolved(message)
        self._sync_approval_controls()

    def _sync_approval_controls(self) -> None:
        state = self._approval_controller.state
        self.approval_buttons_widget.setVisible(self._show_approval_controls and state.has_approval)
        for button in self.approval_buttons.values():
            button.setEnabled(self._show_approval_controls and state.can_resolve)
        self.approval_control_message.setText(
            tr("Resolve from MCP client; Console control is unavailable for this Bridge.")
        )
        self.approval_control_message.setVisible(
            self._show_approval_controls and state.has_approval and not state.control_available
        )
        self._approval_feedback.setText(state.feedback)
        self._approval_feedback.setVisible(
            self._show_approval_controls and bool(state.feedback) and state.has_approval
        )

    def _request_approval_decision(self, decision: str) -> None:
        state = self._approval_controller.state
        if state.request_id is not None and state.can_resolve:
            self.approval_decision_requested.emit(state.request_id, decision)

    def refresh_approval_state(self) -> None:
        self._sync_approval_controls()

    @staticmethod
    def _approval_details(pending: Mapping[str, object], snapshot: Mapping[str, object]) -> str:
        method = pending.get("method")
        titles = {
            "item/commandExecution/requestApproval": tr("Command approval"),
            "item/fileChange/requestApproval": tr("File change approval"),
            "item/permissions/requestApproval": tr("Permission approval"),
        }
        method_name = method if isinstance(method, str) else ""
        parts = [titles.get(method_name, tr("Approval request"))]
        if method_name and method_name not in titles:
            parts.append(tr("Method: {p0}", p0=method_name[:512]))
        for key, label in (("thread_id", tr("Thread")), ("turn_id", tr("Turn"))):
            value = _safe_text(pending.get(key), 512)
            if value:
                parts.append(f"{label}: {value}")
        summary = _safe_text(pending.get("summary"), 2_000)
        if summary:
            parts.append(tr("Summary / command: {p0}", p0=summary))

        seen_values = {summary} if summary else set()
        for key, label in (
            ("reason", tr("Reason")),
            ("command", tr("Command")),
            ("cwd", tr("Working directory")),
            ("path", tr("Target path")),
            ("grantRoot", tr("Access path")),
        ):
            detail_value = pending.get(key)
            if isinstance(detail_value, str) and detail_value and detail_value not in seen_values:
                parts.append(f"{label}: {_safe_text(detail_value, 2_000)}")
                seen_values.add(detail_value)
            elif key == "command" and isinstance(detail_value, (list, tuple)):
                rendered = json.dumps(detail_value, ensure_ascii=False)[:2_000]
                if rendered not in seen_values:
                    parts.append(f"{label}: {rendered}")
                    seen_values.add(rendered)
        paths = pending.get("paths")
        if isinstance(paths, list):
            safe_paths = [path[:2_000] for path in paths[:100] if isinstance(path, str)]
            if safe_paths:
                parts.append(tr("Target paths: {p0}", p0=", ".join(safe_paths)))
        questions = pending.get("questions")
        if isinstance(questions, list):
            for question in questions[:50]:
                if not isinstance(question, Mapping):
                    continue
                header = _safe_text(question.get("header"), 512)
                prompt = _safe_text(question.get("question"), 2_000)
                if header or prompt:
                    parts.append(
                        tr("Question: {p0}{p1}", p0=f"{header}\n" if header else "", p1=prompt)
                    )

        if method == "item/fileChange/requestApproval":
            diff = _safe_text(snapshot.get("current_diff"), 16_000)
            if diff:
                parts.append(tr("Current diff:\n{p0}", p0=diff))
        elif method == "item/permissions/requestApproval":
            permission = pending.get("permission")
            if isinstance(permission, Mapping):
                reason = _safe_text(permission.get("reason"), 2_000)
                cwd = _safe_text(permission.get("cwd"), 2_000)
                if reason:
                    parts.append(tr("Reason: {p0}", p0=reason))
                if cwd:
                    parts.append(tr("Working directory: {p0}", p0=cwd))
                requested = permission.get("requested_permissions")
                if isinstance(requested, Mapping):
                    for key, label in (
                        ("fileSystem", tr("Requested filesystem permissions")),
                        ("network", tr("Requested network permissions")),
                    ):
                        if key in requested:
                            rendered = json.dumps(
                                requested[key], ensure_ascii=False, sort_keys=True
                            )[:2_000]
                            parts.append(f"{label}: {rendered}")
                scopes = permission.get("allowed_scopes")
                if isinstance(scopes, list):
                    safe_scopes = [scope for scope in scopes if scope in {"turn", "session"}]
                    if safe_scopes:
                        parts.append(tr("Allowed scopes: {p0}", p0=", ".join(safe_scopes)))
        return "\n".join(parts)[:8_000]

    def merge_activities(self, recent: object) -> None:
        self._activity_state.merge_activities(recent)

    def append_activity(self, activity: Mapping[str, object]) -> None:
        self._activity_state.accept_activity(activity)

    def _activity_state_changed(self, change: ActivityAcceptance | None) -> None:
        if change is None:
            self.activity_list.clear()
        elif change.row is not None:
            self._append_activity_row(change.row)

    def _render_activity_rows(self) -> None:
        self.activity_list.clear()
        for row in self._activity_state.rows:
            self._append_activity_row(row)

    def _append_activity_row(self, row: ActivityRow) -> None:
        item = QListWidgetItem(row.text)
        item.setData(Qt.ItemDataRole.UserRole, row.activity_id)
        self.activity_list.addItem(item)
        while self.activity_list.count() > 200:
            self.activity_list.takeItem(0)

    def _reset_activity_views(self) -> None:
        self.process_monitor.reset()
        self.command_output.clear()

    def set_empty_state(self, text: str, *, release_inflight: bool = False) -> None:
        self.state_label.setText(text)
        self.last_turn_label.clear()
        self._set_pending_request_state("")
        self._set_effective_access_unavailable(tr("Unknown"))
        self.pending_label.clear()
        self.approval_details_label.clear()
        self.approval_details_label.hide()
        self._activity_state.reset()
        self._reset_activity_views()
        self._approval_controller.clear_pending(release_inflight=release_inflight)
        self._sync_approval_controls()
        self._pending_header.hide()
        self.pending_label.hide()
        self._state_section.hide()

    def set_loading_state(self, text: str) -> None:
        self.set_empty_state(text)
        self._state_section.show()

    def set_error(self, text: str, *, show_effective_access: bool = True) -> None:
        self.process_monitor.set_app_server_os_pid(None)
        self.state_label.setText(text)
        if show_effective_access:
            self._set_effective_access_unavailable(tr("Unavailable"))
            self._effective_access_section.show()
        else:
            self._effective_access_section.hide()
        self.pending_label.clear()
        self._pending_header.hide()
        self.pending_label.hide()
        self._state_section.show()

    def _set_effective_access(self, snapshot: Mapping[str, object], state: str) -> None:
        metadata: object = snapshot.get("thread_metadata")
        if state == "not_loaded":
            metadata = None
        sandbox_mode = self._effective_metadata_value(
            metadata, "sandbox_mode", _EFFECTIVE_SANDBOX_MODES
        )
        approval_policy = self._effective_metadata_value(
            metadata, "approval_policy", _EFFECTIVE_APPROVAL_POLICIES
        )
        approvals_reviewer = self._effective_metadata_value(
            metadata, "approvals_reviewer", _EFFECTIVE_APPROVALS_REVIEWERS
        )

        if sandbox_mode == "danger-full-access":
            self.sandbox_mode_label.setText(
                tr("Sandbox: WARNING — Full Access (danger-full-access)")
            )
            palette = QPalette(self.sandbox_mode_label.palette())
            palette.setColor(
                QPalette.ColorRole.WindowText,
                palette.color(QPalette.ColorRole.BrightText),
            )
            self.sandbox_mode_label.setPalette(palette)
            font = QFont(self._sandbox_mode_default_font)
            font.setBold(True)
            self.sandbox_mode_label.setFont(font)
        else:
            self.sandbox_mode_label.setText(tr("Sandbox: {p0}", p0=sandbox_mode))
            self.sandbox_mode_label.setPalette(QPalette())
            self.sandbox_mode_label.setFont(self._sandbox_mode_default_font)
        self.approval_policy_label.setText(tr("Approval policy: {p0}", p0=approval_policy))
        self.approvals_reviewer_label.setText(tr("Approvals reviewer: {p0}", p0=approvals_reviewer))

    @staticmethod
    def _effective_metadata_value(
        metadata: object, key: str, allowed_values: Collection[str]
    ) -> str:
        if not isinstance(metadata, Mapping):
            return tr("Unknown")
        value = metadata.get(key)
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 128
            or value not in allowed_values
        ):
            return tr("Unknown")
        return value

    def _set_effective_access_unavailable(self, value: str) -> None:
        self._effective_access_section.show()
        self.sandbox_mode_label.setText(tr("Sandbox: {p0}", p0=value))
        self.sandbox_mode_label.setPalette(QPalette())
        self.sandbox_mode_label.setFont(self._sandbox_mode_default_font)
        self.approval_policy_label.setText(tr("Approval policy: {p0}", p0=value))
        self.approvals_reviewer_label.setText(tr("Approvals reviewer: {p0}", p0=value))
