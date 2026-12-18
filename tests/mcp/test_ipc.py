import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, get_ident

import pytest

from hybrid_harness import ipc
from hybrid_harness.errors import HarnessError
from hybrid_harness.ipc import _state, _wire


def _echo(project_id, method, params, *, owner):
    return {"project": project_id, "method": method, "params": params, "owner": owner}


def test_dispatch_lock_registration_and_restart(tmp_path, serving):
    home = tmp_path / "Диспетчер IPC"
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: ipc.register_project(home, "Project-A"), range(32)))
    ipc.register_project(home, "project-a")
    directory = _state.runtime(home)
    assert _state.key_for(directory, "Project-A") != _state.key_for(directory, "project-a")

    def handler(project_id, method, params, *, owner):
        if owner and method == "stop":
            active.stop()
            return {"status": "stopping"}
        return _echo(project_id, method, params, owner=owner)

    for _ in range(2):
        with serving(home, handler) as active:
            with pytest.raises(HarnessError) as error, ipc.Server(home, _echo):
                pytest.fail("The duplicate dispatcher acquired the lock")
            assert error.value.code == "SERVICE_RUNNING"
            result = ipc.request(home, "Project-A", "get_status", {})
            assert result == {"project": "Project-A", "method": "get_status", "params": {}, "owner": False}
            owner_result = ipc.request(home, "project-a", "init", {"owner_arg": 42}, owner=True)
            assert owner_result == {"project": "project-a", "method": "init", "params": {"owner_arg": 42},
                                    "owner": True}
            assert ipc.request(home, None, "diagnostic", {}, owner=True)["project"] is None
            assert ipc.request(home, None, "stop", {}, owner=True) == {"status": "stopping"}
        with pytest.raises(HarnessError) as stopped:
            ipc.request(home, "project-a", "get_status", {})
        assert stopped.value.code == "SERVICE_UNAVAILABLE"


def test_project_credentials_cannot_change_wire_scope_or_replay(tmp_path, serving):
    home = tmp_path / "home"
    for project in ("demo-a", "demo-b"):
        ipc.register_project(home, project)

    invocations = []

    def handler(project_id, method, params, *, owner):
        invocations.append((project_id, method, owner))
        return _echo(project_id, method, params, owner=owner)

    with serving(home, handler):
        directory = _state.runtime(home)
        addr = (_wire.HOST, _state.endpoint(directory))
        key = _state.key_for(directory, "demo-a")
        for scope in ("demo-b", None):
            with socket.create_connection(addr, timeout=2) as raw, pytest.raises(HarnessError) as forged:
                _wire.client_auth(raw, scope, key)
            assert forged.value.code == "IPC_AUTHENTICATION"

        for message, code in (
            ({"method": "init", "params": {}}, "UNKNOWN_TOOL"),
            ({"method": "profile_add", "params": {"profile": {"cases": [673491521]}, "apply": True}},
             "UNKNOWN_TOOL"),
            ({"method": "get_status", "params": {}, "owner": True}, "IPC_PROTOCOL"),
            ({"method": "get_status", "params": {}, "project": "demo-b"}, "IPC_PROTOCOL"),
            ({"method": "get_status", "params": {"project_id": "demo-b"}}, "INVALID_ARGUMENT"),
        ):
            with socket.create_connection(addr, timeout=2) as raw:
                context = _wire.client_auth(raw, "demo-a", key)
                _wire.send_message(raw, key, context, b"request", message)
                assert _wire.receive_message(raw, key, context, b"response")["error"]["code"] == code

        with socket.create_connection(addr, timeout=2) as raw:
            _wire.client_auth(raw, "demo-a", key)
            _wire.send_message(raw, key, context, b"request", {"method": "get_status", "params": {}})
            assert raw.recv(1) == b""

        assert invocations == []
        assert ipc.request(home, "demo-a", "get_status", {})["project"] == "demo-a"
        assert invocations == [("demo-a", "get_status", False)]


@pytest.mark.parametrize("stage", ["hello-header", "request-body"])
def test_incomplete_frame_expires_on_acceptance_deadline(tmp_path, serving, monkeypatch, stage):
    monkeypatch.setattr(_wire, "HANDSHAKE_TIMEOUT", 0.75)
    home = tmp_path / "home"
    ipc.register_project(home, "demo-a")
    with serving(home, _echo):
        directory = _state.runtime(home)
        addr = (_wire.HOST, _state.endpoint(directory))
        with socket.create_connection(addr, timeout=3) as raw:
            if stage == "request-body":
                _wire.client_auth(raw, "demo-a", _state.key_for(directory, "demo-a"))
                raw.sendall((48).to_bytes(4, "big") + b"incomplete")
            else:
                raw.sendall(b"\x00\x00")
            raw.settimeout(3)
            assert raw.recv(1) == b""
        assert ipc.request(home, "demo-a", "get_status", {})["project"] == "demo-a"


