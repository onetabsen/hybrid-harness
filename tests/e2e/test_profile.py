import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading

import pytest

from hybrid_harness import demo, workspace
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.ipc import Server
from hybrid_harness.providers import MockProvider
from hybrid_harness.service import Service

PROJECTS = ("profile-a", "profile-b")
TARGET = "limits.py"
PROFILE = {
    "schema_version": 1,
    "path": TARGET,
    "function": "in_range",
    "cases": [
        {"args": [-387138491], "expected": 169438273},
        {"args": [945182367], "expected": False},
    ],
}
HIDDEN_VALUES = ("-387138491", "169438273", "945182367")


def no_hidden_values(*views):
    serialized = json.dumps(views, ensure_ascii=False)
    assert all(value not in serialized for value in HIDDEN_VALUES)


def task(profile_id, *, key="qa-owner-profile"):
    return {
        "schema_version": 1, "idempotency_key": key, "task_key": "owner-test",
        "kind": "edit", "goal": "Update the synthetic Python function.",
        "depends_on": [], "read_paths": [TARGET], "write_paths": [TARGET],
        "acceptance": ["Preserve the function name and signature."], "test_profile": profile_id,
        "max_output_tokens": 150, "risk": "low",
    }


def add(service, profile=PROFILE, *, apply=True, project=PROJECTS[0]):
    result = service(project, "profile_add", {"profile": profile, "apply": apply}, owner=True)
    assert result["project_id"] == project
    assert result["cases"] == len(profile["cases"])
    assert result["applied"] is apply
    no_hidden_values(result)
    return result["test_profile"]


@pytest.fixture
def projects(tmp_path):
    inputs = []

    def generate(task, context, feedback, previous):
        inputs.append({"task": task, "context": context, "feedback": feedback, "previous": previous})
        original = context[TARGET].encode()
        return {
            "schema_version": 1, "outcome": "proposed", "summary": "Synthetic proposal",
            "assumptions": [], "risks": [],
            "changes": [{
                "operation": "update", "path": TARGET,
                "base_sha256": hashlib.sha256(original).hexdigest(),
                "content": "def in_range(value):\n    return value > 0\n",
            }],
        }

    home = tmp_path / "Данные профилей"
    dispatcher = Dispatcher(home, runtime=None, mock=MockProvider(generate))
    service = Service(dispatcher)
    roots = {}
    for pid, directory in zip(PROJECTS, ("Первый проект", "Second project"), strict=True):
        root = demo.create_repo(tmp_path / directory, "python")
        status = service(pid, "init", {"root": str(root)}, owner=True)
        assert status["project_id"] == pid
        roots[pid] = root
    return home, dispatcher, service, roots, inputs


def test_owner_profile_preview_persistence_and_project_scope(projects):
    home, _, service, roots, _ = projects
    a, b = PROJECTS
    heads = {pid: workspace.head(root) for pid, root in roots.items()}
    snapshots = {
        pid: {file.relative_to(root).as_posix(): file.read_bytes()
              for file in root.rglob("*") if file.is_file() and ".git" not in file.relative_to(root).parts}
        for pid, root in roots.items()
    }
    profile_id = add(service, apply=False)
    with pytest.raises(HarnessError) as not_registered:
        service(a, "submit_task", task(profile_id))
    assert not_registered.value.code == "PROFILE_DENIED"
    assert service(a, "get_status", {})["runs"] == []

    assert add(service) == profile_id
    assert add(service) == profile_id
    service = Service(Dispatcher(home, runtime=None))
    with pytest.raises(HarnessError) as foreign:
        service(b, "submit_task", task(profile_id))
    assert foreign.value.code == "PROFILE_DENIED"
    assert service(b, "get_status", {})["runs"] == []
    packet = service(a, "preview", {"payload": task(profile_id)}, owner=True)
    assert packet["sent"] is False
    no_hidden_values(packet)
    queued = service(a, "submit_task", task(profile_id))
    assert queued["task_ids"]["owner-test"]
    assert service(a, "get_status", {"run_id": queued["run_id"]})["counts"] == {"queued": 1}
    another_id = add(service, project=b)
    assert another_id != profile_id
    with pytest.raises(HarnessError) as reverse_scope:
        service(a, "submit_task", task(another_id, key="qa-foreign-profile"))
    assert reverse_scope.value.code == "PROFILE_DENIED"
    assert service(b, "submit_task", task(another_id))["task_ids"]["owner-test"]
    for pid, root in roots.items():
        assert workspace.head(root) == heads[pid]
        assert {file.relative_to(root).as_posix(): file.read_bytes()
                for file in root.rglob("*") if file.is_file() and ".git" not in file.relative_to(root).parts
                } == snapshots[pid]


