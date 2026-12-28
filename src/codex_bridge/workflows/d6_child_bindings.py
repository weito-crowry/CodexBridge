"""Isolated D6 v3 root and child invocation bindings for I1-B.

These value objects are intentionally not connected to production admission or
the v2 snapshot reader.  The graph is recompiled from pinned strict revisions
before a v3 root context is created.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

from .child_workflow_graph import (
    ChildWorkflowGraphEdge,
    ChildWorkflowGraphError,
    ChildWorkflowGraphNode,
    ChildWorkflowGraphPlan,
    WorkflowRevisionKey,
    validate_d6_definition,
)
from .contracts import (
    CompiledContract,
    ContractError,
    canonical_json,
    parse_strict_json,
    sha256_json,
)
from .strict_definitions import StrictDefinitionRevision
from .strict_manifest import (
    _MANIFEST_FIELDS,
    _MAX_MANIFEST_BYTES,
    StrictWorkflowManifestV2,
    StrictWorkflowSnapshotError,
    _parse_manifest_timestamp,
    _validate_manifest_mapping,
    _validate_run_id,
    _validate_sha256,
    _validate_uuid,
    strict_request_digest_v2,
)

_ROOT_GRAPH_FILENAME = "child-workflow-graph.json"
_REQUEST_V3_DOMAIN = "codexbridge-workflow-request-v3"
_CHILD_INVOCATION_DOMAIN = "codexbridge-child-invocation-v1"
_CHILD_BINDING_DOMAIN = "codexbridge-child-binding-v1"
_V3_MANIFEST_FIELDS = _MANIFEST_FIELDS | frozenset({"graph_sha256", "graph_filename"})
_VERIFIED_CONTEXT_SEAL = object()


class D6BindingError(ValueError):
    """Value-free failure for a malformed or mismatched D6 binding."""


@dataclass(frozen=True, slots=True, repr=False)
class D6RootManifestV3:
    run_format_version: int = field(repr=False)
    workflow_id: str = field(repr=False)
    run_id: str = field(repr=False)
    workflow_source: str = field(repr=False)
    mode: str = field(repr=False)
    workspace_root: str = field(repr=False)
    max_live_codex_jobs: int = field(repr=False)
    max_tasks: int = field(repr=False)
    created_at: str = field(repr=False)
    request_digest: str = field(repr=False)
    definition_id: str = field(repr=False)
    definition_revision: int = field(repr=False)
    definition_sha256: str = field(repr=False)
    source_sha256: str = field(repr=False)
    contract_version: int = field(repr=False)
    contract_sha256: str = field(repr=False)
    binding_digest: str = field(repr=False)
    input_sha256: str = field(repr=False)
    normalized_input_sha256: str = field(repr=False)
    variable_store_filename: str = field(repr=False)
    variable_store_schema_version: int = field(repr=False)
    graph_sha256: str = field(repr=False)
    graph_filename: str = field(repr=False)

    def __repr__(self) -> str:
        return "D6RootManifestV3(<verified>)"

    def to_dict(self) -> dict[str, object]:
        value: dict[str, object] = {
            "run_format_version": self.run_format_version,
            "workflow_id": self.workflow_id,
            "run_id": self.run_id,
            "workflow_source": self.workflow_source,
            "mode": self.mode,
            "workspace_root": self.workspace_root,
            "max_live_codex_jobs": self.max_live_codex_jobs,
            "max_tasks": self.max_tasks,
            "created_at": self.created_at,
            "request_digest": self.request_digest,
            "definition_id": self.definition_id,
            "definition_revision": self.definition_revision,
            "definition_sha256": self.definition_sha256,
            "source_sha256": self.source_sha256,
            "contract_version": self.contract_version,
            "contract_sha256": self.contract_sha256,
            "binding_digest": self.binding_digest,
            "input_sha256": self.input_sha256,
            "normalized_input_sha256": self.normalized_input_sha256,
            "variable_store_filename": self.variable_store_filename,
            "variable_store_schema_version": self.variable_store_schema_version,
            "graph_sha256": self.graph_sha256,
            "graph_filename": self.graph_filename,
        }
        _validate_v3_manifest_mapping(value)
        return value


@dataclass(frozen=True, slots=True, repr=False)
class D6RootReservationAnchorV1:
    version: int = field(repr=False)
    client_request_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    run_id: str = field(repr=False)
    request_digest: str = field(repr=False)
    definition_id: str = field(repr=False)
    definition_revision: int = field(repr=False)
    source_sha256: str = field(repr=False)
    run_format_version: int = field(repr=False)
    contract_version: int = field(repr=False)
    contract_sha256: str = field(repr=False)
    binding_digest: str = field(repr=False)
    normalized_input_sha256: str = field(repr=False)
    created_at: str = field(repr=False)
    graph_sha256: str = field(repr=False)

    def __repr__(self) -> str:
        return "D6RootReservationAnchorV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6VerifiedRootContextV1:
    manifest: D6RootManifestV3 = field(repr=False)
    root_anchor: D6RootReservationAnchorV1 = field(repr=False)
    graph_plan: ChildWorkflowGraphPlan = field(repr=False)
    _seal: object = field(default=None, repr=False, compare=False)

    def __repr__(self) -> str:
        return "D6VerifiedRootContextV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class ChildInvocationIdentityV1:
    invocation_sha256: str = field(repr=False)
    child_execution_id: str = field(repr=False)
    child_workflow_id: str = field(repr=False)

    def __repr__(self) -> str:
        return "ChildInvocationIdentityV1(<derived>)"


@dataclass(frozen=True, slots=True, repr=False)
class ChildInvocationBindingV1:
    version: int = field(repr=False)
    invocation_sha256: str = field(repr=False)
    child_execution_id: str = field(repr=False)
    child_workflow_id: str = field(repr=False)
    root_run_id: str = field(repr=False)
    root_workflow_id: str = field(repr=False)
    root_request_digest: str = field(repr=False)
    graph_sha256: str = field(repr=False)
    parent_execution_id: str = field(repr=False)
    parent_workflow_id: str = field(repr=False)
    parent_definition_id: str = field(repr=False)
    parent_definition_revision: int = field(repr=False)
    node_pointer: str = field(repr=False)
    iteration_vector: tuple[int, ...] = field(repr=False)
    child_definition_id: str = field(repr=False)
    child_definition_revision: int = field(repr=False)
    child_source_sha256: str = field(repr=False)
    child_canonical_sha256: str = field(repr=False)
    child_contract_version: int = field(repr=False)
    child_contract_sha256: str = field(repr=False)
    child_definition_binding_digest: str = field(repr=False)
    child_max_live_codex_jobs: int = field(repr=False)
    normalized_input_sha256: str = field(repr=False)
    binding_sha256: str = field(repr=False)

    def __repr__(self) -> str:
        return "ChildInvocationBindingV1(<verified>)"


def strict_request_digest_v3(
    *,
    workflow: object,
    workspace_root: str,
    max_live_codex_jobs: int,
    definition_id: str,
    definition_revision: int,
    source_sha256: str,
    contract_version: int,
    contract_sha256: str,
    binding_digest: str,
    normalized_input_sha256: str,
    graph_sha256: str,
) -> str:
    """Compute the D6 v3 root reservation digest without changing v2."""
    try:
        strict_request_digest_v2(
            workflow=workflow,
            workspace_root=workspace_root,
            max_live_codex_jobs=max_live_codex_jobs,
            definition_id=definition_id,
            definition_revision=definition_revision,
            source_sha256=source_sha256,
            contract_version=contract_version,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            normalized_input_sha256=normalized_input_sha256,
        )
        _validate_sha256(graph_sha256)
        isolated_workflow = parse_strict_json(canonical_json(workflow))
        return sha256_json(
            {
                "domain": _REQUEST_V3_DOMAIN,
                "workflow": isolated_workflow,
                "workspace_root": workspace_root,
                "max_live_codex_jobs": max_live_codex_jobs,
                "definition_id": definition_id,
                "definition_revision": definition_revision,
                "source_sha256": source_sha256,
                "contract_version": contract_version,
                "contract_sha256": contract_sha256,
                "binding_digest": binding_digest,
                "normalized_input_sha256": normalized_input_sha256,
                "graph_sha256": graph_sha256,
            }
        )
    except Exception as error:
        if isinstance(error, D6BindingError):
            raise
        raise D6BindingError("D6 v3 request binding is invalid") from None


def create_d6_root_manifest_v3(
    base_v2: StrictWorkflowManifestV2,
    graph_plan: ChildWorkflowGraphPlan,
    root_revision: StrictDefinitionRevision,
    resolver: Callable[[str, int], StrictDefinitionRevision],
) -> D6RootManifestV3:
    """Build an isolated v3 manifest from a verified v2-shaped root input."""
    try:
        if type(base_v2) is not StrictWorkflowManifestV2:
            raise D6BindingError("D6 root requires an exact v2-shaped manifest")
        base: dict[str, Any] = base_v2.to_dict()
        if type(root_revision) is not StrictDefinitionRevision:
            raise D6BindingError("D6 root requires a verified strict revision")
        checked_plan = _recompile_graph(root_revision, resolver, graph_plan)
        root_node = _root_node(checked_plan)
        if not _node_matches_manifest(root_node, base, root_revision):
            raise D6BindingError("D6 root node does not match the pinned revision")
        digest = strict_request_digest_v3(
            workflow=root_revision.definition,
            workspace_root=base["workspace_root"],
            max_live_codex_jobs=base["max_live_codex_jobs"],
            definition_id=base["definition_id"],
            definition_revision=base["definition_revision"],
            source_sha256=base["source_sha256"],
            contract_version=base["contract_version"],
            contract_sha256=base["contract_sha256"],
            binding_digest=base["binding_digest"],
            normalized_input_sha256=base["normalized_input_sha256"],
            graph_sha256=checked_plan.graph_sha256,
        )
        value: dict[str, Any] = dict(base)
        value.update(
            run_format_version=3,
            request_digest=digest,
            graph_sha256=checked_plan.graph_sha256,
            graph_filename=_ROOT_GRAPH_FILENAME,
        )
        _validate_v3_manifest_mapping(value)
        return D6RootManifestV3(**value)
    except D6BindingError:
        raise
    except Exception:
        raise D6BindingError("D6 root manifest could not be created") from None


def serialize_d6_root_manifest_v3(manifest: D6RootManifestV3) -> bytes:
    try:
        if type(manifest) is not D6RootManifestV3:
            raise D6BindingError("D6 v3 manifest type is invalid")
        payload = canonical_json(manifest.to_dict()).encode("utf-8", errors="strict")
        if len(payload) > _MAX_MANIFEST_BYTES:
            raise D6BindingError("D6 v3 manifest exceeds the size limit")
        return payload
    except D6BindingError:
        raise
    except Exception:
        raise D6BindingError("D6 v3 manifest is invalid") from None


def serialize_d6_child_graph_plan_v1(context: D6VerifiedRootContextV1) -> bytes:
    """Serialize the graph from a verified root context with no trailing newline."""
    try:
        _verify_context_shape(context)
        plan = context.graph_plan
        _verify_graph_plan_integrity(plan)
        return plan.canonical_json.encode("utf-8", errors="strict")
    except D6BindingError:
        raise
    except Exception:
        raise D6BindingError("D6 graph plan is invalid") from None


def parse_d6_root_manifest_v3(payload: bytes) -> D6RootManifestV3:
    try:
        if type(payload) is not bytes or len(payload) > _MAX_MANIFEST_BYTES:
            raise D6BindingError("D6 v3 manifest is invalid")
        value = parse_strict_json(payload)
        _validate_v3_manifest_mapping(value)
        if canonical_json(value).encode("utf-8") != payload:
            raise D6BindingError("D6 v3 manifest is not canonical")
        return D6RootManifestV3(**value)
    except D6BindingError:
        raise
    except (ContractError, StrictWorkflowSnapshotError, TypeError, ValueError):
        raise D6BindingError("D6 v3 manifest is invalid") from None


def verify_d6_root_context(
    manifest: D6RootManifestV3,
    anchor: D6RootReservationAnchorV1,
    graph_plan: ChildWorkflowGraphPlan,
    root_revision: StrictDefinitionRevision,
    resolver: Callable[[str, int], StrictDefinitionRevision],
) -> D6VerifiedRootContextV1:
    """Recompile and compare every root, graph, and reservation identity."""
    try:
        if type(manifest) is not D6RootManifestV3:
            raise D6BindingError("D6 v3 manifest type is invalid")
        _validate_v3_manifest_mapping(manifest.to_dict())
        if type(root_revision) is not StrictDefinitionRevision:
            raise D6BindingError("D6 root revision type is invalid")
        checked_plan = _recompile_graph(root_revision, resolver, graph_plan)
        value = manifest.to_dict()
        root_node = _root_node(checked_plan)
        if not _node_matches_manifest(root_node, value, root_revision):
            raise D6BindingError("D6 root node does not match its manifest")
        if manifest.graph_sha256 != checked_plan.graph_sha256:
            raise D6BindingError("D6 graph digest does not match its manifest")
        expected_request_digest = strict_request_digest_v3(
            workflow=root_revision.definition,
            workspace_root=manifest.workspace_root,
            max_live_codex_jobs=manifest.max_live_codex_jobs,
            definition_id=manifest.definition_id,
            definition_revision=manifest.definition_revision,
            source_sha256=manifest.source_sha256,
            contract_version=manifest.contract_version,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            normalized_input_sha256=manifest.normalized_input_sha256,
            graph_sha256=manifest.graph_sha256,
        )
        if expected_request_digest != manifest.request_digest:
            raise D6BindingError("D6 request digest mismatch")
        verified_anchor = _normalize_anchor(anchor)
        if not _anchor_matches_manifest(verified_anchor, manifest):
            raise D6BindingError("D6 reservation anchor mismatch")
        return D6VerifiedRootContextV1(
            manifest,
            verified_anchor,
            checked_plan,
            _seal=_VERIFIED_CONTEXT_SEAL,
        )
    except D6BindingError:
        raise
    except Exception:
        raise D6BindingError("D6 root context is invalid") from None


def derive_child_invocation_identity_v1(
    *,
    root_run_id: str,
    root_workflow_id: str,
    root_request_digest: str,
    graph_sha256: str,
    parent_execution_id: str,
    parent_workflow_id: str,
    node_pointer: str,
    iteration_vector: tuple[int, ...] | list[int],
) -> ChildInvocationIdentityV1:
    try:
        _validate_run_id(root_run_id)
        _validate_uuid(root_workflow_id)
        _validate_sha256(root_request_digest)
        _validate_sha256(graph_sha256)
        _validate_parent_execution_id(parent_execution_id)
        _validate_uuid(parent_workflow_id)
        _validate_pointer(node_pointer)
        vector = _validate_vector(iteration_vector)
        digest = sha256_json(
            {
                "domain": _CHILD_INVOCATION_DOMAIN,
                "root_run_id": root_run_id,
                "root_workflow_id": root_workflow_id,
                "root_request_digest": root_request_digest,
                "graph_sha256": graph_sha256,
                "parent_execution_id": parent_execution_id,
                "parent_workflow_id": parent_workflow_id,
                "node_pointer": node_pointer,
                "iteration_vector": list(vector),
            }
        )
        execution_id = f"run-{digest[:32]}"
        workflow_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, "urn:codexbridge:d6:child-workflow:" + digest)
        )
        if execution_id == root_run_id or workflow_id == root_workflow_id:
            raise D6BindingError("D6 child identity collides with the root")
        return ChildInvocationIdentityV1(digest, execution_id, workflow_id)
    except D6BindingError:
        raise
    except Exception:
        raise D6BindingError("D6 child invocation identity is invalid") from None


def make_child_invocation_binding_v1(
    context: D6VerifiedRootContextV1,
    parent: ChildInvocationBindingV1 | None,
    node_pointer: str,
    iteration_vector: tuple[int, ...] | list[int],
    normalized_input_sha256: str,
) -> ChildInvocationBindingV1:
    try:
        _verify_context_shape(context)
        _validate_pointer(node_pointer)
        vector = _validate_vector(iteration_vector)
        _validate_sha256(normalized_input_sha256)
        if parent is None:
            parent_execution_id = context.manifest.run_id
            parent_workflow_id = context.manifest.workflow_id
            parent_definition_id = context.manifest.definition_id
            parent_revision = context.manifest.definition_revision
        else:
            _verify_child_binding_self(parent, context)
            parent_execution_id = parent.child_execution_id
            parent_workflow_id = parent.child_workflow_id
            parent_definition_id = parent.child_definition_id
            parent_revision = parent.child_definition_revision

        callee = _edge_callee(
            context.graph_plan, parent_definition_id, parent_revision, node_pointer
        )
        node = _node(context.graph_plan, callee)
        identity = derive_child_invocation_identity_v1(
            root_run_id=context.manifest.run_id,
            root_workflow_id=context.manifest.workflow_id,
            root_request_digest=context.manifest.request_digest,
            graph_sha256=context.manifest.graph_sha256,
            parent_execution_id=parent_execution_id,
            parent_workflow_id=parent_workflow_id,
            node_pointer=node_pointer,
            iteration_vector=vector,
        )
        payload: dict[str, Any] = {
            "version": 1,
            "invocation_sha256": identity.invocation_sha256,
            "child_execution_id": identity.child_execution_id,
            "child_workflow_id": identity.child_workflow_id,
            "root_run_id": context.manifest.run_id,
            "root_workflow_id": context.manifest.workflow_id,
            "root_request_digest": context.manifest.request_digest,
            "graph_sha256": context.manifest.graph_sha256,
            "parent_execution_id": parent_execution_id,
            "parent_workflow_id": parent_workflow_id,
            "parent_definition_id": parent_definition_id,
            "parent_definition_revision": parent_revision,
            "node_pointer": node_pointer,
            "iteration_vector": vector,
            "child_definition_id": callee.definition_id,
            "child_definition_revision": callee.revision,
            "child_source_sha256": node.source_sha256,
            "child_canonical_sha256": node.canonical_sha256,
            "child_contract_version": node.contract_version,
            "child_contract_sha256": node.contract_sha256,
            "child_definition_binding_digest": node.binding_digest,
            "child_max_live_codex_jobs": node.max_live_codex_jobs,
            "normalized_input_sha256": normalized_input_sha256,
        }
        binding_digest = _child_binding_digest(payload)
        return ChildInvocationBindingV1(**payload, binding_sha256=binding_digest)
    except D6BindingError:
        raise
    except Exception:
        raise D6BindingError("D6 child invocation binding is invalid") from None


def verify_child_invocation_binding_v1(
    binding: ChildInvocationBindingV1,
    context: D6VerifiedRootContextV1,
    parent: ChildInvocationBindingV1 | None,
) -> ChildInvocationBindingV1:
    try:
        if type(binding) is not ChildInvocationBindingV1:
            raise D6BindingError("D6 child binding type is invalid")
        _verify_context_shape(context)
        _verify_child_binding_self(binding, context)
        if parent is None:
            if (
                binding.parent_execution_id != context.manifest.run_id
                or binding.parent_workflow_id != context.manifest.workflow_id
                or binding.parent_definition_id != context.manifest.definition_id
                or binding.parent_definition_revision != context.manifest.definition_revision
            ):
                raise D6BindingError("D6 child binding is not rooted at this execution")
        else:
            _verify_child_binding_self(parent, context)
            if (
                binding.parent_execution_id != parent.child_execution_id
                or binding.parent_workflow_id != parent.child_workflow_id
                or binding.parent_definition_id != parent.child_definition_id
                or binding.parent_definition_revision != parent.child_definition_revision
            ):
                raise D6BindingError("D6 child binding parent mismatch")
        return binding
    except D6BindingError:
        raise
    except Exception:
        raise D6BindingError("D6 child binding is invalid") from None


def _validate_v3_manifest_mapping(value: object) -> None:
    if type(value) is not dict or set(value) != _V3_MANIFEST_FIELDS:
        raise D6BindingError("D6 v3 manifest fields are invalid")
    if (
        type(value.get("run_format_version")) is not int
        or value["run_format_version"] != 3
        or type(value.get("graph_filename")) is not str
        or value["graph_filename"] != _ROOT_GRAPH_FILENAME
    ):
        raise D6BindingError("D6 v3 manifest version or graph file is invalid")
    _validate_sha256(value.get("graph_sha256"))
    projected = {key: item for key, item in value.items() if key in _MANIFEST_FIELDS}
    projected["run_format_version"] = 2
    try:
        _validate_manifest_mapping(projected)
    except Exception:
        raise D6BindingError("D6 v3 manifest fields are invalid") from None


def _recompile_graph(
    root_revision: StrictDefinitionRevision,
    resolver: Callable[[str, int], StrictDefinitionRevision],
    supplied_plan: ChildWorkflowGraphPlan,
) -> ChildWorkflowGraphPlan:
    if type(supplied_plan) is not ChildWorkflowGraphPlan:
        raise D6BindingError("D6 graph plan type is invalid")
    try:
        recomputed = validate_d6_definition(root_revision, resolver)
    except (ChildWorkflowGraphError, TypeError, ValueError):
        raise D6BindingError("D6 graph could not be verified") from None
    _verify_graph_plan_integrity(recomputed)
    if supplied_plan != recomputed:
        raise D6BindingError("D6 graph plan does not match pinned revisions")
    return recomputed


def _verify_graph_plan_integrity(plan: ChildWorkflowGraphPlan) -> None:
    if type(plan.root) is not WorkflowRevisionKey or type(plan.nodes) is not tuple:
        raise D6BindingError("D6 graph plan shape is invalid")
    if type(plan.edges) is not tuple or type(plan.requires_agent) is not bool:
        raise D6BindingError("D6 graph plan shape is invalid")
    _validate_graph_key(plan.root)
    value = _graph_value(plan.root, plan.nodes, plan.edges, plan.requires_agent)
    node_keys = {(node.definition_id, node.revision) for node in plan.nodes}
    if (
        len(node_keys) != len(plan.nodes)
        or (plan.root.definition_id, plan.root.revision) not in node_keys
    ):
        raise D6BindingError("D6 graph node membership is invalid")
    if not plan.edges and len(node_keys) != 1:
        raise D6BindingError("D6 root-only graph must contain only its root node")
    if any(
        (edge.caller.definition_id, edge.caller.revision) not in node_keys
        or (edge.callee.definition_id, edge.callee.revision) not in node_keys
        for edge in plan.edges
    ):
        raise D6BindingError("D6 graph edge membership is invalid")
    if (
        tuple(sorted(plan.nodes, key=lambda item: (item.definition_id, item.revision)))
        != plan.nodes
    ):
        raise D6BindingError("D6 graph node order is not canonical")
    if (
        tuple(
            sorted(
                plan.edges,
                key=lambda item: (
                    item.caller.definition_id,
                    item.caller.revision,
                    item.node_pointer,
                    item.callee.definition_id,
                    item.callee.revision,
                ),
            )
        )
        != plan.edges
    ):
        raise D6BindingError("D6 graph edge order is not canonical")
    serialized = canonical_json(value)
    digest = sha256_json({"domain": "codexbridge-child-workflow-graph-v1", "graph": value})
    if plan.canonical_json != serialized or plan.graph_sha256 != digest:
        raise D6BindingError("D6 graph digest is invalid")


def _graph_value(
    root: WorkflowRevisionKey,
    nodes: tuple[ChildWorkflowGraphNode, ...],
    edges: tuple[ChildWorkflowGraphEdge, ...],
    requires_agent: bool,
) -> dict[str, object]:
    node_values: list[dict[str, object]] = []
    for node in nodes:
        if type(node) is not ChildWorkflowGraphNode:
            raise D6BindingError("D6 graph node is invalid")
        _validate_graph_key(WorkflowRevisionKey(node.definition_id, node.revision))
        for digest in (
            node.source_sha256,
            node.canonical_sha256,
            node.contract_sha256,
            node.binding_digest,
        ):
            _validate_sha256(digest)
        if (
            type(node.contract_version) is not int
            or node.contract_version != 1
            or type(node.max_live_codex_jobs) is not int
            or node.max_live_codex_jobs not in {1, 2, 3}
            or type(node.local_capability) is not str
        ):
            raise D6BindingError("D6 graph node values are invalid")
        node_values.append(
            {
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
        )
    edge_values: list[dict[str, object]] = []
    for edge in edges:
        if (
            type(edge) is not ChildWorkflowGraphEdge
            or type(edge.caller) is not WorkflowRevisionKey
            or type(edge.callee) is not WorkflowRevisionKey
        ):
            raise D6BindingError("D6 graph edge is invalid")
        _validate_graph_key(edge.caller)
        _validate_graph_key(edge.callee)
        _validate_pointer(edge.node_pointer)
        edge_values.append(
            {
                "caller": {
                    "definition_id": edge.caller.definition_id,
                    "revision": edge.caller.revision,
                },
                "node_pointer": edge.node_pointer,
                "callee": {
                    "definition_id": edge.callee.definition_id,
                    "revision": edge.callee.revision,
                },
            }
        )
    return {
        "version": 1,
        "root": {"definition_id": root.definition_id, "revision": root.revision},
        "nodes": node_values,
        "edges": edge_values,
        "requires_agent": requires_agent,
    }


def _root_node(plan: ChildWorkflowGraphPlan) -> ChildWorkflowGraphNode:
    matches = [
        node
        for node in plan.nodes
        if (node.definition_id, node.revision) == (plan.root.definition_id, plan.root.revision)
    ]
    if len(matches) != 1 or (not plan.edges and len(plan.nodes) != 1):
        raise D6BindingError("D6 root graph shape is invalid")
    return matches[0]


def _node_matches_manifest(
    node: ChildWorkflowGraphNode,
    value: dict[str, object],
    revision: StrictDefinitionRevision,
) -> bool:
    contract = revision.contract
    return bool(
        type(contract) is CompiledContract
        and node.definition_id == value.get("definition_id")
        and node.revision == value.get("definition_revision")
        and node.source_sha256 == revision.source_sha256 == value.get("source_sha256")
        and node.canonical_sha256 == revision.canonical_sha256
        and node.contract_version == contract.contract_version == value.get("contract_version")
        and node.contract_sha256 == revision.contract_sha256 == value.get("contract_sha256")
        and node.binding_digest == revision.binding_digest == value.get("binding_digest")
        and node.max_live_codex_jobs
        == revision.max_live_codex_jobs
        == value.get("max_live_codex_jobs")
        and revision.definition_id == value.get("definition_id")
        and revision.revision == value.get("definition_revision")
    )


def _normalize_anchor(anchor: object) -> D6RootReservationAnchorV1:
    if type(anchor) is D6RootReservationAnchorV1:
        result = anchor
    else:
        raise D6BindingError("D6 root reservation anchor type is invalid")
    from .strict_requests import _REQUEST_ID

    if (
        type(result.version) is not int
        or result.version != 1
        or type(result.client_request_id) is not str
        or _REQUEST_ID.fullmatch(result.client_request_id) is None
        or type(result.run_format_version) is not int
        or result.run_format_version != 3
        or type(result.definition_revision) is not int
        or result.definition_revision < 1
        or type(result.contract_version) is not int
        or result.contract_version != 1
    ):
        raise D6BindingError("D6 root reservation anchor fields are invalid")
    _validate_uuid(result.workflow_id)
    _validate_run_id(result.run_id)
    _validate_uuid(result.definition_id)
    _parse_manifest_timestamp(result.created_at)
    for digest in (
        result.request_digest,
        result.source_sha256,
        result.contract_sha256,
        result.binding_digest,
        result.normalized_input_sha256,
        result.graph_sha256,
    ):
        _validate_sha256(digest)
    return result


def _anchor_matches_manifest(
    anchor: D6RootReservationAnchorV1,
    manifest: D6RootManifestV3,
) -> bool:
    return bool(
        anchor.workflow_id == manifest.workflow_id
        and anchor.run_id == manifest.run_id
        and anchor.request_digest == manifest.request_digest
        and anchor.definition_id == manifest.definition_id
        and anchor.definition_revision == manifest.definition_revision
        and anchor.source_sha256 == manifest.source_sha256
        and anchor.run_format_version == manifest.run_format_version
        and anchor.contract_version == manifest.contract_version
        and anchor.contract_sha256 == manifest.contract_sha256
        and anchor.binding_digest == manifest.binding_digest
        and anchor.normalized_input_sha256 == manifest.normalized_input_sha256
        and anchor.created_at == manifest.created_at
        and anchor.graph_sha256 == manifest.graph_sha256
    )


def _verify_context_shape(context: D6VerifiedRootContextV1) -> None:
    if type(context) is not D6VerifiedRootContextV1:
        raise D6BindingError("D6 root context type is invalid")
    if context._seal is not _VERIFIED_CONTEXT_SEAL:
        raise D6BindingError("D6 root context was not verified")
    _validate_v3_manifest_mapping(context.manifest.to_dict())
    anchor = _normalize_anchor(context.root_anchor)
    if not _anchor_matches_manifest(anchor, context.manifest):
        raise D6BindingError("D6 root context anchor mismatch")
    if type(context.graph_plan) is not ChildWorkflowGraphPlan:
        raise D6BindingError("D6 root context graph is invalid")
    _verify_graph_plan_integrity(context.graph_plan)
    if (
        context.graph_plan.graph_sha256 != context.manifest.graph_sha256
        or context.graph_plan.root.definition_id != context.manifest.definition_id
        or context.graph_plan.root.revision != context.manifest.definition_revision
    ):
        raise D6BindingError("D6 root context graph mismatch")
    _root_node(context.graph_plan)


def _edge_callee(
    plan: ChildWorkflowGraphPlan,
    parent_definition_id: str,
    parent_revision: int,
    pointer: str,
) -> WorkflowRevisionKey:
    matches = [
        edge.callee
        for edge in plan.edges
        if edge.caller == WorkflowRevisionKey(parent_definition_id, parent_revision)
        and edge.node_pointer == pointer
    ]
    if len(matches) != 1:
        raise D6BindingError("D6 call pointer is not a unique pinned graph edge")
    return matches[0]


def _node(
    plan: ChildWorkflowGraphPlan,
    key: WorkflowRevisionKey,
) -> ChildWorkflowGraphNode:
    matches = [
        node
        for node in plan.nodes
        if (node.definition_id, node.revision) == (key.definition_id, key.revision)
    ]
    if len(matches) != 1:
        raise D6BindingError("D6 graph target is missing or ambiguous")
    return matches[0]


def _validate_child_binding_values(binding: ChildInvocationBindingV1) -> None:
    if binding.version != 1 or type(binding.version) is not int:
        raise D6BindingError("D6 child binding version is invalid")
    _validate_sha256(binding.invocation_sha256)
    _validate_run_id(binding.child_execution_id)
    _validate_uuid(binding.child_workflow_id)
    _validate_run_id(binding.root_run_id)
    _validate_uuid(binding.root_workflow_id)
    _validate_sha256(binding.root_request_digest)
    _validate_sha256(binding.graph_sha256)
    _validate_parent_execution_id(binding.parent_execution_id)
    _validate_uuid(binding.parent_workflow_id)
    _validate_uuid(binding.parent_definition_id)
    if (
        type(binding.parent_definition_revision) is not int
        or binding.parent_definition_revision < 1
    ):
        raise D6BindingError("D6 parent revision is invalid")
    _validate_pointer(binding.node_pointer)
    _validate_vector(binding.iteration_vector)
    _validate_uuid(binding.child_definition_id)
    if type(binding.child_definition_revision) is not int or binding.child_definition_revision < 1:
        raise D6BindingError("D6 child revision is invalid")
    for digest in (
        binding.child_source_sha256,
        binding.child_canonical_sha256,
        binding.child_contract_sha256,
        binding.child_definition_binding_digest,
        binding.normalized_input_sha256,
        binding.binding_sha256,
    ):
        _validate_sha256(digest)
    if (
        type(binding.child_contract_version) is not int
        or binding.child_contract_version != 1
        or type(binding.child_max_live_codex_jobs) is not int
        or binding.child_max_live_codex_jobs not in {1, 2, 3}
    ):
        raise D6BindingError("D6 child contract or limit is invalid")
    if _child_binding_digest(_child_binding_payload(binding)) != binding.binding_sha256:
        raise D6BindingError("D6 child binding digest mismatch")


def _child_binding_payload(binding: ChildInvocationBindingV1) -> dict[str, object]:
    return {
        name: getattr(binding, name)
        for name in ChildInvocationBindingV1.__dataclass_fields__
        if name != "binding_sha256"
    }


def _child_binding_digest(payload: dict[str, object]) -> str:
    serializable = dict(payload)
    vector = serializable.get("iteration_vector")
    if type(vector) is tuple:
        serializable["iteration_vector"] = list(vector)
    return sha256_json({"domain": _CHILD_BINDING_DOMAIN, "binding": serializable})


def _validate_parent_execution_id(value: object) -> None:
    try:
        _validate_run_id(value)
    except Exception:
        raise D6BindingError("D6 parent execution identity is invalid") from None


def _validate_pointer(value: object) -> None:
    if type(value) is not str or not value.startswith("/"):
        raise D6BindingError("D6 node pointer is invalid")
    for token in value.split("/")[1:]:
        index = 0
        while index < len(token):
            if token[index] == "~":
                if index + 1 >= len(token) or token[index + 1] not in "01":
                    raise D6BindingError("D6 node pointer is invalid")
                index += 2
            else:
                index += 1


def _validate_graph_key(key: WorkflowRevisionKey) -> None:
    if type(key) is not WorkflowRevisionKey:
        raise D6BindingError("D6 graph revision key is invalid")
    _validate_uuid(key.definition_id)
    if type(key.revision) is not int or key.revision < 1:
        raise D6BindingError("D6 graph revision key is invalid")


def _validate_vector(value: object) -> tuple[int, ...]:
    if type(value) not in {tuple, list}:
        raise D6BindingError("D6 iteration vector is invalid")
    indexes = cast(tuple[object, ...] | list[object], value)
    if any(type(index) is not int or index < 0 for index in indexes):
        raise D6BindingError("D6 iteration vector is invalid")
    return tuple(cast(int, index) for index in indexes)


def _verify_child_binding_self(
    binding: ChildInvocationBindingV1,
    context: D6VerifiedRootContextV1,
) -> None:
    if type(binding) is not ChildInvocationBindingV1:
        raise D6BindingError("D6 child binding type is invalid")
    _validate_child_binding_values(binding)
    callee = _edge_callee(
        context.graph_plan,
        binding.parent_definition_id,
        binding.parent_definition_revision,
        binding.node_pointer,
    )
    node = _node(context.graph_plan, callee)
    identity = derive_child_invocation_identity_v1(
        root_run_id=context.manifest.run_id,
        root_workflow_id=context.manifest.workflow_id,
        root_request_digest=context.manifest.request_digest,
        graph_sha256=context.manifest.graph_sha256,
        parent_execution_id=binding.parent_execution_id,
        parent_workflow_id=binding.parent_workflow_id,
        node_pointer=binding.node_pointer,
        iteration_vector=binding.iteration_vector,
    )
    expected: dict[str, Any] = {
        "version": 1,
        "invocation_sha256": identity.invocation_sha256,
        "child_execution_id": identity.child_execution_id,
        "child_workflow_id": identity.child_workflow_id,
        "root_run_id": context.manifest.run_id,
        "root_workflow_id": context.manifest.workflow_id,
        "root_request_digest": context.manifest.request_digest,
        "graph_sha256": context.manifest.graph_sha256,
        "parent_execution_id": binding.parent_execution_id,
        "parent_workflow_id": binding.parent_workflow_id,
        "parent_definition_id": binding.parent_definition_id,
        "parent_definition_revision": binding.parent_definition_revision,
        "node_pointer": binding.node_pointer,
        "iteration_vector": binding.iteration_vector,
        "child_definition_id": callee.definition_id,
        "child_definition_revision": callee.revision,
        "child_source_sha256": node.source_sha256,
        "child_canonical_sha256": node.canonical_sha256,
        "child_contract_version": node.contract_version,
        "child_contract_sha256": node.contract_sha256,
        "child_definition_binding_digest": node.binding_digest,
        "child_max_live_codex_jobs": node.max_live_codex_jobs,
        "normalized_input_sha256": binding.normalized_input_sha256,
    }
    expected_binding = ChildInvocationBindingV1(
        **expected,
        binding_sha256=_child_binding_digest(expected),
    )
    if binding != expected_binding:
        raise D6BindingError("D6 child binding does not match the pinned graph")


__all__ = [
    "ChildInvocationBindingV1",
    "ChildInvocationIdentityV1",
    "D6BindingError",
    "D6RootManifestV3",
    "D6RootReservationAnchorV1",
    "D6VerifiedRootContextV1",
    "create_d6_root_manifest_v3",
    "derive_child_invocation_identity_v1",
    "make_child_invocation_binding_v1",
    "parse_d6_root_manifest_v3",
    "serialize_d6_root_manifest_v3",
    "serialize_d6_child_graph_plan_v1",
    "strict_request_digest_v3",
    "verify_child_invocation_binding_v1",
    "verify_d6_root_context",
]
