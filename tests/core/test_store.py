import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import pytest

from hybrid_harness.errors import HarnessError
from hybrid_harness.orchestration import Store
from hybrid_harness.orchestration import store as store_module
from hybrid_harness.orchestration.schema import MIGRATIONS

BASE = "a" * 40
PATCH = "b" * 64


@contextmanager
def error(code):
    with pytest.raises(HarnessError) as caught:
        yield
    assert caught.value.code == code


@pytest.fixture
def store(tmp_path):
    database = Store(tmp_path / "очередь SQLite" / "data.sqlite3")
    database.register("alpha", str(tmp_path / "проект А"))
    return database


def task(key, deps=(), paths=(), risk="low"):
    return {
        "schema_version": 1, "idempotency_key": f"task-{key}", "task_key": key, "kind": "edit",
        "goal": f"Change fixture {key}", "depends_on": list(deps), "read_paths": [],
        "write_paths": list(paths), "acceptance": ["Pass the independent check"],
        "test_profile": "fixture", "max_output_tokens": 1000, "risk": risk,
    }


def batch(*tasks, key="batch"):
    return {"schema_version": 1, "idempotency_key": key, "tasks": list(tasks)}


def submit(store, *tasks, key="batch", project="alpha", **kwargs):
    return store.submit(project, batch(*tasks, key=key), BASE, **kwargs)


def evidence(patch=PATCH, passed=True, **details):
    return {"base_commit": BASE, "patch_sha256": patch, "passed": passed} | details


def review(store, job, verdict="approve", patch=PATCH, **kwargs):
    return store.review(
        job["project_id"], job["task_id"],
        {"verdict": verdict, "base_commit": BASE, "patch_sha256": patch, "findings": [{"condition": "verify"}]},
        **kwargs,
    )


def validate(store, job, patch=PATCH, passed=True, **details):
    store.save_response(job["attempt_id"], {"outcome": "proposed", "changes": []})
    return store.validated(job["attempt_id"], evidence(patch, passed, **details))


def test_submission_replays_and_conflicts_are_atomic(store):
    original = submit(store, task("one"))
    assert submit(store, task("one")) == original | {"replayed": True}
    with error("IDEMPOTENCY_CONFLICT"):
        submit(store, task("two"))
    with error("IDEMPOTENCY_CONFLICT"):
        submit(store, task("one"), workers=1)
    with error("IDEMPOTENCY_CONFLICT"):
        submit(store, task("one"), provider="deepseek")
    assert store.submit("alpha", batch(task("one")), "1" * 40)["run_id"] == original["run_id"]
    assert len(store.status("alpha")["runs"]) == 1
    assert store.resolve_project(run_id=original["run_id"]) == "alpha"
    assert store.resolve_project(task_id=original["task_ids"]["one"]) == "alpha"


@pytest.mark.parametrize("tasks", [
    [task("a", ["b"]), task("b", ["a"])],
    [task("a", ["a"])],
    [task("a", ["missing"])],
    [task("a"), task("a")],
])
def test_bad_graph_rolls_back(store, tasks):
    before = store.events("alpha")
    with error("INVALID_GRAPH"):
        submit(store, *tasks)
    assert store.status("alpha")["runs"] == []
    assert store.events("alpha") == before


def test_graph_waits_for_acceptance_and_pins_transitive_evidence(store):
    run = submit(store, task("third", ["second", "first"]), task("second", ["first"]), task("first"))
    first = store.claim()
    assert first["task_key"] == "first"
    assert store.claim() is None
    validate(store, first, commit="1" * 40)
    assert store.claim() is None
    review(store, first, source="mock")
    second = store.claim()
    assert second["task_key"] == "second"
    assert second["dependencies"][0]["evidence"]["commit"] == "1" * 40
    validate(store, second, commit="2" * 40)
    review(store, second, source="mock")
    third = store.claim()
    assert [item["task_key"] for item in third["dependencies"]] == ["first", "second"]
    validate(store, third)
    review(store, third, source="mock")
    assert store.run("alpha", run["run_id"])["status"] == "accepted"
    assert store.events("alpha", run["run_id"])["done"]


@pytest.mark.parametrize("limit", [5, 30])
def test_concurrent_claims_respect_limit(store, limit):
    run = submit(store, *(task(f"t{i}", paths=[f"data/{i}"]) for i in range(30)), workers=30)
    simultaneous = threading.Barrier(30)

    def claim(_):
        simultaneous.wait(timeout=10)
        return store.claim(limit=limit)

    with ThreadPoolExecutor(max_workers=30) as workers:
        jobs = [job for job in workers.map(claim, range(30)) if job is not None]
    assert len(jobs) == len({job["task_id"] for job in jobs}) == limit
    assert len({job["attempt_id"] for job in jobs}) == limit
    assert store.status("alpha", run["run_id"])["peak"] == limit


