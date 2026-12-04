# D6-I3-A: Native DBOS child execution

## Status and scope

I3-A implements and isolates a native DBOS root/child execution path over the
I1-A graph, I1-B bindings/ledger, and I2 pinned snapshots and child preparation.
The exercise used the installed DBOS 3.4.0 package, Windows, Python 3.14, and a
temporary run-local SQLite database. It did not connect D6 to public save,
admission, service/worker readers, global request storage, settings, or an
operational Bridge. No Agent, legacy job, D5 caller, variable mutation, or
strict `cbvars` expression was dispatched.

Implementation base: I2 commit
`49fe52ef48a8112cdee20f90529c067e02caef03` (stacked work; D6-I0 through I2
were not merged to `dev` for this phase).

The D6 formal design remains **DRAFT**. The durable variable hooks and
root/child public status projection remain for I3-B; D5/Agent integration,
recovery across other crash windows, cleanup, and production reservation remain
later work.

## Execution path

- `D6PinnedRevisionSnapshot.reopen_from_binding` reconstructs the strict
  manifest and reservation anchor from canonical DBOS arguments, reads only
  the pinned snapshot files, recompiles the graph, and verifies the root
  context. It does not resolve a latest revision or consult the definition
  store.
- `execute_d6_native_root_workflow` and
  `execute_d6_native_child_workflow` are private `@DBOS.workflow` entrypoints.
  Both verify their DBOS workflow identity, pinned graph, root-local child
  ledger, child binding, and DBOS parent relation before running an
  `Interpreter` instance.
- The interpreter receives explicit private hooks only from this executor.
  Default validation still rejects `codexbridge-workflow`. Pure `do`, `set`,
  `for`, and `switch` actions use identity-bound DBOS steps. A child call uses a
  durable preparation step to evaluate the pinned call input and persist the
  prepared binding/input, then starts the child with `SetWorkflowID` and
  `DBOS.start_workflow` from the parent workflow body and waits with
  `get_result`.
- The child verifies the prepared input and its native DBOS parent before
  interpreting its exact pinned revision. Its output is validated against the
  child contract and returned in a binding-bearing envelope. The parent checks
  the envelope and DBOS `SUCCESS` row, then records an I2 verified receipt in a
  durable step before exposing a detached JSON value to the next parent task.

The executor checks the graph's local capabilities before running: each node
must have a strict contract, contain only `codexbridge-workflow` calls, have no
D5 loop plan, and not use strict `cbvars`. This is an I3-A slice boundary, not a
change to the eventual D6 capability contract. Graph/snapshot checks occur at
workflow entry and at child preparation/receipt boundaries; they are not added
to every ordinary task checkpoint.

## Isolated DBOS evidence

Command:

```powershell
uv run pytest -q tests/test_workflow_d6_i3a_native_child_execution.py
```

Result: **7 passed in 71.56s**. The fixture stored three strict revisions
(root, child, grandchild), a canonical graph and v3 root binding, the I2 pinned
snapshot, and a root-local invocation ledger. The root loop visited two input
items. At each item it called the same child revision through two distinct
static pointers; each child called the grandchild. The subsequent root task
used the child outputs. The final result was `{"accepted": true, "seen": 2}`.

The resulting DBOS database contained nine workflow rows (one root and eight
child workflows), all with the expected parent relation after recovery. The
ledger held eight distinct child bindings and eight verified receipts. The
DBOS `operation_outputs` query returned 16 child workflow references across
native start/join operations. Every child had its own `variables.sqlite`.

The recovery case stopped only its dedicated temporary worker with exit code
86 after all child workflows had succeeded and receipts had been recorded, but
before the root workflow result was returned to DBOS. Before restart, the root
row was `PENDING` and all eight child rows were `SUCCESS`. A new process
recovered the same root ID: all nine rows became `SUCCESS`, child IDs and
operation outputs were unchanged, the root result matched, and receipt rows
were unchanged. This demonstrates replay for this tested crash point; it is
not an exactly-once guarantee for other crash windows.

Negative cases verified that invalid child input produced no child DBOS row,
operation output, prepared child row, or receipt; invalid descendant output
left the root and affected descendants in `ERROR` with no success receipt;
tampered pinned graph and mismatched root workflow ID failed before child
dispatch; a prepared child started without its recorded native DBOS parent was
rejected; and child result envelopes with altered binding or result digests
were rejected. Existing I1-A/I1-B/I2 tests continue to cover the isolated
wire, binding, ledger, snapshot, and receipt contracts.

## Verification

The focused I0-I2, strict manifest/reader/projection, and D5 loop/durable/
admission regression command was:

```powershell
uv run pytest -q tests/test_workflow_d6_i0_native_child_recovery.py tests/test_workflow_d6_i1a_child_graph.py tests/test_workflow_d6_i1b_child_binding.py tests/test_workflow_d6_i2_child_snapshot.py tests/test_workflow_d1_i1_contract_core.py tests/test_workflow_d1_i5a_manifest.py tests/test_workflow_d1_i5b4a_verified_readers.py tests/test_workflow_d1_i5b4b_verified_projection.py tests/test_workflow_d1_i5b4c_reserved_readers.py tests/test_workflow_d5_i1_structured_loops.py tests/test_workflow_d5_i2_structured_loop_execution.py tests/test_workflow_d5_i3a_scoped_variables.py tests/test_workflow_d5_i3b_durable_loop_execution.py tests/test_workflow_d5_i4b_production_admission.py
```

Result: **342 passed, 4 skipped in 190.95s**. All four skips were existing
Windows symlink-creation/privilege limitations. Full pytest, D5-I5's long real
recipe, real Agents, operational state, and service status projection were not
run in I3-A.
