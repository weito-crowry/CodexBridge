# D6-I5-B: Agent integration with native child workflows

## Status and scope

I5-B connects the existing D2/D5 Agent request, provider, executor, and ledger
mechanisms to the private D6 native root/child executor. The exercised scope is
an isolated DBOS 3.4.0 run with a fake `ProviderProtocol`; it does not use a real
Agent or operational Workflow state. The formal D6 design remains **DRAFT**.

This phase leaves public save/admission, production manager/worker/reader,
global request-ledger migration, runtime flags, and operational authorization
unconnected. I5-C owns those integrations. Legacy Codex jobs and mock jobs
remain rejected in a D6 call graph. No public API or OWS schema changed.

## Root authority and pinned Agent revisions

An Agent-bearing graph requires an explicit private `D6AgentAuthorityV1`
argument. Its canonical JSON binds the root run/workflow IDs, v3 root request
digest, graph digest, canonical workspace, sorted allowed roots, and Bridge
port. Verification checks these values against the verified root manifest and
graph, fixes the provider/target context to `codex`/`default`, and checks the
`max_live_codex_jobs=1` sentinel on every Agent-bearing pinned revision. Child
calls receive the same root authority; child wire fields cannot replace the
workspace, provider, target, or port. The tests inject this value explicitly,
so they do not establish production authorization or settings integration.

Each Agent-bearing root or child execution gets its own existing
`AgentInvocationLedger`. Its nine binding fields are derived from that exact
execution's run/workflow identity, pinned definition ID/revision/source hash,
contract hash, definition binding digest, normalized-input digest, and request
digest. The root uses the v3 root request digest. A child uses the
domain-separated `codexbridge-d6-child-agent-request-v1` digest over:

- root request digest and graph digest;
- child execution/workflow IDs and invocation/binding digests;
- pinned child definition ID/revision, source hash, contract hash, definition
  binding digest, and normalized-input digest.

It does not include prompt text or evaluated input values directly; the pinned
revision and normalized-input digest already bind those semantics. The fixed
golden test vector evaluates to
`93b1ccb738a88e2edb3b4791a1b7b45456e8c85e3fdc92d46bea072f1b88126b`.

The runtime reuses `ProviderProtocol`, `ProviderRegistry`, `AgentRequest`,
`AgentInvocationLedger`, and `AgentInvocationExecutor`. Agent request
preparation is a DBOS step bound to execution identity, task pointer, full
iteration vector, task spec, input/variable digests, and the D5 plan digest
where applicable. The saved prepared request is replayed; an uncertain
`MAYBE_SENT` dispatch is not automatically sent again. No provider object or
closure is serialized into DBOS arguments.

For D5 Agent tasks, the existing durable D5 action checkpoint and scoped
expression rewrite remain in use. D6 routes that checkpoint action to its
private Agent handler. Existing D2 strict runs without a D6 handler continue
through their existing durable task provider. This preserves the D2 Agent
execution path and the D5 checkpoint path.

## Scope ledgers, projection, and ownership

Agent-bearing child snapshots may contain the child-local
`agent_invocations.sqlite` file and its SQLite sidecars. Pure child snapshots
still reject that file. Reopening an existing Agent ledger verifies its exact
execution binding; partial or mismatched ledgers are not reset or adopted.

The read-only D6 tree projection verifies each Agent-bearing root/child ledger
against its pinned revision, task pointer, iteration vector, request, target
context, and dispatch/result evidence. A live worker may project a genuinely
active `PREPARED` request, an accepted `wait=true` invocation currently being
observed, or an active read-only observation as `running`. `MAYBE_SENT`,
`UNKNOWN`, altered identity, or incomplete terminal evidence remains
`needs_reconciliation`; DBOS `SUCCESS` alone does not make it successful.

The root-wide ownership inventory reads only verified ledgers in the pinned
tree. It returns each owned handle with its execution and invocation identity,
rejects duplicate handle ownership across scopes, and does not include
unowned handles. It does not interrupt, observe, shut down, or otherwise act on
those handles. Existing D2 behavior for explicit read-only handle operations
remains unchanged; the D2 regression suite continues to verify that a foreign
handle is not adopted as owned.

## Isolated execution evidence

The fixtures use Windows-native Python 3.14, DBOS 3.4.0, temporary run-local
SQLite databases, and an injected fake provider. The fake provider persists
dispatch attempts, request IDs, handles, prompts, and observations in its own
temporary database.

- A non-D5 root calls an Agent-bearing child and pure grandchild. Three DBOS
  workflow rows succeeded, two child bindings were recorded, and the root and
  child Agent ledgers each contain one accepted invocation. The fake provider
  recorded two dispatches and two observations. The final result was
  `{"accepted":true,"seen":1}`; tree projection returned `succeeded` and the
  ownership inventory contained the two scoped handles.
- A D5 root loop invokes the same pinned child in two iterations. Both the root
  and child revisions contain D5 Agent tasks; the child also invokes a pure
  grandchild. Five DBOS rows succeeded and four child bindings were recorded.
  Root Agent vectors were `[0]` and `[1]`; each child Agent ran at `[1]` in its
  own scope. The fake provider recorded four dispatches and four observations,
  and the result was `{"accepted":true,"seen":2}`. Projection succeeded and
  ownership inventory returned four scoped handles.
- A recovery fixture exits the dedicated worker after the second Agent
  dispatch receipt but before its DBOS dispatch checkpoint. A new process
  recovers the same root/child IDs and Agent invocation/request IDs. The fake
  provider recorded one dispatch attempt for each of the two invocations, with
  two observations total; the recovered tree succeeded. This proves this
  tested recovery point only, not exactly-once behavior for every crash window.
- An uncertain dispatch records one fake dispatch attempt, `MAYBE_SENT`, and an
  `UNKNOWN` result. Recovery does not post again or observe it. The root DBOS
  workflow fails and projection returns `needs_reconciliation` with no result.
- Missing authority is rejected before child dispatch or Agent ledger
  initialization. Authority tests reject added provider/target fields and a
  workspace override. A live preflight and an accepted `wait=true` poll each
  project as `running` while the dedicated fake worker is held at a
  deterministic barrier.

## Verification

- D6 I0-I4 cross-phase suites: **101 passed, 2 skipped** in 864.71s. The two
  skips require Windows symlink creation. After the D2 fallback correction,
  the focused final D6 Agent/validator set passed **10 tests**.
- D2 Agent contract/ledger/executor/runtime/admission and D5 loop/Agent suites:
  **365 passed** in 293.11s.
- D1 variable and reader suites: **248 passed, 3 skipped** in 63.54s. The
  skips require Windows symlink privileges.
- Python module-size tests: **24 passed**.

The first D2/D5 run exposed a compatibility regression where the new D6
Interpreter hook intercepted D2 Agent tasks without a D6 handler. The handler
is now used only when explicitly injected; otherwise execution falls through
to the existing D2 durable task provider. The same run also showed stale
manager-process test doubles lacked the `returncode` property read by the
already integrated manager; the test doubles now model that existing process
interface. The complete D2/D5 selection passed on rerun.

The full repository pytest suite, real Agent execution, production
authorization, public save/admission/worker integration, and operational state
were not exercised in I5-B.

## I5-C handoff

I5-C must connect the private verified authority and root/child ledger
initialization to production reservation and worker setup; carry the explicit
strict-Agent opt-in, allowed roots, fixed provider/target context, and Bridge
port through existing authorization; include verified root-tree handles in
manager cleanup without treating child scopes as separate workers; and extend
production reader/status evidence only through the versioned D6 binding. This
phase made no production settings, schema, worker, or admission changes.
