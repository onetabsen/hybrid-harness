"""Immutable, project-scoped hidden examples, written only by the owner endpoint."""

import keyword
import re
from pathlib import Path

from .. import workspace
from ..contracts import Obj, decode, digest, encode, validate
from ..errors import HarnessError
from ..files import atomic_write, ensure_regular, private_dir, project_dir


def custom(name: str) -> bool:
    return bool(re.fullmatch(r"pyfn-[0-9a-f]{56}", name))


def _identifier(pid: str, data: Obj) -> str:
    return "pyfn-" + digest({"project_id": pid, "profile": data})[:56]


def _path(home: Path, pid: str, name: str) -> Path:
    return project_dir(home, pid) / "function-profiles" / (name + ".json")


def register(home: Path, pid: str, data: Obj, *, apply: bool) -> Obj:
    validate("function-profile", data)
    filename = data["path"]
    cases = data["cases"]
    if (not filename.endswith(".py") or workspace.validate_path(filename) != filename
            or keyword.iskeyword(data["function"]) or not data["function"].isidentifier()
            or len({len(c["args"]) for c in cases}) != 1
            or len({tuple(c["args"]) for c in cases}) != len(cases)):
        raise HarnessError("INVALID_PROFILE", "Use one .py path, a function name and distinct fixed-arity cases")
    name = _identifier(pid, data)
    path = _path(home, pid, name)
    body = encode(data)
    if apply:
        private_dir(path.parent)
        ensure_regular(path)
        if path.exists():
            if path.stat().st_size != len(body) or path.read_bytes() != body:
                raise HarnessError("PROFILE_CORRUPT", "Existing acceptance examples differ from their digest")
        else:
            atomic_write(path, body)
    return {"project_id": pid, "test_profile": name, "cases": len(cases), "applied": apply}


def load(home: Path, pid: str, task: Obj) -> Obj | None:
    name = task["test_profile"]
    if not custom(name):
        return None
    path = _path(home, pid, name)
    denied = HarnessError("PROFILE_DENIED", "The project has no matching owner profile for this edit")
    if task["kind"] != "edit" or not path.exists():
        raise denied
    ensure_regular(path)
    try:
        if path.stat().st_size > 8192:
            raise ValueError
        raw = path.read_bytes()
        data = validate("function-profile", decode(raw, 8192))
        if _identifier(pid, data) != name or encode(data) != raw:
            raise ValueError
    except (OSError, ValueError, HarnessError):
        raise HarnessError("PROFILE_CORRUPT", "Owner acceptance examples failed verification") from None
    if task["write_paths"] != [data["path"]]:
        raise denied
    return data
