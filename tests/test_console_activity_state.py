from __future__ import annotations

import pytest

from codex_bridge.console.common.activity_state import ActivityState
from codex_bridge.console.common.approval_controller import ApprovalController


def _activity(activity_id: str, *, thread_id: str = "thread-a", kind: str = "agent_message"):
    return {
        "activity_id": activity_id,
        "thread_id": thread_id,
        "turn_id": "turn-a",
        "type": kind,
        "status": "completed",
        "summary": activity_id,
        "details": {},
    }


def test_activity_state_rejects_foreign_and_duplicate_events_and_bounds_rows() -> None:
    state = ActivityState()

    assert state.accept_activity(_activity("first")).accepted
    assert not state.accept_activity(_activity("first")).accepted
    assert not state.accept_activity(_activity("foreign", thread_id="thread-b")).accepted

    for index in range(1, 202):
        assert state.accept_activity(_activity(f"row-{index}")).accepted

    assert len(state.rows) == 200
    assert state.rows[0].activity_id == "row-2"
    assert state.accept_activity(_activity("first")).accepted


def test_activity_state_forwards_only_accepted_command_events_and_bounds_output_ids() -> None:
    command_events: list[dict[str, object]] = []
    process_events: list[dict[str, object]] = []
    state = ActivityState(
        on_command_activity=command_events.append,
        on_process_activity=process_events.append,
    )

    started = _activity("started", kind="command_started")
    output = _activity("output", kind="command_output")
    completed = _activity("completed", kind="command_completed")
    for event in (started, output, output, completed):
        state.accept_activity(event)

    assert command_events == [started, output, completed]
    assert process_events == [started, completed]
    assert [row.activity_id for row in state.rows] == ["started", "completed"]

    for index in range(501):
        state.accept_activity(_activity(f"output-{index}", kind="command_output"))
    assert state.accept_activity(_activity("output", kind="command_output")).accepted


def test_activity_state_snapshot_merge_and_reset_keep_thread_scope() -> None:
    state = ActivityState()
    state.accept_activity(_activity("live"))

    assert state.apply_snapshot(
        {
            "thread_id": "thread-a",
            "recent_activities": [_activity("snapshot"), _activity("live")],
        }
    )
    assert [row.activity_id for row in state.rows] == ["live", "snapshot"]
    assert not state.apply_snapshot({"thread_id": "thread-b", "recent_activities": []})

    state.reset()
    assert state.rows == ()
    assert state.accept_activity(_activity("live", thread_id="thread-b")).accepted


def test_approval_controller_preserves_inflight_for_same_snapshot_and_isolates_late_result() -> (
    None
):
    controller = ApprovalController()
    snapshot_a = {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": "approval-a",
            "method": "item/commandExecution/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
        },
    }
    context_a = {
        "selected_thread_id": "thread-a",
        "selection_generation": 1,
        "bridge_generation": 4,
        "control_available": True,
    }
    controller.apply_snapshot(snapshot_a, **context_a)

    request = controller.begin_request("approval-a", "accept", **context_a)
    assert request is not None
    controller.apply_snapshot(snapshot_a, **context_a)
    assert controller.state.busy

    snapshot_b = {
        "thread_id": "thread-b",
        "state": "needs_approval",
        "pending_request": {
            "request_id": "approval-b",
            "method": "item/fileChange/requestApproval",
            "thread_id": "thread-b",
            "turn_id": "turn-b",
        },
    }
    context_b = {
        "selected_thread_id": "thread-b",
        "selection_generation": 2,
        "bridge_generation": 4,
        "control_available": True,
    }
    controller.apply_snapshot(snapshot_b, **context_b)
    assert controller.state.global_busy
    assert not controller.state.busy
    assert "approval" in controller.state.feedback.casefold()

    result = controller.complete_request(
        request.key,
        success=True,
        selected_thread_id=context_b["selected_thread_id"],
        selection_generation=context_b["selection_generation"],
        bridge_generation=context_b["bridge_generation"],
    )
    assert result.matched
    assert result.refresh_status
    assert not controller.state.global_busy
    assert controller.state.request_id == "approval-b"
    assert not controller.state.resolved
    assert not controller.state.feedback
    assert controller.state.control_available


