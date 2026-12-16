from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QWidget

from ..common.runtime import RuntimeController
from ..i18n import tr
from ..workflow_controller import (
    WorkflowDetailSnapshot,
    WorkflowGraphPort,
    WorkflowListUpdate,
    WorkflowManagementClient,
    WorkflowManagementController,
    WorkflowManagementViewPort,
    WorkflowStartSessionFactory,
)
from ..workflow_definition_session import DefinitionEditingSession
from ..workflow_definitions_dialog import WorkflowDefinitionEditorWidget
from ..workflow_definitions_v1_adapter import WorkflowDefinitionsV2Adapter
from ..workflow_graph_widget_binding import WorkflowGraphWidgetBinding
from ..workflow_start_session_factory import WorkflowStartDialogSessionFactory
from .shell import ConsoleV2Shell
from .workflow_widgets import (
    DEFINITIONS_SUBPAGE,
    RUN_HISTORY_SUBPAGE,
    WorkflowNavigationPage,
    WorkflowWorkspacePage,
)


class _WorkflowV2ViewPort(WorkflowManagementViewPort):
    def __init__(
        self,
        navigation: WorkflowNavigationPage,
        workspace: WorkflowWorkspacePage,
        shell: ConsoleV2Shell,
    ) -> None:
        self._navigation = navigation
        self._workspace = workspace
        self._shell = shell
        self._start_enabled = False
        self._definitions_enabled = False
        self.applying_workflows = False

    def set_bridge_ready(self, ready: bool) -> None:
        self._navigation.set_bridge_ready(ready)
        if not ready:
            self._workspace.set_message(tr("Workflow connection is unavailable."))

    def set_message(self, message: str) -> None:
        self._workspace.set_message(message)

    def set_workflows(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        selected_workflow_id: str | None,
    ) -> WorkflowListUpdate:
        self.applying_workflows = True
        try:
            result = self._navigation.set_workflows(
                rows,
                selected_workflow_id=selected_workflow_id,
            )
            self._workspace.set_selected_workflow_id(result.selected_workflow_id)
            return result
        finally:
            self.applying_workflows = False

    def clear_detail(self) -> None:
        self._workspace.clear_detail()

    def clear_result(self) -> None:
        self._workspace.clear_result()

    def set_detail(self, detail: WorkflowDetailSnapshot) -> None:
        self._workspace.set_detail(detail)

    def set_error_classification(self, code: str) -> None:
        self._workspace.set_error_classification(code)

    def set_result(self, payload: object) -> None:
        self._workspace.set_result(payload)

    def set_read_status(self, kind: str, state: str, *, message: str | None = None) -> None:
        self._workspace.set_read_status(kind, state, message=message)

    @property
    def refresh_detail_on_resume(self) -> bool:
        return True

    @property
    def retry_failed_detail_on_list_poll(self) -> bool:
        return True

    @property
    def refresh_result_on_manual_refresh(self) -> bool:
        return True

    def set_start_enabled(self, enabled: bool) -> None:
        self._start_enabled = enabled
        self.sync_action_enabled()

    def set_definitions_enabled(self, enabled: bool) -> None:
        self._definitions_enabled = enabled
        self.sync_action_enabled()

    def sync_action_enabled(self) -> None:
        if self._shell.current_page_index != 1:
            return
        enabled = (
            self._start_enabled
            if self._navigation.subpage == RUN_HISTORY_SUBPAGE
            else self._definitions_enabled
        )
        self._shell.header.new_action_button.setEnabled(enabled)

    def set_saved_definitions_open(self, _opened: bool) -> None:
        return

    def set_list_status(self, state: str, **details: object) -> None:
        message = details.get("message")
        count = details.get("count")
        self._navigation.set_list_status(
            state,
            message=message if isinstance(message, str) else None,
            count=count if isinstance(count, int) else None,
            truncated=details.get("truncated") is True,
        )


