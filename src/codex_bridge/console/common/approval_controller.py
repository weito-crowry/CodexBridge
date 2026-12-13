from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace

from ..i18n import tr

APPROVAL_METHODS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
    }
)
APPROVAL_DECISIONS = frozenset({"accept", "acceptForSession", "decline", "cancel"})
_MAX_STALE_APPROVAL_REQUESTS = 32


@dataclass(frozen=True)
class ApprovalContext:
    selected_thread_id: str | None
    selection_generation: int
    bridge_generation: int
    control_available: bool
    closing: bool = False
    managed_control_available: bool = False
    control_token_available: bool = False


@dataclass(frozen=True)
class ApprovalRequestContext:
    key: str
    request_id: int | str
    decision: str
    method: str
    thread_id: str
    turn_id: str | None
    selection_generation: int
    bridge_generation: int


@dataclass(frozen=True)
class ApprovalState:
    waiting_for_approval: bool = False
    waiting_for_input: bool = False
    has_approval: bool = False
    request_id: int | str | None = None
    method: str | None = None
    thread_id: str | None = None
    selected_thread_id: str | None = None
    turn_id: str | None = None
    selection_generation: int = 0
    bridge_generation: int = 0
    busy: bool = False
    global_busy: bool = False
    resolved: bool = False
    feedback: str = ""
    control_available: bool = False
    pending_label: str = ""

    @property
    def can_resolve(self) -> bool:
        return (
            self.has_approval
            and self.selected_thread_id is not None
            and self.thread_id == self.selected_thread_id
            and self.control_available
            and not self.busy
            and not self.global_busy
            and not self.resolved
        )


@dataclass(frozen=True)
class ApprovalCompletion:
    matched: bool
    refresh_status: bool = False


