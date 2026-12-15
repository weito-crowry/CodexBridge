from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from secrets import token_urlsafe
from time import monotonic

from ..bridge_lifecycle_actions import BridgeLifecycleController
from ..bridge_managed_retry import BridgeManagedRetryCoordinator
from ..bridge_readiness import BridgeReadinessCoordinator
from ..bridge_runtime_observer import BridgeRuntimeObserver
from ..bridge_stop_confirmation import BridgeStopConfirmationCoordinator
from ..bridge_transition import BridgeTransitionContext, BridgeTransitionCoordinator
from ..codex_probe_controller import CodexProbeController
from ..i18n import tr
from .runtime import RuntimeController


@dataclass(frozen=True, slots=True)
class RuntimeBinding:
    """Shared routing and controller assembly for a selected Console view."""

    runtime: RuntimeController

    def apply_result(self, key: str, payload: object) -> bool:
        return self.runtime.apply_api_result(key, payload)

    def apply_error(self, key: str, message: str) -> bool:
        return self.runtime.apply_api_error(key, message)

    def apply_control_success(self, key: str) -> bool:
        return self.runtime.apply_control_success(key)

    def apply_control_failure(self, key: str, message: str) -> bool:
        return self.runtime.apply_control_failure(key, message)

    def request_restart(self, arguments: tuple[str, ...] | None = None) -> None:
        self.runtime.request_restart(arguments)
        self.runtime._begin_exit()


def bind_runtime_services(
    runtime: RuntimeController,
    *,
    sync_codex_update_controls: Callable[[], None] | None = None,
    apply_codex_probe_failure: Callable[[str], None] | None = None,
    generate_control_token: Callable[[], str] | None = None,
    clock: Callable[[], float] = monotonic,
) -> RuntimeBinding:
    lifecycle = BridgeLifecycleController(
        runtime,
        generate_control_token=generate_control_token or (lambda: token_urlsafe(32)),
    )
    runtime._bridge_lifecycle_controller = lifecycle
    runtime._bridge_runtime_observer = BridgeRuntimeObserver(runtime)
    runtime._codex_probe_controller = CodexProbeController(
        runtime,
        update_start_button=runtime._update_start_button,
        sync_codex_update_controls=sync_codex_update_controls or (lambda: None),
        apply_probe_failure=apply_codex_probe_failure,
    )
    runtime._bridge_managed_retry_coordinator = BridgeManagedRetryCoordinator(
        runtime.bridge_start_retry_timer,
        get_is_closing=lambda: runtime._closing,
        can_start_bridge=runtime._can_start_bridge,
        start_bridge_managed=lambda: runtime._start_bridge(managed=True),
        update_start_button=runtime._update_start_button,
    )
    runtime._bridge_stop_confirmation = BridgeStopConfirmationCoordinator(
        runtime.stop_confirmation_timer,
        on_confirmed=runtime._on_stop_confirmation_confirmed,
        on_timed_out=runtime._on_stop_confirmation_timed_out,
        request_health=runtime._request_health,
        poll_managed_process=lifecycle.poll_managed_stop,
        clock=clock,
    )

    def on_shutdown_request_failure() -> None:
        runtime.apply_control_failure("control:shutdown", tr("Bridge control request failed"))

    runtime._bridge_transition_coordinator = BridgeTransitionCoordinator(
        get_context=lambda: BridgeTransitionContext(
            runtime._closing,
            runtime._control_token,
            runtime._stop_confirmation_active,
        ),
        stop_tunnel=lambda on_finished: runtime._tunnel.stop(on_finished=on_finished),
        post_shutdown=lambda token: runtime.api_client.post_control_shutdown(
            token, key="control:shutdown"
        ),
        on_transition_started=runtime._on_bridge_transition_started,
        on_request_failure=on_shutdown_request_failure,
    )
    runtime._bridge_readiness = BridgeReadinessCoordinator(
        runtime.readiness_timer,
        runtime.api_client,
        runtime._set_bridge_status,
        runtime._set_app_server_status,
        is_closing=lambda: runtime._closing,
        is_launch_in_progress=lambda: runtime._launch_in_progress,
        on_ready=runtime._finish_launch_if_ready,
        on_timeout=runtime._on_launch_readiness_timeout,
        is_launch_process_active=lifecycle.launch_process_active,
        on_process_exit=lifecycle.on_launch_process_exited,
    )
    return RuntimeBinding(runtime)
