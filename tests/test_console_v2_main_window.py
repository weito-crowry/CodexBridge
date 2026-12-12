from __future__ import annotations

import importlib
from dataclasses import fields
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QProcess, QSettings, Qt, QTimer
from PySide6.QtWidgets import QApplication, QTreeWidgetItem

from codex_bridge.console.common.runtime import RuntimeController
from codex_bridge.console.widgets import HistoryPane, TimelineEntry
from tests.console_main_window_test_support import (
    FakeClient,
    FakeCodexProbe,
    FakeLauncher,
    StableTunnel,
)
from tests.test_console_widgets import _process_layout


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


def _thread_item(window: Any, thread_id: str) -> QTreeWidgetItem:
    tree = window.thread_pane.list_widget
    for group_index in range(tree.topLevelItemCount()):
        group = tree.topLevelItem(group_index)
        for child_index in range(group.childCount()):
            item = group.child(child_index)
            if item.data(0, Qt.ItemDataRole.UserRole) == thread_id:
                return item
    raise AssertionError(f"thread row not found: {thread_id}")


def _seed_v2_selected_history(window: Any, client: FakeClient) -> None:
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:detail",
        {"id": "thread-a", "name": "Last good", "cwd": "C:/last-good"},
    )
    client.result("selection:1:turns", {"turns": [{"id": "turn-1", "status": "in_progress"}]})
    client.result(
        "selection:1:items",
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": {"id": "item-1", "type": "agentMessage", "text": "last good"},
                }
            ],
            "next_cursor": "cursor-1",
            "turn_model_metadata": {
                "turn-1": {
                    "model_candidates": [{"model": "gpt-test", "reasoning_effort": "high"}],
                    "model_resolution_status": "resolved",
                }
            },
        },
    )
    client.result(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "in_progress",
            "recent_activities": [
                {
                    "activity_id": "snapshot-event",
                    "thread_id": "thread-a",
                    "turn_id": "turn-1",
                    "type": "agent_message",
                    "status": "completed",
                    "summary": "snapshot event",
                    "details": {},
                }
            ],
        },
    )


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
        ("threads", "/ui-api/threads"),
    ]
    assert runtime.timers.thread_timer.isActive()
    assert runtime.timers.health_timer.isActive()
    assert not runtime.timers.external_thread_timer.isActive()
    assert not runtime.timers.selected_status_timer.isActive()
    assert "Connected" not in window.connection_status_label.text()
    assert window.thread_load_status_label.text() == "Loading thread list…"

    client.result("health:0", {"status": "ok"})
    client.result("bridge-status:0", {"bridge": "ready", "app_server": "ready"})

    assert runtime.snapshot().health_observed
    assert runtime.snapshot().status_observed
    assert runtime.snapshot().runtime_state == "external"
    assert not runtime.snapshot().control_available
    assert "Connected" in window.connection_status_label.text()
    assert "External Bridge" in window.connection_status_label.text()
    assert client.global_streams == [1]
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
    assert not runtime.timers.thread_timer.isActive()
    assert not runtime.timers.global_stream_retry_timer.isActive()
    assert client.stopped_global_streams == 1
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
    window, client, runtime, _probe, settings = v2_shell_factory()
    window._tray_state.usable = True
    window._tray_state.notified = True
    window.resize(640, 420)
    window.show()
    _application().processEvents()

    closed = window.close()

    assert not closed
    assert window.isHidden()
    assert not runtime._closing
    assert runtime.timers.thread_timer.isActive()
    assert client.stopped_global_streams == 0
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


def test_v2_navigation_header_splitter_and_mode_specific_actions(v2_shell_factory) -> None:
    window, _client, _runtime, _probe, _settings = v2_shell_factory()
    window.resize(1_080, 700)
    window.show()
    _application().processEvents()

    assert window.navigation_splitter.widget(0) is window.navigation_stack
    assert window.navigation_splitter.widget(1) is window.page_stack
    assert window.navigation_splitter.sizes()[0] >= 240
    assert window.navigation_toggle_button.isCheckable()
    assert not window.new_action_button.isEnabled()
    assert "thread" in window.new_action_button.text().casefold()
    assert window.thread_pane.name_untitled_button.isVisible()
    assert not window.thread_pane.name_untitled_button.isEnabled()

    window.workflow_button.click()
    assert window.page_stack.currentIndex() == 1
    assert window.navigation_stack.currentIndex() == 1
    assert not window.new_action_button.isEnabled()
    assert "workflow" in window.new_action_button.text().casefold()


