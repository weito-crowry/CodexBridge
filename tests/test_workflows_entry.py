from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from codex_bridge import console_entry
from codex_bridge.runtime_mode import WORKFLOW_WORKER_FLAG
from codex_bridge.workflows import worker as worker_module
from codex_bridge.workflows import worker_entry
from codex_bridge.workflows import worker_startup_diagnostics as worker_diagnostics_module
from codex_bridge.workflows.strict_variable_runtime import StrictVariableRuntimeError
from codex_bridge.workflows.worker import canonical_json, sha256_json, sha256_text
from tests.test_workflow_d1_i7b_variable_runtime import _reserved_adapter

ROOT = Path(__file__).resolve().parents[1]
POC_FIXTURE = ROOT / "poc" / "ows" / "fixtures" / "workflow.yaml"


def _make_run(tmp_path: Path) -> tuple[Path, Path]:
    run_dir = tmp_path / "run-0123456789abcdef0123456789abcdef"
    run_dir.mkdir()
    definition_text = POC_FIXTURE.read_text(encoding="utf-8")
    input_data = {"sign": 1, "offset": 2, "values": [3, 5]}
    input_json = canonical_json(input_data)
    (run_dir / "workflow.yaml").write_text(definition_text, encoding="utf-8")
    (run_dir / "input.json").write_text(input_json + "\n", encoding="utf-8")
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "workflow_source": str(POC_FIXTURE),
                "workflow_id": None,
                "definition_sha256": sha256_text(definition_text),
                "input_sha256": sha256_json(input_data),
                "max_tasks": 100,
                "control": {},
            }
        ),
        encoding="utf-8",
    )
    config_path = run_dir / "worker-config-test.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "start",
                "workspace_root": None,
                "allowed_roots": [],
                "shutdown_file": f"worker-shutdown-{'a' * 32}.request",
            }
        ),
        encoding="utf-8",
    )
    return run_dir, config_path


def test_worker_entry_reports_missing_workflows_extra_without_loading_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir, config_path = _make_run(tmp_path)
    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ("dbos",))

    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "uv sync --extra workflows" in captured.err
    assert "Traceback" not in captured.err
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status["state"] == "failed"
    assert set(status) == {"state", "exit_code", "error_code"}
    diagnostic_path = run_dir / f"worker-startup-diagnostic-{'a' * 32}.json"
    diagnostic = json.loads(diagnostic_path.read_text(encoding="utf-8"))
    assert diagnostic["version"] == 1
    assert diagnostic["run_id"] == run_dir.name
    assert diagnostic["mode"] == "start"
    assert diagnostic["launch_id"] == "a" * 32
    assert diagnostic["failure"]["stage"] == "worker_entry_dependencies"
    assert diagnostic["failure"]["reason_code"] == "missing_workflows_extra"
    assert "uv sync" not in diagnostic_path.read_text(encoding="utf-8")


def test_console_entry_routes_frozen_worker_flag_before_gui(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        console_entry, "_run_workflow_worker", lambda args: calls.append(args) or 23
    )
    monkeypatch.setattr(
        console_entry,
        "_load_gui",
        lambda: (_ for _ in ()).throw(AssertionError("GUI must not be imported")),
    )

    result = console_entry.main([WORKFLOW_WORKER_FLAG, "--mode", "recover", "--run-dir", "R"])

    assert result == 23
    assert calls == [["--mode", "recover", "--run-dir", "R"]]


