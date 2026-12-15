"""Telegram lines and chats: storage, validation, roster, delivery and the run hook."""
import datetime as dt
import io
import json
import time
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import console_campaigns
import group_discovery
import group_roster
import promo_membership
import telegram_delivery
import telegram_lines

DAY = dt.date(2026, 12, 9)  # a Wednesday
SESSION = "1AgAOMTQ5LjE1NC4xNjcuNTA" + "x" * 300


def chat(marked, name, kind="supergroup", media=True):
    peer = ({"type": "channel", "id": marked[4:], "accessHash": "-5512"} if marked.startswith("-100")
            else {"type": "chat", "id": marked[1:]})
    return {"id": marked, "name": name, "kind": kind, "peer": peer, "canSendMedia": media, "slowMode": False}


def membership(groups=None, promos=None):
    return {"version": 1,
            "defaults": {"accounts": {"default": {"number": "+263771000000"},
                                      "fb-shop": {"channel": "facebook", "name": "shop", "facebookUserId": "4242"},
                                      "tg-shop": {"channel": "telegram", "name": "shop", "telegramUserId": "777",
                                                  "phone": "+263771111111"}}},
            "promos": promos or {"sale": {"kind": "console", "name": "Sale", "captions": ["*Big* sale {ref_link}"],
                                          "images": [], "timeoutSeconds": 600}},
            "groups": groups if groups is not None else {
                "-1001111@telegram": {"account": "tg-shop", "source": "telegram", "promos": ["sale"]},
                "-2222@telegram": {"account": "tg-shop", "source": "telegram", "promos": ["sale"], "weekly": {"sale": ["mon"]}},
                "111@facebook": {"account": "fb-shop", "source": "facebook", "promos": ["sale"]},
                "1-2@g.us": {"account": "default", "promos": ["sale"]},
            }}


class Volume(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {"OPENCLAW_STATE_DIR": directory.name, "GENAIE_TELEGRAM_GROUPS": "1"}


class TelegramLinesTests(Volume):
    def test_ids(self):
        self.assertEqual(telegram_lines.line_id_for("Shop1"), "tg-shop1")
        with self.assertRaises(ValueError):
            telegram_lines.line_id_for("../x")
        self.assertEqual(telegram_lines.group_key("-1001234567890"), "-1001234567890@telegram")
        self.assertEqual(telegram_lines.group_id("-42@telegram"), "-42")
        for bad in ("42", "../x", "", "-1a"):
            with self.assertRaises(ValueError):
                telegram_lines.group_key(bad)
        self.assertFalse(telegram_lines.is_group_key("-1@telegram.org"))
        self.assertEqual(telegram_lines.normalise_phone("+263 77 123-4567"), "+263771234567")
        self.assertEqual(telegram_lines.normalise_phone("00263771234567"), "+263771234567")
        with self.assertRaises(ValueError):
            telegram_lines.normalise_phone("0771234567")

    def test_session_is_private_and_round_trips(self):
        telegram_lines.save_session("tg-shop", SESSION, 777, self.env)
        path = telegram_lines.session_path("tg-shop", self.env)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)
        self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SESSION)
        self.assertTrue(telegram_lines.signed_in("tg-shop", self.env))
        self.assertEqual(telegram_lines.read_status("tg-shop", self.env)["userId"], "777")
        with self.assertRaises(ValueError):
            telegram_lines.save_session("tg-shop", "", 777, self.env)
        telegram_lines.update_session("tg-shop", SESSION + "y", self.env)
        self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SESSION + "y")
        lock = path.parent / "post.lock"
        lock.touch()
        ledger = path.parent / "ledger.json"
        ledger.write_text('{"posts": 1}')
        telegram_lines.remove("tg-shop", self.env)
        self.assertIsNone(telegram_lines.read_session("tg-shop", self.env))
        self.assertTrue(lock.exists())
        self.assertEqual(ledger.read_text(), '{"posts": 1}')

    def test_pending_sign_in_expires(self):
        telegram_lines.save_pending("tg-shop", self.env, now=1000, phone="+263771111111", phoneCodeHash="h", session=SESSION)
        self.assertEqual(telegram_lines.read_pending("tg-shop", self.env, now=1000 + 60)["phoneCodeHash"], "h")
        self.assertIsNone(telegram_lines.read_pending("tg-shop", self.env, now=1000 + telegram_lines.PENDING_MAX_AGE_SECONDS + 1))
        telegram_lines.clear_pending("tg-shop", self.env)
        self.assertIsNone(telegram_lines.read_pending("tg-shop", self.env, now=1001))

    def test_inventory_keeps_what_a_post_needs_and_expires(self):
        stored = telegram_lines.write_inventory("tg-shop", [
            chat("-1001111", "Deals"), dict(chat("-2222", "Basic", kind="group"), username="harare_deals"),
            {"id": "-1003333", "name": "No peer"}, {"id": "5", "name": "Not a chat id", "peer": {"type": "chat", "id": "5"}},
        ], self.env, now=1_000_000)
        self.assertEqual(set(stored), {"-1001111@telegram", "-2222@telegram"})
        self.assertEqual(stored["-1001111@telegram"]["peer"], {"type": "channel", "id": "1111", "accessHash": "-5512"})
        self.assertEqual(stored["-2222@telegram"]["url"], "https://t.me/harare_deals")
        self.assertEqual(set(telegram_lines.read_inventory("tg-shop", self.env, now=1_000_100)), set(stored))
        self.assertEqual(telegram_lines.read_inventory("tg-shop", self.env,
                                                       now=1_000_000 + telegram_lines.INVENTORY_MAX_AGE_SECONDS + 1), {})
        self.assertEqual(telegram_lines.read_inventory("tg-other", self.env, now=1_000_100), {})

    def test_inventory_preserves_preview_permissions_and_defaults_old_entries(self):
        telegram_lines.write_inventory("tg-shop", [
            dict(chat("-1001586155328", "e-commerce Algerien"), canAddWebPagePreviews=False),
            chat("-1001111", "Legacy"),
        ], self.env)
        stored = telegram_lines.read_inventory("tg-shop", self.env)
        self.assertFalse(stored["-1001586155328@telegram"]["canAddWebPagePreviews"])
        self.assertTrue(stored["-1001111@telegram"]["canAddWebPagePreviews"])


