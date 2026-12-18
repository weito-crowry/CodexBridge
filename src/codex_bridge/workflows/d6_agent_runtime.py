"""Private Agent runtime for isolated D6 root and child executions."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from dbos import DBOS

from .agent_contracts import (
    AgentContractError,
    AgentRequest,
    AgentResult,
    ProviderProtocol,
    ProviderRegistry,
    TargetContext,
    validate_agent_wire,
)
from .agent_ledger import AgentInvocationLedger, AgentLedgerIntegrityError, AgentOwnedHandle
from .agent_runtime import (
    AgentRuntimeBindingError,
    build_codex_agent_runtime,
    canonical_agent_target_context,
    canonical_workspace,
)
from .contracts import canonical_json, parse_strict_json, sha256_json
from .d6_child_bindings import (
    ChildInvocationBindingV1,
    D6RootManifestV3,
    parse_d6_root_manifest_v3,
)
from .d6_child_ledger import ChildInvocationLedgerV1, ChildInvocationTreeSnapshotV1
from .d6_child_snapshot import D6VerifiedPinnedSnapshotV1
from .d6_execution_evidence import _D6AgentEvidenceCollector
from .strict_definitions import StrictDefinitionRevision
from .strict_variables import _is_symlink_or_junction
from .task_tree import classify_task_tree

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_AUTHORITY_FIELDS = frozenset(
    {
        "version",
        "root_run_id",
        "root_workflow_id",
        "root_request_digest",
        "graph_sha256",
        "workspace_root",
        "allowed_roots",
        "port",
    }
)


class D6AgentRuntimeError(RuntimeError):
    """Value-free rejection of D6 Agent authority or execution evidence."""

    def __init__(self) -> None:
        super().__init__("D6 Agent execution is invalid or unavailable")


@dataclass(frozen=True, slots=True, repr=False)
class D6AgentAuthorityV1:
    root_run_id: str = field(repr=False)
    root_workflow_id: str = field(repr=False)
    root_request_digest: str = field(repr=False)
    graph_sha256: str = field(repr=False)
    workspace_root: str = field(repr=False)
    allowed_roots: tuple[str, ...] = field(repr=False)
    port: int = field(repr=False)

    def to_json(self) -> str:
        return canonical_json(
            {
                "version": 1,
                "root_run_id": self.root_run_id,
                "root_workflow_id": self.root_workflow_id,
                "root_request_digest": self.root_request_digest,
                "graph_sha256": self.graph_sha256,
                "workspace_root": self.workspace_root,
                "allowed_roots": list(self.allowed_roots),
                "port": self.port,
            }
        )

    def __repr__(self) -> str:
        return "D6AgentAuthorityV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6OwnedAgentHandleV1:
    execution_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    invocation_id: str = field(repr=False)
    target_context: dict[str, Any] = field(repr=False)
    handle: dict[str, Any] = field(repr=False)

    def __repr__(self) -> str:
        return "D6OwnedAgentHandleV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6OwnedAgentInventoryV1:
    handles: tuple[D6OwnedAgentHandleV1, ...] = field(repr=False)
    uncertain_execution_ids: tuple[str, ...] = field(repr=False)

    @property
    def complete(self) -> bool:
        return not self.uncertain_execution_ids

    def __repr__(self) -> str:
        return f"D6OwnedAgentInventoryV1(handles={len(self.handles)}, complete={self.complete})"


@dataclass(frozen=True, slots=True, repr=False)
class _AgentScope:
    execution_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    revision: StrictDefinitionRevision = field(repr=False)
    directory: Path = field(repr=False)
    identity: dict[str, Any] = field(repr=False)
    provider: ProviderProtocol | None = field(repr=False)
    registry: ProviderRegistry | None = field(repr=False)
    context: TargetContext = field(repr=False)
    ledger: AgentInvocationLedger = field(repr=False)

    def __repr__(self) -> str:
        return "_AgentScope(<verified>)"


def _root_manifest_from_json(value: str) -> D6RootManifestV3 | None:
    try:
        return parse_d6_root_manifest_v3(value.encode("utf-8"))
    except Exception:
        return None


def _d6_agent_diagnostic_sink(
    scope: _AgentScope,
    manifest: D6RootManifestV3 | None,
    *,
    run_directory: Path,
    node_pointer: str,
    task_name: str,
    iteration_vector: list[int] | tuple[int, ...],
) -> Callable[[Mapping[str, Any]], None] | None:
    if type(manifest) is not D6RootManifestV3:
        return None
    try:
        from .workflow_diagnostics import (
            d6_workflow_diagnostic_identity,
            workflow_diagnostic_sink,
        )

        return workflow_diagnostic_sink(
            run_directory,
            d6_workflow_diagnostic_identity(manifest),
            context={
                "node_pointer": node_pointer,
                "task_name": task_name,
                "iteration_vector": list(iteration_vector),
                "execution_id": scope.execution_id,
                "workflow_id": scope.workflow_id,
            },
        )
    except Exception:
        return None


def create_d6_agent_authority_v1(
    manifest: D6RootManifestV3,
    *,
    allowed_roots: tuple[str, ...],
    port: int,
) -> D6AgentAuthorityV1:
    try:
        if type(manifest) is not D6RootManifestV3 or type(allowed_roots) is not tuple:
            raise D6AgentRuntimeError()
        if not allowed_roots or type(port) is not int or not 1 <= port <= 65535:
            raise D6AgentRuntimeError()
        workspace = canonical_workspace(allowed_roots, manifest.workspace_root)
        if workspace != manifest.workspace_root or any(
            type(item) is not str for item in allowed_roots
        ):
            raise D6AgentRuntimeError()
        return D6AgentAuthorityV1(
            root_run_id=manifest.run_id,
            root_workflow_id=manifest.workflow_id,
            root_request_digest=manifest.request_digest,
            graph_sha256=manifest.graph_sha256,
            workspace_root=workspace,
            allowed_roots=tuple(sorted(set(allowed_roots))),
            port=port,
        )
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def d6_child_agent_request_digest_v1(
    manifest: D6RootManifestV3,
    binding: ChildInvocationBindingV1,
) -> str:
    return sha256_json(
        {
            "domain": "codexbridge-d6-child-agent-request-v1",
            "root_request_digest": manifest.request_digest,
            "graph_sha256": manifest.graph_sha256,
            "child_execution_id": binding.child_execution_id,
            "child_workflow_id": binding.child_workflow_id,
            "invocation_sha256": binding.invocation_sha256,
            "binding_sha256": binding.binding_sha256,
            "definition_id": binding.child_definition_id,
            "revision": binding.child_definition_revision,
            "source_sha256": binding.child_source_sha256,
            "contract_sha256": binding.child_contract_sha256,
            "binding_digest": binding.child_definition_binding_digest,
            "normalized_input_sha256": binding.normalized_input_sha256,
        }
    )


def verify_d6_agent_authority_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    source: str | None,
    *,
    historical_readonly: bool = False,
) -> D6AgentAuthorityV1 | None:
    try:
        if type(historical_readonly) is not bool:
            raise D6AgentRuntimeError()
        if not snapshot.context.graph_plan.requires_agent:
            if source is not None:
                raise D6AgentRuntimeError()
            return None
        if type(source) is not str:
            raise D6AgentRuntimeError()
        value = parse_strict_json(source)
        if (
            type(value) is not dict
            or set(value) != _AUTHORITY_FIELDS
            or canonical_json(value) != source
            or type(value["version"]) is not int
            or value["version"] != 1
            or type(value["root_run_id"]) is not str
            or type(value["root_workflow_id"]) is not str
            or type(value["root_request_digest"]) is not str
            or _SHA256.fullmatch(value["root_request_digest"]) is None
            or type(value["graph_sha256"]) is not str
            or _SHA256.fullmatch(value["graph_sha256"]) is None
            or type(value["workspace_root"]) is not str
            or type(value["allowed_roots"]) is not list
            or not value["allowed_roots"]
            or any(type(root) is not str for root in value["allowed_roots"])
            or value["allowed_roots"] != sorted(set(value["allowed_roots"]))
            or type(value["port"]) is not int
            or not 1 <= value["port"] <= 65535
        ):
            raise D6AgentRuntimeError()
        manifest = snapshot.context.manifest
        authority = D6AgentAuthorityV1(
            root_run_id=value["root_run_id"],
            root_workflow_id=value["root_workflow_id"],
            root_request_digest=value["root_request_digest"],
            graph_sha256=value["graph_sha256"],
            workspace_root=value["workspace_root"],
            allowed_roots=tuple(value["allowed_roots"]),
            port=value["port"],
        )
        if (
            authority.root_run_id != manifest.run_id
            or authority.root_workflow_id != manifest.workflow_id
            or authority.root_request_digest != manifest.request_digest
            or authority.graph_sha256 != manifest.graph_sha256
            or authority.workspace_root != manifest.workspace_root
            or not (
                _recorded_workspace_is_allowed(
                    authority.allowed_roots,
                    authority.workspace_root,
                )
                if historical_readonly
                else canonical_workspace(authority.allowed_roots, authority.workspace_root)
                == authority.workspace_root
            )
            or canonical_agent_target_context(authority.port, authority.workspace_root)
            != TargetContext(
                "codex",
                "default",
                1,
                f"http://127.0.0.1:{authority.port}",
                authority.workspace_root,
            )
        ):
            raise D6AgentRuntimeError()
        for node in snapshot.context.graph_plan.nodes:
            revision = snapshot.revision(node.definition_id, node.revision)
            if _has_agent(revision) and revision.max_live_codex_jobs != 1:
                raise D6AgentRuntimeError()
        return authority
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def _recorded_workspace_is_allowed(
    allowed_roots: tuple[str, ...],
    workspace_root: str,
) -> bool:
    """Check pinned historical path containment without requiring it to exist now."""
    try:
        workspace_path = Path(workspace_root)
        if not workspace_path.is_absolute():
            return False
        workspace_resolved = workspace_path.resolve(strict=False)
        if os.path.normcase(os.fspath(workspace_resolved)) != os.path.normcase(workspace_root):
            return False
        for root in allowed_roots:
            root_path = Path(root)
            if not root_path.is_absolute():
                continue
            root_resolved = root_path.resolve(strict=False)
            if os.path.normcase(os.fspath(root_resolved)) != os.path.normcase(root):
                continue
            try:
                if os.path.normcase(os.path.commonpath((root, workspace_root))) == os.path.normcase(
                    root
                ):
                    return True
            except ValueError:
                continue
        return False
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def open_d6_agent_scope_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    authority_json: str | None,
    *,
    child_binding: ChildInvocationBindingV1 | None,
    initialize: bool = True,
    require_current_workflow: bool = True,
) -> _AgentScope | None:
    try:
        authority = verify_d6_agent_authority_v1(snapshot, authority_json)
        if authority is None:
            return None
        manifest = snapshot.context.manifest
        if child_binding is None:
            revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
            execution_id = manifest.run_id
            workflow_id = manifest.workflow_id
            request_digest = manifest.request_digest
            input_sha256 = manifest.normalized_input_sha256
            directory = snapshot.directory.parent.resolve(strict=True)
        else:
            record = _read_child_record(snapshot, child_binding)
            revision = snapshot.revision(
                child_binding.child_definition_id,
                child_binding.child_definition_revision,
            )
            execution_id = child_binding.child_execution_id
            workflow_id = child_binding.child_workflow_id
            request_digest = d6_child_agent_request_digest_v1(manifest, child_binding)
            input_sha256 = child_binding.normalized_input_sha256
            root = snapshot.directory.parent.resolve(strict=True)
            children = root / "children"
            directory = children / execution_id
            if (
                record.binding != child_binding
                or _is_symlink_or_junction(children)
                or _is_symlink_or_junction(directory)
                or not directory.is_dir()
                or directory.resolve(strict=True).parent != children.resolve(strict=True)
            ):
                raise D6AgentRuntimeError()
        if not _has_agent(revision):
            if (directory / "agent_invocations.sqlite").exists():
                raise D6AgentRuntimeError()
            return None
        if revision.max_live_codex_jobs != 1 or (
            require_current_workflow and DBOS.workflow_id != workflow_id
        ):
            raise D6AgentRuntimeError()
        context = canonical_agent_target_context(authority.port, authority.workspace_root)
        identity = _agent_ledger_identity(
            execution_id,
            workflow_id,
            request_digest,
            revision,
            input_sha256,
        )
        provider, registry, actual_context = _build_d6_agent_runtime(
            authority.port,
            authority.allowed_roots,
            authority.workspace_root,
        )
        if actual_context != context or provider.capabilities("default").target_context != context:
            raise D6AgentRuntimeError()
        _validate_agent_calls(revision, registry)
        database = directory / "agent_invocations.sqlite"
        if _is_symlink_or_junction(directory) or _is_symlink_or_junction(database):
            raise D6AgentRuntimeError()
        ledger = (
            AgentInvocationLedger.open_existing(directory, identity, context)
            if database.exists()
            else AgentInvocationLedger.initialize_new_database(directory, identity, context)
            if initialize
            else None
        )
        if ledger is None:
            raise D6AgentRuntimeError()
        return _AgentScope(
            execution_id,
            workflow_id,
            revision,
            directory,
            identity,
            provider,
            registry,
            context,
            ledger,
        )
    except D6AgentRuntimeError:
        raise
    except (AgentContractError, AgentLedgerIntegrityError, AgentRuntimeBindingError):
        raise D6AgentRuntimeError() from None
    except Exception:
        raise D6AgentRuntimeError() from None


def initialize_d6_root_agent_ledger_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    authority_json: str,
) -> AgentInvocationLedger | None:
    """Initialize only the root's local Agent ledger without building a provider."""
    try:
        authority = verify_d6_agent_authority_v1(snapshot, authority_json)
        if authority is None:
            raise D6AgentRuntimeError()
        manifest = snapshot.context.manifest
        revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
        root = snapshot.directory.parent
        if _is_symlink_or_junction(root) or not root.is_dir():
            raise D6AgentRuntimeError()
        database = root / "agent_invocations.sqlite"
        if not _has_agent(revision):
            if _is_symlink_or_junction(database) or database.exists():
                raise D6AgentRuntimeError()
            return None
        if revision.max_live_codex_jobs != 1:
            raise D6AgentRuntimeError()
        identity = _agent_ledger_identity(
            manifest.run_id,
            manifest.workflow_id,
            manifest.request_digest,
            revision,
            manifest.normalized_input_sha256,
        )
        context = canonical_agent_target_context(authority.port, authority.workspace_root)
        return AgentInvocationLedger.initialize_new_database(root, identity, context)
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def verify_d6_root_agent_ledger_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    authority_json: str | None,
    *,
    historical_readonly: bool = False,
) -> None:
    """Read-only verify the root-local ledger when the root itself owns Agent calls."""
    try:
        authority = verify_d6_agent_authority_v1(
            snapshot,
            authority_json,
            historical_readonly=historical_readonly,
        )
        manifest = snapshot.context.manifest
        revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
        root = snapshot.directory.parent
        database = root / "agent_invocations.sqlite"
        if _is_symlink_or_junction(root) or _is_symlink_or_junction(database):
            raise D6AgentRuntimeError()
        if not _has_agent(revision):
            if database.exists():
                raise D6AgentRuntimeError()
            return
        if authority is None or revision.max_live_codex_jobs != 1:
            raise D6AgentRuntimeError()
        identity = _agent_ledger_identity(
            manifest.run_id,
            manifest.workflow_id,
            manifest.request_digest,
            revision,
            manifest.normalized_input_sha256,
        )
        context = canonical_agent_target_context(authority.port, authority.workspace_root)
        AgentInvocationLedger.open_existing(root, identity, context)
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def run_d6_agent_action_v1(
    scope: _AgentScope,
    *,
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    authority_json: str,
    parent_binding: ChildInvocationBindingV1 | None,
    task_identity: str,
    task_name: str,
    task_spec: dict[str, Any],
    input_data: Any,
    variables: dict[str, Any],
    node_pointer: str,
    iteration_vector: tuple[int, ...],
    d5_plan: object | None,
) -> dict[str, Any]:
    try:
        if scope.provider is None or scope.registry is None or type(task_identity) is not str:
            raise D6AgentRuntimeError()
        vector = list(iteration_vector)
        if d5_plan is not None:
            if not _valid_d5_agent_vector(d5_plan, node_pointer, vector):
                raise D6AgentRuntimeError()
        elif len(vector) != _ordinary_for_depth(scope.revision.definition, node_pointer):
            raise D6AgentRuntimeError()
        invocation_id = scope.ledger.invocation_id_for(node_pointer, vector)
        step_digest = sha256_json(
            {
                "domain": "codexbridge-d6-agent-request-step-v1",
                "execution_id": scope.execution_id,
                "workflow_id": scope.workflow_id,
                "task_identity": task_identity,
                "node_pointer": node_pointer,
                "iteration_vector": vector,
            }
        )
        checkpoint_json = _prepare_request_step(f"d6-agent-prepare-{step_digest}")(
            root_directory,
            manifest_json,
            anchor_json,
            authority_json,
            "null" if parent_binding is None else canonical_json(_binding_dict(parent_binding)),
            task_identity,
            node_pointer,
            vector,
            task_name,
            task_spec,
            input_data,
            variables,
        )
        checkpoint = parse_strict_json(checkpoint_json)
        expected = {
            "version",
            "execution_id",
            "workflow_id",
            "task_identity",
            "node_pointer",
            "iteration_vector",
            "task_name",
            "task_spec_sha256",
            "input_sha256",
            "variables_sha256",
            "plan_sha256",
            "invocation_id",
            "request_json",
            "error_code",
        }
        if (
            type(checkpoint) is not dict
            or set(checkpoint) != expected
            or canonical_json(checkpoint) != checkpoint_json
            or checkpoint["version"] != 1
            or checkpoint["execution_id"] != scope.execution_id
            or checkpoint["workflow_id"] != scope.workflow_id
            or checkpoint["task_identity"] != task_identity
            or checkpoint["node_pointer"] != node_pointer
            or checkpoint["iteration_vector"] != vector
            or checkpoint["task_name"] != task_name
            or checkpoint["task_spec_sha256"] != sha256_json(task_spec)
            or checkpoint["input_sha256"] != sha256_json(input_data)
            or checkpoint["variables_sha256"] != sha256_json(variables)
            or checkpoint["plan_sha256"] != _plan_digest(d5_plan)
            or checkpoint["invocation_id"] != invocation_id
            or (checkpoint["request_json"] is None) == (checkpoint["error_code"] is None)
        ):
            raise D6AgentRuntimeError()
        if checkpoint["error_code"] is not None:
            from .strict_executor import _agent_preparation_error_result

            wire = task_spec.get("with")
            operation = wire.get("operation", "invoke") if type(wire) is dict else "invoke"
            return _agent_preparation_error_result(
                invocation_id,
                operation,
                checkpoint["error_code"],
            )
        request = AgentRequest.from_json(checkpoint["request_json"])
        if request.target_context != scope.context:
            raise D6AgentRuntimeError()
        from .strict_executor import _execute_prepared_agent_invocation

        return _execute_prepared_agent_invocation(
            scope.ledger,
            scope.provider,
            scope.context,
            checkpoint["request_json"],
            node_id=node_pointer,
            iteration_vector=vector,
            definition_sha256=scope.revision.source_sha256,
            input_data=input_data,
            variables=variables,
            workflow_state_root=Path(root_directory).parent,
            diagnostic_sink=_d6_agent_diagnostic_sink(
                scope,
                _root_manifest_from_json(manifest_json),
                run_directory=Path(root_directory),
                node_pointer=node_pointer,
                task_name=task_name,
                iteration_vector=vector,
            ),
        )
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def verify_d6_agent_evidence_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    child_ledger: ChildInvocationLedgerV1,
    authority_json: str | None,
    *,
    allow_missing_workflow_ids: frozenset[str] = frozenset(),
    allow_active_workflow_ids: frozenset[str] = frozenset(),
    historical_readonly: bool = False,
) -> None:
    try:
        read_d6_agent_invocations_v1(
            snapshot,
            child_ledger,
            authority_json,
            allow_missing_workflow_ids=allow_missing_workflow_ids,
            allow_active_workflow_ids=allow_active_workflow_ids,
            historical_readonly=historical_readonly,
        )
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def read_d6_agent_invocations_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    child_ledger: ChildInvocationLedgerV1,
    authority_json: str | None,
    *,
    allow_missing_workflow_ids: frozenset[str] = frozenset(),
    allow_active_workflow_ids: frozenset[str] = frozenset(),
    tree_snapshot: ChildInvocationTreeSnapshotV1 | None = None,
    historical_readonly: bool = False,
    _evidence_collector: _D6AgentEvidenceCollector | None = None,
) -> tuple[bool, tuple[Any, ...]]:
    """Return every invocation after the same strict verification as tree projection."""
    try:
        if (
            type(allow_missing_workflow_ids) is not frozenset
            or any(type(value) is not str for value in allow_missing_workflow_ids)
            or type(allow_active_workflow_ids) is not frozenset
            or any(type(value) is not str for value in allow_active_workflow_ids)
            or (
                tree_snapshot is not None
                and type(tree_snapshot) is not ChildInvocationTreeSnapshotV1
            )
            or type(historical_readonly) is not bool
            or (
                _evidence_collector is not None
                and type(_evidence_collector) is not _D6AgentEvidenceCollector
            )
        ):
            raise D6AgentRuntimeError()
        authority = verify_d6_agent_authority_v1(
            snapshot,
            authority_json,
            historical_readonly=historical_readonly,
        )
        if authority is None:
            return False, ()
        manifest = snapshot.context.manifest
        tree = tree_snapshot if tree_snapshot is not None else child_ledger.read_tree_snapshot()
        scopes: list[tuple[ChildInvocationBindingV1 | None, str, Any | None]] = [
            (None, manifest.workflow_id, None)
        ]
        scopes.extend(
            (record.binding, record.binding.child_workflow_id, record) for record in tree.records
        )
        collected: list[Any] = []
        invocation_ids: set[str] = set()
        for binding, workflow_id, child_record in scopes:
            revision = (
                snapshot.revision(manifest.definition_id, manifest.definition_revision)
                if binding is None
                else snapshot.revision(
                    binding.child_definition_id,
                    binding.child_definition_revision,
                )
            )
            if not _has_agent(revision):
                directory = _existing_scope_directory(snapshot, binding)
                if directory is None:
                    continue
                database = directory / "agent_invocations.sqlite"
                if _is_symlink_or_junction(database) or database.exists():
                    raise D6AgentRuntimeError()
                continue
            directory = _scope_directory(snapshot, binding)
            database = directory / "agent_invocations.sqlite"
            if _is_symlink_or_junction(database):
                raise D6AgentRuntimeError()
            if not database.is_file():
                if workflow_id in allow_missing_workflow_ids and not database.exists():
                    continue
                raise D6AgentRuntimeError()
            scope = _verify_existing_scope(
                snapshot,
                authority_json,
                binding,
                child_record=child_record,
                historical_readonly=historical_readonly,
            )
            for record in _verified_scope_records(
                scope,
                allow_active=workflow_id in allow_active_workflow_ids,
                root_run_id=manifest.run_id,
                evidence_collector=_evidence_collector,
            ):
                if record.invocation_id in invocation_ids:
                    raise D6AgentRuntimeError()
                invocation_ids.add(record.invocation_id)
                collected.append(record)
        collected.sort(key=lambda item: (item.created_ms, item.invocation_id))
        return True, tuple(collected)
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def verify_d6_agent_scope_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    authority_json: str | None,
    *,
    child_binding: ChildInvocationBindingV1 | None,
) -> None:
    """Verify one completed scope's Agent ledger without creating a provider."""
    try:
        if verify_d6_agent_authority_v1(snapshot, authority_json) is None:
            return
        manifest = snapshot.context.manifest
        revision = (
            snapshot.revision(manifest.definition_id, manifest.definition_revision)
            if child_binding is None
            else snapshot.revision(
                child_binding.child_definition_id,
                child_binding.child_definition_revision,
            )
        )
        directory = _scope_directory(snapshot, child_binding)
        database = directory / "agent_invocations.sqlite"
        if not _has_agent(revision):
            if database.exists():
                raise D6AgentRuntimeError()
            return
        scope = _verify_existing_scope(snapshot, authority_json, child_binding)
        _verify_scope_records(scope)
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def list_d6_owned_agent_handles_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    child_ledger: ChildInvocationLedgerV1,
    authority_json: str,
) -> tuple[D6OwnedAgentHandleV1, ...]:
    inventory = inspect_d6_owned_agent_handles_v1(snapshot, child_ledger, authority_json)
    if not inventory.complete:
        raise D6AgentRuntimeError()
    return inventory.handles


