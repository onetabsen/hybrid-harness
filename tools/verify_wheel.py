"""Install the local release offline in an unrelated venv and exercise only synthetic projects."""

import argparse
import hashlib
import json
import os
import platform
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
BACKGROUND_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_files():
    sums = {}
    for line in (DIST / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        checksum, name = line.split("  ", 1)
        path = DIST / name
        if not path.resolve().is_relative_to(DIST.resolve()) or path.is_symlink() or path in sums:
            raise RuntimeError("Unsafe release manifest")
        if sha(path) != checksum:
            raise RuntimeError(f"Digest mismatch: {path.name}")
        sums[path] = checksum
    if set((DIST / "wheelhouse").glob("*.whl")) - sums.keys():
        raise RuntimeError("Unverified dependency in wheelhouse")
    wheels = [p for p in sums if p.parent == DIST and p.suffix == ".whl"]
    if len(wheels) != 1:
        raise RuntimeError("Expect exactly one checked application wheel")
    return wheels[0]


def check(temp: Path, wheel: Path, target: Path, sandbox: bool) -> dict:
    venv = temp / "Clean Environment"
    env = {k: os.environ[k] for k in (
        "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "PATHEXT", "ComSpec", "COMSPEC",
        "LOCALAPPDATA", "APPDATA", "LC_ALL", "LANG",
    ) if k in os.environ}
    env.update(HOME=str(temp), USERPROFILE=str(temp), HYBRID_HOME=str(temp / "State"), PIP_NO_INDEX="1",
               PIP_NO_CACHE_DIR="1", PYTHONUTF8="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

    def run(*cmd, timeout=360, success=True, cwd=temp):
        proc = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, creationflags=BACKGROUND_FLAGS)
        if bool(proc.returncode == 0) != success:
            print(proc.stderr.decode("utf-8", "replace")[-500:], file=sys.stderr)
            raise RuntimeError(f"Unexpected exit from {Path(cmd[0]).name} {cmd[1]}")
        return proc.stdout if success else proc.stderr

    run(sys.executable, "-I", "-B", "-m", "venv", str(venv))
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    ctl = scripts / ("hybridctl.exe" if os.name == "nt" else "hybridctl")
    constraints = ROOT / ("requirements-sandbox.lock" if sandbox else "requirements.lock")
    run(python, "-I", "-m", "pip", "--disable-pip-version-check", "install", "--no-index",
        "--only-binary=:all:", "--find-links", str(DIST / "wheelhouse"), "-r", str(constraints), str(wheel))
    run(python, "-I", "-m", "pip", "check")
    migration = json.loads(run(python, "-I", "-B", str(ROOT / "tools/check_upgrade.py")))
    assert [item["phase"] for item in migration] == ["before", "upgraded", "restored"]
    imported = run(python, "-I", "-B", "-c", (
        "import sys, pathlib, hybrid_harness as h; from importlib.resources import files; "
        "assert pathlib.Path(h.__file__).resolve().is_relative_to(pathlib.Path(sys.prefix).resolve()); "
        "assert files(h).joinpath('resources/schemas/tools.v1.json').is_file(); print(h.__version__)"
    )).decode().strip()
    print("PASS offline wheel, pip check and installed resources", imported, flush=True)

    def cli(*args, **kw):
        return json.loads(run(ctl, *args, **kw))

    def git(root, *args):
        return run("git", "-c", f"core.hooksPath={os.devnull}", *args, cwd=root).decode().strip()

    def start():
        process = subprocess.Popen([ctl, "serve"], cwd=temp, env=env, stdout=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=BACKGROUND_FLAGS)
        lines = queue.Queue()
        threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
        try:
            assert json.loads(lines.get(timeout=60))["mode"] == "mock"
        except BaseException:
            process.kill()
            process.wait(15)
            raise
        return process

    def stop(process):
        if process.poll() is None:
            try:
                cli("stop")
                process.wait(timeout=55)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(15)
        assert process.returncode == 0

    doctor = cli("doctor", *(["--prepare-sandbox"] if sandbox else []), timeout=550)
    if sandbox:
        assert doctor["isolation"] == "PASS"
    assert doctor["api"] == "NOT_RUN"
    summary = {"version": imported, "wheel_sha256": sha(wheel), "environment": platform.system(),
               "python": doctor["python"], "git": doctor["git"], "sqlite": doctor["sqlite"],
               "offline_install": "PASS", "non_editable": True, "pip_check": "PASS", "runs": [],
               "live": "NOT_RUN", "codex_generation": "NOT_RUN", "codex_cost": "unknown",
               "migration": migration}
    fixtures = {"demo-a": temp / "Demo A", "demo-b": temp / "Тест Б"}
    if sandbox:
        fixtures["demo-python"] = temp / "Python boundary"
    baselines = {}
    exported = []
    service = start()
    try:
        for pid, root in fixtures.items():
            reg = cli("demo", "init", "--project", pid, "--root", root)
            assert reg["project_id"] == pid
            baselines[pid] = git(root, "rev-parse", "HEAD")
            assert cli("init", "--project", pid, "--root", root)["replayed"]
            capabilities = cli("call", "--project", pid, "capabilities")
            assert capabilities["project_id"] == pid and len(capabilities["tools"]) == 13
            assert capabilities["mode"] == "mock" and not capabilities["live"]
            profile = "full" if pid == "demo-b" else "compact"

            def manage(action, mode, project=pid, chosen=profile):
                return cli("codex", action, "--project", project, "--profile", chosen, mode)

            preview = manage("install", "--dry-run")
            assert preview["changed"] and not (root / ".codex").exists()
            assert manage("install", "--apply")["applied"]
            config = tomllib.loads((root / ".codex/config.toml").read_text(encoding="utf-8"))
            assert config["mcp_servers"]["hybrid"]["args"] == ["mcp", "--project", pid]
            assert manage("uninstall", "--dry-run")["changed"]
            assert manage("uninstall", "--apply")["applied"]
            assert not (root / ".codex").exists() and not (root / "AGENTS.md").exists()
            assert not git(root, "status", "--porcelain")
        summary["project_install_uninstall"] = list(fixtures)
        # Fetch the supplied example from the installed wheel, outside the project checkout.
        example = temp / "owner-cases.json"
        example.write_bytes(run(python, "-I", "-B", "-c", (
            "from importlib.resources import files; import sys; "
            "sys.stdout.buffer.write(files('hybrid_harness').joinpath('resources/examples/function-profile.json')"
            ".read_bytes())"
        )))
        profile_args = ["profile", "add", "--project", "demo-a", "--file", str(example)]
        planned = cli(*profile_args, "--dry-run")
        installed = cli(*profile_args, "--apply")
        assert not planned["applied"] and installed == {**planned, "applied": True}
        assert installed["cases"] == 7 and set(installed) == {"cases", "test_profile", "applied", "project_id"}
        test_task = temp / "profile-task.json"
        test_task.write_text(json.dumps({
            "schema_version": 1, "idempotency_key": "owner-preview", "task_key": "clamp", "kind": "edit",
            "goal": "Bound the integer", "acceptance": ["Handle empty intervals"], "risk": "low",
            "test_profile": installed["test_profile"], "max_output_tokens": 400, "depends_on": [],
            "write_paths": ["calc.py"], "read_paths": [],
        }), encoding="utf-8")
        assert not cli("submit", "--project", "demo-a", "--file", str(test_task), "--dry-run")["sent"]
        denied = cli("submit", "--project", "demo-b", "--file", str(test_task), "--dry-run", success=False)
        assert denied["error"]["code"] == "PROFILE_DENIED"
        summary["owner_profile"] = {"cases": installed["cases"], "cross_project": "PROFILE_DENIED"}
        cases = [("demo-a", 5, 6, 7), ("demo-b", 30, 30, 30), ("demo-b", 5, 30, 30)]
        if sandbox:
            cases.append(("demo-python", 1, 1, 2))
        for pid, workers, size, calls in cases:
            started = time.monotonic()
            result = cli("demo", "run", "--project", pid, "--provider", "mock", "--workers", str(workers),
                         "--wait", "--timeout", "300", timeout=350)
            duration = round(time.monotonic() - started, 3)
            rid = result["run_id"]
            assert result["counts"] == {"accepted": size} and result["mock_calls"] == calls
            assert result["http_calls"] == 0 and result["mock_peak"] <= workers
            if pid == "demo-b":
                assert result["mock_peak"] == workers and result["barrier"]["reached_ns"] > 0
            assert cli("cost", "--run", rid)["attempts"] == []
            report = cli("report", "--run", rid)
            report_json = json.loads(Path(report["json"]).read_bytes())
            assert all(a["source"] == "mock" for a in report_json["attempts"])
            if pid in {"demo-a", "demo-python"}:
                key = "discount" if pid == "demo-a" else "boundary"
                attempts = [a for a in report_json["attempts"] if a["task_key"] == key]
                assert [a["passed"] for a in attempts] == [False, True]
                assert [a["verdict"] for a in attempts] == ["revise", "approve"]
                assert attempts[1]["previous_attempt_id"] == attempts[0]["attempt_id"]
                assert attempts[0]["patch_sha256"] != attempts[1]["patch_sha256"]
                assert all(a["worktree"]["removed"] and a["worktree"]["detached"] for a in attempts)
                if pid == "demo-python":
                    assert [a["checks"][-1]["status"] for a in attempts] == ["FAIL", "PASS"]
            if pid == "demo-a":
                dry = cli("integrate", "--run", rid, "--dry-run")
                assert not dry["applied"] and not dry["merged"]
            integrated = cli("integrate", "--run", rid, "--apply")
            patch = Path(integrated["path"])
            assert integrated["patch_sha256"] == sha(patch) and not integrated["merged"]
            assert len(integrated["checks"]) == size and all(c["passed"] for c in integrated["checks"])
            git(fixtures[pid], "apply", "--check", str(patch))
            if pid == "demo-a":
                assert dry["patch_sha256"] == sha(patch)
                assert '"discount":{"percent":5}' in patch.read_text(encoding="utf-8")
                assert cli("integrate", "--run", rid, "--apply")["replayed"]
                foreign = cli("status", "--project", "demo-b", "--run", rid, success=False)
                assert foreign["error"]["code"] == "NOT_FOUND"
            monitor = cli("monitor", "--run", rid)
            dest = target / f"{pid}-{workers}"
            dest.mkdir(parents=True, exist_ok=True)
            for path in (patch, Path(integrated["manifest"]), Path(report["markdown"]), Path(report["json"])):
                shutil.copyfile(path, dest / path.name)
            exported.append((Path(monitor["path"]), dest, rid))
            assert git(fixtures[pid], "rev-parse", "HEAD") == baselines[pid]
            assert not git(fixtures[pid], "status", "--porcelain")
            item = {"project": pid, "run_id": rid, "workers": workers, "peak": result["mock_peak"],
                    "attempts": calls, "accepted": size, "duration_seconds": duration, "http_calls": 0,
                    "patch_sha256": sha(patch), "base_commit": baselines[pid], "source_clean": True,
                    "git_apply_check": "PASS", "revisions": result["revisions"]}
            print(json.dumps(item), flush=True)
            summary["runs"].append(item)
        assert summary["runs"][1]["patch_sha256"] == summary["runs"][2]["patch_sha256"]
    finally:
        stop(service)
    service = start()
    try:
        for _, _, rid in exported:
            assert cli("status", "--run", rid)["status"] == "accepted"
    finally:
        stop(service)
    for path, dest, rid in exported:
        body = path.read_text(encoding="utf-8")
        assert rid in body and '"online": false' in body and "Content-Security-Policy" in body
        assert str(temp) not in body and "DEEPSEEK_API_KEY" not in body
        shutil.copyfile(path, dest / "MONITOR.html")
    summary.update(restart="PASS", monitor="PASS", status="PASS")
    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sandbox", action="store_true", help="also install and run CPython WASI")
    args = parser.parse_args()
    if not __debug__:
        raise SystemExit("Run verification without optimization")
    wheel = verify_files()
    target = DIST / "evidence" / platform.system().lower()
    with tempfile.TemporaryDirectory(prefix="hh-clean-") as workdir:
        summary = check(Path(workdir).resolve(), wheel, target, args.sandbox)
    (target / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("PASS offline clean install, isolated projects, worktrees, review, candidate and restart")


if __name__ == "__main__":
    main()
