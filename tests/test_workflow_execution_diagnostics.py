from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codex_bridge.workflows import agent_runtime, strict_executor, task_projection
from codex_bridge.workflows.agent_contracts import (
    AgentRequest,
    AgentResult,
    DispatchReceipt,
    PreparedProviderRequest,
    TargetContext,
    diagnose_agent_response,
)
from codex_bridge.workflows.agent_ledger import AgentInvocationLedger
from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
from codex_bridge.workflows.interpreter import Interpreter, _InterpreterEvent
from codex_bridge.workflows.strict_executor import _pinned_task_map
from codex_bridge.workflows.strict_v2_observation import (
    open_strict_v2_node_observation_attempt,
    read_strict_v2_node_observation_journal,
)
from codex_bridge.workflows.structured_loops import compile_structured_loop_plan
from codex_bridge.workflows.workflow_diagnostics import (
    append_workflow_diagnostic,
    read_workflow_diagnostics,
)


def _strict_v2_identity(run_id: str) -> dict[str, Any]:
    return {
        "execution_kind": "strict-v2-root-v1",
        "run_id": run_id,
        "workflow_id": "workflow-diagnostics",
        "definition_id": "definition-diagnostics",
        "definition_revision": 4,
        "request_digest": "a" * 64,
        "source_sha256": "b" * 64,
        "contract_sha256": "c" * 64,
        "binding_digest": "d" * 64,
        "normalized_input_sha256": "e" * 64,
    }


def test_agent_response_diagnostic_distinguishes_json_and_schema_errors() -> None:
    invalid_json = diagnose_agent_response(
        "PRIVATE-ANSWER",
        {"format": "json", "schema": {"type": "object"}},
    )
    schema_mismatch = diagnose_agent_response(
        '{"verdict":"BLOCKED","memory_citation":"PRIVATE-ANSWER"}',
        {
            "format": "json",
            "schema": {
                "type": "object",
                "properties": {"verdict": {"type": "string"}},
                "required": ["verdict"],
                "additionalProperties": False,
            },
        },
    )

    assert invalid_json == {
        "stage": "agent_response_validation",
        "reason_code": "invalid_json",
    }
    assert schema_mismatch is not None
    assert schema_mismatch["stage"] == "agent_response_validation"
    assert schema_mismatch["reason_code"] == "additional_properties_removed"
    assert schema_mismatch["validator_keyword"] == "additionalProperties"
    assert schema_mismatch["extra_attributes"] == ["memory_citation"]
    assert "PRIVATE-ANSWER" not in json.dumps(schema_mismatch)


def test_workflow_diagnostic_journal_is_bounded_identity_bound_and_value_free(
    tmp_path: Path,
) -> None:
    run_directory = tmp_path / "run-diagnostics"
    run_directory.mkdir()
    identity = _strict_v2_identity(run_directory.name)
    diagnostic = {
        "stage": "agent_response_validation",
        "reason_code": "schema_mismatch",
        "node_pointer": "/do/0/review",
        "task_name": "review",
        "iteration_vector": [2, 1],
        "validator_keyword": "additionalProperties",
        "instance_path": "",
        "schema_path": "/additionalProperties",
        "extra_attributes": ["memory_citation"],
        "agent_thread_id": "thread-safe-id",
        "agent_turn_id": "turn-safe-id",
        "private_value": "DO-NOT-PERSIST",
    }

    assert append_workflow_diagnostic(run_directory, identity, diagnostic)
    assert append_workflow_diagnostic(run_directory, identity, diagnostic)
    normalized_diagnostic = {
        "stage": "agent_response_validation",
        "reason_code": "additional_properties_removed",
        "source": "agent_response",
        "attempt_id": "call-normalized",
        "extra_attributes": ["memory_citation"],
    }
    assert append_workflow_diagnostic(run_directory, identity, normalized_diagnostic)
    projected = read_workflow_diagnostics(run_directory, identity)

    assert projected["coverage"] == "available"
    assert len(projected["diagnostics"]) == 2
    assert projected["diagnostics"][0]["node_pointer"] == "/do/0/review"
    assert projected["diagnostics"][0]["extra_attributes"] == ["memory_citation"]
    assert projected["diagnostics"][1]["reason_code"] == "additional_properties_removed"
    assert projected["diagnostics"][1]["extra_attributes"] == ["memory_citation"]
    assert "private_value" not in projected["diagnostics"][0]
    assert "DO-NOT-PERSIST" not in json.dumps(projected)

    with sqlite3.connect(run_directory / "workflow-diagnostics.sqlite") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM diagnostics").fetchone() == (2,)

    mismatched = _strict_v2_identity(run_directory.name)
    mismatched["request_digest"] = "f" * 64
    assert not append_workflow_diagnostic(run_directory, mismatched, diagnostic)
    assert len(read_workflow_diagnostics(run_directory, mismatched)["diagnostics"]) == 0


