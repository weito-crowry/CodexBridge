# CodexBridge

CodexBridge is a local-first MCP bridge that lets an MCP client such as ChatGPT control a locally
authenticated Codex App Server while keeping Codex itself responsible for execution, sandboxing,
approvals, file changes, Git operations, and reasoning.

```text
ChatGPT / MCP client
        |
        v
   CodexBridge
        |
        +--> local Codex App Server
        |
        +--> optional remote CodexBridge target
        |
        +--> optional GitHub Remote MCP mount
```

> **Status:** v0.1 public beta. The project is usable for day-to-day dogfooding, but tool schemas,
> Codex App Server compatibility, packaging, and setup details may still change.

## Highlights

- Start, continue, wait for, steer, interrupt, inspect, and resume Codex threads.
- Forward Codex approval and user-input requests without automatically approving them.
- Select execution target, model, and reasoning effort through an MCP Apps setup UI when supported
  by the client.
- Route Codex work to one local machine or configured remote CodexBridge targets.
- Optionally mount GitHub Remote MCP tools into the same MCP namespace.
- Use a Windows-oriented PySide6 Console for runtime status, thread history, activity, bridge/tunnel
  control, Codex usage, and usage-history graphs.
- Persist local Codex usage snapshots in SQLite and export selected history ranges as CSV.
- Keep the local UI API loopback-only and separate from the MCP/tunnel endpoint.
- Expose bounded diagnostic probes used to inspect MCP protocol/capability behavior without invoking
  Codex.

CodexBridge does **not** provide its own arbitrary shell, filesystem, Git, or automatic-approval
tools. Those operations remain under Codex or the mounted upstream MCP.

## Architecture

The Streamable HTTP MCP server owns one ASGI lifespan. Startup creates one
`codex app-server --stdio` child and performs the Codex App Server JSON-RPC
`initialize` / `initialized` handshake. A dedicated JSONL reader correlates response IDs and
routes notifications and server-initiated requests into the bridge state model.

The MCP transport and the Codex App Server protocol are separate layers:

```text
MCP client
   |
   | Streamable HTTP MCP
   v
CodexBridge
   |
   | stdio JSON-RPC
   v
codex app-server
```

CodexBridge does not create a routing database or replace native Codex persistence. Local Codex
`thread.id` values stay unchanged. Remote thread IDs retain target affinity so later calls and bridge
restarts route back to the same execution target.

A separate local UI API is served on loopback for the desktop Console. It is not mounted on the MCP
listener and is not a tunnel target.

## MCP compatibility

CodexBridge uses MCP SDK v2 and Streamable HTTP. During ChatGPT dogfooding on 2026-10-01, the
bridge observed MCP protocol version `2026-07-28`, including per-request client metadata and the
new MCP routing headers.

The built-in diagnostic tools can report bounded, allowlisted protocol/capability information. They
are included for interoperability testing and are not required for normal Codex operation.

The setup UI uses the MCP Apps / UI extension. A compatible client can render the bundled
`text/html;profile=mcp-app` resource and use it to choose target, model, and reasoning effort.
Clients without MCP Apps support can still use the normal CodexBridge tools.

## Requirements

- Python 3.11+
- A locally installed and authenticated Codex CLI
- `uv` recommended for source installation and development
- PySide6 when using the desktop Console
- A separately configured HTTPS tunnel or reverse proxy when a remote MCP client such as ChatGPT
  must reach the local MCP endpoint

CodexBridge does not bundle Codex CLI credentials or create tunnel identities.

The implementation has been exercised against Codex CLI / Desktop App Server builds in the 0.150
series. Codex App Server is still an evolving interface, so newer Codex releases may require bridge
updates.

## Quick start from source

Clone the repository and install the Console extras:

```powershell
git clone https://github.com/weito-crowry/CodexBridge.git
cd CodexBridge
uv sync --extra dev --extra console
```

Create a user configuration with at least one allowed root.

On Windows:

```text
%APPDATA%\CodexBridge\config.toml
```

On Linux/macOS:

```text
$XDG_CONFIG_HOME/codexbridge/config.toml
```

or, when `XDG_CONFIG_HOME` is not set:

```text
~/.config/codexbridge/config.toml
```

Minimal configuration:

```toml
[bridge]
allowed_roots = ["C:\\Users\\you\\Documents\\src"]

[projects.research]
name = "Research"

[projects.research.workspaces.feature-lab]
name = "Feature lab"
path = "C:\\Users\\you\\Documents\\src\\research-feature-lab"

[projects.research.workspaces.validation]
name = "Validation workspace"
path = "C:\\Users\\you\\Documents\\src\\research-validation"

[projects.research.workspaces.experiment-bench]
name = "Experiment bench"
path = "C:\\Users\\you\\Documents\\src\\research-experiments"

[console]
ui_port = 8001
# Optional; defaults to the first allowed root's .codexbridge-staging directory.
attachment_staging_directory = "C:\\Users\\you\\Documents\\src\\.codexbridge-staging"

[targets.local]
name = "Local PC"
kind = "local"
```

Project and workspace IDs are stable TOML keys. A project can contain any number of named
workspaces. Registering a workspace only makes it selectable; runs still use the existing
`allowed_roots` and target authorization.

Set `console.attachment_staging_directory` (or
`CODEX_BRIDGE_ATTACHMENT_STAGING_DIRECTORY`) to choose where explicitly selected files outside
`allowed_roots` are copied. The directory must be inside an existing allowed root. Staged files
remain there indefinitely so sent history can continue to reference them; CodexBridge does not
automatically remove staged files. To reclaim space, open the configured staging directory (or
the default `.codexbridge-staging` folder under the first allowed root) in Explorer and manually
delete only files that are no longer needed by sent history. Deleting a staged file that history
still references can make its attachment unavailable. The original selected file is not changed.

