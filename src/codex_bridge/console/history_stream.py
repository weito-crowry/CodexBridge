from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from PySide6.QtCore import QTimer

from .api_error_presentation import format_api_error
from .i18n import tr

_RECONNECT_MS = 1_500
_HISTORY_REFRESH_ACTIVITY_TYPES = frozenset(
    {
        "turn_started",
        "turn_completed",
        "turn_failed",
        "turn_interrupted",
        "command_started",
        "command_completed",
        "file_change_started",
        "file_change_completed",
        "agent_commentary",
        "agent_message",
    }
)
TERMINAL_TURN_STATES = frozenset({"completed", "interrupted", "failed", "error"})


@dataclass(frozen=True)
class HistoryStreamContext:
    generation: int
    thread_id: str | None
    closing: bool
    bridge_generation: int = 0


class ReconnectTimerPort(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...


class HistoryStreamCoordinator:
    def __init__(
        self,
        *,
        context_provider: Callable[[], HistoryStreamContext],
        apply_status_snapshot: Callable[[Mapping[str, object]], None],
        accept_activity: Callable[[Mapping[str, object]], object],
        set_error: Callable[[str], None],
        observe_approval_resolved: Callable[[Mapping[str, object]], bool],
        set_stream_status: Callable[[str], None],
        set_bottom_status: Callable[[str], None],
        request_selected_status: Callable[[], None],
        schedule_selected_history_refresh: Callable[[], None],
        set_thread_active: Callable[[str, bool], None],
        update_thread_activity: Callable[[str, str], None],
        schedule_turn_usage_snapshot: Callable[[str, str], None],
        sync_approval_controls: Callable[[], None],
        start_stream: Callable[[str, int], None],
        reconnect_timer: ReconnectTimerPort | None = None,
    ) -> None:
        self._context_provider = context_provider
        self._apply_status_snapshot = apply_status_snapshot
        self._accept_activity = accept_activity
        self._set_error = set_error
        self._observe_approval_resolved = observe_approval_resolved
        self._set_stream_status = set_stream_status
        self._set_bottom_status = set_bottom_status
        self._request_selected_status = request_selected_status
        self._schedule_selected_history_refresh = schedule_selected_history_refresh
        self._set_thread_active = set_thread_active
        self._update_thread_activity = update_thread_activity
        self._schedule_turn_usage_snapshot = schedule_turn_usage_snapshot
        self._sync_approval_controls = sync_approval_controls
        self._start_stream = start_stream
        self._reconnect_timer = reconnect_timer
        self._stream_sync_pending = False
        self._reconnect_scheduled = False
        self._stream_connected = False
        self._stream_ever_connected = False
        self._reconnect_generation: int | None = None
        self._stream_generation = 0
        self._active_selection_generation: int | None = None
        self._active_bridge_generation: int | None = None

    def reset_selection(self, thread_id: str | None) -> None:
        if self._reconnect_timer is not None:
            self._reconnect_timer.stop()
        context = self._context_provider()
        self._stream_generation = max(self._stream_generation + 1, context.generation)
        self._active_selection_generation = context.generation
        self._active_bridge_generation = context.bridge_generation
        self._stream_connected = False
        self._stream_ever_connected = False
        self._stream_sync_pending = thread_id is not None
        self._reconnect_scheduled = False
        self._reconnect_generation = None

    def apply_status(self, payload: object) -> None:
        if not isinstance(payload, Mapping):
            return
        context = self._context_provider()
        if context.closing:
            return
        self._synchronize_context(context)
        thread_id = payload.get("thread_id")
        if not isinstance(thread_id, str):
            thread_id = context.thread_id
        elif context.thread_id is not None and thread_id != context.thread_id:
            return
        state = payload.get("state")
        if isinstance(thread_id, str) and isinstance(state, str):
            self._update_thread_activity(thread_id, state)
        self._apply_status_snapshot(payload)
        self._sync_approval_controls()
        self._set_bottom_status(tr("Thread snapshot updated"))
        if self._stream_sync_pending and context.thread_id is not None:
            self._stream_sync_pending = False
            self._start_stream(context.thread_id, self._stream_generation)

    def apply_activity(self, generation: int, payload: object) -> bool:
        if not self.is_current_activity(generation, payload):
            return False
        assert isinstance(payload, Mapping)
        thread_id = payload.get("thread_id")
        activity_type = payload.get("type")
        activity_status = payload.get("status")
        turn_id = payload.get("turn_id")
        if isinstance(activity_type, str) and activity_type in {"item_started", "item_completed"}:
            self._schedule_selected_history_refresh()
            return True
        if isinstance(thread_id, str) and isinstance(activity_type, str):
            if (
                activity_type == "turn_started"
                or activity_status == "in_progress"
                or activity_type in {"approval_requested", "user_input_requested"}
                and activity_status == "requested"
            ):
                self._set_thread_active(thread_id, True)
            elif (
                activity_type in {"turn_completed", "turn_failed", "turn_interrupted", "error"}
                and activity_status in TERMINAL_TURN_STATES
            ):
                self._set_thread_active(thread_id, False)
            if (
                activity_type == "turn_completed"
                and activity_status == "completed"
                and isinstance(turn_id, str)
            ):
                self._schedule_turn_usage_snapshot(thread_id, turn_id)
            if activity_type == "approval_requested" and activity_status == "requested":
                self._request_selected_status()
            elif activity_type == "approval_resolved" and activity_status == "resolved":
                self._observe_approval_resolved(payload)
                self._request_selected_status()
        self._accept_activity(payload)
        if isinstance(activity_type, str) and activity_type in _HISTORY_REFRESH_ACTIVITY_TYPES:
            self._schedule_selected_history_refresh()
        return True

    def is_current_activity(self, generation: int, payload: object) -> bool:
        context = self._context_provider()
        return (
            not context.closing
            and generation == self._stream_generation
            and self._active_selection_generation == context.generation
            and self._active_bridge_generation == context.bridge_generation
            and context.thread_id is not None
            and isinstance(payload, Mapping)
            and payload.get("thread_id") == context.thread_id
        )

    def status_request_failed(self, message: str) -> None:
        self._set_error(format_api_error(message))
        if self._stream_sync_pending:
            self.schedule_reconnect(self._stream_generation)

    def apply_stream_state(self, generation: int, state: str) -> None:
        context = self._context_provider()
        if (
            context.closing
            or generation != self._stream_generation
            or self._active_selection_generation != context.generation
            or self._active_bridge_generation != context.bridge_generation
        ):
            return
        if state == "disconnected" and context.thread_id is None:
            self._set_stream_status(tr("Stream: idle"))
        else:
            self._set_stream_status(tr("Stream: {p0}", p0=tr(state)))
        if state == "connected":
            is_reconnected = self._stream_ever_connected and not self._stream_connected
            self._stream_connected = True
            self._stream_ever_connected = True
            if is_reconnected:
                self._schedule_selected_history_refresh()
        elif state in {"disconnected", "reconnecting"}:
            self._stream_connected = False
        if state == "disconnected" and context.thread_id is not None:
            self.schedule_reconnect(generation)

    def schedule_reconnect(self, generation: int) -> None:
        context = self._context_provider()
        if (
            context.closing
            or generation != self._stream_generation
            or self._active_selection_generation != context.generation
            or self._active_bridge_generation != context.bridge_generation
        ):
            return
        if self._reconnect_scheduled and self._reconnect_generation == generation:
            return
        self._reconnect_scheduled = True
        self._reconnect_generation = generation
        self._set_stream_status(tr("Stream: reconnecting"))
        if self._reconnect_timer is not None:
            self._reconnect_timer.start()
        else:
            QTimer.singleShot(_RECONNECT_MS, lambda: self.reconnect(generation))

    def on_reconnect_timeout(self) -> None:
        generation = self._reconnect_generation
        if generation is not None:
            self.reconnect(generation)

    def reconnect(self, generation: int) -> None:
        if self._reconnect_generation != generation:
            return
        self._reconnect_scheduled = False
        self._reconnect_generation = None
        context = self._context_provider()
        if (
            context.closing
            or generation != self._stream_generation
            or self._active_selection_generation != context.generation
            or self._active_bridge_generation != context.bridge_generation
            or context.thread_id is None
        ):
            return
        self._stream_sync_pending = True
        self._request_selected_status()

    def _synchronize_context(self, context: HistoryStreamContext) -> None:
        if (
            self._active_selection_generation == context.generation
            and self._active_bridge_generation == context.bridge_generation
        ):
            return
        self._stream_generation = max(self._stream_generation + 1, context.generation)
        self._active_selection_generation = context.generation
        self._active_bridge_generation = context.bridge_generation
        self._stream_connected = False
        self._stream_ever_connected = False
        self._stream_sync_pending = context.thread_id is not None
        self._reconnect_scheduled = False
        self._reconnect_generation = None
