"""Long-lived scheduler. No model or Git call runs inside a DB transaction."""

import asyncio
import contextlib
import logging
import math
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from . import demo, pipeline, recovery
from .billing import Ledger
from .contracts import Obj, encode
from .errors import HarnessError
from .files import private_dir
from .orchestration import Store
from .providers import DeepSeekProvider, MockProvider, PreparedRequest, ProviderError
from .validation import profiles
from .validation.isolation import IsolatedBoundary

log = logging.getLogger(__name__)

type Snapshot = tuple[str, dict[str, str]]
type ReadKey = tuple[str, str, Path, str, tuple[str, ...]]


class Workload:
    """A barrier inside the mock executor; never use the number of leases as an HTTP peak."""

    def __init__(self, target: int, timeout: float = 30.0):
        self.target = target
        self.timeout = timeout
        self.entered = 0
        self.ready = asyncio.Event()
        self.broken = False

    def abort(self) -> None:
        if not self.ready.is_set():
            self.broken = True
            self.ready.set()

    async def enter(self, confirm: Callable[[], bool] | None = None) -> None:
        self.entered += 1
        try:
            if self.entered >= self.target and not self.ready.is_set() and (confirm is None or confirm()):
                self.ready.set()
            await asyncio.wait_for(self.ready.wait(), self.timeout)
        except TimeoutError:
            self.abort()
        finally:
            self.entered -= 1
        if self.broken:
            raise HarnessError("BARRIER_BROKEN", "Mock barrier did not reach its declared concurrency")


