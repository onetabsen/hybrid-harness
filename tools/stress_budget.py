"""Offline budget stress using per-thread SQLite connections and a sealed HTTP transport.

Run with .venv/Scripts/python -I -B -X utf8 tools/stress_budget.py from the module.
Use --record-baseline with the original 0.1.0 wheel in dist to reproduce the historical 429 failure.
All tariff and account data are synthetic. No environment credentials are read.
"""

# ruff: noqa: E402
# Authenticate the optional historical archive before importing anything from that package.

import asyncio
import hashlib
import json
import math
import sqlite3
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx

# Only the fixed pre-change archive is eligible to record the historical failure.
BASELINE_HASH = "8783b2de788687d2a54eeb66c58a8acab1d3d71e44eaed9297e4252f758982cb"
BASELINE_MODE = __name__ == "__main__" and sys.argv[1:] == ["--record-baseline"]
if BASELINE_MODE:
    archive = Path(__file__).resolve().parents[1] / "dist/hybrid_harness-0.1.0-py3-none-any.whl"
    if hashlib.sha256(archive.read_bytes()).hexdigest() != BASELINE_HASH:
        raise SystemExit("Baseline requires the original verified archive")
    sys.path.insert(0, str(archive))

from hybrid_harness.approval import Authorization
from hybrid_harness.billing import BudgetLimits, Ledger, Tariff
from hybrid_harness.contracts import digest
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.orchestration import Store
from hybrid_harness.providers import ContextPolicy, DeepSeekProvider

CAP = 30_000_000  # All monetary values below are synthetic micro-CNY.
PER_SEND = 2_000
MODEL = "fixture-budget"
BASE = "f" * 40
TARIFF = Tariff(MODEL, "CNY", "fixture-v1", "synthetic", "2020-01-01", "0.04", "2", "8")
USAGE = {"prompt_tokens": 40, "prompt_cache_hit_tokens": 6,
         "prompt_cache_miss_tokens": 34, "completion_tokens": 5}
EXPECTED = 109  # ceil(6 * .04 + 34 * 2 + 5 * 8)
START = datetime(2026, 12, 17, 20, 59, 59, tzinfo=UTC).timestamp()
REPORT = Path(__file__).resolve().parents[1] / "dist/evidence/stress/budget.json"


@contextmanager
def rejected(code):
    try:
        yield
    except HarnessError as exc:
        assert exc.code == code
    else:
        raise AssertionError(f"Expected {code}")


def task(name):
    return {"schema_version": 1, "idempotency_key": name, "task_key": name,
            "kind": "analysis", "goal": "Check the synthetic integer.",
            "acceptance": ["Report the result."], "test_profile": "analysis-only",
            "read_paths": [], "write_paths": [], "depends_on": [], "risk": "high",
            "max_output_tokens": 200}


def cost(store, ledger, **filters):
    with store.transaction() as con:
        return ledger.get_cost(con, **filters)


def send(store, ledger, job, prompt=200, output=200):
    def debit(con, current):
        ledger.reserve(con, current, model=MODEL, input_tokens_upper=prompt, max_output_tokens=output)
        ledger.mark_sent(con, current["attempt_id"])

    store.sent(job["attempt_id"], reserve=debit)


def submit(store, project, count):
    store.register(project, str(store.db_path.parent / project))
    jobs = [task(f"{project}-{i}") for i in range(count)]
    store.submit(project, {"schema_version": 1, "idempotency_key": project, "tasks": jobs},
                 BASE, provider="live", workers=30)


