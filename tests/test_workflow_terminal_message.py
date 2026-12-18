from __future__ import annotations

import json
from typing import Any

import pytest

from codex_bridge.workflows import monitoring
from codex_bridge.workflows.interpreter import (
    OwsError,
    evaluate_jq_single_result,
    validate_workflow,
)
from codex_bridge.workflows.terminal_message import (
    TerminalMessageError,
    build_terminal_message_sidecar,
    render_terminal_message,
    terminal_message_settings_from_definition,
    validate_terminal_message_settings,
    validate_terminal_message_sidecar,
    write_terminal_message_sidecar,
)

_LIMIT = 16 * 1024


def _binding(expression: str, format: str = "text") -> dict[str, str]:
    return {"from": expression, "format": format}


def _context(**overrides: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "input": {"repository": "weito-crowry/CodexBridge"},
        "result": {
            "pr_url": "https://github.com/weito-crowry/CodexBridge/pull/294",
            "review": {"verdict": "READY_FOR_REVIEW", "summary": "確認済み"},
        },
        "business_status": "READY_FOR_REVIEW",
        "workflow_id": "workflow-123",
        "run_id": "run-456",
    }
    result.update(overrides)
    return result


def _evaluate(expression: str, context: dict[str, Any]) -> Any:
    return evaluate_jq_single_result(
        expression,
        context["input"],
        {name: value for name, value in context.items() if name != "input"}
        | {"input": context["input"]},
        strict_error_boundary=True,
    )


def _settings(template: str, bindings: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"version": 1, "template": template, "bindings": bindings or {}}


def test_terminal_message_uses_explicit_context_and_prompt_syntax() -> None:
    settings = _settings(
        "{{repository}} · {{url}} · {{status}} · {{payload}} · "
        "{{workflow}} · {{run}} · {{{{literal}}",
        {
            "repository": _binding("${ $input.repository }"),
            "url": _binding("${ $result.pr_url }"),
            "status": _binding("${ $business_status }"),
            "payload": _binding("${ $result.review }", "json"),
            "workflow": _binding("${ $workflow_id }"),
            "run": _binding("${ $run_id }"),
        },
    )
    calls: list[str] = []

    def evaluate(expression: str, context: dict[str, Any]) -> Any:
        calls.append(expression)
        return _evaluate(expression, context)

    rendered = render_terminal_message(settings, _context(), evaluate)

    assert rendered == (
        "weito-crowry/CodexBridge · "
        "https://github.com/weito-crowry/CodexBridge/pull/294 · "
        'READY_FOR_REVIEW · {"summary":"確認済み","verdict":"READY_FOR_REVIEW"} · '
        "workflow-123 · run-456 · {{literal}}"
    )
    assert calls == [
        "${ $input.repository }",
        "${ $result.pr_url }",
        "${ $business_status }",
        "${ $result.review }",
        "${ $workflow_id }",
        "${ $run_id }",
    ]


def test_terminal_message_rejects_context_expansion_outside_the_five_named_values() -> None:
    settings = _settings("{{url}}", {"url": _binding("${ $result.pr_url }")})

    with pytest.raises(TerminalMessageError) as error:
        render_terminal_message(settings, _context(secret="private"), _evaluate)

    assert error.value.code == "invalid_context"


@pytest.mark.parametrize(
    "settings",
    [
        {"version": True, "template": "done", "bindings": {}},
        {"version": 2, "template": "done", "bindings": {}},
        {"version": 1, "template": " \n", "bindings": {}},
        {"version": 1, "template": "{{missing}}", "bindings": {}},
        {"version": 1, "template": "ready", "bindings": {"unused": _binding("${ . }")}},
        {
            "version": 1,
            "template": "{{url}}",
            "bindings": {"url": {"from": "${ .url }", "format": "yaml"}},
        },
    ],
)
def test_terminal_message_definition_reuses_strict_prompt_binding_validation(
    settings: object,
) -> None:
    with pytest.raises(TerminalMessageError):
        validate_terminal_message_settings(settings)


