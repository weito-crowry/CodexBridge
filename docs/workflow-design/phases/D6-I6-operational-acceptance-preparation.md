# D6-I6 実機受入準備

**状態:** I6準備。D6 formal designはDRAFTのままです。この記録はoperator向け手順と今回の隔離検証を示し、運用migration、設定変更、Bridge再起動、実Agent実行、実機受入を意味しません。

## 今回の限定修正

`service._inspect_d6_reserved_run`はworker statusの`running`だけを根拠に、物理worker observationが死亡・所有不一致を示すケースをlive扱いしていました。terminal publicationのpending判定を、`ownership_verified=True`かつ`alive=True`の観測に限定しました。既存のWindows起動系ではmanagerが追跡するPopen PIDとworker-entry PIDが異なる場合があり、worker markerのparent PID・creation time・imageを通じた親子identity照合を維持します。Popen PIDとentry PIDを同一と仮定しません。status上のliveだけで死活不明のprocessを補完しません。

root DBOS success後・terminal file未公開、およびterminal公開後・worker-entryがまだ正常な`running`という窓は、同一root workerの物理identityがliveと確認された場合だけ、resultなし・reason codeなしの`running`を返します。entryの一回fresh readを含む公開順序の確認後、completedならsuccessになります。矛盾したidentity、dead worker、unknown workerはstale `worker_status`がrunningでも`needs_reconciliation`を維持します。

隔離回帰は実Windows processでmanager Popen→worker-entry childのPID/parent/creation/image、marker PID不一致、誤ったparent、終了済みchildを確認します。既存C2 product e2eは実HTTP、manager worker subprocess、DBOSのroot/child successを用い、DBOS success、terminal file、worker-entry状態を順に遷移させ、pending中はresultなし・reasonなし、completed後はsuccessを検証します。publication窓の投影自体はtest seamで順序を決定的に作ります。運用中に同時raceが起きることを実測したとは扱いません。

## I6 recipe

[recipe README](d6-i6-acceptance-recipe/README.md)を参照してください。

- pure variantはC2 production e2eで実際に通します。D5 While loopからpinned childを2回呼び、`NG`→`OK`を親の独立変数へ記録してBreakします。HTTP/API、Windows worker、DBOS root/child、receipt、GET/list/result/replayと、実行後のroot variable store reopenを同じ隔離runで検証します。
- Agent variantは今回の保存・static graph validationのみです。I6ではrepair-childを2回と独立reviewを1回、合計3 Agent invocationの小さなisolated fixtureで実行し、修正、実際のtest command、review、operatorによる独立post-testを照合します。

## Operator手順

次の手順はChatGPTの差分レビューとdev統合後に実施します。本作業では実運用Bridge、worker、config、state rootを読み書きしていません。以下のread-only表示は現物値を記録する方法です。token、control credential、config全文は表示・保存しません。

### 1. 対象runtimeとstateをread-onlyで確認

運用Bridgeと同じcheckout・environment contextでPowerShellを開きます。`CODEX_BRIDGE_CONFIG`など環境差分がConsole管理launchと一致していることを確認してください。このコマンドはconfig path、3つのboolean flag、state root、request schema versionのみ表示します。

```powershell
$code = "from codex_bridge.config_file import active_config_source; from codex_bridge.config import BridgeConfig; from codex_bridge.workflows.manager import default_workflow_state_root; from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore; s=active_config_source(); c=BridgeConfig.from_sources(); r=default_workflow_state_root(); print('config_source', s.mode); print('config_path', s.path); print('ui_port', c.ui_port); print('workflow.strict_runtime_enabled', c.workflow_strict_runtime_enabled); print('workflow.strict_child_workflows_enabled', c.workflow_strict_child_workflows_enabled); print('workflow.strict_agent_enabled', c.workflow_strict_agent_enabled); print('state_root', r); print('requests_schema_version', StrictWorkflowRequestStore(r).inspect().user_version)"
uv run --no-sync python -c $code
```

標準state rootは`%LOCALAPPDATA%\CodexBridge\workflows`、request DBはその直下の`requests.sqlite`です。Managerへ別rootが明示設定されている場合は実際に起動するruntimeの値を使います。`inspect()`はread-onlyです。version `0`なら既存の明示v0→v1手順が先です。version `2`なら再migrationしません。version `1`のみ次のmigration対象です。

### 2. Bridge/workerを止めてrequest DBを明示migration

Console管理shutdownでBridgeとそのstate rootの全Workflow workerが停止したことを確認します。PIDの強制終了は使いません。新規backup pathが未使用であることを確認し、対象runtimeのcheckoutから実行します。

