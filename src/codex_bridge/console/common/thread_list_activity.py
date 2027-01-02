from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from ..thread_list_diagnostics import (
    console_thread_list_diagnostics_enabled,
    log_thread_list_diagnostic,
    new_thread_list_request_id,
)
from ..thread_state_observations import classify_activity_thread_status
from .thread_session import ThreadSession, ThreadSessionSnapshot

_THREAD_LIST_LIMIT = 100
_GLOBAL_STREAM_RETRY_INITIAL_MS = 1_500
_GLOBAL_STREAM_RETRY_MAX_MS = 30_000


@dataclass(frozen=True, slots=True)
class ThreadListProjection:
    threads: tuple[Mapping[str, object], ...]
    session: ThreadSessionSnapshot
    project_names: Mapping[str, str]
    has_more_threads: bool
    loading_more_threads: bool
    normal_request_id: str | None = None
    active_request_id: str | None = None


@dataclass(frozen=True, slots=True)
class ThreadListLoadState:
    has_successful_snapshot: bool
    request_pending: bool
    last_request_failed: bool


def validate_external_running_threads(payload: object) -> dict[str, dict[str, object]]:
    if not isinstance(payload, Mapping):
        return {}
    return {
        thread_id: dict(thread)
        for thread_id, thread in payload.items()
        if isinstance(thread_id, str)
        and isinstance(thread, Mapping)
        and thread.get("id") == thread_id
        and isinstance(thread.get("cwd"), str)
    }