def test_strict_v2_observation_adapter_preserves_manifest_identity_without_graph_hash(
    tmp_path: Path,
) -> None:
    run_directory = tmp_path / "run-v2-observation"
    run_directory.mkdir()
    identity = _strict_v2_identity(run_directory.name)
    attempt = open_strict_v2_node_observation_attempt(
        run_directory,
        execution_identity=identity,
        max_tasks=10,
    )

    assert attempt.disabled_reason is None
    assert attempt.attempt_id is not None
    attempt.observe(
        _InterpreterEvent(
            "task_started",
            node_id="/do/0/step",
            operation="set",
            iteration_vector=(),
            task_ordinal=1,
        )
    )
    attempt.observe(
        _InterpreterEvent(
            "task_completed",
            node_id="/do/0/step",
            operation="set",
            iteration_vector=(),
            task_ordinal=1,
        )
    )
    attempt.attempt_returned()
    attempt.close()

    with sqlite3.connect(run_directory / "strict-v2-node-observations.sqlite") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (3,)
        identity_json = connection.execute(
            "SELECT execution_identity_json FROM strict_v2_binding WHERE singleton=1"
        ).fetchone()[0]
        assert json.loads(identity_json) == identity
        assert "graph_sha256" not in identity_json

    task_map = {"/do/0/step": ("step", "set", {"set": "${ .value }"})}
    journal = read_strict_v2_node_observation_journal(
        run_directory,
        execution_identity=identity,
        task_map=task_map,
        loop_plan=SimpleNamespace(loops=()),
        max_tasks=10,
    )

    assert journal.summary.accepted_attempt_count == 1
    assert journal.summary.accepted_event_count == 4
    assert [event.kind for event in journal.events] == [
        "attempt_started",
        "task_started",
        "task_completed",
        "attempt_returned",
    ]


@pytest.mark.parametrize("invalid_existing", ["identity", "schema"])
def test_strict_v2_observation_writer_does_not_mutate_invalid_existing_journal(
    tmp_path: Path,
    invalid_existing: str,
) -> None:
    run_directory = tmp_path / f"run-v2-existing-{invalid_existing}"
    run_directory.mkdir()
    identity = _strict_v2_identity(run_directory.name)
    initial = open_strict_v2_node_observation_attempt(
        run_directory,
        execution_identity=identity,
        max_tasks=10,
    )
    assert initial.attempt_id is not None
    initial.close()
    database = run_directory / "strict-v2-node-observations.sqlite"

    with sqlite3.connect(database) as connection:
        before_counts = (
            connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
            connection.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        )
        if invalid_existing == "schema":
            connection.execute("PRAGMA user_version=2")
    if invalid_existing == "identity":
        identity = dict(identity)
        identity["request_digest"] = "f" * 64
    before_bytes = database.read_bytes()

    rejected = open_strict_v2_node_observation_attempt(
        run_directory,
        execution_identity=identity,
        max_tasks=10,
    )
    rejected.close()

    assert rejected.attempt_id is None
    assert rejected.disabled_reason == "schema_invalid"
    assert database.read_bytes() == before_bytes
    with sqlite3.connect(database) as connection:
        after_counts = (
            connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
            connection.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        )
    assert after_counts == before_counts


