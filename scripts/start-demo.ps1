<#
.SYNOPSIS
    One-command LOCAL demo of the whole TravelMind application (Stage 6.25).

.DESCRIPTION
    Verifies Docker, the local Supabase stack, the migration state, the Python and Node environments and the local data/RAG
    artifacts; shows the demo configuration and spending limits; asks for one explicit confirmation and ONE masked OpenAI key entry
    (only for a paid session); starts the backend and the React frontend; waits for both to be healthy and opens the browser.

    -Preflight : free dry run. Checks everything, starts nothing, prompts for nothing, sends no provider request.
    -NoLive    : starts the complete application with every paid capability OFF (no key prompt).

    The API key is read once through a masked prompt, handed ONLY to the backend child process through its private environment, and
    never written to a file, profile, registry, argument list, log or the frontend. Stop with scripts\stop-demo.ps1.
#>
param(
    [switch] $Preflight,
    [switch] $NoLive,
    [switch] $NoBrowser,
    [switch] $NoRag,
    [switch] $NoAttractions,
    # Assistant (chat + RAG query embeddings) cap for one UTC day / session, in USD (local application limit, not an account balance).
    [ValidateRange(0.05, 5.0)] [double] $AssistantUsd = 0.60,
    # Assistant spending cap across ALL demo days recorded in the local ledger.
    [ValidateRange(0.05, 50.0)] [double] $CampaignUsd = 1.20,
    # Paid attraction discovery and visitor intelligence: persistent daily and monthly caps in USD.
    [ValidateRange(0.05, 5.0)] [double] $AttractionDailyUsd = 0.40,
    [ValidateRange(0.05, 50.0)] [double] $AttractionMonthlyUsd = 0.80,
    [ValidateRange(1, 200)] [int] $Turns = 60,
    [string] $KnowledgeArtifactRoot = 'C:\TravelMindBuilds',
    [ValidateRange(1024, 65535)] [int] $BackendPort = 8000,
    [ValidateRange(1024, 65535)] [int] $FrontendPort = 5173
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$diagnostics = Join-Path $repo 'data\diagnostics'
$stateFile = Join-Path $diagnostics 'demo-session.json'
$confirmation = 'ENABLE TRAVELMIND DEMO SESSION'
$live = -not ($Preflight -or $NoLive)
$inv = [Globalization.CultureInfo]::InvariantCulture
$problems = New-Object System.Collections.Generic.List[string]

function Write-Step([string] $text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Write-Ok([string] $text) { Write-Host "  OK    $text" -ForegroundColor Green }
function Write-Bad([string] $text) { Write-Host "  FAIL  $text" -ForegroundColor Red; $script:problems.Add($text) }
function Write-Note([string] $text) { Write-Host "  note  $text" -ForegroundColor Yellow }

# Run a native program and capture its output without PowerShell turning stderr into errors. $environment is applied on top of this
# process's environment for the child only; secrets are never printed.
function Invoke-Native {
    param([string] $File, [string] $Arguments, [hashtable] $Environment = @{}, [int] $TimeoutSeconds = 120)
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $File
    $info.Arguments = $Arguments
    $info.WorkingDirectory = $repo
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($key in $Environment.Keys) {
        if ($null -eq $Environment[$key]) { [void] $info.EnvironmentVariables.Remove($key) } else { $info.EnvironmentVariables[$key] = [string] $Environment[$key] }
    }
    $process = [System.Diagnostics.Process]::Start($info)
    try {
        $out = $process.StandardOutput.ReadToEndAsync()
        $err = $process.StandardError.ReadToEndAsync()
        if (!$process.WaitForExit($TimeoutSeconds * 1000)) { try { $process.Kill() } catch { }; return @{ Code = -1; Out = 'timed out' } }
        return @{ Code = $process.ExitCode; Out = $out.GetAwaiter().GetResult() }
    } finally { $process.Dispose() }
}

function Test-Port([int] $Port) {
    $found = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $found) { return $null }
    $owner = Get-Process -Id $found.OwningProcess -ErrorAction SilentlyContinue
    return @{ Pid = $found.OwningProcess; Name = $(if ($owner) { $owner.ProcessName } else { 'unknown' }) }
}

function Test-Http([string] $Url, [int] $TimeoutSeconds = 3) {
    try { return (Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSeconds).StatusCode } catch { return 0 }
}

# ---- 1. Project root and tools ------------------------------------------------------------------------------------------
Write-Step 'Project and tools'
if ((Test-Path (Join-Path $repo 'backend\main.py')) -and (Test-Path (Join-Path $repo 'frontend_web\package.json'))) { Write-Ok "project root $repo" }
else { Write-Bad 'This script must live in the TravelMind project scripts folder.' }
if (Test-Path -LiteralPath $python -PathType Leaf) { Write-Ok 'Python virtual environment' } else { Write-Bad 'Missing .venv (create it with the project setup; this script installs nothing).' }
if (Test-Path (Join-Path $repo 'frontend_web\node_modules\.bin\vite.cmd')) { Write-Ok 'Frontend dependencies (node_modules)' }
else { Write-Bad 'Frontend dependencies are missing. Run: npm.cmd install --prefix frontend_web (not done automatically).' }
if (Test-Path (Join-Path $repo 'node_modules\.bin\supabase.cmd')) { Write-Ok 'Supabase CLI' } else { Write-Bad 'The repository Supabase CLI (node_modules) is missing.' }

# ---- 2. Docker and local Supabase ---------------------------------------------------------------------------------------
Write-Step 'Docker and local Supabase'
$docker = Invoke-Native -File (Join-Path ([Environment]::SystemDirectory) 'cmd.exe') -Arguments '/d /c docker info --format {{.ServerVersion}}' -TimeoutSeconds 30
if ($docker.Code -eq 0) { Write-Ok 'Docker Desktop is running' } else { Write-Bad 'Docker Desktop is not available. Start Docker Desktop and run this script again.' }
$stack = $null
$supabaseStarted = $false
$startLocal = Join-Path $PSScriptRoot 'start-local.ps1'
if ($docker.Code -eq 0 -and $problems.Count -eq 0) {
    $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $probe = Invoke-Native -File $psExe -Arguments "-NoProfile -ExecutionPolicy Bypass -File `"$startLocal`" -Component Supabase" -TimeoutSeconds 90
    if ($probe.Code -ne 0) {
        if ($Preflight) { Write-Bad 'The local Supabase stack is not running (a normal start will start it; preflight never does).' }
        else {
            Write-Note 'Starting the local Supabase stack (existing data is kept; nothing is reset).'
            $started = Invoke-Native -File $psExe -Arguments "-NoProfile -ExecutionPolicy Bypass -File `"$startLocal`" -Component Supabase -StartStack" -TimeoutSeconds 600
            if ($started.Code -eq 0) { $supabaseStarted = $true } else { Write-Bad 'The local Supabase stack could not be started.' }
        }
    }
    if ($problems.Count -eq 0) {
        $status = Invoke-Native -File (Join-Path ([Environment]::SystemDirectory) 'cmd.exe') -Arguments '/d /c .\node_modules\.bin\supabase.cmd status --output-format json --agent yes --log-level error' -TimeoutSeconds 60
        try { $stack = ConvertFrom-Json -InputObject $status.Out } catch { $stack = $null }
        if ($stack -and $stack.API_URL -and $stack.PUBLISHABLE_KEY -and $stack.SECRET_KEY) { Write-Ok 'Local Supabase gateway and keys are available' }
        else { Write-Bad 'The local Supabase configuration could not be read.' }
    }
    if ($stack) {
        $names = Invoke-Native -File (Join-Path ([Environment]::SystemDirectory) 'cmd.exe') -Arguments '/d /c docker ps --filter name=supabase_db_ --format {{.Names}}' -TimeoutSeconds 30
        $container = ($names.Out -split "`r?`n" | Where-Object { $_ } | Select-Object -First 1)
        $latest = (Get-ChildItem (Join-Path $repo 'supabase\migrations') -Filter '*.sql' | Sort-Object Name | Select-Object -Last 1).Name.Split('_')[0]
        if ($container) {
            $applied = Invoke-Native -File (Join-Path ([Environment]::SystemDirectory) 'cmd.exe') -Arguments "/d /c docker exec $container psql -U postgres -d postgres -At -c ""select version from supabase_migrations.schema_migrations order by version desc limit 1""" -TimeoutSeconds 30
            $head = $applied.Out.Trim()
            if ($head -eq $latest) { Write-Ok "database migration state $head (matches the repository; none is applied by this script)" }
            else { Write-Bad "database migration head '$head' differs from the repository head '$latest'. Nothing was changed; ask for a reviewed migration step." }
        } else { Write-Bad 'The local database container was not found.' }
    }
}

