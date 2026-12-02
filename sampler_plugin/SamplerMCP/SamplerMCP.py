from __future__ import annotations

import json
import os
import re
import secrets
import socket
import socketserver
import struct
import subprocess
import threading
import time
import uuid
from pathlib import Path

from PySide6 import QtCore, QtQml, QtQuick
import substance_sampler as ssa

PROTOCOL_VERSION = 1
PLUGIN_VERSION = "0.2.2"
MAX_PAYLOAD = 2 * 1024 * 1024
SOCKET_TIMEOUT = 5.0
PLUGIN_DIR = Path(__file__).resolve().parent
MATERIAL_EXPORT_FORMATS = {"sbsar", "sbs", "exr", "png", "jpg", "tga", "tif"}


class HostError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _load_settings():
    defaults = {"port": 9883, "allowed_roots": ["$DOCUMENTS"]}
    try:
        loaded = json.loads((PLUGIN_DIR / "settings.json").read_text(encoding="utf-8"))
        defaults.update(loaded)
    except (OSError, ValueError):
        pass
    defaults["port"] = int(defaults["port"])
    documents = QtCore.QStandardPaths.writableLocation(
        QtCore.QStandardPaths.StandardLocation.DocumentsLocation
    )
    defaults["allowed_roots"] = [
        str(Path(documents if root == "$DOCUMENTS" else os.path.expandvars(root)).expanduser().resolve(strict=False))
        for root in defaults.get("allowed_roots", [])
    ]
    return defaults


SETTINGS = _load_settings()
SESSION_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "SubstanceSamplerMCP" / "session.json"


def _json_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    name = getattr(value, "name", None)
    if isinstance(name, str):
        return name
    usage_id = getattr(value, "id", None)
    if isinstance(usage_id, str):
        return usage_id
    return repr(value)


def _project_path():
    try:
        return ssa.get_project_path() or ""
    except Exception:
        return ""


def _validate_path(raw_path, label, must_exist=False, directory=False):
    if raw_path.startswith(("\\\\", "//")):
        raise HostError("PATH_DENIED", "UNC paths are disabled")
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise HostError("INVALID_PATH", f"{label} must be absolute")
    path = candidate.resolve(strict=False)
    roots = [Path(root) for root in SETTINGS["allowed_roots"]]
    if not roots or not any(path.is_relative_to(root) for root in roots):
        raise HostError("PATH_DENIED", "path is outside allowed_roots")
    if must_exist and not path.exists():
        raise HostError("PATH_NOT_FOUND", str(path))
    if path.exists() and not (path.is_dir() if directory else path.is_file()):
        expected = "directory" if directory else "file"
        raise HostError("INVALID_PATH", f"{label} must be a {expected}")
    return path


def _validate_save_path(raw_path):
    path = _validate_path(raw_path, "project path")
    if path.suffix.lower() != ".ssa":
        raise HostError("INVALID_PATH", "project path must end in .ssa")
    return path


def _validate_input_file(raw_path):
    return _validate_path(raw_path, "input path", must_exist=True)


def _validate_output_directory(raw_path):
    return _validate_path(raw_path, "output path", directory=True)


def _validate_export_name(name):
    if not isinstance(name, str):
        raise HostError("INVALID_PARAMETER", "name must be a string")
    if name and (Path(name).name != name or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)):
        raise HostError("INVALID_PARAMETER", "name must be a plain filename without reserved characters")
    return name


def _file_state(root):
    return {
        str(path): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file()
    }


def _physical_size(value):
    if (
        not isinstance(value, list)
        or len(value) != 3
        or any(isinstance(item, bool) or not isinstance(item, (int, float)) or item < 0 for item in value)
    ):
        raise HostError("INVALID_PARAMETER", "physical_size must contain three non-negative numbers")
    return tuple(float(item) for item in value)


def _boolean(value, label):
    if not isinstance(value, bool):
        raise HostError("INVALID_PARAMETER", f"{label} must be boolean")
    return value


def _resolution_options(params):
    resolution = params.get("document_resolution", [2048, 2048])
    if (
        not isinstance(resolution, list)
        or len(resolution) != 2
        or any(value not in {128, 256, 512, 1024, 2048, 4096, 8192} for value in resolution)
    ):
        raise HostError("INVALID_PARAMETER", "document_resolution must contain two powers of two from 128 to 8192")
    return ssa.ImageResolutionOptions(
        add_crop=_boolean(params.get("add_crop", False), "add_crop"),
        upscale=_boolean(params.get("upscale", False), "upscale"),
        policy=_enum_value(
            ssa.ImageImportResolutionPolicy,
            params.get("resolution_policy", "forced"),
            "resolution_policy",
        ),
        document_resolution=resolution,
    )


def _wait_and_bump():
    try:
        ssa.wait_for_computation()
    except Exception as exc:
        STATE.bump()
        raise HostError("COMPUTATION_FAILED", str(exc)) from exc
    STATE.bump()


