# R4-E2: Workflow debug control MCP tools

R4-E2 publishes the R4-E1 debug controls through the existing Workflow MCP
server. The MCP adapter calls `WorkflowDebugControlService` directly. It does not
call the HTTP adapter or implement another control path.

## Saved Workflow start

`workflow_run_start` accepts an optional `debug` object with the same shape and
meaning as the R4-E1 saved HTTP start request:

```json
{
  "enabled": true,
  "initial_breakpoints": [
    {"node_pointer": "/do/0/agent", "scope": "do", "enabled": true}
  ]
}
```

Omitting `debug` or passing `{"enabled": false}` preserves the existing start
path. When present, `enabled` must be a boolean; each initial breakpoint requires
a string `node_pointer`, accepts an optional string or null `scope`, and defaults
`enabled` to true. Unknown keys and duplicate breakpoint identities are rejected
as `debug_invalid`. The established saved-run request identity and replay rules
remain in effect: matching debug settings replay the saved start, while differing
settings for the same request return `request_id_conflict`. Debug remains
unsupported for legacy saved definitions and returns `debug_unsupported`.

## Tool catalog and access

Tools are registered only under existing `workflow_mcp_permissions`:

| Tool | Permission | Request arguments | Result |
| --- | --- | --- | --- |
| `workflow_run_start` | `execute` | Existing saved-start arguments `definition_id`, `revision`, `client_request_id`, `workspace_root`, optional `input`, plus optional `debug` | Existing saved-run response `{workflow_id, run_id, status, definition_id, revision, monitor_thread_id, monitor_turn_id, task_kind, ...}` |
| `workflow_debug_state_get` | `read` | `run_id`, optional `execution_id` | `{run_id, execution_id, target_workflow_id, state, revision, current_visit_key, breakpoints}` |
| `workflow_debug_breakpoint_add` | `write` | `run_id`, `node_pointer`, `expected_revision`, optional `scope`, optional `enabled`, optional `execution_id` | `{breakpoint_id, revision, changed, enabled}` |
| `workflow_debug_breakpoint_remove` | `write` | `run_id`, `breakpoint_id`, `expected_revision`, optional `execution_id` | `{breakpoint_id, revision, changed, enabled}` |
| `workflow_debug_breakpoint_set_enabled` | `write` | `run_id`, `breakpoint_id`, `enabled`, `expected_revision`, optional `execution_id` | `{breakpoint_id, revision, changed, enabled}` |
| `workflow_debug_command_send` | `execute` | `run_id`, `command`, `visit_key`, `expected_revision`, `idempotency_key`, optional `execution_id` | `{visit_key, command, command_state: "PERMIT_RECORDED", recorded_revision, send_status: "accepted"}` |
| `workflow_debug_inspect` | `read` | `run_id`, `visit_key`, `expected_revision`, optional `execution_id` | R4-D paused snapshot result `{available, reason?}` or `{available, run_id, execution_id, target_workflow_id, visit_key, identity_sha256, session_revision, snapshot_sha256, data}` |
| `workflow_debug_preview` | `read` | `run_id`, `visit_key`, `expected_revision`, `expression`, optional `execution_id` | Typed R4-D result `{status, error_code, outputs, input_binding, variables_binding}` |

`workflow_debug_command_send.command` is the enum `STEP` or `CONTINUE`. Every
breakpoint change requires a non-negative safe-integer `expected_revision` and
uses the store CAS. Inspect and preview require the exact `visit_key` and
`expected_revision` of the currently paused visit. Permission commands require
the exact visit, revision, and client `idempotency_key`.

## Run and child resolution

The caller supplies only `run_id` and, for a child, an optional `execution_id`.
The server resolves the normal saved root binding and the D6 child binding,
run-local directory, and DBOS target from existing Workflow state and the
verified child ledger. MCP arguments do not accept a filesystem path, DBOS target,
workflow ID, or binding. A child cannot be selected until its ledger identity is
available. A root session and child session remain separate.

## Errors and delivery state

The tools return fixed JSON errors: `workflow_permission_denied`, `debug_invalid`,
`debug_unsupported`, `debug_not_found`, `debug_binding_mismatch`,
`debug_revision_conflict`, `debug_preview_stale`, `debug_unavailable`, and
`response_too_large`. These retain the corresponding E1 service meanings.

The extended `workflow_run_start` retains its existing start errors, including
`bridge_not_ready`, `invalid_workflow_request`, `workflow_definition_not_found`,
`workflow_definition_service_unavailable`, `workflow_resource_limit`,
`workflow_input_invalid`, `request_id_conflict`, `workflow_capacity_reached`,
`workflow_worker_not_ready`, `workflow_needs_reconciliation`,
`workflow_contract_unavailable`, `workflow_service_unavailable`, and
`internal_error`. Debug-specific start errors are `debug_invalid` and
`debug_unsupported`; bounded start responses may also return `response_too_large`.

The command service records permission before DBOS delivery. A successful send
still reports `command_state: "PERMIT_RECORDED"`; it does not claim that the
Workflow resumed. If delivery fails after recording, MCP returns:

```json
{
  "error": "debug_send_failed",
  "command_state": "PERMIT_RECORDED",
  "recorded_revision": 2,
  "retryable_with_same_idempotency_key": true
}
```

The caller can retry with the same run, command, visit, revision, and
`idempotency_key`. This reuses the recorded permission and DBOS idempotency key.
Transport exception details and secret-bearing payloads are not returned or
logged. Responses use the existing MCP compact-JSON byte limit.

## Verification scope

R4-E2 covers MCP tool discovery and schemas, start opt-in/replay, root and child
selection, breakpoint CAS, exact paused inspection and preview, fixed errors,
send failure and same-key retry, and semantic response parity with E1 HTTP. It
does not add Console controls, Step Over/Out, variable editing, or real-device
E2E acceptance.
