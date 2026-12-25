from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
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

WORKFLOW_CARDINAL_PORT_KEYS = frozenset({"north", "east", "south", "west"})
WORKFLOW_VERTEX_PORT_COUNTS = {
    "rectangle": 4,
    "diamond": 4,
    "hexagon": 6,
    "loop_start": 6,
    "loop_end": 6,
}


@dataclass(frozen=True, slots=True)
class WorkflowEdgeSelection:
    """Stable identity for one raw workflow edge, independent of its display geometry."""

    source: str
    target: str
    kind: str
    label: str
    occurrence: int

    @property
    def is_trunk(self) -> bool:
        return self.kind == "switch_trunk"

    @property
    def canonical_key(self) -> str:
        return canonical_workflow_edge_key(
            self.source, self.target, self.kind, self.label, self.occurrence
        )


def canonical_workflow_edge_key(
    source: str,
    target: str,
    kind: str,
    label: str,
    occurrence: int,
) -> str:
    """Encode a raw edge identity as its canonical compact JSON array string."""
    return json.dumps(
        [source, target, kind, label, occurrence],
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def parse_workflow_edge_key(value: object) -> WorkflowEdgeSelection | None:
    """Parse only canonical raw-edge identity strings."""
    if not isinstance(value, str):
        return None
    try:
        raw = json.loads(value)
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(raw, list)
        or len(raw) != 5
        or any(not isinstance(raw[index], str) for index in range(4))
        or not raw[0]
        or not raw[1]
        or not raw[2]
        or type(raw[4]) is not int
        or raw[4] < 0
    ):
        return None
    selection = WorkflowEdgeSelection(raw[0], raw[1], raw[2], raw[3], raw[4])
    return selection if selection.canonical_key == value else None


def is_standard_workflow_port_key(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if value in WORKFLOW_CARDINAL_PORT_KEYS:
        return True
    parts = value.split(":")
    if len(parts) != 3 or parts[0] != "vertex":
        return False
    shape, index_text = parts[1:]
    count = WORKFLOW_VERTEX_PORT_COUNTS.get(shape)
    if count is None or not index_text.isascii() or not index_text.isdigit():
        return False
    index = int(index_text)
    return str(index) == index_text and 0 <= index < count


def workflow_edge_selection_identities(
    edges: Sequence[tuple[str, str, str, str]],
) -> tuple[WorkflowEdgeSelection, ...]:
    """Assign occurrence numbers to identical raw edge tuples in graph order."""
    occurrences: dict[tuple[str, str, str, str], int] = {}
    identities: list[WorkflowEdgeSelection] = []
    for source, target, kind, label in edges:
        identity = (source, target, kind, label)
        occurrence = occurrences.get(identity, 0)
        occurrences[identity] = occurrence + 1
        identities.append(WorkflowEdgeSelection(source, target, kind, label, occurrence))
    return tuple(identities)