# ---- 3. Demo configuration (child environment only) ----------------------------------------------------------------------
$childEnv = @{
    'TRAVELMIND_DEMO_FULL'      = '1'
    'TRAVELMIND_DEMO_BACKEND_PORT' = [string] $BackendPort
    'TRAVELMIND_TRACE_DIR'      = $diagnostics
    'TRAVELMIND_AGENT_DEMO_TURNS' = [string] $Turns
    'TRAVELMIND_AGENT_MAX_USD'  = $AssistantUsd.ToString($inv)
    'TRAVELMIND_DEMO_CAMPAIGN_USD' = $CampaignUsd.ToString($inv)
    'TRAVELMIND_INTELLIGENCE_DAILY_USD'   = $AttractionDailyUsd.ToString($inv)
    'TRAVELMIND_INTELLIGENCE_MONTHLY_USD' = $AttractionMonthlyUsd.ToString($inv)
    'OPENAI_API_KEY' = $null
    'TRAVELMIND_AGENT_ALLOW_LIVE' = $null
    'TRAVELMIND_DISCOVERY_ALLOW_LIVE' = $null
    'TRAVELMIND_INTELLIGENCE_ALLOW_LIVE' = $null
    'TRAVELMIND_INTELLIGENCE_PROFILE' = $null
    'TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED' = $null
    'TRAVELMIND_KNOWLEDGE_ENABLED' = $null
    'TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT' = $null
    'TRAVELMIND_KNOWLEDGE_STRATEGY' = $null
}
if ($stack) {
    $childEnv['TRAVELMIND_SUPABASE_URL'] = $stack.API_URL
    $childEnv['TRAVELMIND_SUPABASE_PUBLISHABLE_KEY'] = $stack.PUBLISHABLE_KEY
    $childEnv['TRAVELMIND_SUPABASE_SECRET_KEY'] = $stack.SECRET_KEY
}
$ragOn = -not $NoRag
if ($ragOn) {
    $childEnv['TRAVELMIND_KNOWLEDGE_ENABLED'] = '1'
    $childEnv['TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT'] = $KnowledgeArtifactRoot
    $childEnv['TRAVELMIND_KNOWLEDGE_STRATEGY'] = 'dense'
}
$attractionsOn = $live -or ($Preflight -and -not $NoLive)
$attractionsOn = $attractionsOn -and -not $NoAttractions
if ($attractionsOn) {
    $childEnv['TRAVELMIND_DISCOVERY_ALLOW_LIVE'] = '1'
    $childEnv['TRAVELMIND_INTELLIGENCE_ALLOW_LIVE'] = '1'
    $childEnv['TRAVELMIND_INTELLIGENCE_PROFILE'] = 'demo'
    $childEnv['TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED'] = '1'
}
$contact = [Environment]::GetEnvironmentVariable('TRAVELMIND_WIKIMEDIA_CONTACT', 'User')
if ($contact) { $childEnv['TRAVELMIND_WIKIMEDIA_CONTACT'] = $contact }

