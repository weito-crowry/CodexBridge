# D8-I2-A: verified child/Agent evidenceの内部構造化

- **状態:** 承認済みI2-A scopeを実装し、isolated focused testsで確認済み。D8 formal designは **DRAFT** のまま。
- **基点:** I1全体のreview受入commit `2d3eb890bb541d8937714d4953ada012d39c243f`。
- **対象:** D6 native tree projectionが同一の検証済み観測から得たchild invocation/receiptとAgent ledger recordを、後続projectionで使えるprivate typed valueへ変換する。
- **範囲外:** I2-Bのpure/Git/variable checkpoint、I2-Cの不足lifecycle/iteration/branch durable evidence、I2-Dのpublic API/MCP/pagination、DB/schema/writer/observer/DBOS workflow、GUI、Issue close。

## 1. 内部データとidentity

新しいprivate module `d6_execution_evidence.py`にfrozen/slotsのvalue-only型を置いた。`D6TreeStatusProjectionV1._execution_evidence`はdefault `None`、`repr=False`、`compare=False`で、`project_d6_tree_status(..., include_execution_evidence=False)`を明示した呼出しだけが構造化する。既存service callerとHTTP/MCP wireは変更していない。

- Root execution identityは`root_run_id`、root `workflow_id`、`execution_id=root_run_id`、pinned `definition_id/revision`。
- Child execution identityは`root_run_id`、child `workflow_id`、`execution_id=child_execution_id`、child pinned `definition_id/revision`。
- Parent linkはparent execution/workflow/definition/revision、呼出node pointer、既存`iteration_vector`、`invocation_sha256`を保持する。
- Agent node identityはroot run、execution/workflow/definition/revision、node pointer、既存`iteration_vector`を保持する。同一pointer/vectorでもrootと別child executionを区別する。

iteration vectorの値・順序は既存verified recordどおりに保つ。0/1始まりの正規化もparent vectorとの連結もしない。同じdefinitionとpointerの反復childは異なる`child_execution_id`で識別する。親子関係はtree検証を再利用した上でparent execution/workflow/definition/revisionを追加照合する。

## 2. Child状態と意味

child evidenceは`_validate_child_evidence`の最終検証結果、同じtree snapshotのrecord/receiptとDBOS workflow rowから作る。

| 内部state | 検証済みの根拠 | 意味 |
| --- | --- | --- |
| `prepared` | child ledger recordあり、native DBOS workflow rowなし | 呼出し準備は記録されたがnative child rowはまだ見えない |
| `active` | native workflow statusがactive、既存検証で出力・join・receiptなし | native statusの観測。worker生存やroot成功は意味しない |
| `failed` | native workflow statusがfailed/cancelled、receiptなし | child workflowのnative失敗status |
| `awaiting_receipt` | native child `SUCCESS`だが検証済みreceiptが不完全 | join/receiptを含むchild call完了証跡が揃っていない |
| `receipt_verified` | native success、join、child resultとimmutable receiptが既存検証で一致 | child call operationの完了。parent node output/export完了を意味しない |

`created_at`と`receipt_created_at`は既存ledgerの値だけを写す。時刻の推定・補完はしない。root native statusはserviceのauthoritative status/resultと別の値として保持し、root成功から全node成功を導出しない。

## 3. Agent証跡、欠落、機密性

Agent recordの検証済みscopeループ内でprivate collectorを任意利用し、同じpassでscope identity、node pointer/vector、`invocation_id`、operation、dispatch state、既存`AgentResult`検証で得たstatus（resultがある場合のみ）、`created_ms`を保持する。terminal rereadが必要な場合はcollectorを作り直し、前の観測と混ぜない。既存`agent_invocations` tupleの内容、順序、flat APIは変更しない。

Agent actionのresult statusはAgent operationの証跡であり、Workflow nodeの成功を表さない。証跡型にprompt、request/input/output JSON、Agent result本文、handle、target context、path、raw checkpoint、secret valueを持たせない。型は文字列・整数・tupleと相互のvalue型のみを含み、独自collection capは追加していない。Agent record数は既存verifierの読み取り範囲に従い、追加scanや別worker観測はしない。public paginationはI2-Dで設計する。

検証不確実、tamper、identity/parent整合不良では`_execution_evidence=None`とし、既存tree status分類を維持する。optional evidence構築の失敗もevidenceを利用不可にするだけで、status/result/flat Agent recordを変えない。検証済みstarting空観測は空child/Agent tupleと`coverage_reason=native_tree_not_started`を返す。通常の証跡は`coverage=partial` / `node_lifecycle_not_projected`であり、node lifecycleの完備を示さない。既定OFF時の追加scan・DB access・collectionはない。

## 4. 既存checkpointとの境界とI2-B以降

