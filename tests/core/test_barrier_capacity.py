"""Exercise load proof admissions without Git processes or network access."""

import asyncio
from types import SimpleNamespace

import pytest

from hybrid_harness import demo, dispatch
from hybrid_harness.dispatch import Dispatcher, Workload
from hybrid_harness.errors import HarnessError
from hybrid_harness.orchestration import store as state


@pytest.fixture
def clock(monkeypatch):
    frozen = SimpleNamespace(now=1_800_000_000.0)
    frozen.time = lambda: frozen.now
    frozen.time_ns = lambda: int(frozen.now * 1_000_000_000)
    monkeypatch.setattr(dispatch, "time", frozen)
    monkeypatch.setattr(state, "time", frozen)
    return frozen


def submit(engine, project, *, target=None, provider="mock"):
    engine.store.register(project, str(engine.home.parent / project), "load" if target else "")
    batch = demo.plan("load", project + "-batch")
    if target:
        return engine.submit(project, batch, "a" * 40, workers=target, scenario="load")
    batch["tasks"] = batch["tasks"][:2]
    return engine.store.submit(project, batch, "a" * 40, provider=provider)


def claim(engine, *, lease_seconds=60):
    job = engine.store.claim(limit=engine.slots, lease_seconds=lease_seconds, eligible=engine._eligible)
    assert job is not None
    return job


@pytest.mark.parametrize("slots", [5, 6])
@pytest.mark.usefixtures("clock")
def test_started_proof_reserves_capacity_until_durable_proof(tmp_path, slots):
    engine = Dispatcher(tmp_path / "home", slots=slots)
    proven = submit(engine, "proven", target=5)
    with engine.store.transaction() as con:
        con.execute("INSERT INTO barrier_proofs VALUES (?,?,?)", (proven["run_id"], 5, 1))
    active = claim(engine)
    assert active["run_id"] == proven["run_id"]
    pending = submit(engine, "pending", target=5)
    first = claim(engine)
    assert first["run_id"] == pending["run_id"]
    assert [claim(engine)["run_id"] for _ in range(slots - 2)] == [pending["run_id"]] * (slots - 2)
    if slots == 5:
        engine.store.cancel("proven", active["task_id"], "fixture releases a slot")
        assert claim(engine)["run_id"] == pending["run_id"]

    with engine.store.transaction() as con:
        con.execute("INSERT INTO barrier_proofs VALUES (?,?,?)", (pending["run_id"], 5, 2))
    engine.store.cancel("pending", first["task_id"], "fixture releases a slot")
    assert claim(engine)["run_id"] == proven["run_id"]


@pytest.mark.parametrize("condition", ["expired", "cancelled", "validating", "smaller_pool"])
def test_inactive_or_unreachable_proof_leaves_room_for_another_run(tmp_path, clock, condition):
    home = tmp_path / "home"
    engine = Dispatcher(home, slots=5)
    old = submit(engine, "old", target=5)
    assert claim(engine, lease_seconds=1)["run_id"] == old["run_id"]
    if condition == "expired":
        clock.now += 2
    elif condition == "smaller_pool":
        engine = Dispatcher(home, slots=4)
    else:
        if condition == "validating":
            validating = claim(engine)
            engine.store.save_response(validating["attempt_id"], {"base_commit": "a" * 40})
        last_slot = 4 if condition == "cancelled" else 5
        for key, task_id in old["task_ids"].items():
            if int(key.removeprefix("slot-")) > last_slot:
                engine.store.cancel("old", task_id, "fixture removes a proof participant")

    other = submit(engine, "other", target=2)
    assert claim(engine)["run_id"] == other["run_id"]


