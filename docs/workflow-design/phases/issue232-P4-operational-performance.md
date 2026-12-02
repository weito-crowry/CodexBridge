# Issue #232 P4 実機 single-run 性能検証

Date: 2026-12-02

Initial preflight status: **BLOCKED before fixture creation and run start**; see the latest authenticated attempt below.

## 初回preflight結果 (2026-12-02)

P4の実Agent single-runは開始していない。現在のBridgeは応答しstrict runtimeも有効だが、Workflow定義保存・実行の正規権限が公開されていない。指定どおり認証や設定を迂回せず、fixture作成、definition保存、run開始を行わずに停止した。

## 読み取り確認

| 項目 | 観測 |
| --- | --- |
| Repository branch / HEAD | `codex/issue232-checkpoint-profiling` / `6f6f9b86ee0ddfcd32496b39192a7e2c39f0c584` |
| `origin/dev` | `11a841e7eabd0a94c0681615d6b6c4178286b8a8` |
| 起動中Bridge | このcheckoutの`.venv` entry pointから起動したPython process。listen PID 21360、起動時刻 2026-12-02 05:39 JST。import解決先はcheckoutの`src/codex_bridge`。process起動前のHEADと作業treeは一致していた。 |
| Local target | CodexBridge target `local`: `available=true` |
| Local API | `GET /healthz` と `GET /ui-api/status` はHTTP 200。statusは`bridge=ready`, `app_server=ready`, loopback port 18001。 |
| Strict flags | `strict_runtime_enabled=true`, `strict_codex_jobs_enabled=true`, `strict_agent_enabled=true` |
| Allowed roots | 設定上8件。すべて既存directoryかつ書込可能。パスはこの資料に記録しない。fixtureは作成していない。 |
| Workflow MCP権限 | 選択中configの`workflow.mcp_permissions`は空配列。ライブMCPのread-only `initialize` と `tools/list` はHTTP 200、72 toolsを返し、Workflow toolは0件。 |
| Console Control API | BridgeはConsoleではなく`uv run --no-sync codex-bridge`経由で起動している。今回の実行shellでは`CODEX_BRIDGE_CONTROL_TOKEN`が未設定。`GET /ui-api/control/workflow-definitions?limit=1`は404。Workflow Control routesはcontrol tokenが設定された場合のみmountされる実装を確認した。 |

MCPの問い合わせはloopback上の既存Streamable HTTP `/mcp`に対するread-only `tools/list`のみ。サーバー実装のloopback既定認証をそのまま利用し、tokenの生成・抽出・変更や別認証経路への切替はしていない。`workflow.mcp_permissions`が空のため、ライブMCPにも定義・実行toolは現れなかった。

Strict flagsとlocal target availabilityだけでは、保存definitionの作成とrun開始権限を満たさない。ユーザー報告のとおりConsoleを閉じてBridgeを直接起動した後にConsoleを開く経路では、現時点でWorkflow Control APIを利用できない。起動障害は#117関連の別件として残し、ここでは修正・再起動していない。

## 初回preflightで実行しなかった項目

- 新しい専用fixtureの作成、baseline unittest/hash取得
- 新しいsaved definitionの登録
- 一意client request IDを使ったrun start
- DBOS operation、worker readiness、Agent dispatch/turn、terminal resultの観測
- P4後のfixture diff・test hash・independent unittest確認

従って本P4ではworkflow ID、run ID、Agent thread/turn ID、operation数・時間値は発生していない。性能改善の実機確認・比較結論は**未実施**である。前回accepted I6 runの200 operations、暫定92 `ows7c1_` operations median 19.697s、review完了からrepair開始まで20m57.950sは、[I6 operational evidence](D5-I6-operational-acceptance-evidence.md)に記録された別runの参考値であり、本P4の結果へ混ぜない。

## 次に必要な正規操作

P4を再開するには、実行主体が既存の正規経路でWorkflow definition保存とrun開始の権限を持つBridge sessionを用意する必要がある。現状のUI Control API経路ならConsole管理起動で有効なcontrol tokenが使える状態が必要。MCP経路を使う場合は、BridgeがWorkflowの必要権限を公開している必要がある。今回の作業では設定変更、token発行、Bridge/Console再起動を行っていない。権限が確認された同一single-runを用いてからI6比較を行う。

