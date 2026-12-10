from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from codex_bridge.console import runtime_launcher as launcher_module
from codex_bridge.console.runtime_launcher import BridgeRuntimeLauncher
from codex_bridge.workflows.process_identity import get_process_identity


@pytest.mark.skipif(os.name != "nt", reason="requires Windows detached process semantics")
def test_popen_launcher_returns_identity_and_child_outlives_console_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stdout_path = tmp_path / "bridge-runtime-stdout.log"
    stderr_path = tmp_path / "bridge-runtime-stderr.log"
    marker_path = tmp_path / "child.json"
    monkeypatch.setattr(launcher_module, "bridge_runtime_stdout_log_path", lambda: stdout_path)
    monkeypatch.setattr(launcher_module, "bridge_runtime_stderr_log_path", lambda: stderr_path)
    observed_kwargs: dict[str, object] = {}

    def spawn(command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        observed_kwargs.update(kwargs)
        return subprocess.Popen(command, **kwargs)

    child_code = "\n".join(
        (
            "import json, os, sys, time",
            "print('launcher-child-stdout', flush=True)",
            "print('launcher-child-stderr', file=sys.stderr, flush=True)",
            "with open(os.environ['R5B1_CHILD_MARKER'], 'w', encoding='utf-8') as marker:",
            "    token_present = bool(os.getenv('CODEX_BRIDGE_CONTROL_TOKEN'))",
            "    json.dump({'pid': os.getpid(), 'token_present': token_present}, marker)",
            "time.sleep(1.0)",
        )
    )
    launcher = BridgeRuntimeLauncher(
        process_factory=spawn,
        environment_factory=lambda: {"R5B1_CHILD_MARKER": str(marker_path)},
        command_factory=lambda: [
            getattr(sys, "_base_executable", sys.executable),
            "-c",
            child_code,
        ],
    )
    child: subprocess.Popen[bytes] | None = None
    try:
        result = launcher.launch(
            codex_executable="unused-in-test",
            ui_port=8001,
            control_token="unit-test-only-token",
        )
        child = launcher._process

        assert result.started
        assert result.pid is not None
        assert isinstance(child, subprocess.Popen)
        assert child.pid == result.pid
        assert observed_kwargs["shell"] is False
        assert observed_kwargs["close_fds"] is True
        assert observed_kwargs["stdin"] == subprocess.DEVNULL
        assert observed_kwargs["stdout"].name == str(stdout_path)
        assert observed_kwargs["stderr"].name == str(stderr_path)
        assert observed_kwargs["stdout"].closed
        assert observed_kwargs["stderr"].closed
        creationflags = int(observed_kwargs.get("creationflags", 0))
        assert creationflags & subprocess.DETACHED_PROCESS
        assert creationflags & subprocess.CREATE_NEW_PROCESS_GROUP

        deadline = time.monotonic() + 3.0
        while not marker_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        assert marker == {"pid": result.pid, "token_present": True}
        identity = get_process_identity(result.pid, include_image_path=True)
        assert identity is not None
        assert identity["active"] is True
        assert isinstance(identity["creation_time_100ns"], int)
        assert isinstance(identity["image_path"], str)

        launcher.close()

        identity_after_close = get_process_identity(result.pid, include_image_path=True)
        assert identity_after_close is not None
        assert identity_after_close["creation_time_100ns"] == identity["creation_time_100ns"]
        assert identity_after_close["active"] is True
        assert child.poll() is None

        child.wait(timeout=3.0)
        assert child.returncode == 0
        assert "launcher-child-stdout" in stdout_path.read_text(encoding="utf-8")
        assert "launcher-child-stderr" in stderr_path.read_text(encoding="utf-8")
    finally:
        launcher.close()
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait(timeout=3.0)
