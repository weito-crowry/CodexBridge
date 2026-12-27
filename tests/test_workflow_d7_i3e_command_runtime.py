from __future__ import annotations

import ctypes
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from codex_bridge.console.workflow_definition_graph_edit import default_call_arguments_yaml
from codex_bridge.workflows.command_node import run_local_command, valid_command_arguments
from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    canonical_json,
    compile_contract,
    parse_strict_json,
    sha256_json,
)
from codex_bridge.workflows.d6_checkpoint_evidence import _CheckpointScope, _decode_command
from codex_bridge.workflows.d6_command_runtime import (
    _logical_identity,
    _operation_identity_digest,
    _step_body,
    _step_name,
    run_d6_command_action,
)
from codex_bridge.workflows.d6_execution_projection import _checkpoint_json
from codex_bridge.workflows.interpreter import OwsError, _validate_workflow_for_d6
from codex_bridge.workflows.task_tree import definition_has_d6_runtime_call


def _identity() -> dict[str, str]:
    return {
        "execution_kind": "d6-root-v1",
        "run_id": "command-run-1",
        "workflow_id": "command-workflow-1",
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "binding_digest": "3" * 64,
        "graph_sha256": "4" * 64,
    }


def _runtime_args(tmp_path: Path, arguments: dict[str, object]) -> dict[str, object]:
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    workspace.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    task_spec = {"call": "codexbridge-command", "with": arguments}
    identity = _identity()
    return {
        "root_directory": os.fspath(state),
        "execution_identity": identity,
        "source_sha256": identity["source_sha256"],
        "contract_sha256": identity["contract_sha256"],
        "binding_digest": identity["binding_digest"],
        "graph_sha256": identity["graph_sha256"],
        "node_pointer": "/do/0",
        "iteration_vector": (),
        "task_name": "run-command",
        "task_identity": "$[0].run-command",
        "task_spec": task_spec,
        "arguments": arguments,
        "workspace_root": os.fspath(workspace),
        "allowed_roots": (os.fspath(workspace),),
    }


def _memory_step(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_bridge.workflows import d6_command_runtime

    journal: dict[str, str] = {}

    def step(step_name: str):
        def invoke(**kwargs: object) -> str:
            if step_name not in journal:
                journal[step_name] = d6_command_runtime._command_step_body(**kwargs)
            return journal[step_name]

        return invoke

    monkeypatch.setattr(d6_command_runtime, "_command_step", step)


def _strict_contract():
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    return compile_contract(
        {
            "contract_version": 1,
            "input_schema": object_schema,
            "output_schema": object_schema,
            "variables": [],
        }
    )


def _definition(arguments: dict[str, object]) -> dict[str, object]:
    from codex_bridge.console.workflow_definition_graph_edit import build_task_fragment

    fragment = build_task_fragment(
        "command",
        "call",
        call_target="codexbridge-command",
        call_arguments_yaml=yaml.safe_dump(arguments, sort_keys=False),
    )
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "command-test",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": yaml.safe_load(fragment),
    }


def test_command_wire_validation_and_d6_definition_routing() -> None:
    valid = {"operation": "execute", "argv": [sys.executable, "-c", "pass"]}
    definition = _definition(valid)
    _validate_workflow_for_d6(definition, strict_contract=_strict_contract())
    assert definition_has_d6_runtime_call(definition)

    with pytest.raises(OwsError, match="unsupported call target"):
        from codex_bridge.workflows.interpreter import validate_workflow

        validate_workflow(definition, strict_contract=_strict_contract())
    with pytest.raises(OwsError, match="arguments are invalid"):
        _validate_workflow_for_d6(
            _definition({**valid, "env": {"TOKEN": "value"}}),
            strict_contract=_strict_contract(),
        )
    with pytest.raises(OwsError, match="argv"):
        _validate_workflow_for_d6(
            _definition({"operation": "execute", "argv": ["python\x00.exe"]}),
            strict_contract=_strict_contract(),
        )
    with pytest.raises(OwsError, match="cwd"):
        _validate_workflow_for_d6(
            _definition({**valid, "cwd": ""}),
            strict_contract=_strict_contract(),
        )
    assert not valid_command_arguments({**valid, "shell": True})
    assert not valid_command_arguments(
        {"operation": "execute", "argv": ["python"], "timeout_seconds": True}
    )