class WorkflowManagementV2Adapter(WorkflowManagementController):
    """Connect the V2 Widgets to the shared Workflow management controller."""

    accepted_workflow = Signal(str)

    def __init__(
        self,
        client: WorkflowManagementClient,
        allowed_roots: Sequence[str],
        runtime: RuntimeController,
        navigation: WorkflowNavigationPage,
        workspace: WorkflowWorkspacePage,
        graph: WorkflowGraphPort,
        definitions: WorkflowDefinitionsV2Adapter,
        start_sessions: WorkflowStartSessionFactory,
        shell: ConsoleV2Shell,
        parent: QObject | None = None,
    ) -> None:
        self._runtime = runtime
        self._navigation = navigation
        self._view_port = _WorkflowV2ViewPort(navigation, workspace, shell)
        self._accepted_workflow_id: str | None = None
        super().__init__(
            client=client,
            allowed_roots=allowed_roots,
            readiness_provider=self._readiness_snapshot,
            view=self._view_port,
            graph=graph,
            start_sessions=start_sessions,
            definitions=definitions,
            parent=parent,
            retain_graph_on_readiness_loss=True,
        )
        self._navigation.workflow_selected.connect(self._on_workflow_selected)
        self._navigation.selection_cleared.connect(self._on_selection_cleared)
        definitions.saved_run_accepted.connect(self.saved_run_accepted)
        definitions.controller.saved_run_session_changed.connect(self._update_buttons)

    @property
    def has_start_session(self) -> bool:
        return self._active_start_dialog is not None or (
            self._inflight is not None and self._inflight.kind == "start"
        )

    def _has_saved_start_session(self) -> bool:
        return bool(
            getattr(self._definitions, "has_saved_run_session", False)
            or getattr(self._definitions, "has_pending_saved_run", False)
        )

    def _readiness_snapshot(self) -> tuple[bool, str | None]:
        runtime = self._runtime
        token = runtime._control_token
        ready = (
            not runtime._closing
            and runtime._runtime_state == "console_started"
            and runtime._bridge_ready
            and runtime._app_server_ready
            and not runtime._bridge_transition
            and runtime._detached_launch_started
            and isinstance(token, str)
            and bool(token.strip())
        )
        return bool(ready), token if ready and isinstance(token, str) else None

    def _on_workflow_selected(self, workflow_id: str) -> None:
        if not self._view_port.applying_workflows:
            if workflow_id != self._accepted_workflow_id:
                self._accepted_workflow_id = None
            self._select_workflow(workflow_id)

    def _on_selection_cleared(self) -> None:
        if not self._view_port.applying_workflows:
            self._accepted_workflow_id = None
            self._clear_workflow_selection()

    def _start_new_workflow(self) -> None:
        self.notify_readiness_changed()
        if self._has_saved_start_session():
            self._set_message(
                tr("Another workflow start is unresolved; resolve it before starting a new run.")
            )
            return
        super()._start_new_workflow()

    def saved_run_accepted(self, workflow_id: str) -> None:
        self._accepted_workflow_id = workflow_id
        self._pending_selected_workflow_id = workflow_id
        deactivate = getattr(self._definitions, "deactivate_view", None)
        if callable(deactivate):
            deactivate()
        else:
            self._definitions.close(force=True)
        if self._display_active:
            self._request_list()
        else:
            self._list_refresh_pending = True

    def _apply_start_response(self, payload: object) -> None:
        super()._apply_start_response(payload)
        if self._start_outcome == "accepted" and isinstance(payload, Mapping):
            workflow_id = payload.get("workflow_id")
            if isinstance(workflow_id, str) and workflow_id:
                self._accepted_workflow_id = workflow_id
                self.accepted_workflow.emit(workflow_id)

    def _apply_workflow_list(self, payload: object) -> None:
        accepted_id = self._accepted_workflow_id
        rows_value = payload.get("workflows") if isinstance(payload, Mapping) else None
        listed_ids = (
            {
                row.get("workflow_id")
                for row in rows_value
                if isinstance(row, Mapping) and isinstance(row.get("workflow_id"), str)
            }
            if isinstance(rows_value, list)
            else set()
        )
        super()._apply_workflow_list(payload)
        if accepted_id is None or not isinstance(rows_value, list):
            return
        if accepted_id in listed_ids:
            self._accepted_workflow_id = None
            return
        if self._selected_workflow_id != accepted_id:
            return
        self._view_port.set_list_status(
            "loaded" if self._workflows else "empty",
            count=len(self._workflows),
            truncated=isinstance(payload, Mapping) and payload.get("truncated") is True,
            message=tr(
                "The accepted workflow is not in the newest 50 runs. Its details are "
                "being requested directly; refresh run history to try again."
            ),
        )

    def activate(self) -> None:
        if not self.snapshot.display_active:
            super().activate()

    def deactivate(self) -> None:
        if not self.snapshot.display_active:
            return
        super().deactivate()
        self._view_port.set_list_status("stale")

    def _can_start(self) -> bool:
        return super()._can_start() and not self._has_saved_start_session()

    def _can_open_definitions(self) -> bool:
        return super()._can_open_definitions() and not self._has_saved_start_session()

    def _update_buttons(self) -> None:
        super()._update_buttons()
        notify = getattr(self._definitions, "notify_start_availability_changed", None)
        if callable(notify):
            notify()
        active = self._active_start_dialog
        if active is not None:
            allowed = self._can_submit_active_start()
            active.set_submission_enabled(allowed)
            if active.has_unknown_outcome:
                active.set_retry_allowed(self._start_retry_available and allowed)
        self._view_port.sync_action_enabled()

    def _can_submit_active_start(self) -> bool:
        ready, token = self._readiness_snapshot()
        return (
            self._active_start_dialog is not None
            and self._display_active
            and ready
            and isinstance(token, str)
            and token == self._availability[1]
            and self._auth_blocked_token != token
            and self._inflight is None
            and not self._definitions.is_open
            and not self._shutdown
        )


