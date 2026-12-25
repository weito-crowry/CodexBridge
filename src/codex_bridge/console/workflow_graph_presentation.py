from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import atan2, ceil, cos, hypot, isfinite, pi, sin
from typing import Literal

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import (
    QGraphicsEllipseItem,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsTextItem,
    QGraphicsView,
)

from ..workflows.definition_layout_projection import (
    WorkflowLoopDisplay as WorkflowLoopDisplay,
)
from ..workflows.definition_layout_projection import (
    loop_edge_display_endpoints as loop_edge_display_endpoints,
)
from ..workflows.layout_types import WORKFLOW_NODE_SHAPES as _WORKFLOW_NODE_SHAPES
from ..workflows.layout_types import (
    WorkflowEdgeSelection as _WorkflowEdgeSelection,
)
from ..workflows.layout_types import (
    WorkflowNodeShape as _WorkflowNodeShape,
)
from ..workflows.layout_types import (
    workflow_edge_selection_identities as _workflow_edge_selection_identities,
)

WORKFLOW_NODE_SHAPES = _WORKFLOW_NODE_SHAPES
WorkflowEdgeSelection = _WorkflowEdgeSelection
WorkflowNodeShape = _WorkflowNodeShape
workflow_edge_selection_identities = _workflow_edge_selection_identities
WorkflowFlowDirection = Literal["top_to_bottom", "left_to_right", "right_to_left", "bottom_to_top"]
_LOOP_MODES = frozenset({"for", "while", "repeat-until"})
WORKFLOW_GRAPH_LAYOUT_GRID_SPACING = 20
WORKFLOW_GRAPH_LAYOUT_ROW_SPACING = 140
WORKFLOW_GRAPH_LAYOUT_COLUMN_SPACING = 320.0
_HORIZONTAL_FLOW_SPACING = WORKFLOW_GRAPH_LAYOUT_COLUMN_SPACING / WORKFLOW_GRAPH_LAYOUT_ROW_SPACING
WorkflowPort = Literal["top", "bottom", "left", "right"]


def workflow_node_display_label(display_name: object, fallback: str) -> str:
    """Use a non-blank definition alias while preserving the caller's identity fallback."""
    return display_name if type(display_name) is str and display_name.strip() else fallback


@dataclass(frozen=True, slots=True)
class WorkflowEdgeGeometry:
    path: QPainterPath
    arrowhead: QPainterPath
    points: tuple[QPointF, ...]
    start: QPointF
    end: QPointF


@dataclass(frozen=True, slots=True)
class WorkflowPortAnchor:
    point: QPointF
    outward: QPointF
    tangents: tuple[QPointF, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkflowPortCandidate:
    key: str
    aliases: tuple[str, ...]
    point: QPointF


def workflow_edge_selection_at(
    view: QGraphicsView,
    viewport_position: QPoint,
    edge_items: Sequence[QGraphicsPathItem],
    trunk_items: Sequence[QGraphicsPathItem],
    *,
    hit_radius_px: float = 6.0,
) -> WorkflowEdgeSelection | None:
    """Hit-test edge lines and their labels/arrows in viewport pixels."""
    scene = view.scene()
    if not isinstance(scene, QGraphicsScene):
        return None
    point = view.mapToScene(viewport_position)
    direct_hits = [
        (
            0
            if item.data(0) in {"switch_split", "edge_arrowhead"}
            or isinstance(item, (QGraphicsSimpleTextItem, QGraphicsTextItem))
            else 1,
            selection,
        )
        for item in scene.items(point)
        if isinstance((selection := item.data(8)), WorkflowEdgeSelection)
    ]
    if direct_hits:
        return min(
            direct_hits,
            key=lambda candidate: (
                candidate[0],
                *_workflow_edge_selection_sort_key(candidate[1]),
            ),
        )[1]

    viewport_point = QPointF(viewport_position)
    candidates: list[tuple[float, WorkflowEdgeSelection]] = []
    for item in (*edge_items, *trunk_items):
        selection = item.data(8)
        points = item.data(6)
        if not isinstance(selection, WorkflowEdgeSelection) or not isinstance(points, tuple):
            continue
        screen_points = [
            QPointF(view.mapFromScene(QPointF(x, y)))
            for x, y in points
            if isinstance(x, (int, float)) and isinstance(y, (int, float))
        ]
        if len(screen_points) < 2:
            continue
        distance = min(
            _distance_to_segment(viewport_point, start, end)
            for start, end in zip(screen_points[:-1], screen_points[1:], strict=True)
        )
        if distance <= hit_radius_px:
            candidates.append((distance, selection))
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda candidate: (
            round(candidate[0], 6),
            *_workflow_edge_selection_sort_key(candidate[1]),
        ),
    )[1]


def apply_workflow_edge_selection(
    view: QGraphicsView,
    selected: WorkflowEdgeSelection | None,
    endpoint_display_ids: set[str],
) -> None:
    """Paint edge selection with the active theme while preserving node fills."""
    scene = view.scene()
    if not isinstance(scene, QGraphicsScene):
        return
    highlight = view.palette().color(QPalette.ColorRole.Highlight)
    for item in scene.items():
        item_selection = item.data(8)
        is_selected = selected is not None and item_selection == selected
        if isinstance(item, QGraphicsPathItem):
            base_pen = item.data(10)
            if isinstance(base_pen, QPen):
                pen = QPen(base_pen)
                if is_selected:
                    pen.setColor(highlight)
                    pen.setWidthF(max(2.8, pen.widthF()))
                item.setPen(pen)
            base_brush = item.data(11)
            if isinstance(base_brush, QBrush):
                brush = QBrush(base_brush)
                if is_selected and brush.style() != Qt.BrushStyle.NoBrush:
                    brush.setColor(highlight)
                item.setBrush(brush)
        elif isinstance(item, QGraphicsEllipseItem):
            base_pen = item.data(10)
            if not isinstance(base_pen, QPen):
                base_pen = item.pen()
                item.setData(10, base_pen)
            if isinstance(base_pen, QPen):
                pen = QPen(base_pen)
                if is_selected:
                    pen.setColor(highlight)
                    pen.setWidthF(max(2.4, pen.widthF()))
                item.setPen(pen)
            base_brush = item.data(11)
            if not isinstance(base_brush, QBrush):
                base_brush = item.brush()
                item.setData(11, base_brush)
            if isinstance(base_brush, QBrush):
                brush = QBrush(base_brush)
                if is_selected:
                    brush.setColor(highlight)
                item.setBrush(brush)
        elif isinstance(item, QGraphicsSimpleTextItem):
            base_brush = item.data(10)
            if isinstance(base_brush, QBrush):
                brush = QBrush(base_brush)
                if is_selected:
                    brush.setColor(highlight)
                item.setBrush(brush)
        elif isinstance(item, QGraphicsTextItem):
            base_color = item.data(10)
            if isinstance(base_color, QColor):
                item.setDefaultTextColor(highlight if is_selected else base_color)

        if isinstance(item.data(0), str) and item.data(0) in endpoint_display_ids:
            set_endpoint_highlight = getattr(item, "set_edge_endpoint_highlight", None)
            if callable(set_endpoint_highlight):
                set_endpoint_highlight(True)
            elif isinstance(item, QGraphicsEllipseItem):
                base_pen = item.data(10)
                if isinstance(base_pen, QPen):
                    pen = QPen(base_pen)
                    pen.setColor(highlight)
                    pen.setWidthF(max(2.4, pen.widthF()))
                    item.setPen(pen)
        else:
            set_endpoint_highlight = getattr(item, "set_edge_endpoint_highlight", None)
            if callable(set_endpoint_highlight):
                set_endpoint_highlight(False)


def _workflow_edge_selection_sort_key(
    selection: WorkflowEdgeSelection,
) -> tuple[str, str, str, str, int]:
    return (
        selection.kind,
        selection.source,
        selection.target,
        selection.label,
        selection.occurrence,
    )


