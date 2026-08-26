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
PLUGIN_VERSION = "0.1.10"
MAX_PAYLOAD = 2 * 1024 * 1024
SOCKET_TIMEOUT = 5.0
PLUGIN_DIR = Path(__file__).resolve().parent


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
    return repr(value)


def _project_path():
    try:
        return ssa.get_project_path() or ""
    except Exception:
        return ""


def _validate_save_path(raw_path):
    if raw_path.startswith(("\\\\", "//")):
        raise HostError("PATH_DENIED", "UNC paths are disabled")
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise HostError("INVALID_PATH", "project path must be absolute")
    path = candidate.resolve(strict=False)
    if path.suffix.lower() != ".ssa":
        raise HostError("INVALID_PATH", "project path must end in .ssa")
    roots = [Path(root) for root in SETTINGS["allowed_roots"]]
    if not roots or not any(path.is_relative_to(root) for root in roots):
        raise HostError("PATH_DENIED", "path is outside allowed_roots")
    return path


class HostState:
    def __init__(self):
        self.revision = 0
        self.signature = None
        self.layers = {}
        self.layer_refs = {}

    def sync(self):
        asset = ssa.get_selected_asset()
        layers = list(asset.get_layers()) if asset is not None else []
        asset_key = None if asset is None else (str(_json_value(asset.name)), str(_json_value(asset.type)))
        signature = (
            _project_path(),
            asset_key,
            tuple(self.layer_key(layer, index) for index, layer in enumerate(layers)),
        )
        if signature != self.signature:
            self.signature = signature
            self.revision += 1
            self.layers.clear()
            self.layer_refs.clear()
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


STATE = HostState()


def _parameter_info(parameter):
    fields = ("identifier", "label", "type", "widget_type", "min_value", "max_value", "default_value", "value", "visible")
    result = {}
    for field in fields:
        try:
            result[field] = _json_value(getattr(parameter, field))
        except Exception as exc:
            result[field] = {"error": str(exc)}
    return result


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
    if isinstance(current, tuple) and isinstance(raw, list):
        return tuple(raw)
    if isinstance(current, list) and isinstance(raw, list):
        return raw
    raise HostError("UNSUPPORTED_PARAMETER_TYPE", f"cannot safely set {type(current).__name__}")


def _prepare_patch(layer, values, expected_values=None):
    parameters = {parameter.identifier: parameter for parameter in layer.parameters}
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
    asset, layers = STATE.sync()

    if method == "system.status":
        return {
            "plugin_version": PLUGIN_VERSION,
            "project_path": _project_path(),
            "selected_asset": getattr(asset, "name", None) if asset is not None else None,
            "layer_count": len(layers),
        }
    if method == "system.capabilities":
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
                )
            },
            "arbitrary_python": False,
        }
    if method == "asset.get_selected":
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        return {
            "name": _json_value(asset.name),
            "type": _json_value(asset.type),
            "project_path": _project_path(),
            "layer_count": len(layers),
        }
    if method == "layer.list":
        if asset is None:
            raise HostError("NO_SELECTED_ASSET", "select an asset in Sampler")
        return {
            "layers": [
                {
                    "layer_ref": STATE.ref_for(layer, index),
                    "name": _json_value(layer.name),
                    "type": _json_value(layer.type),
                    "position": _json_value(layer.position),
                    "index": index,
                }
                for index, layer in enumerate(layers)
            ]
        }
    if method == "layer.get_parameters":
        layer = STATE.resolve_layer(params.get("layer_ref"))
        identifiers = params.get("identifiers")
        if identifiers is not None and (
            not isinstance(identifiers, list) or any(not isinstance(item, str) for item in identifiers)
        ):
            raise HostError("INVALID_PARAMETER", "identifiers must be a list of strings")
        selected = [
            parameter
            for parameter in layer.parameters
            if (identifiers is None or parameter.identifier in identifiers)
            and (not params.get("visible_only") or bool(getattr(parameter, "visible", False)))
        ]
        return {"layer_ref": params["layer_ref"], "parameters": [_parameter_info(p) for p in selected]}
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
        changes, current_values = _prepare_patch(
            layer,
            values,
            expected_values,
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
    "asset.get_selected",
    "layer.list",
    "layer.get_parameters",
    "layer.set_parameters",
    "layer.randomize_seeds",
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