class Dispatcher:
    """One event loop per owner, shared by all projects. Public views are provided by Service."""

    def __init__(
        self, home: Path, *, slots: int = 30, git_slots: int = 4, test_slots: int = 2,
        provider: DeepSeekProvider | None = None, live_project: str | None = None,
        ledger: Ledger | None = None, runtime: Any = None, mock: MockProvider | None = None,
        checkpoint: Callable[[str, Obj], None] | None = None, authorization: Any = None,
    ):
        if not (1 <= slots <= 30 and 1 <= git_slots <= 30 and 1 <= test_slots <= 30):
            raise HarnessError("INVALID_WORKERS", "Limits must be between 1 and 30")
        self.home = private_dir(home)
        self.store = Store(self.home / "state.sqlite3")
        self.ledger = ledger or Ledger()
        self.slots = slots
        self.git_slots = git_slots
        self.test_slots = test_slots
        self._git = asyncio.Semaphore(git_slots)
        self._checks = asyncio.Semaphore(test_slots)
        # Manual IPC retests and integrations share these limits with queue workers.
        self.git_capacity = threading.BoundedSemaphore(git_slots)
        self.test_capacity = threading.BoundedSemaphore(test_slots)
        self._mock = mock or MockProvider(demo.generate)
        self._live = provider
        self.live_project = live_project
        self.authorization = authorization
        self.runtime = runtime
        self._barriers: dict[str, Workload] = {}
        self._checkpoint = checkpoint or (lambda stage, job: None)
        self._stopping = False
        self._running: dict[str, asyncio.Task] = {}
        self._reads: dict[ReadKey, asyncio.Task[Snapshot]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._in_provider: set[str] = set()
        self._cancel_events: dict[str, threading.Event] = {}
        self._testing: dict[str, tuple[str, str]] = {}
        self._failures: list[str] = []
        self._init_tables()

    def _init_tables(self) -> None:
        with self.store.transaction() as con:
            self.ledger.initialize(con)
            con.execute("""CREATE TABLE IF NOT EXISTS demo_runs(
                run_id TEXT PRIMARY KEY REFERENCES runs, scenario TEXT NOT NULL, target INTEGER NOT NULL
            )""")
            con.execute("""CREATE TABLE IF NOT EXISTS invocations(
                attempt_id TEXT PRIMARY KEY REFERENCES attempts, project_id TEXT NOT NULL REFERENCES projects,
                run_id TEXT NOT NULL REFERENCES runs, kind TEXT NOT NULL, entered INTEGER NOT NULL,
                exited INTEGER, successful INTEGER NOT NULL DEFAULT 0
            )""")
            con.execute("CREATE INDEX IF NOT EXISTS ix_invocations ON invocations(project_id,run_id)")
            con.execute("""CREATE TABLE IF NOT EXISTS barrier_proofs(
                run_id TEXT PRIMARY KEY REFERENCES demo_runs, target INTEGER NOT NULL, reached_ns INTEGER NOT NULL
            )""")
            con.execute("""CREATE TABLE IF NOT EXISTS linked_runs(
                run_id TEXT PRIMARY KEY REFERENCES runs, source_run_id TEXT NOT NULL REFERENCES runs,
                operation TEXT NOT NULL CHECK (operation IN ('refresh', 'retry'))
            )""")
            con.execute("""CREATE TABLE IF NOT EXISTS linked_tasks(
                run_id TEXT NOT NULL REFERENCES linked_runs, task_key TEXT NOT NULL,
                source_task_id TEXT NOT NULL REFERENCES tasks, source_attempt_id TEXT REFERENCES attempts,
                reuse INTEGER NOT NULL, PRIMARY KEY(run_id,task_key)
            )""")
            con.execute("""CREATE TABLE IF NOT EXISTS outbound_grants(
                project_id TEXT NOT NULL REFERENCES projects, base_commit TEXT NOT NULL,
                input_sha256 TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
                PRIMARY KEY (project_id,base_commit,input_sha256)
            )""")
            con.execute("""CREATE TABLE IF NOT EXISTS outbound_bodies(
                attempt_id TEXT PRIMARY KEY REFERENCES attempts, project_id TEXT NOT NULL REFERENCES projects,
                body_sha256 TEXT NOT NULL, rejected INTEGER NOT NULL DEFAULT 0
            )""")
            con.execute("CREATE INDEX IF NOT EXISTS ix_body_hash ON outbound_bodies(project_id,body_sha256)")
            # One outbound provider per dispatcher. Never persist an API key or an account identifier.
            con.execute("""CREATE TABLE IF NOT EXISTS outbound_pause(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), resume_at REAL NOT NULL
            )""")
            con.execute("""CREATE TABLE IF NOT EXISTS late_rejections(
                attempt_id TEXT PRIMARY KEY REFERENCES attempts, reason TEXT NOT NULL, retry_at REAL
            )""")

    @staticmethod
    def cooldown(con) -> float:
        row = con.execute("SELECT resume_at FROM outbound_pause WHERE singleton=1").fetchone()
        return max(0.0, row[0] - time.time()) if row else 0.0

    def _can_reach(self, con, rid: str, target: int) -> bool:
        """Only unsent tasks and active generators can participate in a load proof."""
        if target > self.slots:
            return False
        now = time.time()
        count = con.execute(
            """SELECT count(*) FROM tasks t LEFT JOIN attempts a ON a.attempt_id=t.current_attempt_id
               WHERE t.run_id=? AND (
                   (t.status IN ('queued', 'revision_requested') AND coalesce(t.retry_not_before, 0)<=?)
                   OR (t.status='running' AND a.state='running' AND a.lease_until>?)
               )""", (rid, now, now),
        ).fetchone()[0]
        return count >= target

    def _reservation(self, con) -> tuple[str | None, bool]:
        # At most 30 active leases. Only one not-yet-proven group can reserve
        # capacity. All existing leases drain normally, even those validating.
        active = con.execute(
            """SELECT t.run_id, d.target, t.status='running' AND a.state='running' AS generating
               FROM attempts a JOIN tasks t ON t.current_attempt_id=a.attempt_id
               LEFT JOIN barrier_proofs b USING(run_id)
               LEFT JOIN demo_runs d ON d.run_id=t.run_id AND b.run_id IS NULL
               WHERE a.lease_until>? AND a.state IN ('running','validating')
               ORDER BY a.created_at, a.attempt_id""", (time.time(),),
        ).fetchall()
        groups = {r["run_id"]: r["target"] for r in active if r["generating"] and (r["target"] or 0) > 1}
        for rid, target in groups.items():
            if self._can_reach(con, rid, target):
                participants = sum(r["run_id"] == rid and r["generating"] for r in active)
                return rid, len(active) - participants >= self.slots - target
        return None, False

    def _claim_filter(self):
        """One short-lived predicate per atomic Store.claim, never shared across transactions."""
        reservation = None
        pending: dict[str, bool] = {}
        cooldown = None

        def eligible(con, task) -> bool:
            nonlocal reservation, cooldown
            validating = task["status"] == "validating"
            if not validating and task["provider"] == "live":
                if cooldown is None:
                    cooldown = self.cooldown(con)
                if cooldown:
                    return False
            if reservation is None:
                reservation = self._reservation(con)
            rid, full = reservation
            if rid is None or (not validating and task["run_id"] == rid):
                return True
            if full:
                return False
            if validating or task["provider"] != "mock":
                return True
            # Spare capacity may serve ordinary tasks, but a second barrier
            # cannot hold slots that the first group still needs to assemble.
            other = task["run_id"]
            if other not in pending:
                pending[other] = bool(con.execute(
                    """SELECT 1 FROM demo_runs d LEFT JOIN barrier_proofs b USING(run_id)
                       WHERE d.run_id=? AND d.target>1 AND b.run_id IS NULL""", (other,),
                ).fetchone())
            return not pending[other]

        return eligible

    def _eligible(self, con, task) -> bool:
        """Evaluate one candidate outside the scheduler's multi-candidate claim."""
        return self._claim_filter()(con, task)

    def _check_barriers(self) -> None:
        if not self._barriers:
            return
        if self._stopping:
            for barrier in self._barriers.values():
                barrier.abort()
            return
        # Cancellations can remove queued participants without waking any worker.
        with self.store._session() as con:
            for rid, barrier in self._barriers.items():
                if not barrier.ready.is_set() and not self._can_reach(con, rid, barrier.target):
                    barrier.abort()

    def _confirm_load(self, project: str, rid: str, target: int) -> bool:
        # Cancellation is durable before the corresponding coroutine is woken.
        # Count only current, unexpired attempts inside the mock executor.
        with self.store.transaction() as con:
            active = con.execute(
                """SELECT count(*) FROM invocations i JOIN attempts a USING(attempt_id)
                   JOIN tasks t ON t.current_attempt_id=a.attempt_id
                   WHERE i.run_id=? AND i.kind='mock' AND i.exited IS NULL
                     AND a.lease_until>? AND a.state='running' AND t.status='running'""",
                (rid, time.time()),
            ).fetchone()[0]
            if active < target:
                return False
            saved = con.execute("INSERT OR IGNORE INTO barrier_proofs VALUES (?,?,?)",
                                (rid, target, time.time_ns()))
            if saved.rowcount:
                self.store._event(con, project, "barrier_reached", {"target": target}, run_id=rid)
            return True

    def storage(self, project_id: str) -> Path:
        # Project ID is not a filesystem name. Workspace keys are derived from canonical roots.
        return self.home / "data"

    def validate_profiles(self, project_id: str, batch: Obj) -> None:
        for task in batch["tasks"]:
            profiles.load(self.home, project_id, task)

    def submit(self, project_id: str, payload: Obj, base: str, *, provider: str = "mock", workers: int = 5,
               scenario: str = "") -> Obj:
        batch = pipeline.validate_batch(payload)
        self.validate_profiles(project_id, batch)
        if provider not in ("mock", "live") or (provider == "live" and (
            self._live is None or self.live_project != project_id
        )):
            raise HarnessError("LIVE_DISABLED", "No approved live executor for this project")
        if scenario and (provider != "mock" or self.store.project(project_id)["demo"] != scenario
                         or batch != demo.plan(scenario, batch["idempotency_key"])):
            raise HarnessError("DEMO_ONLY", "Automatic mock review requires the exact trusted demo plan")
        if workers > self.slots and scenario == "load":
            raise HarnessError("BARRIER_LIMIT", "Requested mock barrier exceeds the service worker limit")

        def initialize(connection, run_id):
            if scenario:
                target = workers if scenario == "load" else 1
                connection.execute("INSERT INTO demo_runs VALUES (?,?,?)", (run_id, scenario, target))

        return self.store.submit(project_id, batch, base, provider=provider, workers=workers, initialize=initialize)

    def metadata(self, run_id: str) -> Obj:
        with self.store.transaction() as con:
            row = con.execute("""SELECT d.*, b.reached_ns FROM demo_runs d
                                 LEFT JOIN barrier_proofs b USING(run_id) WHERE d.run_id=?""", (run_id,)).fetchone()
            return dict(row) if row else {}

    def metrics(self, project_id: str, run_id: str | None = None) -> Obj:
        with self.store.transaction() as con:
            rows = con.execute(
                """SELECT kind,entered,exited,successful FROM invocations
                   WHERE project_id=? AND (? IS NULL OR run_id=?) ORDER BY entered""",
                (project_id, run_id, run_id),
            ).fetchall()
        out: Obj = {}
        for name in ("mock", "http"):
            records = [row for row in rows if row["kind"] == name]
            edges = [(row["entered"], 1) for row in records]
            edges.extend((row["exited"], -1) for row in records if row["exited"] is not None)
            current = peak = 0
            for _, delta in sorted(edges):
                current += delta
                peak = max(peak, current)
            out[name + "_active"] = sum(row["exited"] is None for row in records)
            out[name + "_peak"] = peak
            out[name + "_calls"] = len(records)
            out[name + "_successful"] = sum(row["successful"] for row in records)
        out["validations_active"] = sum(key == project_id and (run_id is None or rid == run_id)
                                        for key, rid in list(self._testing.values()))
        return out

    async def _invoke(self, job: Obj, callback: Callable, target: int = 1, send: Callable | None = None) -> Obj:
        mock = job["provider"] == "mock"
        aid = job["attempt_id"]

        def entered():
            if send:
                send()
            with self.store.transaction() as con:
                con.execute("INSERT INTO invocations(attempt_id,project_id,run_id,kind,entered) VALUES(?,?,?,?,?)",
                            (aid, job["project_id"], job["run_id"], "mock" if mock else "http", time.time_ns()))

        async def mock_enter():
            entered()
            if target > 1:
                if self._stopping:
                    raise HarnessError("BARRIER_BROKEN", "Dispatcher stopped before load proof")
                rid = job["run_id"]
                barrier = self._barriers.setdefault(rid, Workload(target))
                try:
                    await barrier.enter(lambda: self._confirm_load(job["project_id"], rid, target))
                finally:
                    if (barrier.ready.is_set() or not barrier.entered) and self._barriers.get(rid) is barrier:
                        self._barriers.pop(rid)
            await asyncio.sleep(0.025)

        ok = False
        self._in_provider.add(aid)
        try:
            answer = await callback(mock_enter if mock else entered)
            ok = True
            return answer
        finally:
            self._in_provider.discard(aid)
            with self.store.transaction() as con:
                con.execute("UPDATE invocations SET exited=?,successful=? WHERE attempt_id=?",
                            (time.time_ns(), int(ok), aid))

    def _settle_interrupted(self, con, job, outcome) -> None:
        if job["provider"] in {"mock", "replay"}:
            return
        row = self.ledger.lookup(con, job["attempt_id"])
        if row and row["state"] in {"reserved", "sent"}:
            if outcome == "usage_unknown":
                self.ledger.mark_unknown(con, job["attempt_id"])
            else:
                self.ledger.release(con, job["attempt_id"])

    def _released_failure(self, con, job) -> tuple[str, float | None] | None:
        """Only an explicit provider rejection for this exact lease can authorize another send."""
        row = con.execute(
            """SELECT l.reason,l.retry_at FROM late_rejections l
               JOIN provider_costs c USING(attempt_id)
               WHERE l.attempt_id=? AND c.task_id=? AND c.state='released'""",
            (job["attempt_id"], job["task_id"]),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def recover(self, *, force: bool = False) -> Obj:
        result = self.store.recover(force=force, settle=self._settle_interrupted,
                                    resolve_release=self._released_failure)
        with self.store.transaction() as con:
            con.execute("""UPDATE invocations SET exited=? WHERE exited IS NULL AND attempt_id IN
                           (SELECT attempt_id FROM attempts WHERE lease_until IS NULL)""", (time.time_ns(),))
            pending = con.execute("""SELECT r.project_id,t.task_id,t.current_attempt_id
                                    FROM tasks t JOIN runs r USING(run_id)
                                    LEFT JOIN demo_runs d USING(run_id)
                                    WHERE t.status='review_pending'
                                    AND (d.run_id IS NOT NULL OR r.provider='live')""").fetchall()
        for row in pending:
            self._auto_review(row["project_id"], row["task_id"], row["current_attempt_id"])
        return result

    def _auto_review(self, project: str, task_id: str, attempt_id: str) -> None:
        try:
            self._review_if_current(project, task_id, attempt_id)
        except HarnessError as exc:
            if exc.code in {"ARTIFACT_CORRUPT", "UNSAFE_PATH"}:
                self.store.quarantine_review(project, task_id, attempt_id)
            elif exc.code not in {"INVALID_STATE", "STALE_REVIEW", "STALE_ATTEMPT"}:
                raise

    def _review_if_current(self, project: str, task_id: str, attempt_id: str) -> None:
        row = self.store.result(project, task_id)
        if row["attempt_id"] != attempt_id or row["status"] != "review_pending" or row["reviews"]:
            return
        if row["provider"] == "mock" and self.metadata(row["run_id"]):
            source = "mock"
        elif (row["provider"] == "live" and self.authorization and self.authorization.allow_revisions
              and row["evidence"]["state"] == "FAIL" and self.live_project == project):
            # A local rejection may request another paid attempt only within owner consent.
            # A successful live proposal always awaits an actual review.
            source = "advisory"
        else:
            return
        # A caller may know another task's attempt ID. ':' cannot appear in a public receipt key.
        self.store.review(project, task_id, pipeline.decision(row["task"], row["evidence"]), source=source,
                          idempotency_key=":auto:" + row["attempt_id"])

    async def _keep_alive(self, attempt_id: str) -> None:
        while True:
            await asyncio.sleep(10)
            try:
                self.store.heartbeat(attempt_id)
            except HarnessError as exc:
                if exc.code == "STALE_ATTEMPT":
                    return
                if exc.code != "DATABASE_BUSY":
                    raise

    async def _read_inputs(self, root: Path, job: Obj) -> Snapshot:
        """Only concurrent readers of the same pinned inputs may share one Git read."""
        def read_inputs() -> Snapshot:
            with self.git_capacity:
                return pipeline.inputs(root, self.storage(job["project_id"]), job)

        async def read() -> Snapshot:
            async with self._git:
                return await asyncio.to_thread(read_inputs)

        paths = tuple(job["task"]["read_paths"])
        if job["dependencies"] or not paths:
            return await read()
        key: ReadKey = (job["project_id"], job["run_id"], root, job["base_commit"], paths)
        pending = self._reads.get(key)
        if pending is None or pending.done():
            pending = asyncio.create_task(read())
            self._reads[key] = pending

            def finished(task: asyncio.Task[Snapshot]) -> None:
                if self._reads.get(key) is task:
                    del self._reads[key]
                if not task.cancelled():
                    # The last waiter may have been cancelled before a failed read completed.
                    task.exception()

            pending.add_done_callback(finished)
        base, context = await asyncio.shield(pending)
        return base, context.copy()

    async def _generate(self, root: Path, job: Obj) -> Obj:
        aid = job["attempt_id"]
        project = job["project_id"]
        task = job["task"]
        profiles.load(self.home, project, task)
        base, context = await self._read_inputs(root, job)
        feedback = job["revision_feedback"] or ""
        previous = None
        local_feedback = False
        if job["previous_attempt_id"]:
            prior = self.store.result(project, job["task_id"], job["previous_attempt_id"])
            previous = (prior.get("response") or {}).get("result")
            proof = prior.get("evidence")
            if proof and proof.get("state") == "FAIL":
                trusted = pipeline.decision(task, proof)["findings"]
                local_feedback = feedback == encode(trusted).decode()
        self.store.heartbeat(aid)
        settle = None
        replay = recovery.proposal(self, job, base, context)
        if replay is not None:
            answer = replay
        elif job["provider"] == "mock":
            opts = self.metadata(job["run_id"])
            answer = await self._invoke(
                job, lambda hook: self._mock.generate(task, context, feedback=feedback, previous=previous,
                                                      on_enter=hook),
                1 if opts.get("reached_ns") else opts.get("target", 1),
            )
        else:
            provider = self._live
            if provider is None or project != self.live_project:
                raise HarnessError("LIVE_DISABLED", "No approved provider for this project")
            if isinstance(provider, DeepSeekProvider) and not self.authorization:
                raise HarnessError("CONSENT_REQUIRED", "The dispatcher needs explicit context approval")
            prepared = provider.prepare(task, context, feedback=feedback, previous=previous)

            def reserve(connection, current):
                # The job can have been claimed before a different request received 429.
                delay = self.cooldown(connection)
                if delay:
                    raise ProviderError("rate_limited", "Waiting for the shared provider cooldown",
                                        disposition="not_sent", retry_after=delay)
                if isinstance(prepared, PreparedRequest):
                    body = prepared.request_sha256
                    if connection.execute(
                        "SELECT 1 FROM outbound_bodies WHERE project_id=? AND body_sha256=? AND rejected=1",
                        (project, body),
                    ).fetchone():
                        raise HarnessError("provider_http_400", "Correct this rejected request before retrying")
                    connection.execute("INSERT INTO outbound_bodies VALUES(?,?,?,0)", (aid, project, body))
                if self.authorization:
                    grant = self.authorization.check(current, context, local_feedback=local_feedback)
                    key = (project, current["base_commit"], grant)
                    connection.execute("INSERT OR IGNORE INTO outbound_grants VALUES(?,?,?,?)",
                                       (*key, current["task_id"]))
                    holder = connection.execute(
                        "SELECT task_id FROM outbound_grants WHERE project_id=? AND base_commit=? AND input_sha256=?",
                        key,
                    ).fetchone()
                    if not holder or holder["task_id"] != current["task_id"]:
                        raise HarnessError("CONSENT_REUSED", "This input approval belongs to another task")
                self.ledger.reserve(connection, current, model=provider.model,
                                    input_tokens_upper=prepared.input_tokens_upper,
                                    max_output_tokens=prepared.max_output_tokens,
                                    network_retry=bool(current.get("network_retry")))
                self.ledger.mark_sent(connection, aid)

            def send():
                self.store.sent(aid, reserve=reserve)
                self._checkpoint("sent", job)

            answer = await self._invoke(job, lambda hook: provider.generate_prepared(prepared, on_send=hook),
                                        send=send)

            def settle(connection, _current):
                self.ledger.settle(connection, aid, answer["usage"])

        response = pipeline.seal(answer, base, context)
        try:
            self.store.save_response(aid, response, settle=settle, replay=replay is not None)
        except HarnessError as exc:
            # Late usage belongs to this attempt even when its proposal is no longer eligible.
            if exc.code == "STALE_ATTEMPT" and settle is not None:
                with self.store.transaction() as con:
                    settle(con, job)
            raise
        self._checkpoint("saved", job)
        return response

    def _provider_failure(self, job: Obj, exc: ProviderError) -> None:
        aid = job["attempt_id"]
        delay = exc.retry_after
        can_retry = (not exc.halt and not exc.usage and job.get("network_retry", 0) < 2
                     and (delay is not None or exc.disposition == "not_sent")
                     and exc.disposition != "usage_unknown" and 0 <= (delay or 0) <= 86400)
        now = time.time()
        retry_at = now + max(0.1, delay or 1.0) if can_retry else None

        def finalize(con, _job, _outcome):
            if (exc.code == "rate_limited" and exc.disposition == "rejected" and delay is not None
                    and math.isfinite(delay) and delay > 0):
                # Commit the pause with the charge disposition, even for an exhausted or cancelled task.
                con.execute("""INSERT INTO outbound_pause(singleton,resume_at) VALUES(1,?)
                               ON CONFLICT(singleton) DO UPDATE SET resume_at=max(resume_at,excluded.resume_at)""",
                            (now + delay,))
            if not self.ledger.lookup(con, aid):
                return
            if exc.code == "provider_http_400":
                con.execute("UPDATE outbound_bodies SET rejected=1 WHERE attempt_id=?", (aid,))
            if exc.usage:
                self.ledger.settle(con, aid, exc.usage)
            elif exc.disposition == "usage_unknown":
                self.ledger.mark_unknown(con, aid)
            else:
                self.ledger.release(con, aid, sent=exc.disposition != "not_sent")

        try:
            if (exc.code == "rate_limited" and exc.disposition == "not_sent" and not exc.halt
                    and not exc.usage and delay is not None and math.isfinite(delay) and delay > 0):
                # Another request received 429 before this job could reserve or send.
                # The durable provider deadline can outlast an individual 24-hour queue timer.
                self.store.postpone(aid, "provider_cooldown", min(86400, max(0.1, delay)), shared_pause=True)
            elif can_retry:
                self.store.postpone(aid, exc.code, max(0.1, exc.retry_after or 1.0), settle=finalize)
            else:
                reason = "usage_unknown" if exc.disposition == "usage_unknown" and not exc.usage else exc.code
                self.store.block(aid, reason, settle=finalize)
        except HarnessError as stale:
            if stale.code != "STALE_ATTEMPT":
                raise
            with self.store.transaction() as con:
                finalize(con, job, None)
                charge = self.ledger.lookup(con, aid)
                if (charge and charge["state"] == "released" and not exc.usage
                        and exc.disposition in {"rejected", "not_sent"}):
                    con.execute("INSERT OR IGNORE INTO late_rejections VALUES(?,?,?)",
                                (aid, exc.code, retry_at))

    def _interrupt(self, aid: str, reason: str) -> None:
        with self.store.transaction() as con:
            charge = self.ledger.lookup(con, aid)
        if charge and charge["state"] in {"sent", "unknown"}:
            reason = "usage_unknown"
        self.store.block(aid, reason, settle=self._settle_interrupted)

    def request_stop(self, aid: str) -> None:
        """Stop the operation after cancellation is durable. Drain late billing evidence briefly."""
        loop = self._loop
        if not loop or loop.is_closed():
            return

        def finish():
            future = self._running.get(aid)
            if future and aid in self._in_provider and not future.done():
                future.cancel()

        def signal():
            cancellation = self._cancel_events.get(aid)
            if cancellation:
                cancellation.set()
                loop.call_later(1.0, finish)

        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(signal)

    def _prepare_patch(self, root: Path, job: Obj, response: Obj, cancelled: threading.Event) -> Obj:
        with self.git_capacity:
            if cancelled.is_set():
                raise HarnessError("STALE_ATTEMPT", "The operation was cancelled")
            if job["stage"] == "validate":
                profiles.load(self.home, job["project_id"], job["task"])
            return pipeline.prepare_patch(root, self.storage(job["project_id"]), job, response)

    def _validate_patch(self, job: Obj, response: Obj, proposal: Obj, cancelled: threading.Event) -> Obj:
        with self.test_capacity:
            if cancelled.is_set():
                raise HarnessError("STALE_ATTEMPT", "The operation was cancelled")
            runtime = self.runtime
            if isinstance(runtime, IsolatedBoundary):
                runtime = partial(runtime, cancelled=cancelled)
            private = profiles.load(self.home, job["project_id"], job["task"])
            return pipeline.validate_patch(job, response, proposal, runtime, owner_profile=private)

    async def _execute(self, job: Obj) -> None:
        project, aid = job["project_id"], job["attempt_id"]
        pulse = asyncio.create_task(self._keep_alive(aid))
        cancelled = self._cancel_events[aid] = threading.Event()
        try:
            root = Path(self.store.project(project)["root"])
            self._checkpoint("claimed", job)
            response = job["response"] if job["stage"] == "validate" else await self._generate(root, job)
            async with self._git:
                self.store.heartbeat(aid)
                proposal = await asyncio.to_thread(self._prepare_patch, root, job, response, cancelled)
            async with self._checks:
                self.store.heartbeat(aid)
                self._testing[aid] = (project, job["run_id"])
                try:
                    proof = await asyncio.to_thread(self._validate_patch, job, response, proposal, cancelled)
                finally:
                    self._testing.pop(aid, None)
            self._checkpoint("materialized", job)
            self.store.validated(aid, proof)
            self._checkpoint("validated", job)
            self._auto_review(project, job["task_id"], aid)
        except asyncio.CancelledError:
            if not cancelled.is_set():
                raise
        except ProviderError as exc:
            self._provider_failure(job, exc)
        except HarnessError as exc:
            if exc.code == "BARRIER_BROKEN" and self._stopping and job["provider"] == "mock":
                self.store.release_mock(aid)
            elif exc.code not in ("STALE_ATTEMPT", "STALE_REVIEW"):
                self._interrupt(aid, exc.code)
        except Exception as exc:
            # Never include external content, tokens, paths or stack traces in events.
            log.error("Worker failure: %s", type(exc).__name__)
            self._failures.append(type(exc).__name__)
            self._interrupt(aid, "INTERNAL_ERROR")
        finally:
            self._cancel_events.pop(aid, None)
            pulse.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pulse

    async def serve(self, *, ready: Callable | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        self.recover(force=True)
        if ready:
            ready()
        tick = time.monotonic()
        try:
            while not self._stopping or self._running:
                for aid, future in list(self._running.items()):
                    if future.done():
                        self._running.pop(aid)
                        try:
                            future.result()
                        except HarnessError as exc:
                            if exc.code != "STALE_ATTEMPT":
                                log.error("Worker stopped: %s", exc.code)
                try:
                    self._check_barriers()
                    if self._stopping:
                        await asyncio.sleep(0.05)
                        continue
                    if time.monotonic() >= tick:
                        self.recover()
                        tick = time.monotonic() + 10
                    while len(self._running) < self.slots and not self._stopping:
                        job = self.store.claim(limit=self.slots, eligible=self._claim_filter())
                        if job is None:
                            break
                        self._running[job["attempt_id"]] = asyncio.create_task(self._execute(job))
                except HarnessError as exc:
                    if exc.code != "DATABASE_BUSY":
                        raise
                await asyncio.sleep(0.04 if self._running else 0.15)
        finally:
            self._loop = None
            if self._live:
                await self._live.aclose()

    def stop(self) -> None:
        self._stopping = True
