from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows import service as service_module
from codex_bridge.workflows.contracts import DRAFT_2020_12
from codex_bridge.workflows.diagnostic_log import append_lifecycle_event
from codex_bridge.workflows.manager import WorkflowWorkerStatus
from codex_bridge.workflows.service import (
    WorkflowConcurrencyConflict,
    WorkflowService,
    _inspect_run,
    _RequestRow,
    _verified_active_workspace,
)
from codex_bridge.workflows.strict_binding import StrictWorkflowBindingVerifier
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_manifest import (
    StrictWorkflowSnapshotWriter,
    serialize_strict_manifest_v2,
)
from codex_bridge.workflows.strict_reader_gate import (
    RunFormatVersion,
    StrictReaderGateError,
    classify_readonly,
)
from codex_bridge.workflows.strict_requests import (
    StrictWorkflowRequestInput,
    StrictWorkflowRequestStore,
)
from codex_bridge.workflows.strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableStore,
)

_WORKFLOW_ID = "22222222-2222-4222-8222-222222222222"
_RUN_ID = "run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
_CREATED_AT = datetime(2026, 11, 19, 3, 4, 5, 123456, tzinfo=UTC)
_VALID_YAML = (
    "document:\n"
    '  dsl: "1.0.3"\n'
    "  namespace: codexbridge\n"
    "  name: i5b1-reader-gate\n"
    '  version: "1.0.0"\n'
    "evaluate:\n"
    "  language: jq\n"
    "  mode: strict\n"
    "do:\n"
    "  - first:\n"
    "      call: codex-job\n"
    "      with:\n"
    '        prompt: "strict reader gate fixture"\n'
)
_LEGACY_YAML = (
    "document:\n"
    '  dsl: "1.0.3"\n'
    "  namespace: codexbridge\n"
    "  name: i5b1-legacy\n"
    '  version: "1.0.0"\n'
    "evaluate:\n"
    "  language: jq\n"
    "  mode: strict\n"
    "do:\n"
    "  - calculate:\n"
    "      call: codex-job\n"
    "      with:\n"
    '        prompt: "legacy reader gate fixture"\n'
)


class _WorkerManager:
    def __init__(self, state_root: Path, workspace: Path) -> None:
        self.state_root = state_root
        self.allowed_roots = (str(workspace),)
        self.start_calls: list[Path] = []

    def create_run_directory(self) -> Path:
        self.state_root.mkdir(parents=True, exist_ok=True)
        run_dir = self.state_root / f"run-{len(self.start_calls) + 1:032x}"
        run_dir.mkdir()
        return run_dir

    async def start_worker(
        self,
        run_dir: Path,
        *,
        mode: str,
        workspace_root: Path | None = None,
        max_live_codex_jobs: int = 1,
    ) -> object:
        assert mode == "start"
        self.start_calls.append(run_dir)
        (run_dir / "worker-entry-status.json").write_text(
            '{"state":"running","exit_code":null,"error_code":null}',
            encoding="utf-8",
        )
        return object()


@dataclass(frozen=True)
class _StrictFixture:
    state_root: Path
    workspace: Path
    run_directory: Path
    manifest: Any
    request_digest: str


def _strict_fixture(tmp_path: Path) -> _StrictFixture:
    tmp_path.mkdir(parents=True, exist_ok=True)
    state_root = tmp_path / "strict-state"
    workspace = tmp_path / "workspace"
    state_root.mkdir()
    workspace.mkdir()

    requests = StrictWorkflowRequestStore(state_root)
    requests.initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    schema = {"$schema": DRAFT_2020_12, "type": "object", "additionalProperties": False}
    definition = definitions.create(
        mutation_request_id="i5b1-definition-create-0001",
        source_yaml=_VALID_YAML,
        max_live_codex_jobs=1,
        contract={
            "contract_version": 1,
            "input_schema": schema,
            "output_schema": schema,
            "variables": [],
        },
    )
    normalized = StrictWorkflowBindingVerifier(state_root).normalize_for_definition(
        definition.definition_id, definition.revision, {}
    )

    run_directory = state_root / _RUN_ID
    run_directory.mkdir()
    binding = StrictWorkflowRunBindingInput(
        run_id=_RUN_ID,
        workflow_id=_WORKFLOW_ID,
        definition_id=definition.definition_id,
        definition_revision=definition.revision,
        contract_sha256=definition.contract_sha256,
        binding_digest=definition.binding_digest,
        normalized_input_sha256=normalized.normalized_input_sha256,
        created_at=_CREATED_AT,
    )
    StrictWorkflowVariableStore(run_directory).initialize_new_database(binding)
    manifest = StrictWorkflowSnapshotWriter(state_root, (str(workspace),)).prepare_snapshot(
        workflow_id=_WORKFLOW_ID,
        run_id=_RUN_ID,
        definition_id=definition.definition_id,
        definition_revision=definition.revision,
        workspace_root=str(workspace.resolve()),
        normalized_input=normalized,
        created_at=_CREATED_AT,
    )
    requests.reserve_strict(
        StrictWorkflowRequestInput(
            client_request_id="i5b1-request-create-0001",
            workflow_id=_WORKFLOW_ID,
            run_id=_RUN_ID,
            request_digest=manifest.request_digest,
            definition_id=manifest.definition_id,
            definition_revision=manifest.definition_revision,
            source_sha256=manifest.source_sha256,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            normalized_input_sha256=manifest.normalized_input_sha256,
            created_at=_CREATED_AT.isoformat(),
        )
    )
    return _StrictFixture(state_root, workspace, run_directory, manifest, manifest.request_digest)


