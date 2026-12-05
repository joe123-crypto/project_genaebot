"""Synthetic clocks, concurrent runners and real broadcast/preview integration."""
import copy
import datetime as dt
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "workspace/lib"), str(ROOT / "deploy")]
import campaign_delivery as delivery
import promo_broadcast as pb
import promo_fixture

DAY = dt.date(2026, 12, 5)


class Clock:
    def __init__(self, now):
        self.value = now
        self.sleeps = []

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds


def fixture(count=30):
    membership = promo_fixture.membership()
    membership["promos"] = {"alpha": promo_fixture.campaign("alpha", "09:05", images=0),
                            "beta": promo_fixture.campaign("beta", "09:15", images=0)}
    membership["promos"]["alpha"]["deliveryMode"] = "spread"
    membership["groups"] = dict(promo_fixture.group(n + 1, ["alpha"], account="default") for n in range(count))
    return membership


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"OPENCLAW_STATE_DIR": self.tmp.name}
        self.membership = fixture()
        self.switches = {"alpha": True, "beta": True}
        self.start = delivery.start_at(self.membership["promos"]["alpha"], "primary", DAY)
        self.clock = Clock(self.start)
        self.store = delivery.Store(self.env, now=self.clock.now, sleep=self.clock.sleep)

    def proposal(self, membership=None, entry="primary", day=DAY):
        return delivery.make_plan("alpha", entry, day, membership or self.membership, self.switches)

    def test_preview_does_not_create_store_and_matches_persisted_plan(self):
        proposal = self.proposal()
        preview = self.store.report(proposal)
        self.assertFalse(self.store.path.exists())
        self.store.plan(proposal)
        self.assertEqual(preview, self.store.report(proposal))
        self.assertEqual(preview["pendingCount"], 30)
        self.assertFalse(preview["insufficientCapacity"])

    def test_window_scales_with_competing_work_on_same_line_only(self):
        base = self.proposal()["windowSeconds"]
        shared = copy.deepcopy(self.membership)
        shared["groups"].update(dict(promo_fixture.group(n + 100, ["beta"], account="default") for n in range(40)))
        self.assertGreater(self.proposal(shared)["windowSeconds"], base)
        for group in shared["groups"].values():
            if "beta" in group["promos"]:
                group["account"] = "ads"
        self.assertEqual(self.proposal(shared)["windowSeconds"], base)
        self.assertGreaterEqual(base, 3600)

    def test_shuffle_gaps_and_breaks_are_durable_and_change_per_occurrence(self):
        plan = self.store.plan(self.proposal())
        order = [row["jid"] for row in plan["items"]]
        self.assertNotEqual(order, sorted(order))
        self.assertNotEqual(order, [row["jid"] for row in self.proposal(day=DAY + dt.timedelta(days=1))["items"]])
        self.assertTrue(all(20 <= row["gap"] <= 60 for row in plan["items"]))
        pauses = [row["pause"] for row in plan["items"] if row["pause"]]
        self.assertTrue(pauses)
        self.assertTrue(all(180 <= pause <= 480 for pause in pauses))
        changed = fixture(1)
        restarted = delivery.Store(self.env, now=self.clock.now, sleep=self.clock.sleep)
        self.assertEqual(restarted.plan(self.proposal(changed)), plan)

    def test_shared_line_cooldown_applies_to_standard_campaign_and_survives_restart(self):
        plan = self.store.plan(self.proposal())
        row = plan["items"][0]
        self.clock.value = row["planned"]
        with self.store.turn("default", enforce=True) as paced:
            attempt = self.store.begin_attempt(plan, row["jid"], "default", paced=paced, gap=row["gap"], pause=0)
            self.store.complete_attempt(attempt, "confirmed")
        restarted = delivery.Store(self.env, now=self.clock.now, sleep=self.clock.sleep)
        before = self.clock.now()
        with restarted.turn("default") as paced:
            self.assertTrue(paced)
            self.assertGreaterEqual(self.clock.now() - before, row["gap"])
        self.assertNotIn(row["jid"], [row["jid"] for row in restarted.pending(plan)])

    def test_interrupted_attempt_is_uncertain_and_not_resubmitted(self):
        plan = self.store.plan(self.proposal())
        row = plan["items"][0]
        self.store.begin_attempt(plan, row["jid"], "default", paced=True, gap=30, pause=0)
        self.assertIsNone(self.store.begin_attempt(plan, row["jid"], "default", paced=True))
        self.assertEqual(self.store.report(plan)["uncertainCount"], 1)
        self.assertEqual(len(self.store.pending(plan)), 29)

    def test_known_failure_can_retry_inside_window_but_queued_send_cannot(self):
        plan = self.store.plan(self.proposal())
        row = plan["items"][0]
        attempt = self.store.begin_attempt(plan, row["jid"], "default", paced=True)
        self.store.complete_attempt(attempt, "failed")
        self.assertIn(row["jid"], [item["jid"] for item in self.store.pending(plan)])
        retry = self.store.begin_attempt(plan, row["jid"], "default", paced=True)
        self.assertIsNotNone(retry)
        self.store.complete_attempt(retry, "queued")
        self.assertIsNone(self.store.begin_attempt(plan, row["jid"], "default", paced=True))

    def test_expiry_never_waits_or_accelerates_and_reports_deferrals(self):
        plan = self.store.plan(self.proposal())
        deadline = self.start + plan["windowSeconds"]
        self.clock.value = deadline
        with self.store.turn("default", enforce=True, deadline=deadline) as paced:
            self.assertIsNone(paced)
        self.store.finish_pending(plan["occurrence"])
        self.assertFalse(self.clock.sleeps)
        self.assertEqual(self.store.report(plan)["deferredCount"], 30)

    def test_cooldown_contention_flags_insufficient_capacity(self):
        plan = self.store.plan(self.proposal())
        with self.store.db() as db:
            db.execute("UPDATE lines SET next_at=?", (self.start + plan["windowSeconds"] + 300,))
        self.assertTrue(self.store.report(plan)["insufficientCapacity"])

    def test_midnight_and_multiple_entries_keep_separate_occurrences(self):
        doc = self.membership["promos"]["alpha"]
        doc["scheduleEntries"] = {
            "late": {"cron": "55 23 * * *", "timezone": "Africa/Harare"},
            "early": {"cron": "5 0 * * *", "timezone": "Africa/Harare"}}
        late = self.store.plan(self.proposal(entry="late"))
        early = self.store.plan(self.proposal(entry="early", day=DAY + dt.timedelta(days=1)))
        self.assertNotEqual(late["occurrence"], early["occurrence"])
        self.assertGreater(dt.datetime.fromisoformat(late["endAt"].replace("Z", "+00:00")).date(), DAY)
        self.assertEqual(late["day"], str(DAY))

    def test_timezone_uses_native_weekday_for_group_cadence(self):
        membership = fixture(1)
        doc = membership["promos"]["alpha"]
        doc["schedule"] = promo_fixture.schedule("23:05", timezone="America/New_York")
        group = next(iter(membership["groups"].values()))
        group["weekly"] = {"alpha": [4]}  # Friday there; Saturday in Harare.
        plan = self.proposal(membership)
        self.assertEqual(len(plan["items"]), 1)
        self.assertEqual(plan["day"], str(DAY))

    def test_locks_are_shared_between_runners_but_other_lines_are_independent(self):
        entered, release, second = threading.Event(), threading.Event(), threading.Event()
        store = delivery.Store(self.env)
        def first():
            with store.turn("default"):
                entered.set()
                release.wait(3)
        def contender():
            with delivery.Store(self.env).turn("default"):
                second.set()
        one = threading.Thread(target=first)
        two = threading.Thread(target=contender)
        one.start()
        self.assertTrue(entered.wait(2))
        two.start()
        try:
            with store.turn("ads"):
                self.assertFalse(second.is_set())
        finally:
            release.set()
            one.join(3)
            two.join(3)
        self.assertTrue(second.is_set())

    def test_real_broadcast_uses_window_and_retries_do_not_duplicate(self):
        import group_roster
        config = fixture(5)
        groups = config["groups"]
        for group in groups.values():
            group.update(postingAccounts=["default"], memberAccounts=["default"], canPost=True, postingAccount="default")
        source = {"mode": "firestore", "source": "firestore", "enabled": True,
                  "membership": config, "savedMembership": config, "switches": self.switches,
                  "doc": {"groups": list(groups)}, "rosterEnv": self.env}
        sent = []
        def send(jid, *args, **kwargs):
            sent.append((jid, self.clock.now()))
            return True, '{"messageId":"m"}'
        arguments = dict(text="Test", image=[], text_only=True, state_file=str(Path(self.tmp.name) / "state.json"),
                         promo_name="alpha-promo", run_day=DAY, caps=None, argv=[], cron_timeout=60,
                         account_status=lambda accounts: {a: True for a in accounts}, resolve_config=lambda *a: source,
                         delivery_source=source, delivery_store=self.store, delivery_eligible=lambda *a: True,
                         sleep=self.clock.sleep)
        with patch.object(pb, "send_ad", side_effect=send), patch.object(group_roster, "resolve", return_value=(config, {})), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(pb.broadcast(**arguments), 0)
            self.assertEqual(pb.broadcast(**arguments), 0)
        self.assertEqual(len(sent), 5)
        self.assertGreater(sent[-1][1] - sent[0][1], 1800)
        self.assertTrue(all(b[1] - a[1] >= 20 for a, b in zip(sent, sent[1:])))
        with self.store.db(write=False) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts WHERE outcome='confirmed'").fetchone()[0], 5)

    def run_with_live_checks(self, send, *, fresh=None, connected=True):
        import group_roster
        config = fixture(5)
        for group in config["groups"].values():
            group.update(postingAccounts=["default"], memberAccounts=["default"], canPost=True, postingAccount="default")
        source = {"mode": "firestore", "source": "firestore", "enabled": True,
                  "membership": config, "savedMembership": config, "switches": self.switches,
                  "doc": {"groups": list(config["groups"])}, "rosterEnv": self.env}
        loaded = fresh or (lambda **kwargs: {"membership": copy.deepcopy(config), "enabled": self.switches})
        with patch.object(pb, "send_ad", side_effect=send), patch.object(group_roster, "resolve", return_value=(config, {})), \
             patch.object(pb.operator_config, "load", side_effect=loaded) as reads, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = pb.broadcast(text="Test", image=[], text_only=True, state_file=str(Path(self.tmp.name) / "live-state.json"),
                         promo_name="alpha-promo", run_day=DAY, caps=None, argv=[], cron_timeout=60,
                         account_status=lambda accounts: {a: connected for a in accounts}, resolve_config=lambda *a: source,
                         delivery_source=source, delivery_store=self.store, sleep=self.clock.sleep)
        return result, reads

    def test_live_group_pause_is_rechecked_before_each_dispatch(self):
        fresh = fixture(5)
        sent = []
        def send(jid, *args, **kwargs):
            sent.append(jid)
            for group in fresh["groups"].values():
                group["paused_promos"] = ["alpha"]
            return True, '{"messageId":"m"}'
        result, reads = self.run_with_live_checks(send, fresh=lambda **kwargs: {"membership": fresh, "enabled": self.switches})
        self.assertEqual(result, 0)
        self.assertEqual(len(sent), 1)
        self.assertTrue(all(call.kwargs["allow_snapshot"] is False and len(call.kwargs["group_ids"]) == 1 for call in reads.call_args_list))
        self.assertEqual(self.store.report(self.proposal())["deferredCount"], 4)

    def test_offline_line_has_no_catch_up(self):
        sent = []
        self.run_with_live_checks(lambda *a, **k: sent.append(a), connected=False)
        self.assertFalse(sent)
        self.assertFalse(self.clock.sleeps)
        self.assertEqual(self.store.report(self.proposal())["deferredCount"], 5)

    def test_expiry_during_live_validation_never_submits(self):
        sent = []
        def delayed_read(**kwargs):
            self.clock.value += 3600
            return {"membership": fixture(5), "enabled": self.switches}
        self.run_with_live_checks(lambda *a, **k: sent.append(a), fresh=delayed_read)
        self.assertFalse(sent)
        self.assertEqual(self.store.report(self.proposal())["deferredCount"], 5)

    def test_restart_resumes_untouched_targets_without_repeating_uncertain_send(self):
        sent = []
        def crash(jid, *args, **kwargs):
            sent.append(jid)
            raise RuntimeError("process interrupted after submission")
        with self.assertRaises(RuntimeError):
            self.run_with_live_checks(crash)
        self.run_with_live_checks(lambda jid, *a, **k: (sent.append(jid) or (True, '{"messageId":"m"}')))
        self.assertEqual(len(sent), 5)
        self.assertEqual(len(set(sent)), 5)
        self.assertEqual(self.store.report(self.proposal())["uncertainCount"], 1)

    def test_mode_change_carries_timeout_and_waits_for_scheduler_ack(self):
        import operator_config
        import operator_writer
        membership = fixture(100)
        membership["promos"]["alpha"]["deliveryMode"] = "standard"
        raw = {name: [(key, operator_config.encode_fields(value)) for key, value in docs]
               for name, docs in promo_fixture.documents(membership, self.switches).items()}
        fields, before, _, _ = operator_writer.prepare(raw, "campaigns", "alpha", {"deliveryMode": "spread"})
        self.assertEqual(fields["scheduleStatus"], "pending")
        self.assertGreater(fields["timeoutSeconds"], before["timeoutSeconds"])
        with self.assertRaises(operator_writer.WriteRefused):
            operator_writer.prepare(raw, "campaigns", "alpha", {"deliveryMode": "sometimes"})

    def test_disabling_trial_keeps_an_existing_occurrence_visible(self):
        self.store.plan(self.proposal())
        self.membership["promos"]["alpha"]["deliveryMode"] = "standard"
        projection = delivery.read_fields("alpha", "primary", DAY, self.membership, self.switches, self.env)
        self.assertEqual(projection["deliveryMode"], "standard")
        self.assertEqual(projection["delivery"]["occurrence"], delivery.occurrence_id("alpha", "primary", DAY))

    def test_expired_unfinished_plans_do_not_create_a_future_backlog(self):
        yesterday = self.store.plan(self.proposal(day=DAY - dt.timedelta(days=1)))
        # Simulate a killed process: its untouched targets still say pending.
        self.assertTrue(self.store.pending(yesterday))
        today = self.store.plan(self.proposal())
        self.assertFalse(self.store.report(today)["insufficientCapacity"])
        comparison = self.store.comparison(self.start - 86400, self.start)
        self.assertEqual(comparison["deferredCount"], 30)

    def test_timing_report_compares_a_full_synthetic_schedule_cycle(self):
        for offset in range(-7, 0):
            day = DAY + dt.timedelta(days=offset)
            plan = {"mode": "standard", "campaign": "alpha", "entryId": "primary", "day": str(day),
                    "occurrence": delivery.occurrence_id("alpha", "primary", day)}
            for index, jid in enumerate(self.membership["groups"]):
                self.clock.value = self.start + offset * 86400 + index * 40
                attempt = self.store.begin_attempt(plan, jid, "default", paced=False)
                self.store.complete_attempt(attempt, "confirmed")
        for offset in range(7):
            day = DAY + dt.timedelta(days=offset)
            plan = self.store.plan(self.proposal(day=day))
            for item in plan["items"]:
                self.clock.value = item["planned"]
                attempt = self.store.begin_attempt(plan, item["jid"], item["line"], paced=True,
                                                   planned=item["planned"], gap=item["gap"], pause=item["pause"])
                self.store.complete_attempt(attempt, "confirmed")
        report = self.store.comparison(self.start, self.start + 7 * 86400)
        self.assertEqual(report["rows"][0]["confirmed"], 210)
        self.assertGreater(report["rows"][0]["deliverySpreadSeconds"], 6 * 86400)
        self.assertEqual(report["deferredCount"], 0)
        baseline = self.store.comparison(self.start - 7 * 86400, self.start)
        self.assertEqual(baseline["rows"][0]["confirmed"], 210)
        self.assertGreater(report["rows"][0]["meanOccurrenceSpreadSeconds"], baseline["rows"][0]["meanOccurrenceSpreadSeconds"])


if __name__ == "__main__":
    unittest.main()