def test_v2_narrow_header_keeps_primary_controls_available_in_english_and_japanese(
    v2_shell_factory,
) -> None:
    for language in ("en", "ja-JP"):
        settings = FakeSettings()
        settings.values["language"] = language
        window, _client, _runtime, _probe, _settings = v2_shell_factory(
            appearance_settings=settings
        )
        window.resize(360, 520)
        window.show()
        _application().processEvents()

        controls = (
            window.navigation_toggle_button,
            window.thread_button,
            window.workflow_button,
            window.new_action_button,
            window.connection_status_label,
            window._refresh_button,
            window._settings_button,
        )
        assert all(control.isVisible() and control.width() > 0 for control in controls)
        assert not window.new_action_button.isEnabled()
        expected_tooltip = (
            "後続バージョンで利用できます。"
            if language == "ja-JP"
            else "Available in a later version."
        )
        assert window.new_action_button.toolTip() == expected_tooltip


def test_v2_navigation_width_collapse_restore_invalid_settings_and_narrow_window(
    v2_shell_factory,
) -> None:
    window, _client, _runtime, _probe, settings = v2_shell_factory()
    settings.values["console/v2/navigation_width"] = 356
    settings.values["console/v2/navigation_collapsed"] = False
    window._restore_navigation_state()
    window.resize(1_000, 650)
    window.show()
    _application().processEvents()
    restored_width = window.navigation_splitter.sizes()[0]
    assert abs(restored_width - 356) <= 24

    window.navigation_toggle_button.click()
    assert not window.navigation_stack.isVisible()
    window._save_window_state()
    assert settings.values["console/v2/navigation_collapsed"] is True
    assert settings.values["console/v2/navigation_width"] >= 300
    window.navigation_toggle_button.click()
    _application().processEvents()
    assert window.navigation_stack.isVisible()
    assert window.navigation_splitter.sizes()[0] >= 300

    settings.values["console/v2/navigation_width"] = "invalid"
    settings.values["console/v2/navigation_collapsed"] = "not-a-bool"
    window._restore_navigation_state()
    window.resize(420, 520)
    _application().processEvents()
    assert window.navigation_stack.isVisible()
    assert 180 <= window.navigation_splitter.sizes()[0] < 420