I2-Aはchild/Agent記録だけを構造化し、DBOS pure action、Git observation、variable checkpointを読み取らない。現行sourceにあるportable JSON checkpointには、pure actionのexecution identity、source digest、node pointer/vector、task/operation、task spec/input/variables digest、result JSON/hash、Git observationのpinned identity/digest、node/vector、task identity/spec digest、argument JSON/hash、workspace/allowed-roots digest、result JSON/hash、variable hookのcheckpoint identityに結び付くprojection/prepare/apply envelopeがある。これらのJSON payloadは値や内部情報を含み得るため、後続I2-Bで許可fieldを個別検証する。

DBOS `operation_outputs`の`DBOS.getResult`は`py_pickle` serializationとして扱われる。I2-Aはpayloadをdeserializeせず、既存tree projectionのportable child outputとreceipt validationだけを利用する。I2-Bもportable JSONのみを対象にし、opaque pickleを読む範囲へ広げない。

I2-B1の隔離native fixtureでは、workflowがPORTABLE設定でも`d6-action-*`と`d6-git-observe-*`のstep outputも`py_pickle`だった。I2-B1 readerはこれらをdecodeせずopaqueとして集計した。portable JSON用verificationは合成rowで検証し、DBOS step serializerや既存runは変更していない。詳細は[I2-B1実装・受入記録](D8-I2B1-checkpoint-evidence.md)を参照。

- **I2-Bに渡す既存情報:** pure actionにはexecution identity/source digest/node pointer/vector/task identityとspec/input/variable digest、canonical result JSON/hashがある。Git observationにはpinned source/contract/binding/graph digest、node/vector/task digest、arguments JSON/hash、workspace/allowed-roots digest、validated result JSON/hashがある。variable hookはcheckpoint identityに結び付くprojection/prepare/apply envelopeを持つが、envelope内の値はvariable dataを含み得る。I2-Bではscope identity・node/vector・既存result validatorとの対応、result hashの照合を調べ、arguments/projection/resultの任意JSONやworkspace/pathをそのまま公開しない。
- **I2-B1:** pure action/Git observeのportable JSON verificationとprivate value-only projectionを実装した。現行fixtureのstep outputはopaque `py_pickle`だったため、actual pure/Git checkpoint valueの抽出は0件。
- **I2-B2:** Git mutation prepare/apply、variable/D5 checkpointは別scopeに残る。
- **I2-C:** 現在不足するnode lifecycle、iteration、branch evidenceのdurable記録方式を決める。新記録が必要なら既存runへ後付けしない。DBOS replayの既存`function_id`を変えない方式はChatGPTが決定する。
- **I2-D:** private evidenceからpublic tasks/events/MCPへ接続するidentity、pagination、認可、cap、wire互換を決める。

I1-Aで記録したSQLite/WALの一回のhash差は原因未特定のまま維持し、I2-Aで追跡していない。#245はnode/child evidenceの後続scopeが残るためopen。#221/#242/#243とD7証跡は変更していない。

## 5. focused verification

Windows wrapper `scripts/test_windows.ps1`、一意な短いbasetempで実行した。

| 対象 | 結果 |
| --- | --- |
| `test_workflow_d6_i3b_tree_projection.py`、`test_workflow_d6_i4_projection.py`、D6 root/child fake-provider Agent test | **22 passed, exit 0** |
| `test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result` | **1 passed, exit 0** |
| Ruff check / format check | **pass**（対象source/test 5 files） |
| 対象source 3件のmypy | **pass** |
| 対象source/test 5件のcompileall | **pass** |
| `git diff --check` | **pass** |
| 変更文書3件の相対リンク・I2 scope確認 | **pass** |

22件にはchild state 5種、同一pointerの反復child identity、nested parent identity、active/awaiting receipt、failed rootとchildの分離、missing receipt/terminal rereadでevidenceを返さないこと、任意構築失敗でもstatus/result不変、Agent root/childの同pointer/vectorを別executionとして扱うこと、Agent/DBOS row count不変を含む。Agentはfake provider、DBOSは隔離fixtureであり、実運用run・既存run・Bridge・設定・migrationには触れていない。全pytest、production smoke、実Agent/Git dispatch、DBOS pickle decodeは未実施。

## 6. 参照

- [D8-I0初期設計とI2分割](D8-I0-gui-mcp-management.md)
- [Workflow設計README](../README.md)
- [D6 tree projection](../../../src/codex_bridge/workflows/d6_tree_projection.py)
- [D6 Agent runtime](../../../src/codex_bridge/workflows/d6_agent_runtime.py)
- [D6 pure action checkpoint](../../../src/codex_bridge/workflows/d6_native_executor.py)
- [D6 Git observation checkpoint](../../../src/codex_bridge/workflows/d6_git_runtime.py)
- [D6 variable checkpoint hooks](../../../src/codex_bridge/workflows/d6_variable_runtime.py)
- [Child/tree projection tests](../../../tests/test_workflow_d6_i3b_tree_projection.py)
- [D6 I4 projection tests](../../../tests/test_workflow_d6_i4_projection.py)
- [D6 Agent child fixture](../../../tests/test_workflow_d6_i3a_native_child_execution.py)
- [D6 I5-C2 isolated integration](../../../tests/test_workflow_d6_i5c2_production_integration.py)
