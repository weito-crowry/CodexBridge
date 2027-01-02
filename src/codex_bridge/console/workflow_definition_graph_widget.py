from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from math import hypot
from typing import Any, Literal, cast, overload
from uuid import uuid4

import yaml
from PySide6.QtCore import QPoint, QPointF, QRectF, QSettings, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QContextMenuEvent,
    QFontDatabase,
    QFontMetricsF,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QShortcut,
    QTextCharFormat,
    QTextCursor,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QGraphicsEllipseItem,
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsSceneMouseEvent,
    QGraphicsTextItem,
    QGraphicsView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..workflows.definition_layout_carry_forward import carry_forward_definition_layout
from ..workflows.definition_layout_projection import (
    definition_layout_edge_display_endpoints_by_scope,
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
    WorkflowGraphEdge,
    WorkflowGraphNode,
    WorkflowGraphProperty,
    parse_workflow_definition_graph,
)
from .workflow_graph_layout import (
    parse_workflow_layout_snapshot,
    workflow_layout_entry_for_display,
)
from .workflow_graph_navigation import (
    WorkflowGraphNavigationToolbar,
    WorkflowGraphNavigationView,
    snap_workflow_graph_coordinate,
    union_workflow_graph_item_bounds,
)
from .workflow_graph_presentation import (
    WORKFLOW_NODE_SHAPES,
    WorkflowEdgeGeometry,
    WorkflowEdgeSelection,
    WorkflowFlowDirection,
    WorkflowLoopDisplay,
    WorkflowNodeShape,
    WorkflowPortAnchor,
    apply_workflow_edge_selection,
    default_node_shape,
    edge_label_position,
    loop_edge_display_endpoints,
    node_content_rect,
    node_shape_path,
    orthogonal_edge_geometry,
    readable_fit_scale,
    shape_port_point,
    switch_branch_geometry,
    switch_parallel_branch_layout,
    switch_primary_edge_index,
    switch_two_branch_geometries,
    switch_vertex_branch_geometry,
    workflow_custom_port_anchor,
    workflow_custom_port_coordinates,
    workflow_edge_geometry_with_port_anchors,
    workflow_edge_selection_at,
    workflow_edge_selection_identities,
    workflow_flow_edge_geometry,
    workflow_flow_switch_branch_geometries,
    workflow_graph_flow_direction_position,
    workflow_graph_layout_node_position,
    workflow_graph_layout_node_size,
    workflow_graph_layout_row_position,
    workflow_graph_layout_row_steps,
    workflow_graph_scope_endpoint_position,
    workflow_graph_scope_label_position,
    workflow_layout_edge_port_anchors,
    workflow_node_display_label,
    workflow_standard_port_candidates,
)

LayoutArrangement = Literal[
    "align_left",
    "align_horizontal_center",
    "align_right",
    "align_top",
    "align_vertical_center",
    "align_bottom",
    "distribute_horizontal",
    "distribute_vertical",
]
LayoutItemIdentity = tuple[str, str]
LayoutSourceIdentity = tuple[str, int]
_LAYOUT_PREVIEW_HISTORY_LIMIT = 100


def _layout_display_items_by_scope(
    model: WorkflowDefinitionGraph,
) -> dict[str, set[str]]:
    scope_map = {scope.pointer: scope for scope in model.scopes}
    node_map = {node.pointer: node for node in model.nodes}
    loop_modes = {"for", "while", "repeat-until"}

    def loop_descendants(scope_pointer: str) -> set[str]:
        scope = scope_map[scope_pointer]
        visible = set(scope.node_pointers)
        for pointer in scope.node_pointers:
            node = node_map.get(pointer)
            if (
                node is None
                or node.child_scope not in scope_map
                or not (node.loop_mode in loop_modes or node.operation in loop_modes)
            ):
                continue
            visible.update({f"@loop:{pointer}:start", f"@loop:{pointer}:end"})
            visible.update(loop_descendants(node.child_scope))
        return visible

    result: dict[str, set[str]] = {}
    for scope_pointer, scope in scope_map.items():
        visible = loop_descendants(scope_pointer)
        if scope.node_pointers:
            visible.add(f"@scope:{scope_pointer}:entry")
            visible.add(f"@scope:{scope_pointer}:exit")
        result[scope_pointer] = visible
    return result


def _layout_identity_graph(model: WorkflowDefinitionGraph) -> dict[str, object]:
    nodes: list[dict[str, object]] = []
    for node in model.nodes:
        projected: dict[str, object] = {
            "node_id": node.pointer,
            "task_name": node.name,
            "operation": node.operation,
            "parent_scope": node.scope_pointer,
        }
        if node.loop_mode is not None:
            projected["attributes"] = {"metadata": {"codexbridge-loop": {"mode": node.loop_mode}}}
        nodes.append(projected)
    return {
        "nodes": nodes,
        "scopes": [
            {
                "scope_pointer": scope.pointer,
                "parent_scope": scope.parent_pointer,
                "owner_node": scope.owner_node,
                "entry_node": f"@scope:{scope.pointer}:entry",
                "exit_node": f"@scope:{scope.pointer}:exit",
            }
            for scope in model.scopes
        ],
        "edges": [
            {
                "source": edge.source,
                "target": edge.target,
                "kind": edge.kind,
                "label": edge.label or "",
            }
            for edge in model.edges
        ],
    }


def _layout_edge_keys_by_scope(model: WorkflowDefinitionGraph) -> dict[str, set[str]]:
    visible_nodes = _layout_display_items_by_scope(model)
    identities = workflow_edge_selection_identities(
        tuple((edge.source, edge.target, edge.kind, edge.label or "") for edge in model.edges)
    )
    result: dict[str, set[str]] = {scope_pointer: set() for scope_pointer in visible_nodes}
    for identity in identities:
        for scope_pointer, members in visible_nodes.items():
            if identity.source in members or identity.target in members:
                result[scope_pointer].add(identity.canonical_key)
    return result


@dataclass(frozen=True, slots=True)
class _LayoutPreviewNodeState:
    position: QPointF
    has_override: bool


@dataclass(frozen=True, slots=True)
class _LayoutPreviewHistoryEntry:
    before: dict[LayoutItemIdentity, _LayoutPreviewNodeState]
    after: dict[LayoutItemIdentity, _LayoutPreviewNodeState]
    before_positions: dict[LayoutItemIdentity, QPointF] | None = None
    after_positions: dict[LayoutItemIdentity, QPointF] | None = None
    before_reset_coordinates: bool = False
    after_reset_coordinates: bool = False
    before_metadata: _LayoutPreviewMetadataState | None = None
    after_metadata: _LayoutPreviewMetadataState | None = None


@dataclass(frozen=True, slots=True)
class _LayoutPreviewMetadataState:
    custom_ports_by_scope: dict[str, object]
    edge_endpoint_overrides_by_scope: dict[str, object]


@dataclass(frozen=True, slots=True)
class _PortOverlayHandle:
    item: QGraphicsEllipseItem
    kind: Literal["standard", "custom", "endpoint"]
    display_id: str
    point: QPointF
    key: str | None = None
    side: Literal["source", "target"] | None = None


def _set_plain_text_without_signal(editor: QPlainTextEdit, text: str) -> None:
    blocker = QSignalBlocker(editor)
    editor.setPlainText(text)
    del blocker


class _DefinitionGraphView(WorkflowGraphNavigationView):
    def __init__(
        self,
        scene: QGraphicsScene,
        parent: QWidget | None = None,
        *,
        auto_fit_on_resize: bool = False,
    ) -> None:
        super().__init__(
            scene,
            parent,
            minimum_zoom=0.45,
            maximum_zoom=3.0,
            auto_fit_on_resize=auto_fit_on_resize,
        )
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._owner: WorkflowDefinitionGraphWidget | None = None
        self._range_selection_start: QPoint | None = None
        self._range_selection_base: set[str] = set()
        self._range_selection_control = False
        self._range_selection_dragged = False
        self._node_move_press_position: QPoint | None = None
        self._node_move_press_scene: QPointF | None = None
        self._node_move_pointer: LayoutItemIdentity | None = None
        self._node_move_start_positions: dict[LayoutItemIdentity, QPointF] = {}
        self._node_move_start_preview_states: dict[LayoutItemIdentity, _LayoutPreviewNodeState] = {}
        self._node_move_active = False
        self._port_edit_press_position: QPoint | None = None
        self._port_edit_handle: _PortOverlayHandle | None = None
        self._port_edit_before: _LayoutPreviewMetadataState | None = None
        self._port_edit_active = False
        self._active_context_menu: QMenu | None = None
        self._pending_layout_view_state: tuple[QTransform, QPointF, bool, bool, bool] | None = None
        self._layout_view_restore_timer = QTimer(self)
        self._layout_view_restore_timer.setSingleShot(True)
        self._layout_view_restore_timer.timeout.connect(self._restore_layout_view_state)

    def preserve_view_until_layout_settles(
        self, *, reset_state: bool = False, center_on_restore: bool = False
    ) -> None:
        if reset_state:
            self._cancel_pending_layout_view_restore()
        if reset_state or self._pending_layout_view_state is None:
            self._pending_layout_view_state = (
                QTransform(self.transform()),
                self.mapToScene(self.viewport().rect().center()),
                self._user_adjusted_view,
                self._auto_fit_on_resize,
                center_on_restore,
            )
            self._auto_fit_on_resize = False
        self._layout_view_restore_timer.start(10)

    def _restore_layout_view_state(self) -> None:
        state = self._pending_layout_view_state
        self._pending_layout_view_state = None
        if state is None:
            return
        transform, scene_center, user_adjusted, auto_fit_on_resize, center_on_restore = state
        if self.transform() != transform:
            self.setTransform(transform)
        self._user_adjusted_view = user_adjusted
        self._auto_fit_on_resize = auto_fit_on_resize
        if center_on_restore:
            self.centerOn(scene_center)
        else:
            viewport_center = self.viewport().rect().center()
            mapped_center = self.mapFromScene(scene_center)
            self.horizontalScrollBar().setValue(
                self.horizontalScrollBar().value() + mapped_center.x() - viewport_center.x()
            )
            self.verticalScrollBar().setValue(
                self.verticalScrollBar().value() + mapped_center.y() - viewport_center.y()
            )
        self.sync_zoom_state()
        self.viewport().update()

    def _cancel_pending_layout_view_restore(self) -> None:
        state = self._pending_layout_view_state
        if state is None:
            return
        self._pending_layout_view_state = None
        self._layout_view_restore_timer.stop()
        self._auto_fit_on_resize = state[3]

    def zoom_to(self, zoom_level: float, anchor_position: QPoint | None = None) -> None:
        self._cancel_pending_layout_view_restore()
        super().zoom_to(zoom_level, anchor_position)

    def fit_all(self) -> None:
        self._cancel_pending_layout_view_restore()
        super().fit_all()

    def fit_selection(self) -> bool:
        self._cancel_pending_layout_view_restore()
        return super().fit_selection()

    def cancel_node_move_gesture(self) -> None:
        owner = self._owner
        if owner is not None and self._node_move_active and self._node_move_start_preview_states:
            owner._finish_layout_preview(self._node_move_start_preview_states)
        self._node_move_press_position = None
        self._node_move_press_scene = None
        self._node_move_pointer = None
        self._node_move_start_positions.clear()
        self._node_move_start_preview_states.clear()
        self._node_move_active = False
        if owner is not None:
            owner._sync_layout_history_controls()
            owner._sync_layout_persistence_controls()

    def cancel_port_edit_gesture(self) -> None:
        before = self._port_edit_before
        owner = self._owner
        if before is not None and owner is not None:
            owner._cancel_port_edit_gesture(before)
        self._port_edit_press_position = None
        self._port_edit_handle = None
        self._port_edit_before = None
        self._port_edit_active = False

    @property
    def node_move_gesture_active(self) -> bool:
        return self._node_move_pointer is not None

    @property
    def port_edit_gesture_active(self) -> bool:
        return self._port_edit_handle is not None

    def fit_graph(self) -> None:
        self._cancel_pending_layout_view_restore()
        scene = self.scene()
        if scene is None:
            return
        rect = scene.itemsBoundingRect().adjusted(-35, -35, 35, 35)
        if rect.isEmpty():
            rect = self.sceneRect()
        viewport_width = max(self.viewport().width(), self.width(), 640)
        viewport_height = max(self.viewport().height(), self.height(), 480)
        target = readable_fit_scale(rect.width(), float(viewport_width))
        self.reset_transform_to(target, user_adjusted=False)
        visible_height = viewport_height / self.zoom_level
        center_y = (
            rect.center().y()
            if rect.height() <= visible_height
            else rect.top() + visible_height / 2.0
        )
        self.centerOn(rect.center().x(), center_y)

    def wheelEvent(self, event: QWheelEvent) -> None:
        self._cancel_pending_layout_view_restore()
        super().wheelEvent(event)

    def handle_selection_click(self, position: QPoint) -> None:
        owner = self._owner
        if owner is None or owner._node_hit_at(position):
            return
        selection = owner._edge_selection_at(position)
        if selection is not None:
            owner.select_edge(selection)
        else:
            owner.clear_edge_selection()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._cancel_pending_layout_view_restore()
        owner = self._owner
        position = event.position().toPoint()
        self._range_selection_start = None
        self._range_selection_base.clear()
        self._range_selection_control = False
        self._range_selection_dragged = False
        self._node_move_press_position = None
        self._node_move_press_scene = None
        self._node_move_pointer = None
        self._node_move_start_positions.clear()
        self._node_move_start_preview_states.clear()
        self._node_move_active = False

        if owner is not None and event.button() == Qt.MouseButton.RightButton:
            event.accept()
            return

        if (
            owner is not None
            and event.button() == Qt.MouseButton.LeftButton
            and self.navigation_mode == "select"
            and not self._space_pressed
            and owner._layout_preview_editable()
        ):
            port_handle = owner._port_handle_at(position, include_standard=False)
            if port_handle is not None and port_handle.kind in {"custom", "endpoint"}:
                before = owner._begin_port_edit_gesture(port_handle)
                if before is not None:
                    self._port_edit_press_position = position
                    self._port_edit_handle = port_handle
                    self._port_edit_before = before
                    self._port_edit_active = False
                    owner._sync_layout_history_controls()
                    owner._sync_layout_persistence_controls()
                    event.accept()
                    return

        if (
            owner is not None
            and event.button() == Qt.MouseButton.LeftButton
            and self.navigation_mode == "select"
            and not self._space_pressed
        ):
            control = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            pointer = (
                owner._movable_node_pointer_at(position)
                if owner._layout_preview_editable()
                else None
            )
            if pointer is not None:
                self._node_move_press_position = position
                self._node_move_press_scene = self.mapToScene(position)
                self._node_move_pointer = pointer
            elif not owner._node_hit_at(position) and owner._edge_selection_at(position) is None:
                if not owner.has_unapplied_property_fragment:
                    self._range_selection_start = position
                    self._range_selection_base = (
                        owner._movable_selected_pointers() if control else set()
                    )
                    self._range_selection_control = control
                    self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)

        super().mousePressEvent(event)
        if owner is not None and self._node_move_pointer is not None:
            positions = owner._movable_selected_positions()
            if self._node_move_pointer in positions:
                self._node_move_start_positions = positions
                self._node_move_start_preview_states = owner._capture_layout_preview_states(
                    positions
                )
            else:
                self._node_move_press_position = None
                self._node_move_press_scene = None
                self._node_move_pointer = None
            owner._sync_layout_history_controls()
        if owner is not None:
            owner._sync_layout_persistence_controls()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._port_edit_handle is not None
            and self._port_edit_press_position is not None
            and self._port_edit_before is not None
            and event.buttons() & Qt.MouseButton.LeftButton
            and self._owner is not None
        ):
            position = event.position().toPoint()
            if (
                not self._port_edit_active
                and (position - self._port_edit_press_position).manhattanLength()
                > QApplication.startDragDistance()
            ):
                self._port_edit_active = True
            if self._port_edit_active:
                self._owner._update_port_edit_gesture(
                    self._port_edit_handle, position, self._port_edit_before
                )
            event.accept()
            return
        if (
            self._node_move_pointer is not None
            and self._node_move_press_position is not None
            and self._node_move_press_scene is not None
            and self._node_move_start_positions
            and event.buttons() & Qt.MouseButton.LeftButton
            and self.navigation_mode == "select"
            and self._owner is not None
            and self._owner._layout_preview_editable()
        ):
            position = event.position().toPoint()
            if (
                not self._node_move_active
                and (position - self._node_move_press_position).manhattanLength()
                > QApplication.startDragDistance()
            ):
                self._node_move_active = True
            if self._node_move_active and self._owner is not None:
                delta = self.mapToScene(position) - self._node_move_press_scene
                temporary_snap_disable = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
                self._owner._apply_layout_preview_delta(
                    self._node_move_start_positions,
                    self._node_move_pointer,
                    delta,
                    temporary_snap_disable=temporary_snap_disable,
                )
                event.accept()
                return

        if (
            self._range_selection_start is not None
            and event.buttons() & Qt.MouseButton.LeftButton
            and not self._range_selection_dragged
        ):
            self._range_selection_dragged = (
                event.position().toPoint() - self._range_selection_start
            ).manhattanLength() > QApplication.startDragDistance()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        owner = self._owner
        if owner is not None and event.button() == Qt.MouseButton.RightButton:
            position = event.position().toPoint()
            owner._show_graph_context_menu(position, self.viewport().mapToGlobal(position))
            event.accept()
            return
        if (
            self._port_edit_handle is not None
            and self._port_edit_before is not None
            and event.button() == Qt.MouseButton.LeftButton
        ):
            if owner is not None:
                if self._port_edit_active and self._port_edit_handle.kind == "endpoint":
                    owner._update_port_edit_gesture(
                        self._port_edit_handle,
                        event.position().toPoint(),
                        self._port_edit_before,
                    )
                owner._finish_port_edit_gesture(
                    self._port_edit_before, changed=self._port_edit_active
                )
            self._port_edit_press_position = None
            self._port_edit_handle = None
            self._port_edit_before = None
            self._port_edit_active = False
            if owner is not None:
                owner._sync_layout_history_controls()
                owner._sync_layout_persistence_controls()
            event.accept()
            return
        range_start = self._range_selection_start
        range_base = set(self._range_selection_base)
        range_control = self._range_selection_control
        range_dragged = self._range_selection_dragged or (
            range_start is not None
            and (event.position().toPoint() - range_start).manhattanLength()
            > QApplication.startDragDistance()
        )
        node_move_active = self._node_move_active
        node_move_before_states = self._node_move_start_preview_states
        super().mouseReleaseEvent(event)
        if range_start is not None:
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            if owner is not None:
                selected = owner._movable_pointers_from_selected_items() if range_dragged else set()
                if range_control:
                    selected.update(range_base)
                owner._replace_node_selection(selected)
        elif node_move_active and owner is not None:
            owner._finish_layout_preview(node_move_before_states)
        self._range_selection_start = None
        self._range_selection_base.clear()
        self._range_selection_control = False
        self._range_selection_dragged = False
        self._node_move_press_position = None
        self._node_move_press_scene = None
        self._node_move_pointer = None
        self._node_move_start_positions.clear()
        self._node_move_start_preview_states.clear()
        self._node_move_active = False
        if owner is not None:
            owner._sync_layout_history_controls()
            owner._sync_layout_persistence_controls()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._port_edit_before is not None:
            if self._owner is not None:
                self._owner._cancel_port_edit_gesture(self._port_edit_before)
            self._port_edit_press_position = None
            self._port_edit_handle = None
            self._port_edit_before = None
            self._port_edit_active = False
            if self._owner is not None:
                self._owner._sync_layout_history_controls()
                self._owner._sync_layout_persistence_controls()
            event.accept()
            return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        owner = self._owner
        if owner is None:
            super().contextMenuEvent(event)
            return
        viewport_position = self.viewport().mapFrom(self, event.pos())
        owner._show_graph_context_menu(viewport_position, event.globalPos())
        event.accept()

    def selection_bounds(self) -> QRectF | None:
        owner = self._owner
        if owner is None:
            return None
        selection = owner._selected_edge
        if selection is not None:
            return union_workflow_graph_item_bounds(
                item for item in owner.graph_scene.items() if item.data(8) == selection
            )
        selected_items = owner.graph_scene.selectedItems()
        if len(selected_items) > 1:
            return union_workflow_graph_item_bounds(selected_items)
        selected_id = owner._selected_display_id or owner._selected_pointer
        item = owner._display_items.get(selected_id or "") or owner._node_items.get(
            owner._selected_pointer or ""
        )
        return union_workflow_graph_item_bounds((item,)) if item is not None else None

    def clear_selected_edge(self) -> bool:
        owner = self._owner
        return owner.clear_graph_selection() if owner is not None else False


class _DefinitionGraphNodeItem(QGraphicsObject):
    def __init__(
        self,
        pointer: str,
        display_id: str,
        label: str,
        tooltip: str,
        shape: str,
        width: float,
        height: float,
        *,
        flow_direction: WorkflowFlowDirection = "top_to_bottom",
        expanded: bool | None = None,
        toggle: Any = None,
    ) -> None:
        super().__init__()
        self.pointer = pointer
        self.display_id = display_id
        self._shape = shape
        self._width = width
        self._height = height
        self._flow_direction = flow_direction
        self._toggle = toggle
        self._full_label = label
        self._edge_endpoint_highlight = False
        self.setData(0, display_id)
        self.setData(1, pointer)
        self.setToolTip(tooltip)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self._label = QGraphicsTextItem(self)
        self._label.setDefaultTextColor(QColor("#172a3b"))
        self._label.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self._toggle_rect = QRectF(width * 0.74, height * 0.42, 20.0, 20.0)
        self._toggle_text: QGraphicsTextItem | None = None
        if expanded is not None:
            self._toggle_text = QGraphicsTextItem(self)
            self._toggle_text.setPlainText("−" if expanded else "+")
            self._toggle_text.setDefaultTextColor(QColor("#172a3b"))
            self._toggle_text.setTextWidth(18.0)
            self._toggle_text.setPos(width * 0.76, height * 0.4)
            self._toggle_text.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.set_label(label)

    def boundingRect(self) -> QRectF:
        return QRectF(0.0, 0.0, self._width, self._height)

    def shape(self) -> QPainterPath:
        return node_shape_path(self._shape, self._width, self._height, self._flow_direction)

    def paint(self, painter: QPainter, _option: object, _widget: QWidget | None = None) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(QBrush(QColor("#edf4fb")))
        outline = (
            QApplication.palette().color(QPalette.ColorRole.LinkVisited)
            if self.isSelected()
            else (
                QApplication.palette().color(QPalette.ColorRole.Highlight)
                if self._edge_endpoint_highlight
                else QColor("#3f6484")
            )
        )
        painter.setPen(QPen(outline, 4.0 if self.isSelected() else 1.4))
        painter.drawPath(self.shape())

    def set_edge_endpoint_highlight(self, enabled: bool) -> None:
        if self._edge_endpoint_highlight != enabled:
            self._edge_endpoint_highlight = enabled
            self.update()

    def set_shape(self, shape: str) -> None:
        self.prepareGeometryChange()
        self._shape = shape
        self._layout_label()
        self.update()

    def set_label(self, label: str) -> None:
        self._full_label = label
        self._layout_label()

    def _layout_label(self) -> None:
        rect = node_content_rect(self._shape, self._width, self._height)
        if self._toggle is not None:
            rect.setRight(min(rect.right(), self._width * 0.7))
        lines = self._full_label.splitlines()
        if lines:
            lines[0] = QFontMetricsF(self._label.font()).elidedText(
                lines[0], Qt.TextElideMode.ElideRight, max(30.0, rect.width())
            )
            self._label.setPlainText("\n".join(lines))
            cursor = QTextCursor(self._label.document())
            cursor.select(QTextCursor.SelectionType.Document)
            text_format = QTextCharFormat()
            text_format.setForeground(QColor("#172a3b"))
            cursor.mergeCharFormat(text_format)
        self._label.setTextWidth(max(30.0, rect.width()))
        text_height = self._label.boundingRect().height()
        self._label.setPos(rect.left(), max(rect.top(), (self._height - text_height) / 2.0))

    def mousePressEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        if self._toggle is not None and self._toggle_rect.contains(event.pos()):
            self._toggle(self.pointer)
            event.accept()
            return
        super().mousePressEvent(event)


