"""Build the wheel from a verified sdist and write local release checksums. No uploads."""

import argparse
import gzip
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
PREFIX = f"hybrid_harness-{VERSION}"
EPOCH = 1797638400
FORBIDDEN = {".venv", ".hybrid_local", ".env", ".git", "MONITOR.html", "live.toml", "auth.json",
             "private", "secrets", "__pycache__", "state.sqlite3", "build", "dist"}
UNSAFE = re.compile(
    rb"(?:\bsk-(?:proj-)?[a-zA-Z0-9_-]{20,}|\bgh[pousr]_[A-Za-z0-9]{28,}"
    rb"|\bAKIA[A-Z0-9]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    rb"|[A-Za-z]:[\\/]Users[\\/][^\\/\s\]\[]+[\\/]|/Users/[^/\s\[]+/)"
)
# Split these values so that even the regression suite in the sdist contains no complete marker.
MARKERS = (
    b"local-testing-" + b"credential-0001", b"SYNTHETIC_PROTECTED_" + b"VALUE_2345",
    b"UNNEEDED_" + b"HIDDEN_REASONING", b"hidden-response-" + b"marker-733",
    b"fictional-request-" + b"marker-88772", b"fictional-http-" + b"qa-marker",
)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect(name, data):
    path = PurePosixPath(name)
    if (path.is_absolute() or ".." in path.parts or "\\" in name or FORBIDDEN.intersection(path.parts)
            or path.suffix.lower() in {".db", ".key", ".sqlite", ".sqlite3", ".log", ".pem", ".pyc", ".pfx",
                                       ".dpapi", ".backup", ".whl", ".cwasm"}):
        raise SystemExit(f"Unexpected release member: {name}")
    if UNSAFE.search(data) or any(marker in data for marker in MARKERS):
        raise SystemExit(f"Private marker or personal path in {name}")
    for directory in {Path.home(), ROOT, Path(tempfile.gettempdir()).resolve()}:
        if len(str(directory)) > 6 and any(p.encode() in data for p in (str(directory), directory.as_posix())):
            raise SystemExit(f"Local machine path in {name}")


def verify_wheel(path):
    required = {"hybrid_harness/resources/schemas/task.v1.json",
                "hybrid_harness/resources/schemas/tools.v1.json",
                "hybrid_harness/resources/templates/agents/hybrid_reviewer.toml",
                "hybrid_harness/resources/templates/owner.example.toml",
                "hybrid_harness/resources/examples/discount.json", "hybrid_harness/monitor/monitor.tpl",
                f"{PREFIX}.dist-info/licenses/LICENSE", f"{PREFIX}.dist-info/entry_points.txt"}
    with zipfile.ZipFile(path) as wheel:
        if wheel.testzip() is not None or not required.issubset(wheel.namelist()):
            raise SystemExit("Broken wheel or missing package resources")
        names = set()
        for member in wheel.infolist():
            name = member.filename
            if (not name.startswith(("hybrid_harness/", f"{PREFIX}.dist-info/"))
                    or name.casefold() in names or (member.external_attr >> 16) & 0o170000 == 0o120000):
                raise SystemExit("Unexpected wheel entry")
            names.add(name.casefold())
            data = wheel.read(name)
            inspect(name, data)
            if name.startswith("hybrid_harness/") and not member.is_dir():
                origin = ROOT / "src" / name
                if origin.read_bytes() != data:
                    raise SystemExit("Wheel file does not match the source tree")
    return len(names)


