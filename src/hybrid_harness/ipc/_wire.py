"""Length-prefixed local IPC with mutual HMAC authentication and one call per session."""

import hmac
import secrets
import socket
import struct
import time
from collections.abc import Callable
from contextlib import suppress

from ..contracts import MAX_WIRE, Obj, decode, encode, identifier
from ..errors import HarnessError

HOST = "127.0.0.1"
HANDSHAKE_TIMEOUT = 4.0
RESPONSE_TIMEOUT = 120.0
_CONTROL_LIMIT = 512
_PAYLOAD_LIMIT = MAX_WIRE + 4096
_NONCE_LENGTH = 32
_TAG_LENGTH = 32
_CONTEXT = b"hybrid-harness/IPC/v1\0"
_SIZE = struct.Struct("!I")


def _auth_error() -> HarnessError:
    return HarnessError("IPC_AUTHENTICATION", "The IPC peer could not be authenticated")


def _read(sock: socket.socket, length: int, deadline: float) -> bytes:
    output = bytearray(length)
    remaining = memoryview(output)
    while remaining:
        wait = deadline - time.monotonic()
        if wait <= 0:
            raise TimeoutError
        sock.settimeout(wait)
        count = sock.recv_into(remaining)
        if not count:
            raise ConnectionError
        remaining = remaining[count:]
    return bytes(output)


def _receive(sock: socket.socket, limit: int, deadline: float) -> bytes:
    length = _frame_length(_read(sock, _SIZE.size, deadline), limit)
    return _read(sock, length, deadline)


def _frame_length(header: bytes | bytearray, limit: int) -> int:
    (length,) = _SIZE.unpack(header)
    if not 1 <= length <= limit:
        raise HarnessError("IPC_PROTOCOL", "Invalid IPC frame size")
    return length


def _send(sock: socket.socket, frame: bytes, wait: float = HANDSHAKE_TIMEOUT) -> None:
    sock.settimeout(wait)
    sock.sendall(_SIZE.pack(len(frame)) + frame)


def _tag(key: bytes, purpose: bytes, context: bytes, payload: bytes = b"") -> bytes:
    return hmac.digest(key, _CONTEXT + purpose + b"\x00" + context + payload, "sha256")


def client_auth(sock: socket.socket, project: str | None, key: bytes) -> bytes:
    hello = encode({"project": project, "nonce": secrets.token_hex(_NONCE_LENGTH)})
    _send(sock, hello)
    challenge = _receive(sock, _NONCE_LENGTH + _TAG_LENGTH, time.monotonic() + HANDSHAKE_TIMEOUT)
    if len(challenge) != _NONCE_LENGTH + _TAG_LENGTH:
        raise _auth_error()
    nonce, tag = challenge[:_NONCE_LENGTH], challenge[_NONCE_LENGTH:]
    context = hello + nonce
    if not hmac.compare_digest(tag, _tag(key, b"server", context)):
        raise _auth_error()
    return context


def _decode_hello(raw: bytes) -> str | None:
    data = decode(raw, _CONTROL_LIMIT)
    if not isinstance(data, dict) or set(data) != {"project", "nonce"}:
        raise _auth_error()
    nonce = data["nonce"]
    if not isinstance(nonce, str) or len(nonce) != 2 * _NONCE_LENGTH or any(
        digit not in "0123456789abcdef" for digit in nonce
    ):
        raise _auth_error()
    project = data["project"]
    return identifier(project) if project is not None else None


def send_message(
    sock: socket.socket, key: bytes, context: bytes, purpose: bytes, message: Obj,
    *, wait: float = HANDSHAKE_TIMEOUT,
) -> None:
    payload = encode(message)
    if len(payload) > _PAYLOAD_LIMIT:
        raise HarnessError("TOO_LARGE", "The IPC message exceeds the size limit")
    _send(sock, _tag(key, purpose, context, payload) + payload, wait)


def receive_message(
    sock: socket.socket, key: bytes, context: bytes, purpose: bytes, wait: float = HANDSHAKE_TIMEOUT,
    *, wait_for_close: bool = False,
) -> Obj:
    deadline = time.monotonic() + wait
    raw = _receive(sock, _TAG_LENGTH + _PAYLOAD_LIMIT, deadline)
    message = _decode_message(raw, key, context, purpose)
    remaining = deadline - time.monotonic()
    if wait_for_close and remaining > 0:
        # A reset or timeout after authentication leaves the complete response usable.
        with suppress(OSError):
            sock.settimeout(remaining)
            sock.recv(1)
    return message


def _decode_message(raw: bytes, key: bytes, context: bytes, purpose: bytes) -> Obj:
    tag, payload = raw[:_TAG_LENGTH], raw[_TAG_LENGTH:]
    if not hmac.compare_digest(tag, _tag(key, purpose, context, payload)):
        raise _auth_error()
    data = decode(payload, _PAYLOAD_LIMIT)
    if not isinstance(data, dict):
        raise HarnessError("IPC_PROTOCOL", "An IPC message must be an object")
    return data


class RequestReader:
    """Progress one nonblocking connection through hello and an authenticated request."""

    def __init__(self) -> None:
        self.deadline = time.monotonic() + HANDSHAKE_TIMEOUT
        self.project: str | None = None
        self.key: bytes | None = None
        self.context = b""
        self._buffer = bytearray()
        self._length: int | None = None

    def _fill(self, sock: socket.socket, length: int) -> bool:
        try:
            chunk = sock.recv(min(length - len(self._buffer), 64 * 1024))
        except BlockingIOError:
            return False
        if not chunk:
            raise ConnectionError
        self._buffer.extend(chunk)
        return len(self._buffer) == length

    def _frame(self, sock: socket.socket, limit: int) -> bytes | None:
        if self._length is None:
            if not self._fill(sock, _SIZE.size):
                return None
            self._length = _frame_length(self._buffer, limit)
            self._buffer.clear()
        if not self._fill(sock, self._length):
            return None
        frame = bytes(self._buffer)
        self._length = None
        self._buffer.clear()
        return frame

    def read(self, sock: socket.socket, key_for: Callable[[str | None], bytes]) -> Obj | None:
        if self.key is not None:
            request = self._frame(sock, _TAG_LENGTH + _PAYLOAD_LIMIT)
            return None if request is None else _decode_message(request, self.key, self.context, b"request")

        hello = self._frame(sock, _CONTROL_LIMIT)
        if hello is not None:
            self.project = _decode_hello(hello)
            self.key = key_for(self.project)
            nonce = secrets.token_bytes(_NONCE_LENGTH)
            self.context = hello + nonce
            _send(sock, nonce + _tag(self.key, b"server", self.context), wait=0)
        return None