@pytest.mark.asyncio
async def test_source_worker_entry_runs_an_offline_fixed_workflow(tmp_path: Path) -> None:
    run_dir, config_path = _make_run(tmp_path)
    definition_path = run_dir / "workflow.yaml"
    definition_text = definition_path.read_text(encoding="utf-8")
    metadata = """  metadata:
    codexbridge-terminal-message:
      version: 1
      template: "Total result: {{total}}"
      bindings:
        total:
          from: "${ $result.total }"
          format: json
"""
    definition_text = definition_text.replace(
        "  version: '1.0.0'\n", "  version: '1.0.0'\n" + metadata, 1
    )
    definition_path.write_text(definition_text, encoding="utf-8")
    manifest_path = run_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["definition_sha256"] = sha256_text(definition_text)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "codex_bridge.workflows.worker_entry",
            "--mode",
            "start",
            "--run-dir",
            str(run_dir),
            "--config",
            str(config_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    terminal_message = json.loads((run_dir / "terminal-message.json").read_text(encoding="utf-8"))
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert status["state"] == "completed"
    assert status["exit_code"] == 0
    assert result["result"] == {
        "branch": "positive",
        "indexes": [0, 1],
        "items": [3, 5],
        "total": 7,
    }
    assert terminal_message["workflow_id"] == result["workflow_id"]
    assert terminal_message["run_id"] == run_dir.name
    assert terminal_message["definition_revision"] is None
    assert terminal_message["definition_digest"] == manifest["definition_sha256"]
    assert terminal_message["input_digest"] == manifest["input_sha256"]
    assert terminal_message["message"] == "Total result: 7"
    assert not (run_dir / ".terminal-message-rendering").exists()
    lifecycle_events = [
        json.loads(line)
        for line in (run_dir / "worker-lifecycle.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [event["event"] for event in lifecycle_events] == [
        "worker_bootstrap",
        "dbos_ready",
        "workflow_started",
        "result_persisted",
    ]
    assert all(event["run_id"] == run_dir.name for event in lifecycle_events)
    assert all("workflow_id" not in event for event in lifecycle_events[:2])
    assert all(event["workflow_id"] == result["workflow_id"] for event in lifecycle_events[2:])
    assert all(event["launch_id"] == "a" * 32 for event in lifecycle_events)
    assert not tuple(run_dir.glob("worker-startup-diagnostic-*.json"))


def test_source_worker_process_persists_startup_failure_diagnostic(
    tmp_path: Path,
) -> None:
    run_dir, config_path = _make_run(tmp_path)
    isolated_failure_script = "\n".join(
        (
            "import sys",
            "from codex_bridge.workflows import worker, worker_entry",
            "worker_entry.missing_workflow_dependencies = lambda: ()",
            "worker.get_process_identity = lambda _pid: None",
            "raise SystemExit(worker_entry.main(sys.argv[1:]))",
        )
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            isolated_failure_script,
            "--mode",
            "start",
            "--run-dir",
            str(run_dir),
            "--config",
            str(config_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 1, completed.stderr
    assert "OwsError" in completed.stderr
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 1, "error_code": "OwsError"}
    diagnostic = json.loads(
        (run_dir / f"worker-startup-diagnostic-{'a' * 32}.json").read_text(encoding="utf-8")
    )
    assert diagnostic["failure"]["stage"] == "worker_main_process_identity"
    assert diagnostic["failure"]["exception_class"] == "OwsError"
    assert not (run_dir / "dbos.sqlite").exists()


def test_worker_entry_failure_diagnostic_is_bounded_and_does_not_change_status_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, config_path = _make_run(tmp_path)
    secret = "token-prompt-answer-diagnostic-sentinel"

    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ())

    def fail_identity(_pid: int) -> object:
        raise OSError(5, secret, None, 1234)

    monkeypatch.setattr(worker_module, "get_process_identity", fail_identity)
    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert secret not in captured.err
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 1, "error_code": "OSError"}
    diagnostic_path = run_dir / f"worker-startup-diagnostic-{'a' * 32}.json"
    raw = diagnostic_path.read_text(encoding="utf-8")
    diagnostic = json.loads(raw)
    assert len(raw.encode("utf-8")) <= 4096
    assert diagnostic["failure"]["stage"] == "worker_main_process_identity"
    assert diagnostic["failure"]["exception_class"] == "OSError"
    assert diagnostic["failure"]["errno"] == 22
    assert diagnostic["failure"]["winerror"] == 1234
    assert diagnostic["failure"]["frames"]
    assert any(frame["file"] == "workflows/worker.py" for frame in diagnostic["failure"]["frames"])
    assert secret not in raw
    assert str(tmp_path) not in raw


@pytest.mark.parametrize("identity", [None, {"active": False}])
def test_worker_entry_records_missing_or_inactive_process_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    identity: object,
) -> None:
    run_dir, config_path = _make_run(tmp_path)
    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ())
    monkeypatch.setattr(worker_module, "get_process_identity", lambda _pid: identity)

    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "OwsError" in captured.err
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 1, "error_code": "OwsError"}
    diagnostic = json.loads(
        (run_dir / f"worker-startup-diagnostic-{'a' * 32}.json").read_text(encoding="utf-8")
    )
    assert diagnostic["failure"]["stage"] == "worker_main_process_identity"
    assert diagnostic["failure"]["exception_class"] == "OwsError"