def test_terminal_message_definition_rejects_unbound_and_environment_access() -> None:
    for expression in (
        "${ $secret }",
        "${ env.PATH }",
        '${ include "private-file" }',
        "${ debug }",
        "${ $ENV.PATH }",
    ):
        with pytest.raises(TerminalMessageError) as error:
            validate_terminal_message_settings(
                _settings("{{value}}", {"value": _binding(expression)})
            )
        assert error.value.code == "invalid_expression"


@pytest.mark.parametrize(
    ("template", "code"),
    [
        ("x" * (_LIMIT + 1), "value_too_large"),
        ("bad\ud800", "invalid_unicode"),
        ("bad\x00text", "invalid_control_character"),
    ],
)
def test_terminal_message_template_has_utf8_size_unicode_and_control_limits(
    template: str,
    code: str,
) -> None:
    with pytest.raises(TerminalMessageError) as error:
        validate_terminal_message_settings(_settings(template))

    assert error.value.code == code


def test_terminal_message_accepts_the_16_kibibyte_boundary_and_rejects_larger_bindings() -> None:
    validate_terminal_message_settings(_settings("x" * _LIMIT))
    oversized_expression = "${" + (" " * (_LIMIT - 2)) + ".}"
    with pytest.raises(TerminalMessageError) as error:
        validate_terminal_message_settings(
            _settings("{{value}}", {"value": _binding(oversized_expression)})
        )
    assert error.value.code == "value_too_large"


def test_terminal_message_checks_each_expansion_and_final_utf8_size() -> None:
    context = _context(input={"value": "x" * (_LIMIT - 1)})
    settings = _settings("!{{value}}", {"value": _binding("${ $input.value }")})

    assert len(render_terminal_message(settings, context, _evaluate).encode("utf-8")) == _LIMIT

    oversized = _settings("!!{{value}}", {"value": _binding("${ $input.value }")})
    with pytest.raises(TerminalMessageError) as error:
        render_terminal_message(oversized, context, _evaluate)
    assert error.value.code == "message_too_large"

    binding_too_large = _settings("{{value}}", {"value": _binding("${ $input.value }")})
    with pytest.raises(TerminalMessageError) as value_error:
        render_terminal_message(
            binding_too_large,
            _context(input={"value": "x" * (_LIMIT + 1)}),
            _evaluate,
        )
    assert value_error.value.code == "value_too_large"


def test_terminal_message_renderer_maps_jq_failures_to_safe_reason_codes() -> None:
    settings = _settings("{{url}}", {"url": _binding('${ error("private marker") }')})

    with pytest.raises(TerminalMessageError) as error:
        render_terminal_message(settings, _context(), _evaluate)

    assert error.value.code == "evaluation_failed"
    assert "private marker" not in str(error.value)


def test_terminal_message_is_read_from_document_metadata_and_absence_is_compatible() -> None:
    assert (
        terminal_message_settings_from_definition(
            {"document": {"metadata": {"other-extension": {"enabled": True}}}}
        )
        is None
    )

    settings = _settings("完成 {{run}}", {"run": _binding("${ $run_id }")})
    definition = {"document": {"metadata": {"codexbridge-terminal-message": settings}}}
    assert terminal_message_settings_from_definition(
        definition
    ) == validate_terminal_message_settings(settings)


def test_terminal_message_rejects_text_binding_values_that_are_not_strings() -> None:
    settings = _settings("{{value}}", {"value": _binding("${ $result }")})

    with pytest.raises(TerminalMessageError) as error:
        render_terminal_message(settings, _context(), _evaluate)

    assert error.value.code == "text_binding_type"


def test_terminal_message_keeps_utf8_markdown_newlines() -> None:
    settings = _settings(
        "## {{status}}\n\nRésumé — 確認済み\r\n",
        {
            "status": _binding("${ $business_status }"),
        },
    )

    rendered = render_terminal_message(settings, _context(), _evaluate)

    assert rendered == "## READY_FOR_REVIEW\n\nRésumé — 確認済み\r\n"
    assert len(rendered.encode("utf-8")) == len(
        "## READY_FOR_REVIEW\n\nRésumé — 確認済み\r\n".encode()
    )