def _strict_row(fixture: _StrictFixture) -> _RequestRow:
    created = _CREATED_AT.isoformat()
    return _RequestRow(
        "i5b1-request-create-0001",
        _WORKFLOW_ID,
        _RUN_ID,
        fixture.request_digest,
        "queued",
        created,
        created,
    )


def _encode_manifest(value: dict[str, Any]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _readonly_counts(database: Path) -> tuple[int, ...]:
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        return tuple(
            int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in (
                "workflow_requests",
                "workflow_request_sources",
                "workflow_request_contract_bindings",
            )
        )


async def _start_legacy_run(
    state_root: Path, workspace: Path, request_suffix: str
) -> tuple[WorkflowService, _WorkerManager, Any]:
    manager = _WorkerManager(state_root, workspace)
    service = WorkflowService(manager, codex_bridge_port=18001)
    accepted = await service.start_workflow(
        client_request_id=f"i5b1-legacy-{request_suffix}-001",
        workflow_yaml=_LEGACY_YAML,
        input_data={"answer": 4},
        workspace_root=str(workspace),
    )
    return service, manager, accepted


@pytest.mark.asyncio
async def test_legacy_v0_and_migrated_v1_keep_service_status_and_response(tmp_path: Path) -> None:
    state_v0 = tmp_path / "legacy-v0-state"
    workspace_v0 = tmp_path / "workspace-v0"
    workspace_v0.mkdir()
    service_v0, _, accepted_v0 = await _start_legacy_run(state_v0, workspace_v0, "v0")
    assert accepted_v0.status == "running"
    database_v0 = state_v0 / "requests.sqlite"
    with closing(sqlite3.connect(database_v0)) as connection:
        digest_v0 = connection.execute(
            "SELECT request_digest FROM workflow_requests WHERE run_id = ?",
            (accepted_v0.run_id,),
        ).fetchone()[0]
    row_v0 = _RequestRow(
        f"i5b1-legacy-v0-{accepted_v0.run_id[-4:]}",
        accepted_v0.workflow_id,
        accepted_v0.run_id,
        digest_v0,
        "running",
        accepted_v0.created_at,
        accepted_v0.updated_at,
    )
    assert (
        service_module._inspect_run(
            state_v0,
            row_v0,
            allowed_roots=(str(workspace_v0),),
        )._verified_workspace
        is None
    )
    assert (
        _verified_active_workspace(state_v0, row_v0, (str(workspace_v0),)) == workspace_v0.resolve()
    )
    snapshot_v0 = await service_v0.get_workflow(accepted_v0.workflow_id)
    result_v0 = await service_v0.get_result(accepted_v0.workflow_id)
    assert snapshot_v0.workflow_id == accepted_v0.workflow_id
    assert snapshot_v0.run_id == accepted_v0.run_id
    assert result_v0.workflow == snapshot_v0
    assert snapshot_v0.status == "running"
    assert result_v0.workflow.status == "running"
    assert result_v0.result is None
    assert RunFormatVersion.LEGACY_V1 is classify_readonly(
        state_v0,
        accepted_v0.run_id,
        (state_v0 / accepted_v0.run_id / "manifest.json").read_bytes(),
        expected_workflow_id=accepted_v0.workflow_id,
        expected_request_digest=digest_v0,
    )
    with closing(sqlite3.connect(database_v0)) as connection:
        assert (
            connection.execute(
                "SELECT request_digest FROM workflow_requests WHERE run_id = ?",
                (accepted_v0.run_id,),
            ).fetchone()[0]
            == digest_v0
        )

    state_v1 = tmp_path / "legacy-v1-state"
    workspace_v1 = tmp_path / "workspace-v1"
    workspace_v1.mkdir()
    service_v1, _, accepted_v1 = await _start_legacy_run(state_v1, workspace_v1, "v1")
    database_v1 = state_v1 / "requests.sqlite"
    with closing(sqlite3.connect(database_v1)) as connection:
        digest_v1 = connection.execute(
            "SELECT request_digest FROM workflow_requests WHERE run_id = ?",
            (accepted_v1.run_id,),
        ).fetchone()[0]
    StrictWorkflowRequestStore(state_v1).migrate_v0_to_v1(
        backup_path=state_v1 / "requests-before-v1.sqlite"
    )
    row_v1 = _RequestRow(
        f"i5b1-legacy-v1-{accepted_v1.run_id[-4:]}",
        accepted_v1.workflow_id,
        accepted_v1.run_id,
        digest_v1,
        "running",
        accepted_v1.created_at,
        accepted_v1.updated_at,
    )
    assert (
        _verified_active_workspace(state_v1, row_v1, (str(workspace_v1),)) == workspace_v1.resolve()
    )
    snapshot_v1 = await service_v1.get_workflow(accepted_v1.workflow_id)
    result_v1 = await service_v1.get_result(accepted_v1.workflow_id)
    assert snapshot_v1.workflow_id == accepted_v1.workflow_id
    assert snapshot_v1.run_id == accepted_v1.run_id
    assert result_v1.workflow == snapshot_v1
    assert snapshot_v1.status == "running"
    assert result_v1.workflow.status == "running"
    assert result_v1.result is None
    with closing(sqlite3.connect(database_v1)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert (
            connection.execute(
                "SELECT request_digest FROM workflow_requests WHERE run_id = ?",
                (accepted_v1.run_id,),
            ).fetchone()[0]
            == digest_v1
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM workflow_request_contract_bindings"
            ).fetchone()[0]
            == 0
        )
    assert RunFormatVersion.LEGACY_V1 is classify_readonly(
        state_v1,
        accepted_v1.run_id,
        (state_v1 / accepted_v1.run_id / "manifest.json").read_bytes(),
        expected_workflow_id=accepted_v1.workflow_id,
        expected_request_digest=digest_v1,
    )


@pytest.mark.asyncio
async def test_strict_v2_service_status_and_verified_active_workspace(tmp_path: Path) -> None:
    fixture = _strict_fixture(tmp_path)
    database = fixture.state_root / "requests.sqlite"
    main_bytes = database.read_bytes()
    counts = _readonly_counts(database)
    snapshot_bytes = {
        name: (fixture.run_directory / name).read_bytes()
        for name in ("manifest.json", "workflow.yaml", "input.json")
    }
    manifest_bytes = snapshot_bytes["manifest.json"]

    assert RunFormatVersion.STRICT_V2 is classify_readonly(
        fixture.state_root,
        _RUN_ID,
        manifest_bytes,
        expected_workflow_id=_WORKFLOW_ID,
        expected_request_digest=fixture.request_digest,
    )
    row = _strict_row(fixture)
    inspection = _inspect_run(fixture.state_root, row)
    assert inspection.status == "needs_reconciliation"
    assert inspection.worker_state == "unknown"
    assert inspection.job_id is None
    assert inspection.result is None
    assert (
        _verified_active_workspace(fixture.state_root, row, (str(fixture.workspace),))
        == fixture.workspace.resolve()
    )

    manager = _WorkerManager(fixture.state_root, fixture.workspace)
    service = WorkflowService(manager, codex_bridge_port=18001)
    snapshot = await service.get_workflow(_WORKFLOW_ID)
    result = await service.get_result(_WORKFLOW_ID)
    assert snapshot.run_id == _RUN_ID
    assert snapshot.status == "needs_reconciliation"
    assert snapshot.worker_state == "unknown"
    assert result.workflow.status == "needs_reconciliation"
    assert result.result is None
    assert database.read_bytes() == main_bytes
    assert _readonly_counts(database) == counts
    assert {
        name: (fixture.run_directory / name).read_bytes() for name in snapshot_bytes
    } == snapshot_bytes

    with pytest.raises(WorkflowConcurrencyConflict):
        await service.start_workflow(
            client_request_id="i5b1-active-probe-0001",
            workflow_yaml=_LEGACY_YAML,
            input_data={"answer": 9},
            workspace_root=str(fixture.workspace),
        )
    assert manager.start_calls == []


def test_strict_v2_admission_reuses_only_fresh_verified_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _strict_fixture(tmp_path)
    row = _strict_row(fixture)
    allowed_roots = (str(tmp_path.resolve()),)
    database = fixture.state_root / "requests.sqlite"
    database_bytes = database.read_bytes()

    inspection = service_module._inspect_run(
        fixture.state_root,
        row,
        allowed_roots=allowed_roots,
    )
    assert inspection._verified_workspace == fixture.workspace.resolve()
    assert inspection.status in service_module._ACTIVE_STATES

    without_allowed_root = service_module._inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(),
    )
    assert without_allowed_root._verified_workspace is None

    requested_workspace = tmp_path / "requested-workspace"
    requested_workspace.mkdir()
    inspect_calls = 0
    active_workspace_calls = 0
    original_inspect = service_module._inspect_run
    original_verify_workspace = service_module._verified_active_workspace

    def count_inspections(*args: Any, **kwargs: Any) -> Any:
        nonlocal inspect_calls
        inspect_calls += 1
        return original_inspect(*args, **kwargs)

    def count_workspace_fallback(*args: Any, **kwargs: Any) -> Path:
        nonlocal active_workspace_calls
        active_workspace_calls += 1
        return original_verify_workspace(*args, **kwargs)

    monkeypatch.setattr(service_module, "_inspect_run", count_inspections)
    monkeypatch.setattr(
        service_module,
        "_verified_active_workspace",
        count_workspace_fallback,
    )

    service_module._assert_strict_admission_capacity(
        fixture.state_root,
        str(requested_workspace.resolve()),
        allowed_roots,
    )
    assert inspect_calls == 1
    assert active_workspace_calls == 0
    assert database.read_bytes() == database_bytes

    service_module._assert_strict_admission_capacity(
        fixture.state_root,
        str(requested_workspace.resolve()),
        allowed_roots,
    )
    assert inspect_calls == 2
    assert active_workspace_calls == 0
    assert database.read_bytes() == database_bytes

    definition_path = fixture.run_directory / "workflow.yaml"
    definition_bytes = definition_path.read_bytes()
    try:
        definition_path.write_bytes(definition_bytes + b"\n# tampered\n")
        tampered = service_module._inspect_run(
            fixture.state_root,
            row,
            allowed_roots=allowed_roots,
        )
        assert tampered._verified_workspace is None
        with pytest.raises(WorkflowConcurrencyConflict):
            service_module._assert_strict_admission_capacity(
                fixture.state_root,
                str(requested_workspace.resolve()),
                allowed_roots,
            )
        with pytest.raises(WorkflowConcurrencyConflict):
            service_module._assert_strict_admission_capacity(
                fixture.state_root,
                str(requested_workspace.resolve()),
                allowed_roots,
                promote_terminal_states=True,
                request_schema_version=1,
            )
    finally:
        definition_path.write_bytes(definition_bytes)

    assert inspect_calls == 5
    assert active_workspace_calls == 2
    assert database.read_bytes() == database_bytes