## 検証・変更範囲

read-only preflightのみ実施。Product code、設定、運用state、worker、既存run、他threadは変更していない。fixture、saved definition、workflow run、Agent invocationはいずれも作成していない。P3の#221起動・terminal projection未解決事項は別件のまま。

## 2026-12-02 P4 resume preflight

The earlier **BLOCKED before fixture creation and run start** record above is
retained as the 2026-12-02 preflight at commit
`37045196505324d54c6f54dffd2ac9a82d7db3c1`. This follow-up observed a
Console-managed slow launch, but did not start a P4 Workflow run.

### Runtime observation

The operator reported the Console-managed restart on checkout commit
`98fdd205a0878dea563f7ea7eb2723d6e2ffab44`; the local checkout HEAD matches.
The CodexBridge local target returned `available=true`. See the [#117 restart
observation](issue117-console-slow-startup-fix.md) for the safe event evidence.
Console PID `14616`, launch generation `1`, recorded
soft timeout at `2026-12-01T23:53:49.540244Z` and late-ready at
`23:54:01.079292Z`. The associated Bridge process PID `23256` was created at
the launch second and currently owns loopback ports 18000/18001. The Console
launch records did not include `bridge_pid`; association is based on the
same-second process creation, Bridge `server.start` record, listener ownership
and current health/status response. No post-launch shutdown/restart event was
observed. The read-only UI API reported health `ok`, Bridge `ready`, and App
Server `ready`.

### Run authorization status

The authenticated Workflow definition/run API was not exercised. The enabled
CodexBridge MCP tool surface provides target availability but no Workflow
definition or run operation. Inspecting the in-process Console control path was
blocked by the Computer Use tool response `Computer Use was not approved to use
python`. The source requires the existing Console control token for these
routes. No token was read or exposed, no unauthenticated Control API request was
sent, and no substitute authentication path was used.

Accordingly, no fixture or baseline copy was created, no saved definition or
client request was created, and no start POST was sent. No workflow/run IDs,
DBOS operations, Agent dispatches, thread/turn IDs, or new performance values
exist for this follow-up. The accepted I6 200-operation run remains the only
operational comparison; the P3 fake run remains separate. P4 is still blocked
at authenticated run initiation by this session's available tool surface. This
does not establish a defect in the now-ready Console Control API. No product
code, runtime configuration, worker, state, or other run was changed.

## 2026-12-02 authenticated P4 attempt

### Outcome

The operator entered the existing Control API token through the visible
PowerShell `SecureString` prompt. The helper used it only in memory for the
normal authenticated local API calls; no token value was read into chat, saved,
or written to logs.

| Stage | Result | Duration |
| --- | --- | ---: |
| Definition validation | HTTP 200 | 263.5 ms |
| Definition create | HTTP 201, revision 1 | 448.2 ms |
| Definition GET | HTTP 200; source and contract matched the submitted definition | 183.5 ms |
| Start | HTTP 409, `workflow_capacity_reached` | 35,109.5 ms |

The first helper stopped after validation succeeded because of a metadata
update exception (`SetValueInvocationException`). The continuation helper
recorded the prior HTTP 200 and did not resend validation. It created and read
back the definition, then sent the start POST exactly once. The response
contained no workflow or run ID. A read-only lookup for that exact client
request ID in the request ledger returned no row. No POST was retried, no run
was admitted, and no Agent or DBOS operation started. The capacity condition's
other occupants were not inspected.

The unique request and definition identifiers are omitted from this tracked
evidence. The non-secret local helper record remains the source for correlating
this attempt.

### Independent fixture check

The dedicated fixture remained at baseline commit
`c69f31100f8492a3578655a1bf146537539d8951`, with a clean working tree. The
`tests/test_bounds.py` SHA-256 before and after the check was
`d53f83155f3b179fb31a48d9b2140208a5431cac00f0d25c3ac821986ba25f45`.
Using the fixture's existing uv environment (Python 3.14.10),
`uv run --no-sync python -m unittest discover -s tests -v` ran five tests:
three passed and the expected lower- and upper-bound acceptance tests failed
against the pre-repair baseline. Post-run fixture `git diff --check` exited 0.
This is baseline verification only; the fixture was not repaired or otherwise
changed because the workflow did not start.