def _valid_definition(settings: object | None = None) -> dict[str, Any]:
    definition: dict[str, Any] = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "terminal-message-test",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"finish": {"set": {"value": "${ 1 }"}}}],
    }
    if settings is not None:
        definition["document"]["metadata"] = {
            "codexbridge-terminal-message": settings,
        }
    return definition


def test_workflow_validation_accepts_legacy_and_valid_terminal_message_definitions() -> None:
    validate_workflow(_valid_definition())
    validate_workflow(
        _valid_definition(
            _settings("Result: {{status}}", {"status": _binding("${ $result.status }")})
        )
    )


def test_workflow_validation_rejects_invalid_terminal_message_metadata() -> None:
    with pytest.raises(OwsError, match="terminal message"):
        validate_workflow(_valid_definition(_settings("done", {}) | {"version": 2}))


def test_terminal_message_definition_validation_and_revision_storage_preserve_yaml(
    tmp_path,
) -> None:
    from codex_bridge.workflows.definitions import WorkflowDefinitionRepository
    from tests.test_workflows_api import _workflow_yaml

    metadata = """  metadata:
    codexbridge-terminal-message:
      version: 1
      template: "Reviewed {{status}}"
      bindings:
        status:
          from: "${ $business_status }"
          format: text
"""
    source_one = _workflow_yaml("Review this change").replace(
        '  version: "1.0.0"\n', '  version: "1.0.0"\n' + metadata, 1
    )
    source_two = source_one.replace("Reviewed", "Checked", 1)
    repository = WorkflowDefinitionRepository(tmp_path / "definitions")

    validation = repository.validate(source_one, max_live_codex_jobs=1)
    created = repository.create(
        mutation_request_id="terminal-message-create",
        source_yaml=source_one,
        max_live_codex_jobs=1,
    )
    updated = repository.update(
        definition_id=created.definition_id,
        expected_revision=1,
        mutation_request_id="terminal-message-update",
        source_yaml=source_two,
        max_live_codex_jobs=1,
    )

    assert validation.source_yaml == source_one
    assert (
        validation.definition["document"]["metadata"]["codexbridge-terminal-message"]["template"]
        == "Reviewed {{status}}"
    )
    assert created.revision == 1
    assert updated.revision == 2
    assert repository.get(created.definition_id, 1).source_yaml == source_one
    assert repository.get(created.definition_id, 2).source_yaml == source_two


def test_terminal_message_sidecar_is_atomic_identity_bound_and_written_once(tmp_path) -> None:
    identity = {
        "workflow_id": "workflow-123",
        "run_id": "run-456",
        "definition_revision": 7,
        "definition_digest": "a" * 64,
        "input_digest": "b" * 64,
    }
    payload = build_terminal_message_sidecar(identity, "PR reviewed: READY_FOR_REVIEW")

    assert write_terminal_message_sidecar(tmp_path, payload)
    assert validate_terminal_message_sidecar(payload, identity) == "PR reviewed: READY_FOR_REVIEW"
    assert not write_terminal_message_sidecar(
        tmp_path,
        build_terminal_message_sidecar(identity, "replacement must not win"),
    )
    assert validate_terminal_message_sidecar(payload, identity) == "PR reviewed: READY_FOR_REVIEW"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["terminal-message.json"]


def test_terminal_message_sidecar_corruption_or_identity_mismatch_falls_back() -> None:
    identity = {
        "workflow_id": "workflow-123",
        "run_id": "run-456",
        "definition_revision": 7,
        "definition_digest": "a" * 64,
        "input_digest": "b" * 64,
    }
    payload = build_terminal_message_sidecar(identity, "Workflow completed.")

    assert validate_terminal_message_sidecar(payload, identity) == "Workflow completed."
    assert validate_terminal_message_sidecar(payload, identity | {"definition_revision": 8}) is None
    assert validate_terminal_message_sidecar(payload | {"message": "tampered"}, identity) is None
    assert validate_terminal_message_sidecar(payload | {"workflow_id": "other"}, identity) is None