class HostState:
    def __init__(self):
        self.revision = 0
        self.signature = None
        self.layers = {}
        self.layer_refs = {}
        self.assets = {}
        self.asset_refs = {}
        self.resources = {}
        self.resource_refs = {}

    def sync(self):
        asset = ssa.get_selected_asset()
        layers = list(asset.get_layers()) if asset is not None else []
        project_assets = list(ssa.get_project_assets()) if hasattr(ssa, "get_project_assets") else ([] if asset is None else [asset])
        asset_key = None if asset is None else (str(_json_value(asset.name)), str(_json_value(asset.type)))
        signature = (
            _project_path(),
            asset_key,
            tuple((index, str(_json_value(item.name)), str(_json_value(item.type))) for index, item in enumerate(project_assets)),
            tuple(self.layer_key(layer, index) for index, layer in enumerate(layers)),
        )
        if signature != self.signature:
            self.signature = signature
            self.revision += 1
            self.layers.clear()
            self.layer_refs.clear()
            self.assets.clear()
            self.asset_refs.clear()
            self.resources.clear()
            self.resource_refs.clear()
        self.project_assets = project_assets
        return asset, layers

    @staticmethod
    def layer_key(layer, index):
        return (
            index,
            str(_json_value(layer.position)),
            str(_json_value(layer.name)),
            str(_json_value(layer.type)),
        )

    def bump(self):
        self.revision += 1
        self.layers.clear()
        self.layer_refs.clear()
        self.assets.clear()
        self.asset_refs.clear()
        self.resources.clear()
        self.resource_refs.clear()

    def check_revision(self, expected):
        if expected is None:
            raise HostError("REVISION_REQUIRED", "expected_revision is required")
        if int(expected) != self.revision:
            raise HostError("REVISION_CONFLICT", f"expected {expected}, current {self.revision}")

    def ref_for(self, layer, index):
        key = self.layer_key(layer, index)
        if key not in self.layer_refs:
            ref = "layer:" + uuid.uuid4().hex[:12]
            self.layer_refs[key] = ref
            self.layers[ref] = key
        return self.layer_refs[key]

    def resolve_layer(self, layer_ref):
        _asset, layers = self.sync()
        key = self.layers.get(layer_ref)
        if key is None:
            raise HostError("STALE_LAYER_REF", "layer_ref is invalid; call sampler_list_layers again")
        for index, layer in enumerate(layers):
            if self.layer_key(layer, index) == key:
                return layer
        raise HostError("STALE_LAYER_REF", "layer_ref is invalid; call sampler_list_layers again")

    def asset_ref_for(self, asset, index):
        key = (index, str(_json_value(asset.name)), str(_json_value(asset.type)))
        if key not in self.asset_refs:
            ref = "asset:" + uuid.uuid4().hex[:12]
            self.asset_refs[key] = ref
            self.assets[ref] = key
        return self.asset_refs[key]

    def resolve_asset(self, asset_ref):
        self.sync()
        key = self.assets.get(asset_ref)
        if key is None:
            raise HostError("STALE_ASSET_REF", "asset_ref is invalid; call sampler_list_assets again")
        for index, asset in enumerate(self.project_assets):
            if (index, str(_json_value(asset.name)), str(_json_value(asset.type))) == key:
                return asset
        raise HostError("STALE_ASSET_REF", "asset_ref is invalid; call sampler_list_assets again")

    def register_resource(self, resource, kind, stable_key):
        key = (kind, stable_key)
        ref = self.resource_refs.get(key)
        if ref is None:
            ref = "resource:" + uuid.uuid4().hex[:12]
            self.resource_refs[key] = ref
        self.resources[ref] = (kind, resource)
        return ref

    def resolve_resource(self, resource_ref, kind=None):
        self.sync()
        item = self.resources.get(resource_ref)
        if item is None:
            raise HostError("STALE_RESOURCE_REF", "resource_ref is invalid; search resources again")
        actual_kind, resource = item
        if kind is not None and actual_kind != kind:
            raise HostError("INVALID_RESOURCE", f"expected {kind}, got {actual_kind}")
        return resource


STATE = HostState()


def _enum_names(enum_type):
    members = getattr(enum_type, "__members__", None)
    if members is not None:
        return sorted(members)
    return sorted(
        name
        for name in dir(enum_type)
        if not name.startswith("_") and not callable(getattr(enum_type, name, None))
    )


def _enum_value(enum_type, name, label):
    if not isinstance(name, str) or name not in _enum_names(enum_type):
        raise HostError("INVALID_PARAMETER", f"unsupported {label}: {name}")
    return getattr(enum_type, name)


def _usage_values(values):
    if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
        raise HostError("INVALID_PARAMETER", "channels must be a list of non-empty strings")
    return [ssa.Usage(value) for value in values]


def _parameter_info(parameter, key=None):
    fields = ("identifier", "label", "type", "widget_type", "min_value", "max_value", "default_value", "value", "visible")
    result = {"parameter_key": key or str(parameter.identifier)}
    for field in fields:
        try:
            result[field] = _json_value(getattr(parameter, field))
        except Exception as exc:
            result[field] = {"error": str(exc)}
    for method in ("enum_values", "value_labels"):
        try:
            result[method] = _json_value(getattr(parameter, method)())
        except Exception:
            result[method] = []
    try:
        nested = list(parameter.texture_generator_parameters)
    except Exception:
        nested = []
    if nested:
        prefix = result["parameter_key"] + "/"
        result["texture_generator_parameters"] = [
            _parameter_info(item, prefix + str(item.identifier)) for item in nested
        ]
    return result


def _parameter_map(layer, scope="layer"):
    if scope not in ("layer", "blend"):
        raise HostError("INVALID_PARAMETER", "scope must be layer or blend")
    parameters = list(layer.parameters if scope == "layer" else layer.blend_parameters)
    result = {}
    for parameter in parameters:
        key = str(parameter.identifier)
        result[key] = parameter
        try:
            nested = list(parameter.texture_generator_parameters)
        except Exception:
            nested = []
        for child in nested:
            result[f"{key}/{child.identifier}"] = child
    return result


def _metadata_info(metadata):
    return {
        field: _json_value(getattr(metadata, field))
        for field in ("name", "author", "category", "description", "physical_size", "tags", "custom_metadata")
    }


def _resource_info(resource, kind, stable_key):
    return {
        "resource_ref": STATE.register_resource(resource, kind, stable_key),
        "kind": kind,
        "name": _json_value(resource.name),
    }


def _resource_infos(resources, kind):
    occurrences = {}
    result = []
    for resource in resources:
        name = str(_json_value(resource.name))
        occurrence = occurrences.get(name, 0)
        occurrences[name] = occurrence + 1
        result.append(_resource_info(resource, kind, (name, occurrence)))
    return result


def _export_preset(name):
    if not isinstance(name, str):
        raise HostError("INVALID_PARAMETER", "preset must be a string")
    if not name:
        return None
    matches = [
        preset
        for preset in ssa.get_export_presets(name)
        if str(_json_value(preset.name)).casefold() == name.casefold()
    ]
    if len(matches) != 1:
        raise HostError("PRESET_NOT_FOUND", f"expected one exact preset named {name!r}")
    return matches[0]


def _asset_info(asset, index):
    return {
        "asset_ref": STATE.asset_ref_for(asset, index),
        "name": _json_value(asset.name),
        "type": _json_value(asset.type),
        "material_model": _json_value(asset.material_model),
        "document_resolution": _json_value(asset.document_resolution),
        "metadata": _metadata_info(asset.metadata),
        "resource": _resource_info(asset.resource, "material", ("asset", index)),
    }


def _layer_info(layer, index):
    return {
        "layer_ref": STATE.ref_for(layer, index),
        "name": _json_value(layer.name),
        "type": _json_value(layer.type),
        "position": _json_value(layer.position),
        "index": index,
        "applied_channels": _json_value(layer.applied_channels),
        "blend_applied_channels": _json_value(layer.blend_applied_channels),
        "blend_mode": _json_value(layer.blend_mode),
        "image_names": _json_value(layer.image_names),
        "output_usages": _json_value(layer.output_usages),
        "presets": _json_value(layer.presets),
        "blend_parameters": [
            _parameter_info(parameter, str(parameter.identifier)) for parameter in layer.blend_parameters
        ],
    }


