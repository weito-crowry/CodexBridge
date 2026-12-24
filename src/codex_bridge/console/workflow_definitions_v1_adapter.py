from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Literal, cast

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

from ..config import WorkflowProjectConfig
from .i18n import tr
from .workflow_definition_controller import (
    WorkflowDefinitionController,
    WorkflowDefinitionViewPort,
    WorkflowSavedRunSession,
    WorkflowSavedRunSessionFactory,
)
from .workflow_definition_messages import workflow_definition_error_message
from .workflow_definition_session import DefinitionEditingSession, SavedWorkflowRevision
from .workflow_definitions_dialog import (
    WorkflowDefinitionEditorWidget,
    WorkflowDefinitionListWidget,
    WorkflowDefinitionsDialog,
)
from .workflow_saved_run_dialog import SavedWorkflowRunDialog


class _WorkflowDefinitionsViewBinding(WorkflowDefinitionViewPort):
    """Binds one controller to an editor and a separately placed definition list."""

    def __init__(
        self,
        editor: WorkflowDefinitionEditorWidget,
        definition_list: WorkflowDefinitionListWidget,
        surface: QWidget | None,
    ) -> None:
        self.editor = editor
        self.definition_list = definition_list
        self.surface = surface

    def show(self) -> None:
        if self.surface is not None:
            self.surface.show()

    def raise_(self) -> None:
        if self.surface is not None:
            self.surface.raise_()

    def activateWindow(self) -> None:
        if self.surface is not None:
            self.surface.activateWindow()

    def prepare_open(self) -> None:
        if isinstance(self.surface, WorkflowDefinitionsDialog):
            self.surface.prepare_open()
        else:
            self.editor.prepare_open()

    def set_status(self, message: str) -> None:
        self.editor.set_status(message)

    def set_definition_rows(
        self,
        rows: Sequence[Mapping[str, object]],
        next_cursor: str | None,
        *,
        append: bool,
    ) -> None:
        self.definition_list.set_definition_rows(rows, next_cursor, append=append)

    def select_list_definition(self, definition_id: str | None) -> None:
        self.definition_list.select_list_definition(definition_id)

    def set_latest_revision(self, revision: int) -> None:
        self.editor.render_latest_revision(revision)

    def set_latest_available(self, available: bool) -> None:
        self.editor.render_latest_available(available)

    def set_definition_busy(self, busy: bool) -> None:
        self.editor.render_definition_busy(busy)

    def set_saved_run_availability(
        self, *, bridge_ready: bool, busy: bool, reason: str | None = None
    ) -> None:
        self.editor.set_saved_run_availability(
            bridge_ready=bridge_ready,
            busy=busy,
            reason=reason,
        )

    def saved_run_availability_reason(self) -> str | None:
        return self.editor.saved_run_availability_reason()

    def restore_revision_selector(self) -> None:
        self.editor.restore_revision_selector()

    def begin_new_draft(self) -> None:
        self.editor.render_new_draft()

    def discard_draft(self) -> None:
        self.editor.render_discarded_draft()

    def render_new_draft(self) -> None:
        self.editor.render_new_draft()

    def render_discarded_draft(self) -> None:
        self.editor.render_discarded_draft()

    def clear_unapplied_graph_fragment(self) -> None:
        self.editor.graph_widget.clear_unapplied_property_fragment()

    def load_revision(
        self,
        payload: Mapping[str, object],
        *,
        definition_id: str,
        latest_revision: int,
        selected_revision: int,
    ) -> bool:
        return self.editor.load_revision(
            payload,
            definition_id=definition_id,
            latest_revision=latest_revision,
            selected_revision=selected_revision,
        )

    def render_revision(self, payload: Mapping[str, object]) -> None:
        self.editor.render_revision(payload)

    def capture_saved_layout_preview_generation(
        self, definition_id: str, definition_revision: int
    ) -> int | None:
        return self.editor.capture_saved_layout_preview_generation(
            definition_id, definition_revision
        )

    def apply_saved_layout(
        self,
        definition_id: str,
        definition_revision: int,
        layout_revision: int,
        layout: object,
        *,
        expected_preview_generation: int,
    ) -> Literal["applied", "ignored", "invalid"]:
        return self.editor.apply_saved_layout(
            definition_id,
            definition_revision,
            layout_revision,
            layout,
            expected_preview_generation=expected_preview_generation,
        )

    @property
    def has_unsaved_changes(self) -> bool:
        return self.editor.has_unsaved_changes

    @property
    def layout_baseline_loaded(self) -> bool:
        return self.editor.layout_baseline_loaded

    @property
    def layout_baseline_revision(self) -> int | None:
        return self.editor.layout_baseline_revision

    @property
    def layout_editing_enabled(self) -> bool:
        return self.editor.layout_editing_enabled

    @property
    def layout_source_eligible(self) -> bool:
        return self.editor.layout_source_eligible

    @property
    def layout_gesture_active(self) -> bool:
        return self.editor.layout_gesture_active

    @property
    def layout_save_in_flight(self) -> bool:
        return self.editor.layout_save_in_flight

    @property
    def layout_refresh_required(self) -> bool:
        return self.editor.layout_refresh_required

    @property
    def layout_preview_generation(self) -> int:
        return self.editor.layout_preview_generation

    def layout_preview_snapshot(self) -> dict[str, object] | None:
        return self.editor.layout_preview_snapshot()

    def discard_layout_preview(self) -> bool:
        return self.editor.discard_layout_preview()

    def commit_saved_layout_preview(self) -> None:
        self.editor.commit_saved_layout_preview()

    def set_saved_layout_request_state(
        self,
        *,
        loading: bool | None = None,
        saving: bool | None = None,
        refresh_required: bool | None = None,
    ) -> None:
        self.editor.set_saved_layout_request_state(
            loading=loading,
            saving=saving,
            refresh_required=refresh_required,
        )

    def set_validation_result(self, payload: object, *, fingerprint: str) -> bool:
        return self.editor.set_validation_result(payload, fingerprint=fingerprint)

    def render_validation_result(self, payload: object) -> None:
        self.editor.render_validation_result(payload)

    def set_validation_error(self, code: str) -> None:
        self.editor.render_validation_error(code)

    def set_mutation_state(
        self,
        *,
        in_flight: bool = False,
        unknown: bool = False,
        retry_allowed: bool = False,
    ) -> None:
        self.editor.render_mutation_state(
            in_flight=in_flight,
            unknown=unknown,
            retry_allowed=retry_allowed,
        )

    def clear_mutation_state(self) -> None:
        self.editor.render_mutation_state()

    def set_request_status(self, text: str) -> None:
        self.editor.set_request_status(text)

    def close(self, *, force: bool = False) -> bool:
        if self.surface is None:
            if force:
                self.editor.stop_graph_refresh()
            return True
        if force and isinstance(self.surface, WorkflowDefinitionsDialog):
            self.surface.force_close()
            return True
        return self.surface.close()