def test_workflow_terminal_defaults_are_status_dependent_and_never_claim_unknown_completion() -> (
    None
):
    default_message = getattr(monitoring, "default_workflow_terminal_message", None)
    assert callable(default_message), "status-dependent terminal defaults are not implemented"
    assert default_message("succeeded", "BLOCKED") == (
        "Workflow completed with business status BLOCKED."
    )
    assert default_message("failed", None, failure_reason="workflow_timed_out") == (
        "Workflow timed out."
    )
    assert default_message("interrupted", None) == "Workflow was interrupted."
    assert default_message("timed_out", None) == "Workflow timed out."
    assert default_message("failed", None) == "Workflow failed."
    assert default_message("needs_reconciliation", None) == ""
    assert default_message("unknown", None) == ""
    assert (
        default_message("succeeded", None, evaluation_reason="evaluation_failed")
        == "Workflow completed. (terminal_message_evaluation_failed)"
    )


def test_codex_projection_returns_the_persisted_terminal_message_without_changing_evidence() -> (
    None
):
    message = "Reviewed PR: READY_FOR_REVIEW"
    status = {
        "thread_id": "thread-workflow-123",
        "turn_id": "turn-workflow-456",
        "status": "completed",
        "lifecycle_status": "succeeded",
        "latest_agent_message": message,
        "observed_at": "2026-12-18T00:00:00Z",
        "workflow_id": "workflow-123",
        "run_id": "run-456",
        "business_status": "READY_FOR_REVIEW",
        "needs_attention": False,
    }

    projected = monitoring.workflow_status_to_codex(status)

    assert projected["latest_agent_message"] == message
    assert projected["last_turn"]["evidence"] == "persisted"


@pytest.mark.asyncio
async def test_status_and_wait_project_the_same_message_and_keep_result_status_fields() -> None:
    from codex_bridge.workflows.monitoring import (
        build_workflow_lifecycle_status,
        build_workflow_status,
    )
    from codex_bridge.workflows.service import WorkflowSnapshot

    message = "Reviewed PR: READY_FOR_REVIEW"
    snapshot = WorkflowSnapshot(
        workflow_id="workflow-123",
        run_id="run-456",
        status="succeeded",
        created_at="2026-12-18T00:00:00Z",
        updated_at="2026-12-18T00:01:00Z",
        worker_state="succeeded",
        terminal=True,
        business_status="READY_FOR_REVIEW",
        terminal_message=message,
    )

    class Service:
        async def get_workflow_tasks(self, workflow_id: str) -> dict[str, Any]:
            return {"execution_coverage": "complete", "counts": {"nodes": 1}}

    lifecycle_status = await build_workflow_lifecycle_status(
        Service(), "workflow-123", snapshot=snapshot
    )
    full_status = await build_workflow_status(
        Service(),
        "workflow-123",
        snapshot=snapshot,
        tasks={"execution_coverage": "complete", "counts": {"nodes": 1}},
    )
    status_projection = monitoring.workflow_status_to_codex(lifecycle_status)
    wait_projection = monitoring.workflow_status_to_codex(full_status)

    assert lifecycle_status["latest_agent_message"] == full_status["latest_agent_message"]
    assert (
        status_projection["latest_agent_message"]
        == wait_projection["latest_agent_message"]
        == message
    )
    assert status_projection["current_execution"]["business_status"] == "READY_FOR_REVIEW"
    assert status_projection["last_turn"]["evidence"] == "persisted"
    assert wait_projection["last_turn"]["evidence"] == "persisted"
    assert status_projection["current_execution"]["needs_attention"] is False


