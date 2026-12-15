from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING

from .usage import CodexUsage, CodexUsageSnapshot

if TYPE_CHECKING:
    from .main_window import MainWindow


def usage_ready(window: MainWindow) -> bool:
    return window._bridge_ready and window._app_server_ready


def usage(window: MainWindow) -> CodexUsage:
    return window._usage_presentation.usage


def usage_refresh_error(window: MainWindow) -> str | None:
    return window._usage_presentation.refresh_error


def usage_sequence_active(window: MainWindow) -> bool:
    return window._usage_requests.sequence_active


def set_usage_sequence_active(window: MainWindow, value: bool) -> None:
    window._usage_requests.sequence_active = value


def usage_attempts(window: MainWindow) -> int:
    return window._usage_requests.attempts


def set_usage_attempts(window: MainWindow, value: int) -> None:
    window._usage_requests.attempts = value


def usage_request_in_flight(window: MainWindow) -> bool:
    return window._usage_requests.request_in_flight


def set_usage_request_in_flight(window: MainWindow, value: bool) -> None:
    window._usage_requests.request_in_flight = value


def usage_request_mode(window: MainWindow) -> str | None:
    return window._usage_requests.request_mode


def set_usage_request_mode(window: MainWindow, value: str | None) -> None:
    window._usage_requests.request_mode = value


def usage_snapshots(window: MainWindow) -> OrderedDict[tuple[str, str], CodexUsageSnapshot | None]:
    return window._usage_snapshot_store.usage_snapshots


def pending_usage_snapshot_turns(window: MainWindow) -> set[tuple[str, str]]:
    return window._usage_snapshot_store.pending_turns


def usage_snapshot_request_turns(window: MainWindow) -> set[tuple[str, str]]:
    return window._usage_snapshot_store.request_turns


def request_usage(window: MainWindow, *, force: bool = False) -> None:
    window._usage_requests.request_usage(force=force)


def begin_usage_sequence(window: MainWindow) -> None:
    window._usage_requests.begin_sequence()


def invalidate_usage_sequence(window: MainWindow) -> None:
    window._usage_requests.invalidate_sequence()


def start_usage_request(window: MainWindow, mode: str) -> bool:
    return window._usage_requests.start_request(mode)


def on_usage_initial_timeout(window: MainWindow) -> None:
    window._usage_requests.initial_timeout()


def on_usage_retry_timeout(window: MainWindow) -> None:
    window._usage_requests.retry_timeout()


def on_usage_poll_timeout(window: MainWindow) -> None:
    window._usage_requests.poll_timeout()


def start_usage_snapshot_timer(window: MainWindow) -> None:
    window._usage_snapshot_store.start_timer()


def schedule_turn_usage_snapshot(window: MainWindow, thread_id: str, turn_id: str) -> None:
    window._usage_snapshot_store.schedule_turn(thread_id, turn_id)


def on_turn_usage_snapshot_timeout(window: MainWindow) -> None:
    window._usage_snapshot_store.on_timeout()


def finish_turn_usage_snapshot(
    window: MainWindow,
    candidates: set[tuple[str, str]],
    usage: CodexUsage,
) -> None:
    window._usage_snapshot_store.finish(candidates, usage)


def apply_usage(window: MainWindow, payload: object) -> None:
    window._usage_presentation.apply_usage(payload)


def apply_usage_failure(window: MainWindow, message: str) -> None:
    window._usage_presentation.apply_usage_failure(message)


usage_ready_property = property(usage_ready)
usage_property = property(usage)
usage_refresh_error_property = property(usage_refresh_error)
usage_sequence_active_property = property(usage_sequence_active, set_usage_sequence_active)
usage_attempts_property = property(usage_attempts, set_usage_attempts)
usage_request_in_flight_property = property(
    usage_request_in_flight,
    set_usage_request_in_flight,
)
usage_request_mode_property = property(usage_request_mode, set_usage_request_mode)
usage_snapshots_property = property(usage_snapshots)
pending_usage_snapshot_turns_property = property(pending_usage_snapshot_turns)
usage_snapshot_request_turns_property = property(usage_snapshot_request_turns)
