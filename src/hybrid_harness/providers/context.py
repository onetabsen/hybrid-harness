"""Build an explicitly approved outbound packet from snapshot text."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import NoReturn

from hybrid_harness.contracts import validate
from hybrid_harness.errors import HarnessError

_SENSITIVE = re.compile(
    r"(?:\b(?:sk|ghp|gho|github_pat|xox[baprs])[-_][a-z0-9_-]{8,}"
    r"|\bAKIA[A-Z0-9]{16}\b|-----BEGIN [^\n-]+(?:PRIVATE KEY|KEY)-----"
    r"|\b(?:api[ _-]?key|password|пароль|secret|access[ _-]?token|authorization)"
    r"['\"]?\s*[:=]\s*['\"]?\S+|\bbearer\s+[a-z0-9._~-]{6,}"
    r"|\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b"
    r"|\b(?:https?|s?ftp|file|ssh|smb|wss?):[/\\]{2}|(?<!\w)www\.\w"
    r"|(?:\b[a-z]:[\\/]|\\\\[^\\]|/(?:home|Users|root)/))",
    re.IGNORECASE,
)
_SENSITIVE_SEGMENTS = {
    ".git", ".codex", ".github", ".ssh", ".aws", ".hybrid_local",
    ".npmrc", ".pypirc", "agent.md", "agents.md", "credentials",
    "private", "secrets", "logs", "id_rsa", "id_ed25519",
}
_SENSITIVE_SUFFIXES = {
    ".bak", ".cer", ".crt", ".db", ".gz", ".key", ".kdbx", ".log",
    ".p12", ".pem", ".pfx", ".rar", ".sqlite", ".sqlite3", ".tar", ".zip",
    ".7z", ".dpapi",
}
_DEVICES = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", re.IGNORECASE)
_MAX_FIELDS = 128


def _fail(code: str, message: str) -> NoReturn:
    raise HarnessError(code, message)


def _utf8(value: str) -> bytes:
    try:
        return value.encode("utf-8")
    except UnicodeError:
        _fail("context_invalid", "The outbound packet must contain valid UTF-8 text.")


def _check_data(value: str, markers: tuple[str, ...]) -> None:
    if "\x00" in value or any(
        unicodedata.category(char) == "Cc" and char not in "\t\r\n" for char in value
    ):
        _fail("context_invalid", "The packet contains binary or control data.")
    if _SENSITIVE.search(value) or any(marker in value for marker in markers):
        _fail("context_sensitive", "The packet contains sensitive data or an external link.")


def _path(value: object, markers: tuple[str, ...]) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        _fail("context_path", "The packet has an invalid relative path.")
    if unicodedata.normalize("NFC", value) != value or any(
        indic in value for indic in '\\:*?"<>|'
    ) or any(unicodedata.category(char).startswith("C") for char in value):
        _fail("context_path", "The packet has an invalid relative path.")
    for part in value.split("/"):
        lower = part.casefold()
        if (
            not part
            or part in {".", ".."}
            or part.endswith((".", " "))
            or _DEVICES.fullmatch(part.split(".", 1)[0].rstrip())
            or lower in _SENSITIVE_SEGMENTS
            or lower.startswith((".env", "credentials.", "secrets."))
            or any(lower.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES)
        ):
            _fail("context_path", "The packet has a protected or invalid path.")
    _check_data(value, markers)
    return value


def _paths(values: object, markers: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(values, (tuple, list, set, frozenset)) or len(values) > _MAX_FIELDS:
        _fail("context_invalid", "A bounded list of relative paths is required.")
    paths = tuple(_path(value, markers) for value in values)
    if len({path.casefold() for path in paths}) != len(paths):
        _fail("context_path", "The packet has duplicate or case-colliding paths.")
    return paths


def _text(value: object, markers: tuple[str, ...], limit: int, *, empty: bool = True) -> str:
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        _fail("context_invalid", "A packet field has an invalid text value or size.")
    if len(_utf8(value)) > limit:
        _fail("context_too_large", "A text field exceeds its byte limit.")
    _check_data(value, markers)
    return value


def _texts(values: object, markers: tuple[str, ...], limit: int) -> list[str]:
    if not isinstance(values, list) or len(values) > _MAX_FIELDS:
        _fail("context_invalid", "A packet field has an invalid text list.")
    return [_text(value, markers, limit, empty=False) for value in values]


def validate_proposal(
    value: object,
    *,
    write_paths: Collection[str],
    kind: str,
    markers: tuple[str, ...],
    limit: int,
) -> dict:
    """Keep only the agreed structure and reject unsafe model-supplied strings."""
    proposal = validate("result", value)
    if type(proposal["schema_version"]) is not int:
        _fail("provider_output_invalid", "The provider result does not match schema version 1.")
    if proposal["changes"] and kind == "analysis":
        _fail("provider_output_invalid", "This result cannot contain file changes.")
    change_paths = []
    for change in proposal["changes"]:
        path = _path(change["path"], markers)
        if path not in write_paths:
            _fail("context_path", "The provider result refers to a path outside the task scope.")
        change_paths.append(path)
        for text_key in ("content", "old", "new"):
            if text_key in change:
                _text(change[text_key], markers, limit, empty=(text_key != "old"))
    _paths(change_paths, markers)
    _text(proposal["summary"], markers, limit, empty=False)
    for text_key in ("assumptions", "risks", "missing"):
        if text_key in proposal:
            _texts(proposal[text_key], markers, limit)
    return proposal


@dataclass(frozen=True, slots=True)
class ContextPolicy:
    """Owned by the dispatcher. Values never come from a task, repository or model."""

    allowed_paths: Collection[str] = ()
    allowed: bool = False
    max_bytes: int = 32_768
    deny_markers: Collection[str] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.allowed) is not bool
            or type(self.max_bytes) is not int
            or not 1 <= self.max_bytes <= 1_048_576
            or not isinstance(self.deny_markers, (tuple, list, set, frozenset))
            or any(not isinstance(marker, str) or not marker for marker in self.deny_markers)
        ):
            _fail("context_policy_invalid", "The trusted outbound context policy is invalid.")
        markers = tuple(self.deny_markers)
        object.__setattr__(self, "deny_markers", markers)
        object.__setattr__(self, "allowed_paths", frozenset(_paths(self.allowed_paths, markers)))

    def packet(
        self,
        task: Mapping,
        context: Mapping[str, str],
        *,
        feedback: str = "",
        previous: dict | None = None,
        markers: tuple[str, ...] = (),
    ) -> tuple[dict, list[dict]]:
        if not self.allowed:
            _fail("context_not_authorized", "Outbound context requires explicit owner approval.")
        markers = (*self.deny_markers, *markers)
        if not isinstance(task, Mapping) or not isinstance(context, Mapping):
            _fail("context_invalid", "A task and snapshot context are required.")
        read_paths = _paths(task.get("read_paths", []), markers)
        write_paths = _paths(task.get("write_paths", []), markers)
        paths = _paths(tuple(context), markers)
        if not set(read_paths).issubset(self.allowed_paths) or not set(paths) <= set(read_paths):
            _fail("context_not_authorized", "A snapshot path lacks outbound approval.")
        if set(paths) != set(read_paths):
            _fail("context_invalid", "One or more requested snapshot files are missing.")
        # A file may be read and edited at the same spelling.
        _paths(tuple(dict.fromkeys((*read_paths, *write_paths))), markers)
        kind = task.get("kind")
        if not isinstance(kind, str) or kind not in ("edit", "test", "docs", "analysis"):
            _fail("context_invalid", "The task kind is unsupported.")
        goal = _text(task.get("goal"), markers, self.max_bytes, empty=False)
        acceptance = _texts(task.get("acceptance"), markers, self.max_bytes)
        feedback = _text(feedback, markers, self.max_bytes)
        if previous is not None:
            previous = validate_proposal(
                previous,
                write_paths=write_paths,
                kind=kind,
                markers=markers,
                limit=self.max_bytes,
            )
        files = []
        sizes = []
        text_bytes = 0
        for path in sorted(paths):
            content = _text(context[path], markers, self.max_bytes)
            size = len(_utf8(content))
            text_bytes += size
            if text_bytes > self.max_bytes:
                _fail("context_too_large", "Snapshot context exceeds its byte limit.")
            files.append({"path": path, "text": content, "base_sha256": hashlib.sha256(_utf8(content)).hexdigest()})
            sizes.append({"path": path, "bytes": size})
        return {
            "task": {
                "kind": kind,
                "goal": goal,
                "acceptance": acceptance,
                "read_paths": list(read_paths),
                "write_paths": list(write_paths),
            },
            "untrusted_snapshot_files": files,
            "revision_feedback": feedback,
            "untrusted_previous_proposal": previous,
        }, sizes
