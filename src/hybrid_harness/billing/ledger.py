"""Store reserves and financial evidence in the dispatcher database."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from datetime import time as wall_time
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hybrid_harness.errors import HarnessError

from .usage import MAX_TOKEN_COUNT, normalize_usage

_MILLION = 1_000_000
_MONEY_LIMIT = 1_000_000_000_000_000
_MOSCOW: tzinfo
try:
    _MOSCOW = ZoneInfo("Europe/Moscow")
except ZoneInfoNotFoundError:
    # Current Moscow time since 2014, including Windows without an IANA database.
    _MOSCOW = timezone(timedelta(hours=3), "Europe/Moscow")

_DDL = (
    """CREATE TABLE IF NOT EXISTS provider_costs (
           attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES attempts(attempt_id),
           project_id TEXT NOT NULL REFERENCES projects(project_id),
           run_id TEXT NOT NULL REFERENCES runs(run_id),
           task_id TEXT NOT NULL REFERENCES tasks(task_id),
           day TEXT NOT NULL,
           model TEXT NOT NULL, currency TEXT NOT NULL, tariff_version TEXT NOT NULL,
           tariff_source TEXT NOT NULL, tariff_effective_date TEXT NOT NULL,
           price_hit INTEGER NOT NULL, price_miss INTEGER NOT NULL, price_output INTEGER NOT NULL,
           max_prompt INTEGER NOT NULL, max_completion INTEGER NOT NULL,
           reserve_micros INTEGER NOT NULL CHECK (reserve_micros >= 0),
           state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'released', 'unknown',
                                                'settled', 'reconciled')),
           amount_micros INTEGER CHECK (amount_micros >= 0),
           prompt_tokens INTEGER, completion_tokens INTEGER,
           prompt_cache_hit_tokens INTEGER, prompt_cache_miss_tokens INTEGER,
           conservative INTEGER,
           estimate_exceeded INTEGER NOT NULL DEFAULT 0,
           network_retry INTEGER NOT NULL DEFAULT 0,
           revision INTEGER NOT NULL DEFAULT 0,
           accepted INTEGER NOT NULL DEFAULT 0,
           created_at REAL NOT NULL, sent_at REAL, closed_at REAL, reconciled_at REAL
       )""",
    "CREATE INDEX IF NOT EXISTS provider_costs_day ON provider_costs(day, currency, state)",
    "CREATE INDEX IF NOT EXISTS provider_costs_scope ON provider_costs(project_id, run_id, task_id)",
    "CREATE INDEX IF NOT EXISTS provider_costs_task ON provider_costs(task_id)",
    "CREATE INDEX IF NOT EXISTS provider_costs_run ON provider_costs(run_id)",
)
_OPEN = ("reserved", "sent", "unknown")


def _currency(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Z]{3}", value) is not None


def _rate(value: Decimal | str | int) -> int:
    try:
        if type(value) not in (Decimal, str, int) or len(str(value)) > 64:
            raise ValueError
        decimal = Decimal(value)
        if not decimal.is_finite() or not -64 <= decimal.adjusted() <= 15:
            raise ValueError
        numerator, denominator = decimal.as_integer_ratio()
        micros, remainder = divmod(numerator * _MILLION, denominator)
        if remainder or not 0 <= micros <= _MONEY_LIMIT:
            raise ValueError
        return micros
    except (InvalidOperation, ValueError, OverflowError):
        raise HarnessError("tariff_invalid", "Tariff rates need at most six decimal places and must be nonnegative.") from None


def _iso_day(value: str) -> str:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise HarnessError("date_invalid", "A calendar date in YYYY-MM-DD format is required.")


def _charge(hit: int, miss: int, output: int, rates: tuple[int, int, int]) -> int:
    numerator = hit * rates[0] + miss * rates[1] + output * rates[2]
    return (numerator + _MILLION - 1) // _MILLION


@dataclass(frozen=True, slots=True)
class Tariff:
    """Trusted rates in major currency units per million tokens."""

    model: str
    currency: str
    version: str
    source: str
    effective_date: str
    price_hit: Decimal | str | int
    price_miss: Decimal | str | int
    price_output: Decimal | str | int
    rates: tuple[int, int, int] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not _currency(self.currency) or any(
            not isinstance(value, str) or not value.strip() or len(value) > 1024
            for value in (self.model, self.version, self.source)
        ):
            raise HarnessError("tariff_invalid", "Tariff model, version, currency, and source are required.")
        _iso_day(self.effective_date)
        rates = (_rate(self.price_hit), _rate(self.price_miss), _rate(self.price_output))
        if rates[0] > rates[1]:
            raise HarnessError("tariff_invalid", "The cache-hit rate exceeds the full input rate.")
        object.__setattr__(self, "rates", rates)


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    daily_micros: int = 100_000_000
    run_micros: int = 10_000_000
    task_micros: int = 1_000_000
    currency: str = "CNY"
    max_attempts: int = 3
    max_network_retries: int = 2

    def __post_init__(self) -> None:
        if (
            not _currency(self.currency)
            or any(
                type(value) is not int or not 0 < value <= _MONEY_LIMIT
                for value in (self.daily_micros, self.run_micros, self.task_micros)
            )
            or type(self.max_attempts) is not int
            or not 1 <= self.max_attempts <= 1000
            or type(self.max_network_retries) is not int
            or not 0 <= self.max_network_retries <= 1000
        ):
            raise HarnessError("budget_invalid", "The budget requires a currency and positive integer limits.")


def _rows(cursor: sqlite3.Cursor) -> list[dict]:
    columns = tuple(item[0] for item in cursor.description)
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _committed_micros(row: dict) -> int:
    if row["state"] in _OPEN:
        return row["reserve_micros"]
    return row["amount_micros"] or 0


def _transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise HarnessError("ledger_transaction_required", "Billing writes require the dispatcher's write transaction.")


class Ledger:
    """Commands share the Store's BEGIN IMMEDIATE transaction and never commit it."""

    def __init__(
        self,
        tariff: Tariff | None = None,
        limits: BudgetLimits | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.tariff = tariff
        self.limits = limits
        self._clock = clock

    def initialize(self, conn: sqlite3.Connection) -> None:
        for statement in _DDL:
            conn.execute(statement)

    def lookup(self, conn: sqlite3.Connection, attempt_id: str) -> dict | None:
        rows = _rows(conn.execute("SELECT * FROM provider_costs WHERE attempt_id = ?", (attempt_id,)))
        return rows[0] if rows else None

    def _entry(self, conn: sqlite3.Connection, attempt_id: str) -> dict:
        row = self.lookup(conn, attempt_id)
        if row is None:
            raise HarnessError("ledger_conflict", "The attempt has no cost reservation.")
        return row

    def reserve(
        self,
        conn: sqlite3.Connection,
        job: Mapping,
        *,
        input_tokens_upper: int | None = None,
        max_output_tokens: int | None = None,
        model: str | None = None,
        network_retry: bool = False,
    ) -> dict:
        _transaction(conn)
        tariff, limits = self.tariff, self.limits
        if tariff is None or limits is None:
            raise HarnessError("tariff_required", "A confirmed owner tariff and spend limits are required.")
        if tariff.currency != limits.currency:
            raise HarnessError("currency_mismatch", "The tariff and budget currencies do not match.")
        if model is not None and model != tariff.model:
            raise HarnessError("tariff_required", "The confirmed tariff does not cover the configured model.")
        project_id, run_id, task_id, attempt_id = (
            job[key] for key in ("project_id", "run_id", "task_id", "attempt_id")
        )
        revision = job.get("revision", 0)
        if type(revision) is not int or not 0 <= revision <= 1000:
            raise HarnessError("ledger_conflict", "This attempt has an invalid revision number.")
        if input_tokens_upper is None:
            input_tokens_upper = job.get("input_tokens_upper")
        if max_output_tokens is None:
            max_output_tokens = job.get("max_output_tokens")
        if (
            type(input_tokens_upper) is not int or not 0 < input_tokens_upper <= MAX_TOKEN_COUNT
            or type(max_output_tokens) is not int or not 0 < max_output_tokens <= MAX_TOKEN_COUNT
        ):
            raise HarnessError("estimate_unknown", "A conservative token bound is required before dispatch.")
        previous = self.lookup(conn, attempt_id)
        if previous is not None:
            fields = (
                "project_id", "run_id", "task_id", "model", "currency", "tariff_version",
                "tariff_source", "tariff_effective_date", "price_hit", "price_miss",
                "price_output", "max_prompt", "max_completion", "network_retry", "revision",
            )
            expected = (
                project_id, run_id, task_id, tariff.model, tariff.currency, tariff.version,
                tariff.source, tariff.effective_date, *tariff.rates, input_tokens_upper,
                max_output_tokens, int(network_retry), revision,
            )
            if tuple(previous[key] for key in fields) == expected and previous["state"] == "reserved":
                return previous
            raise HarnessError("ledger_conflict", "This attempt already has a different or closed billing record.")
        now = self._clock()
        day = datetime.fromtimestamp(now, _MOSCOW).date().isoformat()
        if tariff.effective_date > day:
            raise HarnessError("tariff_required", "The selected tariff is not yet effective.")
        reserve = _charge(0, input_tokens_upper, max_output_tokens, tariff.rates)
        rows = _rows(conn.execute(
            """SELECT day, currency, run_id, task_id, amount_micros, reserve_micros, state,
                      network_retry, revision
               FROM provider_costs
               WHERE day = ? OR state IN ('reserved', 'sent', 'unknown') OR run_id = ? OR task_id = ?""",
            (day, run_id, task_id),
        ))
        daily = run = task = attempts = retries = 0
        for row in rows:
            shared = row["day"] == day or row["state"] in _OPEN
            if row["task_id"] == task_id:
                attempts += int(not row["network_retry"])
                retries += int(row["network_retry"] and row["revision"] == revision)
            if row["currency"] != tariff.currency and (
                shared or row["run_id"] == run_id or row["task_id"] == task_id
            ):
                if _committed_micros(row):
                    raise HarnessError("currency_mismatch", "Existing spend for this budget uses another currency.")
                continue
            amount = _committed_micros(row)
            if shared:
                daily += amount
            if row["run_id"] == run_id:
                run += amount
            if row["task_id"] == task_id:
                task += amount
        if network_retry and retries >= limits.max_network_retries:
            raise HarnessError("network_retry_limit", "This revision has used all its provider network retries.")
        if not network_retry and attempts >= limits.max_attempts:
            raise HarnessError("attempt_limit", "The task has used all its provider attempts.")
        for scope, used, limit in (
            ("daily", daily, limits.daily_micros),
            ("run", run, limits.run_micros),
            ("task", task, limits.task_micros),
        ):
            if used + reserve > limit:
                raise HarnessError("budget_exceeded", f"The {scope} budget cannot cover the required reserve.")
        conn.execute(
            """INSERT INTO provider_costs
               (attempt_id, project_id, run_id, task_id, day, model, currency, tariff_version,
                tariff_source, tariff_effective_date, price_hit, price_miss, price_output,
                max_prompt, max_completion, reserve_micros, state, network_retry, revision, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?)""",
            (
                attempt_id, project_id, run_id, task_id, day, tariff.model, tariff.currency,
                tariff.version, tariff.source, tariff.effective_date, *tariff.rates,
                input_tokens_upper, max_output_tokens, reserve, int(network_retry), revision, now,
            ),
        )
        return self._entry(conn, attempt_id)

    def mark_sent(self, conn: sqlite3.Connection, attempt_id: str) -> None:
        _transaction(conn)
        result = conn.execute(
            """UPDATE provider_costs SET state = 'sent', sent_at = ?
               WHERE attempt_id = ? AND state = 'reserved'""",
            (self._clock(), attempt_id),
        )
        if result.rowcount != 1:
            raise HarnessError("ledger_conflict", "The attempt does not have a fresh reserve.")

    def settle(self, conn: sqlite3.Connection, attempt_id: str, usage: object) -> dict:
        _transaction(conn)
        normalized = normalize_usage(usage)
        row = self._entry(conn, attempt_id)
        counters = (
            normalized["prompt_tokens"], normalized["completion_tokens"],
            normalized["prompt_cache_hit_tokens"], normalized["prompt_cache_miss_tokens"],
            int(normalized["pricing_estimated"]),
        )
        fields = (
            "prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens",
            "prompt_cache_miss_tokens", "conservative",
        )
        if row["state"] in ("settled", "reconciled"):
            if tuple(row[key] for key in fields) == counters or row["state"] == "reconciled":
                return row
            raise HarnessError("ledger_conflict", "The attempt already has different token counters.")
        if row["state"] not in ("sent", "unknown"):
            raise HarnessError("ledger_conflict", "The attempt has no send evidence for these counters.")
        prompt, completion, hit, miss, _ = counters
        rates = (row["price_hit"], row["price_miss"], row["price_output"])
        charge = _charge(hit, miss, completion, rates)
        exceeded = int(prompt > row["max_prompt"] or completion > row["max_completion"])
        if charge >= 2**63:
            raise HarnessError("usage_invalid", "The reported token counters exceed the accounting range.")
        conn.execute(
            """UPDATE provider_costs SET state = 'settled', amount_micros = ?, prompt_tokens = ?,
                   completion_tokens = ?, prompt_cache_hit_tokens = ?, prompt_cache_miss_tokens = ?,
                   conservative = ?, estimate_exceeded = ?, closed_at = ?
               WHERE attempt_id = ?""",
            (charge, *counters, exceeded, self._clock(), attempt_id),
        )
        return self._entry(conn, attempt_id)

    def release(self, conn: sqlite3.Connection, attempt_id: str, *, sent: bool | None = None) -> None:
        _transaction(conn)
        conn.execute(
            """UPDATE provider_costs SET state = 'released', closed_at = ?,
                   sent_at = CASE WHEN ? = 0 THEN NULL ELSE sent_at END
               WHERE attempt_id = ? AND (state IN ('reserved', 'sent')
                   OR (state = 'unknown' AND ? IS NOT NULL))""",
            (self._clock(), sent, attempt_id, sent),
        )

    def mark_unknown(self, conn: sqlite3.Connection, attempt_id: str) -> None:
        _transaction(conn)
        conn.execute(
            """UPDATE provider_costs SET state = 'unknown', closed_at = ?
               WHERE attempt_id = ? AND state = 'sent'""",
            (self._clock(), attempt_id),
        )

    def recover(self, conn: sqlite3.Connection, attempt_id: str) -> None:
        _transaction(conn)
        conn.execute(
            """UPDATE provider_costs SET state = CASE state WHEN 'sent' THEN 'unknown' ELSE 'released' END,
                   closed_at = ?
               WHERE attempt_id = ? AND state IN ('reserved', 'sent')""",
            (self._clock(), attempt_id),
        )

    def reconcile(
        self, conn: sqlite3.Connection, attempt_id: str, *, actual_micros: int, currency: str
    ) -> dict:
        """Record an owner-verified invoice amount, including confirmed no charge."""
        _transaction(conn)
        if type(actual_micros) is not int or not 0 <= actual_micros <= _MONEY_LIMIT:
            raise HarnessError("ledger_amount_invalid", "The invoice amount is outside the accounting range.")
        row = self.lookup(conn, attempt_id)
        if row is None or row["state"] not in ("unknown", "settled", "reconciled"):
            raise HarnessError("ledger_conflict", "This attempt has no outstanding cost to reconcile.")
        if currency != row["currency"]:
            raise HarnessError("currency_mismatch", "The invoice currency differs from the reserved currency.")
        if row["state"] == "reconciled":
            if row["amount_micros"] != actual_micros:
                raise HarnessError("ledger_conflict", "This attempt already has a different reconciled amount.")
            return row
        conn.execute(
            """UPDATE provider_costs SET state = 'reconciled', amount_micros = ?, reconciled_at = ?
               WHERE attempt_id = ?""",
            (actual_micros, self._clock(), attempt_id),
        )
        return self._entry(conn, attempt_id)

    def mark_accepted(self, conn: sqlite3.Connection, attempt_id: str) -> None:
        _transaction(conn)
        conn.execute("UPDATE provider_costs SET accepted = 1 WHERE attempt_id = ?", (attempt_id,))

    def get_cost(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        day: str | None = None,
    ) -> dict:
        clauses = []
        filters = []
        for column, value in (("project_id", project_id), ("run_id", run_id), ("task_id", task_id), ("day", day)):
            if value is not None:
                clauses.append(f"{column} = ?")
                filters.append(value if column != "day" else _iso_day(value))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        attempts = _rows(conn.execute(
            "SELECT * FROM provider_costs" + where + " ORDER BY created_at, attempt_id", filters
        ))
        now = datetime.fromtimestamp(self._clock(), _MOSCOW)
        today = now.date().isoformat()
        reset = datetime.combine(now.date() + timedelta(days=1), wall_time(), tzinfo=_MOSCOW)
        limits = self.limits
        totals: dict[str, dict[str, int]] = {}
        for row in attempts:
            sent, closed = row["sent_at"], row["closed_at"]
            row["duration_seconds"] = max(0.0, closed - sent) if sent is not None and closed is not None else None
            bucket = totals.setdefault(row["currency"], {
                "settled_micros": 0, "estimated_micros": 0, "confirmed_micros": 0,
                "reserved_micros": 0, "unresolved_micros": 0, "accepted_micros": 0,
                "priced_attempts": 0, "attempt_count": 0, "requests": 0, "network_retries": 0,
                "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0,
                "accepted_attempts": 0, "accepted_task_cost_micros": 0,
            })
            bucket["attempt_count"] += 1
            bucket["requests"] += int(row["sent_at"] is not None)
            bucket["network_retries"] += row["network_retry"]
            if row["state"] in ("reserved", "sent"):
                bucket["reserved_micros"] += row["reserve_micros"]
            if row["state"] == "unknown":
                bucket["unresolved_micros"] += row["reserve_micros"]
            amount = row["amount_micros"] or 0
            if row["state"] in ("settled", "reconciled"):
                bucket["priced_attempts"] += 1
                bucket["settled_micros"] += amount
                key = "confirmed_micros" if row["state"] == "reconciled" else "estimated_micros"
                bucket[key] += amount
            bucket["prompt_tokens"] += row["prompt_tokens"] or 0
            bucket["completion_tokens"] += row["completion_tokens"] or 0
            bucket["cache_hit_tokens"] += row["prompt_cache_hit_tokens"] or 0
            if row["accepted"]:
                bucket["accepted_micros"] += amount
                bucket["accepted_attempts"] += 1
        accepted = {(row["currency"], row["task_id"]) for row in attempts if row["accepted"]}
        for row in attempts:
            if (row["currency"], row["task_id"]) in accepted:
                totals[row["currency"]]["accepted_task_cost_micros"] += row["amount_micros"] or 0
        result: dict = {
            "totals_by_currency": totals,
            "attempts": attempts,
            "moscow_day": today,
            "resets_at": reset.isoformat(),
            "available_micros": None,
            "daily_limit_micros": None,
            "budget_currency": None,
            "threshold_percent": None,
        }
        if limits is not None:
            in_budget = _rows(conn.execute(
                """SELECT currency, state, amount_micros, reserve_micros FROM provider_costs
                   WHERE day = ? OR state IN ('reserved', 'sent', 'unknown')""",
                (today,),
            ))
            result["daily_limit_micros"] = limits.daily_micros
            result["budget_currency"] = limits.currency
            if not any(row["currency"] != limits.currency and _committed_micros(row) for row in in_budget):
                used = sum(_committed_micros(row) for row in in_budget)
                result["available_micros"] = limits.daily_micros - used
                result["threshold_percent"] = max(
                    (threshold for threshold in (80, 95, 100) if used * 100 >= limits.daily_micros * threshold),
                    default=None,
                )
        return result
