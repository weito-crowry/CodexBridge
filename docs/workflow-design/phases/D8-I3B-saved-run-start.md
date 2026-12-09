# D8-I3-B: saved Workflow run start GUI

- **状態:** 承認済みI3-B scopeを実装し、focused verification済み。D8 formal designは **DRAFT**。I3 GUIの実機受入は未実施。
- **基点:** I3-A commit `11c5d5ba79fee3c923df633b78e1b79ffcc0ff92`。
- **対象:** 保存済み定義dialogから選択中のimmutable revisionを実行し、既存Workflow管理画面で新しいrunを選択する。
- **範囲外:** definition mutation、既存YAMLファイルによるNew runの仕様変更、server/API/MCP/runtime/DBOS/repository/state変更、I4 graphical editor、I5 execution GUI、I6/I7。

## 1. 画面とrevision固定

保存定義dialogに「Run saved revision」を追加した。選択中の保存revisionを読み込み済みで、YAML/contract draftがclean、definition readやmutationがin-flightでなく、Bridgeがreadyかつ認可済みで、saved startが保留されていない場合に限り有効になる。過去revisionも選択した番号のまま実行できる。選択revisionを最新へ自動置換しない。

実行時は専用modal `SavedWorkflowRunDialog`を開く。画面にはdocument name、definition ID、固定revision、保存されたjob profileを表示し、workspace、JSON input、保存contractの`input_schema`（存在時のみ）を受け取る。job profile、YAML、contract、ETagはstart requestに含めない。JSONは重複key・非有限数を拒否し、objectを要求する。workspaceは絶対パスかつ存在するdirectoryをGUIで確認し、allowed rootの最終判断はserverに委ねる。contractによる意味検証もserverを正本とする。

編集draftから直接runを作らない。保存・破棄を明示するまでは実行buttonを無効にする。入力やcontractをdebug logへ出さない。実行画面を閉じてもserver側runは継続し得るため、結果不明の破棄時には既存一覧を確認する案内を出す。

## 2. API・結果不明の再試行

`ApiClient.post_control_saved_workflow`は既存UI APIの`POST /ui-api/control/workflow-definitions/{definition_id}/runs`を利用する。bodyは次の4項目に限定する。

```json
{
  "client_request_id": "<new UUID>",
  "revision": 2,
  "workspace_root": "<selected absolute path>",
  "input": {}
}
```

既存definition requestのtoken、timeout、abort、request/response cap、安全なerror code投影を再利用し、成功statusは202だけを受理する。responseはdefinition ID、revision、workflow ID、run ID、statusを照合する。成功応答が不一致・不正なら結果不明とし、同一body/UUIDでのみ手動再試行できる。

初回送信前にrevisionとpayloadをfreezeし、結果不明のtimeout、接続断、malformed/oversized response、5xx、`workflow_needs_reconciliation`、`workflow_worker_not_ready`などでは同一request ID/bodyでのretryだけを提示する。自動再送はしない。validation、permission、not found、capacity、request ID conflictなど確定した4xxでは入力を保持して編集を戻し、明示した次の送信に新しいUUIDを使う。readiness/token変更やshutdownで送信を中断した場合は結果不明として保持し、token復帰後に自動送信しない。

親のrun管理画面はdefinition dialog表示中にtimerを停止し、manual refresh・選択・detail/result/graph readも開始しない。開始中の既存New runは中断しない。通常の親closeは子dialogのdirty/pending状態を確認し、強制破棄はshutdownだけに限定する。saved run成功後はdefinition dialogを閉じ、workflow IDをpending selectionへ設定して既存run listを更新し、対象runが返る場合は選択する。成功後のlist/detail read失敗を理由にstartを再送しない。

## 3. focused verification

Windows nativeで`scripts/test_windows.ps1`を使用した。

- Console API/client/dialog/controller/definition UIとi18nのfocused suite: **138 passed**, exit 0。saved start URL/body/token/202、request/response cap、safe HTTP error、past revision、contract schema表示、duplicate/nonfinite/non-object/oversized JSON拒否、workspace検証、同一request retry、token変更、409 reconciliation/503/5xx、確定validation failure後の新ID、malformed success、親画面でのrun選択、definition表示中のrun read抑止、通常close時のdraft保持、unknown outcome破棄確認を確認。
- `test_workflow_definition_api.py`、`test_workflow_saved_api.py`、および`test_saved_d6_api_runs_native_worker_and_projects_terminal_result`: **19 passed**, exit 0。最後のcaseは既存isolated temporary stateのHTTP API-to-D6 worker fixtureで、revision固定saved startとnative result projectionを確認した。
- HTTP API/worker fixtureとQt dialog/clientを同一processへ接続する縦断testは追加していない。Qt経路はfake manager/controllerで、server/worker経路は既存isolated fixtureで別々に検証した。fakeを実Bridgeとして扱っていない。
- Manual GUI dogfood、実Bridge接続、production Workflow run、Bridge restart、migration、full pytestは実施していない。GUI実機受入はI7に残す。

## 4. 残件

- **I4-A:** [graphical definition editor foundation](D8-I4A-graphical-definition-editor.md)を実装・focused検証済み。manual GUI dogfoodはI7に残す。
- **I4-B:** node/edge/branchの構造変更とstructured scope操作、losslessな未対応構造round-trip。
- **I5:** execution schema 2のrun/node/iteration/tree/drilldown画面と可視時refresh。
- **I6:** 不足する既存MCP toolの確認とHTTP parity。
- **I7:** D7代表recipeを用いる統合検証と限定的な実機GUI受入。今回のisolated testsを実機dogfoodへ読み替えない。
- **I2-B2:** 直接観測方式でD8の目的を満たすため除外。pickle checkpoint本文解析はしない。
- **#245:** I7までopen。#221/#242/#243とD7既存証跡は変更しない。

## 5. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [I3-A saved definition management](D8-I3A-saved-definition-management.md)
- [I4-A graphical definition editor](D8-I4A-graphical-definition-editor.md)
- [saved Workflow API tests](../../../tests/test_workflow_saved_api.py)
- [D6 isolated API-to-worker test](../../../tests/test_workflow_d6_i5c2_production_integration.py)
