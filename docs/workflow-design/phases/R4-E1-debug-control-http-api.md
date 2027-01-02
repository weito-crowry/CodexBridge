# R4-E1: Workflow debug control HTTP API

## Scope and start contract

R4-E1 connects the R4-A session store, R4-B runtime controls, and R4-D paused-visit
inspection/preview services to the authenticated Workflow HTTP control surface. It
does not add an MCP tool or Console UI.

Debugging remains off unless a saved-definition run explicitly includes the
`debug` object below with `enabled: true`. Omitting `debug`, or sending
`{"enabled": false}`, preserves the existing start behavior and does not create a
debug store. When enabled, the start request may include the initial root
breakpoints. The service resolves the immutable definition revision, normalized
input, run binding, and root DBOS target through the existing saved-run path. It
creates the root run-local debug store and inserts all initial breakpoints in the
same SQLite transaction before worker dispatch. If initialization fails, the run
is marked `failed_to_start` through the existing lifecycle and no worker is
dispatched.

```http
POST /ui-api/control/workflow-definitions/{definition_id}/runs
Authorization: Bearer ...
Content-Type: application/json

{
  "client_request_id": "request-identity",
  "revision": 4,
  "workspace_root": "existing project workspace selection",
  "input": {},
  "debug": {
    "enabled": true,
    "initial_breakpoints": [
      {"node_pointer": "/do/0/agent", "scope": "do", "enabled": true}
    ]
  }
}
```

`debug.enabled` is required when the object is present. Each breakpoint requires a
`node_pointer`; `scope` is an optional string or null and `enabled` defaults to
true. Duplicate `(node_pointer, scope)` entries and unknown fields are rejected.
Debug start is supported for strict saved runs, including an enabled D6 root.
Legacy saved definitions remain on the existing path and reject debug opt-in.
For an explicitly debug-enabled replay, the service checks the run-local session
identity against the requested initial settings. Reusing a request identity with
different debug settings conflicts, and opting in against an existing non-debug
run cannot create a session after start. This keeps the strict manifest request
digest unchanged and does not add a schema migration. A child Workflow can only
be addressed by its `child_execution_id` below the root run path after its D6
ledger row exists. The service gets the child path, binding, and DBOS workflow
target from that verified row. It does not accept a client target or filesystem
path. A child store must already exist; this API does not create one after start,
pre-create breakpoints for an ungenerated child, or propagate root settings.

## Routes

All routes require the existing local UI control bearer authorization and Origin
checks. The client supplies only the run ID in the path. The service resolves the
canonical run directory, request row, verified checkpoint manifest, root binding,
and DBOS target from server state. Request bodies cannot choose a path, binding,
or target. JSON bodies use the existing 128 KiB request limit and reject unknown
fields.

| Method and path | Request | Success response |
| --- | --- | --- |
| `GET /ui-api/control/workflow-runs/{run_id}/debug` | No query or body | `{run_id, execution_id, target_workflow_id, state, revision, current_visit_key, breakpoints}`. Breakpoints contain `{breakpoint_id, node_pointer, scope, enabled}`. |
| `POST /ui-api/control/workflow-runs/{run_id}/debug/breakpoints` | `{node_pointer, expected_revision, scope?, enabled?}` | `{breakpoint_id, revision, changed, enabled}` |
| `PATCH /ui-api/control/workflow-runs/{run_id}/debug/breakpoints/{breakpoint_id}` | `{enabled, expected_revision}` | `{breakpoint_id, revision, changed, enabled}` |
| `DELETE /ui-api/control/workflow-runs/{run_id}/debug/breakpoints/{breakpoint_id}` | `{expected_revision}` | `{breakpoint_id, revision, changed, enabled}` |
| `POST /ui-api/control/workflow-runs/{run_id}/debug/commands` | `{command, visit_key, expected_revision, idempotency_key}`; command is `STEP` or `CONTINUE` | `{visit_key, command, command_state: "PERMIT_RECORDED", recorded_revision, send_status: "accepted"}` |
| `POST /ui-api/control/workflow-runs/{run_id}/debug/inspect` | `{visit_key, expected_revision}` | `{available: false, reason}` or `{available: true, run_id, execution_id, target_workflow_id, visit_key, identity_sha256, session_revision, snapshot_sha256, data}` |
| `POST /ui-api/control/workflow-runs/{run_id}/debug/preview` | `{visit_key, expected_revision, expression}` | `{status, error_code, outputs, input_binding, variables_binding}` |
| `GET /ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}` | No query or body | Same state response; `execution_id` and `target_workflow_id` are resolved from the D6 ledger. |
| `POST /ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/breakpoints` | `{node_pointer, expected_revision, scope?, enabled?}` | Same breakpoint response |
| `PATCH /ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/breakpoints/{breakpoint_id}` | `{enabled, expected_revision}` | Same breakpoint response |
| `DELETE /ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/breakpoints/{breakpoint_id}` | `{expected_revision}` | Same breakpoint response |
| `POST /ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/commands` | `{command, visit_key, expected_revision, idempotency_key}` | Same command response |
| `POST /ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/inspect` | `{visit_key, expected_revision}` | Same inspect response, including the ledger-resolved `execution_id` |
| `POST /ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/preview` | `{visit_key, expected_revision, expression}` | Same preview response |

