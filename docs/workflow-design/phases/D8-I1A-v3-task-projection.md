# D8-I1-A: D6 v3 tasks/task-events read-only projection

- **状態:** 今回承認されたI1-A scopeを実装し、isolated focused testsで確認済み。D8 formal designは **DRAFT** のまま。
- **基点:** I0 accepted commit `f1bf57ad5066bc98aca6864d2aa040c4b7e68b2b`。
- **対象課題:** [#245: D6 v3 Workflowのtasks/task-events read-only projection対応](https://github.com/weito-crowry/CodexBridge/issues/245)。I2のnode/child evidence範囲を残すためcloseしない。
- **範囲外:** I1-B definition graph HTTP/MCP parity、I2 execution evidence expansion、GUI変更、D7実機runの再実行。

## 1. 実装内容

`task_projection.py` は、serviceのinspectionがSTRICT_V3を示す場合に限りprivate helper `d6_task_projection.py` へ読み取り検証を委譲する。inspection metadataだけでは信用せず、manifest bytesを`classify_readonly`でrequest rowのworkflow/run/digestに照合してSTRICT_V3を確認する。続けて`D6RootReservationCoordinator.verify_reserved_d6(historical_readonly=True)`を行い、元manifestとfresh reserved manifest、row identity、run directory、pinned snapshot、root revision、`CompiledContract`を整合させる。historical readの既存意味を使い、現在の`allowed_roots`変更で過去runを実行可能にしない。

V2専用`verify_strict_reserved_readonly`の型・拒否条件は変更していない。legacyとSTRICT_V2は従来経路を通り、v3検証失敗をlegacyへfallbackしない。D6 reservation/tree検証は既存service inspectionに加えてprojection sourceをfreshに再検証するが、projection側でtreeを再走査したり、別worker observationを行ったりしない。

## 2. 公開結果と状態の意味

| 状況 | tasks | task-events |
| --- | --- | --- |
| verified v3 root revision | schema 1のroot static nodes/edges/counts。各nodeは`unknown`、`completion_observed=false`、`executions=[]`。coverageは`partial` | eventsは空、`after_id`を保持、`has_more=false`、`latest_event_id=0`、coverageは`partial` |
| inspectionが`strict_execution_uncertain`等 | 静的root graphを返すが`partial`のまま。既存reasonをcoverage/allowlisted metadataに保持 | 空eventsのまま同じreasonとpartialを保持 |
| `run_integrity_invalid`、fresh manifest/reservation/identity不一致 | `unavailable`、nodes/edgesなし、reason-only metadata | `unavailable`、eventsなし、cursorを保持、reason-only metadata |
| 静的graph projection不正 | `partial` / `graph_invalid`。検証失敗とは区別 | `partial` / `graph_invalid`。検証失敗とは区別 |

metadataは既存allowlist（`run_format_version`、`contract_version`、`contract_sha256`、`binding_digest`、`reason_code`）だけを使う。graph attributes、source/contract values、Agent prompt、receipt本文、raw checkpointや内部pathは追加公開しない。Workflow成功を全node成功と読み替えず、`unknown`を`skipped`にしない。

graphはpinned root definition/revisionから`_project_workflow_graph_for_d6`と既存static graph validatorを使って作る。現在の最新definitionは参照しない。child graphのflatten、iteration identity推定、event生成は行わない。`while`/`repeat`の表示は既存graph projectorの`do`近似を継承する。

## 3. focused verification

Windows wrapperで行ったfocused verification:

- `tests/test_workflow_task_projection.py`
- `tests/test_workflow_task_api.py`
- `tests/test_workflow_task_mcp.py`
- `tests/test_workflow_d6_i4_projection.py`
- `tests/test_workflow_d6_i6_graph_api.py`
- `tests/test_console_workflow_graph_widget.py`
- `tests/test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result`

結果は **99 passed, 1 skipped**。skipはWindowsがsymlink作成を許可しなかった既存testである。以降の限定追加確認では、D7-I4 Agent/Git recipe static graph testと、上記D6 saved root/child integration testがそれぞれpassした。後者はHTTP tasks/events、最新revision更新後もpinned root pointerを返すこと、snapshot version deterministicであること、全state fileのrequest前後digest不変、manifest/pinned graph/pinned root revision/global binding tamperでunavailable、child receipt欠落時のuncertain/partialを確認する。D7 recipe確認はstatic graph fixtureのみで、Agent/Git実行や実機runは行わない。

旧legacy/V2、HTTP auth/cap、MCP既存tool、GUI graphの回帰は上記focused suiteに含む。D8 v3 tasksの実HTTP経路はisolated stateで確認した。MCPのv3実runを個別にstartする検証は行わず、既存MCP tool contractとservice共有経路の回帰に留めた。

read-only digest比較を全state fileへ広げた途中の一回でchild ledger SQLite/WALの差が出た。その後、tasks 1回目・2回目・eventsの各response直後にsnapshotを取るようにし、同じisolated integration testを再実行してすべて不変を確認した。原因を特定できなかった一回限りの比較差は未確定として記録し、現在の成功結果だけで原因を説明しない。

## 4. 維持する制約と残件

- strict v3に公開可能なdurable node historyは今回追加していない。DBOS checkpointやvariable/Agent/Git/child ledgerから証明できる状態は現行tree projectionが扱うが、公開node履歴との対応は別課題。
- tree/child receiptの詳細な不整合理由はservice status projectionが集約することがある。I1-Aはserviceの状態分類を改変せず、`strict_execution_uncertain`を成功へ変換しない。
- projectionはpinned root graphまでである。child instance、反復、iteration vector、Agent/Git node証跡、pagination/identity設計と不足証跡の明示はI2に残す。必要なdurable evidenceはI2で最小追加を判断し、既存runを書き換えない。
- read-only GETはreservation、migration、DB write、worker start/recovery、repair、再実行を起こさない。I1-AはGUI editor、definition MCP graph parity、#221/#242/#243を変更しない。
- formal D8承認、D7全体受入、production rollout、Issue #245 closeを意味しない。

## 5. I1-Bと次slice

I1-Bでは`definition_mcp.py::workflow_graph_get`とHTTP definition graph GETのD6対応差を解消し、tool/API単位でpermission、error、capとrevision parityを確認した。詳細は[I1-B実装・受入記録](D8-I1B-definition-graph-parity.md)を参照する。次のI2ではrun/child/iteration/node identityとAgent/Git証跡のprojectionを別設計する。

## 6. I1-B実施時のv2互換修正

I1-AのGitHub reviewで指摘されたstrict v2互換をI1-Bと同時に修正した。strict v2のtasks/eventsは従来どおり`coverage_reason=workflow_not_confirmed`を返し、inspection由来の`reason_code` metadataは維持する。strict v3のreasonとlegacyの結果は変更していない。tasks/eventsそれぞれでnon-nullの`strict_execution_uncertain`を与える回帰testを追加し、2件ともpassした。変更・検証の全記録は[I1-B実装・受入記録](D8-I1B-definition-graph-parity.md)を参照する。

## 参照

- [D8-I0 初期設計](D8-I0-gui-mcp-management.md)
- [Workflow設計README](../README.md)
- [D6-I5-C2 production integration evidence](D6-I5C2-production-integration.md)
- [D6-I4 projection tests](../../../tests/test_workflow_d6_i4_projection.py)
- [D7-I4 Agent/Git static recipe](d7-i4-multi-issue-git-recipe/README.md)