```powershell
# PowerShell 7. Use the exact root shown by the read-only check if it differs.
$stateRoot = Join-Path $env:LOCALAPPDATA 'CodexBridge\workflows'
$backup = Join-Path $stateRoot ("requests-v1-backup-" + [guid]::NewGuid().ToString('N') + '.sqlite')
if (Test-Path -LiteralPath $backup) { throw 'backup path already exists' }
uv run python scripts/migrate_workflow_requests_v2.py `
  --state-root $stateRoot `
  --backup-path $backup `
  --workers-stopped
if ($LASTEXITCODE -ne 0) { throw "request migration failed: $LASTEXITCODE" }
```

同じread-only `inspect()`でschema version `2`を確認し、backup fileが新規作成されたことを確認します。CLIはv1以外を拒否し、v0から直接v2へは移行しません。migration中は旧runtimeを再起動しないでください。

### 3. pure recipeを新規isolated workspaceで一度実行

1. `[workflow]`で`strict_runtime_enabled = true`, `strict_child_workflows_enabled = true`を設定し、pure runの間`strict_agent_enabled = false`のままにします。既存の`allowed_roots`配下に新しい空workspaceを作ります。
2. Console管理Bridgeを起動し、health/statusがreadyでControl API routesが利用可能なことを確認します。Console DeveloperからControl API tokenを取得し、既存のSecureString prompt方式でローカルhelperへ入力します。Bearer headerへmemory-onlyで渡し、tokenをcommand line、body file、log、stdoutへ出しません。
3. `pure/child.yaml`とcontractを`POST /ui-api/control/workflow-definitions`で先に保存し、返却されたdefinition UUIDをroot YAMLの`__CHILD_DEFINITION_ID__`へ差し替え、`pure/root.yaml`とcontractを同じrouteへ保存します。各definition bodyは`mutation_request_id`, `source_yaml`, `max_live_codex_jobs: 1`, `contract`を含めます。
4. `POST /ui-api/control/workflow-definitions/{root_definition_id}/runs`を一度だけ送り、`revision: 1`, 新規`client_request_id`, canonical `workspace_root`, `input: {"items":["NG","OK"]}`を渡します。startがtimeout/409/応答不明なら同じIDをGET/listし、盲目的にPOSTし直しません。
5. 完了後は`GET /ui-api/control/workflows/{workflow_id}`, `/result`, `/ui-api/control/workflows?limit=50`, definition revisionと`/graph`を読み、同一root/result/graphを照合します。期待root resultは`accepted=true`, `seen=2`, `verdicts=["NG","OK"]`です。
6. 既知の成功runについてのみ、同じdefinition/revision/input/client_request_idのsaved-run POSTを一度再実行し、同じrun/workflow IDが返り、新しいrun directoryやDBOS rootが作られないことを確認します。response不明の初回startに対する再POSTとは区別します。

以下はPowerShell 7でControl API経由のpure definition保存と単一startを行う例です。`$repo`, `$allowedRoot`, `$workspace`, `$uiPort`を手順1で確認した値へ設定し、recipe filesはレビュー済みdev checkoutから読みます。tokenはConsole Developerからsecure promptへ入力し、Authorization headerにメモリ内だけで保持します。startまたはdefinition POSTがtimeout/409/応答不明になった場合、全blockを再実行せず、該当するrequest IDでread-only照合します。

```powershell
$repo = 'D:\CodexBridge' # reviewed dev checkout
$allowedRoot = 'D:\Approved\workflow-root' # observed configured allowed root
$workspace = Join-Path $allowedRoot ("d6-i6-pure-" + [guid]::NewGuid().ToString('N'))
$uiPort = 18001 # observed ui_port
$api = "http://127.0.0.1:$uiPort"
$defs = "$api/ui-api/control/workflow-definitions"
New-Item -ItemType Directory -Path $workspace | Out-Null

function Invoke-ControlJson {
  param([string]$Method, [string]$Path, [object]$Body = $null)
  $request = @{ Method = $Method; Uri = "$api$Path"; Headers = $headers; TimeoutSec = 180 }
  if ($null -ne $Body) {
    $request.ContentType = 'application/json'
    $request.Body = $Body | ConvertTo-Json -Depth 100 -Compress
  }
  Invoke-RestMethod @request
}

