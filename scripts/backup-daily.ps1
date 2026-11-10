# Irminsul daily backup - scheduled task wrapper (ASCII-only for PS 5.1).
# Runs: irminsul backup --json, verifies a fresh snapshot landed, logs, exits non-zero on failure.
# Scheduled via: schtasks /Create /SC DAILY /ST 21:00 /TN IrminsulDailyBackup /TR ...

$ErrorActionPreference = 'Stop'

$venvPython = 'C:\Users\Joshua Chung\projects\irminsul\.venv\Scripts\python.exe'
$workdir    = 'C:\Users\Joshua Chung\projects\irminsul'
$backupDir  = 'C:\Users\Joshua Chung\.irminsul\backups'
$logFile    = 'C:\Users\Joshua Chung\.irminsul\backup.log'
$stamp      = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
$maxAgeMin  = 5   # snapshot must be this fresh (minutes) or the job failed

function Write-Log {
    param([string]$msg)
    Add-Content -Path $logFile -Value "[$stamp] $msg" -Encoding ascii
}

# 1. run the backup (workdir set so project .env/config resolve)
Push-Location $workdir
$out = (& $venvPython -m irminsul backup --json 2>&1 | Out-String)
$code = $LASTEXITCODE
Pop-Location

$trim = ($out -replace "`r`n", ' ' -replace '\s+', ' ').Trim()
Write-Log "backup exit=$code out=$trim"

if ($code -ne 0) {
    Write-Log "FAIL: backup returned $code"
    exit $code
}

# 2. parse the snapshot name from JSON and verify the file is real + fresh
try {
    $j = $out | ConvertFrom-Json
} catch {
    Write-Log "FAIL: no JSON in output"
    exit 2
}
if (-not $j.snapshot) {
    Write-Log "FAIL: snapshot field missing"
    exit 2
}
$snapPath = [string]$j.snapshot
if (-not (Test-Path $snapPath)) {
    Write-Log "FAIL: snapshot file not present at $snapPath"
    exit 2
}
$age = ((Get-Date) - (Get-Item $snapPath).LastWriteTime).TotalMinutes
if ($age -gt $maxAgeMin) {
    Write-Log "FAIL: snapshot stale ($([int]$age) min old)"
    exit 2
}

Write-Log "OK: snapshot $snapPath ($([math]::Round($j.size/1MB,2)) MB, kept=$($j.kept))"
Write-Output "OK: $snapPath"
exit 0
