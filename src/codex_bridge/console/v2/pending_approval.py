from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGridLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..activity_pane import ActivityPane
from ..common.approval_controller import ApprovalController
from ..i18n import tr


class PendingApprovalWidget(QFrame):
    """Sticky selected-thread request summary and the existing approval decisions."""

    decision_requested = Signal(object, str)

    def __init__(self, controller: ApprovalController, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self.setObjectName("v2PendingApproval")
        self.setFrameShape(QFrame.Shape.StyledPanel)

        self.title_label = QLabel(self)
        self.title_label.setObjectName("v2PendingApprovalTitle")
        self.title_label.setWordWrap(True)
        self.details = QPlainTextEdit(self)
        self.details.setObjectName("v2PendingApprovalDetails")
        self.details.setAccessibleName(tr("Approval request details"))
        self.details.setReadOnly(True)
        self.details.setTabChangesFocus(True)
        self.details.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.details.setMinimumHeight(48)
        self.details.setMaximumHeight(96)

        self.guidance_label = QLabel(self)
        self.guidance_label.setObjectName("v2PendingApprovalGuidance")
        self.guidance_label.setWordWrap(True)
        self.feedback_label = QLabel(self)
        self.feedback_label.setObjectName("v2PendingApprovalFeedback")
        self.feedback_label.setWordWrap(True)
        self.approval_buttons: dict[str, QPushButton] = {}
        buttons = QGridLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        for label, decision, name in (
            (tr("Allow once"), "accept", "allowOnce"),
            (tr("Allow for session"), "acceptForSession", "allowForSession"),
            (tr("Decline"), "decline", "decline"),
            (tr("Cancel"), "cancel", "cancel"),
        ):
            button = QPushButton(label, self)
            button.setObjectName(name)
            button.setAccessibleName(label)
            button.setAutoDefault(False)
            button.clicked.connect(
                lambda _checked=False, selected=decision: self._request_decision(selected)
            )
            self.approval_buttons[decision] = button
            index = len(self.approval_buttons) - 1
            buttons.addWidget(button, index // 2, index % 2)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)
        layout.addWidget(self.title_label)
        layout.addWidget(self.details)
        layout.addWidget(self.guidance_label)
        layout.addWidget(self.feedback_label)
        layout.addLayout(buttons)
        self.hide()

    def set_snapshot(self, snapshot: Mapping[str, object] | None, thread_label: str) -> None:
        state = self._controller.state
        pending_value = snapshot.get("pending_request") if snapshot is not None else None
        if not isinstance(pending_value, Mapping) or not (
            state.waiting_for_approval or state.waiting_for_input
        ):
            self.hide()
            return

        title = state.pending_label or tr("Pending request")
        if thread_label:
            title = f"{title} · {thread_label}"
        self.title_label.setText(title)
        self.details.setPlainText(ActivityPane._approval_details(pending_value, snapshot or {}))

        if state.waiting_for_input:
            guidance = tr("Respond to this request from the MCP client.")
        elif not state.has_approval:
            guidance = tr(
                "This approval method is not supported in Console. Resolve it from the MCP client."
            )
        elif not state.control_available:
            guidance = tr(
                "Resolve from MCP client; Console control is unavailable for this Bridge."
            )
        else:
            guidance = ""
        self.guidance_label.setText(guidance)
        self.guidance_label.setVisible(bool(guidance))
        self.feedback_label.setText(state.feedback)
        self.feedback_label.setVisible(bool(state.feedback) and state.has_approval)
        for button in self.approval_buttons.values():
            button.setVisible(state.has_approval)
            button.setEnabled(state.can_resolve)
        self.show()

    def _request_decision(self, decision: str) -> None:
        state = self._controller.state
        if state.request_id is not None and state.can_resolve:
            self.decision_requested.emit(state.request_id, decision)


class ExecutionDetailsDialog(QDialog):
    """Non-modal container that hides without resetting the selected activity view."""

    def __init__(self, activity_pane: ActivityPane, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("v2ExecutionDetailsDialog")
        self.setWindowTitle(tr("Execution details"))
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)

        close_button = QPushButton(tr("Close"), self)
        close_button.setObjectName("closeExecutionDetails")
        close_button.clicked.connect(self.hide)
        layout = QVBoxLayout(self)
        layout.addWidget(activity_pane, 1)
        layout.addWidget(close_button, 0, Qt.AlignmentFlag.AlignRight)
        self.resize(720, 640)
