from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget

from .workflow_controller import (
    WorkflowDetailSnapshot,
    WorkflowGraphEvents,
    WorkflowGraphSnapshot,
    WorkflowListUpdate,
    WorkflowManagementClient,
    WorkflowManagementController,
    WorkflowStartSession,
)
from .workflow_definitions_v1_adapter import WorkflowDefinitionsV1Adapter
from .workflow_execution_projection import ExecutionIdentity
from .workflow_execution_v2_widget import WorkflowExecutionV2Widget
from .workflow_graph_widget import WorkflowExecutionGraphWidget
from .workflows_dialog import StartWorkflowDialog, WorkflowManagementDialog


class _WorkflowManagementDialogPort:
    def __init__(self, dialog: WorkflowManagementDialog) -> None:
        self.dialog = dialog
        self.applying_workflows = False

    def set_bridge_ready(self, ready: bool) -> None:
        self.dialog.set_bridge_ready(ready)

    def set_message(self, message: str) -> None:
        self.dialog.set_message(message)

    def set_workflows(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        selected_workflow_id: str | None,
    ) -> WorkflowListUpdate:
        self.applying_workflows = True
        try:
            selected_row_changed = self.dialog.set_workflows(
                rows,
                selected_workflow_id=selected_workflow_id,
            )
        finally:
            self.applying_workflows = False
        return WorkflowListUpdate(
            selected_workflow_id=self.dialog.selected_workflow_id,
            selected_row_changed=selected_row_changed,
        )

    def clear_detail(self) -> None:
        self.dialog.clear_detail()

    def clear_result(self) -> None:
        self.dialog.clear_result()

    def set_detail(self, detail: WorkflowDetailSnapshot) -> None:
        self.dialog.set_detail(detail.view_mapping())

    def set_error_classification(self, code: str) -> None:
        self.dialog.set_error_classification(code)

    def set_result(self, payload: object) -> None:
        self.dialog.set_result(payload)

    def set_start_enabled(self, enabled: bool) -> None:
        self.dialog.set_start_enabled(enabled)

    def set_definitions_enabled(self, enabled: bool) -> None:
        self.dialog.set_definitions_enabled(enabled)

    def set_saved_definitions_open(self, opened: bool) -> None:
        self.dialog.set_saved_definitions_open(opened)


class _WorkflowGraphWidgetPort:
    def __init__(
        self,
        dialog: WorkflowManagementDialog,
        legacy: WorkflowExecutionGraphWidget,
        current: WorkflowExecutionV2Widget,
    ) -> None:
        self._dialog = dialog
        self._legacy = legacy
        self._current = current

    @property
    def active(self) -> bool:
        return self._dialog.graph_tab_active

    @property
    def selected_scope_identity(self) -> ExecutionIdentity | None:
        return self._current.selected_scope_identity

    @property
    def selected_scope_is_child(self) -> bool:
        return self._current.selected_scope_is_child

    def event_cursor(self, projection_version: int) -> int:
        return self._current.event_cursor if projection_version == 2 else self._legacy.event_cursor

    def has_child_graph(self, definition_id: str, revision: int) -> bool:
        return self._current.has_child_graph(definition_id, revision)

    def is_child_graph_unavailable(self, definition_id: str, revision: int) -> bool:
        return self._current.is_child_graph_unavailable(definition_id, revision)

    def clear_child_graph_unavailable_cache(self) -> None:
        self._current.clear_child_graph_unavailable_cache()

    def clear_child_graph_cache(self) -> None:
        self._current.clear_child_graph_cache()

    def set_snapshot(
        self,
        workflow_id: str,
        payload: object,
        projection_version: int,
    ) -> WorkflowGraphSnapshot | None:
        if projection_version == 2:
            if not self._current.set_snapshot(workflow_id, payload):
                return None
            snapshot = self._current.snapshot
            if snapshot is None:
                return None
            return WorkflowGraphSnapshot(snapshot.run_id, snapshot.workflow_status)
        if not self._legacy.set_snapshot(workflow_id, payload):
            return None
        identity = self._legacy.snapshot_identity
        if identity is None:
            return None
        return WorkflowGraphSnapshot(identity[1])

    def set_events(
        self,
        projection_version: int,
        after_id: int,
        payload: object,
    ) -> WorkflowGraphEvents | None:
        if projection_version == 2:
            page = self._current.set_events(after_id, payload)
            if page is None:
                return None
            return WorkflowGraphEvents(
                cursor=self._current.event_cursor,
                coverage=page.coverage,
                has_more=page.has_more,
                retry_pending=page.retry_pending,
                reset_required=page.reset_required,
                truncated=page.truncated,
            )
        if not self._legacy.set_events(payload):
            return None
        return WorkflowGraphEvents(cursor=self._legacy.event_cursor)

    def set_child_graph(self, definition_id: str, revision: int, payload: object) -> bool:
        return self._current.set_child_graph(definition_id, revision, payload)

    def set_child_graph_unavailable(self, definition_id: str, revision: int) -> None:
        self._current.set_child_graph_unavailable(definition_id, revision)

    def set_stale(self, projection_version: int, message: str) -> None:
        if projection_version == 2:
            self._current.set_stale(message)
        else:
            self._legacy.set_error(message)

    def set_error(self, projection_version: int, message: str) -> None:
        if projection_version == 2:
            self._current.set_error(message)
        else:
            self._legacy.set_error(message)

    def clear_projection(self, projection_version: int) -> None:
        if projection_version == 2:
            self._current.clear_data()
        else:
            self._legacy.clear_data()

    def clear(self) -> None:
        self._legacy.clear_data()
        self._current.clear_data()

    def show_schema(self, version: int) -> None:
        self._dialog.show_execution_schema(version)