@pytest.mark.parametrize(
    ("failure_point", "expected_stage"),
    [
        ("configure", "worker_main_dbos_configure"),
        ("launch", "worker_main_dbos_launch"),
    ],
)
def test_worker_entry_diagnoses_dbos_startup_stages_without_message_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_point: str,
    expected_stage: str,
) -> None:
    run_dir, config_path = _make_run(tmp_path)
    secret = "dbos-token-prompt-secret"
    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ())
    monkeypatch.setattr(
        worker_module,
        "get_process_identity",
        lambda _pid: {
            "active": True,
            "pid": 1234,
            "parent_pid": 100,
            "creation_time_100ns": 1,
            "image_path": "python.exe",
        },
    )
    monkeypatch.setattr(worker_module, "_dbos_config", lambda _path: object())

    class FailingDBOS:
        def __init__(self, *, config: object) -> None:
            del config
            if failure_point == "configure":
                raise RuntimeError(secret)

        @staticmethod
        def launch() -> None:
            if failure_point == "launch":
                raise RuntimeError(secret)

        @staticmethod
        def destroy() -> None:
            return None

    monkeypatch.setattr(worker_module, "DBOS", FailingDBOS)
    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert secret not in captured.err
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 1, "error_code": "RuntimeError"}
    raw = (run_dir / f"worker-startup-diagnostic-{'a' * 32}.json").read_text(encoding="utf-8")
    diagnostic = json.loads(raw)
    assert diagnostic["failure"]["stage"] == expected_stage
    assert diagnostic["failure"]["exception_class"] == "RuntimeError"
    assert secret not in raw


def test_strict_adapter_diagnostic_preserves_opaque_inner_type_before_from_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    adapter, run_dir = _reserved_adapter(tmp_path)
    manifest = adapter._verified_manifest
    assert manifest is not None
    launch_id = "b" * 32
    config_path = run_dir / f"worker-config-{launch_id}.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 2,
                "mode": "start",
                "workspace_root": manifest.workspace_root,
                "allowed_roots": [manifest.workspace_root],
                "shutdown_file": f"worker-shutdown-{launch_id}.request",
                "strict_runtime": True,
                "execution_mode": "isolated",
                "codex_bridge_port": None,
            }
        ),
        encoding="utf-8",
    )
    secret = "token-prompt-answer-inner-sentinel"
    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ())

    def fail_strict_adapter(_cls: type[object], *_args: object, **_kwargs: object) -> object:
        error = StrictVariableRuntimeError("strict_variable_invalid")
        error.args = (secret,)
        raise error

    monkeypatch.setattr(
        worker_module.StrictWorkflowVariableRuntimeAdapter,
        "from_manifest_claim",
        classmethod(fail_strict_adapter),
    )
    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "OwsError" in captured.err
    assert secret not in captured.err
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 1, "error_code": "OwsError"}
    diagnostic_path = run_dir / f"worker-startup-diagnostic-{launch_id}.json"
    raw = diagnostic_path.read_text(encoding="utf-8")
    diagnostic = json.loads(raw)
    assert diagnostic["failure"]["stage"] == "worker_main_strict_manifest_revalidation"
    assert diagnostic["failure"]["exception_class"] == "StrictVariableRuntimeError"
    assert diagnostic["failure"]["reason_code"] == "strict_variable_invalid"
    assert any(
        frame["file"] == "workflows/worker.py" and frame["function"] == "_strict_worker_adapter"
        for frame in diagnostic["failure"]["frames"]
    )
    assert secret not in raw
    assert str(tmp_path) not in raw


