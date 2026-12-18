"""Repeat real dispatcher process crashes against synthetic local projects.

Run with the installed development interpreter:
    python -I -B -X utf8 tests/faults/stress_restart.py --output dist/evidence/stress/restarts.json
"""

import argparse
import asyncio
import hashlib
import json
import os
import platform
import runpy
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

import hybrid_harness
from hybrid_harness import demo, workspace
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.files import atomic_write
from hybrid_harness.service import Service

HERE = Path(__file__).resolve()
MOCK_CASE = HERE.with_name("test_dispatcher_restart.py")
HTTP_CASE = HERE.with_name("test_http_accounting.py")
FAULT_CHILD = HERE.parents[1] / "fixtures" / "dispatcher_fault_child.py"
MOCK = runpy.run_path(str(MOCK_CASE), run_name="stress_mock_case")
HTTP = runpy.run_path(str(HTTP_CASE), run_name="stress_http_case")
FIXTURE = runpy.run_path(str(FAULT_CHILD), run_name="stress_fault_child")
LOOPBACK = contextmanager(HTTP["loopback"].__wrapped__)
EXIT_AT_CHECKPOINT = MOCK["EXIT_AT_CHECKPOINT"]
OUTPUT = HTTP["OUTPUT"]
AMOUNT = HTTP["AMOUNT"]
MATRIX = [
    ("mock", "claimed"), ("mock", "saved"), ("mock", "materialized"), ("mock", "validated"),
    ("loopback", "sent"), ("loopback", "request_received"), ("loopback", "response_headers"),
    ("loopback", "saved"), ("loopback", "materialized"), ("loopback", "validated"),
]
UNCERTAIN = {"sent", "request_received", "response_headers"}


class ProofError(Exception):
    """A stable assertion label that is safe to include in the public evidence."""


def require(condition, label):
    if not condition:
        raise ProofError(label)


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def source_hashes():
    package = Path(hybrid_harness.__file__).parent
    sources = {
        "runner": HERE, "mock_test": MOCK_CASE, "http_test": HTTP_CASE, "fault_child": FAULT_CHILD,
        "dispatcher": package / "dispatch.py", "store": package / "orchestration" / "store.py",
        "service": package / "service.py", "ledger": package / "billing" / "ledger.py",
        "provider": package / "providers" / "deepseek.py",
    }
    return {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in sources.items()}


async def http_child(home, root, origin, run_id, boundary, expected):
    dispatcher, _, _ = HTTP["build"](home, root, origin, read_timeout=20)

    def interrupt(stage, job=None):
        if stage != boundary:
            return
        marker = {"stage": stage, "run_id": run_id if job is None else job["run_id"]}
        if job is not None:
            marker["attempt_id"] = job["attempt_id"]
        FIXTURE["durable_record"](home.parent / "checkpoint.jsonl", marker)
        os._exit(EXIT_AT_CHECKPOINT)

    dispatcher._checkpoint = interrupt
    if boundary == "response_headers":
        provider = dispatcher._live
        check_status = provider._check_status

        def finish_headers(response):
            check_status(response)
            interrupt("response_headers")

        provider._check_status = finish_headers
    serving = asyncio.create_task(dispatcher.serve())
    deadline = time.monotonic() + 40
    try:
        while time.monotonic() < deadline:
            row = dispatcher.store.status(HTTP["PROJECT"], run_id)
            if serving.done():
                await serving
                raise ProofError("dispatcher_stopped_early")
            if row["status"] in {"review_pending", "blocked", "accepted", "failed"}:
                require(not boundary and row["status"] == expected, "recovery_terminal_state")
                print(json.dumps({"status": row["status"]}), flush=True)
                return
            await asyncio.sleep(.05)
        raise ProofError("child_deadline")
    finally:
        dispatcher.stop()
        await serving


def http_process(home, root, origin, run_id, *, boundary="", expected="review_pending", receiver=None):
    env = {name: os.environ[name] for name in (
        "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR",
    ) if name in os.environ}
    command = [sys.executable, "-I", "-B", "-X", "utf8", str(HERE), "_http_child",
               str(home), str(root), origin, run_id, boundary, expected]
    with subprocess.Popen(
        command, cwd=home.parent, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
    ) as process:
        try:
            if receiver is not None:
                require(receiver.entered.wait(35), "request_never_reached_loopback")
                require(process.poll() is None, "dispatcher_exited_before_kill")
                process.kill()
            body, stderr = process.communicate(timeout=50)
            return process.returncode, body, stderr
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=8)