def _coerce(raw, current):
    if current is None:
        return raw
    if isinstance(current, bool):
        if not isinstance(raw, bool):
            raise HostError("INVALID_PARAMETER", "expected boolean")
        return raw
    if isinstance(current, int):
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise HostError("INVALID_PARAMETER", "expected integer")
        return raw
    if isinstance(current, float):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise HostError("INVALID_PARAMETER", "expected number")
        return float(raw)
    if isinstance(current, str):
        if not isinstance(raw, str):
            raise HostError("INVALID_PARAMETER", "expected string")
        return raw
    if type(current).__name__ == "Usage" and isinstance(raw, str):
        return ssa.Usage(raw)
    members = getattr(type(current), "__members__", None)
    if isinstance(raw, str) and members is not None and raw in members:
        return getattr(type(current), raw)
    if isinstance(current, tuple) and isinstance(raw, list):
        return tuple(raw)
    if isinstance(current, list) and isinstance(raw, list):
        return raw
    raise HostError("UNSUPPORTED_PARAMETER_TYPE", f"cannot safely set {type(current).__name__}")


def _prepare_patch(layer, values, expected_values=None, scope="layer"):
    parameters = _parameter_map(layer, scope)
    unknown = sorted(set(values) - set(parameters))
    if unknown:
        raise HostError("UNKNOWN_PARAMETER", ", ".join(unknown))
    current_values = {identifier: _json_value(parameters[identifier].value) for identifier in values}
    if expected_values is not None:
        if not isinstance(expected_values, dict) or set(expected_values) != set(values):
            raise HostError("INVALID_PARAMETER", "expected_values must contain exactly the patched parameters")
        conflicts = [
            identifier
            for identifier, current in current_values.items()
            if current != _json_value(expected_values[identifier])
        ]
        if conflicts:
            raise HostError("PARAMETER_CONFLICT", ", ".join(conflicts))
    changes = []
    for identifier, raw in values.items():
        parameter = parameters[identifier]
        before = parameter.value
        after = _coerce(raw, before)
        minimum = getattr(parameter, "min_value", None)
        maximum = getattr(parameter, "max_value", None)
        if isinstance(after, (int, float)) and not isinstance(after, bool):
            if isinstance(minimum, (int, float)) and after < minimum:
                raise HostError("PARAMETER_OUT_OF_RANGE", f"{identifier} is below {minimum}")
            if isinstance(maximum, (int, float)) and after > maximum:
                raise HostError("PARAMETER_OUT_OF_RANGE", f"{identifier} is above {maximum}")
        if _json_value(before) != _json_value(after):
            changes.append((identifier, parameter, before, after))
    return changes, current_values


def _apply_changes(changes):
    applied = []
    try:
        for identifier, parameter, before, after in changes:
            parameter.value = after
            applied.append((identifier, parameter, before, after))
            if _json_value(parameter.value) != _json_value(after):
                raise HostError("WRITE_VERIFICATION_FAILED", identifier)
    except Exception as exc:
        rollback_errors = []
        for identifier, parameter, before, _after in reversed(applied):
            try:
                parameter.value = before
                if _json_value(parameter.value) != _json_value(before):
                    raise RuntimeError("rollback verification failed")
            except Exception as rollback_exc:
                rollback_errors.append(f"{identifier}: {rollback_exc}")
        if rollback_errors:
            STATE.bump()
            raise HostError("ROLLBACK_FAILED", "; ".join(rollback_errors)) from exc
        if isinstance(exc, HostError):
            raise
        raise HostError("HOST_API_ERROR", str(exc)) from exc


def _diff(changes):
    return {
        identifier: {"before": _json_value(before), "after": _json_value(after)}
        for identifier, _parameter, before, after in changes
    }


