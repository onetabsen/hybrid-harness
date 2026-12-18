"""Authenticated loopback IPC for the local dispatcher and its clients.

Each connection has a fresh challenge and a single authenticated request and
response. The externally supplied project in the initial hello only selects a
key. Its scope is established by authenticating the hello and request together.
No credentials are transmitted. Files are private to the owner account and kept
under the runtime home. The OS account remains the trust boundary for processes
that already have access to those files.
"""

import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, suppress
from pathlib import Path
from typing import Protocol, Self

from ..contracts import TOOLS, Obj, identifier, validate
from ..errors import HarnessError
from . import _accept, _state, _wire

__all__ = ["Server", "register_project", "request"]

_PROJECT_CLIENTS = 60
_OWNER_CLIENTS = 4


class _Handler(Protocol):
    def __call__(self, project_id: str | None, method: str, params: Obj, *, owner: bool) -> Obj: ...


def register_project(home: Path, project_id: str) -> None:
    """Idempotently create a project credential from the trusted owner process."""
    project = identifier(project_id)
    _state.key_for(_state.runtime(home, create=True), project, create=True)


class Server:
    """Own the dispatch lock while the context is active and serve independent clients."""

    def __init__(self, home: Path, handler: _Handler):
        self._home = home
        self._handler = handler
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._stack = ExitStack()

    def __enter__(self) -> Self:
        if self._listener is not None:
            raise RuntimeError("The IPC server is already open")
        self._stop.clear()
        self._directory = _state.runtime(self._home, create=True)
        with ExitStack() as stack:
            stack.enter_context(_state.service_lock(self._directory))
            self._owner_key = _state.key_for(self._directory, None, create=True)
            try:
                listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind((_wire.HOST, 0))
                listener.listen(_accept.PENDING_LIMIT)
                listener.setblocking(False)
                _state.publish_endpoint(self._directory, listener.getsockname()[1])
            except OSError:
                raise HarnessError("IPC_UNAVAILABLE", "Could not open the local dispatcher endpoint") from None
            stack.callback((self._directory / "endpoint").unlink, missing_ok=True)
            self._listener = listener
            self._stack = stack.pop_all()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
        self._listener = None
        self._stack.close()

    def stop(self) -> None:
        """Stop accepting requests. Accepted operations finish before serve_forever returns."""
        self._stop.set()

    def serve_forever(self) -> None:
        listener = self._listener
        if listener is None:
            raise RuntimeError("Enter the IPC server context before serving")
        project_slots = threading.BoundedSemaphore(_PROJECT_CLIENTS)
        owner_slots = threading.BoundedSemaphore(_OWNER_CLIENTS)
        accepted = _accept.requests(listener, self._key_for, self._stop.is_set)
        with (
            ThreadPoolExecutor(_PROJECT_CLIENTS + _OWNER_CLIENTS, thread_name_prefix="hybrid-ipc") as workers,
            closing(accepted),
        ):
            for client in accepted:
                slots = owner_slots if client.project is None else project_slots
                if self._stop.is_set():
                    client.sock.close()
                    break
                if slots.acquire(blocking=False):
                    workers.submit(self._serve_client, client, slots)
                else:
                    with client.sock, suppress(OSError):
                        _wire.send_message(client.sock, client.key, client.context, b"response", {
                            "error": {"code": "IPC_BUSY", "message": "All IPC workers for this scope are busy"},
                        }, wait=0)

    def _key_for(self, project: str | None) -> bytes:
        return self._owner_key if project is None else _state.key_for(self._directory, project)

    def _serve_client(self, client: _accept.Request, slots: threading.BoundedSemaphore) -> None:
        sock = client.sock
        try:
            try:
                data = {"result": self._dispatch(client.project, client.body)}
            except HarnessError as exc:
                data = {"error": exc.as_dict()}
            except Exception:
                data = {"error": {"code": "INTERNAL_ERROR", "message": "Dispatcher operation failed"}}
            try:
                _wire.send_message(sock, client.key, client.context, b"response", data)
            except HarnessError:
                _wire.send_message(sock, client.key, client.context, b"response", {
                    "error": {"code": "INVALID_RESPONSE", "message": "Invalid or oversized dispatcher result"},
                })
        except (OSError, HarnessError):
            # Closed or stalled clients receive no further diagnostics.
            pass
        finally:
            # The client uses EOF to observe that its dispatch slot is available again.
            slots.release()
            with suppress(OSError):
                sock.close()

    def _dispatch(self, project: str | None, call: Obj) -> Obj:
        owner = project is None
        required = {"method", "params", "project"} if owner else {"method", "params"}
        if set(call) != required:
            raise HarnessError("IPC_PROTOCOL", "Unexpected IPC request fields")
        method, params = call["method"], call["params"]
        if not isinstance(method, str) or not 1 <= len(method) <= 64 or not isinstance(params, dict):
            raise HarnessError("IPC_PROTOCOL", "Expected a method and an object of arguments")
        if owner and call["project"] is not None:
            project = identifier(call["project"])
        if not owner:
            if method not in TOOLS:
                raise HarnessError("UNKNOWN_TOOL", "Unknown project operation")
            params = validate(method, params)
        result = self._handler(project, method, params, owner=owner)
        if not isinstance(result, dict):
            raise HarnessError("INVALID_RESPONSE", "Dispatcher result must be an object")
        return result


def request(home: Path, project_id: str | None, method: str, params: Obj, *, owner: bool = False) -> Obj:
    """Make one authenticated call without retrying an interrupted operation."""
    project = None if owner and project_id is None else identifier(project_id)
    directory = _state.runtime(home)
    port = _state.endpoint(directory)
    scope = None if owner else project
    key = _state.key_for(directory, scope)
    message: Obj = {"method": method, "params": params}
    if owner:
        message["project"] = project

    dispatched = False
    reply = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(_wire.HANDSHAKE_TIMEOUT)
            sock.connect((_wire.HOST, port))
            context = _wire.client_auth(sock, scope, key)
            dispatched = True
            _wire.send_message(sock, key, context, b"request", message)
            reply = _wire.receive_message(
                sock, key, context, b"response", _wire.RESPONSE_TIMEOUT, wait_for_close=True,
            )
    except OSError:
        if reply is None:
            if dispatched:
                raise HarnessError("REQUEST_INTERRUPTED", "Connection closed before the dispatcher replied") from None
            raise _state.unavailable() from None

    if set(reply) == {"result"} and isinstance(reply["result"], dict):
        return reply["result"]
    if set(reply) == {"error"}:
        error = reply["error"]
        if isinstance(error, dict) and isinstance(error.get("code"), str) and isinstance(error.get("message"), str):
            raise HarnessError(error["code"], error["message"])
    raise HarnessError("IPC_PROTOCOL", "Invalid dispatcher response")
