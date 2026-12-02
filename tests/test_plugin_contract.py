import importlib.util
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path


class FakeParameter:
    def __init__(self, identifier, value, fail_value=None):
        self.identifier = identifier
        self.label = identifier
        self.type = "integer"
        self.widget_type = "slider"
        self.min_value = 0
        self.max_value = 10_000
        self.default_value = value
        self.visible = True
        self._value = value
        self.fail_value = fail_value
        self.expose_calls = []

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):
        if value == self.fail_value:
            raise RuntimeError("rejected by fake host")
        self._value = value

    def expose(self, **kwargs):
        self.expose_calls.append(kwargs)


class FakeLayer:
    def __init__(self, parameters):
        self.name = "Material"
        self.type = "material"
        self.position = 0
        self.parameters = parameters
        self.applied_channels = []
        self.blend_applied_channels = []
        self.blend_mode = None
        self.blend_parameters = []
        self.image_names = []
        self.output_usages = []
        self.presets = ["Default"]


class FakeAsset:
    name = "Selected"
    type = "material"
    material_model = types.SimpleNamespace(name="openpbr")
    document_resolution = (2048, 2048)

    def __init__(self):
        self.parameters = [FakeParameter("$randomseed", 1), FakeParameter("unstable", 2, 999)]
        self.import_calls = []
        self.legacy_export_calls = []
        self.layer_reads = 0
        self.metadata = types.SimpleNamespace(
            name="Selected",
            author="",
            category="",
            description="",
            physical_size=(0.0, 0.0, 0.0),
            tags=[],
            custom_metadata={},
        )
        self.resource = FakeResource("Selected")

    def get_layers(self):
        # Sampler returns fresh Python wrappers for the same underlying layers.
        self.layer_reads += 1
        return [FakeLayer(self.parameters)]

    def import_images(self, paths, position, import_option, insert_above=False, **kwargs):
        self.import_calls.append(("images", paths, position, import_option, insert_above, kwargs))
        return FakeLayer([])

    def import_textures(self, textures, position, insert_above=True, **kwargs):
        self.import_calls.append(("textures", textures, position, insert_above, kwargs))
        return FakeLayer([])

    def export_material(self, **kwargs):
        output = Path(kwargs["path"])
        output.mkdir(parents=True, exist_ok=True)
        exported = output / f'{kwargs["name"] or self.name}_basecolor.{kwargs["format"].name}'
        exported.write_bytes(b"exported")
        return str(output)

    def export(self, width, height, path, **kwargs):
        self.legacy_export_calls.append((width, height, kwargs))
        output = Path(path)
        output.mkdir(parents=True, exist_ok=True)
        exported = output / f'{kwargs["name"] or self.name}_legacy.{kwargs["format"].name}'
        exported.write_bytes(b"exported")
        return str(output)


class FakeResource:
    def __init__(self, name):
        self.name = name


class FakeExportController:
    def wait_for(self, _timeout):
        return types.SimpleNamespace(name="no_timeout")


class FakeUsage:
    def __init__(self, value):
        self.id = value
        self.label = value


class FakeImageResolutionOptions:
    def __init__(self, **kwargs):
        self.options = kwargs