def test_v2_thread_list_selection_filter_status_and_mode_switch_are_session_scoped(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()
    client.result(
        "threads",
        {
            "threads": [
                {
                    "id": "thread-a",
                    "name": "Alpha",
                    "cwd": "C:/work/alpha",
                    "runtime_status": {"type": "active", "active_flags": []},
                },
                {"id": "thread-b", "name": "Beta", "cwd": "C:/work/beta"},
            ],
            "external_threads": [],
        },
    )
    window.thread_pane.filter_edit.setText("Alpha")
    window.thread_pane.list_widget.setCurrentItem(_thread_item(window, "thread-a"))
    selection_generation = window.thread_session.selection_generation

    assert window.thread_session.selected_thread_id == "thread-a"
    assert window.thread_title_label.text() == "Alpha"
    assert window.thread_status_label.text() == "Running"
    assert not window.thread_presence_label.isVisible()

    client.result(
        "threads",
        {
            "threads": [
                {"id": "thread-b", "name": "Beta", "cwd": "C:/work/beta"},
            ],
            "external_threads": [
                {
                    "id": "thread-a",
                    "name": "Alpha",
                    "cwd": "C:/work/alpha",
                    "originator": "other-client",
                }
            ],
        },
    )
    assert window.thread_session.selected_thread_id == "thread-a"
    assert window.thread_title_label.text() == "Alpha"
    assert window.thread_status_label.text() == "Running"
    assert window.thread_session.selection_generation == selection_generation
    assert window.thread_list_activity.has_display_thread("thread-a")
    assert not window.thread_presence_label.isVisible()
    assert [key for key, _, _ in client.requests] == [
        "health:0",
        "bridge-status:0",
        "threads",
        "selection:1:detail",
        "selection:1:turns",
        "selection:1:items",
        "selection:1:status",
    ]

    window.workflow_button.click()
    assert window.navigation_stack.currentIndex() == 1
    window.thread_button.click()
    assert window.navigation_stack.currentIndex() == 0
    assert window.thread_pane.filter_edit.text() == "Alpha"
    assert window.thread_session.selected_thread_id == "thread-a"
    assert window.thread_title_label.text() == "Alpha"

    client.global_activity(1, {"type": "external_threads", "threads": {}})
    assert window.thread_session.selected_thread_id == "thread-a"
    assert window.thread_session.selection_generation == selection_generation
    assert window.thread_title_label.text() == "Alpha"
    assert window.thread_status_label.text() == "Running"
    assert window.thread_presence_label.isVisible()
    assert window.thread_presence_label.text() == "Not in thread list"
    assert window.thread_pane.list_widget.currentItem() is None

    window.workflow_button.click()
    window.thread_button.click()
    assert window.thread_pane.filter_edit.text() == "Alpha"
    assert window.thread_session.selected_thread_id == "thread-a"
    assert window.thread_title_label.text() == "Alpha"
    assert window.thread_presence_label.isVisible()

    client.result(
        "threads",
        {
            "threads": [
                {"id": "thread-a", "name": "Alpha", "cwd": "C:/work/alpha"},
                {"id": "thread-b", "name": "Beta", "cwd": "C:/work/beta"},
            ],
            "external_threads": [],
        },
    )
    current = window.thread_pane.list_widget.currentItem()
    assert current is not None
    assert current.data(0, Qt.ItemDataRole.UserRole) == "thread-a"
    assert window.thread_session.selected_thread_id == "thread-a"
    assert window.thread_session.selection_generation == selection_generation
    assert window.thread_title_label.text() == "Alpha"
    assert not window.thread_presence_label.isVisible()
    assert [key for key, _, _ in client.requests] == [
        "health:0",
        "bridge-status:0",
        "threads",
        "selection:1:detail",
        "selection:1:turns",
        "selection:1:items",
        "selection:1:status",
    ]

    window.thread_pane.filter_edit.clear()
    window.thread_pane.list_widget.setCurrentItem(_thread_item(window, "thread-b"))
    assert window.thread_session.selected_thread_id == "thread-b"
    assert window.thread_session.selection_generation == selection_generation + 1


def test_v2_selected_history_uses_shared_endpoints_modes_and_live_merge(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha", "cwd": "C:/work/alpha"}]},
    )
    window.thread_pane.list_widget.setCurrentItem(_thread_item(window, "thread-a"))

    selected_requests = client.requests[3:]
    assert selected_requests == [
        ("selection:1:detail", "/ui-api/threads/thread-a", None),
        (
            "selection:1:turns",
            "/ui-api/threads/thread-a/turns",
            {"limit": 20, "sort_direction": "desc"},
        ),
        (
            "selection:1:items",
            "/ui-api/threads/thread-a/items",
            {"limit": 100, "sort_direction": "desc"},
        ),
        (
            "selection:1:status",
            "/ui-api/threads/thread-a/status",
            {"activity_limit": 50},
        ),
    ]
    assert window._timers.selected_status_timer.isActive()
    assert window.history_pane.activity_toggle_button.isHidden()
    request_count = len(client.requests)
    window._on_thread_selected("thread-a")
    assert len(client.requests) == request_count
    assert window.thread_session.selection_generation == 1

    client.result("selection:1:detail", {"id": "thread-a", "name": "Fetched", "cwd": "C:/repo"})
    client.result("selection:1:turns", {"turns": [{"id": "turn-1", "status": "completed"}]})
    client.result(
        "selection:1:items",
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": {"id": "answer", "type": "agentMessage", "text": "hello"},
                }
            ],
            "next_cursor": "older-1",
            "turn_model_metadata": {
                "turn-1": {
                    "model_candidates": [{"model": "gpt-test", "reasoning_effort": "high"}],
                    "model_resolution_status": "resolved",
                }
            },
        },
    )
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "completed", "recent_activities": []},
    )

    assert window.thread_title_label.text() == "Fetched"
    assert window._thread_context_label.text() == "C:/repo"
    assert [entry.item_id for entry in window._history_timeline.entries] == ["answer"]
    assert window._history_timeline.next_cursor == "older-1"
    assert client.streams == [("thread-a", 1)]
    assert not client.json_posts

    window._request_older_history()
    assert client.requests[-1] == (
        "selection:1:older:older-1",
        "/ui-api/threads/thread-a/items",
        {"limit": 100, "sort_direction": "desc", "cursor": "older-1"},
    )
    client.result(
        "selection:1:older:older-1",
        {
            "items": [
                {
                    "turn_id": "turn-0",
                    "item": {"id": "older", "type": "userMessage", "text": "question"},
                },
                {
                    "turn_id": "turn-1",
                    "item": {"id": "answer", "type": "agentMessage", "text": "duplicate"},
                },
            ],
            "next_cursor": "older-2",
        },
    )
    assert [entry.item_id for entry in window._history_timeline.entries] == ["older", "answer"]
    assert window._history_timeline.next_cursor == "older-2"

    window.history_pane.set_mode("Messages")
    window.workflow_button.click()
    window.thread_button.click()
    assert window.history_pane.mode == "Messages"
    assert window.thread_session.selection_generation == 1
    assert [entry.item_id for entry in window._history_timeline.entries] == ["older", "answer"]
    window._refresh_runtime_and_threads()
    assert any(key == "selection:1:history:items" for key, _, _ in client.requests)
    client.result(
        "selection:1:history:items",
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": {"id": "answer", "type": "agentMessage", "text": "updated"},
                },
                {
                    "turn_id": "turn-2",
                    "item": {"id": "latest", "type": "agentMessage", "text": "new"},
                },
            ],
            "next_cursor": "wrong-cursor",
        },
    )
    assert [(entry.item_id, entry.body) for entry in window._history_timeline.entries] == [
        ("older", "question"),
        ("answer", "updated"),
        ("latest", "new"),
    ]
    assert window._history_timeline.next_cursor == "older-2"
    assert not client.json_posts


