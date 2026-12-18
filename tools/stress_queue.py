"""Exercise the local dispatcher, validation, and Git worktrees with synthetic edits."""

import argparse
import asyncio
import hashlib
import json
import math
import platform
import socket
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from hybrid_harness import __version__, pipeline, workspace
from hybrid_harness.contracts import Obj
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.errors import HarnessError
from hybrid_harness.ipc import Server, request
from hybrid_harness.providers import MockProvider
from hybrid_harness.service import Service

LIMITS = (1, 5, 10, 20, 30)
BATCH_SIZE = 20
TERMINAL_ERRORS = {"blocked", "failed", "cancelled"}


class StressFailure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise StressFailure(message)


@contextmanager
def offline():
    def check(host):
        if host not in ("127.0.0.1", "::1", "localhost", b"127.0.0.1", b"::1", b"localhost", None):
            raise StressFailure("An external connection was attempted")

    def guarded_connect(connect):
        def guarded(sock, address):
            if isinstance(address, tuple):
                check(address[0])
            return connect(sock, address)
        return guarded

    resolve = socket.getaddrinfo

    def guarded_resolve(host, *args, **kwargs):
        check(host)
        return resolve(host, *args, **kwargs)

    with (
        patch.object(socket.socket, "connect", guarded_connect(socket.socket.connect)),
        patch.object(socket.socket, "connect_ex", guarded_connect(socket.socket.connect_ex)),
        patch.object(socket, "getaddrinfo", guarded_resolve),
    ):
        yield


def text_for(task_key):
    return f"Synthetic queue evidence for {task_key}.\n"


def path_for(task_key):
    return f"results/{task_key}.txt"


def batches(project, count):
    for offset in range(0, count, BATCH_SIZE):
        size = min(BATCH_SIZE, count - offset)
        keys = [f"{project}-task-{number:03d}" for number in range(offset, offset + size)]
        tasks = []
        for index, key in enumerate(keys):
            # A second-generation child uses an accepted intermediate workspace.
            dependencies = [keys[index - 1]] if index in {size - 2, size - 1} else []
            tasks.append({
                "schema_version": 1,
                "idempotency_key": f"{key}-v1",
                "task_key": key,
                "kind": "docs",
                "goal": f"Create synthetic evidence for task {key}.",
                "depends_on": dependencies,
                "read_paths": [path_for(parent) for parent in dependencies],
                "write_paths": [path_for(key)],
                "acceptance": ["Create a nonempty plain-text record for the synthetic task."],
                "test_profile": "static-text",
                "max_output_tokens": 72,
                "risk": "low",
            })
        yield {"schema_version": 1, "idempotency_key": f"{project}-batch-{offset // BATCH_SIZE:03d}", "tasks": tasks}


def inject_failure(task_key):
    return int(task_key.rsplit("-", 1)[1]) % 10 < 3


def generate(task, context, feedback, previous):
    key = task["task_key"]
    expected_context = {path_for(parent): text_for(parent) for parent in task["depends_on"]}
    require(context == expected_context, f"Unexpected dependency snapshot for {key}")
    if previous is not None:
        require(inject_failure(key) and bool(feedback), f"Unplanned revision for {key}")
        require(previous["changes"][0]["content"] == "", f"Revision did not receive the rejected proposal for {key}")
    text = "" if inject_failure(key) and previous is None else text_for(key)
    return {
        "schema_version": 1, "outcome": "proposed", "summary": "Synthetic stress proposal.",
        "changes": [{"operation": "create", "path": path_for(key), "content": text}],
        "assumptions": [], "risks": [],
    }


