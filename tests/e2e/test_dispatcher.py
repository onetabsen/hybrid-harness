import asyncio
import json
import os
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from hybrid_harness import demo, workspace
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.ipc import Server, request
from hybrid_harness.providers import MockProvider
from hybrid_harness.service import Service

SHOP_RULES = {
    "discount": {"percent": 5},
    "shipping": {"free_over": 100},
    "returns": {"days": 14},
    "rewards": {"points": 3},
    "stock": {"low_at": 8},
}


@asynccontextmanager
async def servicing(dispatcher):
    task = asyncio.create_task(dispatcher.serve())
    try:
        yield
    finally:
        dispatcher.stop()
        await asyncio.wait_for(task, 30)


async def wait_for_status(dispatcher, project, run, wanted, *, timeout=105):
    started = time.monotonic()
    while True:
        current = dispatcher.store.status(project, run)
        if current["status"] == wanted:
            return current
        if current["status"] in {"accepted", "blocked", "cancelled", "failed", "partial"}:
            break
        if time.monotonic() - started > timeout:
            break
        await asyncio.sleep(0.05)
    tasks = [(t["task_key"], t["status"], t["waiting_reason"]) for t in current["tasks"]]
    metrics = dispatcher.metrics(project, run)
    pytest.fail(f"{project}/{run} expected {wanted}, got {current['status']}: {tasks}; {metrics}")


def register(dispatcher, root, project, scenario):
    demo.create_repo(root, scenario)
    dispatcher.store.register(project, str(root), scenario)
    return workspace.head(root)


def no_http_or_cost(dispatcher, project, run, *, calls, peak=None):
    metrics = dispatcher.metrics(project, run)
    assert metrics["mock_calls"] == calls
    assert metrics["mock_active"] == metrics["validations_active"] == 0
    assert metrics["http_calls"] == metrics["http_active"] == metrics["http_peak"] == 0
    if peak is not None:
        assert metrics["mock_peak"] == peak
    with dispatcher.store.transaction() as con:
        cost = dispatcher.ledger.get_cost(con, project_id=project, run_id=run)
    assert cost["attempts"] == []
    assert cost["totals_by_currency"] == {}


def candidate_files(dispatcher, root, project, base, tasks, expected):
    storage = dispatcher.storage(project)
    commits = []
    for task in tasks:
        result = dispatcher.store.result(project, task["task_id"])
        assert result["evidence"]["state"] == "PASS"
        assert result["response"]["model"] == "mock"
        assert all(value == 0 for value in result["response"]["usage"].values())
        assert result["review"]["source"] == "mock"
        commits.append(result["evidence"]["commit"])
    candidate = workspace.compose(root, base, commits, storage=storage)
    paths = sorted(expected)
    files = workspace.read_snapshot(root, candidate["commit"], paths, storage=storage)
    assert {name: json.loads(body) for name, body in files.items()} == expected
    diff_paths = [line for line in candidate["diff"].splitlines() if line.startswith("diff --git ")]
    assert sorted(diff_paths) == [f"diff --git a/{path} b/{path}" for path in paths]
    assert workspace.head(root) == base
    assert all(not (root / path).exists() for path in paths)


