# D5-I5 D4由来の修正ループrecipe

## 状態と資材

formal D5-I0 design statusはDRAFTです。このrecipeと隔離検証はD5-I5の実装・検証範囲を記録するもので、D5全体のformal承認や実機受入を意味しません。実Agent、運用Bridge、運用DBはI5では使用しません。

| 資材 | 内容 |
| --- | --- |
| [definition.yaml](definition.yaml) | 外側のmarked `For`と内側のmarked `Repeat-Until`を使う保存Workflow |
| [contract.json](contract.json) | strict input/output schemaとD1 typed variable宣言。D4のreport/judgment形を再利用 |
| [input.example.json](input.example.json) | stable issue ID、修正・受入要求、同じworkspace内の対象、command、`max_attempts`、Agent設定 |
| [fixture-seed](fixture-seed/) | 2つの独立した境界が未修正のI6用fixture |
| [test_workflow_d5_i5_repair_loop_recipe.py](../../../../tests/test_workflow_d5_i5_repair_loop_recipe.py) | recipe validation、decision、fixtureと隔離DBOS/Fake Provider検証 |
| [D5-I5 evidence](../D5-I5-recipe-evidence.md) | 実測run、テスト結果、I6準備と未実施項目 |

recipeはD4のrepair report、repair admission、verification report、machine judgment、independent review、combined judgmentのwireとschemaを引き継ぎます。各issueは同一の保存済みworkspace内で逐次処理し、itemごとにworkspace rootを切り替えません。issue IDとfixture内のtarget pathを使って複数対象を区別します。

## 実行と業務判定

各issueはrepair Agent、repair gate、verification Agent、machine judgment、独立review Agent、combined judgmentの順で評価します。修正は新規session、verification/reviewもそれぞれ新規sessionです。repairには前回NG時のreview/combined findingsを明示して渡します。verification commandとreviewのGit diff commandは入力の完全一致した文字列を実際に実行する責務を持ちます。

- repair admission NGまたはrepair operation不確実時はverification/reviewを起動せず、UNKNOWNで停止します。
- repair/verification/reviewの結果がUNKNOWN、MAYBE_SENT相当、未完了、または無効reportなら次の修正を開始しません。
- D4のcombined judgmentはNG優先のままです。D5 recipeのretry判断ではoperation不確実性を先に確認し、machine NGとreview UNKNOWNの組み合わせも停止します。
- machineとreviewがOKなら`ACCEPTED`でBreakします。確定NGで残attemptがあればfindingsを次回へcarryします。上限までNGならloop termination `limit`を`REJECTED`へ写像します。
- 業務UNKNOWNもBreakして`UNKNOWN`で返します。DBOS lifecycleの`succeeded`はrecipeのbusiness statusとは別に扱います。
- `max_attempts`はWorkflow inputの正整数です。recipeに固定attempt数やmodelを埋め込んでいません。

iteration scopeのreportは毎回初期化されます。NG retry用carryは同一issueのrepeat scopeだけに保持し、次のissueへ渡しません。最終出力はissue ID、attempt count、business status、termination、最終report/judgmentと必要なcommand/diff証拠です。Forの出力配列にissue結果を集約し、全iteration履歴を別途自動蓄積しません。

Agent promptにあるJSON-only、対象ファイル限定、test変更禁止、commit/push/network禁止はAgentへの指示です。現行D2 wireのpromptだけでOS filesystem権限を強制するものではありません。I6では専用temp Git workspace、test hash、実際のGit diff、test結果を別々に確認します。

## 入力と出力

`input.example.json`を複製し、すべてのplaceholderを実値へ置き換えます。`fixture.operator_workspace_id`は保存Workflow開始時のcanonical `workspace_root`と一致させ、対象すべてをそのworkspace内に置きます。`allowed_changed_files`は対象ごとに必要最小限にします。Agent model/effortはその時点で有効なcatalogから選びます。`timeout_seconds`は既存wireに従い`null`または正整数です。

