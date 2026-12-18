"""A new base invalidates old decisions. Rechecking saved bytes costs no additional HTTP calls."""

import asyncio
import os
import subprocess
from contextlib import asynccontextmanager

import pytest

from hybrid_harness import demo, pipeline, workspace
from hybrid_harness.dispatch import Dispatcher, Workload
from hybrid_harness.errors import HarnessError
from hybrid_harness.service import Service


@asynccontextmanager
async def serve(engine):
    task = asyncio.create_task(engine.serve())
    try:
        yield
    finally:
        engine.stop()
        await asyncio.wait_for(task, 45)


async def until(engine, pid, rid, state):
    async with asyncio.timeout(100):
        while True:
            run = engine.store.run(pid, rid)
            if run["status"] == state:
                return run
            assert run["status"] not in {"blocked", "cancelled", "failed", "partial", "accepted"}, run["counts"]
            await asyncio.sleep(0.06)


def setup(tmp_path):
    engine = Dispatcher(tmp_path / "home")
    root = demo.create_repo(tmp_path / "shop", "shop")
    engine.store.register("a", str(root), "shop")
    task = demo.plan("shop", "project")["tasks"][1]
    task["risk"] = "high"
    return engine, Service(engine), root, task


def new_head(root, path=None):
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP")
           if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    if path:
        (root / path).write_text("The approved specification changed.", encoding="utf-8")
    subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "user.name=Demo",
         "-c", "user.email=demo@invalid.example", "-c", "commit.gpgSign=false",
         "commit", "-a", "--allow-empty", "-m", "New approved base"],
        cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30,
    )
    return workspace.head(root)


def test_refresh_requires_new_review_and_checks_read_inputs(tmp_path):
    engine, service, root, spec = setup(tmp_path)
    run = service("a", "submit_task", spec)
    tid = run["task_ids"][spec["task_key"]]

    def owner(op, **params):
        return service("a", op, params, owner=True)

    async def perform():
        async with serve(engine):
            await until(engine, "a", run["run_id"], "review_pending")
            row = engine.store.result("a", tid)
            decision = pipeline.decision(spec, row["evidence"])
            assert owner("owner_review", task_id=tid, decision=decision, apply=True)["status"] == "accepted"
            new = new_head(root)
            preview = owner("refresh", run_id=run["run_id"])
            assert preview["base_commit"] == new and not preview["applied"] and not preview["regenerate"]
            assert len(engine.store.status("a")["runs"]) == 1
            again = owner("refresh", run_id=run["run_id"], apply=True)
            assert again["source_run_id"] == run["run_id"]
            assert owner("refresh", run_id=run["run_id"], apply=True)["replayed"]
            rid, other = again["run_id"], again["task_ids"][spec["task_key"]]
            assert tid != other
            await until(engine, "a", rid, "review_pending")
            result = engine.store.result("a", other)
            assert result["base_commit"] == new
            assert result["evidence"]["state"] == "PASS"
            assert result["response"]["source_attempt_id"] == row["attempt_id"]
            assert result["reviews"] == []
            counts = engine.metrics("a", rid)
            assert counts["http_calls"] == counts["mock_calls"] == 0
            with pytest.raises(HarnessError) as stale:
                owner("owner_review", task_id=other, decision=decision, apply=True)
            assert stale.value.code == "STALE_REVIEW"
            decision = pipeline.decision(spec, result["evidence"])
            assert owner("owner_review", task_id=other, decision=decision, apply=True)["status"] == "accepted"
            assert owner("integrate", run_id=rid, apply=True)["patch_sha256"] == row["patch_sha256"]
            new_head(root, spec["read_paths"][0])
            changed = owner("refresh", run_id=rid, apply=True)
            blocked = await until(engine, "a", changed["run_id"], "blocked")
            assert blocked["tasks"][0]["reason"] == "STALE_CONTENT"
            assert engine.metrics("a", changed["run_id"])["http_calls"] == 0
            assert engine.store.run("a", run["run_id"])["base_commit"] == row["base_commit"]

    asyncio.run(perform())


def test_retry_links_cancelled_task_without_upgrading_its_privileges(tmp_path):
    engine, service, root, spec = setup(tmp_path)
    ack = service("a", "submit_task", spec)
    task_id = ack["task_ids"][spec["task_key"]]
    service("a", "cancel_task", {"task_id": task_id, "reason": "Synthetic cancellation"})
    with pytest.raises(HarnessError) as err:
        service("a", "retry", {"run_id": ack["run_id"], "task": {**spec, "risk": "low"}}, owner=True)
    assert err.value.code == "INVALID_RETRY"
    extended = {**spec, "read_paths": spec["read_paths"] + ["spec/discount.md"]}
    args = {"run_id": ack["run_id"], "task": extended, "apply": True}
    retry = service("a", "retry", args, owner=True)
    assert retry["regenerate"] == [spec["task_key"]]
    assert retry["task_ids"][spec["task_key"]] != task_id
    assert service("a", "retry", args, owner=True)["replayed"]

    async def perform():
        async with serve(engine):
            run = await until(engine, "a", retry["run_id"], "review_pending")
            row = engine.store.result("a", run["tasks"][0]["task_id"])
            assert row["task"] == extended and row["evidence"]["state"] == "PASS"
            assert engine.store.result("a", task_id)["status"] == "cancelled"

    asyncio.run(perform())


