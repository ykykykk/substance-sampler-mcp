param(
    [string]$OutputPath = (Join-Path $PSScriptRoot '..\dist\SamplerMCP-0.1.9.zip')
)

if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'PowerShell 7 or newer is required.' }
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'

$source = (Resolve-Path (Join-Path $PSScriptRoot '..\sampler_plugin\SamplerMCP')).Path
$output = [IO.Path]::GetFullPath($OutputPath)
if (Test-Path -LiteralPath $output) { throw "Output already exists: $output" }
$null = New-Item -ItemType Directory -Path (Split-Path -Parent $output) -Force
$staging = Join-Path ([IO.Path]::GetTempPath()) ("SamplerMCP-" + [Guid]::NewGuid().ToString('N'))
try {
    $plugin = New-Item -ItemType Directory -Path (Join-Path $staging 'SamplerMCP')
    foreach ($name in 'config.json', 'SamplerMCP.py', 'SamplerMCP.qml', 'settings.json') {
        Copy-Item -LiteralPath (Join-Path $source $name) -Destination $plugin.FullName
    }
    Compress-Archive -LiteralPath $plugin.FullName -DestinationPath $output -CompressionLevel Optimal
} finally {
    if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Recurse -Force }
}
Write-Output $output