# ---- 4. Local files, RAG artifacts and limits (free Python preflight) -----------------------------------------------------
Write-Step 'Local data, RAG artifacts and spending limits'
if (Test-Path -LiteralPath $python -PathType Leaf) {
    $check = Invoke-Native -File $python -Arguments '-X utf8 -m backend.demo_preflight' -Environment $childEnv -TimeoutSeconds 120
    foreach ($line in ($check.Out -split "`r?`n" | Where-Object { $_ })) {
        if ($line.StartsWith('OK')) { Write-Ok $line.Substring(6) }
        elseif ($line.StartsWith('WARN')) { Write-Note $line.Substring(6) }
        elseif ($line.StartsWith('FAIL')) { Write-Bad $line.Substring(6) }
        else { Write-Host "  $line" }
    }
    if ($check.Code -ne 0 -and $problems.Count -eq 0) { Write-Bad 'The configuration preflight failed.' }
}

# ---- 5. Ports ------------------------------------------------------------------------------------------------------------
Write-Step 'Ports'
$backendBusy = Test-Port $BackendPort
$frontendBusy = Test-Port $FrontendPort
$reuseFrontend = $false
if ($backendBusy) {
    Write-Bad "Port $BackendPort is already used by '$($backendBusy.Name)' (PID $($backendBusy.Pid)). It is not touched. If it is an earlier demo run scripts\stop-demo.ps1; otherwise stop that program yourself."
} else { Write-Ok "backend port $BackendPort is free" }
if ($frontendBusy) {
    if ((Test-Http "http://127.0.0.1:$FrontendPort/@vite/client") -eq 200) {
        $reuseFrontend = $true
        Write-Note "A Vite dev server already runs on port $FrontendPort (PID $($frontendBusy.Pid)); it will be REUSED and is not owned by this launcher. It must have been started for this repository."
        if ($BackendPort -ne 8000) { Write-Bad "A reused frontend proxies to backend port 8000 unless it was started by this launcher; use -BackendPort 8000 or stop that frontend yourself." }
    } else { Write-Bad "Port $FrontendPort is used by '$($frontendBusy.Name)' (PID $($frontendBusy.Pid)), which does not look like the TravelMind frontend. It is not touched." }
} else { Write-Ok "frontend port $FrontendPort is free" }
if (Test-Path $stateFile) { Write-Note 'A previous demo session record exists; run scripts\stop-demo.ps1 first if that session is still running.' }