def test_worker_diagnostic_follows_suppressed_sqlite_exception_context(
    tmp_path: Path,
) -> None:
    import sqlite3

    from codex_bridge.workflows.strict_reader_gate import StrictReaderGateError
    from codex_bridge.workflows.worker_startup_diagnostics import WorkerStartupStage

    secret = "issue206-sql-table-secret-sentinel"
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(f"SELECT * FROM {secret}")
    except sqlite3.OperationalError as error:
        sqlite_error = error
    else:
        raise AssertionError("missing table should create a sqlite error")
    finally:
        connection.close()

    run_dir = tmp_path / "run-11111111111111111111111111111111"
    run_dir.mkdir()
    synthetic_source = Path(worker_diagnostics_module.__file__).resolve().parent / (
        "issue206_synthetic_exception_chain.py"
    )
    namespace: dict[str, object] = {
        "StrictReaderGateError": StrictReaderGateError,
        "StrictVariableRuntimeError": StrictVariableRuntimeError,
        "sqlite_error": sqlite_error,
    }
    exec(
        compile(
            "def _sqlite_failure():\n"
            "    raise sqlite_error\n"
            "def _reader_failure():\n"
            "    try:\n"
            "        _sqlite_failure()\n"
            "    except Exception:\n"
            "        raise StrictReaderGateError() from None\n"
            "def _runtime_failure():\n"
            "    try:\n"
            "        _reader_failure()\n"
            "    except Exception:\n"
            '        raise StrictVariableRuntimeError("strict_variable_run_invalid") from None\n'
            "def trigger():\n"
            "    _runtime_failure()\n",
            str(synthetic_source),
            "exec",
        ),
        namespace,
    )
    try:
        namespace["trigger"]()  # type: ignore[operator]
    except StrictVariableRuntimeError as error:
        diagnostic = worker_diagnostics_module.WorkerStartupDiagnostic(run_dir, mode="start")
        diagnostic.set_launch_id_from_config(f"worker-shutdown-{'a' * 32}.request")
        diagnostic.begin(WorkerStartupStage.MAIN_STRICT_MANIFEST_REVALIDATION)
        diagnostic.fail(error)
    else:
        raise AssertionError("nested startup error was not raised")

    raw = (run_dir / f"worker-startup-diagnostic-{('a' * 32)}.json").read_text(encoding="utf-8")
    document = json.loads(raw)
    failure = document["failure"]
    chain = failure["exception_chain"]
    assert failure["stage"] == "worker_main_strict_manifest_revalidation"
    assert failure["exception_class"] == "StrictVariableRuntimeError"
    assert failure["reason_code"] == "strict_variable_run_invalid"
    assert [entry["exception_class"] for entry in chain] == [
        "StrictReaderGateError",
        "OperationalError",
    ]
    assert chain[-1]["sqlite_errorcode"] == sqlite_error.sqlite_errorcode
    assert chain[-1]["sqlite_errorname"] == "SQLITE_ERROR"
    frames = list(failure.get("frames", [])) + [
        frame for entry in chain for frame in entry.get("frames", [])
    ]
    assert len(frames) <= 8
    assert all(not Path(frame["file"]).is_absolute() for frame in frames)
    assert secret not in raw
    assert str(tmp_path) not in raw
    assert "D:" not in raw
    assert len(raw.encode("utf-8")) <= 4096


