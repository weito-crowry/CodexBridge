from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPainter, QPaintEvent, QPalette, QResizeEvent
from PySide6.QtWidgets import (
    QBoxLayout,
    QButtonGroup,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..activity_pane import ActivityPane
from ..common.activity_state import ActivityState
from ..common.approval_controller import ApprovalContext, ApprovalController
from ..composer_widget import ComposerWidget
from ..config import ConsoleConfig
from ..i18n import tr
from ..thread_list_pane import ThreadListPane
from ..usage_shortcut_label import UsageShortcutLabel
from ..widgets import HistoryPane
from .pending_approval import ExecutionDetailsDialog, PendingApprovalWidget

DEFAULT_NAVIGATION_WIDTH = 330
MIN_NAVIGATION_WIDTH = 180
MIN_WORKSPACE_WIDTH = 220
MAX_NAVIGATION_WIDTH = 560


class _OneLineElidedLabel(QLabel):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWordWrap(False)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setToolTip(text)
        self.setAccessibleDescription(text)

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        text = self.text()
        if not text:
            return
        rect = self.contentsRect()
        flags = int(self.alignment()) | int(Qt.TextFlag.TextSingleLine)
        displayed_text = self.fontMetrics().elidedText(
            text,
            Qt.TextElideMode.ElideRight,
            max(0, rect.width()),
            Qt.TextFlag.TextSingleLine,
        )
        painter = QPainter(self)
        painter.setFont(self.font())
        self.style().drawItemText(
            painter,
            rect,
            flags,
            self.palette(),
            self.isEnabled(),
            displayed_text,
            QPalette.ColorRole.WindowText,
        )


class _V2UsageShortcutLabel(UsageShortcutLabel):
    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        text = self.text()
        if self.width() < 240:
            prefix = tr("Codex Usage")
            if text.startswith(prefix):
                text = text[len(prefix) :].strip()
        rect = self.contentsRect()
        displayed_text = self.fontMetrics().elidedText(
            text,
            Qt.TextElideMode.ElideRight,
            max(0, rect.width()),
            Qt.TextFlag.TextSingleLine,
        )
        painter = QPainter(self)
        painter.setFont(self.font())
        self.style().drawItemText(
            painter,
            rect,
            int(self.alignment()) | int(Qt.TextFlag.TextSingleLine),
            self.palette(),
            self.isEnabled(),
            displayed_text,
            QPalette.ColorRole.WindowText,
        )


class V2Header(QWidget):
    mode_selected = Signal(int)
    navigation_toggled = Signal(bool)
    refresh_requested = Signal()
    new_action_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("v2Header")
        self.layout_grid = QGridLayout(self)
        self.layout_grid.setContentsMargins(0, 0, 0, 0)
        self.layout_grid.setHorizontalSpacing(10)
        self.layout_grid.setVerticalSpacing(6)
        self._page_index = 0
        self._workflow_subpage = "definitions"

        self.brand_group = QWidget(self)
        brand_layout = QHBoxLayout(self.brand_group)
        self.brand_layout = brand_layout
        brand_layout.setContentsMargins(0, 0, 0, 0)
        brand_layout.setSpacing(10)
        self.navigation_toggle_button = QToolButton(self.brand_group)
        self.navigation_toggle_button.setText("◧")
        self.navigation_toggle_button.setCheckable(True)
        self.navigation_toggle_button.setChecked(True)
        self.navigation_toggle_button.setObjectName("v2NavigationToggle")
        self.navigation_toggle_button.setAccessibleName(tr("Toggle navigation"))
        self.navigation_toggle_button.setToolTip(tr("Toggle navigation"))
        self.navigation_toggle_button.clicked.connect(
            lambda opened: self.navigation_toggled.emit(opened)
        )
        brand_layout.addWidget(self.navigation_toggle_button)
        brand_icon_label = QLabel(self.brand_group)
        brand_icon_label.setObjectName("v2BrandIcon")
        brand_icon_label.setAccessibleName("CodexBridge")
        brand_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_icon_label.setFixedSize(28, 28)
        application_icon = self.window().windowIcon()
        if application_icon.isNull():
            brand_icon_label.setText("↗")
        else:
            brand_icon_label.setPixmap(application_icon.pixmap(24, 24))
        self.brand_icon_label = brand_icon_label
        brand_layout.addWidget(brand_icon_label)
        self.brand_label = QLabel("CodexBridge", self.brand_group)
        self.brand_label.setObjectName("v2Brand")
        self.brand_label.setMinimumHeight(30)
        brand_layout.addWidget(self.brand_label)

        self.mode_group_widget = QWidget(self)
        self.mode_group_widget.setObjectName("v2ModeGroup")
        self.mode_group_widget.setMinimumWidth(320)
        self.mode_group_widget.setMaximumWidth(380)
        self.mode_group_widget.setMinimumHeight(44)
        self.mode_group_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        mode_layout = QHBoxLayout(self.mode_group_widget)
        self._mode_layout = mode_layout
        mode_layout.setContentsMargins(4, 4, 4, 4)
        mode_layout.setSpacing(4)
        self.page_group = QButtonGroup(self)
        self.page_group.setExclusive(True)
        self.thread_button = QPushButton(tr("Thread"), self.mode_group_widget)
        self.thread_button.setCheckable(True)
        self.thread_button.setObjectName("v2ThreadMode")
        self.thread_button.setMinimumHeight(34)
        self.thread_button.setMinimumWidth(120)
        self.thread_button.setAccessibleName(tr("Thread"))
        self.thread_button.setToolTip(tr("Thread"))
        self.workflow_button = QPushButton(tr("Workflow"), self.mode_group_widget)
        self.workflow_button.setCheckable(True)
        self.workflow_button.setObjectName("v2WorkflowMode")
        self.workflow_button.setMinimumHeight(34)
        self.workflow_button.setMinimumWidth(120)
        self.workflow_button.setAccessibleName(tr("Workflow"))
        self.workflow_button.setToolTip(tr("Workflow"))
        self.page_group.addButton(self.thread_button, 0)
        self.page_group.addButton(self.workflow_button, 1)
        mode_layout.addWidget(self.thread_button)
        mode_layout.addWidget(self.workflow_button)
        self.page_group.idClicked.connect(self.mode_selected.emit)

        self.right_header = QWidget(self)
        self.right_header_layout = QGridLayout(self.right_header)
        self.right_header_layout.setContentsMargins(0, 0, 0, 0)
        self.right_header_layout.setHorizontalSpacing(6)
        self.right_header_layout.setVerticalSpacing(4)
        self.new_action_button = QPushButton(self.brand_group)
        self.new_action_button.setObjectName("v2NewAction")
        self.new_action_button.setEnabled(False)
        self._context_action_text = tr("New thread")
        self._context_action_collapsed = False
        self.brand_layout.insertWidget(1, self.new_action_button)
        self.connection_status_label = QToolButton(self)
        self.connection_status_label.setText(tr("Connection checking"))
        self.connection_status_label.setAutoRaise(True)
        self.connection_status_label.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.connection_status_label.setObjectName("v2ConnectionStatus")
        self.connection_status_label.setAccessibleName(tr("Connection status and runtime controls"))
        self.connection_status_label.setMinimumWidth(70)
        self.connection_status_label.setMaximumWidth(170)
        self.connection_status_label.setToolTip(tr("Open runtime status details"))
        self.connection_status_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        self.usage_status_label = _V2UsageShortcutLabel(tr("Codex Usage  unavailable"), self)
        self.usage_status_label.setObjectName("v2UsageStatus")
        self.usage_status_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.usage_status_label.setMinimumWidth(0)
        self.usage_status_label.setMaximumWidth(250)
        self.usage_status_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        self.usage_detail_label = QLabel(self)
        self.usage_detail_label.setObjectName("v2UsageDetail")
        self.usage_detail_label.hide()
        self.refresh_button = QPushButton(tr("Refresh"), self)
        self.refresh_button.setAccessibleName(tr("Refresh"))
        self.refresh_button.setToolTip(tr("Refresh"))
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        self.refresh_button.hide()
        self.settings_button = QToolButton(self.right_header)
        self.settings_button.setObjectName("v2SettingsButton")
        self.settings_button.setText(tr("Settings"))
        self.settings_button.setAccessibleName(tr("Settings"))
        self.settings_button.setToolTip(tr("Settings"))
        self.settings_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.right_header_layout.addWidget(self.settings_button, 0, 0)
        self.new_action_button.clicked.connect(self.new_action_requested.emit)
        self._right_controls = (self.settings_button,)
        self.layout_for_width(self.width())

    def set_page(self, index: int) -> None:
        thread_selected = index == 0
        self._page_index = 0 if thread_selected else 1
        self.thread_button.setChecked(thread_selected)
        self.workflow_button.setChecked(not thread_selected)
        self._sync_mode_actions()

    def set_workflow_subpage(self, subpage: str) -> None:
        self._workflow_subpage = "runs" if subpage == "runs" else "definitions"
        self._sync_mode_actions()

    def _sync_mode_actions(self) -> None:
        if self._page_index == 0:
            mode = tr("New thread")
            self.new_action_button.setEnabled(True)
            self.refresh_button.setEnabled(True)
        elif self._workflow_subpage == "runs":
            mode = tr("New workflow run")
            self.new_action_button.setEnabled(False)
            self.refresh_button.setEnabled(True)
        else:
            mode = tr("New workflow definition")
            self.new_action_button.setEnabled(True)
            self.refresh_button.setEnabled(True)
        self._context_action_text = mode
        self.new_action_button.setAccessibleName(mode)
        self.new_action_button.setToolTip(mode)
        self._apply_context_action_text()

    def set_context_action_collapsed(self, collapsed: bool) -> None:
        self._context_action_collapsed = collapsed
        self._apply_context_action_text()

    def _apply_context_action_text(self) -> None:
        self.new_action_button.setText(
            "+" if self._context_action_collapsed else self._context_action_text
        )

    def layout_for_width(self, width: int) -> None:
        compact_header = width < 1_120
        narrow_header = width < 960
        ultra_compact_header = width < 560
        compact_brand = width < 800
        compact_settings = width < 600
        self.mode_group_widget.setMaximumHeight(16_777_215)
        compact_context_action = self.new_action_button.parentWidget() is self.brand_group
        self.brand_layout.setSpacing(
            0 if ultra_compact_header or compact_context_action else 6 if narrow_header else 10
        )
        self._mode_layout.setContentsMargins(
            2 if compact_header else 4,
            1 if narrow_header else 4,
            2 if compact_header else 4,
            1 if narrow_header else 4,
        )
        icon_base_size = 24 if narrow_header else 26 if compact_header else 28
        icon_size = max(
            icon_base_size,
            self.brand_icon_label.sizeHint().width(),
            self.brand_icon_label.sizeHint().height(),
        )
        self.brand_icon_label.setFixedSize(icon_size, icon_size)
        if narrow_header:
            self.navigation_toggle_button.setFixedWidth(32)
        else:
            self.navigation_toggle_button.setMinimumWidth(30)
            self.navigation_toggle_button.setMaximumWidth(16_777_215)
        self.brand_label.setVisible(not compact_brand)
        if compact_brand:
            self.brand_label.setFixedHeight(26)
        else:
            self.brand_label.setMaximumHeight(16_777_215)
            self.brand_label.setMinimumHeight(30)
        self.brand_label.setProperty("compactHeader", compact_header)
        self.brand_label.style().unpolish(self.brand_label)
        self.brand_label.style().polish(self.brand_label)
        for button in (self.thread_button, self.workflow_button):
            button.setMaximumHeight(16_777_215)
            button.setProperty("compactHeader", compact_header)
            button.setProperty("narrowHeader", ultra_compact_header)
            button.style().unpolish(button)
            button.style().polish(button)
            if narrow_header:
                button.setMinimumHeight(max(24, button.sizeHint().height()))
            else:
                button.setMinimumHeight(
                    max(30 if compact_header else 34, button.sizeHint().height())
                )
            if compact_header:
                button.setMinimumWidth(0)
                button.setMinimumWidth(
                    max(44, button.fontMetrics().horizontalAdvance(button.text()) + 10)
                    if ultra_compact_header
                    else max(
                        56,
                        button.fontMetrics().horizontalAdvance(button.text()) + 20,
                        button.sizeHint().width(),
                    )
                )
            else:
                button.setMinimumWidth(120)
        mode_margins = self._mode_layout.contentsMargins()
        minimum_mode_width = max(
            self._mode_layout.sizeHint().width(),
            sum(button.minimumWidth() for button in (self.thread_button, self.workflow_button))
            + self._mode_layout.spacing()
            + mode_margins.left()
            + mode_margins.right()
            + 8,
        )
        self.mode_group_widget.setMinimumWidth(minimum_mode_width if compact_header else 320)
        self.mode_group_widget.setMinimumHeight(
            max(
                26 if narrow_header else 40 if compact_header else 44,
                self._mode_layout.sizeHint().height(),
            )
        )
        for control in (*self._right_controls, self.navigation_toggle_button):
            control.setMaximumHeight(16_777_215)
            control.setProperty("compactHeader", compact_header)
            control.style().unpolish(control)
            control.style().polish(control)
            if compact_header:
                control.setMinimumHeight(
                    max(24 if narrow_header else 28, control.sizeHint().height())
                )
            else:
                control.setMinimumHeight(max(30, control.sizeHint().height()))
        self.settings_button.setAccessibleName(tr("Settings"))
        self.settings_button.setToolTip(tr("Settings"))
        self.settings_button.setText("⚙" if compact_settings else tr("Settings"))
        if compact_settings:
            self.settings_button.setMinimumWidth(0)
            self.settings_button.setMaximumWidth(16_777_215)
            self.settings_button.setFixedWidth(
                44 if ultra_compact_header else max(44, self.settings_button.sizeHint().width())
            )
        else:
            self.settings_button.setMinimumWidth(30)
            self.settings_button.setMaximumWidth(16_777_215)
        if self.new_action_button.parentWidget() is self.brand_group:
            self.new_action_button.setProperty("compactHeader", compact_header)
            self.new_action_button.style().unpolish(self.new_action_button)
            self.new_action_button.style().polish(self.new_action_button)
            if self._context_action_collapsed:
                self.new_action_button.setFixedSize(
                    24 if narrow_header else 28,
                    24 if narrow_header else 28,
                )
            else:
                self.new_action_button.setMinimumSize(0, 30 if not compact_header else 24)
                self.new_action_button.setMaximumSize(16_777_215, 16_777_215)
        if width < 560:
            self.layout_grid.setContentsMargins(6, 0, 6, 0)
            self.layout_grid.setHorizontalSpacing(4)
        elif width < 760:
            self.layout_grid.setContentsMargins(8, 1, 8, 1)
            self.layout_grid.setHorizontalSpacing(6)
        elif width < 960:
            self.layout_grid.setContentsMargins(10, 2, 10, 2)
            self.layout_grid.setHorizontalSpacing(6)
        elif compact_header:
            self.layout_grid.setContentsMargins(18, 4, 18, 4)
            self.layout_grid.setHorizontalSpacing(8)
        else:
            self.layout_grid.setContentsMargins(18, 12, 18, 12)
            self.layout_grid.setHorizontalSpacing(10)
        self.layout_grid.setVerticalSpacing(0)
        left_minimum_width = self.brand_group.minimumSizeHint().width()
        center_minimum_width = self.mode_group_widget.minimumWidth()
        right_minimum_width = self.right_header.sizeHint().width()
        margins = self.layout_grid.contentsMargins()
        available_columns_width = (
            width - margins.left() - margins.right() - 2 * self.layout_grid.horizontalSpacing()
        )
        maximum_right_width = available_columns_width - left_minimum_width - center_minimum_width
        symmetric_side_width = max(left_minimum_width, right_minimum_width)
        if 2 * symmetric_side_width + center_minimum_width <= available_columns_width:
            left_column_width = symmetric_side_width
            right_column_width = symmetric_side_width
        else:
            left_column_width = left_minimum_width
            right_column_width = max(right_minimum_width, left_minimum_width - 112)
            if maximum_right_width >= right_minimum_width:
                right_column_width = min(right_column_width, maximum_right_width)
        self.layout_grid.setColumnMinimumWidth(0, left_column_width)
        self.layout_grid.setColumnMinimumWidth(2, right_column_width)
        for widget in (self.brand_group, self.mode_group_widget, self.right_header):
            self.layout_grid.removeWidget(widget)
        for widget in self._right_controls:
            self.right_header_layout.removeWidget(widget)

        self.layout_grid.addWidget(
            self.brand_group, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.layout_grid.addWidget(
            self.mode_group_widget,
            0,
            1,
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
        )
        self.layout_grid.addWidget(
            self.right_header, 0, 2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.right_header_layout.addWidget(self.settings_button, 0, 0)
        self.layout_grid.setColumnStretch(0, 1)
        self.layout_grid.setColumnStretch(1, 1)
        self.layout_grid.setColumnStretch(2, 1)
        self.layout_grid.activate()
        self.setMinimumHeight(max(40, self.layout_grid.sizeHint().height()))


class ThreadWorkspacePage(QWidget):
    approval_decision_requested = Signal(object, str)
    execution_details_requested = Signal()
    older_requested = Signal()
    new_thread_requested = Signal()
    refresh_requested = Signal()

    def __init__(
        self,
        config: ConsoleConfig,
        activity_state: ActivityState,
        approval_controller: ApprovalController,
        approval_context_provider: Callable[[], ApprovalContext],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("v2ThreadWorkspace")
        thread_layout = QVBoxLayout(self)
        thread_layout.setContentsMargins(16, 10, 16, 8)
        thread_layout.setSpacing(8)
        self._thread_heading_layout = QGridLayout()
        self._thread_heading_layout.setContentsMargins(0, 0, 0, 0)
        self._thread_heading_layout.setHorizontalSpacing(10)
        self._thread_heading_layout.setVerticalSpacing(4)
        self.thread_title_label = QLabel(tr("No thread selected."), self)
        self.thread_title_label.setObjectName("v2ThreadTitle")
        self.thread_title_label.setWordWrap(True)
        self.thread_title_label.setMinimumWidth(0)
        self.thread_title_label.setToolTip(tr("No thread selected."))
        self.thread_title_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.thread_status_label = QLabel(tr("Unknown"), self)
        self.thread_status_label.setObjectName("v2ThreadStatus")
        self.thread_presence_label = QLabel(self)
        self.thread_presence_label.setObjectName("v2ThreadPresence")
        self.thread_presence_label.setAccessibleName(tr("Thread presence"))
        self.thread_presence_label.hide()
        self.history_stream_status_label = QLabel(tr("Stream: idle"), self)
        self.history_stream_status_label.setObjectName("v2HistoryStreamStatus")
        self.history_refresh_button = QToolButton(self)
        self.history_refresh_button.setObjectName("v2ThreadHistoryRefresh")
        self.history_refresh_button.setText("↻")
        self.history_refresh_button.setAccessibleName(tr("Refresh selected thread"))
        self.history_refresh_button.setToolTip(tr("Refresh selected thread"))
        self.history_refresh_button.setAutoRaise(True)
        self.history_refresh_button.setFixedSize(34, 30)
        self.history_refresh_button.setEnabled(False)
        self.history_refresh_button.clicked.connect(self.refresh_requested.emit)
        self.execution_details_button = QPushButton(tr("Execution details"), self)
        self.execution_details_button.setObjectName("v2ExecutionDetailsButton")
        self.execution_details_button.setText("⋯")
        self.execution_details_button.setAccessibleName(tr("Execution details"))
        self.execution_details_button.setToolTip(tr("Execution details"))
        self.execution_details_button.setFixedSize(34, 30)
        self.execution_details_button.setEnabled(False)
        self.execution_details_button.clicked.connect(self.execution_details_requested.emit)
        thread_layout.addLayout(self._thread_heading_layout)
        self._layout_thread_heading(0)

        self.pending_approval_widget = PendingApprovalWidget(approval_controller, self)
        self.pending_approval_widget.decision_requested.connect(
            self.approval_decision_requested.emit
        )
        thread_layout.addWidget(self.pending_approval_widget)
        self.thread_context_label = QLabel(self)
        self.thread_context_label.setObjectName("v2ThreadContext")
        self.thread_context_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.thread_context_label.hide()
        thread_layout.addWidget(self.thread_context_label)
        self.history_status_label = QLabel(self)
        self.history_status_label.setObjectName("v2HistoryStatus")
        self.history_status_label.setWordWrap(True)
        self.history_status_label.hide()
        thread_layout.addWidget(self.history_status_label)
        self.history_pane = HistoryPane(
            self,
            floating_newest_button=True,
            center_content_max_width=960,
            presentation_mode="v2",
        )
        self.history_pane.setObjectName("v2HistoryPane")
        self.history_pane.activity_toggle_button.hide()
        self.history_pane.older_requested.connect(self.older_requested.emit)
        thread_layout.addWidget(self.history_pane, 1)
        self.activity_pane = ActivityPane(
            activity_state=activity_state,
            approval_controller=approval_controller,
            approval_context_provider=approval_context_provider,
            show_approval_controls=False,
            show_pending_details=True,
        )
        self.execution_details_dialog = ExecutionDetailsDialog(self.activity_pane, self.window())
        self.draft_workspace_label = QLabel(self)
        self.draft_workspace_label.setObjectName("v2DraftWorkspace")
        self.draft_workspace_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.draft_workspace_label.setWordWrap(True)
        self.draft_workspace_label.hide()
        thread_layout.addWidget(self.draft_workspace_label, 1)
        composer_container = QWidget(self)
        composer_container.setObjectName("v2ComposerContainer")
        composer_layout = QHBoxLayout(composer_container)
        composer_layout.setContentsMargins(0, 0, 0, 0)
        composer_layout.setSpacing(0)
        self.composer_widget = ComposerWidget(
            config.allowed_roots,
            composer_container,
            attachment_staging_directory=config.attachment_staging_directory,
            presentation_mode="v2",
        )
        self.composer_widget.setMaximumWidth(960)
        self.composer_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.composer_widget.new_thread_button.hide()
        composer_layout.addStretch(1)
        composer_layout.addWidget(self.composer_widget)
        composer_layout.addStretch(1)
        thread_layout.addWidget(composer_container)
        self.composer_widget.new_thread_requested.connect(self.new_thread_requested.emit)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._layout_thread_heading(event.size().width())
        composer_width = min(max(0, event.size().width() - 16), 960)
        self.composer_widget.setFixedWidth(composer_width)

    def _layout_thread_heading(self, width: int) -> None:
        widgets = (
            self.thread_title_label,
            self.thread_presence_label,
            self.history_stream_status_label,
            self.thread_status_label,
            self.history_refresh_button,
            self.execution_details_button,
        )
        for widget in widgets:
            self._thread_heading_layout.removeWidget(widget)
        if width < 560:
            self._thread_heading_layout.addWidget(self.thread_title_label, 0, 0, 1, 3)
            self._thread_heading_layout.addWidget(self.thread_status_label, 1, 0)
            self._thread_heading_layout.addWidget(self.thread_presence_label, 1, 1)
            self._thread_heading_layout.addWidget(self.history_stream_status_label, 2, 0)
            self._thread_heading_layout.addWidget(self.history_refresh_button, 2, 1)
            self._thread_heading_layout.addWidget(self.execution_details_button, 2, 2)
        else:
            self._thread_heading_layout.addWidget(self.thread_title_label, 0, 0)
            self._thread_heading_layout.addWidget(self.thread_presence_label, 0, 1)
            self._thread_heading_layout.addWidget(self.history_stream_status_label, 0, 2)
            self._thread_heading_layout.addWidget(self.thread_status_label, 0, 3)
            self._thread_heading_layout.addWidget(self.history_refresh_button, 0, 4)
            self._thread_heading_layout.addWidget(self.execution_details_button, 0, 5)
        self._thread_heading_layout.setColumnStretch(0, 1)


class WorkflowPlaceholderPage(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        label = QLabel(tr("Workflow view is under development."), self)
        label.setObjectName("v2Placeholder")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addStretch(1)
        layout.addWidget(label)
        layout.addStretch(1)


class ThreadNavigationPage(QWidget):
    thread_selected = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("v2ThreadNavigation")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.thread_pane = ThreadListPane(
            self,
            allow_thread_modification=True,
            notify_on_current_item=True,
            presentation_mode="v2",
        )
        self.thread_pane.thread_selected.connect(self.thread_selected.emit)
        self.thread_pane.refresh_requested.connect(self.refresh_requested.emit)
        layout.addWidget(self.thread_pane, 1)


class ConsoleV2Shell(QWidget):
    """Owns V2's local page, header, navigation, and workspace layout."""

    mode_changed = Signal(int)
    navigation_state_changed = Signal()
    new_action_requested = Signal()
    refresh_requested = Signal()

    def __init__(
        self,
        config: ConsoleConfig,
        activity_state: ActivityState,
        approval_controller: ApprovalController,
        approval_context_provider: Callable[[], ApprovalContext],
        settings: Any,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("consoleV2Shell")
        self._settings = settings
        self._navigation_width = DEFAULT_NAVIGATION_WIDTH
        self._navigation_collapsed = False
        self._current_page_index = 0
        self._workflow_subpage = "definitions"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 4)
        layout.setSpacing(4)
        self.header = V2Header(self)
        self.header.layout_grid.setContentsMargins(18, 12, 18, 12)
        layout.addWidget(self.header)
        self.connection_status_label = self.header.connection_status_label
        self.usage_status_label = self.header.usage_status_label

        self.page_stack = QStackedWidget(self)
        self.thread_workspace = ThreadWorkspacePage(
            config,
            activity_state,
            approval_controller,
            approval_context_provider,
            self.page_stack,
        )
        self.workflow_page: QWidget = WorkflowPlaceholderPage(self.page_stack)
        self.page_stack.addWidget(self.thread_workspace)
        self.page_stack.addWidget(self.workflow_page)

        self.navigation_stack = QStackedWidget(self)
        self.thread_navigation = ThreadNavigationPage(self.navigation_stack)
        self.workflow_navigation: QWidget = WorkflowPlaceholderPage(self.navigation_stack)
        self.navigation_stack.addWidget(self.thread_navigation)
        self.navigation_stack.addWidget(self.workflow_navigation)

        self.navigation_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.navigation_splitter.setChildrenCollapsible(True)
        self.navigation_splitter.setHandleWidth(5)
        self.navigation_stack.setMinimumWidth(MIN_NAVIGATION_WIDTH)
        self.page_stack.setMinimumWidth(MIN_WORKSPACE_WIDTH)
        self.navigation_splitter.addWidget(self.navigation_stack)
        self.navigation_splitter.addWidget(self.page_stack)
        self.navigation_splitter.setCollapsible(0, True)
        self.navigation_splitter.setCollapsible(1, False)
        self.navigation_splitter.setStretchFactor(0, 0)
        self.navigation_splitter.setStretchFactor(1, 1)
        self.navigation_splitter.setSizes(
            [DEFAULT_NAVIGATION_WIDTH, max(0, self.width() - DEFAULT_NAVIGATION_WIDTH)]
        )
        self.navigation_splitter.splitterMoved.connect(self.remember_navigation_width)
        layout.addWidget(self.navigation_splitter, 1)

        self.status_footer = QWidget(self)
        self.status_footer.setObjectName("v2StatusFooter")
        footer_layout = QHBoxLayout(self.status_footer)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(8)
        self.connection_status_label.setParent(self.status_footer)
        self.usage_status_label.setParent(self.status_footer)

        self.bottom_status_label = _OneLineElidedLabel(self.status_footer)
        self.bottom_status_label.setObjectName("v2RuntimeDetail")
        self.bottom_status_label.setMargin(0)
        self.bottom_status_label.setMinimumHeight(0)
        self.bottom_status_label.setWordWrap(False)
        self.bottom_status_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )

        self.thread_load_status_label = _OneLineElidedLabel(self.status_footer)
        self.thread_load_status_label.setObjectName("v2ThreadListLoadStatus")
        self.thread_load_status_label.setAccessibleName(tr("Threads"))
        status_size_policy = self.thread_load_status_label.sizePolicy()
        status_size_policy.setRetainSizeWhenHidden(True)
        self.thread_load_status_label.setSizePolicy(status_size_policy)
        self.thread_load_status_label.hide()

        footer_layout.addWidget(self.connection_status_label, 0)
        footer_layout.addWidget(self.bottom_status_label, 1)
        footer_layout.addWidget(self.thread_load_status_label, 1)
        footer_layout.addWidget(self.usage_status_label, 0)
        layout.addWidget(self.status_footer)

        self.header.mode_selected.connect(self.select_page)
        self.header.navigation_toggled.connect(self.set_navigation_open)
        self.header.new_action_requested.connect(self.new_action_requested.emit)
        self.header.refresh_requested.connect(self.refresh_requested.emit)
        self._set_page_widgets(0)

    @property
    def current_page_index(self) -> int:
        return self._current_page_index

    @property
    def navigation_width(self) -> int:
        return self._navigation_width

    @property
    def navigation_collapsed(self) -> bool:
        return self._navigation_collapsed

    def _set_page_widgets(self, index: int) -> None:
        self._current_page_index = index
        self.page_stack.setCurrentIndex(index)
        self.navigation_stack.setCurrentIndex(index)
        self.header.set_page(index)
        if index == 1:
            self.header.set_workflow_subpage(self._workflow_subpage)
        if index == 1:
            self.thread_workspace.execution_details_dialog.hide()
        self._sync_new_action_placement()

    def select_page(self, page_index: int) -> None:
        index = 1 if page_index == 1 else 0
        self._set_page_widgets(index)
        self.mode_changed.emit(index)

    def set_workflow_page(
        self,
        page: QWidget,
        navigation: QWidget | None = None,
    ) -> None:
        self.workflow_page = self._replace_page(self.page_stack, 1, page)
        if navigation is not None:
            self.workflow_navigation = self._replace_page(self.navigation_stack, 1, navigation)
        if self._current_page_index == 1:
            self.page_stack.setCurrentIndex(1)
            self.navigation_stack.setCurrentIndex(1)
        self._sync_new_action_placement()

    def set_workflow_subpage(self, subpage: str) -> None:
        self._workflow_subpage = "runs" if subpage == "runs" else "definitions"
        self.header.set_workflow_subpage(self._workflow_subpage)
        self._sync_new_action_placement()

    def _sync_new_action_placement(self) -> None:
        button = self.header.new_action_button
        collapsed = self._navigation_collapsed
        self.header.set_context_action_collapsed(collapsed)
        target = (
            self.header.brand_group
            if collapsed
            else self.thread_navigation
            if self._current_page_index == 0
            else self.workflow_navigation
        )
        target_layout = target.layout()
        if not isinstance(target_layout, QBoxLayout):
            return
        current_parent = button.parentWidget()
        current_layout = current_parent.layout() if current_parent is not None else None
        if current_layout is not None:
            current_layout.removeWidget(button)
        button.setParent(target)
        if collapsed:
            self.header.brand_layout.insertWidget(1, button)
            button.setFixedSize(28, 24 if self.header.width() < 560 else 28)
        else:
            target_layout.insertWidget(0, button)
            button.setMinimumSize(0, 24 if self.header.width() < 760 else 30)
            button.setMaximumSize(16_777_215, 16_777_215)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        button.show()

    def _replace_page(self, stack: QStackedWidget, index: int, page: QWidget) -> QWidget:
        old_page = stack.widget(index)
        if old_page is None:
            stack.insertWidget(index, page)
            return page
        if old_page is page:
            return page
        stack.removeWidget(old_page)
        old_page.setParent(self)
        stack.insertWidget(index, page)
        old_page.deleteLater()
        return page

    def layout_for_width(self, width: int) -> None:
        self.header.layout_for_width(width)
        if width < 560:
            self.connection_status_label.setMaximumWidth(110)
            self.usage_status_label.setMaximumWidth(120)
        else:
            self.connection_status_label.setMaximumWidth(170)
            self.usage_status_label.setMaximumWidth(250)

    def resize_for_width(self, width: int) -> None:
        self.layout_for_width(width)
        if not self._navigation_collapsed:
            self.apply_navigation_width()

    def set_navigation_open(self, opened: bool, *, persist: bool = True) -> None:
        collapsed = not opened
        if collapsed == self._navigation_collapsed:
            return
        if collapsed:
            sizes = self.navigation_splitter.sizes()
            if sizes and sizes[0] >= MIN_NAVIGATION_WIDTH:
                self._navigation_width = min(sizes[0], MAX_NAVIGATION_WIDTH)
            self._navigation_collapsed = True
            self.navigation_stack.hide()
        else:
            self._navigation_collapsed = False
            self.navigation_stack.show()
            self.apply_navigation_width()
        self.header.navigation_toggle_button.setChecked(opened)
        self._sync_new_action_placement()
        if persist:
            self.navigation_state_changed.emit()

    def apply_navigation_width(self) -> None:
        if self._navigation_collapsed:
            return
        available_width = self.navigation_splitter.width()
        maximum_width = max(MIN_NAVIGATION_WIDTH, available_width - MIN_WORKSPACE_WIDTH)
        width = min(max(self._navigation_width, MIN_NAVIGATION_WIDTH), maximum_width)
        width = min(width, MAX_NAVIGATION_WIDTH)
        self.navigation_splitter.setSizes(
            [width, max(MIN_WORKSPACE_WIDTH, available_width - width)]
        )

    def remember_navigation_width(self, position: int, _index: int) -> None:
        if not self._navigation_collapsed and position >= MIN_NAVIGATION_WIDTH:
            self._navigation_width = min(position, MAX_NAVIGATION_WIDTH)

    def restore_navigation_state(self) -> None:
        stored_width = self._settings.value("console/v2/navigation_width", DEFAULT_NAVIGATION_WIDTH)
        width: int | None = None
        if isinstance(stored_width, int) and not isinstance(stored_width, bool):
            width = stored_width
        elif isinstance(stored_width, str):
            try:
                width = int(stored_width.strip())
            except ValueError:
                width = None
        if width is None or width < MIN_NAVIGATION_WIDTH:
            width = DEFAULT_NAVIGATION_WIDTH
        self._navigation_width = min(width, MAX_NAVIGATION_WIDTH)

        stored_collapsed = self._settings.value("console/v2/navigation_collapsed", False)
        if isinstance(stored_collapsed, bool):
            collapsed = stored_collapsed
        elif isinstance(stored_collapsed, int):
            collapsed = stored_collapsed != 0
        elif isinstance(stored_collapsed, str):
            normalized = stored_collapsed.strip().casefold()
            collapsed = normalized in {"true", "1", "yes", "on"}
        else:
            collapsed = False
        self._navigation_collapsed = False
        self.set_navigation_open(not collapsed, persist=False)
        self.header.navigation_toggle_button.setChecked(not collapsed)

    def navigation_state_for_save(self) -> tuple[int, bool]:
        if not self._navigation_collapsed:
            sizes = self.navigation_splitter.sizes()
            if sizes and sizes[0] >= MIN_NAVIGATION_WIDTH:
                self._navigation_width = min(sizes[0], MAX_NAVIGATION_WIDTH)
        return self._navigation_width, self._navigation_collapsed
