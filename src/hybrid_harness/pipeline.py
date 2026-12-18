"""Materialize only accepted dependencies and check independently authored evidence."""

import hashlib
from pathlib import Path
from typing import Any

from . import workspace
from .contracts import Obj, as_batch, digest, validate
from .errors import HarnessError
from .orchestration.store import _ordered_tasks
from .validation import check, screen, supported


def validate_batch(payload: Obj) -> Obj:
    batch = as_batch(payload)
    _ordered_tasks(batch["tasks"])
    seen: set[str] = set()
    for task in batch["tasks"]:
        if task["idempotency_key"] in seen:
            raise HarnessError("DUPLICATE_KEY", "Task idempotency keys must be distinct")
        seen.add(task["idempotency_key"])
        paths = list(dict.fromkeys(task["read_paths"] + task["write_paths"]))
        if workspace.path_set(paths) != set(paths):
            raise HarnessError("PATH_CONFLICT", "Use canonical NFC spelling of each path")
        if (task["kind"] == "analysis") != (not task["write_paths"]):
            raise HarnessError("PATCH_SCOPE", "Analysis requires no writes, editing needs write grants")
        if not supported(task["test_profile"]):
            raise HarnessError("PROFILE_DENIED", "Unknown built-in acceptance profile")
    grants = list(dict.fromkeys(path for task in batch["tasks"] for path in task["write_paths"]))
    workspace.path_set(grants, limit=360)
    return batch


def inputs(root: Path, storage: Path, job: Obj) -> tuple[str, dict[str, str]]:
    """Construct the committed base resulting from this specific task's ancestors."""
    base = job["base_commit"]
    commits = [d["evidence"]["commit"] for d in job["dependencies"] if d["evidence"].get("commit")]
    if commits:
        base = workspace.compose(root, base, commits, storage=storage)["commit"]
    task = job["task"]
    paths = task["read_paths"]
    context = workspace.read_snapshot(root, base, paths, storage=storage) if paths else {}
    if sum(len(v.encode()) for v in context.values()) > 128 * 1024:
        raise HarnessError("CONTEXT_SIZE", "Context is too large")
    return base, context


def seal(response: Obj, base: str, context: dict[str, str]) -> Obj:
    """Bind the saved answer to the input snapshot so recovery needs no regeneration."""
    return {
        **response, "base_commit": base,
        "read_hashes": {path: hashlib.sha256(body.encode()).hexdigest() for path, body in context.items()},
    }


def materialize(root: Path, storage: Path, job: Obj, response: Obj, runtime: Any = None,
                *, owner_profile: Obj | None = None) -> Obj:
    task = job["task"]
    result = response["result"]
    screen(task, result)
    base = response["base_commit"]
    if task["kind"] == "analysis":
        proposal: Obj = {"commit": None, "diff": "", "base_commit": base, "files": {},
                         "patch_sha256": digest(result), "worktree": None}
    else:
        proposal = dict(workspace.apply_changes(
            root, base, result["changes"], task["write_paths"], attempt_id=job["attempt_id"], storage=storage,
        ))
    files = proposal.pop("files")
    tests = check(task, files, runtime=runtime, owner_profile=owner_profile)
    return {
        **proposal, **tests, "read_hashes": response["read_hashes"],
        "write_hashes": {path: hashlib.sha256(body.encode()).hexdigest() for path, body in files.items()},
        "validation_sha256": digest({"profile": task["test_profile"], "checks": tests["checks"]}),
    }


def decision(task: Obj, proof: Obj) -> Obj:
    """Only for owner-created synthetic fixtures. A blocked runtime is never a pass."""
    findings = []
    verdict = "approve"
    if not proof["passed"]:
        verdict = "revise" if proof["state"] == "FAIL" else "escalate"
        failed = next(item for item in proof["checks"] if item["status"] == proof["state"])
        findings.append({
            "file": task["write_paths"][0] if task["write_paths"] else "analysis",
            "severity": "high", "evidence": failed["detail"], "condition": "Pass " + task["test_profile"],
        })
    return validate("review", {
        "base_commit": proof["base_commit"], "patch_sha256": proof["patch_sha256"],
        "verdict": verdict, "findings": findings,
    })
