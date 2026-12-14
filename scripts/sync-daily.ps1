# Irminsul daily vault sync - scheduled task wrapper (ASCII-only for PS 5.1).
# Catches every vault writer (Hermes, Claude Code, hand edits in Obsidian):
#   import <vault> -> embed --stale (paced fallback on failure) -> doctor verify.
# Exits non-zero on any failure; logs to ~/.irminsul/sync.log.
# Scheduled via: schtasks /Create /SC DAILY /ST 20:30 /TN IrminsulDailySync /TR ...
# (20:30 = before IrminsulDailyBackup at 21:00, so the nightly snapshot is current.)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$venvPython = 'C:\Users\Joshua Chung\projects\irminsul\.venv\Scripts\python.exe'
$workdir    = 'C:\Users\Joshua Chung\projects\irminsul'   # cwd = repo so .env (VOYAGE_API_KEY) loads
$vault      = 'C:\Users\Joshua Chung\projects\brain'
$logFile    = 'C:\Users\Joshua Chung\.irminsul\sync.log'
$stamp      = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
$allowedErr = '^(admin|handoffs)/'   # disk-only zones, refused by namespace.allow by design

function Write-Log {
    param([string]$msg)
    Add-Content -Path $logFile -Value "[$stamp] $msg" -Encoding ascii
}

function Invoke-Irminsul {
    param([string[]]$cliArgs)
    # PS 5.1 + Stop turns any native stderr line into a terminating error; judge by exit code instead.
    $ErrorActionPreference = 'Continue'
    $out = (& $venvPython -m irminsul @cliArgs 2>&1 | Out-String)
    return @{ code = $LASTEXITCODE; out = $out }
}

function Fail {
    param([string]$msg, [int]$code = 2)
    Write-Log "FAIL: $msg"
    Pop-Location
    exit $code
}

Push-Location $workdir

# 1. import the whole vault (idempotent; unchanged files are skipped, embeddings kept)
$r = Invoke-Irminsul @('import', $vault, '--json')
if ($r.code -ne 0) { Fail "import exit=$($r.code)" $r.code }
try { $imp = $r.out | ConvertFrom-Json } catch { Fail 'import: no JSON in output' }
$bad = @($imp.errors | Where-Object { $_.file -notmatch $allowedErr })
Write-Log "import imported=$($imp.imported) unchanged=$($imp.unchanged) skipped=$($imp.skipped) errors=$(@($imp.errors).Count) unexpected=$($bad.Count)"
if ($bad.Count -gt 0) {
    foreach ($e in $bad) { Write-Log "  unexpected error: $($e.file)" }
    Fail "import: $($bad.Count) unexpected error(s)"
}

# 2. embed new/changed chunks; fall back to the paced driver on 429 or any failure
$r = Invoke-Irminsul @('embed', '--stale', '--json')
if ($r.code -ne 0) {
    Write-Log "embed exit=$($r.code); falling back to scripts/paced_embed.py"
    $ErrorActionPreference = 'Continue'
    $null = (& $venvPython 'scripts\paced_embed.py' 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) { Fail "paced_embed exit=$LASTEXITCODE" $LASTEXITCODE }
}

# 3. verify: doctor ok AND nothing left to embed or index (embed output alone is not proof)
$r = Invoke-Irminsul @('doctor', '--json')
try { $doc = $r.out | ConvertFrom-Json } catch { Fail 'doctor: no JSON in output' }
$c = $doc.checks
if (-not $doc.ok) { Fail 'doctor ok=false' }
if ($c.stale_embeds -ne 0 -or $c.stale_fts -ne 0) {
    Fail "doctor stale_embeds=$($c.stale_embeds) stale_fts=$($c.stale_fts)"
}

Pop-Location
Write-Log "OK: stale_embeds=0 stale_fts=0 dangling_links=$($c.dangling_links)"
Write-Output "OK: imported=$($imp.imported) unchanged=$($imp.unchanged)"
exit 0