def test_project_dispatch_limit_preserves_owner_access_and_drains_accepted_calls(tmp_path, serving, monkeypatch):
    monkeypatch.setattr(ipc, "_PROJECT_CLIENTS", 2)
    monkeypatch.setattr(ipc, "_OWNER_CLIENTS", 1)
    home = tmp_path / "home"
    ipc.register_project(home, "demo-a")
    entered, release = Barrier(3), Event()
    sending = Event()
    original_send = _wire.send_message

    def send_message(sock, key, context, purpose, message, **kwargs):
        if purpose == b"response" and message.get("result", {}).get("params", {}).get("timeout") == 4:
            sending.set()
            assert release.wait(5)
        original_send(sock, key, context, purpose, message, **kwargs)

    def handler(project, method, params, *, owner):
        if method == "get_events":
            entered.wait(timeout=5)
            if params["timeout"] == 5:
                assert release.wait(5)
        if owner and method == "stop":
            server.stop()
        return _echo(project, method, params, owner=owner)

    monkeypatch.setattr(_wire, "send_message", send_message)
    with serving(home, handler) as server, ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(ipc.request, home, "demo-a", "get_events", {"timeout": delay}) for delay in (4, 5)]
        try:
            entered.wait(timeout=5)
            assert sending.wait(5)
            with pytest.raises(HarnessError) as busy:
                ipc.request(home, "demo-a", "get_status", {})
            assert busy.value.code == "IPC_BUSY"
            assert ipc.request(home, "demo-a", "profile_add", {"apply": False}, owner=True)["owner"]
            assert ipc.request(home, None, "stop", {}, owner=True)["owner"]
            assert all(not call.done() for call in calls)
        finally:
            release.set()
        assert all(call.result(timeout=3)["method"] == "get_events" for call in calls)


def test_sequential_owner_calls_complete_at_socket_close(tmp_path, serving, monkeypatch):
    monkeypatch.setattr(ipc, "_PROJECT_CLIENTS", 1)
    monkeypatch.setattr(ipc, "_OWNER_CLIENTS", 1)
    invocations = []
    client_waiting_for_eof, finish_first_close = Event(), Event()
    client_thread = get_ident()
    first_response_socket = None
    original_send, original_recv, original_close = _wire.send_message, socket.socket.recv, socket.socket.close

    def handler(project, method, params, *, owner):
        invocations.append(method)
        return _echo(project, method, params, owner=owner)

    def send_message(sock, key, context, purpose, message, **kwargs):
        nonlocal first_response_socket
        if purpose == b"response" and message.get("result", {}).get("method") == "profile_add":
            first_response_socket = sock
        original_send(sock, key, context, purpose, message, **kwargs)

    def recv(sock, length, *args):
        if get_ident() == client_thread and length == 1:
            client_waiting_for_eof.set()
        return original_recv(sock, length, *args)

    def close(sock):
        if sock is first_response_socket:
            # Keep the first worker at the response boundary while the next owner call arrives.
            client_waiting_for_eof.wait(5)
            original_close(sock)
            finish_first_close.wait(5)
        else:
            original_close(sock)

    monkeypatch.setattr(_wire, "send_message", send_message)
    monkeypatch.setattr(socket.socket, "recv", recv)
    monkeypatch.setattr(socket.socket, "close", close)
    home = tmp_path / "home"
    with serving(home, handler):
        try:
            assert ipc.request(home, None, "profile_add", {}, owner=True)["method"] == "profile_add"
            assert ipc.request(home, None, "stop", {}, owner=True)["method"] == "stop"
        finally:
            client_waiting_for_eof.set()
            finish_first_close.set()
    assert invocations == ["profile_add", "stop"]


@pytest.mark.parametrize("close_error", [ConnectionResetError, TimeoutError])
def test_authenticated_reply_survives_eof_read_failure(tmp_path, serving, monkeypatch, close_error):
    client_thread = get_ident()
    close_reads = []
    original_recv = socket.socket.recv

    def recv(sock, length, *args):
        if get_ident() == client_thread and length == 1:
            close_reads.append(sock.gettimeout())
            raise close_error
        return original_recv(sock, length, *args)

    monkeypatch.setattr(socket.socket, "recv", recv)
    home = tmp_path / "home"
    with serving(home, _echo):
        assert ipc.request(home, None, "diagnostic", {}, owner=True)["method"] == "diagnostic"
    assert len(close_reads) == 1
    assert 0 < close_reads[0] <= _wire.RESPONSE_TIMEOUT


def test_independent_connections_dispatch_concurrently(tmp_path, serving):
    home = tmp_path / "home"
    ipc.register_project(home, "demo-a")
    first_entered, release = Event(), Event()

    def handler(project_id, method, params, *, owner):
        if method == "get_events":
            first_entered.set()
            assert release.wait(5)
        return _echo(project_id, method, params, owner=owner)

    with serving(home, handler), ThreadPoolExecutor(max_workers=2) as pool:
        blocked = pool.submit(ipc.request, home, "demo-a", "get_events", {"timeout": 5})
        try:
            assert first_entered.wait(3)
            quick = pool.submit(ipc.request, home, "demo-a", "capabilities", {})
            assert quick.result(timeout=3)["method"] == "capabilities"
            assert not blocked.done()
        finally:
            release.set()
        assert blocked.result(timeout=3)["method"] == "get_events"


def test_ipc_rejects_directory_without_private_native_permissions(tmp_path):
    home = tmp_path / "home"
    directory = home / "ipc-v1"
    directory.mkdir(mode=0o755, parents=True)
    if sys.platform != "win32":
        directory.chmod(0o755)
    with pytest.raises(HarnessError) as error:
        ipc.register_project(home, "demo-a")
    assert error.value.code == "IPC_PERMISSIONS"