def initialize(base_dir, mode):
    home = base_dir / "state"
    root = demo.create_repo(base_dir / "Synthetic repo", "load")
    base = workspace.head(root)
    project = MOCK["PROJECT"] if mode == "mock" else HTTP["PROJECT"]
    key = "qa-abrupt-exit" if mode == "mock" else "http-accounting-batch"
    engine = Dispatcher(home)
    engine.store.register(project, str(root), "load")
    batch = demo.plan("load", key)
    batch["tasks"] = batch["tasks"][:1]
    submitted = engine.store.submit(project, batch, base, provider="mock" if mode == "mock" else "live", workers=1)
    return home, root, base, project, engine, submitted["run_id"], submitted["task_ids"]["slot-01"]


def prepare_candidate(service, project, run, task_id, base, proof):
    patch = proof["patch_sha256"]
    decision = {"base_commit": base, "patch_sha256": patch, "verdict": "approve", "findings": []}
    args = {"task_id": task_id, "decision": decision, "apply": True, "idempotency_key": "stress-review"}
    first = service(project, "owner_review", args, owner=True)
    require(first["status"] == "accepted", "owner_did_not_accept")
    second = service(project, "owner_review", args, owner=True)
    require(second == {**first, "replayed": True}, "owner_review_duplicated")

    options = {"run_id": run, "apply": True}
    candidate = service(project, "integrate", options, owner=True)
    require(candidate["patch_sha256"] == patch and not candidate["replayed"], "candidate_does_not_match")
    artifact = Path(candidate["path"])
    diff = artifact.read_bytes()
    require(hashlib.sha256(diff).hexdigest() == patch and diff.count(b"diff --git ") == 1, "invalid_patch")
    require(diff.count(b'+{"slot":1}') == 1 and not candidate["merged"], "patch_applied_twice")
    manifest = Path(candidate["manifest"])
    manifest_body = manifest.read_bytes()
    replay = service(project, "integrate", options, owner=True)
    require(replay == {**candidate, "replayed": True}, "candidate_duplicated")
    require(artifact.read_bytes() == diff and manifest.read_bytes() == manifest_body, "candidate_was_rewritten")


def verify_funds(service, project, run, mode, uncertain):
    charges = service(project, "get_cost", {"run_id": run}, owner=True)
    costs = charges["attempts"]
    money = charges["totals_by_currency"]
    if mode == "mock":
        require(not costs and not money, "mock_entered_billing")
        return {"ledger_state": "none", "invoiced_requests": 0, "reserved_micros": 0,
                "held_micros": 0, "settled_micros": 0}
    require(len(costs) == 1 and set(money) == {"CNY"}, "duplicate_billing_entry")
    cost, = costs
    cny = money["CNY"]
    require(cny["requests"] == 1 and cny["reserved_micros"] == 0, "stale_reservation_or_multiple_sends")
    if uncertain:
        require(cost["state"] == "unknown" and cny["unresolved_micros"] == cost["reserve_micros"] > 0,
                "unknown_send_not_held")
        require(cny["settled_micros"] == 0 and cny["accepted_attempts"] == 0, "unknown_send_charged")
    else:
        require(cost["state"] == "settled" and cny["unresolved_micros"] == 0, "unexpected_unresolved_billing")
        require(cny["settled_micros"] == cny["accepted_micros"] == AMOUNT and cny["accepted_attempts"] == 1,
                "settlement_or_acceptance_duplicated")
    return {"ledger_state": cost["state"], "invoiced_requests": cny["requests"], "reserved_micros": 0,
            "held_micros": cny["unresolved_micros"], "settled_micros": cny["settled_micros"]}


