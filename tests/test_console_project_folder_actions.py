from __future__ import annotations

from types import SimpleNamespace

import codex_bridge.console.project_folder_actions as project_folder_actions
from codex_bridge.console.project_folder_actions import (
    ProjectFolderActionsController,
    ProjectFolderActionsPorts,
)


def test_open_project_folder_location_uses_the_native_local_url(
    monkeypatch,
) -> None:
    opened = []
    monkeypatch.setattr(
        project_folder_actions,
        "QDesktopServices",
        SimpleNamespace(openUrl=lambda url: opened.append(url.toLocalFile()) or True),
    )

    assert project_folder_actions.open_project_folder_location("C:/projects/example")
    assert opened == ["C:/projects/example"]


def test_open_project_terminal_location_uses_windows_terminal_then_cmd(monkeypatch) -> None:
    calls = []

    def start_detached(program, arguments, folder):
        calls.append((program, arguments, folder))
        return (len(calls) == 2, "")

    monkeypatch.setattr(project_folder_actions.sys, "platform", "win32")
    monkeypatch.setattr(
        project_folder_actions, "QProcess", SimpleNamespace(startDetached=start_detached)
    )

    assert project_folder_actions.open_project_terminal_location("C:/projects/example")
    assert calls == [
        ("wt.exe", ["-d", "C:/projects/example"], "C:/projects/example"),
        ("cmd.exe", [], "C:/projects/example"),
    ]


def test_project_folder_actions_use_independent_validation_and_operation_ports() -> None:
    statuses: list[str] = []
    drafts: list[str] = []
    opened: list[str] = []
    terminals: list[str] = []
    ports = ProjectFolderActionsPorts(
        validate_folder=lambda _cwd: "C:/projects/example",
        new_thread_for_folder=drafts.append,
        open_folder=lambda folder: opened.append(folder) or False,
        open_terminal=lambda folder: terminals.append(folder) or False,
        report_status=statuses.append,
    )
    controller = ProjectFolderActionsController(ports)

    assert controller.validated_project_folder("requested") == "C:/projects/example"
    controller.new_thread_for_folder("requested")
    controller.open_project_folder("requested")
    controller.open_project_terminal("requested")

    assert drafts == ["C:/projects/example"]
    assert opened == ["C:/projects/example"]
    assert terminals == ["C:/projects/example"]
    assert statuses == [
        "Could not open project folder in Explorer",
        "Could not open a terminal in the project folder",
    ]


def test_unavailable_project_folder_reports_once_and_starts_no_operation() -> None:
    statuses: list[str] = []
    calls: list[str] = []
    ports = ProjectFolderActionsPorts(
        validate_folder=lambda _cwd: None,
        new_thread_for_folder=lambda _folder: calls.append("draft"),
        open_folder=lambda _folder: calls.append("explorer") or True,
        open_terminal=lambda _folder: calls.append("terminal") or True,
        report_status=statuses.append,
    )
    controller = ProjectFolderActionsController(ports)

    controller.new_thread_for_folder("removed")
    controller.open_project_folder("removed")
    controller.open_project_terminal("removed")

    assert calls == []
    assert statuses == ["Project folder is no longer available"] * 3
