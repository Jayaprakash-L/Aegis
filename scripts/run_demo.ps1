$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $RepoRoot '.env.local'
$DemoRepo = 'Gowtham232004/aegis-demo-target'

if (-not (Test-Path $EnvFile)) {
    throw "Missing .env.local at $EnvFile"
}

Get-Content $EnvFile | ForEach-Object {
    if ($_ -match '^\s*([^#=]+?)\s*=\s*(.*)\s*$') {
        $k = $matches[1].Trim()
        $v = $matches[2].Trim().Trim('"').Trim("'")
        [Environment]::SetEnvironmentVariable($k, $v, 'Process')
    }
}

$existingWriteRepos = ($env:AEGIS_WRITE_REPOS -split ',') | ForEach-Object { $_.Trim() } | Where-Object { $_ }
foreach ($r in $existingWriteRepos) {
    if ($r.ToLowerInvariant() -ne $DemoRepo.ToLowerInvariant()) {
        throw "Refusing to start: AEGIS_WRITE_REPOS contains non-demo repo '$r' (only '$DemoRepo' is allowed)."
    }
}

if (-not $env:LLM_MODEL) {
    throw "LLM_MODEL must be set in .env.local or environment."
}
if (-not $env:AEGIS_API_TOKEN) {
    throw "AEGIS_API_TOKEN must be set in .env.local or environment."
}

$env:LLM_MODE = 'live'
$env:AEGIS_POLL_REPOS = $DemoRepo
if (-not $env:AEGIS_POLL_INTERVAL_SECONDS) {
    $env:AEGIS_POLL_INTERVAL_SECONDS = '10'
}
$env:AEGIS_ALLOW_WRITE = '1'
$env:AEGIS_WRITE_REPOS = $DemoRepo

Write-Host "Starting Aegis live demo API (repo=$DemoRepo, poll=$($env:AEGIS_POLL_INTERVAL_SECONDS)s, model=$($env:LLM_MODEL), write_enabled=1)"
Push-Location $RepoRoot
try {
    & (Join-Path $RepoRoot '.venv\Scripts\python.exe') -m uvicorn api.main:app --host 127.0.0.1 --port 8000
} finally {
    Pop-Location
}
