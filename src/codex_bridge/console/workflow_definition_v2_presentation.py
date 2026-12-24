from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr

if TYPE_CHECKING:
    from .workflow_definitions_dialog import WorkflowDefinitionEditorWidget


class WorkflowDefinitionV2Presentation:
    """Arrange the existing definition editor controls for the V2 graph-first view."""

    def __init__(
        self,
        editor: WorkflowDefinitionEditorWidget,
        right: QWidget,
        right_layout: QVBoxLayout,
        identity_group: QGroupBox,
        metadata_group: QGroupBox,
        edit_group: QGroupBox,
        run_row: QHBoxLayout,
        actions: QHBoxLayout,
    ) -> None:
        self._editor = editor
        editor.graph_widget.set_v2_presentation(True)
        editor.draft_tabs.removeTab(0)
        editor.draft_tabs.setTabBarAutoHide(True)
        editor.draft_tabs.tabBar().hide()
        editor.draft_tabs.setCurrentWidget(editor.graph_widget)

        self.definition_details_tabs = QTabWidget(right)
        self.definition_details_tabs.setObjectName("workflowDefinitionDetails")
        revision_page = QWidget(self.definition_details_tabs)
        revision_layout = QVBoxLayout(revision_page)
        revision_layout.setContentsMargins(4, 4, 4, 4)

        selected_revision_row = editor._identity_form.takeRow(1)
        latest_revision_row = editor._identity_form.takeRow(1)
        selected_revision_layout = (
            None
            if selected_revision_row.fieldItem is None
            else selected_revision_row.fieldItem.layout()
        )
        if selected_revision_layout is not None:
            selected_revision_layout.removeWidget(editor.revision_spin)
            selected_revision_layout.removeWidget(editor.latest_button)
            selected_revision_layout.deleteLater()
        for row in (selected_revision_row, latest_revision_row):
            label = None if row.labelItem is None else row.labelItem.widget()
            if label is not None:
                label.deleteLater()
        revision_layout.addWidget(identity_group)
        revision_layout.addWidget(metadata_group)
        secondary_actions = QHBoxLayout()
        for button in (editor.retry_button, editor.discard_pending_button, editor.reload_button):
            actions.removeWidget(button)
            secondary_actions.addWidget(button)
        secondary_actions.addStretch(1)
        revision_layout.addLayout(secondary_actions)
        self.definition_details_tabs.addTab(revision_page, tr("Revision details"))
        self.definition_details_tabs.addTab(edit_group, tr("YAML and contract"))
        self.definition_details_tabs.setMaximumHeight(300)
        self.definition_details_tabs.hide()

        self.definition_summary_label = QLabel(right)
        self.definition_summary_label.setObjectName("workflowDefinitionSummary")
        self.definition_summary_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.definition_details_toggle_button = QPushButton(tr("Show definition details"), right)
        self.definition_details_toggle_button.setObjectName("workflowDefinitionDetailsToggle")
        self.definition_details_toggle_button.setCheckable(True)
        self.definition_details_toggle_button.setAccessibleName(tr("Show definition details"))
        self.definition_details_toggle_button.toggled.connect(self.set_definition_details_expanded)
        self.graph_edit_toggle_button = QPushButton(tr("Edit graph"), right)
        self.graph_edit_toggle_button.setObjectName("workflowDefinitionEditControlsToggle")
        self.graph_edit_toggle_button.setCheckable(True)
        self.graph_edit_toggle_button.setAccessibleName(tr("Show graph editing controls"))
        self.graph_edit_toggle_button.setToolTip(tr("Show graph editing controls"))
        self.graph_edit_toggle_button.toggled.connect(self.set_graph_edit_controls_expanded)

        actions.removeWidget(editor.validate_button)
        actions.removeWidget(editor.create_button)
        actions.removeWidget(editor.save_revision_button)
        run_row.removeWidget(editor.run_saved_revision_button)
        primary_actions = QHBoxLayout()
        primary_actions.addWidget(QLabel(tr("Selected revision"), right))
        primary_actions.addWidget(editor.revision_spin)
        primary_actions.addWidget(QLabel("/", right))
        primary_actions.addWidget(editor.latest_revision_label)
        primary_actions.addWidget(editor.latest_button)
        primary_actions.addSpacing(12)
        primary_actions.addWidget(editor.validate_button)
        primary_actions.addWidget(editor.create_button)
        primary_actions.addWidget(editor.save_revision_button)
        primary_actions.addWidget(editor.run_saved_revision_button)
        primary_actions.addWidget(self.graph_edit_toggle_button)
        primary_actions.addStretch(1)
        primary_actions.addWidget(self.definition_details_toggle_button)

        while right_layout.count():
            item = right_layout.takeAt(0)
            if item is None:
                break
            nested = item.layout()
            if nested is not None:
                nested.setParent(None)
        run_row.setParent(None)
        actions.setParent(None)
        right_layout.addWidget(self.definition_summary_label)
        right_layout.addLayout(primary_actions)
        right_layout.addWidget(editor.validation_label)
        right_layout.addWidget(editor.draft_tabs, 1)
        right_layout.addWidget(self.definition_details_tabs)
        self.update_summary()

    def set_definition_details_expanded(self, expanded: bool) -> None:
        self.definition_details_tabs.setVisible(expanded)
        label = tr("Hide definition details") if expanded else tr("Show definition details")
        self.definition_details_toggle_button.setText(label)
        self.definition_details_toggle_button.setAccessibleName(label)

    def set_graph_edit_controls_expanded(self, expanded: bool) -> None:
        if expanded and self._editor._selected_revision_read_only:
            self.graph_edit_toggle_button.setChecked(False)
            expanded = False
        self._editor.graph_widget.set_edit_controls_expanded(expanded)
        self.graph_edit_toggle_button.setText(
            tr("Hide graph editing controls") if expanded else tr("Edit graph")
        )
        label = tr("Hide graph editing controls") if expanded else tr("Show graph editing controls")
        self.graph_edit_toggle_button.setAccessibleName(label)
        self.graph_edit_toggle_button.setToolTip(label)

    def show_yaml_details(self) -> None:
        self.definition_details_toggle_button.setChecked(True)
        self.definition_details_tabs.setCurrentIndex(1)
        self._editor.yaml_editor.setFocus()

    def update_summary(self) -> None:
        editor = self._editor
        historical_revision = editor._selected_revision_read_only
        if historical_revision:
            self.graph_edit_toggle_button.setChecked(False)
            self.set_graph_edit_controls_expanded(False)
        self.graph_edit_toggle_button.setEnabled(not historical_revision)
        name = editor.metadata_labels["document_name"].text()
        if name == tr("Not available"):
            name = editor.definition_id_label.text()
        if editor._draft_kind == "new":
            self.definition_summary_label.setText(tr("New definition draft"))
        elif editor._draft_kind == "none":
            self.definition_summary_label.setText(tr("Select a Workflow definition"))
        else:
            self.definition_summary_label.setText(f"{name} · r{editor.revision_spin.value()}")
