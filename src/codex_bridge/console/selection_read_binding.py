from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote

from .common.thread_session import ThreadSession


class SelectionJsonClient(Protocol):
    def get_json(
        self,
        path: str,
        *,
        key: str,
        query: Mapping[str, object] | None = None,
    ) -> bool: ...

    def abort_json_group(self, prefix: str) -> None: ...


@dataclass(frozen=True, slots=True)
class _SelectionRequestContext:
    selection_generation: int
    bridge_generation: int


class SelectionReadBinding:
    """Shared selected-thread request and response boundary for V1 and V2."""

    def __init__(
        self,
        client: SelectionJsonClient,
        session: ThreadSession,
        *,
        bridge_generation: Callable[[], int],
        is_closing: Callable[[], bool],
        allow_untracked_responses: bool = True,
    ) -> None:
        self._client = client
        self._session = session
        self._bridge_generation = bridge_generation
        self._is_closing = is_closing
        self._allow_untracked_responses = allow_untracked_responses
        self._observed_bridge_generation = bridge_generation()
        self._pending_requests: dict[str, _SelectionRequestContext] = {}
        self._bridge_generation_changed: Callable[[int, int], None] | None = None

    def set_bridge_generation_changed_handler(self, callback: Callable[[int, int], None]) -> None:
        self._bridge_generation_changed = callback

    def synchronize_bridge_generation(self) -> bool:
        """Apply a runtime-observed bridge generation change before another response arrives."""
        return self._observe_bridge_generation()

    def thread_path(self, suffix: str = "") -> str:
        thread_id = self._session.selected_thread_id
        if thread_id is None:
            raise AssertionError("no selected thread")
        return f"/ui-api/threads/{quote(thread_id, safe='')}{suffix}"

    def get_json(
        self,
        path: str,
        *,
        key: str,
        query: Mapping[str, object] | None = None,
    ) -> bool:
        if not key.startswith("selection:"):
            return self._client.get_json(path, key=key, query=query)
        if self._observe_bridge_generation():
            return False
        selection = self._session.current_selection(key)
        if self._is_closing() or selection is None or self._session.selected_thread_id is None:
            return False
        context = _SelectionRequestContext(selection[0], self._observed_bridge_generation)
        if key in self._pending_requests:
            accepted = self._client.get_json(path, key=key, query=query)
            if accepted:
                self._pending_requests[key] = context
            return accepted
        self._pending_requests[key] = context
        accepted = self._client.get_json(path, key=key, query=query)
        if not accepted and self._pending_requests.get(key) == context:
            self._pending_requests.pop(key, None)
        return accepted

    def request_snapshot(
        self,
        generation: int,
        request_history_snapshot: Callable[[int], None],
    ) -> None:
        if not self._can_request(generation):
            return
        prefix = f"selection:{generation}:"
        self.get_json(self.thread_path(), key=prefix + "detail")
        request_history_snapshot(generation)
        self.request_selected_status()

    def request_refresh(
        self,
        generation: int,
        request_selected_history: Callable[[], None],
    ) -> None:
        if not self._can_request(generation):
            return
        prefix = f"selection:{generation}:"
        self.get_json(self.thread_path(), key=prefix + "detail")
        request_selected_history()
        self.request_selected_status()

    def request_selected_status(self) -> None:
        thread_id = self._session.selected_thread_id
        if thread_id is None or self._is_closing() or self._observe_bridge_generation():
            return
        generation = self._session.selection_generation
        self.get_json(
            self.thread_path("/status"),
            key=f"selection:{generation}:status",
            query={"activity_limit": 50},
        )

    def is_current_response(self, key: str) -> bool:
        if not key.startswith("selection:"):
            return True
        if self._observe_bridge_generation():
            return False
        selection = self._session.current_selection(key)
        if self._is_closing() or selection is None or self._session.selected_thread_id is None:
            self._pending_requests.pop(key, None)
            return False
        context = self._pending_requests.get(key)
        if context is None:
            # Keep direct V1 result fixtures compatible; production reads are tracked by get_json.
            return self._allow_untracked_responses
        if (
            context.selection_generation != selection[0]
            or context.bridge_generation != self._observed_bridge_generation
        ):
            self._pending_requests.pop(key, None)
            return False
        return True

    def finish_response(self, key: str) -> None:
        self._pending_requests.pop(key, None)

    def abort_selection_requests(self) -> None:
        self._client.abort_json_group("selection:")
        self._pending_requests.clear()

    def _can_request(self, generation: int) -> bool:
        if self._observe_bridge_generation():
            return False
        return (
            not self._is_closing()
            and self._session.selected_thread_id is not None
            and generation == self._session.selection_generation
        )

    def _observe_bridge_generation(self) -> bool:
        generation = self._bridge_generation()
        previous = self._observed_bridge_generation
        if generation == previous:
            return False
        self._observed_bridge_generation = generation
        self.abort_selection_requests()
        callback = self._bridge_generation_changed
        if callback is not None:
            callback(previous, generation)
        return True
