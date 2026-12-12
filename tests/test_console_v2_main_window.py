from __future__ import annotations

import importlib

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from codex_bridge.console.common.runtime import RuntimeController
from tests.console_main_window_test_support import (
    FakeClient,
    FakeCodexProbe,
    FakeLauncher,
    StableTunnel,
)


class FakeSettings:
    def __init__(self) -> None:
        self.values: dict[str, object] = {"language": "en", "appearance/mode": "Light"}

    def value(self, key: str, default: object = None) -> object:
        return self.values.get(key, default)

    def setValue(self, key: str, value: object) -> None:
        self.values[key] = value

    def remove(self, key: str) -> None:
        self.values.pop(key, None)

    def sync(self) -> None:
        return None

    def status(self) -> QSettings.Status:
        return QSettings.Status.NoError


def _application() -> QApplication:
    application = QApplication.instance()
    return application if isinstance(application, QApplication) else QApplication([])


def _main_window_type():
    try:
        module = importlib.import_module("codex_bridge.console.v2.main_window")
    except ModuleNotFoundError as error:
        pytest.fail(f"the independent V2 shell is missing: {error}")
    return module.MainWindow


def _window(saved_version: str = "v1"):
    from tests.console_main_window_test_support import _config

    application = _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    runtime = RuntimeController(
        _config(),
        client,
        parent=application,
        codex_probe=probe,
        runtime_launcher=FakeLauncher(),
        tunnel_supervisor=StableTunnel(),
    )
    settings = FakeSettings()
    settings.values["console/ui_version"] = saved_version
    window_type = _main_window_type()
    window = window_type(
        _config(),
        api_client=client,
        runtime_controller=runtime,
        appearance_settings=settings,
        ui_version="v2",
        tray_available=False,
    )
    return window, client, runtime, probe, settings


def test_v2_shell_switches_placeholders_refreshes_only_runtime_and_shows_observed_status() -> None:
    window, client, runtime, probe, settings = _window()
    window.show()

    assert window.page_stack.count() == 2
    assert window.page_stack.currentIndex() == 0
    window.workflow_button.click()
    assert window.page_stack.currentIndex() == 1
    assert window.thread_button.isCheckable()
    assert window.workflow_button.isCheckable()
    assert probe.starts == 1
    assert settings.values.get("console/v2/geometry") is None

    assert [(key, path) for key, path, _query in client.requests] == [
        ("health:0", "/healthz"),
        ("bridge-status:0", "/ui-api/status"),
    ]
    assert not runtime.timers.thread_timer.isActive()
    assert not runtime.timers.external_thread_timer.isActive()
    assert not runtime.timers.selected_status_timer.isActive()
    assert "Connected" not in window.connection_status_label.text()

    client.result("health:0", {"status": "ok"})
    client.result("bridge-status:0", {"bridge": "ready", "app_server": "ready"})

    assert runtime.snapshot().health_observed
    assert runtime.snapshot().status_observed
    assert runtime.snapshot().runtime_state == "external"
    assert not runtime.snapshot().control_available
    assert "Connected" in window.connection_status_label.text()
    assert "External Bridge" in window.connection_status_label.text()
    assert client.global_streams == []
    assert client.streams == []
    window._save_window_state()
    assert settings.values["console/v2/geometry"] is not None
    assert settings.values["console/v2/maximized"] is False


def test_v2_sigint_uses_shared_runtime_exit_and_explicit_version_recovery_menu() -> None:
    window, client, runtime, probe, _settings = _window()
    window.request_sigint()
    runtime._on_signal_tick()

    assert runtime._closing
    assert runtime._exit_finished
    assert client.aborted_all
    assert probe.aborts == 1
    assert runtime.launcher.closes == 1
    assert runtime.tunnel.closed == 1


def test_v2_settings_menu_can_select_v1_and_restarts_without_the_old_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window, _client, runtime, _probe, settings = _window(saved_version="v2")
    monkeypatch.setattr(window, "_confirm_ui_version_restart", lambda: True)
    monkeypatch.setattr(
        "sys.argv",
        ["console.exe", "--ui-version", "v2", "--ui-port=9123"],
    )
    restart_arguments: list[tuple[str, ...] | None] = []
    exit_requests: list[bool] = []
    monkeypatch.setattr(runtime, "request_restart", restart_arguments.append)
    monkeypatch.setattr(runtime, "_begin_exit", lambda: exit_requests.append(True))
    actions = {
        action.data(): action
        for action in window.screen_version_menu.actions()
        if action.isCheckable()
    }

    actions["v1"].trigger()

    assert settings.values["console/ui_version"] == "v1"
    assert restart_arguments == [("--ui-port=9123",)]
    assert exit_requests == [True]
