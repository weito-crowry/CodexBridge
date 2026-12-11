from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from PySide6.QtCore import QDir

from .common.safe_text import _safe_text
from .i18n import tr


@dataclass(frozen=True, slots=True)
class TimelineEntry:
    turn_id: str
    item_id: str
    kind: str
    title: str
    body: str
    status: str | None
    details: tuple[str, ...]
    started_at_ms: int | None = None
    completed_at_ms: int | None = None
    images: tuple[str, ...] = ()


def _safe_local_image_paths(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    paths: list[str] = []
    for path in value[:8]:
        if (
            isinstance(path, str)
            and len(path) <= 4_096
            and QDir.isAbsolutePath(path)
            and path not in paths
        ):
            paths.append(path)
    return tuple(paths)


def _safe_status(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= 128 else None


_MAX_EPOCH_MILLISECONDS = 253_402_300_799_999


def _safe_epoch_milliseconds(value: object) -> int | None:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > _MAX_EPOCH_MILLISECONDS
    ):
        return None
    return value


def _entry(turn_id: str, item: Mapping[str, Any]) -> TimelineEntry | None:
    item_id = item.get("id")
    item_type = item.get("type")
    if not isinstance(item_id, str) or not isinstance(item_type, str):
        return None
    status = _safe_status(item.get("status"))
    if item_type == "userMessage":
        return TimelineEntry(
            turn_id,
            item_id,
            "User",
            tr("User"),
            _safe_text(item.get("text"), limit=None),
            None,
            (),
            images=_safe_local_image_paths(item.get("images")),
        )
    if item_type == "agentMessage":
        if item.get("phase") == "commentary":
            return TimelineEntry(
                turn_id,
                item_id,
                "Commentary",
                tr("Commentary"),
                _safe_text(item.get("text"), limit=None),
                None,
                (),
            )
        return TimelineEntry(
            turn_id,
            item_id,
            "Agent",
            tr("Agent"),
            _safe_text(item.get("text"), limit=None),
            None,
            (),
        )
    if item_type == "plan":
        return TimelineEntry(
            turn_id, item_id, "Plan", tr("Plan"), _safe_text(item.get("text"), limit=None), None, ()
        )
    if item_type == "commandExecution":
        details: list[str] = []
        exit_code = item.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            details.append(tr("exit {p0}", p0=exit_code))
        duration = item.get("duration_ms")
        if isinstance(duration, int) and not isinstance(duration, bool):
            details.append(f"{duration}ms")
        return TimelineEntry(
            turn_id,
            item_id,
            "Command",
            tr("Command"),
            _safe_text(item.get("command")),
            status,
            tuple(details),
        )
    if item_type == "fileChange":
        paths = item.get("paths")
        safe_paths = (
            tuple(path for path in paths[:100] if isinstance(path, str))
            if isinstance(paths, list)
            else ()
        )
        return TimelineEntry(
            turn_id, item_id, "Files", tr("Files"), "\n".join(safe_paths), status, ()
        )
    if item_type == "mcpToolCall":
        server = _safe_text(item.get("server"), 512)
        tool = _safe_text(item.get("tool"), 512)
        return TimelineEntry(
            turn_id, item_id, "MCP", tr("MCP"), f"{server} / {tool}".strip(" /"), status, ()
        )
    if item_type == "dynamicToolCall":
        namespace = _safe_text(item.get("namespace"), 512)
        tool = _safe_text(item.get("tool"), 512)
        tool_details: tuple[str, ...] = (namespace,) if namespace else ()
        return TimelineEntry(
            turn_id, item_id, "Dynamic tool", tr("Dynamic tool"), tool, status, tool_details
        )
    if item_type == "functionCallOutput":
        name = _safe_text(item.get("name"), 512) or _safe_text(item.get("namespace"), 512)
        return TimelineEntry(turn_id, item_id, "Function", tr("Function"), name, None, ())
    if item_type == "collabAgentToolCall":
        return TimelineEntry(
            turn_id,
            item_id,
            "Collaboration",
            tr("Collaboration"),
            _safe_text(item.get("tool")),
            status,
            (),
        )
    if item_type == "subAgentActivity":
        return TimelineEntry(
            turn_id, item_id, "Sub-agent", tr("Sub-agent"), _safe_text(item.get("kind")), None, ()
        )
    if item_type == "imageView":
        return TimelineEntry(
            turn_id, item_id, "Image", tr("Image"), _safe_text(item.get("path")), None, ()
        )
    if item_type in {"contextCompaction", "context_compaction"}:
        return TimelineEntry(turn_id, item_id, "Context", tr("Context"), tr("Compaction"), None, ())
    if item_type in {"enteredReviewMode", "exitedReviewMode"}:
        return TimelineEntry(turn_id, item_id, "Review", tr("Review"), item_type, None, ())
    return None


def timeline_entries(items_payload: Mapping[str, object]) -> tuple[TimelineEntry, ...]:
    raw_items = items_payload.get("items")
    if not isinstance(raw_items, list):
        return ()
    entries: list[TimelineEntry] = []
    seen: set[tuple[str, str]] = set()
    for raw_entry in reversed(raw_items):
        if not isinstance(raw_entry, Mapping) or not isinstance(raw_entry.get("turn_id"), str):
            continue
        item = raw_entry.get("item")
        if not isinstance(item, Mapping):
            continue
        projected = _entry(raw_entry["turn_id"], item)
        if projected is None or (projected.turn_id, projected.item_id) in seen:
            continue
        projected = replace(
            projected,
            started_at_ms=_safe_epoch_milliseconds(item.get("started_at_ms")),
            completed_at_ms=_safe_epoch_milliseconds(item.get("completed_at_ms")),
        )
        seen.add((projected.turn_id, projected.item_id))
        entries.append(projected)
    return tuple(entries)


def format_thread_content(entries: Sequence[TimelineEntry]) -> str:
    return "\n\n".join(f"{entry.title}:\n{entry.body}" for entry in entries)