def verify_transition(engine, home, root, base, project, run, task_id, mode, stage):
    expected_before = (
        "running" if stage in UNCERTAIN | {"claimed"}
        else "review_pending" if stage == "validated" else "validating"
    )
    before = engine.store.result(project, task_id)
    require(before["status"] == expected_before, "wrong_pre_crash_state")
    require((before["response"] is not None) == (expected_before != "running"), "wrong_response_checkpoint")
    require((before["evidence"] is not None) == (stage == "validated"), "wrong_evidence_checkpoint")
    require(not (root / OUTPUT).exists(), "original_checkout_written")
    if stage != "request_received":
        markers = (home.parent / "checkpoint.jsonl").read_text(encoding="utf-8").splitlines()
        require(len(markers) == 1, "not_one_observed_checkpoint")
        marker = json.loads(markers[0])
        require(marker["stage"] == stage and marker["run_id"] == run, "wrong_child_checkpoint")
        require(marker.get("attempt_id", before["attempt_id"]) == before["attempt_id"], "wrong_crashed_attempt")
    require(workspace.head(root) == base, "base_modified_during_crash")
    return before


def exercise(case_number, repetition, mode, stage):
    started = time.monotonic()
    uncertain = stage in UNCERTAIN
    expected = "blocked" if uncertain else "review_pending"
    method = "process_kill" if stage == "request_received" else "os_exit"
    with tempfile.TemporaryDirectory(prefix="hh-stress-") as directory:
        home, root, base, project, engine, run, task_id = initialize(Path(directory), mode)
        listener = LOOPBACK() if mode == "loopback" else nullcontext((None, None))
        with listener as (origin, receiver):
            if mode == "mock":
                crash = MOCK["child"](home, run, boundary=stage)
                code, stderr = crash.returncode, crash.stderr
            else:
                if method != "process_kill":
                    receiver.release.set()
                code, _, stderr = http_process(home, root, origin, run, boundary=stage,
                                               receiver=receiver if method == "process_kill" else None)
            require(not stderr, "child_stderr")
            require(code != 0 if method == "process_kill" else code == EXIT_AT_CHECKPOINT, "expected_abrupt_exit")
            before = verify_transition(engine, home, root, base, project, run, task_id, mode, stage)
            calls_before_restart = len(receiver.requests) if receiver else 0
            require(calls_before_restart == int(mode == "loopback" and stage != "sent"), "wrong_http_checkpoint")
            if mode == "mock":
                restart = MOCK["child"](home, run, expect=expected)
                restart_code, body, restart_error = restart.returncode, restart.stdout, restart.stderr
                observed_calls = 0
            else:
                receiver.release.set()
                restart_code, body, restart_error = http_process(home, root, origin, run, expected=expected)
                observed_calls = len(receiver.requests)
                HTTP["check_requests"](receiver, observed_calls)
            require(restart_code == 0 and not restart_error, "recovery_process_exit")
            require(json.loads(body)["status"] == expected, "recovery_process_status")
            require(observed_calls == calls_before_restart, "http_duplicate_after_restart")
            proof = engine.store.result(project, task_id)
            metrics = engine.metrics(project, run)
            require(metrics["http_active"] == metrics["mock_active"] == metrics["validations_active"] == 0,
                    "work_leaked_after_recovery")
            service = Service(engine)
            if uncertain:
                require(proof["reason"] == "usage_unknown" and proof["attempt_id"] == before["attempt_id"],
                        "uncertain_attempt_changed")
                require(proof["response"] is None and proof["evidence"] is None, "unknown_response_applied")
                resumed = service(project, "resume", {"run_id": run}, owner=True)
                require(not resumed["resumed"], "blind_retry_allowed")
                repeat_code, repeat_body, repeat_error = http_process(home, root, origin, run, expected=expected)
                require(repeat_code == 0 and not repeat_error, "second_recovery_process_exit")
                require(json.loads(repeat_body)["status"] == expected, "unknown_send_reopened_on_restart")
                require(len(receiver.requests) == observed_calls, "blind_retry_sent_on_second_restart")
                require(engine.store.result(project, task_id) == proof, "uncertain_attempt_changed_on_restart")
            else:
                require(proof["evidence"]["state"] == "PASS", "recovered_evidence_failed")
                if stage != "claimed":
                    require(proof["response"] == before["response"], "saved_response_regenerated")
                if stage == "validated":
                    require(proof["evidence"] == before["evidence"], "validated_evidence_changed")
                prepare_candidate(service, project, run, task_id, base, proof)
            require(proof["attempt_count"] == (2 if stage == "claimed" else 1), "unexpected_attempt_count")
            events = engine.store.events(project, run, limit=500)["events"]
            kinds = Counter(event["type"] for event in events)
            accepts = sum(event["data"].get("status") == "accepted" and event["type"] == "review_recorded"
                          for event in events)
            require(kinds["response_saved"] == kinds["candidate_prepared"] == accepts == int(not uncertain),
                    "durable_events_duplicated_or_missing")
            require(metrics["mock_calls"] == int(mode == "mock"), "mock_duplicate_or_missing")
            funds = verify_funds(service, project, run, mode, uncertain)
            require(workspace.head(root) == base and not (root / OUTPUT).exists(), "original_checkout_modified")
    return {"id": case_number, "round": repetition, "mode": mode, "boundary": stage, "interruption": method,
            "status": "PASS", "elapsed_ms": round((time.monotonic() - started) * 1000),
            "crash_exit_code": code, "restart_exit_code": restart_code, "restart_processes": 2 if uncertain else 1,
            "pre_crash_state": before["status"],
            "after_restart": expected, "after_verification": "blocked" if uncertain else "accepted",
            "attempts": proof["attempt_count"], "mock_calls": metrics["mock_calls"], "loopback_posts": observed_calls,
            "responses_saved": kinds["response_saved"], "candidates": kinds["candidate_prepared"],
            "reviews_accepted": accepts, **funds}


