from __future__ import annotations

from dataclasses import replace

import pytest
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QToolButton

from codex_bridge.console.main_window import MainWindow
from tests.console_main_window_test_support import (
    FakeClient,
    FakeCodexProbe,
    FakeCodexUpdateProbe,
    StableTunnel,
    _config,
)
from tests.test_console_composer_v2_layout import _close_fake_v2_window
from tests.test_console_v2_main_window import FakeSettings, _application, _thread_item, _window


def test_v2_shell_uses_scoped_theme_styles_and_keeps_header_controls() -> None:
    app = _application()
    settings = FakeSettings()
    settings.values.update({"language": "en", "appearance/mode": "Light"})
    window, _client, runtime, _probe, _settings = _window("v2", appearance_settings=settings)
    try:
        assert window._shell.objectName() == "consoleV2Shell"
        header = window._shell.header
        assert header.objectName() == "v2Header"
        assert header.navigation_toggle_button.parentWidget() is header.brand_group
        assert header.settings_button.parentWidget() is header.right_header
        assert header.new_action_button.parentWidget() is window._shell.thread_navigation
        assert window.connection_status_label.parentWidget() is window._shell.status_footer
        assert header.usage_status_label.parentWidget() is window._shell.status_footer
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
        assert window.history_pane._floating_newest_button is None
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


def test_v2_disabled_composer_buttons_keep_disabled_palette_colors() -> None:
    app = _application()
    settings = FakeSettings()
    settings.values.update({"language": "en", "appearance/mode": "Light"})
    window, _client, runtime, _probe, _settings = _window("v2", appearance_settings=settings)
    try:
        send = window.composer_widget.send_button
        stop = window.composer_widget.stop_button
        assert not send.isEnabled()
        assert not stop.isEnabled()

        for mode, alternate, disabled, border in (
            ("Light", "#eef1f5", "#777e88", "#c6cbd2"),
            ("Dark", "#303134", "#858b93", "#42464a"),
        ):
            window._appearance_actions[mode].trigger()
            stylesheet = window.styleSheet()
            assert "QPushButton#composerSend:disabled" in stylesheet
            assert "QPushButton#composerStop:disabled" in stylesheet
            assert alternate in stylesheet
            assert disabled in stylesheet
            assert border in stylesheet
            assert send.isEnabled() is False
            assert stop.isEnabled() is False
    finally:
        _close_fake_v2_window(window, runtime, app)


def test_v2_newest_button_styles_the_actual_toolbutton_and_tracks_theme() -> None:
    app = _application()
    settings = FakeSettings()
    settings.values.update({"language": "en", "appearance/mode": "Light"})
    window, _client, runtime, _probe, _settings = _window("v2", appearance_settings=settings)
    try:
        button = window.history_pane._floating_newest_button
        assert isinstance(button, QToolButton)
        assert button.objectName() == "v2HistoryScrollToNewest"
        assert button.size() == QSize(40, 40)
        assert button.parentWidget() is window.history_pane._scroll.viewport()
        button_stylesheet = button.styleSheet()
        assert "QToolButton#v2HistoryScrollToNewest {" in button_stylesheet
        assert "border: 1px solid palette(mid);" in button_stylesheet
        assert "background: palette(base);" in button_stylesheet
        assert "color: palette(link);" in button_stylesheet
        assert "border-radius: 20px;" in button_stylesheet
        assert "QToolButton#v2HistoryScrollToNewest:hover" in button_stylesheet
        assert "background: palette(alternate-base);" in button_stylesheet
        assert "QToolButton#v2HistoryScrollToNewest:focus" in button_stylesheet
        assert "border: 2px solid palette(link);" in button_stylesheet
        assert "QPushButton#v2HistoryScrollToNewest" not in window.styleSheet()

        window._appearance_actions["Dark"].trigger()
        palette = button.palette()
        assert palette.color(QPalette.ColorRole.Base).name() == "#292a2d"
        assert palette.color(QPalette.ColorRole.Link).name() == "#8ab4f8"
        assert button.styleSheet() == button_stylesheet
    finally:
        _close_fake_v2_window(window, runtime, app)


@pytest.mark.parametrize(
    ("mode", "selected_color", "hover_color"),
    (("Light", "#d1def2", "#e3ebf7"), ("Dark", "#4a5972", "#3e485a")),
)
@pytest.mark.parametrize("selected_row", ("root", "selected", "running"))
def test_v2_thread_selection_render_uses_continuous_selected_surface(
    mode: str, selected_color: str, hover_color: str, selected_row: str
) -> None:
    app = _application()
    settings = FakeSettings()
    settings.values.update({"language": "en", "appearance/mode": mode})
    window, _client, runtime, _probe, _settings = _window("v2", appearance_settings=settings)
    try:
        window.resize(640, 560)
        window.thread_pane.set_threads(
            [
                {"id": "selected", "name": "Selected thread", "cwd": "D:/workspace/sample"},
                {"id": "hovered", "name": "Hovered thread", "cwd": "D:/workspace/sample"},
                {"id": "running", "name": "Running thread", "cwd": "D:/workspace/sample"},
            ],
            thread_statuses={"running": "in_progress"},
        )
        window.show()
        app.processEvents()

        tree = window.thread_pane.list_widget
        selected = (
            tree.topLevelItem(tree.topLevelItemCount() - 1)
            if selected_row == "root"
            else _thread_item(window, selected_row)
        )
        assert selected is not None
        tree.setCurrentItem(selected)
        tree.setFocus()
        app.processEvents()

        stylesheet = window.styleSheet()
        assert "QTreeWidget#threadList::item:hover" in stylesheet
        assert "QTreeWidget#threadList::item:selected:hover" in stylesheet
        assert hover_color in stylesheet

        viewport = tree.viewport()
        selected_rect = tree.visualItemRect(selected)
        assert tree.currentItem() is selected
        assert selected.isSelected()
        selected_image = viewport.grab().toImage()
        selected_samples = (
            (0, selected_rect.top() + 1),
            (0, selected_rect.center().y()),
            (selected_rect.x() + 1, selected_rect.top() + 1),
            (viewport.width() - 2, selected_rect.center().y()),
        )
        assert all(
            selected_image.pixelColor(x, y) == QColor(selected_color) for x, y in selected_samples
        )
        assert tree.hasFocus()

        window.thread_pane.filter_edit.setFocus()
        app.processEvents()
        assert not tree.hasFocus()
        assert tree.currentItem() is selected
        nonactive_image = viewport.grab().toImage()
        assert nonactive_image.pixelColor(0, selected_rect.center().y()) == QColor(selected_color)
    finally:
        _close_fake_v2_window(window, runtime, app)