def test_post_capacity_scan_persists_authoritative_v2_prestart_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _strict_fixture(tmp_path)
    requests = StrictWorkflowRequestStore(fixture.state_root)
    requests.update_state(_RUN_ID, "running")
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"failed","exit_code":1,"error_code":"missing_workflows_extra"}',
        encoding="utf-8",
    )
    row = replace(_strict_row(fixture), state="running")
    projected = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(str(tmp_path.resolve()),),
    )
    assert projected.status == "failed_to_start"
    assert projected._strict_verified is True
    assert projected._verified_request_binding is not None

    requested_workspace = tmp_path / "requested-workspace"
    requested_workspace.mkdir()
    calls = 0
    original_inspect = service_module._inspect_run

    def count_inspections(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return original_inspect(*args, **kwargs)

    monkeypatch.setattr(service_module, "_inspect_run", count_inspections)

    service_module._assert_strict_admission_capacity(
        fixture.state_root,
        str(requested_workspace),
        (str(tmp_path.resolve()),),
    )
    assert requests.read_binding(_RUN_ID).state == "running"

    service_module._assert_strict_admission_capacity(
        fixture.state_root,
        str(requested_workspace),
        (str(tmp_path.resolve()),),
        promote_terminal_states=True,
        request_schema_version=1,
    )
    assert requests.read_binding(_RUN_ID).state == "failed_to_start"
    assert calls == 2

    service_module._assert_strict_admission_capacity(
        fixture.state_root,
        str(requested_workspace),
        (str(tmp_path.resolve()),),
        promote_terminal_states=True,
        request_schema_version=1,
    )
    assert calls == 2


def test_post_capacity_scan_does_not_promote_when_allowed_root_verification_fails(
    tmp_path: Path,
) -> None:
    fixture = _strict_fixture(tmp_path)
    requests = StrictWorkflowRequestStore(fixture.state_root)
    requests.update_state(_RUN_ID, "running")
    requested_workspace = tmp_path / "requested-workspace"
    requested_workspace.mkdir()

    with pytest.raises(WorkflowConcurrencyConflict):
        service_module._assert_strict_admission_capacity(
            fixture.state_root,
            str(requested_workspace),
            (),
            promote_terminal_states=True,
            request_schema_version=1,
        )

    assert requests.read_binding(_RUN_ID).state == "running"


@pytest.mark.asyncio
async def test_strict_saved_post_uses_terminal_sync_inside_new_request_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _strict_fixture(tmp_path)
    requests = StrictWorkflowRequestStore(fixture.state_root)
    requests.update_state(_RUN_ID, "running")
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"failed","exit_code":1,"error_code":"missing_workflows_extra"}',
        encoding="utf-8",
    )
    requested_workspace = tmp_path / "requested-workspace"
    requested_workspace.mkdir()
    manager = _WorkerManager(fixture.state_root, fixture.workspace)
    manager.allowed_roots = (str(tmp_path.resolve()),)
    manager.enable_isolated_strict_runtime = True
    manager._enable_isolated_strict_codex_jobs = True
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_isolated_strict_codex_jobs=True,
    )
    capacity_options: list[dict[str, Any]] = []
    original_capacity_check = service_module._assert_strict_admission_capacity

    def stop_after_capacity_check(*args: Any, **kwargs: Any) -> None:
        capacity_options.append(dict(kwargs))
        original_capacity_check(*args, **kwargs)
        raise WorkflowConcurrencyConflict("test stops before new run allocation")

    monkeypatch.setattr(
        service_module,
        "_assert_strict_admission_capacity",
        stop_after_capacity_check,
    )

    with pytest.raises(WorkflowConcurrencyConflict):
        await service.start_saved_workflow(
            repository=StrictWorkflowDefinitionRepository(fixture.state_root),
            definition_id=fixture.manifest.definition_id,
            revision=fixture.manifest.definition_revision,
            client_request_id="p4a-strict-new-request-0001",
            input_data={},
            workspace_root=str(requested_workspace.resolve()),
        )

    assert capacity_options == [
        {
            "promote_terminal_states": True,
            "request_schema_version": 1,
            "worker_manager": manager,
        }
    ]
    assert requests.read_binding(_RUN_ID).state == "failed_to_start"
    assert manager.start_calls == []