def test_approval_controller_rejects_late_response_key_after_next_request_starts() -> None:
    controller = ApprovalController()
    context = {
        "selected_thread_id": "thread-a",
        "selection_generation": 7,
        "bridge_generation": 9,
        "control_available": True,
    }

    def snapshot(request_id: int) -> dict[str, object]:
        return {
            "thread_id": "thread-a",
            "state": "needs_approval",
            "pending_request": {
                "request_id": request_id,
                "method": "item/commandExecution/requestApproval",
                "thread_id": "thread-a",
                "turn_id": "turn-a",
            },
        }

    controller.apply_snapshot(snapshot(1), **context)
    first = controller.begin_request(1, "accept", **context)
    assert first is not None
    controller.complete_request(
        first.key,
        success=True,
        selected_thread_id=context["selected_thread_id"],
        selection_generation=context["selection_generation"],
        bridge_generation=context["bridge_generation"],
    )

    controller.apply_snapshot(snapshot(2), **context)
    second = controller.begin_request(2, "decline", **context)
    assert second is not None
    assert second.key != first.key

    result = controller.complete_request(
        first.key,
        success=False,
        selected_thread_id=context["selected_thread_id"],
        selection_generation=context["selection_generation"],
        bridge_generation=context["bridge_generation"],
    )
    assert not result.matched
    assert controller.state.busy
    assert controller.state.feedback == "Resolving approval…"


def test_old_bridge_approval_response_does_not_update_same_selection() -> None:
    controller = ApprovalController()
    snapshot = {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": 12,
            "method": "item/fileChange/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
        },
    }
    old_context = {
        "selected_thread_id": "thread-a",
        "selection_generation": 3,
        "bridge_generation": 8,
        "control_available": True,
    }
    controller.apply_snapshot(snapshot, **old_context)
    request = controller.begin_request(12, "accept", **old_context)
    assert request is not None

    new_context = {**old_context, "bridge_generation": 9}
    controller.apply_snapshot(snapshot, **new_context)
    result = controller.complete_request(
        request.key,
        success=True,
        selected_thread_id=new_context["selected_thread_id"],
        selection_generation=new_context["selection_generation"],
        bridge_generation=new_context["bridge_generation"],
    )

    assert result.matched
    assert not controller.state.busy
    assert controller.state.request_id == 12
    assert not controller.state.resolved
    assert not controller.state.feedback


def test_approval_controller_distinguishes_input_and_rejects_bool_or_unavailable_control() -> None:
    controller = ApprovalController()
    context = {
        "selected_thread_id": "thread-a",
        "selection_generation": 1,
        "bridge_generation": 0,
        "control_available": True,
    }
    controller.apply_snapshot(
        {
            "thread_id": "thread-a",
            "state": "needs_input",
            "pending_request": {
                "request_id": 8,
                "method": "item/commandExecution/requestApproval",
                "thread_id": "thread-a",
                "turn_id": "turn-a",
            },
        },
        **context,
    )
    assert controller.state.waiting_for_input
    assert not controller.state.has_approval
    assert controller.begin_request(8, "accept", **context) is None

    controller.apply_snapshot(
        {
            "thread_id": "thread-a",
            "state": "needs_approval",
            "pending_request": {
                "request_id": True,
                "method": "item/commandExecution/requestApproval",
                "thread_id": "thread-a",
            },
        },
        **context,
    )
    assert not controller.state.has_approval
    assert controller.begin_request(True, "accept", **context) is None

    controller.apply_snapshot(
        {
            "thread_id": "thread-a",
            "state": "needs_approval",
            "pending_request": {
                "request_id": 9,
                "method": "item/fileChange/requestApproval",
                "thread_id": "thread-a",
                "turn_id": "turn-a",
            },
        },
        **context,
    )
    assert controller.begin_request(9, "accept", **{**context, "control_available": False}) is None


def test_approval_controller_only_resolves_matching_thread_turn_and_request() -> None:
    controller = ApprovalController()
    controller.apply_snapshot(
        {
            "thread_id": "thread-a",
            "state": "needs_approval",
            "pending_request": {
                "request_id": 11,
                "method": "item/permissions/requestApproval",
                "thread_id": "thread-a",
                "turn_id": "turn-a",
            },
        },
        selected_thread_id="thread-a",
        selection_generation=1,
        bridge_generation=2,
        control_available=True,
    )

    assert not controller.observe_resolved_activity(
        {"thread_id": "thread-a", "turn_id": "turn-b", "request_id": 11}
    )
    assert not controller.state.resolved
    assert not controller.observe_resolved_activity(
        {"thread_id": "thread-a", "turn_id": "turn-a", "request_id": 12}
    )
    assert not controller.state.resolved
    assert not controller.observe_resolved_activity({"thread_id": "thread-a", "turn_id": "turn-a"})
    assert not controller.state.resolved
    assert controller.observe_resolved_activity(
        {"thread_id": "thread-a", "turn_id": "turn-a", "request_id": 11}
    )
    assert controller.state.resolved