def test_worker_diagnostic_prefers_explicit_cause_and_bounds_cycles_and_size(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.worker_startup_diagnostics import WorkerStartupStage

    run_dir = tmp_path / "run-22222222222222222222222222222222"
    run_dir.mkdir()
    diagnostic = worker_diagnostics_module.WorkerStartupDiagnostic(run_dir, mode="start")
    diagnostic.begin(WorkerStartupStage.ENTRY_CONFIG_READ)
    context_error = ValueError("context-secret-sentinel")
    explicit_cause = LookupError("explicit-cause-secret-sentinel")
    outer = RuntimeError("outer-secret-sentinel")
    outer.__context__ = context_error
    outer.__cause__ = explicit_cause
    outer.__suppress_context__ = True
    for index in range(160):
        stage = list(WorkerStartupStage)[index % len(WorkerStartupStage)]
        diagnostic.begin(stage)
    diagnostic.fail(outer)

    path = run_dir / "worker-startup-diagnostic.json"
    raw = path.read_text(encoding="utf-8")
    document = json.loads(raw)
    failure = document["failure"]
    assert failure["exception_chain"][0]["exception_class"] == "LookupError"
    assert all(entry["exception_class"] != "ValueError" for entry in failure["exception_chain"])
    assert failure["exception_chain_truncated"] is False
    assert document["stage_history_truncated"] is True
    assert sum(len(group["events"]) for group in document["stages"]) <= 64
    assert len(raw.encode("utf-8")) <= 4096
    assert "secret-sentinel" not in raw

    cycle_dir = tmp_path / "run-33333333333333333333333333333333"
    cycle_dir.mkdir()
    cycle = RuntimeError("cycle-secret-sentinel")
    cycle.__cause__ = cycle
    cycle_diagnostic = worker_diagnostics_module.WorkerStartupDiagnostic(cycle_dir, mode="start")
    cycle_diagnostic.fail(cycle)
    cycle_document = json.loads(
        (cycle_dir / "worker-startup-diagnostic.json").read_text(encoding="utf-8")
    )
    assert cycle_document["failure"]["exception_chain_cycle_detected"] is True
    assert cycle_document["failure"]["exception_chain"] == []

    deep_dir = tmp_path / "run-66666666666666666666666666666666"
    deep_dir.mkdir()
    root_error: BaseException = KeyError("deep-chain-secret-sentinel")
    for _index in range(11):
        wrapper = RuntimeError("wrapper-secret-sentinel")
        wrapper.__cause__ = root_error
        root_error = wrapper
    deep_diagnostic = worker_diagnostics_module.WorkerStartupDiagnostic(deep_dir, mode="start")
    deep_diagnostic.fail(root_error)
    deep_document = json.loads(
        (deep_dir / "worker-startup-diagnostic.json").read_text(encoding="utf-8")
    )
    deep_failure = deep_document["failure"]
    assert len(deep_failure["exception_chain"]) == 8
    assert deep_failure["exception_chain"][-1]["exception_class"] == "KeyError"
    assert deep_failure["exception_chain_truncated"] is True
    assert "secret-sentinel" not in json.dumps(deep_document)
    assert len(json.dumps(deep_document).encode("utf-8")) <= 4096


def test_worker_diagnostic_records_bounded_stage_timings_without_changing_failure(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.worker_startup_diagnostics import (
        WorkerStartupDiagnostic,
        WorkerStartupStage,
        WorkerStartupSubstage,
        worker_startup_diagnostic_scope,
        worker_startup_measure,
    )

    run_dir = tmp_path / "run-55555555555555555555555555555555"
    run_dir.mkdir()
    diagnostic = WorkerStartupDiagnostic(run_dir, mode="start")
    secret = "stage-timing-secret-sentinel"
    with worker_startup_diagnostic_scope(diagnostic):
        diagnostic.begin(WorkerStartupStage.MAIN_STRICT_MANIFEST_REVALIDATION)
        with worker_startup_measure(WorkerStartupSubstage.VARIABLE_MANIFEST_READ):
            pass
        try:
            with worker_startup_measure(WorkerStartupSubstage.SNAPSHOT_NORMALIZED_INPUT):
                raise RuntimeError(secret)
        except RuntimeError as error:
            diagnostic.fail(error)

    raw = (run_dir / "worker-startup-diagnostic.json").read_text(encoding="utf-8")
    document = json.loads(raw)
    assert document["failure"]["stage"] == "worker_main_strict_manifest_revalidation"
    stages = [(group["stage"], event) for group in document["stages"] for event in group["events"]]
    assert [event[2] for _stage, event in stages if event[0] is not None] == ["ok", "failed"]
    assert all(type(event[1]) is int and event[1] >= 0 for _stage, event in stages)
    assert all(
        stage == "worker_main_strict_manifest_revalidation"
        for stage, event in stages
        if event[0] is not None
    )
    assert secret not in raw
    assert len(raw.encode("utf-8")) <= 4096


def test_worker_diagnostic_keeps_safe_os_error_codes_without_message_text(
    tmp_path: Path,
) -> None:
    import ctypes

    from codex_bridge.workflows.worker_startup_diagnostics import WorkerStartupStage

    run_dir = tmp_path / "run-44444444444444444444444444444444"
    run_dir.mkdir()
    secret = "issue206-winerror-message-sentinel"
    error = ctypes.WinError(5, secret)
    diagnostic = worker_diagnostics_module.WorkerStartupDiagnostic(run_dir, mode="start")
    diagnostic.begin(WorkerStartupStage.MAIN_PROCESS_IDENTITY)
    diagnostic.fail(error)
    raw = (run_dir / "worker-startup-diagnostic.json").read_text(encoding="utf-8")
    failure = json.loads(raw)["failure"]
    assert type(failure["errno"]) is int
    assert failure["winerror"] == 5
    assert secret not in raw


def test_agent_ledger_binding_failure_is_diagnosed_before_opaque_wrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from codex_bridge.workflows.agent_runtime import AgentRuntimeBindingError
    from tests.test_workflow_d2_i4b_runtime import _agent_task, _reserved_agent_run

    _adapter, run_dir, allowed_roots, context = _reserved_agent_run(
        tmp_path,
        [_agent_task("invoke")],
    )
    launch_id = "c" * 32
    config_path = run_dir / f"worker-config-{launch_id}.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 2,
                "mode": "start",
                "workspace_root": context.workspace,
                "allowed_roots": list(allowed_roots),
                "shutdown_file": f"worker-shutdown-{launch_id}.request",
                "strict_runtime": True,
                "execution_mode": "authorized_agent",
                "codex_bridge_port": int(context.endpoint.rsplit(":", 1)[1]),
                "strict_agent_enabled": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ())
    monkeypatch.setenv(worker_module.CONTROL_TOKEN_ENV, "isolated-test-token")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")

    def fake_runtime(**_kwargs: object) -> tuple[object, object, object]:
        return object(), object(), context

    monkeypatch.setattr(worker_entry, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(worker_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(worker_entry, "validate_pinned_agent_definition", lambda *_args: None)
    monkeypatch.setattr(worker_module, "validate_pinned_agent_definition", lambda *_args: None)
    monkeypatch.setattr(
        worker_entry,
        "open_agent_ledger_for_manifest",
        lambda *_args, **_kwargs: object(),
    )

    def fail_agent_ledger(*_args: object, **_kwargs: object) -> object:
        raise AgentRuntimeBindingError("strict_execution_target_unavailable")

    monkeypatch.setattr(worker_module, "open_agent_ledger_for_manifest", fail_agent_ledger)
    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "OwsError" in captured.err
    raw = (run_dir / f"worker-startup-diagnostic-{launch_id}.json").read_text(encoding="utf-8")
    diagnostic = json.loads(raw)
    assert diagnostic["failure"]["stage"] == "worker_main_agent_ledger_open"
    assert diagnostic["failure"]["exception_class"] == "AgentRuntimeBindingError"
    assert diagnostic["failure"]["reason_code"] == "strict_execution_target_unavailable"
    assert str(tmp_path) not in raw


def test_worker_diagnostic_write_failure_does_not_mask_worker_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, config_path = _make_run(tmp_path)
    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ())
    monkeypatch.setattr(
        worker_module,
        "get_process_identity",
        lambda _pid: (_ for _ in ()).throw(RuntimeError("worker original failure")),
    )

    def fail_diagnostic_write(*_args: object, **_kwargs: object) -> bool:
        raise OSError("diagnostic write failure")

    monkeypatch.setattr(
        worker_diagnostics_module,
        "_write_diagnostic_exclusive",
        fail_diagnostic_write,
    )
    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "OwsError" not in captured.err
    assert "RuntimeError" in captured.err
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 1, "error_code": "RuntimeError"}
    assert not tuple(run_dir.glob("worker-startup-diagnostic-*.json"))


def test_worker_diagnostic_rejects_reparse_path_and_oversize_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, _config_path = _make_run(tmp_path)
    monkeypatch.setattr(worker_diagnostics_module, "_is_symlink_or_junction", lambda _path: True)
    reparse_diagnostic = worker_diagnostics_module.WorkerStartupDiagnostic(run_dir, mode="start")
    reparse_diagnostic.set_launch_id_from_config(f"worker-shutdown-{'d' * 32}.request")
    reparse_diagnostic.fail(RuntimeError("unsafe path secret"))
    assert not tuple(run_dir.glob("worker-startup-diagnostic-*.json"))

    monkeypatch.setattr(worker_diagnostics_module, "_is_symlink_or_junction", lambda _path: False)
    monkeypatch.setattr(worker_diagnostics_module, "_MAX_DIAGNOSTIC_BYTES", 1)
    oversized_diagnostic = worker_diagnostics_module.WorkerStartupDiagnostic(run_dir, mode="start")
    oversized_diagnostic.set_launch_id_from_config(f"worker-shutdown-{'e' * 32}.request")
    oversized_diagnostic.fail(RuntimeError("oversized payload secret"))
    assert not tuple(run_dir.glob("worker-startup-diagnostic-*.json"))


def test_worker_diagnostic_never_overwrites_existing_evidence(tmp_path: Path) -> None:
    run_dir, _config_path = _make_run(tmp_path)
    launch_id = "f" * 32
    path = run_dir / f"worker-startup-diagnostic-{launch_id}.json"
    path.write_text("preserve prior evidence", encoding="utf-8")
    diagnostic = worker_diagnostics_module.WorkerStartupDiagnostic(run_dir, mode="start")
    diagnostic.set_launch_id_from_config(f"worker-shutdown-{launch_id}.request")

    diagnostic.fail(RuntimeError("new failure"))

    assert path.read_text(encoding="utf-8") == "preserve prior evidence"


def test_safe_frames_skips_other_windows_drive_without_discarding_package_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package_root = worker_diagnostics_module._PACKAGE_ROOT
    frames = (
        (
            SimpleNamespace(
                f_code=SimpleNamespace(
                    co_filename=str(package_root / "workflows" / "worker.py"),
                    co_name="first_package_frame",
                )
            ),
            17,
        ),
        (
            SimpleNamespace(
                f_code=SimpleNamespace(
                    co_filename=r"C:\Python\Lib\external_module.py",
                    co_name="external_frame",
                )
            ),
            23,
        ),
        (
            SimpleNamespace(
                f_code=SimpleNamespace(
                    co_filename=str(package_root / "workflows" / "worker_entry.py"),
                    co_name="last_package_frame",
                )
            ),
            31,
        ),
    )
    monkeypatch.setattr(
        worker_diagnostics_module.traceback,
        "walk_tb",
        lambda _traceback: iter(frames),
    )
    secret = "frame-secret-sentinel"

    captured = worker_diagnostics_module._safe_frames(RuntimeError(secret))

    assert captured == [
        {"file": "workflows/worker.py", "function": "first_package_frame", "line": 17},
        {"file": "workflows/worker_entry.py", "function": "last_package_frame", "line": 31},
    ]
    serialized = json.dumps(captured)
    assert "C:" not in serialized
    assert str(package_root) not in serialized
    assert secret not in serialized


def test_worker_failure_log_keeps_exception_class_and_omits_exception_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, _config_path = _make_run(tmp_path)
    secret = "sk-secret-token prompt input result body"

    class FailingDBOS:
        def __init__(self, *, config: object) -> None:
            del config

        @staticmethod
        def launch() -> None:
            raise RuntimeError(secret)

        @staticmethod
        def destroy() -> None:
            return None

    monkeypatch.setattr(worker_module, "DBOS", FailingDBOS)
    monkeypatch.setattr(worker_module, "_dbos_config", lambda _path: object())
    monkeypatch.setattr(
        worker_module,
        "get_process_identity",
        lambda _pid: {
            "active": True,
            "pid": 1234,
            "parent_pid": 100,
            "creation_time_100ns": 1,
            "image_path": "python.exe",
        },
    )
    shutdown_file = run_dir / f"worker-shutdown-{'b' * 32}.request"

    with pytest.raises(RuntimeError, match="sk-secret-token"):
        worker_module.main(
            [
                "--mode",
                "start",
                "--run-dir",
                str(run_dir),
                "--shutdown-file",
                str(shutdown_file),
            ]
        )

    log_text = (run_dir / "worker-lifecycle.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in log_text.splitlines()]
    assert [event["event"] for event in events] == ["worker_bootstrap", "worker_failed"]
    assert events[-1]["reason_code"] == "dbos_launch_failed"
    assert events[-1]["exception_class"] == "RuntimeError"
    assert secret not in log_text


def test_worker_setup_failure_after_dbos_launch_has_setup_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, _config_path = _make_run(tmp_path)

    class FakeDBOS:
        def __init__(self, *, config: object) -> None:
            del config

        @staticmethod
        def launch() -> None:
            return None

        @staticmethod
        def destroy() -> None:
            return None

    def fail_event() -> object:
        raise RuntimeError("worker setup injection")

    monkeypatch.setattr(worker_module, "DBOS", FakeDBOS)
    monkeypatch.setattr(worker_module, "_dbos_config", lambda _path: object())
    monkeypatch.setattr(
        worker_module,
        "get_process_identity",
        lambda _pid: {
            "active": True,
            "pid": 1234,
            "parent_pid": 100,
            "creation_time_100ns": 1,
            "image_path": "python.exe",
        },
    )
    monkeypatch.setattr(worker_module, "threading", SimpleNamespace(Event=fail_event))

    with pytest.raises(RuntimeError, match="worker setup injection"):
        worker_module.main(["--mode", "start", "--run-dir", str(run_dir)])

    events = [
        json.loads(line)
        for line in (run_dir / "worker-lifecycle.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [event["event"] for event in events] == [
        "worker_bootstrap",
        "dbos_ready",
        "worker_failed",
    ]
    assert events[-1]["reason_code"] == "worker_setup_failed"


def test_worker_metadata_persist_failure_after_start_workflow_has_metadata_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, _config_path = _make_run(tmp_path)
    workflow_id = "01234567-89ab-4cde-8012-3456789abcde"
    started_workflows: list[str] = []

    class FakeDBOS:
        def __init__(self, *, config: object) -> None:
            del config

        @staticmethod
        def launch() -> None:
            return None

        @staticmethod
        def start_workflow(*_args: object) -> SimpleNamespace:
            started_workflows.append(workflow_id)
            return SimpleNamespace(workflow_id=workflow_id)

        @staticmethod
        def destroy() -> None:
            return None

    def fail_persist(_run_dir: Path, _manifest: dict[str, object], actual_id: str) -> None:
        assert actual_id == workflow_id
        raise OSError("worker metadata persistence injection")

    monkeypatch.setattr(worker_module, "DBOS", FakeDBOS)
    monkeypatch.setattr(worker_module, "_dbos_config", lambda _path: object())
    monkeypatch.setattr(worker_module, "_persist_workflow_id", fail_persist)
    monkeypatch.setattr(
        worker_module,
        "get_process_identity",
        lambda _pid: {
            "active": True,
            "pid": 1234,
            "parent_pid": 100,
            "creation_time_100ns": 1,
            "image_path": "python.exe",
        },
    )

    with pytest.raises(OSError, match="worker metadata persistence injection"):
        worker_module.main(["--mode", "start", "--run-dir", str(run_dir)])

    events = [
        json.loads(line)
        for line in (run_dir / "worker-lifecycle.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert started_workflows == [workflow_id]
    assert [event["event"] for event in events] == [
        "worker_bootstrap",
        "dbos_ready",
        "worker_failed",
    ]
    assert events[-1]["reason_code"] == "workflow_metadata_persist_failed"


def test_worker_records_shutdown_observed_without_result_persisted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, _config_path = _make_run(tmp_path)

    class FakeDBOS:
        def __init__(self, *, config: object) -> None:
            del config

        @staticmethod
        def launch() -> None:
            return None

        @staticmethod
        def start_workflow(*_args: object) -> SimpleNamespace:
            return SimpleNamespace(workflow_id="01234567-89ab-4cde-8012-3456789abcde")

        @staticmethod
        def destroy() -> None:
            return None

    monkeypatch.setattr(worker_module, "DBOS", FakeDBOS)
    monkeypatch.setattr(worker_module, "_dbos_config", lambda _path: object())
    monkeypatch.setattr(
        worker_module,
        "get_process_identity",
        lambda _pid: {
            "active": True,
            "pid": 1234,
            "parent_pid": 100,
            "creation_time_100ns": 1,
            "image_path": "python.exe",
        },
    )

    def shutdown_requested(*_args: object) -> object:
        raise worker_module.WorkerShutdownRequested("test-only shutdown")

    monkeypatch.setattr(worker_module, "_wait_for_result", shutdown_requested)
    shutdown_file = run_dir / f"worker-shutdown-{'c' * 32}.request"
    with pytest.raises(worker_module.WorkerShutdownRequested):
        worker_module.main(
            [
                "--mode",
                "start",
                "--run-dir",
                str(run_dir),
                "--shutdown-file",
                str(shutdown_file),
            ]
        )

    events = [
        json.loads(line)
        for line in (run_dir / "worker-lifecycle.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [event["event"] for event in events] == [
        "worker_bootstrap",
        "dbos_ready",
        "workflow_started",
        "shutdown_observed",
    ]
    assert events[-1]["reason_code"] == "shutdown_requested"
    assert not (run_dir / "result.json").exists()


def test_worker_recovery_records_attached_workflow_and_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, _config_path = _make_run(tmp_path)
    workflow_id = str(uuid.uuid4())
    manifest_path = run_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["workflow_id"] = workflow_id
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    class FakeDBOS:
        def __init__(self, *, config: object) -> None:
            del config

        @staticmethod
        def launch() -> None:
            return None

        @staticmethod
        def destroy() -> None:
            return None

    monkeypatch.setattr(worker_module, "DBOS", FakeDBOS)
    monkeypatch.setattr(worker_module, "_dbos_config", lambda _path: object())
    monkeypatch.setattr(
        worker_module,
        "get_process_identity",
        lambda _pid: {
            "active": True,
            "pid": 1234,
            "parent_pid": 100,
            "creation_time_100ns": 1,
            "image_path": "python.exe",
        },
    )
    monkeypatch.setattr(worker_module, "_wait_for_result", lambda *_args: {"recovered": True})
    shutdown_file = run_dir / f"worker-shutdown-{'d' * 32}.request"

    assert (
        worker_module.main(
            [
                "--mode",
                "recover",
                "--run-dir",
                str(run_dir),
                "--shutdown-file",
                str(shutdown_file),
            ]
        )
        == 0
    )

    events = [
        json.loads(line)
        for line in (run_dir / "worker-lifecycle.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [event["event"] for event in events] == [
        "worker_bootstrap",
        "dbos_ready",
        "workflow_recovery_attached",
        "result_persisted",
    ]
    assert all(event["workflow_id"] == workflow_id for event in events[1:])
