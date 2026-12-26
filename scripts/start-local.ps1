param(
    [Parameter(Mandatory)]
    [ValidateSet('Supabase', 'Backend', 'Frontend')]
    [string] $Component,
    [switch] $StartStack,
    [switch] $LiveDemo,
    [switch] $LiveAttractions,
    [ValidateSet('Development', 'Demo')]
    [string] $IntelligenceProfile = 'Development',
    # Temporary assistant demo allowance for this process only (0 keeps the development defaults: 7 turns, USD 0.35).
    [ValidateRange(0, 40)] [int] $AgentDemoTurns = 0,
    [ValidateRange(0, 5)] [double] $AgentMaxUsd = 0,
    [switch] $Check,
    # Stage 6.23D opt-in: destination knowledge retrieval (archived Wikivoyage) for the assistant. Off unless -KnowledgeRag is given.
    # Retrieval itself is local and free; the query embedding is a paid request that is only possible together with -LiveDemo.
    [switch] $KnowledgeRag,
    [string] $KnowledgeArtifactRoot = '',
    [ValidateSet('dense', 'hybrid', 'lexical')] [string] $KnowledgeStrategy = 'dense'
)

$ErrorActionPreference = 'Stop'
if (($StartStack -and $Component -ne 'Supabase') -or (($LiveDemo -or $LiveAttractions) -and $Component -ne 'Backend')) {
    throw 'Use -StartStack only with Supabase and live options only with Backend.'
}
if ($IntelligenceProfile -eq 'Demo' -and !$LiveAttractions) { throw 'The Demo profile applies only with -LiveAttractions.' }
if (($AgentDemoTurns -or $AgentMaxUsd) -and !$LiveDemo) { throw 'AgentDemoTurns and AgentMaxUsd apply only with -LiveDemo.' }
if (($KnowledgeRag -or $KnowledgeArtifactRoot) -and $Component -ne 'Backend') { throw 'Knowledge options apply only to the Backend.' }
if ($KnowledgeArtifactRoot -and !$KnowledgeRag) { throw 'KnowledgeArtifactRoot applies only with -KnowledgeRag.' }
if ($KnowledgeRag -and (!$KnowledgeArtifactRoot -or !(Test-Path -LiteralPath $KnowledgeArtifactRoot -PathType Container))) {
    throw 'With -KnowledgeRag pass -KnowledgeArtifactRoot <directory that holds wikivoyage-chunks-cl100k-v1, wikivoyage-embeddings-cl100k-v1 and wikivoyage-pinned-v1>.'
}
if ($LiveDemo -and $Check) { throw 'Use the non-billable Backend -Check for preflight.' }

$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$cli = Join-Path $repo 'node_modules\.bin\supabase.cmd'
$supabaseNames = @('TRAVELMIND_SUPABASE_URL', 'TRAVELMIND_SUPABASE_PUBLISHABLE_KEY', 'TRAVELMIND_SUPABASE_SECRET_KEY')
$attractionFlags = @('TRAVELMIND_DISCOVERY_ALLOW_LIVE', 'TRAVELMIND_INTELLIGENCE_ALLOW_LIVE')
$profileNames = @('TRAVELMIND_INTELLIGENCE_PROFILE', 'TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED')
$temporaryNames = $supabaseNames + $attractionFlags + $profileNames + @('OPENAI_API_KEY', 'TRAVELMIND_AGENT_ALLOW_LIVE',
    'TRAVELMIND_AGENT_DEMO_TURNS', 'TRAVELMIND_AGENT_MAX_USD', 'TRAVELMIND_WIKIMEDIA_CONTACT', 'TRAVELMIND_BACKEND_URL',
    'TRAVELMIND_TRACE_DIR', 'TRAVELMIND_KNOWLEDGE_ENABLED', 'TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT', 'TRAVELMIND_KNOWLEDGE_STRATEGY')
$saved = @{}
foreach ($name in $temporaryNames) { $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }

