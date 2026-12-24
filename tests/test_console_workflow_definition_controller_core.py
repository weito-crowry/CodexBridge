from __future__ import annotations

from collections.abc import Callable, Sequence

from codex_bridge.console.workflow_definition_controller import (
    WorkflowDefinitionController,
    WorkflowSavedRunSession,
)
from codex_bridge.console.workflow_definition_session import (
    DefinitionDraftValue,
    DefinitionEditingSession,
    SavedWorkflowRevision,
)


class _Signal:
    def __init__(self) -> None:
        self._slots: list[Callable[..., None]] = []

    def connect(self, slot: Callable[..., None]) -> None:
        self._slots.append(slot)

    def disconnect(self, slot: Callable[..., None]) -> None:
        self._slots.remove(slot)

    def emit(self, *args: object) -> None:
        for slot in tuple(self._slots):
            slot(*args)


class _Client:
    def __init__(self) -> None:
        self.workflow_succeeded = _Signal()
        self.workflow_failed = _Signal()
        self.calls: list[tuple[str, str, str, object]] = []
        self.aborted: list[str] = []

    def get_control_workflow_definitions(
        self, token: str, *, key: str, cursor: str | None, limit: int
    ) -> bool:
        self.calls.append(("list", key, token, {"cursor": cursor, "limit": limit}))
        return True

    def get_control_workflow_definition(
        self, definition_id: str, token: str, *, key: str, revision: int | None = None
    ) -> bool:
        self.calls.append(("detail", key, token, (definition_id, revision)))
        return True

    def validate_control_workflow_definition(
        self, token: str, payload: object, *, key: str
    ) -> bool:
        self.calls.append(("validate", key, token, payload))
        return True

    def create_control_workflow_definition(self, token: str, payload: object, *, key: str) -> bool:
        self.calls.append(("create", key, token, payload))
        return True

    def update_control_workflow_definition(
        self,
        definition_id: str,
        token: str,
        payload: object,
        *,
        etag: str,
        key: str,
    ) -> bool:
        self.calls.append(("update", key, token, (definition_id, payload, etag)))
        return True

    def post_control_saved_workflow(
        self, definition_id: str, token: str, payload: object, *, key: str
    ) -> bool:
        self.calls.append(("saved_start", key, token, (definition_id, payload)))
        return True

    def abort_workflow_request(self, key: str) -> None:
        self.aborted.append(key)

    def succeed(self, call: tuple[str, str, str, object], status: int, payload: object) -> None:
        self.workflow_succeeded.emit(call[1], status, payload)

    def fail(self, call: tuple[str, str, str, object], status: int, code: str) -> None:
        self.workflow_failed.emit(call[1], status, code)


class _View:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
        self.saved_run_reason: str | None = None

    def __getattr__(self, name: str) -> Callable[..., None]:
        def record(*args: object, **kwargs: object) -> None:
            self.calls.append((name, args, kwargs))

        return record

    def set_saved_run_availability(
        self, *, bridge_ready: bool, busy: bool, reason: str | None = None
    ) -> None:
        _ = (bridge_ready, busy)
        self.saved_run_reason = reason
        self.calls.append(("set_saved_run_availability", (), {"reason": reason}))

    def saved_run_availability_reason(self) -> str | None:
        return self.saved_run_reason

    def close(self, *, force: bool = False) -> bool:
        self.calls.append(("close", (), {"force": force}))
        return True


class _SignalSession(WorkflowSavedRunSession):
    def __init__(self, definition: SavedWorkflowRevision) -> None:
        self._definition = definition
        self.accepted = False
        self.unknown: tuple[bool, str] | None = None
        self.retry_allowed = False

    @property
    def definition(self) -> SavedWorkflowRevision:
        return self._definition

    def raise_and_activate(self) -> None:
        pass

    def show(self) -> None:
        pass

    def set_retry_allowed(self, allowed: bool) -> None:
        self.retry_allowed = allowed

    def set_submitting(self) -> None:
        pass

    def set_unknown(self, *, retry_allowed: bool, message: str) -> None:
        self.unknown = (retry_allowed, message)

    def set_failure(self, code: str) -> None:
        self.unknown = (False, code)

    def accept_run(self) -> None:
        self.accepted = True

    def close(self, *, force: bool = False) -> bool:
        return True