### Performance comparison and scope

This attempt produced no workflow ID, run ID, DBOS operations, worker timing,
Agent dispatch, thread/turn ID, business verdict, or end-to-end workflow
duration. The 35.1-second start response is API admission latency, not a D5
checkpoint or Agent measurement. The accepted I6 reference remains the separate
200-operation run; its interim 92 `ows7c1_` operations had a 19.697-second
median, and review completion to second repair start was 20m57.950s. Those I6
values are not comparable to this rejected start. See [I6 operational
evidence](D5-I6-operational-acceptance-evidence.md). The P3 fake run is also
separate.

P4 real-Agent performance is therefore still **NOT MEASURED**. A future
single-run attempt, if resumed after capacity permits, needs a new request ID;
this rejected request must not be replayed. No product code, runtime
configuration, Bridge, worker, workflow state, unrelated run, or other turn was
changed. No run/thread/turn IDs were created.

## 2026-12-02 capacity diagnosis

### Admission rule and current occupants

The start rejection is the strict saved-run admission capacity check, not a
definition-specific quota. `service.py` sets `_MAX_ACTIVE_WORKFLOWS = 2` and
`_MAX_ACTIVE_CHECKS = 100`; neither value is read from runtime configuration.
`_assert_strict_admission_capacity` selects up to 101 persisted rows in
`queued`, `starting`, `running`, `needs_reconciliation`, or `unknown`, then
inspects each run. It counts only effective active states, and separately
rejects overlapping workspaces. The scan found 12 persisted candidates (8
`running`, 4 `needs_reconciliation`); ten inspected as terminal and two
inspected as active `needs_reconciliation`, filling the global limit. Neither
active workspace overlaps the dedicated P4 fixture.

| Run | Ledger state / updated | Worker and DBOS evidence | Agent evidence | Effective status / capacity reason |
| --- | --- | --- | --- | --- |
| `run-7dae14344f334470aba62397b619584a` | `needs_reconciliation` / `2026-12-01T12:28:13.549409Z` | Worker entry `completed`, exit 0; DBOS `SUCCESS`; strict terminal `succeeded`. The recorded worker PID 72484 no longer matches its creation identity; the lifecycle record reports spawned PID 73924 exited 0. | 6 accepted invocations; all have results. | `needs_reconciliation`, `strict_execution_uncertain`; counted as one of two global active slots. |
| `run-ff0ed644c50444e59b87a840965de3ae` | `needs_reconciliation` / `2026-12-01T10:13:01.423369Z` | Worker entry `completed`, exit 0; DBOS `SUCCESS`; strict terminal `succeeded`. Recorded worker PID 72128 is not running; the lifecycle record reports spawned PID 5864 exited 0. | 3 accepted invocations; all have results. | `needs_reconciliation`, `strict_execution_uncertain`; counted as one of two global active slots. |

The D1 historical orphan `run-9bcfc40fcba54e89bb4591c4430137da` has a run
directory but no `workflow_requests` row. Admission enumerates the request
ledger, so this orphan is not one of the two capacity occupants. The first
run above was historically associated with the #221 readiness/reconciliation
episode; current evidence identifies the capacity-retention defect below,
which is a separate projection/validation problem. No evidence ties the
second run to #221.

### Root cause and admission latency

`service.py::_read_verified_agent_invocations` calls
`strict_executor._strict_task_map(definition, execution_mode="authorized_agent")`
without the pinned D5 plan and contract. These stored D5 recipes contain
`codexbridge-loop-control` nodes. `_strict_task_map` permits those nodes only
after validating the matching plan/contract and control pointers; without
them it raises `strict_execution_target_unavailable`. The reserved-run
inspector catches that exception and projects the run as
`needs_reconciliation` with `strict_execution_uncertain`, even though both
workers completed and their DBOS and terminal evidence are successful. This
is why these two terminal D5 Agent runs continue to occupy admission capacity.

The safe read-only diagnostic scan of all 12 candidates took 64.207 seconds
wall and 25.703 seconds process CPU in the diagnostic process; the two slowest
individual inspections took 32.114 and 23.601 seconds. The rejected start
request took 35,109.5 ms end to end. No per-stage server timing was recorded
for that request, so the separate scan supports expensive repeated snapshot
and Agent-ledger verification as a likely contributor but does not establish
the exact 35.1-second allocation or classify the remainder as I/O wait.

