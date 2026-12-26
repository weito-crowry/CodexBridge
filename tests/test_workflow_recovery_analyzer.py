from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from codex_bridge.workflows.agent_contracts import (
    AgentError,
    AgentRequest,
    AgentResult,
    PreparedProviderRequest,
    TargetContext,
)
from codex_bridge.workflows.contracts import DRAFT_2020_12, sha256_json
from codex_bridge.workflows.execution_checkpoints import (
    EvidenceReference,
    ExecutionCheckpointRunBinding,
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
    VersionedControlPayload,
)
from codex_bridge.workflows.recovery_agent_reparse import reparse_saved_agent_text
from codex_bridge.workflows.recovery_analyzer import (
    RecoveryAnalyzer,
    _RunReadContext,
    _verify_evidence_reference,
)
from codex_bridge.workflows.recovery_dbos_reader import RecoveryDBOSReader
from codex_bridge.workflows.strict_binding import StrictWorkflowBindingVerifier
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_manifest import StrictWorkflowSnapshotWriter
from codex_bridge.workflows.strict_requests import (
    StrictWorkflowRequestInput,
    StrictWorkflowRequestStore,
)
from codex_bridge.workflows.strict_variable_mutations import (
    MutationContext,
    StrictWorkflowVariableMutationStore,
)
from codex_bridge.workflows.strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableStore,
)

_SOURCE = (
    "document:\n"
    '  dsl: "1.0.3"\n'
    "  namespace: codexbridge\n"
    "  name: recovery-analyzer-test\n"
    '  version: "1.0.0"\n'
    "evaluate:\n"
    "  language: jq\n"
    "  mode: strict\n"
    "do:\n"
    "  - first:\n"
    "      set: {ok: true}\n"
)


@dataclass(frozen=True)
class _StrictRun:
    state_root: Path
    run_directory: Path
    manifest: dict[str, Any]
    workspace: Path
    contract: Any


def _strict_run(tmp_path: Path) -> _StrictRun:
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir()
    workspace.mkdir()
    created_at = datetime(2026, 12, 26, 4, 5, 6, tzinfo=UTC)
    request_store = StrictWorkflowRequestStore(state_root)
    request_store.initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    object_schema: dict[str, object] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    contract_value = {
        "contract_version": 1,
        "input_schema": dict(object_schema),
        "output_schema": dict(object_schema),
        "variables": [
            {
                "declaration_id": "counter",
                "name": "counter",
                "owner_scope": "workflow",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 0,
            }
        ],
    }
    definition = definitions.create(
        mutation_request_id="recovery-definition-0001",
        source_yaml=_SOURCE,
        max_live_codex_jobs=1,
        contract=contract_value,
    )
    normalized = StrictWorkflowBindingVerifier(state_root).normalize_for_definition(
        definition.definition_id,
        definition.revision,
        {},
    )
    run_id = f"run-{uuid4().hex}"
    workflow_id = str(uuid4())
    run_directory = state_root / run_id
    run_directory.mkdir()
    binding = StrictWorkflowRunBindingInput(
        run_id=run_id,
        workflow_id=workflow_id,
        definition_id=definition.definition_id,
        definition_revision=definition.revision,
        contract_sha256=definition.contract_sha256,
        binding_digest=definition.binding_digest,
        normalized_input_sha256=normalized.normalized_input_sha256,
        created_at=created_at,
    )
    StrictWorkflowVariableStore(run_directory).initialize_new_database(binding)
    manifest = StrictWorkflowSnapshotWriter(state_root, (str(workspace),)).prepare_snapshot(
        workflow_id=workflow_id,
        run_id=run_id,
        definition_id=definition.definition_id,
        definition_revision=definition.revision,
        workspace_root=str(workspace.resolve()),
        normalized_input=normalized,
        created_at=created_at,
    )
    request_store.reserve_strict(
        StrictWorkflowRequestInput(
            client_request_id="recovery-request-0001",
            workflow_id=manifest.workflow_id,
            run_id=manifest.run_id,
            request_digest=manifest.request_digest,
            definition_id=manifest.definition_id,
            definition_revision=manifest.definition_revision,
            source_sha256=manifest.source_sha256,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            normalized_input_sha256=manifest.normalized_input_sha256,
            created_at=created_at.isoformat(),
        )
    )
    mutations = StrictWorkflowVariableMutationStore(run_directory, binding, definition.contract)
    mutations.apply(
        MutationContext(
            node_path="/do/0/first",
            iteration_vector=(),
            frame_id="workflow-root",
            mutation_ordinal=0,
        ),
        "counter",
        "initialize",
        expected_before_version=0,
        expected_before_digest=None,
    )
    return _StrictRun(
        state_root,
        run_directory,
        manifest.to_dict(),
        workspace,
        definition.contract,
    )


