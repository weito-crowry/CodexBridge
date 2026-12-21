from __future__ import annotations

import argparse
import ctypes
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO, cast

from .console.common import ConsoleApplication
from .console.common.application import ConsoleStartupError
from .console.common.ui_version import (
    DEFAULT_UI_VERSION,
    UI_VERSION_SETTINGS_KEY,
    UIVersion,
    resolve_ui_version,
)
from .console.config import ConsoleConfig, ConsoleConfigurationError
from .console.console_restart import ConsoleRestartHandoff, wait_for_restart_parent_exit
from .runtime_mode import INTERNAL_RUNTIME_FLAG, WORKFLOW_WORKER_FLAG

_MISSING_EXTRA_MESSAGE = (
    "CodexBridge Console requires the 'console' extra.\nInstall with: uv sync --extra console"
)
_ICON_PATH = Path(__file__).resolve().parent / "assets" / "codexbridge_icon_256.ico"
_APP_USER_MODEL_ID = "CodexBridge.Console"


class ConsoleDependencyError(RuntimeError):
    """Raised when the optional GUI dependency is not installed."""


class _NullTextStream:
    encoding = "utf-8"
    errors = "strict"
    line_buffering = True

    def write(self, value: str) -> int:
        return len(value)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None

    def writable(self) -> bool:
        return True


def _runtime_stdio_log_paths() -> tuple[Path, Path]:
    from .observability import bridge_runtime_stderr_log_path, bridge_runtime_stdout_log_path

    return bridge_runtime_stdout_log_path(), bridge_runtime_stderr_log_path()


def _prepare_internal_runtime_stdio() -> None:
    if sys.stdout is not None and sys.stderr is not None:
        return

    stdout_path: Path | None
    stderr_path: Path | None
    try:
        stdout_path, stderr_path = _runtime_stdio_log_paths()
    except Exception:
        stdout_path = None
        stderr_path = None

    for stream_name, path in (("stdout", stdout_path), ("stderr", stderr_path)):
        if getattr(sys, stream_name) is not None:
            continue
        stream: TextIO
        try:
            if path is None:
                raise OSError("runtime log path unavailable")
            path.parent.mkdir(parents=True, exist_ok=True)
            stream = path.open("a", encoding="utf-8", buffering=1)
        except Exception:
            stream = cast(TextIO, _NullTextStream())
        setattr(sys, stream_name, stream)


def _run_internal_bridge_runtime() -> int:
    from .__main__ import main as bridge_main

    return int(bridge_main([]))


def _run_workflow_worker(arguments: list[str]) -> int:
    from .workflows.worker_entry import main as worker_main

    return int(worker_main(arguments))


def _load_main_window_factory(ui_version: UIVersion) -> Callable[..., Any]:
    def create_main_window(*args: Any, **kwargs: Any) -> Any:
        selected_window: type[Any]
        if ui_version == "v2":
            from .console.v2.main_window import MainWindow as V2MainWindow

            selected_window = V2MainWindow
        else:
            from .console.main_window import MainWindow as V1MainWindow

            selected_window = V1MainWindow
        return selected_window(*args, **kwargs)

    return create_main_window


def _load_gui(
    ui_version: UIVersion = DEFAULT_UI_VERSION,
) -> tuple[type[Any], Callable[..., Any]]:
    try:
        from PySide6.QtWidgets import QApplication
    except ModuleNotFoundError as exc:
        if exc.name == "PySide6" or (exc.name and exc.name.startswith("PySide6.")):
            raise ConsoleDependencyError(_MISSING_EXTRA_MESSAGE) from None
        raise
    return QApplication, _load_main_window_factory(ui_version)


def _load_ui_settings() -> Any:
    try:
        from PySide6.QtCore import QSettings
    except ModuleNotFoundError as exc:
        if exc.name == "PySide6" or (exc.name and exc.name.startswith("PySide6.")):
            raise ConsoleDependencyError(_MISSING_EXTRA_MESSAGE) from None
        raise
    return QSettings("CodexBridge", "Console")


def _load_api_client_factory() -> Callable[[str, Any], Any]:
    from .console.api_client import ApiClient
    from .observability import get_observer

    def factory(base_url: str, parent: Any) -> ApiClient:
        return ApiClient(base_url, parent, observer=get_observer())

    return factory


def _load_console_observer() -> Any:
    from .observability import get_observer

    return get_observer()


def _load_runtime_controller_factory() -> Callable[..., Any]:
    from .console.common.runtime import RuntimeController

    return RuntimeController


def _load_application_icon() -> Any:
    from PySide6.QtGui import QIcon

    return QIcon(str(_ICON_PATH))


def _show_v2_startup_error(message: str) -> None:
    if sys.stderr is not None:
        return
    from PySide6.QtWidgets import QMessageBox

    QMessageBox.critical(None, "CodexBridge Console", message)


def _set_windows_app_user_model_id() -> None:
    if sys.platform != "win32":
        return
    try:
        windll = ctypes.windll
        shell32 = windll.shell32
        set_app_id = shell32.SetCurrentProcessExplicitAppUserModelID
        if callable(set_app_id):
            set_app_id(_APP_USER_MODEL_ID)
    except (AttributeError, OSError):
        return


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codex-bridge-console")
    parser.add_argument("--ui-port", type=str, default=None)
    parser.add_argument("--allowed-root", action="append", default=None)
    parser.add_argument("--codex-executable", default=None)
    parser.add_argument("--tunnel-executable", default=None)
    parser.add_argument("--tunnel-profile", default=None)
    parser.add_argument("--ui-version", choices=("v1", "v2"), default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == WORKFLOW_WORKER_FLAG:
        return _run_workflow_worker(arguments[1:])
    if arguments == [INTERNAL_RUNTIME_FLAG]:
        _prepare_internal_runtime_stdio()
        return _run_internal_bridge_runtime()

    args = _parser().parse_args(arguments)
    try:
        restart_handoff = ConsoleRestartHandoff.from_environment(os.environ)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if restart_handoff is not None:
        wait_for_restart_parent_exit(restart_handoff)
    try:
        explicit_port = None if args.ui_port is None else args.ui_port
        config = ConsoleConfig.from_sources(
            explicit_port=explicit_port,
            explicit_allowed_roots=(
                None if args.allowed_root is None else tuple(args.allowed_root)
            ),
            explicit_codex_executable=args.codex_executable,
            explicit_tunnel_executable=args.tunnel_executable,
            explicit_tunnel_profile=args.tunnel_profile,
        )
        settings = _load_ui_settings()
        ui_version = resolve_ui_version(
            args.ui_version,
            settings.value(UI_VERSION_SETTINGS_KEY, None),
        )
        QApplication, MainWindow = _load_gui(ui_version)
        api_client_factory = _load_api_client_factory()
        runtime_controller_factory = _load_runtime_controller_factory()
    except (ConsoleConfigurationError, ConsoleDependencyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    _set_windows_app_user_model_id()
    from .console.i18n import use_language_observer

    with use_language_observer(_load_console_observer()):
        try:
            application = ConsoleApplication(
                config,
                application_factory=QApplication,
                main_window_factory=MainWindow,
                api_client_factory=api_client_factory,
                icon_factory=_load_application_icon,
                runtime_controller_factory=runtime_controller_factory,
                appearance_settings=settings,
                ui_version=ui_version,
                startup_error_presenter=_show_v2_startup_error,
                restart_handoff=restart_handoff,
            )
            return application.run()
        except ConsoleStartupError as exc:
            if sys.stderr is not None:
                print(str(exc), file=sys.stderr)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