def test_path_lock_overlaps_prefix_case_and_unicode_only_within_project(store, tmp_path):
    store.register("beta", str(tmp_path / "beta"))
    submit(store, task("parent", paths=["Café"]), task("child", paths=["CAFE\u0301/item"]),
           task("sibling", paths=["Cafeteria/item"]))
    submit(store, task("other", paths=["Café/item"]), project="beta")
    assert store.claim()["task_key"] == "parent"
    assert store.claim()["task_key"] == "other"
    assert store.claim()["task_key"] == "sibling"
    assert store.claim() is None


def test_project_round_robin_and_scoped_reads(store, tmp_path):
    store.register("beta", str(tmp_path / "beta"))
    alpha = submit(store, task("a1"), task("a2"))
    beta = submit(store, task("b1"), task("b2"), project="beta")
    jobs = [store.claim() for _ in range(4)]
    assert [job["project_id"] for job in jobs] == ["alpha", "beta", "alpha", "beta"]
    with error("NOT_FOUND"):
        store.result("alpha", beta["task_ids"]["b1"])
    with error("NOT_FOUND"):
        store.result("alpha", alpha["task_ids"]["a1"], jobs[1]["attempt_id"])
    with error("NOT_FOUND"):
        store.events("alpha", beta["run_id"])
    with error("NOT_FOUND"):
        store.cancel("beta", alpha["task_ids"]["a1"], "wrong project")


def test_cancel_invalidates_lease_and_only_blocks_dependent_branch(store):
    ids = submit(store, task("first"), task("second", ["first"]), task("third", ["second"]), task("other"))["task_ids"]
    running = store.claim()
    assert running["task_key"] == "first"
    cancelled = store.cancel("alpha", running["task_id"], "owner requested")
    assert cancelled["status"] == "cancelled"
    assert store.cancel("alpha", running["task_id"], "again")["already_finished"]
    with error("STALE_ATTEMPT"):
        store.save_response(running["attempt_id"], {"late": True})
    with error("STALE_ATTEMPT"):
        store.heartbeat(running["attempt_id"])
    assert store.result("alpha", ids["second"])["status"] == "blocked"
    assert store.result("alpha", ids["third"])["status"] == "blocked"
    assert store.claim()["task_key"] == "other"


def test_review_against_old_patch_or_failed_checks_and_two_revisions(store):
    submit(store, task("one"))
    first = store.claim()
    validate(store, first, passed=False)
    with error("CHECKS_FAILED"):
        review(store, first)
    receipt = review(store, first, verdict="revise", idempotency_key="r1")
    assert review(store, first, verdict="revise", idempotency_key="r1") == receipt | {"replayed": True}
    with error("IDEMPOTENCY_CONFLICT"):
        review(store, first, verdict="escalate", idempotency_key="r1")
    second = store.claim()
    assert second["revision"] == 1
    assert second["previous_attempt_id"] == first["attempt_id"]
    assert "verify" in second["revision_feedback"]
    new_patch = "c" * 64
    validate(store, second, patch=new_patch)
    with error("STALE_REVIEW"):
        review(store, first)
    review(store, second, verdict="revise", patch=new_patch)
    third = store.claim()
    assert third["revision"] == 2
    validate(store, third)
    last = review(store, third, verdict="revise")
    assert last["status"] == "blocked"
    assert last["reason"] == "revision_limit"
    assert store.claim() is None


def test_independent_approval_has_trusted_source(store):
    submit(store, task("high", risk="high"))
    job = store.claim()
    validate(store, job)
    assert review(store, job)["remaining_checks"] == ["independent_review"]
    assert review(store, job, source="mock")["status"] == "review_pending"
    assert review(store, job, source="owner")["status"] == "accepted"
    assert [item["source"] for item in store.result("alpha", job["task_id"])["reviews"]] == [
        "advisory", "mock", "owner",
    ]


def test_expired_running_mock_requeues_and_ignores_old_owner(store, monkeypatch):
    monkeypatch.setattr(store_module.time, "time", lambda: 100.0)
    submit(store, task("one"))
    first = store.claim(lease_seconds=10)
    store.sent(first["attempt_id"])
    assert store.heartbeat(first["attempt_id"], lease_seconds=20)["lease_until"] == 120
    monkeypatch.setattr(store_module.time, "time", lambda: 119.0)
    assert store.recover()["requeued"] == 0
    monkeypatch.setattr(store_module.time, "time", lambda: 120.0)
    assert store.recover()["requeued"] == 1
    second = store.claim()
    assert second["attempt_id"] != first["attempt_id"]
    assert second["generation"] == 2
    assert second["task_id"] == first["task_id"]
    with error("STALE_ATTEMPT"):
        store.validated(first["attempt_id"], evidence())


