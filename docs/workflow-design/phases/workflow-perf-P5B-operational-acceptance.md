# Workflow性能改善 P5-B — 実運用限定受入

## 判定と範囲

- 対象: Issue #241 の性能改善スコープにおけるP5-B限定実運用受入。実施時のコードはdev commit `9a2d998273e1f454899ccc78531d32e38dc100e7`。
- ChatGPTレビューにより記録した限定受入は承認済み。#241はclose済み。これは記録した2つのpure saved runと状態同期の受入であり、Workflow全体、D6全運用、formal design全体の承認ではない。
- Bridge/Consoleを再起動せず、稼働中Bridgeへ許可されたlocal authenticated API smokeを行った。実Agent/Codex dispatch、定義の作成・変更、手動DB更新、設定変更はない。
- 既存のD6-I6 pure root/child saved definition revision 1を、同じ入力・同じ既存許可workspaceで逐次2回実行した。定義sourceはrepository recipeと一致し、Agent/Codex callを含まない。各POSTは一度だけ送信し、応答不明時の再送はしなかった。

## 実行環境と証跡

- 実行checkout/branchは`dev`、HEADと`origin/dev`は上記SHAで一致。再起動後のBridge processはこのcheckoutの`src/codex_bridge`をimportし、Python 3.14.10を使用していた。既存`.venv`のsync/reinstallはしていない。
- APIはloopback上の正規authenticated saved-run endpointを使用。ローカルclient timeoutは180秒。実測の2 POSTはいずれもHTTP 202。
- 入力は両runで`pure/input.example.json`。実運用config本文、token、state path、allowed-root一覧、既存候補のID、workspace pathはこの文書に含めない。
- 詳細なMarkdown/JSON集計は `%LOCALAPPDATA%\Temp\cbp5b-tg389ncg\acceptance.md` と `acceptance.json` に保存した。repositoryにはrawログや秘密を追加していない。

## 逐次runの結果

| Run | client request ID | run ID | workflow ID | POST wall | raw terminal / worker | business result |
| --- | --- | --- | --- | ---: | --- | --- |
| 1 | `p5b-3bbaecc312694345b7e5b86784982231` | `run-06adfd002c6b4c6ca64be0c24dddd547` | `27a7e3ff-e33d-4c51-8c90-d7394db82558` | 52,772.5 ms | `succeeded`; `completed`, exit 0 | `accepted=true`, `seen=2`, `verdicts=["NG","OK"]` |
| 2 | `p5b-a2702806b1974982a10fe0c2f1c6d33d` | `run-0fd6c1d10c6341668d1302560ec56aff` | `071ba1af-00a4-4422-87cb-797ef94618dc` | 6,680.5 ms | `succeeded`; `completed`, exit 0 | `accepted=true`, `seen=2`, `verdicts=["NG","OK"]` |

両runでread-only/query-onlyのrun-local DBOS SQLite確認はroot SUCCESS 1件、child SUCCESS 2件、child link 4件で、3 workflowすべてSUCCESSだった。business resultも保存recipeの期待値に一致した。

## Admission・worker lifecycle

| 観測 | Run 1 | Run 2 |
| --- | ---: | ---: |
| POST開始から`request_reserved`まで | 47,882.8 ms | 1,578.4 ms |
| `request_reserved`から`dbos_ready`まで | 4,523 ms | 4,668 ms |
| response後のterminal state event | 6,145.3 ms | 6,130.9 ms |
| `worker_exited`からterminal state event | 262 ms | 282 ms |
| readiness deadline event | 0 | 0 |

両runとも`worker_exited`がterminal `workflow_state_changed`より先に記録された。初回responseはrunがまだ`running`の時点で返り、worker exit後にterminal同期された。各POSTからterminal確定までの時系列はTemp証跡に記録している。

Run 1開始時のread-only ledger aggregateではraw active candidateが16件だった。初回admissionのcandidate検証中に、次の15件がauthoritative projectionを経てterminalへ同期された。

