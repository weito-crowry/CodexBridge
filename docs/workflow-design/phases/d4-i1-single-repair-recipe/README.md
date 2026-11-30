# D4-I1 単一修正の保存recipeと隔離fixture

## 状態と資材

formal design statusはDRAFTのままです。このrecipeは承認済みD4-I1仕様に沿って既存D1/D2/D3 wireを合成します。新しいruntime、command runner、adapter、DB、flag、APIを追加しません。D4-I2は2026-11-30の限定実機runでoperator報告の13/13 checks PASSと独立post-test 3/3 PASSを得て、D4-I3文書closeoutを記録しました。詳細は[D4-I3 acceptance evidence](../D4-I3-acceptance-evidence.md)を参照してください。formal designや一般的なproduction rolloutの承認を意味しません。

| 資材 | 内容 |
| --- | --- |
| [definition.yaml](definition.yaml) | strict DSL 1.0.3の逐次Workflow |
| [contract.json](contract.json) | Draft 2020-12 input/output schemaとD1 typed variable宣言 |
| [input.example.json](input.example.json) | fixture、command、許可変更、各Agentのmodel/effort/timeoutを指定する入力例 |
| [fixture-seed](fixture-seed/) | 製品source/test treeから独立したPython標準ライブラリfixture |
| [test_workflow_d4_i1_recipe.py](../../../../tests/test_workflow_d4_i1_recipe.py) | 保存YAML/contract、式、fixture、隔離DBOS/Fake Providerを検証 |
| [D4設計・I1/I2/I3証跡](../D4-single-repair-vertical.md) | formal DRAFT、既存wire境界、phase記録 |

DefinitionはD1 strict repositoryのvalidate/register/normalize経路を通します。Input rootとすべてのnested objectで`additionalProperties`を明示し、入力全体を`input_snapshot`へ保存します。`repair_state`、`repair_gate`、`verification_state`、`machine_result`、`review_state`、`combined_result`はそれぞれworkflow-scopeの型付き変数です。Agentの`timeout_seconds`は`null`または正整数です。

3つのAgent呼出しは逐次の通常D2 `codexbridge-agent` invokeで、literal `provider: codex` / `target: default`、`session: {mode: new}`、`wait: true`を使います。modelとreasoning effortはAgentごとに入力からbindします。`input.example.json`の値はplaceholderであり、I2ではその時点のcatalogにあるmodel/effortへoperatorが置き換えます。秘密・token・認証情報をpromptへ含めません。

## Workflowと判定

修正AgentのD2 status/errorと`data`は`repair_state`に分けて保存します。JSON schemaが有効で`SUCCEEDED`かを確認し、さらにversion、必須key/type、`test_files_changed == false`、報告された`changed_files`が許可範囲内かを式で判定します。違反時は修正報告を保持して検証/reviewをskipし、未実行状態を明示してMachine/review/CombinedをUNKNOWNにします。skipされたAgent invocationは作りません。報告上の範囲内判定は自己申告に基づき、実ファイルの変更範囲を保証しません。

成功経路では、検証Agentへ要求・設計・受入条件・fixture・許可変更・`command_id`と完全一致するcommandをbindします。検証Agent status/errorとreportは別々に保持します。MachineはD2 statusがSUCCEEDEDで、reportの全key/type、`executed == true`、commandの完全一致、integer exit code、summary、非空evidence、`unverifiable_reason == null`を要求します。条件を満たすexit code 0はOK、非0はNGです。その他はUNKNOWNです。これは検証Agentの報告値であり、BridgeがOS processのexit codeを独立観測したという意味ではありません。

検証Agentが不確定でも、明示定義により独立reviewを一度実行します。review入力には修正設計・受入条件・修正報告とstatus/error・検証結果とstatus/error・Machine判断を含めます。対象fixtureの必要ファイルだけを読むこと、変更しないこと、不要command/networkを使わないことはpromptの指示です。現在のD2 wireにreview専用read-only enforcementはありません。失敗・schema違反はstatus/errorを保持してreview verdict UNKNOWNにします。