def _handle(method, params, expected_revision):
    if method == "system.capabilities":
        asset = ssa.get_selected_asset()
        return {
            "methods": sorted(HANDLERS),
            "host_api": {
                name: hasattr(ssa, name)
                for name in (
                    "get_selected_asset",
                    "save_project",
                    "save_project_as",
                    "run_in_main_thread",
                    "wait_for_computation",
                    "get_export_presets",
                    "import_resources",
                )
            },
            "asset_api": {
                name: asset is not None and hasattr(asset, name)
                for name in ("import_images", "import_textures", "export_material")
            },
            "arbitrary_python": False,
        }
    if method == "system.api_catalog":
        enum_types = (
            "Type",
            "Widget",
            "LayerType",
            "ExportFormat",
            "MaterialExportFormat",
            "MaterialType",
            "ImageImportOption",
            "BlendMode",
            "AssetType",
            "WaitStatus",
            "ImageImportResolutionPolicy",
            "MaterialModel",
            "PredefinedPreset",
        )
        return {
            "enums": {
                name: _enum_names(getattr(ssa, name))
                for name in enum_types
                if hasattr(ssa, name)
            },
            "excluded_internal": ["run_in_main_thread"],
            "arbitrary_python": False,
        }
    if method == "resource.get_preset":
        preset_name = params.get("preset_name")
        model_name = params.get("model", "")
        if not isinstance(preset_name, str) or not preset_name:
            raise HostError("INVALID_PARAMETER", "preset_name is required")
        model = None if not model_name else _enum_value(ssa.MaterialModel, model_name, "model")
        preset = ssa.get_preset(model=model, preset_name=preset_name)
        return {"found": preset is not None, "preset_name": preset_name, "model": model_name or None}
    if method == "system.wait_for_computation":
        ssa.wait_for_computation()
        return {"complete": True}
    if method == "system.clear_render_cache":
        ssa.clear_render_cache()
        return {"cleared": True}

    asset, layers = STATE.sync()

    if method == "system.status":
        return {
            "plugin_version": PLUGIN_VERSION,
            "project_path": _project_path(),
            "selected_asset": getattr(asset, "name", None) if asset is not None else None,
            "layer_count": len(layers),
        }
    if method == "project.list_assets":
        return {
            "assets": [_asset_info(item, index) for index, item in enumerate(STATE.project_assets)],
            "selected": None if asset is None else _json_value(asset.name),
        }
    if method == "asset.get_selected":
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        index = next(
            (i for i, item in enumerate(STATE.project_assets) if item is asset),
            next(
                (
                    i
                    for i, item in enumerate(STATE.project_assets)
                    if _json_value(item.name) == _json_value(asset.name) and _json_value(item.type) == _json_value(asset.type)
                ),
                0,
            ),
        )
        return {**_asset_info(asset, index), "project_path": _project_path(), "layer_count": len(layers)}
    if method == "layer.list":
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        return {
            "layers": [_layer_info(layer, index) for index, layer in enumerate(layers)]
        }
    if method == "layer.get_parameters":
        layer = STATE.resolve_layer(params.get("layer_ref"))
        identifiers = params.get("identifiers")
        if identifiers is not None and (
            not isinstance(identifiers, list) or any(not isinstance(item, str) for item in identifiers)
        ):
            raise HostError("INVALID_PARAMETER", "identifiers must be a list of strings")
        scope = params.get("scope", "layer")
        parameter_map = _parameter_map(layer, scope)
        selected = [
            (key, parameter)
            for key, parameter in parameter_map.items()
            if (identifiers is None or key in identifiers)
            and (not params.get("visible_only") or bool(getattr(parameter, "visible", False)))
        ]
        return {
            "layer_ref": params["layer_ref"],
            "scope": scope,
            "parameters": [_parameter_info(parameter, key) for key, parameter in selected],
        }
    if method == "layer.set_parameters":
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        values = params.get("parameters")
        if not isinstance(values, dict) or not values:
            raise HostError("INVALID_PARAMETER", "parameters must be a non-empty object")
        dry_run = bool(params.get("dry_run"))
        expected_values = None if dry_run else params.get("expected_values")
        if not dry_run and not isinstance(expected_values, dict):
            raise HostError("INVALID_PARAMETER", "expected_values is required")
        scope = params.get("scope", "layer")
        changes, current_values = _prepare_patch(
            layer,
            values,
            expected_values,
            scope,
        )
        result = {
            "changed": _diff(changes),
            "expected_values": current_values,
            "dry_run": dry_run,
        }
        if changes and not dry_run:
            _apply_changes(changes)
            try:
                ssa.wait_for_computation()
            except Exception as exc:
                STATE.bump()
                raise HostError("COMPUTATION_FAILED", str(exc)) from exc
            STATE.bump()
        return result
    if method == "layer.randomize_seeds":
        STATE.check_revision(expected_revision)
        seed = params.get("seed_start")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise HostError("INVALID_PARAMETER", "seed_start must be an integer")
        dry_run = bool(params.get("dry_run"))
        changes = []
        matched = []
        current_values = {}
        for layer_index, layer in enumerate(layers):
            if any(parameter.identifier == "$randomseed" for parameter in layer.parameters):
                key = f"{layer_index}:$randomseed"
                layer_changes, values = _prepare_patch(layer, {"$randomseed": seed + len(matched)})
                current_values[key] = values["$randomseed"]
                changes.extend((key, parameter, before, after) for _identifier, parameter, before, after in layer_changes)
                matched.append({"layer": _json_value(layer.name), "seed": seed + len(matched)})
        expected_values = None if dry_run else params.get("expected_values")
        if not dry_run:
            if not isinstance(expected_values, dict) or set(expected_values) != set(current_values):
                raise HostError("INVALID_PARAMETER", "expected_values must contain exactly the planned seeds")
            conflicts = [key for key, value in current_values.items() if value != _json_value(expected_values[key])]
            if conflicts:
                raise HostError("PARAMETER_CONFLICT", ", ".join(conflicts))
        if changes and not dry_run:
            _apply_changes(changes)
            try:
                ssa.wait_for_computation()
            except Exception as exc:
                STATE.bump()
                raise HostError("COMPUTATION_FAILED", str(exc)) from exc
            STATE.bump()
        return {
            "layers": matched,
            "changed": _diff(changes),
            "changed_count": len(changes),
            "expected_values": current_values,
            "dry_run": dry_run,
        }
    if method == "project.create":
        if params.get("confirm_replace_current_project") is not True:
            raise HostError("CONFIRMATION_REQUIRED", "confirm_replace_current_project must be true")
        name = _validate_export_name(params.get("name", ""))
        if not name:
            raise HostError("INVALID_PARAMETER", "project name is required")
        directory = _validate_output_directory(str(params.get("directory", "")))
        directory.mkdir(parents=True, exist_ok=True)
        ssa.create_project(name, str(directory))
        STATE.signature = None
        STATE.sync()
        return {"created": True, "path": _project_path()}
    if method == "project.open":
        if params.get("confirm_replace_current_project") is not True:
            raise HostError("CONFIRMATION_REQUIRED", "confirm_replace_current_project must be true")
        path = _validate_input_file(str(params.get("path", "")))
        if path.suffix.lower() != ".ssa":
            raise HostError("INVALID_PATH", "project path must end in .ssa")
        opened = ssa.open_project(str(path))
        if not opened:
            raise HostError("OPEN_FAILED", str(path))
        STATE.signature = None
        STATE.sync()
        return {"opened": True, "path": _json_value(opened)}
    if method == "project.select_asset":
        STATE.check_revision(expected_revision)
        selected = STATE.resolve_asset(params.get("asset_ref"))
        ssa.select_asset(selected)
        STATE.signature = None
        STATE.sync()
        return {"selected": True, "name": _json_value(selected.name)}
    if method == "project.create_asset":
        STATE.check_revision(expected_revision)
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise HostError("INVALID_PARAMETER", "asset name is required")
        model_name = params.get("model", "")
        usages = params.get("usages", [])
        preset_name = params.get("preset_name", "")
        predefined = params.get("predefined_preset", "")
        select_asset = params.get("select_asset", True)
        if not isinstance(select_asset, bool):
            raise HostError("INVALID_PARAMETER", "select_asset must be boolean")
        if sum(bool(value) for value in (usages, preset_name, predefined)) > 1:
            raise HostError("INVALID_PARAMETER", "choose only usages, preset_name, or predefined_preset")
        model = None if not model_name else _enum_value(ssa.MaterialModel, model_name, "model")
        if usages:
            if model is None or not isinstance(usages, list) or any(not isinstance(item, str) or not item for item in usages):
                raise HostError("INVALID_PARAMETER", "model and non-empty usages are required together")
            created = ssa.create_asset(name, model=model, usages=usages, select_asset=select_asset)
        elif preset_name:
            preset = ssa.get_preset(model=model, preset_name=preset_name)
            if preset is None:
                raise HostError("PRESET_NOT_FOUND", preset_name)
            created = ssa.create_asset(name, preset=preset, select_asset=select_asset)
        elif predefined:
            if model is None:
                raise HostError("INVALID_PARAMETER", "model is required with predefined_preset")
            created = ssa.create_asset(
                name,
                model=model,
                preset=_enum_value(ssa.PredefinedPreset, predefined, "predefined_preset"),
                select_asset=select_asset,
            )
        else:
            created = ssa.create_asset(name, type=ssa.AssetType.material, select_asset=select_asset)
        STATE.signature = None
        STATE.sync()
        index = next(
            (i for i, item in enumerate(STATE.project_assets) if item is created),
            len(STATE.project_assets) - 1,
        )
        return {"created": True, "asset": _asset_info(created, index)}
    if method == "project.delete_asset":
        if params.get("confirm_delete") is not True:
            raise HostError("CONFIRMATION_REQUIRED", "confirm_delete must be true")
        STATE.check_revision(expected_revision)
        target = STATE.resolve_asset(params.get("asset_ref"))
        if not ssa.delete_asset(target):
            raise HostError("DELETE_FAILED", _json_value(target.name))
        STATE.signature = None
        STATE.sync()
        return {"deleted": True}
    if method == "resource.search":
        kind = params.get("kind")
        sources = {
            "filter": ssa.get_filters,
            "material": ssa.get_materials,
            "texture_generator": ssa.get_texture_generators,
            "export_preset": ssa.get_export_presets,
        }
        if kind not in sources:
            raise HostError("INVALID_PARAMETER", f"unsupported resource kind: {kind}")
        query = params.get("query", "")
        if not isinstance(query, str):
            raise HostError("INVALID_PARAMETER", "query must be a string")
        resources = list(sources[kind](query))
        return {"resources": _resource_infos(resources, kind)}
    if method == "asset.set_name":
        STATE.check_revision(expected_revision)
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise HostError("INVALID_PARAMETER", "name is required")
        before = _json_value(asset.name)
        asset.name = name
        if _json_value(asset.name) != name:
            asset.name = before
            raise HostError("WRITE_VERIFICATION_FAILED", "asset name")
        STATE.bump()
        return {"changed": {"name": {"before": before, "after": name}}}
    if method == "asset.set_metadata":
        STATE.check_revision(expected_revision)
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        values = params.get("metadata")
        allowed = {"name", "author", "category", "description", "physical_size", "tags", "custom_metadata"}
        if not isinstance(values, dict) or not values or not set(values) <= allowed:
            raise HostError("INVALID_PARAMETER", "metadata contains unsupported or no fields")
        converted = dict(values)
        if "physical_size" in converted:
            converted["physical_size"] = _physical_size(converted["physical_size"])
        for field in ("name", "author", "category", "description"):
            if field in converted and not isinstance(converted[field], str):
                raise HostError("INVALID_PARAMETER", f"{field} must be a string")
        if "tags" in converted and (
            not isinstance(converted["tags"], list) or any(not isinstance(tag, str) for tag in converted["tags"])
        ):
            raise HostError("INVALID_PARAMETER", "tags must be a list of strings")
        if "custom_metadata" in converted and not isinstance(converted["custom_metadata"], dict):
            raise HostError("INVALID_PARAMETER", "custom_metadata must be an object")
        metadata = asset.metadata
        before = {field: getattr(metadata, field) for field in converted}
        applied = []
        try:
            for field, value in converted.items():
                setattr(metadata, field, value)
                applied.append(field)
                if _json_value(getattr(metadata, field)) != _json_value(value):
                    raise HostError("WRITE_VERIFICATION_FAILED", field)
        except Exception as exc:
            for field in reversed(applied):
                setattr(metadata, field, before[field])
            if isinstance(exc, HostError):
                raise
            raise HostError("HOST_API_ERROR", str(exc)) from exc
        STATE.bump()
        return {"metadata": _metadata_info(metadata)}
    if method == "asset.set_channels":
        STATE.check_revision(expected_revision)
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        channels = params.get("channels")
        active = params.get("active")
        if not isinstance(channels, list) or any(not isinstance(channel, str) or not channel for channel in channels):
            raise HostError("INVALID_PARAMETER", "channels must be a list of non-empty strings")
        _boolean(active, "active")
        (asset.activate_channels if active else asset.deactivate_channels)(channels)
        _wait_and_bump()
        return {"changed": True, "active": active, "channels": channels}
    if method == "asset.flatten":
        if params.get("confirm_irreversible") is not True:
            raise HostError("CONFIRMATION_REQUIRED", "confirm_irreversible must be true")
        STATE.check_revision(expected_revision)
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        asset.flatten()
        _wait_and_bump()
        return {"flattened": True}
    if method == "layer.insert_resource":
        STATE.check_revision(expected_revision)
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        kind = params.get("kind")
        if kind not in ("filter", "material"):
            raise HostError("INVALID_PARAMETER", "kind must be filter or material")
        position = params.get("position", 0)
        if isinstance(position, bool) or not isinstance(position, int) or not 0 <= position <= len(layers):
            raise HostError("INVALID_PARAMETER", f"position must be between 0 and {len(layers)}")
        insert_above = params.get("insert_above", True)
        if not isinstance(insert_above, bool):
            raise HostError("INVALID_PARAMETER", "insert_above must be boolean")
        resource = STATE.resolve_resource(params.get("resource_ref"), kind)
        if kind == "filter":
            inserted = asset.insert_filter(resource, position, insert_above)
        else:
            blend_mode = _enum_value(ssa.BlendMode, params.get("blend_mode", "normal"), "blend_mode")
            inserted = asset.insert_material(resource, position, blend_mode, insert_above)
        _wait_and_bump()
        return {"inserted": True, "layer": {"name": _json_value(inserted.name), "type": _json_value(inserted.type)}}
    if method == "layer.replace_resource":
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        kind = params.get("kind")
        if kind not in ("filter", "material"):
            raise HostError("INVALID_PARAMETER", "kind must be filter or material")
        resource = STATE.resolve_resource(params.get("resource_ref"), kind)
        if kind == "filter":
            layer.replace_by_filter(resource)
        else:
            layer.replace_by_material(
                resource,
                _enum_value(ssa.BlendMode, params.get("blend_mode", "normal"), "blend_mode"),
            )
        _wait_and_bump()
        return {"replaced": True, "kind": kind}
    if method == "layer.remove":
        if params.get("confirm_delete") is not True:
            raise HostError("CONFIRMATION_REQUIRED", "confirm_delete must be true")
        STATE.check_revision(expected_revision)
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        target = STATE.resolve_layer(params.get("layer_ref"))
        target_identity = (
            str(_json_value(target.position)),
            str(_json_value(target.name)),
            str(_json_value(target.type)),
        )
        index = next(
            (
                i
                for i, item in enumerate(layers)
                if (
                    str(_json_value(item.position)),
                    str(_json_value(item.name)),
                    str(_json_value(item.type)),
                )
                == target_identity
            ),
            None,
        )
        if index is None:
            raise HostError("STALE_LAYER_REF", "layer was not found")
        asset.remove_layer(index)
        _wait_and_bump()
        return {"removed": True, "index": index}
    if method == "layer.flatten":
        if params.get("confirm_irreversible") is not True:
            raise HostError("CONFIRMATION_REQUIRED", "confirm_irreversible must be true")
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        layer.flatten()
        _wait_and_bump()
        return {"flattened": True}
    if method == "layer.set_channels":
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        channels = _usage_values(params.get("channels"))
        blend = _boolean(params.get("blend", False), "blend")
        if blend:
            layer.blend_applies_to(channels)
        else:
            layer.applies_to(channels)
        _wait_and_bump()
        return {"changed": True, "channels": _json_value(channels), "blend": blend}
    if method == "layer.apply_preset":
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        preset_name = params.get("preset_name")
        if not isinstance(preset_name, str) or not preset_name:
            raise HostError("INVALID_PARAMETER", "preset_name is required")
        if not layer.apply_preset(preset_name):
            raise HostError("PRESET_APPLY_FAILED", preset_name)
        _wait_and_bump()
        return {"applied": True, "preset_name": preset_name}
    if method == "layer.reset_defaults":
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        if not layer.reset_default_values():
            raise HostError("RESET_FAILED", _json_value(layer.name))
        _wait_and_bump()
        return {"reset": True}
    if method == "layer.update_image_usage":
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        image_name, usage = params.get("image_name"), params.get("usage")
        if not isinstance(image_name, str) or image_name not in list(layer.image_names):
            raise HostError("INVALID_PARAMETER", "image_name is not present on this layer")
        if not isinstance(usage, str) or not usage:
            raise HostError("INVALID_PARAMETER", "usage is required")
        layer.update_image_output_usage(image_name, usage)
        _wait_and_bump()
        return {"updated": True, "image_name": image_name, "usage": usage}
    if method == "parameter.action":
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        scope = params.get("scope", "layer")
        parameter_key = params.get("parameter_key")
        parameters = _parameter_map(layer, scope)
        if parameter_key not in parameters:
            raise HostError("UNKNOWN_PARAMETER", str(parameter_key))
        parameter = parameters[parameter_key]
        action = params.get("action")
        if action == "reset":
            parameter.reset()
        elif action == "expose":
            exposed_label = params.get("exposed_label", "")
            exposed_group = params.get("exposed_group", "")
            if not isinstance(exposed_label, str) or not isinstance(exposed_group, str):
                raise HostError("INVALID_PARAMETER", "exposed_label and exposed_group must be strings")
            expose_options = {}
            if exposed_label:
                expose_options["exposed_label"] = exposed_label
            if exposed_group:
                expose_options["exposed_group"] = exposed_group
            parameter.expose(**expose_options)
        elif action == "unexpose":
            parameter.unexpose(_boolean(params.get("for_quick_action", False), "for_quick_action"))
        else:
            raise HostError("INVALID_PARAMETER", "action must be reset, expose, or unexpose")
        _wait_and_bump()
        return {"changed": True, "action": action, "parameter_key": parameter_key}
    if method == "parameter.set_resource":
        STATE.check_revision(expected_revision)
        layer = STATE.resolve_layer(params.get("layer_ref"))
        parameter_key = params.get("parameter_key")
        parameters = _parameter_map(layer, params.get("scope", "layer"))
        if parameter_key not in parameters:
            raise HostError("UNKNOWN_PARAMETER", str(parameter_key))
        parameter = parameters[parameter_key]
        resource = STATE.resolve_resource(params.get("resource_ref"), "texture_generator")
        before = parameter.value
        try:
            parameter.value = resource
            if _json_value(parameter.value) != _json_value(resource):
                raise HostError("WRITE_VERIFICATION_FAILED", str(parameter_key))
        except Exception as exc:
            parameter.value = before
            if isinstance(exc, HostError):
                raise
            raise HostError("HOST_API_ERROR", str(exc)) from exc
        _wait_and_bump()
        return {"changed": True, "parameter_key": parameter_key, "resource": _json_value(resource)}
    if method == "export.list_presets":
        query = params.get("query", "")
        if not isinstance(query, str):
            raise HostError("INVALID_PARAMETER", "query must be a string")
        presets = list(ssa.get_export_presets(query))
        return {"presets": _resource_infos(presets, "export_preset")}
    if method in ("asset.import_images", "asset.import_textures"):
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        STATE.check_revision(expected_revision)
        position = params.get("position", 0)
        if isinstance(position, bool) or not isinstance(position, int) or not 0 <= position <= len(layers):
            raise HostError("INVALID_PARAMETER", f"position must be between 0 and {len(layers)}")
        insert_above = params.get("insert_above", method == "asset.import_textures")
        if not isinstance(insert_above, bool):
            raise HostError("INVALID_PARAMETER", "insert_above must be boolean")
        automatic_size = params.get("use_automatic_physical_size", False)
        if not isinstance(automatic_size, bool):
            raise HostError("INVALID_PARAMETER", "use_automatic_physical_size must be boolean")
        physical_size = _physical_size(params.get("physical_size", [0, 0, 0]))
        resolution_options = _resolution_options(params)
        if method == "asset.import_images":
            raw_paths = params.get("paths")
            if not isinstance(raw_paths, list) or not raw_paths or any(not isinstance(path, str) for path in raw_paths):
                raise HostError("INVALID_PARAMETER", "paths must be a non-empty list of strings")
            option_name = params.get("import_option", "use_as_bitmap")
            paths = [str(_validate_input_file(path)) for path in raw_paths]
            imported = asset.import_images(
                paths,
                position,
                _enum_value(ssa.ImageImportOption, option_name, "import_option"),
                use_automatic_physical_size=automatic_size,
                physical_size=physical_size,
                resolution_options=resolution_options,
                insert_above=insert_above,
            )
            sources = paths
        else:
            raw_textures = params.get("textures")
            if (
                not isinstance(raw_textures, dict)
                or not raw_textures
                or any(not isinstance(usage, str) or not usage or not isinstance(path, str) for usage, path in raw_textures.items())
            ):
                raise HostError("INVALID_PARAMETER", "textures must map non-empty usage names to file paths")
            textures = {usage: str(_validate_input_file(path)) for usage, path in raw_textures.items()}
            imported = asset.import_textures(
                textures,
                position,
                use_automatic_physical_size=automatic_size,
                physical_size=physical_size,
                resolution_options=resolution_options,
                insert_above=insert_above,
            )
            sources = textures
        try:
            ssa.wait_for_computation()
        except Exception as exc:
            STATE.bump()
            raise HostError("COMPUTATION_FAILED", str(exc)) from exc
        STATE.bump()
        return {
            "imported": True,
            "layer": {"name": _json_value(imported.name), "type": _json_value(imported.type)},
            "sources": sources,
        }
    if method == "resource.import":
        STATE.check_revision(expected_revision)
        path = _validate_input_file(str(params.get("path", "")))
        resources = list(ssa.import_resources(str(path)))
        STATE.bump()
        return {"imported": len(resources), "resources": [_json_value(resource.name) for resource in resources]}
    if method == "asset.export_material":
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        STATE.check_revision(expected_revision)
        output = _validate_output_directory(str(params.get("output_dir", "")))
        output.mkdir(parents=True, exist_ok=True)
        name = _validate_export_name(params.get("name", ""))
        format_name = params.get("format", "png")
        if format_name not in MATERIAL_EXPORT_FORMATS:
            raise HostError("INVALID_PARAMETER", f"unsupported format: {format_name}")
        width, height = params.get("width", 0), params.get("height", 0)
        allowed_resolutions = {0, 128, 256, 512, 1024, 2048, 4096, 8192}
        if width not in allowed_resolutions or height not in allowed_resolutions:
            raise HostError("INVALID_PARAMETER", "width and height must be 0 or a power of two from 128 to 8192")
        channels = params.get("channels", [])
        if not isinstance(channels, list) or any(not isinstance(channel, str) or not channel for channel in channels):
            raise HostError("INVALID_PARAMETER", "channels must be a list of non-empty strings")
        subfolder = params.get("subfolder", False)
        overwrite = params.get("confirm_overwrite", False)
        if not isinstance(subfolder, bool) or not isinstance(overwrite, bool):
            raise HostError("INVALID_PARAMETER", "subfolder and confirm_overwrite must be boolean")
        kwargs = {
            "path": str(output),
            "name": name,
            "subfolder": subfolder,
            "format": getattr(ssa.MaterialExportFormat, format_name),
            "material_type": _enum_value(
                ssa.MaterialType,
                params.get("material_type", "standard"),
                "material_type",
            ),
            "w_resolution": width,
            "h_resolution": height,
            "channels": channels,
            "physical_ratio": _boolean(params.get("physical_ratio", False), "physical_ratio"),
            "overwrite": overwrite,
        }
        preset = _export_preset(params.get("preset", ""))
        if preset is not None:
            kwargs["preset"] = preset
        before = _file_state(output)
        controller = ssa.ExportController()
        kwargs["controller"] = controller
        export_path = asset.export_material(**kwargs)
        status = controller.wait_for(110_000)
        if str(_json_value(status)).casefold() == "timeout":
            raise HostError("EXPORT_TIMEOUT", "Sampler export exceeded 110 seconds")
        after = _file_state(output)
        written = sorted(path for path, state in after.items() if before.get(path) != state)
        if not written:
            raise HostError("EXPORT_VERIFICATION_FAILED", "Sampler reported no created or updated files")
        return {"exported": True, "path": _json_value(export_path), "files": written, "format": format_name}
    if method == "asset.export_legacy":
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        STATE.check_revision(expected_revision)
        output = _validate_output_directory(str(params.get("output_dir", "")))
        output.mkdir(parents=True, exist_ok=True)
        name = _validate_export_name(params.get("name", ""))
        format_name = params.get("format", "png")
        if format_name not in _enum_names(ssa.ExportFormat):
            raise HostError("INVALID_PARAMETER", f"unsupported legacy format: {format_name}")
        width, height = params.get("width", 2048), params.get("height", 2048)
        allowed_resolutions = {128, 256, 512, 1024, 2048, 4096, 8192}
        if width not in allowed_resolutions or height not in allowed_resolutions:
            raise HostError("INVALID_PARAMETER", "width and height must be powers of two from 128 to 8192")
        channels = params.get("channels", [])
        if not isinstance(channels, list) or any(not isinstance(channel, str) or not channel for channel in channels):
            raise HostError("INVALID_PARAMETER", "channels must be a list of non-empty strings")
        before = _file_state(output)
        export_options = {
            "name": name,
            "format": _enum_value(ssa.ExportFormat, format_name, "format"),
            "channels": channels,
            "subfolder": _boolean(params.get("subfolder", False), "subfolder"),
            "physical_ratio": _boolean(params.get("physical_ratio", False), "physical_ratio"),
            "overwrite": _boolean(params.get("confirm_overwrite", False), "confirm_overwrite"),
        }
        preset = _export_preset(params.get("preset", ""))
        if preset is not None:
            export_options["preset"] = preset
        export_path = asset.export(width, height, str(output), **export_options)
        after = _file_state(output)
        written = sorted(path for path, state in after.items() if before.get(path) != state)
        if not written:
            raise HostError("EXPORT_VERIFICATION_FAILED", "Sampler reported no created or updated files")
        return {"exported": True, "path": _json_value(export_path), "files": written, "deprecated": True}
    if method == "project.save":
        if not ssa.save_project():
            raise HostError("SAVE_FAILED", "Sampler did not save the current project")
        return {"saved": True, "path": _project_path()}
    if method == "project.save_as":
        STATE.check_revision(expected_revision)
        path = _validate_save_path(str(params.get("path", "")))
        if path.exists() and not params.get("confirm_overwrite"):
            raise HostError("OVERWRITE_CONFIRMATION_REQUIRED", str(path))
        if not ssa.save_project_as(str(path)):
            raise HostError("SAVE_FAILED", str(path))
        STATE.signature = None
        STATE.sync()
        return {"saved": True, "path": str(path)}
    raise HostError("METHOD_NOT_FOUND", method)