def _distance_to_segment(point: QPointF, start: QPointF, end: QPointF) -> float:
    dx = end.x() - start.x()
    dy = end.y() - start.y()
    length_squared = dx * dx + dy * dy
    if length_squared == 0.0:
        return hypot(point.x() - start.x(), point.y() - start.y())
    projection = max(
        0.0,
        min(
            1.0,
            ((point.x() - start.x()) * dx + (point.y() - start.y()) * dy) / length_squared,
        ),
    )
    nearest_x = start.x() + projection * dx
    nearest_y = start.y() + projection * dy
    return hypot(point.x() - nearest_x, point.y() - nearest_y)


def default_node_shape(
    operation: str,
    *,
    loop_mode: str | None = None,
    loop_end: bool = False,
) -> WorkflowNodeShape:
    mode = loop_mode if loop_mode in _LOOP_MODES else operation
    if loop_end and mode in _LOOP_MODES:
        return "loop_end"
    if operation in {"start", "end"}:
        return "ellipse"
    if mode in _LOOP_MODES:
        return "loop_start"
    if operation == "switch":
        return "diamond"
    return "rounded_rectangle"


def centered_node_left(center_x: float, width: float) -> float:
    """Return a node's left coordinate for the shared vertical main path."""
    return center_x - width / 2.0


def workflow_graph_layout_dimension(required: float, *, centered: bool = False) -> float:
    """Round a real node dimension up while keeping centered nodes on the layout grid."""
    spacing = WORKFLOW_GRAPH_LAYOUT_GRID_SPACING * (2 if centered else 1)
    return float(max(spacing, ceil(max(0.0, required) / spacing) * spacing))


def workflow_graph_layout_node_size(width: float, height: float) -> tuple[float, float]:
    """Return grid-aligned dimensions for a node centered on a grid-aligned axis."""
    return (
        workflow_graph_layout_dimension(width, centered=True),
        workflow_graph_layout_dimension(height),
    )


def workflow_graph_layout_coordinate(coordinate: float) -> float:
    """Round an automatic-layout coordinate to the standard 20-unit grid."""
    spacing = WORKFLOW_GRAPH_LAYOUT_GRID_SPACING
    return float(round(coordinate / spacing) * spacing)


def workflow_graph_layout_node_position(center_x: float, top_y: float, width: float) -> QPointF:
    """Place a real node on-grid without shifting its centered layout axis."""
    center = workflow_graph_layout_coordinate(center_x)
    aligned_width = workflow_graph_layout_dimension(width, centered=True)
    return QPointF(
        centered_node_left(center, aligned_width), workflow_graph_layout_coordinate(top_y)
    )


def workflow_graph_flow_direction_position(
    position: QPointF,
    width: float,
    height: float,
    flow_direction: WorkflowFlowDirection,
) -> QPointF:
    """Map an automatic vertical-layout node center onto the chosen flow axis."""
    if flow_direction == "top_to_bottom":
        return QPointF(position)
    center_x = position.x() + width / 2.0
    center_y = position.y() + height / 2.0
    if flow_direction in {"left_to_right", "right_to_left"}:
        scale = _HORIZONTAL_FLOW_SPACING
        display_x = center_y * scale
        if flow_direction == "right_to_left":
            display_x = -display_x
        return QPointF(display_x - width / 2.0, center_x - height / 2.0)
    if flow_direction == "bottom_to_top":
        return QPointF(center_x - width / 2.0, -center_y - height / 2.0)
    return QPointF(position)


def workflow_graph_flow_ports(
    flow_direction: WorkflowFlowDirection,
) -> tuple[WorkflowPort, WorkflowPort]:
    """Return the outgoing and incoming outline sides for the display flow."""
    ports: dict[WorkflowFlowDirection, tuple[WorkflowPort, WorkflowPort]] = {
        "top_to_bottom": ("bottom", "top"),
        "left_to_right": ("right", "left"),
        "right_to_left": ("left", "right"),
        "bottom_to_top": ("top", "bottom"),
    }
    return ports[flow_direction]


def workflow_graph_scope_endpoint_position(
    node_bounds: QRectF,
    flow_direction: WorkflowFlowDirection,
    *,
    is_entry: bool,
    marker_size: float = 16.0,
    marker_bounds: QRectF | None = None,
) -> QPointF:
    """Place a scope marker just before or after its first or last node."""
    center = node_bounds.center()
    marker_center = (
        marker_bounds.center()
        if marker_bounds is not None
        else QPointF(marker_size / 2.0, marker_size / 2.0)
    )
    if flow_direction == "left_to_right":
        marker_center_x = node_bounds.left() - 48.0 if is_entry else node_bounds.right() + 42.0
        return QPointF(marker_center_x - marker_center.x(), center.y() - marker_center.y())
    if flow_direction == "right_to_left":
        marker_center_x = node_bounds.right() + 48.0 if is_entry else node_bounds.left() - 42.0
        return QPointF(marker_center_x - marker_center.x(), center.y() - marker_center.y())
    if flow_direction == "bottom_to_top":
        marker_center_y = node_bounds.bottom() + 48.0 if is_entry else node_bounds.top() - 42.0
        return QPointF(center.x() - marker_center.x(), marker_center_y - marker_center.y())
    marker_center_y = node_bounds.top() - 40.0 if is_entry else node_bounds.bottom() + 42.0
    return QPointF(center.x() - marker_center.x(), marker_center_y - marker_center.y())


def workflow_graph_scope_label_position(
    marker_position: QPointF,
    label_size: tuple[float, float],
    flow_direction: WorkflowFlowDirection,
    *,
    marker_size: float = 16.0,
    label_gap: float = 4.0,
) -> QPointF:
    """Place the readable, unrotated scope label beside its display marker."""
    label_width, _label_height = label_size
    if flow_direction == "left_to_right":
        return QPointF(
            marker_position.x() + 1.0,
            marker_position.y() + marker_size + label_gap,
        )
    if flow_direction == "right_to_left":
        return QPointF(
            marker_position.x() - label_width - 2.0,
            marker_position.y() + 1.0,
        )
    return QPointF(marker_position.x() + marker_size + label_gap, marker_position.y() + 1.0)


