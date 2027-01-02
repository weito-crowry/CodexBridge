from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from PySide6.QtCore import QModelIndex, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QBrush, QResizeEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..i18n import tr
from ..workflow_controller import (
    WorkflowDetailSnapshot,
    WorkflowGraphSnapshot,
    WorkflowListUpdate,
)
from ..workflow_debug_panel import WorkflowDebugPanel
from ..workflow_definitions_dialog import WorkflowDefinitionListWidget
from ..workflow_execution_v2_widget import WorkflowExecutionV2Widget
from ..workflow_graph_widget import WorkflowExecutionGraphWidget
from ..workflow_messages import workflow_error_message
from ..workflow_run_debug_panel import WorkflowRunDebugPanel
from ..workflow_status_presentation import (
    apply_workflow_status_label,
    workflow_run_status_presentation,
    workflow_status_color,
)
from ..workflows_dialog import (
    _codex_job_list_item,
    _display_identifier,
    _display_job_identifier,
    _extract_final_text,
    _format_workflow_row,
    _redact_result,
    _safe_state,
)
from .workflow_command_surface import WorkflowCommandSurface

DEFINITIONS_SUBPAGE = "definitions"
RUN_HISTORY_SUBPAGE = "runs"


class WorkflowNavigationPage(QWidget):
    """V2's Workflow navigation and fetched run summary list."""

    subpage_selected = Signal(str)
    project_filter_changed = Signal(object)
    workflow_selected = Signal(str)
    selection_cleared = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("v2WorkflowNavigation")
        self._subpage = ""
        self._rows: dict[str, dict[str, object]] = {}
        self._selected_workflow_id: str | None = None
        self._has_snapshot = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        mode_layout = QHBoxLayout()
        mode_layout.setSpacing(4)
        self.definitions_button = QPushButton(tr("Definitions"), self)
        self.run_history_button = QPushButton(tr("Run history"), self)
        self.definitions_button.setCheckable(True)
        self.run_history_button.setCheckable(True)
        self.subpage_button_group = QButtonGroup(self)
        self.subpage_button_group.setExclusive(True)
        self.subpage_button_group.addButton(self.definitions_button)
        self.subpage_button_group.addButton(self.run_history_button)
        mode_layout.addWidget(self.definitions_button, 1)
        mode_layout.addWidget(self.run_history_button, 1)
        self.definitions_button.hide()
        self.run_history_button.hide()

        self.project_selector = QComboBox(self)
        self.project_selector.setObjectName("v2WorkflowProjectSelector")
        self.project_selector.setAccessibleName(tr("Workflow project"))
        layout.addWidget(self.project_selector)

        self.subpage_stack = QStackedWidget(self)
        self.definitions_navigation = QWidget(self.subpage_stack)
        self.run_history_navigation = QWidget(self.subpage_stack)
        self.subpage_stack.addWidget(self.definitions_navigation)
        self.subpage_stack.addWidget(self.run_history_navigation)
        layout.addWidget(self.subpage_stack, 1)

        definitions_layout = QVBoxLayout(self.definitions_navigation)
        definitions_layout.setContentsMargins(0, 0, 0, 0)
        definitions_layout.setSpacing(6)
        self.definition_list_widget = WorkflowDefinitionListWidget(
            self.definitions_navigation,
            filter_enabled=True,
            show_list_status=True,
            title_only=True,
        )
        self.definitions_list = self.definition_list_widget.definition_list
        self.definition_search_edit = self.definition_list_widget.search_edit
        self.definitions_list_status_label = self.definition_list_widget.list_status_label
        self.definitions_refresh_button = self.definition_list_widget.update_button
        self.definitions_load_more_button = self.definition_list_widget.load_more_button
        self.new_definition_button = self.definition_list_widget.new_button
        self.project_selector.currentIndexChanged.connect(self._project_filter_selected)
        definitions_layout.addWidget(self.definition_list_widget, 1)

        run_layout = QVBoxLayout(self.run_history_navigation)
        run_layout.setContentsMargins(0, 0, 0, 0)
        run_layout.setSpacing(6)
        self.search_edit = QLineEdit(self.run_history_navigation)
        self.search_edit.setObjectName("v2WorkflowRunFilter")
        self.search_edit.setPlaceholderText(tr("Filter loaded runs"))
        self.search_edit.setAccessibleName(tr("Filter loaded runs"))
        run_layout.addWidget(self.search_edit)
        self.list_status_label = QLabel(
            tr("Run history has not been loaded."), self.run_history_navigation
        )
        self.list_status_label.setObjectName("v2WorkflowRunListStatus")
        self.list_status_label.setWordWrap(True)
        run_layout.addWidget(self.list_status_label)
        self.workflow_list = QTreeWidget(self.run_history_navigation)
        self.workflow_list.setObjectName("v2WorkflowRunList")
        self.workflow_list.setHeaderLabels([tr("Workflow"), tr("Status"), tr("Updated")])
        self.workflow_list.setRootIsDecorated(False)
        self.workflow_list.setItemsExpandable(False)
        self.workflow_list.setUniformRowHeights(True)
        self.workflow_list.setSelectionBehavior(QTreeWidget.SelectionBehavior.SelectRows)
        self.workflow_list.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.workflow_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.workflow_list.header().setStretchLastSection(True)
        self.workflow_list.setAccessibleName(tr("Workflow run history"))
        run_layout.addWidget(self.workflow_list, 1)

        self.definitions_button.clicked.connect(lambda: self.select_subpage(DEFINITIONS_SUBPAGE))
        self.run_history_button.clicked.connect(lambda: self.select_subpage(RUN_HISTORY_SUBPAGE))
        self.search_edit.textChanged.connect(self._apply_filter)
        self.workflow_list.currentItemChanged.connect(self._on_current_item_changed)
        self.select_subpage(DEFINITIONS_SUBPAGE, emit=False)
        self.set_list_status("not_loaded")

    def set_projects(self, projects: Sequence[object]) -> None:
        blocker = QSignalBlocker(self.project_selector)
        self.project_selector.clear()
        for project in projects:
            project_id = getattr(project, "id", None)
            project_name = getattr(project, "name", None)
            if isinstance(project_id, str) and isinstance(project_name, str):
                self.project_selector.addItem(project_name, (project_id, False))
                self.project_selector.setItemData(
                    self.project_selector.count() - 1,
                    project_id,
                    Qt.ItemDataRole.ToolTipRole,
                )
        self.project_selector.addItem(tr("Unassigned"), (None, bool(projects)))
        self.project_selector.setCurrentIndex(0)
        del blocker

    @property
    def project_filter(self) -> tuple[str | None, bool]:
        value = self.project_selector.currentData()
        if (
            isinstance(value, tuple)
            and len(value) == 2
            and (value[0] is None or isinstance(value[0], str))
            and isinstance(value[1], bool)
        ):
            return value
        return None, True

    def select_project_filter(self, project_id: str | None, *, unassigned: bool) -> None:
        target = (project_id, unassigned)
        for index in range(self.project_selector.count()):
            if self.project_selector.itemData(index) == target:
                blocker = QSignalBlocker(self.project_selector)
                self.project_selector.setCurrentIndex(index)
                del blocker
                return

    def _project_filter_selected(self, index: int) -> None:
        selection = self.project_selector.itemData(index)
        if (
            isinstance(selection, tuple)
            and len(selection) == 2
            and (selection[0] is None or isinstance(selection[0], str))
            and isinstance(selection[1], bool)
        ):
            self.project_filter_changed.emit(selection)

    @property
    def subpage(self) -> str:
        return self._subpage

    @property
    def selected_workflow_id(self) -> str | None:
        return self._selected_workflow_id

    def select_subpage(self, subpage: str, *, emit: bool = True) -> None:
        resolved = RUN_HISTORY_SUBPAGE if subpage == RUN_HISTORY_SUBPAGE else DEFINITIONS_SUBPAGE
        if resolved == self._subpage:
            return
        self._subpage = resolved
        is_run_history = resolved == RUN_HISTORY_SUBPAGE
        self.definitions_button.setChecked(not is_run_history)
        self.run_history_button.setChecked(is_run_history)
        # The sidebar remains on project/title navigation; the central workspace
        # owns run history and run details.
        if emit:
            self.subpage_selected.emit(resolved)

    def set_bridge_ready(self, ready: bool) -> None:
        if ready:
            if self._has_snapshot:
                self.set_list_status("stale")
            return
        self.set_list_status("stale" if self._has_snapshot else "unavailable")

    def set_list_status(
        self,
        state: str,
        *,
        message: str | None = None,
        count: int | None = None,
        truncated: bool = False,
    ) -> None:
        if state == "loaded":
            self._has_snapshot = True
            displayed = tr("Showing {p0} loaded runs", p0=count or 0)
            if truncated:
                displayed = tr("Showing the newest 50 workflows")
        elif state == "empty":
            self._has_snapshot = True
            displayed = tr("No runs found.")
        elif state == "loading":
            displayed = (
                tr("Refreshing run history; previous results remain visible.")
                if self._has_snapshot
                else tr("Loading run history…")
            )
        elif state == "stale":
            state = "stale" if self._has_snapshot else "not_loaded"
            displayed = (
                tr("Showing previously loaded run history.")
                if self._has_snapshot
                else tr("Run history has not been loaded.")
            )
        elif state == "unavailable":
            displayed = (
                tr("Showing previously loaded run history.")
                if self._has_snapshot
                else tr("Workflow connection is unavailable.")
            )
            if self._has_snapshot:
                state = "stale"
        elif state == "failed":
            displayed = (
                tr("Could not update run history; showing previous results.")
                if self._has_snapshot
                else tr("Could not load run history.")
            )
        else:
            state = "not_loaded"
            displayed = tr("Run history has not been loaded.")
        if message:
            displayed = f"{displayed}\n{message}"
        self.list_status_label.setProperty("state", state)
        self.list_status_label.setText(displayed)

    def set_workflows(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        selected_workflow_id: str | None,
    ) -> WorkflowListUpdate:
        previous_rows = self._rows
        current = {
            workflow_id: dict(row)
            for row in rows
            if isinstance((workflow_id := row.get("workflow_id")), str)
        }
        self._rows = current
        if selected_workflow_id is not None:
            self._selected_workflow_id = selected_workflow_id
        selected = self._selected_workflow_id
        previous_scroll = self.workflow_list.verticalScrollBar().value()
        blocker = QSignalBlocker(self.workflow_list)
        self.workflow_list.clear()
        selected_item: QTreeWidgetItem | None = None
        for _workflow_id, row in current.items():
            formatted = _format_workflow_row(row)
            if formatted is None:
                continue
            safe_id, _summary = formatted
            status = workflow_run_status_presentation(
                row.get("status"),
                row.get("business_status"),
                verified=row.get("status_verified") is not False,
            )
            item = QTreeWidgetItem(
                [
                    _short_id(safe_id),
                    status.label,
                    _display_identifier(row.get("updated_at")),
                ]
            )
            item.setData(0, Qt.ItemDataRole.UserRole, safe_id)
            item.setData(1, Qt.ItemDataRole.UserRole + 1, status.state)
            item.setForeground(1, QBrush(workflow_status_color(status, self)))
            item.setToolTip(0, safe_id)
            item.setToolTip(1, status.tooltip)
            item.setToolTip(2, item.text(2))
            self.workflow_list.addTopLevelItem(item)
            item.setHidden(not self._matches_filter(row))
            if selected == safe_id and not item.isHidden():
                selected_item = item
        if selected_item is not None:
            self.workflow_list.setCurrentItem(selected_item)
            selected_item.setSelected(True)
        else:
            self.workflow_list.setCurrentIndex(QModelIndex())
            self.workflow_list.clearSelection()
        self.workflow_list.verticalScrollBar().setValue(previous_scroll)
        del blocker
        selected_row_changed = (
            selected is not None
            and selected in current
            and current.get(selected) != previous_rows.get(selected)
        )
        self._has_snapshot = True
        return WorkflowListUpdate(selected, selected_row_changed)

    def _matches_filter(self, row: Mapping[str, object]) -> bool:
        query = self.search_edit.text().strip().casefold()
        if not query:
            return True
        searchable = " ".join(
            str(row.get(key, "")) for key in ("workflow_id", "status", "created_at", "updated_at")
        )
        return query in searchable.casefold()

    def _apply_filter(self, _text: str) -> None:
        scroll = self.workflow_list.verticalScrollBar().value()
        blocker = QSignalBlocker(self.workflow_list)
        selected_item: QTreeWidgetItem | None = None
        for index in range(self.workflow_list.topLevelItemCount()):
            item = self.workflow_list.topLevelItem(index)
            if item is None:
                continue
            workflow_id = item.data(0, Qt.ItemDataRole.UserRole)
            row = self._rows.get(workflow_id) if isinstance(workflow_id, str) else None
            item.setHidden(row is None or not self._matches_filter(row))
            if workflow_id == self._selected_workflow_id and not item.isHidden():
                selected_item = item
        if selected_item is not None:
            self.workflow_list.setCurrentItem(selected_item)
            selected_item.setSelected(True)
        else:
            self.workflow_list.setCurrentIndex(QModelIndex())
            self.workflow_list.clearSelection()
        self.workflow_list.verticalScrollBar().setValue(scroll)
        del blocker

    def _on_current_item_changed(
        self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None
    ) -> None:
        workflow_id = current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None
        if not isinstance(workflow_id, str):
            self._selected_workflow_id = None
            self.selection_cleared.emit()
            return
        if workflow_id == self._selected_workflow_id:
            return
        self._selected_workflow_id = workflow_id
        self.workflow_selected.emit(workflow_id)


