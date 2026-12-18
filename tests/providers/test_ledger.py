from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

import pytest

from hybrid_harness.billing import BudgetLimits, Ledger, Tariff
from hybrid_harness.errors import HarnessError
from hybrid_harness.orchestration.store import Store

MODEL = "deepseek-flash"
USAGE = {
    "prompt_tokens": 10, "prompt_cache_hit_tokens": 6,
    "prompt_cache_miss_tokens": 4, "completion_tokens": 5,
}


def tariff(**fields):
    return Tariff(**({
        "model": MODEL, "currency": "CNY", "version": "fixture-v1", "source": "synthetic",
        "effective_date": "2021-01-01", "price_hit": "0.04", "price_miss": "2", "price_output": "8",
    } | fields))


def plans(store, tmp_path, count=2, *, project_id="fixture", run_key="test-reserve"):
    store.register(project_id, str(tmp_path / project_id))
    return store.submit(
        project_id,
        {"idempotency_key": run_key, "tasks": [
            {"task_key": f"job-{index}", "write_paths": [f"rules/{index}.json"]}
            for index in range(count)
        ]},
        "f" * 40, provider="deepseek", workers=30,
    )


def setup(tmp_path, ledger, count=2):
    store = Store(tmp_path / "dispatcher.sqlite3")
    run = plans(store, tmp_path, count)
    with store.transaction() as connection:
        ledger.initialize(connection)
    return store, run


def reserve(ledger, *, max_output_tokens=10):
    def apply(conn, job):
        return ledger.reserve(conn, job, input_tokens_upper=10, max_output_tokens=max_output_tokens, model=MODEL)
    return apply


def send(store, ledger, job):
    attempt_id = job["attempt_id"]
    store.sent(attempt_id, reserve=lambda conn, _: ledger.mark_sent(conn, attempt_id))


def outcome(ledger):
    def settle(conn, job, _outcome):
        ledger.recover(conn, job["attempt_id"])
    return settle


def test_settlement_idempotency_rate_snapshot_and_counters(tmp_path):
    ledger = Ledger(tariff(), BudgetLimits())
    store, run = setup(tmp_path, ledger)
    job = store.claim(reserve=reserve(ledger))
    attempt_id = job["attempt_id"]
    send(store, ledger, job)
    restarted = Ledger(tariff(price_hit="0.5", price_miss="3", price_output="10"), BudgetLimits())
    with store.transaction() as conn:
        entry = restarted.settle(conn, attempt_id, USAGE)
        assert entry["amount_micros"] == 49
        assert entry["reserve_micros"] == 100
        assert entry["price_miss"] == 2_000_000
        assert restarted.settle(conn, attempt_id, USAGE) == entry
        with pytest.raises(HarnessError) as conflict:
            restarted.settle(conn, attempt_id, USAGE | {"completion_tokens": 6})
        assert conflict.value.code == "ledger_conflict"
        restarted.mark_accepted(conn, attempt_id)
        cost = restarted.get_cost(conn, run_id=run["run_id"])["totals_by_currency"]["CNY"]
        assert cost["settled_micros"] == 49
        assert cost["accepted_micros"] == 49
        assert cost["accepted_task_cost_micros"] == 49
        assert cost["estimated_micros"] == 49
        assert cost["reserved_micros"] == cost["unresolved_micros"] == 0
        assert cost["prompt_tokens"] == 10 and cost["cache_hit_tokens"] == 6
        assert cost["requests"] == 1
        invoice = restarted.reconcile(conn, attempt_id, actual_micros=51, currency="CNY")
        assert invoice["amount_micros"] == 51
        assert restarted.reconcile(conn, attempt_id, actual_micros=51, currency="CNY") == invoice


@pytest.mark.parametrize("usage", [
    {"prompt_tokens": 10, "completion_tokens": 5},
    USAGE | {"prompt_cache_miss_tokens": 7},
    USAGE | {"prompt_cache_hit_tokens": 99},
])
def test_missing_or_inconsistent_cache_counts_charge_input_once(tmp_path, usage):
    ledger = Ledger(tariff(), BudgetLimits())
    store, _ = setup(tmp_path, ledger)
    job = store.claim(reserve=reserve(ledger))
    send(store, ledger, job)
    with store.transaction() as conn:
        row = ledger.settle(conn, job["attempt_id"], usage)
        assert row["conservative"] == 1
        assert row["prompt_cache_hit_tokens"] == 0
        assert row["prompt_cache_miss_tokens"] == row["prompt_tokens"] == 10
        assert row["amount_micros"] == 60


def test_thirty_atomic_claims_compete_for_two_reservations(tmp_path):
    ledger = Ledger(tariff(), BudgetLimits(daily_micros=200, run_micros=200, task_micros=100))
    store, run = setup(tmp_path, ledger, 30)
    gate = Barrier(30, timeout=10)

    def claim(_):
        gate.wait()
        return store.claim(limit=30, reserve=reserve(ledger))

    with ThreadPoolExecutor(30) as workers:
        jobs = list(workers.map(claim, range(30)))
    assert sum(job is not None for job in jobs) == 2
    with store.transaction() as conn:
        details = ledger.get_cost(conn, project_id="fixture", run_id=run["run_id"])
        assert conn.execute(
            "SELECT count(*) FROM tasks WHERE status = 'blocked' AND reason = 'budget_exceeded'"
        ).fetchone()[0] == 28
    assert details["available_micros"] == 0
    assert details["threshold_percent"] == 100
    assert details["totals_by_currency"]["CNY"]["reserved_micros"] == 200
    assert details["totals_by_currency"]["CNY"]["requests"] == 0


