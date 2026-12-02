# D6-I1-B — Versioned root/child binding and private invocation ledger

**Status: DRAFT.** I1-B implements pure binding values and a root-local SQLite ledger for isolated validation. Production definition save/read, request reservation, admission, strict v2 readers/workers, variable and Agent ledgers, and DBOS dispatch do not use these modules. I0 and I1-A remain unchanged. D6 formal design remains DRAFT.

## Scope and module boundary

- `d6_child_bindings.py` defines manifest v3, the graph-bound v3 request digest, an explicit root reservation anchor, deterministic child invocation identity, and immutable child bindings. Creating a verified root context recompiles the supplied I1-A graph from the exact strict root revision and resolver. It rejects a supplied plan that differs from that compilation.
- `d6_child_ledger.py` owns only `root_run_dir/child-invocations.sqlite`, schema `user_version=1`. It is not imported by production admission, reader, or worker paths. It uses the existing strict variable-store path, WAL, read-only connection, and integrity helpers without changing those stores.
- There is no D6 production opt-in, public API, request-store migration, DBOS call, filesystem child materialization, input evaluation/normalization, output-contract validation, capacity reservation, or recovery behavior in I1-B. I2 will connect D1 input/output validation and private child snapshots; I3/I4 will connect native DBOS execution and recovery; I5 will design production reservation, migration, and authorization.

## Root manifest v3 and reservation binding

`D6RootManifestV3` retains every v2 field and meaning. Its exact key set is the existing v2 manifest key set plus:

| Field | Contract |
| --- | --- |
| `run_format_version` | Exact `int` value `3`; booleans are rejected. |
| `graph_sha256` | Lowercase 64-character SHA-256 of the I1-A graph domain object. |
| `graph_filename` | Exact constant `child-workflow-graph.json`; no caller-selected path. |

The v2 parser and serializer are untouched and continue to require version 2 and the exact v2 keys. The v3 codec validates the remaining fields by projecting them to the existing v2 validator, with only the version temporarily set to 2 for that validation. It uses strict UTF-8 JSON, duplicate-key/non-finite rejection, canonical JSON bytes, and the existing 32 KiB manifest bound. The graph file serialization is the I1-A `canonical_json` UTF-8 bytes with **no trailing newline**. The graph digest remains `sha256_json({"domain":"codexbridge-child-workflow-graph-v1","graph":...})`; it is not the hash of those file bytes.

The root node must match the pinned root revision on definition ID/revision, source SHA, canonical SHA, contract version/SHA, definition binding digest, and `max_live_codex_jobs`. The graph must have at least one edge. The root request digest is separate from the definition revision binding digest:

```text
sha256_json({
  "domain": "codexbridge-workflow-request-v3",
  "workflow": <root definition>,
  "workspace_root": ...,
  "max_live_codex_jobs": ...,
  "definition_id": ...,
  "definition_revision": ...,
  "source_sha256": ...,
  "contract_version": ...,
  "contract_sha256": ...,
  "binding_digest": ...,
  "normalized_input_sha256": ...,
  "graph_sha256": ...
})
```

The workflow and other semantic fields match v2; v2 digest behavior is unchanged. A graph change therefore changes the v3 request digest even when the root definition is unchanged.

`D6RootReservationAnchorV1` is an explicit value supplied to isolated verification. It binds the existing reservation identity (client request ID, workflow/run IDs, request digest, pinned definition and contract fields, normalized-input digest, format version, and creation timestamp) plus `graph_sha256`. The pure verifier checks every field shared with the manifest. This fixture value is **not** evidence that the global production request ledger contains a verified reservation.

## Child identity and immutable binding

The identity input is domain separated and contains the verified root reservation and graph, the immediate parent execution/workflow IDs, the I1-A edge pointer, and the parent-local iteration vector. The vector is a JSON array of exact nonnegative integers; booleans are rejected. Root is the parent execution for a direct child; a child’s execution ID is the parent execution for its descendants.

```text
invocation_sha256 = sha256_json({
  "domain": "codexbridge-child-invocation-v1",
  "root_run_id": ...,
  "root_workflow_id": ...,
  "root_request_digest": ...,
  "graph_sha256": ...,
  "parent_execution_id": ...,
  "parent_workflow_id": ...,
  "node_pointer": ...,
  "iteration_vector": [...]
})
child_execution_id = "run-" + invocation_sha256[:32]
child_workflow_id = uuid5(NAMESPACE_URL,
  "urn:codexbridge:d6:child-workflow:" + invocation_sha256)
```

The child ID is derived without input or target as an identity key. Input and target revision are immutable binding content. Reusing the same logical edge/vector with changed normalized-input digest yields the same invocation ID but a different binding digest, which the ledger rejects as a conflict. The pinned graph fixes the target revision; changing that graph also conflicts with the root anchor. Root ID collisions and deterministic-ID collisions against existing ledger rows are rejected.

`ChildInvocationBindingV1` contains version, all three derived child identity values, root run/workflow/request/graph identity, parent execution/workflow/definition revision, pointer and vector, child definition/revision/source/canonical/contract/binding/max-job metadata derived from the graph, and `normalized_input_sha256`. Its checksum is:

```text
binding_sha256 = sha256_json({
  "domain": "codexbridge-child-binding-v1",
  "binding": <all binding fields except binding_sha256>
})
```

