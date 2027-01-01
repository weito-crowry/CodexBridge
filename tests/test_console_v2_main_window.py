from __future__ import annotations

import hashlib
import importlib
from collections.abc import Mapping
from dataclasses import fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QProcess, QSettings, Qt, QTimer
from PySide6.QtGui import QAction, QDesktopServices, QInputMethodEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTreeWidgetItem,
    QWidget,
)

from codex_bridge.config import WorkflowProjectConfig, WorkflowWorkspaceConfig
from codex_bridge.console import thread_interactions
from codex_bridge.console.bridge_process_recovery import (
    BridgeEndpoint,
    BridgeRuntimeConfig,
    ManagedBridgeIdentity,
)
from codex_bridge.console.codex_resolver import CodexResolution
from codex_bridge.console.codex_updates import CodexUpdateInfo
from codex_bridge.console.common.runtime import RuntimeController
from codex_bridge.console.composer_widget import ComposerWidget
from codex_bridge.console.config import ConsoleConfig
from codex_bridge.console.console_restart import ConsoleRestartHandoff
from codex_bridge.console.runtime_launcher import DetachedLaunchResult
from codex_bridge.console.tunnel_supervisor import TunnelActionState
from codex_bridge.console.usage_history import get_usage_samples
from codex_bridge.console.v2 import main_window as v2_main_window
from codex_bridge.console.v2 import usage_feature as v2_usage_feature
from codex_bridge.console.widgets import HistoryPane, TimelineEntry
from tests.console_main_window_test_support import (
    FakeClient,
    FakeCodexProbe,
    FakeCodexUpdateProbe,
    FakeDiagnosticsReader,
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


class FakeConsoleRestartLauncher:
    def __init__(self, *, started: bool = True) -> None:
        self.started = started
        self.calls: list[object] = []

    def launch(self, handoff: object) -> DetachedLaunchResult:
        self.calls.append(handoff)
        return DetachedLaunchResult(self.started, 9876 if self.started else None)

    def cancel(self, _process_id: int | None) -> None:
        raise AssertionError("unexpected replacement Console cancellation")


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
    config: ConsoleConfig | None = None,
    diagnostics_reader: FakeDiagnosticsReader | None = None,
    codex_update_probe: FakeCodexUpdateProbe | None = None,
):
    from tests.console_main_window_test_support import _config

    application = _application()
    console_config = config or _config()
    client = FakeClient()
    probe = FakeCodexProbe()
    runtime = RuntimeController(
        console_config,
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
        console_config,
        api_client=client,
        runtime_controller=runtime,
        appearance_settings=settings,
        ui_version="v2",
        tray_available=False,
        quit_application=quit_application,
        diagnostics_reader=diagnostics_reader or FakeDiagnosticsReader(),
        codex_update_probe=codex_update_probe or FakeCodexUpdateProbe(),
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


def _enable_v2_composer_control(
    window: Any,
    client: FakeClient,
    runtime: RuntimeController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime, "_detached_launch_started", True)
    monkeypatch.setattr(runtime, "_runtime_state", "console_started")
    monkeypatch.setattr(runtime, "_control_token", "private-test-token")
    monkeypatch.setattr(runtime, "_bridge_generation", 7)
    runtime._view_callbacks.sync_composer_ownership()
    assert len(client.control_json_gets) == 1
    key = client.control_json_gets[0][2]
    client.control_json_result(key, {"models": [], "defaults": {}})
    assert window.composer_controller.state.control_available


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


def _instrument_v2_workflow_client(client: FakeClient):
    calls: list[dict[str, object]] = []
    aborted: list[str] = []

    def record(kind: str, *, key: str, token: str, **values: object) -> bool:
        calls.append({"kind": kind, "key": key, "token": token, **values})
        return True

    client.get_control_workflows = (
        lambda token, *, key, definition_id=None, revision=None, unassigned=False: record(
            "list",
            key=key,
            token=token,
            **{
                key: value
                for key, value in (
                    ("definition_id", definition_id),
                    ("revision", revision),
                    ("unassigned", unassigned),
                )
                if value is not None and value is not False
            },
        )
    )
    client.get_control_workflow_detail = lambda workflow_id, token, *, key: record(
        "detail", key=key, token=token, workflow_id=workflow_id
    )
    client.get_control_workflow_result = lambda workflow_id, token, *, key: record(
        "result", key=key, token=token, workflow_id=workflow_id
    )
    client.get_control_workflow_tasks = lambda workflow_id, token, *, key, projection_version: (
        record(
            "tasks",
            key=key,
            token=token,
            workflow_id=workflow_id,
            projection_version=projection_version,
        )
    )
    client.get_control_workflow_task_events = (
        lambda workflow_id, token, *, after_id, limit, key, projection_version: record(
            "events",
            key=key,
            token=token,
            workflow_id=workflow_id,
            after_id=after_id,
            limit=limit,
            projection_version=projection_version,
        )
    )
    client.get_control_workflow_definition_graph = lambda definition_id, revision, token, *, key: (
        record(
            "definition_graph",
            key=key,
            token=token,
            definition_id=definition_id,
            revision=revision,
        )
    )
    client.post_control_workflow = lambda token, payload, *, key: record(
        "start", key=key, token=token, payload=payload
    )
    client.abort_workflow_request = lambda key: aborted.append(key)
    return calls, aborted


def _make_v2_workflow_ready(runtime: RuntimeController, token: str = "v2-workflow-token") -> None:
    runtime._detached_launch_started = True
    runtime._runtime_state = "console_started"
    runtime._control_token = token
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._bridge_transition = False
    runtime._view_callbacks.notify_workflow_readiness()


def _trigger_v2_refresh_all(window: Any) -> None:
    menu = window._settings_menu
    assert menu is not None
    actions = [action for action in menu.actions() if action.data() == "refresh-all"]
    assert len(actions) == 1
    actions[0].trigger()


def _make_v2_exit_immediate(runtime: RuntimeController) -> None:
    runtime._detached_launch_started = False
    runtime._control_token = None
    runtime._bridge_ready = False
    runtime._app_server_ready = False
    runtime._runtime_state = "unavailable"
    runtime._bridge_transition = False


def _v2_definition_summary(
    definition_id: str, name: str, *, revision: int = 1
) -> dict[str, object]:
    return {
        "definition_id": definition_id,
        "latest_revision": revision,
        "document_name": name,
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
        "updated_at": "2026-12-13T12:00:00+00:00",
        "etag": '"workflow-definition-v2-' + "c" * 64 + '"',
    }


def _v2_definition_detail(
    definition_id: str,
    *,
    revision: int = 1,
    source: str = "document:\n  name: Definition\n",
    etag: str = '"workflow-definition-v2-' + "d" * 64 + '"',
) -> dict[str, object]:
    return {
        "definition_id": definition_id,
        "revision": revision,
        "etag": etag,
        "source_yaml": source,
        "max_live_codex_jobs": 1,
        "document_name": "Definition",
        "created_at": "2026-12-13T12:00:00+00:00",
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
    }


def _succeed_v2_definition_layout(client: FakeClient, definition_id: str, revision: int) -> None:
    layout_call = client.workflow_definition_calls[-1]
    assert layout_call[0] == "layout"
    assert layout_call[3] == (definition_id, revision)
    client.workflow_succeeded.emit(
        layout_call[1],
        200,
        {
            "definition_id": definition_id,
            "definition_revision": revision,
            "layout_revision": 0,
            "created_at": None,
            "schema_version": 1,
            "layout": {"schema_version": 1, "scopes": {}},
        },
    )


def _load_v2_saved_revision(
    window: Any,
    client: FakeClient,
    *,
    definition_id: str,
    latest_revision: int,
    selected_revision: int,
    additional_definitions: tuple[tuple[str, str, int], ...] = (),
) -> None:
    window.workflow_button.click()
    definition_list = client.workflow_definition_calls[-1]
    assert definition_list[0] == "list"
    client.workflow_succeeded.emit(
        definition_list[1],
        200,
        {
            "definitions": [
                _v2_definition_summary(definition_id, "Saved recipe", revision=latest_revision),
                *[
                    _v2_definition_summary(other_id, name, revision=revision)
                    for other_id, name, revision in additional_definitions
                ],
            ],
            "next_cursor": None,
        },
    )
    latest = client.workflow_definition_calls[-1]
    assert latest[0] == "detail"
    latest_payload = _v2_definition_detail(definition_id, revision=latest_revision)
    latest_payload.update(
        {
            "max_live_codex_jobs": 3,
            "contract": {
                "input_schema": {
                    "type": "object",
                    "properties": {"count": {"type": "integer"}},
                }
            },
            "contract_version": 2,
            "contract_sha256": "c" * 64,
            "binding_digest": "d" * 64,
        }
    )
    client.workflow_succeeded.emit(latest[1], 200, latest_payload)
    _succeed_v2_definition_layout(client, definition_id, latest_revision)
    if selected_revision != latest_revision:
        editor = window._workflow_feature.definition_editor
        editor.revision_spin.setValue(selected_revision)
        historical = client.workflow_definition_calls[-1]
        assert historical[0] == "detail"
        assert historical[3] == (definition_id, selected_revision)
        historical_payload = _v2_definition_detail(definition_id, revision=selected_revision)
        historical_payload.update(
            {
                "max_live_codex_jobs": 3,
                "contract": {
                    "input_schema": {
                        "type": "object",
                        "properties": {"count": {"type": "integer"}},
                    }
                },
                "contract_version": 2,
                "contract_sha256": "c" * 64,
                "binding_digest": "d" * 64,
            }
        )
        client.workflow_succeeded.emit(historical[1], 200, historical_payload)
        _succeed_v2_definition_layout(client, definition_id, selected_revision)


def _open_v2_workflow_runs(window: Any) -> Any:
    window.workflow_button.click()
    workspace = window._shell.workflow_page
    workspace.set_subpage("runs")
    return workspace


def _succeed_v2_workflow_call(
    client: FakeClient, call: Mapping[str, object], payload: object
) -> None:
    client.workflow_succeeded.emit(call["key"], 200, payload)


@pytest.mark.parametrize(("language", "expected_label"), [("en", "Success"), ("ja-JP", "成功")])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_v2_workflow_status_projection_uses_locale_and_theme(
    v2_shell_factory,
    language: str,
    expected_label: str,
    theme: str,
) -> None:
    from codex_bridge.console.workflow_controller import WorkflowDetailSnapshot

    settings = FakeSettings()
    settings.values["language"] = language
    settings.values["appearance/mode"] = theme
    window, _client, _runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    workflow_id = "workflow-locale-theme"
    window._shell.workflow_page.set_workflows(
        [
            {
                "workflow_id": workflow_id,
                "run_id": "run-locale-theme",
                "status": "succeeded",
                "business_status": "READY_FOR_REVIEW",
                "status_verified": True,
                "created_at": "created",
                "updated_at": "updated",
            }
        ],
        selected_workflow_id=workflow_id,
    )
    window._shell.workflow_page.set_selected_workflow_id(workflow_id)
    window._shell.workflow_page.set_detail(
        WorkflowDetailSnapshot.from_payload(
            {
                "workflow_id": workflow_id,
                "run_id": "run-locale-theme",
                "status": "succeeded",
                "business_status": "READY_FOR_REVIEW",
            }
        )
    )

    item = window._shell.workflow_page.workflow_list.topLevelItem(0)
    assert item is not None
    assert item.text(1) == expected_label
    status_label = window._shell.workflow_page.status_value_label
    assert status_label.text() == expected_label
    assert status_label.property("workflowStatusState") == "success"
    expected_color = window._appearance_controller.theme.tokens.link
    list_color = item.foreground(1).color()
    detail_color = status_label.palette().color(status_label.foregroundRole())
    assert list_color == detail_color == expected_color
    assert item.toolTip(1) == status_label.toolTip()
    assert expected_label in status_label.toolTip()


@pytest.mark.parametrize(
    ("language", "expected_label", "expected_business_label"),
    [
        ("en", "Workflow completed (business status not set)", "Business status: not set"),
        ("ja-JP", "ワークフローは正常終了（業務状態は未設定）", "業務状態: 未設定"),
    ],
)
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_v2_workflow_without_business_status_shows_lifecycle_completion_in_locale_and_theme(
    v2_shell_factory,
    language: str,
    expected_label: str,
    expected_business_label: str,
    theme: str,
) -> None:
    from codex_bridge.console.workflow_controller import WorkflowDetailSnapshot

    settings = FakeSettings()
    settings.values["language"] = language
    settings.values["appearance/mode"] = theme
    window, _client, _runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    workflow_id = "workflow-terminal-without-business-status"
    history = window._shell.workflow_page
    history.set_workflows(
        [
            {
                "workflow_id": workflow_id,
                "run_id": "run-terminal-without-business-status",
                "status": "succeeded",
                "business_status": None,
                "status_verified": True,
                "created_at": "created",
                "updated_at": "updated",
            }
        ],
        selected_workflow_id=workflow_id,
    )
    history.set_selected_workflow_id(workflow_id)
    history.set_detail(
        WorkflowDetailSnapshot.from_payload(
            {
                "workflow_id": workflow_id,
                "run_id": "run-terminal-without-business-status",
                "status": "succeeded",
                "business_status": None,
                "terminal": True,
                "worker_state": "completed",
            }
        )
    )

    item = history.workflow_list.topLevelItem(0)
    assert item is not None
    assert item.text(1) == expected_label
    assert history.status_value_label.text() == expected_label
    assert history.status_value_label.property("workflowStatusState") == "success"
    assert expected_business_label in history.detail_text.toPlainText()
    assert expected_business_label in history.status_value_label.toolTip()
    expected_color = window._appearance_controller.theme.tokens.link
    assert (
        item.foreground(1).color()
        == history.status_value_label.palette().color(history.status_value_label.foregroundRole())
        == expected_color
    )


def test_v2_startup_reads_language_before_constructing_first_view(v2_shell_factory) -> None:
    from codex_bridge.console.i18n import language

    settings = FakeSettings()
    settings.values["language"] = "ja-JP"
    window, _client, _runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)

    assert language() == "ja-JP"
    assert window.thread_button.text() == "スレッド"
    assert window._shell.header.settings_button.text() == "設定"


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
            # These windows use a fake runtime; do not ask a fake managed Bridge to stop.
            if runtime._exit_callbacks is not None:
                runtime._exit_callbacks = replace(runtime._exit_callbacks, prepare_exit=None)
            runtime._detached_launch_started = False
            runtime._control_token = None
            runtime._bridge_ready = False
            runtime._app_server_ready = False
            runtime._runtime_state = "unavailable"
            runtime._bridge_transition = False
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


@pytest.fixture
def managed_v2_shell(v2_shell_factory, monkeypatch: pytest.MonkeyPatch):
    created: list[tuple[RuntimeController, bool, str, str | None, int]] = []

    def create(*args: Any, **kwargs: Any):
        window, client, runtime, probe, settings = v2_shell_factory(*args, **kwargs)
        created.append(
            (
                runtime,
                runtime._detached_launch_started,
                runtime._runtime_state,
                runtime._control_token,
                runtime._bridge_generation,
            )
        )
        _enable_v2_composer_control(window, client, runtime, monkeypatch)
        return window, client, runtime, probe, settings

    yield create

    for runtime, managed, state, token, generation in created:
        runtime._detached_launch_started = managed
        runtime._runtime_state = state
        runtime._control_token = token
        runtime._bridge_generation = generation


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
        ("active-threads", "/ui-api/threads"),
    ]
    assert runtime.timers.thread_timer.isActive()
    assert runtime.timers.health_timer.isActive()
    assert not runtime.timers.external_thread_timer.isActive()
    assert not runtime.timers.selected_status_timer.isActive()
    assert window.connection_status_label.text() == "● Checking"
    assert "Health: Not observed" in window.connection_status_label.toolTip()
    assert window.thread_load_status_label.text() == "Loading thread list…"

    client.result("health:0", {"status": "ok"})
    client.result("bridge-status:0", {"bridge": "ready", "app_server": "ready"})

    assert runtime.snapshot().health_observed
    assert runtime.snapshot().status_observed
    assert runtime.snapshot().runtime_state == "external"
    assert not runtime.snapshot().control_available
    assert window.connection_status_label.text() == "● Needs attention"
    assert "External Bridge" in window.connection_status_label.toolTip()
    assert "Tunnel: unavailable" in window.connection_status_label.toolTip()
    assert client.global_streams == [1]
    assert client.streams == []
    assert "console/v1/geometry" not in settings.values


