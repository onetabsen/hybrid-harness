import os
import sysconfig
import tomllib
from pathlib import Path

import pytest

from hybrid_harness import install
from hybrid_harness.errors import HarnessError


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "Проект А"
    root.mkdir()
    return {"root": str(root), "project_id": "install-a"}


def manage(tmp_path, project, operation="codex_install", *, profile="compact", apply=True):
    exe = Path(sysconfig.get_path("scripts")) / ("hybridctl.exe" if os.name == "nt" else "hybridctl")
    return install.manage(tmp_path / "state", project, operation=operation,
                          profile=profile, apply=apply, executable=str(exe))


def state(root):
    return {f.relative_to(root).as_posix(): f.read_bytes() for f in root.rglob("*") if f.is_file()}


@pytest.mark.parametrize(("profile", "roles"), [("compact", 2), ("full", 6)])
def test_exact_reversal_preserves_user_bytes_and_comments(tmp_path, project, profile, roles):
    root = Path(project["root"])
    agents = root / ".codex/agents"
    agents.mkdir(parents=True)
    (root / ".codex/config.toml").write_bytes(
        b'\xef\xbb\xbf# original\r\n[agents]\r\nmax_concurrent_threads_per_session = 3\r\n'
        b'[mcp_servers.own]\r\ncommand="my-app"'
    )
    (root / "AGENTS.md").write_bytes("# Проект\nМои инструкции".encode())
    (agents / "original.toml").write_text('name = "original"\n', encoding="utf-8")
    initial = state(root)
    preview = manage(tmp_path, project, profile=profile, apply=False)
    assert preview["changed"] and not preview["applied"] and len(preview["changes"]) == roles + 2
    assert state(root) == initial and not (tmp_path / "state").exists()
    applied = manage(tmp_path, project, profile=profile)
    assert applied["applied"] and (Path(applied["backup"]) / "AGENTS.md").read_bytes() == initial["AGENTS.md"]
    new = state(root)
    config = tomllib.loads(new[".codex/config.toml"].decode("utf-8-sig"))
    assert config["agents"]["max_concurrent_threads_per_session"] == 3
    assert config["mcp_servers"]["hybrid"]["args"] == ["mcp", "--project", project["project_id"]]
    assert config["mcp_servers"]["own"] == {"command": "my-app"}
    assert not manage(tmp_path, project, profile=profile)["changed"]
    assert manage(tmp_path, project, "codex_uninstall", apply=False)["changed"] and state(root) == new
    assert manage(tmp_path, project, "codex_uninstall")["applied"]
    assert state(root) == initial
    assert not manage(tmp_path, project, "codex_uninstall")["changed"]


def test_new_files_removed_external_edits_preserved(tmp_path, project):
    root = Path(project["root"])
    manage(tmp_path, project)
    with (root / "AGENTS.md").open("ab") as f:
        f.write(b"Saved user instructions\n")
    manage(tmp_path, project, "codex_uninstall")
    assert not (root / ".codex").exists()
    assert state(root) == {"AGENTS.md": b"Saved user instructions\n"}


def test_managed_edits_fail_closed_and_never_echo_secrets(tmp_path, project):
    root = Path(project["root"])
    manage(tmp_path, project)
    target = root / ".codex/config.toml"
    marker = "sk-" + "Q" * 27
    target.write_bytes(target.read_bytes().replace(b"startup_timeout_sec", 
                       f'# changed by user\n# secret={marker}\nstartup_timeout_sec'.encode()))
    prior = state(root)
    preview = manage(tmp_path, project, "codex_uninstall", apply=False)
    assert preview["conflicts"] and marker not in repr(preview) and "changed by user" in repr(preview)
    with pytest.raises(HarnessError, match="Managed content changed"):
        manage(tmp_path, project, "codex_uninstall")
    assert state(root) == prior


@pytest.mark.parametrize(("file", "content"), [
    (".codex/config.toml", '[mcp_servers.hybrid]\ncommand = "private"'),
    (".codex/agents/whatever.toml", 'name="hybrid_reviewer"'),
    (".codex/agents/hybrid_architect.toml", 'name="unrelated"'),
    (".codex/config.toml", "invalid toml\n"),
    ("AGENTS.md", "BEGIN HYBRID HARNESS MANAGED V1"),
])
def test_conflicts_before_first_write(tmp_path, project, file, content):
    path = Path(project["root"]) / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf8")
    prior = state(Path(project["root"]))
    with pytest.raises(HarnessError):
        manage(tmp_path, project)
    assert state(Path(project["root"])) == prior


def test_write_failure_rolls_back_without_deleting_foreign_files(tmp_path, project, monkeypatch):
    root = Path(project["root"])
    (root / "AGENTS.md").write_text("do not touch", encoding="utf-8")
    initial = state(root)
    original = install.atomic_write

    def fail(path, data, **kw):
        if path == root / ".codex/agents/hybrid_reviewer.toml":
            raise OSError("injected local filesystem failure")
        original(path, data, **kw)

    monkeypatch.setattr(install, "atomic_write", fail)
    with pytest.raises(OSError):
        manage(tmp_path, project)
    assert state(root) == initial


def test_hardlinked_config_is_never_overwritten(tmp_path, project):
    root = Path(project["root"])
    path = tmp_path / "other.md"
    path.write_bytes(b"untouched")
    os.link(path, root / "AGENTS.md")
    with pytest.raises(HarnessError, match="single-link"):
        manage(tmp_path, project)
    assert path.read_bytes() == b"untouched"
