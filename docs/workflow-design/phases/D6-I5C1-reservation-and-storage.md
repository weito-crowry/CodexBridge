# D6-I5-C1 保存定義・requests v2 migration・v3 root reservation

**Status:** D6 detailed design remains DRAFT. I5-C1 implements private product-code storage and reservation paths; C2 public worker/admission/status integration is not enabled.

## Scope and base

- Base: I5-B `6854738b3488dafdfeebf39da919f84d12428545` (stacked phases I0–I5-B; not merged).
- This slice adds exact-revision D6 definition storage, an explicit `requests.sqlite` v1-to-v2 migration, and a private v3 root reservation coordinator.
- The default definition/API paths, startup schema, public start route, worker dispatch, DBOS execution, and existing operational state remain unchanged. All validation used isolated temporary state. No real Agent or DBOS workflow was dispatched.

## Saved definitions

`StrictWorkflowDefinitionStore.create_d6`, `update_d6`, and `get_d6_exact` are private opt-in entry points. They reuse the existing definitions database schema v2, strict source/contract hashes, ETags, immutable revision sequence, mutation transaction, and exact revision reads. D6 create/update require a strict compiled contract and a resolver for explicitly pinned target revisions. Candidate identity is fixed before the graph is compiled; missing targets, cycles, invalid task scope, and forbidden mixed job calls fail before mutation. Updates preserve earlier revisions.

The ordinary `create`, `update`, and `get` paths do not enable D6 calls. The existing definitions DDL is unchanged. The legacy repository surface does not reinterpret a D6 caller; valid D6 callers are hidden from its list results while unrelated legacy definitions remain listable. A child-free D1–D5 revision continues through the established path.

## Requests database v2

The v1-to-v2 migration is explicit: `StrictWorkflowRequestStore.migrate_v1_to_v2(backup_path=...)`. It verifies the exact v1 schema and row identity, creates a new non-overwriting online backup, then performs the table replacement and `user_version=2` update under `BEGIN IMMEDIATE`. It verifies schema, foreign keys, integrity, and all prior request/source/binding values before commit; fault injection tests confirm rollback and backup preservation. There is no startup auto-migration. New-database initialization defaults to v1; v2 initialization requires `schema_version=2` explicitly. v0-to-v1 behavior remains separate.

In v2, `workflow_request_contract_bindings` accepts format 2 or 3. Format 2 requires `graph_sha256 IS NULL`; format 3 requires a 64-character lowercase graph digest. All other tables and legacy rows retain their existing schema and meaning. `StrictWorkflowRequestInput` and `StrictWorkflowRequestReservation` append optional `graph_sha256`, preserving earlier positional arguments. Version-specific validation rejects v3 on a v1 database and unknown database versions. The low-level store can read/update format-2 reservations in a v2 database and can reserve/read format 3. The existing public reader remains v1-only and rejects a v2 database until C2 integrates version dispatch.

The v1-to-v2 migration copies existing format-2 bindings with a null graph digest. Request IDs, run/workflow IDs, digests, state, timestamps, source rows, and ordering are compared with the verified backup. Reusing a client request ID with a changed graph digest conflicts; exact replay returns the prior reservation.

## Private D6 root reservation

`WorkflowService._reserve_d6_root` is a private entry point guarded by the existing strict-runtime enablement. It fetches the exact saved revision, reuses `_prepare_strict_saved_run` for input and workspace checks, and invokes `D6RootReservationCoordinator.reserve_prepared_root`. This method is not called by `start_saved_workflow` or another public route.

The coordinator requires an initialized requests v2 database. It recompiles the graph from exact stored revisions, normalizes and rechecks input, computes the v3 request digest, creates a new run directory, and materializes:

- `manifest.json` in canonical root-manifest v3 format;
- `child-workflow-graph.json`, `input.json`, and the exact reachable pinned revisions under `pinned-revisions/<definition-id>/<revision>/`;
- a root `variables.sqlite` using the existing physical store schema/version and D6 identity;
- a root-local `child-invocations.sqlite` v2 ledger;
- `agent-authority.json` only when the graph requires Agent authority, and a root `agent_invocations.sqlite` only when the root revision itself has Agent calls.