class ValidationTests(unittest.TestCase):
    def test_three_channels_are_valid_together(self):
        self.assertEqual(promo_membership.validate(membership()), [])

    def test_channel_pairing_is_enforced(self):
        wrong = membership(groups={"-1001111@telegram": {"account": "default", "promos": ["sale"]},
                                   "1-2@g.us": {"account": "tg-shop", "promos": ["sale"]},
                                   "111@facebook": {"account": "tg-shop", "promos": ["sale"]}})
        problems = " ".join(promo_membership.validate(wrong))
        self.assertIn("a Telegram chat must name a Telegram line", problems)
        self.assertIn("a WhatsApp group cannot be on a Telegram line", problems)
        self.assertIn("a Facebook group must name a Facebook line", problems)
        bad_line = membership(groups={})
        bad_line["defaults"]["accounts"]["shop"] = {"channel": "telegram"}
        self.assertIn("tg-<name>", " ".join(promo_membership.validate(bad_line)))
        numbered = membership(groups={})
        numbered["defaults"]["accounts"]["tg-x"] = {"channel": "telegram", "number": "+263770000000"}
        self.assertIn("no WhatsApp number", " ".join(promo_membership.validate(numbered)))

    def test_a_telegram_line_is_never_a_whatsapp_number(self):
        self.assertEqual(promo_membership.account_numbers(membership()), {"default": "+263771000000"})

    def test_whatsapp_and_facebook_never_see_telegram_chats(self):
        m = membership()
        self.assertEqual(promo_membership.targets_payload(m, "sale")["groups"], ["1-2@g.us"])
        self.assertEqual(promo_membership.facebook_targets(m, "sale")[0], {"fb-shop": ["111@facebook"]})
        targets, weekly = promo_membership.channel_targets(m, "sale", promo_membership.TELEGRAM)
        self.assertEqual(targets, {"tg-shop": ["-1001111@telegram", "-2222@telegram"]})
        self.assertEqual(weekly, {"-2222@telegram": ["mon"]})
        self.assertEqual(promo_membership.channel_of_group("-1@telegram"), "telegram")


