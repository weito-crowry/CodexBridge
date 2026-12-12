from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .usage import CodexUsage, parse_codex_usage

_USAGE_MAX_ATTEMPTS = 3


class UsageTimerPort(Protocol):
    def start(self, interval: int = ..., /) -> None: ...

    def stop(self) -> None: ...

    def isActive(self) -> bool: ...


class UsageRequestClientPort(Protocol):
    def get_json(self, path: str, *, key: str) -> bool: ...

    def abort_json_group(self, group: str) -> None: ...


class UsageSnapshotRequestPort(Protocol):
    pending_turns: set[tuple[str, str]]
    request_turns: set[tuple[str, str]]

    def start_timer(self) -> None: ...

    def finish(self, candidates: set[tuple[str, str]], usage: CodexUsage) -> None: ...


@dataclass(frozen=True)
class UsageRequestPorts:
    client: UsageRequestClientPort
    is_closing: Callable[[], bool]
    usage_ready: Callable[[], bool]
    initial_timer: Callable[[], UsageTimerPort]
    retry_timer: Callable[[], UsageTimerPort]
    poll_timer: Callable[[], UsageTimerPort]
    snapshot_timer: Callable[[], UsageTimerPort]
    snapshot: UsageSnapshotRequestPort
    apply_usage: Callable[[object], None]
    apply_failure: Callable[[str], None]
    record_usage_history: Callable[[], None]


class UsageRequestCoordinator:
    def __init__(self, ports: UsageRequestPorts) -> None:
        self._ports = ports
        self._sequence_active = False
        self._attempts = 0
        self._request_in_flight = False
        self._request_mode: str | None = None

    @property
    def sequence_active(self) -> bool:
        return self._sequence_active

    @sequence_active.setter
    def sequence_active(self, value: bool) -> None:
        self._sequence_active = value

    @property
    def attempts(self) -> int:
        return self._attempts

    @attempts.setter
    def attempts(self, value: int) -> None:
        self._attempts = value

    @property
    def request_in_flight(self) -> bool:
        return self._request_in_flight

    @request_in_flight.setter
    def request_in_flight(self, value: bool) -> None:
        self._request_in_flight = value

    @property
    def request_mode(self) -> str | None:
        return self._request_mode

    @request_mode.setter
    def request_mode(self, value: str | None) -> None:
        self._request_mode = value

    def request_usage(self, *, force: bool = False) -> None:
        ports = self._ports
        if ports.is_closing():
            return
        if force:
            if self._request_in_flight:
                return
            ports.initial_timer().stop()
            ports.retry_timer().stop()
            self._sequence_active = False
            self._attempts = 0
            self._request_mode = "manual"
            self.start_request("manual")
            return
        self.start_request("initial")

    def begin_sequence(self) -> None:
        ports = self._ports
        self._sequence_active = True
        self._attempts = 0
        if not self._request_in_flight:
            self._request_mode = None
        ports.initial_timer().start()
        ports.retry_timer().stop()
        ports.poll_timer().start()
        if ports.snapshot.pending_turns and not ports.snapshot_timer().isActive():
            ports.snapshot.start_timer()

    def invalidate_sequence(self) -> None:
        ports = self._ports
        self._sequence_active = False
        self._attempts = 0
        ports.initial_timer().stop()
        ports.retry_timer().stop()
        ports.poll_timer().stop()
        ports.snapshot_timer().stop()
        if self._request_in_flight:
            ports.client.abort_json_group("usage")
        if self._request_mode == "turn_snapshot":
            ports.snapshot.request_turns.clear()
        self._request_in_flight = False
        self._request_mode = None

    def start_request(self, mode: str) -> bool:
        ports = self._ports
        if ports.is_closing() or self._request_in_flight:
            return False
        if mode != "manual" and not ports.usage_ready():
            return False
        if mode == "initial":
            if not self._sequence_active or self._attempts >= _USAGE_MAX_ATTEMPTS:
                return False
            self._attempts += 1
        if ports.client.get_json("/ui-api/account/rate-limits", key="usage"):
            self._request_in_flight = True
            self._request_mode = mode
            return True
        elif mode == "initial":
            self._attempts -= 1
        return False

    def initial_timeout(self) -> None:
        self._ports.initial_timer().stop()
        self.start_request("initial")

    def retry_timeout(self) -> None:
        self._ports.retry_timer().stop()
        if self._sequence_active:
            self.start_request("initial")

    def poll_timeout(self) -> None:
        if self._ports.usage_ready():
            self.start_request("periodic")

    def apply_result(self, payload: object) -> None:
        ports = self._ports
        mode = self._request_mode
        snapshot_candidates = (
            set(ports.snapshot.request_turns) if mode == "turn_snapshot" else set()
        )
        self._request_in_flight = False
        self._request_mode = None
        ports.snapshot.request_turns.clear()
        if mode != "turn_snapshot":
            self._sequence_active = False
            ports.initial_timer().stop()
            ports.retry_timer().stop()
        if ports.usage_ready():
            ports.poll_timer().start()
        if mode == "turn_snapshot":
            snapshot_usage = parse_codex_usage(payload)
            ports.snapshot.finish(snapshot_candidates, snapshot_usage)
        else:
            ports.apply_usage(payload)
            ports.record_usage_history()

    def apply_error(self, message: str) -> None:
        ports = self._ports
        if not self._request_in_flight:
            return
        mode = self._request_mode
        snapshot_candidates = (
            set(ports.snapshot.request_turns) if mode == "turn_snapshot" else set()
        )
        self._request_in_flight = False
        self._request_mode = None
        ports.snapshot.request_turns.clear()
        ports.apply_failure(message)
        if mode == "turn_snapshot":
            for candidate in snapshot_candidates:
                ports.snapshot.pending_turns.discard(candidate)
            if ports.snapshot.pending_turns and not ports.snapshot_timer().isActive():
                ports.snapshot.start_timer()
        if mode != "turn_snapshot":
            if (
                mode == "initial"
                and self._sequence_active
                and ports.usage_ready()
                and self._attempts < _USAGE_MAX_ATTEMPTS
            ):
                ports.retry_timer().start()
            else:
                self._sequence_active = False