class _SavedRunFactory:
    def __init__(self) -> None:
        self.session: _SignalSession | None = None
        self.on_submit: Callable[[object], None] | None = None

    def open(
        self,
        definition: SavedWorkflowRevision,
        allowed_roots: Sequence[str],
        *,
        on_submit: Callable[[object], None],
        on_retry: Callable[[], None],
        on_discard: Callable[[], None],
        on_closed: Callable[[WorkflowSavedRunSession], None],
    ) -> _SignalSession:
        del allowed_roots, on_retry, on_discard, on_closed
        self.session = _SignalSession(definition)
        self.on_submit = on_submit
        return self.session


_DEFINITION_ID = "00000000-0000-4000-8000-000000000001"
_ETAG = '"workflow-definition-v2-' + "d" * 64 + '"'
_ETAG_2 = '"workflow-definition-v2-' + "e" * 64 + '"'


def _summary() -> dict[str, object]:
    return {
        "definition_id": _DEFINITION_ID,
        "latest_revision": 1,
        "document_name": "Recipe",
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": "2026-12-02T00:00:00+00:00",
        "etag": _ETAG,
    }


def _detail(
    revision: int,
    *,
    source: str = "document:\n  name: Recipe\n",
    etag: str = _ETAG,
) -> dict[str, object]:
    return {
        "definition_id": _DEFINITION_ID,
        "revision": revision,
        "etag": etag,
        "source_yaml": source,
        "max_live_codex_jobs": 2,
        "document_name": "Recipe",
        "created_at": "2026-12-01T00:00:00+00:00",
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
    }


def _loaded_controller() -> tuple[
    _Client,
    _View,
    DefinitionEditingSession,
    WorkflowDefinitionController,
    _SavedRunFactory,
    list[tuple[bool, str | None]],
]:
    client = _Client()
    view = _View()
    session = DefinitionEditingSession()
    saved_runs = _SavedRunFactory()
    readiness = [(True, "token")]
    controller = WorkflowDefinitionController(
        client=client,
        allowed_roots=("C:\\workspace",),
        readiness_provider=lambda: readiness[0],
        view=view,  # type: ignore[arg-type]
        session=session,
        confirm_discard=lambda _action: True,
        confirm_pending_mutation_discard=lambda: True,
        saved_run_sessions=saved_runs,  # type: ignore[arg-type]
    )
    controller.open()
    client.succeed(client.calls[-1], 200, {"definitions": [_summary()], "next_cursor": None})
    client.succeed(client.calls[-1], 200, _detail(1))
    return client, view, session, controller, saved_runs, readiness


def test_common_controller_defers_only_post_save_detail_while_view_is_inactive() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    session.set_draft(DefinitionDraftValue("document:\n  name: Edited\n", 2, False, ""))
    controller._save_draft()
    save_call = client.calls[-1]
    assert save_call[0] == "update"
    controller.deactivate_view()

    client.succeed(
        save_call,
        200,
        {
            "definition_id": _DEFINITION_ID,
            "revision": 2,
            "etag": _ETAG,
        },
    )
    assert session.mutation_state == "idle"
    assert session.selected_revision == 2
    assert session.etag == _ETAG
    assert client.calls[-1] == save_call

    controller.activate_view()
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    assert detail_call[3] == (_DEFINITION_ID, 2)
    client.succeed(detail_call, 200, _detail(2, source="document:\n  name: Edited\n"))
    assert session.selected_revision == 2
    assert session.latest_revision == 2
    assert not session.is_dirty
    controller.shutdown()


def test_saved_ack_detail_sync_survives_hide_while_detail_is_in_flight() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    session.set_draft(DefinitionDraftValue("document:\n  name: Edited\n", 2, False, ""))
    controller._save_draft()
    save_call = client.calls[-1]
    client.succeed(
        save_call,
        200,
        {"definition_id": _DEFINITION_ID, "revision": 2, "etag": _ETAG_2},
    )
    first_detail = client.calls[-1]
    assert first_detail[0] == "detail"
    assert session.definition_busy
    assert session.selected_revision == 2
    assert session.etag == _ETAG_2

    controller.deactivate_view()
    controller.activate_view()
    resumed_detail = client.calls[-1]
    assert resumed_detail[0] == "detail"
    assert resumed_detail[3] == (_DEFINITION_ID, 2)
    assert resumed_detail[1] != first_detail[1]
    assert len([call for call in client.calls if call[0] == "update"]) == 1

    client.succeed(
        first_detail,
        200,
        _detail(2, source="document:\n  name: stale\n", etag=_ETAG_2),
    )
    assert session.draft.source_yaml == "document:\n  name: Edited\n"
    assert session.definition_busy
    client.succeed(
        resumed_detail,
        200,
        _detail(2, source="document:\n  name: Edited\n", etag=_ETAG_2),
    )
    assert session.selected_revision == 2
    assert session.etag == _ETAG_2
    assert not session.is_dirty
    controller.shutdown()


