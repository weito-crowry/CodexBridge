from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from .usage import CodexUsage, CodexUsageSnapshot

_USAGE_SNAPSHOT_DELAY_MS = 1_000
_USAGE_SNAPSHOT_DEFER_MS = 500
_USAGE_SNAPSHOT_MAX_ENTRIES = 500


class UsageSnapshotTimerPort(Protocol):
    def start(self, interval: int = ..., /) -> None: ...

    def isActive(self) -> bool: ...


@dataclass(frozen=True)
class UsageSnapshotPorts:
    snapshot_timer: Callable[[], UsageSnapshotTimerPort]
    is_closing: Callable[[], bool]
    usage_ready: Callable[[], bool]
    request_in_flight: Callable[[], bool]
    initial_request_pending: Callable[[], bool]
    retry_pending: Callable[[], bool]
    start_usage_request: Callable[[str], bool]
    selected_thread_id: Callable[[], str | None]
    has_timeline_entry_for_turns: Callable[[set[str]], bool]
    render_timeline: Callable[[], None]


class UsageSnapshotStore:
    def __init__(self, ports: UsageSnapshotPorts) -> None:
        self._ports = ports
        self.usage_snapshots: OrderedDict[tuple[str, str], CodexUsageSnapshot | None] = (
            OrderedDict()
        )
        self.pending_turns: set[tuple[str, str]] = set()
        self.request_turns: set[tuple[str, str]] = set()

    def start_timer(self) -> None:
        self._ports.snapshot_timer().start(_USAGE_SNAPSHOT_DELAY_MS)

    def schedule_turn(self, thread_id: str, turn_id: str) -> None:
        key = (thread_id, turn_id)
        if key in self.usage_snapshots:
            return
        self.usage_snapshots[key] = None
        self.pending_turns.add(key)
        while len(self.usage_snapshots) > _USAGE_SNAPSHOT_MAX_ENTRIES:
            oldest, _snapshot = self.usage_snapshots.popitem(last=False)
            self.pending_turns.discard(oldest)
            self.request_turns.discard(oldest)
        if self.pending_turns and not self._ports.snapshot_timer().isActive():
            self.start_timer()

    def on_timeout(self) -> None:
        ports = self._ports
        if ports.is_closing() or not self.pending_turns:
            return
        if ports.request_in_flight() or ports.initial_request_pending() or ports.retry_pending():
            ports.snapshot_timer().start(_USAGE_SNAPSHOT_DEFER_MS)
            return
        if not ports.usage_ready():
            return
        candidates = set(self.pending_turns)
        if not ports.start_usage_request("turn_snapshot"):
            return
        self.request_turns = candidates

    def finish(self, candidates: set[tuple[str, str]], usage: CodexUsage) -> None:
        has_usage = usage.five_hour is not None or usage.weekly is not None
        snapshot = CodexUsageSnapshot(usage, datetime.now().astimezone()) if has_usage else None
        for key in candidates:
            if key in self.usage_snapshots and snapshot is not None:
                self.usage_snapshots[key] = snapshot
            self.pending_turns.discard(key)

        selected_thread_id = self._ports.selected_thread_id()
        snapshot_turn_ids = {
            turn_id
            for thread_id, turn_id in candidates
            if thread_id == selected_thread_id and snapshot is not None
        }
        if snapshot_turn_ids and self._ports.has_timeline_entry_for_turns(snapshot_turn_ids):
            self._ports.render_timeline()
