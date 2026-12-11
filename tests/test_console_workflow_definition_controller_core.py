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

    def __getattr__(self, name: str) -> Callable[..., None]:
        def record(*args: object, **kwargs: object) -> None:
            self.calls.append((name, args, kwargs))

        return record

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


def _detail(revision: int, *, source: str = "document:\n  name: Recipe\n") -> dict[str, object]:
    return {
        "definition_id": _DEFINITION_ID,
        "revision": revision,
        "etag": _ETAG,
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
]:
    client = _Client()
    view = _View()
    session = DefinitionEditingSession()
    saved_runs = _SavedRunFactory()
    controller = WorkflowDefinitionController(
        client=client,
        allowed_roots=("C:\\workspace",),
        readiness_provider=lambda: (True, "token"),
        view=view,  # type: ignore[arg-type]
        session=session,
        confirm_discard=lambda _action: True,
        confirm_pending_mutation_discard=lambda: True,
        saved_run_sessions=saved_runs,  # type: ignore[arg-type]
    )
    controller.open()
    client.succeed(client.calls[-1], 200, {"definitions": [_summary()], "next_cursor": None})
    client.succeed(client.calls[-1], 200, _detail(1))
    return client, view, session, controller, saved_runs


def test_common_controller_defers_only_post_save_detail_while_view_is_inactive() -> None:
    client, _view, session, controller, _saved_runs = _loaded_controller()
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
    assert session.selected_revision == 1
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


def test_common_controller_keeps_hidden_save_failure_unknown_until_same_request_retry() -> None:
    client, _view, session, controller, _saved_runs = _loaded_controller()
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
    client, _view, _session, controller, factory = _loaded_controller()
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

    client, _view, _session, controller, factory = _loaded_controller()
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
