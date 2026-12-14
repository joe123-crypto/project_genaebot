"""Read budgets, live drift repair and transaction-free unchanged passes."""
import copy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign_scheduler
import console_campaigns as campaigns
import console_schedule_entries as entries
import operator_config as config
from test_console_campaigns import MemoryStore, FakeGateway
from test_console_schedule_entries import EntryGateway


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.environment = patch.dict(os.environ, {"GENAIE_FIRESTORE_DIR": self.directory.name})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.store = MemoryStore()
        self.gateway = EntryGateway()
        self.store.docs["campaigns"] = {}
        self.store.docs["campaigns"]["cv"] = config.encode_fields({
            "kind": "console", "enabled": True, "scheduleStatus": "ready",
            "timeoutSeconds": 7200, "scheduleEdit": {"pending": False},
            "scheduleEntries": {"primary": {"cron": "5 9 * * *", "timezone": "Africa/Harare",
                                                "paused": False, "deleted": False, "skipDates": []}}})

    def test_unchanged_safety_pass_has_no_transactions_or_campaign_refetches(self):
        campaign_scheduler.run(self.store, full=True, call=self.gateway)
        self.store.begin = Mock(wraps=self.store.begin)
        self.store.get = Mock(wraps=self.store.get)
        self.gateway.calls.clear()
        result = campaign_scheduler.run(self.store, full=True, call=self.gateway)
        self.assertEqual(result["pending"], 0)
        self.store.begin.assert_not_called()
        self.store.get.assert_not_called()
        self.assertEqual(self.gateway.calls, [["list", "--all", "--json"]])

    def test_dirty_campaign_is_read_once_and_only_changed_ack_uses_transaction(self):
        campaign_scheduler.run(self.store, full=True, call=self.gateway)
        self.store.get = Mock(wraps=self.store.get)
        self.store.begin = Mock(wraps=self.store.begin)
        result = campaign_scheduler.run(self.store, slugs=["cv"], call=self.gateway)
        self.assertEqual(result["processed"], ["cv"])
        self.assertEqual(self.store.get.call_args_list, [(('campaigns', 'cv'),)])
        self.store.begin.assert_not_called()

    def test_drift_refetches_current_doc_before_mutating_gateway(self):
        campaign_scheduler.run(self.store, full=True, call=self.gateway)
        self.gateway.jobs[0]["enabled"] = False
        old_get = self.store.get
        def current(collection, key):
            doc = old_get(collection, key)
            if collection == "campaigns" and key == "cv":
                doc["scheduleEntries"]["primary"]["paused"] = True
                self.store.docs[collection][key] = config.encode_fields(doc)
            return doc
        self.store.get = Mock(side_effect=current)
        campaign_scheduler.run(self.store, full=True, call=self.gateway)
        self.assertFalse(self.gateway.jobs[0]["enabled"])
        self.assertTrue(self.store.get.called)

    def test_deleted_and_paused_entries_never_run_now(self):
        campaign_scheduler.run(self.store, full=True, call=self.gateway)
        doc = self.store.get("campaigns", "cv")
        doc["scheduleEntries"]["primary"]["deleted"] = True
        self.store.docs["campaigns"]["cv"] = config.encode_fields(doc)
        result = campaign_scheduler.run(self.store, slugs=["cv"], call=self.gateway)
        self.assertEqual(result["pending"], 0)
        self.assertFalse(self.gateway.jobs)
        self.assertFalse(any(args[0] == "run" for args in self.gateway.calls))


if __name__ == "__main__":
    unittest.main()
