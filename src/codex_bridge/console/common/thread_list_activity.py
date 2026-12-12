from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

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
        self._external_running_threads: dict[str, dict[str, object]] = {}
        self._external_view_dirty = False
        self._retry_count = 0
        self._global_stream_active = False
        self._has_thread_snapshot = False
        self._thread_request_pending = False
        self._thread_list_failed = False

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
            request_pending=self._thread_request_pending,
            last_request_failed=self._thread_list_failed,
        )

    def has_display_thread(self, thread_id: str) -> bool:
        return any(row.get("id") == thread_id for row in self._threads) or (
            thread_id in self._external_running_threads
        )

    def request_threads(self) -> bool:
        if self._is_closing():
            return False
        get_json = getattr(self._api_client, "get_json", None)
        if not callable(get_json):
            return False
        requested = bool(
            get_json(
                "/ui-api/threads",
                key="threads",
                query={"limit": _THREAD_LIST_LIMIT},
            )
        )
        if requested:
            self._thread_request_pending = True
        return requested

    def mark_thread_list_failed(self) -> bool:
        if self._is_closing():
            return False
        self._thread_request_pending = False
        self._thread_list_failed = True
        return True

    def apply_thread_list(self, payload: object) -> bool:
        if self._is_closing():
            return False
        rows = payload.get("threads") if isinstance(payload, Mapping) else None
        if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
            self.mark_thread_list_failed()
            return False
        self._threads = tuple(dict(row) for row in rows)
        external_rows = payload.get("external_threads") if isinstance(payload, Mapping) else None
        if isinstance(external_rows, list):
            indexed = {
                row["id"]: row
                for row in external_rows
                if isinstance(row, Mapping) and isinstance(row.get("id"), str)
            }
            self._replace_external_running_threads(validate_external_running_threads(indexed))

        preserved_thread_ids = set(self._external_running_threads)
        selected_thread_id = self._session.selected_thread_id
        if selected_thread_id is not None:
            preserved_thread_ids.add(selected_thread_id)
        self._session.merge_thread_list_statuses(
            self._threads,
            self._observe_thread_status,
            preserve_thread_ids=preserved_thread_ids,
        )
        self._has_thread_snapshot = True
        self._thread_request_pending = False
        self._thread_list_failed = False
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
        if self._is_closing() or not self._can_render_thread_list():
            return False
        if self._external_view_dirty:
            self._render_external_running_threads(self.external_running_threads)
            self._external_view_dirty = False
        self._render_thread_list(
            ThreadListProjection(
                threads=self._threads,
                session=self._session.snapshot(),
                project_names=MappingProxyType(dict(self._read_project_names())),
            )
        )
        return True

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
        self._update_thread_activity(*observation)
        return True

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