The request/source/binding rows are reserved through the existing request store transaction. `verify_reserved_d6` then performs a fresh read-only verification of the format-3 reservation, v3 manifest/anchor, pinned graph/revisions/input, variable store, child-ledger root binding, and any Agent authority artifact/ledger. Authority is derived from trusted roots, port, and flags supplied by the service; the artifact is not itself an authorization source. Before reservation, cleanup is limited to the coordinator's newly allocated run directory. After reservation, a verification failure retains the row and run evidence and reports reconciliation; it does not delete or rewrite request state. Replay checks the same client request identity and returns the existing verified root without creating another run.

No DBOS database, worker entry, worker process, provider instance, or Agent dispatch is created by C1. A private storage reservation is not yet an executable public Workflow.

## C2 integration points and remaining work

- `strict_reader_gate.classify_readonly` currently accepts the legacy v0 and strict request schema v1/manifest v2 only; it rejects database user_version 2 and manifest v3. C2 must add explicit version-2/v3 binding verification while preserving v1 behavior and rejection of unknown formats.
- `service._strict_binding_claim` and `_strict_request_candidate` currently accept request DB user_version 0/1 only. `service._inspect_strict_reserved_run` is the existing strict-v2 projection path. The normal `start_saved_workflow` / `_admit_strict_saved_run` flow and `WorkflowWorkerManager.start_worker` remain D1–D5; the manager validates manifest format 2. C2 must add a distinct verified D6 root path rather than passing v3 through the v2 reader.
- `service._initialize_write_connection` retains the legacy v0 initialization behavior. `StrictWorkflowRequestStore.initialize_new_database` defaults to v1, and the new migration is operator-invoked only. C2 must define the explicit backup/migration/activation sequence and ensure an older runtime does not open a v2 database as v1.
- D6 tree status projection from I3-B/I4 is still private and not wired to the public service result/list path. C2 must preserve the limited fresh-read/pending rules and project root/child DBOS evidence without fabricating child worker entries.
- `list_d6_owned_agent_handles_v1` currently calls `_verify_scope_records` with `allow_active=False`; active or uncertain records can prevent inventory of otherwise valid accepted handles. C2 must distinguish verified ownership from terminal-success validation, without retrying `MAYBE_SENT` dispatches or touching unowned handles.
- `_verify_scope_records` rejects a non-empty iteration vector for non-D5 Agent nodes, while a non-D5 D6 caller can have an ordinary `for` loop. C2 must compare this evidence rule with the actual D6 runtime vector semantics and adjust only the required D6 projection/ownership path; D2/D5 semantics remain unchanged.
- Worker startup/manager ownership, root-wide capacity and workspace admission, Agent cleanup, and trusted runtime configuration checks are C2 work. C1 performs no production admission or worker start.

## Verification

Final focused run:

```powershell
uv run pytest -q tests/test_workflow_d1_i3b_request_storage.py tests/test_workflow_d1_i6a_definition_repository_http.py tests/test_workflow_d1_i5b1_service_gate.py tests/test_workflow_d1_i5b2_reader_gate.py tests/test_workflow_d1_i5b3_worker_reader_gate.py tests/test_workflow_d1_i5b4c_reserved_readers.py tests/test_workflow_d6_i1a_child_graph.py tests/test_workflow_d6_i1b_child_binding.py tests/test_workflow_d6_i2_child_snapshot.py tests/test_workflow_d6_i5c1_reservation_storage.py
```

Result: **292 passed, 3 skipped**. Skips are Windows symlink-creation limitations. The separate module-size suite reports **24 passed**. The first combined run exposed that pinned-definition timestamps have two existing canonical UTC encodings: definitions use `+00:00`, while established isolated fixtures use the strict manifest `Z` form. The snapshot reader now validates either existing canonical form; arbitrary timestamps remain rejected. The final combined run passed both forms.

`tests/test_workflow_d6_i3a_native_child_execution.py`, full pytest, real Agent, DBOS dispatch, production migration, and operational state were not run in C1. The I3-A suite would dispatch DBOS workflows, which is outside this storage-only slice.

Static checks: Ruff check and format check passed on the eight changed Python files; `uv run mypy src` passed (179 files); `uv run python -m compileall -q src tests scripts` passed; `git diff --check` passed. The module-size suite passed (24 tests).
