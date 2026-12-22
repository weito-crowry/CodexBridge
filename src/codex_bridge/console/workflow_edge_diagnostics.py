from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import weakref
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QPen
from PySide6.QtWidgets import QGraphicsItem, QGraphicsPathItem, QGraphicsView

from ..observability import default_log_path
from .workflow_graph_presentation import WorkflowEdgeSelection

DIAGNOSTICS_ENVIRONMENT_VARIABLE = "CODEXBRIDGE_EDGE_SELECTION_DIAGNOSTICS"
DIAGNOSTICS_LOG_FILE_NAME = "workflow-edge-selection-diagnostics.jsonl"
_MAX_EDGE_PATH_ITEMS = 2048
_handler: RotatingFileHandler | None = None
_handler_path: Path | None = None
_handler_lock = threading.Lock()
_LOGGER = logging.getLogger("codex_bridge.console.workflow_edge_diagnostics")
_LOGGER.propagate = False
_LOGGER.setLevel(logging.INFO)


def workflow_edge_diagnostics_enabled() -> bool:
    return os.environ.get(DIAGNOSTICS_ENVIRONMENT_VARIABLE) == "1"


def workflow_edge_diagnostics_log_path() -> Path:
    return default_log_path(file_name=DIAGNOSTICS_LOG_FILE_NAME)


def _write_record(payload: dict[str, Any]) -> None:
    global _handler, _handler_path
    if not workflow_edge_diagnostics_enabled():
        return
    path = workflow_edge_diagnostics_log_path()
    with _handler_lock:
        if _handler is None or _handler_path != path:
            if _handler is not None:
                _LOGGER.removeHandler(_handler)
                _handler.close()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                _handler = RotatingFileHandler(
                    path,
                    maxBytes=2 * 1024 * 1024,
                    backupCount=3,
                    encoding="utf-8",
                )
            except OSError:
                _handler = None
                _handler_path = None
                return
            _handler.setFormatter(logging.Formatter("%(message)s"))
            _LOGGER.addHandler(_handler)
            _handler_path = path
        handler = _handler
    if handler is None:
        return
    try:
        _LOGGER.info("%s", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    except (OSError, TypeError, ValueError):
        return


def _selection_identity(selection: WorkflowEdgeSelection | None) -> dict[str, object] | None:
    if selection is None:
        return None
    identity_bytes = json.dumps(
        (
            selection.source,
            selection.target,
            selection.kind,
            selection.label,
            selection.occurrence,
            selection.is_trunk,
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    kind = selection.kind if selection.kind.isascii() and selection.kind.isidentifier() else "other"
    return {
        "fingerprint": hashlib.sha256(identity_bytes).hexdigest()[:24],
        "kind": kind[:40],
        "occurrence": selection.occurrence,
        "trunk": selection.is_trunk,
    }


def _rounded(value: float) -> float:
    return round(float(value), 3)


def _pen_state(item: QGraphicsItem) -> dict[str, object] | None:
    pen_method = getattr(item, "pen", None)
    if not callable(pen_method):
        return None
    pen = pen_method()
    if not isinstance(pen, QPen):
        return None
    style = pen.style()
    return {
        "color": pen.color().name(QColor.NameFormat.HexArgb),
        "width": _rounded(pen.widthF()),
        "style": getattr(style, "name", str(style)),
    }


def _item_state(item: QGraphicsItem, scene: object) -> dict[str, object]:
    selection = item.data(8)
    state: dict[str, object] = {
        "instance": hex(id(item)),
        "item_type": type(item).__name__,
        "scene_member": item.scene() is scene,
        "visible": item.isVisible(),
        "effective_opacity": _rounded(item.effectiveOpacity()),
        "z": _rounded(item.zValue()),
        "identity": _selection_identity(
            selection if isinstance(selection, WorkflowEdgeSelection) else None
        ),
        "pen": _pen_state(item),
    }
    if isinstance(item, QGraphicsPathItem):
        path = item.path()
        bounds = path.boundingRect()
        state["path_elements"] = path.elementCount()
        state["path_bounds"] = [
            _rounded(bounds.x()),
            _rounded(bounds.y()),
            _rounded(bounds.width()),
            _rounded(bounds.height()),
        ]
    return state


def record_workflow_edge_diagnostics(
    view: QGraphicsView,
    *,
    graph: str,
    event: str,
    target: WorkflowEdgeSelection | None = None,
    include_all_edge_paths: bool = False,
) -> None:
    if not workflow_edge_diagnostics_enabled():
        return
    scene = view.scene()
    owner = getattr(view, "_owner", None)
    selected = getattr(owner, "_selected_edge", None)
    selected_edge = selected if isinstance(selected, WorkflowEdgeSelection) else None
    target_edge = target if target is not None else selected_edge
    scene_items = scene.items() if scene is not None else []
    edge_items = [item for item in scene_items if isinstance(item.data(8), WorkflowEdgeSelection)]
    matching_items = [item for item in edge_items if item.data(8) == target_edge]
    edge_path_items = [item for item in edge_items if isinstance(item, QGraphicsPathItem)]
    payload: dict[str, Any] = {
        "timestamp_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "monotonic_ns": time.perf_counter_ns(),
        "graph": graph,
        "event": event,
        "selected_edge": _selection_identity(selected_edge),
        "target_edge": _selection_identity(target_edge),
        "matching_item_count": len(matching_items),
        "scene_edge_item_count": len(edge_items),
        "scene_edge_path_count": len(edge_path_items),
        "target_items": [_item_state(item, scene) for item in matching_items],
    }
    if include_all_edge_paths:
        edge_path_items.sort(
            key=lambda item: (
                str(_selection_identity(item.data(8))),
                id(item),
            )
        )
        payload["edge_paths"] = [
            _item_state(item, scene) for item in edge_path_items[:_MAX_EDGE_PATH_ITEMS]
        ]
        payload["edge_paths_omitted"] = max(0, len(edge_path_items) - _MAX_EDGE_PATH_ITEMS)
    _write_record(payload)


def schedule_post_event_loop_edge_diagnostics(
    view: QGraphicsView,
    *,
    graph: str,
    target: WorkflowEdgeSelection | None,
) -> None:
    if not workflow_edge_diagnostics_enabled():
        return
    view_ref = weakref.ref(view)

    def record_after_event_loop() -> None:
        current_view = view_ref()
        if current_view is None:
            return
        record_workflow_edge_diagnostics(
            current_view,
            graph=graph,
            event="selection.after_event_loop",
            target=target,
        )

    QTimer.singleShot(0, record_after_event_loop)