The public Workflow routes inspected expose start and read operations but no
operator state-only reconciliation endpoint. Worker recovery can execute the
workflow and is not a state-only normalization path. No DB or run state was
changed. The appropriate code target is the Agent-ledger projection path:
reuse or reconstruct the fully verified pinned D5 plan/contract and pass them
to `_strict_task_map`, retaining its control-pointer validation. Once that
projection returns the already verified terminal result, admission can ignore
these stale persisted states without rewriting the ledger. P4 remains blocked
until that correction is available and a fresh read-only capacity scan
confirms a slot; no SecureString prompt, new request ID, start POST, or Agent
run was created during this diagnosis.

## 2026-12-02 D5 Agent projection correction

### Change and regression coverage

The Agent-ledger projection now receives the `StrictDefinitionRevision` from
the reserved snapshot verification. When that pinned definition has D5 syntax,
the reader compiles its plan against that revision's verified contract and
passes both values to `_strict_task_map`. The task-map plan comparison and
loop-control pointer, target, and operation checks remain active. Non-D5 Agent
definitions retain the existing task-map call; Agent ledger identity, target,
operation, and result checks are unchanged.

The D5 I4B regression runs the fake Agent through DBOS in isolated state,
confirms the persisted Agent result and production-format terminal projection,
and asserts the service returns `succeeded`. It temporarily removes the
terminal file in that fixture and confirms DBOS `SUCCESS` alone still projects
to `needs_reconciliation` and is rejected by admission at a test-only capacity
of one; restoring the verified terminal makes admission available. The D2
reader test now obtains the revision through `verify_strict_reserved_readonly`,
preserving its non-D5 pinned-target assertion.

Before the production change, the new completed-run assertion failed with
`needs_reconciliation`; after the change, the full D5 I4B file passed.

Focused pytest results:

- `test_workflow_d5_i4b_production_admission.py`: 6 passed.
- D5 I4A verified-plan control test: 2 passed; D5 control-pointer validation
  and D2 legacy-agent-database reconciliation checks: 3 passed.
- D5 I5 saved-recipe validation and loop-decision tests: 2 passed, 2
  deselected; the long repair-loop integration was not rerun.
- D2 Agent ledger and pinned service-reader tests: 30 passed.
- D1 strict service-gate tests: 53 passed.
- Selected service capacity, active-state, and terminal projection tests: 12
  passed, 28 deselected.

Static checks also passed: Ruff check and format check on the three changed
Python files, `mypy src` (168 source files), `compileall -q src tests scripts`,
and `git diff --check`. Full pytest and the long D5 I5 repair-loop integration
were not run.

### Read-only operational-state scan

A fresh `uv run --no-sync python` process imported the corrected working tree
based on parent commit `90d1dbf`; it did not use the already-running Bridge
process. The scan used the normal capacity admission function and performed no
state writes. It inspected all 12 persisted candidates (8 `running`, 4
`needs_reconciliation`): 9 effective `succeeded`, 1 `failed`, 2
`failed_to_start`, and 0 active. Both previously occupying runs now inspect as
`succeeded` with worker state `completed` and no reason code. The normal
capacity check returned available.

| Measurement | Result |
| --- | ---: |
| Candidate count | 12 |
| Effective active count | 0 |
| `run-7dae14344f334470aba62397b619584a` inspection | `succeeded`, 20,988.848 ms wall / 7,515.625 ms process CPU |
| `run-ff0ed644c50444e59b87a840965de3ae` inspection | `succeeded`, 20,612.186 ms wall / 8,296.875 ms process CPU |
| Full admission scan | 48,258.312 ms wall / 17,671.875 ms process CPU |
| Capacity admission | available |

The ledger rows remain `needs_reconciliation`; read-only effective projection
is sufficient to release their capacity. The Bridge was not restarted, so
this scan does not establish that the live process has loaded the correction.
After the operator restarts the corrected checkout, P4 still needs a fresh
authenticated single-run start with a new client request ID. The earlier
35.1-second admission latency was not remeasured or optimized in this change;
the full scan remains slow and is outside this root-cause fix.

