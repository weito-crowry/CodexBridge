# D6-I3-B: Durable variables and private tree projection

## Status and scope

I3-B extends the isolated I3-A native DBOS root/child executor with the existing
D1 durable variable runtime and a private, read-only projection for one verified
D6 execution tree. The implementation is limited to non-D5 strict pure
definitions using `codexbridge-variable` and `codexbridge-workflow` calls. D5,
Agents, legacy/mock jobs, public save/admission/service/worker integration,
global request migration, settings, and production enablement remain out of
scope. The D6 formal design remains **DRAFT**.

The work is stacked on I3-A commit
`d4d7d2ef68e54eb7ebd58cd20fffa04f5089d9be`; I0–I3-B have not been merged to
`dev` as part of this phase. All DBOS and variable-store evidence below comes
from temporary isolated state on Windows with the repository's Python 3.14
environment and DBOS 3.4.0. No operational Bridge, state, Agent, or provider was
used.

## Durable root and child variables

- `open_d6_root_variable_runtime` verifies the pinned root revision, v3
  manifest/graph identity, normalized input digest, and fixed variable-store
  metadata, then opens the pre-created root `variables.sqlite`. It verifies the
  complete store read-only and does not initialize a missing database. The
  isolated fixture setup is responsible for explicit new-only initialization.
- Root and child scopes use `D6WorkflowVariableRuntimeAdapter`, which delegates
  variable projection, preparation, serialization/restoration, application,
  and historical verification to the existing D1 runtime. The D6 checkpoint
  identity binds the root or child execution/workflow, pinned definition and
  contract, normalized input, root request/graph, and (for children) invocation
  and binding digests. The existing v2 adapter identity and physical store
  format are unchanged.
- D6-only DBOS steps persist phase projection, prepared mutation payload, and
  mutation result envelopes. A prepared payload is tied to the evaluated
  argument digest, task pointer, iteration vector, and execution key. On replay,
  the saved payload is restored; the D1 historical verifier checks the
  persisted mutation result against the checkpoint rather than substituting
  the latest variable value.
- The existing Interpreter still evaluates variable calls and applies D1
  input/output and scope rules. Root, child, and grandchild have separate
  variable databases and local frames. A child receives only its explicitly
  normalized call input and returns its contract-validated JSON value.
- After a DBOS receipt step returns, including a cached replay result, the
  executor freshly reads the immutable child receipt and compares it to the
  validated result. Before the root returns successfully it verifies that each
  issued child has DBOS membership, successful start/join evidence, a valid
  result envelope, and the matching verified receipt.

## Read-only tree projection

`project_d6_tree_status` is a private projection function. It accepts an
explicit observation of the physical root worker; it does not query a manager,
start work, write a ledger, or modify DBOS state. It reads all prepared child
bindings and receipts in one ledger read transaction, then reads the DBOS
workflow and operation rows from the run-local database using SQLite
read-only/query-only mode. These are separate databases and therefore not one
atomic cross-database snapshot.

The projection checks the root and every child workflow ID, workflow name,
parent relation, ledger graph membership, and DBOS native start/join operation
link. Unknown workflows or operation owners, missing parents, duplicate links,
missing/changed receipts, and unexplained child rows project to
`needs_reconciliation`; a result is never inferred from DBOS `SUCCESS` alone.
Prepared-only work projects as `starting` only when the supplied observation
confirms an owned live root worker. An active DBOS root projects as `running`
only with that same observation; an absent/stopped worker with incomplete
evidence remains uncertain. A terminal root may be reread once if child ledger
publication is not visible yet; unresolved evidence is not reported as success.

DBOS 3.4.0 stores the child workflow's portable result in `workflow_output`.
`DBOS.getResult` operation output uses the `py_pickle` serializer. The read-only
projector does not unpickle that opaque payload: it verifies the portable child
result envelope, its pinned output contract, and the ledger receipt instead.
The root's portable result is decoded only after the root and complete child
tree satisfy the success checks.

