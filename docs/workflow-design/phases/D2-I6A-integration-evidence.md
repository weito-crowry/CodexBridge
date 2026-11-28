# D2-I6-A 統合検証・実機受入準備 証跡

- **記録日:** 2026-11-29 (Asia/Tokyo)
- **対象branch:** `codex/workflow-d2-i6a-integration-validation`
- **検証base:** `origin/dev` / `24cd0b08ace0a2f347fc342399d8fbfb7daf0d25`（PR #205 merge後の指定SHA）
- **開始状態:** 上記baseとtree一致。protectedな既存untracked pathは名前だけ確認し、読み込み・変更なし。
- **対象環境:** Windows native / Python 3.14.10 / uv 0.13.7。`dev`, `workflows`, `console` extrasを`uv sync --locked --extra dev --extra workflows --extra console`で利用。lockfileと依存定義の変更なし。
- **現在の実装状態:** D2-I6-Aの統合検証・資材作成のみ完了。D2正式設計はDRAFT、production実機受入済みとは扱わない。D2完了はI6-C。

## 全体検証

| Run | 実行内容 | 結果 |
| --- | --- | --- |
| Baseline full pytest（I6-A追加前） | `uv run --locked --extra dev --extra workflows --extra console pytest -o "cache_dir=<外部Temp>"` | 4,277 passed / 24 skipped / 0 failed、56m15s。Windows native、全test path対象。 |
| I6-A focused（最後のassertion追加前） | `uv run --locked --extra dev --extra workflows --extra console pytest -o "cache_dir=<外部Temp>" -q tests/test_workflow_d2_i6a_integration.py` | 4 passed、193.52秒。process kill/recoveryを含む。この後、正常系testにprompt binding/workspace no-change assertionを追加した。 |
| Final full pytest（I6-A変更後） | `uv run --locked --extra dev --extra workflows --extra console pytest -rs -o "cache_dir=<外部Temp>"` | **FAIL**。4,280 passed / 24 skipped / 1 failed、1:17:07。失敗内容は下記。全体pytestは1回のみ実施。 |
| Final assertion追加後の正常系focused確認 | 同じ正常系process integration testを3回、外部Tempのpytest cacheで実行（うち2回はfull suite後） | 3回とも1 passed（73.65秒、73.03秒、71.29秒）。full-suite failureの原因特定や解消を意味しない。 |
| Ruff | PowerShellで`git ls-files -- '*.py'`を列挙し`scripts/phase_c5*`を除外、I6-A testを追加して`uv run --locked --extra dev --extra workflows --extra console ruff check @pythonFiles` | PASS。413 files。repoのuntracked pathはlint対象として読まない。 |
| Ruff format | 同じ413 filesへ`uv run --locked --extra dev --extra workflows --extra console ruff format --check @pythonFiles` | PASS。413 files already formatted。 |
| mypy | `uv run --locked --extra dev --extra workflows --extra console mypy --cache-dir <外部Temp> src` | PASS。164 source files。 |
| compileall | 同じ413 filesへ`uv run --locked --extra dev --extra workflows --extra console python -m compileall -q @pythonFiles`（`PYTHONPYCACHEPREFIX`は外部Temp） | PASS。repoのuntracked pathは対象外。 |
| Diff whitespace | stage後の`git diff --cached --check` | 最終実行後に追記する。 |

最初のbaseline pytestではpytest optionを`--cache-dir`と誤指定し、pytestがcollection前にexit 4となった。optionを`-o cache_dir=...`へ直して1回実行し、baseline結果を得た。このCLI誤りはtest failureやskipではない。追加testの初回Ruff check/formatでは新規testのimport順とformatを検出したため修正し、最終検査はPASSした。

## 隔離Agent worker経路

`tests/test_workflow_d2_i6a_integration.py`はD1-I8-AのWindows native `tmp_path`・実Manager/subprocess・DBOS構成と起動diagnostic contextを再利用する。state/workspaceは各testの新規一時領域。新規loopback fake HTTP server以外へは接続しない。

| 項目 | 結果 |
| --- | --- |
| Saved definition validate/register/admit | PASS。既存HTTP endpointでvalidate、immutable definition register、saved run start。 |
| Agent provider経路 | 実`CodexAgentProvider`/HTTP clientとManager起動worker subprocess/`worker_entry`/DBOS。test configのみstrict Agent/runtimeを明示ON。旧Codex-job flagはOFFのまま。 |
| fake API範囲 | `127.0.0.1`専用。external Codex responseだけ模擬。実Codex/Bridge/database/config/sessionは使わない。 |
| 正常workflow | PASS。JSON wait=true、wait=false→observe→wait、dedicated input threadへのcontinue。3回のAgent dispatch POST、operation ledgerはinvoke 3 / observe 1 / wait 1。D1 variable/binding値がfake request bodyに展開され、workspaceは無変更。 |
| read-only ledger API | PASS。`agent-invocations` list/detailを取得。usageは`null`。GET前後で`agent_invocations.sqlite`のSHA-256不変。本文はAPI projectionへ出ない。 |
| confirmed receipt後kill | PASS。fake status GETのbarrierでreceipt保存後・workflow result保存前に停止。read-only ledgerで`ACCEPTED`、exact thread/turn handle、result未保存を確認。process PID/creation time/command lineを照合し、そのManager所有workerだけkill。same runを`mode=recover`で再開し、POSTは合計1回のまま、handleと`SUCCEEDED` resultを保持してworkflow成功。 |
| `MAYBE_SENT`後kill | PASS。fake serverがPOST bodyを受信しresponse前にbarrier。read-only ledgerは`MAYBE_SENT`、receipt/resultなし。process identityを再照合し、そのworkerだけkill。同run recoverは再POSTせず、logical result `UNKNOWN` / `dispatch_uncertain`、workflow成功、shutdown `ownership_complete=false` / owned turns空を確認。 |
| simulated / unrun | external Codex turnだけfake。Bridge本体やApp Serverを模擬していない。実機Codex、real Bridge、real DB/config、live thread、手動interrupt/timeoutはNOT_RUN。 |

