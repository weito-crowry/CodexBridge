from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Literal

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QFontDatabase, QHideEvent, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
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
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import WorkflowProjectConfig
from .i18n import tr
from .workflow_definition_graph_edit import (
    WorkflowGraphStructureEdit,
    add_graph_task,
    add_switch_case,
    delete_graph_task,
    delete_switch_case,
    edit_switch_case,
    move_graph_task,
    rename_graph_task,
    set_graph_continuation,
    set_graph_display_name,
    set_graph_terminal_message,
    set_switch_case_target,
)
from .workflow_definition_graph_model import apply_node_property_fragment
from .workflow_definition_graph_widget import WorkflowDefinitionGraphWidget
from .workflow_definition_messages import workflow_definition_error_message
from .workflow_definition_session import (
    DefinitionDraftValue,
    DefinitionEditingSession,
    SavedWorkflowRevision,
    definition_draft_values_equal,
)
from .workflow_definition_v2_presentation import WorkflowDefinitionV2Presentation

_SAFE_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


class WorkflowDefinitionListWidget(QWidget):
    """The fetched definition list, reusable in V1 and V2 navigation."""

    refresh_requested = Signal()
    load_more_requested = Signal()
    new_definition_requested = Signal()
    definition_selected = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        filter_enabled: bool = False,
        show_list_status: bool = False,
        title_only: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("workflowDefinitionList")
        self._rows: dict[str, dict[str, object]] = {}
        self._has_more = False
        self._mutation_locked = False
        self._selected_definition_id: str | None = None
        self._suppress_changes = False
        self._title_only = title_only
        self._selection_restore_generation = 0
        self._pending_selection_restore: tuple[int, str | None] | None = None
        self._selection_restore_timer = QTimer(self)
        self._selection_restore_timer.setSingleShot(True)
        self._selection_restore_timer.timeout.connect(self._restore_rejected_selection)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.list_group = QGroupBox(tr("Saved definitions"), self)
        if title_only:
            self.list_group.setTitle("")
        group_layout = QVBoxLayout(self.list_group)
        self.search_edit = QLineEdit(self.list_group)
        self.search_edit.setObjectName("workflowDefinitionFilter")
        self.search_edit.setPlaceholderText(tr("Filter loaded definitions"))
        self.search_edit.setAccessibleName(tr("Filter loaded definitions"))
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setVisible(filter_enabled)
        group_layout.addWidget(self.search_edit)
        self.list_status_label = QLabel(
            tr("Saved definitions have not been loaded."), self.list_group
        )
        self.list_status_label.setWordWrap(True)
        self.list_status_label.setVisible(show_list_status)
        group_layout.addWidget(self.list_status_label)
        self.definition_list = QListWidget(self.list_group)
        self.definition_list.setObjectName("workflowDefinitionListItems")
        self.definition_list.setWordWrap(True)
        self.definition_list.setAccessibleName(tr("Saved definitions"))
        self.definition_list.currentItemChanged.connect(self._selection_changed)
        self.search_edit.textChanged.connect(self._apply_filter)
        group_layout.addWidget(self.definition_list, 1)
        buttons = QHBoxLayout()
        self.update_button = QPushButton(tr("Update"), self.list_group)
        self.update_button.clicked.connect(self.refresh_requested.emit)
        self.load_more_button = QPushButton(tr("Load more"), self.list_group)
        self.load_more_button.clicked.connect(self.load_more_requested.emit)
        buttons.addWidget(self.update_button)
        buttons.addWidget(self.load_more_button)
        group_layout.addLayout(buttons)
        self.new_button = QPushButton(tr("New definition"), self.list_group)
        self.new_button.clicked.connect(self.new_definition_requested.emit)
        group_layout.addWidget(self.new_button)
        if title_only:
            self.search_edit.hide()
            self.list_status_label.hide()
            self.update_button.hide()
            self.load_more_button.hide()
            self.new_button.hide()
        layout.addWidget(self.list_group, 1)

    @property
    def has_more(self) -> bool:
        return self._has_more

    @property
    def selected_definition_id(self) -> str | None:
        return self._selected_definition_id

    def set_status(self, message: str) -> None:
        self.list_status_label.setText(message)

    def set_mutation_locked(self, locked: bool) -> None:
        self._mutation_locked = locked
        self.definition_list.setEnabled(not locked)
        self.update_button.setEnabled(not locked)
        self.new_button.setEnabled(not locked)
        self.load_more_button.setEnabled(self._has_more and not locked)

    def set_definition_rows(
        self,
        rows: Sequence[Mapping[str, object]],
        next_cursor: str | None,
        *,
        append: bool,
    ) -> None:
        self._invalidate_selection_restore()
        selected_id = self._selected_definition_id
        self._suppress_changes = True
        blocker = QSignalBlocker(self.definition_list)
        if not append:
            self._rows.clear()
            self.definition_list.clear()
        for row in rows:
            definition_id = row.get("definition_id")
            if not isinstance(definition_id, str):
                continue
            saved = dict(row)
            self._rows[definition_id] = saved
            title = row.get("title")
            document_name = row.get("document_name")
            name = title if isinstance(title, str) and title.strip() else document_name
            latest = row.get("latest_revision")
            updated = row.get("updated_at")
            verification = row.get("verification_status", "verified")
            item_text = (
                name
                if self._title_only and isinstance(name, str) and name.strip()
                else tr(
                    "{p0} · revision {p1} · updated {p2}\n{p3} · {p4}",
                    p0=name if isinstance(name, str) else tr("Unnamed definition"),
                    p1=latest if type(latest) is int else "?",
                    p2=updated if isinstance(updated, str) else tr("Not available"),
                    p3=definition_id,
                    p4=(
                        tr("Summary not freshly verified")
                        if verification == "unverified"
                        else tr("Latest revision verified")
                        if verification == "revision_verified"
                        else tr("Verified")
                    ),
                )
            )
            item = self._item_for_definition(definition_id)
            if item is None:
                item = QListWidgetItem(self.definition_list)
                item.setData(Qt.ItemDataRole.UserRole, definition_id)
            item.setText(item_text)
            item.setToolTip(
                "\n".join(
                    part
                    for part in (
                        name if isinstance(name, str) else None,
                        definition_id,
                        f"{tr('Latest revision')}: {latest}" if type(latest) is int else None,
                        f"{tr('Updated')}: {updated}" if isinstance(updated, str) else None,
                        f"{tr('Verification')}: {verification}",
                    )
                    if part
                )
            )
        self._selected_definition_id = selected_id
        self._has_more = bool(next_cursor)
        self._apply_filter()
        if selected_id is not None:
            self._select_list_item(selected_id)
        self.load_more_button.setEnabled(self._has_more and not self._mutation_locked)
        self.list_status_label.setText(tr("{p0} saved definitions loaded", p0=len(self._rows)))
        del blocker
        self._suppress_changes = False

    def select_list_definition(self, definition_id: str | None) -> None:
        self._invalidate_selection_restore()
        self._selected_definition_id = definition_id
        self._suppress_changes = True
        blocker = QSignalBlocker(self.definition_list)
        self._select_list_item(definition_id)
        del blocker
        self._suppress_changes = False

    def _invalidate_selection_restore(self) -> None:
        self._selection_restore_generation += 1
        self._pending_selection_restore = None
        self._selection_restore_timer.stop()

    def _schedule_rejected_selection_restore(self, definition_id: str | None) -> None:
        self._selection_restore_generation += 1
        self._pending_selection_restore = (self._selection_restore_generation, definition_id)
        self._selection_restore_timer.start(0)

    def _restore_rejected_selection(self) -> None:
        pending = self._pending_selection_restore
        self._pending_selection_restore = None
        if (
            pending is None
            or pending[0] != self._selection_restore_generation
            or pending[1] != self._selected_definition_id
            or not self.isVisible()
        ):
            return

        blocker = QSignalBlocker(self.definition_list)
        definition_id = pending[1]
        if definition_id is None:
            self.definition_list.clearSelection()
            self.definition_list.setCurrentRow(-1)
        else:
            item = self._item_for_definition(definition_id)
            if item is not None and not item.isHidden():
                self.definition_list.setCurrentItem(
                    item, QItemSelectionModel.SelectionFlag.ClearAndSelect
                )
        del blocker

    def hideEvent(self, event: QHideEvent) -> None:
        self._invalidate_selection_restore()
        super().hideEvent(event)

    def _select_list_item(self, definition_id: str | None) -> None:
        for index in range(self.definition_list.count()):
            item = self.definition_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == definition_id and not item.isHidden():
                self.definition_list.setCurrentItem(item)
                return
        self.definition_list.setCurrentRow(-1)

    def _item_for_definition(self, definition_id: str) -> QListWidgetItem | None:
        for index in range(self.definition_list.count()):
            item = self.definition_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == definition_id:
                return item
        return None

    def row_for(self, definition_id: str) -> Mapping[str, object] | None:
        return self._rows.get(definition_id)

    def _matches_filter(self, row: Mapping[str, object]) -> bool:
        query = self.search_edit.text().strip().casefold()
        if not query:
            return True
        searchable = " ".join(
            str(row.get(key, ""))
            for key in (
                "definition_id",
                "title",
                "document_name",
                "latest_revision",
                "updated_at",
                "verification_status",
            )
        )
        return query in searchable.casefold()

    def _apply_filter(self, _text: str = "") -> None:
        self._invalidate_selection_restore()
        scroll = self.definition_list.verticalScrollBar().value()
        blocker = QSignalBlocker(self.definition_list)
        selected_item: QListWidgetItem | None = None
        for index in range(self.definition_list.count()):
            item = self.definition_list.item(index)
            definition_id = item.data(Qt.ItemDataRole.UserRole)
            row = self._rows.get(definition_id) if isinstance(definition_id, str) else None
            item.setHidden(row is None or not self._matches_filter(row))
            if definition_id == self._selected_definition_id and not item.isHidden():
                selected_item = item
        if selected_item is None:
            self.definition_list.setCurrentRow(-1)
        else:
            self.definition_list.setCurrentItem(selected_item)
        self.definition_list.verticalScrollBar().setValue(scroll)
        del blocker

    def _selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if self._suppress_changes or current is None:
            return
        definition_id = current.data(Qt.ItemDataRole.UserRole)
        if isinstance(definition_id, str) and definition_id != self._selected_definition_id:
            self._invalidate_selection_restore()
            self._selected_definition_id = definition_id
            self.definition_selected.emit(definition_id)
            if self._selected_definition_id != definition_id:
                self._schedule_rejected_selection_restore(self._selected_definition_id)


