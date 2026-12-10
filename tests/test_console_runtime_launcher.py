from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

from codex_bridge.console import runtime_launcher as launcher_module
from codex_bridge.console.runtime_launcher import BridgeRuntimeLauncher
from codex_bridge.runtime_mode import INTERNAL_RUNTIME_FLAG


class FakeProcess:
    def __init__(self, pid: int = 4321) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.terminate_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminate_calls += 1
        self.returncode = 1


class FakeProcessFactory:
    def __init__(self, process: FakeProcess | None = None) -> None:
        self.process = process or FakeProcess()
        self.command: list[str] | None = None
        self.kwargs: dict[str, Any] | None = None

    def __call__(self, command: list[str], **kwargs: Any) -> FakeProcess:
        self.command = command
        self.kwargs = kwargs
        return self.process


def _launcher(
    process: FakeProcess | None = None,
    *,
    environment: dict[str, str] | None = None,
) -> tuple[BridgeRuntimeLauncher, FakeProcessFactory]:
    factory = FakeProcessFactory(process)
    return (
        BridgeRuntimeLauncher(
            process_factory=factory,
            environment_factory=lambda: dict(environment or {}),
        ),
        factory,
    )


def test_launcher_uses_python_module_and_only_authorized_environment_overrides() -> None:
    environment = {
        "CODEX_BRIDGE_ALLOWED_ROOTS": "C:/allowed",
        "CODEX_BRIDGE_PORT": "8123",
        "CODEX_BRIDGE_UI_PORT": "old",
    }
    launcher, factory = _launcher(environment=environment)

    token = "A" * 32
    result = launcher.launch(
        codex_executable="C:/Codex/codex.exe",
        ui_port=8456,
        control_token=token,
    )

    assert result.started
    assert result.pid == 4321
    assert factory.command == [sys.executable, "-m", "codex_bridge"]
    assert factory.kwargs is not None
    assert factory.kwargs["env"] == {
        "CODEX_BRIDGE_ALLOWED_ROOTS": "C:/allowed",
        "CODEX_BRIDGE_PORT": "8123",
        "CODEX_BRIDGE_UI_PORT": "8456",
        "CODEX_BRIDGE_CODEX_EXECUTABLE": "C:/Codex/codex.exe",
        "CODEX_BRIDGE_CONTROL_TOKEN": token,
    }
    assert token not in " ".join(factory.command)
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in factory.kwargs["env"]
    assert factory.kwargs["shell"] is False
    assert factory.kwargs["close_fds"] is True
    assert factory.kwargs["stdin"] == subprocess.DEVNULL


def test_managed_config_child_loads_toml_without_environment_overrides() -> None:
    environment = {
        "CODEX_BRIDGE_CONFIG": "C:/old/config.toml",
        "CODEX_BRIDGE_HOST": "0.0.0.0",
        "CODEX_BRIDGE_PORT": "9000",
        "CODEX_BRIDGE_ALLOWED_ROOTS": "C:/old-root",
        "CODEX_BRIDGE_UI_PORT": "9001",
        "CODEX_BRIDGE_GITHUB_PAT": "keep-secret-environment-value",
    }
    launcher, factory = _launcher(environment=environment)

    launcher.launch(
        codex_executable="C:/Codex/codex.exe",
        ui_port=8456,
        control_token="A" * 32,
        allowed_roots=("C:/repo",),
        managed_config_path="C:/repo/config.toml",
    )

    assert factory.kwargs is not None
    child_environment = factory.kwargs["env"]
    assert child_environment["CODEX_BRIDGE_CONFIG"] == "C:/repo/config.toml"
    assert child_environment["CODEX_BRIDGE_GITHUB_PAT"] == "keep-secret-environment-value"
    assert child_environment["CODEX_BRIDGE_CONTROL_TOKEN"] == "A" * 32
    assert not any(
        key in child_environment
        for key in (
            "CODEX_BRIDGE_HOST",
            "CODEX_BRIDGE_PORT",
            "CODEX_BRIDGE_ALLOWED_ROOTS",
            "CODEX_BRIDGE_UI_PORT",
            "CODEX_BRIDGE_CODEX_EXECUTABLE",
        )
    )


