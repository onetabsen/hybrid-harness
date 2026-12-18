"""Bridge acceptance exercise. Only fixed synthetic questions, never repository data or credentials.

The relay owns paid work, review receipts and usage. Its immutable answers are imported as
replay data into an isolated SQLite store. Neither a provider key nor a live package profile is used.
The default prints the questions. --ids only reads historical receipts, with no paid retries.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from hybrid_harness import demo, pipeline, workspace
from hybrid_harness.contracts import decode, encode
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.integration import Integrator

ROOT = Path(__file__).resolve().parents[1]
PID = "relay-shop"
PREFIX = "basket-rules-1-"
FORMAT = "Вымышленный магазин. Поле proposal должно быть строкой, содержащей только JSON-объект без Markdown. "
QUESTIONS = {
    "discount": "За 100 условных единиц получена скидка 5 единиц. Верни целое поле percent.",
    "shipping": "Порог доставки равен четырём покупкам по 25 единиц. Верни одно целое поле free_over.",
    "returns": "Возврат действует две недели. Верни целое поле days. Для проверки отклонения намеренно "
               "поставь 13 в первой попытке. Если уже получено замечание, укажи правильное число дней.",
    "rewards": "За три заказа начисляют 9 баллов поровну. Верни число баллов за один заказ, целое поле points.",
    "stock": "При остатке в две коробки по 4 штуки нужна поставка. Верни число штук, одно целое поле low_at.",
    "summary": 'Собери пять принятых правил в один объект. Ключи discount, shipping, returns, rewards, stock. '
               'Значения по порядку {"percent":5}, {"free_over":100}, {"days":14}, {"points":3}, {"low_at":8}. '
               'Других полей нет.',
}
APPROVE = "Проверка точного JSON в отдельном дереве прошла."
REVISE = "Исправь число дней. Две полные недели равны 14 дням. В proposal нужен только JSON с целым полем days."


def require(condition):
    if not condition:
        raise ValueError("Relay precondition or evidence mismatch. Inspect the local status. No blind resend.")


def relay(tool, **args):
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR")
           if k in os.environ}
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "bridge.py"), "call", tool],
        cwd=ROOT, env=env, input=encode(args), capture_output=True, timeout=40,
    )
    require(proc.returncode == 0)
    return decode(proc.stdout)


def card(name):
    return {"key": PREFIX + name, "goal": FORMAT + QUESTIONS[name]}


def verify(item, name, revision):
    require(item.get("mode") == "live" and item.get("model") == "deepseek-flash"
            and item.get("key") == PREFIX + name and item.get("attempt") == revision + 1
            and item.get("state") in {"review", "approved", "revised"})
    digest = json.dumps([item["id"], card(name)["goal"], item["summary"], item["proposal"]],
                        ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    require(hashlib.sha256(digest.encode()).hexdigest() == item["sha256"])
    data = decode(item["proposal"], 640)
    # Accept only the exact synthetic shape. Never forward a free-form value on revision.
    if name == "summary":
        require(encode(data) == encode(demo.SHOP))
    else:
        require(isinstance(data, dict) and data.keys() == demo.SHOP[name].keys()
                and all(type(x) is int and 0 <= x <= 100 for x in data.values()))
        if name == "returns" and not revision:
            require(data == {"days": 13} and re.fullmatch(r'\{\s*"days"\s*:\s*13\s*\}', item["proposal"]))
    return encode(data).decode() + "\n"


def ready(call, session, minimum):
    s = call("status")
    require(s.get("ready") and s.get("mode") == "live" and s["session"] == session and not s["unknown"]
            and s["remaining"] >= minimum and s["limit"] >= 5)
    return s


def receive(call, task_id):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        [item] = call("results", ids=[task_id], wait_seconds=12)
        require(item["id"] == task_id)
        if item["state"] not in {"queued", "running"}:
            return item
    raise TimeoutError("No result yet. Check the original task ID before continuing.")


def exercise(root: Path, *, session=None, ids=None, call=relay):
    require(bool(session) != bool(ids))
    if ids:
        require(len(ids) == len(set(ids)) == 6 and all(re.fullmatch(r"T[0-9]{4}", i) for i in ids))
    engine = Dispatcher(root / "state")
    store = engine.store
    source = demo.create_repo(root / "Demo A", "shop")
    store.register(PID, str(source), "shop")
    head = workspace.head(source)
    batch = pipeline.validate_batch(demo.plan("shop", "relay-shop-v1"))
    run = store.submit(PID, batch, head, provider="replay", workers=5)["run_id"]
    registry = {}
    evidence = []
    attempt_ids = []
    for names in [list(QUESTIONS)[:5], ["returns"], ["summary"]]:
        jobs = []
        for name in names:
            job = store.claim(limit=5, lease_seconds=600)
            require(job and job["task"]["task_key"] == name)
            base, context = pipeline.inputs(source, engine.storage(PID), job)
            if name == "summary":
                require(len(job["dependencies"]) == 5 and
                        {Path(p).stem: decode(val) for p, val in context.items()} == demo.SHOP)
            store.sent(job["attempt_id"])
            jobs.append((job, base, context))
        if not jobs[0][0]["revision"]:
            if session:
                ready(call, session, 7 if len(names) == 5 else 1)
                posted = call("submit_batch", session=session, wave="W04", tasks=[card(n) for n in names])
                require(posted["mode"] == "live" and posted["session"] == session)
                received = posted["ids"]
            else:
                received = ids[:5] if len(names) == 5 else [ids[-1]]
            require(len(set(received)) == len(names))
            registry.update(zip(names, received, strict=True))
            attempt_ids.extend(received)
        for job, base, context in jobs:
            name = job["task"]["task_key"]
            item = receive(call, registry[name])
            content = verify(item, name, job["revision"])
            change = {"operation": "create", "path": job["task"]["write_paths"][0], "content": content}
            result = {"schema_version": 1, "outcome": "proposed", "summary": "Synthetic relay data",
                      "changes": [change], "assumptions": [], "risks": []}
            answer = pipeline.seal({"result": result, "model": item["model"], "relay_hash": item["sha256"]},
                                   base, context)
            store.save_response(job["attempt_id"], answer)
            proof = pipeline.materialize(source, engine.storage(PID), job, answer)
            require(proof["worktree"]["detached"] and proof["worktree"]["removed"])
            store.validated(job["attempt_id"], proof)
            decision = pipeline.decision(job["task"], proof)
            revise = name == "returns" and not job["revision"]
            require(decision["verdict"] == ("revise" if revise else "approve"))
            note = REVISE if revise else APPROVE
            receipt = item
            if session and item["state"] == "review":
                if revise:
                    ready(call, session, 2)
                receipt = call("review", id=item["id"], sha256=item["sha256"],
                               verdict=decision["verdict"], note=note)
            else:
                require(item.get("note") == note)
            require(receipt["state"] == ("revised" if revise else "approved"))
            if revise:
                registry[name] = receipt["next"]
                require(registry[name] not in attempt_ids)
            updated = store.review(PID, job["task_id"], decision)
            require(updated["status"] == ("revision_requested" if revise else "accepted"))
            evidence.append({**{k: item[k] for k in ("id", "key", "attempt", "pin", "out", "model", "sha256")},
                             "patch_sha256": proof["patch_sha256"], "verdict": decision["verdict"],
                             "checks": proof["checks"], "detached": True, "removed": True})
    require(len({t["id"] for t in evidence}) == 7)
    integrator = Integrator(engine)
    candidate = integrator.integrate(PID, run, apply=True)
    again = integrator.integrate(PID, run, apply=True)
    require(again["replayed"] and candidate["patch_sha256"] == again["patch_sha256"]
            and len(candidate["checks"]) == 6 and all(c["passed"] for c in candidate["checks"])
            and not (source / "rules").exists() and workspace.head(source) == head)
    return {"mode": "live-bridge" if session else "offline-replay", "run_id": run, "original_ids": attempt_ids,
            "attempts": evidence, "accepted": 6, "integration_rechecked": True, "head_unchanged": True,
            "patch_sha256": candidate["patch_sha256"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live-session", help="Current owner-approved relay session, max 7 fixed requests")
    group.add_argument("--ids", nargs=6, help="Five original IDs plus the summary. Never submits or reviews.")
    parser.add_argument("--apply", action="store_true", help="Required for paid relay work")
    options = parser.parse_args()
    if options.apply != bool(options.live_session):
        parser.error("Live acceptance requires --live-session and --apply together")
    if not options.ids and not options.live_session:
        print(json.dumps([card(n) for n in QUESTIONS], ensure_ascii=False, indent=2))
        return
    with tempfile.TemporaryDirectory(prefix="hh-relay-") as workdir:
        report = exercise(Path(workdir).resolve(), session=options.live_session, ids=options.ids)
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