def _write_dbos(run: _StrictRun, *, status: str) -> None:
    database = run.run_directory / "dbos.sqlite"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(
            """
            CREATE TABLE workflow_status (
                workflow_uuid TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                name TEXT NOT NULL,
                parent_workflow_id TEXT,
                serialization TEXT
            );
            CREATE TABLE workflow_output (
                workflow_uuid TEXT PRIMARY KEY,
                output TEXT,
                error TEXT
            );
            CREATE TABLE operation_outputs (
                workflow_uuid TEXT NOT NULL,
                function_id INTEGER NOT NULL,
                function_name TEXT NOT NULL,
                output TEXT,
                error TEXT,
                child_workflow_id TEXT,
                serialization TEXT,
                PRIMARY KEY (workflow_uuid, function_id)
            );
            PRAGMA user_version=1;
            """
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, ?, ?, NULL, ?)",
            (run.manifest["workflow_id"], status, "recovery-test", "py_pickle"),
        )
        connection.execute(
            "INSERT INTO workflow_output VALUES (?, ?, NULL)",
            (run.manifest["workflow_id"], "opaque-output-sentinel"),
        )
        connection.executemany(
            "INSERT INTO operation_outputs VALUES (?, ?, ?, ?, NULL, NULL, ?)",
            [
                (
                    run.manifest["workflow_id"],
                    item,
                    f"step-{item}",
                    f"opaque-pickle-{item}",
                    "py_pickle",
                )
                for item in range(5)
            ],
        )
        connection.commit()
    finally:
        connection.close()


def _logical_snapshot(
    database: Path,
) -> tuple[tuple[str, str | None, tuple[tuple[Any, ...], ...]], ...]:
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        names = connection.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        result = []
        for name, sql in names:
            rows = connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
            result.append((name, sql, tuple(tuple(row) for row in rows)))
        return tuple(result)
    finally:
        connection.close()


def test_dbos_reader_pages_stably_and_keeps_opaque_result_unread() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "dbos.sqlite"
        connection = sqlite3.connect(database)
        try:
            connection.executescript(
                """
                CREATE TABLE workflow_status (
                    workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL, name TEXT NOT NULL,
                    parent_workflow_id TEXT, serialization TEXT
                );
                CREATE TABLE workflow_output (
                    workflow_uuid TEXT PRIMARY KEY, output TEXT, error TEXT
                );
                CREATE TABLE operation_outputs (
                    workflow_uuid TEXT NOT NULL, function_id INTEGER NOT NULL,
                    function_name TEXT NOT NULL, output TEXT, error TEXT,
                    child_workflow_id TEXT, serialization TEXT,
                    PRIMARY KEY (workflow_uuid, function_id)
                );
                INSERT INTO workflow_status VALUES (
                    'exact-workflow', 'RUNNING', 'root', NULL, 'py_pickle'
                );
                """
            )
            connection.executemany(
                "INSERT INTO operation_outputs VALUES (?, ?, ?, ?, NULL, NULL, ?)",
                [("exact-workflow", i, f"step-{i}", f"opaque-{i}", "py_pickle") for i in range(5)],
            )
            connection.commit()
        finally:
            connection.close()
        reader = RecoveryDBOSReader(root)
        status = reader.read_workflow("exact-workflow")
        first = reader.list_operations("exact-workflow", limit=2, offset=0)
        second = reader.list_operations("exact-workflow", limit=2, offset=2)
        final = reader.list_operations("exact-workflow", limit=2, offset=4)
        assert status is not None and status.status == "RUNNING"
        assert [item.function_id for item in first + second + final] == [0, 1, 2, 3, 4]
        assert first[0].serialization == "py_pickle"
        assert first[0].output_sha256 == hashlib.sha256(b"opaque-0").hexdigest()
        assert "opaque-0" not in repr(first[0])


