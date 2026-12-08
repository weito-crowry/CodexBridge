from __future__ import annotations

from PySide6.QtCore import QPoint, QPointF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFontDatabase,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QGraphicsEllipseItem,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsTextItem,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr
from .workflow_definition_graph_model import (
    WorkflowDefinitionGraph,
    WorkflowGraphProperty,
    parse_workflow_definition_graph,
)


class _DefinitionGraphView(QGraphicsView):
    def __init__(self, scene: QGraphicsScene, parent: QWidget | None = None) -> None:
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self._pan_anchor: QPoint | None = None
        self._zoom = 1.0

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
        self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)
        self._zoom = min(3.0, max(0.45, self.transform().m11()))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan_anchor = event.position().toPoint()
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
    """Local, read-only graph view plus source-span property editing controls."""

    apply_requested = Signal(str, object, str, str)
    refresh_requested = Signal()
    yaml_fallback_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model: WorkflowDefinitionGraph | None = None
        self.current_scope_pointer = "/do"
        self._read_only = True
        self._stale = False
        self._selected_pointer: str | None = None
        self._selected_property: WorkflowGraphProperty | None = None
        self._property_fragment_baseline: str | None = None
        self._selected_property_row = -1
        self._restoring_selection = False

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
        toolbar.addWidget(self.scope_up_button)
        toolbar.addWidget(self.scope_label, 1)
        toolbar.addWidget(self.open_child_scope_button)
        toolbar.addWidget(self.refresh_button)
        root.addLayout(toolbar)

        self.status_label = QLabel(tr("Graph view is ready"), self)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.graph_scene = QGraphicsScene(self)
        self.graph_view = _DefinitionGraphView(self.graph_scene, self.splitter)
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
        self.splitter.addWidget(properties)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        root.addWidget(self.splitter, 1)
        self.property_editor.textChanged.connect(self._property_editor_changed)
        self._update_property_controls()

    def set_source(self, source_yaml: str) -> None:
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
        self._selected_property_row = -1
        self._rebuild()

    def mark_source_stale(self) -> None:
        self._stale = True
        self.status_label.setText(tr("Draft changed · refresh the graph view"))
        self.open_child_scope_button.setEnabled(False)
        self._update_property_controls()

    def set_read_only(self, read_only: bool) -> None:
        self._read_only = read_only
        self._update_property_controls()

    def select_node(self, pointer: str) -> bool:
        item = self.node_items.get(pointer)
        if item is None:
            return False
        self.graph_scene.clearSelection()
        item.setSelected(True)
        self.graph_scene.setFocus()
        return True

    def refresh(self) -> None:
        if self.model is not None:
            source = self.model.source_yaml
            self.set_source(source)

    @property
    def node_items(self) -> dict[str, QGraphicsRectItem]:
        return {
            item.data(0): item
            for item in self.graph_scene.items()
            if isinstance(item, QGraphicsRectItem) and isinstance(item.data(0), str)
        }

    def _rebuild(self) -> None:
        self.graph_scene.clear()
        self.property_list.clear()
        self.property_editor.clear()
        self._selected_pointer = None
        self._selected_property = None
        model = self.model
        if model is None or model.error is not None:
            self.scope_label.setText(tr("No graph structure to display"))
            self.scope_up_button.setEnabled(False)
            self.open_child_scope_button.setEnabled(False)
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
            text = QGraphicsTextItem(label, rect)
            text.setTextWidth(width - 16)
            text.setDefaultTextColor(QColor("#172a3b"))
            text.setPos(8, 7)
            text.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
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
                rightmost = max(item.sceneBoundingRect().right() for item in items.values())
                exit_marker.setPos(
                    rightmost + 36,
                    last_item.sceneBoundingRect().center().y() - 8,
                )
                self.graph_scene.addItem(exit_marker)
                items[entry_id] = entry_marker
                items[exit_id] = exit_marker
                entry_label = self.graph_scene.addText(tr("Entry"))
                entry_label.setPos(entry_marker.x() - 4, entry_marker.y() - 19)
                entry_label.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
                exit_label = self.graph_scene.addText(tr("Exit"))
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
                label_item.setDefaultTextColor(color)
                label_item.setPos((start.x() + end.x()) / 2, (start.y() + end.y()) / 2 - 16)
        if not items:
            self.graph_scene.addText(tr("This scope has no recognized tasks"))
        self.graph_scene.setSceneRect(
            self.graph_scene.itemsBoundingRect().adjusted(-25, -25, 25, 25)
        )
        self.graph_view.fit_graph()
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
        if self._property_fragment_dirty and selected != self._selected_pointer:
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
        self._selected_property_row = -1
        self.property_list.clear()
        self.property_editor.clear()
        model = self.model
        if selected is None or model is None:
            self.node_identity_label.setText(tr("Select a node"))
            self.open_child_scope_button.setEnabled(False)
            self._update_property_controls()
            return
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
        self.property_editor.clear()
        model = self.model
        if model is not None and self._selected_pointer is not None and isinstance(path, tuple):
            node = model.node(self._selected_pointer)
            self._selected_property = next(
                (prop for prop in node.properties if prop.path == path), None
            )
        if self._selected_property is not None:
            self.property_editor.setPlainText(self._selected_property.fragment)
            self._property_fragment_baseline = self._selected_property.fragment
            self._selected_property_row = self.property_list.currentRow()
        self._update_property_controls()

    def _property_editor_changed(self) -> None:
        self._update_property_controls()

    @property
    def _property_fragment_dirty(self) -> bool:
        return (
            self._property_fragment_baseline is not None
            and self.property_editor.toPlainText() != self._property_fragment_baseline
        )

    @property
    def has_unapplied_property_fragment(self) -> bool:
        return self._property_fragment_dirty

    def _discard_property_fragment(self) -> None:
        if self._selected_property is not None:
            self.property_editor.setPlainText(self._selected_property.fragment)
            self._property_fragment_baseline = self._selected_property.fragment
        self.status_label.setText(tr("Property fragment discarded"))
        self._update_property_controls()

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
        if model is None or pointer is None:
            return
        child_scope = model.node(pointer).child_scope
        if child_scope is not None:
            self.current_scope_pointer = child_scope
            self._rebuild()

    def _go_up(self) -> None:
        model = self.model
        if model is None:
            return
        scope = model.scope(self.current_scope_pointer)
        if scope.parent_pointer is not None:
            self.current_scope_pointer = scope.parent_pointer
            self._rebuild()

    def _update_property_controls(self) -> None:
        prop = self._selected_property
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