def seed(store, clock, remaining):
    """Populate a prior day's final seconds with a synthetic, already settled invoice."""
    ledger = Ledger(TARIFF, BudgetLimits(CAP, CAP, CAP), clock=clock)
    with store.transaction() as con:
        ledger.initialize(con)
    submit(store, "prior", 1)
    job = store.claim()
    aid = job["attempt_id"]
    # One cache hit rounds up to one micro. Leave an exact, possibly odd balance.
    amount = CAP - remaining
    hits, misses = amount % 2, (amount - 8 * 200) // 2
    usage = {"prompt_tokens": hits + misses, "completion_tokens": 200,
             "prompt_cache_hit_tokens": hits, "prompt_cache_miss_tokens": misses}
    send(store, ledger, job, hits + misses, 200)
    store.save_response(aid, {"base_commit": BASE}, settle=lambda con, _: ledger.settle(con, aid, usage))
    store.validated(aid, {"base_commit": BASE, "passed": True, "patch_sha256": "1" * 64})
    assert cost(store, ledger)["available_micros"] == remaining


def contend(jobs, operation):
    assert len(jobs) == 30
    gate = threading.Barrier(30, timeout=30)

    def invoke(job):
        gate.wait()
        return threading.get_ident(), operation(job)

    with ThreadPoolExecutor(max_workers=30) as workers:
        results = list(workers.map(invoke, jobs))
    assert len({thread for thread, _ in results}) == 30
    return [result for _, result in results]