def test_frozen_launcher_uses_internal_runtime_mode_and_reset_environment(monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    launcher, factory = _launcher(environment={"CODEX_BRIDGE_PORT": "8123"})
    token = "B" * 32

    result = launcher.launch(
        codex_executable="C:/Codex/codex.exe",
        ui_port=8456,
        control_token=token,
    )

    assert result.started
    assert factory.command == [sys.executable, INTERNAL_RUNTIME_FLAG]
    assert factory.kwargs is not None
    child_environment = factory.kwargs["env"]
    assert child_environment["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert child_environment["CODEX_BRIDGE_PORT"] == "8123"
    assert child_environment["CODEX_BRIDGE_CONTROL_TOKEN"] == token
    assert token not in " ".join(factory.command or [])


def test_launcher_returns_pid_from_spawned_subprocess() -> None:
    launcher, factory = _launcher(FakeProcess(9876))

    result = launcher.launch(codex_executable="codex", ui_port=8001, control_token="A" * 32)

    assert result.started
    assert result.pid == 9876
    assert factory.command == [sys.executable, "-m", "codex_bridge"]


def test_launcher_propagates_explicit_allowed_roots_to_child() -> None:
    launcher, factory = _launcher()

    result = launcher.launch(
        codex_executable="codex.exe",
        ui_port=8001,
        control_token="A" * 32,
        allowed_roots=(r"C:\repo", r"D:\work"),
    )

    assert result.started
    assert factory.kwargs is not None
    assert factory.kwargs["env"]["CODEX_BRIDGE_ALLOWED_ROOTS"] == (
        r"C:\repo" + os.pathsep + r"D:\work"
    )


def test_launcher_close_does_not_terminate_detached_process() -> None:
    launcher, factory = _launcher()
    launcher.launch(codex_executable="codex", ui_port=8001, control_token="A" * 32)

    launcher.close()

    assert factory.process.terminate_calls == 0
    assert factory.process.poll() is None


def test_launcher_redirects_stdout_and_stderr_to_append_files(tmp_path, monkeypatch) -> None:
    stdout_path = tmp_path / "bridge-runtime-stdout.log"
    stderr_path = tmp_path / "bridge-runtime-stderr.log"
    stdout_path.write_text("existing stdout\n", encoding="utf-8")
    stderr_path.write_text("existing stderr\n", encoding="utf-8")
    monkeypatch.setattr(launcher_module, "bridge_runtime_stdout_log_path", lambda: stdout_path)
    monkeypatch.setattr(launcher_module, "bridge_runtime_stderr_log_path", lambda: stderr_path)
    launcher, factory = _launcher()

    result = launcher.launch(codex_executable="codex", ui_port=8001, control_token="A" * 32)

    assert result.started
    assert factory.kwargs is not None
    stdout = factory.kwargs["stdout"]
    stderr = factory.kwargs["stderr"]
    assert stdout.name == str(stdout_path)
    assert stderr.name == str(stderr_path)
    assert stdout.mode == "ab"
    assert stderr.mode == "ab"
    assert stdout.closed and stderr.closed
    assert stdout_path.read_text(encoding="utf-8") == "existing stdout\n"
    assert stderr_path.read_text(encoding="utf-8") == "existing stderr\n"


def test_launcher_rotates_oversized_runtime_logs_to_one_backup(tmp_path, monkeypatch) -> None:
    stdout_path = tmp_path / "bridge-runtime-stdout.log"
    stderr_path = tmp_path / "bridge-runtime-stderr.log"
    oversized = b"x" * (2 * 1024 * 1024 + 1)
    stdout_path.write_bytes(oversized)
    stdout_path.with_name(f"{stdout_path.name}.1").write_text("old backup", encoding="utf-8")
    monkeypatch.setattr(launcher_module, "bridge_runtime_stdout_log_path", lambda: stdout_path)
    monkeypatch.setattr(launcher_module, "bridge_runtime_stderr_log_path", lambda: stderr_path)
    launcher, _factory = _launcher()

    result = launcher.launch(codex_executable="codex", ui_port=8001, control_token="A" * 32)

    assert result.started
    assert stdout_path.exists()
    assert stdout_path.stat().st_size == 0
    assert stdout_path.with_name(f"{stdout_path.name}.1").read_bytes() == oversized
    assert len(list(tmp_path.glob("bridge-runtime-stdout.log.*"))) == 1


def test_log_redirect_preparation_failure_does_not_block_detached_launch(
    tmp_path, monkeypatch
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        launcher_module,
        "bridge_runtime_stdout_log_path",
        lambda: blocker / "bridge-runtime-stdout.log",
    )
    monkeypatch.setattr(
        launcher_module,
        "bridge_runtime_stderr_log_path",
        lambda: blocker / "bridge-runtime-stderr.log",
    )
    launcher, factory = _launcher()

    result = launcher.launch(codex_executable="codex", ui_port=8001, control_token="A" * 32)

    assert result.started
    assert factory.command == [sys.executable, "-m", "codex_bridge"]
    assert factory.kwargs is not None
    assert factory.kwargs["stdout"] is None
    assert factory.kwargs["stderr"] is None


def test_log_redirect_open_failure_does_not_block_detached_launch(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        launcher_module,
        "bridge_runtime_stdout_log_path",
        lambda: tmp_path / "bridge-runtime-stdout.log",
    )
    monkeypatch.setattr(
        launcher_module,
        "bridge_runtime_stderr_log_path",
        lambda: tmp_path / "bridge-runtime-stderr.log",
    )
    launcher, factory = _launcher()
    monkeypatch.setattr(launcher_module, "_open_runtime_log", lambda *_args: None)

    result = launcher.launch(codex_executable="codex", ui_port=8001, control_token="A" * 32)

    assert result.started
    assert factory.kwargs is not None
    assert factory.kwargs["stdout"] is None
    assert factory.kwargs["stderr"] is None
