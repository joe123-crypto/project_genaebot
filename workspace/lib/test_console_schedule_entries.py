import copy
import datetime as dt
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import console_schedule_entries as entries
import console_schedule as schedule
import operator_config as config
import operator_writer as writer
import promo_broadcast
from test_console_schedule import Schedule, DAY, JOB, ALERT, campaign as campaign_doc
from test_console_campaigns import FakeGateway
from test_operator_config import JID_A
import console_campaigns as campaigns


class EntryGateway(FakeGateway):
    def __call__(self, args):
        if args[0] == "rm":
            self.calls.append(args)
            self.jobs = [job for job in self.jobs if job["id"] != args[1]]
            return {}
        before = len(self.jobs)
        result = super().__call__(args)
        if args[0] == "add":
            self.jobs[-1]["id"] = "entry-%d" % before
        return result


class Entries(unittest.TestCase):
    def setUp(self):
        Schedule.setUp(self)
        self.gateway = EntryGateway()
        self.slug = "borehole-drilling"

    def body(self, entry_id="repeat-1", operation="request-1", **overrides):
        doc = self.store.get("campaigns", self.slug)
        change = {"slug": self.slug, "entryId": entry_id, "expectedRevision": entries.revision(doc),
                  "create": entry_id not in entries.entries(doc), "time": "12:15", "paused": False, "skipped": False, "deleted": False}
        change.update(overrides)
        return {"operationId": operation, "date": str(DAY), "timezone": "Africa/Harare", "actor": "Operator", "changes": [change]}

    def test_daily_repeat_receipt_is_atomic_and_replay_does_not_duplicate(self):
        body = self.body()
        result = entries.save(body, self.store, self.env)
        self.assertEqual(result, entries.save(body, self.store, self.env))
        self.assertEqual(len(self.store.commits), 1)
        self.assertEqual(len(self.store.get("campaigns", self.slug)["scheduleEntries"]), 2)
        self.assertEqual(result["entries"][0]["recurrence"]["weekdays"], list(range(7)))
        with self.assertRaises(writer.WriteRefused):
            entries.save({**body, "changes": [{**body["changes"][0], "time": "13:00"}]}, self.store, self.env)
        self.assertEqual(len(self.store.docs["audit"]), 1)

    def unscheduled(self):
        """The campaign as the console creates it with no posting time."""
        doc = {key: value for key, value in self.store.get("campaigns", self.slug).items() if key != "schedule"}
        doc["scheduleEntries"] = {}
        self.store.docs["campaigns"][self.slug] = config.encode_fields(doc)
        return self.store.get("campaigns", self.slug)

    def test_first_run_can_be_added_to_a_campaign_that_has_none(self):
        """Adding a campaign to the timeline is the only way an unscheduled one
        ever gets a run, so `create` must work with no primary to copy."""
        doc = self.unscheduled()
        self.assertEqual(entries.entries(doc), {})
        body = self.body(entry_id="first-run")
        self.assertTrue(body["changes"][0]["create"])
        result = entries.save(body, self.store, self.env)
        saved = self.store.get("campaigns", self.slug)
        self.assertEqual(list(saved["scheduleEntries"]), ["first-run"])
        self.assertNotIn("schedule", saved)
        self.assertEqual(result["entries"][0]["time"], "12:15")
        self.assertEqual(result["entries"][0]["recurrence"]["weekdays"], list(range(7)))

    def test_entry_only_campaign_reports_its_actual_occurrence(self):
        self.unscheduled()
        entries.save(self.body(entry_id="first-run"), self.store, self.env)
        doc = self.store.get("campaigns", self.slug)
        self.assertEqual(campaigns.schedule_occurrence(doc, DAY), (DAY, 12 * 60 + 15))
        self.assertEqual(campaigns.schedule_minutes(doc, DAY), 12 * 60 + 15)
        self.assertEqual(campaigns.occurrences_for_day(doc, DAY), ["first-run"])
        doc["scheduleEntries"]["first-run"]["paused"] = True
        self.assertIsNone(campaigns.schedule_occurrence(doc, DAY))
        doc["scheduleEntries"]["first-run"]["paused"] = False
        doc["scheduleEntries"]["first-run"]["skipDates"] = [str(DAY)]
        self.assertIsNone(campaigns.schedule_occurrence(doc, DAY))

    def test_create_with_custom_weekdays_outside_displayed_day(self):
        doc = self.unscheduled()
        body = self.body(entry_id="weekly-run")
        days = [(DAY.weekday() + 1) % 7]
        body["changes"][0]["weekdays"] = days
        result = entries.save(body, self.store, self.env)
        row = result["entries"][0]
        self.assertFalse(row["occursOnDate"])
        self.assertEqual(row["time"], "12:15")
        self.assertEqual(row["recurrence"]["weekdays"], days)
        self.assertIsNone(row["confirmed"])
        saved = self.store.get("campaigns", self.slug)
        self.assertEqual(entries.rows(self.slug, saved, DAY), [])
        self.assertEqual(len(entries.rows(self.slug, saved, DAY + dt.timedelta(days=1))), 1)
        self.assertEqual(entries.save(body, self.store, self.env), result)
        self.assertEqual(len(self.store.get("campaigns", self.slug)["scheduleEntries"]), 1)

    def test_create_with_custom_weekdays_today_keeps_switch(self):
        self.unscheduled()
        self.store.docs["campaigns"][self.slug].update(config.encode_fields({"enabled": False}))
        body = self.body(entry_id="weekly-run")
        body["changes"][0]["weekdays"] = [DAY.weekday()]
        result = entries.save(body, self.store, self.env)
        self.assertTrue(result["entries"][0]["occursOnDate"])
        self.assertFalse(result["entries"][0]["campaignEnabled"])
        self.assertFalse(self.store.get("campaigns", self.slug)["enabled"])

    def test_invalid_weekdays_rejected_without_writes(self):
        for days in ([], [7], [-1], [0, 0], [True], "Monday", None):
            body = self.body(entry_id="weekly-run")
            body["changes"][0]["weekdays"] = days
            with self.assertRaises(writer.WriteRefused):
                entries.save(body, self.store, self.env)
        body = self.body(entry_id="primary")
        body["changes"][0]["weekdays"] = [0]
        with self.assertRaises(writer.WriteRefused):
            entries.save(body, self.store, self.env)

    def test_revision_quoted_for_an_unscheduled_campaign_is_the_one_save_checks(self):
        """The console reads the campaign row's revision when it adds a first
        run. A row quoting the schedule-level revision would always be refused."""
        doc = self.unscheduled()
        row = schedule.read_fields(doc, DAY, self.slug)
        self.assertEqual(row["scheduleEntries"], [])
        self.assertIsNone(row["hour"])
        self.assertEqual(row["cron"], "")
        self.assertEqual(row["scheduleEdit"]["revision"], entries.revision(doc))
        body = self.body(entry_id="first-run")
        body["changes"][0]["expectedRevision"] = row["scheduleEdit"]["revision"]
        entries.save(body, self.store, self.env)
        self.assertEqual(list(self.store.get("campaigns", self.slug)["scheduleEntries"]), ["first-run"])

    def test_deleting_the_last_run_keeps_the_campaign_and_reports_no_time(self):
        """Removing a campaign from the timeline must not delete it, and must
        not leave readers reporting a time at which nothing fires."""
        entries.save(self.body(entry_id="primary", deleted=True), self.store, self.env)
        doc = self.store.get("campaigns", self.slug)
        self.assertIsNotNone(doc)
        self.assertFalse(doc.get("deleted", False))
        self.assertTrue(doc["scheduleEntries"]["primary"]["deleted"])
        row = schedule.read_fields(doc, DAY, self.slug)
        self.assertEqual(row["scheduleEntries"], [])
        self.assertIsNone(row["hour"])
        self.assertIsNone(row["minute"])
        self.assertIsNone(row["scheduleMinutes"])
        self.assertEqual(row["cron"], "")

    def test_conflicts_and_failed_commit_leave_all_entries_unchanged(self):
        body = self.body()
        body["changes"].append({**body["changes"][0], "entryId": "repeat-2", "expectedRevision": "b" * 64})
        with self.assertRaises(writer.WriteRefused):
            entries.save(body, self.store, self.env)
        self.assertNotIn("scheduleEntries", self.store.get("campaigns", self.slug))
        self.store.fail_commit = True
        with self.assertRaises(config.ConfigUnavailable):
            entries.save(self.body(), self.store, self.env)
        self.assertNotIn("scheduleEntries", self.store.get("campaigns", self.slug))

    def test_pause_skip_delete_are_independent_and_reconcile_never_runs_now(self):
        entries.save(self.body(), self.store, self.env)
        schedule.reconcile_one(self.slug, self.store, self.env, self.gateway)
        self.assertEqual(len(self.gateway.jobs), 2)
        entries.save(self.body(operation="pause", paused=True), self.store, self.env)
        schedule.reconcile_one(self.slug, self.store, self.env, self.gateway)
        self.assertTrue(next(job for job in self.gateway.jobs if job["name"] == JOB)["enabled"])
        self.assertFalse(next(job for job in self.gateway.jobs if job["name"].startswith("console-entry"))["enabled"])
        entries.save(self.body(operation="skip", skipped=True), self.store, self.env)
        doc = self.store.get("campaigns", self.slug)
        self.assertFalse(entries.allowed(doc, "repeat-1", DAY))
        self.assertTrue(entries.allowed(doc, "primary", DAY))
        self.assertTrue(entries.allowed(doc, "repeat-1", DAY + dt.timedelta(days=1)))
        entries.save(self.body(operation="delete", deleted=True), self.store, self.env)
        schedule.reconcile_one(self.slug, self.store, self.env, self.gateway)
        entries.apply_jobs(self.slug, self.store.get("campaigns", self.slug), self.gateway)
        self.assertEqual(len(self.gateway.jobs), 1)
        self.assertTrue(self.store.get("campaigns", self.slug)["scheduleEntries"]["repeat-1"]["deleted"])
        self.assertFalse(any(call[0] == "run" for call in self.gateway.calls))

    def test_created_entry_job_takes_its_failure_alert_from_an_edit(self):
        entries.save(self.body(), self.store, self.env)
        schedule.reconcile_one(self.slug, self.store, self.env, self.gateway)
        self.assertFalse([call for call in self.gateway.calls
                          if call[0] == "add" and any(flag.startswith("--failure-alert") for flag in call)])
        job = next(job for job in self.gateway.jobs if job["name"].startswith("console-entry"))
        self.assertEqual(job["failureAlert"]["to"], ALERT)
        self.assertTrue(job["enabled"])
        entry = self.store.get("campaigns", self.slug)["scheduleEntries"]["repeat-1"]
        self.assertEqual(entry["confirmed"]["cron"], "15 12 * * *")

    def test_a_pass_with_nothing_changed_edits_no_job(self):
        entries.save(self.body(), self.store, self.env)
        schedule.reconcile_one(self.slug, self.store, self.env, self.gateway)
        self.assertEqual(len(self.gateway.jobs), 2)
        before = copy.deepcopy(self.gateway.jobs)
        self.gateway.calls.clear()
        entries.reconcile(self.slug, self.store, self.env, self.gateway)
        self.assertEqual([call[0] for call in self.gateway.calls if call[0] != "list"], [])
        self.assertEqual(self.gateway.jobs, before)

    def test_a_job_that_drifted_is_still_edited_back(self):
        entries.save(self.body(), self.store, self.env)
        schedule.reconcile_one(self.slug, self.store, self.env, self.gateway)
        job = next(job for job in self.gateway.jobs if job["name"].startswith("console-entry"))
        job["payload"]["timeoutSeconds"] += 60
        job["enabled"] = False
        legacy = next(job for job in self.gateway.jobs if job["name"] == JOB)
        legacy["payload"]["argv"] = ["python3", str(Path(entries.__file__).resolve().parents[1] / "bin" / "run-console-campaign"), self.slug]
        self.gateway.calls.clear()
        entries.reconcile(self.slug, self.store, self.env, self.gateway)
        edited = {call[1] for call in self.gateway.calls if call[0] == "edit"}
        self.assertEqual(edited, {job["id"], legacy["id"]})
        doc = self.store.get("campaigns", self.slug)
        refreshed = {j["id"]: j for j in self.gateway.jobs}
        self.assertTrue(refreshed[job["id"]]["enabled"])
        self.assertEqual(refreshed[job["id"]]["payload"]["timeoutSeconds"], doc.get("timeoutSeconds", 7200))
        self.assertEqual(refreshed[legacy["id"]]["payload"]["argv"][1], entries.command(self.slug, "primary")[1])

    def test_an_entry_may_not_be_created_or_moved_onto_the_hour(self):
        with self.assertRaisesRegex(writer.WriteRefused, "not on the hour"):
            entries.save(self.body(time="06:00"), self.store, self.env)
        self.assertNotIn("scheduleEntries", self.store.get("campaigns", self.slug))
        entries.save(self.body(), self.store, self.env)
        with self.assertRaisesRegex(writer.WriteRefused, "not on the hour"):
            entries.save(self.body(operation="move", time="06:00"), self.store, self.env)
        self.assertEqual(self.store.get("campaigns", self.slug)["scheduleEntries"]["repeat-1"]["cron"], "15 12 * * *")

    def test_a_switched_off_campaign_saves_and_is_still_revision_checked(self):
        stored = self.store.get("campaigns", self.slug)
        self.store.docs["campaigns"][self.slug] = config.encode_fields({**stored, "enabled": False})
        # The reader's document comes from assembled membership, which lifts the
        # switch out of the definition; the writer reads the stored document. The
        # precondition has to mean the same thing on both sides.
        self.assertEqual(entries.revision(stored), entries.revision({**stored, "enabled": False}))
        before = entries.revision(self.store.get("campaigns", self.slug))
        result = entries.save(self.body(), self.store, self.env)
        self.assertIs(result["entries"][0]["campaignEnabled"], False)
        self.assertIn("repeat-1", self.store.get("campaigns", self.slug)["scheduleEntries"])
        # The second write is gated as usual: the stale revision is refused and
        # the current one goes through.
        stale = self.body(operation="second", time="12:45")
        stale["changes"][0]["expectedRevision"] = before
        with self.assertRaisesRegex(writer.WriteRefused, "schedule changed"):
            entries.save(stale, self.store, self.env)
        entries.save(self.body(operation="second", time="12:45"), self.store, self.env)
        self.assertEqual(self.store.get("campaigns", self.slug)["scheduleEntries"]["repeat-1"]["cron"], "45 12 * * *")

    def target(self, count):
        """``count`` active groups posting this campaign, and nothing else."""
        model = self.store.docs["groups"][JID_A]
        groups = {jid: fields for jid, fields in self.store.docs["groups"].items()
                  if self.slug not in (config.decode_fields(fields).get("promos") or [])}
        for n in range(count):
            fields = config.decode_fields(model)
            fields.update(promos=[self.slug], weekly={}, paused_promos=[])
            groups["1203638%011d@g.us" % n] = config.encode_fields(fields)
        self.store.docs["groups"] = groups

    def reconcile_all(self):
        with patch.object(campaigns, "reconcile_one",
                          lambda slug, store: campaigns._reconcile_one(slug, store, self.gateway)):
            return campaigns.reconcile_all(self.store)

    def test_the_run_timeout_follows_the_groups_to_every_job(self):
        # genaie-marketing-software's case: groups added long after creation,
        # under a timeout that stayed at 7200 s. The reconciler now raises it,
        # and the primary job and every entry job are given the new one.
        entries.save(self.body(), self.store, self.env)
        self.target(103)
        with patch("sys.stderr"):
            self.assertEqual(self.reconcile_all(), 0)
        self.assertEqual(self.store.get("campaigns", self.slug)["timeoutSeconds"], 9300)
        jobs = [job for job in self.gateway.jobs if job["name"] in (JOB, "console-entry-%s-repeat-1" % self.slug)]
        self.assertEqual(len(jobs), 2)
        self.assertEqual({job["payload"]["timeoutSeconds"] for job in jobs}, {9300})
        # The sync wrote only the timeout: nothing else on the document moved.
        doc = self.store.get("campaigns", self.slug)
        self.assertEqual(doc["scheduleEntries"]["repeat-1"]["cron"], "15 12 * * *")
        # Groups leaving shorten it again, back to the two-hour floor.
        self.target(10)
        with patch("sys.stderr"):
            self.reconcile_all()
        self.assertEqual(self.store.get("campaigns", self.slug)["timeoutSeconds"], 7200)
        self.assertEqual({job["payload"]["timeoutSeconds"] for job in self.gateway.jobs}, {7200})

    def test_a_pass_not_asked_to_sync_leaves_the_timeouts_alone(self):
        # The API's loop asks for the sync on a wake and hourly; the passes in
        # between list no groups.
        self.target(103)
        listed = []
        listing = self.store.list
        self.store.list = lambda collection, where=None: listed.append(collection) or listing(collection, where)
        with patch.object(campaigns, "reconcile_one",
                          lambda slug, store: campaigns._reconcile_one(slug, store, self.gateway)):
            campaigns.reconcile_all(self.store, sync_timeouts=False)
        self.assertNotIn("groups", listed)
        self.assertEqual(self.store.get("campaigns", self.slug)["timeoutSeconds"], 7200)

    def test_a_timeout_already_in_step_is_not_rewritten(self):
        self.target(10)
        written = []
        request = self.store.request
        self.store.request = lambda suffix, body: written.append(body) or request(suffix, body)
        changed = campaigns.sync_run_timeouts(self.store)
        self.assertEqual(changed, [])
        self.assertFalse([body for body in written
                          if "timeoutSeconds" in json.dumps(body)])

    def test_a_sync_that_cannot_read_the_config_holds_up_nothing(self):
        # The stored timeouts stand (the engine still fits a run inside one by
        # tightening its gaps); the schedule reconciliation goes on regardless.
        self.target(103)
        with patch.object(campaigns, "sync_run_timeouts", side_effect=config.ConfigUnavailable("offline")), \
                patch("sys.stderr"):
            self.assertEqual(self.reconcile_all(), 0)
        self.assertEqual(self.store.get("campaigns", self.slug)["timeoutSeconds"], 7200)

    def test_the_campaign_reports_the_time_its_entries_fire(self):
        # A campaign's own schedule.time stops firing anything once it has
        # entries. Reporting it is how the release gate came to hold releases at
        # a time nothing ran.
        entries.save(self.body(), self.store, self.env)
        entries.save(self.body("primary", operation="move", time="16:25"), self.store, self.env)
        doc = self.store.get("campaigns", self.slug)
        self.assertEqual(doc["schedule"]["time"], "07:15", "the stale time the reader used to report")
        fields = schedule.read_fields(doc, DAY, self.slug)
        self.assertEqual((fields["hour"], fields["minute"]), (16, 25))
        self.assertEqual(fields["scheduleMinutes"], 16 * 60 + 25)
        # With the primary paused, the earliest live entry stands for it.
        entries.save(self.body("primary", operation="pause", time="16:25", paused=True), self.store, self.env)
        fields = schedule.read_fields(self.store.get("campaigns", self.slug), DAY, self.slug)
        self.assertEqual((fields["hour"], fields["minute"]), (12, 15))
        # A campaign without entries still reports its own time.
        plain = schedule.read_fields(campaign_doc("09:35"), DAY, "other")
        self.assertEqual((plain["hour"], plain["minute"]), (9, 35))

    def test_runner_checks_current_state_and_occurrence_day(self):
        entries.save(self.body(), self.store, self.env)
        execute = unittest.mock.Mock(return_value=0)
        read = lambda slug: self.store.get("campaigns", slug)
        now = dt.datetime(2026, 11, 10, 11, tzinfo=dt.timezone.utc)
        entries.run(self.slug, "repeat-1", now=now, read=read, execute=execute)
        self.assertEqual(execute.call_args.kwargs["env"]["GENAIE_SCHEDULE_ENTRY"], "repeat-1")
        self.assertEqual(execute.call_args.kwargs["env"]["GENAIE_SCHEDULE_DAY"], str(DAY))
        entries.save(self.body(operation="skip", skipped=True), self.store, self.env)
        entries.run(self.slug, "repeat-1", now=now, read=read, execute=execute)
        self.assertEqual(execute.call_count, 1)

    def test_real_broadcast_deduplicates_each_entry_separately(self):
        entries.save(self.body(), self.store, self.env)
        image = Path(self.temp.name) / "image.png"
        image.write_bytes(b"picture")
        target = "12000000000@g.us"
        doc = self.store.get("campaigns", self.slug)
        from roster_test_support import inventory
        inventory(self.temp.name, [target])
        source = {"mode": "firestore", "enabled": True, "source": "firestore", "membership": {"promos": {self.slug: doc}, "groups": {target: {"promos": [self.slug]}}},
                  "switches": {self.slug: True}, "doc": {"groups": [target]}, "storeSwitches": {self.slug: True}, "note": None}
        def send(entry_id):
            with patch.dict(os.environ, {"GENAIE_SCHEDULE_ENTRY": entry_id, "GENAIE_SCHEDULE_DAY": str(DAY)}):
                return promo_broadcast.broadcast(text="hello", image=str(image),
                    state_file=str(Path(self.temp.name) / "state.json"), promo_name=self.slug + "-promo", argv=[], run_day=DAY,
                    resolve_config=lambda *args, **kwargs: source, caps=None, start_jitter=0, send_delay=0,
                    account_status=lambda accounts: {account: True for account in accounts})
        with patch("campaign_deletion.live_campaign", return_value=doc), patch("promo_broadcast.send_ad", return_value=(True, "sent")) as send_ad:
            send("primary")
            send("primary")
            send("repeat-1")
            send("repeat-1")
        self.assertEqual(send_ad.call_count, 2)


if __name__ == "__main__":
    unittest.main()