Start the Console:

```powershell
uv run codex-bridge-console
```

For development or troubleshooting you can run the bridge directly:

```powershell
uv run codex-bridge
```

Default endpoints:

```text
MCP:    http://127.0.0.1:8000/mcp
UI API: http://127.0.0.1:8001/healthz
```

The MCP listener defaults to loopback. ChatGPT therefore needs a separately configured HTTPS tunnel
or reverse proxy to reach it.

## Configuration

Copy [`config.example.toml`](config.example.toml) to `config.toml` at the repository root and
replace its example paths and Tunnel values. The source checkout discovers this file independently
of the current working directory. `config.toml` and `.runtime/` are ignored by Git. Packaged
installations without a repository-root config continue to read `%APPDATA%\CodexBridge\config.toml`
on Windows and `$XDG_CONFIG_HOME/codexbridge/config.toml` (or `~/.config/codexbridge/config.toml`)
elsewhere. Set `CODEX_BRIDGE_CONFIG` to select an explicit config file in either mode.

In managed mode, TOML is the source for non-secret settings. A `CODEX_BRIDGE_*` variable that also
sets one of those TOML fields causes a clear startup error; remove the duplicate variable or move
the value into TOML. `CODEX_BRIDGE_CONFIG` remains the explicit file locator. Secrets and per-launch
control values stay in the environment, including `CODEX_BRIDGE_GITHUB_PAT` and
`CODEX_BRIDGE_CONTROL_TOKEN`.

A fuller example:
```toml
[bridge]
allowed_roots = ["C:\\Users\\you\\Documents\\src"]
# codex_executable = "C:\\path\\to\\codex.exe"

[console]
ui_port = 8001

[tunnel]
# executable = "C:\\path\\to\\tunnel-client.exe"
profile = "codex-bridge"

[github_mcp]
enabled = false
url = "https://api.githubcopilot.com/mcp/x/all"
prefix = "github_"
include = ["*"]
exclude = []
toolsets = []
max_tools = 0

[mcp_events]
enabled = false
# db_path = "D:\\CodexBridgeData\\mcp_events.sqlite3"
# default_ttl_seconds = 3600
# max_ttl_seconds = 86400
# webhook_timeout_seconds = 10
# max_retries = 3

[targets.main-pc]
name = "Main PC"
kind = "local"

[targets.notebook]
name = "Notebook PC"
kind = "remote"
url = "https://notebook.example.test/mcp"
```

Outside managed mode, configuration precedence is:

```text
explicit CLI option > environment variable > config file > built-in default
```

Workflow MCP tools are disabled by default. Configure `[workflow] mcp_permissions` in TOML
or `CODEX_BRIDGE_WORKFLOW_MCP_PERMISSIONS` in the environment. `read` exposes inspection
of saved definitions, runs and debug data. `write` enables definition and debug profile
changes. `execute` enables saved workflow starts. The optional ChatPanelPlus credential remains
limited to `codex_targets`, `codex_threads`, `codex_status` and `codex_wait`. The full MCP
token authenticates the transport. Each Workflow tool also checks its permission.

For a saved strict run, use `workflow_invocations_list` with `workflow_id`, `run_id` and
optional child `execution_id` or `node_pointer`. Pass a returned identity as `invocation`
to `workflow_invocation_get`. Set `include_variables` to request phase variables. These
values can include private run data. `workflow_debug_profiles_list` returns revision metadata
and `workflow_debug_profile_get` reads one profile. `workflow_debug_profile_save` takes
`definition_id`, `definition_revision`, `profile_id`, `expected_revision` (0 for creation),
a stable `mutation_id` and a `change` object. Use `{"action":"import","source":...}` with
the returned PRE or POST source. Saves that exceed the complete profile response budget return
`debug_profile_too_large`. For oversized profiles saved by earlier versions, use
`workflow_debug_profile_metadata` to find the revision and pin keys for targeted edits or removal.
`workflow_execution_preview` uses one exact profile revision and invocation to show a read-only
Single, To, From or Resume plan. HTTP `/ui-api/control/workflow-debug/preview` and MCP share the
same bounded result; preview does not start a worker or write run state.
See the [R2 contract](docs/workflow-design/phases/R2-data-inspector-and-debug-profiles.md)
for the response budget, recovery procedure and matching local UI endpoints.

Strict child Workflow execution is opt-in through `[workflow] strict_runtime_enabled = true` and
`strict_child_workflows_enabled = true`; both defaults are `false`. Agent-bearing child graphs also
require `strict_agent_enabled = true`. The request database v1-to-v2 migration is explicit and is
not run at Bridge startup. See the [D6-I5-C2 integration record](docs/workflow-design/phases/D6-I5C2-production-integration.md)
for the migration command and operational sequence. The prepared I6 pure/Agent recipe and operator
runbook are in [D6-I6 operational preparation](docs/workflow-design/phases/D6-I6-operational-acceptance-preparation.md);
no operational migration or Agent run has been performed by that preparation.

D8 Workflow GUI/MCP work remains formal DRAFT. I0–I6 implementation, I7-A preparation, I7-B limited
operator acceptance, and I7-C local list/GUI fixes are recorded in the [Workflow design index](docs/workflow-design/README.md).
The [I7-B evidence](docs/workflow-design/phases/D8-I7B-live-acceptance-evidence.md) records the
read-only historical check and one pure GUI-started run. The [I7-C record](docs/workflow-design/phases/D8-I7C-list-performance-and-gui-fixes.md)
documents the unverified GUI summary routes and offscreen checks; post-fix Bridge restart dogfood,
MCP live parity, and loaded source SHA confirmation remain outstanding.

