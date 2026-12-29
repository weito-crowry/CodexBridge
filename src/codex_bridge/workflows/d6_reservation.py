"""Private D6 v3 root reservation and reopen verification for I5-C1."""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..paths import AllowedPathPolicy, PathPolicyError
from .child_workflow_graph import (
    ChildWorkflowGraphError,
    ChildWorkflowGraphPlan,
    validate_d6_definition,
)
from .contracts import (
    CompiledContract,
    ContractError,
    canonical_json,
    normalize_input,
    sha256_json,
)
from .d6_agent_runtime import (
    D6AgentRuntimeError,
    create_d6_agent_authority_v1,
    initialize_d6_root_agent_ledger_v1,
    verify_d6_agent_authority_v1,
    verify_d6_root_agent_ledger_v1,
)
from .d6_child_bindings import (
    D6BindingError,
    D6RootManifestV3,
    D6RootReservationAnchorV1,
    D6VerifiedRootContextV1,
    create_d6_root_manifest_v3,
    serialize_d6_root_manifest_v3,
    strict_request_digest_v3,
    verify_d6_root_context,
)
from .d6_child_ledger import D6ChildLedgerError
from .d6_child_ledger_v2 import ChildInvocationLedgerV2
from .d6_child_snapshot import (
    D6PinnedRevisionSnapshot,
    D6PinnedSnapshotError,
    D6VerifiedPinnedSnapshotV1,
)
from .definitions import DefinitionError
from .strict_definitions import StrictDefinitionRevision, StrictWorkflowDefinitionStore
from .strict_manifest import (
    _MAX_INPUT_BYTES,
    _MAX_MANIFEST_BYTES,
    _MAX_TASKS,
    StrictWorkflowManifestV2,
    StrictWorkflowSnapshotError,
    _parse_manifest_timestamp,
    _resolve_run_directory,
    _resolve_state_root,
    strict_request_digest_v2,
)
from .strict_requests import (
    _REQUEST_ID,
    _RUN_ID,
    StrictWorkflowRequestAdmissionRejected,
    StrictWorkflowRequestConflict,
    StrictWorkflowRequestError,
    StrictWorkflowRequestInput,
    StrictWorkflowRequestReservation,
    StrictWorkflowRequestStore,
    _is_sha256,
)
from .strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableError,
    StrictWorkflowVariableStore,
    _format_utc_timestamp,
    _is_symlink_or_junction,
)

_AUTHORITY_FILENAME = "agent-authority.json"
_AUTHORITY_DIGEST_FILENAME = "agent-authority.sha256"
_MANIFEST_FILENAME = "manifest.json"
_GRAPH_FILENAME = "child-workflow-graph.json"
_VARIABLE_STORE_FILENAME = "variables.sqlite"


class D6ReservationError(RuntimeError):
    """Value-free failure while preparing or verifying a D6 root reservation."""


class D6ReservationConflict(D6ReservationError):
    """The request identity is already bound to different D6 content."""


class D6ReservationNeedsReconciliation(D6ReservationError):
    """A reservation may have committed but its complete snapshot was not verified."""


@dataclass(frozen=True, slots=True, repr=False)
class D6AgentReservationConfigV1:
    allowed_roots: tuple[str, ...] = field(repr=False)
    port: int = field(repr=False)
    strict_runtime_enabled: bool = field(repr=False)
    strict_agent_enabled: bool = field(repr=False)

    def __repr__(self) -> str:
        return "D6AgentReservationConfigV1(<trusted>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6ReservedRootV1:
    reservation: StrictWorkflowRequestReservation = field(repr=False)
    context: D6VerifiedRootContextV1 = field(repr=False)
    snapshot: D6VerifiedPinnedSnapshotV1 = field(repr=False)
    run_directory: Path = field(repr=False)
    replayed: bool = field(repr=False)

    def __repr__(self) -> str:
        return "D6ReservedRootV1(<verified>)"


