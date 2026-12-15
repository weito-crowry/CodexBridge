from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QObject, QTimer

from .common.runtime import RuntimeController, RuntimeTimerCollection
from .history_requests import HISTORY_REFRESH_DEBOUNCE_MS
from .usage_snapshots import _USAGE_SNAPSHOT_DELAY_MS

if TYPE_CHECKING:
    from .main_window import MainWindow

_READINESS_INTERVAL_MS = 350
_USAGE_INITIAL_DELAY_MS = 1_500
_USAGE_RETRY_DELAY_MS = 3_000
_USAGE_POLL_INTERVAL_MS = 60 * 1_000
_DIAGNOSTICS_POLL_INTERVAL_MS = 1_000
_STOP_CONFIRMATION_INTERVAL_MS = 350


@dataclass(frozen=True, slots=True)
class RuntimeTimerCallbacks:
    request_health: Callable[[], None] | None = None
    request_threads: Callable[[], None] | None = None
    request_external_thread_scan: Callable[[], None] | None = None
    request_selected_status: Callable[[], None] | None = None
    request_selected_history: Callable[[], None] | None = None
    readiness_tick: Callable[[], None] | None = None
    bridge_start_retry_timeout: Callable[[], None] | None = None
    usage_initial_timeout: Callable[[], None] | None = None
    usage_retry_timeout: Callable[[], None] | None = None
    usage_poll_timeout: Callable[[], None] | None = None
    turn_usage_snapshot_timeout: Callable[[], None] | None = None
    codex_update_auto_timeout: Callable[[], None] | None = None
    stop_confirmation_tick: Callable[[], None] | None = None
    diagnostics_timeout: Callable[[], None] | None = None
    exit_timeout: Callable[[], None] | None = None
    signal_tick: Callable[[], None] | None = None
    global_stream_retry: Callable[[], None] | None = None
    selected_stream_retry: Callable[[], None] | None = None


def _connect(timer: QTimer, callback: Callable[[], None] | None) -> None:
    if callback is not None:
        timer.timeout.connect(callback)


