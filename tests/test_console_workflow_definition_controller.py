from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from PySide6.QtWidgets import QApplication, QWidget

from codex_bridge.console.workflow_definition_controller import WorkflowDefinitionController


class Signal:
    def __init__(self) -> None:
        self._slots: list[Any] = []

    def connect(self, slot: Any) -> None:
        self._slots.append(slot)

    def disconnect(self, slot: Any) -> None:
        self._slots.remove(slot)

    def emit(self, *args: Any) -> None:
        for slot in tuple(self._slots):
            slot(*args)


class FakeDefinitionClient:
    def __init__(self) -> None:
        self.workflow_succeeded = Signal()
        self.workflow_failed = Signal()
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

    def abort_workflow_request(self, key: str) -> None:
        self.aborted.append(key)

    def succeed(self, call: tuple[str, str, str, object], status: int, payload: object) -> None:
        self.workflow_succeeded.emit(call[1], status, payload)

    def fail(self, call: tuple[str, str, str, object], status: int, code: str) -> None:
        self.workflow_failed.emit(call[1], status, code)


class FakeWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._control_token: str | None = "token-one"
        self._ready = True

    def _can_display_control_token(self) -> bool:
        return self._ready and bool(self._control_token)


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _summary(definition_id: str, revision: int = 2) -> dict[str, object]:
    return {
        "definition_id": definition_id,
        "latest_revision": revision,
        "document_name": "Recipe",
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
        "max_live_codex_jobs": 2,
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": "2026-12-02T00:00:00+00:00",
        "etag": '"workflow-definition-v2-' + "c" * 64 + '"',
    }


def _detail(
    definition_id: str, revision: int, source: str = "document:\n  name: Recipe\n"
) -> dict[str, object]:
    return {
        "definition_id": definition_id,
        "revision": revision,
        "etag": '"workflow-definition-v2-' + "d" * 64 + '"',
        "source_yaml": source,
        "max_live_codex_jobs": 2,
        "document_name": "Recipe",
        "created_at": "2026-12-01T00:00:00+00:00",
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
    }


def _controller() -> tuple[FakeWindow, FakeDefinitionClient, WorkflowDefinitionController]:
    _app()
    window = FakeWindow()
    client = FakeDefinitionClient()
    controller = WorkflowDefinitionController(window, client)
    controller.open()
    return window, client, controller


@pytest.fixture
def managed_controller() -> Iterator[Any]:
    controllers: list[WorkflowDefinitionController] = []

    def create() -> tuple[FakeWindow, FakeDefinitionClient, WorkflowDefinitionController]:
        result = _controller()
        controllers.append(result[2])
        return result

    yield create
    for controller in reversed(controllers):
        controller.shutdown()


def _load_one_definition(
    client: FakeDefinitionClient,
    controller: WorkflowDefinitionController,
    *,
    definition_id: str,
    revision: int = 2,
) -> None:
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(
        list_call, 200, {"definitions": [_summary(definition_id, revision)], "next_cursor": None}
    )
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    client.succeed(detail_call, 200, _detail(definition_id, revision))
    assert controller.dialog.current_definition_id == definition_id


def test_definitions_controller_manual_paging_deduplicates_and_loads_exact_detail(
    managed_controller: Any,
) -> None:
    window, client, controller = managed_controller()
    first_id = "00000000-0000-4000-8000-000000000001"
    second_id = "00000000-0000-4000-8000-000000000002"
    first = client.calls[-1]
    assert first[0] == "list"
    assert not hasattr(controller, "timer")
    client.succeed(first, 200, {"definitions": [_summary(first_id)], "next_cursor": "v1:next"})
    detail = client.calls[-1]
    client.succeed(detail, 200, _detail(first_id, 2))

    controller.dialog.load_more_button.click()
    page = client.calls[-1]
    assert page[0] == "list"
    assert page[3] == {"cursor": "v1:next", "limit": 50}
    client.succeed(
        page,
        200,
        {"definitions": [_summary(first_id, 4), _summary(second_id, 1)], "next_cursor": None},
    )

    assert controller.dialog.definition_list.count() == 2
    assert controller.dialog.current_definition_id == first_id
    assert controller.dialog.latest_revision == 4
    assert controller._definition_rows[first_id]["latest_revision"] == 4
    assert controller.is_open
    assert window._ready