This projection is not connected to existing public GET/list/result APIs or the
service worker. The worker observation is test-injected, so this phase does not
demonstrate production process-liveness acquisition or eliminate the timing
difference between the DBOS and ledger reads.

## Isolated execution evidence

The native DBOS fixture executes a variable-bearing root, child, and
grandchild. Two root loop iterations each invoke two distinct child call
pointers, and each direct child invokes one grandchild. This yields four direct
children plus four grandchildren. The result is
`{"accepted":true,"seen":4}`. The isolated DBOS database contains nine workflow
rows (root plus eight children), eight distinct prepared child bindings and
receipts, and sixteen native child start/join references. Root mutations end
with `count=4`, `items=["alpha","alpha","beta","beta"]`, and eleven mutation
rows. Each child has an independent `variables.sqlite`, `count=1`, its own input
item in `items`, and five mutation rows. The same values, row counts, child IDs,
operation links, and receipts remain after recovery.

For the tested crash point, a dedicated temporary worker exited with code 86
after all eight children had succeeded and their receipts were durable, but
before the root returned its result to DBOS. A second process recovered the
same root ID. The same nine DBOS rows became `SUCCESS`; no child ID, start/join
link, receipt, or variable mutation changed. This demonstrates replay at this
specific point, not a general exactly-once guarantee or coverage of every crash
window.

Projection fixtures cover complete success, prepared-only and active pending
states with live/stopped root observations, missing/tampered receipts, unknown
workflow rows, wrong/missing parent links, duplicate start references, and
historical variable mutation tampering. The DBOS and child-ledger file hashes
remain unchanged across projection reads. A missing root variable store is
rejected without creating it.

## Verification

Focused D6 command:

```powershell
uv run --no-sync pytest -q tests/test_workflow_d6_i0_native_child_recovery.py tests/test_workflow_d6_i1a_child_graph.py tests/test_workflow_d6_i1b_child_binding.py tests/test_workflow_d6_i2_child_snapshot.py tests/test_workflow_d6_i3a_native_child_execution.py tests/test_workflow_d6_i3b_tree_projection.py
```

Result: **72 passed, 2 skipped in 196.57s**. The skips are Windows symlink
creation limitations in existing path-hardening cases.

Related D1 durable variable/reader and D5 scoped variable/loop regression
command:

```powershell
uv run --no-sync pytest -q tests/test_workflow_d1_i0_baseline.py tests/test_workflow_d1_i4b_variable_logic.py tests/test_workflow_d1_i4b_frames.py tests/test_workflow_d1_i4c_mutations.py tests/test_workflow_d1_i5a_manifest.py tests/test_workflow_d1_i5b2_reader_gate.py tests/test_workflow_d1_i5b3_worker_reader_gate.py tests/test_workflow_d1_i5b4a_verified_readers.py tests/test_workflow_d1_i5b4b_verified_projection.py tests/test_workflow_d1_i5b4c_reserved_readers.py tests/test_workflow_d1_i7a_variable_call_validation.py tests/test_workflow_d1_i7b_variable_runtime.py tests/test_workflow_d1_i7c1_durable_execution.py tests/test_workflow_d1_i7c2_isolated_runtime.py tests/test_workflow_d1_i8a_integration.py tests/test_workflow_d5_i3a_scoped_variables.py tests/test_workflow_d5_i3b_durable_loop_execution.py
```

Result: **399 passed, 3 skipped in 228.53s**. The skips are existing Windows
symlink creation limitations. Full `pytest`, D5-I5's long recipe, real Agents,
operational state, and the production service status path were not run.

## Remaining for I4 and I5

I4 still owns additional crash windows, recovery/reconciliation, cleanup, and
capacity/lifecycle integration. I5 owns D5/Agent support, production root
reservation and versioned request storage, worker entry/status publication,
and public service integration. D6 remains unavailable to production callers
in this I3-B slice.
