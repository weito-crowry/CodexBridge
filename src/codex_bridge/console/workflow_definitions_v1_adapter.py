from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

from .i18n import tr
from .workflow_definition_controller import (
    WorkflowDefinitionController,
    WorkflowDefinitionViewPort,
    WorkflowSavedRunSession,
    WorkflowSavedRunSessionFactory,
)
from .workflow_definition_session import DefinitionEditingSession, SavedWorkflowRevision
from .workflow_definitions_dialog import WorkflowDefinitionsDialog
from .workflow_saved_run_dialog import SavedWorkflowRunDialog


class _WorkflowDefinitionsDialogPort(WorkflowDefinitionViewPort):
    def __init__(self, dialog: WorkflowDefinitionsDialog) -> None:
        self.dialog = dialog

    def show(self) -> None:
        self.dialog.show()

    def raise_(self) -> None:
        self.dialog.raise_()

    def activateWindow(self) -> None:
        self.dialog.activateWindow()

    def prepare_open(self) -> None:
        self.dialog.prepare_open()

    def set_status(self, message: str) -> None:
        self.dialog.set_status(message)

    def set_definition_rows(
        self,
        rows: Sequence[Mapping[str, object]],
        next_cursor: str | None,
        *,
        append: bool,
    ) -> None:
        self.dialog.set_definition_rows(rows, next_cursor, append=append)

    def select_list_definition(self, definition_id: str | None) -> None:
        self.dialog.select_list_definition(definition_id)

    def set_latest_revision(self, revision: int) -> None:
        self.dialog.render_latest_revision(revision)

    def set_latest_available(self, available: bool) -> None:
        self.dialog.render_latest_available(available)

    def set_definition_busy(self, busy: bool) -> None:
        self.dialog.render_definition_busy(busy)

    def set_saved_run_availability(self, *, bridge_ready: bool, busy: bool) -> None:
        self.dialog.render_saved_run_availability(bridge_ready=bridge_ready, busy=busy)

    def restore_revision_selector(self) -> None:
        self.dialog.restore_revision_selector()

    def begin_new_draft(self) -> None:
        self.dialog.render_new_draft()

    def discard_draft(self) -> None:
        self.dialog.render_discarded_draft()

    def render_new_draft(self) -> None:
        self.dialog.render_new_draft()

    def render_discarded_draft(self) -> None:
        self.dialog.render_discarded_draft()

    def clear_unapplied_graph_fragment(self) -> None:
        self.dialog.graph_widget.clear_unapplied_property_fragment()

    def load_revision(
        self,
        payload: Mapping[str, object],
        *,
        definition_id: str,
        latest_revision: int,
        selected_revision: int,
    ) -> bool:
        return self.dialog.load_revision(
            payload,
            definition_id=definition_id,
            latest_revision=latest_revision,
            selected_revision=selected_revision,
        )

    def render_revision(self, payload: Mapping[str, object]) -> None:
        self.dialog.render_revision(payload)

    def set_validation_result(self, payload: object, *, fingerprint: str) -> bool:
        return self.dialog.set_validation_result(payload, fingerprint=fingerprint)

    def render_validation_result(self, payload: object) -> None:
        self.dialog.render_validation_result(payload)

    def set_validation_error(self, code: str) -> None:
        self.dialog.render_validation_error(code)

    def set_mutation_state(
        self,
        *,
        in_flight: bool = False,
        unknown: bool = False,
        retry_allowed: bool = False,
    ) -> None:
        self.dialog.render_mutation_state(
            in_flight=in_flight,
            unknown=unknown,
            retry_allowed=retry_allowed,
        )

    def clear_mutation_state(self) -> None:
        self.dialog.render_mutation_state()

    def set_request_status(self, text: str) -> None:
        self.dialog.set_request_status(text)

    def close(self, *, force: bool = False) -> bool:
        if force:
            self.dialog.force_close()
            return True
        return self.dialog.close()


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
    def __init__(self, parent: QWidget) -> None:
        self._parent = parent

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
        dialog = SavedWorkflowRunDialog(definition, allowed_roots, self._parent)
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
        self._view = _WorkflowDefinitionsDialogPort(self._dialog)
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