HANDLERS = {
    "system.status",
    "system.capabilities",
    "system.api_catalog",
    "system.wait_for_computation",
    "system.clear_render_cache",
    "project.list_assets",
    "project.create",
    "project.open",
    "project.select_asset",
    "project.create_asset",
    "project.delete_asset",
    "asset.get_selected",
    "asset.set_name",
    "asset.set_metadata",
    "asset.set_channels",
    "asset.flatten",
    "layer.list",
    "layer.get_parameters",
    "layer.set_parameters",
    "layer.randomize_seeds",
    "layer.insert_resource",
    "layer.replace_resource",
    "layer.remove",
    "layer.flatten",
    "layer.set_channels",
    "layer.apply_preset",
    "layer.reset_defaults",
    "layer.update_image_usage",
    "parameter.action",
    "parameter.set_resource",
    "asset.import_images",
    "asset.import_textures",
    "asset.export_legacy",
    "resource.import",
    "resource.search",
    "resource.get_preset",
    "export.list_presets",
    "asset.export_material",
    "project.save",
    "project.save_as",
}


def _dispatch_on_main(method, params, expected_revision, timeout_ms):
    event = threading.Event()
    gate = threading.Lock()
    box = {}
    state = {"started": False, "cancelled": False}

    def callback():
        with gate:
            if state["cancelled"]:
                event.set()
                return
            state["started"] = True
        try:
            box["result"] = _handle(method, params, expected_revision)
            box["revision"] = STATE.revision
        except Exception as exc:
            box["error"] = exc
            box["revision"] = STATE.revision
        finally:
            event.set()

    ssa.run_in_main_thread(callback)
    if not event.wait(max(0.1, min(timeout_ms / 1000.0, 120.0))):
        with gate:
            if not state["started"]:
                state["cancelled"] = True
                raise HostError("HOST_TIMEOUT", "Sampler main thread did not start the request; it was cancelled")
        if not event.is_set():
            raise HostError(
                "HOST_TIMEOUT_IN_PROGRESS",
                "Sampler started the request but did not finish; re-read state before retrying",
            )
    if "error" in box:
        error = box["error"]
        if isinstance(error, HostError):
            raise error
        raise HostError("HOST_API_ERROR", str(error)) from error
    return box["result"], box["revision"]


