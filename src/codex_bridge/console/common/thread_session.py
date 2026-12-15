from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

ACTIVE_TURN_STATES = frozenset({"in_progress", "needs_approval", "needs_input", "needs_user_input"})


@dataclass(frozen=True, slots=True)
class ThreadSessionSnapshot:
    selected_thread_id: str | None
    selection_generation: int
    thread_turn_statuses: Mapping[str, str]
    active_thread_ids: frozenset[str]


class ThreadSession:
    """Owns the current thread selection and observed thread activity state."""

    def __init__(self) -> None:
        self._selected_thread_id: str | None = None
        self._selection_generation = 0
        self._thread_turn_statuses: dict[str, str] = {}
        self._active_thread_ids: set[str] = set()

    @property
    def selected_thread_id(self) -> str | None:
        return self._selected_thread_id

    @selected_thread_id.setter
    def selected_thread_id(self, value: str | None) -> None:
        self._selected_thread_id = value

    @property
    def selection_generation(self) -> int:
        return self._selection_generation

    @selection_generation.setter
    def selection_generation(self, value: int) -> None:
        self._selection_generation = value

    @property
    def thread_turn_statuses(self) -> dict[str, str]:
        return self._thread_turn_statuses

    @property
    def active_thread_ids(self) -> set[str]:
        return self._active_thread_ids

    def select_thread(self, thread_id: str | None) -> int:
        self._selection_generation += 1
        self._selected_thread_id = thread_id
        return self._selection_generation

    def replace_thread_turn_statuses(self, statuses: Mapping[str, str]) -> None:
        self._thread_turn_statuses = dict(statuses)

    def replace_active_thread_ids(self, thread_ids: Iterable[str]) -> None:
        self._active_thread_ids = set(thread_ids)

    def merge_thread_list_statuses(
        self,
        threads: Iterable[Mapping[str, object]],
        observe_status: Callable[[Mapping[str, object]], tuple[bool, str | None]],
        *,
        preserve_thread_ids: Iterable[str] = (),
    ) -> ThreadSessionSnapshot:
        rows = tuple(threads)
        thread_ids = {
            thread_id for thread in rows if isinstance((thread_id := thread.get("id")), str)
        }
        thread_ids.update(preserve_thread_ids)
        statuses = {
            thread_id: state
            for thread_id, state in self._thread_turn_statuses.items()
            if thread_id in thread_ids
        }
        for thread in rows:
            thread_id = thread.get("id")
            if not isinstance(thread_id, str):
                continue
            observed, state = observe_status(thread)
            if observed:
                if state is None:
                    statuses.pop(thread_id, None)
                else:
                    statuses[thread_id] = state
        self._thread_turn_statuses = statuses
        self._active_thread_ids = {
            thread_id for thread_id, state in statuses.items() if state in ACTIVE_TURN_STATES
        }
        return self.snapshot()

    def set_thread_active(self, thread_id: str, active: bool) -> None:
        if active:
            self._active_thread_ids.add(thread_id)
        else:
            self._active_thread_ids.discard(thread_id)

    def update_thread_activity(self, thread_id: str, state: str) -> None:
        if state in ACTIVE_TURN_STATES:
            self._thread_turn_statuses[thread_id] = state
            self._active_thread_ids.add(thread_id)
        else:
            self._thread_turn_statuses.pop(thread_id, None)
            self._active_thread_ids.discard(thread_id)

    @staticmethod
    def parse_selection_key(key: str) -> tuple[int, str] | None:
        parts = key.split(":", 2)
        if len(parts) != 3 or parts[0] != "selection":
            return None
        try:
            return int(parts[1]), parts[2]
        except ValueError:
            return None

    def current_selection(self, key: str) -> tuple[int, str] | None:
        parsed = self.parse_selection_key(key)
        if parsed is None or parsed[0] != self._selection_generation:
            return None
        return parsed

    def snapshot(self) -> ThreadSessionSnapshot:
        return ThreadSessionSnapshot(
            selected_thread_id=self._selected_thread_id,
            selection_generation=self._selection_generation,
            thread_turn_statuses=MappingProxyType(dict(self._thread_turn_statuses)),
            active_thread_ids=frozenset(self._active_thread_ids),
        )