def run(rounds, workers, output):
    started, start_clock = now(), time.monotonic()
    hashes = source_hashes()
    scenarios = [(repeat, mode, stage) for repeat in range(1, rounds + 1) for mode, stage in MATRIX]
    results = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(exercise, number, repeat, mode, stage): (number, repeat, mode, stage)
                   for number, (repeat, mode, stage) in enumerate(scenarios, 1)}
        for future in as_completed(futures):
            number, repeat, mode, stage = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                reason = str(exc) if isinstance(exc, ProofError) else type(exc).__name__
                result = {"id": number, "round": repeat, "mode": mode, "boundary": stage,
                          "status": "FAIL", "reason": reason}
            results.append(result)
            print(f"{result['status']} {number:02d}/{len(scenarios)} {mode}/{stage}"
                  + (f" {result['reason']}" if "reason" in result else ""), flush=True)
    unchanged = hashes == source_hashes()
    results.sort(key=lambda result: result["id"])
    passed = [item for item in results if item["status"] == "PASS"]
    totals = {name: sum(item[name] for item in passed) for name in (
        "mock_calls", "loopback_posts", "invoiced_requests", "responses_saved", "candidates", "reviews_accepted",
        "reserved_micros", "held_micros", "settled_micros", "restart_processes",
    )}
    totals.update({"attempted": len(results), "passed": len(passed), "failed": len(results) - len(passed),
                   "blocked_unknown": sum(item["ledger_state"] == "unknown" for item in passed)})
    evidence = {"schema_version": 1, "status": "PASS" if unchanged and len(passed) == len(results) else "FAIL",
                "started_utc": started, "finished_utc": now(),
                "elapsed_ms": round((time.monotonic() - start_clock) * 1000), "rounds": rounds,
                "platform": platform.system(), "python": platform.python_version(),
                "package_version": hybrid_harness.__version__, "source_unchanged": unchanged,
                "source_sha256": hashes, "transport": "literal_ipv4_loopback_only", "synthetic_currency": "CNY",
                "totals": totals, "cases": results}
    if output:
        atomic_write(output.absolute(), json.dumps(evidence, separators=(",", ":"), sort_keys=True) + "\n")
    print(json.dumps({key: evidence[key] for key in ("status", "elapsed_ms", "totals")}), flush=True)
    return 0 if evidence["status"] == "PASS" else 1


def main():
    sys.addaudithook(FIXTURE["local_socket_only"])
    if sys.argv[1:2] == ["_http_child"]:
        home, root, origin, run_id, boundary, expected = sys.argv[2:]
        asyncio.run(http_child(Path(home), Path(root), origin, run_id, boundary, expected))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=5, choices=range(1, 21), metavar="N")
    parser.add_argument("--workers", type=int, default=2, choices=range(1, 5), metavar="N")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    return run(args.rounds, args.workers, args.output)


if __name__ == "__main__":
    raise SystemExit(main())