`allowed_roots` is required at Bridge startup and every supplied or persisted working directory is
validated as an absolute, existing, canonicalized directory inside one of those roots.

The W7 worktree cleanup CLI checks saved Workflow run evidence, the native Git worktree registration,
the implementation commit and its merge into the selected integration ref. It defaults to a JSON
dry-run; cleanup requires an explicit `--apply` and task id. It keeps local branches and reports
worktrees whose run evidence or untracked files cannot be verified:

```powershell
codex-bridge-worktree-cleanup --repo-root D:\CodexBridge --task-id 925 --task-id 926 --task-id 937 --task-id 938
codex-bridge-worktree-cleanup --repo-root D:\CodexBridge --task-id 937 --apply
```

The operator reconciliation CLI accepts one explicit native D6 workflow/run pair. It defaults to
read-only dry-run and refuses missing, inconsistent, live, or externally uncertain execution proof.
With `--apply`, it records the original terminal evidence and operator identity, writes the verified
failed terminal state, promotes the matching request through the existing CAS writer, then releases
only that run's claim after terminal verification. It does not start or redispatch a workflow:

```powershell
codex-bridge-workflow-reconcile --workflow-id <workflow-id> --run-id <run-id>
codex-bridge-workflow-reconcile --workflow-id <workflow-id> --run-id <run-id> --apply
```

An explicit target configuration must contain exactly one local target. Without target tables,
CodexBridge creates the legacy implicit target `local` named `Local PC`.

Remote targets run a normal CodexBridge instance on the remote machine. Nested routing gateways are
not supported. CodexBridge does not synchronize project files between machines.

### Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `CODEX_BRIDGE_HOST` | `127.0.0.1` | MCP bind address. |
| `CODEX_BRIDGE_PORT` | `8000` | MCP bind port. |
| `CODEX_BRIDGE_UI_PORT` | `8001` | Separate loopback-only UI API port. |
| `CODEX_BRIDGE_ALLOWED_ROOTS` | empty | Required path-separated allowed working roots. |
| `CODEX_BRIDGE_FILE_PUT_DIR` | unset | Optional existing inbox directory for new UTF-8 files written by `file_put`; it must be inside an allowed root. |
| `CODEX_BRIDGE_ALLOWED_HOSTS` | SDK loopback defaults | Exact Host allowlist for MCP transport security. |
| `CODEX_BRIDGE_ALLOWED_ORIGINS` | SDK loopback defaults | Exact browser Origin allowlist. |
| `CODEX_BRIDGE_CODEX_EXECUTABLE` | resolver | Explicit Codex executable name or path. |
| `CODEX_BRIDGE_CONTROL_TOKEN` | unset | Per-launch Console control token; never persisted. |
| `CODEX_BRIDGE_LAN_ENABLED` | `false` | Explicit LAN MCP access; use `bridge.lan_enabled` in managed TOML. |
| `CODEX_BRIDGE_MCP_TOKEN` | unset | Environment-only LAN MCP Bearer token, 32–256 URL-safe ASCII characters. |
| `CODEX_BRIDGE_CPP_MCP_TOKEN` | unset | Optional environment-only ChatPanelPlus token, 32–256 URL-safe ASCII characters; limited to four read-only Codex tools. |
| `CODEX_BRIDGE_TUNNEL_EXECUTABLE` | resolver | Explicit tunnel client path. |
| `CODEX_BRIDGE_TUNNEL_PROFILE` | `codex-bridge` | Existing tunnel profile name. |
| `CODEX_BRIDGE_WAIT_DEFAULT_SECONDS` | `50` | Default `codex_wait` long-poll duration. |
| `CODEX_BRIDGE_WAIT_MAX_SECONDS` | `55` | Maximum configured long-poll duration. |
| `CODEX_BRIDGE_SHUTDOWN_GRACE_SECONDS` | `3` | App Server shutdown grace period. |
| `CODEX_BRIDGE_GITHUB_MCP_ENABLED` | `false` | Enable the GitHub Remote MCP mount. |
| `CODEX_BRIDGE_GITHUB_MCP_URL` | `https://api.githubcopilot.com/mcp/x/all` | GitHub Remote MCP endpoint. |
| `CODEX_BRIDGE_GITHUB_MCP_PREFIX` | `github_` | Prefix for exposed upstream tools. |
| `CODEX_BRIDGE_GITHUB_MCP_INCLUDE` | `*` | Included upstream tool-name globs. |
| `CODEX_BRIDGE_GITHUB_MCP_EXCLUDE` | empty | Excluded upstream tool-name globs. |
| `CODEX_BRIDGE_GITHUB_MCP_TOOLSETS` | empty | Optional `X-MCP-Toolsets` value. |
| `CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS` | `0` | Maximum exposed upstream tools; `0` means unlimited. |
| `CODEX_BRIDGE_GITHUB_PAT` | unset | Dedicated GitHub bearer token; environment-only. |
| `CODEX_BRIDGE_WORKFLOW_MCP_PERMISSIONS` | empty | Comma-separated Workflow MCP permissions: `read`, `write`, or `execute`. |
| `CODEX_BRIDGE_MCP_EVENTS_ENABLED` | `false` | Enable MCP Events webhook subscriptions. |
| `CODEX_BRIDGE_MCP_EVENTS_DB_PATH` | user data directory | SQLite path for subscriptions and the webhook outbox. |
| `CODEX_BRIDGE_MCP_EVENTS_DEFAULT_TTL_SECONDS` | `3600` | Subscription lifetime when `ttlMs` is omitted or null. |
| `CODEX_BRIDGE_MCP_EVENTS_MAX_TTL_SECONDS` | `86400` | Maximum subscription lifetime. |
| `CODEX_BRIDGE_MCP_EVENTS_WEBHOOK_TIMEOUT_SECONDS` | `10` | Callback verification and delivery timeout. |
| `CODEX_BRIDGE_MCP_EVENTS_MAX_RETRIES` | `3` | Maximum retries after the initial webhook attempt. |
| `CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN` | unset | Optional local shared key for MCP Events subscriptions; at least 32 printable ASCII characters. |