def race(root, remaining, run_cap=20_000, task_cap=PER_SEND):
    """All leases exist before the send-intent race, as in Dispatcher._generate."""
    store = Store(root / "state.sqlite3")
    seed(store, lambda: START, remaining)
    limits = BudgetLimits(CAP, run_cap, task_cap)
    ledger = Ledger(TARIFF, limits, clock=lambda: START)
    for project in ("red", "green", "blue"):
        submit(store, project, 10)
    jobs = [store.claim(limit=30) for _ in range(30)]
    assert len({job["attempt_id"] for job in jobs}) == 30

    def compete(job):
        try:
            send(store, ledger, job)
            return True
        except HarnessError as error:
            assert error.code == "budget_exceeded"
            store.block(job["attempt_id"], error.code)
            return False

    accepted = contend(jobs, compete)
    winners = [job for job, ok in zip(jobs, accepted, strict=True) if ok]
    expected = min(remaining // PER_SEND, 3 * min(10, run_cap // PER_SEND)) if task_cap >= PER_SEND else 0
    assert len(winners) == expected
    snapshot = cost(store, ledger)
    after = remaining - expected * PER_SEND
    assert snapshot["available_micros"] == after >= 0
    assert snapshot["threshold_percent"] == (95 if after else 100)
    held = [row for row in snapshot["attempts"] if row["state"] == "sent"]
    assert {row["attempt_id"] for row in held} == {j["attempt_id"] for j in winners}
    assert all(row["reserve_micros"] == PER_SEND for row in held)
    assert len(snapshot["attempts"]) == expected + 1
    with store.transaction() as con:
        assert con.execute("SELECT COUNT(*) FROM attempts WHERE sent_at IS NOT NULL").fetchone()[0] == expected + 1
        assert con.execute("SELECT COUNT(*) FROM tasks WHERE status='blocked' AND reason='budget_exceeded'"
                           ).fetchone()[0] == 30 - expected
        assert not con.execute("PRAGMA foreign_key_check").fetchall()
    by_project = {}
    for project in ("red", "green", "blue"):
        rows = cost(store, ledger, project_id=project)["attempts"]
        assert all(row["project_id"] == project for row in rows)
        assert len(rows) * PER_SEND <= run_cap
        by_project[project] = len(rows)
    report = {"contenders": 30, "admitted": expected, "denied": 30 - expected, "per_project": by_project,
              "starting_balance": remaining, "final_balance": after, "run_limit": run_cap,
              "task_limit": task_cap, "threshold_percent": snapshot["threshold_percent"]}
    if remaining == 10_000 and expected == 5:
        report["rollover"] = late_recovery(store, ledger, limits, winners)
    return report


def late_recovery(store, ledger, limits, winners):
    first = winners[0]
    aid = first["attempt_id"]
    store.cancel(first["project_id"], first["task_id"], "fixture",
                 settle=lambda con, job, _: ledger.recover(con, job["attempt_id"]))
    # The other four sends lose their worker. Reopen after midnight under a changed tariff.
    store = Store(store.db_path)
    new = Tariff(MODEL, "CNY", "fixture-v2", "synthetic", "2020-01-01", "1", "5", "20")
    ledger = Ledger(new, limits, clock=lambda: START + 2)
    result = store.recover(force=True, settle=lambda con, job, _: ledger.recover(con, job["attempt_id"]))
    assert result["usage_unknown"] == 4 and store.claim(limit=30) is None
    opened = cost(store, ledger)
    assert opened["moscow_day"] == "2026-12-18" and opened["available_micros"] == CAP - 10_000
    assert opened["totals_by_currency"]["CNY"]["unresolved_micros"] == 10_000
    with rejected("STALE_ATTEMPT"):
        store.save_response(aid, {"result": "late"})

    def late(_):
        with store.transaction() as con:
            return ledger.settle(con, aid, USAGE)["amount_micros"]

    assert contend(list(range(30)), late) == [EXPECTED] * 30
    with store.transaction() as con:
        with rejected("ledger_conflict"):
            ledger.settle(con, aid, USAGE | {"completion_tokens": 6})
        with rejected("currency_mismatch"):
            ledger.reconcile(con, aid, currency="USD", actual_micros=EXPECTED)
        for job in winners[1:]:
            ledger.reconcile(con, job["attempt_id"], currency="CNY", actual_micros=0)
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    before = cost(store, ledger, day="2026-12-17")["totals_by_currency"]["CNY"]
    assert before["settled_micros"] == CAP - 10_000 + EXPECTED
    assert before["reserved_micros"] == before["unresolved_micros"] == 0
    assert cost(store, ledger)["available_micros"] == CAP
    assert store.result(first["project_id"], first["task_id"])["status"] == "cancelled"
    return {"unknown_after_cancel_and_restart": 5, "held_at_midnight": 10_000,
            "duplicate_settlements": 29, "late_charge": EXPECTED,
            "prior_day_settled": before["settled_micros"], "new_day_available": CAP,
            "late_patch": "STALE_ATTEMPT", "conflict": "ledger_conflict", "currency": "currency_mismatch"}


def financial_edges(root):
    """Probe the smallest representable rate and check each invoice against a Decimal oracle."""
    store = Store(root / "state.sqlite3")
    limits = BudgetLimits(CAP, CAP, CAP)
    with store.transaction() as con:
        Ledger().initialize(con)
    submit(store, "rounding", 7)
    samples = [
        # Each shape is (hit, miss, output). Include both sides of the one-micro boundary.
        (("0.000001", "0.000001", "0.000001"), (0, 999_998, 1)),
        (("0.000001", "0.000001", "0.000001"), (0, 999_999, 1)),
        (("0.000001", "0.000001", "0.000001"), (0, 1_000_000, 1)),
        (("1.234567", "2.345678", "9.876543"), (111_111, 888_886, 3)),
        (("0", "2", "8"), (128, 0, 0)),
        (("0.04", "2", "8"), (0, 0, 0)),
    ]
    values = []
    for rates, counters in samples:
        hit, miss, output = counters
        tariff = Tariff(MODEL, "CNY", "rounding", "synthetic", "2020-01-01", *rates)
        ledger = Ledger(tariff, limits)
        job = store.claim(limit=30)
        send(store, ledger, job, max(1, hit + miss), max(1, output))
        usage = {"prompt_tokens": hit + miss, "prompt_cache_hit_tokens": hit,
                 "prompt_cache_miss_tokens": miss, "completion_tokens": output}
        aid = job["attempt_id"]
        with store.transaction() as con:
            row = ledger.settle(con, aid, usage)
            reference = math.ceil(sum(Decimal(rate) * n for rate, n in zip(rates, counters, strict=True)))
            upper = math.ceil(Decimal(rates[1]) * max(1, hit + miss) + Decimal(rates[2]) * max(1, output))
            assert row["amount_micros"] == reference <= upper == row["reserve_micros"]
            values.append({"prices": rates, "tokens": counters, "reserve": upper, "amount": reference})
    assert [v["amount"] for v in values[:3]] == [1, 1, 2]

    usd = Tariff(MODEL, "USD", "synthetic", "fixture", "2020-01-01", "0.04", "2", "8")
    foreign = Ledger(usd, BudgetLimits(currency="USD"))
    assert cost(store, foreign)["available_micros"] is None
    target = store.claim(limit=30)
    for check, reason in [(foreign, "currency_mismatch"), (Ledger(usd, limits), "currency_mismatch"),
                          (Ledger(None, limits), "tariff_required")]:
        with rejected(reason):
            send(store, check, target)
    for bad in [None, -1, 0, True, 2**31]:
        with rejected("estimate_unknown"):
            send(store, ledger, target, bad)
    with store.transaction() as con:
        assert ledger.lookup(con, target["attempt_id"]) is None
    for rate in ("0.0000001", "-0.01", "NaN", "Infinity"):
        with rejected("tariff_invalid"):
            Tariff(MODEL, "CNY", "bad", "fixture", "2020-01-01", "0.04", "2", rate)
    assert cost(store, ledger)["available_micros"] == CAP - sum(v["amount"] for v in values)
    return {"hit_miss_output": values, "currency_conflicts_rejected": 2, "foreign_balance": None,
            "missing_tariff_rejected": True, "invalid_bounds_rejected": 5, "invalid_rates_rejected": 4}


def thresholds(root):
    store = Store(root / "state.sqlite3")
    ledger = Ledger(TARIFF, BudgetLimits(2000, 2000, 2000))
    with store.transaction() as con:
        ledger.initialize(con)
    submit(store, "threshold", 5)
    results = []
    for prompt, output, percent, remaining in (
        (395, 100, None, 410), (1, 1, 80, 400), (110, 10, 95, 100), (10, 10, 100, 0)
    ):
        send(store, ledger, store.claim(), prompt, output)
        view = cost(store, ledger)
        assert view["threshold_percent"] == percent and view["available_micros"] == remaining
        results.append({"alert": percent, "available": remaining})
    with rejected("budget_exceeded"):
        send(store, ledger, store.claim(), 1, 1)
    assert len(cost(store, ledger)["attempts"]) == 4
    return {"daily_limit": 2000, "levels": results, "additional_send": "budget_exceeded"}


def success_response():
    proposal = {"schema_version": 1, "summary": "Synthetic result", "outcome": "proposed",
                "changes": [], "assumptions": [], "risks": []}
    return {"model": MODEL, "usage": USAGE,
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant",
                                                              "content": json.dumps(proposal)}}]}


