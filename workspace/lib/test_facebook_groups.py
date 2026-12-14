"""Facebook lines and groups: storage, validation, roster, delivery and the run hook."""
import datetime as dt
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

import console_campaigns
import facebook_delivery
import facebook_lines
import group_roster
import promo_membership

DAY = dt.date(2026, 12, 9)  # a Wednesday


def session(user="4242"):
    return {"cookies": [{"name": "c_user", "value": user, "domain": ".facebook.com", "path": "/"},
                        {"name": "xs", "value": "secret", "domain": ".facebook.com", "path": "/"},
                        {"name": "other", "value": "x", "domain": ".example.com", "path": "/"}],
            "origins": [{"origin": "https://www.facebook.com", "localStorage": []},
                        {"origin": "https://example.com", "localStorage": []}]}


def membership(groups=None, promos=None):
    return {"version": 1,
            "defaults": {"accounts": {"default": {"number": "+263771000000"},
                                      "fb-shop": {"channel": "facebook", "name": "shop", "facebookUserId": "4242"}}},
            "promos": promos or {"sale": {"kind": "console", "name": "Sale", "captions": ["*Big* sale {ref_link}"],
                                          "images": [], "timeoutSeconds": 600}},
            "groups": groups if groups is not None else {
                "111@facebook": {"account": "fb-shop", "source": "facebook", "promos": ["sale"]},
                "222@facebook": {"account": "fb-shop", "source": "facebook", "promos": ["sale"], "weekly": {"sale": ["mon"]}},
                "1-2@g.us": {"account": "default", "promos": ["sale"]},
            }}


