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

    def test_dead_owner_becomes_partial_without_confirming_or_resending_unknown_targets(self):
        with receipts.database(self.env) as db:
            db.execute("INSERT INTO runs VALUES('orphan','demo','first',1,NULL,'running',NULL,NULL,?)",
                       (json.dumps({"_owner": {"pid": os.getpid(), "start": "stale-owner"}}),))
            db.execute("INSERT INTO targets VALUES('orphan','telegram','chat','uncertain','[12]')")
            db.execute("INSERT INTO channels VALUES('orphan','whatsapp','{\"confirmed\":2}')")
        row = receipts.recent(self.env)[0]
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["channels"]["telegram"]["uncertain"], 1)
        self.assertEqual(row["channels"]["whatsapp"]["confirmed"], 2)
        self.assertNotIn("_owner", row["metadata"])
        self.assertTrue(row["metadata"]["interrupted"])
        self.assertEqual(receipts.recent(self.env)[0]["status"], "partial")

    def test_atomic_reservation_prevents_parallel_attempts(self):
        file = Path(self.directory.name) / "telegram-state.json"
        log = file.with_name("telegram-log.jsonl")
        self.assertTrue(state.record(file, log, "chat", "2026-12-14", "uncertain", reserve=True))
        self.assertFalse(state.record(file, log, "chat", "2026-12-14", "uncertain", reserve=True))
        self.assertTrue(state.suppressed(file, "chat", "2026-12-14"))
        state.failed(file, "chat", "2026-12-14")
        self.assertFalse(state.suppressed(file, "chat", "2026-12-14"))

    def test_polling_does_not_mark_a_live_run_interrupted(self):
        def send():
            self.assertEqual(receipts.recent(self.env)[0]["status"], "running")
            receipts.channel("whatsapp", confirmed=1, env=self.env)
        with patch('sys.stdout', io.StringIO()):
            self.assertEqual(receipts.execute("demo", "first", send, env=self.env), 0)
        self.assertEqual(receipts.recent(self.env)[0]["status"], "complete")

    def test_driver_output_and_capture_failures_are_not_safe_to_resend(self):
        import facebook_delivery
        import telegram_delivery
        from types import SimpleNamespace
        for driver in (facebook_delivery, telegram_delivery):
            with patch.object(driver.subprocess, "run", return_value=SimpleNamespace(stdout=b"private-response-fragment")):
                self.assertEqual(driver.call_driver({"op": "post"}, self.env)["kind"], "uncertain")
            with patch.object(driver.subprocess, "run", side_effect=BrokenPipeError("private-response-fragment")):
                reply = driver.call_driver({"op": "post"}, self.env)
                self.assertEqual(reply["kind"], "uncertain")
                self.assertNotIn("private-response-fragment", json.dumps(reply))
                self.assertEqual(driver.call_driver({"op": "status"}, self.env)["kind"], "usage")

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

    def test_daily_rollover_does_not_hide_an_older_uncertain_send(self):
        folder = Path(self.directory.name) / "runtime/firestore/runtime/cron-state/demo"
        folder.mkdir(parents=True)
        file = folder / "telegram-state.json"
        file.write_text(json.dumps({"sent": {"other-chat": "2026-12-14"}}))
        file.with_name("telegram-log.jsonl").write_text(json.dumps({"group": "chat-a", "at": "2026-12-13T12:00:00Z", "outcome": "uncertain", "messageIds": [31]}) + '\n')
        before = file.read_bytes()
        rows = receipts.reviews(self.env)
        self.assertTrue(any(row["group"] == "chat-a" and row["day"] == "2026-12-13" and row["messageIds"] == [31] for row in rows))
        self.assertEqual(file.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