class _SavedWorkflowRunSession(WorkflowSavedRunSession):
    def __init__(self, dialog: SavedWorkflowRunDialog) -> None:
        self._dialog = dialog

    @property
    def definition(self) -> SavedWorkflowRevision:
        return self._dialog.definition

    @property
    def dialog(self) -> SavedWorkflowRunDialog:
        return self._dialog

    def raise_and_activate(self) -> None:
        self._dialog.raise_()
        self._dialog.activateWindow()

    def show(self) -> None:
        self._dialog.show()
        self.raise_and_activate()

    def hide(self) -> None:
        self._dialog.hide()

    def confirm_console_exit(self) -> bool:
        return self._dialog.confirm_console_exit()

    def set_available(self, available: bool) -> None:
        self._dialog.set_available(available)

    def set_retry_allowed(self, allowed: bool) -> None:
        self._dialog.set_retry_allowed(allowed)

    def set_submitting(self) -> None:
        self._dialog.set_submitting()

    def set_unknown(self, *, retry_allowed: bool, message: str) -> None:
        self._dialog.set_unknown(retry_allowed=retry_allowed, message=message)

    def set_failure(self, code: str) -> None:
        self._dialog.set_failure(code)

    def accept_run(self) -> None:
        self._dialog.accept_run()

    def close(self, *, force: bool = False) -> bool:
        if force:
            self._dialog.force_close()
            return True
        return self._dialog.close()


class _SavedWorkflowRunSessionFactory(WorkflowSavedRunSessionFactory):
    def __init__(
        self,
        parent: QWidget,
        *,
        modal: bool = True,
        projects: Sequence[WorkflowProjectConfig] = (),
    ) -> None:
        self._parent = parent
        self._modal = modal
        self._projects = tuple(projects)

    def open(
        self,
        definition: SavedWorkflowRevision,
        allowed_roots: Sequence[str],
        *,
        on_submit: Callable[[object], None],
        on_retry: Callable[[], None],
        on_discard: Callable[[], None],
        on_closed: Callable[[WorkflowSavedRunSession], None],
    ) -> WorkflowSavedRunSession:
        dialog = SavedWorkflowRunDialog(
            definition,
            allowed_roots,
            self._parent,
            projects=self._projects,
        )
        dialog.setModal(self._modal)
        session = _SavedWorkflowRunSession(dialog)
        dialog.submitted.connect(on_submit)
        dialog.retry_requested.connect(on_retry)
        dialog.unknown_discard_requested.connect(on_discard)

        def finished() -> None:
            on_closed(session)
            dialog.deleteLater()

        dialog.closed.connect(finished)
        return session


