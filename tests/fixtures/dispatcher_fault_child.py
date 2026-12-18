"""Disposable dispatcher child for abrupt-exit tests. No network provider."""

import asyncio
import ipaddress
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from hybrid_harness import demo
from hybrid_harness.billing import BudgetLimits, Ledger, Tariff
from hybrid_harness.dispatch import Dispatcher

PROJECT = "crash-test"
EXIT_AT_CHECKPOINT = 79


def local_socket_only(event, args):
    if event not in {"socket.connect", "socket.getaddrinfo"}:
        return
    address = args[1] if event == "socket.connect" else (args[0], args[1])
    if isinstance(address, tuple):
        if address[0] in ("localhost", None) or ipaddress.ip_address(address[0]).is_loopback:
            return
        raise AssertionError(f"Unexpected external connection: {event}")


def durable_record(path, value):
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(value) + "\n")
        file.flush()
        os.fsync(file.fileno())


class OfflineTransport:
    model = "synthetic-crash-model"

    def __init__(self, evidence, *, interrupt):
        self.evidence = evidence
        self.interrupt = interrupt

    def prepare(self, task, context, *, feedback, previous):
        return SimpleNamespace(task=task, context=context, input_tokens_upper=64, max_output_tokens=1500)

    async def generate_prepared(self, prepared, *, on_send):
        on_send()
        durable_record(self.evidence / "transport.jsonl", {"stage": "entered"})
        if self.interrupt:
            os._exit(EXIT_AT_CHECKPOINT)
        return {
            "model": self.model,
            "result": demo.generate(prepared.task, prepared.context),
            "usage": {
                "prompt_tokens": 11, "prompt_cache_hit_tokens": 5, "prompt_cache_miss_tokens": 6,
                "completion_tokens": 3,
            },
        }

    async def aclose(self):
        pass


async def run(home, expected, boundary, live, run_id):
    evidence = home.parent
    provider = OfflineTransport(evidence, interrupt=boundary == "transport") if live else None
    tariff = Tariff(OfflineTransport.model, "CNY", "fault-1", "offline fixture", "2020-01-01", 1, 2, 8)

    def checkpoint(stage, job):
        if stage == boundary:
            durable_record(evidence / "checkpoint.jsonl", {
                "stage": stage, "attempt_id": job["attempt_id"], "run_id": job["run_id"],
            })
            os._exit(EXIT_AT_CHECKPOINT)

    dispatcher = Dispatcher(
        home, provider=provider, live_project=PROJECT if live else None,
        ledger=Ledger(tariff, BudgetLimits()), checkpoint=checkpoint,
    )
    task = asyncio.create_task(dispatcher.serve())
    deadline = time.monotonic() + 30
    try:
        while time.monotonic() < deadline:
            current = dispatcher.store.status(PROJECT, run_id)
            if task.done():
                await task
                raise RuntimeError("Dispatcher stopped before the test completed")
            if current["status"] in {"review_pending", "blocked", "accepted", "failed"}:
                if boundary:
                    raise RuntimeError(f"Checkpoint {boundary} was not reached: {current}")
                if current["status"] != expected:
                    raise RuntimeError(f"Expected {expected}: {current}")
                print(json.dumps(current), flush=True)
                return
            await asyncio.sleep(0.05)
        raise TimeoutError(f"Timed out waiting for {boundary or expected}: {current}")
    finally:
        dispatcher.stop()
        await task


if __name__ == "__main__":
    sys.addaudithook(local_socket_only)
    home, expected, boundary, mode, run_id = sys.argv[1:]
    asyncio.run(run(Path(home), expected, boundary, mode == "live", run_id))
