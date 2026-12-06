# Workflow 性能 P2-B — D6 graph validation の静的準備再利用

## 結論

Issue #241 のP2-Bとして、D6 revision単位の静的準備をprocess-local cacheで再利用する変更を採用した。各graph validationはresolver、revision identity、contract、bindingを毎回検証し、graph planを毎回再構築する。revision identityの検査後に、canonical definitionとcontract、`max_live_codex_jobs`、validation mode/versionが一致した場合だけ、classification、loop plan、Workflow静的validation、literal child reference抽出の成功結果を再利用する。

tree/raceのafter測定では、cacheは各child processで294 hit / 3 missとなり、classification、loop compile、Workflow static validation、child reference抽出は各297回から各3回に減った。直接cold/warm測定の2 revision graphはwall 1.338秒 / 0.019秒だった。実DBOS nodeのwallはrunごとのworkflow実行・待機の差が大きく、全体wallの改善とは判定していない。

## 基点と実行条件

| 項目 | 値 |
|---|---|
| Issue | #241 P2-B |
| branch | `codex/workflow-perf-p0-p1-profile` |
| 開始時HEAD / before base | `89b8daaa83fd102b8cf23851f49239e74d0d342b` |
| `origin/dev` | `e264c032b35f0f170c80d6cf5c2030d896679817` |
| 環境 | Windows 11 build 22631、Python 3.14.10、pytest 9.1.1、DBOS 3.4.0、論理CPU 8 |
| 同一basetemp | `%LOCALAPPDATA%\Temp\wfp241-p2b-20261206-89b8daaa\b` |
| raw / 外部runner | `%LOCALAPPDATA%\Temp\wfp241-p2b-20261206-89b8daaa\` |

before/afterのtreeとraceは、P2-Aから引き継いだ同じ外部runner、同じbasetemp、同じ対象nodeで各1回実行した。各runのJUnit、pytest summary、親子process event、対象関数の計測JSONはbasetemp外に保存した。テストの一時stateはbasetemp内に作られ、運用state、設定、実Agent/Codex、実workerには触れていない。

最初のbefore-tree試行では全関数を通す`sys.setprofile`診断を使い、子workerの120秒timeoutに達したため中断した。このrunは性能値に含めず、rawをTempに残した。以降は対象関数だけを包む軽量wrapperをbefore/after共通で使い、global profilerは使っていない。

## 実装内容と維持したfresh check

- `_prepare_revision_static_cached` は `functools.lru_cache(maxsize=128)` のprivate cache。cache keyは、`_validate_revision_identity` が確認したdetached definitionのcanonical JSON、`_required_contract` が取得したcanonical contract JSON、`max_live_codex_jobs`、`d6-graph-static-v1` validation mode/version。
- `_validate_revision_identity` と `_required_contract` はcache hitでも実行する。source SHA、canonical definition/hash、contract JSONの一致、contract再compile、contract/binding digestを再確認する。
- resolverはliteral child referenceごとにgraph validationごとに呼ぶ。返されたrevisionのID/revision一致、cycle、node/edge上限も毎回確認する。root sentinel、graph node/edge順、canonical JSON、graph digestは変更していない。
- cache値はfrozen record内のtask tree kind、Agent有無、D5 schema view有無、immutableな `(node_pointer, callee key)` tupleだけ。`TaskCall`、task spec、definition、contract、binding、graph、snapshot、resolver結果、DB/ledger、manifest/anchor、projectionは保存しない。LRUは成功結果だけ保持する。
- canonical definitionまたはcontractが64 KiBを超える場合はcacheしない。jq `import` / `include` / `module` expressionがあるdefinitionもcacheを迂回し、外部module依存のcompileを毎回実行する。
- cache hitではofficial schemaを毎回fresh readし、D5の場合はdetached definitionからvalidation viewを再生成してschemaを検証する。既存のstrict JSON、contract、official schema、structured loop compilerのbounded cache設計に合わせており、#232のcheckpoint cacheやWorkflow snapshot cacheは追加していない。
- public `verify_d6_root_context` の検証やsupplied planの再計算は変更していない。snapshot、anchor、ledger、receipt、projection、DBOS wait、sleep、timeoutも変更していない。

## 計測方法と限界

- P2-A外部runnerに、graph moduleの `validate_d6_definition`、`_validate_revision_identity`、`_required_contract`、classification、loop compile、Workflow validation、literal reference parse、`verify_d6_root_context` のcall/wall/thread CPU計測を追加した。値はprocess/thread別JSONに保存した。
- function wall/CPUはinclusive値で、親関数と子関数が重なる。異なる関数のinclusive値は合算しない。P2B関数CPUは対象process内のthread CPU、pytest summary CPUは親pytest process、child event JSONのprocess CPUはsitecustomize開始後のworker process CPUとして別々に扱う。
- DBOS `get_result`、Future child join、notification listener sleep、SQLite SystemDatabase SELECTも外部wrapperで記録した。`get_result` wallにはworkflow実行が含まれる。root wait、child join、background poll sleepは並行・包含する時間があるため合算していない。sleep累積を削減可能時間とはみなさない。
- snapshot reopen自体はpytest parent process側で呼ばれ、今回の軽量wrapperはchildsite側にだけ設置された。このため `reopen_from_binding` / `open_verified` / `_open_directory` の実runtime call count/wallは未計測。子側 `verify_d6_root_context` はtree/race各66回を記録した。既存snapshot suiteとtamper assertionは別途実行した。
- SQL数は計測対象child processのDBOS SystemDatabase connectionで観測したSELECT数。D6 ledger等の別SQLite connectionを含む全SQL総数ではない。

## tree / race before-after

全nodeは1 passed、0 failed、0 skipped。call wallはpytest slowest-duration、session wall/CPUは同一runnerのpytest summary、child CPU/SQLはP2-A event JSONから取得した。

| node / 条件 | call wall | session wall | 親pytest node CPU | child process CPU | child SystemDatabase SELECT |
|---|---:|---:|---:|---:|---:|
| tree before | 33.59秒 | 37.867秒 | 1.797秒 | 10.500秒 | 402 |
| tree after | 37.15秒 | 40.232秒 | 2.219秒 | 9.406秒 | 406 |
| race before | 27.59秒 | 30.505秒 | 1.094秒 | 6.922秒 | 386 |
| race after | 39.76秒 | 43.453秒 | 1.297秒 | 13.484秒 | 428 |

| child process関数計測 | before count / wall / thread CPU | after count / wall / thread CPU |
|---|---:|---:|
| tree `validate_d6_definition` | 99 / 8.128秒 / 3.547秒 | 99 / 7.441秒 / 2.297秒 |
| tree `_validate_revision_identity` | 297 / 3.220秒 / 1.031秒 | 297 / 3.730秒 / 1.344秒 |
| race `validate_d6_definition` | 99 / 6.226秒 / 2.375秒 | 99 / 10.260秒 / 4.734秒 |
| race `_validate_revision_identity` | 297 / 2.834秒 / 1.219秒 | 297 / 4.370秒 / 1.500秒 |

graph validationのwall/CPUはinclusiveで、identity値はその内数である。runごとにidentity CPUとDBOS runtime CPUが変動し、raceのafter総wallは増えたため、実DBOS nodeのwall効果は確定できない。treeのgraph validation inclusive値は小さくなったが、tree全体のcall/session wallは約3.6秒 / 2.4秒長い。raceはcall/session wallが約12.2秒 / 12.9秒長い。

race before/afterはいずれも `get_result` 9回、うちFuture child join 8回、DBOS `await_workflow_result` poll 0回だった。outer root `get_result` wallは21.00秒から32.14秒、background notification listenerの1秒sleep観測は22回 / 22.11秒から33回 / 33.25秒に動いた。outer result waitは実workflow処理を含み、notification pollは別threadで並行する。これらの差はcacheの削減対象ではなく、単発runから原因を決められない。

SQLite SystemDatabase SELECT数はtreeで402 / 406、raceで386 / 428だった。cacheはprocess memoryだけを使いSQLを発行しない。run間のSELECT差は既存DBOS実行の変動を含み、cache由来の負荷増加とは判断していない。

## 静的計算の呼出し削減

| child process counter | before tree/race | after tree/race | 変化 |
|---|---:|---:|---:|
| `validate_d6_definition` | 99 / 99 | 99 / 99 | identityとgraph構築は毎回 |
| `_validate_revision_identity` | 297 / 297 | 297 / 297 | 毎回 |
| `_required_contract` | 594 / 594 | 594 / 594 | 毎回 |
| `classify_task_tree` | 297 / 297 | 3 / 3 | 3 unique content以外を再利用 |
| `compile_structured_loop_plan` | 297 / 297 | 3 / 3 | 3 unique content以外を再利用 |
| `_validate_workflow_for_d6` + `validate_workflow` | 297 / 297 | 3 / 3 | 3 unique content以外を再利用 |
| literal child reference parse | 297 / 297 | 3 / 3 | 3 unique content以外を再利用 |
| cache | なし | 294 hit / 3 miss | maxsize 128、currsize 3 |

各after processで300回の`compile_contract`が観測された。297回はidentity検証内の必須再compile、残り3回は3 cache miss時のdetached contract再構築である。

別の短い直接cold/warm計測では、2 revision graphを同一processで連続validateした。coldはwall 1.338秒 / process CPU 0.359秒 / 2 miss、warmはwall 0.019秒 / process CPUはclock粒度未満で0表示 / 2 hit。identityは合計4回、resolverは合計2回呼ばれ、canonical graph JSONとSHAは一致した。cold値にはそのprocessの初回schema validationが含まれるため、実DBOS nodeの削減見込みへそのまま外挿しない。

native crash/replay nodeは1 passedで、子process内のgraph validation 3回、identity 9回、cache 6 hit / 3 miss。Agent dispatch receipt recovery nodeも1 passedで、graph validation 30回、identity 90回、cache 87 hit / 3 missだった。どちらも既存の隔離テストとrecovery assertionを実行し、実Agent/Codexは使用していない。

## 採否、影響見込み、次段階

content cacheを採用する。direct warm runはidentityとresolverを維持したままstatic preparationを再利用し、tree/raceでは同一process内297回のclassification等が3回まで減った。snapshot/ledger freshness、外部jq file依存、schema file freshnessを保ち、SQL操作も導入しない。

実DBOS nodeではworkflow実処理と待機が大きく変動し、end-to-end wall改善は実証できていない。static call数の99%減は確認済みだが、pipeline全体の削減割合はこの1回ずつの比較から推定しない。次段階で同一条件の反復graph計測を行う場合も、identity、resolver、receipt/recovery、cross-database rereadを含む受入assertionを維持する。

P2-Cではxdistを有効にせず、まず適性を計測する。このLRUはprocess-localのためxdist workerごとに独立してwarmし、上限128もworker数ぶん保持される。並列実行のwall差とともに、DBOS/SQLite競合、workerごとのbasetempとstate分離、recovery/raceの実行条件を比較する必要がある。今回xdist、P3/P4、D7/D8は変更していない。

## 検証結果と保護

- `tests/test_workflow_d6_i1a_child_graph.py -k static_revision_cache`: 7 passed。content key、resolver/identity freshness、source/definition/contract tamper、bounded success-only cache、immutable cache value、external jq module bypassを確認した。
- graph/binding/snapshot focused suite: 67 passed、2 skipped。skipはWindowsでsymlink作成が利用できない既存条件。
- 実DBOS: tree projection、projection race、native crash/replay、Agent receipt recovery各1 passed。
- Ruff check / format、mypy `src`（179 files）、対象compileall、module-size gate（24 passed）、`git diff --check`は成功。全体pytest、D5長時間recipe、全体D6受入は未実施。
- raw log、JUnit、runner、diagnostic wrapperはTemp配下のみで、生ログをrepositoryへ追加していない。
- `.codexbridge-staging/`、`docs/.phase_c5_attempt_budgets/`、指定C5 acceptance md/json、`tmp/`の未追跡5資産は変更・削除・stageしていない。

## ChatGPTレビュー後の最終採否

計測・実験の成果は受入となったが、製品cacheは不採用となった。treeのcall wallは33.59秒から37.15秒、raceは27.59秒から39.76秒へ増え、前提としていた「全体wallの顕著な悪化がない」を満たさない。cacheがこの増加を引き起こしたとは断定しない。直接cold/warmの1.338秒から0.019秒という差には既存schema初期化も含まれ、cache単独の効果を分離できていない。このため、`child_workflow_graph.py` のcache実装とその追加テストをP2-A基点へ戻した。ここに記録した元の計測値・実験結果は保持する。
