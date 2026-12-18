"""The offline test suite never starts an actual model turn."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from hybrid_harness import cli, codex_exec, demo, pipeline
from hybrid_harness.contracts import encode
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.service import Service


@pytest.fixture
def scope(tmp_path):
    engine = Dispatcher(tmp_path / "home")
    root = demo.create_repo(tmp_path / "demo", "shop")
    engine.store.register("a", str(root), "shop")
    task = demo.plan("shop", "plan-one")["tasks"][1]
    task["risk"] = "high"
    params = {k: task[k] for k in ("schema_version", "goal", "acceptance", "write_paths", "read_paths", "risk")}
    params.update(idempotency_key="plan-one", test_profiles=[task["test_profile"]])
    return Service(engine), task, params


def test_plan_requires_bound_consent_and_cannot_submit_itself(scope, monkeypatch):
    service, spec, request = scope
    calls = []

    def fixture(payload, action, model):
        calls.append((payload, action, model))
        return {"schema_version": 1, "idempotency_key": "plan-one", "tasks": [spec]}, {"identity_verified": False}

    monkeypatch.setattr(codex_exec, "invoke", fixture)
    args = {"payload": request, "model": "test-model", "apply": False}
    dry = service("a", "codex_plan", args, owner=True)
    assert request["goal"] not in str(dry) and not calls
    args.update(apply=True, approve_sha256=dry["input_sha256"])
    with pytest.raises(HarnessError) as approval:
        service("a", "codex_plan", {**args, "model": "other"}, owner=True)
    assert approval.value.code == "CONSENT_REQUIRED" and not calls
    plan = service("a", "codex_plan", args, owner=True)
    assert plan["status"] == "proposed" and not plan["submitted"]
    assert calls == [(request, "plan", "test-model")]
    assert json.loads(Path(plan["path"]).read_bytes())["tasks"] == [spec]
    assert service.store.status("a")["runs"] == []
    with pytest.raises(HarnessError) as channel:
        service("a", "codex_plan", args)
    assert channel.value.code == "FORBIDDEN"


@pytest.mark.parametrize("change", [
    {"write_paths": ["not-granted.md"]}, {"risk": "low"}, {"read_paths": ["other.txt"]},
    {"test_profile": "static-text"}, {"depends_on": ["shipping"]}, {"goal": "secret=fictional-private"},
])
def test_rejects_graph_widening_or_dirty_input(scope, change):
    _, spec, request = scope
    with pytest.raises(HarnessError):
        codex_exec.verify_plan(request, {"schema_version": 1, "idempotency_key": "plan-one",
                                        "tasks": [{**spec, **change}]})


def test_cli_never_runs_nested_reviewer(monkeypatch, capsys):
    monkeypatch.setenv("HYBRID_REVIEW_ONLY", "1")
    assert cli.main(["mcp", "--project", "a"]) == 1
    assert "RECURSION" in capsys.readouterr().err
    assert cli.main(["serve"]) == 1
    assert "RECURSION" in capsys.readouterr().err


def test_exec_adapter_only_passes_review_data_on_stdin(scope, monkeypatch):
    _, spec, request = scope
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-key")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("CODEX_API_KEY", "fixture-key")
    monkeypatch.setenv("CODEX_AUTH_TOKEN", "fixture-key")
    monkeypatch.setattr(codex_exec.shutil, "which", lambda _: str(Path(__file__).parent / "codex"))
    model = "test-model"
    answer = {"schema_version": 1, "idempotency_key": "plan-one", "tasks": [spec]}

    def run(args, **kw):
        assert "fixture-key" not in repr(kw)
        assert "HYBRID_HOME" not in kw["env"] and kw["env"]["HYBRID_REVIEW_ONLY"] == "1"
        if args[1:] == ["exec", "--help"]:
            return subprocess.CompletedProcess(args, 0, ("read-only " + " ".join(codex_exec._REQUIRED)).encode(), b"")
        if args[1:] == ["login", "status"]:
            return subprocess.CompletedProcess(args, 0, b"", b"Logged in using ChatGPT")
        assert args[1] == "exec" and args[-1] == "-" and request["goal"] not in repr(args)
        assert args[args.index("--sandbox") + 1] == "read-only"
        assert "--ignore-user-config" in args and "--ephemeral" in args and "mcp_servers={}" in args
        assert json.loads(kw["input"].splitlines()[-1]) == request
        assert "--trust" not in args and all(x in args for x in ("shell_tool", "multi_agent_v2", "plugins", "hooks"))
        schema = json.loads((kw["cwd"] / "schema.json").read_bytes())
        assert not schema["additionalProperties"]
        (kw["cwd"] / "last.json").write_bytes(encode(answer))
        stream = (b'{"type":"thread.started","thread_id":"local1"}\n'
                  b'{"type":"turn.started"}\n'
                  b'{"type":"item.completed","item":{"type":"agent_message","text":"I am test-model"}}\n'
                  b'{"type":"turn.completed"}\n')
        return subprocess.CompletedProcess(args, 0, stream, b"")

    monkeypatch.setattr(codex_exec.subprocess, "run", run)
    value, meta = codex_exec.invoke(request, "plan", model)
    assert value == answer and not meta["identity_verified"] and meta["observed_model"] is None


@pytest.mark.parametrize(("event", "code"), [
    ({"type": "item.started", "item": {"type": "mcp_tool_call"}}, "CODEX_TOOL"),
    ({"type": "turn.started", "model": "other"}, "CODEX_MODEL"),
    ({"type": "session.configured", "sandbox": "workspace-write"}, "CODEX_POLICY"),
    ({"type": "thread.started", "thread_id": "other"}, "CODEX_OUTPUT"),
    ({"type": "session.configured", "thread_id": "other"}, "CODEX_OUTPUT"),
    ({"type": "turn.failed"}, "CODEX_FAILED"),
])
def test_disallowed_protocol_events(event, code):
    with pytest.raises(HarnessError) as error:
        frames = [{"type": "thread.started", "thread_id": "one"}]
        if event["type"] not in {"turn.started", "session.configured", "thread.started"}:
            frames.append({"type": "turn.started"})
        codex_exec._metadata(b"\n".join(map(encode, [*frames, event])), "requested")
    assert error.value.code == code


@pytest.mark.parametrize(("verified", "model", "expected"), [
    (False, "gpt-6.3-astra", "BLOCKED"), (True, "other", "BLOCKED"), (True, "gpt-6.3-astra", "accepted"),
])
def test_review_does_not_count_an_unverified_identity(scope, monkeypatch, verified, model, expected):
    service, spec, _ = scope
    ack = service("a", "submit_task", spec)
    tid = ack["task_ids"][spec["task_key"]]
    engine = service.engine

    async def perform():
        job = engine.store.claim()
        assert job is not None
        await engine._execute(job)

    asyncio.run(perform())
    row = service.store.result("a", tid)
    assert row["status"] == "review_pending"
    decision = pipeline.decision(spec, row["evidence"])

    def invoke(payload, action, requested):
        assert "diff" in payload and "summary" not in payload and "review" not in payload
        assert action == "review" and requested == model
        return decision, {"observed_model": model if verified else None, "identity_verified": verified}

    monkeypatch.setattr(codex_exec, "invoke", invoke)
    args = {"model": model, "task_id": tid, "apply": False}
    dry = service("a", "codex_review", args, owner=True)
    args.update(apply=True, approve_sha256=dry["input_sha256"])
    outcome = service("a", "codex_review", args, owner=True)
    assert outcome["status"] == expected
    packet = Path(outcome["review_packet"]).read_text(encoding="utf-8")
    assert row["patch_sha256"] in packet and "get_diff" in packet and spec["task_key"] in packet
    actual = service.store.result("a", tid)
    if expected == "accepted":
        assert actual["status"] == "accepted" and actual["review"]["source"] == "independent"
        with engine.store.transaction() as con:
            key = con.execute("SELECT idempotency_key FROM review_receipts").fetchone()[0]
            assert key == ":exec:" + dry["input_sha256"]
    else:
        assert actual["status"] == "review_pending" and actual["reviews"] == []
