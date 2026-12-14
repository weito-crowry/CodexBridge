from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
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

DEFAULT_NAVIGATION_WIDTH = 280
MIN_NAVIGATION_WIDTH = 180
MIN_WORKSPACE_WIDTH = 220
MAX_NAVIGATION_WIDTH = 560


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

        brand_group = QWidget(self)
        brand_layout = QHBoxLayout(brand_group)
        brand_layout.setContentsMargins(0, 0, 0, 0)
        brand_layout.setSpacing(8)
        self.navigation_toggle_button = QToolButton(brand_group)
        self.navigation_toggle_button.setText("☰")
        self.navigation_toggle_button.setCheckable(True)
        self.navigation_toggle_button.setChecked(True)
        self.navigation_toggle_button.setObjectName("v2NavigationToggle")
        self.navigation_toggle_button.setAccessibleName(tr("Toggle navigation"))
        self.navigation_toggle_button.setToolTip(tr("Toggle navigation"))
        self.navigation_toggle_button.clicked.connect(
            lambda opened: self.navigation_toggled.emit(opened)
        )
        brand_icon_label = QLabel(brand_group)
        brand_icon_label.setObjectName("v2BrandIcon")
        brand_icon_label.setAccessibleName("CodexBridge")
        brand_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_icon_label.setFixedSize(24, 24)
        application_icon = self.window().windowIcon()
        if application_icon.isNull():
            brand_icon_label.setText("↗")
        else:
            brand_icon_label.setPixmap(application_icon.pixmap(20, 20))
        self.brand_icon_label = brand_icon_label
        brand_layout.addWidget(brand_icon_label)
        brand = QLabel("CodexBridge", brand_group)
        brand.setObjectName("v2Brand")
        brand_layout.addWidget(brand)

        mode_group = QWidget(self)
        mode_layout = QHBoxLayout(mode_group)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.setSpacing(4)
        self.page_group = QButtonGroup(self)
        self.page_group.setExclusive(True)
        self.thread_button = QPushButton(tr("Thread"), mode_group)
        self.thread_button.setCheckable(True)
        self.thread_button.setObjectName("v2ThreadMode")
        self.thread_button.setAccessibleName(tr("Thread"))
        self.workflow_button = QPushButton(tr("Workflow"), mode_group)
        self.workflow_button.setCheckable(True)
        self.workflow_button.setObjectName("v2WorkflowMode")
        self.workflow_button.setAccessibleName(tr("Workflow"))
        self.page_group.addButton(self.thread_button, 0)
        self.page_group.addButton(self.workflow_button, 1)
        mode_layout.addWidget(self.thread_button)
        mode_layout.addWidget(self.workflow_button)
        self.page_group.idClicked.connect(self.mode_selected.emit)

        self.right_header = QWidget(self)
        self.right_header_layout = QHBoxLayout(self.right_header)
        self.right_header_layout.setContentsMargins(0, 0, 0, 0)
        self.right_header_layout.setSpacing(6)
        self.new_action_button = QPushButton(self.right_header)
        self.new_action_button.setObjectName("v2NewAction")
        self.new_action_button.setEnabled(False)
        self.connection_status_label = QToolButton(self.right_header)
        self.connection_status_label.setText(tr("Connection checking"))
        self.connection_status_label.setAutoRaise(True)
        self.connection_status_label.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.connection_status_label.setObjectName("v2ConnectionStatus")
        self.connection_status_label.setAccessibleName(tr("Connection status and runtime controls"))
        self.connection_status_label.setMinimumWidth(70)
        self.connection_status_label.setToolTip(tr("Open runtime status details"))
        self.usage_status_label = UsageShortcutLabel(
            tr("Codex Usage  unavailable"), self.right_header
        )
        self.usage_status_label.setObjectName("v2UsageStatus")
        self.usage_detail_label = QLabel(self)
        self.usage_detail_label.setObjectName("v2UsageDetail")
        self.usage_detail_label.hide()
        self.refresh_button = QPushButton(tr("Refresh"), self.right_header)
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        self.settings_button = QToolButton(self.right_header)
        self.settings_button.setObjectName("v2SettingsButton")
        self.settings_button.setText(tr("Settings"))
        self.settings_button.setAccessibleName(tr("Settings"))
        self.settings_button.setToolTip(tr("Settings"))
        self.settings_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.right_header_layout.addWidget(self.new_action_button)
        self.right_header_layout.addWidget(self.connection_status_label, 1)
        self.right_header_layout.addWidget(self.usage_status_label)
        self.right_header_layout.addWidget(self.refresh_button)
        self.right_header_layout.addWidget(self.settings_button)
        self.right_header_layout.addWidget(self.navigation_toggle_button)
        self.new_action_button.clicked.connect(self.new_action_requested.emit)

        self.layout_grid.addWidget(brand_group, 0, 0)
        self.layout_grid.addWidget(mode_group, 0, 1, Qt.AlignmentFlag.AlignHCenter)
        self.layout_grid.addWidget(self.right_header, 0, 2, Qt.AlignmentFlag.AlignRight)
        self.layout_grid.setColumnStretch(0, 0)
        self.layout_grid.setColumnStretch(1, 1)
        self.layout_grid.setColumnStretch(2, 0)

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
        self.new_action_button.setText(mode)
        self.new_action_button.setAccessibleName(mode)

    def layout_for_width(self, width: int) -> None:
        right_layout = self.right_header_layout
        if width < 760:
            self.layout_grid.setVerticalSpacing(4)
            right_layout.removeWidget(self.usage_status_label)
            self.layout_grid.addWidget(
                self.right_header,
                1,
                0,
                1,
                3,
                Qt.AlignmentFlag.AlignRight,
            )
            self.layout_grid.addWidget(
                self.usage_status_label,
                2,
                0,
                1,
                3,
                Qt.AlignmentFlag.AlignRight,
            )
        else:
            self.layout_grid.setVerticalSpacing(6)
            self.layout_grid.removeWidget(self.usage_status_label)
            right_layout.insertWidget(2, self.usage_status_label)
            self.layout_grid.addWidget(self.right_header, 0, 2, Qt.AlignmentFlag.AlignRight)


