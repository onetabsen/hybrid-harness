"""Read fixed Git snapshots and create private commits from validated text edits."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from hybrid_harness.errors import HarnessError

from ._git import Git, Private, Source, has_commit, validate_commit
from ._paths import _key, path_set, validate_path, verify_write_target
from ._worktrees import detached_worktree

_TEXT_MODES = {"100644", "100755"}
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_MAX_FILE = 1024 * 1024
_MAX_TOTAL = 4 * _MAX_FILE
_MAX_DIFF = 2 * _MAX_TOTAL


class Candidate(TypedDict):
    commit: str
    diff: str
    patch_sha256: str


class Proposal(Candidate):
    base_commit: str
    files: dict[str, str]
    worktree: dict[str, str | bool]


@dataclass(frozen=True)
class Entry:
    mode: str
    oid: str


class Tree:
    def __init__(self, git: Git, commit: str) -> None:
        self.git = git
        self.commit = commit
        self.entries: dict[str, dict[str, list[tuple[str, Entry]]]] = {}

    def _entries(self, oid: str) -> dict[str, list[tuple[str, Entry]]]:
        if oid not in self.entries:
            data = self.git.run("ls-tree", "-z", oid).stdout
            entries: dict[str, list[tuple[str, Entry]]] = {}
            for record in data.split(b"\0"):
                if not record:
                    continue
                metadata, name = record.split(b"\t", 1)
                mode, _, object_id = metadata.decode("ascii").split(" ")
                basename = name.decode("utf-8", errors="surrogateescape")
                entries.setdefault(_key(basename), []).append((basename, Entry(mode, object_id)))
            self.entries[oid] = entries
        return self.entries[oid]

    def find(self, path: str) -> Entry | None:
        oid = self.commit
        components = path.split("/")
        for index, name in enumerate(components):
            entries = self._entries(oid).get(_key(name), [])
            if not entries:
                return None
            if len(entries) != 1 or entries[0][0] != name:
                raise HarnessError("PATH_CONFLICT", "The path aliases an existing Git tree entry.")
            entry = entries[0][1]
            if index == len(components) - 1:
                return entry
            if entry.mode != "040000":
                raise HarnessError("PATH_UNSAFE", "A parent component is not a tracked Git directory.")
            oid = entry.oid
        raise AssertionError("A validated path has at least one component.")

    def text(self, entry: Entry) -> tuple[str, bytes]:
        if entry.mode not in _TEXT_MODES:
            raise HarnessError("PATH_UNSAFE", "The snapshot path is not a regular Git file.")
        size = int(self.git.run("cat-file", "-s", entry.oid).stdout)
        if size > _MAX_FILE:
            raise HarnessError("PATCH_SIZE", "A snapshot file exceeds the size limit.")
        data = self.git.run("cat-file", "blob", entry.oid).stdout
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HarnessError("PATCH_TEXT", "The snapshot contains a non-UTF-8 file.") from exc
        if _encoded_text(text) != data:
            raise HarnessError("PATCH_TEXT", "Snapshot text could not be preserved.")
        return text, data


def _encoded_text(value: str) -> bytes:
    if not isinstance(value, str):
        raise HarnessError("PATCH_TEXT", "Only UTF-8 text with standard line and tab characters is allowed.")
    if len(value) > _MAX_FILE:
        raise HarnessError("PATCH_SIZE", "An edited file exceeds the size limit.")
    if any(
        (ord(character) < 32 and character not in "\r\n\t") or ord(character) == 127
        for character in value
    ):
        raise HarnessError("PATCH_TEXT", "Only UTF-8 text with standard line and tab characters is allowed.")
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HarnessError("PATCH_TEXT", "The edit contains an invalid Unicode character.") from exc
    if len(data) > _MAX_FILE:
        raise HarnessError("PATCH_SIZE", "An edited file exceeds the size limit.")
    return data


def head(root: Path) -> str:
    """Return the committed HEAD, regardless of the user index or working tree."""
    source = Source.open(root)
    result = source.git.run(
        "rev-parse", "--verify", "HEAD^{commit}",
        code="GIT_NO_HEAD", message="Create the first commit before taking a project snapshot.",
    )
    return validate_commit(result.stdout.decode("ascii").strip(), source.object_format)


def read_snapshot(
    root: Path,
    base_commit: str,
    paths: list[str],
    *,
    storage: Path | None = None,
    optional: bool = False,
) -> dict[str, str]:
    """Read approved UTF-8 blobs from the exact commit, without following links."""
    requested = path_set(paths)
    source = Source.open(root)
    base_commit = validate_commit(base_commit, source.object_format)
    private = Private.open(source, storage, create=False) if storage is not None else None
    git = source.git
    if private is not None and has_commit(private.git, base_commit):
        git = private.git
    elif not has_commit(git, base_commit):
        raise HarnessError("GIT_BASE_UNKNOWN", "The pinned base commit is unavailable in this project.")
    tree = Tree(git, base_commit)
    files: dict[str, str] = {}
    total_bytes = 0
    for path in sorted(requested):
        entry = tree.find(path)
        if entry is None:
            if not optional:
                raise HarnessError("PATH_UNTRACKED", "A requested path is absent from the pinned snapshot.")
            continue
        text, data = tree.text(entry)
        total_bytes += len(data)
        if total_bytes > _MAX_TOTAL:
            raise HarnessError("PATCH_SIZE", "The snapshot exceeds the total size limit.")
        files[path] = text
    return files


_FIELDS = {
    "create": {"operation", "path", "content"},
    "update": {"operation", "path", "base_sha256", "content"},
    "replace": {"operation", "path", "base_sha256", "old", "new"},
}


def _prepare_changes(
    tree: Tree, changes: list[dict], write_paths: set[str]
) -> dict[str, tuple[str, bytes]]:
    if not isinstance(changes, list) or len(changes) > 256:
        raise HarnessError("PATCH_INVALID", "Supply at most 256 text operations.")
    prepared: dict[str, tuple[str, bytes]] = {}
    total_bytes = 0
    for change in changes:
        if not isinstance(change, dict):
            raise HarnessError("PATCH_INVALID", "A text operation must be an object.")
        operation = change.get("operation")
        if not isinstance(operation, str) or operation not in _FIELDS or set(change) != _FIELDS[operation]:
            raise HarnessError("PATCH_INVALID", "A text operation has an invalid operation or fields.")
        path = validate_path(change["path"])
        if path not in write_paths:
            raise HarnessError("PATH_DENIED", "The operation targets a file outside its write grant.")
        if path in prepared:
            raise HarnessError("PATCH_INVALID", "Each file can be edited only once per proposal.")
        entry = tree.find(path)
        if operation == "create":
            if entry is not None:
                raise HarnessError("PATCH_CONFLICT", "The proposed new file already exists in the base.")
            data = _encoded_text(change["content"])
        else:
            if entry is None:
                raise HarnessError("PATH_UNTRACKED", "An edit targets a file absent from the pinned base.")
            before, original = tree.text(entry)
            expected = change["base_sha256"]
            if not isinstance(expected, str) or not _HASH.fullmatch(expected):
                raise HarnessError("PATCH_INVALID", "An edit requires the full SHA-256 of the original text.")
            if hashlib.sha256(original).hexdigest() != expected:
                raise HarnessError("PATCH_STALE", "The original file hash differs from the proposed base.")
            if operation == "update":
                data = _encoded_text(change["content"])
            else:
                old, new = change["old"], change["new"]
                _encoded_text(old)
                _encoded_text(new)
                first = before.find(old)
                if not old or first < 0 or before.find(old, first + 1) >= 0:
                    raise HarnessError("PATCH_CONFLICT", "A replacement fragment must occur exactly once.")
                data = _encoded_text(before[:first] + new + before[first + len(old):])
        total_bytes += len(data)
        if total_bytes > _MAX_TOTAL:
            raise HarnessError("PATCH_SIZE", "The proposed files exceed the total size limit.")
        prepared[path] = (entry.mode if entry is not None else "100644", data)
    return prepared


def _private(source: Source, storage: Path) -> Private:
    private = Private.open(source, storage, create=True)
    if private is None:
        raise HarnessError("GIT_STORAGE", "Could not initialize private workspace storage.")
    return private


def _commit(git: Git, base: str, entries: dict[str, Entry], message: str) -> str:
    git.run("read-tree", base)
    if entries:
        updates = b"".join(
            f"{entry.mode} {entry.oid}\t{path}\0".encode()
            for path, entry in sorted(entries.items())
        )
        git.run("update-index", "-z", "--index-info", data=updates)
    tree = git.run("write-tree").stdout.decode("ascii").strip()
    return git.run("commit-tree", tree, "-p", base, data=message.encode("ascii")).stdout.decode("ascii").strip()


def _candidate(git: Git, base: str, commit: str) -> Candidate:
    patch = git.run(
        "diff-tree", "-r", "-p", "--no-commit-id", "--no-color", "--no-ext-diff",
        "--no-textconv", "--no-renames", "--no-indent-heuristic", "--full-index", "--text",
        "--diff-algorithm=myers", "--src-prefix=a/", "--dst-prefix=b/", base, commit, "--",
    ).stdout
    if len(patch) > _MAX_DIFF:
        raise HarnessError("PATCH_SIZE", "The Git diff exceeds the size limit.")
    try:
        diff = patch.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HarnessError("PATCH_TEXT", "Git did not produce a UTF-8 diff.") from exc
    return {"commit": commit, "diff": diff, "patch_sha256": hashlib.sha256(patch).hexdigest()}


def apply_changes(
    root: Path,
    base_commit: str,
    changes: list[dict],
    write_paths: list[str],
    *,
    attempt_id: str,
    storage: Path,
) -> Proposal:
    """Validate a proposal, write its files in a detached worktree, and retain its private commit."""
    grants = path_set(write_paths)
    if not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 256:
        raise HarnessError("PATCH_INVALID", "A proposal requires a valid attempt identifier.")
    try:
        attempt = hashlib.sha256(attempt_id.encode("utf-8")).hexdigest()
    except UnicodeEncodeError as exc:
        raise HarnessError("PATCH_INVALID", "A proposal requires a valid attempt identifier.") from exc
    source = Source.open(root)
    base = validate_commit(base_commit, source.object_format)
    private = _private(source, storage)
    private.import_commit(source, base)
    prepared = _prepare_changes(Tree(private.git, base), changes, grants)
    with detached_worktree(private, base) as worktree:
        git = worktree.git(private)
        for path, (_, data) in prepared.items():
            target = verify_write_target(worktree.path, path)
            with target.open("xb") as handle:
                handle.write(data)
        entries = {}
        if prepared:
            paths = sorted(prepared)
            prefix = worktree.path.relative_to(git.directory)
            inputs = "".join((prefix / path).as_posix() + "\n" for path in paths)
            hashes = git.run("hash-object", "-w", "--no-filters", "--stdin-paths",
                             data=inputs.encode("utf-8")).stdout
            for path, oid in zip(paths, hashes.decode("ascii").splitlines(), strict=True):
                entries[path] = Entry(prepared[path][0], oid)
        commit = _commit(git, base, entries, f"Hybrid Harness attempt {attempt}\n")
        candidate = _candidate(private.git, base, commit)
        private.keep("patches", commit)
    return {
        **candidate,
        "base_commit": base,
        "files": {path: data.decode("utf-8") for path, (_, data) in prepared.items()},
        "worktree": worktree.evidence(),
    }


def _delta(git: Git, parent: str, commit: str) -> dict[str, tuple[Entry | None, Entry]]:
    records = git.run(
        "diff-tree", "-r", "--raw", "-z", "--no-abbrev", "--no-renames",
        "--no-commit-id", parent, commit, "--",
    ).stdout.split(b"\0")
    changes = {}
    for metadata, raw_path in zip(records[:-1:2], records[1:-1:2], strict=True):
        old_mode, new_mode, old_oid, new_oid, status = metadata[1:].decode("ascii").split(" ")
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if (
            validate_path(path) != path
            or new_mode not in _TEXT_MODES
            or status not in {"A", "M"}
            or (old_mode != new_mode if status == "M" else old_mode != "000000")
        ):
            raise HarnessError("PATCH_CONFLICT", "A proposal contains changes outside the text edit policy.")
        changes[path] = (Entry(old_mode, old_oid) if status == "M" else None, Entry(new_mode, new_oid))
    return changes


def compose(
    root: Path,
    base_commit: str,
    commits: list[str],
    *,
    storage: Path,
) -> Candidate:
    """Reconstruct a snapshot from accepted proposals in dependency order."""
    if not isinstance(commits, list) or len(commits) > 1024:
        raise HarnessError("PATCH_INVALID", "Supply at most 1024 accepted proposal commits.")
    source = Source.open(root)
    base = validate_commit(base_commit, source.object_format)
    private = _private(source, storage)
    private.import_commit(source, base)
    git = private.git
    accepted: set[str] = set()
    current: dict[str, Entry] = {}
    tree = Tree(git, base)
    for supplied in commits:
        commit = validate_commit(supplied, source.object_format)
        if commit in accepted:
            continue
        if not private.is_proposal(commit):
            raise HarnessError("PATCH_UNKNOWN", "An accepted proposal is unavailable in this project.")
        parents = git.run("rev-list", "--parents", "-n", "1", commit).stdout.decode("ascii").split()
        if len(parents) != 2:
            raise HarnessError("PATCH_CONFLICT", "A proposal must have a single base commit.")
        parent = parents[1]
        if parent != base and git.run("merge-base", "--is-ancestor", base, parent,
                                      check=False).returncode != 0:
            raise HarnessError("PATCH_STALE", "A proposal does not descend from the pinned run base.")
        # Check the whole dependency snapshot, including files untouched by this
        # proposal. A dependent proposal may have read any of those files.
        if parent != base:
            for path, (_, required) in _delta(git, base, parent).items():
                if current.get(path) != required:
                    raise HarnessError("PATCH_CONFLICT", "A proposal's dependency snapshot is missing or stale.")
        for path, (old, new) in _delta(git, parent, commit).items():
            present = current[path] if path in current else tree.find(path)
            if present != old:
                raise HarnessError("PATCH_CONFLICT", "Accepted proposals changed the same file independently.")
            current[path] = new
        accepted.add(commit)
    path_set(list(current), limit=4096)
    if not current:
        return _candidate(git, base, base)
    with detached_worktree(private, base) as worktree:
        snapshot = _commit(worktree.git(private), base, current, "Hybrid Harness composed snapshot\n")
        candidate = _candidate(git, base, snapshot)
        private.keep("snapshots", snapshot)
    return candidate
