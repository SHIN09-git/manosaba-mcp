# Install only the official agy executable. No edits to PATH, clients or their settings.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$folder = Join-Path $env:LOCALAPPDATA 'ManosabaMCP\tools'
$binary = Join-Path $folder 'agy.exe'
$existing = Get-Command 'agy.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($existing) { Write-Output "Using $($existing.Source)"; exit 0 }
if (Test-Path -LiteralPath $binary) { Write-Output "Using $binary"; exit 0 }
if (Test-Path -LiteralPath "$env:LOCALAPPDATA\agy\bin\agy.exe") { Write-Output 'Using Antigravity CLI in LocalAppData.'; exit 0 }
$arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if (!$arch) { $arch = [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITECTURE','Machine') }
if ($arch -notin @('AMD64','ARM64')) { throw 'This Windows architecture is not supported.' }
$platform = 'windows_' + $arch.ToLowerInvariant()
$base = 'https://antigravity-cli-auto-updater-974169037036.us-central1.run.app'
$manifest = Invoke-RestMethod -Uri "$base/manifests/$platform.json" -TimeoutSec 40
$url = [Uri]$manifest.url
if ($url.Scheme -ne 'https' -or $url.Host -ne 'storage.googleapis.com' -or
    !$url.AbsolutePath.StartsWith('/antigravity-public/antigravity-cli/') -or
    $manifest.sha512 -notmatch '^[0-9a-f]{128}$') { throw 'Unexpected manifest. Check the official CLI installer.' }
[IO.Directory]::CreateDirectory($folder) | Out-Null
$download = Join-Path $folder ("download-" + [Guid]::NewGuid().ToString('N') + '.partial')
$ProgressPreference = 'SilentlyContinue'
try {
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $download -TimeoutSec 240
    if ((Get-FileHash -LiteralPath $download -Algorithm SHA512).Hash -ne $manifest.sha512) { throw 'CLI SHA512 check failed' }
    [IO.File]::Move($download, $binary)
    Write-Output "Antigravity CLI $($manifest.version) verified and installed in $folder"
} finally {
    if (Test-Path -LiteralPath $download) { Remove-Item -LiteralPath $download -Force }
}