The vector is serialized as an array. The constructor and verifier derive child metadata from the graph edge and rederive IDs and hashes; callers do not provide trusted node hashes. Descendant construction also verifies the parent binding against the same root graph. Ledger preparation requires that parent’s already-prepared row.

Golden identity fixture (canonical JSON has sorted keys, compact separators, UTF-8, and no whitespace):

```json
{"domain":"codexbridge-child-invocation-v1","graph_sha256":"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","iteration_vector":[2,7],"node_pointer":"/do/0/child","parent_execution_id":"run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","parent_workflow_id":"11111111-1111-4111-8111-11111111111a","root_request_digest":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","root_run_id":"run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","root_workflow_id":"11111111-1111-4111-8111-11111111111a"}
```

Expected identity SHA-256: `9266124be287b9824afdc46791713b9858408c67e5a66cf4987213e3c04bfc1c`; child execution ID: `run-9266124be287b9824afdc46791713b98`; child workflow UUID: `91f8ae1b-34d7-5021-800a-8b0497cebdaa`.

## Root-local SQLite ledger v1

Initialization is explicit and exclusive: the root directory must exist and be a real directory, the database and its WAL/SHM paths must not already exist or be reparse points, and the SQLite file is created with exclusive mode before schema creation. The file is `child-invocations.sqlite`; it has `user_version=1`, WAL, foreign keys, and a single root anchor. Existing files are never overwritten. Initial creation checks database integrity and foreign keys. Reopen verifies exact schema objects, table columns and user version through a read-only, `query_only` connection, then reads the root anchor and only the selected invocation, its immediate parent, or receipt; it does not migrate, repair, or scan the full history.

| Table | Identity and constraints |
| --- | --- |
| `root_binding` | Singleton key constrained to 1; version 1; unique root run and workflow IDs; root request digest, graph SHA, pinned root definition/revision, definition binding digest, and creation time. Update/delete triggers make it immutable. A copied database fails comparison with the supplied verified root context. |
| `child_invocations` | Invocation SHA primary key; child execution ID, child workflow UUID, and binding SHA unique; parent IDs, pointer, canonical vector JSON, canonical binding JSON, and UTC creation time; unique `(parent_execution_id, node_pointer, iteration_vector_json)`. Update/delete triggers make prepared rows immutable. |
| `child_receipts` | Invocation SHA primary key and `ON DELETE RESTRICT` foreign key to a prepared invocation; binding SHA, canonical result JSON, result SHA, and UTC creation time. Update/delete triggers make receipts immutable. No terminal-state or dispatch enum is introduced. |

Preparation and receipt insertion use `BEGIN IMMEDIATE`. A direct child’s parent identity must match the root. A descendant requires the exact parent binding already present in the same ledger and a graph edge from that pinned parent revision. Indexed columns are checked against canonical binding JSON, binding SHA is recomputed, and the row is revalidated against the graph. Same binding is idempotently read back; a changed binding, unknown parent, orphan, duplicate identity, or cross-root copy conflicts. Checks are limited to the selected row and its immediate parent; full-tree terminal verification belongs to I3/I4.

I1-B exposes a private `_VerifiedChildOutputV1` receipt seam. Its only factory is explicitly test-only; raw values cannot be passed to `record_verified_receipt`. The seam applies strict JSON, existing output byte/depth limits, canonical serialization, and result hashing, but it does not claim D1 output-contract validation. I2 must connect a real verified-output value before any execution result is exposed.

## I5 production request-store migration plan (not implemented here)

I5 must migrate `requests.sqlite` `user_version` from 1 to 2. The `workflow_request_contract_bindings` version check must permit versions 2 and 3; add nullable `graph_sha256`, requiring NULL for v2 rows and a valid non-NULL digest for v3 rows. Preserve every v2 row’s identity, state, digest, and replay meaning. Create the global request, source/binding, and graph digest records in the same reservation transaction. Before rollout, back up and validate the database, gate old runtimes so they cannot misread the new schema, and define rollback/restore validation using the existing migration procedure. Exact SQL shape and runtime compatibility mechanism remain I5 design decisions. Definition revisions continue using the existing definition schema; I2/I5 must add a private exact pinned read/save path and snapshot all reachable source/contract hashes without resolving `latest` during recovery. No migration DDL or production reader behavior changed in I1-B.

## Verification and limits

The isolated fixture covers v3 canonical round-trip and v2 rejection, graph/request digest binding, exact fields and type checks, root/anchor mismatch, graph tampering, stable golden identity, per-parent pointer/vector identity, same logical call with changed input, nested parent bindings, new-only database creation, read-only reopen, cross-root copy rejection, parent-before-child, idempotent receipts, conflicting receipts, output limits, immutable rows, tampered indexed/binding/result hashes, wrong schema/version, and reparse-point handling. I1-A graph/compiler, D1 strict v2, and D5 loop/admission regression suites were included in the combined focused run.

Windows symlink creation may be unavailable to the test process; that case is explicitly skipped and is not reported as a symlink test pass. No DBOS worker or Agent was started. No operational state or existing workflow database was opened. No production save/admission/reader/worker path references these modules.

The combined focused run of I1-B, I1-A, D1 request/binding/manifest/reserved-reader, definition save/API, D5 loop/execution/admission, and module-size suites completed with **375 passed, 5 skipped, 0 failed**. The skips were Windows symlink-creation limitations. The I1-B file contributed **22 passed, 1 skipped**. Full pytest was not run.