def test_shop_includes_only_accepted_rules(tmp_path):
    project = "shop-a"
    root = tmp_path / "Demo A"
    dispatcher = Dispatcher(tmp_path / "dispatcher")
    base = register(dispatcher, root, project, "shop")
    plan = demo.plan("shop", "qa-shop")
    submitted = dispatcher.submit(project, plan, base, workers=5, scenario="shop")
    run = submitted["run_id"]

    async def execute():
        async with servicing(dispatcher):
            return await wait_for_status(dispatcher, project, run, "accepted")

    status = asyncio.run(execute())
    assert status["counts"] == {"accepted": 6}
    ids = {task["task_key"]: task["task_id"] for task in status["tasks"]}
    first, fixed = dispatcher.store.attempts(project, ids["discount"])
    assert first["evidence"]["state"] == "FAIL"
    assert first["review"]["source"] == "mock"
    assert first["review"]["verdict"] == "revise"
    assert json.loads(first["response"]["result"]["changes"][0]["content"]) == {"percent": 6}
    assert fixed["previous_attempt_id"] == first["attempt_id"]
    assert fixed["revision"] == 1
    assert fixed["review"]["verdict"] == "approve"
    assert fixed["patch_sha256"] != first["patch_sha256"]
    expected = {f"rules/{name}.json": value for name, value in SHOP_RULES.items()}
    expected["rules/summary.json"] = SHOP_RULES
    candidate_files(dispatcher, root, project, base, status["tasks"], expected)
    service = Service(dispatcher)
    candidate = service(project, "integrate", {"run_id": run, "apply": True}, owner=True)
    patch = Path(candidate["path"]).read_text(encoding="utf-8")
    assert sorted(candidate["files"]) == sorted(expected)
    assert patch.count("diff --git ") == 6 and candidate["merged"] is False
    assert all(check["state"] == "PASS" for check in candidate["checks"])
    assert workspace.head(root) == base

    events = dispatcher.store.events(project, run, limit=500)["events"]
    approvals = {
        event["task_id"]: event["cursor"]
        for event in events
        if event["type"] == "review_recorded" and event["data"]["status"] == "accepted"
    }
    summary_claims = [event for event in events
                      if event["type"] == "attempt_claimed" and event["task_id"] == ids["summary"]]
    assert len(summary_claims) == 1
    assert all(approvals[ids[name]] < summary_claims[0]["cursor"] for name in SHOP_RULES)
    no_http_or_cost(dispatcher, project, run, calls=7)


class ObservedMock(MockProvider):
    """Measure entry overlap inside generate, while letting the real mock barrier run."""

    def __init__(self):
        super().__init__(demo.generate)
        self.active = set()
        self.invocations = []
        self.overlaps = []

    async def generate(self, task, context, *, feedback="", previous=None, on_enter=None):
        task_key = task["task_key"]
        assert task_key not in self.active
        self.active.add(task_key)
        self.invocations.append(task_key)
        self.overlaps.append(frozenset(self.active))
        try:
            return await super().generate(task, context, feedback=feedback, previous=previous, on_enter=on_enter)
        finally:
            self.active.remove(task_key)


@pytest.mark.parametrize("workers", [30, 5])
def test_same_batch_reaches_real_mock_barrier(tmp_path, workers, record_property):
    observed = ObservedMock()
    project = "load-b"
    root = tmp_path / "Тест Б"
    dispatcher = Dispatcher(tmp_path / "dispatcher", mock=observed)
    base = register(dispatcher, root, project, "load")
    plan = demo.plan("load", "qa-identical-load")
    submitted = dispatcher.submit(project, plan, base, workers=workers, scenario="load")
    run = submitted["run_id"]

    async def execute():
        async with servicing(dispatcher):
            return await wait_for_status(dispatcher, project, run, "accepted")

    start = time.monotonic()
    status = asyncio.run(execute())
    elapsed_seconds = time.monotonic() - start
    expected = {f"out/slot-{slot:02}.json": {"slot": slot} for slot in range(1, 31)}
    assert status["counts"] == {"accepted": 30}
    keys = [f"slot-{slot:02}" for slot in range(1, 31)]
    assert sorted(observed.invocations) == keys
    largest = max(observed.overlaps, key=len)
    assert len(largest) == workers, f"Real mock overlap was {len(largest)} with limit {workers}: {largest}"
    assert not observed.active
    candidate_files(dispatcher, root, project, base, status["tasks"], expected)
    no_http_or_cost(dispatcher, project, run, calls=30, peak=workers)
    record_property("run_id", run)
    record_property("mock_peak", len(largest))
    record_property("run_elapsed_seconds", round(elapsed_seconds, 3))


def review(result, verdict):
    return {
        "base_commit": result["base_commit"], "patch_sha256": result["patch_sha256"],
        "verdict": verdict, "findings": [] if verdict == "approve" else [{
            "file": "limits.py", "severity": "high", "evidence": "Closed upper bound is excluded",
            "condition": "Include the upper bound",
        }],
    }