def test_strict_v2_observation_reader_uses_one_snapshot_during_append(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import strict_v2_observation

    run_directory = tmp_path / "run-v2-read-write-race"
    run_directory.mkdir()
    identity = _strict_v2_identity(run_directory.name)
    attempt = open_strict_v2_node_observation_attempt(
        run_directory,
        execution_identity=identity,
        max_tasks=10,
    )
    started = _InterpreterEvent(
        "task_started",
        node_id="/do/0/step",
        operation="set",
        iteration_vector=(),
        task_ordinal=1,
    )
    attempt.observe(started)
    assert attempt.disabled_reason is None

    writer_commit_entered = threading.Event()
    allow_writer_commit = threading.Event()
    writer_errors: list[BaseException] = []
    reader_wrapped = threading.Event()
    original_connect = strict_v2_observation.sqlite3.connect
    writer_threads: list[threading.Thread] = []

    class _ConnectionProxy:
        def __init__(self, connection: sqlite3.Connection, *, reader: bool = False) -> None:
            object.__setattr__(self, "_connection", connection)
            object.__setattr__(self, "_reader", reader)
            object.__setattr__(self, "_triggered", False)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._connection, name)

        def __setattr__(self, name: str, value: Any) -> None:
            setattr(self._connection, name, value)

        def execute(self, statement: str, parameters: tuple[Any, ...] = ()) -> Any:
            if not self._reader and statement == "COMMIT":
                writer_commit_entered.set()
                assert allow_writer_commit.wait(timeout=5)
            cursor = self._connection.execute(statement, parameters)
            if (
                self._reader
                and not self._triggered
                and statement.startswith("SELECT event_count FROM journal_meta")
            ):
                object.__setattr__(self, "_triggered", True)

                def append_terminal() -> None:
                    try:
                        attempt.observe(
                            _InterpreterEvent(
                                "task_completed",
                                node_id="/do/0/step",
                                operation="set",
                                iteration_vector=(),
                                task_ordinal=1,
                            )
                        )
                    except BaseException as error:
                        writer_errors.append(error)

                writer = threading.Thread(target=append_terminal)
                writer_threads.append(writer)
                writer.start()
                assert writer_commit_entered.wait(timeout=5)
                object.__setattr__(self, "_writer", writer)
                reader_wrapped.set()
            return cursor

        def close(self) -> None:
            self._connection.close()

    def connect(*args: Any, **kwargs: Any) -> Any:
        connection = original_connect(*args, **kwargs)
        return _ConnectionProxy(connection, reader=True)

    writer_connection = attempt._connection
    assert writer_connection is not None
    attempt._connection = _ConnectionProxy(writer_connection)
    monkeypatch.setattr(strict_v2_observation.sqlite3, "connect", connect)
    try:
        journal = read_strict_v2_node_observation_journal(
            run_directory,
            execution_identity=identity,
            task_map={"/do/0/step": ("step", "set", {})},
            loop_plan=SimpleNamespace(loops=()),
            max_tasks=10,
        )
    finally:
        allow_writer_commit.set()
        for writer in writer_threads:
            writer.join(timeout=5)
        attempt.close()

    assert reader_wrapped.is_set()
    assert not writer_errors
    assert journal.summary.reason_codes != ("schema_invalid",)
    assert journal.summary.accepted_event_count == 2


def test_strict_v2_observation_reader_reports_missing_journal_without_creating_it(
    tmp_path: Path,
) -> None:
    run_directory = tmp_path / "run-v2-missing"
    run_directory.mkdir()
    journal = read_strict_v2_node_observation_journal(
        run_directory,
        execution_identity=_strict_v2_identity(run_directory.name),
        task_map={},
        loop_plan=SimpleNamespace(loops=()),
        max_tasks=10,
    )

    assert journal.summary.coverage == "partial"
    assert journal.summary.reason_codes == ("journal_missing",)
    assert not (run_directory / "strict-v2-node-observations.sqlite").exists()


def test_strict_v2_observation_journal_records_structured_loop_vectors(tmp_path: Path) -> None:
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "diagnostic-loop",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {"in": "${ .items }", "each": "item"},
                    "do": [{"copy": {"set": "${ $item }"}}],
                }
            }
        ],
    }
    schema = {"$schema": DRAFT_2020_12, "type": "object", "additionalProperties": True}
    contract = compile_contract(
        {
            "contract_version": 1,
            "input_schema": schema,
            "output_schema": schema,
            "variables": [],
        }
    )
    loop_plan = compile_structured_loop_plan(definition, strict_contract=contract)
    run_directory = tmp_path / "run-v2-loop"
    run_directory.mkdir()
    identity = _strict_v2_identity(run_directory.name)
    attempt = open_strict_v2_node_observation_attempt(
        run_directory,
        execution_identity=identity,
        max_tasks=100,
    )

    result = Interpreter(
        definition,
        max_tasks=100,
        _structured_loop_plan=loop_plan,
        _strict_contract_override=contract,
        _d6_observation_enabled=True,
        observer=attempt.observe,
    ).run({"items": ["first", "second"]})
    attempt.attempt_returned()
    attempt.close()
    journal = read_strict_v2_node_observation_journal(
        run_directory,
        execution_identity=identity,
        task_map=_pinned_task_map(definition),
        loop_plan=loop_plan,
        max_tasks=100,
    )

    assert result
    starts = [
        event
        for event in journal.events
        if event.kind == "iteration_started" and event.node_identity is not None
    ]
    assert [event.node_identity.iteration_vector for event in starts] == [(0,), (1,)]
    assert journal.summary.coverage == "partial"
    assert journal.summary.accepted_attempt_count == 1