class PluginContractTests(unittest.TestCase):
    def test_revision_patch_rollback_and_stale_refs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = Path(__file__).parents[1] / "sampler_plugin" / "SamplerMCP" / "SamplerMCP.py"
            plugin_dir = root / "SamplerMCP"
            plugin_dir.mkdir()
            shutil.copy2(source, plugin_dir / "SamplerMCP.py")
            (plugin_dir / "settings.json").write_text(
                json.dumps({"port": 0, "allowed_roots": ["$DOCUMENTS"]}), encoding="utf-8"
            )

            asset = FakeAsset()
            project = {"path": ""}
            sampler = types.ModuleType("substance_sampler")
            sampler.get_selected_asset = lambda: asset
            sampler.get_project_assets = lambda: [asset]
            sampler.get_project_path = lambda: project["path"]
            sampler.save_project = lambda: True
            sampler.save_project_as = lambda path: project.update(path=path) is None
            sampler.run_in_main_thread = lambda callback: callback()
            sampler.wait_for_computation = lambda: None
            sampler.get_export_presets = lambda query="": [FakeResource("PBR Metallic Roughness")]
            sampler.import_resources = lambda path: [FakeResource(Path(path).stem)]
            sampler.ImageImportOption = types.SimpleNamespace(
                image_to_material_B2M="b2m",
                image_to_material_AI_powered="ai",
                multiangle_to_material="multiangle",
                use_as_bitmap="bitmap",
                as_channels="channels",
                HDR_merge="hdr",
            )
            sampler.ImageImportResolutionPolicy = types.SimpleNamespace(forced="forced", image_driven="image_driven")
            sampler.ImageResolutionOptions = FakeImageResolutionOptions
            sampler.Usage = FakeUsage
            sampler.MaterialExportFormat = types.SimpleNamespace(
                **{name: types.SimpleNamespace(name=name) for name in ("sbsar", "sbs", "exr", "png", "jpg", "tga", "tif")}
            )
            sampler.ExportFormat = types.SimpleNamespace(png=types.SimpleNamespace(name="png"))
            sampler.MaterialType = types.SimpleNamespace(standard="standard", decal="decal", atlas="atlas")
            sampler.ExportController = FakeExportController

            def slot(*_args, **_kwargs):
                return lambda function: function

            class StandardPaths:
                class StandardLocation:
                    DocumentsLocation = 0

                @staticmethod
                def writableLocation(_location):
                    return str(root)

            qt_core = types.SimpleNamespace(Slot=slot, QStandardPaths=StandardPaths)
            qt_qml = types.SimpleNamespace(qmlRegisterType=lambda *_args: None)
            qt_quick = types.SimpleNamespace(QQuickItem=object)
            pyside = types.ModuleType("PySide6")
            pyside.QtCore, pyside.QtQml, pyside.QtQuick = qt_core, qt_qml, qt_quick

            old_local_app_data = os.environ.get("LOCALAPPDATA")
            os.environ["LOCALAPPDATA"] = str(root)
            sys.modules["substance_sampler"] = sampler
            sys.modules["PySide6"] = pyside
            try:
                spec = importlib.util.spec_from_file_location("sampler_mcp_contract", plugin_dir / "SamplerMCP.py")
                plugin = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(plugin)

                server_source = (Path(__file__).parents[1] / "src" / "substance_sampler_mcp" / "server.py").read_text(
                    encoding="utf-8"
                )
                public_methods = set(re.findall(r'_call\(\s*"([a-z_.]+)"', server_source))
                self.assertTrue(public_methods <= plugin.HANDLERS, sorted(public_methods - plugin.HANDLERS))

                original_server = plugin.SERVER
                spec.loader.exec_module(plugin)
                self.assertIs(plugin.SERVER, original_server)
                self.assertIs(plugin.SERVER.server.RequestHandlerClass, plugin.RequestHandler)
                self.assertIs(plugin.SERVER.server.get_request.__func__, plugin.LocalServer.get_request)
                self.assertIs(plugin.SERVER._write_session.__func__, plugin.ServerController._write_session)

                plugin.SOCKET_TIMEOUT = 0.05
                if os.name == "nt":
                    acl = subprocess.run(
                        ["icacls", str(plugin.SESSION_FILE)], capture_output=True, text=True, check=True
                    ).stdout
                    self.assertNotIn("CodexSandboxUsers", acl)

                original_max_payload = plugin.MAX_PAYLOAD
                plugin.MAX_PAYLOAD = 512
                try:
                    framed = plugin._encode_response(
                        {
                            "protocol_version": 1,
                            "id": "large",
                            "ok": True,
                            "result": {"data": "x" * 2000},
                            "revision": 1,
                            "warnings": [],
                            "duration_ms": 1,
                        }
                    )
                    size = struct.unpack(">I", framed[:4])[0]
                    limited = json.loads(framed[4 : 4 + size])
                    self.assertEqual(limited["error"]["code"], "RESPONSE_TOO_LARGE")
                finally:
                    plugin.MAX_PAYLOAD = original_max_payload

                with socket.create_connection(plugin.SERVER.server.server_address, timeout=1) as connection:
                    connection.settimeout(1)
                    connection.sendall(b"\x00")
                    self.assertEqual(connection.recv(1), b"")

                listed = plugin._handle("layer.list", {}, None)
                revision = plugin.STATE.revision
                layer_ref = listed["layers"][0]["layer_ref"]
                self.assertEqual(plugin._handle("system.status", {}, None)["layer_count"], 1)
                self.assertEqual(plugin.STATE.revision, revision)
                layer_reads = asset.layer_reads
                plugin._handle("system.api_catalog", {}, None)
                plugin._handle("system.capabilities", {}, None)
                self.assertEqual(asset.layer_reads, layer_reads)
                planned = plugin._handle(
                    "layer.set_parameters",
                    {"layer_ref": layer_ref, "parameters": {"$randomseed": 7}, "dry_run": True},
                    revision,
                )
                self.assertEqual(planned["changed"]["$randomseed"], {"before": 1, "after": 7})
                self.assertEqual(planned["expected_values"], {"$randomseed": 1})
                self.assertEqual(asset.parameters[0].value, 1)

                queued = []
                sampler.run_in_main_thread = queued.append
                with self.assertRaises(plugin.HostError) as timeout:
                    plugin._dispatch_on_main(
                        "layer.set_parameters",
                        {
                            "layer_ref": layer_ref,
                            "parameters": {"$randomseed": 8},
                            "expected_values": {"$randomseed": 1},
                        },
                        revision,
                        1,
                    )
                self.assertEqual(timeout.exception.code, "HOST_TIMEOUT")
                queued.pop()()
                self.assertEqual(asset.parameters[0].value, 1)
                sampler.run_in_main_thread = lambda callback: callback()

                with self.assertRaises(plugin.HostError):
                    plugin._handle(
                        "layer.set_parameters",
                        {
                            "layer_ref": layer_ref,
                            "parameters": {"$randomseed": 7, "unstable": 999},
                            "expected_values": {"$randomseed": 1, "unstable": 2},
                        },
                        revision,
                    )
                self.assertEqual([p.value for p in asset.parameters], [1, 2])

                asset.parameters[0].value = 3
                with self.assertRaisesRegex(plugin.HostError, "randomseed") as conflict:
                    plugin._handle(
                        "layer.set_parameters",
                        {
                            "layer_ref": layer_ref,
                            "parameters": {"$randomseed": 7},
                            "expected_values": planned["expected_values"],
                        },
                        revision,
                    )
                self.assertEqual(conflict.exception.code, "PARAMETER_CONFLICT")
                self.assertEqual(asset.parameters[0].value, 3)

                replanned = plugin._handle(
                    "layer.set_parameters",
                    {"layer_ref": layer_ref, "parameters": {"$randomseed": 7}, "dry_run": True},
                    revision,
                )
                plugin._handle(
                    "layer.set_parameters",
                    {
                        "layer_ref": layer_ref,
                        "parameters": {"$randomseed": 7},
                        "expected_values": replanned["expected_values"],
                    },
                    revision,
                )
                self.assertEqual(asset.parameters[0].value, 7)
                with self.assertRaises(plugin.HostError):
                    plugin._handle("layer.get_parameters", {"layer_ref": layer_ref}, None)

                revision = plugin.STATE.revision
                seed_plan = plugin._handle(
                    "layer.randomize_seeds",
                    {"seed_start": 10, "dry_run": True},
                    revision,
                )
                self.assertEqual(seed_plan["expected_values"], {"0:$randomseed": 7})
                self.assertEqual(seed_plan["changed"]["0:$randomseed"], {"before": 7, "after": 10})
                with self.assertRaises(plugin.HostError) as conflict:
                    plugin._handle(
                        "layer.randomize_seeds",
                        {"seed_start": 10, "expected_values": {"0:$randomseed": 999}},
                        revision,
                    )
                self.assertEqual(conflict.exception.code, "PARAMETER_CONFLICT")
                self.assertEqual(asset.parameters[0].value, 7)
                with self.assertRaises(plugin.HostError) as invalid_seed:
                    plugin._handle("layer.randomize_seeds", {"seed_start": True, "dry_run": True}, revision)
                self.assertEqual(invalid_seed.exception.code, "INVALID_PARAMETER")

                plugin._handle(
                    "layer.randomize_seeds",
                    {"seed_start": 10, "expected_values": seed_plan["expected_values"]},
                    revision,
                )
                self.assertEqual(asset.parameters[0].value, 10)

                source = root / "source.png"
                source.write_bytes(b"image")
                revision = plugin.STATE.revision
                imported = plugin._handle(
                    "asset.import_images",
                    {"paths": [str(source)], "import_option": "use_as_bitmap", "position": 0},
                    revision,
                )
                self.assertTrue(imported["imported"])
                self.assertEqual(asset.import_calls[-1][0], "images")

                revision = plugin.STATE.revision
                textures = plugin._handle(
                    "asset.import_textures",
                    {"textures": {"basecolor": str(source)}, "position": 0},
                    revision,
                )
                self.assertTrue(textures["imported"])
                self.assertEqual(asset.import_calls[-1][0], "textures")

                presets = plugin._handle("export.list_presets", {"query": "PBR"}, None)
                self.assertEqual([item["name"] for item in presets["presets"]], ["PBR Metallic Roughness"])
                repeated_presets = plugin._handle("export.list_presets", {"query": "PBR"}, None)
                self.assertEqual(
                    repeated_presets["presets"][0]["resource_ref"], presets["presets"][0]["resource_ref"]
                )
                duplicate_resources = [FakeResource("Same"), FakeResource("Same")]
                duplicate_refs = [item["resource_ref"] for item in plugin._resource_infos(duplicate_resources, "material")]
                self.assertEqual(len(set(duplicate_refs)), 2)
                self.assertEqual(
                    duplicate_refs,
                    [item["resource_ref"] for item in plugin._resource_infos(duplicate_resources, "material")],
                )

                revision = plugin.STATE.revision
                exported = plugin._handle(
                    "asset.export_material",
                    {"output_dir": str(root / "exports"), "name": "sample", "format": "png"},
                    revision,
                )
                self.assertTrue(exported["exported"])
                self.assertEqual(len(exported["files"]), 1)

                legacy = plugin._handle(
                    "asset.export_legacy",
                    {
                        "output_dir": str(root / "exports"),
                        "name": "sample",
                        "format": "png",
                        "preset": "PBR Metallic Roughness",
                    },
                    revision,
                )
                self.assertTrue(legacy["exported"])
                self.assertEqual(asset.legacy_export_calls[-1][2]["preset"].name, "PBR Metallic Roughness")

                resource = root / "material.sbsar"
                resource.write_bytes(b"resource")
                revision = plugin.STATE.revision
                imported_resource = plugin._handle(
                    "resource.import", {"path": str(resource)}, revision
                )
                self.assertEqual(imported_resource["resources"], ["material"])

                listed = plugin._handle("layer.list", {}, None)
                plugin._handle(
                    "parameter.action",
                    {
                        "layer_ref": listed["layers"][0]["layer_ref"],
                        "parameter_key": "$randomseed",
                        "action": "expose",
                        "exposed_label": "Seed",
                        "exposed_group": "Variation",
                    },
                    plugin.STATE.revision,
                )
                self.assertEqual(
                    asset.parameters[0].expose_calls[-1],
                    {"exposed_label": "Seed", "exposed_group": "Variation"},
                )
            finally:
                if "plugin" in locals():
                    plugin.SERVER.stop()
                if old_local_app_data is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old_local_app_data
                sys.modules.pop("substance_sampler", None)
                sys.modules.pop("PySide6", None)


if __name__ == "__main__":
    unittest.main()