The config file intentionally does not accept API keys, runtime control tokens, GitHub MCP PATs, or
the MCP Events local authentication token.

### Tunnel profile migration

The `[tunnel]` section can describe a Tunnel client v1 profile. `config.example.toml` shows the
supported fields. Keep API keys and other Tunnel secrets outside TOML, then reference them with
`env:VARIABLE_NAME` or `file:path` values. When the profile settings are present, Console writes
`.runtime/tunnel-profile.yaml` beside the active config (or under `tunnel.profile_dir`), asks the
configured Tunnel client to validate the staged file, and atomically installs it only after
validation succeeds. Tunnel `doctor` and `run` use that same explicit profile file. If generation or
validation fails, the prior generated file stays in place and Console does not fall back to a named
default profile. A config containing only the legacy `tunnel.profile` name continues to use that
named profile until it is manually migrated.

To migrate an existing profile, review its current non-secret connection values and add the
equivalent supported values to your local TOML file. Put credentials in an environment variable or
protected file and reference them from the profile settings. Review the TOML and generated profile
before starting the Tunnel. CodexBridge does not import, change, or migrate an existing Tunnel
identity, credentials, or profile automatically.

Use **Settings → Open settings file** or **Open settings folder** to edit the active file. **Reload
settings** validates it and reports changes that need a restart; it leaves the current Bridge,
Tunnel, drafts, history, and Codex turns running. Choose **Restart Console to apply pending
settings…** and confirm only when you are ready to stop Console-managed Bridge and Tunnel processes.
That restart may interrupt active Codex work. Opening or reloading settings never restarts a process.

### Native file, Git, and inbox tools

The MCP endpoint exposes bounded `file_read`, `directory_list`, and `file_search` tools for paths
inside `allowed_roots`. File reads and content searches accept UTF-8 text and report when a size,
line, time, or result limit truncates the response. `git_status` and `git_diff` run read-only Git
queries in an allowed repository; `git_diff` excludes untracked file contents. The fixed
`command_execute_probe` runs only `git --version` and reports its bounded output, exit code, and
timeout state.

`file_put` is disabled unless `CODEX_BRIDGE_FILE_PUT_DIR` or `[bridge].file_put_dir` names an
existing inbox directory inside `allowed_roots`. It creates one new UTF-8 file of at most 1 MiB and
never replaces an existing file. The inbox must be used as a transfer destination only: CodexBridge
does not execute, import, or automatically consume files written there. Review and move a transferred
file yourself when it is ready for another workflow.

These tools are available to MCP clients that can reach the existing `/mcp` endpoint. Allowed roots
bound file and Git access, and the configured inbox bounds writes. Host and Origin allowlists protect
the HTTP transport boundary. The full MCP token authenticates existing clients; the optional
ChatPanelPlus token grants only `codex_targets`, `codex_threads`, `codex_status`, and `codex_wait`.
Keep the endpoint reachable only from clients you trust.

### MCP Events webhooks

MCP Events can notify a webhook when a local Codex turn reaches `completed`, `failed`, or
`interrupted`. The initial event is `codex.turn.finished`. It contains the configured local target
ID, native thread and turn IDs, and terminal status. It does not start another Codex turn; ChatGPT
Work controls any follow-up action. Events are disabled by default. Enable them with
`[mcp_events] enabled = true` or `CODEX_BRIDGE_MCP_EVENTS_ENABLED=true`. When disabled, CodexBridge
does not advertise or register Events methods, initialize the Events database, or start its worker.

Subscriptions use `events/list`, `events/subscribe`, and `events/unsubscribe`. A subscription first
sends a signed verification challenge to its HTTPS callback. CodexBridge accepts public callback
addresses, pins the validated DNS address for each request, verifies TLS against the URL hostname,
and does not follow redirects. Deliveries use Standard Webhooks HMAC-SHA256 signatures. Failed
deliveries are retried up to three times after the initial attempt with 5, 15, and 45 second backoff
(a valid `Retry-After` is honored for HTTP 429). Delivery is at least once, so receivers should
deduplicate by `eventId`. Subscriptions default to one hour, have a minimum of one minute, and can
last at most one day. Cursor replay is not supported.

The default database is `%LOCALAPPDATA%\CodexBridge\mcp_events.sqlite3` on Windows and
`$XDG_STATE_HOME/CodexBridge/mcp_events.sqlite3` on other platforms (or
`~/.local/state/CodexBridge/mcp_events.sqlite3` when `XDG_STATE_HOME` is unset). Set
`CODEX_BRIDGE_MCP_EVENTS_DB_PATH` or `db_path` under `[mcp_events]` to choose another location.

Creating or removing a subscription requires a verified authenticated principal in the MCP request
context. When Events are enabled and `CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN` is set, CodexBridge
checks the `X-CodexBridge-Event-Auth` request header with a constant-time comparison and assigns the
fixed local principal `local-tunnel-owner` only when the values match. Missing or mismatched headers
remain unauthenticated, so `events/subscribe` and `events/unsubscribe` return `-32024 Forbidden`.
The shared key is optional and is read only from the environment; it is not accepted in TOML.
CodexBridge does not implement OAuth or treat tunnel presence, localhost, client metadata, or the
Console control token as identity. ChatGPT Work event subscription and delivery have not been
verified end to end.