def inspect_d6_owned_agent_handles_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    child_ledger: ChildInvocationLedgerV1,
    authority_json: str,
    *,
    historical_readonly: bool = False,
) -> D6OwnedAgentInventoryV1:
    """Read known owned handles while reporting uncertain scopes independently."""
    try:
        if type(historical_readonly) is not bool:
            raise D6AgentRuntimeError()
        authority = verify_d6_agent_authority_v1(
            snapshot,
            authority_json,
            historical_readonly=historical_readonly,
        )
        if authority is None:
            raise D6AgentRuntimeError()
        manifest = snapshot.context.manifest
        uncertain: list[str] = []
        records: tuple[Any, ...] = ()
        try:
            records = child_ledger.read_tree_snapshot().records
        except Exception:
            uncertain.append("child-tree")
        scopes: list[tuple[ChildInvocationBindingV1 | None, str, str]] = [
            (None, manifest.run_id, manifest.workflow_id)
        ]
        scopes.extend(
            (record.binding, record.binding.child_execution_id, record.binding.child_workflow_id)
            for record in records
        )
        candidates: dict[tuple[str, str], list[D6OwnedAgentHandleV1]] = {}
        for binding, execution_id, workflow_id in scopes:
            try:
                revision = (
                    snapshot.revision(manifest.definition_id, manifest.definition_revision)
                    if binding is None
                    else snapshot.revision(
                        binding.child_definition_id,
                        binding.child_definition_revision,
                    )
                )
                if not _has_agent(revision):
                    continue
                if binding is not None:
                    directory = _scope_directory_for_inventory(snapshot, binding)
                    database = directory / "agent_invocations.sqlite"
                    if not database.exists() and not database.is_symlink():
                        evidence = _workflow_has_agent_evidence(
                            snapshot.directory.parent / "dbos.sqlite",
                            workflow_id,
                        )
                        if evidence is False:
                            continue
                        uncertain.append(execution_id)
                        continue
                scope = _verify_existing_scope(
                    snapshot,
                    authority_json,
                    binding,
                    historical_readonly=historical_readonly,
                )
                calls, plan = _scope_agent_plan(scope)
                invocation_records = _all_invocations(scope.ledger)
                owned_records = _all_owned_handles(scope.ledger)
            except Exception:
                uncertain.append(execution_id)
                continue

            owned_by_invocation = {item.invocation_id: item for item in owned_records}
            for record in invocation_records:
                try:
                    request, _call = _verify_scope_record_identity(
                        scope,
                        record,
                        calls,
                        plan,
                    )
                except Exception:
                    uncertain.append(execution_id)
                    continue
                if record.dispatch_state == "MAYBE_SENT":
                    uncertain.append(execution_id)
                    continue
                try:
                    _verify_scope_record_outcome(record, request, allow_active=True)
                except Exception:
                    # Outcome uncertainty does not erase a separately verified accepted owner.
                    uncertain.append(execution_id)
                if record.operation != "invoke" or record.dispatch_state != "ACCEPTED":
                    continue
                handle = owned_by_invocation.get(record.invocation_id)
                if handle is None:
                    uncertain.append(execution_id)
                    continue
                if (
                    handle.provider != "codex"
                    or handle.target_identity_sha256 != sha256_json(scope.context.to_dict())
                    or set(handle.handle) != {"thread_id", "turn_id"}
                    or type(handle.handle.get("thread_id")) is not str
                    or type(handle.handle.get("turn_id")) is not str
                ):
                    uncertain.append(execution_id)
                    continue
                key = (handle.target_identity_sha256, handle.handle_sha256)
                candidates.setdefault(key, []).append(
                    D6OwnedAgentHandleV1(
                        execution_id,
                        workflow_id,
                        handle.invocation_id,
                        scope.context.to_dict(),
                        handle.handle,
                    )
                )
        output: list[D6OwnedAgentHandleV1] = []
        for duplicate in candidates.values():
            if len(duplicate) != 1:
                uncertain.extend(item.execution_id for item in duplicate)
                continue
            output.append(duplicate[0])
        return D6OwnedAgentInventoryV1(
            handles=tuple(output),
            uncertain_execution_ids=tuple(dict.fromkeys(uncertain)),
        )
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def _scope_directory_for_inventory(
    snapshot: D6VerifiedPinnedSnapshotV1,
    binding: ChildInvocationBindingV1,
) -> Path:
    root = snapshot.directory.parent
    children = root / "children"
    directory = children / binding.child_execution_id
    if (
        _is_symlink_or_junction(root)
        or _is_symlink_or_junction(children)
        or _is_symlink_or_junction(directory)
    ):
        raise D6AgentRuntimeError()
    if children.exists() and not children.is_dir():
        raise D6AgentRuntimeError()
    if directory.exists() and (
        not directory.is_dir()
        or directory.resolve(strict=True).parent != children.resolve(strict=True)
    ):
        raise D6AgentRuntimeError()
    return directory