async def wait_for_load(engine, pid, rid, *, stall_seconds=45):
    """A slow Git process is not starvation. Each project must keep accepting tasks."""
    loop = asyncio.get_running_loop()
    accepted = 0
    counts = {}
    try:
        async with asyncio.timeout(stall_seconds) as deadline:
            while True:
                run = engine.store.run(pid, rid)
                counts = run["counts"]
                errors = [t["reason"] for t in run["tasks"] if t["status"] in {"blocked", "failed", "cancelled"}]
                assert not errors, (pid, counts, errors)
                if run["status"] == "accepted":
                    assert counts == {"accepted": 30}
                    return
                if counts.get("accepted", 0) > accepted:
                    accepted = counts["accepted"]
                    deadline.reschedule(loop.time() + stall_seconds)
                await asyncio.sleep(0.06)
    except TimeoutError:
        pytest.fail(f"{pid} made no progress for {stall_seconds}s: {counts}, {engine.metrics(pid, rid)}")


def test_load_watchdog_detects_stall_even_with_active_workers(tmp_path):
    engine = Dispatcher(tmp_path / "home", slots=5)
    engine.store.register("a", str(tmp_path / "test"), "load")
    rid = engine.submit("a", demo.plan("load"), "a" * 40, workers=5, scenario="load")["run_id"]
    assert engine.store.claim(limit=5)
    with pytest.raises(pytest.fail.Exception, match="a made no progress.*running"):
        asyncio.run(wait_for_load(engine, "a", rid, stall_seconds=0.01))


def test_two_load_proofs_do_not_starve_each_other_and_proof_survives_restart(tmp_path):
    engine = Dispatcher(tmp_path / "home", slots=5)
    pending = {}
    for pid in ("a", "b"):
        root = demo.create_repo(tmp_path / pid, "load")
        engine.store.register(pid, str(root), "load")
        pending[pid] = engine.submit(pid, demo.plan("load"), workspace.head(root), workers=5,
                                     scenario="load")["run_id"]

    async def perform():
        async with serve(engine):
            await asyncio.gather(*(wait_for_load(engine, p, rid) for p, rid in pending.items()))

    asyncio.run(perform())
    restored = Dispatcher(tmp_path / "home", slots=5)
    for project, rid in pending.items():
        assert restored.metadata(rid)["reached_ns"] > 0
        metrics = restored.metrics(project, rid)
        assert metrics["mock_peak"] == 5
        assert metrics["mock_successful"] == metrics["mock_calls"] == 30
        assert metrics["http_calls"] == 0
        events = restored.store.events(project, rid, 0, 500)["events"]
        assert [e["data"]["target"] for e in events if e["type"] == "barrier_reached"] == [5]


def test_broken_barrier_never_reports_success():
    with pytest.raises(HarnessError) as failure:
        asyncio.run(Workload(2, timeout=0.01).enter())
    assert failure.value.code == "BARRIER_BROKEN"


def test_unreachable_barrier_releases_workers_for_another_project(tmp_path):
    engine = Dispatcher(tmp_path / "home", slots=5)

    def run(pid):
        root = demo.create_repo(tmp_path / pid, "load")
        engine.store.register(pid, str(root), "load")
        return engine.submit(pid, demo.plan("load"), workspace.head(root), workers=5, scenario="load")

    incomplete = run("incomplete")
    for tid in list(incomplete["task_ids"].values())[4:]:
        engine.store.cancel("incomplete", tid, "Deliberately leave only four of five participants")
    healthy = run("healthy")

    async def perform():
        async with serve(engine):
            await asyncio.gather(
                wait_for_load(engine, "healthy", healthy["run_id"]),
                until(engine, "incomplete", incomplete["run_id"], "blocked"),
            )

    asyncio.run(perform())
    failed = engine.store.run("incomplete", incomplete["run_id"])
    assert failed["counts"] == {"cancelled": 26, "blocked": 4}
    assert {t["reason"] for t in failed["tasks"] if t["status"] == "blocked"} == {"BARRIER_BROKEN"}
    assert engine.metadata(incomplete["run_id"])["reached_ns"] is None
    assert engine.metrics("healthy", healthy["run_id"])["mock_peak"] == 5
    assert engine.metadata(healthy["run_id"])["reached_ns"] > 0


def test_stop_during_partial_barrier_requeues_only_unfinished_mock_calls(tmp_path, monkeypatch):
    home = tmp_path / "home"
    engine = Dispatcher(home, slots=5)
    root = demo.create_repo(tmp_path / "a", "load")
    engine.store.register("a", str(root), "load")
    run = engine.submit("a", demo.plan("load"), workspace.head(root), workers=5, scenario="load")
    rid = run["run_id"]
    for tid in list(run["task_ids"].values())[5:]:
        engine.store.cancel("a", tid, "Only the first five participants are needed")
    original = engine.store.claim

    def pause_fifth(**kwargs):
        return None if len(engine._running) >= 4 else original(**kwargs)

    monkeypatch.setattr(engine.store, "claim", pause_fifth)

    async def interrupt():
        async with serve(engine):
            async with asyncio.timeout(20):
                while engine.metrics("a", rid)["mock_active"] < 4:
                    await asyncio.sleep(0.02)

    asyncio.run(interrupt())
    stopped = engine.store.run("a", rid)
    assert stopped["counts"] == {"queued": 5, "cancelled": 25}
    assert not any(t["network_retry"] for t in stopped["tasks"])
    assert engine.metadata(rid)["reached_ns"] is None
    assert engine.metrics("a", rid)["mock_active"] == 0
    restarted = Dispatcher(home, slots=5)

    async def finish():
        async with serve(restarted):
            result = await until(restarted, "a", rid, "partial")
            assert result["counts"] == {"accepted": 5, "cancelled": 25}

    asyncio.run(finish())
    assert restarted.metadata(rid)["reached_ns"] > 0
    assert restarted.metrics("a", rid)["mock_successful"] == 5