| 同期後state | format | 件数 |
| --- | --- | ---: |
| `failed` | v2 | 1 |
| `failed_to_start` | v2 | 2 |
| `succeeded` | legacy/missing | 1 |
| `succeeded` | v2 | 9 |
| `succeeded` | v3 | 2 |

| 観測点 | raw active candidate |
| --- | ---: |
| Run 1 POST前 | 16 |
| Run 1 terminal観測時（responseから約6.1秒後） | 1 |
| Run 2 POST前 | 1 |
| Run 2 response直後 | 2 |
| Run 2 terminal後 | 1 |

Run 1のresponse時点ではcandidate数を直接sampleしていない。HTTP responseは`running`で、その約6.1秒後のterminal観測時には1件だったため、response時点は既存v3候補1件と新規run 1件の計2件と推定する。Run 2はresponse直後に2件を直接確認した。Run 2後も既存のraw v3 `running` candidate 1件が残ったが、個別再投影・修復はしていない。

この観測は通常のadmissionが初回POST時に15件を同期したことを示す。初回52.773秒と2回目6.681秒、予約前47.883秒と1.578秒の差は、同一SHA・runner・定義・入力・workspaceでの逐次比較だがcandidate setが変化しているため厳密なA/Bではない。15件の同期は初回の長いadmission区間を支配した強い証拠だが、47.883秒すべてをterminal同期の純粋な実行時間とは断定しない。P3-Bの62.983秒、D6-I6の81.832秒は別時点・別条件の過去観測であり、直接A/Bではない。

## GETとtasks projection

両runでresult GETとtasks GETはHTTP 200だった。GET前後のrequest row identity/state/updated_atは変化せず、GETによるledger書込みは観測されなかった。Run 1のGET所要時間はresult 643.6 ms、tasks 401.7 ms。Run 2はresult 385.8 ms、tasks 288.3 ms。

Run 2のtasks response coverageは`unavailable/run_integrity_invalid`だった。ChatGPTがGitHub上で確認したコードでは、`task_projection.py::_verified_run_source`が`verify_strict_reserved_readonly`を呼び、同関数はlegacy/v2のみを許可して`STRICT_V3`を拒否する。今回の結果はこのv3 read API対応不足として#245に分離する。run内部例外は取得しておらず、Run 1のtasks coverage値も保存していないため、実行破損や性能回帰とは判定しない。

## 残課題と範囲外

- **#242**: definition一覧GETの10秒timeoutが残る。smokeでは再試行せず、既存definitionを別のread-only経路で確認してsaved-run POSTを行った。
- **#243**: 既存の不確定raw v3 `running` candidate 1件が残存。今回の個別再投影、手動reconciliation、DB書込みは行っていない。
- **#221**: 今回はreadiness deadlineを発生させず、境界raceも再現していない。過去の歴史的原因は未確定。
- **#245**: v3のtasks/task-events read API対応。今回観測したcoverage不足を実行破損と誤認しないよう別工程へ切り分けた。
- **P3-C**: readiness/GET高速化は実運用での効果確認まで保留。
- P5-A全suiteは別条件の8-worker runで4,922 collected、4,891 passed、4 failed、27 skipped、pytest/driver exit 1だった。4 failureは既知Console failureと同じnode。今回のcloseoutはこの結果を変更せず、全suiteを再実行していない。詳細は[P5-A記録](workflow-perf-P5A-integrated-test-acceptance.md)。
- formal D1–D6 design statusはDRAFTのまま。今回の限定smokeはformal designやD6全運用受入の承認ではない。D7は性能改善工程と独立に再開可能。

## 操作境界

許可された2件のsaved-run POSTと、それに伴うadmission/worker lifecycleの状態同期のみ実施した。実Agent/Codex、saved definitionの作成・編集、運用config変更、手動SQLite更新、既存Bridge/Console再起動、追加profiling、D6全受入、全pytestは行っていない。
