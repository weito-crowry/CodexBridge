# D8-I1-B: Definition graph HTTP/MCP parity

- **状態:** 承認済みI1-B scopeを実装し、isolated focused testsで確認済み。D8 formal designは **DRAFT** のまま。
- **基点:** I1-A reviewed commit `cb1a6bc7099aa6ce50d906767a2734d7b1f6f676`。
- **対象:** 既存HTTP definition graph GETとMCP `workflow_graph_get`のprojector差。D6 v3 graph GETだけを両adapterで同じ既存同期projectorへ接続する。
- **範囲外:** MCP definition list/get/create/update/validate/saved-run startのD6 parity（I6）、run execution graph、structured loop描画変更、I2実行証跡拡充、D6の実行、GUI変更、Issue close。

## 1. 実装

`definition_api.py`にprivate同期helper `_project_definition_graph(repository, definition_id, revision, enable_d6=...)`を抽出した。HTTP GETとMCP `workflow_graph_get`はどちらも`asyncio.to_thread`でこのhelperを呼ぶ。helperは従来HTTPと同じgetter選択、exact/latest revision取得、`compiled_contract_for_revision`、repository capability判定、D6 call検出、graph projector分岐を使う。D6 callerは`_project_workflow_graph_for_d6`、それ以外は既存`project_workflow_graph(codex_job_live=True, ...)`を使用する。

MCPの`enable_d6`はHTTP同様に`workflow_strict_child_workflows_enabled and workflow_strict_runtime_enabled`とした。どちらかが無効なら通常getter経路になり、strict repositoryがD6 definitionを拒否する既存unavailable/error mappingを維持する。BridgeConfigはchild-workflow flagだけをruntime flagより有効にする組合せを拒否するため、独立flag testでは有効なconfigを作った後、test内で片側の値を差し替えてMCPの二条件を個別に確認した。

HTTPのETag headerとbody、MCPのbody、各adapterのerror mapping、HTTP/MCP response size cap、read permission/tool registration、余剰引数拒否は従来adapter側に残した。新しいMCP toolやpermissionは追加していない。MCP側のcontract metadataは既存`_revision_metadata` projectionを保持し、graph本体・definition ID・revision・ETag・contract metadataのpayload parityを確認した。

## 2. I1-A strict v2互換修正

I1-Aのreviewで見つかったcoverage理由の差をこのsliceで修正した。strict v2のtasks/eventsの`coverage_reason`は従来契約どおり`workflow_not_confirmed`とし、inspection由来の`reason_code` metadataは維持する。legacyとstrict v3の動作は変更していない。tasks/eventsにnon-nullの`strict_execution_uncertain`を使う明示的な回帰testを置いた。

## 3. focused verification

Windows wrapper `scripts/test_windows.ps1`を使い、短いunique basetempで次のfocused suiteを実行した。

| 対象 | 結果 |
| --- | --- |
| 対象7ファイル | `test_workflow_definition_mcp.py`、`test_workflow_d6_i6_graph_api.py`、`test_workflow_graph.py`、`test_workflow_task_projection.py`、`test_workflow_definition_api.py`、`test_workflow_task_api.py`、`test_workflow_task_mcp.py` |
| **合計** | **116 passed, 1 skipped, exit 0** |
| skip理由 | Windowsがsymlink作成を許可しなかった既存test（`test_workflow_task_projection.py:1532`） |

v2 coverage理由の個別回帰2ケースも上記suiteに含み、2件ともpassした。統合HTTP/MCP exact/latest parity testもpassした。

Ruff check、Ruff format check、変更source 3件のmypy、変更source/test 7件のcompileall、`git diff --check`、変更文書のlocal link checkもpassした。

統合fixtureはD6 pure root/child、Agent root/child相当の保存定義、strict v2 static definitionを使い、D6実行は行わない。exact revisionとlatest revisionのHTTP/MCP payloadを比較し、strict v2 static graph/legacy graphの既存経路も確認する。片側flag無効時の拒否、read permissionなしのtool非公開、missing revision、tamper時のadapter別error、余剰引数拒否、HTTP/MCP response cap、全definition tableの読取専用row snapshot一致、run request DB/新run不在を確認した。

今回の受入は隔離DBとfake runtimeだけで行った。実運用state、既存run、Bridge process、設定、migrationには触れていない。D6-I6 recipeのpure/Agent定義はstatic graph fixtureとしてのみ参照し、実Agent/Git処理は行っていない。

## 4. 残る境界

- I1-Bはdefinition graph GETのparityだけである。MCPの他definition tool、saved-run startのD6 parityはI6で不足を個別確認する。
- graphのschema、node attributes/scopes、loop近似、revision semanticsは既存HTTP projectorの仕様を維持した。GUI表示やstructured loop表現の変更はしない。
- #245はI2のnode/child/iteration identityとAgent/Git durable evidence範囲が残るためopenのまま。I1-Bは#221/#242/#243を変更しない。
- I1-Aで記録したchild ledger SQLite/WALの一回限りのhash差は原因未特定のまま維持する。今回は追加調査や全suite再実行をせず、I7で必要時に再確認する。
- I1-Bの限定scope受入はformal D8承認、D8全体の製品実装受入、production rolloutを意味しない。

## 5. 参照

- [D8-I0 初期設計](D8-I0-gui-mcp-management.md)
- [I1-A v3 task projection](D8-I1A-v3-task-projection.md)
- [Workflow設計README](../README.md)
- [HTTP definition API tests](../../../tests/test_workflow_definition_api.py)
- [MCP definition tests](../../../tests/test_workflow_definition_mcp.py)
- [D6 graph API fixture](../../../tests/test_workflow_d6_i6_graph_api.py)
