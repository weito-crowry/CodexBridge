from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QWidget

from ...config import WorkflowProjectConfig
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
        self.allow_parallel_definition_requests = True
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
            result = self._workspace.set_workflows(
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

    def set_selected_workflow_id(self, workflow_id: str | None) -> None:
        self._workspace.set_selected_workflow_id(workflow_id)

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
        self._workspace.set_list_status(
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
        projects: Sequence[WorkflowProjectConfig],
    ) -> None:
        super().__init__(owner)
        self._shell = shell
        self._projects = tuple(projects)
        self._window_visible = False
        self._graph_visible = False
        self.navigation = WorkflowNavigationPage()
        self.navigation.set_projects(projects)
        self.navigation.new_definition_button.hide()
        self.navigation.definition_list_widget.new_button.hide()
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
        self.definition_editor.set_metadata_projects(projects)
        self.workspace.set_definitions_editor(self.definition_editor)
        self._shell.set_workflow_page(self.workspace, self.navigation)
        self.definition_adapter = WorkflowDefinitionsV2Adapter(
            owner,
            client,
            allowed_roots,
            self._readiness_snapshot,
            self.definition_editor,
            self.navigation.definition_list_widget,
            projects=projects,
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
        self.workspace.debug_panel.bind(client, self._readiness_snapshot)
        self.workspace.run_debug_panel.bind(client, self._readiness_snapshot)
        self.controller.accepted_workflow.connect(self._on_ad_hoc_accepted)
        self.definition_adapter.saved_run_accepted.connect(self._on_saved_run_accepted)
        self.navigation.subpage_selected.connect(self._on_subpage_selected)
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
        self.workspace.back_to_definitions_button.clicked.connect(
            lambda: self.navigation.select_subpage(DEFINITIONS_SUBPAGE)
        )
        self._shell.mode_changed.connect(self._sync_activation)
        self.navigation.project_filter_changed.connect(self._on_project_filter_changed)
        self.workspace.history_scope_changed.connect(self._on_history_scope_changed)
        self.workspace.subpage_changed.connect(self._on_workspace_subpage_changed)
        self.workspace.workflow_selected.connect(self._on_workflow_selected)
        self.workspace.source_run_open_requested.connect(self._on_workflow_selected)
        self.workspace.debug_panel.derived_run_started.connect(self._on_derived_run_started)
        self.workspace.selection_cleared.connect(self._on_selection_cleared)
        self.definition_adapter.controller.definition_selected.connect(self._on_definition_selected)
        self.definition_adapter.controller.definition_cleared.connect(self._on_definition_cleared)
        self.definition_editor.revision_spin.valueChanged.connect(
            self._on_definition_revision_changed
        )
        self.navigation.definition_list_widget.definition_list.verticalScrollBar().valueChanged.connect(
            self._load_more_definitions_near_end
        )
        selected_filter = self.navigation.project_selector.currentData()
        if isinstance(selected_filter, tuple) and len(selected_filter) == 2:
            self.definition_adapter.set_project_filter(
                selected_filter[0], unassigned=selected_filter[1]
            )
        self.workspace.set_history_scope(True)
        self.controller.set_workflow_history_filter(
            None,
            None,
            unassigned=True,
        )
        self._sync_workflow_subpage(self.navigation.subpage)
        self.workspace.command_state_changed.connect(self._sync_command_surface)
        self._bind_command_surface()
        self._sync_command_surface()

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

    def _bind_command_surface(self) -> None:
        actions = self.workspace.command_surface.command_actions
        editor = self.definition_editor
        graph = editor.graph_widget
        actions["new_definition"].triggered.connect(
            lambda _checked=False: self.definition_adapter.new_definition()
        )
        actions["save_definition"].triggered.connect(
            lambda _checked=False: editor.save_requested.emit()
        )
        actions["save_metadata"].triggered.connect(
            lambda _checked=False: editor.metadata_save_button.click()
        )
        actions["reload_definition"].triggered.connect(
            lambda _checked=False: editor.reload_button.click()
        )
        actions["undo_layout"].triggered.connect(lambda _checked=False: graph.undo_layout_preview())
        actions["redo_layout"].triggered.connect(lambda _checked=False: graph.redo_layout_preview())
        actions["add_node"].triggered.connect(lambda _checked=False: graph.add_node_button.click())
        actions["latest_revision"].triggered.connect(
            lambda _checked=False: editor.latest_requested.emit()
        )
        actions["validate"].triggered.connect(
            lambda _checked=False: editor.validate_requested.emit()
        )
        actions["run_saved_revision"].triggered.connect(
            lambda _checked=False: editor.run_saved_revision_requested.emit()
        )
        actions["refresh"].triggered.connect(lambda _checked=False: self.refresh_current())
        for action_name, mode in (
            ("select_mode", "select"),
            ("pan_mode", "hand"),
            ("scroll_mode", "scroll"),
        ):
            actions[action_name].triggered.connect(
                lambda checked=False, value=mode: self.workspace.set_navigation_mode(value)
            )

    def _sync_command_surface(self) -> None:
        actions = self.workspace.command_surface.command_actions
        workflow_active = self._shell.current_page_index == 1
        definitions_active = workflow_active and self.navigation.subpage == DEFINITIONS_SUBPAGE
        runs_active = workflow_active and self.navigation.subpage == RUN_HISTORY_SUBPAGE
        editor = self.definition_editor
        graph = editor.graph_widget
        presentation = editor.v2_presentation
        list_widget = self.navigation.definition_list_widget

        enabled = {
            "new_definition": definitions_active and list_widget.new_button.isEnabled(),
            "save_definition": definitions_active
            and (editor.create_button.isEnabled() or editor.save_revision_button.isEnabled()),
            "save_metadata": definitions_active and editor.metadata_save_button.isEnabled(),
            "reload_definition": definitions_active and editor.reload_button.isEnabled(),
            "undo_layout": definitions_active
            and graph.layout_undo_button is not None
            and graph.layout_undo_button.isEnabled(),
            "redo_layout": definitions_active
            and graph.layout_redo_button is not None
            and graph.layout_redo_button.isEnabled(),
            "edit_graph": definitions_active
            and presentation is not None
            and presentation.graph_edit_toggle_button.isEnabled(),
            "add_node": definitions_active and graph.add_node_button.isEnabled(),
            "latest_revision": definitions_active and editor.latest_button.isEnabled(),
            "validate": definitions_active and editor.validate_button.isEnabled(),
            "run_saved_revision": definitions_active
            and editor.run_saved_revision_button.isEnabled(),
            "refresh": workflow_active,
            "show_history": definitions_active,
            "show_definition_details": definitions_active,
            "show_run_details": runs_active,
            "select_mode": workflow_active,
            "pan_mode": workflow_active,
            "scroll_mode": workflow_active,
        }
        for name, state in enabled.items():
            actions[name].setEnabled(state)

        for name in (
            "save_definition",
            "undo_layout",
            "redo_layout",
            "edit_graph",
            "add_node",
            "validate",
            "run_saved_revision",
        ):
            button = self.workspace.command_surface.toolbar.widgetForAction(actions[name])
            if button is not None:
                button.setVisible(definitions_active)
        for name in ("select_mode", "pan_mode"):
            button = self.workspace.command_surface.toolbar.widgetForAction(actions[name])
            if button is not None:
                button.setVisible(workflow_active)
        self.workspace._sync_navigation_mode_actions()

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
        self.workspace.debug_panel.shutdown()
        self.workspace.run_debug_panel.shutdown()
        self._window_visible = False
        for signal, handler in (
            (self.navigation.subpage_selected, self._on_subpage_selected),
            (self.workspace.workflow_selected, self._on_workflow_selected),
            (self.workspace.selection_cleared, self._on_selection_cleared),
            (self.workspace.subpage_changed, self._on_workspace_subpage_changed),
            (self.definition_adapter.controller.definition_selected, self._on_definition_selected),
            (self.definition_adapter.controller.definition_cleared, self._on_definition_cleared),
            (self.workspace.graph_visibility_changed, self._on_graph_visibility_changed),
            (
                self.workspace.graph_v2_widget.child_graph_requested,
                self.controller._request_child_graph,
            ),
            (
                self.workspace.graph_v2_widget.refresh_events_requested,
                self.controller._reload_graph_events,
            ),
            (
                self.workspace.graph_v2_widget.scope_changed,
                self.controller._on_execution_scope_changed,
            ),
        ):
            try:
                signal.disconnect(handler)
            except (RuntimeError, TypeError):
                pass
        self.controller.shutdown()

    def set_window_visible(self, visible: bool) -> None:
        if self._window_visible == visible:
            return
        self._window_visible = visible
        self._sync_activation()

    def refresh_current(self) -> bool:
        if self._shell.current_page_index != 1:
            return False
        if self.is_definitions_active:
            self.definition_adapter.refresh()
            self.controller.refresh()
        elif self.is_run_history_active:
            self.controller.refresh()
        return True

    def route_new_action(self, thread_action: Callable[[], None]) -> None:
        if self._shell.current_page_index == 0:
            thread_action()
        elif self.is_run_history_active:
            self.controller._start_new_workflow()
        elif self.navigation.subpage == DEFINITIONS_SUBPAGE and self.is_definitions_active:
            self.definition_adapter.new_definition()

    def _on_ad_hoc_accepted(self, workflow_id: str) -> None:
        self.workspace.set_history_scope(True)
        self.controller.set_workflow_history_filter(
            None,
            None,
            unassigned=True,
        )
        self.controller._pending_selected_workflow_id = workflow_id
        self.workspace.set_selected_workflow_id(workflow_id)
        if not self._window_visible or self._shell.current_page_index == 0:
            self.navigation.select_subpage(RUN_HISTORY_SUBPAGE)

    def _on_saved_run_accepted(self, workflow_id: str) -> None:
        self.workspace.set_selected_workflow_id(workflow_id)
        self.navigation.select_subpage(RUN_HISTORY_SUBPAGE)

    def _on_derived_run_started(self, payload: object) -> None:
        if not isinstance(payload, Mapping):
            return
        workflow_id = payload.get("workflow_id")
        source_workflow_id = payload.get("source_workflow_id")
        if (
            not isinstance(workflow_id, str)
            or not workflow_id
            or not isinstance(source_workflow_id, str)
            or not source_workflow_id
        ):
            return
        if self.workspace.selected_workflow_id == source_workflow_id:
            self.controller.saved_run_accepted(workflow_id)
        else:
            self.controller._request_list()

    def _on_workflow_selected(self, workflow_id: str) -> None:
        self.controller._on_workflow_selected(workflow_id)
        self.workspace.set_selected_workflow_id(workflow_id)

    def _on_selection_cleared(self) -> None:
        self.controller._on_selection_cleared()
        self.navigation.select_subpage(DEFINITIONS_SUBPAGE)
        self.workspace.set_selected_workflow_id(None)

    def _on_graph_visibility_changed(self, _active: bool) -> None:
        self._sync_graph_visibility()

    def _on_project_filter_changed(self, selection: object) -> None:
        if not isinstance(selection, tuple) or len(selection) != 2:
            return
        project_id, unassigned = selection
        if (project_id is not None and not isinstance(project_id, str)) or not isinstance(
            unassigned, bool
        ):
            return
        previous_project_id, previous_unassigned = self.definition_adapter.controller.project_filter
        if not self.definition_adapter.set_project_filter(project_id, unassigned=unassigned):
            self.navigation.select_project_filter(
                previous_project_id,
                unassigned=previous_unassigned,
            )
            return
        self.definition_editor.set_default_project(project_id)
        self.navigation.select_subpage(DEFINITIONS_SUBPAGE)
        self.workspace.set_history_scope(True)
        self.controller.set_workflow_history_filter(
            None,
            None,
            unassigned=True,
        )

    def _on_history_scope_changed(self, unassigned: bool) -> None:
        if unassigned:
            self.controller.set_workflow_history_filter(
                None,
                None,
                unassigned=True,
            )
            return
        self._set_selected_revision_history_filter()

    def _on_definition_selected(self, definition_id: str) -> None:
        row = self.navigation.definition_list_widget.row_for(definition_id)
        if row is not None:
            project_id = row.get("project_id")
            title = row.get("title")
            version = row.get("metadata_version")
            self.definition_editor.set_metadata_state(
                definition_id=definition_id,
                project_id=project_id if isinstance(project_id, str) else None,
                title=title if isinstance(title, str) else None,
                version=version if type(version) is int else 0,
            )
        self.workspace.set_history_scope(False, selected_revision_available=True)
        latest = row.get("latest_revision") if row is not None else None
        self.controller.set_workflow_history_filter(
            definition_id,
            latest if type(latest) is int else None,
        )

    def _on_definition_cleared(self) -> None:
        self.workspace.set_history_scope(True)
        self.controller.set_workflow_history_filter(
            None,
            None,
            unassigned=True,
        )

    def _on_definition_revision_changed(self, revision: int) -> None:
        definition_id = self.definition_session.current_definition_id
        if definition_id is None:
            return
        if self.definition_editor.revision_spin.value() != revision:
            return
        self.controller.set_workflow_history_filter(
            definition_id,
            revision if revision > 0 else None,
        )

    def _set_selected_revision_history_filter(self) -> None:
        definition_id = self.definition_session.current_definition_id
        revision = self.definition_session.selected_revision
        self.controller.set_workflow_history_filter(
            definition_id,
            revision if definition_id is not None and revision > 0 else None,
        )

    def _load_more_definitions_near_end(self, value: int) -> None:
        scrollbar = self.navigation.definition_list_widget.definition_list.verticalScrollBar()
        if value >= scrollbar.maximum() - 8:
            self.definition_adapter.load_more()

    def _sync_graph_visibility(self) -> None:
        active = self.is_graph_active
        if active == self._graph_visible:
            return
        self._graph_visible = active
        self.controller._on_graph_visibility_changed(active)

    def _on_subpage_selected(self, subpage: str) -> None:
        self._sync_workflow_subpage(subpage)
        self._sync_activation()

    def _on_workspace_subpage_changed(self, subpage: str) -> None:
        self.navigation.select_subpage(subpage)

    def _sync_workflow_subpage(self, subpage: str) -> None:
        self.workspace.set_subpage(subpage)
        self._shell.set_workflow_subpage(subpage)

    def _sync_activation(self, _page_index: int | None = None) -> None:
        self._sync_graph_visibility()
        if self._window_visible and self._shell.current_page_index == 1:
            self.definition_adapter.open()
            self.controller.activate()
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