def _read_exact(connection, size):
    data = bytearray()
    read = connection.recv if hasattr(connection, "recv") else connection.read
    while len(data) < size:
        chunk = read(size - len(data))
        if not chunk:
            raise HostError("CONNECTION_CLOSED", "incomplete request")
        data.extend(chunk)
    return bytes(data)


class RequestHandler(socketserver.StreamRequestHandler):
    def handle(self):
        started = time.monotonic()
        request_id = None
        try:
            size = struct.unpack(">I", _read_exact(self.connection, 4))[0]
            if size > MAX_PAYLOAD:
                raise HostError("REQUEST_TOO_LARGE", str(size))
            request = json.loads(_read_exact(self.connection, size).decode("utf-8"))
            request_id = request.get("id")
            if request.get("protocol_version") != PROTOCOL_VERSION:
                raise HostError("PROTOCOL_MISMATCH", "unsupported protocol_version")
            if not secrets.compare_digest(str(request.get("token", "")), SERVER.token):
                raise HostError("UNAUTHORIZED", "invalid session token")
            method = request.get("method")
            if method not in HANDLERS:
                raise HostError("METHOD_NOT_FOUND", str(method))
            params = request.get("params") or {}
            if not isinstance(params, dict):
                raise HostError("INVALID_REQUEST", "params must be an object")
            result, revision = _dispatch_on_main(
                method,
                params,
                request.get("expected_revision"),
                int(request.get("timeout_ms", 30000)),
            )
            response = {
                "protocol_version": PROTOCOL_VERSION,
                "id": request_id,
                "ok": True,
                "result": result,
                "revision": revision,
                "warnings": [],
            }
        except socket.timeout:
            return
        except Exception as exc:
            error = exc if isinstance(exc, HostError) else HostError("INVALID_REQUEST", str(exc))
            response = {
                "protocol_version": PROTOCOL_VERSION,
                "id": request_id,
                "ok": False,
                "error": {"code": error.code, "message": error.message},
                "revision": STATE.revision,
                "warnings": [],
            }
        response["duration_ms"] = round((time.monotonic() - started) * 1000)
        self.wfile.write(_encode_response(response))


