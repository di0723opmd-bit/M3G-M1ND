import json
import tempfile
import unittest
from pathlib import Path

from flask import Flask

import dakarmind_ops as ops


class OpsStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ops.OpsStore(
            Path(self.tmp.name),
            enabled=True,
            metrics=True,
            alerts=True,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_daily_metrics_and_publication(self):
        self.store.heartbeat(1.25)
        self.store.publication("post", True)
        self.store.llm("groq", "test-model", "reply", True, 0.5)

        snapshot = self.store.snapshot()
        self.assertEqual(snapshot["loop"]["cycles"], 1)
        self.assertEqual(snapshot["actions"]["posts"], 1)
        self.assertEqual(snapshot["llm"]["calls"], 1)
        self.assertEqual(snapshot["llm"]["success"], 1)

    def test_loop_error_and_anomaly(self):
        self.store.loop_error("timeout")
        self.store.loop_error("timeout")
        self.store.loop_error("timeout")
        snapshot = self.store.snapshot()
        self.assertIn("loop_errors_repeated", snapshot["anomalies"])

    def test_llm_event_does_not_store_secret_or_text(self):
        secret = "sk-do-not-store-this-secret"
        self.store.llm("groq", "test-model", "reply", False, 0.2, "http_429")
        event_lines = (Path(self.tmp.name) / "dakarmind_ops.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(secret, event_lines)
        event = json.loads(event_lines.strip())
        self.assertEqual(set(event), {
            "event", "ts", "provider", "model", "task", "success", "duration_ms", "category",
        })

    def test_disabled_store_has_no_metrics(self):
        disabled = ops.OpsStore(
            Path(self.tmp.name),
            enabled=True,
            metrics=False,
            alerts=True,
        )
        disabled.heartbeat(1)
        disabled.llm("groq", "test-model", "reply", True, 0.1)
        snapshot = disabled.snapshot()
        self.assertFalse(snapshot["metrics"])

    def test_ops_route(self):
        app = Flask(__name__)
        ops.attach(app, self.store)
        client = app.test_client()
        reply = client.get("/plus/ops/health")
        self.assertEqual(reply.status_code, 200)
        self.assertIn("metrics", reply.get_json())


if __name__ == "__main__":
    unittest.main()