class WorkflowDefinitionGraphWidget(QWidget):
    """Local YAML graph editor with source-preserving structural operations."""

    apply_requested = Signal(str, object, str, str)
    structure_edit_requested = Signal(str, object, str)
    draft_changed = Signal()
    draft_state_changed = Signal()
    layout_save_requested = Signal()
    layout_refresh_requested = Signal()
    flow_direction_save_requested = Signal(str, int)
    layout_preview_state_changed = Signal()
    refresh_requested = Signal()
    yaml_fallback_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        presentation_mode: Literal["v1", "v2"] = "v1",
        navigation_settings: QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self.model: WorkflowDefinitionGraph | None = None
        self._scene_text_items: list[QGraphicsTextItem] = []
        self._edge_items: list[QGraphicsPathItem] = []
        self.current_scope_pointer = "/do"
        self._read_only = True
        self._stale = False
        self._layout_editing_enabled = False
        self._selected_pointer: str | None = None
        self._selected_display_id: str | None = None
        self._selected_node_pointers: set[str] = set()
        self._selected_edge: WorkflowEdgeSelection | None = None
        self._selected_property: WorkflowGraphProperty | None = None
        self._property_fragment_baseline: str | None = None
        self._terminal_message_baseline: tuple[str, str] | None = None
        self._terminal_message_configured = False
        self._selected_property_row = -1
        self._selected_case_index: int | None = None
        self._restoring_selection = False
        self._restoring_shape_selection = False
        self._node_items: dict[str, QGraphicsItem] = {}
        self._display_items: dict[str, QGraphicsItem] = {}
        self._visible_items: dict[str, QGraphicsItem] = {}
        self._edge_arrow_items: dict[int, QGraphicsPathItem] = {}
        self._edge_label_items: dict[int, QGraphicsTextItem] = {}
        self._switch_trunk_items: dict[str, QGraphicsPathItem] = {}
        self._switch_split_items: dict[str, QGraphicsEllipseItem] = {}
        self._layout_preview_positions: dict[LayoutItemIdentity, QPointF] = {}
        self._draft_layout_entries: dict[LayoutItemIdentity, dict[str, object]] = {}
        self._draft_layout_baseline_entries: dict[LayoutItemIdentity, dict[str, object]] = {}
        self._draft_layout_custom_ports_by_scope: dict[str, object] = {}
        self._draft_layout_edge_endpoint_overrides_by_scope: dict[str, object] = {}
        self._draft_layout_baseline_custom_ports_by_scope: dict[str, object] = {}
        self._draft_layout_baseline_edge_endpoint_overrides_by_scope: dict[str, object] = {}
        self._draft_layout_projection_active = False
        self._draft_layout_preview_dirty = False
        self._layout_source_identity: LayoutSourceIdentity | None = None
        self._layout_source_model: WorkflowDefinitionGraph | None = None
        self._saved_layout_nodes: dict[tuple[str, str], dict[str, object]] = {}
        self._saved_layout_custom_ports_by_scope: dict[str, object] = {}
        self._saved_layout_edge_endpoint_overrides_by_scope: dict[str, object] = {}
        self._layout_preview_custom_ports_by_scope: dict[str, object] | None = None
        self._layout_preview_edge_endpoint_overrides_by_scope: dict[str, object] | None = None
        self._port_overlay_handles: list[_PortOverlayHandle] = []
        self._saved_layout_definition_id: str | None = None
        self._saved_layout_definition_revision: int | None = None
        self._saved_layout_loaded = False
        self._saved_layout_revision: int | None = None
        self._layout_reset_all_preview = False
        self._layout_reset_coordinates_preview = False
        self._shape_preview_positions: dict[LayoutItemIdentity, QPointF] = {}
        self._layout_source_eligible = False
        self._layout_load_in_flight = False
        self._layout_save_in_flight = False
        self._layout_refresh_required = False
        self._layout_preview_generation = 0
        self._layout_preview_changed = False
        self._layout_undo_stack: list[_LayoutPreviewHistoryEntry] = []
        self._layout_redo_stack: list[_LayoutPreviewHistoryEntry] = []
        self._expanded_loop_pointers: set[str] = set()
        self._shape_overrides: dict[LayoutItemIdentity, WorkflowNodeShape | None] = {}
        self._flow_direction: WorkflowFlowDirection = "top_to_bottom"
        self._flow_direction_version = 0
        self._flow_direction_loaded = False
        self._flow_direction_loading = False
        self._flow_direction_saving = False
        self.flow_direction_combo: QComboBox | None = None
        self.flow_direction_save_button: QPushButton | None = None
        self.flow_direction_status_label: QLabel | None = None
        self.flow_direction_labels: dict[WorkflowFlowDirection, str] = {}
        self.layout_flow_reset_action: QAction | None = None
        self.edit_controls_panel: QWidget | None = None
        self.layout_arrangement_button: QToolButton | None = None
        self.layout_arrangement_actions: dict[LayoutArrangement, QAction] = {}
        self.layout_persistence_button: QToolButton | None = None
        self.layout_save_action: QAction | None = None
        self.layout_discard_action: QAction | None = None
        self.layout_reset_action: QAction | None = None
        self.layout_refresh_action: QAction | None = None
        self.layout_undo_button: QToolButton | None = None
        self.layout_redo_button: QToolButton | None = None
        self.layout_undo_shortcut: QShortcut | None = None
        self.layout_redo_shortcuts: list[QShortcut] = []

        root = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        self.scope_up_button = QPushButton(tr("Up one scope"), self)
        self.scope_up_button.clicked.connect(self._go_up)
        self.scope_label = QLabel(tr("Root scope"), self)
        self.scope_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.open_child_scope_button = QPushButton(tr("Open child scope"), self)
        self.open_child_scope_button.clicked.connect(self._open_selected_child_scope)
        self.shape_preset_combo = QComboBox(self)
        self.shape_preset_combo.setObjectName("workflowDefinitionShapePreset")
        self.shape_preset_combo.addItem(tr("Automatic shape"), "")
        shape_labels = {
            "rectangle": tr("Rectangle"),
            "rounded_rectangle": tr("Rounded rectangle"),
            "diamond": tr("Diamond"),
            "ellipse": tr("Ellipse"),
            "hexagon": tr("Hexagon"),
            "loop_start": tr("Loop start"),
            "loop_end": tr("Loop end"),
        }
        for shape in WORKFLOW_NODE_SHAPES:
            self.shape_preset_combo.addItem(shape_labels[shape], shape)
        self.shape_preset_combo.currentIndexChanged.connect(self._shape_preset_changed)
        self.reset_shape_button = QPushButton(tr("Restore saved shape"), self)
        self.reset_shape_button.clicked.connect(self._reset_selected_shape)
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
        toolbar.addWidget(QLabel(tr("Node shape"), self))
        toolbar.addWidget(self.shape_preset_combo)
        toolbar.addWidget(self.reset_shape_button)
        toolbar.addWidget(self.refresh_button)
        toolbar.addWidget(self.node_details_toggle_button)
        root.addLayout(toolbar)

        structure_toolbar = QHBoxLayout()
        self.add_node_button = QPushButton(tr("Add node"), self)
        self.add_node_button.clicked.connect(self._add_node)
        self.rename_node_button = QPushButton(tr("Rename node"), self)
        self.rename_node_button.clicked.connect(self._rename_node)
        self.display_name_button = QPushButton(tr("Set display name"), self)
        self.display_name_button.clicked.connect(self._set_display_name)
        self.clear_display_name_button = QPushButton(tr("Clear display name"), self)
        self.clear_display_name_button.clicked.connect(self._clear_display_name)
        self.delete_node_button = QPushButton(tr("Delete node"), self)
        self.delete_node_button.clicked.connect(self._delete_node)
        self.move_node_up_button = QPushButton(tr("Move up"), self)
        self.move_node_up_button.clicked.connect(lambda: self._move_node("up"))
        self.move_node_down_button = QPushButton(tr("Move down"), self)
        self.move_node_down_button.clicked.connect(lambda: self._move_node("down"))
        for button in (
            self.add_node_button,
            self.rename_node_button,
            self.display_name_button,
            self.clear_display_name_button,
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
            self._add_layout_arrangement_menu(structure_toolbar)
            self._add_flow_direction_controls(structure_toolbar)
            edit_controls_layout.addLayout(structure_toolbar)
            edit_controls_layout.addLayout(continuation_toolbar)
            root.addWidget(self.edit_controls_panel)
        else:
            root.addLayout(structure_toolbar)
            root.addLayout(continuation_toolbar)

        self.status_label = QLabel(tr("Graph view is ready"), self)
        self.status_label.setWordWrap(True)
        graph_controls_row = QHBoxLayout()
        graph_controls_row.addWidget(self.status_label, 1)
        root.addLayout(graph_controls_row)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.graph_scene = QGraphicsScene(self)
        self.graph_view = _DefinitionGraphView(
            self.graph_scene,
            self.splitter,
            auto_fit_on_resize=presentation_mode == "v2",
        )
        self.graph_view._owner = self
        self._install_layout_history_shortcuts()
        self.graph_navigation_toolbar = WorkflowGraphNavigationToolbar(
            self.graph_view,
            self,
            settings=navigation_settings,
        )
        if self.graph_navigation_toolbar.snap_action is not None:
            self.graph_navigation_toolbar.snap_action.setEnabled(False)
        graph_controls_row.addWidget(self.graph_navigation_toolbar)
        if presentation_mode == "v2":
            self.graph_view.setMinimumSize(180, 40)
        else:
            self.graph_view.setMinimumSize(300, 240)
        self.graph_scene.selectionChanged.connect(self._scene_selection_changed)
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
            if enabled:
                self.set_edit_controls_expanded(False)
            else:
                self.set_layout_editing_enabled(False)
                self.edit_controls_panel.setVisible(True)

    def set_edit_controls_expanded(self, expanded: bool) -> None:
        self.set_layout_editing_enabled(expanded)
        if self.edit_controls_panel is not None:
            self.edit_controls_panel.setVisible(expanded)

    @property
    def layout_editing_enabled(self) -> bool:
        return self._layout_editing_enabled

    def set_layout_editing_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._layout_editing_enabled and not enabled:
            self.graph_view.cancel_node_move_gesture()
            self.graph_view.cancel_port_edit_gesture()
        self._layout_editing_enabled = enabled
        snap_action = self.graph_navigation_toolbar.snap_action
        if snap_action is not None:
            snap_action.setEnabled(
                enabled
                and not self._read_only
                and not self._stale
                and not self._layout_save_in_flight
            )
        self._sync_layout_arrangement_controls()
        self._sync_layout_persistence_controls()
        self._sync_shape_controls()
        self._sync_flow_direction_controls()
        self._sync_port_handles()

    def _add_layout_arrangement_menu(self, toolbar: QHBoxLayout) -> None:
        button = QToolButton(self.edit_controls_panel)
        button.setObjectName("workflowDefinitionLayoutArrangementButton")
        button.setText(tr("Arrange nodes"))
        button.setAccessibleName(tr("Arrange nodes"))
        button.setToolTip(tr("Arrange nodes"))
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(button)
        operations: tuple[tuple[LayoutArrangement, str], ...] = (
            ("align_left", "Align left"),
            ("align_horizontal_center", "Align horizontal center"),
            ("align_right", "Align right"),
            ("align_top", "Align top"),
            ("align_vertical_center", "Align vertical center"),
            ("align_bottom", "Align bottom"),
            ("distribute_horizontal", "Distribute horizontally"),
            ("distribute_vertical", "Distribute vertically"),
        )
        for operation, label in operations:
            if operation == "distribute_horizontal":
                menu.addSeparator()
            action = menu.addAction(tr(label))
            action.setObjectName(
                f"workflowDefinitionLayout{operation.title().replace('_', '')}Action"
            )
            action.setEnabled(False)
            action.triggered.connect(
                lambda _checked=False, current=operation: self._apply_layout_arrangement(current)
            )
            self.layout_arrangement_actions[operation] = action
        button.setMenu(menu)
        button.setEnabled(False)
        toolbar.addWidget(button)
        self.layout_arrangement_button = button
        self._add_layout_history_buttons(toolbar)
        self._add_layout_persistence_menu(toolbar)

    def _add_flow_direction_controls(self, toolbar: QHBoxLayout) -> None:
        combo = QComboBox(self.edit_controls_panel)
        combo.setObjectName("workflowDefinitionFlowDirectionCombo")
        self.flow_direction_labels = {
            "top_to_bottom": tr("Top to bottom"),
            "left_to_right": tr("Left to right"),
            "right_to_left": tr("Right to left"),
        }
        for direction in ("top_to_bottom", "left_to_right", "right_to_left"):
            combo.addItem(self.flow_direction_labels[direction], direction)
        combo.setToolTip(tr("Graph flow direction"))
        combo.currentIndexChanged.connect(self._flow_direction_selection_changed)
        toolbar.addWidget(combo)
        save = QPushButton(tr("Save flow direction"), self.edit_controls_panel)
        save.setObjectName("workflowDefinitionFlowDirectionSaveButton")
        save.clicked.connect(self._save_selected_flow_direction)
        toolbar.addWidget(save)
        status = QLabel("", self.edit_controls_panel)
        status.setObjectName("workflowDefinitionFlowDirectionStatus")
        status.setWordWrap(True)
        toolbar.addWidget(status, 1)
        self.flow_direction_combo = combo
        self.flow_direction_save_button = save
        self.flow_direction_status_label = status
        self._sync_flow_direction_controls()

    def _add_layout_persistence_menu(self, toolbar: QHBoxLayout) -> None:
        button = QToolButton(self.edit_controls_panel)
        button.setObjectName("workflowDefinitionLayoutChangesButton")
        button.setText(tr("Layout changes"))
        button.setAccessibleName(tr("Layout changes"))
        button.setToolTip(tr("Layout changes"))
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(button)
        self.layout_save_action = menu.addAction(tr("Save layout"))
        self.layout_save_action.setObjectName("workflowDefinitionLayoutSaveAction")
        self.layout_save_action.setEnabled(False)
        self.layout_save_action.triggered.connect(
            lambda _checked=False: self.layout_save_requested.emit()
        )
        self.layout_discard_action = menu.addAction(tr("Discard layout changes"))
        self.layout_discard_action.setObjectName("workflowDefinitionLayoutDiscardAction")
        self.layout_discard_action.setEnabled(False)
        self.layout_discard_action.triggered.connect(
            lambda _checked=False: self.discard_layout_preview()
        )
        self.layout_reset_action = menu.addAction(tr("Reset to automatic layout"))
        self.layout_reset_action.setObjectName("workflowDefinitionLayoutResetAction")
        self.layout_reset_action.setEnabled(False)
        self.layout_reset_action.triggered.connect(
            lambda _checked=False: self.reset_layout_preview()
        )
        self.layout_flow_reset_action = menu.addAction(tr("Re-layout in saved flow direction"))
        self.layout_flow_reset_action.setObjectName("workflowDefinitionFlowRelayoutAction")
        self.layout_flow_reset_action.setEnabled(False)
        self.layout_flow_reset_action.triggered.connect(
            lambda _checked=False: self.reset_layout_coordinates_preview()
        )
        menu.addSeparator()
        self.layout_refresh_action = menu.addAction(tr("Refresh saved layout baseline"))
        self.layout_refresh_action.setObjectName("workflowDefinitionLayoutRefreshAction")
        self.layout_refresh_action.setEnabled(False)
        self.layout_refresh_action.triggered.connect(
            lambda _checked=False: self.layout_refresh_requested.emit()
        )
        button.setMenu(menu)
        button.setEnabled(False)
        toolbar.addWidget(button)
        self.layout_persistence_button = button

    def _add_layout_history_buttons(self, toolbar: QHBoxLayout) -> None:
        undo = QToolButton(self.edit_controls_panel)
        undo.setObjectName("workflowDefinitionLayoutUndoButton")
        undo.setText(tr("Undo layout"))
        undo.setAccessibleName(tr("Undo layout"))
        undo.setToolTip(tr("Undo layout"))
        undo.setEnabled(False)
        undo.clicked.connect(lambda _checked=False: self.undo_layout_preview())
        toolbar.addWidget(undo)
        self.layout_undo_button = undo

        redo = QToolButton(self.edit_controls_panel)
        redo.setObjectName("workflowDefinitionLayoutRedoButton")
        redo.setText(tr("Redo layout"))
        redo.setAccessibleName(tr("Redo layout"))
        redo.setToolTip(tr("Redo layout"))
        redo.setEnabled(False)
        redo.clicked.connect(lambda _checked=False: self.redo_layout_preview())
        toolbar.addWidget(redo)
        self.layout_redo_button = redo

    def _install_layout_history_shortcuts(self) -> None:
        undo = QShortcut(QKeySequence("Ctrl+Z"), self.graph_view)
        undo.setObjectName("workflowDefinitionLayoutUndoShortcut")
        undo.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        undo.activated.connect(self.undo_layout_preview)
        undo.setEnabled(False)
        self.layout_undo_shortcut = undo

        for sequence in ("Ctrl+Y", "Ctrl+Shift+Z"):
            redo = QShortcut(QKeySequence(sequence), self.graph_view)
            redo.setObjectName(f"workflowDefinitionLayoutRedoShortcut{sequence[-1]}")
            redo.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            redo.activated.connect(self.redo_layout_preview)
            redo.setEnabled(False)
            self.layout_redo_shortcuts.append(redo)

    def _flow_direction_controls_editable(self) -> bool:
        return bool(
            self._layout_editing_enabled
            and self._layout_source_eligible
            and self._flow_direction_loaded
            and not self._flow_direction_loading
            and not self._flow_direction_saving
            and not self._read_only
            and not self._stale
            and not self._layout_save_in_flight
            and not self.graph_view.node_move_gesture_active
            and self.model is not None
            and self.model.error is None
        )

    def _sync_flow_direction_controls(self) -> None:
        if self.flow_direction_combo is None or self.flow_direction_save_button is None:
            return
        enabled = self._flow_direction_controls_editable()
        self.flow_direction_combo.setEnabled(enabled)
        selected = self.flow_direction_combo.currentData()
        self.flow_direction_save_button.setEnabled(
            enabled and selected in self.flow_direction_labels and selected != self._flow_direction
        )

    def _flow_direction_selection_changed(self, _index: int) -> None:
        self._sync_flow_direction_controls()

    def _save_selected_flow_direction(self) -> None:
        if not self._flow_direction_controls_editable() or self.flow_direction_combo is None:
            return
        direction = self.flow_direction_combo.currentData()
        if direction not in {"top_to_bottom", "left_to_right", "right_to_left"}:
            return
        if direction == self._flow_direction:
            return
        self._flow_direction_saving = True
        if self.flow_direction_status_label is not None:
            self.flow_direction_status_label.setText(tr("Saving flow direction…"))
        self._sync_flow_direction_controls()
        self.flow_direction_save_requested.emit(direction, self._flow_direction_version)

    def set_flow_direction_state(
        self,
        direction: str,
        version: int,
        *,
        loaded: bool = True,
        loading: bool = False,
        saving: bool = False,
        apply: bool = True,
    ) -> None:
        if direction not in {"top_to_bottom", "left_to_right", "right_to_left", "bottom_to_top"}:
            return
        if type(version) is not int or version < 0:
            return
        changed = direction != self._flow_direction
        self._flow_direction = cast(WorkflowFlowDirection, direction)
        self._flow_direction_version = version
        self._flow_direction_loaded = loaded
        self._flow_direction_loading = loading
        self._flow_direction_saving = saving
        if self.flow_direction_combo is not None:
            blocker = QSignalBlocker(self.flow_direction_combo)
            index = self.flow_direction_combo.findData(direction)
            self.flow_direction_combo.setCurrentIndex(index)
            del blocker
        if changed and apply and self.model is not None:
            self._rebuild_preserving_layout_selection()
        if self.flow_direction_status_label is not None:
            self.flow_direction_status_label.setText(
                tr("Loading saved flow direction…")
                if loading
                else ""
                if loaded and direction != "bottom_to_top"
                else tr("This saved flow direction cannot be edited in this version.")
                if loaded
                else tr("Saved flow direction is unavailable.")
            )
        self._sync_flow_direction_controls()

    def set_flow_direction_loading(self, loading: bool) -> None:
        self._flow_direction_loading = bool(loading)
        if self.flow_direction_status_label is not None:
            self.flow_direction_status_label.setText(
                tr("Loading saved flow direction…") if loading else ""
            )
        self._sync_flow_direction_controls()

    def set_flow_direction_save_failed(self) -> None:
        self._flow_direction_saving = False
        if self.flow_direction_status_label is not None:
            self.flow_direction_status_label.setText(tr("Flow direction was not saved."))
        if self.flow_direction_combo is not None:
            blocker = QSignalBlocker(self.flow_direction_combo)
            index = self.flow_direction_combo.findData(self._flow_direction)
            self.flow_direction_combo.setCurrentIndex(index if index >= 0 else 0)
            del blocker
        self._sync_flow_direction_controls()

    @property
    def flow_direction(self) -> WorkflowFlowDirection:
        return self._flow_direction

    def _layout_preview_editable(self) -> bool:
        model = self.model
        return bool(
            self._layout_editing_enabled
            and not self._read_only
            and not self._stale
            and not self._layout_save_in_flight
            and not self.has_unapplied_property_fragment
            and model is not None
            and model.error is None
        )

    @property
    def layout_source_eligible(self) -> bool:
        return self._layout_source_eligible

    @property
    def saved_layout_loaded(self) -> bool:
        return self._saved_layout_loaded

    @property
    def saved_layout_revision(self) -> int | None:
        return self._saved_layout_revision if self._saved_layout_loaded else None

    def _effective_layout_metadata(
        self,
    ) -> tuple[dict[str, object], dict[str, object]]:
        if self._draft_layout_projection_active:
            return (
                self._draft_layout_custom_ports_by_scope,
                self._draft_layout_edge_endpoint_overrides_by_scope,
            )
        return (
            self._layout_preview_custom_ports_by_scope
            if self._layout_preview_custom_ports_by_scope is not None
            else self._saved_layout_custom_ports_by_scope,
            self._layout_preview_edge_endpoint_overrides_by_scope
            if self._layout_preview_edge_endpoint_overrides_by_scope is not None
            else self._saved_layout_edge_endpoint_overrides_by_scope,
        )

    def _capture_layout_metadata_state(self) -> _LayoutPreviewMetadataState:
        custom_ports, edge_overrides = self._effective_layout_metadata()
        return _LayoutPreviewMetadataState(deepcopy(custom_ports), deepcopy(edge_overrides))

    def _assign_layout_metadata_state(self, state: _LayoutPreviewMetadataState) -> None:
        if self._draft_layout_projection_active:
            self._draft_layout_custom_ports_by_scope = deepcopy(state.custom_ports_by_scope)
            self._draft_layout_edge_endpoint_overrides_by_scope = deepcopy(
                state.edge_endpoint_overrides_by_scope
            )
        else:
            self._layout_preview_custom_ports_by_scope = deepcopy(state.custom_ports_by_scope)
            self._layout_preview_edge_endpoint_overrides_by_scope = deepcopy(
                state.edge_endpoint_overrides_by_scope
            )

    @property
    def layout_preview_dirty(self) -> bool:
        snapshot = self.layout_preview_snapshot()
        if self._draft_layout_projection_active and (
            self._draft_layout_preview_dirty
            or self._layout_preview_positions
            or self._shape_overrides
        ):
            return True
        if snapshot is None:
            return bool(
                self._layout_reset_all_preview
                or self._layout_reset_coordinates_preview
                or self._layout_preview_positions
                or self._shape_overrides
                or (
                    not self._draft_layout_projection_active
                    and (
                        self._layout_preview_custom_ports_by_scope is not None
                        or self._layout_preview_edge_endpoint_overrides_by_scope is not None
                    )
                )
                or (
                    self._draft_layout_projection_active
                    and self._capture_layout_metadata_state()
                    != _LayoutPreviewMetadataState(
                        self._draft_layout_baseline_custom_ports_by_scope,
                        self._draft_layout_baseline_edge_endpoint_overrides_by_scope,
                    )
                )
            )
        return snapshot != self._saved_layout_snapshot()

    def set_layout_source_eligible(self, eligible: bool) -> None:
        self._layout_source_eligible = bool(eligible)
        self._sync_layout_persistence_controls()
        self._sync_shape_controls()
        self._sync_flow_direction_controls()

    def set_saved_layout_request_state(
        self,
        *,
        loading: bool | None = None,
        saving: bool | None = None,
        refresh_required: bool | None = None,
    ) -> None:
        if loading is not None:
            self._layout_load_in_flight = loading
        if saving is not None:
            self._layout_save_in_flight = saving
        if refresh_required is not None:
            self._layout_refresh_required = refresh_required
        self._sync_layout_editing_controls()
        self._sync_shape_controls()
        self._sync_flow_direction_controls()

    def _sync_layout_persistence_controls(self) -> None:
        if self.layout_persistence_button is None:
            return
        busy = self._layout_load_in_flight or self._layout_save_in_flight
        can_edit_layout = bool(
            self._layout_source_eligible
            and self._layout_preview_editable()
            and self._saved_layout_loaded
            and not self._layout_refresh_required
            and not self._layout_load_in_flight
            and not self.graph_view.node_move_gesture_active
            and not self.graph_view.port_edit_gesture_active
        )
        dirty = self.layout_preview_dirty
        can_refresh = bool(
            self._layout_source_eligible
            and not busy
            and not self.graph_view.node_move_gesture_active
            and not self.graph_view.port_edit_gesture_active
        )
        if self.layout_save_action is not None:
            self.layout_save_action.setEnabled(can_edit_layout and dirty)
        if self.layout_discard_action is not None:
            self.layout_discard_action.setEnabled(can_edit_layout and dirty)
        if self.layout_reset_action is not None:
            self.layout_reset_action.setEnabled(
                can_edit_layout and not self._layout_reset_all_preview
            )
        if self.layout_flow_reset_action is not None:
            self.layout_flow_reset_action.setEnabled(
                can_edit_layout
                and not self._layout_reset_all_preview
                and not self._layout_reset_coordinates_preview
            )
        if self.layout_refresh_action is not None:
            self.layout_refresh_action.setEnabled(can_refresh)
        unsaved = tr("Layout changes · unsaved") if dirty else tr("Layout changes")
        self.layout_persistence_button.setText(unsaved)
        self.layout_persistence_button.setAccessibleName(unsaved)
        self.layout_persistence_button.setToolTip(
            tr("Layout preview has unsaved changes") if dirty else tr("Layout changes")
        )
        self.layout_persistence_button.setEnabled(
            can_refresh or (can_edit_layout and (dirty or not self._layout_reset_all_preview))
        )
        self._sync_flow_direction_controls()

    def _saved_layout_snapshot(self) -> dict[str, object]:
        scopes: dict[str, dict[str, dict[str, object]]] = {}
        for (scope_pointer, node_pointer), value in self._saved_layout_nodes.items():
            scopes.setdefault(scope_pointer, {})[node_pointer] = dict(value)
        return {
            "schema_version": 2,
            "scopes": {
                scope_pointer: {node_pointer: nodes[node_pointer] for node_pointer in sorted(nodes)}
                for scope_pointer, nodes in sorted(scopes.items())
            },
            "custom_ports_by_scope": deepcopy(self._saved_layout_custom_ports_by_scope),
            "edge_endpoint_overrides_by_scope": deepcopy(
                self._saved_layout_edge_endpoint_overrides_by_scope
            ),
        }

    def layout_preview_snapshot(self) -> dict[str, object] | None:
        if not self._saved_layout_loaded:
            return None
        scopes: dict[str, dict[str, dict[str, object]]] = {}
        if self._layout_reset_coordinates_preview:
            shapes: dict[LayoutItemIdentity, str] = {
                identity: cast(str, entry["shape"])
                for identity, entry in self._saved_layout_nodes.items()
                if isinstance(entry.get("shape"), str)
            }
            for identity, shape in self._shape_overrides.items():
                if shape is None:
                    shapes.pop(identity, None)
                else:
                    shapes[identity] = shape
            for identity, shape_name in shapes.items():
                position = self._shape_preview_positions.get(identity)
                if position is None:
                    position = self._layout_preview_positions.get(identity)
                if position is not None:
                    scopes.setdefault(identity[0], {})[identity[1]] = {
                        "x": position.x(),
                        "y": position.y(),
                        "shape": shape_name,
                    }
        elif not self._layout_reset_all_preview:
            baseline = self._saved_layout_snapshot()
            raw_scopes = baseline.get("scopes")
            if isinstance(raw_scopes, dict):
                scopes = {
                    scope_pointer: {
                        node_pointer: dict(value)
                        for node_pointer, value in nodes.items()
                        if isinstance(value, dict)
                    }
                    for scope_pointer, nodes in raw_scopes.items()
                    if isinstance(scope_pointer, str) and isinstance(nodes, dict)
                }

        for (display_scope, display_id), position in self._layout_preview_positions.items():
            entry = scopes.setdefault(display_scope, {}).setdefault(
                display_id, {"x": position.x(), "y": position.y()}
            )
            entry["x"] = position.x()
            entry["y"] = position.y()

        for (display_scope, display_id), shape in self._shape_overrides.items():
            if self._layout_node_pointer_for_display_id(display_id) is None:
                continue
            shape_entry = scopes.setdefault(display_scope, {}).get(display_id)
            identity = (display_scope, display_id)
            shape_position = self._layout_preview_positions.get(identity)
            if shape_position is None:
                shape_position = self._shape_preview_positions.get(identity)
            if shape_entry is None:
                if shape_position is None:
                    continue
                shape_entry = {"x": shape_position.x(), "y": shape_position.y()}
                scopes[display_scope][display_id] = shape_entry
            if shape is None:
                shape_entry.pop("shape", None)
            else:
                shape_entry["shape"] = shape

        for nodes in scopes.values():
            for display_id in tuple(nodes):
                legacy_loop_pointer = self._legacy_loop_start_pointer(display_id)
                if legacy_loop_pointer is not None and legacy_loop_pointer in nodes:
                    nodes.pop(legacy_loop_pointer)

        custom_ports, edge_overrides = self._effective_layout_metadata()
        return {
            "schema_version": 2,
            "scopes": {
                scope_pointer: {node_pointer: nodes[node_pointer] for node_pointer in sorted(nodes)}
                for scope_pointer, nodes in sorted(scopes.items())
                if nodes
            },
            "custom_ports_by_scope": deepcopy(custom_ports),
            "edge_endpoint_overrides_by_scope": deepcopy(edge_overrides),
        }

    @staticmethod
    def _legacy_loop_start_pointer(display_id: str) -> str | None:
        if display_id.startswith("@loop:") and display_id.endswith(":start"):
            return display_id[len("@loop:") : -len(":start")]
        return None

    def _saved_layout_entry_for_display_id(
        self,
        display_scope: str,
        display_id: str,
        node: WorkflowGraphNode | None = None,
    ) -> dict[str, object] | None:
        if self._layout_reset_all_preview:
            return None
        return workflow_layout_entry_for_display(
            self._saved_layout_nodes,
            display_scope,
            display_id,
            node_pointer=None if node is None else node.pointer,
            node_scope=None if node is None else node.scope_pointer,
        )

    def _layout_entry_for_display_id(
        self,
        display_scope: str,
        display_id: str,
        node: WorkflowGraphNode | None = None,
    ) -> dict[str, object] | None:
        if self._layout_reset_all_preview:
            return None
        if self._draft_layout_projection_active:
            return self._draft_layout_entries.get((display_scope, display_id))
        return self._saved_layout_entry_for_display_id(display_scope, display_id, node)

    def _layout_item_position(
        self,
        display_scope: str,
        display_id: str,
        default_position: QPointF,
        node: WorkflowGraphNode | None = None,
        *,
        width: float = 16.0,
        height: float = 16.0,
        auto_position_is_display_space: bool = False,
    ) -> QPointF:
        auto_position = (
            QPointF(default_position)
            if auto_position_is_display_space
            else workflow_graph_flow_direction_position(
                default_position, width, height, self._flow_direction
            )
        )
        identity = (display_scope, display_id)
        preview = self._layout_preview_positions.get(identity)
        if preview is not None:
            return QPointF(preview)
        saved = self._layout_entry_for_display_id(display_scope, display_id, node)
        if saved is None or self._layout_reset_coordinates_preview:
            return auto_position
        x = saved.get("x")
        y = saved.get("y")
        if type(x) not in {int, float} or type(y) not in {int, float}:
            return auto_position
        return QPointF(float(cast(int | float, x)), float(cast(int | float, y)))

    def _layout_node_pointer_for_display_id(self, display_id: str) -> str | None:
        if self.model is None:
            return None
        node_pointers = {node.pointer for node in self.model.nodes}
        if display_id in node_pointers:
            return display_id
        if display_id.startswith("@loop:") and display_id.endswith((":start", ":end")):
            pointer = display_id[len("@loop:") : -len(":start")]
            if display_id.endswith(":end"):
                pointer = display_id[len("@loop:") : -len(":end")]
            return pointer if pointer in node_pointers else None
        return None

    def discard_layout_preview(self) -> bool:
        if not self._layout_preview_editable():
            return False
        changed = bool(
            self._layout_reset_all_preview
            or self._layout_reset_coordinates_preview
            or self._layout_preview_positions
            or self._shape_overrides
            or self._draft_layout_preview_dirty
            or self._layout_preview_custom_ports_by_scope is not None
            or self._layout_preview_edge_endpoint_overrides_by_scope is not None
            or (
                self._draft_layout_projection_active
                and self._capture_layout_metadata_state()
                != _LayoutPreviewMetadataState(
                    self._draft_layout_baseline_custom_ports_by_scope,
                    self._draft_layout_baseline_edge_endpoint_overrides_by_scope,
                )
            )
        )
        if not changed:
            return False
        self._layout_reset_all_preview = False
        self._layout_reset_coordinates_preview = False
        self._layout_preview_positions.clear()
        self._shape_overrides.clear()
        self._shape_preview_positions.clear()
        if self._draft_layout_projection_active:
            self._draft_layout_entries = {
                identity: dict(entry)
                for identity, entry in self._draft_layout_baseline_entries.items()
            }
            self._draft_layout_custom_ports_by_scope = deepcopy(
                self._draft_layout_baseline_custom_ports_by_scope
            )
            self._draft_layout_edge_endpoint_overrides_by_scope = deepcopy(
                self._draft_layout_baseline_edge_endpoint_overrides_by_scope
            )
            self._draft_layout_preview_dirty = False
        else:
            self._layout_preview_custom_ports_by_scope = None
            self._layout_preview_edge_endpoint_overrides_by_scope = None
        self._layout_preview_changed = False
        self._layout_preview_generation += 1
        self._invalidate_layout_history()
        self._rebuild_preserving_layout_selection()
        self.status_label.setText(tr("Layout changes discarded"))
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()
        return True

    def reset_layout_preview(self) -> bool:
        if (
            not self._layout_preview_editable()
            or self._layout_reset_all_preview
            or not self._saved_layout_loaded
        ):
            return False
        self._layout_reset_all_preview = True
        self._layout_reset_coordinates_preview = False
        self._draft_layout_entries.clear()
        self._layout_preview_positions.clear()
        self._shape_overrides.clear()
        self._shape_preview_positions.clear()
        self._layout_preview_changed = False
        self._layout_preview_generation += 1
        self._invalidate_layout_history()
        self._rebuild_preserving_layout_selection()
        self.status_label.setText(tr("Automatic layout is a preview; save to keep it."))
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()
        return True

    def reset_layout_coordinates_preview(self) -> bool:
        """Reset all position overrides while retaining saved and preview shapes."""
        if (
            not self._layout_preview_editable()
            or not self._saved_layout_loaded
            or self._layout_reset_all_preview
            or self._layout_reset_coordinates_preview
        ):
            return False
        shape_identities = {
            identity
            for identity, entry in self._saved_layout_nodes.items()
            if isinstance(entry.get("shape"), str)
        }
        shape_identities.update(
            identity for identity, shape in self._shape_overrides.items() if shape is not None
        )
        has_saved_coordinates = any(
            type(entry.get("x")) in {int, float} and type(entry.get("y")) in {int, float}
            for entry in self._saved_layout_nodes.values()
        )
        if (
            not shape_identities
            and not has_saved_coordinates
            and not self._layout_preview_positions
            and not self._shape_overrides
        ):
            return False

        before_positions = {
            identity: QPointF(position)
            for identity, position in self._layout_preview_positions.items()
        }
        previous_scope = self.current_scope_pointer
        previous_expanded = set(self._expanded_loop_pointers)
        selected_nodes = self._movable_pointers_from_selected_items()
        selected_pointer = self._selected_pointer
        selected_display_id = self._selected_display_id
        selected_property_path = (
            self._selected_property.path if self._selected_property is not None else None
        )
        selected_edge = self._selected_edge
        transform = self.graph_view.transform()
        horizontal = self.graph_view.horizontalScrollBar().value()
        vertical = self.graph_view.verticalScrollBar().value()

        self._layout_reset_coordinates_preview = True
        self._layout_preview_positions.clear()
        self._shape_preview_positions.clear()
        self._expanded_loop_pointers = (
            {node.pointer for node in self.model.nodes if node.loop_mode is not None}
            if self.model is not None
            else set()
        )
        generated: dict[LayoutItemIdentity, QPointF] = {}
        try:
            if self.model is not None:
                for scope in self.model.scopes:
                    targets = {
                        display_id
                        for display_scope, display_id in shape_identities
                        if display_scope == scope.pointer
                    }
                    if not targets:
                        continue
                    self.current_scope_pointer = scope.pointer
                    self._rebuild(preserve_view=True)
                    for display_id in targets:
                        item = self._display_items.get(display_id)
                        if item is not None:
                            generated[(scope.pointer, display_id)] = QPointF(item.pos())
        finally:
            self.current_scope_pointer = previous_scope
            self._expanded_loop_pointers = previous_expanded
            self._shape_preview_positions = generated
            self._rebuild(
                preserve_view=True,
                selected_pointer=selected_pointer,
                selected_display_id=selected_display_id,
                selected_display_ids=selected_nodes if len(selected_nodes) > 1 else None,
                selected_property_path=selected_property_path,
            )
            if selected_edge is not None and not selected_nodes:
                self.select_edge(selected_edge)
            self.graph_view.setTransform(transform)
            self.graph_view.horizontalScrollBar().setValue(horizontal)
            self.graph_view.verticalScrollBar().setValue(vertical)
            self.graph_view.sync_zoom_state()

        self._layout_undo_stack.append(
            _LayoutPreviewHistoryEntry(
                {},
                {},
                before_positions=before_positions,
                after_positions={},
                before_reset_coordinates=False,
                after_reset_coordinates=True,
            )
        )
        if len(self._layout_undo_stack) > _LAYOUT_PREVIEW_HISTORY_LIMIT:
            del self._layout_undo_stack[
                : len(self._layout_undo_stack) - _LAYOUT_PREVIEW_HISTORY_LIMIT
            ]
        self._layout_redo_stack.clear()
        self._layout_preview_generation += 1
        self._layout_preview_changed = False
        self.status_label.setText(tr("Automatic layout is a preview; save to keep it."))
        self._sync_layout_history_controls()
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()
        return True

    def commit_saved_layout_preview(self) -> None:
        self._layout_reset_all_preview = False
        self._layout_reset_coordinates_preview = False
        self._layout_preview_positions.clear()
        self._shape_overrides.clear()
        self._shape_preview_positions.clear()
        self._layout_preview_custom_ports_by_scope = None
        self._layout_preview_edge_endpoint_overrides_by_scope = None
        self._layout_preview_changed = False
        self._layout_preview_generation += 1
        self._invalidate_layout_history()
        self._rebuild_preserving_layout_selection()
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()

    def _rebuild_preserving_layout_selection(self) -> None:
        selected_nodes = self._movable_pointers_from_selected_items()
        selected_pointer = self._selected_pointer
        selected_display_id = self._selected_display_id
        if len(selected_nodes) == 1:
            selected_display_id = next(iter(selected_nodes))
            selected_item = self._display_items.get(selected_display_id)
            pointer = selected_item.data(1) if selected_item is not None else None
            selected_pointer = pointer if isinstance(pointer, str) else None
        self._rebuild(
            preserve_view=True,
            selected_pointer=selected_pointer,
            selected_display_id=selected_display_id,
        )
        if len(selected_nodes) > 1:
            self._replace_node_selection(selected_nodes)

    @overload
    def _capture_layout_preview_states(
        self, positions: dict[LayoutItemIdentity, QPointF]
    ) -> dict[LayoutItemIdentity, _LayoutPreviewNodeState]: ...

    @overload
    def _capture_layout_preview_states(
        self, positions: dict[str, QPointF]
    ) -> dict[LayoutItemIdentity, _LayoutPreviewNodeState]: ...

    def _capture_layout_preview_states(
        self, positions: Mapping[Any, QPointF]
    ) -> dict[LayoutItemIdentity, _LayoutPreviewNodeState]:
        identities = {
            identity if isinstance(identity, tuple) else (self.current_scope_pointer, identity)
            for identity in positions
        }
        if identities:
            identities.update(
                (self.current_scope_pointer, display_id)
                for display_id in self._visible_items
                if display_id.startswith(("@scope:", "@loop:"))
            )
        states: dict[LayoutItemIdentity, _LayoutPreviewNodeState] = {}
        for identity in identities:
            item = self._movable_node_item(identity)
            if item is None:
                return {}
            states[identity] = _LayoutPreviewNodeState(
                QPointF(item.pos()), identity in self._layout_preview_positions
            )
        return states

    def _record_layout_preview_history(
        self,
        before: dict[LayoutItemIdentity, _LayoutPreviewNodeState],
        after: dict[LayoutItemIdentity, _LayoutPreviewNodeState],
    ) -> bool:
        if not before or set(before) != set(after):
            return False
        if all(before[identity].position == after[identity].position for identity in before):
            for identity, state in before.items():
                if state.has_override:
                    self._layout_preview_positions[identity] = QPointF(state.position)
                else:
                    self._layout_preview_positions.pop(identity, None)
            return False

        self._layout_undo_stack.append(_LayoutPreviewHistoryEntry(dict(before), dict(after)))
        if len(self._layout_undo_stack) > _LAYOUT_PREVIEW_HISTORY_LIMIT:
            del self._layout_undo_stack[
                : len(self._layout_undo_stack) - _LAYOUT_PREVIEW_HISTORY_LIMIT
            ]
        self._layout_redo_stack.clear()
        return True

    def _record_layout_metadata_history(self, before: _LayoutPreviewMetadataState) -> bool:
        after = self._capture_layout_metadata_state()
        if before == after:
            return False
        self._layout_undo_stack.append(
            _LayoutPreviewHistoryEntry(
                {},
                {},
                before_metadata=before,
                after_metadata=after,
            )
        )
        if len(self._layout_undo_stack) > _LAYOUT_PREVIEW_HISTORY_LIMIT:
            del self._layout_undo_stack[
                : len(self._layout_undo_stack) - _LAYOUT_PREVIEW_HISTORY_LIMIT
            ]
        self._layout_redo_stack.clear()
        return True

    def _invalidate_layout_history(self) -> None:
        self._layout_undo_stack.clear()
        self._layout_redo_stack.clear()
        self._sync_layout_history_controls()

    def _sync_layout_history_controls(self) -> None:
        can_edit = (
            self._layout_preview_editable()
            and not self.graph_view.node_move_gesture_active
            and not self.graph_view.port_edit_gesture_active
        )
        can_undo = can_edit and bool(self._layout_undo_stack)
        can_redo = can_edit and bool(self._layout_redo_stack)
        if self.layout_undo_button is not None:
            self.layout_undo_button.setEnabled(can_undo)
        if self.layout_redo_button is not None:
            self.layout_redo_button.setEnabled(can_redo)
        if self.layout_undo_shortcut is not None:
            self.layout_undo_shortcut.setEnabled(can_undo)
        for shortcut in self.layout_redo_shortcuts:
            shortcut.setEnabled(can_redo)

    def _apply_layout_history_states(
        self, states: dict[LayoutItemIdentity, _LayoutPreviewNodeState]
    ) -> bool:
        if (
            not self._layout_preview_editable()
            or self.graph_view.node_move_gesture_active
            or not states
        ):
            return False
        valid_items_by_scope = (
            _layout_display_items_by_scope(self.model) if self.model is not None else {}
        )
        for identity in states:
            if identity[1] not in valid_items_by_scope.get(identity[0], set()):
                self._invalidate_layout_history()
                return False
        changed = False
        for identity, state in states.items():
            item = self._movable_node_item(identity)
            current_position = (
                item.pos() if item is not None else self._layout_preview_positions.get(identity)
            )
            if (
                current_position != state.position
                or (identity in self._layout_preview_positions) != state.has_override
            ):
                changed = True
                break
        if not changed:
            self._invalidate_layout_history()
            return False

        refresh_visible_geometry = False
        for identity, state in states.items():
            item = self._movable_node_item(identity)
            if item is not None:
                item.setPos(QPointF(state.position))
                refresh_visible_geometry = True
            if state.has_override:
                self._layout_preview_positions[identity] = QPointF(state.position)
            else:
                self._layout_preview_positions.pop(identity, None)
        self._layout_preview_generation += 1
        if refresh_visible_geometry:
            self._refresh_layout_preview_geometry()
        self.status_label.setText(
            tr("Node movement is a session-only preview; layout changes are not saved.")
        )
        self._sync_layout_arrangement_controls()
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()
        return True

    def undo_layout_preview(self) -> bool:
        if (
            not self._layout_preview_editable()
            or self.graph_view.node_move_gesture_active
            or self.graph_view.port_edit_gesture_active
            or not self._layout_undo_stack
        ):
            return False
        entry = self._layout_undo_stack[-1]
        if not self._apply_layout_history_entry(entry, before=True):
            return False
        self._layout_undo_stack.pop()
        self._layout_redo_stack.append(entry)
        self._sync_layout_history_controls()
        return True

    def redo_layout_preview(self) -> bool:
        if (
            not self._layout_preview_editable()
            or self.graph_view.node_move_gesture_active
            or self.graph_view.port_edit_gesture_active
            or not self._layout_redo_stack
        ):
            return False
        entry = self._layout_redo_stack[-1]
        if not self._apply_layout_history_entry(entry, before=False):
            return False
        self._layout_redo_stack.pop()
        self._layout_undo_stack.append(entry)
        self._sync_layout_history_controls()
        return True

    def _apply_layout_history_entry(
        self, entry: _LayoutPreviewHistoryEntry, *, before: bool
    ) -> bool:
        if entry.before_metadata is not None and entry.after_metadata is not None:
            state = entry.before_metadata if before else entry.after_metadata
            self._assign_layout_metadata_state(state)
            self._layout_preview_generation += 1
            undo_entries = list(self._layout_undo_stack)
            redo_entries = list(self._layout_redo_stack)
            self._rebuild_preserving_layout_selection()
            self._layout_undo_stack = undo_entries
            self._layout_redo_stack = redo_entries
            self._sync_layout_history_controls()
            self._sync_layout_persistence_controls()
            self.layout_preview_state_changed.emit()
            return True
        if entry.before_positions is None or entry.after_positions is None:
            return self._apply_layout_history_states(entry.before if before else entry.after)
        if (
            not self._layout_preview_editable()
            or self.graph_view.node_move_gesture_active
            or self.graph_view.port_edit_gesture_active
        ):
            return False
        positions = entry.before_positions if before else entry.after_positions
        self._layout_preview_positions = {
            identity: QPointF(position) for identity, position in positions.items()
        }
        self._layout_reset_coordinates_preview = (
            entry.before_reset_coordinates if before else entry.after_reset_coordinates
        )
        self._layout_preview_generation += 1
        undo_entries = list(self._layout_undo_stack)
        redo_entries = list(self._layout_redo_stack)
        self._rebuild_preserving_layout_selection()
        self._layout_undo_stack = undo_entries
        self._layout_redo_stack = redo_entries
        self._sync_layout_history_controls()
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()
        return True

    def _selected_movable_layout_positions(self) -> dict[LayoutItemIdentity, QPointF]:
        selected_items = self.graph_scene.selectedItems()
        if not self._layout_preview_editable() or len(selected_items) < 2:
            return {}
        positions = self._movable_selected_positions()
        return positions if len(positions) == len(selected_items) else {}

    def _layout_arrangement_positions(
        self,
        operation: LayoutArrangement,
        start_positions: dict[LayoutItemIdentity, QPointF],
    ) -> dict[LayoutItemIdentity, QPointF] | None:
        if operation in {"distribute_horizontal", "distribute_vertical"}:
            horizontal = operation == "distribute_horizontal"
            ordered = sorted(
                start_positions,
                key=lambda pointer: (
                    start_positions[pointer].x() if horizontal else start_positions[pointer].y(),
                    pointer,
                ),
            )
            if len(ordered) < 3:
                return None
            bounds = {
                pointer: item.sceneBoundingRect()
                for pointer in ordered
                if (item := self._movable_node_item(pointer)) is not None
            }
            if len(bounds) != len(ordered):
                return None
            first_bounds = bounds[ordered[0]]
            last_bounds = bounds[ordered[-1]]
            if horizontal:
                origin = first_bounds.left()
                span = last_bounds.right() - origin
                extents = sum(bounds[pointer].width() for pointer in ordered)
            else:
                origin = first_bounds.top()
                span = last_bounds.bottom() - origin
                extents = sum(bounds[pointer].height() for pointer in ordered)
            free_space = span - extents
            if free_space < 0.0:
                return None
            gap = free_space / (len(ordered) - 1)
            distributed_positions = dict(start_positions)
            cursor = origin
            for index, pointer in enumerate(ordered):
                item_bounds = bounds[pointer]
                size = item_bounds.width() if horizontal else item_bounds.height()
                if index not in {0, len(ordered) - 1}:
                    current = start_positions[pointer]
                    distributed_positions[pointer] = (
                        QPointF(current.x() + cursor - item_bounds.left(), current.y())
                        if horizontal
                        else QPointF(current.x(), current.y() + cursor - item_bounds.top())
                    )
                cursor += size + gap
            return distributed_positions

        bounds = {
            pointer: item.sceneBoundingRect()
            for pointer in start_positions
            if (item := self._movable_node_item(pointer)) is not None
        }
        if len(bounds) != len(start_positions):
            return None
        group_left = min(rect.left() for rect in bounds.values())
        group_right = max(rect.right() for rect in bounds.values())
        group_top = min(rect.top() for rect in bounds.values())
        group_bottom = max(rect.bottom() for rect in bounds.values())
        targets: dict[LayoutArrangement, tuple[bool, float]] = {
            "align_left": (True, group_left),
            "align_horizontal_center": (True, (group_left + group_right) / 2.0),
            "align_right": (True, group_right),
            "align_top": (False, group_top),
            "align_vertical_center": (False, (group_top + group_bottom) / 2.0),
            "align_bottom": (False, group_bottom),
        }
        horizontal, target = targets[operation]
        result: dict[LayoutItemIdentity, QPointF] = {}
        for pointer, current in start_positions.items():
            item_bounds = bounds[pointer]
            if horizontal:
                edge = {
                    "align_left": item_bounds.left(),
                    "align_horizontal_center": item_bounds.center().x(),
                    "align_right": item_bounds.right(),
                }[operation]
                result[pointer] = QPointF(current.x() + target - edge, current.y())
            else:
                edge = {
                    "align_top": item_bounds.top(),
                    "align_vertical_center": item_bounds.center().y(),
                    "align_bottom": item_bounds.bottom(),
                }[operation]
                result[pointer] = QPointF(current.x(), current.y() + target - edge)
        return result

    def _sync_layout_arrangement_controls(self) -> None:
        self._sync_layout_history_controls()
        button = self.layout_arrangement_button
        if button is None:
            return
        positions = self._selected_movable_layout_positions()
        for operation, action in self.layout_arrangement_actions.items():
            enabled = len(positions) >= 2
            if operation in {"distribute_horizontal", "distribute_vertical"}:
                enabled = (
                    enabled and self._layout_arrangement_positions(operation, positions) is not None
                )
            action.setEnabled(enabled)
        button.setEnabled(
            any(action.isEnabled() for action in self.layout_arrangement_actions.values())
        )

    def _apply_layout_arrangement(self, operation: LayoutArrangement) -> bool:
        start_positions = self._selected_movable_layout_positions()
        if len(start_positions) < 2:
            return False
        if (
            operation in {"distribute_horizontal", "distribute_vertical"}
            and len(start_positions) < 3
        ):
            return False
        target_positions = self._layout_arrangement_positions(operation, start_positions)
        if target_positions is None:
            self.status_label.setText(tr("Nodes cannot be evenly spaced without overlap"))
            self._sync_layout_arrangement_controls()
            return False
        before_states = self._capture_layout_preview_states(start_positions)
        if not set(start_positions).issubset(before_states):
            return False
        if not self._apply_layout_preview_positions(target_positions):
            return False
        self._finish_layout_preview(before_states)
        self._sync_layout_arrangement_controls()
        return True

    def set_node_details_expanded(self, expanded: bool) -> None:
        self.properties_panel.setVisible(expanded)
        label = tr("Hide node details") if expanded else tr("Show node details")
        self.node_details_toggle_button.setText(label)
        self.node_details_toggle_button.setAccessibleName(label)
        if expanded:
            available = max(600, self.splitter.width())
            self.splitter.setSizes([round(available * 0.68), round(available * 0.32)])

    def set_source(
        self,
        source_yaml: str,
        *,
        layout_source_identity: LayoutSourceIdentity | None = None,
    ) -> bool:
        if self.has_unapplied_property_fragment:
            self.status_label.setText(tr("Apply or discard the property fragment first"))
            return False
        if self._terminal_message_dirty:
            self.status_label.setText(tr("Apply or discard the terminal message first"))
            return False
        previous_model = self.model
        source_changed = previous_model is None or previous_model.source_yaml != source_yaml
        if not source_changed and layout_source_identity is None:
            layout_source_identity = self._layout_source_identity
        previous_scope = self.current_scope_pointer
        previous_selection = set(self._selected_node_pointers)
        if self._selected_display_id is not None:
            previous_selection.add(self._selected_display_id)
        previous_property_path = (
            self._selected_property.path if self._selected_property is not None else None
        )
        previous_layout_model = self._layout_source_model
        previous_layout_preview_dirty = self.layout_preview_dirty if source_changed else False
        can_carry_layout = bool(
            source_changed
            and previous_layout_model is not None
            and previous_layout_model.error is None
            and layout_source_identity is not None
            and layout_source_identity == self._layout_source_identity
        )
        source_layout = self._draft_layout_snapshot_for_reprojection() if can_carry_layout else None
        baseline_layout = (
            self._draft_layout_baseline_snapshot_for_reprojection() if can_carry_layout else None
        )
        next_model = parse_workflow_definition_graph(source_yaml)
        preserve_reprojected_view = bool(
            previous_model is not None
            and previous_model.error is None
            and next_model.error is None
            and layout_source_identity is not None
            and layout_source_identity == self._layout_source_identity
        )
        reprojected_scope = previous_scope
        reprojected_selection: dict[str, str] = {}
        reprojected_expanded_loops: set[str] = set()
        reprojected_property_path: tuple[str | int, ...] | None = None
        if preserve_reprojected_view and previous_model is not None:
            reprojected_scope, reprojected_selection, reprojected_expanded_loops = (
                self._map_reprojected_view_state(
                    previous_model,
                    next_model,
                    previous_scope,
                    previous_selection,
                    self._expanded_loop_pointers,
                )
            )
            old_single_selection = self._selected_display_id
            if old_single_selection is None and len(previous_selection) == 1:
                old_single_selection = next(iter(previous_selection))
            mapped_single_selection = reprojected_selection.get(old_single_selection or "")
            if previous_property_path is not None and mapped_single_selection is not None:
                mapped_node_pointer = mapped_single_selection
                if mapped_single_selection.startswith("@loop:"):
                    suffix = next(
                        (
                            value
                            for value in (":start", ":end")
                            if mapped_single_selection.endswith(value)
                        ),
                        None,
                    )
                    mapped_node_pointer = (
                        mapped_single_selection[len("@loop:") : -len(suffix)]
                        if suffix is not None
                        else ""
                    )
                mapped_node = next(
                    (node for node in next_model.nodes if node.pointer == mapped_node_pointer),
                    None,
                )
                if (
                    mapped_node is not None
                    and sum(prop.path == previous_property_path for prop in mapped_node.properties)
                    == 1
                ):
                    reprojected_property_path = previous_property_path
        carried_entries: dict[LayoutItemIdentity, dict[str, object]] = {}
        carried_baseline_entries: dict[LayoutItemIdentity, dict[str, object]] = {}
        carried_custom_ports: dict[str, object] = {}
        carried_edge_overrides: dict[str, object] = {}
        carried_baseline_custom_ports: dict[str, object] = {}
        carried_baseline_edge_overrides: dict[str, object] = {}
        if can_carry_layout and previous_layout_model is not None and source_layout is not None:
            if next_model.error is None:
                (
                    carried_entries,
                    carried_custom_ports,
                    carried_edge_overrides,
                ) = self._carry_forward_draft_layout_snapshot(
                    source_layout, previous_layout_model, next_model
                )
                if baseline_layout is not None:
                    (
                        carried_baseline_entries,
                        carried_baseline_custom_ports,
                        carried_baseline_edge_overrides,
                    ) = self._carry_forward_draft_layout_snapshot(
                        baseline_layout, previous_layout_model, next_model
                    )
            else:
                carried_entries = self._flatten_draft_layout_snapshot(source_layout)
                carried_custom_ports = self._layout_snapshot_metadata(
                    source_layout, "custom_ports_by_scope"
                )
                carried_edge_overrides = self._layout_snapshot_metadata(
                    source_layout, "edge_endpoint_overrides_by_scope"
                )
                if baseline_layout is not None:
                    carried_baseline_entries = self._flatten_draft_layout_snapshot(baseline_layout)
                    carried_baseline_custom_ports = self._layout_snapshot_metadata(
                        baseline_layout, "custom_ports_by_scope"
                    )
                    carried_baseline_edge_overrides = self._layout_snapshot_metadata(
                        baseline_layout, "edge_endpoint_overrides_by_scope"
                    )

        if source_changed and can_carry_layout:
            self._draft_layout_entries = carried_entries
            self._draft_layout_baseline_entries = carried_baseline_entries
            self._draft_layout_custom_ports_by_scope = carried_custom_ports
            self._draft_layout_edge_endpoint_overrides_by_scope = carried_edge_overrides
            self._draft_layout_baseline_custom_ports_by_scope = carried_baseline_custom_ports
            self._draft_layout_baseline_edge_endpoint_overrides_by_scope = (
                carried_baseline_edge_overrides
            )
            self._draft_layout_projection_active = True
            self._draft_layout_preview_dirty = previous_layout_preview_dirty
        elif source_changed:
            self._clear_saved_layout_baseline()
            self._draft_layout_entries.clear()
            self._draft_layout_baseline_entries.clear()
            self._clear_draft_layout_metadata()
            self._draft_layout_projection_active = False
            self._draft_layout_preview_dirty = False
        elif layout_source_identity != self._layout_source_identity:
            self._clear_saved_layout_baseline()
            self._draft_layout_entries.clear()
            self._draft_layout_baseline_entries.clear()
            self._clear_draft_layout_metadata()
            self._draft_layout_projection_active = False
            self._draft_layout_preview_dirty = False
        self._layout_source_identity = layout_source_identity
        if next_model.error is None:
            self._layout_source_model = next_model
        elif not can_carry_layout:
            self._layout_source_model = None
        self._layout_preview_generation += 1
        self.graph_view.cancel_node_move_gesture()
        self._invalidate_layout_history()
        self._layout_preview_positions.clear()
        self._shape_overrides.clear()
        self._shape_preview_positions.clear()
        self._layout_reset_all_preview = False
        self._layout_reset_coordinates_preview = False
        self._layout_preview_changed = False
        self.model = next_model
        self._stale = False
        self._sync_layout_editing_controls()
        if self.model.error is not None:
            self.current_scope_pointer = "/do"
            if self.model.error == "empty_source":
                self.status_label.setText(tr("Enter Workflow YAML to build the graph"))
            else:
                self.status_label.setText(tr("Graph fallback required · {p0}", p0=self.model.error))
        else:
            if preserve_reprojected_view:
                self.current_scope_pointer = reprojected_scope
                self._expanded_loop_pointers = reprojected_expanded_loops
            elif not any(scope.pointer == previous_scope for scope in self.model.scopes):
                self.current_scope_pointer = "/do"
            else:
                self.current_scope_pointer = previous_scope
            reason = ", ".join(self.model.reasons)
            self.status_label.setText(
                tr("Graph is partial · {p0}", p0=reason) if reason else tr("Graph view is ready")
            )
        self._selected_pointer = None
        self._selected_node_pointers.clear()
        self._selected_edge = None
        self._selected_property = None
        self._property_fragment_baseline = None
        self._terminal_message_baseline = None
        self._selected_property_row = -1
        self._selected_case_index = None
        self._rebuild(
            preserve_view=preserve_reprojected_view,
            selected_display_ids=(
                set(reprojected_selection.values()) if preserve_reprojected_view else None
            ),
            selected_property_path=reprojected_property_path,
        )
        return True

    @staticmethod
    def _layout_snapshot_metadata(layout: Mapping[str, object], key: str) -> dict[str, object]:
        value = layout.get(key)
        return dict(value) if isinstance(value, Mapping) else {}

    def _carry_forward_draft_layout_snapshot(
        self,
        source_layout: Mapping[str, object],
        previous_model: WorkflowDefinitionGraph,
        next_model: WorkflowDefinitionGraph,
    ) -> tuple[dict[LayoutItemIdentity, dict[str, object]], dict[str, object], dict[str, object]]:
        try:
            carried = carry_forward_definition_layout(
                source_layout,
                _layout_identity_graph(previous_model),
                _layout_identity_graph(next_model),
                previous_nodes_by_scope=_layout_display_items_by_scope(previous_model),
                new_nodes_by_scope=_layout_display_items_by_scope(next_model),
                previous_edges_by_scope=_layout_edge_keys_by_scope(previous_model),
                new_edges_by_scope=_layout_edge_keys_by_scope(next_model),
            )
        except (TypeError, ValueError):
            return {}, {}, {}
        entries: dict[LayoutItemIdentity, dict[str, object]] = {}
        raw_scopes = carried.get("scopes")
        if isinstance(raw_scopes, Mapping):
            for scope_pointer, raw_entries in raw_scopes.items():
                if not isinstance(scope_pointer, str) or not isinstance(raw_entries, Mapping):
                    continue
                for display_id, raw_entry in raw_entries.items():
                    if isinstance(display_id, str) and isinstance(raw_entry, Mapping):
                        entries[(scope_pointer, display_id)] = dict(raw_entry)
        return (
            entries,
            self._layout_snapshot_metadata(carried, "custom_ports_by_scope"),
            self._layout_snapshot_metadata(carried, "edge_endpoint_overrides_by_scope"),
        )

    def _map_reprojected_view_state(
        self,
        previous_model: WorkflowDefinitionGraph,
        next_model: WorkflowDefinitionGraph,
        current_scope: str,
        selected_display_ids: set[str],
        expanded_loop_pointers: set[str],
    ) -> tuple[str, dict[str, str], set[str]]:
        root_scope = next(
            (scope.pointer for scope in next_model.scopes if scope.parent_pointer is None), "/do"
        )
        previous_members = _layout_display_items_by_scope(previous_model)
        next_members = _layout_display_items_by_scope(next_model)
        if current_scope not in previous_members:
            return root_scope, {}, set()

        scope_entry_id = f"@scope:{current_scope}:entry"
        current_members = set(previous_members[current_scope])
        current_entries: dict[str, dict[str, object]] = {scope_entry_id: {"x": 0, "y": 0}}
        selection_tokens: dict[str, int] = {}
        next_token = 0
        for display_id in sorted(selected_display_ids):
            if display_id not in current_members:
                continue
            if display_id == scope_entry_id:
                selection_tokens[display_id] = 0
                continue
            next_token += 1
            current_entries[display_id] = {"x": next_token, "y": 0}
            selection_tokens[display_id] = next_token

        previous_scope_members = {
            pointer: set(items) for pointer, items in previous_members.items()
        }
        previous_scope_members[current_scope].add(scope_entry_id)
        next_scope_members = {pointer: set(items) for pointer, items in next_members.items()}
        for scope_pointer in next_scope_members:
            next_scope_members[scope_pointer].add(f"@scope:{scope_pointer}:entry")
        try:
            carried_current = carry_forward_definition_layout(
                {"schema_version": 1, "scopes": {current_scope: current_entries}},
                _layout_identity_graph(previous_model),
                _layout_identity_graph(next_model),
                previous_nodes_by_scope=previous_scope_members,
                new_nodes_by_scope=next_scope_members,
            )
        except (TypeError, ValueError):
            carried_current = {"schema_version": 1, "scopes": {}}

        raw_current_scopes = carried_current.get("scopes")
        if not isinstance(raw_current_scopes, Mapping) or len(raw_current_scopes) != 1:
            mapped_scope = root_scope
            mapped_selection: dict[str, str] = {}
        else:
            raw_scope_pointer, raw_entries = next(iter(raw_current_scopes.items()))
            if not isinstance(raw_scope_pointer, str) or not isinstance(raw_entries, Mapping):
                mapped_scope = root_scope
                mapped_selection = {}
            else:
                mapped_scope = raw_scope_pointer
                mapped_selection = {}
                for old_display_id, token in selection_tokens.items():
                    if token == 0:
                        scope_entry_display_id = f"@scope:{mapped_scope}:entry"
                        if scope_entry_display_id in raw_entries:
                            mapped_selection[old_display_id] = scope_entry_display_id
                        continue
                    mapped_display_id = next(
                        (
                            display_id
                            for display_id, entry in raw_entries.items()
                            if isinstance(display_id, str)
                            and isinstance(entry, Mapping)
                            and entry.get("x") == token
                            and entry.get("y") == 0
                        ),
                        None,
                    )
                    if mapped_display_id is not None:
                        mapped_selection[old_display_id] = mapped_display_id

        loop_entries_by_scope: dict[str, dict[str, dict[str, object]]] = {}
        for scope_pointer, members in previous_members.items():
            loop_entries: dict[str, dict[str, object]] = {}
            for loop_pointer in expanded_loop_pointers:
                display_id = f"@loop:{loop_pointer}:start"
                if display_id in members:
                    loop_entries[display_id] = {"x": 0, "y": 0}
            if loop_entries:
                loop_entries_by_scope[scope_pointer] = loop_entries
        mapped_expanded_loops: set[str] = set()
        if loop_entries_by_scope:
            try:
                carried_loops = carry_forward_definition_layout(
                    {"schema_version": 1, "scopes": loop_entries_by_scope},
                    _layout_identity_graph(previous_model),
                    _layout_identity_graph(next_model),
                    previous_nodes_by_scope=previous_members,
                    new_nodes_by_scope=next_members,
                )
            except (TypeError, ValueError):
                carried_loops = {"schema_version": 1, "scopes": {}}
            raw_loop_scopes = carried_loops.get("scopes")
            if isinstance(raw_loop_scopes, Mapping):
                for raw_entries in raw_loop_scopes.values():
                    if not isinstance(raw_entries, Mapping):
                        continue
                    for display_id in raw_entries:
                        if (
                            isinstance(display_id, str)
                            and display_id.startswith("@loop:")
                            and display_id.endswith(":start")
                        ):
                            mapped_expanded_loops.add(display_id[len("@loop:") : -len(":start")])
        return mapped_scope, mapped_selection, mapped_expanded_loops

    def _restore_property_path(self, path: tuple[str | int, ...] | None) -> None:
        if path is None:
            return
        matching_rows = [
            row
            for row in range(self.property_list.count())
            if self.property_list.item(row).data(Qt.ItemDataRole.UserRole) == path
        ]
        if len(matching_rows) != 1:
            return
        row = matching_rows[0]
        item = self.property_list.item(row)
        self._restoring_selection = True
        self.property_list.setCurrentRow(row)
        self._restoring_selection = False
        self._property_selection_changed(item, None)

    @staticmethod
    def _flatten_draft_layout_snapshot(
        layout: Mapping[str, object],
    ) -> dict[LayoutItemIdentity, dict[str, object]]:
        entries: dict[LayoutItemIdentity, dict[str, object]] = {}
        raw_scopes = layout.get("scopes")
        if not isinstance(raw_scopes, Mapping):
            return entries
        for scope_pointer, raw_entries in raw_scopes.items():
            if not isinstance(scope_pointer, str) or not isinstance(raw_entries, Mapping):
                continue
            for display_id, entry in raw_entries.items():
                if isinstance(display_id, str) and isinstance(entry, Mapping):
                    entries[(scope_pointer, display_id)] = dict(entry)
        return entries

    def _draft_layout_baseline_snapshot_for_reprojection(self) -> dict[str, object]:
        if self._draft_layout_projection_active:
            scopes: dict[str, dict[str, dict[str, object]]] = {}
            for (scope_pointer, display_id), entry in self._draft_layout_baseline_entries.items():
                scopes.setdefault(scope_pointer, {})[display_id] = dict(entry)
            return {
                "schema_version": 2,
                "scopes": scopes,
                "custom_ports_by_scope": dict(self._draft_layout_baseline_custom_ports_by_scope),
                "edge_endpoint_overrides_by_scope": dict(
                    self._draft_layout_baseline_edge_endpoint_overrides_by_scope
                ),
            }
        if self._saved_layout_loaded:
            return self._saved_layout_snapshot()
        return {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": {},
            "edge_endpoint_overrides_by_scope": {},
        }

    def _draft_layout_snapshot_for_reprojection(self) -> dict[str, object]:
        scopes: dict[str, dict[str, dict[str, object]]] = {}
        if self._layout_reset_all_preview:
            custom_ports, edge_overrides = self._effective_layout_metadata()
            return {
                "schema_version": 2,
                "scopes": scopes,
                "custom_ports_by_scope": deepcopy(custom_ports),
                "edge_endpoint_overrides_by_scope": deepcopy(edge_overrides),
            }

        if self._draft_layout_projection_active:
            for (scope_pointer, display_id), entry in self._draft_layout_entries.items():
                scopes.setdefault(scope_pointer, {})[display_id] = dict(entry)
        elif self._saved_layout_loaded:
            snapshot = self.layout_preview_snapshot()
            raw_scopes = snapshot.get("scopes") if snapshot is not None else None
            if isinstance(raw_scopes, Mapping):
                for scope_pointer, raw_entries in raw_scopes.items():
                    if not isinstance(scope_pointer, str) or not isinstance(raw_entries, Mapping):
                        continue
                    scopes[scope_pointer] = {
                        display_id: dict(raw_entry)
                        for display_id, raw_entry in raw_entries.items()
                        if isinstance(display_id, str) and isinstance(raw_entry, Mapping)
                    }
        else:
            for (scope_pointer, display_id), entry in self._draft_layout_entries.items():
                scopes.setdefault(scope_pointer, {})[display_id] = dict(entry)

        model = self.model
        if model is not None and model.error is None:
            visible_scope = scopes.setdefault(self.current_scope_pointer, {})
            for display_id, item in self._display_items.items():
                entry = visible_scope.setdefault(display_id, {})
                entry["x"] = item.pos().x()
                entry["y"] = item.pos().y()
                shape = getattr(item, "_shape", None)
                if isinstance(shape, str) and shape in WORKFLOW_NODE_SHAPES:
                    entry["shape"] = shape

        for identity, position in self._layout_preview_positions.items():
            entry = scopes.setdefault(identity[0], {}).setdefault(identity[1], {})
            entry["x"] = position.x()
            entry["y"] = position.y()

        for identity, shape in self._shape_overrides.items():
            shape_entry = scopes.setdefault(identity[0], {}).get(identity[1])
            preview_position = self._layout_preview_positions.get(identity)
            if preview_position is None:
                preview_position = self._shape_preview_positions.get(identity)
            if shape_entry is None:
                if preview_position is None:
                    continue
                shape_entry = {"x": preview_position.x(), "y": preview_position.y()}
                scopes[identity[0]][identity[1]] = shape_entry
            if shape is None:
                shape_entry.pop("shape", None)
            else:
                shape_entry["shape"] = shape

        custom_ports, edge_overrides = self._effective_layout_metadata()
        return {
            "schema_version": 2,
            "scopes": scopes,
            "custom_ports_by_scope": deepcopy(custom_ports),
            "edge_endpoint_overrides_by_scope": deepcopy(edge_overrides),
        }

    def clear_draft_layout_projection(self) -> None:
        self._draft_layout_entries.clear()
        self._draft_layout_baseline_entries.clear()
        self._clear_draft_layout_metadata()
        self._draft_layout_projection_active = False
        self._draft_layout_preview_dirty = False
        self._layout_preview_custom_ports_by_scope = None
        self._layout_preview_edge_endpoint_overrides_by_scope = None
        self._layout_source_identity = None
        self._layout_source_model = None

    def _clear_draft_layout_metadata(self) -> None:
        self._draft_layout_custom_ports_by_scope.clear()
        self._draft_layout_edge_endpoint_overrides_by_scope.clear()
        self._draft_layout_baseline_custom_ports_by_scope.clear()
        self._draft_layout_baseline_edge_endpoint_overrides_by_scope.clear()

    def mark_source_stale(self) -> None:
        self._layout_preview_generation += 1
        self._stale = True
        self.graph_view.cancel_node_move_gesture()
        self.graph_view.cancel_port_edit_gesture()
        self._invalidate_layout_history()
        self._sync_layout_editing_controls()
        self.status_label.setText(tr("Draft changed · refresh the graph view"))
        self.open_child_scope_button.setEnabled(False)
        self._update_property_controls()

    def set_read_only(self, read_only: bool) -> None:
        self._read_only = read_only
        if read_only:
            self.graph_view.cancel_node_move_gesture()
            self.graph_view.cancel_port_edit_gesture()
        self._sync_layout_editing_controls()
        self._sync_layout_persistence_controls()
        self._update_property_controls()
        self._sync_port_handles()

    @property
    def layout_preview_generation(self) -> int:
        return self._layout_preview_generation

    def clear_saved_layout_baseline(self) -> None:
        had_baseline = (
            self._saved_layout_loaded
            or bool(self._saved_layout_nodes)
            or self._saved_layout_definition_id is not None
        )
        self._layout_preview_generation += 1
        self.clear_draft_layout_projection()
        self._clear_saved_layout_baseline()
        if (
            had_baseline
            and self.model is not None
            and self.model.error is None
            and not self.has_unapplied_property_fragment
            and not self._terminal_message_dirty
        ):
            selected_nodes = self._movable_pointers_from_selected_items()
            selected_pointer = self._selected_pointer
            selected_display_id = self._selected_display_id
            if len(selected_nodes) == 1:
                selected_display_id = next(iter(selected_nodes))
                selected_item = self._display_items.get(selected_display_id)
                pointer = selected_item.data(1) if selected_item is not None else None
                selected_pointer = pointer if isinstance(pointer, str) else None
            self._rebuild(
                preserve_view=True,
                selected_pointer=selected_pointer,
                selected_display_id=selected_display_id,
            )
            if len(selected_nodes) > 1:
                self._replace_node_selection(selected_nodes)
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()

    def _clear_saved_layout_baseline(self) -> None:
        self._saved_layout_nodes.clear()
        self._saved_layout_custom_ports_by_scope.clear()
        self._saved_layout_edge_endpoint_overrides_by_scope.clear()
        self._layout_preview_custom_ports_by_scope = None
        self._layout_preview_edge_endpoint_overrides_by_scope = None
        self._saved_layout_definition_id = None
        self._saved_layout_definition_revision = None
        self._saved_layout_loaded = False
        self._saved_layout_revision = None
        self._layout_load_in_flight = False
        self._layout_refresh_required = False

    def apply_saved_layout_baseline(
        self,
        definition_id: str,
        definition_revision: int,
        layout_revision: int,
        layout: object,
    ) -> Literal["applied", "invalid"]:
        model = self.model
        if (
            not isinstance(definition_id, str)
            or not definition_id
            or type(definition_revision) is not int
            or definition_revision < 1
            or type(layout_revision) is not int
            or layout_revision < 0
            or model is None
            or model.error is not None
        ):
            return "invalid"

        parsed_layout = parse_workflow_layout_snapshot(layout)
        if parsed_layout is None:
            return "invalid"
        scopes = _layout_display_items_by_scope(model)
        node_map = {node.pointer: node for node in model.nodes}
        normalized: dict[tuple[str, str], dict[str, object]] = {}
        for (scope_pointer, node_pointer), entry in parsed_layout.entries.items():
            if scope_pointer not in scopes or node_pointer not in scopes[scope_pointer]:
                return "invalid"
            model_pointer = self._layout_node_pointer_for_display_id(node_pointer)
            node = node_map.get(model_pointer or "")
            if (node is None and not node_pointer.startswith("@scope:")) or (
                entry.has_shape and (node is None or node_pointer.startswith("@scope:"))
            ):
                return "invalid"
            normalized_value: dict[str, object] = {"x": entry.x, "y": entry.y}
            if entry.has_shape:
                normalized_value["shape"] = entry.shape
            normalized[(scope_pointer, node_pointer)] = normalized_value

        prior_nodes = self._saved_layout_nodes
        custom_ports = dict(parsed_layout.custom_ports_by_scope or {})
        edge_overrides = dict(parsed_layout.edge_endpoint_overrides_by_scope or {})
        prior_identity = (
            self._saved_layout_definition_id,
            self._saved_layout_definition_revision,
            self._saved_layout_revision,
        )
        if prior_identity == (definition_id, definition_revision, layout_revision) and (
            prior_nodes == normalized
            and self._saved_layout_custom_ports_by_scope == custom_ports
            and self._saved_layout_edge_endpoint_overrides_by_scope == edge_overrides
        ):
            self._saved_layout_loaded = True
            self._layout_load_in_flight = False
            self._layout_refresh_required = False
            self._sync_layout_persistence_controls()
            return "applied"
        if self._saved_layout_loaded and (
            prior_identity != (definition_id, definition_revision, layout_revision)
            or prior_nodes != normalized
            or self._saved_layout_custom_ports_by_scope != custom_ports
            or self._saved_layout_edge_endpoint_overrides_by_scope != edge_overrides
        ):
            self._invalidate_layout_history()
        selected_nodes = self._movable_pointers_from_selected_items()
        selected_pointer = self._selected_pointer
        selected_display_id = self._selected_display_id
        if len(selected_nodes) == 1:
            selected_display_id = next(iter(selected_nodes))
            selected_item = self._display_items.get(selected_display_id)
            selected_pointer_value = selected_item.data(1) if selected_item is not None else None
            selected_pointer = (
                selected_pointer_value if isinstance(selected_pointer_value, str) else None
            )
        self.clear_draft_layout_projection()
        self._layout_source_identity = (definition_id, definition_revision)
        self._layout_source_model = model
        self._saved_layout_nodes = normalized
        self._saved_layout_custom_ports_by_scope = custom_ports
        self._saved_layout_edge_endpoint_overrides_by_scope = edge_overrides
        self._layout_preview_custom_ports_by_scope = None
        self._layout_preview_edge_endpoint_overrides_by_scope = None
        self._saved_layout_definition_id = definition_id
        self._saved_layout_definition_revision = definition_revision
        self._saved_layout_loaded = True
        self._saved_layout_revision = layout_revision
        self._layout_load_in_flight = False
        self._layout_refresh_required = False
        self._rebuild(
            preserve_view=True,
            selected_pointer=selected_pointer,
            selected_display_id=selected_display_id,
        )
        if len(selected_nodes) > 1:
            self._replace_node_selection(selected_nodes)
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()
        return "applied"

    def _sync_layout_editing_controls(self) -> None:
        snap_action = self.graph_navigation_toolbar.snap_action
        if snap_action is not None:
            snap_action.setEnabled(
                self._layout_editing_enabled
                and not self._read_only
                and not self._stale
                and not self._layout_save_in_flight
            )
        self._sync_layout_history_controls()
        self._sync_layout_persistence_controls()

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

    def preserve_view_for_layout_change(self) -> None:
        self.graph_view.preserve_view_until_layout_settles(
            reset_state=True,
            center_on_restore=True,
        )

    def clear_unapplied_property_fragment(self, *, preserve_selection: bool = False) -> None:
        if not preserve_selection:
            self._selected_property = None
            self._selected_property_row = -1
        self._property_fragment_baseline = None
        _set_plain_text_without_signal(self.property_editor, "")
        self._update_property_controls()

    @property
    def node_items(self) -> dict[str, QGraphicsItem]:
        return dict(self._node_items)

    def _movable_node_item(self, identity: LayoutItemIdentity | str) -> QGraphicsItem | None:
        model = self.model
        if isinstance(identity, str):
            identity = (self.current_scope_pointer, identity)
        display_scope, display_id = identity
        item = self._visible_items.get(display_id)
        if (
            display_scope != self.current_scope_pointer
            or model is None
            or model.error is not None
            or item is None
            or item.data(0) != display_id
            or not item.flags() & QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
        ):
            return None
        if display_id.startswith("@scope:"):
            return (
                item
                if display_id
                in {
                    f"@scope:{display_scope}:entry",
                    f"@scope:{display_scope}:exit",
                }
                else None
            )

        pointer = self._layout_node_pointer_for_display_id(display_id)
        if pointer is None:
            return None
        try:
            node = model.node(pointer)
        except KeyError:
            return None
        if display_id.startswith("@loop:"):
            if node.loop_mode is None and node.operation not in {"for", "while", "repeat-until"}:
                return None
        elif node.pointer != display_id:
            return None
        return item

    def _movable_node_pointer_at(self, position: QPoint) -> LayoutItemIdentity | None:
        if not self._layout_preview_editable():
            return None
        point = self.graph_view.mapToScene(position)
        for item in self.graph_scene.items(point):
            current: QGraphicsItem | None = item
            while current is not None:
                display_id = current.data(0)
                if isinstance(display_id, str):
                    identity = (self.current_scope_pointer, display_id)
                    if self._movable_node_item(identity) is current:
                        return identity
                if isinstance(current, _DefinitionGraphNodeItem):
                    break
                current = current.parentItem()
        return None

    def _movable_pointers_from_selected_items(self) -> set[str]:
        pointers: set[str] = set()
        for item in self.graph_scene.selectedItems():
            display_id = item.data(0)
            if (
                isinstance(display_id, str)
                and self._movable_node_item((self.current_scope_pointer, display_id)) is item
            ):
                pointers.add(display_id)
        return pointers

    def _movable_selected_pointers(self) -> set[str]:
        return self._movable_pointers_from_selected_items()

    def _movable_selected_positions(self) -> dict[LayoutItemIdentity, QPointF]:
        selected_items = self.graph_scene.selectedItems()
        if not selected_items:
            return {}
        positions: dict[LayoutItemIdentity, QPointF] = {}
        for item in selected_items:
            display_id = item.data(0)
            identity = (
                (self.current_scope_pointer, display_id) if isinstance(display_id, str) else None
            )
            if (
                identity is None
                or self._movable_node_item(identity) is not item
                or identity in positions
            ):
                return {}
            positions[identity] = item.pos()
        return positions

    def _replace_node_selection(self, pointers: set[str]) -> bool:
        if self.has_unapplied_property_fragment:
            self.status_label.setText(
                tr(
                    "Apply or discard the property fragment first"
                    if self._property_fragment_dirty
                    else "Apply or discard the terminal message first"
                )
            )
            return False
        selected_items = {
            pointer: item
            for pointer in pointers
            if (item := self._movable_node_item((self.current_scope_pointer, pointer))) is not None
        }
        self._restoring_selection = True
        try:
            self.graph_scene.clearSelection()
            for pointer in sorted(selected_items):
                selected_items[pointer].setSelected(True)
        finally:
            self._restoring_selection = False
        self._selected_edge = None
        self._apply_edge_selection()
        self._selection_changed()
        return True

    def clear_graph_selection(self) -> bool:
        if self.has_unapplied_property_fragment:
            self.status_label.setText(
                tr(
                    "Apply or discard the property fragment first"
                    if self._property_fragment_dirty
                    else "Apply or discard the terminal message first"
                )
            )
            return False
        if self._selected_edge is None and not self.graph_scene.selectedItems():
            return False
        self._restoring_selection = True
        try:
            self.graph_scene.clearSelection()
        finally:
            self._restoring_selection = False
        self._selected_edge = None
        self._apply_edge_selection()
        self._selection_changed()
        return True

    def _apply_layout_preview_delta(
        self,
        start_positions: dict[LayoutItemIdentity, QPointF],
        anchor_pointer: LayoutItemIdentity,
        delta: QPointF,
        *,
        temporary_snap_disable: bool,
    ) -> None:
        if not self._layout_preview_editable() or anchor_pointer not in start_positions:
            return
        if self.graph_view.snap_enabled and not temporary_snap_disable:
            spacing = self.graph_view.grid_spacing
            anchor_position = start_positions[anchor_pointer]
            target_position = QPointF(
                snap_workflow_graph_coordinate(anchor_position.x() + delta.x(), spacing),
                snap_workflow_graph_coordinate(anchor_position.y() + delta.y(), spacing),
            )
            delta = target_position - anchor_position
        self._apply_layout_preview_positions(
            {pointer: start_position + delta for pointer, start_position in start_positions.items()}
        )

    @overload
    def _apply_layout_preview_positions(
        self, positions: dict[LayoutItemIdentity, QPointF]
    ) -> bool: ...

    @overload
    def _apply_layout_preview_positions(self, positions: dict[str, QPointF]) -> bool: ...

    def _apply_layout_preview_positions(self, positions: Mapping[Any, QPointF]) -> bool:
        if not self._layout_preview_editable() or not positions:
            return False
        scoped_positions: dict[LayoutItemIdentity, QPointF] = {}
        for identity, position in positions.items():
            scoped_identity = (
                identity if isinstance(identity, tuple) else (self.current_scope_pointer, identity)
            )
            scoped_positions[scoped_identity] = position
        selected_items = self.graph_scene.selectedItems()
        selected_positions = self._movable_selected_positions()
        if (
            len(selected_items) != len(scoped_positions)
            or len(selected_positions) != len(selected_items)
            or set(selected_positions) != set(scoped_positions)
        ):
            return False
        items: dict[LayoutItemIdentity, QGraphicsItem] = {}
        for identity in scoped_positions:
            item = self._movable_node_item(identity)
            if item is None:
                return False
            items[identity] = item
        if all(
            items[identity].pos() == position for identity, position in scoped_positions.items()
        ):
            return False
        self._pin_visible_endpoint_positions()
        for identity, position in scoped_positions.items():
            items[identity].setPos(QPointF(position))
            self._layout_preview_positions[identity] = QPointF(position)
        self._layout_preview_generation += 1
        self._layout_preview_changed = True
        self._refresh_layout_preview_geometry()
        self._sync_layout_arrangement_controls()
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()
        return True

    def _pin_visible_endpoint_positions(self) -> None:
        display_scope = self.current_scope_pointer
        for display_id, item in self._visible_items.items():
            if not display_id.startswith(("@scope:", "@loop:")):
                continue
            identity = (display_scope, display_id)
            if identity not in self._layout_preview_positions:
                self._layout_preview_positions[identity] = QPointF(item.pos())

    def _finish_layout_preview(
        self,
        before_states: dict[LayoutItemIdentity, _LayoutPreviewNodeState] | None = None,
    ) -> None:
        has_preview_change = self._layout_preview_changed
        if before_states is not None and has_preview_change:
            after_states = self._capture_layout_preview_states(
                {identity: state.position for identity, state in before_states.items()}
            )
            if set(before_states) == set(after_states):
                has_preview_change = self._record_layout_preview_history(
                    before_states, after_states
                )
            else:
                self._invalidate_layout_history()
                has_preview_change = False
        if has_preview_change:
            self.status_label.setText(
                tr("Node movement is a session-only preview; layout changes are not saved.")
            )
        self._layout_preview_changed = False
        self._sync_layout_history_controls()
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()

    def _node_hit_at(self, position: QPoint) -> bool:
        point = self.graph_view.mapToScene(position)
        known_nodes = (*self._node_items.values(), *self._display_items.values())
        for item in self.graph_scene.items(point):
            current: QGraphicsItem | None = item
            while current is not None:
                if isinstance(current, _DefinitionGraphNodeItem) or current in known_nodes:
                    return True
                current = current.parentItem()
        return False

    def _display_item_at(self, position: QPoint) -> tuple[str, QGraphicsItem] | None:
        point = self.graph_view.mapToScene(position)
        for item in self.graph_scene.items(point):
            current: QGraphicsItem | None = item
            while current is not None:
                display_id = current.data(0)
                if isinstance(display_id, str) and self._display_items.get(display_id) is current:
                    return display_id, current
                current = current.parentItem()
        return None

    def _port_candidates_for_display(
        self, display_id: str, item: QGraphicsItem
    ) -> tuple[tuple[Literal["standard", "custom"], str, QPointF], ...]:
        path = self._item_path(item)
        bounds = item.sceneBoundingRect()
        shape = self._item_shape(item)
        candidates: list[tuple[Literal["standard", "custom"], str, QPointF]] = [
            ("standard", candidate.key, candidate.point)
            for candidate in workflow_standard_port_candidates(path, bounds, shape)
        ]
        custom_ports_by_scope, _edge_overrides = self._effective_layout_metadata()
        scoped_ports = custom_ports_by_scope.get(self.current_scope_pointer)
        owner_ports = scoped_ports.get(display_id) if isinstance(scoped_ports, Mapping) else None
        if isinstance(owner_ports, Mapping):
            for port_uuid, record in owner_ports.items():
                if not isinstance(port_uuid, str) or not isinstance(record, Mapping):
                    continue
                anchor = workflow_custom_port_anchor(path, bounds, record.get("u"), record.get("v"))
                if anchor is not None:
                    candidates.append(("custom", f"custom:{port_uuid}", anchor.point))
        return tuple(candidates)

    def _add_port_overlay_handle(
        self,
        kind: Literal["standard", "custom", "endpoint"],
        display_id: str,
        point: QPointF,
        *,
        key: str | None = None,
        side: Literal["source", "target"] | None = None,
    ) -> None:
        size = 11.0 if kind == "endpoint" else 8.0
        item = QGraphicsEllipseItem(-size / 2.0, -size / 2.0, size, size)
        colors = {
            "standard": (QColor("#ffffff"), QColor("#286c94")),
            "custom": (QColor("#28b4a6"), QColor("#075e56")),
            "endpoint": (QColor("#ffd56b"), QColor("#865600")),
        }
        fill, outline = colors[kind]
        item.setBrush(QBrush(fill))
        item.setPen(QPen(outline, 1.5))
        item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations, True)
        item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        item.setZValue(12.0 if kind == "endpoint" else 11.0)
        item.setPos(point)
        item.setData(0, f"layout_port_{kind}")
        self.graph_scene.addItem(item)
        self._port_overlay_handles.append(
            _PortOverlayHandle(item, kind, display_id, point, key, side)
        )

    def _selected_edge_item(self) -> QGraphicsPathItem | None:
        selection = self._selected_edge
        if selection is None or selection.is_trunk:
            return None
        return next(
            (
                item
                for item in self._edge_items
                if isinstance(item, QGraphicsPathItem) and item.data(8) == selection
            ),
            None,
        )

    def _sync_port_handles(self) -> None:
        for handle in self._port_overlay_handles:
            if handle.item.scene() is self.graph_scene:
                self.graph_scene.removeItem(handle.item)
        self._port_overlay_handles.clear()
        if not self._layout_preview_editable():
            return

        edge_item = self._selected_edge_item()
        targets: list[tuple[str, QGraphicsItem]] = []
        if edge_item is not None:
            endpoint_ids = edge_item.data(9)
            if isinstance(endpoint_ids, tuple) and len(endpoint_ids) == 2:
                for display_id in endpoint_ids:
                    if isinstance(display_id, str) and display_id in self._display_items:
                        if display_id not in {identity for identity, _item in targets}:
                            targets.append((display_id, self._display_items[display_id]))
        elif self._selected_display_id is not None:
            item = self._display_items.get(self._selected_display_id)
            if item is not None and len(self.graph_scene.selectedItems()) == 1:
                targets.append((self._selected_display_id, item))

        for display_id, item in targets:
            for kind, key, point in self._port_candidates_for_display(display_id, item):
                self._add_port_overlay_handle(kind, display_id, point, key=key)

        if edge_item is None:
            return
        endpoints = edge_item.data(9)
        start = edge_item.data(4)
        end = edge_item.data(5)
        if (
            not isinstance(endpoints, tuple)
            or len(endpoints) != 2
            or not isinstance(start, QPointF)
            or not isinstance(end, QPointF)
        ):
            return
        source_id, target_id = endpoints
        source_point = QPointF(start)
        selection = self._selected_edge
        model = self.model
        source_node = None
        if model is not None and selection is not None:
            try:
                source_node = model.node(selection.source)
            except KeyError:
                pass
        if (
            source_node is not None
            and source_node.operation == "switch"
            and selection is not None
            and selection.kind in {"branch", "fallthrough"}
            and source_id in self._display_items
        ):
            source_item = self._display_items[source_id]
            _custom_ports, edge_overrides = self._effective_layout_metadata()
            scoped_overrides = edge_overrides.get(self.current_scope_pointer)
            edge_override = (
                scoped_overrides.get(selection.canonical_key)
                if isinstance(scoped_overrides, Mapping)
                else None
            )
            source_override = (
                edge_override.get("source") if isinstance(edge_override, Mapping) else None
            )
            matching_override = isinstance(source_override, str) and any(
                key == source_override
                for _kind, key, _point in self._port_candidates_for_display(source_id, source_item)
            )
            if not matching_override:
                output_side = {
                    "top_to_bottom": "bottom",
                    "left_to_right": "right",
                    "right_to_left": "left",
                    "bottom_to_top": "top",
                }[self._flow_direction]
                source_point = shape_port_point(
                    self._item_path(source_item),
                    source_item.sceneBoundingRect(),
                    cast(Any, output_side),
                )
        self._add_port_overlay_handle("endpoint", source_id, source_point, side="source")
        self._add_port_overlay_handle("endpoint", target_id, end, side="target")
        self.graph_view.viewport().update()

    def _port_handle_at(
        self,
        position: QPoint,
        *,
        include_standard: bool,
        prefer_custom: bool = False,
    ) -> _PortOverlayHandle | None:
        matches: list[tuple[int, float, _PortOverlayHandle]] = []
        for handle in self._port_overlay_handles:
            if handle.kind == "standard" and not include_standard:
                continue
            screen = self.graph_view.mapFromScene(handle.point)
            distance = hypot(float(screen.x() - position.x()), float(screen.y() - position.y()))
            radius = 9.0 if handle.kind == "endpoint" else 7.0
            if distance > radius:
                continue
            if prefer_custom:
                rank = {"custom": 0, "endpoint": 1, "standard": 2}[handle.kind]
            else:
                rank = {"endpoint": 0, "custom": 1, "standard": 2}[handle.kind]
            matches.append((rank, distance, handle))
        return (
            min(matches, key=lambda candidate: (candidate[0], candidate[1]))[2] if matches else None
        )

    def _show_graph_context_menu(self, position: QPoint, global_position: QPoint) -> None:
        if not self._layout_preview_editable():
            return
        handle = self._port_handle_at(position, include_standard=False, prefer_custom=True)
        if handle is not None and handle.kind == "custom" and handle.key is not None:
            menu = QMenu(self.graph_view)
            action = menu.addAction(tr("Delete custom port"))
            action.setObjectName("workflowDefinitionDeleteCustomPort")
            port_uuid = handle.key.removeprefix("custom:")
            action.triggered.connect(
                lambda _checked=False: self._delete_custom_port(handle.display_id, port_uuid)
            )
            self._open_graph_context_menu(menu, global_position)
            return

        display_item = self._display_item_at(position)
        if display_item is not None:
            display_id, item = display_item
            self._select_display_item(display_id)
            menu = QMenu(self.graph_view)
            action = menu.addAction(tr("Add custom port"))
            action.setObjectName("workflowDefinitionAddCustomPort")
            scene_position = self.graph_view.mapToScene(position)
            action.triggered.connect(
                lambda _checked=False: self._add_custom_port(display_id, item, scene_position)
            )
            self._open_graph_context_menu(menu, global_position)
            return

        selection = self._edge_selection_at(position)
        if selection is None or selection.is_trunk or not self.select_edge(selection):
            return
        menu = QMenu(self.graph_view)
        actions = (
            ("Reconnect edge start automatically", "source"),
            ("Reconnect edge end automatically", "target"),
            ("Reconnect both edge ends automatically", "both"),
        )
        for label, side in actions:
            action = menu.addAction(tr(label))
            action.setObjectName(f"workflowDefinition{side.title()}AutoPort")
            action.triggered.connect(
                lambda _checked=False, value=side: self._reconnect_edge_automatically(
                    selection, value
                )
            )
        self._open_graph_context_menu(menu, global_position)

    def _open_graph_context_menu(self, menu: QMenu, global_position: QPoint) -> None:
        previous = self.graph_view._active_context_menu
        if previous is not None:
            previous.close()
        self.graph_view._active_context_menu = menu
        menu.aboutToHide.connect(
            lambda current=menu: (
                setattr(self.graph_view, "_active_context_menu", None)
                if self.graph_view._active_context_menu is current
                else None
            )
        )
        menu.popup(global_position)

    def _current_editable_layout_maps(self) -> tuple[dict[str, object], dict[str, object]]:
        if self._draft_layout_projection_active:
            return (
                self._draft_layout_custom_ports_by_scope,
                self._draft_layout_edge_endpoint_overrides_by_scope,
            )
        if self._layout_preview_custom_ports_by_scope is None:
            self._layout_preview_custom_ports_by_scope = deepcopy(
                self._saved_layout_custom_ports_by_scope
            )
        if self._layout_preview_edge_endpoint_overrides_by_scope is None:
            self._layout_preview_edge_endpoint_overrides_by_scope = deepcopy(
                self._saved_layout_edge_endpoint_overrides_by_scope
            )
        return (
            self._layout_preview_custom_ports_by_scope,
            self._layout_preview_edge_endpoint_overrides_by_scope,
        )

    def _refresh_port_edit_preview(self) -> None:
        undo_entries = list(self._layout_undo_stack)
        redo_entries = list(self._layout_redo_stack)
        self._rebuild_preserving_layout_selection()
        self._layout_undo_stack = undo_entries
        self._layout_redo_stack = redo_entries
        self._sync_layout_history_controls()
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()

    def _record_port_edit(self, before: _LayoutPreviewMetadataState) -> bool:
        if not self._record_layout_metadata_history(before):
            return False
        self._layout_preview_generation += 1
        self.status_label.setText(tr("Port changes are an unsaved layout preview."))
        self._sync_layout_history_controls()
        self._sync_layout_persistence_controls()
        self.layout_preview_state_changed.emit()
        return True

    def _add_custom_port(
        self, display_id: str, item: QGraphicsItem, scene_position: QPointF
    ) -> None:
        if not self._layout_preview_editable() or self._display_items.get(display_id) is not item:
            return
        local_position = item.mapFromScene(scene_position)
        coordinates = workflow_custom_port_coordinates(
            self._item_path(item), item.boundingRect(), local_position
        )
        if coordinates is None:
            return
        before = self._capture_layout_metadata_state()
        custom_ports, _edge_overrides = self._current_editable_layout_maps()
        used: set[str] = set()
        for scoped in custom_ports.values():
            if isinstance(scoped, Mapping):
                for owner_ports in scoped.values():
                    if isinstance(owner_ports, Mapping):
                        used.update(key for key in owner_ports if isinstance(key, str))
        port_uuid = str(uuid4())
        while port_uuid in used:
            port_uuid = str(uuid4())
        scope_ports = custom_ports.setdefault(self.current_scope_pointer, {})
        if not isinstance(scope_ports, dict):
            return
        owner_ports = scope_ports.setdefault(display_id, {})
        if not isinstance(owner_ports, dict):
            return
        owner_ports[port_uuid] = {"u": coordinates[0], "v": coordinates[1]}
        self._refresh_port_edit_preview()
        self._record_port_edit(before)

    def _put_endpoint_override(
        self,
        edge_overrides: dict[str, object],
        edge_key: str,
        side: Literal["source", "target"],
        value: str | None,
    ) -> None:
        scope_overrides = edge_overrides.setdefault(self.current_scope_pointer, {})
        if not isinstance(scope_overrides, dict):
            return
        current = scope_overrides.get(edge_key)
        edge_value = dict(current) if isinstance(current, Mapping) else {}
        if value is None:
            edge_value.pop(side, None)
        else:
            edge_value[side] = value
        if edge_value:
            scope_overrides[edge_key] = edge_value
        else:
            scope_overrides.pop(edge_key, None)
            if not scope_overrides:
                edge_overrides.pop(self.current_scope_pointer, None)

    def _reconnect_edge_automatically(
        self, selection: WorkflowEdgeSelection, side: Literal["source", "target", "both"]
    ) -> None:
        if (
            not self._layout_preview_editable()
            or selection.is_trunk
            or self._selected_edge != selection
        ):
            return
        before = self._capture_layout_metadata_state()
        _custom_ports, edge_overrides = self._current_editable_layout_maps()
        sides: tuple[Literal["source", "target"], ...] = (
            ("source", "target") if side == "both" else (side,)
        )
        for endpoint_side in sides:
            self._put_endpoint_override(
                edge_overrides, selection.canonical_key, endpoint_side, None
            )
        self._refresh_port_edit_preview()
        self._record_port_edit(before)

    def _delete_custom_port(self, display_id: str, port_uuid: str) -> None:
        if not self._layout_preview_editable():
            return
        before = self._capture_layout_metadata_state()
        custom_ports, edge_overrides = self._current_editable_layout_maps()
        scope_ports = custom_ports.get(self.current_scope_pointer)
        owner_ports = scope_ports.get(display_id) if isinstance(scope_ports, dict) else None
        if not isinstance(owner_ports, dict) or port_uuid not in owner_ports:
            return
        owner_ports.pop(port_uuid, None)
        if not owner_ports and isinstance(scope_ports, dict):
            scope_ports.pop(display_id, None)
        if not scope_ports and isinstance(custom_ports, dict):
            custom_ports.pop(self.current_scope_pointer, None)

        scope_overrides = edge_overrides.get(self.current_scope_pointer)
        if isinstance(scope_overrides, dict):
            model = self.model
            display_edges = (
                definition_layout_edge_display_endpoints_by_scope(
                    _layout_identity_graph(model)
                ).get(self.current_scope_pointer, {})
                if model is not None
                else {}
            )
            for edge_key, edge_value in tuple(scope_overrides.items()):
                if not isinstance(edge_value, dict):
                    continue
                endpoint_pairs = display_edges.get(edge_key, ())
                for index, endpoint_side in enumerate(("source", "target")):
                    if (
                        any(endpoints[index] == display_id for endpoints in endpoint_pairs)
                        and edge_value.get(endpoint_side) == f"custom:{port_uuid}"
                    ):
                        edge_value.pop(endpoint_side, None)
                if not edge_value:
                    scope_overrides.pop(edge_key, None)
            if not scope_overrides:
                edge_overrides.pop(self.current_scope_pointer, None)
        self._refresh_port_edit_preview()
        self._record_port_edit(before)

    def _begin_port_edit_gesture(
        self, handle: _PortOverlayHandle
    ) -> _LayoutPreviewMetadataState | None:
        if not self._layout_preview_editable():
            return None
        if handle.kind == "endpoint" and (
            handle.side is None or self._selected_edge is None or self._selected_edge.is_trunk
        ):
            return None
        if handle.kind == "custom":
            port_uuid = (handle.key or "").removeprefix("custom:")
            custom_ports, _edge_overrides = self._effective_layout_metadata()
            scope_ports = custom_ports.get(self.current_scope_pointer)
            owner_ports = (
                scope_ports.get(handle.display_id) if isinstance(scope_ports, Mapping) else None
            )
            if not isinstance(owner_ports, Mapping) or port_uuid not in owner_ports:
                return None
        return self._capture_layout_metadata_state()

    def _set_endpoint_candidate(
        self,
        edge_overrides: dict[str, object],
        selection: WorkflowEdgeSelection,
        side: Literal["source", "target"],
        value: str,
    ) -> None:
        self._put_endpoint_override(edge_overrides, selection.canonical_key, side, value)

    def _nearest_port_candidate(
        self, display_id: str, item: QGraphicsItem, viewport_position: QPoint
    ) -> str | None:
        candidates: list[tuple[float, int, str]] = []
        for kind, key, point in self._port_candidates_for_display(display_id, item):
            screen = self.graph_view.mapFromScene(point)
            distance = hypot(
                float(screen.x() - viewport_position.x()),
                float(screen.y() - viewport_position.y()),
            )
            if distance <= 12.0:
                candidates.append((distance, 0 if kind == "standard" else 1, key))
        return min(candidates)[2] if candidates else None

    def _update_port_edit_gesture(
        self,
        handle: _PortOverlayHandle,
        viewport_position: QPoint,
        before: _LayoutPreviewMetadataState,
    ) -> None:
        next_state = _LayoutPreviewMetadataState(
            deepcopy(before.custom_ports_by_scope),
            deepcopy(before.edge_endpoint_overrides_by_scope),
        )
        if handle.kind == "custom" and handle.key is not None:
            item = self._display_items.get(handle.display_id)
            if item is None:
                return
            local_position = item.mapFromScene(self.graph_view.mapToScene(viewport_position))
            coordinates = workflow_custom_port_coordinates(
                self._item_path(item), item.boundingRect(), local_position
            )
            if coordinates is not None:
                port_uuid = handle.key.removeprefix("custom:")
                scope_ports = next_state.custom_ports_by_scope.get(self.current_scope_pointer)
                owner_ports = (
                    scope_ports.get(handle.display_id) if isinstance(scope_ports, dict) else None
                )
                record = owner_ports.get(port_uuid) if isinstance(owner_ports, dict) else None
                if isinstance(record, dict):
                    record["u"], record["v"] = coordinates
        elif (
            handle.kind == "endpoint"
            and handle.side is not None
            and self._selected_edge is not None
        ):
            item = self._display_items.get(handle.display_id)
            if item is None:
                return
            value = self._nearest_port_candidate(handle.display_id, item, viewport_position)
            if value is not None:
                self._set_endpoint_candidate(
                    next_state.edge_endpoint_overrides_by_scope,
                    self._selected_edge,
                    handle.side,
                    value,
                )
        if self._capture_layout_metadata_state() != next_state:
            self._assign_layout_metadata_state(next_state)
            self._refresh_port_edit_preview()

    def _finish_port_edit_gesture(
        self, before: _LayoutPreviewMetadataState, *, changed: bool
    ) -> None:
        after = self._capture_layout_metadata_state()
        if not changed or before == after:
            if before != after:
                self._assign_layout_metadata_state(before)
                self._refresh_port_edit_preview()
            return
        self._record_port_edit(before)

    def _cancel_port_edit_gesture(self, before: _LayoutPreviewMetadataState) -> None:
        if self._capture_layout_metadata_state() != before:
            self._assign_layout_metadata_state(before)
            self._refresh_port_edit_preview()

    def _edge_selection_at(self, position: QPoint) -> WorkflowEdgeSelection | None:
        paths = [
            item
            for item in self.graph_scene.items()
            if isinstance(item, QGraphicsPathItem)
            and isinstance(item.data(8), WorkflowEdgeSelection)
        ]
        trunks = [item for item in paths if item.data(8).is_trunk]
        edges = [item for item in paths if not item.data(8).is_trunk]
        return workflow_edge_selection_at(self.graph_view, position, edges, trunks)

    def select_edge(self, selection: WorkflowEdgeSelection) -> bool:
        if self.has_unapplied_property_fragment:
            self.status_label.setText(tr("Apply or discard the property fragment first"))
            return False
        if self._terminal_message_dirty:
            self.status_label.setText(tr("Apply or discard the terminal message first"))
            return False
        if not any(
            item.data(8) == selection
            for item in self.graph_scene.items()
            if isinstance(item, QGraphicsPathItem)
        ):
            return False
        self._restoring_selection = True
        try:
            self.graph_scene.clearSelection()
        finally:
            self._restoring_selection = False
        self._selected_pointer = None
        self._selected_display_id = None
        self._selected_node_pointers.clear()
        self._selected_property = None
        self._property_fragment_baseline = None
        self._terminal_message_baseline = None
        self._selected_property_row = -1
        self._selected_case_index = None
        self._selected_edge = selection
        self.graph_view.refresh_selection_availability()
        self.open_child_scope_button.setEnabled(False)
        self.property_list.clear()
        self.branch_list.clear()
        self.branch_panel.setVisible(False)
        self._show_terminal_message_editor(False)
        self._render_edge_selection()
        self.graph_view.setFocus(Qt.FocusReason.MouseFocusReason)
        self._sync_layout_arrangement_controls()
        self._sync_port_handles()
        return True

    def clear_edge_selection(self) -> None:
        if self._selected_edge is None:
            return
        self._selected_edge = None
        self._apply_edge_selection()
        self._selection_changed()

    def _apply_edge_selection(self) -> None:
        endpoint_ids: set[str] = set()
        selection = self._selected_edge
        if selection is not None:
            for item in self.graph_scene.items():
                if item.data(8) != selection:
                    continue
                endpoints = item.data(9)
                if isinstance(endpoints, tuple):
                    endpoint_ids.update(value for value in endpoints if isinstance(value, str))
                if endpoint_ids:
                    break
        apply_workflow_edge_selection(self.graph_view, selection, endpoint_ids)
        self.graph_view.refresh_selection_availability()

    def _edge_endpoint_label(self, pointer: str) -> str:
        model = self.model
        if model is not None:
            try:
                node = model.node(pointer)
            except KeyError:
                pass
            else:
                name = (
                    node.display_name
                    if isinstance(node.display_name, str) and node.display_name.strip()
                    else node.name
                )
                return f"{name} ({pointer})"
        if pointer.startswith("@scope:") and pointer.endswith(":entry"):
            return f"{tr('Entry')} ({pointer})"
        if pointer.startswith("@scope:") and pointer.endswith(":exit"):
            return f"{tr('Exit')} ({pointer})"
        return pointer

    def _edge_condition(self, selection: WorkflowEdgeSelection) -> str:
        model = self.model
        if model is None or selection.kind != "branch":
            return tr("Not available")
        matching_indexes = [
            index
            for index, edge in enumerate(model.edges)
            if (edge.source, edge.target, edge.kind, edge.label or "")
            == (selection.source, selection.target, selection.kind, selection.label)
        ]
        if selection.occurrence >= len(matching_indexes):
            return tr("Not available")
        selected_index = matching_indexes[selection.occurrence]
        case_index = sum(
            1
            for edge in model.edges[:selected_index]
            if edge.source == selection.source and edge.kind == "branch"
        )
        case = next(
            (
                case
                for case in list_switch_cases(
                    model, selection.source, current_source=model.source_yaml
                )
                if case.index == case_index
            ),
            None,
        )
        if case is None:
            return tr("Not available")
        if case.is_default:
            return tr("Default")
        return case.when_expression if case.when_expression is not None else tr("Not available")

    def _render_edge_selection(self) -> None:
        selection = self._selected_edge
        if selection is None:
            return
        self._apply_edge_selection()
        if selection.is_trunk:
            source_label = self._edge_endpoint_label(selection.source)
            self.node_identity_label.setText(
                f"{tr('Edge type')}: {tr('Switch common output')}\n"
                f"{tr('Connection source')}: {source_label}"
            )
            parts = [f"{tr('Switch branches')}:"]
            model = self.model
            if model is not None:
                edge_selections = workflow_edge_selection_identities(
                    tuple(
                        (edge.source, edge.target, edge.kind, edge.label or "")
                        for edge in model.edges
                    )
                )
                for edge, edge_selection in zip(model.edges, edge_selections, strict=True):
                    if edge.source != selection.source or edge.kind not in {
                        "branch",
                        "fallthrough",
                    }:
                        continue
                    parts.append(
                        f"- {self._edge_endpoint_label(edge.target)} · "
                        f"{tr('Condition')}: {self._edge_condition(edge_selection)} · "
                        f"{tr('Raw label')}: {edge.label or tr('Not available')}"
                    )
            else:
                parts.append(tr("Not available"))
        else:
            source_label = self._edge_endpoint_label(selection.source)
            target_label = self._edge_endpoint_label(selection.target)
            self.node_identity_label.setText(
                f"{tr('Edge type')}: {tr(selection.kind.replace('_', ' '))}\n"
                f"{tr('Connection source')}: {source_label}\n"
                f"{tr('Connection target')}: {target_label}"
            )
            parts = [
                f"{tr('Condition')}: {self._edge_condition(selection)}",
                f"{tr('Raw label')}: {selection.label or tr('Not available')}",
            ]
        _set_plain_text_without_signal(self.property_editor, "\n".join(parts))
        self.property_editor.setReadOnly(True)
        self._update_property_controls()
        self.property_editor.setReadOnly(True)

    def _rebuild(
        self,
        *,
        preserve_view: bool = False,
        selected_pointer: str | None = None,
        selected_display_id: str | None = None,
        selected_display_ids: set[str] | None = None,
        selected_property_path: tuple[str | int, ...] | None = None,
    ) -> None:
        self.graph_view.cancel_node_move_gesture()
        self.graph_view._cancel_pending_layout_view_restore()
        self._invalidate_layout_history()
        selected_edge = self._selected_edge
        transform = self.graph_view.transform()
        view_center = self.graph_view.mapToScene(self.graph_view.viewport().rect().center())
        user_adjusted_view = self.graph_view._user_adjusted_view
        prior_scene_rect = self.graph_scene.sceneRect()
        if preserve_view and not prior_scene_rect.isNull():
            self.graph_view.preserve_view_until_layout_settles(
                reset_state=True,
                center_on_restore=True,
            )
        self._port_overlay_handles.clear()
        self._restoring_selection = True
        try:
            self.graph_scene.clear()
        finally:
            self._restoring_selection = False
        self._selected_edge = selected_edge
        self._scene_text_items.clear()
        self._edge_items.clear()
        self._edge_arrow_items.clear()
        self._edge_label_items.clear()
        self._switch_trunk_items.clear()
        self._switch_split_items.clear()
        self._visible_items.clear()
        self._node_items.clear()
        self._display_items.clear()
        self.property_list.clear()
        self.branch_list.clear()
        _set_plain_text_without_signal(self.property_editor, "")
        self._selected_pointer = None
        self._selected_display_id = None
        self._selected_node_pointers.clear()
        self._selected_property = None
        self._terminal_message_baseline = None
        self._terminal_message_configured = False
        self.node_identity_label.setText(tr("Select a node"))
        self.open_child_scope_button.setEnabled(False)
        self._show_terminal_message_editor(False)
        self._selected_case_index = None
        self.graph_view.refresh_selection_availability()
        model = self.model
        if model is None or model.error is not None:
            self._selected_edge = None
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
            self._selected_edge = None
            self.status_label.setText(tr("No graph structure to display"))
            self.branch_panel.setVisible(False)
            self._update_property_controls()
            return

        self.scope_label.setText(tr("Scope · {p0}", p0=scope.pointer))
        self.scope_up_button.setEnabled(scope.parent_pointer is not None)
        self.open_child_scope_button.setEnabled(False)
        node_map = {node.pointer: node for node in model.nodes}
        custom_ports_by_scope, edge_endpoint_overrides_by_scope = self._effective_layout_metadata()
        edge_identities = workflow_edge_selection_identities(
            tuple((edge.source, edge.target, edge.kind, edge.label or "") for edge in model.edges)
        )
        scope_map = {item.pointer: item for item in model.scopes}
        visible: dict[str, QGraphicsItem] = {}
        loop_scopes: dict[str, str] = {}
        loop_starts: dict[str, _DefinitionGraphNodeItem] = {}
        loop_ends: dict[str, _DefinitionGraphNodeItem] = {}
        hidden_scopes: set[str] = set()
        loop_modes = {"for", "while", "repeat-until"}

        def mode_for(node: WorkflowGraphNode) -> str | None:
            if node.loop_mode in loop_modes:
                return node.loop_mode
            return node.operation if node.operation in loop_modes else None

        switch_edge_counts: dict[str, int] = {}
        for edge in model.edges:
            source_node = node_map.get(edge.source)
            if (
                edge.kind in {"branch", "fallthrough"}
                and source_node is not None
                and source_node.operation == "switch"
            ):
                switch_edge_counts[edge.source] = switch_edge_counts.get(edge.source, 0) + 1

        def size_for(shape: str) -> tuple[float, float]:
            return {
                "diamond": (276.0, 104.0),
                "ellipse": (240.0, 86.0),
                "loop_start": (250.0, 88.0),
                "loop_end": (250.0, 88.0),
                "hexagon": (260.0, 88.0),
            }.get(shape, (218.0, 76.0))

        def create_item(
            node: WorkflowGraphNode,
            display_id: str,
            label: str,
            center_x: float,
            y: float,
            shape: str,
            *,
            main: bool,
            expanded: bool | None = None,
        ) -> _DefinitionGraphNodeItem:
            identity = (scope.pointer, display_id)
            saved_layout = self._layout_entry_for_display_id(scope.pointer, display_id, node)
            automatic_shape = shape
            saved_shape = saved_layout.get("shape") if saved_layout is not None else None
            shape = saved_shape if isinstance(saved_shape, str) else automatic_shape
            if identity in self._shape_overrides:
                preview_shape = self._shape_overrides[identity]
                shape = preview_shape if preview_shape is not None else automatic_shape
            width, height = workflow_graph_layout_node_size(*size_for(shape))
            mode = mode_for(node)
            child = scope_map.get(node.child_scope or "")
            tooltip = f"{node.operation} · {node.pointer}\n{tr('Internal task name')}: {node.name}"
            if node.display_name is not None and node.display_name.strip():
                tooltip += f"\n{tr('Display name')}: {node.display_name}"
            if mode is not None:
                child_count = len(child.node_pointers) if child is not None else 0
                tooltip += f" · {tr('{p0} child tasks', p0=child_count)}"
                semantic = (
                    tr("Loop end")
                    if display_id.endswith(":end")
                    else tr(
                        {
                            "for": "For iteration loop",
                            "while": "While condition checked before body",
                            "repeat-until": "Until condition checked after body; true exits",
                        }[mode]
                    )
                )
                tooltip += f" · {semantic}"
            item = _DefinitionGraphNodeItem(
                node.pointer,
                display_id,
                label,
                tooltip,
                shape,
                width,
                height,
                flow_direction=self._flow_direction,
                expanded=expanded,
                toggle=self._toggle_loop if expanded is not None else None,
            )
            item.setPos(
                self._layout_item_position(
                    scope.pointer,
                    display_id,
                    workflow_graph_layout_node_position(center_x, y, width),
                    node,
                    width=width,
                    height=height,
                )
            )
            self.graph_scene.addItem(item)
            self._display_items[display_id] = item
            visible[display_id] = item
            if main:
                self._node_items[node.pointer] = item
                visible[node.pointer] = item
            return item

        def display_endpoint_id(endpoint_id: str) -> str:
            item = visible.get(endpoint_id)
            display_id = item.data(0) if item is not None else None
            return display_id if isinstance(display_id, str) else endpoint_id

        def edge_port_anchors(
            edge_index: int,
            edge: WorkflowGraphEdge,
            source_id: str,
            target_id: str,
        ) -> tuple[WorkflowPortAnchor | None, WorkflowPortAnchor | None]:
            source_item = visible.get(source_id)
            target_item = visible.get(target_id)
            if source_item is None or target_item is None:
                return None, None
            display_endpoints = (
                display_endpoint_id(source_id),
                display_endpoint_id(target_id),
            )
            return workflow_layout_edge_port_anchors(
                scope_pointer=scope.pointer,
                edge_key=edge_identities[edge_index].canonical_key,
                display_endpoints=display_endpoints,
                custom_ports_by_scope=custom_ports_by_scope,
                edge_endpoint_overrides_by_scope=edge_endpoint_overrides_by_scope,
                source_path=self._item_path(source_item),
                source_bounds=source_item.sceneBoundingRect(),
                source_shape=self._item_shape(source_item),
                target_path=self._item_path(target_item),
                target_bounds=target_item.sceneBoundingRect(),
                target_shape=self._item_shape(target_item),
            )

        def label_for(node: WorkflowGraphNode, *, ending: bool = False) -> str:
            mode = mode_for(node)
            child = scope_map.get(node.child_scope or "")
            count = len(child.node_pointers) if child is not None else 0
            display_name = workflow_node_display_label(node.display_name, node.name)
            if mode is None:
                label = display_name
                if child is not None:
                    label += tr("\n{p0} child tasks", p0=count)
                if node.call_target is not None:
                    label += f"\n{node.call_target}"
                return label
            if ending:
                label = f"{display_name}\n{tr('{p0} loop end', p0=mode)}"
                if mode == "repeat-until":
                    label += f"\n{tr('Until condition checked after body; true exits')}"
                return label
            label = (
                f"{display_name}\n{tr('Loop · {p0}', p0=mode)} · {tr('{p0} child tasks', p0=count)}"
            )
            if mode == "while":
                label += f"\n{tr('While condition checked before body')}"
            return label

        def add_scope(
            scope_pointer: str, center_x: float, row: int
        ) -> tuple[int, QGraphicsItem | None]:
            nested = scope_map.get(scope_pointer)
            if nested is None:
                return row, None
            last: QGraphicsItem | None = None
            scope_switches = [
                pointer
                for pointer in nested.node_pointers
                if pointer in node_map and node_map[pointer].operation == "switch"
            ]
            parallelizable = frozenset(
                pointer
                for pointer in nested.node_pointers
                if pointer in node_map
                and node_map[pointer].operation != "switch"
                and not (
                    mode_for(node_map[pointer]) is not None
                    and scope_map.get(node_map[pointer].child_scope or "") is not None
                )
            )
            node_centers, parallel_groups = switch_parallel_branch_layout(
                nested.node_pointers,
                [(edge.source, edge.target, edge.kind) for edge in model.edges],
                scope_switches,
                center_x=center_x,
                parallelizable_node_ids=parallelizable,
            )
            group_by_start = {group[0]: group for group in parallel_groups}
            active_group: tuple[str, ...] | None = None
            active_group_row = row
            for pointer in nested.node_pointers:
                node = node_map.get(pointer)
                if node is None:
                    continue
                if pointer in group_by_start:
                    active_group = group_by_start[pointer]
                    active_group_row = row
                grouped = active_group is not None and pointer in active_group
                placement_row = active_group_row if grouped else row
                node_center_x = node_centers.get(pointer, center_x)
                mode = mode_for(node)
                child = scope_map.get(node.child_scope or "")
                if mode is not None and child is not None:
                    loop_scopes[node.pointer] = child.pointer
                    expanded = node.pointer in self._expanded_loop_pointers
                    if not expanded:
                        hidden_scopes.add(child.pointer)
                    start_id = f"@loop:{node.pointer}:start"
                    start = create_item(
                        node,
                        start_id,
                        label_for(node),
                        node_center_x,
                        workflow_graph_layout_row_position(placement_row),
                        default_node_shape(node.operation, loop_mode=mode),
                        main=True,
                        expanded=expanded,
                    )
                    loop_starts[node.pointer] = start
                    row += 1
                    if expanded:
                        row, _ = add_scope(child.pointer, node_center_x, row)
                    end_id = f"@loop:{node.pointer}:end"
                    end_item = create_item(
                        node,
                        end_id,
                        label_for(node, ending=True),
                        node_center_x,
                        workflow_graph_layout_row_position(row),
                        default_node_shape(node.operation, loop_mode=mode, loop_end=True),
                        main=False,
                    )
                    loop_ends[node.pointer] = end_item
                    last = end_item
                    row += 1
                    continue
                else:
                    last = create_item(
                        node,
                        node.pointer,
                        label_for(node),
                        node_center_x,
                        workflow_graph_layout_row_position(placement_row),
                        default_node_shape(node.operation, loop_mode=node.loop_mode),
                        main=True,
                    )
                    row += 1
                branch_count = switch_edge_counts.get(node.pointer, 0)
                if branch_count:
                    required_gap = 64.0 + 14.0 * max(0, branch_count - 1)
                    node_height = last.boundingRect().height() if last is not None else 76.0
                    row_steps = workflow_graph_layout_row_steps(node_height, required_gap)
                    row = row - 1 + row_steps
                if active_group is not None and pointer == active_group[-1]:
                    row -= len(active_group) - 1
                    active_group = None
            return row, last

        _row, last_outer = add_scope(scope.pointer, 0.0, 0)
        first_outer = next(
            (self._node_items[p] for p in scope.node_pointers if p in self._node_items), None
        )

        entry_id = f"@scope:{scope.pointer}:entry"
        exit_id = f"@scope:{scope.pointer}:exit"
        if first_outer is not None and last_outer is not None:
            pen = QPen(QColor("#476c52"))
            brush = QBrush(QColor("#e5f3e9"))
            entry = QGraphicsEllipseItem(0.0, 0.0, 16.0, 16.0)
            entry.setPen(pen)
            entry.setBrush(brush)
            entry.setData(0, entry_id)
            entry.setData(1, entry_id)
            entry.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
            first_bounds = first_outer.sceneBoundingRect()
            entry.setPos(
                self._layout_item_position(
                    scope.pointer,
                    entry_id,
                    workflow_graph_scope_endpoint_position(
                        first_bounds,
                        self._flow_direction,
                        is_entry=True,
                        marker_bounds=entry.boundingRect(),
                    ),
                    auto_position_is_display_space=True,
                )
            )
            self.graph_scene.addItem(entry)
            self._display_items[entry_id] = entry
            visible[entry_id] = entry
            exit_item = QGraphicsEllipseItem(0.0, 0.0, 16.0, 16.0)
            exit_item.setPen(pen)
            exit_item.setBrush(brush)
            exit_item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
            exit_item.setData(0, exit_id)
            exit_item.setData(1, exit_id)
            if scope.pointer == "/do":
                self._node_items[exit_id] = exit_item
            last_bounds = last_outer.sceneBoundingRect()
            exit_item.setPos(
                self._layout_item_position(
                    scope.pointer,
                    exit_id,
                    workflow_graph_scope_endpoint_position(
                        last_bounds,
                        self._flow_direction,
                        is_entry=False,
                        marker_bounds=exit_item.boundingRect(),
                    ),
                    auto_position_is_display_space=True,
                )
            )
            self.graph_scene.addItem(exit_item)
            self._display_items[exit_id] = exit_item
            visible[exit_id] = exit_item
            for marker_id, title, marker in (
                (entry_id, tr("Entry"), entry),
                (exit_id, tr("Exit"), exit_item),
            ):
                label = self.graph_scene.addText(title)
                self._scene_text_items.append(label)
                label.setData(0, f"{marker_id}:label")
                label.setPos(
                    workflow_graph_scope_label_position(
                        marker.pos(),
                        (label.boundingRect().width(), label.boundingRect().height()),
                        self._flow_direction,
                        is_entry=marker_id == entry_id,
                    )
                )
                label.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

        def hidden(endpoint: str) -> bool:
            for hidden_scope in hidden_scopes:
                if endpoint.startswith(f"@scope:{hidden_scope}:"):
                    return True
                node = node_map.get(endpoint)
                if node is not None and (
                    node.scope_pointer == hidden_scope
                    or node.scope_pointer.startswith(hidden_scope + "/")
                ):
                    return True
            return False

        expanded_scopes = {
            loop_scopes[pointer]
            for pointer in loop_starts
            if pointer in self._expanded_loop_pointers and pointer in loop_scopes
        }
        switch_edges: dict[str, list[tuple[int, WorkflowGraphEdge]]] = {}
        for edge_index, edge in enumerate(model.edges):
            source_node = node_map.get(edge.source)
            if (
                edge.kind in {"branch", "fallthrough"}
                and source_node is not None
                and source_node.operation == "switch"
            ):
                switch_edges.setdefault(edge.source, []).append((edge_index, edge))
        branch_routes: dict[int, WorkflowEdgeGeometry] = {}
        label_rects: list[QRectF] = []
        obstacles = [item.sceneBoundingRect() for item in dict.fromkeys(visible.values())]
        for switch_id, outgoing in switch_edges.items():
            source_item = visible.get(switch_id)
            if source_item is None or node_map[switch_id].operation != "switch":
                continue
            source_bounds = source_item.sceneBoundingRect()
            source_path = self._item_path(source_item)
            trunk_start = shape_port_point(source_path, source_bounds, "bottom")
            split_point = QPointF(trunk_start.x(), trunk_start.y() + 22.0)
            target_counts: dict[str, int] = {}
            prepared: list[tuple[int, WorkflowGraphEdge, QGraphicsItem, int]] = []
            for edge_index, edge_obj in outgoing:
                if edge_obj.target not in visible or hidden(edge_obj.target):
                    continue
                target_item = visible[edge_obj.target]
                target_rank = target_counts.get(edge_obj.target, 0)
                target_counts[edge_obj.target] = target_rank + 1
                prepared.append((edge_index, edge_obj, target_item, target_rank))

            edge_obstacles_by_target = [
                [
                    item.sceneBoundingRect()
                    for identity, item in visible.items()
                    if identity not in {switch_id, edge_obj.target}
                ]
                for _edge_index, edge_obj, _target_item, _target_rank in prepared
            ]
            if self._flow_direction != "top_to_bottom":
                trunk_start, split_point, geometries = workflow_flow_switch_branch_geometries(
                    source_path,
                    source_bounds,
                    [
                        (self._item_path(target_item), target_item.sceneBoundingRect())
                        for _edge_index, _edge_obj, target_item, _target_rank in prepared
                    ],
                    self._flow_direction,
                    shared_trunk=len(prepared) >= 3,
                )
                prepared_routes = [
                    (entry[0], entry[1], geometry)
                    for entry, geometry in zip(prepared, geometries, strict=True)
                ]
            elif len(prepared) == 1:
                edge_index, edge_obj, target_item, _target_rank = prepared[0]
                geometry = switch_vertex_branch_geometry(
                    source_path,
                    source_bounds,
                    self._item_path(target_item),
                    target_item.sceneBoundingRect(),
                    edge_obstacles_by_target[0],
                    source_port="bottom",
                )
                prepared_routes = [(edge_index, edge_obj, geometry)]
            elif len(prepared) == 2:
                primary_index = switch_primary_edge_index(
                    [
                        edge_obj.kind
                        for _edge_index, edge_obj, _target_item, _target_rank in prepared
                    ]
                )
                if primary_index is None:
                    prepared_routes = []
                else:
                    geometries = switch_two_branch_geometries(
                        source_path,
                        source_bounds,
                        [
                            (self._item_path(target_item), target_item.sceneBoundingRect())
                            for _edge_index, _edge_obj, target_item, _target_rank in prepared
                        ],
                        edge_obstacles_by_target,
                        primary_index=primary_index,
                    )
                    prepared_routes = [
                        (edge_index, edge_obj, geometry)
                        for (edge_index, edge_obj, _target_item, _target_rank), geometry in zip(
                            prepared, geometries, strict=True
                        )
                    ]
            else:
                prepared_routes = []
                for branch_order, (edge_index, edge_obj, target_item, target_rank) in enumerate(
                    prepared
                ):
                    geometry = switch_branch_geometry(
                        split_point,
                        source_bounds,
                        self._item_path(target_item),
                        target_item.sceneBoundingRect(),
                        edge_obstacles_by_target[branch_order],
                        target_rank=target_rank,
                        target_count=target_counts[edge_obj.target],
                        branch_order=branch_order,
                    )
                    prepared_routes.append((edge_index, edge_obj, geometry))

            independent_source_edges: set[int] = set()
            for edge_index, edge_obj, base_geometry in prepared_routes:
                source_id = display_endpoint_id(edge_obj.source)
                target_id = display_endpoint_id(edge_obj.target)
                branch_source_item = visible.get(source_id)
                branch_target_item = visible.get(target_id)
                if branch_source_item is None or branch_target_item is None:
                    branch_routes[edge_index] = base_geometry
                    continue
                source_anchor, target_anchor = edge_port_anchors(
                    edge_index, edge_obj, source_id, target_id
                )
                if source_anchor is not None:
                    independent_source_edges.add(edge_index)
                branch_routes[edge_index] = workflow_edge_geometry_with_port_anchors(
                    base_geometry,
                    source_anchor,
                    target_anchor,
                    branch_source_item.sceneBoundingRect(),
                    branch_target_item.sceneBoundingRect(),
                    obstacles,
                )

            shared_branch_count = sum(
                edge_index not in independent_source_edges
                for edge_index, _edge, _geometry in prepared_routes
            )
            if len(prepared_routes) >= 3 and shared_branch_count:
                stem = QPainterPath(trunk_start)
                stem.lineTo(split_point)
                stem_item = QGraphicsPathItem(stem)
                stem_color = QColor("#996c20")
                stem_pen = QPen(stem_color, 1.8)
                stem_brush = QBrush(Qt.BrushStyle.NoBrush)
                stem_item.setPen(stem_pen)
                stem_item.setBrush(stem_brush)
                stem_item.setData(0, "switch_trunk")
                stem_item.setData(1, switch_id)
                trunk_selection = WorkflowEdgeSelection(switch_id, "", "switch_trunk", "", 0)
                stem_item.setData(
                    6,
                    (
                        (trunk_start.x(), trunk_start.y()),
                        (split_point.x(), split_point.y()),
                    ),
                )
                stem_item.setData(8, trunk_selection)
                stem_item.setData(
                    9,
                    tuple(
                        display_endpoint_id(endpoint)
                        for endpoint in (
                            switch_id,
                            *(
                                edge.target
                                for edge_index, edge, _geometry in prepared_routes
                                if edge_index not in independent_source_edges
                            ),
                        )
                    ),
                )
                stem_item.setData(10, stem_pen)
                stem_item.setData(11, stem_brush)
                stem_item.setToolTip(tr("Switch common output"))
                stem_item.setZValue(-1.1)
                self.graph_scene.addItem(stem_item)
                self._edge_items.append(stem_item)
                self._switch_trunk_items[switch_id] = stem_item
                split_item = QGraphicsEllipseItem(
                    QRectF(split_point.x() - 4.0, split_point.y() - 4.0, 8.0, 8.0)
                )
                split_item.setBrush(QBrush(QColor("#996c20")))
                split_item.setPen(QPen(QColor("#ffffff"), 1.0))
                split_item.setData(0, "switch_split")
                split_item.setData(1, switch_id)
                split_item.setData(8, trunk_selection)
                split_item.setData(10, split_item.pen())
                split_item.setData(11, split_item.brush())
                split_item.setToolTip(tr("Switch branch point"))
                self.graph_scene.addItem(split_item)
                self._switch_split_items[switch_id] = split_item

        loop_displays = tuple(
            WorkflowLoopDisplay(
                pointer,
                child_scope,
                mode_for(node_map[pointer]) or "for",
                pointer in self._expanded_loop_pointers,
                scope_map[child_scope].node_pointers,
            )
            for pointer, child_scope in loop_scopes.items()
            if pointer in loop_ends and pointer in node_map and child_scope in scope_map
        )
        for edge_index, edge in enumerate(model.edges):
            edge_selection = edge_identities[edge_index]
            source_id, target_id = loop_edge_display_endpoints(
                edge.source, edge.target, edge.kind, loop_displays
            )
            if hidden(source_id) or hidden(target_id):
                continue
            if edge_index in branch_routes:
                geometry = branch_routes[edge_index]
            else:
                if edge.kind in {"branch", "fallthrough"} and edge.source in switch_edges:
                    continue
                if edge.kind == "scope_entry" and any(
                    source_id == f"@scope:{child}:entry" for child in expanded_scopes
                ):
                    continue
                if source_id not in visible or target_id not in visible:
                    continue
                source_item, target_item = visible[source_id], visible[target_id]
                base_geometry = self._edge_geometry(source_id, target_id, visible, edge.kind)
                source_anchor, target_anchor = edge_port_anchors(
                    edge_index, edge, source_id, target_id
                )
                geometry = workflow_edge_geometry_with_port_anchors(
                    base_geometry,
                    source_anchor,
                    target_anchor,
                    source_item.sceneBoundingRect(),
                    target_item.sceneBoundingRect(),
                    obstacles,
                )
            edge_color = (
                QColor("#7b8994")
                if edge.kind not in {"branch", "fallthrough"}
                else QColor("#996c20")
            )
            edge_style = Qt.PenStyle.DashLine if "loop" in edge.kind else Qt.PenStyle.SolidLine
            edge_item = QGraphicsPathItem(geometry.path)
            edge_pen = QPen(edge_color, 1.4, edge_style)
            edge_brush = QBrush(Qt.BrushStyle.NoBrush)
            edge_item.setPen(edge_pen)
            edge_item.setBrush(edge_brush)
            edge_item.setZValue(-1.0)
            edge_item.setData(0, edge.kind)
            edge_item.setData(1, edge.source)
            edge_item.setData(2, edge.target)
            edge_item.setData(3, edge.label or "")
            edge_item.setData(4, geometry.start)
            edge_item.setData(5, geometry.end)
            edge_item.setData(6, tuple((point.x(), point.y()) for point in geometry.points))
            edge_item.setData(7, edge_index)
            edge_item.setData(8, edge_selection)
            edge_item.setData(
                9,
                (display_endpoint_id(source_id), display_endpoint_id(target_id)),
            )
            edge_item.setData(10, edge_pen)
            edge_item.setData(11, edge_brush)
            tooltip = f"{tr('Edge type')}: {tr(edge.kind.replace('_', ' '))}"
            if edge.label:
                tooltip += f" · {tr(edge.label)}"
            edge_item.setToolTip(tooltip)
            self.graph_scene.addItem(edge_item)
            self._edge_items.append(edge_item)
            arrow_item = QGraphicsPathItem(geometry.arrowhead)
            arrow_pen = QPen(edge_color, 1.4)
            arrow_brush = QBrush(edge_color)
            arrow_item.setPen(arrow_pen)
            arrow_item.setBrush(arrow_brush)
            arrow_item.setData(0, "edge_arrowhead")
            arrow_item.setData(1, edge.kind)
            arrow_item.setData(2, edge.source)
            arrow_item.setData(3, edge.target)
            arrow_item.setData(8, edge_selection)
            arrow_item.setData(10, arrow_pen)
            arrow_item.setData(11, arrow_brush)
            arrow_item.setZValue(-1.0)
            self.graph_scene.addItem(arrow_item)
            self._edge_arrow_items[edge_index] = arrow_item
            label_text = self._display_edge_label(edge.kind, edge.label or "")
            if label_text:
                label = self.graph_scene.addText(label_text)
                self._scene_text_items.append(label)
                label.setDefaultTextColor(edge_color)
                label.setData(8, edge_selection)
                label.setData(10, edge_color)
                label_position = edge_label_position(
                    geometry.points,
                    (label.boundingRect().width(), label.boundingRect().height()),
                    obstacles,
                    label_rects,
                )
                label.setPos(label_position)
                label_rects.append(
                    QRectF(
                        label_position.x(),
                        label_position.y(),
                        label.boundingRect().width(),
                        label.boundingRect().height(),
                    )
                )
                self._edge_label_items[edge_index] = label

        if not visible:
            label = self.graph_scene.addText(tr("This scope has no recognized tasks"))
            self._scene_text_items.append(label)
        scene_rect = self.graph_scene.itemsBoundingRect().adjusted(-40.0, -40.0, 40.0, 40.0)
        if preserve_view and not prior_scene_rect.isNull():
            scene_rect = prior_scene_rect.united(scene_rect)
            viewport_rect = self.graph_view.viewport().rect()
            scale_x = max(abs(transform.m11()), 1e-9)
            scale_y = max(abs(transform.m22()), 1e-9)
            visible_scene_width = viewport_rect.width() / scale_x
            visible_scene_height = viewport_rect.height() / scale_y
            scene_rect = scene_rect.united(
                QRectF(
                    view_center.x() - visible_scene_width / 2.0,
                    view_center.y() - visible_scene_height / 2.0,
                    visible_scene_width,
                    visible_scene_height,
                ).adjusted(-40.0, -40.0, 40.0, 40.0)
            )
        self.graph_scene.setSceneRect(scene_rect)
        self._visible_items = visible
        if preserve_view:
            self.graph_view.setTransform(transform)
            self.graph_view._user_adjusted_view = user_adjusted_view
            self.graph_view.centerOn(view_center)
            self.graph_view.sync_zoom_state()
        else:
            self.graph_view.fit_graph()
        self.branch_panel.setVisible(False)
        self._sync_shape_controls()
        self._sync_layout_arrangement_controls()
        self._update_property_controls()
        if selected_display_ids is not None:
            visible_selection = selected_display_ids.intersection(self._display_items)
            if len(visible_selection) == 1:
                self._select_display_item(next(iter(visible_selection)))
                self._restore_property_path(selected_property_path)
            elif len(visible_selection) > 1:
                self._replace_node_selection(visible_selection)
            else:
                self._selection_changed()
        elif selected_display_id is not None and selected_display_id in self._display_items:
            self._select_display_item(selected_display_id)
            self._restore_property_path(selected_property_path)
        elif selected_pointer is not None:
            self.select_node(selected_pointer)
        elif selected_edge is not None:
            if not self.select_edge(selected_edge):
                self._selected_edge = None
                self._selection_changed()
        else:
            self._selection_changed()
        self.graph_view.refresh_selection_availability()
        self._sync_port_handles()

    @staticmethod
    def _item_path(item: QGraphicsItem) -> QPainterPath:
        bounds = item.sceneBoundingRect()
        if isinstance(item, _DefinitionGraphNodeItem):
            return item.shape()
        path = QPainterPath()
        path.addEllipse(QRectF(0.0, 0.0, bounds.width(), bounds.height()))
        return path

    @staticmethod
    def _item_shape(item: QGraphicsItem) -> str:
        return item._shape if isinstance(item, _DefinitionGraphNodeItem) else "ellipse"

    @staticmethod
    def _display_edge_label(kind: str, label: str) -> str:
        if kind == "loop_repeat" and label in {"repeat", "next iteration"}:
            return ""
        return tr(label) if label else ""

    def _edge_geometry(
        self,
        source: str,
        target: str,
        items: dict[str, QGraphicsItem],
        kind: str,
    ) -> WorkflowEdgeGeometry:
        source_item, target_item = items[source], items[target]
        source_bounds = source_item.sceneBoundingRect()
        target_bounds = target_item.sceneBoundingRect()
        source_path = self._item_path(source_item)
        target_path = self._item_path(target_item)
        if self._flow_direction != "top_to_bottom":
            return workflow_flow_edge_geometry(
                source_path,
                source_bounds,
                target_path,
                target_bounds,
                self._flow_direction,
                kind=kind,
            )
        if kind == "loop_repeat":
            start = shape_port_point(source_path, source_bounds, "left")
            end = shape_port_point(target_path, target_bounds, "left")
            lane_x = min(source_bounds.left(), target_bounds.left()) - 30.0
            return orthogonal_edge_geometry(
                (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
            )
        if (
            kind == "loop_exit"
            and isinstance(source_item, _DefinitionGraphNodeItem)
            and source_item.display_id.endswith(":start")
            and target_bounds.top() > source_bounds.bottom() + 20.0
        ):
            start = shape_port_point(source_path, source_bounds, "right")
            end = shape_port_point(target_path, target_bounds, "top")
            lane_x = max(item.sceneBoundingRect().right() for item in items.values()) + 30.0
            approach_y = max(start.y() + 18.0, end.y() - 16.0)
            return orthogonal_edge_geometry(
                (
                    start,
                    QPointF(lane_x, start.y()),
                    QPointF(lane_x, approach_y),
                    QPointF(end.x(), approach_y),
                    end,
                )
            )

        delta_y = target_bounds.center().y() - source_bounds.center().y()
        delta_x = target_bounds.center().x() - source_bounds.center().x()
        points: tuple[QPointF, ...]
        if delta_y > 2.0:
            start = shape_port_point(source_path, source_bounds, "bottom")
            end = shape_port_point(target_path, target_bounds, "top")
            if abs(start.x() - end.x()) < 1.0:
                points = (start, end)
            else:
                middle_y = (start.y() + end.y()) / 2.0
                points = (start, QPointF(start.x(), middle_y), QPointF(end.x(), middle_y), end)
            return orthogonal_edge_geometry(points)
        if delta_y < -2.0:
            start = shape_port_point(source_path, source_bounds, "top")
            end = shape_port_point(target_path, target_bounds, "bottom")
            lane_x = min(source_bounds.left(), target_bounds.left()) - 30.0
            return orthogonal_edge_geometry(
                (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
            )
        if delta_x >= 0.0:
            start = shape_port_point(source_path, source_bounds, "right")
            end = shape_port_point(target_path, target_bounds, "left")
            lane_x = (start.x() + end.x()) / 2.0
        else:
            start = shape_port_point(source_path, source_bounds, "left")
            end = shape_port_point(target_path, target_bounds, "right")
            lane_x = (start.x() + end.x()) / 2.0
        return orthogonal_edge_geometry(
            (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
        )

    def _refresh_layout_preview_geometry(self) -> None:
        model = self.model
        if model is None:
            return
        visible = self._visible_items
        edge_items = {
            index: item for item in self._edge_items if isinstance((index := item.data(7)), int)
        }
        node_map = {node.pointer: node for node in model.nodes}
        scope = next(
            (item for item in model.scopes if item.pointer == self.current_scope_pointer), None
        )
        if scope is not None:
            first_outer = next(
                (
                    self._node_items[pointer]
                    for pointer in scope.node_pointers
                    if pointer in self._node_items
                ),
                None,
            )
            last_outer = next(
                (
                    self._node_items[pointer]
                    for pointer in reversed(scope.node_pointers)
                    if pointer in self._node_items
                ),
                None,
            )
            for suffix, node_item in (
                ("entry", first_outer),
                ("exit", last_outer),
            ):
                marker_id = f"@scope:{scope.pointer}:{suffix}"
                marker = visible.get(marker_id)
                if marker is None or node_item is None:
                    continue
                identity = (scope.pointer, marker_id)
                if self._layout_reset_coordinates_preview or (
                    identity not in self._layout_preview_positions
                    and self._saved_layout_entry_for_display_id(scope.pointer, marker_id) is None
                ):
                    node_bounds = node_item.sceneBoundingRect()
                    marker.setPos(
                        workflow_graph_scope_endpoint_position(
                            node_bounds,
                            self._flow_direction,
                            is_entry=suffix == "entry",
                            marker_bounds=marker.boundingRect(),
                        )
                    )
                label = next(
                    (
                        item
                        for item in self._scene_text_items
                        if item.data(0) == f"{marker_id}:label"
                    ),
                    None,
                )
                if label is not None:
                    label.setPos(
                        workflow_graph_scope_label_position(
                            marker.pos(),
                            (label.boundingRect().width(), label.boundingRect().height()),
                            self._flow_direction,
                            is_entry=suffix == "entry",
                        )
                    )
        switch_edges: dict[str, list[tuple[int, WorkflowGraphEdge]]] = {}
        for edge_index, edge in enumerate(model.edges):
            source_node = node_map.get(edge.source)
            if (
                edge_index in edge_items
                and edge.kind in {"branch", "fallthrough"}
                and source_node is not None
                and source_node.operation == "switch"
            ):
                switch_edges.setdefault(edge.source, []).append((edge_index, edge))

        branch_routes: dict[int, WorkflowEdgeGeometry] = {}
        for switch_id, outgoing in switch_edges.items():
            source_item = visible.get(switch_id)
            if source_item is None:
                continue
            source_bounds = source_item.sceneBoundingRect()
            source_path = self._item_path(source_item)
            trunk_start = shape_port_point(source_path, source_bounds, "bottom")
            split_point = QPointF(trunk_start.x(), trunk_start.y() + 22.0)
            target_counts: dict[str, int] = {}
            prepared: list[tuple[int, WorkflowGraphEdge, QGraphicsItem, int]] = []
            for edge_index, edge in outgoing:
                target_item = visible.get(edge.target)
                if target_item is None:
                    continue
                target_rank = target_counts.get(edge.target, 0)
                target_counts[edge.target] = target_rank + 1
                prepared.append((edge_index, edge, target_item, target_rank))

            obstacles_by_target = [
                [
                    item.sceneBoundingRect()
                    for identity, item in visible.items()
                    if identity not in {switch_id, edge.target}
                ]
                for _edge_index, edge, _target_item, _target_rank in prepared
            ]
            if self._flow_direction != "top_to_bottom":
                trunk_start, split_point, geometries = workflow_flow_switch_branch_geometries(
                    source_path,
                    source_bounds,
                    [
                        (self._item_path(target_item), target_item.sceneBoundingRect())
                        for _edge_index, _edge, target_item, _target_rank in prepared
                    ],
                    self._flow_direction,
                    shared_trunk=len(prepared) >= 3,
                )
                branch_routes.update(
                    (entry[0], geometry)
                    for entry, geometry in zip(prepared, geometries, strict=True)
                )
                if len(prepared) >= 3:
                    trunk = self._switch_trunk_items.get(switch_id)
                    if trunk is not None:
                        path = QPainterPath(trunk_start)
                        path.lineTo(split_point)
                        trunk.setPath(path)
                        trunk.setData(
                            6,
                            (
                                (trunk_start.x(), trunk_start.y()),
                                (split_point.x(), split_point.y()),
                            ),
                        )
                    split_item = self._switch_split_items.get(switch_id)
                    if split_item is not None:
                        split_item.setRect(
                            QRectF(split_point.x() - 4.0, split_point.y() - 4.0, 8.0, 8.0)
                        )
            elif len(prepared) == 1:
                edge_index, edge, target_item, _target_rank = prepared[0]
                geometry = switch_vertex_branch_geometry(
                    source_path,
                    source_bounds,
                    self._item_path(target_item),
                    target_item.sceneBoundingRect(),
                    obstacles_by_target[0],
                    source_port="bottom",
                )
                branch_routes[edge_index] = geometry
            elif len(prepared) == 2:
                primary_index = switch_primary_edge_index([edge.kind for _, edge, _, _ in prepared])
                if primary_index is not None:
                    geometries = switch_two_branch_geometries(
                        source_path,
                        source_bounds,
                        [
                            (self._item_path(target_item), target_item.sceneBoundingRect())
                            for _edge_index, _edge, target_item, _target_rank in prepared
                        ],
                        obstacles_by_target,
                        primary_index=primary_index,
                    )
                    branch_routes.update(
                        (edge_index, geometry)
                        for (edge_index, _edge, _target_item, _target_rank), geometry in zip(
                            prepared, geometries, strict=True
                        )
                    )
            elif len(prepared) >= 3:
                for branch_order, (edge_index, edge, target_item, target_rank) in enumerate(
                    prepared
                ):
                    branch_routes[edge_index] = switch_branch_geometry(
                        split_point,
                        source_bounds,
                        self._item_path(target_item),
                        target_item.sceneBoundingRect(),
                        obstacles_by_target[branch_order],
                        target_rank=target_rank,
                        target_count=target_counts[edge.target],
                        branch_order=branch_order,
                    )
                trunk = self._switch_trunk_items.get(switch_id)
                if trunk is not None:
                    path = QPainterPath(trunk_start)
                    path.lineTo(split_point)
                    trunk.setPath(path)
                    trunk.setData(
                        6,
                        ((trunk_start.x(), trunk_start.y()), (split_point.x(), split_point.y())),
                    )
                split_item = self._switch_split_items.get(switch_id)
                if split_item is not None:
                    split_item.setRect(
                        QRectF(split_point.x() - 4.0, split_point.y() - 4.0, 8.0, 8.0)
                    )

        node_obstacles = [item.sceneBoundingRect() for item in dict.fromkeys(visible.values())]
        label_rects: list[QRectF] = []
        for edge_index, edge in enumerate(model.edges):
            edge_item = edge_items.get(edge_index)
            if edge_item is None:
                continue
            edge_geometry = branch_routes.get(edge_index)
            if edge_geometry is None:
                endpoints = edge_item.data(9)
                if (
                    not isinstance(endpoints, tuple)
                    or len(endpoints) != 2
                    or not all(isinstance(value, str) for value in endpoints)
                    or endpoints[0] not in visible
                    or endpoints[1] not in visible
                ):
                    continue
                edge_geometry = self._edge_geometry(endpoints[0], endpoints[1], visible, edge.kind)
            edge_item.setPath(edge_geometry.path)
            edge_item.setData(4, edge_geometry.start)
            edge_item.setData(5, edge_geometry.end)
            edge_item.setData(
                6,
                tuple((point.x(), point.y()) for point in edge_geometry.points),
            )
            arrow_item = self._edge_arrow_items.get(edge_index)
            if arrow_item is not None:
                arrow_item.setPath(edge_geometry.arrowhead)
            label = self._edge_label_items.get(edge_index)
            if label is not None:
                label_position = edge_label_position(
                    edge_geometry.points,
                    (label.boundingRect().width(), label.boundingRect().height()),
                    node_obstacles,
                    label_rects,
                )
                label.setPos(label_position)
                label_rects.append(
                    QRectF(
                        label_position.x(),
                        label_position.y(),
                        label.boundingRect().width(),
                        label.boundingRect().height(),
                    )
                )

        view_center = self.graph_view.mapToScene(self.graph_view.viewport().rect().center())
        bounds = self.graph_scene.itemsBoundingRect().adjusted(-25.0, -25.0, 25.0, 25.0)
        self.graph_scene.setSceneRect(self.graph_scene.sceneRect().united(bounds))
        self.graph_view.centerOn(view_center)
        self.graph_view.viewport().update()

    def _scene_selection_changed(self) -> None:
        if not self._restoring_selection:
            self.graph_view.preserve_view_until_layout_settles()
        self._selection_changed()

    def _selection_changed(self) -> None:
        if self._restoring_selection:
            return
        selected_items = self.graph_scene.selectedItems()
        selected_item = selected_items[0] if selected_items else None
        display_id = selected_item.data(0) if selected_item is not None else None
        selected = selected_item.data(1) if selected_item is not None else None
        if not isinstance(display_id, str):
            display_id = None
        if not isinstance(selected, str):
            selected = display_id
        if self._selected_edge is not None:
            self._selected_edge = None
            self._apply_edge_selection()
        property_fragment_dirty = self.has_unapplied_property_fragment
        terminal_message_dirty = self._terminal_message_dirty
        if (property_fragment_dirty or terminal_message_dirty) and (
            len(selected_items) != 1
            or selected != self._selected_pointer
            or display_id != self._selected_display_id
        ):
            self._restoring_selection = True
            self.graph_scene.clearSelection()
            prior_items = [
                self._display_items[display_id]
                for display_id in sorted(self._selected_node_pointers)
                if display_id in self._display_items
            ]
            if not prior_items:
                prior = self._display_items.get(
                    self._selected_display_id or ""
                ) or self.node_items.get(self._selected_pointer or "")
                if prior is not None:
                    prior_items = [prior]
            for prior in prior_items:
                prior.setSelected(True)
            self._restoring_selection = False
            self.status_label.setText(
                tr(
                    "Apply or discard the property fragment first"
                    if property_fragment_dirty
                    else "Apply or discard the terminal message first"
                )
            )
            self.graph_view.refresh_selection_availability()
            return
        self._selected_pointer = selected if len(selected_items) <= 1 else None
        self._selected_display_id = display_id if len(selected_items) <= 1 else None
        self._selected_node_pointers = {
            item_id for item in selected_items if isinstance((item_id := item.data(0)), str)
        }
        self._selected_property = None
        self._property_fragment_baseline = None
        self._terminal_message_baseline = None
        self._selected_property_row = -1
        self.property_list.clear()
        _set_plain_text_without_signal(self.property_editor, "")
        model = self.model
        if len(selected_items) > 1:
            self.node_identity_label.setText(
                tr("Multiple nodes selected · {p0}", p0=len(selected_items))
            )
            self.open_child_scope_button.setEnabled(False)
            self.branch_list.clear()
            self.branch_panel.setVisible(False)
            self._terminal_message_configured = False
            self._show_terminal_message_editor(False)
            self._sync_shape_controls()
            self._update_property_controls()
            self.graph_view.refresh_selection_availability()
            self._sync_port_handles()
            return
        if selected is None or model is None:
            self._selected_node_pointers.clear()
            self.node_identity_label.setText(tr("Select a node"))
            self.open_child_scope_button.setEnabled(False)
            self._show_terminal_message_editor(False)
            self._sync_shape_controls()
            self._update_property_controls()
            self.graph_view.refresh_selection_availability()
            self._sync_port_handles()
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
            self._sync_shape_controls()
            self._update_property_controls()
            self.graph_view.refresh_selection_availability()
            self._sync_port_handles()
            return
        if display_id is not None and display_id.startswith("@scope:"):
            endpoint = tr("Entry") if display_id.endswith(":entry") else tr("Exit")
            self.node_identity_label.setText(f"{endpoint} · {self.current_scope_pointer}")
            self.open_child_scope_button.setEnabled(False)
            self.branch_list.clear()
            self.branch_panel.setVisible(False)
            self._show_terminal_message_editor(False)
            self._sync_shape_controls()
            self._update_property_controls()
            self.graph_view.refresh_selection_availability()
            self._sync_port_handles()
            return
        self._show_terminal_message_editor(False)
        node = model.node(selected)
        identity = f"{tr('Internal task name')}: {node.name} · {node.pointer}\n{node.operation}"
        if node.display_name is not None and node.display_name.strip():
            identity += f"\n{tr('Display name')}: {node.display_name}"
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
        self._sync_shape_controls()
        self._update_property_controls()
        self.graph_view.refresh_selection_availability()
        self._sync_port_handles()

    def _toggle_loop(self, pointer: str) -> None:
        if self.has_unapplied_property_fragment or self._terminal_message_dirty:
            self.status_label.setText(
                tr(
                    "Apply or discard the property fragment first"
                    if self.has_unapplied_property_fragment
                    else "Apply or discard the terminal message first"
                )
            )
            return
        if pointer in self._expanded_loop_pointers:
            self._expanded_loop_pointers.remove(pointer)
        else:
            self._expanded_loop_pointers.add(pointer)
        self._rebuild(preserve_view=True, selected_pointer=pointer)

    def _select_display_item(self, display_id: str) -> None:
        item = self._display_items.get(display_id)
        if item is None:
            return
        self.graph_scene.clearSelection()
        item.setSelected(True)
        self.graph_scene.setFocus()

    def _shape_preset_changed(self, index: int) -> None:
        if self._read_only:
            self._sync_shape_controls()
            return
        display_id = self._selected_display_id
        item = self._display_items.get(display_id or "")
        if self.has_unapplied_property_fragment:
            self.status_label.setText(tr("Apply or discard the property fragment first"))
            self._sync_shape_controls()
            return
        if (
            item is None
            or self._read_only
            or self._stale
            or self._layout_save_in_flight
            or self.has_unapplied_property_fragment
            or self._layout_node_pointer_for_display_id(display_id or "") is None
        ):
            return
        value = self.shape_preset_combo.itemData(index)
        selected_display_id = display_id or ""
        identity = (self.current_scope_pointer, selected_display_id)
        prior_present = identity in self._shape_overrides
        prior_override = self._shape_overrides.get(identity)
        saved_shape = self._saved_shape_for_display(selected_display_id)
        if isinstance(value, str) and value in WORKFLOW_NODE_SHAPES:
            if value == saved_shape and not self._layout_reset_all_preview:
                self._shape_overrides.pop(identity, None)
                self._shape_preview_positions.pop(identity, None)
            else:
                self._shape_overrides[identity] = value
                self._shape_preview_positions[identity] = QPointF(item.pos())
        else:
            if saved_shape is not None and not self._layout_reset_all_preview:
                self._shape_overrides[identity] = None
                self._shape_preview_positions[identity] = QPointF(item.pos())
            else:
                self._shape_overrides.pop(identity, None)
                self._shape_preview_positions.pop(identity, None)
        current_present = identity in self._shape_overrides
        current_override = self._shape_overrides.get(identity)
        if prior_present != current_present or prior_override != current_override:
            self._layout_preview_generation += 1
        self._rebuild(preserve_view=True)
        self._select_display_item(selected_display_id)

    def _reset_selected_shape(self) -> None:
        display_id = self._selected_display_id
        if (
            display_id is None
            or self._read_only
            or self._stale
            or self._layout_save_in_flight
            or self.has_unapplied_property_fragment
        ):
            return
        identity = (self.current_scope_pointer, display_id)
        if identity in self._shape_overrides:
            self._shape_overrides.pop(identity)
            self._shape_preview_positions.pop(identity, None)
            self._layout_preview_generation += 1
        self._rebuild(preserve_view=True)
        self._select_display_item(display_id)

    def _saved_shape_for_display(self, display_id: str | None) -> WorkflowNodeShape | None:
        if display_id is None or self.model is None:
            return None
        item = self._display_items.get(display_id)
        if item is None:
            return None
        pointer = self._layout_node_pointer_for_display_id(display_id)
        if pointer is None:
            return None
        if self._layout_reset_all_preview:
            return None
        try:
            node = self.model.node(pointer)
        except KeyError:
            return None
        saved = self._layout_entry_for_display_id(self.current_scope_pointer, display_id, node)
        shape = saved.get("shape") if saved is not None else None
        return shape if isinstance(shape, str) and shape in WORKFLOW_NODE_SHAPES else None

    def _sync_shape_controls(self) -> None:
        display_id = self._selected_display_id
        item = self._display_items.get(display_id or "")
        editable = (
            item is not None
            and not self._read_only
            and not self._stale
            and not self._layout_save_in_flight
            and not self.graph_view.node_move_gesture_active
            and not self.has_unapplied_property_fragment
            and self._layout_node_pointer_for_display_id(display_id or "") is not None
        )
        blocker = QSignalBlocker(self.shape_preset_combo)
        identity = (self.current_scope_pointer, display_id or "")
        preview_present = identity in self._shape_overrides
        preview_override = self._shape_overrides.get(identity)
        shown_shape = (
            preview_override if preview_present else self._saved_shape_for_display(display_id)
        )
        self.shape_preset_combo.setCurrentIndex(
            self.shape_preset_combo.findData(shown_shape if shown_shape is not None else "")
        )
        del blocker
        self.shape_preset_combo.setEnabled(bool(editable))
        self.reset_shape_button.setText(
            tr("Restore saved shape")
            if self._saved_shape_for_display(display_id) is not None
            else tr("Use automatic shape")
        )
        self.reset_shape_button.setEnabled(bool(editable and preview_present))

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
        if self._read_only:
            fragment = self._selected_property.fragment if self._selected_property else ""
            _set_plain_text_without_signal(self.property_editor, fragment)
            self._update_property_controls()
            return
        self.draft_changed.emit()
        self._update_property_controls()

    def _terminal_message_editor_changed(self) -> None:
        if self._read_only:
            template, bindings = self._terminal_message_baseline or ("", "{}\n")
            _set_plain_text_without_signal(self.terminal_message_template_editor, template)
            _set_plain_text_without_signal(self.terminal_message_bindings_editor, bindings)
            self._update_property_controls()
            return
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
        if self._read_only:
            return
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
        if self._read_only:
            return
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
        self.display_name_button.setEnabled(bool(can_edit and selected_here))
        self.clear_display_name_button.setEnabled(
            bool(
                can_edit
                and selected_here
                and selected_node is not None
                and selected_node.display_name is not None
                and selected_node.display_name.strip()
            )
        )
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
                "codexbridge-command",
                "codex-job",
            ]
            call_target_labels = [tr(target) for target in call_targets]
            call_target, accepted = QInputDialog.getItem(
                self,
                tr("Call target"),
                tr("Select an existing call target"),
                call_target_labels,
                0,
                False,
            )
            if not accepted:
                return
            call_target = call_targets[call_target_labels.index(call_target)]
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

    def _set_display_name(self) -> None:
        node = self._selected_node()
        if node is None:
            return
        value, accepted = QInputDialog.getText(
            self,
            tr("Set display name"),
            tr("Enter display name (blank clears)"),
            text=node.display_name or "",
        )
        if accepted:
            self._emit_structure_edit(
                "set_display_name",
                {"node_pointer": node.pointer, "display_name": value},
            )

    def _clear_display_name(self) -> None:
        node = self._selected_node()
        if node is not None:
            self._emit_structure_edit(
                "set_display_name",
                {"node_pointer": node.pointer, "display_name": None},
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
        self.discard_fragment_button.setEnabled(
            self._property_fragment_dirty and not self._read_only
        )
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
            bool(is_terminal_message and self._terminal_message_dirty and not self._read_only)
        )
        self.remove_terminal_message_button.setEnabled(
            bool(
                terminal_editable
                and self._terminal_message_configured
                and not self._terminal_message_dirty
            )
        )
        self._sync_shape_controls()
        self._sync_layout_arrangement_controls()
