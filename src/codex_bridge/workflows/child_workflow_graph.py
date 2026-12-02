"""Private, static validation and compilation for D6 child Workflow references."""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import yaml

from .contracts import (
    CompiledContract,
    canonical_json,
    compile_contract,
    parse_strict_json,
    sha256_json,
)
from .interpreter import (
    OwsError,
    _parse_d6_workflow_reference,
    _validate_workflow_for_d6,
    validate_workflow,
)
from .strict_definitions import StrictDefinitionRevision, _contract_binding
from .structured_loops import StructuredLoopError, compile_structured_loop_plan
from .task_tree import (
    StrictTaskTreeClassification,
    TaskCall,
    TaskTreeClassificationError,
    classify_task_tree,
)

_GRAPH_DOMAIN = "codexbridge-child-workflow-graph-v1"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)

# The source store already limits each revision to 64 KiB. These graph-wide
# limits bound resolver work and the immutable edge plan without limiting
# business iterations or child execution time.
MAX_CHILD_WORKFLOW_GRAPH_NODES = 256
MAX_CHILD_WORKFLOW_GRAPH_EDGES = 8192


class ChildWorkflowGraphError(ValueError):
    """A static child reference graph is invalid or unsupported in I1-A."""


@dataclass(frozen=True, slots=True, order=True)
class WorkflowRevisionKey:
    definition_id: str
    revision: int


@dataclass(frozen=True, slots=True)
class ChildWorkflowGraphNode:
    definition_id: str
    revision: int
    source_sha256: str
    canonical_sha256: str
    contract_version: int
    contract_sha256: str
    binding_digest: str
    max_live_codex_jobs: int
    local_capability: str


@dataclass(frozen=True, slots=True)
class ChildWorkflowGraphEdge:
    caller: WorkflowRevisionKey
    node_pointer: str
    callee: WorkflowRevisionKey


@dataclass(frozen=True, slots=True)
class ChildWorkflowGraphPlan:
    root: WorkflowRevisionKey
    nodes: tuple[ChildWorkflowGraphNode, ...]
    edges: tuple[ChildWorkflowGraphEdge, ...]
    requires_agent: bool
    canonical_json: str
    graph_sha256: str


@dataclass(frozen=True, slots=True)
class _ResolvedCall:
    call: TaskCall
    callee: WorkflowRevisionKey


@dataclass(frozen=True, slots=True)
class _PendingRevision:
    key: WorkflowRevisionKey
    classification: StrictTaskTreeClassification
    calls: tuple[_ResolvedCall, ...]


@dataclass(slots=True)
class _TraversalFrame:
    pending: _PendingRevision
    next_call: int = 0