@pytest.mark.timeout(650)
def test_hidden_python_rejects_bad_patch_and_stale_review(tmp_path, prepared_wasi):
    calls = []

    def generate(task, context, feedback, previous):
        calls.append((task.copy(), context.copy(), feedback, previous))
        result = demo.generate(task, context, feedback, previous)
        result["summary"] = "Mock executor claims all tests passed"
        return result

    project = "python"
    root, home = tmp_path / "Python", tmp_path / "dispatcher"
    dispatcher = Dispatcher(home, runtime=prepared_wasi, mock=MockProvider(generate))
    base = register(dispatcher, root, project, "python")
    submitted = dispatcher.submit(project, demo.plan("python", "qa-python"), base)
    run = submitted["run_id"]
    task_id = submitted["task_ids"]["boundary"]

    async def execute():
        async with servicing(dispatcher):
            await wait_for_status(dispatcher, project, run, "review_pending")
            first = dispatcher.store.result(project, task_id)
            assert {check["name"]: check["status"] for check in first["evidence"]["checks"]} == {
                "python-ast": "FAIL", "isolated-python": "FAIL",
            }
            obsolete = review(first, "approve")
            with pytest.raises(HarnessError) as denied:
                dispatcher.store.review(project, task_id, obsolete, source="owner")
            assert denied.value.code == "CHECKS_FAILED"
            requested = dispatcher.store.review(project, task_id, review(first, "revise"), source="owner")
            assert requested["status"] == "revision_requested"
            await wait_for_status(dispatcher, project, run, "review_pending")
            fixed = dispatcher.store.result(project, task_id)
            assert fixed["previous_attempt_id"] == first["attempt_id"]
            assert fixed["patch_sha256"] != first["patch_sha256"]
            assert {check["name"]: check["status"] for check in fixed["evidence"]["checks"]} == {
                "python-ast": "PASS", "isolated-python": "PASS",
            }
            for outdated in (obsolete, {**review(fixed, "approve"), "base_commit": "0" * len(base)}):
                with pytest.raises(HarnessError) as stale:
                    dispatcher.store.review(project, task_id, outdated, source="owner")
                assert stale.value.code == "STALE_REVIEW"
            assert dispatcher.store.result(project, task_id)["status"] == "review_pending"
            approved = dispatcher.store.review(project, task_id, review(fixed, "approve"), source="owner")
            assert approved["status"] == "accepted"
            assert workspace.head(root) == base
            assert "<= 10" not in (root / "limits.py").read_text(encoding="utf-8")

    asyncio.run(execute())
    assert len(calls) == 2
    for task, context, feedback, previous in calls:
        assert set(context) == {"spec/range.md", "limits.py"}
        supplied = json.dumps([task, context, feedback, previous])
        assert "isolated-python" not in supplied
        assert "0, 1, 5, 10 and 11" not in supplied
        assert "CPython WASI" not in supplied
    no_http_or_cost(dispatcher, project, run, calls=2)


def test_python_without_isolation_cannot_be_approved(tmp_path):
    project = "python"
    root = tmp_path / "Python"
    dispatcher = Dispatcher(tmp_path / "dispatcher")
    base = register(dispatcher, root, project, "python")
    submitted = dispatcher.submit(project, demo.plan("python", "qa-python-no-wasi"), base, scenario="python")
    run = submitted["run_id"]

    async def execute():
        async with servicing(dispatcher):
            await wait_for_status(dispatcher, project, run, "blocked")

    asyncio.run(execute())
    result = dispatcher.store.result(project, submitted["task_ids"]["boundary"])
    assert result["evidence"]["state"] == "BLOCKED"
    assert {check["name"]: check["status"] for check in result["evidence"]["checks"]} == {
        "python-ast": "PASS", "isolated-python": "BLOCKED",
    }
    assert result["review"]["verdict"] == "escalate"
    no_http_or_cost(dispatcher, project, run, calls=2)