def test_v2_bridge_change_resets_selected_stream_and_rejects_old_snapshot(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "completed", "recent_activities": []},
    )
    assert client.streams == [("thread-a", 1)]
    runtime._bridge_generation += 1
    client.result(
        "selection:1:items",
        {
            "items": [
                {
                    "turn_id": "stale",
                    "item": {"id": "old", "type": "agentMessage", "text": "old"},
                }
            ]
        },
    )

    assert window.thread_session.selected_thread_id == "thread-a"
    assert window._history_timeline.entries == []
    assert window._history_stream._stream_generation != 1
    assert any(key == "selection:1:detail" for key, _, _ in client.requests[7:])
    client.activity(
        1,
        {
            "activity_id": "old-activity",
            "thread_id": "thread-a",
            "turn_id": "turn-1",
            "type": "turn_completed",
            "status": "completed",
            "summary": "old",
            "details": {},
        },
    )
    assert window._activity_state.rows == ()


def test_v2_history_errors_retain_selection_and_visible_last_good_data(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:items",
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": {"id": "answer", "type": "agentMessage", "text": "kept"},
                }
            ]
        },
    )
    client.failure("selection:1:detail", "404 thread not found")
    window._request_selected_history()
    client.failure("selection:1:history:items", "temporary history failure")

    assert window.thread_session.selected_thread_id == "thread-a"
    assert [entry.item_id for entry in window._history_timeline.entries] == ["answer"]
    assert window.history_status_label.text()
    assert not client.json_posts


def test_v2_selected_read_errors_clear_only_on_matching_success(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    _seed_v2_selected_history(window, client)

    assert window._selection_read_binding.get_json(
        "/ui-api/threads/thread-a", key="selection:1:detail"
    )
    client.failure("selection:1:detail", "detail read failed")
    window._request_selected_status()
    client.failure("selection:1:status", "status read failed")

    window._request_selected_history()
    client.result(
        "selection:1:history:turns",
        {"turns": [{"id": "turn-1", "status": "in_progress"}]},
    )
    client.result(
        "selection:1:history:items",
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": {"id": "item-1", "type": "agentMessage", "text": "refreshed"},
                }
            ],
            "next_cursor": "cursor-1",
        },
    )

    assert "detail read failed" in window.history_status_label.text()
    assert "status read failed" in window.history_status_label.text()
    assert window._history_timeline.entries[0].body == "refreshed"

    assert window._selection_read_binding.get_json(
        "/ui-api/threads/thread-a", key="selection:1:detail"
    )
    client.result("selection:1:detail", {"id": "thread-a", "name": "Recovered"})
    assert "detail read failed" not in window.history_status_label.text()
    assert "status read failed" in window.history_status_label.text()

    window._request_selected_status()
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "completed", "recent_activities": []},
    )
    assert not window.history_status_label.isVisible()