class ApprovalController:
    """Owns the selected approval and correlates its single in-flight decision."""

    def __init__(self) -> None:
        self._state = ApprovalState()
        self._selected_identity: tuple[object, ...] | None = None
        self._inflight: ApprovalRequestContext | None = None
        self._stale_inflight: OrderedDict[str, ApprovalRequestContext] = OrderedDict()
        self._feedback = ""
        self._resolved = False
        self._compat_busy = False
        self._sequence = 0

    @property
    def state(self) -> ApprovalState:
        busy = (
            self._compat_busy
            or self._matches_inflight(self._selected_identity)
            or self._matches_stale(self._selected_identity)
        )
        feedback = self._feedback
        has_global_busy = self._inflight is not None
        if has_global_busy and self._state.has_approval and not busy and not feedback:
            feedback = tr("Another approval is being resolved…")
        elif busy and self._state.has_approval and not feedback:
            feedback = tr("Resolving approval…")
        return ApprovalState(
            waiting_for_approval=self._state.waiting_for_approval,
            waiting_for_input=self._state.waiting_for_input,
            has_approval=self._state.has_approval,
            request_id=self._state.request_id,
            method=self._state.method,
            thread_id=self._state.thread_id,
            selected_thread_id=self._state.selected_thread_id,
            turn_id=self._state.turn_id,
            selection_generation=self._state.selection_generation,
            bridge_generation=self._state.bridge_generation,
            busy=busy,
            global_busy=has_global_busy,
            resolved=self._resolved,
            feedback=feedback,
            control_available=self._state.control_available,
            pending_label=self._state.pending_label,
        )

    @property
    def in_flight(self) -> ApprovalRequestContext | None:
        return self._inflight

    def apply_snapshot(
        self,
        snapshot: Mapping[str, object],
        *,
        selected_thread_id: str | None,
        selection_generation: int,
        bridge_generation: int,
        control_available: bool,
        closing: bool = False,
    ) -> bool:
        snapshot_thread_id = snapshot.get("thread_id")
        if (
            selected_thread_id is not None
            and isinstance(snapshot_thread_id, str)
            and snapshot_thread_id
            and snapshot_thread_id != selected_thread_id
        ):
            return False

        state = snapshot.get("state")
        state_name = state if isinstance(state, str) else ""
        pending_value = snapshot.get("pending_request")
        pending = pending_value if isinstance(pending_value, Mapping) else None
        has_pending = pending is not None
        method_value = pending.get("method") if pending is not None else None
        method = method_value if isinstance(method_value, str) else None
        request_value = pending.get("request_id") if pending is not None else None
        request_id = (
            request_value
            if not isinstance(request_value, bool) and isinstance(request_value, (int, str))
            else None
        )
        pending_thread_value = pending.get("thread_id") if pending is not None else None
        pending_thread = (
            pending_thread_value
            if isinstance(pending_thread_value, str) and pending_thread_value
            else snapshot_thread_id
            if isinstance(snapshot_thread_id, str) and snapshot_thread_id
            else selected_thread_id
        )
        pending_turn_value = pending.get("turn_id") if pending is not None else None
        turn_id = (
            pending_turn_value
            if isinstance(pending_turn_value, str) and pending_turn_value
            else None
        )
        waiting_for_approval = has_pending and state_name == "needs_approval"
        waiting_for_input = has_pending and state_name in {"needs_input", "needs_user_input"}
        pending_label = (
            tr("Approval required")
            if waiting_for_approval
            else tr("Input required")
            if has_pending
            else ""
        )
        has_approval = (
            waiting_for_approval and method in APPROVAL_METHODS and request_id is not None
        )
        identity: tuple[object, ...] | None = None
        if has_approval:
            identity = (
                request_id,
                method,
                pending_thread,
                turn_id,
                selection_generation,
                bridge_generation,
            )
        if identity != self._selected_identity:
            self._feedback = ""
            self._resolved = False
            self._compat_busy = False
        self._selected_identity = identity
        self._state = ApprovalState(
            waiting_for_approval=waiting_for_approval,
            waiting_for_input=waiting_for_input,
            has_approval=has_approval,
            request_id=request_id if has_approval else None,
            method=method if has_approval else None,
            thread_id=pending_thread if has_approval else selected_thread_id,
            selected_thread_id=selected_thread_id,
            turn_id=turn_id if has_approval else None,
            selection_generation=selection_generation,
            bridge_generation=bridge_generation,
            control_available=control_available and not closing,
            pending_label=pending_label,
        )
        return True

    def clear_pending(self, *, release_inflight: bool = False) -> None:
        if release_inflight and self._inflight is not None:
            self._remember_stale(self._inflight)
            self._inflight = None
        self._selected_identity = None
        self._feedback = ""
        self._resolved = False
        self._compat_busy = False
        self._state = ApprovalState(
            selection_generation=self._state.selection_generation,
            bridge_generation=self._state.bridge_generation,
            selected_thread_id=self._state.selected_thread_id,
            control_available=self._state.control_available,
        )

    def set_control_available(self, available: bool) -> None:
        self._state = replace(self._state, control_available=available)

    def set_busy(self, busy: bool) -> None:
        self._compat_busy = busy
        if busy:
            self._feedback = tr("Resolving approval…")

    def set_feedback(self, message: str) -> None:
        self._feedback = message

    def mark_resolved(self, message: str | None = None) -> None:
        self._resolved = True
        self._compat_busy = False
        self._feedback = message or tr("Approval resolved. Refreshing status…")

    def begin_request(
        self,
        request_id: object,
        decision: str,
        *,
        selected_thread_id: str | None,
        selection_generation: int,
        bridge_generation: int,
        control_available: bool,
        closing: bool = False,
    ) -> ApprovalRequestContext | None:
        current = self._state
        if (
            self._inflight is not None
            or self._matches_stale(self._selected_identity)
            or closing
            or not control_available
            or not current.control_available
            or not current.has_approval
            or isinstance(request_id, bool)
            or not isinstance(request_id, (int, str))
            or request_id != current.request_id
            or decision not in APPROVAL_DECISIONS
            or self._resolved
            or self._compat_busy
            or selected_thread_id is None
            or selected_thread_id != current.selected_thread_id
            or selected_thread_id != current.thread_id
            or selection_generation != current.selection_generation
            or bridge_generation != current.bridge_generation
            or current.method not in APPROVAL_METHODS
        ):
            return None
        current_thread_id = current.thread_id
        current_method = current.method
        if current_thread_id is None or current_method is None:
            return None
        self._sequence += 1
        context = ApprovalRequestContext(
            key=f"control:approval:{self._sequence}",
            request_id=request_id,
            decision=decision,
            method=current_method,
            thread_id=current_thread_id,
            turn_id=current.turn_id,
            selection_generation=selection_generation,
            bridge_generation=bridge_generation,
        )
        self._inflight = context
        self._feedback = tr("Resolving approval…")
        self._compat_busy = False
        return context

    def complete_request(
        self,
        key: str,
        *,
        success: bool,
        selected_thread_id: str | None,
        selection_generation: int,
        bridge_generation: int,
        message: str = "",
        closing: bool = False,
    ) -> ApprovalCompletion:
        context = self._inflight
        if context is None or key != context.key:
            stale = self._stale_inflight.pop(key, None)
            if stale is None:
                return ApprovalCompletion(False)
            conflict = "already resolved" in message.casefold()
            return ApprovalCompletion(True, success or conflict)
        self._inflight = None
        self._compat_busy = False
        conflict = "already resolved" in message.casefold()
        refresh_status = success or conflict
        target_is_current = (
            not closing
            and self._selected_identity
            == (
                context.request_id,
                context.method,
                context.thread_id,
                context.turn_id,
                context.selection_generation,
                context.bridge_generation,
            )
            and selected_thread_id == context.thread_id
            and selection_generation == context.selection_generation
            and bridge_generation == context.bridge_generation
        )
        if target_is_current and not self._resolved:
            if success:
                self._resolved = True
                self._feedback = tr("Approval sent. Refreshing status…")
            elif conflict:
                self._resolved = True
                self._feedback = tr("Approval already resolved. Refreshing status…")
            else:
                self._resolved = False
                self._feedback = tr("Approval request failed")
        return ApprovalCompletion(True, refresh_status)

    def observe_resolved_activity(self, activity: Mapping[str, object]) -> bool:
        current = self._state
        if not current.has_approval or activity.get("thread_id") != current.thread_id:
            return False
        event_turn = activity.get("turn_id")
        if (
            current.turn_id is not None
            and isinstance(event_turn, str)
            and event_turn != current.turn_id
        ):
            return False
        request_present = "request_id" in activity
        event_request = activity.get("request_id")
        if not request_present or (
            isinstance(event_request, bool)
            or not isinstance(event_request, (int, str))
            or event_request != current.request_id
        ):
            return False
        self.mark_resolved()
        return True

    def _matches_inflight(self, identity: tuple[object, ...] | None) -> bool:
        context = self._inflight
        return (
            identity is not None
            and context is not None
            and identity
            == (
                context.request_id,
                context.method,
                context.thread_id,
                context.turn_id,
                context.selection_generation,
                context.bridge_generation,
            )
        )

    def _matches_stale(self, identity: tuple[object, ...] | None) -> bool:
        if identity is None:
            return False
        return any(
            identity
            == (
                context.request_id,
                context.method,
                context.thread_id,
                context.turn_id,
                context.selection_generation,
                context.bridge_generation,
            )
            for context in self._stale_inflight.values()
        )

    def _remember_stale(self, context: ApprovalRequestContext) -> None:
        self._stale_inflight[context.key] = context
        self._stale_inflight.move_to_end(context.key)
        while len(self._stale_inflight) > _MAX_STALE_APPROVAL_REQUESTS:
            self._stale_inflight.popitem(last=False)