def validate_d6_definition(
    root_revision: StrictDefinitionRevision,
    resolver: Callable[[str, int], StrictDefinitionRevision],
) -> ChildWorkflowGraphPlan:
    """Validate a pinned strict revision and compile its reachable child graph.

    ``resolver`` must return a fully verified, exact strict revision for the
    requested ID/revision. It is called only for literal references found in
    the task tree; latest lookup and unreachable definitions are never used.
    This private validation entrypoint does not enable saving, admission, or
    execution of the new wire.
    """
    if not callable(resolver):
        raise ChildWorkflowGraphError("strict child revision resolver is required")

    root_key = _revision_key(root_revision)
    revisions: dict[WorkflowRevisionKey, StrictDefinitionRevision] = {root_key: root_revision}
    prepared_by_key: dict[WorkflowRevisionKey, _PendingRevision] = {}
    edges: list[ChildWorkflowGraphEdge] = []
    active: set[WorkflowRevisionKey] = set()

    def prepare(key: WorkflowRevisionKey) -> _PendingRevision:
        revision = revisions[key]
        definition = _validate_revision_identity(revision, key)
        contract, _contract_sha256, _binding_digest_value = _required_contract(revision)
        try:
            classification = classify_task_tree(definition, strict_contract=True)
        except TaskTreeClassificationError as error:
            raise ChildWorkflowGraphError("strict Workflow task tree is invalid") from error

        if classification.codex_job_calls or classification.mock_job_calls:
            raise ChildWorkflowGraphError("codex-job and mock-job are unsupported in a D6 graph")

        try:
            loop_plan = compile_structured_loop_plan(
                definition,
                strict_contract=contract,
            )
        except StructuredLoopError as error:
            raise ChildWorkflowGraphError("strict Workflow loop plan is invalid") from error
        has_child_calls = any(
            call.target == "codexbridge-workflow" for call in classification.calls
        )
        if loop_plan.is_d5_revision and has_child_calls:
            raise ChildWorkflowGraphError(
                "D5 revisions containing child calls are not supported in I1-A"
            )

        try:
            if has_child_calls:
                _validate_workflow_for_d6(
                    definition,
                    max_live_codex_jobs=revision.max_live_codex_jobs,
                    strict_contract=contract,
                )
            else:
                validate_workflow(
                    definition,
                    max_live_codex_jobs=revision.max_live_codex_jobs,
                    strict_contract=contract,
                )
        except OwsError as error:
            raise ChildWorkflowGraphError("strict Workflow validation failed") from error

        child_calls: list[_ResolvedCall] = []
        for call in classification.calls:
            if call.target != "codexbridge-workflow":
                continue
            try:
                definition_id, child_revision = _parse_d6_workflow_reference(
                    call.task_spec.get("with")
                )
            except OwsError as error:
                raise ChildWorkflowGraphError("child Workflow reference is invalid") from error
            child_calls.append(
                _ResolvedCall(
                    call=call,
                    callee=WorkflowRevisionKey(definition_id, child_revision),
                )
            )

        return _PendingRevision(
            key=key,
            classification=classification,
            calls=tuple(child_calls),
        )

    root_pending = prepare(root_key)
    prepared_by_key[root_key] = root_pending
    active.add(root_key)
    stack = [_TraversalFrame(root_pending)]
    while stack:
        frame = stack[-1]
        if frame.next_call >= len(frame.pending.calls):
            active.remove(frame.pending.key)
            stack.pop()
            continue

        resolved_call = frame.pending.calls[frame.next_call]
        frame.next_call += 1
        if len(edges) >= MAX_CHILD_WORKFLOW_GRAPH_EDGES:
            raise ChildWorkflowGraphError("child Workflow graph exceeds the technical edge limit")
        edges.append(
            ChildWorkflowGraphEdge(
                caller=frame.pending.key,
                node_pointer=resolved_call.call.node_pointer,
                callee=resolved_call.callee,
            )
        )

        child_key = resolved_call.callee
        if child_key in active:
            raise ChildWorkflowGraphError("child Workflow graph contains a cycle")
        if child_key in prepared_by_key:
            continue
        if child_key not in revisions:
            if len(revisions) >= MAX_CHILD_WORKFLOW_GRAPH_NODES:
                raise ChildWorkflowGraphError(
                    "child Workflow graph exceeds the technical node limit"
                )
            try:
                child_revision = resolver(child_key.definition_id, child_key.revision)
            except Exception as error:
                raise ChildWorkflowGraphError(
                    "pinned child Workflow revision could not be resolved"
                ) from error
            if (
                type(child_revision) is not StrictDefinitionRevision
                or child_revision.definition_id != child_key.definition_id
                or child_revision.revision != child_key.revision
            ):
                raise ChildWorkflowGraphError("child resolver returned a different pinned revision")
            revisions[child_key] = child_revision

        child_pending = prepare(child_key)
        prepared_by_key[child_key] = child_pending
        active.add(child_key)
        stack.append(_TraversalFrame(child_pending))

    if (
        any(item.classification.agent_calls for item in prepared_by_key.values())
        and root_revision.max_live_codex_jobs != 1
    ):
        raise ChildWorkflowGraphError(
            "an Agent-containing D6 graph requires the root max_live_codex_jobs=1 sentinel"
        )

    graph_node_values: list[ChildWorkflowGraphNode] = []
    for key, revision in revisions.items():
        contract, contract_sha256, binding_digest = _required_contract(revision)
        graph_node_values.append(
            ChildWorkflowGraphNode(
                definition_id=key.definition_id,
                revision=key.revision,
                source_sha256=revision.source_sha256,
                canonical_sha256=revision.canonical_sha256,
                contract_version=contract.contract_version,
                contract_sha256=contract_sha256,
                binding_digest=binding_digest,
                max_live_codex_jobs=revision.max_live_codex_jobs,
                local_capability=prepared_by_key[key].classification.kind.value,
            )
        )
    graph_nodes = tuple(
        sorted(graph_node_values, key=lambda node: (node.definition_id, node.revision))
    )
    graph_edges = tuple(
        sorted(
            edges,
            key=lambda edge: (
                edge.caller.definition_id,
                edge.caller.revision,
                edge.node_pointer,
                edge.callee.definition_id,
                edge.callee.revision,
            ),
        )
    )
    requires_agent = any(item.classification.agent_calls for item in prepared_by_key.values())
    graph_value = {
        "version": 1,
        "root": _key_value(root_key),
        "nodes": [_node_value(node) for node in graph_nodes],
        "edges": [_edge_value(edge) for edge in graph_edges],
        "requires_agent": requires_agent,
    }
    serialized = canonical_json(graph_value)
    digest = sha256_json({"domain": _GRAPH_DOMAIN, "graph": graph_value})
    return ChildWorkflowGraphPlan(
        root=root_key,
        nodes=graph_nodes,
        edges=graph_edges,
        requires_agent=requires_agent,
        canonical_json=serialized,
        graph_sha256=digest,
    )


