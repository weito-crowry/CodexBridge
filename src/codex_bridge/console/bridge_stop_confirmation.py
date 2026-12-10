from __future__ import annotations

from collections.abc import Callable
from time import monotonic
from typing import Protocol

_STOP_CONFIRMATION_TIMEOUT_SECONDS = 10.0
_POST_TERMINATION_TIMEOUT_SECONDS = 10.0


class StopConfirmationTimer(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...


class BridgeStopConfirmationCoordinator:
    def __init__(
        self,
        timer: StopConfirmationTimer,
        *,
        on_confirmed: Callable[[], None],
        on_timed_out: Callable[[], None],
        request_health: Callable[[], None],
        poll_managed_process: Callable[[bool], bool] | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._timer = timer
        self._on_confirmed = on_confirmed
        self._on_timed_out = on_timed_out
        self._request_health = request_health
        self._poll_managed_process = poll_managed_process or (lambda _deadline_reached: False)
        self._clock = clock
        self._active = False
        self._health_unavailable = False
        self._status_unavailable = False
        self._health_ready = False
        self._status_ready = False
        self._health_observed = False
        self._status_observed = False
        self._deadline = 0.0

    @property
    def active(self) -> bool:
        return self._active

    @property
    def health_unavailable(self) -> bool:
        return self._health_unavailable

    @property
    def status_unavailable(self) -> bool:
        return self._status_unavailable

    @property
    def health_ready(self) -> bool:
        return self._health_ready

    @property
    def status_ready(self) -> bool:
        return self._status_ready

    @property
    def health_observed(self) -> bool:
        return self._health_observed

    @property
    def status_observed(self) -> bool:
        return self._status_observed

    @property
    def deadline(self) -> float:
        return self._deadline

    @deadline.setter
    def deadline(self, value: float) -> None:
        self._deadline = value

    def begin(self, *, timeout_seconds: float = _STOP_CONFIRMATION_TIMEOUT_SECONDS) -> None:
        if timeout_seconds <= 0:
            raise ValueError("stop confirmation timeout must be positive")
        if self._active:
            return
        self._active = True
        self._health_unavailable = False
        self._status_unavailable = False
        self._health_ready = False
        self._status_ready = False
        self._health_observed = False
        self._status_observed = False
        self._deadline = self._clock() + timeout_seconds
        self._timer.start()

    def observe_health(self, available: bool, *, ready: bool | None = None) -> None:
        if not self._active:
            return
        self._health_observed = True
        self._health_unavailable = not available
        self._health_ready = available if ready is None else ready
        self.maybe_finish()

    def observe_status(self, available: bool, *, ready: bool | None = None) -> None:
        if not self._active:
            return
        self._status_observed = True
        self._status_unavailable = not available
        self._status_ready = available if ready is None else ready
        self.maybe_finish()

    def maybe_finish(self) -> None:
        # HTTP reachability alone cannot prove that the managed process and listeners stopped.
        return

    def tick(self) -> None:
        if not self._active:
            self._timer.stop()
            return
        now = self._clock()
        deadline_reached = now >= self._deadline
        if self._poll_managed_process(deadline_reached):
            self._deadline = now + _POST_TERMINATION_TIMEOUT_SECONDS
            return
        if not self._active:
            return
        if deadline_reached:
            self.cancel()
            self._on_timed_out()
        else:
            self._request_health()

    def confirm_process_and_ports_stopped(self) -> None:
        if not self._active:
            return
        self.complete()
        self._on_confirmed()

    def cancel(self) -> None:
        self._active = False
        self._health_ready = False
        self._status_ready = False
        self._health_observed = False
        self._status_observed = False
        self._timer.stop()

    def complete(self) -> None:
        self._active = False
        self._health_ready = False
        self._status_ready = False
        self._health_observed = False
        self._status_observed = False
        self._timer.stop()
