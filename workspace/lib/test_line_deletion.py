"""Real retirement state machine over an atomic in-memory Firestore transport."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import line_deletion as deletion
import operator_config as config
import operator_writer as writer
from test_campaign_deletion import Store
from test_operator_config import JID_A, JID_B


class Retirement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.env = {"GENAIE_LINE_DELETION": "1", "OPENCLAW_STATE_DIR": self.tmp.name}
        self.store = Store(); self.calls = []; self.failure = None
        self.put("lines", "test", {"number": "+263123456789", "note": "keep in audit"})
        self.put("groups", JID_A, {"account": "test", "promos": ["cv"], "status": "active", "note": "original"})
        self.put("groups", JID_B, {"account": "default", "promos": ["cv"], "status": "active"})
        self.put("settings", config.SETTINGS_DOC, {**self.store.get("settings", config.SETTINGS_DOC), "contact_account": "test"})
    def put(self, collection, key, fields):
        self.store.docs.setdefault(collection, {})[key] = config.encode_fields(fields)
    def gateway(self, request):
        action = request["action"]; self.calls.append(action)
        if action == self.failure:
            raise writer.WriteRefused("Gateway outcome is uncertain", status=502)
        return {"exists": True, "unlinked": True, "forgotten": True}
    def delete(self, account="test"):
        return deletion.delete(account, "operator@example.com (uid)", self.store, self.gateway, self.env)
    def test_deletes_assignments_clears_contact_and_keeps_history_and_other_lines(self):
        before = copy.deepcopy(self.store.docs)
        result = self.delete()
        self.assertEqual(result, {"id": "test", "deleted": True, "removedGroups": 1, "contactCleared": True})
        self.assertIsNone(self.store.get("groups", JID_A))
        self.assertEqual(self.store.docs["groups"][JID_B], before["groups"][JID_B])
        self.assertIsNone(self.store.get("settings", config.SETTINGS_DOC)["contact_account"])
        self.assertEqual(self.store.docs["campaigns"], before["campaigns"])
        self.assertEqual(self.store.get("lines", "test"), {"deleted": True})
        audits = [config.decode_fields(fields) for key, fields in self.store.list("audit")]
        self.assertTrue(any(audit["collection"] == "groups" and audit["before"]["note"] == "original" for audit in audits))
        self.assertTrue(all(audit["actor"] == "operator@example.com (uid)" for audit in audits))
        self.assertEqual(self.calls, ["delete-check", "delete-unlink", "forget"])
        calls = len(self.calls); self.assertEqual(self.delete(), result); self.assertEqual(len(self.calls), calls)
    def test_unknown_unlink_persists_barrier_and_retry_resumes(self):
        self.failure = "delete-unlink"
        with self.assertRaises(writer.WriteRefused): self.delete()
        self.assertEqual(self.store.get("line_deletions", "test")["stage"], "accepted")
        membership = config.assemble({name: self.store.list(name) for name in config.COLLECTIONS})[0]
        self.assertNotIn("test", membership["defaults"]["accounts"])
        self.assertNotIn(JID_A, membership["groups"])
        self.assertIsNone(membership["defaults"]["contact_account"])
        raw = {name: self.store.list(name) for name in config.COLLECTIONS}
        for collection, key, fields in [("groups", JID_A, {"note": "stale edit"}), ("groups", JID_B, {"account": "test"}),
                                         ("lines", "test", {"number": "+263999999999"}), ("settings", config.SETTINGS_DOC, {"contact_account": "test"})]:
            with self.assertRaises(writer.WriteRefused): writer.prepare(raw, collection, key, fields)
        self.failure = None; self.assertTrue(self.delete()["deleted"])
    def test_config_conflict_before_barrier_leaves_all_data_unchanged(self):
        before = copy.deepcopy(self.store.docs); self.store.fail_commit = True
        with self.assertRaises(config.ConfigUnavailable): self.delete()
        self.assertEqual(before, self.store.docs)
        self.assertEqual(self.calls, ["delete-check"])
    def test_pairing_refusal_does_not_accept_deletion(self):
        self.failure = "delete-check"; before = copy.deepcopy(self.store.docs)
        with self.assertRaises(writer.WriteRefused): self.delete()
        self.assertEqual(before, self.store.docs)
    def test_lost_forget_ack_keeps_pending_row_even_when_gateway_account_is_absent(self):
        self.failure = "forget"
        with self.assertRaises(writer.WriteRefused): self.delete()
        self.assertEqual(self.store.get("line_deletions", "test")["stage"], "configured")
        # The real Store issues an IN query; this fixture doesn't implement IN.
        with patch.object(self.store, "list", side_effect=lambda name, where=None: list(self.store.docs.get(name, {}).items())):
            payload = deletion.pending_accounts({"observedAt": "now", "accounts": []}, self.store)
        self.assertEqual(payload["accounts"][0]["id"], "test")
        self.assertTrue(payload["accounts"][0]["deletionPending"])
        self.failure = None; self.calls = []; self.assertTrue(self.delete()["deleted"])
        self.assertEqual(self.calls, ["forget"])
    def test_reassigned_group_is_preserved_and_default_implicit_assignments_are_removed(self):
        self.failure = "delete-unlink"
        with self.assertRaises(writer.WriteRefused): self.delete()
        self.put("groups", JID_A, {"account": "default", "promos": ["cv"], "note": "moved"})
        self.failure = None; self.assertEqual(self.delete()["removedGroups"], 0)
        self.assertEqual(self.store.get("groups", JID_A)["note"], "moved")
        self.put("groups", JID_A, {"promos": ["cv"], "note": "implicit default"})
        self.delete("default")
        self.assertIsNone(self.store.get("groups", JID_A)); self.assertIsNone(self.store.get("groups", JID_B))
    def test_config_only_and_gateway_only_lines_can_be_deleted(self):
        self.gateway = lambda request: {"exists": False, "unlinked": True, "forgotten": True}
        self.assertTrue(self.delete()["deleted"])
        self.gateway = lambda request: {"exists": True, "unlinked": True, "forgotten": True}
        self.assertTrue(self.delete("gateway_only")["deleted"])
    def test_interrupted_group_cleanup_keeps_accurate_count_and_audits(self):
        original = deletion.commit
        def fail_group(store, docs=(), deletes=(), env=None):
            if deletes: raise config.ConfigUnavailable("conflict")
            return original(store, docs, deletes, env)
        with patch.object(deletion, "commit", side_effect=fail_group):
            with self.assertRaises(config.ConfigUnavailable): self.delete()
        self.assertEqual(self.store.get("line_deletions", "test")["removedGroups"], 0)
        self.assertIsNotNone(self.store.get("groups", JID_A))
        self.assertEqual(self.delete()["removedGroups"], 1)
    def test_line_lock_and_pending_tombstone_block_link_and_start(self):
        self.failure = "delete-unlink"
        with self.assertRaises(writer.WriteRefused): self.delete()
        for request in [{"action": "start", "accountId": "test"}, {"action": "link", "accountId": "test", "create": True}]:
            with self.assertRaises(writer.WriteRefused): deletion.control(request, self.gateway, self.env, self.store)
        with deletion.line_lock("test", self.env):
            with self.assertRaises(writer.WriteRefused): self.delete()
            with deletion.submission("test", JID_A, self.env) as allowed:
                self.assertFalse(allowed)
    def test_completed_line_can_only_be_reused_by_explicit_creation(self):
        self.delete()
        with self.assertRaises(writer.WriteRefused): deletion.control({"action": "link", "accountId": "test"}, self.gateway, self.env, self.store)
        deletion.control({"action": "link", "accountId": "test", "create": True}, self.gateway, self.env, self.store)
        self.assertIsNone(self.store.get("lines", "test")); self.assertIsNone(self.store.get("line_deletions", "test"))
        self.assertIsNone(self.store.get("groups", JID_A))
    def test_cleanup_deadline_resumes_without_repeating_completed_group_removals(self):
        with patch.object(deletion.time, "monotonic", side_effect=[0, 100]):
            with self.assertRaises(writer.WriteRefused) as caught: self.delete()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(self.store.get("line_deletions", "test")["stage"], "unlinked")
        self.calls = []; self.assertEqual(self.delete()["removedGroups"], 1)
        self.assertEqual(self.calls, ["forget"])

    def test_lost_completion_commit_resumes_with_existing_audits(self):
        original = deletion.commit
        def fail_complete(store, docs=(), deletes=(), env=None):
            if any(collection == "line_deletions" and fields["stage"] == "complete" for collection, key, fields, exists in docs):
                raise config.ConfigUnavailable("lost commit")
            return original(store, docs, deletes, env)
        with patch.object(deletion, "commit", side_effect=fail_complete):
            with self.assertRaises(config.ConfigUnavailable): self.delete()
        count = len(self.store.list("audit"))
        self.assertEqual(self.delete()["removedGroups"], 1)
        self.assertEqual(len(self.store.list("audit")), count)

    def test_fresh_send_guard_blocks_retired_reassigned_or_removed_groups(self):
        with patch.object(config, "credentials", return_value={"project_id": "test"}), patch.object(config, "access_token", return_value="fixture"), patch.object(config, "_request") as read:
            read.return_value = {"fields": config.encode_fields({"deleted": True})}
            with deletion.submission("test", JID_A, self.env) as active: self.assertFalse(active)
            self.assertEqual(read.call_count, 1)
            # Even after explicit ID reuse, a run's stale group snapshot cannot send.
            for current_group, expected in [(None, False), ({"account": "default"}, True), ({"account": "test"}, True)]:
                read.side_effect = [{"fields": config.encode_fields({"number": "+263123456789"})}, [], None if current_group is None else {"fields": config.encode_fields(current_group)}]
                with deletion.submission("test", JID_A, self.env) as active: self.assertEqual(active, expected)
            read.side_effect = config.ConfigUnavailable("outage")
            with self.assertRaises(config.ConfigUnavailable):
                with deletion.submission("test", JID_A, self.env): pass

    def test_ordinary_account_controls_do_not_require_the_configuration_write_key(self):
        with patch("console_campaigns.Store", return_value=self.store) as factory:
            deletion.control({"action": "pause", "accountId": "test"}, self.gateway, self.env)
            factory.assert_called_once_with(self.env)
            with self.assertRaises(writer.WriteRefused):
                deletion.control({"action": "delete", "accountId": "test", "actor": "operator"}, self.gateway, self.env)

    def test_discovery_selected_line_is_retired_without_shared_group_failover(self):
        from roster_test_support import inventory
        import group_roster
        self.put("groups", JID_A, {"promos": ["cv"], "status": "active", "note": "no line preference"})
        inventory(self.tmp.name, [JID_A], "test")
        inventory(self.tmp.name, [JID_A], "secondary")
        # Sorted candidate names choose secondary; make test the explicit preference
        # in discovery by keeping secondary paused until acceptance is recorded.
        inventory(self.tmp.name, [JID_A], "secondary", connected=False)
        self.failure = "delete-unlink"
        with self.assertRaises(writer.WriteRefused): self.delete()
        inventory(self.tmp.name, [JID_A], "secondary")
        raw = {name: self.store.list(name) for name in config.COLLECTIONS}
        membership = config.assemble(raw)[0]
        projected, _ = group_roster.resolve(membership, self.env)
        self.assertNotIn(JID_A, projected["groups"])
        self.assertIn(JID_A, self.store.get("lines", "test")["retiredGroups"])
        with self.assertRaises(writer.WriteRefused): writer.prepare(raw, "groups", JID_A, {"promos": ["cv"]})
        self.failure = None
        self.assertEqual(self.delete()["removedGroups"], 1)
        raw = {name: self.store.list(name) for name in config.COLLECTIONS}
        projected, _ = group_roster.resolve(config.assemble(raw)[0], self.env)
        self.assertEqual(projected["groups"][JID_A]["account"], "secondary")
        self.assertEqual(projected["groups"][JID_A]["promos"], [])

    def test_fresh_group_barrier_blocks_an_old_runs_shared_line_failover(self):
        with patch.object(config, "credentials", return_value={"project_id": "test"}), patch.object(config, "access_token", return_value="fixture"), patch.object(config, "_request") as read:
            read.side_effect = [{"fields": config.encode_fields({"number": "+123"})}, [{"document": {"name": "retired-line"}}]]
            with deletion.submission("secondary", JID_A, self.env) as active:
                self.assertFalse(active)
            self.assertEqual(read.call_count, 2)

    def test_capability_is_off_by_default(self):
        self.assertFalse(deletion.capability({})["delete"])
        self.assertTrue(deletion.capability(self.env)["delete"])
        before = copy.deepcopy(self.store.docs)
        with self.assertRaises(writer.WriteRefused): deletion.delete("test", "actor", self.store, self.gateway, {})
        self.assertEqual(before, self.store.docs)

if __name__ == "__main__": unittest.main()
