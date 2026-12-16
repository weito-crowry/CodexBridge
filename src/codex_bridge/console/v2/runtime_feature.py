from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..common.runtime import RuntimeController, RuntimeUiSnapshot
from ..common.ui_version import UIVersion, install_ui_version_menu
from ..config import ConsoleConfig
from ..i18n import install_language_menu, tr
from ..runtime_ui import (
    runtime_overall_state,
    runtime_retry_available,
    runtime_state_display,
    tunnel_client_presentation,
    tunnel_initialization_diagnostics,
)
from ..tunnel_supervisor import tunnel_state_label


def _observed_text(value: str | None) -> str:
    return value if value else tr("Not observed")


def _owner_text(snapshot: RuntimeUiSnapshot) -> str:
    if snapshot.managed_launch:
        return tr("Managed by Console")
    if snapshot.runtime_state in {"external", "external_unreachable"}:
        return tr("External Bridge")
    return tr("Not managed by Console")


def _short_runtime_status(snapshot: RuntimeUiSnapshot) -> str:
    if snapshot.closing:
        label = tr("Closing")
    elif not snapshot.health_observed and not snapshot.status_observed:
        starting = (
            snapshot.launch_in_progress
            or snapshot.bridge_transition
            or snapshot.managed_start_active
            or snapshot.runtime_state in {"launching", "restarting", "stopping", "recovering"}
        )
        label = tr("Starting") if starting else tr("Checking")
    else:
        label_key = {
            "ready": "Ready",
            "starting": "Starting",
            "degraded": "Needs attention",
            "error": "Error",
        }[runtime_overall_state(snapshot)]
        label = tr(label_key)
    return f"● {label}"


def _runtime_tooltip(snapshot: RuntimeUiSnapshot) -> str:
    health = (
        tr("Not observed")
        if not snapshot.health_observed
        else tr("Healthy")
        if snapshot.health_ok
        else tr("Unavailable")
    )
    tunnel_status = tunnel_state_label(snapshot.tunnel_state)
    return "\n".join(
        (
            runtime_state_display(snapshot.runtime_state, snapshot.runtime_status_label),
            tr("Ownership: {p0}", p0=_owner_text(snapshot)),
            tr("Health: {p0}", p0=health),
            tr("Bridge status: {p0}", p0=_observed_text(snapshot.bridge_status_text)),
            tr("App Server status: {p0}", p0=_observed_text(snapshot.app_server_status_text)),
            tr("Codex status: {p0}", p0=_observed_text(snapshot.codex_status_text)),
            tr("Tunnel status: {p0}", p0=tunnel_status),
        )
    )


class RuntimeDetailsDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("v2RuntimeDetailsDialog")
        self.setWindowTitle(tr("Runtime status"))
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setModal(False)
        self.setMinimumSize(360, 320)
        self.resize(620, 620)

        root = QVBoxLayout(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget(scroll)
        form = QFormLayout(content)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.runtime_state_value = self._value("v2RuntimeStateValue")
        self.owner_value = self._value("v2RuntimeOwnerValue")
        self.health_value = self._value("v2RuntimeHealthValue")
        self.observation_value = self._value("v2RuntimeObservationValue")
        self.bridge_status_value = self._value("v2RuntimeBridgeStatusValue")
        self.app_server_status_value = self._value("v2RuntimeAppServerStatusValue")
        self.codex_status_value = self._value("v2RuntimeCodexStatusValue")
        self.tunnel_status_value = self._value("v2RuntimeTunnelStatusValue")
        self.connection_address_value = self._value("v2RuntimeConnectionAddressValue")
        self.configuration_file_value = self._value("v2RuntimeConfigurationFileValue")
        self.tunnel_profile_value = self._value("v2RuntimeTunnelProfileValue")
        self.tunnel_client_value = self._value("v2RuntimeTunnelClientValue")
        self.tunnel_executable_value = self._value("v2RuntimeTunnelExecutableValue")
        self.tunnel_initialization_value = self._value("v2RuntimeTunnelInitializationValue")
        self.tunnel_initialization_value.setWordWrap(True)
        self.managed_retry_value = self._value("v2RuntimeManagedRetryValue")
        self.stop_confirmation_value = self._value("v2RuntimeStopConfirmationValue")

        for title, value in (
            ("Runtime state", self.runtime_state_value),
            ("Ownership", self.owner_value),
            ("Health", self.health_value),
            ("Status observation", self.observation_value),
            ("Bridge status", self.bridge_status_value),
            ("App Server status", self.app_server_status_value),
            ("Codex status", self.codex_status_value),
            ("Tunnel status", self.tunnel_status_value),
            ("Bridge address", self.connection_address_value),
            ("Configuration file", self.configuration_file_value),
            ("Tunnel profile", self.tunnel_profile_value),
            ("Tunnel client", self.tunnel_client_value),
            ("Tunnel executable", self.tunnel_executable_value),
            ("Tunnel initialization", self.tunnel_initialization_value),
            ("Managed Bridge retry", self.managed_retry_value),
            ("Stop confirmation", self.stop_confirmation_value),
        ):
            form.addRow(tr(title), value)

        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        primary = QGridLayout()
        self.refresh_button = self._button("Refresh", "v2RuntimeRefresh")
        self.retry_button = self._button("Retry", "v2RuntimeRetry")
        self.start_bridge_button = self._button("Start Bridge", "v2RuntimeStartBridge")
        self.stop_bridge_button = self._button("Stop Bridge", "v2RuntimeStopBridge")
        self.restart_bridge_button = self._button("Restart Bridge", "v2RuntimeRestartBridge")
        primary.addWidget(self.refresh_button, 0, 0)
        primary.addWidget(self.retry_button, 0, 1)
        primary.addWidget(self.start_bridge_button, 1, 0)
        primary.addWidget(self.stop_bridge_button, 1, 1)
        primary.addWidget(self.restart_bridge_button, 2, 0, 1, 2)
        root.addLayout(primary)

        advanced = QGroupBox(tr("Advanced"), self)
        advanced_layout = QGridLayout(advanced)
        self.start_tunnel_button = self._button("Start Tunnel", "v2RuntimeStartTunnel")
        self.stop_tunnel_button = self._button("Stop Tunnel", "v2RuntimeStopTunnel")
        self.restart_tunnel_button = self._button("Restart Tunnel", "v2RuntimeRestartTunnel")
        advanced_layout.addWidget(self.start_tunnel_button, 0, 0)
        advanced_layout.addWidget(self.stop_tunnel_button, 0, 1)
        advanced_layout.addWidget(self.restart_tunnel_button, 1, 0, 1, 2)
        root.addWidget(advanced)

        utility = QHBoxLayout()
        self.diagnostics_button = self._button("Diagnostics", "v2RuntimeDiagnostics")
        self.codex_update_button = self._button("Codex update", "v2RuntimeCodexUpdate")
        utility.addWidget(self.diagnostics_button)
        utility.addWidget(self.codex_update_button)
        root.addLayout(utility)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.account_button = self._button("Codex account", "v2RuntimeAccount")
        self.close_button = self._button("Close", "v2RuntimeClose")
        footer.addWidget(self.account_button)
        footer.addWidget(self.close_button)
        root.addLayout(footer)
        self.close_button.clicked.connect(self.close)

    @staticmethod
    def _value(name: str) -> QLabel:
        label = QLabel()
        label.setObjectName(name)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _button(self, title: str, name: str) -> QPushButton:
        button = QPushButton(tr(title), self)
        button.setObjectName(name)
        button.setAccessibleName(tr(title))
        return button

    def apply_snapshot(self, snapshot: RuntimeUiSnapshot, config: ConsoleConfig) -> None:
        self.runtime_state_value.setText(
            runtime_state_display(snapshot.runtime_state, snapshot.runtime_status_label)
        )
        self.owner_value.setText(_owner_text(snapshot))
        self.health_value.setText(
            tr("Not observed")
            if not snapshot.health_observed
            else tr("Healthy")
            if snapshot.health_ok
            else tr("Unavailable")
        )
        self.observation_value.setText(
            tr(
                "Health: {p0}; Status: {p1}",
                p0=tr("Observed") if snapshot.health_observed else tr("Not observed"),
                p1=tr("Observed") if snapshot.status_observed else tr("Not observed"),
            )
        )
        self.bridge_status_value.setText(_observed_text(snapshot.bridge_status_text))
        self.app_server_status_value.setText(_observed_text(snapshot.app_server_status_text))
        self.codex_status_value.setText(_observed_text(snapshot.codex_status_text))
        self.codex_status_value.setToolTip(snapshot.codex_status_tooltip)
        self.tunnel_status_value.setText(tunnel_state_label(snapshot.tunnel_state))
        self.connection_address_value.setText(config.base_url)
        self.configuration_file_value.setText(_observed_text(config.config_path))
        self.tunnel_profile_value.setText(config.tunnel_profile)
        tunnel_client_text, tunnel_client_tooltip = tunnel_client_presentation(snapshot)
        self.tunnel_client_value.setText(tunnel_client_text)
        self.tunnel_client_value.setToolTip(tunnel_client_tooltip or "")
        self.tunnel_executable_value.setText(
            snapshot.tunnel_executable or config.tunnel_executable or tr("Not observed")
        )
        self.tunnel_initialization_value.setText(tunnel_initialization_diagnostics(snapshot))
        retry_status = (
            tr("Retry active")
            if snapshot.managed_start_active
            else tr("Retry exhausted")
            if snapshot.bridge_start_retry_exhausted
            else tr("Retry idle")
        )
        self.managed_retry_value.setText(retry_status)
        self.stop_confirmation_value.setText(
            tr("Stop confirmation pending")
            if snapshot.stop_confirmation_active
            else tr("No stop confirmation pending")
        )

        self.refresh_button.setEnabled(not snapshot.closing)
        self.start_bridge_button.setEnabled(snapshot.start_available and not snapshot.closing)
        self.stop_bridge_button.setEnabled(snapshot.control_available and not snapshot.closing)
        self.restart_bridge_button.setEnabled(snapshot.control_available and not snapshot.closing)
        external_ready = (
            snapshot.runtime_state == "external"
            and snapshot.bridge_ready
            and snapshot.app_server_ready
        )
        control_tooltip = (
            tr("Disabled while the Bridge is managed externally.") if external_ready else ""
        )
        self.stop_bridge_button.setToolTip(control_tooltip)
        self.restart_bridge_button.setToolTip(control_tooltip)
        self.retry_button.setEnabled(runtime_retry_available(snapshot))
        tunnel_available = not snapshot.bridge_transition and not snapshot.closing
        actions = snapshot.tunnel_actions
        self.start_tunnel_button.setEnabled(tunnel_available and actions.start_enabled)
        self.stop_tunnel_button.setEnabled(tunnel_available and actions.stop_enabled)
        self.restart_tunnel_button.setEnabled(tunnel_available and actions.restart_enabled)


class V2RuntimeFeature:
    def __init__(
        self,
        *,
        parent: QWidget,
        config: ConsoleConfig,
        runtime: RuntimeController,
        status_button: QToolButton,
        request_health: Callable[[], None],
        synchronize_bridge_generation: Callable[[], bool],
        set_bottom_status: Callable[[str], None],
    ) -> None:
        self._parent = parent
        self._config = config
        self._runtime = runtime
        self._status_button = status_button
        self._request_health = request_health
        self._synchronize_bridge_generation = synchronize_bridge_generation
        self._set_bottom_status = set_bottom_status
        self._snapshot = runtime.snapshot()
        self._dialog: RuntimeDetailsDialog | None = None
        self._tray_actions: dict[str, QAction] | None = None
        self.settings_menu: QMenu | None = None
        self.settings_detail_menu: QMenu | None = None
        self.screen_version_menu: QMenu | None = None
        self._open_account: Callable[[], None] = lambda: None
        self._open_diagnostics: Callable[[], None] = lambda: None
        self._open_codex_update: Callable[[], None] = lambda: None
        self._status_button.setAccessibleName(tr("Connection status and runtime controls"))
        self._status_button.clicked.connect(lambda _checked=False: self.open_runtime_details())
        self.present_snapshot(self._snapshot)

    @property
    def dialog(self) -> RuntimeDetailsDialog | None:
        return self._dialog

    def install_settings_menu(
        self,
        *,
        settings: QSettings,
        appearance_menu: QMenu,
        settings_button: QToolButton,
        current_version: UIVersion,
        ask_restart: Callable[[], bool],
        request_restart: Callable[[list[str]], None],
        show_save_error: Callable[[], None],
        begin_exit: Callable[[], None],
        open_account: Callable[[], None],
        open_usage: Callable[[], None],
        open_diagnostics: Callable[[], None],
        open_codex_update: Callable[[], None],
        populate_settings_menu: Callable[[QMenu], None],
        refresh_all: Callable[[], None] | None = None,
    ) -> None:
        menu = QMenu(self._parent)
        menu.setObjectName("v2CommonMenu")
        if refresh_all is not None:
            self._add_menu_action(menu, "refresh-all", "Refresh all", True, refresh_all)
            menu.addSeparator()
        self._add_menu_action(menu, "runtime", "Status and runtime management", True)
        self._add_menu_action(menu, "account", "Codex account", True, open_account)
        self._add_menu_action(menu, "usage", "Usage and history", True, open_usage)
        self._add_menu_action(menu, "diagnostics", "Diagnostics", True, open_diagnostics)
        self._add_menu_action(menu, "codex-update", "Codex update", True, open_codex_update)
        menu.addSeparator()
        settings_menu = menu.addMenu(tr("Settings"))
        settings_menu.menuAction().setData("settings")
        self.settings_detail_menu = settings_menu
        populate_settings_menu(settings_menu)
        settings_menu.addSeparator()
        install_language_menu(settings_menu, settings)
        self.screen_version_menu = install_ui_version_menu(
            settings_menu,
            settings,
            current_version=current_version,
            ask_restart=ask_restart,
            request_restart=request_restart,
            show_save_error=show_save_error,
        )
        appearance = settings_menu.addMenu(tr("Appearance"))
        appearance.addActions(appearance_menu.actions())
        menu.addSeparator()
        exit_action = menu.addAction(tr("Exit"))
        exit_action.setData("exit")
        exit_action.triggered.connect(lambda _checked=False: begin_exit())
        self._open_account = open_account
        self._open_diagnostics = open_diagnostics
        self._open_codex_update = open_codex_update
        self.settings_menu = menu
        settings_button.setMenu(menu)
        self.present_snapshot(self._snapshot)

    def _add_menu_action(
        self,
        menu: QMenu,
        action_id: str,
        title: str,
        enabled: bool,
        callback: Callable[[], None] | None = None,
    ) -> None:
        action = menu.addAction(tr(title))
        action.setData(action_id)
        action.setEnabled(enabled)
        if enabled:
            target = callback or self.open_runtime_details
            action.triggered.connect(lambda _checked=False: target())
        else:
            action.setToolTip(tr("Available in a later UI6 phase."))

    def connect_runtime_signals(self) -> None:
        tunnel = self._runtime._tunnel
        state_changed = getattr(tunnel, "state_changed", None)
        if state_changed is not None:
            state_changed.connect(self._on_tunnel_state_changed)
        message_changed = getattr(tunnel, "message_changed", None)
        if message_changed is not None:
            message_changed.connect(self._on_tunnel_message_changed)
        controls_changed = getattr(tunnel, "controls_changed", None)
        if controls_changed is not None:
            controls_changed.connect(self._on_tunnel_controls_changed)

    def present_snapshot(self, snapshot: RuntimeUiSnapshot) -> None:
        self._synchronize_bridge_generation()
        self._snapshot = snapshot
        self._status_button.setText(_short_runtime_status(snapshot))
        runtime_status = runtime_overall_state(snapshot)
        if self._status_button.property("runtimeStatus") != runtime_status:
            self._status_button.setProperty("runtimeStatus", runtime_status)
            style = self._status_button.style()
            style.unpolish(self._status_button)
            style.polish(self._status_button)
            self._status_button.update()
        self._status_button.setToolTip(_runtime_tooltip(snapshot))
        if self._dialog is not None:
            self._dialog.apply_snapshot(snapshot, self._config)
        self._sync_tray_actions(snapshot)

    def tray_action_callbacks(self) -> tuple[tuple[str, Callable[[], None]], ...]:
        return (
            ("Start Bridge", self._start_bridge),
            ("Stop Bridge", lambda: self._transition_bridge("stop")),
            ("Restart Bridge", lambda: self._transition_bridge("restart")),
            ("Start Tunnel", lambda: self._operate_tunnel("start")),
            ("Stop Tunnel", lambda: self._operate_tunnel("stop")),
            ("Restart Tunnel", lambda: self._operate_tunnel("restart")),
        )

    def bind_tray_actions(self, actions: dict[str, QAction]) -> None:
        self._tray_actions = actions
        self._sync_tray_actions(self._snapshot)

    def _sync_tray_actions(self, snapshot: RuntimeUiSnapshot) -> None:
        actions = getattr(self, "_tray_actions", None)
        if actions is None:
            return
        closing = snapshot.closing
        tunnel_available = not snapshot.bridge_transition and not closing
        enabled = {
            "Start Bridge": snapshot.start_available and not closing,
            "Stop Bridge": snapshot.control_available and not closing,
            "Restart Bridge": snapshot.control_available and not closing,
            "Start Tunnel": tunnel_available and snapshot.tunnel_actions.start_enabled,
            "Stop Tunnel": tunnel_available and snapshot.tunnel_actions.stop_enabled,
            "Restart Tunnel": tunnel_available and snapshot.tunnel_actions.restart_enabled,
        }
        for label, state in enabled.items():
            action = actions.get(label)
            if action is not None:
                action.setEnabled(state)

    def open_runtime_details(self) -> None:
        if self._dialog is None:
            self._dialog = RuntimeDetailsDialog(self._parent)
            self._dialog.refresh_button.clicked.connect(self._refresh_runtime)
            self._dialog.retry_button.clicked.connect(self._retry_now)
            self._dialog.start_bridge_button.clicked.connect(self._start_bridge)
            self._dialog.stop_bridge_button.clicked.connect(lambda: self._transition_bridge("stop"))
            self._dialog.restart_bridge_button.clicked.connect(
                lambda: self._transition_bridge("restart")
            )
            self._dialog.start_tunnel_button.clicked.connect(lambda: self._operate_tunnel("start"))
            self._dialog.stop_tunnel_button.clicked.connect(lambda: self._operate_tunnel("stop"))
            self._dialog.restart_tunnel_button.clicked.connect(
                lambda: self._operate_tunnel("restart")
            )
            self._dialog.account_button.clicked.connect(self._open_account)
            self._dialog.diagnostics_button.clicked.connect(self._open_diagnostics)
            self._dialog.codex_update_button.clicked.connect(self._open_codex_update)
        snapshot = self._runtime.snapshot()
        self.present_snapshot(snapshot)
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()

    def hide_for_tray(self) -> None:
        if self._dialog is not None:
            self._dialog.hide()

    def cleanup(self) -> None:
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()

    def _refresh_runtime(self) -> None:
        if not self._runtime.snapshot().closing:
            self._request_health()

    def _retry_now(self) -> None:
        self._runtime._codex_probe_controller.retry_now(
            self._runtime._bridge_lifecycle_controller.retry_now
        )

    def _start_bridge(self) -> None:
        if self._runtime._can_start_bridge():
            self._runtime._start_bridge()

    def _transition_bridge(self, action: str) -> None:
        if not self._runtime._bridge_control_allowed():
            return
        self._runtime._begin_bridge_transition(
            action,
            tunnel_running=self._runtime._tunnel_owned_running(),
        )

    def _operate_tunnel(self, action: str) -> None:
        snapshot = self._runtime.snapshot()
        if snapshot.closing or snapshot.bridge_transition:
            return
        actions = snapshot.tunnel_actions
        if not getattr(actions, f"{action}_enabled"):
            return
        operation = getattr(self._runtime._tunnel, action)
        operation()

    def _on_tunnel_state_changed(self, state: str) -> None:
        self._runtime._tunnel_state = state
        self._runtime.publish_snapshot()

    def _on_tunnel_message_changed(self, message: str) -> None:
        if not self._runtime._closing:
            self._set_bottom_status(message)

    def _on_tunnel_controls_changed(self, *_states: object) -> None:
        self._runtime.publish_snapshot()