output schemaは`issues[]`にissue単位のresultを返します。各resultの`attempt_count`はRepeat-Untilの`iterations`、`termination`は`break`または`limit`を表します。`business_status`は`ACCEPTED`、`REJECTED`、`UNKNOWN`のいずれかです。最終repair/gate/verification/machine/review/combinedの状態とreportはD4形式で保持されます。Workflow outputとDBOS statusを同じ判定として読まないでください。

## I6用段階的NG fixture

fixture-seedの`src/bounds.py`は現在`value > lower and value < upper`です。testはlower/upper一致、内側の値、範囲外2件の計5件を確認します。baselineはlower/upper一致の2件が失敗し、他の3件が通ります。test fileはfixtureの間ずっと変更しません。

I6用のissue要求はrecipeの汎用動作ではなくdogfood入力に明記します。attempt 1ではlower比較だけを`>=`へ直し、upper比較`<`は次回へ残します。testはupper境界だけ失敗し、独立reviewは実際のdiffを見てNGにします。attempt 2ではそのfindingsに基づいて`<`を`<=`へ直し、5件すべてを通し、reviewをOKにします。最初のattemptで両方直った場合はその事実を記録し、段階的NG→OKを実証したとは扱いません。

実機用workspaceは現在のBridge設定済みallowed root内にoperatorが新しく作ります。repository本体、既存workspace、Bridge state、staging、`tmp`を使いません。

```powershell
$repo = 'D:\CodexBridge' # 運用Bridgeへ反映したcheckout
$allowedRoot = 'D:\Approved\workflow-root' # 現在の設定済みallowed rootから選ぶ
$workspace = Join-Path $allowedRoot ("d5-i6-bounds-" + [guid]::NewGuid().ToString('N'))
$seed = Join-Path $repo 'docs\workflow-design\phases\d5-i5-repair-loop-recipe\fixture-seed'
New-Item -ItemType Directory -Path $workspace | Out-Null
Get-ChildItem -LiteralPath $seed -Force | Copy-Item -Destination $workspace -Recurse
Push-Location $workspace
$env:PYTHONDONTWRITEBYTECODE = '1'
$testHash = (Get-FileHash -Algorithm SHA256 tests/test_bounds.py).Hash
python -m unittest discover -s tests -v
$baselineExit = $LASTEXITCODE
if ($baselineExit -ne 1) { throw "Expected two baseline failures; exit=$baselineExit" }
git init
git add -- .gitignore src/__init__.py src/bounds.py tests/test_bounds.py
git -c user.name='D5-I6 fixture' -c user.email='d5-i6-fixture@example.invalid' commit -m 'fixture baseline'
git rev-parse HEAD
git status --short
Pop-Location
```

Baseline出力でlower/upper境界の2件だけ失敗することを確かめてからdefinitionを保存し、入力workspace rootを上記workspaceへ指定します。`input.example.json`のissue要求を上記の2段階動作に合わせ、`max_attempts: 2`を使います。recipeのstart/resultを一度だけ実行し、同じrunの不確実なPOSTを盲目的に再送しません。

Workflow後、operatorは同じworkspaceで独立確認します。

```powershell
Push-Location $workspace
$env:PYTHONDONTWRITEBYTECODE = '1'
python -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw "Post-test failed: exit=$LASTEXITCODE" }
$postHash = (Get-FileHash -Algorithm SHA256 tests/test_bounds.py).Hash
if ($postHash -ne $testHash) { throw 'The fixture test file changed' }
$changedPaths = @(git diff --name-only)
if (($changedPaths -join "`n") -ne 'src/bounds.py') { throw "Unexpected changed paths: $changedPaths" }
git diff --check
git diff -- src/bounds.py tests/test_bounds.py
git status --short
Pop-Location
```

期待する最終差分は`src/bounds.py`だけで、比較式が`value >= lower and value <= upper`になります。test file hashはbaselineから不変、post-testは5件PASS、attempt 1はlower修正後upperだけFAIL、attempt 2は5件PASS、reviewは順にNG/OK、outputは2 attempts / `ACCEPTED` / `break`です。結果不確実、差分逸脱、test変更、または最初から両境界OKの場合は期待するNG→OKdogfood未成立として正確に記録し、受入値を書き換えません。
