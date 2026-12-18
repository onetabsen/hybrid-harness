"""Command-line client for the local Hybrid Harness dispatcher."""

import argparse
import json
import os
import sys
import sysconfig
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from ..errors import HarnessError


def _bounded(minimum: int, maximum: int) -> Callable[[str], int]:
    def convert(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            number = minimum - 1
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(f"Expected an integer between {minimum} and {maximum}")
        return number

    return convert


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="use JSON output (the default for one-shot commands)")
    parser = argparse.ArgumentParser(prog="hybridctl", parents=[common], allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(group, name, help_text, *, project=None):
        child = group.add_parser(name, parents=[common], help=help_text, allow_abbrev=False)
        if project is not None:
            child.add_argument("--project", required=project, metavar="ID")
        return child

    def plan(child):
        actions = child.add_mutually_exclusive_group(required=True)
        actions.add_argument("--dry-run", action="store_false", dest="apply", help="show the planned change")
        actions.add_argument("--apply", action="store_true", help="apply the planned local change")

    def root(child):
        child.add_argument("--root", type=Path, required=True, metavar="PATH")

    workers = _bounded(1, 30)
    doctor = add(commands, "doctor", "diagnose the local installation")
    doctor.add_argument(
        "--api", action="store_true", help="enable the separate API check",
    )
    doctor.add_argument("--prepare-sandbox", action="store_true", help="compile and probe the trusted WASI runtime")
    service = add(commands, "serve", "run the dispatcher in the foreground")
    service.add_argument("--workers", type=workers, default=30)
    service.add_argument("--git-workers", type=workers, default=4)
    service.add_argument("--test-workers", type=workers, default=2)
    service.add_argument("--live-config", type=Path, metavar="PATH")
    add(commands, "stop", "stop the local dispatcher")
    root(add(commands, "init", "register an existing Git project", project=True))
    add(commands, "mcp", "serve the project over MCP stdio", project=True)

    codex = add(commands, "codex", "manage the project integration").add_subparsers(
        dest="action", required=True,
    )
    for action in ("install", "uninstall"):
        integration = add(codex, action, f"{action} the managed Codex configuration", project=True)
        integration.add_argument("--profile", choices=("compact", "full"), default="compact")
        plan(integration)
    for action in ("plan", "review"):
        session = add(codex, action, "opt-in structured Codex " + action, project=True)
        if action == "plan":
            session.add_argument("--file", type=Path, required=True, metavar="PLAN_REQUEST")
        else:
            session.add_argument("--task", dest="task_id", required=True, metavar="ID")
        session.add_argument("--model", required=True, metavar="MODEL")
        session.add_argument("--approve-sha256", metavar="DIGEST")
        plan(session)

    demo = add(commands, "demo", "run the synthetic offline scenarios").add_subparsers(
        dest="action", required=True,
    )
    fixture = add(demo, "init", "create a synthetic Git project", project=True)
    root(fixture)
    fixture.add_argument("--scenario", choices=("shop", "load", "python"))
    launch = add(demo, "run", "submit the synthetic task graph", project=True)
    launch.add_argument("--provider", choices=("mock",), default="mock")
    launch.add_argument("--workers", type=workers, default=5)
    launch.add_argument("--idempotency-key", metavar="KEY")
    launch.add_argument("--wait", action="store_true", help="wait for a final status")
    launch.add_argument("--timeout", type=_bounded(1, 3600), default=120, metavar="SECONDS")

    submit = add(commands, "submit", "validate and submit a task or batch", project=True)
    submit.add_argument("--file", type=Path, required=True, metavar="PATH")
    submit.add_argument("--dry-run", action="store_true", help="preview allowed context without submitting")
    context = add(commands, "context", "preview the exact pending context and feedback hashes", project=False)
    context.add_argument("--task", dest="task_id", required=True, metavar="ID")
    call = add(commands, "call", "invoke a versioned MCP tool with project permissions", project=True)
    call.add_argument("tool")
    call.add_argument("--file", type=Path, metavar="PATH")
    status = add(commands, "status", "show queue, work and review state", project=False)
    status.add_argument("--run", dest="run_id", metavar="ID")
    status.add_argument("--watch", action="store_true", help="refresh a text dashboard until interrupted")
    cost = add(commands, "cost", "show costs and outstanding reservations", project=False)
    cost.add_argument("--run", dest="run_id", metavar="ID")
    cost.add_argument("--task", dest="task_id", metavar="ID")
    cost.add_argument("--day", metavar="YYYY-MM-DD")
    for paged in (status, cost):
        paged.add_argument("--cursor", type=_bounded(0, 2**31 - 1))
        paged.add_argument("--limit", type=_bounded(1, 100))
    status.add_argument("--state", metavar="STATE")
    monitor = add(commands, "monitor", "export the autonomous HTML monitor", project=False)
    monitor.add_argument("--run", dest="run_id", metavar="ID")
    for name in ("resume", "integrate", "review-packet", "report", "refresh", "retry"):
        run = add(commands, name, f"{name} a specific run", project=False)
        run.add_argument("--run", dest="run_id", required=True, metavar="ID")
        if name in {"integrate", "refresh", "retry"}:
            plan(run)
        if name == "retry":
            run.add_argument("--file", type=Path, help="stopped task with additional read grants")
    cancel = add(commands, "cancel", "cancel a task", project=False)
    cancel.add_argument("--task", dest="task_id", required=True, metavar="ID")
    cancel.add_argument("--reason", default="Cancelled by the local owner")
    review = add(commands, "review", "record the local owner's decision", project=False)
    review.add_argument("--task", dest="task_id", required=True, metavar="ID")
    review.add_argument("--file", type=Path, required=True, metavar="PATH")
    review.add_argument("--apply", action="store_true", required=True)
    reconcile = add(commands, "reconcile", "record a confirmed provider charge", project=True)
    reconcile.add_argument("--attempt", dest="attempt_id", required=True, metavar="ID")
    reconcile.add_argument("--actual-micros", type=_bounded(0, 2**63 - 1), required=True)
    reconcile.add_argument("--currency", required=True)
    reconcile.add_argument("--apply", action="store_true", required=True)
    profiles = add(commands, "profile", "manage owner-defined test profiles").add_subparsers(
        dest="action", required=True,
    )
    profile = add(profiles, "add", "register hidden Python acceptance cases", project=True)
    profile.add_argument("--file", type=Path, required=True, metavar="PATH")
    plan(profile)
    cleanup = add(commands, "cleanup", "review or remove owned temporary worktrees", project=True)
    cleanup.add_argument("--retention-seconds", type=_bounded(0, 2**31 - 1), default=86400)
    plan(cleanup)
    return parser


def _read_payload(path: Path) -> dict:
    from ..contracts import MAX_WIRE, decode

    try:
        with path.open("rb") as file:
            payload = decode(file.read(MAX_WIRE + 1))
    except OSError:
        raise HarnessError("INPUT_UNAVAILABLE", "Could not read the JSON input file") from None
    if not isinstance(payload, dict):
        raise HarnessError("INVALID_ARGUMENT", "Expected a JSON object in the input file")
    return payload


def _fields(args: argparse.Namespace, *names: str) -> dict:
    return {name: getattr(args, name) for name in names if getattr(args, name) is not None}


def _print_json(value: dict, stream: TextIO) -> None:
    # Redirected streams can inherit an ANSI code page on Windows. Emit ASCII-safe
    # JSON there so consumers using UTF-8 and older PowerShell agree on all paths.
    encoding = (stream.encoding or "utf-8").lower().replace("-", "")
    print(json.dumps(value, ensure_ascii=encoding != "utf8", indent=2, allow_nan=False), file=stream, flush=True)


def _demo_wait(rpc: Callable, run_id: str, timeout: int) -> tuple[dict, int]:
    deadline = time.monotonic() + timeout
    while True:
        result = rpc("get_status", {"run_id": run_id}) | {"run_id": run_id}
        state = result.get("status")
        if state in {"accepted", "failed", "cancelled", "partial", "blocked"}:
            return result, int(state != "accepted")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            error = HarnessError("WAIT_TIMEOUT", "The demo run did not finish before the wait deadline")
            return result | {"error": error.as_dict()}, 1
        time.sleep(min(0.25, remaining))


def _operation(args: argparse.Namespace) -> tuple[str, dict]:
    from ..contracts import TOOLS, validate

    command = args.command
    fields: tuple[str, ...]
    if command in {"status", "cost", "monitor"}:
        fields = ("run_id", "task_id", "day") if command == "cost" else ("run_id",)
        if command in {"status", "cost"}:
            fields += ("cursor", "limit")
        if command == "status":
            fields += ("state",)
        params = _fields(args, *fields)
        if not args.project and not (params.get("run_id") or params.get("task_id")):
            raise HarnessError("INVALID_ARGUMENT", "Specify --project or a run/task identifier")
        return {"status": "get_status", "cost": "get_cost", "monitor": "monitor"}[command], params
    if command in {"resume", "review-packet", "integrate", "report", "refresh", "retry"}:
        fields = ("run_id", "apply") if command in {"integrate", "refresh", "retry"} else ("run_id",)
        params = _fields(args, *fields)
        if command == "retry" and args.file:
            params["task"] = validate("task", _read_payload(args.file))
        return command.replace("-", "_"), params
    if command == "cancel":
        return "cancel_task", validate("cancel_task", _fields(args, "task_id", "reason"))
    if command == "context":
        return "context_preview", _fields(args, "task_id")
    if command == "review":
        decision = validate("review", _read_payload(args.file))
        return "owner_review", _fields(args, "task_id", "apply") | {"decision": decision}
    if command == "reconcile":
        return "reconcile", _fields(args, "attempt_id", "actual_micros", "currency", "apply")
    if command == "profile":
        return "profile_add", {"profile": _read_payload(args.file), "apply": args.apply}
    if command == "cleanup":
        return command, _fields(args, "apply", "retention_seconds")
    if command == "codex":
        if args.action in {"plan", "review"}:
            params = _fields(args, "apply", "model", "approve_sha256")
            if args.action == "plan":
                params["payload"] = validate("plan-request", _read_payload(args.file))
            else:
                params["task_id"] = args.task_id
            return "codex_" + args.action, params
        executable = "hybridctl.exe" if os.name == "nt" else "hybridctl"
        scripts = Path(sysconfig.get_path("scripts"))
        return "codex_" + args.action, _fields(args, "apply", "profile") | {
            "executable": str((scripts / executable).absolute()),
        }
    if command == "init" or (command == "demo" and args.action == "init"):
        params = {"root": str(args.root.absolute())}
        if command == "demo":
            return "demo_init", params | _fields(args, "scenario")
        return "init", params
    if command == "demo":
        return "demo_run", _fields(args, "workers", "provider", "idempotency_key")
    if command == "submit":
        payload = _read_payload(args.file)
        method = "submit_batch" if "tasks" in payload else "submit_task"
        validate(method, payload)
        return ("preview", {"payload": payload}) if args.dry_run else (method, payload)
    if command == "call":
        if args.tool not in TOOLS:
            raise HarnessError("UNKNOWN_TOOL", "Unknown MCP tool")
        payload = _read_payload(args.file) if args.file is not None else {}
        return args.tool, validate(args.tool, payload)
    return "stop", {}


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        command = args.command
        if os.environ.get("HYBRID_REVIEW_ONLY") == "1":
            raise HarnessError("RECURSION", "Automated reviewers cannot invoke dispatcher tools")
        from ..app import home_dir

        home = home_dir()
        if command == "serve":
            from ..app import serve

            return serve(home, workers=args.workers, git_workers=args.git_workers,
                         test_workers=args.test_workers, live_config=args.live_config)
        if command == "mcp":
            from ..mcp import run

            return run(home, args.project)
        if command == "doctor":
            from ..app import doctor

            report = doctor(home, api=args.api)
            if args.prepare_sandbox:
                from ..files import private_dir
                from ..validation.isolation import IsolatedBoundary

                state, detail = IsolatedBoundary(private_dir(home)).prepare()
                report["isolation"] = state
                report["sandbox_detail"] = detail
            _print_json(report, sys.stdout)
            return int(args.prepare_sandbox and report["isolation"] != "PASS")

        method, params = _operation(args)
        project = getattr(args, "project", None)

        def rpc(name: str, fields: dict) -> dict:
            from ..ipc import request

            return request(home, project, name, fields, owner=command != "call")

        if command == "status" and args.watch:
            from ._watch import watch

            if getattr(args, "json", False):
                raise HarnessError("INVALID_ARGUMENT", "Choose --watch for text or --json for one snapshot")
            watch(rpc, params)
            return 0
        result = rpc(method, params)
        code = 0
        if method == "demo_run" and args.wait:
            result, code = _demo_wait(rpc, result["run_id"], args.timeout)
        if method == "profile_add":
            fields = {"project_id": str, "test_profile": str, "cases": int, "applied": bool}
            result = {name: result[name] for name, kind in fields.items() if type(result.get(name)) is kind}
        _print_json(result, sys.stdout)
        return code
    except KeyboardInterrupt:
        return 0 if args.command == "status" and args.watch else 130
    except HarnessError as exc:
        _print_json({"error": exc.as_dict()}, sys.stderr)
        return 1