def test_command_argv_preserves_shell_metacharacters_without_shell_execution(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "shell-ran.txt"
    payload = f"safe & echo injected > {marker}"
    result = run_local_command(
        [
            sys.executable,
            "-c",
            "import json,sys; print(json.dumps(sys.argv[1:]))",
            payload,
        ],
        cwd=os.fspath(tmp_path),
        timeout_seconds=10,
        output_limit_bytes=4096,
    )
    assert result["status"] == "completed"
    assert result["ok"] is True
    assert json.loads(result["stdout"]) == [payload]
    assert not marker.exists()


def test_command_direct_execution_reports_output_exit_timeout_and_launch_failure(
    tmp_path: Path,
) -> None:
    cwd = os.fspath(tmp_path)
    result = run_local_command(
        [
            sys.executable,
            "-c",
            "import sys; print('out'); print('err', file=sys.stderr); sys.exit(7)",
        ],
        cwd=cwd,
        timeout_seconds=10,
        output_limit_bytes=4096,
    )
    assert result["status"] == "completed"
    assert result["ok"] is False
    assert result["exit_code"] == 7
    assert result["stdout"] == "out\r\n"
    assert result["stderr"] == "err\r\n"
    assert type(result["duration_ms"]) is int and result["duration_ms"] >= 0

    timeout = run_local_command(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        cwd=cwd,
        timeout_seconds=1,
        output_limit_bytes=4096,
    )
    assert timeout["status"] == "timeout"
    assert timeout["exit_code"] is None
    assert timeout["error"] == "timeout"

    launch = run_local_command(
        [os.fspath(tmp_path / "missing-command.exe")],
        cwd=cwd,
        timeout_seconds=10,
        output_limit_bytes=4096,
    )
    assert launch["status"] == "launch_failed"
    assert launch["error"] == "launch_failed"


def test_command_output_limit_applies_to_both_streams() -> None:
    result = run_local_command(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('0123456789'); sys.stderr.write('abcdefghij')",
        ],
        cwd=os.getcwd(),
        timeout_seconds=10,
        output_limit_bytes=8,
    )
    assert result["stdout"] == "01234567"
    assert result["stderr"] == "abcdefgh"
    assert result["stdout_truncated"] is True
    assert result["stderr_truncated"] is True


