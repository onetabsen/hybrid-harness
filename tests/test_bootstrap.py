"""Regression tests for the original seven-tool relay, with a temporary data store."""

import importlib.util
import threading
from pathlib import Path


def test_slow_browser_does_not_block_relay(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root))
    spec = importlib.util.spec_from_file_location("test_relay_bridge", root / "bridge.py")
    assert spec and spec.loader
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    bridge.ROOT = tmp_path
    bridge.DATA = tmp_path / "relay"
    (tmp_path / "monitor.tpl").write_bytes((root / "monitor.tpl").read_bytes())
    entered = threading.Event()
    release = threading.Event()

    def browser(_url):
        entered.set()
        release.wait(12)

    monkeypatch.setattr(bridge.webbrowser, "open", browser)
    worker = threading.Thread(target=bridge.controller, args=("mock", None, 1, 1, 1), daemon=True)
    worker.start()
    try:
        assert entered.wait(5)
        status = bridge.call("status", {})
        assert status["ready"]
        result = bridge.call("submit_batch", {
            "session": status["session"], "wave": "W01",
            "tasks": [{"key": "a", "goal": "Check a fictional lease"}],
        })
        row = bridge.call("results", {"ids": result["ids"], "wait_seconds": 5})[0]
        assert row["state"] == "review"
        assert not release.is_set()
    finally:
        release.set()
        if bridge.DATA.exists():
            (bridge.DATA / "STOP").touch()
        worker.join(timeout=8)
    assert not worker.is_alive()