@pytest.mark.integration
def test_authenticated_projects_reject_each_others_ids(tmp_path):
    home = tmp_path / "dispatcher"
    dispatcher = Dispatcher(home)
    service = Service(dispatcher)
    projects = {"demo-a": ("shop", "Demo A", "shipping"), "demo-b": ("load", "Тест Б", "slot-01")}

    async def api(project, method, params, *, owner=False):
        return await asyncio.to_thread(request, home, project, method, params, owner=owner)

    async def exercise():
        ids = {}
        for project, (scenario, dirname, task_key) in projects.items():
            await api(project, "demo_init", {"root": str(tmp_path / dirname), "scenario": scenario},
                      owner=True)
            batch = demo.plan(scenario, "same-batch-key")
            batch["tasks"] = [task for task in batch["tasks"] if task["task_key"] == task_key]
            row = await api(project, "submit_batch", batch)
            ids[project] = (row["run_id"], row["task_ids"][task_key])

        assert ids["demo-a"][0] != ids["demo-b"][0] and ids["demo-a"][1] != ids["demo-b"][1]
        rows = {}
        for project, (run_id, task_id) in ids.items():
            await wait_for_status(dispatcher, project, run_id, "review_pending")
            rows[project] = await api(project, "get_result", {"task_id": task_id})
            events = await api(project, "get_events", {})
            assert events["events"] and all(event["project_id"] == project for event in events["events"])
            own_status = await api(project, "get_status", {})
            assert [row["task_id"] for row in own_status["tasks"]] == [task_id]

        for project, other in (("demo-a", "demo-b"), ("demo-b", "demo-a")):
            foreign = rows[other]
            decision = review(foreign, "approve")
            run, task = ids[other]
            own_task = ids[project][1]
            for method, params in [
                ("get_result", {"task_id": task}),
                ("get_result", {"task_id": own_task, "attempt_id": foreign["attempt_id"]}),
                ("get_diff", {"task_id": task}),
                ("get_status", {"run_id": run}),
                ("list_workers", {"run_id": run}),
                ("get_events", {"run_id": run}),
                ("get_cost", {"task_id": task}),
                ("get_cost", {"run_id": run}),
                ("run_tests", {"task_id": task, "test_profile": foreign["test_profile"]}),
                ("record_review", {"task_id": task, "decision": decision}),
                ("cancel_task", {"task_id": task, "reason": "Foreign request"}),
            ]:
                with pytest.raises(HarnessError) as denied:
                    await api(project, method, params)
                assert denied.value.code == "NOT_FOUND", (project, method, denied.value.code)
            with pytest.raises(HarnessError) as injected:
                await api(project, "capabilities", {"project_id": other})
            assert injected.value.code == "INVALID_ARGUMENT"
            assert (await api(project, "capabilities", {}))["project_id"] == project

        for project, (_, task_id) in ids.items():
            assert await api(project, "get_result", {"task_id": task_id}) == rows[project]
            approved = await api(project, "record_review", {"task_id": task_id,
                                                           "decision": review(rows[project], "approve")})
            assert approved["status"] == "accepted"
            no_http_or_cost(dispatcher, project, ids[project][0], calls=1, peak=1)

    async def execute():
        with Server(home, service) as server:
            ipc = asyncio.create_task(asyncio.to_thread(server.serve_forever))
            try:
                async with servicing(dispatcher):
                    await exercise()
            finally:
                server.stop()
                await ipc

    asyncio.run(execute())


