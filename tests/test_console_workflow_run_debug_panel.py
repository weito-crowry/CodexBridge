from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from codex_bridge.console.i18n import tr
from codex_bridge.console.workflow_run_debug_panel import WorkflowRunDebugPanel


class _Client(QObject):
    workflow_succeeded = Signal(str, int, object)
    workflow_failed = Signal(str, int, str)

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []
        self.request_started = True

    def get_control_workflow_debug_state(
        self, run_id: str, token: str, *, key: str, execution_id: str | None = None
    ) -> bool:
        self.calls.append(
            {
                "method": "GET",
                "run_id": run_id,
                "execution_id": execution_id,
                "token": token,
                "key": key,
            }
        )
        return self.request_started

    def post_control_workflow_debug(
        self,
        run_id: str,
        operation: str,
        token: str,
        payload: dict[str, object],
        *,
        key: str,
        execution_id: str | None = None,
    ) -> bool:
        self.calls.append(
            {
                "method": "POST",
                "operation": operation,
                "run_id": run_id,
                "execution_id": execution_id,
                "token": token,
                "payload": payload,
                "key": key,
            }
        )
        return self.request_started

    def patch_control_workflow_debug_breakpoint(
        self,
        run_id: str,
        breakpoint_id: str,
        token: str,
        payload: dict[str, object],
        *,
        key: str,
        execution_id: str | None = None,
    ) -> bool:
        self.calls.append(
            {
                "method": "PATCH",
                "run_id": run_id,
                "execution_id": execution_id,
                "breakpoint_id": breakpoint_id,
                "token": token,
                "payload": payload,
                "key": key,
            }
        )
        return self.request_started

    def delete_control_workflow_debug_breakpoint(
        self,
        run_id: str,
        breakpoint_id: str,
        token: str,
        payload: dict[str, object],
        *,
        key: str,
        execution_id: str | None = None,
    ) -> bool:
        self.calls.append(
            {
                "method": "DELETE",
                "run_id": run_id,
                "execution_id": execution_id,
                "breakpoint_id": breakpoint_id,
                "token": token,
                "payload": payload,
                "key": key,
            }
        )
        return self.request_started


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _state(
    *,
    run_id: str,
    execution_id: str | None = None,
    state: str = "PAUSED",
    revision: int = 4,
    visit_key: str | None = "visit-1",
    breakpoints: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "run_id": run_id,
        "execution_id": execution_id,
        "target_workflow_id": "dbos-child" if execution_id else "dbos-root",
        "state": state,
        "revision": revision,
        "current_visit_key": visit_key,
        "breakpoints": breakpoints or [],
    }


def _inspection(
    *,
    run_id: str,
    execution_id: str | None = None,
    revision: int = 4,
    visit_key: str = "visit-1",
    pointer: str = "/do/0/agent",
) -> dict[str, object]:
    target_workflow_id = "dbos-child" if execution_id else "dbos-root"
    return {
        "available": True,
        "run_id": run_id,
        "execution_id": execution_id,
        "target_workflow_id": target_workflow_id,
        "visit_key": visit_key,
        "session_revision": revision,
        "identity_sha256": "a" * 64,
        "snapshot_sha256": "b" * 64,
        "data": {
            "node_identity": {
                "execution_id": target_workflow_id,
                "node_pointer": pointer,
                "scope": "do",
            },
            "effective_input": {"value": 7},
            "variables": {"scope": {"count": 2}, "phases": {"operation": {"item": 7}}},
            "control": {"version": 1, "state": {"name": "before_action"}},
        },
    }


def _complete_state(client: _Client, call_index: int, **options: object) -> dict[str, object]:
    call = client.calls[call_index]
    payload = _state(
        run_id=str(call["run_id"]),
        execution_id=call["execution_id"] if isinstance(call["execution_id"], str) else None,
        **options,
    )
    client.workflow_succeeded.emit(str(call["key"]), 200, payload)
    return payload


