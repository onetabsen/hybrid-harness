"""Independent acceptance of closed numeric functions. No production transport is used."""

import asyncio
import io
import json
import sys
from importlib.resources import files
from types import SimpleNamespace

import pytest

from hybrid_harness import demo, workspace
from hybrid_harness.contracts import decode, encode
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.providers import MockProvider
from hybrid_harness.service import Service
from hybrid_harness.validation import _guest, check, profiles
from hybrid_harness.validation.expression import safe_function


def profile():
    return decode(files("hybrid_harness").joinpath("resources/examples/function-profile.json").read_bytes())


@pytest.mark.parametrize("source", [
    "def f(x): return x.__class__",
    "def f(x): return 'a'",
    "def f(x): return x ** x",
    "def f(x): return h(x)",
    "def f(x): return globals",
    "def f(x): return x[0]",
    "def f(x):\n while True: pass",
    "def f(x):\n def h(x): return x\n return x",
    "def f(x):\n import os\n return x",
    "def f(x:int): return x",
    "def f(x=0): return x",
    "def other(x): return x",
    "def f(x): return x\nx=1",
    "@wrapped\ndef f(x): return x",
    "def f(x,*args): return x",
    "def f(x): return (x for x in x)",
    "def f(x): return 1" + "\n#" * 1024,
])
def test_non_numeric_constructs_never_reach_the_guest(source):
    assert not safe_function(source, "f", 1)


@pytest.mark.parametrize("header", [
    "# coding: nonexistent_encoding\n", "#!/usr/bin/env python\r\n# -*- coding: utf-7 -*-\r\n",
    "\f# vim: set fileencoding=latin1:\r", "# coding: utf-8\n", "\ufeff# coding: utf-8\n",
])
def test_python_encoding_cookies_block_all_profiles(header):
    source = header + "def in_range(value): return 1 <= value <= 10\n"
    assert not safe_function(source, "in_range", 1)
    owner = profile() | {"function": "in_range", "path": "limits.py",
                         "cases": [{"args": [1], "expected": True}, {"args": [11], "expected": False}]}

    def forbidden(*args, **kwargs):
        pytest.fail("A file with an encoding cookie must not reach the runtime")

    for selected in ("python-boundary", "pyfn-" + "0" * 56, "python-static"):
        proof = check({"test_profile": selected}, {"limits.py": source}, runtime=forbidden, owner_profile=owner)
        assert proof["state"] == "FAIL" and not proof["passed"]


@pytest.mark.parametrize("custom", [True, False])
def test_guest_rechecks_bytes_before_entering_wasm(tmp_path, monkeypatch, custom):
    source = "# coding: nonexistent_encoding\ndef in_range(value): return 1 <= value <= 10\n"
    payload = encode({"source": source, "function": "in_range", "cases": [{"args": [1], "expected": True}]})
    monkeypatch.setattr(sys, "argv", ["guest", str(tmp_path), *(["--function"] if custom else [])])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload if custom else source.encode())))
    monkeypatch.setitem(sys.modules, "wasi_python", SimpleNamespace())
    assert _guest.main() == 2


@pytest.mark.parametrize("bad", [
    {"function": "import"}, {"path": "tools.txt"}, {"path": "../data.py"}, {"function": "f\n"},
    {"cmd": "forbidden"}, {"cases": [{"args": [0], "expected": 0}, {"args": [0], "expected": 1}]},
    {"cases": [{"args": [0], "expected": 0}, {"args": [0, 0], "expected": 0}]},
    {"cases": [{"args": [False], "expected": 0}, {"args": [1], "expected": True}]},
    {"cases": [{"args": [1], "expected": 0.0}, {"args": [2], "expected": 2}]},
])
def test_invalid_profile_not_registered(tmp_path, bad):
    with pytest.raises(HarnessError):
        profiles.register(tmp_path, "project", profile() | bad, apply=True)
    assert not (tmp_path / "projects").exists()