class WorkflowDefinitionsV1Adapter(QObject):
    """Owns V1 definition widgets and connects them to the widget-free controller."""

    opened = Signal()
    closed = Signal()
    saved_run_accepted = Signal(str)

    def __init__(
        self,
        parent: QWidget,
        client: object,
        allowed_roots: Sequence[str],
        readiness_provider: Callable[[], tuple[bool, str | None]],
    ) -> None:
        super().__init__(parent)
        self._session = DefinitionEditingSession()
        self._dialog = WorkflowDefinitionsDialog(parent, session=self._session)
        self._view = _WorkflowDefinitionsViewBinding(
            self._dialog.editor,
            self._dialog.definition_list_widget,
            self._dialog,
        )
        self._controller = WorkflowDefinitionController(
            client=client,
            allowed_roots=allowed_roots,
            readiness_provider=readiness_provider,
            view=self._view,
            session=self._session,
            confirm_discard=lambda action: self._dialog.confirm_discard(action),
            confirm_pending_mutation_discard=self._confirm_pending_mutation_discard,
            saved_run_sessions=_SavedWorkflowRunSessionFactory(self._dialog),
            parent=self,
        )
        self._connect_dialog_actions()
        self._controller.opened.connect(self.opened)
        self._controller.closed.connect(self.closed)
        self._controller.saved_run_accepted.connect(self.saved_run_accepted)

    @property
    def dialog(self) -> WorkflowDefinitionsDialog:
        return self._dialog

    @property
    def controller(self) -> WorkflowDefinitionController:
        return self._controller

    @property
    def is_open(self) -> bool:
        return self._controller.is_open

    @property
    def has_inflight_mutation(self) -> bool:
        return self._controller.has_inflight_mutation

    @property
    def has_pending_saved_run(self) -> bool:
        return self._controller.has_pending_saved_run

    @property
    def _saved_run_dialog(self) -> SavedWorkflowRunDialog | None:
        session = self._controller._saved_run_session
        return session.dialog if isinstance(session, _SavedWorkflowRunSession) else None

    def open(self) -> None:
        self._controller.open()

    def close(self, *, force: bool = False) -> None:
        self._controller.close(force=force)

    def notify_readiness_changed(self) -> None:
        self._controller.notify_readiness_changed()

    def shutdown(self) -> None:
        self._controller.shutdown()

    def activate_view(self) -> None:
        self._controller.activate_view()

    def deactivate_view(self) -> None:
        self._controller.deactivate_view()

    def _connect_dialog_actions(self) -> None:
        dialog = self._dialog
        controller = self._controller
        dialog.refresh_requested.connect(controller.refresh)
        dialog.load_more_requested.connect(controller.load_more)
        dialog.new_definition_requested.connect(controller._new_definition)
        dialog.definition_selected.connect(controller._select_definition)
        dialog.revision_requested.connect(controller._select_revision)
        dialog.latest_requested.connect(controller._select_latest)
        dialog.reload_requested.connect(controller._reload_selected)
        dialog.validate_requested.connect(controller._validate_draft)
        dialog.save_requested.connect(controller._save_draft)
        dialog.layout_save_requested.connect(controller.save_layout)
        dialog.layout_refresh_requested.connect(controller.refresh_layout)
        dialog.retry_requested.connect(controller._retry_pending_mutation)
        dialog.discard_pending_requested.connect(controller._discard_pending_mutation)
        dialog.close_requested.connect(controller.on_close_confirmed)
        dialog.run_saved_revision_requested.connect(controller._open_saved_run_dialog)
        dialog.finished.connect(lambda _result: controller.on_view_closed())

    def _confirm_pending_mutation_discard(self) -> bool:
        answer = QMessageBox.question(
            self._dialog,
            tr("Discard unresolved save"),
            tr("Discard the unresolved save request? The server may already have applied it."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes


class WorkflowDefinitionsV2Adapter(QObject):
    """Owns one V2 definition session and binds it to the shared editor widget."""

    opened = Signal()
    closed = Signal()
    saved_run_accepted = Signal(str)

    def __init__(
        self,
        parent: QWidget,
        client: object,
        allowed_roots: Sequence[str],
        readiness_provider: Callable[[], tuple[bool, str | None]],
        editor: WorkflowDefinitionEditorWidget,
        definition_list: WorkflowDefinitionListWidget,
        *,
        projects: Sequence[WorkflowProjectConfig] = (),
        saved_run_start_allowed: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self._parent_widget = parent
        self._client = client
        self._editor = editor
        self._definition_list = definition_list
        self._metadata_request_number = 0
        self._metadata_generation = 0
        self._metadata_request: tuple[str, str, int] | None = None
        self._flow_direction_request_number = 0
        self._flow_direction_generation = 0
        self._flow_direction_request: tuple[str, str, int, str, int | None, str | None] | None = (
            None
        )
        self._flow_directions: dict[str, tuple[str, int]] = {}
        self._created_metadata: dict[str, dict[str, object]] = {}
        self._metadata_signal_connections: list[tuple[object, object]] = []
        self._session = editor._session
        self._view = _WorkflowDefinitionsViewBinding(editor, definition_list, None)
        self._view_active = False
        self._shutdown = False
        self._controller = WorkflowDefinitionController(
            client=client,
            allowed_roots=allowed_roots,
            readiness_provider=readiness_provider,
            view=self._view,
            session=self._session,
            confirm_discard=lambda action: self._editor.confirm_discard(action),
            confirm_pending_mutation_discard=self._confirm_pending_mutation_discard,
            saved_run_sessions=_SavedWorkflowRunSessionFactory(
                parent,
                modal=False,
                projects=projects,
            ),
            saved_run_start_allowed=saved_run_start_allowed,
            parent=self,
        )
        self._controller.definition_selected.connect(self._on_metadata_definition_selected)
        self._controller.definition_cleared.connect(self._on_metadata_definition_cleared)
        self._controller.definition_created.connect(self._on_metadata_definition_created)
        self._editor.metadata_update_requested.connect(self._request_metadata_update)
        self._editor.flow_direction_save_requested.connect(self._save_flow_direction)
        self._editor.saved_definition_identity_loaded.connect(
            self._on_saved_definition_identity_loaded
        )
        for signal_name, handler in (
            ("workflow_succeeded", self._metadata_succeeded),
            ("workflow_failed", self._metadata_failed),
        ):
            signal = getattr(client, signal_name, None)
            connect = getattr(signal, "connect", None)
            if callable(connect):
                connect(handler)
                self._metadata_signal_connections.append((signal, handler))
        self._connect_actions()
        self._controller.opened.connect(self.opened)
        self._controller.closed.connect(self.closed)
        self._controller.saved_run_accepted.connect(self.saved_run_accepted)

    @property
    def editor(self) -> WorkflowDefinitionEditorWidget:
        return self._editor

    @property
    def session(self) -> DefinitionEditingSession:
        return self._session

    @property
    def controller(self) -> WorkflowDefinitionController:
        return self._controller

    @property
    def is_open(self) -> bool:
        """Whether the V2 definitions page is visible, not whether its session lives."""
        return self._view_active

    @property
    def session_alive(self) -> bool:
        return self._controller.is_open

    @property
    def has_inflight_mutation(self) -> bool:
        return self._controller.has_inflight_mutation

    @property
    def has_pending_saved_run(self) -> bool:
        return self._controller.has_pending_saved_run

    @property
    def has_saved_run_session(self) -> bool:
        return self._controller._saved_run_session is not None

    def notify_start_availability_changed(self) -> None:
        self._controller._update_saved_run_availability()

    def open(self) -> None:
        if self._shutdown or self._view_active:
            return
        self._view_active = True
        if not self._controller.is_open:
            self._controller.open()
            return
        has_pending_read = (
            self._controller._pending_revision_sync is not None
            or self._controller._interrupted_read is not None
        )
        self._controller.activate_view()
        if (
            not has_pending_read
            and self._controller._inflight is None
            and self._controller._pending_mutation is None
        ):
            self._controller.refresh()
        self._editor.refresh_graph_if_visible()

    def close(self, *, force: bool = False) -> None:
        if force:
            self.deactivate_view()
            return
        if self._editor.confirm_close():
            self.deactivate_view()

    def notify_readiness_changed(self) -> None:
        self._controller.notify_readiness_changed()

    def shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        self._view_active = False
        self._cancel_flow_direction_request()
        self._editor.stop_graph_refresh()
        self._controller.shutdown()
        for signal, handler in self._metadata_signal_connections:
            disconnect = getattr(signal, "disconnect", None)
            if callable(disconnect):
                try:
                    disconnect(handler)
                except (RuntimeError, TypeError):
                    pass
        self._metadata_signal_connections.clear()

    def activate_view(self) -> None:
        self.open()

    def deactivate_view(self) -> None:
        if not self._view_active:
            return
        self._view_active = False
        self._cancel_flow_direction_request()
        self._controller.deactivate_view()
        self._editor.stop_graph_refresh()

    def refresh(self) -> None:
        if self._view_active:
            self._controller.refresh()
            definition_id = self._session.current_definition_id
            if isinstance(definition_id, str):
                self._request_flow_direction(definition_id, force=True)

    def load_more(self) -> None:
        if self._view_active:
            self._controller.load_more()

    def set_project_filter(self, project_id: str | None, *, unassigned: bool) -> bool:
        if not self._controller.set_project_filter(project_id, unassigned=unassigned):
            return False
        self._flow_direction_generation += 1
        self._cancel_flow_direction_request()
        self._editor.graph_widget.set_flow_direction_state(
            "top_to_bottom", 0, loaded=False, loading=False, apply=False
        )
        self._editor.set_default_project(project_id)
        self._editor.set_metadata_state(
            definition_id=None,
            project_id=project_id,
            title=None,
            version=0,
        )
        return True

    def _on_metadata_definition_selected(self, definition_id: str) -> None:
        if self._editor._metadata_definition_id == definition_id:
            if not self._editor.graph_widget._flow_direction_loaded:
                self._begin_flow_direction_selection(definition_id)
            return
        self._metadata_generation += 1
        self._begin_flow_direction_selection(definition_id)
        created = self._created_metadata.get(definition_id)
        if created is not None:
            created_project_id = created.get("project_id")
            created_title = created.get("title")
            self._editor.set_metadata_state(
                definition_id=definition_id,
                project_id=(created_project_id if isinstance(created_project_id, str) else None),
                title=created_title if isinstance(created_title, str) else None,
                version=0,
            )
            return
        row = self._controller._definition_rows.get(definition_id)
        if row is None:
            return
        project_id = row.get("project_id")
        title = row.get("title")
        version = row.get("metadata_version")
        normalized_project_id = project_id if isinstance(project_id, str) else None
        normalized_title = title if isinstance(title, str) else None
        self._editor.set_metadata_state(
            definition_id=definition_id,
            project_id=normalized_project_id,
            title=normalized_title,
            version=version if type(version) is int else 0,
        )

    def _on_metadata_definition_cleared(self) -> None:
        self._metadata_generation += 1
        self._flow_direction_generation += 1
        self._cancel_flow_direction_request()
        self._editor.graph_widget.set_flow_direction_state(
            "top_to_bottom", 0, loaded=False, loading=False, apply=False
        )
        project_id = self._controller.project_filter[0]
        self._editor.set_metadata_state(
            definition_id=None,
            project_id=project_id,
            title=None,
            version=0,
        )

    def _on_metadata_definition_created(self, definition_id: str) -> None:
        values = self._editor.metadata_values()
        values["definition_id"] = definition_id
        self._created_metadata[definition_id] = values
        project_id = values.get("project_id")
        title = values.get("title")
        self._editor.set_metadata_state(
            definition_id=definition_id,
            project_id=project_id if isinstance(project_id, str) else None,
            title=title if isinstance(title, str) else None,
            version=0,
        )
        self._begin_flow_direction_selection(definition_id)
        if values.get("project_id") is not None or values.get("title") is not None:
            self._request_metadata_update(values)

    def _begin_flow_direction_selection(self, definition_id: str) -> None:
        self._flow_direction_generation += 1
        self._cancel_flow_direction_request()
        cached = self._flow_directions.get(definition_id)
        direction, version = cached if cached is not None else ("top_to_bottom", 0)
        self._editor.graph_widget.set_flow_direction_state(
            direction,
            version,
            loaded=cached is not None,
            loading=True,
            apply=False,
        )
        self._request_flow_direction(definition_id, force=True)

    def _request_flow_direction(self, definition_id: str, *, force: bool) -> None:
        if self._shutdown or not self._view_active:
            return
        if self._flow_direction_request is not None:
            pending = self._flow_direction_request
            if pending[1] == definition_id and pending[3] == "get":
                return
            self._cancel_flow_direction_request()
        if not force and definition_id in self._flow_directions:
            return
        ready, token = self._controller._readiness_snapshot()
        sender = getattr(self._client, "get_control_workflow_definition_flow_direction", None)
        if not ready or not isinstance(token, str) or not callable(sender):
            cached = self._flow_directions.get(definition_id)
            if cached is None:
                self._editor.graph_widget.set_flow_direction_state(
                    "top_to_bottom", 0, loaded=False, loading=False, apply=False
                )
            else:
                self._editor.graph_widget.set_flow_direction_state(
                    cached[0], cached[1], loaded=True, loading=False, apply=False
                )
                if self._editor.graph_widget.flow_direction_status_label is not None:
                    self._editor.graph_widget.flow_direction_status_label.setText(
                        tr("Saved flow direction could not be refreshed.")
                    )
            return
        self._flow_direction_request_number += 1
        key = f"workflow_definition_flow_direction:{self._flow_direction_request_number}"
        generation = self._flow_direction_generation
        self._flow_direction_request = (key, definition_id, generation, "get", None, None)
        self._editor.graph_widget.set_flow_direction_loading(True)
        accepted = sender(definition_id, token, key=key)
        if not accepted and self._flow_direction_request is not None:
            if self._flow_direction_request[0] == key:
                self._flow_direction_request = None
                self._flow_direction_failed_state(definition_id)

    def _save_flow_direction(self, direction: str, expected_version: int) -> None:
        definition_id = self._session.current_definition_id
        graph = self._editor.graph_widget
        if (
            not isinstance(definition_id, str)
            or definition_id != self._editor._metadata_definition_id
            or definition_id != self._controller._selected_definition_id
            or self._session.selected_revision != self._session.latest_revision
            or self._session.read_only
            or self._session.is_dirty
            or not graph.layout_editing_enabled
            or graph._read_only
            or graph._stale
            or graph.graph_view.node_move_gesture_active
            or self._flow_direction_request is not None
            or not graph._flow_direction_loaded
            or type(expected_version) is not int
            or expected_version != graph._flow_direction_version
            or direction not in {"top_to_bottom", "left_to_right", "right_to_left"}
            or direction == graph.flow_direction
        ):
            graph.set_flow_direction_save_failed()
            return
        ready, token = self._controller._readiness_snapshot()
        sender = getattr(self._client, "put_control_workflow_definition_flow_direction", None)
        if not ready or not isinstance(token, str) or not callable(sender):
            graph.set_flow_direction_save_failed()
            return
        self._cancel_flow_direction_request()
        self._flow_direction_request_number += 1
        key = f"workflow_definition_flow_direction:{self._flow_direction_request_number}"
        generation = self._flow_direction_generation
        self._flow_direction_request = (
            key,
            definition_id,
            generation,
            "put",
            expected_version,
            direction,
        )
        graph.set_flow_direction_state(
            graph.flow_direction,
            expected_version,
            loaded=True,
            saving=True,
            apply=False,
        )
        accepted = sender(
            definition_id,
            token,
            expected_version=expected_version,
            flow_direction=direction,
            key=key,
        )
        if not accepted and self._flow_direction_request is not None:
            if self._flow_direction_request[0] == key:
                self._flow_direction_request = None
                graph.set_flow_direction_save_failed()

    def _on_saved_definition_identity_loaded(self, definition_id: str, _revision: int) -> None:
        if definition_id != self._session.current_definition_id:
            return
        cached = self._flow_directions.get(definition_id)
        pending = self._flow_direction_request
        if cached is not None:
            self._editor.graph_widget.set_flow_direction_state(
                cached[0],
                cached[1],
                loaded=True,
                loading=pending is not None and pending[1] == definition_id,
                saving=pending is not None and pending[1] == definition_id and pending[3] == "put",
            )
        elif pending is None or pending[1] != definition_id:
            self._editor.graph_widget.set_flow_direction_state(
                "top_to_bottom", 0, loaded=False, loading=False
            )

    def _request_metadata_update(self, payload: object) -> None:
        if not isinstance(payload, Mapping):
            return
        definition_id = payload.get("definition_id")
        project_id = payload.get("project_id")
        title = payload.get("title")
        expected_version = payload.get("expected_version")
        if (
            not isinstance(definition_id, str)
            or (project_id is not None and not isinstance(project_id, str))
            or (title is not None and not isinstance(title, str))
            or type(expected_version) is not int
            or expected_version < 0
            or self._metadata_request is not None
        ):
            return
        ready, token = self._controller._readiness_snapshot()
        sender = getattr(self._client, "update_control_workflow_definition_metadata", None)
        if not ready or not isinstance(token, str) or not callable(sender):
            self._editor.metadata_status_label.setText(
                workflow_definition_error_message("bridge_not_ready")
            )
            return
        self._metadata_request_number += 1
        key = f"workflow_definition_metadata:{self._metadata_request_number}"
        self._metadata_request = (key, definition_id, self._metadata_generation)
        self._editor.metadata_save_button.setEnabled(False)
        accepted = sender(
            definition_id,
            token,
            {
                "project_id": project_id,
                "title": title,
                "expected_version": expected_version,
            },
            key=key,
        )
        if not accepted and self._metadata_request is not None:
            self._metadata_request = None
            self._editor.metadata_save_button.setEnabled(
                self._editor._metadata_definition_id is not None
            )

    def _metadata_succeeded(self, key: str, _status: int, payload: object) -> None:
        flow_request = self._flow_direction_request
        if flow_request is not None and flow_request[0] == key:
            self._flow_direction_succeeded(key, payload)
            return
        pending = self._metadata_request
        if pending is None or pending[0] != key or not isinstance(payload, Mapping):
            return
        _key, definition_id, generation = pending
        if (
            payload.get("definition_id") != definition_id
            or type(payload.get("version")) is not int
            or payload["version"] < 1
        ):
            self._metadata_failed(key, 0, "invalid_response")
            return
        self._metadata_request = None
        row = self._controller._definition_rows.get(definition_id)
        if row is not None:
            row.update(
                {
                    "project_id": payload.get("project_id"),
                    "title": payload.get("title"),
                    "metadata_version": payload["version"],
                    "metadata_updated_at": payload.get("updated_at"),
                }
            )
            self._definition_list.set_definition_rows(
                tuple(self._controller._definition_rows.values()),
                self._controller._next_cursor,
                append=False,
            )
        if (
            generation == self._metadata_generation
            and definition_id == self._controller._selected_definition_id
        ):
            project_id = payload.get("project_id")
            title = payload.get("title")
            self._editor.set_metadata_state(
                definition_id=definition_id,
                project_id=project_id if isinstance(project_id, str) else None,
                title=title if isinstance(title, str) else None,
                version=payload["version"],
            )
            self._editor.metadata_status_label.setText(tr("Title and project saved"))
        self._created_metadata.pop(definition_id, None)
        self._editor.metadata_save_button.setEnabled(
            self._editor._metadata_definition_id is not None
        )

    def _metadata_failed(self, key: str, _status: int, code: str) -> None:
        flow_request = self._flow_direction_request
        if flow_request is not None and flow_request[0] == key:
            self._flow_direction_failed(key, code)
            return
        pending = self._metadata_request
        if pending is None or pending[0] != key:
            return
        self._metadata_request = None
        _key, definition_id, generation = pending
        if (
            generation == self._metadata_generation
            and definition_id == self._controller._selected_definition_id
        ):
            self._editor.metadata_status_label.setText(workflow_definition_error_message(code))
        self._editor.metadata_save_button.setEnabled(
            self._editor._metadata_definition_id is not None
        )
        if code == "metadata_conflict":
            self._controller.refresh()

    def _flow_direction_succeeded(self, key: str, payload: object) -> None:
        pending = self._flow_direction_request
        if pending is None or pending[0] != key:
            return
        self._flow_direction_request = None
        _key, definition_id, generation, kind, expected_version, requested_direction = pending
        direction = payload.get("flow_direction") if isinstance(payload, Mapping) else None
        version = payload.get("version") if isinstance(payload, Mapping) else None
        valid = (
            isinstance(payload, Mapping)
            and payload.get("definition_id") == definition_id
            and isinstance(direction, str)
            and direction in {"top_to_bottom", "left_to_right", "right_to_left", "bottom_to_top"}
            and type(version) is int
            and version >= 0
        )
        if not valid:
            self._flow_direction_failed_state(definition_id)
            return
        confirmed_direction = cast(str, direction)
        confirmed_version = cast(int, version)
        if kind == "put" and (
            type(expected_version) is not int
            or confirmed_version <= expected_version
            or confirmed_direction != requested_direction
        ):
            self._flow_direction_failed_state(definition_id)
            return
        self._flow_directions[definition_id] = (confirmed_direction, confirmed_version)
        if (
            generation == self._flow_direction_generation
            and definition_id == self._controller._selected_definition_id
        ):
            is_loaded = self._session.current_definition_id == definition_id
            self._editor.graph_widget.set_flow_direction_state(
                confirmed_direction,
                confirmed_version,
                loaded=True,
                loading=False,
                saving=False,
                apply=is_loaded,
            )
            if kind == "put" and is_loaded:
                if self._editor.graph_widget.flow_direction_status_label is not None:
                    self._editor.graph_widget.flow_direction_status_label.setText(
                        tr("Flow direction saved")
                    )

    def _flow_direction_failed(self, key: str, code: str) -> None:
        pending = self._flow_direction_request
        if pending is None or pending[0] != key:
            return
        self._flow_direction_request = None
        _key, definition_id, generation, kind, _expected_version, _direction = pending
        if (
            generation != self._flow_direction_generation
            or definition_id != self._controller._selected_definition_id
        ):
            return
        if kind == "put":
            self._editor.graph_widget.set_flow_direction_save_failed()
            if code == "flow_direction_conflict":
                if self._editor.graph_widget.flow_direction_status_label is not None:
                    self._editor.graph_widget.flow_direction_status_label.setText(
                        tr("Flow direction changed elsewhere; refreshing the saved value.")
                    )
                self._request_flow_direction(definition_id, force=True)
                return
        self._flow_direction_failed_state(definition_id)

    def _flow_direction_failed_state(self, definition_id: str) -> None:
        cached = self._flow_directions.get(definition_id)
        if definition_id != self._controller._selected_definition_id:
            return
        if cached is None:
            self._editor.graph_widget.set_flow_direction_state(
                "top_to_bottom", 0, loaded=False, loading=False, saving=False, apply=False
            )
        else:
            is_loaded = self._session.current_definition_id == definition_id
            self._editor.graph_widget.set_flow_direction_state(
                cached[0],
                cached[1],
                loaded=True,
                loading=False,
                saving=False,
                apply=is_loaded,
            )
            if self._editor.graph_widget.flow_direction_status_label is not None:
                self._editor.graph_widget.flow_direction_status_label.setText(
                    tr("Saved flow direction could not be refreshed.")
                )

    def _cancel_flow_direction_request(self) -> None:
        pending = self._flow_direction_request
        self._flow_direction_request = None
        if pending is None:
            return
        abort = getattr(self._client, "abort_workflow_request", None)
        if callable(abort):
            abort(pending[0])

    def new_definition(self) -> None:
        if self._view_active:
            self._controller._new_definition()

    def confirm_exit(self) -> bool:
        if not self._controller.is_open:
            return True
        controller = self._controller
        if controller._inflight is not None and controller._inflight.kind == "layout_save":
            self._editor.set_status(tr("Wait for layout save to finish before closing."))
            return False
        pending_mutation = controller._pending_mutation
        approved_mutation_id = (
            pending_mutation.mutation_id if pending_mutation is not None else None
        )
        if pending_mutation is not None:
            if not self._confirm_pending_mutation_discard():
                return False

        draft_generation = self._session.draft_generation
        discard_draft = self._editor.has_unsaved_changes
        if discard_draft:
            answer = QMessageBox.question(
                self._editor,
                tr("Discard unsaved definition"),
                tr(
                    "Discard unsaved definition and layout changes before {p0}?",
                    p0=tr("closing the Console"),
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False
            if self._session.draft_generation != draft_generation:
                return False

        current_pending = controller._pending_mutation
        inflight = controller._inflight
        inflight_mutation = (
            inflight if inflight is not None and inflight.kind in {"create", "update"} else None
        )
        if approved_mutation_id is None:
            if current_pending is not None or inflight_mutation is not None:
                return False
        elif (
            current_pending is not None and current_pending.mutation_id != approved_mutation_id
        ) or (
            inflight_mutation is not None and inflight_mutation.mutation_id != approved_mutation_id
        ):
            return False

        if approved_mutation_id is not None:
            if inflight_mutation is not None:
                controller._cancel_inflight()
            current_pending = controller._pending_mutation
            if current_pending is not None and current_pending.mutation_id == approved_mutation_id:
                controller._pending_mutation = None
                self._session.set_mutation_state("idle")
                self._view.clear_mutation_state()

        if (
            discard_draft
            and self._editor.has_unsaved_changes
            and self._session.draft_generation == draft_generation
        ):
            controller.on_close_confirmed()
        return True

    def _connect_actions(self) -> None:
        controller = self._controller
        self._definition_list.refresh_requested.connect(self.refresh)
        self._definition_list.load_more_requested.connect(self.load_more)
        self._definition_list.new_definition_requested.connect(self.new_definition)
        self._definition_list.definition_selected.connect(controller._select_definition)
        self._editor.revision_requested.connect(controller._select_revision)
        self._editor.latest_requested.connect(controller._select_latest)
        self._editor.reload_requested.connect(controller._reload_selected)
        self._editor.validate_requested.connect(controller._validate_draft)
        self._editor.save_requested.connect(controller._save_draft)
        self._editor.layout_save_requested.connect(controller.save_layout)
        self._editor.layout_refresh_requested.connect(controller.refresh_layout)
        self._editor.run_saved_revision_requested.connect(controller._open_saved_run_dialog)
        self._editor.retry_requested.connect(controller._retry_pending_mutation)
        self._editor.discard_pending_requested.connect(controller._discard_pending_mutation)
        self._editor.close_requested.connect(controller.on_close_confirmed)

    def _confirm_pending_mutation_discard(self) -> bool:
        answer = QMessageBox.question(
            self._parent_widget,
            tr("Discard unresolved save"),
            tr("Discard the unresolved save request? The server may already have applied it."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes
