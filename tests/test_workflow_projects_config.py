from __future__ import annotations

from pathlib import Path

import pytest

from codex_bridge.config import BridgeConfig
from codex_bridge.config_file import ConfigFileError, load_user_config


def test_hierarchical_projects_load_arbitrary_named_workspaces(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[bridge]
allowed_roots = ["C:\\\\work"]

[projects."research / stable"]
name = "Research"

[projects."research / stable".workspaces."main source"]
name = "Main source"
path = "C:\\\\work\\\\source\\\\..\\\\main"

[projects."research / stable".workspaces.validation]
name = "Validation"
path = "C:\\\\work\\\\validation"

[projects."research / stable".workspaces.experiments]
name = "Experiments"
path = "C:\\\\work\\\\experiments"
""",
        encoding="utf-8",
    )

    loaded = load_user_config(environ={}, path=config_path)
    config = BridgeConfig.from_sources(environ={}, config_data=loaded)

    assert config.allowed_roots == (r"C:\work",)
    assert len(config.projects) == 1
    project = config.projects[0]
    assert project.id == "research / stable"
    assert project.name == "Research"
    assert [workspace.id for workspace in project.workspaces] == [
        "main source",
        "validation",
        "experiments",
    ]
    assert project.workspaces[0].path == "C:\\work\\main"


@pytest.mark.parametrize(
    ("project_body", "message"),
    [
        (
            'name = "  "\n[projects.demo.workspaces.src]\nname = "Source"\npath = "C:\\\\src"',
            "name",
        ),
        (
            'name = "Demo"\n[projects.demo.workspaces.src]\nname = "Source"\npath = "relative"',
            "absolute",
        ),
        ('name = "Demo"\nworkspaces = []', "workspaces"),
    ],
)
def test_invalid_project_workspace_configuration_is_rejected(
    tmp_path: Path, project_body: str, message: str
) -> None:
    config_path = tmp_path / "invalid.toml"
    config_path.write_text(f"[projects.demo]\n{project_body}\n", encoding="utf-8")

    with pytest.raises(ConfigFileError, match=message):
        load_user_config(environ={}, path=config_path)


def test_existing_configuration_without_projects_remains_valid() -> None:
    config = BridgeConfig.from_sources(environ={}, config_data={})

    assert config.projects == ()
