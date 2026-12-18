"""Own, lease, and remove temporary worktrees in private workspace storage."""

import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from hybrid_harness.errors import HarnessError

from ._git import Git, Private, Source, _regular_file, lease
from ._paths import is_directory, is_link

_ATTEMPT_ID = re.compile(r"attempt-[a-z0-9_]{8}\Z")
_OWNER = b"hybrid-harness worktree v1\n"


@dataclass
class Worktree:
    directory: Path
    detached: bool = False
    removed: bool = False

    @property
    def path(self) -> Path:
        # A unique basename also avoids races when Git names its own linked-worktree metadata.
        return self.directory / self.directory.name

    def git(self, private: Private) -> Git:
        # Windows CreateProcess cannot start Git in a working directory beyond MAX_PATH.
        if os.name != "nt" or len(str(self.path).encode("utf-16-le", errors="surrogatepass")) // 2 < 260:
            return Git(self.path)

        pointer = self.path / ".git"
        registry = private.root / "repo.git" / "worktrees"
        try:
            if not all(is_directory(path) for path in (self.directory, self.path, registry.parent, registry)):
                raise ValueError
            if not _regular_file(pointer) or pointer.stat().st_nlink != 1:
                raise ValueError
            value = pointer.read_text(encoding="utf-8")
            if not value.startswith("gitdir: ") or not value.endswith("\n"):
                raise ValueError
            name = value.removeprefix("gitdir: ").removesuffix("\n")
            metadata = Path(name)
            if (
                name.replace("\\", "/") != metadata.as_posix()
                or metadata.parent.parts != registry.parts
                or not re.fullmatch(re.escape(self.directory.name) + r"[0-9]*", metadata.name)
                or not is_directory(metadata)
                or metadata.resolve(strict=True).parts != metadata.parts
            ):
                raise ValueError
            reference = metadata / "gitdir"
            if (
                not _regular_file(reference)
                or reference.stat().st_nlink != 1
                or reference.read_text(encoding="utf-8").removesuffix("\n").replace("\\", "/")
                != pointer.as_posix()
            ):
                raise ValueError
            index = metadata / "index"
            try:
                if (
                    not _regular_file(index)
                    or index.stat().st_nlink != 1
                    or index.resolve(strict=True).parts != index.parts
                ):
                    raise ValueError
            except FileNotFoundError:
                pass
        except (OSError, RuntimeError, ValueError) as exc:
            raise HarnessError("GIT_STORAGE", "The linked worktree index location is unsafe.") from exc
        return Git(private.root, private.git.git_dir, index.relative_to(private.root))

    def evidence(self) -> dict[str, str | bool]:
        return {
            "id": self.directory.name,
            "isolated": self.detached,
            "detached": self.detached,
            "removed": self.removed,
        }

    def owned(self) -> bool:
        marker = self.directory / "owner"
        return (
            is_directory(self.directory)
            and _regular_file(marker)
            and marker.stat().st_size == len(_OWNER)
            and marker.read_bytes() == _OWNER
            and _regular_file(self.directory / "lease")
        )

    def verify_clearable(self) -> None:
        """Refuse links, junctions or unknown siblings before a preview or removal."""
        expected = {"owner", "lease", self.path.name}
        if any(child.name not in expected for child in self.directory.iterdir()):
            raise HarnessError("GIT_STORAGE", "The worktree directory contains unknown entries.")
        if self.path.exists() or self.path.is_symlink():
            if not is_directory(self.path):
                raise HarnessError("GIT_STORAGE", "The worktree location is unsafe.")
            for directory, children, files in os.walk(self.path, followlinks=False):
                for name in children + files:
                    if is_link((Path(directory) / name).lstat()):
                        raise HarnessError("GIT_STORAGE", "The worktree contains a link or junction.")

    def clear(self, private: Private, *, registered: bool) -> None:
        """Remove only this registered or owned tree."""
        self.verify_clearable()
        if registered:
            with _registry(private):
                private.git.run("worktree", "remove", "--force", str(self.path))
        elif self.path.exists():
            shutil.rmtree(self.path)

    def finish(self) -> None:
        # On Windows the lease must be closed before unlinking it. Only one attempt
        # ever uses this unique folder, and another cleanup can only remove it.
        (self.directory / "owner").unlink(missing_ok=True)
        (self.directory / "lease").unlink(missing_ok=True)
        self.directory.rmdir()
        self.removed = True


