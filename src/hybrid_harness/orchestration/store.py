"""SQLite task graph, leases and hash-bound review decisions."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from hybrid_harness.errors import HarnessError
from hybrid_harness.files import atomic_write, ensure_regular
from hybrid_harness.workspace import path_key

from .schema import MIGRATIONS

Job = dict[str, Any]
Callback = Callable[[sqlite3.Connection, Job], None]
OutcomeCallback = Callable[[sqlite3.Connection, Job, str], None]
RetryCheck = Callable[[sqlite3.Connection, Job], bool]

MAX_WORKERS = 30
MAX_REVISIONS = 2
MAX_NETWORK_RETRIES = 2
INLINE_BYTES = 64 * 1024
ARTIFACT_BYTES = 16 * 1024 * 1024
TERMINAL = frozenset({"accepted", "failed", "cancelled"})
TRANSITIONS = {
    "queued": {"running", "blocked", "cancelled"},
    "running": {"queued", "validating", "blocked", "failed", "cancelled"},
    "validating": {"review_pending", "blocked", "failed", "cancelled"},
    "review_pending": {"accepted", "revision_requested", "blocked", "failed", "cancelled"},
    "revision_requested": {"running", "blocked", "cancelled"},
    "blocked": {"queued", "validating", "review_pending", "revision_requested", "blocked", "cancelled"},
    "accepted": set(),
    "failed": set(),
    "cancelled": set(),
}
TASK_SELECT = """
    SELECT t.*, r.project_id, r.base_commit, r.provider, r.workers, r.created_at AS run_created_at
    FROM tasks AS t JOIN runs AS r USING (run_id)
"""
ATTEMPT_SELECT = """
    SELECT a.*, t.run_id, t.task_key, t.spec, t.status, t.current_attempt_id,
           r.project_id, r.base_commit, r.provider, r.workers
    FROM attempts AS a JOIN tasks AS t USING (task_id) JOIN runs AS r USING (run_id)
"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _ordered_tasks(tasks: list[dict]) -> list[dict]:
    by_key = {task["task_key"]: task for task in tasks}
    if not tasks or len(by_key) != len(tasks):
        raise HarnessError("INVALID_GRAPH", "A batch needs tasks with distinct task keys")
    pending = {}
    successors: dict[str, list[str]] = defaultdict(list)
    for key, task in by_key.items():
        predecessors = set(task.get("depends_on", []))
        if not predecessors <= by_key.keys():
            raise HarnessError("INVALID_GRAPH", "A dependency is outside the batch")
        pending[key] = len(predecessors)
        for predecessor in predecessors:
            successors[predecessor].append(key)
    ready = deque(key for key, count in pending.items() if count == 0)
    ordered = []
    while ready:
        key = ready.popleft()
        ordered.append(by_key[key])
        for successor in successors[key]:
            pending[successor] -= 1
            if pending[successor] == 0:
                ready.append(successor)
    if len(ordered) != len(tasks):
        raise HarnessError("INVALID_GRAPH", "The batch contains a dependency cycle")
    return ordered


def _paths(spec: dict) -> list[str]:
    return sorted({
        path_key(path.replace("\\", "/"))
        for path in spec.get("write_paths", [])
    })


def _overlap(first: list[str], second: list[str]) -> bool:
    return any(a == b or a.startswith(b + "/") or b.startswith(a + "/") for a in first for b in second)


def _run_status(tasks: list[dict], counts: dict[str, int]) -> str:
    total = len(tasks)
    if total == counts.get("accepted", 0):
        return "accepted"
    downstream_cancelled = sum(task["reason"] == "dependency_cancelled" for task in tasks)
    if total == counts.get("cancelled", 0) + downstream_cancelled:
        return "cancelled"
    for state in ("running", "validating", "review_pending", "revision_requested", "queued"):
        if counts.get(state, 0):
            return state
    if any(
        task["status"] == "blocked" and task["reason"] not in {"dependency_failed", "dependency_cancelled"}
        for task in tasks
    ):
        return "blocked"
    return "partial" if counts.get("accepted", 0) else "failed"


def _lease_duration(seconds: float) -> None:
    if not math.isfinite(seconds) or not 0 < seconds <= 3600:
        raise HarnessError("INVALID_LEASE", "A lease must last between zero and 3600 seconds")


