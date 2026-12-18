from contextlib import contextmanager
from threading import Thread

import pytest

from hybrid_harness.ipc import Server


@pytest.fixture
def serving():
    @contextmanager
    def running(home, handler):
        with Server(home, handler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield server
            finally:
                server.stop()
                worker.join(timeout=8)
                assert not worker.is_alive()

    return running