## 2026-12-02 Live single-run after projection correction

### Admission and run outcome

The operator reported restarting the Console-managed Bridge from checkout
`f7e760c43433fd76259a756e8fd4485842ac7864`. The live process source was not
independently fingerprinted. The earlier fresh-process read-only scan found
12 candidates, 0 effectively active runs, and available capacity. This run
was then admitted, providing an operational admission check after the D5
Agent projection correction without repeating the full scan.

| Identity or measurement | Result |
| --- | --- |
| Saved definition / revision | `7c064d38-467c-49da-b215-908eb2639043` / revision 1 |
| Client request ID | `ee4dd5b7-908a-468c-a67a-f90ec717e2ae` |
| Workflow ID / run ID | `7c1481f4-ec86-4985-a78a-99768b024210` / `run-f15d965d86a84ead90f79935055846a0` |
| Start response | HTTP 202, `starting`; one POST, no retry |
| Helper HTTP duration | 42.479 s |
| Worker entry | `completed`, exit code 0; PID 41908 |
| DBOS workflow | `SUCCESS`, 200 completed operations, 0 errors, 0 incomplete |
| Strict terminal projection | `succeeded`, no reason code |
| Business result | `ACCEPTED`, attempt count 2, combined verdict `OK` |

Safe lifecycle timestamps show the request attempt at 2026-12-02 12:02:19.323
UTC, request reservation at 12:02:50.770, worker launch requested at
12:02:51.568, spawn succeeded at 12:02:51.597, and HTTP 202 returned at
12:03:01.845. The worker bootstrap was recorded at 12:03:17.744, DBOS became
ready at 12:03:17.976, and the workflow started at 12:03:18.013. The worker
completed at 12:06:25.261. Thus the API returned `starting` about 16.1 seconds
before `dbos_ready`. Reservation occurred about 31.4 seconds after the client
attempt; the available server records do not break that interval into internal
phases, so the 42.479-second admission time is recorded without attributing it
to a specific bottleneck.

The persisted request-ledger row still reads `starting`. A separate fresh
Python process using the current checkout performed one read-only service
snapshot and projected this run as `succeeded`, with worker state `completed`
and terminal evidence present (24.127 s wall, 9.469 s process CPU). This is an
offline projection check, not an authenticated live API GET. The DBOS,
worker-entry, strict-terminal, and fresh-projection evidence agree on success;
the ledger row itself was not rewritten. The successful HTTP 202 also
confirms that capacity no longer blocked this admission. The Bridge process
source SHA remains unverified independently.

### DBOS operation timings

Durations are per-operation wall intervals from DBOS operation output
timestamps, not CPU time. Percentiles use nearest-rank. First-to-last is the
span between the first operation start and last operation completion.

| Operation group | Count | Median | p90 | p95 | Max | Duration sum |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| All operations | 200 | 0.518 s | 1.142 s | 5.001 s | 5.002 s | 173.628 s |
| `ows7c1_` | 154 | 0.503 s | 0.714 s | 0.829 s | 1.178 s | 83.067 s |
| `agent_i3_` | 32 | 0.572 s | 1.412 s | 1.543 s | 1.833 s | 20.544 s |
| `DBOS.sleep` | 14 | 5.001 s | 5.002 s | 5.002 s | 5.002 s | 70.017 s |

The operation span was 185.372 s. Across 199 adjacent-operation gaps, the
median was 0.024 s, p90 0.155 s, and maximum 0.579 s; none reached one second.
The grouped durations sum to the overall duration sum. The names are hashed
DBOS step names grouped by the observed prefixes; the operation list does
not by itself identify every action body.

### Agent dispatches and repair path

All six configured `gpt-6-luna` / medium invocations completed. The saved
recipe followed the expected first repair → verification exit 1 → review
`NG` → second repair → verification exit 0 → review `OK` path. The review
terminal observation for attempt `[0,0]` was at 12:04:28.444 UTC; the next
repair's `agent_i3_dispatch` began at 12:04:54.295, an interval of 25.851 s.
This is about 97.9% shorter than the I6 record of 20m57.950s, although the
endpoints are not identical: I6 used review completion to second repair-turn
start, while this interval is review terminal observation to dispatch-step
start.