def test_cancel_before_send_and_after_send_with_late_duplicate(tmp_path):
    ledger = Ledger(tariff(), BudgetLimits())
    store, _ = setup(tmp_path, ledger)
    unsent, sent = (store.claim(reserve=reserve(ledger)) for _ in range(2))
    send(store, ledger, sent)
    store.cancel("fixture", unsent["task_id"], "owner-cancel", settle=outcome(ledger))
    store.cancel("fixture", sent["task_id"], "owner-cancel", settle=outcome(ledger))
    with store.transaction() as conn:
        first = ledger.lookup(conn, unsent["attempt_id"])
        second = ledger.lookup(conn, sent["attempt_id"])
        assert first["state"] == "released"
        assert second["state"] == "unknown"
    with pytest.raises(HarnessError):
        store.save_response(sent["attempt_id"], {"result": "late payload"})
    with store.transaction() as conn:
        charged = ledger.settle(conn, sent["attempt_id"], USAGE)
        assert ledger.settle(conn, sent["attempt_id"], USAGE) == charged
        ledger.mark_unknown(conn, sent["attempt_id"])
        ledger.release(conn, sent["attempt_id"], sent=False)
        assert ledger.lookup(conn, sent["attempt_id"]) == charged


def test_crash_recovery_carries_unresolved_reserve_over_moscow_midnight(tmp_path):
    now = [datetime(2026, 12, 17, 20, 59, tzinfo=UTC).timestamp()]

    def clock():
        return now[0]

    limits = BudgetLimits(daily_micros=160, run_micros=160, task_micros=100)
    ledger = Ledger(tariff(), limits, clock=clock)
    store, _ = setup(tmp_path, ledger)
    sent = store.claim(reserve=reserve(ledger))
    send(store, ledger, sent)
    after_restart = Ledger(tariff(), limits, clock=clock)
    restarted = Store(store.db_path)
    recovered = restarted.recover(force=True, settle=outcome(after_restart))
    assert recovered["usage_unknown"] == 1
    now[0] += 120
    with restarted.transaction() as conn:
        cost = after_restart.get_cost(conn, project_id="fixture")
        assert cost["moscow_day"] == "2026-12-18"
        assert cost["resets_at"] == "2026-12-19T00:00:00+03:00"
        assert cost["available_micros"] == 60
        assert cost["totals_by_currency"]["CNY"]["unresolved_micros"] == 100
    assert restarted.claim(reserve=reserve(after_restart)) is None
    with restarted.transaction() as conn:
        with pytest.raises(HarnessError) as mismatch:
            after_restart.reconcile(conn, sent["attempt_id"], actual_micros=10, currency="USD")
        assert mismatch.value.code == "currency_mismatch"
        after_restart.reconcile(conn, sent["attempt_id"], actual_micros=10, currency="CNY")
        assert after_restart.get_cost(conn)["available_micros"] == 160
        prior = after_restart.get_cost(conn, day="2026-12-17")["totals_by_currency"]["CNY"]
        assert prior["unresolved_micros"] == 0 and prior["confirmed_micros"] == 10


@pytest.mark.parametrize(
    ("provided", "limits", "body", "reason"),
    [
        (None, BudgetLimits(), {}, "tariff_required"),
        (tariff(), BudgetLimits(currency="USD"), {}, "currency_mismatch"),
        (tariff(model="another-model"), BudgetLimits(), {"model": MODEL}, "tariff_required"),
        (tariff(), BudgetLimits(), {"input_tokens_upper": None}, "estimate_unknown"),
    ],
)
def test_unconfirmed_rates_or_bounds_keep_attempt_unclaimed(tmp_path, provided, limits, body, reason):
    ledger = Ledger(provided, limits)
    store, _ = setup(tmp_path, ledger, 1)
    options = {"input_tokens_upper": 10, "max_output_tokens": 10} | body
    assert store.claim(reserve=lambda conn, job: ledger.reserve(conn, job, **options)) is None
    with store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM provider_costs").fetchone()[0] == 0
        assert conn.execute("SELECT reason FROM tasks").fetchone()[0] == reason


def test_claim_rollback_leaves_no_orphan_reserve(tmp_path):
    ledger = Ledger(tariff(), BudgetLimits())
    store, _ = setup(tmp_path, ledger, 1)

    def deny(conn, job):
        reserve(ledger)(conn, job)
        raise HarnessError("synthetic_claim_failure", "Deliberate transaction rollback.")

    assert store.claim(reserve=deny) is None
    with store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM provider_costs").fetchone()[0] == 0


def test_project_filters_and_lower_run_and_task_caps(tmp_path):
    ledger = Ledger(tariff(), BudgetLimits(daily_micros=1000, run_micros=100, task_micros=100))
    store, first = setup(tmp_path, ledger)
    second = plans(store, tmp_path, 1, project_id="separate")
    assert store.claim(reserve=reserve(ledger, max_output_tokens=11)) is None
    assert store.resume("fixture", first["run_id"])["resumed_count"] == 2
    assert store.resume("separate", second["run_id"])["resumed_count"] == 1
    assert store.claim(reserve=reserve(ledger)) is not None
    assert store.claim(reserve=reserve(ledger)) is not None
    assert store.claim(reserve=reserve(ledger)) is None
    with store.transaction() as conn:
        for project_id in ("fixture", "separate"):
            result = ledger.get_cost(conn, project_id=project_id)
            assert result["totals_by_currency"]["CNY"]["reserved_micros"] == 100
            assert {row["project_id"] for row in result["attempts"]} == {project_id}