def _load_paused_run(
    panel: WorkflowRunDebugPanel,
    client: _Client,
    *,
    run_id: str = "run-1",
    execution_id: str | None = None,
) -> None:
    panel.bind(client, lambda: (True, "test-token"))
    panel.select(run_id, execution_id, "/do/0/agent")
    panel.activate(True)
    _complete_state(client, len(client.calls) - 1)
    inspect_call = client.calls[-1]
    client.workflow_succeeded.emit(
        str(inspect_call["key"]),
        200,
        _inspection(run_id=run_id, execution_id=execution_id),
    )


def test_paused_inspection_preview_and_command_keep_visit_revision_semantics() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    marker_updates: list[tuple[object, ...]] = []
    panel.debug_markers_changed.connect(lambda *args: marker_updates.append(args))
    _load_paused_run(panel, client)

    assert panel.input_view.toPlainText().find('"value": 7') >= 0
    assert '"count": 2' in panel.variables_view.toPlainText()
    assert '"version": 1' in panel.control_view.toPlainText()
    assert marker_updates[-1] == ("run-1", None, (), "/do/0/agent")
    assert panel.step_button.isEnabled()
    assert panel.continue_button.isEnabled()

    panel.preview_expression.setText(".value")
    panel.preview_button.click()
    preview_call = client.calls[-1]
    assert preview_call["operation"] == "preview"
    assert preview_call["payload"] == {
        "visit_key": "visit-1",
        "expected_revision": 4,
        "expression": ".value",
    }
    client.workflow_succeeded.emit(
        str(preview_call["key"]),
        200,
        {
            "status": "success",
            "error_code": None,
            "outputs": [7],
            "input_binding": "effective_input",
            "variables_binding": "variables.phases.operation",
        },
    )
    assert "variables_binding" in panel.preview_view.toPlainText()

    panel.step_button.click()
    command_call = client.calls[-1]
    assert command_call["operation"] == "commands"
    command_payload = command_call["payload"]
    assert isinstance(command_payload, dict)
    assert command_payload["command"] == "STEP"
    assert command_payload["visit_key"] == "visit-1"
    assert command_payload["expected_revision"] == 4
    client.workflow_succeeded.emit(
        str(command_call["key"]),
        200,
        {
            "visit_key": "visit-1",
            "command": "STEP",
            "command_state": "PERMIT_RECORDED",
            "recorded_revision": 5,
            "send_status": "accepted",
        },
    )
    assert (
        tr(
            "Permission was recorded and delivery was accepted; "
            "Workflow resumption is not confirmed."
        )
        in panel.status.text()
    )
    refresh_call = client.calls[-1]
    client.workflow_succeeded.emit(
        str(refresh_call["key"]),
        200,
        _state(run_id="run-1", state="PAUSED", revision=5, visit_key="visit-1"),
    )
    assert not panel.step_button.isEnabled()
    panel.shutdown()


def test_breakpoint_identity_conflict_refresh_and_child_binding() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client, run_id="run-2", execution_id="child-2")
    panel.scope_edit.setText("do")
    panel.add_breakpoint_button.click()
    add_call = client.calls[-1]
    assert add_call["execution_id"] == "child-2"
    assert add_call["payload"] == {
        "node_pointer": "/do/0/agent",
        "scope": "do",
        "enabled": True,
        "expected_revision": 4,
    }
    client.workflow_failed.emit(str(add_call["key"]), 409, "debug_revision_conflict")
    refresh_call = client.calls[-1]
    assert refresh_call["method"] == "GET"
    assert refresh_call["execution_id"] == "child-2"
    client.workflow_succeeded.emit(
        str(refresh_call["key"]),
        200,
        _state(
            run_id="run-2",
            execution_id="child-2",
            revision=5,
            breakpoints=[
                {
                    "breakpoint_id": "bp-1",
                    "node_pointer": "/do/0/agent",
                    "scope": "do",
                    "enabled": True,
                }
            ],
        ),
    )
    item = panel.breakpoints.topLevelItem(0)
    panel.breakpoints.setCurrentItem(item)
    panel.toggle_breakpoint_button.click()
    toggle_call = client.calls[-1]
    assert toggle_call["method"] == "PATCH"
    assert toggle_call["breakpoint_id"] == "bp-1"
    assert toggle_call["payload"] == {"enabled": False, "expected_revision": 5}
    client.workflow_succeeded.emit(
        str(toggle_call["key"]),
        200,
        {"breakpoint_id": "bp-1", "revision": 6, "changed": True, "enabled": False},
    )
    refreshed = client.calls[-1]
    client.workflow_succeeded.emit(
        str(refreshed["key"]),
        200,
        _state(
            run_id="run-2",
            execution_id="child-2",
            revision=6,
            breakpoints=[
                {
                    "breakpoint_id": "bp-1",
                    "node_pointer": "/do/0/agent",
                    "scope": "do",
                    "enabled": False,
                }
            ],
        ),
    )
    panel.breakpoints.setCurrentItem(panel.breakpoints.topLevelItem(0))
    panel.remove_breakpoint_button.click()
    remove_call = client.calls[-1]
    assert remove_call["method"] == "DELETE"
    assert remove_call["breakpoint_id"] == "bp-1"
    assert remove_call["payload"] == {"expected_revision": 6}
    panel.shutdown()