kill境界は任意sleepではなくHTTP event/barrierで同期し、worker exit後にbarrierを解放した。process identityは`psutil`のPID creation time/command lineとmanager subprocess handleで照合。kill対象は本testでmanagerが生成した単一worker subprocessだけ。production fault hookやruntime変更は追加していない。

I4-Bの既存runtime testsはbaselineおよびfinal full suite内で実行する。startup `409`の新規再発はI6-A追加test中に観測していない。既存diagnosticsで再発を追う必要がある条件は発生していないため、成功再実行で失敗を消していない。

### Final full-suiteの1 failure

`test_acceptance_assets_validate_register_and_run_through_real_worker_process`がstatus `succeeded`を期待した箇所で失敗した。実測はAPI status `needs_reconciliation`、`worker_state=failed`、`reason_code=strict_execution_uncertain`、worker exit code 1 / `worker_exit_nonzero`。run artifactのread-only確認ではDBOS status `ERROR`、DBOS `operation_outputs` 0件、Agent invocation 0件だった。

同じartifactから保存定義のstrict validation、classification、task map、Agent target binding、`validate_workflow`は再確認できた。失敗直後のfocused正常系再実行2回は通ったが、suite文脈の発生原因は特定できていない。これは未解決FAILとして扱い、環境依存または製品不具合のいずれとも断定しない。成功したfocused再実行でfull-suite failureを取り消さず、原因確認のないproduction変更や広範な再実行はしていない。

`-rs`で報告された24 skipはWindowsで利用できないsymlink/privilege条件によるものと、`test_workflow_d1_i2_windows_guard.py:272`の非Windows専用guard。既存D1-I8-AとD2-I1〜I4-Bの対象testは同じfull suiteで通過した。

## I6-B受入資材

再利用可能なstrict definition、contract、input exampleは[`d2-i6b-agent-acceptance`](d2-i6b-agent-acceptance/)に保存した。testはfixture上でstrict validate/classificationに加え、実API validate/register/admit/runを通す。無害な短文分類・短い返答だけを使う。実機のmodel/effortはoperatorが現在のcapability catalogから選ぶ。明示full accessは使わずinherit。

Operator手順は[D2-I6B-operator-acceptance.md](D2-I6B-operator-acceptance.md)に記録した。current Bridgeの対象branch/commit、userによるconfig opt-inと再起動、dedicated thread作成、exact validate/register/run/status/result/invocation endpointsとpayload、安全なtoken扱い、確認結果と停止条件を記載。I6-Bの実機作業は今回実行していない。

## 既存仕様・非回帰・制約

- baselineおよびfinal full pytestで既存D1-I8-A統合test 7件とD2-I1〜I4-B test群を実行。final full suiteの他のtestはpass/skipしたが、上記I6-A正常系testの1 failureが残る。
- `usage_supported=false` / `usage=null`は受入済み。再調査しない。
- D3以降、GUI編集/MCP管理拡張、Issue専用機能、固定回数/予算/期限、自動再試行は追加していない。
- 実機interrupt/timeout-after-observeはNOT_RUN。短い安定した実機手順の主経路に入れず、必要時はI6-Bで独立タイミングシナリオとして扱う。
- 初回追加testではAPI fixtureへlow-level Storeを渡したためvalidate APIが500となり、D1と同じRepository wrapperへ直して解消。追加testでdefinitionの`.`が直前task出力へ変わることを検出し、元入力を必要とするAgent nodeに`input.from: ${ $context }`を明記した。その後、最後のprompt binding/workspace assertionを加える前にfocused 4件PASS。最終assertion後は正常系testを3回focused実行してPASSし、全体suiteでは1回FAILした。
- 初回focused実行のfailureはAPI repository wiring、definition input context、test expectationのstrict result表示に限定され、production codeの不具合ではない。上記修正後に再検証した。
- 保護対象`.codexbridge-staging/`, `docs/.phase_c5_attempt_budgets/`, 既存C5証跡、repo `tmp/`, `tmp/mcp-inbox`は内容を読み込まず、変更・削除・移動していない。pytest/mypy/compileall cacheは外部Tempに置いた。

## Commit / push

- **実装commit:** `c03f1cded79cd3b0a072bdb95601e03ec1182024`。I6-Aのtestと受入資材を含む。
- **最終branch HEAD:** 証跡更新commit後のSHAは最終作業報告に記録する。
- **push:** `origin/codex/workflow-d2-i6a-integration-validation`へ通常pushし、結果は最終作業報告に記録する。
- PR作成、merge、force push、公開rebase、tag/release、本番反映は行わない。
