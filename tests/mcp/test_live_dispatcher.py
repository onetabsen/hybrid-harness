"""Exercise the installed foreground dispatcher through independent MCP SDK processes."""

import hashlib
import json
import subprocess
import sys
import sysconfig
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from mcp.client.stdio import get_default_environment, stdio_client

from hybrid_harness.contracts import TOOLS
from hybrid_harness.workspace._git import Private, Source, lease
from mcp import ClientSession, StdioServerParameters

_DISCOUNT = {
    "schema_version": 1,
    # The example's exact key skips the mock's deliberately faulty first attempt.
    "idempotency_key": "mcp-sdk-discount-v1",
    "task_key": "discount",
    "kind": "edit",
    "goal": "Создай правило скидки в 5 процентов для тестового магазина.",
    "depends_on": [],
    "read_paths": ["spec/discount.md"],
    "write_paths": ["rules/discount.json"],
    "acceptance": ["Файл содержит ровно одно поле percent с целым значением 5."],
    "test_profile": "discount-data",
    "max_output_tokens": 1500,
    "risk": "low",
}
_SHIPPING = _DISCOUNT | {
    "task_key": "shipping",
    "goal": "Create the synthetic shop shipping rule from its specification.",
    "read_paths": ["spec/shipping.md"],
    "write_paths": ["rules/shipping.json"],
    "acceptance": ["The single integer field free_over equals 100."],
    "test_profile": "shipping-data",
}


@asynccontextmanager
async def _dispatcher(ctl, tmp_path, home):
    env = get_default_environment() | {"HYBRID_HOME": str(home)}

    async def command(*args):
        with anyio.fail_after(30):
            result = await anyio.run_process([str(ctl), *args], env=env, cwd=tmp_path, check=False)
        assert result.returncode == 0, (args, result.stderr.decode("utf-8", "replace"))
        return json.loads(result.stdout)

    stderr_path = tmp_path / "dispatcher.stderr"
    with stderr_path.open("wb") as diagnostics:
        process = await anyio.open_process(
            [str(ctl), "serve", "--workers", "2"], env=env, cwd=tmp_path,
            stdin=subprocess.DEVNULL, stderr=diagnostics,
        )
        ready = False
        try:
            assert process.stdout is not None
            stream = BufferedByteReceiveStream(process.stdout)
            with anyio.fail_after(25):
                try:
                    status = json.loads(await stream.receive_until(b"\n", 4096))
                except anyio.IncompleteRead:
                    pytest.fail(stderr_path.read_text(encoding="utf-8", errors="replace"))
            assert status["status"] == "ready" and status["mode"] == "mock"
            ready = True
            yield command
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    if ready and process.returncode is None:
                        assert (await command("stop"))["status"] == "stopping"
                        with anyio.fail_after(10):
                            assert await process.wait() == 0
                finally:
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
                    await process.aclose()


@asynccontextmanager
async def _client(ctl, tmp_path, home, project):
    server = StdioServerParameters(
        command=str(ctl), args=["mcp", "--project", project], cwd=tmp_path, env={"HYBRID_HOME": str(home)},
    )
    async with stdio_client(server) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=10)) as client:
            hello = await client.initialize()
            assert hello.protocolVersion == "2025-11-25"
            assert hello.capabilities.tools is not None
            yield client


async def _call(client, method, params, *, error=None):
    response = await client.call_tool(method, params)
    result = response.structuredContent
    assert result is not None
    if error is not None:
        assert response.isError and result["error"]["code"] == error, (method, result)
    else:
        assert not response.isError, (method, result)
    return result


async def _event(client, project, run, kind, cursor=0):
    with anyio.fail_after(35):
        while True:
            page = await _call(client, "get_events", {"run_id": run, "cursor": cursor, "limit": 2, "timeout": 3})
            for entry in page["events"]:
                assert entry["run_id"] == run and entry["project_id"] == project
                assert entry["cursor"] > cursor
                cursor = entry["cursor"]
                if entry["type"] == kind:
                    return entry
            assert page["next_cursor"] == cursor
            assert not page["done"], (kind, page)


async def _proof(client, task, attempt, content, status):
    selection = {"task_id": task, "attempt_id": attempt}
    proof = await _call(client, "get_result", selection)
    diff = await _call(client, "get_diff", selection)
    assert f"+{content}\n" in diff["text"] and diff["next_offset"] is None
    assert hashlib.sha256(diff["text"].encode()).hexdigest() == diff["sha256"] == proof["patch_sha256"]
    assert diff["base_commit"] == proof["base_commit"]
    assert proof["attempt_id"] == attempt
    assert [(item["name"], item["status"]) for item in proof["checks"]] == [("discount-data", status)]
    return proof


async def _assert_foreign(client, own_task, foreign_run, foreign_task, foreign_attempt):
    for method, params in (
        ("get_result", {"task_id": foreign_task}),
        ("get_result", {"task_id": own_task, "attempt_id": foreign_attempt}),
        ("get_diff", {"task_id": foreign_task}),
        ("get_events", {"run_id": foreign_run}),
    ):
        await _call(client, method, params, error="NOT_FOUND")


