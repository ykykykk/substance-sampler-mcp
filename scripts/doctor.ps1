if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'PowerShell 7 or newer is required.' }
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'

$session = Join-Path $env:LOCALAPPDATA 'SubstanceSamplerMCP\session.json'
python -c "import mcp, substance_sampler_mcp; print('MCP Python package: OK')"
if (-not (Test-Path -LiteralPath $session)) {
    throw "Sampler plugin session not found: $session"
}
$state = Get-Content -Raw -LiteralPath $session | ConvertFrom-Json
$client = [Net.Sockets.TcpClient]::new()
try {
    $client.Connect([string]$state.host, [int]$state.port)
    Write-Output "Sampler plugin: reachable at $($state.host):$($state.port)"
} finally {
    $client.Dispose()
}
