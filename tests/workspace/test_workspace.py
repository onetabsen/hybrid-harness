import hashlib
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from hybrid_harness.errors import HarnessError
from hybrid_harness.workspace import (
    apply_changes,
    cleanup_worktrees,
    compose,
    head,
    path_key,
    read_snapshot,
    validate_path,
)
from hybrid_harness.workspace._git import Git, Private, Source
from hybrid_harness.workspace._worktrees import detached_worktree

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="Git is required")
windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows process working directory limit")


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
         "-c", "core.autocrlf=false", "-C", str(root), *args],
        input=data, capture_output=True, check=True,
    ).stdout


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def create(path: str, content: str) -> dict[str, str]:
    return {"operation": "create", "path": path, "content": content}


def update(path: str, before: str, content: str) -> dict[str, str]:
    return {"operation": "update", "path": path, "base_sha256": sha(before), "content": content}


def long_storage(tmp_path: Path) -> Path:
    # The private repo fits in MAX_PATH, but the nested linked worktree exceeds it.
    width = len(str(tmp_path).encode("utf-16-le")) // 2
    return tmp_path / ("Private area " + "x" * max(1, 135 - width))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "Проект A"
    root.mkdir()
    git(root, "init", "--quiet", "--template=")
    (root / "spec").mkdir()
    (root / "spec" / "Правило.txt").write_bytes("Процент\r\n".encode())
    (root / "tracked.txt").write_bytes(b"original\n")
    git(root, "add", "--all")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
        "commit", "--quiet", "-m", "Fixture")
    return root


@pytest.mark.parametrize("long_path", [False, pytest.param(True, marks=windows_only, id="long-path")])
def test_isolated_writes_from_pinned_snapshot(repo: Path, tmp_path: Path, long_path: bool) -> None:
    storage = long_storage(tmp_path) if long_path else tmp_path / "Private area"
    base = head(repo)
    (repo / "tracked.txt").write_bytes(b"staged\n")
    git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_bytes(b"dirty\n")
    (repo / "untracked.txt").write_bytes(b"untracked\n")
    status = git(repo, "status", "--porcelain")
    index = (repo / ".git" / "index").read_bytes()
    config = (repo / ".git" / "config").read_bytes()
    refs = git(repo, "show-ref")
    assert read_snapshot(repo, base, ["tracked.txt", "spec/Правило.txt", "untracked.txt"],
                         optional=True) == {"tracked.txt": "original\n", "spec/Правило.txt": "Процент\r\n"}
    proposal = apply_changes(
        repo, base, [update("tracked.txt", "original\n", "edited\r\n"),
                     create("rules/Скидка.json", '{"percent":5}\n')],
        ["tracked.txt", "rules/Скидка.json"], attempt_id="unique-attempt", storage=storage,
    )
    assert proposal["worktree"]["isolated"] and proposal["worktree"]["removed"]
    assert proposal["commit"] != base
    assert proposal["patch_sha256"] == sha(proposal["diff"])
    assert "+edited\r\n" in proposal["diff"]
    assert read_snapshot(repo, proposal["commit"], ["tracked.txt", "rules/Скидка.json"], storage=storage) == {
        "tracked.txt": "edited\r\n", "rules/Скидка.json": '{"percent":5}\n'
    }
    assert git(repo, "status", "--porcelain") == status
    assert (repo / ".git" / "index").read_bytes() == index
    assert (repo / ".git" / "config").read_bytes() == config
    assert git(repo, "show-ref") == refs
    assert head(repo) == base
    assert not (repo / "rules").exists()
    assert cleanup_worktrees(repo, storage=storage, retention_seconds=0) == []


