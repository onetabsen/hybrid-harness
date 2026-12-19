"""Regression for a hidden per-batch cap that disagreed with capabilities."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hybrid_harness import demo
from hybrid_harness.dispatch import Dispatcher
from hybrid_harness.service import Service


class WorkerLimitTest(TestCase):
    def test_submit_batch_uses_advertised_slots(self):
        for slots in (1, 2, 5, 8, 29, 30):
            with self.subTest(slots=slots), TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                engine = Dispatcher(root / "state", slots=slots)
                service = Service(engine)
                project = engine.store.register("p", str(root / "project"))
                caps = service._agent(project, "capabilities", {})
                self.assertEqual(service.status("p")["workers"], slots)
                batch = demo.plan("load")
                with patch("hybrid_harness.service.workspace.head", return_value="b" * 40):
                    receipt = service._agent(project, "submit_batch", batch)
                    replay = service._agent(project, "submit_batch", batch)
                run = engine.store.run("p", receipt["run_id"])
                self.assertEqual(len(run["tasks"]), 30)
                self.assertEqual(run["workers"], caps["limits"]["workers"])
                self.assertEqual(run["workers"], slots)
                self.assertEqual(run["provider"], "mock")
                self.assertTrue(replay["replayed"])
                self.assertEqual(receipt["run_id"], replay["run_id"])
