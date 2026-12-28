"""Private, bounded projection of portable D6 DBOS action checkpoints."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .contracts import MAX_OUTPUT_BYTES, canonical_json, parse_strict_json, sha256_json
from .d6_child_snapshot import D6VerifiedPinnedSnapshotV1
from .d6_execution_evidence import (
    CheckpointOperationKind,
    CheckpointPhase,
    D6CheckpointEvidenceSummaryV1,
    D6CheckpointOperationEvidenceV1,
    D6NodeExecutionIdentityV1,
)
from .d6_execution_evidence import (
    _OperationEvidenceRow as _OperationRow,
)
from .d6_execution_evidence import (
    _ValidatedChildEvidence as _ValidatedChild,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_MAX_CHECKPOINT_ROWS = 4096
_MAX_CHECKPOINT_ROW_BYTES = MAX_OUTPUT_BYTES * 8
_PURE_ACTION_KEYS = frozenset(
    {
        "version",
        "execution_identity_json",
        "source_sha256",
        "node_pointer",
        "iteration_vector",
        "task_name",
        "operation",
        "task_spec_sha256",
        "input_sha256",
        "variables_sha256",
        "result_json",
        "result_sha256",
    }
)
_GIT_OBSERVE_KEYS = frozenset(
    {
        "version",
        "execution_identity_json",
        "source_sha256",
        "contract_sha256",
        "binding_digest",
        "graph_sha256",
        "node_pointer",
        "iteration_vector",
        "task_name",
        "task_identity",
        "task_spec_sha256",
        "arguments_json",
        "arguments_sha256",
        "workspace_sha256",
        "allowed_roots_sha256",
        "result_json",
        "result_sha256",
    }
)
_GIT_BRANCH_KEYS = frozenset(
    {
        "version",
        "phase",
        "execution_identity_json",
        "source_sha256",
        "contract_sha256",
        "binding_digest",
        "graph_sha256",
        "node_pointer",
        "iteration_vector",
        "task_name",
        "task_identity",
        "task_spec_sha256",
        "arguments_json",
        "arguments_sha256",
        "workspace_sha256",
        "allowed_roots_sha256",
        "operation_identity_digest",
        "prepared_digest",
        "result_json",
        "result_sha256",
    }
)
_COMMAND_KEYS = frozenset(
    {
        "version",
        "phase",
        "execution_identity_json",
        "source_sha256",
        "contract_sha256",
        "binding_digest",
        "graph_sha256",
        "node_pointer",
        "iteration_vector",
        "task_name",
        "task_identity",
        "task_spec_sha256",
        "arguments",
        "arguments_sha256",
        "workspace_sha256",
        "allowed_roots_sha256",
        "operation_identity_digest",
        "prepared_digest",
        "result_json",
        "result_sha256",
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class _CheckpointScope:
    execution_identity: dict[str, Any] = field(repr=False)
    execution_identity_json: str = field(repr=False)
    execution_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    definition_id: str = field(repr=False)
    definition_revision: int = field(repr=False)
    revision: Any = field(repr=False)
    task_map: dict[str, tuple[str, str, dict[str, Any]]] = field(repr=False)
    loop_plan: Any = field(repr=False)
    workspace_root: str = field(repr=False)
    max_tasks: int = field(repr=False)


@dataclass(frozen=True, slots=True)
class _AcceptedCheckpoint:
    row_index: int
    workflow_id: str
    function_id: int
    evidence: D6CheckpointOperationEvidenceV1


class _UnsupportedCheckpoint(ValueError):
    pass


def project_d6_checkpoint_evidence_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    children: Sequence[_ValidatedChild],
    operation_rows: Sequence[_OperationRow],
) -> tuple[tuple[D6CheckpointOperationEvidenceV1, ...], D6CheckpointEvidenceSummaryV1]:
    """Decode only exact, bounded portable checkpoints for verified root/child scopes."""
    try:
        scopes = _checkpoint_scopes(snapshot, children)
        manifest = snapshot.context.manifest
        row_limit = min(
            _MAX_CHECKPOINT_ROWS,
            max(1, manifest.max_tasks) * max(1, len(scopes)),
        )
        candidates: list[tuple[int, _OperationRow, CheckpointOperationKind]] = []
        checkpoint_count = 0
        for row_index, row in enumerate(operation_rows):
            kind = _checkpoint_kind(row.function_name)
            if kind is None:
                continue
            checkpoint_count += 1
            if len(candidates) < row_limit:
                candidates.append((row_index, row, kind))
        truncated_count = checkpoint_count - len(candidates)
        row_identity_counts = Counter((row.workflow_id, row.function_id) for row in operation_rows)
        accepted: list[_AcceptedCheckpoint] = []
        invalid_count = 0
        opaque_count = 0
        unsupported_count = 0
        oversized_count = 0

        for row_index, row, kind in candidates:
            if row.error is not None or row.child_workflow_id is not None:
                invalid_count += 1
                continue
            if row.serialization != "portable_json":
                opaque_count += 1
                continue
            output = row.output
            if type(output) is not str:
                invalid_count += 1
                continue
            try:
                if len(output.encode("utf-8", errors="strict")) > _MAX_CHECKPOINT_ROW_BYTES:
                    oversized_count += 1
                    invalid_count += 1
                    continue
            except (UnicodeEncodeError, TypeError):
                invalid_count += 1
                continue
            scope = scopes.get(row.workflow_id)
            if scope is None or type(row.function_id) is not int or row.function_id < 0:
                invalid_count += 1
                continue
            try:
                evidence = _decode_checkpoint(row, scope, kind, output)
            except _UnsupportedCheckpoint:
                unsupported_count += 1
                continue
            except Exception:
                invalid_count += 1
                continue
            accepted.append(
                _AcceptedCheckpoint(
                    row_index=row_index,
                    workflow_id=row.workflow_id,
                    function_id=row.function_id,
                    evidence=evidence,
                )
            )

        duplicate_rows = {
            item.row_index
            for item in accepted
            if row_identity_counts[(item.workflow_id, item.function_id)] > 1
        }
        by_identity_phase: dict[
            tuple[D6NodeExecutionIdentityV1, str], list[_AcceptedCheckpoint]
        ] = defaultdict(list)
        for item in accepted:
            if item.row_index not in duplicate_rows:
                by_identity_phase[(item.evidence.node_identity, item.evidence.phase)].append(item)
        for group in by_identity_phase.values():
            if len(group) > 1:
                duplicate_rows.update(item.row_index for item in group)
        duplicate_count = len(duplicate_rows)
        evidence_values = tuple(
            item.evidence
            for item in sorted(accepted, key=lambda value: (value.workflow_id, value.function_id))
            if item.row_index not in duplicate_rows
        )
        return evidence_values, D6CheckpointEvidenceSummaryV1(
            checkpoint_count=checkpoint_count,
            completed_count=len(evidence_values),
            invalid_count=invalid_count,
            opaque_count=opaque_count,
            unsupported_count=unsupported_count,
            duplicate_count=duplicate_count,
            oversized_count=oversized_count,
            truncated_count=truncated_count,
        )
    except Exception:
        return (), D6CheckpointEvidenceSummaryV1(
            checkpoint_count=0,
            completed_count=0,
            invalid_count=0,
            opaque_count=0,
            unsupported_count=0,
            duplicate_count=0,
            oversized_count=0,
            truncated_count=0,
            available=False,
        )


def _checkpoint_scopes(
    snapshot: D6VerifiedPinnedSnapshotV1,
    children: Sequence[_ValidatedChild],
) -> dict[str, _CheckpointScope]:
    from .d6_child_preparation import _child_checkpoint_identity
    from .d6_native_executor import _root_execution_identity
    from .strict_executor import _pinned_task_map
    from .structured_loops import compile_structured_loop_plan

    manifest = snapshot.context.manifest
    root_revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
    scopes: dict[str, _CheckpointScope] = {}

    def add_scope(
        identity: dict[str, Any],
        *,
        execution_id: str,
        workflow_id: str,
        definition_id: str,
        definition_revision: int,
        revision: Any,
    ) -> None:
        if (
            identity.get("run_id") != execution_id
            or identity.get("workflow_id") != workflow_id
            or identity.get("definition_id") != definition_id
            or identity.get("definition_revision") != definition_revision
            or identity.get("source_sha256") != revision.source_sha256
            or identity.get("canonical_sha256") != revision.canonical_sha256
            or identity.get("contract_sha256") != revision.contract_sha256
            or identity.get("binding_digest") != revision.binding_digest
            or workflow_id in scopes
        ):
            raise ValueError("invalid D6 checkpoint scope")
        task_map = _pinned_task_map(revision.definition)
        loop_plan = compile_structured_loop_plan(
            revision.definition,
            strict_contract=revision.contract,
        )
        scopes[workflow_id] = _CheckpointScope(
            execution_identity=identity,
            execution_identity_json=canonical_json(identity),
            execution_id=execution_id,
            workflow_id=workflow_id,
            definition_id=definition_id,
            definition_revision=definition_revision,
            revision=revision,
            task_map=task_map,
            loop_plan=loop_plan,
            workspace_root=manifest.workspace_root,
            max_tasks=manifest.max_tasks,
        )

    root_identity = _root_execution_identity(root_revision, manifest)
    if (
        root_identity.get("execution_kind") != "d6-root-v1"
        or root_identity.get("root_request_digest") != manifest.request_digest
        or root_identity.get("normalized_input_sha256") != manifest.normalized_input_sha256
        or root_identity.get("graph_sha256") != manifest.graph_sha256
    ):
        raise ValueError("invalid D6 root checkpoint identity")
    add_scope(
        root_identity,
        execution_id=manifest.run_id,
        workflow_id=manifest.workflow_id,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        revision=root_revision,
    )

    for item in children:
        binding = item.record.binding
        identity = _child_checkpoint_identity(binding)
        revision = snapshot.revision(binding.child_definition_id, binding.child_definition_revision)
        if (
            identity.get("execution_kind") != "d6-child-v1"
            or identity.get("child_execution_id") != binding.child_execution_id
            or identity.get("child_workflow_id") != binding.child_workflow_id
            or identity.get("root_run_id") != manifest.run_id
            or identity.get("root_workflow_id") != manifest.workflow_id
            or identity.get("root_request_digest") != manifest.request_digest
            or identity.get("graph_sha256") != manifest.graph_sha256
            or identity.get("child_invocation_sha256") != binding.invocation_sha256
            or identity.get("child_binding_sha256") != binding.binding_sha256
        ):
            raise ValueError("invalid D6 child checkpoint identity")
        add_scope(
            identity,
            execution_id=binding.child_execution_id,
            workflow_id=binding.child_workflow_id,
            definition_id=binding.child_definition_id,
            definition_revision=binding.child_definition_revision,
            revision=revision,
        )
    return scopes


def _checkpoint_kind(function_name: object) -> CheckpointOperationKind | None:
    if type(function_name) is not str:
        return None
    if function_name.startswith("d6-action-"):
        return "pure_action"
    if function_name.startswith("d6-git-observe-"):
        return "git_observe"
    if function_name.startswith("d6-git-fetch-"):
        return "git_fetch"
    if function_name.startswith("d6-git-inspect-branch-"):
        return "git_branch_inspect"
    if function_name.startswith("d6-git-create-branch-"):
        return "git_branch_create"
    if function_name.startswith("d6-git-switch-branch-"):
        return "git_branch_switch"
    if function_name.startswith("d6-git-prepare-worktree-"):
        return "git_worktree_prepare"
    if function_name.startswith("d6-command-"):
        return "command_execute"
    return None


def _decode_checkpoint(
    row: _OperationRow,
    scope: _CheckpointScope,
    kind: CheckpointOperationKind,
    output: str,
) -> D6CheckpointOperationEvidenceV1:
    outer = parse_strict_json(output)
    if kind == "pure_action":
        return _decode_pure_action(row, scope, outer)
    if type(outer) is not str:
        raise ValueError("invalid D6 Git checkpoint envelope")
    if len(outer.encode("utf-8", errors="strict")) > _MAX_CHECKPOINT_ROW_BYTES:
        raise ValueError("oversized D6 Git envelope")
    envelope = parse_strict_json(outer)
    if type(envelope) is not dict:
        raise ValueError("invalid D6 Git checkpoint envelope")
    if kind == "git_observe":
        return _decode_git_observe(row, scope, envelope)
    if kind == "command_execute":
        return _decode_command(row, scope, envelope)
    return _decode_git_branch(row, scope, kind, envelope)


def _decode_git_branch(
    row: _OperationRow,
    scope: _CheckpointScope,
    kind: CheckpointOperationKind,
    envelope: dict[str, Any],
) -> D6CheckpointOperationEvidenceV1:
    operation_by_kind = {
        "git_fetch": "fetch",
        "git_branch_inspect": "inspect_branch",
        "git_branch_create": "create_branch",
        "git_branch_switch": "switch_branch",
        "git_worktree_prepare": "prepare_worktree",
    }
    operation = operation_by_kind.get(kind)
    if operation is None or envelope.get("version") != 1 or set(envelope) != _GIT_BRANCH_KEYS:
        raise _UnsupportedCheckpoint()
    phase = envelope.get("phase")
    allowed_phases = {"observe"} if operation == "inspect_branch" else {"prepare", "apply"}
    if phase not in allowed_phases:
        raise ValueError("invalid D6 Git branch phase")
    pointer, vector, _task_name, node_operation, task_spec = _verify_pinned_task(
        scope,
        envelope,
        operation_override="call",
    )
    if (
        node_operation != "call"
        or task_spec.get("call") != "codexbridge-git"
        or type(task_spec.get("with")) is not dict
        or task_spec["with"].get("operation") != operation
    ):
        raise ValueError("pinned task is not a Git branch action")
    from .d6_git_branch_runtime import (
        _logical_identity,
        _operation_identity_digest,
        _step_name,
        _valid_arguments,
        _verify_result,
    )

    logical = _logical_identity(scope.execution_identity, pointer, vector)
    if row.function_name != _step_name(operation, phase, logical):
        raise ValueError("D6 Git branch checkpoint name mismatch")
    _verify_identity_json(envelope.get("execution_identity_json"), scope)
    arguments_json = envelope.get("arguments_json")
    if type(arguments_json) is not str:
        raise ValueError("invalid D6 Git branch arguments")
    arguments = parse_strict_json(arguments_json)
    if (
        not _valid_arguments(arguments)
        or arguments.get("operation") != operation
        or canonical_json(arguments) != arguments_json
        or envelope.get("arguments_sha256") != sha256_json(arguments)
    ):
        raise ValueError("D6 Git branch arguments binding mismatch")
    operation_digest = _operation_identity_digest(logical)
    if (
        envelope.get("source_sha256") != scope.revision.source_sha256
        or envelope.get("contract_sha256") != scope.revision.contract_sha256
        or envelope.get("binding_digest") != scope.revision.binding_digest
        or envelope.get("graph_sha256") != scope.execution_identity.get("graph_sha256")
        or envelope.get("task_spec_sha256") != sha256_json(task_spec)
        or envelope.get("workspace_sha256") != sha256_json(scope.workspace_root)
        or not _is_sha256(envelope.get("allowed_roots_sha256"))
        or envelope.get("operation_identity_digest") != operation_digest
        or type(envelope.get("task_identity")) is not str
        or not envelope["task_identity"]
        or len(envelope["task_identity"]) > 4096
    ):
        raise ValueError("D6 Git branch checkpoint binding mismatch")
    result_json = envelope.get("result_json")
    result_sha256 = envelope.get("result_sha256")
    if (
        type(result_json) is not str
        or len(result_json.encode("utf-8", errors="strict")) > MAX_OUTPUT_BYTES
        or not _is_sha256(result_sha256)
    ):
        raise ValueError("invalid D6 Git branch result digest")
    result = parse_strict_json(result_json)
    if canonical_json(result) != result_json or sha256_json(result) != result_sha256:
        raise ValueError("D6 Git branch result digest mismatch")
    verified_result = _verify_result(result, operation=operation, phase=phase)
    if phase == "prepare" and verified_result.get("status") == "prepared":
        expected_prepared_digest = verified_result.get("prepared_digest")
    elif phase == "apply":
        expected_prepared_digest = verified_result.get("prepared_digest")
    else:
        expected_prepared_digest = None
    if envelope.get("prepared_digest") != expected_prepared_digest:
        raise ValueError("D6 Git branch prepared digest mismatch")
    operation_ok = verified_result.get("ok")
    if type(operation_ok) is not bool:
        raise ValueError("invalid D6 Git branch operation result")
    return _evidence(
        row,
        scope,
        pointer,
        vector,
        kind,
        "call",
        operation_ok,
        phase=phase,
    )


def _decode_command(
    row: _OperationRow,
    scope: _CheckpointScope,
    envelope: dict[str, Any],
) -> D6CheckpointOperationEvidenceV1:
    if envelope.get("version") != 1 or set(envelope) != _COMMAND_KEYS:
        raise _UnsupportedCheckpoint()
    phase = envelope.get("phase")
    if phase not in {"prepare", "apply"}:
        raise ValueError("invalid D6 command phase")
    pointer, vector, _task_name, node_operation, task_spec = _verify_pinned_task(
        scope,
        envelope,
        operation_override="call",
    )
    arguments = envelope.get("arguments")
    if (
        node_operation != "call"
        or task_spec.get("call") != "codexbridge-command"
        or type(arguments) is not dict
        or task_spec.get("with", {}).get("operation") != "execute"
    ):
        raise ValueError("pinned task is not a command action")
    from .command_node import valid_command_arguments
    from .d6_command_runtime import (
        _logical_identity,
        _operation_identity_digest,
        _step_name,
        _verify_result,
    )

    logical = _logical_identity(scope.execution_identity, pointer, vector)
    if row.function_name != _step_name(phase, logical):
        raise ValueError("D6 command checkpoint name mismatch")
    _verify_identity_json(envelope.get("execution_identity_json"), scope)
    if (
        not valid_command_arguments(arguments)
        or canonical_json(arguments) != canonical_json(envelope.get("arguments"))
        or envelope.get("arguments_sha256") != sha256_json(arguments)
    ):
        raise ValueError("D6 command arguments binding mismatch")
    operation_digest = _operation_identity_digest(logical)
    if (
        envelope.get("source_sha256") != scope.revision.source_sha256
        or envelope.get("contract_sha256") != scope.revision.contract_sha256
        or envelope.get("binding_digest") != scope.revision.binding_digest
        or envelope.get("graph_sha256") != scope.execution_identity.get("graph_sha256")
        or envelope.get("task_spec_sha256") != sha256_json(task_spec)
        or envelope.get("workspace_sha256") != sha256_json(scope.workspace_root)
        or not _is_sha256(envelope.get("allowed_roots_sha256"))
        or envelope.get("operation_identity_digest") != operation_digest
        or type(envelope.get("task_identity")) is not str
        or not envelope["task_identity"]
        or len(envelope["task_identity"]) > 4096
    ):
        raise ValueError("D6 command checkpoint binding mismatch")
    result_json = envelope.get("result_json")
    if type(result_json) is not str or len(result_json.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise ValueError("invalid D6 command result")
    result = parse_strict_json(result_json)
    if canonical_json(result) != result_json or sha256_json(result) != envelope.get(
        "result_sha256"
    ):
        raise ValueError("D6 command result digest mismatch")
    verified_result = _verify_result(result, phase=phase)
    if phase == "prepare":
        expected_prepared_digest = (
            verified_result.get("prepared_digest")
            if verified_result.get("status") == "prepared"
            else None
        )
    else:
        expected_prepared_digest = envelope.get("prepared_digest")
        if not _is_sha256(expected_prepared_digest):
            raise ValueError("D6 command prepared digest is invalid")
    if envelope.get("prepared_digest") != expected_prepared_digest:
        raise ValueError("D6 command prepared digest mismatch")
    operation_ok = verified_result.get("ok")
    if type(operation_ok) is not bool:
        raise ValueError("invalid D6 command operation result")
    return _evidence(
        row,
        scope,
        pointer,
        vector,
        "command_execute",
        "call",
        operation_ok,
        phase=phase,
    )


def _decode_pure_action(
    row: _OperationRow,
    scope: _CheckpointScope,
    payload: object,
) -> D6CheckpointOperationEvidenceV1:
    if type(payload) is not dict:
        raise ValueError("invalid D6 pure checkpoint")
    if type(payload.get("version")) is not int:
        raise ValueError("invalid D6 pure checkpoint version")
    if payload["version"] != 1 or set(payload) != _PURE_ACTION_KEYS:
        raise _UnsupportedCheckpoint()
    pointer, vector, task_name, operation, task_spec = _verify_pinned_task(scope, payload)
    if operation not in {"do", "set", "for", "switch"}:
        raise ValueError("not a pure D6 action")
    from .d6_native_executor import _step_digest

    step_identity = {
        "execution": scope.execution_id,
        "workflow": scope.workflow_id,
        "node": pointer,
        "vector": vector,
    }
    expected_name = f"d6-action-{_step_digest('action', step_identity)}"
    if row.function_name != expected_name:
        raise ValueError("D6 pure checkpoint name mismatch")
    identity_json = payload.get("execution_identity_json")
    _verify_identity_json(identity_json, scope)
    if (
        payload.get("source_sha256") != scope.revision.source_sha256
        or payload.get("task_spec_sha256") != sha256_json(task_spec)
        or not _is_sha256(payload.get("input_sha256"))
        or not _is_sha256(payload.get("variables_sha256"))
    ):
        raise ValueError("D6 pure checkpoint binding mismatch")
    result_json = payload.get("result_json")
    result_sha256 = payload.get("result_sha256")
    if (
        type(result_json) is not str
        or len(result_json.encode("utf-8", errors="strict")) > MAX_OUTPUT_BYTES
        or not _is_sha256(result_sha256)
    ):
        raise ValueError("invalid D6 pure action result digest")
    result = parse_strict_json(result_json)
    if canonical_json(result) != result_json or sha256_json(result) != result_sha256:
        raise ValueError("D6 pure action result digest mismatch")
    return _evidence(row, scope, pointer, vector, "pure_action", operation, None)


def _decode_git_observe(
    row: _OperationRow,
    scope: _CheckpointScope,
    envelope: dict[str, Any],
) -> D6CheckpointOperationEvidenceV1:
    if type(envelope.get("version")) is not int:
        raise ValueError("invalid D6 Git checkpoint version")
    if envelope["version"] != 1 or set(envelope) != _GIT_OBSERVE_KEYS:
        raise _UnsupportedCheckpoint()
    pointer, vector, task_name, node_operation, task_spec = _verify_pinned_task(
        scope,
        envelope,
        operation_override="call",
    )
    if (
        node_operation != "call"
        or task_spec.get("call") != "codexbridge-git"
        or type(task_spec.get("with")) is not dict
        or task_spec["with"].get("operation") != "observe"
    ):
        raise ValueError("pinned task is not a Git observation")
    from .d6_git_runtime import _step_name, _verify_observation_result

    expected_name = _step_name(scope.execution_identity, pointer, vector)
    if row.function_name != expected_name:
        raise ValueError("D6 Git checkpoint name mismatch")
    _verify_identity_json(envelope.get("execution_identity_json"), scope)
    arguments_json = envelope.get("arguments_json")
    if type(arguments_json) is not str:
        raise ValueError("invalid D6 Git arguments")
    arguments = parse_strict_json(arguments_json)
    if (
        type(arguments) is not dict
        or set(arguments) != {"operation", "base_commit"}
        or arguments.get("operation") != "observe"
        or (
            arguments.get("base_commit") is not None
            and type(arguments.get("base_commit")) is not str
        )
        or canonical_json(arguments) != arguments_json
        or envelope.get("arguments_sha256") != sha256_json(arguments)
    ):
        raise ValueError("D6 Git arguments binding mismatch")
    if (
        envelope.get("source_sha256") != scope.revision.source_sha256
        or envelope.get("contract_sha256") != scope.revision.contract_sha256
        or envelope.get("binding_digest") != scope.revision.binding_digest
        or envelope.get("graph_sha256") != scope.execution_identity.get("graph_sha256")
        or envelope.get("task_spec_sha256") != sha256_json(task_spec)
        or envelope.get("workspace_sha256") != sha256_json(scope.workspace_root)
        or not _is_sha256(envelope.get("allowed_roots_sha256"))
        or type(envelope.get("task_identity")) is not str
        or not envelope["task_identity"]
        or len(envelope["task_identity"]) > 4096
    ):
        raise ValueError("D6 Git checkpoint binding mismatch")
    result_json = envelope.get("result_json")
    result_sha256 = envelope.get("result_sha256")
    if (
        type(result_json) is not str
        or len(result_json.encode("utf-8", errors="strict")) > MAX_OUTPUT_BYTES
        or not _is_sha256(result_sha256)
    ):
        raise ValueError("invalid D6 Git result digest")
    result = parse_strict_json(result_json)
    if canonical_json(result) != result_json or sha256_json(result) != result_sha256:
        raise ValueError("D6 Git result digest mismatch")
    result = _verify_observation_result(result)
    operation_ok = result.get("ok")
    if type(operation_ok) is not bool:
        raise ValueError("invalid D6 Git operation result")
    return _evidence(row, scope, pointer, vector, "git_observe", "observe", operation_ok)


def _verify_pinned_task(
    scope: _CheckpointScope,
    payload: dict[str, Any],
    *,
    operation_override: str | None = None,
) -> tuple[str, list[int], str, str, dict[str, Any]]:
    pointer = payload.get("node_pointer")
    vector = payload.get("iteration_vector")
    task_name = payload.get("task_name")
    operation = operation_override if operation_override is not None else payload.get("operation")
    if (
        type(pointer) is not str
        or type(vector) is not list
        or any(type(value) is not int or value < 0 or value >= scope.max_tasks for value in vector)
        or type(task_name) is not str
        or type(operation) is not str
        or not _valid_iteration_vector(scope, pointer, vector)
    ):
        raise ValueError("invalid D6 task identity")
    pinned = scope.task_map.get(pointer)
    if pinned is None or pinned[0] != task_name or pinned[1] != operation:
        raise ValueError("D6 task is not pinned")
    return pointer, vector, task_name, operation, pinned[2]


def _valid_iteration_vector(scope: _CheckpointScope, pointer: str, vector: list[int]) -> bool:
    if scope.loop_plan.is_d5_revision:
        matches = [item for item in scope.loop_plan.task_scopes if item.node_pointer == pointer]
        return len(matches) == 1 and len(vector) == len(matches[0].enclosing_loop_pointers)
    try:
        from .d6_agent_runtime import _ordinary_for_depth

        return len(vector) == _ordinary_for_depth(scope.revision.definition, pointer)
    except Exception:
        return False


def _verify_identity_json(value: object, scope: _CheckpointScope) -> None:
    if type(value) is not str:
        raise ValueError("invalid D6 execution identity")
    identity = parse_strict_json(value)
    if canonical_json(identity) != value or identity != scope.execution_identity:
        raise ValueError("D6 execution identity mismatch")


def _evidence(
    row: _OperationRow,
    scope: _CheckpointScope,
    pointer: str,
    vector: list[int],
    kind: CheckpointOperationKind,
    operation: str,
    operation_ok: bool | None,
    *,
    phase: CheckpointPhase | None = None,
) -> D6CheckpointOperationEvidenceV1:
    if phase is None:
        phase = "action" if kind == "pure_action" else "observe"
    return D6CheckpointOperationEvidenceV1(
        node_identity=D6NodeExecutionIdentityV1(
            root_run_id=scope.execution_identity["run_id"]
            if scope.execution_identity["execution_kind"] == "d6-root-v1"
            else scope.execution_identity["root_run_id"],
            execution_id=scope.execution_id,
            workflow_id=scope.workflow_id,
            definition_id=scope.definition_id,
            definition_revision=scope.definition_revision,
            node_pointer=pointer,
            iteration_vector=tuple(vector),
        ),
        source="dbos_checkpoint",
        operation_kind=kind,
        phase=phase,
        state="checkpoint_completed",
        function_id=row.function_id,
        operation=operation,
        operation_ok=operation_ok,
    )


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


__all__ = ["project_d6_checkpoint_evidence_v1"]
