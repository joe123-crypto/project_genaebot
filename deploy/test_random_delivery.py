"""Deterministic queue, transition and eligibility tests; no live sends."""
import datetime as dt
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "workspace/lib"), str(ROOT / "deploy")]
import random_delivery as rd
import promo_fixture
import operator_config
import operator_writer
from test_console_campaigns import MemoryStore
DAY = dt.date(2026, 12, 24)
def at(hour, minute=0):
    return dt.datetime.combine(DAY, dt.time(hour, minute), ZoneInfo(rd.ZONE)).timestamp()
def task(n, campaign="alpha", platform="whatsapp", account="default", entry="primary"):
    destination = "%d@g.us" % n
    return dict(id=rd.identity(str(DAY), campaign, entry, platform, destination), day=str(DAY),
                campaign=campaign, entry=entry, platform=platform, destination=destination, account=account, targetDay=str(DAY))
class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.env = {"OPENCLAW_STATE_DIR": tmp.name, "GENAIE_WORKSPACE_ID": "wk-test1"}
        self.now = at(5)
        self.store = rd.Store(self.env, now=lambda: self.now, rng=random.Random(17))
        self.settings = dict(random_delivery_enabled=True, random_delivery_revision="a"*32)
        rd.publish(self.settings, self.env)
    def ready(self, tasks):
        self.store.sync(tasks, "a"*32); self.now = at(21, 59)
    def claim(self):
        return self.store.claim("a"*32, lambda task: task["account"])
    def status(self, item):
        with self.store.db() as db:
            return db.execute("SELECT status FROM tasks WHERE id=?", (item["id"],)).fetchone()[0]
    def balanced(self, tasks, offline=()):
        routes = {t["id"]: None if t["account"] in offline else t["account"] for t in tasks}
        self.store.sync(tasks, "a"*32, routing=routes, balance=True)
        with self.store.db() as db:
            db.execute("UPDATE opportunities SET due=?", (self.now,))
        self.routes = routes

    def process(self):
        item = self.store.claim("a"*32, lambda t: self.routes[t["id"]])
        self.assertTrue(self.store.authorize(item, item["account"]))
        self.store.finish(item, "confirmed")
        return item

    def test_balancing_simulated_workspaces(self):
        for count in (1, 3, 10, 50):
            for unequal in (False, True):
                with self.subTest(count=count, unequal=unequal):
                    self.env["GENAIE_WORKSPACE_ID"] = f"wk-{count}-{int(unequal)}"
                    rd.publish(self.settings, self.env)
                    self.store = rd.Store(self.env, now=lambda: self.now, rng=random.Random(17))
                    tasks = [task(i*10+j, platform=rd.CHANNELS[i % 3], account=str(i))
                             for i in range(count) for j in range(3 + (i % 4 if unequal else 0))]
                    self.balanced(tasks)
                    first = [self.process() for _ in range(count)]
                    self.assertEqual(len({item["account"] for item in first}), count)
                    sent = first + [self.process() for _ in range(len(tasks) - count)]
                    self.assertEqual({(t["id"], t["account"]) for t in tasks},
                                     {(t["id"], t["account"]) for t in sent})
                    self.assertIsNone(self.claim())
                    report = self.store.report(self.settings)
                    self.assertEqual(report["counts"], {"confirmed": len(tasks)})
                    self.assertEqual(sum(v["assigned"] for v in report["workload"].values()), len(tasks))

    def test_reconnect_fourth_turn_and_restart(self):
        tasks = [task(i, account="older" if i < 10 else "returning") for i in range(30)]
        self.balanced(tasks, offline={"returning"})
        self.assertFalse(self.store.report(self.settings)["workload"]["whatsapp:returning"]["available"])
        for _ in range(5):
            self.assertEqual(self.process()["account"], "older")
        self.balanced(tasks)
        for _ in range(2):
            self.assertEqual(self.process()["account"], "returning")
        self.store = rd.Store(self.env, now=lambda: self.now)
        self.assertEqual(self.process()["account"], "older")
        self.assertEqual(self.process()["account"], "returning")

    def test_processed_attempts_are_not_confirmations(self):
        tasks = [task(i, account="a" if i < 8 else "b") for i in range(12)]
        self.balanced(tasks)
        for item, status in zip(tasks, ("failed", "pendingApproval", "queued", "uncertain", "skipped")):
            self.store.reconcile(item, status)
        self.store.reconcile(tasks[8], "confirmed")
        report = self.store.report(self.settings)
        self.assertEqual(report["workload"]["whatsapp:a"], {"assigned": 7, "available": True})
        self.assertNotIn("confirmed", report["byAccount"]["whatsapp:a"])
        self.assertEqual(self.process()["account"], "b")
        self.now += 91
        self.assertIsNone(self.store.report(self.settings)["workload"]["whatsapp:a"]["available"])

    def test_balanced_claims_are_atomic_and_keep_existing_restrictions(self):
        from concurrent.futures import ThreadPoolExecutor
        tasks = [task(i, account=str(i % 3)) for i in range(12)]
        self.balanced(tasks, offline={"2"})
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = [x for x in pool.map(lambda _: self.store.claim("a"*32, lambda t: self.routes[t["id"]]), range(4)) if x]
        self.assertEqual({x["account"] for x in claims}, {"0", "1"})
        self.assertEqual(len({x["opportunity"] for x in claims}), 2)
        self.now = at(22)
        self.store.sync(tasks, "a"*32, balance=True)
        self.assertIsNone(self.claim())
        self.assertEqual(self.store.report(self.settings)["counts"], {"deferred": 12})

    def test_workload_tracks_changes_and_preserves_receipts(self):
        tasks = [task(1),task(2),task(3)]
        self.balanced(tasks)
        sent = self.process()
        remaining = [item for item in tasks if item["id"] != sent["id"]]
        changed = [dict(remaining[0], account="other"), task(4)]
        routes = {changed[0]["id"]: "other", changed[1]["id"]: "backup"}
        self.store.sync(changed, "a"*32, routing=routes, balance=False)
        report = self.store.report(self.settings)
        self.assertEqual(report["counts"], {"confirmed": 1, "pending": 2, "cancelled": 1})
        self.assertEqual(report["workload"], {"whatsapp:other": {"assigned": 1, "available": True},
                         "whatsapp:backup": {"assigned": 1, "available": True},
                         "whatsapp:default": {"assigned": 1, "available": False}})
        self.assertFalse(report["balance"]["active"])

    def test_balance_is_independent_audited_and_preserves_claims(self):
        config = MemoryStore()
        field = "random_delivery_balance_enabled"
        with patch("console_campaigns.Store", return_value=config):
            def save(value, rev="initial"):
                return operator_writer.write("settings", "defaults", {field: value}, "operator", self.env, expected_revision=rev)
            with self.assertRaises(operator_writer.WriteRefused):
                save(True)
            settings = rd.write_setting(True, "initial", "operator", self.env, store=config)["after"]
            epoch = rd.revision(settings)
            items = [task(1), task(2, account="b")]
            self.store.sync(items, epoch)
            self.now = at(21,59)
            item = self.store.claim(epoch, lambda t: t["account"])
            with self.store.db() as db:
                slots = list(db.execute("SELECT * FROM opportunities ORDER BY id"))
            after = save(True)["after"]
            self.assertEqual(len(config.commits[-1]), 2)
            self.assertEqual(rd.revision(after), epoch)
            with self.assertRaises(operator_writer.WriteRefused):
                save(False)
            self.store.sync(items, epoch, balance=True)
            with self.store.db() as db:
                self.assertEqual(slots, list(db.execute("SELECT * FROM opportunities ORDER BY id")))
            self.assertTrue(self.store.authorize(item, item["account"]))
            self.assertTrue(self.store.report(after)["balance"]["active"])
            off = rd.write_setting(False, epoch, "operator", self.env, store=config)["after"]
            self.assertTrue(off[field])
            rd.write_setting(True, rd.revision(off), "operator", self.env, store=config)
            self.assertFalse(save(False, rd.balance_revision(after))["after"][field])

    def test_read_does_not_create_state(self):
        store = rd.Store({"OPENCLAW_STATE_DIR": str(Path(self.env["OPENCLAW_STATE_DIR"]) / "absent")}, now=lambda: self.now)
        self.assertEqual(store.report(self.settings)["status"], "pending")
        self.assertFalse(store.path.parent.exists())
    def test_window_and_expiry(self):
        self.ready([task(1)]); self.now = at(4,59); self.assertIsNone(self.claim())
        self.now = at(22); self.assertIsNone(self.claim())
        self.store.sync([task(1)], "a"*32)
        self.assertEqual(self.status(task(1)), "deferred")
    def test_restart_preserves_random_opportunities(self):
        tasks = [task(i) for i in range(20)]; self.store.sync(tasks, "a"*32)
        with self.store.db() as db:
            before = [tuple(row) for row in db.execute("SELECT id,due FROM opportunities ORDER BY due")]
        rd.Store(self.env, now=lambda: self.now, rng=random.Random(999)).sync(tasks, "a"*32)
        with self.store.db() as db:
            self.assertEqual(before, [tuple(row) for row in db.execute("SELECT id,due FROM opportunities ORDER BY due")])
        self.assertTrue(all(at(5) <= due < at(22) for _, due in before))
        self.assertGreater(len({round(before[i+1][1]-before[i][1]) for i in range(19)}), 10)
    def test_mixing_prefers_all_alternative_dimensions(self):
        self.ready([task(i, "alpha" if i%2 else "beta", "whatsapp" if i%2 else "telegram", "a" if i%2 else "b") for i in range(6)])
        first = self.claim(); self.assertTrue(self.store.authorize(first, first["account"]))
        self.store.finish(first, "confirmed"); second = self.claim()
        for key in ("campaign", "platform", "account"): self.assertNotEqual(first[key], second[key])
    def test_one_inflight_per_account_and_independent_accounts(self):
        self.ready([task(1), task(2), task(3, account="other")])
        first, second = self.claim(), self.claim()
        self.assertNotEqual(first["account"], second["account"]); self.assertIsNone(self.claim())
    def test_same_destination_gap_across_campaigns_and_accounts(self):
        self.now = at(5); self.store.sync([task(1), task(1, campaign="beta", account="other")], "a"*32)
        with self.store.db() as db: db.execute("UPDATE opportunities SET due=?", (at(5),))
        first = self.claim(); self.store.authorize(first, first["account"]); self.store.finish(first, "confirmed")
        self.now += 1799; self.assertIsNone(self.claim())
        self.now += 1; self.assertIsNotNone(self.claim())
    def test_unknown_attempt_is_not_replayed_on_restart_or_mode_switch(self):
        self.ready([task(1)]); item = self.claim(); self.store.authorize(item, item["account"])
        self.store.finish(item, "pending"); self.assertEqual(self.status(item), "uncertain")
        self.store.sync([task(1)], "a"*32); self.assertIsNone(self.claim())
        rd.publish(dict(random_delivery_enabled=False, random_delivery_revision="b"*32), self.env)
        self.assertIsNone(rd.fixed_reserve(item["id"], lambda: self.fail("duplicate"), self.env))
    def test_claim_cannot_cross_disable_or_reenable(self):
        self.ready([task(1)]); item = self.claim()
        for mode, epoch in [(False,"b"*32),(True,"c"*32)]:
            rd.publish(dict(random_delivery_enabled=mode, random_delivery_revision=epoch), self.env)
            self.assertFalse(self.store.authorize(item, item["account"]))
    def test_live_additions_removals_preserve_completed(self):
        self.ready([task(1)]); item=self.claim(); self.store.authorize(item,item["account"]); self.store.finish(item,"confirmed")
        self.now=at(12); self.store.sync([task(1),task(2)],"a"*32)
        self.assertEqual(self.status(task(1)),"confirmed");self.assertEqual(self.status(task(2)),"pending")
        self.store.sync([task(1)],"a"*32);self.assertEqual(self.status(task(2)),"cancelled")
    def test_dead_owner_recovers_claim_not_attempt_and_releases_accounts(self):
        self.ready([task(1),task(2,account="other")]); a,b=self.claim(),self.claim();self.store.authorize(b,b["account"])
        with patch("delivery_receipts.owner_alive",return_value=False):self.store.recover()
        self.assertEqual(self.status(a),"pending");self.assertEqual(self.status(b),"uncertain")
        with self.store.db() as db:self.assertEqual(db.execute("SELECT count(*) FROM accounts WHERE task IS NOT NULL").fetchone()[0],0)
    def test_cutoff_and_routing_rechecked_at_submission(self):
        self.ready([task(1)]);item=self.claim();self.assertFalse(self.store.authorize(item,"different"))
        self.now=at(22);self.assertFalse(self.store.authorize(item,item["account"]))
    def test_identity_preserves_wa_entries_and_side_daily_limit(self):
        self.assertNotEqual(task(1)["id"],task(1,entry="second")["id"])
        self.assertEqual(task(1,platform="telegram")["id"],task(1,platform="telegram",entry="second",account="other")["id"])
    def test_builder_weekdays_pauses_unscheduled_and_channels(self):
        m=promo_fixture.membership();m["defaults"]["caps_enabled"]=False;c=promo_fixture.campaign("alpha","23:55",images=0)
        c["scheduleEntries"]={"primary":{"cron":"55 23 * * *","timezone":rd.ZONE},"second":{"cron":"0 1 * * *","timezone":rd.ZONE}}
        m["promos"]={"alpha":c,"unscheduled":promo_fixture.campaign("unscheduled",None)}
        m["groups"]=dict([promo_fixture.group(1,["alpha"],account="default"),promo_fixture.group(2,["alpha"],paused=["alpha"]),promo_fixture.group(3,["alpha"],weekly={"alpha":["Mon"]})])
        for platform in ("facebook","telegram"):m["groups"]["123@"+platform]={"status":"active","promos":["alpha"],"account":platform}
        with patch("facebook_lines.enabled",return_value=True),patch("telegram_lines.enabled",return_value=True):
            tasks=rd.tasks_for(dict(membership=m,storeSwitches={"alpha":True,"unscheduled":True}),DAY)
        self.assertEqual(sorted(t["platform"] for t in tasks),["facebook","telegram","whatsapp","whatsapp"])
    def test_cas_audit_and_failed_commit_do_not_change_ownership(self):
        config=MemoryStore();result=rd.write_setting(True,"initial","operator",self.env,store=config)
        self.assertEqual(len(config.commits[-1]),2);epoch=result["after"]["random_delivery_revision"]
        self.assertEqual(rd.ownership(self.env)["epoch"],epoch)
        with self.assertRaises(operator_writer.WriteRefused):rd.write_setting(False,"initial","operator",self.env,store=config)
        config.fail_commit=True
        with self.assertRaises(operator_config.ConfigUnavailable):rd.write_setting(False,epoch,"operator",self.env,store=config)
        self.assertIsNone(rd.ownership(self.env)["enabled"])
        self.assertFalse(rd.fixed_allowed(self.env))
    def test_report_and_workspace_isolation(self):
        self.ready([task(1),task(2,platform="telegram",account="tg")]);item=self.claim();self.store.authorize(item,item["account"]);self.store.finish(item,"confirmed")
        report=self.store.report(self.settings);self.assertEqual(report["counts"],dict(confirmed=1,pending=1))
        self.assertEqual(set(report["byPlatform"]),{"whatsapp","telegram"})
        self.assertNotEqual(rd.root(self.env),rd.root({**self.env,"GENAIE_WORKSPACE_ID":"other"}))

    def test_claims_reserve_distinct_dispatch_opportunities(self):
        self.ready([task(1),task(2,account="other")])
        a,b=self.claim(),self.claim()
        self.assertNotEqual(a["opportunity"],b["opportunity"])

    def test_receipt_reconciliation_cannot_release_an_inflight_account(self):
        self.ready([task(1),task(2)]);item=self.claim();self.store.authorize(item,item["account"])
        self.store.reconcile(item,"uncertain")
        self.assertIsNone(self.claim())

    def test_cooldown_starts_after_slow_provider_acknowledgement(self):
        self.store.sync([task(1),task(1,campaign="beta",account="other")],"a"*32)
        with self.store.db() as db:db.execute("UPDATE opportunities SET due=?",(at(5),))
        item=self.claim();self.store.authorize(item,item["account"]);self.now+=600;self.store.finish(item,"confirmed")
        self.now+=1799;self.assertIsNone(self.claim());self.now+=1;self.assertIsNotNone(self.claim())

    def test_old_fixed_runner_cannot_revive_after_mode_is_enabled_then_disabled(self):
        rd.publish(dict(random_delivery_enabled=False,random_delivery_revision="b"*32),self.env)
        self.assertIsNone(rd.fixed_reserve(task(1)["id"],lambda:self.fail("old runner revived"),self.env,expected_epoch="initial"))

    def test_cap_rotation_preserves_one_post_when_two_entries_compete(self):
        m=promo_fixture.membership();m["defaults"].update(bands={"normal":[1,1]},caps_enabled=True)
        c=promo_fixture.campaign("alpha","23:55",images=0)
        c["scheduleEntries"]={"primary":{"cron":"55 23 * * *","timezone":rd.ZONE},"second":{"cron":"0 1 * * *","timezone":rd.ZONE}}
        m["promos"]={"alpha":c};m["groups"]=dict([promo_fixture.group(1,["alpha"],account="default")])
        with patch.dict(os.environ,self.env):
            tasks=rd.tasks_for(dict(membership=m,storeSwitches={"alpha":True}),DAY)
        self.assertEqual(len(tasks),1)


    def test_reenable_replans_only_unused_opportunities_in_remaining_window(self):
        tasks=[task(i) for i in range(10)];self.store.sync(tasks,"a"*32)
        with self.store.db() as db:old={row[0] for row in db.execute("SELECT id FROM opportunities WHERE used=0")}
        self.now=at(12);self.store.sync(tasks,"b"*32)
        with self.store.db() as db:
            rows=list(db.execute("SELECT id,due FROM opportunities WHERE used=0"))
        self.assertFalse(old.intersection(row[0] for row in rows))
        self.assertTrue(all(self.now<=row[1]<at(22) for row in rows))

    def test_stale_completion_cannot_release_new_generation_claim(self):
        self.ready([task(1)]);old=self.claim();self.store.cancel_pending()
        rd.publish(dict(random_delivery_enabled=True,random_delivery_revision="c"*32),self.env)
        self.store.sync([task(1)],"c"*32)
        with self.store.db() as db:db.execute("UPDATE opportunities SET due=? WHERE used=0",(self.now,))
        new=self.store.claim("c"*32,lambda item:item["account"]);self.assertTrue(self.store.authorize(new,new["account"]))
        self.store.finish(old,"pending")
        self.assertEqual(self.status(new),"uncertain")
        with self.store.db() as db:self.assertEqual(db.execute("SELECT task FROM accounts WHERE task IS NOT NULL").fetchone()[0],new["id"])
        self.store.finish(new,"confirmed");self.assertEqual(self.status(new),"confirmed")

    def test_inflight_receipt_can_finish_after_a_mode_generation_change(self):
        self.ready([task(1)]);old=self.claim();self.store.authorize(old,old["account"])
        rd.publish(dict(random_delivery_enabled=True,random_delivery_revision="c"*32),self.env)
        self.store.sync([task(1)],"c"*32);self.store.finish(old,"confirmed")
        self.assertEqual(self.status(old),"confirmed")

    def test_outside_window_is_ready_rather_than_perpetually_pending(self):
        self.now=at(22);self.store.sync([task(1)],"a"*32)
        self.assertEqual(self.store.report(self.settings)["status"],"ready")


    def test_offline_targets_remain_pending_without_authorizing_dispatch(self):
        import random_delivery_runtime
        saved=promo_fixture.membership();saved["defaults"]["caps_enabled"]=False
        saved["promos"]={"alpha":promo_fixture.campaign("alpha","09:05",images=0)}
        saved["groups"]=dict([promo_fixture.group(1,["alpha"],account="default")])
        projected={**saved,"groups":{}}
        tasks=rd.tasks_for(dict(membership=projected,savedMembership=saved,storeSwitches={"alpha":True}),DAY)
        self.assertEqual(len(tasks),1)
        self.assertIsNone(random_delivery_runtime.account_for(tasks[0],projected,self.env))


    def test_stale_index_cannot_overwrite_a_just_saved_delivery_mode(self):
        import random_delivery_runtime
        from unittest.mock import Mock
        stale=dict(random_delivery_enabled=False,random_delivery_revision="initial")
        read=Mock(return_value=self.settings)
        live=random_delivery_runtime.synchronize_ownership(stale,self.env,True,read)
        self.assertTrue(live["random_delivery_enabled"]);read.assert_called_once()
        self.assertTrue(rd.ownership(self.env)["enabled"])

    def test_ownership_read_and_publish_are_serialized_with_a_setting_write(self):
        import random_delivery_runtime
        import threading
        reading=threading.Event();release=threading.Event();saved=threading.Event()
        def read():
            reading.set();self.assertTrue(release.wait(2));return self.settings
        worker=threading.Thread(target=lambda:random_delivery_runtime.synchronize_ownership(self.settings,self.env,False,read))
        worker.start();self.assertTrue(reading.wait(2))
        def write():
            with rd.ownership_lock(self.env):rd.publish(dict(random_delivery_enabled=False,random_delivery_revision="b"*32),self.env)
            saved.set()
        writer=threading.Thread(target=write);writer.start()
        self.assertFalse(saved.wait(0.02));release.set();worker.join(2);writer.join(2)
        self.assertTrue(saved.is_set());self.assertFalse(rd.ownership(self.env)["enabled"])


    def test_legacy_receipts_keep_the_campaign_native_date(self):
        import json
        import random_delivery_runtime
        import console_campaigns
        folder=Path(self.env["OPENCLAW_STATE_DIR"])/"legacy";folder.mkdir()
        item=task(1);item["targetDay"]=str(DAY+dt.timedelta(days=1))
        (folder/"state.json").write_text(json.dumps({"sent":{item["destination"]:item["targetDay"]}}))
        with patch.object(console_campaigns,"state_directory",return_value=folder):
            self.assertEqual(random_delivery_runtime.suppressed(item,{"schedule":{}},self.env),"uncertain")
            self.assertIsNone(random_delivery_runtime.suppressed(item,{"scheduleEntries":{}},self.env))


