# D8-I6: 既存Workflow MCP toolのHTTP parity

- **状態:** 承認済みI6 scopeを実装し、focused verification済み。D8 formal designは **DRAFT**。I3/I4/I5 GUIの実機受入と総合判定はI7に残す。
- **基点:** `codex/workflow-d8-i0-design`、I6開始HEAD `c3bd712aa609bca30b19a5fbfa98c4748723cd70`。
- **範囲:** 既存definition MCP toolのD6-aware化と、I5のchild graph / v2 error fallbackに関する小規模修正。
- **変更していないもの:** toolの追加・改名・引数/permission/error/cap契約、run start、run/task service、graph projector、DBOS/runtime/state、I2-B2 pickle checkpoint解析。

## 1. 既存toolとHTTP対応

現行登録を確認したWorkflow MCP toolは12個で、read 8、write 3、execute 1。MCP tool名とHTTP経路・permissionは以下の通り。表の「D6-aware」はstrict flags両方が有効でrepository capabilityがある場合に限る。

| MCP tool | permission | HTTP counterpart | I6後の経路 |
| --- | --- | --- | --- |
| `workflow_definitions_list` | read | `GET /workflow-definitions` | D6-aware。enabled/capable時のみ`list_d6`、それ以外は既存list |
| `workflow_definition_get` | read | `GET /workflow-definitions/{id}`、`GET /{id}/revisions/{revision}` | D6-aware getter。latest/exact revision維持 |
| `workflow_graph_get` | read | `GET /workflow-definitions/{id}/graph` | I1-Bで共通projector済み。I6変更なし |
| `workflow_definition_validate` | write | `POST /workflow-definitions/validate` | D6 callならD6 validatorとcontract必須/capability gateを共有 |
| `workflow_definition_create` | write | `POST /workflow-definitions` | D6 callなら`create_d6`、legacy/strict v2 semantics維持 |
| `workflow_definition_update` | write | `PUT /workflow-definitions/{id}` | original exact revisionも判定し、new/originalがD6なら`update_d6` |
| `workflow_run_start` | execute | `POST /workflow-definitions/{id}/runs` | 既に`service.start_saved_workflow`共用。明示null input互換も維持 |
| `workflow_runs_list` | read | `GET /workflows` | 既存service共用 |
| `workflow_run_get` | read | `GET /workflows/{id}` | 既存service共用 |
| `workflow_run_result` | read | `GET /workflows/{id}/result` | 既存service共用 |
| `workflow_run_tasks` | read | `GET /workflows/{id}/tasks` | I2-Dのschema 1/2を既存serviceから取得 |
| `workflow_run_events` | read | `GET /workflows/{id}/task-events` | I2-Dのcursor/schema 1/2を既存serviceから取得 |

HTTPには`GET /workflows/{id}/agent-invocations`と`GET /workflows/{id}/agent-invocations/{invocation_id}`の既存read APIがあるが、対応するAgent専用MCP toolは現登録にない。schema 2 tasksのAgent summaryとは別のAPIである。I6では新toolを追加しない。

## 2. 実装

`definition_api.py`にlist/get/validate/create/update用の小さな同期repository helperを置き、HTTPとMCPの両方から`asyncio.to_thread`で利用する。D6有効条件はHTTPと同じ`workflow_strict_child_workflows_enabled AND workflow_strict_runtime_enabled`。repository capabilityがない場合にD6経路へ進めない。

MCPとHTTPで共有する判断は、保存定義のlist、latest/exact revision取得、D6 call検出、strict contract必須判定、D6 capability確認、create/update method選択である。updateはoriginal pinned revisionとnew sourceの両方を調べる。I1-Bのgraph helper/projectorは変更していない。