class ThreadListActivityCoordinator:
    """Coordinate shared thread-list and global Activity observations."""

    def __init__(
        self,
        api_client: object,
        session: ThreadSession,
        *,
        is_closing: Callable[[], bool],
        stream_generation: Callable[[], int],
        has_external_thread_monitor: Callable[[], bool],
        start_retry_timer: Callable[[int], None],
        stop_retry_timer: Callable[[], None],
        render_thread_list: Callable[[ThreadListProjection], None],
        render_external_running_threads: Callable[[Mapping[str, Mapping[str, object]]], None],
        update_thread_activity: Callable[[str, str], None],
        notify_activity: Callable[[object], object],
        observe_thread_status: Callable[[Mapping[str, object]], tuple[bool, str | None]],
        read_project_names: Callable[[], Mapping[str, str]],
        can_render_thread_list: Callable[[], bool] = lambda: True,
        retry_count_changed: Callable[[int], None] = lambda _count: None,
    ) -> None:
        self._api_client = api_client
        self._session = session
        self._is_closing = is_closing
        self._stream_generation = stream_generation
        self._has_external_thread_monitor = has_external_thread_monitor
        self._start_retry_timer = start_retry_timer
        self._stop_retry_timer = stop_retry_timer
        self._render_thread_list = render_thread_list
        self._render_external_running_threads = render_external_running_threads
        self._update_thread_activity = update_thread_activity
        self._notify_activity = notify_activity
        self._observe_thread_status = observe_thread_status
        self._read_project_names = read_project_names
        self._can_render_thread_list = can_render_thread_list
        self._retry_count_changed = retry_count_changed
        self._threads: tuple[dict[str, object], ...] = ()
        self._active_threads: dict[str, dict[str, object]] = {}
        self._retained_threads: dict[str, dict[str, object]] = {}
        self._external_running_threads: dict[str, dict[str, object]] = {}
        self._next_cursor: str | None = None
        self._external_view_dirty = False
        self._retry_count = 0
        self._global_stream_active = False
        self._has_thread_snapshot = False
        self._thread_request_pending = False
        self._thread_more_pending = False
        self._active_request_pending = False
        self._terminal_since_active_request: dict[str, set[str]] = {}
        self._thread_list_failed = False
        self._diagnostic_pending_request_ids: dict[str, str] = {}
        self._diagnostic_normal_request_id: str | None = None
        self._diagnostic_active_request_id: str | None = None

    def note_callback_received(self, key: str) -> None:
        request_id = self._diagnostic_pending_request_ids.get(key)
        if request_id is not None:
            log_thread_list_diagnostic(
                "callback.received",
                request_id=request_id,
                callback_key=key,
            )

    def note_callback_discarded(self, key: str, reason_code: str) -> None:
        self._finish_diagnostic_callback("callback.discarded", key, reason_code)

    def _finish_diagnostic_callback(
        self,
        phase: str,
        key: str,
        reason_code: str | None = None,
    ) -> None:
        request_id = self._diagnostic_pending_request_ids.pop(key, None)
        if request_id is not None:
            log_thread_list_diagnostic(
                phase,
                request_id=request_id,
                callback_key=key,
                reason_code=reason_code,
            )

    def _request_thread_list_json(
        self,
        get_json: Callable[..., object],
        *,
        key: str,
        query: Mapping[str, object],
    ) -> bool:
        request_id = new_thread_list_request_id()
        if request_id is None:
            return bool(get_json("/ui-api/threads", key=key, query=query))
        previous_request_id = self._diagnostic_pending_request_ids.get(key)
        self._diagnostic_pending_request_ids[key] = request_id
        try:
            requested = bool(
                get_json(
                    "/ui-api/threads",
                    key=key,
                    query=query,
                    diagnostic_request_id=request_id,
                )
            )
        except Exception:
            if previous_request_id is None:
                self._diagnostic_pending_request_ids.pop(key, None)
            else:
                self._diagnostic_pending_request_ids[key] = previous_request_id
            raise
        if not requested:
            if previous_request_id is None:
                self._diagnostic_pending_request_ids.pop(key, None)
            else:
                self._diagnostic_pending_request_ids[key] = previous_request_id
            return False
        if key == "active-threads":
            self._diagnostic_active_request_id = request_id
        elif key in {"threads", "threads-more"}:
            self._diagnostic_normal_request_id = request_id
        return True

    @property
    def retry_count(self) -> int:
        return self._retry_count

    @property
    def external_running_threads(self) -> Mapping[str, Mapping[str, object]]:
        return MappingProxyType(
            {
                thread_id: MappingProxyType(dict(thread))
                for thread_id, thread in self._external_running_threads.items()
            }
        )

    @property
    def load_state(self) -> ThreadListLoadState:
        return ThreadListLoadState(
            has_successful_snapshot=self._has_thread_snapshot,
            request_pending=self._thread_request_pending or self._thread_more_pending,
            last_request_failed=self._thread_list_failed,
        )

    def has_display_thread(self, thread_id: str) -> bool:
        return any(row.get("id") == thread_id for row in self._display_threads()) or (
            thread_id in self._external_running_threads
        )

    def request_threads(self) -> bool:
        if self._is_closing():
            return False
        get_json = getattr(self._api_client, "get_json", None)
        if not callable(get_json):
            return False
        requested = self._request_thread_list_json(
            get_json,
            key="threads",
            query={"limit": _THREAD_LIST_LIMIT},
        )
        if requested:
            self._thread_request_pending = True
        active_requested = False
        if not self._active_request_pending:
            active_requested = self._request_thread_list_json(
                get_json,
                key="active-threads",
                query={"limit": _THREAD_LIST_LIMIT, "running_only": True},
            )
        if active_requested:
            self._active_request_pending = True
            self._terminal_since_active_request.clear()
        return requested

    def load_more_threads(self) -> bool:
        if (
            self._is_closing()
            or self._thread_request_pending
            or self._thread_more_pending
            or self._next_cursor is None
        ):
            return False
        get_json = getattr(self._api_client, "get_json", None)
        if not callable(get_json):
            return False
        requested = self._request_thread_list_json(
            get_json,
            key="threads-more",
            query={"limit": _THREAD_LIST_LIMIT, "cursor": self._next_cursor},
        )
        if requested:
            self._thread_more_pending = True
            self.render_current_thread_list()
        return requested

    def mark_thread_list_failed(
        self,
        *,
        key: str = "threads",
        reason_code: str = "request_failed",
    ) -> bool:
        if self._is_closing():
            self._finish_diagnostic_callback("callback.discarded", key, "closing")
            return False
        self._thread_request_pending = False
        self._thread_more_pending = False
        self._thread_list_failed = True
        self._finish_diagnostic_callback("callback.applied", key, reason_code)
        return True

    def mark_active_thread_list_failed(self, *, reason_code: str = "request_failed") -> bool:
        if self._is_closing():
            self._finish_diagnostic_callback("callback.discarded", "active-threads", "closing")
            return False
        self._active_request_pending = False
        self._terminal_since_active_request.clear()
        self._finish_diagnostic_callback("callback.applied", "active-threads", reason_code)
        return True

    def apply_thread_list(self, payload: object) -> bool:
        if self._is_closing():
            self._finish_diagnostic_callback("callback.discarded", "threads", "closing")
            return False
        rows = payload.get("threads") if isinstance(payload, Mapping) else None
        if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
            self._thread_request_pending = False
            self._thread_list_failed = True
            self._finish_diagnostic_callback("callback.discarded", "threads", "invalid_payload")
            return False
        next_cursor = payload.get("next_cursor") if isinstance(payload, Mapping) else None
        if next_cursor is not None and not isinstance(next_cursor, str):
            self._thread_request_pending = False
            self._thread_list_failed = True
            self._finish_diagnostic_callback("callback.discarded", "threads", "invalid_payload")
            return False
        self._preserve_selected_row(rows)
        self._threads = tuple(self._unique_rows(rows))
        self._next_cursor = next_cursor
        external_rows = payload.get("external_threads") if isinstance(payload, Mapping) else None
        if isinstance(external_rows, list):
            indexed = {
                row["id"]: row
                for row in external_rows
                if isinstance(row, Mapping) and isinstance(row.get("id"), str)
            }
            self._replace_external_running_threads(validate_external_running_threads(indexed))
        self._has_thread_snapshot = True
        self._thread_request_pending = False
        self._thread_list_failed = False
        self._retain_selected_only()
        self._finish_diagnostic_callback("callback.applied", "threads")
        self._sync_thread_statuses()
        self.render_current_thread_list()
        return True

    def apply_more_thread_list(self, payload: object) -> bool:
        if self._is_closing():
            self._finish_diagnostic_callback("callback.discarded", "threads-more", "closing")
            return False
        rows = payload.get("threads") if isinstance(payload, Mapping) else None
        next_cursor = payload.get("next_cursor") if isinstance(payload, Mapping) else None
        if (
            not isinstance(rows, list)
            or any(not isinstance(row, Mapping) for row in rows)
            or (next_cursor is not None and not isinstance(next_cursor, str))
        ):
            self._thread_more_pending = False
            self._thread_list_failed = True
            self._finish_diagnostic_callback(
                "callback.discarded", "threads-more", "invalid_payload"
            )
            return False
        self._threads = tuple(self._unique_rows((*self._threads, *rows)))
        self._next_cursor = next_cursor
        self._thread_more_pending = False
        self._thread_list_failed = False
        self._has_thread_snapshot = True
        self._retain_selected_only()
        self._finish_diagnostic_callback("callback.applied", "threads-more")
        self._sync_thread_statuses()
        self.render_current_thread_list()
        return True

    def apply_active_thread_list(self, payload: object) -> bool:
        if self._is_closing():
            self._finish_diagnostic_callback("callback.discarded", "active-threads", "closing")
            return False
        rows = payload.get("threads") if isinstance(payload, Mapping) else None
        if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
            self._active_request_pending = False
            self._terminal_since_active_request.clear()
            self._finish_diagnostic_callback(
                "callback.discarded", "active-threads", "invalid_payload"
            )
            return False
        selected_thread_id = self._session.selected_thread_id
        previous = self._active_threads
        diagnostics_enabled = console_thread_list_diagnostics_enabled()
        before_thread_ids = (
            tuple(row["id"] for row in self._display_threads() if isinstance(row.get("id"), str))
            if diagnostics_enabled
            else ()
        )
        suppressed_thread_ids: list[str] = []
        if diagnostics_enabled:
            next_active: dict[str, dict[str, object]] = {}
            for row in rows:
                thread_id = row.get("id")
                if not isinstance(thread_id, str):
                    continue
                suppression_reason = self._active_row_suppression_reason(row)
                if suppression_reason is not None:
                    suppressed_thread_ids.append(thread_id)
                    current_execution = row.get("current_execution")
                    turn_id = (
                        current_execution.get("turn_id")
                        if isinstance(current_execution, Mapping)
                        else None
                    )
                    state = (
                        current_execution.get("state")
                        if isinstance(current_execution, Mapping)
                        else None
                    )
                    log_thread_list_diagnostic(
                        "active.suppressed",
                        request_id=self._diagnostic_active_request_id,
                        callback_key="active-threads",
                        thread_id=thread_id,
                        turn_id=turn_id,
                        state=state,
                        reason_code=suppression_reason,
                    )
                    continue
                next_active[thread_id] = dict(row)
        else:
            next_active = {
                row["id"]: dict(row)
                for row in rows
                if isinstance(row.get("id"), str) and not self._active_row_suppressed(row)
            }
        if (
            isinstance(selected_thread_id, str)
            and selected_thread_id in previous
            and selected_thread_id not in next_active
            and not any(row.get("id") == selected_thread_id for row in self._threads)
        ):
            self._retained_threads[selected_thread_id] = dict(previous[selected_thread_id])
        self._active_threads = next_active
        self._retain_selected_only()
        external_rows = payload.get("external_threads") if isinstance(payload, Mapping) else None
        if isinstance(external_rows, list):
            indexed = {
                row["id"]: row
                for row in external_rows
                if isinstance(row, Mapping) and isinstance(row.get("id"), str)
            }
            self._replace_external_running_threads(validate_external_running_threads(indexed))
        self._active_request_pending = False
        self._terminal_since_active_request.clear()
        self._has_thread_snapshot = True
        if diagnostics_enabled:
            after_thread_ids = tuple(
                row["id"] for row in self._display_threads() if isinstance(row.get("id"), str)
            )
            active_rows_list: list[dict[str, str]] = []
            for thread_id, row in next_active.items():
                active_row = {"thread_id": thread_id}
                turn_id = self._row_turn_id(row)
                if turn_id is not None:
                    active_row["turn_id"] = turn_id
                current_execution = row.get("current_execution")
                state = (
                    current_execution.get("state")
                    if isinstance(current_execution, Mapping)
                    else None
                )
                if isinstance(state, str):
                    active_row["state"] = state
                active_rows_list.append(active_row)
            log_thread_list_diagnostic(
                "active.merge",
                request_id=self._diagnostic_active_request_id,
                callback_key="active-threads",
                input_thread_ids=tuple(
                    thread_id for row in rows if isinstance((thread_id := row.get("id")), str)
                ),
                before_thread_ids=before_thread_ids,
                after_thread_ids=after_thread_ids,
                suppressed_thread_ids=tuple(suppressed_thread_ids),
                active_rows=tuple(active_rows_list),
                row_count=len(rows),
                active_count=len(next_active),
            )
        self._finish_diagnostic_callback("callback.applied", "active-threads")
        self._sync_thread_statuses()
        self.render_current_thread_list()
        return True

    def apply_external_running_threads(self, payload: object) -> bool:
        if self._is_closing() or not isinstance(payload, Mapping):
            return False
        threads = validate_external_running_threads(payload)
        return self._replace_external_running_threads(threads)

    def _replace_external_running_threads(
        self, threads: Mapping[str, Mapping[str, object]]
    ) -> bool:
        if threads == self._external_running_threads:
            return False
        self._external_running_threads = {
            thread_id: dict(thread) for thread_id, thread in threads.items()
        }
        if self._can_render_thread_list() and not self._is_closing():
            self._render_external_running_threads(self.external_running_threads)
            self._external_view_dirty = False
        else:
            self._external_view_dirty = True
        return True

    def render_current_thread_list(self) -> bool:
        closing = self._is_closing()
        can_render = not closing and self._can_render_thread_list()
        render_gate = "closing" if closing else "open" if can_render else "page_hidden"
        log_thread_list_diagnostic(
            "render.gate",
            normal_request_id=self._diagnostic_normal_request_id,
            active_request_id=self._diagnostic_active_request_id,
            render_gate=render_gate,
            reason_code="closing" if closing else "page_hidden" if not can_render else None,
        )
        if closing or not can_render:
            return False
        session = self._session.snapshot()
        if console_thread_list_diagnostics_enabled():
            session_rows = tuple(
                {"thread_id": thread_id, "state": state}
                for thread_id, state in session.thread_turn_statuses.items()
            )
            log_thread_list_diagnostic(
                "session.snapshot",
                normal_request_id=self._diagnostic_normal_request_id,
                active_request_id=self._diagnostic_active_request_id,
                session_active_ids=tuple(sorted(session.active_thread_ids)),
                session_rows=session_rows,
                session_active_count=len(session.active_thread_ids),
            )
        if self._external_view_dirty:
            self._render_external_running_threads(self.external_running_threads)
            self._external_view_dirty = False
        self._render_thread_list(
            ThreadListProjection(
                threads=tuple(self._display_threads()),
                session=session,
                project_names=MappingProxyType(dict(self._read_project_names())),
                has_more_threads=self._next_cursor is not None,
                loading_more_threads=self._thread_more_pending,
                normal_request_id=self._diagnostic_normal_request_id,
                active_request_id=self._diagnostic_active_request_id,
            )
        )
        return True

    @staticmethod
    def _unique_rows(rows: Iterable[Mapping[str, object]]) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        indexes: dict[str, int] = {}
        for row in rows:
            copied = dict(row)
            thread_id = copied.get("id")
            if not isinstance(thread_id, str):
                result.append(copied)
                continue
            index = indexes.get(thread_id)
            if index is None:
                indexes[thread_id] = len(result)
                result.append(copied)
            else:
                merged = dict(result[index])
                merged.update(copied)
                result[index] = merged
        return result

    def _display_threads(self) -> list[dict[str, object]]:
        return self._unique_rows(
            (
                *self._threads,
                *self._retained_threads.values(),
                *self._active_threads.values(),
            )
        )

    def _preserve_selected_row(self, incoming_rows: Iterable[Mapping[str, object]]) -> None:
        selected_thread_id = self._session.selected_thread_id
        if not isinstance(selected_thread_id, str):
            self._retained_threads.clear()
            return
        if any(row.get("id") == selected_thread_id for row in incoming_rows):
            self._retained_threads.pop(selected_thread_id, None)
            return
        if selected_thread_id in self._active_threads:
            self._retained_threads.pop(selected_thread_id, None)
            return
        selected = next(
            (row for row in self._display_threads() if row.get("id") == selected_thread_id),
            None,
        )
        if selected is not None:
            self._retained_threads[selected_thread_id] = selected
        self._retain_selected_only()

    def _retain_selected_only(self) -> None:
        selected_thread_id = self._session.selected_thread_id
        self._retained_threads = {
            thread_id: thread
            for thread_id, thread in self._retained_threads.items()
            if thread_id == selected_thread_id
            and not any(row.get("id") == thread_id for row in self._threads)
            and thread_id not in self._active_threads
        }

    def _sync_thread_statuses(self) -> None:
        preserved_thread_ids = set(self._external_running_threads) | set(self._active_threads)
        selected_thread_id = self._session.selected_thread_id
        if selected_thread_id is not None:
            preserved_thread_ids.add(selected_thread_id)
        snapshot = self._session.merge_thread_list_statuses(
            self._display_threads(),
            self._observe_thread_status,
            preserve_thread_ids=preserved_thread_ids,
        )
        if console_thread_list_diagnostics_enabled():
            log_thread_list_diagnostic(
                "session.snapshot",
                normal_request_id=self._diagnostic_normal_request_id,
                active_request_id=self._diagnostic_active_request_id,
                session_active_ids=tuple(sorted(snapshot.active_thread_ids)),
                session_rows=tuple(
                    {"thread_id": thread_id, "state": state}
                    for thread_id, state in snapshot.thread_turn_statuses.items()
                ),
                session_active_count=len(snapshot.active_thread_ids),
            )

    def apply_global_activity(self, generation: int, payload: object) -> bool:
        if self._is_closing() or generation != self._stream_generation():
            return False
        if isinstance(payload, Mapping) and payload.get("type") == "external_threads":
            self.apply_external_running_threads(payload.get("threads", {}))
            return True
        self.update_thread_status_from_activity(payload)
        self._notify_activity(payload)
        return True

    def update_thread_status_from_activity(self, payload: object) -> bool:
        observation = classify_activity_thread_status(payload)
        if observation is None:
            return False
        thread_id, status = observation
        turn_id = self._activity_turn_id(payload)
        is_terminal = status in {"completed", "failed", "interrupted", "error"}
        if self._active_request_pending:
            if is_terminal:
                terminal_turn_ids = self._terminal_since_active_request.setdefault(thread_id, set())
                if turn_id is not None:
                    terminal_turn_ids.add(turn_id)
            elif turn_id is None:
                # Keep the pre-identity behavior for activity that cannot identify a turn.
                self._terminal_since_active_request.pop(thread_id, None)

        active = self._active_threads.get(thread_id)
        if active is None:
            active = next(
                (row for row in reversed(self._threads) if row.get("id") == thread_id), None
            )
        if is_terminal and active is not None and self._terminal_turn_differs(active, turn_id):
            return True

        self._update_thread_activity(thread_id, status)
        if console_thread_list_diagnostics_enabled():
            snapshot = self._session.snapshot()
            log_thread_list_diagnostic(
                "session.snapshot",
                normal_request_id=self._diagnostic_normal_request_id,
                active_request_id=self._diagnostic_active_request_id,
                session_active_ids=tuple(sorted(snapshot.active_thread_ids)),
                session_rows=tuple(
                    {"thread_id": current_id, "state": state}
                    for current_id, state in snapshot.thread_turn_statuses.items()
                ),
                session_active_count=len(snapshot.active_thread_ids),
            )
        if is_terminal:
            active = self._active_threads.pop(thread_id, None)
            if (
                active is not None
                and thread_id == self._session.selected_thread_id
                and not any(row.get("id") == thread_id for row in self._threads)
            ):
                retained = dict(active)
                for key in ("status", "runtime_status", "current_execution"):
                    retained.pop(key, None)
                self._retained_threads[thread_id] = retained
            self._retain_selected_only()
            if active is not None:
                self.render_current_thread_list()
        return True

    @staticmethod
    def _activity_turn_id(payload: object) -> str | None:
        turn_id = payload.get("turn_id") if isinstance(payload, Mapping) else None
        return turn_id if isinstance(turn_id, str) and turn_id else None

    @staticmethod
    def _row_turn_id(row: Mapping[str, object]) -> str | None:
        current_execution = row.get("current_execution")
        turn_id = (
            current_execution.get("turn_id") if isinstance(current_execution, Mapping) else None
        )
        return turn_id if isinstance(turn_id, str) and turn_id else None

    @classmethod
    def _terminal_turn_differs(
        cls, row: Mapping[str, object], terminal_turn_id: str | None
    ) -> bool:
        row_turn_id = cls._row_turn_id(row)
        return (
            terminal_turn_id is not None
            and row_turn_id is not None
            and terminal_turn_id != row_turn_id
        )

    def _active_row_suppressed(self, row: Mapping[str, object]) -> bool:
        return self._active_row_suppression_reason(row) is not None

    def _active_row_suppression_reason(self, row: Mapping[str, object]) -> str | None:
        thread_id = row.get("id")
        terminal_turn_ids = (
            self._terminal_since_active_request.get(thread_id)
            if isinstance(thread_id, str)
            else None
        )
        if terminal_turn_ids is None:
            return None
        turn_id = self._row_turn_id(row)
        if turn_id is None:
            return "terminal_turn_missing"
        current_execution = row.get("current_execution")
        if (
            not isinstance(current_execution, Mapping)
            or current_execution.get("evidence") != "live"
        ):
            return "non_live_execution"
        return "terminal_turn_match" if turn_id in terminal_turn_ids else None

    def start_global_stream(self) -> bool:
        if self._is_closing():
            return False
        start = getattr(self._api_client, "start_global_stream", None)
        if not callable(start):
            return False
        start(self._stream_generation())
        self._global_stream_active = True
        return True

    def apply_global_stream_state(self, generation: int, state: str) -> bool:
        if self._is_closing() or generation != self._stream_generation():
            return False
        if state == "connected":
            self._retry_count = 0
            self._retry_count_changed(0)
            self._stop_retry_timer()
        elif state == "disconnected":
            if not self._has_external_thread_monitor():
                self.apply_external_running_threads({})
            delay_ms = min(
                _GLOBAL_STREAM_RETRY_INITIAL_MS * (2 ** min(self._retry_count, 5)),
                _GLOBAL_STREAM_RETRY_MAX_MS,
            )
            self._start_retry_timer(delay_ms)
        return True

    def retry_global_stream(self) -> bool:
        if self._is_closing():
            return False
        self._retry_count += 1
        self._retry_count_changed(self._retry_count)
        self.start_global_stream()
        return True

    def stop_global_stream(self) -> None:
        self._stop_retry_timer()
        if not self._global_stream_active:
            return
        stop = getattr(self._api_client, "stop_global_stream", None)
        if callable(stop):
            stop()
        self._global_stream_active = False
