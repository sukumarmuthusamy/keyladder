# Build the image, start the compose stack under a throwaway project name, check health, tear down.
#
#   pwsh scripts/docker-smoke.ps1            # SQLite
#   pwsh scripts/docker-smoke.ps1 -Postgres  # with the postgres profile (needs KEYLADDER_PG_PASSWORD and
#                                            # KEYLADDER_COMPOSE_DATABASE_URL in the environment or .env)
#
# Uses project name "keyladder-smoke", so your real "keyladder" volumes are never touched.
# Requires Docker Desktop (compose plugin). Port 8787 on 127.0.0.1 must be free.
param([switch]$Postgres)
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
$project = "keyladder-smoke"
$profileArgs = @()
if ($Postgres) { $profileArgs = @("--profile", "postgres") }

function Invoke-Compose {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest)
    & docker compose -p $project @profileArgs @Rest
    if ($LASTEXITCODE -ne 0) { throw "docker compose $Rest failed ($LASTEXITCODE)" }
}

function Test-Url([string]$Url) {
    try { return (Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200 }
    catch { return $false }
}

try {
    Write-Host "--- build"; Invoke-Compose build
    Write-Host "--- up"; Invoke-Compose up -d

    Write-Host "--- waiting for /health/live"
    $ok = $false
    for ($i = 0; $i -lt 60 -and -not $ok; $i++) { $ok = Test-Url "http://127.0.0.1:8787/health/live"; if (-not $ok) { Start-Sleep 2 } }
    if (-not $ok) { throw "/health/live did not come up" }
    if (-not (Test-Url "http://127.0.0.1:8787/health/ready")) { throw "/health/ready failed" }

    Write-Host "--- container health status"
    $id = (& docker compose -p $project @profileArgs ps -q gateway).Trim()
    $status = ""
    for ($i = 0; $i -lt 30; $i++) {
        $status = (& docker inspect -f '{{.State.Health.Status}}' $id).Trim()
        if ($status -eq "healthy") { break }
        Start-Sleep 2
    }
    Write-Host "gateway: $status"
    if ($status -ne "healthy") { throw "gateway is not healthy" }

    Write-Host "--- dashboard and setup link"
    if (-not (Test-Url "http://localhost:8787/")) { throw "dashboard did not return 200" }
    $logs = (& docker compose -p $project @profileArgs logs gateway) -join "`n"
    if ($logs -notmatch "setup\?token=") { throw "no setup link in logs" }
    if ($logs -notmatch "local peers enabled") {
        throw "container-local notice missing (on Docker Desktop, set KEYLADDER_LOCAL_PEERS; see docs/deployment.md)"
    }
    Write-Host "smoke test passed"
}
finally {
    Write-Host "--- tearing down"
    & docker compose -p $project @profileArgs down -v --remove-orphans *> $null
}
