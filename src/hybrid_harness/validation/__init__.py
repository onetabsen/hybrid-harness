"""Owner-defined acceptance profiles. No test definitions from a repository or a model."""

import ast
import re
from typing import Any

from ..contracts import Obj, decode, encode, validate
from ..errors import HarnessError
from . import profiles
from .expression import plain_utf8, safe_function

# Deliberately independent of the mock generator and repository specifications.
_EXPECTED = {
    "discount": {"percent": 5},
    "shipping": {"free_over": 100},
    "returns": {"days": 14},
    "rewards": {"points": 3},
    "stock": {"low_at": 8},
}
PROFILES = frozenset({f"{name}-data" for name in _EXPECTED} | {
    "summary-data", "slot-data", "python-boundary", "analysis-only", "static-text", "python-static",
})


def screen(task: Obj, result: Obj) -> None:
    validate("result", result)
    if result["outcome"] != "proposed":
        raise HarnessError(result["outcome"].upper(), "The executor needs coordinator input")
    changes = result["changes"]
    if (task["kind"] == "analysis") != (not changes):
        raise HarnessError("CHANGE_REQUIRED", "Invalid number of changes for this task kind")
    paths = [entry["path"] for entry in changes]
    if len(set(paths)) != len(paths) or set(paths) != set(task["write_paths"]):
        raise HarnessError("PATCH_SCOPE", "Expected one change per exact write grant")
    if len(encode(changes)) > 192 * 1024:
        raise HarnessError("PATCH_SIZE", "Proposal too large")


def _boundary(files: dict[str, str]) -> tuple[str, str]:
    if set(files) != {"limits.py"}:
        return "FAIL", "Expected only limits.py"
    source = files["limits.py"]
    if len(source.encode()) > 2048:
        return "FAIL", "Function exceeds fixture bounds"
    if not plain_utf8(source):
        return "FAIL", "Expected plain UTF-8 without an encoding declaration"
    try:
        tree = ast.parse(source, filename="limits.py")
    except (SyntaxError, ValueError, RecursionError):
        return "FAIL", "Invalid Python syntax"
    expected = ast.parse("def in_range(value):\n    return 1 <= value <= 10\n")
    if ast.dump(tree) != ast.dump(expected):
        return "FAIL", "Both boundary values must be included in the comparison"
    return "PASS", "Expected single return and closed lower and upper bounds"


def supported(name: str) -> bool:
    return name in PROFILES or profiles.custom(name)


def check(task: Obj, files: dict[str, str], *, runtime: Any = None, owner_profile: Obj | None = None) -> Obj:
    profile = task["test_profile"]
    if not supported(profile):
        raise HarnessError("PROFILE_DENIED", "Unknown built-in acceptance profile")
    checks: list[Obj] = []

    def record(name: str, status: str, detail: str):
        checks.append({"name": name, "status": status, "detail": detail})

    if profiles.custom(profile):
        if owner_profile is None or set(files) != {owner_profile["path"]}:
            raise HarnessError("PROFILE_DENIED", "The matching private profile is required")
        source = files[owner_profile["path"]]
        arity = len(owner_profile["cases"][0]["args"])
        if not safe_function(source, owner_profile["function"], arity):
            record("python-ast", "FAIL", "Expected one pure numeric function matching the declared signature")
        else:
            record("python-ast", "PASS", "Single pure function with the declared signature")
            if runtime is None:
                record("isolated-python", "BLOCKED", "No verified code isolation runtime")
            else:
                record("isolated-python", *runtime(source, profile=owner_profile))
    elif profile == "analysis-only":
        ok = task["kind"] == "analysis" and not files
        record(profile, "PASS" if ok else "FAIL", "Analysis may not write files")
    elif profile == "python-boundary":
        status, message = _boundary(files)
        record("python-ast", status, message)
        if runtime is None:
            record("isolated-python", "BLOCKED", "No verified code isolation runtime")
        elif status == "PASS" or message.startswith("Both boundary"):
            record("isolated-python", *runtime(files["limits.py"]))
    elif profile in ("static-text", "python-static"):
        ok = bool(files) and all(body.strip() and "\0" not in body for body in files.values())
        if profile == "python-static":
            try:
                for source in files.values():
                    if not plain_utf8(source):
                        ok = False
                        break
                    ast.parse(source, filename="proposal.py")
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                ok = False
        record(profile, "PASS" if ok else "FAIL", "Static checks only")
        if profile == "python-static" or any(not p.lower().endswith((".txt", ".md")) for p in files):
            record("isolated-code", "BLOCKED", "No approved dynamic test for this code profile")
    else:
        expected: Obj
        if profile == "slot-data":
            match = re.fullmatch(r"slot-(0[1-9]|[12][0-9]|30)", task["task_key"])
            if not match:
                raise HarnessError("PROFILE_DENIED", "Invalid slot for this test")
            path = f"out/{match.group()}.json"
            expected = {"slot": int(match[1])}
        else:
            name = profile.removesuffix("-data")
            path = f"rules/{name}.json"
            expected = _EXPECTED if name == "summary" else _EXPECTED[name]
        try:
            # Comparing canonical JSON also distinguishes 1, 1.0 and true.
            ok = set(files) == {path} and encode(decode(files[path])) == encode(expected)
        except HarnessError:
            ok = False
        failure = "Expected exactly the specified integer fields"
        if profile == "discount-data":
            failure = "Expected a single integer percent equal to 5"
        record(profile, "PASS" if ok else "FAIL", "Exact JSON accepted" if ok else failure)

    state = "FAIL" if any(item["status"] == "FAIL" for item in checks) else (
        "BLOCKED" if any(item["status"] == "BLOCKED" for item in checks) else "PASS"
    )
    return {"passed": state == "PASS", "state": state, "checks": checks, "test_profile": profile}
