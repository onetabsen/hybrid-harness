"""Rehearse a v1 -> current upgrade and a verified offline rollback on disposable data."""

import hashlib
import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from hybrid_harness.orchestration import Store
from hybrid_harness.orchestration.schema import MIGRATIONS


def snapshot(filename: Path, phase: str):
    with closing(sqlite3.connect(filename.as_uri() + "?mode=ro", uri=True)) as raw:
        assert raw.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not raw.execute("PRAGMA foreign_key_check").fetchall()
        version = raw.execute("PRAGMA user_version").fetchone()[0]
        count, total = raw.execute("SELECT COUNT(*), SUM(created_at) FROM projects").fetchone()
        return dict(phase=phase, version=version, count=count, sum=total)


def exercise(root: Path):
    original = root / "original"
    original.mkdir()
    filename = original / "state.sqlite3"
    settings = b'# preserved\r\n[preferences]\r\nlanguage = "ru"\r\n'
    (original / "profile.toml").write_bytes(settings)
    with closing(sqlite3.connect(filename)) as raw:
        for sql in MIGRATIONS[0]:
            raw.execute(sql)
        raw.execute("PRAGMA user_version = 1")
        raw.executemany("INSERT INTO projects VALUES (?, ?, '', ?)",
                        [("a", "demo-a", 7), ("b", "demo-b", 13)])
        raw.commit()
    before = snapshot(filename, "before")
    digest = hashlib.sha256(filename.read_bytes()).digest()
    staging = root / "staging"
    shutil.copytree(original, staging)
    target = staging / filename.name
    updated = Store(target)
    assert updated.project("a")["root"] == "demo-a"
    with updated.transaction() as raw:
        raw.execute("INSERT INTO projects (project_id, root, demo, created_at) VALUES ('c', 'demo-c', '', 8)")
    reopened = Store(target)
    assert reopened.project("c")["root"] == "demo-c"
    upgraded = snapshot(target, "upgraded")
    assert (staging / "profile.toml").read_bytes() == settings
    [backup] = staging.glob("state.sqlite3.v1.*.backup")
    # Open a clean destination so that a newer SQLite WAL cannot be replayed over the snapshot.
    rollback = root / "rollback"
    rollback.mkdir()
    shutil.copy2(backup, rollback / filename.name)
    shutil.copy2(original / "profile.toml", rollback / "profile.toml")
    restored = snapshot(rollback / filename.name, "restored")
    with closing(sqlite3.connect((rollback / filename.name).as_uri() + "?mode=ro", uri=True)) as raw:
        assert raw.execute("SELECT * FROM projects ORDER BY project_id").fetchall() == [
            ("a", "demo-a", "", 7), ("b", "demo-b", "", 13)]
    assert (rollback / "profile.toml").read_bytes() == settings
    assert hashlib.sha256(filename.read_bytes()).digest() == digest
    assert [before, upgraded, restored] == [
        dict(phase="before", version=1, count=2, sum=20),
        dict(phase="upgraded", version=len(MIGRATIONS), count=3, sum=28),
        dict(phase="restored", version=1, count=2, sum=20),
    ]
    return [before, upgraded, restored]


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this check without optimization")
    with tempfile.TemporaryDirectory(prefix="hh-upgrade-") as workdir:
        print(json.dumps(exercise(Path(workdir).resolve())))
