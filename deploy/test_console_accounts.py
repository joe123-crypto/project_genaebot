"""The HTTP service keeps one bounded bridge process, not one gateway per poll."""
import importlib.util
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import os

SPEC = importlib.util.spec_from_file_location("account_controls", Path(__file__).parent / "railway/console_accounts.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class AccountControlsTests(unittest.TestCase):
    def test_only_deletion_badges_are_cached_and_actions_invalidate_them(self):
        bridge = MODULE.AccountControls()
        bridge.exchange = Mock(side_effect=lambda request: {"accounts": [{"id": "line", "connected": bridge.exchange.call_count % 2 == 1}]})
        clock = [0]
        with patch.dict(os.environ, {"GENAIE_LINE_DELETION": "1"}), \
             patch.object(MODULE.time, "monotonic", side_effect=lambda: clock[0]), \
             patch("console_campaigns.Store"), \
             patch("line_deletion.pending_operations", return_value=[]) as reads, \
             patch("line_deletion.control", return_value={"accounts": []}) as action:
            self.assertTrue(__import__('json').loads(bridge.run({"action": "list"})[1])["accounts"][0]["connected"])
            self.assertFalse(__import__('json').loads(bridge.run({"action": "list"})[1])["accounts"][0]["connected"])
            self.assertEqual(reads.call_count, 1)
            clock[0] = 60
            bridge.run({"action": "list"})
            self.assertEqual(reads.call_count, 2)
            bridge.run({"action": "pause", "accountId": "line"})
            action.assert_called_once_with({"action": "pause", "accountId": "line"}, bridge.exchange)
            bridge.run({"action": "list"})
            self.assertEqual(reads.call_count, 3)

    def test_reuses_process_and_serializes_conflicting_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "bridge.mjs"
            script.write_text('''import { createInterface } from 'node:readline';
for await (const line of createInterface({input:process.stdin})) {
  process.stdout.write(JSON.stringify({ok:true,payload:{pid:process.pid,action:JSON.parse(line).action}})+'\\n');
}
''')
            bridge = MODULE.AccountControls(str(script))
            self.addCleanup(bridge.close)
            first_status, first = bridge.run({"action": "list"})
            second_status, second = bridge.run({"action": "list"})
            self.assertEqual((first_status, second_status), (200, 200))
            self.assertEqual(first, second)
            bridge.lock.acquire()
            try:
                self.assertEqual(bridge.run({"action": "pause"})[0], 409)
            finally:
                bridge.lock.release()

    def test_invalid_output_is_curated_and_process_is_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "bridge.mjs"
            script.write_text("process.stdin.once('data',()=>process.stdout.write('private invalid output\\n'))")
            bridge = MODULE.AccountControls(str(script))
            self.addCleanup(bridge.close)
            status, body = bridge.run({"action": "list"})
            self.assertEqual(status, 503)
            self.assertNotIn(b"private", body)
            self.assertIsNone(bridge.process)

    def test_partial_response_cannot_bypass_the_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "bridge.mjs"
            script.write_text("process.stdin.once('data',()=>{process.stdout.write('{');setInterval(()=>{},1000)})")
            bridge = MODULE.AccountControls(str(script), response_timeout=0.4)
            self.addCleanup(bridge.close)
            started = time.monotonic()
            status, _ = bridge.run({"action": "list"})
            self.assertEqual(status, 503)
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsNone(bridge.process)

    def test_oversized_response_is_refused_without_forwarding_private_content(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "bridge.mjs"
            script.write_text("process.stdin.once('data',()=>process.stdout.write('private'.repeat(180000)+'\\n'))")
            bridge = MODULE.AccountControls(str(script), response_timeout=2)
            self.addCleanup(bridge.close)
            status, body = bridge.run({"action": "list"})
            self.assertEqual(status, 503)
            self.assertNotIn(b"private", body)
            self.assertIsNone(bridge.process)


if __name__ == "__main__":
    unittest.main()
