# Issue #232 P4 実機 single-run 性能検証

Date: 2026-12-02

Status: **BLOCKED before fixture creation and run start**

## 結果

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

## 実行しなかった項目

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