def normalize(source, target):
    """Keep only files from the manifest. Remove local owner, timestamps and archive metadata."""
    names = set()
    with (tarfile.open(source) as incoming, target.open("wb") as file,
          gzip.GzipFile(filename="", mode="wb", fileobj=file, mtime=EPOCH) as zipped,
          tarfile.open(fileobj=zipped, mode="w") as outgoing):
        for member in sorted(incoming, key=lambda x: x.name):
            parts = PurePosixPath(member.name).parts
            if (not parts or parts[0] != PREFIX or not (member.isdir() or member.isfile())
                    or member.name.casefold() in names):
                raise SystemExit("Unexpected source entry")
            names.add(member.name.casefold())
            data = incoming.extractfile(member).read() if member.isfile() else b""
            if member.isfile() and parts[-1].endswith(".lock"):
                data = data.replace(b"\r\n", b"\n")
            inspect(member.name, data)
            if member.isfile() and parts[1] not in {
                "docs", "tests", "tools", ".github", ".codex", "src", "templates", "examples", "schemas",
            } and not (len(parts) == 2 and parts[1] in {
                "AGENTS.md", "BRIDGE_RU.md", "CHANGELOG.md", "DEMO.html", "HYBRID_HARNESS_PROMPT.md",
                "README.ru.md", "CONTRIBUTING.md", "LICENSE",
                "README.md", "SECURITY.md", "THIRD_PARTY.md", "MANIFEST.in", ".gitignore", ".gitattributes", ".env.example",
                "PKG-INFO", "setup.cfg", "pyproject.toml", "bridge.py", "relay_provider.py", "win_key.py",
                "check_bridge.py", "monitor.tpl", "requirements.lock", "requirements-sandbox.lock",
                "requirements-dev.lock", "CHECK.cmd", "START_CODEX_RU.txt", "START_DEEPSEEK.cmd",
                "START_MOCK.cmd", "STOP_BRIDGE.cmd",
            }):
                raise SystemExit("Unknown top-level source entry")
            clean = tarfile.TarInfo(member.name)
            clean.type = member.type
            clean.size = len(data)
            clean.mtime = EPOCH
            clean.mode = 0o755 if member.isdir() else 0o644
            outgoing.addfile(clean, io.BytesIO(data) if data else None)
    if not {f"{PREFIX}/{name}".casefold() for name in (
        "LICENSE", "README.md", "pyproject.toml", "requirements-dev.lock", "tools/verify_wheel.py",
        "tests/conftest.py", ".github/workflows/ci.yml", "src/hybrid_harness/dispatch.py",
    )} <= names:
        raise SystemExit("Missing sdist files")
    return len(names)


def checksums():
    files = [DIST / f"{PREFIX}-py3-none-any.whl", DIST / f"{PREFIX}.tar.gz"]
    files += sorted((DIST / "wheelhouse").glob("*.whl"))
    text = "".join(f"{sha(p)}  {p.relative_to(DIST).as_posix()}\n" for p in files)
    (DIST / "SHA256SUMS").write_bytes(text.encode())
    print(text.splitlines()[0])
    print(text.splitlines()[1])


def offline_members(artifacts):
    """Package the reviewed cross-platform runtime only, never the entire dist directory."""
    wheel = DIST / f"{PREFIX}-py3-none-any.whl"
    sdist = DIST / f"{PREFIX}.tar.gz"
    verified = {p: artifacts[p.name] for p in (wheel, sdist)}
    pinned = (ROOT / "tools/wheelhouse-x64.sha256").read_text(encoding="ascii")
    for row in pinned.splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  wheelhouse/([a-zA-Z0-9._+-]+\.whl)", row)
        if not match:
            raise SystemExit("Invalid offline wheel pin")
        dependency = DIST / "wheelhouse" / match[2]
        if dependency.is_symlink() or dependency.resolve() != dependency or sha(dependency) != match[1]:
            raise SystemExit(f"Unverified offline dependency: {dependency.name}")
        if dependency in verified:
            raise SystemExit("Duplicate offline wheel pin")
        verified[dependency] = match[1]
    if len(verified) != 20:
        raise SystemExit("Expected 18 distinct pinned x64 dependency wheels")
    manifest = "".join(f"{digest}  {p.relative_to(DIST).as_posix()}\n" for p, digest in verified.items())
    if (DIST / "SHA256SUMS").read_bytes() != manifest.encode("ascii"):
        raise SystemExit("Unexpected or changed files in the release manifest")
    members = {p.relative_to(ROOT).as_posix(): p for p in verified}
    for name in (
        "LICENSE", "THIRD_PARTY.md", "requirements.lock", "requirements-sandbox.lock",
        "tools/check_upgrade.py", "tools/verify_wheel.py",
    ):
        path = ROOT / name
        if path.resolve() != path or path.is_symlink():
            raise SystemExit(f"Unexpected link in offline kit: {name}")
        members[name] = path.read_bytes().replace(b"\r\n", b"\n")
    template = (ROOT / "tools/README_OFFLINE_RU.md.in").read_text(encoding="utf-8")
    members["README_OFFLINE_RU.md"] = template.replace("@VERSION@", VERSION).replace(
        "@WHEEL_SHA256@", verified[wheel],
    ).encode("utf-8")
    members["dist/SHA256SUMS"] = manifest.encode("ascii")
    return members, verified