@pytest.mark.asyncio
async def test_existing_strict_request_replay_skips_admission_writer_and_worker_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _strict_fixture(tmp_path)
    requests = StrictWorkflowRequestStore(fixture.state_root)
    requests.update_state(_RUN_ID, "running")
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"failed","exit_code":1,"error_code":"missing_workflows_extra"}',
        encoding="utf-8",
    )
    manager = _WorkerManager(fixture.state_root, fixture.workspace)
    manager.allowed_roots = (str(tmp_path.resolve()),)
    manager.enable_isolated_strict_runtime = True
    manager._enable_isolated_strict_codex_jobs = True
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_isolated_strict_codex_jobs=True,
    )

    def admission_writer_must_not_run(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("an existing request replay must not enter new-request admission")

    monkeypatch.setattr(
        service_module,
        "_assert_strict_admission_capacity",
        admission_writer_must_not_run,
    )
    replayed = await service.start_saved_workflow(
        repository=StrictWorkflowDefinitionRepository(fixture.state_root),
        definition_id=fixture.manifest.definition_id,
        revision=fixture.manifest.definition_revision,
        client_request_id="i5b1-request-create-0001",
        input_data={},
        workspace_root=str(fixture.workspace.resolve()),
    )

    assert replayed.run_id == _RUN_ID
    assert replayed.status == "failed_to_start"
    assert requests.read_binding(_RUN_ID).state == "running"
    assert manager.start_calls == []


def test_inconsistent_strict_snapshot_keeps_workspace_conflict(tmp_path: Path) -> None:
    fixture = _strict_fixture(tmp_path)
    with sqlite3.connect(fixture.run_directory / "variables.sqlite") as connection:
        connection.execute(
            "UPDATE run_binding SET normalized_input_sha256 = ? WHERE run_id = ?",
            ("f" * 64, _RUN_ID),
        )

    with pytest.raises(WorkflowConcurrencyConflict):
        _verified_active_workspace(
            fixture.state_root,
            _strict_row(fixture),
            (str(fixture.workspace),),
        )


@pytest.mark.parametrize(
    "version_mode",
    ["missing", "one", "other", "boolean", "null", "string"],
)
def test_strict_binding_never_falls_back_for_bad_manifest_version(
    tmp_path: Path, version_mode: str
) -> None:
    fixture = _strict_fixture(tmp_path)
    manifest = fixture.manifest.to_dict()
    if version_mode == "missing":
        manifest.pop("run_format_version")
    elif version_mode == "one":
        manifest["run_format_version"] = 1
    elif version_mode == "other":
        manifest["run_format_version"] = 7
    elif version_mode == "boolean":
        manifest["run_format_version"] = True
    elif version_mode == "null":
        manifest["run_format_version"] = None
    else:
        manifest["run_format_version"] = "2"

    with pytest.raises(StrictReaderGateError) as error:
        classify_readonly(
            fixture.state_root,
            _RUN_ID,
            _encode_manifest(manifest),
            expected_workflow_id=_WORKFLOW_ID,
            expected_request_digest=fixture.request_digest,
        )
    assert str(error.value) == "NEEDS_RECONCILIATION"
    assert error.value.reason_code == "NEEDS_RECONCILIATION"
    (fixture.run_directory / "manifest.json").write_bytes(_encode_manifest(manifest))
    inspection = _inspect_run(fixture.state_root, _strict_row(fixture))
    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


@pytest.mark.parametrize("bad_payload", [b"{", b"[]", b'{"x":1,"x":2}'])
def test_malformed_non_object_and_duplicate_key_manifest_fail_closed(
    tmp_path: Path, bad_payload: bytes
) -> None:
    fixture = _strict_fixture(tmp_path)
    with pytest.raises(StrictReaderGateError) as error:
        classify_readonly(
            fixture.state_root,
            _RUN_ID,
            bad_payload,
            expected_workflow_id=_WORKFLOW_ID,
            expected_request_digest=fixture.request_digest,
        )
    assert str(error.value) == "NEEDS_RECONCILIATION"
    (fixture.run_directory / "manifest.json").write_bytes(bad_payload)
    inspection = _inspect_run(fixture.state_root, _strict_row(fixture))
    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


def test_version_two_without_binding_and_v1_corruption_fail_closed(tmp_path: Path) -> None:
    fixture = _strict_fixture(tmp_path)
    database = fixture.state_root / "requests.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "DELETE FROM workflow_request_contract_bindings WHERE run_id = ?", (_RUN_ID,)
        )
        connection.commit()
    with pytest.raises(StrictReaderGateError):
        classify_readonly(
            fixture.state_root,
            _RUN_ID,
            serialize_strict_manifest_v2(fixture.manifest),
            expected_workflow_id=_WORKFLOW_ID,
            expected_request_digest=fixture.request_digest,
        )
    missing_binding_inspection = _inspect_run(fixture.state_root, _strict_row(fixture))
    assert missing_binding_inspection.status == "needs_reconciliation"
    assert missing_binding_inspection.result is None

    corrupt = _strict_fixture(tmp_path / "corrupt")
    with closing(sqlite3.connect(corrupt.state_root / "requests.sqlite")) as connection:
        connection.execute(
            "UPDATE workflow_requests SET request_digest = ? WHERE run_id = ?",
            ("x" * 64, _RUN_ID),
        )
        connection.commit()
    with pytest.raises(StrictReaderGateError):
        classify_readonly(
            corrupt.state_root,
            _RUN_ID,
            serialize_strict_manifest_v2(corrupt.manifest),
            expected_workflow_id=_WORKFLOW_ID,
            expected_request_digest=corrupt.request_digest,
        )
    corrupt_inspection = _inspect_run(corrupt.state_root, _strict_row(corrupt))
    assert corrupt_inspection.status == "needs_reconciliation"
    assert corrupt_inspection.result is None