@dataclass(frozen=True)
class _AgentRecord:
    invocation_id: str
    request: PreparedProviderRequest
    result_json: str | None
    result_sha256: str | None
    dispatch_state: str


def _agent_record(
    tmp_path: Path,
    *,
    text: str | None,
    data: Any,
    status: str,
    dispatch_state: str = "ACCEPTED",
) -> _AgentRecord:
    context = TargetContext(
        "codex",
        "default",
        1,
        endpoint="http://127.0.0.1:18001",
        workspace=str(tmp_path.resolve()),
    )
    request = AgentRequest(
        operation="observe",
        provider="codex",
        target="default",
        target_context=context,
        session=None,
        handle={"thread_id": "thread_123456"},
        options=None,
        prompt=None,
        response={
            "format": "json",
            "schema": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
        },
        wait=None,
        timeout_seconds=None,
    )
    prepared = PreparedProviderRequest(request, context)
    result = AgentResult(
        invocation_id="agent-invocation-123456",
        operation="observe",
        provider="codex",
        target="default",
        status=status,
        final_text=text,
        data=data,
        error=AgentError("output_invalid") if status == "FAILED" else None,
    )
    result_json = None if dispatch_state == "MAYBE_SENT" else result.to_json()
    result_hash = (
        None if result_json is None else hashlib.sha256(result_json.encode("utf-8")).hexdigest()
    )
    return _AgentRecord(
        result.invocation_id,
        prepared,
        result_json,
        result_hash,
        dispatch_state,
    )


@pytest.mark.parametrize(
    ("text", "data", "status", "dispatch_state", "expected_status", "expected_reason"),
    [
        (
            '{"answer":"ok"}',
            {"answer": "ok"},
            "SUCCEEDED",
            "ACCEPTED",
            "verified",
            "agent_saved_result_matches_reparse",
        ),
        (
            '```json\n{"answer":"ok"}\n```',
            {"answer": "ok"},
            "SUCCEEDED",
            "ACCEPTED",
            "verified",
            "agent_saved_result_matches_reparse",
        ),
        ("not json", None, "FAILED", "ACCEPTED", "mismatch", "agent_saved_text_invalid_json"),
        (
            '{"wrong":true}',
            None,
            "FAILED",
            "ACCEPTED",
            "mismatch",
            "agent_saved_text_contract_mismatch",
        ),
        (None, None, "UNKNOWN", "ACCEPTED", "missing", "agent_saved_final_text_missing"),
        (
            '{"answer":"ok"}',
            None,
            "UNKNOWN",
            "MAYBE_SENT",
            "missing",
            "agent_maybe_sent_result_missing",
        ),
    ],
)
def test_saved_agent_text_reparse_uses_only_persisted_request_and_result(
    tmp_path: Path,
    text: str | None,
    data: Any,
    status: str,
    dispatch_state: str,
    expected_status: str,
    expected_reason: str,
) -> None:
    finding = reparse_saved_agent_text(
        _agent_record(
            tmp_path,
            text=text,
            data=data,
            status=status,
            dispatch_state=dispatch_state,
        )
    )
    assert finding.status == expected_status
    assert finding.reason_code == expected_reason
    assert text is None or text not in repr(finding)


