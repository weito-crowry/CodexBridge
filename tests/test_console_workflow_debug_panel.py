from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

from codex_bridge.console.i18n import tr
from codex_bridge.console.v2.workflow_widgets import WorkflowWorkspacePage
from codex_bridge.console.workflow_controller import WorkflowGraphSnapshot
from codex_bridge.console.workflow_debug_panel import WorkflowDebugPanel
from codex_bridge.workflows.debug_api import ERROR_STATUS, WorkflowDebugService
from codex_bridge.workflows.debug_profiles import DebugProfileStore
from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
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