class RosterTests(Volume):
    def test_preview_restricted_unsaved_group_is_in_the_roster(self):
        telegram_lines.save_session("tg-shop", SESSION, 777, self.env)
        telegram_lines.write_inventory("tg-shop", [dict(
            chat("-1001586155328", "التجارة الالكترونية | e-commerce Algerien"),
            canAddWebPagePreviews=False)], self.env)
        projected, _ = group_roster.resolve(membership(groups={}), self.env)
        entry = projected["groups"]["-1001586155328@telegram"]
        self.assertTrue(entry["canPost"])
        self.assertEqual(entry["name"], "التجارة الالكترونية | e-commerce Algerien")

    def test_telegram_chats_need_the_flag_a_session_and_an_inventory(self):
        m = membership()
        self.assertNotIn("-1001111@telegram", group_roster.resolve(m, self.env)[0]["groups"])
        telegram_lines.save_session("tg-shop", SESSION, 777, self.env)
        self.assertNotIn("-1001111@telegram", group_roster.resolve(m, self.env)[0]["groups"])
        telegram_lines.write_inventory("tg-shop", [chat("-1001111", "Deals"), chat("-1009999", "New")], self.env)
        projected, roster = group_roster.resolve(m, self.env)
        entry = projected["groups"]["-1001111@telegram"]
        self.assertEqual((entry["account"], entry["postingAccount"], entry["canPost"], entry["source"]),
                         ("tg-shop", "tg-shop", True, "telegram"))
        self.assertEqual(projected["groups"]["-1009999@telegram"]["source"], "telegram")
        self.assertEqual(roster["lines"]["tg-shop"], "posting")
        off = dict(self.env, GENAIE_TELEGRAM_GROUPS="0")
        self.assertNotIn("-1001111@telegram", group_roster.resolve(m, off)[0]["groups"])

    def test_signed_out_line_keeps_its_chats_but_cannot_post(self):
        telegram_lines.save_session("tg-shop", SESSION, 777, self.env)
        telegram_lines.write_inventory("tg-shop", [chat("-1001111", "Deals")], self.env)
        telegram_lines.write_status("tg-shop", self.env, signedIn=False)
        projected, roster = group_roster.resolve(membership(), self.env)
        self.assertFalse(projected["groups"]["-1001111@telegram"]["canPost"])
        self.assertEqual(roster["lines"]["tg-shop"], "paused")
        self.assertEqual(promo_membership.channel_targets(projected, "sale", promo_membership.TELEGRAM)[0], {})

    def test_a_telegram_line_is_not_a_whatsapp_discovery_account(self):
        accounts = group_discovery.read(membership(groups={}), self.env)["groupDiscovery"]["accounts"]
        self.assertEqual([a["accountId"] for a in accounts], ["default"])  # no tg-shop, no fb-shop