This first version monitors local targets only. It does not replay events from before subscription,
invoke a model, or include prompts, reasoning, logs, diffs, file contents, or credentials in event
payloads. Use `codex_status` or `codex_threads` for additional turn information.

## Connecting through a tunnel

CodexBridge does not create or configure tunnel identities. Configure the tunnel separately, then
point it at the local MCP listener.

MCP SDK v2 enables DNS-rebinding protection. A request arriving through a tunnel uses the tunnel's
`Host` header, so the runtime hostname must be explicitly allowed. For example:

```powershell
$env:CODEX_BRIDGE_ALLOWED_HOSTS = 'your-tunnel.example.com,your-tunnel.example.com:*'
$env:CODEX_BRIDGE_ALLOWED_ORIGINS = 'https://your-chat-origin.example.com'
```

Use only the real host and origin values from your deployment. Do not commit tunnel hostnames,
tokens, credentials, or identities.

### Authenticated LAN MCP / Chrome extensions

LAN access reuses the existing Streamable HTTP `/mcp` endpoint and configured `bridge.port`.
The UI API stays on loopback at `console.ui_port`. There is no active-threads REST endpoint.
Default loopback configuration remains unchanged. To opt in, adapt these non-secret settings:

```toml
[bridge]
host = "0.0.0.0" # or this PC's LAN IP
lan_enabled = true
# Keep your existing port and allowed_roots values.
allowed_hosts = ["192.168.1.10:*", "127.0.0.1:*", "localhost:*", "[::1]:*"]
allowed_origins = ["chrome-extension://REPLACE_WITH_EXTENSION_ID"]
```

Keep any existing Tunnel Host/Origin entries in these lists. Supply `CODEX_BRIDGE_MCP_TOKEN`
to the Bridge process environment (and the Console parent environment when Console launches it).
Optionally supply a distinct `CODEX_BRIDGE_CPP_MCP_TOKEN` to limit ChatPanelPlus to the read-only
tools `codex_targets`, `codex_threads`, `codex_status`, and `codex_wait`.
LAN enablement without a token is rejected; secrets are excluded from configuration repr, HTTP
errors, and request-observation logs. Each non-loopback request requires `Authorization: Bearer
<token>`; missing, malformed, duplicate, or incorrect credentials receive HTTP 401 with
`WWW-Authenticate: Bearer`. The existing token grants the full MCP catalog. The distinct
ChatPanelPlus token lists and permits only those four read-only tools. It rejects all other tools,
including `codex_start` and `codex_continue`, at the router entry. Loopback clients without
Authorization retain legacy access, while an explicitly supplied invalid Authorization is rejected.
HTTP does not encrypt the token.

Actual loopback socket peers remain exempt for existing local clients and the local Tunnel
forwarder. The Tunnel retains responsibility for its own remote authentication. Forwarded headers
do not grant this exemption: the bundled Uvicorn runner uses `proxy_headers=False`. Custom ASGI
hosting must likewise preserve the actual socket peer rather than overwrite it from forwarded
headers. Host and Origin validation still runs after authentication. CORS allows only exact
configured origins, GET/POST/DELETE, and the MCP/authentication headers; it exposes
`Mcp-Session-Id` and `Mcp-Protocol-Version`. No wildcard origin is introduced. OPTIONS preflight
needs no token, but cannot perform MCP operations.