def test_send_failure_retry_reuses_original_command_identity() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    panel.continue_button.click()
    first = client.calls[-1]
    client.workflow_failed.emit(str(first["key"]), 503, "debug_send_failed")
    assert not panel.retry_button.isHidden()
    assert not panel.step_button.isEnabled()
    panel.retry_button.click()
    retry = client.calls[-1]
    assert retry["operation"] == "commands"
    assert retry["payload"] == first["payload"]
    client.workflow_succeeded.emit(
        str(retry["key"]),
        200,
        {
            "visit_key": "visit-1",
            "command": "CONTINUE",
            "command_state": "PERMIT_RECORDED",
            "recorded_revision": 5,
            "send_status": "accepted",
        },
    )
    assert (
        tr(
            "Permission was recorded and delivery was accepted; "
            "Workflow resumption is not confirmed."
        )
        in panel.status.text()
    )
    panel.shutdown()


def test_synchronous_send_false_clears_busy_tracking_without_recording_a_retry() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    client.request_started = False

    panel.continue_button.click()
    call = client.calls[-1]

    assert call["operation"] == "commands"
    assert str(call["key"]) not in panel._requests
    assert panel._mutation_key is None
    assert panel._retry_commands == {}
    assert panel.retry_button.isHidden()
    assert panel.step_button.isEnabled()
    assert tr("Command request was not started; no command was sent.") in panel.status.text()
    panel.shutdown()


def test_synchronous_state_send_false_clears_latest_state_tracking() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    panel.bind(client, lambda: (True, "test-token"))
    panel.select("run-1", None, "/do/0/agent")
    client.request_started = False

    panel.activate(True)

    assert panel._latest_state_key is None
    assert panel._requests == {}
    assert panel._state is None
    assert not panel.step_button.isEnabled()
    panel.shutdown()


@pytest.mark.parametrize(
    ("status_code", "code"),
    (
        (503, "debug_unavailable"),
        (503, "http_error"),
        (0, "timeout"),
        (0, "network_error"),
        (0, "invalid_response"),
    ),
)
def test_unknown_command_failure_keeps_identity_and_blocks_new_key(
    status_code: int, code: str
) -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    panel.continue_button.click()
    first = client.calls[-1]
    first_payload = dict(first["payload"])

    client.workflow_failed.emit(str(first["key"]), status_code, code)

    target = ("run-1", None)
    retained = panel._retry_commands[target]
    assert retained.visit_key == "visit-1"
    assert retained.expected_revision == 4
    assert retained.idempotency_key == first_payload["idempotency_key"]
    assert not panel.retry_button.isHidden()
    assert not panel.step_button.isEnabled()
    assert "Permission was recorded" not in panel.status.text()

    state_call = client.calls[-1]
    assert state_call["method"] == "GET"
    client.workflow_succeeded.emit(str(state_call["key"]), 200, _state(run_id="run-1"))
    inspect_call = client.calls[-1]
    client.workflow_succeeded.emit(str(inspect_call["key"]), 200, _inspection(run_id="run-1"))
    assert not panel.step_button.isEnabled()
    assert not panel.continue_button.isEnabled()

    panel.retry_button.click()
    retry = client.calls[-1]
    assert retry["operation"] == "commands"
    assert retry["payload"] == first_payload
    assert retry["key"] != first["key"]
    panel.shutdown()