class AdapterTests(unittest.TestCase):
    def test_whatsapp_single_target_reuses_captions_receipts_and_pacing(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        import test_campaign_delivery as fixture
        import promo_broadcast as pb
        import group_roster
        import campaign_delivery
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as directory:
            env = {"OPENCLAW_STATE_DIR": directory}
            config = fixture.fixture(3)
            config["defaults"]["caps_enabled"] = False
            for group in config["groups"].values():
                group.update(postingAccounts=["default"],memberAccounts=["default"],canPost=True,postingAccount="default")
            target = next(iter(config["groups"]))
            clock = fixture.Clock(campaign_delivery.start_at(config["promos"]["alpha"],"primary",fixture.DAY))
            dispatch = Mock(task={"deadline":clock.now()+3600})
            dispatch.authorize.return_value = True
            source = dict(mode="firestore", source="firestore", enabled=True, membership=config, savedMembership=config,
                switches={"alpha":True,"beta":True},doc={"groups":list(config["groups"])},rosterEnv=env)
            arguments = dict(text="Hello",image=[],text_only=True,state_file=str(Path(directory)/"state.json"),
                promo_name="alpha-promo",run_day=fixture.DAY,caps=None,argv=[],only_target=target,dispatch=dispatch,
                account_status=lambda accounts:{a:True for a in accounts},resolve_config=lambda *args:source,
                delivery_store=campaign_delivery.Store(env,now=clock.now,sleep=clock.sleep),delivery_eligible=lambda *args:True,
                start_jitter=0,sleep=clock.sleep)
            with patch.dict(os.environ,env),patch.object(group_roster,"resolve",return_value=(config,{})), \
                 patch("random_whatsapp.send",return_value=(True,'{"messageId":"one"}')) as send, \
                 redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
                self.assertEqual(pb.broadcast(**arguments),0)
                self.assertEqual(pb.broadcast(**arguments),0)
            self.assertEqual(send.call_count,1)
            self.assertEqual(send.call_args.args[1],target)
            dispatch.observe.assert_any_call("confirmed")
            # Both ads read the same initial state and complete together. Their
            # independent receipts must merge instead of replacing one another.
            import concurrent.futures
            import json
            import threading
            targets = list(config["groups"])[:2]
            config["groups"][targets[1]].update(postingAccounts=["ads"], memberAccounts=["ads"], postingAccount="ads")
            barrier = threading.Barrier(2)
            concurrent_state = str(Path(directory) / "concurrent.json")
            def together(*args):
                barrier.wait(timeout=5)
                return True, '{"messageId":"concurrent"}'
            with patch.dict(os.environ,env),patch.object(group_roster,"resolve",return_value=(config,{})), \
                 patch("random_whatsapp.send",side_effect=together), redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()), \
                 concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                futures=[pool.submit(pb.broadcast,**{**arguments,"only_target":jid,"state_file":concurrent_state}) for jid in targets]
                for future in futures:self.assertEqual(future.result(timeout=10),0)
            self.assertEqual(set(json.loads(Path(concurrent_state).read_text())["sent"]),set(targets))

    def test_each_side_channel_accepts_one_target_and_propagates_deadline(self):
        import io
        import group_roster
        from unittest.mock import Mock
        for platform,target in [("facebook","111@facebook"),("telegram","-1001111@telegram")]:
            module=__import__("test_"+platform+"_groups")
            fixture=module.DeliveryTests("runTest");fixture.setUp()
            try:
                membership=module.membership()
                projected,_=group_roster.resolve(membership,fixture.env)
                deadline=fixture.clock.now()+3600
                dispatch=Mock(task={"deadline":deadline});dispatch.authorize.return_value=True
                engine=__import__(platform+"_delivery")
                engine.run(slug="sale",campaign=projected["promos"]["sale"],membership=projected,day=module.DAY,
                    image_paths=[],state_dir=fixture.state,env=fixture.env,driver=fixture.driver,now=fixture.clock.now,
                    sleep=fixture.clock.sleep,out=io.StringIO(),only_target=target,dispatch=dispatch)
                self.assertEqual(len(fixture.calls),1)
                self.assertEqual(fixture.calls[0]["expiresAt"],deadline*1000)
                dispatch.observe.assert_called_with("posted")
            finally:fixture.doCleanups()

if __name__=="__main__":unittest.main()
