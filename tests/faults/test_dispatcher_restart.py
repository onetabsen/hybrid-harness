import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hybrid_harness import demo, workspace
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.service import Service

CHILD = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcher_fault_child.py"
PROJECT = "crash-test"
EXIT_AT_CHECKPOINT = 79


def child(home, run_id, *, boundary="", expect="review_pending", live=False):
    env = {name: os.environ[name] for name in (
        "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR",
    ) if name in os.environ}
    return subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(CHILD), str(home), expect, boundary,
         "live" if live else "mock", run_id],
        cwd=home.parent, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, timeout=50, check=False, encoding="utf-8",
    )


def diagnose(result):
    return f"child exit {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


@pytest.fixture
def crash_project(tmp_path):
    home = tmp_path / "dispatcher"
    root = demo.create_repo(tmp_path / "Repo cбой", "load")
    dispatcher = Dispatcher(home)
    dispatcher.store.register(PROJECT, str(root), "load")
    base = workspace.head(root)

    def submit(*, live=False):
        batch = demo.plan("load", "qa-abrupt-exit")
        batch["tasks"] = batch["tasks"][:1]
        run = dispatcher.store.submit(PROJECT, batch, base, provider="live" if live else "mock", workers=1)
        return run["run_id"], run["task_ids"]["slot-01"]

    return dispatcher, home, root, base, submit


