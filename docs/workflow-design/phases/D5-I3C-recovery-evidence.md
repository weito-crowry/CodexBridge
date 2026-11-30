# D5-I3C isolated DBOS recovery evidence

## 結果

**PASS（限定したisolated recovery slice）**。I3Bのpure loopについてDBOS pending recoveryとrun-local `variables.sqlite` の再開を確認した。D5-I0 formal design statusはDRAFTのまま。

## 対象と実行環境

- Base: `origin/dev` `d89493f290a57913d96b66272d2bd6965d7a3d73`
- Tested implementation: `c233fd5eae5b46bf062d0f0323210f6d59d04504`; conflict assertion test: `5d3acfdeb373c03d2546e34faa0845da90dc97e9`
- Windows 11 `10.0.22631`, Python `3.14.10`, DBOS `3.4.0`
- 全stateとSQLite DBはpytest `tmp_path`内。回復workerはWindows subprocessで起動し、markerに記録したPIDと親のprocess PIDが一致することを確認してから強制終了した。DBOS `launch`のpending workflow recoveryで同一workflowを再開した。
- DBOS checkpointの削除・改変なし。運用DB、Bridge、実Agentは使用していない。

## 実process kill / restart

コマンド: `uv run --no-sync pytest -q tests/test_workflow_d5_i3b_durable_loop_execution.py -s`

最終実装コードで `28 passed in 342.70s`。実測workflow IDは `98d6bc1f-19f1-4add-bff4-148664dce115`、run IDは `run-420cf0e61e0e49b79bdc2ffe0b8e2f2d`。

| 強制終了位置 | 子process PID | kill直前 ledger: frames / mutations |
| --- | ---: | ---: |
| loop frame entryとinitial mutationのcommit後、DBOS step結果確定前 | 61868 | 5 / 2 |
| condition checkpoint確定後、次step前 | 72172 | 5 / 2 |
| scoped mutation commit後、DBOS step結果確定前 | 7452 | 6 / 3 |
| loop frame close commit後、DBOS step結果確定前 | 46824 | 7 / 4 |

4回の各kill後に新しいworker processで同じworkflow/run IDを再開し、最後は `succeeded`。DBOS step数56。通常実行と一致する結果は `values=[4,8]`、`loop={iterations:2,termination:condition,last:2}`、`root=7`。

## 台帳・再生検査

- 最終ledgerは7 frames、4 mutations。frame IDとframe identityに重複なし。parent/child vector関係、statusとtimestampを照合し、kill時点でCLOSEDだったframeが回復後も同一記録のままであることを確認した。
- mutation execution key、execution key内のordinal、frame/declarationごとの`after_version`に重複なし。各境界までにcommit済みだったmutationは最終ledgerに残った。
- condition pre vector `[0]`のcondition/projection checkpoint bodyを回復時に再実行しないguardを設置し、jqによる過去conditionの再評価も検出対象とした。試験はその再実行なしで完了した。
- frame close checkpointと保存frameの`closed_at`が矛盾する単独negative caseは、既存`strict_variable_needs_reconciliation`で停止した（1 passed）。この確認ではDBOS保存checkpointを変更していない。

## 関連回帰・未実施

最終テスト状態の指定D5 I1/I2/I3A/I3Bと関連D1 mutation/variable/durable suiteは `207 passed in 751.16s`。対象は `tests/test_workflow_d5_i1_structured_loops.py`、`test_workflow_d5_i2_structured_loop_execution.py`、`test_workflow_d5_i3a_scoped_variables.py`、`test_workflow_d5_i3b_durable_loop_execution.py`、`test_workflow_d1_i4c_mutations.py`、`test_workflow_d1_i7b_variable_runtime.py`、`test_workflow_d1_i7c1_durable_execution.py`、`test_workflow_d1_i7c2_isolated_runtime.py`。

Agent dispatch/classification/admission、運用Bridge再起動、DB migration、任意rewind、checkpoint消失後の再構築、全異常組合せ、full pytestは対象外またはNOT_RUN。今回の限定回復 sliceではI4へ進む阻害は確認していない。I4自体の受入を意味しない。