def test_private_git_directory_with_long_unicode_home(repo: Path, tmp_path: Path) -> None:
    # Match the UTF-8 path length of a Windows runner with a Cyrillic HYBRID_HOME.
    padding = max(1, (140 - len(os.fsencode(tmp_path))) // 2)
    storage = tmp_path / ("Я" * padding)
    base = head(repo)
    proposal = apply_changes(
        repo, base, [create("new.txt", "ok\n")], ["new.txt"],
        attempt_id="long-home", storage=storage,
    )
    assert proposal["worktree"]["removed"]
    assert read_snapshot(repo, proposal["commit"], ["new.txt"], storage=storage) == {"new.txt": "ok\n"}
    assert head(repo) == base and not (repo / "new.txt").exists()


@windows_only
def test_long_worktree_index_requires_the_exact_back_reference(repo: Path, tmp_path: Path) -> None:
    source = Source.open(repo)
    private = Private.open(source, long_storage(tmp_path), create=True)
    assert private is not None
    base = head(repo)
    private.import_commit(source, base)

    with detached_worktree(private, base) as worktree:
        index = worktree.git(private).index_file
        assert index is not None
        reference = private.root / index.parent / "gitdir"
        original = reference.read_bytes()
        try:
            for pointer in (worktree.path / ".GIT", repo / ".git"):
                reference.write_bytes((pointer.as_posix() + "\n").encode("utf-8"))
                with pytest.raises(HarnessError, match="linked worktree index location is unsafe"):
                    worktree.git(private)
        finally:
            reference.write_bytes(original)


@pytest.mark.parametrize("path", [
    "../escape", "/absolute", "nest/../escape", "C:/file", "//server/share", r"\\server\share",
    "dir/file:stream", "dir//file", "./file", "trailing. ", "nul.txt", "com¹.log",
    "GIT~1/config", ".Git/config", ".codex/config.toml", ".github/WORKFLOWS/a.yml",
    "nested/Agents.md", "nested/.env.production", "trusted_tests/check.py", "path\x00name",
])
def test_rejects_protected_or_nonportable_paths(path: str) -> None:
    with pytest.raises(HarnessError):
        validate_path(path)


def test_case_and_unicode_grants_and_tree_collisions(repo: Path, tmp_path: Path) -> None:
    storage = tmp_path / "state"
    base = head(repo)
    assert validate_path("cafe\u0301.txt") == "café.txt"
    assert path_key("CAFÉ.TXT") == path_key("cafe\u0301.txt")
    with pytest.raises(HarnessError, match="aliases"):
        apply_changes(repo, base, [create("TRACKED.txt", "new")], ["TRACKED.txt"],
                      attempt_id="alias", storage=storage)
    with pytest.raises(HarnessError, match="conflicting case"):
        apply_changes(repo, base, [create("RULES/one", "new")], ["RULES/one", "rules/two"],
                      attempt_id="alias", storage=storage)
    with pytest.raises(HarnessError, match="also used as a directory"):
        apply_changes(repo, base, [], ["rules", "rules/one"], attempt_id="prefix", storage=storage)


def test_rejects_old_sha_undeclared_changes_and_ambiguous_fragment(repo: Path, tmp_path: Path) -> None:
    storage = tmp_path / "state"
    base = head(repo)
    with pytest.raises(HarnessError, match="original file hash"):
        apply_changes(repo, base, [update("tracked.txt", "stale\n", "new")], ["tracked.txt"],
                      attempt_id="stale", storage=storage)
    with pytest.raises(HarnessError, match="outside its write grant"):
        apply_changes(repo, base, [create("out.txt", "bad")], ["OUT.txt"],
                      attempt_id="grant", storage=storage)
    with pytest.raises(HarnessError, match="UTF-8 text"):
        apply_changes(repo, base, [create("out.txt", "\0data")], ["out.txt"],
                      attempt_id="binary", storage=storage)
    with pytest.raises(HarnessError, match="exactly once"):
        apply_changes(repo, base,
                      [{"operation": "replace", "path": "tracked.txt", "base_sha256": sha("original\n"),
                        "old": "i", "new": "o"}], ["tracked.txt"], attempt_id="ambiguous", storage=storage)
    with pytest.raises(HarnessError, match="complete lowercase"):
        read_snapshot(repo, "HEAD", ["tracked.txt"])
    with pytest.raises(HarnessError, match="outside the project"):
        apply_changes(repo, base, [], [], attempt_id="inside", storage=repo / "storage")
    assert not (repo / "storage").exists()


def test_hooks_filters_and_environment_are_ignored(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    tripwire = tmp_path / "executed"
    script = f"#!/bin/sh\nprintf executed > '{tripwire.as_posix()}'\n"
    for name in ("post-checkout", "reference-transaction", "post-index-change", "pre-commit"):
        hook = hooks / name
        hook.write_bytes(script.encode())
        hook.chmod(0o700)
    (repo / ".gitattributes").write_bytes(b"*.txt filter=tripwire diff=tripwire text eol=lf\n")
    git(repo, "add", ".gitattributes")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
        "commit", "--quiet", "-m", "Fixture attributes")
    trip_command = f"sh '{(hooks / 'post-checkout').as_posix()}'"
    git(repo, "config", "core.hooksPath", str(hooks))
    git(repo, "config", "filter.tripwire.clean", trip_command)
    git(repo, "config", "filter.tripwire.smudge", trip_command)
    git(repo, "config", "diff.tripwire.command", trip_command)
    template = tmp_path / "template"
    template.mkdir()
    shutil.copytree(hooks, template / "hooks")
    configs = tmp_path / "global-config"
    configs.write_text(f'[core]\n\thooksPath = "{hooks.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(configs))
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(template))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", trip_command)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "bogus.git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "bogus-index"))
    base = head(repo)
    assert read_snapshot(repo, base, ["tracked.txt"]) == {"tracked.txt": "original\n"}
    proposal = apply_changes(repo, base, [update("tracked.txt", "original\n", "kept\r\n")],
                             ["tracked.txt"], attempt_id="no-execution", storage=tmp_path / "state")
    assert "+kept\r\n" in proposal["diff"]
    assert not tripwire.exists()
    assert not (tmp_path / "bogus-index").exists()