def test_hidden_save_ack_detail_can_be_hidden_and_resumed_repeatedly() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    session.set_draft(DefinitionDraftValue("document:\n  name: Edited\n", 2, False, ""))
    controller._save_draft()
    save_call = client.calls[-1]
    controller.deactivate_view()
    client.succeed(
        save_call,
        200,
        {"definition_id": _DEFINITION_ID, "revision": 2, "etag": _ETAG_2},
    )
    controller.activate_view()
    first_detail = client.calls[-1]
    assert first_detail[0] == "detail" and first_detail[3] == (_DEFINITION_ID, 2)

    controller.deactivate_view()
    controller.activate_view()
    second_detail = client.calls[-1]
    assert second_detail[0] == "detail" and second_detail[3] == (_DEFINITION_ID, 2)
    assert second_detail[1] != first_detail[1]
    assert len([call for call in client.calls if call[0] == "update"]) == 1
    client.succeed(
        second_detail,
        200,
        _detail(2, source="document:\n  name: Edited\n", etag=_ETAG_2),
    )
    assert not session.definition_busy
    assert session.selected_revision == 2
    controller.shutdown()


def test_saved_ack_detail_sync_survives_explicit_close_and_reopen() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    session.set_draft(DefinitionDraftValue("document:\n  name: Edited\n", 2, False, ""))
    controller._save_draft()
    save_call = client.calls[-1]
    client.succeed(
        save_call,
        200,
        {"definition_id": _DEFINITION_ID, "revision": 2, "etag": _ETAG_2},
    )
    first_detail = client.calls[-1]
    assert first_detail[0] == "detail"

    controller.on_view_closed()
    assert not controller.is_open
    assert first_detail[1] in client.aborted
    assert session.definition_sync_state == "pending"

    controller.open()
    resumed_detail = client.calls[-1]
    assert resumed_detail[0] == "detail"
    assert resumed_detail[3] == (_DEFINITION_ID, 2)
    assert len([call for call in client.calls if call[0] == "update"]) == 1
    client.succeed(
        resumed_detail,
        200,
        _detail(2, source="document:\n  name: Edited\n", etag=_ETAG_2),
    )
    assert session.definition_sync_state == "ready"
    assert session.selected_revision == 2
    controller.shutdown()


def test_saved_ack_detail_sync_preserves_a_newer_draft_without_reusing_old_etag() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    saved_draft = DefinitionDraftValue("document:\n  name: Saved\n", 2, False, "")
    session.set_draft(saved_draft)
    controller._save_draft()
    save_call = client.calls[-1]
    client.succeed(
        save_call,
        200,
        {"definition_id": _DEFINITION_ID, "revision": 2, "etag": _ETAG_2},
    )
    detail_call = client.calls[-1]
    new_draft = DefinitionDraftValue("document:\n  name: New edit\n", 2, False, "")
    session.set_draft(new_draft)

    client.succeed(
        detail_call,
        200,
        _detail(2, source=saved_draft.source_yaml, etag=_ETAG_2),
    )
    assert session.draft == new_draft
    assert session.baseline == saved_draft
    assert session.is_dirty
    assert session.can_save

    controller._save_draft()
    follow_up_save = client.calls[-1]
    assert follow_up_save[0] == "update"
    assert follow_up_save[3][2] == _ETAG_2
    controller.shutdown()