async def shared_cooldown(root, retry_limit=0):
    """Only the request that encounters 429 may consume a retry slot."""
    requests = []
    targets = []
    throttled = []
    tasks = [task(f"t{i}") | {"goal": f"Report integer {i}"} for i in range(30)]
    inputs = frozenset(digest({"task": item, "context": {}}) for item in tasks)
    permission = Authorization("probe", BASE, time.time() + 120, inputs, False)
    ledger = Ledger(TARIFF, BudgetLimits(daily_micros=CAP, max_network_retries=retry_limit))

    async def transport(request):
        assert request.url.host == "127.0.0.1" and request.method == "POST"
        body = json.loads(request.content)
        goal = json.loads(body["messages"][1]["content"])["task"]["goal"]
        targets.append(goal)
        requests.append(time.monotonic())
        if len(requests) == 1:
            # One request owns the transport slot, the other 29 wait inside the provider.
            async with asyncio.timeout(20):
                while len(engine._in_provider) < 30:
                    await asyncio.sleep(.01)
        if goal == targets[0] and len(throttled) < max(1, retry_limit):
            throttled.append(len(requests) - 1)
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json=success_response())

    provider = DeepSeekProvider(
        "offline-fixture", model=MODEL, policy=ContextPolicy(allowed=True),
        prompt_overhead_tokens=128, max_concurrency=1,
        transport=httpx.MockTransport(transport), test_base_url="http://127.0.0.1:1",
    )
    try:
        engine = Dispatcher(root, provider=provider, live_project="probe", ledger=ledger,
                            authorization=permission)
        store = engine.store
        store.register("probe", str(root / "synthetic-root"))
        graph = {"schema_version": 1, "idempotency_key": "burst", "tasks": tasks}
        ack = engine.submit("probe", graph, BASE, provider="live", workers=30)
        waves = []
        async with asyncio.timeout(85):
            while True:
                batch = []
                while job := store.claim(limit=30):
                    batch.append(job)
                if batch:
                    await asyncio.gather(*(engine._execute(j) for j in batch))
                run = store.run("probe", ack["run_id"])
                if batch:
                    waves.append({"claimed": len(batch), "cumulative_transport_calls": len(requests),
                                  "queued": run["counts"].get("queued", 0),
                                  "tasks_with_retry": sum(t["network_retry"] > 0 for t in run["tasks"])})
                if not run["counts"].get("queued"):
                    break
                await asyncio.sleep(max(0.05, provider.retry_after + 0.05))
        assert not engine._failures and waves[0]["claimed"] == 30
        details = cost(store, ledger)
        rows = details["attempts"]
        totals = details["totals_by_currency"]["CNY"]
        attempted = {r["task_id"] for r in rows}
        blocked_before_send = sum(t["status"] == "blocked" and t["task_id"] not in attempted
                                  for t in run["tasks"])
        assert len(attempted) == len(set(targets))
        assert len(rows) == totals["requests"] == len(requests)
        assert not totals["unresolved_micros"] and not totals["reserved_micros"]
        gaps = [round((requests[i + 1] - requests[i]) * 1000) for i in throttled if i + 1 < len(requests)]
        succeeded = 30 if retry_limit else 29
        expected = {"review_pending": succeeded} if retry_limit else {"blocked": 1, "review_pending": 29}
        correct = Counter(t["goal"] for t in tasks)
        correct[targets[0]] += retry_limit
        passed = (run["counts"] == expected and Counter(targets) == correct and blocked_before_send == 0
                  and len(gaps) == max(1, retry_limit) and min(gaps) >= 1000
                  and totals["network_retries"] == retry_limit
                  and totals["settled_micros"] == succeeded * EXPECTED)
        return {"status": "PASS" if passed else "FAIL", "workers": 30, "provider_slots": 1,
                "retry_limit": retry_limit, "simulated_429": len(throttled), "retry_after_s": 1,
                "next_send_ms": gaps, "first_task_calls": targets.count(targets[0]),
                "waves": waves, "transport_calls": len(requests), "ledger_rows": len(rows),
                "ledger_network_retries": totals["network_retries"], "charged": totals["settled_micros"],
                "blocked_before_send": blocked_before_send, "task_counts": run["counts"],
                "blocked_reasons": sorted({t["reason"] for t in run["tasks"] if t["status"] == "blocked"})}
    finally:
        await provider.aclose()