def test_changed_git_head_requires_fresh_review_and_candidate(tmp_path):
    project = "shop-a"
    root = tmp_path / "Demo A"
    dispatcher = Dispatcher(tmp_path / "dispatcher")
    base = register(dispatcher, root, project, "shop")
    service = Service(dispatcher)
    plan = demo.plan("shop", "qa-new-base")
    plan["tasks"] = [task for task in plan["tasks"] if task["task_key"] == "shipping"]
    plan["tasks"][0]["risk"] = "high"
    run = service(project, "submit_batch", plan)["run_id"]

    async def execute():
        async with servicing(dispatcher):
            return await wait_for_status(dispatcher, project, run, "review_pending")

    status = asyncio.run(execute())
    task = status["tasks"][0]["task_id"]
    result = service(project, "get_result", {"task_id": task})
    args = {"task_id": task, "decision": review(result, "approve")}
    advisory = service(project, "record_review", args)
    assert advisory["status"] == "review_pending"
    assert advisory["remaining_checks"] == ["independent_review"]
    with pytest.raises(HarnessError) as pending:
        service(project, "integrate", {"run_id": run, "apply": True}, owner=True)
    assert pending.value.code == "NOT_ACCEPTED"
    approved = service(project, "owner_review", {**args, "apply": True}, owner=True)
    assert approved["status"] == "accepted"

    env = {name: os.environ[name] for name in (
        "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR",
    ) if name in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "user.name=Demo",
         "-c", "user.email=demo@invalid.example", "-c", "commit.gpgSign=false",
         "commit", "--allow-empty", "-m", "New owner base"],
        cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
    )
    assert workspace.head(root) != base
    for op, payload in (
        ("owner_review", {**args, "apply": True}),
        ("integrate", {"run_id": run, "apply": True}),
    ):
        with pytest.raises(HarnessError) as stale:
            service(project, op, payload, owner=True)
        assert stale.value.code == "STALE_BASE"
    assert not list(dispatcher.home.rglob("candidate.patch"))


def test_cancel_while_provider_waits_drops_late_patch_and_only_its_branch(tmp_path):
    class HeldMock(MockProvider):
        def __init__(self):
            super().__init__(demo.generate)
            self.receiving = asyncio.Event()
            self.release = asyncio.Event()
            self.returned = asyncio.Event()

        async def generate(self, task, context, *, feedback="", previous=None, on_enter=None):
            if task["task_key"] != "slot-01":
                return await super().generate(task, context, feedback=feedback, previous=previous,
                                              on_enter=on_enter)
            await on_enter()
            self.receiving.set()
            await self.release.wait()
            result = await super().generate(task, context, feedback=feedback, previous=previous)
            assert result["result"]["changes"][0]["path"] == "out/slot-01.json"
            self.returned.set()
            return result

    project = "load-b"
    root = tmp_path / "Demo B"
    provider = HeldMock()
    dispatcher = Dispatcher(tmp_path / "dispatcher", mock=provider)
    base = register(dispatcher, root, project, "load")
    service = Service(dispatcher)
    batch = demo.plan("load", "qa-cancel-in-flight")
    batch["tasks"] = batch["tasks"][:3]
    batch["tasks"][1]["depends_on"] = ["slot-01"]
    submitted = service(project, "submit_batch", batch)
    run = submitted["run_id"]
    ids = submitted["task_ids"]

    async def execute():
        async with servicing(dispatcher):
            try:
                await asyncio.wait_for(provider.receiving.wait(), 10)
                pending = service(project, "get_status", {"run_id": run})
                current = {row["task_key"]: row for row in pending["tasks"]}
                assert current["slot-01"]["status"] == "running"
                assert current["slot-02"]["waiting_reason"] == "dependency_pending"
                cancelled = service(project, "cancel_task", {"task_id": ids["slot-01"], "reason": "Owner stop"})
                assert cancelled["status"] == "cancelled" and not cancelled["already_finished"]
                provider.release.set()
                await asyncio.wait_for(provider.returned.wait(), 10)
                await wait_for_status(dispatcher, project, run, "review_pending")
                live = service(project, "get_result", {"task_id": ids["slot-03"]})
                approved = service(project, "record_review", {"task_id": ids["slot-03"],
                                                              "decision": review(live, "approve")})
                assert approved["status"] == "accepted"
            finally:
                provider.release.set()

    asyncio.run(execute())
    status = dispatcher.store.status(project, run)
    assert status["counts"] == {"cancelled": 1, "blocked": 1, "accepted": 1}
    late = dispatcher.store.result(project, ids["slot-01"])
    dependent = dispatcher.store.result(project, ids["slot-02"])
    assert late["response"] is None and late["evidence"] is None
    assert dependent["reason"] == "dependency_cancelled" and dependent["attempt_count"] == 0
    assert workspace.head(root) == base
    assert not (root / "out").exists()
    no_http_or_cost(dispatcher, project, run, calls=2)
