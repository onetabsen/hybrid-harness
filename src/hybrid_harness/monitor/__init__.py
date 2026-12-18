"""Render a self-contained monitor from project-scoped dispatcher summaries."""

import base64
import hashlib
import json
import re
import time
from importlib.resources import files

from ..reports import safe_text

_ROLES = ("A0", "hh_core", "hh_provider", "hh_mcp", "hh_git", "hh_qa", "hh_ui")
_DOCS = ("checks", "handoff", "morning", "plan")
_AMOUNTS = (
    "settled_micros", "confirmed_micros", "estimated_micros", "reserved_micros", "unresolved_micros",
)
_COST_COUNTERS = ("requests", "prompt_tokens", "cache_hit_tokens", "completion_tokens")
_USAGE = ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens")
_METRICS = (
    "active", "peak", "mock_active", "mock_peak", "mock_calls", "http_active", "http_peak", "http_calls",
    "validations_active", "revisions", "worker_limit",
)
_JS_ESCAPES = str.maketrans({"<": r"\u003c", ">": r"\u003e", "&": r"\u0026"})
_UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_ROLE_STATES = {"running", "done", "blocked", "failed", "plan"}
_JS_SAFE_INT = 2**53 - 1


def _short(value: object, max_chars: int = 480) -> str:
    if isinstance(value, str):
        value = safe_text(_UNSAFE_CONTROL.sub("", value))
        return value[:max_chars] + ("…" if len(value) > max_chars else "")
    return ""


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _objects(value: object) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _strings(data: dict, *names: str) -> dict:
    return {name: _short(data[name], 160) for name in names if isinstance(data.get(name), str)}


def _integers(data: dict, *names: str) -> dict:
    return {name: data[name] for name in names if type(data.get(name)) is int and 0 <= data[name] <= _JS_SAFE_INT}


def _timestamps(data: dict, *names: str) -> dict:
    return {name: data[name] for name in names if type(data.get(name)) in (int, float) and 0 < data[name] < 8.64e15}


def _amounts(data: dict, *names: str) -> dict:
    return {
        name: str(data[name]) if abs(data[name]) > _JS_SAFE_INT else data[name]
        for name in names if type(data.get(name)) is int and -(2**63) <= data[name] < 2**63
        and (name == "available_micros" or data[name] >= 0)
    }


def _id(data: dict, name: str) -> str | None:
    value = data.get(name)
    return value if isinstance(value, str) and 0 < len(value) <= 160 and value == _short(value, 160) else None


def _currency(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Z]{3}", value) is not None


def _checks(value: object) -> list[dict]:
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    checks = []
    for row in value[:20]:
        if isinstance(row, dict):
            check = _strings(row, "name", "profile", "test_profile", "status", "code", "reason", "detail")
            if isinstance(row.get("passed"), bool):
                check["passed"] = row["passed"]
            if check:
                checks.append(check)
        elif isinstance(row, str):
            checks.append({"name": _short(row)})
    return checks


