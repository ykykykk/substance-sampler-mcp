if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'PowerShell 7 or newer is required.' }
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'

$probe = @'
import json
from substance_sampler_mcp import __version__
from substance_sampler_mcp.bridge import SamplerClient

status = SamplerClient().call("system.status")
if status.get("plugin_version") != __version__:
    raise SystemExit(f"version mismatch: MCP {__version__}, plugin {status.get('plugin_version')}")
print(json.dumps({"mcp_version": __version__, "plugin": status}, ensure_ascii=True, indent=2))
'@
python -c $probe
if ($LASTEXITCODE -ne 0) { throw 'Sampler MCP protocol check failed.' }
