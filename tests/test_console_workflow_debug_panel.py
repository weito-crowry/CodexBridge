from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

from codex_bridge.console.i18n import tr
from codex_bridge.console.v2.workflow_widgets import WorkflowWorkspacePage
from codex_bridge.console.workflow_controller import WorkflowDetailSnapshot, WorkflowGraphSnapshot
from codex_bridge.console.workflow_debug_panel import WorkflowDebugPanel
from codex_bridge.workflows.debug_api import ERROR_STATUS, WorkflowDebugService
from codex_bridge.workflows.debug_profiles import DebugProfileStore
from codex_bridge.workflows.execution_checkpoints import (
    ExecutionCheckpointStore,
    VersionedControlPayload,
)
from tests.test_workflow_data_inspector import _invocation
from tests.test_workflow_debug_profiles import _legacy_profile, _pin
from tests.test_workflow_recovery_analyzer import _ped_binding, _strict_run


class _Client(QObject):
    workflow_succeeded = Signal(str, int, object)
    workflow_failed = Signal(str, int, str)

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[tuple[str, str, dict]] = []
        self.aborted: list[str] = []

    def post_workflow_debug(self, operation, token, payload, *, key):
        self.requests.append((key, operation, payload))
        return True

    def abort_workflow_request(self, key):
        self.aborted.append(key)

    def drain(self, service):
        while self.requests:
            key, operation, payload = self.requests.pop(0)
            result = service.request(operation, payload)
            if "error" in result:
                self.workflow_failed.emit(key, ERROR_STATUS[result["error"]], result["error"])
            else:
                self.workflow_succeeded.emit(key, 200, result)


