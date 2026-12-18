"""MCP stdio adapter for one authenticated project on the local dispatcher."""

import sys
from pathlib import Path

from .. import __version__, ipc
from ..contracts import MAX_WIRE, TOOLS, Obj, decode, encode, identifier, validate
from ..errors import HarnessError

__all__ = ["run"]

_LATEST = "2025-11-25"
_SUPPORTED = {"2024-11-05", "2025-03-26", "2025-06-18", _LATEST}
_LINE_LIMIT = MAX_WIRE + 8192
_DESCRIPTIONS = {
    "capabilities": "Show dispatcher health, enabled operations, limits, and providers for this project.",
    "submit_task": "Queue one task and return its identifiers without waiting for generation.",
    "submit_batch": "Validate and queue a graph of tasks as one operation.",
    "get_status": "Summarize queue, active attempts, and completion state for this project or run.",
    "list_workers": "List worker activity, timing, providers, and wait reasons for this project.",
    "get_events": "Read recent events after a cursor, optionally waiting up to the requested timeout.",
    "get_result": "Read a bounded portion of a task result and its available evidence.",
    "get_diff": "Read a bounded portion of the verified diff for a task attempt.",
    "run_tests": "Queue a test using an approved profile for the task.",
    "record_review": "Record a review for the exact base commit and patch hash.",
    "request_revision": "Request a new attempt with findings for the exact patch version.",
    "cancel_task": "Cancel a task while preserving completed work and recorded costs.",
    "get_cost": "Read project, run, or task costs and budget reservations.",
}
_IPC_FAILURES = {
    "IPC_AUTHENTICATION", "IPC_PERMISSIONS", "IPC_PROTOCOL", "PROJECT_NOT_REGISTERED",
    "REQUEST_INTERRUPTED", "SERVICE_UNAVAILABLE",
}


def _error(request_id: int | str | None, code: int, message: str) -> Obj:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _result(request_id: int | str, value: Obj) -> Obj:
    return {"jsonrpc": "2.0", "id": request_id, "result": value}


class _Session:
    def __init__(self, home: Path, project_id: str):
        self._home = home
        self._project = project_id
        self._protocol: str | None = None
        self._ready = False

    def receive(self, message: object) -> Obj | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Invalid Request")
        method = message.get("method")
        if not isinstance(method, str) or not method or set(message) - {"jsonrpc", "method", "params", "id"}:
            return _error(None, -32600, "Invalid Request")
        params = message.get("params", {})
        if "id" not in message:
            if method == "notifications/initialized" and self._protocol and isinstance(params, dict):
                self._ready = True
            return None
        request_id = message["id"]
        if type(request_id) not in {str, int}:
            return _error(None, -32600, "Invalid request ID")
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Expected an object of parameters")

        if method == "initialize":
            return self._initialize(request_id, params)
        if method == "ping":
            return _result(request_id, {})
        if not self._ready:
            return _error(request_id, -32002, "MCP session has not initialized")
        if method == "tools/list":
            if params.keys() - {"_meta"}:
                return _error(request_id, -32602, "Unexpected tools/list parameters")
            return _result(request_id, {"tools": [
                {"name": name, "description": _DESCRIPTIONS[name], "inputSchema": schema}
                for name, schema in TOOLS.items()
            ]})
        if method == "tools/call":
            return self._call_tool(request_id, params)
        return _error(request_id, -32601, "Method not found")

    def _initialize(self, request_id: int | str, params: Obj) -> Obj:
        if self._protocol is not None:
            return _error(request_id, -32600, "MCP session has already initialized")
        version = params.get("protocolVersion")
        client = params.get("clientInfo")
        if not isinstance(version, str) or not isinstance(params.get("capabilities"), dict) or not isinstance(
            client, dict
        ) or not isinstance(client.get("name"), str) or not isinstance(client.get("version"), str):
            return _error(request_id, -32602, "Invalid MCP initialization parameters")
        self._protocol = version if version in _SUPPORTED else _LATEST
        return _result(request_id, {
            "protocolVersion": self._protocol,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "hybrid-harness", "version": __version__},
        })

    def _call_tool(self, request_id: int | str, params: Obj) -> Obj:
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or set(params) - {"name", "arguments", "_meta"}:
            return _error(request_id, -32602, "Invalid tools/call parameters")
        is_error = False
        try:
            if name not in TOOLS:
                raise HarnessError("UNKNOWN_TOOL", "Unknown project operation")
            value = ipc.request(self._home, self._project, name, validate(name, arguments))
        except HarnessError as exc:
            if exc.code in _IPC_FAILURES:
                print(f"hybrid MCP: {exc.code}: {exc.message}", file=sys.stderr, flush=True)
            value = {"error": exc.as_dict()}
            is_error = True
        result: Obj = {
            "content": [{"type": "text", "text": encode(value).decode("utf-8")}],
            "isError": is_error,
        }
        if self._protocol in {"2025-06-18", _LATEST}:
            result["structuredContent"] = value
        return _result(request_id, result)


def run(home: Path, project_id: str) -> int:
    """Serve tools on stdio until the client closes it. Keep diagnostics on stderr."""
    try:
        session = _Session(home, identifier(project_id))
    except HarnessError as exc:
        print(f"hybrid MCP: {exc.code}: {exc.message}", file=sys.stderr, flush=True)
        return 2
    input_stream, output_stream = sys.stdin.buffer, sys.stdout.buffer
    try:
        while True:
            line = input_stream.readline(_LINE_LIMIT + 1)
            if not line:
                return 0
            oversized = len(line) > _LINE_LIMIT
            response: Obj | None
            if oversized:
                response = _error(None, -32700, "Parse error")
            else:
                try:
                    message = decode(line, _LINE_LIMIT)
                except HarnessError:
                    response = _error(None, -32700, "Parse error")
                else:
                    response = session.receive(message)
            if response is not None:
                output_stream.write(encode(response) + b"\n")
                output_stream.flush()
            if oversized:
                return 2
    except BrokenPipeError:
        return 0
