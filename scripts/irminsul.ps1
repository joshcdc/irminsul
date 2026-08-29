<#
.SYNOPSIS
    Irminsul launcher with a built-in health gate.
    Runs `doctor` before every command; refuses to launch (exit 1) if the
    store is not structurally sound or the venv is missing.

.DESCRIPTION
    Designed for agent-facing use (provenance: user launcher convention —
    dedicated .ps1 with built-in health checks). After the gate passes, all
    arguments are forwarded verbatim to `irminsul`; stdout/stderr pass through
    untouched so `--json` output stays parseable.

    Exit codes mirror irminsul: 0 ok / 1 user error / 2 infra error.
    This script itself exits 1 when the gate fails (health check), whatever
    the subcommand would have been.

.EXAMPLE
    ./irminsul.ps1 search "distributed training" --k 5 --json
    ./irminsul.ps1 doctor --json
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Args
)

$ErrorActionPreference = 'Stop'

# --- paths (ALL quoted — C:\Users\Joshua Chung has a space) -----------------
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$ModulePkg   = 'irminsul'

function Write-GateFail {
    param([string]$Message)
    Write-Error "irminsul launcher gate failed: $Message"
    exit 1
}

# --- gate 1: venv + interpreter present ------------------------------------
if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-GateFail "venv python not found at '$VenvPython' — run 'uv sync' / create .venv first"
}

# --- gate 2: doctor health check (structural integrity only) ---------------
# --json for parseability; we only look at exit code + ok field.
$env:IRMINSUL_NO_GATE = $null   # ensure no recursion guard is set by env
$doctorOut = & $VenvPython -m $ModulePkg doctor --json 2>$null
$doctorRc  = $LASTEXITCODE
if ($doctorRc -ne 0) {
    Write-GateFail "doctor exited $doctorRc (store not structurally sound) — run 'irminsul doctor' to inspect"
}
try {
    $docJson = $doctorOut | ConvertFrom-Json
} catch {
    Write-GateFail "doctor output was not valid JSON — cannot confirm health"
}
if (-not $docJson.ok) {
    # aggregate the failing checks into a metadata-only message
    $failing = @()
    $docJson.checks.PSObject.Properties | ForEach-Object {
        if ($_.Value -eq $false) { $failing += $_.Name }
        elseif ($_.Value -is [bool] -and -not $_.Value) { $failing += $_.Name }
    }
    Write-GateFail "store unhealthy (checks: $($failing -join ', '))"
}

# --- gate passed: forward ALL args verbatim --------------------------------
& $VenvPython -m $ModulePkg @Args
exit $LASTEXITCODE