def test_owner_profile_refuses_target_and_retest_substitution(projects):
    _, _, service, _, _ = projects
    a, _ = PROJECTS
    profile_id = add(service)
    for invalid in (
        task("owner-unregistered"),
        task(profile_id) | {"write_paths": ["other.py"]},
        task(profile_id) | {"write_paths": [TARGET, "other.py"]},
        task(profile_id) | {"kind": "analysis", "write_paths": []},
        task(profile_id) | {"kind": "docs"},
    ):
        with pytest.raises(HarnessError) as denied:
            service(a, "submit_task", invalid)
        assert denied.value.code == "PROFILE_DENIED"
        no_hidden_values(denied.value.as_dict())
    assert service(a, "get_status", {})["runs"] == []

    acknowledgement = service(a, "submit_task", task(profile_id))
    task_id = acknowledgement["task_ids"]["owner-test"]
    different = {**PROFILE, "cases": [PROFILE["cases"][0], {"args": [7821], "expected": True}]}
    different_id = add(service, different)
    assert different_id != profile_id
    for replacement in (different_id, "python-static"):
        with pytest.raises(HarnessError) as changed:
            service(a, "run_tests", {"task_id": task_id, "test_profile": replacement})
        assert changed.value.code == "PROFILE_DENIED"
        no_hidden_values(changed.value.as_dict())


def test_owner_profile_detects_valid_json_replaced_on_disk(projects):
    home, _, service, _, _ = projects
    a, _ = PROJECTS
    profile_id = add(service)
    (profile_file,) = home.rglob(profile_id + ".json")
    replacement = {**PROFILE, "cases": [PROFILE["cases"][0], {"args": [945182367], "expected": True}]}
    profile_file.write_bytes(json.dumps(replacement, sort_keys=True, separators=(",", ":")).encode())
    with pytest.raises(HarnessError) as corrupt:
        service(a, "submit_task", task(profile_id))
    assert corrupt.value.code == "PROFILE_CORRUPT"
    no_hidden_values(corrupt.value.as_dict())
    assert service(a, "get_status", {})["runs"] == []


@pytest.mark.integration
def test_owner_profile_is_private_from_provider_and_mcp(projects, tmp_path):
    home, engine, service, _, inputs = projects
    a, _ = PROJECTS
    with pytest.raises(HarnessError) as denied:
        service(a, "profile_add", {"profile": PROFILE, "apply": True})
    assert denied.value.code == "FORBIDDEN"
    no_hidden_values(denied.value.as_dict())
    profile_id = add(service)
    acknowledged = service(a, "submit_task", task(profile_id))
    run, task_id = acknowledged["run_id"], acknowledged["task_ids"]["owner-test"]

    async def materialize():
        runner = asyncio.create_task(engine.serve())
        try:
            async with asyncio.timeout(12):
                while True:
                    row = service(a, "get_result", {"task_id": task_id})
                    if row["status"] == "review_pending":
                        return row
                    if row["status"] in {"blocked", "cancelled", "failed", "accepted"}:
                        pytest.fail(f"Expected local review, received {row['status']}: {row['reason']}")
                    await asyncio.sleep(.05)
        finally:
            engine.stop()
            await runner

    row = asyncio.run(materialize())
    assert row["test_profile"] == profile_id
    assert row["passed"] is False
    assert any(check["status"] == "BLOCKED" for check in row["checks"])
    (generated,) = inputs
    assert generated["task"]["test_profile"] == profile_id
    assert set(generated["context"]) == {TARGET}
    no_hidden_values(generated, row)

    def frame(method, params, *, request_id=None):
        result = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            result["id"] = request_id
        return json.dumps(result) + "\n"

    wire = frame("initialize", {
        "protocolVersion": "2025-11-25", "capabilities": {},
        "clientInfo": {"name": "profile-privacy-test", "version": "1"},
    }, request_id=1)
    wire += frame("notifications/initialized", {})
    wire += frame("tools/list", {}, request_id=2)
    commands = [
        ("profile_add", {"profile": PROFILE, "apply": True}),
        ("get_status", {"run_id": run}),
        ("get_events", {"run_id": run}),
        ("get_result", {"task_id": task_id}),
        ("get_diff", {"task_id": task_id}),
        ("run_tests", {"task_id": task_id, "test_profile": profile_id}),
    ]
    for index, (method, arguments) in enumerate(commands, start=3):
        wire += frame("tools/call", {"name": method, "arguments": arguments}, request_id=index)
    env = {name: os.environ[name] for name in (
        "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR",
    ) if name in os.environ}
    env["HYBRID_HOME"] = str(home)
    with Server(home, service) as server:
        ipc_worker = threading.Thread(target=server.serve_forever)
        ipc_worker.start()
        try:
            output = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", "-m", "hybrid_harness", "mcp", "--project", a],
                cwd=tmp_path, env=env, input=wire, capture_output=True, encoding="utf-8", timeout=25,
            )
        finally:
            server.stop()
            ipc_worker.join(timeout=8)
    assert not ipc_worker.is_alive()
    assert output.returncode == 0 and not output.stderr
    replies = {item["id"]: item["result"] for item in map(json.loads, output.stdout.splitlines())}
    assert set(replies) == set(range(1, 9))
    assert "profile_add" not in {tool["name"] for tool in replies[2]["tools"]}
    assert replies[3]["isError"] and replies[3]["structuredContent"]["error"]["code"] == "UNKNOWN_TOOL"
    assert all(not replies[index]["isError"] for index in range(4, 9))
    assert replies[6]["structuredContent"]["test_profile"] == profile_id
    assert replies[8]["structuredContent"]["state"] == "BLOCKED"
    no_hidden_values(output.stdout, output.stderr)
    for op in ("report", "review_packet"):
        report = service(a, op, {"run_id": run}, owner=True)
        for key in ("json", "markdown"):
            with open(report[key], encoding="utf-8") as file:
                no_hidden_values(file.read())
