"""Build the wheel from a verified sdist and write local release checksums. No uploads."""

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
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
PREFIX = f"hybrid_harness-{VERSION}"
EPOCH = 1797552000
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
                f"{PREFIX}.dist-info/entry_points.txt"}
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
            inspect(member.name, data)
            if member.isfile() and parts[1] not in {
                "docs", "tests", "tools", ".github", ".codex", "src", "templates", "examples", "schemas",
            } and not (len(parts) == 2 and parts[1] in {
                "AGENTS.md", "BRIDGE_RU.md", "CHANGELOG.md", "DEMO.html", "HYBRID_HARNESS_PROMPT.md",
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
        "README.md", "pyproject.toml", "requirements-dev.lock", "tools/verify_wheel.py",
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


def main():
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
        for source in (wheel, normalized):
            shutil.copyfile(source, DIST / source.name)
        print(f"PASS: sdist members {count}, wheel members {wheel_count}")
    checksums()


if __name__ == "__main__":
    main()
