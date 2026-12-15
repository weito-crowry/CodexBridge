from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PySide6.QtWidgets import QApplication

from codex_bridge.console.composer_controller import (
    ComposerController,
    ControlContext,
    SelectionContext,
)


class Signal:
    def __init__(self) -> None:
        self._slots: list[Any] = []

    def connect(self, slot: Any) -> None:
        self._slots.append(slot)

    def emit(self, *args: Any) -> None:
        for slot in tuple(self._slots):
            slot(*args)


class FakeClient:
    def __init__(self) -> None:
        self.composer_json_succeeded = Signal()
        self.composer_json_failed = Signal()
        self.json_succeeded = Signal()
        self.json_failed = Signal()
        self.activity_received = Signal()
        self.get_calls: list[tuple[str, str, str]] = []
        self.get_json_calls: list[tuple[str, str, dict[str, object] | None]] = []
        self.post_calls: list[tuple[str, dict[str, object], str, str]] = []

    def get_control_json(self, path: str, token: str, *, key: str) -> bool:
        self.get_calls.append((path, token, key))
        return True

    def post_control_json(
        self, path: str, payload: dict[str, object], token: str, *, key: str
    ) -> bool:
        self.post_calls.append((path, payload, token, key))
        return True

    def get_json(self, path: str, *, key: str, query: dict[str, object] | None = None) -> bool:
        self.get_json_calls.append((path, key, query))
        return True

    def succeed(self, key: str, payload: object) -> None:
        self.composer_json_succeeded.emit(key, payload)

    def fail(self, key: str, category: str) -> None:
        self.composer_json_failed.emit(key, category)


def _application() -> QApplication:
    application = QApplication.instance()
    return application if application is not None else QApplication([])


def _controller(tmp_path: Path, *, confirm: Any = lambda: True):
    _application()
    client = FakeClient()
    context: dict[str, object] = {
        "selection": SelectionContext(None, 0),
        "control": ControlContext(True, "test-token", 3),
    }
    rows: dict[str, Mapping[str, object]] = {
        "thread-a": {"id": "thread-a", "name": "A", "cwd": str(tmp_path)},
        "thread-b": {"id": "thread-b", "name": "B", "cwd": str(tmp_path)},
    }
    refreshes: list[str] = []
    selected_status: list[str] = []
    thread_selection: list[str] = []
    controller = ComposerController(
        client,
        allowed_roots=(str(tmp_path),),
        selection_context=lambda: context["selection"],
        control_context=lambda: context["control"],
        thread_lookup=rows.get,
        refresh_threads=lambda: refreshes.append("threads"),
        refresh_selected_status=lambda: selected_status.append("selected"),
        request_thread_selection=lambda thread_id: thread_selection.append(thread_id) is None,
        full_access_confirmation=confirm,
    )
    controller.sync_bridge_ownership()
    return controller, client, context, refreshes, selected_status, thread_selection


def test_widgetless_controller_owns_draft_state_and_computes_send_availability(
    tmp_path: Path,
) -> None:
    controller, _client, _context, _refreshes, _statuses, _selection = _controller(tmp_path)
    root_a = str(tmp_path)
    root_b = str(tmp_path / "other")

    controller.open_new_thread_draft(root_a)
    controller.update_prompt("draft A")
    controller.update_attachments(("attachment-a.txt",))
    controller.select_access("danger-full-access")
    assert controller.state.send_enabled is True

    controller.change_cwd(root_b)
    assert controller.state.prompt == ""
    controller.update_prompt("draft B")
    controller.change_cwd(root_a)

    assert controller.state.prompt == "draft A"
    assert controller.state.attachments == ("attachment-a.txt",)
    assert controller.state.access == "danger-full-access"
    assert isinstance(controller.state.attachments, tuple)


def test_model_and_effort_changes_are_saved_with_the_cwd_draft(tmp_path: Path) -> None:
    controller, client, _context, _refreshes, _statuses, _selection = _controller(tmp_path)
    client.succeed(
        client.get_calls[-1][2],
        {
            "models": [
                {
                    "model": "model-a",
                    "display_name": "Model A",
                    "reasoning_efforts": [{"id": "low"}, {"id": "high"}],
                    "default_reasoning_effort": "low",
                }
            ],
            "defaults": {},
        },
    )
    root_a = str(tmp_path)
    root_b = str(tmp_path / "other")

    controller.open_new_thread_draft(root_a)
    controller.update_prompt("model draft")
    controller.select_model("model-not-advertised")
    controller.select_access("unrecognized-access")
    assert controller.state.model is None
    assert controller.state.access == "inherit"
    controller.select_model("model-a")
    assert controller.state.effort == "low"
    controller.select_effort("high")
    controller.update_attachments(("one.txt", "two.txt"))

    controller.change_cwd(root_b)
    assert controller.state.model is None
    controller.change_cwd(root_a)

    assert controller.state.model == "model-a"
    assert controller.state.effort == "high"
    assert controller.state.attachments == ("one.txt", "two.txt")
    assert tuple(option.model_id for option in controller.state.model_options) == ("model-a",)


