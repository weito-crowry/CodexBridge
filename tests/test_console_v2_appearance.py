from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Qt

from codex_bridge.console.main_window import MainWindow
from tests.console_main_window_test_support import (
    FakeClient,
    FakeCodexProbe,
    FakeCodexUpdateProbe,
    StableTunnel,
    _config,
)
from tests.test_console_composer_v2_layout import _close_fake_v2_window
from tests.test_console_v2_main_window import FakeSettings, _application, _window


def test_v2_shell_uses_scoped_theme_styles_and_keeps_header_controls() -> None:
    app = _application()
    settings = FakeSettings()
    settings.values.update({"language": "en", "appearance/mode": "Light"})
    window, _client, runtime, _probe, _settings = _window("v2", appearance_settings=settings)
    try:
        assert window._shell.objectName() == "consoleV2Shell"
        header = window._shell.header
        assert header.objectName() == "v2Header"
        assert header.navigation_toggle_button.parentWidget() is header.right_header
        assert header.settings_button.parentWidget() is header.right_header
        assert header.new_action_button.parentWidget() is header.right_header
        assert "QWidget#consoleV2Shell QWidget#v2Header" in window.styleSheet()
        assert "#f6f7f9" in window.styleSheet()

        window._appearance_actions["Dark"].trigger()

        assert "QWidget#consoleV2Shell QWidget#v2Header" in window.styleSheet()
        assert "#202124" in window.styleSheet()
        assert header.settings_button.menu() is not None

        window._appearance_actions["System"].trigger()
        window._appearance_controller._system_scheme_getter = lambda: Qt.ColorScheme.Dark
        window._appearance_controller.refresh_system_scheme()

        assert window._appearance_actions["System"].isChecked()
        assert "QWidget#consoleV2Shell QWidget#v2Header" in window.styleSheet()
        assert "#202124" in window.styleSheet()
    finally:
        _close_fake_v2_window(window, runtime, app)


def test_v1_window_does_not_receive_v2_stylesheet_extension() -> None:
    _application()
    settings = FakeSettings()
    settings.values.update({"language": "en", "appearance/mode": "Light"})
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        tunnel_supervisor=StableTunnel(),
        tray_available=False,
        appearance_settings=settings,
    )
    try:
        assert "QWidget#consoleV2Shell" not in window.styleSheet()
        assert "QFrame#conversationUser" in window.styleSheet()
    finally:
        window.close()


def test_v2_connection_pill_tracks_observed_runtime_state() -> None:
    app = _application()
    settings = FakeSettings()
    settings.values.update({"language": "en", "appearance/mode": "Light"})
    window, _client, runtime, _probe, _settings = _window("v2", appearance_settings=settings)
    try:
        ready = replace(
            runtime.snapshot(),
            health_observed=True,
            status_observed=True,
            health_ok=True,
            bridge_ready=True,
            app_server_ready=True,
            tunnel_state="ready",
        )
        window._runtime_feature.present_snapshot(ready)

        assert window.connection_status_label.text() == "● Ready"
        assert window.connection_status_label.property("runtimeStatus") == "ready"
        assert 'QToolButton#v2ConnectionStatus[runtimeStatus="ready"]' in window.styleSheet()

        window._runtime_feature.present_snapshot(replace(ready, tunnel_state="unavailable"))
        assert window.connection_status_label.property("runtimeStatus") == "degraded"
        assert window.connection_status_label.text() == "● Needs attention"
    finally:
        _close_fake_v2_window(window, runtime, app)