class Volume(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {"OPENCLAW_STATE_DIR": directory.name, "GENAIE_FACEBOOK_GROUPS": "1"}


class FacebookLinesTests(Volume):
    def test_ids(self):
        self.assertEqual(facebook_lines.line_id_for("Shop1"), "fb-shop1")
        with self.assertRaises(ValueError):
            facebook_lines.line_id_for("../x")
        self.assertEqual(facebook_lines.group_key("harare.cars"), "harare.cars@facebook")
        self.assertEqual(facebook_lines.group_id("123@facebook"), "123")
        for bad in ("../x", "a/b", ""):
            with self.assertRaises(ValueError):
                facebook_lines.group_key(bad)
        self.assertFalse(facebook_lines.is_group("1-2@g.us"))
        self.assertTrue(facebook_lines.is_group_key("harare.cars@facebook"))
        self.assertFalse(facebook_lines.is_group_key("../x@facebook"))

    def test_session_is_validated_filtered_and_private(self):
        with self.assertRaisesRegex(ValueError, "not signed in"):
            facebook_lines.save_session("fb-shop", {"cookies": [{"name": "xs", "value": "1", "domain": ".facebook.com"}]}, self.env)
        with self.assertRaises(ValueError):
            facebook_lines.save_session("fb-shop", {"cookies": []}, self.env)
        self.assertEqual(facebook_lines.save_session("fb-shop", session(), self.env), "4242")
        path = facebook_lines.session_path("fb-shop", self.env)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        saved = json.loads(path.read_text())
        self.assertEqual({c["name"] for c in saved["cookies"]}, {"c_user", "xs"})
        self.assertEqual([o["origin"] for o in saved["origins"]], ["https://www.facebook.com"])
        self.assertTrue(facebook_lines.signed_in("fb-shop", self.env))
        facebook_lines.write_status("fb-shop", self.env, signedIn=False)
        self.assertFalse(facebook_lines.signed_in("fb-shop", self.env))

    def test_inventory_expires_and_belongs_to_its_line(self):
        now = time.time()
        facebook_lines.write_inventory("fb-shop", [{"id": "111", "name": "Deals"}, {"id": "../bad", "name": "x"}],
                                       self.env, now=now)
        self.assertEqual(list(facebook_lines.read_inventory("fb-shop", self.env, now)), ["111@facebook"])
        later = now + facebook_lines.INVENTORY_MAX_AGE_SECONDS + 1
        self.assertEqual(facebook_lines.read_inventory("fb-shop", self.env, later), {})
        self.assertEqual(facebook_lines.read_inventory("fb-other", self.env, now), {})


class ValidationTests(unittest.TestCase):
    def test_mixed_channels_are_valid(self):
        self.assertEqual(promo_membership.validate(membership()), [])
        unassigned = membership(groups={"111@facebook": {"promos": ["sale"]}})
        self.assertEqual(promo_membership.validate(unassigned), [])

    def test_channel_pairing_is_enforced(self):
        wrong = membership(groups={"111@facebook": {"account": "default", "promos": ["sale"]},
                                   "1-2@g.us": {"account": "fb-shop", "promos": ["sale"]}})
        problems = " ".join(promo_membership.validate(wrong))
        self.assertIn("a Facebook group must name a Facebook line", problems)
        self.assertIn("a WhatsApp group cannot be on a Facebook line", problems)
        bad_line = membership(groups={})
        bad_line["defaults"]["accounts"]["shop"] = {"channel": "facebook"}
        self.assertIn("fb-<name>", " ".join(promo_membership.validate(bad_line)))
        bad_channel = membership(groups={})
        bad_channel["defaults"]["accounts"]["x"] = {"channel": "signal", "number": "+1"}
        self.assertIn("unknown channel", " ".join(promo_membership.validate(bad_channel)))

    def test_whatsapp_never_sees_facebook_groups(self):
        m = membership()
        self.assertEqual(promo_membership.targets_payload(m, "sale")["groups"], ["1-2@g.us"])
        self.assertEqual(promo_membership.groups_for_promo(m, "sale"), (["1-2@g.us"], {}))
        targets, weekly = promo_membership.facebook_targets(m, "sale")
        self.assertEqual(targets, {"fb-shop": ["111@facebook", "222@facebook"]})
        self.assertEqual(weekly, {"222@facebook": ["mon"]})
        self.assertNotIn("fb-shop", promo_membership.account_numbers(m))


class RosterTests(Volume):
    def test_facebook_groups_need_the_flag_a_session_and_an_inventory(self):
        m = membership()
        self.assertNotIn("111@facebook", group_roster.resolve(m, self.env)[0]["groups"])
        facebook_lines.save_session("fb-shop", session(), self.env)
        self.assertNotIn("111@facebook", group_roster.resolve(m, self.env)[0]["groups"])
        facebook_lines.write_inventory("fb-shop", [{"id": "111", "name": "Deals"}, {"id": "333", "name": "New"}], self.env)
        projected, roster = group_roster.resolve(m, self.env)
        entry = projected["groups"]["111@facebook"]
        self.assertEqual((entry["account"], entry["postingAccount"], entry["canPost"], entry["source"]),
                         ("fb-shop", "fb-shop", True, "facebook"))
        self.assertEqual(entry["promos"], ["sale"])
        self.assertEqual(projected["groups"]["333@facebook"]["name"], "New")
        self.assertEqual(roster["lines"]["fb-shop"], "posting")
        off = dict(self.env, GENAIE_FACEBOOK_GROUPS="0")
        self.assertNotIn("111@facebook", group_roster.resolve(m, off)[0]["groups"])

    def test_a_saved_group_without_a_line_posts_from_the_line_that_joined_it(self):
        facebook_lines.save_session("fb-shop", session(), self.env)
        facebook_lines.write_inventory("fb-shop", [{"id": "111", "name": "Deals"}], self.env)
        projected, _ = group_roster.resolve(membership(groups={"111@facebook": {"promos": ["sale"]}}), self.env)
        self.assertEqual(promo_membership.facebook_targets(projected, "sale")[0], {"fb-shop": ["111@facebook"]})

    def test_signed_out_line_keeps_its_groups_but_cannot_post(self):
        facebook_lines.save_session("fb-shop", session(), self.env)
        facebook_lines.write_inventory("fb-shop", [{"id": "111", "name": "Deals"}], self.env)
        facebook_lines.write_status("fb-shop", self.env, signedIn=False)
        projected, roster = group_roster.resolve(membership(), self.env)
        self.assertFalse(projected["groups"]["111@facebook"]["canPost"])
        self.assertEqual(roster["lines"]["fb-shop"], "paused")
        self.assertEqual(promo_membership.facebook_targets(projected, "sale")[0], {})


class GroupWriteTests(Volume):
    """The console's group write (one change or a batch) takes Facebook groups."""

    def test_a_facebook_group_in_a_line_inventory_can_be_saved(self):
        import operator_config
        import operator_writer
        from test_console_campaigns import MemoryStore
        store = MemoryStore()
        store.docs["lines"]["fb-shop"] = operator_config.encode_fields(
            {"channel": "facebook", "name": "shop", "facebookUserId": "4242", "rank": 990})
        facebook_lines.save_session("fb-shop", session(), self.env)
        facebook_lines.write_inventory("fb-shop", [{"id": "111", "name": "Deals"}], self.env)
        change = {"id": "111@facebook", "fields": {"promos": ["cv"], "account": "fb-shop", "source": "facebook"}}
        operator_writer.write_group_batch([change], "Operator", self.env, store=store)
        self.assertEqual(store.get("groups", "111@facebook")["promos"], ["cv"])
        with self.assertRaises(operator_writer.WriteRefused):  # not in any line's inventory
            operator_writer.write_group_batch([{"id": "999@facebook", "fields": {"promos": ["cv"]}}], "Operator", self.env, store=store)
        with self.assertRaises(operator_writer.WriteRefused):  # not a group key at all
            operator_writer.write_group_batch([{"id": "111@facebook.com", "fields": {"promos": ["cv"]}}], "Operator", self.env, store=store)


class FakeClock:
    def __init__(self):
        self.t = 1_000_000.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


class DeliveryTests(Volume):
    def setUp(self):
        super().setUp()
        facebook_lines.save_session("fb-shop", session(), self.env)
        facebook_lines.write_inventory("fb-shop", [{"id": "111", "name": "Deals"}, {"id": "222", "name": "Weekly"},
                                                   {"id": "444", "name": "Third"}], self.env)
        self.state = self.root / "campaign"
        self.state.mkdir()
        self.calls = []
        self.answers = {}
        self.clock = FakeClock()

    def driver(self, request, env):
        self.calls.append(request)
        return self.answers.get(request["groupId"], {"ok": True, "result": {"status": "posted"}})

    def deliver(self, m=None, argv=None, env=None):
        m = m or membership(groups={
            "111@facebook": {"account": "fb-shop", "promos": ["sale"], "name": "Deals"},
            "222@facebook": {"account": "fb-shop", "promos": ["sale"], "weekly": {"sale": ["mon"]}},
            "444@facebook": {"account": "fb-shop", "promos": ["sale"]},
            "1-2@g.us": {"account": "default", "promos": ["sale"]}})
        projected, _ = group_roster.resolve(m, env or self.env)
        out = io.StringIO()
        code = facebook_delivery.run(slug="sale", campaign=projected["promos"]["sale"], membership=projected, day=DAY,
                                     image_paths=[], state_dir=self.state, argv=argv, env=env or self.env,
                                     driver=self.driver, now=self.clock.now, sleep=self.clock.sleep, out=out)
        return code, out.getvalue()

    def test_posts_today_groups_slowly_once(self):
        code, out = self.deliver()
        self.assertEqual(code, 0)
        self.assertEqual([c["groupId"] for c in self.calls], ["111", "444"])  # 222 is Mondays only
        self.assertTrue(self.calls[0]["text"].startswith("Big sale"))  # *bold* removed
        gap = sum(self.clock.slept)
        self.assertGreaterEqual(gap, facebook_delivery.DEFAULT_GAP[0])
        self.assertIn("posted Deals", out)
        self.calls.clear()
        self.assertEqual(self.deliver()[0], 0)
        self.assertEqual(self.calls, [])  # already posted today: never twice

    def test_daily_limit_per_line(self):
        env = dict(self.env, FACEBOOK_DAILY_POSTS_PER_LINE="1")
        code, out = self.deliver(env=env)
        self.assertEqual([c["groupId"] for c in self.calls], ["111"])
        self.assertIn("reached its 1 posts today", out)

    def test_barrier_precedes_transport_and_does_not_replay_after_interruption(self):
        m = membership(groups={"111@facebook": {"account": "fb-shop", "promos": ["sale"]}})
        def interrupted(request, env):
            row = json.loads((self.state / facebook_delivery.STATE_FILE).read_text())
            self.assertEqual(row["deliveries"]["111@facebook"]["outcome"], "uncertain")
            self.calls.append(request)
            raise RuntimeError("transport disappeared after submission")
        self.driver = interrupted
        self.assertEqual(self.deliver(m)[0], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.deliver(m)[0], 0)
        self.assertEqual(len(self.calls), 1)

    def test_session_error_signs_the_line_out_and_stops(self):
        self.answers["111"] = {"ok": False, "kind": "session", "error": "log in"}
        code, out = self.deliver()
        self.assertEqual(code, 1)
        self.assertEqual([c["groupId"] for c in self.calls], ["111"])
        self.assertFalse(facebook_lines.signed_in("fb-shop", self.env))
        log = [json.loads(line) for line in (self.state / facebook_delivery.LOG_FILE).read_text().splitlines()]
        self.assertEqual(log[0]["outcome"], "session")

    def test_page_error_skips_one_group_and_uncertain_is_never_repeated(self):
        self.answers["111"] = {"ok": False, "kind": "uncertain", "error": "no confirmation"}
        self.answers["444"] = {"ok": False, "kind": "page", "error": "no post box"}
        code, _ = self.deliver()
        self.assertEqual(code, 1)
        self.assertEqual([c["groupId"] for c in self.calls], ["111", "444"])
        self.calls.clear()
        self.deliver()
        self.assertEqual([c["groupId"] for c in self.calls], ["444"])  # 111 may exist: not again

    def test_dry_run_and_flag_off_post_nothing(self):
        code, out = self.deliver(argv=["--dry-run"])
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn("[facebook] sale: 2 group(s) on fb-shop", out)
        self.assertIn("Big sale", out)
        self.assertIsNone(self.deliver(env=dict(self.env, GENAIE_FACEBOOK_GROUPS="0"))[0])

    def test_markup_and_timeout(self):
        strip = facebook_delivery.strip_whatsapp_markup
        self.assertEqual(strip("*Sale* _now_ ~old~ price"), "Sale now old price")
        self.assertEqual(strip("5 * 3 = 15, file_name_v2"), "5 * 3 = 15, file_name_v2")
        m = membership()
        expected = 2 * (facebook_delivery.DEFAULT_GAP[1] + facebook_delivery.POST_SECONDS)
        self.assertEqual(facebook_delivery.timeout_seconds(m, "sale", self.env), expected)
        self.assertEqual(facebook_delivery.timeout_seconds(m, "sale", {}), 0)


class RunHookTests(unittest.TestCase):
    def call(self, whatsapp_code, facebook, dry=False):
        order = []

        def whatsapp():
            order.append("whatsapp")
            return whatsapp_code

        def post(**kwargs):
            order.append("facebook")
            return facebook(**kwargs) if callable(facebook) else facebook
        code = console_campaigns.with_facebook(whatsapp, "sale", {}, {}, DAY, [], "/tmp", [], dry, post)
        return code, order

    def test_status_is_the_worse_of_the_two(self):
        self.assertEqual(self.call(0, None)[0], 0)
        self.assertEqual(self.call(0, 0)[0], 0)
        self.assertEqual(self.call(0, 1)[0], 1)
        self.assertEqual(self.call(2, 1)[0], 2)

    def test_a_facebook_crash_never_costs_whatsapp(self):
        def boom(**kwargs):
            raise RuntimeError("browser gone")
        with patch("sys.stderr", io.StringIO()):
            code, order = self.call(0, boom)
        self.assertEqual(code, 1)
        self.assertIn("whatsapp", order)

    def test_dry_run_prints_whatsapp_first(self):
        self.assertEqual(self.call(0, 0, dry=True)[1], ["whatsapp", "facebook"])


if __name__ == "__main__":
    unittest.main()
