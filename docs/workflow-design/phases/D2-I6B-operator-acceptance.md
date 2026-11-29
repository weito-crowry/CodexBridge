# D2-I6-B 実機Agent受入手順

この手順はI6-Aの隔離検証後、I6-Bとして明示opt-inを行う人向けです。対象コードはbranch `codex/workflow-d2-i6a-integration-validation` の実装commit `c03f1cded79cd3b0a072bdb95601e03ec1182024` です。Bridgeを更新するoperatorはこのbranch/commitを指定します。[D2-I6A統合検証証跡](D2-I6A-integration-evidence.md)に検証結果を記録しています。D2正式設計はDRAFTのままで、production全体の受入を意味しません。

## 変更・設定

1. 既存Bridgeの更新先を上記branch/commitに合わせます。
2. Bridgeの停止・再起動はoperatorが実施します。
3. 既存configの`[workflow]`へ次の2項目を設定します。`strict_agent_enabled`は`strict_runtime_enabled`とは別の明示opt-inです。旧`strict_codex_jobs_enabled`には依存しません。

```toml
[workflow]
strict_runtime_enabled = true
strict_agent_enabled = true
```

4. Bridgeが再起動してreadyになったことを、既存UIまたは`GET /ui-api/status`で確認します。current UI portを使います。config、稼働Bridge、workspaceはこの手順のPowerShellから変更しません。

## ローカルAPI接続

以下の例はPowerShellです。`$repo`、`$base`、`$workspace`は実際のcheckout、UI port、Bridgeに認可済みのworkspaceへ置き換えます。workspaceは設定済みallowed roots内を選びます。

control tokenは既存の認可済み保管先からSecureString prompt経由でセッション内だけに読み込みます。tokenをJSON body、ファイル、transcript、command history、出力へ書かないでください。API呼び出しのresponse全体を画面へ出す必要もありません。

```powershell
$repo = 'D:\CodexBridge'
$base = 'http://127.0.0.1:8001' # 実際のBridge UI port
$workspace = 'D:\Approved\workflow-workspace' # allowed roots内
$secureToken = Read-Host 'Bridge control token' -AsSecureString
$token = [System.Net.NetworkCredential]::new('', $secureToken).Password
$headers = @{
    Authorization = "Bearer $token"
    Origin = $base
}
```

modelとreasoning effortは、その時点のBridge catalogからoperatorが選びます。定義にはモデル名を固定していません。

```powershell
$capabilities = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/capabilities" -Headers $headers
$capabilities.models | Select-Object model, reasoning_efforts
$model = 'ここにcatalogから選択したmodel ID'
$effort = 'そのmodelが返したreasoning effort ID'
```

## 継続用の専用threadを作る

他のuser threadは使いません。続くWorkflowの`continue_thread_id`に渡す専用threadを先に作り、最初の短いturnがterminalになったことをread-only statusで確認します。これは実機で1回の短い新規turnを作ります。

```powershell
$threadRequest = @{
    client_request_id = [guid]::NewGuid().ToString()
    cwd = $workspace
    prompt = 'Reply with exactly READY. Do not read or change files, run commands, access the network, or make other changes.'
    model = $model
    reasoning_effort = $effort
    sandbox_mode = 'inherit'
    confirm_full_access = $false
}
$thread = Invoke-RestMethod -Method Post `
    -Uri "$base/ui-api/control/threads" -Headers $headers `
    -ContentType 'application/json' `
    -Body ($threadRequest | ConvertTo-Json -Depth 20 -Compress)
$threadId = [Uri]::EscapeDataString($thread.thread_id)
$turnId = [Uri]::EscapeDataString($thread.turn_id)
$threadStatus = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/threads/$threadId/status?turn_id=$turnId&activity_limit=1" `
    -Headers $headers
```

`$threadStatus.state`がcompletedなどterminal stateであることを確認します。まだ`in_progress`ならstatus GETだけを後で行い、同じthreadへcreate/continueを重ねません。thread/turn IDはこのacceptance runだけに使います。

## 保存定義をvalidate・registerする

Repositoryに同梱した[definition.yaml](d2-i6b-agent-acceptance/definition.yaml)、[contract.json](d2-i6b-agent-acceptance/contract.json)、[input.example.json](d2-i6b-agent-acceptance/input.example.json)を使います。`validate`は保存前、`workflow-definitions` POSTはimmutable revisionの作成です。

```powershell
$sourceYaml = Get-Content -Raw "$repo\docs\workflow-design\phases\d2-i6b-agent-acceptance\definition.yaml"
$contract = Get-Content -Raw "$repo\docs\workflow-design\phases\d2-i6b-agent-acceptance\contract.json" | ConvertFrom-Json
$validateBody = @{
    source_yaml = $sourceYaml
    max_live_codex_jobs = 1
    contract = $contract
}
$validation = Invoke-RestMethod -Method Post `
    -Uri "$base/ui-api/control/workflow-definitions/validate" -Headers $headers `
    -ContentType 'application/json' `
    -Body ($validateBody | ConvertTo-Json -Depth 30 -Compress)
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
    -Body ($createBody | ConvertTo-Json -Depth 30 -Compress)
```