ChatPanelPlus should connect from its Manifest V3 background service worker, with the actual
LAN host in `host_permissions` (for example `http://192.168.1.10/*`) and the runtime endpoint URL
`http://192.168.1.10:<bridge.port>/mcp`. Content-script requests have different cross-origin
restrictions. See Chrome's [network-request documentation](https://developer.chrome.com/docs/extensions/develop/concepts/network-requests)
and [service-worker lifecycle](https://developer.chrome.com/docs/extensions/develop/concepts/service-workers/lifecycle).
The client must handle JSON and SSE responses, negotiate `initialize`, send
`notifications/initialized`, then use `tools/list` and `tools/call`. Preserve the returned session
ID when present and the negotiated protocol-version header on subsequent requests. Pass the
Bearer token on POST/GET/DELETE, and allowlist the extension's exact Origin if Chrome sends one.
The local protocol tests exercised a Chrome-extension Origin, Authorization, CORS preflight,
session headers, and protocol negotiation; an actual Chrome extension and a separate LAN PC have
not been tested. Browser host-permission grants and any browser/OS local-network restrictions
remain manual verification items. No ChatPanelPlus files are changed here.

When a session expires, returns 404, or the service worker/Bridge restarts, initialize a fresh MCP
session before further calls. A client may refresh observations; it must never replay a previous
start/continue/steer operation automatically. Monitoring and session initialization do not create
Codex turns. `codex_start` and `codex_continue` use the existing paths only for an explicit user
instruction. Automatic reconnect logic for a Chrome extension is outside this repository.

`codex_threads` keeps its existing pagination and adds `current_execution`, cached `last_turn`,
and `needs_attention` to each row. `external_threads` additionally lists allowed-root external
unmatched-start estimates that may be absent from the current App Server page;
`external_execution` gives scanner state (`initializing`, `ready`, `stale`, `unavailable`), source,
and observation time. Managed active/approval/input states take precedence. External estimates
use `state=estimated_running`, `evidence=inferred`, `source=rollout_unmatched_start`, and
`reason=unmatched_start_not_liveness`; they do not prove process liveness. No estimate means
`unknown`, including initial scan, stale/unavailable observation, and `not_loaded`. The unresolved
#111 restart-detection report remains unresolved; this API exposes the existing heuristic.

`codex_threads(running_only=true)` is a bounded all-running view for the local target. It returns
the `threads` rows for IDs the Bridge currently recognizes as running: managed turns with live
`in_progress`, `needs_approval`, or `needs_input` observations, plus external `estimated_running`
observations and active Native Task / Workflow root rows. It does not infer running state from
`last_turn` alone. The Bridge reads metadata only for known native IDs, applies the same cwd
allowlist and output sanitization, and preserves the separate native, Native Task, and Workflow
root categories, each capped at 100 rows (300 total). The `limit` input is still accepted only in
the range 1–100, but it is not a page size and does not cap `running_only` results; this lets callers
use the same request regardless of their normal thread-list page size. When the native backend
returns 100 rows, or a virtual category has more than 100 candidates, the response returns known
rows with `overflow: true`, `truncated: true`, and
`overflow_reason: "running_threads_limit_reached"`. `next_cursor` remains null because this view
does not support paging; overflow means additional rows may exist. `thread_id`,
`include_history=true`, and a non-null `cursor` cannot be combined with local `running_only=true`.
No App Server-wide scan or exact total is provided, so this view can omit a thread that is running
but not present in Bridge's current observations. Metadata read failures are isolated per candidate;
a managed candidate can fall back to its validated live Bridge state, while an unconfirmed candidate
is not promoted to running. With the default `running_only=false`, the existing user-selected
`limit`, cursor pagination, and single-thread/history behavior remain in effect. Remote targets
continue to receive the caller's existing `limit` and cursor arguments and
retain their upstream pagination behavior; a remote that does not support `running_only=true`
returns its normal safe upstream tool error.

`codex_status(thread_id)` returns the same separate `current_execution` plus #124 `last_turn`
and attention fields. An external estimate can coexist with an older persisted terminal result.
List calls do not read every thread's history: unobserved `last_turn` is `unknown`; request an
individual status to populate its cached persisted outcome. Read the final assistant answer from
`codex_threads(thread_id, include_history=true)` within the existing history availability limits.
For paginated threads this returns one bounded turn page and one bounded item page per turn.
Top-level `next_cursor` and `backwards_cursor` page turns; `truncated` is true when more turns or
items remain. Each turn exposes `items_next_cursor` and `items_backwards_cursor` when its item
history has more pages. Legacy thread history retains its existing response shape. Console combines
the running view with its normal thread-list page and offers cursor-based loading for additional
normal pages. The last-turn observation time describes its evidence, not guaranteed current
external activity.

One Bridge-owned scanner reuses the existing incremental JSONL parser. Console's normal entry
does not start another scanner. The existing global UI SSE stream sends the initial cached
snapshot, then changes with up to one second of delivery delay after a scan. The scanner's
one-second interval plus this check can yield approximately two seconds plus scan time from a
log event to display; cold initial scans can take longer. Existing ten-second thread polling
provides a snapshot fallback without extra history reads. SSE reconnect sends the cache again;
disconnect clears Console's external estimate overlay. With Bridge unreachable, the Console
does not scan independently or claim current external execution. A cache older than five seconds
is marked stale and its estimates are withheld until a completed scan. The optional injected Qt
monitor remains available for existing tests/standalone callers.

When MCP Events are enabled and the shared key is configured, `tunnel-client` can attach the fixed
header using `mcp.extra_headers` or `MCP_EXTRA_HEADERS`:

```ini
MCP_EXTRA_HEADERS=X-CodexBridge-Event-Auth: env:CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN
```

The Bridge and Tunnel processes must each have the same shared key available in their environments.
Loading it from a `.env` file in the Bridge process does not automatically pass it to a separately
started Tunnel process. A client-forwarded header can override the Tunnel's fixed header; the
request is authenticated only when the resulting header exactly matches the Bridge's shared key.
CodexBridge does not change the Tunnel profile automatically.

## Native MCP tools

The current ChatGPT-visible native catalog contains **16 tools** before optional Remote MCP mounts:

- 10 Codex control/observation tools
- 1 MCP Apps setup tool
- 5 bounded MCP diagnostic probes

The setup App also exposes two App-only helper tools used internally by the UI; those are not normal
LLM-facing tools.

### Codex control and observation

| Tool | Purpose |
| --- | --- |
| `codex_targets` | List configured execution targets and best-effort availability. |
| `codex_start` | Start a Codex thread/turn with optional target, model, reasoning effort, and sandbox mode. |
| `codex_continue` | Start a new turn on an existing thread, resuming it when necessary. |
| `codex_wait` | Long-poll one turn without creating another turn. |
| `codex_steer` | Send additional input to the expected active turn. |
| `codex_approval` | Resolve one pending command/file/permission approval. |
| `codex_user_input` | Resolve one pending Codex user-input request. |
| `codex_interrupt` | Request interruption of an active turn. |
| `codex_threads` | List threads, optionally showing only threads the Bridge currently recognizes as running, or read one sanitized thread/history view. |
| `codex_status` | Read the current safe turn state and recent normalized activity. |

Normalized turn states are `in_progress`, `needs_approval`, `needs_input`, `completed`,
`interrupted`, and `failed`.

`codex_status` and `/ui-api/threads/{id}/status` also return `last_turn` independently of
the existing `state` and `turn_id`. In particular, `state: not_loaded` describes this App
Server's observation, not successful turn completion. `last_turn` contains `turn_id`,
`status` (`completed`, `failed`, `interrupted`, `in_progress`, or `unknown`), `observed_at`
(ISO timestamp or null), `reason`, `category`, `evidence` (`live`, `persisted`, or `inferred`),
and `needs_attention`; the latter is also available at the top level.
`observed_at` uses the source event time when available, otherwise the time a saved
turn was read; it does not claim that execution ended at the read time.

Live turn observations take precedence. When no turn is known locally, the bridge reads
cwd-validated saved history, using the rollout if turn history is unavailable. Saved
`inProgress` is reported as `unknown` / `unconfirmed_execution`, since it cannot establish
current execution in another process. Missing history alone does not require attention.
Reasons distinguish `completed`, `user_stop`, `turn_failed`, `retrying`, `needs_approval`,
`needs_input`, `running`, `connection_lost`, `unconfirmed_execution`, `history_unavailable`,
and `unknown` (including an interruption whose cause is unavailable). A lost transport
does not establish a failed turn in `last_turn`, even if the legacy `state` reports
`failed`. Stop is identified only when explicitly observed; after restart, an interruption
without a saved reason remains unknown. These reads never resume, continue, or resend a
turn. Saved observations are cached for five seconds and survive transient empty reads
within the process; after restart they are recovered again from saved history.

### MCP Apps setup

| Tool | Purpose |
| --- | --- |
| `codex_setup` | Open/describe the target, model, reasoning, and access-mode setup flow. |

When the client advertises MCP Apps support, `codex_setup` can render the bundled setup UI. The UI
revalidates the selected target/model/reasoning/access combination on the server before confirming
it. Access defaults to `Default` (`inherit`).

### Diagnostic probes

| Tool | Purpose |
| --- | --- |
| `mcp_tasks_probe` | Report protocol version and advertised Tasks capabilities. |
| `mcp_long_wait_probe` | Hold one MCP tool call for a bounded interval without invoking Codex. |
| `mcp_long_wait_progress_probe` | Attempt bounded MCP progress reporting during a wait. |
| `mcp_progress_token_probe` | Report safe progress-token/client-capability metadata. |
| `mcp_request_headers_probe` | Report only allowlisted MCP routing headers and comparisons. |

The probes intentionally avoid returning raw credentials, cookies, authorization headers, session
IDs, or arbitrary metadata values.

## Recommended Codex workflow

1. Call `codex_start` with an allowed absolute `cwd` and a complete task prompt. Optionally set
   `sandbox_mode="danger-full-access"` when the thread needs Full Access.
2. Call `codex_wait` with the returned `thread_id` and `turn_id`.
3. If the result is `needs_approval`, inspect `pending_request` and call `codex_approval` with an
   explicit decision.
4. If the result is `needs_input`, answer the supplied question IDs through `codex_user_input`.
5. Continue calling `codex_wait` until the turn becomes terminal.
6. Use `codex_steer` only for a running-turn correction and `codex_interrupt` when it must stop.
7. Use `codex_status` for read-only observation.

Repeating `codex_wait` with the same IDs is expected and does not create a new Codex turn.

After a bridge restart, `codex_continue` can resume a persisted native Codex thread after its stored
working directory passes the same allowed-root validation.

## Full Access

`codex_start` accepts `sandbox_mode="inherit"` or `sandbox_mode="danger-full-access"`. The default
is `inherit`, which leaves the sandbox setting to Codex. Full Access selects Codex's
`danger-full-access` sandbox mode for that new thread. It does not disable or change the Codex
approval policy; approvals remain active according to that policy.

The configured `allowed_roots` check remains in force for the thread's working directory. It limits
which `cwd` CodexBridge can start or resume and is independent of the sandbox mode used after the
thread starts.

## Approval and data boundaries

Pending Codex approval and user-input requests are kept only in process memory. Approval decisions
use the closed schema supported by the App Server; CodexBridge intentionally provides no arbitrary
approval JSON passthrough and no automatic approval.

History and status responses are sanitized. Reasoning items and unknown item types are omitted,
text is bounded, command output and complete file diffs are not exposed through history, tool
arguments/results are not copied into history, and file/image paths are reduced to safe
allowed-root-relative display paths when possible.

The bridge logs lifecycle/state metadata rather than prompts, credentials, raw chain-of-thought, or
complete environment dumps.

## GitHub Remote MCP mount

When enabled, CodexBridge connects to the configured GitHub Remote MCP endpoint, optionally sends
the configured `X-MCP-Toolsets` header, fetches all `tools/list` pages, applies:

```text
include
  -> exclude
  -> stable name sort
  -> max_tools
```

and publishes the resulting tools with the configured prefix in the same MCP namespace as the
native tools.

The remote catalog is fixed for the process lifetime. A later upstream disconnect does not silently
remove tools from the catalog. Communication failures are surfaced explicitly, and a request with an
unknown outcome is not automatically retried.

The GitHub PAT is accepted only through `CODEX_BRIDGE_GITHUB_PAT`; it is never read from TOML,
logged, or returned by tools.

## Desktop Console

The optional PySide6 Console is the recommended daily entry point on Windows.

It provides:

- Bridge, App Server, tunnel, and Codex status.
- Thread list, sanitized thread history, and recent Activity.
- Live SSE activity updates from the loopback-only UI API.
- Detection of local Codex installations.
- Start/Stop/Restart for a Bridge launched by the current Console session.
- Start/Stop/Restart for a tunnel launched by the current Console session.
- System-tray integration.
- Codex usage display.
- Usage History with 7-day, 1-month, 1-year, and custom ranges.
- 5-hour and weekly remaining-percentage series.
- Confirmed weekly-reset candidate markers/history.
- CSV export for the selected usage-history range.
- Review and resolve pending approvals for a Bridge started by this Console, using the same approval
  handling as the `codex_approval` MCP tool.

Usage snapshots are stored locally in SQLite. On Windows the default location is under
`%LOCALAPPDATA%\CodexBridge\usage-history.sqlite3`; on other platforms it follows
`XDG_STATE_HOME` or `~/.local/state`.

The Console never takes ownership of an already-running external Bridge. Lifecycle controls remain
disabled for external Bridge processes. Pending approval details can be viewed, but approval
controls are unavailable without the Console-owned control token; resolve those requests through an
MCP client instead.

The local UI API stays bound to `127.0.0.1` and is never exposed through the MCP tunnel.

### Console view selection and recovery

The Windows package starts the V2 Console when `console/ui_version` has no saved value. A valid
saved `v1` or `v2` choice remains in effect after an update; an invalid saved value falls back to
V1.

Use `CodexBridge.exe --ui-version v1` to start V1 for one launch when the V2 view cannot be used.
The `--ui-version` command-line option overrides the saved choice for that launch and does not
change the setting. To change the saved choice, open **Settings > Screen version**, select the other
view, and confirm the restart. The changed version is saved for later launches, and the restart
removes an earlier one-launch `--ui-version` override.

V1 remains a supported fallback for existing users and V2 view recovery. Shared runtime and
configuration fixes continue to apply to both views; V2-specific interface work does not promise
full feature parity in V1.

Changing the view restarts the Console and follows its existing shutdown contract. Exit stops only
Bridge and tunnel processes started by that Console session through their existing shutdown paths;
external processes remain external. A view switch does not guarantee an interruption-free transition
for a Console-managed runtime. If a defect affects shared runtime or configuration behavior, restore
the previous known-good Windows package; selecting V1 only changes the view.

See the [UI8 V2 default acceptance record](docs/ui8-v2-default-acceptance.md) for the Windows
verification evidence and current limitations.

## Windows packaged app

A Windows build can be produced with:

```powershell
uv sync --extra dev --extra console --extra package
.\scripts\build_windows.ps1
```

The build creates:

```text
dist\CodexBridge\
dist\CodexBridge-windows.zip
```

The PyInstaller package uses `onedir` + windowed mode. It includes the CodexBridge application
icon and the bundled MCP Apps setup HTML resource.

It does **not** include:

- Codex CLI
- Codex authentication
- GitHub PATs
- tunnel credentials or identities
- user configuration
- project working files

The target machine therefore still needs an authenticated Codex CLI and any separately configured
tunnel client/profile that you intend to use.

## Shutdown behavior

Console Exit follows one bounded shutdown path. It stops only Console-owned tunnel/Bridge processes
and never takes over an external Bridge. Bridge shutdown requests use the loopback-only authenticated
control API with a fresh per-launch token.

Normal cleanup is graceful and bounded. CodexBridge does not perform automatic taskkill/PID-kill
fallbacks for Bridge control failures.

Stopping or restarting a Bridge can interrupt active Codex turns.

## Security assumptions and limitations

- CodexBridge is single-user/local-use software; it has no authentication database or multi-user
  isolation.
- The allowed-root policy is an additional bridge boundary, not a replacement for Codex sandbox and
  approval policy.
- Working directories are canonicalized and checked against configured allowed roots.
- The UI API is loopback-only.
- The MCP listener defaults to loopback and must be explicitly exposed through your own tunnel or
  reverse proxy for remote clients.
- No secrets belong in repository configuration.
- GitHub PATs are environment-only.
- Runtime control tokens are generated per Console launch and are not persisted.
- State such as pending approvals remains process-local; native Codex persistence is used for thread
  resume after restart.
- One App Server process serves all local threads.
- Automatic approval, arbitrary shell/filesystem/Git bridge tools, multi-user tenancy, a durable job
  queue, automatic rollback, and complete hard-crash recovery are out of scope for v0.1.

## Tests

Normal tests use fake streams/processes and do not invoke real Codex. On Windows, the wrapper is the
recommended pytest entry point; it allocates and retains a unique short basetemp under the OS temp
directory. Sync the locked test environment once when setting it up or after updating the checkout:

```powershell
uv sync --locked --no-default-groups --extra dev --extra console --extra workflows
.\scripts\test_windows.ps1 -PytestArgs @('-q')
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy src
uv run --no-sync python -m compileall -q src tests scripts
```

The wrapper retains each pytest basetemp so failed runs can be inspected; these directories can
accumulate under the OS temp directory. Ordinary `uv run pytest -q` remains available without the
wrapper.

For a small focused selection, xdist is opt-in and can use two workers:

```powershell
.\scripts\test_windows.ps1 -Workers 2 -PytestArgs @(
  'tests/test_workflow_d6_i1a_child_graph.py::test_static_dag_resolves_shared_revision_once_and_serializes_deterministically',
  'tests/test_workflow_d6_i4_projection.py::test_projection_rereads_a_live_cross_database_child_publication_race_once',
  '-q'
)
```

`-Workers` accepts 2, 4, or 8. The wrapper owns `--basetemp`, `-n`/`--numprocesses`, and `--dist`;
passing those options through `-PytestArgs` is rejected with exit code 2. Pass test files, node IDs,
and other pytest flags through `-PytestArgs`. The P2-C 11-node profile was fastest with eight
workers; smaller selections should use fewer workers. Details are in
[the P2-C pytest parallel profile](docs/workflow-design/phases/workflow-perf-P2C-pytest-parallel.md).

The explicit real integration smoke test uses a temporary workspace:

```powershell
uv run python scripts/integration_smoke.py
```

It exercises App Server startup, a temporary file task, completion, continuation, shutdown/restart,
native-thread resume, and running-turn steer without targeting the CodexBridge source repository.

## Development notes

The repository contains historical design/specification documents under `docs/superpowers/`. Those
documents describe the implementation phases that led to the current code and may contain historical
scope statements. The current README and source code should be treated as the user-facing v0.1
description.

The project intentionally wraps Codex App Server rather than `codex mcp-server`, because the latter
does not currently expose the bounded polling, approval/input forwarding, interruption,
thread/history, and running-turn steering controls required by CodexBridge.

## License

MIT. See [LICENSE](LICENSE).
