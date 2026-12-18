from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from dbos import DBOS, SetWorkflowID
from jsonschema import Draft202012Validator

from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    canonical_json,
    compile_contract,
    normalize_input,
)
from codex_bridge.workflows.interpreter import evaluate_jq, parse_workflow_text, validate_workflow
from codex_bridge.workflows.strict_binding import StrictWorkflowBindingVerifier
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_manifest import StrictWorkflowSnapshotWriter
from codex_bridge.workflows.strict_reader_gate import _reserve_prepared_strict_run
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from codex_bridge.workflows.strict_variable_runtime import (
    StrictWorkflowVariableRuntimeAdapter,
    checkpoint_identity_from_manifest,
)
from codex_bridge.workflows.strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableStore,
)

_RECIPE_DIR = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "workflow-design"
    / "phases"
    / "d3-i2-agent-review-recipes"
)
_I1_RECIPE_DIR = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "workflow-design"
    / "phases"
    / "d3-i1-judgment-recipes"
)
_AGENT_STATUSES = (
    "SUCCEEDED",
    "FAILED",
    "UNKNOWN",
    "BLOCKED",
    "TIMED_OUT",
    "INTERRUPTED",
    "ACCEPTED",
    "RUNNING",
)


def _read_recipe() -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    source = (_RECIPE_DIR / "definition.yaml").read_text(encoding="utf-8")
    definition = parse_workflow_text(source)
    contract = json.loads((_RECIPE_DIR / "contract.json").read_text(encoding="utf-8"))
    input_example = json.loads((_RECIPE_DIR / "input.example.json").read_text(encoding="utf-8"))
    return source, definition, contract, input_example


def _task_spec(definition: dict[str, Any], name: str) -> dict[str, Any]:
    for item in definition["do"]:
        if name in item:
            return cast(dict[str, Any], item[name])
    raise AssertionError(f"task {name!r} was not found")


def _assert_object_schemas_are_explicit(schema: object) -> None:
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            assert "additionalProperties" in schema
        for value in schema.values():
            _assert_object_schemas_are_explicit(value)
    elif isinstance(schema, list):
        for value in schema:
            _assert_object_schemas_are_explicit(value)


def _judgment(verdict: str, *, reason: str | None = None) -> dict[str, Any]:
    return {
        "version": 1,
        "verdict": verdict,
        "reason": reason or f"fixture result {verdict}",
        "findings": [],
    }


def _assert_judgment_shape(value: object) -> None:
    assert isinstance(value, dict)
    assert set(value) == {"version", "verdict", "reason", "findings"}
    assert value["version"] == 1
    assert value["verdict"] in {"OK", "NG", "UNKNOWN"}
    assert isinstance(value["reason"], str)
    assert isinstance(value["findings"], list)


