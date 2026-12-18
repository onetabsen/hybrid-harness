"""Use real loopback sockets to test the dispatcher and the cost ledger together."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from hybrid_harness import demo, workspace
from hybrid_harness.approval import Authorization
from hybrid_harness.billing import BudgetLimits, Ledger, Tariff
from hybrid_harness.contracts import digest
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.providers import ContextPolicy, DeepSeekProvider
from hybrid_harness.service import Service

PROJECT = "http-qa"
MODEL = "fixture-http-model"
KEY = "fictional-http-" + "qa-marker"
OUTPUT = "out/slot-01.json"
AMOUNT = 41  # 5 cache hits at 1, 6 misses at 2, 3 completion tokens at 8.


@pytest.fixture
def loopback():
    state = SimpleNamespace(entered=threading.Event(), release=threading.Event(), requests=[], first="valid")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            state.requests.append((self.path, self.headers["Authorization"], json.loads(payload)))
            first = len(state.requests) == 1
            if first:
                state.entered.set()
                if not state.release.wait(15):
                    return

            mode = state.first if first else "valid"
            if mode == "disconnect":
                self.close_connection = True
                return
            proposal = {
                "schema_version": 1, "outcome": "proposed", "summary": "Loopback proposal",
                "assumptions": [], "risks": [],
                "changes": [{"operation": "create", "path": OUTPUT, "content": '{"slot":1}\n'}],
            }
            if mode == "update":
                packet = json.loads(json.loads(payload)["messages"][1]["content"])
                snapshot, = packet["untrusted_snapshot_files"]
                proposal["changes"] = [{"operation": "update", "path": snapshot["path"],
                                        "base_sha256": snapshot["base_sha256"], "content": "Revised text\n"}]
            response = {
                "model": MODEL,
                "usage": {"prompt_tokens": 11, "prompt_cache_miss_tokens": 6,
                          "prompt_cache_hit_tokens": 5, "completion_tokens": 3},
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content":
                             "{" if mode == "invalid" else json.dumps(proposal)}}],
            }
            status = 400 if mode == "rejected" else 200
            body = json.dumps(response if status == 200 else {"error": "Rejected test request"}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # The read-timeout and hard-stop cases abandon this connection.
                pass

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        running = threading.Thread(target=server.serve_forever)
        running.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", state
        finally:
            state.release.set()
            server.shutdown()
            running.join(4)


def build(home, root, origin, *, read_timeout=8):
    task = demo.plan("load", "http-accounting-batch")["tasks"][0]
    base = workspace.head(root)
    context = workspace.read_snapshot(root, base, task["read_paths"])
    auth = Authorization(PROJECT, base, time.time() + 180,
                         frozenset({digest({"task": task, "context": context})}), False)
    tariff = Tariff(MODEL, "CNY", "fault-http-1", "offline fixture", "2020-01-01", 1, 2, 8)
    provider = DeepSeekProvider(
        KEY, model=MODEL, policy=ContextPolicy(allowed=True, allowed_paths=task["read_paths"]),
        prompt_overhead_tokens=128, connect_timeout=2, read_timeout=read_timeout, test_base_url=origin,
    )
    engine = Dispatcher(home, provider=provider, live_project=PROJECT, authorization=auth,
                        ledger=Ledger(tariff, BudgetLimits()))
    engine.store.register(PROJECT, str(root))
    return engine, Service(engine), task


@asynccontextmanager
async def servicing(engine):
    ready = asyncio.Event()
    worker = asyncio.create_task(engine.serve(ready=ready.set))
    try:
        await asyncio.wait_for(ready.wait(), 10)
        yield
    finally:
        engine.stop()
        await asyncio.wait_for(worker, 15)


async def status(service, task_id, expected):
    async with asyncio.timeout(12):
        while True:
            row = service(PROJECT, "get_result", {"task_id": task_id})
            if row["status"] == expected:
                return row
            if row["status"] in {"blocked", "accepted", "failed", "cancelled"}:
                pytest.fail(f"Expected {expected}, reached {row['status']}: {row['reason']}")
            await asyncio.sleep(.05)


def invoice(service, run):
    costs = service(PROJECT, "get_cost", {"run_id": run})
    return costs["attempts"], costs["totals_by_currency"]["CNY"]


def check_requests(state, count):
    assert len(state.requests) == count
    for path, authorization, payload in state.requests:
        assert path == "/chat/completions"
        assert authorization == f"Bearer {KEY}"
        assert KEY not in repr(payload)
        assert payload["model"] == MODEL


@pytest.mark.integration
@pytest.mark.parametrize(("reply", "end_state"), [
    ("valid", "settled"),
    ("invalid", "settled"),
    ("rejected", "released"),
    ("disconnect", "unknown"),
])
def test_late_http_confirmation_after_cancel_only_updates_cost(tmp_path, loopback, reply, end_state):
    origin, state = loopback
    state.first = reply
    root = demo.create_repo(tmp_path / "Проект отмены", "load")
    engine, service, task = build(tmp_path / "home", root, origin)
    acknowledgement = service(PROJECT, "submit_task", task)
    run = acknowledgement["run_id"]
    task_id = acknowledgement["task_ids"]["slot-01"]

    async def exercise():
        async with servicing(engine):
            try:
                assert await asyncio.to_thread(state.entered.wait, 6), "Loopback did not accept the request"
                before = service(PROJECT, "get_result", {"task_id": task_id})
                assert before["status"] == "running" and before["sent_at"] is not None
                assert service(PROJECT, "cancel_task", {"task_id": task_id, "reason": "Owner stop"})["status"] == (
                    "cancelled"
                )
                (pending,), totals = invoice(service, run)
                assert pending["state"] == "unknown"
                assert totals["unresolved_micros"] == pending["reserve_micros"] > 0
            finally:
                state.release.set()

    asyncio.run(exercise())
    check_requests(state, 1)
    row = service(PROJECT, "get_result", {"task_id": task_id})
    assert row["status"] == "cancelled" and row["reason"] == "Owner stop"
    assert row["attempt_count"] == 1 and row["patch_sha256"] is None and row["outcome"] is None
    (record,), totals = invoice(service, run)
    assert record["state"] == end_state
    expected_unresolved = record["reserve_micros"] if end_state == "unknown" else 0
    assert totals["unresolved_micros"] == expected_unresolved
    assert totals["reserved_micros"] == 0
    assert totals["settled_micros"] == (AMOUNT if end_state == "settled" else 0)
    assert totals["requests"] == 1 and totals["accepted_attempts"] == 0
    assert not (root / OUTPUT).exists()


@pytest.mark.parametrize("reply", ["disconnect", "rejected", "cancel"])
def test_approval_is_single_task_even_across_different_batch_keys(tmp_path, loopback, reply):
    origin, state = loopback
    state.first = reply
    root = demo.create_repo(tmp_path / "duplicate grant", "load")
    engine, service, task = build(tmp_path / "home", root, origin)
    tasks = []
    for key in ["one", "two"]:
        graph = {"schema_version": 1, "idempotency_key": key, "tasks": [task]}
        tasks.append(service(PROJECT, "submit_batch", graph)["task_ids"]["slot-01"])

    async def exercise():
        async with servicing(engine):
            try:
                assert await asyncio.to_thread(state.entered.wait, 6)
                if reply == "cancel":
                    service(PROJECT, "cancel_task", {"task_id": tasks[0], "reason": "Owner stop"})
                    async with asyncio.timeout(6):
                        while engine.metrics(PROJECT)["http_active"]:
                            await asyncio.sleep(.04)
                    assert not state.release.is_set()
                else:
                    state.release.set()
                    first = await status(service, tasks[0], "blocked")
                    expected = "usage_unknown" if reply == "disconnect" else "provider_http_400"
                    assert first["reason"] == expected
                    assert not service(PROJECT, "resume", {"run_id": first["run_id"]}, owner=True)["resumed"]
                second = await status(service, tasks[1], "blocked")
                assert second["reason"] == ("provider_http_400" if reply == "rejected" else "CONSENT_REUSED")
            finally:
                state.release.set()

    asyncio.run(exercise())
    check_requests(state, 1)
    attempts = service(PROJECT, "get_cost", {})["attempts"]
    assert len(attempts) == 1
    assert attempts[0]["state"] == ("released" if reply == "rejected" else "unknown")


def test_update_reuses_hash_from_approved_snapshot(tmp_path, loopback):
    origin, state = loopback
    state.first = "update"
    state.release.set()
    root = demo.create_repo(tmp_path / "approved update", "load")
    engine, service, task = build(tmp_path / "home", root, origin)
    task.update(write_paths=task["read_paths"], kind="docs", test_profile="static-text")
    original = workspace.head(root)
    before = workspace.read_snapshot(root, original, task["read_paths"])
    engine.authorization = Authorization(PROJECT, original, time.time() + 180,
                                         frozenset({digest({"task": task, "context": before})}), False)
    ack = service(PROJECT, "submit_task", task)
    tid = ack["task_ids"]["slot-01"]

    async def exercise():
        async with servicing(engine):
            row = await status(service, tid, "review_pending")
            assert row["passed"]
            return service(PROJECT, "get_diff", {"task_id": tid})

    patch = asyncio.run(exercise())
    check_requests(state, 1)
    assert "+Revised text" in patch["text"] and "new file mode" not in patch["text"]
    assert workspace.read_snapshot(root, original, task["read_paths"]) == before


async def child_dispatch(home, root, origin):
    engine, service, task = build(home, root, origin, read_timeout=12)
    service(PROJECT, "submit_task", task)
    await engine.serve()


@pytest.mark.integration
@pytest.mark.parametrize("interrupt", ["read-timeout", "process-stop"])
def test_uncertain_http_stays_blocked_across_restart_until_reconciled(tmp_path, loopback, interrupt):
    origin, state = loopback
    home = tmp_path / "Данные диспетчера"
    root = demo.create_repo(tmp_path / "Repo с пробелами", "load")
    base = workspace.head(root)

    if interrupt == "process-stop":
        env = {name: os.environ[name] for name in (
            "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR",
        ) if name in os.environ}
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
             str(home), str(root), origin],
            cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
        ) as process:
            try:
                reached = state.entered.wait(45)  # includes interpreter and HTTP client startup on emulated hosts
                assert reached, f"The child did not reach the real HTTP listener (exit={process.poll()})"
                assert process.poll() is None
            finally:
                if process.poll() is None:
                    process.kill()
                _, error = process.communicate(timeout=6)
            assert process.returncode != 0 and not error
    else:
        initial, connector, task = build(home, root, origin, read_timeout=1)
        ack = connector(PROJECT, "submit_task", task)

        async def timeout_request():
            async with servicing(initial):
                assert await asyncio.to_thread(state.entered.wait, 6), "Request did not reach the HTTP listener"
                row = await status(connector, ack["task_ids"]["slot-01"], "blocked")
                assert row["reason"] == "usage_unknown" and row["sent_at"] is not None

        asyncio.run(timeout_request())

    state.release.set()
    check_requests(state, 1)
    restarted, service, _ = build(home, root, origin)
    (run_row,) = service(PROJECT, "get_status", {})["runs"]
    run = run_row["run_id"]
    (task_row,) = service(PROJECT, "get_status", {"run_id": run})["tasks"]
    task_id = task_row["task_id"]

    async def settle_and_retry():
        async with servicing(restarted):
            blocked = await status(service, task_id, "blocked")
            assert blocked["reason"] == "usage_unknown" and blocked["outcome"] is None
            (pending,), totals = invoice(service, run)
            assert pending["state"] == "unknown"
            assert totals["unresolved_micros"] == pending["reserve_micros"] > 0
            assert service(PROJECT, "resume", {"run_id": run}, owner=True)["resumed"] == []
            check_requests(state, 1)
            reconciler = {"attempt_id": pending["attempt_id"], "actual_micros": 9, "currency": "CNY"}
            with pytest.raises(HarnessError) as denied:
                service(PROJECT, "reconcile", reconciler, owner=True)
            assert denied.value.code == "APPLY_REQUIRED"
            with pytest.raises(HarnessError) as wrong_currency:
                service(PROJECT, "reconcile", {**reconciler, "currency": "USD", "apply": True}, owner=True)
            assert wrong_currency.value.code == "currency_mismatch"
            result = service(PROJECT, "reconcile", {**reconciler, "apply": True}, owner=True)
            assert result == {"attempt_id": pending["attempt_id"], "state": "reconciled", "amount_micros": 9}
            assert service(PROJECT, "reconcile", {**reconciler, "apply": True}, owner=True) == result
            check_requests(state, 1)
            assert service(PROJECT, "resume", {"run_id": run}, owner=True)["resumed"] == [task_id]
            row = await status(service, task_id, "review_pending")
            assert row["attempt_id"] != blocked["attempt_id"] and row["passed"] is True
            decision = {"base_commit": base, "patch_sha256": row["patch_sha256"],
                        "verdict": "approve", "findings": []}
            approved = service(PROJECT, "owner_review", {"task_id": task_id, "decision": decision, "apply": True},
                               owner=True)
            assert approved["status"] == "accepted"

    asyncio.run(settle_and_retry())
    check_requests(state, 2)
    entries, totals = invoice(service, run)
    assert [entry["state"] for entry in entries] == ["reconciled", "settled"]
    assert totals["settled_micros"] == totals["accepted_task_cost_micros"] == 9 + AMOUNT
    assert totals["accepted_micros"] == AMOUNT and totals["confirmed_micros"] == 9
    assert totals["requests"] == 2 and totals["accepted_attempts"] == 1
    assert totals["unresolved_micros"] == totals["reserved_micros"] == 0
    assert workspace.head(root) == base and not (root / OUTPUT).exists()


if __name__ == "__main__":
    home, root, origin = sys.argv[1:]
    asyncio.run(child_dispatch(Path(home), Path(root), origin))
