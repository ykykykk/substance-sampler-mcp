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
    timeout_ms: int = 30_000,
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(client.call, method, params, expected_revision, timeout_ms)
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
async def sampler_get_api_catalog() -> dict[str, Any]:
    """List Sampler enum values and the intentionally excluded internal API surface."""
    return await _call("system.api_catalog")


@mcp.tool(annotations=READ_ONLY)
async def sampler_get_project_path() -> dict[str, Any]:
    """Return the active project path."""
    status = await _call("system.status")
    return {"project_path": status.get("project_path"), "revision": status.get("revision")}


@mcp.tool(annotations=READ_ONLY)
async def sampler_list_assets() -> dict[str, Any]:
    """List project assets and revision-scoped asset_ref values."""
    return await _call("project.list_assets")


@mcp.tool(annotations=MUTATING)
async def sampler_create_project(
    name: str,
    directory: str,
    confirm_replace_current_project: bool,
) -> dict[str, Any]:
    """Create and open a project in an allowed directory; confirmation protects the current project."""
    return await _call(
        "project.create",
        {
            "name": name,
            "directory": client.validate_output_directory(directory),
            "confirm_replace_current_project": confirm_replace_current_project,
        },
        timeout_ms=120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_open_project(path: str, confirm_replace_current_project: bool) -> dict[str, Any]:
    """Open an allowed local .ssa project; confirmation protects the current project."""
    return await _call(
        "project.open",
        {
            "path": client.validate_input_file(path),
            "confirm_replace_current_project": confirm_replace_current_project,
        },
        timeout_ms=120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_select_asset(asset_ref: str, expected_revision: int) -> dict[str, Any]:
    """Select a project asset by its revision-scoped reference."""
    return await _call("project.select_asset", {"asset_ref": asset_ref}, expected_revision)


@mcp.tool(annotations=MUTATING)
async def sampler_create_asset(
    name: str,
    expected_revision: int,
    model: str = "",
    usages: list[str] | None = None,
    preset_name: str = "",
    predefined_preset: str = "",
    select_asset: bool = True,
) -> dict[str, Any]:
    """Create an asset using the default, usages, named preset, or predefined-preset overload."""
    return await _call(
        "project.create_asset",
        {
            "name": name,
            "model": model,
            "usages": usages or [],
            "preset_name": preset_name,
            "predefined_preset": predefined_preset,
            "select_asset": select_asset,
        },
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_delete_asset(
    asset_ref: str,
    expected_revision: int,
    confirm_delete: bool,
) -> dict[str, Any]:
    """Delete an asset after explicit confirmation."""
    return await _call(
        "project.delete_asset",
        {"asset_ref": asset_ref, "confirm_delete": confirm_delete},
        expected_revision,
    )


@mcp.tool(annotations=READ_ONLY)
async def sampler_search_resources(kind: str, query: str = "") -> dict[str, Any]:
    """Search filters, materials, texture generators, or export presets and return resource_ref values."""
    return await _call("resource.search", {"kind": kind, "query": query})


@mcp.tool(annotations=READ_ONLY)
async def sampler_get_preset(preset_name: str, model: str = "") -> dict[str, Any]:
    """Check whether a named material preset exists for an optional material model."""
    return await _call("resource.get_preset", {"preset_name": preset_name, "model": model})


@mcp.tool(annotations=READ_ONLY)
async def sampler_wait_for_computation() -> dict[str, Any]:
    """Wait for the Sampler layer stack to finish computing."""
    return await _call("system.wait_for_computation", timeout_ms=120_000)


@mcp.tool(annotations=MUTATING)
async def sampler_clear_render_cache() -> dict[str, Any]:
    """Clear Sampler's render cache."""
    return await _call("system.clear_render_cache")


@mcp.tool(annotations=READ_ONLY)
async def sampler_get_selected_asset() -> dict[str, Any]:
    """Describe the currently selected Sampler asset."""
    return await _call("asset.get_selected")


@mcp.tool(annotations=MUTATING)
async def sampler_set_asset_name(name: str, expected_revision: int) -> dict[str, Any]:
    """Rename the selected asset with write-back verification."""
    return await _call("asset.set_name", {"name": name}, expected_revision)


@mcp.tool(annotations=MUTATING)
async def sampler_set_asset_metadata(metadata: dict[str, Any], expected_revision: int) -> dict[str, Any]:
    """Atomically update selected-asset metadata fields."""
    return await _call("asset.set_metadata", {"metadata": metadata}, expected_revision)


@mcp.tool(annotations=MUTATING)
async def sampler_set_asset_channels(
    channels: list[str],
    active: bool,
    expected_revision: int,
) -> dict[str, Any]:
    """Activate or deactivate selected-asset computation channels."""
    return await _call(
        "asset.set_channels",
        {"channels": channels, "active": active},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_flatten_asset(expected_revision: int, confirm_irreversible: bool) -> dict[str, Any]:
    """Irreversibly flatten the selected asset after explicit confirmation."""
    return await _call(
        "asset.flatten",
        {"confirm_irreversible": confirm_irreversible},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=READ_ONLY)
async def sampler_list_export_presets(query: str = "") -> dict[str, Any]:
    """List installed material-export presets, optionally filtered by name."""
    return await _call("export.list_presets", {"query": query})


@mcp.tool(annotations=READ_ONLY)
async def sampler_list_layers() -> dict[str, Any]:
    """List layers in the selected asset and return revision-scoped layer_ref values."""
    return await _call("layer.list")


@mcp.tool(annotations=READ_ONLY)
async def sampler_get_layer_parameters(
    layer_ref: str,
    identifiers: list[str] | None = None,
    visible_only: bool = False,
    scope: str = "layer",
) -> dict[str, Any]:
    """Read selected or visible parameters on a layer; defaults to every exposed parameter."""
    return await _call(
        "layer.get_parameters",
        {"layer_ref": layer_ref, "identifiers": identifiers, "visible_only": visible_only, "scope": scope},
    )


@mcp.tool(annotations=READ_ONLY)
async def sampler_plan_parameter_patch(
    layer_ref: str,
    parameters: dict[str, Any],
    expected_revision: int,
    scope: str = "layer",
) -> dict[str, Any]:
    """Validate a multi-parameter patch and return its diff without changing Sampler."""
    return await _call(
        "layer.set_parameters",
        {"layer_ref": layer_ref, "parameters": parameters, "dry_run": True, "scope": scope},
        expected_revision,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_set_layer_parameters(
    layer_ref: str,
    parameters: dict[str, Any],
    expected_values: dict[str, Any],
    expected_revision: int,
    scope: str = "layer",
) -> dict[str, Any]:
    """Set parameters only if they still match the values returned by the plan call."""
    return await _call(
        "layer.set_parameters",
        {
            "layer_ref": layer_ref,
            "parameters": parameters,
            "expected_values": expected_values,
            "dry_run": False,
            "scope": scope,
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
async def sampler_insert_resource_layer(
    resource_ref: str,
    kind: str,
    position: int,
    expected_revision: int,
    blend_mode: str = "normal",
    insert_above: bool = True,
) -> dict[str, Any]:
    """Insert a searched filter or material resource into the selected asset."""
    return await _call(
        "layer.insert_resource",
        {
            "resource_ref": resource_ref,
            "kind": kind,
            "position": position,
            "blend_mode": blend_mode,
            "insert_above": insert_above,
        },
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_replace_layer_resource(
    layer_ref: str,
    resource_ref: str,
    kind: str,
    expected_revision: int,
    blend_mode: str = "normal",
) -> dict[str, Any]:
    """Replace a layer with a searched filter or material resource."""
    return await _call(
        "layer.replace_resource",
        {"layer_ref": layer_ref, "resource_ref": resource_ref, "kind": kind, "blend_mode": blend_mode},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_remove_layer(
    layer_ref: str,
    expected_revision: int,
    confirm_delete: bool,
) -> dict[str, Any]:
    """Remove a layer after explicit confirmation."""
    return await _call(
        "layer.remove",
        {"layer_ref": layer_ref, "confirm_delete": confirm_delete},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_flatten_layer(
    layer_ref: str,
    expected_revision: int,
    confirm_irreversible: bool,
) -> dict[str, Any]:
    """Irreversibly flatten a layer and all layers below it after confirmation."""
    return await _call(
        "layer.flatten",
        {"layer_ref": layer_ref, "confirm_irreversible": confirm_irreversible},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_set_layer_channels(
    layer_ref: str,
    channels: list[str],
    expected_revision: int,
    blend: bool = False,
) -> dict[str, Any]:
    """Set the normal or material-blend channels a layer applies to."""
    return await _call(
        "layer.set_channels",
        {"layer_ref": layer_ref, "channels": channels, "blend": blend},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_apply_layer_preset(
    layer_ref: str,
    preset_name: str,
    expected_revision: int,
) -> dict[str, Any]:
    """Apply one of the preset names returned by sampler_list_layers."""
    return await _call(
        "layer.apply_preset",
        {"layer_ref": layer_ref, "preset_name": preset_name},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_reset_layer_defaults(layer_ref: str, expected_revision: int) -> dict[str, Any]:
    """Reset every parameter on a layer to its default value."""
    return await _call(
        "layer.reset_defaults",
        {"layer_ref": layer_ref},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_update_image_usage(
    layer_ref: str,
    image_name: str,
    usage: str,
    expected_revision: int,
) -> dict[str, Any]:
    """Change the output usage for an image on an image layer."""
    return await _call(
        "layer.update_image_usage",
        {"layer_ref": layer_ref, "image_name": image_name, "usage": usage},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_parameter_action(
    layer_ref: str,
    parameter_key: str,
    action: str,
    expected_revision: int,
    scope: str = "layer",
    for_quick_action: bool = False,
    exposed_label: str = "",
    exposed_group: str = "",
) -> dict[str, Any]:
    """Reset, expose, or unexpose a normal, blend, or nested texture-generator parameter."""
    return await _call(
        "parameter.action",
        {
            "layer_ref": layer_ref,
            "parameter_key": parameter_key,
            "action": action,
            "scope": scope,
            "for_quick_action": for_quick_action,
            "exposed_label": exposed_label,
            "exposed_group": exposed_group,
        },
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_set_texture_generator_parameter(
    layer_ref: str,
    parameter_key: str,
    resource_ref: str,
    expected_revision: int,
    scope: str = "layer",
) -> dict[str, Any]:
    """Assign a searched texture-generator resource to a compatible parameter."""
    return await _call(
        "parameter.set_resource",
        {
            "layer_ref": layer_ref,
            "parameter_key": parameter_key,
            "resource_ref": resource_ref,
            "scope": scope,
        },
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_import_images(
    paths: list[str],
    expected_revision: int,
    import_option: str = "use_as_bitmap",
    position: int = 0,
    insert_above: bool = False,
    use_automatic_physical_size: bool = False,
    physical_size: list[float] | None = None,
    resolution_policy: str = "forced",
    document_resolution: list[int] | None = None,
    add_crop: bool = False,
    upscale: bool = False,
) -> dict[str, Any]:
    """Import source images into the selected asset as a new layer."""
    safe_paths = [client.validate_input_file(path) for path in paths]
    return await _call(
        "asset.import_images",
        {
            "paths": safe_paths,
            "import_option": import_option,
            "position": position,
            "insert_above": insert_above,
            "use_automatic_physical_size": use_automatic_physical_size,
            "physical_size": physical_size or [0, 0, 0],
            "resolution_policy": resolution_policy,
            "document_resolution": document_resolution or [2048, 2048],
            "add_crop": add_crop,
            "upscale": upscale,
        },
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_import_textures(
    textures: dict[str, str],
    expected_revision: int,
    position: int = 0,
    insert_above: bool = True,
    use_automatic_physical_size: bool = False,
    physical_size: list[float] | None = None,
    resolution_policy: str = "forced",
    document_resolution: list[int] | None = None,
    add_crop: bool = False,
    upscale: bool = False,
) -> dict[str, Any]:
    """Import usage-to-file texture channels into the selected asset as one layer."""
    safe_textures = {usage: client.validate_input_file(path) for usage, path in textures.items()}
    return await _call(
        "asset.import_textures",
        {
            "textures": safe_textures,
            "position": position,
            "insert_above": insert_above,
            "use_automatic_physical_size": use_automatic_physical_size,
            "physical_size": physical_size or [0, 0, 0],
            "resolution_policy": resolution_policy,
            "document_resolution": document_resolution or [2048, 2048],
            "add_crop": add_crop,
            "upscale": upscale,
        },
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_import_resources(path: str, expected_revision: int) -> dict[str, Any]:
    """Import a Sampler-supported resource file from an allowed local path."""
    return await _call(
        "resource.import",
        {"path": client.validate_input_file(path)},
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_export_material(
    output_dir: str,
    expected_revision: int,
    name: str = "",
    format: str = "png",
    width: int = 0,
    height: int = 0,
    channels: list[str] | None = None,
    preset: str = "",
    material_type: str = "standard",
    subfolder: bool = False,
    physical_ratio: bool = False,
    confirm_overwrite: bool = False,
) -> dict[str, Any]:
    """Export the selected material and verify the files written to an allowed directory."""
    return await _call(
        "asset.export_material",
        {
            "output_dir": client.validate_output_directory(output_dir),
            "name": name,
            "format": format,
            "width": width,
            "height": height,
            "channels": channels or [],
            "preset": preset,
            "material_type": material_type,
            "subfolder": subfolder,
            "physical_ratio": physical_ratio,
            "confirm_overwrite": confirm_overwrite,
        },
        expected_revision,
        120_000,
    )


@mcp.tool(annotations=MUTATING)
async def sampler_export_asset_legacy(
    output_dir: str,
    expected_revision: int,
    name: str = "",
    format: str = "png",
    width: int = 2048,
    height: int = 2048,
    channels: list[str] | None = None,
    preset: str = "",
    subfolder: bool = False,
    physical_ratio: bool = False,
    confirm_overwrite: bool = False,
) -> dict[str, Any]:
    """Call Sampler's deprecated Asset.export API for legacy workflows and verify written files."""
    return await _call(
        "asset.export_legacy",
        {
            "output_dir": client.validate_output_directory(output_dir),
            "name": name,
            "format": format,
            "width": width,
            "height": height,
            "channels": channels or [],
            "preset": preset,
            "subfolder": subfolder,
            "physical_ratio": physical_ratio,
            "confirm_overwrite": confirm_overwrite,
        },
        expected_revision,
        120_000,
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
