"""Independent branches must survive lost data, monitor restarts and malicious input."""

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from hybrid_harness import demo, pipeline, reports, workspace
from hybrid_harness.approval import Authorization
from hybrid_harness.contracts import digest, validate
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.service import Service


@pytest.fixture
def initialized(tmp_path):
    root = demo.create_repo(tmp_path / "Repo", "shop")
    engine = Dispatcher(tmp_path / "state")
    engine.store.register("a", str(root), "shop")
    return engine, Service(engine), root


def test_public_review_cannot_preempt_recovery_receipt(initialized):
    engine, service, root = initialized
    store = engine.store
    engine.submit("a", demo.plan("shop", "receipts"), workspace.head(root), scenario="shop")
    first, second = store.claim(), store.claim()
    for index, job in enumerate([first, second]):
        base = job["base_commit"]
        store.save_response(job["attempt_id"], {"base_commit": base})
        store.validated(job["attempt_id"], {
            "base_commit": base, "patch_sha256": str(index + 1) * 64, "passed": True, "state": "PASS",
        })
    decision = {"base_commit": first["base_commit"], "patch_sha256": "1" * 64, "verdict": "approve",
                "findings": []}
    request = {"task_id": first["task_id"], "decision": decision}
    for prefix in (":auto:", ":exec:"):
        invalid = request | {"idempotency_key": prefix + second["attempt_id"]}
        with pytest.raises(HarnessError):
            service("a", "record_review", invalid)
        with pytest.raises(HarnessError):
            service("a", "owner_review", invalid | {"apply": True}, owner=True)
    public = request | {"idempotency_key": "auto-" + second["attempt_id"]}
    assert service("a", "record_review", public)["status"] == "accepted"
    restarted = Dispatcher(engine.home)
    restarted.recover(force=True)
    restarted.recover(force=True)
    row = restarted.store.result("a", second["task_id"])
    assert row["status"] == "accepted" and len(row["reviews"]) == 1
    assert row["review"]["source"] == "mock"
    assert service("a", "record_review", public)["replayed"]


@pytest.mark.parametrize("cause", ["lost_response", "lost_evidence", "lost_predecessor"])
def test_corrupt_artifact_quarantines_only_affected_branch(initialized, cause):
    engine, service, root = initialized
    store = engine.store
    batch = demo.plan("shop", "proof")
    ack = engine.submit("a", batch, workspace.head(root), scenario="shop")
    original = store.claim()
    first = original["attempt_id"]
    store.save_response(first, {"base_commit": original["base_commit"]})
    if cause != "lost_response":
        store.validated(first, {"base_commit": original["base_commit"], "patch_sha256": "1" * 64, "passed": True})
        if cause == "lost_predecessor":
            store.review("a", original["task_id"], {"base_commit": original["base_commit"],
                         "patch_sha256": "1" * 64, "verdict": "approve", "findings": []}, source="owner")
    with store.transaction() as con:
        if cause == "lost_response":
            con.execute("UPDATE attempts SET response='@broken' WHERE attempt_id=?", (first,))
        else:
            con.execute("UPDATE attempts SET evidence='@broken' WHERE attempt_id=?", (first,))
    engine.recover(force=True)

    async def execute():
        while job := store.claim():
            await engine._execute(job)

    asyncio.run(execute())
    view = service("a", "get_status", {"run_id": ack["run_id"]})
    table = {row["task_key"]: row for row in view["tasks"]}
    target = "summary" if cause == "lost_predecessor" else "discount"
    assert table[target]["status"] == "blocked" and table[target]["reason"] == "ARTIFACT_CORRUPT"
    assert all(table[key]["status"] == "accepted" for key in ("returns", "shipping", "stock", "rewards"))
    if cause != "lost_predecessor":
        assert table["summary"]["reason"] == "dependency_blocked"
    assert view["status"] == "blocked"


def test_replay_manifest_rejects_modified_check_and_restores_missing_file(initialized):
    engine, service, _ = initialized
    ack = service("a", "submit_task", demo.plan("shop")["tasks"][1])
    asyncio.run(engine._execute(engine.store.claim()))
    tid = next(iter(ack["task_ids"].values()))
    row = engine.store.result("a", tid)
    service("a", "record_review", {"task_id": tid, "decision": pipeline.decision(row["task"], row["evidence"])})
    args = {"run_id": row["run_id"], "apply": True}
    first = service("a", "integrate", args, owner=True)
    file = Path(first["manifest"])
    contents = file.read_bytes()
    file.unlink()
    assert service("a", "integrate", args, owner=True)["replayed"]
    assert file.read_bytes() == contents
    modified = json.loads(contents)
    modified["checks"] = []
    file.write_text(json.dumps(modified), encoding="utf-8")
    with pytest.raises(HarnessError) as err:
        service("a", "integrate", args, owner=True)
    assert err.value.code == "CANDIDATE_CONFLICT" and json.loads(file.read_bytes())["checks"] == []


