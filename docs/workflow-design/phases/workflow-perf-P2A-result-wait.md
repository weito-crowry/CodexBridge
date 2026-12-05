# Workflow 性能 P2-A — DBOS result wait の実効コスト

## 結論

P2-A の調査・A/B計測を完了した。D6 tree projection、D6 projection race、D4 fake-provider recipe は、対象となる test-owned result wait がすべて DBOS 3.4.0 の Future-backed handle で、通常成功時には polling_interval_sec が使われなかった。0.1秒指定の計測値が一部速くなったrunもあるが、result poll、poll用SQLite readは0回であり、interval変更による改善とは判定できない。test-only変更は採用しない。

native crash/replay は既定設定の観測だけを1回行った。recovery後のretrieve handleはPolling-backedで、実際に6.331秒のresult waitを計測した。ただしworkflowのreplayと並行する待ち時間を含み、最後のpoll後の結果検出遅延は最大でも既定の1秒間隔未満である。crash/recoveryのタイミングは変更せず、A/Bもしない。

## 基点と実行条件

| 項目 | 値 |
|---|---|
| branch | codex/workflow-perf-p0-p1-profile |
| P2-A計測開始時HEAD | 9c0ec5402fade74c048e5ef246a614b98bfebc0c |
| origin/dev | e264c032b35f0f170c80d6cf5c2030d896679817 |
| 環境 | Windows 11 build 22631、Python 3.14.10、pytest 9.1.1、DBOS 3.4.0、論理CPU 8 |
| basetemp | %LOCALAPPDATA%\Temp\wfp241-p2a-c4ab0c21\b （同じ短い固有パスを各runで使用） |
| raw / runner | %LOCALAPPDATA%\Temp\wfp241-p2a-c4ab0c21\ |

各pytest runは同じbasetempを使い、pytestがrun開始時にその隔離ディレクトリを初期化した。JUnit、console log、イベントJSON、cacheはbasetempの外でrun別に保存した。全体pytest、実Agent/Codex、運用worker、xdistは使っていない。D4はFake Providerを使う既存nodeのみ実行した。#232 checkpointの再調査・変更はしていない。

## DBOS 3.4.0で確認した公開APIとhandle分岐

確認対象はcheckoutの.venvに実際に入っているDBOS 3.4.0のコードであり、最新公開docsの記述から推定していない。

| API / class | インストール済み実装 |
|---|---|
| DBOS.start_workflow | _core.start_workflowを呼ぶ。新規実行を同一DBOS processのexecutorへsubmitした場合はWorkflowHandleFutureを返す。親workflowで既に記録済みのchild、execute_workflow=False、既存workflowへattachした場合、既に実行不要またはterminal状態の場合はWorkflowHandlePollingを返す。 |
| DBOS.retrieve_workflow | _dbos.pyの実装は常にWorkflowHandlePollingを返す。existing_workflow=Trueでは先にstatusを確認する。 |
| WorkflowHandleFuture.get_result(*, polling_interval_sec=1.0) | 引数は公開signatureにある。通常はfuture.result()を待ち、polling_interval_secを使わない。FutureがDBOS cancellation例外を返した場合のfallbackだけ、SystemDatabase.await_workflow_resultへ引数を渡す。 |
| WorkflowHandlePolling.get_result(*, polling_interval_sec=1.0) | 引数をSystemDatabase.await_workflow_resultへ渡すため、Polling handleでは実効的に使用される。 |
| SystemDatabase.await_workflow_result | check_workflow_resultを繰り返し、NoResultならpolling_interval秒sleepする。各checkは_read_workflow_result_rowのresult row SELECTを行う。 |

参照したインストール済みソースの主な箇所は、dbos/_core.py:147, 187-293, 1448-1561、dbos/_dbos.py:1871-1890, 2087-2100, 4351-4378、dbos/_sys_db.py:2719-2767。

## 計測方法と区分