class ObservedMock(MockProvider):
    """Hold the first full wave inside the real provider call and measure all invocations."""

    def __init__(self, limit):
        super().__init__(generate)
        self.limit = limit
        self.ready = asyncio.Event()
        self.active = set()
        self.calls: Counter[str] = Counter()
        self.peak = 0
        self.durations = []

    async def generate(self, task, context, *, feedback="", previous=None, on_enter=None):
        key = task["task_key"]
        require(key not in self.active, f"Overlapping attempts for {key}")
        self.calls[key] += 1
        self.active.add(key)
        self.peak = max(self.peak, len(self.active))
        require(self.peak <= self.limit, "Mock exceeded its configured worker limit")
        if len(self.active) == self.limit:
            self.ready.set()
        start = time.perf_counter()

        async def hold_first_wave():
            if on_enter is not None:
                await on_enter()
            await asyncio.wait_for(self.ready.wait(), 120)

        try:
            return await super().generate(task, context, feedback=feedback, previous=previous, on_enter=hold_first_wave)
        finally:
            self.active.remove(key)
            self.durations.append(time.perf_counter() - start)


def percentiles(values):
    ordered = sorted(values)
    require(bool(ordered) and ordered[0] >= 0, "Invalid timing samples")
    return {f"p{int(p * 100)}": round(ordered[math.ceil(p * len(ordered)) - 1] * 1000, 3) for p in (0.50, 0.95)}


def submit(engine, project, base, count, limit):
    tasks, runs = {}, set()
    for payload in batches(project, count):
        first = engine.submit(project, payload, base, workers=limit)
        replay = engine.submit(project, payload, base, workers=limit)
        require(first["status"] == "queued" and not first["replayed"], "New batch was not queued")
        require(replay == (first | {"replayed": True}), "Idempotent submission changed run or task IDs")
        require(first["run_id"] not in runs, "Run ID reused for a different batch")
        runs.add(first["run_id"])
        for task in payload["tasks"]:
            key = task["task_key"]
            task_id = first["task_ids"][key]
            require(task_id not in tasks, "Task ID reused at submission")
            tasks[task_id] = task | {"run_id": first["run_id"]}
    require(len(tasks) == count, "Submission count differs from the workload")
    return tasks, runs


def review(engine, project, tasks, job, attempts, commits, patches):
    task_id, attempt_id = job["task_id"], job["attempt_id"]
    task = tasks[task_id]
    key = task["task_key"]
    row = engine.store.result(project, task_id, attempt_id)
    proof = row["evidence"]
    generation = job["generation"]
    expected_fail = inject_failure(key) and generation == 1
    require(1 <= generation <= (2 if inject_failure(key) else 1), f"Unexpected generation for {key}")
    require(row["status"] == "review_pending" and row["attempt_id"] == attempt_id, f"Review lost active attempt {key}")
    require(proof["state"] == ("FAIL" if expected_fail else "PASS"), f"Unexpected independent check result for {key}")
    require(all(proof["worktree"][field] for field in ("isolated", "detached", "removed")),
            f"Git worktree not isolated and removed for {key}")
    expected_hash = hashlib.sha256(("" if expected_fail else text_for(key)).encode()).hexdigest()
    require(proof["write_hashes"] == {path_for(key): expected_hash}, f"Unexpected Git file digest for {key}")
    require(hashlib.sha256(proof["diff"].encode()).hexdigest() == proof["patch_sha256"], f"Diff hash mismatch for {key}")
    require(attempt_id not in attempts and proof["commit"] not in commits and proof["patch_sha256"] not in patches,
            f"Duplicate attempt, Git commit or diff for {key}")
    require(row["response"]["model"] == "mock" and all(value == 0 for value in row["response"]["usage"].values()),
            f"Unexpected model or usage for {key}")
    if generation == 2:
        require(row["previous_attempt_id"] in attempts and attempts[row["previous_attempt_id"]] == (task_id, True),
                f"Invalid revision lineage for {key}")
    attempts[attempt_id] = (task_id, expected_fail)
    commits.add(proof["commit"])
    patches.add(proof["patch_sha256"])
    decision = pipeline.decision(task, proof)
    outcome = engine.store.review(project, task_id, decision, source="mock", idempotency_key=f":stress:{attempt_id}")
    expected = "revision_requested" if expected_fail else "accepted"
    require(outcome["status"] == expected and not outcome["replayed"], f"Unexpected review state for {key}")
    return None if expected_fail else task_id