def test_v2_invalid_history_pages_preserve_last_good_and_release_request_group(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    _seed_v2_selected_history(window, client)
    entries = tuple(window._history_timeline.entries)
    cursor = window._history_timeline.next_cursor
    model_metadata = dict(window._history_timeline.turn_model_metadata)
    turn_statuses = dict(window._history_timeline.turn_statuses)

    window._request_history_snapshot(1)
    client.result("selection:1:turns", {"turns": "invalid"})
    client.result(
        "selection:1:items",
        {
            "next_cursor": "wrong-cursor",
            "turn_model_metadata": {"turn-evil": {"model_candidates": []}},
        },
    )

    assert not window._history_requests.in_flight
    assert tuple(window._history_timeline.entries) == entries
    assert window._history_timeline.next_cursor == cursor
    assert window._history_timeline.turn_model_metadata == model_metadata
    assert window._history_timeline.turn_statuses == turn_statuses
    assert "turns" in window.history_status_label.text().lower()
    assert "items" in window.history_status_label.text().lower()

    window._request_history_snapshot(1)
    assert window._history_requests.in_flight
    client.result(
        "selection:1:turns",
        {"turns": [{"id": "turn-1", "status": "in_progress"}]},
    )
    client.result(
        "selection:1:items",
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": {"id": "item-1", "type": "agentMessage", "text": "last good"},
                }
            ],
            "next_cursor": cursor,
            "turn_model_metadata": model_metadata,
        },
    )
    assert not window._history_requests.in_flight
    assert not window.history_status_label.isVisible()

    window._request_selected_history()
    client.result(
        "selection:1:history:turns",
        {"turns": [{"id": "turn-1", "status": "in_progress"}]},
    )
    client.result(
        "selection:1:history:items",
        {
            "items": [],
            "next_cursor": 42,
            "turn_model_metadata": [],
        },
    )
    assert not window._history_requests.in_flight
    assert tuple(window._history_timeline.entries) == entries
    assert window._history_timeline.next_cursor == cursor
    assert window._history_timeline.turn_model_metadata == model_metadata
    assert "items" in window.history_status_label.text().lower()

    window._request_selected_history()
    client.result(
        "selection:1:history:turns",
        {"turns": [{"id": "turn-1", "status": "in_progress"}]},
    )
    client.result(
        "selection:1:history:items",
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": {"id": "item-1", "type": "agentMessage", "text": "last good"},
                }
            ],
            "next_cursor": cursor,
        },
    )
    assert not window.history_status_label.isVisible()

    window._request_older_history()
    older_key = f"selection:1:older:{cursor}"
    assert window._history_requests.in_flight
    client.result(older_key, {"items": None, "next_cursor": "wrong-cursor"})

    assert not window._history_requests.in_flight
    assert tuple(window._history_timeline.entries) == entries
    assert window._history_timeline.next_cursor == cursor
    assert window.history_status_label.isVisible()

    window._request_older_history()
    assert window._history_requests.in_flight
    client.result(older_key, {"items": [], "next_cursor": "cursor-2"})
    assert not window._history_requests.in_flight
    assert window._history_timeline.next_cursor == "cursor-2"


def test_v2_invalid_detail_and_status_responses_keep_last_good_selection_state(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    _seed_v2_selected_history(window, client)
    entries = tuple(window._history_timeline.entries)
    activity_rows = window._activity_state.rows

    assert window._selection_read_binding.get_json(
        "/ui-api/threads/thread-a", key="selection:1:detail"
    )
    client.result("selection:1:detail", [])
    assert window.thread_title_label.text() == "Last good"
    assert window._thread_context_label.text() == "C:/last-good"
    assert "detail" in window.history_status_label.text().lower()

    assert window._selection_read_binding.get_json(
        "/ui-api/threads/thread-a", key="selection:1:detail"
    )
    client.result("selection:1:detail", {"id": "thread-b", "name": "Wrong"})
    assert window.thread_session.selected_thread_id == "thread-a"
    assert window.thread_title_label.text() == "Last good"
    assert window._thread_context_label.text() == "C:/last-good"
    assert tuple(window._history_timeline.entries) == entries
    assert "detail" in window.history_status_label.text().lower()

    window._request_selected_status()
    client.result("selection:1:status", [])
    assert window.thread_session.thread_turn_statuses["thread-a"] == "in_progress"
    assert window._activity_state.rows == activity_rows
    assert "status" in window.history_status_label.text().lower()

    window._request_selected_status()
    client.result(
        "selection:1:status",
        {"thread_id": "thread-b", "state": "in_progress", "recent_activities": []},
    )
    assert window.thread_session.thread_turn_statuses["thread-a"] == "in_progress"
    assert window._activity_state.rows == activity_rows
    assert "status" in window.history_status_label.text().lower()

    assert window._selection_read_binding.get_json(
        "/ui-api/threads/thread-a", key="selection:1:detail"
    )
    client.result("selection:1:detail", {"id": "thread-a", "name": "Recovered"})
    assert window.thread_title_label.text() == "Recovered"
    assert "detail" not in window.history_status_label.text().lower()
    assert "status" in window.history_status_label.text().lower()

    window._request_selected_status()
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "completed", "recent_activities": []},
    )
    assert not window.history_status_label.isVisible()