# ---- 6. Summary ----------------------------------------------------------------------------------------------------------
Write-Step 'Demo configuration'
$mode = if ($Preflight) { 'PREFLIGHT (nothing is started, nothing is paid)' } elseif ($NoLive) { 'FREE ONLY (no paid capability, no API key)' } else { 'LIVE DEMO (paid capabilities enabled within the limits below)' }
Write-Host "  Mode:                         $mode"
Write-Host ("  Assistant + RAG embeddings:   up to USD {0:N2} per day/session (campaign cap USD {1:N2}), up to {2} turns" -f $AssistantUsd, $CampaignUsd, $Turns)
Write-Host ("  Attraction discovery/intel:   up to USD {0:N2} per UTC day, USD {1:N2} per month ({2})" -f $AttractionDailyUsd, $AttractionMonthlyUsd, $(if ($attractionsOn) { 'enabled' } else { 'off' }))
Write-Host ("  Combined session ceiling:     USD {0:N2}   (local application limits, not a verified OpenAI balance)" -f ($AssistantUsd + $AttractionDailyUsd))
Write-Host ("  Wikivoyage RAG (dense):       {0}" -f $(if ($ragOn) { "on, artifacts $KnowledgeArtifactRoot" } else { 'off' }))
Write-Host '  Page loads never start paid refreshes; free functions keep working after a budget is used up.'

if ($problems.Count -gt 0) {
    Write-Host "`nNot ready: $($problems.Count) problem(s) above. Nothing was started." -ForegroundColor Red
    exit 1
}
if ($Preflight) {
    Write-Host "`nPreflight passed. No process was started, no key was requested and no provider request was made." -ForegroundColor Green
    exit 0
}