| Attempt vector | Role | Invocation ID | Thread ID | Turn ID |
| --- | --- | --- | --- | --- |
| `[0,0]` | repair | `2659a25f79d877a4c8b045fcb268867e08daa5232718db08a59661cddb953959` | `01a236a3-66c7-7582-8dfd-9ef1f37bad0a` | `01a236a3-6bea-70f2-bb15-ec86ad71f25f` |
| `[0,0]` | verify | `bdf0c7b6abc589653f9a5d4818ec613a3824720e1c41c8a8b1dc02b39a960d41` | `01a236a3-b6e7-7213-aeb6-fb1b333e2022` | `01a236a3-b905-7773-9797-4f691320323d` |
| `[0,0]` | review | `eee66ba09b46f99c061643baa0d3ce169371c3cb99807f24cff224e02230ba6c` | `01a236a4-08b0-7df3-a68d-0bd51f02f19c` | `01a236a4-0ade-7bf1-902e-9f94c6b2cc45` |
| `[0,1]` | repair | `ceccbedacbd14a4a34639236854b152e52293ab4bbce91036a643498593c23ea` | `01a236a4-b9bc-74d0-b5de-83830e106ae8` | `01a236a4-bc74-7143-97fb-41a20abd8e5e` |
| `[0,1]` | verify | `a328e449a0841e16857c8cac51234b9f607b035acb71a092267af365ec911cf0` | `01a236a5-1c58-7dd1-b1ba-d5e4f9af38f7` | `01a236a5-1ff7-7fb0-a2cb-fc597365d820` |
| `[0,1]` | review | `fad68715d4ce8933d18a3ca5dcb95b0b2f8470742e55dc06554a1626b3686621` | `01a236a5-6d3d-78c1-b427-31587586b283` | `01a236a5-6f6d-7043-a08d-91b822f1c299` |

### Comparison with the prior I6 run

The prior I6 accepted run ultimately had 200 operations, but its cited
performance snapshot was an interim 124-operation sample. Its 92 `ows7c1_`
operations had a 19.697 s median, 29.946 s p90, 48.427 s maximum, and
1,762.473 s duration sum. The present complete 200-operation run measured
154 `ows7c1_` operations at 0.503 s median and 0.714 s p90, about 97.4% and
97.6% lower respectively. The I6 `agent_i3_` median was 0.689 s for 22
operations; this run measured 0.572 s for 32 operations (about 17.0% lower).
These are indicative comparisons, not a strict A/B: the I6 timing values are
from its interim sample while the current values cover the completed run, and
operation counts differ. The approximately five-second `DBOS.sleep` calls
remain visible as intentional wait time in both records. See [D5-I6
operational acceptance evidence](D5-I6-operational-acceptance-evidence.md) for
the prior run record.

### Independent fixture and scope

The isolated saved-recipe fixture was independently checked at baseline
commit `c69f31100f8492a3578655a1bf146537539d8951`, using Python 3.14.10:
`uv run --no-sync python -B -m unittest discover -s tests -v` completed with
5 tests passed. `tests/test_bounds.py` remained unchanged with SHA-256
`d53f83155f3b179fb31a48d9b2140208a5431cac00f0d25c3ac821986ba25f45`;
`git diff --check` passed. The fixture's only tracked change was the expected
`src/bounds.py` inclusive-range repair, and its HEAD remained at the baseline.
The inherited `VIRTUAL_ENV` warning was emitted and ignored by uv; the
fixture's existing environment ran the tests without changing the environment.

Run metadata also recorded definition SHA-256
`4044054ac93cccc5a9b4010338a996d07d8e1158ba9c07d0d1ffcbd22755f65f`,
contract SHA-256
`b887e0a5cbe14b7e6de4962ad43717f268c255f3c975ef60f1d0adf4ad2f5aeb`,
input SHA-256
`e7f315ec151157f940a8757a970114a91ad0f8203eb2f148970f6c626c4ed4ff`,
and request-body SHA-256
`efcb1c2931a3d1a9caf3207b1b61d2745c333e9143807e7d933ead92168ff06c`.
No token, prompt text, or machine-specific path is recorded here. No product
code, configuration, Bridge process, or persisted state was changed during
this P4 measurement.
