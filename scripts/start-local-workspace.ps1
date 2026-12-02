param(
    [ValidateRange(1024, 65535)][int]$Port = 8011,
    [string]$DataDir = '',
    [switch]$Setup
)
$ErrorActionPreference = 'Stop'
$workspaceRoot = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
if (-not (Test-Path -LiteralPath (Join-Path $workspaceRoot 'backend\agentforge\app.py'))) {
    throw 'The launcher must remain inside AgentForge/scripts.'
}
if (-not $DataDir) { $DataDir = Join-Path $workspaceRoot '.agentforge\local-workspace-data' }
elseif (-not [IO.Path]::IsPathRooted($DataDir)) { $DataDir = Join-Path $workspaceRoot $DataDir }
$env:AGENTFORGE_DATA_DIR = [IO.Path]::GetFullPath($DataDir)
$env:AGENTFORGE_UI_PORT = [string]$Port
# Legacy lifecycle/health checks must not wake an existing WSL distribution.
$env:AGENTFORGE_DOCKER_BACKEND = 'native'
$env:PIP_CACHE_DIR = Join-Path $workspaceRoot '.agentforge\dependency-cache\pip'
$env:npm_config_cache = Join-Path $workspaceRoot '.agentforge\dependency-cache\npm'
$pythonPath = Join-Path $workspaceRoot '.venv\Scripts\python.exe'
$frontendIndex = Join-Path $workspaceRoot 'frontend\dist\index.html'
if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
    if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
        throw "Port $Port is already in use. Choose another -Port; no process was stopped."
    }
}
Push-Location -LiteralPath $workspaceRoot
try {
    if ($Setup -or -not (Test-Path -LiteralPath $pythonPath) -or -not (Test-Path -LiteralPath $frontendIndex)) {
        # setup.ps1 installs locked Python/Node dependencies and builds the UI only.
        & (Join-Path $PSScriptRoot 'setup.ps1')
        if ($LASTEXITCODE -ne 0) { throw 'Dependency setup failed.' }
    }
    Write-Host "AgentForge local workspace: http://127.0.0.1:$Port"
    Write-Host "Source: $workspaceRoot"
    Write-Host "Data: $env:AGENTFORGE_DATA_DIR"
    & $pythonPath -m uvicorn agentforge.app:app --app-dir (Join-Path $workspaceRoot 'backend') --host 127.0.0.1 --port $Port
    if ($LASTEXITCODE -ne 0) { throw "AgentForge exited with code $LASTEXITCODE." }
} finally { Pop-Location }
