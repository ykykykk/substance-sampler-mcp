import asyncio
import json
import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError
from substance_sampler_mcp.bridge import BridgeError, SamplerClient, encode_frame, read_frame
from substance_sampler_mcp import server


class BridgeTests(unittest.TestCase):
    def test_read_only_calls_retry_transient_disconnects(self):
        client = SamplerClient()
        transient = BridgeError("SAMPLER_UNREACHABLE", "reloading")
        with (
            patch.object(client, "_call_once", side_effect=[transient, {"reachable": True}]) as call,
            patch("substance_sampler_mcp.bridge.time.sleep"),
        ):
            self.assertEqual(client.call("system.status"), {"reachable": True})
            self.assertEqual(call.call_count, 2)

        with patch.object(client, "_call_once", side_effect=transient) as call:
            with self.assertRaises(BridgeError):
                client.call("project.save")
            self.assertEqual(call.call_count, 1)

    def test_mcp_surface_registers_full_sampler_api(self):
        tools = asyncio.run(server.mcp.list_tools())
        names = {tool.name for tool in tools}
        self.assertEqual(len(names), 43)
        self.assertTrue(
            {
                "sampler_create_project",
                "sampler_create_asset",
                "sampler_search_resources",
                "sampler_insert_resource_layer",
                "sampler_set_layer_channels",
                "sampler_parameter_action",
                "sampler_set_texture_generator_parameter",
                "sampler_import_images",
                "sampler_export_material",
                "sampler_export_asset_legacy",
            }
            <= names
        )

    def test_bridge_errors_are_expected_tool_errors(self):
        with patch.object(server.client, "call", side_effect=BridgeError("REVISION_CONFLICT", "stale")):
            with self.assertRaises(ToolError):
                asyncio.run(server._call("layer.set_parameters"))

    def test_frame_round_trip(self):
        left, right = socket.socketpair()
        try:
            left.sendall(encode_frame({"text": "材质", "value": 42}))
            self.assertEqual(read_frame(right), {"text": "材质", "value": 42})
        finally:
            left.close()
            right.close()

    def test_client_call_and_path_policy(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def serve():
            connection, _ = listener.accept()
            with connection:
                request = read_frame(connection)
                response = {
                    "protocol_version": 1,
                    "id": request["id"],
                    "ok": True,
                    "result": {"reachable": True},
                    "revision": 7,
                    "warnings": [],
                }
                connection.sendall(encode_frame(response))
            listener.close()

        thread = threading.Thread(target=serve)
        thread.start()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "session.json"
            session.write_text(
                json.dumps({"host": "127.0.0.1", "port": port, "token": "secret", "allowed_roots": [str(root)]}),
                encoding="utf-8",
            )
            client = SamplerClient(session)
            self.assertEqual(client.call("system.status"), {"reachable": True, "revision": 7})
            self.assertEqual(client.validate_save_path(str(root / "copy.ssa")), str((root / "copy.ssa").resolve()))
            source = root / "source.png"
            source.write_bytes(b"image")
            self.assertEqual(client.validate_input_file(str(source)), str(source.resolve()))
            self.assertEqual(
                client.validate_output_directory(str(root / "exports")), str((root / "exports").resolve())
            )
            with self.assertRaisesRegex(BridgeError, "absolute"):
                client.validate_save_path("relative.ssa")
            with self.assertRaises(BridgeError):
                client.validate_save_path(str(root.parent / "outside.ssa"))
            with self.assertRaises(BridgeError):
                client.validate_input_file(str(root / "missing.png"))
        thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
