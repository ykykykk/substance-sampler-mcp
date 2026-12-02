from __future__ import annotations

import json
import os
import socket
import struct
import time
import uuid
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
MAX_PAYLOAD = 2 * 1024 * 1024
RETRY_DELAYS = (0.1, 0.5, 1.0)
RETRYABLE_ERRORS = {"SAMPLER_NOT_RUNNING", "INVALID_SESSION", "SAMPLER_UNREACHABLE", "CONNECTION_CLOSED", "UNAUTHORIZED"}
READ_ONLY_METHODS = {
    "system.status",
    "system.capabilities",
    "system.api_catalog",
    "system.wait_for_computation",
    "system.clear_render_cache",
    "project.list_assets",
    "asset.get_selected",
    "layer.list",
    "layer.get_parameters",
    "resource.search",
    "resource.get_preset",
    "export.list_presets",
}


class BridgeError(RuntimeError):
    """A connection, protocol, or Sampler host error."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def default_session_file() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "SubstanceSamplerMCP" / "session.json"


def encode_frame(payload: dict[str, Any]) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_PAYLOAD:
        raise BridgeError("REQUEST_TOO_LARGE", f"payload exceeds {MAX_PAYLOAD} bytes")
    return struct.pack(">I", len(raw)) + raw


def _read_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise BridgeError("CONNECTION_CLOSED", "Sampler closed the connection")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(sock: socket.socket) -> dict[str, Any]:
    size = struct.unpack(">I", _read_exact(sock, 4))[0]
    if size > MAX_PAYLOAD:
        raise BridgeError("RESPONSE_TOO_LARGE", f"payload exceeds {MAX_PAYLOAD} bytes")
    try:
        value = json.loads(_read_exact(sock, size).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BridgeError("INVALID_RESPONSE", str(exc)) from exc
    if not isinstance(value, dict):
        raise BridgeError("INVALID_RESPONSE", "response must be a JSON object")
    return value


class SamplerClient:
    def __init__(self, session_file: Path | None = None, timeout: float = 30.0):
        self.session_file = session_file or default_session_file()
        self.timeout = timeout

    def session(self) -> dict[str, Any]:
        try:
            value = json.loads(self.session_file.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise BridgeError(
                "SAMPLER_NOT_RUNNING",
                f"session file not found: {self.session_file}; enable the Sampler MCP plugin",
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise BridgeError("INVALID_SESSION", str(exc)) from exc
        if not isinstance(value, dict) or not isinstance(value.get("token"), str):
            raise BridgeError("INVALID_SESSION", "session file has no token")
        if value.get("host") != "127.0.0.1":
            raise BridgeError("INVALID_SESSION", "only 127.0.0.1 is allowed")
        return value

    def _validate_path(self, path: str, *, label: str, must_exist: bool = False, directory: bool = False) -> Path:
        session = self.session()
        candidate = Path(path).expanduser()
        if str(candidate).startswith(("\\\\", "//")):
            raise BridgeError("PATH_DENIED", "UNC paths are disabled")
        if not candidate.is_absolute():
            raise BridgeError("INVALID_PATH", f"{label} must be absolute")
        resolved = candidate.resolve(strict=False)
        roots = [Path(root).resolve(strict=False) for root in session.get("allowed_roots", [])]
        if not roots or not any(resolved.is_relative_to(root) for root in roots):
            raise BridgeError("PATH_DENIED", f"path is outside allowed_roots: {resolved}")
        if must_exist and not resolved.exists():
            raise BridgeError("PATH_NOT_FOUND", str(resolved))
        if resolved.exists() and not (resolved.is_dir() if directory else resolved.is_file()):
            expected = "directory" if directory else "file"
            raise BridgeError("INVALID_PATH", f"{label} must be a {expected}: {resolved}")
        return resolved

    def validate_save_path(self, path: str) -> str:
        resolved = self._validate_path(path, label="project path")
        if resolved.suffix.lower() != ".ssa":
            raise BridgeError("INVALID_PATH", "project path must end in .ssa")
        return str(resolved)

    def validate_input_file(self, path: str) -> str:
        return str(self._validate_path(path, label="input path", must_exist=True))

    def validate_output_directory(self, path: str) -> str:
        return str(self._validate_path(path, label="output path", directory=True))

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        expected_revision: int | None = None,
        timeout_ms: int = 30_000,
    ) -> dict[str, Any]:
        retry_safe = method in READ_ONLY_METHODS or (
            method in {"layer.set_parameters", "layer.randomize_seeds"} and (params or {}).get("dry_run") is True
        )
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                return self._call_once(method, params, expected_revision, timeout_ms)
            except BridgeError as exc:
                if not retry_safe or exc.code not in RETRYABLE_ERRORS or attempt == len(RETRY_DELAYS):
                    raise
                time.sleep(RETRY_DELAYS[attempt])
        raise AssertionError("unreachable")

    def _call_once(
        self,
        method: str,
        params: dict[str, Any] | None,
        expected_revision: int | None,
        timeout_ms: int,
    ) -> dict[str, Any]:
        session = self.session()
        request_id = str(uuid.uuid4())
        request: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "id": request_id,
            "token": session["token"],
            "method": method,
            "params": params or {},
            "timeout_ms": timeout_ms,
        }
        if expected_revision is not None:
            request["expected_revision"] = expected_revision

        try:
            with socket.create_connection(
                (session["host"], int(session["port"])),
                timeout=min(self.timeout, timeout_ms / 1000),
            ) as sock:
                sock.settimeout(timeout_ms / 1000)
                sock.sendall(encode_frame(request))
                response = read_frame(sock)
        except BridgeError:
            raise
        except (OSError, ValueError) as exc:
            raise BridgeError("SAMPLER_UNREACHABLE", str(exc)) from exc

        if response.get("protocol_version") != PROTOCOL_VERSION or response.get("id") != request_id:
            raise BridgeError("INVALID_RESPONSE", "protocol version or request id mismatch")
        if not response.get("ok"):
            error = response.get("error") or {}
            raise BridgeError(str(error.get("code", "HOST_ERROR")), str(error.get("message", "unknown error")))

        result = response.get("result")
        output = dict(result) if isinstance(result, dict) else {"value": result}
        output["revision"] = response.get("revision")
        if response.get("warnings"):
            output["warnings"] = response["warnings"]
        return output