class WorkflowDefinitionEditorWidget(QWidget):
    """Shared editor for immutable saved Workflow definition revisions."""

    command_state_changed = Signal()
    revision_requested = Signal(str, int)
    latest_requested = Signal()
    reload_requested = Signal()
    validate_requested = Signal()
    save_requested = Signal()
    retry_requested = Signal()
    discard_pending_requested = Signal()
    layout_save_requested = Signal()
    layout_refresh_requested = Signal()
    flow_direction_save_requested = Signal(str, int)
    saved_definition_identity_loaded = Signal(str, int)
    close_requested = Signal()
    run_saved_revision_requested = Signal()
    metadata_update_requested = Signal(object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        session: DefinitionEditingSession,
        definition_list_widget: WorkflowDefinitionListWidget,
        default_tab: str = "yaml",
        saved_run_start_enabled: bool = True,
        presentation_mode: Literal["v1", "v2"] = "v1",
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._definition_list_widget = definition_list_widget
        self._saved_run_start_enabled = saved_run_start_enabled
        self._saved_run_controller_reason: str | None = None
        self._presentation_mode = presentation_mode
        self.v2_presentation: WorkflowDefinitionV2Presentation | None = None
        self._suppress_changes = False
        self._metadata_projects: tuple[WorkflowProjectConfig, ...] = ()
        self._default_project_id: str | None = None
        self._metadata_definition_id: str | None = None
        self._metadata_version = 0
        self._metadata_project_id: str | None = None
        self.setObjectName("workflowDefinitionEditor")

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        right = QWidget(self)
        right_layout = QVBoxLayout(right)
        identity_group = QGroupBox(tr("Definition revision"), right)
        identity_form = QFormLayout(identity_group)
        self._identity_form = identity_form
        self.definition_id_label = QLabel(tr("Not available"), identity_group)
        self.definition_id_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.revision_spin = QSpinBox(identity_group)
        self.revision_spin.setRange(1, 1)
        self.revision_spin.setEnabled(False)
        self.revision_spin.valueChanged.connect(self._revision_changed)
        self.latest_revision_label = QLabel(tr("Not available"), identity_group)
        self.latest_button = QPushButton(tr("Latest"), identity_group)
        self.latest_button.clicked.connect(self.latest_requested.emit)
        revision_row = QHBoxLayout()
        self._revision_control_row = revision_row
        revision_row.addWidget(self.revision_spin)
        revision_row.addWidget(self.latest_button)
        identity_form.addRow(tr("Definition ID"), self.definition_id_label)
        identity_form.addRow(tr("Selected revision"), revision_row)
        identity_form.addRow(tr("Latest revision"), self.latest_revision_label)
        right_layout.addWidget(identity_group)

        metadata_group = QGroupBox(tr("Read-only metadata"), right)
        metadata_form = QFormLayout(metadata_group)
        self.metadata_labels: dict[str, QLabel] = {}
        for key, label in (
            ("document_name", tr("Document name")),
            ("created_at", tr("Created")),
            ("source_sha256", tr("Source SHA-256")),
            ("canonical_sha256", tr("Canonical SHA-256")),
            ("contract", tr("Contract metadata")),
        ):
            value = QLabel(tr("Not available"), metadata_group)
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.metadata_labels[key] = value
            metadata_form.addRow(label, value)
        right_layout.addWidget(metadata_group)
        self.metadata_title_edit = QLineEdit(metadata_group)
        self.metadata_title_edit.setObjectName("workflowDefinitionTitle")
        self.metadata_title_edit.setPlaceholderText(tr("Use document name"))
        self.metadata_project_selector = QComboBox(metadata_group)
        self.metadata_project_selector.setObjectName("workflowDefinitionProject")
        self.metadata_save_button = QPushButton(tr("Save title and project"), metadata_group)
        self.metadata_save_button.setObjectName("workflowDefinitionMetadataSave")
        self.metadata_status_label = QLabel("", metadata_group)
        self.metadata_status_label.setWordWrap(True)
        metadata_form.addRow(tr("Title"), self.metadata_title_edit)
        metadata_form.addRow(tr("Project"), self.metadata_project_selector)
        metadata_form.addRow(self.metadata_save_button)
        metadata_form.addRow(self.metadata_status_label)
        if presentation_mode != "v2":
            for field in (
                self.metadata_title_edit,
                self.metadata_project_selector,
                self.metadata_save_button,
                self.metadata_status_label,
            ):
                metadata_label = metadata_form.labelForField(field)
                if metadata_label is not None:
                    metadata_label.hide()
                field.hide()
        self.metadata_save_button.clicked.connect(self._request_metadata_update)

        edit_group = QGroupBox(tr("Draft"), right)
        edit_layout = QVBoxLayout(edit_group)
        settings_row = QHBoxLayout()
        settings_row.addWidget(QLabel(tr("Maximum live Codex jobs"), edit_group))
        self.job_count_spin = QSpinBox(edit_group)
        self.job_count_spin.setRange(1, 10)
        self.job_count_spin.valueChanged.connect(self._draft_changed)
        settings_row.addWidget(self.job_count_spin)
        settings_row.addStretch(1)
        self.contract_checkbox = QCheckBox(tr("Provide contract"), edit_group)
        self.contract_checkbox.toggled.connect(self._contract_toggled)
        settings_row.addWidget(self.contract_checkbox)
        edit_layout.addLayout(settings_row)

        self.yaml_editor = QPlainTextEdit(edit_group)
        self.yaml_editor.setPlaceholderText(tr("Enter workflow YAML"))
        self.yaml_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.yaml_editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.yaml_editor.textChanged.connect(self._draft_changed)
        edit_layout.addWidget(QLabel(tr("Workflow YAML"), edit_group))
        edit_layout.addWidget(self.yaml_editor, 3)

        self.contract_editor = QPlainTextEdit(edit_group)
        self.contract_editor.setPlaceholderText(tr("Optional workflow contract JSON"))
        self.contract_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.contract_editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.contract_editor.textChanged.connect(self._draft_changed)
        edit_layout.addWidget(QLabel(tr("Workflow contract JSON"), edit_group))
        edit_layout.addWidget(self.contract_editor, 2)

        self.draft_tabs = QTabWidget(right)
        self.draft_tabs.addTab(edit_group, tr("YAML and contract"))
        self.graph_widget = WorkflowDefinitionGraphWidget(
            self.draft_tabs, presentation_mode=self._presentation_mode
        )
        self.draft_tabs.addTab(self.graph_widget, tr("Graph editor"))
        if default_tab == "graph":
            self.draft_tabs.setCurrentWidget(self.graph_widget)
        self.draft_tabs.currentChanged.connect(self._draft_tab_changed)
        self.graph_widget.refresh_requested.connect(self._refresh_graph_if_visible)
        self.graph_widget.apply_requested.connect(self._apply_graph_property)
        self.graph_widget.structure_edit_requested.connect(self._apply_graph_structure_edit)
        self.graph_widget.draft_changed.connect(self._graph_draft_state_changed)
        self.graph_widget.draft_state_changed.connect(self._graph_draft_state_changed)
        self.graph_widget.layout_save_requested.connect(self.layout_save_requested)
        self.graph_widget.layout_refresh_requested.connect(self.layout_refresh_requested)
        self.graph_widget.flow_direction_save_requested.connect(self.flow_direction_save_requested)
        self.graph_widget.layout_preview_state_changed.connect(self._graph_layout_state_changed)
        self._graph_refresh_timer = QTimer(self)
        self._graph_refresh_timer.setSingleShot(True)
        self._graph_refresh_timer.setInterval(160)
        self._graph_refresh_timer.timeout.connect(self._refresh_graph_if_visible)
        self.yaml_editor.textChanged.connect(self._graph_yaml_changed)
        right_layout.addWidget(self.draft_tabs, 1)

        self.validation_label = QLabel(tr("Not validated"), right)
        self.validation_label.setWordWrap(True)
        right_layout.addWidget(self.validation_label)
        run_row = QHBoxLayout()
        self.run_saved_revision_button = QPushButton(tr("Run saved revision"), right)
        self.run_saved_revision_button.clicked.connect(self.run_saved_revision_requested.emit)
        run_row.addWidget(self.run_saved_revision_button)
        run_row.addStretch(1)
        right_layout.addLayout(run_row)
        actions = QHBoxLayout()
        self.validate_button = QPushButton(tr("Validate"), right)
        self.validate_button.clicked.connect(self.validate_requested.emit)
        self.create_button = QPushButton(tr("Create definition"), right)
        self.create_button.clicked.connect(self.save_requested.emit)
        self.save_revision_button = QPushButton(tr("Save revision"), right)
        self.save_revision_button.clicked.connect(self.save_requested.emit)
        self.retry_button = QPushButton(tr("Retry same save"), right)
        self.retry_button.clicked.connect(self.retry_requested.emit)
        self.retry_button.setVisible(False)
        self.discard_pending_button = QPushButton(tr("Discard pending save"), right)
        self.discard_pending_button.clicked.connect(self.discard_pending_requested.emit)
        self.discard_pending_button.setVisible(False)
        self.reload_button = QPushButton(tr("Reload / Discard"), right)
        self.reload_button.clicked.connect(self.reload_requested.emit)
        for button in (
            self.validate_button,
            self.create_button,
            self.save_revision_button,
            self.retry_button,
            self.discard_pending_button,
            self.reload_button,
        ):
            actions.addWidget(button)
        right_layout.addLayout(actions)
        root.addWidget(right, 1)
        if presentation_mode == "v2":
            self.v2_presentation = WorkflowDefinitionV2Presentation(
                self,
                right,
                right_layout,
                identity_group,
                metadata_group,
                edit_group,
                run_row,
                actions,
            )
            self.graph_widget.yaml_fallback_requested.connect(
                self.v2_presentation.show_yaml_details
            )
        else:
            self.graph_widget.yaml_fallback_requested.connect(
                lambda: self.draft_tabs.setCurrentIndex(0)
            )
        self._clear_editor()

    @property
    def session(self) -> DefinitionEditingSession:
        return self._session

    def set_metadata_projects(self, projects: Sequence[WorkflowProjectConfig]) -> None:
        self._metadata_projects = tuple(projects)
        blocker = QSignalBlocker(self.metadata_project_selector)
        self.metadata_project_selector.clear()
        self.metadata_project_selector.addItem(tr("Unassigned"), None)
        for project in self._metadata_projects:
            self.metadata_project_selector.addItem(project.name, project.id)
            self.metadata_project_selector.setItemData(
                self.metadata_project_selector.count() - 1,
                project.id,
                Qt.ItemDataRole.ToolTipRole,
            )
        del blocker

    def set_default_project(self, project_id: str | None) -> None:
        self._default_project_id = project_id
        if self._metadata_definition_id is None:
            self._select_metadata_project(project_id)

    def set_metadata_state(
        self,
        *,
        definition_id: str | None,
        project_id: str | None,
        title: str | None,
        version: int,
    ) -> None:
        self._metadata_definition_id = definition_id
        self._metadata_version = version if type(version) is int and version >= 0 else 0
        self._metadata_project_id = project_id
        blocker_title = QSignalBlocker(self.metadata_title_edit)
        blocker_project = QSignalBlocker(self.metadata_project_selector)
        self.metadata_title_edit.setText(title or "")
        if project_id is not None and self._metadata_project_index(project_id) < 0:
            self.metadata_project_selector.addItem(
                tr("Unknown project: {p0}", p0=project_id),
                project_id,
            )
        self._select_metadata_project(project_id)
        del blocker_project
        del blocker_title
        self.metadata_status_label.clear()
        self.metadata_save_button.setEnabled(definition_id is not None)

    def metadata_values(self) -> dict[str, object]:
        project_id = self.metadata_project_selector.currentData()
        title = self.metadata_title_edit.text().strip() or None
        return {
            "project_id": project_id if isinstance(project_id, str) else None,
            "title": title,
            "expected_version": self._metadata_version,
        }

    def _metadata_project_index(self, project_id: str | None) -> int:
        for index in range(self.metadata_project_selector.count()):
            if self.metadata_project_selector.itemData(index) == project_id:
                return index
        return -1

    def _select_metadata_project(self, project_id: str | None) -> None:
        index = self._metadata_project_index(project_id)
        if index < 0 and project_id is None:
            index = self._metadata_project_index(self._default_project_id)
        if index >= 0:
            self.metadata_project_selector.setCurrentIndex(index)

    def _request_metadata_update(self) -> None:
        if self._metadata_definition_id is None:
            return
        self.metadata_update_requested.emit(
            {
                "definition_id": self._metadata_definition_id,
                **self.metadata_values(),
            }
        )

    @property
    def definition_list(self) -> QListWidget:
        return self._definition_list_widget.definition_list

    @property
    def update_button(self) -> QPushButton:
        return self._definition_list_widget.update_button

    @property
    def load_more_button(self) -> QPushButton:
        return self._definition_list_widget.load_more_button

    @property
    def new_button(self) -> QPushButton:
        return self._definition_list_widget.new_button

    @property
    def _has_more(self) -> bool:
        return self._definition_list_widget.has_more

    @property
    def _current_definition_id(self) -> str | None:
        return self._session.current_definition_id

    @property
    def _latest_revision(self) -> int:
        return self._session.latest_revision

    @property
    def _selected_revision(self) -> int:
        return self._session.selected_revision

    @property
    def _etag(self) -> str | None:
        return self._session.etag

    @property
    def _draft_kind(self) -> str:
        return self._session.draft_kind

    @property
    def _baseline(self) -> DefinitionDraftValue | None:
        return self._session.baseline

    @property
    def _contract_is_saved(self) -> bool:
        return self._session.contract_is_saved

    @property
    def _selected_revision_read_only(self) -> bool:
        return self._session.read_only

    @property
    def _latest_available(self) -> bool:
        return self._session.latest_available

    @property
    def _mutation_in_flight(self) -> bool:
        return self._session.mutation_state == "in_flight"

    @property
    def _unknown_mutation(self) -> bool:
        return self._session.mutation_state == "unknown"

    @property
    def _definition_busy(self) -> bool:
        return self._session.definition_busy

    @property
    def _saved_start_busy(self) -> bool:
        return self._session.saved_start_busy

    @property
    def _document_name(self) -> str | None:
        return self._session.document_name

    @property
    def _input_schema_json(self) -> str | None:
        return self._session.input_schema_json

    @property
    def current_definition_id(self) -> str | None:
        return self._session.current_definition_id

    @property
    def latest_revision(self) -> int:
        return self._session.latest_revision

    @property
    def selected_revision(self) -> int:
        return self._session.selected_revision

    @property
    def etag(self) -> str | None:
        return self._session.etag

    @property
    def is_new_draft(self) -> bool:
        return self._session.is_new_draft

    @property
    def is_dirty(self) -> bool:
        self._session.set_graph_fragment_pending(self.graph_widget.has_unapplied_property_fragment)
        return self._session.is_dirty

    @property
    def has_unsaved_changes(self) -> bool:
        return self.is_dirty or self.graph_widget.layout_preview_dirty

    @property
    def layout_baseline_loaded(self) -> bool:
        return self.graph_widget.saved_layout_loaded

    @property
    def layout_baseline_revision(self) -> int | None:
        return self.graph_widget.saved_layout_revision

    @property
    def layout_editing_enabled(self) -> bool:
        return self.graph_widget.layout_editing_enabled

    @property
    def layout_source_eligible(self) -> bool:
        return self.graph_widget.layout_source_eligible

    @property
    def layout_gesture_active(self) -> bool:
        return self.graph_widget.graph_view.node_move_gesture_active

    @property
    def layout_save_in_flight(self) -> bool:
        return self.graph_widget._layout_save_in_flight

    @property
    def layout_refresh_required(self) -> bool:
        return self.graph_widget._layout_refresh_required

    def _current_layout_source_identity(self) -> tuple[str, int] | None:
        definition_id = self._session.current_definition_id
        revision = self._session.selected_revision
        if (
            self._draft_kind == "loaded"
            and isinstance(definition_id, str)
            and definition_id
            and type(revision) is int
            and revision > 0
        ):
            return definition_id, revision
        return None

    @property
    def layout_preview_generation(self) -> int:
        return self.graph_widget.layout_preview_generation

    def layout_preview_snapshot(self) -> dict[str, object] | None:
        return self.graph_widget.layout_preview_snapshot()

    def discard_layout_preview(self) -> bool:
        return self.graph_widget.discard_layout_preview()

    def commit_saved_layout_preview(self) -> None:
        self.graph_widget.commit_saved_layout_preview()

    def set_saved_layout_request_state(
        self,
        *,
        loading: bool | None = None,
        saving: bool | None = None,
        refresh_required: bool | None = None,
    ) -> None:
        self.graph_widget.set_saved_layout_request_state(
            loading=loading,
            saving=saving,
            refresh_required=refresh_required,
        )

    @property
    def mutation_locked(self) -> bool:
        return self._session.mutation_locked

    @property
    def definition_busy(self) -> bool:
        return self._session.definition_busy

    def set_status(self, message: str) -> None:
        self.status_label.setText(message)

    def set_definition_rows(
        self,
        rows: Sequence[Mapping[str, object]],
        next_cursor: str | None,
        *,
        append: bool,
    ) -> None:
        self._definition_list_widget.set_definition_rows(rows, next_cursor, append=append)

    def select_list_definition(self, definition_id: str | None) -> None:
        self._definition_list_widget.select_list_definition(definition_id)

    def _select_list_item(self, definition_id: str | None) -> None:
        self._definition_list_widget._select_list_item(definition_id)

    def _item_for_definition(self, definition_id: str) -> QListWidgetItem | None:
        return self._definition_list_widget._item_for_definition(definition_id)

    def row_for(self, definition_id: str) -> Mapping[str, object] | None:
        return self._definition_list_widget.row_for(definition_id)

    def begin_new_draft(self) -> None:
        self._session.begin_new_draft()
        self.render_new_draft()

    def render_new_draft(self) -> None:
        self._suppress_changes = True
        self._clear_editor()
        self.definition_id_label.setText(tr("New definition"))
        self.latest_revision_label.setText(tr("Not saved"))
        self.revision_spin.setEnabled(False)
        self._set_metadata(None)
        self.set_metadata_state(
            definition_id=None,
            project_id=self._default_project_id,
            title=None,
            version=0,
        )
        self._definition_list_widget.select_list_definition(None)
        self._suppress_changes = False
        self.validation_label.setText(tr("Not validated"))
        self.set_status(tr("New definition draft"))
        self._update_editor_state()

    def load_revision(
        self,
        payload: Mapping[str, object],
        *,
        definition_id: str,
        latest_revision: int,
        selected_revision: int,
    ) -> bool:
        if not self._session.load_revision_payload(
            payload,
            definition_id=definition_id,
            latest_revision=latest_revision,
            selected_revision=selected_revision,
        ):
            return False
        self.render_revision(payload)
        return True

    def render_revision(self, payload: Mapping[str, object]) -> None:
        state = self._session.snapshot()
        draft = state.draft
        definition_id = state.current_definition_id
        if definition_id is None:
            return
        self.graph_widget.clear_saved_layout_baseline()
        self._suppress_changes = True
        self.definition_id_label.setText(definition_id)
        self.latest_revision_label.setText(str(state.latest_revision))
        self.revision_spin.setRange(1, state.latest_revision)
        self.revision_spin.setValue(state.selected_revision)
        self.revision_spin.setEnabled(state.latest_revision > 1)
        self.yaml_editor.setPlainText(draft.source_yaml)
        self.job_count_spin.setValue(draft.max_live_codex_jobs)
        self.contract_checkbox.setChecked(draft.has_contract)
        self.contract_checkbox.setEnabled(not state.contract_is_saved)
        self.contract_editor.setPlainText(draft.contract_json)
        self._set_metadata(payload)
        self._suppress_changes = False
        self.validation_label.setText(tr("Not validated"))
        self.set_status(tr("Saved revision loaded"))
        self._update_editor_state()
        self.saved_definition_identity_loaded.emit(definition_id, state.selected_revision)

    def set_latest_revision(self, revision: int) -> None:
        self._session.update_latest_revision(revision)
        self.render_latest_revision(revision)

    def render_latest_revision(self, revision: int) -> None:
        if type(revision) is int and revision >= 1:
            self.latest_revision_label.setText(str(revision))
            self.revision_spin.setRange(1, revision)
            self.revision_spin.setEnabled(revision > 1)
            self._update_editor_state()

    def set_latest_available(self, available: bool) -> None:
        self._session.set_latest_available(available)
        self.render_latest_available(available)

    def render_latest_available(self, available: bool) -> None:
        _ = available
        self._update_editor_state()

    def set_definition_busy(self, busy: bool) -> None:
        self._session.set_definition_busy(busy)
        self.render_definition_busy(busy)

    def render_definition_busy(self, busy: bool) -> None:
        _ = busy
        self._update_editor_state()

    def set_saved_run_availability(
        self, *, bridge_ready: bool, busy: bool, reason: str | None = None
    ) -> None:
        self._saved_run_controller_reason = reason
        self._session.set_saved_run_availability(bridge_ready=bridge_ready, busy=busy)
        self.render_saved_run_availability(bridge_ready=bridge_ready, busy=busy)

    def render_saved_run_availability(self, *, bridge_ready: bool, busy: bool) -> None:
        _ = (bridge_ready, busy)
        self._update_editor_state()

    def saved_run_revision(self) -> SavedWorkflowRevision | None:
        self._session.set_graph_fragment_pending(self.graph_widget.has_unapplied_property_fragment)
        self._session.set_draft(self._draft_value_from_controls())
        return self._session.saved_run_revision()

    def saved_run_availability_reason(self) -> str | None:
        if self._saved_run_controller_reason is not None:
            return self._saved_run_reason_message(self._saved_run_controller_reason)
        if not self._saved_run_start_enabled:
            return tr("Saved revision execution is disabled")
        snapshot = self._session.snapshot()
        if snapshot.saved_run_unavailable_reason is not None:
            return self._saved_run_reason_message(snapshot.saved_run_unavailable_reason)
        if not definition_draft_values_equal(self._draft_value_from_controls(), snapshot.draft):
            return tr("The definition editor has unapplied changes")
        if self.graph_widget.has_unapplied_property_fragment:
            return tr("Apply or discard pending graph changes before running")
        return None

    def _saved_run_reason_message(self, reason: str) -> str:
        messages = {
            "bridge_unavailable": "Bridge unavailable",
            "authentication_unavailable": "Bridge authentication is unavailable",
            "definitions_view_inactive": (
                "Open the Workflow definitions view to run a saved revision"
            ),
            "definition_session_closed": "The definition editing session is closed",
            "definition_selection_mismatch": "Select the saved definition that is currently loaded",
            "pending_saved_run": (
                "Resolve or explicitly discard the pending saved run before starting another."
            ),
            "definition_mutation_pending": "Save or resolve the pending definition change first",
            "definition_request_in_progress": "Wait for the saved definition request to finish",
            "definition_validation_in_progress": "Wait for definition validation to finish",
            "saved_run_start_blocked": (
                "Another workflow start is unresolved; resolve it before starting this revision."
            ),
            "definition_not_loaded": "Load a saved definition revision before running it",
            "revision_unavailable": "The selected saved revision has no usable identity",
            "draft_dirty": "Save or discard draft changes before running the saved revision",
            "mutation_locked": "Resolve the pending definition save before running",
            "definition_loading": "Wait for the saved revision to finish loading",
            "definition_sync_pending": "Wait for definition synchronization to finish",
            "definition_sync_failed": "Refresh the definition before running it",
            "saved_run_in_progress": "A saved revision run is already in progress",
        }
        return tr(messages.get(reason, "Saved revision execution is unavailable"))

    def restore_revision_selector(self) -> None:
        self._suppress_changes = True
        if self._selected_revision > 0:
            self.revision_spin.setValue(self._selected_revision)
        self._suppress_changes = False

    def has_discardable_draft(self) -> bool:
        return self.has_unsaved_changes

    def confirm_discard(self, action: str) -> bool:
        if not self.has_unsaved_changes:
            return True
        answer = QMessageBox.question(
            self,
            tr("Discard unsaved definition"),
            tr("Discard unsaved definition and layout changes before {p0}?", p0=action),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self.graph_widget.clear_unapplied_property_fragment()
        self.graph_widget.discard_layout_preview()
        self._update_editor_state()
        return True

    def discard_draft(self) -> None:
        self._session.discard_draft()
        self.render_discarded_draft()

    def render_discarded_draft(self) -> None:
        self.graph_widget.clear_draft_layout_projection()
        self.graph_widget.clear_unapplied_property_fragment()
        self.graph_widget.discard_layout_preview()
        if self._session.draft_kind == "none":
            self._clear_editor()
            self.definition_id_label.setText(tr("Not available"))
            self.latest_revision_label.setText(tr("Not available"))
            self._set_metadata(None)
        else:
            self._set_draft_value(self._session.draft)
        self.validation_label.setText(tr("Not validated"))
        self._update_editor_state()

    def reload_payload(self) -> tuple[str, int] | None:
        if self._current_definition_id is None or self._selected_revision < 1:
            return None
        return self._current_definition_id, self._selected_revision

    def draft_payload(self) -> tuple[dict[str, object] | None, str | None]:
        self._session.set_graph_fragment_pending(self.graph_widget.has_unapplied_property_fragment)
        self._session.set_draft(self._draft_value_from_controls())
        return self._session.draft_payload()

    def draft_fingerprint(self) -> str:
        self.draft_payload()
        return self._session.draft_fingerprint()

    def set_validation_result(
        self,
        payload: object,
        *,
        fingerprint: str,
    ) -> bool:
        self.draft_payload()
        valid = self._session.apply_validation_response(payload, fingerprint=fingerprint)
        self.render_validation_result(payload)
        return valid

    def render_validation_result(self, payload: object) -> None:
        if self._session.validation_status == "stale":
            self.validation_label.setText(tr("Validation result is stale"))
            return
        if self._session.validation_status != "validated":
            self.validation_label.setText(tr("Validation response was invalid"))
            return
        state = self._session.snapshot()
        source_hash = state.validation_source_hash
        canonical_hash = state.validation_canonical_hash
        if source_hash is None or canonical_hash is None:
            self.validation_label.setText(tr("Validation response was invalid"))
            return
        self.validation_label.setText(
            tr(
                "Validated · source {p0} · canonical {p1}",
                p0=source_hash[:12],
                p1=canonical_hash[:12],
            )
        )

    def set_validation_error(self, code: str) -> None:
        self._session.set_validation_error()
        self.render_validation_error(code)

    def render_validation_error(self, code: str) -> None:
        self.validation_label.setText(workflow_definition_error_message(code))

    def set_mutation_state(
        self,
        *,
        in_flight: bool = False,
        unknown: bool = False,
        retry_allowed: bool = False,
    ) -> None:
        if in_flight:
            self._session.set_mutation_state("in_flight")
        elif unknown:
            self._session.set_mutation_state("unknown")
        else:
            self._session.set_mutation_state("idle")
        self.render_mutation_state(
            in_flight=in_flight,
            unknown=unknown,
            retry_allowed=retry_allowed,
        )

    def render_mutation_state(
        self,
        *,
        in_flight: bool = False,
        unknown: bool = False,
        retry_allowed: bool = False,
    ) -> None:
        self.retry_button.setVisible(unknown and retry_allowed)
        self.discard_pending_button.setVisible(unknown)
        if unknown and self.v2_presentation is not None:
            self.v2_presentation.definition_details_toggle_button.setChecked(True)
        if in_flight:
            self.set_status(tr("Saving definition…"))
        elif unknown:
            self.set_status(
                tr("Save result is unknown. Retry the same save or discard it explicitly.")
            )
        self._update_editor_state()

    def clear_mutation_state(self) -> None:
        self._session.set_mutation_state("idle")
        self.render_mutation_state()

    def set_request_status(self, text: str) -> None:
        self.set_status(text)

    def capture_saved_layout_preview_generation(
        self, definition_id: str, definition_revision: int
    ) -> int | None:
        if (
            self._session.current_definition_id != definition_id
            or self._session.selected_revision != definition_revision
            or self._session.is_dirty
            or self.graph_widget.has_unapplied_property_fragment
            or self.graph_widget._terminal_message_dirty
            or self.graph_widget.graph_view.node_move_gesture_active
        ):
            return None
        source = self.yaml_editor.toPlainText()
        model = self.graph_widget.model
        if model is None or model.source_yaml != source or self.graph_widget._stale:
            if not self.graph_widget.set_source(
                source,
                layout_source_identity=self._current_layout_source_identity(),
            ):
                return None
        return self.graph_widget.layout_preview_generation

    def apply_saved_layout(
        self,
        definition_id: str,
        definition_revision: int,
        layout_revision: int,
        layout: object,
        *,
        expected_preview_generation: int,
    ) -> Literal["applied", "ignored", "invalid"]:
        if (
            self._session.current_definition_id != definition_id
            or self._session.selected_revision != definition_revision
            or self._session.is_dirty
            or self.graph_widget.has_unapplied_property_fragment
            or self.graph_widget._terminal_message_dirty
            or self.graph_widget._stale
            or self.graph_widget.graph_view.node_move_gesture_active
            or self.graph_widget.layout_preview_generation != expected_preview_generation
        ):
            return "ignored"
        if (
            self.graph_widget.model is None
            or self.graph_widget.model.source_yaml != self.yaml_editor.toPlainText()
        ):
            return "ignored"
        return self.graph_widget.apply_saved_layout_baseline(
            definition_id,
            definition_revision,
            layout_revision,
            layout,
        )

    def _revision_changed(self, revision: int) -> None:
        if (
            self._suppress_changes
            or self._current_definition_id is None
            or revision == self._selected_revision
        ):
            return
        self.revision_requested.emit(self._current_definition_id, revision)

    def _latest_clicked(self) -> None:
        self.latest_requested.emit()

    def _contract_toggled(self, checked: bool) -> None:
        self.contract_editor.setEnabled(checked)
        self._draft_changed()

    def _draft_changed(self, *_args: object) -> None:
        if self._suppress_changes:
            return
        if self._selected_revision_read_only:
            value = self._session.draft
            self._suppress_changes = True
            self.yaml_editor.setPlainText(value.source_yaml)
            self.job_count_spin.setValue(value.max_live_codex_jobs)
            self.contract_checkbox.setChecked(value.has_contract)
            self.contract_editor.setPlainText(value.contract_json)
            self._suppress_changes = False
            self._update_editor_state()
            return
        self._session.set_draft(self._draft_value_from_controls())
        self._session.set_graph_fragment_pending(self.graph_widget.has_unapplied_property_fragment)
        if self.validation_label.text().startswith(tr("Validated")):
            self.validation_label.setText(tr("Validation result is stale"))
        self._session.set_validation_fingerprint(None)
        self._update_editor_state()

    def _graph_draft_state_changed(self) -> None:
        self._session.set_graph_fragment_pending(self.graph_widget.has_unapplied_property_fragment)
        self._update_editor_state()

    def _graph_layout_state_changed(self) -> None:
        self._update_editor_state()

    def _graph_is_visible(self) -> bool:
        return self.isVisible() and self.draft_tabs.currentWidget() is self.graph_widget

    def _draft_tab_changed(self, _index: int) -> None:
        if (
            self.draft_tabs.currentWidget() is not self.graph_widget
            and self.graph_widget.has_unapplied_property_fragment
        ):
            self.draft_tabs.setCurrentWidget(self.graph_widget)
            self.graph_widget.status_label.setText(
                tr("Apply or discard the property fragment first")
            )
            return
        if self._graph_is_visible():
            self._refresh_graph_if_visible()

    def _graph_yaml_changed(self) -> None:
        model = self.graph_widget.model
        source = self.yaml_editor.toPlainText()
        if model is not None and model.source_yaml != source:
            self.graph_widget.mark_source_stale()
        if self._graph_is_visible():
            self._graph_refresh_timer.start()

    def _refresh_graph_if_visible(self) -> None:
        if not self._graph_is_visible() or self._draft_kind == "none":
            return
        source = self.yaml_editor.toPlainText()
        model = self.graph_widget.model
        if model is None or model.source_yaml != source:
            self.graph_widget.set_source(
                source,
                layout_source_identity=self._current_layout_source_identity(),
            )
        self.graph_widget.set_read_only(
            self._draft_kind == "none"
            or self._selected_revision_read_only
            or self.mutation_locked
            or self._definition_busy
            or self._session.definition_sync_state != "ready"
            or self._saved_start_busy
        )

    def _apply_graph_property(
        self,
        node_pointer: str,
        property_path: object,
        fragment: str,
        expected_source: str,
    ) -> None:
        if self._selected_revision_read_only:
            return
        if (
            self.graph_widget.model is None
            or self.mutation_locked
            or self._definition_busy
            or self._session.definition_sync_state != "ready"
            or self._saved_start_busy
            or not isinstance(property_path, tuple)
            or self.yaml_editor.toPlainText() != expected_source
        ):
            self.graph_widget.mark_source_stale()
            return
        result = apply_node_property_fragment(
            self.graph_widget.model,
            node_pointer,
            property_path,
            fragment,
            current_source=self.yaml_editor.toPlainText(),
        )
        if result.source is None:
            self.graph_widget.status_label.setText(
                tr("Property was not applied · {p0}", p0=result.error or "invalid edit")
            )
            return
        self.graph_widget.clear_unapplied_property_fragment(preserve_selection=True)
        self._apply_source_candidate(expected_source, result.source, None)

    def _apply_graph_structure_edit(
        self, action: str, raw_payload: object, expected_source: str
    ) -> None:
        model = self.graph_widget.model
        current_source = self.yaml_editor.toPlainText()
        terminal_edit_with_draft = (
            action == "set_terminal_message"
            and self.graph_widget._terminal_message_dirty
            and not self.graph_widget._property_fragment_dirty
        )
        if self._selected_revision_read_only:
            return
        if (
            model is None
            or not isinstance(raw_payload, Mapping)
            or model.source_yaml != expected_source
            or current_source != expected_source
            or (self.graph_widget.has_unapplied_property_fragment and not terminal_edit_with_draft)
            or self.mutation_locked
            or self._definition_busy
            or self._session.definition_sync_state != "ready"
            or self._saved_start_busy
        ):
            self.graph_widget.mark_source_stale()
            return
        payload = raw_payload
        node_pointer = payload.get("node_pointer")
        result: WorkflowGraphStructureEdit
        if action == "add_task":
            scope_pointer = payload.get("scope_pointer")
            fragment = payload.get("task_fragment")
            after_pointer = payload.get("after_node_pointer")
            if (
                not isinstance(scope_pointer, str)
                or not isinstance(fragment, str)
                or (after_pointer is not None and not isinstance(after_pointer, str))
            ):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = add_graph_task(
                model,
                scope_pointer,
                fragment,
                after_node_pointer=after_pointer,
                current_source=current_source,
            )
        elif action == "delete_task" and isinstance(node_pointer, str):
            result = delete_graph_task(model, node_pointer, current_source=current_source)
        elif action == "move_task" and isinstance(node_pointer, str):
            direction = payload.get("direction")
            if not isinstance(direction, str):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = move_graph_task(model, node_pointer, direction, current_source=current_source)
        elif action == "rename_task" and isinstance(node_pointer, str):
            new_name = payload.get("new_name")
            if not isinstance(new_name, str):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = rename_graph_task(model, node_pointer, new_name, current_source=current_source)
        elif action == "set_display_name" and isinstance(node_pointer, str):
            display_name = payload.get("display_name")
            if display_name is not None and type(display_name) is not str:
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = set_graph_display_name(
                model,
                node_pointer,
                display_name,
                current_source=current_source,
            )
        elif action == "set_continuation" and isinstance(node_pointer, str):
            directive = payload.get("directive")
            if not isinstance(directive, str):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = set_graph_continuation(
                model, node_pointer, directive, current_source=current_source
            )
        elif action == "add_switch_case" and isinstance(node_pointer, str):
            case_name = payload.get("case_name")
            expression = payload.get("when_expression")
            target = payload.get("target")
            if (
                not isinstance(case_name, str)
                or (expression is not None and not isinstance(expression, str))
                or not isinstance(target, str)
            ):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = add_switch_case(
                model,
                node_pointer,
                case_name,
                when_expression=expression,
                target=target,
                current_source=current_source,
            )
        elif action == "edit_switch_case" and isinstance(node_pointer, str):
            case_index = payload.get("case_index")
            expression = payload.get("when_expression")
            target = payload.get("target")
            if (
                type(case_index) is not int
                or (expression is not None and not isinstance(expression, str))
                or not isinstance(target, str)
            ):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = edit_switch_case(
                model,
                node_pointer,
                case_index,
                when_expression=expression,
                target=target,
                current_source=current_source,
            )
        elif action == "delete_switch_case" and isinstance(node_pointer, str):
            case_index = payload.get("case_index")
            if type(case_index) is not int:
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = delete_switch_case(
                model, node_pointer, case_index, current_source=current_source
            )
        elif action == "set_switch_case_target" and isinstance(node_pointer, str):
            case_index = payload.get("case_index")
            target = payload.get("target")
            if type(case_index) is not int or not isinstance(target, str):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = set_switch_case_target(
                model,
                node_pointer,
                case_index,
                target,
                current_source=current_source,
            )
        elif action == "set_terminal_message":
            settings = payload.get("settings")
            if settings is not None and not isinstance(settings, Mapping):
                self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
                return
            result = set_graph_terminal_message(
                model,
                dict(settings) if isinstance(settings, Mapping) else None,
                current_source=current_source,
            )
        else:
            self.graph_widget.status_label.setText(tr("Graph edit request was invalid"))
            return
        if result.source is None:
            self.graph_widget.status_label.setText(
                tr("Graph edit was not applied · {p0}", p0=result.error or "unsupported edit")
            )
            return
        if result.source == current_source:
            if action == "set_terminal_message":
                self.graph_widget.clear_unapplied_terminal_message()
            self.graph_widget.status_label.setText(tr("Graph edit made no changes"))
            return
        if action == "set_terminal_message":
            self.graph_widget.clear_unapplied_terminal_message()
        self._apply_source_candidate(current_source, result.source, result.selected_pointer)

    def _apply_source_candidate(
        self, expected_source: str, candidate: str, selected_pointer: str | None
    ) -> bool:
        if self._selected_revision_read_only:
            return False
        if self.yaml_editor.toPlainText() != expected_source:
            self.graph_widget.mark_source_stale()
            return False
        if candidate == expected_source:
            return True
        prefix = 0
        limit = min(len(expected_source), len(candidate))
        while prefix < limit and expected_source[prefix] == candidate[prefix]:
            prefix += 1
        suffix = 0
        max_suffix = min(len(expected_source) - prefix, len(candidate) - prefix)
        while (
            suffix < max_suffix
            and expected_source[len(expected_source) - suffix - 1]
            == candidate[len(candidate) - suffix - 1]
        ):
            suffix += 1
        old_end = len(expected_source) - suffix
        new_end = len(candidate) - suffix
        cursor = QTextCursor(self.yaml_editor.document())
        cursor.beginEditBlock()
        cursor.setPosition(_qt_cursor_position(expected_source, prefix))
        cursor.setPosition(
            _qt_cursor_position(expected_source, old_end), QTextCursor.MoveMode.KeepAnchor
        )
        cursor.insertText(candidate[prefix:new_end])
        cursor.endEditBlock()
        if self.yaml_editor.toPlainText() != candidate:
            self.graph_widget.mark_source_stale()
            self.graph_widget.status_label.setText(tr("Graph edit could not be applied exactly"))
            return False
        self._graph_refresh_timer.stop()
        if not self.graph_widget.set_source(
            candidate,
            layout_source_identity=self._current_layout_source_identity(),
        ):
            self.graph_widget.mark_source_stale()
            return False
        updated_model = self.graph_widget.model
        if selected_pointer is not None:
            scope_pointers = (
                {scope.pointer for scope in updated_model.scopes}
                if updated_model is not None and updated_model.error is None
                else set()
            )
            if selected_pointer in scope_pointers:
                if self.graph_widget.current_scope_pointer != selected_pointer:
                    self.graph_widget.current_scope_pointer = selected_pointer
                    self.graph_widget._rebuild(preserve_view=True)
            elif selected_pointer in self.graph_widget._display_items:
                if self.graph_widget._selected_display_id != selected_pointer:
                    self.graph_widget._select_display_item(selected_pointer)
            elif (
                updated_model is not None
                and selected_pointer in self.graph_widget.node_items
                and self.graph_widget._selected_pointer != selected_pointer
            ):
                self.graph_widget.select_node(selected_pointer)
        self.graph_widget.set_read_only(
            self._draft_kind == "none"
            or self._selected_revision_read_only
            or self.mutation_locked
            or self._definition_busy
            or self._session.definition_sync_state != "ready"
            or self._saved_start_busy
        )
        self._update_editor_state()
        return True

    def _draft_value(self) -> DefinitionDraftValue:
        return self._session.draft

    def _draft_value_from_controls(self) -> DefinitionDraftValue:
        return DefinitionDraftValue(
            source_yaml=self.yaml_editor.toPlainText(),
            max_live_codex_jobs=self.job_count_spin.value(),
            has_contract=self.contract_checkbox.isChecked(),
            contract_json=self.contract_editor.toPlainText(),
        )

    def _set_draft_value(self, value: DefinitionDraftValue) -> None:
        self._session.set_draft(value)
        self._suppress_changes = True
        self.yaml_editor.setPlainText(value.source_yaml)
        self.job_count_spin.setValue(value.max_live_codex_jobs)
        self.contract_checkbox.setChecked(value.has_contract)
        self.contract_editor.setPlainText(value.contract_json)
        self._suppress_changes = False
        self._update_editor_state()

    def _clear_editor(self) -> None:
        self.graph_widget.clear_saved_layout_baseline()
        self.yaml_editor.clear()
        self.job_count_spin.setValue(1)
        self.contract_checkbox.setChecked(False)
        self.contract_checkbox.setEnabled(True)
        self.contract_editor.clear()
        self.contract_editor.setEnabled(False)

    def _set_metadata(self, payload: Mapping[str, object] | None) -> None:
        if payload is None:
            for label in self.metadata_labels.values():
                label.setText(tr("Not available"))
            return
        for key in ("document_name", "created_at"):
            value = payload.get(key)
            self.metadata_labels[key].setText(
                value if isinstance(value, str) else tr("Not available")
            )
        for key in ("source_sha256", "canonical_sha256"):
            value = payload.get(key)
            self.metadata_labels[key].setText(
                value
                if isinstance(value, str) and _SAFE_SHA256.fullmatch(value)
                else tr("Not available")
            )
        contract_parts = []
        for key in ("contract_version", "contract_sha256", "binding_digest"):
            value = payload.get(key)
            if type(value) is int and key == "contract_version":
                contract_parts.append(f"v{value}")
            elif isinstance(value, str) and _SAFE_SHA256.fullmatch(value):
                contract_parts.append(f"{key}: {value[:12]}")
        self.metadata_labels["contract"].setText(
            " · ".join(contract_parts) if contract_parts else tr("No saved contract metadata")
        )

    def _update_editor_state(self) -> None:
        if self.v2_presentation is not None:
            self.v2_presentation.update_summary()
        graph_fragment_pending = self._session.graph_fragment_pending
        editable = (
            self._draft_kind != "none"
            and self._session.definition_sync_state == "ready"
            and not self._selected_revision_read_only
            and not self.mutation_locked
            and not self._definition_busy
            and not self._saved_start_busy
        )
        layout_source_eligible = (
            self._draft_kind == "loaded"
            and self._session.current_definition_id is not None
            and self._session.selected_revision >= 1
            and self._session.definition_sync_state == "ready"
            and not self._session.is_dirty
            and not self._definition_busy
            and not self._saved_start_busy
            and not self.graph_widget.has_unapplied_property_fragment
            and not self.graph_widget._terminal_message_dirty
            and not self.graph_widget._stale
        )
        self.yaml_editor.setReadOnly(not editable)
        self.job_count_spin.setEnabled(editable)
        self.contract_checkbox.setEnabled(editable and not self._contract_is_saved)
        self.contract_editor.setReadOnly(not editable)
        self.contract_editor.setEnabled(editable and self.contract_checkbox.isChecked())
        can_validate = (
            self._draft_kind != "none"
            and self._session.definition_sync_state == "ready"
            and not self.mutation_locked
            and not self._definition_busy
            and not self._saved_start_busy
            and not graph_fragment_pending
        )
        self.validate_button.setEnabled(can_validate)
        self.create_button.setVisible(self._draft_kind == "new")
        self.create_button.setEnabled(
            self._draft_kind == "new" and editable and not graph_fragment_pending
        )
        self.save_revision_button.setVisible(self._draft_kind == "loaded")
        self.save_revision_button.setEnabled(
            self._draft_kind == "loaded" and editable and not graph_fragment_pending
        )
        self.reload_button.setEnabled(
            self._draft_kind != "none" and not self.mutation_locked and not self._saved_start_busy
        )
        self._definition_list_widget.set_mutation_locked(
            self.mutation_locked or self._saved_start_busy
        )
        self.latest_button.setEnabled(
            self._draft_kind == "loaded"
            and (self._selected_revision != self._latest_revision or self._latest_available)
            and not self.mutation_locked
            and not self._definition_busy
            and not self._saved_start_busy
        )
        self.revision_spin.setEnabled(
            self._draft_kind == "loaded"
            and self._latest_revision > 1
            and not self.mutation_locked
            and not self._definition_busy
            and not self._saved_start_busy
        )
        saved_run_reason = self.saved_run_availability_reason()
        self.run_saved_revision_button.setEnabled(saved_run_reason is None)
        self.run_saved_revision_button.setToolTip(saved_run_reason or "")
        self.graph_widget.set_layout_source_eligible(layout_source_eligible)
        self.graph_widget.set_read_only(not editable)
        if self._graph_is_visible():
            model = self.graph_widget.model
            if model is None or model.source_yaml != self.yaml_editor.toPlainText():
                self._graph_refresh_timer.start()
        self.command_state_changed.emit()

    def confirm_close(
        self,
        *,
        action: str = "closing this dialog",
        confirm_discard: Callable[[str], bool] | None = None,
    ) -> bool:
        if self.graph_widget._layout_save_in_flight:
            self.set_status(tr("Wait for layout save to finish before closing."))
            return False
        if self.mutation_in_flight:
            answer = QMessageBox.question(
                self,
                tr("Save is still in progress"),
                tr("Cancel the save request and keep the same request available to retry later?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False
            self.close_requested.emit()
        elif self.has_unsaved_changes and not (confirm_discard or self.confirm_discard)(tr(action)):
            return False
        elif self.has_unsaved_changes:
            self.close_requested.emit()
        return True

    @property
    def mutation_in_flight(self) -> bool:
        return self._mutation_in_flight

    def prepare_open(self) -> None:
        self._graph_refresh_timer.stop()

    def stop_graph_refresh(self) -> None:
        self._graph_refresh_timer.stop()

    def refresh_graph_if_visible(self) -> None:
        self._refresh_graph_if_visible()


class WorkflowDefinitionsDialog(QDialog):
    """V1 window wrapper retaining the existing dialog close contract."""

    refresh_requested = Signal()
    load_more_requested = Signal()
    new_definition_requested = Signal()
    definition_selected = Signal(str)
    revision_requested = Signal(str, int)
    latest_requested = Signal()
    reload_requested = Signal()
    validate_requested = Signal()
    save_requested = Signal()
    retry_requested = Signal()
    discard_pending_requested = Signal()
    layout_save_requested = Signal()
    layout_refresh_requested = Signal()
    close_requested = Signal()
    run_saved_revision_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        session: DefinitionEditingSession | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session or DefinitionEditingSession()
        self._force_close = False
        self.setWindowTitle(tr("Saved workflow definitions"))
        self.setModal(False)
        self.resize(1120, 760)

        root = QVBoxLayout(self)
        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.definition_list_widget = WorkflowDefinitionListWidget(
            self.splitter, filter_enabled=False
        )
        self.editor = WorkflowDefinitionEditorWidget(
            self.splitter,
            session=self._session,
            definition_list_widget=self.definition_list_widget,
            default_tab="yaml",
        )
        self.splitter.addWidget(self.definition_list_widget)
        self.splitter.addWidget(self.editor)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        root.addWidget(self.splitter, 1)

        footer = QHBoxLayout()
        self.close_button = QPushButton(tr("Close"), self)
        self.close_button.clicked.connect(self.close)
        footer.addStretch(1)
        footer.addWidget(self.close_button)
        root.addLayout(footer)
        self._connect_child_signals()

    def _connect_child_signals(self) -> None:
        for source, target in (
            (self.definition_list_widget.refresh_requested, self.refresh_requested),
            (self.definition_list_widget.load_more_requested, self.load_more_requested),
            (self.definition_list_widget.new_definition_requested, self.new_definition_requested),
            (self.definition_list_widget.definition_selected, self.definition_selected),
            (self.editor.revision_requested, self.revision_requested),
            (self.editor.latest_requested, self.latest_requested),
            (self.editor.reload_requested, self.reload_requested),
            (self.editor.validate_requested, self.validate_requested),
            (self.editor.save_requested, self.save_requested),
            (self.editor.retry_requested, self.retry_requested),
            (self.editor.discard_pending_requested, self.discard_pending_requested),
            (self.editor.layout_save_requested, self.layout_save_requested),
            (self.editor.layout_refresh_requested, self.layout_refresh_requested),
            (self.editor.close_requested, self.close_requested),
            (self.editor.run_saved_revision_requested, self.run_saved_revision_requested),
        ):
            source.connect(target.emit)

    @property
    def mutation_in_flight(self) -> bool:
        return self.editor.mutation_in_flight

    def set_definition_rows(
        self,
        rows: Sequence[Mapping[str, object]],
        next_cursor: str | None,
        *,
        append: bool,
    ) -> None:
        self.definition_list_widget.set_definition_rows(rows, next_cursor, append=append)

    def select_list_definition(self, definition_id: str | None) -> None:
        self.definition_list_widget.select_list_definition(definition_id)

    def row_for(self, definition_id: str) -> Mapping[str, object] | None:
        return self.definition_list_widget.row_for(definition_id)

    def _item_for_definition(self, definition_id: str) -> QListWidgetItem | None:
        return self.definition_list_widget._item_for_definition(definition_id)

    def set_status(self, message: str) -> None:
        self.editor.set_status(message)

    def prepare_open(self) -> None:
        self._force_close = False
        self.editor.prepare_open()

    def confirm_discard(self, action: str) -> bool:
        return self.editor.confirm_discard(action)

    def force_close(self) -> None:
        self._force_close = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._force_close and not self.editor.confirm_close(
            confirm_discard=self.confirm_discard
        ):
            event.ignore()
            return
        super().closeEvent(event)

    def __getattr__(self, name: str) -> object:
        attributes = object.__getattribute__(self, "__dict__")
        editor = attributes.get("editor")
        if editor is not None:
            try:
                return getattr(editor, name)
            except AttributeError:
                pass
        definition_list_widget = attributes.get("definition_list_widget")
        if definition_list_widget is not None:
            try:
                return getattr(definition_list_widget, name)
            except AttributeError:
                pass
        raise AttributeError(name)


def _qt_cursor_position(text: str, python_index: int) -> int:
    return len(text[:python_index].encode("utf-16-le")) // 2