@pytest.mark.timeout(650)
def test_signed_rounding_reference_cases_in_the_guest(prepared_wasi):
    cases = [{"args": [x], "expected": answer} for x, answer in zip(
        [-9, -8, -7, -1, 0, 1, 3, 4, 5, 9], [-2, -2, -1, 0, 0, 1, 1, 1, 2, 3], strict=True,
    )]
    spec = profile() | {"function": "round_up", "cases": cases}
    for program, state in [("x // 4", "FAIL"), ("1 // x", "FAIL"), ("-(-x // 4)", "PASS")]:
        result = prepared_wasi(f"def round_up(x):\n    return {program}\n", profile=spec)
        assert result[0] == state


@pytest.mark.timeout(650)
def test_owner_profile_drives_revision_and_candidate(tmp_path, prepared_wasi):
    seen = []

    def generate(task, context, feedback, previous):
        seen.append(encode([task, context, feedback, previous]))
        wrong = "0" if not feedback else "False"
        source = (f"def clamp(x, low, high):\n    if low > high:\n        return {wrong}\n"
                  "    return low if x < low else high if x > high else x\n")
        return {"schema_version": 1, "summary": "Example function", "outcome": "proposed",
                "assumptions": [], "risks": [],
                "changes": [{"operation": "create", "path": "calc.py", "content": source}]}

    engine = Dispatcher(tmp_path / "home", runtime=prepared_wasi, mock=MockProvider(generate))
    service = Service(engine)
    root = demo.create_repo(tmp_path / "repo", "shop")
    head = workspace.head(root)
    pid = "independent"
    service(pid, "init", {"root": str(root)}, owner=True)
    spec = profile()
    registered = service(pid, "profile_add", {"profile": spec, "apply": True}, owner=True)
    task = dict(schema_version=1, task_key="math", idempotency_key="test-numeric-owner",
                goal="Clamp the integer to both bounds. Return False for reversed bounds.",
                kind="edit", write_paths=["calc.py"], read_paths=[], acceptance=["Preserve the result type"],
                test_profile=registered["test_profile"], depends_on=[], risk="low", max_output_tokens=300)
    ack = service(pid, "submit_task", task)
    tid = ack["task_ids"]["math"]

    async def verify():
        worker = asyncio.create_task(engine.serve())
        try:
            for i, status in enumerate(("FAIL", "PASS")):
                async with asyncio.timeout(100):
                    while True:
                        row = engine.store.result(pid, tid)
                        if row["status"] in ("review_pending", "blocked", "failed"):
                            break
                        await asyncio.sleep(0.1)
                proof = row["evidence"]
                assert row["status"] == "review_pending"
                assert proof["state"] == proof["checks"][-1]["status"] == status
                assert proof["checks"][0]["status"] == "PASS"
                assert proof["checks"][-1]["name"] == "isolated-python"
                assert str(spec["cases"]) not in json.dumps(proof)
                if i == 0:
                    with pytest.raises(HarnessError, match="passing"):
                        engine.store.review(pid, tid, dict(verdict="approve", base_commit=proof["base_commit"],
                                                         patch_sha256=proof["patch_sha256"]), source="owner")
                feedback = [{"file": "calc.py", "severity": "high", "evidence": "Result type mismatch",
                             "condition": "Use a Boolean for a reversed interval"}]
                decision = {"base_commit": proof["base_commit"], "patch_sha256": proof["patch_sha256"],
                            "verdict": "revise" if not i else "approve", "findings": feedback if not i else []}
                service(pid, "owner_review", {"task_id": tid, "decision": decision, "apply": True}, owner=True)
        finally:
            engine.stop()
            await worker

    asyncio.run(verify())
    assert len(seen) == 2 and all(b'"cases"' not in data and b'"expected"' not in data for data in seen)
    candidate = service(pid, "integrate", {"run_id": ack["run_id"], "apply": True}, owner=True)
    assert candidate["checks"][0]["passed"] and not candidate["merged"]
    assert workspace.head(root) == head and not (root / "calc.py").exists()