def test_unknown_command_retry_is_released_after_visit_transition() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    panel.step_button.click()
    command = client.calls[-1]
    client.workflow_failed.emit(str(command["key"]), 0, "network_error")

    state_call = client.calls[-1]
    client.workflow_succeeded.emit(
        str(state_call["key"]),
        200,
        _state(run_id="run-1", revision=5, visit_key="visit-2"),
    )
    assert ("run-1", None) not in panel._retry_commands
    assert panel.retry_button.isHidden()
    inspect_call = client.calls[-1]
    client.workflow_succeeded.emit(
        str(inspect_call["key"]),
        200,
        _inspection(run_id="run-1", revision=5, visit_key="visit-2"),
    )
    assert panel.step_button.isEnabled()
    panel.shutdown()


def test_definitive_command_conflict_allows_command_after_state_refresh() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    panel.step_button.click()
    command = client.calls[-1]
    client.workflow_failed.emit(str(command["key"]), 409, "debug_revision_conflict")

    assert ("run-1", None) not in panel._retry_commands
    state_call = client.calls[-1]
    client.workflow_succeeded.emit(str(state_call["key"]), 200, _state(run_id="run-1"))
    inspect_call = client.calls[-1]
    client.workflow_succeeded.emit(str(inspect_call["key"]), 200, _inspection(run_id="run-1"))
    assert panel.step_button.isEnabled()
    panel.shutdown()


def test_unknown_command_failure_survives_run_selection_switch() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    panel.continue_button.click()
    first = client.calls[-1]
    first_payload = dict(first["payload"])

    panel.select("run-2", None, "/do/0/agent")
    stale_run_state = client.calls[-1]
    panel.select("run-1", None, "/do/0/agent")
    current_state = client.calls[-1]
    client.workflow_succeeded.emit(str(stale_run_state["key"]), 200, _state(run_id="run-2"))
    client.workflow_succeeded.emit(str(current_state["key"]), 200, _state(run_id="run-1"))
    inspect_call = client.calls[-1]
    client.workflow_succeeded.emit(str(inspect_call["key"]), 200, _inspection(run_id="run-1"))
    assert not panel.step_button.isEnabled()

    client.workflow_failed.emit(str(first["key"]), 0, "network_error")
    assert (
        panel._retry_commands[("run-1", None)].idempotency_key == first_payload["idempotency_key"]
    )
    assert not panel.retry_button.isHidden()
    assert not panel.step_button.isEnabled()

    panel.retry_button.click()
    retry = client.calls[-1]
    assert retry["payload"] == first_payload
    assert retry["key"] != first["key"]
    panel.shutdown()


def test_accepted_command_response_after_selection_switch_keeps_visit_blocked() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    panel.continue_button.click()
    first = client.calls[-1]

    panel.select("run-2", None, "/do/0/agent")
    panel.select("run-1", None, "/do/0/agent")
    current_state = client.calls[-1]
    client.workflow_succeeded.emit(str(current_state["key"]), 200, _state(run_id="run-1"))
    inspect_call = client.calls[-1]
    client.workflow_succeeded.emit(str(inspect_call["key"]), 200, _inspection(run_id="run-1"))
    assert not panel.step_button.isEnabled()

    client.workflow_succeeded.emit(
        str(first["key"]),
        200,
        {
            "visit_key": "visit-1",
            "command": "CONTINUE",
            "command_state": "PERMIT_RECORDED",
            "recorded_revision": 5,
            "send_status": "accepted",
        },
    )
    state_after_accept = client.calls[-1]
    client.workflow_succeeded.emit(
        str(state_after_accept["key"]),
        200,
        _state(run_id="run-1", revision=5, visit_key="visit-1"),
    )
    inspect_after_accept = client.calls[-1]
    client.workflow_succeeded.emit(
        str(inspect_after_accept["key"]),
        200,
        _inspection(run_id="run-1", revision=5, visit_key="visit-1"),
    )
    assert ("run-1", None) not in panel._retry_commands
    assert not panel.step_button.isEnabled()
    panel.shutdown()