def test_saved_i2_recipe_validates_registers_normalizes_and_reuses_i1_expressions(
    tmp_path: Path,
) -> None:
    source, definition, contract, input_example = _read_recipe()
    assert set(contract) == {"contract_version", "input_schema", "output_schema", "variables"}
    assert contract["contract_version"] == 1
    assert contract["input_schema"]["$schema"] == DRAFT_2020_12
    assert contract["output_schema"]["$schema"] == DRAFT_2020_12
    Draft202012Validator.check_schema(contract["input_schema"])
    Draft202012Validator.check_schema(contract["output_schema"])
    _assert_object_schemas_are_explicit(contract["input_schema"])
    _assert_object_schemas_are_explicit(contract["output_schema"])
    for declaration in contract["variables"]:
        Draft202012Validator.check_schema(declaration["value_schema"])
        _assert_object_schemas_are_explicit(declaration["value_schema"])

    compiled = compile_contract(contract)
    assert normalize_input(compiled, input_example) == input_example
    validate_workflow(
        definition,
        strict_contract=compiled,
        max_live_codex_jobs=1,
    )

    machine_i1 = parse_workflow_text((_I1_RECIPE_DIR / "machine.yaml").read_text(encoding="utf-8"))
    combined_i1 = parse_workflow_text(
        (_I1_RECIPE_DIR / "combined.yaml").read_text(encoding="utf-8")
    )
    assert (
        _task_spec(definition, "evaluate_machine")["set"]
        == _task_spec(machine_i1, "evaluate_machine")["set"]
    )
    assert (
        _task_spec(definition, "evaluate_combined")["set"]
        == _task_spec(combined_i1, "evaluate_combined")["set"]
    )
    assert (
        _task_spec(definition, "normalize_agent_result")["set"]
        == _task_spec(definition, "normalize_review_result")["set"]
    )

    definitions = StrictWorkflowDefinitionStore(tmp_path)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(tmp_path, store=definitions)
    saved = repository.validate(source, 1, contract=contract)
    revision = repository.create(
        mutation_request_id="d3-i2-recipe-register-0001",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    assert saved.definition == definition
    assert saved.contract_sha256 == compiled.contract_sha256
    normalized = StrictWorkflowBindingVerifier(tmp_path).normalize_for_definition(
        revision.definition_id,
        revision.revision,
        input_example,
    )
    assert normalized.normalized_input == input_example

    response_schemas = []
    for task_name in ("judge_record", "review_judgments"):
        wire = _task_spec(definition, task_name)["with"]
        assert wire["operation"] == "invoke"
        assert wire["wait"] is True
        assert wire["response"]["format"] == "json"
        assert "model" not in wire.get("options", {})
        response_schemas.append(wire["response"]["schema"])
    assert response_schemas[0] == response_schemas[1]
    assert response_schemas[0]["required"] == ["version", "verdict", "reason", "findings"]
    assert response_schemas[0]["properties"]["verdict"]["enum"] == ["OK", "NG", "UNKNOWN"]
    assert response_schemas[0]["properties"]["findings"]["items"]["required"] == [
        "code",
        "message",
        "evidence_ref",
    ]
    from codex_bridge.workflows.task_tree import StrictTaskTreeKind, classify_task_tree

    classified = classify_task_tree(definition, strict_contract=True)
    assert classified.kind is StrictTaskTreeKind.STRICT_AGENT
    assert len(classified.agent_calls) == 2
    assert all(call.task_spec["with"]["operation"] == "invoke" for call in classified.agent_calls)


@pytest.mark.parametrize("status", _AGENT_STATUSES[1:])
def test_saved_agent_result_normalizer_maps_non_succeeded_statuses_to_unknown(
    status: str,
) -> None:
    _source, definition, _contract, _input_example = _read_recipe()
    expression = _task_spec(definition, "normalize_agent_result")["set"]
    error_code = "output_invalid" if status == "FAILED" else "fixture_error"
    result = evaluate_jq(
        expression,
        {
            "status": status,
            "error": {"code": error_code},
            "data": None,
            "final_text": "raw answer stays in the D2 result contract",
        },
    )
    assert result["status"] == status
    assert result["error_code"] == error_code
    assert result["judgment"]["verdict"] == "UNKNOWN"
    assert "final_text" not in result
    assert "raw answer stays in the D2 result contract" not in canonical_json(result)


@pytest.mark.parametrize("verdict", ["OK", "NG", "UNKNOWN"])
def test_saved_agent_result_normalizer_accepts_schema_valid_succeeded_data(
    verdict: str,
) -> None:
    _source, definition, _contract, _input_example = _read_recipe()
    expression = _task_spec(definition, "normalize_agent_result")["set"]
    data = _judgment(verdict)
    result = evaluate_jq(
        expression,
        {"status": "SUCCEEDED", "error": None, "data": data, "final_text": canonical_json(data)},
    )
    assert result == {"status": "SUCCEEDED", "error_code": None, "judgment": data}


@pytest.mark.parametrize(
    ("verdicts", "expected"),
    [
        (["OK", "OK"], "OK"),
        (["NG", "UNKNOWN"], "NG"),
        (["UNKNOWN", "UNKNOWN"], "UNKNOWN"),
    ],
)
def test_saved_combined_expression_keeps_reference_outcomes(
    verdicts: list[str],
    expected: str,
) -> None:
    _source, definition, _contract, _input_example = _read_recipe()
    expression = _task_spec(definition, "evaluate_combined")["set"]
    result = evaluate_jq(
        expression,
        {"judgments": [_judgment(verdicts[0]), _judgment(verdicts[1])]},
    )
    assert result["verdict"] == expected


@dataclass(frozen=True)
class _ObservationPlan:
    state: str
    final_text: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class _WorkflowCase:
    name: str
    input_data: dict[str, Any]
    agent: _ObservationPlan
    review: _ObservationPlan
    expected: tuple[str, str, str, str, str, str | None, str, str | None]
    replay: bool = False


@dataclass(frozen=True)
class _PreparedWorkflowCase:
    case: _WorkflowCase
    adapter: StrictWorkflowVariableRuntimeAdapter
    run_directory: Path
    workflow_id: str
    target_context: Any


def _completed(value: dict[str, Any]) -> _ObservationPlan:
    return _ObservationPlan("COMPLETED", canonical_json(value))


def _prepare_saved_run(
    *,
    state_root: Path,
    workspace: Path,
    allowed_roots: tuple[str, ...],
    revision: Any,
    input_data: dict[str, Any],
    port: int,
    ordinal: int,
) -> tuple[StrictWorkflowVariableRuntimeAdapter, Path, str, Any]:
    from codex_bridge.workflows.agent_contracts import TargetContext

    normalized = StrictWorkflowBindingVerifier(state_root).normalize_for_definition(
        revision.definition_id,
        revision.revision,
        input_data,
    )
    run_id = f"run-{uuid4().hex}"
    workflow_id = str(uuid4())
    created_at = datetime.now(UTC)
    run_directory = state_root / run_id
    run_directory.mkdir()
    variable_binding = StrictWorkflowRunBindingInput(
        run_id=run_id,
        workflow_id=workflow_id,
        definition_id=revision.definition_id,
        definition_revision=revision.revision,
        contract_sha256=revision.contract_sha256,
        binding_digest=revision.binding_digest,
        normalized_input_sha256=normalized.normalized_input_sha256,
        created_at=created_at,
    )
    StrictWorkflowVariableStore(run_directory).initialize_new_database(variable_binding)
    manifest = StrictWorkflowSnapshotWriter(state_root, allowed_roots).prepare_snapshot(
        workflow_id=workflow_id,
        run_id=run_id,
        definition_id=revision.definition_id,
        definition_revision=revision.revision,
        workspace_root=str(workspace.resolve()),
        normalized_input=normalized,
        created_at=created_at,
    )
    context = TargetContext(
        "codex",
        "default",
        1,
        endpoint=f"http://127.0.0.1:{port}",
        workspace=str(workspace.resolve()),
    )
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger

    AgentInvocationLedger.initialize_new_database(
        run_directory,
        checkpoint_identity_from_manifest(manifest),
        context,
    )
    reserved = _reserve_prepared_strict_run(
        state_root,
        run_id,
        client_request_id=f"d3-i2-agent-run-{ordinal:04d}",
        allowed_roots=allowed_roots,
    )
    adapter = StrictWorkflowVariableRuntimeAdapter.from_reserved_run(
        state_root,
        run_id,
        expected_workflow_id=workflow_id,
        expected_request_digest=reserved.reservation.request_digest,
        allowed_roots=allowed_roots,
    )
    return adapter, run_directory, workflow_id, context


def test_saved_i2_recipe_runs_fake_agent_and_review_in_isolated_dbos_with_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import strict_executor, worker
    from codex_bridge.workflows.agent_contracts import (
        AgentResult,
        DispatchReceipt,
        Observation,
        PreparedProviderRequest,
        ProviderRegistry,
        codex_agent_capabilities,
    )
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger

    source, definition, contract, input_example = _read_recipe()
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir()
    workspace.mkdir()
    allowed_roots = (str(workspace.resolve()),)
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    repository.validate(source, 1, contract=contract)
    revision = repository.create(
        mutation_request_id="d3-i2-isolated-register-0001",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    assert normalize_input(compile_contract(contract), input_example) == input_example

    valid_review = _completed(_judgment("OK", reason="review completed independently"))
    cases = [
        _WorkflowCase(
            name="all-ok-replayed",
            input_data=input_example,
            agent=_completed(_judgment("OK")),
            review=valid_review,
            expected=("OK", "OK", "OK", "OK", "SUCCEEDED", None, "SUCCEEDED", None),
            replay=True,
        ),
        _WorkflowCase(
            name="ng-plus-output-invalid-unknown",
            input_data={"record": {"quality_ok": False, "sample_count": 4}},
            agent=_ObservationPlan("COMPLETED", "{not json"),
            review=_completed({"version": 1, "classification": "OK"}),
            expected=(
                "NG",
                "UNKNOWN",
                "NG",
                "UNKNOWN",
                "FAILED",
                "output_invalid",
                "FAILED",
                "output_invalid",
            ),
        ),
    ]
    run_infos: list[_PreparedWorkflowCase] = [
        _PreparedWorkflowCase(
            case=case,
            adapter=run[0],
            run_directory=run[1],
            workflow_id=run[2],
            target_context=run[3],
        )
        for index, case in enumerate(cases, start=1)
        for run in [
            _prepare_saved_run(
                state_root=state_root,
                workspace=workspace,
                allowed_roots=allowed_roots,
                revision=revision,
                input_data=case.input_data,
                port=18001,
                ordinal=index,
            )
        ]
    ]

    observations = [plan for case in cases for plan in (case.agent, case.review)]

    class FakeProvider:
        def __init__(self) -> None:
            self.plans = list(observations)
            self.pending: dict[str, _ObservationPlan] = {}
            self.dispatch_count = 0
            self.observe_count = 0
            self.prepared_prompts: list[str] = []

        def capabilities(self, target: str) -> Any:
            assert target == "default"
            return codex_agent_capabilities(run_infos[0].target_context)

        def prepare(self, request: Any, target_context: Any) -> PreparedProviderRequest:
            assert request.operation == "invoke"
            assert target_context == run_infos[0].target_context
            if request.prompt is not None:
                self.prepared_prompts.append(request.prompt)
            return PreparedProviderRequest(request, target_context)

        def preflight(self, prepared: Any) -> None:
            assert prepared.operation == "invoke"

        def dispatch(self, prepared: Any, client_request_id: str) -> DispatchReceipt:
            self.dispatch_count += 1
            assert prepared.operation == "invoke"
            assert prepared.wait is True
            assert client_request_id.startswith("cba-")
            plan = self.plans.pop(0)
            suffix = f"{self.dispatch_count:08d}"
            handle = {"thread_id": f"thread_i2_{suffix}", "turn_id": f"turn_i2_{suffix}"}
            self.pending[handle["turn_id"]] = plan
            return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")

        def observe(self, observed_handle: object, target_context: Any) -> Observation:
            self.observe_count += 1
            assert isinstance(observed_handle, dict)
            assert target_context == run_infos[0].target_context
            plan = self.pending.pop(cast(str, observed_handle["turn_id"]))
            remote_state = {
                "COMPLETED": "completed",
                "FAILED": "failed",
                "UNKNOWN": "unknown",
                "BLOCKED": "needs_input",
                "TIMED_OUT": "timed_out",
                "INTERRUPTED": "interrupted",
                "RUNNING": "in_progress",
            }.get(plan.state)
            error = None
            if plan.error_code is not None:
                from codex_bridge.workflows.agent_contracts import AgentError

                error = AgentError(plan.error_code)
            return Observation(
                plan.state,
                handle=observed_handle,
                remote_state=remote_state,
                final_text=plan.final_text,
                error=error,
            )

        def interrupt(self, *_args: Any) -> DispatchReceipt:
            raise AssertionError("the saved recipe does not interrupt Agent calls")

    provider = FakeProvider()
    context = run_infos[0].target_context
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})
    monkeypatch.setattr(
        strict_executor,
        "build_codex_agent_runtime",
        lambda **_kwargs: (provider, registry, context),
    )

    from codex_bridge.workflows.agent_executor import AgentInvocationExecutor

    original_executor = AgentInvocationExecutor
    fault_state = {"armed": True}

    def inject_once_after_saved_result(point: str) -> None:
        if point == "after_result_before_poll_checkpoint" and fault_state["armed"]:
            fault_state["armed"] = False
            raise RuntimeError("test-only replay interruption")

    def make_executor(ledger: Any, runtime_provider: Any, **executor_options: Any) -> Any:
        return original_executor(
            ledger,
            runtime_provider,
            fault_injector=inject_once_after_saved_result,
            **executor_options,
        )

    monkeypatch.setattr(strict_executor, "AgentInvocationExecutor", make_executor)

    pure_task_calls: list[tuple[str, str]] = []
    mutation_apply_calls: list[tuple[str, str]] = []
    original_pure_task = strict_executor._compute_task_checkpoint_body
    original_apply_mutation = strict_executor._apply_mutation_checkpoint_body

    def count_pure_task(*args: Any, **kwargs: Any) -> Any:
        pure_task_calls.append((args[1], args[4]))
        return original_pure_task(*args, **kwargs)

    def count_mutation_apply(*args: Any, **kwargs: Any) -> Any:
        mutation_apply_calls.append((args[1], args[7]))
        return original_apply_mutation(*args, **kwargs)

    monkeypatch.setattr(strict_executor, "_compute_task_checkpoint_body", count_pure_task)
    monkeypatch.setattr(strict_executor, "_apply_mutation_checkpoint_body", count_mutation_apply)
    strict_executor._task_action_step.cache_clear()
    strict_executor._apply_mutation_step.cache_clear()
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "18001")

    dbos_path = state_root / "dbos.sqlite"
    DBOS(config=worker._dbos_config(dbos_path))
    DBOS.launch()
    try:
        for prepared_case in run_infos:
            case = prepared_case.case
            adapter = prepared_case.adapter
            run_directory = prepared_case.run_directory
            workflow_id = prepared_case.workflow_id
            target_context = prepared_case.target_context
            assert target_context == context
            with SetWorkflowID(workflow_id):
                handle = DBOS.start_workflow(
                    strict_executor.execute_strict_ows_workflow,
                    run_directory.name,
                    str(state_root),
                    list(allowed_roots),
                    "authorized_agent",
                )
            if case.replay:
                with pytest.raises(strict_executor.StrictWorkflowExecutionError) as interrupted:
                    handle.get_result()
                assert interrupted.value.reason_code == "strict_execution_uncertain"
                ledger_before_replay = AgentInvocationLedger.open_existing(
                    run_directory,
                    adapter.checkpoint_identity,
                    context,
                )
                records_before_replay = ledger_before_replay.list_invocations(limit=10)
                assert len(records_before_replay) == 1
                assert records_before_replay[0].dispatch_receipt_json is not None
                assert records_before_replay[0].result_json is not None
                assert provider.dispatch_count == 1
                with sqlite3.connect(dbos_path) as connection:
                    poll_step = connection.execute(
                        "SELECT function_id FROM operation_outputs "
                        "WHERE workflow_uuid=? AND function_name LIKE 'agent_i3_poll_%' "
                        "ORDER BY function_id LIMIT 1",
                        (workflow_id,),
                    ).fetchone()
                assert poll_step is not None
                handle = DBOS.rewind_workflow(workflow_id, start_step=poll_step[0])
                assert handle.workflow_id == workflow_id
            result = handle.get_result()

            assert result["status"] == "succeeded"
            output = result["result"]
            Draft202012Validator(contract["output_schema"]).validate(output)
            assert set(output) == {
                "machine_result",
                "agent_result",
                "agent_status",
                "agent_error_code",
                "combined_result",
                "review_result",
                "review_status",
                "review_error_code",
            }
            for key in ("machine_result", "agent_result", "combined_result", "review_result"):
                _assert_judgment_shape(output[key])
            expected = case.expected
            assert (
                output["machine_result"]["verdict"],
                output["agent_result"]["verdict"],
                output["combined_result"]["verdict"],
                output["review_result"]["verdict"],
                output["agent_status"],
                output["agent_error_code"],
                output["review_status"],
                output["review_error_code"],
            ) == expected

            assert (
                adapter._store.read_current("workflow-root", "machine_result").value
                == output["machine_result"]
            )
            assert adapter._store.read_current("workflow-root", "agent_state").value == {
                "status": output["agent_status"],
                "error_code": output["agent_error_code"],
                "judgment": output["agent_result"],
            }
            assert (
                adapter._store.read_current("workflow-root", "combined_result").value
                == output["combined_result"]
            )
            assert adapter._store.read_current("workflow-root", "review_state").value == {
                "status": output["review_status"],
                "error_code": output["review_error_code"],
                "judgment": output["review_result"],
            }
            assert "final_text" not in output and "prompt" not in output

            ledger = AgentInvocationLedger.open_existing(
                run_directory,
                adapter.checkpoint_identity,
                context,
            )
            records = ledger.list_invocations(limit=10)
            assert len(records) == 2
            assert all(record.operation == "invoke" for record in records)
            assert all(record.dispatch_state == "ACCEPTED" for record in records)
            assert all(record.dispatch_receipt_json is not None for record in records)
            assert all(record.result_json is not None for record in records)
            judgment_record = next(
                record for record in records if record.node_pointer.endswith("/judge_record")
            )
            review_record = next(
                record for record in records if record.node_pointer.endswith("/review_judgments")
            )
            assert judgment_record.result_json is not None
            assert review_record.result_json is not None
            judgment_result = AgentResult.from_json(judgment_record.result_json)
            review_result = AgentResult.from_json(review_record.result_json)
            assert judgment_result.status == output["agent_status"]
            judgment_error = judgment_result.to_dict()["error"]
            assert judgment_error is None or judgment_error["code"] == output["agent_error_code"]
            assert review_result.status == output["review_status"]
            review_error = review_result.to_dict()["error"]
            assert review_error is None or review_error["code"] == output["review_error_code"]
            assert judgment_result.final_text == case.agent.final_text
            assert review_result.final_text == case.review.final_text
            if case.replay:
                assert (
                    judgment_record.dispatch_receipt_json
                    == records_before_replay[0].dispatch_receipt_json
                )
                assert judgment_record.result_json == records_before_replay[0].result_json

            judgment_prompt = judgment_record.request.prompt
            review_prompt = review_record.request.prompt
            assert judgment_prompt is not None
            assert canonical_json(case.input_data) in judgment_prompt
            assert review_prompt is not None
            for value in (
                output["machine_result"],
                output["agent_result"],
                output["combined_result"],
                output["agent_status"],
                output["agent_error_code"],
            ):
                assert canonical_json(value) in review_prompt
            assert "version, verdict, reason, findings" in review_prompt
            assert "JSON only" in review_prompt

            audit = adapter._store.inspect_ledger()
            assert audit.mutation_count == 5
            execution_keys = [item.execution_key for item in audit.mutations]
            assert len(execution_keys) == len(set(execution_keys)) == audit.mutation_count
            with sqlite3.connect(run_directory / "variables.sqlite") as connection:
                duplicates = connection.execute(
                    "SELECT execution_key FROM variable_mutations "
                    "WHERE run_id=? GROUP BY execution_key HAVING COUNT(*) > 1",
                    (run_directory.name,),
                ).fetchall()
                assert duplicates == []
                mutation_rows = connection.execute(
                    "SELECT COUNT(*) FROM variable_mutations WHERE run_id=?",
                    (run_directory.name,),
                ).fetchone()
            assert mutation_rows == (5,)

            agent_output = canonical_json(result)
            assert "raw answer stays in the D2 result contract" not in agent_output
            assert "final_text" not in agent_output

        assert fault_state["armed"] is False
        assert provider.dispatch_count == len(cases) * 2
        assert provider.observe_count == len(cases) * 2
        assert provider.plans == []
        first_run_id = run_infos[0].run_directory.name
        first_pure_calls = [node for run_id, node in pure_task_calls if run_id == first_run_id]
        assert len(first_pure_calls) == 6
        assert len(first_pure_calls) == len(set(first_pure_calls))
        first_mutation_keys = [
            key for run_id, key in mutation_apply_calls if run_id == first_run_id
        ]
        assert len(first_mutation_keys) == 5
        assert len(first_mutation_keys) == len(set(first_mutation_keys))

        with sqlite3.connect(dbos_path) as connection:
            step_names = [
                row[0]
                for row in connection.execute(
                    "SELECT function_name FROM operation_outputs WHERE workflow_uuid=?",
                    (run_infos[0].workflow_id,),
                )
            ]
        assert any(name.startswith("ows7c1_") for name in step_names)
    finally:
        DBOS.destroy()
        strict_executor._task_action_step.cache_clear()
        strict_executor._apply_mutation_step.cache_clear()