@pytest.mark.parametrize("corruption", ["unknown_version", "missing_binding_table", "bad_revision"])
def test_unknown_or_inconsistent_v1_database_fails_closed(tmp_path: Path, corruption: str) -> None:
    fixture = _strict_fixture(tmp_path)
    database = fixture.state_root / "requests.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        if corruption == "unknown_version":
            connection.execute("PRAGMA user_version=9")
        elif corruption == "missing_binding_table":
            connection.execute("DROP TABLE workflow_request_contract_bindings")
        else:
            connection.execute(
                "UPDATE workflow_request_contract_bindings "
                "SET definition_revision = 99 WHERE run_id = ?",
                (_RUN_ID,),
            )
        connection.commit()
    with pytest.raises(StrictReaderGateError):
        classify_readonly(
            fixture.state_root,
            _RUN_ID,
            serialize_strict_manifest_v2(fixture.manifest),
            expected_workflow_id=_WORKFLOW_ID,
            expected_request_digest=fixture.request_digest,
        )
    inspection = _inspect_run(fixture.state_root, _strict_row(fixture))
    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None


@pytest.mark.asyncio
async def test_v0_illicit_binding_and_missing_database_fail_closed(tmp_path: Path) -> None:
    state_root = tmp_path / "legacy-state"
    workspace = tmp_path / "legacy-workspace"
    workspace.mkdir()
    _, _, accepted = await _start_legacy_run(state_root, workspace, "illicit")
    manifest = (state_root / accepted.run_id / "manifest.json").read_bytes()
    with closing(sqlite3.connect(state_root / "requests.sqlite")) as connection:
        request_digest = connection.execute(
            "SELECT request_digest FROM workflow_requests WHERE run_id = ?",
            (accepted.run_id,),
        ).fetchone()[0]
    with closing(sqlite3.connect(state_root / "requests.sqlite")) as connection:
        connection.execute("CREATE TABLE workflow_request_contract_bindings (run_id TEXT)")
        connection.commit()
    with pytest.raises(StrictReaderGateError):
        classify_readonly(
            state_root,
            accepted.run_id,
            manifest,
            expected_workflow_id=accepted.workflow_id,
            expected_request_digest=request_digest,
        )
    row = _RequestRow(
        "i5b1-legacy-illicit-001",
        accepted.workflow_id,
        accepted.run_id,
        request_digest,
        "running",
        accepted.created_at,
        accepted.updated_at,
    )
    inspection = _inspect_run(state_root, row)
    assert inspection.status == "needs_reconciliation"
    assert inspection.result is None

    missing_root = tmp_path / "missing-state"
    missing_root.mkdir()
    with pytest.raises(StrictReaderGateError):
        classify_readonly(
            missing_root,
            _RUN_ID,
            b"{}",
            expected_workflow_id=_WORKFLOW_ID,
            expected_request_digest="a" * 64,
        )
    assert not (missing_root / "requests.sqlite").exists()


