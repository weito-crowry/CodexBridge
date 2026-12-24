"""Public-definition adapter for explicitly prepared definitions.sqlite v2."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .contracts import CompiledContract
from .definition_contract import (
    CONTRACT_MISSING,
    compile_definition_contract,
    definition_contract_object,
)
from .definitions import (
    DefinitionInvalid,
    DefinitionPage,
    DefinitionRepositoryUnavailable,
    DefinitionRevision,
    DefinitionValidation,
    WorkflowContractInvalid,
    WorkflowContractRequired,
    WorkflowContractUnavailable,
    WorkflowDefinitionRepository,
    _require_latest_revision_for_write,
)
from .strict_definitions import StrictDefinitionRevision, StrictWorkflowDefinitionStore


class StrictWorkflowDefinitionRepository(WorkflowDefinitionRepository):
    """Expose the existing strict v2 store through the definition repository shape.

    Construction never creates, migrates, or selects a database. The caller must
    explicitly prepare a v2 definitions database before using write operations.
    """

    supports_contracts = True
    supports_d6 = True

    def __init__(
        self,
        state_root: Path,
        *,
        store: StrictWorkflowDefinitionStore | None = None,
    ) -> None:
        super().__init__(state_root)
        self._strict_store = store or StrictWorkflowDefinitionStore(state_root)

    @contextmanager
    def latest_revision_write_guard(self, definition_id: str, revision: int) -> Iterator[None]:
        """Use the v2 store's existing SQLite writer boundary for the check and write."""
        with self._strict_store._write_transaction() as connection:
            _require_latest_revision_for_write(connection, definition_id, revision)
            yield

    def validate(
        self,
        source_yaml: str,
        max_live_codex_jobs: int,
        *,
        contract: object = CONTRACT_MISSING,
        strict_contract: CompiledContract | None = None,
    ) -> DefinitionValidation:
        if contract is not CONTRACT_MISSING:
            if strict_contract is not None:
                raise DefinitionInvalid("workflow validation request is invalid") from None
            strict_contract = compile_definition_contract(contract)
        return super().validate(
            source_yaml,
            max_live_codex_jobs,
            strict_contract=strict_contract,
        )

    def validate_d6(
        self,
        source_yaml: str,
        max_live_codex_jobs: int,
        *,
        contract: object,
    ) -> DefinitionValidation:
        compiled = compile_definition_contract(contract)
        return self._strict_store._validate_source_for_save(
            source_yaml,
            max_live_codex_jobs,
            compiled,
            allow_d6=True,
        )

    def create(
        self,
        *,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object = CONTRACT_MISSING,
    ) -> DefinitionRevision:
        if contract is CONTRACT_MISSING:
            saved = self._strict_store.create(
                mutation_request_id=mutation_request_id,
                source_yaml=source_yaml,
                max_live_codex_jobs=max_live_codex_jobs,
            )
        else:
            if contract is None:
                compile_definition_contract(contract)
            try:
                saved = self._strict_store.create(
                    mutation_request_id=mutation_request_id,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=max_live_codex_jobs,
                    contract=contract,
                )
            except DefinitionRepositoryUnavailable:
                raise WorkflowContractUnavailable(
                    "workflow contract storage is unavailable"
                ) from None
        return _definition_revision(saved)

    def update(
        self,
        *,
        definition_id: str,
        expected_revision: int,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object = CONTRACT_MISSING,
    ) -> DefinitionRevision:
        if contract is CONTRACT_MISSING:
            saved = self._strict_store.update(
                definition_id=definition_id,
                expected_revision=expected_revision,
                mutation_request_id=mutation_request_id,
                source_yaml=source_yaml,
                max_live_codex_jobs=max_live_codex_jobs,
            )
        elif contract is None:
            current = self._strict_store.get(definition_id, expected_revision)
            if current.is_strict:
                raise WorkflowContractRequired("workflow contract is required") from None
            raise WorkflowContractInvalid("workflow contract is invalid") from None
        else:
            try:
                saved = self._strict_store.update(
                    definition_id=definition_id,
                    expected_revision=expected_revision,
                    mutation_request_id=mutation_request_id,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=max_live_codex_jobs,
                    contract=contract,
                )
            except DefinitionRepositoryUnavailable:
                raise WorkflowContractUnavailable(
                    "workflow contract storage is unavailable"
                ) from None
        return _definition_revision(saved)

    def get(self, definition_id: str, revision: int | None = None) -> DefinitionRevision:
        return _definition_revision(self._strict_store.get(definition_id, revision))

    def create_d6(
        self,
        *,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object,
    ) -> DefinitionRevision:
        saved = self._strict_store.create_d6(
            mutation_request_id=mutation_request_id,
            source_yaml=source_yaml,
            max_live_codex_jobs=max_live_codex_jobs,
            contract=contract,
            resolver=self._strict_store.get_d6_exact,
        )
        return _definition_revision(saved)

    def update_d6(
        self,
        *,
        definition_id: str,
        expected_revision: int,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object,
    ) -> DefinitionRevision:
        saved = self._strict_store.update_d6(
            definition_id=definition_id,
            expected_revision=expected_revision,
            mutation_request_id=mutation_request_id,
            source_yaml=source_yaml,
            max_live_codex_jobs=max_live_codex_jobs,
            contract=contract,
            resolver=self._strict_store.get_d6_exact,
        )
        return _definition_revision(saved)

    def get_d6(self, definition_id: str, revision: int | None = None) -> DefinitionRevision:
        saved = self._strict_store.get(definition_id, revision, allow_d6_calls=True)
        from .task_tree import definition_has_d6_runtime_call

        if definition_has_d6_runtime_call(saved.definition):
            self._strict_store._validate_d6_graph(saved, self._strict_store.get_d6_exact)
        return _definition_revision(saved)

    def get_d6_exact(self, definition_id: str, revision: int) -> DefinitionRevision:
        return self.get_d6(definition_id, revision)

    def _create_d6(
        self,
        *,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object,
        resolver: Callable[[str, int], StrictDefinitionRevision],
    ) -> StrictDefinitionRevision:
        return self._strict_store.create_d6(
            mutation_request_id=mutation_request_id,
            source_yaml=source_yaml,
            max_live_codex_jobs=max_live_codex_jobs,
            contract=contract,
            resolver=resolver,
        )

    def _update_d6(
        self,
        *,
        definition_id: str,
        expected_revision: int,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object,
        resolver: Callable[[str, int], StrictDefinitionRevision],
    ) -> StrictDefinitionRevision:
        return self._strict_store.update_d6(
            definition_id=definition_id,
            expected_revision=expected_revision,
            mutation_request_id=mutation_request_id,
            source_yaml=source_yaml,
            max_live_codex_jobs=max_live_codex_jobs,
            contract=contract,
            resolver=resolver,
        )

    def _get_d6_exact(self, definition_id: str, revision: int) -> StrictDefinitionRevision:
        return self._strict_store.get_d6_exact(definition_id, revision)

    def revision_for_etag(
        self,
        definition_id: str,
        etag: str,
        *,
        allow_d6_calls: bool = False,
    ) -> int | None:
        return self._strict_store.revision_for_etag(
            definition_id,
            etag,
            allow_d6_calls=allow_d6_calls,
        )

    def list(
        self,
        limit: int = 50,
        cursor: str | None = None,
        *,
        project_id: str | None = None,
        unassigned: bool = False,
        known_project_ids: tuple[str, ...] = (),
    ) -> DefinitionPage:
        return self._strict_store.list(
            limit,
            cursor,
            project_id=project_id,
            unassigned=unassigned,
            known_project_ids=known_project_ids,
        )

    def list_d6(
        self,
        limit: int = 50,
        cursor: str | None = None,
        *,
        project_id: str | None = None,
        unassigned: bool = False,
        known_project_ids: tuple[str, ...] = (),
    ) -> DefinitionPage:
        return self._strict_store.list(
            limit,
            cursor,
            allow_d6_calls=True,
            project_id=project_id,
            unassigned=unassigned,
            known_project_ids=known_project_ids,
        )

    def list_gui_summaries(
        self,
        limit: int = 50,
        cursor: str | None = None,
        *,
        project_id: str | None = None,
        unassigned: bool = False,
        known_project_ids: tuple[str, ...] = (),
    ) -> tuple[tuple[dict[str, object], ...], str | None]:
        return self._strict_store.list_gui_summaries(
            limit,
            cursor,
            project_id=project_id,
            unassigned=unassigned,
            known_project_ids=known_project_ids,
        )


def _definition_revision(saved: StrictDefinitionRevision) -> DefinitionRevision:
    contract = (
        definition_contract_object(saved.contract_json_canonical)
        if saved.contract_json_canonical is not None
        else None
    )
    return DefinitionRevision(
        definition_id=saved.definition_id,
        revision=saved.revision,
        source_yaml=saved.source_yaml,
        source_sha256=saved.source_sha256,
        canonical_sha256=saved.canonical_sha256,
        max_live_codex_jobs=saved.max_live_codex_jobs,
        created_at=saved.created_at,
        etag=saved.etag,
        definition=saved.definition,
        contract_version=(saved.contract.contract_version if saved.contract is not None else None),
        contract_sha256=saved.contract_sha256,
        binding_digest=saved.binding_digest,
        contract=contract,
    )