def test_v2_valid_empty_items_is_a_successful_empty_history(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result("selection:1:detail", {"id": "thread-a", "name": "Alpha"})
    client.result("selection:1:turns", {"turns": []})
    client.result("selection:1:items", {"items": [], "next_cursor": None})
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "completed", "recent_activities": []},
    )

    assert window._history_timeline.entries == []
    assert window._history_timeline.next_cursor is None
    assert window.history_pane._empty_label.text() == "No conversation history."
    assert not window.history_status_label.isVisible()


def test_v2_history_feedback_survives_hidden_page_and_resets_on_selection_change(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    _seed_v2_selected_history(window, client)
    assert window._selection_read_binding.get_json(
        "/ui-api/threads/thread-a", key="selection:1:detail"
    )
    client.failure("selection:1:detail", "detail unavailable")
    assert "detail unavailable" in window.history_status_label.text()

    window.workflow_button.click()
    window.thread_button.click()
    assert "detail unavailable" in window.history_status_label.text()

    window._on_thread_selected("thread-b")
    assert window.thread_session.selected_thread_id == "thread-b"
    assert window.thread_session.selection_generation == 2
    assert "detail unavailable" not in window.history_status_label.text()
    assert "Loading history" in window.history_status_label.text()


def test_v2_exit_stops_selected_refresh_stream_and_requests(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "completed", "recent_activities": []},
    )
    window._history_stream.schedule_reconnect(window._history_stream._stream_generation)
    assert runtime.timers.selected_status_timer.isActive()
    assert runtime.timers.selected_stream_retry_timer.isActive()

    runtime.request_sigint()
    runtime._on_signal_tick()

    assert runtime._exit_finished
    assert not runtime.timers.selected_status_timer.isActive()
    assert not runtime.timers.history_refresh_timer.isActive()
    assert not runtime.timers.selected_stream_retry_timer.isActive()
    assert client.stopped_streams >= 1
    assert client.aborted_groups.count("selection:") >= 2
    assert client.aborted_all


def test_v2_selected_activity_updates_shared_status_and_notification_dedupe(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, settings = v2_shell_factory()
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "completed", "recent_activities": []},
    )
    settings.values["notifications/approval_enabled"] = True
    shown: list[tuple[str, str]] = []
    window._notification_controller._show_message = lambda title, body: shown.append((title, body))
    activity = {
        "activity_id": "approval-one",
        "thread_id": "thread-a",
        "turn_id": "turn-1",
        "type": "approval_requested",
        "status": "requested",
        "summary": "Approval needed",
        "details": {"request_id": "approval-1"},
    }

    client.global_activity(1, activity)
    client.activity(1, activity)
    client.activity(1, activity)

    assert len(shown) == 1
    assert len(window._activity_state.rows) == 1
    assert window.thread_session.thread_turn_statuses["thread-a"] == "needs_approval"
    assert not client.json_posts


def test_v2_snapshot_duplicate_activity_still_hands_off_selected_notification(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, settings = v2_shell_factory()
    settings.values["notifications/approval_enabled"] = True
    shown: list[tuple[str, str]] = []
    window._notification_controller._show_message = lambda title, body: shown.append((title, body))
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    activity = {
        "activity_id": "snapshot-approval",
        "thread_id": "thread-a",
        "turn_id": "turn-1",
        "type": "approval_requested",
        "status": "requested",
        "summary": "Approval needed",
        "details": {"request_id": "request-1"},
    }
    client.result(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "completed",
            "recent_activities": [activity],
        },
    )
    assert shown == []
    assert len(window._activity_state.rows) == 1

    client.activity(1, activity)
    client.activity(1, activity)

    assert len(shown) == 1
    assert len(window._activity_state.rows) == 1
    assert window.thread_session.thread_turn_statuses["thread-a"] == "needs_approval"