def test_strict_identity_mismatch_and_error_redaction(tmp_path: Path) -> None:
    fixture = _strict_fixture(tmp_path)
    with pytest.raises(StrictReaderGateError) as error:
        classify_readonly(
            fixture.state_root,
            _RUN_ID,
            serialize_strict_manifest_v2(fixture.manifest),
            expected_workflow_id="33333333-3333-4333-8333-333333333333",
            expected_request_digest=fixture.request_digest,
        )
    assert str(error.value) == "NEEDS_RECONCILIATION"
    assert "strict reader gate fixture" not in str(error.value)

    bad_manifest = fixture.manifest.to_dict()
    bad_manifest["run_format_version"] = "private-input-sentinel"
    bad_manifest["prompt"] = "private-prompt-sentinel"
    with pytest.raises(StrictReaderGateError) as redacted:
        classify_readonly(
            fixture.state_root,
            _RUN_ID,
            _encode_manifest(bad_manifest),
            expected_workflow_id=_WORKFLOW_ID,
            expected_request_digest=fixture.request_digest,
        )
    assert str(redacted.value) == "NEEDS_RECONCILIATION"
    assert "private-input-sentinel" not in str(redacted.value)
    assert "private-prompt-sentinel" not in str(redacted.value)


@pytest.mark.parametrize(
    "scenario",
    [
        None,
        "allowed_roots_added",
        "allowed_roots_reordered",
        "allowed_roots_replaced",
        "unknown_spawn",
        "exit_mismatch",
        "dbos_sidecar",
        "extra_config",
        "worker_lifecycle",
        "identity_file",
        "invalid_error_code",
        "live_manager",
        "saved_roots_not_list",
        "saved_roots_non_string",
        "saved_roots_relative",
        "saved_roots_empty",
        "saved_roots_empty_item",
        "saved_roots_parent_traversal",
        "saved_roots_not_directory",
        "saved_roots_workspace_outside",
        "current_roots_workspace_outside",
        "workspace_mismatch",
    ],
)
def test_strict_prestart_failure_requires_and_accepts_positive_exit_evidence(
    tmp_path: Path,
    scenario: str | None,
) -> None:
    fixture = _strict_fixture(tmp_path)
    launch_id = "b" * 32
    pid = 24568
    manifest = fixture.manifest
    run_dir = fixture.run_directory
    workspace_root = str(fixture.workspace.resolve())
    saved_allowed_roots: object = [workspace_root]
    inspection_allowed_roots = (str(fixture.workspace),)
    outside_root = tmp_path / "outside-root"
    outside_root.mkdir()

    if scenario == "allowed_roots_added":
        saved_roots = [workspace_root]
        for index in range(6):
            root = tmp_path / f"saved-root-{index}"
            root.mkdir()
            saved_roots.append(str(root.resolve()))
        added_root = tmp_path / "added-root"
        added_root.mkdir()
        saved_allowed_roots = saved_roots
        inspection_allowed_roots = (*saved_roots, str(added_root.resolve()))
    elif scenario == "allowed_roots_reordered":
        other_root = tmp_path / "other-root"
        other_root.mkdir()
        saved_allowed_roots = [workspace_root, str(other_root.resolve())]
        inspection_allowed_roots = tuple(reversed(saved_allowed_roots))
    elif scenario == "allowed_roots_replaced":
        saved_root = tmp_path / "saved-root"
        current_root = tmp_path / "current-root"
        saved_root.mkdir()
        current_root.mkdir()
        saved_allowed_roots = [workspace_root, str(saved_root.resolve())]
        inspection_allowed_roots = (workspace_root, str(current_root.resolve()))
    elif scenario == "saved_roots_not_list":
        saved_allowed_roots = workspace_root
    elif scenario == "saved_roots_non_string":
        saved_allowed_roots = [workspace_root, 7]
    elif scenario == "saved_roots_relative":
        saved_allowed_roots = [workspace_root, "relative-root"]
    elif scenario == "saved_roots_empty":
        saved_allowed_roots = []
    elif scenario == "saved_roots_empty_item":
        saved_allowed_roots = [workspace_root, ""]
    elif scenario == "saved_roots_parent_traversal":
        traversing_root = fixture.workspace.parent / ".." / fixture.workspace.name
        saved_allowed_roots = [workspace_root, str(traversing_root)]
    elif scenario == "saved_roots_not_directory":
        not_a_directory = tmp_path / "not-a-directory.txt"
        not_a_directory.write_text("file", encoding="utf-8")
        saved_allowed_roots = [workspace_root, str(not_a_directory.resolve())]
    elif scenario == "saved_roots_workspace_outside":
        saved_allowed_roots = [str(outside_root.resolve())]
    elif scenario == "current_roots_workspace_outside":
        inspection_allowed_roots = (str(outside_root.resolve()),)

    (run_dir / "worker-entry-status.json").write_text(
        '{"state":"failed","exit_code":1,"error_code":"OwsError"}',
        encoding="utf-8",
    )
    worker_config = {
        "version": 2,
        "mode": "start",
        "workspace_root": manifest.workspace_root,
        "allowed_roots": saved_allowed_roots,
        "shutdown_file": f"worker-shutdown-{launch_id}.request",
        "strict_runtime": True,
        "execution_mode": "authorized_codex",
        "codex_bridge_port": 18001,
    }
    if scenario == "workspace_mismatch":
        worker_config["workspace_root"] = str(fixture.workspace.parent.resolve())
    (run_dir / f"worker-config-{launch_id}.json").write_text(
        json.dumps(worker_config),
        encoding="utf-8",
    )
    events = (
        ("worker_launch_requested", {"mode": "start"}),
        ("worker_spawn_succeeded", {"mode": "start", "pid": pid}),
        (
            "worker_exited",
            {
                "mode": "start",
                "pid": pid,
                "returncode": 1,
                "shutdown_requested": False,
                "state": "failed",
            },
        ),
    )
    for event, extra in events:
        assert append_lifecycle_event(
            run_dir,
            source="bridge",
            event=event,
            run_id=manifest.run_id,
            workflow_id=manifest.workflow_id,
            launch_id=launch_id,
            **extra,
        )
    if scenario == "unknown_spawn":
        assert append_lifecycle_event(
            run_dir,
            source="bridge",
            event="worker_spawn_outcome_unknown",
            run_id=manifest.run_id,
            workflow_id=manifest.workflow_id,
            launch_id=launch_id,
            mode="start",
            reason_code="spawn_exception_outcome_unknown",
            exception_class="RuntimeError",
        )
    elif scenario == "exit_mismatch":
        (run_dir / "worker-entry-status.json").write_text(
            '{"state":"failed","exit_code":2,"error_code":"OwsError"}',
            encoding="utf-8",
        )
    elif scenario == "dbos_sidecar":
        (run_dir / "dbos.sqlite-wal").write_bytes(b"pending")
    elif scenario == "extra_config":
        (run_dir / f"worker-config-{'c' * 32}.json").write_text("{}", encoding="utf-8")
    elif scenario == "worker_lifecycle":
        (run_dir / "worker-lifecycle.jsonl").write_text("", encoding="utf-8")
    elif scenario == "identity_file":
        (run_dir / "start-worker-identity.json").write_text("{}", encoding="utf-8")
    elif scenario == "invalid_error_code":
        (run_dir / "worker-entry-status.json").write_text(
            '{"state":"failed","exit_code":1,"error_code":"private error"}',
            encoding="utf-8",
        )
    worker_status = (
        WorkflowWorkerStatus(
            run_id=manifest.run_id,
            state="running",
            pid=pid,
            returncode=None,
        )
        if scenario == "live_manager"
        else None
    )
    StrictWorkflowRequestStore(fixture.state_root).update_state(
        manifest.run_id, "needs_reconciliation"
    )
    row = replace(_strict_row(fixture), state="needs_reconciliation")

    inspection = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=inspection_allowed_roots,
        worker_status=worker_status,
    )

    if scenario in {
        None,
        "allowed_roots_added",
        "allowed_roots_reordered",
        "allowed_roots_replaced",
    }:
        assert inspection.status == "failed_to_start"
        assert inspection.worker_state == "failed"
        assert inspection._strict_metadata is not None
        assert inspection._strict_metadata.reason_code == "strict_execution_invalid"
    else:
        assert inspection.status == "needs_reconciliation"


