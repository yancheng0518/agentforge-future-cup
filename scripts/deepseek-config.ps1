function Get-DeepSeekKeySource([string]$codeRoot) {
    if (-not [string]::IsNullOrWhiteSpace($env:DEEPSEEK_API_KEY)) { return 'process' }

    $envFile = Join-Path $codeRoot '.env'
    $keyIsSet = $false
    if (Test-Path -LiteralPath $envFile -PathType Leaf) {
        foreach ($line in (Get-Content -LiteralPath $envFile -Encoding utf8)) {
            $setting = $line.Trim()
            if ($setting.Length -eq 0 -or $setting.StartsWith('#')) { continue }
            $parts = $setting.Split('=', 2)
            if ($parts.Length -ne 2 -or $parts[0].Trim() -cne 'DEEPSEEK_API_KEY') { continue }
            $value = $parts[1].Trim()
            if ($value.Length -ge 2 -and $value[0] -eq $value[$value.Length - 1] -and $value[0] -in @('"', "'")) {
                $value = $value.Substring(1, $value.Length - 2).Trim()
            }
            $keyIsSet = -not [string]::IsNullOrWhiteSpace($value)
        }
    }
    if ($keyIsSet) { return 'dotenv' }

    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        $userKey = [Environment]::GetEnvironmentVariable('DEEPSEEK_API_KEY', 'User')
        if (-not [string]::IsNullOrWhiteSpace($userKey)) { return 'windows_user' }
    }
}

function Invoke-DeploymentPreflight([string]$python, [string]$codeRoot) {
    $consoleEncoding = [Console]::OutputEncoding
    $pythonEncoding = $env:PYTHONIOENCODING
    try {
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        $env:PYTHONIOENCODING = 'utf-8'
        & $python (Join-Path $codeRoot 'scripts/preflight.py')
    } finally {
        $env:PYTHONIOENCODING = $pythonEncoding
        [Console]::OutputEncoding = $consoleEncoding
    }
}