def test_strict_v2_execution_evidence_includes_agent_ledger_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_directory = tmp_path / "run-v2-agent-evidence"
    run_directory.mkdir()
    (run_directory / "agent_invocations.sqlite").touch()
    manifest = SimpleNamespace(
        run_id=run_directory.name,
        workflow_id="workflow-diagnostics",
        definition_id="definition-diagnostics",
        definition_revision=4,
        request_digest="a" * 64,
        source_sha256="b" * 64,
        contract_sha256="c" * 64,
        binding_digest="d" * 64,
        normalized_input_sha256="e" * 64,
        max_tasks=10,
    )
    target_identity = {
        "provider": "codex",
        "target": "default",
        "workspace": str(tmp_path),
    }
    active_handle = {"thread_id": "thread-active-0001", "turn_id": "turn-active-0001"}
    terminal_handle = {"thread_id": "thread-done-0001", "turn_id": "turn-done-0001"}
    active_record = SimpleNamespace(
        invocation_id="f" * 64,
        node_pointer="/do/0/review",
        iteration_vector=[2, 1],
        operation="invoke",
        dispatch_state="ACCEPTED",
        result_json=None,
        created_ms=123456,
        request=SimpleNamespace(target_identity=target_identity),
    )
    terminal_record = SimpleNamespace(
        invocation_id="a" * 64,
        node_pointer="/do/0/review",
        iteration_vector=[2, 2],
        operation="invoke",
        dispatch_state="ACCEPTED",
        result_json=AgentResult(
            invocation_id="a" * 64,
            operation="invoke",
            provider="codex",
            target="default",
            status="SUCCEEDED",
            handle=terminal_handle,
            remote_state="completed",
            final_text="PRIVATE-RESULT-CANARY",
        ).to_json(),
        created_ms=123457,
        request=SimpleNamespace(target_identity=target_identity),
    )
    missing_record = SimpleNamespace(
        invocation_id="b" * 64,
        node_pointer="/do/0/review",
        iteration_vector=[3, 1],
        operation="invoke",
        dispatch_state="ACCEPTED",
        result_json=None,
        created_ms=123458,
        request=SimpleNamespace(target_identity=target_identity),
    )
    target_digest = hashlib.sha256(
        task_projection._canonical_json(target_identity).encode("utf-8")
    ).hexdigest()
    handles = {
        active_record.invocation_id: SimpleNamespace(
            invocation_id=active_record.invocation_id,
            provider="codex",
            target_identity_sha256=target_digest,
            handle=active_handle,
            remote_state="in_progress",
        ),
        terminal_record.invocation_id: SimpleNamespace(
            invocation_id=terminal_record.invocation_id,
            provider="codex",
            target_identity_sha256=target_digest,
            handle=terminal_handle,
            remote_state="completed",
        ),
    }

    class _Ledger:
        def list_invocations(
            self,
            *,
            limit: int,
            after: tuple[int, str] | None = None,
        ) -> tuple[SimpleNamespace, ...]:
            assert limit > 0
            records = (active_record, terminal_record, missing_record)
            if after is not None:
                records = tuple(
                    item for item in records if (item.created_ms, item.invocation_id) > after
                )
            return records[:limit]

        def get_owned_handle(self, invocation_id: str) -> SimpleNamespace | None:
            return handles.get(invocation_id)

    monkeypatch.setattr(
        agent_runtime,
        "open_agent_ledger_for_manifest",
        lambda *_args, **_kwargs: _Ledger(),
    )
    monkeypatch.setattr(
        task_projection,
        "read_strict_v2_node_observation_journal",
        lambda *_args, **_kwargs: SimpleNamespace(
            summary=SimpleNamespace(reason_codes=()),
            attempts=(),
            events=(),
        ),
    )
    monkeypatch.setattr(strict_executor, "_pinned_task_map", lambda *_args: {})
    verification = SimpleNamespace(
        manifest=manifest,
        _definition=SimpleNamespace(definition={}, contract=object()),
    )

    evidence = task_projection._strict_v2_execution_evidence(
        run_directory,
        verification,
        SimpleNamespace(),
    )

    assert len(evidence.agent_invocations) == 3
    invocation, terminal, missing = evidence.agent_invocations
    assert invocation.node_identity.root_run_id == manifest.run_id
    assert invocation.node_identity.execution_id == manifest.run_id
    assert invocation.node_identity.workflow_id == manifest.workflow_id
    assert invocation.node_identity.node_pointer == "/do/0/review"
    assert invocation.node_identity.iteration_vector == (2, 1)
    assert invocation.invocation_id == "f" * 64
    assert invocation.operation == "invoke"
    assert invocation.dispatch_state == "ACCEPTED"
    assert invocation.result_status is None
    assert invocation.created_ms == 123456
    assert invocation.agent_thread_id == "thread-active-0001"
    assert invocation.agent_turn_id == "turn-active-0001"
    assert invocation.agent_state == "in_progress"
    assert terminal.node_identity.iteration_vector == (2, 2)
    assert terminal.result_status == "SUCCEEDED"
    assert terminal.agent_thread_id == "thread-done-0001"
    assert terminal.agent_turn_id == "turn-done-0001"
    assert terminal.agent_state == "completed"
    assert missing.node_identity.iteration_vector == (3, 1)
    assert missing.agent_thread_id is None
    assert missing.agent_turn_id is None
    assert missing.agent_state == "unknown"
    assert "PRIVATE-RESULT-CANARY" not in repr(evidence)