- 外部Temp runnerとpytest plugin、child-only sitecustomize wrapperを使用した。製品コード、tests、site-packages、pytest設定は変更していない。
- 0.1秒への変更は、D6 native executorのchild_call_handlerにあるhandle.get_result()（src/codex_bridge/workflows/d6_native_executor.py:660）だけに限定した。既定条件は引数を渡さず、比較条件だけpublic get_result(polling_interval_sec=0.1)を渡した。その他のhandle、sleep、DBOS設定は変更していない。
- Wrapperはget_resultのcallsite/class/wall/thread CPU、Future完了callbackからget_result復帰までのgap、SystemDatabase.await_workflow_resultのcall/check/read/wall、SQLite system DB engineのSELECT数を記録した。SQL文、workflow ID、result payloadは記録していない。
- time.sleepはglobal patchを使わず、DBOSの対象module参照だけを同じsleep引数へ委譲する計測proxyで呼出し元を記録した。DBOS notification poller、durable DBOS.sleep、DBOS.destroyのsleepを識別した。これは計測だけで、sleep時間を変えていない。
- pytest call wall、pytest session wall、親process CPU、子process CPUを分離した。subprocess.run spanは親threadが観測した子Python実行のwallで、子単体のwall時計値とは区別した。子CPUはchildsitecustomize初期化後のprocess_time_nsで、Python起動初期分を含まない。crash nodeのos._exit processはatexit記録が残らず、そのprocess CPUは未計測。
- SQLite数は、計測対象processのDBOS SystemDatabase SQLAlchemy engineで観測したSELECT数。result-wait contextとその他を区別した。D6 ledgerなど別connectionの全SQLite query総数ではない。
- get_resultのwallは実workflowの実行・replayを含むinclusive時間。root waitとchild join、background threadのsleep wallは重複・並行するため加算しない。
- 最初のtree default探索runは実callsite関数名の判定を修正する前で、intervalは変更されていない。handle型とsleep由来の発見用としてのみ扱い、下表のA/B数値には判定修正後に同じrunnerで再実行したdefaultを使った。

## D6 A/B結果

各runは同一HEAD、同じbaseline node、同じisolated basetemp、同じwrapperを用いた。raceの0.1秒条件だけ、観測された大きなwall差の再現確認として1回追加した。全runは1 passed / 0 failed / 0 skipped。

| node / interval | pytest call wall | pytest session wall | 親processが観測したPython subprocess.run wall | D6 child join |
|---|---:|---:|---:|---|
| tree / default 1.0秒 | 27.60秒 | 30.944秒 | 24.262秒 | 8回、全件Future |
| tree / 0.1秒 | 28.68秒 | 31.475秒 | 25.461秒 | 8回、全件Future |
| race / default 1.0秒 | 31.23秒 | 34.237秒 | 27.620秒 | 8回、全件Future |
| race / 0.1秒 | 26.27秒 | 29.174秒 | 23.272秒 | 8回、全件Future |
| race / 0.1秒 repeat | 28.10秒 | 30.701秒 | 25.207秒 | 8回、全件Future |

測定した子process CPUは、tree default / 0.1が6.547 / 8.438秒、race default / 0.1 / repeatが6.984 / 6.672 / 7.391秒。pytest親process CPUは順に2.625 / 1.719 / 1.797 / 1.656 / 1.578秒だった。親CPUと子CPUを合算していない。

treeのcall wallは0.1秒条件で1.08秒（3.9%）増えた。raceは最初の0.1秒runが4.96秒（15.9%）短く、repeatは28.10秒でdefaultより3.13秒（10.0%）短かったが、最初の0.1秒runより1.83秒長かった。これらの8 child joinはすべてWorkflowHandleFutureで、各runのDBOS await_workflow_result / poll check / result row read / wait SELECTは0回。0.1秒値は公開引数としてFuture.get_resultに渡ったが、成功したFuture.result()経路では参照されない。したがってraceで見えた約5秒差をpoll interval効果と扱わない。child workflow自体の実行時間もrun間で変わり、join完了後から親get_result復帰までのcallback gap平均はtree default/0.1で6.391/7.117ms、race default/0.1/repeatで9.186/6.208/7.251msだった。

DBOS system DBのresult-wait SELECTは全D6 A/B runで0。その他のsystem DB SELECTはtree 384/389、race 394/382/386で、result polling由来ではない。間隔短縮によるpoll DB負荷増加も観測されていない。

## 1秒sleepの呼出し元

| node / 条件 | DBOS await_workflow_result | SQLite notification poller | durable DBOS.sleep（同期） | DBOS.destroy |
|---|---|---|---|---|
| D6 tree default | 0 poll / 0 sleep | 22回、22.109秒 | 0 | 1回、1.009秒 |
| D6 tree 0.1 | 0 poll / 0 sleep | 23回、23.157秒 | 0 | 1回、1.000秒 |
| D6 race default | 0 poll / 0 sleep | 25回、25.133秒 | 0 | 1回、1.000秒 |
| D6 race 0.1 | 0 poll / 0 sleep | 21回、21.098秒 | 0 | 1回、1.000秒 |
| D6 race 0.1 repeat | 0 poll / 0 sleep | 23回、23.090秒 | 0 | 1回、1.000秒 |
| D4 fake-provider | 0 poll / 0 sleep | 75回、76.203秒 | 0 | 計測上なし |
| D6 native crash/replay | 11 poll、11 row read/SELECT、6回sleepで6.044秒 | 8回、8.033秒 | 計測上なし | 1回、1.001秒 |