function Invoke-LocalSupabase {
    param([ValidateSet('status', 'start')] [string] $Command)

    if (!(Test-Path -LiteralPath $cli -PathType Leaf)) { throw 'The installed repository Supabase CLI is required.' }
    # Read native streams directly so Windows PowerShell 5.1 cannot turn stderr into PowerShell errors.
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = Join-Path ([Environment]::SystemDirectory) 'cmd.exe'
    $info.WorkingDirectory = $repo
    $info.Arguments = if ($Command -eq 'status') {
        '/d /c .\node_modules\.bin\supabase.cmd status --output-format json --agent yes --log-level error'
    } else {
        '/d /c .\node_modules\.bin\supabase.cmd start --agent yes --log-level error'
    }
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [System.Text.Encoding]::UTF8

    $process = [System.Diagnostics.Process]::Start($info)
    try {
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $process.WaitForExit()
        $output = $stdout.GetAwaiter().GetResult()
        # The CLI can include credentials in its output, so use a safe diagnostic on failure.
        $null = $stderr.GetAwaiter().GetResult()
        if ($process.ExitCode -ne 0) {
            $hint = if ($Command -eq 'status') { 'Check that the existing local stack is running.' } else { 'Check Docker Desktop.' }
            throw "Local Supabase $Command failed (exit code $($process.ExitCode)). $hint"
        }
        if ($Command -eq 'status') { return $output }
    } finally {
        $process.Dispose()
    }
}

function Read-LocalStack {
    $raw = Invoke-LocalSupabase status
    try { return ConvertFrom-Json -InputObject $raw }
    catch { throw 'The local Supabase CLI returned unreadable configuration.' }
}