def test_definitions_controller_create_unknown_retries_same_frozen_body_then_reloads(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, {"definitions": [], "next_cursor": None})
    controller.dialog.new_button.click()
    source = "document:\n  name: exact saved text\n"
    controller.dialog.yaml_editor.setPlainText(source)
    controller.dialog.contract_checkbox.setChecked(True)
    controller.dialog.contract_editor.setPlainText('{"future_contract_field":"keep"}')
    controller.dialog.create_button.click()
    first = client.calls[-1]
    assert first[0] == "create"
    first_payload = first[3]
    assert isinstance(first_payload, dict)
    assert first_payload["source_yaml"] == source
    assert first_payload["contract"] == {"future_contract_field": "keep"}
    mutation_id = first_payload["mutation_request_id"]
    assert isinstance(mutation_id, str)
    assert str(UUID(mutation_id)) == mutation_id

    client.fail(first, 0, "timeout")
    assert controller.dialog.retry_button.isVisible()
    controller.dialog.retry_button.click()
    retry = client.calls[-1]
    assert retry[0] == "create"
    assert retry[3] == first_payload

    created_id = "00000000-0000-4000-8000-000000000003"
    client.succeed(
        retry,
        201,
        {
            "definition_id": created_id,
            "revision": 1,
            "etag": '"workflow-definition-v2-' + "e" * 64 + '"',
        },
    )
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    assert detail_call[3] == (created_id, 1)
    client.succeed(detail_call, 200, _detail(created_id, 1, source))
    assert controller.dialog.current_definition_id == created_id
    assert len([call for call in client.calls if call[0] == "create"]) == 2


def test_definitions_controller_update_conflict_keeps_draft_and_etag(
    managed_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000004"
    _load_one_definition(client, controller, definition_id=definition_id)
    edited = "document:\n  name: user draft\n"
    controller.dialog.yaml_editor.setPlainText(edited)
    controller.dialog.save_revision_button.click()
    update = client.calls[-1]
    assert update[0] == "update"
    assert update[3][0] == definition_id
    assert update[3][2] == '"workflow-definition-v2-' + "d" * 64 + '"'

    client.fail(update, 412, "precondition_failed")
    assert controller.dialog.yaml_editor.toPlainText() == edited
    assert controller.dialog.is_dirty
    assert not controller.dialog.mutation_locked
    assert "reload" in controller.dialog.status_label.text().lower()
    assert controller.dialog.latest_button.isEnabled()

    monkeypatch.setattr(controller.dialog, "confirm_discard", lambda _action: True)
    controller.dialog.latest_button.click()
    latest_call = client.calls[-1]
    assert latest_call[0] == "detail"
    assert latest_call[3] == (definition_id, None)
    client.succeed(latest_call, 200, _detail(definition_id, 3))
    assert controller.dialog.selected_revision == 3
    assert controller.dialog.latest_revision == 3


def test_definitions_controller_validation_result_is_stale_after_edit(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, {"definitions": [], "next_cursor": None})
    controller.dialog.new_button.click()
    controller.dialog.yaml_editor.setPlainText("document:\n  name: validate\n")
    controller.dialog.validate_button.click()
    validation = client.calls[-1]
    assert validation[0] == "validate"
    controller.dialog.yaml_editor.appendPlainText("# edited while validating")
    client.succeed(
        validation,
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
    )
    assert "stale" in controller.dialog.validation_label.text().lower()


def test_definitions_controller_token_change_does_not_retry_mutation_and_close_aborts_reads(
    managed_controller: Any,
) -> None:
    window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, {"definitions": [], "next_cursor": None})
    controller.dialog.new_button.click()
    controller.dialog.yaml_editor.setPlainText("document:\n  name: pending\n")
    controller.dialog.create_button.click()
    mutation = client.calls[-1]
    window._control_token = "token-two"
    controller.notify_readiness_changed()
    assert len([call for call in client.calls if call[0] == "create"]) == 1
    assert controller.dialog.retry_button.isVisible()

    controller.dialog.force_close()
    assert controller.is_open is False
    assert mutation[1] in client.aborted