Every breakpoint mutation requires `expected_revision` and uses the existing
store compare-and-swap. Permission commands require the exact visit key, current
expected revision, and a client idempotency key. The store records the command
before DBOS delivery. A successful HTTP response means the send call returned;
`PERMIT_RECORDED` is still the command state and does not claim that the visit
resumed. If delivery fails after persistence, the response is a fixed
`debug_send_failed` error with the recorded revision and
`retryable_with_same_idempotency_key: true`. Retrying the same command with the
same visit and key reuses the recorded DBOS idempotency key.

Inspect and preview call the R4-D exact-paused-visit services. They require the
same paused visit key and session revision before reading; preview also rechecks
that visit after jq evaluation. Preview evaluates the stored immutable snapshot
with the existing expression, timeout, result-count, depth, and byte limits.
Its input is bound as jq's input document and the operation phase variables are
bound as jq variables. Syntax/evaluation/limit errors are returned as typed
preview results. The operation does not modify Workflow state or create DBOS
steps.

## HTTP errors

Errors have fixed `{ "error": "..." }` bodies. No exception text, request body,
snapshot content, or credential is logged or returned by the HTTP adapter.

| Status | Error codes | Meaning |
| --- | --- | --- |
| `400` | `debug_invalid` | Invalid JSON shape, unknown fields, query fields, or value type |
| `404` | `debug_not_found` | The run has no initialized debug store or the run ID is not found |
| `409` | `debug_revision_conflict` | A mutation's expected revision is stale or the session is closed |
| `409` | `debug_binding_mismatch` | Stored run/target/binding identity does not match server-resolved identity |
| `409` | `debug_preview_stale` | Inspect/preview no longer names the exact paused visit and revision |
| `422` | `debug_unsupported` | The verified run format does not support this debug surface |
| `413` | `payload_too_large`, `response_too_large` | Existing request limit or bounded response limit was exceeded |
| `503` | `debug_unavailable` | The verified store or inspection service is unavailable |
| `503` | `debug_send_failed` | The command is durably `PERMIT_RECORDED`; retry with the same idempotency key |

The saved-run start endpoint retains its existing fixed startup error mapping.
Invalid debug options return `debug_invalid`; an unsupported legacy run returns
`debug_unsupported`.

## Verification boundary

Unit and HTTP tests use isolated temporary run directories and synthetic bindings.
They verify that non-debug starts create no debug store, enabled starts commit the
initial store before worker dispatch, initialization failure prevents dispatch,
stale revisions and visits are rejected, command retries reuse the same key,
inspection/preview remain bound to an exact paused visit, D6 child target
resolution uses a confirmed ledger row, and the existing R4-C/runtime and R4-D
inspection behavior remains intact. Live device E2E remains in R4-F.
