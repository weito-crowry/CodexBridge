# R4-D: Read-only PRE inspection and jq preview

## Scope

R4-D adds private backend services for inspecting the exact Interpreter PRE
state of a paused R4 debug visit and evaluating a bounded jq preview over that
state. It does not add HTTP, MCP, Console, Step Over/Out, worker lifecycle, or
production deployment behavior. Inspection cannot change variables, execution
history, or dispatch an Agent.

## Snapshot source and storage

The debug boundary uses the existing Interpreter PRE payload: effective input,
all variable scopes and phases, versioned control state, and the node invocation
identity. A snapshot is captured only when an enabled debug session will pause
at that PRE. Debug-disabled runs do not open or create the inspection store.

When the run-local execution checkpoint store contains a PRE row whose
strict-v2 or D6 invocation identity and canonical effective input, variables,
and control all match the actual Interpreter payload, the inspection store
retains only that checkpoint identity and digest. On read it resolves and
rechecks the immutable PRE row. This reuses the PED data without another copy
of its values. R3 derived-execution artifacts are plans and lineage for another
execution, rather than an exact same-run paused Interpreter snapshot; their
underlying matching PRE checkpoint is the reusable evidence here.

R4-A's `debug_session.sqlite` schema remains unchanged. The R4-D implementation
uses a lazy, run-local `debug_inspection.sqlite` sidecar (schema version 1),
created only for an enabled pause target. The separate file keeps snapshot
durability and value limits out of the R4-A session/visit schema and requires
no migration of existing run databases. A missing, malformed, or mismatched
sidecar produces an unavailable inspection result; it does not rewrite an
existing database.

Each immutable row is bound to run ID, canonical execution binding, target
workflow ID, visit key, node identity digest, and recorded session revision.
Identical retries are idempotent. A different snapshot digest for the same
visit fails closed. SQLite transaction rollback leaves no partial row, and a
replayed PRE can write the same snapshot. Root and child use their own run
directory, binding, target, and store.

Snapshot JSON accepts only canonical JSON values. It is limited to 1 MiB,
depth 32, 1,000 entries per array or object, 10,000 total nodes, and 65,536
characters per string. Credential-like keys and environment maps are
redacted. Unsupported values or exceeded limits are stored as fixed typed
unavailable reasons, without logging the rejected values.

## Visit access and jq preview

Inspection is available only when the bound R4-A session is still `PAUSED` at
the exact current visit and session revision. The service checks the visit
before reading the snapshot and confirms it again after materializing the
payload, including unavailable-snapshot results. Jq preview rechecks the visit
after both successful and error results. A different binding, target, visit,
revision, or a resumed/closed session is denied. The public API remains R4-E
work.

The pure preview evaluates jq in a short-lived child process against the
snapshot only. The child runs the fixed worker with Python isolated mode and a
minimal environment containing the OS default `PATH` plus available
`SYSTEMROOT`, `WINDIR`, `TEMP`, and `TMP`; application environment variables
are not inherited. `.` is the PRE effective input; named jq variables come
from `variables.phases.operation`, the Interpreter's operation environment.
Unescaped jq string interpolation is rejected before compilation, including
`env` and `$ENV` references; escaped literal `\\(` text remains valid. The
preview does not load modules or permit jq facilities for environment access,
external input, debug output, or unbounded generators. The expression is
limited to 4,096 characters, 512 tokens, and nesting depth 64. The default
process deadline is 2 seconds (maximum 10 seconds). Preview output is limited
to 100 results, 256 KiB, depth 32, 1,000 array/object entries, and 10,000 total
nodes. Timeout, syntax, evaluation, expression-limit, and output-limit
failures are returned as typed codes without expression or data in error text.

Preview performs no DBOS step and has no path to mutate the Workflow or run
store. The paused visit is rechecked after the evaluation, including errors.

## Verification

- `uv run pytest -q --durations=20 tests/test_workflow_debug_inspection.py tests/test_workflow_debug_runtime.py tests/test_workflow_debug_session_store.py` — 66 passed, 2 skipped in 82.63 seconds (85.64 seconds wall-clock). The skips require Windows symlink/junction creation privileges unavailable in this environment.
- Prior R4-D D5/D6/strict regression — 133 passed; not rerun for this jq-only review fix.
- Ruff check and format check on the changed Python files — passed.
- `uv run mypy src/codex_bridge/workflows/debug_jq_preview.py src/codex_bridge/workflows/debug_jq_preview_worker.py` — passed.
- `uv run python -m py_compile` on the changed preview, worker, and test files — passed.
- `git diff --check` — passed.
- Review comment #6582496118 is addressed; CI for the updated PR head is tracked on PR #432.

## Files

- `debug_session_store.py` exposes an internal preflight plan and exact paused-visit read.
- `debug_runtime.py` captures only pause-target snapshots before the existing R4-B wait.
- `debug_inspection.py` owns the immutable sidecar and read-only inspect service.
- `debug_jq_preview.py` owns the bounded pure jq preview service.
- `debug_jq_preview_worker.py` evaluates one JSON request with only the isolated worker's required imports.
- `strict_executor.py` and `d6_native_executor.py` provide existing PED invocation domains for exact reuse.
- `tests/test_workflow_debug_inspection.py` covers interpreter PRE capture, PED reuse, durability, bounds, isolation, access denial, and jq results/errors.

R4-E owns HTTP/MCP/Console publication. R4-F owns real-runtime end-to-end acceptance.
