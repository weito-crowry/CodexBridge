# R1-E: 回帰・障害注入・実機受入証跡

## 対象と境界

- 基点: `dev` `735bc2f9b8847a4bc7d381060c7ec3afef74738`
- 対象: R1-A〜D総合回帰、D5/D6 replay・fault injection、旧Run read-only解析、隔離worker recovery、PED有無の同一fixture性能比較
- R2/R3、UI/APIの追加はなし。実Bridge再起動、実Agent/Git dispatch、state/config変更は行っていない。

## 回帰と隔離integration

実行コマンド:

```powershell
uv run --no-sync pytest -q tests/test_workflow_execution_checkpoints.py tests/test_workflow_d1_i7c2_execution_checkpoints.py tests/test_workflow_recovery_analyzer.py tests/test_workflow_d6_i3a_native_child_execution.py tests/test_workflow_d6_i4_recovery.py tests/test_workflow_d6_i0_native_child_recovery.py tests/test_workflow_d6_i5c1_reservation_storage.py tests/test_workflow_d6_i5c2_production_integration.py
```

結果: **117 passed in 483.34s**。

確認した範囲:

- PED storageのappend-only、dedupe、missing/null、read-only open、capacity/fault injection。
- 既存通常strict実行、D5 nested loop、zero iteration、control transfer、replay、Agent FAILED envelope、checkpoint write/evidence失敗時のworkflow結果とdispatch count。
- D6 root/child PED identityとreceipt evidence、native child result replay、worker crash後のrecovery、二重child dispatchなし、missing/mismatched evidence、root/child PED故障時の結果維持。
- RecoveryAnalyzerのformat 2/3 binding、old run without PED、PRE/POST欠損、digest mismatch、unknown/uncertain evidence、変数mutation整合性、保存済みAgent final text再解析。
- production integration testはASGI serviceと隔離native workerを起動し、fake pure operationを使った。実外部Agent/Git dispatchは行っていない。

## 稼働Bridgeと指定旧Run

- listener 18000/18001は同一の`python -m codex_bridge` processで稼働中だった。CLIにconfig、allowed-root、state-rootのoverrideはなかった。稼働設定を変更せず、現在のmanaged config sourceとdefault Workflow state-root解決をread-onlyで確認した。allowed_rootsは8件。
- 指定run `run-fcb71b07695d41bdab01f961eba27773` はstate rootに存在した。正規read-only reservation readで得た期待identityをAnalyzerへ渡し、format 2 bindingは`verified`。Analyzerのstrict reservation検証も成功した。
- 結果: DBOS `SUCCESS`、variable frames/states/mutationsは1/2/3、PEDは欠損、Agent saved-text reparseは1件で`mismatch`、childrenは0。Continuationはterminalにより`NOT_ELIGIBLE`、derived checkpoint restorationはPED欠損により`UNKNOWN`。
- Analyzerの前後でrun directory内20ファイルをfingerprint比較し、ファイル集合・内容は不変（0 changed）。Runへの書込みやbackfillはない。
- state rootのrun directoryを列挙し、既存`execution_checkpoints.sqlite`を検索したが0件。既存PEDありrunのdogfoodは**NOT_RUN: candidateなし**。
- bridge listener/processを止めず、再起動なし。環境のprocess-specific environment block自体は取得していない。現在のプロセス環境でmanaged config sourceを解決し、CLI overrideなしの起動情報と照合した。この範囲を超えるruntime環境一致の独立検査はしていない。

## PED性能測定

### 条件

- Windows 11 build 22631、Python 3.14.10、CPU: Intel64 Family 6 Model 60 Stepping 3。
- SHA: `735bc2f9b8847a4bc7d381060c7ec3afef74738d`。
- `ExecutionCheckpointStore` APIだけを一時ディレクトリで測定。PEDあり/なしで同一のdeterministic node identity、input/output、variables、controlを生成した。
- pair時間はfixture object生成とPED PRE+POST appendを含む。DB初期化と`list_checkpoints(limit=1000)`は別計測。外部provider、DBOS worker、definition compile、全Workflow実行時間は含まない。
- 各case一回の逐次測定。OS cacheはflushしていない。p95はper-pair sampleのnearest-rank。

### 64-byte output / 64-byte variables

