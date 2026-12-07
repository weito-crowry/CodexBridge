[CmdletBinding()]
param(
  [Parameter(Mandatory)]
  [ValidateSet('Initialize', 'Validate', 'Submit', 'Observe')]
  [string]$Action,
  [string]$PlanPath,
  [string]$AllowedRoot,
  [string]$ReviewedFeatureSha
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$i4Root = Join-Path $repoRoot 'docs/workflow-design/phases/d7-i4-multi-issue-git-recipe'
$i5Root = Join-Path $repoRoot 'docs/workflow-design/phases/d7-i5-acceptance-recipe'
$pythonExe = Join-Path $repoRoot '.venv/Scripts/python.exe'

function Invoke-Git {
  param([string]$Directory, [string[]]$GitArgs)
  $output = & git -C $Directory @GitArgs 2>$null
  if ($LASTEXITCODE -ne 0) { throw "Git fixture command failed: $($GitArgs[0])" }
  return (($output | ForEach-Object { [string]$_ }) -join [Environment]::NewLine).Trim()
}

function Invoke-GitInit {
  param([string[]]$GitArgs)
  $output = & git @GitArgs 2>$null
  if ($LASTEXITCODE -ne 0) { throw 'Git fixture initialization failed.' }
  return (($output | ForEach-Object { [string]$_ }) -join [Environment]::NewLine).Trim()
}

function Write-JsonFile {
  param([string]$Path, [object]$Value, [switch]$CreateNew)
  $json = ConvertTo-Json -InputObject $Value -Depth 100
  $encoding = [System.Text.UTF8Encoding]::new($false)
  if ($CreateNew) {
    $stream = [System.IO.File]::Open(
      $Path, [System.IO.FileMode]::CreateNew,
      [System.IO.FileAccess]::Write, [System.IO.FileShare]::None
    )
    try {
      $writer = [System.IO.StreamWriter]::new($stream, $encoding)
      try { $writer.Write($json) } finally { $writer.Dispose() }
    } finally {
      if ($stream) { $stream.Dispose() }
    }
  } else {
    [System.IO.File]::WriteAllText($Path, $json, $encoding)
  }
}

function Read-Plan {
  if (-not $PlanPath) { throw '-PlanPath is required for this action.' }
  $resolved = (Resolve-Path -LiteralPath $PlanPath).Path
  return (Get-Content -LiteralPath $resolved -Raw | ConvertFrom-Json -AsHashtable)
}

function Get-FileSha256 {
  param([string]$Path)
  return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Get-TextSha256 {
  param([string]$Text)
  $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
  return [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
}

function Invoke-BaselineTest {
  param([string]$Workspace, [string]$Pattern, [string]$LogPath)
  Push-Location -LiteralPath $Workspace
  try {
    $output = & $pythonExe -B -m unittest discover -s tests -p $Pattern 2>&1
    $exitCode = $LASTEXITCODE
  } finally { Pop-Location }
  $text = ($output | ForEach-Object { [string]$_ }) -join [Environment]::NewLine
  [System.IO.File]::WriteAllText($LogPath, $text, [System.Text.UTF8Encoding]::new($false))
  if ($exitCode -ne 1 -or $text -notmatch 'FAILED \(failures=1\)') {
    throw "Expected exactly one baseline failure for $Pattern; observed exit $exitCode."
  }
  return [ordered]@{
    command = "python -B -m unittest discover -s tests -p $Pattern"
    exit_code = $exitCode
    expected_failures = 1
    log_path = $LogPath
  }
}

function Save-Journal {
  param([hashtable]$Journal)
  Write-JsonFile -Path $script:journalPath -Value $Journal
}

function Get-AuthHeaders {
  $secureToken = Read-Host 'Console Control API token' -AsSecureString
  $pointer = [IntPtr]::Zero
  $plainToken = $null
  try {
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
    $plainToken = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    return @{ Authorization = "Bearer $plainToken"; Origin = $script:origin }
  } finally {
    $plainToken = $null
    if ($pointer -ne [IntPtr]::Zero) {
      [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
    $secureToken.Dispose()
  }
}

function Invoke-Control {
  param([string]$Method, [string]$Path, [hashtable]$Headers, [object]$Body)
  $request = @{
    Method = $Method
    Uri = "$($script:plan.api_base)$Path"
    Headers = $Headers
    TimeoutSec = 180
    SkipHttpErrorCheck = $true
  }
  if ($null -ne $Body) {
    $request.ContentType = 'application/json'
    $request.Body = ConvertTo-Json -InputObject $Body -Depth 100 -Compress
  }
  try { $response = Invoke-WebRequest @request }
  catch { throw "Control API outcome is unknown for $Method $Path; do not resend a POST." }
  $parsed = $null
  if ($response.Content) {
    try { $parsed = $response.Content | ConvertFrom-Json -AsHashtable }
    catch { throw "Control API returned an unreadable response for $Method $Path." }
  }
  return [pscustomobject]@{ StatusCode = [int]$response.StatusCode; Body = $parsed }
}

function Get-RequestLedgerIdentity {
  param([string]$StateRoot, [string]$ClientRequestId)
  $code = @'
import json
import pathlib
import sqlite3
import sys
database = pathlib.Path(sys.argv[1]) / "requests.sqlite"
request_id = sys.argv[2]
if not database.is_file():
    print(json.dumps({"found": False, "reason": "database_missing"}))
    raise SystemExit(0)
try:
    uri = database.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=2) as connection:
        connection.execute("PRAGMA query_only=ON")
        row = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, state "
            "FROM workflow_requests WHERE client_request_id=?",
            (request_id,),
        ).fetchone()
except sqlite3.Error:
    print(json.dumps({"found": False, "reason": "read_failed"}))
    raise SystemExit(2)
if row is None:
    print(json.dumps({"found": False, "reason": "request_missing"}))
else:
    print(json.dumps({
        "found": True, "client_request_id": row[0],
        "workflow_id": row[1], "run_id": row[2], "state": row[3],
    }))
'@
  $output = & $pythonExe -B -c $code $StateRoot $ClientRequestId 2>$null
  if ($LASTEXITCODE -ne 0) {
    throw 'Read-only request identity lookup failed; do not resend the request.'
  }
  try { return ($output -join [Environment]::NewLine) | ConvertFrom-Json -AsHashtable }
  catch { throw 'Read-only request identity lookup returned an invalid summary.' }
}

function Assert-FixtureState {
  param([hashtable]$RunPlan)
  if (-not (Test-Path -LiteralPath $RunPlan.fixture_path -PathType Container)) {
    throw 'The dedicated fixture workspace is missing.'
  }
  if (-not (Test-Path -LiteralPath $RunPlan.bare_remote_path -PathType Container)) {
    throw 'The dedicated local bare remote is missing.'
  }
  $branch = Invoke-Git $RunPlan.fixture_path @('symbolic-ref', '--quiet', 'HEAD')
  $head = Invoke-Git $RunPlan.fixture_path @('rev-parse', '--verify', 'HEAD')
  $status = Invoke-Git $RunPlan.fixture_path @('status', '--porcelain=v1', '--untracked-files=all')
  $remoteHead = Invoke-Git $RunPlan.bare_remote_path @('rev-parse', '--verify', 'refs/heads/main')
  if ($branch -ne $RunPlan.expected_branch_ref -or
      $head -ne $RunPlan.initial_head -or
      $remoteHead -ne $RunPlan.expected_remote_head -or $status) {
    throw 'The fixture no longer matches its clean initial branch and remote identity.'
  }
  foreach ($relative in $RunPlan.test_hashes.Keys) {
    if ((Get-FileSha256 (Join-Path $RunPlan.fixture_path $relative)) -ne $RunPlan.test_hashes[$relative]) {
      throw "A fixture test changed after initialization: $relative"
    }
  }
}

if ($Action -eq 'Initialize') {
  if (-not $AllowedRoot) { throw '-AllowedRoot is required for Initialize.' }
  if (-not (Test-Path -LiteralPath $AllowedRoot -PathType Container)) {
    throw 'Allowed root does not exist; no directory was created.'
  }
  if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
    throw 'The existing repository .venv Python is unavailable; no environment was changed.'
  }
  $allowed = (Resolve-Path -LiteralPath $AllowedRoot).Path
  $suffix = [guid]::NewGuid().ToString('N').Substring(0, 8)
  $label = "d7i5-$suffix"
  $workspace = Join-Path $allowed $label
  $tempBase = Join-Path ([System.IO.Path]::GetTempPath()) $label
  if ((Test-Path -LiteralPath $workspace) -or (Test-Path -LiteralPath $tempBase)) {
    throw 'A generated fixture path already exists; nothing was overwritten.'
  }
  New-Item -ItemType Directory -Path $workspace | Out-Null
  New-Item -ItemType Directory -Path $tempBase | Out-Null
  Get-ChildItem -LiteralPath (Join-Path $i5Root 'seed') -Force |
    Copy-Item -Destination $workspace -Recurse

  $baselineA = Invoke-BaselineTest $workspace 'test_lower_bound.py' (Join-Path $tempBase 'baseline-issue-a.txt')
  $baselineB = Invoke-BaselineTest $workspace 'test_upper_bound.py' (Join-Path $tempBase 'baseline-issue-b.txt')

  Invoke-GitInit @('init', '--initial-branch=main', $workspace) | Out-Null
  Invoke-Git $workspace @('config', '--local', 'user.name', 'D7 I5 Fixture') | Out-Null
  Invoke-Git $workspace @('config', '--local', 'user.email', 'd7-i5-fixture@example.invalid') | Out-Null
  Invoke-Git $workspace @('add', '--all', '--', '.') | Out-Null
  Invoke-Git $workspace @('commit', '-m', 'D7-I5 independent boundary fixture baseline') | Out-Null

  $bareRemote = Join-Path $tempBase 'remote.git'
  Invoke-GitInit @('init', '--bare', '--initial-branch=main', $bareRemote) | Out-Null
  Invoke-Git $workspace @('remote', 'add', 'origin', $bareRemote) | Out-Null
  Invoke-Git $workspace @(
    'push', '--porcelain', '--no-follow-tags',
    'origin', 'refs/heads/main:refs/heads/main'
  ) | Out-Null
  $initialHead = Invoke-Git $workspace @('rev-parse', '--verify', 'HEAD')
  $remoteHead = Invoke-Git $bareRemote @('rev-parse', '--verify', 'refs/heads/main')
  if ($initialHead -ne $remoteHead) { throw 'The fixture baseline did not reach the local bare remote.' }

  $template = Get-Content -LiteralPath (Join-Path $i5Root 'input-template.json') -Raw |
    ConvertFrom-Json -AsHashtable
  foreach ($issue in $template.issues) { $issue.fixture.operator_workspace_id = $label }
  $template.expected_initial_head = $initialHead.ToLowerInvariant()
  $template.expected_remote_head = $remoteHead.ToLowerInvariant()
  $testHashes = [ordered]@{
    'tests/test_lower_bound.py' = Get-FileSha256 (Join-Path $workspace 'tests/test_lower_bound.py')
    'tests/test_upper_bound.py' = Get-FileSha256 (Join-Path $workspace 'tests/test_upper_bound.py')
  }
  $plan = [ordered]@{
    plan_version = 1
    repo_root = $repoRoot
    feature_branch = (git -C $repoRoot branch --show-current).Trim()
    allowed_root = $allowed
    fixture_label = $label
    fixture_path = $workspace
    bare_remote_path = $bareRemote
    expected_branch_ref = 'refs/heads/main'
    initial_head = $initialHead.ToLowerInvariant()
    expected_remote_head = $remoteHead.ToLowerInvariant()
    test_hashes = $testHashes
    baseline_tests = @($baselineA, $baselineB)
    input = $template
    api_base = 'http://127.0.0.1:18001'
    state_root = Join-Path $env:LOCALAPPDATA 'CodexBridge/workflows'
    mutation_request_ids = [ordered]@{
      child_definition = [guid]::NewGuid().ToString()
      root_definition = [guid]::NewGuid().ToString()
      client_request = [guid]::NewGuid().ToString()
    }
    journal_path = Join-Path $tempBase 'request-journal.json'
    evidence_path = Join-Path $tempBase 'operational-observation.json'
    temp_root = $tempBase
    created_at_utc = (Get-Date).ToUniversalTime().ToString('o')
  }
  if (-not $PlanPath) { $PlanPath = Join-Path $tempBase 'run-plan.json' }
  if (Test-Path -LiteralPath $PlanPath) { throw 'Plan path already exists; nothing was overwritten.' }
  if (-not (Test-Path -LiteralPath (Split-Path -Parent $PlanPath) -PathType Container)) {
    throw 'Plan parent directory does not exist.'
  }
  Write-JsonFile -Path $PlanPath -Value $plan -CreateNew
  Write-Output ([pscustomobject]@{
    fixture_path = $workspace
    local_bare_remote = $bareRemote
    branch_ref = 'refs/heads/main'
    initial_head = $initialHead
    remote_head = $remoteHead
    baseline_issue_a = 'exit 1; exactly one expected failure'
    baseline_issue_b = 'exit 1; exactly one expected failure'
    test_hashes = $testHashes
    plan_path = $PlanPath
  } | ConvertTo-Json -Depth 8)
  return
}

$plan = Read-Plan
$script:plan = $plan
$script:journalPath = $plan.journal_path
$script:origin = $plan.api_base

if ($Action -eq 'Validate') {
  Assert-FixtureState $plan
  foreach ($name in @('root.yaml', 'child.yaml')) {
    if ((Get-Item -LiteralPath (Join-Path $i4Root $name)).Length -gt 65536) {
      throw "I4 source exceeds the current 64 KiB limit: $name"
    }
  }
  if (@($plan.input.issues).Count -ne 2 -or $plan.input.max_attempts -ne 2) {
    throw 'The I5 input plan no longer matches the two-Issue acceptance scope.'
  }
  Write-Output "Validated fixture identity, both unchanged test hashes, and I4 source size. Initial HEAD: $($plan.initial_head)"
  return
}

if ($Action -eq 'Submit') {
  if (-not $ReviewedFeatureSha) { throw '-ReviewedFeatureSha must be the ChatGPT-reviewed feature commit.' }
  $head = (git -C $repoRoot rev-parse HEAD).Trim()
  $branch = (git -C $repoRoot branch --show-current).Trim()
  if ($head -ne $ReviewedFeatureSha -or $branch -ne $plan.feature_branch) {
    throw 'The checkout does not match the reviewed feature SHA and preparation branch.'
  }
  Assert-FixtureState $plan
  if (Test-Path -LiteralPath $script:journalPath) {
    throw 'This run plan already has a submission journal. Use Observe; never resubmit.'
  }

  $childSource = Get-Content -LiteralPath (Join-Path $i4Root 'child.yaml') -Raw
  $rootTemplate = Get-Content -LiteralPath (Join-Path $i4Root 'root.yaml') -Raw
  if (($rootTemplate.Split('__D7_CHILD_DEFINITION_ID__').Length - 1) -ne 1) {
    throw 'The I4 root must contain its child revision placeholder exactly once.'
  }
  if ([Text.Encoding]::UTF8.GetByteCount($childSource) -gt 65536 -or
      [Text.Encoding]::UTF8.GetByteCount($rootTemplate) -gt 65536) {
    throw 'An I4 source exceeds the current 64 KiB source limit.'
  }

  $headers = Get-AuthHeaders
  $journal = @{
    version = 1
    phase = 'ready'
    client_request_id = $plan.mutation_request_ids.client_request
    child_mutation_request_id = $plan.mutation_request_ids.child_definition
    root_mutation_request_id = $plan.mutation_request_ids.root_definition
    fixture_path = $plan.fixture_path
    initial_head = $plan.initial_head
    updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
  }
  try {
    Write-JsonFile -Path $script:journalPath -Value $journal -CreateNew
    $journal.phase = 'child_definition_post_sent'
    Save-Journal $journal
    $childBody = @{
      mutation_request_id = $journal.child_mutation_request_id
      source_yaml = $childSource
      max_live_codex_jobs = 1
      contract = Get-Content -LiteralPath (Join-Path $i4Root 'child-contract.json') -Raw |
        ConvertFrom-Json -AsHashtable
    }
    $childResponse = Invoke-Control -Method POST -Path '/ui-api/control/workflow-definitions' -Headers $headers -Body $childBody
    if ($childResponse.StatusCode -ne 201 -or
        $childResponse.Body.definition_id -isnot [string] -or -not $childResponse.Body.definition_id -or
        $childResponse.Body.revision -ne 1 -or
        $childResponse.Body.source_sha256 -isnot [string]) {
      throw "Child definition POST returned HTTP $($childResponse.StatusCode); reconcile read-only and do not resend."
    }
    $journal.child_definition_id = [string]$childResponse.Body.definition_id
    $journal.child_revision = [int]$childResponse.Body.revision
    $journal.child_source_sha256 = [string]$childResponse.Body.source_sha256
    if ($journal.child_revision -ne 1 -or $journal.child_source_sha256 -ne (Get-TextSha256 $childSource)) {
      throw 'The saved child revision/source identity did not match the prepared source.'
    }
    $journal.phase = 'child_definition_saved'
    $journal.updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    Save-Journal $journal

    $rootSource = $rootTemplate.Replace('__D7_CHILD_DEFINITION_ID__', $journal.child_definition_id)
    if ([Text.Encoding]::UTF8.GetByteCount($rootSource) -gt 65536) {
      throw 'Pinned root source exceeds the current 64 KiB source limit; run start was not sent.'
    }
    $rootSourceSha = Get-TextSha256 $rootSource
    $journal.phase = 'root_definition_post_sent'
    $journal.updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    Save-Journal $journal
    $rootBody = @{
      mutation_request_id = $journal.root_mutation_request_id
      source_yaml = $rootSource
      max_live_codex_jobs = 1
      contract = Get-Content -LiteralPath (Join-Path $i4Root 'root-contract.json') -Raw |
        ConvertFrom-Json -AsHashtable
    }
    $rootResponse = Invoke-Control -Method POST -Path '/ui-api/control/workflow-definitions' -Headers $headers -Body $rootBody
    if ($rootResponse.StatusCode -ne 201 -or
        $rootResponse.Body.definition_id -isnot [string] -or -not $rootResponse.Body.definition_id -or
        $rootResponse.Body.revision -ne 1 -or
        $rootResponse.Body.source_sha256 -isnot [string]) {
      throw "Root definition POST returned HTTP $($rootResponse.StatusCode); reconcile read-only and do not resend."
    }
    $journal.root_definition_id = [string]$rootResponse.Body.definition_id
    $journal.root_revision = [int]$rootResponse.Body.revision
    $journal.root_source_sha256 = [string]$rootResponse.Body.source_sha256
    if ($journal.root_revision -ne 1 -or $journal.root_source_sha256 -ne $rootSourceSha) {
      throw 'The saved root revision/source identity did not match the prepared source.'
    }
    $journal.phase = 'root_definition_saved'
    $journal.updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    Save-Journal $journal

    $childRevisionPath = "/ui-api/control/workflow-definitions/$($journal.child_definition_id)/revisions/1"
    $rootRevisionPath = "/ui-api/control/workflow-definitions/$($journal.root_definition_id)/revisions/1"
    $childRevisionResponse = Invoke-Control -Method GET -Path $childRevisionPath -Headers $headers -Body $null
    $rootRevisionResponse = Invoke-Control -Method GET -Path $rootRevisionPath -Headers $headers -Body $null
    foreach ($saved in @(
      @{ response = $childRevisionResponse; id = $journal.child_definition_id; source = $childSource; sha = $journal.child_source_sha256 },
      @{ response = $rootRevisionResponse; id = $journal.root_definition_id; source = $rootSource; sha = $journal.root_source_sha256 }
    )) {
      $body = $saved.response.Body
      if ($saved.response.StatusCode -ne 200 -or
          $body.definition_id -isnot [string] -or
          $body.definition_id -ne $saved.id -or $body.revision -ne 1 -or
          $body.source_sha256 -isnot [string] -or $body.source_sha256 -ne $saved.sha -or
          $body.source_yaml -isnot [string] -or $body.source_yaml -cne $saved.source) {
        throw 'Saved definition revision identity/source did not match the posted source; run start was not sent.'
      }
    }

    $graphPath = "/ui-api/control/workflow-definitions/$($journal.root_definition_id)/graph?revision=1"
    $graphResponse = Invoke-Control -Method GET -Path $graphPath -Headers $headers -Body $null
    if ($graphResponse.StatusCode -ne 200 -or
        $graphResponse.Body.definition_id -ne $journal.root_definition_id -or
        $graphResponse.Body.revision -ne 1 -or
        $null -eq $graphResponse.Body.graph -or
        $null -eq $graphResponse.Body.graph.nodes) {
      throw 'Workflow task graph read returned an invalid response; run start was not sent.'
    }
    $childCallNodes = @($graphResponse.Body.graph.nodes | Where-Object {
      $_.operation -eq 'call' -and
      $_.attributes.call -eq 'codexbridge-workflow' -and
      $_.attributes.with.definition_id -eq $journal.child_definition_id -and
      $_.attributes.with.revision -eq 1
    })
    if ($childCallNodes.Count -ne 1) {
      throw 'The saved root task graph did not contain exactly one call to the pinned child revision; run start was not sent.'
    }
    $journal.pinned_child_call_node_id = [string]$childCallNodes[0].node_id
    $journal.revisions_verified = $true
    $journal.task_graph_verified = $true
    $journal.phase = 'graph_verified'
    $journal.updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    Save-Journal $journal

    $startBody = @{
      client_request_id = $journal.client_request_id
      revision = 1
      workspace_root = $plan.fixture_path
      input = $plan.input
    }
    $journal.phase = 'start_post_sent'
    $journal.updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    Save-Journal $journal
    $startPath = "/ui-api/control/workflow-definitions/$($journal.root_definition_id)/runs"
    $runResponse = Invoke-Control -Method POST -Path $startPath -Headers $headers -Body $startBody
    if ($runResponse.StatusCode -ne 202) {
      throw "Workflow start returned HTTP $($runResponse.StatusCode); use Observe and never resend."
    }
    if ($runResponse.Body.workflow_id -is [string] -and $runResponse.Body.workflow_id) {
      $journal.workflow_id = [string]$runResponse.Body.workflow_id
    }
    if ($runResponse.Body.run_id -is [string] -and $runResponse.Body.run_id) {
      $journal.run_id = [string]$runResponse.Body.run_id
    }
    if ($runResponse.Body.status -is [string]) {
      $journal.start_status = [string]$runResponse.Body.status
    }
    $journal.start_worker_state = [string]$runResponse.Body.worker_state
    $journal.start_terminal = $runResponse.Body.terminal
    $startResponseValid = (
      $journal.workflow_id -and $journal.run_id -and $journal.start_status -and
      $runResponse.Body.definition_id -eq $journal.root_definition_id -and
      $runResponse.Body.revision -eq 1 -and
      $runResponse.Body.worker_state -is [string] -and
      $runResponse.Body.terminal -is [bool] -and
      ($runResponse.Body.created_at -is [string] -or
        $runResponse.Body.created_at -is [datetime] -or
        $runResponse.Body.created_at -is [datetimeoffset]) -and
      ($runResponse.Body.updated_at -is [string] -or
        $runResponse.Body.updated_at -is [datetime] -or
        $runResponse.Body.updated_at -is [datetimeoffset])
    )
    $journal.phase = if ($startResponseValid) { 'started' } else { 'start_response_incomplete' }
    $journal.updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    Save-Journal $journal
    if (-not $startResponseValid) {
      throw 'Workflow start response fields were incomplete or invalid; use Observe and never resend.'
    }
    Write-Output ([pscustomobject]@{
      child_definition_id = $journal.child_definition_id
      child_revision = $journal.child_revision
      root_definition_id = $journal.root_definition_id
      root_revision = $journal.root_revision
      pinned_child_call_node_id = $journal.pinned_child_call_node_id
      definition_revisions_verified = $journal.revisions_verified
      task_graph_verified = $journal.task_graph_verified
      client_request_id = $journal.client_request_id
      run_id = $journal.run_id
      workflow_id = $journal.workflow_id
      status = $journal.start_status
      worker_state = $journal.start_worker_state
      terminal = $journal.start_terminal
      journal_path = $script:journalPath
    } | ConvertTo-Json -Depth 5)
  } finally { $headers.Clear() }
  return
}

if ($Action -eq 'Observe') {
  if (-not $ReviewedFeatureSha) { throw '-ReviewedFeatureSha must be the ChatGPT-reviewed feature commit.' }
  $head = (git -C $repoRoot rev-parse HEAD).Trim()
  $branch = (git -C $repoRoot branch --show-current).Trim()
  if ($head -ne $ReviewedFeatureSha -or $branch -ne $plan.feature_branch) {
    throw 'The checkout does not match the reviewed feature SHA and preparation branch.'
  }
  if (-not (Test-Path -LiteralPath $script:journalPath -PathType Leaf)) {
    throw 'No submission journal exists; this helper will not create or resend requests.'
  }
  $journal = Get-Content -LiteralPath $script:journalPath -Raw | ConvertFrom-Json -AsHashtable
  $headers = Get-AuthHeaders
  try {
    $identity = Get-RequestLedgerIdentity $plan.state_root $journal.client_request_id
    if ($identity.found) {
      if ($identity.client_request_id -ne $journal.client_request_id) {
        throw 'Read-only request identity did not match the pre-recorded client request ID.'
      }
      if ($journal.workflow_id -and $journal.workflow_id -ne $identity.workflow_id) {
        throw 'Read-only request identity resolved to a different workflow ID.'
      }
      if ($journal.run_id -and $journal.run_id -ne $identity.run_id) {
        throw 'Read-only request identity resolved to a different run ID.'
      }
      if (-not $journal.workflow_id) { $journal.workflow_id = [string]$identity.workflow_id }
      if (-not $journal.run_id) { $journal.run_id = [string]$identity.run_id }
      $journal.raw_request_state = [string]$identity.state
      if ($journal.phase -eq 'start_post_sent') { $journal.phase = 'identity_reconciled_read_only' }
      $journal.updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
      Save-Journal $journal
    } elseif (-not $journal.workflow_id) {
      if ($journal.phase -ne 'start_post_sent') {
        Write-Output "No saved-run POST was sent (journal phase: $($journal.phase)); no retry was attempted."
        return
      }
      Write-Output "Request identity is not yet readable ($($identity.reason)); do not resend the POST."
      return
    } else {
      $journal.raw_request_state = [string]$identity.reason
    }

    $detailPath = "/ui-api/control/workflows/$($journal.workflow_id)"
    $resultPath = "/ui-api/control/workflows/$($journal.workflow_id)/result"
    $agentPath = "/ui-api/control/workflows/$($journal.workflow_id)/agent-invocations?limit=50"
    $detailResponse = Invoke-Control -Method GET -Path $detailPath -Headers $headers -Body $null
    $resultResponse = Invoke-Control -Method GET -Path $resultPath -Headers $headers -Body $null
    $listResponse = Invoke-Control -Method GET -Path '/ui-api/control/workflows?limit=50' -Headers $headers -Body $null
    $agentResponse = Invoke-Control -Method GET -Path $agentPath -Headers $headers -Body $null
    $detail = $detailResponse.Body
    $business = $resultResponse.Body
    $listEntry = @($listResponse.Body.workflows) |
      Where-Object { $_.workflow_id -eq $journal.workflow_id } | Select-Object -First 1
    $agentItems = @($agentResponse.Body.invocations)
    $agentSummary = @($agentItems | Group-Object -Property operation, status | ForEach-Object {
      [ordered]@{
        operation = [string]$_.Group[0].operation
        status = [string]$_.Group[0].status
        count = $_.Count
      }
    })
    $issueSummaries = @($business.results | ForEach-Object {
      [ordered]@{
        issue_id = $_.issue_id
        attempt_count = $_.attempt_count
        business_status = $_.business_status
        termination = $_.termination
        previous_head = $_.previous_head
        commit_sha = $_.commit_sha
        candidate_oid = $_.candidate_oid
        commit_status = $_.commit_status
        stage_status = $_.stage_status
        git_error = $_.git_error
      }
    })
    $observation = [ordered]@{
      observed_at_utc = (Get-Date).ToUniversalTime().ToString('o')
      workflow_id = $journal.workflow_id
      run_id = $detail.run_id
      detail_http = $detailResponse.StatusCode
      workflow_status = $detail.status
      worker_state = $detail.worker_state
      terminal = $detail.terminal
      detail_identity_valid = (
        $detailResponse.StatusCode -eq 200 -and
        $detail.workflow_id -eq $journal.workflow_id -and
        $detail.run_id -eq $journal.run_id -and
        $detail.status -is [string] -and
        $detail.worker_state -is [string] -and
        $detail.terminal -is [bool]
      )
      result_http = $resultResponse.StatusCode
      result_shape_valid = (
        $resultResponse.StatusCode -eq 200 -and
        $business.business_status -is [string] -and
        $business.results -is [array]
      )
      business_status = $business.business_status
      termination = $business.termination
      received_issue_count = $business.received_issue_count
      started_issue_count = $business.started_issue_count
      accepted_count = $business.accepted_count
      rejected_count = $business.rejected_count
      unknown_count = $business.unknown_count
      not_started_count = $business.not_started_count
      push = $business.push
      issues = $issueSummaries
      list_http = $listResponse.StatusCode
      list_identity_found = ($null -ne $listEntry)
      list_workflow_id = $listEntry.workflow_id
      list_shape_valid = ($listResponse.StatusCode -eq 200 -and $listResponse.Body.workflows -is [array])
      agent_invocations_http = $agentResponse.StatusCode
      agent_invocation_shape_valid = ($agentResponse.StatusCode -eq 200 -and $agentResponse.Body.invocations -is [array])
      agent_invocation_count = $agentItems.Count
      agent_invocation_operation_status_counts = $agentSummary
      agent_invocation_reader_scope = 'root-and-pinned-child-tree'
      raw_request_state = $journal.raw_request_state
      root_definition_id = $journal.root_definition_id
      child_definition_id = $journal.child_definition_id
    }
    Write-JsonFile -Path $plan.evidence_path -Value $observation
    Write-Output ($observation | ConvertTo-Json -Depth 8)
  } finally { $headers.Clear() }
}