$secureToken = Read-Host 'Console Control API token' -AsSecureString
$tokenPointer = [IntPtr]::Zero
$plainToken = $null
$headers = @{}
$previousErrorActionPreference = $ErrorActionPreference
try {
  $ErrorActionPreference = 'Stop'
  $tokenPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
  $plainToken = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($tokenPointer)
  $headers['Authorization'] = "Bearer $plainToken"
  $headers['Origin'] = "http://127.0.0.1:$uiPort"

  $recipe = Join-Path $repo 'docs/workflow-design/phases/d6-i6-acceptance-recipe/pure'
  $childBody = @{
    mutation_request_id = [guid]::NewGuid().ToString('N')
    source_yaml = Get-Content -LiteralPath (Join-Path $recipe 'child.yaml') -Raw
    max_live_codex_jobs = 1
    contract = Get-Content -LiteralPath (Join-Path $recipe 'child-contract.json') -Raw | ConvertFrom-Json -AsHashtable
  }
  $child = Invoke-ControlJson POST '/ui-api/control/workflow-definitions' $childBody
  $rootSource = (Get-Content -LiteralPath (Join-Path $recipe 'root.yaml') -Raw).Replace('__CHILD_DEFINITION_ID__', [string]$child.definition_id)
  $rootBody = @{
    mutation_request_id = [guid]::NewGuid().ToString('N')
    source_yaml = $rootSource
    max_live_codex_jobs = 1
    contract = Get-Content -LiteralPath (Join-Path $recipe 'root-contract.json') -Raw | ConvertFrom-Json -AsHashtable
  }
  $root = Invoke-ControlJson POST '/ui-api/control/workflow-definitions' $rootBody
  $startBody = @{
    client_request_id = [guid]::NewGuid().ToString('N')
    revision = 1
    workspace_root = (Resolve-Path -LiteralPath $workspace).Path
    input = Get-Content -LiteralPath (Join-Path $recipe 'input.example.json') -Raw | ConvertFrom-Json -AsHashtable
  }
  $run = Invoke-ControlJson POST "/ui-api/control/workflow-definitions/$($root.definition_id)/runs" $startBody
  "definition_id=$($root.definition_id); client_request_id=$($startBody.client_request_id); run_id=$($run.run_id); workflow_id=$($run.workflow_id)"
  Read-Host 'Wait until the workflow is terminal in Console/status, then press Enter for read-only verification'
  $detail = Invoke-ControlJson GET "/ui-api/control/workflows/$($run.workflow_id)"
  if ($detail.status -ne 'succeeded') { throw 'workflow has not reached succeeded; do not replay yet' }
  $result = Invoke-ControlJson GET "/ui-api/control/workflows/$($run.workflow_id)/result"
  if ($result.accepted -ne $true -or $result.seen -ne 2 -or ($result.verdicts -join ',') -ne 'NG,OK') { throw 'pure recipe result did not match acceptance values' }
  Invoke-ControlJson GET '/ui-api/control/workflows?limit=50'
  Invoke-ControlJson GET "/ui-api/control/workflow-definitions/$($root.definition_id)/graph"
  # After success and read-only comparison only: replay the exact same request body once.
  $replay = Invoke-ControlJson POST "/ui-api/control/workflow-definitions/$($root.definition_id)/runs" $startBody
  if ($replay.run_id -ne $run.run_id -or $replay.workflow_id -ne $run.workflow_id) { throw 'request replay returned a different run identity' }
}
finally {
  $headers.Clear()
  $plainToken = $null
  if ($tokenPointer -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($tokenPointer) }
  $secureToken.Dispose()
  $ErrorActionPreference = $previousErrorActionPreference
}
```

この例でtimeout/409になった場合はそこで停止し、後半のPOSTを実行せず、保存済みrequest IDとrun IDのread-only照合へ切り替えます。Agent variantはrecipe pathを`agent`にし、child/root sourceとcontractを同様に保存します。Agent用workspaceには別途fixture seedを複製し、input JSONのplaceholderをそのfixtureの値で置き換えてから一回startします。

### 4. Agent recipeを新しいisolated workspaceで一度実行

1. pure runのworkerが終了したことをGET/statusで確認します。`strict_agent_enabled = true`へ変更し、Bridgeを通常手順で停止して再起動します。`strict_runtime_enabled`と`strict_child_workflows_enabled`はtrueのままです。Agent workspaceは新規に作り、repository本体、運用state、`tmp`, stagingを使いません。
2. [D5-I5 fixture seed](d5-i5-repair-loop-recipe/fixture-seed/)を複製し、baseline unittestが3/5 pass・lower/upper境界だけfailすること、test file SHA-256、Git baseline commit/hashを保存します。1回目repairはlowerだけを修正しupperを残す指示、2回目は残ったupperだけを直す指示です。
3. Agent child definitionを通常のstrict saved-definition routeで保存し、Agent root definitionをD6 saved-definition routeで保存します。Agent root inputは`agent/input.example.json`から作成し、placeholderを実値へ置換します。`agents`へ選択済みprovider/model/effort、`fixture`へ新workspace内の実path/command/hash、`repair_attempts`へ2段階指示を入れます。root/childとも`max_live_codex_jobs = 1`です。
4. child/Agentを含むD6 graphへcurrent authorityが必要です。`allowed_roots`にisolated workspaceを含め、local target/port、strict runtime/child/agent flagsを確認します。startは新規request IDで一度だけ行います。期待経路はrepair `NG`→`OK`、独立review `OK`、output `accepted=true`, `attempts=2`, `repair_verdicts=["NG","OK"]`, `review_verdict="OK"`です。Agentの実際のdispatch/turn identityと結果を記録します。
5. Agent後にoperator自身がfixtureで同じunittestを実行し、5/5 pass、test hash不変、Git diffが許可した`src/bounds.py`一つだけ、`git diff --check`成功を独立確認します。実際のAgentが2段階経路を取らなかった場合は、その結果のまま記録し再runしません。

### 5. Read-only artifact照合と#221 pending観測

Run artifactsは`<state_root>/<run_id>/`です。主要な証拠:

- `requests.sqlite`: global request/source/binding identity。通常はAPI GETとstore read-only inspectorで照合。
- `manifest.json`, `input.json`, `d6-pinned-snapshot-v1/child-workflow-graph.json`, `d6-pinned-snapshot-v1/pinned-revisions/<definition_uuid>/<revision>/workflow.yaml`と`contract.json`: pinned root/tree/source/input binding。
- `dbos.sqlite`: `workflow_status`のroot/child status/parent、`operation_outputs`のnative start/join link。
- `child-invocations.sqlite`: `child_invocations`, `child_receipts`。receipt照合時に`result_json`やAgent promptをlogへ出さず、binding/result digestだけを比較。
- `variables.sqlite`, `agent-authority.json`, Agentを含むscopeの`agent_invocations.sqlite`, `d6-terminal.json`, `worker-entry-status.json`, `start-worker.json`, `recovery-worker.json`。
- `children/<child_execution_id>/manifest.json`, `input.json`, `variables.sqlite`とAgent childの場合のAgent ledger。

DB確認はread-only connection（SQLite URI `mode=ro`）で行い、`workflow_status`のroot+childが成功、各childのnative parent/start/join linkが一致、child invocationとreceipt件数・binding/result digestが一致することだけを確認します。`result_json`、prompt、tokenは表示しません。status/result APIとdefinition graphを独立の公開読取として照合し、DB直接更新・ledger修復はしません。

次の例はID・state・digestだけを表示するread-only照合です。`$runDir`をGETで確認したrunのpathに置き換えます。

```powershell
$oldD6RunDir = $env:CODEXBRIDGE_D6_I6_RUN_DIR
$env:CODEXBRIDGE_D6_I6_RUN_DIR = '<verified state_root>\<run_id>'
try {
@'
import os
import sqlite3
from pathlib import Path

run_dir = Path(os.environ["CODEXBRIDGE_D6_I6_RUN_DIR"])

def rows(name: str, sql: str):
    database = run_dir / name
    uri = database.as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        return connection.execute(sql).fetchall()

print("dbos", rows("dbos.sqlite", "SELECT workflow_uuid, status, parent_workflow_id FROM workflow_status ORDER BY workflow_uuid"))
print("native_links", rows("dbos.sqlite", "SELECT workflow_uuid, function_id, function_name, child_workflow_id FROM operation_outputs WHERE child_workflow_id IS NOT NULL ORDER BY workflow_uuid, function_id"))
print("children", rows("child-invocations.sqlite", "SELECT child_execution_id, child_workflow_id, parent_execution_id, node_pointer, iteration_vector_json FROM child_invocations ORDER BY created_at"))
print("receipts", rows("child-invocations.sqlite", "SELECT invocation_sha256, binding_sha256, result_sha256 FROM child_receipts ORDER BY created_at"))
'@ | uv run --no-sync python -
  if ($LASTEXITCODE -ne 0) { throw "read-only verification failed: $LASTEXITCODE" }
}
finally {
  if ($null -eq $oldD6RunDir) { Remove-Item Env:\CODEXBRIDGE_D6_I6_RUN_DIR -ErrorAction SilentlyContinue }
  else { $env:CODEXBRIDGE_D6_I6_RUN_DIR = $oldD6RunDir }
}
```

#221 startup/terminal pendingは実機の自然な観測だけ記録します。起動を意図的に遅らせたりshutdownを誘発したりしません。10秒を超えた場合の同一generation/PID、ready時刻、shutdownなしを記録します。通常所要時間が10秒未満ならslow startup pathは未観測とします。terminal公開中はGETが返したstatus/result/reason、worker-entryとDBOSのread-only証拠を時刻付きで記録します。死活不明や矛盾はsuccessへ読み替えません。

### 6. Rollback条件

- **D6 reservation作成前:** Bridge/worker停止を確認し、設定を戻せます。schema v2移行前の旧runtimeへ戻す必要がある場合は、全writer停止後に移行時backupを復元します。復元対象とrequest row件数を事前確認します。
- **D6 v3 reservation作成後:** schema v1 backupへ戻すとv3 request/bindingとrun directoryの整合性を失います。DB/run/child/receiptを削除・個別編集・旧backup復元しません。新規D6 admissionを止め、証拠を保持してChatGPTレビューに回します。新runtimeをread-only確認に使い、再起動やmigrationの追加はしません。

## 今回の検証範囲と未実施

- pure C2 production e2e、Windows process identity負例、Agent recipe static graph validationのみを対象にします。テストはtemp stateで、実Agent/providerや運用Bridge/config/stateは使いません。
- C2のfull pytest記録は[C2 test performance baseline](D6-I5C2-test-performance-baseline.md)の`4,801 passed / 42 failed / 27 skipped`を保持します。42 nodeは個別分類済み、うち4 Console nodeはorigin/devでも再現した記録です。このfollow-upで全体pytestは再実行しません。
- 実運用configの有効値、現在のstate root、requests schema versionはこの準備工程で読み取っていません。手順1でoperatorがread-only確認します。
- #221の長時間/terminal raceの実機強制試験、実Agent run、実migration、D6 I6受入は未実施です。D6 formal statusはDRAFTです。

## 今回の検証結果

- `test_saved_d6_api_runs_native_worker_and_projects_terminal_result`, `test_d6_root_worker_observation_requires_matching_live_process_identity`, `test_i6_agent_recipe_is_static_validated_without_starting_a_worker`: **3 passed in 36.86s** (`C:/Users/weito/AppData/Local/Temp/d6i6z6df12942`)。pure product runはroot+2 childのDBOS rowがすべてSUCCESS、child receipt 2件、root result `accepted=true`, `seen=2`, `verdicts=["NG","OK"]`、同一request replayで同じrun identity、終了後のroot variable-store reopenを確認しました。Agent variantはdefinition保存/graph compileのみでrun directoryなしです。
- terminal投影はDBOS success→terminal未公開→terminal公開/entry running→terminal+entry completedの順を確認し、前2状態はresultなし・reason codeなしのrunning、最終状態はsucceededです。物理worker observationが不一致/deadの場合はstale manager statusがrunningでもneeds_reconciliationを維持しました。Windows process identity testではmanager-wrapper parentとworker-child markerの実processを使いました。
- `uv run --no-sync ruff check src tests scripts`: exit 0。`ruff format --check`: 435 files formatted。`mypy src`: 179 source files, no issues。`tests/test_python_module_size.py`: 24 passed in 2.55s (`C:/Users/weito/AppData/Local/Temp/d6is7518b113`)。`compileall`と最終`git diff --check`も実行済みです。
- 4つのPowerShell runbook blockはPowerShell parserでsyntax errorなしを確認しました。API/migration commandは実行していません。
- 全pytest、実運用migration/config/state、Bridge restart、実Agent dispatchは実施していません。C2全体pytestの失敗記録と測定raw artifactsは変更していません。

## 2026-12-05 I6 pure実機結果とgraph API修正

- Console管理Bridgeの新しいI6試行では、pure rootは`accepted=true`, `seen=2`, `verdicts=["NG","OK"]`で成功し、root/childのDBOS SUCCESS、2 child receipt、4 native start/join link、root/child variable history、worker-entry completed/exit 0、terminal succeededを確認しました。既存runは再実行していません。
- 認証済みdetail/result/listはHTTP 200でしたが、保存済みrootの`GET .../graph?revision=1`だけがHTTP 500 `internal`でした。helperは同じrequestのreplayもAgent startも送っていません。pure runのraw request rowが`running`でも、fresh verified projection・DBOS・worker-entry・terminal証拠は成功を示しています。
- 原因はD6 repository getterがexact revisionとpinned graphを検証した後、graph APIが通常`project_workflow_graph`を呼び、通常validatorが`codexbridge-workflow`を拒否することでした。修正では認証・repository getter・revision/ETag・response schemaを維持し、D6有効かつD6対応repositoryから取得したchild-call revisionだけに専用の内部graph projectionを使用します。内部経路もstrict contract付き`_validate_workflow_for_d6`を実行し、`codex_job_live=False`を維持します。通常projector/default validatorは引き続きD6 callを拒否し、graph schema version 1と親revision内のcall node/pointer/scope/edgeをそのまま返します。
- 回帰テストはtemp strict repositoryへI6 pure/Agent recipeを保存し、認証済みexact/latest pure graphとAgent graphを検証します。pinned child UUID/revision/input、D5 loop scope、node pointer、schema/ETagを確認し、unauthorized・D6 flag off・通常projectorを拒否します。GET前後のdefinitions row件数をread-only比較し、request DB/runを作らないことも確認します。
- 運用保存済みpure revisionは新コードの`repository.get_d6`と同じ内部projectorでread-onlyに再検証でき、schema 1・11 task nodes・2 scopes・15 edges・child call 1件（`/do/2/repair-loop/do/1/repair-child`）を得ました。これは稼働BridgeのHTTP routeが更新された証拠ではありません。Bridgeはこの修正を含むdevへ統合・再起動後に、同じ保存revisionのexact/latest graph GETを再確認します。
- 当時の次操作候補（graph GET、同一request replay）は後続のpure再受入で完了しました。pure runを再作成する必要はありません。Agent受入は別の新規recipe revision/requestで行います。
- `tests/test_workflow_graph.py tests/test_workflow_definition_api.py tests/test_workflow_d6_i1a_child_graph.py tests/test_workflow_d6_i5c1_reservation_storage.py tests/test_workflow_d6_i6_graph_api.py`: **63 passed in 61.70s**。`tests/test_python_module_size.py`: **24 passed in 3.11s**。Ruff check/format、`mypy src`（179 source files）、compileallも成功しました。
- `scripts/check_python_module_size.py --check`は45件の既存over-budget/baseline違反を報告してexit 1（未変更の既存module/script/test）。変更したPythonファイルはRuffとmodule-size testを通過しています。このcheckのrepo-wide違反は今回の限定修正では変更していません。

## 2026-12-05 I6 pure再受入完了

- PR #237統合後の稼働Bridgeに対し、保存済みpure graph exact/latest GETはHTTP 200でした。同一request `87823047e7354481883360ded3e0dd59`のreplayはHTTP 202を返し、既存run `run-c3a3882ecb0b46cd9f5ba0c687329371`とworkflow `d662528f-28b9-4842-be67-d6efc55d74fa`に一致しました。追加run/child/dispatchはなく、artifactも照合済みです。
- pure受入を完了とし、再実行・再replayはしません。以降のI6作業はAgent recipeの修正を新しいchild/root revisionと新規requestで検証する範囲です。

## 2026-12-05 I6 Agent recipe mapping修正

- 既存Agent受入runでは、repair Agent turn自体は正常完了し、lower boundaryだけを直した後のテスト失敗も期待どおりの初回NGでした。child classify taskで失敗し、receiptは作られませんでした。既存run・定義・requestは保持し、再送やresumeはしていません。
- 根因はrecipeがAgent task outputを`${ $input }`で写し、Agent result envelopeの`status/error/data`を捨てていたことです。実fixtureのAgent応答形を使うとchild output contract違反を隔離DBOS上で再現できました。runtime/providerの変更は不要です。
- `repair-child.yaml`はAgent envelopeと明示`attempt`をoutputへ写し、classifyで`SUCCEEDED`・null error・object data・boolean `tests_passed`を確認してからOK/NGを決めます。その他はUNKNOWNとし、summaryを型確認して保持し、なければ明示的なUNKNOWN説明を返します。changed_filesはstring配列だけを保持します。repair childへのfixture・agents・attempt instructionはrootの保存済み`input_snapshot`から明示的に渡します。
- `root.yaml`のreview Agent outputは`${ . }`でresult envelopeを保持します。reviewを実行しない経路は`accepted=false`、`review_verdict=UNKNOWN`の通常結果として扱い、技術的失敗の意味は変更しません。既存のimmutable definitionやcontractは上書きしていません。
- 回帰テストは保存Recipe YAMLとJSON contractをそのまま読み、隔離DBOS native executor、既存Agent executor、実応答schemaを通します。正常シナリオは3 fake dispatch（repair NG→OK、独立review OK）、2 child、2 receipt、4 native start/join linksと期待root resultを検証します。review skipも2 dispatchで`accepted=false`/`UNKNOWN`を確認します。分類処理はmockしていません。テスト用fake DBにはprompt本文を保存しません。
- 実機再受入では、旧失敗runとimmutable revisionを保持します。許可root内に新しいfixture copyを作り、baseline commit `f5e6396ac9d787849c53d37660e0b8566b300d47`、初期unittest 3/5、test SHA-256 `d53f83155f3b179fb31a48d9b2140208a5431cac00f0d25c3ac821986ba25f45`を照合します。child recipeを新しいdefinition/revisionとして先に保存し、rootをその正確なchild revisionへpinして新しいroot revisionを保存、新規client request IDを使います。pure runの再実行・replayは不要です。I6レビューとdev統合後、Agent rootを一度だけstartし、実dispatch/turn IDs、2 child receipts、root resultと独立unittest 5/5、test hash不変、`src/bounds.py`だけの変更、`git diff --check`を確認します。今回、運用API保存/start、認証helper、実Agent、Bridge再起動、設定・migration変更は実施していません。
- 最終focused検証では新規`tests/test_workflow_d6_i6_agent_recipe.py`、graph API regression、既存`test_d5_root_and_child_scopes_call_agents_with_fake_provider`をまとめて**4 passed in 85.41s**で確認しました。新規DBOS testは正常経路3 dispatch/NG→OK→review OKと、review skip時の2 dispatch/UNKNOWNを確認し、DBOS `d6.native.child.v1` startと`DBOS.getResult` join link、root/child単位の所有者も照合しました。初回focused実行ではfake workerの追加行にindentation errorがあり、該当箇所を直してfresh basetempで再実行しました。Recipe failureではありません。

## 2026-12-05 I6 review schema・Agent invocation読取修正

- 既存Agent再受入runでは、root/child worker・DBOS root+2 child・2 receipt・4 native start/join link・3 completed Agent invocationが保存されています。repairはNG→OKで、独立testは5/5、test hashは不変、変更ファイルは`src/bounds.py`のみでした。保存済みroot resultは引き続き`accepted=false`, `review_verdict=UNKNOWN`です。既存run、definition revision、ledger、request、resultは書き換えていません。
- 保存済みreview final textはJSONとして読み取れ、verdictは`OK`、findingsは3件の`{check,result,evidence}` objectで、全fieldがstringでした。旧schemaが`findings.items`をstringに限定していたため、既存`result_from_observation`が厳格に`output_invalid`へ変換し、root summarizeは通常データとして`UNKNOWN`を返していました。修正版schemaを実際の保存final textへoffline適用し、同じAgent request/result変換と保存Recipeの実summarize `set`/jq評価を通したところ、`SUCCEEDED`・errorなし、`accepted=true`, `attempts=2`, `repair_verdicts=["NG","OK"]`, `review_verdict="OK"`になりました。これは修正後schemaによるoffline再評価であり、保存済みlive resultの変更・再実行・受入statusの書換えではありません。診断に使ったfinal textは735 UTF-8 bytes、SHA-256 `01ab3fbfe49e35f02bea791bf6c9475aa40ba88c9957229fc2404b1e76640c90`です。raw textやpromptは記録していません。
- `root.yaml`のreview promptにJSON例と3つのstring fieldを明記し、schemaもrequired 3 keys・`additionalProperties: false`のobject arrayへ修正しました。verdict enum、top-level required、strict response validationは維持しています。隔離DBOS fake Agentのreview応答を具体的finding objectに変更し、field型不正は従来どおりUNKNOWN/`output_invalid`となる回帰を維持しました。
- 既存Agent list HTTP 500の原因は、run format 3の予約をstrict v2専用readerへ渡す分岐漏れでした。D6 status projectionで検証済みのroot・全child/孫Agent recordsを同一操作内でserviceへ返し、既存のpinned identity・authority・task/vector・target・ledger・dispatch/result検証後に、既存serializerでlist/detailへ渡します。global order `(created_ms, invocation_id)`、既存cursor/limit、digest付きdetail、認証、read-only境界を維持し、別scope scanと二重status projectionは行いません。v2 readerは従来どおりです。D6純粋runのAgentなしは404、D6 Agent treeの不整合は既存projectionを通じ409になります。prompt/final text/raw request/resultは返しません。
- 保存Recipeから作った隔離native DBOS root+2 child fixtureを認証済みASGI serviceへ通し、Agent list 3件、limit 1/2 cursorページング、3件のdetail、未知workflow/invocationの404、child Agent ledger破損時409、read-only artifact hash不変を確認しました。limit 1の回帰を追加した初回実行では、テストが既存仕様（満杯の最終ページにもnext cursorを返し得る）を越えて空ページまで問い合わせて失敗しました。テストは期待件数に達した時点で止めるよう修正し、API挙動は変更せず同テストを再実行して**1 passed in 41.87s**でした。recipe DBOS normal/skip/invalid、pure no-Agent経路、projection/ownershipも同じ検証範囲で通過しています。
- 実運用run artifactに対しても、Bridge/APIへ接続せずserviceのhistorical read-only list/detail経路を新規processから実行しました。root+childの3件をserializeでき、operationは`invoke` 3件、detail digestあり、prompt/final_text/request/result payload fieldなしを確認しました。request DB、definition DB、manifest、child ledger、DBOS、variable store、terminal、worker-entry、root/child Agent ledgerの計11 artifact hashは読取前後で一致しました。これは実運用HTTP routeの再確認ではありません。
- 既存v2 Agent APIのreal worker integrationは**1 passed in 109.10s**、D6 I3-B tree projectionとC2 Agent-owner shutdown regressionは**7 passed in 94.59s**、D6 recipe/APIとpure no-Agentの同一focused runではページングテストの修正前に**5 passed / 1 failed in 144.21s**でした（失敗は上記テスト期待値のみ）。修正後API testはfresh basetempでpassしています。全pytestは実行していません。
- 既存運用観測では、request rowのraw stateが`needs_reconciliation`でも、同一runのDBOS/terminal/worker証拠に基づくread-only projectionは`succeeded`を返しており、成功run自体はactive capacityに数えられていません。以前のfailed runはactive 1件として残存します。台帳の直接修復・削除はしていません。start所要時間81.832s、reservationからhelper応答まで12.4sという記録があり、`needs_reconciliation`観測とDBOS readyの時刻差は約6msでした。これらは観測値であり因果関係を示しません。readiness deadlineを通ったか、どのstart branchが応答遅延を生んだかは未確定です。現在の診断reason allowlistではその分岐を特定できる根拠も不足しています。今回の修正はこの起動timeout・admission latency・raw request terminal同期には触れていません。
- 新規run、Agent dispatch、pure replay、運用HTTP POST、Bridge再起動、設定変更、migration、運用DB書換え、full pytestは行っていません。D6 formal statusはDRAFTのままです。既存live resultの`accepted=false`と修正schemaでのoffline期待結果`accepted=true`は別の証拠として扱います。

## 2026-12-05 I6 final read-only GETとcloseout

- 最終認証済みread-only helperは、PR #239 merge後の稼働Bridgeに対して8 GETを実行し、workflow list/detail/result、Agent listの2ページ、3 detailがすべてHTTP 200だったと記録しました。rootは`succeeded`、workerは`completed`。Agentは3件で一意・整列され、repair 2件は`SUCCEEDED`、reviewは`FAILED`/`output_invalid`です。detail digestとturn identityが一致し、prompt/final textなどprivate payloadは返らず、POSTはありませんでした。
- helper全体は2つの局所assertionで`passed=false`でした。live response bodyは保存されていないため本文そのものは確認できません。製品serializerとstateを読むoffline service経路では、list itemは`workflow_id`/statusを持ち`run_id`を含まず、detailにrun IDがあります。対象workflowは現行list queryの先頭50件に含まれます。従ってlist assertionの失敗はlist itemにrun IDを要求したhelper期待値の誤りです。result endpointが返す保存済みenvelope内ではbusiness fieldsが`result`配下にあります。offline projectionで対象runの履歴値`accepted=false`, `attempts=2`, `repair_verdicts=["NG","OK"]`, `review_verdict="UNKNOWN"`を確認し、top-levelを読むhelper assertionが誤りと特定しました。保存済みlive HTTP bodyの値を直接観測したとは記録しません。
- helperの修正版はPowerShell 7から実際のHTTP呼び出し経路をローカルdummy HTTP serverに向け、list/detail/resultとAgent paging/detailの正常shape、および401/403/500・不正JSON・通信失敗の診断を検証しました。これはoffline helper検証であり、稼働Bridgeに再接続した結果ではありません。以前の8件のlive GET結果を上書きせず、再実行・POST・token再入力はしていません。
- 完了範囲とbusiness結果の区別、実run/turn/artifact、remaining itemsは[D6-I6 operational acceptance evidence](D6-I6-operational-acceptance-evidence.md)にまとめました。pure実機成功とAgent実行基盤/APIの記録範囲は受入済みです。Agent live business resultは`accepted=false`のままで、修正schemaによるoffline期待値`accepted=true`と混同しません。D6 formal designはDRAFTです。