Machine/CombinedはD3-I1のversioned judgment形を使い、Combined式はD3-I1のmalformed-first / NG-priority規則を明示的にコピーしています。malformedはUNKNOWN、明示NGはUNKNOWNより優先し、必要な全judgmentがOKの場合だけOKです。repair report不受入は後段skipとUNKNOWN、検証不確定時はreview一回の後もCombinedがOKにならない構成です。Workflow lifecycleの`succeeded`と業務上のCombined verdictは別の値です。raw `final_text`はD2 invocation ledgerに残り、通常のWorkflow outputへコピーしません。

## fixtureと再現手順

Seedの構成は次のとおりです。

```text
fixture-seed/
  .gitignore
  src/
    __init__.py
    bounds.py
  tests/
    test_bounds.py
```

`src/__init__.py`と`from src.bounds import is_within_limit`でpackage/importを成立させます。baselineの`src/bounds.py`は`value < limit`、期待修正は`value <= limit`です。3つのunittestは上限未満・一致・超過を確認します。baselineでは一致ケースだけがFAILし、postでは3件ともPASSする必要があります。`.gitignore`は`__pycache__/`と`*.py[cod]`を除外します。

Seed自体は編集しません。自動fixture testはseedをpytest `tmp_path`内の新規隔離ディレクトリへコピーし、その一時workspaceでbaseline commit、baseline unittest、修正適用後のunittest、test不変、Git diff対象の確認を行います。実機I2ではoperatorが設定済みallowed root内の新しい場所へseedをコピーします。`D:\CodexBridge`や別repo、既存`tmp`、Bridge state directoryを使いません。

I2 operatorはコピー後、fixture workspaceのrootで次を実行します。

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
python -m unittest discover -s tests -v
$baselineExit = $LASTEXITCODE
```

Baselineはexit code 1で、境界値testだけが失敗することを確認して記録します。test fileのhashを控え、seedの必要ファイルだけをstageしてbaseline commitを作ります。Workflow後に同じcommandを独立実行し、exit code 0と3 PASSを確認します。`git diff --name-only`が`src/bounds.py`のみであること、`tests/test_bounds.py`のhashがbaselineと同じこと、修正内容が`<`から`<=`だけであること、未追跡生成物がないことを確認します。Workflowの修正報告だけではGit範囲遵守を判断しません。

## I2 operator手順

以下は後続I2の準備手順で、今回の実機runではありません。Bridge設定変更や実Bridge/DB/実Codex操作はこのI1資材作成では行いません。

1. 現在のBridge設定済みallowed rootsからoperatorがfixture専用の新しいworkspace rootを選びます。seedをそこへコピーし、上記baseline testとcommitを行います。既存workspaceや本repoを対象にしません。

```powershell
$repo = 'D:\CodexBridge'
$allowedRoot = 'D:\Approved\workflow-root' # 設定済みallowed rootから選ぶ
$workspace = Join-Path $allowedRoot 'd4-i1-bounds-fixture-unique-name'
$seed = Join-Path $repo 'docs\workflow-design\phases\d4-i1-single-repair-recipe\fixture-seed'
New-Item -ItemType Directory -Path $workspace | Out-Null
Get-ChildItem -LiteralPath $seed -Force | Copy-Item -Destination $workspace -Recurse -Force
Push-Location $workspace
$env:PYTHONDONTWRITEBYTECODE = '1'
$testHash = (Get-FileHash -Algorithm SHA256 tests/test_bounds.py).Hash
python -m unittest discover -s tests -v
$baselineExit = $LASTEXITCODE
if ($baselineExit -ne 1) { throw "Unexpected baseline exit: $baselineExit" }
git init
git add -- .gitignore src/__init__.py src/bounds.py tests/test_bounds.py
git -c user.name='D4-I1 fixture' -c user.email='d4-i1-fixture@example.invalid' commit -m 'fixture baseline'
git rev-parse HEAD
git status --short
Pop-Location
```

Baseline commandは上限一致だけがFAILすることをoperatorが確認してからcommitします。baseline commit後はsource/testを変えずにWorkflowを一度だけ実行します。

2. `input.example.json`をI2用に複製し、修正要求・設計・受入条件・fixture identifier・operator workspace identifier・許可変更`["src/bounds.py"]`・`python-unittest-bounds`・正確なcommandを埋めます。三Agentそれぞれのmodel/effortは現行catalogの値、timeoutは`null`または正整数にします。秘密情報を含めません。
3. Operatorはinput内の`operator_workspace_id`と自分が選んだworkspaceの対応を照合します。実行rootはrun manifestの`workspace_root`で決まり、input identifierとの一致をRuntimeが確認するものではありません。run作成時に選んだworkspaceを`workspace_root`として明示します。
4. 通常Consoleの認可済みcontrol tokenをPowerShellのSecureString promptでローカル入力します。transcriptを無効にし、tokenをbody/file/command history/log/chatへ書かず、HTTP response全体も表示しません。

```powershell
$repo = 'D:\CodexBridge'
$base = 'http://127.0.0.1:8001' # 現行UI portに置換
$secureToken = Read-Host 'Bridge control token' -AsSecureString
$token = [System.Net.NetworkCredential]::new('', $secureToken).Password
$headers = @{ Authorization = "Bearer $token"; Origin = $base }
$capabilities = Invoke-RestMethod -Method Get -Uri "$base/ui-api/control/capabilities" -Headers $headers
$capabilities.models | Select-Object model, reasoning_efforts
```

5. JSON exampleをローカルで読み、model/effort placeholder、workspace identifier、operatorが選んだcatalog値を設定します。例ではidentifierに同じworkspace pathを入れ、operatorが`workspace_root`との対応を確認しやすくしています。Runtimeの比較機能ではありません。

```powershell
$inputData = Get-Content -Raw "$repo\docs\workflow-design\phases\d4-i1-single-repair-recipe\input.example.json" | ConvertFrom-Json
$inputData.fixture.operator_workspace_id = $workspace
$inputData.agents.repair.model = $repairModel
$inputData.agents.repair.reasoning_effort = $repairEffort
$inputData.agents.verification.model = $verificationModel
$inputData.agents.verification.reasoning_effort = $verificationEffort
$inputData.agents.review.model = $reviewModel
$inputData.agents.review.reasoning_effort = $reviewEffort
# timeout_secondsはexampleのnullを保つか、正整数へoperatorが指定する。

