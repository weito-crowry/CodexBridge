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
