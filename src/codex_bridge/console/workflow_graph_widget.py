from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any, cast

from PySide6.QtCore import QPoint, QPointF, QRectF, QSettings, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsEllipseItem,
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsSceneMouseEvent,
    QGraphicsSimpleTextItem,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr
from .workflow_graph_layout import (
    WorkflowLayoutSnapshot,
    workflow_layout_entry_for_display,
)
from .workflow_graph_navigation import (
    WorkflowGraphNavigationToolbar,
    WorkflowGraphNavigationView,
    union_workflow_graph_item_bounds,
)
from .workflow_graph_presentation import (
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
)

_MAX_NODES = 256
_MAX_EDGES = 1024
_MAX_VIRTUAL_NODES = 64
_MAX_EVENTS = 150
_MAX_EVENT_PAGE = 100
_MAX_EXECUTIONS_PER_NODE = 4096
_MAX_TOTAL_EXECUTIONS = 8192
_MAX_DETAIL_CHARS = 16_000
_MAX_INT = 2**63 - 1
_NODE_ID = re.compile(r"^/(?!/)[^\\?#\x00-\x1f\x7f]{1,2048}$")
_VIRTUAL_ID = re.compile(r"^@scope:/[^\\?#\x00-\x1f\x7f]{0,1024}:(?:entry|exit)$")
_OPAQUE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$", re.ASCII)
_VERSION = re.compile(r"^sha256:[0-9a-f]{64}$", re.ASCII)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_BEARER = re.compile(r"(?i)\bbearer\s+[^\s,;]+")
_SECRET = re.compile(r"(?i)\b(?:authorization|token|api[_-]?key|password|secret)\s*[:=]\s*\S+")
_CREDENTIAL_LIKE = re.compile(
    r"(?i)\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{12,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{12,}|"
    r"AKIA[0-9A-Z]{16})\b"
)
_WINDOWS_PATH = re.compile(r"(?i)(?:\b[A-Z]:[\\/]|\\\\)[^\r\n\"'<>|]+")
_FILE_URI = re.compile(r"(?i)\bfile:[/\\]{2,}[^\r\n\"'<>|]+")
_POSIX_PATH = re.compile(
    r"(?<![A-Za-z0-9])/(?:home|Users|private|tmp|var|etc|mnt|opt|root)/[^\s\"'<>|]+"
)

_WORKFLOW_STATUSES = frozenset(
    {
        "queued",
        "starting",
        "running",
        "succeeded",
        "failed",
        "failed_to_start",
        "needs_reconciliation",
        "unknown",
    }
)
_COVERAGE = frozenset({"complete", "partial", "unavailable", "unknown"})
_NODE_STATES = frozenset(
    {"not_started", "running", "succeeded", "failed", "unknown", "needs_reconciliation"}
)
_EVENT_TYPES = frozenset(
    {
        "task_started",
        "task_completed",
        "task_failed",
        "branch_selected",
        "scope_entered",
        "scope_exited",
        "iteration_started",
        "iteration_completed",
        "workflow_completed",
    }
)
_EDGE_KINDS = frozenset(
    {
        "sequence",
        "branch",
        "jump",
        "loop_body",
        "loop_repeat",
        "loop_exit",
        "scope_entry",
        "scope_exit",
        "scope_return",
        "fallthrough",
        "default",
    }
)
_OPERATIONS = frozenset(
    {
        "call",
        "do",
        "for",
        "set",
        "switch",
        "if",
        "while",
        "repeat-until",
        "parallel",
        "all",
        "any",
    }
)
_LOOP_MODES = frozenset({"for", "while", "repeat-until"})
_METADATA_ENUMS: dict[str, frozenset[str]] = {
    "operation": _OPERATIONS,
    "branch_class": frozenset({"continue", "exit", "jump"}),
    "failure_phase": frozenset({"input", "operation", "output", "export"}),
}
_METADATA_NUMBERS = frozenset({"iteration_ordinal", "case_index"})
_EVIDENCE_SOURCES = frozenset(
    {"node_events", "workflow_status", "worker_status", "dbos_status", "codex_job_ledger"}
)
_COVERAGE_REASON_KEYS = frozenset(
    {
        "journal_missing",
        "journal_unavailable",
        "journal_invalid",
        "journal_corrupt",
        "journal_schema_invalid",
        "journal_event_limit",
        "journal_busy",
        "journal_too_large",
        "journal_unsafe_path",
        "graph_invalid",
        "truncated",
        "workflow_not_confirmed",
        "evidence_conflict",
        "ledger_unavailable",
        "ledger_invalid",
        "run_integrity_invalid",
        "identity_invalid",
        "unknown",
    }
)
_EDGE_LABELS = {
    "sequence": "sequence",
    "branch": "branch",
    "jump": "jump",
    "loop_body": "loop body",
    "loop_repeat": "loop repeat",
    "loop_exit": "loop exit",
    "scope_entry": "scope entry",
    "scope_exit": "scope exit",
    "scope_return": "scope return",
    "fallthrough": "fallthrough",
    "default": "default",
}


def _safe_text(
    value: object, limit: int = 256, *, node_id: bool = False, scope: bool = False
) -> str:
    if not isinstance(value, str) or not value:
        return tr("Not available")
    if (
        _CONTROL.search(value)
        or _BEARER.search(value)
        or _SECRET.search(value)
        or _CREDENTIAL_LIKE.search(value)
    ):
        return tr("[redacted]")
    if _WINDOWS_PATH.search(value) or _FILE_URI.search(value) or _POSIX_PATH.search(value):
        return tr("[path hidden]")
    if "<" in value or ">" in value:
        return tr("[redacted]")
    if node_id:
        if not (_NODE_ID.fullmatch(value) or _VIRTUAL_ID.fullmatch(value)):
            return tr("Not available")
    elif scope and _NODE_ID.fullmatch(value):
        pass
    elif "/" in value or "\\" in value:
        return tr("[path hidden]")
    safe = " ".join(value.split())
    if len(safe) > limit:
        return safe[: max(0, limit - 1)] + "…"
    return safe


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _OPAQUE_ID.fullmatch(value) is not None


def _valid_node_id(value: object) -> bool:
    return isinstance(value, str) and (
        _NODE_ID.fullmatch(value) is not None or _VIRTUAL_ID.fullmatch(value) is not None
    )


def _short_node_id(value: str) -> str:
    safe = _safe_text(value, 2048, node_id=True)
    if safe == tr("Not available"):
        return safe
    leaf = safe.rsplit("/", 1)[-1].replace(":entry", " entry").replace(":exit", " exit")
    if len(leaf) > 28:
        leaf = leaf[:12] + "…" + leaf[-12:]
    return leaf


def _known_state(value: object) -> str | None:
    return value if isinstance(value, str) and value in _NODE_STATES else None