def test_workspace_inspection_iteration_edit_and_unpin(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    run = _strict_run(tmp_path)
    binding = _ped_binding(run)
    node = _invocation(run)
    iteration = replace(node, iteration_vector=(1,), ordinal=2)
    store = ExecutionCheckpointStore.initialize_new_database(run.run_directory, binding)
    store.append_pre(node, effective_input="initial", input_origin="EXECUTED")
    store.append_pre(
        iteration, effective_input=None, input_origin="EXECUTED", variables={"counter": 1}
    )
    store.append_post(iteration, effective_output={"list": [False, 1]}, output_origin="EXECUTED")
    service = WorkflowDebugService(run.state_root, (str(run.workspace),))
    client = _Client()
    page = WorkflowWorkspacePage()
    panel = page.debug_panel
    panel.bind(client, lambda: (True, "test"))
    try:
        page.set_selected_workflow_id(binding.workflow_id)
        page.set_graph_identity(WorkflowGraphSnapshot(binding.run_id))
        page.graph_v2_widget.debug_selection_changed.emit(binding.run_id, node.node_pointer, (1,))
        assert not client.requests
        page.debug_button.click()
        client.drain(service)
        assert panel.rows.count() == 1
        assert panel.editor.toPlainText() == "null"
        assert panel.variables.topLevelItem(0).child(0).text(0) == "counter"
        panel.phase.setCurrentIndex(1)
        child = panel.tree.topLevelItem(0).child(0)
        child.setExpanded(True)
        assert child.child(0).text(1) == "false"
        panel.editor.setPlainText('{"duplicate":0,"duplicate":2}')
        panel.save.click()
        assert not client.requests
        oversized = '"' + "x" * 40000 + '"'
        panel.editor.setPlainText(oversized)
        panel.save.click()
        client.drain(service)
        assert panel.status.text() == tr(
            "Profile is too large to save. Reduce or unpin a fixed value."
        )
        assert panel.revision.text() == tr("New profile")
        assert panel.editor.toPlainText() == oversized
        assert panel.save.isEnabled()
        panel.editor.setPlainText('{"edited":true}')
        panel.save.click()
        panel.save.click()
        assert len(client.requests) == 1
        client.drain(service)
        assert panel.revision.text() == "r1"
        assert "EDITED" in panel.origin.text()
        assert "edited" in panel.editor.toPlainText()
        assert panel.tree.topLevelItem(0).child(0).text(0) == "list"
        panel.remove.click()
        client.drain(service)
        assert panel.revision.text() == "r2"
        assert "list" in panel.editor.toPlainText()
        page.graph_v2_widget.debug_selection_changed.emit(binding.run_id, node.node_pointer, ())
        while client.requests[0][1] != "inspect":
            key, operation, payload = client.requests.pop(0)
            client.workflow_succeeded.emit(key, 200, service.request(operation, payload))
        key, _, payload = client.requests.pop()
        assert payload["include_variables"]
        client.workflow_failed.emit(key, 413, "response_too_large")
        assert not client.requests[0][2]["include_variables"]
        client.drain(service)
        assert panel.rows.count() == 1
        assert panel.editor.toPlainText() == ""
        assert panel.tree.topLevelItemCount() == 0
        panel.phase.setCurrentIndex(0)
        assert panel.editor.toPlainText() == '"initial"'
        page.graph_v2_widget.debug_selection_changed.emit(binding.run_id, node.node_pointer, (1,))
        client.drain(service)
        assert panel.variables.topLevelItem(0).child(0).text(0) == "counter"
        page.set_selected_workflow_id(None)
        assert not panel.editor.toPlainText()
        assert not panel.save.isEnabled()
    finally:
        panel.shutdown()
        page.close()
        page.deleteLater()
        app.processEvents()


def test_legacy_oversize_profile_unpins_then_refetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    run = _strict_run(tmp_path)
    binding = _ped_binding(run)
    node = _invocation(run)
    ped = ExecutionCheckpointStore.initialize_new_database(run.run_directory, binding)
    ped.append_pre(node, effective_input="saved input", input_origin="EXECUTED")
    ped.append_post(node, effective_output="saved output", output_origin="EXECUTED")
    roots = (str(run.workspace),)
    store = DebugProfileStore(run.state_root, roots)
    changes = []
    for kind, ordinal in (("PRE", 1), ("POST", 1), ("POST", 2)):
        pin = _pin("private" * 14000)
        pin["address"].update(kind=kind, ordinal=ordinal, scope=node.scope)
        changes.append(pin)
    _legacy_profile(store, node.definition_id, monkeypatch, *changes)
    service = WorkflowDebugService(run.state_root, roots)
    client = _Client()
    parent = QWidget()
    panel = WorkflowDebugPanel(parent)
    panel.bind(client, lambda: (True, "test"))
    try:
        panel.profile.setText("main")
        panel.select(binding.workflow_id, binding.run_id)
        panel.activate(True)
        client.drain(service)
        assert panel.status.text() == tr(
            "Profile is too large to display. Replace or unpin the selected fixed value."
        )
        assert panel.revision.text() == "r3"
        assert not panel.editor.toPlainText()
        assert panel.remove.isEnabled()
        panel.remove.click()
        client.drain(service)
        assert panel.revision.text() == "r4"
        assert panel.editor.toPlainText() == '"saved input"'
        assert not panel.remove.isEnabled()
        panel.phase.setCurrentIndex(1)
        assert panel.editor.toPlainText() == '"' + changes[1]["value"] + '"'
        assert panel.remove.isEnabled()
        assert len(store.get(node.definition_id, "main", 3).data["pins"]) == 3
    finally:
        panel.shutdown()
        parent.close()
        parent.deleteLater()
        app.processEvents()


def test_stale_reply_cannot_replace_new_selection_or_survive_shutdown() -> None:
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    client = _Client()
    panel = WorkflowDebugPanel(parent)
    panel.bind(client, lambda: (True, "test"))
    panel.activate(True)
    panel.select("workflow", "run", pointer="/one")
    old = client.requests[-1][0]
    panel.select("workflow", "run", pointer="/two")
    current = client.requests[-1][0]
    assert old in client.aborted
    client.workflow_succeeded.emit(old, 200, {"items": [{"invalid": True}]})
    assert not panel.rows.count()
    panel.shutdown()
    assert current in client.aborted
    client.workflow_failed.emit(current, 404, "old")
    parent.close()
    parent.deleteLater()
    app.processEvents()


def test_missing_checkpoint_disables_execution_actions_and_reports_evidence_gap(
    tmp_path: Path,
) -> None:
    app = QApplication.instance() or QApplication([])
    run = _strict_run(tmp_path)
    binding = _ped_binding(run)
    service = WorkflowDebugService(run.state_root, (str(run.workspace),))
    client = _Client()
    parent = QWidget()
    panel = WorkflowDebugPanel(parent)
    panel.bind(client, lambda: (True, "test"))
    try:
        panel.select(binding.workflow_id, binding.run_id)
        panel.activate(True)
        client.drain(service)
        reason = tr("This run has no execution checkpoint evidence.")
        assert panel.status.text() == reason
        assert not panel.preview_button.isEnabled()
        assert not panel.reparse_button.isEnabled()
        assert not panel.start_button.isEnabled()
        assert panel.preview_button.toolTip() == reason
        assert panel.reparse_button.toolTip() == reason
        assert panel.start_button.toolTip() == reason
        assert not (run.run_directory / "execution_checkpoints.sqlite").exists()

        panel._preview_execution()
        assert panel.status.text() == reason
        panel._reparse_agent()
        assert panel.status.text() == reason
        panel._start_derived()
        assert panel.status.text() == reason
        assert not client.requests
    finally:
        panel.shutdown()
        parent.close()
        parent.deleteLater()
        app.processEvents()


def test_missing_invocation_disables_actions_and_handlers_explain_prerequisites(
    tmp_path: Path,
) -> None:
    app = QApplication.instance() or QApplication([])
    run = _strict_run(tmp_path)
    binding = _ped_binding(run)
    ExecutionCheckpointStore.initialize_new_database(run.run_directory, binding)
    service = WorkflowDebugService(run.state_root, (str(run.workspace),))
    client = _Client()
    parent = QWidget()
    panel = WorkflowDebugPanel(parent)
    panel.bind(client, lambda: (True, "test"))
    try:
        panel.select(binding.workflow_id, binding.run_id)
        panel.activate(True)
        client.drain(service)
        assert panel.status.text() == tr("No recorded invocation.")
        assert not panel.preview_button.isEnabled()
        assert not panel.reparse_button.isEnabled()
        assert not panel.start_button.isEnabled()
        assert panel.preview_button.toolTip() == tr(
            "No recorded invocation is available for the selected node."
        )
        assert panel.reparse_button.toolTip() == tr(
            "No recorded invocation is available for the selected node."
        )
        assert panel.start_button.toolTip() == tr(
            "Preview a selected invocation before starting a derived run."
        )

        panel._preview_execution()
        assert panel.status.text() == tr(
            "No recorded invocation is available for the selected node."
        )
        panel._reparse_agent()
        assert panel.status.text() == tr(
            "No recorded invocation is available for the selected node."
        )
        panel._start_derived()
        assert panel.status.text() == tr(
            "Preview a selected invocation before starting a derived run."
        )
        assert not client.requests
    finally:
        panel.shutdown()
        parent.close()
        parent.deleteLater()
        app.processEvents()


def test_reparse_result_and_async_operation_failures_are_visible() -> None:
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    client = _Client()
    panel = WorkflowDebugPanel(parent)
    panel.bind(client, lambda: (True, "test"))
    try:
        panel._target = {"workflow_id": "workflow", "run_id": "run"}
        panel._active = True
        panel._rows = [
            {
                "node_pointer": "/do/2/implement_ui_b",
                "iteration_vector": [],
                "ordinal": 1,
                "invocation_id": "saved-invocation",
            }
        ]
        panel.rows.addItem("saved invocation")
        panel.rows.setCurrentIndex(0)
        panel._profile = {"revision": 1, "pins": {}}
        panel._identity = {"definition_id": "definition", "definition_revision": 1}
        panel._update_action_states()
        assert panel.preview_button.isEnabled()
        assert panel.reparse_button.isEnabled()

        panel._reparse_agent()
        reparse_key, operation, _payload = client.requests.pop(0)
        assert operation == "reparse"
        client.workflow_succeeded.emit(
            reparse_key,
            200,
            {
                "status": "mismatch",
                "reason_code": "agent_saved_result_reparse_differs",
                "items": [
                    {
                        "status": "mismatch",
                        "reason_code": "agent_saved_result_reparse_differs",
                        "response_format": "json",
                        "parse_kind": "json",
                        "stored_result_matches": False,
                    }
                ],
            },
        )
        summary = panel.status.text()
        assert "mismatch" in summary
        assert "agent_saved_result_reparse_differs" in summary
        assert "stored result matches False" in summary

        panel._reparse_agent()
        reparse_failure_key, _operation, _payload = client.requests.pop(0)
        client.workflow_failed.emit(reparse_failure_key, 503, "debug_unavailable")
        assert tr("Saved Agent reparse is unavailable.") in panel.status.text()
        assert "503: debug_unavailable" in panel.status.text()

        panel._preview_execution()
        preview_failure_key, operation, _payload = client.requests.pop(0)
        assert operation == "preview"
        client.workflow_failed.emit(preview_failure_key, 503, "debug_unavailable")
        assert tr("Preview is unavailable.") in panel.status.text()
        assert "503: debug_unavailable" in panel.status.text()

        panel._preview_execution()
        preview_key, operation, _payload = client.requests.pop(0)
        assert operation == "preview"
        client.workflow_succeeded.emit(
            preview_key,
            200,
            {
                "preview_digest": "a" * 64,
                "dynamic": False,
                "truncated": False,
                "items": [{"action": "execute"}],
                "unresolved": [],
            },
        )
        panel._start_derived()
        start_failure_key, operation, _payload = client.requests.pop(0)
        assert operation == "start"
        client.workflow_failed.emit(start_failure_key, 503, "debug_unavailable")
        assert tr("Derived run start failed.") in panel.status.text()
        assert "503: debug_unavailable" in panel.status.text()
    finally:
        panel.shutdown()
        parent.close()
        parent.deleteLater()
        app.processEvents()


def test_execution_preview_and_start_use_the_shared_debug_client(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    run = _strict_run(tmp_path)
    binding = _ped_binding(run)
    node = _invocation(run)
    checkpoints = ExecutionCheckpointStore.initialize_new_database(run.run_directory, binding)
    terminal = {
        "scope_node_pointer": "/do",
        "task_index": None,
        "node_pointer": None,
        "scope_terminal": True,
    }
    checkpoints.append_pre(
        node,
        effective_input=None,
        variables={"count": 1},
        input_origin="EXECUTED",
    )
    checkpoints.append_post(
        node,
        effective_output={"ok": True},
        variables={"count": 1},
        control=VersionedControlPayload(
            1,
            {
                "state": "after_branch",
                "scope": node.scope,
                "scope_node_pointer": "/do",
                "task_index": 0,
                "node_pointer": node.node_pointer,
                "task_ordinal": node.ordinal,
                "next_position": terminal,
            },
        ),
        next_position=terminal,
        output_origin="EXECUTED",
    )
    service = WorkflowDebugService(run.state_root, (str(run.workspace),))
    target = {"workflow_id": binding.workflow_id, "run_id": binding.run_id}
    listed = service.request("invocations", target)
    inspected = service.request("inspect", {**target, "invocation": listed["items"][0]})
    profile = service.request(
        "save",
        {
            "definition_id": node.definition_id,
            "definition_revision": node.definition_revision,
            "profile_id": "default",
            "expected_revision": 0,
            "mutation_id": "console-preview-profile",
            "change": {"action": "import", "source": inspected["post"]["source"]},
        },
    )
    assert profile["revision"] == 1

    client = _Client()
    parent = QWidget()
    panel = WorkflowDebugPanel(parent)
    panel.bind(client, lambda: (True, "test"))
    started: list[object] = []
    panel.derived_run_started.connect(started.append)
    try:
        panel.select(binding.workflow_id, binding.run_id)
        panel.activate(True)
        client.drain(service)
        assert panel.rows.count() == 1
        assert panel.preview_button.isEnabled()
        assert panel.reparse_button.isEnabled()
        panel.reparse_button.click()
        client.drain(service)
        assert "not_applicable" in panel.status.text()
        assert [panel.mode.itemData(i) for i in range(panel.mode.count())] == [
            "single",
            "to",
            "from",
            "resume",
        ]

        panel.mode.setCurrentIndex(panel.mode.findData("to"))
        panel.preview_button.click()
        stale_key = client.requests[-1][0]
        panel.mode.setCurrentIndex(panel.mode.findData("from"))
        assert stale_key in client.aborted
        client.drain(service)
        assert not panel.start_button.isEnabled()

        panel.preview_button.click()
        client.drain(service)
        assert panel.start_button.isEnabled()
        summary = panel.plan_summary.toPlainText()
        assert "Target run:" in summary
        assert "Selected:" in summary
        assert "skip_candidate" in summary
        assert "Position 1:" in summary

        panel.start_button.click()
        key, operation, payload = client.requests.pop(0)
        assert operation == "start"
        assert payload["workflow_id"] == binding.workflow_id
        assert payload["run_id"] == binding.run_id
        assert payload["mode"] == "from"
        assert payload["expected_preview_digest"] == panel._preview_digest
        assert len(payload["expected_preview_digest"]) == 64
        assert not panel.start_button.isEnabled()
        first_request_id = payload["client_request_id"]
        client.workflow_failed.emit(key, 503, "debug_unavailable")
        assert panel.start_button.isEnabled()
        assert tr("Derived run start failed.") in panel.status.text()
        assert "503: debug_unavailable" in panel.status.text()
        panel.start_button.click()
        retry_key, retry_operation, retry_payload = client.requests.pop(0)
        assert retry_operation == "start"
        assert retry_payload["client_request_id"] == first_request_id
        client.workflow_succeeded.emit(
            retry_key,
            200,
            {"workflow_id": "derived-workflow", "run_id": "derived-run", "status": "starting"},
        )
        assert started == [
            {
                "workflow_id": "derived-workflow",
                "run_id": "derived-run",
                "status": "starting",
                "source_workflow_id": binding.workflow_id,
                "source_run_id": binding.run_id,
                "client_request_id": retry_payload["client_request_id"],
            }
        ]

        panel.preview_button.click()
        client.drain(service)
        panel.start_button.click()
        old_success_key, old_success_operation, old_success_payload = client.requests.pop(0)
        assert old_success_operation == "start"
        old_success_digest = old_success_payload["expected_preview_digest"]

        second_node = replace(
            node,
            node_pointer="/do/0/second",
            invocation_id="second-invocation",
            ordinal=2,
        )
        checkpoints.append_pre(
            second_node,
            effective_input={"second": True},
            variables={"count": 2},
            input_origin="EXECUTED",
        )
        checkpoints.append_post(
            second_node,
            effective_output={"second": True},
            variables={"count": 2},
            control=VersionedControlPayload(
                1,
                {
                    "state": "after_branch",
                    "scope": second_node.scope,
                    "scope_node_pointer": "/do",
                    "task_index": 1,
                    "node_pointer": second_node.node_pointer,
                    "task_ordinal": second_node.ordinal,
                    "next_position": terminal,
                },
            ),
            next_position=terminal,
            output_origin="EXECUTED",
        )
        panel.refresh()
        client.drain(service)
        assert panel.rows.count() == 2
        panel.rows.setCurrentIndex(1)
        _selection_key, selection_operation, selection_payload = client.requests.pop(0)
        assert selection_operation == "inspect"
        assert selection_payload["invocation"]["invocation_id"] == "second-invocation"
        panel.mode.setCurrentIndex(panel.mode.findData("single"))
        panel.preview_button.click()
        replacement_key, replacement_operation, replacement_request = client.requests.pop(0)
        assert replacement_operation == "preview"
        assert replacement_request["invocation"]["invocation_id"] == "second-invocation"
        client.workflow_succeeded.emit(
            replacement_key,
            200,
            {
                "preview_digest": "d" * 64,
                "dynamic": False,
                "truncated": False,
                "items": [{"action": "execute"}],
                "unresolved": [],
            },
        )
        replacement_digest = panel._preview_digest
        assert replacement_digest is not None and replacement_digest != old_success_digest
        assert not panel.start_button.isEnabled()
        client.workflow_succeeded.emit(
            old_success_key,
            200,
            {"workflow_id": "derived-workflow-old", "run_id": "derived-run-old"},
        )
        assert panel._preview_digest == replacement_digest
        assert panel.start_button.isEnabled()

        panel.start_button.click()
        old_failure_key, old_failure_operation, old_failure_payload = client.requests.pop(0)
        assert old_failure_operation == "start"
        old_failure_id = old_failure_payload["client_request_id"]
        old_failure_digest = old_failure_payload["expected_preview_digest"]
        panel.mode.setCurrentIndex(panel.mode.findData("from"))
        panel.preview_button.click()
        retry_preview_key, retry_preview_operation, _retry_preview_request = client.requests.pop(0)
        assert retry_preview_operation == "preview"
        client.workflow_succeeded.emit(
            retry_preview_key,
            200,
            {
                "preview_digest": "e" * 64,
                "dynamic": False,
                "truncated": False,
                "items": [{"action": "execute"}],
                "unresolved": [],
            },
        )
        retry_preview_digest = panel._preview_digest
        assert retry_preview_digest is not None and retry_preview_digest != old_failure_digest
        assert not panel.start_button.isEnabled()
        client.workflow_failed.emit(old_failure_key, 503, "debug_unavailable")
        assert panel._preview_digest == retry_preview_digest
        assert panel.start_button.isEnabled()
        panel.start_button.click()
        retry_key, retry_operation, retry_payload = client.requests.pop(0)
        assert retry_operation == "start"
        assert retry_payload == old_failure_payload
        assert retry_payload["client_request_id"] == old_failure_id
        assert retry_payload["expected_preview_digest"] == old_failure_digest
        client.workflow_succeeded.emit(
            retry_key,
            200,
            {"workflow_id": "derived-workflow-retried", "run_id": "derived-run-retried"},
        )
        assert panel._preview_digest == retry_preview_digest
        assert panel.start_button.isEnabled()
    finally:
        panel.shutdown()
        parent.close()
        parent.deleteLater()
        app.processEvents()


def test_derived_run_detail_opens_its_source_from_history() -> None:
    app = QApplication.instance() or QApplication([])
    page = WorkflowWorkspacePage()
    opened: list[str] = []
    page.source_run_open_requested.connect(opened.append)
    detail = WorkflowDetailSnapshot.from_payload(
        {
            "workflow_id": "derived-workflow",
            "run_id": "derived-run",
            "status": "succeeded",
            "derived_source_run_id": "source-run",
            "derived_source_workflow_id": "source-workflow",
            "derived_mode": "resume",
            "derived_plan_digest": "a" * 64,
        }
    )
    try:
        page.set_detail(detail)
        assert page.open_source_run_button.isHidden() is False
        assert "Derived mode: resume" in page.detail_text.toPlainText()
        assert "Source run: source-run" in page.detail_text.toPlainText()
        assert "Plan digest:" in page.detail_text.toPlainText()
        assert detail.view_mapping()["derived_source_workflow_id"] == "source-workflow"
        page.open_source_run_button.click()
        assert opened == ["source-workflow"]
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()
