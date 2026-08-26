from __future__ import annotations

import asyncio
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import __version__
from .bridge import BridgeError, SamplerClient

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
MUTATING = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)

mcp = MCPServer(
    "Adobe Substance 3D Sampler",
    version=__version__,
    instructions="Inspect and safely modify the active Substance 3D Sampler project through its local plugin.",
)
client = SamplerClient()


async def _call(
    method: str,
    params: dict[str, Any] | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(client.call, method, params, expected_revision)
    except BridgeError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(annotations=READ_ONLY)
async def sampler_status() -> dict[str, Any]:
    """Check whether the Sampler plugin is reachable and report active-project status."""
    return await _call("system.status")


@mcp.tool(annotations=READ_ONLY)
async def sampler_get_capabilities() -> dict[str, Any]:
    """List the concrete operations exposed by the installed Sampler plugin."""
    return await _call("system.capabilities")


@mcp.tool(annotations=READ_ONLY)
async def sampler_get_selected_asset() -> dict[str, Any]:
    """Describe the currently selected Sampler asset."""
    return await _call("asset.get_selected")


@mcp.tool(annotations=READ_ONLY)
async def sampler_list_layers() -> dict[str, Any]:
    """List layers in the selected asset and return revision-scoped layer_ref values."""
    return await _call("layer.list")


@mcp.tool(annotations=READ_ONLY)
async def sampler_get_layer_parameters(
    layer_ref: str,
    identifiers: list[str] | None = None,
    visible_only: bool = False,
) -> dict[str, Any]:
    """Read selected or visible parameters on a layer; defaults to every exposed parameter."""
    return await _call(
        "layer.get_parameters",
        {"layer_ref": layer_ref, "identifiers": identifiers, "visible_only": visible_only},
    )


@mcp.tool(annotations=READ_ONLY)
async def sampler_plan_parameter_patch(
    layer_ref: str,
    parameters: dict[str, Any],
    expected_revision: int,
) -> dict[str, Any]:
    """Validate a multi-parameter patch and return its diff without changing Sampler."""
    return await _call(
        "layer.set_parameters",
        {"layer_ref": layer_ref, "parameters": parameters, "dry_run": True},
        expected_revision,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_set_layer_parameters(
    layer_ref: str,
    parameters: dict[str, Any],
    expected_values: dict[str, Any],
    expected_revision: int,
) -> dict[str, Any]:
    """Set parameters only if they still match the values returned by the plan call."""
    return await _call(
        "layer.set_parameters",
        {
            "layer_ref": layer_ref,
            "parameters": parameters,
            "expected_values": expected_values,
            "dry_run": False,
        },
        expected_revision,
    )


@mcp.tool(annotations=READ_ONLY)
async def sampler_plan_seed_randomization(seed_start: int, expected_revision: int) -> dict[str, Any]:
    """Validate and preview deterministic $randomseed changes without modifying Sampler."""
    return await _call(
        "layer.randomize_seeds",
        {"seed_start": seed_start, "dry_run": True},
        expected_revision,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_randomize_seeds(
    seed_start: int,
    expected_values: dict[str, Any],
    expected_revision: int,
) -> dict[str, Any]:
    """Apply the planned seed changes only if all seed values are unchanged."""
    return await _call(
        "layer.randomize_seeds",
        {"seed_start": seed_start, "expected_values": expected_values, "dry_run": False},
        expected_revision,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_save_project() -> dict[str, Any]:
    """Save the current Sampler project in place."""
    return await _call("project.save")


@mcp.tool(annotations=MUTATING)
async def sampler_save_project_as(
    path: str,
    expected_revision: int,
    confirm_overwrite: bool = False,
) -> dict[str, Any]:
    """Save as an allowed local .ssa path; existing files require confirm_overwrite=true."""
    try:
        safe_path = client.validate_save_path(path)
    except BridgeError as exc:
        raise ToolError(str(exc)) from exc
    return await _call(
        "project.save_as",
        {"path": safe_path, "confirm_overwrite": confirm_overwrite},
        expected_revision,
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
