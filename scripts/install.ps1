param(
    [string]$SamplerRoot = (Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'Adobe\Adobe Substance 3D Sampler')
)

if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'PowerShell 7 or newer is required.' }
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'

$source = (Resolve-Path (Join-Path $PSScriptRoot '..\sampler_plugin\SamplerMCP')).Path
$target = Join-Path ([IO.Path]::GetFullPath($SamplerRoot)) 'plugins\SamplerMCP'
$null = New-Item -ItemType Directory -Path $target -Force

foreach ($name in 'SamplerMCP.py', 'SamplerMCP.qml') {
    Copy-Item -LiteralPath (Join-Path $source $name) -Destination (Join-Path $target $name) -Force
}
foreach ($name in 'config.json', 'settings.json') {
    $destination = Join-Path $target $name
    if (-not (Test-Path -LiteralPath $destination)) {
        Copy-Item -LiteralPath (Join-Path $source $name) -Destination $destination
    }
}

foreach ($name in 'SamplerMCP.py', 'SamplerMCP.qml') {
    $sourceHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $source $name)).Hash
    $targetHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $target $name)).Hash
    if ($sourceHash -ne $targetHash) { throw "Install verification failed: $name" }
}

Write-Output "Installed: $target"
Write-Output 'Reload SamplerMCP in Plugins and Scripts.'