def test_strict_v2_projection_reads_owned_handles_from_isolated_agent_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_directory = tmp_path / "run-v2-owned-agent-evidence"
    run_directory.mkdir()
    manifest = SimpleNamespace(
        run_id=run_directory.name,
        workflow_id="workflow-diagnostics",
        definition_id="definition-diagnostics",
        definition_revision=4,
    )
    binding = {
        "run_id": manifest.run_id,
        "workflow_id": manifest.workflow_id,
        "definition_id": manifest.definition_id,
        "definition_revision": manifest.definition_revision,
        "request_digest": "a" * 64,
        "source_sha256": "b" * 64,
        "contract_sha256": "c" * 64,
        "binding_digest": "d" * 64,
        "normalized_input_sha256": "e" * 64,
    }
    context = TargetContext(
        "codex",
        "default",
        1,
        endpoint="http://127.0.0.1:8765",
        workspace=str(tmp_path),
    )
    ledger = AgentInvocationLedger.initialize_new_database(run_directory, binding, context)

    def add_invocation(
        vector: list[int],
        handle: dict[str, str],
        remote_state: str,
        *,
        terminal: bool,
    ) -> None:
        request = AgentRequest(
            operation="invoke",
            provider="codex",
            target="default",
            target_context=context,
            session={"mode": "new"},
            handle=None,
            options={},
            prompt="PRIVATE-PROMPT-CANARY",
            response={"format": "text"},
            wait=True,
            timeout_seconds=None,
        )
        prepared = PreparedProviderRequest(request, context)
        record = ledger.prepare_invoke(
            "/do/0/review",
            vector,
            prepared,
            created_ms=123_450 + vector[-1],
        )
        assert ledger.claim_dispatch(record.invocation_id, record.request_sha256)
        ledger.save_dispatch_receipt(
            record.invocation_id,
            DispatchReceipt.accepted(handle=handle, remote_state=remote_state),
        )
        if terminal:
            ledger.save_result(
                record.invocation_id,
                AgentResult(
                    invocation_id=record.invocation_id,
                    operation="invoke",
                    provider="codex",
                    target="default",
                    status="SUCCEEDED",
                    handle=handle,
                    remote_state=remote_state,
                    final_text="PRIVATE-RESULT-CANARY",
                ),
            )

    active_handle = {"thread_id": "thread-active-0001", "turn_id": "turn-active-0001"}
    terminal_handle = {"thread_id": "thread-done-0001", "turn_id": "turn-done-0001"}
    add_invocation([2, 1], active_handle, "in_progress", terminal=False)
    add_invocation([2, 2], terminal_handle, "completed", terminal=True)
    monkeypatch.setattr(agent_runtime, "open_agent_ledger_for_manifest", lambda *_a, **_k: ledger)

    evidence = task_projection._strict_v2_agent_invocations(run_directory, manifest)

    assert evidence is not None
    assert len(evidence) == 2
    assert [item.node_identity.iteration_vector for item in evidence] == [(2, 1), (2, 2)]
    assert [item.agent_thread_id for item in evidence] == [
        "thread-active-0001",
        "thread-done-0001",
    ]
    assert [item.agent_turn_id for item in evidence] == [
        "turn-active-0001",
        "turn-done-0001",
    ]
    assert [item.agent_state for item in evidence] == ["in_progress", "completed"]
    assert evidence[0].result_status is None
    assert evidence[1].result_status == "SUCCEEDED"
    assert "PRIVATE-PROMPT-CANARY" not in repr(evidence)
    assert "PRIVATE-RESULT-CANARY" not in repr(evidence)
