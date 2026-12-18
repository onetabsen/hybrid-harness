"""Restricted Git processes and the private object store for a project."""

import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from hybrid_harness._process import BACKGROUND_FLAGS
from hybrid_harness.errors import HarnessError

from ._paths import is_directory, is_link

_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_LOCAL_CONFIG = (
    "-c", "core.hooksPath=" + os.devnull,
    "-c", "core.fsmonitor=false",
    "-c", "core.untrackedCache=false",
    "-c", "core.attributesFile=" + os.devnull,
    "-c", "core.protectHFS=true",
    "-c", "core.protectNTFS=true",
    "-c", "core.longpaths=true",
    "-c", "core.quotePath=true",
    "-c", "gc.auto=0",
    "-c", "maintenance.auto=false",
)


@lru_cache(maxsize=1)
def _git_program() -> str:
    filename = "git.exe" if os.name == "nt" else "git"
    for folder in os.get_exec_path():
        path = Path(folder.strip('"'))
        if path.is_absolute():
            candidate = path / filename
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate.resolve())
    raise HarnessError("GIT_UNAVAILABLE", "Git is unavailable on the executable search path.")


def _environment() -> dict[str, str]:
    # Do not pass keys, user Git overrides, or executable injection variables to Git.
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update({
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_AUTHOR_NAME": "Hybrid Harness",
        "GIT_AUTHOR_EMAIL": "hybrid-harness@localhost",
        "GIT_COMMITTER_NAME": "Hybrid Harness",
        "GIT_COMMITTER_EMAIL": "hybrid-harness@localhost",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
    })
    return env