def test_spare_capacity_obeys_live_cooldown_without_delaying_validation(tmp_path, clock):
    engine = Dispatcher(tmp_path / "home", slots=4)
    live = submit(engine, "live", provider="live")
    saved = claim(engine, lease_seconds=1)
    engine.store.sent(saved["attempt_id"])
    engine.store.save_response(saved["attempt_id"], {"base_commit": "a" * 40})
    clock.now += 2
    assert engine.recover()["validating"] == 1
    with engine.store.transaction() as con:
        con.execute("INSERT INTO outbound_pause VALUES (1,?)", (clock.now + 10,))

    load = submit(engine, "load", target=2)
    assert claim(engine)["run_id"] == load["run_id"]
    resumed = claim(engine)
    assert (resumed["run_id"], resumed["stage"]) == (live["run_id"], "validate")
    assert claim(engine)["run_id"] == load["run_id"]
    assert engine.store.claim(limit=engine.slots, eligible=engine._eligible) is None
    clock.now += 10
    assert claim(engine)["run_id"] == live["run_id"]


def test_capacity_is_computed_once_per_claim(tmp_path):
    engine = Dispatcher(tmp_path / "home", slots=5)
    submit(engine, "pending", target=5)
    claim(engine)
    queries = []
    with engine.store.transaction() as con:
        con.set_trace_callback(queries.append)
        eligible = engine._claim_filter()
        for i in range(600):
            assert not eligible(con, {"run_id": f"other-{i // 30}", "provider": "mock", "status": "queued"})
    assert sum("barrier_proofs" in query for query in queries) == 1


def test_queued_cancellation_wakes_waiters_on_next_scheduler_tick(tmp_path):
    engine = Dispatcher(tmp_path / "home", slots=5)
    batch = submit(engine, "load", target=5)
    rid = batch["run_id"]
    participant = claim(engine)
    barrier = engine._barriers[rid] = Workload(5)

    async def perform():
        waiting = asyncio.create_task(barrier.enter())
        await asyncio.sleep(0)
        engine._check_barriers()
        assert not barrier.ready.is_set()
        queued = [tid for tid in batch["task_ids"].values() if tid != participant["task_id"]]
        for tid in queued[3:]:
            engine.store.cancel("load", tid, "Remove future participants")
        engine._check_barriers()
        assert barrier.ready.is_set() and barrier.broken
        with pytest.raises(HarnessError) as error:
            await waiting
        assert error.value.code == "BARRIER_BROKEN"

    asyncio.run(perform())


def test_departed_participant_cannot_supply_a_later_peak():
    async def perform():
        barrier = Workload(2)
        first = asyncio.create_task(barrier.enter())
        await asyncio.sleep(0)
        assert barrier.entered == 1
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert barrier.entered == 0
        other = asyncio.create_task(barrier.enter())
        await asyncio.sleep(0)
        assert barrier.entered == 1 and not barrier.ready.is_set()
        await asyncio.gather(other, barrier.enter())
        assert barrier.entered == 0

    asyncio.run(perform())


def test_durable_cancellation_precedes_worker_notification(tmp_path):
    engine = Dispatcher(tmp_path / "home", slots=2)
    rid = submit(engine, "load", target=2)["run_id"]

    async def perform():
        async def run(hook):
            await hook()
            return {}

        one = claim(engine)
        first = asyncio.create_task(engine._invoke(one, run, 2))
        await asyncio.sleep(0)
        engine.store.cancel("load", one["task_id"], "Cancel before the coroutine sees the event")
        # The cancelled coroutine still occupies a Python waiter, but not a valid lease.
        second = asyncio.create_task(engine._invoke(claim(engine), run, 2))
        await asyncio.sleep(0)
        assert "reached_ns" in engine.metadata(rid) and engine.metadata(rid)["reached_ns"] is None
        assert not engine._barriers[rid].ready.is_set()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.gather(second, engine._invoke(claim(engine), run, 2))
        assert engine.metadata(rid)["reached_ns"] > 0
        assert not engine._barriers

    asyncio.run(perform())


def test_stop_release_is_not_a_retry_for_a_live_attempt(tmp_path):
    engine = Dispatcher(tmp_path / "home")
    submit(engine, "paid", provider="live")
    job = claim(engine)
    with pytest.raises(HarnessError) as error:
        engine.store.release_mock(job["attempt_id"])
    assert error.value.code == "INVALID_STATE"
    assert engine.store.run("paid", job["run_id"])["counts"] == {"running": 1, "queued": 1}
