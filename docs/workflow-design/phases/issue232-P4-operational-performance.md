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
