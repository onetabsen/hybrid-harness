import json
import socket
import subprocess
import sys
from contextlib import ExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path
from threading import Lock

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from mcp.client.stdio import stdio_client

from hybrid_harness import ipc
from hybrid_harness.contracts import TOOLS
from hybrid_harness.errors import HarnessError
from hybrid_harness.ipc import _accept, _state, _wire
from hybrid_harness.mcp import _LINE_LIMIT
from mcp import ClientSession, StdioServerParameters

_SRC = Path(__file__).resolve().parents[2] / "src"
_RUN = "import sys; from pathlib import Path; from hybrid_harness.mcp import run; sys.exit(run(Path(sys.argv[1]), sys.argv[2]))"
_TASK = {
    "schema_version": 1,
    "idempotency_key": "demo-request",
    "task_key": "test-card",
    "kind": "analysis",
    "goal": "Проверь вымышленное правило скидки.",
    "depends_on": [],
    "read_paths": [],
    "write_paths": [],
    "acceptance": ["Покажи ожидаемую скидку."],
    "test_profile": "discount-data",
    "max_output_tokens": 100,
    "risk": "low",
}


@asynccontextmanager
async def _connect(home, project, **kwargs):
    command = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "hybrid_harness", "mcp", "--project", project],
        env={"PYTHONPATH": str(_SRC), "HYBRID_HOME": str(home)},
    )
    async with stdio_client(command, **kwargs) as streams:
        async with ClientSession(*streams, read_timeout_seconds=timedelta(seconds=10)) as session:
            hello = await session.initialize()
            assert hello.protocolVersion == "2025-11-25"
            assert hello.serverInfo.name == "hybrid-harness"
            assert hello.capabilities.tools is not None
            assert hello.capabilities.tools.listChanged is False
            yield session


@pytest.mark.integration
def test_official_mcp_sdk_lists_calls_reconnects_and_isolates_projects(tmp_path, serving):
    home = tmp_path / "Хранилище MCP"
    for project in ("demo-a", "demo-b"):
        ipc.register_project(home, project)
    tasks: dict[str, dict] = {"demo-a": {}, "demo-b": {}}
    task_lock = Lock()

    def handler(project, method, params, *, owner):
        assert not owner
        if method == "capabilities":
            return {"project": project, "healthy": True}
        if method == "submit_task":
            task_id = f"task-{project}"
            with task_lock:
                tasks[project][task_id] = {"status": "queued", "task_id": task_id, "goal": params["goal"]}
            return {"status": "queued", "task_id": task_id, "run_id": f"run-{project}"}
        if method == "get_result":
            with task_lock:
                item = tasks[project].get(params["task_id"])
            if item is None:
                raise HarnessError("NOT_FOUND", "Task was not found in this project")
            return item
        raise AssertionError(method)

    async def scenario():
        async with _connect(home, "demo-a") as client:
            tools = await client.list_tools()
            assert {tool.name: tool.inputSchema for tool in tools.tools} == TOOLS
            assert len(tools.tools) == 13
            health = await client.call_tool("capabilities", {})
            assert not health.isError
            assert health.structuredContent == {"project": "demo-a", "healthy": True}
            assert json.loads(health.content[0].text) == health.structuredContent

            invalid = await client.call_tool("capabilities", {"project_id": "demo-b"})
            assert invalid.isError
            assert invalid.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
            owner = await client.call_tool("stop", {})
            assert owner.isError
            assert owner.structuredContent["error"]["code"] == "UNKNOWN_TOOL"

            first = await client.call_tool("submit_task", _TASK)
            assert first.structuredContent == {"status": "queued", "task_id": "task-demo-a", "run_id": "run-demo-a"}

        async with _connect(home, "demo-b") as client:
            wrong = await client.call_tool("get_result", {"task_id": "task-demo-a"})
            assert wrong.isError
            assert wrong.structuredContent["error"]["code"] == "NOT_FOUND"
            second = await client.call_tool("submit_task", _TASK)
            assert second.structuredContent["task_id"] == "task-demo-b"

        async with _connect(home, "demo-a") as client:
            denied = await client.call_tool("get_result", {"task_id": "task-demo-b"})
            assert denied.isError
            assert denied.structuredContent["error"]["code"] == "NOT_FOUND"
            own = await client.call_tool("get_result", {"task_id": "task-demo-a"})
            assert own.structuredContent == {"status": "queued", "task_id": "task-demo-a", "goal": _TASK["goal"]}

    with serving(home, handler):
        anyio.run(scenario)