def test_stale_selection_and_unavailable_pause_inspection_disable_actions() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    panel.bind(client, lambda: (True, "test-token"))
    panel.select("run-old", None, "/do/0/agent")
    panel.activate(True)
    old_state = client.calls[-1]
    panel.select("run-new", None, "/do/1/agent")
    new_state = client.calls[-1]
    client.workflow_succeeded.emit(str(old_state["key"]), 200, _state(run_id="run-old"))
    assert panel._state is None
    client.workflow_succeeded.emit(str(new_state["key"]), 200, _state(run_id="run-new"))
    inspect_call = client.calls[-1]
    client.workflow_succeeded.emit(
        str(inspect_call["key"]),
        200,
        {"available": False, "reason": "snapshot_unavailable"},
    )
    assert "snapshot_unavailable" in panel.status.text()
    assert not panel.step_button.isEnabled()
    assert not panel.continue_button.isEnabled()

    panel.select("run-normal", None, None)
    normal_call = client.calls[-1]
    client.workflow_failed.emit(str(normal_call["key"]), 404, "debug_not_found")
    assert tr("This run has no debug session.") in panel.status.text()
    assert not panel.add_breakpoint_button.isEnabled()
    panel.shutdown()


def test_stale_preview_is_discarded_after_run_selection_changes() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    panel.preview_expression.setText(".")
    panel.preview_button.click()
    old_preview = client.calls[-1]
    panel.select("run-next", None, "/do/0/agent")
    client.workflow_succeeded.emit(
        str(old_preview["key"]),
        200,
        {
            "status": "success",
            "error_code": None,
            "outputs": ["old"],
            "input_binding": "effective_input",
            "variables_binding": "variables.phases.operation",
        },
    )
    assert panel.preview_view.toPlainText() == ""
    panel.shutdown()


def test_stale_visit_and_revision_preview_is_discarded() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    _load_paused_run(panel, client)
    panel.preview_expression.setText(".")
    panel.preview_button.click()
    old_preview = client.calls[-1]

    panel.refresh()
    new_state_call = client.calls[-1]
    client.workflow_succeeded.emit(
        str(new_state_call["key"]),
        200,
        _state(run_id="run-1", revision=5, visit_key="visit-2"),
    )
    inspect_call = client.calls[-1]
    client.workflow_succeeded.emit(
        str(inspect_call["key"]),
        200,
        _inspection(run_id="run-1", revision=5, visit_key="visit-2"),
    )
    client.workflow_succeeded.emit(
        str(old_preview["key"]),
        200,
        {
            "status": "success",
            "error_code": None,
            "outputs": ["stale"],
            "input_binding": "effective_input",
            "variables_binding": "variables.phases.operation",
        },
    )
    assert panel.preview_view.toPlainText() == ""
    assert panel.visit_label.text() == "visit-2"
    panel.shutdown()


def test_inspection_for_another_resolved_target_does_not_enable_controls() -> None:
    _app()
    client = _Client()
    panel = WorkflowRunDebugPanel()
    panel.bind(client, lambda: (True, "test-token"))
    panel.select("run-1", None, "/do/0/agent")
    panel.activate(True)
    _complete_state(client, 0)
    inspect_call = client.calls[-1]
    inspection = _inspection(run_id="run-1")
    inspection["target_workflow_id"] = "another-target"
    data = inspection["data"]
    assert isinstance(data, dict)
    identity = data["node_identity"]
    assert isinstance(identity, dict)
    identity["execution_id"] = "another-target"
    client.workflow_succeeded.emit(str(inspect_call["key"]), 200, inspection)
    assert panel._inspection is None
    assert not panel.step_button.isEnabled()
    assert not panel.continue_button.isEnabled()
    panel.shutdown()