class WorkflowV2Feature(QObject):
    """Compose the V2 Workflow pages, controller, and visible-mode lifecycle."""

    def __init__(
        self,
        owner: QWidget,
        shell: ConsoleV2Shell,
        client: WorkflowManagementClient,
        runtime: RuntimeController,
        allowed_roots: Sequence[str],
    ) -> None:
        super().__init__(owner)
        self._shell = shell
        self._window_visible = False
        self._graph_visible = False
        self.navigation = WorkflowNavigationPage()
        self.navigation.new_definition_button.hide()
        self.workspace = WorkflowWorkspacePage()
        self.definition_session = DefinitionEditingSession()
        self.definition_editor = WorkflowDefinitionEditorWidget(
            self.workspace.definitions_page,
            session=self.definition_session,
            definition_list_widget=self.navigation.definition_list_widget,
            default_tab="graph",
            saved_run_start_enabled=True,
            presentation_mode="v2",
        )
        self.workspace.set_definitions_editor(self.definition_editor)
        self._shell.set_workflow_page(self.workspace, self.navigation)
        self.definition_adapter = WorkflowDefinitionsV2Adapter(
            owner,
            client,
            allowed_roots,
            self._readiness_snapshot,
            self.definition_editor,
            self.navigation.definition_list_widget,
            saved_run_start_allowed=self._saved_run_start_allowed,
        )
        self.graph_port = WorkflowGraphWidgetBinding(
            self.workspace.graph_widget,
            self.workspace.graph_v2_widget,
            active_provider=lambda: self.is_graph_active,
            show_schema=self.workspace.show_execution_schema,
            status_changed=self.workspace.set_graph_status,
            snapshot_changed=self.workspace.set_graph_identity,
        )
        self.controller = WorkflowManagementV2Adapter(
            client,
            allowed_roots,
            runtime,
            self.navigation,
            self.workspace,
            self.graph_port,
            self.definition_adapter,
            WorkflowStartDialogSessionFactory(owner, modal=False),
            shell,
            self,
        )
        self.controller.accepted_workflow.connect(self._on_ad_hoc_accepted)
        self.definition_adapter.saved_run_accepted.connect(self._on_saved_run_accepted)
        self.navigation.subpage_selected.connect(self._on_subpage_selected)
        self.navigation.workflow_selected.connect(self._on_workflow_selected)
        self.navigation.selection_cleared.connect(self._on_selection_cleared)
        self.workspace.graph_visibility_changed.connect(self._on_graph_visibility_changed)
        self.workspace.graph_v2_widget.child_graph_requested.connect(
            self.controller._request_child_graph
        )
        self.workspace.graph_v2_widget.refresh_events_requested.connect(
            self.controller._reload_graph_events
        )
        self.workspace.graph_v2_widget.scope_changed.connect(
            self.controller._on_execution_scope_changed
        )
        self._shell.mode_changed.connect(self._sync_activation)
        self._sync_workflow_subpage(self.navigation.subpage)

    @property
    def is_run_history_active(self) -> bool:
        return (
            self._window_visible
            and self._shell.current_page_index == 1
            and self.navigation.subpage == RUN_HISTORY_SUBPAGE
        )

    @property
    def is_definitions_active(self) -> bool:
        return (
            self._window_visible
            and self._shell.current_page_index == 1
            and self.navigation.subpage == DEFINITIONS_SUBPAGE
        )

    @property
    def is_graph_active(self) -> bool:
        return (
            self.is_run_history_active
            and self.workspace.graph_tab_active
            and not self.controller._shutdown
        )

    def _readiness_snapshot(self) -> tuple[bool, str | None]:
        return self.controller._readiness_snapshot()

    def _saved_run_start_allowed(self) -> bool:
        controller = getattr(self, "controller", None)
        return controller is None or not controller.has_start_session

    def notify_readiness_changed(self) -> None:
        self.controller.notify_readiness_changed()
        self.definition_adapter.notify_readiness_changed()

    def confirm_exit(self) -> bool:
        start_session = self.controller._active_start_dialog
        if start_session is not None and not start_session.confirm_console_exit():
            return False
        saved_session = self.definition_adapter.controller._saved_run_session
        if saved_session is not None and not saved_session.confirm_console_exit():
            return False
        return self.definition_adapter.confirm_exit()

    def shutdown(self) -> None:
        self._window_visible = False
        self.navigation.subpage_selected.disconnect(self._on_subpage_selected)
        self.navigation.workflow_selected.disconnect(self._on_workflow_selected)
        self.navigation.selection_cleared.disconnect(self._on_selection_cleared)
        self.workspace.graph_visibility_changed.disconnect(self._on_graph_visibility_changed)
        self.workspace.graph_v2_widget.child_graph_requested.disconnect(
            self.controller._request_child_graph
        )
        self.workspace.graph_v2_widget.refresh_events_requested.disconnect(
            self.controller._reload_graph_events
        )
        self.workspace.graph_v2_widget.scope_changed.disconnect(
            self.controller._on_execution_scope_changed
        )
        self.controller.shutdown()

    def set_window_visible(self, visible: bool) -> None:
        if self._window_visible == visible:
            return
        self._window_visible = visible
        self._sync_activation()

    def refresh_current(self) -> bool:
        if self._shell.current_page_index != 1:
            return False
        if self.navigation.subpage == RUN_HISTORY_SUBPAGE and self._window_visible:
            self.controller.refresh()
        elif self.is_definitions_active:
            self.definition_adapter.refresh()
        return True

    def route_new_action(self, thread_action: Callable[[], None]) -> None:
        if self._shell.current_page_index == 0:
            thread_action()
        elif self.is_run_history_active:
            self.controller._start_new_workflow()
        elif self.navigation.subpage == DEFINITIONS_SUBPAGE and self.is_definitions_active:
            self.definition_adapter.new_definition()

    def _on_ad_hoc_accepted(self, workflow_id: str) -> None:
        self.workspace.set_selected_workflow_id(workflow_id)
        if not self._window_visible or self._shell.current_page_index == 0:
            self.navigation.select_subpage(RUN_HISTORY_SUBPAGE)

    def _on_saved_run_accepted(self, workflow_id: str) -> None:
        self.workspace.set_selected_workflow_id(workflow_id)
        self.navigation.select_subpage(RUN_HISTORY_SUBPAGE)

    def _on_workflow_selected(self, workflow_id: str) -> None:
        self.workspace.set_selected_workflow_id(workflow_id)

    def _on_selection_cleared(self) -> None:
        self.workspace.set_selected_workflow_id(None)

    def _on_graph_visibility_changed(self, _active: bool) -> None:
        self._sync_graph_visibility()

    def _sync_graph_visibility(self) -> None:
        active = self.is_graph_active
        if active == self._graph_visible:
            return
        self._graph_visible = active
        self.controller._on_graph_visibility_changed(active)

    def _on_subpage_selected(self, subpage: str) -> None:
        self._sync_workflow_subpage(subpage)
        self._sync_activation()

    def _sync_workflow_subpage(self, subpage: str) -> None:
        self.workspace.set_subpage(subpage)
        self._shell.set_workflow_subpage(subpage)

    def _sync_activation(self, _page_index: int | None = None) -> None:
        self._sync_graph_visibility()
        if self.is_run_history_active:
            self.definition_adapter.deactivate_view()
            self.controller.activate()
        elif self.is_definitions_active:
            self.controller.deactivate()
            self.definition_adapter.open()
        else:
            self.definition_adapter.deactivate_view()
            self.controller.deactivate()
        self._sync_start_session_visibility()
        self._sync_saved_run_session_visibility()
        self.controller._view_port.sync_action_enabled()

    def _sync_start_session_visibility(self) -> None:
        session = self.controller._active_start_dialog
        if session is None:
            return
        if self.is_run_history_active:
            session.present()
        else:
            session.hide()

    def _sync_saved_run_session_visibility(self) -> None:
        session = self.definition_adapter.controller._saved_run_session
        if session is None:
            return
        if self.is_definitions_active:
            session.show()
        else:
            session.hide()
