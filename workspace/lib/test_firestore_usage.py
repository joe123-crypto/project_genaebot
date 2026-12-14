import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parent))
import firestore_usage as usage
import operator_config as config


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.env = {"GENAIE_FIRESTORE_DIR": self.directory.name}
        self.url = "https://firestore.googleapis.com/v1/projects/test/databases/(default)/documents/workspaces/wk-test/campaigns/demo"

    def test_scoped_estimates_include_empty_queries_and_survive_restart(self):
        with usage.scope("scheduler"):
            usage.response(self.url, {"name": "demo", "fields": {}}, env=self.env)
            usage.response(self.url.rsplit('/campaigns', 1)[0] + ':runQuery', [], env=self.env,
                           data=json.dumps({"structuredQuery": {"from": [{"collectionId": "groups"}]}}).encode())
        result = usage.report(self.env)
        self.assertEqual(result["estimatedReads"], 2)
        self.assertTrue(all(row["caller"] == "scheduler" for row in result["counters"]))
        self.assertEqual(sum(row["empty_queries"] for row in result["counters"]), 1)
        self.assertNotIn("wk-test", json.dumps(result))
        self.assertNotIn("demo", json.dumps(result))

    def test_daily_refusal_opens_persistent_circuit_without_retry_storm(self):
        body = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "metadata": {"quota_limit": "ReadRequestsPerDay"}}]}}
        opener = Mock(side_effect=urllib.error.HTTPError(self.url, 429, "limit", {}, io.BytesIO(json.dumps(body).encode())))
        sleep = Mock()
        for _ in range(2):
            with self.assertRaises(config.ConfigUnavailable) as raised:
                config._request(self.url, opener=opener, sleep=sleep, usage_env=self.env)
            self.assertEqual(raised.exception.metadata["quota"], "daily")
        self.assertEqual(opener.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(len(usage.report(self.env)["incidents"]), 1)

    def test_unknown_or_rate_quota_does_not_block_subsequent_reads(self):
        usage.record("get", error=1, metadata={"upstreamStatus": 429, "quota": "unknown"}, env=self.env)
        self.assertIsNone(usage.blocked(self.env))

    def test_thresholds_and_pacific_day_boundary(self):
        now = 1797148800  # 2026-12-13 08:00 UTC, midnight Pacific
        usage.record("list", documents=40000, env=self.env, now=now)
        self.assertEqual(usage.report(self.env, now)["warningPercent"], 80)
        self.assertEqual(usage.report(self.env, now - 120)["estimatedReads"], 0)
        self.assertEqual(usage.day(now), "2026-12-13")


if __name__ == "__main__":
    unittest.main()
