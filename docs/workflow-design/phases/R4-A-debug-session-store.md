# R4-A: run-local debug session store

Status: implemented as an isolated persistence and command contract. Runtime
boundary hooks, DBOS communication, worker lifecycle changes, and Console
integration remain later R4 work.

## Store and binding

Each debug-enabled run owns `debug_session.sqlite` beside its other run-local
databases. Schema v1 contains `store_meta`, `run_binding`, `session_state`,
`breakpoints`, `boundary_visits`, and `permission_commands`. Initialization is
create-once; open operations never create, repair, or migrate a missing or
invalid database.

`run_binding` stores and compares the complete canonical
`ExecutionCheckpointRunBinding`: run ID, root workflow ID, execution ID,
definition ID and revision, source SHA-256, contract SHA-256, binding digest,
and normalized input SHA-256. `target_workflow_id` is stored separately. The
caller supplies the target ID after resolving the execution boundary; the
store does not infer a child target from the root workflow ID. A boundary visit
key hashes the canonical `NodeInvocationIdentity` together with the binding
and target IDs.

The store contains structural identity and control metadata only. PRE
checkpoint observations and `execution_checkpoints.sqlite` are not consulted
to decide whether a workflow may pass a boundary.

## State and revision contract

Every effective breakpoint mutation, new visit, permission command, and close
advances the session revision in the same `BEGIN IMMEDIATE` transaction as its
data change. Mutations compare the caller's expected revision and update with
`WHERE revision = ?`. An identical retry is a no-op or returns its existing
record without advancing the revision.

| Session state | Meaning | Next state |
| --- | --- | --- |
| `ACTIVE` | A boundary was observed without a matching breakpoint | `PAUSED` on an enabled breakpoint, otherwise remains `ACTIVE` |
| `PAUSED` | One exact boundary visit is awaiting a command | `PERMIT_RECORDED` after one `STEP` or `CONTINUE` command |
| `PERMIT_RECORDED` | The permission command and its send key are durably stored | `PAUSED` on the next visit for `STEP` or a matching breakpoint; otherwise `ACTIVE` |
| Any nonterminal state | Session is still open | `CLOSED` on terminal close |

`PERMIT_RECORDED` means SQLite commit succeeded. The store does not record or
claim that DBOS received the command. A same-key retry while that visit is
pending returns the original canonical payload and the same deterministic
send idempotency key. A different command for the same visit, a reused key for
different command content, a stale revision, or a command for another visit is
rejected. When a later boundary is recorded, the earlier visit becomes
`PASSED`; replay of that identity returns the recorded state without pausing
again.

R4-B will transport this persisted envelope using the DBOS 3.4.0 native
`send`/`recv` path established by R4-I0. The store itself does not call DBOS.

Breakpoint identity is the exact target workflow ID, node pointer, and optional
scope. An omitted scope matches that pointer in any scope. Adding an identical
breakpoint, removing an absent breakpoint, and setting the current enabled
state again are idempotent.

## Storage safeguards and verification

The store follows the run-local SQLite conventions: WAL, `synchronous=FULL`,
foreign keys, exact schema/version checks, canonical JSON and SHA-256 checks,
read-only opens for inspection, and rejection of symlinks, junctions, existing
database files, or sidecars during initialization. Storage and metadata errors
use fixed messages and do not include SQLite details or stored values.

The independent test module covers binding and target mismatches, CAS races,
breakpoint idempotency, step/continue transitions, duplicate and passed visit
replay, same-key retry, one command per visit, stale revisions, transaction
rollback/reopen, malformed JSON, missing and invalid schema, reparse-point
guards, and preservation of existing run assets.
