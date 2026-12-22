from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import shiboken6
from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QPen
from PySide6.QtWidgets import QGraphicsItem, QGraphicsPathItem, QGraphicsScene, QGraphicsView

from ..observability import default_log_path
from .workflow_graph_presentation import WorkflowEdgeSelection

DIAGNOSTICS_ENVIRONMENT_VARIABLE = "CODEXBRIDGE_EDGE_SELECTION_DIAGNOSTICS"
DIAGNOSTICS_LOG_FILE_NAME = "workflow-edge-selection-diagnostics.jsonl"
_MAX_EDGE_PATH_ITEMS = 2048
_handler: RotatingFileHandler | None = None
_handler_path: Path | None = None
_handler_lock = threading.Lock()
_EDGE_REFERENCE_ATTRIBUTE = "_workflow_edge_diagnostic_refs"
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


def _cpp_pointer(item: Any) -> int | None:
    try:
        if not shiboken6.isValid(item):
            return None
        pointers = shiboken6.getCppPointer(item)
    except (RuntimeError, TypeError):
        return None
    return pointers[0] if pointers else None


def _scene_cpp_pointers(scene: QGraphicsScene | None) -> set[int]:
    if scene is None:
        return set()
    pointers: set[int] = set()
    for item in scene.items():
        pointer = _cpp_pointer(item)
        if pointer is not None:
            pointers.add(pointer)
    return pointers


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