def test_worker_persists_the_success_message_once_from_the_run_definition_and_result(
    tmp_path,
) -> None:
    from codex_bridge.workflows import worker

    persist = getattr(worker, "_persist_success_terminal_message", None)
    assert callable(persist), "worker terminal-message persistence is not implemented"
    run_directory = tmp_path / "run-456"
    run_directory.mkdir()
    manifest = {
        "workflow_id": "workflow-123",
        "run_id": "run-456",
        "definition_revision": 7,
        "definition_sha256": "a" * 64,
        "input_sha256": "b" * 64,
    }
    settings = _settings(
        "Reviewed {{url}} for {{run}}",
        {"url": _binding("${ $result.pr_url }"), "run": _binding("${ $run_id }")},
    )
    definition = _valid_definition(settings)
    normalized_input = {"repository": "weito-crowry/CodexBridge"}
    result = {"pr_url": "https://github.com/weito-crowry/CodexBridge/pull/294"}

    assert persist(run_directory, manifest, definition, normalized_input, result)
    identity = {
        "workflow_id": "workflow-123",
        "run_id": "run-456",
        "definition_revision": 7,
        "definition_digest": "a" * 64,
        "input_digest": "b" * 64,
    }
    sidecar = json.loads((run_directory / "terminal-message.json").read_text(encoding="utf-8"))
    assert validate_terminal_message_sidecar(sidecar, identity) == (
        "Reviewed https://github.com/weito-crowry/CodexBridge/pull/294 for run-456"
    )
    assert not persist(run_directory, manifest, _valid_definition({"invalid": True}), {}, {})
    assert (
        json.loads((run_directory / "terminal-message.json").read_text(encoding="utf-8")) == sidecar
    )


def test_worker_keeps_terminal_messages_bound_to_each_saved_revision(tmp_path) -> None:
    from codex_bridge.workflows import worker

    run_a = tmp_path / "run-a"
    run_b = tmp_path / "run-b"
    run_a.mkdir()
    run_b.mkdir()
    manifest_a = {
        "workflow_id": "workflow-123",
        "run_id": "run-a",
        "definition_revision": 1,
        "definition_sha256": "a" * 64,
        "input_sha256": "c" * 64,
    }
    manifest_b = {
        "workflow_id": "workflow-123",
        "run_id": "run-b",
        "definition_revision": 2,
        "definition_sha256": "b" * 64,
        "input_sha256": "d" * 64,
    }
    definition_a = _valid_definition(
        _settings("Revision 1: {{value}}", {"value": _binding("${ $result.value }")})
    )
    definition_b = _valid_definition(
        _settings("Revision 2: {{value}}", {"value": _binding("${ $result.value }")})
    )

    assert worker._persist_success_terminal_message(
        run_a, manifest_a, definition_a, {}, {"value": "A-result"}
    )
    assert worker._persist_success_terminal_message(
        run_b, manifest_b, definition_b, {}, {"value": "B-result"}
    )

    sidecar_a = json.loads((run_a / "terminal-message.json").read_text(encoding="utf-8"))
    sidecar_b = json.loads((run_b / "terminal-message.json").read_text(encoding="utf-8"))
    assert sidecar_a["message"] == "Revision 1: A-result"
    assert sidecar_b["message"] == "Revision 2: B-result"
    assert sidecar_a["definition_revision"] == 1
    assert sidecar_b["definition_revision"] == 2


def test_worker_persists_safe_default_when_terminal_binding_evaluation_fails(tmp_path) -> None:
    from codex_bridge.workflows import worker

    persist = getattr(worker, "_persist_success_terminal_message", None)
    assert callable(persist), "worker terminal-message persistence is not implemented"
    run_directory = tmp_path / "run-456"
    run_directory.mkdir()
    manifest = {
        "workflow_id": "workflow-123",
        "run_id": "run-456",
        "definition_revision": 7,
        "definition_sha256": "a" * 64,
        "input_sha256": "b" * 64,
    }
    definition = _valid_definition(
        _settings("{{value}}", {"value": _binding('${ error("private marker") }')})
    )

    assert worker._persist_success_terminal_message(
        run_directory,
        manifest,
        definition,
        {"repository": "weito-crowry/CodexBridge"},
        {"business_status": "READY_FOR_REVIEW"},
    )
    sidecar = json.loads((run_directory / "terminal-message.json").read_text(encoding="utf-8"))
    assert sidecar["message"] == (
        "Workflow completed with business status READY_FOR_REVIEW. "
        "(terminal_message_evaluation_failed)"
    )
    assert sidecar["reason_code"] == "evaluation_failed"
    assert "private marker" not in json.dumps(sidecar)


