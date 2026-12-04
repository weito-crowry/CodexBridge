# D6-I5-A: D5 structured loops with native child workflows

## Status and scope

I5-A connects the existing D5 structured-loop runtime to the private D6 native
child executor. It covers isolated strict non-Agent workflows using pure tasks,
D1 variable operations, native child calls, and D5 `For`, `While`,
`Repeat-Until`, `Break`, and `Continue` control flow. The formal D6 design stays
**DRAFT**. This work is stacked on I4 and uses temporary DBOS state only.

This slice does not connect D6 to public save/admission, production readers,
worker lifecycle, request-database migration, or runtime flags. Agent nodes,
legacy Codex/mock jobs, and D5 caller dispatch to external providers remain
rejected. No operational Bridge, state root, real Agent, or provider was used.
I5-B covers Agent integration; I5-C covers production reservation, worker,
reader, and migration integration.

## Validation and pinned D5 plans

The private graph compiler now accepts a D5 caller containing a
`codexbridge-workflow` edge while retaining the existing static target ID and
revision. It compiles the D5 validation view and `StructuredLoopPlan`, so call
input jq is checked against the caller's lexical loop scope. For example, the
isolated validation test references the loop-owned `$cbvars` selector and
`$index`; an unavailable scope is rejected. The graph edge pointer and graph
identity format are unchanged. The ordinary validator and save path continue
to reject D6 calls.

At execution, each D6 root or child revision is reopened from the pinned
snapshot and its plan is compiled and compared with the verified runtime
adapter's scope plan. A D5 root and D5 child use their existing plan and frame
semantics. Only the native child-call hook handles
`codexbridge-workflow`; other D5 actions run through the existing durable D5
checkpoint, projection, and mutation hooks. D6 uses an explicit verified
adapter/checkpoint seam with a versioned D6 checkpoint context. It does not
manufacture a v2 manifest or request row. The non-D5 D6 pure-action path and
the existing D1-D5 runtime entrypoints remain unchanged.

The parent evaluates a child mapping in its current D5 lexical scope and
iteration vector. That vector contributes to the child invocation identity;
the child's own loop frame and vector start independently. `Break` and
`Continue` remain local to the D5 plan in the current definition. The fixture
uses a parent `While` loop to call the same pinned child twice: the first
result is `NG`, the second is `OK`, and the parent breaks after `OK`. Each
child runs its own `For` loop, performs scoped mutations, and calls a pure
grandchild. No Agent or legacy job is admitted anywhere in the graph.

## Isolated DBOS execution and recovery evidence

The Windows-native fixture used Python 3.14, DBOS 3.4.0, one temporary
run-local SQLite database, one process at a time, and the actual DBOS
`start_workflow`/`get_result` path. A deterministic fixture exits after the
second durable child receipt and before the parent loop completes. A second
process recovers the same root workflow from the same snapshot and database.

The recovered root returns `{"accepted":true,"seen":2}`. The database has
five terminal-success rows (root, two children, and two grandchildren), four
immutable receipts, and four distinct child workflow operation IDs. The two
root-to-child bindings carry vectors `(0,)` and `(1,)`; each grandchild binding
starts with an empty vector. After recovery the root variables are
`count=2` and `items=["NG","OK"]`, with the parent loop's scoped counter at
2. Each child keeps its own local item and loop scope; the first child's
variable state is unchanged by recovery. The test also checks that before the
crash the root's post-child mutations had not been applied, and that replay
does not duplicate them.

After the recovered run completes, the existing private read-only tree
projection accepts the D5 frame/history and reports `succeeded` with the same
root result. This exercises the I4 projection gate against the D5 evidence
created by the loop run.

This is evidence for the injected recovery boundary in this fixture. It is not
a general exactly-once guarantee for every crash window or a production
recovery claim.

## Verification

- The private D5 graph validation test passed with a visible loop scope and
  rejected both the default public validation path and an unavailable scope.
- The isolated DBOS D5 parent/child/grandchild recovery test passed with the
  result, row, invocation-vector, receipt, and variable assertions above.
- Final D6 I0-I5-A cross-suite: `91 passed, 2 skipped` in `565.14s`. The two
  skips were the existing Windows symlink-creation privilege cases in I1-B
  and I2.
- After the final type and formatting corrections, the D5 graph-scope test,
  D5 native recovery vertical slice, and corrected I4 receipt-boundary test
  passed together: `3 passed` in `55.59s`.
- The D5 recovery vertical slice was rerun after adding the completed-tree
  projection assertion: `1 passed` in `33.54s`.
- The I4 receipt-crash test initially selected the first non-root row ordered
  by workflow UUID, which was the still-pending direct child. The fixture is
  root → child → grandchild; at that injected boundary the grandchild is
  `SUCCESS` while its waiting parent child is `PENDING`. The assertion now
  follows the verified ledger parent/child identities and checks both states.
  The focused test passed, and the final cross-suite above passed with it.
- Focused D5 loop/compiler/runtime and D1 variable/frame/mutation suite:
  `282 passed, 2 skipped` in `127.27s`. Both skips were Windows symlink
  privilege cases in the D1 manifest tests.
- `tests/test_python_module_size.py`: `24 passed`.
- `ruff check src tests`, `ruff format --check src tests`, `mypy src` (177
  source files), and `python -m compileall -q src tests scripts` passed.
- Environment: Windows native, Python `3.14.10`, DBOS `3.4.0`.
- `git diff --check` is recorded after the final documentation update.
- Full repository pytest, the long D5 I5 repair recipe, Agent execution, and
  operational-state testing are outside this slice and were not run.

## Handoff

I5-B must add the authorized Agent path while preserving D5 plan and child
identity semantics. I5-C must connect the private graph, root/child bindings,
snapshots, native executor, and projection to production reservation,
admission, readers, and worker ownership, including the planned request-store
migration. Until those integrations are reviewed and accepted, D6 remains
unavailable through production Workflow save/admission/execution paths.