def test_saved_ack_detail_sync_waits_through_readiness_loss_and_recovers_from_explicit_reload() -> (
    None
):
    client, view, session, controller, _saved_runs, readiness = _loaded_controller()
    session.set_draft(DefinitionDraftValue("document:\n  name: Edited\n", 2, False, ""))
    controller._save_draft()
    save_call = client.calls[-1]
    client.succeed(
        save_call,
        200,
        {"definition_id": _DEFINITION_ID, "revision": 2, "etag": _ETAG_2},
    )
    first_detail = client.calls[-1]
    readiness[0] = (False, None)
    controller.notify_readiness_changed()
    readiness[0] = (True, "token")
    controller.notify_readiness_changed()
    resumed_detail = client.calls[-1]
    assert resumed_detail[0] == "detail"
    assert resumed_detail[3] == (_DEFINITION_ID, 2)
    assert resumed_detail[1] != first_detail[1]

    client.fail(resumed_detail, 500, "http_error")
    assert session.definition_sync_state == "failed"
    assert not session.can_save
    assert session.saved_run_revision() is None
    assert (
        "set_status",
        ("Definition saved; revision details could not be loaded",),
        {},
    ) in view.calls
    call_count = len(client.calls)
    controller._save_draft()
    assert len(client.calls) == call_count
    controller._validate_draft()
    assert len(client.calls) == call_count
    controller._open_saved_run_dialog()
    assert not any(call[0] == "saved_start" for call in client.calls)
    assert len([call for call in client.calls if call[0] == "update"]) == 1

    controller._reload_selected()
    recovery_detail = client.calls[-1]
    assert recovery_detail[0] == "detail"
    assert recovery_detail[3] == (_DEFINITION_ID, 2)
    assert len([call for call in client.calls if call[0] == "update"]) == 1
    client.succeed(
        recovery_detail,
        200,
        _detail(2, source="document:\n  name: Edited\n", etag=_ETAG_2),
    )
    assert session.definition_sync_state == "ready"
    assert session.selected_revision == 2
    assert session.etag == _ETAG_2
    controller.shutdown()


def test_interrupted_detail_resumes_same_revision_and_ignores_aborted_response() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    controller._reload_selected()
    first_detail = client.calls[-1]
    assert first_detail[0] == "detail"
    controller.deactivate_view()
    controller.activate_view()
    resumed_detail = client.calls[-1]
    assert resumed_detail[0] == "detail"
    assert resumed_detail[3] == (_DEFINITION_ID, 1)
    assert resumed_detail[1] != first_detail[1]

    client.succeed(first_detail, 200, _detail(1, source="document:\n  name: stale\n"))
    assert session.draft.source_yaml == "document:\n  name: Recipe\n"
    client.succeed(resumed_detail, 200, _detail(1))
    assert not session.definition_busy
    controller.shutdown()


def test_interrupted_list_resumes_without_discarding_dirty_draft_or_graph_fragment() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    controller._new_definition()
    draft = DefinitionDraftValue("document:\n  name: local\n", 2, False, "")
    session.set_draft(draft)
    session.set_graph_fragment_pending(True)
    controller.refresh()
    first_list = client.calls[-1]
    assert first_list[0] == "list"
    controller.deactivate_view()
    controller.activate_view()
    resumed_list = client.calls[-1]
    assert resumed_list[0] == "list"
    assert resumed_list[1] != first_list[1]
    assert resumed_list[3] == {"cursor": None, "limit": 50}
    prior_detail_calls = [call for call in client.calls if call[0] == "detail"]

    client.succeed(
        resumed_list,
        200,
        {"definitions": [_summary()], "next_cursor": None},
    )
    assert session.draft == draft
    assert session.graph_fragment_pending
    assert session.is_dirty
    assert [call for call in client.calls if call[0] == "detail"] == prior_detail_calls
    controller.shutdown()


def test_display_switch_does_not_discard_completed_validation() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    controller._validate_draft()
    validation = client.calls[-1]
    assert validation[0] == "validate"
    client.succeed(
        validation,
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 2,
        },
    )
    assert session.validation_status == "validated"
    controller.deactivate_view()
    controller.activate_view()
    assert session.validation_status == "validated"
    assert not any(
        call[0] == "validate" for call in client.calls[client.calls.index(validation) + 1 :]
    )
    controller.shutdown()


def test_validation_has_kind_specific_status_and_preserves_saved_run_gates() -> None:
    client, view, session, controller, _saved_runs, _readiness = _loaded_controller()
    assert session.snapshot().can_start_saved_run

    controller._validate_draft()
    validation = client.calls[-1]
    assert validation[0] == "validate"
    statuses = [call[1][0] for call in view.calls if call[0] == "set_status"]
    assert statuses[-1] == "Validating saved definition…"
    assert view.saved_run_reason == "definition_validation_in_progress"

    client.succeed(
        validation,
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 2,
        },
    )

    statuses = [call[1][0] for call in view.calls if call[0] == "set_status"]
    assert statuses[-1] == "Definition validation succeeded"
    assert session.snapshot().can_start_saved_run
    assert view.saved_run_reason is None
    controller.shutdown()