async def http_case(root, scenario, expected_reason):
    events = []
    ledger = Ledger(TARIFF, BudgetLimits(CAP, 100_000, 20_000))
    payload = task("probe")
    policy = Authorization("probe", BASE, time.time() + 120,
                           frozenset({digest({"task": payload, "context": {}})}), False)

    async def transport(request):
        index = len(events)
        assert request.url.host == "127.0.0.1" and request.method == "POST"
        assert index < len(scenario)
        action = scenario[index]
        invoice = cost(engine.store, ledger)
        rows = [r for r in invoice["attempts"] if r["state"] == "sent"]
        assert len(rows) == 1
        data = json.loads(request.content)
        upper = sum(len(message["content"].encode()) for message in data["messages"]) + 128
        reserve = upper * 2 + data["max_tokens"] * 8
        assert rows[0]["reserve_micros"] == reserve
        assert invoice["available_micros"] == CAP - reserve
        events.append((action, time.monotonic(), stream.request_limit, reserve))
        if action in ("connect", "read", "write"):
            error = {"connect": httpx.ConnectTimeout, "read": httpx.ReadTimeout,
                     "write": httpx.WriteTimeout}[action]
            raise error("fixture", request=request)
        if isinstance(action, int):
            return httpx.Response(action, headers={"Retry-After": "1"})
        if action == "truncated":
            return httpx.Response(200, content=b'{"unfinished":')
        answer = success_response()
        if action == "missing":
            answer.pop("usage")
        elif action == "cache_mismatch":
            answer["usage"] = USAGE | {"prompt_cache_miss_tokens": 40}
        elif action == "over_bound":
            answer["usage"] = USAGE | {"completion_tokens": 600}
        elif action == "bad_result":
            answer["choices"] = []
        else:
            assert action == "ok"
        return httpx.Response(200, json=answer)

    # A dummy constructor argument is required. Neither a real credential nor a real endpoint is used.
    stream = DeepSeekProvider(
        "offline-fixture", model=MODEL, policy=ContextPolicy(allowed=True),
        prompt_overhead_tokens=128, max_concurrency=30,
        transport=httpx.MockTransport(transport), test_base_url="http://127.0.0.1:1",
    )
    try:
        engine = Dispatcher(root, provider=stream, live_project="probe", ledger=ledger, authorization=policy)
        store = engine.store
        store.register("probe", str(root / "synthetic-root"))
        ack = engine.submit("probe", payload, BASE, provider="live")
        async with asyncio.timeout(25):
            while True:
                job = store.claim(limit=30)
                if job:
                    await engine._execute(job)
                record = store.result("probe", ack["task_ids"]["probe"])
                if record["status"] in ("review_pending", "blocked"):
                    break
                await asyncio.sleep(.025)
        assert len(events) == len(scenario) and not engine._failures
        assert record["reason"] == expected_reason
        assert record["status"] == ("blocked" if expected_reason else "review_pending")
        assert bool(record["response"]) == (expected_reason is None)
        assert record["attempt_count"] == len(scenario)
        gaps = [b[1] - a[1] for a, b in zip(events, events[1:], strict=False)]
        for index, delay in enumerate(gaps):
            if scenario[index] == 429:
                assert delay >= 1.0 and events[index + 1][2] == events[index][2] // 2
        if expected_reason in {"usage_unknown", "provider_http_400"}:
            assert store.resume("probe", ack["run_id"])["resumed_count"] == 0
            assert store.claim() is None
        details = cost(store, ledger)
        totals = details["totals_by_currency"]["CNY"]
        attempted = len(scenario) - scenario.count("connect")
        assert totals["requests"] == attempted and totals["network_retries"] == len(scenario) - 1
        assert totals["reserved_micros"] == 0
        charged = {"ok": EXPECTED, "cache_mismatch": 120, "bad_result": EXPECTED,
                   "over_bound": 4869}.get(scenario[-1], 0)
        if scenario[-1] == "over_bound":
            assert details["attempts"][0]["estimate_exceeded"] == 1
            with rejected("usage_bound_exceeded"):
                await stream.generate(payload, {})
            assert len(events) == 1
        held = events[-1][3] if expected_reason == "usage_unknown" else 0
        assert totals["settled_micros"] == charged and totals["unresolved_micros"] == held
        assert details["available_micros"] == CAP - held - charged
        assert len({r["attempt_id"] for r in details["attempts"]}) == len(scenario)
        final_state = "unknown" if held else ("settled" if charged else "released")
        states = [r["state"] for r in details["attempts"]]
        assert states == ["released"] * (len(scenario) - 1) + [final_state]
        return {"simulated_responses": scenario, "ledger_requests": attempted, "states": states,
                "status": record["status"], "reason": expected_reason, "estimated": charged,
                "held": held, "interval_ms": [round(delay * 1000) for delay in gaps],
                "slot_limits": [event[2] for event in events] + [stream.request_limit],
                "reserve_per_attempt": [event[3] for event in events]}
    finally:
        await stream.aclose()