@pytest.mark.parametrize(
    ("dbos_status", "continuation_status", "continuation_reason"),
    [
        ("SUCCESS", "NOT_ELIGIBLE", "existing_run_terminal"),
        ("RUNNING", "UNKNOWN", "nonterminal_continuation_control_unverified"),
    ],
)
def test_analyzer_returns_verified_old_run_facts_without_backfilling_ped(
    tmp_path: Path,
    dbos_status: str,
    continuation_status: str,
    continuation_reason: str,
) -> None:
    run = _strict_run(tmp_path)
    _write_dbos(run, status=dbos_status)
    marker = run.run_directory / "user-marker.bin"
    marker.write_bytes(b"keep-this-file")
    databases = (
        run.state_root / "requests.sqlite",
        run.run_directory / "variables.sqlite",
        run.run_directory / "dbos.sqlite",
    )
    before = tuple(_logical_snapshot(path) for path in databases)
    marker_before = marker.read_bytes()

    analysis = RecoveryAnalyzer(run.state_root, (str(run.workspace),)).analyze(
        run.manifest["run_id"],
        expected_workflow_id=run.manifest["workflow_id"],
        expected_request_digest=run.manifest["request_digest"],
    )

    assert analysis.binding_status == "verified"
    assert analysis.run_format_version == 2
    assert analysis.dbos_status == dbos_status
    assert analysis.variable_frame_count == 1
    assert analysis.variable_mutation_count == 1
    assert analysis.existing_run_continuation.status == continuation_status
    assert analysis.existing_run_continuation.reason_code == continuation_reason
    assert analysis.derived_checkpoint_restoration.status == "UNKNOWN"
    assert analysis.derived_checkpoint_restoration.reason_code == "checkpoint_store_absent"
    assert any(
        item.evidence_type == "execution_checkpoint_store"
        and item.reason_code == "checkpoint_store_absent"
        for item in analysis.evidence
    )
    assert tuple(_logical_snapshot(path) for path in databases) == before
    assert marker.read_bytes() == marker_before
    assert not (run.run_directory / "execution_checkpoints.sqlite").exists()
    assert "opaque-output-sentinel" not in repr(analysis)
    assert all("opaque-pickle" not in repr(item) for item in analysis.dbos_operations)