def event_audit(engine, project, tasks, limit):
    cursor, queued, accepted = 0, {}, {}
    claims = defaultdict(list)
    while True:
        page = engine.store.events(project, cursor=cursor, limit=500)
        for event in page["events"]:
            require(event["project_id"] == project and event["cursor"] > cursor, "Invalid project event page")
            cursor = event["cursor"]
            task_id = event["task_id"]
            if event["type"] == "task_queued":
                require(task_id not in queued, "Task queued twice")
                queued[task_id] = event
            elif event["type"] == "attempt_claimed":
                claims[task_id].append(event)
            elif event["type"] == "review_recorded" and event["data"]["status"] == "accepted":
                require(task_id not in accepted, "Task accepted twice")
                accepted[task_id] = event
        require(page["next_cursor"] == cursor, "Event cursor skipped a page")
        if not page["has_more"]:
            require(page["done"], "Final event page does not mark the project finished")
            break

    require(set(tasks) == queued.keys() == accepted.keys() == claims.keys(), "Event ledger task population is incomplete")
    peak = max(event["data"]["global_active"] for entries in claims.values() for event in entries)
    require(peak == limit, f"Claim peak {peak} differs from worker limit {limit}")
    by_key = {task["task_key"]: task_id for task_id, task in tasks.items()}
    edges = 0
    for task_id, task in tasks.items():
        require(len(claims[task_id]) == 1 + inject_failure(task["task_key"]), "Unexpected number of attempt claims")
        for parent in task["depends_on"]:
            require(accepted[by_key[parent]]["cursor"] < claims[task_id][0]["cursor"],
                    f"Dependent task {task['task_key']} was claimed before its prerequisite review")
            edges += 1
    return {
        "claimed_worker_peak": peak, "verified_dependency_edges": edges,
        "submit_to_accept_ms": percentiles([accepted[key]["created_at"] - queued[key]["created_at"] for key in tasks]),
        "submit_to_first_claim_ms": percentiles([claims[key][0]["created_at"] - queued[key]["created_at"] for key in tasks]),
    }