def build_runtime_timers(
    owner: QObject,
    callbacks: RuntimeTimerCallbacks,
    *,
    exit_timeout_seconds: float,
    start_background_polling: bool = True,
) -> RuntimeTimerCollection:
    runtime = (
        owner
        if isinstance(owner, RuntimeController)
        else getattr(owner, "_runtime_controller", None)
    )
    timer_owner = runtime if runtime is not None else owner
    existing = getattr(runtime, "timers", None) if runtime is not None else None
    if existing is not None:
        return cast(RuntimeTimerCollection, existing)

    existing_global_timer = (
        getattr(owner, "_global_stream_retry_timer", None) if runtime is None else None
    )
    global_stream_retry_timer = (
        existing_global_timer if isinstance(existing_global_timer, QTimer) else QTimer(timer_owner)
    )
    global_stream_retry_timer.setSingleShot(True)
    global_stream_retry_timer.setInterval(1_500)
    _connect(global_stream_retry_timer, callbacks.global_stream_retry)

    selected_stream_retry_timer = QTimer(timer_owner)
    selected_stream_retry_timer.setSingleShot(True)
    selected_stream_retry_timer.setInterval(1_500)
    _connect(selected_stream_retry_timer, callbacks.selected_stream_retry)

    health_timer = QTimer(timer_owner)
    health_timer.setInterval(5_000)
    _connect(health_timer, callbacks.request_health)
    thread_timer = QTimer(timer_owner)
    thread_timer.setInterval(10_000)
    _connect(thread_timer, callbacks.request_threads)
    external_thread_timer = QTimer(timer_owner)
    external_thread_timer.setInterval(1_000)
    _connect(external_thread_timer, callbacks.request_external_thread_scan)
    selected_status_timer = QTimer(timer_owner)
    selected_status_timer.setInterval(5_000)
    _connect(selected_status_timer, callbacks.request_selected_status)
    history_refresh_timer = QTimer(timer_owner)
    history_refresh_timer.setSingleShot(True)
    history_refresh_timer.setInterval(HISTORY_REFRESH_DEBOUNCE_MS)
    _connect(history_refresh_timer, callbacks.request_selected_history)
    readiness_timer = QTimer(timer_owner)
    readiness_timer.setInterval(_READINESS_INTERVAL_MS)
    _connect(readiness_timer, callbacks.readiness_tick)
    bridge_start_retry_timer = QTimer(timer_owner)
    bridge_start_retry_timer.setSingleShot(True)
    _connect(bridge_start_retry_timer, callbacks.bridge_start_retry_timeout)
    usage_initial_timer = QTimer(timer_owner)
    usage_initial_timer.setSingleShot(True)
    usage_initial_timer.setInterval(_USAGE_INITIAL_DELAY_MS)
    _connect(usage_initial_timer, callbacks.usage_initial_timeout)
    usage_retry_timer = QTimer(timer_owner)
    usage_retry_timer.setSingleShot(True)
    usage_retry_timer.setInterval(_USAGE_RETRY_DELAY_MS)
    _connect(usage_retry_timer, callbacks.usage_retry_timeout)
    usage_poll_timer = QTimer(timer_owner)
    usage_poll_timer.setInterval(_USAGE_POLL_INTERVAL_MS)
    _connect(usage_poll_timer, callbacks.usage_poll_timeout)
    turn_usage_snapshot_timer = QTimer(timer_owner)
    turn_usage_snapshot_timer.setSingleShot(True)
    turn_usage_snapshot_timer.setInterval(_USAGE_SNAPSHOT_DELAY_MS)
    _connect(turn_usage_snapshot_timer, callbacks.turn_usage_snapshot_timeout)
    codex_update_auto_timer = QTimer(timer_owner)
    codex_update_auto_timer.setSingleShot(True)
    codex_update_auto_timer.setInterval(5_000)
    _connect(codex_update_auto_timer, callbacks.codex_update_auto_timeout)
    stop_confirmation_timer = QTimer(timer_owner)
    stop_confirmation_timer.setInterval(_STOP_CONFIRMATION_INTERVAL_MS)
    _connect(stop_confirmation_timer, callbacks.stop_confirmation_tick)
    diagnostics_timer = QTimer(timer_owner)
    diagnostics_timer.setInterval(_DIAGNOSTICS_POLL_INTERVAL_MS)
    _connect(diagnostics_timer, callbacks.diagnostics_timeout)
    exit_timer = QTimer(timer_owner)
    exit_timer.setSingleShot(True)
    exit_timer.setInterval(int(exit_timeout_seconds * 1_000))
    _connect(exit_timer, callbacks.exit_timeout)
    signal_timer = QTimer(timer_owner)
    signal_timer.setInterval(50)
    _connect(signal_timer, callbacks.signal_tick)

    timers = RuntimeTimerCollection(
        health_timer=health_timer,
        thread_timer=thread_timer,
        external_thread_timer=external_thread_timer,
        selected_status_timer=selected_status_timer,
        history_refresh_timer=history_refresh_timer,
        readiness_timer=readiness_timer,
        bridge_start_retry_timer=bridge_start_retry_timer,
        usage_initial_timer=usage_initial_timer,
        usage_retry_timer=usage_retry_timer,
        usage_poll_timer=usage_poll_timer,
        turn_usage_snapshot_timer=turn_usage_snapshot_timer,
        codex_update_auto_timer=codex_update_auto_timer,
        stop_confirmation_timer=stop_confirmation_timer,
        diagnostics_timer=diagnostics_timer,
        exit_timer=exit_timer,
        signal_timer=signal_timer,
        global_stream_retry_timer=global_stream_retry_timer,
        selected_stream_retry_timer=selected_stream_retry_timer,
    )
    if runtime is not None:
        runtime.install_timers(timers)
    else:
        for name, timer in (
            ("health_timer", health_timer),
            ("thread_timer", thread_timer),
            ("external_thread_timer", external_thread_timer),
            ("selected_status_timer", selected_status_timer),
            ("_history_refresh_timer", history_refresh_timer),
            ("readiness_timer", readiness_timer),
            ("bridge_start_retry_timer", bridge_start_retry_timer),
            ("usage_initial_timer", usage_initial_timer),
            ("usage_retry_timer", usage_retry_timer),
            ("usage_poll_timer", usage_poll_timer),
            ("turn_usage_snapshot_timer", turn_usage_snapshot_timer),
            ("codex_update_auto_timer", codex_update_auto_timer),
            ("stop_confirmation_timer", stop_confirmation_timer),
            ("diagnostics_timer", diagnostics_timer),
            ("exit_timer", exit_timer),
            ("signal_timer", signal_timer),
            ("_global_stream_retry_timer", global_stream_retry_timer),
            ("_history_stream_retry_timer", selected_stream_retry_timer),
        ):
            setattr(owner, name, timer)

    health_timer.start()
    if start_background_polling:
        thread_timer.start()
        external_thread_timer.start()
    signal_timer.start()
    return timers


def build_console_timers(
    window: MainWindow, *, exit_timeout_seconds: float
) -> RuntimeTimerCollection:
    runtime = getattr(window, "_runtime_controller", None)
    existing = getattr(runtime, "timers", None)
    if existing is not None:
        return cast(RuntimeTimerCollection, existing)
    callbacks = RuntimeTimerCallbacks(
        request_health=window._request_health,
        request_threads=window._request_threads,
        request_external_thread_scan=window._request_external_thread_scan,
        request_selected_status=window._request_selected_status,
        request_selected_history=window._request_selected_history,
        readiness_tick=window._on_readiness_tick,
        bridge_start_retry_timeout=window._on_bridge_start_retry_timeout,
        usage_initial_timeout=window._on_usage_initial_timeout,
        usage_retry_timeout=window._on_usage_retry_timeout,
        usage_poll_timeout=window._on_usage_poll_timeout,
        turn_usage_snapshot_timeout=window._on_turn_usage_snapshot_timeout,
        codex_update_auto_timeout=window._on_codex_update_auto_timeout,
        stop_confirmation_tick=window._on_stop_confirmation_tick,
        diagnostics_timeout=window._on_diagnostics_timeout,
        exit_timeout=window._on_exit_timeout,
        signal_tick=window._on_signal_tick,
        global_stream_retry=window._retry_global_stream,
        selected_stream_retry=window._on_history_stream_retry,
    )
    return build_runtime_timers(
        runtime if runtime is not None else window,
        callbacks,
        exit_timeout_seconds=exit_timeout_seconds,
    )
