"""Verify the installed Codex app-server's MCP client without making any model turn."""

import hashlib
import itertools
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path


@contextmanager
def connected(codex, repo, env):
    """Use a throwaway CODEX_HOME. Never change trust or send turn/start."""
    server = subprocess.Popen(
        [codex, "app-server", "--stdio", "--strict-config"], cwd=repo, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        received = queue.Queue()
        counter = itertools.count(1)

        def reader():
            try:
                for line in server.stdout:
                    received.put(json.loads(line))
            finally:
                received.put(None)

        threading.Thread(target=reader, daemon=True).start()

        def post(method, params, *, notify=False):
            number = next(counter)
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if not notify:
                message["id"] = number
            server.stdin.write(json.dumps(message).encode() + b"\n")
            server.stdin.flush()
            if notify:
                return None
            end = time.monotonic() + 40
            while time.monotonic() < end:
                item = received.get(timeout=max(0.1, end - time.monotonic()))
                if item is None:
                    raise RuntimeError("Codex app-server ended unexpectedly")
                if item.get("id") != number or "method" in item:
                    continue
                if "error" in item:
                    raise RuntimeError((method, str(item["error"])[:320]))
                return item["result"]
            raise TimeoutError(method)

        post("initialize", {"clientInfo": {"name": "hybrid_local_check", "version": "0.1.0"},
                            "capabilities": {"experimentalApi": True}})
        post("initialized", {}, notify=True)
        started = post("thread/start", {
            "cwd": str(repo), "ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never",
        })
        tid = started["thread"]["id"]
        tools = {}
        for _ in range(25):
            listing = post("mcpServerStatus/list", {"threadId": tid, "serverName": "hybrid"})
            tools = next((row["tools"] for row in listing["data"] if row["name"] == "hybrid"), {})
            if tools:
                break
            time.sleep(0.3)
        assert len(tools) == 13 and "capabilities" in tools

        def call(name, args=None, *, failure=False):
            assert name in tools
            result = post("mcpServer/tool/call", {
                "threadId": tid, "server": "hybrid", "tool": name, "arguments": args or {},
            })
            assert bool(result.get("isError")) is failure, result
            return json.loads(result["content"][0]["text"])

        yield call
    finally:
        server.stdin.close()
        try:
            server.wait(12)
        except subprocess.TimeoutExpired:
            server.terminate()
            server.wait(10)
        server.stdout.close()


def main():
    if not __debug__:
        raise SystemExit("Run verification without optimization")
    codex = shutil.which("codex")
    if not codex:
        raise SystemExit("Codex CLI is unavailable")
    ctl = Path(sys.executable).parent / ("hybridctl.exe" if os.name == "nt" else "hybridctl")
    with tempfile.TemporaryDirectory(prefix="hh-codex-") as directory:
        base = Path(directory).resolve()
        home, root, other = base / "service", base / "Demo A", base / "Тест Б"
        env = {k: os.environ[k] for k in (
            "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR",
            "PATHEXT", "ComSpec", "COMSPEC", "LOCALAPPDATA", "APPDATA",
        ) if k in os.environ}
        env.update(HYBRID_HOME=str(home), HOME=str(base), USERPROFILE=str(base), PYTHONUTF8="1", NO_COLOR="1",
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

        def command(*args, cwd=base, settings=env):
            result = subprocess.run(args, cwd=cwd, env=settings, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
            if result.returncode:
                raise RuntimeError(f"Local command failed ({result.returncode}): {result.stderr[:300]!r}")
            return json.loads(result.stdout)

        service = subprocess.Popen([ctl, "serve"], cwd=base, env=env, stdout=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL)
        try:
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(service.stdout.readline()), daemon=True).start()
            assert json.loads(ready.get(timeout=60))["mode"] == "mock"
            configs = {}
            for pid, repo in [("demo-a", root), ("demo-b", other)]:
                command(ctl, "demo", "init", "--project", pid, "--root", repo)
                command(ctl, "codex", "install", "--project", pid, "--apply")
                codex_home = base / ("isolated-" + pid)
                codex_home.mkdir(mode=0o700)
                # The installed fragment is valid in a separate, otherwise empty client configuration.
                (codex_home / "config.toml").write_bytes((repo / ".codex/config.toml").read_bytes())
                configs[pid] = env | {"CODEX_HOME": str(codex_home)}
                servers = command(codex, "mcp", "list", "--json", cwd=repo, settings=configs[pid])
                assert any(row["name"] == "hybrid" and row["enabled"] for row in servers)
            discount = json.loads(files("hybrid_harness").joinpath("resources/examples/discount.json").read_bytes())
            with connected(codex, root, configs["demo-a"]) as first:
                info = first("capabilities")
                assert info["project_id"] == "demo-a" and info["mode"] == "mock" and info["healthy"]
                ack = first("submit_task", discount)
                run, task = ack["run_id"], ack["task_ids"]["discount"]
                assert not ack["replayed"]
            with connected(codex, other, configs["demo-b"]) as foreign:
                assert foreign("capabilities")["project_id"] == "demo-b"
                denied = foreign("get_status", {"run_id": run}, failure=True)
                assert denied["error"]["code"] == "NOT_FOUND"
            with connected(codex, root, configs["demo-a"]) as again:
                replay = again("submit_task", discount)
                assert replay["run_id"] == run and replay["replayed"]
                end = time.monotonic() + 45
                while time.monotonic() < end:
                    status = again("get_status", {"run_id": run})
                    if status["status"] == "review_pending":
                        break
                    time.sleep(0.2)
                assert status["status"] == "review_pending"
                result = again("get_result", {"task_id": task})
                diff = again("get_diff", {"task_id": task})
                assert result["passed"] and '{"percent":5}' in diff["text"]
                assert hashlib.sha256(diff["text"].encode()).hexdigest() == result["patch_sha256"]
                checks = again("run_tests", {"task_id": task, "test_profile": "discount-data"})
                assert checks["passed"] and checks["state"] == "PASS"
                receipt = again("record_review", {"task_id": task, "decision": {
                    "verdict": "approve", "findings": [], "base_commit": result["base_commit"],
                    "patch_sha256": result["patch_sha256"],
                }})
                assert receipt["status"] == "accepted"
                done = again("get_status", {"run_id": run})
                assert done["counts"] == {"accepted": 1} and done["mock_calls"] == 1 and done["http_calls"] == 0
            candidate = command(ctl, "integrate", "--run", run, "--apply")
            assert candidate["patch_sha256"] == diff["sha256"] and not candidate["merged"]
            subprocess.run(["git", "apply", "--check", candidate["path"]], env=env,
                           cwd=root, check=True, timeout=20, capture_output=True)
            for pid, repo in [("demo-a", root), ("demo-b", other)]:
                command(ctl, "codex", "uninstall", "--project", pid, "--apply")
                assert not (repo / ".codex").exists() and not (repo / "AGENTS.md").exists()
            print(json.dumps({"status": "PASS", "transport": "codex app-server stdio", "app_server_processes": 3,
                              "project_configs": 2, "tools": len(info["tools"]), "run_id": run,
                              "cross_project": "NOT_FOUND", "resubmission": "replayed", "mock_calls": 1,
                              "http_calls": 0, "model_turns": 0, "tests": checks["state"],
                              "review": receipt["status"], "git_apply_check": "PASS",
                              "patch_sha256": candidate["patch_sha256"]}, indent=2))
        finally:
            if service.poll() is None:
                try:
                    command(ctl, "stop")
                    service.wait(12)
                finally:
                    if service.poll() is None:
                        service.terminate()
                        service.wait(10)
            service.stdout.close()


if __name__ == "__main__":
    main()
