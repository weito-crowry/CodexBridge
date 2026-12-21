from __future__ import annotations

import signal
import sys
from collections.abc import Callable
from typing import Any

from ..config import ConsoleConfig
from ..console_restart import ConsoleRestartHandoff
from .ui_version import DEFAULT_UI_VERSION, UIVersion


class ConsoleStartupError(RuntimeError):
    """A selected Console view could not be initialized."""


class ConsoleApplication:
    """Compose the selected Console view and its single API client for GUI startup."""

    def __init__(
        self,
        config: ConsoleConfig,
        *,
        application_factory: Callable[[list[str]], Any],
        main_window_factory: Callable[..., Any] | None = None,
        main_window_factory_resolver: Callable[[UIVersion], Callable[..., Any]] | None = None,
        api_client_factory: Callable[[str, Any], Any],
        icon_factory: Callable[[], Any],
        runtime_controller_factory: Callable[..., Any] | None = None,
        appearance_settings: Any | None = None,
        ui_version: UIVersion = DEFAULT_UI_VERSION,
        startup_error_presenter: Callable[[str], None] | None = None,
        restart_handoff: ConsoleRestartHandoff | None = None,
    ) -> None:
        self.application = application_factory([sys.argv[0]])
        # Initialize localization before constructing the shared runtime or either view.
        # Keep this import local so importing the CLI entry point does not require Qt.
        from ..i18n import initialize_language, record_language_startup

        resolved_language = initialize_language(appearance_settings)
        self.ui_version = ui_version
        record_language_startup(appearance_settings, resolved_language, ui_version)
        self.application.setStyle("Fusion")
        self.application.setWindowIcon(icon_factory())
        self.api_client = api_client_factory(config.base_url, self.application)
        self.main_window: Any | None = None
        self.runtime_controller: Any | None = None
        try:
            selected_factory = main_window_factory
            if selected_factory is None and main_window_factory_resolver is not None:
                selected_factory = main_window_factory_resolver(ui_version)
            if selected_factory is None:
                raise RuntimeError("Console view factory is unavailable")
            runtime_factory = runtime_controller_factory or _default_runtime_controller_factory
            self.runtime_controller = runtime_factory(
                config,
                self.api_client,
                parent=self.application,
            )
            if restart_handoff is not None:
                restore_handoff = getattr(
                    self.runtime_controller,
                    "restore_console_restart_handoff",
                    None,
                )
                if callable(restore_handoff):
                    restore_handoff(restart_handoff)
            self.main_window = selected_factory(
                config,
                api_client=self.api_client,
                runtime_controller=self.runtime_controller,
                appearance_settings=appearance_settings,
                ui_version=ui_version,
                enable_external_thread_monitor=False,
            )
            self.runtime_controller = getattr(
                self.main_window, "_runtime_controller", self.runtime_controller
            )
            self.main_window.show()
        except Exception as exc:
            if ui_version != "v2":
                raise
            message = _v2_startup_error_message(exc)
            if startup_error_presenter is not None:
                try:
                    startup_error_presenter(message)
                except Exception:
                    pass
            raise ConsoleStartupError(message) from exc

    def run(self) -> int:
        previous_sigint = signal.getsignal(signal.SIGINT)
        main_window = self.main_window
        if main_window is None:
            raise RuntimeError("Console view was not initialized")
        signal.signal(signal.SIGINT, lambda *_args: main_window.request_sigint())
        try:
            return int(self.application.exec())
        finally:
            signal.signal(signal.SIGINT, previous_sigint)


def _default_runtime_controller_factory(
    config: ConsoleConfig,
    api_client: Any,
    *,
    parent: Any,
) -> Any:
    from .runtime import RuntimeController

    return RuntimeController(config, api_client, parent=parent)


def _v2_startup_error_message(error: Exception) -> str:
    detail = str(error).strip() or type(error).__name__
    return (
        f"V2 Console could not start: {detail}\n"
        "Restart CodexBridge Console with --ui-version v1 to recover."
    )