class Store:
    """Thread-safe facade. Each operation owns its SQLite connection."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        for suffix in ("", "-wal", "-shm", "-journal"):
            ensure_regular(self.db_path.with_name(self.db_path.name + suffix))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._artifact_root = self.db_path.with_name(self.db_path.name + ".artifacts")
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    @contextmanager
    def _session(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield connection
                except BaseException:
                    connection.rollback()
                    raise
                connection.commit()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise HarnessError("DATABASE_BUSY", "The database is busy; retry the operation") from exc
            raise

    def transaction(self) -> Any:
        """A short write transaction for trusted local service hooks."""
        return self._session(write=True)

    def _migrate(self) -> None:
        with self.transaction() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > len(MIGRATIONS):
                raise HarnessError("DATABASE_SCHEMA", "The database requires a newer release")
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if (version == 0 and tables) or (version > 0 and not {"projects", "tasks", "runs"} <= {
                row[0] for row in tables
            }):
                raise HarnessError("DATABASE_SCHEMA", "The file is not a Hybrid Harness database")
            if 0 < version < len(MIGRATIONS):
                self._backup(version)
            for index in range(version, len(MIGRATIONS)):
                for sql in MIGRATIONS[index]:
                    connection.execute(sql)
                connection.execute(f"PRAGMA user_version = {index + 1}")
            if version < len(MIGRATIONS) and connection.execute("PRAGMA foreign_key_check").fetchone():
                raise HarnessError("DATABASE_SCHEMA", "The migrated database failed its foreign key check")
        with closing(self._connect()) as connection:
            if connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                connection.execute("PRAGMA journal_mode = WAL")

    def _backup(self, version: int) -> None:
        prefix = f"{self.db_path.name}.v{version}."
        fd, backup_name = tempfile.mkstemp(prefix=prefix, suffix=".backup", dir=self.db_path.parent)
        os.close(fd)
        backup = Path(backup_name)
        try:
            with closing(self._connect()) as source, closing(sqlite3.connect(backup)) as target:
                source.backup(target)
                check = target.execute("PRAGMA integrity_check").fetchall()
                copied_version = target.execute("PRAGMA user_version").fetchone()[0]
                if check != [("ok",)] or copied_version != version:
                    raise HarnessError("DATABASE_BACKUP", "The migration backup could not be verified")
        except BaseException:
            backup.unlink(missing_ok=True)
            raise

    def _artifact(self, project_id: str, digest: str) -> Path:
        project = hashlib.sha256(project_id.encode("utf-8")).hexdigest()
        return self._artifact_root / project / digest

    def _store_data(self, project_id: str, value: dict) -> str:
        encoded = _json(value)
        data = encoded.encode("utf-8")
        if len(data) <= INLINE_BYTES:
            return encoded
        if len(data) > ARTIFACT_BYTES:
            raise HarnessError("ARTIFACT_TOO_LARGE", "The artifact exceeds the storage limit")
        digest = hashlib.sha256(data).hexdigest()
        destination = self._artifact(project_id, digest)
        ensure_regular(destination)
        if not destination.exists():
            atomic_write(destination, data)
        else:
            self._read_data(project_id, "@" + digest)
        return "@" + digest

    def _read_data(self, project_id: str, value: str | None) -> dict | None:
        if value is None:
            return None
        if value.startswith("@"):
            digest = value[1:]
            if not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise HarnessError("ARTIFACT_CORRUPT", "The artifact reference is invalid")
            try:
                path = self._artifact(project_id, digest)
                ensure_regular(path)
                with path.open("rb") as artifact:
                    data = artifact.read(ARTIFACT_BYTES + 1)
            except OSError as exc:
                raise HarnessError("ARTIFACT_CORRUPT", "The saved artifact cannot be opened") from exc
            if len(data) > ARTIFACT_BYTES or hashlib.sha256(data).hexdigest() != digest:
                raise HarnessError("ARTIFACT_CORRUPT", "The saved artifact differs from its stored hash")
        try:
            decoded = json.loads(data if value.startswith("@") else value)
            if not isinstance(decoded, dict):
                raise ValueError
            return decoded
        except (ValueError, RecursionError):
            raise HarnessError("ARTIFACT_CORRUPT", "Invalid saved artifact") from None

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        project_id: str,
        kind: str,
        data: dict,
        *,
        run_id: str | None = None,
        task_id: str | None = None,
        attempt_id: str | None = None,
    ) -> int:
        cursor = connection.execute(
            """INSERT INTO events (project_id, run_id, task_id, attempt_id, type, data, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (project_id, run_id, task_id, attempt_id, kind, _json(data), time.time()),
        ).lastrowid
        assert cursor is not None
        return cursor

    @staticmethod
    def _project(connection: sqlite3.Connection, project_id: str) -> dict:
        row = connection.execute(
            "SELECT project_id, root, demo, created_at FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if row is None:
            raise HarnessError("NOT_FOUND", "Project not found")
        return dict(row)

    def register(self, project_id: str, root: str, demo: str = "") -> dict:
        with self.transaction() as connection:
            registered = connection.execute("SELECT project_id, root, demo, created_at FROM projects").fetchall()
            canonical = os.path.normcase(root)
            existing = [
                row for row in registered
                if row["project_id"] == project_id or os.path.normcase(row["root"]) == canonical
            ]
            if existing:
                if (
                    len(existing) == 1 and existing[0]["project_id"] == project_id
                    and os.path.normcase(existing[0]["root"]) == canonical
                ):
                    return dict(existing[0])
                raise HarnessError("PROJECT_CONFLICT", "The project identifier or directory is already registered")
            connection.execute(
                "INSERT INTO projects (project_id, root, demo, created_at) VALUES (?, ?, ?, ?)",
                (project_id, root, demo, time.time()),
            )
            self._event(connection, project_id, "project_registered", {})
            return self._project(connection, project_id)

    def project(self, project_id: str) -> dict:
        with self._session() as connection:
            return self._project(connection, project_id)

    def projects(self) -> list[dict]:
        with self._session() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT project_id, root, demo, created_at FROM projects ORDER BY project_id"
            )]

    def submit(
        self, project_id: str, batch: dict, base_commit: str, *, provider: str = "mock", workers: int = 5,
        initialize: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> dict:
        if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
            raise HarnessError("INVALID_WORKERS", "Workers must be between 1 and 30")
        digest = _hash({"batch": batch, "provider": provider, "workers": workers})
        with self.transaction() as connection:
            self._project(connection, project_id)
            prior = connection.execute(
                """SELECT run_id, request_sha256, provider, workers FROM runs
                   WHERE project_id = ? AND idempotency_key = ?""",
                (project_id, batch["idempotency_key"]),
            ).fetchone()
            if prior is not None:
                # Schema 2 stored the digest without the execution settings.
                legacy_match = (
                    prior["provider"] == provider and prior["workers"] == workers
                    and prior["request_sha256"] == _hash(batch)
                )
                if prior["request_sha256"] != digest and not legacy_match:
                    raise HarnessError("IDEMPOTENCY_CONFLICT", "The batch key is bound to a different request")
                run = self._run(connection, project_id, prior["run_id"])
                return {"run_id": run["run_id"], "task_ids": run["task_ids"], "status": run["status"], "replayed": True}
            ordered = _ordered_tasks(batch["tasks"])
            run_id = _id("run")
            task_ids = {task["task_key"]: _id("task") for task in ordered}
            connection.execute(
                """INSERT INTO runs
                   (run_id, project_id, idempotency_key, request_sha256, base_commit, provider, workers, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, project_id, batch["idempotency_key"], digest, base_commit, provider, workers, time.time()),
            )
            if initialize is not None:
                initialize(connection, run_id)
            self._event(connection, project_id, "run_submitted", {"task_count": len(ordered)}, run_id=run_id)
            for ordinal, task in enumerate(ordered):
                task_id = task_ids[task["task_key"]]
                connection.execute(
                    """INSERT INTO tasks (task_id, run_id, task_key, spec, write_paths, ordinal, status)
                       VALUES (?, ?, ?, ?, ?, ?, 'queued')""",
                    (task_id, run_id, task["task_key"], _json(task), _json(_paths(task)), ordinal),
                )
                self._event(connection, project_id, "task_queued", {"task_key": task["task_key"]},
                            run_id=run_id, task_id=task_id)
            connection.executemany(
                "INSERT INTO dependencies (task_id, predecessor) VALUES (?, ?)",
                [
                    (task_ids[task["task_key"]], task_ids[predecessor])
                    for task in ordered
                    for predecessor in dict.fromkeys(task.get("depends_on", []))
                ],
            )
            return {"run_id": run_id, "task_ids": task_ids, "status": "queued", "replayed": False}

    @staticmethod
    def _task(connection: sqlite3.Connection, project_id: str, task_id: str) -> sqlite3.Row:
        row = connection.execute(
            TASK_SELECT + " WHERE r.project_id = ? AND t.task_id = ?", (project_id, task_id),
        ).fetchone()
        if row is None:
            raise HarnessError("NOT_FOUND", "Task not found")
        return row

    @staticmethod
    def _attempt(connection: sqlite3.Connection, attempt_id: str) -> sqlite3.Row:
        row = connection.execute(ATTEMPT_SELECT + " WHERE a.attempt_id = ?", (attempt_id,)).fetchone()
        if row is None:
            raise HarnessError("NOT_FOUND", "Attempt not found")
        return row

    @staticmethod
    def _active_attempt(
        connection: sqlite3.Connection, attempt_id: str, states: tuple[str, ...],
    ) -> sqlite3.Row:
        row = Store._attempt(connection, attempt_id)
        if (
            row["current_attempt_id"] != attempt_id
            or row["lease_until"] is None
            or row["lease_until"] <= time.time()
            or row["state"] not in states
            or row["state"] != row["status"]
        ):
            raise HarnessError("STALE_ATTEMPT", "The operation requires the current active lease")
        return row

    def _dependencies(self, connection: sqlite3.Connection, task_id: str) -> list[dict]:
        rows = connection.execute(
            """WITH RECURSIVE predecessors(id) AS (
                   SELECT predecessor FROM dependencies WHERE task_id = ?
                   UNION
                   SELECT d.predecessor FROM dependencies AS d JOIN predecessors AS p ON d.task_id = p.id
               )
               SELECT t.task_id, t.task_key, t.status, a.attempt_id, a.evidence, r.project_id
               FROM predecessors AS p JOIN tasks AS t ON p.id = t.task_id
               JOIN runs AS r USING (run_id) LEFT JOIN attempts AS a ON a.attempt_id = t.current_attempt_id
               ORDER BY t.ordinal""",
            (task_id,),
        )
        dependencies = []
        for row in rows:
            if row["status"] != "accepted":
                continue
            evidence = self._read_data(row["project_id"], row["evidence"])
            if evidence is None:
                raise HarnessError("DATABASE_SCHEMA", "An accepted predecessor has no evidence")
            dependencies.append({
                "task_id": row["task_id"],
                "task_key": row["task_key"],
                "attempt_id": row["attempt_id"],
                "base_commit": evidence["base_commit"],
                "patch_sha256": evidence["patch_sha256"],
                "evidence": evidence,
            })
        return dependencies

    def _job(
        self, connection: sqlite3.Connection, attempt: sqlite3.Row, dependencies: list[dict] | None = None,
    ) -> Job:
        project_id = attempt["project_id"]
        if dependencies is None:
            dependencies = self._dependencies(connection, attempt["task_id"])
        return {
            key: attempt[key]
            for key in (
                "project_id", "run_id", "task_id", "attempt_id", "task_key", "provider", "workers",
                "base_commit", "input_sha256", "generation", "revision", "previous_attempt_id",
                "resumed_from_attempt_id", "revision_feedback", "lease_until", "created_at",
                "sent_at", "response_at", "finished_at", "network_retry",
            )
        } | {
            "task": json.loads(attempt["spec"]),
            "dependencies": dependencies,
            "stage": "validate" if attempt["response"] is not None else "generate",
            "response": self._read_data(project_id, attempt["response"]),
        }

    def _transition(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        status: str,
        *,
        reason: str | None = None,
        attempt_id: str | None = None,
        kind: str | None = None,
    ) -> None:
        if status not in TRANSITIONS[row["status"]]:
            raise HarnessError("INVALID_STATE", f"Cannot move from {row['status']} to {status}")
        connection.execute("UPDATE tasks SET status = ?, reason = ? WHERE task_id = ?",
                           (status, reason, row["task_id"]))
        self._event(
            connection, row["project_id"], kind or f"task_{status}",
            {"status": status, "reason": reason}, run_id=row["run_id"], task_id=row["task_id"],
            attempt_id=attempt_id or row["current_attempt_id"],
        )

    def _block_dependents(self, connection: sqlite3.Connection, task: sqlite3.Row) -> None:
        rows = connection.execute(
            """WITH RECURSIVE successors(id) AS (
                   SELECT task_id FROM dependencies WHERE predecessor = ?
                   UNION
                   SELECT d.task_id FROM dependencies AS d JOIN successors AS s ON d.predecessor = s.id
               )
            """ + TASK_SELECT + """
               JOIN successors AS s ON t.task_id = s.id
               WHERE t.status IN ('queued', 'revision_requested')
                  OR (? AND t.status = 'blocked' AND t.reason = 'dependency_blocked') ORDER BY t.ordinal
            """,
            (task["task_id"], task["status"] in TERMINAL),
        ).fetchall()
        reason = "dependency_" + task["status"]
        for row in rows:
            self._transition(connection, row, "blocked", reason=reason)

    def _quarantine(self, connection: sqlite3.Connection, row: sqlite3.Row) -> None:
        if row["current_attempt_id"]:
            connection.execute(
                """UPDATE attempts SET state='blocked', reason='ARTIFACT_CORRUPT', lease_until=NULL
                   WHERE attempt_id=? AND state IN ('review_pending','validating')""",
                (row["current_attempt_id"],),
            )
        self._transition(connection, row, "blocked", reason="ARTIFACT_CORRUPT")
        self._block_dependents(connection, self._task(connection, row["project_id"], row["task_id"]))

    def quarantine_review(self, project_id: str, task_id: str, attempt_id: str) -> None:
        with self.transaction() as con:
            row = self._task(con, project_id, task_id)
            if row["status"] == "review_pending" and row["current_attempt_id"] == attempt_id:
                self._quarantine(con, row)

    def _new_attempt(self, connection: sqlite3.Connection, task: sqlite3.Row, seconds: float) -> Job:
        generation = task["generation"] + 1
        attempt_id = _id("attempt")
        now = time.time()
        dependencies = self._dependencies(connection, task["task_id"])
        task_spec = json.loads(task["spec"])
        resumed = (
            self._attempt(connection, task["current_attempt_id"])
            if task["status"] == "validating" else None
        )
        if resumed is not None:
            connection.execute(
                "UPDATE attempts SET state = 'superseded', finished_at = ? WHERE attempt_id = ?",
                (now, resumed["attempt_id"]),
            )
        state = "validating" if resumed is not None else "running"
        digest = resumed["input_sha256"] if resumed is not None else _hash({
            "base_commit": task["base_commit"], "task": task_spec,
            "dependencies": [(dependency["task_id"], dependency["patch_sha256"]) for dependency in dependencies],
            "revision_feedback": task["revision_feedback"],
        })
        connection.execute(
            """INSERT INTO attempts (
                   attempt_id, task_id, generation, revision, state, input_sha256, previous_attempt_id,
                   resumed_from_attempt_id, revision_feedback, created_at, lease_until, response, response_at,
                   network_retry
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                attempt_id, task["task_id"], generation, task["revision"], state, digest,
                task["previous_attempt_id"], resumed["attempt_id"] if resumed is not None else None,
                task["revision_feedback"], now, now + seconds,
                resumed["response"] if resumed is not None else None,
                resumed["response_at"] if resumed is not None else None,
                task["network_retry"],
            ),
        )
        connection.execute(
            "UPDATE tasks SET generation = ?, current_attempt_id = ?, retry_not_before = NULL WHERE task_id = ?",
            (generation, attempt_id, task["task_id"]),
        )
        if resumed is None:
            self._transition(connection, task, "running", attempt_id=attempt_id)
        return self._job(connection, self._attempt(connection, attempt_id), dependencies)

    def claim(
        self, *, limit: int = 5, lease_seconds: float = 60, reserve: Callback | None = None,
        eligible: Callable[[sqlite3.Connection, sqlite3.Row], bool] | None = None,
    ) -> Job | None:
        """Claim one eligible task and reserve its budget in the same transaction."""
        _lease_duration(lease_seconds)
        if type(limit) is not int or not 1 <= limit <= MAX_WORKERS:
            raise HarnessError("INVALID_WORKERS", "Worker limit must be between 1 and 30")
        with self.transaction() as connection:
            active = connection.execute(
                """SELECT t.run_id, r.project_id, t.write_paths
                   FROM attempts AS a JOIN tasks AS t ON t.current_attempt_id = a.attempt_id
                   JOIN runs AS r USING (run_id)
                   WHERE a.lease_until IS NOT NULL AND a.state IN ('running', 'validating')"""
            ).fetchall()
            if len(active) >= limit:
                return None
            by_run: dict[str, int] = defaultdict(int)
            by_project: dict[str, int] = defaultdict(int)
            locks: dict[str, list[str]] = defaultdict(list)
            for row in active:
                by_run[row["run_id"]] += 1
                by_project[row["project_id"]] += 1
                locks[row["project_id"]].extend(json.loads(row["write_paths"]))
            candidates = connection.execute(
                TASK_SELECT + """
                JOIN projects AS p USING (project_id)
                LEFT JOIN attempts AS a ON a.attempt_id = t.current_attempt_id
                WHERE (t.status IN ('queued', 'revision_requested')
                       OR (t.status = 'validating' AND a.lease_until IS NULL))
                  AND (t.retry_not_before IS NULL OR t.retry_not_before <= ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM dependencies AS d JOIN tasks AS predecessor ON predecessor.task_id = d.predecessor
                      WHERE d.task_id = t.task_id AND predecessor.status != 'accepted'
                  )
                ORDER BY p.last_claimed, (t.status != 'validating'), r.created_at, t.ordinal, t.task_id
                """,
                (time.time(),),
            ).fetchall()
            for task in candidates:
                project_id, run_id = task["project_id"], task["run_id"]
                if by_run[run_id] >= task["workers"] or _overlap(json.loads(task["write_paths"]), locks[project_id]):
                    continue
                if eligible is not None and not eligible(connection, task):
                    continue
                connection.execute("SAVEPOINT candidate")
                try:
                    job = self._new_attempt(connection, task, lease_seconds)
                except HarnessError as exc:
                    if exc.code not in {"ARTIFACT_CORRUPT", "UNSAFE_PATH"}:
                        raise
                    connection.execute("ROLLBACK TO candidate")
                    connection.execute("RELEASE candidate")
                    self._quarantine(connection, task)
                    continue
                if reserve is not None and job["stage"] == "generate":
                    try:
                        reserve(connection, job)
                    except HarnessError as exc:
                        connection.execute("ROLLBACK TO candidate")
                        connection.execute("RELEASE candidate")
                        self._transition(connection, task, "blocked", reason=exc.code)
                        self._block_dependents(connection, self._task(connection, project_id, task["task_id"]))
                        continue
                connection.execute("RELEASE candidate")
                cursor = self._event(
                    connection, project_id, "attempt_claimed",
                    {"stage": job["stage"], "global_active": len(active) + 1, "project_active": by_project[project_id] + 1,
                     "run_active": by_run[run_id] + 1},
                    run_id=run_id, task_id=task["task_id"], attempt_id=job["attempt_id"],
                )
                connection.execute("UPDATE projects SET last_claimed = ? WHERE project_id = ?", (cursor, project_id))
                return job
            return None

    def heartbeat(self, attempt_id: str, lease_seconds: float = 60) -> dict:
        _lease_duration(lease_seconds)
        with self.transaction() as connection:
            self._active_attempt(connection, attempt_id, ("running", "validating"))
            until = time.time() + lease_seconds
            connection.execute("UPDATE attempts SET lease_until = ? WHERE attempt_id = ?", (until, attempt_id))
            return {"attempt_id": attempt_id, "lease_until": until}

    def sent(self, attempt_id: str, *, reserve: Callback | None = None) -> dict:
        """Record the send intent before transferring control to the provider."""
        with self.transaction() as connection:
            row = self._active_attempt(connection, attempt_id, ("running",))
            if row["sent_at"] is not None:
                raise HarnessError("INVALID_STATE", "A send intent is already recorded for this attempt")
            if reserve is not None:
                reserve(connection, self._job(connection, row))
            now = time.time()
            connection.execute("UPDATE attempts SET sent_at = ? WHERE attempt_id = ?", (now, attempt_id))
            self._event(
                connection, row["project_id"], "attempt_sent", {}, run_id=row["run_id"],
                task_id=row["task_id"], attempt_id=attempt_id,
            )
            return {"attempt_id": attempt_id, "sent_at": now}

    def save_response(self, attempt_id: str, response: dict, *, settle: Callback | None = None,
                      replay: bool = False) -> dict:
        with self.transaction() as connection:
            row = self._active_attempt(connection, attempt_id, ("running",))
            if replay:
                match = connection.execute(
                    """SELECT 1 FROM linked_tasks WHERE run_id=? AND task_key=?
                       AND source_attempt_id=? AND reuse=1""",
                    (row["run_id"], row["task_key"], response.get("source_attempt_id")),
                ).fetchone()
                if not match or row["sent_at"] is not None or settle is not None:
                    raise HarnessError("INVALID_STATE", "A local replay must be linked to a saved proposal")
            elif row["provider"] != "mock" and row["sent_at"] is None:
                raise HarnessError("INVALID_STATE", "A live response requires a recorded send intent")
            if settle is not None:
                settle(connection, self._job(connection, row))
            now = time.time()
            connection.execute(
                "UPDATE attempts SET state = 'validating', response = ?, response_at = ? WHERE attempt_id = ?",
                (self._store_data(row["project_id"], response), now, attempt_id),
            )
            self._transition(connection, row, "validating", kind="response_saved")
            return {"attempt_id": attempt_id, "status": "validating", "response_at": now}

    def validated(self, attempt_id: str, evidence: dict) -> dict:
        with self.transaction() as connection:
            row = self._active_attempt(connection, attempt_id, ("validating",))
            if (
                type(evidence.get("passed")) is not bool
                or not isinstance(evidence.get("base_commit"), str)
                or not isinstance(evidence.get("patch_sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", evidence["patch_sha256"])
            ):
                raise HarnessError("INVALID_EVIDENCE", "Validation requires a base, patch SHA-256 and test outcome")
            saved = self._read_data(row["project_id"], row["response"])
            if saved is None:
                raise HarnessError("INVALID_STATE", "A validation requires a saved provider response")
            if evidence["base_commit"] != saved.get("base_commit", row["base_commit"]):
                raise HarnessError("INVALID_EVIDENCE", "The validation base does not match the run base")
            connection.execute(
                """UPDATE attempts SET state = 'review_pending', evidence = ?, lease_until = NULL,
                                       finished_at = ?, validation_base = ?, patch_sha256 = ?, passed = ?
                   WHERE attempt_id = ?""",
                (self._store_data(row["project_id"], evidence), time.time(), evidence["base_commit"],
                 evidence["patch_sha256"], evidence["passed"], attempt_id),
            )
            self._transition(connection, row, "review_pending")
            return {"attempt_id": attempt_id, "status": "review_pending", "base_commit": evidence["base_commit"],
                    "patch_sha256": evidence["patch_sha256"]}

    @staticmethod
    def _dependencies_accepted(connection: sqlite3.Connection, task_id: str) -> bool:
        return connection.execute(
            """SELECT 1 FROM dependencies AS d JOIN tasks AS t ON d.predecessor = t.task_id
               WHERE d.task_id = ? AND t.status != 'accepted' LIMIT 1""",
            (task_id,),
        ).fetchone() is None

    def _reopen_successors(self, connection: sqlite3.Connection, task_id: str) -> None:
        successors = connection.execute(
            TASK_SELECT + """
            JOIN dependencies AS d ON d.task_id = t.task_id
            WHERE d.predecessor = ? AND t.status = 'blocked' AND t.reason = 'dependency_blocked'
            """,
            (task_id,),
        ).fetchall()
        for task in successors:
            if self._dependencies_accepted(connection, task["task_id"]):
                state = "revision_requested" if task["revision"] else "queued"
                self._transition(connection, task, state)

    def review(
        self, project_id: str, task_id: str, decision: dict, *,
        source: str = "advisory", idempotency_key: str | None = None,
        accepted: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> dict:
        if source not in {"advisory", "mock", "owner", "independent"}:
            raise HarnessError("INVALID_REVIEW", "Unknown review source")
        verdict = decision.get("verdict")
        if verdict not in {"approve", "revise", "escalate"}:
            raise HarnessError("INVALID_REVIEW", "The verdict must be approve, revise or escalate")
        request_sha256 = _hash({"task_id": task_id, "decision": decision, "source": source})
        with self.transaction() as connection:
            task = self._task(connection, project_id, task_id)
            if idempotency_key is not None:
                cached = connection.execute(
                    """SELECT request_sha256, response FROM review_receipts
                       WHERE project_id = ? AND idempotency_key = ?""",
                    (project_id, idempotency_key),
                ).fetchone()
                if cached is not None:
                    if cached["request_sha256"] != request_sha256:
                        raise HarnessError("IDEMPOTENCY_CONFLICT", "The review key is bound to another decision")
                    return json.loads(cached["response"]) | {"replayed": True}
            attempt_id = task["current_attempt_id"]
            if attempt_id is None:
                raise HarnessError("INVALID_STATE", "A review requires a validated attempt")
            attempt = self._attempt(connection, attempt_id)
            if (
                attempt["patch_sha256"] is None
                or decision.get("patch_sha256") != attempt["patch_sha256"]
                or decision.get("base_commit") != attempt["validation_base"]
                or decision.get("attempt_id", attempt_id) != attempt_id
            ):
                raise HarnessError("STALE_REVIEW", "The decision does not match the current patch and base")
            if task["status"] != "review_pending":
                raise HarnessError("INVALID_STATE", "The task is not awaiting review")
            if source == "mock" and task["provider"] != "mock":
                raise HarnessError("INVALID_REVIEW", "A mock review requires a mock run")
            if verdict == "approve" and not attempt["passed"]:
                raise HarnessError("CHECKS_FAILED", "Acceptance requires passing local checks")
            review_id = _id("review")
            now = time.time()
            connection.execute(
                """INSERT INTO reviews (review_id, attempt_id, source, verdict, decision, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (review_id, attempt_id, source, verdict, _json(decision), now),
            )
            spec = json.loads(task["spec"])
            required = spec.get("risk") in {"high", "critical", "security"} or spec.get("independent_review") is True
            new_status, reason = "review_pending", None
            if verdict == "approve":
                if not required or source in {"owner", "independent"}:
                    new_status = "accepted"
            elif verdict == "revise" and task["revision"] < MAX_REVISIONS:
                new_status = "revision_requested"
                connection.execute(
                    """UPDATE tasks SET revision = revision + 1, revision_feedback = ?, previous_attempt_id = ?,
                                        network_retry = 0, retry_not_before = NULL
                       WHERE task_id = ?""",
                    (_json(decision.get("findings", decision.get("notes", []))), attempt_id, task_id),
                )
            else:
                new_status = "blocked"
                reason = "revision_limit" if verdict == "revise" else "escalated"
            self._event(
                connection, project_id, "review_recorded",
                {"review_id": review_id, "verdict": verdict, "source": source, "status": new_status},
                run_id=task["run_id"], task_id=task_id, attempt_id=attempt_id,
            )
            if new_status != task["status"]:
                connection.execute("UPDATE attempts SET state = ?, reason = ? WHERE attempt_id = ?",
                                   (new_status, reason, attempt_id))
                self._transition(connection, task, new_status, reason=reason)
            if new_status == "accepted":
                if accepted is not None:
                    accepted(connection, attempt_id)
                self._reopen_successors(connection, task_id)
            elif new_status == "blocked":
                self._block_dependents(connection, self._task(connection, project_id, task_id))
            result = {
                "review_id": review_id, "project_id": project_id, "run_id": task["run_id"],
                "task_id": task_id, "attempt_id": attempt_id, "status": new_status,
                "reason": reason, "source": source, "verdict": verdict,
                "remaining_checks": ["independent_review"] if new_status == "review_pending" else [],
                "replayed": False,
            }
            if idempotency_key is not None:
                connection.execute(
                    """INSERT INTO review_receipts (project_id, idempotency_key, request_sha256, response)
                       VALUES (?, ?, ?, ?)""",
                    (project_id, idempotency_key, request_sha256, _json(result)),
                )
            return result

    @staticmethod
    def _billing_outcome(attempt: sqlite3.Row) -> str:
        if attempt["provider"] not in {"mock", "replay"} and attempt["sent_at"] is not None:
            return "usage_unknown"
        return "released"

    def block(
        self, attempt_id: str, reason: str, *, settle: OutcomeCallback | None = None, failed: bool = False,
    ) -> dict:
        with self.transaction() as connection:
            row = self._active_attempt(connection, attempt_id, ("running", "validating"))
            if settle is not None and row["response"] is None:
                settle(connection, self._job(connection, row, dependencies=[]), self._billing_outcome(row))
            status = "failed" if failed and reason != "usage_unknown" else "blocked"
            connection.execute(
                "UPDATE attempts SET state = ?, reason = ?, lease_until = NULL, finished_at = ? WHERE attempt_id = ?",
                (status, reason, time.time(), attempt_id),
            )
            self._transition(connection, row, status, reason=reason)
            self._block_dependents(connection, self._task(connection, row["project_id"], row["task_id"]))
            return {"task_id": row["task_id"], "attempt_id": attempt_id, "status": status, "reason": reason}

    def release_mock(self, attempt_id: str) -> None:
        """Return a stopped, incomplete mock barrier to the queue without a network retry."""
        with self.transaction() as connection:
            row = self._active_attempt(connection, attempt_id, ("running",))
            if row["provider"] != "mock" or row["sent_at"] is not None or row["response"] is not None:
                raise HarnessError("INVALID_STATE", "Only an unsent mock attempt may be returned")
            connection.execute(
                """UPDATE attempts SET state='postponed', reason='dispatcher_stopped',
                   lease_until=NULL, finished_at=? WHERE attempt_id=?""", (time.time(), attempt_id),
            )
            self._transition(connection, row, "queued", reason="dispatcher_stopped", kind="attempt_postponed")

    def postpone(
        self, attempt_id: str, reason: str, delay: float, *, settle: OutcomeCallback | None = None,
        shared_pause: bool = False,
    ) -> dict:
        """Release a failed send or yield an unsent job during a provider-wide pause."""
        if not math.isfinite(delay) or not 0 <= delay <= 86400:
            raise HarnessError("INVALID_RETRY", "A retry delay must fit within 24 hours")
        with self.transaction() as connection:
            row = self._active_attempt(connection, attempt_id, ("running",))
            if shared_pause and (row["sent_at"] is not None or settle is not None or reason != "provider_cooldown"):
                raise HarnessError("INVALID_RETRY", "Only an unsent job can yield to a shared cooldown")
            network_retry = row["network_retry"] + (0 if shared_pause else 1)
            if network_retry > MAX_NETWORK_RETRIES:
                raise HarnessError("RETRY_LIMIT", "The network retry limit is exhausted")
            if settle is not None:
                settle(connection, self._job(connection, row), "released")
            now = time.time()
            until = now + delay
            connection.execute(
                """UPDATE attempts SET state = 'postponed', reason = ?, lease_until = NULL, finished_at = ?
                   WHERE attempt_id = ?""",
                (reason, now, attempt_id),
            )
            connection.execute(
                "UPDATE tasks SET retry_not_before = ?, network_retry = ? WHERE task_id = ?",
                (until, network_retry, row["task_id"]),
            )
            self._transition(connection, row, "queued", reason=reason, kind="attempt_postponed")
            return {"task_id": row["task_id"], "attempt_id": attempt_id, "status": "queued", "reason": reason,
                    "retry_not_before": until, "network_retry": network_retry}

    def cancel(
        self, project_id: str, task_id: str, reason: str, *, settle: OutcomeCallback | None = None,
    ) -> dict:
        with self.transaction() as connection:
            task = self._task(connection, project_id, task_id)
            attempt_id = task["current_attempt_id"]
            result = {"task_id": task_id, "attempt_id": attempt_id, "run_id": task["run_id"]}
            if task["status"] in TERMINAL:
                return result | {"status": task["status"], "reason": task["reason"], "already_finished": True}
            if attempt_id is not None and task["status"] != "revision_requested":
                attempt = self._attempt(connection, attempt_id)
                if settle is not None and attempt["state"] == "running" and attempt["response"] is None:
                    settle(connection, self._job(connection, attempt, dependencies=[]), self._billing_outcome(attempt))
                connection.execute(
                    """UPDATE attempts SET state = 'cancelled', reason = ?, lease_until = NULL, finished_at = ?
                       WHERE attempt_id = ? AND state IN ('running', 'validating', 'review_pending')""",
                    (reason, time.time(), attempt_id),
                )
            self._transition(connection, task, "cancelled", reason=reason)
            self._block_dependents(connection, self._task(connection, project_id, task_id))
            return result | {"status": "cancelled", "reason": reason, "already_finished": False}

    def resume(self, project_id: str, run_id: str, *, can_retry: RetryCheck | None = None) -> dict:
        with self.transaction() as connection:
            self._require_run(connection, project_id, run_id)
            blocked = connection.execute(
                TASK_SELECT + " WHERE t.run_id = ? AND t.status = 'blocked' ORDER BY t.ordinal", (run_id,),
            ).fetchall()
            resumed = []
            for task in blocked:
                if not self._dependencies_accepted(connection, task["task_id"]):
                    continue
                attempt_id = task["current_attempt_id"]
                attempt = self._attempt(connection, attempt_id) if attempt_id is not None else None
                reason = task["reason"]
                if reason in {"provider_http_400", "NEEDS_CONTEXT", "BLOCKED", "STALE_CONTENT", "ARTIFACT_CORRUPT",
                              "NEW_PLAN_REQUIRED", "CONSENT_REUSED"}:
                    # The immutable input cannot be fixed by retrying the same attempt.
                    continue
                if reason == "usage_unknown" and (
                    can_retry is None or attempt is None or not can_retry(connection, self._job(connection, attempt))
                ):
                    continue
                state = "revision_requested" if task["revision"] else "queued"
                if reason in {"escalated", "revision_limit"} and attempt is not None and attempt["evidence"] is not None:
                    state = "review_pending"
                elif attempt is not None and attempt["response"] is not None and attempt["evidence"] is None:
                    state = "validating"
                if state in {"review_pending", "validating"}:
                    connection.execute(
                        "UPDATE attempts SET state = ?, reason = NULL, lease_until = NULL WHERE attempt_id = ?",
                        (state, attempt_id),
                    )
                self._transition(connection, task, state, kind="task_resumed")
                resumed.append(task["task_id"])
            run = self._run(connection, project_id, run_id)
            return {"run_id": run_id, "status": run["status"], "resumed": resumed, "resumed_count": len(resumed)}

    def recover(
        self, *, force: bool = False, settle: OutcomeCallback | None = None,
        resolve_release: Callable[[sqlite3.Connection, Job], tuple[str, float | None] | None] | None = None,
    ) -> dict:
        """Recover abandoned leases and incorporate durable proof of a rejected send.

        A trusted resolver may return the failure code and an optional retry deadline
        only once the provider's refusal and the reserve's release are recorded.
        Force requires exclusive dispatcher ownership.
        """
        outcome: dict[str, Any] = {"requeued": 0, "validating": 0, "usage_unknown": 0, "attempts": []}
        with self.transaction() as connection:
            now = time.time()
            rows = connection.execute(
                ATTEMPT_SELECT + """
                WHERE a.attempt_id = t.current_attempt_id AND (
                    (a.state IN ('running', 'validating') AND a.lease_until IS NOT NULL
                     AND (? OR a.lease_until <= ?))
                    OR (? AND t.status = 'blocked' AND t.reason = 'usage_unknown'
                        AND a.state = 'blocked' AND a.reason = 'usage_unknown' AND a.response IS NULL)
                )
                ORDER BY a.created_at
                """,
                (force, now, resolve_release is not None),
            ).fetchall()
            for row in rows:
                attempt_id = row["attempt_id"]
                if row["response"] is not None:
                    outcome["attempts"].append(attempt_id)
                    connection.execute("UPDATE attempts SET lease_until = NULL WHERE attempt_id = ?", (attempt_id,))
                    self._event(
                        connection, row["project_id"], "validation_recovered", {},
                        run_id=row["run_id"], task_id=row["task_id"], attempt_id=attempt_id,
                    )
                    outcome["validating"] += 1
                    continue
                billing = self._billing_outcome(row)
                release = None
                if billing == "usage_unknown" and resolve_release is not None:
                    release = resolve_release(connection, self._job(connection, row, dependencies=[]))
                if row["status"] == "blocked" and release is None:
                    # The expiry was already processed and the uncertainty is unresolved.
                    continue
                outcome["attempts"].append(attempt_id)
                if settle is not None and release is None:
                    settle(connection, self._job(connection, row, dependencies=[]), billing)
                uncertain = billing == "usage_unknown" and release is None
                reason = "usage_unknown" if uncertain else "lease_expired"
                status = "blocked" if uncertain else "queued"
                attempt_state = "blocked" if uncertain else "expired"
                if release is not None:
                    reason, deadline = release
                    if deadline is not None and math.isfinite(deadline) and row["network_retry"] < MAX_NETWORK_RETRIES:
                        connection.execute(
                            "UPDATE tasks SET retry_not_before = ?, network_retry = ? WHERE task_id = ?",
                            (deadline, row["network_retry"] + 1, row["task_id"]),
                        )
                        attempt_state = "postponed"
                    else:
                        status = attempt_state = "blocked"
                connection.execute(
                    """UPDATE attempts SET state = ?, reason = ?, lease_until = NULL, finished_at = ?
                       WHERE attempt_id = ?""",
                    (attempt_state, reason, now, attempt_id),
                )
                self._transition(connection, row, status, reason=reason, kind="attempt_recovered")
                if status == "blocked":
                    self._block_dependents(connection, self._task(connection, row["project_id"], row["task_id"]))
                if uncertain:
                    outcome["usage_unknown"] += 1
                elif status == "queued":
                    outcome["requeued"] += 1
        return outcome

    @staticmethod
    def _require_run(connection: sqlite3.Connection, project_id: str, run_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM runs WHERE project_id = ? AND run_id = ?", (project_id, run_id),
        ).fetchone()
        if row is None:
            raise HarnessError("NOT_FOUND", "Run not found")
        return row

    @staticmethod
    def _counts(tasks: list[dict]) -> dict[str, int]:
        counters: dict[str, int] = defaultdict(int)
        for task in tasks:
            counters[task["status"]] += 1
        return dict(counters)

    @staticmethod
    def _summaries(
        connection: sqlite3.Connection, project_id: str, run_id: str | None,
    ) -> list[dict]:
        rows = connection.execute(
            """SELECT t.task_id, t.task_key, t.run_id, t.status, t.reason, t.revision, t.generation,
                      a.attempt_id, a.state AS attempt_status, a.lease_until, a.sent_at, a.response_at,
                      a.created_at AS started_at, a.finished_at, a.patch_sha256, a.passed,
                      COALESCE(a.validation_base, r.base_commit) AS base_commit, r.provider, r.project_id,
                      t.retry_not_before, t.network_retry,
                      EXISTS (SELECT 1 FROM dependencies AS d JOIN tasks AS p ON d.predecessor = p.task_id
                              WHERE d.task_id = t.task_id AND p.status != 'accepted') AS pending_dependencies
               FROM tasks AS t JOIN runs AS r USING (run_id)
               LEFT JOIN attempts AS a ON a.attempt_id = t.current_attempt_id
               WHERE r.project_id = ? AND (? IS NULL OR t.run_id = ?)
               ORDER BY r.created_at, t.ordinal, t.task_id""",
            (project_id, run_id, run_id),
        ).fetchall()
        now = time.time()
        tasks = []
        for row in rows:
            summary = dict(row)
            summary["passed"] = None if row["passed"] is None else bool(row["passed"])
            waiting = row["reason"]
            if row["status"] in ("queued", "revision_requested"):
                backoff = row["retry_not_before"]
                if backoff is not None and backoff > now:
                    waiting = row["reason"] or "provider_backoff"
                elif row["pending_dependencies"]:
                    waiting = "dependency_pending"
                else:
                    waiting = "worker_slot"
            summary.pop("pending_dependencies")
            summary["waiting_reason"] = waiting
            tasks.append(summary)
        return tasks

    def _run(self, connection: sqlite3.Connection, project_id: str, run_id: str) -> dict:
        row = self._require_run(connection, project_id, run_id)
        tasks = self._summaries(connection, project_id, run_id)
        counts = self._counts(tasks)
        run = {key: row[key] for key in ("run_id", "project_id", "base_commit", "provider", "workers", "created_at")}
        return run | {
            "status": _run_status(tasks, counts), "counts": counts, "tasks": tasks,
            "task_ids": {task["task_key"]: task["task_id"] for task in tasks},
        }

    def run(self, project_id: str, run_id: str) -> dict:
        with self._session() as connection:
            return self._run(connection, project_id, run_id)

    def context_job(self, project_id: str, task_id: str) -> dict:
        """Resolve only approved ancestors for a local owner preview."""
        with self._session() as connection:
            row = self._task(connection, project_id, task_id)
            if not self._dependencies_accepted(connection, task_id):
                raise HarnessError("DEPENDENCY_PENDING", "Wait for accepted inputs before preview")
            return {"task": json.loads(row["spec"]), "base_commit": row["base_commit"],
                    "revision_feedback": row["revision_feedback"],
                    "dependencies": self._dependencies(connection, task_id)}

    def status(self, project_id: str, run_id: str | None = None) -> dict:
        with self._session() as connection:
            project = self._project(connection, project_id)
            if run_id is not None:
                self._require_run(connection, project_id, run_id)
            tasks = self._summaries(connection, project_id, run_id)
            counts = self._counts(tasks)
            active = [task for task in tasks if task["lease_until"] is not None]
            grouped: dict[str, list[dict]] = defaultdict(list)
            for task in tasks:
                grouped[task["run_id"]].append(task)
            runs = [
                dict(row) | {"status": _run_status(grouped[row["run_id"]], self._counts(grouped[row["run_id"]]))}
                for row in connection.execute(
                    """SELECT run_id, base_commit, provider, workers, created_at FROM runs
                       WHERE project_id = ? AND (? IS NULL OR run_id = ?) ORDER BY created_at, run_id""",
                    (project_id, run_id, run_id),
                )
            ]
            cursor, peak = connection.execute(
                """SELECT COALESCE(MAX(cursor), 0),
                          COALESCE(MAX(CASE WHEN type = 'attempt_claimed' THEN json_extract(data, ?) END), 0)
                   FROM events WHERE project_id = ? AND (? IS NULL OR run_id = ?)""",
                ("$.run_active" if run_id is not None else "$.project_active", project_id, run_id, run_id),
            ).fetchone()
            return {
                "project_id": project_id, "project": project, "run_id": run_id,
                "status": _run_status(tasks, counts) if tasks else "idle", "tasks": tasks,
                "runs": runs, "counts": counts, "active": len(active), "active_attempts": active,
                "http_active": sum(task["sent_at"] is not None and task["response_at"] is None for task in active),
                "peak": peak, "latest_cursor": cursor,
            }

    def events(
        self, project_id: str, run_id: str | None = None, cursor: int = 0, limit: int = 100,
    ) -> dict:
        if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise HarnessError("INVALID_CURSOR", "Invalid event cursor or page limit")
        with self._session() as connection:
            self._project(connection, project_id)
            if run_id is not None:
                self._require_run(connection, project_id, run_id)
            rows = connection.execute(
                """SELECT cursor, project_id, run_id, task_id, attempt_id, type, data, created_at
                   FROM events WHERE project_id = ? AND (? IS NULL OR run_id = ?) AND cursor > ?
                   ORDER BY cursor LIMIT ?""",
                (project_id, run_id, run_id, cursor, limit + 1),
            ).fetchall()
            entries = [dict(row) | {"data": json.loads(row["data"])} for row in rows[:limit]]
            more = len(rows) > limit
            tasks = self._summaries(connection, project_id, run_id)
            counts = self._counts(tasks)
            return {
                "events": entries, "next_cursor": entries[-1]["cursor"] if entries else cursor, "has_more": more,
                "done": not more and bool(counts) and _run_status(tasks, counts) in TERMINAL | {"partial"},
            }

    def _result(
        self, connection: sqlite3.Connection, task: sqlite3.Row, attempt: sqlite3.Row | None,
    ) -> dict:
        result = {
            key: task[key] for key in (
                "project_id", "run_id", "task_id", "task_key", "status", "reason",
                "provider", "revision", "generation", "base_commit",
            )
        }
        result.update(
            task=json.loads(task["spec"]), attempt_id=None, attempt_status=None, response=None,
            evidence=None, patch_sha256=None, review=None, reviews=[],
        )
        result["attempt_count"] = connection.execute(
            "SELECT count(*) FROM attempts WHERE task_id = ? AND resumed_from_attempt_id IS NULL",
            (task["task_id"],),
        ).fetchone()[0]
        if attempt is None:
            return result
        result.update({
            key: attempt[key] for key in (
                "attempt_id", "generation", "revision", "patch_sha256", "input_sha256", "lease_until",
                "created_at", "sent_at", "response_at", "finished_at", "previous_attempt_id",
                "resumed_from_attempt_id", "revision_feedback", "network_retry",
            )
        })
        result.update(
            attempt_status=attempt["state"], attempt_reason=attempt["reason"],
            response=self._read_data(task["project_id"], attempt["response"]),
            evidence=self._read_data(task["project_id"], attempt["evidence"]),
            base_commit=attempt["validation_base"] or task["base_commit"],
        )
        reviews = connection.execute(
            """SELECT review_id, source, verdict, decision, created_at FROM reviews
               WHERE attempt_id = ? ORDER BY created_at, rowid""",
            (attempt["attempt_id"],),
        )
        result["reviews"] = [dict(row) | {"decision": json.loads(row["decision"])} for row in reviews]
        result["review"] = result["reviews"][-1] if result["reviews"] else None
        return result

    def result(self, project_id: str, task_id: str, attempt_id: str | None = None) -> dict:
        with self._session() as connection:
            task = self._task(connection, project_id, task_id)
            wanted = attempt_id if attempt_id is not None else task["current_attempt_id"]
            attempt = self._attempt(connection, wanted) if wanted is not None else None
            if attempt is not None and attempt["task_id"] != task_id:
                raise HarnessError("NOT_FOUND", "Attempt not found")
            return self._result(connection, task, attempt)

    def attempts(self, project_id: str, task_id: str) -> list[dict]:
        with self._session() as connection:
            task = self._task(connection, project_id, task_id)
            attempts = connection.execute(
                ATTEMPT_SELECT + " WHERE a.task_id = ? ORDER BY a.generation", (task_id,),
            ).fetchall()
            return [self._result(connection, task, attempt) for attempt in attempts]

    def resolve_project(self, *, task_id: str | None = None, run_id: str | None = None) -> str:
        if (task_id is None) == (run_id is None):
            raise HarnessError("INVALID_ID", "Specify exactly one task or run identifier")
        with self._session() as connection:
            if task_id is not None:
                row = connection.execute(
                    "SELECT r.project_id FROM tasks AS t JOIN runs AS r USING (run_id) WHERE t.task_id = ?",
                    (task_id,),
                ).fetchone()
            else:
                row = connection.execute("SELECT project_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise HarnessError("NOT_FOUND", "Task or run not found")
            return str(row["project_id"])
