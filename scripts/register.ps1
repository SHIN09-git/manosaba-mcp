[CmdletBinding()]
param(
    [ValidateSet('codex','claude','antigravity')]
    [string[]]$Client = @('codex','claude','antigravity')
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    Push-Location -LiteralPath $root
    try {
        $env:UV_LINK_MODE = 'copy'
        & uv sync --locked --no-dev --python 3.12
        if ($LASTEXITCODE -ne 0) { throw 'uv sync failed' }
    } finally { Pop-Location }
}
$priorHome = $env:CODEX_HOME
try {
    if ('codex' -in $Client) {
        if (!$env:CODEX_HOME) {
            $env:CODEX_HOME = [Environment]::GetEnvironmentVariable('CODEX_HOME','User')
        }
        $existing = & codex mcp get manosaba --json 2>$null
        if ($LASTEXITCODE -eq 0) {
            Write-Output 'Codex: existing manosaba entry kept.'
        } else {
            & codex mcp add manosaba -- $python -m manosaba_mcp stdio
            if ($LASTEXITCODE -ne 0) { throw 'Codex registration failed' }
        }
    }
    if ('claude' -in $Client) {
        $existing = & claude mcp get manosaba 2>$null
        if ($LASTEXITCODE -eq 0) {
            Write-Output 'Claude Code: existing manosaba entry kept.'
        } else {
            & claude mcp add --scope user --transport stdio manosaba -- $python -m manosaba_mcp stdio
            if ($LASTEXITCODE -ne 0) { throw 'Claude Code registration failed' }
        }
    }
    if ('antigravity' -in $Client) {
        & $python (Join-Path $PSScriptRoot 'register_antigravity.py')
        if ($LASTEXITCODE -ne 0) { throw 'Antigravity registration failed' }
    }
} finally {
    $env:CODEX_HOME = $priorHome
}
