"""Synthetic and owner-defined numeric checks in an unprivileged WebAssembly guest."""

import importlib.metadata
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .._process import BACKGROUND_FLAGS
from ..contracts import Obj, decode, encode
from ..errors import HarnessError
from .expression import plain_utf8


def available() -> bool:
    try:
        return (importlib.metadata.version("wasi-python") == "0.1.8"
                and importlib.metadata.version("wasmtime") == "51.0.0")
    except importlib.metadata.PackageNotFoundError:
        return False


class IsolatedBoundary:
    """Pass only source bytes and numeric cases to a clean child without a Git checkout."""

    def __init__(self, home: Path):
        self.cache = home / "wasm"

    def prepare(self) -> tuple[str, str]:
        """Compile only the bundled CPython runtime on slow machines, without accepting any proposal."""
        return self._run("", prepare=True)

    def __call__(self, source: str, *, cancelled: threading.Event | None = None,
                 profile: Obj | None = None) -> tuple[str, str]:
        return self._run(source, prepare=False, cancelled=cancelled, profile=profile)

    def _run(self, source: str, *, prepare: bool, cancelled: threading.Event | None = None,
             profile: Obj | None = None) -> tuple[str, str]:
        unavailable = ("BLOCKED", "Verified WASI isolation unavailable")
        if not available():
            return "BLOCKED", "Install the pinned WASI runtime and driver"
        if len(source.encode()) > 2048:
            return "BLOCKED", "Source exceeds the isolated profile limit"
        if not plain_utf8(source):
            return "BLOCKED", "Expected plain UTF-8 without an encoding declaration"
        env = {k: os.environ[k] for k in ("SystemRoot", "SYSTEMROOT", "WINDIR") if k in os.environ}
        try:
            self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.cache.is_symlink() or self.cache.is_junction() or self.cache.resolve() != self.cache:
                return unavailable
            with tempfile.TemporaryDirectory(prefix="hh-wasi-") as workdir:
                env.update(TEMP=workdir, TMP=workdir, TMPDIR=workdir, HOME=workdir, USERPROFILE=workdir)
                deadline = time.monotonic() + (480 if prepare else 65)
                mode = ["--prepare"] if prepare else (["--function"] if profile is not None else [])
                payload = source.encode() if profile is None else encode({
                    "source": source, "function": profile["function"], "cases": profile["cases"],
                })
                with subprocess.Popen(
                    [sys.executable, "-I", "-B", "-X", "utf8", "-m",
                     "hybrid_harness.validation._guest", str(self.cache), *mode],
                    creationflags=BACKGROUND_FLAGS,
                    cwd=workdir, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                ) as proc:
                    pending: bytes | None = payload
                    try:
                        while time.monotonic() < deadline and not (cancelled and cancelled.is_set()):
                            try:
                                stdout, stderr = proc.communicate(input=pending, timeout=0.25)
                                break
                            except subprocess.TimeoutExpired:
                                pending = None
                        else:
                            if cancelled and cancelled.is_set():
                                return "BLOCKED", "Isolated validation was cancelled"
                            return "BLOCKED", "WASI host deadline reached. Run doctor --prepare-sandbox"
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.communicate()
            if proc.returncode:
                # Never echo an exception, user value, proposed code or guest stderr.
                detail = {2: "Rejected isolated profile input", 3: "WASI isolation probe failed",
                          4: "WASI instruction limit probe failed", 5: "WASI test did not complete"}
                return "BLOCKED", detail.get(proc.returncode, f"WASI host exited with status {proc.returncode}")
            if stderr or len(stdout) > 1024:
                return unavailable
            report = decode(stdout, 1024)
            if report.get("probe") is not True:
                return unavailable
            if prepare:
                return "PASS", "CPython WASI initialized. Isolation and fuel probes passed"
            if profile is not None:
                if type(report.get("function")) is not bool:
                    return unavailable
                if report["function"]:
                    return "PASS", "CPython WASI: all private acceptance cases passed"
                return "FAIL", "CPython WASI: a private case failed. Check bounds, rounding and result types"
            if report["boundary"] is True:
                return "PASS", "CPython WASI: isolated tests for 0, 1, 5, 10 and 11 passed"
            return "FAIL", "CPython WASI: incorrect result at the inclusive boundary"
        except (OSError, ValueError, subprocess.SubprocessError, KeyError, HarnessError, AttributeError):
            return unavailable