def test_analyzer_rejects_exact_format2_identity_mismatch(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    _write_dbos(run, status="SUCCESS")
    analysis = RecoveryAnalyzer(run.state_root, (str(run.workspace),)).analyze(
        run.manifest["run_id"],
        expected_workflow_id=str(uuid4()),
        expected_request_digest=run.manifest["request_digest"],
    )
    assert analysis.run_format_version == 2
    assert analysis.binding_status == "mismatch"
    assert analysis.existing_run_continuation.status == "UNKNOWN"
    assert any(item.reason_code == "run_binding_mismatch" for item in analysis.evidence)


def test_analyzer_does_not_treat_unknown_manifest_version_as_legacy(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    _write_dbos(run, status="RUNNING")
    manifest_path = run.run_directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["run_format_version"] = 99
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    analysis = RecoveryAnalyzer(run.state_root, (str(run.workspace),)).analyze(
        run.manifest["run_id"],
        expected_workflow_id=run.manifest["workflow_id"],
        expected_request_digest=run.manifest["request_digest"],
    )

    assert analysis.run_format_version is None
    assert analysis.binding_status == "mismatch"
    assert any(
        item.evidence_type == "run_format"
        and item.status == "unsupported"
        and item.reason_code == "run_format_unrecognized"
        for item in analysis.evidence
    )
    assert analysis.existing_run_continuation.status == "UNKNOWN"


def _ped_binding(run: _StrictRun) -> ExecutionCheckpointRunBinding:
    manifest = run.manifest
    return ExecutionCheckpointRunBinding(
        run_id=manifest["run_id"],
        workflow_id=manifest["workflow_id"],
        execution_id=manifest["run_id"],
        definition_id=manifest["definition_id"],
        definition_revision=manifest["definition_revision"],
        source_sha256=manifest["source_sha256"],
        contract_sha256=manifest["contract_sha256"],
        binding_digest=manifest["binding_digest"],
        normalized_input_sha256=manifest["normalized_input_sha256"],
    )


def test_analyzer_separates_pre_only_from_post_and_reports_unknown_evidence(
    tmp_path: Path,
) -> None:
    run = _strict_run(tmp_path)
    _write_dbos(run, status="SUCCESS")
    store = ExecutionCheckpointStore.initialize_new_database(
        run.run_directory,
        _ped_binding(run),
    )
    pre_only = NodeInvocationIdentity(
        execution_id=run.manifest["run_id"],
        definition_id=run.manifest["definition_id"],
        definition_revision=run.manifest["definition_revision"],
        node_pointer="/do/0/first",
        iteration_vector=(),
        invocation_id="invocation-pre-only",
        ordinal=0,
        scope="workflow-root",
    )
    store.append_pre(
        pre_only,
        effective_input={},
        variables={},
        control=VersionedControlPayload(1, {"position": "first"}),
        input_origin="EXECUTED",
    )
    paired = NodeInvocationIdentity(
        execution_id=run.manifest["run_id"],
        definition_id=run.manifest["definition_id"],
        definition_revision=run.manifest["definition_revision"],
        node_pointer="/do/1/second",
        iteration_vector=(),
        invocation_id="invocation-paired",
        ordinal=1,
        scope="workflow-root",
    )
    variable_store = StrictWorkflowVariableMutationStore(
        run.run_directory,
        StrictWorkflowRunBindingInput(
            run_id=run.manifest["run_id"],
            workflow_id=run.manifest["workflow_id"],
            definition_id=run.manifest["definition_id"],
            definition_revision=run.manifest["definition_revision"],
            contract_sha256=run.manifest["contract_sha256"],
            binding_digest=run.manifest["binding_digest"],
            normalized_input_sha256=run.manifest["normalized_input_sha256"],
            created_at=datetime.fromisoformat(run.manifest["created_at"].replace("Z", "+00:00")),
        ),
        run.contract,
    )
    initial_mutation = variable_store.inspect_ledger().mutations[0]
    mutation = variable_store.apply(
        MutationContext(
            node_path=paired.node_pointer,
            iteration_vector=(),
            frame_id="workflow-root",
            mutation_ordinal=1,
        ),
        "counter",
        "assign",
        expected_before_version=initial_mutation.after_version,
        expected_before_digest=initial_mutation.after_digest,
        value=1,
    )
    store.append_pre(
        paired,
        effective_input={},
        variables={},
        control=VersionedControlPayload(1, {"position": "second"}),
        input_origin="EXECUTED",
    )
    store.append_post(
        paired,
        effective_output={"ok": True},
        variables={},
        control=VersionedControlPayload(1, {"position": "next"}),
        next_position={"scope_terminal": True},
        output_origin="EXECUTED",
        evidence_refs=(
            EvidenceReference(
                "variable-mutation",
                {
                    "execution_key": mutation.execution_key,
                    "node_pointer": paired.node_pointer,
                    "iteration_vector": [],
                    "declaration_id": mutation.declaration_id,
                    "operation": mutation.operation,
                    "evaluated_arguments_sha256": "1" * 64,
                },
                "0" * 64,
            ),
            EvidenceReference(
                "variable-mutation",
                {
                    "execution_key": mutation.execution_key,
                    "node_pointer": paired.node_pointer,
                    "iteration_vector": [],
                    "declaration_id": mutation.declaration_id,
                    "operation": mutation.operation,
                    "evaluated_arguments_sha256": "1" * 64,
                },
                sha256_json({"present": True, "value": mutation.after_value}),
            ),
            EvidenceReference(
                "variable-mutation",
                {
                    "execution_key": "missing-execution-key",
                    "node_pointer": paired.node_pointer,
                    "iteration_vector": [],
                    "declaration_id": mutation.declaration_id,
                    "operation": mutation.operation,
                    "evaluated_arguments_sha256": "1" * 64,
                },
                "3" * 64,
            ),
            EvidenceReference("future-evidence", {"id": "opaque"}, "2" * 64),
        ),
    )

    analysis = RecoveryAnalyzer(run.state_root, (str(run.workspace),)).analyze(
        run.manifest["run_id"],
        expected_workflow_id=run.manifest["workflow_id"],
        expected_request_digest=run.manifest["request_digest"],
    )
    boundary_reasons = {
        item.reason_code
        for item in analysis.evidence
        if item.evidence_type == "checkpoint_boundary"
    }
    evidence_reasons = {
        item.reason_code for item in analysis.evidence if item.invocation_id == paired.invocation_id
    }
    assert "checkpoint_post_missing" in boundary_reasons
    assert "checkpoint_pre_post_pair_verified" in boundary_reasons
    assert "variable_mutation_digest_mismatch" in evidence_reasons
    assert "variable_mutation_digest_match" in evidence_reasons
    assert "variable_mutation_missing" in evidence_reasons
    assert "checkpoint_evidence_type_unsupported" in evidence_reasons
    assert analysis.variable_frame_count == 1
    assert analysis.variable_state_count == 1
    assert analysis.variable_mutation_count == 2


@pytest.mark.parametrize(
    ("receipt_present", "receipt_digest", "expected_status", "expected_reason"),
    [
        (False, None, "missing", "d6_child_receipt_missing"),
        (True, "b" * 64, "verified", "d6_child_receipt_identity_and_digest_match"),
        (True, "c" * 64, "mismatch", "d6_child_receipt_identity_or_digest_mismatch"),
    ],
)
def test_d6_child_receipt_evidence_reports_missing_matching_and_mismatch(
    tmp_path: Path,
    receipt_present: bool,
    receipt_digest: str | None,
    expected_status: str,
    expected_reason: str,
) -> None:
    from types import SimpleNamespace

    run = _strict_run(tmp_path)
    invocation_digest = "a" * 64
    binding_digest = "d" * 64
    child_binding = SimpleNamespace(
        invocation_sha256=invocation_digest,
        binding_sha256=binding_digest,
        child_execution_id="child-execution-01",
        child_workflow_id="child-workflow-01",
        parent_execution_id=run.manifest["run_id"],
        node_pointer="/do/0/invoke_child",
        iteration_vector=(),
    )
    context = _RunReadContext(run.run_directory)
    context.d6_children_by_invocation[invocation_digest] = SimpleNamespace(binding=child_binding)
    if receipt_present:
        context.d6_receipts_by_invocation[invocation_digest] = SimpleNamespace(
            binding_sha256=binding_digest,
            result_sha256=receipt_digest,
        )
    checkpoint = SimpleNamespace(
        invocation=SimpleNamespace(
            execution_id=run.manifest["run_id"],
            invocation_id="parent-invocation-01",
            node_pointer="/do/0/invoke_child",
            iteration_vector=(),
        )
    )
    reference = EvidenceReference(
        "d6-child-ledger-receipt",
        {
            "table": "child_receipts",
            "key": {"invocation_sha256": invocation_digest},
            "invocation_sha256": invocation_digest,
            "binding_sha256": binding_digest,
            "child_execution_id": "child-execution-01",
            "child_workflow_id": "child-workflow-01",
            "result_sha256": "b" * 64,
        },
        "b" * 64,
    )

    finding = _verify_evidence_reference(context, checkpoint, reference)

    assert finding.status == expected_status
    assert finding.reason_code == expected_reason
