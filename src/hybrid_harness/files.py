"""Local state and owner-facing artifacts. Targets never come from executor responses."""

import hashlib
import os
import stat
import sys
import tempfile
from pathlib import Path

from .errors import HarnessError


def private_dir(path: Path) -> Path:
    path = path.absolute()
    if path.resolve() != path or path.is_symlink() or path.is_junction():
        raise HarnessError("UNSAFE_PATH", "State directories must not be links or junctions")
    if sys.platform == "win32":
        from .ipc._winacl import create_directory, has_private_acl

        path.parent.mkdir(parents=True, exist_ok=True)
        create_directory(path)
        if not has_private_acl(path, directory=True):
            raise HarnessError("INSECURE_HOME", "Choose an unused directory for private dispatcher state")
    else:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise HarnessError("INSECURE_HOME", "Use a private state directory owned by this user (mode 0700)")
    return path


def ensure_regular(path: Path) -> None:
    if path.absolute() != path.resolve() or path.is_symlink() or path.is_junction():
        raise HarnessError("UNSAFE_PATH", "Links or junctions are not allowed")
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise HarnessError("UNSAFE_PATH", "Expected an ordinary single-link file")


def atomic_write(path: Path, data: str | bytes, *, mode: int | None = None) -> None:
    ensure_regular(path)
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            pending.write(data)
            pending.flush()
            os.fsync(pending.fileno())
        except BaseException:
            pending.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        if mode is not None:
            temporary.chmod(stat.S_IMODE(mode))
        ensure_regular(path)
        temporary.replace(path)
        if sys.platform != "win32":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def project_dir(home: Path, project_id: str) -> Path:
    return home / "projects" / hashlib.sha256(project_id.encode("utf-8")).hexdigest()[:24]