class _WorkflowStartSessionFactory:
    def __init__(self, parent: WorkflowManagementDialog) -> None:
        self._parent = parent

    def open(
        self,
        allowed_roots: Sequence[str],
        on_submit: Callable[[str, object], None],
        on_closed: Callable[[WorkflowStartSession], None],
    ) -> WorkflowStartSession:
        dialog = StartWorkflowDialog(allowed_roots, self._parent)
        dialog.submitted.connect(on_submit)
        dialog.finished.connect(lambda _result, dialog=dialog: self._finish(dialog, on_closed))
        dialog.show()
        return dialog

    @staticmethod
    def _finish(
        dialog: StartWorkflowDialog,
        on_closed: Callable[[WorkflowStartSession], None],
    ) -> None:
        on_closed(dialog)
        dialog.deleteLater()


class WorkflowManagementV1Adapter(WorkflowManagementController):
    """Composes the V1 dialogs and their signal wiring around the common controller."""

    def __init__(
        self,
        window: QWidget,
        client: WorkflowManagementClient,
        allowed_roots: Sequence[str],
    ) -> None:
        self._window = window
        self._dialog = WorkflowManagementDialog(window)
        self._view_port = _WorkflowManagementDialogPort(self._dialog)
        self._graph_port = _WorkflowGraphWidgetPort(
            self._dialog,
            self._dialog.graph_widget,
            self._dialog.graph_v2_widget,
        )
        self._definitions_adapter = WorkflowDefinitionsV1Adapter(
            self._dialog,
            client,
            allowed_roots,
            self._readiness_snapshot,
        )
        self._parent_close_pending = False
        super().__init__(
            client=client,
            allowed_roots=allowed_roots,
            readiness_provider=self._readiness_snapshot,
            view=self._view_port,
            graph=self._graph_port,
            start_sessions=_WorkflowStartSessionFactory(self._dialog),
            definitions=self._definitions_adapter,
            parent=window,
        )
        self._dialog.refresh_requested.connect(self.refresh)
        self._dialog.start_requested.connect(self._start_new_workflow)
        self._dialog.saved_definitions_requested.connect(self._open_saved_definitions)
        self._dialog.result_requested.connect(self._request_selected_result)
        self._dialog.workflow_selected.connect(self._on_workflow_selected)
        self._dialog.selection_cleared.connect(self._on_selection_cleared)
        self._dialog.graph_visibility_changed.connect(self._on_graph_visibility_changed)
        self._dialog.graph_v2_widget.child_graph_requested.connect(self._request_child_graph)
        self._dialog.graph_v2_widget.refresh_events_requested.connect(self._reload_graph_events)
        self._dialog.graph_v2_widget.scope_changed.connect(self._on_execution_scope_changed)
        self._dialog.saved_definitions_close_requested.connect(self._close_after_definitions)
        self._dialog.finished.connect(self._on_parent_dialog_closed)
        self._definitions_adapter.opened.connect(self.definitions_opened)
        self._definitions_adapter.closed.connect(self._on_definitions_closed)
        self._definitions_adapter.saved_run_accepted.connect(self.saved_run_accepted)

    @property
    def dialog(self) -> WorkflowManagementDialog:
        return self._dialog

    @property
    def _definitions_controller(self) -> WorkflowDefinitionsV1Adapter:
        """Backward-compatible name for existing Console integrations and tests."""
        return self._definitions_adapter

    @property
    def timer(self) -> QTimer:
        return super().timer

    @property
    def has_inflight_request(self) -> bool:
        return super().has_inflight_request

    def _readiness_snapshot(self) -> tuple[bool, str | None]:
        can_use = getattr(self._window, "_can_display_control_token", None)
        token = getattr(self._window, "_control_token", None)
        ready = bool(callable(can_use) and can_use())
        valid_token = isinstance(token, str) and bool(token.strip())
        return (ready and valid_token, token if ready and valid_token else None)

    def show(self) -> None:
        if self._shutdown:
            return
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()
        self.activate()
        self.refresh()

    def shutdown(self) -> None:
        if self._shutdown:
            return
        super().shutdown()
        self._dialog.close()

    def _on_workflow_selected(self, workflow_id: str) -> None:
        if not self._view_port.applying_workflows:
            self._select_workflow(workflow_id)

    def _on_selection_cleared(self) -> None:
        if not self._view_port.applying_workflows:
            self._clear_workflow_selection()

    def _on_parent_dialog_closed(self, _result: int) -> None:
        self.close()

    def _on_definitions_closed(self) -> None:
        self.definitions_closed()
        if self._parent_close_pending:
            self._parent_close_pending = False
            self._dialog.close()

    def _close_after_definitions(self) -> None:
        if not self._definitions_adapter.is_open or self._parent_close_pending:
            return
        self._parent_close_pending = True
        self._definitions_adapter.close()
        if self._definitions_adapter.is_open:
            self._parent_close_pending = False
