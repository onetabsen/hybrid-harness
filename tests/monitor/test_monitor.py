import json
import re

from hybrid_harness.monitor import render


def snapshot(html):
    script = re.search(r'<script type="application/json" id="snapshot">([^<]*)</script>', html)
    assert script is not None
    return json.loads(script[1])


def test_empty_monitor_is_autonomous_and_roles_are_observations():
    html = render({}, [], {})
    body = snapshot(html)
    assert body["roles"] == {}
    assert body["planned"] == body["launched"] == 0
    assert body["jobs"] == body["hist"] == []
    assert "Готово к работе" in html
    assert '<script src=' not in html and '<link rel=' not in html
    assert "default-src 'none'" in html
    assert "HYBRID HARNESS　/　CODEX + DEEPSEEK" in html


def test_monitor_keeps_measurements_and_attempt_history_separate():
    task = {"task_id": "task-1", "task_key": "discount", "run_id": "run-1", "attempt_id": "attempt-2",
            "status": "accepted", "provider": "mock", "generation": 2}
    status = {
        "provider": "mock", "tasks": [task], "counts": {"accepted": 1}, "runs": [{"run_id": "run-1"}],
        "mock_active": 1, "mock_calls": 2, "mock_peak": 1, "http_calls": 0, "http_active": 0,
        "roles": {"A0": {"state": "done", "note": "Проверено"}, "hh_ui": "running"},
        "attempts": [
            task | {"attempt_id": "attempt-1", "attempt_status": "superseded", "generation": 1,
                    "created_at": 10, "finished_at": 11, "summary": "Первая попытка", "verdict": "revise",
                    "checks": [{"status": "FAIL", "name": "discount-data"}]},
            task | {"attempt_status": "review_pending", "created_at": 11, "finished_at": 14,
                    "summary": "Исправлено", "verdict": "approve", "source": "mock"},
        ],
    }
    events = [
        {"cursor": 1, "created_at": 11, "type": "review_recorded", "task_id": "task-1", "attempt_id": "attempt-1"},
        {"cursor": 2, "created_at": 13, "type": "review_recorded", "task_id": "task-1", "attempt_id": "attempt-2"},
        {"cursor": 3, "created_at": 14, "type": "task_accepted", "task_id": "task-1"},
    ]
    cost = {"resets_at": "2026-12-19T00:00:00+03:00", "totals_by_currency": {
        "USD": {"settled_micros": 2000, "unresolved_micros": 5},
        "CNY": {"settled_micros": 1000, "reserved_micros": 10000},
    }}
    body = snapshot(render(status, events, cost))
    assert body["info"]["mock_calls"] == 2 and body["info"]["http_calls"] == 0
    assert body["planned"] == body["launched"] == 1
    first, second = body["jobs"]
    assert first["state"] == "superseded" and first["started_at"] == 10
    assert first["checks"] == [{"name": "discount-data", "status": "FAIL"}]
    assert first["last_event"]["cursor"] == 1
    assert second["state"] == "accepted" and second["source"] == "mock"
    assert second["last_event"]["type"] == "task_accepted"
    assert body["roles"] == {"A0": {"state": "done", "note": "Проверено"},
                             "hh_ui": {"state": "running", "note": ""}}
    assert body["cost"]["totals_by_currency"] == cost["totals_by_currency"]


def test_monitor_escapes_inert_json_and_excludes_raw_data():
    hostile = '</script><img src=x onerror="alert(1)">&\u2028\u2029'
    sentinel = "SYNTHETIC_RAW_PROVIDER_TEXT"
    task = {"task_id": hostile, "task_key": hostile, "run_id": "run-1", "status": "queued", "summary": hostile,
            "raw_response": sentinel, "worktree": sentinel}
    event = {"type": hostile, "data": {"reason": hostile, "raw": sentinel}}
    status = {"tasks": [task], "project": {"root": sentinel}, "project_id": hostile, "docs": {"checks": hostile}}
    html = render(status, [event], {"totals_by_currency": {"CNY": {"tariff_source": sentinel}}})
    assert hostile not in html and sentinel not in html and "<img src=x" not in html
    assert "\\u003c/script\\u003e" in html and "\\u2028\\u2029" in html
    data = snapshot(html)
    assert data["jobs"][0]["summary"] == data["docs"]["checks"] == data["info"]["project_id"] == hostile
    assert ".innerHTML" not in html
