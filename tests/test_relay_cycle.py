"""Synthetic, in-memory receipts only. Tests have no connection to the owner's relay."""

import hashlib
import json
import runpy
from pathlib import Path

import pytest

tool = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools" / "check_relay_cycle.py"))
EXAMPLE = {
    "discount": {"percent": 5}, "returns": {"days": 14}, "shipping": {"free_over": 100},
    "rewards": {"points": 3}, "stock": {"low_at": 8},
}


def synthetic(name, task_id, data, attempt=1):
    card = tool["card"](name)
    proposal = json.dumps(data)
    digest = json.dumps([task_id, card["goal"], "test", proposal], ensure_ascii=False, separators=(",", ":"))
    return dict(id=task_id, state="review", mode="live", model="deepseek-flash", key=card["key"], attempt=attempt,
                pin=0, out=0, summary="test", proposal=proposal, sha256=hashlib.sha256(digest.encode()).hexdigest())


def test_fixed_questions_only_with_separate_read_only_replay(tmp_path):
    queue = {}
    sent = []

    def add(name, data, attempt=1):
        task_id = f"T{len(queue)+1:04d}"
        queue[task_id] = synthetic(name, task_id, data, attempt)
        return task_id

    def fake(op, **payload):
        if op == "status":
            return dict(ready=True, mode="live", session="test", remaining=30, unknown=0, limit=5)
        if op == "submit_batch":
            sent.append(len(payload["tasks"]))
            ids = []
            for card in payload["tasks"]:
                name = card["key"].removeprefix(tool["PREFIX"])
                assert card == tool["card"](name)
                data = EXAMPLE if name == "summary" else EXAMPLE[name]
                ids.append(add(name, {"days": 13} if name == "returns" else data))
            return dict(ids=ids, mode="live", session="test")
        if op == "results":
            return [queue[i] for i in payload["ids"]]
        assert op == "review"
        item = queue[payload["id"]]
        assert payload["sha256"] == item["sha256"]
        item["note"] = payload["note"]
        if payload["verdict"] == "revise":
            assert payload["note"] == tool["REVISE"]
            item.update(state="revised", next=add("returns", {"days": 14}, 2))
        else:
            assert payload["verdict"] == "approve"
            item["state"] = "approved"
        return item

    def read_only(op, **payload):
        assert op == "results"
        return fake(op, **payload)

    first = tool["exercise"](tmp_path / "synthetic", session="test", call=fake)
    assert sent == [5, 1] and len(first["attempts"]) == 7
    assert [r["checks"][0]["status"] for r in first["attempts"]].count("FAIL") == 1
    second = tool["exercise"](tmp_path / "repeat", ids=first["original_ids"], call=read_only)
    assert first["patch_sha256"] == second["patch_sha256"]
    assert second["attempts"] == first["attempts"]


@pytest.mark.parametrize("data", [{"days": True}, {"days": "revise"}, {"days": 13, "other": 1}, {"days": 13.0}])
def test_untrusted_proposal_cannot_be_forwarded_as_revision(data):
    with pytest.raises(ValueError):
        tool["verify"](synthetic("returns", "T0001", data), "returns", 0)


def test_wrong_hash_or_session_refuses_submission():
    item = synthetic("returns", "T0001", {"days": 13})
    item["summary"] += "!"
    with pytest.raises(ValueError):
        tool["verify"](item, "returns", 0)
    with pytest.raises(ValueError):
        tool["ready"](lambda op: dict(ready=True, mode="live", session="other"), "test", 7)
