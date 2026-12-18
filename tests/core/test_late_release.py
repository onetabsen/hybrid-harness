"""Reproduce an expired lease at the provider boundary without a network call."""

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from hybrid_harness import demo, dispatch, workspace
from hybrid_harness.approval import Authorization
from hybrid_harness.billing import BudgetLimits, Ledger, Tariff
from hybrid_harness.contracts import digest
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.orchestration import store as state
from hybrid_harness.providers import ContextPolicy, DeepSeekProvider, deepseek

PROJECT = "expired-test"
MODEL = "local-rate-limit-fixture"


@pytest.mark.parametrize(("http_status", "recover_in_flight", "reason"), [
    (429, False, "rate_limited"),
    (429, True, "rate_limited"),
    (400, True, "provider_http_400"),
    (503, False, "usage_unknown"),
])
def test_recover_late_provider_refusal(tmp_path, monkeypatch, http_status, recover_in_flight, reason):
    root = demo.create_repo(tmp_path / "repo", "load")
    batch = demo.plan("load", "late-provider-response")
    first, dependent = batch["tasks"][:2]
    dependent["depends_on"] = [first["task_key"]]
    batch["tasks"] = [first, dependent]
    base = workspace.head(root)
    context = workspace.read_snapshot(root, base, first["read_paths"])
    authorization = Authorization(
        PROJECT, base, time.time() + 180, frozenset({digest({"task": first, "context": context})}), False,
    )
    clock = SimpleNamespace(now=time.time(), tick=time.monotonic(), time_ns=time.time_ns)
    clock.time = lambda: clock.now
    clock.monotonic = lambda: clock.tick
    for module in (state, dispatch, deepseek):
        monkeypatch.setattr(module, "time", clock)
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            clock.now += 65
            clock.tick += 65
            if recover_in_flight:
                first_recovery = engine.recover()
                assert first_recovery["usage_unknown"] == 1
                assert engine.store.result(PROJECT, first_id)["reason"] == "usage_unknown"
            return httpx.Response(http_status, headers={"Retry-After": "5"}, json={"error": "fixture"})
        return httpx.Response(200, json={
            "model": MODEL,
            "usage": {"prompt_tokens": 10, "prompt_cache_miss_tokens": 10, "prompt_cache_hit_tokens": 0,
                      "completion_tokens": 3},
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps({
                "schema_version": 1, "outcome": "proposed", "summary": "Local response",
                "assumptions": [], "risks": [],
                "changes": [{"operation": "create", "path": first["write_paths"][0], "content": '{"slot":1}\n'}],
            })}}],
        })

    provider = DeepSeekProvider(
        "synthetic-expired-lease-marker", model=MODEL, transport=httpx.MockTransport(respond),
        policy=ContextPolicy(allowed=True, allowed_paths=first["read_paths"]), prompt_overhead_tokens=128,
    )
    ledger = Ledger(Tariff(MODEL, "CNY", "fault-expired", "offline fixture", "2020-01-01", 1, 2, 8), BudgetLimits())
    engine = Dispatcher(tmp_path / "state", provider=provider, live_project=PROJECT, authorization=authorization,
                        ledger=ledger)
    database = engine.store
    database.register(PROJECT, str(root))
    run = engine.submit(PROJECT, batch, base, provider="live")
    first_id = run["task_ids"][first["task_key"]]
    dependent_id = run["task_ids"][dependent["task_key"]]

    async def exercise():
        try:
            initial = database.claim()
            assert initial is not None
            await engine._execute(initial)
            recovered = engine.recover()
            result = database.result(PROJECT, first_id)
            assert result["reason"] == reason
            assert result["attempt_id"] == initial["attempt_id"]
            with database.transaction() as con:
                bill = ledger.lookup(con, initial["attempt_id"])
            assert bill is not None
            assert bill["state"] == ("unknown" if http_status == 503 else "released")
            assert engine.recover()["attempts"] == []

            if http_status != 429:
                assert result["status"] == "blocked"
                assert recovered["requeued"] == 0
                assert recovered["usage_unknown"] == (http_status == 503)
                assert database.resume(PROJECT, run["run_id"])["resumed_count"] == 0
                assert database.claim() is None
                assert len(requests) == 1
                return

            assert result["status"] == "queued"
            assert recovered["requeued"] == 1
            assert recovered["usage_unknown"] == 0
            assert database.claim() is None
            clock.now += 7
            clock.tick += 7
            retry = database.claim()
            assert retry is not None
            assert retry["task_id"] == first_id
            assert retry["attempt_id"] != initial["attempt_id"]
            assert (retry["generation"], retry["network_retry"], retry["revision"]) == (2, 1, 0)
            await engine._execute(retry)
            assert len(requests) == 2
            with database.transaction() as con:
                retried_bill = ledger.lookup(con, retry["attempt_id"])
            assert retried_bill is not None and retried_bill["state"] == "settled"
            assert database.claim() is None
            proposal = database.result(PROJECT, first_id)
            assert proposal["status"] == "review_pending"
            database.review(
                PROJECT, first_id,
                {"verdict": "approve", "base_commit": proposal["base_commit"], "patch_sha256": proposal["patch_sha256"]},
                source="owner",
            )
            descendant = database.claim()
            assert descendant is not None and descendant["task_id"] == dependent_id
        finally:
            await provider.aclose()

    asyncio.run(exercise())


def test_recovery_caps_network_retries_even_with_a_persisted_deadline(tmp_path, monkeypatch):
    root = demo.create_repo(tmp_path / "repo", "load")
    clock = SimpleNamespace(now=time.time())
    clock.time = lambda: clock.now
    monkeypatch.setattr(state, "time", clock)
    ledger = Ledger(Tariff(MODEL, "CNY", "fault-expired", "offline fixture", "2020-01-01", 1, 2, 8), BudgetLimits())
    engine = Dispatcher(tmp_path / "state", ledger=ledger)
    database = engine.store
    database.register(PROJECT, str(root))
    payload = demo.plan("load", "late-provider-limit")
    payload["tasks"] = payload["tasks"][:1]
    run = database.submit(PROJECT, payload, workspace.head(root), provider="live")

    def reserve(con, job):
        ledger.reserve(con, job, model=MODEL, input_tokens_upper=100, max_output_tokens=100)
        ledger.mark_sent(con, job["attempt_id"])

    for count in range(3):
        job = database.claim()
        assert job is not None and job["network_retry"] == count
        aid = job["attempt_id"]
        database.sent(aid, reserve=reserve)
        clock.now += 65
        with database.transaction() as con:
            ledger.release(con, aid, sent=True)
            con.execute("INSERT INTO late_rejections VALUES (?, ?, ?)", (aid, "rate_limited", clock.now))
        recovered = engine.recover()
        assert recovered["usage_unknown"] == 0
        assert recovered["requeued"] == (count < 2)

    assert database.claim() is None
    result = database.result(PROJECT, run["task_ids"][payload["tasks"][0]["task_key"]])
    assert result["status"] == "blocked" and result["reason"] == "rate_limited"