def test_worker_does_not_compete_with_an_active_terminal_message_render(tmp_path) -> None:
    from codex_bridge.workflows import worker

    run_directory = tmp_path / "run-456"
    run_directory.mkdir()
    lock_directory = run_directory / ".terminal-message-rendering"
    lock_directory.mkdir()
    manifest = {
        "workflow_id": "workflow-123",
        "run_id": "run-456",
        "definition_revision": 7,
        "definition_sha256": "a" * 64,
        "input_sha256": "b" * 64,
    }

    assert not worker._persist_success_terminal_message(
        run_directory,
        manifest,
        _valid_definition(_settings("Done", {})),
        {},
        {},
    )
    assert lock_directory.is_dir()
    assert not (run_directory / "terminal-message.json").exists()


@pytest.mark.parametrize(
    ("inspection_status", "manifest_matches", "expected_message"),
    [
        ("succeeded", True, "Persisted message across a service restart."),
        ("running", True, None),
        ("needs_reconciliation", True, None),
        ("failed", True, None),
        ("unknown", True, None),
        ("succeeded", False, None),
    ],
)
def test_service_reloads_only_the_succeeded_identity_matched_sidecar(
    tmp_path,
    inspection_status: str,
    manifest_matches: bool,
    expected_message: str | None,
) -> None:
    import hashlib

    from codex_bridge.workflows.service import (
        _RequestRow,
        _RunInspection,
        _SavedWorkflowReference,
        _snapshot_from_inspection,
    )

    workflow_id = "00000000-0000-4000-8000-000000000123"
    run_id = "run-" + "1" * 32
    definition_digest = "a" * 64
    input_digest = "b" * 64
    run_directory = tmp_path / run_id
    run_directory.mkdir()
    (run_directory / "manifest.json").write_text(
        json.dumps(
            {
                "workflow_id": workflow_id if manifest_matches else "workflow-mismatch",
                "definition_id": "00000000-0000-4000-8000-000000000456",
                "definition_revision": 7,
                "definition_sha256": definition_digest,
                "source_sha256": definition_digest,
                "input_sha256": input_digest,
            }
        ),
        encoding="utf-8",
    )
    identity = {
        "workflow_id": workflow_id,
        "run_id": run_id,
        "definition_revision": 7,
        "definition_digest": definition_digest,
        "input_digest": input_digest,
    }
    payload = build_terminal_message_sidecar(
        identity, "Persisted message across a service restart."
    )
    assert write_terminal_message_sidecar(run_directory, payload)
    row = _RequestRow(
        client_request_id="request-12345678",
        workflow_id=workflow_id,
        run_id=run_id,
        request_digest=hashlib.sha256(b"request").hexdigest(),
        state="succeeded",
        created_at="2026-12-18T00:00:00Z",
        updated_at="2026-12-18T00:00:02Z",
        saved_reference=_SavedWorkflowReference(
            definition_id="00000000-0000-4000-8000-000000000456",
            revision=7,
            source_sha256=definition_digest,
            canonical_sha256=definition_digest,
        ),
    )
    inspection = _RunInspection(
        status=inspection_status,
        worker_state="completed",
        job_id=None,
        thread_id=None,
        result={
            "workflow_id": workflow_id,
            "run_id": run_id,
            "result": {"business_status": "READY_FOR_REVIEW"},
        },
        updated_at="2026-12-18T00:00:02Z",
    )

    snapshot = _snapshot_from_inspection(row, inspection, state_root=tmp_path)

    assert snapshot.terminal_message == expected_message
    assert snapshot.business_status == "READY_FOR_REVIEW"
