from __future__ import annotations

import pytest

from codex_bridge.console.common.approval_binding import ApprovalControlBinding
from codex_bridge.console.common.approval_controller import ApprovalContext, ApprovalController


def _snapshot(request_id: int | str = "approval-1") -> dict[str, object]:
    return {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": request_id,
            "method": "item/commandExecution/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
            "summary": "run command",
        },
    }


def _context(
    *,
    selection_generation: int = 3,
    bridge_generation: int = 5,
    managed: bool = True,
    token_available: bool = True,
    closing: bool = False,
) -> ApprovalContext:
    return ApprovalContext(
        selected_thread_id="thread-a",
        selection_generation=selection_generation,
        bridge_generation=bridge_generation,
        control_available=managed and token_available and not closing,
        closing=closing,
        managed_control_available=managed,
        control_token_available=token_available,
    )


def _binding(
    controller: ApprovalController,
    calls: list[tuple[object, ...]],
    context: list[ApprovalContext],
    token: list[str | None] | None = None,
) -> ApprovalControlBinding:
    tokens = token if token is not None else ["secret-token"]
    return ApprovalControlBinding(
        controller=controller,
        context_provider=lambda: context[0],
        token_provider=lambda: tokens[0],
        post_approval=lambda access_token, request_id, decision, key: (
            calls.append((access_token, request_id, decision, key)) or True
        ),
        refresh_controls=lambda: calls.append(("refresh",)),
        request_status=lambda: calls.append(("status",)),
    )


@pytest.mark.parametrize(
    ("request_id", "decision"),
    [
        (7, "accept"),
        ("approval-1", "acceptForSession"),
        ("approval-1", "decline"),
        ("approval-1", "cancel"),
    ],
)
def test_approval_binding_posts_each_existing_decision_once_and_refreshes_on_ack(
    request_id: int | str, decision: str
) -> None:
    controller = ApprovalController()
    context = _context()
    controller.apply_snapshot(
        _snapshot(request_id),
        selected_thread_id=context.selected_thread_id,
        selection_generation=context.selection_generation,
        bridge_generation=context.bridge_generation,
        control_available=context.control_available,
    )
    calls: list[tuple[object, ...]] = []
    binding = _binding(controller, calls, [context], ["secret-token"])

    binding.resolve(request_id, decision)
    assert len([call for call in calls if call[0] == "secret-token"]) == 1
    post = next(call for call in calls if call[0] == "secret-token")
    assert post[:3] == ("secret-token", request_id, decision)
    assert post[3] == "control:approval:1"
    assert controller.state.busy

    assert binding.apply_control_success(post[3])
    assert calls.count(("status",)) == 1
    assert not controller.state.can_resolve
    assert binding.apply_control_success("control:other:1") is False


def test_approval_binding_refreshes_conflicts_but_keeps_failure_feedback() -> None:
    controller = ApprovalController()
    context = _context()
    controller.apply_snapshot(
        _snapshot(),
        selected_thread_id=context.selected_thread_id,
        selection_generation=context.selection_generation,
        bridge_generation=context.bridge_generation,
        control_available=context.control_available,
    )
    calls: list[tuple[object, ...]] = []
    binding = _binding(controller, calls, [context], ["token"])
    binding.resolve("approval-1", "decline")
    key = next(call[3] for call in calls if call[0] == "token")

    assert binding.apply_control_failure(key, "Approval already resolved")
    assert calls.count(("status",)) == 1
    assert controller.state.resolved

    controller.apply_snapshot(
        _snapshot("approval-2"),
        selected_thread_id=context.selected_thread_id,
        selection_generation=context.selection_generation,
        bridge_generation=context.bridge_generation,
        control_available=context.control_available,
    )
    binding.resolve("approval-2", "cancel")
    key = next(call[3] for call in calls if call[0] == "token" and call[1] == "approval-2")
    assert binding.apply_control_failure(key, "Bridge control request failed")
    assert calls.count(("status",)) == 1
    assert "failed" in controller.state.feedback.casefold()


def test_approval_binding_rechecks_context_and_token_before_posting() -> None:
    controller = ApprovalController()
    initial = _context()
    changed = _context(bridge_generation=6)
    controller.apply_snapshot(
        _snapshot(),
        selected_thread_id=initial.selected_thread_id,
        selection_generation=initial.selection_generation,
        bridge_generation=initial.bridge_generation,
        control_available=initial.control_available,
    )
    calls: list[tuple[object, ...]] = []
    contexts = iter([initial, changed, changed])
    tokens = iter(["token-a", "token-b"])
    binding = ApprovalControlBinding(
        controller=controller,
        context_provider=lambda: next(contexts),
        token_provider=lambda: next(tokens),
        post_approval=lambda access_token, request_id, decision, key: (
            calls.append((access_token, request_id, decision, key)) or True
        ),
        refresh_controls=lambda: calls.append(("refresh",)),
        request_status=lambda: calls.append(("status",)),
    )

    binding.resolve("approval-1", "accept")

    assert not any(call[0] in {"token-a", "token-b"} for call in calls)
    assert not controller.state.busy


def test_approval_binding_releases_an_old_request_after_bridge_generation_changes() -> None:
    controller = ApprovalController()
    context = _context()
    current_context = [context]
    controller.apply_snapshot(
        _snapshot(),
        selected_thread_id=context.selected_thread_id,
        selection_generation=context.selection_generation,
        bridge_generation=context.bridge_generation,
        control_available=context.control_available,
    )
    calls: list[tuple[object, ...]] = []
    binding = _binding(controller, calls, current_context, ["token"])
    binding.resolve("approval-1", "accept")
    old_key = next(call[3] for call in calls if call[0] == "token")

    controller.clear_pending(release_inflight=True)
    next_context = _context(bridge_generation=context.bridge_generation + 1)
    current_context[0] = next_context
    controller.apply_snapshot(
        _snapshot("approval-next"),
        selected_thread_id=next_context.selected_thread_id,
        selection_generation=next_context.selection_generation,
        bridge_generation=next_context.bridge_generation,
        control_available=next_context.control_available,
    )
    binding.resolve("approval-next", "acceptForSession")
    new_key = next(call[3] for call in calls if call[0] == "token" and call[1] == "approval-next")

    assert old_key != new_key
    assert binding.apply_control_success(old_key)
    assert calls.count(("status",)) == 1
    assert controller.in_flight is not None
    assert controller.in_flight.key == new_key
