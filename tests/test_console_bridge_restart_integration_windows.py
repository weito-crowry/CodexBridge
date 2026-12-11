from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from codex_bridge import observability as console_observability
from codex_bridge.console.api_client import ApiClient
from codex_bridge.console.bridge_process_recovery import (
    ListenerState,
    ManagedBridgeIdentity,
    ProcessState,
    observe_endpoint_listeners,
    observe_managed_listener_child,
    observe_managed_process,
)
from codex_bridge.console.codex_resolver import CodexResolution
from codex_bridge.console.config import ConsoleConfig
from codex_bridge.console.main_window import MainWindow
from codex_bridge.console.runtime_launcher import BridgeRuntimeLauncher
from codex_bridge.observability import ObservabilityLogger, bridge_runtime_stderr_log_path
from codex_bridge.workflows.process_identity import (
    get_process_identity,
    terminate_process_if_identity,
)
from tests.console_main_window_test_support import (
    FakeCodexProbe,
    FakeCodexUpdateProbe,
    StableTunnel,
    _application,
)


def _new_short_root() -> Path:
    drive = os.environ.get("SystemDrive", "C:")
    short_parent = Path(drive) / "t"
    try:
        short_parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        short_parent = Path(tempfile.gettempdir())
    return Path(tempfile.mkdtemp(prefix="b3-", dir=short_parent))


def _available_loopback_port(excluded: set[int]) -> int:
    for _ in range(8):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port not in excluded and port not in {18000, 18001}:
            return port
    raise RuntimeError("could not reserve distinct ephemeral loopback ports")