@pytest.mark.integration
def test_offline_diagnostic_is_protocol_result_and_stderr(tmp_path):
    home = tmp_path / "home"
    ipc.register_project(home, "demo-a")

    async def scenario(errlog):
        async with _connect(home, "demo-a", errlog=errlog) as client:
            result = await client.call_tool("capabilities", {})
            assert result.isError
            assert result.structuredContent["error"]["code"] == "SERVICE_UNAVAILABLE"

    with (tmp_path / "stderr.txt").open("w+", encoding="utf-8") as errlog:
        anyio.run(scenario, errlog)
        errlog.seek(0)
        assert "Start hybridctl serve" in errlog.read()


@pytest.mark.integration
def test_sdk_call_survives_full_pending_queue_and_stop_closes_incomplete_sockets(tmp_path, serving, monkeypatch):
    monkeypatch.setattr(_accept, "PENDING_LIMIT", 3)
    monkeypatch.setattr(_wire, "HANDSHAKE_TIMEOUT", 30.0)
    monkeypatch.setattr(ipc, "_PROJECT_CLIENTS", 2)
    monkeypatch.setattr(ipc, "_OWNER_CLIENTS", 1)
    home = tmp_path / "home"
    ipc.register_project(home, "demo-a")

    def handler(project, method, params, *, owner):
        if owner and method == "stop":
            server.stop()
        return {"project": project, "owner": owner}

    async def scenario():
        async with _connect(home, "demo-a") as client:
            tool = await client.call_tool("capabilities", {})
            assert not tool.isError
            assert tool.structuredContent == {"project": "demo-a", "owner": False}

    with serving(home, handler) as server, ExitStack() as peers:
        directory = _state.runtime(home)
        addr = (_wire.HOST, _state.endpoint(directory))
        key = _state.key_for(directory, "demo-a")
        partial = []
        for _ in range(_accept.PENDING_LIMIT):
            raw = peers.enter_context(socket.create_connection(addr, timeout=2))
            _wire.client_auth(raw, "demo-a", key)
            raw.settimeout(2)
            partial.append(raw)
        anyio.run(scenario)
        assert ipc.request(home, None, "stop", {}, owner=True)["owner"]
        for raw in partial:
            assert raw.recv(1) == b""


def test_stdio_produces_one_line_per_response_and_recovers_after_invalid_frames(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(_SRC))
    messages = (
        b'{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}\n',
        b'null\n',
        b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}\n',
        b'{"jsonrpc":"2.0","id":4,"method":"ping"}\n',
    )
    completed = subprocess.run(
        [sys.executable, "-B", "-c", _RUN, str(tmp_path), "demo-a"],
        input=b"".join(messages), capture_output=True, check=True, timeout=10,
    )
    parse_error, invalid_request, unready, ping = map(json.loads, completed.stdout.splitlines())
    assert parse_error["error"]["code"] == -32700
    assert invalid_request["error"]["code"] == -32600
    assert unready["error"]["code"] == -32002
    assert ping == {"jsonrpc": "2.0", "id": 4, "result": {}}
    assert completed.stderr == b""


def test_stdio_rejects_oversized_frame_without_waiting_for_newline(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(_SRC))

    async def scenario():
        async with await anyio.open_process([sys.executable, "-B", "-c", _RUN, str(tmp_path), "demo-a"]) as proc:
            assert proc.stdin is not None and proc.stdout is not None
            stream = BufferedByteReceiveStream(proc.stdout)
            with anyio.fail_after(10):
                await proc.stdin.send(b" " * (_LINE_LIMIT + 1))
                reply = json.loads(await stream.receive_until(b"\n", 1024))
                assert reply["error"]["code"] == -32700
                assert await proc.wait() == 2

    anyio.run(scenario)