## 1回だけ実行し、status/result/Agent ledgerを読む

入力例のmodelとeffort placeholdersを上のcatalog選択に置き換え、専用thread IDを使います。このdefinitionは5件の静的Agentノードを含みます。実機のAgent dispatchは新規wait=true JSON、wait=falseからのobserve/wait、専用threadへのcontinueの3回です。observe/waitはread-onlyです。専用thread作成を含めても短い実機turnは計4回です。

```powershell
$example = Get-Content -Raw "$repo\docs\workflow-design\phases\d2-i6b-agent-acceptance\input.example.json" | ConvertFrom-Json
$inputData = @{
    topic = $example.topic
    model = $model
    reasoning_effort = $effort
    continue_thread_id = $thread.thread_id
}
$runBody = @{
    client_request_id = [guid]::NewGuid().ToString()
    revision = $definition.revision
    workspace_root = $workspace
    input = $inputData
}
$started = Invoke-RestMethod -Method Post `
    -Uri "$base/ui-api/control/workflow-definitions/$($definition.definition_id)/runs" `
    -Headers $headers -ContentType 'application/json' `
    -Body ($runBody | ConvertTo-Json -Depth 30 -Compress)
$workflowId = $started.workflow_id
```

保存した`$workflowId`で次のread-only endpointを確認します。`starting`または`running`なら後からstatus GETだけを繰り返します。start POSTを再送しません。

```powershell
$status = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/workflows/$workflowId" -Headers $headers
$result = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/workflows/$workflowId/result" -Headers $headers
$invocations = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/workflows/$workflowId/agent-invocations?limit=100" `
    -Headers $headers
$invocationId = $invocations.invocations[0].invocation_id
$invocation = Invoke-RestMethod -Method Get `
    -Uri "$base/ui-api/control/workflows/$workflowId/agent-invocations/$invocationId" `
    -Headers $headers
if ($status.status -ne 'succeeded') { throw "Unexpected workflow status: $($status.status)" }
if ($result.result.accepted -ne $true) { throw 'Unexpected workflow result' }
$operationCounts = $invocations.invocations | Group-Object operation
$operationCounts | Select-Object Name, Count
if (($invocations.invocations | Where-Object { $_.usage -ne $null }).Count -gt 0) {
    throw 'Unexpected non-null Agent usage'
}
```

期待結果はworkflow status `succeeded`、result内の`result`が`{"accepted":true}`、invocation operationが`invoke` 3件・`observe` 1件・`wait` 1件です。各invocationの`usage`は`null`です。これは承認済みのprovider仕様です。read-only detailにpromptやfinal answer本文が出ないことも確認できます。レスポンス本文・conversation内容・tokenは保存または共有しません。

## 停止条件と既存D1 smoke

- 上記status/result/invocationを確認したらこのD2-I6-B smokeを終了します。同じclient request IDのreplay以外で、失敗runに対するstart POSTの再送や新しいrunの自動作成はしません。
- `failed_to_start`、`failed`、`needs_reconciliation`、`workflow_state_unknown`、`FAILED`、`UNKNOWN`、`BLOCKED`、unexpected 409/503、または想定外のinvocation数を見たらそこで停止します。workflow ID、run ID、status、error codeだけを記録し、tokenやprompt/answer本文は記録しません。既存startup diagnosticsがあれば、追加実行せずそれを使って調査します。
- 新しい実機interrupt/timeout試験はこの短い手順に混ぜません。完了済みthreadへのinterruptや長いturnの作成を避け、タイミング依存のinterrupt/timeout-after-observeは別の明示シナリオとして扱います。I6-Aでは実機interrupt/timeoutは未実施です。
- D1の短いpure-variable/single Codex-job smokeは[D1-I8-B acceptance記録](D1-I8B-final-acceptance-evidence.md)にある既存手順です。すでに受け入れ済みのD1結果を本手順のために再実行する必要はありません。運用チェックリストがD1再確認を求める場合も、記録済みのpure-variable 1 runとsingle Codex-job 1 runだけにし、追加jobを作りません。
- 最後にtokenをメモリから消去します。shell transcriptを使用している場合は、本手順前に無効にし、tokenを含むsessionを保存しません。

```powershell
Remove-Variable headers, token, secureToken -ErrorAction SilentlyContinue
```

現行UI/APIにないGUI編集やMCP管理機能はこの手順に含めません。
