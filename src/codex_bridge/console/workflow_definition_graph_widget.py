from __future__ import annotations

from typing import Literal

import yaml
from PySide6.QtCore import QPoint, QPointF, QSignalBlocker, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFontDatabase,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QResizeEvent,
    QTextCharFormat,
    QTextCursor,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QComboBox,
    QGraphicsEllipseItem,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsTextItem,
    QGraphicsView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr
from .workflow_definition_graph_edit import (
    build_task_fragment,
    default_call_arguments_yaml,
    get_graph_continuation,
    graph_scope_is_complete,
    list_switch_cases,
    scope_has_d5_loop_control,
    terminal_message_editor_source,
)
from .workflow_definition_graph_model import (
    WorkflowDefinitionGraph,
    WorkflowGraphNode,
    WorkflowGraphProperty,
    parse_workflow_definition_graph,
)


def _set_plain_text_without_signal(editor: QPlainTextEdit, text: str) -> None:
    blocker = QSignalBlocker(editor)
    editor.setPlainText(text)
    del blocker


class _DefinitionGraphView(QGraphicsView):
    def __init__(
        self,
        scene: QGraphicsScene,
        parent: QWidget | None = None,
        *,
        auto_fit_on_resize: bool = False,
    ) -> None:
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self._auto_fit_on_resize = auto_fit_on_resize
        self._pan_anchor: QPoint | None = None
        self._zoom = 1.0
        self._user_adjusted_view = False

    @property
    def zoom_level(self) -> float:
        return self._zoom

    def wheelEvent(self, event: QWheelEvent) -> None:
        direction = event.angleDelta().y()
        if direction == 0:
            event.ignore()
            return
        self.zoom_by(1.15 if direction > 0 else 1 / 1.15)
        event.accept()

    def zoom_by(self, factor: float) -> None:
        self._user_adjusted_view = True
        target = min(3.0, max(0.45, self._zoom * factor))
        factor = target / self._zoom
        self._zoom = target
        self.scale(factor, factor)

    def fit_graph(self) -> None:
        rect = self.scene().itemsBoundingRect().adjusted(-35, -35, 35, 35)
        if rect.isEmpty():
            rect = self.sceneRect()
        self.resetTransform()
        self._zoom = 1.0
        self._user_adjusted_view = False
        self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)
        self._zoom = min(3.0, max(0.45, self.transform().m11()))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if (
            self._auto_fit_on_resize
            and not self._user_adjusted_view
            and not self.scene().itemsBoundingRect().isEmpty()
        ):
            self.fit_graph()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan_anchor = event.position().toPoint()
            self._user_adjusted_view = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._pan_anchor is not None:
            position = event.position().toPoint()
            delta = position - self._pan_anchor
            self._pan_anchor = position
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._pan_anchor is not None and event.button() == Qt.MouseButton.MiddleButton:
            self._pan_anchor = None
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class WorkflowDefinitionGraphWidget(QWidget):
    """Local YAML graph editor with source-preserving structural operations."""

    apply_requested = Signal(str, object, str, str)
    structure_edit_requested = Signal(str, object, str)
    draft_changed = Signal()
    draft_state_changed = Signal()
    refresh_requested = Signal()
    yaml_fallback_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        presentation_mode: Literal["v1", "v2"] = "v1",
    ) -> None:
        super().__init__(parent)
        self.model: WorkflowDefinitionGraph | None = None
        self._scene_text_items: list[QGraphicsTextItem] = []
        self.current_scope_pointer = "/do"
        self._read_only = True
        self._stale = False
        self._selected_pointer: str | None = None
        self._selected_property: WorkflowGraphProperty | None = None
        self._property_fragment_baseline: str | None = None
        self._terminal_message_baseline: tuple[str, str] | None = None
        self._terminal_message_configured = False
        self._selected_property_row = -1
        self._selected_case_index: int | None = None
        self._restoring_selection = False
        self.edit_controls_panel: QWidget | None = None

        root = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        self.scope_up_button = QPushButton(tr("Up one scope"), self)
        self.scope_up_button.clicked.connect(self._go_up)
        self.scope_label = QLabel(tr("Root scope"), self)
        self.scope_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.open_child_scope_button = QPushButton(tr("Open child scope"), self)
        self.open_child_scope_button.clicked.connect(self._open_selected_child_scope)
        self.refresh_button = QPushButton(tr("Refresh graph"), self)
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        self.node_details_toggle_button = QPushButton(tr("Show node details"), self)
        self.node_details_toggle_button.setObjectName("workflowDefinitionNodeDetailsToggle")
        self.node_details_toggle_button.setCheckable(True)
        self.node_details_toggle_button.setAccessibleName(tr("Show node details"))
        self.node_details_toggle_button.toggled.connect(self.set_node_details_expanded)
        self.node_details_toggle_button.hide()
        toolbar.addWidget(self.scope_up_button)
        toolbar.addWidget(self.scope_label, 1)
        toolbar.addWidget(self.open_child_scope_button)
        toolbar.addWidget(self.refresh_button)
        toolbar.addWidget(self.node_details_toggle_button)
        root.addLayout(toolbar)

        structure_toolbar = QHBoxLayout()
        self.add_node_button = QPushButton(tr("Add node"), self)
        self.add_node_button.clicked.connect(self._add_node)
        self.rename_node_button = QPushButton(tr("Rename node"), self)
        self.rename_node_button.clicked.connect(self._rename_node)
        self.delete_node_button = QPushButton(tr("Delete node"), self)
        self.delete_node_button.clicked.connect(self._delete_node)
        self.move_node_up_button = QPushButton(tr("Move up"), self)
        self.move_node_up_button.clicked.connect(lambda: self._move_node("up"))
        self.move_node_down_button = QPushButton(tr("Move down"), self)
        self.move_node_down_button.clicked.connect(lambda: self._move_node("down"))
        for button in (
            self.add_node_button,
            self.rename_node_button,
            self.delete_node_button,
            self.move_node_up_button,
            self.move_node_down_button,
        ):
            structure_toolbar.addWidget(button)
        continuation_toolbar = QHBoxLayout()
        self.continuation_combo = QComboBox(self)
        self.continuation_combo.setMinimumContentsLength(18)
        self.continuation_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.apply_continuation_button = QPushButton(tr("Set continuation"), self)
        self.apply_continuation_button.clicked.connect(self._apply_continuation)
        continuation_toolbar.addWidget(QLabel(tr("Then"), self))
        continuation_toolbar.addWidget(self.continuation_combo, 1)
        continuation_toolbar.addWidget(self.apply_continuation_button)
        if presentation_mode == "v2":
            self.edit_controls_panel = QWidget(self)
            edit_controls_layout = QVBoxLayout(self.edit_controls_panel)
            edit_controls_layout.setContentsMargins(0, 0, 0, 0)
            edit_controls_layout.addLayout(structure_toolbar)
            edit_controls_layout.addLayout(continuation_toolbar)
            root.addWidget(self.edit_controls_panel)
        else:
            root.addLayout(structure_toolbar)
            root.addLayout(continuation_toolbar)

        self.status_label = QLabel(tr("Graph view is ready"), self)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.graph_scene = QGraphicsScene(self)
        self.graph_view = _DefinitionGraphView(
            self.graph_scene,
            self.splitter,
            auto_fit_on_resize=presentation_mode == "v2",
        )
        if presentation_mode == "v2":
            self.graph_view.setMinimumSize(180, 100)
        else:
            self.graph_view.setMinimumSize(300, 240)
        self.graph_scene.selectionChanged.connect(self._selection_changed)
        self.splitter.addWidget(self.graph_view)

        properties = QWidget(self.splitter)
        property_layout = QVBoxLayout(properties)
        self.node_identity_label = QLabel(tr("Select a node"), properties)
        self.node_identity_label.setWordWrap(True)
        property_layout.addWidget(self.node_identity_label)
        self.property_list = QListWidget(properties)
        self.property_list.currentItemChanged.connect(self._property_selection_changed)
        property_layout.addWidget(self.property_list, 1)

        self.branch_panel = QWidget(properties)
        branch_layout = QVBoxLayout(self.branch_panel)
        branch_layout.setContentsMargins(0, 0, 0, 0)
        branch_layout.addWidget(QLabel(tr("Switch cases"), self.branch_panel))
        self.branch_list = QListWidget(self.branch_panel)
        self.branch_list.setMaximumHeight(112)
        self.branch_list.currentItemChanged.connect(self._branch_selection_changed)
        branch_layout.addWidget(self.branch_list)
        branch_buttons = QHBoxLayout()
        self.add_case_button = QPushButton(tr("Add case"), self.branch_panel)
        self.add_case_button.clicked.connect(self._add_switch_case)
        self.edit_case_button = QPushButton(tr("Edit case"), self.branch_panel)
        self.edit_case_button.clicked.connect(self._edit_switch_case)
        self.delete_case_button = QPushButton(tr("Delete case"), self.branch_panel)
        self.delete_case_button.clicked.connect(self._delete_switch_case)
        for button in (self.add_case_button, self.edit_case_button, self.delete_case_button):
            branch_buttons.addWidget(button)
        branch_layout.addLayout(branch_buttons)
        self.branch_panel.setVisible(False)
        property_layout.addWidget(self.branch_panel)

        self.property_editor = QPlainTextEdit(properties)
        self.property_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.property_editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        property_layout.addWidget(self.property_editor, 1)
        property_buttons = QHBoxLayout()
        self.apply_button = QPushButton(tr("Apply property to YAML"), properties)
        self.apply_button.clicked.connect(self._apply_selected_property)
        self.discard_fragment_button = QPushButton(tr("Discard fragment"), properties)
        self.discard_fragment_button.clicked.connect(self._discard_property_fragment)
        self.yaml_fallback_button = QPushButton(tr("Edit in YAML"), properties)
        self.yaml_fallback_button.clicked.connect(self.yaml_fallback_requested.emit)
        property_buttons.addWidget(self.apply_button)
        property_buttons.addWidget(self.discard_fragment_button)
        property_buttons.addWidget(self.yaml_fallback_button)
        property_layout.addLayout(property_buttons)

        self.terminal_message_panel = QWidget(properties)
        terminal_layout = QVBoxLayout(self.terminal_message_panel)
        terminal_layout.setContentsMargins(0, 0, 0, 0)
        terminal_layout.addWidget(
            QLabel(tr("Terminal message · Markdown"), self.terminal_message_panel)
        )
        self.terminal_message_template_editor = QPlainTextEdit(self.terminal_message_panel)
        self.terminal_message_template_editor.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.WidgetWidth
        )
        terminal_layout.addWidget(self.terminal_message_template_editor, 2)
        terminal_layout.addWidget(
            QLabel(tr("Bindings · YAML or JSON"), self.terminal_message_panel)
        )
        self.terminal_message_bindings_editor = QPlainTextEdit(self.terminal_message_panel)
        self.terminal_message_bindings_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.terminal_message_bindings_editor.setFont(
            QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        )
        terminal_layout.addWidget(self.terminal_message_bindings_editor, 2)
        terminal_buttons = QHBoxLayout()
        self.apply_terminal_message_button = QPushButton(tr("Apply terminal message"), self)
        self.apply_terminal_message_button.clicked.connect(self._apply_terminal_message)
        self.discard_terminal_message_button = QPushButton(
            tr("Discard terminal message edits"), self
        )
        self.discard_terminal_message_button.clicked.connect(self._discard_terminal_message)
        self.remove_terminal_message_button = QPushButton(tr("Remove terminal message"), self)
        self.remove_terminal_message_button.clicked.connect(self._remove_terminal_message)
        terminal_buttons.addWidget(self.apply_terminal_message_button)
        terminal_buttons.addWidget(self.discard_terminal_message_button)
        terminal_buttons.addWidget(self.remove_terminal_message_button)
        terminal_layout.addLayout(terminal_buttons)
        self.terminal_message_panel.setVisible(False)
        property_layout.addWidget(self.terminal_message_panel, 1)
        self.properties_panel = properties
        self.splitter.addWidget(properties)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        root.addWidget(self.splitter, 1)
        self.property_editor.textChanged.connect(self._property_editor_changed)
        self.terminal_message_template_editor.textChanged.connect(
            self._terminal_message_editor_changed
        )
        self.terminal_message_bindings_editor.textChanged.connect(
            self._terminal_message_editor_changed
        )
        self._update_property_controls()

    def set_v2_presentation(self, enabled: bool) -> None:
        """Keep the graph dominant in V2 while retaining its existing inspector."""
        self.node_details_toggle_button.setVisible(enabled)
        self.node_details_toggle_button.setChecked(False)
        self.set_node_details_expanded(False)
        if self.edit_controls_panel is not None:
            self.edit_controls_panel.setVisible(not enabled)

    def set_edit_controls_expanded(self, expanded: bool) -> None:
        if self.edit_controls_panel is not None:
            self.edit_controls_panel.setVisible(expanded)

    def set_node_details_expanded(self, expanded: bool) -> None:
        self.properties_panel.setVisible(expanded)
        label = tr("Hide node details") if expanded else tr("Show node details")
        self.node_details_toggle_button.setText(label)
        self.node_details_toggle_button.setAccessibleName(label)
        if expanded:
            available = max(600, self.splitter.width())
            self.splitter.setSizes([round(available * 0.68), round(available * 0.32)])

    def set_source(self, source_yaml: str) -> bool:
        if self.has_unapplied_property_fragment:
            self.status_label.setText(tr("Apply or discard the property fragment first"))
            return False
        prior_scope = self.current_scope_pointer
        self.model = parse_workflow_definition_graph(source_yaml)
        self._stale = False
        if self.model.error is not None:
            self.current_scope_pointer = "/do"
            if self.model.error == "empty_source":
                self.status_label.setText(tr("Enter Workflow YAML to build the graph"))
            else:
                self.status_label.setText(tr("Graph fallback required · {p0}", p0=self.model.error))
        else:
            if not any(scope.pointer == prior_scope for scope in self.model.scopes):
                self.current_scope_pointer = "/do"
            else:
                self.current_scope_pointer = prior_scope
            reason = ", ".join(self.model.reasons)
            self.status_label.setText(
                tr("Graph is partial · {p0}", p0=reason) if reason else tr("Graph view is ready")
            )
        self._selected_pointer = None
        self._selected_property = None
        self._property_fragment_baseline = None
        self._terminal_message_baseline = None
        self._selected_property_row = -1
        self._selected_case_index = None
        self._rebuild()
        return True

    def mark_source_stale(self) -> None:
        self._stale = True
        self.status_label.setText(tr("Draft changed · refresh the graph view"))
        self.open_child_scope_button.setEnabled(False)
        self._update_property_controls()

    def set_read_only(self, read_only: bool) -> None:
        self._read_only = read_only
        self._update_property_controls()

    def select_node(self, pointer: str) -> bool:
        if self.has_unapplied_property_fragment and pointer != self._selected_pointer:
            self.status_label.setText(tr("Apply or discard the property fragment first"))
            return False
        item = self.node_items.get(pointer)
        if item is None:
            return False
        self.graph_scene.clearSelection()
        item.setSelected(True)
        self.graph_scene.setFocus()
        return True

    def refresh(self) -> None:
        if self.model is not None and not self.has_unapplied_property_fragment:
            source = self.model.source_yaml
            self.set_source(source)
        elif self.has_unapplied_property_fragment:
            self.status_label.setText(tr("Apply or discard the property fragment first"))

    def clear_unapplied_property_fragment(self) -> None:
        self._selected_property = None
        self._property_fragment_baseline = None
        self._selected_property_row = -1
        _set_plain_text_without_signal(self.property_editor, "")
        self._update_property_controls()

    @property
    def node_items(self) -> dict[str, QGraphicsItem]:
        return {
            item.data(0): item
            for item in self.graph_scene.items()
            if isinstance(item, QGraphicsItem) and isinstance(item.data(0), str)
        }

    def _rebuild(self) -> None:
        self.graph_scene.clear()
        self._scene_text_items.clear()
        self.property_list.clear()
        self.branch_list.clear()
        _set_plain_text_without_signal(self.property_editor, "")
        self._selected_pointer = None
        self._selected_property = None
        self._terminal_message_baseline = None
        self._terminal_message_configured = False
        self._show_terminal_message_editor(False)
        self._selected_case_index = None
        model = self.model
        if model is None or model.error is not None:
            self.scope_label.setText(tr("No graph structure to display"))
            self.scope_up_button.setEnabled(False)
            self.open_child_scope_button.setEnabled(False)
            self.branch_panel.setVisible(False)
            self._update_property_controls()
            return
        scope = next(
            (item for item in model.scopes if item.pointer == self.current_scope_pointer), None
        )
        if scope is None:
            self.current_scope_pointer = "/do"
            scope = next((item for item in model.scopes if item.pointer == "/do"), None)
        if scope is None:
            self.status_label.setText(tr("No graph structure to display"))
            self.branch_panel.setVisible(False)
            self._update_property_controls()
            return

        self.scope_label.setText(tr("Scope · {p0}", p0=scope.pointer))
        self.scope_up_button.setEnabled(scope.parent_pointer is not None)
        self.open_child_scope_button.setEnabled(False)
        node_map = {node.pointer: node for node in model.nodes}
        items: dict[str, QGraphicsItem] = {}
        width = 218.0
        height = 76.0
        x_gap = 42.0
        y_gap = 26.0
        columns = 2 if len(scope.node_pointers) > 8 else 1
        for index, pointer in enumerate(scope.node_pointers):
            node = node_map.get(pointer)
            if node is None:
                continue
            column = index % columns
            row = index // columns
            rect = QGraphicsRectItem(0.0, 0.0, width, height)
            rect.setBrush(QBrush(QColor("#edf4fb")))
            rect.setPen(QPen(QColor("#3f6484"), 1.4))
            rect.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
            rect.setData(0, node.pointer)
            rect.setToolTip(f"{node.operation} · {node.pointer}")
            rect.setPos(column * (width + x_gap), row * (height + y_gap))
            label = node.name
            if node.loop_mode is not None:
                label += f"  [{node.loop_mode}]"
            if node.child_scope is not None:
                child_count = len(model.scope(node.child_scope).node_pointers)
                label += tr("\n{p0} child tasks", p0=child_count)
            if node.call_target is not None:
                label += f"\n{node.call_target}"
            text = QGraphicsTextItem(rect)
            text.setPlainText(label)
            text.setTextWidth(width - 16)
            node_text_color = QColor("#172a3b")
            text.setDefaultTextColor(node_text_color)
            cursor = QTextCursor(text.document())
            cursor.select(QTextCursor.SelectionType.Document)
            text_format = QTextCharFormat()
            text_format.setForeground(node_text_color)
            cursor.mergeCharFormat(text_format)
            text.setPos(8, 7)
            text.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self._scene_text_items.append(text)
            items[node.pointer] = rect
            self.graph_scene.addItem(rect)

        if scope.node_pointers:
            first_item = items.get(scope.node_pointers[0])
            last_item = items.get(scope.node_pointers[-1])
            if first_item is not None and last_item is not None:
                entry_id = f"@scope:{scope.pointer}:entry"
                exit_id = f"@scope:{scope.pointer}:exit"
                marker_pen = QPen(QColor("#476c52"))
                marker_brush = QBrush(QColor("#e5f3e9"))
                entry_marker = QGraphicsEllipseItem(0.0, 0.0, 16.0, 16.0)
                entry_marker.setPen(marker_pen)
                entry_marker.setBrush(marker_brush)
                entry_marker.setPos(
                    first_item.sceneBoundingRect().left() - 34,
                    first_item.sceneBoundingRect().center().y() - 8,
                )
                self.graph_scene.addItem(entry_marker)
                exit_marker = QGraphicsEllipseItem(0.0, 0.0, 16.0, 16.0)
                exit_marker.setPen(marker_pen)
                exit_marker.setBrush(marker_brush)
                if scope.pointer == "/do":
                    exit_marker.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
                    exit_marker.setData(0, exit_id)
                rightmost = max(item.sceneBoundingRect().right() for item in items.values())
                exit_marker.setPos(
                    rightmost + 36,
                    last_item.sceneBoundingRect().center().y() - 8,
                )
                self.graph_scene.addItem(exit_marker)
                items[entry_id] = entry_marker
                items[exit_id] = exit_marker
                entry_label = self.graph_scene.addText(tr("Entry"))
                self._scene_text_items.append(entry_label)
                entry_label.setPos(entry_marker.x() - 4, entry_marker.y() - 19)
                entry_label.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
                exit_label = self.graph_scene.addText(tr("Exit"))
                self._scene_text_items.append(exit_label)
                exit_label.setPos(exit_marker.x() - 2, exit_marker.y() - 19)
                exit_label.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

        for edge in model.edges:
            source_item = items.get(edge.source)
            target_item = items.get(edge.target)
            if source_item is None or target_item is None:
                continue
            source_rect = source_item.sceneBoundingRect()
            target_rect = target_item.sceneBoundingRect()
            start = QPointF(source_rect.right(), source_rect.center().y())
            end = QPointF(target_rect.left(), target_rect.center().y())
            path = QPainterPath(start)
            if abs(start.y() - end.y()) > 1:
                midpoint = (start.x() + end.x()) / 2
                path.lineTo(midpoint, start.y())
                path.lineTo(midpoint, end.y())
            path.lineTo(end)
            edge_item = QGraphicsPathItem(path)
            color = QColor("#7b8994") if edge.kind != "branch" else QColor("#996c20")
            style = Qt.PenStyle.DashLine if "loop" in edge.kind else Qt.PenStyle.SolidLine
            edge_item.setPen(QPen(color, 1.4, style))
            edge_item.setZValue(-1)
            self.graph_scene.addItem(edge_item)
            if edge.label:
                label_item = self.graph_scene.addText(edge.label)
                self._scene_text_items.append(label_item)
                label_item.setDefaultTextColor(color)
                label_item.setPos((start.x() + end.x()) / 2, (start.y() + end.y()) / 2 - 16)
        if not items:
            empty_label = self.graph_scene.addText(tr("This scope has no recognized tasks"))
            self._scene_text_items.append(empty_label)
        self.graph_scene.setSceneRect(
            self.graph_scene.itemsBoundingRect().adjusted(-25, -25, 25, 25)
        )
        self.graph_view.fit_graph()
        self.branch_panel.setVisible(False)
        self._update_property_controls()

    def _selection_changed(self) -> None:
        if self._restoring_selection:
            return
        selected = next(
            (
                item.data(0)
                for item in self.graph_scene.selectedItems()
                if isinstance(item.data(0), str)
            ),
            None,
        )
        if self.has_unapplied_property_fragment and selected != self._selected_pointer:
            self._restoring_selection = True
            self.graph_scene.clearSelection()
            prior = self.node_items.get(self._selected_pointer or "")
            if prior is not None:
                prior.setSelected(True)
            self._restoring_selection = False
            self.status_label.setText(tr("Apply or discard the property fragment first"))
            return
        self._selected_pointer = selected
        self._selected_property = None
        self._property_fragment_baseline = None
        self._terminal_message_baseline = None
        self._selected_property_row = -1
        self.property_list.clear()
        _set_plain_text_without_signal(self.property_editor, "")
        model = self.model
        if selected is None or model is None:
            self.node_identity_label.setText(tr("Select a node"))
            self.open_child_scope_button.setEnabled(False)
            self._show_terminal_message_editor(False)
            self._update_property_controls()
            return
        if selected == "@scope:/do:exit" and self.current_scope_pointer == "/do":
            self.node_identity_label.setText(tr("Workflow root exit"))
            self.open_child_scope_button.setEnabled(False)
            self._show_terminal_message_editor(True)
            values = terminal_message_editor_source(model, current_source=model.source_yaml)
            if isinstance(values, tuple):
                template, bindings, configured = values
                self._terminal_message_configured = configured
                _set_plain_text_without_signal(self.terminal_message_template_editor, template)
                _set_plain_text_without_signal(self.terminal_message_bindings_editor, bindings)
                self._terminal_message_baseline = (template, bindings)
            else:
                self.status_label.setText(
                    tr(
                        "Terminal message cannot be edited · {p0}",
                        p0=values.error or "invalid source",
                    )
                )
                self._terminal_message_baseline = ("", "{}\n")
            self._update_property_controls()
            return
        self._show_terminal_message_editor(False)
        node = model.node(selected)
        identity = f"{node.name} · {node.pointer}\n{node.operation}"
        if node.loop_mode is not None:
            identity += f" · {node.loop_mode}"
        self.node_identity_label.setText(identity)
        self.open_child_scope_button.setEnabled(node.child_scope is not None and not self._stale)
        for prop in node.properties:
            item = QListWidgetItem(prop.label)
            item.setData(Qt.ItemDataRole.UserRole, prop.path)
            if not prop.editable:
                item.setText(tr("{p0} · YAML fallback", p0=prop.label))
                item.setToolTip(
                    tr("This property needs YAML editing · {p0}", p0=prop.reason or "unsupported")
                )
            self.property_list.addItem(item)
        if self.property_list.count() > 0:
            self.property_list.setCurrentRow(0)
        self._refresh_switch_cases(node.pointer)
        self._refresh_continuation(node.pointer)
        self._update_property_controls()

    def _property_selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if self._restoring_selection:
            return
        path = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        if (
            self._property_fragment_dirty
            and self._selected_property is not None
            and path != self._selected_property.path
        ):
            self._restoring_selection = True
            self.property_list.setCurrentRow(self._selected_property_row)
            self._restoring_selection = False
            self.status_label.setText(tr("Apply or discard the property fragment first"))
            return
        self._selected_property = None
        self._property_fragment_baseline = None
        self._selected_property_row = -1
        _set_plain_text_without_signal(self.property_editor, "")
        model = self.model
        if model is not None and self._selected_pointer is not None and isinstance(path, tuple):
            node = model.node(self._selected_pointer)
            self._selected_property = next(
                (prop for prop in node.properties if prop.path == path), None
            )
        if self._selected_property is not None:
            _set_plain_text_without_signal(self.property_editor, self._selected_property.fragment)
            self._property_fragment_baseline = self._selected_property.fragment
            self._selected_property_row = self.property_list.currentRow()
        self._update_property_controls()

    def _property_editor_changed(self) -> None:
        self.draft_changed.emit()
        self._update_property_controls()

    def _terminal_message_editor_changed(self) -> None:
        self.draft_changed.emit()
        self._update_property_controls()

    @property
    def _property_fragment_dirty(self) -> bool:
        return (
            self._property_fragment_baseline is not None
            and self.property_editor.toPlainText() != self._property_fragment_baseline
        )

    @property
    def _terminal_message_dirty(self) -> bool:
        return (
            self._terminal_message_baseline is not None
            and (
                self.terminal_message_template_editor.toPlainText(),
                self.terminal_message_bindings_editor.toPlainText(),
            )
            != self._terminal_message_baseline
        )

    @property
    def has_unapplied_property_fragment(self) -> bool:
        return self._property_fragment_dirty or self._terminal_message_dirty

    def _discard_property_fragment(self) -> None:
        if self._selected_property is not None:
            _set_plain_text_without_signal(self.property_editor, self._selected_property.fragment)
            self._property_fragment_baseline = self._selected_property.fragment
        self.status_label.setText(tr("Property fragment discarded"))
        self._update_property_controls()
        self.draft_state_changed.emit()

    def clear_unapplied_terminal_message(self) -> None:
        self._terminal_message_baseline = None
        self._update_property_controls()

    def _discard_terminal_message(self) -> None:
        if self._terminal_message_baseline is not None:
            template, bindings = self._terminal_message_baseline
            _set_plain_text_without_signal(self.terminal_message_template_editor, template)
            _set_plain_text_without_signal(self.terminal_message_bindings_editor, bindings)
        self.status_label.setText(tr("Terminal message edits discarded"))
        self._update_property_controls()
        self.draft_state_changed.emit()

    def _apply_terminal_message(self) -> None:
        model = self.model
        if (
            model is None
            or self._selected_pointer != "@scope:/do:exit"
            or self._read_only
            or self._stale
            or not self._terminal_message_dirty
        ):
            return
        try:
            bindings = yaml.safe_load(self.terminal_message_bindings_editor.toPlainText())
        except (yaml.YAMLError, ValueError, TypeError):
            self.status_label.setText(tr("Bindings must be valid YAML or JSON"))
            return
        if type(bindings) is not dict:
            self.status_label.setText(tr("Bindings must be a YAML or JSON mapping"))
            return
        settings = {
            "version": 1,
            "template": self.terminal_message_template_editor.toPlainText(),
            "bindings": bindings,
        }
        self.structure_edit_requested.emit(
            "set_terminal_message",
            {"settings": settings},
            model.source_yaml,
        )

    def _remove_terminal_message(self) -> None:
        model = self.model
        if (
            model is None
            or self._selected_pointer != "@scope:/do:exit"
            or self._read_only
            or self._stale
            or not self._terminal_message_configured
            or self._terminal_message_dirty
        ):
            return
        self.structure_edit_requested.emit(
            "set_terminal_message",
            {"settings": None},
            model.source_yaml,
        )

    def _show_terminal_message_editor(self, visible: bool) -> None:
        for widget in (
            self.property_list,
            self.property_editor,
            self.apply_button,
            self.discard_fragment_button,
            self.yaml_fallback_button,
        ):
            widget.setVisible(not visible)
        self.terminal_message_panel.setVisible(visible)

    def _apply_selected_property(self) -> None:
        model = self.model
        prop = self._selected_property
        pointer = self._selected_pointer
        if model is None or prop is None or pointer is None or not prop.editable:
            return
        self.apply_requested.emit(
            pointer,
            prop.path,
            self.property_editor.toPlainText(),
            model.source_yaml,
        )

    def _open_selected_child_scope(self) -> None:
        model = self.model
        pointer = self._selected_pointer
        if model is None or pointer is None or self.has_unapplied_property_fragment:
            if self.has_unapplied_property_fragment:
                self.status_label.setText(tr("Apply or discard the property fragment first"))
            return
        child_scope = model.node(pointer).child_scope
        if child_scope is not None:
            self.current_scope_pointer = child_scope
            self._rebuild()

    def _go_up(self) -> None:
        model = self.model
        if model is None or self.has_unapplied_property_fragment:
            if self.has_unapplied_property_fragment:
                self.status_label.setText(tr("Apply or discard the property fragment first"))
            return
        scope = model.scope(self.current_scope_pointer)
        if scope.parent_pointer is not None:
            self.current_scope_pointer = scope.parent_pointer
            self._rebuild()

    def _refresh_continuation(self, node_pointer: str) -> None:
        model = self.model
        source = model.source_yaml if model is not None else ""
        if model is None:
            self.continuation_combo.clear()
            return
        try:
            node = model.node(node_pointer)
            scope = model.scope(node.scope_pointer)
        except KeyError:
            self.continuation_combo.clear()
            return
        current = get_graph_continuation(model, node_pointer, current_source=source)
        values = ["continue", "exit"]
        for pointer in scope.node_pointers:
            candidate = model.node(pointer).name
            if candidate not in values:
                values.append(candidate)
        self.continuation_combo.clear()
        self.continuation_combo.addItems(values)
        index = self.continuation_combo.findText(current or "continue")
        self.continuation_combo.setCurrentIndex(index if index >= 0 else 0)

    def _refresh_switch_cases(self, node_pointer: str) -> None:
        model = self.model
        self.branch_list.clear()
        self._selected_case_index = None
        if model is None:
            self.branch_panel.setVisible(False)
            return
        try:
            node = model.node(node_pointer)
        except KeyError:
            self.branch_panel.setVisible(False)
            return
        if node.operation != "switch":
            self.branch_panel.setVisible(False)
            return
        cases = list_switch_cases(model, node_pointer, current_source=model.source_yaml)
        for case in cases:
            target = case.target if case.target is not None else tr("Missing target")
            label = tr("{p0} → {p1}", p0=case.name, p1=target)
            if case.is_default:
                label += f" · {tr('Default')}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, case.index)
            self.branch_list.addItem(item)
        self.branch_panel.setVisible(True)
        if self.branch_list.count():
            self.branch_list.setCurrentRow(0)

    def _branch_selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        index = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        if self.has_unapplied_property_fragment and index != self._selected_case_index:
            self._restoring_selection = True
            self.branch_list.setCurrentRow(self._selected_case_index or 0)
            self._restoring_selection = False
            self.status_label.setText(tr("Apply or discard the property fragment first"))
            return
        self._selected_case_index = index if type(index) is int else None
        self._update_structure_controls()

    def _update_structure_controls(self) -> None:
        model = self.model
        source = model.source_yaml if model is not None else ""
        can_edit = (
            model is not None
            and model.error is None
            and not self._read_only
            and not self._stale
            and not self.has_unapplied_property_fragment
        )
        scope_complete = bool(
            can_edit
            and model is not None
            and graph_scope_is_complete(model, self.current_scope_pointer, current_source=source)
        )
        selected_node = None
        if model is not None and self._selected_pointer is not None:
            try:
                selected_node = model.node(self._selected_pointer)
            except KeyError:
                selected_node = None
        selected_here = (
            selected_node is not None and selected_node.scope_pointer == self.current_scope_pointer
        )
        self.add_node_button.setEnabled(scope_complete)
        self.rename_node_button.setEnabled(bool(can_edit and selected_here))
        self.delete_node_button.setEnabled(bool(can_edit and selected_here))
        self.move_node_up_button.setEnabled(
            bool(
                can_edit and selected_here and selected_node is not None and selected_node.order > 0
            )
        )
        scope_count = 0
        if model is not None:
            try:
                scope_count = len(model.scope(self.current_scope_pointer).node_pointers)
            except KeyError:
                pass
        self.move_node_down_button.setEnabled(
            bool(
                can_edit
                and selected_here
                and selected_node is not None
                and selected_node.order + 1 < scope_count
            )
        )
        show_continuation = bool(
            selected_here and selected_node is not None and selected_node.operation != "switch"
        )
        self.continuation_combo.setVisible(show_continuation)
        self.apply_continuation_button.setVisible(show_continuation)
        self.apply_continuation_button.setEnabled(bool(can_edit and show_continuation))
        is_switch = bool(
            selected_here and selected_node is not None and selected_node.operation == "switch"
        )
        self.branch_panel.setVisible(is_switch)
        self.add_case_button.setEnabled(bool(can_edit and is_switch))
        self.edit_case_button.setEnabled(
            bool(can_edit and is_switch and self._selected_case_index is not None)
        )
        self.delete_case_button.setEnabled(
            bool(can_edit and is_switch and self._selected_case_index is not None)
        )

    def _emit_structure_edit(self, action: str, payload: dict[str, object]) -> None:
        model = self.model
        if model is None or self._read_only or self._stale or self.has_unapplied_property_fragment:
            if self.has_unapplied_property_fragment:
                self.status_label.setText(tr("Apply or discard the property fragment first"))
            return
        self.structure_edit_requested.emit(action, payload, model.source_yaml)

    def add_task_with_template(
        self,
        name: str,
        template: str,
        *,
        call_target: str = "mock-job",
        call_arguments_yaml: str | None = None,
        definition_id: str = "00000000-0000-4000-8000-000000000001",
        revision: int = 1,
        raw_spec_yaml: str | None = None,
    ) -> bool:
        model = self.model
        if (
            model is None
            or not graph_scope_is_complete(
                model, self.current_scope_pointer, current_source=model.source_yaml
            )
            or self._read_only
            or self._stale
            or self.has_unapplied_property_fragment
        ):
            self.status_label.setText(
                tr("Current scope cannot be structurally edited · {p0}", p0="partial_scope")
            )
            return False
        try:
            fragment = build_task_fragment(
                name,
                template,
                call_target=call_target,
                call_arguments_yaml=call_arguments_yaml,
                definition_id=definition_id,
                revision=revision,
                loop_is_d5=scope_has_d5_loop_control(
                    model, self.current_scope_pointer, current_source=model.source_yaml
                ),
                raw_spec_yaml=raw_spec_yaml,
            )
        except (ValueError, yaml.YAMLError) as exc:
            self.status_label.setText(
                tr("Graph edit was not applied · {p0}", p0=str(exc) or "invalid task")
            )
            return False
        selected = self._selected_pointer
        try:
            if (
                selected is not None
                and model.node(selected).scope_pointer != self.current_scope_pointer
            ):
                selected = None
        except KeyError:
            selected = None
        self._emit_structure_edit(
            "add_task",
            {
                "scope_pointer": self.current_scope_pointer,
                "task_fragment": fragment,
                "after_node_pointer": selected,
            },
        )
        return True

    def _add_node(self) -> None:
        name, accepted = QInputDialog.getText(self, tr("Add node"), tr("Task name"))
        if not accepted:
            return
        templates = [
            ("set", tr("Set value")),
            ("call", tr("Call target…")),
            ("do", tr("Nested do scope")),
            ("for", tr("For loop")),
            ("switch", tr("Switch")),
            ("while", tr("D5 while loop")),
            ("repeat-until", tr("D5 repeat-until loop")),
            ("child-workflow", tr("D6 child workflow call")),
            ("raw", tr("Raw task specification YAML")),
        ]
        model = self.model
        if model is not None and scope_has_d5_loop_control(
            model, self.current_scope_pointer, current_source=model.source_yaml
        ):
            templates.extend(
                (("break", tr("Break enclosing loop")), ("continue", tr("Continue enclosing loop")))
            )
        labels = [label for _kind, label in templates]
        label, accepted = QInputDialog.getItem(
            self, tr("Add node"), tr("Task template"), labels, 0, False
        )
        if not accepted:
            return
        template = next(kind for kind, title in templates if title == label)
        call_target = "mock-job"
        call_arguments_yaml: str | None = None
        definition_id = "00000000-0000-4000-8000-000000000001"
        revision = 1
        raw_spec_yaml: str | None = None
        if template == "call":
            call_targets = [
                "mock-job",
                "codexbridge-agent",
                "codexbridge-variable",
                "codexbridge-git",
                "codex-job",
            ]
            call_target, accepted = QInputDialog.getItem(
                self,
                tr("Call target"),
                tr("Select an existing call target"),
                call_targets,
                0,
                False,
            )
            if not accepted:
                return
            selected_call_target = call_target
            call_target = selected_call_target
            if call_target != "mock-job":
                arguments, accepted = QInputDialog.getMultiLineText(
                    self,
                    tr("Call arguments"),
                    tr("Call with arguments YAML map"),
                    default_call_arguments_yaml(call_target),
                )
                if not accepted:
                    return
                call_arguments_yaml = arguments
        elif template == "child-workflow":
            definition_id, accepted = QInputDialog.getText(
                self,
                tr("Child definition ID"),
                tr("Saved child definition UUID"),
                text="00000000-0000-4000-8000-000000000001",
            )
            if not accepted:
                return
            revision, accepted = QInputDialog.getInt(
                self, tr("Child revision"), tr("Pinned revision"), 1, 1, 2_147_483_647
            )
            if not accepted:
                return
            selected_definition_id = definition_id
            selected_revision = revision
            definition_id = selected_definition_id
            revision = selected_revision
        elif template == "raw":
            raw_spec, accepted = QInputDialog.getMultiLineText(
                self,
                tr("Raw task specification"),
                tr("Enter one task specification mapping"),
                'set: "${ null }"',
            )
            if not accepted:
                return
            raw_spec_yaml = raw_spec
        self.add_task_with_template(
            name,
            template,
            call_target=call_target,
            call_arguments_yaml=call_arguments_yaml,
            definition_id=definition_id,
            revision=revision,
            raw_spec_yaml=raw_spec_yaml,
        )

    def _selected_node(self) -> WorkflowGraphNode | None:
        if self.model is None or self._selected_pointer is None:
            return None
        try:
            return self.model.node(self._selected_pointer)
        except KeyError:
            return None

    def _rename_node(self) -> None:
        node = self._selected_node()
        if node is None:
            return
        name, accepted = QInputDialog.getText(
            self, tr("Rename node"), tr("Task name"), text=node.name
        )
        if accepted:
            self._emit_structure_edit(
                "rename_task", {"node_pointer": node.pointer, "new_name": name}
            )

    def _delete_node(self) -> None:
        node = self._selected_node()
        if node is None or self.model is None:
            return
        child_count = (
            len(self.model.scope(node.child_scope).node_pointers)
            if node.child_scope is not None
            else 0
        )
        message = (
            tr("Delete node {p0} and its {p1} child tasks?", p0=node.name, p1=child_count)
            if child_count
            else tr("Delete node {p0}?", p0=node.name)
        )
        answer = QMessageBox.question(
            self,
            tr("Delete node"),
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._emit_structure_edit("delete_task", {"node_pointer": node.pointer})

    def _move_node(self, direction: str) -> None:
        node = self._selected_node()
        if node is not None:
            self._emit_structure_edit(
                "move_task", {"node_pointer": node.pointer, "direction": direction}
            )

    def _apply_continuation(self) -> None:
        node = self._selected_node()
        target = self.continuation_combo.currentText()
        if node is not None:
            self._emit_structure_edit(
                "set_continuation", {"node_pointer": node.pointer, "directive": target}
            )

    def _ask_target(self, current: str = "exit") -> str | None:
        if self.model is None:
            return None
        try:
            scope = self.model.scope(self.current_scope_pointer)
        except KeyError:
            return None
        values = ["continue", "exit"]
        values.extend(
            node.name
            for node in (self.model.node(pointer) for pointer in scope.node_pointers)
            if node.name not in values
        )
        current_index = values.index(current) if current in values else 0
        selected, accepted = QInputDialog.getItem(
            self, tr("Branch target"), tr("Same-scope target"), values, current_index, False
        )
        return selected if accepted else None

    def _add_switch_case(self) -> None:
        node = self._selected_node()
        if node is None:
            return
        case_name, accepted = QInputDialog.getText(self, tr("Add switch case"), tr("Case name"))
        if not accepted:
            return
        expression, accepted = QInputDialog.getText(
            self,
            tr("Add switch case"),
            tr("When expression (blank for default)"),
            text="${ true }",
        )
        if not accepted:
            return
        target = self._ask_target()
        if target is None:
            return
        self._emit_structure_edit(
            "add_switch_case",
            {
                "node_pointer": node.pointer,
                "case_name": case_name,
                "when_expression": expression or None,
                "target": target,
            },
        )

    def _edit_switch_case(self) -> None:
        node = self._selected_node()
        model = self.model
        index = self._selected_case_index
        if node is None or model is None or index is None:
            return
        cases = list_switch_cases(model, node.pointer, current_source=model.source_yaml)
        if not 0 <= index < len(cases):
            return
        case = cases[index]
        expression, accepted = QInputDialog.getText(
            self,
            tr("Edit switch case"),
            tr("When expression (blank for default)"),
            text=case.when_expression or "",
        )
        if not accepted:
            return
        target = self._ask_target(case.target or "exit")
        if target is None:
            return
        self._emit_structure_edit(
            "edit_switch_case",
            {
                "node_pointer": node.pointer,
                "case_index": index,
                "when_expression": expression or None,
                "target": target,
            },
        )

    def _delete_switch_case(self) -> None:
        node = self._selected_node()
        index = self._selected_case_index
        if node is None or index is None:
            return
        answer = QMessageBox.question(
            self,
            tr("Delete switch case"),
            tr("Delete the selected switch case?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._emit_structure_edit(
                "delete_switch_case", {"node_pointer": node.pointer, "case_index": index}
            )

    def _update_property_controls(self) -> None:
        prop = self._selected_property
        is_terminal_message = (
            self._selected_pointer == "@scope:/do:exit" and self.current_scope_pointer == "/do"
        )
        editable = (
            prop is not None
            and prop.editable
            and not self._read_only
            and not self._stale
            and self.model is not None
            and self.model.error is None
        )
        self.property_editor.setReadOnly(not bool(editable))
        self.apply_button.setEnabled(bool(editable))
        self.discard_fragment_button.setEnabled(self._property_fragment_dirty)
        self.yaml_fallback_button.setEnabled(
            self.model is not None and not self._property_fragment_dirty
        )
        self._update_structure_controls()
        terminal_editable = bool(is_terminal_message and not self._read_only and not self._stale)
        self.terminal_message_template_editor.setReadOnly(not terminal_editable)
        self.terminal_message_bindings_editor.setReadOnly(not terminal_editable)
        self.apply_terminal_message_button.setEnabled(
            bool(terminal_editable and self._terminal_message_dirty)
        )
        self.discard_terminal_message_button.setEnabled(
            bool(is_terminal_message and self._terminal_message_dirty)
        )
        self.remove_terminal_message_button.setEnabled(
            bool(
                terminal_editable
                and self._terminal_message_configured
                and not self._terminal_message_dirty
            )
        )