$sourceYaml = Get-Content -Raw "$repo\docs\workflow-design\phases\d4-i1-single-repair-recipe\definition.yaml"
$contract = Get-Content -Raw "$repo\docs\workflow-design\phases\d4-i1-single-repair-recipe\contract.json" | ConvertFrom-Json
$validateBody = @{ source_yaml = $sourceYaml; max_live_codex_jobs = 1; contract = $contract }
$validation = Invoke-RestMethod -Method Post `
    -Uri "$base/ui-api/control/workflow-definitions/validate" -Headers $headers `
    -ContentType 'application/json' `
    -Body ($validateBody | ConvertTo-Json -Depth 40 -Compress)
if (-not $validation.valid) { throw 'Workflow definition validation failed' }

$createBody = @{
    mutation_request_id = [guid]::NewGuid().ToString()
    source_yaml = $sourceYaml
    max_live_codex_jobs = 1
    contract = $contract
}
$definition = Invoke-RestMethod -Method Post `
    -Uri "$base/ui-api/control/workflow-definitions" -Headers $headers `
    -ContentType 'application/json' `
    -Body ($createBody | ConvertTo-Json -Depth 40 -Compress)
$runBody = @{
    client_request_id = [guid]::NewGuid().ToString()
    revision = $definition.revision
    workspace_root = $workspace
    input = $inputData
}
$started = Invoke-RestMethod -Method Post `
    -Uri "$base/ui-api/control/workflow-definitions/$($definition.definition_id)/runs" `
    -Headers $headers -ContentType 'application/json' `
    -Body ($runBody | ConvertTo-Json -Depth 40 -Compress)
$workflowId = $started.workflow_id
$runId = $started.run_id
```

Validate/register/runのPOSTは各一度です。応答のdefinition id/revision、workflow ID、run IDを控えます。各bodyとresponseにtokenを含めません。workflow IDが得られたらread-only GETで状態と結果を取得します。

