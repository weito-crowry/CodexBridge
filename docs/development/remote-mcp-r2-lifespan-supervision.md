# R2: Bridge lifespan supervision and cleanup

## Scope

This change builds on R1 at `5c0f0b50fe9758aab4974a249fdcf412e634293f`. It supervises Bridge lifespan failure and makes shutdown cleanup continue across stage failures. Console restart/recovery (R3), live dogfood (R5), and the first trigger of the 2026-12-04 incident remain outside this change.

## Behavior

- `create_app` records `starting`, `ready`, `stopping`, `stopped`, or `failed` and retains the first failure as `(phase, exception class)`. Startup, active-lifespan, cleanup, and normal shutdown are distinguishable.
- A separate lifespan-failure callback preserves the existing explicit shutdown callback. On the first failure it records only phase and exception class and immediately sets outer Uvicorn `should_exit`. It does this before the lifespan cleanup sequence begins. After `server.serve()` returns, `run_server` raises a sanitized `RuntimeError` when that callback recorded a failure; the CLI exception path therefore exits nonzero. Normal shutdown returns normally.
- Cleanup remains in the lifespan task. AnyIO cancellation scopes and MCP session-manager exit are not moved to a different task. The attempted order is MCP events, execution targets, Bridge runtime, tool router/remote provider, application state clear, and observer shutdown. Startup-attempt flags cover partial startup. BridgeRuntime separately attempts activity subscriptions, external monitor, workflow manager, ownership-safe interrupt, UI server, account auth, App Server, and final-answer drain. Workflow-owned turns remain excluded from interrupt; unknown ownership still skips interrupt.
- BridgeRuntime's non-manager cleanup stages retain `shutdown_grace_seconds`; its Workflow Manager stage uses the derived manager budget. Since B2, the runtime stage in the outer lifespan replaces its former one grace-sized Workflow Manager slot with that budget: `8 × grace + manager_budget`. The five other outer cleanup stages each receive one grace interval, so the modeled lifespan cleanup ceiling is `13 × grace + manager_budget`; Uvicorn's active-request graceful wait is separately configured to one grace interval. A timed-out or failed stage is recorded and later stages are attempted. UI-start rollback is tracked per resource: successful rollback stages are not repeated, while failed App Server or final-answer rollback remains eligible for the later runtime cleanup retry.
- Cleanup failure logs contain the stage, exception class, duration, and PID, without exception text. Lifecycle logs record start, ready, shutdown begin/end, and the outer shutdown request. Normal cleanup does not emit a success log for every substage.

The time bounds rely on awaited operations responding to cancellation. B2 gives Workflow Manager its own matching budget and runs only its read-only persisted ownership scan in a daemon thread; a blocking filesystem/OS operation may outlive that scan's deadline but does not hold the event loop or delay interpreter executor shutdown. No forced process exit or `os._exit` was added: the isolated failure exercised here exits through Uvicorn and the normal CLI error path. A coroutine that suppresses cancellation indefinitely, or a stuck OS-level cleanup outside the ownership scan, is not covered by a hard process-kill guarantee and requires separate evidence before adding one.

## Regression evidence

- RED before the production change: an actual MCP SDK session-manager child failure left the real port-0 Uvicorn listener active; the isolated `POST /mcp` returned `HTTP/1.1 500 Internal Server Error`.
- GREEN after the change: the same `create_app` + Uvicorn + SDK fixture requests outer exit, `serve()` returns, listener sockets close, the MCP manager clears its task group, Bridge state is cleared, and a new connection to the ephemeral port is refused. Cleanup timeout and exception fixtures verify that later stages still run. The run_server fixture verifies that a recorded lifespan failure becomes a nonzero-path exception.
- Normal lifecycle, startup failure/partial-start cleanup, explicit-shutdown versus failure state, remote-provider close after runtime cleanup failure, caller cancellation, account-auth cleanup failure, workflow ownership protection, and duplicate-startup-rollback protection have focused regression coverage. R1's actual-SDK owner lifecycle suite remains in the related verification set.
- Tests use local or in-memory fixtures, ephemeral ports, and temporary state. They do not connect to GitHub or use live Bridge ports/configuration/databases.

Environment: Python 3.14.10, MCP SDK 2.1.1, AnyIO 4.14.2, Uvicorn 0.52.4.

Verification on the R2 working tree:

- RED command: `python -B -m pytest -p no:cacheprovider -q tests/test_server.py::test_real_uvicorn_stops_listener_after_mcp_manager_child_failure` — expected failure before implementation; the listener remained and returned HTTP 500.
- Related suite: `python -B -m pytest -p no:cacheprovider -q tests/test_server.py tests/test_ui_server.py tests/test_mcp_remote.py tests/test_mcp_remote_owner_lifecycle.py tests/test_mcp_router.py tests/test_execution_targets.py tests/test_workflows_manager.py` — 210 passed.
- `python -B -m ruff check src tests scripts` — passed; `python -B -m ruff format --check src tests scripts` — 487 files already formatted.
- `python -B -m mypy src --no-incremental` — 202 source files, no issues. `compileall -q src tests scripts` and `git diff --check` — passed. Bytecode and mypy caches were directed outside the checkout.
- The full pytest suite was not rerun. The prior R1 record reports four existing Console failures; they were not changed or reclassified here. Live R5 dogfood is not run.

The 2026-12-04 production trigger remains unconfirmed. This change addresses the reproduced post-ready failure path; it does not establish that this path was the original trigger. Live Bridge/Console/Tunnel dogfood is not performed here. R3 must decide how Console observes a stopped UI API with a surviving MCP listener and how it limits recovery to its managed process identity.