def test_v2_stale_selected_activity_does_not_handoff_notifications(v2_shell_factory) -> None:
    window, client, runtime, _probe, settings = v2_shell_factory()
    settings.values["notifications/approval_enabled"] = True
    shown: list[tuple[str, str]] = []
    window._notification_controller._show_message = lambda title, body: shown.append((title, body))
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "completed", "recent_activities": []},
    )
    activity = {
        "activity_id": "stale-approval",
        "thread_id": "thread-a",
        "turn_id": "turn-1",
        "type": "approval_requested",
        "status": "requested",
        "summary": "Approval needed",
        "details": {"request_id": "request-1"},
    }

    client.activity(0, activity)
    client.activity(1, {**activity, "activity_id": "other-thread", "thread_id": "thread-b"})
    runtime._closing = True
    client.activity(1, {**activity, "activity_id": "closing-event"})
    runtime._closing = False

    assert shown == []
    assert window._activity_state.rows == ()


def test_v2_floating_newest_button_overlays_viewport_and_cancels_pending_restore() -> None:
    application = _application()
    pane = HistoryPane(floating_newest_button=True, center_content_max_width=960)
    pane.resize(520, 360)
    pane.show()
    entries = tuple(
        TimelineEntry(
            "turn-1",
            f"message-{index}",
            "Agent",
            "Agent",
            "\n".join(f"line {index}-{line}" for line in range(7)),
            None,
            (),
        )
        for index in range(24)
    )
    pane.set_timeline(entries)
    _process_layout(application)

    button = pane._floating_newest_button
    assert button is not None
    scrollbar = pane._scroll.verticalScrollBar()
    assert scrollbar.maximum() > 0
    assert not button.isVisible()
    assert button.parentWidget() is pane._scroll.viewport()
    assert button.accessibleName() == "Scroll to latest"
    assert pane._content_layout.indexOf(button) == -1
    assert pane._content.maximumWidth() == 960

    scrollbar.setValue(0)
    _process_layout(application)
    assert button.isVisible()
    viewport = pane._scroll.viewport()
    assert button.geometry().center().x() == viewport.rect().center().x()

    anchor_before = pane._visible_scroll_anchor()
    assert anchor_before is not None
    older = TimelineEntry("turn-0", "older", "User", "User", "question", None, ())
    pane.set_timeline((older, *entries), has_older=True, prepend=True)
    _process_layout(application)
    anchor_widget = pane._timeline_row_widgets[anchor_before[0]]
    assert anchor_widget.geometry().top() - scrollbar.value() == anchor_before[1]
    assert not pane._follow_newest
    assert button.isVisible()

    scrollbar.setValue(0)
    _process_layout(application)
    live_entry = TimelineEntry("turn-1", "live", "Agent", "Agent", "live update", None, ())
    pane.set_timeline((older, *entries, live_entry), has_older=True)
    _process_layout(application)
    assert scrollbar.value() == 0
    assert not pane._follow_newest
    assert button.isVisible()

    latest = TimelineEntry("turn-2", "latest", "Agent", "Agent", "new", None, ())
    pane.set_timeline((older, *entries, live_entry, latest), has_older=True)
    assert pane._scroll_restore_state is not None
    button.click()
    assert pane._follow_newest
    assert pane._scroll_restore_state is None
    assert not pane._scroll_restore_timer.isActive()
    _process_layout(application)
    assert scrollbar.value() == scrollbar.maximum()
    assert not button.isVisible()

    scrollbar.setValue(0)
    _process_layout(application)
    pane.hide()
    assert not button.isVisible()
    pane.show()
    _process_layout(application)
    assert button.isVisible()
    pane.set_empty_state("Select a thread to view history.")
    assert not button.isVisible()
    pane.close()