```powershell
$status = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/workflows/$workflowId" -Headers $headers
$result = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/workflows/$workflowId/result" -Headers $headers
$tasks = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/workflows/$workflowId/tasks" -Headers $headers
$invocations = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/workflows/$workflowId/agent-invocations?limit=100" -Headers $headers
```

6. workflow IDが分かる場合はstatus、result、tasks、Agent invocation一覧を読み、必要な各invocation detailもGETします。Workflow status/lifecycle、各Agent status/error/report、Machine、review、Combinedを区別して記録します。raw prompt/final answer本文やtokenは証跡へ複製しません。
7. POSTの結果が不確定でworkflow IDが返らない場合、`GET /ui-api/control/workflows?limit=100`は診断に限って使えますが、一覧に`client_request_id`との一意相関はありません。該当runを一意に特定できなければUNKNOWNで停止し、run POSTを再送しません。IDが分かるエラー応答ならそのIDでGET診断します。validate/register/runのPOSTを結果不明のまま再送しません。
8. Operatorは修正Agentとは独立して指定unittestを実行し、baseline/postのexit code、test結果、Git diff、test hashを照合します。workflow/definition/run/Agent invocation IDとstatus/metadataを証跡に記録します。判定が不確定なら成功扱いせず、GET診断で得たID/status/errorだけを残します。
9. API確認後にtoken変数を消去します。token、prompt、final answerを保存しません。

```powershell
Remove-Variable headers, token, secureToken -ErrorAction SilentlyContinue
```

Read-only Agent reviewはprompt instructionであり、Runtime権限の強制ではありません。さらに、検証AgentのJSON reportはOS command実行の独立証拠ではありません。I2 operatorの独立testとGit diffはfixtureの受入証跡として必要です。

## 検証・証跡（2026-11-29）

PASS/FAIL/SKIP/UNKNOWN/NOT_RUNを区別します。Fake ProviderはD2呼出し・binding・状態遷移・変数保存を検証するもので、実コード修正やOS command実行の証拠ではありません。D4 replay試行と実Bridge recoveryも別に記録します。

| 検査 | 結果 | 境界 |
| --- | --- | --- |
| 保存YAML/contractのstrict validate/register/normalize、型付き変数、D2 wire/binding、純粋式matrix、fixture一時copy baseline/post | PASS — `29 passed, 1 deselected`（13.16秒） | `tests/test_workflow_d4_i1_recipe.py -k "not representative_fake_provider_cases"`。deselectedは下記DBOS test |
| Python標準library unittest baseline | PASS（期待されたfixture FAIL）— exit code 1。3件中、上限一致だけFAIL | 新規temp workspace。baseline commit `205052d58f999f6a18bdabfed9c2766ee6b086b5` |
| Python標準library unittest post | PASS — exit code 0、3件PASS | 同じworkspaceで`src/bounds.py`のみ`<`から`<=`へ変更 |
| Seed test不変・Git差分 | PASS — SHA-256 `0D816D9A5672DD60147BF262C8471DEB7ED2AE2316A59DCB1FF45537E9EDD4F2`、変更は`src/bounds.py`のみ | post diffは比較演算子の1行のみ。test不変、`__pycache__`は生成しない設定 |
| Fake Provider + 隔離DBOS代表ケース | PASS — `1 passed`（870.67秒） | 4 workflow statusは全て`succeeded`。dispatchは3/3/3/1（合計10）、Agent ledger件数一致、結果とD1変数をreadback |
| 各Agent model/effort・prompt binding | PASS | repair=`repair-model/high`、verification=`verification-model/medium`、review=`review-model/low`、timeout null、wait true。JSON-only、要求/設計/受入条件/許可変更、command、repair/verification status・error・reportとMachine判断を各promptでassert |
| DBOS代表ケースのverdict/分岐 | PASS | 全成功→Combined OK、検証exit 1 + review OK→NG、verification JSON違反→UNKNOWN（review一回実行）、repair failure→verify/review skip・UNKNOWN |
| D4 DBOS checkpoint replay | INCOMPLETE — PASS未確認 | 隔離workflow `f92e8bd1-c7f5-44f1-8190-ff5472cda7d9` / run `run-bed410fef400449fb0f0afed49785eda` のrewind後もPENDING（recovery_attempts=1）。D4 replay成功とは扱わず、D3-I2の既存replay証跡を再利用 |
| D4-I2実Bridge/実Codex、実環境設定/DB | NOT_RUN | I2でoperatorが実施 |

