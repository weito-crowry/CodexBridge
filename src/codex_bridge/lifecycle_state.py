from __future__ import annotations

from collections.abc import Callable
from typing import Literal

BridgeLifecycleValue = Literal["starting", "ready", "stopping", "failed", "stopped"]
_LIFECYCLE_VALUES = frozenset({"starting", "ready", "stopping", "failed", "stopped"})


class BridgeLifecycleState:
    """One lifecycle value shared by the outer MCP app and inner UI app."""

    def __init__(self, initial_state: BridgeLifecycleValue = "stopped") -> None:
        self._state = initial_state
        self._listeners: list[Callable[[BridgeLifecycleValue], None]] = []

    @property
    def state(self) -> BridgeLifecycleValue:
        return self._state

    def update(self, state: BridgeLifecycleValue) -> bool:
        if state not in _LIFECYCLE_VALUES:
            raise ValueError("invalid Bridge lifecycle state")
        if self._state == "failed" and state != "failed":
            return False
        self._state = state
        for listener in tuple(self._listeners):
            listener(state)
        return True

    def subscribe(self, listener: Callable[[BridgeLifecycleValue], None]) -> None:
        self._listeners.append(listener)
        listener(self._state)
