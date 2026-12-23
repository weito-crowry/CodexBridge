from __future__ import annotations

from typing import Literal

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
