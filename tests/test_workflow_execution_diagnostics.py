from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codex_bridge.workflows import agent_runtime, strict_executor, task_projection
from codex_bridge.workflows.agent_contracts import diagnose_agent_response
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
    assert schema_mismatch["reason_code"] == "schema_mismatch"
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
    projected = read_workflow_diagnostics(run_directory, identity)

    assert projected["coverage"] == "available"
    assert len(projected["diagnostics"]) == 1
    assert projected["diagnostics"][0]["node_pointer"] == "/do/0/review"
    assert projected["diagnostics"][0]["extra_attributes"] == ["memory_citation"]
    assert "private_value" not in projected["diagnostics"][0]
    assert "DO-NOT-PERSIST" not in json.dumps(projected)

    with sqlite3.connect(run_directory / "workflow-diagnostics.sqlite") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM diagnostics").fetchone() == (1,)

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
    record = SimpleNamespace(
        invocation_id="f" * 64,
        node_pointer="/do/0/review",
        iteration_vector=[2, 1],
        operation="invoke",
        dispatch_state="ACCEPTED",
        result_json=None,
        created_ms=123456,
    )

    class _Ledger:
        def list_invocations(
            self,
            *,
            limit: int,
            after: tuple[int, str] | None = None,
        ) -> tuple[SimpleNamespace, ...]:
            assert limit > 0
            return (record,) if after is None else ()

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

    assert len(evidence.agent_invocations) == 1
    invocation = evidence.agent_invocations[0]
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
