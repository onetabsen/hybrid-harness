"""Read and authenticate pending IPC connections without consuming dispatch workers."""

import selectors
import socket
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass

from ..contracts import Obj
from ..errors import HarnessError
from . import _wire

PENDING_LIMIT = 64


@dataclass(frozen=True)
class Request:
    sock: socket.socket
    project: str | None
    key: bytes
    context: bytes
    body: Obj


def requests(
    listener: socket.socket, key_for: Callable[[str | None], bytes], stopping: Callable[[], bool],
) -> Generator[Request, None, None]:
    pending: dict[socket.socket, _wire.RequestReader] = {}
    with selectors.DefaultSelector() as selector:
        selector.register(listener, selectors.EVENT_READ)

        def detach(sock: socket.socket) -> None:
            selector.unregister(sock)
            del pending[sock]

        try:
            while not stopping():
                now = time.monotonic()
                while pending:
                    oldest = next(iter(pending))
                    if pending[oldest].deadline > now:
                        break
                    detach(oldest)
                    oldest.close()

                try:
                    events = selector.select(0.25)
                except OSError:
                    if stopping():
                        return
                    raise
                for event, _ in events:
                    if stopping():
                        return
                    sock = event.fileobj
                    assert isinstance(sock, socket.socket)
                    if sock is listener:
                        try:
                            peer, addr = listener.accept()
                        except (BlockingIOError, ConnectionAbortedError, ConnectionResetError):
                            continue
                        except OSError:
                            if stopping():
                                return
                            raise
                        if addr[0] != _wire.HOST:
                            peer.close()
                            continue
                        if len(pending) >= PENDING_LIMIT:
                            # Leave room for a new client even while idle sockets fill the queue.
                            oldest = next(iter(pending))
                            detach(oldest)
                            oldest.close()
                        peer.setblocking(False)
                        pending[peer] = _wire.RequestReader()
                        selector.register(peer, selectors.EVENT_READ)
                        continue

                    reader = pending.get(sock)
                    if reader is None:
                        continue  # An earlier event may have evicted this connection from the queue.
                    if time.monotonic() >= reader.deadline:
                        detach(sock)
                        sock.close()
                        continue
                    try:
                        body = reader.read(sock, key_for)
                    except (OSError, HarnessError):
                        detach(sock)
                        sock.close()
                        continue
                    if body is not None:
                        assert reader.key is not None
                        detach(sock)
                        yield Request(sock, reader.project, reader.key, reader.context, body)
        finally:
            for sock in pending:
                sock.close()
