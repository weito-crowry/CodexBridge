from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_readme_documents_console_launch_and_boundaries() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    for text in (
        "uv sync --extra dev --extra console",
        "uv run codex-bridge",
        "uv run codex-bridge-console",
        "read-only",
        "127.0.0.1",
        "is not a tunnel target.",
    ):
        assert text in readme


def test_readme_documents_full_access_and_keeps_cwd_boundary() -> None:
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    for text in (
        'sandbox_mode="inherit"',
        'sandbox_mode="danger-full-access"',
        "The default is `inherit`",
        "does not disable or change the Codex approval policy",
        "configured `allowed_roots` check remains in force",
    ):
        assert text in readme


def test_readme_documents_console_approval_and_external_bridge_limits() -> None:
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    for text in (
        "Review and resolve pending approvals",
        "same approval handling as the `codex_approval` MCP tool",
        "without the Console-owned control token",
        "resolve those requests through an MCP client instead",
    ):
        assert text in readme


def test_readme_does_not_restore_historical_phase_labels() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for phase_label in ("Phase 3", "Phase 4A", "Phase 4B", "Phase 4C"):
        assert phase_label not in readme


def test_console_source_does_not_mutate_codex_threads_or_own_external_processes() -> None:
    source_paths = [
        ROOT / "src" / "codex_bridge" / "console_entry.py",
        *sorted((ROOT / "src" / "codex_bridge" / "console").glob("*.py")),
    ]
    source_by_path = {path: path.read_text(encoding="utf-8") for path in source_paths}
    source = "\n".join(source_by_path.values())
    api_client_path = ROOT / "src" / "codex_bridge" / "console" / "api_client.py"
    api_client_source = source_by_path[api_client_path]
    other_source = "\n".join(
        content for path, content in source_by_path.items() if path != api_client_path
    )

    for forbidden in (
        r"\bDELETE\b",
        "thread/resume",
        "turn/start",
        "turn/steer",
        "turn/interrupt",
    ):
        assert re.search(forbidden, source) is None
    assert re.search(r"\bPUT\b", other_source) is None
    assert '"PUT"' in api_client_source
    assert '"/ui-api/control/workflow-definitions/{safe_id}"' in api_client_source
    assert "update_control_workflow_definition" in api_client_source

    launcher_source = (ROOT / "src" / "codex_bridge" / "console" / "runtime_launcher.py").read_text(
        encoding="utf-8"
    )
    for forbidden in ("terminate(", "kill(", "waitFor", "stop("):
        assert forbidden not in launcher_source
