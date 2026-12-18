"""The single local integrator. Never checks out, commits or merges in a user's Git tree."""

import hashlib
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path

from . import workspace
from .contracts import Obj, decode, digest, encode
from .dispatch import Dispatcher
from .errors import HarnessError
from .files import atomic_write, ensure_regular, project_dir
from .validation import check, profiles


def _hashes(files: dict[str, str]) -> dict[str, str]:
    return {path: hashlib.sha256(body.encode()).hexdigest() for path, body in files.items()}


def fresh(root: Path, base: str) -> None:
    if workspace.head(root) != base:
        raise HarnessError("STALE_BASE", "HEAD moved. Revalidate on the new base and collect fresh approvals")


class Integrator:
    def __init__(self, dispatcher: Dispatcher):
        self.engine = dispatcher
        self.store = dispatcher.store
        self.locks: defaultdict[str, threading.RLock] = defaultdict(threading.RLock)
        with self.store.transaction() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS test_runs(
                check_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts,
                created REAL NOT NULL, results TEXT NOT NULL)""")
            con.execute("""CREATE TABLE IF NOT EXISTS candidates(
                run_id TEXT PRIMARY KEY REFERENCES runs, base_commit TEXT NOT NULL,
                patch_sha256 TEXT NOT NULL, commit_id TEXT NOT NULL, created REAL NOT NULL)""")
            con.execute("""CREATE TABLE IF NOT EXISTS candidate_manifests(
                run_id TEXT PRIMARY KEY REFERENCES candidates, original TEXT NOT NULL
            )""")

    def record_checks(self, row: Obj, files: dict[str, str]) -> Obj:
        with self.engine.test_capacity:
            private = profiles.load(self.engine.home, row["project_id"], row["task"])
            outcome = check(row["task"], files, runtime=self.engine.runtime, owner_profile=private)
        check_id = "check_" + uuid.uuid4().hex
        with self.store.transaction() as con:
            con.execute("INSERT INTO test_runs VALUES(?,?,?,?)", (
                check_id, row["attempt_id"], time.time(), encode(outcome).decode(),
            ))
        return {"check_id": check_id, **outcome}

    def retest(self, row: Obj, profile: str) -> Obj:
        if profile != row["task"]["test_profile"]:
            raise HarnessError("PROFILE_DENIED", "The test profile is frozen at submission")
        evidence = row.get("evidence")
        if not evidence:
            raise HarnessError("NOT_READY", "No validated proposal is available")
        root = Path(self.store.project(row["project_id"])["root"])
        storage = self.engine.storage(row["project_id"])
        paths = row["task"]["write_paths"]
        with self.engine.git_capacity:
            files = workspace.read_snapshot(root, evidence["commit"], paths, storage=storage) if paths else {}
        if _hashes(files) != evidence["write_hashes"]:
            raise HarnessError("STALE_CONTENT", "Stored file hashes do not match the proposal")
        return self.record_checks(row, files)

    @staticmethod
    def verify_review(row: Obj) -> None:
        evidence, review = row.get("evidence"), row.get("review")
        if (row["status"] != "accepted" or not evidence or not evidence["passed"]
                or not review or review["verdict"] != "approve"):
            raise HarnessError("NOT_ACCEPTED", "All tasks require successful checks and review")
        if (review["decision"]["base_commit"] != evidence["base_commit"]
                or review["decision"]["patch_sha256"] != evidence["patch_sha256"]
                or row["patch_sha256"] != evidence["patch_sha256"]):
            raise HarnessError("STALE_REVIEW", "Approval is for a different version")
        if row["task"]["risk"] in {"high", "critical", "security"} and review["source"] not in {"owner", "independent"}:
            raise HarnessError("REVIEW_REQUIRED", "Independent review is mandatory for this task")
        actual = (hashlib.sha256(evidence["diff"].encode()).hexdigest()
                  if evidence["commit"] else digest(row["response"]["result"]))
        if actual != evidence["patch_sha256"]:
            raise HarnessError("ARTIFACT_CORRUPT", "Patch content has changed")

    def integrate(self, project_id: str, run_id: str, *, apply: bool) -> Obj:
        with self.locks[project_id], self.engine.git_capacity:
            run = self.store.run(project_id, run_id)
            root = Path(self.store.project(project_id)["root"])
            base = run["base_commit"]
            fresh(root, base)
            if run["status"] != "accepted":
                raise HarnessError("NOT_ACCEPTED", "Review or checks are outstanding")
            storage = self.engine.storage(project_id)
            rows = [self.store.result(project_id, task["task_id"]) for task in run["tasks"]]
            commits = []
            for row in rows:
                self.verify_review(row)
                evidence = row["evidence"]
                if evidence["commit"]:
                    commits.append(evidence["commit"])
            candidate = workspace.compose(root, base, commits, storage=storage)
            checks = []
            for row in rows:
                evidence = row["evidence"]
                task = row["task"]
                read = set(task["read_paths"]) - set(task["write_paths"])
                paths = sorted(read | set(task["write_paths"]))
                files = workspace.read_snapshot(root, candidate["commit"], paths, storage=storage) if paths else {}
                expected = {p: v for p, v in evidence["read_hashes"].items() if p in read}
                if _hashes(files) != expected | evidence["write_hashes"]:
                    raise HarnessError("STALE_CONTENT", "Integration changed a task input or output. Revalidate")
                written = {k: files[k] for k in task["write_paths"]}
                outcome = self.record_checks(row, written)
                if not outcome["passed"]:
                    raise HarnessError("CHECKS_FAILED", "A test failed on the composed candidate")
                checks.append({"task_id": row["task_id"], "patch_sha256": row["patch_sha256"], **outcome})
            fresh(root, base)
            report = {"run_id": run_id, "project_id": project_id, "base_commit": base,
                      "patch_sha256": candidate["patch_sha256"], "checks": checks,
                      "files": [p for row in rows for p in row["task"]["write_paths"]],
                      "bytes": len(candidate["diff"].encode()), "applied": apply, "merged": False}
            if not apply:
                return report
            target = project_dir(self.engine.home, project_id) / run_id
            path = target / "candidate.patch"
            manifest = target / "candidate.json"
            ensure_regular(path)
            ensure_regular(manifest)
            if path.exists() and (path.stat().st_size != report["bytes"]
                                  or hashlib.sha256(path.read_bytes()).hexdigest() != report["patch_sha256"]):
                raise HarnessError("CANDIDATE_CONFLICT", "An existing candidate file was edited locally")
            if manifest.exists() and manifest.stat().st_size > 512 * 1024:
                raise HarnessError("CANDIDATE_CONFLICT", "The saved manifest is too large")
            saved = manifest.read_bytes() if manifest.exists() else None
            with self.store.transaction() as con:
                prior = con.execute("SELECT * FROM candidates WHERE run_id=?", (run_id,)).fetchone()
                if prior and (prior["base_commit"], prior["patch_sha256"]) != (base, candidate["patch_sha256"]):
                    raise HarnessError("CANDIDATE_CONFLICT", "Another candidate exists for this run")
                if not prior:
                    con.execute("INSERT INTO candidates VALUES(?,?,?,?,?)",
                                (run_id, base, candidate["patch_sha256"], candidate["commit"], time.time()))
                    self.store._event(con, project_id, "candidate_prepared", {"sha256": candidate["patch_sha256"]},
                                      run_id=run_id)
                original = con.execute("SELECT original FROM candidate_manifests WHERE run_id=?", (run_id,)).fetchone()
                if original:
                    trusted = decode(original[0])
                    if any(trusted.get(k) != v for k, v in report.items() if k != "checks"):
                        raise HarnessError("CANDIDATE_CONFLICT", "Saved candidate metadata differs")
                    report = trusted
                else:
                    con.execute("INSERT INTO candidate_manifests VALUES(?,?)", (run_id, encode(report).decode()))
                if saved is not None and saved != encode(report) + b"\n":
                    raise HarnessError("CANDIDATE_CONFLICT", "The saved manifest differs from the verified checks")
            # If a process died after committing metadata, retry publishes only the identical artifact.
            fresh(root, base)
            if not path.exists():
                atomic_write(path, candidate["diff"])
            if not manifest.exists():
                atomic_write(manifest, encode(report) + b"\n")
            if manifest.read_bytes() != encode(report) + b"\n" or path.read_bytes() != candidate["diff"].encode():
                raise HarnessError("CANDIDATE_CONFLICT", "Local candidate publication could not be verified")
            return {**report, "path": str(path), "manifest": str(manifest), "replayed": bool(prior)}
