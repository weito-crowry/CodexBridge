from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ..i18n import tr

_MAX_ACTIVITY_ROWS = 200
_MAX_COMMAND_OUTPUT_ACTIVITY_IDS = 500
_COMMAND_ACTIVITY_TYPES = frozenset({"command_started", "command_output", "command_completed"})


def _safe_text(value: object, limit: int = 16_384) -> str:
    return value[:limit] if isinstance(value, str) else ""


def activity_row(activity: Mapping[str, object]) -> str:
    timestamp = _safe_text(activity.get("timestamp"), 128)
    activity_type = _safe_text(activity.get("type"), 128)
    activity_type = {
        "agent_commentary": tr("Commentary"),
        "agent_message": tr("Agent"),
    }.get(activity_type, activity_type)
    status = _safe_text(activity.get("status"), 128)
    summary = _safe_text(activity.get("summary"), 2_000)
    parts = [part for part in (timestamp, activity_type, status, summary) if part]
    details = activity.get("details")
    if isinstance(details, Mapping):
        exit_code = details.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            parts.append(tr("exit {p0}", p0=exit_code))
        process_id = details.get("process_id")
        if isinstance(process_id, str):
            parts.append(tr("App Server process id {p0}", p0=process_id[:512]))
        cwd = details.get("cwd")
        if isinstance(cwd, str):
            parts.append(tr("cwd: {p0}", p0=cwd[:4096]))
        duration_ms = details.get("duration_ms")
        if isinstance(duration_ms, int) and not isinstance(duration_ms, bool):
            parts.append(f"{duration_ms} ms")
        paths = details.get("paths")
        if isinstance(paths, list):
            safe_paths = [path for path in paths[:100] if isinstance(path, str)]
            if safe_paths:
                parts.append(tr("paths: ") + ", ".join(safe_paths))
        decision = details.get("decision")
        if isinstance(decision, str):
            parts.append(decision[:256])
    return " · ".join(parts)


@dataclass(frozen=True)
class ActivityRow:
    activity_id: str
    text: str


@dataclass(frozen=True)
class ActivityAcceptance:
    accepted: bool
    row: ActivityRow | None = None
    command_activity: bool = False
    process_activity: bool = False


class ActivityState:
    """Selected-thread activity retention and deduplication, without widget state."""

    def __init__(
        self,
        *,
        on_command_activity: Callable[[Mapping[str, object]], None] | None = None,
        on_process_activity: Callable[[Mapping[str, object]], None] | None = None,
        on_process_id: Callable[[object], None] | None = None,
        on_reset_views: Callable[[], None] | None = None,
        on_change: Callable[[ActivityAcceptance | None], None] | None = None,
    ) -> None:
        self._thread_id: str | None = None
        self._rows: deque[ActivityRow] = deque()
        self._activity_ids: set[str] = set()
        self._command_output_ids: set[str] = set()
        self._command_output_order: deque[str] = deque()
        self._on_command_activity = on_command_activity
        self._on_process_activity = on_process_activity
        self._on_process_id = on_process_id
        self._on_reset_views = on_reset_views
        self._on_change = on_change

    @property
    def thread_id(self) -> str | None:
        return self._thread_id

    @property
    def rows(self) -> tuple[ActivityRow, ...]:
        return tuple(self._rows)

    def set_callbacks(
        self,
        *,
        on_command_activity: Callable[[Mapping[str, object]], None] | None,
        on_process_activity: Callable[[Mapping[str, object]], None] | None,
        on_process_id: Callable[[object], None] | None,
        on_reset_views: Callable[[], None] | None,
        on_change: Callable[[ActivityAcceptance | None], None] | None,
    ) -> None:
        self._on_command_activity = on_command_activity
        self._on_process_activity = on_process_activity
        self._on_process_id = on_process_id
        self._on_reset_views = on_reset_views
        self._on_change = on_change

    def reset(self) -> None:
        self._thread_id = None
        self._rows.clear()
        self._activity_ids.clear()
        self._command_output_ids.clear()
        self._command_output_order.clear()
        if self._on_reset_views is not None:
            self._on_reset_views()
        if self._on_change is not None:
            self._on_change(None)

    def apply_snapshot(self, snapshot: Mapping[str, object], *, reset: bool = False) -> bool:
        thread_id = snapshot.get("thread_id")
        if (
            not reset
            and self._thread_id is not None
            and isinstance(thread_id, str)
            and thread_id
            and thread_id != self._thread_id
        ):
            return False
        if reset:
            self.reset()
        if isinstance(thread_id, str) and thread_id:
            self._thread_id = thread_id
        if self._on_process_id is not None:
            self._on_process_id(snapshot.get("app_server_os_pid"))
        self.merge_activities(snapshot.get("recent_activities"))
        return True

    def merge_activities(self, recent: object) -> None:
        if not isinstance(recent, list):
            return
        for activity in recent:
            if isinstance(activity, Mapping):
                self.accept_activity(activity)

    def accept_activity(self, activity: Mapping[str, object]) -> ActivityAcceptance:
        thread_id = activity.get("thread_id")
        if isinstance(thread_id, str) and thread_id:
            if self._thread_id is not None and thread_id != self._thread_id:
                return ActivityAcceptance(False)
            self._thread_id = thread_id

        activity_id = activity.get("activity_id")
        if (
            not isinstance(activity_id, str)
            or activity_id in self._activity_ids
            or activity_id in self._command_output_ids
        ):
            return ActivityAcceptance(False)

        activity_type = activity.get("type")
        command_activity = (
            isinstance(activity_type, str) and activity_type in _COMMAND_ACTIVITY_TYPES
        )
        process_activity = isinstance(activity_type, str) and activity_type in {
            "command_started",
            "command_completed",
        }
        if command_activity and self._on_command_activity is not None:
            self._on_command_activity(activity)
        if process_activity and self._on_process_activity is not None:
            self._on_process_activity(activity)

        if activity_type == "command_output":
            self._command_output_ids.add(activity_id)
            self._command_output_order.append(activity_id)
            while len(self._command_output_order) > _MAX_COMMAND_OUTPUT_ACTIVITY_IDS:
                self._command_output_ids.discard(self._command_output_order.popleft())
            result = ActivityAcceptance(True, command_activity=True)
        else:
            row = ActivityRow(activity_id, activity_row(activity))
            self._rows.append(row)
            self._activity_ids.add(activity_id)
            while len(self._rows) > _MAX_ACTIVITY_ROWS:
                removed = self._rows.popleft()
                self._activity_ids.discard(removed.activity_id)
            result = ActivityAcceptance(
                True,
                row=row,
                command_activity=command_activity,
                process_activity=process_activity,
            )
        if self._on_change is not None:
            self._on_change(result)
        return result