def _snapshot(status: dict, events: list[dict], cost: dict) -> dict:
    scope = {name: status[name] for name in ("project_id", "run_id") if _id(status, name)}

    def in_scope(row: dict) -> bool:
        return all(row.get(name) is None or row[name] == value for name, value in scope.items())

    if not in_scope(cost):
        cost = {}
    current = {task_id: task for task in _objects(status.get("tasks"))
               if in_scope(task) and (task_id := _id(task, "task_id"))}
    attempts = {attempt_id: attempt for attempt in _objects(status.get("attempts"))
                if in_scope(attempt) and _id(attempt, "task_id") in current and (attempt_id := _id(attempt, "attempt_id"))}
    rows = list(attempts.values()) + [
        task for task in current.values() if _id(task, "attempt_id") not in attempts
    ]
    last_event: dict[tuple[str, str], dict] = {}
    history = []
    for event in _objects(events):
        event_type = _short(event.get("type"), 100)
        if not event_type or not in_scope(event):
            continue
        details = _object(event.get("data"))
        detail = " · ".join(_short(details.get(field), 160) for field in ("status", "reason", "verdict", "source")
                            if isinstance(details.get(field), str))
        history_record = _integers(event, "cursor") | _timestamps(event, "created_at") | _strings(
            event, "task_id", "attempt_id", "run_id",
        ) | {
            "type": event_type, "detail": detail,
        }
        history.append(history_record)
        attempt_id = _id(event, "attempt_id")
        task_id = _id(event, "task_id")
        key = ("attempt", attempt_id) if attempt_id else ("task", task_id) if task_id else None
        if key and history_record.get("cursor", 0) >= last_event.get(key, {}).get("cursor", 0):
            last_event[key] = history_record

    charges = {attempt_id: row for row in _objects(cost.get("attempts"))
               if in_scope(row) and _currency(row.get("currency")) and (attempt_id := _id(row, "attempt_id"))}
    jobs = []
    for entry in rows:
        task_id = entry["task_id"]
        attempt_id = _id(entry, "attempt_id")
        task = current[task_id]
        current_attempt = _id(task, "attempt_id") == attempt_id
        state = (task.get("status") if current_attempt else entry.get("attempt_status")) or entry.get("status")
        charge = charges.get(attempt_id, {}) if attempt_id is not None else {}
        charge_view = _strings(charge, "currency", "state")
        charge_state = charge_view.get("state")
        if charge_state in ("settled", "reconciled"):
            charge_view.update(_amounts(charge, "amount_micros"))
        if charge_state in ("reserved", "sent", "unknown"):
            target = "unresolved_micros" if charge_state == "unknown" else "reserved_micros"
            if "reserve_micros" in (reserve := _amounts(charge, "reserve_micros")):
                charge_view[target] = reserve["reserve_micros"]
        attempt_event = last_event.get(("attempt", attempt_id)) if attempt_id else None
        task_event = last_event.get(("task", task_id))
        if current_attempt and task_event and (
            not attempt_event or task_event.get("cursor", 0) > attempt_event.get("cursor", 0)
        ):
            attempt_event = task_event
        timestamps = _timestamps(entry, "started_at", "created_at", "finished_at")
        jobs.append(_strings(task, "task_key", "run_id", "provider", "role") |
                    _strings(entry, "patch_sha256", "verdict", "source") | _integers(entry, "generation") | {
            "id": attempt_id or task_id,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "current": current_attempt,
            "state": _short(state, 80),
            "started_at": timestamps.get("started_at", timestamps.get("created_at")),
            "finished_at": timestamps.get("finished_at"),
            "passed": entry["passed"] if isinstance(entry.get("passed"), bool) else None,
            "summary": _short(entry.get("summary")),
            "model": _short(entry.get("model"), 120),
            "checks": _checks(entry.get("checks")),
            "reason": _short(entry.get("attempt_reason") or entry.get("reason") or task.get("waiting_reason")),
            "usage": _integers(_object(entry.get("usage")), *_USAGE) | _integers(charge, *_USAGE),
            "charge": charge_view,
            "last_event": attempt_event,
        })

    roles = {}
    marks = _object(status.get("roles"))
    for role in _ROLES:
        mark = marks.get(role)
        if isinstance(mark, str):
            mark = {"state": mark}
        mark = _object(mark)
        state = _short(mark.get("state"), 80)
        if state in _ROLE_STATES:
            roles[role] = _strings(mark, "state", "w") | _timestamps(mark, "start", "end", "seen") | {
                "note": _short(mark.get("note")),
            }
    docs = _object(status.get("docs"))
    budget = _strings(cost, "moscow_day", "resets_at") | _amounts(cost, "daily_limit_micros", "available_micros")
    if _currency(cost.get("budget_currency")):
        budget["budget_currency"] = cost["budget_currency"]
        if cost.get("threshold_percent") in (80, 95, 100):
            budget["threshold_percent"] = cost["threshold_percent"]
    info = _strings(status, "project_id", "run_id", "status", "provider", "mode") | _integers(status, "workers", *_METRICS)
    states = _object(status.get("counts"))
    return {
        "at": time.time(),
        "info": info | {"online": status.get("online") is True},
        "example": status.get("example") is True,
        "counts": _integers(states, "queued", "running", "validating", "review_pending", "accepted", "failed",
                           "blocked", "revision_requested", "cancelled"),
        "planned": len(current),
        "launched": sum(bool(_integers(task, "generation").get("generation") or _id(task, "attempt_id"))
                        for task in current.values()),
        "runs": [_strings(run, "run_id", "status", "provider") | _integers(run, "workers") | _timestamps(run, "created_at")
                 for run in _objects(status.get("runs")) if in_scope(run) and _id(run, "run_id")],
        "jobs": jobs,
        "roles": roles,
        "hist": history,
        "docs": {name: _short(docs.get(name), 4000) for name in _DOCS},
        "cost": budget | {
            "totals_by_currency": {
                code: _amounts(bucket, *_AMOUNTS) | _integers(bucket, *_COST_COUNTERS)
                for code, bucket in _object(cost.get("totals_by_currency")).items()
                if _currency(code) and isinstance(bucket, dict)
            },
        },
    }


def render(status: dict, events: list[dict], cost: dict) -> str:
    """Produce offline HTML with inert, explicitly projected JSON data."""
    template = files(__package__).joinpath("monitor.tpl").read_text(encoding="utf-8")
    script = template.split("<script>", 1)[1].split("</script>", 1)[0]
    script_digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    snapshot = json.dumps(_snapshot(status, events, cost), ensure_ascii=True, allow_nan=False).translate(_JS_ESCAPES)
    return template.replace("___SCRIPT_SHA256___", script_digest, 1).replace("___SNAP___", snapshot, 1)