def test_live_manager_does_not_promote_reconciliation_row_to_starting(tmp_path: Path) -> None:
    fixture = _strict_fixture(tmp_path)
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"running","exit_code":null,"error_code":null}',
        encoding="utf-8",
    )
    row = replace(_strict_row(fixture), state="needs_reconciliation")
    live_status = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=24568,
        returncode=None,
    )

    inspection = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(str(fixture.workspace),),
        worker_status=live_status,
    )

    assert inspection.status == "needs_reconciliation"


def _write_worker_start_evidence(fixture: _StrictFixture, *, entry_status: str | None) -> None:
    if entry_status is not None:
        (fixture.run_directory / "worker-entry-status.json").write_text(
            entry_status,
            encoding="utf-8",
        )
    (fixture.run_directory / "start-worker.json").write_text(
        json.dumps(
            {
                "workflow_id": fixture.manifest.workflow_id,
                "run_dir": str(fixture.run_directory),
                "mode": "start",
                "pid": 24568,
                "creation_time_100ns": 123456,
                "image_path": "isolated-worker.exe",
            }
        ),
        encoding="utf-8",
    )


def _write_dbos_status(fixture: _StrictFixture, status: str) -> None:
    with sqlite3.connect(fixture.run_directory / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, ?)",
            (fixture.manifest.workflow_id, status),
        )