Push-Location -LiteralPath $repo
try {
    if ($Component -eq 'Supabase') {
        if ($StartStack) {
            Invoke-LocalSupabase start
        }
        $stack = Read-LocalStack
        if (!$stack.API_URL -or !$stack.PUBLISHABLE_KEY -or !$stack.SECRET_KEY) {
            throw 'The local Supabase gateway or required key fields are unavailable.'
        }
        Write-Host 'Local Supabase configuration is available.'
        return
    }

    if (!(Test-Path -LiteralPath $python -PathType Leaf)) { throw 'The existing repository Python environment is required.' }
    if ($Component -eq 'Frontend') {
        foreach ($name in $supabaseNames + @('OPENAI_API_KEY', 'TRAVELMIND_AGENT_ALLOW_LIVE')) {
            [Environment]::SetEnvironmentVariable($name, $null, 'Process')
        }
        $env:TRAVELMIND_BACKEND_URL = 'http://127.0.0.1:8000'
        if ($Check) { & $python -X utf8 -c 'import streamlit; import frontend.app' }
        else { & $python -X utf8 -m streamlit run frontend/app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true }
        if ($LASTEXITCODE -ne 0) { throw 'The local Streamlit command failed.' }
        return
    }

    $configured = @($supabaseNames | Where-Object { [Environment]::GetEnvironmentVariable($_, 'Process') })
    if ($configured.Count -eq 0) {
        $stack = Read-LocalStack
        $env:TRAVELMIND_SUPABASE_URL = $stack.API_URL
        $env:TRAVELMIND_SUPABASE_PUBLISHABLE_KEY = $stack.PUBLISHABLE_KEY
        $env:TRAVELMIND_SUPABASE_SECRET_KEY = $stack.SECRET_KEY
    } elseif ($configured.Count -ne $supabaseNames.Count) {
        throw 'Set all three local Supabase variables together, or unset all three to use the local CLI.'
    }
    [Environment]::SetEnvironmentVariable('OPENAI_API_KEY', $null, 'Process')
    [Environment]::SetEnvironmentVariable('TRAVELMIND_AGENT_ALLOW_LIVE', $null, 'Process')
    foreach ($limit in 'TRAVELMIND_AGENT_DEMO_TURNS', 'TRAVELMIND_AGENT_MAX_USD') { [Environment]::SetEnvironmentVariable($limit, $null, 'Process') }
    foreach ($flag in $attractionFlags + $profileNames) {
        [Environment]::SetEnvironmentVariable($flag, $null, 'Process')
    }
    # Destination knowledge retrieval is disabled unless explicitly requested for this process (the metadata-only tool is restored).
    foreach ($name in 'TRAVELMIND_KNOWLEDGE_ENABLED', 'TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT', 'TRAVELMIND_KNOWLEDGE_STRATEGY') {
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    if ($KnowledgeRag) {
        $env:TRAVELMIND_KNOWLEDGE_ENABLED = '1'
        $env:TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT = (Resolve-Path -LiteralPath $KnowledgeArtifactRoot).Path
        $env:TRAVELMIND_KNOWLEDGE_STRATEGY = $KnowledgeStrategy
    }
    # Local, content-free assistant turn traces (read with: python -m backend.agents.tracing). Process-only; no data leaves the machine.
    $env:TRAVELMIND_TRACE_DIR = Join-Path $repo 'data\diagnostics'
    if (!$env:TRAVELMIND_WIKIMEDIA_CONTACT) {
        $env:TRAVELMIND_WIKIMEDIA_CONTACT = [Environment]::GetEnvironmentVariable('TRAVELMIND_WIKIMEDIA_CONTACT', 'User')
    }
    if ($Check) {
        & $python -X utf8 -c 'from backend.local_runtime import create_local_app; create_local_app()'
        if ($LASTEXITCODE -eq 0) { Write-Host 'Backend preflight passed with paid providers disabled.' }
    } else {
        $factory = 'backend.local_runtime:create_local_app'
        if ($LiveDemo) {
            $trip = [guid]::Empty
            if (![guid]::TryParse($env:TRAVELMIND_DEMO_TRIP_ID, [ref] $trip) -or $trip -eq [guid]::Empty) {
                throw 'Set TRAVELMIND_DEMO_TRIP_ID to the dedicated local demo trip UUID.'
            }
            if ((Read-Host 'After separate approval, type ENABLE TRAVELMIND LIVE DEMO') -cne 'ENABLE TRAVELMIND LIVE DEMO') {
                throw 'Live demo activation cancelled.'
            }
            $env:TRAVELMIND_AGENT_ALLOW_LIVE = '1'
            if ($AgentDemoTurns) { $env:TRAVELMIND_AGENT_DEMO_TURNS = [string] $AgentDemoTurns }
            if ($AgentMaxUsd) { $env:TRAVELMIND_AGENT_MAX_USD = $AgentMaxUsd.ToString([Globalization.CultureInfo]::InvariantCulture) }
            Write-Host "Assistant demo allowance: $(if ($AgentDemoTurns) { $AgentDemoTurns } else { 'default 7' }) turns; spending cap USD $(if ($AgentMaxUsd) { $AgentMaxUsd } else { 'default 0.05 per turn' }). Process only."
            $factory = 'backend.local_runtime:create_live_demo_app'
        }
        if ($LiveAttractions) {
            if ((Read-Host 'After approving bounded provider use, type ENABLE TRAVELMIND LIVE ATTRACTIONS') -cne 'ENABLE TRAVELMIND LIVE ATTRACTIONS') {
                throw 'Live attraction activation cancelled.'
            }
            foreach ($flag in $attractionFlags) { [Environment]::SetEnvironmentVariable($flag, '1', 'Process') }
            if ($IntelligenceProfile -eq 'Demo') {
                # The larger demonstration budget needs its own explicit confirmation; limits stay enforced in the backend.
                $phrase = 'ENABLE TRAVELMIND DEMO BUDGET'
                if ((Read-Host "Demo profile allows up to 30 paid requests and about USD 1.00 per UTC day. Type $phrase") -cne $phrase) {
                    throw 'Demo budget activation cancelled.'
                }
                $env:TRAVELMIND_INTELLIGENCE_PROFILE = 'demo'
                $env:TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED = '1'
            }
        }
        if ($LiveDemo -or $LiveAttractions) {
            $secret = Read-Host 'OpenAI API key (masked, Backend only)' -AsSecureString
            if (!$secret.Length) { throw 'A backend-only API key is required.' }
            $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
            try { $env:OPENAI_API_KEY = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer) }
            finally {
                [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
                $secret.Dispose()
            }
        }
        Write-Host "Live discovery enabled: $($env:TRAVELMIND_DISCOVERY_ALLOW_LIVE -eq '1'). Live intelligence enabled: $($env:TRAVELMIND_INTELLIGENCE_ALLOW_LIVE -eq '1'). Intelligence profile: $(if ($env:TRAVELMIND_INTELLIGENCE_PROFILE) { $env:TRAVELMIND_INTELLIGENCE_PROFILE } else { 'development' }). Backend provider key present: $([bool]$env:OPENAI_API_KEY). Wikimedia contact present: $([bool]$env:TRAVELMIND_WIKIMEDIA_CONTACT). Knowledge retrieval enabled: $($env:TRAVELMIND_KNOWLEDGE_ENABLED -eq '1')$(if ($KnowledgeRag) { ", strategy $KnowledgeStrategy, query embedding possible: $($LiveDemo.IsPresent)" })."
        & $python -X utf8 -m uvicorn $factory --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
    }
    if ($LASTEXITCODE -ne 0) { throw 'The local Backend command failed. Review the configuration error above.' }
} finally {
    foreach ($name in $temporaryNames) { [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process') }
    Pop-Location
}