def test_restart_reuses_durable_response_and_never_reserves_again(store):
    submit(store, task("one"), provider="deepseek")
    original = store.claim()
    store.sent(original["attempt_id"])
    response = {"summary": "x" * (65 * 1024)}
    store.save_response(original["attempt_id"], response)
    reopened = Store(store.db_path)
    assert reopened.recover(force=True)["validating"] == 1

    def reserved(connection, job):
        pytest.fail("A saved response must resume validation without a new provider reserve")

    retry = reopened.claim(reserve=reserved)
    assert retry is not None
    assert retry["stage"] == "validate"
    assert retry["response"] == response
    assert retry["attempt_id"] != original["attempt_id"]
    assert retry["resumed_from_attempt_id"] == original["attempt_id"]
    with error("STALE_ATTEMPT"):
        store.validated(original["attempt_id"], evidence())
    reopened.validated(retry["attempt_id"], evidence())
    assert reopened.recover(force=True)["attempts"] == []
    assert reopened.result("alpha", original["task_id"])["attempt_count"] == 1
    history = reopened.attempts("alpha", original["task_id"])
    assert [attempt["attempt_status"] for attempt in history] == ["superseded", "review_pending"]


def test_live_send_intent_recovery_holds_reserve_and_blocks_blind_replay(store):
    run = submit(store, task("possibly-sent"), task("not-sent"), provider="deepseek")
    sent = store.claim()
    unsent = store.claim()
    store.sent(sent["attempt_id"])
    observed = {}

    def settle(connection, job, outcome):
        observed[job["task_key"]] = outcome
        assert connection.in_transaction

    recovered = store.recover(force=True, settle=settle)
    assert recovered["usage_unknown"] == recovered["requeued"] == 1
    assert observed == {"possibly-sent": "usage_unknown", "not-sent": "released"}
    assert store.resume("alpha", run["run_id"])["resumed"] == []
    assert store.claim()["task_id"] == unsent["task_id"]
    assert store.claim() is None
    assert store.resume("alpha", run["run_id"], can_retry=lambda _conn, _job: True)["resumed"] == [sent["task_id"]]


def test_budget_hook_rollback_and_independent_work_continue(store, tmp_path):
    store.register("beta", str(tmp_path / "beta"))
    submit(store, task("a1"), task("a2", ["a1"]))
    submit(store, task("b1"), project="beta")
    with store.transaction() as connection:
        connection.execute("CREATE TABLE hold (attempt_id TEXT PRIMARY KEY REFERENCES attempts)")

    def reserve(connection, job):
        connection.execute("INSERT INTO hold VALUES (?)", (job["attempt_id"],))
        if job["project_id"] == "alpha":
            raise HarnessError("BUDGET_EXHAUSTED", "cap reached")

    assert store.claim(reserve=reserve)["project_id"] == "beta"
    with store.transaction() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hold").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1
    assert store.status("alpha")["counts"] == {"blocked": 2}


def test_initialize_submit_and_mark_acceptance_atomically(store):
    with store.transaction() as connection:
        connection.execute("CREATE TABLE initialized (run_id TEXT REFERENCES runs)")
        connection.execute("CREATE TABLE accepted (attempt_id TEXT REFERENCES attempts)")

    def initialize(connection, run_id):
        connection.execute("INSERT INTO initialized VALUES (?)", (run_id,))

    def invalid_initialize(connection, run_id):
        initialize(connection, run_id)
        raise HarnessError("HOOK_FAILED", "Initialization failed")

    with error("HOOK_FAILED"):
        submit(store, task("one"), initialize=invalid_initialize)
    run = submit(store, task("one"), initialize=initialize)
    assert submit(store, task("one"), initialize=invalid_initialize)["replayed"]
    job = store.claim()
    validate(store, job)

    def mark_accepted(connection, attempt_id):
        connection.execute("INSERT INTO accepted VALUES (?)", (attempt_id,))

    def reject_mark(connection, attempt_id):
        mark_accepted(connection, attempt_id)
        raise HarnessError("HOOK_FAILED", "Settlement failed")

    with error("HOOK_FAILED"):
        review(store, job, accepted=reject_mark)
    assert store.result("alpha", job["task_id"])["status"] == "review_pending"
    assert review(store, job, accepted=mark_accepted)["status"] == "accepted"
    with store.transaction() as connection:
        assert [row[0] for row in connection.execute("SELECT * FROM initialized")] == [run["run_id"]]
        assert [row[0] for row in connection.execute("SELECT * FROM accepted")] == [job["attempt_id"]]