class WorkflowWorkspacePage(QWidget):
    """Central V2 Workflow workspace for definitions and read-only run monitoring."""

    command_state_changed = Signal()
    graph_visibility_changed = Signal(bool)
    workflow_selected = Signal(str)
    selection_cleared = Signal()
    history_scope_changed = Signal(bool)
    subpage_changed = Signal(str)
    source_run_open_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("v2WorkflowWorkspace")
        self._subpage = DEFINITIONS_SUBPAGE
        self._detail_snapshot_loaded = False
        self._result_snapshot_loaded = False
        self._read_errors: dict[str, str | None] = {"detail": None, "result": None}
        self._selected_workflow_id: str | None = None
        self._source_workflow_id: str | None = None
        self._history_rows: dict[str, dict[str, object]] = {}
        self._history_has_snapshot = False
        self._graph_tab_active = True
        self._history_panel_expanded = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)
        self.command_surface = WorkflowCommandSurface(self)
        layout.addWidget(self.command_surface)
        self.message_label = QLabel(self)
        self.message_label.setObjectName("v2WorkflowMessage")
        self.message_label.setWordWrap(True)
        self.message_label.hide()
        layout.addWidget(self.message_label)
        self.subpage_stack = QStackedWidget(self)
        layout.addWidget(self.subpage_stack, 1)

        self.definitions_page = QWidget(self.subpage_stack)
        definitions_layout = QVBoxLayout(self.definitions_page)
        self._definitions_layout = definitions_layout
        self.definitions_placeholder_label = QLabel(
            tr("Workflow definitions are under development."), self.definitions_page
        )
        self.definitions_placeholder_label.setObjectName("v2WorkflowDefinitionsPlaceholder")
        self.definitions_placeholder_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.definitions_placeholder_label.setWordWrap(True)
        self.history_panel_toggle_button = QPushButton(
            tr("Show run history"), self.definitions_page
        )
        self.history_panel_toggle_button.setObjectName("v2WorkflowHistoryPanelToggle")
        self.history_panel_toggle_button.setCheckable(True)
        self.history_panel_toggle_button.setAccessibleName(tr("Show run history"))
        self.history_panel_toggle_button.toggled.connect(self.set_history_panel_expanded)
        self._bind_view_toggle(
            self.command_surface.command_actions["show_history"], self.history_panel_toggle_button
        )
        self.history_panel_toggle_button.hide()
        definitions_layout.addWidget(self.history_panel_toggle_button)
        self.definitions_splitter = QSplitter(Qt.Orientation.Vertical, self.definitions_page)
        self.definitions_splitter.setObjectName("v2WorkflowDefinitionsAndHistory")
        self.definitions_splitter.addWidget(self.definitions_placeholder_label)
        self.history_panel = QWidget(self.definitions_splitter)
        history_layout = QVBoxLayout(self.history_panel)
        history_layout.setContentsMargins(4, 4, 4, 4)
        history_layout.setSpacing(4)
        history_controls = QHBoxLayout()
        history_controls.addWidget(QLabel(tr("Revision history"), self.history_panel))
        self.history_scope_selector = QComboBox(self.history_panel)
        self.history_scope_selector.setObjectName("v2WorkflowHistoryScope")
        self.history_scope_selector.addItem(tr("Selected revision"), False)
        self.history_scope_selector.addItem(tr("Unassigned or legacy runs"), True)
        self.history_scope_selector.currentIndexChanged.connect(self._history_scope_selected)
        history_controls.addWidget(self.history_scope_selector)
        history_layout.addLayout(history_controls)
        self.history_status_label = QLabel(
            tr("Run history has not been loaded."), self.history_panel
        )
        self.history_status_label.setObjectName("v2WorkflowRunListStatus")
        self.history_status_label.setWordWrap(True)
        history_layout.addWidget(self.history_status_label)
        self.workflow_list = QTreeWidget(self.history_panel)
        self.workflow_list.setObjectName("v2WorkflowRunList")
        self.workflow_list.setHeaderLabels([tr("Workflow"), tr("Status"), tr("Updated")])
        self.workflow_list.setRootIsDecorated(False)
        self.workflow_list.setItemsExpandable(False)
        self.workflow_list.setUniformRowHeights(True)
        self.workflow_list.setSelectionBehavior(QTreeWidget.SelectionBehavior.SelectRows)
        self.workflow_list.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.workflow_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.workflow_list.header().setStretchLastSection(True)
        self.workflow_list.setAccessibleName(tr("Workflow run history"))
        self.workflow_list.currentItemChanged.connect(self._on_history_item_changed)
        self.workflow_list.itemDoubleClicked.connect(self._on_history_item_double_clicked)
        history_layout.addWidget(self.workflow_list, 1)
        self.definitions_splitter.addWidget(self.history_panel)
        self.definitions_splitter.setSizes([600, 220])
        self.history_panel.hide()
        definitions_layout.addWidget(self.definitions_splitter, 1)
        self.subpage_stack.addWidget(self.definitions_page)

        self.run_page = QWidget(self.subpage_stack)
        run_layout = QVBoxLayout(self.run_page)
        run_layout.setContentsMargins(0, 0, 0, 0)
        run_layout.setSpacing(4)
        self.back_to_definitions_button = QPushButton(tr("Back to run history"), self.run_page)
        self.back_to_definitions_button.setObjectName("v2WorkflowBackToDefinitions")
        self.back_to_definitions_button.clicked.connect(
            lambda: self.set_subpage(DEFINITIONS_SUBPAGE)
        )
        navigation = QHBoxLayout()
        navigation.addWidget(self.back_to_definitions_button)
        navigation.addStretch(1)
        self.debug_button = QPushButton(tr("Debug data"), self.run_page)
        self.debug_button.setCheckable(True)
        navigation.addWidget(self.debug_button)
        run_layout.addLayout(navigation)
        self._debug_run_id: str | None = None
        self._debug_filter: tuple[str | None, str | None, tuple[int, ...] | None] = (
            None,
            None,
            None,
        )
        header = QGridLayout()
        header.setHorizontalSpacing(8)
        header.setVerticalSpacing(3)
        self.workflow_id_label = _selectable_label(self.run_page)
        self.status_value_label = _selectable_label(self.run_page)
        self.run_id_label = _selectable_label(self.run_page)
        self.definition_identity_label = _selectable_label(self.run_page)
        self.definition_identity_label.setText(tr("Pinned definition: not available"))
        self._run_header_fields = (
            (QLabel(tr("Workflow ID"), self.run_page), self.workflow_id_label),
            (QLabel(tr("Status"), self.run_page), self.status_value_label),
            (QLabel(tr("Run ID"), self.run_page), self.run_id_label),
        )
        self._definition_title = QLabel(tr("Definition"), self.run_page)
        self._run_header_layout = header
        self._run_header_compact: bool | None = None
        self._layout_run_header(compact=self.width() < 520)
        self.definition_identity_label.setToolTip(self.definition_identity_label.text())
        run_layout.addLayout(header)

        self.graph_tabs = QTabWidget(self.run_page)
        self.graph_tabs.setObjectName("v2WorkflowRunViews")
        self.graph_page = QWidget(self.graph_tabs)
        graph_layout = QVBoxLayout(self.graph_page)
        graph_layout.setContentsMargins(4, 4, 4, 4)
        graph_layout.setSpacing(4)
        self.graph_status_label = QLabel(
            tr("Select a run to view its execution graph."), self.graph_page
        )
        self.graph_status_label.setObjectName("v2WorkflowGraphStatus")
        self.graph_status_label.setWordWrap(True)
        self.graph_status_label.setProperty("state", "empty")
        graph_layout.addWidget(self.graph_status_label)
        self.graph_stack = QStackedWidget(self.graph_page)
        self.graph_widget = WorkflowExecutionGraphWidget(self.graph_stack)
        self.graph_v2_widget = WorkflowExecutionV2Widget(
            self.graph_stack,
            presentation_mode="v2",
        )
        self.graph_v2_widget.set_compact_metadata(True)
        self.graph_stack.addWidget(self.graph_widget)
        self.graph_stack.addWidget(self.graph_v2_widget)
        self.graph_stack.setCurrentWidget(self.graph_v2_widget)
        graph_layout.addWidget(self.graph_stack, 1)
        self.graph_tabs.addTab(self.graph_page, tr("Execution graph"))
        self.graph_tabs.tabBar().hide()

        self.details_page = QWidget()
        details_layout = QVBoxLayout(self.details_page)
        details_layout.setContentsMargins(4, 4, 4, 4)
        self.detail_status_label = QLabel(tr("Details not loaded."), self.details_page)
        self.detail_status_label.setObjectName("v2WorkflowDetailStatus")
        self.detail_status_label.setWordWrap(True)
        details_layout.addWidget(self.detail_status_label)
        self.detail_text = QPlainTextEdit(self.details_page)
        self.detail_text.setObjectName("v2WorkflowDetailFields")
        self.detail_text.setReadOnly(True)
        self.detail_text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.detail_text.setPlaceholderText(tr("Select a run to see its details."))
        self.detail_text.setAccessibleName(tr("Workflow run details"))
        details_layout.addWidget(self.detail_text, 1)
        self.open_source_run_button = QPushButton(tr("Open source run"), self.details_page)
        self.open_source_run_button.setObjectName("v2WorkflowOpenSourceRun")
        self.open_source_run_button.clicked.connect(self._open_source_run)
        self.open_source_run_button.hide()
        details_layout.addWidget(self.open_source_run_button)

        self.result_page = QWidget()
        result_layout = QVBoxLayout(self.result_page)
        result_layout.setContentsMargins(4, 4, 4, 4)
        self.result_status_label = QLabel(tr("Result not loaded."), self.result_page)
        self.result_status_label.setObjectName("v2WorkflowResultStatus")
        self.result_status_label.setWordWrap(True)
        result_layout.addWidget(self.result_status_label)
        self.result_view = QPlainTextEdit(self.result_page)
        self.result_view.setObjectName("v2WorkflowResult")
        self.result_view.setReadOnly(True)
        self.result_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.result_view.setAccessibleName(tr("Workflow result"))
        result_layout.addWidget(self.result_view, 1)
        self.run_details_panel = QWidget(self.run_page)
        self.run_details_panel.setObjectName("v2WorkflowRunDetails")
        run_details_layout = QVBoxLayout(self.run_details_panel)
        run_details_layout.setContentsMargins(0, 0, 0, 0)
        self.run_details_tabs = QTabWidget(self.run_details_panel)
        self.run_details_tabs.addTab(self.details_page, tr("Details"))
        self.run_details_tabs.addTab(self.result_page, tr("Result"))
        run_details_layout.addWidget(self.run_details_tabs)
        self.run_details_panel.setMaximumHeight(280)
        self.run_details_panel.hide()

        run_graph_controls = QHBoxLayout()
        self.run_details_toggle_button = QPushButton(tr("Show run details"), self.run_page)
        self.run_details_toggle_button.setObjectName("v2WorkflowRunDetailsToggle")
        self.run_details_toggle_button.setCheckable(True)
        self.run_details_toggle_button.setAccessibleName(tr("Show run details"))
        self.run_details_toggle_button.toggled.connect(self.set_run_details_expanded)
        self._bind_view_toggle(
            self.command_surface.command_actions["show_run_details"], self.run_details_toggle_button
        )
        self.run_details_toggle_button.hide()
        run_graph_controls.addStretch(1)
        run_graph_controls.addWidget(self.run_details_toggle_button)
        self.graph_tabs.currentChanged.connect(self._run_view_changed)
        run_layout.addLayout(run_graph_controls)
        self.debug_splitter = QSplitter(Qt.Orientation.Horizontal, self.run_page)
        self.debug_splitter.setChildrenCollapsible(False)
        self.debug_splitter.addWidget(self.graph_tabs)
        self.debug_tabs = QTabWidget(self.debug_splitter)
        self.debug_panel = WorkflowDebugPanel(self.debug_tabs)
        self.run_debug_panel = WorkflowRunDebugPanel(self.debug_tabs)
        self.debug_tabs.addTab(self.debug_panel, tr("Debug data"))
        self.debug_tabs.addTab(self.run_debug_panel, tr("Run controls"))
        self.debug_splitter.addWidget(self.debug_tabs)
        self.debug_splitter.setStretchFactor(0, 3)
        self.debug_splitter.setStretchFactor(1, 2)
        self.debug_splitter.setSizes([640, 400])
        self.debug_tabs.hide()
        self.debug_button.toggled.connect(self._debug_panel_toggled)
        self.debug_tabs.currentChanged.connect(self._debug_tab_changed)
        self.run_debug_panel.debug_markers_changed.connect(self.graph_v2_widget.set_debug_markers)
        self.graph_v2_widget.debug_selection_changed.connect(self._debug_selected)
        self.graph_widget.node_selected.connect(
            lambda pointer: self._debug_selected(None, pointer, None)
        )
        run_layout.addWidget(self.debug_splitter, 1)
        run_layout.addWidget(self.run_details_panel)
        self.subpage_stack.addWidget(self.run_page)
        self.set_subpage(DEFINITIONS_SUBPAGE)
        self.clear_detail()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._layout_run_header(compact=self.width() < 520)
        self._sync_common_toolbar_visibility()

    @property
    def selected_workflow_id(self) -> str | None:
        return self._selected_workflow_id

    def _sync_common_toolbar_visibility(self) -> None:
        self.command_surface.toolbar.setVisible(
            self._subpage == DEFINITIONS_SUBPAGE or self.width() >= 520
        )

    def _layout_run_header(self, *, compact: bool) -> None:
        if compact == self._run_header_compact:
            return
        self._run_header_compact = compact
        while self._run_header_layout.count():
            self._run_header_layout.takeAt(0)
        for column in range(6):
            self._run_header_layout.setColumnStretch(column, 0)
        if compact:
            for row, (title, value) in enumerate(self._run_header_fields):
                self._run_header_layout.addWidget(title, row, 0)
                self._run_header_layout.addWidget(value, row, 1)
            self._run_header_layout.addWidget(self._definition_title, 3, 0)
            self._run_header_layout.addWidget(self.definition_identity_label, 3, 1)
            self._run_header_layout.setColumnStretch(1, 1)
            return
        for column, (title, value) in enumerate(self._run_header_fields):
            self._run_header_layout.addWidget(title, 0, column * 2)
            self._run_header_layout.addWidget(value, 0, column * 2 + 1)
            self._run_header_layout.setColumnStretch(column * 2 + 1, 1)
        self._run_header_layout.addWidget(self._definition_title, 1, 0)
        self._run_header_layout.addWidget(self.definition_identity_label, 1, 1, 1, 5)

    def set_definitions_editor(self, editor: QWidget) -> None:
        if getattr(self, "_definitions_editor", None) is editor:
            return
        self._definitions_editor = editor
        replaced_widget = self.definitions_splitter.replaceWidget(0, editor)
        if replaced_widget is not None:
            replaced_widget.deleteLater()
        self._connect_editor_command_surface(editor)
        self._sync_navigation_mode_actions()
        self.command_state_changed.emit()

    def _bind_view_toggle(self, action: object, button: QPushButton) -> None:
        toggled = getattr(action, "toggled", None)
        set_checked = getattr(action, "setChecked", None)
        if toggled is not None:
            toggled.connect(button.setChecked)
        if callable(set_checked):
            button.toggled.connect(set_checked)
        button.toggled.connect(lambda _checked=False: self.command_state_changed.emit())

    def _connect_editor_command_surface(self, editor: QWidget) -> None:
        actions = self.command_surface.command_actions
        presentation = getattr(editor, "v2_presentation", None)
        graph_widget = getattr(editor, "graph_widget", None)
        if presentation is not None:
            for action_name, attribute_name in (
                ("edit_graph", "graph_edit_toggle_button"),
                ("show_definition_details", "definition_details_toggle_button"),
            ):
                button = getattr(presentation, attribute_name, None)
                if isinstance(button, QPushButton):
                    self._bind_view_toggle(actions[action_name], button)
                    button.hide()
        if graph_widget is not None:
            for attribute_name in (
                "add_node_button",
                "layout_undo_button",
                "layout_redo_button",
            ):
                button = getattr(graph_widget, attribute_name, None)
                if isinstance(button, QWidget):
                    button.hide()
            self._hide_navigation_mode_buttons(graph_widget)
            graph_scene = getattr(graph_widget, "graph_scene", None)
            if graph_scene is not None:
                graph_scene.selectionChanged.connect(lambda: self.command_state_changed.emit())
            layout_state_changed = getattr(graph_widget, "layout_preview_state_changed", None)
            if layout_state_changed is not None:
                layout_state_changed.connect(self.command_state_changed.emit)
        for attribute_name in (
            "latest_button",
            "metadata_save_button",
            "reload_button",
            "validate_button",
            "create_button",
            "save_revision_button",
            "run_saved_revision_button",
        ):
            button = getattr(editor, attribute_name, None)
            if isinstance(button, QPushButton):
                button.hide()
        state_changed = getattr(editor, "command_state_changed", None)
        if state_changed is not None:
            state_changed.connect(self.command_state_changed.emit)

    @staticmethod
    def _hide_navigation_mode_buttons(widget: QWidget) -> None:
        toolbar = getattr(widget, "graph_navigation_toolbar", None)
        mode_buttons = getattr(toolbar, "mode_buttons", None)
        if isinstance(mode_buttons, dict):
            for button in mode_buttons.values():
                if isinstance(button, QWidget):
                    button.hide()

    def active_navigation_toolbar(self) -> object | None:
        if self._subpage == RUN_HISTORY_SUBPAGE:
            graph_widget = self.graph_stack.currentWidget()
            if graph_widget is self.graph_v2_widget:
                graph_widget = self.graph_v2_widget.graph_widget
            return getattr(graph_widget, "graph_navigation_toolbar", None)
        editor = getattr(self, "_definitions_editor", None)
        graph_widget = getattr(editor, "graph_widget", None)
        return getattr(graph_widget, "graph_navigation_toolbar", None)

    def set_navigation_mode(self, mode: str) -> None:
        if mode not in {"select", "hand", "scroll"}:
            return
        toolbars = [self.active_navigation_toolbar()]
        if self._subpage == RUN_HISTORY_SUBPAGE:
            toolbars.extend(
                (
                    getattr(self.graph_widget, "graph_navigation_toolbar", None),
                    getattr(self.graph_v2_widget.graph_widget, "graph_navigation_toolbar", None),
                )
            )
        for toolbar in toolbars:
            set_mode = getattr(toolbar, "set_navigation_mode", None)
            if callable(set_mode):
                set_mode(mode)
        self._sync_navigation_mode_actions()
        self.command_state_changed.emit()

    def _sync_navigation_mode_actions(self) -> None:
        toolbar = self.active_navigation_toolbar()
        view = getattr(toolbar, "view", None)
        mode = getattr(view, "navigation_mode", "select")
        for action_name, mode_name in (
            ("select_mode", "select"),
            ("pan_mode", "hand"),
            ("scroll_mode", "scroll"),
        ):
            self.command_surface.command_actions[action_name].setChecked(mode == mode_name)

    def set_history_panel_expanded(self, expanded: bool) -> None:
        if expanded == self._history_panel_expanded:
            return
        self._preserve_definition_graph_view()
        self._history_panel_expanded = expanded
        self.history_panel.setVisible(expanded)
        label = tr("Hide run history") if expanded else tr("Show run history")
        self.history_panel_toggle_button.setText(label)
        self.history_panel_toggle_button.setAccessibleName(label)
        self.command_state_changed.emit()

    def _preserve_definition_graph_view(self) -> None:
        editor = getattr(self, "_definitions_editor", None)
        graph_widget = getattr(editor, "graph_widget", None)
        preserve_view = getattr(graph_widget, "preserve_view_for_layout_change", None)
        if callable(preserve_view):
            preserve_view()

    def set_list_status(
        self,
        state: str,
        *,
        message: str | None = None,
        count: int | None = None,
        truncated: bool = False,
    ) -> None:
        if state == "loaded":
            self._history_has_snapshot = True
            displayed = tr("Showing {p0} loaded runs", p0=count or 0)
            if truncated:
                displayed = tr("Showing the newest 50 workflows")
        elif state == "empty":
            self._history_has_snapshot = True
            displayed = tr("No runs found.")
        elif state == "loading":
            displayed = (
                tr("Refreshing run history; previous results remain visible.")
                if self._history_has_snapshot
                else tr("Loading run history…")
            )
        elif state in {"stale", "unavailable"}:
            displayed = (
                tr("Showing previously loaded run history.")
                if self._history_has_snapshot
                else tr("Run history has not been loaded.")
                if state == "stale"
                else tr("Workflow connection is unavailable.")
            )
        elif state == "failed":
            displayed = (
                tr("Could not update run history; showing previous results.")
                if self._history_has_snapshot
                else tr("Could not load run history.")
            )
        else:
            displayed = tr("Run history has not been loaded.")
        self.history_status_label.setText(f"{displayed}\n{message}" if message else displayed)

    @property
    def unassigned_history_selected(self) -> bool:
        return self.history_scope_selector.currentData() is True

    def _history_scope_selected(self, _index: int) -> None:
        self.history_scope_changed.emit(self.unassigned_history_selected)

    def set_workflows(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        selected_workflow_id: str | None,
    ) -> WorkflowListUpdate:
        previous_rows = self._history_rows
        current = {
            workflow_id: dict(row)
            for row in rows
            if isinstance((workflow_id := row.get("workflow_id")), str)
        }
        self._history_rows = current
        if selected_workflow_id is not None:
            self._selected_workflow_id = selected_workflow_id
        selected = self._selected_workflow_id
        previous_scroll = self.workflow_list.verticalScrollBar().value()
        blocker = QSignalBlocker(self.workflow_list)
        self.workflow_list.clear()
        selected_item: QTreeWidgetItem | None = None
        for _workflow_id, row in current.items():
            formatted = _format_workflow_row(row)
            if formatted is None:
                continue
            safe_id, _summary = formatted
            status = workflow_run_status_presentation(
                row.get("status"),
                row.get("business_status"),
                verified=row.get("status_verified") is not False,
            )
            item = QTreeWidgetItem(
                [
                    _short_id(safe_id),
                    status.label,
                    _display_identifier(row.get("updated_at")),
                ]
            )
            item.setData(0, Qt.ItemDataRole.UserRole, safe_id)
            item.setData(1, Qt.ItemDataRole.UserRole + 1, status.state)
            item.setForeground(1, QBrush(workflow_status_color(status, self)))
            item.setToolTip(0, safe_id)
            item.setToolTip(1, status.tooltip)
            item.setToolTip(2, item.text(2))
            self.workflow_list.addTopLevelItem(item)
            if selected == safe_id:
                selected_item = item
        if selected_item is not None:
            self.workflow_list.setCurrentItem(selected_item)
            selected_item.setSelected(True)
        else:
            self.workflow_list.setCurrentIndex(QModelIndex())
            self.workflow_list.clearSelection()
        self.workflow_list.verticalScrollBar().setValue(previous_scroll)
        del blocker
        self._history_has_snapshot = True
        selected_row_changed = (
            selected is not None
            and selected in current
            and current.get(selected) != previous_rows.get(selected)
        )
        return WorkflowListUpdate(selected, selected_row_changed)

    def _on_history_item_changed(
        self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None
    ) -> None:
        workflow_id = current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None
        if not isinstance(workflow_id, str):
            self.selection_cleared.emit()
            return
        if workflow_id == self._selected_workflow_id:
            return
        self._selected_workflow_id = workflow_id
        self.workflow_selected.emit(workflow_id)
        self.set_subpage(RUN_HISTORY_SUBPAGE)

    def _on_history_item_double_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        workflow_id = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(workflow_id, str):
            return
        if workflow_id != self._selected_workflow_id:
            self._selected_workflow_id = workflow_id
            self.workflow_selected.emit(workflow_id)
        self.set_subpage(RUN_HISTORY_SUBPAGE)

    def set_subpage(self, subpage: str) -> None:
        resolved = RUN_HISTORY_SUBPAGE if subpage == RUN_HISTORY_SUBPAGE else DEFINITIONS_SUBPAGE
        if resolved == self._subpage:
            return
        self._subpage = resolved
        self.subpage_stack.setCurrentIndex(1 if self._subpage == RUN_HISTORY_SUBPAGE else 0)
        self._sync_common_toolbar_visibility()
        self._sync_navigation_mode_actions()
        self.run_debug_panel.activate(
            self.debug_button.isChecked()
            and resolved == RUN_HISTORY_SUBPAGE
            and self.debug_tabs.currentWidget() is self.run_debug_panel
        )
        self.subpage_changed.emit(resolved)
        self.command_state_changed.emit()

    def set_history_scope(
        self, unassigned: bool, *, selected_revision_available: bool = False
    ) -> None:
        self.history_scope_selector.setEnabled(selected_revision_available)
        target_index = 1 if unassigned else 0
        if not selected_revision_available:
            target_index = 1
        if self.history_scope_selector.currentIndex() == target_index:
            return
        blocker = QSignalBlocker(self.history_scope_selector)
        self.history_scope_selector.setCurrentIndex(target_index)
        del blocker

    def set_run_details_expanded(self, expanded: bool) -> None:
        self.run_details_panel.setVisible(expanded)
        label = tr("Hide run details") if expanded else tr("Show run details")
        self.run_details_toggle_button.setText(label)
        self.run_details_toggle_button.setAccessibleName(label)
        self.command_state_changed.emit()

    @property
    def graph_tab_active(self) -> bool:
        return self._graph_tab_active

    def show_execution_schema(self, version: int) -> None:
        self.graph_stack.setCurrentIndex(1 if version == 2 else 0)
        self._sync_navigation_mode_actions()
        self.command_state_changed.emit()

    def _run_view_changed(self, index: int) -> None:
        active = index == 0
        if active == self._graph_tab_active:
            return
        self._graph_tab_active = active
        self.graph_visibility_changed.emit(active)

    def _debug_selected(
        self, execution: str | None, pointer: str | None, vector: tuple[int, ...] | None
    ) -> None:
        self._debug_filter = (execution, pointer, vector)
        self.debug_panel.select(self._selected_workflow_id, self._debug_run_id, *self._debug_filter)
        child_execution = None
        if execution is not None and self.graph_v2_widget.is_child_execution(execution):
            child_execution = execution
        elif self.graph_v2_widget.selected_scope_is_child:
            scope = self.graph_v2_widget.selected_scope_identity
            child_execution = scope.execution_id if scope is not None else None
        self.run_debug_panel.select(self._debug_run_id, child_execution, pointer)

    def _debug_panel_toggled(self, active: bool) -> None:
        self.debug_tabs.setVisible(active)
        self.debug_panel.activate(active and self.debug_tabs.currentWidget() is self.debug_panel)
        self.run_debug_panel.activate(
            active and self.debug_tabs.currentWidget() is self.run_debug_panel
        )

    def _debug_tab_changed(self, _index: int) -> None:
        active = self.debug_button.isChecked()
        self.debug_panel.activate(active and self.debug_tabs.currentWidget() is self.debug_panel)
        self.run_debug_panel.activate(
            active and self.debug_tabs.currentWidget() is self.run_debug_panel
        )

    def set_selected_workflow_id(self, workflow_id: str | None) -> None:
        if workflow_id == self._selected_workflow_id:
            return
        self._selected_workflow_id = workflow_id
        self._debug_run_id = None
        self._debug_selected(None, None, None)
        self.workflow_id_label.setText(_display_identifier(workflow_id))
        self.workflow_id_label.setToolTip(self.workflow_id_label.text())
        status = workflow_run_status_presentation(None)
        self.status_value_label.setText(status.label)
        self.status_value_label.setToolTip(status.tooltip)
        apply_workflow_status_label(self.status_value_label, status)
        if workflow_id is None:
            self.run_id_label.clear()
            self.set_graph_status("empty")
        else:
            self.run_id_label.clear()
            self.definition_identity_label.setText(tr("Pinned definition: not available"))
            self.set_graph_status("unloaded")

    def set_graph_identity(self, snapshot: WorkflowGraphSnapshot | None) -> None:
        if snapshot is not None:
            self._debug_run_id = snapshot.run_id
            self._debug_selected(*self._debug_filter)
        if (
            snapshot is None
            or snapshot.definition_id is None
            or snapshot.definition_revision is None
        ):
            self.definition_identity_label.setText(tr("Pinned definition: not available"))
        else:
            self.definition_identity_label.setText(
                tr("Pinned definition: {definition_id} revision {revision}").format(
                    definition_id=snapshot.definition_id,
                    revision=snapshot.definition_revision,
                )
            )
        self.definition_identity_label.setToolTip(self.definition_identity_label.text())

    def set_graph_status(self, state: str, message: str | None = None) -> None:
        if state == "loading":
            displayed = tr("Loading execution graph…")
        elif state == "refreshing":
            displayed = tr("Refreshing execution graph; previous graph remains visible.")
        elif state == "success":
            displayed = tr("Execution graph loaded.")
        elif state == "stale":
            displayed = tr("Showing the previous execution graph; it may be stale.")
        elif state == "failed":
            displayed = message or tr("Could not load the execution graph.")
        elif state == "unsupported":
            displayed = tr("This execution graph schema is unsupported.")
        elif state == "empty":
            displayed = tr("Select a run to view its execution graph.")
        else:
            state = "not_loaded"
            displayed = tr("Execution graph has not been loaded.")
        if message and state not in {"failed", "unsupported"}:
            displayed = f"{displayed}\n{message}"
        self.graph_status_label.setProperty("state", state)
        self.graph_status_label.setText(displayed)

    def set_message(self, message: str) -> None:
        self.message_label.setText(message)
        self.message_label.setVisible(bool(message))

    def set_error_classification(self, code: str) -> None:
        self.set_message(workflow_error_message(code))

    def clear_detail(self) -> None:
        self._detail_snapshot_loaded = False
        self._read_errors["detail"] = None
        self._render_read_status("detail", "not_loaded")
        self.workflow_id_label.setText(_display_identifier(self._selected_workflow_id))
        self.workflow_id_label.setToolTip(self.workflow_id_label.text())
        self.status_value_label.setText(tr("Unknown"))
        status = workflow_run_status_presentation(None)
        self.status_value_label.setToolTip(status.tooltip)
        apply_workflow_status_label(self.status_value_label, status)
        self.run_id_label.clear()
        self._source_workflow_id = None
        self.open_source_run_button.hide()
        self.detail_text.clear()
        self.detail_text.setPlaceholderText(tr("Select a run to see its details."))

    def set_detail(self, detail: WorkflowDetailSnapshot) -> None:
        self._detail_snapshot_loaded = True
        self._selected_workflow_id = detail.workflow_id
        if isinstance(detail.run_id, str) and self._debug_run_id != detail.run_id:
            self._debug_run_id = detail.run_id
            self._debug_selected(None, None, None)
        self.workflow_id_label.setText(_display_identifier(detail.workflow_id))
        self.workflow_id_label.setToolTip(self.workflow_id_label.text())
        status = workflow_run_status_presentation(detail.status, detail.business_status)
        self.status_value_label.setText(status.label)
        self.status_value_label.setToolTip(status.tooltip)
        apply_workflow_status_label(self.status_value_label, status)
        self.run_id_label.setText(_display_job_identifier(detail.run_id))
        self.run_id_label.setToolTip(self.run_id_label.text())
        self.detail_text.setPlainText("\n".join(_detail_lines(detail)))
        source_workflow_id = detail.derived_source_workflow_id
        self._source_workflow_id = (
            source_workflow_id if isinstance(source_workflow_id, str) else None
        )
        self.open_source_run_button.setVisible(self._source_workflow_id is not None)

    def _open_source_run(self) -> None:
        if self._source_workflow_id is None:
            return
        self.set_subpage(RUN_HISTORY_SUBPAGE)
        self.source_run_open_requested.emit(self._source_workflow_id)

    def clear_result(self) -> None:
        self._result_snapshot_loaded = False
        self._read_errors["result"] = None
        self._render_read_status("result", "not_loaded")
        self.result_view.clear()

    def set_result(self, payload: object) -> None:
        self._result_snapshot_loaded = True
        safe_payload = _redact_result(payload)
        final_text = _extract_final_text(payload)
        document = {"result": safe_payload}
        if final_text is not None:
            document["final_text"] = str(_redact_result(final_text))
        self.result_view.setPlainText(json.dumps(document, ensure_ascii=False, indent=2))

    def set_read_status(self, kind: str, state: str, *, message: str | None = None) -> None:
        if kind not in self._read_errors:
            return
        if state == "failed":
            self._read_errors[kind] = message or tr("Request failed.")
        elif state == "success":
            self._read_errors[kind] = None
        self._render_read_status(kind, state, message=message)

    def _render_read_status(self, kind: str, state: str, *, message: str | None = None) -> None:
        has_snapshot = (
            self._detail_snapshot_loaded if kind == "detail" else self._result_snapshot_loaded
        )
        label = self.detail_status_label if kind == "detail" else self.result_status_label
        if state == "loading":
            base = (
                tr("Refreshing details; showing previous values.")
                if kind == "detail" and has_snapshot
                else tr("Loading details…")
                if kind == "detail"
                else tr("Refreshing result; showing previous value.")
                if has_snapshot
                else tr("Loading result…")
            )
        elif state == "success":
            base = tr("Details loaded.") if kind == "detail" else tr("Result loaded.")
        elif state == "failed":
            base = (
                tr("Could not refresh details; showing previous values.")
                if kind == "detail" and has_snapshot
                else tr("Could not load details.")
                if kind == "detail"
                else tr("Could not refresh result; showing previous value.")
                if has_snapshot
                else tr("Could not load result.")
            )
        elif state == "stale" and has_snapshot:
            base = (
                tr("Showing previous details; may be stale.")
                if kind == "detail"
                else tr("Showing previous result; may be stale.")
            )
        elif state == "not_loaded":
            base = tr("Details not loaded.") if kind == "detail" else tr("Result not loaded.")
        else:
            base = tr("Details not loaded.") if kind == "detail" else tr("Result not loaded.")
            state = "not_loaded"
        details = [base]
        error = self._read_errors[kind]
        if error and state != "failed":
            details.append(tr("Previous read error: {p0}", p0=error))
        if message:
            details.append(message)
        label.setProperty("state", state)
        label.setText("\n".join(details))


