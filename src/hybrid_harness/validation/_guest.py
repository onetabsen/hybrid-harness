"""Host of the restricted WASI runtime. The host never evaluates the proposed source."""

import ast
import json
import sys
from pathlib import Path

from .expression import plain_utf8, safe_function

# Separate guest and fresh memory for each invocation. No mounts, tools, root, inherited
# environment, writable filesystems or network. Never pass a source path or shell argument.
_PROBE = """
import os, socket
assert "DEEPSEEK_API_KEY" not in os.environ and "HYBRID_HOME" not in os.environ
for f in (lambda: open("/probe", "wb"), lambda: open("/.git/HEAD", "rb"),
          lambda: open("/tmp/write-test", "wb"), lambda: socket.socket()):
    try:
        f()
    except OSError:
        pass
    else:
        raise AssertionError
print("sealed")
"""
_BOUNDARY = """
import sys
scope = {"__builtins__": {}}
exec(compile(sys.stdin.buffer.read(), "limits.py", "exec"), scope)
func = scope["in_range"]
print("pass" if all(func(n) is expected for n, expected in
      [(0, False), (1, True), (5, True), (10, True), (11, False)]) else "fail")
"""

# This test runs inside the guest. The proposal's globals have no builtins or test data.
_FUNCTION = """
import sys, json
data = json.loads(sys.stdin.read())
scope = {"__builtins__": {}}
exec(compile(data["source"].encode("utf-8"), "proposal.py", "exec"), scope)
func = scope[data["function"]]
ok = True
for case in data["cases"]:
    try:
        actual = func(*case["args"])
    except ArithmeticError:
        ok = False
        break
    expected = case["expected"]
    if type(actual) is not type(expected) or actual != expected:
        ok = False
        break
print("pass" if ok else "fail")
"""


def main() -> int:
    import wasi_python as wasi

    custom = sys.argv[2:] == ["--function"]
    limit = 16_384 if custom else 2048
    source = sys.stdin.buffer.read(limit + 1)
    if len(source) > limit:
        return 2
    # The hidden boundary suite is valid only for this exact function-shaped fixture.
    shapes = {ast.dump(ast.parse(f"def in_range(value):\n return 1 <= value {op} 10\n")) for op in ("<", "<=")}
    prepare = sys.argv[2:] == ["--prepare"]
    if prepare and source:
        return 2
    if custom:
        payload = json.loads(source)
        if not safe_function(payload["source"], payload["function"], len(payload["cases"][0]["args"])):
            return 2
    elif not prepare:
        text = source.decode("utf-8")
        if not plain_utf8(text) or ast.dump(ast.parse(text)) not in shapes:
            return 2

    def execute(script: str, data: bytes = b""):
        return wasi.run(
            ["-c", script], root=False, env={}, grants=(), mounts=(), tools=None,
            stdin=data, fuel=400_000_000, deadline_s=4, memory_bytes=256 * 1024 * 1024,
            output_bytes=1024, cache_dir=Path(sys.argv[1]), max_open_files=32,
        )

    probe = execute(_PROBE)
    if probe.exit_code != 0 or probe.stdout != b"sealed\n" or probe.stderr or probe.trapped:
        return 3
    # Check that a runaway guest really is stopped by instruction accounting.
    if execute("while True: pass").trapped != "out of fuel":
        return 4
    if prepare:
        print(json.dumps({"probe": True}))
        return 0
    answer = execute(_FUNCTION if custom else _BOUNDARY, source)
    if (answer.exit_code != 0 or answer.stderr or answer.trapped or answer.truncated
            or answer.stdout not in (b"pass\n", b"fail\n")):
        return 5
    field = "function" if custom else "boundary"
    print(json.dumps({"probe": True, field: answer.stdout == b"pass\n"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
