import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import channel_delivery_state as state
import delivery_receipts as receipts
import operator_config as config


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.env = {"OPENCLAW_STATE_DIR": self.directory.name}

    def test_partial_delivery_keeps_success_and_uncertainty_after_restart(self):
        def send():
            receipts.channel("whatsapp", confirmed=23, env=self.env)
            receipts.target("telegram", "chat", "uncertain", message_ids=[12], env=self.env)
            return 1
        with patch('sys.stdout', io.StringIO()):
            self.assertEqual(receipts.execute("demo", "first", send, env=self.env), 1)
        run = receipts.recent(self.env)[0]
        self.assertEqual(run["status"], "partial")
        self.assertEqual(run["channels"]["whatsapp"]["confirmed"], 23)
        self.assertEqual(run["channels"]["telegram"]["uncertain"], 1)
        self.assertNotIn(receipts.RUN_ENV, self.env)

    def test_pre_send_quota_details_survive_without_traceback(self):
        def fail():
            raise config.ConfigUnavailable("Firestore refused", upstreamStatus=429, quota="daily", code="config_rate_limited")
        with patch('sys.stdout', io.StringIO()), patch('sys.stderr', io.StringIO()):
            self.assertEqual(receipts.execute("demo", "first", fail, env=self.env), 1)
        run = receipts.recent(self.env)[0]
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["metadata"]["quota"], "daily")
        self.assertEqual(run["channels"], {})

    def test_legacy_barriers_remain_uncertain_without_logged_confirmation(self):
        file = Path(self.directory.name) / "telegram-state.json"
        log = file.with_name("telegram-log.jsonl")
        file.write_text(json.dumps({"sent": {"chat-a": "2026-12-13", "chat-b": "2026-12-13"}}))
        log.write_text(json.dumps({"group": "chat-a", "at": "2026-12-13T12:00:00Z", "outcome": "posted", "messageIds": [31]}) + '\n')
        state.migrate_file(file, log)
        migrated = json.loads(file.read_text())
        self.assertEqual(migrated["deliveries"]["chat-a"]["outcome"], "confirmed")
        self.assertEqual(migrated["deliveries"]["chat-b"]["outcome"], "uncertain")
        self.assertTrue(state.suppressed(file, "chat-b", "2026-12-13"))
        state.record(file, log, "chat-c", "2026-12-13", "uncertain", [32])
        self.assertTrue(state.suppressed(file, "chat-b", "2026-12-13"))
        self.assertEqual(json.loads(file.read_text())["deliveries"]["chat-c"]["messageIds"], [32])


if __name__ == '__main__':
    unittest.main()
