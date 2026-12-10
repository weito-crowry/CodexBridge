# Remote MCP R1: lifecycle ownership and failure isolation

## Contract implemented

`RemoteMcpProvider` now sends start, call, transport-failure, and close requests through a
provider-owned asyncio task. That task enters and exits the long-lived HTTP client, MCP client, and
`AsyncExitStack`; reconnect closes the previous connection and opens the next one in the same task.
The request queue preserves serialized tool calls. A caller cancellation cancels only its active
SDK call task, while provider close stops admission, cancels an active call, resolves queued work,
and closes the SDK context in its owner task.

If the owner task ends unexpectedly, its completion callback observes the exception outside the
SDK task group and resolves the active and queued request futures. A possibly sent active call is
reported as outcome unknown and is never retried. Queued calls fail as disconnected; the next
independent call may create a fresh owner and reconnect. Explicit `start()` after `close()` remains
supported; calls after close do not reopen the provider. Connection-generation checks ignore
callbacks from an earlier connection.

Structured diagnostics include owner start/stop/error, connection generation, reconnect outcome,
and close-error category. They do not include credentials, arguments, or tool results.

## Verification evidence

The regression fixture starts a local MCP server on an OS-assigned port and uses the installed MCP
SDK `Client` and Streamable HTTP transport through the real `RemoteMcpProvider`. The red run on the
pre-change implementation completed a reconnect but cancelled the lifecycle-like task that had
opened the SDK context. The fixed run verifies same-task context entry/exit, successful reconnect,
continued native and remote `ToolRouter` calls, no `close_error`, and no remaining owner/call tasks.
The environment used Python 3.14.10, MCP SDK 2.1.1, AnyIO 4.14.2, and Uvicorn 0.52.4.

The red command was:

```powershell
python -B -m pytest -q -p no:cacheprovider tests/test_mcp_remote_owner_lifecycle.py
```

It failed because the lifecycle-like task was cancelled after the request task closed the first
SDK context. The same command passed after the owner-task change.

The fake-client tests also inject owner cancellation while a call is active and another is queued.
They verify future resolution, no resend of the active call, owner regeneration for the next
independent request, caller-cancel isolation, serialized concurrent calls, stale callback fencing,
close with pending work, disabled-provider behavior, and explicit restart.

Final focused verification on the implementation:

- `python -B -m pytest -q -p no:cacheprovider tests/test_mcp_remote_owner_lifecycle.py tests/test_mcp_remote.py tests/test_mcp_router.py tests/test_server.py`: 105 passed.
- Ruff check and format check on the three changed Python files: pass.
- `mypy src`: pass, 202 source files.
- `compileall -q src tests` with `PYTHONPYCACHEPREFIX` set to an independent TEMP directory: pass.
- `git diff --check`: pass.

The Windows full-suite wrapper was also attempted with pytest cache and bytecode disabled. It
reached 82% but stopped making visible progress for several minutes; the run was interrupted with
exit code 1. At least five failure markers had appeared, but pytest did not produce its final
failure summary, so those failures remain unidentified and the full suite is not accepted as pass.

The 2026-12-04 production trigger remains unknown. This reproduction establishes the cross-task
SDK-scope failure mode and verifies its isolation fix; it does not prove that this was the first
production event or the full cause of the later Uvicorn/MCP failure chain. Runtime/Uvicorn lifecycle
termination and Console recovery remain outside R1 (R2/R3). Live Bridge acceptance remains a
separate R5 task.

## Review follow-up (2026-12-10)

Tool requests now retain `queued`, `connecting`, and `possibly_sent` phases. The owner checks
cancellation and shutdown after reconnect and again at the SDK-call admission boundary, before
the first await in that call task. A cancelled unsent request is not dispatched; only a
`possibly_sent` request can become outcome unknown, and it is never resent. A cancelled caller's
future is cancelled or its already-set exception is retrieved.

`RemoteMcpProvider` accepts a finite `shutdown_timeout` (3 seconds by default); the Bridge passes
its configured `shutdown_grace_seconds`. Start and close share one deadline per wait. Caller
cancellation propagates without cancelling the independent owner cleanup. A close timeout logs
`mcp.mount.close.timeout`, requests owner cancellation, resolves active and queued work, and keeps
admission closed. Start cannot create a replacement owner until the old owner has exited; after a
clean exit, explicit `start()` can reopen the provider. SDK context exit remains in the owner task.

The focused regression suite covers cancellation during reconnect, close during reconnect, owner
failure after caller cancellation with an event-loop exception handler, finite close while SDK
context exit is blocked, caller cancellation of close/start waiters, repeated close, and explicit
restart after the owner exits. Verification on this follow-up ran:

```powershell
python -B -m pytest -q -p no:cacheprovider tests/test_mcp_remote_owner_lifecycle.py tests/test_mcp_remote.py tests/test_mcp_router.py tests/test_server.py
```

Result: 111 passed, including the real MCP SDK reconnect regression. The full-suite diagnostic
and static checks for this follow-up are recorded here; live Bridge dogfood remains unrun.

The Windows full-suite wrapper was run with bytecode and pytest cache disabled and
`--maxfail=4 --tb=short`. It stopped after 4 failures, 1,213 passed, and 3 skipped (exit code 1).
The failures were:

- `test_health_poll_also_refreshes_bridge_status_and_recovers_without_refresh`: its expected
  request keys (`health`, `bridge-status`) differ from the actual sequence keys (`health:0`,
  `bridge-status:0`).
- `test_stale_profile_job_cannot_replace_new_generation_profile` and
  `test_profile_install_succeeds_again_after_generation_advance`: tunnel profile readiness did
  not reach `passed` after the generation advance within the test's wait.
- `test_stale_profile_job_cannot_replace_profile_after_new_generation_fails`: profile readiness
  did not reach `failed` after generation advance within the test's wait.

The same four tests failed with the same assertions in a tracked-only TEMP archive of
`origin/dev` at `5de925b18a0978505376b7d6182c684336732c27` (4 failed in 14.19 seconds). Their
underlying Console/profile causes are outside R1 and remain unresolved; this full-suite run is not
a pass. A prior `--maxfail=5` wrapper run reached 78% and was interrupted after progress stopped;
it exited 1 without a pytest summary. The bounded four-failure run above captured the names and
tracebacks without rerunning the suite after its failure limit.

Static checks on this follow-up: Ruff check and format check passed for all 487 tracked Python
files under `src`, `tests`, and `scripts`; `mypy src` passed for 202 source files; `compileall`
passed with bytecode directed to an independent TEMP cache; `git diff --check` passed.