## 回帰検査

D1 contract/variable、D2 Agent wire、D3 I1/I2の必要最小限の回帰を順次実行しました。full pytest、既存DBOS試験の再実行は含めていません。既存のD3/D2集計とknown failureは下記の継承記録を参照し、今回のD4結果へ合算しません。

| 回帰対象 | 結果 | 実行範囲 |
| --- | --- | --- |
| D3-I1 Machine/Combined | PASS — 67 passed / 246.22秒 | 純粋式、malformed-first、NG優先、recipe validation |
| D3-I2 Agent/review | PASS — 14 passed / 1 deselected | pure expression/contract。既存isolated DBOS replayは再実行せず既存証跡を再利用 |
| D2-I2 Agent contract | PASS — 92 passed / 1.46秒 | invoke/session/options/timeout/response schema/provider result contract |
| D1-I1/I4A/I4B contract/variable | PASS — 113 passed / 2 skipped / 3.69秒 | 2 skipはWindows symlink作成権限による既存skip |
| Ruff check / format | PASS | `tests/test_workflow_d4_i1_recipe.py` |
| mypy | PASS | `mypy --follow-untyped-imports tests/test_workflow_d4_i1_recipe.py` |
| compileall | PASS | 新規D4 testとfixture Python files。bytecode cacheはsystem tempへredirect |

再利用する既存記録: [D3-I1 pure/saved recipe](../d3-i1-judgment-recipes/README.md)、[D3-I2 Agent/review/DBOS replay](../d3-i2-agent-review-recipes/README.md)、[D3-I3既知FAILと受入境界](../D3-I3-acceptance-evidence.md)、[D2-I6B operator手順/証跡](../D2-I6B-operator-acceptance.md)。D3-I3に記載された81 PASS / 1 FAIL、I2 regressionの459 PASS / 2 SKIP / 1 FAIL、D2 full suiteの4,280 PASS / 24 SKIP / 1 FAILは継承値であり、このD4-I1 test結果ではありません。再発・起動失敗はFAIL/UNKNOWNのまま記録し、無限再試行やskipで隠しません。

## Issue #206: strict startup内部原因の限定診断

### D4-I2 live evidence

Operatorが記録した対象はworkflow `925bfbec-9a15-4f84-8b49-067bbb6b347f`、run `run-5d01578559cd499885d63b1fd3362388`、request `121fa16b-3f04-4f3b-b98a-92df8290b8a9`、definition `bfbbaee9-7564-458b-90b3-ac66b0dfea2d` revision 1です。strict run POSTはHTTP 409 `strict_execution_uncertain`、validate/register/runは各一度で、再送はありません。Bridgeはspawn `09:52:06`、readiness timeout後の`needs_reconciliation` `09:52:16`、worker exit 1 `09:52:18`でした。

既存worker診断は`MAIN_STRICT_MANIFEST_REVALIDATION`、外側例外`StrictVariableRuntimeError`、reason `strict_variable_run_invalid`、stack `worker.py::_strict_worker_adapter:1177` → `strict_variable_runtime.py::from_manifest_claim:178` → `_from_reserved_manifest_bytes:238`でした。entryの先行manifest/Agent ledger検証は通過し、process identityとDBOS起動には到達せず、Agent invocation 0件・variable mutation 0件でした。この診断に例外chainがなかったため、HTTP 409のreadiness timeoutとworker検証失敗のどちらが先か/因果関係はlive証跡だけでは確定できません。既存run、実DB/config、Bridgeには今回追加アクセスしていません。

### 追加したrun-local診断

`worker-startup-diagnostic-<launch_id>.json`（launch idを得られない場合は`worker-startup-diagnostic.json`）のversion 1に、`failure.exception_chain`と`failure.exception_chain_truncated`/`exception_chain_cycle_detected`を追加しました。明示causeを優先し、なければ`__context__`をたどります。`from None`でsuppressedになったcontextも対象です。chainは最大8件で深い側を残し、各例外には安全な型、固定allowlist reason、package相対stack、限定整数のerrno/winerror/SQLite codeとSQLite error-nameを記録します。exception text、repr、locals、絶対path、argv/env/config、SQL、token、prompt/answerは記録しません。総frame数は8、file path長は180文字以下、診断全体は4 KiB、stage履歴は最大64 eventです。