class D6RootReservationCoordinator:
    """Private storage coordinator. It reserves a root but never starts DBOS."""

    def __init__(
        self,
        state_root: Path,
        allowed_roots: tuple[str, ...],
        *,
        definition_store: StrictWorkflowDefinitionStore | None = None,
        request_store: StrictWorkflowRequestStore | None = None,
        run_directory_factory: Callable[[], Path] | None = None,
    ) -> None:
        self._state_root = Path(state_root)
        self._allowed_roots = tuple(allowed_roots)
        self._definitions = definition_store or StrictWorkflowDefinitionStore(state_root)
        self._requests = request_store or StrictWorkflowRequestStore(state_root)
        self._run_directory_factory = run_directory_factory

    def reserve_prepared_root(
        self,
        saved_revision: StrictDefinitionRevision,
        prepared: Any,
        *,
        client_request_id: str,
        agent_config: D6AgentReservationConfigV1 | None = None,
        admission_callback: Callable[[Any, StrictWorkflowRequestInput], Callable[[], None] | None]
        | None = None,
    ) -> D6ReservedRootV1:
        """Prepare a saved D6 root, reserve format 3, then verify it read-only."""
        state_root: Path | None = None
        run_directory: Path | None = None
        owns_run_directory = False
        reserved = False
        try:
            if (
                type(client_request_id) is not str
                or _REQUEST_ID.fullmatch(client_request_id) is None
                or type(saved_revision) is not StrictDefinitionRevision
            ):
                raise D6ReservationError()
            state_root = _resolve_state_root(self._state_root)
            request_info = self._requests.inspect()
            if request_info.user_version != 2:
                raise D6ReservationError()

            root = self._definitions.get_d6_exact(
                saved_revision.definition_id,
                saved_revision.revision,
            )
            contract, contract_sha256, binding_digest = self._verify_prepared_revision(
                root,
                prepared,
            )
            resolver = self._definitions.get_d6_exact
            plan = validate_d6_definition(root, resolver)
            workspace_root = self._validate_workspace(prepared.workspace_root, state_root)
            normalized_input = normalize_input(contract, prepared.normalized_input)
            if (
                type(normalized_input) is not dict
                or canonical_json(normalized_input) != canonical_json(prepared.normalized_input)
                or sha256_json(normalized_input) != prepared.normalized_input_sha256
            ):
                raise D6ReservationError()
            request_digest = strict_request_digest_v3(
                workflow=root.definition,
                workspace_root=workspace_root,
                max_live_codex_jobs=root.max_live_codex_jobs,
                definition_id=root.definition_id,
                definition_revision=root.revision,
                source_sha256=root.source_sha256,
                contract_version=contract.contract_version,
                contract_sha256=contract_sha256,
                binding_digest=binding_digest,
                normalized_input_sha256=prepared.normalized_input_sha256,
                graph_sha256=plan.graph_sha256,
            )
            self._verify_agent_admission(plan, agent_config)

            existing = self._requests.read_by_client_request_id(client_request_id)
            if existing is not None:
                return self._replay_existing(
                    existing,
                    request_digest=request_digest,
                    graph_sha256=plan.graph_sha256,
                    definition_id=root.definition_id,
                    definition_revision=root.revision,
                    source_sha256=root.source_sha256,
                    contract_sha256=contract_sha256,
                    binding_digest=binding_digest,
                    normalized_input_sha256=prepared.normalized_input_sha256,
                    agent_config=agent_config,
                )

            run_directory = self._allocate_run_directory(state_root)
            owns_run_directory = True
            run_id = run_directory.name
            workflow_id = str(uuid.uuid4())
            created_at = _format_utc_timestamp(datetime.now(UTC))
            input_json = canonical_json(normalized_input)
            input_bytes = input_json.encode("utf-8", errors="strict")
            if not input_bytes or len(input_bytes) > _MAX_INPUT_BYTES:
                raise D6ReservationError()
            input_sha256 = hashlib.sha256(input_bytes).hexdigest()
            if input_sha256 != prepared.normalized_input_sha256:
                raise D6ReservationError()

            v2_digest = strict_request_digest_v2(
                workflow=root.definition,
                workspace_root=workspace_root,
                max_live_codex_jobs=root.max_live_codex_jobs,
                definition_id=root.definition_id,
                definition_revision=root.revision,
                source_sha256=root.source_sha256,
                contract_version=contract.contract_version,
                contract_sha256=contract_sha256,
                binding_digest=binding_digest,
                normalized_input_sha256=prepared.normalized_input_sha256,
            )
            base_v2 = StrictWorkflowManifestV2(
                run_format_version=2,
                workflow_id=workflow_id,
                run_id=run_id,
                workflow_source="ui-api",
                mode="codex-job-live",
                workspace_root=workspace_root,
                max_live_codex_jobs=root.max_live_codex_jobs,
                max_tasks=_MAX_TASKS,
                created_at=created_at,
                request_digest=v2_digest,
                definition_id=root.definition_id,
                definition_revision=root.revision,
                definition_sha256=root.source_sha256,
                source_sha256=root.source_sha256,
                contract_version=contract.contract_version,
                contract_sha256=contract_sha256,
                binding_digest=binding_digest,
                input_sha256=input_sha256,
                normalized_input_sha256=prepared.normalized_input_sha256,
                variable_store_filename=_VARIABLE_STORE_FILENAME,
                variable_store_schema_version=1,
            )
            manifest = create_d6_root_manifest_v3(base_v2, plan, root, resolver)
            if manifest.request_digest != request_digest:
                raise D6ReservationError()
            anchor = _anchor_from_manifest(manifest, client_request_id)
            context = verify_d6_root_context(manifest, anchor, plan, root, resolver)
            revisions = self._resolve_graph_revisions(root, plan)
            snapshot = D6PinnedRevisionSnapshot(run_directory, context).materialize(
                revisions,
                normalized_input,
            )

            self._initialize_root_variable_store(run_directory, manifest)
            ChildInvocationLedgerV2(run_directory, context).initialize_new_database()
            authority_json = self._prepare_agent_authority(
                snapshot,
                agent_config,
            )
            if authority_json is not None:
                self._write_authority_artifact(run_directory, authority_json)
                initialize_d6_root_agent_ledger_v1(snapshot, authority_json)
            manifest_bytes = serialize_d6_root_manifest_v3(manifest)
            _write_exclusive(
                run_directory / _MANIFEST_FILENAME,
                manifest_bytes,
            )

            request = StrictWorkflowRequestInput(
                client_request_id=client_request_id,
                workflow_id=workflow_id,
                run_id=run_id,
                request_digest=manifest.request_digest,
                definition_id=manifest.definition_id,
                definition_revision=manifest.definition_revision,
                source_sha256=manifest.source_sha256,
                contract_sha256=manifest.contract_sha256,
                binding_digest=manifest.binding_digest,
                normalized_input_sha256=manifest.normalized_input_sha256,
                created_at=manifest.created_at,
                run_format_version=3,
                contract_version=manifest.contract_version,
                graph_sha256=manifest.graph_sha256,
            )
            try:
                reservation = self._requests.reserve_strict(
                    request,
                    admission_callback=admission_callback,
                )
                reserved = True
            except StrictWorkflowRequestAdmissionRejected:
                raise
            except StrictWorkflowRequestConflict:
                return self._recover_conflicting_reservation(
                    client_request_id,
                    request_digest,
                    plan.graph_sha256,
                    run_directory,
                    agent_config,
                )
            except StrictWorkflowRequestError:
                return self._recover_uncertain_reservation(
                    client_request_id,
                    request_digest,
                    plan.graph_sha256,
                    run_id,
                    run_directory,
                    agent_config,
                )

            if reservation.replayed:
                self._remove_owned_run_directory(run_directory, state_root)
                owns_run_directory = False
                return self._replay_existing(
                    reservation,
                    request_digest=request_digest,
                    graph_sha256=plan.graph_sha256,
                    definition_id=root.definition_id,
                    definition_revision=root.revision,
                    source_sha256=root.source_sha256,
                    contract_sha256=contract_sha256,
                    binding_digest=binding_digest,
                    normalized_input_sha256=prepared.normalized_input_sha256,
                    agent_config=agent_config,
                )

            if (
                reservation.run_id != run_id
                or reservation.workflow_id != workflow_id
                or reservation.graph_sha256 != manifest.graph_sha256
            ):
                raise D6ReservationNeedsReconciliation()
            verified = self._verify_reserved_after_reservation(
                run_id,
                agent_config=agent_config,
            )
            if verified.replayed is not True:
                from .strict_executor import _initialize_d6_execution_checkpoint_store

                _initialize_d6_execution_checkpoint_store(
                    verified.run_directory,
                    verified.context.manifest,
                )
            return D6ReservedRootV1(
                reservation=verified.reservation,
                context=verified.context,
                snapshot=verified.snapshot,
                run_directory=verified.run_directory,
                replayed=reservation.replayed,
            )
        except StrictWorkflowRequestAdmissionRejected:
            if owns_run_directory and not reserved and run_directory is not None:
                self._remove_owned_run_directory(run_directory, state_root)
            raise
        except D6ReservationError:
            if owns_run_directory and not reserved and run_directory is not None:
                self._remove_owned_run_directory(run_directory, state_root)
            raise
        except (
            ChildWorkflowGraphError,
            ContractError,
            DefinitionError,
            D6AgentRuntimeError,
            D6BindingError,
            D6ChildLedgerError,
            D6PinnedSnapshotError,
            PathPolicyError,
            StrictWorkflowRequestError,
            StrictWorkflowSnapshotError,
            StrictWorkflowVariableError,
            OSError,
            TypeError,
            ValueError,
        ):
            if owns_run_directory and not reserved and run_directory is not None:
                self._remove_owned_run_directory(run_directory, state_root)
            raise D6ReservationError() from None
        except Exception:
            if owns_run_directory and not reserved and run_directory is not None:
                self._remove_owned_run_directory(run_directory, state_root)
            raise D6ReservationError() from None

    def verify_reserved_d6(
        self,
        run_id: str,
        *,
        agent_config: D6AgentReservationConfigV1 | None = None,
        historical_readonly: bool = False,
    ) -> D6ReservedRootV1:
        """Freshly verify the global v3 row and all root-local C1 bindings.

        ``historical_readonly`` verifies the saved authority artifact as bound
        evidence only. It is suitable for status projection and never grants
        permission to start or recover a worker.
        """
        try:
            if type(run_id) is not str or _RUN_ID.fullmatch(run_id) is None:
                raise D6ReservationError()
            state_root = _resolve_state_root(self._state_root)
            reservation = self._requests.read_binding(run_id)
            if (
                reservation is None
                or reservation.run_format_version != 3
                or reservation.graph_sha256 is None
            ):
                raise D6ReservationError()
            run_directory = _resolve_run_directory(state_root, run_id, create=False)
            manifest_bytes = _read_regular_file(
                run_directory / _MANIFEST_FILENAME,
                _MAX_MANIFEST_BYTES,
            )
            manifest_json = manifest_bytes.decode("utf-8", errors="strict")
            manifest = _parse_v3_manifest(manifest_bytes)
            anchor = _anchor_from_reservation(reservation)
            anchor_json = canonical_json(_anchor_dict(anchor))
            snapshot = D6PinnedRevisionSnapshot.reopen_from_binding(
                run_directory,
                manifest_json,
                anchor_json,
            )
            context = snapshot.context
            self._verify_reservation_matches_manifest(reservation, manifest)
            if historical_readonly:
                self._validate_recorded_workspace(manifest.workspace_root, state_root)
            else:
                self._validate_workspace(manifest.workspace_root, state_root)
            input_value = snapshot.root_input
            input_bytes = canonical_json(input_value).encode("utf-8", errors="strict")
            if (
                hashlib.sha256(input_bytes).hexdigest() != manifest.input_sha256
                or sha256_json(input_value) != manifest.normalized_input_sha256
            ):
                raise D6ReservationError()
            root_revision = snapshot.revision(
                manifest.definition_id,
                manifest.definition_revision,
            )
            if type(root_revision.contract) is not CompiledContract:
                raise D6ReservationError()
            self._verify_root_variable_store(run_directory, manifest, root_revision.contract)
            ChildInvocationLedgerV2(run_directory, context).verify_root_binding_readonly()
            authority_json = self._read_authority_artifact(
                snapshot,
                agent_config,
                require_current_config=not historical_readonly,
            )
            verify_d6_root_agent_ledger_v1(
                snapshot,
                authority_json,
                historical_readonly=historical_readonly,
            )
            return D6ReservedRootV1(
                reservation=reservation,
                context=context,
                snapshot=snapshot,
                run_directory=run_directory,
                replayed=reservation.replayed,
            )
        except D6ReservationError:
            raise
        except (
            ChildWorkflowGraphError,
            ContractError,
            D6AgentRuntimeError,
            D6BindingError,
            D6ChildLedgerError,
            D6PinnedSnapshotError,
            DefinitionError,
            OSError,
            PathPolicyError,
            StrictWorkflowRequestError,
            StrictWorkflowSnapshotError,
            StrictWorkflowVariableError,
            TypeError,
            ValueError,
        ):
            raise D6ReservationNeedsReconciliation() from None
        except Exception:
            raise D6ReservationNeedsReconciliation() from None

    def _verify_prepared_revision(
        self,
        revision: StrictDefinitionRevision,
        prepared: Any,
    ) -> tuple[CompiledContract, str, str]:
        contract = revision.contract
        contract_sha256 = revision.contract_sha256
        binding_digest = revision.binding_digest
        if (
            type(contract) is not CompiledContract
            or type(contract_sha256) is not str
            or not _is_sha256(contract_sha256)
            or type(binding_digest) is not str
            or not _is_sha256(binding_digest)
            or getattr(prepared, "definition_id", None) != revision.definition_id
            or getattr(prepared, "revision", None) != revision.revision
            or getattr(prepared, "source_sha256", None) != revision.source_sha256
            or getattr(prepared, "contract_sha256", None) != revision.contract_sha256
            or getattr(prepared, "binding_digest", None) != revision.binding_digest
            or getattr(prepared, "max_live_codex_jobs", None) != revision.max_live_codex_jobs
            or type(getattr(prepared, "normalized_input", None)) is not dict
            or type(getattr(prepared, "normalized_input_sha256", None)) is not str
            or not _is_sha256(prepared.normalized_input_sha256)
        ):
            raise D6ReservationError()
        if (
            canonical_json(getattr(prepared, "definition", None))
            != canonical_json(revision.definition)
            or getattr(prepared, "source_yaml", None) != revision.source_yaml
        ):
            raise D6ReservationError()
        return contract, contract_sha256, binding_digest

    def _validate_workspace(self, workspace_root: object, state_root: Path) -> str:
        if type(workspace_root) is not str:
            raise D6ReservationError()
        try:
            canonical = AllowedPathPolicy(self._allowed_roots).validate_cwd(workspace_root)
            workspace_path = Path(canonical)
            if (
                canonical != workspace_root
                or state_root == workspace_path
                or state_root.is_relative_to(workspace_path)
                or workspace_path.is_relative_to(state_root)
            ):
                raise D6ReservationError()
            return canonical
        except (PathPolicyError, OSError, ValueError):
            raise D6ReservationError() from None

    @staticmethod
    def _validate_recorded_workspace(workspace_root: object, state_root: Path) -> str:
        if type(workspace_root) is not str:
            raise D6ReservationError()
        try:
            workspace = Path(workspace_root)
            if not workspace.is_absolute() or os.path.normcase(
                os.fspath(workspace.resolve(strict=False))
            ) != os.path.normcase(workspace_root):
                raise D6ReservationError()
            state = state_root.resolve(strict=True)
            if (
                os.path.normcase(os.fspath(state)) == os.path.normcase(workspace_root)
                or state.is_relative_to(workspace)
                or workspace.is_relative_to(state)
            ):
                raise D6ReservationError()
            return workspace_root
        except (OSError, ValueError):
            raise D6ReservationError() from None

    @staticmethod
    def _verify_agent_admission(
        plan: ChildWorkflowGraphPlan,
        config: D6AgentReservationConfigV1 | None,
    ) -> None:
        if not plan.requires_agent:
            return
        if (
            type(config) is not D6AgentReservationConfigV1
            or config.strict_runtime_enabled is not True
            or config.strict_agent_enabled is not True
            or type(config.allowed_roots) is not tuple
            or type(config.port) is not int
            or not 1 <= config.port <= 65535
        ):
            raise D6ReservationError()

    def _prepare_agent_authority(
        self,
        snapshot: D6VerifiedPinnedSnapshotV1,
        config: D6AgentReservationConfigV1 | None,
    ) -> str | None:
        if not snapshot.context.graph_plan.requires_agent:
            return None
        self._verify_agent_admission(snapshot.context.graph_plan, config)
        if config is None:
            raise D6ReservationError()
        authority = create_d6_agent_authority_v1(
            snapshot.context.manifest,
            allowed_roots=config.allowed_roots,
            port=config.port,
        )
        return authority.to_json()

    def _write_authority_artifact(self, run_directory: Path, authority_json: str) -> None:
        payload = authority_json.encode("utf-8", errors="strict")
        digest = hashlib.sha256(payload).hexdigest()
        _write_exclusive(run_directory / _AUTHORITY_FILENAME, payload)
        _write_exclusive(
            run_directory / _AUTHORITY_DIGEST_FILENAME,
            (digest + "\n").encode("ascii"),
        )

    def _read_authority_artifact(
        self,
        snapshot: D6VerifiedPinnedSnapshotV1,
        config: D6AgentReservationConfigV1 | None,
        *,
        require_current_config: bool = True,
    ) -> str | None:
        run_directory = snapshot.directory.parent
        context = snapshot.context
        manifest = context.manifest
        authority_path = run_directory / _AUTHORITY_FILENAME
        digest_path = run_directory / _AUTHORITY_DIGEST_FILENAME
        if not context.graph_plan.requires_agent:
            if any(
                _is_symlink_or_junction(path) or path.exists()
                for path in (authority_path, digest_path)
            ):
                raise D6ReservationError()
            return None
        payload = _read_regular_file(authority_path, 16 * 1024)
        digest_payload = _read_regular_file(digest_path, 128)
        digest = hashlib.sha256(payload).hexdigest()
        if digest_payload != (digest + "\n").encode("ascii"):
            raise D6ReservationError()
        authority_json = payload.decode("utf-8", errors="strict")
        if (
            verify_d6_agent_authority_v1(
                snapshot,
                authority_json,
                historical_readonly=not require_current_config,
            )
            is None
        ):
            raise D6ReservationError()
        if require_current_config:
            self._verify_agent_admission(context.graph_plan, config)
            if config is None:
                raise D6ReservationError()
            expected = create_d6_agent_authority_v1(
                manifest,
                allowed_roots=config.allowed_roots,
                port=config.port,
            )
            if authority_json != expected.to_json():
                raise D6ReservationError()
        return authority_json

    def _initialize_root_variable_store(
        self,
        run_directory: Path,
        manifest: D6RootManifestV3,
    ) -> None:
        created_at = _parse_manifest_timestamp(manifest.created_at)
        StrictWorkflowVariableStore(run_directory).initialize_new_database(
            StrictWorkflowRunBindingInput(
                run_id=manifest.run_id,
                workflow_id=manifest.workflow_id,
                definition_id=manifest.definition_id,
                definition_revision=manifest.definition_revision,
                contract_sha256=manifest.contract_sha256,
                binding_digest=manifest.binding_digest,
                normalized_input_sha256=manifest.normalized_input_sha256,
                created_at=created_at,
                run_format_version=2,
                store_schema_version=1,
            )
        )

    def _verify_root_variable_store(
        self,
        run_directory: Path,
        manifest: D6RootManifestV3,
        contract: CompiledContract,
    ) -> None:
        created_at = _parse_manifest_timestamp(manifest.created_at)
        from .strict_variable_mutations import StrictWorkflowVariableMutationStore

        binding = StrictWorkflowRunBindingInput(
            run_id=manifest.run_id,
            workflow_id=manifest.workflow_id,
            definition_id=manifest.definition_id,
            definition_revision=manifest.definition_revision,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            normalized_input_sha256=manifest.normalized_input_sha256,
            created_at=created_at,
            run_format_version=2,
            store_schema_version=manifest.variable_store_schema_version,
        )
        variable_store = StrictWorkflowVariableMutationStore(run_directory, binding, contract)
        variable_store.verify_complete_state_readonly()

    def _resolve_graph_revisions(
        self,
        root: StrictDefinitionRevision,
        plan: ChildWorkflowGraphPlan,
    ) -> dict[tuple[str, int], StrictDefinitionRevision]:
        revisions: dict[tuple[str, int], StrictDefinitionRevision] = {}
        for node in plan.nodes:
            key = (node.definition_id, node.revision)
            revision = (
                root
                if key == (root.definition_id, root.revision)
                else self._definitions.get_d6_exact(*key)
            )
            if (
                revision.source_sha256 != node.source_sha256
                or revision.canonical_sha256 != node.canonical_sha256
                or revision.contract_sha256 != node.contract_sha256
                or revision.binding_digest != node.binding_digest
            ):
                raise D6ReservationError()
            revisions[key] = revision
        return revisions

    def _replay_existing(
        self,
        reservation: StrictWorkflowRequestReservation,
        *,
        request_digest: str,
        graph_sha256: str,
        definition_id: str,
        definition_revision: int,
        source_sha256: str,
        contract_sha256: str,
        binding_digest: str,
        normalized_input_sha256: str,
        agent_config: D6AgentReservationConfigV1 | None,
    ) -> D6ReservedRootV1:
        if (
            reservation.run_format_version != 3
            or reservation.request_digest != request_digest
            or reservation.graph_sha256 != graph_sha256
            or reservation.definition_id != definition_id
            or reservation.definition_revision != definition_revision
            or reservation.source_sha256 != source_sha256
            or reservation.contract_sha256 != contract_sha256
            or reservation.binding_digest != binding_digest
            or reservation.normalized_input_sha256 != normalized_input_sha256
        ):
            raise D6ReservationConflict()
        result = self._verify_reserved_after_reservation(
            reservation.run_id,
            agent_config=agent_config,
        )
        return D6ReservedRootV1(
            reservation=result.reservation,
            context=result.context,
            snapshot=result.snapshot,
            run_directory=result.run_directory,
            replayed=True,
        )

    def _verify_reserved_after_reservation(
        self,
        run_id: str,
        *,
        agent_config: D6AgentReservationConfigV1 | None,
    ) -> D6ReservedRootV1:
        try:
            return self.verify_reserved_d6(run_id, agent_config=agent_config)
        except D6ReservationNeedsReconciliation:
            raise
        except D6ReservationError:
            raise D6ReservationNeedsReconciliation() from None

    def _recover_conflicting_reservation(
        self,
        client_request_id: str,
        request_digest: str,
        graph_sha256: str,
        run_directory: Path,
        agent_config: D6AgentReservationConfigV1 | None,
    ) -> D6ReservedRootV1:
        try:
            existing = self._requests.read_by_client_request_id(client_request_id)
        except Exception:
            raise D6ReservationNeedsReconciliation() from None
        if existing is None:
            self._remove_owned_run_directory(run_directory, run_directory.parent)
            raise D6ReservationConflict()
        if existing.request_digest != request_digest or existing.graph_sha256 != graph_sha256:
            self._remove_owned_run_directory(run_directory, run_directory.parent)
            raise D6ReservationConflict()
        self._remove_owned_run_directory(run_directory, run_directory.parent)
        return self._replay_existing(
            existing,
            request_digest=request_digest,
            graph_sha256=graph_sha256,
            definition_id=existing.definition_id,
            definition_revision=existing.definition_revision,
            source_sha256=existing.source_sha256,
            contract_sha256=existing.contract_sha256,
            binding_digest=existing.binding_digest,
            normalized_input_sha256=existing.normalized_input_sha256,
            agent_config=agent_config,
        )

    def _recover_uncertain_reservation(
        self,
        client_request_id: str,
        request_digest: str,
        graph_sha256: str,
        run_id: str,
        run_directory: Path,
        agent_config: D6AgentReservationConfigV1 | None,
    ) -> D6ReservedRootV1:
        try:
            existing = self._requests.read_by_client_request_id(client_request_id)
        except Exception:
            raise D6ReservationNeedsReconciliation() from None
        if existing is None:
            self._remove_owned_run_directory(run_directory, run_directory.parent)
            raise D6ReservationError()
        if existing.run_id != run_id:
            self._remove_owned_run_directory(run_directory, run_directory.parent)
            if existing.request_digest != request_digest or existing.graph_sha256 != graph_sha256:
                raise D6ReservationConflict()
            return self._replay_existing(
                existing,
                request_digest=request_digest,
                graph_sha256=graph_sha256,
                definition_id=existing.definition_id,
                definition_revision=existing.definition_revision,
                source_sha256=existing.source_sha256,
                contract_sha256=existing.contract_sha256,
                binding_digest=existing.binding_digest,
                normalized_input_sha256=existing.normalized_input_sha256,
                agent_config=agent_config,
            )
        if existing.request_digest != request_digest or existing.graph_sha256 != graph_sha256:
            raise D6ReservationNeedsReconciliation()
        return self.verify_reserved_d6(run_id, agent_config=agent_config)

    @staticmethod
    def _verify_reservation_matches_manifest(
        reservation: StrictWorkflowRequestReservation,
        manifest: D6RootManifestV3,
    ) -> None:
        if (
            reservation.workflow_id != manifest.workflow_id
            or reservation.run_id != manifest.run_id
            or reservation.request_digest != manifest.request_digest
            or reservation.definition_id != manifest.definition_id
            or reservation.definition_revision != manifest.definition_revision
            or reservation.source_sha256 != manifest.source_sha256
            or reservation.run_format_version != manifest.run_format_version
            or reservation.contract_version != manifest.contract_version
            or reservation.contract_sha256 != manifest.contract_sha256
            or reservation.binding_digest != manifest.binding_digest
            or reservation.normalized_input_sha256 != manifest.normalized_input_sha256
            or reservation.graph_sha256 != manifest.graph_sha256
            or reservation.created_at != manifest.created_at
        ):
            raise D6ReservationNeedsReconciliation()

    def _allocate_run_directory(self, state_root: Path) -> Path:
        if self._run_directory_factory is not None:
            candidate = Path(self._run_directory_factory()).expanduser()
            if _is_symlink_or_junction(candidate):
                raise D6ReservationError()
            canonical = _resolve_run_directory(state_root, candidate.name, create=False)
            if canonical != candidate.resolve(strict=True) or any(canonical.iterdir()):
                raise D6ReservationError()
            return canonical
        state_root.mkdir(parents=True, exist_ok=True)
        for _ in range(5):
            run_id = f"run-{uuid.uuid4().hex}"
            candidate = state_root / run_id
            try:
                candidate.mkdir(mode=0o700)
            except FileExistsError:
                continue
            return _resolve_run_directory(state_root, run_id, create=False)
        raise D6ReservationError()

    @staticmethod
    def _remove_owned_run_directory(run_directory: Path, state_root: Path | None) -> None:
        if state_root is None or _is_symlink_or_junction(run_directory):
            return
        try:
            root = state_root.resolve(strict=True)
            candidate = run_directory.resolve(strict=True)
            if candidate.parent == root and _RUN_ID.fullmatch(candidate.name):
                shutil.rmtree(candidate)
        except OSError:
            return


