# D4-I1 単一修正の保存recipeと隔離fixture

## 状態と資材

formal design statusはDRAFTのままです。このrecipeは承認済みD4-I1仕様に沿って既存D1/D2/D3 wireを合成します。新しいruntime、command runner、adapter、DB、flag、APIを追加しません。I2の実Bridge・実Codex runとI3 closeoutは未実施です。

| 資材 | 内容 |
| --- | --- |
| [definition.yaml](definition.yaml) | strict DSL 1.0.3の逐次Workflow |
| [contract.json](contract.json) | Draft 2020-12 input/output schemaとD1 typed variable宣言 |
| [input.example.json](input.example.json) | fixture、command、許可変更、各Agentのmodel/effort/timeoutを指定する入力例 |
| [fixture-seed](fixture-seed/) | 製品source/test treeから独立したPython標準ライブラリfixture |
| [test_workflow_d4_i1_recipe.py](../../../../tests/test_workflow_d4_i1_recipe.py) | 保存YAML/contract、式、fixture、隔離DBOS/Fake Providerを検証 |
| [D4設計・I1証跡](../D4-single-repair-vertical.md) | formal DRAFT、既存wire境界、I1-I3のphase記録 |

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