def _encode_response(response):
    raw = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_PAYLOAD:
        response = {
            "protocol_version": PROTOCOL_VERSION,
            "id": response.get("id"),
            "ok": False,
            "error": {
                "code": "RESPONSE_TOO_LARGE",
                "message": "response exceeds 2 MiB; request fewer parameters with identifiers",
            },
            "revision": response.get("revision", STATE.revision),
            "warnings": [],
            "duration_ms": response.get("duration_ms"),
        }
        raw = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(raw)) + raw


class LocalServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def get_request(self):
        request, client_address = socketserver.TCPServer.get_request(self)
        request.settimeout(SOCKET_TIMEOUT)
        return request, client_address


class ServerController:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.server = None
        self.thread = None
        self.error = ""

    def start(self):
        if self.server is not None:
            return True
        try:
            self.server = LocalServer(("127.0.0.1", SETTINGS["port"]), RequestHandler)
            self._write_session()
            self.thread = threading.Thread(target=self.server.serve_forever, name="SamplerMCP", daemon=True)
            self.thread.start()
            self.error = ""
            print(f"Sampler MCP listening on 127.0.0.1:{SETTINGS['port']}")
            return True
        except Exception as exc:
            if self.server is not None:
                self.server.server_close()
            self.server = None
            self.thread = None
            self.error = str(exc)
            print(f"Sampler MCP failed to start: {exc}")
            return False

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.thread = None
        try:
            SESSION_FILE.unlink(missing_ok=True)
        except OSError:
            pass

    def _write_session(self):
        SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "protocol_version": PROTOCOL_VERSION,
            "host": "127.0.0.1",
            "port": SETTINGS["port"],
            "token": self.token,
            "pid": os.getpid(),
            "plugin_version": PLUGIN_VERSION,
            "allowed_roots": SETTINGS["allowed_roots"],
        }
        temporary = SESSION_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        _harden_session_file(temporary)
        os.replace(temporary, SESSION_FILE)

    def status(self):
        try:
            STATE.sync()
        except Exception:
            pass
        return {
            "status": "running" if self.server is not None else ("error" if self.error else "stopped"),
            "port": SETTINGS["port"],
            "project_path": _project_path(),
            "revision": STATE.revision,
            "error": self.error,
        }