def test_command_interruption_has_distinct_status(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_bridge.workflows import command_node

    class InterruptedProcess:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(b"partial output")
            self.stderr = io.BytesIO(b"")
            self.returncode: int | None = None
            self.interrupted = False

        def wait(self, timeout: float | None = None) -> int:
            if timeout == 10 and not self.interrupted:
                self.interrupted = True
                raise KeyboardInterrupt
            self.returncode = -9
            return self.returncode

        def kill(self) -> None:
            return None

    class FakeJob:
        assigned = True

        def assign_and_resume(self, _process: object) -> None:
            return None

        def terminate_and_wait(self) -> bool:
            return True

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        command_node.subprocess,
        "Popen",
        lambda *args, **kwargs: InterruptedProcess(),
    )
    monkeypatch.setattr(command_node, "_WindowsProcessJob", FakeJob)
    result = run_local_command(
        [sys.executable, "-c", "pass"],
        cwd=".",
        timeout_seconds=10,
        output_limit_bytes=4096,
    )
    assert result["status"] == "interrupted"
    assert result["error"] == "interrupted"
    assert result["exit_code"] is None


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object process-tree test")
def test_command_timeout_terminates_spawned_grandchild(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    parent_script = (
        "import subprocess,sys,time; from pathlib import Path; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "Path(sys.argv[1]).write_text(str(child.pid),encoding='ascii'); time.sleep(60)"
    )
    result = run_local_command(
        [sys.executable, "-c", parent_script, os.fspath(pid_file)],
        cwd=os.fspath(tmp_path),
        timeout_seconds=1,
        output_limit_bytes=4096,
    )
    assert result["status"] == "timeout"
    assert pid_file.is_file()
    _assert_process_is_stopped(int(pid_file.read_text(encoding="ascii")))


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object process-tree test")
def test_command_interruption_terminates_spawned_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    parent_script = (
        "import subprocess,sys,time; from pathlib import Path; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "Path(sys.argv[1]).write_text(str(child.pid),encoding='ascii'); time.sleep(60)"
    )
    original_wait = subprocess.Popen.wait
    interrupted = False

    def interrupt_after_grandchild(process, timeout=None):
        nonlocal interrupted
        if not interrupted:
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            if pid_file.exists():
                interrupted = True
                raise KeyboardInterrupt
        return original_wait(process, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", interrupt_after_grandchild)
    result = run_local_command(
        [sys.executable, "-c", parent_script, os.fspath(pid_file)],
        cwd=os.fspath(tmp_path),
        timeout_seconds=10,
        output_limit_bytes=4096,
    )
    assert result["status"] == "interrupted"
    assert pid_file.is_file()
    _assert_process_is_stopped(int(pid_file.read_text(encoding="ascii")))


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object process-tree test")
@pytest.mark.parametrize("exit_code", [0, 7])
def test_command_completion_terminates_spawned_grandchild(tmp_path: Path, exit_code: int) -> None:
    pid_file = tmp_path / "grandchild.pid"
    parent_script = (
        "import subprocess,sys; from pathlib import Path; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "Path(sys.argv[1]).write_text(str(child.pid),encoding='ascii'); "
        "sys.exit(int(sys.argv[2]))"
    )
    result = run_local_command(
        [sys.executable, "-c", parent_script, os.fspath(pid_file), str(exit_code)],
        cwd=os.fspath(tmp_path),
        timeout_seconds=10,
        output_limit_bytes=4096,
    )
    assert result["status"] == "completed"
    assert result["exit_code"] == exit_code
    assert result["ok"] is (exit_code == 0)
    assert pid_file.is_file()
    _assert_process_is_stopped(int(pid_file.read_text(encoding="ascii")))


def _assert_process_is_stopped(process_id: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel32.WaitForSingleObject.restype = ctypes.c_ulong
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    kernel32.TerminateProcess.restype = ctypes.c_int
    process_handle = kernel32.OpenProcess(0x00100000 | 0x1000 | 0x0001, 0, process_id)
    if process_handle:
        try:
            state = kernel32.WaitForSingleObject(process_handle, 0)
            try:
                assert state == 0
            finally:
                if state != 0:
                    kernel32.TerminateProcess(process_handle, 1)
                    kernel32.WaitForSingleObject(process_handle, 5000)
        finally:
            kernel32.CloseHandle(process_handle)
    else:
        assert ctypes.get_last_error() == 87


def test_command_explicit_powershell_runs_as_argv_on_windows() -> None:
    executable = shutil.which("powershell")
    if executable is None:
        pytest.skip("Windows PowerShell is unavailable")
    result = run_local_command(
        [executable, "-NoProfile", "-NonInteractive", "-Command", "[Console]::Out.Write('ok')"],
        cwd=os.getcwd(),
        timeout_seconds=10,
        output_limit_bytes=4096,
    )
    assert result["status"] == "completed"
    assert result["stdout"] == "ok"


def test_command_rejects_cwd_outside_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _memory_step(monkeypatch)
    arguments = _runtime_args(
        tmp_path,
        {"operation": "execute", "argv": [sys.executable, "-c", "print('must-not-run')"]},
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    arguments["arguments"] = {
        "operation": "execute",
        "argv": [sys.executable, "-c", "print('must-not-run')"],
        "cwd": os.fspath(outside),
    }
    arguments["task_spec"] = {"call": "codexbridge-command", "with": arguments["arguments"]}
    result = run_d6_command_action(**arguments)
    assert result["status"] == "precondition_failed"
    assert result["error"] == "cwd_outside_allowed_root"


@pytest.mark.parametrize("lost_phase", ["prepare", "apply"])
def test_command_response_loss_restarts_without_duplicate_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_phase: str
) -> None:
    from codex_bridge.workflows import d6_command_runtime

    arguments = _runtime_args(tmp_path, {"operation": "execute", "argv": []})
    workspace = Path(arguments["workspace_root"])
    marker = workspace / "runs.txt"
    script = "from pathlib import Path; import sys; Path(sys.argv[1]).open('a').write('x')"
    command_arguments = {
        "operation": "execute",
        "argv": [sys.executable, "-c", script, os.fspath(marker)],
    }
    arguments["arguments"] = command_arguments
    arguments["task_spec"] = {"call": "codexbridge-command", "with": command_arguments}
    dropped = False

    def lossy_step(step_name: str):
        def invoke(**kwargs: object) -> str:
            nonlocal dropped
            if kwargs["phase"] == lost_phase and not dropped:
                d6_command_runtime._command_step_body(**kwargs)
                dropped = True
                raise KeyboardInterrupt
            return d6_command_runtime._command_step_body(**kwargs)

        return invoke

    monkeypatch.setattr(d6_command_runtime, "_command_step", lossy_step)
    with pytest.raises(KeyboardInterrupt):
        run_d6_command_action(**arguments)
    recovered = run_d6_command_action(**arguments)
    assert recovered["status"] == "completed"
    assert marker.read_text(encoding="utf-8") == "x"


def test_command_uncertain_apply_returns_unknown_and_does_not_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import d6_command_runtime

    arguments = _runtime_args(
        tmp_path,
        {"operation": "execute", "argv": [sys.executable, "-c", "pass"]},
    )
    calls: list[int] = []

    def interrupted_before_completion(argv, **kwargs):
        calls.append(1)
        raise SystemExit(86)

    _memory_step(monkeypatch)
    monkeypatch.setattr(d6_command_runtime, "run_local_command", interrupted_before_completion)
    with pytest.raises(SystemExit):
        run_d6_command_action(**arguments)

    def must_not_run(argv, **kwargs):
        calls.append(2)
        raise AssertionError("uncertain command was retried")

    monkeypatch.setattr(d6_command_runtime, "run_local_command", must_not_run)
    result = run_d6_command_action(**arguments)
    assert result["status"] == "unknown"
    assert result["error"] == "execution_response_lost"
    assert calls == [1]


def test_command_d6_checkpoint_projects_prepare_and_apply_without_output(
    tmp_path: Path,
) -> None:
    from codex_bridge.console.workflow_execution_projection import _checkpoint_operations

    runtime = _runtime_args(
        tmp_path,
        {"operation": "execute", "argv": [sys.executable, "-c", "print('private-output')"]},
    )
    identity = runtime["execution_identity"]
    arguments = runtime["arguments"]
    task_spec = runtime["task_spec"]
    vector: list[int] = []
    logical = _logical_identity(identity, "/do/0", vector)
    operation_digest = _operation_identity_digest(logical)
    common = {
        "root_directory": runtime["root_directory"],
        "execution_identity_json": canonical_json(identity),
        "source_sha256": identity["source_sha256"],
        "contract_sha256": identity["contract_sha256"],
        "binding_digest": identity["binding_digest"],
        "graph_sha256": identity["graph_sha256"],
        "node_pointer": "/do/0",
        "iteration_vector": vector,
        "task_name": "run-command",
        "task_identity": "$[0].run-command",
        "task_spec_sha256": sha256_json(task_spec),
        "arguments_json": canonical_json(arguments),
        "workspace_root": runtime["workspace_root"],
        "allowed_roots_json": canonical_json(list(runtime["allowed_roots"])),
        "operation_identity_digest": operation_digest,
    }
    prepare_envelope_json = _step_body(phase="prepare", **common)
    prepare_envelope = parse_strict_json(prepare_envelope_json)
    prepared = parse_strict_json(prepare_envelope["result_json"])
    apply_envelope_json = _step_body(
        phase="apply",
        prepared_json=canonical_json(prepared),
        **common,
    )
    apply_envelope = parse_strict_json(apply_envelope_json)

    scope = _CheckpointScope(
        execution_identity=identity,
        execution_identity_json=canonical_json(identity),
        execution_id=identity["run_id"],
        workflow_id=identity["workflow_id"],
        definition_id="00000000-0000-4000-8000-000000000001",
        definition_revision=1,
        revision=SimpleNamespace(
            source_sha256=identity["source_sha256"],
            contract_sha256=identity["contract_sha256"],
            binding_digest=identity["binding_digest"],
        ),
        task_map={"/do/0": ("run-command", "call", task_spec)},
        loop_plan=SimpleNamespace(
            is_d5_revision=True,
            task_scopes=(SimpleNamespace(node_pointer="/do/0", enclosing_loop_pointers=()),),
        ),
        workspace_root=runtime["workspace_root"],
        max_tasks=10,
    )
    prepare_row = SimpleNamespace(function_id=7, function_name=_step_name("prepare", logical))
    apply_row = SimpleNamespace(function_id=8, function_name=_step_name("apply", logical))
    prepare_evidence = _decode_command(prepare_row, scope, prepare_envelope)
    apply_evidence = _decode_command(apply_row, scope, apply_envelope)
    assert prepare_evidence.operation_kind == "command_execute"
    assert prepare_evidence.phase == "prepare"
    assert apply_evidence.phase == "apply"
    assert apply_evidence.operation_ok is True

    projected = [_checkpoint_json(prepare_evidence), _checkpoint_json(apply_evidence)]
    console_rows = _checkpoint_operations(projected, identity["run_id"], {})
    assert console_rows is not None
    assert [row.phase for row in console_rows] == ["prepare", "apply"]
    assert "private-output" not in json.dumps(projected)


def test_command_gui_template_has_japanese_help_and_target_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.console import i18n

    monkeypatch.setattr(i18n, "_LANGUAGE", "ja-JP")
    template = default_call_arguments_yaml("codexbridge-command")
    assert "operation: execute" in template
    assert "argv:" in template
    assert "\u30b7\u30a7\u30eb\u6587\u5b57\u5217\u306b\u306f\u3057\u307e\u305b\u3093" in template
    assert "\u8a31\u53ef\u6e08\u307froot\u5185" in template
    assert "env\u4e0a\u66f8\u304d\u306f\u672a\u5bfe\u5fdc" in template
    assert i18n.tr("codexbridge-command") == "\u30b3\u30de\u30f3\u30c9\u5b9f\u884c"
    assert yaml.safe_load(template)["argv"][0] == "powershell"