@contextmanager
def _registry(private: Private) -> Iterator[None]:
    # Git mutates a common worktrees directory even for independent detached
    # trees. Serialize these short operations across threads and processes.
    with lease(private.root / "import.lock", timeout=120) as acquired:
        if not acquired:
            raise HarnessError("GIT_STORAGE_BUSY", "The worktree registry is busy.")
        yield


def _registered(private: Private, path: Path) -> bool:
    with _registry(private):
        output = private.git.run("worktree", "list", "--porcelain", "-z").stdout
    return any(
        Path(os.fsdecode(value.removeprefix(b"worktree "))) == path
        for value in output.split(b"\0")
        if value.startswith(b"worktree ")
    )


@contextmanager
def detached_worktree(private: Private, base: str) -> Iterator[Worktree]:
    try:
        directory = Path(tempfile.mkdtemp(prefix="attempt-", dir=private.root / "attempts"))
        tree = Worktree(directory)
        (directory / "lease").write_bytes(b"\0")
        cleared = False
        try:
            with lease(directory / "lease") as acquired:
                if not acquired:
                    raise HarnessError("GIT_STORAGE_BUSY", "The newly allocated worktree is busy.")
                (directory / "owner").write_bytes(_OWNER)
                try:
                    with _registry(private):
                        private.git.run("worktree", "add", "--detach", "--no-checkout", "--quiet",
                                        str(tree.path), base,
                                        code="GIT_WORKTREE", message="Could not create an isolated Git worktree.")
                    tree.detached = True
                    yield tree
                finally:
                    try:
                        tree.clear(private, registered=tree.detached or _registered(private, tree.path))
                        cleared = True
                    except (OSError, HarnessError):
                        # The ownership marker survives for a later explicit cleanup.
                        pass
        finally:
            if cleared:
                try:
                    tree.finish()
                except OSError:
                    pass
    except OSError as exc:
        raise HarnessError("GIT_STORAGE", "Could not use the isolated worktree.") from exc


def cleanup_worktrees(
    root: Path,
    *,
    storage: Path,
    dry_run: bool = True,
    retention_seconds: float = 86_400,
) -> list[dict[str, str]]:
    """Preview or remove expired, unlocked worktrees registered by this project."""
    if not isinstance(retention_seconds, (float, int)) or not 0 <= retention_seconds < float("inf"):
        raise HarnessError("GIT_RETENTION", "Worktree retention must be a nonnegative finite duration.")
    source = Source.open(root)
    private = Private.open(source, storage, create=False)
    if private is None:
        return []
    cutoff = time.time() - retention_seconds
    results: list[dict[str, str]] = []
    try:
        attempts = sorted((private.root / "attempts").iterdir())
    except OSError as exc:
        raise HarnessError("GIT_STORAGE", "Could not enumerate the worktree registry.") from exc
    for path in attempts:
        if not _ATTEMPT_ID.fullmatch(path.name):
            continue
        tree = Worktree(path)
        try:
            if not tree.owned() or (path / "owner").stat().st_mtime > cutoff:
                continue
            with lease(path / "lease") as acquired:
                if not acquired:
                    continue
                if dry_run:
                    tree.verify_clearable()
                else:
                    tree.clear(private, registered=_registered(private, tree.path))
            if not dry_run:
                tree.finish()
        except FileNotFoundError:
            continue
        except (OSError, HarnessError):
            results.append({"id": path.name, "state": "blocked"})
        else:
            results.append({"id": path.name, "state": "eligible" if dry_run else "removed"})
    return results
