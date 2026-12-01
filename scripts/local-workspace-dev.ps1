param([int]$Port = 8011)
$ErrorActionPreference = 'Stop'
$refactorRoot = Split-Path -Parent $PSScriptRoot
if ((git -C $refactorRoot branch --show-current) -ne 'codex/local-workspace-refactor' -or (Split-Path -Leaf $refactorRoot) -ne 'AgentForge') {
    throw 'This development launcher is restricted to the independent refactor copy.'
}
$env:AGENTFORGE_DATA_DIR = Join-Path $refactorRoot '.agentforge\local-refactor-dev'
$env:AGENTFORGE_UI_PORT = [string]$Port
Push-Location -LiteralPath $refactorRoot
try {
    & '.\.venv\Scripts\python.exe' -m uvicorn agentforge.app:app --app-dir backend --host 127.0.0.1 --port $Port
} finally { Pop-Location }
