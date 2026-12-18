"""Offline test harness. Only explicitly local sockets may be used."""

import ipaddress
import socket

import pytest


@pytest.fixture(scope="session")
def prepared_wasi(tmp_path_factory):
    from hybrid_harness.validation.isolation import IsolatedBoundary

    # Share only the trusted runtime's compilation cache. Every execution gets fresh guest memory.
    runtime = IsolatedBoundary(tmp_path_factory.mktemp("runtime"))
    status, detail = runtime.prepare()
    assert status == "PASS", detail
    return runtime


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("HYBRID_HOME", str(tmp_path / "home"))
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)

    def verify(address):
        if isinstance(address, tuple):
            host = address[0]
            if isinstance(host, bytes):
                host = host.decode("ascii")
            if host in ("localhost", None):
                return
            try:
                allowed = ipaddress.ip_address(host).is_loopback
            except ValueError:
                allowed = False
            if not allowed:
                raise AssertionError("Unexpected external connection in an offline test")

    def guard(fn):
        def guarded(sock, address, *args, **kwargs):
            verify(address)
            return fn(sock, address, *args, **kwargs)
        return guarded

    resolve = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        verify((host, 0))
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_only)
    for method in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, method, guard(getattr(socket.socket, method)))
