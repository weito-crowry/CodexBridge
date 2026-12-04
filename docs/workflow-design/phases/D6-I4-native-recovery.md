# D6-I4: Isolated native child recovery and state consistency

## Status and scope

I4 extends the private D6 pure/variable native executor with durable child
input preparation, recovery at three injected DBOS crash points, conservative
temporary-stage cleanup, and read-only status-projection race handling. The
formal D6 design remains **DRAFT**. This work is stacked on I3-B
`1538027e39d63fb12bb15fcaba9f64f911b13433`; it does not connect D6 to
production save/admission/service/worker paths or the global request database.
It does not enable D5, Agent children, legacy jobs, or public status APIs. No
operational Bridge, state root, external Agent, or provider was used.

The tests ran on Windows with Python 3.14 and DBOS 3.4.0, using only temporary
isolated state. The subprocess crash fixture exits with code 86 at an explicit
test seam. The evidence proves replay behavior at those injected points only;
it is not a general exactly-once guarantee for every crash boundary.

## Durable prepared input

The native path now uses the new-only `child-invocations.sqlite` schema v2.
The I1-B v1 schema and binding identity remain unchanged, and a v1 reader
rejects a v2 database rather than interpreting it as v1. A v2 prepared row
stores the canonical normalized input together with the invocation binding,
parent-evaluation digest, and jq-variable digest in one SQLite transaction.
The existing root binding, immutable row, and receipt semantics are retained.
There is no implicit migration or repair.

The DBOS preparation step first looks up the exact parent execution/workflow,
call pointer, and parent iteration vector. When a row exists, it verifies the
pinned callee revision and both parent-context digests, revalidates the saved
input against the pinned child contract, and restores that input without
re-evaluating the call expression. A context, target, or input mismatch fails
the preparation. First-time calls still evaluate the explicit parent mapping
and normalize it using the existing D1 contract rules. The durable preparation
step is separate from the new-only snapshot materialization step, so DBOS
replay can restore the saved input before materializing or starting the child.

Materialization remains new-only. A completed child directory is verified and
reused. A partial final directory is rejected without deletion or repair.
Temporary stage cleanup requires the matching invocation/binding owner marker
and a directory containing only regular files; unrelated and ambiguous stage
directories are preserved. The private child variable runtime also rejects a
reparse point in the `root/children` ancestor path.

## Recovery evidence

All three cases used the real DBOS 3.4.0 executor and a second process to
recover the same root workflow ID and run-local DBOS database.

| Injected stop point | Before recovery | After recovery |
| --- | --- | --- |
| After prepared input transaction, before child materialization/native start | One prepared invocation with normalized input `{"item":"prepared-1","optional":"default"}`; root DBOS row only; no child directory | Same saved input and child identity reused; four child receipts and five DBOS rows (root plus four children); result `{"accepted":true,"seen":1}`. The fixture's child-input evaluation count is four for four distinct direct calls, so the prepared call was not evaluated a second time. |
| Child variable mutation applied while its DBOS step result is not committed | Root and one pending child DBOS row; the child's mutation history contains one applied mutation | Same child ID recovered; five DBOS rows all `SUCCESS`, four receipts, and no duplicate application. The fixture ends with root `count=2`, `items=["alpha","alpha"]`, seven root mutation records, and five child mutation records. |
| Child succeeded and returned before its immutable receipt was recorded | Two prepared invocations, zero receipts, and three DBOS rows with one successful child | Same invocation identities reused; four prepared invocations, four receipts, and five DBOS rows all `SUCCESS`. |

The test subprocesses used `DBOS.launch()` recovery on the same isolated
application/database. No child UUID was regenerated to work around recovery.
These cases do not cover every pending-child, filesystem publication, or
process-shutdown window; those remain bounded by the injected fixtures.

## Projection and path consistency

`project_d6_tree_status` still reads the child ledger and DBOS database
separately. For the exact case where an owned live root is observed and DBOS
contains a native child-start row not present in the first ledger snapshot, it
takes one fresh ledger/DBOS read. A consistent fresh snapshot can project
`running` or `succeeded`; a persistent unknown child remains
`needs_reconciliation`. A live worker does not make arbitrary missing or
malformed evidence acceptable.

An absent DBOS file, or a valid empty SQLite database with `user_version=0` and
no user schema, can project `starting` only with a verified live root worker,
no child bindings or receipts, and an untouched root variable store. A
prepared child or variable history without the root DBOS row is inconsistent.
Malformed databases, schema mismatches, unknown rows, active-child join links,
invalid successful child output, and root identity changes on terminal reread
remain rejected. Root completion also requires the correct root workflow name,
an active DBOS state, and no premature output/error. A failed root with an
active child remains uncertain rather than terminal-successful. The projection
does not unpickle DBOS `getResult` payloads or modify either database.

The worker observation is injected in these isolated tests. Production worker
ownership/liveness acquisition and the cross-database observation interval
remain for I5; no fixed wait or retry loop was added.

## Verification

- The three crash/recovery cases, schema-version behavior, stage ownership,
  and path reparse check passed in the D6 I4 recovery tests.
- The D6 I4 projection tests passed, including one-reread race acceptance,
  persistent mismatch rejection, missing/empty DBOS startup, premature join,
  invalid child output, terminal identity, and failed-root/active-child cases.
- Combined I0-I4 D6 regression run: `88 passed, 2 skipped, 1 failed` in
  718.33 seconds. The only failure was the earlier I3-B expectation that a
  prepared child with no root DBOS row could still be `starting`. I4 explicitly
  rejects that contradictory evidence; the test was renamed and updated to
  expect `needs_reconciliation`, then passed by itself. The complete long D6
  command was not rerun after this expectation-only update.
- D1 variable/reader, D5 loop, and module-size suites: `371 passed, 3 skipped`
  in 148.94 seconds. The skips were Windows symlink-privilege cases.
- Full repository pytest, real Agent/DBOS production integration, D5 I5 recipe,
  and operational-state checks were not run.

## Handoff to I5

I5 must connect the verified graph, v3 root binding, v2 child ledger, snapshot,
native executor, status projection, admission capacity, and physical root
worker lifecycle through the production reservation/reader/manager boundaries.
One root run owns one admission slot, one workspace authority, and one physical
worker; children remain native workflows in the same DBOS database and must
not acquire separate workers or public reservations. D5/Agent child execution,
root-wide capacity, owned shutdown/recovery, and Agent descendant cleanup
remain unimplemented here. Production requests-database migration and its
compatibility gate also remain unimplemented.