def _revision_key(revision: StrictDefinitionRevision) -> WorkflowRevisionKey:
    if type(revision) is not StrictDefinitionRevision:
        raise ChildWorkflowGraphError("root must be a verified strict definition revision")
    definition_id = revision.definition_id
    if type(definition_id) is not str:
        raise ChildWorkflowGraphError("strict revision identity is invalid")
    try:
        if str(uuid.UUID(definition_id)) != definition_id:
            raise ValueError
    except (ValueError, AttributeError):
        raise ChildWorkflowGraphError("strict revision identity is invalid") from None
    if type(revision.revision) is not int or revision.revision <= 0:
        raise ChildWorkflowGraphError("strict revision identity is invalid")
    return WorkflowRevisionKey(definition_id, revision.revision)


def _required_contract(
    revision: StrictDefinitionRevision,
) -> tuple[CompiledContract, str, str]:
    contract = revision.contract
    contract_sha256 = revision.contract_sha256
    binding_digest = revision.binding_digest
    if (
        type(contract) is not CompiledContract
        or type(contract_sha256) is not str
        or type(binding_digest) is not str
    ):
        raise ChildWorkflowGraphError("D6 requires an exact strict definition contract")
    return contract, contract_sha256, binding_digest


def _validate_revision_identity(
    revision: StrictDefinitionRevision,
    key: WorkflowRevisionKey,
) -> dict[str, Any]:
    if (
        type(revision) is not StrictDefinitionRevision
        or revision.definition_id != key.definition_id
        or revision.revision != key.revision
        or not revision.is_strict
        or type(revision.contract) is not CompiledContract
        or type(revision.max_live_codex_jobs) is not int
        or revision.max_live_codex_jobs not in {1, 2, 3}
    ):
        raise ChildWorkflowGraphError(
            "D6 requires an exact strict definition revision and contract"
        )
    digest_fields = (
        revision.source_sha256,
        revision.canonical_sha256,
        revision.contract_sha256,
        revision.binding_digest,
    )
    if any(type(value) is not str or not _SHA256.fullmatch(value) for value in digest_fields):
        raise ChildWorkflowGraphError("strict revision digest identity is invalid")
    if type(revision.source_yaml) is not str or type(revision.definition) is not dict:
        raise ChildWorkflowGraphError("strict revision content is invalid")
    try:
        source_bytes = revision.source_yaml.encode("utf-8", errors="strict")
        if hashlib.sha256(source_bytes).hexdigest() != revision.source_sha256:
            raise ValueError
        parsed_definition = yaml.safe_load(revision.source_yaml)
        if type(parsed_definition) is not dict:
            raise ValueError
        source_canonical = canonical_json(parsed_definition)
        detached_definition = parse_strict_json(canonical_json(revision.definition))
        if (
            type(detached_definition) is not dict
            or canonical_json(detached_definition) != source_canonical
        ):
            raise ValueError
        if (
            hashlib.sha256((source_canonical + "\n").encode("utf-8")).hexdigest()
            != revision.canonical_sha256
        ):
            raise ValueError

        contract_json = revision.contract_json_canonical
        if (
            type(contract_json) is not str
            or contract_json != revision.contract.contract_json_canonical
        ):
            raise ValueError
        parsed_contract = parse_strict_json(contract_json)
        if canonical_json(parsed_contract) != contract_json:
            raise ValueError
        recompiled_contract = compile_contract(parsed_contract)
        if recompiled_contract != revision.contract:
            raise ValueError
        contract_sha256, binding_digest = _contract_binding(
            key.definition_id,
            key.revision,
            revision.source_sha256,
            revision.canonical_sha256,
            revision.max_live_codex_jobs,
            recompiled_contract,
        )
        if contract_sha256 != revision.contract_sha256 or binding_digest != revision.binding_digest:
            raise ValueError
    except Exception as error:
        raise ChildWorkflowGraphError(
            "strict revision content does not match its verified identity"
        ) from error
    return detached_definition


def _key_value(key: WorkflowRevisionKey) -> dict[str, Any]:
    return {"definition_id": key.definition_id, "revision": key.revision}


def _node_value(node: ChildWorkflowGraphNode) -> dict[str, Any]:
    return {
        "definition_id": node.definition_id,
        "revision": node.revision,
        "source_sha256": node.source_sha256,
        "canonical_sha256": node.canonical_sha256,
        "contract_version": node.contract_version,
        "contract_sha256": node.contract_sha256,
        "binding_digest": node.binding_digest,
        "max_live_codex_jobs": node.max_live_codex_jobs,
        "local_capability": node.local_capability,
    }


def _edge_value(edge: ChildWorkflowGraphEdge) -> dict[str, Any]:
    return {
        "caller": _key_value(edge.caller),
        "node_pointer": edge.node_pointer,
        "callee": _key_value(edge.callee),
    }
