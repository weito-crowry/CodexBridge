from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import atan2, cos, hypot, pi, sin
from typing import Literal

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QPainterPath

WorkflowNodeShape = Literal[
    "rectangle",
    "rounded_rectangle",
    "diamond",
    "ellipse",
    "hexagon",
    "loop_start",
    "loop_end",
]

WORKFLOW_NODE_SHAPES: tuple[WorkflowNodeShape, ...] = (
    "rectangle",
    "rounded_rectangle",
    "diamond",
    "ellipse",
    "hexagon",
    "loop_start",
    "loop_end",
)
_LOOP_MODES = frozenset({"for", "while", "repeat-until"})
WorkflowPort = Literal["top", "bottom", "left", "right"]


@dataclass(frozen=True, slots=True)
class WorkflowEdgeGeometry:
    path: QPainterPath
    arrowhead: QPainterPath
    points: tuple[QPointF, ...]
    start: QPointF
    end: QPointF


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


def node_shape_path(
    shape: str,
    width: float,
    height: float,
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
    elif shape == "loop_start":
        cut_x = rect.width() * 0.22
        cut_y = rect.height() * 0.27
        path.moveTo(rect.left() + cut_x, rect.top())
        path.lineTo(rect.right() - cut_x, rect.top())
        path.lineTo(rect.right(), rect.top() + cut_y)
        path.lineTo(rect.right(), rect.bottom())
        path.lineTo(rect.left(), rect.bottom())
        path.lineTo(rect.left(), rect.top() + cut_y)
        path.closeSubpath()
    elif shape == "loop_end":
        cut_x = rect.width() * 0.22
        cut_y = rect.height() * 0.27
        path.moveTo(rect.left(), rect.top())
        path.lineTo(rect.right(), rect.top())
        path.lineTo(rect.right(), rect.bottom() - cut_y)
        path.lineTo(rect.right() - cut_x, rect.bottom())
        path.lineTo(rect.left() + cut_x, rect.bottom())
        path.lineTo(rect.left(), rect.bottom() - cut_y)
        path.closeSubpath()
    else:
        path.addRoundedRect(rect, 8.0, 8.0)
    return path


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
