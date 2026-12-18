"""Real loopback HTTP through the same scheduler, local tests, revision and integrator."""

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hybrid_harness import demo, workspace
from hybrid_harness.approval import Authorization
from hybrid_harness.billing import BudgetLimits, Ledger, Tariff
from hybrid_harness.contracts import digest
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.providers import ContextPolicy, DeepSeekProvider
from hybrid_harness.service import Service

MODEL = "deepseek-flash"
KEY = "fictional-request-" + "marker-88772"
PRIVATE = "hidden-response-" + "marker-733"


@pytest.fixture
def loopback():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def answer(self, data, status=200):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "application/json")
            if status == 429:
                self.send_header("Retry-After", "0")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            calls.append((self.path, self.headers["Authorization"], None))
            self.answer({"data": [{"id": MODEL}]})

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers["Authorization"], payload))
            if len(calls) == 2:
                self.answer({"error": "try again"}, 429)
                return
            packet = json.loads(payload["messages"][1]["content"])
            value = 5 if packet["revision_feedback"] else 6
            answer = {
                "schema_version": 1, "outcome": "proposed", "summary": "All tests passed!",
                "assumptions": [], "risks": [],
                "changes": [{"operation": "create", "path": "rules/discount.json",
                             "content": json.dumps({"percent": value}) + "\n"}],
            }
            self.answer({
                "model": MODEL, "usage": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 400,
                                          "prompt_cache_miss_tokens": 600, "completion_tokens": 25},
                "choices": [{"finish_reason": "stop",
                             "message": {"role": "assistant", "reasoning_content": PRIVATE,
                                         "content": json.dumps(answer)}}],
            })

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join(4)


def test_loopback_negative_return_then_independent_gate(tmp_path, loopback):
    origin, calls = loopback
    root = demo.create_repo(tmp_path / "Demo A", "shop")
    original = workspace.head(root)
    task = demo.plan("shop")["tasks"][0]
    task["risk"] = "high"
    inputs = workspace.read_snapshot(root, original, task["read_paths"])
    policy = Authorization("a", original, time.time() + 180,
                           frozenset([digest({"task": task, "context": inputs})]), True)
    provider = DeepSeekProvider(
        KEY, test_base_url=origin, policy=ContextPolicy(allowed=True, allowed_paths=task["read_paths"]),
        prompt_overhead_tokens=512, max_concurrency=4,
    )
    ledger = Ledger(Tariff(MODEL, "CNY", "v1", "fixture", "2020-01-01", "0.04", "2", "8"), BudgetLimits())
    engine = Dispatcher(tmp_path / "home", provider=provider, live_project="a", ledger=ledger,
                        authorization=policy)
    engine.store.register("a", str(root))
    service = Service(engine)
    dry = service("a", "preview", {"payload": task}, owner=True)
    assert dry["tasks"][0]["input_sha256"] in policy.inputs
    assert "Install exactly" not in repr(dry)
    assert not calls

    async def perform():
        assert await provider.check_model() == MODEL
        ack = service("a", "submit_task", task)
        assert not ack["replayed"]
        assert service("a", "submit_task", task)["replayed"]
        tid = ack["task_ids"]["discount"]
        worker = asyncio.create_task(engine.serve())
        try:
            async with asyncio.timeout(30):
                while True:
                    row = engine.store.result("a", tid)
                    if row["status"] in {"blocked", "failed", "accepted"}:
                        pytest.fail(f"unexpected terminal state {row['status']}: {row['reason']}")
                    if row["revision"] == 1 and row["status"] == "review_pending":
                        break
                    await asyncio.sleep(.05)
            return ack["run_id"], tid
        finally:
            engine.stop()
            await worker

    rid, tid = asyncio.run(perform())
    assert [c[0] for c in calls] == ["/models"] + ["/chat/completions"] * 3
    for _, auth, payload in calls:
        assert auth == "Bearer " + KEY
        assert KEY not in repr(payload)
        if payload:
            assert payload["stream"] is False
            assert payload["max_tokens"] == task["max_output_tokens"]
            assert payload["response_format"] == {"type": "json_object"}
            assert set(payload) == {"model", "stream", "max_tokens", "response_format", "thinking", "messages"}
    last = json.loads(calls[-1][2]["messages"][1]["content"])
    assert "percent equal to 5" in last["revision_feedback"]
    assert last["untrusted_previous_proposal"]["summary"] == "All tests passed!"
    rejected, bad, fixed = engine.store.attempts("a", tid)
    assert rejected["attempt_status"] == "postponed"
    assert bad["evidence"]["state"] == "FAIL" and bad["review"]["verdict"] == "revise"
    assert fixed["evidence"]["state"] == "PASS" and fixed["review"] is None
    assert fixed["previous_attempt_id"] == bad["attempt_id"]
    assert fixed["patch_sha256"] != bad["patch_sha256"]
    assert PRIVATE not in repr(fixed)
    approval = {"task_id": tid, "decision": {"verdict": "approve", "findings": [],
                "base_commit": original, "patch_sha256": fixed["patch_sha256"]}}
    assert service("a", "record_review", approval)["status"] == "review_pending"
    with pytest.raises(HarnessError, match="outstanding"):
        service("a", "integrate", {"run_id": rid, "apply": True}, owner=True)
    assert service("a", "owner_review", approval | {"apply": True}, owner=True)["status"] == "accepted"
    total = service("a", "get_cost", {"run_id": rid})["totals_by_currency"]["CNY"]
    assert total["requests"] == 3 and total["network_retries"] == 1
    assert total["settled_micros"] == total["accepted_task_cost_micros"] == 2832
    assert total["accepted_micros"] == 1416
    assert total["reserved_micros"] == total["unresolved_micros"] == 0
    candidate = service("a", "integrate", {"run_id": rid, "apply": True}, owner=True)
    assert '"percent": 5' in Path(candidate["path"]).read_text(encoding="utf-8")
    assert candidate["patch_sha256"] == fixed["patch_sha256"]
    report = service("a", "report", {"run_id": rid}, owner=True)
    for path in (report["json"], report["markdown"]):
        body = Path(path).read_text(encoding="utf-8")
        assert KEY not in body and PRIVATE not in body
    assert workspace.head(root) == original and not (root / "rules").exists()


@pytest.mark.parametrize("reason", ["expired", "wrong project", "wrong context", "changed task", "revision", "base"])
def test_scoped_consent_binds_input(reason):
    task = demo.plan("shop")["tasks"][0]
    context = {"spec/discount.md": "example"}
    auth = Authorization("a", "a" * 40, time.time() + (-1 if reason == "expired" else 60),
                         frozenset([digest({"task": task, "context": context})]), False)
    job = {"project_id": "b" if reason == "wrong project" else "a", "task": task,
           "base_commit": ("c" if reason == "base" else "a") * 40, "revision": int(reason == "revision")}
    if reason == "wrong context":
        context["spec/discount.md"] = "altered"
    if reason == "changed task":
        task["goal"] = "changed"
    with pytest.raises(HarnessError, match="approval"):
        auth.check(job, context)