`stages`はouter stageごとのgroupです。各`events`要素は`[substage|null, elapsed_ms, outcome]`で、outcomeは`ok`または`failed`です。elapsedはmonotonic clockによる整数msです。substageは固定名のみで、Entry/Mainの重複strict検証、snapshot file/normalized input、request binding、variable ledger、initial store、Agent ledger各境界を記録します。例外時は最後の完了/失敗substage時間が残ります。履歴は64 eventまでで、上限時は古いeventから切り詰めて`stage_history_truncated`を立てます。診断書込みはbest effortで、本来の例外/statusを変えず、成功時にstartup failure fileは作りません。`worker-entry-status.json`の3 keyは変更していません。

### 隔離preflightと競合再現

保存recipeを使いsystem-tempに新規state/workspaceを作り、Agent runtimeはfake providerに置換、process identityを`None`にしてDBOSより前で停止しました。実Bridge、実Agent dispatch、既存run、実DBは使っていません。診断historyの上限/圧縮テストを調整する過程でpreflight testを5回実行し、初回2回は診断出力の期待値assertionでtestが失敗、後続3回はPASSしました。5回とも隔離runはidentity境界でのみexit 1になり、Agent invocation/variable mutationは0件でした。request stateを事前に`starting`へ遷移させた安定preflightでは、entryの2回とworker mainの1回のstrict検証が通りました。

後続3回のPASS診断では、entryのmanifest read経路が2.845–3.186秒、明示strict再検証が2.972–3.227秒、worker mainのvariable adapter再検証が3.120–4.449秒、3検証合計は9.156–10.266秒でした。snapshot file検証は各0.882–1.460秒、normalized input binding検証は1.829–2.740秒でした。request identity/classificationは各9–11ms、request reservation readは2–3ms、variable ledger inspectは79–123ms、Agent ledger inspectは5–8msでした。SQLite busy/errorの兆候はありませんでした。遅延の大半は重複したsnapshot fileとnormalized input検証です。readiness pollによる追加検証や実機負荷はこの測定に含まれず、数値は性能保証ではありません。

旧実装時の隔離fault injectionでは、3回目の`StrictWorkflowBindingVerifier._confirm_stable`直前にtemp requests DBのstateを`starting`から`needs_reconciliation`へ変更しました。検証失敗は外側`StrictVariableRuntimeError`のまま、診断chainに`StrictReaderGateError` → `StrictWorkflowSnapshotError` → `StrictWorkflowBindingError`と`strict_binding.py::_confirm_stable`の相対stackを残しました。DBOS/identity/Agent dispatch/variable mutationは発生しませんでした。stateが事前に`starting`で安定している場合は同じ前段を通過していました。

### 2026-11-29 binding state競合の局所修正

`StrictWorkflowBindingVerifier._confirm_stable`は、再読込したreservationを`dataclasses.replace(current_request, state=request.state)`相当で比較するよう変更しました。lifecycle `state`だけをbinding identityから除き、requestの他fieldとdefinition全体は従来どおり比較します。`read_binding`のstate検証、認可、予約、契約、遷移、replay/dispatchの挙動は変更していません。

隔離SQLiteで`starting`から`needs_reconciliation`または`running`への遷移をread/confirm間に入れる回帰は、旧実装で`verify`/`verify_normalized_input`の4通りすべてが失敗し、修正後は成功しました。requestのstate以外14 fieldとdefinitionの変更をconfirm時に注入するテストは引き続き拒否します。保存recipeを用いたworker preflightでも、lifecycle遷移後はmanifest再検証を通過してprocess identity境界で意図的に停止し、DBOS/identity/Agent invocation/variable mutationは0件でした。別caseではtemp requests DBの`client_request_id`変更を診断chainが`StrictWorkflowBindingError`として保持しました。

