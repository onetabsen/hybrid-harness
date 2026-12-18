"""Restart tests for the provider deadline, independent of any remote account or runtime clock."""

from types import SimpleNamespace

import pytest

from hybrid_harness import demo, dispatch
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.orchestration import store as state
from hybrid_harness.providers import ProviderError
from hybrid_harness.providers.deepseek import _retry_after
from hybrid_harness.service import Service


@pytest.mark.parametrize("delay", [41.5, 86400.5])
@pytest.mark.parametrize("cancelled", [False, True])
def test_shared_deadline_survives_restart_without_consuming_an_unsent_retry(tmp_path, monkeypatch, delay, cancelled):
    clock = SimpleNamespace(now=1_800_000_000.0)
    clock.time = lambda: clock.now
    clock.time_ns = lambda: int(clock.now * 1_000_000_000)
    for module in (dispatch, state):
        monkeypatch.setattr(module, "time", clock)
    home = tmp_path / "home"
    engine = Dispatcher(home, live_project="alpha")
    store = engine.store
    for project, provider in (("alpha", "live"), ("beta", "mock")):
        store.register(project, str(tmp_path / project))
        batch = demo.plan("load", project + "-batch")
        batch["tasks"] = batch["tasks"][:3 if provider == "live" else 1]
        if provider == "live":
            store.submit(project, batch, "a" * 40, provider=provider)
            first = store.claim(eligible=engine._eligible)
            waiting = store.claim(eligible=engine._eligible)
        else:
            store.submit(project, batch, "b" * 40, provider=provider)
    store.sent(first["attempt_id"])
    if cancelled:
        store.cancel("alpha", first["task_id"], "user_cancel")
    engine._provider_failure(first, ProviderError(
        "rate_limited", "HTTP rejection", disposition="rejected", retry_after=delay,
    ))
    engine._provider_failure(waiting, ProviderError(
        "rate_limited", "Waiting for shared pause", disposition="not_sent", retry_after=delay,
    ))
    reopened = Dispatcher(home, live_project="alpha")
    reopened.recover(force=True)
    state_after = Service(reopened).status("alpha")
    a, b, c = state_after["tasks"]
    if cancelled:
        assert a["status"] == "cancelled"
    elif delay > 86400:
        assert a["status"] == "blocked" and a["reason"] == "rate_limited"
    else:
        assert a["network_retry"] == 1
    assert b["status"] == c["status"] == "queued"
    assert b["network_retry"] == c["network_retry"] == 0
    assert c["generation"] == 0
    assert b["waiting_reason"] == c["waiting_reason"] == "provider_cooldown"
    assert reopened.store.claim(eligible=reopened._eligible)["project_id"] == "beta"
    assert reopened.store.claim(eligible=reopened._eligible) is None
    clock.now += delay - 0.1
    assert reopened.store.claim(eligible=reopened._eligible) is None
    clock.now += 0.2
    assert reopened.store.claim(eligible=reopened._eligible)["project_id"] == "alpha"


def test_shorter_retry_after_cannot_erase_an_existing_longer_pause(tmp_path, monkeypatch):
    clock = SimpleNamespace(time=lambda: 1_800_000_000.0)
    monkeypatch.setattr(dispatch, "time", clock)
    engine = Dispatcher(tmp_path / "home")
    store = engine.store
    store.register("alpha", str(tmp_path / "alpha"))
    batch = demo.plan("load", "two-concurrent")
    batch["tasks"] = batch["tasks"][:2]
    store.submit("alpha", batch, "a" * 40, provider="live")
    jobs = [store.claim(), store.claim()]
    for job, delay in zip(jobs, [120, 5], strict=True):
        store.sent(job["attempt_id"])
        engine._provider_failure(job, ProviderError(
            "rate_limited", "Shared deadline", disposition="rejected", retry_after=delay,
        ))
    with store.transaction() as con:
        assert engine.cooldown(con) == 120
        assert engine._eligible(con, {"status": "validating", "provider": "live"})


def test_large_retry_after_does_not_wrap_or_fall_back_to_fast_retry():
    assert _retry_after("1234567890") == 1234567890.0
    assert _retry_after("0" * 100 + "7") == 7.0
    assert _retry_after("9" * 1000) == 9_999_999_999.0
    assert _retry_after("invalid") is None
