"""Private endpoint discovery, per-scope credentials, and a process-owned lock."""

import errno
import hashlib
import os
import secrets
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from ..contracts import identifier
from ..errors import HarnessError

_PRIVATE = "IPC state must be owned by the current user and have private permissions"
_OPEN_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
KEY_SIZE = 32


def unavailable() -> HarnessError:
    return HarnessError("SERVICE_UNAVAILABLE", "The dispatcher is unavailable. Start hybridctl serve.")


def _check_path(path: Path, *, directory: bool, info: os.stat_result | None = None) -> None:
    info = path.lstat() if info is None else info
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not correct_type or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise HarnessError("IPC_PERMISSIONS", _PRIVATE)
    if sys.platform == "win32":
        from ._winacl import has_private_acl

        private = has_private_acl(path, directory=directory)
    else:
        private = info.st_uid == os.geteuid() and not info.st_mode & 0o077
    if not private:
        raise HarnessError("IPC_PERMISSIONS", _PRIVATE)


def runtime(home: Path, *, create: bool = False) -> Path:
    path = home.absolute() / "ipc-v1"
    try:
        if create:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if sys.platform == "win32":
                from ._winacl import create_directory

                create_directory(path)
            else:
                path.mkdir(mode=0o700, exist_ok=True)
        _check_path(path, directory=True)
    except FileNotFoundError:
        raise unavailable() from None
    except OSError:
        raise HarnessError("IPC_PERMISSIONS", _PRIVATE) from None
    return path


def _read(path: Path, limit: int) -> bytes:
    _check_path(path, directory=False)
    with open(path, "rb", opener=_open_read) as stream:
        _check_path(path, directory=False, info=os.fstat(stream.fileno()))
        return stream.read(limit + 1)


def _open_read(path: str | bytes, flags: int) -> int:
    return os.open(path, flags | _OPEN_FLAGS)


def _publish(path: Path, data: bytes, *, replace: bool) -> None:
    fd, filename = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _check_path(temporary, directory=False)
        if replace:
            os.replace(temporary, path)
        else:
            # Concurrent idempotent registrations must never replace a live key.
            with suppress(FileExistsError):
                if sys.platform == "win32":
                    os.rename(temporary, path)
                else:
                    os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def key_for(directory: Path, project: str | None, *, create: bool = False) -> bytes:
    if project is None:
        path = directory / "owner.key"
    else:
        # A digest avoids reserved Windows filenames and case-insensitive collisions.
        name = hashlib.sha256(identifier(project).encode("ascii")).hexdigest()
        path = directory / f"project-{name}.key"
    try:
        if create and not path.exists():
            _publish(path, secrets.token_bytes(KEY_SIZE), replace=False)
        value = _read(path, KEY_SIZE)
    except FileNotFoundError:
        if project is None:
            raise unavailable() from None
        raise HarnessError("PROJECT_NOT_REGISTERED", "Register this project with hybridctl init.") from None
    except OSError:
        raise HarnessError("IPC_PERMISSIONS", _PRIVATE) from None
    if len(value) != KEY_SIZE:
        raise HarnessError("IPC_PERMISSIONS", "The IPC credential is invalid")
    return value


def endpoint(directory: Path) -> int:
    try:
        value = _read(directory / "endpoint", 5)
        if 1 <= len(value) <= 5 and value.isdigit() and 1 <= (port := int(value)) <= 65535:
            return port
    except OSError:
        pass
    raise unavailable()


def publish_endpoint(directory: Path, port: int) -> None:
    _publish(directory / "endpoint", str(port).encode("ascii"), replace=True)


@contextmanager
def service_lock(directory: Path) -> Iterator[None]:
    path = directory / "service.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | _OPEN_FLAGS, 0o600)
    except OSError:
        raise HarnessError("IPC_PERMISSIONS", _PRIVATE) from None
    try:
        _check_path(path, directory=False, info=os.fstat(fd))
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise HarnessError("SERVICE_RUNNING", "A dispatcher already owns this state directory") from None
            raise HarnessError("IPC_PERMISSIONS", _PRIVATE) from None
        yield
    finally:
        os.close(fd)
