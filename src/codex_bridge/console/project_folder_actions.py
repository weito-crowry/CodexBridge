from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QProcess, QUrl
from PySide6.QtGui import QDesktopServices

from .i18n import tr


def open_project_folder_location(folder: str) -> bool:
    try:
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(folder)))
    except Exception:
        return False


def open_project_terminal_location(folder: str) -> bool:
    if sys.platform == "win32":
        commands: tuple[tuple[str, list[str]], ...] = (
            ("wt.exe", ["-d", folder]),
            ("cmd.exe", []),
        )
    elif sys.platform == "darwin":
        commands = (("open", ["-a", "Terminal"]),)
    else:
        commands = (("x-terminal-emulator", []),)
    for program, arguments in commands:
        try:
            result = QProcess.startDetached(program, arguments, folder)
        except Exception:
            continue
        started = bool(result[0]) if isinstance(result, tuple) and result else bool(result)
        if started:
            return True
    return False


@dataclass(frozen=True)
class ProjectFolderActionsPorts:
    validate_folder: Callable[[str], str | None]
    new_thread_for_folder: Callable[[str], None]
    open_folder: Callable[[str], bool]
    open_terminal: Callable[[str], bool]
    report_status: Callable[[str], None]


class ProjectFolderActionsController:
    """Route project folder actions through narrow Console connection ports."""

    def __init__(self, ports: ProjectFolderActionsPorts) -> None:
        self._ports = ports

    def validated_project_folder(self, cwd: str) -> str | None:
        folder = self._ports.validate_folder(cwd)
        if folder is None:
            self._ports.report_status(tr("Project folder is no longer available"))
        return folder

    def new_thread_for_folder(self, cwd: str) -> None:
        folder = self.validated_project_folder(cwd)
        if folder is not None:
            self._ports.new_thread_for_folder(folder)

    def open_project_folder(self, cwd: str) -> None:
        folder = self.validated_project_folder(cwd)
        if folder is not None and not self._ports.open_folder(folder):
            self._ports.report_status(tr("Could not open project folder in Explorer"))

    def open_project_terminal(self, cwd: str) -> None:
        folder = self.validated_project_folder(cwd)
        if folder is not None and not self._ports.open_terminal(folder):
            self._ports.report_status(tr("Could not open a terminal in the project folder"))