def _workflow_has_agent_evidence(database: Path, workflow_id: str) -> bool | None:
    import sqlite3

    if _is_symlink_or_junction(database):
        return None
    if not database.exists():
        return False
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(database.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
        connection.execute("PRAGMA query_only=ON")
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "workflow_status" not in tables:
            return None
        row = connection.execute(
            "SELECT 1 FROM workflow_status WHERE workflow_uuid=? LIMIT 1",
            (workflow_id,),
        ).fetchone()
        if row is not None:
            return True
        if "operation_outputs" not in tables:
            return None
        columns = {item[1] for item in connection.execute("PRAGMA table_info(operation_outputs)")}
        if "child_workflow_id" not in columns:
            return None
        row = connection.execute(
            "SELECT 1 FROM operation_outputs WHERE child_workflow_id=? LIMIT 1",
            (workflow_id,),
        ).fetchone()
        return row is not None
    except Exception:
        return None
    finally:
        if connection is not None:
            connection.close()


@cache
def _prepare_request_step(name: str) -> Any:
    return DBOS.step(name=name)(_prepare_request_step_body)


def _prepare_request_step_body(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    authority_json: str,
    parent_binding_json: str,
    task_identity: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_spec: dict[str, Any],
    input_data: Any,
    variables: dict[str, Any],
) -> str:
    try:
        from .d6_child_ledger_v2 import ChildInvocationLedgerV2
        from .d6_native_executor import _binding_from_json, _reopen, _verify_i3a_graph
        from .strict_executor import _pinned_task_map, _prepare_agent_request_payload
        from .structured_loops import (
            compile_structured_loop_plan,
            rewrite_agent_operation_expressions,
        )

        snapshot = _reopen(root_directory, manifest_json, anchor_json)
        _verify_i3a_graph(snapshot)
        verify_d6_agent_authority_v1(snapshot, authority_json)
        binding = _binding_from_json(parent_binding_json)
        if binding is not None:
            child_ledger = ChildInvocationLedgerV2(snapshot.directory.parent, snapshot.context)
            if child_ledger.read_child_record(binding.invocation_sha256).binding != binding:
                raise D6AgentRuntimeError()
        scope = open_d6_agent_scope_v1(
            snapshot,
            authority_json,
            child_binding=binding,
            initialize=False,
        )
        contract = None if scope is None else scope.revision.contract
        if (
            scope is None
            or scope.registry is None
            or scope.provider is None
            or contract is None
            or DBOS.workflow_id != scope.workflow_id
            or type(task_identity) is not str
            or type(iteration_vector) is not list
            or any(type(index) is not int or index < 0 for index in iteration_vector)
        ):
            raise D6AgentRuntimeError()
        pinned = _pinned_task_map(scope.revision.definition).get(node_pointer)
        if (
            pinned is None
            or pinned[0] != task_name
            or pinned[1] != "call"
            or pinned[2].get("call") != "codexbridge-agent"
            or canonical_json(pinned[2]) != canonical_json(task_spec)
        ):
            raise D6AgentRuntimeError()
        plan = compile_structured_loop_plan(
            scope.revision.definition,
            strict_contract=contract,
        )
        rewrite = None
        plan_digest = None
        if plan.is_d5_revision:
            if not _valid_d5_agent_vector(plan, node_pointer, iteration_vector):
                raise D6AgentRuntimeError()

            def rewrite(wire: object) -> dict[str, Any]:
                return rewrite_agent_operation_expressions(
                    plan,
                    contract,
                    node_pointer,
                    wire,
                )

            plan_digest = _plan_digest(plan)
        elif len(iteration_vector) != _ordinary_for_depth(scope.revision.definition, node_pointer):
            raise D6AgentRuntimeError()
        request_json, error_code = _prepare_agent_request_payload(
            task_spec.get("with"),
            scope.registry,
            scope.provider,
            scope.context,
            input_data,
            variables,
            contract,
            rewrite_wire=rewrite,
            diagnostic_sink=_d6_agent_diagnostic_sink(
                scope,
                snapshot.context.manifest,
                run_directory=snapshot.directory.parent,
                node_pointer=node_pointer,
                task_name=task_name,
                iteration_vector=iteration_vector,
            ),
        )
        return canonical_json(
            {
                "version": 1,
                "execution_id": scope.execution_id,
                "workflow_id": scope.workflow_id,
                "task_identity": task_identity,
                "node_pointer": node_pointer,
                "iteration_vector": iteration_vector,
                "task_name": task_name,
                "task_spec_sha256": sha256_json(task_spec),
                "input_sha256": sha256_json(input_data),
                "variables_sha256": sha256_json(variables),
                "plan_sha256": plan_digest,
                "invocation_id": scope.ledger.invocation_id_for(
                    node_pointer,
                    iteration_vector,
                ),
                "request_json": request_json,
                "error_code": error_code,
            }
        )
    except Exception:
        raise D6AgentRuntimeError() from None


def _verify_existing_scope(
    snapshot: D6VerifiedPinnedSnapshotV1,
    authority_json: str | None,
    binding: ChildInvocationBindingV1 | None,
    *,
    child_record: Any | None = None,
    historical_readonly: bool = False,
) -> _AgentScope:
    try:
        authority = verify_d6_agent_authority_v1(
            snapshot,
            authority_json,
            historical_readonly=historical_readonly,
        )
        if authority is None:
            raise D6AgentRuntimeError()
        manifest = snapshot.context.manifest
        if binding is None:
            revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
            execution_id, workflow_id = manifest.run_id, manifest.workflow_id
            request_digest = manifest.request_digest
            input_sha256 = manifest.normalized_input_sha256
        else:
            if child_record is None:
                checked_child_record = _read_child_record(snapshot, binding)
            else:
                from .d6_child_ledger import ChildInvocationRecordV1

                if type(child_record) is not ChildInvocationRecordV1:
                    raise D6AgentRuntimeError()
                checked_child_record = child_record
            if checked_child_record.binding != binding:
                raise D6AgentRuntimeError()
            revision = snapshot.revision(
                binding.child_definition_id,
                binding.child_definition_revision,
            )
            execution_id, workflow_id = binding.child_execution_id, binding.child_workflow_id
            request_digest = d6_child_agent_request_digest_v1(manifest, binding)
            input_sha256 = binding.normalized_input_sha256
        if not _has_agent(revision) or revision.max_live_codex_jobs != 1:
            raise D6AgentRuntimeError()
        directory = _scope_directory(snapshot, binding)
        context = canonical_agent_target_context(authority.port, authority.workspace_root)
        identity = _agent_ledger_identity(
            execution_id,
            workflow_id,
            request_digest,
            revision,
            input_sha256,
        )
        database = directory / "agent_invocations.sqlite"
        if (
            _is_symlink_or_junction(directory)
            or _is_symlink_or_junction(database)
            or not database.is_file()
        ):
            raise D6AgentRuntimeError()
        ledger = AgentInvocationLedger.open_existing(directory, identity, context)
        return _AgentScope(
            execution_id,
            workflow_id,
            revision,
            directory,
            identity,
            None,
            None,
            context,
            ledger,
        )
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def _verify_scope_records(scope: _AgentScope, *, allow_active: bool = False) -> None:
    try:
        if type(allow_active) is not bool:
            raise D6AgentRuntimeError()
        _verified_scope_records(scope, allow_active=allow_active)
    except D6AgentRuntimeError:
        raise
    except Exception:
        raise D6AgentRuntimeError() from None


def _verified_scope_records(
    scope: _AgentScope,
    *,
    allow_active: bool,
    root_run_id: str | None = None,
    evidence_collector: _D6AgentEvidenceCollector | None = None,
) -> tuple[Any, ...]:
    calls, plan = _scope_agent_plan(scope)
    records = _all_invocations(scope.ledger)
    try:
        owned_by_invocation = {
            item.invocation_id: item for item in _all_owned_handles(scope.ledger)
        }
    except Exception:
        owned_by_invocation = {}
    expected_target_digest = sha256_json(scope.context.to_dict())
    for record in records:
        request, _call = _verify_scope_record_identity(scope, record, calls, plan)
        result_status = _verify_scope_record_outcome(
            record,
            request,
            allow_active=allow_active,
        )
        if evidence_collector is not None:
            try:
                if type(root_run_id) is not str:
                    raise D6AgentRuntimeError()
                agent_thread_id: str | None = None
                agent_turn_id: str | None = None
                agent_state = "unknown"
                owned = owned_by_invocation.get(record.invocation_id)
                if record.operation == "invoke" and record.dispatch_state == "ACCEPTED":
                    if (
                        owned is not None
                        and owned.provider == "codex"
                        and owned.target_identity_sha256 == expected_target_digest
                        and set(owned.handle) == {"thread_id", "turn_id"}
                        and type(owned.handle.get("thread_id")) is str
                        and type(owned.handle.get("turn_id")) is str
                    ):
                        agent_thread_id = owned.handle["thread_id"]
                        agent_turn_id = owned.handle["turn_id"]
                        if owned.remote_state in {
                            "in_progress",
                            "needs_approval",
                            "needs_input",
                            "completed",
                            "failed",
                            "interrupted",
                            "timed_out",
                            "unknown",
                        }:
                            agent_state = owned.remote_state
                evidence_collector.append(
                    execution_id=scope.execution_id,
                    workflow_id=scope.workflow_id,
                    definition_id=scope.revision.definition_id,
                    definition_revision=scope.revision.revision,
                    node_pointer=record.node_pointer,
                    iteration_vector=tuple(record.iteration_vector),
                    invocation_id=record.invocation_id,
                    operation=record.operation,
                    dispatch_state=record.dispatch_state,
                    result_status=result_status,
                    created_ms=record.created_ms,
                    agent_thread_id=agent_thread_id,
                    agent_turn_id=agent_turn_id,
                    agent_state=agent_state,
                )
            except Exception:
                evidence_collector.invalidate()
    return records


def _scope_agent_plan(scope: _AgentScope) -> tuple[dict[str, Any], Any]:
    from .structured_loops import compile_structured_loop_plan

    classification = classify_task_tree(scope.revision.definition, strict_contract=True)
    calls = {call.node_pointer: call for call in classification.agent_calls}
    plan = compile_structured_loop_plan(
        scope.revision.definition,
        strict_contract=scope.revision.contract,
    )
    return calls, plan


def _verify_scope_record_identity(
    scope: _AgentScope,
    record: Any,
    calls: dict[str, Any],
    plan: Any,
) -> tuple[Any, Any]:
    call = calls.get(record.node_pointer)
    vector = record.iteration_vector
    if (
        call is None
        or any(type(index) is not int or index < 0 for index in vector)
        or (plan.is_d5_revision and not _valid_d5_agent_vector(plan, record.node_pointer, vector))
        or (
            not plan.is_d5_revision
            and len(vector) != _ordinary_for_depth(scope.revision.definition, record.node_pointer)
        )
    ):
        raise D6AgentRuntimeError()
    request = record.request
    context = TargetContext.from_dict(request.target_identity)
    if (
        record.invocation_id != scope.ledger.invocation_id_for(record.node_pointer, vector)
        or record.operation != call.task_spec.get("with", {}).get("operation")
        or request.provider != "codex"
        or request.target != "default"
        or context != scope.context
        or record.operation != request.operation
    ):
        raise D6AgentRuntimeError()
    return request, call


def _verify_scope_record_outcome(
    record: Any,
    request: Any,
    *,
    allow_active: bool,
) -> str | None:
    active_without_result = (
        allow_active
        and record.result_json is None
        and (
            (record.operation in {"invoke", "interrupt"} and record.dispatch_state == "PREPARED")
            or (
                record.operation == "invoke"
                and record.dispatch_state == "ACCEPTED"
                and request.wait is True
            )
            or (record.operation in {"observe", "wait"} and record.dispatch_state == "NONE")
        )
    )
    if record.dispatch_state == "MAYBE_SENT" or (
        record.result_json is None and not active_without_result
    ):
        raise D6AgentRuntimeError()
    if active_without_result:
        return None
    result = AgentResult.from_json(record.result_json)
    if (
        result.invocation_id != record.invocation_id
        or result.operation != record.operation
        or result.provider != "codex"
        or result.target != "default"
        or result.status == "UNKNOWN"
        or (
            result.status == "RUNNING"
            and request.operation not in {"observe", "wait"}
            and request.wait is not False
        )
        or (record.dispatch_state == "REJECTED" and result.status != "FAILED")
        or (
            record.dispatch_state == "ACCEPTED"
            and request.operation == "invoke"
            and request.wait is False
            and (result.status != "ACCEPTED" or result.handle is None)
        )
    ):
        raise D6AgentRuntimeError()
    return result.status


def _scope_directory(
    snapshot: D6VerifiedPinnedSnapshotV1,
    binding: ChildInvocationBindingV1 | None,
) -> Path:
    root_candidate = snapshot.directory.parent
    if _is_symlink_or_junction(root_candidate):
        raise D6AgentRuntimeError()
    root = root_candidate.resolve(strict=True)
    if binding is None:
        return root
    children = root / "children"
    directory = children / binding.child_execution_id
    if (
        _is_symlink_or_junction(root)
        or _is_symlink_or_junction(children)
        or _is_symlink_or_junction(directory)
        or not directory.is_dir()
        or directory.resolve(strict=True).parent != children.resolve(strict=True)
    ):
        raise D6AgentRuntimeError()
    return directory


def _existing_scope_directory(
    snapshot: D6VerifiedPinnedSnapshotV1,
    binding: ChildInvocationBindingV1 | None,
) -> Path | None:
    root_candidate = snapshot.directory.parent
    if _is_symlink_or_junction(root_candidate):
        raise D6AgentRuntimeError()
    root = root_candidate.resolve(strict=True)
    if binding is None:
        return root
    children = root / "children"
    directory = children / binding.child_execution_id
    if _is_symlink_or_junction(children) or _is_symlink_or_junction(directory):
        raise D6AgentRuntimeError()
    if not directory.exists():
        return None
    if not directory.is_dir() or directory.resolve(strict=True).parent != children.resolve(
        strict=True
    ):
        raise D6AgentRuntimeError()
    return directory


def _agent_ledger_identity(
    execution_id: str,
    workflow_id: str,
    request_digest: str,
    revision: StrictDefinitionRevision,
    input_sha256: str,
) -> dict[str, Any]:
    if (
        type(revision) is not StrictDefinitionRevision
        or revision.contract_sha256 is None
        or revision.binding_digest is None
        or type(request_digest) is not str
        or _SHA256.fullmatch(request_digest) is None
        or _SHA256.fullmatch(input_sha256) is None
    ):
        raise D6AgentRuntimeError()
    return {
        "run_id": execution_id,
        "workflow_id": workflow_id,
        "definition_id": revision.definition_id,
        "definition_revision": revision.revision,
        "request_digest": request_digest,
        "source_sha256": revision.source_sha256,
        "contract_sha256": revision.contract_sha256,
        "binding_digest": revision.binding_digest,
        "normalized_input_sha256": input_sha256,
    }


def _has_agent(revision: StrictDefinitionRevision) -> bool:
    return bool(classify_task_tree(revision.definition, strict_contract=True).agent_calls)


def _validate_agent_calls(
    revision: StrictDefinitionRevision,
    registry: ProviderRegistry,
) -> None:
    classification = classify_task_tree(revision.definition, strict_contract=True)
    if not classification.agent_calls or revision.max_live_codex_jobs != 1:
        raise D6AgentRuntimeError()
    for call in classification.agent_calls:
        validate_agent_wire(call.task_spec.get("with"), registry)


def _valid_d5_agent_vector(
    plan: Any,
    node_pointer: str,
    vector: list[int],
) -> bool:
    task_scopes = [item for item in plan.task_scopes if item.node_pointer == node_pointer]
    agents = [item for item in plan.agent_calls if item.node_pointer == node_pointer]
    return (
        len(task_scopes) == 1
        and len(agents) == 1
        and agents[0].eligible_for_future
        and len(vector) == len(task_scopes[0].enclosing_loop_pointers)
    )


def _ordinary_for_depth(definition: dict[str, Any], node_pointer: str) -> int:
    tasks = definition.get("do")
    if type(tasks) is not list:
        raise D6AgentRuntimeError()

    def find(task_list: list[Any], pointer: str, depth: int) -> int | None:
        for index, task_item in enumerate(task_list):
            if type(task_item) is not dict or len(task_item) != 1:
                raise D6AgentRuntimeError()
            task_name, task_spec = next(iter(task_item.items()))
            if type(task_name) is not str or type(task_spec) is not dict:
                raise D6AgentRuntimeError()
            escaped_name = task_name.replace("~", "~0").replace("/", "~1")
            current = f"{pointer}/{index}/{escaped_name}"
            if current == node_pointer:
                return depth
            nested = task_spec.get("do")
            if type(nested) is list:
                nested_depth = depth + 1 if "for" in task_spec else depth
                result = find(nested, f"{current}/do", nested_depth)
                if result is not None:
                    return result
        return None

    depth = find(tasks, "/do", 0)
    if depth is None:
        raise D6AgentRuntimeError()
    return depth


def _read_child_record(
    snapshot: D6VerifiedPinnedSnapshotV1,
    binding: ChildInvocationBindingV1,
) -> Any:
    from .d6_child_ledger_v2 import ChildInvocationLedgerV2

    ledger = ChildInvocationLedgerV2(snapshot.directory.parent, snapshot.context)
    return ledger.read_child_record(binding.invocation_sha256)


def _binding_dict(binding: ChildInvocationBindingV1) -> dict[str, Any]:
    value = {name: getattr(binding, name) for name in ChildInvocationBindingV1.__dataclass_fields__}
    value["iteration_vector"] = list(binding.iteration_vector)
    return value


def _plan_digest(plan: object | None) -> str | None:
    if plan is None:
        return None
    from .structured_loops import StructuredLoopPlan

    if type(plan) is not StructuredLoopPlan:
        raise D6AgentRuntimeError()
    return sha256_json(
        {
            "domain": "codexbridge-d6-agent-d5-plan-v1",
            "plan": _plan_json_value(asdict(plan)),
        }
    )


def _plan_json_value(value: Any) -> Any:
    """Encode immutable plan tuples as JSON arrays for the canonical digest."""
    if type(value) is tuple:
        return [_plan_json_value(item) for item in value]
    if type(value) is list:
        return [_plan_json_value(item) for item in value]
    if type(value) is dict:
        return {key: _plan_json_value(item) for key, item in value.items()}
    if value is None or type(value) in {bool, int, float, str}:
        return value
    raise D6AgentRuntimeError()


def _all_invocations(ledger: AgentInvocationLedger) -> tuple[Any, ...]:
    rows: list[Any] = []
    cursor: tuple[int, str] | None = None
    while True:
        page = ledger.list_invocations(limit=100, after=cursor)
        rows.extend(page)
        if len(page) < 100:
            return tuple(rows)
        last = page[-1]
        cursor = (last.created_ms, last.invocation_id)


def _all_owned_handles(ledger: AgentInvocationLedger) -> tuple[AgentOwnedHandle, ...]:
    rows: list[AgentOwnedHandle] = []
    cursor: str | None = None
    while True:
        page = ledger.list_owned_handles(limit=100, after_invocation_id=cursor)
        rows.extend(page)
        if len(page) < 100:
            return tuple(rows)
        cursor = page[-1].invocation_id


def _build_d6_agent_runtime(
    port: int,
    allowed_roots: tuple[str, ...],
    workspace_root: str,
) -> tuple[ProviderProtocol, ProviderRegistry, TargetContext]:
    return build_codex_agent_runtime(
        port=port,
        allowed_roots=allowed_roots,
        workspace_root=workspace_root,
    )


__all__ = [
    "D6AgentAuthorityV1",
    "D6AgentRuntimeError",
    "D6OwnedAgentHandleV1",
    "D6OwnedAgentInventoryV1",
    "create_d6_agent_authority_v1",
    "d6_child_agent_request_digest_v1",
    "inspect_d6_owned_agent_handles_v1",
    "list_d6_owned_agent_handles_v1",
    "open_d6_agent_scope_v1",
    "read_d6_agent_invocations_v1",
    "run_d6_agent_action_v1",
    "verify_d6_agent_authority_v1",
    "verify_d6_agent_evidence_v1",
    "verify_d6_agent_scope_v1",
]