def workflow_flow_edge_geometry(
    source_path: QPainterPath,
    source_bounds: QRectF,
    target_path: QPainterPath,
    target_bounds: QRectF,
    flow_direction: WorkflowFlowDirection,
    *,
    kind: str = "",
) -> WorkflowEdgeGeometry:
    """Connect actual unrotated shapes along the selected flow axis."""
    output_port, input_port = workflow_graph_flow_ports(flow_direction)
    if flow_direction == "top_to_bottom":
        return _vertical_flow_edge_geometry(
            source_path, source_bounds, target_path, target_bounds, kind
        )
    if flow_direction == "bottom_to_top":
        return _vertical_flow_edge_geometry(
            source_path,
            source_bounds,
            target_path,
            target_bounds,
            kind,
            reverse=True,
        )

    sign = 1.0 if flow_direction == "left_to_right" else -1.0
    delta_x = (target_bounds.center().x() - source_bounds.center().x()) * sign
    delta_y = target_bounds.center().y() - source_bounds.center().y()
    if kind == "loop_repeat":
        cross_port: WorkflowPort = "bottom"
        start = shape_port_point(source_path, source_bounds, cross_port)
        end = shape_port_point(target_path, target_bounds, cross_port)
        lane_y = max(source_bounds.bottom(), target_bounds.bottom()) + 30.0
        return orthogonal_edge_geometry(
            (start, QPointF(start.x(), lane_y), QPointF(end.x(), lane_y), end)
        )

    if delta_x > 2.0:
        start = shape_port_point(source_path, source_bounds, output_port)
        end = shape_port_point(target_path, target_bounds, input_port)
        if abs(start.y() - end.y()) < 1.0:
            return orthogonal_edge_geometry((start, end))
        lane_x = (start.x() + end.x()) / 2.0
        return orthogonal_edge_geometry(
            (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
        )
    if delta_x < -2.0:
        start = shape_port_point(source_path, source_bounds, input_port)
        end = shape_port_point(target_path, target_bounds, output_port)
        lane_y = min(source_bounds.top(), target_bounds.top()) - 30.0
        return orthogonal_edge_geometry(
            (start, QPointF(start.x(), lane_y), QPointF(end.x(), lane_y), end)
        )

    if delta_y >= 0.0:
        start_port: WorkflowPort = "bottom"
        end_port: WorkflowPort = "top"
    else:
        start_port = "top"
        end_port = "bottom"
    start = shape_port_point(source_path, source_bounds, start_port)
    end = shape_port_point(target_path, target_bounds, end_port)
    lane_x = (start.x() + end.x()) / 2.0
    return orthogonal_edge_geometry(
        (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
    )


def workflow_flow_switch_branch_geometries(
    source_path: QPainterPath,
    source_bounds: QRectF,
    targets: Sequence[tuple[QPainterPath, QRectF]],
    flow_direction: WorkflowFlowDirection,
    *,
    shared_trunk: bool,
) -> tuple[QPointF, QPointF, tuple[WorkflowEdgeGeometry, ...]]:
    """Route existing Switch branches across the perpendicular axis of flow."""
    output_port, input_port = workflow_graph_flow_ports(flow_direction)
    trunk_start = shape_port_point(source_path, source_bounds, output_port)
    if flow_direction in {"left_to_right", "right_to_left"}:
        sign = 1.0 if flow_direction == "left_to_right" else -1.0
        split_point = QPointF(trunk_start.x() + sign * 22.0, trunk_start.y())
    else:
        sign = -1.0 if flow_direction == "bottom_to_top" else 1.0
        split_point = QPointF(trunk_start.x(), trunk_start.y() + sign * 22.0)
    branch_start = split_point if shared_trunk else trunk_start
    geometries: list[WorkflowEdgeGeometry] = []
    for target_path, target_bounds in targets:
        end = shape_port_point(target_path, target_bounds, input_port)
        if flow_direction in {"left_to_right", "right_to_left"}:
            lane_x = (branch_start.x() + end.x()) / 2.0
            points = (
                branch_start,
                QPointF(lane_x, branch_start.y()),
                QPointF(lane_x, end.y()),
                end,
            )
        else:
            lane_y = (branch_start.y() + end.y()) / 2.0
            points = (
                branch_start,
                QPointF(branch_start.x(), lane_y),
                QPointF(end.x(), lane_y),
                end,
            )
        geometries.append(orthogonal_edge_geometry(points))
    return trunk_start, split_point, tuple(geometries)


def _vertical_flow_edge_geometry(
    source_path: QPainterPath,
    source_bounds: QRectF,
    target_path: QPainterPath,
    target_bounds: QRectF,
    kind: str,
    *,
    reverse: bool = False,
) -> WorkflowEdgeGeometry:
    if kind == "loop_repeat":
        start = shape_port_point(source_path, source_bounds, "left")
        end = shape_port_point(target_path, target_bounds, "left")
        lane_x = min(source_bounds.left(), target_bounds.left()) - 30.0
        return orthogonal_edge_geometry(
            (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
        )
    delta_y = target_bounds.center().y() - source_bounds.center().y()
    if reverse:
        delta_y = -delta_y
    if delta_y > 2.0:
        start_side: WorkflowPort = "top" if reverse else "bottom"
        end_side: WorkflowPort = "bottom" if reverse else "top"
        start = shape_port_point(source_path, source_bounds, start_side)
        end = shape_port_point(target_path, target_bounds, end_side)
        if abs(start.x() - end.x()) < 1.0:
            return orthogonal_edge_geometry((start, end))
        lane_y = (start.y() + end.y()) / 2.0
        return orthogonal_edge_geometry(
            (start, QPointF(start.x(), lane_y), QPointF(end.x(), lane_y), end)
        )
    if delta_y < -2.0:
        start_side = "bottom" if reverse else "top"
        end_side = "top" if reverse else "bottom"
        start = shape_port_point(source_path, source_bounds, start_side)
        end = shape_port_point(target_path, target_bounds, end_side)
        lane_x = min(source_bounds.left(), target_bounds.left()) - 30.0
        return orthogonal_edge_geometry(
            (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
        )
    return shape_flow_edge_geometry(source_path, source_bounds, target_path, target_bounds)


def shape_flow_edge_geometry(
    source_path: QPainterPath,
    source_bounds: QRectF,
    target_path: QPainterPath,
    target_bounds: QRectF,
) -> WorkflowEdgeGeometry:
    delta_x = target_bounds.center().x() - source_bounds.center().x()
    if delta_x >= 0.0:
        start = shape_port_point(source_path, source_bounds, "right")
        end = shape_port_point(target_path, target_bounds, "left")
    else:
        start = shape_port_point(source_path, source_bounds, "left")
        end = shape_port_point(target_path, target_bounds, "right")
    lane_x = (start.x() + end.x()) / 2.0
    return orthogonal_edge_geometry(
        (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
    )


def workflow_graph_layout_row_position(row: int) -> float:
    """Return an automatic-layout row origin on the standard grid."""
    return float(row * WORKFLOW_GRAPH_LAYOUT_ROW_SPACING)


def workflow_graph_layout_row_steps(node_height: float, required_gap: float) -> int:
    """Find grid-spaced rows that preserve the minimum clear gap after a branch node."""
    grid = WORKFLOW_GRAPH_LAYOUT_GRID_SPACING
    aligned_gap = ceil(max(0.0, required_gap) / grid) * grid
    return max(1, ceil((node_height + aligned_gap) / WORKFLOW_GRAPH_LAYOUT_ROW_SPACING))


def switch_primary_edge_index(edge_kinds: Sequence[str]) -> int | None:
    """Prefer an existing fallthrough edge, otherwise keep model edge order."""
    if not edge_kinds:
        return None
    return next((index for index, kind in enumerate(edge_kinds) if kind == "fallthrough"), 0)


def switch_parallel_branch_layout(
    node_ids: Sequence[str],
    edges: Sequence[tuple[str, str, str]],
    switch_ids: Sequence[str],
    *,
    center_x: float,
    column_spacing: float = WORKFLOW_GRAPH_LAYOUT_COLUMN_SPACING,
    parallelizable_node_ids: frozenset[str] | None = None,
) -> tuple[dict[str, float], tuple[tuple[str, ...], ...]]:
    """Place direct Switch branches in columns only when the CFG has a real join.

    The node tuples are presentation hints: every relationship is checked against
    the supplied model edges, and no edge is created or removed by this helper.
    """
    node_order = {node_id: index for index, node_id in enumerate(node_ids)}
    node_set = set(node_order)
    switch_set = set(switch_ids)
    outgoing: dict[str, list[tuple[str, str]]] = {}
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    for source, target, kind in edges:
        if source in node_set and target in node_set:
            outgoing.setdefault(source, []).append((target, kind))
            if kind != "loop_repeat":
                adjacency[source].append(target)

    def reachable(start: str) -> set[str]:
        found = {start}
        pending = [start]
        while pending:
            current = pending.pop()
            for target in adjacency[current]:
                if target not in found:
                    found.add(target)
                    pending.append(target)
        return found

    centers: dict[str, float] = {}
    groups: list[tuple[str, ...]] = []
    assigned_targets: set[str] = set()
    for switch_id in node_ids:
        if switch_id not in switch_set:
            continue
        branch_edges = [
            (target, kind)
            for target, kind in outgoing.get(switch_id, ())
            if kind in {"branch", "fallthrough"}
        ]
        unique_targets = tuple(dict.fromkeys(target for target, _kind in branch_edges))
        if len(unique_targets) < 2:
            continue
        if parallelizable_node_ids is not None and any(
            target not in parallelizable_node_ids for target in unique_targets
        ):
            continue

        switch_order = node_order[switch_id]
        target_orders = sorted(node_order[target] for target in unique_targets)
        if (
            target_orders[0] <= switch_order
            or target_orders != list(range(target_orders[0], target_orders[-1] + 1))
            or assigned_targets.intersection(unique_targets)
        ):
            continue

        target_set = set(unique_targets)
        reachable_by_target = {target: reachable(target) for target in unique_targets}
        if any(
            other in reachable_by_target[target]
            for target in unique_targets
            for other in target_set
            if other != target
        ):
            continue

        common = set.intersection(
            *(reachable_by_target[target] - {target} for target in unique_targets)
        )
        last_branch_order = target_orders[-1]
        if not any(node_order[candidate] > last_branch_order for candidate in common):
            continue

        primary_index = switch_primary_edge_index([kind for _target, kind in branch_edges])
        if primary_index is None:
            continue
        primary_target = branch_edges[primary_index][0]
        switch_center = centers.get(switch_id, center_x)
        centers[primary_target] = switch_center
        side_targets = [target for target in unique_targets if target != primary_target]
        for side_index, target in enumerate(side_targets):
            distance = column_spacing * (side_index // 2 + 1)
            direction = 1.0 if side_index % 2 == 0 else -1.0
            centers[target] = switch_center + direction * distance
        groups.append(tuple(sorted(unique_targets, key=node_order.__getitem__)))
        assigned_targets.update(unique_targets)

    return centers, tuple(groups)


def node_shape_path(
    shape: str,
    width: float,
    height: float,
    flow_direction: WorkflowFlowDirection = "top_to_bottom",
) -> QPainterPath:
    """Return the filled outline used for painting, hit testing, and edge ports."""
    rect = QRectF(1.0, 1.0, max(2.0, width - 2.0), max(2.0, height - 2.0))
    path = QPainterPath()
    if shape == "rectangle":
        path.addRect(rect)
    elif shape == "rounded_rectangle":
        path.addRoundedRect(rect, 8.0, 8.0)
    elif shape == "diamond":
        path.moveTo(rect.center().x(), rect.top())
        path.lineTo(rect.right(), rect.center().y())
        path.lineTo(rect.center().x(), rect.bottom())
        path.lineTo(rect.left(), rect.center().y())
        path.closeSubpath()
    elif shape == "ellipse":
        path.addEllipse(rect)
    elif shape == "hexagon":
        cut = rect.width() * 0.22
        path.moveTo(rect.left() + cut, rect.top())
        path.lineTo(rect.right() - cut, rect.top())
        path.lineTo(rect.right(), rect.center().y())
        path.lineTo(rect.right() - cut, rect.bottom())
        path.lineTo(rect.left() + cut, rect.bottom())
        path.lineTo(rect.left(), rect.center().y())
        path.closeSubpath()
    elif shape in {"loop_start", "loop_end"}:
        points = _loop_marker_points(shape, rect.width(), rect.height(), flow_direction)
        path.moveTo(rect.left() + points[0][0], rect.top() + points[0][1])
        for x, y in points[1:]:
            path.lineTo(rect.left() + x, rect.top() + y)
        path.closeSubpath()
    else:
        path.addRoundedRect(rect, 8.0, 8.0)
    return path


def _loop_marker_points(
    shape: str,
    width: float,
    height: float,
    flow_direction: WorkflowFlowDirection,
) -> tuple[tuple[float, float], ...]:
    cut_x = width * 0.22
    cut_y = height * 0.27
    is_start = shape == "loop_start"
    if is_start:
        sides: dict[WorkflowFlowDirection, WorkflowPort] = {
            "top_to_bottom": "top",
            "left_to_right": "left",
            "right_to_left": "right",
            "bottom_to_top": "bottom",
        }
    else:
        sides = {
            "top_to_bottom": "bottom",
            "left_to_right": "right",
            "right_to_left": "left",
            "bottom_to_top": "top",
        }
    side = sides[flow_direction]
    top: tuple[tuple[float, float], ...]
    left: tuple[tuple[float, float], ...]
    top = (
        (cut_x, 0.0),
        (width - cut_x, 0.0),
        (width, cut_y),
        (width, height),
        (0.0, height),
        (0.0, cut_y),
    )
    left = (
        (0.0, cut_y),
        (cut_x, 0.0),
        (width, 0.0),
        (width, height),
        (cut_x, height),
        (0.0, height - cut_y),
    )
    if side == "top":
        return top
    if side == "bottom":
        return tuple((x, height - y) for x, y in top)
    if side == "left":
        return left
    return tuple((width - x, y) for x, y in left)


def node_content_rect(shape: str, width: float, height: float) -> QRectF:
    bounds = QRectF(0.0, 0.0, width, height)
    if shape == "diamond":
        return bounds.adjusted(width * 0.29, height * 0.2, -width * 0.29, -height * 0.2)
    if shape == "ellipse":
        return bounds.adjusted(width * 0.15, height * 0.18, -width * 0.15, -height * 0.18)
    if shape == "hexagon":
        return bounds.adjusted(width * 0.2, height * 0.12, -width * 0.2, -height * 0.12)
    if shape in {"loop_start", "loop_end"}:
        return bounds.adjusted(width * 0.1, height * 0.12, -width * 0.1, -height * 0.12)
    return bounds.adjusted(9.0, 7.0, -9.0, -7.0)


def shape_boundary_point(
    path: QPainterPath,
    bounds: QRectF,
    toward: QPointF,
) -> QPointF:
    """Find the outline intersection on the ray from a shape center to a target."""
    center = bounds.center()
    delta = toward - center
    if abs(delta.x()) < 0.001 and abs(delta.y()) < 0.001:
        return center
    local_center = QPointF(bounds.width() / 2.0, bounds.height() / 2.0)
    low = 0.0
    high = 1.0
    for _ in range(32):
        middle = (low + high) / 2.0
        probe = local_center + delta * middle
        if path.contains(probe):
            low = middle
        else:
            high = middle
    return center + delta * low


def shape_connection_points(
    source_path: QPainterPath,
    source_bounds: QRectF,
    target_path: QPainterPath,
    target_bounds: QRectF,
) -> tuple[QPointF, QPointF]:
    start = shape_boundary_point(source_path, source_bounds, target_bounds.center())
    end = shape_boundary_point(target_path, target_bounds, source_bounds.center())
    return start, end


def shape_port_point(path: QPainterPath, bounds: QRectF, side: WorkflowPort) -> QPointF:
    directions = {
        "top": QPointF(0.0, -1.0),
        "bottom": QPointF(0.0, 1.0),
        "left": QPointF(-1.0, 0.0),
        "right": QPointF(1.0, 0.0),
    }
    center = bounds.center()
    direction = directions[side]
    extent = max(bounds.width(), bounds.height(), 1.0) * 2.0
    return shape_boundary_point(path, bounds, center + direction * extent)


def workflow_standard_port_candidates(
    path: QPainterPath, bounds: QRectF, shape: str
) -> tuple[WorkflowPortCandidate, ...]:
    """List visible cardinal and real polygon-vertex ports from the painted outline."""
    cardinal_sides: tuple[tuple[str, WorkflowPort], ...] = (
        ("north", "top"),
        ("east", "right"),
        ("south", "bottom"),
        ("west", "left"),
    )
    raw: list[tuple[str, QPointF]] = [
        (f"standard:{name}", shape_port_point(path, bounds, side)) for name, side in cardinal_sides
    ]
    if shape in {"rectangle", "diamond", "hexagon", "loop_start", "loop_end"}:
        vertices: list[QPointF] = []
        for index in range(path.elementCount()):
            element = path.elementAt(index)
            point = QPointF(element.x + bounds.left(), element.y + bounds.top())
            if not vertices or _points_differ(vertices[-1], point):
                vertices.append(point)
        if len(vertices) > 1 and not _points_differ(vertices[0], vertices[-1]):
            vertices.pop()
        raw.extend(
            (f"standard:vertex:{shape}:{index}", point) for index, point in enumerate(vertices)
        )

    candidates: list[WorkflowPortCandidate] = []
    for key, point in raw:
        duplicate_index = next(
            (
                index
                for index, candidate in enumerate(candidates)
                if not _points_differ(candidate.point, point)
            ),
            None,
        )
        if duplicate_index is None:
            candidates.append(WorkflowPortCandidate(key, (key,), point))
            continue
        candidate = candidates[duplicate_index]
        # Cardinal entries are added first, so their key remains the visible choice.
        candidates[duplicate_index] = WorkflowPortCandidate(
            candidate.key, (*candidate.aliases, key), candidate.point
        )
    return tuple(candidates)


def workflow_standard_port_anchor(
    path: QPainterPath, bounds: QRectF, shape: str, port_key: str
) -> WorkflowPortAnchor | None:
    for candidate in workflow_standard_port_candidates(path, bounds, shape):
        if port_key in candidate.aliases:
            outward = candidate.point - bounds.center()
            if hypot(outward.x(), outward.y()) < 0.001:
                return None
            return WorkflowPortAnchor(
                candidate.point,
                outward,
                _shape_boundary_tangents(path, bounds, candidate.point),
            )
    return None


def workflow_custom_port_anchor(
    path: QPainterPath, bounds: QRectF, u: object, v: object
) -> WorkflowPortAnchor | None:
    if type(u) is int:
        try:
            u_value = float(u)
        except OverflowError:
            return None
    elif type(u) is float:
        u_value = u
    else:
        return None
    if type(v) is int:
        try:
            v_value = float(v)
        except OverflowError:
            return None
    elif type(v) is float:
        v_value = v
    else:
        return None
    if not isfinite(u_value) or not isfinite(v_value):
        return None
    if not 0.0 <= u_value <= 1.0 or not 0.0 <= v_value <= 1.0:
        return None
    direction = QPointF(
        (u_value - 0.5) * bounds.width(),
        (v_value - 0.5) * bounds.height(),
    )
    length = hypot(direction.x(), direction.y())
    if length < 0.001:
        return None
    ray_length = 2.0 * max(bounds.width(), bounds.height(), 1.0)
    toward = bounds.center() + direction * (ray_length / length)
    point = shape_boundary_point(path, bounds, toward)
    return WorkflowPortAnchor(point, direction, _shape_boundary_tangents(path, bounds, point))


def workflow_edge_layout_scope(
    source: str,
    target: str,
    node_scopes: Mapping[str, str],
    *,
    display_endpoints: tuple[str, str] | None = None,
) -> str:
    """Find the layout scope from current display endpoints, then raw edge nodes."""
    if display_endpoints is not None:
        for display_id in display_endpoints:
            if display_id.startswith("@scope:"):
                for suffix in (":entry", ":exit"):
                    if display_id.endswith(suffix):
                        return display_id[len("@scope:") : -len(suffix)]
            pointer = workflow_display_endpoint_node_pointer(display_id)
            if pointer is not None and pointer in node_scopes:
                return node_scopes[pointer]
    return node_scopes.get(source, node_scopes.get(target, ""))


def workflow_display_endpoint_node_pointer(display_id: str) -> str | None:
    if display_id.startswith("@scope:"):
        return None
    if display_id.startswith("@loop:"):
        for suffix in (":start", ":end"):
            if display_id.endswith(suffix):
                pointer = display_id[len("@loop:") : -len(suffix)]
                return pointer or None
        return None
    return display_id or None


def workflow_layout_edge_port_anchors(
    *,
    scope_pointer: str,
    edge_key: str,
    display_endpoints: tuple[str, str],
    custom_ports_by_scope: object,
    edge_endpoint_overrides_by_scope: object,
    source_path: QPainterPath,
    source_bounds: QRectF,
    source_shape: str,
    target_path: QPainterPath,
    target_bounds: QRectF,
    target_shape: str,
) -> tuple[WorkflowPortAnchor | None, WorkflowPortAnchor | None]:
    """Resolve saved raw-edge overrides against this view's displayed endpoint shapes."""
    source_override: object = None
    target_override: object = None
    if isinstance(edge_endpoint_overrides_by_scope, Mapping):
        scopes = edge_endpoint_overrides_by_scope.get(scope_pointer)
        if isinstance(scopes, Mapping):
            edge_override = scopes.get(edge_key)
            if isinstance(edge_override, Mapping):
                source_override = edge_override.get("source")
                target_override = edge_override.get("target")

    def resolve(
        value: object,
        display_id: str,
        path: QPainterPath,
        bounds: QRectF,
        shape: str,
    ) -> WorkflowPortAnchor | None:
        if not isinstance(value, str):
            return None
        if value.startswith("standard:"):
            return workflow_standard_port_anchor(path, bounds, shape, value)
        if not value.startswith("custom:") or not isinstance(custom_ports_by_scope, Mapping):
            return None
        pointer = workflow_display_endpoint_node_pointer(display_id)
        if pointer is None:
            return None
        scoped_ports = custom_ports_by_scope.get(scope_pointer)
        node_ports = scoped_ports.get(pointer) if isinstance(scoped_ports, Mapping) else None
        record = (
            node_ports.get(value[len("custom:") :]) if isinstance(node_ports, Mapping) else None
        )
        if not isinstance(record, Mapping):
            return None
        return workflow_custom_port_anchor(path, bounds, record.get("u"), record.get("v"))

    return (
        resolve(source_override, display_endpoints[0], source_path, source_bounds, source_shape),
        resolve(target_override, display_endpoints[1], target_path, target_bounds, target_shape),
    )


def workflow_edge_geometry_with_port_anchors(
    base: WorkflowEdgeGeometry,
    source_anchor: WorkflowPortAnchor | None,
    target_anchor: WorkflowPortAnchor | None,
    source_bounds: QRectF,
    target_bounds: QRectF,
    obstacles: Sequence[QRectF],
) -> WorkflowEdgeGeometry:
    """Reroute one explicit edge outside node bounds while retaining its outline anchors."""
    if source_anchor is None and target_anchor is None:
        return base
    source = source_anchor or WorkflowPortAnchor(base.start, base.start - source_bounds.center())
    target = target_anchor or WorkflowPortAnchor(base.end, base.end - target_bounds.center())
    source_direction = _unit_vector(source.outward, target.point - source.point)
    target_direction = _unit_vector(target.outward, source.point - target.point)
    blocked = tuple(rect.adjusted(-3.0, -3.0, 3.0, 3.0) for rect in obstacles)
    source_leads = _endpoint_lead_points(
        source.point, source_direction, source_bounds, source.tangents
    )
    target_leads = _endpoint_lead_points(
        target.point, target_direction, target_bounds, target.tangents
    )
    selected: tuple[QPointF, QPointF, tuple[QPointF, ...]] | None = None
    for source_lead in source_leads:
        for target_lead in target_leads:
            middle = _orthogonal_route_between(source_lead, target_lead, blocked)
            if _route_is_clear(middle, blocked):
                selected = (source_lead, target_lead, middle)
                break
        if selected is not None:
            break
    if selected is None:
        source_lead, target_lead = source_leads[0], target_leads[0]
        middle = _orthogonal_route_between(source_lead, target_lead, blocked)
    else:
        source_lead, target_lead, middle = selected
    points = _clean_polyline((source.point, source_lead, *middle, target_lead, target.point))
    return _workflow_edge_geometry_from_points(points)


def _points_differ(first: QPointF, second: QPointF) -> bool:
    return hypot(first.x() - second.x(), first.y() - second.y()) >= 0.01


def _unit_vector(vector: QPointF, fallback: QPointF) -> QPointF:
    length = hypot(vector.x(), vector.y())
    if length < 0.001:
        vector = fallback
        length = hypot(vector.x(), vector.y())
    return QPointF(vector.x() / length, vector.y() / length) if length >= 0.001 else QPointF(1, 0)


def _endpoint_lead_points(
    point: QPointF,
    direction: QPointF,
    bounds: QRectF,
    tangents: Sequence[QPointF] = (),
) -> tuple[QPointF, ...]:
    distance = hypot(bounds.width(), bounds.height()) / 2.0 + 10.0
    directions = [direction]
    for tangent in tangents:
        for sign in (1.0, -1.0):
            directions.append(_unit_vector(tangent * sign + direction * 0.2, direction))
    return (*(point + candidate * distance for candidate in directions),)


def _shape_boundary_tangents(
    path: QPainterPath, bounds: QRectF, point: QPointF
) -> tuple[QPointF, ...]:
    local_point = point - bounds.topLeft()
    segments: list[tuple[QPointF, QPointF, QPointF, float]] = []
    for polygon in path.toSubpathPolygons():
        points = [QPointF(vertex) for vertex in polygon.toList()]
        if len(points) > 1 and not _points_differ(points[0], points[-1]):
            points.pop()
        if len(points) < 2:
            continue
        for index, start in enumerate(points):
            end = points[(index + 1) % len(points)]
            delta = end - start
            length_squared = delta.x() ** 2 + delta.y() ** 2
            if length_squared < 0.001:
                continue
            offset = local_point - start
            fraction = max(
                0.0,
                min(1.0, (offset.x() * delta.x() + offset.y() * delta.y()) / length_squared),
            )
            nearest = start + delta * fraction
            distance = hypot(local_point.x() - nearest.x(), local_point.y() - nearest.y())
            segments.append((start, end, delta, distance))
    if not segments:
        return ()
    nearest_distance = min(segment[3] for segment in segments)
    tangents: list[QPointF] = []
    for _start, _end, delta, distance in segments:
        if distance > nearest_distance + 0.5:
            continue
        tangent = _unit_vector(delta, QPointF(1.0, 0.0))
        if not any(
            abs(tangent.x() - existing.x()) < 0.01
            and abs(tangent.y() - existing.y()) < 0.01
            or abs(tangent.x() + existing.x()) < 0.01
            and abs(tangent.y() + existing.y()) < 0.01
            for existing in tangents
        ):
            tangents.append(tangent)
    return tuple(tangents)


def _orthogonal_route_between(
    start: QPointF, end: QPointF, obstacles: Sequence[QRectF]
) -> tuple[QPointF, ...]:
    if _route_is_clear((start, end), obstacles):
        return (start, end)
    candidates: list[tuple[QPointF, ...]] = []
    candidates.extend(
        (
            (start, QPointF(start.x(), end.y()), end),
            (start, QPointF(end.x(), start.y()), end),
        )
    )
    x_lanes = {
        (start.x() + end.x()) / 2.0,
        *(rect.left() - 12.0 for rect in obstacles),
        *(rect.right() + 12.0 for rect in obstacles),
    }
    y_lanes = {
        (start.y() + end.y()) / 2.0,
        *(rect.top() - 12.0 for rect in obstacles),
        *(rect.bottom() + 12.0 for rect in obstacles),
    }
    candidates.extend(
        (start, QPointF(x, start.y()), QPointF(x, end.y()), end) for x in sorted(x_lanes)
    )
    candidates.extend(
        (start, QPointF(start.x(), y), QPointF(end.x(), y), end) for y in sorted(y_lanes)
    )
    for candidate in candidates:
        if _route_is_clear(candidate, obstacles):
            return _clean_polyline(candidate)
    return _clean_polyline(candidates[-1])


def _route_is_clear(points: Sequence[QPointF], obstacles: Sequence[QRectF]) -> bool:
    for first, second in zip(points, points[1:], strict=False):
        if abs(first.x() - second.x()) < 0.01:
            x = first.x()
            low, high = sorted((first.y(), second.y()))
            if any(
                rect.left() < x < rect.right()
                and high > rect.top() + 0.01
                and low < rect.bottom() - 0.01
                for rect in obstacles
            ):
                return False
        elif abs(first.y() - second.y()) < 0.01:
            y = first.y()
            low, high = sorted((first.x(), second.x()))
            if any(
                rect.top() < y < rect.bottom()
                and high > rect.left() + 0.01
                and low < rect.right() - 0.01
                for rect in obstacles
            ):
                return False
        else:
            return False
    return True


def _clean_polyline(points: Sequence[QPointF]) -> tuple[QPointF, ...]:
    result: list[QPointF] = []
    for point in points:
        if not result or _points_differ(result[-1], point):
            result.append(QPointF(point))
    if len(result) < 2:
        point = result[0] if result else QPointF()
        return (QPointF(point), QPointF(point.x() + 1.0, point.y()))
    return tuple(result)


def _workflow_edge_geometry_from_points(points: Sequence[QPointF]) -> WorkflowEdgeGeometry:
    path = QPainterPath(points[0])
    for point in points[1:]:
        path.lineTo(point)
    start, end = points[0], points[-1]
    previous = next(
        (
            point
            for point in reversed(points[:-1])
            if hypot(end.x() - point.x(), end.y() - point.y()) > 0.01
        ),
        start,
    )
    angle = atan2(end.y() - previous.y(), end.x() - previous.x())
    left = QPointF(
        end.x() - 8.0 * cos(angle - pi / 6.0),
        end.y() - 8.0 * sin(angle - pi / 6.0),
    )
    right = QPointF(
        end.x() - 8.0 * cos(angle + pi / 6.0),
        end.y() - 8.0 * sin(angle + pi / 6.0),
    )
    arrowhead = QPainterPath(end)
    arrowhead.lineTo(left)
    arrowhead.lineTo(right)
    arrowhead.closeSubpath()
    return WorkflowEdgeGeometry(
        path, arrowhead, tuple(QPointF(point) for point in points), start, end
    )


def orthogonal_edge_geometry(
    points: Sequence[QPointF], *, arrow_size: float = 8.0
) -> WorkflowEdgeGeometry:
    """Build a right-angle edge with an arrowhead at its final target point."""
    cleaned: list[QPointF] = []
    for point in points:
        if (
            cleaned
            and abs(cleaned[-1].x() - point.x()) < 0.01
            and abs(cleaned[-1].y() - point.y()) < 0.01
        ):
            continue
        if cleaned:
            previous = cleaned[-1]
            if abs(previous.x() - point.x()) > 0.01 and abs(previous.y() - point.y()) > 0.01:
                cleaned.append(QPointF(previous.x(), point.y()))
        cleaned.append(QPointF(point))
    if len(cleaned) < 2:
        point = cleaned[0] if cleaned else QPointF()
        cleaned = [QPointF(point), QPointF(point.x(), point.y() + 1.0)]

    path = QPainterPath(cleaned[0])
    for point in cleaned[1:]:
        path.lineTo(point)
    start, end = cleaned[0], cleaned[-1]
    previous = next(
        (
            point
            for point in reversed(cleaned[:-1])
            if hypot(end.x() - point.x(), end.y() - point.y()) > 0.01
        ),
        start,
    )
    angle = atan2(end.y() - previous.y(), end.x() - previous.x())
    left = QPointF(
        end.x() - arrow_size * cos(angle - pi / 6.0),
        end.y() - arrow_size * sin(angle - pi / 6.0),
    )
    right = QPointF(
        end.x() - arrow_size * cos(angle + pi / 6.0),
        end.y() - arrow_size * sin(angle + pi / 6.0),
    )
    arrowhead = QPainterPath(end)
    arrowhead.lineTo(left)
    arrowhead.lineTo(right)
    arrowhead.closeSubpath()
    return WorkflowEdgeGeometry(path, arrowhead, tuple(cleaned), start, end)


def switch_branch_geometry(
    split: QPointF,
    source_bounds: QRectF,
    target_path: QPainterPath,
    target_bounds: QRectF,
    obstacles: Sequence[QRectF],
    *,
    target_rank: int,
    target_count: int,
    branch_order: int,
) -> WorkflowEdgeGeometry:
    """Route one existing Switch edge from its local shared split point."""
    offset_step = min(24.0, target_bounds.width() * 0.14)
    target_offset = (target_rank - (target_count - 1) / 2.0) * offset_step
    if target_bounds.top() >= split.y() + 2.0:
        target_point = shape_boundary_point(
            target_path,
            target_bounds,
            QPointF(
                target_bounds.center().x() + target_offset,
                target_bounds.top() - target_bounds.height() * 2.0,
            ),
        )
        direction = "below"
    elif target_bounds.bottom() <= split.y() - 2.0:
        target_point = shape_boundary_point(
            target_path,
            target_bounds,
            QPointF(
                target_bounds.center().x() + target_offset,
                target_bounds.bottom() + target_bounds.height() * 2.0,
            ),
        )
        direction = "above"
    else:
        side: WorkflowPort = "right" if target_bounds.center().x() >= split.x() else "left"
        target_point = shape_port_point(target_path, target_bounds, side)
        direction = "overlap"

    if direction == "below" and target_rank == 0:
        gap = target_point.y() - split.y()
        if abs(target_point.x() - split.x()) < 1.0:
            direct: tuple[QPointF, ...] = (split, target_point)
        elif gap > 2.0:
            approach_y = split.y() + gap / 2.0
            direct = (
                split,
                QPointF(split.x(), approach_y),
                QPointF(target_point.x(), approach_y),
                target_point,
            )
        else:
            direct = (split, target_point)
        if _switch_route_is_clear(direct, obstacles):
            return orthogonal_edge_geometry(direct)

    side_order: tuple[WorkflowPort, WorkflowPort] = (
        ("right", "left") if branch_order % 2 == 0 else ("left", "right")
    )
    lane_slot = branch_order // 2
    y_top = min(split.y(), target_bounds.top())
    y_bottom = max(split.y(), target_bounds.bottom())
    clearance = 18.0 + lane_slot * 16.0
    for side in side_order:
        lane_x = _switch_side_lane_x(side, source_bounds, y_top, y_bottom, obstacles, clearance)
        side_point = shape_port_point(target_path, target_bounds, side)
        opposite: WorkflowPort = "left" if side == "right" else "right"
        endpoints = (
            target_point,
            side_point,
            shape_port_point(target_path, target_bounds, opposite),
        )
        for endpoint_index, endpoint in enumerate(endpoints):
            if endpoint_index == 0 and direction in {"below", "above"}:
                offsets = (6.0, 10.0, 16.0, 24.0, 36.0)
                for offset in offsets:
                    approach_y = (
                        endpoint.y() - offset if direction == "below" else endpoint.y() + offset
                    )
                    if direction == "below" and approach_y <= split.y():
                        continue
                    if direction == "above" and approach_y >= split.y():
                        continue
                    candidate: tuple[QPointF, ...] = (
                        split,
                        QPointF(lane_x, split.y()),
                        QPointF(lane_x, approach_y),
                        QPointF(endpoint.x(), approach_y),
                        endpoint,
                    )
                    if _switch_route_is_clear(candidate, obstacles):
                        return orthogonal_edge_geometry(candidate)
            else:
                candidate = (
                    split,
                    QPointF(lane_x, split.y()),
                    QPointF(lane_x, endpoint.y()),
                    endpoint,
                )
                if _switch_route_is_clear(candidate, obstacles):
                    return orthogonal_edge_geometry(candidate)

    endpoint = target_point
    if direction == "below":
        approach_y = max(split.y() + 2.0, endpoint.y() - 4.0)
    elif direction == "above":
        approach_y = min(split.y() - 2.0, endpoint.y() + 4.0)
    else:
        approach_y = endpoint.y()
    side = side_order[0]
    lane_x = _switch_side_lane_x(side, source_bounds, y_top, y_bottom, obstacles, clearance)
    fallback = (
        split,
        QPointF(lane_x, split.y()),
        QPointF(lane_x, approach_y),
        QPointF(endpoint.x(), approach_y),
        endpoint,
    )
    return orthogonal_edge_geometry(fallback)


def switch_vertex_branch_geometry(
    source_path: QPainterPath,
    source_bounds: QRectF,
    target_path: QPainterPath,
    target_bounds: QRectF,
    obstacles: Sequence[QRectF],
    *,
    source_port: WorkflowPort,
    preferred_side: WorkflowPort = "right",
) -> WorkflowEdgeGeometry:
    """Route one edge from an actual Switch outline vertex without a shared stem."""
    if source_port not in {"bottom", "left", "right"}:
        raise ValueError("Switch vertex routes support bottom, left, or right source ports")
    if preferred_side not in {"left", "right"}:
        raise ValueError("Switch route side must be left or right")
    if source_port in {"left", "right"}:
        return _switch_side_vertex_geometry(
            source_path,
            source_bounds,
            target_path,
            target_bounds,
            obstacles,
            side=source_port,
        )

    if target_bounds.top() >= source_bounds.bottom() - 1.0:
        target_port: WorkflowPort = "top"
    elif target_bounds.bottom() <= source_bounds.top() + 1.0:
        target_port = "bottom"
    else:
        delta_x = target_bounds.center().x() - source_bounds.center().x()
        target_port = "right" if delta_x > 1.0 else "left" if delta_x < -1.0 else preferred_side

    start = shape_port_point(source_path, source_bounds, source_port)
    end = shape_port_point(target_path, target_bounds, target_port)

    if target_port == "top" and target_bounds.top() >= source_bounds.bottom() - 1.0:
        direct: tuple[QPointF, ...]
        if abs(start.x() - end.x()) < 1.0:
            direct = (start, end)
        else:
            middle_y = (start.y() + end.y()) / 2.0
            direct = (start, QPointF(start.x(), middle_y), QPointF(end.x(), middle_y), end)
        if _switch_route_is_clear(direct, obstacles):
            return orthogonal_edge_geometry(direct)

    opposite_side: WorkflowPort = "left" if preferred_side == "right" else "right"
    sides: tuple[WorkflowPort, WorkflowPort] = (preferred_side, opposite_side)
    fallback: WorkflowEdgeGeometry | None = None
    for side in sides:
        lane_x = _switch_outer_lane_x(side, source_bounds, target_bounds, obstacles, 18.0)
        points: tuple[QPointF, ...]
        if target_port == "top" and target_bounds.top() >= source_bounds.bottom() - 1.0:
            gap = max(0.0, end.y() - start.y())
            approach_y = end.y() - min(16.0, max(2.0, gap / 3.0))
            points = (
                start,
                QPointF(lane_x, start.y()),
                QPointF(lane_x, approach_y),
                QPointF(end.x(), approach_y),
                end,
            )
        elif target_port == "bottom" and target_bounds.bottom() <= source_bounds.top() + 1.0:
            gap = max(0.0, start.y() - end.y())
            approach_y = end.y() + min(16.0, max(2.0, gap / 3.0))
            points = (
                start,
                QPointF(lane_x, start.y()),
                QPointF(lane_x, approach_y),
                QPointF(end.x(), approach_y),
                end,
            )
        else:
            points = (
                start,
                QPointF(lane_x, start.y()),
                QPointF(lane_x, end.y()),
                end,
            )
        geometry = orthogonal_edge_geometry(points)
        if _switch_route_is_clear(geometry.points, obstacles):
            return geometry
        fallback = fallback or geometry
    return fallback or orthogonal_edge_geometry((start, end))


def switch_two_branch_geometries(
    source_path: QPainterPath,
    source_bounds: QRectF,
    targets: Sequence[tuple[QPainterPath, QRectF]],
    obstacles_by_target: Sequence[Sequence[QRectF]],
    *,
    primary_index: int,
) -> tuple[WorkflowEdgeGeometry, WorkflowEdgeGeometry]:
    """Draw a two-edge Switch from its bottom and one placement-selected side vertex."""
    if len(targets) != 2 or len(obstacles_by_target) != 2:
        raise ValueError("Two-branch Switch geometry requires exactly two targets")
    if primary_index not in {0, 1}:
        raise ValueError("The primary Switch edge index must be zero or one")

    side_index = 1 - primary_index
    side_path, side_bounds = targets[side_index]
    side_obstacles = obstacles_by_target[side_index]
    delta_x = side_bounds.center().x() - source_bounds.center().x()
    preferred_side: WorkflowPort = "right" if delta_x >= 0.0 else "left"
    opposite_side: WorkflowPort = "left" if preferred_side == "right" else "right"
    side = preferred_side
    side_geometry = _switch_side_vertex_geometry(
        source_path,
        source_bounds,
        side_path,
        side_bounds,
        side_obstacles,
        side=preferred_side,
    )
    if not _switch_route_is_clear(side_geometry.points, side_obstacles):
        alternate = _switch_side_vertex_geometry(
            source_path,
            source_bounds,
            side_path,
            side_bounds,
            side_obstacles,
            side=opposite_side,
        )
        if _switch_route_is_clear(alternate.points, side_obstacles):
            side = opposite_side
            side_geometry = alternate

    primary_path, primary_bounds = targets[primary_index]
    primary_preferred_side: WorkflowPort = "left" if side == "right" else "right"
    primary_geometry = switch_vertex_branch_geometry(
        source_path,
        source_bounds,
        primary_path,
        primary_bounds,
        obstacles_by_target[primary_index],
        source_port="bottom",
        preferred_side=primary_preferred_side,
    )
    return (
        (primary_geometry, side_geometry)
        if primary_index == 0
        else (side_geometry, primary_geometry)
    )


def _switch_side_vertex_geometry(
    source_path: QPainterPath,
    source_bounds: QRectF,
    target_path: QPainterPath,
    target_bounds: QRectF,
    obstacles: Sequence[QRectF],
    *,
    side: WorkflowPort,
) -> WorkflowEdgeGeometry:
    start = shape_port_point(source_path, source_bounds, side)
    end = shape_port_point(target_path, target_bounds, side)
    lane_x = _switch_outer_lane_x(side, source_bounds, target_bounds, obstacles, 18.0)
    return orthogonal_edge_geometry(
        (start, QPointF(lane_x, start.y()), QPointF(lane_x, end.y()), end)
    )


def _switch_outer_lane_x(
    side: WorkflowPort,
    source_bounds: QRectF,
    target_bounds: QRectF,
    obstacles: Sequence[QRectF],
    clearance: float,
) -> float:
    if side not in {"left", "right"}:
        raise ValueError("Switch outer lane requires a left or right side")
    sign = 1.0 if side == "right" else -1.0
    bounds = source_bounds.united(target_bounds)
    lane_x = bounds.right() + clearance if sign > 0.0 else bounds.left() - clearance
    y_top = min(source_bounds.top(), target_bounds.top())
    y_bottom = max(source_bounds.bottom(), target_bounds.bottom())
    for _ in range(len(obstacles) + 1):
        blockers = [
            rect.adjusted(-3.0, -3.0, 3.0, 3.0)
            for rect in obstacles
            if rect.bottom() >= y_top - 3.0
            and rect.top() <= y_bottom + 3.0
            and rect.left() - 3.0 <= lane_x <= rect.right() + 3.0
        ]
        if not blockers:
            return lane_x
        lane_x = (
            max(rect.right() for rect in blockers) + clearance
            if sign > 0.0
            else min(rect.left() for rect in blockers) - clearance
        )
    return lane_x


def _switch_side_lane_x(
    side: WorkflowPort,
    source_bounds: QRectF,
    y_top: float,
    y_bottom: float,
    obstacles: Sequence[QRectF],
    clearance: float,
) -> float:
    sign = 1.0 if side == "right" else -1.0
    lane_x = source_bounds.right() + clearance if sign > 0.0 else source_bounds.left() - clearance
    for _ in range(len(obstacles) + 1):
        blockers = [
            rect.adjusted(-3.0, -3.0, 3.0, 3.0)
            for rect in obstacles
            if rect.bottom() >= y_top - 3.0
            and rect.top() <= y_bottom + 3.0
            and rect.left() - 3.0 <= lane_x <= rect.right() + 3.0
        ]
        if not blockers:
            return lane_x
        lane_x = (
            max(rect.right() for rect in blockers) + clearance
            if sign > 0.0
            else min(rect.left() for rect in blockers) - clearance
        )
    return lane_x


def _switch_route_is_clear(points: Sequence[QPointF], obstacles: Sequence[QRectF]) -> bool:
    for start, end in zip(points, points[1:], strict=False):
        horizontal = abs(start.y() - end.y()) < 0.01
        vertical = abs(start.x() - end.x()) < 0.01
        if not horizontal and not vertical:
            return False
        for original in obstacles:
            rect = original.adjusted(-3.0, -3.0, 3.0, 3.0)
            if horizontal:
                crosses = (
                    rect.top() <= start.y() <= rect.bottom()
                    and max(start.x(), end.x()) >= rect.left()
                    and min(start.x(), end.x()) <= rect.right()
                )
            else:
                crosses = (
                    rect.left() <= start.x() <= rect.right()
                    and max(start.y(), end.y()) >= rect.top()
                    and min(start.y(), end.y()) <= rect.bottom()
                )
            if crosses:
                return False
    return True


def edge_label_position(
    points: Sequence[QPointF],
    label_size: tuple[float, float],
    obstacles: Sequence[QRectF],
    occupied: Sequence[QRectF],
) -> QPointF:
    """Place a label beside an edge segment without covering known shapes or labels."""
    width, height = label_size
    segments = [
        (hypot(end.x() - start.x(), end.y() - start.y()), start, end)
        for start, end in zip(points, points[1:], strict=False)
    ]
    segments.sort(key=lambda segment: segment[0], reverse=True)
    candidates: list[QPointF] = []
    for length, start, end in segments:
        if length < min(20.0, max(width, height) * 0.55):
            continue
        horizontal = abs(end.y() - start.y()) <= 0.01
        for fraction in (0.5, 0.34, 0.66):
            center_x = start.x() + (end.x() - start.x()) * fraction
            center_y = start.y() + (end.y() - start.y()) * fraction
            offsets = (
                ((0.0, -(height / 2.0 + 7.0)), (0.0, height / 2.0 + 7.0))
                if horizontal
                else ((-(width / 2.0 + 7.0), 0.0), (width / 2.0 + 7.0, 0.0))
            )
            for offset_x, offset_y in offsets:
                candidates.append(
                    QPointF(center_x + offset_x - width / 2.0, center_y + offset_y - height / 2.0)
                )
    for position in candidates:
        rect = QRectF(position.x(), position.y(), width, height).adjusted(-3.0, -2.0, 3.0, 2.0)
        if not any(rect.intersects(obstacle) for obstacle in obstacles) and not any(
            rect.intersects(other) for other in occupied
        ):
            return position
    if candidates:
        return candidates[0]
    anchor = points[len(points) // 2] if points else QPointF()
    return QPointF(anchor.x() + 8.0, anchor.y() - height - 4.0)


def readable_fit_scale(graph_width: float, viewport_width: float) -> float:
    """Prefer a readable initial zoom; larger graphs remain scrollable."""
    available = max(1.0, viewport_width - 48.0)
    fitted = available / max(1.0, graph_width)
    return min(1.0, max(0.75, fitted))
