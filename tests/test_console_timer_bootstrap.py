from __future__ import annotations

from typing import Any, cast

from PySide6.QtCore import QCoreApplication, QObject, QTimer
from PySide6.QtWidgets import QApplication

from codex_bridge.console import main_window as main_window_module
from codex_bridge.console import timer_bootstrap as timer_bootstrap_module
from codex_bridge.console.common import runtime as runtime_module
from codex_bridge.console.timer_bootstrap import (
    RuntimeTimerCallbacks,
    build_console_timers,
    build_runtime_timers,
)
from tests.console_main_window_test_support import (
    FakeClient,
    FakeCodexProbe,
    FakeLauncher,
    StableTunnel,
    _config,
)

_APP: QApplication | None = None


def _application() -> QApplication:
    global _APP
    if _APP is None:
        application = QCoreApplication.instance()
        if application is not None and not isinstance(application, QApplication):
            raise RuntimeError("A QCoreApplication already exists without a QApplication")
        _APP = application if isinstance(application, QApplication) else QApplication([])
    return _APP


class FakeComposerController:
    def __init__(self) -> None:
        self.control_availability: list[bool] = []

    def set_control_available(self, available: bool) -> None:
        self.control_availability.append(available)


class FakeMainWindow(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.timeout_calls: list[str] = []
        self._global_stream_retry_timer = QTimer(self)
        self._composer_controller = FakeComposerController()
        callback_names = (
            "_request_health",
            "_request_threads",
            "_request_external_thread_scan",
            "_request_selected_status",
            "_request_selected_history",
            "_on_readiness_tick",
            "_on_bridge_start_retry_timeout",
            "_on_usage_initial_timeout",
            "_on_usage_retry_timeout",
            "_on_usage_poll_timeout",
            "_on_turn_usage_snapshot_timeout",
            "_on_codex_update_auto_timeout",
            "_on_stop_confirmation_tick",
            "_on_diagnostics_timeout",
            "_on_exit_timeout",
            "_on_signal_tick",
            "_retry_global_stream",
            "_on_history_stream_retry",
        )
        for callback_name in callback_names:

            def callback(name: str = callback_name) -> None:
                self.timeout_calls.append(name)

            setattr(self, callback_name, callback)

    def _stop_external_thread_monitor(self) -> None:
        timer = getattr(self, "external_thread_timer", None)
        if timer is not None:
            timer.stop()


TIMER_SPECS = (
    ("health_timer", 5_000, False, True, "_request_health"),
    ("thread_timer", 10_000, False, True, "_request_threads"),
    ("external_thread_timer", 1_000, False, True, "_request_external_thread_scan"),
    ("selected_status_timer", 5_000, False, False, "_request_selected_status"),
    ("_history_refresh_timer", 250, True, False, "_request_selected_history"),
    ("readiness_timer", 350, False, False, "_on_readiness_tick"),
    ("bridge_start_retry_timer", 0, True, False, "_on_bridge_start_retry_timeout"),
    ("usage_initial_timer", 1_500, True, False, "_on_usage_initial_timeout"),
    ("usage_retry_timer", 3_000, True, False, "_on_usage_retry_timeout"),
    ("usage_poll_timer", 60_000, False, False, "_on_usage_poll_timeout"),
    ("turn_usage_snapshot_timer", 1_000, True, False, "_on_turn_usage_snapshot_timeout"),
    ("codex_update_auto_timer", 5_000, True, False, "_on_codex_update_auto_timeout"),
    ("stop_confirmation_timer", 350, False, False, "_on_stop_confirmation_tick"),
    ("diagnostics_timer", 1_000, False, False, "_on_diagnostics_timeout"),
    ("exit_timer", 12_000, True, False, "_on_exit_timeout"),
    ("signal_timer", 50, False, True, "_on_signal_tick"),
    ("_history_stream_retry_timer", 1_500, True, False, "_on_history_stream_retry"),
)


def test_console_timers_preserve_parent_intervals_flags_callbacks_and_activity() -> None:
    _application()
    window = FakeMainWindow()

    build_console_timers(cast(Any, window), exit_timeout_seconds=12.0)

    for timer_name, interval, single_shot, active, _callback_name in TIMER_SPECS:
        timer = getattr(window, timer_name)
        assert isinstance(timer, QTimer)
        assert timer.parent() is window
        assert timer.interval() == interval
        assert timer.isSingleShot() is single_shot
        assert timer.isActive() is active

    for timer_name, _interval, _single_shot, _active, callback_name in TIMER_SPECS:
        getattr(window, timer_name).timeout.emit()
        assert window.timeout_calls[-1] == callback_name

    assert window.timeout_calls == [spec[4] for spec in TIMER_SPECS]
    for timer_name, _interval, _single_shot, _active, _callback_name in TIMER_SPECS:
        getattr(window, timer_name).stop()


def test_runtime_exit_uses_current_timer_budget_and_stops_common_retry_timer(
    monkeypatch: Any,
) -> None:
    _application()
    monkeypatch.setattr(main_window_module, "_EXIT_TIMEOUT_SECONDS", 8.25)
    monkeypatch.setattr(runtime_module, "monotonic", lambda: 100.0)
    window = main_window_module.MainWindow(
        _config(),
        api_client=FakeClient(),
        codex_probe=FakeCodexProbe(),
        runtime_launcher=FakeLauncher(),
        tunnel_supervisor=StableTunnel(),
        tray_available=False,
    )
    assert window.exit_timer.interval() == 8_250
    window._global_stream_retry_timer.start(30_000)
    window._begin_exit()
    assert window._exit_deadline == 108.25
    assert not window._global_stream_retry_timer.isActive()
    assert window._exit_finished
    window.close()


def test_runtime_timer_builder_exposes_runtime_only_profile() -> None:
    assert callable(getattr(timer_bootstrap_module, "build_runtime_timers", None))


def test_runtime_only_timers_keep_health_and_sigint_active_without_background_polling() -> None:
    application = _application()
    runtime = runtime_module.RuntimeController(
        _config(),
        FakeClient(),
        parent=application,
        codex_probe=FakeCodexProbe(),
        runtime_launcher=FakeLauncher(),
        tunnel_supervisor=StableTunnel(),
    )
    callbacks: list[str] = []

    timers = build_runtime_timers(
        runtime,
        RuntimeTimerCallbacks(
            request_health=lambda: callbacks.append("health"),
            request_threads=lambda: callbacks.append("threads"),
            request_external_thread_scan=lambda: callbacks.append("external"),
            signal_tick=lambda: callbacks.append("signal"),
        ),
        exit_timeout_seconds=12.0,
        start_background_polling=False,
    )

    assert runtime.timers is timers
    assert timers.health_timer.parent() is runtime
    assert timers.signal_timer.parent() is runtime
    assert timers.health_timer.isActive()
    assert timers.signal_timer.isActive()
    assert not timers.thread_timer.isActive()
    assert not timers.external_thread_timer.isActive()
    assert not timers.selected_status_timer.isActive()
    assert not timers.usage_initial_timer.isActive()
    assert not timers.usage_poll_timer.isActive()
    assert not timers.diagnostics_timer.isActive()
    assert callbacks == []
    timers.health_timer.stop()
    timers.signal_timer.stop()