@pytest.mark.integration
@pytest.mark.parametrize("stage", [
    "claimed",
    "saved",
    "materialized",
    "validated",
])
def test_restart_recovers_each_persisted_boundary(crash_project, stage):
    dispatcher, home, root, base, submit = crash_project
    store = dispatcher.store
    run, task = submit()
    interrupted = child(home, run, boundary=stage)
    assert interrupted.returncode == EXIT_AT_CHECKPOINT, diagnose(interrupted)
    markers = (home.parent / "checkpoint.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(markers) == 1
    marker = json.loads(markers[0])
    assert marker["stage"] == stage and marker["run_id"] == run
    before = store.result(PROJECT, task)
    assert before["attempt_id"] == marker["attempt_id"]
    expected_state = {
        "claimed": "running", "saved": "validating", "materialized": "validating",
        "validated": "review_pending",
    }
    assert before["status"] == expected_state[stage]
    assert (before["response"] is not None) == (stage != "claimed")
    assert (before["evidence"] is not None) == (stage == "validated")
    assert not (root / "out" / "slot-01.json").exists()

    resumed = child(home, run)
    assert resumed.returncode == 0, diagnose(resumed)
    assert json.loads(resumed.stdout)["status"] == "review_pending"
    current = store.result(PROJECT, task)
    assert current["evidence"]["state"] == "PASS"
    assert current["attempt_count"] == (2 if stage == "claimed" else 1)
    metrics = dispatcher.metrics(PROJECT, run)
    assert metrics["http_calls"] == 0
    assert metrics["mock_calls"] == 1
    assert metrics["mock_active"] == metrics["validations_active"] == 0
    if stage != "claimed":
        assert current["response"] == before["response"]
    if stage == "validated":
        assert current["attempt_id"] == before["attempt_id"]
        assert current["evidence"] == before["evidence"]
    events = store.events(PROJECT, run, limit=500)["events"]
    assert sum(event["type"] == "response_saved" for event in events) == 1
    assert sum(event["data"].get("status") == "review_pending" for event in events) == 1

    decision = {
        "base_commit": base, "patch_sha256": current["patch_sha256"], "verdict": "approve", "findings": [],
    }
    accepted = store.review(PROJECT, task, decision, source="owner", idempotency_key="qa-review-once")
    assert accepted["status"] == "accepted"
    first_candidate = Service(dispatcher)(PROJECT, "integrate", {"run_id": run, "apply": True}, owner=True)
    assert first_candidate["replayed"] is False
    manifest_path = Path(first_candidate["manifest"])
    manifest = manifest_path.read_bytes()
    accepted_restart = child(home, run, expect="accepted")
    assert accepted_restart.returncode == 0, diagnose(accepted_restart)
    replay = store.review(PROJECT, task, decision, source="owner", idempotency_key="qa-review-once")
    assert replay == {**accepted, "replayed": True}
    final = store.result(PROJECT, task)
    assert len(final["reviews"]) == 1 and final["evidence"] == current["evidence"]
    assert dispatcher.metrics(PROJECT, run)["mock_calls"] == 1
    replayed_candidate = Service(dispatcher)(PROJECT, "integrate", {"run_id": run, "apply": True}, owner=True)
    assert replayed_candidate == {**first_candidate, "replayed": True}
    assert manifest_path.read_bytes() == manifest
    assert json.loads(manifest)["patch_sha256"] == first_candidate["patch_sha256"]
    events = store.events(PROJECT, run, limit=500)["events"]
    assert sum(event["type"] == "candidate_prepared" for event in events) == 1

    storage = dispatcher.storage(PROJECT)
    candidate = workspace.compose(root, base, [final["evidence"]["commit"]], storage=storage)
    path = "out/slot-01.json"
    files = workspace.read_snapshot(root, candidate["commit"], [path], storage=storage)
    assert json.loads(files[path]) == {"slot": 1}
    assert Path(replayed_candidate["path"]).read_text(encoding="utf-8") == candidate["diff"]
    assert [line for line in candidate["diff"].splitlines() if line.startswith("diff --git ")] == [
        f"diff --git a/{path} b/{path}",
    ]
    assert workspace.head(root) == base
    assert not (root / path).exists()


@pytest.mark.integration
@pytest.mark.parametrize("stage", ["sent", "transport"])
def test_restart_holds_uncertain_send_without_retry(crash_project, stage):
    dispatcher, home, root, base, submit = crash_project
    store = dispatcher.store
    run, task = submit(live=True)
    interrupted = child(home, run, boundary=stage, live=True)
    assert interrupted.returncode == EXIT_AT_CHECKPOINT, diagnose(interrupted)
    journal = home.parent / "transport.jsonl"
    marks = journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []
    assert marks == (['{"stage": "entered"}'] if stage == "transport" else [])
    if stage == "sent":
        checkpoint = (home.parent / "checkpoint.jsonl").read_text(encoding="utf-8")
        assert json.loads(checkpoint)["stage"] == "sent"

    before = store.result(PROJECT, task)
    assert before["sent_at"] is not None and before["response"] is None
    restart = child(home, run, expect="blocked", live=True)
    assert restart.returncode == 0, diagnose(restart)
    after = store.result(PROJECT, task)
    assert (after["status"], after["reason"]) == ("blocked", "usage_unknown")
    assert after["attempt_id"] == before["attempt_id"]
    assert after["attempt_count"] == 1 and after["response"] is None and after["evidence"] is None
    retry = store.resume(PROJECT, run)
    assert retry["resumed"] == []
    second_restart = child(home, run, expect="blocked", live=True)
    assert second_restart.returncode == 0, diagnose(second_restart)
    assert (journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []) == marks
    assert dispatcher.metrics(PROJECT, run)["http_active"] == 0
    with store.transaction() as con:
        costs = dispatcher.ledger.get_cost(con, project_id=PROJECT, run_id=run)
    (cost,) = costs["attempts"]
    cny = costs["totals_by_currency"]["CNY"]
    assert cost["state"] == "unknown"
    assert cny["requests"] == 1
    assert cny["unresolved_micros"] == cost["reserve_micros"] > 0
    assert cny["reserved_micros"] == cny["settled_micros"] == 0
    assert workspace.head(root) == base
    assert not (root / "out" / "slot-01.json").exists()


@pytest.mark.integration
def test_restart_after_live_response_preserves_one_settlement(crash_project):
    dispatcher, home, root, base, submit = crash_project
    store = dispatcher.store
    run, task = submit(live=True)
    crashed = child(home, run, boundary="saved", live=True)
    assert crashed.returncode == EXIT_AT_CHECKPOINT, diagnose(crashed)
    checkpoint = (home.parent / "checkpoint.jsonl").read_text(encoding="utf-8")
    assert json.loads(checkpoint)["stage"] == "saved"
    before = store.result(PROJECT, task)
    assert before["sent_at"] is not None
    assert before["response"] and before["evidence"] is None

    restarted = child(home, run, live=True)
    assert restarted.returncode == 0, diagnose(restarted)
    proof = store.result(PROJECT, task)
    assert proof["response"] == before["response"]
    assert proof["attempt_count"] == 1
    assert proof["evidence"]["state"] == "PASS"
    service = Service(dispatcher)
    decision = {
        "base_commit": base, "patch_sha256": proof["patch_sha256"],
        "verdict": "approve", "findings": [],
    }
    confirmation = {"task_id": task, "decision": decision, "apply": True}
    result = service(PROJECT, "owner_review", confirmation, owner=True)
    assert result["status"] == "accepted"
    costs = service(PROJECT, "get_cost", {"run_id": run})
    (cost,) = costs["attempts"]
    assert cost["state"] == "settled"
    actual = costs["totals_by_currency"]["CNY"]
    assert actual["requests"] == actual["accepted_attempts"] == 1
    assert actual["cache_hit_tokens"] == 5
    assert actual["settled_micros"] == actual["accepted_micros"] == 41
    assert actual["reserved_micros"] == actual["unresolved_micros"] == 0
    journal = home.parent / "transport.jsonl"
    assert [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()] == [
        {"stage": "entered"},
    ]
    assert workspace.head(root) == base
