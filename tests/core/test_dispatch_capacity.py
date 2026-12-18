"""The Git and test limits apply to their own stages, including manual operations."""

import asyncio
import threading

import pytest

from hybrid_harness import demo, pipeline, workspace
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError


def test_git_and_acceptance_only_occupy_their_own_slots(tmp_path, monkeypatch):
    engine = Dispatcher(tmp_path / "home", slots=1, git_slots=1, test_slots=1)
    root = demo.create_repo(tmp_path / "repo", "load")
    engine.store.register("a", str(root), "load")
    spec = demo.plan("load")["tasks"][0]
    run = engine.submit("a", spec, workspace.head(root), workers=1)
    job = engine.store.claim(limit=1)
    apply, check = workspace.apply_changes, pipeline.check
    stages = []

    def available(slot):
        if not slot.acquire(blocking=False):
            return False
        slot.release()
        return True

    def observe(label):
        metrics = engine.metrics("a", run["run_id"])
        stages.append((label, available(engine.git_capacity), available(engine.test_capacity),
                       metrics["validations_active"]))

    def apply_patch(*args, **kwargs):
        observe("git")
        return apply(*args, **kwargs)

    def validate(*args, **kwargs):
        observe("test")
        return check(*args, **kwargs)

    monkeypatch.setattr(workspace, "apply_changes", apply_patch)
    monkeypatch.setattr(pipeline, "check", validate)
    asyncio.run(engine._execute(job))
    assert stages == [("git", False, True, 0), ("test", True, False, 1)]
    assert available(engine.git_capacity) and available(engine.test_capacity)
    assert engine.metrics("a", run["run_id"])["validations_active"] == 0
    assert engine.store.run("a", run["run_id"])["status"] == "review_pending"


def test_only_overlapping_identical_snapshot_reads_are_shared(tmp_path, monkeypatch):
    engine = Dispatcher(tmp_path / "home", git_slots=2)
    job = {"project_id": "a", "run_id": "r", "base_commit": "a" * 40,
           "task": {"read_paths": ["spec.md"]}, "dependencies": []}
    started, release = threading.Event(), threading.Event()
    reads = []

    def read(root, storage, request):
        reads.append(request)
        started.set()
        assert release.wait(5)
        return request["base_commit"], {"spec.md": "input"}

    monkeypatch.setattr(pipeline, "inputs", read)

    async def perform():
        callers = [asyncio.create_task(engine._read_inputs(tmp_path, job)) for _ in range(3)]
        try:
            assert await asyncio.to_thread(started.wait, 5)
            callers[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await callers[0]
        finally:
            release.set()
        first, second = await asyncio.gather(*callers[1:])
        assert len(reads) == 1
        first[1].clear()
        assert second == (job["base_commit"], {"spec.md": "input"})
        # A finished read is not a cache. Dependencies may change the effective base.
        dependent = job | {"dependencies": [{"evidence": {"commit": "b" * 40}}]}
        await asyncio.gather(*(
            engine._read_inputs(tmp_path, request)
            for request in (job, job | {"run_id": "other"}, job | {"project_id": "b"},
                            job | {"base_commit": "c" * 40}, job | {"task": {"read_paths": ["x"]}},
                            dependent, dependent)
        ))
        assert len(reads) == 8
        assert not engine._reads

    asyncio.run(perform())


def test_failed_shared_read_is_evicted(tmp_path, monkeypatch):
    engine = Dispatcher(tmp_path / "home")
    job = {"project_id": "a", "run_id": "r", "base_commit": "a" * 40,
           "task": {"read_paths": ["spec.md"]}, "dependencies": []}
    calls = []

    def read(root, storage, request):
        calls.append(request)
        if len(calls) == 1:
            raise HarnessError("GIT_FAILED", "Simulated snapshot failure")
        return request["base_commit"], {"spec.md": "ok"}

    monkeypatch.setattr(pipeline, "inputs", read)

    async def perform():
        failed = await asyncio.gather(
            engine._read_inputs(tmp_path, job), engine._read_inputs(tmp_path, job), return_exceptions=True,
        )
        assert all(isinstance(exc, HarnessError) and exc.code == "GIT_FAILED" for exc in failed)
        assert await engine._read_inputs(tmp_path, job) == (job["base_commit"], {"spec.md": "ok"})
        assert len(calls) == 2 and not engine._reads

    asyncio.run(perform())
