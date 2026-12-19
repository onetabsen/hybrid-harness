"""Assemble a separate offline E30 folder from the checkout. Never start a provider."""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))
from tools.build_release import PREFIX, verify_wheel

FILES = (
    "AGENTS.md GUIDE_RU.md HANDOFF_NEXT_START.md README_RU.md START_CODEX_LOOP_RU.txt "
    "UPDATE_HARNESS_RU.md PREPARE_OFFLINE.cmd START_LOOP.cmd STATUS.cmd STOP_LOOP.cmd "
    "UPDATE_HARNESS.cmd WATCH_LOOP.cmd carry.py check_loop.py core.py dispatcher.py "
    "e30_mcp.py gates.json jobs.py next.py panel.py planner_cli.py review.py roles.json "
    "rolling.py selfcheck.py tasks.json watch_loop.py .gitignore .codex/config.toml"
).split() + [f".codex/agents/cad_s{i:02}.toml" for i in range(1,8)]


def sha(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def write(path, data):
    path.write_text(json.dumps(data, sort_keys=True, indent=2)+"\n", encoding="ascii")


def build():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor", type=Path, required=True, help="directory with the pinned wheels")
    parser.add_argument("--wheel", type=Path, required=True, help="local wheel built from this checkout")
    parser.add_argument("--output", type=Path, required=True, help="new E30_Loop folder")
    parser.add_argument("--baseline-hash", required=True, help="verified project tree SHA256 from handoff")
    args = parser.parse_args()
    target = args.output.absolute()
    if not re.fullmatch("[0-9a-f]{64}", args.baseline_hash):
        parser.error("Provide the original project tree digest from its trusted handoff")
    if target.exists() or target.is_symlink() or target.name != "E30_Loop":
        parser.error("Output must be a new E30_Loop folder")
    if target.resolve().is_relative_to(REPO) or target.parent.name in ("Cadence_E30", "E30_Next"):
        parser.error("Use a separate sibling outside the repository and previous projects")
    if args.wheel.name != f"{PREFIX}-py3-none-any.whl":
        parser.error("Wrong Hybrid Harness wheel version")
    verify_wheel(args.wheel)
    pins = {}
    manifest = REPO / "tools" / "wheelhouse-x64.sha256"
    for line in manifest.read_text(encoding="ascii").splitlines():
        checksum, name = line.split()
        whl = Path(name).name
        if not whl.startswith(("wasi_python-", "wasmtime-")):
            pins[whl] = checksum
    if len(pins) != 15:
        parser.error("Unexpected dependency set")
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        dest = Path(temp) / "E30_Loop"
        vendor = dest / "vendor"
        vendor.mkdir(parents=True)
        for f in FILES:
            p = dest / f
            p.parent.mkdir(parents=True, exist_ok=True)
            data = (HERE / f).read_bytes()
            if f.endswith(".cmd"):
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            p.write_bytes(data)
        for name, checksum in pins.items():
            shutil.copyfile(args.vendor / name, vendor / name)
            if sha(vendor / name) != checksum:
                parser.error(f"Digest mismatch for {name}")
        for doc in ("CHANGELOG.md", "THIRD_PARTY.md"):
            shutil.copyfile(REPO / doc, vendor / doc)
        shutil.copyfile(args.wheel, vendor / args.wheel.name)
        pins[args.wheel.name] = sha(vendor / args.wheel.name)
        write(vendor / "hashes.json", pins)
        (dest / "BASELINE.sha256").write_text(args.baseline_hash+"\n", encoding="ascii")
        write(dest / "KIT.json", {p.relative_to(dest).as_posix():sha(p)
                                  for p in dest.rglob("*") if p.is_file()})
        for check in (["next.py", "verify"], ["check_loop.py"]):
            subprocess.run([sys.executable,"-I","-S","-B","-X","utf8",*check],cwd=dest,check=True)
        # Discard only the dependency cache this build has just created under its temp folder.
        (dest / "state").rename(Path(temp) / "test-state")
        if target.exists() or target.is_symlink():
            parser.error("Destination was created concurrently")
        dest.rename(target)
    print("Prepared", target)


if __name__ == "__main__":
    build()
