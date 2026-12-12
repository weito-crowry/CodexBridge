from __future__ import annotations

import importlib
from dataclasses import fields
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QProcess, QSettings, QTimer
from PySide6.QtWidgets import QApplication

from codex_bridge.console.common.runtime import RuntimeController
from tests.console_main_window_test_support import (
    FakeClient,
    FakeCodexProbe,
    FakeLauncher,
    StableTunnel,
)


class FakeSettings:
    def __init__(
        self,
        *,
        fail_set_value: bool = False,
        status: QSettings.Status = QSettings.Status.NoError,
    ) -> None:
        self.values: dict[str, object] = {"language": "en", "appearance/mode": "Light"}
        self.fail_set_value = fail_set_value
        self.sync_calls = 0
        self._status = status

    def value(self, key: str, default: object = None) -> object:
        return self.values.get(key, default)

    def setValue(self, key: str, value: object) -> None:
        if self.fail_set_value:
            raise OSError("settings write failed")
        self.values[key] = value

    def remove(self, key: str) -> None:
        self.values.pop(key, None)

    def sync(self) -> None:
        self.sync_calls += 1

    def status(self) -> QSettings.Status:
        return self._status


def _application() -> QApplication:
    application = QApplication.instance()
    return application if isinstance(application, QApplication) else QApplication([])


def _main_window_type():
    try:
        module = importlib.import_module("codex_bridge.console.v2.main_window")
    except ModuleNotFoundError as error:
        pytest.fail(f"the independent V2 shell is missing: {error}")
    return module.MainWindow


def _window(
    saved_version: str = "v1",
    *,
    appearance_settings: FakeSettings | None = None,
    quit_application=None,
):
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
    settings = appearance_settings or FakeSettings()
    settings.values["console/ui_version"] = saved_version
    window_type = _main_window_type()
    window = window_type(
        _config(),
        api_client=client,
        runtime_controller=runtime,
        appearance_settings=settings,
        ui_version="v2",
        tray_available=False,
        quit_application=quit_application,
    )
    return window, client, runtime, probe, settings


@pytest.fixture
def v2_shell_factory():
    application = _application()
    created: list[tuple[Any, Any, RuntimeController, Any, FakeSettings]] = []

    def create(*args: Any, **kwargs: Any):
        result = _window(*args, **kwargs)
        created.append(result)
        return result

    yield create

    for window, _client, runtime, _probe, _settings in created:
        if not runtime._exit_finished:
            runtime._restart_after_settings_apply = False
            runtime.request_sigint()
            runtime._on_signal_tick()
        assert runtime._exit_finished
        assert runtime.timers is not None
        for timer_field in fields(runtime.timers):
            timer = getattr(runtime.timers, timer_field.name)
            if isinstance(timer, QTimer):
                assert not timer.isActive()
        window.hide()
        window.deleteLater()
        runtime.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    application.processEvents()


def test_v2_shell_switches_placeholders_refreshes_only_runtime_and_shows_observed_status(
    v2_shell_factory,
) -> None:
    window, client, runtime, probe, settings = v2_shell_factory()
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
    assert "console/v1/geometry" not in settings.values


def test_v2_sigint_uses_shared_runtime_exit_and_saves_window_state(
    v2_shell_factory,
) -> None:
    window, client, runtime, probe, settings = v2_shell_factory()
    window.showMaximized()
    _application().processEvents()
    assert window.isMaximized()

    window.request_sigint()
    runtime._on_signal_tick()

    assert runtime._closing
    assert runtime._exit_finished
    assert client.aborted_all
    assert probe.aborts == 1
    assert runtime.launcher.closes == 1
    assert runtime.tunnel.closed == 1
    assert settings.values["console/v2/geometry"]
    assert settings.values["console/v2/maximized"] is True
    assert "console/geometry" not in settings.values


def test_v2_settings_menu_can_select_v1_and_restarts_without_the_old_override(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    quit_calls: list[str] = []
    window, _client, runtime, _probe, settings = v2_shell_factory(
        saved_version="v2",
        quit_application=lambda: quit_calls.append("quit"),
    )
    window.showMaximized()
    _application().processEvents()
    restart_requests: list[tuple[str, list[str]]] = []
    with monkeypatch.context() as patch:
        patch.setattr(window, "_confirm_ui_version_restart", lambda: True)
        patch.setattr(
            "sys.argv",
            ["console.exe", "--ui-version", "v2", "--ui-port=9123"],
        )

        def start_detached(program: str, arguments: list[str]):
            restart_requests.append((program, arguments))
            return True, 0

        patch.setattr(QProcess, "startDetached", start_detached)
        actions = {
            action.data(): action
            for action in window.screen_version_menu.actions()
            if action.isCheckable()
        }

        actions["v1"].trigger()

    assert settings.values["console/ui_version"] == "v1"
    assert restart_requests == [("console.exe", ["--ui-port=9123"])]
    assert runtime._exit_finished
    assert settings.values["console/v2/geometry"]
    assert settings.values["console/v2/maximized"] is True
    assert settings.values["language"] == "en"
    assert settings.values["appearance/mode"] == "Light"
    assert "console/geometry" not in settings.values
    assert quit_calls == ["quit"]


def test_v2_explicit_exit_cleanup_saves_window_state(v2_shell_factory) -> None:
    window, _client, runtime, _probe, settings = v2_shell_factory()
    window.resize(720, 480)
    window.show()
    _application().processEvents()
    exit_action = next(
        action for action in window._settings_menu.actions() if action.text() == "Exit"
    )

    exit_action.trigger()

    assert runtime._exit_finished
    assert settings.values["console/v2/geometry"]
    assert settings.values["console/v2/maximized"] is False


def test_v2_close_to_tray_still_saves_without_exiting(v2_shell_factory) -> None:
    window, _client, runtime, _probe, settings = v2_shell_factory()
    window._tray_state.usable = True
    window._tray_state.notified = True
    window.resize(640, 420)
    window.show()
    _application().processEvents()

    closed = window.close()

    assert not closed
    assert window.isHidden()
    assert not runtime._closing
    assert settings.values["console/v2/geometry"]
    assert settings.values["console/v2/maximized"] is False


def test_v2_window_state_save_exception_does_not_block_runtime_quit(
    caplog: pytest.LogCaptureFixture,
    v2_shell_factory,
) -> None:
    settings = FakeSettings(fail_set_value=True)
    settings.values["console/ui_version"] = "v1"
    before = dict(settings.values)
    quit_calls: list[str] = []
    window, _client, runtime, _probe, _settings = v2_shell_factory(
        appearance_settings=settings,
        quit_application=lambda: quit_calls.append("quit"),
    )

    runtime._begin_exit()

    assert runtime._exit_finished
    assert quit_calls == ["quit"]
    assert settings.values == before
    assert "Failed to save V2 window state" in caplog.text


def test_v2_window_state_reports_qsettings_error_as_unsaved(
    caplog: pytest.LogCaptureFixture,
    v2_shell_factory,
) -> None:
    settings = FakeSettings(status=QSettings.Status.AccessError)
    window, _client, _runtime, _probe, _settings = v2_shell_factory(
        appearance_settings=settings,
    )

    saved = window._save_window_state()

    assert not saved
    assert "Failed to save V2 window state" in caplog.text
    assert "QSettings status" in caplog.text
