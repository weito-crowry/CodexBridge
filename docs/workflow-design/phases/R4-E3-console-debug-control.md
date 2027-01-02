# R4-E3: Workflow debug controls in Console

R4-E3 adds run-bound controls to the existing Console v2 Workflow run view. The
graph and run details remain the existing Workflow screen. The run-controls tab
is inside its existing debug side panel, and is hidden until that panel is
opened. Ordinary Workflow runs keep the debug mode checkbox off by default.

## Start and graph interaction

The saved Workflow start dialog can explicitly enable debug and supply initial
root breakpoints as JSON objects with `node_pointer`, optional `scope`, and
optional `enabled` (default `true`). The Console validates JSON shape, duplicate
identities, and client request size, then forwards the E1 `debug` object through
the existing saved-run controller. The server remains responsible for canonical
pointer/scope validation and for creating the store before worker dispatch.
Existing start request identity and replay handling stay in the controller.

When a run is selected, the debug panel reads the E1 run-bound state endpoint.
The selected graph node supplies the pointer for adding a breakpoint; the
optional invocation scope narrows the breakpoint identity. Existing breakpoint
rows can be enabled, disabled, or removed using the state revision as the CAS
precondition. A confirmed paused inspection supplies the pause pointer shown in
the graph and the read-only effective input, variables, and control tabs.
Breakpoint and paused-node markers are tied to the selected run and execution;
they do not alter graph selection, viewport, or saved layout.

## Commands and asynchronous results

Step and Continue are enabled only for a paused visit whose R4-D inspection has
returned matching run, execution, visit, and session revision identity. The
request sends that exact visit and revision with a new client idempotency key.
The client uses the existing asynchronous HTTP request path and bounded debug
response limit. A response of `PERMIT_RECORDED` with `send_status: accepted`
means the permission record was delivered to the existing transport. It does
not mean that Workflow execution resumed. The UI refreshes the state and waits
for a new visit or a terminal state before allowing another command for that
visit. After `debug_send_failed`, retry reuses the original command, visit,
revision, and idempotency key.

Revision conflicts clear stale inspection data and refresh state before another
operation. Responses are discarded if run, execution, visit, revision, or the
view selection generation no longer matches. If paused inspection is missing or
unavailable, inspect and command controls remain disabled. A D6 child is
addressed only by an execution ID present in the existing normalized task
snapshot (backed by the D6 child ledger); root and child debug stores are never
combined. Child debug is not propagated from the root, and ungenerated children
are not pre-created.

The preview field sends the user expression to E1's existing pure jq preview
endpoint. Console renders the typed preview result, including syntax/evaluation
errors and binding metadata. It does not evaluate jq or mutate Workflow state
locally. Variables remain read-only.

## HTTP contract used by the UI

The run-state and command controls use these existing R4-E1 routes (the
`/executions/{execution_id}` segment is included only for a selected child):

| Action | Request fields | UI handling |
| --- | --- | --- |
| State | `GET .../workflow-runs/{run_id}/debug` | Displays state, revision, visit, and breakpoint identities. |
| Add breakpoint | `POST .../debug/breakpoints`: `node_pointer`, optional `scope`, `enabled`, `expected_revision` | Refreshes the state after the mutation response. |
| Enable or disable breakpoint | `PATCH .../debug/breakpoints/{breakpoint_id}`: `enabled`, `expected_revision` | Refreshes the state after the mutation response. |
| Remove breakpoint | `DELETE .../debug/breakpoints/{breakpoint_id}`: `expected_revision` | Refreshes the state after the mutation response. |
| Step or Continue | `POST .../debug/commands`: `command`, `visit_key`, `expected_revision`, `idempotency_key` | Shows recorded permission and accepted delivery separately from resumption. |
| Inspect paused visit | `POST .../debug/inspect`: `visit_key`, `expected_revision` | Displays only matching R4-D `effective_input`, `variables`, and `control`. |
| jq preview | `POST .../debug/preview`: `visit_key`, `expected_revision`, `expression` | Displays the typed bounded preview response. |

The UI sends a run ID and optional confirmed child execution ID. It does not
send a path, binding, or DBOS target. Existing local Control API authorization,
E1 fixed errors, and response limits remain in effect. The Console does not add
MCP, Step Over/Out, variable editing, child pre-creation, or real-runtime E2E.
Live acceptance is part of R4-F.
