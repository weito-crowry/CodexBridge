from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

DefinitionDraftKind = Literal["none", "new", "loaded"]
DefinitionMutationState = Literal["idle", "in_flight", "unknown"]
DefinitionValidationState = Literal["none", "stale", "invalid", "validated"]
DefinitionSyncState = Literal["ready", "pending", "failed"]

_MAX_SOURCE_YAML_BYTES = 64 * 1024
_MAX_HTTP_REQUEST_BYTES = 128 * 1024
_SAFE_ETAG = re.compile(r'^"workflow-definition-v[12]-[0-9a-f]{64}"\Z', re.ASCII)
_SAFE_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non_finite_json_number")


@dataclass(frozen=True, slots=True)
class SavedWorkflowRevision:
    definition_id: str
    revision: int
    document_name: str
    has_contract: bool
    max_live_codex_jobs: int
    input_schema_json: str | None
    project_id: str | None = None
    title: str | None = None


@dataclass(frozen=True, slots=True)
class DefinitionDraftValue:
    """Editable source values; contract JSON remains lossless until submission."""

    source_yaml: str = ""
    max_live_codex_jobs: int = 1
    has_contract: bool = False
    contract_json: str = ""


def definition_draft_values_equal(
    draft: DefinitionDraftValue, baseline: DefinitionDraftValue
) -> bool:
    return (
        draft.source_yaml.replace("\r\n", "\n") == baseline.source_yaml.replace("\r\n", "\n")
        and draft.max_live_codex_jobs == baseline.max_live_codex_jobs
        and draft.has_contract == baseline.has_contract
        and draft.contract_json == baseline.contract_json
    )


@dataclass(frozen=True, slots=True)
class DefinitionEditingSnapshot:
    current_definition_id: str | None
    latest_revision: int
    selected_revision: int
    etag: str | None
    draft_kind: DefinitionDraftKind
    draft: DefinitionDraftValue
    baseline: DefinitionDraftValue | None
    contract_is_saved: bool
    read_only: bool
    latest_available: bool
    definition_busy: bool
    definition_sync_state: DefinitionSyncState
    mutation_state: DefinitionMutationState
    document_name: str | None
    input_schema_json: str | None
    graph_fragment_pending: bool
    validation_fingerprint: str | None
    validation_status: DefinitionValidationState
    validation_source_hash: str | None
    validation_canonical_hash: str | None
    bridge_ready: bool
    saved_start_busy: bool
    draft_generation: int

    @property
    def is_dirty(self) -> bool:
        return self.draft_kind != "none" and (
            self.graph_fragment_pending
            or (
                self.baseline is not None
                and not definition_draft_values_equal(self.draft, self.baseline)
            )
        )

    @property
    def mutation_locked(self) -> bool:
        return self.mutation_state != "idle"

    @property
    def is_new_draft(self) -> bool:
        return self.draft_kind == "new"

    @property
    def selected_revision_read_only(self) -> bool:
        return self.read_only

    @property
    def can_save(self) -> bool:
        return (
            self.draft_kind == "new"
            or (
                self.draft_kind == "loaded"
                and not self.read_only
                and self.selected_revision == self.latest_revision
                and self.etag is not None
                and _SAFE_ETAG.fullmatch(self.etag) is not None
            )
        ) and not (
            self.graph_fragment_pending
            or self.definition_busy
            or self.definition_sync_state != "ready"
            or self.mutation_locked
        )

    @property
    def can_start_saved_run(self) -> bool:
        return self.saved_run_unavailable_reason is None

    @property
    def saved_run_unavailable_reason(self) -> str | None:
        if self.draft_kind != "loaded" or self.current_definition_id is None:
            return "definition_not_loaded"
        if self.selected_revision < 1 or self.document_name is None:
            return "revision_unavailable"
        if self.is_dirty:
            return "draft_dirty"
        if self.mutation_locked:
            return "mutation_locked"
        if self.definition_busy:
            return "definition_loading"
        if self.definition_sync_state == "pending":
            return "definition_sync_pending"
        if self.definition_sync_state != "ready":
            return "definition_sync_failed"
        if not self.bridge_ready:
            return "bridge_unavailable"
        if self.saved_start_busy:
            return "saved_run_in_progress"
        return None


