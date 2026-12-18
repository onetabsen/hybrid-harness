"""Reversible per-project Codex integration, with no global settings or trust changes."""

import difflib
import hashlib
import json
import os
import sysconfig
import tomllib
import uuid
from importlib.resources import files
from pathlib import Path

from .contracts import Obj, decode, encode
from .errors import HarnessError
from .files import atomic_write, ensure_regular, project_dir
from .reports import safe_text

_ROLES = {
    "compact": ("architect", "reviewer"),
    "full": ("architect", "backend", "interface", "security", "qa", "integrator"),
}
_LIMIT = 1024 * 1024
_MARKER = "HYBRID HARNESS MANAGED V1"


def _read(path: Path) -> bytes | None:
    ensure_regular(path)
    if not path.exists():
        return None
    if path.stat().st_size > _LIMIT:
        raise HarnessError("CONFIG_SIZE", "Configuration is too large to edit safely")
    return path.read_bytes()


def _text(data: bytes | None) -> str:
    try:
        return (data or b"").decode("utf-8-sig")
    except UnicodeError:
        raise HarnessError("CONFIG_ENCODING", "Configuration must be UTF-8") from None


def _toml(data: bytes | None) -> Obj:
    try:
        return tomllib.loads(_text(data))
    except tomllib.TOMLDecodeError:
        raise HarnessError("CONFIG_INVALID", "Fix the project TOML before installing") from None


def _resources(project: Obj, home: Path, executable: str, profile: str) -> dict[str, str]:
    if profile not in _ROLES:
        raise HarnessError("INVALID_PROFILE", "Use compact or full")
    expected = Path(sysconfig.get_path("scripts")) / ("hybridctl.exe" if os.name == "nt" else "hybridctl")
    if Path(executable) != expected or not expected.is_file() or expected.is_symlink():
        raise HarnessError("EXECUTABLE_MISMATCH", "Use the CLI from the same installation as the dispatcher")
    templates = files("hybrid_harness").joinpath("resources/templates")
    command = json.dumps(executable, ensure_ascii=False)
    args = json.dumps(["mcp", "--project", project["project_id"]])
    # Bind this server to the exact same local runtime, even from a new Codex session.
    env = json.dumps(str(home), ensure_ascii=False)
    config = (f"[mcp_servers.hybrid]\ncommand = {command}\nargs = {args}\n"
              f"env = {{ HYBRID_HOME = {env} }}\nstartup_timeout_sec = 20\ntool_timeout_sec = 120\n")
    result = {
        ".codex/config.toml": config,
        "AGENTS.md": templates.joinpath("AGENTS.fragment.md").read_text(encoding="utf-8"),
    }
    for role in _ROLES[profile]:
        name = f"hybrid_{role}.toml"
        result[f".codex/agents/{name}"] = templates.joinpath("agents", name).read_text(encoding="utf-8")
    return result


def _blocks(project: Obj, home: Path, exe: str, profile: str) -> Obj:
    root = Path(project["root"])
    resources = _resources(project, home, exe, profile)
    config = _toml(_read(root / ".codex/config.toml"))
    servers = config.get("mcp_servers", {})
    agents = config.get("agents", {})
    if not isinstance(servers, dict) or not isinstance(agents, dict) or "hybrid" in servers:
        raise HarnessError("CONFIG_CONFLICT", "The project already defines hybrid or has incompatible TOML")
    wanted = {"hybrid_" + name for name in _ROLES[profile]}
    if wanted.intersection(agents):
        raise HarnessError("ROLE_CONFLICT", "A project agent already uses a managed name")
    agent_folder = root / ".codex/agents"
    if agent_folder.is_symlink() or agent_folder.is_junction():
        raise HarnessError("UNSAFE_PATH", "Refusing an aliased agent directory")
    for path in agent_folder.glob("*.toml"):
        if _toml(_read(path)).get("name") in wanted:
            raise HarnessError("ROLE_CONFLICT", "An existing agent uses a managed name")
    plans = {}
    for rel, template in resources.items():
        path = root / rel
        before = _read(path)
        if _MARKER in _text(before) or (rel.startswith(".codex/agents/") and before is not None):
            raise HarnessError("CONFIG_CONFLICT", "A managed block or agent file already exists")
        nl = "\r\n" if b"\r\n" in (before or b"") else "\n"
        prefix, suffix = ("<!-- ", " -->") if rel.endswith(".md") else ("# ", "")
        begin = f"{prefix}BEGIN {_MARKER}{suffix}"
        end = f"{prefix}END {_MARKER}{suffix}"
        block = nl.join((begin, template.strip().replace("\r\n", "\n").replace("\n", nl), end, ""))
        if before:
            block = (nl if before.endswith(b"\n") else nl * 2) + block
        if rel.endswith(".toml"):
            _toml((before or b"") + block.encode())
        plans[rel] = {"block": block, "existed": before is not None,
                      "base_sha256": hashlib.sha256(before or b"").hexdigest()}
    return {"files": plans, "profile": profile,
            "created_dirs": [name for name in (".codex/agents", ".codex") if not (root / name).exists()]}


