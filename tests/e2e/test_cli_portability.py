import json
import os
import subprocess
import sys
import time
import tomllib
from contextlib import contextmanager

import pytest

from hybrid_harness.errors import HarnessError
from hybrid_harness.ipc import request


@pytest.mark.integration
def test_cli_restarts_from_another_cwd_and_removes_only_managed_config(tmp_path):
    command = [sys.executable, "-I", "-B", "-X", "utf8", "-m", "hybrid_harness"]
    home = tmp_path / "Данные диспетчера"
    first_cwd = tmp_path / "Первый терминал"
    second_cwd = tmp_path / "Второй терминал"
    first_cwd.mkdir()
    second_cwd.mkdir()
    env = {name: os.environ[name] for name in (
        "PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR",
    ) if name in os.environ}
    env["HYBRID_HOME"] = str(home)

    def cli(*args, expected=0, cwd=second_cwd):
        complete = subprocess.run(
            [*command, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=35, encoding="utf-8",
        )
        assert complete.returncode == expected, complete.stdout + complete.stderr
        if expected:
            assert not complete.stdout
            return json.loads(complete.stderr)["error"]["code"]
        assert not complete.stderr
        return json.loads(complete.stdout)

    @contextmanager
    def foreground(cwd):
        with subprocess.Popen(
            [*command, "serve", "--workers", "5"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while True:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        pytest.fail("The dispatcher failed to start in the supplied directory")
                    try:
                        assert request(home, None, "health", {}, owner=True)["status"] == "ready"
                        break
                    except HarnessError as error:
                        assert error.code == "SERVICE_UNAVAILABLE"
                    time.sleep(.05)
                yield
                assert cli("stop", cwd=cwd)["status"] == "stopping"
                output, error = process.communicate(timeout=10)
                assert process.returncode == 0 and not error
                assert json.loads(output)["mode"] == "mock"
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=6)

    assert cli("status", "--project", "shop-a", "--json", expected=1) == "SERVICE_UNAVAILABLE"
    with foreground(first_cwd):
        existing = tmp_path / "Чужая папка"
        existing.mkdir()
        foreign = existing / "данные.txt"
        foreign.write_bytes(b"Keep this exact file")
        assert cli("demo", "init", "--project", "shop-a", "--root", str(existing), expected=1) == "ROOT_NOT_EMPTY"
        assert list(existing.iterdir()) == [foreign] and foreign.read_bytes() == b"Keep this exact file"

        root = tmp_path / "Repo с именем O'Brian"
        registered = cli("demo", "init", "--project", "shop-a", "--root", str(root), "--scenario", "shop")
        assert registered["root"] == str(root)
        duplicate = tmp_path / "Каталог без проекта"
        assert cli("demo", "init", "--project", "shop-a", "--root", str(duplicate),
                   expected=1) == "PROJECT_CONFLICT"
        assert not duplicate.exists()
        assert cli("init", "--project", "shop-b", "--root", str(root), expected=1) == "PROJECT_CONFLICT"

        original_config = b'\xef\xbb\xbf# kept by owner\r\n[mcp_servers.original]\r\ncommand = "original"'
        original_notes = "# Правила проекта\r\nСохранить текст".encode()
        configuration = root / ".codex" / "config.toml"
        configuration.parent.mkdir()
        configuration.write_bytes(original_config)
        notes = root / "AGENTS.md"
        notes.write_bytes(original_notes)
        preview = cli("codex", "install", "--project", "shop-a", "--dry-run")
        assert preview["changed"] and not preview["applied"]
        assert configuration.read_bytes() == original_config and notes.read_bytes() == original_notes
        installed = cli("codex", "install", "--project", "shop-a", "--apply")
        assert installed["applied"]
        settings = tomllib.loads(configuration.read_text(encoding="utf-8-sig"))
        assert settings["mcp_servers"]["hybrid"]["env"]["HYBRID_HOME"] == str(home)
        assert settings["mcp_servers"]["hybrid"]["args"] == ["mcp", "--project", "shop-a"]
        result = cli("demo", "run", "--project", "shop-a", "--workers", "5", "--wait")
        assert result["status"] == "accepted"
        run = result["run_id"]

    assert cli("status", "--project", "shop-a", "--run", run, "--json", expected=1) == "SERVICE_UNAVAILABLE"
    with foreground(second_cwd):
        state = cli("status", "--project", "shop-a", "--run", run, "--json", cwd=first_cwd)
        assert state["status"] == "accepted" and state["counts"] == {"accepted": 6}
        assert state["mock_calls"] == 7 and state["http_calls"] == 0
        assert state["runs"][0]["base_commit"] == registered["base_commit"]
        assert cli("codex", "uninstall", "--project", "shop-a", "--apply", cwd=first_cwd)["applied"]
        assert configuration.read_bytes() == original_config and notes.read_bytes() == original_notes
        assert sorted(path.name for path in configuration.parent.iterdir()) == ["config.toml"]