def _pump_until(
    application: Any,
    predicate: Any,
    *,
    timeout_seconds: float,
    observe: Any | None = None,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        application.processEvents()
        if observe is not None:
            observe()
        if predicate():
            return
        time.sleep(0.01)
    application.processEvents()
    if observe is not None:
        observe()
    assert predicate(), "timed out waiting for isolated Console/Bridge state"


def _raw_listener_observations(identity: ManagedBridgeIdentity):
    return observe_endpoint_listeners(identity.runtime_config.endpoints, managed_pid=None)


def _owned_listener_observations(identity: ManagedBridgeIdentity):
    raw = _raw_listener_observations(identity)
    if any(item.state is ListenerState.UNKNOWN for item in raw):
        return raw, None
    owner_pids = {pid for item in raw for pid in item.owner_pids}
    managed_pids = {identity.pid}
    child_target = None
    child_pids = owner_pids - {identity.pid}
    if child_pids:
        child_target = observe_managed_listener_child(identity, raw)
        if child_target is None or child_pids != {child_target.pid}:
            return raw, None
        managed_pids.add(child_target.pid)
    observed = observe_endpoint_listeners(
        identity.runtime_config.endpoints,
        managed_pid=identity.pid,
        managed_pids=managed_pids,
    )
    return observed, child_target


def _process_is_gone(process_id: int, creation_time_100ns: int) -> bool:
    actual = get_process_identity(process_id, include_image_path=False)
    if actual is None:
        return True
    if actual.get("creation_time_100ns") != creation_time_100ns:
        return True
    return actual.get("active") is False


async def _native_mcp_probe(mcp_port: int, repo_path: Path) -> dict[str, object]:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with streamable_http_client(f"http://127.0.0.1:{mcp_port}/mcp") as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            tools = await session.list_tools()
            assert "git_status" in {tool.name for tool in tools.tools}
            result = await session.call_tool("git_status", {"repo_path": str(repo_path)})
            assert result.is_error is not True
            return {
                "server_name": initialized.server_info.name,
                "tool_count": len(tools.tools),
                "git_status_ok": True,
            }


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    records: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _workflow_shutdown_stages(path: Path, process_id: int) -> list[dict[str, object]]:
    stages: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        marker = "workflow.manager.shutdown.stage "
        marker_index = line.find(marker)
        if marker_index < 0:
            continue
        fields = dict(re.findall(r"([a-z_]+)=([^\s]+)", line[marker_index + len(marker) :]))
        if fields.get("process_id") != str(process_id):
            continue
        stage: dict[str, object] = {
            "state": fields.get("state"),
            "duration": float(fields["duration"]),
            "budget_seconds": float(fields["budget_seconds"]),
            "complete": fields.get("complete") == "True",
            "timed_out": fields.get("timed_out") == "True",
        }
        for field in ("run_count", "owned_turn_count", "worker_count"):
            if field in fields:
                stage[field] = int(fields[field])
        for field in ("ownership_scan_skipped", "cleanup_complete"):
            if field in fields:
                stage[field] = fields[field] == "True"
        if "scan_status" in fields:
            stage["scan_status"] = fields["scan_status"]
        if "thread_alive" in fields:
            stage["thread_alive"] = fields["thread_alive"] == "True"
        stages.append(stage)
    return stages


def _apply_isolated_environment(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    paths = {
        "APPDATA": root / "appdata",
        "LOCALAPPDATA": root / "localappdata",
        "CODEX_HOME": root / "codex-home",
        "USERPROFILE": root / "profile",
        "HOME": root / "profile",
        "XDG_CACHE_HOME": root / "cache",
        "PYTHONPYCACHEPREFIX": root / "pycache",
    }
    for name, path in paths.items():
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("TEMP", str(root))
    monkeypatch.setenv("TMP", str(root))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    for name in (
        "CODEX_BRIDGE_GITHUB_PAT",
        "CODEX_BRIDGE_MCP_TOKEN",
        "CODEX_BRIDGE_CPP_MCP_TOKEN",
        "CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN",
        "CODEX_BRIDGE_CONTROL_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)


def _safe_terminate_bridge(
    process: subprocess.Popen[bytes], identity: ManagedBridgeIdentity
) -> None:
    if process.poll() is not None or identity.creation_time_100ns is None:
        return
    actual = get_process_identity(identity.pid, include_image_path=True)
    if (
        actual is None
        or actual.get("active") is not True
        or actual.get("creation_time_100ns") != identity.creation_time_100ns
        or (identity.image_path is not None and actual.get("image_path") != identity.image_path)
    ):
        return
    terminate_process_if_identity(
        identity.pid,
        expected_creation_time_100ns=identity.creation_time_100ns,
        expected_image_path=identity.image_path,
    )
    process.wait(timeout=8)


@pytest.mark.skipif(os.name != "nt", reason="B3 requires Windows listener and process APIs")
def test_windows_real_console_bridge_normal_restart_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.environ.get("CODEX_BRIDGE_RUN_B3") != "1":
        pytest.skip("set CODEX_BRIDGE_RUN_B3=1 to run the isolated real-process B3 harness")
    codex_executable = Path(sys.executable).resolve(strict=True)
    if codex_executable.suffix.casefold() != ".exe":
        pytest.fail("B3 App Server fixture host must be a native Python .exe")

    psutil = pytest.importorskip("psutil")
    original_cwd = Path.cwd()
    root = _new_short_root()
    completed = False
    application = None
    window: MainWindow | None = None
    console_logger: ObservabilityLogger | None = None
    launched: list[tuple[subprocess.Popen[bytes], ManagedBridgeIdentity]] = []
    app_server_children: list[tuple[int, int, str]] = []
    control_http_statuses: list[int] = []
    try:
        _apply_isolated_environment(monkeypatch, root)
        mcp_port = _available_loopback_port(set())
        ui_port = _available_loopback_port({mcp_port})
        assert mcp_port not in {18000, 18001} and ui_port not in {18000, 18001}

        repo_path = root / "probe-repository"
        repo_path.mkdir()
        subprocess.run(
            ["git", "init", "--quiet", str(repo_path)],
            check=True,
            timeout=8,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        fake_app_server_script = root / "app-server"
        fake_app_server_script.write_text(
            "\n".join(
                (
                    "import json",
                    "import sys",
                    "",
                    "for line in sys.stdin:",
                    "    try:",
                    "        request = json.loads(line)",
                    "    except json.JSONDecodeError:",
                    "        continue",
                    "    if not isinstance(request, dict) or 'id' not in request:",
                    "        continue",
                    "    result = {}",
                    "    if request.get('method') == 'initialize':",
                    "        result = {'userAgent': 'codex-cli/1.0.0'}",
                    "    response = {'jsonrpc': '2.0', 'id': request['id'], 'result': result}",
                    "    sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\\n')",
                    "    sys.stdout.flush()",
                    "",
                )
            ),
            encoding="utf-8",
        )
        monkeypatch.chdir(root)
        config_path = root / "bridge.toml"
        config_path.write_text(
            "\n".join(
                (
                    "[bridge]",
                    "host = '127.0.0.1'",
                    f"port = {mcp_port}",
                    f"allowed_roots = ['{root.as_posix()}']",
                    f"codex_executable = '{codex_executable.as_posix()}'",
                    "shutdown_grace_seconds = 3.0",
                    "",
                    "[console]",
                    f"ui_port = {ui_port}",
                    "",
                    "[github_mcp]",
                    "enabled = false",
                    "",
                )
            ),
            encoding="utf-8",
        )
        console_config = ConsoleConfig(
            port=ui_port,
            allowed_roots=(str(root),),
            config_path=str(config_path),
            config_mode="managed",
        )
        console_log = console_observability.console_log_path()
        console_logger = ObservabilityLogger(log_path=console_log)
        monkeypatch.setattr(console_observability, "_observer", console_logger)
        bridge_stderr_log = bridge_runtime_stderr_log_path()

        original_finish_control = ApiClient._finish_control

        def observe_real_control_status(client: ApiClient, key: str, reply: Any) -> None:
            if client._control_kinds.get(key) == "shutdown":
                control_http_statuses.append(client._status(reply))
            original_finish_control(client, key, reply)

        monkeypatch.setattr(ApiClient, "_finish_control", observe_real_control_status)

        application = _application()
        codex_probe = FakeCodexProbe()
        launcher = BridgeRuntimeLauncher()
        window = MainWindow(
            console_config,
            codex_probe=codex_probe,
            codex_update_probe=FakeCodexUpdateProbe(),
            runtime_launcher=launcher,
            tunnel_supervisor=StableTunnel(),
            tray_available=False,
            usage_history_path=root / "console-usage.json",
        )
        codex_probe.result(CodexResolution(str(codex_executable), "isolated", "explicit"))

        def ready() -> bool:
            return (
                window is not None
                and window.runtime_state == "console_started"
                and window._health_ok
                and window._bridge_ready
                and window._app_server_ready
                and window._bridge_lifecycle_state == "ready"
                and not window._launch_in_progress
            )

        def remember_launch() -> None:
            assert window is not None
            process = getattr(window._launcher, "_process", None)
            identity = window._managed_bridge_identity
            if (
                isinstance(process, subprocess.Popen)
                and isinstance(identity, ManagedBridgeIdentity)
                and all(existing.pid != identity.pid for existing, _ in launched)
            ):
                launched.append((process, identity))

        _pump_until(
            application,
            ready,
            timeout_seconds=90,
            observe=remember_launch,
        )
        assert window is not None
        remember_launch()
        assert len(launched) == 1
        old_process, old_identity = launched[0]
        assert old_process.pid == old_identity.pid
        assert old_identity.creation_time_100ns is not None
        assert old_identity.image_path is not None
        assert Path(old_process.args[0]).resolve() == Path(sys.executable).resolve()
        assert tuple(old_process.args[1:3]) == ("-m", "codex_bridge")
        assert Path(old_identity.image_path).name.casefold() == Path(sys.executable).name.casefold()
        assert observe_managed_process(old_identity) is ProcessState.ACTIVE

        old_listeners, old_listener_child = _owned_listener_observations(old_identity)
        assert all(item.state is ListenerState.OWNED for item in old_listeners)
        old_listener_pids = sorted({pid for item in old_listeners for pid in item.owner_pids})
        assert old_listener_pids
        old_listener_runtime_pid = (
            old_listener_child.pid if old_listener_child is not None else old_identity.pid
        )
        assert old_listener_pids == [old_listener_runtime_pid]

        child_deadline = time.monotonic() + 20
        app_server_child = find_app_server_child_for(
            old_identity, psutil, codex_executable, fake_app_server_script
        )
        while app_server_child is None and time.monotonic() < child_deadline:
            application.processEvents()
            time.sleep(0.02)
            app_server_child = find_app_server_child_for(
                old_identity, psutil, codex_executable, fake_app_server_script
            )
        assert app_server_child is not None, "real App Server child was not observed"
        app_server_children.append(app_server_child)

        first_native_probe = asyncio.run(
            asyncio.wait_for(_native_mcp_probe(mcp_port, repo_path), timeout=15)
        )
        assert first_native_probe["server_name"] == "CodexBridge"

        initial_generation = window._launch_generation
        stop_budget = window._bridge_lifecycle_controller.stop_confirmation_timeout()
        restart_requested_at = time.monotonic()
        stop_confirmation_started: float | None = None
        stop_confirmation_finished: float | None = None
        old_exit_observed_at: float | None = None
        old_ports_free_observed_at: float | None = None

        def observe_restart_progress() -> None:
            nonlocal stop_confirmation_started
            nonlocal stop_confirmation_finished
            nonlocal old_exit_observed_at
            nonlocal old_ports_free_observed_at
            assert window is not None
            now = time.monotonic()
            if window._bridge_stop_confirmation.active and stop_confirmation_started is None:
                stop_confirmation_started = now
            if old_process.poll() is not None and old_exit_observed_at is None:
                old_exit_observed_at = now
            if window._launch_generation == initial_generation and old_process.poll() is not None:
                raw = _raw_listener_observations(old_identity)
                if all(item.state is ListenerState.FREE for item in raw):
                    old_ports_free_observed_at = now
            if (
                stop_confirmation_started is not None
                and window._launch_generation > initial_generation
                and not window._bridge_stop_confirmation.active
                and stop_confirmation_finished is None
            ):
                stop_confirmation_finished = now
            remember_launch()
            if window._bridge_recovery_failure_state in {
                "port_conflict",
                "recovery_failed",
                "stop_timed_out",
                "launch_failed",
            }:
                raise AssertionError(
                    f"isolated normal restart entered {window._bridge_recovery_failure_state}"
                )

        assert window.restart_bridge_button.isEnabled()
        window.restart_bridge_button.click()
        assert window._bridge_transition
        _pump_until(
            application,
            lambda: window._launch_generation > initial_generation and ready(),
            timeout_seconds=min(90.0, stop_budget + 30.0),
            observe=observe_restart_progress,
        )
        assert len(launched) == 2
        new_process, new_identity = launched[1]
        assert new_process.pid == new_identity.pid
        assert new_identity.creation_time_100ns is not None
        assert new_identity.image_path is not None
        assert (new_identity.pid, new_identity.creation_time_100ns) != (
            old_identity.pid,
            old_identity.creation_time_100ns,
        )
        assert old_process.returncode == 0
        assert observe_managed_process(old_identity) in {ProcessState.EXITED, ProcessState.REUSED}
        assert old_exit_observed_at is not None
        if old_ports_free_observed_at is not None:
            assert old_exit_observed_at <= old_ports_free_observed_at
        assert stop_confirmation_started is not None
        if stop_confirmation_finished is None:
            stop_confirmation_finished = time.monotonic()
        stop_confirmation_elapsed = stop_confirmation_finished - stop_confirmation_started
        assert stop_confirmation_elapsed < stop_budget
        assert observe_managed_process(new_identity) is ProcessState.ACTIVE

        new_listeners, new_listener_child = _owned_listener_observations(new_identity)
        assert all(item.state is ListenerState.OWNED for item in new_listeners)
        new_listener_pids = sorted({pid for item in new_listeners for pid in item.owner_pids})
        assert new_listener_pids
        new_listener_runtime_pid = (
            new_listener_child.pid if new_listener_child is not None else new_identity.pid
        )
        assert new_listener_pids == [new_listener_runtime_pid]

        second_app_server_child = find_app_server_child_for(
            new_identity, psutil, codex_executable, fake_app_server_script
        )
        assert second_app_server_child is not None
        app_server_children.append(second_app_server_child)
        second_native_probe = asyncio.run(
            asyncio.wait_for(_native_mcp_probe(mcp_port, repo_path), timeout=15)
        )
        assert second_native_probe["server_name"] == "CodexBridge"

        console_events = _read_jsonl(console_log)
        identity_events = [
            event
            for event in console_events
            if event.get("event") == "bridge.launch.identity_recorded"
        ]
        restart_requests = [
            event for event in console_events if event.get("event") == "bridge.restart.requested"
        ]
        restart_results = [
            event
            for event in console_events
            if event.get("event") == "bridge.recovery.relaunch_result"
            and event.get("reason") == "stop_confirmed"
            and event.get("relaunch_result") == "requested"
        ]
        termination_events = [
            event
            for event in console_events
            if event.get("event") == "bridge.recovery.terminate_requested"
        ]
        assert len(identity_events) == 2
        assert len(restart_requests) <= 1
        assert len(restart_results) == 1
        assert restart_results[0].get("port_release") is True
        assert restart_results[0].get("mcp_listener_state") == "free"
        assert restart_results[0].get("ui_listener_state") == "free"
        assert (
            old_ports_free_observed_at is not None or restart_results[0].get("port_release") is True
        )
        assert termination_events == []
        assert control_http_statuses == [202]
        assert window._bridge_recovery_failure_state is None

        # Stop the replacement through the same real Console control path before fixture cleanup.
        new_generation = window._launch_generation
        assert window.stop_bridge_button.isEnabled()
        window.stop_bridge_button.click()
        _pump_until(
            application,
            lambda: (
                new_process.poll() is not None
                and window.runtime_state == "stopped"
                and all(
                    item.state is ListenerState.FREE
                    for item in observe_endpoint_listeners(
                        new_identity.runtime_config.endpoints,
                        managed_pid=None,
                    )
                )
            ),
            timeout_seconds=min(90.0, stop_budget + 30.0),
        )
        assert new_process.returncode == 0
        assert window._launch_generation == new_generation
        assert control_http_statuses == [202, 202]

        if old_listener_child is not None:
            _pump_until(
                application,
                lambda: _process_is_gone(
                    old_listener_child.pid, old_listener_child.creation_time_100ns
                ),
                timeout_seconds=12,
            )
        if new_listener_child is not None:
            _pump_until(
                application,
                lambda: _process_is_gone(
                    new_listener_child.pid, new_listener_child.creation_time_100ns
                ),
                timeout_seconds=12,
            )

        bridge_stderr_log = bridge_runtime_stderr_log_path()
        assert bridge_stderr_log.is_file()
        stderr_text = bridge_stderr_log.read_text(encoding="utf-8", errors="replace")
        stages_for_old = _workflow_shutdown_stages(bridge_stderr_log, old_listener_runtime_pid)
        stages_for_new = _workflow_shutdown_stages(bridge_stderr_log, new_listener_runtime_pid)
        for stages in (stages_for_old, stages_for_new):
            skipped_stages = [stage for stage in stages if stage.get("ownership_scan_skipped")]
            assert stages
            assert all(stage.get("timed_out") is False for stage in stages)
            assert len(skipped_stages) == 1
            assert skipped_stages[0].get("state") == "skipped"
            assert skipped_stages[0].get("scan_status") == "skipped"
            assert skipped_stages[0].get("complete") is False
            assert skipped_stages[0].get("cleanup_complete") is True
            assert not [stage for stage in stages if stage.get("state") == "ownership_scan"]
            assert not [stage for stage in stages if stage.get("state") == "incomplete"]
        assert "bridge.cleanup.failure state=runtime.workflow_manager" not in stderr_text

        remaining_child_states: list[str] = []
        for child_pid, child_creation, _child_image in app_server_children:
            _pump_until(
                application,
                lambda child_pid=child_pid, child_creation=child_creation: _process_is_gone(
                    child_pid, child_creation
                ),
                timeout_seconds=12,
            )
            remaining_child_states.append("exited")

        final_console_events = _read_jsonl(console_log)
        assert (
            len(
                [
                    event
                    for event in final_console_events
                    if event.get("event") == "bridge.recovery.terminate_requested"
                ]
            )
            == 0
        )
        assert window._bridge_stop_confirmation.active is False
        assert not window.bridge_start_retry_timer.isActive()
        assert not window.stop_confirmation_timer.isActive()
        assert control_http_statuses == [202, 202]

        console_host_identity = get_process_identity(os.getpid(), include_image_path=True)
        assert console_host_identity is not None
        console_host_creation_time = console_host_identity.get("creation_time_100ns")
        console_host_image = console_host_identity.get("image_path")
        assert isinstance(console_host_creation_time, int) and not isinstance(
            console_host_creation_time, bool
        )
        assert isinstance(console_host_image, str)

        summary = {
            "console_host_pid": os.getpid(),
            "console_host_creation_time_100ns": console_host_creation_time,
            "console_host_image": Path(console_host_image).name,
            "mcp_port": mcp_port,
            "ui_port": ui_port,
            "old_bridge_pid": old_identity.pid,
            "old_bridge_creation_time_100ns": old_identity.creation_time_100ns,
            "old_bridge_image": Path(old_identity.image_path).name,
            "old_listener_runtime_pid": old_listener_runtime_pid,
            "old_listener_child_creation_time_100ns": (
                old_listener_child.creation_time_100ns if old_listener_child is not None else None
            ),
            "old_listener_child_image": (
                Path(old_listener_child.image_path).name
                if old_listener_child is not None and old_listener_child.image_path is not None
                else None
            ),
            "old_listener_pids": old_listener_pids,
            "old_exit_code": old_process.returncode,
            "new_bridge_pid": new_identity.pid,
            "new_bridge_creation_time_100ns": new_identity.creation_time_100ns,
            "new_bridge_image": Path(new_identity.image_path).name,
            "new_listener_runtime_pid": new_listener_runtime_pid,
            "new_listener_child_creation_time_100ns": (
                new_listener_child.creation_time_100ns if new_listener_child is not None else None
            ),
            "new_listener_child_image": (
                Path(new_listener_child.image_path).name
                if new_listener_child is not None and new_listener_child.image_path is not None
                else None
            ),
            "new_listener_pids": new_listener_pids,
            "new_exit_code": new_process.returncode,
            "app_server_children": [
                {
                    "pid": child_pid,
                    "creation_time_100ns": child_creation,
                    "image": Path(child_image).name,
                }
                for child_pid, child_creation, child_image in app_server_children
            ],
            "app_server_children_after_stop": remaining_child_states,
            "stop_confirmation_budget_seconds": stop_budget,
            "stop_confirmation_elapsed_seconds": round(stop_confirmation_elapsed, 3),
            "http_shutdown_statuses": control_http_statuses,
            "old_port_release_observed": old_ports_free_observed_at is not None,
            "old_shutdown_stages": stages_for_old,
            "new_shutdown_stages": stages_for_new,
            "automatic_restart_requests": len(restart_requests),
            "console_launch_identity_records": len(identity_events),
            "terminate_requests": len(termination_events),
            "native_mcp_before_restart": first_native_probe,
            "native_mcp_after_restart": second_native_probe,
            "venv_python_executable": Path(sys.executable).name,
            "app_server_fixture": "local JSON-RPC subprocess",
            "app_server_executable": codex_executable.name,
            "listener_child_detected": old_listener_child is not None
            or new_listener_child is not None,
            "restart_elapsed_seconds": round(time.monotonic() - restart_requested_at, 3),
        }
        print("B3_ISOLATED_RESTART=" + json.dumps(summary, sort_keys=True))
        window.close()
        application.processEvents()
        completed = True
    finally:
        if window is not None:
            try:
                window.close()
                if application is not None:
                    application.processEvents()
            except Exception:
                pass
        for process, identity in reversed(launched):
            try:
                _safe_terminate_bridge(process, identity)
            except Exception:
                pass
        for child_pid, child_creation, child_image in app_server_children:
            try:
                actual = get_process_identity(child_pid, include_image_path=True)
                if (
                    actual is not None
                    and actual.get("active") is True
                    and actual.get("creation_time_100ns") == child_creation
                    and actual.get("image_path") == child_image
                ):
                    terminate_process_if_identity(
                        child_pid,
                        expected_creation_time_100ns=child_creation,
                        expected_image_path=child_image,
                    )
            except Exception:
                pass
        if console_logger is not None and console_logger._handler is not None:
            console_logger._handler.close()
        os.chdir(original_cwd)
        if completed:
            resolved_root = root.resolve(strict=True)
            if resolved_root.name.startswith("b3-") and resolved_root.parent == root.parent.resolve(
                strict=True
            ):
                shutil.rmtree(resolved_root)
        else:
            print(f"B3_FAILURE_ARTIFACTS={root}")


def find_app_server_child_for(
    identity: ManagedBridgeIdentity,
    psutil_module: Any,
    codex_executable: Path,
    fake_app_server_script: Path,
) -> tuple[int, int, str] | None:
    try:
        children = psutil_module.Process(identity.pid).children(recursive=True)
    except (psutil_module.Error, OSError):
        return None
    for child in children:
        try:
            image = child.exe()
            command_line = child.cmdline()
            actual = get_process_identity(child.pid, include_image_path=True)
        except (psutil_module.Error, OSError, RuntimeError):
            continue
        if len(command_line) < 3 or command_line[2].casefold() != "--stdio":
            continue
        script_argument = Path(command_line[1])
        if not script_argument.is_absolute():
            script_argument = Path.cwd() / script_argument
        try:
            if os.path.normcase(str(script_argument.resolve(strict=True))) != os.path.normcase(
                str(fake_app_server_script.resolve(strict=True))
            ):
                continue
        except OSError:
            continue
        if (
            actual is not None
            and actual.get("active") is True
            and os.path.normcase(image) == os.path.normcase(str(codex_executable))
        ):
            return child.pid, int(actual["creation_time_100ns"]), image
    return None