def test_send_requires_current_control_and_keeps_unknown_outcome_blocked(tmp_path: Path) -> None:
    controller, client, context, _refreshes, _statuses, _selection = _controller(tmp_path)
    controller.open_new_thread_draft(str(tmp_path))
    controller.update_prompt("hello")
    context["control"] = ControlContext(False, None, 4)
    controller.sync_bridge_ownership()

    assert controller.state.send_enabled is False
    assert controller.send() is False
    assert client.post_calls == []

    context["control"] = ControlContext(True, "test-token", 4)
    controller.sync_bridge_ownership()
    assert controller.send() is True
    key = client.post_calls[-1][3]
    client.fail(key, "timeout")

    assert controller.state.send_enabled is False
    assert controller.send() is False
    assert len(client.post_calls) == 1


def test_pending_approval_blocks_direct_stop_and_running_stop_is_pinned(tmp_path: Path) -> None:
    controller, client, context, _refreshes, _statuses, _selection = _controller(tmp_path)
    context["selection"] = SelectionContext("thread-a", 1)
    controller.select_thread("thread-a")

    client.json_succeeded.emit(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "needs_approval",
            "turn_id": "turn-a",
            "pending_request": {"type": "approval"},
        },
    )
    assert controller.state.stop_visible is False
    assert controller.state.stop_enabled is False
    assert controller.stop() is False
    assert client.post_calls == []

    client.json_succeeded.emit(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "in_progress", "turn_id": "turn-a"},
    )
    assert controller.state.stop_enabled is True
    assert controller.stop() is True
    stop_path, _payload, _token, stop_key = client.post_calls[-1]
    assert stop_path.endswith("/threads/thread-a/turns/turn-a/interrupt")
    assert controller.state.stop_enabled is False

    client.fail(stop_key, "timeout")
    assert controller.state.stop_enabled is False
    assert controller.stop() is False
    assert len(client.post_calls) == 1


def test_late_create_response_preserves_edits_on_the_original_draft(tmp_path: Path) -> None:
    controller, client, context, refreshes, _statuses, _selection = _controller(tmp_path)
    root = str(tmp_path)
    controller.open_new_thread_draft(root)
    original_key = controller.state.draft_key
    controller.update_prompt("sent version")
    controller.update_attachments(("sent.txt",))
    assert controller.send() is True
    send_key = client.post_calls[-1][3]

    controller.update_prompt("edited while send was pending")
    controller.update_attachments(("edited.txt",))
    context["selection"] = SelectionContext("thread-b", 1)
    controller.select_thread("thread-b")
    client.succeed(
        send_key,
        {"thread_id": "thread-created", "turn_id": "turn-created", "state": "in_progress"},
    )

    assert controller._drafts[original_key] == "edited while send was pending"
    assert controller._draft_attachments[original_key] == ("edited.txt",)
    assert controller._pending_create_selection is None
    assert refreshes == ["threads"]

    controller.open_new_thread_draft(root)
    assert controller.state.prompt == "edited while send was pending"
    assert controller.state.attachments == ("edited.txt",)


def test_created_thread_selection_is_delegated_after_threads_refresh(tmp_path: Path) -> None:
    controller, client, _context, _refreshes, _statuses, selection_requests = _controller(tmp_path)
    controller.open_new_thread_draft(str(tmp_path))
    controller.update_prompt("new conversation")
    assert controller.send() is True
    send_key = client.post_calls[-1][3]
    client.succeed(
        send_key,
        {"thread_id": "thread-created", "turn_id": "turn-created", "state": "in_progress"},
    )
    assert controller._pending_create_selection == (
        "thread-created",
        controller.state.draft_key,
    )

    client.json_succeeded.emit(
        "threads", {"threads": [{"id": "thread-created", "name": "Created"}]}
    )
    QApplication.processEvents()

    assert selection_requests == ["thread-created"]
    assert controller._pending_create_selection is None


def test_full_access_confirmation_cancel_and_control_change_do_not_post(tmp_path: Path) -> None:
    cancelled, cancelled_client, _context, _refreshes, _statuses, _selection = _controller(
        tmp_path, confirm=lambda: False
    )
    cancelled.open_new_thread_draft(str(tmp_path))
    cancelled.update_prompt("confirm me")
    cancelled.select_access("danger-full-access")
    assert cancelled.send() is False
    assert cancelled_client.post_calls == []

    context_ref: list[dict[str, object]] = []
    controller_ref: list[ComposerController] = []

    def make_control_unavailable() -> bool:
        context_ref[0]["control"] = ControlContext(False, None, 4)
        controller_ref[0].sync_bridge_ownership()
        return True

    controller, client, context, _refreshes, _statuses, _selection = _controller(
        tmp_path, confirm=make_control_unavailable
    )
    controller_ref.append(controller)
    context_ref.append(context)
    controller.open_new_thread_draft(str(tmp_path))
    controller.update_prompt("confirm me")
    controller.select_access("danger-full-access")
    context["control"] = ControlContext(True, "test-token", 4)
    controller.sync_bridge_ownership()
    assert controller.send() is False
    assert client.post_calls == []


def test_full_access_confirmation_rechecks_the_draft_before_posting(tmp_path: Path) -> None:
    controller_ref: list[ComposerController] = []

    def change_draft_during_confirmation() -> bool:
        controller_ref[0].update_prompt("changed while dialog was open")
        return True

    controller, client, _context, _refreshes, _statuses, _selection = _controller(
        tmp_path, confirm=change_draft_during_confirmation
    )
    controller_ref.append(controller)
    controller.open_new_thread_draft(str(tmp_path))
    controller.update_prompt("original prompt")
    controller.select_access("danger-full-access")

    assert controller.send() is False
    assert client.post_calls == []
    assert controller.state.prompt == "changed while dialog was open"