@pytest.mark.parametrize("dbos_status", ["PENDING", "RUNNING"])
def test_dbos_backed_running_projection_keeps_existing_row_and_manager_independence(
    tmp_path: Path,
    dbos_status: str,
) -> None:
    fixture = _strict_fixture(tmp_path)
    row = replace(_strict_row(fixture), state="needs_reconciliation")
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"running","exit_code":null,"error_code":null}',
        encoding="utf-8",
    )
    _write_worker_start_evidence(fixture, entry_status=None)
    _write_dbos_status(fixture, dbos_status)

    inspection = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(str(fixture.workspace),),
    )

    assert inspection.status == "running"


def test_dbos_pending_without_startup_evidence_keeps_existing_projection(
    tmp_path: Path,
) -> None:
    fixture = _strict_fixture(tmp_path)
    row = replace(_strict_row(fixture), state="needs_reconciliation")
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"running","exit_code":null,"error_code":null}',
        encoding="utf-8",
    )
    _write_dbos_status(fixture, "PENDING")

    inspection = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(str(fixture.workspace),),
    )

    assert inspection.status == "starting"


def test_startup_seen_running_with_live_manager_ignores_stale_row_state(
    tmp_path: Path,
) -> None:
    fixture = _strict_fixture(tmp_path)
    row = replace(_strict_row(fixture), state="needs_reconciliation")
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"running","exit_code":null,"error_code":null}',
        encoding="utf-8",
    )
    _write_worker_start_evidence(fixture, entry_status=None)
    live_status = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=24568,
        returncode=None,
    )

    inspection = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(str(fixture.workspace),),
        worker_status=live_status,
    )

    assert inspection.status == "starting"


@pytest.mark.parametrize(
    ("entry_status", "has_dbos_sidecar", "manager_live", "expected_status"),
    [
        (
            '{"state":"running","exit_code":null,"error_code":null}',
            False,
            True,
            "starting",
        ),
        (None, False, True, "starting"),
        (
            '{"state":"running","exit_code":1,"error_code":"OwsError"}',
            False,
            True,
            "needs_reconciliation",
        ),
        (
            '{"state":"failed","exit_code":1,"error_code":"OwsError"}',
            False,
            True,
            "needs_reconciliation",
        ),
        (
            '{"state":"running","exit_code":null,"error_code":null}',
            True,
            True,
            "needs_reconciliation",
        ),
        (
            '{"state":"running","exit_code":null,"error_code":null}',
            False,
            False,
            "needs_reconciliation",
        ),
    ],
)
def test_pre_dbos_pending_requires_live_worker_and_consistent_evidence(
    tmp_path: Path,
    entry_status: str | None,
    has_dbos_sidecar: bool,
    manager_live: bool,
    expected_status: str,
) -> None:
    fixture = _strict_fixture(tmp_path)
    row = replace(_strict_row(fixture), state="starting")
    if entry_status is not None:
        (fixture.run_directory / "worker-entry-status.json").write_text(
            entry_status,
            encoding="utf-8",
        )
    if has_dbos_sidecar:
        (fixture.run_directory / "dbos.sqlite-wal").write_bytes(b"uncommitted")
    worker_status = (
        WorkflowWorkerStatus(
            run_id=row.run_id,
            state="running",
            pid=24568,
            returncode=None,
        )
        if manager_live
        else None
    )

    inspection = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(str(fixture.workspace),),
        worker_status=worker_status,
    )

    assert inspection.status == expected_status


def test_pre_dbos_pending_rejects_verified_variable_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    fixture = _strict_fixture(tmp_path)
    row = replace(_strict_row(fixture), state="starting")
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"running","exit_code":null,"error_code":null}',
        encoding="utf-8",
    )
    live_status = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=24568,
        returncode=None,
    )
    verify = service_module.verify_strict_reserved_readonly

    def verify_with_mutation(*args: Any, **kwargs: Any) -> Any:
        result = verify(*args, **kwargs)
        assert result is not None
        return replace(result, mutation_count=1)

    monkeypatch.setattr(service_module, "verify_strict_reserved_readonly", verify_with_mutation)

    inspection = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(str(fixture.workspace),),
        worker_status=live_status,
    )

    assert inspection.status == "needs_reconciliation"


def test_pre_dbos_pending_rejects_codex_job_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    fixture = _strict_fixture(tmp_path)
    row = replace(_strict_row(fixture), state="starting")
    (fixture.run_directory / "worker-entry-status.json").write_text(
        '{"state":"running","exit_code":null,"error_code":null}',
        encoding="utf-8",
    )
    (fixture.run_directory / "codex_jobs.sqlite").write_bytes(b"validated by fixture seam")
    live_status = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=24568,
        returncode=None,
    )
    monkeypatch.setattr(
        service_module,
        "_read_codex_jobs",
        lambda *_args, **_kwargs: (
            (
                {
                    "job_id": "job-i206-started",
                    "task_identity": "first",
                    "state": "RUNNING",
                    "thread_id": None,
                    "turn_id": None,
                },
            ),
            False,
        ),
    )

    inspection = _inspect_run(
        fixture.state_root,
        row,
        allowed_roots=(str(fixture.workspace),),
        worker_status=live_status,
    )

    assert inspection.status == "needs_reconciliation"