async def phase(home, root, project, base, limit, count, timeout):
    queue: asyncio.Queue[Obj] = asyncio.Queue()

    def checkpoint(stage, job):
        if stage == "validated":
            queue.put_nowait(job)

    mock = ObservedMock(limit)
    git_limit = min(limit, 8)
    engine = Dispatcher(home, slots=limit, git_slots=git_limit, test_slots=git_limit, mock=mock, checkpoint=checkpoint)
    tasks, runs = submit(engine, project, base, count, limit)
    faults = sum(inject_failure(task["task_key"]) for task in tasks.values())
    accepted: set[str] = set()
    commits: set[str] = set()
    patches: set[str] = set()
    attempts: dict[str, tuple[str, bool]] = {}
    started = time.monotonic()
    runner = asyncio.create_task(engine.serve())
    try:
        async with asyncio.timeout(timeout):
            while len(accepted) < count:
                try:
                    job = await asyncio.wait_for(queue.get(), 2)
                except TimeoutError:
                    if runner.done():
                        await runner
                        raise StressFailure("Dispatcher exited before completing its queue") from None
                    status = engine.store.status(project)
                    rejected = {key: value for key, value in status["counts"].items() if key in TERMINAL_ERRORS}
                    if rejected:
                        reasons = Counter((task["status"], task["reason"]) for task in status["tasks"]
                                          if task["status"] in TERMINAL_ERRORS)
                        raise StressFailure(f"Unexpected terminal state at limit {limit}: {dict(reasons)}") from None
                    continue
                accepted_id = review(engine, project, tasks, job, attempts, commits, patches)
                if accepted_id is not None:
                    require(accepted_id not in accepted, "A task was accepted twice")
                    accepted.add(accepted_id)
    finally:
        engine.stop()
        await asyncio.wait_for(runner, 90)

    elapsed = time.monotonic() - started
    status = engine.store.status(project)
    require(status["counts"] == {"accepted": count} and status["active"] == 0, "Queue did not drain successfully")
    require(len(attempts) == count + faults and sum(value[1] for value in attempts.values()) == faults,
            "Observed first-attempt failures or revisions do not match the injected workload")
    require(not mock.active and all(mock.calls[task["task_key"]] == 1 + inject_failure(task["task_key"])
                                   for task in tasks.values()), "Unexpected mock call count")
    metrics = engine.metrics(project)
    require(metrics["mock_peak"] == mock.peak == limit, f"Unverified concurrent provider peak at limit {limit}")
    require(metrics["mock_calls"] == metrics["mock_successful"] == count + faults and metrics["mock_active"] == 0,
            "Mock call ledger is inconsistent")
    require(metrics["http_calls"] == metrics["http_peak"] == metrics["http_active"] == 0, "External HTTP was recorded")
    with engine.store.transaction() as con:
        cost = engine.ledger.get_cost(con, project_id=project)
    require(cost["attempts"] == [] and cost["totals_by_currency"] == {}, "Mock incurred external charges")
    require(workspace.head(root) == base and not (root / "results").exists(), "Original Git checkout changed")
    report = {
        "project": project, "worker_limit": limit, "git_limit": git_limit, "test_limit": git_limit,
        "tasks": count, "accepted": len(accepted), "unexpected_errors": 0,
        "run_ids_unique": len(runs), "idempotency_replays_verified": len(runs),
        "attempt_ids_unique": len(attempts), "isolated_git_commits": len(commits), "verified_diff_hashes": len(patches),
        "first_attempt_failures": faults, "successful_revisions": len(attempts) - count,
        "sampled_mock_peak": mock.peak, "recorded_mock_peak": metrics["mock_peak"],
        "mock_calls": metrics["mock_calls"], "http_calls": metrics["http_calls"],
        "mock_attempt_ms": percentiles(mock.durations), "elapsed_seconds": round(elapsed, 3),
        "tasks_per_second": round(count / elapsed, 3), "source_checkout_unchanged": True,
        **event_audit(engine, project, tasks, limit),
    }
    first_task = next(iter(tasks))
    first_attempt = next(attempt for attempt, (task, failed) in attempts.items() if task == first_task and not failed)
    return report, {"run_id": tasks[first_task]["run_id"], "task_id": first_task, "attempt_id": first_attempt}, {
        "runs": runs, "tasks": set(tasks), "attempts": set(attempts), "commits": commits, "diffs": patches,
        "paths": {path_for(task["task_key"]) for task in tasks.values()},
    }


def cross_project(home, service, examples):
    denials: Counter[str] = Counter()
    with Server(home, service) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for project, own in examples.items():
                case = request(home, project, "get_result", {"task_id": own["task_id"]})
                require(case["project_id"] == project and case["status"] == "accepted", "Own task unavailable over IPC")
                for foreign, sample in examples.items():
                    if project == foreign:
                        continue
                    for method, params in (
                        ("get_result", {"task_id": sample["task_id"]}),
                        ("get_result", {"task_id": own["task_id"], "attempt_id": sample["attempt_id"]}),
                        ("get_diff", {"task_id": sample["task_id"]}),
                        ("get_events", {"run_id": sample["run_id"]}),
                        ("cancel_task", {"task_id": sample["task_id"], "reason": "Cross-project isolation probe"}),
                    ):
                        try:
                            request(home, project, method, params)
                        except HarnessError as exc:
                            require(exc.code == "NOT_FOUND", f"Unexpected cross-project response for {method}: {exc.code}")
                            denials[method] += 1
                        else:
                            raise StressFailure(f"Cross-project {method} unexpectedly succeeded")
        finally:
            server.stop()
            thread.join(10)
    require(not thread.is_alive(), "IPC listener did not stop")
    return {"ordered_project_pairs": len(examples) * (len(examples) - 1), "denied_operations": dict(denials),
            "own_project_reads": len(examples)}