HTTPのETagからexpected revisionを解決・照合する処理はHTTP adapterに残し、MCPの`expected_revision` CASとmutation ID/replayはそのまま維持した。両adapterのerror name/status差は維持する。HTTP definition response capは1 MiB、definition MCPは256 KiB。run-start MCPは16 KiB、run/status/result MCPは64 KiB、tasks/events MCPは256 KiBの既存capを維持し、transport間のcap統一は行わない。

legacy/v2の未指定contract、explicit null、未対応repository、D6 flag OFFの動作を従来HTTP分岐に合わせた。HTTP/MCPの読み取り・validateでdefinition DBに書込みがないことも検証した。

## 3. I5小規模修正

- 保存済みdefinition graph GETはchild scopeだけに発行し、root scopeはtasks payload内のpinned static graphを利用する。
- child graph GETの失敗は最大16件の既存revision cache内にnegative cacheし、同じscopeのevent response/pollingから即時再要求しない。明示refreshまたはscope切替で再試行可能にする。失敗時はpinned revisionを最新revisionで置き換えず、観測pointerへfallbackする。
- tasks/events `projection_version=2`要求だけQtのHTTP status/error bodyを保持し、旧serverの明示的な`400 invalid_query`を一度だけversion 1へfallbackできるようにした。version 1 error mappingは維持し、403/timeoutはfallbackしない。

## 4. 検証

Windows wrapper focused batch:

```powershell
& .\scripts\test_windows.ps1 -PytestArgs @(
  'tests/test_workflow_definition_api.py',
  'tests/test_workflow_definition_mcp.py',
  'tests/test_workflow_saved_api.py',
  'tests/test_workflow_saved_mcp.py',
  'tests/test_workflow_mcp.py',
  'tests/test_workflow_task_api.py',
  'tests/test_workflow_task_mcp.py',
  'tests/test_workflow_d6_i5c2_production_integration.py',
  'tests/test_console_workflow_client.py',
  'tests/test_console_workflow_controller.py',
  'tests/test_console_workflow_graph_widget.py'
)
```

- **174 passed**。D6 definition MCP/HTTPのpure root/childとAgent child、enabled/disabled flags、capability不足、contract必須、pagination、latest/exact/missing revision、create/update payload、mutation replay/read-only、stale CAS、HTTP/MCP固有error mappingを確認。
- saved-run start、run list/get/result/tasks/events、permission/cap regression、graph parityと既存strict v2/legacy回帰を同じfocused batchで実行。
- `test_workflow_d6_i5c2_production_integration.py`は隔離test state fixtureのみ。実運用run、Bridge再起動、migration、設定変更なし。
- I5小修正の専用client/controller回帰は**9 passed**。上記174件にも含まれる。
- manual GUI dogfoodは未実施。I7でI3/I4/I5を実機受入する。

## 5. 残件と境界

- MCPにAgent専用invocation list/detail toolは現存しない。HTTP read APIとschema 2 Agent summaryがあり、I6で新toolは追加しなかった。
- I6は既存tool parityに限定し、新MCP機能、I2-B2 checkpoint/pickle解析、runtime/state変更は行っていない。
- [I7-A統合・受入準備](D8-I7A-integration-acceptance-preparation.md)でfull suite、隔離D6 API-to-worker/HTTP-MCP/schema2/Qt縦断、I7-B手順を記録した。稼働Bridge、GUI実機、production runには触れていない。
- I7-Bでoperatorが通常再起動後に限定GUI/run受入と#245のread-only履歴確認を行う。D7既存runは再実行しない。#245はBまでopen、#221/#242/#243とD7証跡は変更していない。
- formal D8 design statusは **DRAFT** のまま。

## 6. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [I5 execution visualization](D8-I5-execution-visualization.md)
- [I2-D tasks/events API](D8-I2D-execution-projection-api.md)
- [I7-A integration acceptance preparation](D8-I7A-integration-acceptance-preparation.md)
- [Workflow MCP test](../../../tests/test_workflow_definition_mcp.py)
- [GitHub Issue #245](https://github.com/weito-crowry/CodexBridge/issues/245)