def _anchor_from_manifest(
    manifest: D6RootManifestV3,
    client_request_id: str,
) -> D6RootReservationAnchorV1:
    return D6RootReservationAnchorV1(
        version=1,
        client_request_id=client_request_id,
        workflow_id=manifest.workflow_id,
        run_id=manifest.run_id,
        request_digest=manifest.request_digest,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        source_sha256=manifest.source_sha256,
        run_format_version=3,
        contract_version=manifest.contract_version,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        normalized_input_sha256=manifest.normalized_input_sha256,
        created_at=manifest.created_at,
        graph_sha256=manifest.graph_sha256,
    )


def _anchor_from_reservation(
    reservation: StrictWorkflowRequestReservation,
) -> D6RootReservationAnchorV1:
    if reservation.graph_sha256 is None:
        raise D6ReservationError()
    return D6RootReservationAnchorV1(
        version=1,
        client_request_id=reservation.client_request_id,
        workflow_id=reservation.workflow_id,
        run_id=reservation.run_id,
        request_digest=reservation.request_digest,
        definition_id=reservation.definition_id,
        definition_revision=reservation.definition_revision,
        source_sha256=reservation.source_sha256,
        run_format_version=reservation.run_format_version,
        contract_version=reservation.contract_version,
        contract_sha256=reservation.contract_sha256,
        binding_digest=reservation.binding_digest,
        normalized_input_sha256=reservation.normalized_input_sha256,
        created_at=reservation.created_at,
        graph_sha256=reservation.graph_sha256,
    )