検証はbinding 45件PASS、D4 worker fault injection 2件PASS、関連reader/worker-gate/reserved-reader/manifest/variable-runtime/entry/startup-diagnostics 223件PASS・4件SKIPでした。4 skipはいずれもWindowsのsymlink作成権限不足です。Ruff check/format、`strict_binding.py`対象mypy、対象compileall、`git diff --check`もPASSです。隔離再現したstate比較欠陥は確定して修正しましたが、live runの直接原因が同一だったとは断定しません。

### 原因の評価と運用上の残件

service readinessは10秒で、各pollの`_inspect_run`もstrict reserved verificationを行います。既存の隔離preflight測定はentry/main前段で9.156–10.266秒でしたが、serviceのreadiness poll負荷は含みません。今回state比較欠陥は除去した一方、重複検証の所要時間とreadiness timeoutが競合する可能性、worker mainの他の起動失敗は未解決です。この原因調査中にtimeout延長、retry、recovery、認可・整合性ゲート変更は行っていません。

既存API契約では、workflow start POSTはserviceのreadiness wait後、受理時に202、reconciliation時に409、worker-not-ready/service unavailable時に503を返します。GET workflow resultは`queued`/`starting`/`running`を202で返します。MCP startも同じserviceをawaitし、`workflow_run_get`/`workflow_run_result`で状態を読み取れます。これらhandlerにworkflow start専用のHTTP/MCP request deadlineは定義されていません。`CodexHTTPClient`のdefault 5秒/max 30秒は`/ui-api/control/threads`用で、Workflow start clientではありません。外部operator client timeoutはsourceから確認できません。

次の最小検討案は、workerがspawn済みでrequestが`starting`のまま、read-only inspectionがまだ起動結果を確定できないtimeoutでは、`needs_reconciliation`へ移さず`starting` snapshotを202で返し、既存GET/MCP readで追跡することです。worker failureや実行不確実性までpending扱いにしないよう、timeout outcomeの区別は必要です。timeout値そのものを延長する案より既存pending/read契約に合いますが、今回は実装していません。

`needs_reconciliation`はadmissionのactive stateに含まれ、global active workflow上限は2です。2件の失敗runがinspectionでも`needs_reconciliation`なら、両枠を占有して新規runを拒否し得ます。実DB状態/occupancyは照会していません。source上、run向けのreconcile/abandon endpointや一般的terminal化処理はありません。`_inspect_strict_reserved_run`が`failed_to_start`へ分類する起動前error codeは`invalid_config`、`missing_workflows_extra`、`missing_control_token`に限られ、今回のような`OwsError`は自動terminal化されずreconciliationに残ります。

もし2枠が占有されているなら、次の設計案は、対象runのbindingを検証した上でworkerが終了済み、DBOS未開始、dispatch/Agent claimなし、変数mutationなしを確認できた場合に、Bridge所有の正規service処理で一度だけ`failed_to_start`へ終端化することです。一般的な手動DB書換えや`needs_reconciliation`の無条件capacity除外は使いません。既存runをrecover/retry/updateせず、修正merge後にoperator再起動を経て、新規fixture/runを一度だけ使う方針です。以前のmode=ro接続後にSHM timestampが変化した観測は因果不明として維持し、今回SQLite connectionは開いていません。

## 2026-11-30 D4-I2実機完走とreview prompt補正

operator報告とChatGPTが直接確認したactivityでは、base HEAD `90293c08aab70d05ce57dca3159343a48eab002e`から作成した新規fixtureでdefinition `c26cc04d-a943-41d6-8614-93ca85e620f6` revision 1、definition request `d66b0eda-ceca-4427-b395-d7c9dc35b008`、client request `a3f9b944-42b3-4e5f-9857-87f42f9289a2`、workflow `28e25d39-859f-41b3-bbb6-518e369bc8ff`、run `run-ae7df71f82c64d2287ae1390d6c21487`が完走しました。workspaceは`D:\CodexBridge-WorkflowTests\d4-i2-bounds-b0b8362eda8b4d149e98a6bd40c7a4bd`、baseline commitは`82307943454d3cbebc88fc8415e43cd94e80040a`、baseline exit 1 / post exit 0です。POSTはvalidate/register/run各1回の計3回で、再送はありません。

