"""Foreground service lifecycle. The executable never installs a system service."""

import asyncio
import importlib.metadata
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from . import __version__
from ._process import BACKGROUND_FLAGS
from .errors import HarnessError


def home_dir() -> Path:
    override = os.environ.get("HYBRID_HOME")
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise HarnessError("INVALID_HOME", "HYBRID_HOME must be absolute")
        return path
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "HybridHarness"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "hybrid-harness"


def _version(command: str) -> str:
    exe = shutil.which(command)
    if not exe:
        return "unavailable"
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "HOME")
           if k in os.environ}
    try:
        done = subprocess.run([exe, "--version"], env=env, stdin=subprocess.DEVNULL,
                              creationflags=BACKGROUND_FLAGS,
                              cwd=tempfile.gettempdir(), capture_output=True, timeout=5, check=True)
        return done.stdout.decode("utf-8", "replace").splitlines()[0][:100]
    except (OSError, subprocess.SubprocessError, IndexError):
        return "unavailable"


def doctor(home: Path, *, api: bool = False) -> dict:
    from . import ipc
    from .validation.isolation import available

    report: dict = {
        "hybrid_harness": __version__, "python": platform.python_version(),
        "platform": platform.platform(), "sqlite": sqlite3.sqlite_version,
        "httpx": importlib.metadata.version("httpx"), "git": _version("git"), "codex": _version("codex"),
        "home": str(home), "mcp": "stdio", "mock": "available",
        "isolation": "WASI installed, checked at execution" if available() else "BLOCKED",
        "free_mib": shutil.disk_usage(tempfile.gettempdir()).free // (1024 * 1024),
        "api": "NOT_RUN",
    }
    try:
        report["dispatcher"] = ipc.request(home, None, "health", {}, owner=True)
    except HarnessError as exc:
        report["dispatcher"] = {"status": exc.code}
    if api:
        report["api"] = ipc.request(home, None, "check_api", {}, owner=True)
    return report


def serve(home: Path, *, workers=30, git_workers=4, test_workers=2, live_config: Path | None = None) -> int:
    from . import ipc
    from .approval import configure
    from .dispatch import Dispatcher
    from .files import private_dir
    from .service import Service
    from .validation.isolation import IsolatedBoundary

    home = private_dir(home)
    if os.environ.get("HYBRID_REVIEW_ONLY") == "1":
        raise HarnessError("RECURSION", "Review processes cannot start a dispatcher")
    stopped = threading.Event()
    ready = threading.Event()
    failures: list[Exception] = []
    loop: asyncio.AbstractEventLoop | None = None

    def handle(project_id, method, params, *, owner):
        if owner and method == "health":
            return {"status": "ready", "version": __version__, "slots": workers}
        if owner and method == "check_api":
            if provider is None or loop is None:
                raise HarnessError("LIVE_DISABLED", "Start a dispatcher with explicit owner approval first")
            future = asyncio.run_coroutine_threadsafe(provider.check_model(), loop)
            return {"status": "PASS", "model": future.result(timeout=90)}
        return service(project_id, method, params, owner=owner)

    # Acquire ownership before touching migrations, recovering leases, or loading live settings.
    with ipc.Server(home, handle) as server:
        approval = provider = ledger = None
        if live_config:
            approval, provider, ledger = configure(live_config.absolute(), home,
                                                  os.environ.get("DEEPSEEK_API_KEY", ""))
        engine = Dispatcher(
            home, slots=workers, git_slots=git_workers, test_slots=test_workers,
            provider=provider, live_project=approval.project_id if approval else None,
            ledger=ledger, authorization=approval, runtime=IsolatedBoundary(home),
        )
        service = Service(engine)
        service.shutdown = server.stop
        for project in engine.store.projects():
            ipc.register_project(home, project["project_id"])

        async def run():
            nonlocal loop
            loop = asyncio.get_running_loop()
            if provider is not None:
                try:
                    if not approval:
                        raise HarnessError("CONSENT_REQUIRED", "No live scope")
                    engine.store.project(approval.project_id)
                    await provider.check_model()
                except Exception:
                    await provider.aclose()
                    raise
            await engine.serve(ready=ready.set)

        def background():
            try:
                asyncio.run(run())
            except Exception as exc:
                failures.append(exc)
            finally:
                ready.set()
                server.stop()

        def watch():
            while not stopped.wait(3.0):
                service.refresh_monitors()

        worker = threading.Thread(target=background, name="hybrid-queue")
        monitor = threading.Thread(target=watch, name="hybrid-monitor")
        worker.start()
        monitor.start()
        try:
            if not ready.wait(100):
                raise HarnessError("SERVICE_TIMEOUT", "Dispatcher startup timed out")
            if not failures:
                print(json.dumps({"status": "ready", "mode": "live" if approval else "mock",
                                  "slots": workers, "git_slots": git_workers, "test_slots": test_workers}),
                      flush=True)
                server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stopped.set()
            engine.stop()
            server.stop()
            monitor.join()
            worker.join()
            service.refresh_monitors(online=False)
        if failures:
            if isinstance(failures[0], HarnessError):
                raise failures[0]
            print("Dispatcher stopped after an internal error.", file=sys.stderr)
            return 1
    return 0