def test_v2_thread_list_load_more_uses_the_normal_next_cursor(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()

    client.result(
        "threads",
        {"threads": [{"id": "thread-1", "name": "First"}], "next_cursor": "thread-page-2"},
    )
    client.result("active-threads", {"threads": [], "external_threads": []})

    assert not window.thread_pane.load_more_button.isHidden()
    window.thread_pane.load_more_button.click()

    assert client.requests[-1] == (
        "threads-more",
        "/ui-api/threads",
        {"limit": 100, "cursor": "thread-page-2"},
    )
    client.result(
        "threads-more",
        {"threads": [{"id": "thread-2", "name": "Second"}], "next_cursor": None},
    )

    assert window.thread_pane.thread_count == 2
    assert window.thread_pane.load_more_button.isHidden()
    window.close()


def test_v2_restart_handoff_reconnects_with_managed_bridge_ownership() -> None:
    from tests.console_main_window_test_support import _config

    application = _application()
    config = _config()
    client = FakeClient()
    probe = FakeCodexProbe()
    tunnel = StableTunnel()
    runtime = RuntimeController(
        config,
        client,
        parent=application,
        codex_probe=probe,
        runtime_launcher=FakeLauncher(),
        tunnel_supervisor=tunnel,
    )
    runtime_config = BridgeRuntimeConfig(
        (
            BridgeEndpoint("mcp", "127.0.0.1", 18_000),
            BridgeEndpoint("ui", "127.0.0.1", 18_001),
        ),
        2.0,
    )
    identity = ManagedBridgeIdentity(4321, 123456, "C:/runtime/python.exe", 3, runtime_config)
    handoff = ConsoleRestartHandoff(
        parent_pid=99,
        parent_creation_time_100ns=88,
        managed_launch=True,
        control_token="restart-control-token",
        detached_pid=identity.pid,
        detached_process_creation_time_100ns=identity.creation_time_100ns,
        managed_bridge_identity=identity,
        managed_bridge_runtime_config=runtime_config,
        launch_generation=identity.generation,
        tunnel=None,
    )
    runtime.restore_console_restart_handoff(handoff)
    settings = FakeSettings()
    window = _main_window_type()(
        config,
        api_client=client,
        runtime_controller=runtime,
        appearance_settings=settings,
        ui_version="v2",
        tray_available=False,
        diagnostics_reader=FakeDiagnosticsReader(),
        codex_update_probe=FakeCodexUpdateProbe(),
    )

    assert runtime._control_token == "restart-control-token"
    assert runtime._managed_bridge_identity == identity
    assert runtime._detached_launch_started
    assert [(key, path) for key, path, _query in client.requests] == [
        ("health:0", "/healthz"),
        ("bridge-status:0", "/ui-api/status"),
        ("threads", "/ui-api/threads"),
        ("active-threads", "/ui-api/threads"),
    ]
    client.result("health:0", {"status": "ok"})
    client.result("bridge-status:0", {"bridge": "ready", "app_server": "ready"})
    assert runtime.snapshot().control_available
    runtime._closing = True
    window.close()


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


def test_v2_console_restart_preserves_runtime_and_window_settings() -> None:
    window, client, runtime, _probe, settings = _window()
    window.resize(760, 520)
    window.show()
    _application().processEvents()
    restart_launcher = FakeConsoleRestartLauncher()
    runtime._console_restart_launcher = restart_launcher
    workflow_shutdowns: list[bool] = []
    quit_calls: list[bool] = []
    callbacks = runtime._exit_callbacks
    assert callbacks is not None
    runtime.bind_exit_callbacks(
        replace(
            callbacks,
            shutdown_workflows=lambda: workflow_shutdowns.append(True),
            quit_application=lambda: quit_calls.append(True),
        )
    )

    runtime.request_console_restart()

    assert len(restart_launcher.calls) == 1
    assert runtime._exit_finished
    assert runtime.tunnel.closed == 0
    assert workflow_shutdowns == []
    assert client.control_requests == []
    assert client.aborted_all
    assert settings.values["console/v2/geometry"]
    assert settings.values["console/v2/maximized"] is False
    assert quit_calls == [True]
    window.close()


def test_v2_console_restart_respects_existing_unsaved_edit_guard() -> None:
    window, _client, runtime, _probe, _settings = _window()
    restart_launcher = FakeConsoleRestartLauncher()
    runtime._console_restart_launcher = restart_launcher
    callbacks = runtime._exit_callbacks
    assert callbacks is not None
    runtime.bind_exit_callbacks(replace(callbacks, prepare_exit=lambda: False))

    runtime.request_console_restart()

    assert restart_launcher.calls == []
    assert not runtime._closing
    assert not runtime._exit_finished
    assert not runtime._console_restart_requested
    runtime._closing = True
    window.close()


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


def test_v2_usage_entrypoints_share_the_existing_history_window(v2_shell_factory) -> None:
    window, _client, _runtime, _probe, _settings = v2_shell_factory()
    assert window._usage_feature.stale
    assert "Stale" in window._shell.header.usage_status_label.text()

    usage_action = next(
        action for action in window._settings_menu.actions() if action.data() == "usage"
    )
    assert usage_action.isEnabled()
    usage_action.trigger()
    history_window = window._usage_feature.history_window
    assert history_window is not None
    assert history_window.isVisible()

    window._shell.header.usage_status_label.activated.emit()

    assert window._usage_feature.history_window is history_window


def test_v2_usage_history_window_tracks_existing_appearance_theme(v2_shell_factory) -> None:
    window, _client, _runtime, _probe, _settings = v2_shell_factory()
    window._open_usage_history_window()
    history_window = window._usage_feature.history_window
    assert history_window is not None
    assert history_window._appearance.scheme == "light"

    window._appearance_controller.set_mode("Dark")

    assert history_window._appearance.scheme == "dark"


def _set_v2_usage_ready(window: Any, runtime: RuntimeController) -> None:
    runtime._runtime_state = "external"
    runtime._bridge_generation = 7
    runtime._control_token = "fake-external-token"
    runtime._health_observed = True
    runtime._status_observed = True
    runtime._health_ok = True
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    window._usage_feature.begin_sequence()


def _v2_usage_payload(*, five_hour_used: int = 100, weekly_used: int = 25) -> dict[str, object]:
    return {
        "rateLimits": {
            "primary": {
                "windowDurationMins": 300,
                "usedPercent": five_hour_used,
                "resetsAt": "2026-12-14T13:00:00Z",
            },
            "weekly": {
                "windowDurationMins": 10080,
                "usedPercent": weekly_used,
                "resetsAt": "2026-12-18T13:00:00Z",
            },
        }
    }


def test_v2_usage_initial_periodic_manual_and_auth_refresh_use_shared_api(
    isolated_usage_history_path: Path,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    _set_v2_usage_ready(window, runtime)

    window._on_usage_initial_timeout()
    assert window._usage_feature.request_mode == "initial"
    assert client.requests[-1][:2] == ("usage", "/ui-api/account/rate-limits")
    client.result("usage", _v2_usage_payload())
    assert window._usage_feature.usage.five_hour is not None
    assert window._usage_feature.usage.five_hour.remaining_percent == 0
    assert window._usage_feature.usage.weekly is not None
    assert window._usage_feature.usage.weekly.remaining_percent == 75
    assert "Updated:" in window._shell.header.usage_status_label.toolTip()
    assert window._usage_feature.stale is False

    window._on_usage_poll_timeout()
    assert window._usage_feature.request_mode == "periodic"
    client.result("usage", _v2_usage_payload(five_hour_used=40, weekly_used=30))
    assert window._usage_feature.usage.five_hour is not None
    assert window._usage_feature.usage.five_hour.remaining_percent == 60

    window._open_usage_history_window()
    history_window = window._usage_feature.history_window
    assert history_window is not None
    history_window.refresh_button.click()
    assert window._usage_feature.request_mode == "manual"
    client.result("usage", _v2_usage_payload(five_hour_used=10, weekly_used=20))

    window._account_auth_controller._ports.request_usage(True)
    assert window._usage_feature.request_mode == "manual"
    client.result("usage", _v2_usage_payload(five_hour_used=5, weekly_used=15))

    samples = get_usage_samples(
        0.0,
        4_102_444_800.0,
        database_path=isolated_usage_history_path,
    )
    assert len(samples) == 1
    assert samples[0].five_hour_remaining == 95
    assert samples[0].weekly_remaining == 85


def test_v2_refresh_all_menu_preserves_thread_and_workflow_mode_contracts(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    _set_v2_usage_ready(window, runtime)

    _trigger_v2_refresh_all(window)
    assert window._usage_feature.request_mode == "manual"
    assert sum(key == "usage" for key, _path, _query in client.requests) == 1
    client.result("usage", _v2_usage_payload())

    window.workflow_button.click()
    usage_requests_before_workflow_refresh = sum(
        key == "usage" for key, _path, _query in client.requests
    )
    _trigger_v2_refresh_all(window)

    assert sum(key == "usage" for key, _path, _query in client.requests) == (
        usage_requests_before_workflow_refresh
    )


def test_v2_usage_failure_keeps_last_good_stale_and_never_records_invalid_data(
    isolated_usage_history_path: Path,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    _set_v2_usage_ready(window, runtime)
    window._usage_feature.request_usage(force=True)
    client.result("usage", _v2_usage_payload(five_hour_used=35, weekly_used=55))
    window._open_usage_history_window()
    history_window = window._usage_feature.history_window
    assert history_window is not None

    before = window._usage_feature.usage
    before_samples = get_usage_samples(
        0.0,
        4_102_444_800.0,
        database_path=isolated_usage_history_path,
    )
    window._usage_feature.request_usage(force=True)
    client.result("usage", {"rateLimits": {"primary": {"windowDurationMins": 5}}})

    after_samples = get_usage_samples(
        0.0,
        4_102_444_800.0,
        database_path=isolated_usage_history_path,
    )
    assert window._usage_feature.usage == before
    assert window._usage_feature.stale
    assert "Stale" in window._shell.header.usage_status_label.text()
    assert history_window.live_label.text() == "Stale"
    assert "Updated " in history_window.updated_label.text()
    assert len(after_samples) == len(before_samples)

    window._usage_feature.request_usage(force=True)
    window._usage_feature.invalidate_sequence()
    requests_after_invalidation = list(client.requests)
    assert client.aborted_groups[-1] == "usage"
    client.result("usage", _v2_usage_payload(five_hour_used=0, weekly_used=0))
    assert window._usage_feature.usage == before
    assert client.requests == requests_after_invalidation
    assert len(
        get_usage_samples(
            0.0,
            4_102_444_800.0,
            database_path=isolated_usage_history_path,
        )
    ) == len(before_samples)


def test_v2_usage_exit_aborts_in_flight_request_and_ignores_late_reply(
    isolated_usage_history_path: Path,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window._usage_feature.request_usage(force=True)

    runtime._begin_exit()

    assert runtime._exit_finished
    assert "usage" in client.aborted_groups
    assert not runtime.timers.usage_poll_timer.isActive()
    client.result("usage", _v2_usage_payload(five_hour_used=0, weekly_used=0))
    assert window._usage_feature.usage.five_hour is None
    assert (
        get_usage_samples(
            0.0,
            4_102_444_800.0,
            database_path=isolated_usage_history_path,
        )
        == []
    )


def test_v2_turn_usage_snapshot_is_shared_by_stream_and_filtered_to_selected_thread(
    monkeypatch: pytest.MonkeyPatch,
    isolated_usage_history_path: Path,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    _set_v2_usage_ready(window, runtime)
    runtime.timers.usage_initial_timer.stop()
    window._on_thread_selected("thread-a")
    window._history_timeline.entries = [
        TimelineEntry("turn-a", "item-a", "message", "User", "hello", None, ())
    ]
    rendered: list[dict[str, object]] = []
    original_set_timeline = window._history_pane.set_timeline

    def capture_timeline(*args: object, **kwargs: object) -> None:
        rendered.append(dict(kwargs))
        original_set_timeline(*args, **kwargs)

    monkeypatch.setattr(window._history_pane, "set_timeline", capture_timeline)
    client.activity_received.emit(
        window._history_stream._stream_generation,
        {
            "thread_id": "thread-a",
            "turn_id": "turn-a",
            "type": "turn_completed",
            "status": "completed",
        },
    )
    window._history_stream._schedule_turn_usage_snapshot("thread-b", "turn-b")
    runtime.timers.turn_usage_snapshot_timer.stop()
    window._on_turn_usage_snapshot_timeout()

    assert window._usage_feature.request_mode == "turn_snapshot"
    client.result("usage", _v2_usage_payload(five_hour_used=20, weekly_used=40))

    assert window._usage_feature.usage_snapshots[("thread-a", "turn-a")] is not None
    assert window._usage_feature.usage_snapshots[("thread-b", "turn-b")] is not None
    assert window._usage_feature.usage.five_hour is None
    assert rendered
    snapshot_by_turn = rendered[-1]["turn_usage_snapshots"]
    assert isinstance(snapshot_by_turn, Mapping)
    assert "turn-a" in snapshot_by_turn
    assert "turn-b" not in snapshot_by_turn
    assert (
        get_usage_samples(
            0.0,
            4_102_444_800.0,
            database_path=isolated_usage_history_path,
        )
        == []
    )


@pytest.mark.parametrize("identity_change", ["generation", "token", "readiness"])
def test_v2_usage_invalidation_discards_pending_turns_before_a_new_sequence(
    v2_shell_factory,
    identity_change: str,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    _set_v2_usage_ready(window, runtime)
    runtime.timers.usage_initial_timer.stop()
    window._usage_feature.schedule_turn_snapshot("thread-a", "old-turn")
    window._on_turn_usage_snapshot_timeout()
    assert window._usage_feature.request_mode == "turn_snapshot"

    if identity_change == "generation":
        runtime._bridge_generation += 1
        window._usage_feature.synchronize_identity()
    elif identity_change == "token":
        runtime._control_token = "replacement-external-token"
        window._usage_feature.synchronize_identity()
    else:
        runtime._bridge_ready = False
        runtime._invalidate_usage_sequence()

    assert client.aborted_groups[-1] == "usage"
    assert not window._usage_feature._snapshots.pending_turns
    assert not window._usage_feature._snapshots.request_turns
    window._usage_feature.begin_sequence()
    runtime.timers.usage_initial_timer.stop()
    window._on_turn_usage_snapshot_timeout()
    assert window._usage_feature.request_mode is None
    client.result("usage", _v2_usage_payload())
    assert window._usage_feature.usage_snapshots[("thread-a", "old-turn")] is None


def test_v2_ready_runtime_snapshot_restarts_usage_after_identity_change(
    monkeypatch: pytest.MonkeyPatch,
    isolated_usage_history_path: Path,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    _set_v2_usage_ready(window, runtime)
    runtime.timers.usage_initial_timer.stop()
    window._on_usage_initial_timeout()
    assert window._usage_feature.request_mode == "initial"
    old_usage = window._usage_feature.usage
    usage_request_count = sum(key == "usage" for key, _path, _query in client.requests)
    sequence_begins: list[None] = []
    begin_sequence = window._usage_feature._requests.begin_sequence

    def record_sequence_begin() -> None:
        sequence_begins.append(None)
        begin_sequence()

    monkeypatch.setattr(window._usage_feature._requests, "begin_sequence", record_sequence_begin)

    runtime._control_token = "replacement-external-token"
    status_payload = {"bridge": "ready", "app_server": "ready"}
    assert runtime.apply_api_result(f"bridge-status:{runtime._bridge_generation}", status_payload)

    assert client.aborted_groups[-1] == "usage"
    assert not window._usage_feature._requests.request_in_flight
    assert runtime.timers.usage_initial_timer.isActive()
    assert runtime.timers.usage_poll_timer.isActive()
    assert not runtime.timers.usage_retry_timer.isActive()
    assert len(sequence_begins) == 1
    assert runtime.apply_api_result(f"bridge-status:{runtime._bridge_generation}", status_payload)
    assert len(sequence_begins) == 1
    assert sum(key == "usage" for key, _path, _query in client.requests) == usage_request_count

    client.result("usage", _v2_usage_payload(five_hour_used=1, weekly_used=2))
    assert window._usage_feature.usage == old_usage
    assert window._usage_feature.stale

    runtime.timers.usage_initial_timer.timeout.emit()
    assert window._usage_feature.request_mode == "initial"
    assert sum(key == "usage" for key, _path, _query in client.requests) == (
        usage_request_count + 1
    )
    client.result("usage", _v2_usage_payload(five_hour_used=35, weekly_used=45))
    assert not window._usage_feature.stale
    assert window._usage_feature.usage.five_hour is not None
    assert window._usage_feature.usage.five_hour.remaining_percent == 65

    runtime.timers.usage_poll_timer.timeout.emit()
    assert window._usage_feature.request_mode == "periodic"
    assert sum(key == "usage" for key, _path, _query in client.requests) == (
        usage_request_count + 2
    )
    client.result("usage", _v2_usage_payload(five_hour_used=25, weekly_used=35))
    assert not window._usage_feature.stale
    assert window._usage_feature.usage.five_hour is not None
    assert window._usage_feature.usage.five_hour.remaining_percent == 75


@pytest.mark.parametrize("blocked_state", ["not_ready", "closing"])
def test_v2_usage_identity_change_does_not_restart_when_not_ready_or_closing(
    v2_shell_factory,
    blocked_state: str,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    _set_v2_usage_ready(window, runtime)
    runtime.timers.usage_initial_timer.stop()
    runtime._control_token = "replacement-external-token"
    if blocked_state == "not_ready":
        runtime._bridge_ready = False
    else:
        runtime._closing = True

    runtime.publish_snapshot()

    assert not runtime.timers.usage_initial_timer.isActive()
    assert not runtime.timers.usage_poll_timer.isActive()
    requests_before_repeat = sum(key == "usage" for key, _path, _query in client.requests)
    runtime.publish_snapshot()
    assert sum(key == "usage" for key, _path, _query in client.requests) == requests_before_repeat
    assert not runtime.timers.usage_initial_timer.isActive()
    assert not runtime.timers.usage_poll_timer.isActive()
    runtime._closing = False


def test_v2_history_window_preserves_observation_time_across_redraw_and_refresh(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    first_expected = datetime(2026, 12, 14, 1, 2, tzinfo=UTC)
    second_expected = datetime(2026, 12, 14, 1, 4, tzinfo=UTC)
    observation_times = [first_expected, second_expected]

    class ObservationClock:
        @staticmethod
        def now() -> datetime:
            return observation_times.pop(0)

    monkeypatch.setattr(v2_usage_feature, "datetime", ObservationClock)
    window, client, runtime, _probe, _settings = v2_shell_factory()
    _set_v2_usage_ready(window, runtime)
    window._open_usage_history_window()
    history_window = window._usage_feature.history_window
    assert history_window is not None
    assert history_window.updated_label.text() == "Updated —"

    window._usage_feature.request_usage(force=True)
    assert history_window.updated_label.text() == "Updated —"
    client.result("usage", _v2_usage_payload(five_hour_used=35, weekly_used=55))
    first_observation = window._usage_feature._last_observed_at
    assert first_observation is not None
    first_label = history_window.updated_label.text()
    assert first_label == (
        "Updated " + first_observation.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    )

    history_window.preset_buttons["7 days"].click()
    assert history_window.updated_label.text() == first_label
    history_window.hide()
    window._open_usage_history_window()
    assert window._usage_feature.history_window is history_window
    assert history_window.updated_label.text() == first_label
    history_window.refresh_button.click()
    assert window._usage_feature.request_mode == "manual"
    assert history_window.updated_label.text() == first_label
    client.failure("usage", "network unavailable")
    assert history_window.updated_label.text() == first_label
    assert history_window.live_label.text() == "Stale"

    window._usage_feature.request_usage(force=True)
    client.result("usage", _v2_usage_payload(five_hour_used=20, weekly_used=30))
    second_observation = window._usage_feature._last_observed_at
    assert second_observation == second_expected
    assert history_window.updated_label.text() == (
        "Updated " + second_observation.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    )
    assert history_window.live_label.text() == "● Live"
    history_window.close()


@pytest.mark.parametrize("accept_settings", [False, True])
def test_v2_notification_settings_action_reuses_dialog_and_persists_only_on_accept(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
    accept_settings: bool,
) -> None:
    window, _client, _runtime, _probe, settings = v2_shell_factory()
    settings.values.update(
        {
            "notifications/completion_mode": "inactive",
            "notifications/approval_enabled": True,
        }
    )
    settings_menu = next(
        action.menu() for action in window._settings_menu.actions() if action.data() == "settings"
    )
    assert settings_menu is not None
    notification_action = next(
        action for action in settings_menu.actions() if action.text() == "Notification settings"
    )

    def finish_dialog(dialog: Any) -> int:
        dialog.completion_mode.setCurrentIndex(dialog.completion_mode.findData("off"))
        dialog.approval_enabled.setChecked(False)
        if accept_settings:
            dialog.accept()
        else:
            dialog.reject()
        return int(dialog.result())

    monkeypatch.setattr(
        "codex_bridge.console.settings_view_binding.NotificationSettingsDialog.exec",
        finish_dialog,
    )
    notification_action.trigger()

    assert settings.values["notifications/completion_mode"] == (
        "off" if accept_settings else "inactive"
    )
    assert settings.values["notifications/approval_enabled"] is (not accept_settings)


@pytest.mark.parametrize("hide_by_close", [False, True])
def test_v2_tray_hide_hides_auxiliary_windows_but_keeps_usage_and_auth_polling(
    v2_shell_factory,
    hide_by_close: bool,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _set_v2_usage_ready(window, runtime)
    window._usage_feature.open_history_window()
    window._runtime_feature.open_runtime_details()
    window._settings_view_binding.show_status()
    window._execution_details_dialog.show()
    window.workflow_button.click()
    assert runtime.timers.usage_poll_timer.isActive()
    window.thread_button.click()
    assert runtime.timers.usage_poll_timer.isActive()
    window.workflow_button.click()
    window._account_auth_controller._login_pending = True
    window._account_auth_controller._poll_timer.start()
    runtime.timers.usage_initial_timer.stop()

    if hide_by_close:
        window._tray_state.usable = True
        window._tray_state.notified = True
        closed = window.close()
        assert not closed
    else:
        window._tray_controller.hide_console()

    assert window.isHidden()
    assert not window._workflow_feature._window_visible
    assert not window._execution_details_dialog.isVisible()
    assert window._runtime_feature.dialog is not None
    assert not window._runtime_feature.dialog.isVisible()
    assert not window._settings_view_binding._account_auth_view.status_dialog.isVisible()
    assert window._usage_feature.history_window is not None
    assert not window._usage_feature.history_window.isVisible()
    assert runtime.timers.usage_poll_timer.isActive()
    assert window._account_auth_controller._login_pending
    assert window._account_auth_controller._poll_timer.isActive()

    request_count = sum(key == "usage" for key, _path, _query in client.requests)
    window.show()
    _application().processEvents()
    assert sum(key == "usage" for key, _path, _query in client.requests) == request_count


def test_v2_cancelled_exit_without_usable_tray_keeps_parent_and_dialogs_visible(
    v2_shell_factory,
) -> None:
    window, _client, runtime, _probe, settings = v2_shell_factory()
    window.show()
    window._runtime_feature.open_runtime_details()
    dialog = window._runtime_feature.dialog
    assert dialog is not None and dialog.isVisible()
    callbacks = runtime._exit_callbacks
    assert callbacks is not None
    runtime._exit_callbacks = replace(callbacks, prepare_exit=lambda: False)

    assert not window.close()

    assert not runtime._closing
    assert window.isVisible()
    assert dialog.isVisible()
    assert "console/v2/geometry" not in settings.values


def test_v2_tray_actions_follow_snapshot_and_recheck_current_ownership(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, _client, runtime, _probe, _settings = v2_shell_factory()
    labels = (
        "Start Bridge",
        "Stop Bridge",
        "Restart Bridge",
        "Start Tunnel",
        "Stop Tunnel",
        "Restart Tunnel",
    )
    actions = {label: QAction(label, window) for label in labels}
    callbacks = dict(window._runtime_feature.tray_action_callbacks())
    for label, action in actions.items():
        action.triggered.connect(callbacks[label])
    window._runtime_feature.bind_tray_actions(actions)

    runtime._runtime_state = "external"
    runtime._health_observed = True
    runtime._status_observed = True
    runtime._health_ok = True
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime.publish_snapshot()
    assert not actions["Start Bridge"].isEnabled()
    assert not actions["Stop Bridge"].isEnabled()
    assert not actions["Restart Bridge"].isEnabled()
    callbacks["Stop Bridge"]()

    transitions: list[str] = []
    monkeypatch.setattr(runtime, "_bridge_control_allowed", lambda: False)
    monkeypatch.setattr(
        runtime,
        "_begin_bridge_transition",
        lambda action, *, tunnel_running: transitions.append(action),
    )
    callbacks["Stop Bridge"]()
    assert transitions == []

    monkeypatch.setattr(runtime, "_bridge_control_allowed", lambda: True)
    callbacks["Restart Bridge"]()
    assert transitions == ["restart"]

    runtime._tunnel.action_state = TunnelActionState(True, True, True)
    runtime._tunnel.controls_changed.emit(True, True, True)
    assert actions["Start Tunnel"].isEnabled()
    assert actions["Stop Tunnel"].isEnabled()
    assert actions["Restart Tunnel"].isEnabled()
    actions["Start Tunnel"].trigger()
    assert runtime._tunnel.started == 1

    runtime._bridge_transition = True
    runtime.publish_snapshot()
    assert not actions["Start Tunnel"].isEnabled()
    actions["Stop Tunnel"].trigger()
    assert runtime._tunnel.stopped == 0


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

    window.request_sigint()
    runtime._on_signal_tick()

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


@pytest.mark.parametrize("size", [(1_280, 800), (900, 600)])
def test_v2_navigation_header_splitter_and_mode_specific_actions(
    v2_shell_factory, size: tuple[int, int]
) -> None:
    window, _client, runtime, _probe, _settings = v2_shell_factory()
    window.resize(*size)
    window.show()
    _application().processEvents()

    assert window.navigation_splitter.widget(0) is window.navigation_stack
    assert window.navigation_splitter.widget(1) is window.page_stack
    assert window.navigation_splitter.sizes()[0] >= 240
    assert window.navigation_toggle_button.isCheckable()
    assert window.new_action_button.isEnabled()
    assert "thread" in window.new_action_button.text().casefold()
    assert window.thread_pane.name_untitled_button.isVisible()
    assert window.thread_pane.name_untitled_button.isEnabled()
    assert window.minimumWidth() == 360
    assert window.minimumHeight() == 320
    assert abs(window.composer_widget.width() - window.history_pane.width()) <= 16
    composer_center_x = window.composer_widget.mapTo(
        window, window.composer_widget.rect().center()
    ).x()
    history_center_x = window.history_pane.mapTo(window, window.history_pane.rect().center()).x()
    assert abs(composer_center_x - history_center_x) <= 12
    window.new_action_button.setFocus(Qt.FocusReason.OtherFocusReason)
    assert window.new_action_button.hasFocus()

    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    assert window.page_stack.currentIndex() == 1
    assert window.navigation_stack.currentIndex() == 1
    assert window.new_action_button.isEnabled()
    assert "workflow" in window.new_action_button.text().casefold()
    window.thread_button.setFocus(Qt.FocusReason.OtherFocusReason)
    assert window.thread_button.hasFocus()


@pytest.mark.parametrize("size", [(1_280, 800), (900, 600), (560, 620), (420, 540)])
def test_v2_phase1_controls_follow_navigation_and_footer_roles(
    v2_shell_factory, size: tuple[int, int]
) -> None:
    window, _client, _runtime, _probe, _settings = v2_shell_factory()
    application = _application()
    window.resize(*size)
    window.show()
    application.processEvents()

    shell = window._shell
    header = shell.header
    footer_layout = shell.status_footer.layout()
    assert footer_layout is not None
    assert header.navigation_toggle_button.parentWidget() is header.brand_group
    assert header.settings_button.parentWidget() is header.right_header
    assert header.right_header_layout.count() == 1
    assert header.refresh_button.isHidden()
    assert header.new_action_button.parentWidget() is shell.thread_navigation
    assert shell.thread_navigation.layout().itemAt(0).widget() is header.new_action_button
    assert shell.connection_status_label.parentWidget() is shell.status_footer
    assert header.usage_status_label.parentWidget() is shell.status_footer
    assert footer_layout.indexOf(shell.connection_status_label) < footer_layout.indexOf(
        shell.bottom_status_label
    )
    assert footer_layout.indexOf(shell.bottom_status_label) < footer_layout.indexOf(
        shell.thread_load_status_label
    )
    assert footer_layout.indexOf(shell.thread_load_status_label) < footer_layout.indexOf(
        header.usage_status_label
    )
    assert window._settings_menu is not None
    refresh_all_actions = [
        action for action in window._settings_menu.actions() if action.data() == "refresh-all"
    ]
    assert len(refresh_all_actions) == 1
    assert header.settings_button.menu() is window._settings_menu
    assert refresh_all_actions[0].isVisible()
    window._settings_menu.popup(
        header.settings_button.mapToGlobal(QPoint(0, header.settings_button.height()))
    )
    application.processEvents()
    assert window._settings_menu.isVisible()
    assert refresh_all_actions[0].isVisible()
    window._settings_menu.hide()

    window.navigation_toggle_button.click()
    assert header.new_action_button.parentWidget() is header.brand_group
    assert header.new_action_button.text() == "+"
    assert "thread" in header.new_action_button.accessibleName().casefold()

    window.workflow_button.click()
    assert "workflow" in header.new_action_button.accessibleName().casefold()
    shell.set_workflow_subpage("runs")
    assert not header.new_action_button.isEnabled()
    assert "run" in header.new_action_button.accessibleName().casefold()
    shell.set_workflow_subpage("definitions")
    assert header.new_action_button.isEnabled()
    assert "definition" in header.new_action_button.accessibleName().casefold()

    window.navigation_toggle_button.click()
    assert header.new_action_button.parentWidget() is window._workflow_feature.navigation
    assert (
        window._workflow_feature.navigation.layout().itemAt(0).widget() is header.new_action_button
    )
    assert window._workflow_feature.navigation.new_definition_button.isHidden()


@pytest.mark.parametrize(
    ("size", "language", "theme", "collapsed"),
    [
        ((420, 540), "ja-JP", "Light", False),
        ((420, 540), "en", "Dark", True),
        ((560, 600), "en", "Light", False),
        ((560, 600), "ja-JP", "Dark", True),
        ((760, 640), "ja-JP", "Light", True),
        ((760, 640), "en", "Dark", False),
        ((900, 640), "en", "Light", False),
        ((900, 640), "ja-JP", "Dark", True),
        ((1_280, 800), "ja-JP", "Light", False),
        ((1_280, 800), "en", "Dark", True),
    ],
)
def test_v2_header_uses_one_accessible_row_at_supported_widths(
    v2_shell_factory,
    size: tuple[int, int],
    language: str,
    theme: str,
    collapsed: bool,
) -> None:
    settings = FakeSettings()
    settings.values.update({"language": language, "appearance/mode": theme})
    window, _client, runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    application = _application()
    window.resize(*size)
    window.show()
    if collapsed:
        window.navigation_toggle_button.click()
    _process_layout(application)

    header = window._shell.header

    def assert_one_row(expected_width: int) -> None:
        _process_layout(application)
        assert window.width() == expected_width
        assert header.width() > 0
        assert header.height() <= (80 if expected_width >= 960 else 64)
        placements = [
            header.layout_grid.getItemPosition(header.layout_grid.indexOf(widget))
            for widget in (header.brand_group, header.mode_group_widget, header.right_header)
        ]
        assert [(row, column) for row, column, _row_span, _column_span in placements] == [
            (0, 0),
            (0, 1),
            (0, 2),
        ]

        left = header.brand_group.geometry()
        center = header.mode_group_widget.geometry()
        right = header.right_header.geometry()
        assert abs(left.y() + left.height() // 2 - center.y() - center.height() // 2) <= 1
        assert abs(center.y() + center.height() // 2 - right.y() - right.height() // 2) <= 1
        assert left.x() + left.width() <= center.x()
        assert center.x() + center.width() <= right.x()
        assert left.x() >= 0 and right.x() + right.width() <= header.width()
        assert abs(center.x() + center.width() // 2 - header.width() // 2) <= 56

        for control in (
            header.navigation_toggle_button,
            header.thread_button,
            header.workflow_button,
            header.settings_button,
        ):
            point = control.mapTo(header, QPoint(0, 0))
            assert control.isVisible() and control.isEnabled()
            assert point.x() >= 0 and point.y() >= 0
            assert point.x() + control.width() <= header.width()
            assert point.y() + control.height() <= header.height()
            assert control.accessibleName()
            assert control.toolTip()
        assert header.brand_icon_label.isVisible()
        assert header.brand_icon_label.accessibleName()
        assert header.brand_label.isVisible() == (expected_width >= 800)
        assert header.settings_button.text() == (
            "⚙" if expected_width < 600 else header.settings_button.accessibleName()
        )
        assert header.new_action_button.isEnabled() == (
            header._page_index != 1 or header._workflow_subpage != "runs"
        )
        assert header.thread_button.width() >= header.thread_button.sizeHint().width()
        assert header.workflow_button.width() >= header.workflow_button.sizeHint().width()
        if header.brand_label.isVisible():
            assert header.brand_label.width() >= header.brand_label.sizeHint().width()
        if window._shell._navigation_collapsed:
            assert header.new_action_button.parentWidget() is header.brand_group
            assert header.new_action_button.text() == "+"
            assert header.new_action_button.isVisible()
            assert header.new_action_button.toolTip()
        else:
            expected_navigation = (
                window._workflow_feature.navigation
                if window.page_stack.currentIndex() == 1
                else window._shell.thread_navigation
            )
            assert header.new_action_button.parentWidget() is expected_navigation
        print(
            f"header geometry requested={expected_width} "
            f"window={window.width()} header={header.width()}x{header.height()} "
            f"left={left.width()} center={center.width()} right={right.width()}"
        )

    assert_one_row(size[0])
    assert header.thread_button.isChecked()
    assert header.thread_button.focusPolicy() != Qt.FocusPolicy.NoFocus
    header.thread_button.setFocus(Qt.FocusReason.OtherFocusReason)
    assert header.thread_button.hasFocus()

    _make_v2_workflow_ready(runtime)
    header.workflow_button.setFocus(Qt.FocusReason.OtherFocusReason)
    QTest.keyClick(header.workflow_button, Qt.Key.Key_Space)
    _process_layout(application)
    assert header.workflow_button.isChecked()
    assert window.page_stack.currentIndex() == 1
    assert header.new_action_button.isEnabled()
    if not window._shell._navigation_collapsed:
        assert header.new_action_button.parentWidget() is window._workflow_feature.navigation
    workflow_name = header.new_action_button.accessibleName().casefold()
    assert any(token in workflow_name for token in ("workflow", "ワークフロー"))
    window._shell.set_workflow_subpage("runs")
    assert not header.new_action_button.isEnabled()
    run_name = header.new_action_button.accessibleName().casefold()
    assert any(token in run_name for token in ("run", "実行"))
    assert_one_row(size[0])
    window._shell.set_workflow_subpage("definitions")
    assert header.new_action_button.isEnabled()

    header.settings_button.setFocus(Qt.FocusReason.OtherFocusReason)
    settings_menu_opened: list[bool] = []
    window._settings_menu.aboutToShow.connect(lambda: settings_menu_opened.append(True))
    QTimer.singleShot(0, window._settings_menu.hide)
    QTest.keyClick(header.settings_button, Qt.Key.Key_Space)
    _process_layout(application)
    assert settings_menu_opened

    window.resize(1_280, max(size[1], 800))
    assert_one_row(1_280)
    window.resize(*size)
    assert_one_row(size[0])


def test_v2_thread_heading_refresh_requests_only_selected_thread_reads(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    _seed_v2_selected_history(window, client)

    refresh_button = window._thread_page.history_refresh_button
    assert refresh_button.isEnabled()
    request_count = len(client.requests)
    refresh_button.click()

    requests = client.requests[request_count:]
    keys = {key for key, _path, _query in requests}
    assert "selection:1:detail" in keys
    assert "selection:1:status" in keys
    assert "selection:1:history:turns" in keys
    assert "selection:1:history:items" in keys
    assert not keys.intersection({"health:0", "threads", "usage"})


@pytest.mark.parametrize(
    ("name", "page", "size", "theme", "language", "collapsed", "status"),
    [
        ("thread-wide-normal-light-en", "thread", (1_280, 800), "Light", "en", False, "normal"),
        ("thread-narrow-updating-dark-en", "thread", (560, 620), "Dark", "en", True, "updating"),
        ("thread-narrow-error-light-ja", "thread", (420, 540), "Light", "ja-JP", True, "error"),
        ("workflow-wide-normal-dark-en", "workflow", (900, 650), "Dark", "en", False, "normal"),
        ("workflow-mid-error-light-ja", "workflow", (760, 640), "Light", "ja-JP", False, "error"),
        (
            "workflow-narrow-updating-dark-ja",
            "workflow",
            (420, 540),
            "Dark",
            "ja-JP",
            True,
            "updating",
        ),
    ],
)
def test_v2_phase1_fake_client_visual_preview(
    v2_shell_factory,
    tmp_path: Path,
    name: str,
    page: str,
    size: tuple[int, int],
    theme: str,
    language: str,
    collapsed: bool,
    status: str,
) -> None:
    settings = FakeSettings()
    settings.values.update({"language": language, "appearance/mode": theme})
    window, client, runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    application = _application()
    window.resize(*size)
    window.show()
    window._appearance_actions[theme].trigger()
    if page == "thread":
        _seed_v2_selected_history(window, client)
        window.thread_pane.set_threads(
            [
                {"id": "thread-a", "name": "Phase 1 preview", "cwd": "C:/preview"},
                {"id": "thread-running", "name": "Running request", "cwd": "C:/preview"},
            ],
            active_thread_ids={"thread-running"},
            thread_statuses={"thread-a": "completed", "thread-running": "in_progress"},
            project_names={"C:/preview": "Preview"},
        )
        window._thread_page.thread_title_label.setText("Phase 1 preview")
        window._thread_page.thread_status_label.setText("Completed")
    else:
        _make_v2_workflow_ready(runtime)
        workflow_id = "00000000-0000-4000-8000-000000000101"
        _load_v2_saved_revision(
            window,
            client,
            definition_id=workflow_id,
            latest_revision=3,
            selected_revision=3,
        )
        navigation = window._workflow_feature.navigation
        assert navigation.definitions_list.count() == 1
    if collapsed:
        window.navigation_toggle_button.click()

    connection_status = window.connection_status_label
    if status == "normal":
        connection_status.setText("● Ready")
        connection_status.setProperty("runtimeStatus", "ready")
        window._bottom_status_label.setText("Thread and workflow data are current.")
        window.thread_load_status_label.hide()
    elif status == "updating":
        connection_status.setText("● Starting")
        connection_status.setProperty("runtimeStatus", "starting")
        window._bottom_status_label.setText("Refreshing selected workspace data…")
        window.thread_load_status_label.setText("Refreshing thread list…")
        window.thread_load_status_label.show()
        if page == "workflow":
            window._workflow_feature.navigation.definition_list_widget.set_status(
                "Refreshing definitions. Previous results remain visible."
            )
    else:
        connection_status.setText("● Needs attention")
        connection_status.setProperty("runtimeStatus", "degraded")
        window._bottom_status_label.setText(
            "Could not refresh. Showing the last successful result."
        )
        window.thread_load_status_label.setText(
            "Could not refresh thread list. Showing the last successful list."
        )
        window.thread_load_status_label.show()
        if page == "workflow":
            window._workflow_feature.navigation.definition_list_widget.set_status(
                "Could not refresh definitions. Showing the last successful list."
            )
    connection_status.setToolTip(f"{connection_status.text()}\nHealth: {status}")
    connection_status.style().unpolish(connection_status)
    connection_status.style().polish(connection_status)
    usage_status = window._shell.header.usage_status_label
    usage_status.setText("Codex Usage 5h 62% · week 84%")
    usage_status.setToolTip("Codex Usage: 5 hour remaining 62%; week remaining 84%.")
    _process_layout(application)

    output = tmp_path / f"{name}.png"
    pixmap = window.grab()
    assert not pixmap.isNull()
    assert pixmap.save(str(output), "PNG")
    assert output.is_file() and output.stat().st_size > 0
    print(f"Qt preview {name}: {output}")


def test_v2_reference_layout_uses_valid_splitter_and_coherent_synthetic_preview(
    monkeypatch,
    v2_shell_factory,
) -> None:
    original_set_collapsible = QSplitter.setCollapsible
    splitter_updates: list[tuple[int, int]] = []

    def set_collapsible_after_child(splitter: QSplitter, index: int, collapsible: bool) -> None:
        assert 0 <= index < splitter.count()
        splitter_updates.append((index, splitter.count()))
        original_set_collapsible(splitter, index, collapsible)

    monkeypatch.setattr(QSplitter, "setCollapsible", set_collapsible_after_child)
    window, _client, _runtime, _probe, _settings = v2_shell_factory()
    application = _application()

    assert sorted(index for index, _count in splitter_updates) == [0, 1]
    assert window.navigation_splitter.count() == 2
    assert window._shell.header.mode_group_widget.objectName() == "v2ModeGroup"
    assert window.thread_button.parentWidget() is window.workflow_button.parentWidget()
    mode_group = window.thread_button.parentWidget()
    assert mode_group.minimumWidth() >= mode_group.layout().sizeHint().width()
    if window._shell.header.brand_label.isVisible():
        assert window._shell.header.brand_label.minimumHeight() >= 28
    else:
        assert not window._shell.header.brand_icon_label.isHidden()
        assert window._shell.header.brand_icon_label.accessibleName()
    assert window.thread_pane._presentation_mode == "v2"
    assert window.history_pane._presentation_mode == "v2"

    for size in ((1_280, 800), (1_648, 928), (900, 600), (420, 540)):
        window.resize(*size)
        window.show()
        application.processEvents()
        header = window._shell.header
        for control in (
            header.mode_group_widget,
            window._settings_button,
            window.navigation_toggle_button,
        ):
            top_left = control.mapTo(header, control.rect().topLeft())
            bottom_right = control.mapTo(header, control.rect().bottomRight())
            assert top_left.x() >= 0
            assert top_left.y() >= 0
            assert bottom_right.x() <= header.width()
            assert bottom_right.y() <= header.height()
            assert control.width() > 0
        assert window.new_action_button.isVisible()
        assert window.new_action_button.parentWidget() is window._shell.thread_navigation
        assert header.refresh_button.isHidden()
        footer = window._shell.status_footer
        for control in (
            window.connection_status_label,
            window._bottom_status_label,
            window._shell.thread_load_status_label,
            header.usage_status_label,
        ):
            top_left = control.mapTo(footer, control.rect().topLeft())
            bottom_right = control.mapTo(footer, control.rect().bottomRight())
            assert top_left.x() >= 0
            assert top_left.y() >= 0
            assert bottom_right.x() <= footer.width()
            assert bottom_right.y() <= footer.height()
            assert control.width() > 0 or control is window._shell.thread_load_status_label

    window.thread_pane.set_threads(
        [
            {"id": "preview-selected", "name": "Appearance review", "cwd": r"C:\\preview\\console"},
            {
                "id": "preview-running",
                "name": "Running workflow check",
                "cwd": r"C:\\preview\\console",
            },
            {"id": "preview-three", "name": "Thread list actions", "cwd": r"C:\\preview\\console"},
            {"id": "preview-four", "name": "Compact navigation", "cwd": r"C:\\preview\\console"},
            {
                "id": "preview-five",
                "name": "History scroll behavior",
                "cwd": r"C:\\preview\\console",
            },
        ],
        active_thread_ids={"preview-running"},
        thread_statuses={"preview-selected": "completed", "preview-running": "in_progress"},
        project_names={r"C:\\preview\\console": "Console"},
    )
    selected_item = window.thread_pane._tree_item_for_thread("preview-selected")
    running_item = window.thread_pane._tree_item_for_thread("preview-running")
    assert selected_item is not None and running_item is not None
    assert selected_item.sizeHint(0).height() >= 42
    assert running_item.data(0, window.thread_pane._RUNNING_MARKER_ROLE) == "managed"
    window.thread_pane.restore_selected_thread("preview-selected")
    assert window.thread_pane.list_widget.currentItem() is selected_item
    assert selected_item.data(0, Qt.ItemDataRole.UserRole) == "preview-selected"

    window._thread_page.thread_title_label.setText("Appearance review")
    window._thread_page.thread_status_label.setText("Completed")
    window.history_pane.set_timeline(
        (
            TimelineEntry(
                "preview-turn",
                "preview-user",
                "User",
                "You",
                "Review this layout.",
                None,
                (),
                1_000,
                1_200,
            ),
            TimelineEntry(
                "preview-turn",
                "preview-agent",
                "Agent",
                "Codex",
                "The selected thread and history agree.",
                None,
                (),
                1_300,
                1_700,
            ),
            TimelineEntry(
                "preview-turn",
                "preview-tool",
                "Command",
                "Terminal",
                "uv run pytest -q tests/test_console_v2_main_window.py",
                "completed",
                ("exit code: 0",),
                1_800,
                2_100,
            ),
        ),
        turn_statuses={"preview-turn": "completed"},
    )
    tool_row = window.history_pane._timeline_row_widgets[("card", "preview-turn", "preview-tool")]
    assert tool_row.findChild(QPushButton, "conversationDisclosure") is not None
    assert window.thread_title_label.text() == "Appearance review"
    assert window.thread_status_label.text() == "Completed"
    window._shell.header.usage_status_label.setText("Usage fixture · 62%")
    assert "fixture" in window._shell.header.usage_status_label.text().casefold()
    window.composer_widget.set_prompt_text("この画面構成を確認しています。")
    _process_layout(application)
    composer = window.composer_widget
    input_bottom = composer.input.mapTo(composer, QPoint(0, 0)).y() + composer.input.height()
    options_top = composer.options_button.mapTo(composer, QPoint(0, 0)).y()
    assert input_bottom <= options_top


def test_v2_shell_exposes_replaceable_workflow_page_boundary(v2_shell_factory) -> None:
    window, _client, _runtime, _probe, _settings = v2_shell_factory()
    shell_module = importlib.import_module("codex_bridge.console.v2.shell")
    workflow_widgets_module = importlib.import_module("codex_bridge.console.v2.workflow_widgets")

    assert isinstance(window._shell, shell_module.ConsoleV2Shell)
    assert isinstance(window._thread_page, shell_module.ThreadWorkspacePage)
    assert isinstance(window._shell.workflow_page, workflow_widgets_module.WorkflowWorkspacePage)
    assert isinstance(
        window._shell.workflow_navigation, workflow_widgets_module.WorkflowNavigationPage
    )

    workflow_page = QWidget()
    window._shell.set_workflow_page(workflow_page)
    window.workflow_button.click()

    assert window.page_stack.currentWidget() is workflow_page
    assert window.navigation_stack.currentIndex() == 1
    window.thread_button.click()
    assert window.page_stack.currentWidget() is window._thread_page


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_v2_narrow_header_keeps_primary_controls_available_in_english_and_japanese(
    v2_shell_factory, theme: str
) -> None:
    for language in ("en", "ja-JP"):
        settings = FakeSettings()
        settings.values["language"] = language
        settings.values["appearance/mode"] = theme
        window, _client, runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
        window.resize(360, 520)
        window.show()
        _application().processEvents()

        controls = (
            window.navigation_toggle_button,
            window.thread_button,
            window.workflow_button,
            window.new_action_button,
            window.connection_status_label,
            window._shell.header.usage_status_label,
            window._settings_button,
        )
        assert all(control.isVisible() and control.width() > 0 for control in controls)
        assert window._shell.header.refresh_button.isHidden()
        assert any(action.data() == "refresh-all" for action in window._settings_menu.actions())
        assert window._shell.header.usage_status_label.text()
        assert window.new_action_button.isEnabled()
        assert window.connection_status_label.text() == (
            "● Checking" if language == "en" else "● 確認中"
        )
        QTest.mouseClick(window.connection_status_label, Qt.MouseButton.LeftButton)
        runtime_dialog = _runtime_details_dialog(window)
        assert runtime_dialog is not None
        assert runtime_dialog.windowTitle() == (
            "Runtime status" if language == "en" else "Runtime状態"
        )
        assert window.thread_button.text() == ("Thread" if language == "en" else "スレッド")
        assert window.workflow_button.text() == ("Workflow" if language == "en" else "ワークフロー")
        assert window._appearance_controller.theme.scheme == theme.casefold()
        _make_v2_workflow_ready(runtime)
        window.workflow_button.click()
        assert window.new_action_button.isEnabled()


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
        "active-threads",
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
        "active-threads",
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

    selected_requests = [
        request for request in client.requests if request[0].startswith("selection:")
    ]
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


@pytest.mark.parametrize(
    ("language", "key", "payload", "expected"),
    [
        (
            "en",
            "selection:1:detail",
            [],
            "Invalid thread detail response: expected an object.",
        ),
        (
            "ja-JP",
            "selection:1:detail",
            [],
            "スレッド詳細の応答が不正です。オブジェクトを指定してください。",
        ),
        (
            "en",
            "selection:1:items",
            {"items": [], "next_cursor": 42},
            "Invalid thread items response: next_cursor must be a string or null.",
        ),
        (
            "ja-JP",
            "selection:1:items",
            {"items": [], "next_cursor": 42},
            "スレッドitems応答が不正です。next_cursorは文字列またはnullを指定してください。",
        ),
    ],
)
def test_v2_invalid_selected_responses_use_console_language(
    v2_shell_factory, language: str, key: str, payload: object, expected: str
) -> None:
    settings = FakeSettings()
    settings.values["language"] = language
    window, client, _runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(key, payload)

    assert window.history_status_label.text() == expected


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


def test_v2_initial_history_failure_replaces_loading_empty_state(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")

    assert window.history_pane._empty_label.text() == "Loading history…"
    client.result("selection:1:turns", {"turns": []})
    client.failure("selection:1:items", "items unavailable")

    assert window.history_pane._empty_label.text() != "Loading history…"
    assert "items unavailable" in window.history_pane._empty_label.text()
    assert "items unavailable" in window.history_status_label.text()

    window._request_selected_history()
    client.result("selection:1:history:turns", {"turns": []})
    client.result("selection:1:history:items", {"items": [], "next_cursor": None})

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
    monkeypatch: pytest.MonkeyPatch,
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
    notification_calls: list[Mapping[str, object]] = []
    original_handle_activity = window._notification_controller.handle_activity

    def record_notification_handoff(activity: Mapping[str, object]) -> None:
        notification_calls.append(activity)
        original_handle_activity(activity)

    monkeypatch.setattr(
        window._notification_controller, "handle_activity", record_notification_handoff
    )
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
    assert len(notification_calls) == 3
    assert len(window._activity_state.rows) == 1
    assert window.thread_session.thread_turn_statuses["thread-a"] == "needs_approval"
    assert not client.json_posts


def test_v2_snapshot_duplicate_activity_still_hands_off_selected_notification(
    monkeypatch: pytest.MonkeyPatch,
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
    notification_calls: list[Mapping[str, object]] = []
    original_handle_activity = window._notification_controller.handle_activity

    def record_notification_handoff(activity: Mapping[str, object]) -> None:
        notification_calls.append(activity)
        original_handle_activity(activity)

    monkeypatch.setattr(
        window._notification_controller, "handle_activity", record_notification_handoff
    )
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
    assert notification_calls == []

    client.activity(1, activity)
    client.activity(1, activity)

    assert len(shown) == 1
    assert len(window._activity_state.rows) == 1
    assert window.thread_session.thread_turn_statuses["thread-a"] == "needs_approval"
    assert len(notification_calls) == 2
    assert [activity.get("activity_id") for activity in notification_calls] == [
        "snapshot-approval",
        "snapshot-approval",
    ]

    new_activity = {**activity, "activity_id": "live-approval", "summary": "Live approval"}
    client.activity(1, new_activity)
    client.activity(1, new_activity)
    assert len(notification_calls) == 4
    assert [activity.get("activity_id") for activity in notification_calls] == [
        "snapshot-approval",
        "snapshot-approval",
        "live-approval",
        "live-approval",
    ]
    assert len(shown) == 1


def test_v2_stale_selected_activity_does_not_handoff_notifications(
    monkeypatch: pytest.MonkeyPatch, v2_shell_factory
) -> None:
    window, client, runtime, _probe, settings = v2_shell_factory()
    settings.values["notifications/approval_enabled"] = True
    shown: list[tuple[str, str]] = []
    window._notification_controller._show_message = lambda title, body: shown.append((title, body))
    notification_calls: list[Mapping[str, object]] = []
    original_handle_activity = window._notification_controller.handle_activity

    def record_notification_handoff(activity: Mapping[str, object]) -> None:
        notification_calls.append(activity)
        original_handle_activity(activity)

    monkeypatch.setattr(
        window._notification_controller, "handle_activity", record_notification_handoff
    )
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
    assert notification_calls == []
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
    assert window.thread_load_status_label.isVisible()

    window.navigation_toggle_button.click()
    assert window._shell.navigation_collapsed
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


def test_v2_thread_list_load_status_keeps_thread_and_footer_geometry_fixed(
    v2_shell_factory,
) -> None:
    application = _application()
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.resize(960, 720)
    window.show()

    status_label = window.thread_load_status_label
    assert status_label.text() == "Loading thread list…"
    threads = {
        "threads": [
            {"id": f"thread-{index:02}", "name": f"Thread {index:02}", "cwd": str(Path.cwd())}
            for index in range(40)
        ]
    }
    client.result("threads", threads)
    _process_layout(application)
    assert not status_label.isVisible()

    window.thread_pane.list_widget.setCurrentItem(_thread_item(window, "thread-20"))
    scrollbar = window.thread_pane.list_widget.verticalScrollBar()
    scrollbar.setValue(scrollbar.maximum())
    window._bottom_status_label.setText("Runtime operation result remains visible")
    _process_layout(application)

    def geometry(widget: QWidget) -> tuple[int, int, int, int]:
        origin = widget.mapToGlobal(QPoint(0, 0))
        return origin.x(), origin.y(), widget.width(), widget.height()

    widgets = (
        window._navigation_splitter.widget(0),
        window.thread_pane,
        window.thread_pane.list_widget.viewport(),
        window._shell.header,
        window.composer_widget,
        window._bottom_status_label.parentWidget(),
        window._bottom_status_label,
        status_label,
    )
    stable_geometry = tuple(geometry(widget) for widget in widgets if widget is not None)
    selected_thread_id = window.thread_session.selected_thread_id
    scroll_value = scrollbar.value()
    assert selected_thread_id == "thread-20"
    assert scrollbar.maximum() > 0
    assert scroll_value == scrollbar.maximum()

    window._request_threads()
    _process_layout(application)
    assert status_label.text() == "Refreshing thread list…"
    assert tuple(geometry(widget) for widget in widgets if widget is not None) == stable_geometry
    assert window._bottom_status_label.text() == "Runtime operation result remains visible"

    client.failure("threads", "temporary network failure")
    _process_layout(application)
    assert status_label.text() == (
        "Could not refresh thread list. Showing the last successful list."
    )
    assert tuple(geometry(widget) for widget in widgets if widget is not None) == stable_geometry
    assert window.thread_pane.thread_count == 40
    assert window.thread_session.selected_thread_id == selected_thread_id
    assert scrollbar.value() == scroll_value
    assert window._bottom_status_label.text() == "Runtime operation result remains visible"

    window._request_threads()
    client.result("threads", threads)
    _process_layout(application)
    assert not status_label.isVisible()
    assert tuple(geometry(widget) for widget in widgets if widget is not None) == stable_geometry
    assert window.thread_pane.thread_count == 40
    assert window.thread_session.selected_thread_id == selected_thread_id
    assert scrollbar.value() == scroll_value
    assert window._bottom_status_label.text() == "Runtime operation result remains visible"


@pytest.mark.parametrize("language", ["en", "ja-JP"])
def test_v2_thread_load_status_keeps_full_message_in_narrow_footer(
    v2_shell_factory, language: str
) -> None:
    settings = FakeSettings()
    settings.values["language"] = language
    window, client, _runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    window.resize(520, 600)
    window.show()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._bottom_status_label.setText("Runtime operation result remains visible")

    window._request_threads()
    client.failure("threads", "temporary network failure")
    _process_layout(_application())

    status_label = window.thread_load_status_label
    message = status_label.text()
    assert message
    assert status_label.isVisible()
    assert not status_label.wordWrap()
    assert status_label.width() < status_label.fontMetrics().horizontalAdvance(message)
    assert status_label.toolTip() == message
    assert status_label.accessibleDescription() == message
    assert status_label.height() < 2 * status_label.fontMetrics().height()
    assert window._bottom_status_label.text() == "Runtime operation result remains visible"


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


def test_v2_thread_context_actions_enable_existing_thread_operations(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(v2_main_window, "open_codex_uri", lambda uri: opened.append(uri) or True)
    window, client, runtime, _probe, _settings = v2_shell_factory()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha", "cwd": str(Path.cwd())}]},
    )
    item_menu = window.thread_pane._context_menu_for_item(_thread_item(window, "thread-a"))
    assert item_menu is not None
    item_actions = {action.text(): action for action in item_menu.actions() if action.text()}
    assert item_actions["Rename…"].isEnabled()
    assert item_actions["Copy thread ID"].isEnabled()
    assert item_actions["Copy thread information"].isEnabled()
    assert item_actions["Copy thread content"].isEnabled()

    folder_menu = window.thread_pane._project_context_menu(str(Path.cwd()))
    folder_actions = {action.text(): action for action in folder_menu.actions() if action.text()}
    assert folder_actions["Start a new thread…"].isEnabled()
    assert folder_actions["Open in Explorer"].isEnabled()
    assert folder_actions["Copy folder path"].isEnabled()
    assert folder_actions["Open in Terminal"].isEnabled()
    assert window.thread_pane.name_untitled_button.isEnabled()
    window.thread_pane.thread_open_requested.emit("thread-a")
    assert opened == ["codex://threads/thread-a"]
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    assert window._new_action_button.isEnabled()


def test_v2_folder_action_opens_local_composer_draft_without_post(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    folder = str(Path.cwd())
    missing_folder = str(Path.cwd() / "missing-folder-for-composer-test")

    window.thread_pane.new_thread_for_folder_requested.emit(missing_folder)

    assert not window.composer_controller.state.is_new_draft
    assert "no longer available" in window._bottom_status_label.text().casefold()

    window.thread_pane.new_thread_for_folder_requested.emit(folder)

    assert window.composer_controller.state.is_new_draft
    assert window.composer_controller.state.cwd == folder
    assert client.json_posts == []
    assert client.control_json_posts == []


def test_v2_rename_result_updates_list_and_selected_header(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result("selection:1:detail", {"id": "thread-a", "name": "Alpha"})
    monkeypatch.setattr(
        thread_interactions.QInputDialog,
        "getText",
        lambda *_args: ("Renamed", True),
    )
    window.thread_pane.thread_rename_requested.emit("thread-a")
    key, path, payload = client.json_posts[-1]
    assert key == "rename:thread-a"
    assert path == "/ui-api/threads/thread-a/name"
    assert payload == {"name": "Renamed"}

    client.result(key, {})

    assert window.thread_pane.thread_name("thread-a") == "Renamed"
    assert window.thread_title_label.text() == "Renamed"
    assert "Renamed" in window.composer_controller.state.target
    window._apply_selected_detail({"id": "thread-a", "name": "Alpha"})
    assert window.thread_title_label.text() == "Renamed"
    window._request_threads()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    assert window.thread_pane.thread_name("thread-a") == "Renamed"
    assert window.thread_title_label.text() == "Renamed"


def test_v2_copy_content_uses_shared_paging_and_result_route(v2_shell_factory, monkeypatch) -> None:
    copied: list[str] = []
    monkeypatch.setattr(v2_main_window, "copy_to_clipboard", copied.append)
    window, client, _runtime, _probe, _settings = v2_shell_factory()

    window.thread_pane.thread_copy_requested.emit("thread/a")
    key = client.requests[-1][0]
    assert client.requests[-1] == (
        key,
        "/ui-api/threads/thread%2Fa/items",
        {"limit": 100, "sort_direction": "desc"},
    )
    client.result(
        key,
        {
            "items": [
                {"turn_id": "turn-1", "item": {"id": "new", "type": "agentMessage", "text": "New"}}
            ],
            "next_cursor": "older",
        },
    )

    assert client.requests[-1] == (
        key,
        "/ui-api/threads/thread%2Fa/items",
        {"limit": 100, "sort_direction": "desc", "cursor": "older"},
    )
    client.result(
        key,
        {
            "items": [
                {"turn_id": "turn-1", "item": {"id": "old", "type": "userMessage", "text": "Old"}},
                {
                    "turn_id": "turn-1",
                    "item": {"id": "new", "type": "agentMessage", "text": "Duplicate"},
                },
            ]
        },
    )

    assert copied == ["User:\nOld\n\nAgent:\nNew"]


def test_v2_copy_paging_does_not_continue_during_runtime_closing(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.thread_pane.thread_copy_requested.emit("thread-a")
    key = next(iter(window._thread_interaction_operations._pending_thread_copies))
    requests_before = len(client.requests)

    runtime._closing = True
    try:
        runtime._exit_callbacks.disable_composer_controls()
        window._apply_api_result(
            key,
            {"items": [], "next_cursor": "older"},
        )

        assert window._thread_interaction_operations._pending_thread_copies == {}
        assert len(client.requests) == requests_before
    finally:
        runtime._closing = False


def test_v2_thread_operation_errors_use_shared_failure_status(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    monkeypatch.setattr(
        thread_interactions.QInputDialog,
        "getText",
        lambda *_args: ("Renamed", True),
    )

    window.thread_pane.thread_rename_requested.emit("thread-a")
    client.failure("rename:thread-a", "private detail")

    assert window._thread_interaction_operations._pending_rename_names == {}
    assert window._bottom_status_label.text() == "Could not rename thread"

    window.thread_pane.thread_copy_requested.emit("thread-a")
    copy_key = window._thread_interaction_operations._pending_thread_copies
    key = next(iter(copy_key))
    client.failure(key, "private detail")

    assert window._thread_interaction_operations._pending_thread_copies == {}
    assert window._bottom_status_label.text() == "Could not copy thread content"


def test_v2_bulk_naming_preview_posts_and_routes_completion(v2_shell_factory) -> None:
    application = _application()
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    client.result(
        "threads",
        {"threads": [{"id": "thread-untitled", "preview": "# Design the layout"}]},
    )

    window.thread_pane.name_untitled_button.click()
    dialog = window._bulk_thread_naming.dialog
    assert dialog is not None
    assert dialog.table.rowCount() == 1
    dialog.confirm_button.click()
    application.processEvents()

    key, path, payload = client.json_posts[-1]
    assert key.startswith("bulk-rename:")
    assert path == "/ui-api/threads/thread-untitled/name"
    assert payload == {"name": "Design the layout", "only_if_untitled": True}

    client.result(key, {"thread_id": "thread-untitled", "status": "renamed"})
    application.processEvents()

    assert "Renamed 1" in dialog.progress_label.text()
    assert any(request_key == "threads" for request_key, _, _ in client.requests)


def test_v2_bulk_rename_refresh_updates_selected_header_and_composer_target(
    v2_shell_factory,
) -> None:
    application = _application()
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    client.result(
        "threads",
        {
            "threads": [
                {"id": "thread-a", "name": "", "preview": "# Bulk title", "cwd": str(Path.cwd())}
            ]
        },
    )
    window._on_thread_selected("thread-a")
    client.result("selection:1:detail", {"id": "thread-a", "name": "Old detail name"})
    assert window.thread_title_label.text() == "Old detail name"

    window._bulk_thread_naming.open_preview()
    dialog = window._bulk_thread_naming.dialog
    assert dialog is not None
    dialog.confirm_button.click()
    application.processEvents()
    key = client.json_posts[-1][0]
    client.result(key, {"thread_id": "thread-a", "status": "renamed"})
    application.processEvents()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Bulk title", "cwd": str(Path.cwd())}]},
    )

    assert window.thread_title_label.text() == "Bulk title"
    assert window.thread_pane.thread_name("thread-a") == "Bulk title"
    assert "Bulk title" in window.composer_controller.state.target


@pytest.mark.parametrize("active_request", [False, True])
def test_v2_bulk_naming_does_not_post_after_runtime_closing(
    active_request: bool, v2_shell_factory
) -> None:
    application = _application()
    window, client, runtime, _probe, _settings = v2_shell_factory()
    client.result(
        "threads",
        {
            "threads": [
                {"id": "thread-a", "name": "", "preview": "# First title"},
                {"id": "thread-b", "name": "", "preview": "# Second title"},
            ]
        },
    )
    window._bulk_thread_naming.open_preview()
    dialog = window._bulk_thread_naming.dialog
    assert dialog is not None
    dialog.confirm_button.click()
    if active_request:
        application.processEvents()
        assert len(client.json_posts) == 1
        key = client.json_posts[0][0]

    runtime._closing = True
    try:
        runtime._exit_callbacks.disable_composer_controls()
        if active_request:
            window._apply_api_result(
                key,
                {"thread_id": "thread-a", "status": "renamed"},
            )
        application.processEvents()

        assert len(client.json_posts) == int(active_request)
        assert window._bulk_thread_naming.dialog is None
    finally:
        runtime._closing = False
    dialog.confirm_button.click()


def test_v2_composer_input_uses_ime_enter_and_unknown_send_keeps_draft(
    managed_v2_shell,
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    window.composer_controller.open_new_thread_draft(str(Path.cwd()))
    window.show()
    input_box = window.composer_widget.input

    QCoreApplication.sendEvent(input_box, QInputMethodEvent("にほん", []))
    QTest.keyClick(input_box, Qt.Key.Key_Return)
    assert client.control_json_posts == []

    commit = QInputMethodEvent("", [])
    commit.setCommitString("日本語")
    QCoreApplication.sendEvent(input_box, commit)
    QCoreApplication.processEvents()
    input_box.setPlainText("typed with Enter")
    assert window.composer_controller.state.send_enabled
    QTest.keyClick(input_box, Qt.Key.Key_Return)
    path, payload, token, key = client.control_json_posts[-1]
    assert path == "/ui-api/control/threads"
    assert token == "private-test-token"
    assert payload["prompt"] == "typed with Enter"
    input_box.setPlainText("late edit after send")

    client.control_json_failure(key, "network_timeout")

    assert window.composer_controller.state.prompt == "late edit after send"
    assert "result is unknown" in window.composer_widget.status_label.text().casefold()
    assert len(client.control_json_posts) == 1


def test_v2_full_access_revalidates_and_uses_configured_attachment_staging(
    managed_v2_shell, tmp_path: Path
) -> None:
    root_a = tmp_path / "project-a"
    root_b = tmp_path / "project-b"
    root_a.mkdir()
    root_b.mkdir()
    staging = root_a / "custom-staging" / "attachments"
    external = tmp_path / "external.txt"
    external.write_text("attachment", encoding="utf-8")
    config = ConsoleConfig(
        allowed_roots=(str(root_a), str(root_b)),
        attachment_staging_directory=str(staging),
    )
    window, client, _runtime, _probe, _settings = managed_v2_shell(config=config)
    composer = window.composer_controller
    widget = window.composer_widget
    composer._confirm_full_access = lambda: False
    composer.open_new_thread_draft(str(root_a))
    widget.access_combo.setCurrentIndex(widget.access_combo.findData("danger-full-access"))
    widget.input.setPlainText("message before confirmation")
    widget.add_attachments([str(external)])
    staged = str(staging / external.name)
    assert widget.attachments == (staged,)
    assert Path(staged).read_text(encoding="utf-8") == "attachment"
    assert client.control_json_posts == []
    assert composer.state.send_enabled
    assert widget.send_button.isEnabled()

    composer._confirm_full_access = lambda: composer.change_cwd(str(root_b)) or True
    widget.send_button.click()

    assert client.control_json_posts == []
    composer.open_new_thread_draft(str(root_a))
    assert "changed while confirming" in widget.status_label.text().casefold()
    assert widget.input.toPlainText() == "message before confirmation"
    assert widget.attachments == (staged,)
    assert widget.selected_access == "danger-full-access"

    composer._confirm_full_access = lambda: True
    assert composer.state.send_enabled
    widget.send_button.click()
    path, payload, token, key = client.control_json_posts[-1]
    assert path == "/ui-api/control/threads"
    assert payload["cwd"] == str(root_a)
    assert payload["attachments"] == [staged]
    assert payload["confirm_full_access"] is True
    assert token == "private-test-token"
    widget.input.setPlainText("late edit after accepted send")
    composer.open_new_thread_draft(str(root_b))
    widget.input.setPlainText("draft in another folder")
    window.workflow_button.click()

    client.control_json_result(
        key,
        {"thread_id": "created-thread", "turn_id": "turn-a", "state": "in_progress"},
    )

    assert composer.state.is_new_draft
    assert composer.state.cwd == str(root_b)
    assert composer.state.prompt == "draft in another folder"
    assert composer.state.attachments == ()
    client.result(
        "threads",
        {"threads": [{"id": "created-thread", "name": "Created", "cwd": str(root_a)}]},
    )
    QCoreApplication.processEvents()
    assert composer.state.is_new_draft
    assert composer.state.cwd == str(root_b)
    assert composer.state.prompt == "draft in another folder"
    assert window.thread_session.selected_thread_id is None
    window.thread_button.click()
    composer.open_new_thread_draft(str(root_a))
    assert composer.state.prompt == "late edit after accepted send"
    assert composer.state.attachments == ()
    assert len(client.control_json_posts) == 1


def test_v2_stop_uses_current_thread_turn_and_does_not_retry_unknown_result(
    managed_v2_shell,
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "in_progress",
            "turn_id": "turn-a",
            "pending_request": None,
            "recent_activities": [],
        },
    )
    assert window.composer_widget.stop_button.isEnabled()

    window.composer_widget.stop_button.click()
    window.workflow_button.click()

    path, payload, token, key = client.control_json_posts[-1]
    assert path == "/ui-api/control/threads/thread-a/turns/turn-a/interrupt"
    assert payload["client_request_id"]
    assert token == "private-test-token"
    client.control_json_failure(key, "network_timeout")

    assert not window.composer_widget.stop_button.isEnabled()
    assert len(client.control_json_posts) == 1
    status_key = next(
        request_key
        for request_key, _path, _query in client.requests
        if request_key.startswith("composer:refresh-status:")
    )
    client.result(
        status_key,
        {
            "thread_id": "thread-a",
            "state": "in_progress",
            "turn_id": "turn-a",
            "pending_request": None,
            "recent_activities": [],
        },
    )
    assert window.composer_widget.stop_button.isEnabled()
    window.thread_button.click()


def test_v2_created_thread_is_selected_by_id_when_it_reaches_the_list(managed_v2_shell) -> None:
    application = _application()
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    folder = str(Path.cwd())
    window.composer_controller.open_new_thread_draft(folder)
    window.composer_widget.input.setPlainText("create in the selected folder")
    assert window.composer_controller.send()
    path, payload, token, key = client.control_json_posts[-1]
    assert path == "/ui-api/control/threads"
    assert payload["cwd"] == folder
    assert token == "private-test-token"

    client.control_json_result(
        key,
        {"thread_id": "created-thread", "turn_id": "turn-created", "state": "in_progress"},
    )
    assert window.composer_controller.state.is_new_draft
    client.result(
        "threads",
        {"threads": [{"id": "created-thread", "name": "Created", "cwd": folder}]},
    )
    QCoreApplication.processEvents()

    assert window.thread_session.selected_thread_id == "created-thread"
    assert window.composer_controller.state.thread_id == "created-thread"
    assert not window.composer_controller.state.is_new_draft
    assert window.composer_widget.target_label.text().startswith("Thread: Created")
    assert len(client.control_json_posts) == 1
    assert application is not None


def test_v2_header_starts_shared_composer_draft_without_post(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()

    composer = window.composer_controller
    assert isinstance(window.composer_widget, ComposerWidget)
    assert window.composer_widget.new_thread_button.isHidden()
    assert window._new_action_button.isEnabled()
    assert not composer.state.is_new_draft

    window._new_action_button.click()

    assert composer.state.is_new_draft
    assert "CWD:" in window.composer_widget.target_label.text()
    assert client.json_posts == []
    assert client.control_json_posts == []
    assert client.control_json_gets == []


def test_v2_runtime_ownership_loads_capabilities_and_exit_disables_composer(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    original_runtime_state = runtime._runtime_state
    original_managed = runtime._detached_launch_started
    original_token = runtime._control_token
    original_generation = runtime._bridge_generation
    assert client.control_json_gets == []
    assert not window.composer_controller.state.control_available

    runtime._detached_launch_started = True
    runtime._runtime_state = "console_started"
    runtime._control_token = "private-test-token"
    runtime._bridge_generation = 7
    runtime._view_callbacks.sync_composer_ownership()

    assert len(client.control_json_gets) == 1
    path, token, key = client.control_json_gets[0]
    assert path == "/ui-api/control/capabilities"
    assert token == "private-test-token"
    client.control_json_result(
        key,
        {
            "models": [
                {
                    "model": "model-a",
                    "display_name": "Model A",
                    "reasoning_efforts": [{"id": "high"}],
                }
            ],
            "defaults": {"model": "model-a", "reasoning_effort": "high"},
        },
    )

    assert window.composer_controller.state.control_available
    assert window.composer_controller.state.capabilities_available
    window._new_action_button.click()
    assert window.composer_widget.model_combo.findData("model-a") >= 0
    assert "private-test-token" not in repr(runtime.snapshot())
    assert "private-test-token" not in repr(window.composer_controller.state)

    runtime._exit_callbacks.disable_composer_controls()
    assert not window.composer_controller.state.control_available
    assert not window.composer_widget.send_button.isEnabled()
    assert not window.composer_widget.stop_button.isEnabled()
    runtime._detached_launch_started = original_managed
    runtime._runtime_state = original_runtime_state
    runtime._control_token = original_token
    runtime._bridge_generation = original_generation


def test_v2_workflow_run_list_connects_shared_controller_and_requests_graph_after_result(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)

    window.workflow_button.click()
    navigation = window._shell.workflow_navigation
    assert navigation.definitions_button.isChecked()
    assert navigation.run_history_button.isHidden()
    assert navigation.project_selector.isVisible()
    assert "definition" in window.new_action_button.text().casefold()
    assert window.new_action_button.isEnabled()
    assert isinstance(window._shell.workflow_page, QWidget)
    assert not isinstance(window._shell.workflow_page, QDialog)

    controller = window._workflow_management_controller
    assert len(calls) == 1
    assert calls[0]["kind"] == "list"
    assert calls[0]["key"].startswith("workflows:list:")
    assert calls[0]["token"] == "v2-workflow-token"
    assert controller.timer.interval() == 3_000
    assert controller.timer.isActive()
    assert "v2-workflow-token" not in repr(controller.snapshot)

    workflow_id = "workflow-" + "x" * 90
    _succeed_v2_workflow_call(
        client,
        calls[0],
        {
            "workflows": [
                {
                    "workflow_id": workflow_id,
                    "run_id": "run-2026-12-13-a",
                    "status": "unknown",
                    "status_verified": False,
                    "status_version": "evidence-ledger-v1",
                    "created_at": "2026-12-13T12:00:00Z",
                    "updated_at": "2026-12-13T12:01:00Z",
                }
            ],
            "limit": 50,
            "truncated": False,
        },
    )
    history = window._shell.workflow_page
    item = history.workflow_list.topLevelItem(0)
    assert item.data(0, Qt.ItemDataRole.UserRole) == workflow_id
    assert "…" in item.text(0)
    assert any(label in item.text(1) for label in ("Status not verified", "状態は未検証です"))

    history.workflow_list.setCurrentItem(item)
    detail_call = next(call for call in calls if call["kind"] == "detail")
    assert detail_call["workflow_id"] == workflow_id
    _succeed_v2_workflow_call(
        client,
        detail_call,
        {
            "workflow_id": workflow_id,
            "run_id": "run-2026-12-13-a",
            "status": "succeeded",
            "business_status": "SUCCEEDED",
            "status_version": "evidence-ledger-v1",
            "created_at": "2026-12-13T12:00:00Z",
            "updated_at": "2026-12-13T12:01:00Z",
            "worker_state": "completed",
            "terminal": True,
            "job_id": "job:2026-12-13-a",
            "thread_id": "thread-2026-12-13-a",
        },
    )
    result_call = next(call for call in calls if call["kind"] == "result")
    assert result_call["workflow_id"] == workflow_id
    _succeed_v2_workflow_call(
        client,
        result_call,
        {
            "result": {
                "final_text": "Completed with token=private-result-secret",
                "workspace_path": "C:/private/workspace",
                "value": "visible result",
            }
        },
    )

    assert window._shell.workflow_page.workflow_id_label.text() == workflow_id
    item = window._shell.workflow_page.workflow_list.topLevelItem(0)
    assert item is not None
    assert any(label in item.text(1) for label in ("Success", "成功"))
    assert window._shell.workflow_page.status_value_label.text() == item.text(1)
    assert item.data(1, Qt.ItemDataRole.UserRole + 1) == "success"
    assert (
        window._shell.workflow_page.status_value_label.property("workflowStatusState") == "success"
    )
    detail_status_label = window._shell.workflow_page.status_value_label
    detail_color = detail_status_label.palette().color(detail_status_label.foregroundRole())
    assert item.foreground(1).color() == detail_color
    assert item.toolTip(1) == window._shell.workflow_page.status_value_label.toolTip()
    assert window._shell.workflow_page.run_id_label.text() == "run-2026-12-13-a"
    displayed_result = window._shell.workflow_page.result_view.toPlainText()
    assert "visible result" in displayed_result
    assert "private-result-secret" not in displayed_result
    assert "C:/private/workspace" not in displayed_result
    graph_call = next(call for call in calls if call["kind"] == "tasks")
    assert graph_call["workflow_id"] == workflow_id
    assert graph_call["projection_version"] == 2
    assert not client.control_json_posts


def test_v2_definition_history_double_click_reopens_actual_terminal_run_and_keeps_revision(
    v2_shell_factory,
) -> None:
    from tests.test_console_workflow_execution_projection import (
        ROOT_DEFINITION_ID,
        _event_page,
        _snapshot_payload,
    )

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    definition_id = "5ee9b522-30a2-41ae-83f3-a2654cd6b889"
    workflow_id = "2d022c9e-f12f-49fc-bebb-71458ffa7a1f"
    run_id = "run-a36683fb47ad47d790df48248840cbe3"
    _load_v2_saved_revision(
        window,
        client,
        definition_id=definition_id,
        latest_revision=3,
        selected_revision=2,
    )
    history = window._shell.workflow_page
    list_call = next(call for call in reversed(calls) if call["kind"] == "list")
    _succeed_v2_workflow_call(
        client,
        list_call,
        {
            "workflows": [
                {
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "status": "unknown",
                    "status_verified": False,
                    "status_version": "summary-evidence-v1",
                    "created_at": "2026-12-20T12:00:00Z",
                    "updated_at": "2026-12-20T12:01:00Z",
                },
                {
                    "workflow_id": "another-run",
                    "run_id": "run-another",
                    "status": "running",
                    "status_verified": True,
                    "created_at": "2026-12-20T11:00:00Z",
                    "updated_at": "2026-12-20T11:01:00Z",
                },
            ],
            "limit": 50,
            "truncated": False,
        },
    )

    item = history.workflow_list.topLevelItem(0)
    assert item is not None
    history.workflow_list.setCurrentItem(item)
    assert history.subpage_stack.currentWidget() is history.run_page
    detail_call = next(call for call in reversed(calls) if call["kind"] == "detail")
    _succeed_v2_workflow_call(
        client,
        detail_call,
        {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "status": "succeeded",
            "created_at": "2026-12-20T12:00:00Z",
            "updated_at": "2026-12-20T12:01:00Z",
            "worker_state": "completed",
            "terminal": True,
        },
    )
    assert history.run_id_label.text() == run_id
    assert history.detail_status_label.property("state") == "success"
    assert history.status_value_label.text() == "Workflow completed (business status not set)"
    assert "Business status: not set" in history.detail_text.toPlainText()
    item = history.workflow_list.topLevelItem(0)
    assert item is not None
    assert "Workflow completed (business status not set)" in item.text(1)
    result_call = next(call for call in reversed(calls) if call["kind"] == "result")
    _succeed_v2_workflow_call(
        client,
        result_call,
        {"result": {"branch": "enabled", "result": 14}},
    )
    assert "enabled" in history.result_view.toPlainText()
    assert "14" in history.result_view.toPlainText()

    tasks_call = next(call for call in reversed(calls) if call["kind"] == "tasks")
    snapshot_payload = _snapshot_payload()

    def adapt_graph_value(value: object) -> object:
        if isinstance(value, dict):
            root_identity = (
                value.get("workflow_id") == "workflow-root"
                or value.get("definition_id") == ROOT_DEFINITION_ID
            )
            updated: dict[str, object] = {}
            for key, nested in value.items():
                if key == "workflow_id" and nested == "workflow-root":
                    updated[key] = workflow_id
                elif key in {"run_id", "execution_id", "root_run_id"} and nested == "run-01":
                    updated[key] = run_id
                elif (
                    key in {"definition_id", "root_definition_id"} and nested == ROOT_DEFINITION_ID
                ):
                    updated[key] = definition_id
                elif key == "root_definition_revision":
                    updated[key] = 2
                elif key == "definition_revision" and root_identity:
                    updated[key] = 2
                else:
                    updated[key] = adapt_graph_value(nested)
            return updated
        if isinstance(value, list):
            return [adapt_graph_value(item) for item in value]
        return value

    adapted_snapshot = adapt_graph_value(snapshot_payload)
    assert isinstance(adapted_snapshot, dict)
    nodes = adapted_snapshot["nodes"]
    assert isinstance(nodes, list) and isinstance(nodes[0], dict)
    nodes[0]["definition_display_name"] = "有効／無効を判定"
    _succeed_v2_workflow_call(client, tasks_call, adapted_snapshot)
    event_call = next(call for call in reversed(calls) if call["kind"] == "events")
    _succeed_v2_workflow_call(client, event_call, adapt_graph_value(_event_page()))
    assert history.graph_status_label.property("state") == "success"
    assert history.graph_v2_widget.snapshot is not None
    assert history.graph_v2_widget.snapshot.root_definition_id == definition_id
    assert history.graph_v2_widget.snapshot.root_definition_revision == 2
    assert history.graph_v2_widget.snapshot.nodes[0].definition_display_name == "有効／無効を判定"

    detail_count = sum(call["kind"] == "detail" for call in calls)
    history.back_to_definitions_button.click()
    assert history.subpage_stack.currentWidget() is history.definitions_page
    assert history.workflow_list.currentItem() is item
    assert window._workflow_feature.definition_session.current_definition_id == definition_id
    assert window._workflow_feature.definition_session.selected_revision == 2
    history.workflow_list.itemDoubleClicked.emit(item, 0)
    assert history.subpage_stack.currentWidget() is history.run_page
    assert history.workflow_list.currentItem() is item
    assert sum(call["kind"] == "detail" for call in calls) == detail_count
    assert window._workflow_feature.definition_session.current_definition_id == definition_id
    assert window._workflow_feature.definition_session.selected_revision == 2

    other_item = history.workflow_list.topLevelItem(1)
    assert other_item is not None
    history.back_to_definitions_button.click()
    history.workflow_list.setCurrentItem(other_item)
    assert history.subpage_stack.currentWidget() is history.run_page
    assert window._workflow_management_controller.snapshot.selected_workflow_id == "another-run"
    assert sum(call["kind"] == "detail" for call in calls) == detail_count + 1
    other_detail_call = next(call for call in reversed(calls) if call["kind"] == "detail")
    _succeed_v2_workflow_call(
        client,
        other_detail_call,
        {
            "workflow_id": "another-run",
            "run_id": "run-another",
            "status": "running",
            "worker_state": "running",
            "terminal": False,
        },
    )
    detail_count += 1
    history.back_to_definitions_button.click()
    history.workflow_list.itemDoubleClicked.emit(other_item, 0)
    assert history.subpage_stack.currentWidget() is history.run_page
    assert window._workflow_management_controller.snapshot.selected_workflow_id == "another-run"
    assert sum(call["kind"] == "detail" for call in calls) == detail_count


def test_v2_definitions_load_in_navigation_and_new_action_creates_only_a_local_draft(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    definition_calls: list[dict[str, object]] = []
    client.get_control_workflow_definitions = lambda token, *, key, cursor, limit: (
        definition_calls.append(
            {"kind": "list", "token": token, "key": key, "cursor": cursor, "limit": limit}
        )
        or True
    )
    client.abort_workflow_request = lambda _key: True
    window.show()
    _make_v2_workflow_ready(runtime)
    assert definition_calls == []

    window.workflow_button.click()
    navigation = window._shell.workflow_navigation
    assert len(definition_calls) == 1
    assert definition_calls[0]["kind"] == "list"
    assert definition_calls[0]["token"] == "v2-workflow-token"
    assert window.new_action_button.isEnabled()
    assert not isinstance(window._shell.workflow_page, QDialog)

    editor = window._workflow_feature.definition_adapter.editor
    assert editor.draft_tabs.currentWidget() is editor.graph_widget
    assert navigation.definitions_list.isVisible()
    assert editor._definition_list_widget is navigation.definition_list_widget
    assert navigation.definition_list_widget.parent() is navigation.definitions_navigation
    window.new_action_button.click()
    assert editor.current_definition_id is None
    assert editor.is_new_draft
    assert not client.control_json_posts


def test_v2_workflow_command_surface_reuses_actions_and_tracks_page_state(
    v2_shell_factory,
    request: pytest.FixtureRequest,
) -> None:
    from PySide6.QtWidgets import QMenu, QMenuBar, QToolBar

    navigation_settings = QSettings("CodexBridge", "Console")
    navigation_setting_key = "workflow/graph/navigation_mode"
    has_saved_navigation_mode = navigation_settings.contains(navigation_setting_key)
    saved_navigation_mode = navigation_settings.value(navigation_setting_key, "select")

    def restore_navigation_mode() -> None:
        if has_saved_navigation_mode:
            navigation_settings.setValue(navigation_setting_key, saved_navigation_mode)
        else:
            navigation_settings.remove(navigation_setting_key)
        navigation_settings.sync()

    request.addfinalizer(restore_navigation_mode)
    window, _client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()

    feature = window._workflow_feature
    workspace = feature.workspace
    surface = workspace.command_surface
    editor = feature.definition_editor
    actions = surface.command_actions
    assert isinstance(surface.menu_bar, QMenuBar)
    assert isinstance(surface.toolbar, QToolBar)
    menu_names = [
        menu.objectName() for menu in surface.menu_bar.findChildren(QMenu) if menu.objectName()
    ]
    assert menu_names == [
        "v2WorkflowFileMenu",
        "v2WorkflowEditMenu",
        "v2WorkflowWorkflowMenu",
        "v2WorkflowViewMenu",
    ]
    assert actions["save_definition"] in surface.toolbar.actions()
    assert actions["select_mode"] in surface.toolbar.actions()
    assert actions["run_saved_revision"] in surface.toolbar.actions()
    assert feature.navigation.definition_list_widget.new_button.isHidden()
    assert editor.validate_button.isHidden()
    assert editor.create_button.isHidden()
    assert editor.save_revision_button.isHidden()
    assert editor.run_saved_revision_button.isHidden()
    assert editor.v2_presentation.graph_edit_toggle_button.isHidden()
    assert editor.v2_presentation.definition_details_toggle_button.isHidden()

    assert not actions["save_definition"].isEnabled()
    assert not actions["validate"].isEnabled()
    actions["new_definition"].trigger()
    assert editor.is_new_draft
    assert actions["save_definition"].isEnabled() == editor.create_button.isEnabled()
    assert actions["validate"].isEnabled() == editor.validate_button.isEnabled()
    assert not actions["run_saved_revision"].isEnabled()

    actions["edit_graph"].trigger()
    assert actions["edit_graph"].isChecked()
    assert editor.graph_widget.layout_editing_enabled
    actions["pan_mode"].trigger()
    assert editor.graph_widget.graph_view.navigation_mode == "hand"
    assert actions["pan_mode"].isChecked()
    actions["select_mode"].trigger()
    assert editor.graph_widget.graph_view.navigation_mode == "select"
    assert actions["select_mode"].isChecked()

    feature.navigation.select_subpage("runs")
    assert not actions["save_definition"].isEnabled()
    assert actions["refresh"].isEnabled()
    assert actions["show_run_details"].isEnabled()
    assert not actions["show_definition_details"].isEnabled()
    actions["show_run_details"].trigger()
    assert workspace.run_details_panel.isVisible()
    actions["pan_mode"].trigger()
    assert workspace.graph_v2_widget.graph_widget.graph_view.navigation_mode == "hand"

    window.thread_button.click()
    assert window.thread_button.isChecked()
    window.workflow_button.click()
    assert window.workflow_button.isChecked()
    feature.navigation.select_subpage("definitions")
    assert actions["show_definition_details"].isEnabled()


def test_v2_sample_while_mixed_newlines_stays_clean_after_layout_and_validation(
    v2_shell_factory,
) -> None:
    from codex_bridge.console.i18n import tr

    window, client, runtime, _probe, _settings = v2_shell_factory()
    definition_id = "00000000-0000-4000-8000-000000000211"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: Sample-While, version: 1.0.0}\r\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n"
        "  - initialize-iteration: {set: {value: 0}}\n"
        "  - while-loop:\n"
        "      metadata:\n"
        "        codexbridge-loop:\n"
        "          version: 1\n"
        "          mode: while\n"
        '          condition: "${ $cbvars.workflow.iteration < 3 }"\n'
        "          max_iterations: 3\n"
        "      do:\n"
        "        - increment-iteration: {set: {value: 1}}\n"
        "  - result: {set: {value: 1}}\n"
    )

    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    assert list_call[0] == "list"
    client.workflow_succeeded.emit(
        list_call[1],
        200,
        {
            "definitions": [_v2_definition_summary(definition_id, "Sample-While", revision=2)],
            "next_cursor": None,
        },
    )
    detail_call = client.workflow_definition_calls[-1]
    assert detail_call[0] == "detail"
    detail = _v2_definition_detail(definition_id, revision=2, source=source)
    detail.update(
        {
            "document_name": "Sample-While",
            "max_live_codex_jobs": 1,
            "contract": {
                "contract_version": 1,
                "input_schema": {
                    "type": "object",
                    "properties": {"count": {"type": "integer"}},
                },
                "output_schema": {"type": "object"},
                "variables": {},
            },
        }
    )
    client.workflow_succeeded.emit(detail_call[1], 200, detail)
    _succeed_v2_definition_layout(client, definition_id, 2)

    editor = window._workflow_feature.definition_editor
    assert editor.layout_baseline_loaded
    snapshot = editor.session.snapshot()
    controls = editor._draft_value_from_controls()
    assert snapshot.selected_revision == 2
    assert snapshot.draft.source_yaml == source
    assert controls.source_yaml == source.replace("\r\n", "\n")
    assert controls.max_live_codex_jobs == snapshot.draft.max_live_codex_jobs == 1
    assert controls.has_contract == snapshot.draft.has_contract is True
    assert controls.contract_json == snapshot.draft.contract_json
    assert not editor.is_dirty

    assert editor.run_saved_revision_button.isEnabled()
    editor.validate_button.click()
    validation_call = client.workflow_definition_calls[-1]
    assert validation_call[0] == "validate"
    client.workflow_succeeded.emit(
        validation_call[1],
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
    )

    assert editor.session.validation_status == "validated"
    assert editor.session.selected_revision == 2
    assert not editor.is_dirty
    assert editor.run_saved_revision_button.isEnabled()
    assert editor.run_saved_revision_button.toolTip() == ""
    assert window._workflow_feature.definition_adapter.controller._saved_run_session is None
    assert not any(call[0] == "saved_start" for call in client.workflow_definition_calls)

    editor.yaml_editor.setPlainText(
        editor.yaml_editor.toPlainText().replace("value: 1", "value: 2", 1)
    )
    assert editor.session.is_dirty
    assert editor.session.selected_revision == 2
    assert not editor.run_saved_revision_button.isEnabled()
    assert editor.run_saved_revision_button.toolTip() == tr(
        "Save or discard draft changes before running the saved revision"
    )
    assert not any(call[0] == "saved_start" for call in client.workflow_definition_calls)


def test_v2_definition_filter_and_load_more_keep_selection_local(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()

    first_list = client.workflow_definition_calls[-1]
    assert first_list[0] == "list"
    assert first_list[3] == {"cursor": None, "limit": 50}
    first_id = "00000000-0000-4000-8000-000000000101"
    second_id = "00000000-0000-4000-8000-000000000102"
    client.workflow_succeeded.emit(
        first_list[1],
        200,
        {
            "definitions": [
                _v2_definition_summary(first_id, "Alpha definition", revision=3),
                _v2_definition_summary(second_id, "Beta definition"),
            ],
            "next_cursor": "v1:next",
        },
    )
    first_detail = client.workflow_definition_calls[-1]
    assert first_detail[0] == "detail"
    assert first_detail[3] == (first_id, None)
    client.workflow_succeeded.emit(
        first_detail[1], 200, _v2_definition_detail(first_id, revision=3)
    )

    navigation = window._shell.workflow_navigation
    request_count = len(client.workflow_definition_calls)
    visible_rows = [
        navigation.definitions_list.item(index)
        for index in range(navigation.definitions_list.count())
        if not navigation.definitions_list.item(index).isHidden()
    ]
    assert len(visible_rows) == 2
    assert visible_rows[0].text() == "Definition"
    assert visible_rows[1].text() == "Beta definition"
    assert navigation.definition_search_edit.isHidden()
    assert all(
        definition_id not in item.text()
        for item in visible_rows
        for definition_id in (first_id, second_id)
    )
    assert window._workflow_feature.definition_session.current_definition_id == first_id
    assert len(client.workflow_definition_calls) == request_count

    editor = window._workflow_feature.definition_editor
    editor.revision_spin.setValue(2)
    historical_detail = client.workflow_definition_calls[-1]
    assert historical_detail[0] == "detail"
    assert historical_detail[3] == (first_id, 2)
    client.workflow_succeeded.emit(
        historical_detail[1],
        200,
        _v2_definition_detail(first_id, revision=2),
    )
    assert editor.selected_revision == 2
    assert editor.yaml_editor.isReadOnly()
    editor.latest_button.click()
    latest_detail = client.workflow_definition_calls[-1]
    assert latest_detail[0] == "detail"
    assert latest_detail[3] == (first_id, None)
    client.workflow_succeeded.emit(
        latest_detail[1],
        200,
        _v2_definition_detail(first_id, revision=3),
    )
    assert editor.selected_revision == editor.latest_revision == 3
    assert not editor.yaml_editor.isReadOnly()
    assert editor.run_saved_revision_button.isEnabled()

    navigation.definitions_load_more_button.click()
    second_list = client.workflow_definition_calls[-1]
    assert second_list[0] == "list"
    assert second_list[3] == {"cursor": "v1:next", "limit": 50}
    client.workflow_succeeded.emit(
        second_list[1],
        200,
        {
            "definitions": [_v2_definition_summary(second_id, "Beta definition")],
            "next_cursor": None,
        },
    )
    assert navigation.definitions_list.count() == 2
    assert window._workflow_feature.definition_session.current_definition_id == first_id

    navigation.definitions_refresh_button.click()
    refresh = client.workflow_definition_calls[-1]
    assert refresh[0] == "list"
    assert refresh[3] == {"cursor": None, "limit": 50}
    _trigger_v2_refresh_all(window)
    header_refresh = client.workflow_definition_calls[-1]
    assert header_refresh[0] == "list"
    assert header_refresh[3] == {"cursor": None, "limit": 50}


def test_v2_run_history_tracks_selected_definition_revision_and_ignores_late_filter_response(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    definition_id = "00000000-0000-4000-8000-000000000301"
    run_ids = ("run-history-r2-a", "run-history-r2-b", "run-history-r2-c")

    _load_v2_saved_revision(
        window,
        client,
        definition_id=definition_id,
        latest_revision=3,
        selected_revision=2,
    )

    history = window._shell.workflow_page
    controller = window._workflow_management_controller
    editor = window._workflow_feature.definition_editor
    revision_3_list = next(
        call
        for call in calls
        if call["kind"] == "list"
        and call.get("definition_id") == definition_id
        and call.get("revision") == 3
    )
    revision_2_lists = [
        call
        for call in calls
        if call["kind"] == "list"
        and call.get("definition_id") == definition_id
        and call.get("revision") == 2
    ]
    assert len(revision_2_lists) == 1
    revision_2_list = revision_2_lists[0]
    assert revision_3_list["key"] in aborted
    assert controller._history_revision == 2

    late_revision_3_rows = {
        "workflows": [
            {
                "workflow_id": workflow_id,
                "run_id": run_id,
                "status": "succeeded",
                "created_at": "2026-12-24T03:00:00Z",
                "updated_at": "2026-12-24T03:01:00Z",
            }
            for workflow_id, run_id in zip(run_ids, run_ids, strict=True)
        ],
        "limit": 50,
        "truncated": False,
    }
    _succeed_v2_workflow_call(client, revision_3_list, late_revision_3_rows)
    assert history.workflow_list.topLevelItemCount() == 0

    _succeed_v2_workflow_call(
        client,
        revision_2_list,
        {
            "workflows": [
                {
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "status": "succeeded",
                    "created_at": "2026-12-24T03:00:00Z",
                    "updated_at": "2026-12-24T03:01:00Z",
                }
                for workflow_id, run_id in zip(run_ids, run_ids, strict=True)
            ],
            "limit": 50,
            "truncated": False,
        },
    )
    displayed = {
        history.workflow_list.topLevelItem(index).data(0, Qt.ItemDataRole.UserRole)
        for index in range(history.workflow_list.topLevelItemCount())
    }
    assert displayed == set(run_ids)

    for requested_revision, expected_rows in ((3, ()), (2, run_ids)):
        editor.revision_spin.setFocus()
        QTest.keyClick(
            editor.revision_spin,
            Qt.Key.Key_Up if requested_revision == 3 else Qt.Key.Key_Down,
        )
        assert editor.revision_spin.value() == requested_revision
        detail_call = client.workflow_definition_calls[-1]
        assert detail_call[0] == "detail"
        assert detail_call[3] == (definition_id, requested_revision)
        filtered_call = next(
            call
            for call in reversed(calls)
            if call["kind"] == "list"
            and call.get("definition_id") == definition_id
            and call.get("revision") == requested_revision
        )
        assert controller._history_revision == requested_revision
        client.workflow_succeeded.emit(
            detail_call[1],
            200,
            _v2_definition_detail(definition_id, revision=requested_revision),
        )
        _succeed_v2_definition_layout(client, definition_id, requested_revision)
        _succeed_v2_workflow_call(
            client,
            filtered_call,
            {
                "workflows": [
                    {
                        "workflow_id": workflow_id,
                        "run_id": run_id,
                        "status": "succeeded",
                        "created_at": "2026-12-24T03:00:00Z",
                        "updated_at": "2026-12-24T03:01:00Z",
                    }
                    for workflow_id, run_id in zip(
                        expected_rows,
                        expected_rows,
                        strict=True,
                    )
                ],
                "limit": 50,
                "truncated": False,
            },
        )
        displayed = {
            history.workflow_list.topLevelItem(index).data(0, Qt.ItemDataRole.UserRole)
            for index in range(history.workflow_list.topLevelItemCount())
        }
        assert displayed == set(expected_rows)


def test_v2_hidden_definition_save_ack_resumes_fixed_revision_sync(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    assert list_call[0] == "list"
    client.workflow_succeeded.emit(list_call[1], 200, {"definitions": [], "next_cursor": None})

    window.new_action_button.click()
    editor = window._workflow_feature.definition_editor
    source = "document:\n  name: Hidden save\n"
    editor.yaml_editor.setPlainText(source)
    editor.validate_button.click()
    validation = client.workflow_definition_calls[-1]
    assert validation[0] == "validate"
    client.workflow_succeeded.emit(
        validation[1],
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
    )
    editor.create_button.click()
    first_mutation = client.workflow_definition_calls[-1]
    assert first_mutation[0] == "create"
    assert isinstance(first_mutation[3], dict)
    assert first_mutation[3]["source_yaml"] == source
    client.workflow_failed.emit(first_mutation[1], 503, "network_error")
    assert editor.retry_button.isVisible()
    assert len([call for call in client.workflow_definition_calls if call[0] == "create"]) == 1
    editor.retry_button.click()
    mutation = client.workflow_definition_calls[-1]
    assert mutation[0] == "create"
    assert mutation[3] == first_mutation[3]

    adapter = window._workflow_feature.definition_adapter
    window.thread_button.click()
    assert not adapter.is_open
    assert adapter.session_alive
    client.workflow_succeeded.emit(
        mutation[1],
        201,
        {
            "definition_id": "00000000-0000-4000-8000-000000000103",
            "revision": 1,
            "etag": '"workflow-definition-v2-' + "e" * 64 + '"',
        },
    )
    assert client.workflow_definition_calls[-1][0] == "create"
    assert adapter.controller._pending_revision_sync is not None

    window.workflow_button.click()
    sync_call = client.workflow_definition_calls[-1]
    assert sync_call[0] == "detail"
    assert sync_call[3] == ("00000000-0000-4000-8000-000000000103", 1)
    assert len([call for call in client.workflow_definition_calls if call[0] == "create"]) == 2
    client.workflow_succeeded.emit(
        sync_call[1],
        200,
        _v2_definition_detail(
            "00000000-0000-4000-8000-000000000103",
            revision=1,
            source=source,
            etag='"workflow-definition-v2-' + "e" * 64 + '"',
        ),
    )
    assert adapter.controller._pending_revision_sync is None
    assert editor.current_definition_id == "00000000-0000-4000-8000-000000000103"


def test_v2_definition_update_conflict_preserves_draft_and_etag(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    definition_id = "00000000-0000-4000-8000-000000000104"
    client.workflow_succeeded.emit(
        list_call[1],
        200,
        {
            "definitions": [_v2_definition_summary(definition_id, "CAS definition", revision=2)],
            "next_cursor": None,
        },
    )
    detail_call = client.workflow_definition_calls[-1]
    assert detail_call[0] == "detail"
    client.workflow_succeeded.emit(
        detail_call[1], 200, _v2_definition_detail(definition_id, revision=2)
    )
    editor = window._workflow_feature.definition_editor
    saved_etag = editor.session.etag
    edited = "document:\n  name: Draft kept after conflict\n"
    editor.yaml_editor.setPlainText(edited)
    editor.save_revision_button.click()
    update = client.workflow_definition_calls[-1]
    assert update[0] == "update"
    assert isinstance(update[3], tuple)
    assert update[3][0] == definition_id
    assert update[3][1]["source_yaml"] == edited
    assert update[3][2] == saved_etag

    client.workflow_failed.emit(update[1], 412, "precondition_failed")

    assert editor.yaml_editor.toPlainText() == edited
    assert editor.is_dirty
    assert editor.session.etag == saved_etag
    assert len([call for call in client.workflow_definition_calls if call[0] == "update"]) == 1


def test_v2_unknown_definition_save_can_be_explicitly_discarded(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(list_call[1], 200, {"definitions": [], "next_cursor": None})
    window.new_action_button.click()
    editor = window._workflow_feature.definition_editor
    editor.yaml_editor.setPlainText("document:\n  name: Pending discard\n")
    editor.create_button.click()
    mutation = client.workflow_definition_calls[-1]
    client.workflow_failed.emit(mutation[1], 503, "network_error")
    assert editor.discard_pending_button.isVisible()
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.Yes,
    )

    editor.discard_pending_button.click()

    assert editor.session.mutation_state == "idle"
    assert editor.is_dirty
    assert len([call for call in client.workflow_definition_calls if call[0] == "create"]) == 1


def test_v2_exit_requires_explicit_discard_of_unknown_save(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(list_call[1], 200, {"definitions": [], "next_cursor": None})
    window.new_action_button.click()
    editor = window._workflow_feature.definition_editor
    editor.yaml_editor.setPlainText("document:\n  name: Unknown on exit\n")
    editor.create_button.click()
    mutation = client.workflow_definition_calls[-1]
    client.workflow_failed.emit(mutation[1], 503, "network_error")
    prompts: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args: prompts.append(args) or QMessageBox.StandardButton.Yes,
    )
    runtime._detached_launch_started = False
    runtime._control_token = None
    runtime._bridge_ready = False
    runtime._app_server_ready = False
    runtime._runtime_state = "unavailable"
    runtime._bridge_transition = False

    runtime._begin_exit()

    assert len(prompts) == 2
    assert prompts[0][1] == "Discard unresolved save"
    assert prompts[1][1] == "Discard unsaved definition"
    assert runtime._exit_finished
    assert len([call for call in client.workflow_definition_calls if call[0] == "create"]) == 1
    assert not editor.is_dirty


def test_v2_exit_cancel_after_unknown_update_keeps_same_retryable_mutation(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    aborted: list[str] = []
    client.abort_workflow_request = lambda key: aborted.append(key) or True
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    definition_id = "00000000-0000-4000-8000-000000000106"
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(
        list_call[1],
        200,
        {
            "definitions": [_v2_definition_summary(definition_id, "Exit cancellation", revision=1)],
            "next_cursor": None,
        },
    )
    saved_etag = '"workflow-definition-v2-' + "e" * 64 + '"'
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - update: {set: {value: before}}
"""
    detail_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(
        detail_call[1],
        200,
        _v2_definition_detail(definition_id, source=source, etag=saved_etag),
    )
    _succeed_v2_definition_layout(client, definition_id, 1)
    editor = window._workflow_feature.definition_adapter.editor
    edited = source.replace("value: before", "value: after")
    editor.yaml_editor.setPlainText(edited)
    editor.validate_button.click()
    validation_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(
        validation_call[1],
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
    )
    editor.save_revision_button.click()
    update_call = client.workflow_definition_calls[-1]
    assert update_call[0] == "update"
    original_request = window._workflow_feature.definition_adapter.controller._pending_mutation
    assert original_request is not None
    assert original_request.etag == saved_etag
    assert original_request.payload is not None
    assert original_request.payload["source_yaml"] == edited
    client.workflow_failed.emit(update_call[1], 503, "network_error")
    assert (
        window._workflow_feature.definition_adapter.controller._pending_mutation is original_request
    )

    prompts: list[tuple[object, ...]] = []

    def answer(*args: object) -> QMessageBox.StandardButton:
        prompts.append(args)
        return (
            QMessageBox.StandardButton.Yes if len(prompts) == 1 else QMessageBox.StandardButton.No
        )

    monkeypatch.setattr(QMessageBox, "question", answer)
    session = editor.session
    before = session.snapshot()
    graph_refresh_active = editor._graph_refresh_timer.isActive()
    update_count = len([call for call in client.workflow_definition_calls if call[0] == "update"])
    list_keys = {call["key"] for call in calls if call["kind"] == "list"}

    runtime._begin_exit()

    controller = window._workflow_feature.definition_adapter.controller
    assert len(prompts) == 2
    assert not runtime._closing
    assert not runtime._exit_finished
    assert set(aborted) <= list_keys
    assert controller._inflight is None
    assert controller._pending_mutation is original_request
    assert session.snapshot() == before
    assert session.validation_status == "validated"
    assert session.validation_fingerprint == before.validation_fingerprint
    assert editor.yaml_editor.toPlainText() == edited
    assert editor._graph_refresh_timer.isActive() == graph_refresh_active
    assert (
        len([call for call in client.workflow_definition_calls if call[0] == "update"])
        == update_count
    )

    editor.retry_button.click()

    retried = controller._inflight
    assert retried is not None
    assert retried.mutation_id == original_request.mutation_id
    assert retried.etag == original_request.etag
    assert retried.payload == original_request.payload
    retry_call = client.workflow_definition_calls[-1]
    assert retry_call[0] == "update"
    assert retry_call[3] == update_call[3]
    assert set(aborted) <= list_keys


def test_v2_exit_cancel_does_not_abort_inflight_definition_mutation(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    aborted: list[str] = []
    client.abort_workflow_request = lambda key: aborted.append(key) or True
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(list_call[1], 200, {"definitions": [], "next_cursor": None})
    window.new_action_button.click()
    editor = window._workflow_feature.definition_adapter.editor
    editor.yaml_editor.setPlainText("document:\n  name: In flight on exit\n")
    editor.create_button.click()
    controller = window._workflow_feature.definition_adapter.controller
    original_request = controller._inflight
    assert original_request is not None
    assert original_request.kind == "create"

    prompts: list[tuple[object, ...]] = []

    def answer(*args: object) -> QMessageBox.StandardButton:
        prompts.append(args)
        return (
            QMessageBox.StandardButton.Yes if len(prompts) == 1 else QMessageBox.StandardButton.No
        )

    monkeypatch.setattr(QMessageBox, "question", answer)

    runtime._begin_exit()

    assert len(prompts) == 2
    assert not runtime._closing
    assert controller._inflight is original_request
    assert controller._pending_mutation is original_request
    assert editor.session.mutation_state == "in_flight"
    assert editor.is_dirty
    assert aborted == []
    assert len([call for call in client.workflow_definition_calls if call[0] == "create"]) == 1


def test_v2_exit_keeps_late_definition_failure_during_confirmation(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    aborted: list[str] = []
    client.abort_workflow_request = lambda key: aborted.append(key) or True
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(list_call[1], 200, {"definitions": [], "next_cursor": None})
    window.new_action_button.click()
    editor = window._workflow_feature.definition_adapter.editor
    editor.yaml_editor.setPlainText("document:\n  name: Late failure on exit\n")
    editor.create_button.click()
    controller = window._workflow_feature.definition_adapter.controller
    original_request = controller._inflight
    assert original_request is not None

    prompts: list[tuple[object, ...]] = []
    failure_state: list[object] = []

    def answer(*args: object) -> QMessageBox.StandardButton:
        prompts.append(args)
        if len(prompts) == 1:
            client.workflow_failed.emit(original_request.key, 503, "network_error")
            failure_state.append(editor.session.snapshot())
            return QMessageBox.StandardButton.Yes
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", answer)

    runtime._begin_exit()

    assert len(prompts) == 2
    assert not runtime._closing
    assert controller._inflight is None
    assert controller._pending_mutation is original_request
    assert editor.session.mutation_state == "unknown"
    assert editor.session.snapshot() == failure_state[0]
    assert editor.is_dirty
    assert aborted == []


def test_v2_exit_preserves_late_definition_ack_during_confirmation(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    aborted: list[str] = []
    client.abort_workflow_request = lambda key: aborted.append(key) or True
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(list_call[1], 200, {"definitions": [], "next_cursor": None})
    window.new_action_button.click()
    editor = window._workflow_feature.definition_adapter.editor
    source = "document:\n  name: Late ACK on exit\n"
    editor.yaml_editor.setPlainText(source)
    editor.create_button.click()
    controller = window._workflow_feature.definition_adapter.controller
    original_request = controller._inflight
    assert original_request is not None
    definition_id = "00000000-0000-4000-8000-000000000107"
    saved_etag = '"workflow-definition-v2-' + "f" * 64 + '"'

    prompts: list[tuple[object, ...]] = []

    def answer(*args: object) -> QMessageBox.StandardButton:
        prompts.append(args)
        client.workflow_succeeded.emit(
            original_request.key,
            201,
            {"definition_id": definition_id, "revision": 1, "etag": saved_etag},
        )
        _make_v2_exit_immediate(runtime)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", answer)

    runtime._begin_exit()

    assert len(prompts) == 1
    assert runtime._exit_finished
    assert controller._pending_mutation is None
    assert editor.session.current_definition_id == definition_id
    assert editor.session.selected_revision == 1
    assert editor.session.etag == saved_etag
    assert controller._pending_revision_sync is not None
    assert controller._pending_revision_sync.definition_id == definition_id
    assert original_request.key not in aborted


def test_v2_exit_cancel_preserves_unapplied_graph_fragment_and_validation(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    definition_id = "00000000-0000-4000-8000-000000000108"
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(
        list_call[1],
        200,
        {
            "definitions": [_v2_definition_summary(definition_id, "Fragment cancellation")],
            "next_cursor": None,
        },
    )
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: "graph 🌟", version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - outer:
      do:
        - inner: {set: {value: before, unknown: keep}}
"""
    detail_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(
        detail_call[1],
        200,
        _v2_definition_detail(definition_id, source=source),
    )
    editor = window._workflow_feature.definition_adapter.editor
    editor.validate_button.click()
    validation_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(
        validation_call[1],
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
    )
    _application().processEvents()
    QTest.qWait(180)
    graph = editor.graph_widget
    editor.draft_tabs.setCurrentWidget(graph)
    _application().processEvents()
    graph.select_node("/do/0/outer")
    graph.open_child_scope_button.click()
    graph.select_node("/do/0/outer/do/0/inner")
    property_item = next(
        graph.property_list.item(index)
        for index in range(graph.property_list.count())
        if graph.property_list.item(index).data(Qt.ItemDataRole.UserRole) == ("set", "value")
    )
    graph.property_list.setCurrentItem(property_item)
    graph.property_editor.setPlainText("after")
    assert graph.has_unapplied_property_fragment
    assert editor.is_dirty
    before = editor.session.snapshot()
    original_fragment = graph.property_editor.toPlainText()
    original_validation = editor.session.validation_fingerprint
    graph_refresh_active = editor._graph_refresh_timer.isActive()
    call_count = len(client.workflow_definition_calls)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.No,
    )

    runtime._begin_exit()

    assert not runtime._closing
    assert editor.session.snapshot() == before
    assert graph.has_unapplied_property_fragment
    assert graph.property_editor.toPlainText() == original_fragment
    assert editor.session.validation_status == before.validation_status
    assert editor.session.validation_fingerprint == original_validation
    assert editor._graph_refresh_timer.isActive() == graph_refresh_active
    assert len(client.workflow_definition_calls) == call_count


def test_v2_cancelled_restart_intent_does_not_restart_on_later_exit(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(list_call[1], 200, {"definitions": [], "next_cursor": None})
    window.new_action_button.click()
    editor = window._workflow_feature.definition_adapter.editor
    editor.yaml_editor.setPlainText("document:\n  name: Cancel restart\n")
    detached: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        QProcess,
        "startDetached",
        lambda program, args: detached.append((program, args)) or (True, 0),
    )
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.No,
    )

    window._runtime_binding.request_restart(("--stale-restart-arg",))

    assert not runtime._closing
    assert not runtime._restart_after_settings_apply
    assert runtime._restart_arguments is None
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.Yes,
    )
    _make_v2_exit_immediate(runtime)
    runtime._begin_exit()

    assert runtime._exit_finished
    assert detached == []


def test_v2_restart_after_cancel_uses_latest_explicit_arguments(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    client.workflow_succeeded.emit(list_call[1], 200, {"definitions": [], "next_cursor": None})
    window.new_action_button.click()
    editor = window._workflow_feature.definition_adapter.editor
    editor.yaml_editor.setPlainText("document:\n  name: Retry restart\n")
    detached: list[tuple[str, list[str]]] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(
        QProcess,
        "startDetached",
        lambda program, args: detached.append((program, args)) or (True, 0),
    )
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: answers.pop(0))

    window._runtime_binding.request_restart(("--old-restart-arg",))
    assert not runtime._restart_after_settings_apply
    assert runtime._restart_arguments is None
    _make_v2_exit_immediate(runtime)
    window._runtime_binding.request_restart(("--latest-restart-arg",))

    assert runtime._exit_finished
    assert len(detached) == 1
    assert detached[0][1] == ["--latest-restart-arg"]


@pytest.mark.parametrize("language", ["en", "ja-JP"])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_v2_definitions_navigation_and_graph_fit_narrow_layouts(
    v2_shell_factory, language: str, theme: str
) -> None:
    settings = FakeSettings()
    settings.values["language"] = language
    settings.values["appearance/mode"] = theme
    window, client, runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    window.resize(540, 500)
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    _application().processEvents()

    navigation = window._shell.workflow_navigation
    editor = window._workflow_feature.definition_editor
    assert navigation.project_selector.isVisible()
    assert navigation.project_selector.width() > 0
    assert navigation.definition_search_edit.isHidden()
    assert navigation.definitions_list.isVisible()
    assert navigation.definitions_list.width() > 0
    assert editor.draft_tabs.currentWidget() is editor.graph_widget
    assert editor.graph_widget.isVisible()
    assert editor.graph_widget.width() > 0
    assert window._appearance_controller.theme.scheme == theme.casefold()

    list_call = client.workflow_definition_calls[-1]
    long_name = "Workflow definition " + "with a long display name " * 5
    client.workflow_succeeded.emit(
        list_call[1],
        200,
        {
            "definitions": [
                _v2_definition_summary("00000000-0000-4000-8000-000000000105", long_name)
            ],
            "next_cursor": None,
        },
    )
    item = navigation.definitions_list.item(0)
    assert item is not None
    assert long_name in item.toolTip()
    assert item.text() == long_name


def test_v2_project_selection_metadata_revision_and_named_workspace_execution(
    v2_shell_factory, tmp_path: Path
) -> None:
    project_a = WorkflowProjectConfig(
        "project-a",
        "Project Alpha",
        (WorkflowWorkspaceConfig("source", "Source", str(tmp_path / "source")),),
    )
    project_b = WorkflowProjectConfig(
        "project-b",
        "Project Beta",
        (
            WorkflowWorkspaceConfig("main", "Main", str(tmp_path / "main")),
            WorkflowWorkspaceConfig("validation", "Validation", str(tmp_path / "validation")),
            WorkflowWorkspaceConfig("results", "Results", str(tmp_path / "results")),
        ),
    )
    config = ConsoleConfig(allowed_roots=(str(tmp_path),), projects=(project_a, project_b))
    window, client, runtime, _probe, _settings = v2_shell_factory(config=config)
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()

    navigation = window._shell.workflow_navigation
    assert navigation.project_selector.currentData() == ("project-a", False)
    first_project_list = client.workflow_definition_calls[-1]
    assert first_project_list[3] == {
        "cursor": None,
        "limit": 50,
        "project_id": "project-a",
    }
    navigation.project_selector.setCurrentIndex(1)
    assert navigation.project_selector.currentData() == ("project-b", False)
    second_project_list = client.workflow_definition_calls[-1]
    assert second_project_list[3] == {
        "cursor": None,
        "limit": 50,
        "project_id": "project-b",
    }

    definition_id = "00000000-0000-4000-8000-000000000209"
    summary = _v2_definition_summary(definition_id, "Document title fallback", revision=2)
    summary.update(
        {
            "project_id": "project-b",
            "title": "Beta workflow title",
            "metadata_version": 2,
        }
    )
    client.workflow_succeeded.emit(
        second_project_list[1], 200, {"definitions": [summary], "next_cursor": None}
    )
    detail_call = client.workflow_definition_calls[-1]
    assert detail_call[0] == "detail"
    client.workflow_succeeded.emit(
        first_project_list[1],
        200,
        {
            "definitions": [
                _v2_definition_summary("00000000-0000-4000-8000-000000000210", "Stale")
            ],
            "next_cursor": None,
        },
    )
    client.workflow_succeeded.emit(
        detail_call[1], 200, _v2_definition_detail(definition_id, revision=2)
    )

    row = navigation.definitions_list.item(0)
    assert row is not None and row.text() == "Beta workflow title"
    assert definition_id not in row.text()
    editor = window._workflow_feature.definition_editor
    assert editor.revision_spin.isVisible()
    assert editor.revision_spin.value() == 2
    assert editor.graph_widget.isVisible()
    assert editor.run_saved_revision_button.isEnabled()
    QApplication.processEvents()
    definitions_splitter = window._shell.workflow_page.definitions_splitter
    assert editor.parent() is definitions_splitter
    assert definitions_splitter.widget(0) is editor
    assert editor.isVisible()
    assert editor.geometry().width() > 0
    assert editor.geometry().height() > 0
    assert editor.graph_widget.geometry().width() > 0
    assert editor.graph_widget.geometry().height() > 0

    editor.v2_presentation.definition_details_toggle_button.click()
    assert editor.metadata_title_edit.text() == "Beta workflow title"
    editor.metadata_title_edit.setText("日本語の保存タイトル")
    editor.metadata_save_button.click()
    metadata_call = client.workflow_definition_calls[-1]
    assert metadata_call[0] == "metadata_update"
    saved_definition_id, metadata_payload = metadata_call[3]
    assert saved_definition_id == definition_id
    assert metadata_payload == {
        "project_id": "project-b",
        "title": "日本語の保存タイトル",
        "expected_version": 2,
    }
    client.workflow_succeeded.emit(
        metadata_call[1],
        200,
        {
            "definition_id": definition_id,
            "project_id": "project-b",
            "title": "日本語の保存タイトル",
            "version": 3,
            "updated_at": "2026-12-19T00:00:00+00:00",
        },
    )
    assert editor.metadata_title_edit.text() == "日本語の保存タイトル"
    assert navigation.definitions_list.item(0).text() == "日本語の保存タイトル"

    editor.run_saved_revision_button.click()
    saved_run = window._workflow_feature.definition_adapter.controller._saved_run_session
    assert saved_run is not None
    dialog = saved_run.dialog
    assert saved_run.definition.project_id == "project-b"
    assert saved_run.definition.title == "日本語の保存タイトル"
    assert dialog.project_workspace_selector.count() == 3
    assert dialog.project_workspace_selector.itemText(2) == f"Results — {tmp_path / 'results'}"
    dialog.project_workspace_selector.setCurrentIndex(2)
    payload, error = dialog.collect_input()
    assert error is None
    assert payload == {
        "project_id": "project-b",
        "workspace_id": "results",
        "input": {},
    }


def test_v2_legacy_d6_graph_projection_preserves_clean_baseline_across_selection_and_discard(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    prompts: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args: prompts.append(args) or QMessageBox.StandardButton.Yes,
    )

    d6_first_id = "00000000-0000-4000-8000-000000000830"
    d7_id = "00000000-0000-4000-8000-000000000831"
    d6_second_id = "00000000-0000-4000-8000-000000000832"
    d6_source_lf = (
        "document: {dsl: 1.0.3, namespace: codexbridge, "
        "name: d6-i6-agent-root-v1, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n"
        '  - capture: {set: {value: "${ $input.item }"}}\n'
        "  - child: {call: codexbridge-workflow, with: "
        "{definition_id: 00000000-0000-4000-8000-000000000099, revision: 1, input: {}}}\n"
    )
    d6_source = d6_source_lf.replace("\n", "\r\n")
    d6_second_source_lf = d6_source_lf.replace("d6-i6-agent-root-v1", "d6-i6-agent-root-v1-copy")
    d6_second_source = d6_second_source_lf.replace("\n", "\r\n")
    d7_source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, "
        "name: d7-i4-multi-issue-git-root-v1, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n"
        '  - normalize: {set: {value: "${ $input.item }"}}\n'
        "  - child: {call: codexbridge-workflow, with: "
        "{definition_id: 00000000-0000-4000-8000-000000000099, revision: 1, input: {}}}\n"
    )

    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    list_call = client.workflow_definition_calls[-1]
    assert list_call[0] == "list"
    client.workflow_succeeded.emit(
        list_call[1],
        200,
        {
            "definitions": [
                _v2_definition_summary(d6_first_id, "d6-i6-agent-root-v1"),
                _v2_definition_summary(d7_id, "d7-i4-multi-issue-git-root-v1"),
                _v2_definition_summary(d6_second_id, "d6-i6-agent-root-v1 copy"),
            ],
            "next_cursor": None,
        },
    )

    navigation = window._shell.workflow_navigation
    editor = window._workflow_feature.definition_editor
    session = window._workflow_feature.definition_session
    graph_changes: list[None] = []
    property_text_changes: list[None] = []
    editor.graph_widget.draft_changed.connect(lambda: graph_changes.append(None))
    editor.graph_widget.property_editor.textChanged.connect(
        lambda: property_text_changes.append(None)
    )

    def click_definition(definition_id: str) -> None:
        row = next(
            index
            for index in range(navigation.definitions_list.count())
            if navigation.definitions_list.item(index).data(Qt.ItemDataRole.UserRole)
            == definition_id
        )
        item = navigation.definitions_list.item(row)
        assert item is not None
        navigation.definitions_list.scrollToItem(item)
        QApplication.processEvents()
        rect = navigation.definitions_list.visualItemRect(item)
        assert not rect.isNull()
        QTest.mouseClick(
            navigation.definitions_list.viewport(),
            Qt.MouseButton.LeftButton,
            pos=rect.center(),
        )
        QApplication.processEvents()

    def selected_payload(definition_id: str, source: str, name: str) -> dict[str, object]:
        source_sha = hashlib.sha256(source.encode("utf-8")).hexdigest()
        payload = _v2_definition_detail(
            definition_id,
            source=source,
            etag=f'"workflow-definition-v2-{source_sha}"',
        )
        payload.update(
            {
                "document_name": name,
                "source_sha256": source_sha,
                "canonical_sha256": "b" * 64,
                "contract": {
                    "contract_version": 1,
                    "input_schema": {
                        "type": "object",
                        "properties": {"item": {"type": "string"}},
                        "required": ["item"],
                    },
                    "output_schema": {"type": "object"},
                    "variables": [],
                },
            }
        )
        return payload

    def load_selected(definition_id: str, source: str, name: str) -> dict[str, object]:
        detail = client.workflow_definition_calls[-1]
        assert detail[0] == "detail"
        assert detail[3] == (definition_id, None)
        payload = selected_payload(definition_id, source, name)
        client.workflow_succeeded.emit(detail[1], 200, payload)
        QTest.qWait(220)
        return payload

    click_definition(d6_first_id)
    d6_first_payload = load_selected(d6_first_id, d6_source, "d6-i6-agent-root-v1")
    assert session.baseline is not None
    assert session.baseline.source_yaml == d6_source
    assert session.draft.source_yaml == d6_source
    assert editor.yaml_editor.toPlainText() == d6_source_lf
    assert editor.graph_widget.model is not None
    assert editor.graph_widget.model.source_yaml == d6_source_lf
    assert "input: {}" in editor.yaml_editor.toPlainText()
    assert editor.is_dirty is False
    assert session.etag == d6_first_payload["etag"]
    assert editor.metadata_labels["source_sha256"].text() == d6_first_payload["source_sha256"]
    assert graph_changes == []
    assert property_text_changes == []

    click_definition(d7_id)
    assert prompts == []
    d7_payload = load_selected(d7_id, d7_source, "d7-i4-multi-issue-git-root-v1")
    assert session.baseline is not None
    assert session.baseline.source_yaml == d7_source
    assert session.draft.source_yaml == d7_source
    assert editor.yaml_editor.toPlainText() == d7_source
    assert session.etag == d7_payload["etag"]
    assert not editor.is_dirty
    assert graph_changes == []
    assert property_text_changes == []

    editor.yaml_editor.setFocus()
    editor.yaml_editor.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(editor.yaml_editor, "# user YAML edit")
    QApplication.processEvents()
    assert editor.is_dirty
    click_definition(d6_second_id)
    assert len(prompts) == 1
    assert prompts[0][1] == "Discard unsaved definition"
    QTest.qWait(220)
    assert session.draft.source_yaml == d7_source
    assert not editor.is_dirty
    assert graph_changes == []
    assert property_text_changes == []

    d6_second_payload = load_selected(d6_second_id, d6_second_source, "d6-i6-agent-root-v1-copy")
    assert session.baseline is not None
    assert session.baseline.source_yaml == d6_second_source
    assert session.etag == d6_second_payload["etag"]
    assert not editor.is_dirty
    assert graph_changes == []
    assert property_text_changes == []

    graph = editor.graph_widget
    assert graph.model is not None and graph.model.nodes
    assert graph.select_node(graph.model.nodes[0].pointer)
    graph.property_editor.setFocus()
    graph.property_editor.selectAll()
    QTest.keyClicks(graph.property_editor, "edited")
    assert graph.has_unapplied_property_fragment
    assert editor.is_dirty
    assert session.draft.source_yaml == d6_second_source
    graph_change_count = len(graph_changes)
    property_change_count = len(property_text_changes)
    assert graph_change_count > 0
    assert property_change_count > 0

    click_definition(d6_first_id)
    assert len(prompts) == 2
    assert prompts[1][1] == "Discard unsaved definition"
    QTest.qWait(220)
    assert session.draft.source_yaml == d6_second_source
    assert not editor.is_dirty
    assert not graph.has_unapplied_property_fragment
    assert len(graph_changes) == graph_change_count
    assert len(property_text_changes) == property_change_count

    load_selected(d6_first_id, d6_source, "d6-i6-agent-root-v1")
    assert session.baseline is not None
    assert session.baseline.source_yaml == d6_source
    assert session.draft.source_yaml == d6_source
    assert not editor.is_dirty
    assert len(prompts) == 2
    assert len(graph_changes) == graph_change_count
    assert len(property_text_changes) == property_change_count


def test_v2_definition_selection_recovers_after_project_filter_roundtrip(
    v2_shell_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_a = WorkflowProjectConfig(
        "project-a",
        "Project Alpha",
        (WorkflowWorkspaceConfig("source", "Source", str(tmp_path / "source")),),
    )
    project_b = WorkflowProjectConfig(
        "project-b",
        "Project Beta",
        (WorkflowWorkspaceConfig("main", "Main", str(tmp_path / "main")),),
    )
    config = ConsoleConfig(allowed_roots=(str(tmp_path),), projects=(project_a, project_b))
    window, client, runtime, _probe, _settings = v2_shell_factory(config=config)
    prompts: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args: prompts.append(args) or QMessageBox.StandardButton.Yes,
    )
    saved_run_posts: list[tuple[object, ...]] = []
    client.post_control_saved_workflow = lambda *args, **kwargs: (
        saved_run_posts.append((*args, kwargs)) or True
    )

    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()

    navigation = window._shell.workflow_navigation
    feature = window._workflow_feature
    controller = feature.definition_adapter.controller
    session = feature.definition_session
    editor = feature.definition_editor
    selected_ids: list[str] = []
    controller.definition_selected.connect(selected_ids.append)

    initial_project_list = client.workflow_definition_calls[-1]
    assert initial_project_list[0] == "list"
    navigation.project_selector.setCurrentIndex(2)
    assert navigation.project_selector.currentData() == (None, True)
    unassigned_list = client.workflow_definition_calls[-1]
    assert unassigned_list[0] == "list"
    old_definition_id = "00000000-0000-4000-8000-000000000810"
    other_unassigned_id = "00000000-0000-4000-8000-000000000811"

    # The old project response must not repopulate the new unassigned filter.
    client.workflow_succeeded.emit(
        initial_project_list[1],
        200,
        {
            "definitions": [
                _v2_definition_summary("00000000-0000-4000-8000-000000000812", "Stale")
            ],
            "next_cursor": None,
        },
    )
    assert navigation.definitions_list.count() == 0
    client.workflow_succeeded.emit(
        unassigned_list[1],
        200,
        {
            "definitions": [
                _v2_definition_summary(old_definition_id, "console-v2-phase1-navigation r6"),
                _v2_definition_summary(other_unassigned_id, "Unassigned alternative"),
            ],
            "next_cursor": None,
        },
    )
    old_detail = client.workflow_definition_calls[-1]
    assert old_detail[0] == "detail"
    client.workflow_succeeded.emit(
        old_detail[1],
        200,
        _v2_definition_detail(
            old_definition_id,
            source="document:\n  name: console-v2-phase1-navigation r6\n",
        ),
    )
    assert controller._selected_definition_id == old_definition_id
    assert session.current_definition_id == old_definition_id
    assert selected_ids == [old_definition_id]

    navigation.project_selector.setCurrentIndex(1)
    assert navigation.project_selector.currentData() == ("project-b", False)
    project_b_list = client.workflow_definition_calls[-1]
    assert project_b_list[0] == "list"
    assert controller._selected_definition_id is None
    assert session.current_definition_id == old_definition_id
    assert not session.saved_start_busy
    assert not editor.run_saved_revision_button.isEnabled()
    assert navigation.definitions_list.isEnabled()
    assert not navigation.definitions_list.signalsBlocked()

    project_definition_id = "00000000-0000-4000-8000-000000000813"
    second_project_definition_id = "00000000-0000-4000-8000-000000000814"
    client.workflow_succeeded.emit(
        project_b_list[1],
        200,
        {
            "definitions": [
                _v2_definition_summary(project_definition_id, "Project B definition"),
                _v2_definition_summary(second_project_definition_id, "Project B alternative"),
            ],
            "next_cursor": None,
        },
    )
    assert editor.status_label.text() == "Saved definition list updated"
    assert navigation.definitions_list.count() == 2
    assert navigation.definitions_list.currentRow() == -1
    assert navigation.definitions_list.isEnabled()
    assert not navigation.definitions_list.signalsBlocked()
    assert session.current_definition_id == old_definition_id
    assert not session.saved_start_busy
    assert not editor.run_saved_revision_button.isEnabled()

    # The actual saved-run slot must reject the retained old definition while IDs differ.
    editor.run_saved_revision_requested.emit()
    assert controller._saved_run_session is None
    assert saved_run_posts == []

    def click_definition(definition_id: str) -> None:
        row = next(
            index
            for index in range(navigation.definitions_list.count())
            if navigation.definitions_list.item(index).data(Qt.ItemDataRole.UserRole)
            == definition_id
        )
        item = navigation.definitions_list.item(row)
        assert item is not None
        navigation.definitions_list.scrollToItem(item)
        QApplication.processEvents()
        rect = navigation.definitions_list.visualItemRect(item)
        assert not rect.isNull()
        QTest.mouseClick(
            navigation.definitions_list.viewport(),
            Qt.MouseButton.LeftButton,
            pos=rect.center(),
        )
        QApplication.processEvents()

    click_definition(project_definition_id)
    project_detail = client.workflow_definition_calls[-1]
    assert project_detail[0] == "detail"
    assert project_detail[3] == (project_definition_id, None)
    assert controller._selected_definition_id == project_definition_id
    assert selected_ids[-1] == project_definition_id
    assert client.workflow_calls[-1][2] == {
        "definition_id": project_definition_id,
        "revision": 1,
    }
    client.workflow_succeeded.emit(
        project_detail[1], 200, _v2_definition_detail(project_definition_id)
    )
    assert session.current_definition_id == project_definition_id
    assert session.bridge_ready
    assert not session.saved_start_busy
    assert editor.run_saved_revision_button.isEnabled()

    # A second project detail is canceled by switching filters; its late reply is ignored.
    click_definition(second_project_definition_id)
    stale_project_detail = client.workflow_definition_calls[-1]
    assert stale_project_detail[0] == "detail"
    assert controller._selected_definition_id == second_project_definition_id
    assert selected_ids[-1] == second_project_definition_id
    navigation.project_selector.setCurrentIndex(2)
    assert navigation.project_selector.currentData() == (None, True)
    unassigned_again = client.workflow_definition_calls[-1]
    assert unassigned_again[0] == "list"
    assert stale_project_detail[1] in client.aborted_workflow_requests
    client.workflow_succeeded.emit(
        stale_project_detail[1],
        200,
        _v2_definition_detail(
            second_project_definition_id,
            source="document:\n  name: stale Project B response\n",
        ),
    )
    assert session.current_definition_id == project_definition_id
    assert controller._selected_definition_id is None
    assert (
        editor.yaml_editor.toPlainText()
        == _v2_definition_detail(project_definition_id)["source_yaml"]
    )
    assert navigation.definitions_list.isEnabled()
    assert not navigation.definitions_list.signalsBlocked()
    client.workflow_succeeded.emit(
        unassigned_again[1],
        200,
        {
            "definitions": [
                _v2_definition_summary(old_definition_id, "console-v2-phase1-navigation r6"),
                _v2_definition_summary(other_unassigned_id, "Unassigned alternative"),
            ],
            "next_cursor": None,
        },
    )
    assert navigation.definitions_list.currentRow() == -1
    assert navigation.definitions_list.isEnabled()

    click_definition(other_unassigned_id)
    unassigned_detail = client.workflow_definition_calls[-1]
    assert unassigned_detail[0] == "detail"
    assert unassigned_detail[3] == (other_unassigned_id, None)
    assert controller._selected_definition_id == other_unassigned_id
    assert selected_ids[-1] == other_unassigned_id
    assert client.workflow_calls[-1][2] == {"definition_id": other_unassigned_id, "revision": 1}
    client.workflow_succeeded.emit(
        unassigned_detail[1], 200, _v2_definition_detail(other_unassigned_id)
    )
    assert session.current_definition_id == other_unassigned_id
    assert session.bridge_ready
    assert not session.saved_start_busy
    assert editor.run_saved_revision_button.isEnabled()
    assert not prompts

    # Active saved-run session still locks definition actions and rejects filter changes.
    editor.run_saved_revision_button.click()
    saved_session = controller._saved_run_session
    assert saved_session is not None
    assert session.saved_start_busy
    assert not navigation.definitions_list.isEnabled()
    definition_calls_before_filter_attempt = len(client.workflow_definition_calls)
    navigation.project_selector.setCurrentIndex(1)
    assert navigation.project_selector.currentData() == (None, True)
    assert controller.project_filter == (None, True)
    assert len(client.workflow_definition_calls) == definition_calls_before_filter_attempt
    saved_session.dialog.close_button.click()
    assert controller._saved_run_session is None
    assert not session.saved_start_busy
    assert navigation.definitions_list.isEnabled()
    assert not prompts
    assert saved_run_posts == []


def test_v2_exit_confirms_definition_draft_but_tray_hide_does_not(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, _client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    definitions = window._workflow_feature.definition_adapter
    editor = definitions.editor
    window.new_action_button.click()
    editor.yaml_editor.setPlainText("document:\n  name: Keep until confirmed\n")
    prompts: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args: prompts.append(args) or QMessageBox.StandardButton.No,
    )

    window.thread_button.click()
    assert not definitions.is_open
    assert definitions.session_alive
    assert editor.is_dirty
    assert prompts == []
    window.workflow_button.click()
    assert definitions.is_open
    assert editor.is_dirty
    assert prompts == []

    window.request_sigint()
    runtime._on_signal_tick()

    assert len(prompts) == 1
    assert not runtime._closing
    assert definitions.session_alive
    assert editor.is_dirty

    window._tray_state.usable = True
    window._tray_state.notified = True
    assert not window.close()
    assert window.isHidden()
    assert len(prompts) == 1
    assert definitions.session_alive
    assert editor.is_dirty

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args: prompts.append(args) or QMessageBox.StandardButton.Yes,
    )
    runtime._detached_launch_started = False
    runtime._control_token = None
    runtime._bridge_ready = False
    runtime._app_server_ready = False
    runtime._runtime_state = "unavailable"
    runtime._bridge_transition = False
    runtime._begin_exit()
    assert len(prompts) == 2
    assert runtime._exit_finished
    assert not editor.is_dirty
    runtime._begin_exit()
    assert len(prompts) == 2


def test_v2_workflow_filter_and_temporary_list_omission_preserve_selection_generation(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    list_call = calls[-1]
    _succeed_v2_workflow_call(
        client,
        list_call,
        {
            "workflows": [
                {"workflow_id": "run-a", "status": "running", "updated_at": "now"},
                {"workflow_id": "run-b", "status": "queued", "updated_at": "then"},
            ]
        },
    )
    run_a_item = navigation.workflow_list.topLevelItem(0)
    navigation.workflow_list.setCurrentItem(run_a_item)
    detail_call = next(call for call in calls if call["kind"] == "detail")
    _succeed_v2_workflow_call(
        client,
        detail_call,
        {"workflow_id": "run-a", "run_id": "run-a-1", "status": "running"},
    )
    controller = window._workflow_management_controller
    generation = controller.snapshot.selection_generation
    request_count = len(calls)

    assert controller.snapshot.selected_workflow_id == "run-a"
    assert controller.snapshot.selection_generation == generation
    assert len(calls) == request_count

    _trigger_v2_refresh_all(window)
    refresh_call = next(call for call in reversed(calls[request_count:]) if call["kind"] == "list")
    assert refresh_call["kind"] == "list"
    _succeed_v2_workflow_call(client, refresh_call, {"workflows": []})
    assert controller.snapshot.selected_workflow_id == "run-a"
    assert controller.snapshot.selection_generation == generation
    assert window._shell.workflow_page.workflow_id_label.text() == "run-a"
    assert navigation.workflow_list.topLevelItemCount() == 0


def test_v2_workflow_sidebar_only_shows_project_and_definition_titles(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    window.workflow_button.click()
    navigation = window._shell.workflow_navigation

    assert navigation.project_selector.isVisible()
    assert navigation.definitions_list.isVisible()
    assert navigation.definitions_button.isHidden()
    assert navigation.run_history_button.isHidden()
    assert navigation.definition_search_edit.isHidden()
    workflow_page = window._shell.workflow_page
    assert not workflow_page.history_panel.isVisible()
    assert not workflow_page.history_scope_selector.isVisible()
    workflow_page.command_surface.command_actions["show_history"].trigger()
    assert workflow_page.history_panel.isVisible()
    assert workflow_page.history_scope_selector.isVisible()
    assert any(call["kind"] == "list" for call in calls)


def test_v2_workflow_detail_feedback_retries_same_row_and_preserves_last_good(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    rows = {"workflows": [{"workflow_id": "run-a", "status": "running"}]}
    _succeed_v2_workflow_call(client, calls[-1], rows)
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    controller = window._workflow_management_controller
    first_detail = calls[-1]
    assert first_detail["kind"] == "detail"
    assert navigation.workflow_list.currentItem() is not None
    client.workflow_failed.emit(first_detail["key"], 503, "network_error")
    detail_status = window._shell.workflow_page.detail_status_label
    assert detail_status.property("state") == "failed"
    failed_detail_text = detail_status.text()

    controller._refresh_if_ready()
    list_call = calls[-1]
    assert list_call["kind"] == "list"
    _succeed_v2_workflow_call(client, list_call, rows)
    retry_detail = calls[-1]
    assert retry_detail["kind"] == "detail"
    assert retry_detail["workflow_id"] == "run-a"
    assert detail_status.property("state") == "loading"
    assert "workflow connection failed" in detail_status.text().casefold()
    assert detail_status.text() != failed_detail_text
    _succeed_v2_workflow_call(
        client,
        retry_detail,
        {"workflow_id": "run-a", "run_id": "run-a-1", "status": "running"},
    )
    assert detail_status.property("state") == "success"
    assert "workflow connection failed" not in detail_status.text().casefold()
    assert window._shell.workflow_page.run_id_label.text() == "run-a-1"

    controller.refresh()
    list_call = calls[-1]
    _succeed_v2_workflow_call(client, list_call, rows)
    invalid_detail = calls[-1]
    assert invalid_detail["kind"] == "detail"
    _succeed_v2_workflow_call(
        client,
        invalid_detail,
        {"workflow_id": "wrong-run", "run_id": "run-invalid", "status": "succeeded"},
    )
    assert detail_status.property("state") == "failed"
    assert window._shell.workflow_page.run_id_label.text() == "run-a-1"
    invalid_detail_text = detail_status.text()

    controller._refresh_if_ready()
    list_call = calls[-1]
    assert list_call["kind"] == "list"
    _succeed_v2_workflow_call(client, list_call, rows)
    retry_detail = calls[-1]
    assert retry_detail["kind"] == "detail"
    assert detail_status.property("state") == "loading"
    assert "workflow response was invalid" in detail_status.text().casefold()
    assert detail_status.text() != invalid_detail_text
    assert window._shell.workflow_page.run_id_label.text() == "run-a-1"
    _succeed_v2_workflow_call(
        client,
        retry_detail,
        {"workflow_id": "run-a", "run_id": "run-a-2", "status": "running"},
    )
    assert detail_status.property("state") == "success"
    assert "workflow response was invalid" not in detail_status.text().casefold()
    assert window._shell.workflow_page.run_id_label.text() == "run-a-2"

    original_detail_get = client.get_control_workflow_detail
    rejected_requests: list[str] = []

    def reject_detail(workflow_id: str, token: str, *, key: str) -> bool:
        del token
        rejected_requests.append(f"{workflow_id}:{key}")
        return False

    client.get_control_workflow_detail = reject_detail
    controller.refresh()
    list_call = calls[-1]
    _succeed_v2_workflow_call(client, list_call, rows)
    assert rejected_requests
    assert detail_status.property("state") == "failed"
    assert controller.snapshot.pending_detail_workflow_id == "run-a"

    client.get_control_workflow_detail = original_detail_get
    controller._refresh_if_ready()
    list_call = calls[-1]
    assert list_call["kind"] == "list"
    _succeed_v2_workflow_call(client, list_call, rows)
    retry_detail = calls[-1]
    assert retry_detail["kind"] == "detail"
    _succeed_v2_workflow_call(
        client,
        retry_detail,
        {"workflow_id": "run-a", "run_id": "run-a-3", "status": "running"},
    )
    assert detail_status.property("state") == "success"
    assert window._shell.workflow_page.run_id_label.text() == "run-a-3"


def test_v2_workflow_result_feedback_is_independent_and_hidden_reads_stay_stale(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    rows = {"workflows": [{"workflow_id": "run-a", "status": "succeeded"}]}
    _succeed_v2_workflow_call(client, calls[-1], rows)
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    detail_call = calls[-1]
    _succeed_v2_workflow_call(
        client,
        detail_call,
        {"workflow_id": "run-a", "run_id": "run-a-1", "status": "succeeded"},
    )
    result_call = calls[-1]
    assert result_call["kind"] == "result"
    result_status = window._shell.workflow_page.result_status_label
    client.workflow_failed.emit(result_call["key"], 503, "network_error")
    assert result_status.property("state") == "failed"
    failed_result_text = result_status.text()

    controller = window._workflow_management_controller
    controller._refresh_if_ready()
    list_call = calls[-1]
    assert list_call["kind"] == "list"
    _succeed_v2_workflow_call(client, list_call, rows)
    assert result_status.property("state") == "failed"
    assert result_status.text() == failed_result_text

    controller.refresh()
    list_call = calls[-1]
    _succeed_v2_workflow_call(client, list_call, rows)
    detail_call = calls[-1]
    assert detail_call["kind"] == "detail"
    _succeed_v2_workflow_call(
        client,
        detail_call,
        {"workflow_id": "run-a", "run_id": "run-a-1", "status": "succeeded"},
    )
    result_call = calls[-1]
    assert result_call["kind"] == "result"
    assert result_status.property("state") == "loading"
    assert "workflow connection failed" in result_status.text().casefold()
    _succeed_v2_workflow_call(
        client,
        result_call,
        {"result": {"final_text": "last good result", "token": "secret-value"}},
    )
    assert result_status.property("state") == "success"
    assert "workflow connection failed" not in result_status.text().casefold()
    result_text = window._shell.workflow_page.result_view.toPlainText()
    assert "last good result" in result_text
    assert "secret-value" not in result_text

    controller.refresh()
    list_call = calls[-1]
    _succeed_v2_workflow_call(client, list_call, rows)
    refresh_detail = calls[-1]
    assert refresh_detail["kind"] == "detail"
    _succeed_v2_workflow_call(
        client,
        refresh_detail,
        {"workflow_id": "run-a", "run_id": "run-a-1", "status": "succeeded"},
    )
    late_result = calls[-1]
    assert late_result["kind"] == "result"
    window.hide()
    assert late_result["key"] in aborted
    assert window._shell.workflow_page.detail_status_label.property("state") == "stale"
    assert result_status.property("state") == "stale"
    _succeed_v2_workflow_call(
        client,
        late_result,
        {"result": {"final_text": "late result must be ignored"}},
    )
    assert window._shell.workflow_page.run_id_label.text() == "run-a-1"
    assert result_status.property("state") == "stale"
    assert window._shell.workflow_page.result_view.toPlainText() == result_text

    window.show()
    resumed_list = calls[-1]
    assert resumed_list["kind"] == "list"
    _succeed_v2_workflow_call(client, resumed_list, rows)
    late_detail = calls[-1]
    assert late_detail["kind"] == "detail"
    window.hide()
    assert late_detail["key"] in aborted
    _succeed_v2_workflow_call(
        client,
        late_detail,
        {"workflow_id": "run-a", "run_id": "run-a-late", "status": "failed"},
    )
    assert window._shell.workflow_page.run_id_label.text() == "run-a-1"
    assert window._shell.workflow_page.result_view.toPlainText() == result_text


def test_v2_workflow_old_selection_and_readiness_responses_do_not_change_feedback(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {
            "workflows": [
                {"workflow_id": "run-a", "status": "running"},
                {"workflow_id": "run-b", "status": "running"},
            ]
        },
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    old_selection_call = calls[-1]
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(1))
    current_detail = calls[-1]
    assert old_selection_call["workflow_id"] == "run-a"
    assert current_detail["workflow_id"] == "run-b"
    assert old_selection_call["key"] in aborted
    client.workflow_failed.emit(old_selection_call["key"], 503, "network_error")
    assert window._workflow_management_controller.snapshot.selected_workflow_id == "run-b"
    assert window._shell.workflow_page.detail_status_label.property("state") == "loading"
    _succeed_v2_workflow_call(
        client,
        current_detail,
        {"workflow_id": "run-b", "run_id": "run-b-1", "status": "running"},
    )
    assert window._shell.workflow_page.workflow_id_label.text() == "run-b"

    controller = window._workflow_management_controller
    controller.refresh()
    list_call = calls[-1]
    _succeed_v2_workflow_call(
        client,
        list_call,
        {
            "workflows": [
                {"workflow_id": "run-a", "status": "running"},
                {"workflow_id": "run-b", "status": "running"},
            ]
        },
    )
    old_epoch_detail = calls[-1]
    old_epoch = controller.snapshot.epoch
    _make_v2_workflow_ready(runtime, "token-new")
    assert old_epoch_detail["key"] in aborted
    assert controller.snapshot.epoch > old_epoch
    client.workflow_failed.emit(old_epoch_detail["key"], 503, "network_error")
    assert controller.snapshot.selected_workflow_id == "run-b"
    assert controller.snapshot.detail is not None
    assert controller.snapshot.detail.run_id == "run-b-1"
    assert controller.snapshot.availability_ready
    assert controller.snapshot.in_flight_kind == "list"
    assert window._shell.workflow_page.detail_status_label.property("state") == "stale"


def test_v2_workflow_readiness_epochs_auth_block_and_empty_failure_states(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    window.workflow_button.click()
    navigation = window._shell.workflow_page
    navigation.set_subpage("runs")
    controller = window._workflow_management_controller
    assert calls == []
    assert not controller.timer.isActive()

    _make_v2_workflow_ready(runtime, "token-one")
    old_call = calls[-1]
    old_epoch = controller.snapshot.epoch
    runtime._control_token = "token-two"
    runtime._view_callbacks.notify_workflow_readiness()
    new_call = calls[-1]
    assert old_call["key"] in aborted
    assert new_call["key"] != old_call["key"]
    assert controller.snapshot.epoch > old_epoch

    _succeed_v2_workflow_call(client, old_call, {"workflows": [{"workflow_id": "stale"}]})
    assert navigation.workflow_list.topLevelItemCount() == 0
    _succeed_v2_workflow_call(client, new_call, {"workflows": []})
    assert navigation.workflow_list.topLevelItemCount() == 0
    assert "no runs" in navigation.history_status_label.text().casefold()

    _trigger_v2_refresh_all(window)
    forbidden_call = calls[-1]
    client.workflow_failed.emit(forbidden_call["key"], 403, "forbidden")
    assert controller.snapshot.authentication_blocked
    assert not controller.timer.isActive()

    _trigger_v2_refresh_all(window)
    retry_call = calls[-1]
    assert retry_call["kind"] == "list"
    _succeed_v2_workflow_call(
        client,
        retry_call,
        {"workflows": [{"workflow_id": "run-kept", "status": "running"}]},
    )
    assert "loaded runs" in navigation.history_status_label.text().casefold()

    runtime._runtime_state = "external"
    runtime._detached_launch_started = False
    runtime._control_token = None
    runtime._view_callbacks.notify_workflow_readiness()
    assert not controller.timer.isActive()
    assert "previously loaded" in navigation.history_status_label.text().casefold()
    request_count = len(calls)
    _trigger_v2_refresh_all(window)
    assert len(calls) == request_count

    _make_v2_workflow_ready(runtime, "token-three")
    invalid_call = calls[-1]
    _succeed_v2_workflow_call(client, invalid_call, {"workflows": "invalid"})
    assert "could not update" in navigation.history_status_label.text().casefold()
    assert navigation.workflow_list.topLevelItemCount() == 1
    assert navigation.workflow_list.topLevelItem(0).data(0, Qt.ItemDataRole.UserRole) == "run-kept"


def test_v2_run_header_opens_shared_start_session_and_resumes_hidden_ack(
    tmp_path, v2_shell_factory
) -> None:
    from codex_bridge.console.workflows_dialog import StartWorkflowDialog

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    window.composer_controller.open_new_thread_draft(str(tmp_path))
    window.composer_widget.input.setPlainText("keep the Thread draft")
    thread_draft = window.composer_controller.state
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    list_call = calls[-1]
    assert list_call["kind"] == "list"
    _succeed_v2_workflow_call(client, list_call, {"workflows": []})

    assert window.new_action_button.isEnabled()
    window.new_action_button.click()
    controller = window._workflow_management_controller
    dialog = controller._active_start_dialog
    assert isinstance(dialog, StartWorkflowDialog)
    assert not dialog.isModal()
    assert dialog.isVisible()
    assert not any(call["kind"] == "start" for call in calls)

    yaml_file = tmp_path / "workflow.yaml"
    yaml_file.write_bytes(b"document:\n  name: Ad hoc\n")
    dialog.yaml_path_edit.setText(str(yaml_file))
    dialog.workspace_path_edit.setText(str(tmp_path))
    dialog.job_count_combo.setCurrentIndex(dialog.job_count_combo.findData(2))
    assert dialog.submit_button.isEnabled()

    navigation.set_subpage("definitions")
    assert dialog.isHidden()
    definition_id = "00000000-0000-4000-8000-000000000721"
    _load_v2_saved_revision(
        window,
        client,
        definition_id=definition_id,
        latest_revision=1,
        selected_revision=1,
    )
    editor = window._workflow_feature.definition_editor
    assert not editor.run_saved_revision_button.isEnabled()
    assert any(call[0] == "list" for call in client.workflow_definition_calls)

    navigation.set_subpage("runs")
    assert controller._active_start_dialog is dialog
    assert dialog.isVisible()
    assert dialog.yaml_path_edit.text() == str(yaml_file)
    assert dialog.workspace_path_edit.text() == str(tmp_path)

    runtime._runtime_state = "external"
    runtime._detached_launch_started = False
    runtime._control_token = None
    runtime._bridge_ready = False
    runtime._app_server_ready = False
    runtime._view_callbacks.notify_workflow_readiness()
    assert not dialog.submit_button.isEnabled()
    _make_v2_workflow_ready(runtime)
    assert dialog.submit_button.isEnabled()

    dialog.submit_button.click()
    start_call = next(call for call in calls if call["kind"] == "start")
    assert start_call["token"] == "v2-workflow-token"
    payload = start_call["payload"]
    assert isinstance(payload, dict)
    assert payload["workflow_yaml"] == "document:\n  name: Ad hoc\n"
    assert payload["workspace_root"] == str(tmp_path.resolve())
    assert payload["max_live_codex_jobs"] == 2
    assert not dialog.submit_button.isEnabled()
    dialog.submit_button.click()
    assert sum(call["kind"] == "start" for call in calls) == 1

    workspace = window._shell.workflow_page
    workspace.set_run_details_expanded(True)
    assert window._workflow_feature.is_graph_active
    workspace.set_run_details_expanded(False)
    assert window._workflow_feature.is_graph_active
    assert start_call["key"] not in aborted
    workspace.graph_tabs.setCurrentIndex(0)
    assert window._workflow_feature.is_graph_active
    assert start_call["key"] not in aborted
    assert sum(call["kind"] == "start" for call in calls) == 1

    window.thread_button.click()
    assert dialog.isHidden()
    assert controller._active_start_dialog is dialog
    assert start_call["key"] not in aborted
    calls_before_ack = len(calls)
    accepted_id = "00000000-0000-4000-8000-000000000799"
    client.workflow_succeeded.emit(start_call["key"], 202, {"workflow_id": accepted_id})
    assert len(calls) == calls_before_ack
    assert window._shell.current_page_index == 0
    assert window.composer_controller.state == thread_draft
    assert controller._pending_selected_workflow_id == accepted_id
    assert controller._active_start_dialog is None

    window.workflow_button.click()
    assert window._shell.workflow_navigation.subpage == "runs"
    resumed_list = calls[-1]
    assert resumed_list["kind"] == "list"
    _succeed_v2_workflow_call(
        client,
        resumed_list,
        {"workflows": [{"workflow_id": "another-run", "status": "running"}]},
    )
    assert controller.snapshot.selected_workflow_id == accepted_id
    assert navigation.workflow_list.currentItem() is None
    assert "newest 50" in navigation.history_status_label.text().casefold()
    detail_call = next(
        call for call in calls if call["kind"] == "detail" and call["workflow_id"] == accepted_id
    )
    _succeed_v2_workflow_call(
        client,
        detail_call,
        {
            "workflow_id": accepted_id,
            "run_id": "run-accepted-799",
            "status": "pending",
            "created_at": "2026-12-14T00:00:00Z",
            "updated_at": "2026-12-14T00:00:00Z",
            "worker_state": "queued",
            "terminal": False,
        },
    )
    accepted_tasks = calls[-1]
    assert accepted_tasks["kind"] == "tasks"
    assert accepted_tasks["workflow_id"] == accepted_id
    assert accepted_tasks["projection_version"] == 2
    assert controller.snapshot.selected_workflow_id == accepted_id


def test_v2_saved_run_dialog_keeps_definition_selection_fixed_until_closed(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    definition_id = "00000000-0000-4000-8000-000000000724"
    other_definition_id = "00000000-0000-4000-8000-000000000725"
    _load_v2_saved_revision(
        window,
        client,
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=2,
        additional_definitions=((other_definition_id, "Other recipe", 1),),
    )

    adapter = window._workflow_feature.definition_adapter
    controller = adapter.controller
    editor = adapter.editor
    navigation = window._shell.workflow_navigation
    editor.run_saved_revision_button.click()
    saved_session = controller._saved_run_session
    assert saved_session is not None
    generation = controller._selection_generation
    calls_before = len(client.workflow_definition_calls)
    assert not window.new_action_button.isEnabled()
    assert not navigation.definitions_refresh_button.isEnabled()
    assert not navigation.new_definition_button.isEnabled()
    assert not editor.revision_spin.isEnabled()
    assert not editor.reload_button.isEnabled()
    assert not editor.validate_button.isEnabled()
    assert not editor.save_revision_button.isEnabled()

    navigation.definition_list_widget.definition_selected.emit(other_definition_id)
    editor.revision_requested.emit(definition_id, 1)
    editor.latest_requested.emit()
    editor.reload_requested.emit()
    navigation.definition_list_widget.new_definition_requested.emit()
    editor.validate_requested.emit()
    editor.save_requested.emit()

    assert controller._selection_generation == generation
    assert controller.is_open
    assert controller._selected_definition_id == definition_id
    assert editor.current_definition_id == definition_id
    assert editor.selected_revision == 2
    assert saved_session.definition.definition_id == definition_id
    assert saved_session.definition.revision == 2
    assert len(client.workflow_definition_calls) == calls_before
    assert navigation.definitions_list.currentItem().data(Qt.ItemDataRole.UserRole) == definition_id

    saved_session.dialog.close_button.click()
    assert controller._saved_run_session is None
    assert navigation.definitions_refresh_button.isEnabled()
    assert navigation.new_definition_button.isEnabled()
    assert editor.revision_spin.isEnabled()


def test_v2_saved_run_inflight_survives_definition_actions_tray_hide_and_hidden_ack(
    tmp_path, v2_shell_factory
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    saved_calls: list[dict[str, object]] = []
    client.post_control_saved_workflow = lambda definition_id, token, payload, *, key: (
        saved_calls.append(
            {
                "definition_id": definition_id,
                "token": token,
                "payload": dict(payload),
                "key": key,
            }
        )
        or True
    )
    window.show()
    window.composer_controller.open_new_thread_draft(str(tmp_path))
    window.composer_widget.input.setPlainText("keep the Thread draft")
    thread_draft = window.composer_controller.state
    _make_v2_workflow_ready(runtime)
    definition_id = "00000000-0000-4000-8000-000000000726"
    other_definition_id = "00000000-0000-4000-8000-000000000727"
    _load_v2_saved_revision(
        window,
        client,
        definition_id=definition_id,
        latest_revision=2,
        selected_revision=2,
        additional_definitions=((other_definition_id, "Other recipe", 1),),
    )

    adapter = window._workflow_feature.definition_adapter
    controller = adapter.controller
    editor = adapter.editor
    navigation = window._shell.workflow_navigation
    editor.run_saved_revision_button.click()
    saved_session = controller._saved_run_session
    assert saved_session is not None
    dialog = saved_session.dialog
    dialog.workspace_edit.setText(str(tmp_path))
    dialog.input_editor.setPlainText('{"count": 4}')
    dialog.start_button.click()
    assert len(saved_calls) == 1
    frozen = saved_calls[0]
    inflight = controller._inflight
    assert inflight is not None and inflight.kind == "saved_start"
    selection_generation = controller._selection_generation
    definition_calls_before = len(client.workflow_definition_calls)

    _trigger_v2_refresh_all(window)
    navigation.definitions_refresh_button.click()
    navigation.definition_list_widget.refresh_requested.emit()
    navigation.definition_list_widget.new_definition_requested.emit()
    navigation.definition_list_widget.definition_selected.emit(other_definition_id)
    editor.revision_requested.emit(definition_id, 1)
    editor.latest_requested.emit()
    editor.reload_requested.emit()
    editor.validate_requested.emit()
    editor.save_requested.emit()

    assert not window.new_action_button.isEnabled()
    assert not navigation.definitions_refresh_button.isEnabled()
    assert not navigation.new_definition_button.isEnabled()
    assert not editor.revision_spin.isEnabled()
    assert not editor.latest_button.isEnabled()
    assert not editor.reload_button.isEnabled()
    assert not editor.validate_button.isEnabled()
    assert not editor.save_revision_button.isEnabled()
    assert controller._selection_generation == selection_generation
    assert controller._inflight is inflight
    assert controller._pending_saved_run is inflight
    assert inflight.key not in aborted
    assert len(saved_calls) == 1
    assert frozen["payload"]["revision"] == 2
    assert len(client.workflow_definition_calls) == definition_calls_before

    navigation.run_history_button.click()
    assert dialog.isHidden()
    run_list = calls[-1]
    assert run_list["kind"] == "list"
    _succeed_v2_workflow_call(client, run_list, {"workflows": []})
    _trigger_v2_refresh_all(window)
    run_refresh = calls[-1]
    assert run_refresh["kind"] == "list"
    assert len(client.workflow_definition_calls) == definition_calls_before
    navigation.definitions_button.click()
    assert dialog.isVisible()
    assert controller._inflight is inflight
    assert len(client.workflow_definition_calls) == definition_calls_before

    window.thread_button.click()
    window._tray_state.usable = True
    window._tray_state.notified = True
    assert not window.close()
    assert window.isHidden()
    assert dialog.isHidden()
    assert controller._inflight is inflight
    assert inflight.key not in aborted
    window.show()
    assert window.composer_controller.state == thread_draft
    assert controller._inflight is inflight

    workflow_id = "00000000-0000-4000-8000-000000000728"
    client.workflow_succeeded.emit(
        inflight.key,
        202,
        {
            "workflow_id": workflow_id,
            "definition_id": definition_id,
            "revision": 2,
            "run_id": "run-" + "a" * 32,
            "status": "queued",
        },
    )
    assert window._shell.current_page_index == 0
    assert window.composer_controller.state == thread_draft
    assert navigation.subpage == "runs"
    assert controller._saved_run_session is None
    assert controller._pending_saved_run is None
    assert not any(call["kind"] == "start" for call in calls)

    window.workflow_button.click()
    assert navigation.subpage == "runs"
    accepted_list = calls[-1]
    assert accepted_list["kind"] == "list"
    _succeed_v2_workflow_call(
        client,
        accepted_list,
        {"workflows": [{"workflow_id": workflow_id, "status": "running"}]},
    )
    assert window._workflow_management_controller.snapshot.selected_workflow_id == workflow_id
    navigation.definitions_button.click()
    assert adapter.controller._saved_run_session is None
    assert window.new_action_button.isEnabled()
    assert navigation.new_definition_button.isEnabled()


@pytest.mark.parametrize("hidden_before_ack", [False, True])
def test_v2_saved_run_pins_revision_and_preserves_session_on_acceptance(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
    hidden_before_ack: bool,
) -> None:
    from codex_bridge.console.workflow_saved_run_dialog import SavedWorkflowRunDialog

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    saved_calls: list[dict[str, object]] = []
    client.post_control_saved_workflow = lambda definition_id, token, payload, *, key: (
        saved_calls.append(
            {
                "definition_id": definition_id,
                "token": token,
                "payload": dict(payload),
                "key": key,
            }
        )
        or True
    )
    window.show()
    _make_v2_workflow_ready(runtime)
    definition_id = "00000000-0000-4000-8000-000000000722"
    _load_v2_saved_revision(
        window,
        client,
        definition_id=definition_id,
        latest_revision=3,
        selected_revision=2,
    )

    adapter = window._workflow_feature.definition_adapter
    editor = adapter.editor
    assert editor.run_saved_revision_button.isEnabled()
    editor.run_saved_revision_button.click()
    saved_session = adapter.controller._saved_run_session
    assert saved_session is not None
    dialog = saved_session.dialog
    assert isinstance(dialog, SavedWorkflowRunDialog)
    assert not dialog.isModal()
    assert dialog.definition.definition_id == definition_id
    assert dialog.definition.revision == 2
    assert dialog.job_profile_label.text() == "3"
    assert not dialog.contract_schema_group.isHidden()
    assert saved_calls == []

    navigation = window._shell.workflow_page
    navigation.set_subpage("runs")
    assert dialog.isHidden()
    assert not window.new_action_button.isEnabled()
    window._workflow_management_controller._start_new_workflow()
    assert window._workflow_management_controller._active_start_dialog is None
    assert saved_calls == []
    navigation.set_subpage("definitions")
    assert dialog.isVisible()
    assert dialog.start_button.isEnabled(), dialog.status_label.text()
    assert adapter.controller._can_request()

    dialog.workspace_edit.setText(str(tmp_path))
    dialog.input_editor.setPlainText('{"count": 5}')
    assert dialog.collect_input() == (
        {"workspace_root": str(tmp_path.resolve()), "input": {"count": 5}},
        None,
    )
    dialog.start_button.click()
    assert len(saved_calls) == 1, dialog.status_label.text()
    saved = saved_calls[0]
    assert saved["definition_id"] == definition_id
    assert saved["token"] == "v2-workflow-token"
    payload = saved["payload"]
    assert isinstance(payload, dict)
    assert payload["revision"] == 2
    assert payload["workspace_root"] == str(tmp_path.resolve())
    assert payload["input"] == {"count": 5}
    assert not any(call["kind"] == "start" for call in calls)

    workflow_id = "00000000-0000-4000-8000-000000000723"
    accepted = {
        "workflow_id": workflow_id,
        "definition_id": definition_id,
        "revision": 2,
        "run_id": "run-" + "f" * 32,
        "status": "queued",
    }
    question_calls: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _parent, _title, message, *_args: (
            question_calls.append(message) or QMessageBox.StandardButton.No
        ),
    )
    if hidden_before_ack:
        window.thread_button.click()
        thread_draft = window.composer_controller.state
        calls_before_ack = len(calls)
        client.workflow_succeeded.emit(saved["key"], 202, accepted)
        assert len(calls) == calls_before_ack
        assert window._shell.current_page_index == 0
        assert window.composer_controller.state == thread_draft
        assert window._shell.workflow_navigation.subpage == "runs"
        window.workflow_button.click()
    else:
        client.workflow_succeeded.emit(saved["key"], 202, accepted)
        assert window._shell.current_page_index == 1
        assert window._shell.workflow_navigation.subpage == "runs"

    assert question_calls == []
    assert adapter.session_alive
    assert adapter.is_open
    assert adapter.session.current_definition_id == definition_id
    assert adapter.session.selected_revision == 2
    assert editor.current_definition_id == definition_id

    accepted_list = calls[-1]
    assert accepted_list["kind"] == "list"
    _succeed_v2_workflow_call(
        client,
        accepted_list,
        {"workflows": [{"workflow_id": "unrelated-run", "status": "running"}]},
    )
    assert window._workflow_management_controller.snapshot.selected_workflow_id == workflow_id
    detail_call = next(
        call for call in calls if call["kind"] == "detail" and call["workflow_id"] == workflow_id
    )
    assert navigation.workflow_list.currentItem() is None
    assert "newest 50" in navigation.history_status_label.text().casefold()
    _succeed_v2_workflow_call(
        client,
        detail_call,
        {
            "workflow_id": workflow_id,
            "run_id": "run-" + "f" * 32,
            "status": "pending",
            "created_at": "2026-12-14T00:00:00Z",
            "updated_at": "2026-12-14T00:00:00Z",
            "worker_state": "queued",
            "terminal": False,
        },
    )
    accepted_tasks = calls[-1]
    assert accepted_tasks["kind"] == "tasks"
    assert accepted_tasks["workflow_id"] == workflow_id
    assert accepted_tasks["projection_version"] == 2


def test_v2_saved_run_unknown_retry_keeps_frozen_request_and_requires_discard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _make_v2_workflow_ready(runtime)
    definition_id = "00000000-0000-4000-8000-000000000724"
    _load_v2_saved_revision(
        window,
        client,
        definition_id=definition_id,
        latest_revision=1,
        selected_revision=1,
    )
    adapter = window._workflow_feature.definition_adapter
    saved_calls: list[dict[str, object]] = []
    client.post_control_saved_workflow = lambda run_definition_id, token, payload, *, key: (
        saved_calls.append(
            {
                "definition_id": run_definition_id,
                "token": token,
                "payload": dict(payload),
                "key": key,
            }
        )
        or True
    )

    adapter.editor.run_saved_revision_button.click()
    saved_session = adapter.controller._saved_run_session
    assert saved_session is not None
    dialog = saved_session.dialog
    dialog.workspace_edit.setText(str(tmp_path))
    dialog.input_editor.setPlainText('{"count": 1}')
    assert saved_calls == []
    dialog.start_button.click()
    assert len(saved_calls) == 1
    original = saved_calls[0]
    assert original["definition_id"] == definition_id
    assert original["token"] == "v2-workflow-token"
    assert original["payload"] == {
        "client_request_id": original["payload"]["client_request_id"],
        "revision": 1,
        "workspace_root": str(tmp_path.resolve()),
        "input": {"count": 1},
    }

    client.workflow_failed.emit(original["key"], 0, "timeout")
    assert adapter.has_pending_saved_run
    assert dialog.retry_button.isVisible()
    assert dialog.retry_button.isEnabled()
    runtime._runtime_state = "external"
    runtime._detached_launch_started = False
    runtime._control_token = None
    runtime._bridge_ready = False
    runtime._app_server_ready = False
    runtime._view_callbacks.notify_workflow_readiness()
    assert not dialog.retry_button.isEnabled()
    _make_v2_workflow_ready(runtime)
    assert dialog.retry_button.isEnabled()

    controller = adapter.controller
    navigation = window._shell.workflow_navigation
    generation = controller._selection_generation
    definition_calls_before = len(client.workflow_definition_calls)
    pending_request = controller._pending_saved_run
    _trigger_v2_refresh_all(window)
    navigation.definition_list_widget.refresh_requested.emit()
    navigation.definition_list_widget.new_definition_requested.emit()
    navigation.definition_list_widget.definition_selected.emit(definition_id)
    adapter.editor.revision_requested.emit(definition_id, 1)
    adapter.editor.latest_requested.emit()
    adapter.editor.reload_requested.emit()
    adapter.editor.validate_requested.emit()
    adapter.editor.save_requested.emit()

    assert controller._selection_generation == generation
    assert controller._pending_saved_run is pending_request
    assert len(client.workflow_definition_calls) == definition_calls_before
    assert saved_session.definition.revision == 1
    assert dialog.retry_button.isEnabled()

    dialog.retry_button.click()
    assert len(saved_calls) == 2
    retry = saved_calls[1]
    assert retry["key"] != original["key"]
    assert retry["payload"] == original["payload"]
    dialog.retry_button.click()
    assert len(saved_calls) == 2
    client.workflow_failed.emit(retry["key"], 0, "timeout")
    assert adapter.has_pending_saved_run

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.No,
    )
    dialog.close_button.click()
    assert adapter.has_pending_saved_run
    assert dialog.isVisible()
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.Yes,
    )
    dialog.close_button.click()
    assert not adapter.has_pending_saved_run
    assert adapter.controller._saved_run_session is None
    assert len(saved_calls) == 2
    assert navigation.definitions_refresh_button.isEnabled()
    assert navigation.new_definition_button.isEnabled()
    assert window.new_action_button.isEnabled()
    window.new_action_button.click()
    assert adapter.editor.is_new_draft


def test_v2_ad_hoc_unknown_retry_uses_frozen_payload_and_explicit_discard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(client, calls[-1], {"workflows": []})
    window.new_action_button.click()
    controller = window._workflow_management_controller
    dialog = controller._active_start_dialog
    assert dialog is not None
    yaml_file = tmp_path / "retry.yaml"
    yaml_file.write_bytes(b"document:\n  name: Retry\n")
    dialog.yaml_path_edit.setText(str(yaml_file))
    dialog.workspace_path_edit.setText(str(tmp_path))
    dialog.job_count_combo.setCurrentIndex(dialog.job_count_combo.findData(2))
    dialog.submit_button.click()
    first = next(call for call in calls if call["kind"] == "start")
    frozen_request_id = dialog._request_id
    frozen_payload = dict(first["payload"])
    assert frozen_request_id == frozen_payload["client_request_id"]

    client.workflow_failed.emit(first["key"], 0, "timeout")
    assert dialog.has_unknown_outcome
    assert dialog.retry_button.isVisible()
    assert dialog.retry_button.isEnabled()
    runtime._runtime_state = "external"
    runtime._detached_launch_started = False
    runtime._control_token = None
    runtime._bridge_ready = False
    runtime._app_server_ready = False
    runtime._view_callbacks.notify_workflow_readiness()
    assert not dialog.retry_button.isEnabled()
    _make_v2_workflow_ready(runtime)
    recovered_list = calls[-1]
    assert recovered_list["kind"] == "list"
    _succeed_v2_workflow_call(client, recovered_list, {"workflows": []})
    assert controller.snapshot.display_active
    assert controller._readiness_snapshot()[0]
    assert controller._can_submit_active_start()
    assert dialog.retry_button.isEnabled()

    dialog.retry_button.click()
    start_calls = [call for call in calls if call["kind"] == "start"]
    assert len(start_calls) == 2
    retry = start_calls[-1]
    assert retry["key"] != first["key"]
    assert retry["payload"] == frozen_payload
    assert dialog._request_id == frozen_request_id
    client.workflow_succeeded.emit(
        first["key"], 202, {"workflow_id": "00000000-0000-4000-8000-000000000725"}
    )
    assert controller._inflight is not None
    assert controller._inflight.key == retry["key"]
    assert controller._active_start_dialog is dialog
    assert controller.snapshot.selected_workflow_id is None

    client.workflow_failed.emit(retry["key"], 0, "timeout")
    assert dialog.has_unknown_outcome
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.No,
    )
    dialog.close()
    assert controller._active_start_dialog is dialog
    assert dialog.isVisible()
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.Yes,
    )
    dialog.close()
    assert controller._active_start_dialog is None
    assert len([call for call in calls if call["kind"] == "start"]) == 2


def test_v2_prepare_exit_no_keeps_unknown_start_and_definition_draft(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    list_call = calls[-1]
    _succeed_v2_workflow_call(client, list_call, {"workflows": []})
    window.new_action_button.click()
    dialog = window._workflow_management_controller._active_start_dialog
    assert dialog is not None
    yaml_file = tmp_path / "unknown.yaml"
    yaml_file.write_text("document:\n  name: Pending\n", encoding="utf-8")
    dialog.yaml_path_edit.setText(str(yaml_file))
    dialog.workspace_path_edit.setText(str(tmp_path))
    dialog.submit_button.click()
    start_call = next(call for call in calls if call["kind"] == "start")
    frozen_payload = dict(start_call["payload"])
    client.workflow_failed.emit(start_call["key"], 0, "timeout")
    assert dialog.has_unknown_outcome

    navigation.set_subpage("definitions")
    adapter = window._workflow_feature.definition_adapter
    adapter.new_definition()
    editor = adapter.editor
    editor.yaml_editor.setPlainText("document:\n  name: Keep this draft\n")
    draft = adapter.session.snapshot()
    assert adapter.session.is_dirty
    timer_state = window._workflow_management_controller.timer.isActive()
    prompts: list[str] = []
    answers = iter([QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No])

    def answer_prompt(_parent, _title, message, *_args):
        prompts.append(message)
        return next(answers)

    monkeypatch.setattr(QMessageBox, "question", answer_prompt)
    assert not window._workflow_feature.confirm_exit()
    assert len(prompts) == 2
    assert "will not be preserved" in prompts[0].casefold()
    assert "does not cancel" in prompts[0].casefold()
    assert dialog.has_unknown_outcome
    assert dialog._payload == frozen_payload
    assert adapter.session.snapshot() == draft
    assert adapter.session.is_dirty
    assert window._workflow_management_controller.timer.isActive() == timer_state
    assert start_call["key"] not in aborted
    assert runtime._exit_callbacks.prepare_exit == window._workflow_feature.confirm_exit


def test_v2_workflow_deactivation_resume_exit_and_mode_actions_preserve_thread_draft(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    window.composer_controller.open_new_thread_draft(str(Path.cwd()))
    draft_state = window.composer_controller.state
    _make_v2_workflow_ready(runtime)
    assert calls == []

    window.workflow_button.click()
    navigation = window._shell.workflow_page
    first_call = calls[-1]
    assert first_call["kind"] == "list"
    assert "definition" in window.new_action_button.text().casefold()
    assert window.new_action_button.isEnabled()
    window.new_action_button.click()
    assert window.composer_controller.state == draft_state
    assert window._workflow_feature.definition_editor.is_new_draft
    assert not client.control_json_posts

    navigation.set_subpage("runs")
    assert "run" in window.new_action_button.text().casefold()
    assert not window.new_action_button.isEnabled()
    window.new_action_button.click()
    window.thread_button.click()
    assert first_call["key"] in aborted
    assert not window._workflow_management_controller.timer.isActive()
    assert window._timers.thread_timer.isActive()
    window.workflow_button.click()
    second_call = calls[-1]
    assert second_call["kind"] == "list"
    assert window._workflow_management_controller.snapshot.display_active

    window.hide()
    assert second_call["key"] in aborted
    assert not window._workflow_management_controller.timer.isActive()
    window.show()
    third_call = calls[-1]
    assert third_call["kind"] == "list"
    assert len([call for call in calls if call["kind"] == "list"]) == 3

    runtime._detached_launch_started = False
    runtime._runtime_state = "external"
    runtime._control_token = None
    runtime._bridge_ready = False
    runtime._app_server_ready = False
    runtime._view_callbacks.notify_workflow_readiness()
    runtime.request_sigint()
    runtime._on_signal_tick()
    assert not window._workflow_management_controller.timer.isActive()
    assert not window._workflow_management_controller.snapshot.display_active
    assert third_call["key"] in aborted
    assert window.composer_controller.state == draft_state
    assert not client.control_json_posts
    assert not {call["kind"] for call in calls} - {"list"}


@pytest.mark.parametrize("language", ["en", "ja-JP"])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_v2_workflow_navigation_remains_usable_when_narrow_and_supports_keyboard(
    v2_shell_factory, language: str, theme: str
) -> None:
    settings = FakeSettings()
    settings.values["language"] = language
    settings.values["appearance/mode"] = theme
    window, client, runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.resize(360, 520)
    window.show()
    _make_v2_workflow_ready(runtime)
    _open_v2_workflow_runs(window)
    navigation = window._shell.workflow_navigation
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "long-" + "x" * 84, "status": "running"}]},
    )
    _application().processEvents()

    assert navigation.project_selector.isVisible() and navigation.project_selector.width() > 0
    assert navigation.definitions_list.isVisible() and navigation.definitions_list.width() > 0
    assert navigation.definitions_button.isHidden()
    assert navigation.run_history_button.isHidden()
    assert navigation.definition_search_edit.isHidden()
    assert window._appearance_controller.theme.scheme == theme.casefold()
    history = window._shell.workflow_page
    assert history.workflow_list.topLevelItem(0).data(0, Qt.ItemDataRole.UserRole) == (
        "long-" + "x" * 84
    )
    history.workflow_list.setFocus(Qt.FocusReason.OtherFocusReason)
    QTest.keyClick(history.workflow_list, Qt.Key.Key_Down)
    assert any(call["kind"] == "detail" for call in calls)


def test_v2_composer_only_accepts_tracked_selected_status(v2_shell_factory) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    status = {
        "thread_id": "thread-a",
        "state": "in_progress",
        "turn_id": "turn-a",
        "pending_request": None,
        "recent_activities": [],
    }

    client.result("selection:1:status", status)
    assert window.composer_controller.state.stop_visible

    window._request_selected_status()
    window._selection_read_binding.finish_response("selection:1:status")
    client.result(
        "selection:1:status",
        {**status, "state": "completed", "turn_id": "turn-a"},
    )

    assert window.composer_controller.state.stop_visible


@pytest.mark.parametrize("failure_kind", ["invalid_payload", "http_error"])
def test_v2_selected_status_failures_clear_composer_stop_state_once(
    failure_kind: str, managed_v2_shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    valid_status = {
        "thread_id": "thread-a",
        "state": "in_progress",
        "turn_id": "turn-a",
        "pending_request": None,
        "recent_activities": [],
    }
    client.result("selection:1:status", valid_status)
    assert window.composer_controller.state.stop_enabled

    handoffs: list[tuple[int, str]] = []
    finish_calls: list[str] = []
    composer = window.composer_controller
    apply_error = composer.apply_selected_status_error
    finish_response = window._selection_read_binding.finish_response

    def record_handoff(generation: int, thread_id: str) -> bool:
        handoffs.append((generation, thread_id))
        return apply_error(generation, thread_id)

    def record_finish(key: str) -> None:
        finish_calls.append(key)
        finish_response(key)

    monkeypatch.setattr(composer, "apply_selected_status_error", record_handoff)
    monkeypatch.setattr(window._selection_read_binding, "finish_response", record_finish)
    window._request_selected_status()
    if failure_kind == "invalid_payload":
        client.result(
            "selection:1:status",
            {"thread_id": "thread-b", "state": "completed", "turn_id": "turn-b"},
        )
    else:
        client.failure("selection:1:status", "status unavailable")

    assert handoffs == [(1, "thread-a")]
    assert finish_calls == ["selection:1:status"]
    assert window.thread_session.thread_turn_statuses["thread-a"] == "in_progress"
    assert "status" in window._selected_read_errors
    assert not composer.state.stop_visible
    assert not composer.state.stop_enabled


def test_v2_composer_selection_is_committed_before_synchronous_status_response(
    monkeypatch: pytest.MonkeyPatch, v2_shell_factory
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    original_get_json = client.get_json

    def get_json(path: str, *, key: str, query: dict[str, object] | None = None) -> bool:
        accepted = original_get_json(path, key=key, query=query)
        if accepted and key == "selection:1:status":
            client.result(
                key,
                {
                    "thread_id": "thread-a",
                    "state": "in_progress",
                    "turn_id": "turn-a",
                    "pending_request": None,
                    "thread_metadata": {
                        "model": "model-a",
                        "reasoning_effort": "high",
                        "sandbox_mode": "workspace-write",
                    },
                    "recent_activities": [],
                },
            )
        return accepted

    monkeypatch.setattr(client, "get_json", get_json)
    window._on_thread_selected("thread-a")

    state = window.composer_controller.state
    assert state.thread_id == "thread-a"
    assert state.stop_visible
    assert state.readonly_metadata.model == "model-a"
    assert state.readonly_metadata.effort == "high"


def test_v2_composer_ignores_stop_confirmation_from_old_bridge_generation(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "in_progress",
            "turn_id": "turn-a",
            "pending_request": None,
            "recent_activities": [],
        },
    )
    assert window.composer_controller.state.stop_visible

    window.composer_controller._request_status("thread-a", confirms_stop=True)
    old_status_key = next(
        key for key, _path, _query in client.requests if key.startswith("composer:refresh-status:")
    )
    runtime._bridge_generation += 1
    runtime._view_callbacks.sync_composer_ownership()
    client.result(
        old_status_key,
        {
            "thread_id": "thread-a",
            "state": "in_progress",
            "turn_id": "turn-a",
            "pending_request": None,
            "recent_activities": [],
        },
    )

    assert not window.composer_controller.state.stop_visible


def test_v2_history_model_and_access_metadata_reach_shared_composer(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "not_loaded",
            "recent_activities": [],
        },
    )
    client.result(
        "selection:1:items",
        {
            "items": [
                {
                    "turn_id": "turn-a",
                    "item": {"id": "item-a", "type": "agentMessage", "text": "hello"},
                }
            ],
            "next_cursor": None,
            "turn_model_metadata": {
                "turn-a": {
                    "model_candidates": [{"model": "model-a", "reasoning_effort": "high"}],
                    "model_resolution_status": "resolved",
                }
            },
            "turn_access_metadata": {
                "turn-a": {
                    "access_candidates": ["workspace-write"],
                    "access_resolution_status": "resolved",
                }
            },
        },
    )

    metadata = window.composer_controller.state.readonly_metadata
    assert metadata.model == "model-a"
    assert metadata.effort == "high"
    assert metadata.access == "workspace-write"
    assert "turn-a" in window.composer_widget.model_combo.toolTip()
    assert "turn-a" in window.composer_widget.access_combo.toolTip()


def test_v2_new_draft_hides_history_without_losing_selection_or_history(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory()
    window.show()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha", "cwd": str(Path.cwd())}]},
    )
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:items",
        {
            "items": [
                {
                    "turn_id": "turn-a",
                    "item": {"id": "item-a", "type": "agentMessage", "text": "saved history"},
                }
            ],
            "next_cursor": None,
        },
    )
    entries = tuple(window._history_timeline.entries)
    selection_generation = window.thread_session.selection_generation

    window._new_action_button.click()
    window.composer_widget.input.setPlainText("draft kept across list updates")
    window.composer_widget.access_combo.setCurrentIndex(
        window.composer_widget.access_combo.findData("danger-full-access")
    )
    assert window.composer_controller.state.is_new_draft
    assert window.history_pane.isHidden()
    assert window._thread_title_label.text() == window.composer_controller.state.target
    assert tuple(window._history_timeline.entries) == entries

    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha", "cwd": str(Path.cwd())}]},
    )
    window.thread_pane.filter_edit.setText("Alpha")
    window.workflow_button.click()
    window.thread_button.click()

    assert window.composer_controller.state.is_new_draft
    assert window.composer_controller.state.prompt == "draft kept across list updates"
    assert window.composer_controller.state.access == "danger-full-access"
    assert window._thread_title_label.text() == window.composer_controller.state.target
    assert window.thread_session.selection_generation == selection_generation
    assert tuple(window._history_timeline.entries) == entries

    window._on_thread_selected("thread-a")
    assert not window.composer_controller.state.is_new_draft
    assert not window.history_pane.isHidden()
    assert window.thread_session.selection_generation == selection_generation
    assert tuple(window._history_timeline.entries) == entries

    window._new_action_button.click()
    assert window.composer_controller.state.is_new_draft
    assert window.composer_controller.state.prompt == "draft kept across list updates"
    assert window.composer_controller.state.access == "danger-full-access"


@pytest.mark.parametrize(
    ("observation", "activity_type", "activity_status", "expected_state", "stop_visible"),
    [
        ("activity", "turn_started", "in_progress", "in_progress", True),
        ("activity", "user_input_requested", "requested", "needs_input", False),
        ("status", "", "", "in_progress", True),
    ],
)
def test_v2_returning_from_new_draft_restores_current_thread_observations(
    observation: str,
    activity_type: str,
    activity_status: str,
    expected_state: str,
    stop_visible: bool,
    managed_v2_shell,
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    window.show()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha", "cwd": str(Path.cwd())}]},
    )
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "not_loaded",
            "recent_activities": [],
        },
    )
    client.result(
        "selection:1:history:items",
        {
            "items": [
                {
                    "turn_id": "turn-history",
                    "item": {
                        "id": "item-history",
                        "type": "agentMessage",
                        "text": "history preserved",
                    },
                }
            ],
            "turn_model_metadata": {
                "turn-history": {
                    "model_candidates": [{"model": "history-model", "reasoning_effort": "high"}],
                    "model_resolution_status": "resolved",
                }
            },
            "turn_access_metadata": {
                "turn-history": {
                    "access_candidates": ["workspace-write"],
                    "access_resolution_status": "resolved",
                }
            },
        },
    )
    composer = window.composer_controller
    window.composer_widget.input.setPlainText("thread-specific prompt")
    history_entries = tuple(window._history_timeline.entries)
    selection_generation = window.thread_session.selection_generation
    stream_generation = window._history_stream._stream_generation
    status_requests_before = sum(key == "selection:1:status" for key, _, _ in client.requests)

    window._new_action_button.click()
    window.composer_widget.input.setPlainText("new draft prompt")
    if observation == "status":
        window._request_selected_status()
        client.result(
            "selection:1:status",
            {
                "thread_id": "thread-a",
                "state": "in_progress",
                "turn_id": "turn-live",
                "pending_request": None,
                "thread_metadata": {
                    "model": "current-model",
                    "reasoning_effort": "medium",
                    "sandbox_mode": "workspace-write",
                },
                "recent_activities": [],
            },
        )
    else:
        client.activity(
            stream_generation,
            {
                "activity_id": f"draft-{activity_type}",
                "thread_id": "thread-a",
                "turn_id": "turn-live",
                "type": activity_type,
                "status": activity_status,
                "summary": "observed while drafting",
                "details": {},
            },
        )
    assert composer.state.is_new_draft

    window._on_thread_selected("thread-a")

    state = composer.state
    assert not state.is_new_draft
    assert state.prompt == "thread-specific prompt"
    assert state.send_enabled is False
    assert state.stop_visible is stop_visible
    assert state.stop_enabled is stop_visible
    assert state.readonly_metadata.model == (
        "current-model" if observation == "status" else "history-model"
    )
    assert state.readonly_metadata.effort == ("medium" if observation == "status" else "high")
    assert state.readonly_metadata.access == "workspace-write"
    assert window.thread_session.thread_turn_statuses["thread-a"] == expected_state
    assert window.thread_session.selection_generation == selection_generation
    assert window._history_stream._stream_generation == stream_generation
    assert tuple(window._history_timeline.entries) == history_entries
    expected_status_requests = status_requests_before + (2 if observation == "status" else 1)
    assert sum(key == "selection:1:status" for key, _, _ in client.requests) == (
        expected_status_requests
    )


def test_v2_returning_from_new_draft_drops_old_bridge_stop_target(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    client.result("threads", {"threads": [{"id": "thread-a", "name": "Alpha"}]})
    window._on_thread_selected("thread-a")
    client.result(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "in_progress",
            "turn_id": "turn-old-owner",
            "pending_request": None,
            "recent_activities": [],
        },
    )
    assert window.composer_controller.state.stop_visible
    window._new_action_button.click()
    window.composer_widget.input.setPlainText("draft remains available")

    runtime._bridge_generation += 1
    runtime._view_callbacks.sync_composer_ownership()
    status_requests_before = sum(key == "selection:1:status" for key, _, _ in client.requests)
    window._on_thread_selected("thread-a")

    state = window.composer_controller.state
    assert not state.is_new_draft
    assert state.prompt == ""
    assert not state.stop_visible
    assert not state.stop_enabled
    assert window._composer_controller._stop_target is None
    assert sum(key == "selection:1:status" for key, _, _ in client.requests) == (
        status_requests_before + 1
    )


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


def _v2_pending_status(
    *,
    state: str = "needs_approval",
    method: str = "item/permissions/requestApproval",
    request_id: int | str = "approval-1",
    thread_id: str = "thread-a",
    turn_id: str = "turn-live",
    include_activity: bool = True,
) -> dict[str, object]:
    pending: dict[str, object] = {
        "request_id": request_id,
        "method": method,
        "thread_id": thread_id,
        "turn_id": turn_id,
        "item_id": "item-pending",
        "summary": "Need repository access",
        "permission": {
            "reason": "Read the selected source files",
            "cwd": "C:/workspace",
            "requested_permissions": {
                "fileSystem": {"entries": [{"access": "read", "path": "C:/workspace"}]}
            },
            "allowed_scopes": ["turn", "session"],
        },
    }
    recent_activities: list[dict[str, object]] = []
    if include_activity:
        recent_activities.extend(
            [
                {
                    "activity_id": "command-start",
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "item_id": "item-command",
                    "type": "command_started",
                    "status": "in_progress",
                    "summary": "python build.py",
                    "details": {"process_id": "app-server-1", "cwd": "C:/workspace"},
                },
                {
                    "activity_id": "command-output",
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "item_id": "item-command",
                    "type": "command_output",
                    "status": "in_progress",
                    "summary": "build output\n",
                    "details": {},
                },
                {
                    "activity_id": "activity-message",
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "type": "agent_message",
                    "status": "completed",
                    "summary": "Build is waiting for access.",
                    "details": {},
                },
            ]
        )
    return {
        "thread_id": thread_id,
        "state": state,
        "pending_request": pending,
        "thread_metadata": {
            "sandbox_mode": "workspace-write",
            "approval_policy": "on-request",
            "approvals_reviewer": "user",
        },
        "last_turn": {
            "status": "needs_approval",
            "reason": "approval_required",
            "evidence": "live",
            "needs_attention": True,
        },
        "current_diff": "diff --git a/source.py b/source.py",
        "recent_activities": recent_activities,
    }


def _select_v2_thread(window: Any, client: FakeClient) -> None:
    window.show()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha", "cwd": "C:/workspace"}]},
    )
    window._on_thread_selected("thread-a")


def test_v2_pending_approval_is_sticky_and_execution_details_reuse_one_activity_pane(
    managed_v2_shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    _select_v2_thread(window, client)
    snapshot = _v2_pending_status()
    client.result("selection:1:status", snapshot)

    pending = window.pending_approval_widget
    assert pending.isVisible()
    assert pending.parentWidget() is window._thread_page
    assert "Alpha" in pending.title_label.text()
    assert "C:/workspace" in pending.details.toPlainText()
    assert "Allowed scopes: turn, session" in pending.details.toPlainText()
    assert pending.approval_buttons["accept"].isEnabled()
    assert len(window.activity_pane._activity_state.rows) == 2
    (command_panel,) = window.activity_pane.command_output.panels.values()
    assert command_panel.output == "build output\n"
    assert not window.activity_pane.approval_buttons_widget.isVisible()

    old_count = len(client.requests)
    monkeypatch.setattr(window.activity_pane.process_monitor, "refresh_processes", lambda: None)
    window.execution_details_button.click()
    assert window.execution_details_dialog.isVisible()
    assert not window.execution_details_dialog.isModal()
    assert "workspace-write" in window.activity_pane.sandbox_mode_label.text()
    assert "Last turn" in window.activity_pane.last_turn_label.text()
    assert window.activity_pane.approval_details_label.textFormat() == Qt.TextFormat.PlainText
    assert len(window.activity_pane._activity_state.rows) == 2
    window.execution_details_dialog.close()
    assert len(window.activity_pane._activity_state.rows) == 2
    assert len(client.requests) == old_count


@pytest.mark.parametrize(
    ("state", "method", "guidance"),
    [
        ("needs_input", "item/requestUserInput", "MCP client"),
        ("needs_approval", "item/unknown/requestApproval", "not supported"),
    ],
)
def test_v2_input_and_unhandled_approval_requests_are_display_only(
    state: str, method: str, guidance: str, managed_v2_shell
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    _select_v2_thread(window, client)
    client.result(
        "selection:1:status",
        _v2_pending_status(state=state, method=method, include_activity=False),
    )

    pending = window.pending_approval_widget
    assert pending.isVisible()
    assert guidance.casefold() in pending.guidance_label.text().casefold()
    assert not any(button.isVisible() for button in pending.approval_buttons.values())
    assert not any(button.isEnabled() for button in pending.approval_buttons.values())
    assert window.activity_pane.approval_request_id is None


def test_v2_status_failure_keeps_last_good_details_disables_controls_and_recovers(
    managed_v2_shell,
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    _select_v2_thread(window, client)
    snapshot = _v2_pending_status(include_activity=False)
    client.result("selection:1:status", snapshot)
    assert window.pending_approval_widget.approval_buttons["accept"].isEnabled()

    window._request_selected_status()
    client.result(
        "selection:1:status",
        {"thread_id": "thread-stale", "state": "in_progress", "recent_activities": []},
    )

    assert window.pending_approval_widget.isVisible()
    assert "C:/workspace" in window.pending_approval_widget.details.toPlainText()
    assert not window.pending_approval_widget.approval_buttons["accept"].isEnabled()

    window._request_selected_status()
    client.result("selection:1:status", snapshot)
    assert window.pending_approval_widget.approval_buttons["accept"].isEnabled()


def test_v2_approval_posts_once_acknowledges_and_hides_old_thread_in_draft_or_workflow(
    managed_v2_shell,
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    _select_v2_thread(window, client)
    client.result("selection:1:status", _v2_pending_status(include_activity=False))
    pending = window.pending_approval_widget

    pending.approval_buttons["acceptForSession"].click()
    pending.approval_buttons["acceptForSession"].click()
    assert len(client.approval_requests) == 1
    token, request_id, decision, key = client.approval_requests[0]
    assert token == "private-test-token"
    assert request_id == "approval-1"
    assert decision == "acceptForSession"
    assert key == "control:approval:1"
    assert not pending.approval_buttons["decline"].isEnabled()

    client.control_success(key)
    assert not pending.approval_buttons["accept"].isEnabled()
    assert sum(request[0] == "selection:1:status" for request in client.requests) == 2

    window._new_action_button.click()
    assert pending.isHidden()
    client.activity(
        client.streams[-1][1],
        {
            "activity_id": "draft-live-activity",
            "thread_id": "thread-a",
            "turn_id": "turn-live",
            "type": "agent_message",
            "status": "in_progress",
            "summary": "Still monitoring the selected thread",
            "details": {},
        },
    )
    assert any(row.activity_id == "draft-live-activity" for row in window._activity_state.rows)
    window.workflow_button.click()
    assert pending.isHidden()
    assert window.execution_details_dialog.isHidden()
    window.thread_button.click()
    assert any(row.activity_id == "draft-live-activity" for row in window._activity_state.rows)


def test_v2_bridge_generation_clears_old_activity_and_inflight_approval(
    managed_v2_shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, client, runtime, _probe, _settings = managed_v2_shell()
    _select_v2_thread(window, client)
    monkeypatch.setattr(window.activity_pane.process_monitor, "refresh_processes", lambda: None)
    client.result("selection:1:status", _v2_pending_status())
    assert window._activity_state.rows
    assert window.activity_pane.command_output.panels
    assert window.activity_pane.process_monitor.record_count
    window.execution_details_button.click()
    assert window.execution_details_dialog.isVisible()
    window.pending_approval_widget.approval_buttons["accept"].click()
    old_key = client.approval_requests[0][3]

    old_generation = runtime._bridge_generation
    runtime._bridge_generation += 1
    window._on_selection_bridge_generation_changed(old_generation, runtime._bridge_generation)

    assert window._activity_state.thread_id is None
    assert not window._activity_state.rows
    assert window.pending_approval_widget.isHidden()
    assert window.activity_pane.command_output.panels == {}
    assert window.activity_pane.process_monitor.record_count == 0
    assert window.execution_details_dialog.isVisible()
    assert window.activity_pane.state_label.text() == "Select a thread to view history."
    client.result("selection:1:status", _v2_pending_status(include_activity=False))
    window.pending_approval_widget.approval_buttons["decline"].click()
    new_key = client.approval_requests[-1][3]

    assert new_key != old_key
    client.control_success(old_key)
    assert window._approval_controller.in_flight is not None
    assert window._approval_controller.in_flight.key == new_key


@pytest.mark.parametrize(
    ("outcome", "message"),
    [("success", ""), ("failure", "Approval already resolved")],
)
def test_v2_same_pending_is_not_resent_after_selection_return_and_ack(
    outcome: str, message: str, managed_v2_shell
) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    window.show()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha"}, {"id": "thread-b", "name": "Beta"}]},
    )

    window.thread_pane.thread_selected.emit("thread-a")
    snapshot_a = _v2_pending_status(include_activity=False)
    client.result("selection:1:status", snapshot_a)
    window.pending_approval_widget.approval_buttons["accept"].click()
    (first_token, first_id, _decision, old_key) = client.approval_requests[0]
    assert first_token == "private-test-token"
    assert first_id == "approval-1"

    window.thread_pane.thread_selected.emit("thread-b")
    snapshot_b = _v2_pending_status(
        request_id="approval-b",
        thread_id="thread-b",
        turn_id="turn-b",
        include_activity=False,
    )
    client.result("selection:2:status", snapshot_b)
    assert window.pending_approval_widget.isVisible()
    assert not window.pending_approval_widget.approval_buttons["accept"].isEnabled()

    window.thread_pane.thread_selected.emit("thread-a")
    client.result("selection:3:status", snapshot_a)
    assert window._approval_controller.state.request_id == "approval-1"
    assert not window.pending_approval_widget.approval_buttons["accept"].isEnabled()
    window.pending_approval_widget.approval_buttons["accept"].click()
    assert len(client.approval_requests) == 1

    if outcome == "success":
        client.control_success(old_key)
    else:
        client.control_failure(old_key, message)
    assert window._approval_controller.state.resolved
    assert not window._approval_controller.state.can_resolve
    window.pending_approval_widget.approval_buttons["accept"].click()
    assert len(client.approval_requests) == 1

    latest_status_key = [key for key, path, _query in client.requests if path.endswith("/status")][
        -1
    ]
    client.result(
        latest_status_key,
        _v2_pending_status(
            request_id="approval-a-next",
            thread_id="thread-a",
            turn_id="turn-next",
            include_activity=False,
        ),
    )
    assert window._approval_controller.state.request_id == "approval-a-next"
    assert window.pending_approval_widget.approval_buttons["accept"].isEnabled()
    window.pending_approval_widget.approval_buttons["decline"].click()
    assert len(client.approval_requests) == 2
    assert client.approval_requests[-1][1] == "approval-a-next"


def test_v2_old_selection_ack_does_not_resolve_current_thread_request(managed_v2_shell) -> None:
    window, client, _runtime, _probe, _settings = managed_v2_shell()
    window.show()
    client.result(
        "threads",
        {"threads": [{"id": "thread-a", "name": "Alpha"}, {"id": "thread-b", "name": "Beta"}]},
    )

    window.thread_pane.thread_selected.emit("thread-a")
    client.result("selection:1:status", _v2_pending_status(include_activity=False))
    window.pending_approval_widget.approval_buttons["accept"].click()
    old_key = client.approval_requests[0][3]

    window.thread_pane.thread_selected.emit("thread-b")
    client.result(
        "selection:2:status",
        _v2_pending_status(
            request_id="approval-b",
            thread_id="thread-b",
            turn_id="turn-b",
            include_activity=False,
        ),
    )
    assert not window.pending_approval_widget.approval_buttons["accept"].isEnabled()

    client.control_success(old_key)
    assert window._approval_controller.state.request_id == "approval-b"
    assert not window._approval_controller.state.resolved
    assert window.pending_approval_widget.approval_buttons["accept"].isEnabled()

    window.thread_pane.thread_selected.emit("thread-a")
    client.result("selection:3:status", _v2_pending_status(include_activity=False))
    assert window._approval_controller.state.request_id == "approval-1"
    assert window._approval_controller.state.resolved
    assert not window.pending_approval_widget.approval_buttons["accept"].isEnabled()
    window.pending_approval_widget.approval_buttons["accept"].click()
    assert len(client.approval_requests) == 1

    window.thread_pane.thread_selected.emit("thread-b")
    client.result(
        "selection:4:status",
        _v2_pending_status(
            request_id="approval-b",
            thread_id="thread-b",
            turn_id="turn-b",
            include_activity=False,
        ),
    )
    assert window._approval_controller.state.request_id == "approval-b"
    assert window.pending_approval_widget.approval_buttons["accept"].isEnabled()
    window.pending_approval_widget.approval_buttons["decline"].click()
    assert len(client.approval_requests) == 2
    assert client.approval_requests[-1][1] == "approval-b"


def test_v2_exit_disables_approval_and_cleans_up_open_execution_details(managed_v2_shell) -> None:
    window, client, runtime, _probe, _settings = managed_v2_shell()
    _select_v2_thread(window, client)
    client.result("selection:1:status", _v2_pending_status(include_activity=False))
    window.execution_details_button.click()
    assert window.execution_details_dialog.isVisible()

    window.request_sigint()
    runtime._on_signal_tick()

    assert runtime._closing
    assert runtime._exit_shutdown_pending
    assert client.control_requests == [(runtime._control_token, "control:shutdown")]
    assert window.pending_approval_widget.isHidden()
    assert not window._approval_controller.state.can_resolve

    client.control_success("control:shutdown")
    assert runtime._stop_confirmation_active
    runtime._on_stop_confirmation_confirmed()

    assert runtime._exit_finished
    assert window.execution_details_dialog.isHidden()
    assert window.activity_pane.process_monitor._closed
    assert window.pending_approval_widget.isHidden()
    assert not window._approval_controller.state.can_resolve


def test_v2_workflow_graph_uses_shared_schema2_projection_and_visibility_lifecycle(
    v2_shell_factory,
) -> None:
    from tests.test_console_workflow_execution_projection import (
        CHILD_DEFINITION_ID,
        _event_page,
        _snapshot_payload,
    )

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)

    assert not any(call["kind"] in {"tasks", "events"} for call in calls)
    navigation = _open_v2_workflow_runs(window)
    workspace = window._shell.workflow_page
    assert workspace.graph_tabs.currentIndex() == 0
    assert workspace.graph_tabs.tabText(0) == "Execution graph"
    assert not any(call["kind"] in {"tasks", "events"} for call in calls)

    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "workflow-root", "status": "running"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    detail_call = calls[-1]
    assert detail_call["kind"] == "detail"
    _succeed_v2_workflow_call(
        client,
        detail_call,
        {"workflow_id": "workflow-root", "run_id": "run-01", "status": "running"},
    )
    tasks_call = calls[-1]
    assert tasks_call["kind"] == "tasks"
    assert tasks_call["projection_version"] == 2
    assert workspace.graph_status_label.property("state") == "loading"
    assert workspace.graph_status_label.text() == "Loading execution graph…"

    snapshot_payload = _snapshot_payload()
    snapshot_payload["workflow_status"] = "running"
    _succeed_v2_workflow_call(client, tasks_call, snapshot_payload)
    events_call = calls[-1]
    assert events_call["kind"] == "events"
    assert events_call["after_id"] == 0
    assert events_call["limit"] == 100
    _succeed_v2_workflow_call(client, events_call, _event_page())

    graph = workspace.graph_v2_widget
    assert workspace.graph_status_label.property("state") == "success"
    assert workspace.graph_status_label.text() == "Execution graph loaded."
    assert graph.snapshot is not None
    assert graph.snapshot.root_definition_id == "00000000-0000-4000-8000-000000000001"
    assert graph.snapshot.root_definition_revision == 1
    assert "00000000-0000-4000-8000-000000000001" in workspace.definition_identity_label.text()
    assert "revision 1" in workspace.definition_identity_label.text()
    assert graph.status_label.text().endswith("running")
    assert graph.coverage_label.full_text.startswith("Execution coverage: partial")
    assert graph.coverage_label.toolTip() == graph.coverage_label.full_text
    assert graph.coverage_label.accessibleDescription() == graph.coverage_label.full_text
    assert graph.coverage_label.text().startswith(("Execution coverage: partial", "Cov: partial"))
    assert graph.event_cursor == 1
    assert graph.attempt_selector.currentData() == "attempt-root"
    assert graph.occurrence_table.rowCount() == 1
    assert graph.evidence_list.count() > 0

    child_scope = graph.scope_tree.topLevelItem(0).child(0).child(0)
    assert child_scope is not None
    assert "[0]" in child_scope.text(0)
    graph.scope_tree.setCurrentItem(child_scope)
    child_call = calls[-1]
    assert child_call["kind"] == "definition_graph"
    assert child_call["definition_id"] == CHILD_DEFINITION_ID
    assert child_call["revision"] == 1
    child_definition_graph = {
        "definition_id": CHILD_DEFINITION_ID,
        "revision": 1,
        "etag": '"workflow-definition-v2-' + "a" * 64 + '"',
        "graph": {
            "schema_version": 1,
            "nodes": [
                {
                    "node_id": "/do/0/work",
                    "operation": "call",
                    "order": 0,
                    "parent_scope": "/do",
                    "attributes": {},
                }
            ],
            "edges": [],
        },
    }
    root_scope = graph.scope_tree.topLevelItem(0).child(0)
    assert root_scope is not None
    graph.scope_tree.setCurrentItem(root_scope)
    assert child_call["key"] in aborted
    _succeed_v2_workflow_call(client, child_call, child_definition_graph)
    assert not graph.has_child_graph(CHILD_DEFINITION_ID, 1)
    graph.scope_tree.setCurrentItem(child_scope)
    child_call = calls[-1]
    assert child_call["kind"] == "definition_graph"
    assert child_call["definition_id"] == CHILD_DEFINITION_ID
    assert child_call["revision"] == 1
    _succeed_v2_workflow_call(client, child_call, child_definition_graph)
    child_events = calls[-1]
    assert child_events["kind"] == "events"
    _succeed_v2_workflow_call(client, child_events, _event_page(cursor=1))
    assert graph.selected_scope_identity is not None
    assert graph.selected_scope_identity.execution_id == "child-01"
    assert graph.attempt_selector.currentData() == "attempt-child"
    assert graph.has_child_graph(CHILD_DEFINITION_ID, 1)

    graph.graph_widget.graph_view.scale(1.2, 1.2)
    previous_transform = graph.graph_widget.graph_view.transform()
    previous_snapshot = graph.snapshot
    controller = window._workflow_management_controller
    controller._request_graph_tasks()
    stale_tasks = calls[-1]
    assert stale_tasks["kind"] == "tasks"
    assert workspace.graph_status_label.property("state") == "refreshing"
    assert "previous graph remains visible" in workspace.graph_status_label.text().casefold()
    workspace.set_run_details_expanded(True)
    assert window._workflow_feature.is_graph_active
    assert stale_tasks["key"] not in aborted
    assert workspace.graph_status_label.property("state") == "refreshing"
    assert graph.snapshot is previous_snapshot
    assert graph.event_cursor == 1
    assert graph.has_child_graph(CHILD_DEFINITION_ID, 1)
    _succeed_v2_workflow_call(client, stale_tasks, snapshot_payload)
    refreshed_events = calls[-1]
    assert refreshed_events["kind"] == "events"
    _succeed_v2_workflow_call(client, refreshed_events, _event_page(cursor=1))
    assert graph.snapshot is not None
    assert workspace.graph_status_label.property("state") == "success"
    assert graph.graph_widget.graph_view.transform() == previous_transform
    assert graph.selected_scope_identity is not None
    assert graph.selected_scope_identity.execution_id == "child-01"
    assert graph.has_child_graph(CHILD_DEFINITION_ID, 1)
    workspace.set_run_details_expanded(False)
    assert window._workflow_feature.is_graph_active

    assert len([call for call in calls if call["kind"] == "definition_graph"]) == 2
    assert graph.event_cursor == 1
    assert graph.graph_widget.graph_view.transform() == previous_transform


@pytest.mark.parametrize("destination", ["thread", "definitions", "tray"])
def test_v2_workflow_graph_stops_and_resumes_across_mode_and_window_visibility(
    v2_shell_factory, destination: str
) -> None:
    from tests.test_console_workflow_execution_projection import _event_page, _snapshot_payload

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "workflow-root", "status": "running"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-01", "status": "running"},
    )
    _succeed_v2_workflow_call(client, calls[-1], _snapshot_payload())
    _succeed_v2_workflow_call(client, calls[-1], _event_page())

    controller = window._workflow_management_controller
    workspace = window._shell.workflow_page
    graph = workspace.graph_v2_widget
    previous_snapshot = graph.snapshot
    controller._request_graph_tasks()
    old_tasks = calls[-1]
    assert old_tasks["kind"] == "tasks"

    calls_before_resume = len(calls)
    if destination == "thread":
        window.thread_button.click()
    elif destination == "definitions":
        navigation.back_to_definitions_button.click()
    else:
        window.hide()
    assert old_tasks["key"] in aborted
    assert not window._workflow_feature.is_graph_active
    assert workspace.graph_status_label.property("state") == "stale"
    assert graph.snapshot is previous_snapshot
    _succeed_v2_workflow_call(client, old_tasks, _snapshot_payload())
    assert graph.snapshot is previous_snapshot

    if destination == "thread":
        window.workflow_button.click()
    elif destination == "definitions":
        navigation.set_subpage("runs")
    else:
        window.show()
    assert window._workflow_feature.is_graph_active

    resumed_tasks = None
    for _ in range(5):
        assert calls[-1]["kind"] in {"list", "detail", "tasks"}
        current = calls[-1]
        if current["kind"] == "tasks":
            resumed_tasks = current
            break
        if current["kind"] == "list":
            _succeed_v2_workflow_call(
                client,
                current,
                {"workflows": [{"workflow_id": "workflow-root", "status": "running"}]},
            )
        else:
            _succeed_v2_workflow_call(
                client,
                current,
                {"workflow_id": "workflow-root", "run_id": "run-01", "status": "running"},
            )
    assert resumed_tasks is not None
    assert resumed_tasks["projection_version"] == 2
    assert len([call for call in calls[calls_before_resume:] if call["kind"] == "tasks"]) == 1


@pytest.mark.parametrize("invalidation", ["selection", "readiness", "shutdown"])
def test_v2_workflow_graph_rejects_late_run_epoch_and_closing_responses(
    v2_shell_factory, invalidation: str
) -> None:
    from tests.test_console_workflow_execution_projection import _snapshot_payload

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {
            "workflows": [
                {"workflow_id": "workflow-root", "status": "running"},
                {"workflow_id": "workflow-next", "status": "running"},
            ]
        },
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-01", "status": "running"},
    )
    old_tasks = calls[-1]
    assert old_tasks["kind"] == "tasks"
    controller = window._workflow_management_controller

    if invalidation == "selection":
        navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(1))
        assert controller.snapshot.selected_workflow_id == "workflow-next"
        assert controller.snapshot.in_flight_kind == "detail"
    elif invalidation == "readiness":
        old_epoch = controller.snapshot.epoch
        _make_v2_workflow_ready(runtime, "v2-workflow-token-next")
        assert controller.snapshot.epoch > old_epoch
        assert controller.snapshot.in_flight_kind == "list"
    else:
        controller.shutdown()
        assert controller.snapshot.in_flight_kind is None

    assert old_tasks["key"] in aborted
    _succeed_v2_workflow_call(client, old_tasks, _snapshot_payload())
    assert window._shell.workflow_page.graph_v2_widget.snapshot is None


def test_v2_workflow_detail_run_identity_change_clears_previous_graph_before_refresh(
    v2_shell_factory,
) -> None:
    from tests.test_console_workflow_execution_projection import _event_page, _snapshot_payload

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    rows = {"workflows": [{"workflow_id": "workflow-root", "status": "running"}]}
    _succeed_v2_workflow_call(client, calls[-1], rows)
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-01", "status": "running"},
    )
    _succeed_v2_workflow_call(client, calls[-1], _snapshot_payload())
    _succeed_v2_workflow_call(client, calls[-1], _event_page())
    graph = window._shell.workflow_page.graph_v2_widget
    assert graph.snapshot is not None
    assert graph.snapshot.run_id == "run-01"

    window._workflow_management_controller.refresh()
    _succeed_v2_workflow_call(client, calls[-1], rows)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-02", "status": "running"},
    )
    assert window._shell.workflow_page.run_id_label.text() == "run-02"
    assert graph.snapshot is None
    new_tasks = calls[-1]
    assert new_tasks["kind"] == "tasks"

    payload = _snapshot_payload()

    def replace_run_identity(value: object) -> object:
        if isinstance(value, dict):
            return {key: replace_run_identity(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace_run_identity(item) for item in value]
        return "run-02" if value == "run-01" else value

    _succeed_v2_workflow_call(client, new_tasks, replace_run_identity(payload))
    assert graph.snapshot is not None
    assert graph.snapshot.run_id == "run-02"
    assert calls[-1]["kind"] == "events"
    assert calls[-1]["after_id"] == 0


def test_v2_workflow_graph_falls_back_to_schema1_through_the_shared_controller(
    v2_shell_factory,
) -> None:
    from tests.test_console_workflow_controller import _graph_events, _graph_snapshot

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "workflow-one", "status": "running"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-one", "run_id": "run-one", "status": "running"},
    )
    schema2_call = calls[-1]
    assert schema2_call["kind"] == "tasks"
    assert schema2_call["projection_version"] == 2
    client.workflow_failed.emit(schema2_call["key"], 400, "invalid_query")

    schema1_call = calls[-1]
    assert schema1_call["kind"] == "tasks"
    assert schema1_call["projection_version"] == 1
    schema1_payload = _graph_snapshot("workflow-one", "run-one")
    schema1_payload["root_definition_id"] = "a0f702bf-90f3-4bfe-8246-808130352858"
    schema1_payload["root_definition_revision"] = 1
    _succeed_v2_workflow_call(client, schema1_call, schema1_payload)
    schema1_events = calls[-1]
    assert schema1_events["kind"] == "events"
    assert schema1_events["projection_version"] == 1
    assert schema1_events["after_id"] == 0
    _succeed_v2_workflow_call(
        client,
        schema1_events,
        _graph_events("workflow-one", "run-one", after_id=0),
    )

    workspace = window._shell.workflow_page
    assert window._workflow_management_controller.snapshot.graph_projection_version == 1
    assert workspace.graph_stack.currentWidget() is workspace.graph_widget
    assert workspace.graph_widget.snapshot_identity == (
        "workflow-one",
        "run-one",
        "sha256:" + "1" * 64,
    )
    assert (
        workspace.definition_identity_label.text()
        == "Pinned definition: a0f702bf-90f3-4bfe-8246-808130352858 revision 1"
    )
    assert workspace.graph_widget.node_items == {}

    legacy_identity = workspace.graph_widget.snapshot_identity
    assert legacy_identity is not None
    _make_v2_exit_immediate(runtime)
    runtime._view_callbacks.notify_workflow_readiness()
    assert workspace.graph_widget.snapshot_identity == legacy_identity
    assert workspace.graph_status_label.property("state") == "stale"

    _make_v2_workflow_ready(runtime, "v2-workflow-token-next")
    assert workspace.graph_widget.snapshot_identity is None
    assert window._workflow_management_controller.snapshot.graph_projection_version == 2
    refreshed_list = calls[-1]
    assert refreshed_list["kind"] == "list"
    assert refreshed_list["token"] == "v2-workflow-token-next"
    _succeed_v2_workflow_call(
        client,
        refreshed_list,
        {"workflows": [{"workflow_id": "workflow-one", "status": "running"}]},
    )
    refreshed_detail = calls[-1]
    assert refreshed_detail["kind"] == "detail"
    _succeed_v2_workflow_call(
        client,
        refreshed_detail,
        {"workflow_id": "workflow-one", "run_id": "run-one", "status": "running"},
    )
    refreshed_tasks = calls[-1]
    assert refreshed_tasks["kind"] == "tasks"
    assert refreshed_tasks["projection_version"] == 2


def test_v2_workflow_readiness_generation_rejects_old_child_and_refetches_graph(
    v2_shell_factory,
) -> None:
    from codex_bridge.console.workflow_execution_projection import normalize_definition_graph
    from tests.test_console_workflow_execution_projection import (
        CHILD_DEFINITION_ID,
        _event_page,
        _snapshot_payload,
    )

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime, "v2-workflow-token-one")
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "workflow-root", "status": "running"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-01", "status": "running"},
    )
    first_tasks = calls[-1]
    assert first_tasks["kind"] == "tasks"
    assert first_tasks["projection_version"] == 2
    _succeed_v2_workflow_call(client, first_tasks, _snapshot_payload())
    first_events = calls[-1]
    assert first_events["kind"] == "events"
    terminal_events = _event_page()
    terminal_events["has_more"] = False
    _succeed_v2_workflow_call(client, first_events, terminal_events)

    workspace = window._shell.workflow_page
    graph = workspace.graph_v2_widget
    controller = window._workflow_management_controller
    child_scope = graph.scope_tree.topLevelItem(0).child(0).child(0)
    assert child_scope is not None
    graph.scope_tree.setCurrentItem(child_scope)
    old_child_call = calls[-1]
    assert old_child_call["kind"] == "definition_graph"
    assert old_child_call["definition_id"] == CHILD_DEFINITION_ID
    previous_snapshot = graph.snapshot
    assert previous_snapshot is not None
    assert controller.snapshot.graph_terminal_complete
    previous_child_graph = normalize_definition_graph(
        CHILD_DEFINITION_ID,
        2,
        {
            "definition_id": CHILD_DEFINITION_ID,
            "revision": 2,
            "etag": '"workflow-definition-v2-' + "b" * 64 + '"',
            "graph": {
                "schema_version": 1,
                "nodes": [],
                "edges": [],
            },
        },
    )
    assert previous_child_graph is not None
    graph._child_graphs[(CHILD_DEFINITION_ID, 2)] = previous_child_graph
    assert graph.has_child_graph(CHILD_DEFINITION_ID, 2)

    _make_v2_exit_immediate(runtime)
    runtime._view_callbacks.notify_workflow_readiness()
    assert old_child_call["key"] in aborted
    assert graph.snapshot is previous_snapshot
    assert not graph.has_child_graph(CHILD_DEFINITION_ID, 2)
    assert not controller.snapshot.graph_terminal_complete
    assert workspace.graph_status_label.property("state") == "stale"

    child_graph_payload = {
        "definition_id": CHILD_DEFINITION_ID,
        "revision": 1,
        "etag": '"workflow-definition-v2-' + "a" * 64 + '"',
        "graph": {
            "schema_version": 1,
            "nodes": [
                {
                    "node_id": "/do/0/work",
                    "operation": "call",
                    "order": 0,
                    "parent_scope": "/do",
                    "attributes": {},
                }
            ],
            "edges": [],
        },
    }
    _succeed_v2_workflow_call(client, old_child_call, child_graph_payload)
    assert not graph.has_child_graph(CHILD_DEFINITION_ID, 1)

    _make_v2_workflow_ready(runtime, "v2-workflow-token-two")
    assert graph.snapshot is None
    assert controller.snapshot.graph_projection_version == 2
    refreshed_list = calls[-1]
    assert refreshed_list["kind"] == "list"
    assert refreshed_list["token"] == "v2-workflow-token-two"
    _succeed_v2_workflow_call(
        client,
        refreshed_list,
        {"workflows": [{"workflow_id": "workflow-root", "status": "running"}]},
    )
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-02", "status": "running"},
    )
    refreshed_tasks = calls[-1]
    assert refreshed_tasks["kind"] == "tasks"
    assert refreshed_tasks["projection_version"] == 2
    _succeed_v2_workflow_call(client, refreshed_tasks, _snapshot_payload())
    if calls[-1]["kind"] == "events":
        refreshed_events = calls[-1]
        assert refreshed_events["after_id"] == 0
        _succeed_v2_workflow_call(client, refreshed_events, _event_page())
        child_scope = graph.scope_tree.topLevelItem(0).child(0).child(0)
        assert child_scope is not None
        graph.scope_tree.setCurrentItem(child_scope)
        refreshed_child_call = calls[-1]
    else:
        refreshed_child_call = calls[-1]
    assert refreshed_child_call["kind"] == "definition_graph"
    assert refreshed_child_call["key"] != old_child_call["key"]
    assert refreshed_child_call["token"] == "v2-workflow-token-two"
    _succeed_v2_workflow_call(client, refreshed_child_call, child_graph_payload)
    assert graph.has_child_graph(CHILD_DEFINITION_ID, 1)
    refreshed_events = calls[-1]
    assert refreshed_events["kind"] == "events"
    assert refreshed_events["after_id"] == 0


def test_v2_cleared_run_selection_removes_graph_and_pinned_identity(
    v2_shell_factory,
) -> None:
    from tests.test_console_workflow_execution_projection import _event_page, _snapshot_payload

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "workflow-root", "status": "running"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-01", "status": "running"},
    )
    snapshot = _snapshot_payload()
    snapshot["workflow_status"] = "running"
    _succeed_v2_workflow_call(client, calls[-1], snapshot)
    _succeed_v2_workflow_call(client, calls[-1], _event_page())

    workspace = window._shell.workflow_page
    assert "00000000-0000-4000-8000-000000000001" in workspace.definition_identity_label.text()
    assert workspace.run_id_label.text() == "run-01"
    navigation.workflow_list.setCurrentItem(None)

    assert window._workflow_management_controller.snapshot.selected_workflow_id is None
    assert workspace.run_id_label.text() == ""
    assert workspace.definition_identity_label.text() == "Pinned definition: not available"
    assert workspace.graph_v2_widget.snapshot is None
    assert workspace.graph_status_label.property("state") == "empty"
    assert workspace.graph_status_label.text() == "Select a run to view its execution graph."


@pytest.mark.parametrize("language", ["en", "ja-JP"])
def test_v2_workflow_run_graph_tabs_fit_narrow_layout_and_localize(
    v2_shell_factory, language: str
) -> None:
    settings = FakeSettings()
    settings.values["language"] = language
    window, client, runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.resize(420, 540)
    window.show()
    _make_v2_workflow_ready(runtime)
    _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(client, calls[-1], {"workflows": []})
    _application().processEvents()

    workspace = window._shell.workflow_page
    workspace.show_execution_schema(2)
    expected = ("Details", "Result") if language == "en" else ("詳細", "結果")
    assert workspace.graph_tabs.count() == 1
    assert workspace.graph_tabs.tabBar().isHidden()
    assert tuple(workspace.run_details_tabs.tabText(index) for index in range(2)) == expected
    assert workspace.run_details_panel.isHidden()
    assert workspace.graph_tabs.isVisible()
    assert workspace.graph_tabs.width() > 0
    assert workspace.graph_v2_widget.isVisible()
    assert workspace.graph_v2_widget.width() > 0
    assert workspace.graph_status_label.text()
    workspace.run_details_toggle_button.click()
    assert workspace.run_details_panel.isVisible()
    assert workspace.graph_tab_active


@pytest.mark.parametrize("language", ["en", "ja-JP"])
@pytest.mark.parametrize("size", [(1_280, 800), (900, 600), (420, 540)])
def test_v2_workflow_graph_layout_prioritizes_viewport_and_keeps_inspector_reachable(
    v2_shell_factory, size: tuple[int, int], language: str
) -> None:
    from PySide6.QtWidgets import QGridLayout, QLabel, QSplitter

    from tests.test_console_workflow_execution_projection import _event_page, _snapshot_payload

    settings = FakeSettings()
    settings.values["language"] = language
    window, client, runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.resize(*size)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "workflow-root", "status": "running"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-01", "status": "running"},
    )
    snapshot = _snapshot_payload()
    snapshot["workflow_status"] = "running"
    _succeed_v2_workflow_call(client, calls[-1], snapshot)
    _succeed_v2_workflow_call(client, calls[-1], _event_page())

    if size[0] <= 420:
        window.navigation_toggle_button.click()
    _application().processEvents()

    workspace = window._shell.workflow_page
    graph = workspace.graph_v2_widget
    splitters = graph.findChildren(QSplitter)
    assert any(splitter.orientation() == Qt.Orientation.Vertical for splitter in splitters)
    assert workspace.run_page.findChild(QLabel, "v2WorkflowDetailHeading") is None
    assert not any(label.text() == "Result" for label in workspace.result_page.findChildren(QLabel))
    assert graph.detail_tabs.isHidden()
    graph.set_details_expanded(True)
    assert graph.detail_tabs.isVisible()
    assert graph.detail_tabs.width() >= graph.graph_widget.width() - 4
    header = workspace.run_page.findChild(QGridLayout)
    assert header is not None
    expected_header_titles = (
        ("Workflow ID", "Status", "Run ID", "Definition")
        if language == "en"
        else ("ワークフローID", "状態", "Run ID", "定義")
    )
    header_labels = {
        label.text(): label
        for label in workspace.run_page.findChildren(QLabel)
        if label.text() in expected_header_titles
    }
    assert set(header_labels) == set(expected_header_titles)
    header_rows = [
        header.getItemPosition(header.indexOf(header_labels[title]))[0]
        for title in expected_header_titles
    ]
    assert header_rows == ([0, 1, 2, 3] if size[0] <= 420 else [0, 0, 0, 1])
    minimum_graph_width = {1_280: 480, 900: 240, 420: 160}[size[0]]
    assert graph.graph_widget.width() >= minimum_graph_width
    minimum_graph_height = {1_280: 240, 900: 120, 420: 40}[size[0]]
    assert graph.graph_widget.graph_view.height() >= minimum_graph_height
    tooltip_prefix = (
        "Execution coverage: partial" if language == "en" else "実行証跡coverage: partial"
    )
    assert graph.coverage_label.toolTip().startswith(tooltip_prefix)
    assert graph.coverage_label.accessibleDescription() == graph.coverage_label.toolTip()
    if size[0] <= 420:
        assert not graph.status_label.isVisible()
        assert not graph.freshness_label.isVisible()
        assert graph.coverage_label.isVisible()
        compact_coverage = "Cov: partial" if language == "en" else "証跡: partial"
        assert graph.coverage_label.full_text == graph.coverage_label.toolTip()
        assert not graph.coverage_label.wordWrap()
        assert graph.coverage_label.text() == compact_coverage
        assert (
            graph.coverage_label.fontMetrics().horizontalAdvance(compact_coverage)
            <= graph.coverage_label.contentsRect().width()
        )
        assert graph.details_toggle_button.isVisible()
        assert graph.details_toggle_button.text() == ("Details" if language == "en" else "詳細")
        expected_details_name = (
            "Hide graph evidence" if language == "en" else "実行グラフの証跡を閉じる"
        )
        assert graph.details_toggle_button.accessibleName() == expected_details_name
        assert graph.details_toggle_button.toolTip() == expected_details_name
        assert (
            graph.coverage_label.geometry().right() < graph.details_toggle_button.geometry().left()
        )


def test_v2_workflow_graph_reports_unknown_schema_without_drawing_nodes(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "run-unsupported", "status": "running"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "run-unsupported", "run_id": "run-unsupported-1", "status": "running"},
    )
    tasks_call = calls[-1]
    assert tasks_call["kind"] == "tasks"
    _succeed_v2_workflow_call(
        client,
        tasks_call,
        {
            "schema_version": 3,
            "workflow_id": "run-unsupported",
            "run_id": "run-unsupported-1",
        },
    )

    workspace = window._shell.workflow_page
    assert workspace.graph_status_label.property("state") == "unsupported"
    assert "schema is unsupported" in workspace.graph_status_label.text().casefold()
    assert workspace.graph_v2_widget.snapshot is None
    assert workspace.graph_widget.snapshot_identity is None
    assert workspace.graph_v2_widget.graph_widget.node_items == {}


def test_v2_workflow_graph_sync_request_rejection_shows_failure_independently(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    client.get_control_workflow_tasks = lambda *_args, **_kwargs: False
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "run-done", "status": "succeeded"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "run-done", "run_id": "run-done-1", "status": "succeeded"},
    )
    result_call = calls[-1]
    assert result_call["kind"] == "result"
    _succeed_v2_workflow_call(client, result_call, {"result": {"value": "completed"}})

    workspace = window._shell.workflow_page
    controller = window._workflow_management_controller
    assert controller.snapshot.in_flight_kind is None
    assert workspace.graph_status_label.property("state") == "failed"
    assert "request is invalid" in workspace.graph_status_label.text().casefold()
    assert workspace.detail_status_label.property("state") == "success"
    assert workspace.result_status_label.property("state") == "success"
    assert workspace.graph_v2_widget.snapshot is None


def test_v2_workflow_graph_event_reset_retry_truncation_and_terminal_completion(
    v2_shell_factory,
) -> None:
    from tests.test_console_workflow_execution_projection import _event_page, _snapshot_payload

    window, client, runtime, _probe, _settings = v2_shell_factory()
    calls, _aborted = _instrument_v2_workflow_client(client)
    window.show()
    _make_v2_workflow_ready(runtime)
    navigation = _open_v2_workflow_runs(window)
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflows": [{"workflow_id": "workflow-root", "status": "succeeded"}]},
    )
    navigation.workflow_list.setCurrentItem(navigation.workflow_list.topLevelItem(0))
    _succeed_v2_workflow_call(
        client,
        calls[-1],
        {"workflow_id": "workflow-root", "run_id": "run-01", "status": "succeeded"},
    )
    result_call = calls[-1]
    assert result_call["kind"] == "result"
    _succeed_v2_workflow_call(client, result_call, {"result": {"final_text": "done"}})
    tasks_call = calls[-1]
    assert tasks_call["kind"] == "tasks"
    snapshot_payload = _snapshot_payload()
    snapshot_payload["workflow_status"] = "succeeded"
    _succeed_v2_workflow_call(client, tasks_call, snapshot_payload)
    first_events = calls[-1]
    assert first_events["kind"] == "events"
    assert first_events["after_id"] == 0

    base_page = _event_page()
    base_event = base_page["events"][0]
    assert isinstance(base_event, dict)

    def page_with_events(*, truncated: bool) -> dict[str, object]:
        events = [
            {**base_event, "event_id": event_id, "sequence": event_id} for event_id in range(1, 9)
        ]
        return {
            **base_page,
            "events": events,
            "next_after_id": 8,
            "latest_event_id": 8,
            "has_more": False,
            "truncated": truncated,
            "retry_pending": False,
            "reset_required": False,
            "retry_after_id": None,
        }

    partial_page = page_with_events(truncated=False)
    partial_page.update({"events": page_with_events(truncated=False)["events"][:4]})
    partial_page.update({"next_after_id": 4, "has_more": True})
    _succeed_v2_workflow_call(client, first_events, partial_page)
    graph = window._shell.workflow_page.graph_v2_widget
    assert graph.event_cursor == 4
    assert not window._workflow_management_controller.snapshot.graph_terminal_complete

    controller = window._workflow_management_controller
    controller._request_graph_events("workflow-root")
    reset_call = calls[-1]
    assert reset_call["kind"] == "events"
    assert reset_call["after_id"] == 4
    reset_page = _event_page(cursor=4)
    reset_page.update(
        {
            "events": [],
            "next_after_id": 4,
            "latest_event_id": 8,
            "has_more": False,
            "reset_required": True,
            "retry_pending": True,
            "retry_after_id": 2,
        }
    )
    _succeed_v2_workflow_call(client, reset_call, reset_page)
    assert graph.reset_required
    assert graph.retry_pending
    assert graph.event_cursor == 2

    controller._request_graph_events("workflow-root")
    retry_call = calls[-1]
    assert retry_call["kind"] == "events"
    assert retry_call["after_id"] == 2
    retry_page = _event_page(cursor=2)
    retry_page.update({"has_more": False, "retry_pending": True})
    _succeed_v2_workflow_call(client, retry_call, retry_page)
    assert graph.retry_pending
    assert graph.event_cursor == 2

    graph.refresh_events_button.click()
    truncated_call = calls[-1]
    assert truncated_call["kind"] == "events"
    assert truncated_call["after_id"] == 0
    _succeed_v2_workflow_call(client, truncated_call, page_with_events(truncated=True))
    assert graph.event_cursor == 8
    assert graph.snapshot is not None and graph.snapshot.truncated is False
    assert not controller.snapshot.graph_terminal_complete

    graph.refresh_events_button.click()
    complete_call = calls[-1]
    assert complete_call["kind"] == "events"
    assert complete_call["after_id"] == 0
    _succeed_v2_workflow_call(client, complete_call, page_with_events(truncated=False))
    assert graph.event_cursor == 8
    assert controller.snapshot.graph_terminal_complete
    completed_call_count = len(calls)
    controller._request_graph_tasks()
    assert len(calls) == completed_call_count


def _runtime_details_dialog(window: QWidget) -> QDialog | None:
    dialogs = window.findChildren(QDialog, "v2RuntimeDetailsDialog")
    return dialogs[0] if len(dialogs) == 1 else None


def test_v2_status_header_and_menu_reuse_one_runtime_dialog_and_refresh_only_runtime(
    v2_shell_factory,
) -> None:
    window, client, _runtime, _probe, _settings = v2_shell_factory(
        quit_application=lambda: None,
    )
    window.show()
    _application().processEvents()
    requests_before = list(client.requests)
    timers_before = len(window.findChildren(QTimer))

    QTest.keyClick(window.connection_status_label, Qt.Key.Key_Space)
    _application().processEvents()

    dialog = _runtime_details_dialog(window)
    assert dialog is not None, "the connection status control should open Runtime details"
    assert not dialog.isModal()
    assert len(window.findChildren(QTimer)) == timers_before
    assert client.requests == requests_before

    runtime_action = next(
        (action for action in window._settings_menu.actions() if action.data() == "runtime"),
        None,
    )
    assert runtime_action is not None and runtime_action.isEnabled()
    runtime_action.trigger()
    _application().processEvents()
    assert _runtime_details_dialog(window) is dialog
    assert len(window.findChildren(QTimer)) == timers_before

    dialog.refresh_button.click()
    assert [(path, key) for key, path, _query in client.requests[len(requests_before) :]] == [
        ("/healthz", "health:0"),
        ("/ui-api/status", "bridge-status:0"),
    ]
    assert client.json_posts == []
    assert client.workflow_definition_calls == []


def test_v2_common_menu_enables_current_ui6_actions_and_preserves_settings(
    v2_shell_factory,
) -> None:
    window, _client, _runtime, _probe, _settings = v2_shell_factory()
    actions = {
        str(action.data()): action
        for action in window._settings_menu.actions()
        if action.data() is not None
    }

    assert actions["runtime"].isEnabled()
    assert actions["account"].isEnabled()
    assert actions["usage"].isEnabled()
    assert actions["diagnostics"].isEnabled()
    assert actions["codex-update"].isEnabled()
    assert actions["settings"].isEnabled()
    assert "later UI6 phase" not in actions["diagnostics"].toolTip()
    assert "later UI6 phase" not in actions["codex-update"].toolTip()

    menu_actions = [
        action for action in window._settings_menu.actions() if not action.isSeparator()
    ]
    enabled_titles = {action.text() for action in menu_actions if action.isEnabled()}
    assert "Exit" in enabled_titles
    settings_menu = actions["settings"].menu()
    assert settings_menu is not None
    settings_actions = {
        str(action.data()): action
        for action in settings_menu.actions()
        if action.data() is not None
    }
    assert {"open-settings-file", "open-settings-folder", "reload-settings", "apply-settings"} <= (
        set(settings_actions)
    )
    assert not settings_actions["apply-settings"].isEnabled()
    assert any(
        action.menu() is not None and "Language" in action.text()
        for action in settings_menu.actions()
    )
    assert any(
        action.menu() is not None and "Screen version" in action.text()
        for action in settings_menu.actions()
    )
    assert any(
        action.menu() is not None and "Appearance" in action.text()
        for action in settings_menu.actions()
    )
    assert any(action.text() == "Notification settings" for action in settings_menu.actions())
    developer_menu = next(
        action.menu()
        for action in settings_menu.actions()
        if action.menu() is not None and action.text() == "Developer"
    )
    token_action = next(
        action for action in developer_menu.actions() if action.data() == "control-token"
    )
    assert not token_action.isEnabled()


def test_v2_diagnostics_menu_and_runtime_detail_reuse_one_on_demand_dialog(
    v2_shell_factory,
) -> None:
    reader = FakeDiagnosticsReader(
        [["[Bridge stdout] first", "[Bridge stderr] warning"], ["[Bridge stdout] reopened"]]
    )
    window, _client, _runtime, _probe, _settings = v2_shell_factory(diagnostics_reader=reader)
    timer_count = len(window.findChildren(QTimer))
    action = next(item for item in window._settings_menu.actions() if item.data() == "diagnostics")
    assert action.isEnabled()

    action.trigger()
    _application().processEvents()
    feature = window._diagnostics_feature
    dialog = feature.dialog
    assert dialog is not None and not dialog.isModal() and dialog.isVisible()
    assert len(window.findChildren(QTimer)) == timer_count
    assert reader.polls == 1 and reader.resets == 1
    assert dialog.text_view.isReadOnly()
    assert dialog.text_view.document().blockCount() == 2

    action.trigger()
    _application().processEvents()
    assert feature.dialog is dialog
    assert reader.polls == 1 and reader.resets == 1

    dialog.filter_combo.setCurrentIndex(2)
    assert dialog.text_view.toPlainText() == "[Bridge stderr] warning"
    dialog.clear_button.click()
    assert dialog.text_view.toPlainText() == ""
    assert reader.resets == 1

    runtime_action = next(
        item for item in window._settings_menu.actions() if item.data() == "runtime"
    )
    runtime_action.trigger()
    runtime_dialog = _runtime_details_dialog(window)
    assert runtime_dialog is not None
    runtime_dialog.diagnostics_button.click()
    _application().processEvents()
    assert feature.dialog is dialog and dialog.isVisible()
    assert len(window.findChildren(QDialog, "v2DiagnosticsDialog")) == 1

    window._hide_auxiliary_windows_for_tray()
    assert not dialog.isVisible()
    assert not window._timers.diagnostics_timer.isActive()
    feature.on_timeout()
    assert reader.polls == 1

    feature.open()
    assert feature.dialog is dialog and dialog.isVisible()
    assert reader.polls == 2 and reader.resets == 2
    dialog.close()
    assert not window._timers.diagnostics_timer.isActive()
    feature.on_timeout()
    assert reader.polls == 2


def test_v2_diagnostics_view_caps_history_and_preserves_scroll(v2_shell_factory) -> None:
    batches = [
        [f"[Bridge stdout] line {index}" for index in range(start, start + 256)]
        for start in range(0, 2048, 256)
    ]
    reader = FakeDiagnosticsReader(batches)
    window, _client, _runtime, _probe, _settings = v2_shell_factory(diagnostics_reader=reader)
    window.show()
    _application().processEvents()
    action = next(item for item in window._settings_menu.actions() if item.data() == "diagnostics")
    action.trigger()
    _application().processEvents()
    feature = window._diagnostics_feature
    dialog = feature.dialog
    assert dialog is not None

    for _ in range(7):
        feature.on_timeout()
    _application().processEvents()

    assert dialog.text_view.document().blockCount() == 2000
    assert dialog.text_view.toPlainText().splitlines()[0] == "[Bridge stdout] line 48"
    scrollbar = dialog.text_view.verticalScrollBar()
    scrollbar.setValue(0)
    reader.batches.append(["[Bridge stdout] later"])
    feature.on_timeout()
    _application().processEvents()
    assert dialog.text_view.document().blockCount() == 2000
    assert scrollbar.value() == 0


def test_v2_diagnostics_reader_failure_isolated_from_runtime(v2_shell_factory) -> None:
    reader = FakeDiagnosticsReader([OSError("temporary read error"), OSError("still unavailable")])
    window, _client, runtime, _probe, _settings = v2_shell_factory(diagnostics_reader=reader)
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    before = runtime.snapshot()
    window.show()
    _application().processEvents()

    action = next(item for item in window._settings_menu.actions() if item.data() == "diagnostics")
    action.trigger()
    feature = window._diagnostics_feature
    dialog = feature.dialog
    assert dialog is not None
    feature.on_timeout()

    assert reader.polls == 2
    assert dialog.text_view.toPlainText() == ""
    assert runtime.snapshot() == before


def test_v2_diagnostics_timeout_is_ignored_after_exit_starts(v2_shell_factory) -> None:
    reader = FakeDiagnosticsReader([["[Bridge stdout] before exit"]])
    window, _client, runtime, _probe, _settings = v2_shell_factory(diagnostics_reader=reader)
    feature = window._diagnostics_feature
    feature.open()
    assert reader.polls == 1
    assert window._timers.diagnostics_timer.isActive()
    assert runtime._exit_callbacks is not None
    runtime._exit_callbacks = replace(runtime._exit_callbacks, prepare_exit=None)
    runtime._begin_exit()

    assert runtime._closing
    assert not window._timers.diagnostics_timer.isActive()
    feature.on_timeout()
    assert reader.polls == 1


@pytest.mark.parametrize("hide_path", ["reject", "direct-hide"], ids=["esc-reject", "hide"])
def test_v2_diagnostics_stops_polling_for_reject_and_direct_hide(
    v2_shell_factory, hide_path: str
) -> None:
    reader = FakeDiagnosticsReader([["[Bridge stdout] first"], ["[Bridge stdout] reopened"]])
    window, _client, _runtime, _probe, _settings = v2_shell_factory(diagnostics_reader=reader)
    feature = window._diagnostics_feature
    feature.open()
    dialog = feature.dialog
    assert dialog is not None
    assert reader.polls == 1 and reader.resets == 1
    assert window._timers.diagnostics_timer.isActive()

    feature.open()
    assert feature.dialog is dialog
    assert reader.polls == 1 and reader.resets == 1

    if hide_path == "reject":
        dialog.reject()
    else:
        dialog.hide()

    assert not dialog.isVisible()
    assert not window._timers.diagnostics_timer.isActive()
    feature.on_timeout()
    assert reader.polls == 1

    feature.open()
    assert feature.dialog is dialog and dialog.isVisible()
    assert window._timers.diagnostics_timer.isActive()
    assert reader.polls == 2 and reader.resets == 2
    feature.open()
    assert reader.polls == 2 and reader.resets == 2


def test_v2_codex_update_menu_and_runtime_detail_share_manual_update_dialog(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    window.show()
    _application().processEvents()
    feature = window._codex_update_feature
    action = next(item for item in window._settings_menu.actions() if item.data() == "codex-update")
    assert action.isEnabled()
    action.trigger()
    _application().processEvents()
    dialog = feature.dialog
    assert dialog is not None and not dialog.isModal() and dialog.isVisible()
    assert dialog.status_label.text() == "Unavailable"
    assert not dialog.check_button.isEnabled()

    resolution = CodexResolution("C:/Codex/codex.exe", "1.2.3", "path")
    codex_probe.result(resolution)
    assert dialog.current_version_value.text() == "1.2.3"
    assert dialog.current_source_value.text() == "path"
    assert dialog.current_path_value.text() == "C:/Codex/codex.exe"

    runtime_action = next(
        item for item in window._settings_menu.actions() if item.data() == "runtime"
    )
    runtime_action.trigger()
    runtime_dialog = _runtime_details_dialog(window)
    assert runtime_dialog is not None
    runtime_dialog.codex_update_button.click()
    _application().processEvents()
    assert feature.dialog is dialog
    assert len(window.findChildren(QDialog, "v2CodexUpdateDialog")) == 1

    dialog.check_button.click()
    assert update_probe.check_calls == [resolution]
    assert dialog.status_label.text() == "Checking…"
    update_probe.result(
        CodexUpdateInfo("1.2.3", "1.4.0", "ok", "codex update", "2030-01-02", "1.2.3")
    )
    assert dialog.latest_version_value.text() == "1.4.0"
    assert dialog.status_label.text() == "Update available"
    assert dialog.banner_label.isVisible()
    assert dialog.update_button.isEnabled()

    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: next(answers))
    dialog.update_button.click()
    assert update_probe.update_calls == []
    assert dialog.status_label.text() == "Update available"
    dialog.update_button.click()
    assert update_probe.update_calls == [resolution]
    assert dialog.status_label.text() == "Updating…"
    update_probe.update_success()
    assert dialog.status_label.text() == "Update completed; restart required"
    assert not dialog.update_button.isEnabled()


def test_v2_codex_update_auto_check_uses_ready_timer_once(v2_shell_factory) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    resolution = CodexResolution("C:/Codex/codex.exe", "1.2.3", "path")
    codex_probe.result(resolution)
    codex_probe.result(resolution)
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._schedule_codex_update_auto_check()
    runtime._schedule_codex_update_auto_check()

    timer = window._timers.codex_update_auto_timer
    assert timer.isActive()
    assert timer.interval() == 5_000
    timer.timeout.emit()
    timer.timeout.emit()

    assert update_probe.check_calls == [resolution]
    assert window._codex_update_feature.controller.auto_check_started


def test_v2_codex_update_auto_check_schedules_when_resolution_arrives_after_ready(
    v2_shell_factory,
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._schedule_codex_update_auto_check()

    timer = window._timers.codex_update_auto_timer
    assert not timer.isActive()
    resolution = CodexResolution("C:/Codex/codex.exe", "1.2.3", "path")
    codex_probe.result(resolution)
    codex_probe.result(resolution)

    assert timer.isActive()
    assert timer.interval() == 5_000
    timer.timeout.emit()
    timer.timeout.emit()

    assert update_probe.check_calls == [resolution]
    assert window._codex_update_feature.controller.auto_check_started


@pytest.mark.parametrize("closing", [False, True], ids=["not-ready", "closing"])
def test_v2_codex_update_resolution_does_not_schedule_before_ready_or_during_exit(
    v2_shell_factory, closing: bool
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    runtime._closing = closing
    try:
        codex_probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))

        assert not window._timers.codex_update_auto_timer.isActive()
        assert update_probe.check_calls == []
    finally:
        runtime._closing = False


def test_v2_codex_update_check_result_is_ignored_after_resolution_changes(
    v2_shell_factory,
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, _runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    feature = window._codex_update_feature
    feature.open()
    dialog = feature.dialog
    assert dialog is not None
    original = CodexResolution("C:/Codex/old.exe", "1.2.3", "path")
    replacement = CodexResolution("C:/Codex/new.exe", "2.0.0", "path")
    codex_probe.result(original)
    dialog.check_button.click()
    feature.controller.check_codex_updates()
    assert update_probe.check_calls == [original]
    codex_probe.result(replacement)
    update_probe.result(CodexUpdateInfo("1.2.3", "1.4.0", "ok", "codex update", None, "1.2.3"))

    assert dialog.current_version_value.text() == "2.0.0"
    assert dialog.latest_version_value.text() == "Not checked"
    assert dialog.status_label.text() == "Not checked"
    assert not dialog.banner_label.isVisible()
    assert not dialog.update_button.isEnabled()


def test_v2_codex_update_confirmation_rechecks_resolution_identity(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, _runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    feature = window._codex_update_feature
    feature.open()
    dialog = feature.dialog
    assert dialog is not None
    original = CodexResolution("C:/Codex/old.exe", "1.2.3", "path")
    replacement = CodexResolution("C:/Codex/new.exe", "2.0.0", "path")
    codex_probe.result(original)
    update_probe.result(CodexUpdateInfo("1.2.3", "1.4.0", "ok", "codex update", None, "1.2.3"))

    def switch_resolution(*_args: object) -> QMessageBox.StandardButton:
        codex_probe.result(replacement)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", switch_resolution)
    dialog.update_button.click()

    assert update_probe.update_calls == []
    assert dialog.current_version_value.text() == "2.0.0"
    assert dialog.status_label.text() == "Not checked"
    assert not dialog.update_button.isEnabled()


def test_v2_codex_update_unavailable_and_check_failure_are_visible(
    v2_shell_factory,
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, _runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    feature = window._codex_update_feature
    feature.open()
    dialog = feature.dialog
    assert dialog is not None
    resolution = CodexResolution("C:/Codex/codex.exe", "1.2.3", "path")
    codex_probe.result(resolution)
    update_probe.result(CodexUpdateInfo("1.2.3", "1.4.0", "ok", "manual", None, "1.2.3"))
    assert dialog.latest_version_value.text() == "1.4.0"
    assert dialog.status_label.text() == "Update installation unavailable"
    assert dialog.banner_label.isVisible()
    assert not dialog.update_button.isEnabled()

    dialog.check_button.click()
    update_probe.failure()
    assert dialog.status_label.text() == "Unavailable"
    assert dialog.message_label.text() == "Codex update check failed"
    assert not dialog.banner_label.isVisible()

    codex_probe.failure("Codex version could not be verified")
    assert dialog.current_version_value.text() == "Unavailable"
    assert dialog.current_path_value.text() == "Unavailable"
    assert dialog.latest_version_value.text() == "Unavailable"
    assert dialog.status_label.text() == "Unavailable"
    assert dialog.message_label.text() == "Codex version could not be verified"
    assert not dialog.check_button.isEnabled()


def test_v2_codex_update_failure_keeps_candidate_available_for_retry(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, _runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    feature = window._codex_update_feature
    feature.open()
    dialog = feature.dialog
    assert dialog is not None
    resolution = CodexResolution("C:/Codex/codex.exe", "1.2.3", "path")
    codex_probe.result(resolution)
    update_probe.result(CodexUpdateInfo("1.2.3", "1.4.0", "ok", "codex update", None, "1.2.3"))
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)

    dialog.update_button.click()
    update_probe.update_failure("Codex update failed")

    assert dialog.status_label.text() == "Update failed"
    assert dialog.message_label.text() == "Codex update failed"
    assert dialog.banner_label.isVisible()
    assert dialog.update_button.isEnabled()


def test_v2_codex_update_probe_exceptions_show_existing_failures(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, _runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    feature = window._codex_update_feature
    feature.open()
    dialog = feature.dialog
    assert dialog is not None
    resolution = CodexResolution("C:/Codex/codex.exe", "1.2.3", "path")
    codex_probe.result(resolution)

    update_probe.check_exception = OSError("process start failed")
    dialog.check_button.click()
    assert dialog.status_label.text() == "Unavailable"
    assert dialog.message_label.text() == "Codex update check failed"
    assert dialog.check_button.isEnabled()

    update_probe.check_exception = None
    dialog.check_button.click()
    update_probe.result(CodexUpdateInfo("1.2.3", "1.4.0", "ok", "codex update", None, "1.2.3"))
    update_probe.update_exception = OSError("process start failed")
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    dialog.update_button.click()

    assert dialog.status_label.text() == "Update failed"
    assert dialog.message_label.text() == "Codex update failed"
    assert dialog.banner_label.isVisible()
    assert dialog.update_button.isEnabled()


def test_v2_codex_update_hide_and_cancelled_exit_preserve_running_probe(
    v2_shell_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    feature = window._codex_update_feature
    feature.open()
    dialog = feature.dialog
    assert dialog is not None
    resolution = CodexResolution("C:/Codex/codex.exe", "1.2.3", "path")
    codex_probe.result(resolution)
    update_probe.result(CodexUpdateInfo("1.2.3", "1.4.0", "ok", "codex update", None, "1.2.3"))
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    dialog.update_button.click()
    assert dialog.status_label.text() == "Updating…"
    feature.controller.update_codex()
    assert update_probe.update_calls == [resolution]

    window._hide_auxiliary_windows_for_tray()
    assert not dialog.isVisible()
    assert update_probe.aborts == 0
    assert update_probe.busy
    assert runtime._exit_callbacks is not None
    runtime._exit_callbacks = replace(runtime._exit_callbacks, prepare_exit=lambda: False)
    runtime._begin_exit()

    assert not runtime._closing
    assert update_probe.aborts == 0
    assert dialog.status_label.text() == "Updating…"
    update_probe.update_failure()
    assert dialog.status_label.text() == "Update failed"
    feature.open()
    assert feature.dialog is dialog and dialog.isVisible()


def test_v2_codex_update_exit_aborts_probe_and_ignores_late_signals(
    v2_shell_factory,
) -> None:
    update_probe = FakeCodexUpdateProbe()
    window, _client, runtime, codex_probe, _settings = v2_shell_factory(
        codex_update_probe=update_probe
    )
    feature = window._codex_update_feature
    feature.open()
    dialog = feature.dialog
    assert dialog is not None
    codex_probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    dialog.check_button.click()
    assert dialog.status_label.text() == "Checking…"
    assert runtime._exit_callbacks is not None
    runtime._exit_callbacks = replace(runtime._exit_callbacks, prepare_exit=None)
    runtime._begin_exit()
    before = (
        dialog.latest_version_value.text(),
        dialog.status_label.text(),
        dialog.message_label.text(),
        dialog.update_button.isEnabled(),
    )

    assert update_probe.aborts == 1
    update_probe.result(CodexUpdateInfo("1.2.3", "1.4.0", "ok", "codex update", None, "1.2.3"))
    update_probe.update_failure("late failure")
    assert (
        dialog.latest_version_value.text(),
        dialog.status_label.text(),
        dialog.message_label.text(),
        dialog.update_button.isEnabled(),
    ) == before


@pytest.mark.parametrize("language", ["en", "ja-JP"])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_v2_diagnostics_and_codex_update_dialogs_localize_and_fit_narrow_layout(
    v2_shell_factory, language: str, theme: str
) -> None:
    from codex_bridge.console.i18n import tr

    settings = FakeSettings()
    settings.values["language"] = language
    settings.values["appearance/mode"] = theme
    window, _client, _runtime, _probe, _settings = v2_shell_factory(appearance_settings=settings)
    window.show()
    window.resize(400, 340)
    diagnostics_action = next(
        item for item in window._settings_menu.actions() if item.data() == "diagnostics"
    )
    update_action = next(
        item for item in window._settings_menu.actions() if item.data() == "codex-update"
    )
    diagnostics_action.trigger()
    update_action.trigger()
    _application().processEvents()
    diagnostics_dialog = window._diagnostics_feature.dialog
    update_dialog = window._codex_update_feature.dialog
    assert diagnostics_dialog is not None and not diagnostics_dialog.isModal()
    assert update_dialog is not None and not update_dialog.isModal()
    assert diagnostics_dialog.windowTitle() == tr("Diagnostics")
    assert update_dialog.windowTitle() == tr("Codex update")
    diagnostics_dialog.resize(400, 340)
    update_dialog.resize(400, 340)
    _application().processEvents()
    assert diagnostics_dialog.width() <= 420
    assert update_dialog.width() <= 420
    assert diagnostics_dialog.filter_combo.isVisible()
    assert update_dialog.check_button.isVisible()


def test_v2_account_menu_and_runtime_details_reuse_readonly_account_dialog(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    runtime._runtime_state = "external"
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._control_token = "external-token"
    runtime._view_callbacks.auth_connection_changed(True)
    header_before = window.connection_status_label.text()

    status_requests = [
        (key, path) for key, path, _query in client.requests if path == "/ui-api/account/auth"
    ]
    assert len(status_requests) == 1
    status_key, _ = status_requests[0]
    assert client.control_json_posts == []

    account_action = next(
        action for action in window._settings_menu.actions() if action.data() == "account"
    )
    account_action.trigger()
    dialog = window.account_auth_view.status_dialog
    assert dialog.isVisible()
    assert not dialog.isModal()
    request_count = len(status_requests)
    account_action.trigger()
    assert (
        len([path for _key, path, _query in client.requests if path == "/ui-api/account/auth"])
        == request_count
    )

    client.result(
        status_key,
        {
            "state": "signed_in",
            "account_type": "chatgpt",
            "plan_type": "plus",
            "email": "PRIVATE-EMAIL",
            "user_id": "PRIVATE-USER",
        },
    )
    assert "Account recognized" in window.account_auth_panel.status_label.text()
    assert "plus" in window.account_auth_panel.status_label.text()
    assert "PRIVATE" not in window.account_auth_panel.status_label.text()
    assert window.connection_status_label.text() == header_before
    assert not window.account_auth_panel.login_button.isEnabled()
    assert not window.account_auth_panel.device_button.isEnabled()

    window._runtime_feature.open_runtime_details()
    runtime_dialog = window._runtime_feature.dialog
    assert runtime_dialog is not None
    runtime_dialog.account_button.click()
    assert window.account_auth_view.status_dialog is dialog
    assert dialog.isVisible()

    dialog.close()
    _application().processEvents()
    assert not window._account_auth_controller._poll_timer.isActive()


def test_v2_account_status_replacement_and_failure_do_not_change_bridge_readiness(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    runtime._runtime_state = "external"
    runtime._health_observed = True
    runtime._status_observed = True
    runtime._health_ok = True
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._control_token = "external-token"
    runtime.publish_snapshot()
    header_before = window.connection_status_label.text()

    status_keys = [key for key, path, _query in client.requests if path == "/ui-api/account/auth"]
    assert len(status_keys) == 1
    old_key = status_keys[0]
    runtime._bridge_generation += 1
    runtime.publish_snapshot()
    status_keys = [key for key, path, _query in client.requests if path == "/ui-api/account/auth"]
    assert len(status_keys) == 2
    assert status_keys[-1] != old_key

    client.result(
        old_key,
        {"state": "signed_in", "account_type": "chatgpt", "plan_type": "plus"},
    )
    assert "status unavailable" in window.account_auth_panel.status_label.text()
    assert window.connection_status_label.text() == header_before

    client.failure(status_keys[-1], "account endpoint unavailable")
    assert "status unavailable" in window.account_auth_panel.status_label.text()
    assert window.connection_status_label.text() == header_before
    assert client.control_json_posts == []


@pytest.mark.parametrize("hide_account_dialog", [False, True])
def test_v2_auth_stays_closed_after_exit_notifications_with_ready_snapshot(
    v2_shell_factory,
    hide_account_dialog: bool,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory(
        quit_application=lambda: None,
    )
    window.show()
    runtime._runtime_state = "external"
    runtime._health_observed = True
    runtime._status_observed = True
    runtime._health_ok = True
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._view_callbacks.auth_connection_changed(True)
    status_key = next(
        key for key, path, _query in client.requests if path == "/ui-api/account/auth"
    )
    window._settings_view_binding.show_status()
    assert window._account_auth_controller._poll_timer.isActive()
    if hide_account_dialog:
        window.account_auth_dialog.hide()

    callbacks = runtime._exit_callbacks
    assert callbacks is not None
    runtime.bind_exit_callbacks(replace(callbacks, prepare_exit=lambda: True))
    runtime._begin_exit()

    assert runtime._closing
    assert runtime._exit_finished
    assert runtime._bridge_ready and runtime._app_server_ready
    assert not window._account_auth_controller._poll_timer.isActive()
    reads_before = sum(path == "/ui-api/account/auth" for _key, path, _query in client.requests)
    auth_posts_before = sum(
        path.startswith("/ui-api/control/account/auth/")
        for path, _payload, _token, _key in client.control_json_posts
    )
    assert auth_posts_before == 0

    runtime.publish_snapshot()
    assert (
        sum(path == "/ui-api/account/auth" for _key, path, _query in client.requests)
        == reads_before
    )
    runtime._tunnel.state_changed.emit("ready")
    runtime._view_callbacks.auth_connection_changed(True)
    runtime._view_callbacks.refresh_auth_controls()

    assert (
        sum(path == "/ui-api/account/auth" for _key, path, _query in client.requests)
        == reads_before
    )
    assert (
        sum(
            path.startswith("/ui-api/control/account/auth/")
            for path, _payload, _token, _key in client.control_json_posts
        )
        == auth_posts_before
    )
    assert not window._account_auth_controller._connected
    assert not window._account_auth_controller._poll_timer.isActive()

    status_text_before_late_reply = window.account_auth_panel.status_label.text()
    client.result(
        status_key,
        {"state": "signed_in", "account_type": "chatgpt", "plan_type": "plus"},
    )
    assert window._account_auth_controller._last_status is None
    assert window.account_auth_panel.status_label.text() == status_text_before_late_reply


def test_v2_prepare_exit_cancel_preserves_open_account_status_and_poll(
    v2_shell_factory,
) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    runtime._runtime_state = "external"
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._view_callbacks.auth_connection_changed(True)
    status_key = next(
        key for key, path, _query in client.requests if path == "/ui-api/account/auth"
    )
    window._settings_view_binding.show_status()
    controller = window._account_auth_controller
    assert controller._poll_timer.isActive()
    assert status_key in controller._requests

    callbacks = runtime._exit_callbacks
    assert callbacks is not None
    runtime.bind_exit_callbacks(replace(callbacks, prepare_exit=lambda: False))
    runtime._begin_exit()

    assert not runtime._closing
    assert not runtime._exit_finished
    assert controller._connected
    assert controller._poll_timer.isActive()
    assert status_key in controller._requests
    client.result(
        status_key,
        {"state": "signed_in", "account_type": "chatgpt", "plan_type": "plus"},
    )
    assert controller._last_status is not None
    assert controller._last_status["state"] == "signed_in"


def test_v2_managed_device_login_keeps_secret_local_and_polls_after_tray_hide(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    browser_urls: list[str] = []

    def fake_browser_opener(url) -> bool:
        browser_urls.append(url.toString())
        return False

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_browser_opener)
    window, client, runtime, _probe, _settings = v2_shell_factory()
    assert window._account_auth_controller._browser_opener is fake_browser_opener
    _enable_v2_composer_control(window, client, runtime, monkeypatch)
    runtime._runtime_state = "console_started"
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._refresh_auth_controls()

    refresh = next(
        row for row in client.control_json_posts if row[0] == "/ui-api/control/account/auth/refresh"
    )
    client.control_json_result(
        refresh[3],
        {
            "state": "login_required",
            "revision": 1,
            "login_revision": 0,
            "login_state": "idle",
            "login_result": "none",
        },
    )
    account_action = next(
        action for action in window._settings_menu.actions() if action.data() == "account"
    )
    account_action.trigger()
    status_key = next(
        key for key, path, _query in client.requests if path == "/ui-api/account/auth"
    )
    client.result(
        status_key,
        {
            "state": "login_required",
            "revision": 1,
            "login_revision": 0,
            "login_state": "idle",
            "login_result": "none",
        },
    )

    window.account_auth_panel.device_button.click()
    start = next(
        row
        for row in client.control_json_posts
        if row[0] == "/ui-api/control/account/auth/login/start"
    )
    assert start[1] == {"flow_type": "chatgptDeviceCode"}
    assert start[2] == "private-test-token"
    client.control_json_result(
        start[3],
        {
            "login_id": "PRIVATE-LOGIN-ID",
            "flow_type": "chatgptDeviceCode",
            "login_revision": 1,
            "revision": 2,
            "state": "login_required",
            "login_state": "waiting",
            "login_result": "none",
            "auth_warning": "none",
            "verification_url": "https://auth.openai.com/codex/device",
            "user_code": "PRIVATE-DEVICE-CODE",
        },
    )

    assert browser_urls == ["https://auth.openai.com/codex/device"]
    secret_dialog = window._account_auth_controller._secret_dialogs[-1]
    assert "PRIVATE-DEVICE-CODE" in secret_dialog.text()
    assert "PRIVATE-DEVICE-CODE" not in window.account_auth_panel.status_label.text()
    assert "private-test-token" not in window.account_auth_panel.status_label.text()
    assert window._account_auth_controller._login_pending
    assert window._account_auth_controller._poll_timer.isActive()
    post_start_status_key = [
        key for key, path, _query in client.requests if path == "/ui-api/account/auth"
    ][-1]
    client.result(
        post_start_status_key,
        {
            "state": "login_required",
            "revision": 2,
            "login_revision": 1,
            "login_state": "waiting",
            "login_result": "none",
        },
    )

    window.show()
    window._tray_state.usable = True
    assert window.close() is False
    assert not window.account_auth_dialog.isVisible()
    assert window._account_auth_controller._login_pending
    assert window._account_auth_controller._poll_timer.isActive()
    before_poll = len(
        [path for _key, path, _query in client.requests if path == "/ui-api/account/auth"]
    )
    window._account_auth_controller._poll_timer.timeout.emit()
    after_poll = len(
        [path for _key, path, _query in client.requests if path == "/ui-api/account/auth"]
    )
    assert after_poll == before_poll + 1

    window.account_auth_panel.cancel_button.click()
    cancel = next(
        row
        for row in client.control_json_posts
        if row[0] == "/ui-api/control/account/auth/login/cancel"
    )
    assert cancel[1] == {"login_revision": 1, "login_id": "PRIVATE-LOGIN-ID"}
    assert cancel[2] == "private-test-token"


def test_v2_chatgpt_oauth_url_is_passed_to_fake_opener_only(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    browser_urls: list[str] = []

    def fake_browser_opener(url) -> bool:
        browser_urls.append(url.toString())
        return False

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_browser_opener)
    window, client, runtime, _probe, _settings = v2_shell_factory()
    assert window._account_auth_controller._browser_opener is fake_browser_opener
    _enable_v2_composer_control(window, client, runtime, monkeypatch)
    runtime._runtime_state = "console_started"
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._refresh_auth_controls()

    window.account_auth_panel.login_button.click()
    start = next(
        row
        for row in client.control_json_posts
        if row[0] == "/ui-api/control/account/auth/login/start"
    )
    auth_url = "https://auth.openai.com/oauth/authorize?state=FAKE-STATE"
    client.control_json_result(
        start[3],
        {
            "login_id": "PRIVATE-LOGIN-ID",
            "flow_type": "chatgpt",
            "login_revision": 1,
            "revision": 2,
            "state": "login_required",
            "login_state": "waiting",
            "login_result": "none",
            "auth_warning": "none",
            "auth_url": auth_url,
        },
    )

    assert browser_urls == [auth_url]
    assert window._account_auth_controller._secret_dialogs[-1].text().endswith(auth_url)
    assert all(
        path.startswith("/ui-api/control/account/auth/") for path, *_ in client.control_json_posts
    )
    assert client.json_posts == []


def test_v2_settings_reload_pending_and_prepare_exit_cancel_preserve_candidate(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    from tests.console_main_window_test_support import _config

    base_config = _config()
    config = replace(base_config, explicit_overrides={"console.port": base_config.port})
    window, _client, runtime, _probe, _settings = v2_shell_factory(config=config)
    original = window._config
    candidate = replace(original, port=original.port + 1)
    information: list[tuple[object, ...]] = []
    warnings: list[tuple[object, ...]] = []
    reload_arguments: list[dict[str, object]] = []

    def load_candidate(_cls: type[ConsoleConfig], **kwargs: object) -> ConsoleConfig:
        reload_arguments.append(dict(kwargs))
        return candidate

    monkeypatch.setattr(ConsoleConfig, "from_sources", classmethod(load_candidate))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: information.append(args))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))

    settings_menu = next(
        action.menu() for action in window._settings_menu.actions() if action.data() == "settings"
    )
    actions = {str(action.data()): action for action in settings_menu.actions() if action.data()}
    actions["reload-settings"].trigger()

    assert reload_arguments == [dict(window._settings_action_state.explicit_overrides)]
    assert reload_arguments[0] == {"console.port": base_config.port}
    assert window._settings_action_state.active_config is original
    assert window._settings_action_state.pending_config == candidate
    assert actions["apply-settings"].isEnabled()
    assert "Console UI port" in str(information[-1])

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.Yes,
    )
    assert runtime._exit_callbacks is not None
    runtime.bind_exit_callbacks(replace(runtime._exit_callbacks, prepare_exit=lambda: False))
    actions["apply-settings"].trigger()

    assert not runtime._closing
    assert not runtime._restart_after_settings_apply
    assert runtime._restart_arguments is None
    assert window._settings_action_state.pending_config == candidate

    monkeypatch.setattr(
        ConsoleConfig,
        "from_sources",
        classmethod(lambda cls, **_kwargs: original),
    )
    actions["reload-settings"].trigger()
    assert window._settings_action_state.pending_config is None
    assert not actions["apply-settings"].isEnabled()
    assert window._settings_action_state.active_config is original

    monkeypatch.setattr(
        ConsoleConfig,
        "from_sources",
        classmethod(lambda cls, **_kwargs: candidate),
    )
    actions["reload-settings"].trigger()
    assert window._settings_action_state.pending_config == candidate
    from codex_bridge.console.config import ConsoleConfigurationError

    def reject_candidate(_cls: type[ConsoleConfig], **_kwargs: object) -> ConsoleConfig:
        raise ConsoleConfigurationError("invalid settings")

    monkeypatch.setattr(
        ConsoleConfig,
        "from_sources",
        classmethod(reject_candidate),
    )
    actions["reload-settings"].trigger()
    assert window._settings_action_state.active_config is original
    assert window._settings_action_state.pending_config == candidate
    assert warnings


def test_v2_control_token_requires_managed_ready_state_and_closes_on_rotation(
    v2_shell_factory,
) -> None:
    window, _client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    runtime._runtime_state = "external"
    runtime._bridge_ready = True
    runtime._app_server_ready = True
    runtime._detached_launch_started = False
    runtime._control_token = "external-token"
    runtime._refresh_auth_controls()
    settings_menu = next(
        action.menu() for action in window._settings_menu.actions() if action.data() == "settings"
    )
    developer_menu = next(
        action.menu()
        for action in settings_menu.actions()
        if action.menu() is not None and action.text() == "Developer"
    )
    token_action = next(
        action for action in developer_menu.actions() if action.data() == "control-token"
    )
    assert not token_action.isEnabled()

    runtime._runtime_state = "console_started"
    runtime._detached_launch_started = True
    runtime._control_token = "managed-token"
    runtime._refresh_auth_controls()
    assert token_action.isEnabled()
    token_action.trigger()
    dialog = window._settings_view_binding.control_token_dialog
    assert dialog is not None and dialog.isVisible()
    assert dialog.token_edit.text() == "managed-token"
    assert "managed-token" not in window.connection_status_label.toolTip()
    assert "managed-token" not in window.account_auth_panel.status_label.text()

    runtime._control_token = "rotated-managed-token"
    runtime._refresh_auth_controls()
    assert window._settings_view_binding.control_token_dialog is None
    assert not dialog.isVisible()
    assert dialog.token_edit.text() == ""


def test_v2_settings_open_file_and_folder_use_active_config_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    v2_shell_factory,
) -> None:
    config_path = tmp_path / "console.toml"
    config = replace(ConsoleConfig(allowed_roots=(str(tmp_path),)), config_path=str(config_path))
    window, _client, _runtime, _probe, _settings = v2_shell_factory(config=config)
    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toLocalFile()) or True,
    )

    settings_menu = next(
        action.menu() for action in window._settings_menu.actions() if action.data() == "settings"
    )
    actions = {str(action.data()): action for action in settings_menu.actions() if action.data()}
    actions["open-settings-file"].trigger()
    actions["open-settings-folder"].trigger()

    assert [Path(path) for path in opened] == [config_path, tmp_path]


@pytest.mark.parametrize(
    ("state", "health_ok", "bridge_ready", "app_ready", "tunnel", "header", "detail"),
    (
        ("external", True, True, True, "ready", "● Ready", "Runtime: external"),
        (
            "console_started",
            True,
            True,
            True,
            "ready",
            "● Ready",
            "Runtime: console_started",
        ),
        ("launching", False, False, False, "unavailable", "● Starting", "Runtime: launching"),
        (
            "recovering",
            False,
            False,
            False,
            "unavailable",
            "● Starting",
            "Runtime: recovering managed Bridge",
        ),
        (
            "launch_timed_out",
            False,
            False,
            False,
            "unavailable",
            "● Error",
            "Runtime: launch timed out",
        ),
        (
            "port_conflict",
            False,
            False,
            False,
            "unavailable",
            "● Error",
            "Runtime: Bridge port conflict",
        ),
        (
            "stop_timed_out",
            False,
            False,
            False,
            "unavailable",
            "● Error",
            "Runtime: stop timed out",
        ),
        ("stopped", False, False, False, "stopped", "● Error", "Runtime: stopped"),
    ),
)
def test_v2_runtime_snapshot_keeps_ownership_health_and_transition_states_distinct(
    v2_shell_factory,
    state: str,
    health_ok: bool,
    bridge_ready: bool,
    app_ready: bool,
    tunnel: str,
    header: str,
    detail: str,
) -> None:
    window, _client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _application().processEvents()
    QTest.mouseClick(window.connection_status_label, Qt.MouseButton.LeftButton)
    dialog = _runtime_details_dialog(window)
    assert dialog is not None, "Runtime details should be available from the header"

    runtime._control_token = "private-runtime-token"
    runtime._runtime_state = state
    runtime._health_observed = True
    runtime._status_observed = True
    runtime._health_ok = health_ok
    runtime._bridge_ready = bridge_ready
    runtime._app_server_ready = app_ready
    runtime._launch_in_progress = state == "launching"
    runtime._bridge_transition = state in {"stopping", "restarting"}
    runtime._detached_launch_started = state == "console_started"
    runtime._tunnel.state = tunnel
    runtime._tunnel_state = tunnel
    runtime.publish_snapshot()

    assert window.connection_status_label.text() == header
    runtime_state = dialog.findChild(QLabel, "v2RuntimeStateValue")
    assert runtime_state is not None
    assert runtime_state.text() == detail
    owner = dialog.findChild(QLabel, "v2RuntimeOwnerValue")
    assert owner is not None
    if state == "external":
        assert owner.text() == "External Bridge"
    elif state == "console_started":
        assert owner.text() == "Managed by Console"
    assert "private-runtime-token" not in window.connection_status_label.toolTip()
    for value in dialog.findChildren(QLabel):
        assert "private-runtime-token" not in value.text()
        assert "private-runtime-token" not in value.toolTip()
    if state == "external":
        assert not dialog.stop_bridge_button.isEnabled()
        assert not dialog.restart_bridge_button.isEnabled()


def test_v2_runtime_actions_recheck_bridge_permissions_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    v2_shell_factory,
) -> None:
    window, _client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _application().processEvents()
    QTest.mouseClick(window.connection_status_label, Qt.MouseButton.LeftButton)
    dialog = _runtime_details_dialog(window)
    assert dialog is not None, "Runtime controls should be available from the header"

    lifecycle = runtime._bridge_lifecycle_controller
    starts: list[bool] = []
    transitions: list[tuple[str, bool]] = []
    monkeypatch.setattr(lifecycle, "start_bridge", lambda *, managed=False: starts.append(managed))
    monkeypatch.setattr(
        runtime,
        "_begin_bridge_transition",
        lambda action, *, tunnel_running: transitions.append((action, tunnel_running)),
    )
    monkeypatch.setattr(runtime, "_tunnel_owned_running", lambda: True)

    monkeypatch.setattr(lifecycle, "can_start_bridge", lambda: True)
    runtime.publish_snapshot()
    assert dialog.start_bridge_button.isEnabled()
    monkeypatch.setattr(lifecycle, "can_start_bridge", lambda: False)
    dialog.start_bridge_button.click()
    assert starts == []
    monkeypatch.setattr(lifecycle, "can_start_bridge", lambda: True)
    dialog.start_bridge_button.click()
    assert starts == [False]

    monkeypatch.setattr(lifecycle, "bridge_control_allowed", lambda: True)
    runtime.publish_snapshot()
    assert dialog.stop_bridge_button.isEnabled()
    monkeypatch.setattr(lifecycle, "bridge_control_allowed", lambda: False)
    dialog.stop_bridge_button.click()
    dialog.restart_bridge_button.click()
    assert transitions == []

    monkeypatch.setattr(lifecycle, "bridge_control_allowed", lambda: True)
    dialog.stop_bridge_button.click()
    dialog.restart_bridge_button.click()
    assert transitions == [("stop", True), ("restart", True)]

    retry_calls: list[str] = []
    runtime._codex_resolution = object()
    monkeypatch.setattr(lifecycle, "retry_now", lambda: retry_calls.append("retry"))
    dialog.retry_button.click()
    assert retry_calls == ["retry"]


def test_v2_tunnel_controls_follow_live_action_state_and_existing_signal_paths(
    v2_shell_factory,
) -> None:
    window, _client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _application().processEvents()
    QTest.mouseClick(window.connection_status_label, Qt.MouseButton.LeftButton)
    dialog = _runtime_details_dialog(window)
    assert dialog is not None, "Tunnel controls should be available from Runtime details"
    tunnel = runtime._tunnel
    tunnel.action_state = TunnelActionState(True, True, True)
    tunnel.controls_changed.emit(True, True, True)
    assert dialog.start_tunnel_button.isEnabled()

    tunnel.action_state = TunnelActionState(False, False, False)
    dialog.start_tunnel_button.click()
    assert tunnel.started == 0
    tunnel.controls_changed.emit(False, False, False)
    assert not dialog.stop_tunnel_button.isEnabled()
    assert not dialog.restart_tunnel_button.isEnabled()

    tunnel.action_state = TunnelActionState(True, True, True)
    tunnel.controls_changed.emit(True, True, True)
    dialog.start_tunnel_button.click()
    dialog.stop_tunnel_button.click()
    dialog.restart_tunnel_button.click()
    assert (tunnel.started, tunnel.stopped, tunnel.restarted) == (1, 1, 1)

    runtime._bridge_transition = True
    runtime.publish_snapshot()
    assert not dialog.start_tunnel_button.isEnabled()
    tunnel.message_changed.emit("Tunnel: failed")
    assert window._bottom_status_label.text() == "Tunnel: failed"


def test_v2_runtime_dialog_respects_prepare_exit_cancel_and_cleans_up_on_exit(
    v2_shell_factory,
) -> None:
    window, _client, runtime, _probe, _settings = v2_shell_factory(
        quit_application=lambda: None,
    )
    window.show()
    _application().processEvents()
    QTest.mouseClick(window.connection_status_label, Qt.MouseButton.LeftButton)
    dialog = _runtime_details_dialog(window)
    assert dialog is not None, "Runtime details should be available before exit"
    callbacks = runtime._exit_callbacks
    assert callbacks is not None
    runtime._exit_callbacks = replace(callbacks, prepare_exit=lambda: False)

    runtime._begin_exit()

    assert not runtime._closing
    assert dialog.isVisible()
    runtime._exit_callbacks = callbacks
    runtime._begin_exit()

    assert runtime._exit_finished
    assert not dialog.isVisible()
    assert window._runtime_feature.dialog is None


def test_v2_runtime_refresh_is_disabled_and_ignored_during_closing(v2_shell_factory) -> None:
    window, client, runtime, _probe, _settings = v2_shell_factory()
    window.show()
    _application().processEvents()
    QTest.mouseClick(window.connection_status_label, Qt.MouseButton.LeftButton)
    dialog = _runtime_details_dialog(window)
    assert dialog is not None

    runtime._closing = True
    runtime.publish_snapshot()
    requests_before = list(client.requests)
    assert window.connection_status_label.text() == "● Closing"
    assert not dialog.refresh_button.isEnabled()
    dialog.refresh_button.click()
    window._runtime_feature._refresh_runtime()

    assert client.requests == requests_before
    runtime._closing = False
    runtime.publish_snapshot()