def test_tracked_links_gitlinks_and_executable_mode(repo: Path, tmp_path: Path) -> None:
    storage = tmp_path / "state"
    original = head(repo)
    blob = git(repo, "hash-object", "-w", "--stdin", data=b"../outside.txt").decode().strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},link")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{original},submodule")
    git(repo, "update-index", "--chmod=+x", "tracked.txt")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
        "commit", "--quiet", "-m", "Tracked link modes")
    base = head(repo)
    (tmp_path / "outside.txt").write_bytes(b"outside\n")
    for name in ("link", "submodule"):
        with pytest.raises(HarnessError, match="regular Git file"):
            read_snapshot(repo, base, [name], optional=True)
        path = f"{name}/outside.txt"
        with pytest.raises(HarnessError, match="parent component"):
            apply_changes(repo, base, [create(path, "unexpected")], [path],
                          attempt_id=name, storage=storage)
    proposal = apply_changes(repo, base, [update("tracked.txt", "original\n", "edited\n")],
                             ["tracked.txt"], attempt_id="preserve-mode", storage=storage)
    assert any(line.startswith("index ") and line.endswith(" 100755") for line in proposal["diff"].splitlines())
    assert (tmp_path / "outside.txt").read_bytes() == b"outside\n"


def test_pinned_base_survives_branch_advancement_and_retry(repo: Path, tmp_path: Path) -> None:
    base = head(repo)
    storage = tmp_path / "state"
    (repo / "tracked.txt").write_bytes(b"branch moved\n")
    git(repo, "add", "tracked.txt")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
        "commit", "--quiet", "-m", "Move HEAD")
    new_head = head(repo)
    assert new_head != base
    change = update("tracked.txt", "original\n", "isolated\n")
    first = apply_changes(repo, base, [change], ["tracked.txt"], storage=storage, attempt_id="retry")
    second = apply_changes(repo, base, [change], ["tracked.txt"], storage=storage, attempt_id="retry")
    assert first["commit"] == second["commit"] and first["patch_sha256"] == second["patch_sha256"]
    assert first["worktree"]["id"] != second["worktree"]["id"]
    assert read_snapshot(repo, new_head, ["tracked.txt"]) == {"tracked.txt": "branch moved\n"}
    assert head(repo) == new_head
    with pytest.raises(HarnessError, match="does not descend"):
        compose(repo, new_head, [first["commit"]], storage=storage)


def test_composition_of_disjoint_and_dependent_proposals(repo: Path, tmp_path: Path) -> None:
    base = head(repo)
    storage = tmp_path / "state"

    def apply(version: str, change: dict[str, str], identity: str) -> str:
        return apply_changes(repo, version, [change], [change["path"]],
                             attempt_id=identity, storage=storage)["commit"]

    first = apply(base, create("rules/discount.json", "5\n"), "discount")
    second = apply(base, create("rules/delivery.json", "0\n"), "delivery")
    parents = compose(repo, base, [first], storage=storage)
    dependent = apply(parents["commit"], update("rules/discount.json", "5\n", "6\n"), "dependent")
    candidate = compose(repo, base, [second, first, dependent, dependent], storage=storage)
    assert candidate["patch_sha256"] == sha(candidate["diff"])
    assert "+6\n" in candidate["diff"]
    assert read_snapshot(repo, candidate["commit"], ["rules/discount.json", "rules/delivery.json"],
                         storage=storage) == {"rules/discount.json": "6\n", "rules/delivery.json": "0\n"}
    with pytest.raises(HarnessError, match="snapshot is missing"):
        compose(repo, base, [second, dependent], storage=storage)
    conflicting = apply(base, create("rules/discount.json", "bad\n"), "conflict")
    with pytest.raises(HarnessError, match="same file independently"):
        compose(repo, base, [first, conflicting], storage=storage)
    assert head(repo) == base