def test_v2_thread_list_error_state_survives_hidden_mode_and_success_clears_it(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()

    assert window.thread_load_status_label.text() == "Loading thread list…"
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    assert window.thread_list_activity.load_state.has_successful_snapshot
    assert not window.thread_load_status_label.isVisible()

    window.workflow_button.click()
    client.failure("threads", "temporary network failure")
    assert window.thread_list_activity.load_state.last_request_failed
    assert window.thread_pane.thread_count == 1

    window.thread_button.click()
    assert window.thread_load_status_label.isVisible()
    assert window.thread_load_status_label.text() == (
        "Could not refresh thread list. Showing the last successful list."
    )
    assert window.thread_pane.thread_count == 1
    assert window.thread_pane.thread_name("thread-a") == "Alpha"

    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    assert not window.thread_list_activity.load_state.last_request_failed
    assert not window.thread_load_status_label.isVisible()
    assert window.thread_pane.thread_count == 1


def test_v2_invalid_initial_thread_list_is_not_shown_as_empty_success(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()

    client.result("threads", {"threads": [None]})

    assert not window.thread_list_activity.load_state.has_successful_snapshot
    assert window.thread_list_activity.load_state.last_request_failed
    assert window.thread_load_status_label.text() == "Could not load thread list."
    assert window.thread_pane.thread_count == 0


def test_v2_ignores_thread_list_failure_after_runtime_closing(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    state_before = window.thread_list_activity.load_state
    runtime.request_sigint()
    runtime._on_signal_tick()

    client.failure("threads", "late failure")

    assert window.thread_list_activity.load_state == state_before


def test_v2_thread_context_actions_keep_local_actions_and_disable_later_operations(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha", "cwd": str(Path.cwd())}]},
    )
    item_menu = window.thread_pane._context_menu_for_item(_thread_item(window, "thread-a"))
    assert item_menu is not None
    item_actions = {action.text(): action for action in item_menu.actions() if action.text()}
    assert not item_actions["Rename…"].isEnabled()
    assert item_actions["Copy thread ID"].isEnabled()
    assert item_actions["Copy thread information"].isEnabled()
    assert not item_actions["Copy thread content"].isEnabled()

    folder_menu = window.thread_pane._project_context_menu(str(Path.cwd()))
    folder_actions = {action.text(): action for action in folder_menu.actions() if action.text()}
    assert not folder_actions["Start a new thread…"].isEnabled()
    assert folder_actions["Open in Explorer"].isEnabled()
    assert folder_actions["Copy folder path"].isEnabled()
    assert folder_actions["Open in Terminal"].isEnabled()


def test_v2_global_stream_external_candidates_notifications_retry_and_stale_events(
    monkeypatch: pytest.MonkeyPatch, v2_shell_factory
) -> None:
    window, client, runtime, _probe, settings = v2_shell_factory()
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    shown: list[tuple[str, str]] = []
    window._notification_controller._show_message = lambda title, body: shown.append((title, body))
    settings.values["notifications/sound_enabled"] = True
    sounds: list[None] = []
    window._notification_controller._play_sound = lambda: sounds.append(None)
    activity = {
        "thread_id": "thread-a",
        "turn_id": "turn-a",
        "type": "turn_completed",
        "status": "completed",
        "summary": "Done",
        "details": {},
    }

    client.global_activity(99, activity)
    assert shown == []
    client.global_activity(1, activity)
    client.global_activity(1, activity)
    assert len(shown) == 1
    assert sounds == [None]
    assert not runtime.timers.global_stream_retry_timer.isActive()

    external = {
        "type": "external_threads",
        "threads": {"outside": {"id": "outside", "cwd": "C:/outside", "originator": "codex"}},
    }
    thread_list_renders: list[None] = []
    original_set_threads = window.thread_pane.set_threads

    def track_thread_list_render(*args: Any, **kwargs: Any) -> None:
        thread_list_renders.append(None)
        original_set_threads(*args, **kwargs)

    monkeypatch.setattr(window.thread_pane, "set_threads", track_thread_list_render)
    window.workflow_button.click()
    renders_before = window.thread_pane.thread_count
    client.global_activity(1, external)
    assert window.thread_session.selected_thread_id is None
    assert window.thread_list_activity.external_running_threads["outside"]["cwd"] == "C:/outside"
    assert window.thread_pane.thread_count == renders_before
    assert thread_list_renders == []

    window._apply_global_stream_state(1, "disconnected")
    assert runtime.timers.global_stream_retry_timer.interval() == 1_500
    assert "outside" not in window.thread_list_activity.external_running_threads
    assert window.thread_pane.thread_count == renders_before
    window._retry_global_stream()
    assert client.global_streams == [1, 1]
    window._apply_global_stream_state(1, "connected")
    assert not runtime.timers.global_stream_retry_timer.isActive()

    window.thread_button.click()
    assert window.thread_pane.thread_count == 1
    assert thread_list_renders == [None]
