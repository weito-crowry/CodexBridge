# D6-I0 native child DBOS PoC証跡

**結果: PASS（隔離feasibilityのみ）** — 製品実装、運用DB/state、外部Agentは使用していない。

- 基準: `origin/dev` `b706fc42156234df5eb8d33ad64cac455a023259`
- 環境: Windows native、Python 3.14.10、DBOS 3.4.0、既存uv環境
- PoC: [test_workflow_d6_i0_native_child_recovery.py](../../../tests/test_workflow_d6_i0_native_child_recovery.py) と同ディレクトリの`d6_i0_native_child_recovery_worker.py`
- 設計: [D6-I0 child Workflow runtime contract](D6-I0-child-workflow-runtime-contract.md)

## 手順

```powershell
uv run --no-sync pytest -q tests/test_workflow_d6_i0_native_child_recovery.py
```

Testは`tmp_path`内に専用`dbos.sqlite`を作り、同じアプリ名/version/executor設定で2つのPython processを順番に起動する。1つ目はDBOS workflow bodyから`SetWorkflowID`指定で2つのchild workflowを開始し、各handleの`get_result()`を待つ。子はJSON値を返すだけで、AgentやProviderを呼ばない。両resultと親のoperation rowsが書かれた後、fixtureが専用processをexit code 86で意図的に終了する。2つ目は同じDBで`DBOS.launch()`を行い、既存root workflowを`retrieve_workflow().get_result()`で回収する。

## 実測

Focused pytestは **1 passed in 10.90s**。実DBOS 3.4.0のSQLiteに次を確認した。

| 確認点 | crash直後 | 別process recovery後 |
| --- | --- | --- |
| workflow status rows | root 1件 `PENDING`、child 2件 `SUCCESS` | root/child合計3件、すべて`SUCCESS` |
| child-parent identity | 2 childの`parent_workflow_id`がroot IDと一致 | 同じ2 child ID・親IDを維持 |
| 親operation outputs | child startと`DBOS.getResult`が各childに1件ずつ、計4件。2つのgetResult outputが保存済み | 同じ4 operation rowsとchild IDを維持 |
| logical calls / return | distinct child ID 2件、値11/23のresultが親return前にmarkerで確認済み | 同じchild IDとresultを含むroot resultを受領 |

PoC実行時に`operation_outputs.child_workflow_id`はchild start rowと`DBOS.getResult` rowの両方に現れた。従って子数とparent operation row数は同じではなく、root/child relationはfunction nameとoperation identityを含めて読む必要がある。Testはこの4行の順序・child ID・result出力存在を検査する。

## 限界

- 実証したcrash位置はchild resultと親getResult operationが永続化した後、root resultを返す前。
- Child pending中のcrash/recovery、失敗child、複数階層、D6 manifest/ledger/projection、Agent/D5、capacity/cleanupは未実施。
- このPoCはDBOS native primitiveのfeasibilityを示す。CodexBridge製品のsubworkflow実装や受入を示さない。
