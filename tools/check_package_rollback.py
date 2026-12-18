"""Install two explicitly selected local wheels; check upgrade and rollback on synthetic state."""

import argparse
import hashlib
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing, contextmanager
from pathlib import Path

from hybrid_harness.files import private_dir

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect_db(home):
    path = home / "state.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as raw:
        assert raw.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not raw.execute("PRAGMA foreign_key_check").fetchall()
        return {"schema": raw.execute("PRAGMA user_version").fetchone()[0],
                "runs": raw.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                "accepted": raw.execute("SELECT COUNT(*) FROM tasks WHERE status='accepted'").fetchone()[0]}


def clone(source, target):
    private_dir(target)
    # The service is stopped. Generate fresh socket discovery, keys and locks at the destination.
    for path in source.rglob("*"):
        rel = path.relative_to(source)
        if rel.parts[0] == "ipc-v1":
            continue
        assert not path.is_symlink() and not path.is_junction()
        dest = target / rel
        if path.is_dir():
            private_dir(dest)
        else:
            assert path.is_file()
            shutil.copyfile(path, dest)
            assert sha(path) == sha(dest)
    assert inspect_db(target) == inspect_db(source)


def rehearse(temp, previous, current):
    env = {k: os.environ[k] for k in (
        "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "PATHEXT", "ComSpec", "COMSPEC",
        "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL",
    ) if k in os.environ}
    env.update(HOME=str(temp), USERPROFILE=str(temp), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               PYTHONUTF8="1", PIP_NO_INDEX="1", PIP_NO_CACHE_DIR="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    project = temp / "Project"

    def run(*cmd, settings=None):
        completed = subprocess.run(cmd, env=settings or env, cwd=temp, timeout=360, capture_output=True,
                                   stdin=subprocess.DEVNULL)
        if completed.returncode:
            raise RuntimeError(f"{Path(cmd[0]).name} failed in {cmd[1]}: {completed.stderr.decode()[-320:]}")
        return completed.stdout

    def install(name, wheel):
        venv = temp / name
        run(sys.executable, "-I", "-B", "-m", "venv", str(venv))
        scripts = venv / ("Scripts" if os.name == "nt" else "bin")
        python = scripts / ("python.exe" if os.name == "nt" else "python")
        run(python, "-I", "-m", "pip", "install", "--no-index", "--only-binary=:all:",
            "--find-links", str(DIST / "wheelhouse"), "-r", str(ROOT / "requirements.lock"), str(wheel))
        run(python, "-I", "-m", "pip", "check")
        return scripts / ("hybridctl.exe" if os.name == "nt" else "hybridctl")

    @contextmanager
    def serving(binary, home):
        settings = env | {"HYBRID_HOME": str(home)}

        def cli(*args):
            return json.loads(run(binary, *args, settings=settings))

        child = subprocess.Popen([binary, "serve"], env=settings, cwd=temp, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        lines = queue.Queue()
        threading.Thread(target=lambda: lines.put(child.stdout.readline()), daemon=True).start()
        try:
            assert json.loads(lines.get(timeout=60))["mode"] == "mock"
            yield cli
        finally:
            try:
                if child.poll() is None:
                    cli("stop")
                    child.wait(timeout=45)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(10)
            assert child.returncode == 0

    old, new = install("old", previous), install("new", current)
    active, saved, staging, rollback = (temp / n for n in ("active", "snapshot", "staging", "restored"))
    pid = "demo-a"

    def manage(cli):
        owner = project / "AGENTS.md"
        original = owner.read_bytes()
        assert cli("codex", "install", "--project", pid, "--apply")["applied"]
        assert cli("codex", "uninstall", "--project", pid, "--apply")["applied"]
        assert original == owner.read_bytes() and not (project / ".codex").exists()

    with serving(old, active) as cli:
        assert cli("demo", "init", "--project", pid, "--root", str(project))["project_id"] == pid
        (project / "AGENTS.md").write_bytes(b"# Original owner rules\r\n")
        manage(cli)
        first = cli("demo", "run", "--project", pid, "--workers", "5", "--wait", "--timeout", "240")
        assert first["counts"] == {"accepted": 6}
        run_id = first["run_id"]
        patch_sha = cli("integrate", "--run", run_id, "--apply")["patch_sha256"]
    before = inspect_db(active)
    assert before["runs"] == 1 and before["accepted"] == 6
    settings = project / "AGENTS.md"
    settings_snapshot = temp / "rules.bak"
    shutil.copyfile(settings, settings_snapshot)
    clone(active, saved)
    clone(saved, staging)
    with serving(new, staging) as cli:
        assert cli("status", "--run", run_id)["counts"] == {"accepted": 6}
        assert cli("integrate", "--run", run_id, "--dry-run")["patch_sha256"] == patch_sha
        manage(cli)
        second = cli("demo", "run", "--project", pid, "--workers", "5", "--wait", "--timeout", "240")
        assert second["run_id"] != run_id and second["counts"] == {"accepted": 6}
    upgraded = inspect_db(staging)
    assert upgraded["runs"] == 2 and upgraded["accepted"] == 12
    assert settings.read_bytes() == settings_snapshot.read_bytes()
    clone(saved, rollback)
    # Do not revert the newer DB in place. The previous binary opens a fresh copy of the old snapshot.
    shutil.copyfile(settings_snapshot, settings)
    with serving(old, rollback) as cli:
        assert cli("status", "--run", run_id)["counts"] == {"accepted": 6}
        assert cli("integrate", "--run", run_id, "--dry-run")["patch_sha256"] == patch_sha
        manage(cli)
    restored = inspect_db(rollback)
    assert before == restored == inspect_db(active) == inspect_db(saved)
    assert settings.read_bytes() == settings_snapshot.read_bytes()
    return {"status": "PASS", "previous_sha256": sha(previous), "current_sha256": sha(current),
            "old_run": run_id, "staging_only": second["run_id"], "patch_sha256": patch_sha,
            "before": before, "upgraded": upgraded, "restored": restored, "settings_restored": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", required=True, type=Path)
    parser.add_argument("--previous-sha256", required=True)
    args = parser.parse_args()
    if not __debug__:
        raise SystemExit("Run verification without optimization")
    previous = args.previous.absolute()
    if (previous.suffix != ".whl" or previous.resolve() != previous
            or sha(previous) != args.previous_sha256.lower()):
        raise SystemExit("Verify the previous wheel and supply its expected SHA-256")
    sys.path.insert(0, str(ROOT / "tools"))
    from verify_wheel import verify_files

    current = verify_files()
    if sha(previous) == sha(current):
        raise SystemExit("The rollback test needs two distinct builds")
    with tempfile.TemporaryDirectory(prefix="hh-rollback-") as workdir:
        print(json.dumps(rehearse(Path(workdir).resolve(), previous, current), indent=2))


if __name__ == "__main__":
    main()