def _validate_snapshot(workflow_id: str, payload: object) -> dict[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    run_id = payload.get("run_id")
    snapshot_version = payload.get("snapshot_version")
    workflow_status = payload.get("workflow_status")
    coverage = payload.get("coverage")
    if (
        type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 1
        or payload.get("workflow_id") != workflow_id
        or not _valid_id(workflow_id)
        or not _valid_id(run_id)
        or not isinstance(snapshot_version, str)
        or _VERSION.fullmatch(snapshot_version) is None
        or not isinstance(workflow_status, str)
        or workflow_status not in _WORKFLOW_STATUSES
        or not isinstance(coverage, str)
        or coverage not in _COVERAGE
        or type(payload.get("latest_event_id")) is not int
        or not 0 <= cast(int, payload.get("latest_event_id")) <= _MAX_INT
        or type(payload.get("truncated")) is not bool
        or not isinstance(payload.get("nodes"), list)
        or not isinstance(payload.get("edges"), list)
    ):
        return None
    reason = payload.get("coverage_reason")
    if reason is not None and (not isinstance(reason, str) or reason not in _COVERAGE_REASON_KEYS):
        return None
    counts = payload.get("counts")
    if not isinstance(counts, Mapping) or any(
        key not in counts or type(counts[key]) is not int or counts[key] < 0
        for key in ("nodes", "edges", "executions")
    ):
        return None

    nodes: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    execution_total = 0
    for raw in payload["nodes"]:
        if not isinstance(raw, Mapping):
            return None
        node_id = raw.get("node_id")
        operation = raw.get("operation")
        parent_scope = raw.get("parent_scope")
        loop_mode = raw.get("loop_mode")
        child_scope = raw.get("child_scope")
        task_name = raw.get("task_name")
        definition_display_name = raw.get("definition_display_name")
        order = raw.get("order")
        executions = raw.get("executions")
        if (
            not _valid_node_id(node_id)
            or cast(str, node_id).startswith("@scope:")
            or node_id in seen_nodes
            or not isinstance(operation, str)
            or not re.fullmatch(r"[\w.-]{1,64}", operation, re.UNICODE)
            or (
                loop_mode is not None
                and (not isinstance(loop_mode, str) or loop_mode not in _LOOP_MODES)
            )
            or (
                child_scope is not None
                and (
                    not _valid_node_id(child_scope) or cast(str, child_scope).startswith("@scope:")
                )
            )
            or not isinstance(parent_scope, str)
            or len(parent_scope) > 1024
            or _CONTROL.search(parent_scope)
            or type(order) is not int
            or not 0 <= order <= _MAX_INT
            or ("task_name" in raw and type(task_name) is not str)
            or ("definition_display_name" in raw and type(definition_display_name) is not str)
            or _known_state(raw.get("state")) is None
            or type(raw.get("completion_observed")) is not bool
            or not isinstance(executions, list)
            or len(executions) > _MAX_EXECUTIONS_PER_NODE
        ):
            return None
        seen_nodes.add(cast(str, node_id))
        state = _known_state(raw.get("state"))
        completion_observed = raw.get("completion_observed")
        clean_executions: list[dict[str, Any]] = []
        for execution in executions:
            if not isinstance(execution, Mapping):
                return None
            if (
                not isinstance(execution.get("execution_id"), str)
                or not execution.get("execution_id")
                or len(cast(str, execution.get("execution_id"))) > 512
                or not isinstance(execution.get("task_identity"), str)
                or len(cast(str, execution.get("task_identity"))) > 2048
                or _known_state(execution.get("state")) is None
                or type(execution.get("completion_observed")) is not bool
                or type(execution.get("observation_complete")) is not bool
                or type(execution.get("evidence_conflict")) is not bool
                or "started_at" not in execution
                or "completed_at" not in execution
                or not isinstance(execution.get("evidence_sources"), list)
                or any(
                    not isinstance(item, str) or item not in _EVIDENCE_SOURCES
                    for item in execution["evidence_sources"]
                )
            ):
                return None
            for time_key in ("started_at", "completed_at"):
                time_value = execution.get(time_key)
                if time_value is not None and (
                    not isinstance(time_value, str)
                    or len(time_value) > 128
                    or _CONTROL.search(time_value)
                ):
                    return None
            for identifier_key in ("job_id", "thread_id", "turn_id"):
                identifier = execution.get(identifier_key)
                if identifier is not None and (
                    not isinstance(identifier, str) or not identifier or len(identifier) > 512
                ):
                    return None
            clean_execution: dict[str, Any] = {
                "execution_id": execution.get("execution_id"),
                "task_identity": execution.get("task_identity"),
                "state": execution.get("state"),
                "started_at": execution.get("started_at"),
                "completed_at": execution.get("completed_at"),
                "completion_observed": execution.get("completion_observed"),
                "observation_complete": execution.get("observation_complete"),
                "evidence_sources": list(execution["evidence_sources"]),
                "evidence_conflict": execution.get("evidence_conflict"),
            }
            for identifier_key in ("job_id", "thread_id", "turn_id"):
                if identifier_key in execution:
                    clean_execution[identifier_key] = execution[identifier_key]
            clean_executions.append(clean_execution)
        node = {
            "node_id": node_id,
            "operation": operation,
            "parent_scope": parent_scope,
            "order": order,
            "state": state,
            "completion_observed": completion_observed,
            "executions": clean_executions,
        }
        if loop_mode is not None:
            node["loop_mode"] = loop_mode
        if child_scope is not None:
            node["child_scope"] = child_scope
        if task_name is not None:
            node["task_name"] = task_name
        if definition_display_name is not None:
            node["definition_display_name"] = definition_display_name
        nodes.append(node)
        execution_total += len(clean_executions)
        if execution_total > _MAX_TOTAL_EXECUTIONS:
            return None

    edges: list[dict[str, str]] = []
    for raw in payload["edges"]:
        if not isinstance(raw, Mapping):
            return None
        source = raw.get("source")
        target = raw.get("target")
        kind = raw.get("kind")
        label = raw.get("label")
        if (
            not isinstance(source, str)
            or not _valid_node_id(source)
            or not isinstance(target, str)
            or not _valid_node_id(target)
            or not isinstance(kind, str)
            or (
                label is not None
                and (not isinstance(label, str) or len(label) > 512 or _CONTROL.search(label))
            )
        ):
            return None
        if (
            kind not in _EDGE_KINDS
            or (source not in seen_nodes and _VIRTUAL_ID.fullmatch(source) is None)
            or (target not in seen_nodes and _VIRTUAL_ID.fullmatch(target) is None)
        ):
            return None
        edge = {"source": source, "target": target, "kind": kind}
        if isinstance(label, str) and label:
            edge["label"] = _safe_text(label, 160)
        edges.append(edge)
    return {
        "schema_version": 1,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "workflow_status": workflow_status,
        "coverage": coverage,
        "coverage_reason": reason,
        "latest_event_id": cast(int, payload.get("latest_event_id")),
        "snapshot_version": snapshot_version,
        "truncated": cast(bool, payload.get("truncated")),
        "counts": {key: counts[key] for key in ("nodes", "edges", "executions")},
        "nodes": nodes,
        "edges": edges,
    }


def _metadata_text(metadata: object) -> str:
    if not isinstance(metadata, Mapping):
        return ""
    parts: list[str] = []
    for key in sorted(key for key in metadata if isinstance(key, str)):
        value = metadata[key]
        if key in _METADATA_ENUMS and isinstance(value, str) and value in _METADATA_ENUMS[key]:
            parts.append(f"{key}={value}")
        elif key in _METADATA_NUMBERS and type(value) is int and 0 <= value <= 1_000_000:
            parts.append(f"{key}={value}")
    return ", ".join(parts)


def _yes_no(value: object) -> str:
    return tr("Yes") if value is True else tr("No")


class _WorkflowNodeItem(QGraphicsObject):
    def __init__(
        self,
        node: Mapping[str, Any],
        activate: Any,
        *,
        expanded: bool | None = None,
        toggle: Any = None,
        display_id: str | None = None,
        display_shape: WorkflowNodeShape | None = None,
        flow_direction: WorkflowFlowDirection = "top_to_bottom",
    ) -> None:
        super().__init__()
        self.node_id = cast(str, node["node_id"])
        self.operation = cast(str, node["operation"])
        self.task_name = cast(str | None, node.get("task_name"))
        self.definition_display_name = cast(str | None, node.get("definition_display_name"))
        self.loop_mode = self._loop_mode(node)
        self.visual_shape: WorkflowNodeShape = display_shape or default_node_shape(
            self.operation, loop_mode=self.loop_mode
        )
        self._flow_direction = flow_direction
        self.is_loop_end = self.visual_shape == "loop_end"
        self._width, self._height = workflow_graph_layout_node_size(
            *self._dimensions(self.visual_shape)
        )
        self.state = cast(str, node["state"])
        self.display_state_override: str | None = None
        self.observation_state: str | None = None
        self.child_count: int | None = None
        self.child_summary = ""
        self.debug_breakpoint = False
        self.debug_paused = False
        self._edge_endpoint_highlight = False
        self._activate = activate
        self._toggle = toggle
        self._toggle_rect = QRectF(self._width - 28.0, self._height - 25.0, 22.0, 20.0)
        self._toggle_text: str | None = None
        if expanded is not None:
            self._toggle_text = "−" if expanded else "+"
        self.setData(0, display_id or self.node_id)
        self.setData(1, self.node_id)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setToolTip(self._tooltip())

    @staticmethod
    def _loop_mode(node: Mapping[str, Any]) -> str | None:
        mode = node.get("loop_mode")
        if isinstance(mode, str) and mode in {"for", "while", "repeat-until"}:
            return mode
        operation = node.get("operation")
        return cast(str, operation) if operation in {"for", "while", "repeat-until"} else None

    @staticmethod
    def _dimensions(shape: str) -> tuple[float, float]:
        return {
            "diamond": (280.0, 104.0),
            "ellipse": (240.0, 86.0),
            "loop_start": (252.0, 88.0),
            "loop_end": (252.0, 88.0),
            "hexagon": (264.0, 88.0),
        }.get(shape, (220.0, 76.0))

    def boundingRect(self) -> QRectF:
        return QRectF(0.0, 0.0, self._width, self._height)

    def shape(self) -> QPainterPath:
        return node_shape_path(self.visual_shape, self._width, self._height, self._flow_direction)

    def paint(self, painter: QPainter, _option: object, _widget: QWidget | None = None) -> None:
        palette = QApplication.palette()
        dark = palette.color(QPalette.ColorRole.Window).lightness() < 128
        fills = {
            "succeeded": ("#14532d" if dark else "#dcfce7"),
            "failed": ("#7f1d1d" if dark else "#fee2e2"),
            "running": ("#1e3a8a" if dark else "#dbeafe"),
            "not_started": ("#374151" if dark else "#f3f4f6"),
            "unknown": ("#78350f" if dark else "#fef3c7"),
            "needs_reconciliation": ("#701a75" if dark else "#fae8ff"),
        }
        observation_fills = {
            "unknown": ("#4b5563" if dark else "#e5e7eb"),
            "observed_started": ("#1e40af" if dark else "#dbeafe"),
            "observed_completed": ("#166534" if dark else "#dcfce7"),
            "observed_failed": ("#991b1b" if dark else "#fee2e2"),
            "observed_controlled": ("#6b21a8" if dark else "#f3e8ff"),
            "mixed": ("#92400e" if dark else "#ffedd5"),
        }
        display_state = self.display_state_override or self.state
        fill = QColor(
            observation_fills[self.observation_state]
            if self.display_state_override is None and self.observation_state in observation_fills
            else fills.get(display_state, fills["unknown"])
        )
        outline = (
            QColor("#d97706")
            if self.debug_paused
            else palette.color(QPalette.ColorRole.Highlight)
            if self.isSelected() or self._edge_endpoint_highlight
            else palette.color(QPalette.ColorRole.Mid)
        )
        outline_width = (
            3.0
            if self.debug_paused
            else 2.0
            if self.isSelected() or self._edge_endpoint_highlight
            else 1.0
        )
        text_color = QColor("#ffffff") if dark else palette.color(QPalette.ColorRole.Text)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(outline, outline_width))
        painter.setBrush(QBrush(fill))
        painter.drawPath(self.shape())
        painter.setPen(text_color)
        content = node_content_rect(self.visual_shape, self._width, self._height)
        if self._toggle_text is not None:
            content.setRight(min(content.right(), self._width - 32.0))
        operation_label = tr("Loop end") if self.is_loop_end else self.loop_mode or self.operation
        alias = workflow_node_display_label(self.definition_display_name, "")
        title = _safe_text(alias or _short_node_id(self.node_id), 2048)
        heading = (
            f"{title} · {_safe_text(operation_label, 32)}"
            if alias
            else (f"{_safe_text(operation_label, 32)} · {title}")
        )
        heading = QFontMetricsF(painter.font()).elidedText(
            heading, Qt.TextElideMode.ElideRight, max(30.0, content.width())
        )
        state = (
            f"{tr('Observed state')}: {tr(self.observation_state)}"
            if self.observation_state in observation_fills
            else f"{tr('State')}: {display_state}"
        )
        show_child_count = self.child_count is not None and not self.is_loop_end
        row_height = content.height() / (3.0 if show_child_count else 2.0)
        painter.drawText(
            QRectF(content.left(), content.top(), content.width(), row_height),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            heading,
        )
        painter.drawText(
            QRectF(content.left(), content.top() + row_height, content.width(), row_height),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            state,
        )
        if show_child_count and self.child_count is not None:
            summary = f"{tr('{p0} child tasks', p0=self.child_count)} · {self.child_summary}"
            painter.drawText(
                QRectF(
                    content.left(),
                    content.top() + row_height * 2.0,
                    content.width(),
                    row_height,
                ),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                summary,
            )
        if self._toggle_text is not None:
            painter.drawText(
                self._toggle_rect,
                int(Qt.AlignmentFlag.AlignCenter),
                self._toggle_text,
            )
        if self.debug_breakpoint or self.debug_paused:
            marker = QRectF(self._width - 19.0, 4.0, 12.0, 12.0)
            painter.setPen(QPen(QColor("#ffffff"), 1.0))
            painter.setBrush(QBrush(QColor("#d97706" if self.debug_paused else "#dc2626")))
            painter.drawEllipse(marker)

    def set_edge_endpoint_highlight(self, enabled: bool) -> None:
        if self._edge_endpoint_highlight != enabled:
            self._edge_endpoint_highlight = enabled
            self.update()

    def update_node(self, node: Mapping[str, Any]) -> None:
        self.operation = cast(str, node["operation"])
        self.task_name = cast(str | None, node.get("task_name"))
        self.definition_display_name = cast(str | None, node.get("definition_display_name"))
        self.loop_mode = self._loop_mode(node)
        self.state = cast(str, node["state"])
        self.setToolTip(self._tooltip())
        self.update()

    def set_loop_summary(self, child_count: int, summary: str, aggregate_state: str) -> None:
        self.child_count = child_count
        self.child_summary = summary
        self.display_state_override = aggregate_state
        self.setToolTip(self._tooltip())
        self.update()

    def set_expanded(self, expanded: bool) -> None:
        self._toggle_text = "−" if expanded else "+"
        self.update()

    def set_observation_state(self, state: str | None) -> None:
        self.observation_state = state
        self.setToolTip(self._tooltip())
        self.update()

    def set_debug_markers(self, breakpoint: bool, paused: bool) -> None:
        if self.debug_breakpoint == breakpoint and self.debug_paused == paused:
            return
        self.debug_breakpoint = breakpoint
        self.debug_paused = paused
        self.setToolTip(self._tooltip())
        self.update()

    def _tooltip(self) -> str:
        text = (
            f"{_safe_text(self.operation, 64)} · "
            f"{_safe_text(self.node_id, 2048, node_id=True)} · "
            f"{tr(self.observation_state) if self.observation_state else self.state}"
        )
        if self.task_name is not None:
            text += f"\n{tr('Internal task name')}: {_safe_text(self.task_name, 256)}"
        if self.debug_breakpoint:
            text += f"\n{tr('Breakpoint configured')}"
        if self.debug_paused:
            text += f"\n{tr('Paused at this node')}"
        if self.definition_display_name is not None and self.definition_display_name.strip():
            text += f"\n{tr('Display name')}: {_safe_text(self.definition_display_name, 2048)}"
        if self.child_count is not None:
            text += f" · {tr('{p0} child tasks', p0=self.child_count)} · {self.child_summary}"
        if self.loop_mode is not None and self.child_count is not None:
            meaning = {
                "for": tr("For iteration loop"),
                "while": tr("While condition checked before body"),
                "repeat-until": tr("Until condition checked after body; true exits"),
            }[self.loop_mode]
            text += f" · {meaning}"
        return text

    def mousePressEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        if self._toggle is not None and self._toggle_rect.contains(event.pos()):
            self._toggle(self.node_id)
            event.accept()
            return
        self._activate(self.node_id)
        super().mousePressEvent(event)


