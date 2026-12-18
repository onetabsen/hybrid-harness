"""Text dashboard backed by the dispatcher status, ledger and event cursor."""

import sys
import time
from collections.abc import Callable
from decimal import Decimal


def _terminal(value: object) -> str:
    # Data from a task, provider or local path must never become terminal commands.
    return "".join(char if char.isprintable() else " " for char in str(value if value is not None else "—"))


def dashboard(status: dict, cost: dict, latest: dict, *, now: float) -> str:
    runs = status.get("runs", [])
    providers = {run["provider"] for run in runs if run.get("provider")}
    provider = status.get("provider") or next(iter(providers), "local")
    mode = "mixed" if len(providers) > 1 else "live" if provider == "deepseek" else provider
    workers = status.get("workers") or ", ".join(str(run["workers"]) for run in runs if run.get("workers"))
    if not status.get("run_id"):
        workers = status.get("worker_limit", workers)
    tasks = status.get("tasks", [])
    counts = status.get("counts", {})
    launched = sum(bool(task.get("generation") or task.get("attempt_id")) for task in tasks)
    run_label = status.get("run_id") or ", ".join(run["run_id"] for run in runs) or "—"
    lines = [
        f"Hybrid Harness · {_terminal(status.get('project_id'))} · "
        f"{_terminal(run_label)} · {_terminal(mode)} · {_terminal(status.get('status'))}",
        f"Planned {status.get('planned', len(tasks))} | Launched {status.get('started', launched)} | "
        f"Workers {status.get('active', 0)}/"
        f"{_terminal(workers or None)} | Worker peak {status.get('peak', 0)}",
        f"Mock active {status.get('mock_active', 0)} · calls {status.get('mock_calls', 0)} · "
        f"peak {status.get('mock_peak', 0)} | HTTP active {status.get('http_active', 0)} · "
        f"calls {status.get('http_calls', 0)} · peak {status.get('http_peak', 0)}",
        f"Queued {counts.get('queued', 0)} | Validating {counts.get('validating', 0)} "
        f"(active checks {status.get('validations_active', 0)}) | "
        f"Revision {counts.get('revision_requested', 0)} (total {status.get('revisions', 0)}) | "
        f"Review {counts.get('review_pending', 0)} | "
        f"Accepted {counts.get('accepted', 0)} | Failed {counts.get('failed', 0)} | "
        f"Blocked {counts.get('blocked', 0)} | Cancelled {counts.get('cancelled', 0)}",
    ]
    totals = cost.get("totals_by_currency", {})
    for currency, amounts in sorted(totals.items()):
        settled, reserved, unresolved = (
            Decimal(amounts.get(field, 0)).scaleb(-6)
            for field in ("settled_micros", "reserved_micros", "unresolved_micros")
        )
        lines.append(f"{_terminal(currency)} · settled {settled:f} · reserved {reserved:f} · "
                     f"unresolved {unresolved:f}")
    if not totals:
        lines.append("No provider charges or reservations recorded")
    if cost.get("threshold_percent") in (80, 95, 100):
        lines.append(f"Budget alert {cost['threshold_percent']}% of daily limit committed")
    lines.append(f"Budget reset (Moscow) {_terminal(cost.get('resets_at'))} · Codex activity and spend unavailable")

    if tasks:
        lines.append("")
        if status.get("total_rows", len(tasks)) > len(tasks):
            lines.append(f"Showing {len(tasks)} of {status['total_rows']} tasks, cursor {status.get('cursor', 0)}")
        lines.append("Task / role · state · attempt · duration · latest event")
    for task in tasks:
        started = task.get("started_at")
        duration = max(0, (task.get("finished_at") or now) - started) if started else None
        event = latest.get(task["task_id"], task.get("waiting_reason"))
        role = task.get("role") or task.get("provider")
        elapsed = f"{duration:.1f}s" if duration is not None else "—"
        lines.append(
            f"{_terminal(task.get('task_key') or task['task_id'])} / {_terminal(role)} · "
            f"{_terminal(task.get('status'))} · {_terminal(task.get('generation') or None)} · "
            f"{elapsed} · {_terminal(event)}",
        )
    return "\n".join(lines)


def watch(rpc: Callable, scope: dict) -> None:
    cursor = 0
    latest: dict[str, str] = {}
    run = {key: value for key, value in scope.items() if key == "run_id"}
    while True:
        status = rpc("get_status", scope)
        cost = rpc("get_cost", run)
        for _ in range(3):
            page = rpc("get_events", run | {"cursor": cursor, "limit": 100})
            for event in page["events"]:
                if event.get("task_id"):
                    latest[event["task_id"]] = event["type"]
            cursor = page["next_cursor"]
            if not page["has_more"]:
                break
        prefix = "\033[2J\033[H" if sys.stdout.isatty() else ""
        print(prefix + dashboard(status, cost, latest, now=time.time()), flush=True)
        time.sleep(2)