def _short_id(value: str) -> str:
    return value if len(value) <= 20 else f"{value[:10]}…{value[-8:]}"


def _selectable_label(parent: QWidget) -> QLabel:
    label = QLabel(parent)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(True)
    return label


def _detail_lines(detail: WorkflowDetailSnapshot) -> list[str]:
    business_status = detail.business_status
    if business_status is None or (
        isinstance(business_status, str) and not business_status.strip()
    ):
        business_status_line = tr("Business status: not set")
    elif isinstance(business_status, str):
        business_status_line = tr(
            "Business status: {p0}", p0=tr(_display_identifier(business_status.strip().upper()))
        )
    else:
        business_status_line = tr("Business status: {p0}", p0=tr("Unknown"))
    lines = [
        business_status_line,
        tr("Created: {p0}", p0=_display_identifier(detail.created_at)),
        tr("Updated: {p0}", p0=_display_identifier(detail.updated_at)),
        tr("Worker state: {p0}", p0=_safe_state(detail.worker_state)),
        tr(
            "Terminal: {p0}",
            p0=(
                tr("Yes")
                if detail.terminal is True
                else tr("No")
                if detail.terminal is False
                else tr("Unknown")
            ),
        ),
        tr("Job ID: {p0}", p0=_display_job_identifier(detail.job_id)),
        tr("Thread ID: {p0}", p0=_display_job_identifier(detail.thread_id)),
    ]
    if isinstance(detail.derived_source_run_id, str):
        lines.extend(
            (
                tr("Derived mode: {p0}", p0=_display_identifier(detail.derived_mode)),
                tr(
                    "Source run: {p0}",
                    p0=_display_job_identifier(detail.derived_source_run_id),
                ),
                tr("Plan digest: {p0}", p0=_display_identifier(detail.derived_plan_digest)),
            )
        )
    if detail.max_live_codex_jobs is not None:
        lines.append(tr("Maximum live Codex jobs: {p0}", p0=detail.max_live_codex_jobs))
    lines.extend(
        _codex_job_list_item(index, job.view_mapping())
        for index, job in enumerate(detail.jobs, start=1)
    )
    return lines
