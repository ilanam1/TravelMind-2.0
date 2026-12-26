<#
.SYNOPSIS
    Stops ONLY the processes that scripts\start-demo.ps1 started (Stage 6.25).

.DESCRIPTION
    Reads data\diagnostics\demo-session.json (process ids and start times, no secrets). A process is stopped only when its id still
    belongs to the same process (start time matches) and its command line looks like the demo backend or frontend. A reused,
    owner-started frontend and every unrelated process are left alone. Local Supabase and all data (trips, conversations,
    itineraries, caches, ledgers) are preserved; Supabase is stopped only with -StopSupabase and only if the launcher started it.
    The API key lived only in the backend process environment and disappears with that process.
#>
param([switch] $StopSupabase)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$stateFile = Join-Path $repo 'data\diagnostics\demo-session.json'

if (!(Test-Path -LiteralPath $stateFile)) {
    Write-Host 'No demo session record found; nothing started by the launcher is known to be running. No process was touched.'
    exit 0
}
$state = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json

function Stop-Owned([string] $Label, $Entry, [string] $Pattern) {
    if ($null -eq $Entry -or $null -eq $Entry.pid) { Write-Host "  ${Label}: not owned by the launcher (left running)."; return }
    $process = Get-Process -Id ([int] $Entry.pid) -ErrorAction SilentlyContinue
    if ($null -eq $process) { Write-Host "  ${Label}: already stopped."; return }
    $same = $false
    try { $same = ($process.StartTime.ToUniversalTime().ToString('o') -eq $Entry.started) } catch { }
    $line = (Get-CimInstance Win32_Process -Filter "ProcessId=$([int] $Entry.pid)" -ErrorAction SilentlyContinue).CommandLine
    if (!$same -or !($line -match $Pattern)) {
        Write-Host "  ${Label}: process id $($Entry.pid) no longer matches the recorded demo process; it was NOT stopped." -ForegroundColor Yellow
        return
    }
    & taskkill.exe /T /F /PID ([int] $Entry.pid) | Out-Null
    Write-Host "  ${Label}: stopped (process tree of PID $($Entry.pid))."
}

Write-Host 'Stopping the TravelMind demo (launcher-owned processes only)...'
Stop-Owned 'backend' $state.backend 'uvicorn'
Stop-Owned 'frontend' $state.frontend 'npm|vite'

if ($StopSupabase) {
    if ($state.supabase_started_by_launcher) {
        $cli = Join-Path $repo 'node_modules\.bin\supabase.cmd'
        Push-Location -LiteralPath $repo
        try { & cmd.exe /d /c ".\node_modules\.bin\supabase.cmd stop --agent yes --log-level error" | Out-Null; Write-Host '  Supabase: stopped (database volumes are kept).' }
        finally { Pop-Location }
    } else { Write-Host '  Supabase: it was already running before the demo, so it was left running.' }
} else { Write-Host '  Supabase: left running (data is kept). Use -StopSupabase only if the launcher started it.' }

Write-Host 'Preserved: database, trips, conversations, itineraries, caches, usage ledgers. The API key is gone with the backend process.'
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (Test-Path -LiteralPath $python) {
    Push-Location -LiteralPath $repo
    try { & $python -X utf8 -m backend.demo_preflight --usage } finally { Pop-Location }
}
Remove-Item -LiteralPath $stateFile -ErrorAction SilentlyContinue
