"""Verify ZIP selection and reproducibility on small synthetic payloads."""

import hashlib
import importlib.util
import zipfile
from pathlib import Path

import pytest


@pytest.fixture
def release(tmp_path):
    source = Path(__file__).resolve().parents[1] / "tools/build_release.py"
    spec = importlib.util.spec_from_file_location("build_release", source)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    builder.ROOT = tmp_path
    builder.DIST = tmp_path / "dist"
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "README_OFFLINE_RU.md.in").write_bytes(b"version @VERSION@ wheel @WHEEL_SHA256@")
    for path in ("requirements.lock", "requirements-sandbox.lock", "THIRD_PARTY.md", "LICENSE",
                 "tools/check_upgrade.py", "tools/verify_wheel.py"):
        (tmp_path / path).write_bytes(b"fixture\r\n")
    house = builder.DIST / "wheelhouse"
    house.mkdir(parents=True)
    for i in range(18):
        (house / f"demo-{i:02}.whl").write_bytes(bytes([i]))
    (tools / "wheelhouse-x64.sha256").write_text("".join(
        f"{builder.sha(p)}  wheelhouse/{p.name}\n" for p in sorted(house.iterdir())
    ), encoding="ascii")
    for suffix in ("-py3-none-any.whl", ".tar.gz"):
        (builder.DIST / (builder.PREFIX + suffix)).write_bytes(b"app")
    builder.checksums()
    builder.artifacts = {p.name: builder.sha(p) for p in builder.DIST.glob("hybrid_harness-*")}
    return builder


def test_offline_zip_is_repeatable_and_does_not_glob_the_project(release):
    dist = release.DIST
    (dist / "old-version.whl").write_bytes(b"ignore")
    (dist / "MONITOR.html").write_bytes(b"ignore")
    (release.ROOT / ".env").write_bytes(b"ignore")
    release.build_offline(release.artifacts)
    path = dist / (release.PREFIX + "-offline-x64.zip")
    original = path.read_bytes()
    with zipfile.ZipFile(path) as archive:
        assert len(archive.namelist()) == 28
        assert not any(name.endswith((".env", "MONITOR.html", "old-version.whl")) for name in archive.namelist())
        assert archive.read("LICENSE") == b"fixture\n"
        assert archive.read("requirements.lock") == b"fixture\n"
        assert archive.read("dist/SHA256SUMS") == (dist / "SHA256SUMS").read_bytes()
        readme = archive.read("README_OFFLINE_RU.md").decode()
        assert hashlib.sha256(b"app").hexdigest() in readme and release.VERSION in readme
    release.build_offline(release.artifacts)
    assert path.read_bytes() == original
    assert Path(str(path) + ".sha256").read_text().split() == [release.sha(path), path.name]


@pytest.mark.parametrize("filename", ["demo-02.whl", "unexpected.whl"])
def test_rebuilding_sums_cannot_authorize_an_unreviewed_dependency(release, filename):
    (release.DIST / "wheelhouse" / filename).write_bytes(b"changed")
    release.checksums()
    with pytest.raises(SystemExit, match="Unverified offline dependency|Unexpected or changed files"):
        release.build_offline(release.artifacts)
    assert not list(release.DIST.glob("*.zip"))


def test_offline_archive_uses_original_pins_if_manifest_changes(release, monkeypatch):
    original = release.offline_members

    def replace_dependency(artifacts):
        plan = original(artifacts)
        (release.DIST / "wheelhouse/demo-03.whl").write_bytes(b"changed")
        release.checksums()
        return plan

    monkeypatch.setattr(release, "offline_members", replace_dependency)
    with pytest.raises(SystemExit, match="Payload changed during packaging"):
        release.build_offline(release.artifacts)
    assert not list(release.DIST.glob("*.zip"))
