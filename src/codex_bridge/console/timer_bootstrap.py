from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer

from .common.runtime import RuntimeTimerCollection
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


def build_console_timers(window: MainWindow, *, exit_timeout_seconds: float) -> None:
    runtime = getattr(window, "_runtime_controller", None)
    existing = getattr(runtime, "timers", None)
    if existing is not None:
        return
    owner = runtime if runtime is not None else window

    existing_global_timer = (
        getattr(window, "_global_stream_retry_timer", None) if runtime is None else None
    )
    global_stream_retry_timer = (
        existing_global_timer if isinstance(existing_global_timer, QTimer) else QTimer(owner)
    )
    global_stream_retry_timer.setSingleShot(True)
    global_stream_retry_timer.setInterval(1_500)
    global_stream_retry_timer.timeout.connect(window._retry_global_stream)
    selected_stream_retry_timer = QTimer(owner)
    selected_stream_retry_timer.setSingleShot(True)
    selected_stream_retry_timer.setInterval(1_500)
    selected_stream_retry_timer.timeout.connect(window._on_history_stream_retry)

    health_timer = QTimer(owner)
    health_timer.setInterval(5_000)
    health_timer.timeout.connect(window._request_health)
    thread_timer = QTimer(owner)
    thread_timer.setInterval(10_000)
    thread_timer.timeout.connect(window._request_threads)
    external_thread_timer = QTimer(owner)
    external_thread_timer.setInterval(1_000)
    external_thread_timer.timeout.connect(window._request_external_thread_scan)
    selected_status_timer = QTimer(owner)
    selected_status_timer.setInterval(5_000)
    selected_status_timer.timeout.connect(window._request_selected_status)
    history_refresh_timer = QTimer(owner)
    history_refresh_timer.setSingleShot(True)
    history_refresh_timer.setInterval(HISTORY_REFRESH_DEBOUNCE_MS)
    history_refresh_timer.timeout.connect(window._request_selected_history)
    readiness_timer = QTimer(owner)
    readiness_timer.setInterval(_READINESS_INTERVAL_MS)
    readiness_timer.timeout.connect(window._on_readiness_tick)
    bridge_start_retry_timer = QTimer(owner)
    bridge_start_retry_timer.setSingleShot(True)
    bridge_start_retry_timer.timeout.connect(window._on_bridge_start_retry_timeout)
    usage_initial_timer = QTimer(owner)
    usage_initial_timer.setSingleShot(True)
    usage_initial_timer.setInterval(_USAGE_INITIAL_DELAY_MS)
    usage_initial_timer.timeout.connect(window._on_usage_initial_timeout)
    usage_retry_timer = QTimer(owner)
    usage_retry_timer.setSingleShot(True)
    usage_retry_timer.setInterval(_USAGE_RETRY_DELAY_MS)
    usage_retry_timer.timeout.connect(window._on_usage_retry_timeout)
    usage_poll_timer = QTimer(owner)
    usage_poll_timer.setInterval(_USAGE_POLL_INTERVAL_MS)
    usage_poll_timer.timeout.connect(window._on_usage_poll_timeout)
    turn_usage_snapshot_timer = QTimer(owner)
    turn_usage_snapshot_timer.setSingleShot(True)
    turn_usage_snapshot_timer.setInterval(_USAGE_SNAPSHOT_DELAY_MS)
    turn_usage_snapshot_timer.timeout.connect(window._on_turn_usage_snapshot_timeout)
    codex_update_auto_timer = QTimer(owner)
    codex_update_auto_timer.setSingleShot(True)
    codex_update_auto_timer.setInterval(5_000)
    codex_update_auto_timer.timeout.connect(window._on_codex_update_auto_timeout)
    stop_confirmation_timer = QTimer(owner)
    stop_confirmation_timer.setInterval(_STOP_CONFIRMATION_INTERVAL_MS)
    stop_confirmation_timer.timeout.connect(window._on_stop_confirmation_tick)
    diagnostics_timer = QTimer(owner)
    diagnostics_timer.setInterval(_DIAGNOSTICS_POLL_INTERVAL_MS)
    diagnostics_timer.timeout.connect(window._on_diagnostics_timeout)
    exit_timer = QTimer(owner)
    exit_timer.setSingleShot(True)
    exit_timer.setInterval(int(exit_timeout_seconds * 1_000))
    exit_timer.timeout.connect(window._on_exit_timeout)
    signal_timer = QTimer(owner)
    signal_timer.setInterval(50)
    signal_timer.timeout.connect(window._on_signal_tick)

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
            setattr(window, name, timer)

    health_timer.start()
    thread_timer.start()
    external_thread_timer.start()
    signal_timer.start()