def _harden_session_file(path):
    if os.name != "nt":
        path.chmod(0o600)
        return
    flags = subprocess.CREATE_NO_WINDOW
    identity = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=True,
        creationflags=flags,
    ).stdout
    match = re.search(r"S-\d-(?:\d+-)+\d+", identity)
    if match is None:
        raise RuntimeError("could not determine current Windows user SID")
    subprocess.run(
        [
            "icacls",
            str(path),
            "/inheritance:r",
            "/grant:r",
            f"*{match.group(0)}:F",
            "*S-1-5-18:F",
            "*S-1-5-32-544:F",
        ],
        capture_output=True,
        text=True,
        check=True,
        creationflags=flags,
    )


_previous_server = globals().get("SERVER")
if _previous_server is None:
    SERVER = ServerController()
else:
    SERVER = _previous_server
    SERVER.start = ServerController.start.__get__(SERVER)
    SERVER._write_session = ServerController._write_session.__get__(SERVER)
    if SERVER.server is not None:
        SERVER.server.RequestHandlerClass = RequestHandler
        SERVER.server.get_request = LocalServer.get_request.__get__(SERVER.server)
        SERVER._write_session()


class SamplerMCPPanel(QtQuick.QQuickItem):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._server = SERVER

    @QtCore.Slot(result="QVariantMap")
    def status(self):
        return self._server.status()

    @QtCore.Slot(result=bool)
    def start_server(self):
        return self._server.start()

    @QtCore.Slot()
    def stop_server(self):
        self._server.stop()


def register_qml_type():
    QtQml.qmlRegisterType(SamplerMCPPanel, "SamplerMCP", 1, 0, "SamplerMCP")


ssa.run_in_main_thread(register_qml_type)
SERVER.start()