SQLiteSystemDatabaseのnotification pollerはdbos/_sys_db.py:4244-4250にあり、通知を待つbackground threadが既定1.0秒でsleepする。D6 tree/raceとD4ではnotification mapが空で、そのthreadによるSQLite SELECTは0回だった。これらのsleepはworkflow work/result waitと並行して進み、wall値を削減可能なresult-wait時間として足し合わせられない。DBOS.destroyの1秒sleepもresult pollingではない。durable DBOS.sleepはAgent/Codex job poll等の意味を持ち得るため変更していない。

D6 crash/replay nodeでは、4 child joinとroot retrieveを含む5 get_resultがPolling handleだった。4 child joinの合計は0.013秒。root retrieveのawait_workflow_resultなど5 wait callが計6.331秒、11回のcheck/read/SQLite SELECTを行い、sleepは6回だった。wallにはreplay実処理が含まれ、子workflow完了からpollerが検出するまでの実遅延は直接測っていない。crash/recovery経路とsleepを変更対象にせず、0.1秒A/Bも行わない。既定1秒pollの最終検出待ちだけなら理論上1秒未満で、今回の改善基準である2秒以上を裏付けない。

D4 nodeではtest-ownedのget_resultが4回、全件Futureで合計74.194秒のinclusive wallだった。85.93秒のcall phaseには各workflowの実処理が含まれ、result pollingは0回、同期durable DBOS.sleepも0回だった。async sleep経路は今回の同期nodeでは呼ばれていない。

P1のD5長時間recipeは再実行していない。旧rawのsleep合計は172 calls / 174.262秒だがcallsite情報を持たないため、今回の通知poller計測からD5の各sleepを断定しない。D6 crash nodeの最初のos._exit processも終了処理を通らず、process-localイベントのreadbackはできなかった。

## 判定と次段階

- P2-A test-only poll短縮は不採用。主対象のtree/race child joinはFuture-backedでpoll間隔が通常経路に使われず、D4も同じくFuture-backedだった。raceのwall差だけでは、実行経路に存在しないpoll短縮の効果と証明できない。
- Product child joinは実際のchild workflow workを含む。Future完了から親のget_result復帰までは平均約6-9msだった。serial child executionや実処理の並列化は別の製品設計領域であり、今回変更しない。
- crash/replayのPolling-backed root retrieveは実際にDB pollingを行うが、今回のWait wallはreplayを含む。crash/recovery scopeを保ち、intervalもtimeoutも変えない。
- 次の性能候補は、P1で99回/child観測されたD6 graph validationの反復。P1のinclusive計測はtree child 6.787秒、race child 8.188秒だった。別runのinclusive値なので削減見込そのものではない。次段階で同条件の呼出し内訳を確認し、pinned revision・identity・recovery・cross-database rereadを保てる範囲だけを評価する。
- xdist適性はその次に検討できるが、今回未計測・未導入。full suiteのSQLite/DBOS state分離と競合を測る設計が先に必要となる。全体pytestは今回実行していない。

将来の改善受入では同一HEAD・同一runner・同一basetemp長で比較し、対象nodeのpass/fail/skipと既存assertion、isolated DBOS state、receipt replay、tree projection、cross-database raceの再読込を維持する。wall削減だけでなくresult wait呼出し、poll数、SQLite SELECT数、実処理時間を分けて確認し、測定ノイズと区別できない変更は採用しない。

## 実施結果と保護

- 対象node: tree default/0.1、race default/0.1/repeat、D4 fake-provider default、native crash/replay defaultはすべてpass。全体pytest、D5長時間再実行、0.25秒、xdist、運用実機確認は未実施。
- 外部runnerと計測wrapperのpy_compileは成功。文書追加後にgit diff --checkとgit diff --cached --checkが成功した。生ログ、runner、一時basetempはTemp配下のみ。
- 製品コード、tests、DBOS設定、site-packages、pytest設定に差分なし。#242、#243、#221、#232の実装なし。
- .codexbridge-staging/、docs/.phase_c5_attempt_budgets/、指定されたC5 acceptance md/json、tmp/の5未追跡資産は変更・削除・stageしていない。
