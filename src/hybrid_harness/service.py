"""Business operations shared by authenticated IPC, the CLI and the MCP adapter."""

import threading
import time
from pathlib import Path
from typing import Any

from . import __version__, demo, pipeline, recovery, reports, workspace
from .contracts import TOOLS, Obj, digest, encode, identifier, validate
from .dispatch import Dispatcher
from .errors import HarnessError
from .files import atomic_write, project_dir
from .integration import Integrator, fresh
from .validation import profiles


class Service:
    def __init__(self, engine: Dispatcher):
        self.engine = engine
        self.store = engine.store
        self.integrator = Integrator(engine)
        self._registration = threading.Lock()
        self._monitors: dict[tuple[str, str | None], Path] = {}
        self._monitor_lock = threading.Lock()
        self.shutdown: Any = None
        with self.store.transaction() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS monitor_views(
                project_id TEXT NOT NULL REFERENCES projects, run_id TEXT NOT NULL,
                PRIMARY KEY(project_id, run_id)
            )""")
            for pid, run in con.execute("SELECT project_id, run_id FROM monitor_views"):
                self._monitors[pid, run or None] = self._monitor_path(pid, run or None)

    def _monitor_path(self, pid: str, rid: str | None) -> Path:
        folder = identifier(rid) if rid else "current"
        return project_dir(self.engine.home, identifier(pid)) / folder / "MONITOR.html"

    def _init(self, pid: str, args: Obj, synthetic: bool) -> Obj:
        from .ipc import register_project

        with self._registration:
            root = Path(args["root"]).absolute()
            if root.is_symlink() or root.is_junction() or root.resolve() != root:
                raise HarnessError("UNSAFE_ROOT", "Select the canonical project root")
            if root.is_relative_to(self.engine.home) or self.engine.home.is_relative_to(root):
                raise HarnessError("UNSAFE_ROOT", "Project and dispatcher data must be separate")
            kind = demo.scenario(pid, args.get("scenario")) if synthetic else ""
            for project in self.store.projects():
                other = Path(project["root"])
                if pid == project["project_id"] and root == other and not synthetic:
                    register_project(self.engine.home, pid)
                    return {**project, "replayed": True, "base_commit": workspace.head(root)}
                if (pid.casefold() == project["project_id"].casefold()
                        or root.is_relative_to(other) or other.is_relative_to(root)):
                    raise HarnessError("PROJECT_CONFLICT", "Use a different project ID and a non-overlapping root")
            if synthetic:
                root = demo.create_repo(root, kind)
            base = workspace.head(root)
            record = self.store.register(pid, str(root), kind)
            register_project(self.engine.home, pid)
            return {**record, "base_commit": base, "replayed": False}

    def status(self, pid: str, run_id: str | None = None, state: str | None = None) -> Obj:
        result = self.store.status(pid, run_id)
        result.pop("project", None)
        if self.engine.live_project == pid:
            with self.store.transaction() as con:
                paused = self.engine.cooldown(con) > 0
            if paused:
                for task in result["tasks"]:
                    if task["provider"] == "live" and task["waiting_reason"] == "worker_slot":
                        task["waiting_reason"] = "provider_cooldown"
        runs = result["runs"]
        default = {"workers": self.engine.slots, "provider": "live" if self.engine.live_project == pid else "mock"}
        latest = runs[-1] if runs else default
        if state is not None:
            result["tasks"] = [t for t in result["tasks"] if t["status"] == state]
            result["active_attempts"] = [t for t in result["active_attempts"] if t["status"] == state]
            result["active"] = len(result["active_attempts"])
        if run_id is not None:
            with self.store.transaction() as con:
                link = con.execute("SELECT source_run_id,operation FROM linked_runs WHERE run_id=?",
                                   (run_id,)).fetchone()
            if link:
                result.update(dict(link))
            proof = self.engine.metadata(run_id)
            if proof.get("scenario") == "load":
                result["barrier"] = {"target": proof["target"], "reached_ns": proof["reached_ns"]}
        result.update(
            **self.engine.metrics(pid, run_id), workers=latest["workers"], provider=latest["provider"],
            git_limit=self.engine.git_slots, test_limit=self.engine.test_slots,
            worker_limit=self.engine.slots,
            planned=len(result["tasks"]), started=sum(bool(t["generation"]) for t in result["tasks"]),
            revisions=sum(t["revision"] for t in result["tasks"]), codex_cost="unknown",
            codex_concurrency="unknown", online=True,
        )
        return result

    def cost(self, pid: str, run_id: str | None = None, task_id: str | None = None, day: str | None = None,
             *, owner: bool = False) -> Obj:
        if run_id:
            self.store.run(pid, run_id)
        if task_id:
            row = self.store.result(pid, task_id)
            if run_id and row["run_id"] != run_id:
                raise HarnessError("NOT_FOUND", "Task not found in this run")
        with self.store.transaction() as con:
            data = self.engine.ledger.get_cost(con, project_id=pid, run_id=run_id, task_id=task_id, day=day)
            shared = con.execute(
                "SELECT 1 FROM provider_costs WHERE project_id<>? AND state<>'released' LIMIT 1", (pid,),
            ).fetchone()
        if not owner and (self.engine.live_project != pid or shared):
            for key in ("daily_limit_micros", "available_micros", "threshold_percent", "budget_currency"):
                data[key] = None
        for attempt in data["attempts"]:
            attempt.pop("tariff_source", None)
        return {"project_id": pid, "run_id": run_id, "task_id": task_id, "codex_cost": "unknown", **data}

    def _read(self, pid: str, op: str, args: Obj) -> Obj:
        row = self.store.result(pid, args["task_id"], args.get("attempt_id"))
        proof = row.get("evidence") or {}
        if op == "get_diff":
            if "diff" not in proof:
                raise HarnessError("NOT_READY", "No local diff is available yet")
            body = reports.safe_text(proof["diff"])
            if body != proof["diff"]:
                raise HarnessError("SENSITIVE_ARTIFACT", "Review sensitive content locally")
            return {"task_id": row["task_id"], "attempt_id": row["attempt_id"], "base_commit": row["base_commit"],
                    "patch_sha256": row["patch_sha256"],
                    **reports.chunk(body, args.get("offset", 0), args.get("limit", 16384))}
        compact = reports.concise(row)
        compact["cost"] = self.cost(pid, task_id=row["task_id"])["totals_by_currency"]
        if "offset" in args or "limit" in args:
            return reports.chunk(encode(compact).decode(), args.get("offset", 0), args.get("limit", 16384))
        return compact

    def attempts(self, pid: str, status: Obj) -> list[Obj]:
        return [reports.concise(row) for task in status["tasks"]
                for row in self.store.attempts(pid, task["task_id"])]

    def _monitor(self, pid: str, run_id: str | None, path: Path, *, online: bool = True) -> None:
        from .monitor import render

        status = self.status(pid, run_id)
        status["online"] = online
        status["attempts"] = self.attempts(pid, status)
        previous = max(0, status["latest_cursor"] - 400)
        events = self.store.events(pid, run_id, previous, 400)["events"]
        atomic_write(path, render(status, events, self.cost(pid, run_id)))

    def refresh_monitors(self, *, online: bool = True) -> None:
        with self._monitor_lock:
            for (pid, rid), path in list(self._monitors.items()):
                try:
                    self._monitor(pid, rid, path, online=online)
                except (HarnessError, OSError):
                    continue

    def _mark_accepted(self, con, attempt_id: str) -> None:
        # A recovered validation lease has its own generation, but the provider
        # charge remains associated with the attempt which produced the bytes.
        original = con.execute(
            """WITH RECURSIVE lineage(id) AS (
                   SELECT ?
                   UNION SELECT a.resumed_from_attempt_id FROM attempts a
                   JOIN lineage ON a.attempt_id=lineage.id WHERE a.resumed_from_attempt_id IS NOT NULL
               ) SELECT c.attempt_id FROM provider_costs c JOIN lineage ON c.attempt_id=lineage.id""",
            (attempt_id,),
        ).fetchone()
        if original:
            self.engine.ledger.mark_accepted(con, original[0])

    def _feedback(self, project: Obj, op: str, data: Obj) -> Obj:
        pid = project["project_id"]
        task_id = data["task_id"]
        row = self.store.result(pid, task_id)
        if op == "request_revision":
            decision = {key: data[key] for key in ("base_commit", "patch_sha256", "findings")}
            decision["verdict"] = "revise"
        else:
            decision = data["decision"]
        validate("review", decision)
        reports.reject_sensitive(decision)
        if "idempotency_key" in data:
            identifier(data["idempotency_key"])
        if decision["verdict"] == "approve":
            fresh(Path(project["root"]), self.store.run(pid, row["run_id"])["base_commit"])
        if op == "owner_review" and data.get("apply") is not True:
            raise HarnessError("APPLY_REQUIRED", "Owner review needs explicit confirmation")
        return self.store.review(
            pid, task_id, decision, source="owner" if op == "owner_review" else "advisory",
            idempotency_key=data.get("idempotency_key"), accepted=self._mark_accepted,
        )

    def _agent(self, project: Obj, op: str, args: Obj, *, owner: bool = False) -> Obj:
        pid = project["project_id"]
        validate(op, args)
        if op == "capabilities":
            live = self.engine.live_project == pid
            return {"protocol_version": 1, "version": __version__, "project_id": pid, "healthy": True,
                    "tools": list(TOOLS), "mode": "live" if live else "mock", "live": live,
                    "limits": {"workers": self.engine.slots, "git": self.engine.git_slots,
                               "tests": self.engine.test_slots, "revisions": 2, "batch": 30},
                    "outbound_policy": "explicit approved input digests only" if live else "disabled"}
        if op in ("submit_task", "submit_batch"):
            reports.reject_sensitive(args)
            provider = "live" if self.engine.live_project == pid else "mock"
            # Honor the advertised dispatcher limit. Path locks, dependency checks,
            # provider capacity and budget reservations still apply independently.
            return self.engine.submit(pid, args, workspace.head(Path(project["root"])),
                                      provider=provider, workers=self.engine.slots)
        if op in ("get_status", "list_workers"):
            status = self.status(pid, args.get("run_id"), args.get("state"))
            if op == "list_workers":
                return reports.page({"run_id": args.get("run_id"), "workers": status["active_attempts"],
                                     "active": status["active"], "peak": status["peak"],
                                     "http_active": status["http_active"], "mock_active": status["mock_active"]},
                                    "workers", args)
            reports.page(status, "tasks", args)
            visible = {t["run_id"] for t in status["tasks"]}
            status["runs"] = [r for r in status["runs"] if r["run_id"] in visible or r["run_id"] == args.get("run_id")]
            return status
        if op == "get_events":
            until = time.monotonic() + args.get("timeout", 0)
            while True:
                result = self.store.events(pid, args.get("run_id"), args.get("cursor", 0), args.get("limit", 100))
                if result["events"] or result["done"] or time.monotonic() >= until:
                    for event in result["events"]:
                        event["data"].pop("global_active", None)
                    return result
                time.sleep(0.15)
        if op in ("get_diff", "get_result"):
            return self._read(pid, op, args)
        if op == "run_tests":
            row = self.store.result(pid, args["task_id"])
            return self.integrator.retest(row, args["test_profile"])
        if op in ("record_review", "request_revision"):
            return self._feedback(project, op, args)
        if op == "cancel_task":
            reports.reject_sensitive(args)
            cancelled = self.store.cancel(pid, **args, settle=self.engine._settle_interrupted)
            if not cancelled["already_finished"] and cancelled.get("attempt_id"):
                self.engine.request_stop(cancelled["attempt_id"])
            return cancelled
        if op == "get_cost":
            result = self.cost(pid, args.get("run_id"), args.get("task_id"), args.get("day"), owner=owner)
            return reports.page(result, "attempts", args)
        raise HarnessError("UNKNOWN_TOOL", "Unknown operation")

    def __call__(self, project_id: str | None, method: str, params: Obj, *, owner: bool = False) -> Obj:
        if not isinstance(params, dict):
            raise HarnessError("INVALID_ARGUMENT", "Expected named arguments")
        if not owner and (method not in TOOLS or not project_id):
            raise HarnessError("FORBIDDEN", "Only project tools are available")
        if owner and method == "stop" and self.shutdown:
            self.shutdown()
            return {"status": "stopping"}
        if owner and project_id is None:
            if "task_id" in params:
                project_id = self.store.resolve_project(task_id=identifier(params["task_id"]))
            elif "run_id" in params:
                project_id = self.store.resolve_project(run_id=identifier(params["run_id"]))
        pid = identifier(project_id)
        if owner and method in ("init", "demo_init"):
            return self._init(pid, params, method == "demo_init")
        project = self.store.project(pid)
        if method in TOOLS:
            return self._agent(project, method, params, owner=owner)
        if not owner:
            raise HarnessError("FORBIDDEN", "Owner operation")
        return self._owner(project, method, params)

    def _owner(self, project: Obj, op: str, args: Obj) -> Obj:
        pid, root = project["project_id"], Path(project["root"])
        if op == "profile_add":
            if set(args) != {"profile", "apply"} or type(args["apply"]) is not bool:
                raise HarnessError("INVALID_ARGUMENT", "Specify the owner profile and explicit apply mode")
            with self.integrator.locks[pid]:
                return profiles.register(self.engine.home, pid, args["profile"], apply=args["apply"])
        if op == "demo_run":
            kind = project["demo"]
            if not kind or args.get("provider", "mock") != "mock":
                raise HarnessError("DEMO_ONLY", "Use a registered synthetic repository in mock mode")
            return self.engine.submit(pid, demo.plan(kind, args.get("idempotency_key")), workspace.head(root),
                                      workers=args.get("workers", 5), scenario=kind)
        if op == "preview":
            batch = pipeline.validate_batch(args["payload"])
            self.engine.validate_profiles(pid, batch)
            reports.reject_sensitive(batch)
            base = workspace.head(root)
            tasks = []
            for task in batch["tasks"]:
                if task["depends_on"]:
                    tasks.append({"task_key": task["task_key"], "pending": "DEPENDENCY_PENDING",
                                  "input_sha256": None, "files": [{"path": p} for p in task["read_paths"]]})
                    continue
                with self.engine.git_capacity:
                    context = workspace.read_snapshot(root, base, task["read_paths"]) if task["read_paths"] else {}
                reports.reject_sensitive(context)
                tasks.append({"task_key": task["task_key"], "files": [
                    {"path": path, "bytes": len(text.encode())} for path, text in context.items()],
                    "input_sha256": digest({"task": task, "context": context})})
            return {"project_id": pid, "base_commit": base, "tasks": tasks, "sent": False}
        if op == "context_preview":
            tid = identifier(args["task_id"])
            job = self.store.context_job(pid, tid)
            fresh(root, job["base_commit"])
            with self.engine.git_capacity:
                effective, context = pipeline.inputs(root, self.engine.storage(pid), job)
            reports.reject_sensitive(context)
            grant = digest({"task": job["task"], "context": context})
            feedback = job["revision_feedback"]
            return {"project_id": pid, "base_commit": job["base_commit"], "effective_commit": effective,
                    "task_id": tid, "input_sha256": grant, "sent": False,
                    "files": [{"path": p, "bytes": len(v.encode())} for p, v in context.items()],
                    "feedback_bytes": len((feedback or "").encode()),
                    "feedback_sha256": digest({"input_sha256": grant, "revision_feedback": feedback})
                    if feedback else None}
        if op in ("codex_install", "codex_uninstall"):
            from .install import manage

            with self.integrator.locks[pid]:
                return manage(self.engine.home, project, operation=op, **args)
        if op in ("codex_plan", "codex_review"):
            from .codex_exec import execute

            return execute(self, project, op.removeprefix("codex_"), args)
        if op == "owner_review":
            return self._feedback(project, op, args)
        if op == "reconcile":
            if args.get("apply") is not True:
                raise HarnessError("APPLY_REQUIRED", "Reconciliation requires explicit confirmation")
            with self.store.transaction() as con:
                ledger = self.engine.ledger
                aid = identifier(args["attempt_id"])
                entry = ledger.lookup(con, aid)
                if not entry or entry["project_id"] != pid:
                    raise HarnessError("NOT_FOUND", "Attempt not found")
                row = ledger.reconcile(con, aid, actual_micros=args["actual_micros"], currency=args["currency"])
                return {"attempt_id": aid, "state": row["state"], "amount_micros": row["amount_micros"]}
        if op == "cleanup":
            entries = workspace.cleanup_worktrees(root, storage=self.engine.storage(pid),
                                                  dry_run=args.get("apply") is not True,
                                                  retention_seconds=args.get("retention_seconds", 86400))
            return {"worktrees": entries}
        run_id = args.get("run_id")
        if run_id is not None:
            identifier(run_id)
            run = self.store.run(pid, run_id)
        elif op != "monitor":
            raise HarnessError("INVALID_ARGUMENT", "A run ID is required")
        if op == "monitor":
            path = self._monitor_path(pid, run_id)
            with self._monitor_lock:
                self._monitor(pid, run_id, path)
                with self.store.transaction() as con:
                    con.execute("INSERT OR IGNORE INTO monitor_views VALUES(?,?)", (pid, run_id or ""))
                self._monitors[pid, run_id] = path
            return {"path": str(path)}
        assert run_id is not None
        if op in {"refresh", "retry"}:
            with self.integrator.locks[pid]:
                return recovery.linked(self.engine, project, run, op, args)
        if op == "resume":
            fresh(root, run["base_commit"])

            def reconciled(con, job):
                entry = self.engine.ledger.lookup(con, job["attempt_id"])
                return bool(entry and entry["state"] == "reconciled")

            return self.store.resume(pid, run_id, can_retry=reconciled)
        if op == "integrate":
            return self.integrator.integrate(pid, run_id, apply=args.get("apply") is True)
        if op in ("review_packet", "report"):
            status = self.status(pid, run_id)
            materials = None
            if op == "review_packet":
                materials = [reports.review_materials(self.store.result(pid, task["task_id"]), include_diff=False)
                             for task in status["tasks"]]
            return reports.report_files(project_dir(self.engine.home, pid) / run_id, status,
                                        self.attempts(pid, status), self.cost(pid, run_id),
                                        review=op == "review_packet", materials=materials)
        raise HarnessError("UNKNOWN_TOOL", "Unknown owner operation")