def _anchor_dict(anchor: D6RootReservationAnchorV1) -> dict[str, object]:
    return {
        "version": anchor.version,
        "client_request_id": anchor.client_request_id,
        "workflow_id": anchor.workflow_id,
        "run_id": anchor.run_id,
        "request_digest": anchor.request_digest,
        "definition_id": anchor.definition_id,
        "definition_revision": anchor.definition_revision,
        "source_sha256": anchor.source_sha256,
        "run_format_version": anchor.run_format_version,
        "contract_version": anchor.contract_version,
        "contract_sha256": anchor.contract_sha256,
        "binding_digest": anchor.binding_digest,
        "normalized_input_sha256": anchor.normalized_input_sha256,
        "created_at": anchor.created_at,
        "graph_sha256": anchor.graph_sha256,
    }


def _parse_v3_manifest(payload: bytes) -> D6RootManifestV3:
    from .d6_child_bindings import parse_d6_root_manifest_v3

    return parse_d6_root_manifest_v3(payload)


def _write_exclusive(path: Path, payload: bytes) -> None:
    try:
        if _is_symlink_or_junction(path) or path.exists():
            raise D6ReservationError()
        with path.open("xb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except D6ReservationError:
        raise
    except Exception:
        raise D6ReservationError() from None


def _read_regular_file(path: Path, maximum: int) -> bytes:
    try:
        if _is_symlink_or_junction(path) or not path.is_file():
            raise D6ReservationError()
        resolved = path.resolve(strict=True)
        if resolved.parent != path.parent.resolve(strict=True):
            raise D6ReservationError()
        with resolved.open("rb") as handle:
            payload = handle.read(maximum + 1)
        if len(payload) > maximum:
            raise D6ReservationError()
        return payload
    except D6ReservationError:
        raise
    except Exception:
        raise D6ReservationError() from None