class GroupWriteTests(Volume):
    def test_a_telegram_chat_in_a_line_inventory_can_be_saved(self):
        import operator_config
        import operator_writer
        from test_console_campaigns import MemoryStore
        store = MemoryStore()
        store.docs["lines"]["tg-shop"] = operator_config.encode_fields(
            {"channel": "telegram", "name": "shop", "telegramUserId": "777", "phone": "+263771111111", "rank": 990})
        telegram_lines.save_session("tg-shop", SESSION, 777, self.env)
        telegram_lines.write_inventory("tg-shop", [chat("-1001111", "Deals")], self.env)
        change = {"id": "-1001111@telegram", "fields": {"promos": ["cv"], "account": "tg-shop", "source": "telegram"}}
        operator_writer.write_group_batch([change], "Operator", self.env, store=store)
        self.assertEqual(store.get("groups", "-1001111@telegram")["promos"], ["cv"])
        with self.assertRaises(operator_writer.WriteRefused):  # not in any line's inventory
            operator_writer.write_group_batch([{"id": "-1009@telegram", "fields": {"promos": ["cv"]}}], "Operator", self.env, store=store)
        with self.assertRaises(operator_writer.WriteRefused):  # not a chat key
            operator_writer.write_group_batch([{"id": "1001111@telegram", "fields": {"promos": ["cv"]}}], "Operator", self.env, store=store)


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
        telegram_lines.save_session("tg-shop", SESSION, 777, self.env)
        telegram_lines.write_inventory("tg-shop", [chat("-1001111", "Deals"), chat("-2222", "Weekly", kind="group"),
                                                   chat("-1004444", "Text only", media=False)], self.env)
        self.state = self.root / "campaign"
        self.state.mkdir()
        self.calls = []
        self.answers = {}
        self.refreshes = []
        self.groups_answer = {"ok": True, "result": {"groups": [
            chat("-1001111", "Deals"), chat("-2222", "Weekly", kind="group"), chat("-1004444", "Text only", media=False)]}}
        self.clock = FakeClock()

    def driver(self, request, env):
        if request["op"] == "groups":
            self.refreshes.append(request)
            return self.groups_answer
        self.calls.append(request)
        return self.answers.get(request["peer"]["id"], {"ok": True, "result": {"status": "posted", "messageIds": [9]}})

    def deliver(self, m=None, argv=None, env=None):
        m = m or membership(groups={
            "-1001111@telegram": {"account": "tg-shop", "promos": ["sale"], "name": "Deals"},
            "-2222@telegram": {"account": "tg-shop", "promos": ["sale"], "weekly": {"sale": ["mon"]}},
            "-1004444@telegram": {"account": "tg-shop", "promos": ["sale"]},
            "1-2@g.us": {"account": "default", "promos": ["sale"]}})
        projected, _ = group_roster.resolve(m, env or self.env)
        out = io.StringIO()
        code = telegram_delivery.run(slug="sale", campaign=projected["promos"]["sale"], membership=projected, day=DAY,
                                     image_paths=[], state_dir=self.state, argv=argv, env=env or self.env,
                                     driver=self.driver, now=self.clock.now, sleep=self.clock.sleep, out=out)
        return code, out.getvalue()

    def test_posts_today_chats_slowly_once_with_their_peer(self):
        code, out = self.deliver()
        self.assertEqual(code, 0)
        self.assertEqual([c["peer"]["id"] for c in self.calls], ["1111", "4444"])  # -2222 is Mondays only
        self.assertEqual(self.calls[0]["session"], SESSION)
        self.assertEqual(self.calls[0]["peer"]["accessHash"], "-5512")
        self.assertTrue(self.calls[0]["text"].startswith("*Big* sale"))  # markup goes to the driver as is
        self.assertEqual([c["canSendMedia"] for c in self.calls], [True, False])
        self.assertEqual([c["canAddWebPagePreviews"] for c in self.calls], [True, True])
        self.assertGreaterEqual(sum(self.clock.slept), telegram_delivery.DEFAULT_GAP[0])
        self.assertIn("posted Deals", out)
        self.calls.clear()
        self.assertEqual(self.deliver()[0], 0)
        self.assertEqual(self.calls, [])  # already posted today: never twice

    def test_daily_limit_per_line(self):
        code, out = self.deliver(env=dict(self.env, TELEGRAM_DAILY_POSTS_PER_LINE="1"))
        self.assertEqual([c["peer"]["id"] for c in self.calls], ["1111"])
        self.assertIn("reached its 1 posts today", out)

    def test_barrier_is_durable_before_transport_and_survives_an_interrupted_send(self):
        m = membership(groups={"-1001111@telegram": {"account": "tg-shop", "promos": ["sale"]}})
        def interrupted(request, env):
            row = json.loads((self.state / telegram_delivery.STATE_FILE).read_text())
            self.assertEqual(row["deliveries"]["-1001111@telegram"]["outcome"], "uncertain")
            self.calls.append(request)
            raise RuntimeError("transport disappeared after submission")
        self.driver = interrupted
        self.assertEqual(self.deliver(m)[0], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.deliver(m)[0], 0)
        self.assertEqual(len(self.calls), 1)

    def test_session_error_signs_the_line_out_and_stops(self):
        self.answers["1111"] = {"ok": False, "kind": "session", "error": "AUTH_KEY_UNREGISTERED"}
        code, _ = self.deliver()
        self.assertEqual(code, 1)
        self.assertEqual([c["peer"]["id"] for c in self.calls], ["1111"])
        self.assertFalse(telegram_lines.signed_in("tg-shop", self.env))
        log = [json.loads(line) for line in (self.state / telegram_delivery.LOG_FILE).read_text().splitlines()]
        self.assertEqual(log[0]["outcome"], "session")

    def test_blocked_stops_the_line_for_the_run(self):
        self.answers["1111"] = {"ok": False, "kind": "blocked", "error": "PEER_FLOOD"}
        code, _ = self.deliver()
        self.assertEqual((code, [c["peer"]["id"] for c in self.calls]), (1, ["1111"]))
        self.assertTrue(telegram_lines.signed_in("tg-shop", self.env))

    def test_chat_refusal_skips_one_chat_and_uncertain_is_never_repeated(self):
        self.answers["1111"] = {"ok": False, "kind": "uncertain", "error": "connection lost"}
        self.answers["4444"] = {"ok": False, "kind": "chat", "error": "CHAT_WRITE_FORBIDDEN"}
        code, _ = self.deliver()
        self.assertEqual(code, 1)
        self.assertEqual([c["peer"]["id"] for c in self.calls], ["1111", "4444"])
        self.calls.clear()
        self.deliver()
        self.assertEqual([c["peer"]["id"] for c in self.calls], ["4444"])  # 1111 may exist: not again

    def test_a_saved_chat_missing_from_the_inventory_is_reported_not_sent(self):
        telegram_lines.write_inventory("tg-shop", [chat("-1001111", "Deals")], self.env)
        m = membership(groups={"-1001111@telegram": {"account": "tg-shop", "promos": ["sale"]}})
        projected, _ = group_roster.resolve(m, self.env)
        projected["groups"]["-1005555@telegram"] = {"account": "tg-shop", "postingAccount": "tg-shop", "promos": ["sale"]}
        out = io.StringIO()
        code = telegram_delivery.run(slug="sale", campaign=projected["promos"]["sale"], membership=projected, day=DAY,
                                     image_paths=[], state_dir=self.state, env=self.env, driver=self.driver,
                                     now=self.clock.now, sleep=self.clock.sleep, out=out)
        self.assertEqual(code, 1)
        self.assertEqual([c["peer"]["id"] for c in self.calls], ["1111"])
        self.assertIn("not in tg-shop's chat list", out.getvalue())

    def test_an_old_chat_list_is_read_again_before_posting(self):
        self.clock.t = time.time() + 4 * 24 * 3600  # four days after the list was read
        self.groups_answer["result"]["session"] = SESSION + "y"
        code, out = self.deliver()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.refreshes), 1)
        self.assertEqual([c["peer"]["id"] for c in self.calls], ["1111", "4444"])
        self.assertIn("read tg-shop's chats again (3", out)
        self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SESSION + "y")
        self.assertLess(telegram_lines.inventory_age("tg-shop", self.env, self.clock.t), 3600)

    def test_a_list_past_presence_age_still_posts_when_refresh_fails(self):
        self.clock.t = time.time() + 20 * 24 * 3600
        self.groups_answer = {"ok": False, "kind": "blocked", "error": "FLOOD_WAIT 900"}
        code, out = self.deliver()
        self.assertEqual(code, 0)
        self.assertEqual([c["peer"]["id"] for c in self.calls], ["1111", "4444"])
        self.assertIn("using the saved list", out)

    def test_a_signed_out_refresh_stops_the_line(self):
        self.clock.t = time.time() + 4 * 24 * 3600
        self.groups_answer = {"ok": False, "kind": "session", "error": "AUTH_KEY_UNREGISTERED"}
        code, _ = self.deliver()
        self.assertEqual((code, self.calls), (1, []))
        self.assertFalse(telegram_lines.signed_in("tg-shop", self.env))

    def test_slow_mode_reaches_the_driver(self):
        telegram_lines.write_inventory("tg-shop", [dict(chat("-1001111", "Deals"), slowMode=True)], self.env)
        m = membership(groups={"-1001111@telegram": {"account": "tg-shop", "promos": ["sale"]}})
        self.deliver(m)
        self.assertEqual([c["slowMode"] for c in self.calls], [True])

    def test_preview_permission_reaches_the_driver_without_changing_the_caption(self):
        telegram_lines.write_inventory("tg-shop", [dict(
            chat("-1001111", "Deals"), canAddWebPagePreviews=False)], self.env)
        m = membership(groups={"-1001111@telegram": {"account": "tg-shop", "promos": ["sale"]}})
        m["promos"]["sale"]["captions"] = ["*Sale* https://example.test/sale"]
        code, _ = self.deliver(m)
        self.assertEqual(code, 0)
        self.assertEqual([c["canAddWebPagePreviews"] for c in self.calls], [False])
        self.assertEqual(self.calls[0]["text"], "*Sale* https://example.test/sale")

    def test_legacy_inventory_without_preview_metadata_keeps_previews_allowed(self):
        path = telegram_lines.line_dir("tg-shop", self.env) / "groups.json"
        doc = json.loads(path.read_text())
        for entry in doc["groups"].values():
            entry.pop("canAddWebPagePreviews", None)
        path.write_text(json.dumps(doc))
        self.deliver()
        self.assertEqual([c["canAddWebPagePreviews"] for c in self.calls], [True, True])

    def test_dry_run_and_flag_off_post_nothing(self):
        code, out = self.deliver(argv=["--dry-run"])
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn("[telegram] sale: 2 chat(s) on tg-shop", out)
        self.assertIsNone(self.deliver(env=dict(self.env, GENAIE_TELEGRAM_GROUPS="0"))[0])

    def test_pacing_settings_and_timeout(self):
        self.assertEqual(telegram_delivery.gap_bounds({"TELEGRAM_GAP_MIN": "5", "TELEGRAM_GAP_MAX": "10"}), (30, 30))
        self.assertEqual(telegram_delivery.gap_bounds({"TELEGRAM_GAP_MIN": "x"}), telegram_delivery.DEFAULT_GAP)
        m = membership()
        expected = (2 * (telegram_delivery.DEFAULT_GAP[1] + telegram_delivery.POST_SECONDS)
                    + telegram_delivery.DRIVER_TIMEOUT_SECONDS)
        self.assertEqual(telegram_delivery.timeout_seconds(m, "sale", self.env), expected)
        self.assertEqual(telegram_delivery.timeout_seconds(m, "sale", {}), 0)