class DefinitionEditingSession:
    """Canonical in-memory state for one saved Workflow definition editor."""

    def __init__(self) -> None:
        self._current_definition_id: str | None = None
        self._latest_revision = 0
        self._selected_revision = 0
        self._etag: str | None = None
        self._draft_kind: DefinitionDraftKind = "none"
        self._draft = DefinitionDraftValue()
        self._baseline: DefinitionDraftValue | None = None
        self._contract_is_saved = False
        self._read_only = False
        self._latest_available = False
        self._definition_busy = False
        self._definition_sync_state: DefinitionSyncState = "ready"
        self._mutation_state: DefinitionMutationState = "idle"
        self._document_name: str | None = None
        self._input_schema_json: str | None = None
        self._graph_fragment_pending = False
        self._validation_fingerprint: str | None = None
        self._validation_status: DefinitionValidationState = "none"
        self._validation_source_hash: str | None = None
        self._validation_canonical_hash: str | None = None
        self._bridge_ready = False
        self._saved_start_busy = False
        self._draft_generation = 0

    def snapshot(self) -> DefinitionEditingSnapshot:
        return DefinitionEditingSnapshot(
            current_definition_id=self._current_definition_id,
            latest_revision=self._latest_revision,
            selected_revision=self._selected_revision,
            etag=self._etag,
            draft_kind=self._draft_kind,
            draft=self._draft,
            baseline=self._baseline,
            contract_is_saved=self._contract_is_saved,
            read_only=self._read_only,
            latest_available=self._latest_available,
            definition_busy=self._definition_busy,
            definition_sync_state=self._definition_sync_state,
            mutation_state=self._mutation_state,
            document_name=self._document_name,
            input_schema_json=self._input_schema_json,
            graph_fragment_pending=self._graph_fragment_pending,
            validation_fingerprint=self._validation_fingerprint,
            validation_status=self._validation_status,
            validation_source_hash=self._validation_source_hash,
            validation_canonical_hash=self._validation_canonical_hash,
            bridge_ready=self._bridge_ready,
            saved_start_busy=self._saved_start_busy,
            draft_generation=self._draft_generation,
        )

    @property
    def current_definition_id(self) -> str | None:
        return self._current_definition_id

    @property
    def latest_revision(self) -> int:
        return self._latest_revision

    @property
    def selected_revision(self) -> int:
        return self._selected_revision

    @property
    def etag(self) -> str | None:
        return self._etag

    @property
    def draft_kind(self) -> DefinitionDraftKind:
        return self._draft_kind

    @property
    def draft(self) -> DefinitionDraftValue:
        return self._draft

    @property
    def baseline(self) -> DefinitionDraftValue | None:
        return self._baseline

    @property
    def contract_is_saved(self) -> bool:
        return self._contract_is_saved

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def latest_available(self) -> bool:
        return self._latest_available

    @property
    def definition_busy(self) -> bool:
        return self._definition_busy

    @property
    def mutation_state(self) -> DefinitionMutationState:
        return self._mutation_state

    @property
    def document_name(self) -> str | None:
        return self._document_name

    @property
    def input_schema_json(self) -> str | None:
        return self._input_schema_json

    @property
    def graph_fragment_pending(self) -> bool:
        return self._graph_fragment_pending

    @property
    def validation_fingerprint(self) -> str | None:
        return self._validation_fingerprint

    @property
    def validation_status(self) -> DefinitionValidationState:
        return self._validation_status

    @property
    def bridge_ready(self) -> bool:
        return self._bridge_ready

    @property
    def saved_start_busy(self) -> bool:
        return self._saved_start_busy

    @property
    def definition_sync_state(self) -> DefinitionSyncState:
        return self._definition_sync_state

    @property
    def draft_generation(self) -> int:
        return self._draft_generation

    @property
    def is_dirty(self) -> bool:
        return self.snapshot().is_dirty

    @property
    def is_new_draft(self) -> bool:
        return self._draft_kind == "new"

    @property
    def selected_revision_read_only(self) -> bool:
        return self._read_only

    @property
    def mutation_locked(self) -> bool:
        return self._mutation_state != "idle"

    @property
    def can_save(self) -> bool:
        return self.snapshot().can_save

    def begin_new_draft(self) -> None:
        self._draft_generation += 1
        self._current_definition_id = None
        self._latest_revision = 0
        self._selected_revision = 0
        self._etag = None
        self._draft_kind = "new"
        self._draft = DefinitionDraftValue()
        self._baseline = self._draft
        self._contract_is_saved = False
        self._read_only = False
        self._latest_available = False
        self._definition_busy = False
        self._definition_sync_state = "ready"
        self._document_name = None
        self._input_schema_json = None
        self._graph_fragment_pending = False
        self._validation_fingerprint = None
        self._validation_status = "none"
        self._validation_source_hash = None
        self._validation_canonical_hash = None

    def load_revision_payload(
        self,
        payload: Mapping[str, object],
        *,
        definition_id: str,
        latest_revision: int,
        selected_revision: int,
    ) -> bool:
        source = payload.get("source_yaml")
        profile = payload.get("max_live_codex_jobs")
        etag = payload.get("etag")
        if (
            payload.get("definition_id") != definition_id
            or type(latest_revision) is not int
            or latest_revision < 1
            or type(selected_revision) is not int
            or not 1 <= selected_revision <= latest_revision
            or type(payload.get("revision")) is not int
            or payload.get("revision") != selected_revision
            or not isinstance(source, str)
            or type(profile) is not int
            or not 1 <= profile <= 10
            or not isinstance(etag, str)
            or _SAFE_ETAG.fullmatch(etag) is None
            or not isinstance(payload.get("document_name"), str)
        ):
            return False
        try:
            if len(source.encode("utf-8", errors="strict")) > _MAX_SOURCE_YAML_BYTES:
                return False
            has_contract = "contract" in payload
            contract_text = (
                json.dumps(payload["contract"], ensure_ascii=False, indent=2, allow_nan=False)
                if has_contract
                else ""
            )
            contract_value = payload.get("contract")
            input_schema = (
                contract_value.get("input_schema") if isinstance(contract_value, Mapping) else None
            )
            input_schema_json = (
                json.dumps(input_schema, ensure_ascii=False, indent=2, allow_nan=False)
                if input_schema is not None
                else None
            )
        except (UnicodeEncodeError, TypeError, ValueError, RecursionError):
            return False
        document_name = payload.get("document_name")
        assert isinstance(document_name, str)
        self.load_revision(
            definition_id=definition_id,
            latest_revision=latest_revision,
            selected_revision=selected_revision,
            etag=etag,
            draft=DefinitionDraftValue(source, profile, has_contract, contract_text),
            document_name=document_name,
            input_schema_json=input_schema_json,
        )
        return True

    def load_revision_payload_preserving_draft(
        self,
        payload: Mapping[str, object],
        *,
        definition_id: str,
        latest_revision: int,
        selected_revision: int,
        preserve_draft: bool,
    ) -> bool:
        draft = self._draft
        fragment_pending = self._graph_fragment_pending
        if not self.load_revision_payload(
            payload,
            definition_id=definition_id,
            latest_revision=latest_revision,
            selected_revision=selected_revision,
        ):
            return False
        if preserve_draft:
            self._draft = draft
            self._graph_fragment_pending = fragment_pending
        return True

    def load_revision(
        self,
        *,
        definition_id: str,
        latest_revision: int,
        selected_revision: int,
        etag: str,
        draft: DefinitionDraftValue,
        document_name: str,
        input_schema_json: str | None,
    ) -> None:
        self._draft_generation += 1
        self._current_definition_id = definition_id
        self._latest_revision = latest_revision
        self._selected_revision = selected_revision
        self._etag = etag
        self._draft_kind = "loaded"
        self._draft = draft
        self._baseline = draft
        self._contract_is_saved = draft.has_contract
        self._read_only = selected_revision < latest_revision
        self._latest_available = False
        self._definition_busy = False
        self._definition_sync_state = "ready"
        self._document_name = document_name
        self._input_schema_json = input_schema_json
        self._graph_fragment_pending = False
        self._validation_fingerprint = None
        self._validation_status = "none"
        self._validation_source_hash = None
        self._validation_canonical_hash = None

    def clear(self) -> None:
        self.clear_definition()
        self._mutation_state = "idle"
        self._bridge_ready = False
        self._saved_start_busy = False

    def clear_definition(self) -> None:
        self._draft_generation += 1
        self._current_definition_id = None
        self._latest_revision = 0
        self._selected_revision = 0
        self._etag = None
        self._draft_kind = "none"
        self._draft = DefinitionDraftValue()
        self._baseline = None
        self._contract_is_saved = False
        self._read_only = False
        self._latest_available = False
        self._definition_busy = False
        self._definition_sync_state = "ready"
        self._document_name = None
        self._input_schema_json = None
        self._graph_fragment_pending = False
        self._validation_fingerprint = None
        self._validation_status = "none"
        self._validation_source_hash = None
        self._validation_canonical_hash = None

    def discard_draft(self) -> None:
        if self._draft_kind == "new":
            self.clear_definition()
            return
        if self._baseline is not None:
            self._draft = self._baseline
        self._graph_fragment_pending = False
        self._validation_fingerprint = None
        self._validation_status = "none"
        self._validation_source_hash = None
        self._validation_canonical_hash = None

    def set_draft(self, draft: DefinitionDraftValue) -> None:
        value = DefinitionDraftValue(
            source_yaml=draft.source_yaml,
            max_live_codex_jobs=draft.max_live_codex_jobs,
            has_contract=draft.has_contract,
            contract_json=draft.contract_json,
        )
        if value != self._draft:
            self._draft_generation += 1
        self._draft = value
        if self._validation_status == "validated":
            self._validation_status = "stale"
        self._validation_fingerprint = None
        self._validation_source_hash = None
        self._validation_canonical_hash = None

    def update_latest_revision(self, revision: int) -> None:
        if type(revision) is int and revision >= 1:
            self._latest_revision = revision
            self._read_only = self._draft_kind == "loaded" and self._selected_revision < revision

    def set_latest_available(self, available: bool) -> None:
        self._latest_available = available

    def set_definition_busy(self, busy: bool) -> None:
        self._definition_busy = busy

    def acknowledge_saved_revision(self, *, definition_id: str, revision: int, etag: str) -> None:
        """Record a successful save ACK before canonical detail is synchronized."""
        self._current_definition_id = definition_id
        self._latest_revision = revision
        self._selected_revision = revision
        self._etag = etag
        self._draft_kind = "loaded"
        self._baseline = self._draft
        self._contract_is_saved = self._draft.has_contract
        self._read_only = False
        self._latest_available = False
        self._definition_busy = True
        self._definition_sync_state = "pending"
        self._validation_fingerprint = None
        self._validation_status = "none"
        self._validation_source_hash = None
        self._validation_canonical_hash = None

    def set_definition_sync_state(self, state: DefinitionSyncState) -> None:
        self._definition_sync_state = state

    def set_mutation_state(self, state: DefinitionMutationState) -> None:
        self._mutation_state = state

    def set_graph_fragment_pending(self, pending: bool) -> None:
        value = bool(pending)
        if value != self._graph_fragment_pending:
            self._draft_generation += 1
        self._graph_fragment_pending = value

    def set_validation_fingerprint(self, fingerprint: str | None) -> None:
        self._validation_fingerprint = fingerprint

    def set_validation_error(self) -> None:
        self._validation_fingerprint = None
        self._validation_status = "invalid"
        self._validation_source_hash = None
        self._validation_canonical_hash = None

    def set_saved_run_availability(self, *, bridge_ready: bool, busy: bool) -> None:
        self._bridge_ready = bridge_ready
        self._saved_start_busy = busy

    def saved_run_revision(self) -> SavedWorkflowRevision | None:
        state = self.snapshot()
        if not state.can_start_saved_run:
            return None
        if state.current_definition_id is None or state.document_name is None:
            return None
        return SavedWorkflowRevision(
            definition_id=state.current_definition_id,
            revision=state.selected_revision,
            document_name=state.document_name,
            has_contract=state.contract_is_saved,
            max_live_codex_jobs=state.draft.max_live_codex_jobs,
            input_schema_json=state.input_schema_json,
        )

    def draft_payload(self) -> tuple[dict[str, object] | None, str | None]:
        if self._graph_fragment_pending:
            return None, "unapplied_graph_fragment"
        source_yaml = self._draft.source_yaml
        try:
            source_size = len(source_yaml.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            return None, "invalid_source"
        if source_size > _MAX_SOURCE_YAML_BYTES:
            return None, "source_too_large"
        profile = self._draft.max_live_codex_jobs
        if type(profile) is not int or not 1 <= profile <= 10:
            return None, "invalid_profile"
        payload: dict[str, object] = {
            "source_yaml": source_yaml,
            "max_live_codex_jobs": profile,
        }
        if self._draft.has_contract:
            raw_contract = self._draft.contract_json
            if not raw_contract.strip():
                return None, "contract_required"
            try:
                contract = json.loads(
                    raw_contract,
                    object_pairs_hook=_unique_object,
                    parse_constant=_reject_json_constant,
                )
            except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
                return None, "invalid_contract_json"
            if not isinstance(contract, dict):
                return None, "invalid_contract_json"
            payload["contract"] = contract
        try:
            encoded_size = len(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
        except (UnicodeEncodeError, TypeError, ValueError, RecursionError):
            return None, "invalid_request"
        if encoded_size > _MAX_HTTP_REQUEST_BYTES - 128:
            return None, "request_too_large"
        return payload, None

    def draft_fingerprint(self) -> str:
        payload, error = self.draft_payload()
        if error is not None or payload is None:
            draft = self._draft
            material: object = [
                draft.source_yaml,
                draft.max_live_codex_jobs,
                draft.has_contract,
                draft.contract_json,
            ]
        else:
            material = payload
        encoded = json.dumps(material, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def apply_validation_response(self, payload: object, *, fingerprint: str) -> bool:
        if fingerprint != self.draft_fingerprint():
            self._validation_status = "stale"
            self._validation_fingerprint = None
            return False
        if not isinstance(payload, Mapping) or payload.get("valid") is not True:
            self._validation_status = "invalid"
            self._validation_fingerprint = None
            return False
        source_hash = payload.get("source_sha256")
        canonical_hash = payload.get("canonical_sha256")
        if (
            not isinstance(source_hash, str)
            or not _SAFE_SHA256.fullmatch(source_hash)
            or not isinstance(canonical_hash, str)
            or not _SAFE_SHA256.fullmatch(canonical_hash)
            or payload.get("max_live_codex_jobs") != self._draft.max_live_codex_jobs
        ):
            self._validation_status = "invalid"
            self._validation_fingerprint = None
            return False
        self._validation_status = "validated"
        self._validation_fingerprint = fingerprint
        self._validation_source_hash = source_hash
        self._validation_canonical_hash = canonical_hash
        return True