def test_validation_request_failure_replaces_processing_status() -> None:
    client, view, _session, controller, _saved_runs, _readiness = _loaded_controller()
    controller._validate_draft()
    validation = client.calls[-1]
    client.fail(validation, 422, "invalid_request")

    statuses = [call[1][0] for call in view.calls if call[0] == "set_status"]
    assert statuses[-1].startswith("Definition validation failed: ")
    controller.shutdown()


def test_saved_run_controller_reason_reports_selection_mismatch_and_auth_block() -> None:
    client, view, _session, controller, _saved_runs, readiness = _loaded_controller()
    controller._selected_definition_id = "00000000-0000-4000-8000-000000000099"
    controller._update_saved_run_availability()
    assert view.saved_run_availability_reason() == "definition_selection_mismatch"

    controller._selected_definition_id = _session.current_definition_id
    controller._auth_blocked_token = "token"
    controller._update_saved_run_availability()
    assert view.saved_run_availability_reason() == "authentication_unavailable"

    controller._auth_blocked_token = None
    readiness[0] = (False, None)
    controller.notify_readiness_changed()
    assert view.saved_run_availability_reason() == "bridge_unavailable"
    assert not any(call[0] == "saved_start" for call in client.calls)
    controller.shutdown()


def test_common_controller_keeps_hidden_save_failure_unknown_until_same_request_retry() -> None:
    client, _view, session, controller, _saved_runs, _readiness = _loaded_controller()
    session.set_draft(DefinitionDraftValue("document:\n  name: Edited\n", 2, False, ""))
    controller._save_draft()
    save_call = client.calls[-1]
    frozen_payload = save_call[3][1]
    frozen_etag = save_call[3][2]
    controller.deactivate_view()
    client.fail(save_call, 0, "timeout")

    assert controller._pending_mutation is not None
    assert session.mutation_state == "unknown"
    controller.activate_view()
    assert client.calls[-1] == save_call
    controller._retry_pending_mutation()
    retry = client.calls[-1]
    assert retry[0] == "update"
    assert retry[3][1] == frozen_payload
    assert retry[3][1]["mutation_request_id"] == frozen_payload["mutation_request_id"]
    assert retry[3][2] == frozen_etag
    assert retry[1] != save_call[1]
    controller.shutdown()


def test_common_controller_preserves_hidden_saved_start_acceptance_and_unknown_request() -> None:
    client, _view, _session, controller, factory, _readiness = _loaded_controller()
    accepted: list[str] = []
    controller.saved_run_accepted.connect(accepted.append)
    controller._open_saved_run_dialog()
    assert factory.on_submit is not None
    factory.on_submit({"workspace_root": "C:\\workspace", "input": {}})
    start_call = client.calls[-1]
    assert start_call[0] == "saved_start"
    frozen_body = start_call[3][1]
    controller.deactivate_view()
    client.fail(start_call, 0, "timeout")
    assert controller.has_pending_saved_run
    assert factory.session is not None
    assert factory.session.unknown is not None
    assert controller._pending_saved_run is not None
    assert controller._pending_saved_run.payload == frozen_body
    controller.activate_view()
    assert controller._pending_saved_run is not None
    assert controller._pending_saved_run.payload == frozen_body
    controller.shutdown()

    client, _view, _session, controller, factory, _readiness = _loaded_controller()
    accepted = []
    controller.saved_run_accepted.connect(accepted.append)
    controller._open_saved_run_dialog()
    assert factory.on_submit is not None
    factory.on_submit({"workspace_root": "C:\\workspace", "input": {}})
    start_call = client.calls[-1]
    controller.deactivate_view()
    client.succeed(
        start_call,
        202,
        {
            "definition_id": _DEFINITION_ID,
            "revision": 1,
            "workflow_id": "00000000-0000-4000-8000-000000000002",
            "run_id": "run-" + "c" * 32,
            "status": "queued",
        },
    )
    assert accepted == ["00000000-0000-4000-8000-000000000002"]
    assert factory.session is not None and factory.session.accepted
    assert not controller.has_pending_saved_run
    controller.shutdown()


def test_common_controller_imports_no_v1_dialog_or_main_window() -> None:
    import ast
    from pathlib import Path

    source = (
        Path(__file__).parents[1] / "src/codex_bridge/console/workflow_definition_controller.py"
    )
    tree = ast.parse(source.read_text(encoding="utf-8"))
    imported_modules = {
        module
        for node in ast.walk(tree)
        for module in (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else []
        )
    }
    assert not any(
        "workflow_definitions_dialog" in name
        or "workflow_saved_run_dialog" in name
        or "main_window" in name
        for name in imported_modules
    )