修正Agentは`SUCCEEDED`、検証Agentはreport exit 0 / Machine `OK`で`SUCCEEDED`、Workflow lifecycleは`succeeded`でした。修正は`src/bounds.py`だけで、`return value < limit`から`return value <= limit`への1行差分です。test SHA-256は前後とも`986B2970DFEBE75A950B7B7342DB6BA9AD295AB4B0240F8CA2C6E4909328EC99`で、exact source change検証はPASSでした。一方review Agentは`SUCCEEDED`でもverdict `UNKNOWN`、Combinedも`UNKNOWN`で、13 checks中11 PASS、`review_ok` / `combined_ok`はfalseです。元Workflowの受入結果はFAILのまま保持されています。

元review thread `01a22a5f-a8da-7900-9f69-262c2f59f770` / turn `01a22a5f-acc2-7562-9602-1c20e7ad48f2`は、指定diffを確認できなかったとしてUNKNOWNを返しました。activityは約3.5秒で完了し、command実行記録はありませんでした。同じthreadで明示的にcontinueした補足turn `01a22a62-942f-7c20-bba8-42c7ab41761d`では、正しいworkspaceで`git diff -- src/bounds.py tests/test_bounds.py`の開始・出力・exit 0を直接確認しました。差分は上記の比較演算子1行だけ、test file変更なしで、review verdictは`OK`でした。この独立review証拠は元Workflow/ledger/resultを変更せず、元のCombined `UNKNOWN`やFAILをOKに置き換えません。記録済みIssue #206 commentは`7267483931`です。

修正・検証・reviewのthread/turnは、repair `01a22a5d-ae5c-70a1-8b32-adc34bf5d32d` / `01a22a5d-b103-7132-b84d-fb97ab569f86`、verification `01a22a5e-ace3-7923-b440-2d7e30e39713` / `01a22a5e-aecb-77e1-81cc-9760d291430a`、review `01a22a5f-a8da-7900-9f69-262c2f59f770` / `01a22a5f-acc2-7562-9602-1c20e7ad48f2`です。review promptがコマンド実行を明確に要求せず「使ってよい」と任意に読めたため、次のoperator試行に備え、指定diffを必ず実行して出力を独立評価すること、実行失敗時は試行コマンドと安全な理由を示してUNKNOWNを返すことを明記しました。read-only範囲、禁止操作、JSON version 1、UNKNOWN規則、bindings/model/timeout、Combined propagationは維持しています。

これはdefinition/docs/testだけの変更で、Runtime変更やBridge再起動は不要です。次回はoperatorがpull後、同一scriptから新しいfixture・definition・runでfull acceptanceを実施する予定で、今回は再試行していません。起動・capacityの実機経路は突破しましたが、旧OwsErrorとの根本原因同一性は未確定です。以前中断した隔離fake-provider試験も未確定のままで、Issue #206は開いたままです。

## 2026-11-30 D4-I2 fifth trial: 13/13 operational acceptance

上記の「次回」計画はその後の履歴です。operatorはPR #220後のdev `159647ac4910decb4202072b60fea6fb3901280f`で、別fixtureと新規definition/runを使って5回目の実機試行を完了しました。definition `60eab9d9-d8bd-43c8-bc28-41403f3c1d54` revision 1、workflow `581a1ac5-3ce7-4123-ad9f-b8533751e6ff`、run `run-0c8d3eb7236a48ee8066a045648dae0b`です。workflowは`succeeded`、operator報告で13/13 checks、独立unittest 3/3がPASSです。fixtureは`src/bounds.py`の`<`から`<=`への変更のみで、test hashはbaselineと一致しました。

元のresult inspection STOPPED記録は削除・上書きしません。同じrunをread-onlyで再確認してoperatorが受入を再開し、resume POSTは0回でした。元STOPPEDの直接原因はGET時刻がないため未確定です。全13項目、実機・直接activityの証跡区分、時系列、未解決事項は[D4-I3 acceptance evidence](../D4-I3-acceptance-evidence.md)を参照してください。recipe definition/contract、fixture seed、testsおよびRuntimeはこのcloseoutで変更していません。
