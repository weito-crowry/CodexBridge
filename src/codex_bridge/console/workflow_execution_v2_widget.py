"""Read-only Qt view for the bounded Workflow execution projection schema 2."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Mapping
from typing import Literal

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontMetrics, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr
from .workflow_execution_projection import (
    DefinitionStaticGraph,
    ExecutionEvent,
    ExecutionEventPage,
    ExecutionIdentity,
    ExecutionLayoutPin,
    ExecutionLayoutRequestIdentity,
    ExecutionScope,
    NodeOccurrence,
    WorkflowDiagnostic,
    WorkflowExecutionSnapshot,
    normalize_definition_graph,
    normalize_execution_events_page,
    normalize_execution_snapshot,
    project_static_loop_edges,
)
from .workflow_graph_layout import WorkflowLayoutSnapshot, parse_workflow_layout_snapshot
from .workflow_graph_widget import WorkflowExecutionGraphWidget, _safe_text

_MAX_CACHED_EVENTS = 500
_MAX_CACHED_EVENT_TEXT_BYTES = 192 * 1024
_EVENT_TEXT_BYTES = 512
_MAX_CACHED_LAYOUTS = 32


class _ElidedWorkflowLabel(QLabel):
    """Keep dense execution metadata one line while exposing its full text."""

    def __init__(
        self,
        text: str,
        parent: QWidget,
        *,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideMiddle,
    ) -> None:
        super().__init__(parent)
        self._full_text = ""
        self._compact_text: str | None = None
        self._compact = False
        self._use_compact_text = False
        self._elide_mode = elide_mode
        self.setWordWrap(True)
        self.set_full_text(text)

    @property
    def full_text(self) -> str:
        return self._full_text

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self.setAccessibleDescription(text)
        self._update_elided_text()

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        self.setWordWrap(not compact)
        self._update_elided_text()

    def set_compact_text(self, text: str) -> None:
        self._compact_text = text
        self._update_elided_text()

    def use_compact_text(self, use_compact_text: bool) -> None:
        self._use_compact_text = use_compact_text
        self._update_elided_text()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_elided_text()

    def _update_elided_text(self) -> None:
        width = self.contentsRect().width()
        source = (
            self._compact_text
            if self._use_compact_text and self._compact_text is not None
            else self._full_text
        )
        display = (
            source
            if not self._compact or width < 1 or not self.isVisible()
            else (QFontMetrics(self.font()).elidedText(source, self._elide_mode, width))
        )
        QLabel.setText(self, display)


class WorkflowExecutionV2Widget(QWidget):
    """Bounded, read-only run/scope/attempt/iteration execution explorer."""

    child_graph_requested = Signal(str, int)
    refresh_events_requested = Signal()
    scope_changed = Signal(object)
    debug_selection_changed = Signal(object, object, object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        presentation_mode: Literal["v1", "v2"] = "v1",
    ) -> None:
        super().__init__(parent)
        self._v2_presentation = presentation_mode == "v2"
        self._workflow_id: str | None = None
        self._snapshot: WorkflowExecutionSnapshot | None = None
        self._details_expanded = False
        self._events: OrderedDict[int, ExecutionEvent] = OrderedDict()
        self._compact_metadata_enabled = False
        self._metadata_labels: tuple[_ElidedWorkflowLabel, ...] = ()
        self._event_cursor = 0
        self._event_latest = 0
        self._event_bytes = 0
        self._older_event_count = 0
        self._event_has_more = False
        self._retry_pending = False
        self._reset_required = False
        self._selected_execution_id: str | None = None
        self._selected_attempt_id: str | None = None
        self._selected_vector: tuple[int, ...] | None = None
        self._selected_node_pointer: str | None = None
        self._selected_occurrence_identity: tuple[object, ...] | None = None
        self._child_graphs: OrderedDict[tuple[str, int], DefinitionStaticGraph | None] = (
            OrderedDict()
        )
        self._root_graphs: OrderedDict[tuple[str, int], DefinitionStaticGraph | None] = (
            OrderedDict()
        )
        self._child_graph_pending: tuple[str, int] | None = None
        self._current_graph_identity: tuple[str, int] | None = None
        self._flow_directions: dict[str, str] = {}
        self._debug_overlay_run_id: str | None = None
        self._debug_overlay_execution_id: str | None = None
        self._debug_overlay_breakpoints: tuple[str, ...] = ()
        self._debug_overlay_paused_pointer: str | None = None
        self._execution_layouts: OrderedDict[
            ExecutionLayoutRequestIdentity, WorkflowLayoutSnapshot
        ] = OrderedDict()

        root = QVBoxLayout(self)
        metadata = QHBoxLayout()
        self.status_label = _ElidedWorkflowLabel(tr("Authoritative run status: unknown"), self)
        self.pinned_revision_label = _ElidedWorkflowLabel(
            tr("Pinned definition: not available"), self
        )
        self.coverage_label = _ElidedWorkflowLabel(
            tr("Execution coverage: unavailable"),
            self,
            elide_mode=Qt.TextElideMode.ElideRight,
        )
        self.freshness_label = _ElidedWorkflowLabel(tr("Execution graph is current"), self)
        self._metadata_labels = (
            self.status_label,
            self.pinned_revision_label,
            self.coverage_label,
            self.freshness_label,
        )
        self._metadata_layout = metadata
        metadata.addWidget(self.status_label, 1)
        metadata.addWidget(self.pinned_revision_label, 1)
        metadata.addWidget(self.coverage_label, 2)
        metadata.addWidget(self.freshness_label, 1)
        self.details_toggle_button = QPushButton(tr("Show graph evidence"), self)
        self.details_toggle_button.setObjectName("workflowExecutionDetailsToggle")
        self.details_toggle_button.setCheckable(True)
        self.details_toggle_button.setAccessibleName(tr("Show graph evidence"))
        self.details_toggle_button.setToolTip(tr("Show graph evidence"))
        self.details_toggle_button.toggled.connect(self.set_details_expanded)
        self.details_toggle_button.setVisible(self._v2_presentation)
        metadata.addWidget(self.details_toggle_button)
        root.addLayout(metadata)

        legend = QLabel(
            tr(
                "Observed colors: unknown gray · started blue · completed green · "
                "failed red · controlled purple · mixed orange. "
                "Observations are not durable node status."
            ),
            self,
        )
        self._legend = legend
        legend.setWordWrap(True)
        root.addWidget(legend)

        main = QSplitter(Qt.Orientation.Horizontal, self)
        main.setObjectName("workflowExecutionScopeSplitter")
        self.scope_tree = QTreeWidget(main)
        self.scope_tree.setHeaderLabels([tr("Execution scopes")])
        self.scope_tree.setMinimumWidth(150)
        self.scope_tree.setMaximumWidth(330)
        self.scope_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.scope_tree.itemSelectionChanged.connect(self._scope_selection_changed)
        main.addWidget(self.scope_tree)

        content = QSplitter(Qt.Orientation.Vertical, main)
        content.setObjectName("workflowExecutionInspectorSplitter")
        self.graph_widget = WorkflowExecutionGraphWidget(content)
        self.graph_widget.set_compact_view(True)
        self.graph_widget.node_selected.connect(self._graph_node_selected)
        content.addWidget(self.graph_widget)

        self.detail_tabs = QTabWidget(content)
        self.detail_tabs.setObjectName("workflowExecutionDetails")
        self.detail_tabs.setMinimumHeight(80)
        details = QWidget(self.detail_tabs)
        details_layout = QVBoxLayout(details)
        selectors = QHBoxLayout()
        self.attempt_selector = QComboBox(details)
        self.attempt_selector.setToolTip(tr("Choose the execution observation attempt"))
        self.iteration_selector = QComboBox(details)
        self.iteration_selector.setToolTip(tr("Choose an observed iteration vector"))
        selectors.addWidget(self.attempt_selector, 1)
        selectors.addWidget(self.iteration_selector, 1)
        details_layout.addLayout(selectors)
        self.occurrence_table = QTableWidget(0, 8, details)
        self.occurrence_table.setHorizontalHeaderLabels(
            [
                tr("Execution ID"),
                tr("Node pointer"),
                tr("Iteration vector"),
                tr("Task ordinal"),
                tr("Observation"),
                tr("Event IDs"),
                tr("Observed at"),
                tr("Failure / control"),
            ]
        )
        self.occurrence_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.occurrence_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.occurrence_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.occurrence_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.occurrence_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        for column in range(2, 8):
            self.occurrence_table.horizontalHeader().setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents
            )
        self.occurrence_table.itemSelectionChanged.connect(self._occurrence_selection_changed)
        details_layout.addWidget(self.occurrence_table, 1)
        self.detail_tabs.addTab(details, tr("Node occurrences"))

        self.evidence_list = QListWidget(self.detail_tabs)
        self.evidence_list.setWordWrap(True)
        self.detail_tabs.addTab(self.evidence_list, tr("Agent and checkpoint evidence"))

        self.diagnostics_list = QListWidget(self.detail_tabs)
        self.diagnostics_list.setWordWrap(True)
        self.diagnostics_list.itemClicked.connect(self._diagnostic_selected)
        if self._v2_presentation:
            self.detail_tabs.addTab(self.diagnostics_list, tr("Failure diagnostics"))

        events_page = QWidget(self.detail_tabs)
        events_layout = QVBoxLayout(events_page)
        event_controls = QHBoxLayout()
        self.event_cursor_label = QLabel(tr("Event cursor: 0"), events_page)
        self.refresh_events_button = QPushButton(tr("Reload events from start"), events_page)
        self.refresh_events_button.clicked.connect(self._request_event_reload)
        event_controls.addWidget(self.event_cursor_label, 1)
        event_controls.addWidget(self.refresh_events_button)
        events_layout.addLayout(event_controls)
        self.event_list = QListWidget(events_page)
        self.event_list.setWordWrap(True)
        events_layout.addWidget(self.event_list, 1)
        self.detail_tabs.addTab(events_page, tr("Execution event history"))
        content.addWidget(self.detail_tabs)
        content.setStretchFactor(0, 3)
        if self._v2_presentation:
            content.setStretchFactor(1, 1)
            content.setSizes([480, 160])
            self.detail_tabs.hide()
        else:
            content.setStretchFactor(1, 2)
            content.setSizes([400, 180])
        main.addWidget(content)
        main.setStretchFactor(0, 1)
        main.setStretchFactor(1, 4)
        root.addWidget(main, 1)

        self.attempt_selector.currentIndexChanged.connect(self._filters_changed)
        self.iteration_selector.currentIndexChanged.connect(self._filters_changed)

    def set_details_expanded(self, expanded: bool) -> None:
        """Show the existing execution inspection tabs without resetting selection."""
        if not self._v2_presentation:
            return
        self._details_expanded = expanded
        self.detail_tabs.setVisible(expanded)
        self._update_details_toggle_label(self._is_narrow_metadata_layout())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_metadata_density()

    def set_compact_metadata(self, compact: bool) -> None:
        self._compact_metadata_enabled = compact
        self._update_metadata_density()

    def _update_metadata_density(self) -> None:
        compact = self._compact_metadata_enabled
        narrow = self._is_narrow_metadata_layout()
        child_selected = self.selected_scope_is_child
        self._legend.setVisible(not compact or self.height() >= 400)
        self.graph_widget.setToolTip(self._legend.text() if self._legend.isHidden() else "")
        for label in self._metadata_labels:
            label.set_compact(compact)
            label.use_compact_text(narrow)
        self.status_label.setVisible(not narrow)
        self.pinned_revision_label.setVisible(not narrow or child_selected)
        self.coverage_label.setVisible(True)
        self.coverage_label.setMinimumWidth(
            self.coverage_label.fontMetrics().horizontalAdvance(
                tr("Cov: {coverage}").format(
                    coverage=self._snapshot.execution_coverage
                    if self._snapshot
                    else tr("unavailable")
                )
            )
            + 2
            if narrow
            else 0
        )
        self.freshness_label.setVisible(not narrow)
        self._metadata_layout.setStretch(0, 0 if narrow else 1)
        self._metadata_layout.setStretch(
            1, 1 if narrow and child_selected else (0 if narrow else 1)
        )
        self._metadata_layout.setStretch(2, 3 if narrow else 2)
        self._metadata_layout.setStretch(3, 0 if narrow else 1)
        self._update_details_toggle_label(narrow)

    def _is_narrow_metadata_layout(self) -> bool:
        return self._compact_metadata_enabled and self.width() < 520

    def _update_details_toggle_label(self, narrow: bool) -> None:
        accessible_label = (
            tr("Hide graph evidence") if self._details_expanded else tr("Show graph evidence")
        )
        self.details_toggle_button.setText(tr("Details") if narrow else accessible_label)
        self.details_toggle_button.setAccessibleName(accessible_label)
        self.details_toggle_button.setToolTip(accessible_label)

    @property
    def snapshot(self) -> WorkflowExecutionSnapshot | None:
        return self._snapshot

    @property
    def event_cursor(self) -> int:
        return self._event_cursor

    @property
    def event_latest_id(self) -> int:
        return self._event_latest

    @property
    def event_has_more(self) -> bool:
        return self._event_has_more

    @property
    def retry_pending(self) -> bool:
        return self._retry_pending

    @property
    def reset_required(self) -> bool:
        return self._reset_required

    def set_snapshot(self, workflow_id: str, payload: object) -> bool:
        snapshot = normalize_execution_snapshot(workflow_id, payload)
        if snapshot is None:
            self.set_error(tr("Execution graph response was invalid; previous view is retained."))
            return False
        changed_run = self._snapshot is None or self._snapshot.run_id != snapshot.run_id
        prior_scope = self._selected_execution_id
        prior_attempt = self._selected_attempt_id
        prior_vector = self._selected_vector
        if changed_run:
            self._events.clear()
            self._event_cursor = 0
            self._event_latest = 0
            self._event_bytes = 0
            self._older_event_count = 0
            self._event_has_more = False
            self._retry_pending = False
            self._reset_required = False
            self._child_graphs.clear()
            self._root_graphs.clear()
            self._child_graph_pending = None
            self._current_graph_identity = None
        same_snapshot = (
            self._snapshot is not None
            and self._snapshot.run_id == snapshot.run_id
            and self._snapshot.snapshot_version == snapshot.snapshot_version
            and self._snapshot.scopes == snapshot.scopes
            and self._snapshot.attempts == snapshot.attempts
            and self._snapshot.occurrences == snapshot.occurrences
        )
        self._workflow_id = workflow_id
        self._snapshot = snapshot
        self._render_metadata()
        self._render_scope_tree(prior_scope)
        self._render_attempt_selector(prior_attempt)
        self._render_iteration_selector(prior_vector)
        if not same_snapshot or changed_run or self._current_graph_identity is None:
            self._render_selected_graph()
        else:
            self._update_observation_overlay()
        self._render_occurrences()
        self._render_event_list()
        self._render_evidence()
        self._render_diagnostics()
        return True

    def set_events(self, after_id: int, payload: object) -> ExecutionEventPage | None:
        snapshot = self._snapshot
        if snapshot is None:
            return None
        page = normalize_execution_events_page(snapshot, after_id, payload)
        if page is None:
            self.set_error(tr("Execution event response was invalid; cursor is unchanged."))
            return None
        if page.reset_required:
            retry_after = page.retry_after_id
            if retry_after is None:
                return None
            for event_id in tuple(self._events):
                if event_id > retry_after:
                    self._remove_event(event_id)
            self._event_cursor = retry_after
            self._reset_required = True
            self._retry_pending = True
            self._event_has_more = False
            self._event_latest = page.latest_event_id
            self._render_event_list()
            return page
        self._reset_required = False
        for event in page.events:
            if event.event_id <= self._event_cursor or event.event_id in self._events:
                continue
            self._events[event.event_id] = event
            self._event_bytes += min(_EVENT_TEXT_BYTES, len(_event_text(event).encode("utf-8")))
        self._event_cursor = page.next_after_id
        self._event_latest = page.latest_event_id
        self._event_has_more = page.has_more
        self._retry_pending = page.retry_pending
        while (
            len(self._events) > _MAX_CACHED_EVENTS
            or self._event_bytes > _MAX_CACHED_EVENT_TEXT_BYTES
        ):
            oldest = next(iter(self._events), None)
            if oldest is None:
                break
            self._remove_event(oldest)
            self._older_event_count += 1
        self._render_metadata()
        self._render_event_list()
        return page

    def set_child_graph(self, definition_id: str, revision: int, payload: object) -> bool:
        graph = normalize_definition_graph(definition_id, revision, payload)
        if graph is None:
            self.set_child_graph_unavailable(definition_id, revision)
            return False
        scope = self._selected_scope()
        if (
            scope is None
            or scope.kind != "child"
            or (
                scope.identity.definition_id,
                scope.identity.definition_revision,
            )
            != (definition_id, revision)
        ):
            return False
        self._child_graphs[(definition_id, revision)] = graph
        self._child_graphs.move_to_end((definition_id, revision))
        while len(self._child_graphs) > 16:
            self._child_graphs.popitem(last=False)
        self._child_graph_pending = None
        self._render_selected_graph()
        return True

    def set_root_graph(self, definition_id: str, revision: int, payload: object) -> bool:
        graph = normalize_definition_graph(definition_id, revision, payload)
        identity = self.root_graph_request_identity
        if graph is None or identity is None or identity[:2] != (definition_id, revision):
            return False
        key = (definition_id, revision)
        self._root_graphs[key] = graph
        self._root_graphs.move_to_end(key)
        while len(self._root_graphs) > 16:
            self._root_graphs.popitem(last=False)
        self._render_selected_graph()
        return True

    def set_root_graph_unavailable(self, definition_id: str, revision: int) -> None:
        identity = self.root_graph_request_identity
        if identity is None or identity[:2] != (definition_id, revision):
            return
        key = (definition_id, revision)
        self._root_graphs[key] = None
        self._root_graphs.move_to_end(key)
        while len(self._root_graphs) > 16:
            self._root_graphs.popitem(last=False)
        self._render_selected_graph()

    def has_root_graph(self, definition_id: str, revision: int) -> bool:
        key = (definition_id, revision)
        return key in self._root_graphs and self._root_graphs[key] is not None

    def is_root_graph_unavailable(self, definition_id: str, revision: int) -> bool:
        key = (definition_id, revision)
        return key in self._root_graphs and self._root_graphs[key] is None

    def clear_root_graph_unavailable_cache(self) -> None:
        for key in tuple(self._root_graphs):
            if self._root_graphs[key] is None:
                self._root_graphs.pop(key)

    def clear_root_graph_cache(self) -> None:
        self._root_graphs.clear()

    def set_child_graph_unavailable(self, definition_id: str, revision: int) -> None:
        self._child_graph_pending = None
        key = (definition_id, revision)
        self._child_graphs[key] = None
        self._child_graphs.move_to_end(key)
        while len(self._child_graphs) > 16:
            self._child_graphs.popitem(last=False)
        self._current_graph_identity = None
        self.pinned_revision_label.set_full_text(
            tr(
                "Pinned child definition {definition_id} revision {revision}; "
                "saved graph unavailable. Showing observed pointers."
            ).format(definition_id=definition_id, revision=revision)
        )
        self.pinned_revision_label.set_compact_text(f"r{revision}")
        self._render_selected_graph(force_pointer_fallback=True)

    def set_stale(self, message: str) -> None:
        self.freshness_label.set_full_text(
            tr("Execution graph is stale: {message}").format(message=message)
        )

    def set_error(self, message: str) -> None:
        self.set_stale(message)

    def clear_data(self) -> None:
        self._workflow_id = None
        self._snapshot = None
        self._events.clear()
        self._event_cursor = 0
        self._event_latest = 0
        self._event_bytes = 0
        self._older_event_count = 0
        self._event_has_more = False
        self._retry_pending = False
        self._reset_required = False
        self._selected_execution_id = None
        self._selected_attempt_id = None
        self._selected_vector = None
        self._selected_node_pointer = None
        self._selected_occurrence_identity = None
        self._child_graphs.clear()
        self._root_graphs.clear()
        self._child_graph_pending = None
        self._current_graph_identity = None
        self.scope_tree.clear()
        self.occurrence_table.setRowCount(0)
        self.evidence_list.clear()
        self.diagnostics_list.clear()
        self.event_list.clear()
        self.graph_widget.clear_data()
        self.status_label.set_full_text(tr("Authoritative run status: unknown"))
        self.status_label.set_compact_text(tr("unknown"))
        self.pinned_revision_label.set_full_text(tr("Pinned definition: not available"))
        self.pinned_revision_label.set_compact_text("")
        self.coverage_label.set_full_text(tr("Execution coverage: unavailable"))
        self.coverage_label.set_compact_text(
            tr("Cov: {coverage}").format(coverage=tr("unavailable"))
        )
        self.freshness_label.set_full_text(tr("Execution graph is current"))
        self._update_metadata_density()
        self.event_cursor_label.setText(tr("Event cursor: 0"))

    def reset_events(self) -> None:
        self._events.clear()
        self._event_cursor = 0
        self._event_latest = 0
        self._event_bytes = 0
        self._older_event_count = 0
        self._event_has_more = False
        self._retry_pending = False
        self._reset_required = False
        self._render_event_list()
        self.refresh_events_requested.emit()

    @property
    def selected_scope_identity(self) -> ExecutionIdentity | None:
        scope = self._selected_scope()
        return None if scope is None else scope.identity

    @property
    def selected_scope_is_child(self) -> bool:
        scope = self._selected_scope()
        return scope is not None and scope.kind == "child"

    def is_child_execution(self, execution_id: str) -> bool:
        snapshot = self._snapshot
        return snapshot is not None and any(
            scope.kind == "child" and scope.identity.execution_id == execution_id
            for scope in snapshot.scopes
        )

    def set_debug_markers(
        self,
        run_id: object,
        execution_id: object,
        breakpoint_pointers: object,
        paused_node_pointer: object,
    ) -> None:
        self._debug_overlay_run_id = run_id if isinstance(run_id, str) else None
        self._debug_overlay_execution_id = execution_id if isinstance(execution_id, str) else None
        if isinstance(breakpoint_pointers, (tuple, list, set, frozenset)):
            self._debug_overlay_breakpoints = tuple(
                value
                for value in breakpoint_pointers
                if isinstance(value, str) and len(value) <= 4096
            )
        else:
            self._debug_overlay_breakpoints = ()
        self._debug_overlay_paused_pointer = (
            paused_node_pointer
            if isinstance(paused_node_pointer, str) and len(paused_node_pointer) <= 4096
            else None
        )
        self._apply_debug_markers()

    def _apply_debug_markers(self) -> None:
        snapshot = self._snapshot
        scope = self._selected_scope()
        selected_execution_id = (
            scope.identity.execution_id if scope is not None and scope.kind == "child" else None
        )
        if (
            snapshot is None
            or self._debug_overlay_run_id != snapshot.run_id
            or self._debug_overlay_execution_id != selected_execution_id
        ):
            self.graph_widget.set_debug_markers((), None)
            return
        self.graph_widget.set_debug_markers(
            self._debug_overlay_breakpoints,
            self._debug_overlay_paused_pointer,
        )

    @property
    def root_graph_request_identity(self) -> tuple[str, int, str] | None:
        snapshot = self._snapshot
        if (
            snapshot is None
            or snapshot.root_definition_id is None
            or type(snapshot.root_definition_revision) is not int
            or snapshot.root_definition_revision < 1
            or not any(
                node.loop_mode in {"for", "while", "repeat-until"}
                or node.operation in {"do", "for", "while", "repeat-until"}
                for node in snapshot.nodes
            )
        ):
            return None
        scope = self._selected_scope()
        if scope is not None and (
            scope.kind != "root"
            or scope.identity.execution_id != snapshot.run_id
            or scope.identity.definition_id != snapshot.root_definition_id
            or scope.identity.definition_revision != snapshot.root_definition_revision
        ):
            return None
        return (
            snapshot.root_definition_id,
            snapshot.root_definition_revision,
            snapshot.run_id,
        )

    @property
    def layout_request_identity(self) -> ExecutionLayoutRequestIdentity | None:
        snapshot = self._snapshot
        if snapshot is None:
            return None
        scope = self._selected_scope()
        if scope is None:
            if (
                snapshot.root_definition_id is not None
                and type(snapshot.root_definition_revision) is int
                and snapshot.root_definition_revision >= 1
            ):
                root_scope = next((item for item in snapshot.scopes if item.kind == "root"), None)
                pin = None if root_scope is None else root_scope.layout_pin
                return _layout_request_identity(
                    snapshot.root_definition_id,
                    snapshot.root_definition_revision,
                    snapshot.run_id,
                    pin,
                )
            return None
        identity = scope.identity
        if scope.kind == "root":
            if (
                identity.execution_id == snapshot.run_id
                and identity.definition_id == snapshot.root_definition_id
                and identity.definition_revision == snapshot.root_definition_revision
                and snapshot.root_definition_id is not None
                and type(snapshot.root_definition_revision) is int
                and snapshot.root_definition_revision >= 1
            ):
                return _layout_request_identity(
                    identity.definition_id,
                    identity.definition_revision,
                    identity.execution_id,
                    scope.layout_pin,
                )
            return None
        graph_key = (identity.definition_id, identity.definition_revision)
        if self._child_graphs.get(graph_key) is None:
            return None
        return _layout_request_identity(
            identity.definition_id,
            identity.definition_revision,
            identity.execution_id,
            scope.layout_pin,
        )

    def set_execution_layout(
        self,
        identity: ExecutionLayoutRequestIdentity,
        layout_revision: int,
        payload: object,
    ) -> bool:
        if (
            not isinstance(identity, ExecutionLayoutRequestIdentity)
            or type(layout_revision) is not int
            or layout_revision < 0
            or (identity.source == "pinned" and layout_revision != identity.layout_revision)
        ):
            return False
        layout = parse_workflow_layout_snapshot(payload)
        if layout is None:
            return False
        self._execution_layouts[identity] = layout
        self._execution_layouts.move_to_end(identity)
        while len(self._execution_layouts) > _MAX_CACHED_LAYOUTS:
            self._execution_layouts.popitem(last=False)
        graph_key = (identity.definition_id, identity.definition_revision)
        if self._current_graph_identity == graph_key and self.layout_request_identity == identity:
            self.graph_widget.set_layout_baseline(graph_key, layout)
            self.graph_widget.set_layout_status(
                _legacy_layout_pin_status() if identity.source == "legacy_latest" else None
            )
        return True

    def set_execution_layout_unavailable(self, identity: ExecutionLayoutRequestIdentity) -> None:
        graph_key = (identity.definition_id, identity.definition_revision)
        if (
            self._current_graph_identity != graph_key
            or self.layout_request_identity != identity
            or identity in self._execution_layouts
        ):
            return
        status = {
            "pinned": tr("Pinned layout revision could not be loaded; automatic layout is shown."),
            "legacy_latest": tr(
                "The latest layout could not be loaded for this older execution; "
                "automatic layout is shown."
            ),
            "unavailable": tr(
                "Layout revision was unavailable when this execution started; "
                "automatic layout is shown."
            ),
        }[identity.source]
        self.graph_widget.set_layout_status(status)

    def has_child_graph(self, definition_id: str, revision: int) -> bool:
        key = (definition_id, revision)
        return key in self._child_graphs and self._child_graphs[key] is not None

    def is_child_graph_unavailable(self, definition_id: str, revision: int) -> bool:
        key = (definition_id, revision)
        return key in self._child_graphs and self._child_graphs[key] is None

    def clear_child_graph_unavailable_cache(self) -> None:
        for key in tuple(self._child_graphs):
            if self._child_graphs[key] is None:
                self._child_graphs.pop(key)

    def clear_child_graph_cache(self) -> None:
        self._child_graphs.clear()
        self._child_graph_pending = None

    def clear_child_graph_pending(self) -> None:
        self._child_graph_pending = None

    def _remove_event(self, event_id: int) -> None:
        event = self._events.pop(event_id, None)
        if event is not None:
            self._event_bytes = max(
                0,
                self._event_bytes - min(_EVENT_TEXT_BYTES, len(_event_text(event).encode("utf-8"))),
            )

    def _request_event_reload(self) -> None:
        self.reset_events()

    def _render_metadata(self) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            return
        self.status_label.set_full_text(
            tr("Authoritative run status: {status}").format(status=tr(snapshot.workflow_status))
        )
        self.status_label.set_compact_text(tr(snapshot.workflow_status))
        if snapshot.root_definition_id is None or snapshot.root_definition_revision is None:
            pinned = tr("Pinned definition: not available")
        else:
            pinned = tr("Pinned definition: {definition_id} revision {revision}").format(
                definition_id=snapshot.root_definition_id,
                revision=snapshot.root_definition_revision,
            )
        self.pinned_revision_label.set_full_text(pinned)
        self.pinned_revision_label.set_compact_text(
            ""
            if snapshot.root_definition_revision is None
            else f"r{snapshot.root_definition_revision}"
        )
        summary = snapshot.journal_summary
        reasons = ", ".join(tr(code) for code in summary.reason_codes) or tr(
            snapshot.execution_coverage_reason or "None"
        )
        counts = snapshot.record_counts
        omitted = sum(max(0, item.total - item.returned) for _name, item in counts)
        self.coverage_label.set_full_text(
            tr(
                "Execution coverage: {coverage} ({reason}); excluded {excluded}; omitted {omitted}"
            ).format(
                coverage=snapshot.execution_coverage,
                reason=reasons,
                excluded=summary.excluded_attempt_count + summary.excluded_event_count,
                omitted=omitted,
            )
        )
        self.coverage_label.set_compact_text(
            tr("Cov: {coverage}").format(coverage=snapshot.execution_coverage)
        )
        flags: list[str] = []
        orphaned = (
            snapshot.orphaned_scope_count
            + snapshot.orphaned_attempt_count
            + snapshot.orphaned_occurrence_count
        )
        if orphaned:
            flags.append(
                tr(
                    "Records whose parent, scope, or attempt is not in this response: {count}"
                ).format(count=orphaned)
            )
        if snapshot.truncated:
            flags.append(tr("response truncated"))
        if summary.retry_from_event_id is not None:
            flags.append(
                tr("unverified scope barrier at event {event_id}").format(
                    event_id=summary.retry_from_event_id
                )
            )
        if self._retry_pending:
            flags.append(tr("verification pending; next poll will retry same cursor"))
        if self._reset_required:
            flags.append(tr("cursor reset requested; waiting for next poll"))
        if self._older_event_count:
            flags.append(
                tr("older events not cached: {count}").format(count=self._older_event_count)
            )
        if snapshot.diagnostic_coverage == "unavailable":
            flags.append(
                tr("Failure diagnostics unavailable: {reason}").format(
                    reason=tr(snapshot.diagnostic_coverage_reason or "unknown")
                )
            )
        elif snapshot.diagnostics:
            flags.append(
                tr("Failure diagnostics recorded: {count}").format(count=len(snapshot.diagnostics))
            )
        if self._event_cursor < self._event_latest:
            flags.append(
                tr("observed through {cursor} of {latest}").format(
                    cursor=self._event_cursor, latest=self._event_latest
                )
            )
        self.event_cursor_label.setText(
            tr("Event cursor: {cursor} / latest {latest}").format(
                cursor=self._event_cursor, latest=self._event_latest
            )
        )
        if flags:
            self.coverage_label.set_full_text(
                self.coverage_label.full_text + " · " + " · ".join(flags[:3])
            )
        self._update_metadata_density()

    def _render_scope_tree(self, preferred_execution_id: str | None) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            return
        self.scope_tree.blockSignals(True)
        try:
            self.scope_tree.clear()
            all_item = QTreeWidgetItem([tr("All scopes")])
            all_item.setData(0, Qt.ItemDataRole.UserRole, "__all__")
            self.scope_tree.addTopLevelItem(all_item)
            items: dict[str, QTreeWidgetItem] = {}
            root_item: QTreeWidgetItem | None = None
            root_scope = next((scope for scope in snapshot.scopes if scope.kind == "root"), None)
            if root_scope is not None:
                root_item = self._scope_item(root_scope)
                items[root_scope.identity.execution_id] = root_item
                all_item.addChild(root_item)
            for scope in snapshot.scopes:
                if scope.kind == "root":
                    continue
                item = self._scope_item(scope)
                items[scope.identity.execution_id] = item
            for scope in snapshot.scopes:
                if scope.kind != "child":
                    continue
                item = items[scope.identity.execution_id]
                parent_id = scope.parent.execution_id if scope.parent is not None else None
                parent_item = items.get(parent_id or "")
                if parent_item is None:
                    target = root_item if root_item is not None else all_item
                    item.setText(0, item.text(0) + " · " + tr("parent not in response"))
                else:
                    target = parent_item
                target.addChild(item)
            for item in items.values():
                item.setExpanded(True)
            target_item = all_item
            if preferred_execution_id is not None:
                target_item = items.get(preferred_execution_id, target_item)
            elif root_scope is not None:
                target_item = items[root_scope.identity.execution_id]
            self.scope_tree.setCurrentItem(target_item)
        finally:
            self.scope_tree.blockSignals(False)
        self._apply_scope_item(self.scope_tree.currentItem())

    @staticmethod
    def _scope_item(scope: ExecutionScope) -> QTreeWidgetItem:
        if scope.kind == "root":
            state = tr("DBOS status: {status}").format(status=scope.native_status or tr("unknown"))
            title = tr("Root execution · {workflow_id} · {state}").format(
                workflow_id=_safe_text(scope.identity.workflow_id, 128), state=state
            )
        else:
            title = tr("Child execution · {workflow_id} · {state}").format(
                workflow_id=_safe_text(scope.identity.workflow_id, 128),
                state=tr(scope.state or "unknown"),
            )
            parent = scope.parent
            if parent is not None:
                parent_vector = "[" + ", ".join(str(item) for item in parent.iteration_vector) + "]"
                title += " · " + tr(
                    "parent call {node_pointer} at iteration {iteration_vector}"
                ).format(
                    node_pointer=_safe_text(parent.node_pointer, 2048, node_id=True),
                    iteration_vector=parent_vector,
                )
        item = QTreeWidgetItem([title])
        item.setData(0, Qt.ItemDataRole.UserRole, scope.identity.execution_id)
        item.setToolTip(
            0,
            tr("Execution {execution_id} · definition {definition_id} revision {revision}").format(
                execution_id=_safe_text(scope.identity.execution_id, 128),
                definition_id=scope.identity.definition_id,
                revision=scope.identity.definition_revision,
            ),
        )
        return item

    def _selected_scope(self) -> ExecutionScope | None:
        snapshot = self._snapshot
        if snapshot is None or self._selected_execution_id is None:
            return None
        return next(
            (
                scope
                for scope in snapshot.scopes
                if scope.identity.execution_id == self._selected_execution_id
            ),
            None,
        )

    def _scope_selection_changed(self) -> None:
        item = self.scope_tree.currentItem()
        self._apply_scope_item(item)

    def _apply_scope_item(self, item: QTreeWidgetItem | None) -> None:
        if item is None:
            return
        value = item.data(0, Qt.ItemDataRole.UserRole)
        self._selected_execution_id = (
            value if isinstance(value, str) and value != "__all__" else None
        )
        self.scope_changed.emit(self.selected_scope_identity)
        self._selected_attempt_id = None
        self._selected_vector = None
        self._selected_node_pointer = None
        self._selected_occurrence_identity = None
        self.graph_widget.select_node(None)
        scope = self._selected_scope()
        if scope is not None and scope.kind == "child":
            key = (scope.identity.definition_id, scope.identity.definition_revision)
            if key not in self._child_graphs and self._child_graph_pending != key:
                self._child_graph_pending = key
                self.child_graph_requested.emit(*key)
        self._render_attempt_selector(None)
        self._render_iteration_selector(None)
        self._render_selected_graph()
        self._render_occurrences()
        self._render_evidence()
        self._render_event_list()
        self._update_metadata_density()

    def _render_attempt_selector(self, preferred_attempt_id: str | None) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            return
        scope_id = self._selected_execution_id
        attempts = [
            attempt
            for attempt in snapshot.attempts
            if scope_id is None or attempt.identity.execution_id == scope_id
        ]
        self.attempt_selector.blockSignals(True)
        self.attempt_selector.clear()
        self.attempt_selector.addItem(tr("All attempts"), "__all__")
        for attempt in attempts:
            scope_known = any(
                scope.identity.execution_id == attempt.identity.execution_id
                for scope in snapshot.scopes
            )
            label = tr("{state} · {created_at} · {attempt_id}").format(
                state=tr(attempt.state),
                created_at=attempt.created_at,
                attempt_id=_safe_text(attempt.attempt_id, 128),
            )
            if not scope_known:
                label += " · " + tr("Scope not present in task snapshot")
            self.attempt_selector.addItem(label, attempt.attempt_id)
        index = self.attempt_selector.findData(preferred_attempt_id)
        if index < 0 and attempts:
            index = 1
        if index >= 0:
            self.attempt_selector.setCurrentIndex(index)
        self._selected_attempt_id = (
            self.attempt_selector.currentData()
            if self.attempt_selector.currentData() != "__all__"
            else None
        )
        self.attempt_selector.blockSignals(False)

    def _render_iteration_selector(self, preferred_vector: tuple[int, ...] | None) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            return
        vectors = sorted(
            {
                item.iteration_vector
                for item in snapshot.occurrences
                if (
                    self._selected_execution_id is None
                    or item.identity.execution_id == self._selected_execution_id
                )
                and (
                    self._selected_attempt_id is None
                    or item.attempt_id == self._selected_attempt_id
                )
            }
        )
        self.iteration_selector.blockSignals(True)
        self.iteration_selector.clear()
        self.iteration_selector.addItem(tr("All iterations"), None)
        for vector in vectors:
            self.iteration_selector.addItem(
                "[" + ", ".join(str(value) for value in vector) + "]", vector
            )
        index = self.iteration_selector.findData(preferred_vector)
        self.iteration_selector.setCurrentIndex(max(0, index))
        self._selected_vector = self.iteration_selector.currentData()
        self.iteration_selector.blockSignals(False)

    def _filters_changed(self, _index: int) -> None:
        attempt = self.attempt_selector.currentData()
        self._selected_attempt_id = (
            attempt if isinstance(attempt, str) and attempt != "__all__" else None
        )
        vector = self.iteration_selector.currentData()
        self._selected_vector = vector if isinstance(vector, tuple) else None
        self._render_iteration_selector(self._selected_vector)
        self._render_occurrences()
        self._update_observation_overlay()
        self._render_evidence()
        self._render_event_list()

    def _render_selected_graph(self, *, force_pointer_fallback: bool = False) -> None:
        snapshot = self._snapshot
        if snapshot is None or self._workflow_id is None:
            self.graph_widget.set_debug_markers((), None)
            return
        scope = self._selected_scope()
        identity_key: tuple[str, int] | None = None
        layout_identity_key: tuple[str, int] | None = None
        saved_graph: DefinitionStaticGraph | None = None
        if scope is None or scope.kind == "root":
            nodes = snapshot.nodes
            edges = snapshot.edges
            graph_label = tr("Root execution graph · pinned revision")
            identity_key = (
                snapshot.root_definition_id or "",
                snapshot.root_definition_revision or 0,
            )
            if (
                snapshot.root_definition_id is not None
                and type(snapshot.root_definition_revision) is int
                and snapshot.root_definition_revision >= 1
            ):
                layout_identity_key = identity_key
                saved_graph = self._root_graphs.get(identity_key)
                if saved_graph is not None:
                    nodes, edges = saved_graph.nodes, saved_graph.edges
            graph_version = snapshot.snapshot_version
        elif scope.kind == "child":
            identity_key = (scope.identity.definition_id, scope.identity.definition_revision)
            saved_graph = self._child_graphs.get(identity_key)
            if saved_graph is None and not force_pointer_fallback:
                self.graph_widget.set_layout_baseline(None, None)
                unavailable = identity_key in self._child_graphs
                self.pinned_revision_label.set_full_text(
                    tr(
                        "Pinned child definition {definition_id} revision {revision}; "
                        "saved graph unavailable. Showing observed pointers."
                        if unavailable
                        else "Pinned child definition {definition_id} revision {revision}; "
                        "loading saved revision graph. Run-local source is not reverified."
                    ).format(definition_id=identity_key[0], revision=identity_key[1])
                )
                self.pinned_revision_label.set_compact_text(f"r{identity_key[1]}")
                self._show_scope_pointers(scope.identity.execution_id)
                self._apply_debug_markers()
                return
            if saved_graph is None:
                self.graph_widget.set_layout_baseline(None, None)
                nodes = ()
                edges = ()
                graph_label = tr("Observed pointers · saved revision graph unavailable")
                graph_version = None
            else:
                nodes, edges = saved_graph.nodes, saved_graph.edges
                graph_label = tr("Child saved revision graph · run-local source not reverified")
                graph_version = self._graph_version(saved_graph)
                layout_identity_key = identity_key
        else:
            self.graph_widget.set_layout_baseline(None, None)
            nodes = ()
            edges = ()
            graph_label = tr("Observed pointers · saved revision graph unavailable")
            graph_version = None
        if saved_graph is None and scope is not None and scope.kind == "child" and not nodes:
            self._show_scope_pointers(scope.identity.execution_id)
            self._apply_debug_markers()
            return
        definition_nodes = (
            {node.node_id: node for node in saved_graph.nodes} if saved_graph is not None else {}
        )
        adapter_nodes: list[dict[str, object]] = []
        for node in nodes:
            static_node = definition_nodes.get(node.node_id)
            loop_mode = static_node.loop_mode if static_node is not None else node.loop_mode
            adapter_node: dict[str, object] = {
                "node_id": node.node_id,
                "operation": node.operation,
                "parent_scope": node.parent_scope,
                "order": node.order,
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            }
            if node.task_name is not None:
                adapter_node["task_name"] = node.task_name
            if node.definition_display_name is not None:
                adapter_node["definition_display_name"] = node.definition_display_name
            if loop_mode is not None:
                adapter_node["loop_mode"] = loop_mode
            if static_node is not None and static_node.child_scope is not None:
                adapter_node["child_scope"] = static_node.child_scope
            adapter_nodes.append(adapter_node)
        projected_edges = (
            project_static_loop_edges(saved_graph.nodes, saved_graph.edges)
            if saved_graph is not None
            else edges
        )
        adapter = {
            "schema_version": 1,
            "workflow_id": self._workflow_id,
            "run_id": snapshot.run_id,
            "snapshot_version": graph_version,
            "workflow_status": snapshot.workflow_status,
            "coverage": snapshot.coverage,
            "coverage_reason": snapshot.coverage_reason,
            "latest_event_id": snapshot.latest_event_id,
            "truncated": snapshot.truncated,
            "nodes": adapter_nodes,
            "edges": [
                {
                    "source": edge.source,
                    "target": edge.target,
                    "kind": edge.kind,
                    **({"label": edge.label} if edge.label is not None else {}),
                }
                if saved_graph is not None
                else {"source": edge.source, "target": edge.target, "kind": edge.kind}
                for edge in projected_edges
            ],
            "counts": {
                "nodes": len(nodes),
                "edges": len(projected_edges),
                "executions": 0,
            },
        }
        if graph_version is None:
            graph_version = self._graph_version_from_payload(adapter)
        if saved_graph is not None and (scope is None or scope.kind == "root"):
            version_data = repr((graph_version, self._graph_version(saved_graph))).encode("utf-8")
            graph_version = "sha256:" + hashlib.sha256(version_data).hexdigest()
        adapter["snapshot_version"] = graph_version
        layout_request_identity = self.layout_request_identity
        layout = (
            self._execution_layouts.get(layout_request_identity)
            if layout_identity_key is not None and layout_request_identity is not None
            else None
        )
        self.graph_widget.set_layout_baseline(layout_identity_key, layout)
        self.graph_widget.set_layout_status(
            _legacy_layout_pin_status()
            if layout_request_identity is not None
            and layout_request_identity.source == "legacy_latest"
            else None
        )
        flow_definition_id = (
            identity_key[0]
            if identity_key is not None and identity_key[0] and identity_key[1] >= 1
            else None
        )
        self.graph_widget.set_flow_direction_for_definition(
            flow_definition_id,
            self._flow_directions.get(flow_definition_id or "", "top_to_bottom"),
        )
        if not self.graph_widget.set_snapshot(self._workflow_id, adapter):
            self.set_error(tr("The pinned static graph could not be displayed."))
            return
        self._current_graph_identity = identity_key
        if (
            self._selected_node_pointer is not None
            and self._selected_node_pointer in self.graph_widget.node_items
        ):
            self.graph_widget.select_node(self._selected_node_pointer)
        self.graph_widget.set_observation_states(self._observation_state_map())
        self.graph_widget.metadata_label.setText(graph_label)
        self.graph_widget.metadata_label.setVisible(not self.graph_widget._compact_view)
        if scope is not None and scope.kind == "child":
            self.pinned_revision_label.set_full_text(
                tr(
                    "Pinned child definition {definition_id} revision {revision}; "
                    "run-local source is not reverified."
                ).format(
                    definition_id=scope.identity.definition_id,
                    revision=scope.identity.definition_revision,
                )
            )
            self.pinned_revision_label.set_compact_text(f"r{scope.identity.definition_revision}")
        self._apply_debug_markers()

    def set_execution_flow_direction(
        self,
        identity: ExecutionIdentity,
        flow_direction: str,
    ) -> bool:
        if self.selected_scope_identity != identity or flow_direction not in {
            "top_to_bottom",
            "left_to_right",
            "right_to_left",
            "bottom_to_top",
        }:
            return False
        self._flow_directions[identity.definition_id] = flow_direction
        if self._current_graph_identity == (
            identity.definition_id,
            identity.definition_revision,
        ):
            self.graph_widget.set_flow_direction_for_definition(
                identity.definition_id, flow_direction
            )
        return True

    def set_execution_flow_direction_unavailable(self, identity: ExecutionIdentity) -> None:
        if self.selected_scope_identity != identity:
            return
        if identity.definition_id not in self._flow_directions:
            if self._current_graph_identity == (
                identity.definition_id,
                identity.definition_revision,
            ):
                self.graph_widget.set_flow_direction_for_definition(
                    identity.definition_id, "top_to_bottom"
                )
        self.graph_widget.set_layout_status(
            tr("Saved flow direction is unavailable; using the current display direction.")
        )

    @staticmethod
    def _graph_version(graph: DefinitionStaticGraph) -> str:
        data = repr((graph.definition_id, graph.revision, graph.nodes, graph.edges)).encode("utf-8")
        return "sha256:" + hashlib.sha256(data).hexdigest()

    @staticmethod
    def _graph_version_from_payload(payload: Mapping[str, object]) -> str:
        safe_data = repr(
            (
                payload.get("workflow_id"),
                payload.get("run_id"),
                payload.get("nodes"),
                payload.get("edges"),
            )
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(safe_data).hexdigest()

    def _show_scope_pointers(self, execution_id: str) -> None:
        snapshot = self._snapshot
        if snapshot is None or self._workflow_id is None:
            return
        occurrences = [
            item for item in snapshot.occurrences if item.identity.execution_id == execution_id
        ]
        nodes_by_pointer: dict[str, tuple[str, str, int]] = {}
        for item in occurrences:
            nodes_by_pointer.setdefault(
                item.node_pointer,
                (
                    item.operation or "unknown",
                    item.node_pointer.rsplit("/", 1)[0] or "/",
                    len(nodes_by_pointer),
                ),
            )
        scope = self._selected_scope()
        definition_id = "" if scope is None else scope.identity.definition_id
        revision = 0 if scope is None else scope.identity.definition_revision
        adapter = {
            "schema_version": 1,
            "workflow_id": self._workflow_id,
            "run_id": snapshot.run_id,
            "snapshot_version": self._graph_version_from_payload(
                {
                    "workflow_id": self._workflow_id,
                    "run_id": snapshot.run_id,
                    "nodes": sorted(nodes_by_pointer),
                }
            ),
            "workflow_status": snapshot.workflow_status,
            "coverage": snapshot.coverage,
            "coverage_reason": snapshot.coverage_reason,
            "latest_event_id": snapshot.latest_event_id,
            "truncated": True,
            "nodes": [
                {
                    "node_id": pointer,
                    "operation": values[0],
                    "parent_scope": values[1],
                    "order": values[2],
                    "state": "unknown",
                    "completion_observed": False,
                    "executions": [],
                }
                for pointer, values in nodes_by_pointer.items()
            ],
            "edges": [],
            "counts": {"nodes": len(nodes_by_pointer), "edges": 0, "executions": 0},
        }
        self.graph_widget.set_snapshot(self._workflow_id, adapter)
        if (
            self._selected_node_pointer is not None
            and self._selected_node_pointer in self.graph_widget.node_items
        ):
            self.graph_widget.select_node(self._selected_node_pointer)
        self.graph_widget.set_observation_states(self._observation_state_map())
        self._current_graph_identity = (
            (definition_id, revision) if definition_id and revision else None
        )

    def _scope_occurrences(self) -> list[NodeOccurrence]:
        snapshot = self._snapshot
        if snapshot is None:
            return []
        return [
            item
            for item in snapshot.occurrences
            if (
                self._selected_execution_id is None
                or item.identity.execution_id == self._selected_execution_id
            )
            and (self._selected_attempt_id is None or item.attempt_id == self._selected_attempt_id)
            and (self._selected_vector is None or item.iteration_vector == self._selected_vector)
        ]

    def _observation_state_map(self) -> dict[str, str]:
        by_node: dict[str, set[str]] = {}
        occurrences = self._scope_occurrences()
        if self._selected_execution_id is None and self._snapshot is not None:
            occurrences = [
                item for item in occurrences if item.identity.execution_id == self._snapshot.run_id
            ]
        for item in occurrences:
            by_node.setdefault(item.node_pointer, set()).add(item.state)
        if self._snapshot is not None and (
            self._selected_execution_id is None
            or self._selected_execution_id == self._snapshot.run_id
        ):
            for node in self._snapshot.nodes:
                by_node.setdefault(node.node_id, set())
        return {
            node_id: (next(iter(states)) if len(states) == 1 else "mixed" if states else "unknown")
            for node_id, states in by_node.items()
        }

    def _update_observation_overlay(self) -> None:
        self.graph_widget.set_observation_states(self._observation_state_map())

    def _render_occurrences(self) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            self.occurrence_table.setRowCount(0)
            return
        rows = self._scope_occurrences()
        previous_identity = self._selected_occurrence_identity
        self.occurrence_table.blockSignals(True)
        try:
            self.occurrence_table.setRowCount(len(rows))
            selected_row: int | None = None
            for row, occurrence in enumerate(rows):
                occurrence_identity = (
                    occurrence.identity.execution_id,
                    occurrence.attempt_id,
                    occurrence.node_pointer,
                    occurrence.iteration_vector,
                    occurrence.task_ordinal,
                )
                if occurrence_identity == previous_identity:
                    selected_row = row
                values = (
                    _safe_text(occurrence.identity.execution_id, 128)
                    + (
                        " · " + tr("scope or attempt not present")
                        if occurrence.identity.execution_id
                        not in {scope.identity.execution_id for scope in snapshot.scopes}
                        or occurrence.attempt_id
                        not in {attempt.attempt_id for attempt in snapshot.attempts}
                        else ""
                    ),
                    _safe_text(occurrence.node_pointer, 2048, node_id=True),
                    "[" + ", ".join(str(value) for value in occurrence.iteration_vector) + "]",
                    str(occurrence.task_ordinal),
                    tr(occurrence.state),
                    f"{occurrence.started_event_id} → {occurrence.terminal_event_id or '…'}",
                    occurrence.terminal_observed_at or occurrence.started_at,
                    self._occurrence_control_text(occurrence),
                )
                for column, value in enumerate(values):
                    cell = QTableWidgetItem(value)
                    cell.setData(Qt.ItemDataRole.UserRole, occurrence_identity)
                    self.occurrence_table.setItem(row, column, cell)
            if selected_row is not None:
                self.occurrence_table.selectRow(selected_row)
        finally:
            self.occurrence_table.blockSignals(False)
        if previous_identity is not None and selected_row is None:
            self._selected_occurrence_identity = None
            self._selected_node_pointer = None
        self._render_evidence()

    @staticmethod
    def _occurrence_control_text(occurrence: NodeOccurrence) -> str:
        details: list[str] = []
        if occurrence.failure_phase is not None:
            details.append(tr("failure phase: {phase}").format(phase=tr(occurrence.failure_phase)))
        if occurrence.control_kind is not None:
            details.append(tr("control: {kind}").format(kind=tr(occurrence.control_kind)))
        if occurrence.target_loop_pointer is not None:
            details.append(
                tr("target loop: {pointer}").format(
                    pointer=_safe_text(occurrence.target_loop_pointer, 2048, node_id=True)
                )
            )
        if occurrence.propagated is not None:
            details.append(tr("propagated" if occurrence.propagated else "direct"))
        return " · ".join(details) if details else tr("None")

    def _occurrence_selection_changed(self) -> None:
        items = self.occurrence_table.selectedItems()
        if not items:
            return
        identity = items[0].data(Qt.ItemDataRole.UserRole)
        if isinstance(identity, tuple) and len(identity) == 5:
            self._selected_occurrence_identity = identity
            value = identity[2]
            if isinstance(value, str):
                self._selected_node_pointer = value
                if value in self.graph_widget.node_items:
                    self.graph_widget.select_node(value)
            self._render_evidence()
            self._render_event_list()

    def _graph_node_selected(self, node_pointer: str) -> None:
        self._selected_node_pointer = node_pointer
        self._selected_occurrence_identity = None
        self._render_evidence()
        self._render_event_list()

    def _render_evidence(self) -> None:
        occurrence = self._selected_occurrence_identity
        if occurrence is None:
            self.debug_selection_changed.emit(
                self._selected_execution_id, self._selected_node_pointer, self._selected_vector
            )
        else:
            self.debug_selection_changed.emit(occurrence[0], occurrence[2], occurrence[3])
        self.evidence_list.clear()
        snapshot = self._snapshot
        if snapshot is None:
            return
        selected_scope = self._selected_execution_id
        selected_pointer = self._selected_node_pointer
        selected_vector = self._selected_vector
        for item in snapshot.agent_invocations:
            if (
                (selected_scope is None or item.identity.execution_id == selected_scope)
                and (selected_pointer is None or item.node_pointer == selected_pointer)
                and (selected_vector is None or item.iteration_vector == selected_vector)
            ):
                self.evidence_list.addItem(
                    tr(
                        "Agent {invocation_id} · {operation} · dispatch {dispatch_state} · "
                        "result {result_status}"
                    ).format(
                        invocation_id=_safe_text(item.invocation_id, 128),
                        operation=tr(item.operation),
                        dispatch_state=tr(item.dispatch_state),
                        result_status=tr(item.result_status or "not observed"),
                    )
                )
        for checkpoint in snapshot.checkpoint_operations:
            if (
                (selected_scope is None or checkpoint.identity.execution_id == selected_scope)
                and (selected_pointer is None or checkpoint.node_pointer == selected_pointer)
                and (selected_vector is None or checkpoint.iteration_vector == selected_vector)
            ):
                operation_ok = (
                    tr("unknown")
                    if checkpoint.operation_ok is None
                    else tr("yes")
                    if checkpoint.operation_ok
                    else tr("no")
                )
                self.evidence_list.addItem(
                    tr(
                        "Checkpoint {kind}/{phase} · {operation} · completed · "
                        "operation ok {ok} · function {function_id}"
                    ).format(
                        kind=tr(checkpoint.operation_kind),
                        phase=tr(checkpoint.phase),
                        operation=tr(checkpoint.operation or "unknown"),
                        ok=operation_ok,
                        function_id=checkpoint.function_id,
                    )
                )
        if self.evidence_list.count() == 0:
            self.evidence_list.addItem(
                tr("No Agent or checkpoint evidence is recorded for this selection.")
            )

    def _render_diagnostics(self) -> None:
        self.diagnostics_list.clear()
        snapshot = self._snapshot
        if snapshot is None:
            return
        if snapshot.diagnostic_coverage == "unavailable":
            self.diagnostics_list.addItem(
                tr("Failure diagnostics unavailable: {reason}").format(
                    reason=tr(snapshot.diagnostic_coverage_reason or "unknown")
                )
            )
            return
        for diagnostic in snapshot.diagnostics:
            line = self._diagnostic_text(diagnostic)
            self.diagnostics_list.addItem(line)
            list_item = self.diagnostics_list.item(self.diagnostics_list.count() - 1)
            list_item.setData(
                Qt.ItemDataRole.UserRole,
                (diagnostic.execution_id, diagnostic.node_pointer),
            )
            list_item.setToolTip(line)
        if snapshot.diagnostics_truncated:
            self.diagnostics_list.addItem(tr("Additional diagnostics were omitted."))
        if self.diagnostics_list.count() == 0:
            self.diagnostics_list.addItem(tr("No failure diagnostics are recorded."))

    @staticmethod
    def _diagnostic_text(diagnostic: WorkflowDiagnostic) -> str:
        parts = [tr(diagnostic.stage), tr(diagnostic.reason_code)]
        if diagnostic.task_name is not None:
            parts.append(tr("task {name}").format(name=diagnostic.task_name))
        if diagnostic.node_pointer is not None:
            parts.append(diagnostic.node_pointer)
        if diagnostic.iteration_vector is not None:
            parts.append("[" + ", ".join(str(item) for item in diagnostic.iteration_vector) + "]")
        if diagnostic.failure_phase is not None:
            parts.append(tr("failure phase: {phase}").format(phase=tr(diagnostic.failure_phase)))
        if diagnostic.binding_name is not None:
            parts.append(tr("binding {name}").format(name=diagnostic.binding_name))
        if diagnostic.validator_keyword is not None:
            parts.append(tr("schema {keyword}").format(keyword=diagnostic.validator_keyword))
        if diagnostic.schema_path:
            parts.append(tr("schema path {path}").format(path=diagnostic.schema_path))
        if diagnostic.missing_attributes:
            parts.append(
                tr("missing {names}").format(names=", ".join(diagnostic.missing_attributes))
            )
        if diagnostic.extra_attributes:
            parts.append(tr("extra {names}").format(names=", ".join(diagnostic.extra_attributes)))
        if diagnostic.expected_type is not None or diagnostic.actual_type is not None:
            parts.append(
                tr("expected {expected}; got {actual}").format(
                    expected=tr(diagnostic.expected_type or "unknown"),
                    actual=tr(diagnostic.actual_type or "unknown"),
                )
            )
        if diagnostic.agent_thread_id is not None:
            parts.append(tr("Agent thread {id}").format(id=diagnostic.agent_thread_id))
        if diagnostic.agent_turn_id is not None:
            parts.append(tr("turn {id}").format(id=diagnostic.agent_turn_id))
        if diagnostic.occurred_at is not None:
            parts.append(diagnostic.occurred_at)
        return " · ".join(parts)

    def _diagnostic_selected(self, item: QListWidgetItem) -> None:
        if not isinstance(item, QListWidgetItem):
            return
        identity = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(identity, tuple) or len(identity) != 2:
            return
        execution_id, node_pointer = identity
        if not isinstance(node_pointer, str):
            return
        if isinstance(execution_id, str):
            scope_item = self._scope_item_for_execution(execution_id)
            if scope_item is not None and scope_item is not self.scope_tree.currentItem():
                self.scope_tree.setCurrentItem(scope_item)
        self._selected_node_pointer = node_pointer
        self._selected_occurrence_identity = None
        if node_pointer not in self.graph_widget.node_items:
            self._render_selected_graph(force_pointer_fallback=True)
        if node_pointer in self.graph_widget.node_items:
            self.graph_widget.select_node(node_pointer)
        self._render_occurrences()
        self._render_evidence()
        self._render_event_list()
        self.detail_tabs.setCurrentWidget(self.diagnostics_list)

    def _scope_item_for_execution(self, execution_id: str) -> QTreeWidgetItem | None:
        pending: list[QTreeWidgetItem] = []
        for index in range(self.scope_tree.topLevelItemCount()):
            item = self.scope_tree.topLevelItem(index)
            if item is not None:
                pending.append(item)
        while pending:
            item = pending.pop()
            if item.data(0, Qt.ItemDataRole.UserRole) == execution_id:
                return item
            for index in range(item.childCount()):
                child = item.child(index)
                if child is not None:
                    pending.append(child)
        return None

    def _render_event_list(self) -> None:
        self.event_list.clear()
        snapshot = self._snapshot
        for event in self._events.values():
            if (
                self._selected_execution_id is not None
                and event.scope.execution_id != self._selected_execution_id
            ):
                continue
            if (
                self._selected_attempt_id is not None
                and event.attempt_id != self._selected_attempt_id
            ):
                continue
            if (
                self._selected_vector is not None
                and event.iteration_vector != self._selected_vector
            ):
                continue
            if (
                self._selected_node_pointer is not None
                and event.node_pointer != self._selected_node_pointer
            ):
                continue
            line = _event_text(event)
            if snapshot is not None and not any(
                scope.identity == event.scope for scope in snapshot.scopes
            ):
                line += " · " + tr("Scope not present in task snapshot")
            if snapshot is not None and not any(
                attempt.attempt_id == event.attempt_id for attempt in snapshot.attempts
            ):
                line += " · " + tr("Attempt not present in task snapshot")
            self.event_list.addItem(line)
        if snapshot is not None and snapshot.journal_summary.excluded_event_count:
            self.event_list.insertItem(
                0,
                tr("Excluded invalid journal records: {count}").format(
                    count=snapshot.journal_summary.excluded_event_count
                ),
            )


def _event_text(event: ExecutionEvent) -> str:
    parts = [
        f"#{event.event_id}",
        tr(event.kind),
        _safe_text(event.scope.workflow_id, 128),
        _safe_text(event.attempt_id, 128),
        event.observed_at,
    ]
    if event.node_pointer is not None:
        parts.append(_safe_text(event.node_pointer, 2048, node_id=True))
        parts.append("[" + ", ".join(str(value) for value in event.iteration_vector or ()) + "]")
        parts.append(tr("ordinal {ordinal}").format(ordinal=event.task_ordinal))
    for key, value in (
        ("operation", event.operation),
        ("failure", event.failure_phase),
        ("branch", event.branch_class),
        ("target", event.target_node_pointer),
        ("loop", event.loop_mode),
        ("control", event.control_kind),
        ("termination", event.termination),
        ("target loop", event.target_loop_pointer),
    ):
        if value is not None:
            display_value = (
                tr(value)
                if key in {"failure", "branch", "loop", "control", "termination"}
                else value
            )
            safe_value = _safe_text(display_value, 2048, node_id=key in {"target", "target loop"})
            parts.append(f"{tr(key)}: {safe_value}")
    if event.case_index is not None:
        parts.append(tr("case {case_index}").format(case_index=event.case_index))
    if event.propagated is not None:
        parts.append(tr("propagated" if event.propagated else "direct"))
    text = " · ".join(parts)
    encoded = text.encode("utf-8")
    if len(encoded) <= _EVENT_TEXT_BYTES:
        return text
    return encoded[: _EVENT_TEXT_BYTES - 3].decode("utf-8", errors="ignore") + "…"


def _layout_request_identity(
    definition_id: str,
    definition_revision: int,
    execution_id: str,
    pin: ExecutionLayoutPin | None,
) -> ExecutionLayoutRequestIdentity:
    if pin is None:
        return ExecutionLayoutRequestIdentity(
            definition_id,
            definition_revision,
            execution_id,
            "legacy_latest",
        )
    if pin.state == "pinned" and type(pin.layout_revision) is int:
        return ExecutionLayoutRequestIdentity(
            definition_id,
            definition_revision,
            execution_id,
            "pinned",
            pin.layout_revision,
        )
    return ExecutionLayoutRequestIdentity(
        definition_id,
        definition_revision,
        execution_id,
        "unavailable",
    )


def _legacy_layout_pin_status() -> str:
    return tr(
        "No saved layout revision is available for this execution; the latest layout may be "
        "shown, not the historical layout."
    )
