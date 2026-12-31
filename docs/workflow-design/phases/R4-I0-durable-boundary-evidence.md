# R4-I0: DBOS durable boundary feasibility evidence

Status: isolated technical verification only. This does not implement R4-A or
change the production worker, strict executor, or D6 executor.

## Environment and method

- Baseline: 6bbc7db08d4f6744935bf51a5b7d9188f267fce7.
- Installed DBOS: 3.4.0 (pyproject.toml pins dbos==3.4.0).
- Storage: a fresh DBOS SQLite system database per pytest fixture.
- Boundary wait: repeated DBOS.recv(topic=..., timeout_seconds=86400).
- Permission: DBOS.send(destination_id, message, topic=..., idempotency_key=...).
- Effect evidence: a separate SQLite invocation ledger written by a DBOS step.

DBOS 3.4.0 exposes durable send and workflow-only recv. Its installed
implementation first checks for a recorded DBOS.recv operation result, then
waits for a notification. Consuming a notification and recording that receive
result happen in one SQLite transaction (dbos/_sys_db.py, recv_setup and
recv_consume). DBOS.send accepts an idempotency key; DBOS derives the message
identity from that key and destination (dbos/_sys_db.py, send path). The test
exercises those public APIs instead of adding a debugger polling loop.
DBOS startup recovery selects pending workflows by executor ID and application
version (dbos/_dbos.py, DBOS.launch). The root worker therefore keeps a stable
executor ID across recovery; the independent sender uses its own ID so it does
not claim the root workflow during the test.
The receive uses a finite one-day wait and retries in the same workflow if the
wait expires without a message. This keeps the workflow pending across a long
pause, while adding one durable receive timeout operation per idle day. The
test does not wait for that timeout to elapse.

## Reproduction

    uv run pytest -q tests/test_r4_i0_durable_boundary.py
    uv run ruff check tests/test_r4_i0_durable_boundary.py tests/r4_i0_durable_boundary_worker.py
    uv run ruff format --check tests/test_r4_i0_durable_boundary.py tests/r4_i0_durable_boundary_worker.py

The first test starts a root workflow, kills its process while the first
boundary is waiting, and retrieves the same workflow ID from a new process.
Granting that boundary causes a deliberate process exit immediately after
DBOS.recv returns. The test then resends the same command with the same
idempotency key and resumes the same workflow ID. It must replay the first
receive, record one first-boundary effect, and stop at the second boundary
without consuming the duplicate grant. A new grant completes the second
boundary. Workflow status, notification rows, receive operation rows, and the
SQLite effect ledger are read back after each transition.

The second test starts a root and a native DBOS child with deterministic IDs.
It sends permission directly to the child ID while the root awaits the child
result, then verifies the child and root both finish and each records one
effect.

## Findings

| Check | Result |
| --- | --- |
| Permission and receive are durable in DBOS SQLite | Exercised through notifications and operation_outputs readback |
| Stop while waiting, process exit, same-ID recovery | Exercised |
| Permission followed immediately by process exit and recovery | Exercised at the point after DBOS.recv returns and before the effect step |
| Duplicate command with the same idempotency key | Exercised; one notification remains |
| Previously granted boundary does not stop again on replay | Exercised; recovery reaches the next boundary |
| Two sequential root boundaries | Exercised |
| Effect duplication | No duplicate rows in the persistent effect ledger |
| Child boundary release | Exercised by sending to the child's workflow ID while the root waits |
| Agent-slot release or production R4 integration | Not exercised by this isolated PoC |

## Existing execution-path constraints

worker.py has a separate process-level completion wait. _wait_for_result
uses the worker timeout argument (default 120 seconds), polls DBOS status, and
raises TimeoutError if the workflow is still pending. The strict wait path
passes the same deadline for isolated and authorized-Codex modes; live-Codex
and authorized-Agent modes pass no deadline. A debugger pause longer than an
enabled wait limit makes the current worker invocation fail and enter its
normal teardown. DBOS.destroy is called with its default completion-wait
timeout of zero and shuts down the executor. This PoC does not measure the
workflow status after that teardown, so it does not claim that the durable
receive remains recoverable in this path. R4 integration needs an explicit
relationship between debugger pause duration and this existing waiter; this
PoC does not change the timeout or lifecycle.

execute_strict_ows_workflow is a root workflow around the strict interpreter
execution. D6 starts child workflows with deterministic IDs from the root
handler and waits on each child's result. DBOS message delivery can target a
child ID, so the root-level controller can route permission to an active child
once it has resolved that ID from the existing child binding. The PoC verifies
the DBOS control path, not the placement of R4 hooks in either executor.

The workflow thread remains pending during recv; this does not call an Agent
or acquire an Agent invocation slot. Production admission capacity, workspace
claims, and worker retention remain unverified here.
