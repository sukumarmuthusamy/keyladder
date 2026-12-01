# Developer convenience targets for Windows PowerShell (same as the Makefile).
#
#   pwsh scripts/dev.ps1 bootstrap
#   pwsh scripts/dev.ps1 restore -File .\data\backups\keyladder-backup-20260101T000000Z.klbak [-Force]
param(
    [Parameter(Position = 0)]
    [ValidateSet("help", "bootstrap", "web", "dev", "test", "lint", "smoke", "backup", "restore")]
    [string]$Target = "help",
    [string]$File,
    [switch]$Force
)
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

function Run([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe $Arguments failed ($LASTEXITCODE)" }
}

switch ($Target) {
    "help" {
        @"
bootstrap  install Python (uv) and dashboard (npm) dependencies
web        build the dashboard into src/keyladder/static/app
dev        run the gateway on http://127.0.0.1:8787 (dashboard dev server: cd web; npm run dev)
test       run the test suite
lint       ruff check, ruff format --check, mypy (strict)
smoke      Docker build/up/health/down (scripts/docker-smoke.ps1)
backup     write a backup archive to data\backups
restore    restore a backup: -File path\to\backup.klbak [-Force] (stop the server first)
"@ | Write-Host
    }
    "bootstrap" { Run "uv" @("sync", "--locked"); Push-Location web; try { Run "npm" @("ci") } finally { Pop-Location } }
    "web" { Push-Location web; try { Run "npm" @("run", "build") } finally { Pop-Location } }
    "dev" { Run "uv" @("run", "keyladder", "serve") }
    "test" { Run "uv" @("run", "pytest", "-q") }
    "lint" {
        Run "uv" @("run", "ruff", "check")
        Run "uv" @("run", "ruff", "format", "--check")
        Run "uv" @("run", "mypy", "src/keyladder")
    }
    "smoke" { & (Join-Path $PSScriptRoot "docker-smoke.ps1") }
    "backup" { Run "uv" @("run", "keyladder", "backup") }
    "restore" {
        if (-not $File) { throw "usage: scripts/dev.ps1 restore -File path\to\backup.klbak [-Force]" }
        $restoreArgs = @("run", "keyladder", "restore", $File)
        if ($Force) { $restoreArgs += "--force" }
        Run "uv" $restoreArgs
    }
}
