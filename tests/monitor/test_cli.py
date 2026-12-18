import json
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from hybrid_harness import cli, ipc, mcp
from hybrid_harness.cli import _watch
from hybrid_harness.errors import HarnessError


@pytest.fixture
def client(monkeypatch, tmp_path):
    calls = []
    replies = {}
    home = tmp_path / "hybrid-home"
    monkeypatch.setitem(sys.modules, "hybrid_harness.app", SimpleNamespace(home_dir=lambda: home))

    def request(home_path, project, method, params, *, owner):
        assert home_path == home
        calls.append((project, method, params, owner))
        reply = replies.get(method, {"ok": True})
        if isinstance(reply, HarnessError):
            raise reply
        return reply.pop(0) if isinstance(reply, list) else reply

    monkeypatch.setattr(ipc, "request", request)
    return calls, replies


def test_project_root_and_owner_plans(client, capsys, tmp_path):
    calls, _ = client
    root = tmp_path / "Папка проекта"
    assert cli.main(["--json", "demo", "init", "--project", "sample", "--root", str(root), "--scenario", "shop"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert cli.main(["codex", "install", "--project", "sample", "--dry-run", "--profile", "full", "--json"]) == 0
    assert calls[0] == ("sample", "demo_init", {"root": str(root), "scenario": "shop"}, True)
    project, method, params, owner = calls[1]
    assert (project, method, owner) == ("sample", "codex_install", True)
    assert not params["apply"] and params["profile"] == "full"
    assert Path(params["executable"]).is_absolute()
    assert Path(params["executable"]).stem == "hybridctl"
    with pytest.raises(SystemExit) as exc:
        cli.main(["integrate", "--run", "run-1"])
    assert exc.value.code == 2
    assert len(calls) == 2


def test_submit_validates_before_owner_rpc(client, capsys, tmp_path):
    calls, _ = client
    path = tmp_path / "Задача.json"
    payload = {
        "schema_version": 1,
        "idempotency_key": "discount-v1",
        "task_key": "discount",
        "kind": "edit",
        "goal": "Скидка",
        "depends_on": [],
        "read_paths": ["spec/discount.md"],
        "write_paths": ["rules/discount.json"],
        "acceptance": ["Ровно 5%"],
        "test_profile": "discount-data",
        "max_output_tokens": 1500,
        "risk": "low",
    }
    command = ["submit", "--project", "sample", "--file", str(path)]
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8-sig")
    assert cli.main(command + ["--dry-run"]) == 0
    assert cli.main(command) == 0
    assert calls == [("sample", "preview", {"payload": payload}, True), ("sample", "submit_task", payload, True)]
    batch = {"schema_version": 1, "idempotency_key": "batch", "tasks": [payload]}
    path.write_text(json.dumps(batch), encoding="utf-8")
    assert cli.main(command) == 0
    assert calls[-1] == ("sample", "submit_batch", batch, True)
    capsys.readouterr()
    path.write_text('{"synthetic-private":"marker", "synthetic-private":1}', encoding="utf-8")
    assert cli.main(command) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err)["error"]["code"] == "INVALID_JSON"
    assert "marker" not in output.err
    assert len(calls) == 3


def test_call_is_project_scoped_and_errors_are_json(client, capsys):
    calls, replies = client
    assert cli.main(["call", "--project", "sample", "capabilities"]) == 0
    assert calls[-1] == ("sample", "capabilities", {}, False)
    capsys.readouterr()
    assert cli.main(["call", "--project", "sample", "stop"]) == 1
    assert len(calls) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "UNKNOWN_TOOL"
    replies["get_status"] = HarnessError("SERVICE_OFFLINE", "Start the dispatcher with hybridctl serve")
    assert cli.main(["status", "--run", "run-1"]) == 1
    assert calls[-1] == (None, "get_status", {"run_id": "run-1"}, True)
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "SERVICE_OFFLINE"


def test_review_and_cost_reconciliation_require_apply(client, tmp_path):
    calls, _ = client
    path = tmp_path / "decision.json"
    decision = {"verdict": "approve", "base_commit": "a" * 40, "patch_sha256": "b" * 64, "findings": []}
    path.write_text(json.dumps(decision), encoding="utf-8")
    review = ["review", "--task", "task-1", "--file", str(path)]
    reconcile = ["reconcile", "--project", "sample", "--attempt", "attempt-1", "--actual-micros", "1000",
                 "--currency", "CNY"]
    for args in (review, reconcile):
        with pytest.raises(SystemExit) as exc:
            cli.main(args)
        assert exc.value.code == 2
    assert calls == []
    assert cli.main(review + ["--apply"]) == 0
    assert cli.main(reconcile + ["--apply"]) == 0
    assert calls == [
        (None, "owner_review", {"task_id": "task-1", "decision": decision, "apply": True}, True),
        ("sample", "reconcile", {"attempt_id": "attempt-1", "actual_micros": 1000, "currency": "CNY",
                                  "apply": True}, True),
    ]


def test_profile_add_transmits_hidden_cases_only_to_owner_rpc(client, capsys, tmp_path):
    calls, replies = client
    path = tmp_path / "Профиль проверок.json"
    profile = {"schema_version": 1, "path": "calc.py", "function": "clamp",
               "cases": [{"args": [-1], "expected": 0}, {"args": [37001], "expected": 37001}]}
    path.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8-sig")
    command = ["profile", "add", "--project", "sample", "--file", str(path)]
    for options in ([], ["--dry-run", "--apply"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(command + options)
        assert exc.value.code == 2
    assert calls == []
    capsys.readouterr()
    for option, apply in (("--dry-run", False), ("--apply", True)):
        summary = {"project_id": "sample", "test_profile": "python-example", "cases": 2, "applied": apply}
        replies["profile_add"] = summary | {"profile": profile}
        assert cli.main(command + [option]) == 0
        output = capsys.readouterr()
        assert not output.err
        assert json.loads(output.out) == summary
    assert calls == [("sample", "profile_add", {"profile": profile, "apply": apply}, True) for apply in (False, True)]


def test_mcp_does_not_expose_profile_registration(client, monkeypatch, tmp_path, capsys):
    calls, _ = client
    assert cli.main(["call", "--project", "sample", "profile_add"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "UNKNOWN_TOOL"
    messages = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                                     "clientInfo": {"name": "fixture", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "profile_add", "arguments": {"apply": True}}},
    ]
    source = BytesIO(b"".join(json.dumps({"jsonrpc": "2.0"} | message).encode() + b"\n" for message in messages))
    target = BytesIO()
    with monkeypatch.context() as io:
        io.setattr(sys, "stdin", SimpleNamespace(buffer=source))
        io.setattr(sys, "stdout", SimpleNamespace(buffer=target))
        assert mcp.run(tmp_path, "sample") == 0
    _, listing, refusal = (json.loads(line)["result"] for line in target.getvalue().splitlines())
    assert "profile_add" not in {tool["name"] for tool in listing["tools"]}
    assert refusal["isError"] and refusal["structuredContent"]["error"]["code"] == "UNKNOWN_TOOL"
    assert calls == []


@pytest.mark.parametrize("state,code", [("accepted", 0), ("blocked", 1), ("partial", 1)])
def test_demo_wait_returns_terminal_run(client, capsys, monkeypatch, state, code):
    calls, replies = client
    replies["demo_run"] = {"run_id": "run-1"}
    replies["get_status"] = [{"status": "running"}, {"status": state}]
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda seconds: None))
    assert cli.main(["demo", "run", "--project", "sample", "--workers", "30", "--wait"]) == code
    assert json.loads(capsys.readouterr().out) == {"run_id": "run-1", "status": state}
    assert calls[0] == ("sample", "demo_run", {"provider": "mock", "workers": 30}, True)


def test_demo_wait_exposes_run_after_timeout(client, capsys, monkeypatch):
    _, replies = client
    replies["demo_run"] = {"run_id": "run-1"}
    replies["get_status"] = {"status": "running"}
    times = iter((0, 3))
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: next(times)))
    assert cli.main(["demo", "run", "--project", "sample", "--wait", "--timeout", "1"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["run_id"] == "run-1"
    assert payload["error"]["code"] == "WAIT_TIMEOUT"


def test_watch_reads_each_new_event_page_once(client, capsys, monkeypatch):
    calls, replies = client
    task = {"task_id": "t-1", "task_key": "sample-task", "generation": 2, "started_at": 10,
            "status": "running", "provider": "mock"}
    replies["get_status"] = {"project_id": "sample", "run_id": "run-1", "provider": "mock", "tasks": [task],
                             "counts": {"queued": 2, "review_pending": 3}, "workers": 5,
                             "http_active": 0, "mock_active": 4, "mock_peak": 5}
    replies["get_cost"] = {"resets_at": "2026-12-19T00:00:00+03:00", "totals_by_currency": {
        "CNY": {"settled_micros": 40000, "reserved_micros": 260000, "unresolved_micros": 100000},
    }}
    replies["get_events"] = [
        {"events": [{"task_id": "t-1", "type": "attempt_claimed"}], "next_cursor": 12, "has_more": True},
        {"events": [{"task_id": "t-1", "type": "test\x1b[2J"}], "next_cursor": 17, "has_more": False},
        {"events": [], "next_cursor": 17, "has_more": False},
    ]
    sleeps = iter((None, KeyboardInterrupt()))

    def sleep(seconds):
        exc = next(sleeps)
        if exc:
            raise exc

    monkeypatch.setattr(_watch, "time", SimpleNamespace(time=lambda: 13, sleep=sleep))
    assert cli.main(["status", "--project", "sample", "--run", "run-1", "--watch"]) == 0
    assert [params["cursor"] for _, method, params, _ in calls if method == "get_events"] == [0, 12, 17]
    output = capsys.readouterr().out
    assert "Mock active 4" in output and "HTTP active 0" in output
    assert "reserved 0.260000" in output and "test [2J" in output and "\x1b" not in output
    assert "sample-task / mock · running · 2 · 3.0s" in output