class RunHookTests(unittest.TestCase):
    def test_every_side_channel_runs_and_the_worst_status_wins(self):
        order = []

        def whatsapp():
            order.append("whatsapp")
            return 0

        def facebook(**kwargs):
            order.append("facebook")
            return 0

        def telegram(**kwargs):
            order.append("telegram")
            return 1
        code = console_campaigns.with_side_channels(whatsapp, [("facebook", facebook), ("telegram", telegram)],
                                                    "sale", {}, {}, DAY, [], "/tmp", [], True)
        self.assertEqual((code, order), (1, ["whatsapp", "facebook", "telegram"]))

    def test_a_telegram_crash_costs_neither_whatsapp_nor_facebook(self):
        ran = []

        def boom(**kwargs):
            raise RuntimeError("socket gone")

        def facebook(**kwargs):
            ran.append("facebook")
            return None
        with patch("sys.stderr", io.StringIO()) as err:
            code = console_campaigns.with_side_channels(lambda: ran.append("whatsapp") or 0,
                                                        [("facebook", facebook), ("telegram", boom)],
                                                        "sale", {}, {}, DAY, [], "/tmp", [], False)
        self.assertEqual(code, 1)
        self.assertEqual(sorted(ran), ["facebook", "whatsapp"])
        self.assertIn("[telegram] sale: run failed", err.getvalue())


if __name__ == "__main__":
    unittest.main()