async def run():
    # The event loop is already initialized. No socket or DNS operation is needed for these fixtures.
    denied = []

    def offline(event, _):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg"}:
            denied.append(event)
            raise RuntimeError("Unexpected network access in a local test")

    sys.addaudithook(offline)
    previous = json.loads(REPORT.read_bytes()) if REPORT.is_file() else {}
    if BASELINE_MODE:
        assert str(archive) in sys.modules["hybrid_harness.dispatch"].__file__
        with tempfile.TemporaryDirectory(prefix="hh-budget-baseline-") as directory:
            baseline = await shared_cooldown(Path(directory).resolve() / "burst")
        assert baseline["status"] == "FAIL" and baseline["blocked_before_send"] == 29 and not denied
        previous["baseline"] = {**baseline, "wheel_sha256": BASELINE_HASH,
                                "observed_utc": datetime.now(UTC).isoformat()}
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(previous, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(previous["baseline"]))
        return
    started = time.monotonic()
    tested = {}
    for component in (Ledger, Store, DeepSeekProvider, Dispatcher, Authorization):
        module = sys.modules[component.__module__]
        source = module.__loader__.get_data(module.__file__)
        tested[module.__name__] = hashlib.sha256(source).hexdigest()
    report = {"schema": 1, "mode": "synthetic", "transport": "httpx.MockTransport",
              "started_utc": datetime.now(UTC).isoformat(), "script_sha256": hashlib.sha256(
                  Path(__file__).read_bytes()).hexdigest(),
              "tested_modules_sha256": tested,
              "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version, "httpx": httpx.__version__,
              "currency": "CNY", "units": "micros", "daily_limit": CAP, "per_send_race": PER_SEND,
              "tariff": {"source": "synthetic", "per_million": {"hit": "0.04", "miss": "2", "output": "8"}},
              "external_requests": 0, "paid_cost": 0, "races": [], "provider": []}
    if "baseline" in previous:
        report["baseline"] = previous["baseline"]
    try:
        with tempfile.TemporaryDirectory(prefix="hh-budget-") as directory:
            root = Path(directory).resolve()
            report["financial_edges"] = financial_edges(root / "rounding")
            report["thresholds"] = thresholds(root / "threshold")
            report["shared_cooldown"] = await shared_cooldown(root / "burst")
            assert report["shared_cooldown"]["status"] == "PASS"
            report["shared_cooldown_two_retries"] = await shared_cooldown(root / "burst-two", 2)
            assert report["shared_cooldown_two_retries"]["status"] == "PASS"
            for index, params in enumerate([(9_999,), (10_000,), (10_001,), (99_999, 3_999),
                                            (99_999, 20_000, 1_999)]):
                report["races"].append(race(root / f"race-{index}", *params))
            cases = [
                ([429, 429, 429], "rate_limited"), ([429, 429, "ok"], None),
                (["connect", "connect", "ok"], None), (["connect", "read"], "usage_unknown"),
                (["write"], "usage_unknown"), ([503], "usage_unknown"),
                (["truncated"], "usage_unknown"), (["missing"], "usage_unknown"),
                (["over_bound"], "usage_bound_exceeded"),
                (["bad_result"], "provider_output_invalid"), (["cache_mismatch"], None),
                ([400], "provider_http_400"), ([401], "provider_auth"), ([402], "provider_balance"),
            ]
            for index, (scenario, reason) in enumerate(cases):
                report["provider"].append(await http_case(root / f"provider-{index}", scenario, reason))
        assert not denied
        report["status"] = "PASS"
    except Exception as error:
        report["status"] = "FAIL"
        report["failure"] = {"type": type(error).__name__, "code": getattr(error, "code", None)}
        raise
    finally:
        report["blocked_network_attempts"] = len(denied)
        report["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{report['status']} {len(report['races'])} races, {len(report['provider'])} HTTP scenarios, "
          f"{report['elapsed_ms']} ms, external=0")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions are required")
    if sys.argv[1:] and not BASELINE_MODE:
        raise SystemExit("Expected no arguments or --record-baseline")
    asyncio.run(run())
