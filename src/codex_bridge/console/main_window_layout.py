from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .composer_widget import ComposerWidget
from .configuration_error_presentation import format_configuration_error
from .i18n import tr
from .usage import (
    format_codex_usage,
    format_codex_usage_detail,
    format_codex_usage_tooltip,
)
from .usage_shortcut_label import UsageShortcutLabel
from .widgets import ActivityPane, HistoryPane, ThreadListPane

if TYPE_CHECKING:
    from .main_window import MainWindow


def _toggle_activity_pane(window: MainWindow) -> None:
    splitter = window.splitter
    activity = window.activity_pane
    if activity.isHidden():
        activity.show()
        saved_sizes = window.history_pane.saved_activity_splitter_sizes()
        if isinstance(saved_sizes, list) and len(saved_sizes) == splitter.count():
            splitter.setSizes(saved_sizes)
        window.history_pane.set_activity_visible(True)
        return

    sizes = splitter.sizes()
    if len(sizes) == splitter.count():
        window.history_pane.remember_activity_splitter_sizes(sizes)
    activity.hide()
    splitter.setSizes([sizes[0], sizes[1] + sizes[2], 0])
    window.history_pane.set_activity_visible(False)


def build_main_window_ui(window: MainWindow) -> None:
    window.bridge_status_label = QLabel(tr("Bridge: disconnected"))
    window.app_server_status_label = QLabel(tr("App Server: failed"))
    window.stream_status_label = QLabel(tr("Stream: idle"))
    window.codex_status_label = QLabel(tr("Codex: checking"))
    window.runtime_status_label = QLabel(tr("Runtime: unavailable"))
    window.tunnel_status_label = QLabel(tr("Tunnel: unavailable"))
    window.tunnel_client_status_label = QLabel(tr("Tunnel Client: unavailable"))
    window.tunnel_init_diagnostics_label = QLabel(tr("Tunnel initialization checks have not run."))
    window.tunnel_init_diagnostics_label.setWordWrap(True)
    config_state = "ready" if window._config.roots_ready else "error"
    window.config_status_label = QLabel(
        tr("Config: {p0} · roots {p1}", p0=tr(config_state), p1=window._config.roots_count)
    )
    window.config_status_label.setToolTip(
        format_configuration_error(window._config.roots_error or "")
        or tr("Allowed roots are ready")
    )
    window.overall_status_label = QLabel(tr("● Starting"))
    window.overall_detail_label = QLabel(tr("● Starting"))
    window.usage_status_label = UsageShortcutLabel(format_codex_usage(window._usage))
    window.codex_update_banner_label = QLabel("")
    window.codex_update_banner_label.setVisible(False)
    window.status_button = QPushButton(tr("Status"))
    menu_bar = window.menuBar()
    window.file_menu = menu_bar.addMenu(tr("File"))
    exit_action = window.file_menu.addAction(tr("Exit"))
    exit_action.triggered.connect(lambda _checked=False: window._begin_exit())
    window.view_menu = menu_bar.addMenu(tr("View"))
    status_action = window.view_menu.addAction(tr("Status"))
    status_action.triggered.connect(lambda _checked=False: window._show_status())
    diagnostics_action = window.view_menu.addAction(tr("Diagnostics"))
    diagnostics_action.triggered.connect(lambda _checked=False: window.toggle_diagnostics())
    window.workflow_management_action = window.view_menu.addAction(tr("Workflows…"))
    window.workflow_management_action.triggered.connect(
        lambda _checked=False: window._show_workflow_management_dialog()
    )
    window.settings_menu = menu_bar.addMenu(tr("Settings"))
    window.diagnostics_toggle_button = QPushButton(tr("Diagnostics"))
    window.diagnostics_clear_button = QPushButton(tr("Clear"))
    window.retry_now_button = QPushButton(tr("Retry now"))
    window.restart_codexbridge_button = QPushButton(tr("Restart CodexBridge"))
    window.advanced_toggle_button = QPushButton(tr("Advanced"))
    window.advanced_toggle_button.setCheckable(True)
    window.start_bridge_button = QPushButton(tr("Start Bridge"))
    window.stop_bridge_button = QPushButton(tr("Stop Bridge"))
    window.restart_bridge_button = QPushButton(tr("Restart Bridge"))
    window.start_tunnel_button = QPushButton(tr("Start Tunnel"))
    window.stop_tunnel_button = QPushButton(tr("Stop Tunnel"))
    window.restart_tunnel_button = QPushButton(tr("Restart Tunnel"))
    window.start_bridge_button.setEnabled(False)
    window.stop_bridge_button.setEnabled(False)
    window.restart_bridge_button.setEnabled(False)
    window.stop_tunnel_button.setEnabled(False)
    window.restart_tunnel_button.setEnabled(False)
    window.retry_now_button.setEnabled(False)
    window.restart_codexbridge_button.setEnabled(False)
    for label in (
        window.bridge_status_label,
        window.app_server_status_label,
        window.stream_status_label,
        window.codex_status_label,
        window.runtime_status_label,
        window.tunnel_status_label,
        window.tunnel_client_status_label,
        window.config_status_label,
    ):
        label.setObjectName("detailStatus")
    window.overall_status_label.setObjectName("topStatus")
    window.overall_detail_label.setObjectName("detailStatus")
    window.usage_status_label.setObjectName("topStatus")
    window.usage_status_label.setProperty("usageShortcut", True)
    window.usage_status_label.setToolTip(format_codex_usage_tooltip(window._usage))

    window.usage_detail_label = QLabel(format_codex_usage_detail(window._usage))
    window.usage_detail_label.setWordWrap(True)
    window.usage_history_button = QPushButton(tr("Show usage history"))
    window.usage_history_button.setObjectName("showUsageHistory")
    window.usage_history_button.setFlat(True)
    window.usage_history_button.setCursor(Qt.CursorShape.PointingHandCursor)
    window.codex_latest_label = QLabel(tr("Not checked"))
    window.codex_update_status_label = QLabel(tr("Not checked"))
    window.codex_update_message_label = QLabel("")
    window.codex_update_message_label.setWordWrap(True)
    window.codex_update_check_button = QPushButton(tr("Check for updates"))
    window.codex_update_button = QPushButton(tr("Update"))
    window.codex_update_check_button.setEnabled(False)
    window.codex_update_button.setEnabled(False)
    codex_update_controls = QWidget(window)
    codex_update_controls_layout = QHBoxLayout(codex_update_controls)
    codex_update_controls_layout.setContentsMargins(0, 0, 0, 0)
    codex_update_controls_layout.addWidget(window.codex_update_check_button)
    codex_update_controls_layout.addWidget(window.codex_update_button)
    window.status_refresh_button = QPushButton(tr("Refresh"))
    window.status_close_button = QPushButton(tr("Close"))
    window.account_auth_status_label = QLabel(tr("Codex account: status unavailable"))
    window.account_auth_login_button = QPushButton(tr("Sign in / Re-sign in"))
    window.account_auth_device_button = QPushButton(tr("Sign in with device code"))
    window.account_auth_cancel_button = QPushButton(tr("Cancel sign-in"))
    window.account_auth_refresh_button = QPushButton(tr("Refresh account status"))

    window.status_dialog = QDialog(window)
    window.status_dialog.setWindowTitle(tr("CodexBridge Status"))
    window.status_dialog.setModal(False)
    dialog_layout = QVBoxLayout(window.status_dialog)
    account_auth_controls = QWidget(window.status_dialog)
    account_auth_controls_layout = QHBoxLayout(account_auth_controls)
    account_auth_controls_layout.setContentsMargins(0, 0, 0, 0)
    for button in (
        window.account_auth_login_button,
        window.account_auth_device_button,
        window.account_auth_cancel_button,
        window.account_auth_refresh_button,
    ):
        account_auth_controls_layout.addWidget(button)

    def add_section(title: str, rows: list[tuple[str, QWidget]]) -> None:
        group = QGroupBox(title, window.status_dialog)
        form = QFormLayout(group)
        for name, widget in rows:
            form.addRow(name, widget)
        dialog_layout.addWidget(group)

    add_section(tr("Overall"), [(tr("State"), window.overall_detail_label)])
    add_section(
        tr("Connection"),
        [
            (tr("Bridge"), window.bridge_status_label),
            (tr("App Server"), window.app_server_status_label),
            (tr("Stream"), window.stream_status_label),
        ],
    )
    add_section(
        tr("Codex"),
        [
            (tr("Version"), window.codex_status_label),
            (tr("Latest"), window.codex_latest_label),
            (tr("Update"), window.codex_update_status_label),
            ("", codex_update_controls),
            (tr("Status"), window.codex_update_message_label),
            (tr("Runtime"), window.runtime_status_label),
        ],
    )
    add_section(
        tr("Codex account"),
        [(tr("Account"), window.account_auth_status_label), ("", account_auth_controls)],
    )
    add_section(
        tr("Usage"),
        [(tr("Codex Usage"), window.usage_detail_label), ("", window.usage_history_button)],
    )
    add_section(
        tr("Tunnel"),
        [
            (tr("Tunnel"), window.tunnel_status_label),
            (tr("Client"), window.tunnel_client_status_label),
            (tr("Initialization"), window.tunnel_init_diagnostics_label),
        ],
    )
    add_section(tr("Configuration"), [(tr("Config"), window.config_status_label)])

    lifecycle_controls = QHBoxLayout()
    lifecycle_controls.addWidget(window.retry_now_button)
    lifecycle_controls.addWidget(window.restart_codexbridge_button)
    dialog_layout.addLayout(lifecycle_controls)
    dialog_layout.addWidget(window.advanced_toggle_button)

    window.advanced_controls = QWidget(window.status_dialog)
    bridge_controls = QHBoxLayout(window.advanced_controls)
    bridge_controls.setContentsMargins(0, 0, 0, 0)
    for button in (
        window.start_bridge_button,
        window.stop_bridge_button,
        window.restart_bridge_button,
        window.start_tunnel_button,
        window.stop_tunnel_button,
        window.restart_tunnel_button,
    ):
        bridge_controls.addWidget(button)
    dialog_layout.addWidget(window.advanced_controls)
    window.advanced_controls.setVisible(False)
    dialog_buttons = QHBoxLayout()
    dialog_buttons.addStretch(1)
    dialog_buttons.addWidget(window.status_refresh_button)
    dialog_buttons.addWidget(window.status_close_button)
    dialog_layout.addLayout(dialog_buttons)
    window.status_dialog.adjustSize()

    status_bar = QHBoxLayout()
    status_bar.addWidget(window.overall_status_label)
    status_bar.addStretch(1)
    status_bar.addWidget(window.codex_update_banner_label)
    status_bar.addWidget(window.usage_status_label)
    status_bar.addWidget(window.status_button)

    window.thread_pane = ThreadListPane()
    window.history_pane = HistoryPane()
    composer_widget = ComposerWidget(
        window._config.allowed_roots,
        attachment_staging_directory=window._config.attachment_staging_directory,
    )
    window.composer_widget = composer_widget
    conversation_pane = QWidget()
    conversation_pane.setObjectName("conversationPane")
    conversation_layout = QVBoxLayout(conversation_pane)
    conversation_layout.setContentsMargins(0, 0, 0, 0)
    conversation_layout.setSpacing(0)
    conversation_layout.addWidget(window.history_pane, 1)
    conversation_layout.addWidget(composer_widget)
    window.activity_pane = ActivityPane(
        activity_state=window._activity_state,
        approval_controller=window._approval_controller,
        approval_context_provider=window._approval_context,
    )
    window.splitter = QSplitter(Qt.Orientation.Horizontal)
    window.splitter.addWidget(window.thread_pane)
    window.splitter.addWidget(conversation_pane)
    window.splitter.addWidget(window.activity_pane)
    window.splitter.setStretchFactor(0, 0)
    window.splitter.setStretchFactor(1, 1)
    window.splitter.setStretchFactor(2, 0)
    window.splitter.setSizes([300, 760, 340])
    window.history_pane.activity_visibility_requested.connect(lambda: _toggle_activity_pane(window))
    window.activity_pane.pending_state_changed.connect(
        window.history_pane.set_pending_request_state
    )

    window.diagnostics_pane = QWidget()
    diagnostics_layout = QVBoxLayout(window.diagnostics_pane)
    diagnostics_layout.setContentsMargins(0, 4, 0, 4)
    diagnostics_header = QHBoxLayout()
    window.diagnostics_title_label = QLabel(tr("Diagnostics"))
    diagnostics_header.addWidget(window.diagnostics_title_label)
    diagnostics_header.addStretch(1)
    window.diagnostics_filter_buttons = {}
    window.diagnostics_filter_group = QButtonGroup(window.diagnostics_pane)
    window.diagnostics_filter_group.setExclusive(True)
    for key, filter_label in (("All", tr("All")), ("stdout", "stdout"), ("stderr", "stderr")):
        button = QPushButton(filter_label)
        button.setCheckable(True)
        button.setProperty("diagnosticsFilter", key)
        window.diagnostics_filter_group.addButton(button)
        diagnostics_header.addWidget(button)
        window.diagnostics_filter_buttons[key] = button
    window.diagnostics_filter_buttons["All"].setChecked(True)
    diagnostics_header.addWidget(window.diagnostics_clear_button)
    diagnostics_layout.addLayout(diagnostics_header)
    window.diagnostics_text = QPlainTextEdit()
    window.diagnostics_text.setReadOnly(True)
    window.diagnostics_text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    window.diagnostics_text.setMaximumBlockCount(2000)
    window.diagnostics_text.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
    diagnostics_layout.addWidget(window.diagnostics_text)
    window.diagnostics_pane.setVisible(False)
    window.diagnostics_toggle_button.clicked.connect(lambda: window.toggle_diagnostics())
    window.diagnostics_clear_button.clicked.connect(lambda: window._diagnostics_panel.clear())
    for key, button in window.diagnostics_filter_buttons.items():
        button.clicked.connect(
            lambda checked, selected=key: window._diagnostics_panel.set_filter(selected)
        )

    window.bottom_status_label = QLabel(tr("Starting…"))
    window.bottom_status_label.setObjectName("bottomStatus")
    window.bottom_status_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    root = QWidget()
    layout = QVBoxLayout(root)
    layout.addLayout(status_bar)
    layout.addWidget(window.splitter, 1)
    layout.addWidget(window.diagnostics_pane)
    bottom_bar = QHBoxLayout()
    bottom_bar.addWidget(window.bottom_status_label, 1)
    bottom_bar.addWidget(window.diagnostics_toggle_button)
    layout.addLayout(bottom_bar)
    window.setCentralWidget(root)