@dataclass(frozen=True)
class Git:
    directory: Path
    git_dir: Path | None = None
    index_file: Path | None = None

    def run(
        self,
        *args: str,
        data: bytes | None = None,
        input_file: int | None = None,
        output_file: int | None = None,
        alternate: Path | None = None,
        code: str = "GIT_FAILED",
        message: str = "The isolated Git operation failed.",
        check: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        cmd = [_git_program(), "--no-pager", "--literal-pathspecs", *_LOCAL_CONFIG]
        if self.git_dir is not None:
            cmd.extend(["--git-dir", str(self.git_dir)])
        env = _environment()
        if self.index_file is not None:
            env["GIT_INDEX_FILE"] = self.index_file.as_posix()
        if alternate is not None:
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = json.dumps(alternate.as_posix(), ensure_ascii=False)
        try:
            result = subprocess.run(
                [*cmd, *args],
                creationflags=BACKGROUND_FLAGS,
                cwd=self.directory,
                env=env,
                input=data,
                stdin=None if data is not None else input_file or subprocess.DEVNULL,
                stdout=output_file or subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise HarnessError("GIT_TIMEOUT", "The local Git operation timed out.") from exc
        except OSError as exc:
            raise HarnessError("GIT_UNAVAILABLE", "Could not start Git.") from exc
        if check and result.returncode:
            raise HarnessError(code, message)
        return result


@dataclass(frozen=True)
class Source:
    root: Path
    git: Git
    git_dir: Path
    common_dir: Path
    objects: Path
    object_format: str

    @classmethod
    def open(cls, root: Path) -> "Source":
        try:
            if root.is_symlink() or root.is_junction() or root.absolute() != root.resolve(strict=True):
                raise HarnessError("UNSAFE_ROOT", "Project location has changed or contains a link.")
            root = root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise HarnessError("GIT_ROOT", "The project root is unavailable.") from exc
        if not root.is_dir():
            raise HarnessError("GIT_ROOT", "The project root must be a directory.")
        git = Git(root)
        output = git.run(
            "rev-parse", "--path-format=absolute", "--show-toplevel", "--absolute-git-dir",
            "--git-common-dir", "--show-object-format", "--git-path", "objects",
            code="GIT_ROOT", message="Select the root of a Git working tree.",
        ).stdout
        try:
            root_path, git_dir, common_dir, object_format, objects = output.decode("utf-8").splitlines()
            if Path(root_path).resolve() != root or object_format not in {"sha1", "sha256"}:
                raise ValueError
            return cls(root, git, Path(git_dir).resolve(), Path(common_dir).resolve(),
                       Path(objects).resolve(), object_format)
        except (UnicodeError, ValueError, OSError, RuntimeError) as exc:
            raise HarnessError("GIT_ROOT", "Git did not identify a supported project root.") from exc


def validate_commit(commit: str, object_format: str) -> str:
    length = 40 if object_format == "sha1" else 64
    if not isinstance(commit, str) or len(commit) != length or not _COMMIT.fullmatch(commit):
        raise HarnessError("GIT_COMMIT_INVALID", "Specify a complete lowercase Git commit ID.")
    return commit


def has_commit(git: Git, commit: str) -> bool:
    result = git.run("cat-file", "-t", commit, check=False)
    return result.returncode == 0 and result.stdout == b"commit\n"


def _regular_file(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and not is_link(info)


@contextmanager
def lease(path: Path, *, timeout: float = 0) -> Iterator[bool]:
    """Keep the one-byte lock open until a Git transaction finishes."""
    if not _regular_file(path):
        raise HarnessError("GIT_STORAGE", "The workspace lock is not a regular file.")
    deadline = time.monotonic() + timeout
    with path.open("r+b") as handle:
        acquired = False
        while not acquired:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield acquired


@dataclass(frozen=True)
class Private:
    root: Path
    git: Git
    object_format: str

    @classmethod
    def open(cls, source: Source, storage: Path, *, create: bool) -> "Private | None":
        try:
            if storage.is_symlink() or storage.is_junction() or storage.absolute() != storage.resolve():
                raise HarnessError("GIT_STORAGE", "Workspace storage cannot use links.")
            storage = storage.resolve()
            if any(storage.is_relative_to(path) for path in (source.root, source.git_dir,
                                                             source.common_dir, source.objects)):
                raise HarnessError("GIT_STORAGE", "Workspace storage must be outside the project.")
            parent = storage / "git-workspaces"
            key = hashlib.sha256(os.fsencode(os.path.normcase(str(source.root)))).hexdigest()
            root = parent / key
            marker = ("hybrid-harness Git workspace v1\n" + key + "\n").encode("ascii")
            if create:
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not parent.exists() and not parent.is_symlink():
                return None
            if not is_directory(parent):
                raise HarnessError("GIT_STORAGE", "The workspace storage directory is unsafe.")
            if create and not root.exists() and not root.is_symlink():
                with tempfile.TemporaryDirectory(prefix="new-", dir=parent) as temp:
                    staged = Path(temp) / "workspace"
                    staged.mkdir(mode=0o700)
                    Git(staged).run("init", "--bare", "--template=", "--quiet",
                                    "--object-format=" + source.object_format, "repo.git")
                    (staged / "owner").write_bytes(marker)
                    (staged / "import.lock").write_bytes(b"\0")
                    (staged / "attempts").mkdir(mode=0o700)
                    try:
                        staged.rename(root)
                    except OSError:
                        if not root.exists():
                            raise
            if not root.exists() and not root.is_symlink():
                return None
            if (
                not is_directory(root)
                or not _regular_file(root / "owner")
                or (root / "owner").read_bytes() != marker
                or not is_directory(root / "repo.git")
                or not is_directory(root / "attempts")
            ):
                raise HarnessError("GIT_STORAGE", "The workspace location is not owned by Hybrid Harness.")
        except (OSError, RuntimeError) as exc:
            raise HarnessError("GIT_STORAGE", "Could not open private workspace storage.") from exc
        # Git runs in the verified private root. Git for Windows limits the UTF-8
        # length of an explicit --git-dir even with core.longpaths enabled.
        return cls(root, Git(root, Path("repo.git")), source.object_format)

    def import_commit(self, source: Source, commit: str) -> None:
        """Copy the pinned objects once. Private snapshots survive source ref changes."""
        if has_commit(self.git, commit):
            return
        if not has_commit(source.git, commit):
            raise HarnessError("GIT_BASE_UNKNOWN", "The pinned base commit is unavailable in this project.")
        try:
            with lease(self.root / "import.lock", timeout=120) as acquired:
                if not acquired:
                    raise HarnessError("GIT_STORAGE_BUSY", "The private object store is busy.")
                if has_commit(self.git, commit):
                    return
                with tempfile.TemporaryFile(dir=self.root) as pack:
                    self.git.run("pack-objects", "--stdout", "--revs", "--quiet",
                                 data=(commit + "\n").encode("ascii"), output_file=pack.fileno(),
                                 alternate=source.objects)
                    pack.seek(0)
                    self.git.run("index-pack", "--stdin", input_file=pack.fileno())
                if not has_commit(self.git, commit):
                    raise HarnessError("GIT_BASE_UNKNOWN", "The pinned base could not be copied.")
                self.keep("bases", commit)
        except OSError as exc:
            raise HarnessError("GIT_STORAGE", "Could not copy the pinned snapshot.") from exc

    def keep(self, kind: str, commit: str) -> None:
        self.git.run("update-ref", f"refs/hybrid-harness/{kind}/{commit}", commit)

    def is_proposal(self, commit: str) -> bool:
        return self.git.run("show-ref", "--verify", "--quiet", f"refs/hybrid-harness/patches/{commit}",
                            check=False).returncode == 0
