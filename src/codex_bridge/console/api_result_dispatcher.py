from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from .api_error_presentation import format_api_error
from .common.thread_list_activity import ThreadListActivityCoordinator
from .i18n import tr

if TYPE_CHECKING:
    from .main_window import MainWindow

_BRIDGE_LIFECYCLE_STATES = frozenset({"starting", "ready", "stopping", "failed", "stopped"})


def _observe_lifecycle(window: MainWindow, payload: object) -> str | None:
    value = payload.get("lifecycle") if isinstance(payload, Mapping) else None
    state = value if isinstance(value, str) and value in _BRIDGE_LIFECYCLE_STATES else None
    window._bridge_lifecycle_state = state
    return state


class ApiResultDispatcher:
    def __init__(
        self,
        window: MainWindow,
        *,
        read_project_names: Callable[[], dict[str, str]],
        observe_thread_status: Callable[[Mapping[str, object]], tuple[bool, str | None]],
        thread_list_activity: ThreadListActivityCoordinator | None = None,
    ) -> None:
        self._window = window
        self._read_project_names = read_project_names
        self._observe_thread_status = observe_thread_status
        self._thread_list_activity = thread_list_activity

    def apply_result(self, key: str, payload: object) -> None:
        window = self._window
        thread_list_callback = key in {"threads", "threads-more", "active-threads"}
        if thread_list_callback and self._thread_list_activity is not None:
            self._thread_list_activity.note_callback_received(key)
        runtime_binding = getattr(window, "_runtime_binding", None)
        runtime = getattr(window, "_runtime_controller", None)
        if runtime_binding is not None and runtime_binding.apply_result(key, payload):
            if thread_list_callback and self._thread_list_activity is not None:
                self._thread_list_activity.note_callback_discarded(key, "runtime_binding_consumed")
            return
        if (
            runtime_binding is None
            and runtime is not None
            and runtime.apply_api_result(key, payload)
        ):
            if thread_list_callback and self._thread_list_activity is not None:
                self._thread_list_activity.note_callback_discarded(key, "runtime_binding_consumed")
            return
        current_key = _current_generation_key(window, key)
        if current_key is None:
            return
        key = current_key
        if key.startswith("selection:"):
            selection_binding = getattr(window, "_selection_read_binding", None)
            if selection_binding is not None:
                if not selection_binding.is_current_response(key):
                    return
                selection_binding.finish_response(key)
        if key in window._pending_thread_copies:
            window._apply_thread_copy_page(key, payload)
            return
        if window._bulk_thread_naming.handle_result(key, payload):
            return
        if key.startswith("rename:"):
            window._thread_interactions.apply_rename_success(key)
            return
        if window._bridge_stop_confirmation.active and key in {"health", "bridge-status"}:
            if key == "health":
                lifecycle = _observe_lifecycle(window, payload)
                window._health_observed = True
                window._health_ok = (
                    isinstance(payload, Mapping)
                    and payload.get("status") == "ok"
                    and lifecycle in {None, "ready"}
                )
                window._bridge_stop_confirmation.observe_health(True, ready=window._health_ok)
            elif isinstance(payload, Mapping):
                lifecycle = _observe_lifecycle(window, payload)
                lifecycle_ready = lifecycle in {None, "ready"}
                window._status_observed = True
                window._bridge_ready = lifecycle_ready and payload.get("bridge") in {
                    "ready",
                    "connected",
                }
                window._app_server_ready = lifecycle_ready and payload.get("app_server") in {
                    "ready",
                    "connected",
                }
                window._bridge_stop_confirmation.observe_status(
                    True, ready=window._bridge_ready and window._app_server_ready
                )
                auth_controller = getattr(window, "_account_auth_controller", None)
                if auth_controller is not None:
                    auth_controller.on_connection_changed(
                        window._bridge_ready and window._app_server_ready
                    )
            window._maybe_finish_stop_confirmation()
            return
        if key == "health":
            lifecycle = _observe_lifecycle(window, payload)
            window._health_observed = True
            window._health_ok = (
                isinstance(payload, Mapping)
                and payload.get("status") == "ok"
                and lifecycle in {None, "ready"}
            )
            if window._health_ok:
                window.bottom_status_label.setText(tr("Bridge reachable"))
            window._apply_runtime_observation()
            window._sync_overall_status()
            window._sync_empty_state()
            return
        if key == "bridge-status":
            window._status_observed = True
            was_ready = window._bridge_ready and window._app_server_ready
            if isinstance(payload, Mapping):
                lifecycle = _observe_lifecycle(window, payload)
                lifecycle_ready = lifecycle in {None, "ready"}
                bridge = payload.get("bridge")
                app_server = payload.get("app_server")
                window._bridge_ready = lifecycle_ready and bridge in {"ready", "connected"}
                window._app_server_ready = lifecycle_ready and app_server in {
                    "ready",
                    "connected",
                }
                window.bridge_status_label.setText(
                    tr("Bridge: connected") if window._bridge_ready else tr("Bridge: disconnected")
                )
                window.app_server_status_label.setText(
                    tr("App Server: ready")
                    if window._app_server_ready
                    else tr("App Server: failed")
                )
                window._apply_runtime_observation()
            else:
                window._bridge_ready = False
                window._app_server_ready = False
                window.bridge_status_label.setText(tr("Bridge: disconnected"))
                window.app_server_status_label.setText(tr("App Server: failed"))
                window._apply_runtime_observation()
            window._record_bridge_status_observation(
                window._bridge_ready and window._app_server_ready,
                reason=(
                    "bridge_unavailable" if not window._bridge_ready else "app_server_unavailable"
                ),
            )
            auth_controller = getattr(window, "_account_auth_controller", None)
            if auth_controller is not None:
                auth_controller.on_connection_changed(
                    window._bridge_ready and window._app_server_ready
                )
            ready = window._usage_ready
            if ready and not was_ready:
                window._begin_usage_sequence()
                window._schedule_codex_update_auto_check()
            elif not ready:
                window._invalidate_usage_sequence()
            window._sync_overall_status()
            window._sync_empty_state()
            return
        if key == "usage":
            window._usage_requests.apply_result(payload)
            return
        if key == "launch:health":
            window._apply_launch_health(payload)
            return
        if key == "launch:status":
            window._apply_launch_status(payload)
            return
        if key == "threads":
            if self._thread_list_activity is not None:
                self._thread_list_activity.apply_thread_list(payload)
                return
            if isinstance(payload, Mapping) and isinstance(payload.get("threads"), list):
                external = payload.get("external_threads")
                if isinstance(external, list):
                    window._apply_external_running_threads(
                        {
                            row["id"]: row
                            for row in external
                            if isinstance(row, Mapping) and isinstance(row.get("id"), str)
                        }
                    )
                threads = [thread for thread in payload["threads"] if isinstance(thread, Mapping)]
                snapshot = window._thread_session.merge_thread_list_statuses(
                    threads, self._observe_thread_status
                )
                window.thread_pane.set_threads(
                    threads,
                    thread_statuses=snapshot.thread_turn_statuses,
                    project_names=self._read_project_names(),
                )
                if not threads and window.thread_pane.thread_count == 0:
                    window.thread_pane.set_empty_state(tr("No threads found."))
                window._sync_empty_state()
            return
        if key == "threads-more":
            if self._thread_list_activity is not None:
                self._thread_list_activity.apply_more_thread_list(payload)
            return
        if key == "active-threads":
            if self._thread_list_activity is not None:
                self._thread_list_activity.apply_active_thread_list(payload)
            return

        window._selection_result_controller.apply_success(key, payload)

    def apply_error(self, key: str, message: str) -> None:
        window = self._window
        thread_list_callback = key in {"threads", "threads-more", "active-threads"}
        if thread_list_callback and self._thread_list_activity is not None:
            self._thread_list_activity.note_callback_received(key)
        runtime_binding = getattr(window, "_runtime_binding", None)
        runtime = getattr(window, "_runtime_controller", None)
        if runtime_binding is not None and runtime_binding.apply_error(key, message):
            if thread_list_callback and self._thread_list_activity is not None:
                self._thread_list_activity.note_callback_discarded(key, "runtime_binding_consumed")
            return
        if (
            runtime_binding is None
            and runtime is not None
            and runtime.apply_api_error(key, message)
        ):
            if thread_list_callback and self._thread_list_activity is not None:
                self._thread_list_activity.note_callback_discarded(key, "runtime_binding_consumed")
            return
        current_key = _current_generation_key(window, key)
        if current_key is None:
            return
        key = current_key
        if key.startswith("selection:"):
            selection_binding = getattr(window, "_selection_read_binding", None)
            if selection_binding is not None:
                if not selection_binding.is_current_response(key):
                    return
                selection_binding.finish_response(key)
        if key in window._pending_thread_copies:
            window._thread_interactions.discard_copy(key)
            return
        if window._bulk_thread_naming.handle_error(key, message):
            return
        if key.startswith("rename:"):
            window._thread_interactions.discard_rename(key)
            return
        if key == "launch:health":
            window._bridge_readiness.fail_health()
            return
        if key == "launch:status":
            window._bridge_readiness.fail_status()
            return
        if window._bridge_stop_confirmation.active and key in {"health", "bridge-status"}:
            if key == "health":
                window._health_observed = True
                window._health_ok = False
                window.bridge_status_label.setText(tr("Bridge: disconnected"))
                window._bridge_stop_confirmation.observe_health(False)
            else:
                window._status_observed = True
                window._bridge_ready = False
                window._app_server_ready = False
                window.app_server_status_label.setText(tr("App Server: failed"))
                window._bridge_stop_confirmation.observe_status(False)
                auth_controller = getattr(window, "_account_auth_controller", None)
                if auth_controller is not None:
                    auth_controller.on_connection_changed(False)
            window._maybe_finish_stop_confirmation()
            return
        if key in {"health", "bridge-status"}:
            if key == "health":
                window._health_observed = True
                window._health_ok = False
            else:
                window._status_observed = True
                window._bridge_ready = False
                window._app_server_ready = False
                window._invalidate_usage_sequence()
                auth_controller = getattr(window, "_account_auth_controller", None)
                if auth_controller is not None:
                    auth_controller.on_connection_changed(False)
            window.bridge_status_label.setText(tr("Bridge: disconnected"))
            window.app_server_status_label.setText(tr("App Server: failed"))
            window.bottom_status_label.setText(format_api_error(message))
            window._apply_runtime_observation()
            if key == "bridge-status":
                window._record_bridge_status_observation(
                    False,
                    reason="status_request_failed",
                )
            window._sync_overall_status()
            window._sync_empty_state()
            return
        if key == "usage":
            window._usage_requests.apply_error(message)
            return
        if key == "threads":
            if self._thread_list_activity is not None:
                self._thread_list_activity.mark_thread_list_failed(key=key)
            return
        if key == "threads-more":
            if self._thread_list_activity is not None:
                self._thread_list_activity.mark_thread_list_failed(key=key)
            return
        if key == "active-threads":
            if self._thread_list_activity is not None:
                self._thread_list_activity.mark_active_thread_list_failed()
            return
        window._selection_result_controller.apply_error(key, message)


def _current_generation_key(window: MainWindow, key: str) -> str | None:
    if key.startswith("launch:"):
        parts = key.split(":")
        if (
            len(parts) != 3
            or not parts[1].isdecimal()
            or int(parts[1]) != window._launch_generation
            or not window._launch_in_progress
            or parts[2] not in {"health", "status"}
        ):
            return None
        return f"launch:{parts[2]}"

    for request_name in ("health", "bridge-status"):
        if key == request_name:
            if window._bridge_generation != 0 or window._launch_in_progress:
                return None
            return key
        prefix = f"{request_name}:"
        if key.startswith(prefix):
            generation = key.removeprefix(prefix)
            if (
                not generation.isdecimal()
                or int(generation) != window._bridge_generation
                or (window._launch_in_progress and not window._bridge_stop_confirmation.active)
            ):
                return None
            return request_name
    return key
