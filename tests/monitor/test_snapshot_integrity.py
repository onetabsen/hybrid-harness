import base64
import hashlib
import json
import re

from hybrid_harness.monitor import render


def _snapshot(html):
    script = re.search(r'<script type="application/json" id="snapshot">([^<]*)</script>', html)
    assert script is not None
    return json.loads(script[1])


def test_corrupt_rows_cannot_break_the_snapshot_or_add_unknown_roles():
    secret = "authorization: Bearer synthetic-only-mock"
    body = _snapshot(render(
        {
            "tasks": [None, "broken", {"task_id": {}},
                      {"task_id": "t1", "status": "queued", "started_at": float("inf"),
                       "generation": True, "usage": [1], "summary": secret, "checks": {"name": "first", "reason": secret}}],
            "attempts": [{"task_id": "other-project", "attempt_id": "foreign", "summary": "other project"}],
            "docs": {"checks": secret + "\u202e"},
            "roles": {"A0": {"state": {}}, "hh_ui": {"state": "done", "note": "verified\u202e"},
                      "unrecognized": "running"},
            "counts": {"queued": 1, "running": -1, "review_pending": True},
            "runs": [None, {"run_id": "r1", "workers": [5], "created_at": float("nan")}],
            "http_active": "one", "mock_active": 1, "example": "false",
        },
        [None, {"type": "task_queued", "task_id": "t1", "data": [secret], "cursor": 1},
         {"type": "note", "data": {"reason": secret}, "created_at": float("nan")}],
        {"attempts": [None, {"attempt_id": []}], "totals_by_currency": {"USD": None, "<CNY>": {}, "CNY": {}}},
    ))
    assert body["roles"] == {"hh_ui": {"state": "done", "note": "verified"}}
    assert body["runs"] == [{"run_id": "r1"}]
    assert body["counts"] == {"queued": 1}
    assert body["info"]["mock_active"] == 1 and "http_active" not in body["info"]
    assert not body["example"]
    assert body["planned"] == 1 and body["launched"] == 0
    assert body["jobs"][0]["started_at"] is None and body["jobs"][0]["usage"] == {}
    assert body["cost"]["totals_by_currency"] == {"CNY": {}}
    assert secret not in str(body) and "synthetic-only-mock" not in str(body)


def test_ledger_state_determines_per_attempt_cost_and_large_micros_are_exact():
    task = {"task_id": "t1", "attempt_id": "old", "status": "review_pending", "run_id": "r1"}
    attempts = [task | {"attempt_id": aid, "attempt_status": "superseded", "generation": generation}
                for generation, aid in enumerate(("paid", "unknown", "reserved", "released", "old"), 1)]
    large = 9_007_199_254_740_999
    cost = {"totals_by_currency": {"CNY": {"settled_micros": large}, "USD": {"reserved_micros": 25}},
            "attempts": [{"attempt_id": aid, "state": state, "currency": "CNY", "amount_micros": amount,
                          "reserve_micros": 35, "prompt_tokens": None}
                         for aid, state, amount in (
                             ("paid", "settled", large), ("unknown", "unknown", None),
                             ("reserved", "sent", None), ("released", "released", None), ("old", "reconciled", 0),
                         )]}
    attempts[0]["usage"] = {"prompt_tokens": 9, "completion_tokens": 2}
    body = _snapshot(render({"tasks": [task], "attempts": attempts}, [], cost))
    paid, unknown, reserved, released, current = body["jobs"]
    assert paid["charge"] == {"currency": "CNY", "state": "settled", "amount_micros": str(large)}
    assert paid["usage"] == {"prompt_tokens": 9, "completion_tokens": 2}
    assert unknown["charge"] == {"currency": "CNY", "state": "unknown", "unresolved_micros": 35}
    assert reserved["charge"] == {"currency": "CNY", "state": "sent", "reserved_micros": 35}
    assert released["charge"] == {"currency": "CNY", "state": "released"}
    assert current["charge"] == {"currency": "CNY", "state": "reconciled", "amount_micros": 0}
    assert [job["current"] for job in body["jobs"]] == [False, False, False, False, True]


def test_csp_authorizes_only_the_bundled_script():
    content = render({}, [], {})
    scripts = re.findall(r"<script>([\s\S]*?)</script>", content)
    assert len(scripts) == 1
    digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}';" in content
    assert "script-src 'unsafe-inline'" not in content


def test_snapshot_does_not_mix_explicitly_foreign_records():
    active = {"project_id": "shop", "run_id": "r1", "task_id": "t1", "attempt_id": "a1", "status": "running"}
    foreign = active | {"project_id": "load", "task_id": "foreign", "attempt_id": "foreign-a1"}
    html = render(
        {"project_id": "shop", "run_id": "r1", "tasks": [active, foreign],
         "runs": [{"run_id": "r1"}, {"run_id": "old-run"}]},
        [active | {"type": "in-scope"}, foreign | {"type": "foreign-event"}],
        {"project_id": "load", "totals_by_currency": {"CNY": {"settled_micros": 7000000}}},
    )
    snapshot = _snapshot(html)
    assert [job["id"] for job in snapshot["jobs"]] == ["a1"]
    assert [event["type"] for event in snapshot["hist"]] == ["in-scope"]
    assert snapshot["runs"] == [{"run_id": "r1"}]
    assert snapshot["cost"]["totals_by_currency"] == {}