def test_confirmed_rate_limits_queue_two_separately_reserved_retries(store, monkeypatch):
    monkeypatch.setattr(store_module.time, "time", lambda: 100.0)
    submit(store, task("one"), provider="deepseek")
    reserved = []
    released = []

    def reserve(connection, job):
        assert connection.in_transaction
        reserved.append(job["attempt_id"])

    def settle(connection, job, outcome):
        assert connection.in_transaction
        released.append((job["attempt_id"], outcome))

    first = store.claim(reserve=reserve)
    store.sent(first["attempt_id"])
    result = store.postpone(first["attempt_id"], "RATE_LIMITED", 25, settle=settle)
    assert result["retry_not_before"] == 125
    assert store.claim() is None
    monkeypatch.setattr(store_module.time, "time", lambda: 125.0)
    second = store.claim(reserve=reserve)
    assert second["network_retry"] == 1
    store.sent(second["attempt_id"])
    store.postpone(second["attempt_id"], "RATE_LIMITED", 0, settle=settle)
    third = store.claim(reserve=reserve)
    assert third["network_retry"] == 2
    assert third["revision"] == 0
    assert third["generation"] == 3
    with error("RETRY_LIMIT"):
        store.postpone(third["attempt_id"], "RATE_LIMITED", 0, settle=settle)
    assert [attempt_id for attempt_id, _ in released] == reserved[:2]
    assert set(outcome for _, outcome in released) == {"released"}


@pytest.mark.parametrize("previous_sends", [0, 1, 2])
def test_shared_http_pause_does_not_spend_a_retry(tmp_path, monkeypatch, previous_sends):
    from hybrid_harness.dispatch import Dispatcher
    from hybrid_harness.providers import ProviderError

    monkeypatch.setattr(store_module.time, "time", lambda: 10.0)
    engine = Dispatcher(tmp_path / "home")
    store = engine.store
    store.register("alpha", str(tmp_path / "synthetic"))
    submit(store, task("one"), provider="live")
    for _ in range(previous_sends):
        job = store.claim()
        store.sent(job["attempt_id"])
        store.postpone(job["attempt_id"], "rate_limited", 0)
    for index in range(4):
        job = store.claim()
        assert job["network_retry"] == previous_sends
        engine._provider_failure(job, ProviderError(
            "rate_limited", "Shared pause before dispatch", disposition="not_sent", retry_after=1,
        ))
        assert store.claim() is None
        row = store.status("alpha")["tasks"][0]
        assert row["status"] == "queued" and row["network_retry"] == previous_sends
        assert row["sent_at"] is None
        monkeypatch.setattr(store_module.time, "time", lambda index=index: 11.0 + index)
    next_job = Store(store.db_path).claim()
    assert next_job["network_retry"] == previous_sends
    assert engine.metrics("alpha")["http_calls"] == 0


def test_shared_http_pause_cannot_hide_a_sent_request(store):
    submit(store, task("one"), provider="live")
    job = store.claim()
    store.sent(job["attempt_id"])
    with error("INVALID_RETRY"):
        store.postpone(job["attempt_id"], "provider_cooldown", 1, shared_pause=True)
    assert store.status("alpha")["tasks"][0]["status"] == "running"


def test_busy_sqlite_has_stable_retryable_error(store, monkeypatch):
    original = store._connect

    def short_timeout():
        connection = original()
        connection.execute("PRAGMA busy_timeout = 10")
        return connection

    monkeypatch.setattr(store, "_connect", short_timeout)
    with closing(sqlite3.connect(store.db_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with error("DATABASE_BUSY"):
            submit(store, task("one"))
        writer.rollback()
    assert submit(store, task("one"))["status"] == "queued"


def test_migration_creates_verified_restorable_backup(tmp_path):
    filename = tmp_path / "prior.db"
    with closing(sqlite3.connect(filename)) as raw:
        for migration in MIGRATIONS[0]:
            raw.execute(migration)
        raw.execute("PRAGMA user_version = 1")
        raw.execute("INSERT INTO projects VALUES ('p', '/example', '', 0)")
        raw.commit()
    migrated = Store(filename)
    assert migrated.project("p")["root"] == "/example"
    [backup] = tmp_path.glob("prior.db.v1.*.backup")
    with closing(sqlite3.connect(backup)) as restored:
        assert restored.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert restored.execute("PRAGMA user_version").fetchone()[0] == 1
        assert restored.execute("SELECT project_id FROM projects").fetchall() == [("p",)]


def test_event_cursor_paginates_without_gaps_or_cross_project_access(store, tmp_path):
    store.register("beta", str(tmp_path / "beta"))
    run = submit(store, task("one"))
    submit(store, task("foreign"), project="beta")
    job = store.claim()
    validate(store, job)
    review(store, job)
    complete = store.events("alpha", run["run_id"])["events"]
    seen = []
    cursor = 0
    while True:
        page = store.events("alpha", run["run_id"], cursor=cursor, limit=1)
        assert all(event["project_id"] == "alpha" for event in page["events"])
        seen.extend(page["events"])
        cursor = page["next_cursor"]
        if not page["has_more"]:
            assert page["done"]
            break
    assert seen == complete
