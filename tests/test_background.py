"""Guard against a console per Git invocation from a windowless Windows host."""

import ast
import os
import subprocess
from pathlib import Path

import hybrid_harness
from hybrid_harness import app, demo, workspace
from hybrid_harness._process import BACKGROUND_FLAGS


def test_background_children_use_explicit_windows_flags():
    assert BACKGROUND_FLAGS == (0x08000000 if os.name == "nt" else 0)
    package = Path(hybrid_harness.__file__).parent
    checked = set()
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes())):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if (not isinstance(node.func.value, ast.Name) or node.func.value.id != "subprocess"
                    or node.func.attr not in {"Popen", "run", "call", "check_call", "check_output"}):
                continue
            options = {k.arg: k.value for k in node.keywords}
            flags = options.get("creationflags")
            assert isinstance(flags, ast.Name) and flags.id == "BACKGROUND_FLAGS", (path.name, node.lineno)
            checked.add(path.name)
    assert {"app.py", "demo.py", "_git.py", "isolation.py", "codex_exec.py"} <= checked


def test_real_git_commands_are_guarded_before_creation(tmp_path, monkeypatch):
    launched = []
    real = subprocess.Popen

    def checked(*args, **kwargs):
        assert kwargs["creationflags"] == BACKGROUND_FLAGS
        if os.name == "nt":
            assert kwargs["creationflags"] & 0x08000000
        assert kwargs.get("shell", False) is False
        launched.append(Path(args[0][0]).stem.lower())
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", checked)
    assert app._version("git").startswith("git version ")
    repo = demo.create_repo(tmp_path / "synthetic", "shop")
    base = workspace.head(repo)
    assert workspace.read_snapshot(repo, base, ["spec/discount.md"]) == {
        "spec/discount.md": demo.initial_files("shop")["spec/discount.md"],
    }
    assert len(launched) >= 5 and set(launched) == {"git"}