def _item_state(item: QGraphicsItem, scene: QGraphicsScene | None) -> dict[str, object]:
    selection = item.data(8)
    cpp_pointer = _cpp_pointer(item)
    state: dict[str, object] = {
        "instance": hex(id(item)),
        "cpp_pointer": hex(cpp_pointer) if cpp_pointer is not None else None,
        "wrapper_valid": cpp_pointer is not None,
        "item_type": type(item).__name__,
        "scene_member": scene is not None and item.scene() is scene,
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


@dataclass(frozen=True)
class _TrackedEdgePath:
    item_ref: weakref.ReferenceType[QGraphicsPathItem]
    cpp_pointer: int
    identity: dict[str, object] | None


class _DiagnosticWorkflowEdgePathItem(QGraphicsPathItem):
    """Observe actual edge-path scene detachments only in opt-in diagnostic runs."""

    def __init__(self, view: QGraphicsView, graph: str, path: Any) -> None:
        self._diagnostic_view_ref = weakref.ref(view)
        self._diagnostic_graph = graph
        self._diagnostic_previous_scene_ref: weakref.ReferenceType[QGraphicsScene] | None = None
        super().__init__(path)

    def itemChange(self, change: QGraphicsItem.GraphicsItemChange, value: Any) -> Any:
        if (
            change == QGraphicsItem.GraphicsItemChange.ItemSceneChange
            and workflow_edge_diagnostics_enabled()
        ):
            previous_scene = self.scene()
            requested_scene = value if isinstance(value, QGraphicsScene) else None
            if previous_scene is not None and requested_scene is not previous_scene:
                self._diagnostic_previous_scene_ref = weakref.ref(previous_scene)
                self._record_scene_change("before", previous_scene, requested_scene)

        result = super().itemChange(change, value)
        if (
            change == QGraphicsItem.GraphicsItemChange.ItemSceneHasChanged
            and workflow_edge_diagnostics_enabled()
        ):
            scene_ref = self._diagnostic_previous_scene_ref
            prior_scene = scene_ref() if scene_ref is not None else None
            if prior_scene is not None:
                requested_scene = value if isinstance(value, QGraphicsScene) else None
                self._record_scene_change("after", prior_scene, requested_scene)
                self._diagnostic_previous_scene_ref = None
        return result

    def _record_scene_change(
        self,
        phase: str,
        previous_scene: QGraphicsScene,
        requested_scene: QGraphicsScene | None,
    ) -> None:
        view_ref = self._diagnostic_view_ref
        view = view_ref() if view_ref is not None else None
        if view is None:
            return
        pointer = _cpp_pointer(self)
        current_scene = self.scene()
        current_scene_pointer = _cpp_pointer(current_scene)
        value = self.data(8)
        selection = value if isinstance(value, WorkflowEdgeSelection) else None
        _write_record(
            {
                "timestamp_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "monotonic_ns": time.perf_counter_ns(),
                "graph": self._diagnostic_graph,
                "event": "edge_item.scene_change",
                "phase": phase,
                "target_edge": _selection_identity(selection),
                "item_cpp_pointer": hex(pointer) if pointer is not None else None,
                "previous_scene_member": self.scene() is previous_scene,
                "requested_scene_cpp_pointer": (
                    hex(scene_pointer)
                    if (scene_pointer := _cpp_pointer(requested_scene)) is not None
                    else None
                ),
                "requested_scene_matches_actual": (
                    requested_scene is not None and current_scene is requested_scene
                ),
                "current_scene_member": current_scene is not None,
                "current_scene_cpp_pointer": (
                    hex(current_scene_pointer) if current_scene_pointer is not None else None
                ),
                "item": _item_state(self, previous_scene),
            }
        )


def create_workflow_edge_path_item(
    view: QGraphicsView,
    path: Any,
    *,
    graph: str,
) -> QGraphicsPathItem:
    if workflow_edge_diagnostics_enabled():
        return _DiagnosticWorkflowEdgePathItem(view, graph, path)
    return QGraphicsPathItem(path)


def track_workflow_edge_path_item(view: QGraphicsView, item: QGraphicsPathItem) -> None:
    if not workflow_edge_diagnostics_enabled():
        return
    pointer = _cpp_pointer(item)
    if pointer is None:
        return
    registry = getattr(view, _EDGE_REFERENCE_ATTRIBUTE, None)
    if not isinstance(registry, list):
        registry = []
    live_entries = [
        entry
        for entry in registry
        if isinstance(entry, _TrackedEdgePath) and entry.item_ref() is not None
    ]
    if len(live_entries) >= _MAX_EDGE_PATH_ITEMS:
        live_entries = live_entries[-(_MAX_EDGE_PATH_ITEMS - 1) :]
    value = item.data(8)
    identity = _selection_identity(value if isinstance(value, WorkflowEdgeSelection) else None)
    live_entries.append(_TrackedEdgePath(weakref.ref(item), pointer, identity))
    setattr(view, _EDGE_REFERENCE_ATTRIBUTE, live_entries)


def record_workflow_edge_diagnostics(
    view: QGraphicsView,
    *,
    graph: str,
    event: str,
    target: WorkflowEdgeSelection | None = None,
    include_all_edge_paths: bool = False,
    include_retained_edge_paths: bool = False,
) -> None:
    if not workflow_edge_diagnostics_enabled():
        return
    scene = view.scene()
    owner = getattr(view, "_owner", None)
    selected = getattr(owner, "_selected_edge", None)
    selected_edge = selected if isinstance(selected, WorkflowEdgeSelection) else None
    target_edge = target if target is not None else selected_edge
    target_identity = _selection_identity(target_edge)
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
        "target_edge": target_identity,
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
    if include_retained_edge_paths or include_all_edge_paths:
        scene_cpp_pointers = {
            pointer for item in scene_items if (pointer := _cpp_pointer(item)) is not None
        }
        scene_pointer = _cpp_pointer(scene)
        scene_index_by_pointer: dict[int, set[int]] = {}
        if scene is not None and scene_pointer is not None:
            scene_index_by_pointer[scene_pointer] = scene_cpp_pointers
        registry = getattr(view, _EDGE_REFERENCE_ATTRIBUTE, ())
        retained_states: list[dict[str, object]] = []
        invalid_wrapper_count = 0
        live_entries: list[_TrackedEdgePath] = []
        if isinstance(registry, list):
            for entry in registry:
                if not isinstance(entry, _TrackedEdgePath):
                    continue
                item = entry.item_ref()
                if item is None:
                    continue
                pointer = _cpp_pointer(item)
                if pointer is None:
                    invalid_wrapper_count += 1
                    retained_states.append(
                        {
                            "cpp_pointer": hex(entry.cpp_pointer),
                            "identity": entry.identity,
                            "wrapper_valid": False,
                            "scene_member": None,
                            "scene_index_member": None,
                            "attached_scene_member": None,
                            "attached_scene_index_member": None,
                        }
                    )
                    continue
                live_entries.append(entry)
                item_scene = item.scene()
                item_scene_pointer = _cpp_pointer(item_scene)
                if item_scene is not None and item_scene_pointer is not None:
                    item_scene_index = scene_index_by_pointer.get(item_scene_pointer)
                    if item_scene_index is None:
                        item_scene_index = _scene_cpp_pointers(item_scene)
                        scene_index_by_pointer[item_scene_pointer] = item_scene_index
                else:
                    item_scene_index = set()
                scene_member = scene is not None and item_scene is scene
                scene_index_member = pointer in scene_cpp_pointers
                attached_scene_member = item_scene is not None
                attached_scene_index_member = pointer in item_scene_index
                state: dict[str, object] = {
                    "cpp_pointer": hex(pointer),
                    "identity": entry.identity,
                    "wrapper_valid": True,
                    "scene_member": scene_member,
                    "scene_index_member": scene_index_member,
                    "attached_scene_member": attached_scene_member,
                    "attached_scene_index_member": attached_scene_index_member,
                }
                if not scene_member or not scene_index_member or entry.identity == target_identity:
                    state["item_state"] = _item_state(item, scene)
                retained_states.append(state)
        setattr(view, _EDGE_REFERENCE_ATTRIBUTE, live_entries)
        payload["retained_edge_path_count"] = len(retained_states)
        payload["retained_invalid_wrapper_count"] = invalid_wrapper_count
        payload["retained_edge_paths"] = retained_states[:_MAX_EDGE_PATH_ITEMS]
        payload["retained_edge_paths_omitted"] = max(0, len(retained_states) - _MAX_EDGE_PATH_ITEMS)
        payload["retained_scene_member_count"] = sum(
            state["scene_member"] is True for state in retained_states
        )
        payload["retained_scene_index_member_count"] = sum(
            state["scene_index_member"] is True for state in retained_states
        )
        payload["retained_scene_member_missing_from_index_count"] = sum(
            state["scene_member"] is True and state["scene_index_member"] is False
            for state in retained_states
        )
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
