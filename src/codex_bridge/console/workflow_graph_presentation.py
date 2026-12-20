from __future__ import annotations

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
