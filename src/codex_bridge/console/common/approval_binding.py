from __future__ import annotations

from collections.abc import Callable
from typing import cast

from ...models import ApprovalDecision
from ..i18n import tr
from .approval_controller import ApprovalContext, ApprovalController

_APPROVAL_CONTROL_PREFIX = "control:approval:"


class ApprovalControlBinding:
    """Routes selected approval decisions and their matching control responses."""

    def __init__(
        self,
        *,
        controller: ApprovalController,
        context_provider: Callable[[], ApprovalContext],
        token_provider: Callable[[], str | None],
        post_approval: Callable[[str, int | str, ApprovalDecision, str], bool],
        refresh_controls: Callable[[], None],
        request_status: Callable[[], None],
    ) -> None:
        self._controller = controller
        self._context_provider = context_provider
        self._token_provider = token_provider
        self._post_approval = post_approval
        self._refresh_controls = refresh_controls
        self._request_status = request_status

    def resolve(self, request_id: object, decision: str) -> None:
        context = self._context_provider()
        token = self._token_provider()
        request = self._controller.begin_request(
            request_id,
            decision,
            selected_thread_id=context.selected_thread_id,
            selection_generation=context.selection_generation,
            bridge_generation=context.bridge_generation,
            control_available=self._can_control(context, token),
            closing=context.closing,
        )
        if request is None:
            return
        self._refresh_controls()

        current_context = self._context_provider()
        current_token = self._token_provider()
        if (
            token is None
            or token != current_token
            or context != current_context
            or not self._can_control(current_context, current_token)
        ):
            self.apply_control_failure(request.key, tr("Bridge control request failed"))
            return

        accepted = self._post_approval(
            token,
            request.request_id,
            cast(ApprovalDecision, request.decision),
            request.key,
        )
        if not accepted:
            self.apply_control_failure(request.key, tr("Bridge control request failed"))

    def apply_control_success(self, key: str) -> bool:
        if not key.startswith(_APPROVAL_CONTROL_PREFIX):
            return False
        context = self._context_provider()
        completion = self._controller.complete_request(
            key,
            success=True,
            selected_thread_id=context.selected_thread_id,
            selection_generation=context.selection_generation,
            bridge_generation=context.bridge_generation,
            closing=context.closing,
        )
        if completion.matched:
            self._refresh_controls()
            if completion.refresh_status:
                self._request_status()
        return True

    def apply_control_failure(self, key: str, message: str) -> bool:
        if not key.startswith(_APPROVAL_CONTROL_PREFIX):
            return False
        context = self._context_provider()
        completion = self._controller.complete_request(
            key,
            success=False,
            selected_thread_id=context.selected_thread_id,
            selection_generation=context.selection_generation,
            bridge_generation=context.bridge_generation,
            message=message,
            closing=context.closing,
        )
        if completion.matched:
            self._refresh_controls()
            if completion.refresh_status:
                self._request_status()
        return True

    @staticmethod
    def _can_control(context: ApprovalContext, token: str | None) -> bool:
        return bool(
            context.control_available
            and context.managed_control_available
            and context.control_token_available
            and isinstance(token, str)
            and token
            and not context.closing
        )
