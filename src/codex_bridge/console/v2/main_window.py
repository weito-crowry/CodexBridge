from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..api_client import ApiClient
from ..appearance import install_appearance
from ..common.runtime import RuntimeController, RuntimeExitCallbacks, RuntimeViewCallbacks
from ..common.runtime_binding import bind_runtime_services
from ..common.ui_version import UIVersion, install_ui_version_menu
from ..config import ConsoleConfig
from ..i18n import initialize_language, install_language_menu, tr
from ..timer_bootstrap import RuntimeTimerCallbacks, build_runtime_timers
from ..tray_controller import TrayController, TrayControllerPorts, TrayState

_EXIT_TIMEOUT_SECONDS = 12.0
_LOGGER = logging.getLogger(__name__)


def _ignore_runtime_callback(*_args: object) -> None:
    return


class MainWindow(QMainWindow):
    """Minimal V2 shell over the shared Console runtime services."""

    _appearance_menu: QMenu

    def __init__(
        self,
        config: ConsoleConfig,
        parent: QWidget | None = None,
        *,
        api_client: Any | None = None,
        runtime_controller: RuntimeController | None = None,
        appearance_settings: QSettings | None = None,
        appearance_system_scheme_getter: Callable[[], object] | None = None,
        ui_version: UIVersion = "v2",
        enable_external_thread_monitor: bool = False,
        tray_factory: Callable[[QWidget], Any] | None = None,
        tray_available: bool | None = None,
        quit_application: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        del enable_external_thread_monitor
        settings = (
            appearance_settings
            if appearance_settings is not None
            else QSettings("CodexBridge", "Console")
        )
        initialize_language(settings)
        if runtime_controller is not None:
            client = api_client if api_client is not None else runtime_controller.api_client
            if client is not runtime_controller.api_client:
                raise ValueError("V2 MainWindow and RuntimeController must share one ApiClient")
        else:
            client = api_client if api_client is not None else ApiClient(config.base_url, self)
            runtime_controller = RuntimeController(config, client, parent=self)

        self._config = config
        self._appearance_settings = settings
        self._runtime_controller = runtime_controller
        self._client = client
        self._ui_version = ui_version
        self._tray_available = (
            QSystemTrayIcon.isSystemTrayAvailable() if tray_available is None else tray_available
        )
        self._quit_application = quit_application or self._quit_qapplication
        self._tray_state = TrayState()
        self._last_connection_status = ""
        application = QApplication.instance()
        if isinstance(application, QApplication):
            self.setWindowIcon(application.windowIcon())

        self.setWindowTitle("CodexBridge Console")
        self._build_ui()
        install_appearance(self, settings, appearance_system_scheme_getter)
        self._install_settings_menu()
        self._restore_window_state()

        build_runtime_timers(
            self._runtime_controller,
            RuntimeTimerCallbacks(
                request_health=self._request_health,
                readiness_tick=self._runtime_controller._on_readiness_tick,
                bridge_start_retry_timeout=self._on_bridge_start_retry_timeout,
                stop_confirmation_tick=self._runtime_controller._on_stop_confirmation_tick,
                exit_timeout=self._runtime_controller._on_exit_timeout,
                signal_tick=self._runtime_controller._on_signal_tick,
            ),
            exit_timeout_seconds=_EXIT_TIMEOUT_SECONDS,
            start_background_polling=False,
        )
        self._runtime_binding = bind_runtime_services(self._runtime_controller)
        self._connect_runtime()
        self._bind_runtime_view()
        self._bind_runtime_exit()
        self._build_tray(tray_factory)
        self._runtime_controller._codex_probe_controller.attach(
            self._runtime_controller.codex_probe
        )
        self._runtime_controller.codex_probe.start()
        self._request_health()

    @property
    def page_stack(self) -> QStackedWidget:
        return self._page_stack

    @property
    def thread_button(self) -> QPushButton:
        return self._thread_button

    @property
    def workflow_button(self) -> QPushButton:
        return self._workflow_button

    @property
    def connection_status_label(self) -> QLabel:
        return self._connection_status_label

    def _build_ui(self) -> None:
        root = QWidget(self)
        layout = QVBoxLayout(root)
        header = QHBoxLayout()
        brand = QLabel("CodexBridge", root)
        brand.setObjectName("v2Brand")
        header.addWidget(brand)
        header.addStretch(1)

        self._page_group = QButtonGroup(self)
        self._page_group.setExclusive(True)
        self._thread_button = QPushButton(tr("Thread"), root)
        self._thread_button.setCheckable(True)
        self._workflow_button = QPushButton(tr("Workflow"), root)
        self._workflow_button.setCheckable(True)
        self._page_group.addButton(self._thread_button, 0)
        self._page_group.addButton(self._workflow_button, 1)
        self._thread_button.setChecked(True)
        header.addWidget(self._thread_button)
        header.addWidget(self._workflow_button)
        header.addStretch(1)

        self._connection_status_label = QLabel(
            tr("Connection: {p0}", p0=tr("Connection checking")), root
        )
        self._connection_status_label.setObjectName("v2ConnectionStatus")
        self._connection_status_label.setAccessibleName(tr("Connection"))
        header.addWidget(self._connection_status_label)
        self._refresh_button = QPushButton(tr("Refresh"), root)
        self._refresh_button.clicked.connect(self._request_health)
        header.addWidget(self._refresh_button)
        self._settings_button = QToolButton(root)
        self._settings_button.setText(tr("Settings"))
        self._settings_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        header.addWidget(self._settings_button)
        layout.addLayout(header)

        self._page_stack = QStackedWidget(root)
        self._thread_placeholder = self._placeholder_page(
            "Thread view is under development.", self._page_stack
        )
        self._workflow_placeholder = self._placeholder_page(
            "Workflow view is under development.", self._page_stack
        )
        self._page_stack.addWidget(self._thread_placeholder)
        self._page_stack.addWidget(self._workflow_placeholder)
        layout.addWidget(self._page_stack, 1)

        self._bottom_status_label = QLabel("", root)
        self._bottom_status_label.setObjectName("v2RuntimeDetail")
        layout.addWidget(self._bottom_status_label)
        self.setCentralWidget(root)
        self._page_group.idClicked.connect(self._page_stack.setCurrentIndex)

    @staticmethod
    def _placeholder_page(message: str, parent: QWidget) -> QWidget:
        page = QWidget(parent)
        layout = QVBoxLayout(page)
        label = QLabel(tr(message), page)
        label.setObjectName("v2Placeholder")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addStretch(1)
        layout.addWidget(label)
        layout.addStretch(1)
        return page

    def _install_settings_menu(self) -> None:
        menu = QMenu(self)
        install_language_menu(menu, self._appearance_settings)
        self.screen_version_menu = install_ui_version_menu(
            menu,
            self._appearance_settings,
            current_version=self._ui_version,
            ask_restart=lambda: self._confirm_ui_version_restart(),
            request_restart=self._request_ui_version_restart,
            show_save_error=self._show_ui_version_save_error,
        )
        menu.addSeparator()
        appearance = menu.addMenu(tr("Appearance"))
        appearance.addActions(self._appearance_menu.actions())
        menu.addSeparator()
        menu.addAction(tr("Exit"), self._runtime_controller._begin_exit)
        self._settings_menu = menu
        self._settings_button.setMenu(menu)

    def _build_tray(self, tray_factory: Callable[[QWidget], Any] | None) -> None:
        icon = self.windowIcon()
        self._tray_controller = TrayController(
            TrayControllerPorts(
                parent=self,
                state=self._tray_state,
                tray_available=self._tray_available,
                window_icon=icon,
                tray_factory=tray_factory or (lambda owner: QSystemTrayIcon(icon, owner)),
                is_closing=lambda: self._runtime_controller._closing,
                begin_exit=self._runtime_controller._begin_exit,
                action_callbacks=(),
                message_clicked=lambda: self._tray_controller.show_console(),
            )
        )
        self._tray_controller.build()

    def _connect_runtime(self) -> None:
        self._client.json_succeeded.connect(self._runtime_binding.apply_result)
        self._client.json_failed.connect(self._runtime_binding.apply_error)
        self._client.control_succeeded.connect(self._runtime_binding.apply_control_success)
        self._client.control_failed.connect(self._runtime_binding.apply_control_failure)
        state_changed = getattr(self._runtime_controller.tunnel, "state_changed", None)
        if state_changed is not None:
            state_changed.connect(self._on_tunnel_state_changed)

    def _bind_runtime_view(self) -> None:
        self._runtime_controller.bind_view(
            RuntimeViewCallbacks(
                present_snapshot=self._present_runtime_snapshot,
                runtime_state_changed=_ignore_runtime_callback,
                notify_workflow_readiness=_ignore_runtime_callback,
                sync_composer_ownership=_ignore_runtime_callback,
                sync_approval_controls=_ignore_runtime_callback,
                begin_usage_sequence=_ignore_runtime_callback,
                invalidate_usage_sequence=_ignore_runtime_callback,
                auth_connection_changed=_ignore_runtime_callback,
                schedule_codex_update_auto_check=_ignore_runtime_callback,
                apply_codex_resolution=self._apply_codex_resolution,
                apply_codex_probe_failure=_ignore_runtime_callback,
                set_bottom_status=self._bottom_status_label.setText,
                set_bridge_status=_ignore_runtime_callback,
                set_app_server_status=_ignore_runtime_callback,
                set_codex_status=_ignore_runtime_callback,
                apply_launch_health=self._runtime_controller._apply_launch_health,
                apply_launch_status=self._runtime_controller._apply_launch_status,
                sync_empty_state=_ignore_runtime_callback,
                request_health=self._request_health,
                refresh_auth_controls=_ignore_runtime_callback,
            )
        )

    def _bind_runtime_exit(self) -> None:
        self._runtime_controller.bind_exit_callbacks(
            RuntimeExitCallbacks(
                close_auth=_ignore_runtime_callback,
                notify_workflow_readiness=_ignore_runtime_callback,
                shutdown_workflows=_ignore_runtime_callback,
                stop_external_thread_monitor=self._stop_external_monitor,
                abort_codex_update_probe=_ignore_runtime_callback,
                invalidate_usage_sequence=_ignore_runtime_callback,
                disable_composer_controls=_ignore_runtime_callback,
                reset_history_requests=_ignore_runtime_callback,
                cleanup_view_resources=self._cleanup_view_resources,
                show_restart_failure=self._show_restart_failure,
                quit_application=self._quit_application,
            )
        )

    def _request_health(self) -> None:
        runtime = self._runtime_controller
        if runtime._launch_in_progress and not runtime._stop_confirmation_active:
            return
        self._client.get_json("/healthz", key=f"health:{runtime._bridge_generation}")
        self._client.get_json("/ui-api/status", key=f"bridge-status:{runtime._bridge_generation}")

    def _on_bridge_start_retry_timeout(self) -> None:
        self._runtime_controller._bridge_managed_retry_coordinator.on_retry_timeout()

    def _present_runtime_snapshot(self, snapshot: Any) -> None:
        if snapshot.closing:
            state = tr("Closing")
        elif snapshot.launch_in_progress:
            state = tr("Starting…")
        elif not snapshot.health_observed or not snapshot.status_observed:
            state = tr("Connection checking")
        elif snapshot.health_ok and snapshot.bridge_ready and snapshot.app_server_ready:
            owner = tr("Managed by Console") if snapshot.managed_launch else tr("External Bridge")
            state = tr("Connected · {p0}", p0=owner)
        else:
            state = tr("Connection unavailable")
        text = tr("Connection: {p0}", p0=state)
        if text != self._last_connection_status:
            self._connection_status_label.setText(text)
            self._last_connection_status = text

    def _apply_codex_resolution(self, _resolution: Any) -> None:
        self._runtime_controller._maybe_auto_start_bridge()

    def _on_tunnel_state_changed(self, state: str) -> None:
        self._runtime_controller._tunnel_state = state
        self._runtime_controller.publish_snapshot()

    def _confirm_ui_version_restart(self) -> bool:
        from PySide6.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            self,
            tr("Screen version"),
            tr("Restart Console in the selected screen version?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _show_ui_version_save_error(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.warning(
            self,
            tr("Screen version"),
            tr("Could not save the selected screen version."),
        )

    def _request_ui_version_restart(self, arguments: list[str]) -> None:
        self._runtime_binding.request_restart(tuple(arguments))

    def _restore_window_state(self) -> None:
        geometry = self._appearance_settings.value("console/v2/geometry")
        if geometry is not None:
            try:
                self.restoreGeometry(geometry)
            except (RuntimeError, TypeError):
                pass
        self._restore_maximized = bool(
            self._appearance_settings.value("console/v2/maximized", False)
        )

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._restore_maximized:
            self._restore_maximized = False
            self.showMaximized()

    def _save_window_state(self) -> bool:
        try:
            self._appearance_settings.setValue("console/v2/geometry", self.saveGeometry())
            self._appearance_settings.setValue("console/v2/maximized", self.isMaximized())
            self._appearance_settings.sync()
            status = self._appearance_settings.status()
        except Exception:
            _LOGGER.exception("Failed to save V2 window state")
            return False
        if status != QSettings.Status.NoError:
            _LOGGER.error("Failed to save V2 window state: QSettings status %s", status)
            return False
        return True

    def _stop_external_monitor(self) -> None:
        timers = self._runtime_controller.timers
        if timers is not None:
            timers.external_thread_timer.stop()

    def _cleanup_view_resources(self) -> None:
        self._save_window_state()
        icon = self._tray_state.tray_icon
        if icon is not None:
            hide = getattr(icon, "hide", None)
            if callable(hide):
                hide()

    def _show_restart_failure(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.warning(
            self,
            tr("Settings"),
            tr("Console could not restart. Launch it again to apply the validated settings."),
        )

    def _quit_qapplication(self) -> None:
        application = QApplication.instance()
        if isinstance(application, QApplication):
            application.quit()

    def request_sigint(self) -> None:
        self._runtime_controller.request_sigint()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._save_window_state()
        self._tray_controller.handle_close_event(event)