def _difference(old: str, new: str) -> str:
    # Do not echo unrelated configuration or sensitive lines in a preview.
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), fromfile="managed", tofile="target", n=0)
    return "\n".join(safe_text(line) for line in diff)[:7000]


def manage(home: Path, project: Obj, *, operation: str, apply: bool, profile: str, executable: str) -> Obj:
    if operation not in {"codex_install", "codex_uninstall"} or type(apply) is not bool:
        raise HarnessError("INVALID_ARGUMENT", "Choose an installation operation and preview or apply it")
    root, pid = Path(project["root"]), project["project_id"]
    target = project_dir(home, pid) / "codex"
    manifest = target / "managed.json"
    remove = operation == "codex_uninstall"
    previous = _read(manifest)
    if previous is None and remove:
        return {"project_id": pid, "operation": operation, "changed": False, "applied": False, "changes": []}
    plan = decode(previous, _LIMIT) if previous else _blocks(project, home, executable, profile)
    if previous and not remove and plan["profile"] != profile:
        raise HarnessError("PROFILE_CONFLICT", "Uninstall the managed blocks before switching profiles")
    actions: list[tuple[Path, bytes | None, bytes | None, int | None]] = []
    differences = []
    conflicts = []
    for rel, data in plan["files"].items():
        if rel not in (".codex/config.toml", "AGENTS.md") and rel not in {
            ".codex/agents/hybrid_" + name + ".toml" for names in _ROLES.values() for name in names
        }:
            raise HarnessError("CONFIG_INVALID", "Unexpected manifest path")
        path = root / rel
        before = _read(path)
        raw, block = before or b"", data["block"].encode()
        after: bytes | None
        if previous:
            if raw.count(block) != 1:
                actual = _text(raw)
                position = actual.find("BEGIN " + _MARKER)
                excerpt = actual[max(0, position - 5):position + len(block) + 60] if position >= 0 else ""
                conflicts.append({"path": rel, "diff": _difference(data["block"], excerpt)})
                continue
            if not remove:
                continue
            after = raw.replace(block, b"", 1)
            if not after and not data["existed"]:
                after = None
        else:
            if hashlib.sha256(raw).hexdigest() != data["base_sha256"]:
                raise HarnessError("CONFIG_CHANGED", "Project configuration changed during preflight")
            after = raw + block
        if rel.endswith(".toml") and after is not None:
            _toml(after)
        differences.append({"path": rel, "diff": _difference(_text(before), _text(after))})
        actions.append((path, before, after, path.stat().st_mode if path.exists() else None))
    result = {"project_id": pid, "operation": operation, "changed": bool(actions),
              "changes": differences, "conflicts": conflicts, "applied": False}
    if not remove:
        result["manual_stdio"] = {"name": "hybrid", "command": executable, "args": ["mcp", "--project", pid],
                                  "env": {"HYBRID_HOME": str(home)}}
        if profile == "full":
            config = _toml(_read(root / ".codex/config.toml"))
            agents = config.get("agents", {})
            if isinstance(agents, dict) and "max_concurrent_threads_per_session" not in agents:
                result["optional_fragment"] = "max_concurrent_threads_per_session = 6"
                result["optional_table"] = "agents"
    if not apply or not actions and not conflicts:
        return result
    if conflicts:
        raise HarnessError("MANAGED_BLOCK_EDITED", "Managed content changed. Inspect --dry-run before removal")
    backup = target / "backups" / uuid.uuid4().hex
    for path, before, _, _ in actions:
        if before is not None:
            saved = backup / path.relative_to(root)
            atomic_write(saved, before)
            if saved.read_bytes() != before:
                raise HarnessError("BACKUP_FAILED", "Project backup verification failed")
    atomic_write(backup / "plan.json", encode(plan))
    written = []
    try:
        for path, before, after, mode in actions:
            if _read(path) != before:
                raise HarnessError("CONFIG_CHANGED", "A project file changed during installation")
            if after is None:
                path.unlink()
            else:
                atomic_write(path, after, mode=mode)
            written.append((path, before, after, mode))
            if _read(path) != after:
                raise HarnessError("WRITE_FAILED", "Managed file could not be verified")
        if remove:
            manifest.unlink()
        else:
            atomic_write(manifest, encode(plan))
    except BaseException:
        for path, before, after, mode in reversed(written):
            if _read(path) == after:
                if before is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, before, mode=mode)
        raise
    if remove:
        for name in (".codex/agents", ".codex"):
            if name in plan["created_dirs"]:
                try:
                    (root / name).rmdir()  # only when empty
                except OSError:
                    pass
    return {**result, "applied": True, "backup": str(backup)}
