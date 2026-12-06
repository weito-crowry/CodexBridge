[CmdletBinding(PositionalBinding = $false)]
param(
    [ValidateSet('2', '4', '8')]
    [string]$Workers,

    [string[]]$PytestArgs = @()
)

$ErrorActionPreference = 'Stop'

if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    [Console]::Error.WriteLine('This test wrapper runs on Windows only.')
    exit 2
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -eq $uv) {
    [Console]::Error.WriteLine('uv was not found on PATH.')
    exit 127
}

$reservedOptions = @(
    '--basetemp',
    '--numprocesses',
    '--dist',
    '-n'
)
$conflictingArgs = @()
foreach ($argument in $PytestArgs) {
    if ($argument.StartsWith('-n', [StringComparison]::Ordinal) -and $argument.Length -gt 2) {
        $conflictingArgs += $argument
        continue
    }
    foreach ($reservedOption in $reservedOptions) {
        if (
            $argument -eq $reservedOption -or
            $argument.StartsWith("$reservedOption=", [StringComparison]::Ordinal)
        ) {
            $conflictingArgs += $argument
            break
        }
    }
}
if ($conflictingArgs.Count -gt 0) {
    [Console]::Error.WriteLine('This wrapper owns --basetemp, -n/--numprocesses, and --dist. Use -Workers 2, 4, or 8 to select xdist.')
    exit 2
}

$tempRoot = [IO.Path]::GetTempPath()
if ([string]::IsNullOrWhiteSpace($tempRoot) -or -not (Test-Path -LiteralPath $tempRoot -PathType Container)) {
    [Console]::Error.WriteLine("The OS temp directory is unavailable: $tempRoot")
    exit 1
}

$baseTemp = $null
for ($attempt = 0; $attempt -lt 16; $attempt++) {
    $suffix = [Guid]::NewGuid().ToString('N').Substring(0, 8)
    $candidate = Join-Path $tempRoot "cb-$suffix"
    if (Test-Path -LiteralPath $candidate) {
        continue
    }

    try {
        New-Item -ItemType Directory -Path $candidate -ErrorAction Stop | Out-Null
        $baseTemp = $candidate
        break
    }
    catch {
        if (Test-Path -LiteralPath $candidate) {
            continue
        }

        [Console]::Error.WriteLine("Could not create pytest basetemp: $($_.Exception.Message)")
        exit 1
    }
}

if ($null -eq $baseTemp) {
    [Console]::Error.WriteLine('Could not allocate a unique pytest basetemp after 16 attempts.')
    exit 1
}

$uvArgs = @(
    'run',
    '--locked',
    '--no-sync',
    '--no-default-groups',
    '--extra', 'dev',
    '--extra', 'console',
    '--extra', 'workflows',
    'pytest',
    '--basetemp', $baseTemp
)
if ($Workers) {
    $uvArgs += @('-n', $Workers, '--dist=loadfile')
}
$uvArgs += $PytestArgs

Write-Host "Pytest basetemp: $baseTemp ($($baseTemp.Length) characters)"
Write-Host 'Pytest basetemp is retained after the run.'
if ($Workers) {
    Write-Host "xdist workers: $Workers (--dist=loadfile)"
}
else {
    Write-Host 'xdist workers: 0 (pytest sequential default)'
}

$pytestExitCode = 1
Push-Location $repoRoot
try {
    & $uv.Path @uvArgs
    $pytestExitCode = $LASTEXITCODE
    if ($null -eq $pytestExitCode) {
        $pytestExitCode = 1
    }
}
catch {
    [Console]::Error.WriteLine("Pytest wrapper failed: $($_.Exception.Message)")
    $pytestExitCode = 1
}
finally {
    Pop-Location
    Write-Host "Retained pytest basetemp: $baseTemp"
}

Write-Host "pytest exit code: $pytestExitCode"
exit $pytestExitCode
