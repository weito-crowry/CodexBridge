from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .i18n import tr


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
