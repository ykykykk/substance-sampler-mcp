import importlib.util
import json
import os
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

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):
        if value == self.fail_value:
            raise RuntimeError("rejected by fake host")
        self._value = value


class FakeLayer:
    def __init__(self, parameters):
        self.name = "Material"
        self.type = "material"
        self.position = 0
        self.parameters = parameters


class FakeAsset:
    name = "Selected"
    type = "material"

    def __init__(self):
        self.parameters = [FakeParameter("$randomseed", 1), FakeParameter("unstable", 2, 999)]

    def get_layers(self):
        # Sampler returns fresh Python wrappers for the same underlying layers.
        return [FakeLayer(self.parameters)]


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
            sampler.get_project_path = lambda: project["path"]
            sampler.save_project = lambda: True
            sampler.save_project_as = lambda path: project.update(path=path) is None
            sampler.run_in_main_thread = lambda callback: callback()
            sampler.wait_for_computation = lambda: None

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
