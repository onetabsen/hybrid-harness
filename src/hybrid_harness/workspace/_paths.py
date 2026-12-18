"""Portable repository paths and validation of physical write targets."""

import os
import re
import stat
import unicodedata
from pathlib import Path

from hybrid_harness.errors import HarnessError

_DEVICES = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])\Z")
_SHORT_NAME = re.compile(r"~[0-9]")
_FORBIDDEN_CHARACTERS = frozenset('<>:"\\|?*')
_CONTROL_NAMES = frozenset({
    ".git", ".gitattributes", ".gitmodules", ".lfsconfig", ".codex",
    ".hybrid", ".hybrid-harness", ".harness", "agents.md", "hybrid.toml",
    "hybrid-harness.toml", "hybrid_harness.toml", "acceptance", "control_tests",
    "trusted_tests", "test_profiles", "secrets", "credentials", ".ssh",
    ".hybrid_local", ".aws", ".azure", ".gnupg", ".kube", ".netrc", "_netrc", ".pypirc",
    ".npmrc", ".git-credentials", ".docker", "private", ".vault", "authorized_keys",
    "hybrid.local.toml", "hybrid-policy.toml", "auth.json",
})
_SECRET_SUFFIXES = (".key", ".pem", ".pfx", ".p12", ".kdbx")


def _key(value: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).upper().casefold())


def validate_path(path: str) -> str:
    """Return a canonical NFC path with slash separators and portable components."""
    if not isinstance(path, str) or not path:
        raise HarnessError("PATH_INVALID", "Specify a nonempty repository-relative path.")
    if any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in path):
        raise HarnessError("PATH_INVALID", "Control characters are not allowed in paths.")
    path = unicodedata.normalize("NFC", path)
    if len(path.encode("utf-8")) > 4096 or _FORBIDDEN_CHARACTERS.intersection(path):
        raise HarnessError("PATH_INVALID", "The path cannot be represented on both supported platforms.")
    parts = path.split("/")
    keys = [_key(part) for part in parts]
    for part, key in zip(parts, keys, strict=True):
        if (
            not part
            or part.endswith((" ", "."))
            or len(part.encode("utf-8")) > 255
            or _DEVICES.fullmatch(key.partition(".")[0].rstrip(" "))
            or _SHORT_NAME.search(part)
        ):
            raise HarnessError("PATH_INVALID", "The path has an unsafe or reserved component.")
        if (
            key in _CONTROL_NAMES
            or key == ".env"
            or key.startswith((".env.", "secrets.", "credentials.", "id_rsa", "id_ed25519"))
            or key.endswith(_SECRET_SUFFIXES)
        ):
            raise HarnessError("PATH_PROTECTED", "The path is reserved for project controls or credentials.")
    if any(left == ".github" and right == "workflows" for left, right in zip(keys, keys[1:], strict=False)):
        raise HarnessError("PATH_PROTECTED", "Workflow definitions are protected.")
    return path


def path_key(path: str) -> str:
    """Return a conservative, case-insensitive key for path comparisons and locks."""
    return _key(validate_path(path))


def path_set(paths: list[str], *, limit: int = 256) -> set[str]:
    if not isinstance(paths, list) or len(paths) > limit:
        raise HarnessError("PATH_INVALID", f"Supply at most {limit} repository paths.")
    originals: set[str] = set()
    components: dict[str, str] = {}
    for raw_path in paths:
        path = validate_path(raw_path)
        if path in originals:
            raise HarnessError("PATH_CONFLICT", "The path list includes a duplicate.")
        originals.add(path)
        prefix = ""
        for component in path.split("/"):
            prefix = f"{prefix}/{component}" if prefix else component
            if components.setdefault(_key(prefix), prefix) != prefix:
                raise HarnessError("PATH_CONFLICT", "The paths have conflicting case or Unicode spelling.")
    keys = {_key(path) for path in originals}
    for key in keys:
        if any(key[:index] in keys for index, character in enumerate(key) if character == "/"):
            raise HarnessError("PATH_CONFLICT", "A supplied file path is also used as a directory.")
    return originals


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def is_directory(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not is_link(info)


def verify_write_target(worktree: Path, path: str) -> Path:
    """Check each physical component before creating a new file in the empty worktree."""
    if not is_directory(worktree):
        raise HarnessError("PATH_UNSAFE", "The isolated worktree directory is unsafe.")
    parts = path.split("/")
    directory = worktree
    for component in parts[:-1]:
        directory /= component
        directory.mkdir(exist_ok=True)
        if not is_directory(directory):
            raise HarnessError("PATH_UNSAFE", "A component of the write path is not a real directory.")
    destination = directory / parts[-1]
    if not destination.resolve().is_relative_to(worktree.resolve()):
        raise HarnessError("PATH_UNSAFE", "The write path resolves outside the isolated worktree.")
    return destination
