"""Pinned, root-local D6 revision snapshots for isolated child execution."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from .child_workflow_graph import (
    MAX_CHILD_WORKFLOW_GRAPH_EDGES,
    MAX_CHILD_WORKFLOW_GRAPH_NODES,
    WorkflowRevisionKey,
    validate_d6_definition,
)
from .contracts import (
    MAX_CONTRACT_BYTES,
    CompiledContract,
    canonical_json,
    compile_contract,
    normalize_input,
    parse_strict_json,
    sha256_json,
)
from .d6_child_bindings import (
    D6BindingError,
    D6RootReservationAnchorV1,
    D6VerifiedRootContextV1,
    parse_d6_root_manifest_v3,
    serialize_d6_child_graph_plan_v1,
    verify_d6_root_context,
)
from .definitions import _is_canonical_utc_timestamp
from .strict_definitions import (
    StrictDefinitionRevision,
    _contract_binding,
    _strict_etag,
)
from .strict_manifest import (
    _MAX_INPUT_BYTES,
    _MAX_WORKFLOW_BYTES,
    StrictWorkflowSnapshotError,
    _parse_manifest_timestamp,
    _parse_workflow_source,
    _validate_sha256,
)
from .strict_variables import _is_symlink_or_junction

_SNAPSHOT_DIRECTORY = "d6-pinned-snapshot-v1"
_PINNED_DIRECTORY = "pinned-revisions"
_GRAPH_FILENAME = "child-workflow-graph.json"
_ROOT_INPUT_FILENAME = "input.json"
_WORKFLOW_FILENAME = "workflow.yaml"
_CONTRACT_FILENAME = "contract.json"
_REVISION_METADATA_FILENAME = "revision-metadata.json"
_SNAPSHOT_SEAL = object()


class D6PinnedSnapshotError(ValueError):
    """A pinned D6 snapshot is incomplete, unsafe, or mismatched."""


@dataclass(frozen=True, slots=True, repr=False)
class _RevisionRecord:
    definition_id: str = field(repr=False)
    revision: int = field(repr=False)
    source_yaml: str = field(repr=False)
    source_sha256: str = field(repr=False)
    canonical_sha256: str = field(repr=False)
    max_live_codex_jobs: int = field(repr=False)
    created_at: str = field(repr=False)
    contract_json_canonical: str = field(repr=False)
    contract_sha256: str = field(repr=False)
    binding_digest: str = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class D6VerifiedPinnedSnapshotV1:
    """An immutable verified view; revision definitions are detached on read."""

    directory: Path = field(repr=False)
    context: D6VerifiedRootContextV1 = field(repr=False)
    _records: tuple[_RevisionRecord, ...] = field(repr=False)
    _root_input_json: str = field(repr=False)
    _seal: object = field(default=None, repr=False, compare=False)

    def __repr__(self) -> str:
        return "D6VerifiedPinnedSnapshotV1(<verified>)"

    @property
    def root_input(self) -> dict[str, Any]:
        if self._seal is not _SNAPSHOT_SEAL:
            raise D6PinnedSnapshotError("D6 pinned snapshot is not verified")
        value = parse_strict_json(self._root_input_json)
        if type(value) is not dict:
            raise D6PinnedSnapshotError("D6 root input snapshot is invalid")
        return value

    def revision(self, definition_id: str, revision: int) -> StrictDefinitionRevision:
        if self._seal is not _SNAPSHOT_SEAL:
            raise D6PinnedSnapshotError("D6 pinned snapshot is not verified")
        matches = [
            item
            for item in self._records
            if item.definition_id == definition_id and item.revision == revision
        ]
        if len(matches) != 1:
            raise D6PinnedSnapshotError("D6 pinned revision is missing or ambiguous")
        return _revision_from_record(matches[0])

    def resolver(self, definition_id: str, revision: int) -> StrictDefinitionRevision:
        """Resolve only the exact revision stored in this verified snapshot."""
        return self.revision(definition_id, revision)

    def revisions(self) -> dict[WorkflowRevisionKey, StrictDefinitionRevision]:
        if self._seal is not _SNAPSHOT_SEAL:
            raise D6PinnedSnapshotError("D6 pinned snapshot is not verified")
        return {
            WorkflowRevisionKey(record.definition_id, record.revision): _revision_from_record(
                record
            )
            for record in self._records
        }


class D6PinnedRevisionSnapshot:
    """Create or reopen one atomic new-only snapshot namespace under a root run."""

    def __init__(self, root_run_directory: Path, context: D6VerifiedRootContextV1) -> None:
        self._root_run_directory = Path(root_run_directory).expanduser()
        self._context = context

    def materialize(
        self,
        revisions: Mapping[tuple[str, int], StrictDefinitionRevision],
        root_input: object,
    ) -> D6VerifiedPinnedSnapshotV1:
        records, checked_context, input_json = self._validate_source_revisions(
            revisions, root_input
        )
        root = self._resolve_root()
        target = root / _SNAPSHOT_DIRECTORY
        if _is_symlink_or_junction(target):
            raise D6PinnedSnapshotError("D6 pinned snapshot path is unsafe")
        if target.exists():
            return self._open_directory(target, checked_context, expected_input_json=input_json)

        stage = Path(tempfile.mkdtemp(prefix=".d6-pinned-stage-", dir=root))
        published = False
        try:
            self._write_snapshot_tree(stage, records, checked_context, input_json)
            self._open_directory(stage, checked_context, expected_input_json=input_json)
            try:
                os.rename(stage, target)
                published = True
            except OSError:
                # A concurrent complete publisher may have won; never replace it.
                if not target.exists() or _is_symlink_or_junction(target):
                    raise
                existing = self._open_directory(
                    target, checked_context, expected_input_json=input_json
                )
                return existing
            return self._open_directory(target, checked_context, expected_input_json=input_json)
        except D6PinnedSnapshotError:
            raise
        except Exception:
            raise D6PinnedSnapshotError("D6 pinned snapshot could not be published") from None
        finally:
            if not published and stage.exists():
                shutil.rmtree(stage, ignore_errors=True)

    def open_verified(self, root_input: object | None = None) -> D6VerifiedPinnedSnapshotV1:
        root = self._resolve_root()
        target = root / _SNAPSHOT_DIRECTORY
        if root_input is None:
            expected_input_json = None
        else:
            expected_input_json = canonical_json(root_input)
        return self._open_directory(
            target,
            self._context,
            expected_input_json=expected_input_json,
        )

    @classmethod
    def read_exact_revision_for_checkpoint(
        cls,
        root_run_directory: Path,
        checkpoint_identity: Mapping[str, object],
    ) -> StrictDefinitionRevision:
        """Read one graph-bound revision without rebuilding the complete graph."""
        try:
            if type(checkpoint_identity) is not dict:
                raise D6PinnedSnapshotError("D6 checkpoint identity is invalid")
            definition_id = checkpoint_identity.get("definition_id")
            revision_number = checkpoint_identity.get("definition_revision")
            if (
                type(definition_id) is not str
                or type(revision_number) is not int
                or revision_number < 1
                or type(checkpoint_identity.get("graph_sha256")) is not str
            ):
                raise D6PinnedSnapshotError("D6 checkpoint identity is invalid")
            if str(uuid.UUID(definition_id)) != definition_id:
                raise D6PinnedSnapshotError("D6 checkpoint identity is invalid")

            root = Path(root_run_directory).expanduser()
            if _is_symlink_or_junction(root):
                raise D6PinnedSnapshotError("D6 checkpoint root is unsafe")
            root = root.resolve(strict=True)
            snapshot = root / _SNAPSHOT_DIRECTORY
            pinned = snapshot / _PINNED_DIRECTORY
            definition_directory = pinned / definition_id
            revision_directory = definition_directory / str(revision_number)
            directories = (snapshot, pinned, definition_directory, revision_directory)
            parents = (root, snapshot, pinned, definition_directory)
            for directory, parent in zip(directories, parents, strict=True):
                if (
                    _is_symlink_or_junction(directory)
                    or not directory.is_dir()
                    or directory.resolve(strict=True).parent != parent.resolve(strict=True)
                ):
                    raise D6PinnedSnapshotError("D6 checkpoint revision path is unsafe")

            graph_limit = (
                MAX_CHILD_WORKFLOW_GRAPH_NODES * _MAX_WORKFLOW_BYTES
                + MAX_CHILD_WORKFLOW_GRAPH_EDGES * 256
            )
            graph_bytes = _read_regular_file(snapshot / _GRAPH_FILENAME, graph_limit)
            graph = parse_strict_json(graph_bytes)
            if (
                type(graph) is not dict
                or set(graph) != {"version", "root", "nodes", "edges", "requires_agent"}
                or graph.get("version") != 1
                or type(graph.get("nodes")) is not list
                or canonical_json(graph).encode("utf-8") != graph_bytes
                or sha256_json(
                    {
                        "domain": "codexbridge-child-workflow-graph-v1",
                        "graph": graph,
                    }
                )
                != checkpoint_identity["graph_sha256"]
            ):
                raise D6PinnedSnapshotError("D6 checkpoint graph is invalid")
            node_fields = {
                "definition_id",
                "revision",
                "source_sha256",
                "canonical_sha256",
                "contract_version",
                "contract_sha256",
                "binding_digest",
                "max_live_codex_jobs",
                "local_capability",
            }
            matches = [
                node
                for node in graph["nodes"]
                if type(node) is dict
                and node.get("definition_id") == definition_id
                and type(node.get("revision")) is int
                and node.get("revision") == revision_number
            ]
            if len(matches) != 1 or set(matches[0]) != node_fields:
                raise D6PinnedSnapshotError("D6 checkpoint graph node is invalid")
            node = matches[0]
            expected_fields = (
                ("source_sha256", "source_sha256"),
                ("canonical_sha256", "canonical_sha256"),
                ("contract_sha256", "contract_sha256"),
                ("binding_digest", "binding_digest"),
            )
            if any(
                type(checkpoint_identity.get(identity_field)) is not str
                or node[node_field] != checkpoint_identity[identity_field]
                for node_field, identity_field in expected_fields
            ):
                raise D6PinnedSnapshotError("D6 checkpoint graph identity mismatch")

            source_bytes = _read_regular_file(
                revision_directory / _WORKFLOW_FILENAME,
                _MAX_WORKFLOW_BYTES,
            )
            contract_bytes = _read_regular_file(
                revision_directory / _CONTRACT_FILENAME,
                MAX_CONTRACT_BYTES,
            )
            metadata_bytes = _read_regular_file(
                revision_directory / _REVISION_METADATA_FILENAME,
                1024,
            )
            metadata = parse_strict_json(metadata_bytes)
            if (
                type(metadata) is not dict
                or set(metadata) != {"created_at"}
                or type(metadata["created_at"]) is not str
                or canonical_json(metadata).encode("utf-8") != metadata_bytes
            ):
                raise D6PinnedSnapshotError("D6 checkpoint revision metadata is invalid")
            revision = _revision_from_payload(
                definition_id=definition_id,
                revision=revision_number,
                source_text=source_bytes.decode("utf-8", errors="strict"),
                contract_text=contract_bytes.decode("utf-8", errors="strict"),
                source_sha256=node["source_sha256"],
                canonical_sha256=node["canonical_sha256"],
                max_live_codex_jobs=node["max_live_codex_jobs"],
                created_at=metadata["created_at"],
            )
            if (
                revision.contract is None
                or revision.contract.contract_version != node["contract_version"]
                or revision.contract_sha256 != node["contract_sha256"]
                or revision.binding_digest != node["binding_digest"]
            ):
                raise D6PinnedSnapshotError("D6 checkpoint revision binding mismatch")
            return revision
        except D6PinnedSnapshotError:
            raise
        except Exception:
            raise D6PinnedSnapshotError("D6 checkpoint revision is invalid") from None

    @classmethod
    def reopen_from_binding(
        cls,
        root_run_directory: Path,
        manifest_json: str,
        anchor_json: str,
    ) -> D6VerifiedPinnedSnapshotV1:
        """Rebuild a verified root context from serialized DBOS workflow arguments."""
        try:
            if type(manifest_json) is not str or type(anchor_json) is not str:
                raise D6PinnedSnapshotError("D6 root binding arguments are invalid")
            manifest_bytes = manifest_json.encode("utf-8", errors="strict")
            anchor_bytes = anchor_json.encode("utf-8", errors="strict")
            manifest = parse_d6_root_manifest_v3(manifest_bytes)
            anchor_value = parse_strict_json(anchor_bytes)
            anchor_fields = {item.name for item in fields(D6RootReservationAnchorV1)}
            if (
                type(anchor_value) is not dict
                or set(anchor_value) != anchor_fields
                or canonical_json(anchor_value).encode("utf-8") != anchor_bytes
            ):
                raise D6PinnedSnapshotError("D6 root reservation anchor is invalid")
            anchor = D6RootReservationAnchorV1(**anchor_value)

            root = Path(root_run_directory).expanduser()
            if _is_symlink_or_junction(root):
                raise D6PinnedSnapshotError("D6 root run path is unsafe")
            root = root.resolve(strict=True)
            if not root.is_dir():
                raise D6PinnedSnapshotError("D6 root run directory is unavailable")
            snapshot_directory = root / _SNAPSHOT_DIRECTORY
            if _is_symlink_or_junction(snapshot_directory):
                raise D6PinnedSnapshotError("D6 pinned snapshot path is unsafe")

            graph_limit = (
                MAX_CHILD_WORKFLOW_GRAPH_NODES * _MAX_WORKFLOW_BYTES
                + MAX_CHILD_WORKFLOW_GRAPH_EDGES * 256
            )
            graph_bytes = _read_regular_file(
                snapshot_directory / _GRAPH_FILENAME,
                graph_limit,
            )
            graph_value = parse_strict_json(graph_bytes)
            if (
                type(graph_value) is not dict
                or set(graph_value) != {"version", "root", "nodes", "edges", "requires_agent"}
                or type(graph_value["version"]) is not int
                or graph_value["version"] != 1
                or type(graph_value["root"]) is not dict
                or set(graph_value["root"]) != {"definition_id", "revision"}
                or type(graph_value["nodes"]) is not list
                or not graph_value["nodes"]
                or len(graph_value["nodes"]) > MAX_CHILD_WORKFLOW_GRAPH_NODES
                or type(graph_value["edges"]) is not list
                or (not graph_value["edges"] and len(graph_value["nodes"]) != 1)
                or len(graph_value["edges"]) > MAX_CHILD_WORKFLOW_GRAPH_EDGES
                or type(graph_value["requires_agent"]) is not bool
                or canonical_json(graph_value).encode("utf-8") != graph_bytes
            ):
                raise D6PinnedSnapshotError("D6 pinned graph payload is invalid")
            root_key_value = graph_value["root"]
            if (
                type(root_key_value["definition_id"]) is not str
                or type(root_key_value["revision"]) is not int
                or root_key_value["definition_id"] != manifest.definition_id
                or root_key_value["revision"] != manifest.definition_revision
            ):
                raise D6PinnedSnapshotError("D6 pinned graph root does not match its manifest")

            node_metadata: dict[tuple[str, int], tuple[str, str, int]] = {}
            node_fields = {
                "definition_id",
                "revision",
                "source_sha256",
                "canonical_sha256",
                "contract_version",
                "contract_sha256",
                "binding_digest",
                "max_live_codex_jobs",
                "local_capability",
            }
            for node in graph_value["nodes"]:
                if type(node) is not dict or set(node) != node_fields:
                    raise D6PinnedSnapshotError("D6 pinned graph node is invalid")
                definition_id = node["definition_id"]
                revision_number = node["revision"]
                source_sha256 = node["source_sha256"]
                canonical_sha256 = node["canonical_sha256"]
                max_live_codex_jobs = node["max_live_codex_jobs"]
                if (
                    type(definition_id) is not str
                    or type(revision_number) is not int
                    or revision_number < 1
                    or type(source_sha256) is not str
                    or type(canonical_sha256) is not str
                    or type(max_live_codex_jobs) is not int
                    or max_live_codex_jobs not in {1, 2, 3}
                ):
                    raise D6PinnedSnapshotError("D6 pinned graph node identity is invalid")
                try:
                    if str(uuid.UUID(definition_id)) != definition_id:
                        raise ValueError
                    _validate_sha256(source_sha256)
                    _validate_sha256(canonical_sha256)
                except Exception:
                    raise D6PinnedSnapshotError(
                        "D6 pinned graph node identity is invalid"
                    ) from None
                key = (definition_id, revision_number)
                if key in node_metadata:
                    raise D6PinnedSnapshotError("D6 pinned graph contains duplicate nodes")
                node_metadata[key] = (source_sha256, canonical_sha256, max_live_codex_jobs)

            expected_files = {_GRAPH_FILENAME, _ROOT_INPUT_FILENAME}
            expected_directories = {_PINNED_DIRECTORY}
            for definition_id, revision_number in node_metadata:
                base_relative = f"{_PINNED_DIRECTORY}/{definition_id}/{revision_number}"
                expected_directories.add(f"{_PINNED_DIRECTORY}/{definition_id}")
                expected_directories.add(base_relative)
                expected_files.update(
                    f"{base_relative}/{filename}"
                    for filename in (
                        _WORKFLOW_FILENAME,
                        _CONTRACT_FILENAME,
                        _REVISION_METADATA_FILENAME,
                    )
                )
            files, directories = _list_tree(
                snapshot_directory,
                max_entries=MAX_CHILD_WORKFLOW_GRAPH_NODES * 5 + 3,
            )
            if files != expected_files or directories != expected_directories:
                raise D6PinnedSnapshotError("D6 pinned snapshot contains an incomplete tree")

            revisions: dict[tuple[str, int], StrictDefinitionRevision] = {}
            for key, (
                source_sha256,
                canonical_sha256,
                max_live_codex_jobs,
            ) in node_metadata.items():
                definition_id, revision_number = key
                revision_directory = (
                    snapshot_directory / _PINNED_DIRECTORY / definition_id / str(revision_number)
                )
                source_bytes = _read_regular_file(
                    revision_directory / _WORKFLOW_FILENAME,
                    _MAX_WORKFLOW_BYTES,
                )
                contract_bytes = _read_regular_file(
                    revision_directory / _CONTRACT_FILENAME,
                    MAX_CONTRACT_BYTES,
                )
                metadata_bytes = _read_regular_file(
                    revision_directory / _REVISION_METADATA_FILENAME,
                    1024,
                )
                metadata = parse_strict_json(metadata_bytes)
                if (
                    type(metadata) is not dict
                    or set(metadata) != {"created_at"}
                    or type(metadata["created_at"]) is not str
                    or canonical_json(metadata).encode("utf-8") != metadata_bytes
                ):
                    raise D6PinnedSnapshotError("D6 pinned revision metadata is invalid")
                _validate_revision_timestamp(metadata["created_at"])
                revisions[key] = _revision_from_payload(
                    definition_id=definition_id,
                    revision=revision_number,
                    source_text=source_bytes.decode("utf-8", errors="strict"),
                    contract_text=contract_bytes.decode("utf-8", errors="strict"),
                    source_sha256=source_sha256,
                    canonical_sha256=canonical_sha256,
                    max_live_codex_jobs=max_live_codex_jobs,
                    created_at=metadata["created_at"],
                )

            root_key = (manifest.definition_id, manifest.definition_revision)
            root_revision = revisions.get(root_key)
            if root_revision is None:
                raise D6PinnedSnapshotError("D6 pinned root revision is missing")

            def resolver(definition_id: str, revision: int) -> StrictDefinitionRevision:
                revision_value = revisions.get((definition_id, revision))
                if revision_value is None:
                    raise D6PinnedSnapshotError("D6 pinned revision is missing")
                return revision_value

            graph_plan = validate_d6_definition(root_revision, resolver)
            context = verify_d6_root_context(
                manifest,
                anchor,
                graph_plan,
                root_revision,
                resolver,
            )
            return cls(root, context).open_verified()
        except D6PinnedSnapshotError:
            raise
        except Exception:
            raise D6PinnedSnapshotError("D6 pinned snapshot could not be reopened") from None

    def _validate_source_revisions(
        self,
        revisions: Mapping[tuple[str, int], StrictDefinitionRevision],
        root_input: object,
    ) -> tuple[tuple[_RevisionRecord, ...], D6VerifiedRootContextV1, str]:
        try:
            if type(revisions) is not dict or type(root_input) is not dict:
                raise D6PinnedSnapshotError("D6 pinned snapshot source is invalid")
            node_keys = {
                (node.definition_id, node.revision) for node in self._context.graph_plan.nodes
            }
            if set(revisions) != node_keys:
                raise D6PinnedSnapshotError("D6 pinned revision set does not match the graph")
            checked: dict[tuple[str, int], StrictDefinitionRevision] = {}
            records: list[_RevisionRecord] = []
            for key in sorted(node_keys):
                revision = revisions.get(key)
                if type(revision) is not StrictDefinitionRevision:
                    raise D6PinnedSnapshotError("D6 pinned revision is invalid")
                detached, record = _validate_revision(revision)
                if (detached.definition_id, detached.revision) != key:
                    raise D6PinnedSnapshotError("D6 pinned revision identity mismatch")
                checked[key] = detached
                records.append(record)
            root_key = (
                self._context.manifest.definition_id,
                self._context.manifest.definition_revision,
            )
            root_revision = checked.get(root_key)
            if root_revision is None:
                raise D6PinnedSnapshotError("D6 root revision is missing")

            def resolver(definition_id: str, revision: int) -> StrictDefinitionRevision:
                result = checked.get((definition_id, revision))
                if result is None:
                    raise D6PinnedSnapshotError("D6 pinned revision is missing")
                return result

            verified_context = verify_d6_root_context(
                self._context.manifest,
                self._context.root_anchor,
                self._context.graph_plan,
                root_revision,
                resolver,
            )
            root_contract = root_revision.contract
            if type(root_contract) is not CompiledContract:
                raise D6PinnedSnapshotError("D6 root contract is missing")
            normalized = normalize_input(root_contract, root_input)
            input_json = canonical_json(normalized)
            input_bytes = input_json.encode("utf-8", errors="strict")
            manifest = verified_context.manifest
            if (
                not input_bytes
                or len(input_bytes) > _MAX_INPUT_BYTES
                or hashlib.sha256(input_bytes).hexdigest() != manifest.input_sha256
                or sha256_json(normalized) != manifest.normalized_input_sha256
                or canonical_json(normalized) != canonical_json(root_input)
            ):
                raise D6PinnedSnapshotError("D6 root input does not match its binding")
            return tuple(records), verified_context, input_json
        except D6PinnedSnapshotError:
            raise
        except (D6BindingError, TypeError, ValueError):
            raise D6PinnedSnapshotError("D6 pinned snapshot source is invalid") from None
        except Exception:
            raise D6PinnedSnapshotError("D6 pinned snapshot source is invalid") from None

    def _write_snapshot_tree(
        self,
        stage: Path,
        records: tuple[_RevisionRecord, ...],
        context: D6VerifiedRootContextV1,
        input_json: str,
    ) -> None:
        if _is_symlink_or_junction(stage):
            raise D6PinnedSnapshotError("D6 pinned staging path is unsafe")
        pinned_root = stage / _PINNED_DIRECTORY
        pinned_root.mkdir()
        for record in records:
            revision_directory = pinned_root / record.definition_id / str(record.revision)
            revision_directory.mkdir(parents=True)
            (revision_directory / _WORKFLOW_FILENAME).write_bytes(
                record.source_yaml.encode("utf-8", errors="strict")
            )
            (revision_directory / _CONTRACT_FILENAME).write_bytes(
                record.contract_json_canonical.encode("utf-8", errors="strict")
            )
            (revision_directory / _REVISION_METADATA_FILENAME).write_bytes(
                canonical_json({"created_at": record.created_at}).encode("utf-8")
            )
        (stage / _GRAPH_FILENAME).write_bytes(serialize_d6_child_graph_plan_v1(context))
        (stage / _ROOT_INPUT_FILENAME).write_bytes(input_json.encode("utf-8", errors="strict"))

    def _open_directory(
        self,
        directory: Path,
        supplied_context: D6VerifiedRootContextV1,
        *,
        expected_input_json: str | None,
    ) -> D6VerifiedPinnedSnapshotV1:
        try:
            root = self._resolve_root()
            if (
                directory.parent.resolve(strict=True) != root
                or _is_symlink_or_junction(directory)
                or not directory.exists()
                or not directory.is_dir()
            ):
                raise D6PinnedSnapshotError("D6 pinned snapshot is missing or unsafe")
            resolved_directory = directory.resolve(strict=True)
            if resolved_directory.parent != root or resolved_directory.name != _SNAPSHOT_DIRECTORY:
                # The staging directory is allowed only during its pre-publish verification.
                if not directory.name.startswith(".d6-pinned-stage-"):
                    raise D6PinnedSnapshotError("D6 pinned snapshot escaped its root")
            expected_files = {
                _GRAPH_FILENAME,
                _ROOT_INPUT_FILENAME,
            }
            expected_directories = {_PINNED_DIRECTORY}
            records_by_key: dict[tuple[str, int], _RevisionRecord] = {}
            for node in supplied_context.graph_plan.nodes:
                revision_path = (
                    _PINNED_DIRECTORY + "/" + node.definition_id + "/" + str(node.revision)
                )
                expected_directories.add(_PINNED_DIRECTORY + "/" + node.definition_id)
                expected_directories.add(revision_path)
                expected_files.add(revision_path + "/" + _WORKFLOW_FILENAME)
                expected_files.add(revision_path + "/" + _CONTRACT_FILENAME)
                expected_files.add(revision_path + "/" + _REVISION_METADATA_FILENAME)
            files, directories = _list_tree(
                directory,
                max_entries=len(expected_files) + len(expected_directories),
            )
            if files != expected_files or directories != expected_directories:
                raise D6PinnedSnapshotError("D6 pinned snapshot contains an incomplete tree")

            graph_limit = (
                MAX_CHILD_WORKFLOW_GRAPH_NODES * _MAX_WORKFLOW_BYTES
                + MAX_CHILD_WORKFLOW_GRAPH_EDGES * 256
            )
            graph_bytes = _read_regular_file(directory / _GRAPH_FILENAME, graph_limit)
            if graph_bytes != serialize_d6_child_graph_plan_v1(supplied_context):
                raise D6PinnedSnapshotError("D6 pinned graph file does not match the root binding")
            input_bytes = _read_regular_file(directory / _ROOT_INPUT_FILENAME, _MAX_INPUT_BYTES)
            input_value = parse_strict_json(input_bytes)
            if (
                type(input_value) is not dict
                or canonical_json(input_value).encode("utf-8") != input_bytes
            ):
                raise D6PinnedSnapshotError("D6 root input snapshot is not canonical")
            input_json = input_bytes.decode("utf-8", errors="strict")
            if expected_input_json is not None and input_json != expected_input_json:
                raise D6PinnedSnapshotError("D6 root input snapshot changed")
            manifest = supplied_context.manifest
            if (
                hashlib.sha256(input_bytes).hexdigest() != manifest.input_sha256
                or sha256_json(input_value) != manifest.normalized_input_sha256
            ):
                raise D6PinnedSnapshotError("D6 root input snapshot digest mismatch")

            for node in supplied_context.graph_plan.nodes:
                key = (node.definition_id, node.revision)
                base = directory / _PINNED_DIRECTORY / node.definition_id / str(node.revision)
                source_bytes = _read_regular_file(base / _WORKFLOW_FILENAME, _MAX_WORKFLOW_BYTES)
                contract_bytes = _read_regular_file(base / _CONTRACT_FILENAME, MAX_CONTRACT_BYTES)
                metadata_bytes = _read_regular_file(base / _REVISION_METADATA_FILENAME, 1024)
                metadata = parse_strict_json(metadata_bytes)
                if (
                    type(metadata) is not dict
                    or set(metadata) != {"created_at"}
                    or type(metadata["created_at"]) is not str
                    or canonical_json(metadata).encode("utf-8") != metadata_bytes
                ):
                    raise D6PinnedSnapshotError("D6 pinned revision metadata is invalid")
                _validate_revision_timestamp(metadata["created_at"])
                source_text = source_bytes.decode("utf-8", errors="strict")
                contract_text = contract_bytes.decode("utf-8", errors="strict")
                revision = _revision_from_payload(
                    definition_id=node.definition_id,
                    revision=node.revision,
                    source_text=source_text,
                    contract_text=contract_text,
                    source_sha256=node.source_sha256,
                    canonical_sha256=node.canonical_sha256,
                    max_live_codex_jobs=node.max_live_codex_jobs,
                    created_at=metadata["created_at"],
                )
                records_by_key[key] = _record_from_revision(revision)
            root_key = (manifest.definition_id, manifest.definition_revision)
            root_record = records_by_key.get(root_key)
            if root_record is None:
                raise D6PinnedSnapshotError("D6 pinned root revision is missing")

            def resolver(definition_id: str, revision: int) -> StrictDefinitionRevision:
                record = records_by_key.get((definition_id, revision))
                if record is None:
                    raise D6PinnedSnapshotError("D6 pinned revision is missing")
                return _revision_from_record(record)

            root_revision = _revision_from_record(root_record)
            context = verify_d6_root_context(
                manifest,
                supplied_context.root_anchor,
                supplied_context.graph_plan,
                root_revision,
                resolver,
            )
            root_contract = root_revision.contract
            if type(root_contract) is not CompiledContract:
                raise D6PinnedSnapshotError("D6 root contract is missing")
            normalized = normalize_input(root_contract, input_value)
            if canonical_json(normalized) != input_json:
                raise D6PinnedSnapshotError("D6 root input is not normalized")
            return D6VerifiedPinnedSnapshotV1(
                directory=resolved_directory,
                context=context,
                _records=tuple(records_by_key[key] for key in sorted(records_by_key)),
                _root_input_json=input_json,
                _seal=_SNAPSHOT_SEAL,
            )
        except D6PinnedSnapshotError:
            raise
        except Exception:
            raise D6PinnedSnapshotError("D6 pinned snapshot is invalid") from None

    def _resolve_root(self) -> Path:
        root = self._root_run_directory
        if _is_symlink_or_junction(root):
            raise D6PinnedSnapshotError("D6 root run path is unsafe")
        try:
            resolved = root.resolve(strict=True)
            if not resolved.is_dir():
                raise D6PinnedSnapshotError("D6 root run directory is unavailable")
            return resolved
        except D6PinnedSnapshotError:
            raise
        except Exception:
            raise D6PinnedSnapshotError("D6 root run directory is unavailable") from None


def _validate_revision(
    revision: StrictDefinitionRevision,
) -> tuple[StrictDefinitionRevision, _RevisionRecord]:
    try:
        if type(revision) is not StrictDefinitionRevision:
            raise D6PinnedSnapshotError("D6 strict revision type is invalid")
        source_bytes = revision.source_yaml.encode("utf-8", errors="strict")
        contract_text = revision.contract_json_canonical
        if (
            type(contract_text) is not str
            or not source_bytes
            or len(source_bytes) > _MAX_WORKFLOW_BYTES
            or not contract_text
        ):
            raise D6PinnedSnapshotError("D6 strict revision content is invalid")
        contract_bytes = contract_text.encode("utf-8", errors="strict")
        if len(contract_bytes) > MAX_CONTRACT_BYTES:
            raise D6PinnedSnapshotError("D6 strict contract exceeds its limit")
        definition = _parse_workflow_source(source_bytes)
        if hashlib.sha256(source_bytes).hexdigest() != revision.source_sha256:
            raise D6PinnedSnapshotError("D6 strict source digest mismatch")
        canonical_sha256 = hashlib.sha256(
            (canonical_json(definition) + "\n").encode("utf-8")
        ).hexdigest()
        if canonical_sha256 != revision.canonical_sha256:
            raise D6PinnedSnapshotError("D6 strict canonical digest mismatch")
        raw_contract = parse_strict_json(contract_bytes)
        if (
            type(raw_contract) is not dict
            or canonical_json(raw_contract).encode("utf-8") != contract_bytes
        ):
            raise D6PinnedSnapshotError("D6 strict contract is not canonical")
        contract = compile_contract(raw_contract)
        if type(revision.contract) is not CompiledContract or contract != revision.contract:
            raise D6PinnedSnapshotError("D6 compiled contract mismatch")
        contract_sha256, binding_digest = _contract_binding(
            revision.definition_id,
            revision.revision,
            revision.source_sha256,
            canonical_sha256,
            revision.max_live_codex_jobs,
            contract,
        )
        if (
            contract_sha256 != revision.contract_sha256
            or binding_digest != revision.binding_digest
            or contract.contract_sha256 != revision.contract.contract_sha256
            or type(revision.definition) is not dict
            or canonical_json(revision.definition) != canonical_json(definition)
        ):
            raise D6PinnedSnapshotError("D6 strict revision binding mismatch")
        detached = _build_revision(
            revision.definition_id,
            revision.revision,
            revision.source_yaml,
            revision.source_sha256,
            canonical_sha256,
            revision.max_live_codex_jobs,
            revision.created_at,
            definition,
            contract,
            contract_sha256,
            binding_digest,
        )
        return detached, _record_from_revision(detached)
    except D6PinnedSnapshotError:
        raise
    except Exception:
        raise D6PinnedSnapshotError("D6 strict revision is invalid") from None


def _revision_from_payload(
    *,
    definition_id: str,
    revision: int,
    source_text: str,
    contract_text: str,
    source_sha256: str,
    canonical_sha256: str,
    max_live_codex_jobs: int,
    created_at: str,
) -> StrictDefinitionRevision:
    source_bytes = source_text.encode("utf-8", errors="strict")
    contract_bytes = contract_text.encode("utf-8", errors="strict")
    if hashlib.sha256(source_bytes).hexdigest() != source_sha256:
        raise D6PinnedSnapshotError("D6 pinned source digest mismatch")
    definition = _parse_workflow_source(source_bytes)
    actual_canonical_sha256 = hashlib.sha256(
        (canonical_json(definition) + "\n").encode("utf-8")
    ).hexdigest()
    if actual_canonical_sha256 != canonical_sha256:
        raise D6PinnedSnapshotError("D6 pinned canonical digest mismatch")
    raw_contract = parse_strict_json(contract_bytes)
    if type(raw_contract) is not dict or canonical_json(raw_contract) != contract_text:
        raise D6PinnedSnapshotError("D6 pinned contract is not canonical")
    contract = compile_contract(raw_contract)
    contract_sha256, binding_digest = _contract_binding(
        definition_id,
        revision,
        source_sha256,
        canonical_sha256,
        max_live_codex_jobs,
        contract,
    )
    return _build_revision(
        definition_id,
        revision,
        source_text,
        source_sha256,
        canonical_sha256,
        max_live_codex_jobs,
        created_at,
        definition,
        contract,
        contract_sha256,
        binding_digest,
    )


def _build_revision(
    definition_id: str,
    revision: int,
    source_yaml: str,
    source_sha256: str,
    canonical_sha256: str,
    max_live_codex_jobs: int,
    created_at: str,
    definition: dict[str, Any],
    contract: CompiledContract,
    contract_sha256: str,
    binding_digest: str,
) -> StrictDefinitionRevision:
    etag = _strict_etag(
        definition_id,
        revision,
        source_sha256,
        canonical_sha256,
        max_live_codex_jobs,
        contract_sha256,
        binding_digest,
    )
    return StrictDefinitionRevision(
        definition_id=definition_id,
        revision=revision,
        source_yaml=source_yaml,
        source_sha256=source_sha256,
        canonical_sha256=canonical_sha256,
        max_live_codex_jobs=max_live_codex_jobs,
        created_at=created_at,
        etag=etag,
        definition=definition,
        contract=contract,
        contract_json_canonical=contract.contract_json_canonical,
        contract_sha256=contract_sha256,
        binding_digest=binding_digest,
    )


def _validate_revision_timestamp(value: object) -> None:
    if type(value) is not str:
        raise D6PinnedSnapshotError("D6 revision timestamp is invalid")
    if _is_canonical_utc_timestamp(value):
        return
    try:
        _parse_manifest_timestamp(value)
    except StrictWorkflowSnapshotError:
        raise D6PinnedSnapshotError("D6 revision timestamp is invalid") from None


def _record_from_revision(revision: StrictDefinitionRevision) -> _RevisionRecord:
    contract = revision.contract
    if type(contract) is not CompiledContract or revision.contract_json_canonical is None:
        raise D6PinnedSnapshotError("D6 strict contract is missing")
    return _RevisionRecord(
        definition_id=revision.definition_id,
        revision=revision.revision,
        source_yaml=revision.source_yaml,
        source_sha256=revision.source_sha256,
        canonical_sha256=revision.canonical_sha256,
        max_live_codex_jobs=revision.max_live_codex_jobs,
        created_at=revision.created_at,
        contract_json_canonical=revision.contract_json_canonical,
        contract_sha256=revision.contract_sha256 or "",
        binding_digest=revision.binding_digest or "",
    )


def _revision_from_record(record: _RevisionRecord) -> StrictDefinitionRevision:
    return _revision_from_payload(
        definition_id=record.definition_id,
        revision=record.revision,
        source_text=record.source_yaml,
        contract_text=record.contract_json_canonical,
        source_sha256=record.source_sha256,
        canonical_sha256=record.canonical_sha256,
        max_live_codex_jobs=record.max_live_codex_jobs,
        created_at=record.created_at,
    )


def _list_tree(directory: Path, *, max_entries: int) -> tuple[set[str], set[str]]:
    files: set[str] = set()
    directories: set[str] = set()
    root = directory.resolve(strict=True)

    pending = [(root, "")]
    while pending:
        current, relative = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                path = Path(entry.path)
                child_relative = f"{relative}/{entry.name}" if relative else entry.name
                if _is_symlink_or_junction(path) or entry.is_symlink():
                    raise D6PinnedSnapshotError("D6 pinned snapshot contains a reparse path")
                if entry.is_dir(follow_symlinks=False):
                    directories.add(child_relative)
                    pending.append((path, child_relative))
                elif entry.is_file(follow_symlinks=False):
                    files.add(child_relative)
                else:
                    raise D6PinnedSnapshotError("D6 pinned snapshot contains a non-file entry")
                if len(files) + len(directories) > max_entries:
                    raise D6PinnedSnapshotError("D6 pinned snapshot contains an oversized tree")

    if _is_symlink_or_junction(directory):
        raise D6PinnedSnapshotError("D6 pinned snapshot path is unsafe")
    return files, directories


def _read_regular_file(path: Path, max_bytes: int) -> bytes:
    if _is_symlink_or_junction(path) or not path.is_file():
        raise D6PinnedSnapshotError("D6 pinned snapshot file is missing or unsafe")
    try:
        size = path.stat().st_size
        if size <= 0 or size > max_bytes:
            raise D6PinnedSnapshotError("D6 pinned snapshot file exceeds its size limit")
        root = path.parent.resolve(strict=True)
        resolved = path.resolve(strict=True)
        if resolved.parent != root:
            raise D6PinnedSnapshotError("D6 pinned snapshot file escaped its directory")
        payload = path.read_bytes()
    except D6PinnedSnapshotError:
        raise
    except Exception:
        raise D6PinnedSnapshotError("D6 pinned snapshot file is unavailable") from None
    if not payload or len(payload) > max_bytes:
        raise D6PinnedSnapshotError("D6 pinned snapshot file exceeds its size limit")
    return payload


__all__ = [
    "D6PinnedRevisionSnapshot",
    "D6PinnedSnapshotError",
    "D6VerifiedPinnedSnapshotV1",
]