class _WorkflowGraphView(WorkflowGraphNavigationView):
    def __init__(
        self,
        scene: QGraphicsScene,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(scene, parent, minimum_zoom=0.25, maximum_zoom=3.5)
        self._owner: WorkflowExecutionGraphWidget | None = None
        self.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    def fit_graph(self) -> None:
        owner = self._owner
        scene = self.scene()
        if owner is None or scene is None:
            return
        bounds = scene.sceneRect()
        if bounds.isEmpty():
            return
        viewport_width = max(self.viewport().width(), self.width(), 640)
        viewport_height = max(self.viewport().height(), self.height(), 480)
        scale = readable_fit_scale(bounds.width(), float(viewport_width))
        self.reset_transform_to(scale, user_adjusted=False)
        visible_height = viewport_height / scale
        center_y = (
            bounds.center().y()
            if bounds.height() <= visible_height
            else bounds.top() + visible_height / 2.0
        )
        self.centerOn(bounds.center().x(), center_y)

    def handle_selection_click(self, position: QPoint) -> None:
        owner = self._owner
        if owner is None or owner._node_hit_at(position):
            return
        selection = owner._edge_selection_at(position)
        if selection is not None:
            owner.select_edge(selection)
        else:
            owner.select_node(None)

    def selection_bounds(self) -> QRectF | None:
        owner = self._owner
        if owner is None:
            return None
        selection = owner._selected_edge
        if selection is not None:
            return union_workflow_graph_item_bounds(
                item for item in owner.graph_scene.items() if item.data(8) == selection
            )
        selected_id = owner._selected_node_id
        if selected_id is None:
            return None
        item = (
            owner._node_items.get(selected_id)
            or owner._loop_end_items.get(selected_id)
            or owner._virtual_node_items.get(selected_id)
        )
        return union_workflow_graph_item_bounds((item,)) if item is not None else None

    def clear_selected_edge(self) -> bool:
        owner = self._owner
        return owner.select_edge(None) if owner is not None else False


class WorkflowExecutionGraphWidget(QWidget):
    """Bounded, read-only projection of one Workflow task snapshot."""

    node_selected = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        navigation_settings: QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self._workflow_id: str | None = None
        self._run_id: str | None = None
        self._snapshot_version: str | None = None
        self._snapshot: dict[str, Any] | None = None
        self._layout_identity: tuple[str, int] | None = None
        self._layout_baseline: WorkflowLayoutSnapshot | None = None
        self._flow_direction_definition_id: str | None = None
        self._flow_direction: WorkflowFlowDirection = "top_to_bottom"
        self._structure: (
            tuple[
                tuple[tuple[str, str, int, str, str | None, str | None], ...],
                tuple[tuple[str, str, str, str | None], ...],
            ]
            | None
        ) = None
        self._node_records: dict[str, dict[str, Any]] = {}
        self._node_items: dict[str, _WorkflowNodeItem] = {}
        self._loop_end_items: dict[str, _WorkflowNodeItem] = {}
        self._expanded_loop_ids: set[str] = set()
        self._loop_scope_by_node: dict[str, str] = {}
        self._loop_metadata_limit = 0
        self._loop_display_limit = 0
        self._collapsed_node_count = 0
        self._collapsed_edge_count = 0
        self._edge_items: list[QGraphicsPathItem] = []
        self._virtual_node_items: dict[str, QGraphicsEllipseItem] = {}
        self._scope_labels: list[QGraphicsSimpleTextItem] = []
        self._selected_node_id: str | None = None
        self._selected_edge: WorkflowEdgeSelection | None = None
        self._events: OrderedDict[int, str] = OrderedDict()
        self._event_cursor = 0
        self._event_latest = 0
        self._older_event_count = 0
        self._event_truncated = False
        self._graph_truncated = False
        self._omitted_graph_count = 0
        self._has_more = False
        self._pending_initial_center_node_id: str | None = None
        self._observation_states: dict[str, str] = {}
        self._debug_breakpoint_pointers: frozenset[str] = frozenset()
        self._debug_paused_node_pointer: str | None = None
        self._compact_view = False

        layout = QVBoxLayout(self)
        self._layout = layout
        self._default_layout_margins = layout.contentsMargins()
        self.metadata_label = QLabel(tr("Select a workflow to view its execution graph."), self)
        self.metadata_label.setWordWrap(True)
        self.graph_status_label = QLabel("", self)
        self.graph_status_label.setWordWrap(True)
        layout.addWidget(self.metadata_label)
        layout.addWidget(self.graph_status_label)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.graph_scene = QGraphicsScene(self)
        self.graph_view = _WorkflowGraphView(self.graph_scene, splitter)
        self.graph_view._owner = self
        self.graph_navigation_toolbar = WorkflowGraphNavigationToolbar(
            self.graph_view,
            self,
            settings=navigation_settings,
            show_snap_control=False,
        )
        layout.addWidget(self.graph_navigation_toolbar)
        self.graph_view.setMinimumWidth(360)
        splitter.addWidget(self.graph_view)

        details = QWidget(splitter)
        self.details_panel = details
        details_layout = QVBoxLayout(details)
        details_layout.setContentsMargins(4, 0, 0, 0)
        details_layout.addWidget(QLabel(tr("Workflow graph nodes"), details))
        self.node_list = QListWidget(details)
        self.node_list.currentItemChanged.connect(self._node_selection_changed)
        details_layout.addWidget(self.node_list, 1)
        details_layout.addWidget(QLabel(tr("Workflow graph node details"), details))
        self.detail_view = QPlainTextEdit(details)
        self.detail_view.setReadOnly(True)
        self.detail_view.setMaximumHeight(230)
        details_layout.addWidget(self.detail_view)
        details_layout.addWidget(QLabel(tr("Workflow graph event history"), details))
        self.event_list = QListWidget(details)
        self.event_list.setMaximumHeight(180)
        details_layout.addWidget(self.event_list)
        splitter.addWidget(details)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

    def set_compact_view(self, compact: bool) -> None:
        """Hide the legacy detail column when the v2 execution pane owns details."""
        self._compact_view = compact
        margins = self._default_layout_margins
        if compact:
            self._layout.setContentsMargins(margins.left(), 4, margins.right(), 4)
        else:
            self._layout.setContentsMargins(
                margins.left(), margins.top(), margins.right(), margins.bottom()
            )
        self.graph_view.setMinimumWidth(220 if compact else 360)
        self.details_panel.setVisible(not compact)
        self.metadata_label.setVisible(not compact)
        self.graph_status_label.setVisible(not compact)

    def set_observation_states(self, states: Mapping[str, str]) -> None:
        self._observation_states = {
            node_id: state
            for node_id, state in states.items()
            if _valid_node_id(node_id)
            and state
            in {
                "unknown",
                "observed_started",
                "observed_completed",
                "observed_failed",
                "observed_controlled",
                "mixed",
            }
        }
        for node_id, item in self._node_items.items():
            item.set_observation_state(self._observation_states.get(node_id))
        self._update_loop_summaries(self._node_records)

    def set_debug_markers(self, breakpoint_pointers: object, paused_node_pointer: object) -> None:
        if isinstance(breakpoint_pointers, (tuple, list, set, frozenset)):
            self._debug_breakpoint_pointers = frozenset(
                value
                for value in breakpoint_pointers
                if isinstance(value, str) and _valid_node_id(value)
            )
        else:
            self._debug_breakpoint_pointers = frozenset()
        self._debug_paused_node_pointer = (
            paused_node_pointer
            if isinstance(paused_node_pointer, str) and _valid_node_id(paused_node_pointer)
            else None
        )
        self._apply_debug_markers()

    def _apply_debug_markers(self) -> None:
        for node_id, item in self._node_items.items():
            item.set_debug_markers(
                node_id in self._debug_breakpoint_pointers,
                node_id == self._debug_paused_node_pointer,
            )

    def set_layout_baseline(
        self,
        identity: tuple[str, int] | None,
        baseline: WorkflowLayoutSnapshot | None,
    ) -> None:
        if identity is not None and (
            not identity[0] or type(identity[1]) is not int or identity[1] < 1
        ):
            identity, baseline = None, None
        if identity == self._layout_identity and baseline == self._layout_baseline:
            return
        identity_changed = identity != self._layout_identity
        selected_node = self._selected_node_id
        selected_edge = self._selected_edge
        self._layout_identity = identity
        self._layout_baseline = baseline
        if identity_changed:
            self.set_layout_status(None)
        if self._snapshot is None:
            return
        self._rebuild_graph(self._snapshot, preserve_view=True)
        self._selected_node_id = selected_node if selected_node in self._node_items else None
        self._selected_edge = (
            selected_edge
            if selected_edge is not None and self._edge_selection_is_visible(selected_edge)
            else None
        )
        if self._selected_edge is not None:
            self._selected_node_id = None
        for node_id, item in self._node_items.items():
            item.setSelected(node_id == self._selected_node_id)
        self._sync_node_list()
        self._render_selected_node()
        if self._selected_edge is not None:
            self._render_edge_selection()
        self.graph_view.refresh_selection_availability()

    def set_layout_status(self, message: str | None) -> None:
        self.graph_status_label.setText(message or "")

    def set_flow_direction_for_definition(
        self, definition_id: str | None, flow_direction: str
    ) -> None:
        if flow_direction not in {
            "top_to_bottom",
            "left_to_right",
            "right_to_left",
            "bottom_to_top",
        }:
            return
        next_direction = cast(WorkflowFlowDirection, flow_direction)
        if definition_id is None:
            next_direction = "top_to_bottom"
        changed = (
            definition_id != self._flow_direction_definition_id
            or next_direction != self._flow_direction
        )
        self._flow_direction_definition_id = definition_id
        self._flow_direction = next_direction
        if changed and self._snapshot is not None:
            selected_node = self._selected_node_id
            selected_edge = self._selected_edge
            self._rebuild_graph(self._snapshot, preserve_view=True)
            self._selected_node_id = selected_node if selected_node in self._node_items else None
            self._selected_edge = (
                selected_edge
                if selected_edge is not None and self._edge_selection_is_visible(selected_edge)
                else None
            )
            if self._selected_edge is not None:
                self._selected_node_id = None
            for node_id, item in self._node_items.items():
                item.setSelected(node_id == self._selected_node_id)
            self._sync_node_list()
            self._render_selected_node()
            if self._selected_edge is not None:
                self._render_edge_selection()

    def _loop_summary_values(
        self,
        node_id: str,
        scope: str,
        records: Mapping[str, dict[str, Any]],
    ) -> tuple[int, str, str]:
        children = [
            node
            for node in records.values()
            if cast(str, node["parent_scope"]) == scope
            or cast(str, node["parent_scope"]).startswith(scope + "/")
        ]
        direct_count = sum(cast(str, node["parent_scope"]) == scope for node in children)
        owner = records.get(node_id)
        if owner is None:
            return direct_count, tr("No observed child state"), "unknown"
        states: dict[str, int] = {}
        observations: list[str] = []
        for node in children:
            state = cast(str, node["state"])
            states[state] = states.get(state, 0) + 1
            observed = self._observation_states.get(cast(str, node["node_id"]))
            if observed is not None:
                observations.append(observed)
        summary = " · ".join(f"{count} {state}" for state, count in sorted(states.items()))
        if not summary:
            summary = tr("No observed child state")
        all_states = [cast(str, owner["state"]), *(cast(str, node["state"]) for node in children)]
        if "failed" in all_states or "observed_failed" in observations:
            aggregate = "failed"
        elif "running" in all_states or "observed_started" in observations:
            aggregate = "running"
        elif "needs_reconciliation" in all_states or "mixed" in observations:
            aggregate = "needs_reconciliation"
        elif any(state in {"unknown", "not_started"} for state in all_states) or any(
            state == "unknown" for state in observations
        ):
            aggregate = "unknown"
        elif cast(bool, owner["completion_observed"]) and all(
            node["state"] == "succeeded" and node["completion_observed"] is True
            for node in children
        ):
            aggregate = "succeeded"
        else:
            aggregate = "unknown"
        return direct_count, summary, aggregate

    def _update_loop_summaries(self, records: Mapping[str, dict[str, Any]]) -> None:
        for node_id, scope in self._loop_scope_by_node.items():
            child_count, summary, aggregate = self._loop_summary_values(node_id, scope, records)
            for item in (self._node_items.get(node_id), self._loop_end_items.get(node_id)):
                if item is not None:
                    item.set_loop_summary(child_count, summary, aggregate)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        node_id = self._pending_initial_center_node_id
        self._pending_initial_center_node_id = None
        if node_id is not None:
            self._fit_initial_view()

    @property
    def node_items(self) -> dict[str, _WorkflowNodeItem]:
        return self._node_items

    @property
    def edge_items(self) -> list[QGraphicsPathItem]:
        return self._edge_items

    @property
    def virtual_node_items(self) -> dict[str, QGraphicsEllipseItem]:
        return self._virtual_node_items

    @property
    def selected_node_id(self) -> str | None:
        return self._selected_node_id

    def _node_hit_at(self, position: QPoint) -> bool:
        point = self.graph_view.mapToScene(position)
        node_ids = set(self._node_items) | set(self._loop_end_items) | set(self._virtual_node_items)
        for item in self.graph_scene.items(point):
            current: QGraphicsItem | None = item
            while current is not None:
                if isinstance(current, _WorkflowNodeItem) or current.data(0) in node_ids:
                    return True
                current = current.parentItem()
        return False

    def _edge_selection_at(self, position: QPoint) -> WorkflowEdgeSelection | None:
        trunks = [
            item
            for item in self.graph_scene.items()
            if isinstance(item, QGraphicsPathItem)
            and isinstance(item.data(8), WorkflowEdgeSelection)
            and item.data(8).is_trunk
        ]
        return workflow_edge_selection_at(self.graph_view, position, self._edge_items, trunks)

    def select_edge(self, selection: WorkflowEdgeSelection | None) -> bool:
        if selection is None:
            if self._selected_edge is None:
                return False
            self._selected_edge = None
            self._apply_edge_selection()
            self._render_selected_node()
            return True
        if not any(
            item.data(8) == selection
            for item in self.graph_scene.items()
            if isinstance(item, QGraphicsPathItem)
        ):
            return False
        self._selected_node_id = None
        for item in (
            *self._node_items.values(),
            *self._loop_end_items.values(),
            *self._virtual_node_items.values(),
        ):
            item.setSelected(False)
        previous_signals_blocked = self.node_list.blockSignals(True)
        try:
            self.node_list.setCurrentRow(-1)
        finally:
            self.node_list.blockSignals(previous_signals_blocked)
        self._selected_edge = selection
        self._render_edge_selection()
        self.graph_view.refresh_selection_availability()
        self.graph_view.setFocus(Qt.FocusReason.MouseFocusReason)
        return True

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

    def _edge_selection_is_visible(self, selection: WorkflowEdgeSelection) -> bool:
        return any(
            item.data(8) == selection
            for item in self.graph_scene.items()
            if isinstance(item, QGraphicsPathItem)
        )

    def _edge_endpoint_label(self, node_id: str) -> str:
        node = self._node_records.get(node_id)
        if node is not None:
            display_name = workflow_node_display_label(
                node.get("definition_display_name"),
                cast(str, node.get("task_name") or _short_node_id(node_id)),
            )
            return f"{_safe_text(display_name, 256)} ({_safe_text(node_id, 2048, node_id=True)})"
        if node_id.startswith("@scope:") and node_id.endswith(":entry"):
            name = tr("Entry")
        elif node_id.startswith("@scope:") and node_id.endswith(":exit"):
            name = tr("Exit")
        else:
            name = _short_node_id(node_id)
        return f"{_safe_text(name, 256)} ({_safe_text(node_id, 2048, node_id=True)})"

    def _render_edge_selection(self) -> None:
        selection = self._selected_edge
        if selection is None:
            return
        self._apply_edge_selection()
        if selection.is_trunk:
            self.detail_view.setPlainText(
                "\n".join(
                    [
                        f"{tr('Edge type')}: {tr('Switch common output')}",
                        f"{tr('Connection source')}: {self._edge_endpoint_label(selection.source)}",
                        f"{tr('Switch branches')}:",
                        *[
                            f"- {self._edge_endpoint_label(cast(str, item.data(2)))} · "
                            f"{tr('Condition')}: {tr('Not available')} · "
                            f"{tr('Raw label')}: {item.data(3) or tr('Not available')}"
                            for item in sorted(
                                (
                                    edge_item
                                    for edge_item in self._edge_items
                                    if edge_item.data(1) == selection.source
                                    and edge_item.data(0) in {"branch", "fallthrough"}
                                ),
                                key=lambda edge_item: cast(int, edge_item.data(7)),
                            )
                        ],
                    ]
                )[:_MAX_DETAIL_CHARS]
            )
            return
        parts = [
            f"{tr('Edge type')}: {tr(selection.kind.replace('_', ' '))}",
            f"{tr('Connection source')}: {self._edge_endpoint_label(selection.source)}",
            f"{tr('Connection target')}: {self._edge_endpoint_label(selection.target)}",
            f"{tr('Condition')}: {tr('Not available')}",
            f"{tr('Raw label')}: {selection.label or tr('Not available')}",
        ]
        self.detail_view.setPlainText("\n".join(parts)[:_MAX_DETAIL_CHARS])

    @property
    def event_cursor(self) -> int:
        return self._event_cursor

    @property
    def older_event_count(self) -> int:
        return self._older_event_count

    @property
    def omitted_graph_count(self) -> int:
        return self._omitted_graph_count

    @property
    def has_more_events(self) -> bool:
        return self._has_more

    @property
    def snapshot_identity(self) -> tuple[str, str, str] | None:
        if self._workflow_id is None or self._run_id is None or self._snapshot_version is None:
            return None
        return (self._workflow_id, self._run_id, self._snapshot_version)

    def set_snapshot(self, workflow_id: str, payload: object) -> bool:
        normalized = _validate_snapshot(workflow_id, payload)
        if normalized is None:
            self.set_error("Workflow graph response was invalid.")
            return False
        next_workflow = normalized["workflow_id"]
        next_run = normalized["run_id"]
        next_version = normalized["snapshot_version"]
        identity = (next_workflow, next_run, next_version)
        previous = self.snapshot_identity
        if identity == previous:
            self._snapshot = normalized
            self._update_metadata()
            return True

        different_run = self._workflow_id != next_workflow or self._run_id != next_run
        if different_run:
            self._reset_events()
            self._selected_node_id = None
            self._selected_edge = None
        selected_edge = self._selected_edge
        selected = self._selected_node_id
        records = {cast(str, node["node_id"]): node for node in normalized["nodes"]}
        structure = self._make_structure(normalized)
        same_structure = not different_run and self._structure == structure
        old_transform = self.graph_view.transform()
        old_horizontal = self.graph_view.horizontalScrollBar().value()
        old_vertical = self.graph_view.verticalScrollBar().value()
        if same_structure:
            for node_id, item in self._node_items.items():
                item.update_node(records[node_id])
                item.set_observation_state(self._observation_states.get(node_id))
        else:
            self._rebuild_graph(
                normalized,
                preserve_view=not different_run and self.graph_view._user_adjusted_view,
            )
        self._workflow_id = next_workflow
        self._run_id = next_run
        self._snapshot_version = next_version
        self._snapshot = normalized
        self._node_records = records
        self._structure = structure
        self._update_loop_summaries(records)
        self._graph_truncated = normalized["truncated"]
        self._update_omitted_graph_count(normalized)
        self._selected_node_id = selected if selected in self._node_items else None
        if selected_edge is not None and self._edge_selection_is_visible(selected_edge):
            self._selected_edge = selected_edge
            self._selected_node_id = None
        else:
            self._selected_edge = None
        for node_id, item in self._node_items.items():
            item.setSelected(node_id == self._selected_node_id)
        self._apply_debug_markers()
        if same_structure:
            self.graph_view.setTransform(old_transform)
            self.graph_view.horizontalScrollBar().setValue(old_horizontal)
            self.graph_view.verticalScrollBar().setValue(old_vertical)
            self.graph_view.sync_zoom_state()
        self._sync_node_list()
        self._render_selected_node()
        if self._selected_edge is not None:
            self._render_edge_selection()
        self._update_metadata()
        self.graph_view.refresh_selection_availability()
        return True

    @staticmethod
    def _make_structure(
        snapshot: Mapping[str, Any],
    ) -> tuple[
        tuple[tuple[str, str, int, str, str | None, str | None], ...],
        tuple[tuple[str, str, str, str | None], ...],
    ]:
        return (
            tuple(
                sorted(
                    (
                        cast(str, node["node_id"]),
                        cast(str, node["operation"]),
                        cast(int, node["order"]),
                        cast(str, node["parent_scope"]),
                        cast(str | None, node.get("loop_mode")),
                        cast(str | None, node.get("child_scope")),
                    )
                    for node in snapshot["nodes"]
                )
            ),
            tuple(
                sorted(
                    (
                        edge["source"],
                        edge["target"],
                        edge["kind"],
                        edge.get("label"),
                    )
                    for edge in snapshot["edges"]
                )
            ),
        )

    def _update_omitted_graph_count(self, snapshot: Mapping[str, Any]) -> None:
        nodes = cast(list[dict[str, Any]], snapshot["nodes"])
        edges = cast(list[dict[str, str]], snapshot["edges"])
        counts = cast(Mapping[str, int], snapshot["counts"])
        execution_count = sum(len(node["executions"]) for node in nodes)
        self._omitted_graph_count = (
            max(0, counts["nodes"] - len(nodes))
            + max(0, counts["edges"] - len(edges))
            + max(0, counts["executions"] - execution_count)
            + max(0, len(nodes) - len(self._node_items) - self._collapsed_node_count)
            + max(0, len(edges) - len(self._edge_items) - self._collapsed_edge_count)
        )

    def _rebuild_graph(
        self,
        snapshot: Mapping[str, Any],
        *,
        preserve_view: bool = False,
    ) -> None:
        previous_transform = self.graph_view.transform()
        previous_horizontal = self.graph_view.horizontalScrollBar().value()
        previous_vertical = self.graph_view.verticalScrollBar().value()
        previous_user_zoom = self.graph_view._user_adjusted_view
        self._pending_initial_center_node_id = None
        self.graph_scene.clear()
        self._node_items.clear()
        self._loop_end_items.clear()
        self._edge_items.clear()
        self._virtual_node_items.clear()
        self._scope_labels.clear()
        nodes = cast(list[dict[str, Any]], snapshot["nodes"])[:_MAX_NODES]
        edges = cast(list[dict[str, str]], snapshot["edges"])[:_MAX_EDGES]
        edge_identities = workflow_edge_selection_identities(
            tuple(
                (
                    edge["source"],
                    edge["target"],
                    edge["kind"],
                    edge.get("label", ""),
                )
                for edge in edges
            )
        )
        node_by_id = {cast(str, node["node_id"]): node for node in nodes}
        nodes_by_scope: dict[str, list[dict[str, Any]]] = {}
        for node in nodes:
            nodes_by_scope.setdefault(cast(str, node["parent_scope"]), []).append(node)
        for group in nodes_by_scope.values():
            group.sort(key=lambda item: (cast(int, item["order"]), cast(str, item["node_id"])))

        scope_from_edge: dict[str, str] = {}
        loop_body_sources: set[str] = set()
        for edge in edges:
            source, target = edge["source"], edge["target"]
            if edge["kind"] == "loop_body" and source in node_by_id:
                loop_body_sources.add(source)
                if target.startswith("@scope:") and target.endswith(":entry"):
                    scope_from_edge[source] = target.removeprefix("@scope:").removesuffix(":entry")

        loop_scopes: dict[str, str] = {}
        loop_modes: dict[str, str] = {}
        switch_edge_counts: dict[str, int] = {}
        for node_id, node in node_by_id.items():
            operation = cast(str, node["operation"])
            mode_value = node.get("loop_mode")
            mode = (
                cast(str, mode_value)
                if mode_value in _LOOP_MODES
                else (operation if operation in _LOOP_MODES else None)
            )
            child_scope = node.get("child_scope")
            if not isinstance(child_scope, str):
                child_scope = scope_from_edge.get(node_id)
            if mode is not None:
                loop_modes[node_id] = mode
                if isinstance(child_scope, str):
                    loop_scopes[node_id] = child_scope
        for edge in edges:
            source = edge["source"]
            if (
                edge["kind"] in {"branch", "fallthrough"}
                and source in node_by_id
                and node_by_id[source]["operation"] == "switch"
            ):
                switch_edge_counts[source] = switch_edge_counts.get(source, 0) + 1
        self._loop_scope_by_node = loop_scopes
        self._loop_metadata_limit = sum(
            1
            for node_id, node in node_by_id.items()
            if (
                cast(str, node["operation"]) in _LOOP_MODES
                or node.get("loop_mode") in _LOOP_MODES
                or node_id in loop_body_sources
            )
            and node_id not in loop_scopes
        )

        visible: dict[str, QGraphicsItem] = {}
        display_scope_by_endpoint: dict[str, str] = {}
        scope_bounds: dict[str, tuple[QGraphicsItem, QGraphicsItem, float]] = {}
        expanded_scope_owner = {
            scope: node_id
            for node_id, scope in loop_scopes.items()
            if node_id in self._expanded_loop_ids
        }
        hidden_scopes = {
            scope
            for node_id, scope in loop_scopes.items()
            if node_id not in self._expanded_loop_ids
        }
        visited_scopes: set[str] = set()
        row = 0
        virtual_count = 0
        display_limit = 0

        def loop_summary(node_id: str, scope: str) -> tuple[int, str, str]:
            return self._loop_summary_values(node_id, scope, node_by_id)

        def add_node(
            node: dict[str, Any],
            center_x: float,
            y: float,
            *,
            display_scope: str,
            display_id: str | None = None,
            display_shape: WorkflowNodeShape | None = None,
            expanded: bool | None = None,
        ) -> _WorkflowNodeItem:
            node_id = cast(str, node["node_id"])
            layout_entry = (
                workflow_layout_entry_for_display(
                    self._layout_baseline.entries,
                    display_scope,
                    display_id or node_id,
                    node_pointer=node_id,
                    node_scope=cast(str, node["parent_scope"]),
                )
                if self._layout_identity is not None and self._layout_baseline is not None
                else None
            )
            saved_shape = (
                cast(WorkflowNodeShape, layout_entry.shape)
                if layout_entry is not None and layout_entry.has_shape
                else display_shape
            )
            item = _WorkflowNodeItem(
                node,
                self.select_node,
                expanded=expanded,
                toggle=self._toggle_loop if expanded is not None else None,
                display_id=display_id,
                display_shape=saved_shape,
                flow_direction=self._flow_direction,
            )
            item.set_observation_state(self._observation_states.get(node_id))
            loop_scope = loop_scopes.get(node_id)
            if loop_scope is not None:
                child_count, summary, aggregate = loop_summary(node_id, loop_scope)
                item.set_loop_summary(child_count, summary, aggregate)
            automatic_position = workflow_graph_flow_direction_position(
                workflow_graph_layout_node_position(center_x, y, item.boundingRect().width()),
                item.boundingRect().width(),
                item.boundingRect().height(),
                self._flow_direction,
            )
            item.setPos(
                QPointF(layout_entry.x, layout_entry.y)
                if layout_entry is not None
                else automatic_position
            )
            self.graph_scene.addItem(item)
            visible[display_id or node_id] = item
            display_scope_by_endpoint[display_id or node_id] = display_scope
            if display_id is None or display_id == node_id or display_id.endswith(":start"):
                visible[node_id] = item
                display_scope_by_endpoint[node_id] = display_scope
                self._node_items[node_id] = item
            elif display_id.endswith(":end"):
                self._loop_end_items[node_id] = item
            return item

        def display_endpoint_id(endpoint_id: str) -> str:
            item = visible.get(endpoint_id)
            display_id = item.data(0) if item is not None else None
            return display_id if isinstance(display_id, str) else endpoint_id

        def edge_port_anchors(
            edge_index: int,
            edge: dict[str, str],
            source_id: str,
            target_id: str,
        ) -> tuple[WorkflowPortAnchor | None, WorkflowPortAnchor | None]:
            source_item = visible.get(source_id)
            target_item = visible.get(target_id)
            if source_item is None or target_item is None:
                return None, None
            baseline = self._layout_baseline
            display_endpoints = (
                display_endpoint_id(source_id),
                display_endpoint_id(target_id),
            )
            return workflow_layout_edge_port_anchors(
                scope_pointer=display_scope_by_endpoint[source_id],
                edge_key=edge_identities[edge_index].canonical_key,
                display_endpoints=display_endpoints,
                custom_ports_by_scope=(
                    baseline.custom_ports_by_scope if baseline is not None else None
                ),
                edge_endpoint_overrides_by_scope=(
                    baseline.edge_endpoint_overrides_by_scope if baseline is not None else None
                ),
                source_path=self._item_path(source_item),
                source_bounds=source_item.sceneBoundingRect(),
                source_shape=self._item_shape(source_item),
                target_path=self._item_path(target_item),
                target_bounds=target_item.sceneBoundingRect(),
                target_shape=self._item_shape(target_item),
            )

        def render_scope(
            scope: str, center_x: float, current_row: int, *, display_scope: str
        ) -> tuple[int, QGraphicsItem | None]:
            nonlocal display_limit, row, virtual_count
            if scope in visited_scopes or scope not in nodes_by_scope:
                return current_row, None
            visited_scopes.add(scope)
            first: QGraphicsItem | None = None
            last: QGraphicsItem | None = None
            scope_nodes = nodes_by_scope[scope]
            scope_node_ids = [cast(str, node["node_id"]) for node in scope_nodes]
            scope_switches = [
                node_id
                for node_id in scope_node_ids
                if node_by_id[node_id]["operation"] == "switch"
            ]
            parallelizable = frozenset(
                node_id
                for node_id in scope_node_ids
                if node_id not in loop_scopes and node_by_id[node_id]["operation"] != "switch"
            )
            node_centers, parallel_groups = switch_parallel_branch_layout(
                scope_node_ids,
                [(edge["source"], edge["target"], edge["kind"]) for edge in edges],
                scope_switches,
                center_x=center_x,
                parallelizable_node_ids=parallelizable,
            )
            group_by_start = {group[0]: group for group in parallel_groups}
            active_group: tuple[str, ...] | None = None
            active_group_row = current_row
            for node in scope_nodes:
                node_id = cast(str, node["node_id"])
                if node_id in group_by_start:
                    active_group = group_by_start[node_id]
                    active_group_row = current_row
                grouped = active_group is not None and node_id in active_group
                placement_row = active_group_row if grouped else current_row
                node_center_x = node_centers.get(node_id, center_x)
                loop_scope = loop_scopes.get(node_id)
                if loop_scope is not None:
                    if virtual_count + 2 > _MAX_VIRTUAL_NODES:
                        display_limit += 2
                        hidden_scopes.add(loop_scope)
                        expanded_scope_owner.pop(loop_scope, None)
                        continue
                    virtual_count += 2
                    expanded = node_id in self._expanded_loop_ids
                    if not expanded:
                        hidden_scopes.add(loop_scope)
                        expanded_scope_owner.pop(loop_scope, None)
                    start_item = add_node(
                        node,
                        node_center_x,
                        workflow_graph_layout_row_position(placement_row),
                        display_scope=display_scope,
                        display_id=f"@loop:{node_id}:start",
                        expanded=expanded,
                    )
                    first = first or start_item
                    current_row += 1
                    if expanded:
                        current_row, _child_last = render_scope(
                            loop_scope,
                            node_center_x,
                            current_row,
                            display_scope=display_scope,
                        )
                    end_item = add_node(
                        node,
                        node_center_x,
                        workflow_graph_layout_row_position(current_row),
                        display_scope=display_scope,
                        display_id=f"@loop:{node_id}:end",
                        display_shape="loop_end",
                    )
                    last = end_item
                    current_row += 1
                    continue
                item = add_node(
                    node,
                    node_center_x,
                    workflow_graph_layout_row_position(placement_row),
                    display_scope=display_scope,
                )
                first = first or item
                last = item
                branch_count = switch_edge_counts.get(node_id, 0)
                if branch_count:
                    source_height = item.boundingRect().height()
                    required_gap = 64.0 + 14.0 * max(0, branch_count - 1)
                    current_row += workflow_graph_layout_row_steps(source_height, required_gap)
                else:
                    current_row += 1
                if active_group is not None and node_id == active_group[-1]:
                    current_row -= len(active_group) - 1
                    active_group = None
            if first is not None and last is not None:
                scope_bounds[scope] = (first, last, center_x)
            row = max(row, current_row)
            return current_row, last

        all_scopes = set(nodes_by_scope)
        roots = sorted(
            all_scopes - set(loop_scopes.values()), key=lambda value: (value.count("/"), value)
        )
        for scope in roots:
            row, _last = render_scope(scope, 0.0, row + 1, display_scope=scope)
        for scope in sorted(
            all_scopes - visited_scopes, key=lambda value: (value.count("/"), value)
        ):
            if any(scope == hidden or scope.startswith(hidden + "/") for hidden in hidden_scopes):
                continue
            row, _last = render_scope(scope, 0.0, row + 1, display_scope=scope)

        def hidden_endpoint(endpoint: str) -> bool:
            for scope in hidden_scopes:
                if endpoint.startswith(f"@scope:{scope}:"):
                    return True
                node = node_by_id.get(endpoint)
                if node is not None and (
                    cast(str, node["parent_scope"]) == scope
                    or cast(str, node["parent_scope"]).startswith(scope + "/")
                ):
                    return True
            return False

        self._collapsed_node_count = sum(
            1
            for node in nodes
            if any(
                cast(str, node["parent_scope"]) == scope
                or cast(str, node["parent_scope"]).startswith(scope + "/")
                for scope in hidden_scopes
            )
        )
        self._collapsed_edge_count = sum(
            1
            for edge in edges
            if hidden_endpoint(edge["source"]) or hidden_endpoint(edge["target"])
        )

        for scope, (first, last, _x) in scope_bounds.items():
            if scope in expanded_scope_owner or any(
                scope == hidden or scope.startswith(hidden + "/") for hidden in hidden_scopes
            ):
                continue
            if virtual_count + 2 > _MAX_VIRTUAL_NODES:
                display_limit += 2
                continue
            virtual_count += 2
            first_bounds, last_bounds = first.sceneBoundingRect(), last.sceneBoundingRect()
            for side, endpoint_bounds in (("entry", first_bounds), ("exit", last_bounds)):
                virtual_id = f"@scope:{scope}:{side}"
                layout_entry = (
                    self._layout_baseline.entries.get((scope, virtual_id))
                    if self._layout_identity is not None and self._layout_baseline is not None
                    else None
                )
                marker = QGraphicsEllipseItem(QRectF(0.0, 0.0, 12.0, 12.0))
                marker.setBrush(QBrush(QApplication.palette().color(QPalette.ColorRole.Highlight)))
                marker.setPen(QPen(QApplication.palette().color(QPalette.ColorRole.Text), 1.0))
                marker.setPos(
                    QPointF(layout_entry.x, layout_entry.y)
                    if layout_entry is not None
                    else workflow_graph_scope_endpoint_position(
                        endpoint_bounds,
                        self._flow_direction,
                        is_entry=side == "entry",
                        marker_size=12.0,
                        marker_bounds=marker.boundingRect(),
                    )
                )
                marker.setToolTip(f"{tr('Virtual scope point')}: {tr(side)}")
                marker.setData(0, virtual_id)
                self.graph_scene.addItem(marker)
                self._virtual_node_items[virtual_id] = marker
                visible[virtual_id] = marker
                display_scope_by_endpoint[virtual_id] = scope
                label = QGraphicsSimpleTextItem(tr(side))
                label.setBrush(QBrush(QApplication.palette().color(QPalette.ColorRole.Text)))
                label.setPos(
                    workflow_graph_scope_label_position(
                        marker.pos(),
                        (label.boundingRect().width(), label.boundingRect().height()),
                        self._flow_direction,
                        is_entry=side == "entry",
                        marker_size=12.0,
                        label_gap=6.0,
                    )
                )
                label.setData(0, virtual_id)
                self.graph_scene.addItem(label)
                label.setToolTip(marker.toolTip())

        self._loop_display_limit = display_limit

        for scope, (first, _last, _x) in scope_bounds.items():
            text = _safe_text(scope or "root", 80, scope=True)
            if text == tr("[path hidden]"):
                text = tr("Workflow scope")
            else:
                text = text.replace("/", " › ")
            label = QGraphicsSimpleTextItem(f"{tr('Scope')}: {text}")
            label.setBrush(QBrush(QApplication.palette().color(QPalette.ColorRole.PlaceholderText)))
            label.setPos(first.sceneBoundingRect().left(), first.sceneBoundingRect().top() - 22.0)
            label.setToolTip(text)
            self.graph_scene.addItem(label)
            self._scope_labels.append(label)

        visible_kinds: set[str] = set()
        switch_edges: dict[str, list[tuple[int, dict[str, str]]]] = {}
        for edge_index, edge in enumerate(edges):
            source_id = edge["source"]
            if (
                edge["kind"] in {"branch", "fallthrough"}
                and source_id in node_by_id
                and node_by_id[source_id]["operation"] == "switch"
            ):
                switch_edges.setdefault(source_id, []).append((edge_index, edge))

        branch_routes: dict[int, WorkflowEdgeGeometry] = {}
        label_rects: list[QRectF] = []
        obstacles = [item.sceneBoundingRect() for item in dict.fromkeys(visible.values())]
        for switch_id, outgoing in switch_edges.items():
            if switch_id not in visible:
                continue
            source_item = visible[switch_id]
            source_bounds = source_item.sceneBoundingRect()
            source_path = self._item_path(source_item)
            trunk_start = shape_port_point(source_path, source_bounds, "bottom")
            split_point = QPointF(trunk_start.x(), trunk_start.y() + 22.0)
            visible_outgoing = [
                (edge_index, edge)
                for edge_index, edge in outgoing
                if edge["target"] in visible
                and not hidden_endpoint(edge["source"])
                and not hidden_endpoint(edge["target"])
            ]
            target_counts: dict[str, int] = {}
            prepared: list[tuple[int, dict[str, str], QGraphicsItem, int]] = []
            for edge_index, edge in visible_outgoing:
                target_item = visible[edge["target"]]
                target_rank = target_counts.get(edge["target"], 0)
                target_counts[edge["target"]] = target_rank + 1
                prepared.append((edge_index, edge, target_item, target_rank))

            edge_obstacles_by_target = [
                [
                    item.sceneBoundingRect()
                    for identity, item in visible.items()
                    if identity not in {switch_id, edge["target"]}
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
                prepared_routes = [
                    (entry[0], entry[1], geometry)
                    for entry, geometry in zip(prepared, geometries, strict=True)
                ]
            elif len(prepared) == 1:
                edge_index, edge, target_item, _target_rank = prepared[0]
                geometry = switch_vertex_branch_geometry(
                    source_path,
                    source_bounds,
                    self._item_path(target_item),
                    target_item.sceneBoundingRect(),
                    edge_obstacles_by_target[0],
                    source_port="bottom",
                )
                prepared_routes = [(edge_index, edge, geometry)]
            elif len(prepared) == 2:
                primary_index = switch_primary_edge_index(
                    [edge["kind"] for _index, edge, _target_item, _target_rank in prepared]
                )
                if primary_index is None:
                    prepared_routes = []
                else:
                    geometries = switch_two_branch_geometries(
                        source_path,
                        source_bounds,
                        [
                            (self._item_path(target_item), target_item.sceneBoundingRect())
                            for _index, _edge, target_item, _target_rank in prepared
                        ],
                        edge_obstacles_by_target,
                        primary_index=primary_index,
                    )
                    prepared_routes = [
                        (edge_index, edge, geometry)
                        for (edge_index, edge, _target_item, _target_rank), geometry in zip(
                            prepared, geometries, strict=True
                        )
                    ]
            else:
                prepared_routes = []
                for branch_order, (edge_index, edge, target_item, target_rank) in enumerate(
                    prepared
                ):
                    geometry = switch_branch_geometry(
                        split_point,
                        source_bounds,
                        self._item_path(target_item),
                        target_item.sceneBoundingRect(),
                        edge_obstacles_by_target[branch_order],
                        target_rank=target_rank,
                        target_count=target_counts[edge["target"]],
                        branch_order=branch_order,
                    )
                    prepared_routes.append((edge_index, edge, geometry))

            independent_source_edges: set[int] = set()
            for edge_index, edge, base_geometry in prepared_routes:
                source_id = display_endpoint_id(edge["source"])
                target_id = display_endpoint_id(edge["target"])
                branch_source_item = visible.get(source_id)
                branch_target_item = visible.get(target_id)
                if branch_source_item is None or branch_target_item is None:
                    branch_routes[edge_index] = base_geometry
                    continue
                source_anchor, target_anchor = edge_port_anchors(
                    edge_index, edge, source_id, target_id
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
                stem_color = QApplication.palette().color(QPalette.ColorRole.Mid)
                stem_pen = QPen(stem_color, 1.8)
                stem_brush = QBrush(Qt.BrushStyle.NoBrush)
                trunk_selection = WorkflowEdgeSelection(switch_id, "", "switch_trunk", "", 0)
                stem_item.setPen(stem_pen)
                stem_item.setBrush(stem_brush)
                stem_item.setData(0, "switch_trunk")
                stem_item.setData(1, switch_id)
                stem_item.setData(
                    6,
                    ((trunk_start.x(), trunk_start.y()), (split_point.x(), split_point.y())),
                )
                stem_item.setData(8, trunk_selection)
                stem_item.setData(
                    9,
                    tuple(
                        display_endpoint_id(endpoint)
                        for endpoint in (
                            switch_id,
                            *(
                                edge["target"]
                                for edge_index, edge, _route in prepared_routes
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
                split_item = QGraphicsEllipseItem(
                    QRectF(split_point.x() - 4.0, split_point.y() - 4.0, 8.0, 8.0)
                )
                split_item.setBrush(QBrush(QApplication.palette().color(QPalette.ColorRole.Mid)))
                split_item.setPen(QPen(QApplication.palette().color(QPalette.ColorRole.Base), 1.0))
                split_item.setData(0, "switch_split")
                split_item.setData(1, switch_id)
                split_item.setData(8, trunk_selection)
                split_item.setData(10, split_item.pen())
                split_item.setData(11, split_item.brush())
                split_item.setToolTip(tr("Switch branch point"))
                self.graph_scene.addItem(split_item)

        loop_displays = tuple(
            WorkflowLoopDisplay(
                loop_id,
                child_scope,
                loop_modes[loop_id],
                loop_id in self._expanded_loop_ids,
                tuple(cast(str, node["node_id"]) for node in nodes_by_scope.get(child_scope, ())),
            )
            for loop_id, child_scope in loop_scopes.items()
        )
        for edge_index, edge in enumerate(edges):
            edge_selection = edge_identities[edge_index]
            kind = edge["kind"]
            source, target = loop_edge_display_endpoints(
                edge["source"], edge["target"], kind, loop_displays
            )
            if hidden_endpoint(source) or hidden_endpoint(target):
                continue
            if edge_index in branch_routes:
                geometry = branch_routes[edge_index]
            else:
                if source in switch_edges and kind in {"branch", "fallthrough"}:
                    continue
                if kind == "scope_entry" and any(
                    source == f"@scope:{scope}:entry" for scope in expanded_scope_owner
                ):
                    continue
                if source not in visible or target not in visible:
                    continue
                source_item, target_item = visible[source], visible[target]
                base_geometry = self._edge_geometry(source, target, visible, kind)
                source_anchor, target_anchor = edge_port_anchors(edge_index, edge, source, target)
                geometry = workflow_edge_geometry_with_port_anchors(
                    base_geometry,
                    source_anchor,
                    target_anchor,
                    source_item.sceneBoundingRect(),
                    target_item.sceneBoundingRect(),
                    obstacles,
                )
            edge_item = QGraphicsPathItem(geometry.path)
            edge_pen = QPen(QApplication.palette().color(QPalette.ColorRole.Mid), 1.4)
            edge_brush = QBrush(Qt.BrushStyle.NoBrush)
            edge_item.setPen(edge_pen)
            edge_item.setBrush(edge_brush)
            raw_label = edge.get("label", "")
            display_label = self._display_edge_label(kind, raw_label)
            tooltip = f"{tr('Edge type')}: {tr(_EDGE_LABELS[kind])}"
            if raw_label:
                tooltip += f" · {tr(raw_label)}"
            edge_item.setToolTip(tooltip)
            edge_item.setZValue(-1.0)
            edge_item.setData(0, kind)
            edge_item.setData(1, edge["source"])
            edge_item.setData(2, edge["target"])
            edge_item.setData(3, raw_label)
            edge_item.setData(4, geometry.start)
            edge_item.setData(5, geometry.end)
            edge_item.setData(
                6,
                tuple((point.x(), point.y()) for point in geometry.points),
            )
            edge_item.setData(7, edge_index)
            edge_item.setData(8, edge_selection)
            edge_item.setData(
                9,
                (display_endpoint_id(source), display_endpoint_id(target)),
            )
            edge_item.setData(10, edge_pen)
            edge_item.setData(11, edge_brush)
            self.graph_scene.addItem(edge_item)
            self._edge_items.append(edge_item)
            arrow_item = QGraphicsPathItem(geometry.arrowhead)
            arrow_color = QApplication.palette().color(QPalette.ColorRole.Mid)
            arrow_pen = QPen(arrow_color, 1.4)
            arrow_brush = QBrush(arrow_color)
            arrow_item.setPen(arrow_pen)
            arrow_item.setBrush(arrow_brush)
            arrow_item.setData(0, "edge_arrowhead")
            arrow_item.setData(1, kind)
            arrow_item.setData(2, edge["source"])
            arrow_item.setData(3, edge["target"])
            arrow_item.setData(8, edge_selection)
            arrow_item.setData(10, arrow_pen)
            arrow_item.setData(11, arrow_brush)
            arrow_item.setZValue(-1.0)
            self.graph_scene.addItem(arrow_item)
            visible_kinds.add(kind)
            if display_label:
                edge_label_item = QGraphicsSimpleTextItem(display_label)
                edge_label_brush = QBrush(QApplication.palette().color(QPalette.ColorRole.Text))
                edge_label_item.setBrush(edge_label_brush)
                edge_label_item.setData(8, edge_selection)
                edge_label_item.setData(10, edge_label_brush)
                label_position = edge_label_position(
                    geometry.points,
                    (
                        edge_label_item.boundingRect().width(),
                        edge_label_item.boundingRect().height(),
                    ),
                    obstacles,
                    label_rects,
                )
                edge_label_item.setPos(label_position)
                self.graph_scene.addItem(edge_label_item)
                label_rects.append(
                    QRectF(
                        label_position.x(),
                        label_position.y(),
                        edge_label_item.boundingRect().width(),
                        edge_label_item.boundingRect().height(),
                    )
                )

        bounds = self.graph_scene.itemsBoundingRect()
        if visible_kinds:
            legend = ", ".join(tr(_EDGE_LABELS[kind]) for kind in sorted(visible_kinds))
            label = QGraphicsSimpleTextItem(f"{tr('Graph edge legend')}: {legend}")
            label.setBrush(QBrush(QApplication.palette().color(QPalette.ColorRole.Text)))
            label.setPos(bounds.left(), bounds.bottom() + 20.0)
            self.graph_scene.addItem(label)
        bounds = self.graph_scene.itemsBoundingRect()
        self.graph_scene.setSceneRect(bounds.adjusted(-48.0, -48.0, 64.0, 48.0))
        first_node_id = min(
            self._node_items,
            key=lambda node_id: (
                cast(int, node_by_id[node_id]["order"]),
                cast(str, node_by_id[node_id]["parent_scope"]),
                node_id,
            ),
            default=None,
        )
        if preserve_view:
            self.graph_view.setTransform(previous_transform)
            self.graph_view._user_adjusted_view = previous_user_zoom
            self.graph_view.horizontalScrollBar().setValue(previous_horizontal)
            self.graph_view.verticalScrollBar().setValue(previous_vertical)
            self.graph_view.sync_zoom_state()
        else:
            self._fit_initial_view()
            if first_node_id is not None and not self.isVisible():
                self._pending_initial_center_node_id = first_node_id
        self._apply_debug_markers()

    def _fit_initial_view(self) -> None:
        bounds = self.graph_scene.sceneRect()
        if bounds.isEmpty():
            return
        viewport_width = max(self.graph_view.viewport().width(), self.graph_view.width(), 640)
        viewport_height = max(self.graph_view.viewport().height(), self.graph_view.height(), 480)
        scale = readable_fit_scale(bounds.width(), float(viewport_width))
        self.graph_view.reset_transform_to(scale, user_adjusted=False)
        visible_height = viewport_height / scale
        center_y = (
            bounds.center().y()
            if bounds.height() <= visible_height
            else bounds.top() + visible_height / 2.0
        )
        self.graph_view.centerOn(bounds.center().x(), center_y)

    @staticmethod
    def _item_path(item: QGraphicsItem) -> QPainterPath:
        bounds = item.sceneBoundingRect()
        if isinstance(item, _WorkflowNodeItem):
            return item.shape()
        path = QPainterPath()
        path.addEllipse(QRectF(0.0, 0.0, bounds.width(), bounds.height()))
        return path

    @staticmethod
    def _item_shape(item: QGraphicsItem) -> str:
        return item.visual_shape if isinstance(item, _WorkflowNodeItem) else "ellipse"

    @staticmethod
    def _display_edge_label(kind: str, label: str) -> str:
        if kind == "loop_repeat" and label in {"repeat", "next iteration"}:
            return ""
        return tr(label) if label else ""

    def _edge_geometry(
        self,
        source: str,
        target: str,
        items: Mapping[str, QGraphicsItem],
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
            and isinstance(source_item, _WorkflowNodeItem)
            and source_item.visual_shape == "loop_start"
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

    @staticmethod
    def _ellipse_path(width: float, height: float) -> QPainterPath:
        path = QPainterPath()
        path.addEllipse(QRectF(0.0, 0.0, width, height))
        return path

    def _sync_node_list(self) -> None:
        previous = self.node_list.blockSignals(True)
        try:
            self.node_list.clear()
            for node_id in sorted(
                self._node_records,
                key=lambda item: (
                    cast(str, self._node_records[item]["parent_scope"]),
                    cast(int, self._node_records[item]["order"]),
                    item,
                ),
            ):
                node = self._node_records[node_id]
                display_name = workflow_node_display_label(
                    node.get("definition_display_name"), _short_node_id(node_id)
                )
                text = (
                    f"{_safe_text(node['operation'], 32)} · {_safe_text(display_name, 256)} · "
                    f"{node['state']}"
                )
                item = QListWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, node_id)
                self.node_list.addItem(item)
                if node_id == self._selected_node_id:
                    self.node_list.setCurrentItem(item)
        finally:
            self.node_list.blockSignals(previous)

    def _node_selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        value = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        self.select_node(value if isinstance(value, str) else None)

    def select_node(self, node_id: str | None) -> None:
        if node_id is not None and node_id not in self._node_records:
            return
        if self._selected_edge is not None:
            self._selected_edge = None
            self._apply_edge_selection()
        if node_id is not None and node_id not in self._node_items and self._snapshot is not None:
            parent_scope = cast(str, self._node_records[node_id]["parent_scope"])
            newly_expanded = {
                loop_id
                for loop_id, loop_scope in self._loop_scope_by_node.items()
                if parent_scope == loop_scope or parent_scope.startswith(loop_scope + "/")
            } - self._expanded_loop_ids
            if newly_expanded:
                transform = self.graph_view.transform()
                horizontal = self.graph_view.horizontalScrollBar().value()
                vertical = self.graph_view.verticalScrollBar().value()
                self._expanded_loop_ids.update(newly_expanded)
                self._rebuild_graph(self._snapshot, preserve_view=True)
                self._update_omitted_graph_count(self._snapshot)
                self.graph_view.setTransform(transform)
                self.graph_view.horizontalScrollBar().setValue(horizontal)
                self.graph_view.verticalScrollBar().setValue(vertical)
        previous_selection = self._selected_node_id
        self._selected_node_id = node_id
        for current_id, node_item in self._node_items.items():
            node_item.setSelected(current_id == node_id)
        previous = self.node_list.blockSignals(True)
        try:
            target: QListWidgetItem | None = None
            for index in range(self.node_list.count()):
                list_item = self.node_list.item(index)
                if list_item.data(Qt.ItemDataRole.UserRole) == node_id:
                    target = list_item
                    break
            if target is None:
                self.node_list.setCurrentRow(-1)
            else:
                self.node_list.setCurrentItem(target)
        finally:
            self.node_list.blockSignals(previous)
        self._render_selected_node()
        self.graph_view.refresh_selection_availability()
        if node_id is not None and node_id != previous_selection:
            self.node_selected.emit(node_id)

    def _toggle_loop(self, node_id: str) -> None:
        if self._snapshot is None or node_id not in self._loop_scope_by_node:
            return
        previous_edge = self._selected_edge
        previous_selection = self._selected_node_id
        if node_id in self._expanded_loop_ids:
            self._expanded_loop_ids.remove(node_id)
        else:
            self._expanded_loop_ids.add(node_id)
        self._rebuild_graph(self._snapshot, preserve_view=True)
        self._update_omitted_graph_count(self._snapshot)
        selected = previous_selection if previous_selection in self._node_items else None
        if selected is None and previous_selection is not None:
            record = self._node_records.get(previous_selection)
            if record is not None:
                parent_scope = cast(str, record["parent_scope"])
                visible_ancestors = [
                    (len(scope), loop_id)
                    for loop_id, scope in self._loop_scope_by_node.items()
                    if loop_id in self._node_items
                    and (parent_scope == scope or parent_scope.startswith(scope + "/"))
                ]
                if visible_ancestors:
                    selected = max(visible_ancestors)[1]
                else:
                    selected = (
                        previous_selection if previous_selection in self._node_records else None
                    )
        self._selected_edge = (
            previous_edge
            if previous_edge is not None and self._edge_selection_is_visible(previous_edge)
            else None
        )
        self._selected_node_id = None if self._selected_edge is not None else selected
        for current_id, item in self._node_items.items():
            item.setSelected(current_id == self._selected_node_id)
        self._sync_node_list()
        self._render_selected_node()
        if self._selected_edge is not None:
            self._render_edge_selection()
        self._update_metadata()
        self.graph_view.refresh_selection_availability()
        if self._selected_edge is None and selected is not None and selected != previous_selection:
            self.node_selected.emit(selected)

    def _render_selected_node(self) -> None:
        if self._selected_node_id is None or self._snapshot is None:
            self.detail_view.clear()
            return
        node = self._node_records.get(self._selected_node_id)
        if node is None:
            self._selected_node_id = None
            self.detail_view.clear()
            return
        visible_name = workflow_node_display_label(
            node.get("definition_display_name"), _short_node_id(self._selected_node_id)
        )
        node_label = (
            f"{tr('Workflow node')}: "
            f"{_safe_text(node['operation'], 64)} · "
            f"{_safe_text(visible_name, 256)}"
        )
        parts = [
            node_label,
            f"{tr('Internal task name')}: "
            f"{_safe_text(node.get('task_name') or _short_node_id(self._selected_node_id), 256)}",
            *(
                [f"{tr('Display name')}: {_safe_text(node['definition_display_name'], 2048)}"]
                if isinstance(node.get("definition_display_name"), str)
                and cast(str, node["definition_display_name"]).strip()
                else []
            ),
            f"{tr('State')}: {node['state']}",
            f"{tr('Completion observed')}: {_yes_no(node['completion_observed'])}",
            f"{tr('Execution count')}: {len(node['executions'])}",
        ]
        for index, execution in enumerate(node["executions"][:32], start=1):
            parts.extend(
                [
                    f"{tr('Execution')}: {index}",
                    f"  {tr('Task identity')}: {_safe_text(execution['task_identity'], 160)}",
                    f"  {tr('Execution ID')}: {_safe_text(execution['execution_id'], 128)}",
                    f"  {tr('State')}: {execution['state']}",
                    f"  {tr('Started')}: {_safe_text(execution.get('started_at'), 128)}",
                    f"  {tr('Completed')}: {_safe_text(execution.get('completed_at'), 128)}",
                    f"  {tr('Job ID')}: {_safe_text(execution.get('job_id'), 128)}",
                    f"  {tr('Codex thread ID')}: {_safe_text(execution.get('thread_id'), 128)}",
                    f"  {tr('Turn ID')}: {_safe_text(execution.get('turn_id'), 128)}",
                    f"  {tr('Completion observed')}: {_yes_no(execution['completion_observed'])}",
                    f"  {tr('Observation complete')}: {_yes_no(execution['observation_complete'])}",
                    f"  {tr('Evidence conflict')}: {_yes_no(execution['evidence_conflict'])}",
                    f"  {tr('Evidence sources')}: "
                    f"{', '.join(execution['evidence_sources']) or tr('None')}",
                ]
            )
            if sum(map(len, parts)) > _MAX_DETAIL_CHARS:
                break
        if len(node["executions"]) > 32:
            parts.append(f"{tr('Additional executions omitted')}: {len(node['executions']) - 32}")
        self.detail_view.setPlainText("\n".join(parts)[:_MAX_DETAIL_CHARS])

    def set_events(self, payload: object) -> bool:
        if not isinstance(payload, Mapping) or self._snapshot is None:
            return False
        coverage = payload.get("coverage")
        if (
            type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
            or payload.get("workflow_id") != self._workflow_id
            or payload.get("run_id") != self._run_id
            or not isinstance(payload.get("events"), list)
            or len(cast(list[Any], payload.get("events"))) > _MAX_EVENT_PAGE
            or type(payload.get("next_after_id")) is not int
            or not self._event_cursor <= cast(int, payload.get("next_after_id")) <= _MAX_INT
            or type(payload.get("has_more")) is not bool
            or type(payload.get("truncated")) is not bool
            or not isinstance(coverage, str)
            or coverage not in _COVERAGE
            or type(payload.get("latest_event_id")) is not int
            or not 0 <= cast(int, payload.get("latest_event_id")) <= _MAX_INT
        ):
            return False
        reason = payload.get("coverage_reason")
        if reason is not None and (
            not isinstance(reason, str) or reason not in _COVERAGE_REASON_KEYS
        ):
            return False
        events = cast(list[Any], payload["events"])
        normalized: list[tuple[int, str]] = []
        event_ids: set[int] = set()
        for event in events:
            if not isinstance(event, Mapping):
                return False
            event_id = event.get("event_id")
            event_type = event.get("event_type")
            node_id = event.get("node_id")
            occurred_at = event.get("occurred_at")
            source = event.get("source")
            if (
                type(event_id) is not int
                or not 1 <= event_id <= _MAX_INT
                or event_id in event_ids
                or not isinstance(event_type, str)
                or event_type not in _EVENT_TYPES
                or (event_type == "workflow_completed" and node_id is not None)
                or (event_type != "workflow_completed" and node_id is None)
                or (node_id is not None and not _valid_node_id(node_id))
                or not isinstance(occurred_at, str)
                or len(occurred_at) > 128
                or _CONTROL.search(occurred_at)
                or source != "interpreter"
                or not isinstance(event.get("metadata", {}), Mapping)
            ):
                return False
            event_ids.add(event_id)
            node_text = _short_node_id(node_id) if isinstance(node_id, str) else tr("Workflow")
            line = (
                f"#{event_id} · {event_type} · {node_text} · "
                f"{_safe_text(occurred_at, 128)} · {source}"
            )
            metadata = _metadata_text(event.get("metadata"))
            if metadata:
                line += f" · {metadata}"
            normalized.append((event_id, line[:512]))
        next_after_id = cast(int, payload["next_after_id"])
        latest_event_id = cast(int, payload["latest_event_id"])
        if any(event_id > next_after_id for event_id, _line in normalized):
            return False
        if latest_event_id < next_after_id and coverage != "unavailable":
            return False
        if cast(bool, payload["has_more"]) != (next_after_id < latest_event_id):
            return False
        for event_id, line in sorted(normalized):
            if event_id <= self._event_cursor or event_id in self._events:
                continue
            self._events[event_id] = line
        self._event_cursor = next_after_id
        self._event_latest = latest_event_id
        self._has_more = cast(bool, payload["has_more"])
        self._event_truncated = self._event_truncated or cast(bool, payload["truncated"])
        while len(self._events) > _MAX_EVENTS:
            self._events.popitem(last=False)
            self._older_event_count += 1
        self.event_list.clear()
        for line in self._events.values():
            self.event_list.addItem(line)
        self._snapshot["coverage"] = coverage
        if reason is not None:
            self._snapshot["coverage_reason"] = reason
        self._snapshot["latest_event_id"] = latest_event_id
        self._update_metadata()
        return True

    def set_error(self, message: str) -> None:
        self.graph_status_label.setText(message)

    def clear_data(self) -> None:
        self._selected_node_id = None
        self._selected_edge = None
        self._pending_initial_center_node_id = None
        self._observation_states.clear()
        previous_signals_blocked = self.node_list.blockSignals(True)
        try:
            self.node_list.clear()
        finally:
            self.node_list.blockSignals(previous_signals_blocked)
        self._node_items.clear()
        self._loop_end_items.clear()
        self._loop_scope_by_node.clear()
        self._expanded_loop_ids.clear()
        self._edge_items.clear()
        self._virtual_node_items.clear()
        self._scope_labels.clear()
        self.graph_scene.clear()
        self.event_list.clear()
        self.detail_view.clear()
        self._workflow_id = None
        self._run_id = None
        self._snapshot_version = None
        self._snapshot = None
        self._structure = None
        self._layout_identity = None
        self._layout_baseline = None
        self._node_records.clear()
        self._reset_events()
        self._omitted_graph_count = 0
        self._graph_truncated = False
        self._loop_metadata_limit = 0
        self._loop_display_limit = 0
        self._collapsed_node_count = 0
        self._collapsed_edge_count = 0
        self.metadata_label.setText(tr("Select a workflow to view its execution graph."))
        self.graph_status_label.clear()
        self.graph_view.refresh_selection_availability()

    def _reset_events(self) -> None:
        self._events.clear()
        self._event_cursor = 0
        self._event_latest = 0
        self._older_event_count = 0
        self._event_truncated = False
        self._has_more = False
        self.event_list.clear()

    def _update_metadata(self) -> None:
        if self._snapshot is None:
            return
        workflow_status = cast(str, self._snapshot["workflow_status"])
        coverage = cast(str, self._snapshot["coverage"])
        reason = self._snapshot.get("coverage_reason")
        coverage_text = f"{tr('Coverage')}: {coverage}"
        if reason:
            coverage_text += f" ({reason})"
        if coverage in {"partial", "unavailable", "unknown"}:
            coverage_text += f" · {tr('Task coverage is incomplete or unavailable')}"
        omitted = self._omitted_graph_count + self._older_event_count
        if self._graph_truncated or self._event_truncated:
            omitted = max(1, omitted)
        truncation = f" · {tr('Truncated items')}: {omitted}" if omitted else ""
        more = f" · {tr('More events available')}" if self._has_more else ""
        self.metadata_label.setText(
            f"{tr('Workflow status')}: {workflow_status} · {coverage_text} · "
            f"{tr('Event cursor')}: {self._event_cursor}/{self._event_latest}{more}{truncation}"
        )
        status_messages: list[str] = []
        if self._loop_metadata_limit:
            status_messages.append(
                tr(
                    "Inline loop bodies unavailable because run metadata omits loop mode or "
                    "child scope: {p0}.",
                    p0=self._loop_metadata_limit,
                )
            )
        if self._loop_display_limit:
            status_messages.append(
                tr(
                    "Graph markers omitted at the existing display limit: {p0}.",
                    p0=self._loop_display_limit,
                )
            )
        self.graph_status_label.setText("\n".join(status_messages))