def test_successful_approval_ack_stays_resolved_during_same_snapshot_polling() -> None:
    controller = ApprovalController()
    context = {
        "selected_thread_id": "thread-a",
        "selection_generation": 4,
        "bridge_generation": 6,
        "control_available": True,
    }
    snapshot = {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": 27,
            "method": "item/commandExecution/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
        },
    }
    controller.apply_snapshot(snapshot, **context)
    request = controller.begin_request(27, "accept", **context)
    assert request is not None

    completion = controller.complete_request(
        request.key,
        success=True,
        selected_thread_id=context["selected_thread_id"],
        selection_generation=context["selection_generation"],
        bridge_generation=context["bridge_generation"],
    )

    assert completion.refresh_status
    assert controller.state.resolved
    assert not controller.state.can_resolve
    feedback = controller.state.feedback
    controller.apply_snapshot(snapshot, **context)
    assert controller.state.resolved
    assert not controller.state.can_resolve
    assert controller.state.feedback == feedback
    assert controller.begin_request(27, "accept", **context) is None


@pytest.mark.parametrize(
    ("success", "message", "refresh_status"),
    [
        (True, "", True),
        (False, "Approval request failed", False),
        (False, "Approval already resolved", True),
    ],
)
def test_late_approval_result_does_not_reopen_matching_resolved_sse(
    success: bool, message: str, refresh_status: bool
) -> None:
    controller = ApprovalController()
    context = {
        "selected_thread_id": "thread-a",
        "selection_generation": 9,
        "bridge_generation": 12,
        "control_available": True,
    }
    snapshot = {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": "approval-late-result",
            "method": "item/fileChange/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
        },
    }
    controller.apply_snapshot(snapshot, **context)
    request = controller.begin_request("approval-late-result", "decline", **context)
    assert request is not None
    assert controller.observe_resolved_activity(
        {
            "thread_id": "thread-a",
            "turn_id": "turn-a",
            "request_id": "approval-late-result",
        }
    )

    completion = controller.complete_request(
        request.key,
        success=success,
        selected_thread_id=context["selected_thread_id"],
        selection_generation=context["selection_generation"],
        bridge_generation=context["bridge_generation"],
        message=message,
    )

    assert completion.matched
    assert completion.refresh_status is refresh_status
    assert controller.state.resolved
    assert not controller.state.can_resolve
    controller.apply_snapshot(snapshot, **context)
    assert controller.state.resolved
    assert not controller.state.can_resolve


def test_unresolved_approval_failure_allows_retry() -> None:
    controller = ApprovalController()
    context = {
        "selected_thread_id": "thread-a",
        "selection_generation": 10,
        "bridge_generation": 13,
        "control_available": True,
    }
    snapshot = {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": 28,
            "method": "item/commandExecution/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
        },
    }
    controller.apply_snapshot(snapshot, **context)
    request = controller.begin_request(28, "accept", **context)
    assert request is not None
    controller.complete_request(
        request.key,
        success=False,
        selected_thread_id=context["selected_thread_id"],
        selection_generation=context["selection_generation"],
        bridge_generation=context["bridge_generation"],
        message="Approval request failed",
    )

    assert not controller.state.resolved
    retry = controller.begin_request(28, "accept", **context)
    assert retry is not None


def test_clearing_selected_activity_keeps_inflight_until_ack() -> None:
    controller = ApprovalController()
    old_snapshot = {
        "thread_id": "thread-old",
        "state": "needs_approval",
        "pending_request": {
            "request_id": "approval-old",
            "method": "item/commandExecution/requestApproval",
            "thread_id": "thread-old",
            "turn_id": "turn-old",
        },
    }
    old_context = {
        "selected_thread_id": "thread-old",
        "selection_generation": 1,
        "bridge_generation": 1,
        "control_available": True,
    }
    assert controller.apply_snapshot(old_snapshot, **old_context)
    old_request = controller.begin_request("approval-old", "accept", **old_context)
    assert old_request is not None

    controller.clear_pending()
    new_snapshot = {
        "thread_id": "thread-new",
        "state": "needs_approval",
        "pending_request": {
            "request_id": "approval-new",
            "method": "item/fileChange/requestApproval",
            "thread_id": "thread-new",
            "turn_id": "turn-new",
        },
    }
    new_context = {
        "selected_thread_id": "thread-new",
        "selection_generation": 2,
        "bridge_generation": 1,
        "control_available": True,
    }
    assert controller.apply_snapshot(new_snapshot, **new_context)
    assert controller.state.global_busy
    assert controller.begin_request("approval-new", "decline", **new_context) is None
    assert controller.in_flight == old_request

    completion = controller.complete_request(
        old_request.key,
        success=True,
        selected_thread_id="thread-new",
        selection_generation=2,
        bridge_generation=1,
    )
    assert completion.matched
    assert completion.refresh_status
    assert controller.in_flight is None
    assert controller.state.request_id == "approval-new"
    assert not controller.state.resolved
    new_request = controller.begin_request("approval-new", "decline", **new_context)
    assert new_request is not None
    assert new_request.key != old_request.key