def test_analysis_requires_the_verified_payload_in_review(initialized):
    engine, service, _ = initialized
    task = demo.plan("shop")["tasks"][1]
    task.update(kind="analysis", write_paths=[], test_profile="analysis-only")
    tid = service("a", "submit_task", task)["task_ids"][task["task_key"]]
    asyncio.run(engine._execute(engine.store.claim()))
    row = engine.store.result("a", tid)
    packet = reports.review_materials(row)
    assert packet["untrusted_analysis"]["summary"] == row["response"]["result"]["summary"]
    row["response"]["result"]["summary"] = "substituted analysis"
    with pytest.raises(HarnessError) as err:
        reports.review_materials(row)
    assert err.value.code == "ARTIFACT_CORRUPT"


def test_manual_feedback_has_a_separate_outbound_grant():
    task = demo.plan("shop")["tasks"][1]
    grant = digest({"task": task, "context": {}})
    values = {"project_id": "a", "base_commit": "a" * 40, "task": task, "revision": 1,
              "revision_feedback": "New data written by a reviewer"}
    policy = Authorization("a", "a" * 40, time.time() + 60, frozenset([grant]), True)
    with pytest.raises(HarnessError) as missing:
        policy.check(values, {})
    assert missing.value.code == "CONSENT_REQUIRED"
    extra = digest({"input_sha256": grant, "revision_feedback": values["revision_feedback"]})
    extended = Authorization("a", "a" * 40, time.time() + 60, frozenset([grant, extra]), True)
    assert extended.check(values, {}) == grant


def test_agent_pagination_scope_and_managed_subscriptions(initialized):
    engine, service, _ = initialized
    batch = demo.plan("shop", "test-paging")
    preview = service("a", "preview", {"payload": batch}, owner=True)
    assert preview["tasks"][-1]["pending"] == "DEPENDENCY_PENDING"
    ack = service("a", "submit_batch", batch)
    first = service("a", "get_status", {"limit": 4})
    assert first["total_rows"] == 6 and len(first["tasks"]) == 4 and first["next_cursor"] == 4
    second = service("a", "get_status", {"cursor": first["next_cursor"], "limit": 4})
    assert not second["has_more"]
    assert {t["task_id"] for t in first["tasks"] + second["tasks"]} == set(ack["task_ids"].values())
    details = service("a", "context_preview", {"task_id": ack["task_ids"]["discount"]}, owner=True)
    assert details["input_sha256"] == preview["tasks"][0]["input_sha256"] and not details["sent"]
    assert "Install exactly" not in repr(details)
    engine.store.claim()
    events = service("a", "get_events", {"run_id": ack["run_id"]})
    assert "global_active" not in repr(events)
    monitor = Path(service("a", "monitor", {"run_id": ack["run_id"]}, owner=True)["path"])
    monitor.unlink()
    Service(engine).refresh_monitors(online=False)
    assert monitor.exists()


@pytest.mark.parametrize("name", ["credentials.store", ".aws/config", ".hybrid_local/agent.py", "docs/.NPMRC",
                                  "private/a.txt", ".pypirc", "folder/.netrc"])
def test_control_paths_are_not_grants(name):
    with pytest.raises(HarnessError, match="reserved"):
        workspace.validate_path(name)


def test_hardlinked_database_rejected(tmp_path):
    original = tmp_path / "data"
    original.write_bytes(b"synthetic third party content")
    from hybrid_harness.files import private_dir

    home = private_dir(tmp_path / "private-home")
    os.link(original, home / "state.sqlite3")
    with pytest.raises(HarnessError) as err:
        Dispatcher(home)
    assert err.value.code == "UNSAFE_PATH" and original.read_bytes() == b"synthetic third party content"


def test_float_cannot_be_a_page_cursor():
    with pytest.raises(HarnessError) as error:
        validate("get_status", {"cursor": 2.0})
    assert error.value.code == "INVALID_ARGUMENT"
