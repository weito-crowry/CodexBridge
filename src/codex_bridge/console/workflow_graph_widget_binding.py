from __future__ import annotations

from collections.abc import Callable, Mapping

from .i18n import tr
from .workflow_controller import WorkflowGraphEvents, WorkflowGraphSnapshot
from .workflow_execution_projection import (
    ExecutionIdentity,
    ExecutionLayoutRequestIdentity,
    _valid_definition_id,
)
from .workflow_execution_v2_widget import WorkflowExecutionV2Widget
from .workflow_graph_widget import WorkflowExecutionGraphWidget


class WorkflowGraphWidgetBinding:
    """Adapt the existing schema 1 and schema 2 widgets to the shared graph port."""

    def __init__(
        self,
        legacy: WorkflowExecutionGraphWidget,
        current: WorkflowExecutionV2Widget,
        *,
        active_provider: Callable[[], bool],
        show_schema: Callable[[int], None],
        status_changed: Callable[[str, str | None], None] | None = None,
        snapshot_changed: Callable[[WorkflowGraphSnapshot | None], None] | None = None,
    ) -> None:
        self._legacy = legacy
        self._current = current
        self._active_provider = active_provider
        self._show_schema_callback = show_schema
        self._status_changed = status_changed
        self._snapshot_changed = snapshot_changed

    @property
    def active(self) -> bool:
        return bool(self._active_provider())

    @property
    def has_snapshot(self) -> bool:
        return self._current.snapshot is not None or self._legacy.snapshot_identity is not None

    @property
    def selected_scope_identity(self) -> ExecutionIdentity | None:
        return self._current.selected_scope_identity

    @property
    def root_graph_request_identity(self) -> tuple[str, int, str] | None:
        return self._current.root_graph_request_identity

    @property
    def selected_scope_is_child(self) -> bool:
        return self._current.selected_scope_is_child

    @property
    def layout_request_identity(self) -> ExecutionLayoutRequestIdentity | None:
        return self._current.layout_request_identity

    def event_cursor(self, projection_version: int) -> int:
        return self._current.event_cursor if projection_version == 2 else self._legacy.event_cursor

    def has_child_graph(self, definition_id: str, revision: int) -> bool:
        return self._current.has_child_graph(definition_id, revision)

    def is_child_graph_unavailable(self, definition_id: str, revision: int) -> bool:
        return self._current.is_child_graph_unavailable(definition_id, revision)

    def clear_child_graph_unavailable_cache(self) -> None:
        self._current.clear_child_graph_unavailable_cache()

    def has_root_graph(self, definition_id: str, revision: int) -> bool:
        return self._current.has_root_graph(definition_id, revision)

    def is_root_graph_unavailable(self, definition_id: str, revision: int) -> bool:
        return self._current.is_root_graph_unavailable(definition_id, revision)

    def clear_root_graph_unavailable_cache(self) -> None:
        self._current.clear_root_graph_unavailable_cache()

    def clear_child_graph_cache(self) -> None:
        self._current.clear_child_graph_cache()

    def clear_child_graph_pending(self) -> None:
        self._current.clear_child_graph_pending()

    def set_loading(self, _projection_version: int) -> None:
        state = "refreshing" if self.has_snapshot else "loading"
        self._notify_status(state, None)

    def set_snapshot(
        self,
        workflow_id: str,
        payload: object,
        projection_version: int,
    ) -> WorkflowGraphSnapshot | None:
        if projection_version == 2:
            if not self._current.set_snapshot(workflow_id, payload):
                self._notify_status("failed", tr("Execution graph response was invalid."))
                return None
            snapshot = self._current.snapshot
            if snapshot is None:
                return None
            result = WorkflowGraphSnapshot(
                snapshot.run_id,
                snapshot.workflow_status,
                snapshot.root_definition_id,
                snapshot.root_definition_revision,
            )
        else:
            if not self._legacy.set_snapshot(workflow_id, payload):
                self._notify_status("failed", tr("Execution graph response was invalid."))
                return None
            identity = self._legacy.snapshot_identity
            if identity is None:
                return None
            definition_id: str | None = None
            definition_revision: int | None = None
            if isinstance(payload, Mapping):
                candidate_id = payload.get("root_definition_id")
                candidate_revision = payload.get("root_definition_revision")
                if (
                    _valid_definition_id(candidate_id)
                    and type(candidate_revision) is int
                    and candidate_revision >= 1
                ):
                    definition_id = candidate_id
                    definition_revision = candidate_revision
            result = WorkflowGraphSnapshot(
                identity[1],
                definition_id=definition_id,
                definition_revision=definition_revision,
            )
        self._notify_snapshot(result)
        self._notify_status("success", None)
        return result

    def set_events(
        self,
        projection_version: int,
        after_id: int,
        payload: object,
    ) -> WorkflowGraphEvents | None:
        if projection_version == 2:
            page = self._current.set_events(after_id, payload)
            if page is None:
                self._notify_status("failed", tr("Execution event response was invalid."))
                return None
            result = WorkflowGraphEvents(
                cursor=self._current.event_cursor,
                coverage=page.coverage,
                has_more=page.has_more,
                retry_pending=page.retry_pending,
                reset_required=page.reset_required,
                truncated=page.truncated,
            )
        else:
            if not self._legacy.set_events(payload):
                self._notify_status("failed", tr("Execution event response was invalid."))
                return None
            result = WorkflowGraphEvents(cursor=self._legacy.event_cursor)
        self._notify_status("success", None)
        return result

    def set_child_graph(self, definition_id: str, revision: int, payload: object) -> bool:
        return self._current.set_child_graph(definition_id, revision, payload)

    def set_child_graph_unavailable(self, definition_id: str, revision: int) -> None:
        self._current.set_child_graph_unavailable(definition_id, revision)

    def set_root_graph(self, definition_id: str, revision: int, payload: object) -> bool:
        return self._current.set_root_graph(definition_id, revision, payload)

    def set_root_graph_unavailable(self, definition_id: str, revision: int) -> None:
        self._current.set_root_graph_unavailable(definition_id, revision)

    def set_execution_layout(
        self,
        identity: ExecutionLayoutRequestIdentity,
        layout_revision: int,
        layout: object,
    ) -> bool:
        return self._current.set_execution_layout(identity, layout_revision, layout)

    def set_execution_layout_unavailable(self, identity: ExecutionLayoutRequestIdentity) -> None:
        self._current.set_execution_layout_unavailable(identity)

    def set_execution_flow_direction(
        self, identity: ExecutionIdentity, flow_direction: str
    ) -> bool:
        return self._current.set_execution_flow_direction(identity, flow_direction)

    def set_execution_flow_direction_unavailable(self, identity: ExecutionIdentity) -> None:
        self._current.set_execution_flow_direction_unavailable(identity)

    def set_stale(self, projection_version: int, message: str) -> None:
        if projection_version == 2:
            self._current.set_stale(message)
        else:
            self._legacy.set_error(message)
        self._notify_status("stale", message)

    def set_error(self, projection_version: int, message: str) -> None:
        if projection_version == 2:
            self._current.set_error(message)
        else:
            self._legacy.set_error(message)
        state = (
            "unsupported"
            if message == tr("This execution graph schema is unsupported.")
            else "failed"
        )
        self._notify_status(state, message)

    def clear_projection(self, projection_version: int) -> None:
        if projection_version == 2:
            self._current.clear_data()
            self._notify_snapshot(None)
            self._notify_status("unloaded", None)
        else:
            self._legacy.clear_data()

    def clear(self) -> None:
        self._legacy.clear_data()
        self._current.clear_data()
        self._notify_snapshot(None)
        self._notify_status("unloaded", None)

    def show_schema(self, version: int) -> None:
        self._show_schema_callback(version)

    def _notify_status(self, state: str, message: str | None) -> None:
        if self._status_changed is not None:
            self._status_changed(state, message)

    def _notify_snapshot(self, snapshot: WorkflowGraphSnapshot | None) -> None:
        if self._snapshot_changed is not None:
            self._snapshot_changed(snapshot)