@pytest.mark.parametrize(("workers", "long_path"), [
    (5, False), (30, False), pytest.param(5, True, marks=windows_only, id="5-long-path"),
])
def test_parallel_attempts_have_distinct_worktrees(
    repo: Path, tmp_path: Path, workers: int, long_path: bool,
) -> None:
    base = head(repo)
    storage = long_storage(tmp_path) if long_path else tmp_path / "state"
    barrier = Barrier(workers, timeout=30)

    def apply(index: int) -> tuple[str, str]:
        path = f"rules/item-{index}.txt"
        barrier.wait()
        result = apply_changes(repo, base, [create(path, f"{index}\n")], [path],
                               attempt_id=f"parallel-{index}", storage=storage)
        assert result["worktree"]["removed"]
        return result["commit"], str(result["worktree"]["id"])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(apply, range(workers)))
    assert len({identity for _, identity in results}) == workers
    candidate = compose(repo, base, [commit for commit, _ in results], storage=storage)
    paths = [f"rules/item-{i}.txt" for i in range(workers)]
    assert read_snapshot(repo, candidate["commit"], paths, storage=storage) == {
        path: f"{i}\n" for i, path in enumerate(paths)
    }


def test_recovery_previews_orphan_and_never_touches_unknown_or_live_trees(repo: Path, tmp_path: Path) -> None:
    storage = tmp_path / "state"
    script = """
import os
import sys
from pathlib import Path
from hybrid_harness.workspace._git import Private, Source
from hybrid_harness.workspace._worktrees import detached_worktree

source = Source.open(Path(sys.argv[1]))
private = Private.open(source, Path(sys.argv[2]), create=True)
private.import_commit(source, sys.argv[3])
with detached_worktree(private, sys.argv[3]) as tree:
    print(tree.path, flush=True)
    sys.stdin.read(1)
    os._exit(72)
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"), "PYTHONUTF8": "1"}
    with subprocess.Popen([sys.executable, "-c", script, str(repo), str(storage), head(repo)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as child:
        try:
            assert child.stdout is not None
            worktree = Path(child.stdout.readline().decode().strip())
            assert (worktree / ".git").is_file()
            foreign = worktree.parent.parent / "attempt-unowned1"
            foreign.mkdir()
            (foreign / "note").write_bytes(b"do not remove")
            assert cleanup_worktrees(repo, storage=storage, retention_seconds=0) == []
            child.communicate(input=b"x", timeout=10)
            assert child.returncode == 72
        finally:
            if child.poll() is None:
                child.kill()
    assert cleanup_worktrees(repo, storage=storage) == []
    assert cleanup_worktrees(repo, storage=storage, retention_seconds=0) == [
        {"id": worktree.name, "state": "eligible"}
    ]
    assert worktree.exists()
    assert cleanup_worktrees(repo, storage=storage, dry_run=False, retention_seconds=0) == [
        {"id": worktree.name, "state": "removed"}
    ]
    assert not worktree.parent.exists()
    assert (foreign / "note").read_bytes() == b"do not remove"


def test_private_proposals_are_scoped_to_canonical_project(repo: Path, tmp_path: Path) -> None:
    second = tmp_path / "Second project"
    shutil.copytree(repo, second)
    storage = tmp_path / "state"
    base = head(repo)
    assert head(second) == base
    proposal = apply_changes(repo, base, [create("new.txt", "new\n")], ["new.txt"],
                             attempt_id="project-one", storage=storage)
    with pytest.raises(HarnessError, match="unavailable in this project"):
        read_snapshot(second, proposal["commit"], ["new.txt"], storage=storage)
    with pytest.raises(HarnessError, match="unavailable in this project"):
        compose(second, base, [proposal["commit"]], storage=storage)


def test_read_snapshot_checks_private_commit_once(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = tmp_path / "state"
    proposal = apply_changes(
        repo, head(repo), [create("new.txt", "new\n")], ["new.txt"],
        attempt_id="private-commit", storage=storage,
    )
    probes: list[tuple[Path | None, str]] = []
    original_run = Git.run

    def run(git: Git, *args: str, **kwargs):
        if args[:2] == ("cat-file", "-t"):
            probes.append((git.git_dir, args[2]))
        return original_run(git, *args, **kwargs)

    monkeypatch.setattr(Git, "run", run)
    commit = proposal["commit"]
    assert read_snapshot(repo, commit, ["new.txt"], storage=storage) == {"new.txt": "new\n"}
    assert probes == [(Path("repo.git"), commit)]


def test_empty_repository_has_no_snapshot(tmp_path: Path) -> None:
    git(tmp_path, "init", "--quiet", "--template=")
    with pytest.raises(HarnessError, match="first commit"):
        head(tmp_path)