@pytest.mark.integration
def test_installed_dispatcher_continues_after_mcp_disconnect_and_separates_projects(tmp_path):
    script_name = "hybridctl.exe" if sys.platform == "win32" else "hybridctl"
    ctl = Path(sysconfig.get_path("scripts")) / script_name
    assert ctl.is_file(), "Install the package in the test environment to get the hybridctl entry point"
    home, root_a, root_b = (tmp_path / name for name in ("Диспетчер MCP", "Магазин A", "Магазин B"))
    project_a, project_b = "demo-a", "demo-b"

    async def scenario():
        async with _dispatcher(ctl, tmp_path, home) as command:
            for project, root in ((project_a, root_a), (project_b, root_b)):
                answer = await command("demo", "init", "--project", project, "--root", str(root), "--scenario", "shop")
                assert answer["project_id"] == project

            hidden = {
                "schema_version": 1, "path": "limits.py", "function": "in_range",
                "cases": [{"args": [673491521], "expected": False}, {"args": [-673491523], "expected": False}],
            }
            draft = tmp_path / "synthetic-owner-profile.json"
            draft.write_text(json.dumps(hidden), encoding="utf-8")
            registered = await command("profile", "add", "--project", project_a, "--file", str(draft), "--apply")
            assert registered["applied"] and registered["cases"] == 2
            markers = ("673491521", "-673491523")
            assert all(marker not in json.dumps(registered) for marker in markers)

            # Hold the real Git import lease. The dispatcher can generate the proposal,
            # but cannot import its base and finish validation before SDK stdio closes.
            private = Private.open(Source.open(root_a), home / "data", create=True)
            assert private is not None
            with lease(private.root / "import.lock") as reserved:
                assert reserved
                async with _client(ctl, tmp_path, home, project_a) as first:
                    tools = await first.list_tools()
                    assert {tool.name: tool.inputSchema for tool in tools.tools} == TOOLS
                    assert "profile_add" not in {tool.name for tool in tools.tools}
                    denied = await _call(first, "profile_add", {"profile": hidden, "apply": True}, error="UNKNOWN_TOOL")
                    assert all(marker not in json.dumps(denied) for marker in markers)
                    assert (await _call(first, "capabilities", {}))["mode"] == "mock"
                    submitted = await _call(first, "submit_task", _DISCOUNT)
                    assert submitted["status"] == "queued" and not submitted["replayed"]
                    run_a, task_a = submitted["run_id"], submitted["task_ids"]["discount"]
                    validating = await _event(first, project_a, run_a, "response_saved")
                    assert validating["task_id"] == task_a
                    progress = await _call(first, "get_status", {"run_id": run_a})
                    assert progress["status"] == "validating" and progress["active"] == 1

            async with _client(ctl, tmp_path, home, project_a) as second:
                failed_event = await _event(second, project_a, run_a, "task_review_pending", validating["cursor"])
                failed_id = failed_event["attempt_id"]
                failed = await _proof(second, task_a, failed_id, '{"percent":6}', "FAIL")
                retest = await _call(second, "run_tests", {"task_id": task_a, "test_profile": "discount-data"})
                assert retest["state"] == "FAIL" and not retest["passed"]
                revised = await _call(second, "record_review", {"task_id": task_a, "decision": {
                    "verdict": "revise", "base_commit": failed["base_commit"], "patch_sha256": failed["patch_sha256"],
                    "findings": [{"file": "rules/discount.json", "severity": "medium",
                                  "evidence": "Independent profile observed percent equal to 6.",
                                  "condition": "Expected exactly one integer field percent equal to 5."}],
                }})
                assert revised["status"] == "revision_requested" and revised["attempt_id"] == failed_id

            async with _client(ctl, tmp_path, home, project_a) as a:
                fixed_event = await _event(a, project_a, run_a, "task_review_pending", failed_event["cursor"])
                fixed_id = fixed_event["attempt_id"]
                fixed = await _proof(a, task_a, fixed_id, '{"percent":5}', "PASS")
                assert fixed["previous_attempt_id"] == failed_id and fixed_id != failed_id
                assert fixed["patch_sha256"] != failed["patch_sha256"]
                await _proof(a, task_a, failed_id, '{"percent":6}', "FAIL")
                rerun = await _call(a, "run_tests", {"task_id": task_a, "test_profile": "discount-data"})
                assert rerun["state"] == "PASS" and rerun["passed"] and rerun["check_id"] != retest["check_id"]
                approved = await _call(a, "record_review", {"task_id": task_a, "decision": {
                    "verdict": "approve", "base_commit": fixed["base_commit"],
                    "patch_sha256": fixed["patch_sha256"], "findings": [],
                }})
                assert approved["status"] == "accepted" and approved["source"] == "advisory"
                review = await _event(a, project_a, run_a, "review_recorded", fixed_event["cursor"])
                assert review["data"]["verdict"] == "approve" and review["attempt_id"] == fixed_id
                status = await _call(a, "get_status", {"run_id": run_a})
                assert status["status"] == "accepted" and status["mock_calls"] == 2 and status["http_calls"] == 0

                async with _client(ctl, tmp_path, home, project_b) as b:
                    assert (await _call(b, "capabilities", {}))["project_id"] == project_b
                    other = await _call(b, "submit_task", _SHIPPING)
                    run_b, task_b = other["run_id"], other["task_ids"]["shipping"]
                    assert run_b != run_a and task_b != task_a and not other["replayed"]
                    other_proof = await _event(b, project_b, run_b, "task_review_pending")
                    attempt_b = other_proof["attempt_id"]
                    assert (await _call(b, "get_result", {"task_id": task_b}))["passed"]
                    await _assert_foreign(a, task_a, run_b, task_b, attempt_b)
                    await _assert_foreign(b, task_b, run_a, task_a, fixed_id)

            assert not (root_a / "rules" / "discount.json").exists()
            assert not (root_b / "rules" / "shipping.json").exists()

    anyio.run(scenario)
