"""Synthetic fixtures and a deterministic offline executor. No API credentials."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

from ._process import BACKGROUND_FLAGS
from .contracts import Obj, decode, encode, identifier
from .errors import HarnessError

SHOP = {
    "discount": {"percent": 5},
    "shipping": {"free_over": 100},
    "returns": {"days": 14},
    "rewards": {"points": 3},
    "stock": {"low_at": 8},
}
PYTHON_BASE = "def in_range(value):\n    return False\n"


def scenario(project: str, selected: str | None = None) -> str:
    name = selected or ("load" if project.endswith("-b") else "python" if project.endswith("-python") else "shop")
    if name not in ("shop", "load", "python"):
        raise HarnessError("INVALID_SCENARIO", "Expected shop, load or python")
    return name


def initial_files(kind: str) -> dict[str, str]:
    if kind == "load":
        return {"spec/batch.md": "For each numbered slot, write its number as a JSON integer field slot.\n"}
    if kind == "python":
        return {
            "spec/range.md": "Return True for integers in the closed interval 1 through 10, False otherwise.\n",
            "limits.py": PYTHON_BASE,
        }
    return {
        f"spec/{key}.md": f"Install exactly this JSON rule for the synthetic shop\n{encode(rule).decode()}\n"
        for key, rule in SHOP.items()
    }


def create_repo(root: Path, kind: str) -> Path:
    """Create one synthetic first commit. Never re-initialise an existing repository."""
    root = root.absolute()
    if root.is_symlink() or root.is_junction() or root.resolve() != root:
        raise HarnessError("UNSAFE_ROOT", "A demo needs a real directory, without path aliases")
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise HarnessError("ROOT_NOT_EMPTY", "Demo directory must be new or empty")
    git = shutil.which("git")
    if not git:
        raise HarnessError("GIT_UNAVAILABLE", "Git is required")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR")
           if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", LC_ALL="C")

    def invoke(*args: str) -> None:
        try:
            subprocess.run(
                [git, "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Demo",
                 "-c", "user.email=demo@invalid.example", "-c", "commit.gpgSign=false", *args],
                cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30,
                creationflags=BACKGROUND_FLAGS,
            )
        except (OSError, subprocess.SubprocessError):
            raise HarnessError("DEMO_GIT", "Synthetic repository creation failed") from None

    invoke("init", "--template=", "-q", "-b", "main")
    files = initial_files(kind)
    for name, body in files.items():
        dest = root / name
        dest.parent.mkdir(exist_ok=True)
        if not stat.S_ISDIR(dest.parent.lstat().st_mode) or dest.parent.resolve() != dest.parent:
            raise HarnessError("UNSAFE_ROOT", "Unexpected demo path change")
        with dest.open("x", encoding="utf-8", newline="\n") as f:
            f.write(body)
    invoke("add", "--", *files)
    invoke("commit", "-q", "-m", "Synthetic inputs for offline acceptance")
    return root.resolve()


def plan(kind: str, key: str | None = None) -> Obj:
    """The coordinator defines grants, dependencies and independent test profiles before dispatch."""
    batch_key = identifier(key or ("demo-" + uuid.uuid4().hex))
    tasks = []

    def add(name: str, goal: str, reads: list[str], output: str, profile: str, deps: tuple[str, ...] = ()):
        tasks.append({
            "schema_version": 1,
            "task_key": name,
            "idempotency_key": hashlib.sha256(f"{batch_key}/{name}".encode()).hexdigest()[:40],
            "kind": "edit",
            "goal": goal,
            "depends_on": list(deps),
            "read_paths": reads,
            "write_paths": [output],
            "acceptance": [goal],
            "test_profile": profile,
            "max_output_tokens": 1500,
            "risk": "low",
        })

    if kind == "shop":
        for name, fields in SHOP.items():
            add(
                name,
                "Запиши правило магазина с целочисленным полем из спецификации " + encode(fields).decode(),
                [f"spec/{name}.md"], f"rules/{name}.json", f"{name}-data",
            )
        add("summary", "Собери принятые правила по именам, не меняя значений.",
            [f"rules/{name}.json" for name in SHOP], "rules/summary.json", "summary-data", tuple(SHOP))
    elif kind == "load":
        for slot in range(1, 31):
            add(f"slot-{slot:02}", f"Write slot {slot} as a single integer field.",
                ["spec/batch.md"], f"out/slot-{slot:02}.json", "slot-data")
    elif kind == "python":
        add("boundary", "Implement in_range using the inclusive interval in the specification.",
            ["spec/range.md", "limits.py"], "limits.py", "python-boundary")
    else:
        raise HarnessError("INVALID_SCENARIO", "Unknown demo scenario")
    return {"schema_version": 1, "idempotency_key": batch_key, "tasks": tasks}


def generate(task: Obj, context: dict[str, str], feedback: str = "", previous: Obj | None = None) -> Obj:
    """No acceptance code or reviewer identity is available to this generator."""
    key = task["task_key"]
    fixed = bool(feedback and previous)
    result: Obj = {
        "schema_version": 1, "outcome": "proposed", "summary": "Mock proposal",
        "changes": [], "assumptions": [], "risks": [],
    }
    if task["kind"] == "analysis":
        result["summary"] = "Mock analysis. No external model or local test was run by this executor."
        return result
    paths = task["write_paths"]
    if len(paths) == 1 and key in SHOP and paths == [f"rules/{key}.json"]:
        doc = context.get(f"spec/{key}.md", "").strip()
        fields = decode(doc.splitlines()[-1]) if doc.startswith("Install exactly this JSON") else SHOP[key]
        if key == "discount" and not fixed and task["idempotency_key"] != "demo-a-discount-v1":
            fields = {"percent": 6}  # intentional first-attempt defect in the end-to-end run
        content = encode(fields).decode() + "\n"
    elif key == "summary" and paths == ["rules/summary.json"]:
        values = {Path(path).stem: decode(context[path]) for path in task["read_paths"]}
        content = encode(values).decode() + "\n"
    elif key.startswith("slot-") and paths == [f"out/{key}.json"] and key[5:].isdigit():
        content = json.dumps({"slot": int(key[5:])}, separators=(",", ":")) + "\n"
    elif key == "boundary" and paths == ["limits.py"] and "limits.py" in context:
        bound = "<=" if fixed else "<"
        content = f"def in_range(value):\n    return 1 <= value {bound} 10\n"
    else:
        return {**result, "outcome": "needs_context", "summary": "No offline fixture for this task",
                "missing": ["Provide a trusted fixture or arrange a separate approved execution"]}
    path = paths[0]
    change = {"operation": "create", "path": path, "content": content}
    if path in context:
        change.update(operation="update", base_sha256=hashlib.sha256(context[path].encode()).hexdigest())
    result["changes"] = [change]
    if fixed:
        result["summary"] = "Mock revision after independent validation"
    return result