def build_offline(artifacts):
    members, verified = offline_members(artifacts)
    target = DIST / f"{PREFIX}-offline-x64.zip"
    timestamp = datetime.fromtimestamp(EPOCH, UTC).timetuple()[:6]
    with tempfile.TemporaryDirectory(dir=DIST, prefix="offline-") as directory:
        staged = Path(directory) / target.name
        with zipfile.ZipFile(staged, "w") as archive:
            for name, member in sorted(members.items()):
                entry = zipfile.ZipInfo(name, timestamp)
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                if isinstance(member, Path):
                    with member.open("rb") as source, archive.open(entry, "w") as payload:
                        shutil.copyfileobj(source, payload)
                else:
                    inspect("SHA256SUMS" if name == "dist/SHA256SUMS" else name, member)
                    archive.writestr(entry, member, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
        with zipfile.ZipFile(staged) as archive:
            if archive.testzip() is not None or sorted(archive.namelist()) != sorted(members):
                raise SystemExit("Invalid offline ZIP")
            for path, digest in verified.items():
                with archive.open(path.relative_to(ROOT).as_posix()) as payload:
                    if hashlib.file_digest(payload, "sha256").hexdigest() != digest:
                        raise SystemExit("Payload changed during packaging")
        checksum = f"{sha(staged)}  {target.name}\n"
        staged.replace(target)
        readme = members["README_OFFLINE_RU.md"]
        for name, body in (("README_OFFLINE_RU.md", readme), (target.name + ".sha256", checksum.encode())):
            path = Path(directory) / name
            path.write_bytes(body)
            path.replace(DIST / name)
        print(checksum.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-x64", action="store_true", help="bundle pinned Windows and Linux wheels")
    options = parser.parse_args()
    if not __debug__:
        raise SystemExit("Run release verification without optimization")
    env = {**os.environ, "SOURCE_DATE_EPOCH": str(EPOCH), "PIP_NO_INDEX": "1", "PYTHONUTF8": "1"}
    for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "HYBRID_HOME"):
        env.pop(key, None)
    subprocess.run([sys.executable, "-I", "-B", "tools/export_resources.py", "--check"],
                   cwd=ROOT, env=env, check=True)
    DIST.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hh-release-") as workdir:
        work = Path(workdir)
        subprocess.run([sys.executable, "-I", "-B", "-m", "build", "--no-isolation", "--sdist",
                        "--outdir", str(work)], cwd=ROOT, env=env, check=True)
        sdist = work / f"{PREFIX}.tar.gz"
        normalized = work / "checked" / sdist.name
        normalized.parent.mkdir()
        count = normalize(sdist, normalized)
        with tarfile.open(normalized) as archive:
            archive.extractall(work / "source", filter="data")
        subprocess.run([sys.executable, "-I", "-B", "-m", "build", "--no-isolation", "--wheel",
                        "--outdir", str(work)], cwd=work / "source" / PREFIX, env=env, check=True)
        wheel = work / f"{PREFIX}-py3-none-any.whl"
        wheel_count = verify_wheel(wheel)
        artifacts = {p.name: sha(p) for p in (wheel, normalized)}
        for source in (wheel, normalized):
            shutil.copyfile(source, DIST / source.name)
        print(f"PASS: sdist members {count}, wheel members {wheel_count}")
    checksums()
    if options.offline_x64:
        build_offline(artifacts)


if __name__ == "__main__":
    main()
