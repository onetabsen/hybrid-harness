"""Explicit, linked revalidation and restart. An old approval is never copied."""

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from . import pipeline, reports, workspace
from .contracts import Obj, digest, validate
from .errors import HarnessError

if TYPE_CHECKING:
    from .dispatch import Dispatcher


def _check_quiet(con: sqlite3.Connection, run_id: str, rows: list[Obj]) -> None:
    if con.execute(
        """SELECT 1 FROM provider_costs WHERE run_id=? AND state IN ('sent','reserved','unknown') LIMIT 1""",
        (run_id,),
    ).fetchone():
        raise HarnessError("RECONCILE_FIRST", "Resolve open or uncertain charges before starting another run")
    for row in rows:
        task = con.execute(
            "SELECT status, current_attempt_id FROM tasks WHERE run_id=? AND task_id=?", (run_id, row["task_id"]),
        ).fetchone()
        if not task or tuple(task) != (row["status"], row["attempt_id"]):
            raise HarnessError("RUN_CHANGED", "Inspect the current run again")


def linked(engine: "Dispatcher", project: Obj, run: Obj, operation: str, args: Obj) -> Obj:
    """Refresh replays proposals only. Retry regenerates stopped branches, never accepted ones."""
    store = engine.store
    pid, source = project["project_id"], run["run_id"]
    base = workspace.head(Path(project["root"]))
    rows = [store.result(pid, t["task_id"]) for t in run["tasks"]]
    if operation == "refresh":
        if any(t["status"] not in {"accepted", "review_pending"} or not t["evidence"] for t in rows):
            raise HarnessError("NOT_READY", "Refresh requires a validated proposal for every task")
        provider = "replay"
    elif operation == "retry":
        if run["status"] not in {"failed", "cancelled", "blocked", "partial"}:
            raise HarnessError("NOT_STOPPED", "Retry requires a stopped run")
        provider = run["provider"]
        if provider == "replay":
            # Never turn a local replay into a new remote request.
            raise HarnessError("NEW_PLAN_REQUIRED", "Submit an updated plan for changed inputs")
    else:
        raise HarnessError("INVALID_ARGUMENT", "Unknown recovery operation")
    replacement = args.get("task")
    if replacement is not None:
        validate("task", replacement)
        reports.reject_sensitive(replacement)
        old = next((t for t in rows if t["task_key"] == replacement["task_key"]), None)
        if operation != "retry" or not old or old["status"] == "accepted":
            raise HarnessError("INVALID_RETRY", "Only stopped tasks can receive additional context")
        frozen = {key: value for key, value in old["task"].items() if key not in {"idempotency_key", "read_paths"}}
        if (any(replacement[k] != v for k, v in frozen.items())
                or not set(old["task"]["read_paths"]) <= set(replacement["read_paths"])):
            raise HarnessError("INVALID_RETRY", "Only extra read grants and a new request key are allowed")
    key = operation + "-" + digest([source, base, replacement])[:44]
    tasks, reuse, generate = [], [], []
    for row in rows:
        stage = operation == "refresh" or row["status"] == "accepted"
        if stage:
            reuse.append(row["task_key"])
        else:
            generate.append(row["task_key"])
        task = row["task"]
        if replacement is not None and row["task_key"] == replacement["task_key"]:
            task = replacement
        if not stage and provider == "live":
            # A new owner grant must cover this exact retry. Old consent cannot authorize a duplicate.
            task = {**task, "idempotency_key": digest([key, task["task_key"]])[:40]}
        tasks.append(task)
    batch = pipeline.validate_batch({"schema_version": 1, "idempotency_key": key, "tasks": tasks})
    engine.validate_profiles(pid, batch)
    with store.transaction() as con:
        _check_quiet(con, source, rows)
    view = {"operation": operation, "source_run_id": source, "base_commit": base, "provider": provider,
            "revalidate": reuse, "regenerate": generate, "approval_carried_over": False,
            "applied": args.get("apply") is True}
    if not view["applied"]:
        return {**view, "request_key": key,
                "generation_keys": {t["task_key"]: t["idempotency_key"] for t in tasks if t["task_key"] in generate}}
    if provider == "live" and (engine.live_project != pid or not engine.authorization):
        raise HarnessError("LIVE_DISABLED", "Explicit outbound consent is required for a live restart")

    def initialize(con, run_id):
        _check_quiet(con, source, rows)
        con.execute("INSERT INTO linked_runs VALUES(?,?,?)", (run_id, source, operation))
        for row in rows:
            con.execute("INSERT INTO linked_tasks VALUES(?,?,?,?,?)", (
                run_id, row["task_key"], row["task_id"], row["attempt_id"], int(row["task_key"] in reuse),
            ))
        store._event(con, pid, "run_linked", {"operation": operation, "source_run_id": source}, run_id=run_id)

    submitted = store.submit(pid, batch, base, provider=provider, workers=run["workers"], initialize=initialize)
    with store.transaction() as con:
        if not con.execute(
            "SELECT 1 FROM linked_runs WHERE run_id=? AND source_run_id=? AND operation=?",
            (submitted["run_id"], source, operation),
        ).fetchone():
            raise HarnessError("IDEMPOTENCY_CONFLICT", "The recovery key is already registered")
    return {**view, **submitted}


def proposal(engine: "Dispatcher", job: Obj, base: str, context: dict[str, str]) -> Obj | None:
    with engine.store.transaction() as con:
        origin = con.execute(
            """SELECT source_task_id, source_attempt_id FROM linked_tasks
               WHERE run_id=? AND task_key=? AND reuse=1""", (job["run_id"], job["task_key"]),
        ).fetchone()
    if not origin:
        if job["provider"] == "replay":
            raise HarnessError("NO_SOURCE", "Local replay has no saved source")
        return None
    if job["revision"]:
        raise HarnessError("NEW_PLAN_REQUIRED", "A replay cannot generate a different proposal")
    row = engine.store.result(job["project_id"], origin["source_task_id"], origin["source_attempt_id"])
    saved = row.get("response") or {}
    if row["task"] != job["task"] or saved.get("read_hashes") != pipeline.seal({}, base, context)["read_hashes"]:
        raise HarnessError("STALE_CONTENT", "A read dependency changed. Submit a new scoped proposal")
    prior = validate("result", saved["result"])
    return {"result": prior, "model": "local-replay", "usage": {}, "source_attempt_id": row["attempt_id"]}