# ---- 7. Confirmation and key (paid session only) -------------------------------------------------------------------------
$keyText = $null
try {
    if ($live) {
        Write-Host "`nThis session can spend real money up to the limits above."
        if ((Read-Host "Type $confirmation to continue") -cne $confirmation) { throw 'Demo activation cancelled. Nothing was started.' }
        $secret = Read-Host 'OpenAI API key (masked; used only by the backend of this session)' -AsSecureString
        if ($secret.Length -eq 0) { throw 'An API key is required for a live session (use -NoLive for a free session).' }
        $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
        try { $keyText = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer) }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer); $secret.Dispose() }
        $childEnv['TRAVELMIND_AGENT_ALLOW_LIVE'] = '1'
    }

    if (!(Test-Path $diagnostics)) { New-Item -ItemType Directory -Path $diagnostics | Out-Null }
    $cmd = Join-Path ([Environment]::SystemDirectory) 'cmd.exe'
    $backendLog = Join-Path $diagnostics 'demo-backend.log'
    $frontendLog = Join-Path $diagnostics 'demo-frontend.log'

    function Start-Child([string] $Arguments, [hashtable] $Environment) {
        $info = New-Object System.Diagnostics.ProcessStartInfo
        $info.FileName = $cmd
        $info.Arguments = $Arguments
        $info.WorkingDirectory = $repo
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        foreach ($key in $Environment.Keys) {
            if ($null -eq $Environment[$key]) { [void] $info.EnvironmentVariables.Remove($key) } else { $info.EnvironmentVariables[$key] = [string] $Environment[$key] }
        }
        return [System.Diagnostics.Process]::Start($info)
    }

    # ---- 8. Backend (the only process that ever receives the key) -------------------------------------------------------
    Write-Step 'Starting the backend'
    $backendEnv = $childEnv.Clone()
    if ($live) { $backendEnv['OPENAI_API_KEY'] = $keyText }
    $backendArgs = "/d /c """"$python"" -X utf8 -m uvicorn backend.local_runtime:create_demo_app --factory --host 127.0.0.1 --port $BackendPort --workers 1 --no-access-log > ""$backendLog"" 2>&1"""
    $backend = Start-Child $backendArgs $backendEnv
    $backendEnv = $null
    $keyText = $null
    [GC]::Collect()
    $ready = $false
    for ($i = 0; $i -lt 90 -and !$backend.HasExited; $i++) {
        if ((Test-Http "http://127.0.0.1:$BackendPort/health") -eq 200) { $ready = $true; break }
        Start-Sleep -Seconds 1
    }
    if (!$ready) {
        try { & taskkill.exe /T /F /PID $backend.Id | Out-Null } catch { }
        throw "The backend did not become healthy. See $backendLog (it never contains the API key)."
    }
    Write-Ok "backend healthy on http://127.0.0.1:$BackendPort"

    # ---- 9. Frontend (no key, no server secrets) ---------------------------------------------------------------------------
    $frontend = $null
    if (!$reuseFrontend) {
        Write-Step 'Starting the frontend'
        $frontendEnv = @{ 'OPENAI_API_KEY' = $null; 'TRAVELMIND_SUPABASE_SECRET_KEY' = $null; 'TRAVELMIND_SUPABASE_PUBLISHABLE_KEY' = $null
                          'TRAVELMIND_SUPABASE_URL' = $null; 'TRAVELMIND_AGENT_ALLOW_LIVE' = $null
                          'TRAVELMIND_DEMO_BACKEND_PORT' = [string] $BackendPort; 'TRAVELMIND_DEMO_FRONTEND_PORT' = [string] $FrontendPort }
        $frontend = Start-Child "/d /c npm.cmd run dev --prefix frontend_web > ""$frontendLog"" 2>&1" $frontendEnv
        $up = $false
        for ($i = 0; $i -lt 60 -and !$frontend.HasExited; $i++) {
            if ((Test-Http "http://127.0.0.1:$FrontendPort/") -eq 200) { $up = $true; break }
            Start-Sleep -Seconds 1
        }
        if (!$up) {
            try { & taskkill.exe /T /F /PID $frontend.Id | Out-Null } catch { }
            try { & taskkill.exe /T /F /PID $backend.Id | Out-Null } catch { }
            $hint = if ((Test-Path $frontendLog) -and (Select-String -LiteralPath $frontendLog -Pattern 'another Vite dev process' -Quiet)) {
                ' Another Vite dev server for this project is already running (Vite allows one per project): use its port (default 5173) or stop it yourself.' } else { '' }
            throw "The frontend did not start. See $frontendLog.$hint The backend was stopped."
        }
    }
    if ((Test-Http "http://127.0.0.1:$FrontendPort/api/health") -eq 200) { Write-Ok "frontend ready on http://127.0.0.1:$FrontendPort (proxy to the backend works)" }
    else { Write-Note 'The frontend runs but its proxy could not reach the backend health endpoint; check the backend port.' }

    # ---- 10. Session record (process ids only; no secrets) -----------------------------------------------------------------
    $record = [ordered]@{
        started_utc = [DateTime]::UtcNow.ToString('o'); mode = $(if ($live) { 'live' } else { 'free' })
        backend = [ordered]@{ pid = $backend.Id; started = $backend.StartTime.ToUniversalTime().ToString('o'); port = $BackendPort }
        frontend = $(if ($frontend) { [ordered]@{ pid = $frontend.Id; started = $frontend.StartTime.ToUniversalTime().ToString('o'); port = $FrontendPort; owned = $true } }
                     else { [ordered]@{ pid = $null; port = $FrontendPort; owned = $false } })
        supabase_started_by_launcher = $supabaseStarted
        limits = [ordered]@{ assistant_usd = $AssistantUsd; campaign_usd = $CampaignUsd; turns = $Turns; attraction_daily_usd = $AttractionDailyUsd; attraction_monthly_usd = $AttractionMonthlyUsd }
    }
    ($record | ConvertTo-Json -Depth 5) | Set-Content -LiteralPath $stateFile -Encoding UTF8

    $url = "http://127.0.0.1:$FrontendPort/"
    Write-Host "`nTravelMind DEMO is running: $url" -ForegroundColor Green
    Write-Host "  Backend log:  $backendLog"
    Write-Host '  Stop:         powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\stop-demo.ps1'
    Write-Host '  Usage:        .\.venv\Scripts\python.exe -m backend.demo_preflight --usage'
    if (!$NoBrowser) { Start-Process $url }
} finally {
    $keyText = $null
    [Environment]::SetEnvironmentVariable('OPENAI_API_KEY', $null, 'Process')
}