def publish(output, data):
    if output is None:
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as pending:
        temporary = Path(pending.name)
        pending.write(json.dumps(data, indent=2, ensure_ascii=True) + "\n")
    try:
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write an atomic progress and results JSON document")
    parser.add_argument("--tasks-per-project", type=int, default=200)
    parser.add_argument("--limits", type=int, nargs="+", default=LIMITS)
    parser.add_argument("--stage-timeout", type=float, default=600, help="seconds per worker limit")
    args = parser.parse_args()
    limits = tuple(args.limits)
    if (len(set(limits)) != len(limits) or any(limit not in LIMITS for limit in limits)
            or args.tasks_per_project < max(limits) + 2 or args.tasks_per_project % 10 or args.stage_timeout <= 0):
        parser.error("use unique supported limits and enough tasks, in multiples of ten, to reach each worker limit")

    begin = time.monotonic()
    report = {
        "status": "RUNNING", "started_utc": datetime.now(UTC).isoformat(),
        "harness_version": __version__, "os": platform.system(), "python": platform.python_version(),
        "target_tasks": len(limits) * args.tasks_per_project, "target_projects": len(limits),
        "target_worker_limits": limits, "planned_first_attempt_failure_percent": 30,
        "safety": "Isolated temporary Git repositories, static-text checks, mock executor, loopback-only sockets.",
        "timing_method": "Nearest-rank milliseconds. Task timing from durable events, mock from monotonic call duration.",
        "stages": [],
    }
    try:
        with offline(), tempfile.TemporaryDirectory(prefix="hhq-") as temporary:
            directory = Path(temporary).resolve()
            home = directory / "dispatcher"
            report["git"] = subprocess.run(["git", "--version"], capture_output=True, check=True, text=True, timeout=10).stdout.strip()
            registry = Service(Dispatcher(home, slots=1))
            examples = {}
            unique: dict[str, set[str]] = defaultdict(set)
            for number, limit in enumerate(limits, 1):
                project = f"stress-p{number:02d}"
                root = directory / f"Git project {number:02d}"
                base = registry(project, "demo_init", {"root": str(root), "scenario": "load"}, owner=True)["base_commit"]
                print(f"Starting project {project}, worker limit {limit}, tasks {args.tasks_per_project}", flush=True)
                result, examples[project], identifiers = asyncio.run(
                    phase(home, root, project, base, limit, args.tasks_per_project, args.stage_timeout),
                )
                for name, values in identifiers.items():
                    require(unique[name].isdisjoint(values), f"Reused {name} across projects")
                    unique[name].update(values)
                report["stages"].append(result)
                publish(args.output, report)
                print(json.dumps(result, sort_keys=True), flush=True)
            report["cross_project_ipc"] = cross_project(home, registry, examples)
            report["global_unique"] = {key: len(value) for key, value in sorted(unique.items())}
            for key in ("tasks", "accepted", "first_attempt_failures", "successful_revisions", "mock_calls", "http_calls",
                        "unexpected_errors", "verified_dependency_edges", "idempotency_replays_verified"):
                report[key] = sum(stage[key] for stage in report["stages"])
            report["status"] = "PASS"
    except Exception as exc:
        report["status"] = "FAIL"
        report["failure"] = str(exc) if isinstance(exc, StressFailure) else type(exc).__name__
        raise
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - begin, 3)
        report["finished_utc"] = datetime.now(UTC).isoformat()
        publish(args.output, report)
    print(json.dumps(report, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