| Node pairs | Mode | Elapsed | 平均/pair | p95/pair | Process CPU | DB bytes | Invocations | Checkpoints | Payload rows | Unique payload bytes | Evidence refs |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | PEDなし | 0.372ms | 0.003ms | 0.004ms | timer resolution未満 | 0 | 0 | 0 | 0 | 0 | 0 |
| 100 | PEDあり | 3.221s | 32.206ms | 36.111ms | 703.125ms | 471,040 | 100 | 200 | 402 | 24,376 | 0 |
| 500 | PEDなし | 1.791ms | 0.003ms | 0.003ms | timer resolution近傍 | 0 | 0 | 0 | 0 | 0 | 0 |
| 500 | PEDあり | 15.399s | 30.795ms | 36.606ms | 2,656.250ms | 1,871,872 | 500 | 1,000 | 2,002 | 123,176 | 0 |
| 1,000 | PEDなし | 3.695ms | 0.003ms | 0.004ms | timer resolution未満 | 0 | 0 | 0 | 0 | 0 | 0 |
| 1,000 | PEDあり | 33.424s | 33.421ms | 39.584ms | 7,656.250ms | 3,661,824 | 1,000 | 2,000 | 4,002 | 246,678 | 0 |

### payload/variable byte sizeの影響（各100 pairs）

| Output bytes each | Variable bytes each | PEDあり elapsed | 平均/pair | p95/pair | Process CPU | DB bytes | Unique payload bytes |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,024 | 64 | 2.677s | 26.768ms | 29.059ms | 500.000ms | 671,744 | 216,376 |
| 64 | 1,024 | 2.962s | 29.618ms | 35.618ms | 343.750ms | 466,944 | 25,336 |
| 8,192 | 4,096 | 3.625s | 36.246ms | 40.450ms | 609.375ms | 2,179,072 | 1,654,008 |

500 pairsのPED caseでは`list 1,000`が1,015.351ms、1,000 pairs caseでは1,071.493ms。

### #2277のR1-B測定との比較

| 指標 | R1-B #2277 | R1-E 500 pairs | 差分 |
| --- | ---: | ---: | ---: |
| Append pair elapsed | 18.7s | 15.399s | -3.301s (-17.7%) |
| Append pair平均 | 37.403ms | 30.795ms | -6.608ms (-17.7%) |
| Append pair p95 | 50.861ms | 36.606ms | -14.255ms (-28.0%) |
| list 1,000 | 1,805ms | 1,015.351ms | -789.649ms (-43.7%) |
| DB size | 1.45MB | 1,871,872 bytes | 約0.42MB増 |

pair数とPRE/POST件数、API層は対応する。一方、#2277にはpayload/variable byte sizeとstorage breakdownがなく、このDB容量差からコードの増減や容量上の劣化を結論づけない。同一fixture内ではPEDなしbaselineに対するPED call costを比較できた。上の測定はisolated store APIの計測で、production Workflow全体のthroughputや実機Agent待ち時間を表さない。

上限（payload 16 MiB/item、unique payload 256 MiB/run、checkpoint 100,000/run）はADRの既存契約を維持。実測最大は2,000 checkpoints / 3,661,824 DB bytesで上限到達なし。capacity error経路は上記117件の既存limit-injection regressionで確認し、実容量上限までの負荷試験は行っていない。

## 静的検査

- `uv run --no-sync ruff check src tests`: PASS。
- `uv run --no-sync ruff format --check src tests`: PASS（589 files already formatted）。
- `uv run --no-sync mypy src`: PASS（277 source files）。
- `uv run --no-sync python -m compileall -q src tests`: PASS。
- `git diff --cached --check`: PASS（stage対象は本証跡とADR 0008のみ）。

## 未確認と受入判断

- **PASS:** R1-A〜Dの指定回帰と隔離worker/production integration。全117件。
- **PASS (read-only):** 指定format-2旧RunのAnalyzer dogfood。ファイル前後fingerprint一致。
- **PASS (isolated):** 100/500/1,000 pairsのPED有無、output/variable sizeの測定。
- **NOT_RUN:** 既存PEDありrunのdogfood（state rootにcandidateなし）。
- **NOT_RUN:** 稼働Bridge再起動、実Agent/Git dispatch、実環境容量上限到達、R2/R3/UI/API work。
- **LIMIT:** Bridge process environment blockを直接読まず、currently resolved managed configと起動引数から設定を照合した。全Workflowのend-to-end性能は未測定。