class ThreadWorkspacePage(QWidget):
    approval_decision_requested = Signal(object, str)
    execution_details_requested = Signal()
    older_requested = Signal()
    new_thread_requested = Signal()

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
        thread_layout.setContentsMargins(8, 6, 8, 4)
        thread_layout.setSpacing(6)
        thread_heading = QHBoxLayout()
        self.thread_title_label = QLabel(tr("No thread selected."), self)
        self.thread_title_label.setObjectName("v2ThreadTitle")
        self.thread_title_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.thread_status_label = QLabel(tr("Unknown"), self)
        self.thread_status_label.setObjectName("v2ThreadStatus")
        self.thread_presence_label = QLabel(self)
        self.thread_presence_label.setObjectName("v2ThreadPresence")
        self.thread_presence_label.setAccessibleName(tr("Thread presence"))
        self.thread_presence_label.hide()
        thread_heading.addWidget(self.thread_title_label, 1)
        thread_heading.addWidget(self.thread_presence_label)
        self.history_stream_status_label = QLabel(tr("Stream: idle"), self)
        self.history_stream_status_label.setObjectName("v2HistoryStreamStatus")
        thread_heading.addWidget(self.history_stream_status_label)
        thread_heading.addWidget(self.thread_status_label)
        self.execution_details_button = QPushButton(tr("Execution details"), self)
        self.execution_details_button.setObjectName("v2ExecutionDetailsButton")
        self.execution_details_button.setEnabled(False)
        self.execution_details_button.clicked.connect(self.execution_details_requested.emit)
        thread_heading.addWidget(self.execution_details_button)
        thread_layout.addLayout(thread_heading)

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
        composer_width = min(max(0, event.size().width() - 16), 960)
        self.composer_widget.setFixedWidth(composer_width)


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
        self.load_status_label = QLabel(self)
        self.load_status_label.setWordWrap(True)
        self.load_status_label.hide()
        layout.addWidget(self.load_status_label)
        self.thread_pane = ThreadListPane(
            self,
            allow_thread_modification=True,
            notify_on_current_item=True,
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
        self.header.layout_grid.setContentsMargins(12, 5, 12, 6)
        layout.addWidget(self.header)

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
        self.navigation_splitter.setCollapsible(0, True)
        self.navigation_splitter.setCollapsible(1, False)
        self.navigation_splitter.setHandleWidth(5)
        self.navigation_stack.setMinimumWidth(MIN_NAVIGATION_WIDTH)
        self.page_stack.setMinimumWidth(MIN_WORKSPACE_WIDTH)
        self.navigation_splitter.addWidget(self.navigation_stack)
        self.navigation_splitter.addWidget(self.page_stack)
        self.navigation_splitter.setStretchFactor(0, 0)
        self.navigation_splitter.setStretchFactor(1, 1)
        self.navigation_splitter.setSizes(
            [DEFAULT_NAVIGATION_WIDTH, max(0, self.width() - DEFAULT_NAVIGATION_WIDTH)]
        )
        self.navigation_splitter.splitterMoved.connect(self.remember_navigation_width)
        layout.addWidget(self.navigation_splitter, 1)

        self.bottom_status_label = QLabel("", self)
        self.bottom_status_label.setObjectName("v2RuntimeDetail")
        self.bottom_status_label.setMargin(0)
        self.bottom_status_label.setMinimumHeight(0)
        layout.addWidget(self.bottom_status_label)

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

    def set_workflow_subpage(self, subpage: str) -> None:
        self._workflow_subpage = "runs" if subpage == "runs" else "definitions"
        self.header.set_workflow_subpage(self._workflow_subpage)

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
