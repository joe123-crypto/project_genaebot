"""Live display budgets and durable synchronization behavior, without network."""
import datetime
import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(__file__))
import console_live_index as live
import console_live_api as api
import operator_config as config
from test_operator_config import Harness, JID_A, JID_B, JID_C


class LiveIndexTests(Harness):
    def setUp(self):
        super().setUp()
        self.env["GENAIE_CONFIG_SOURCE"] = "firestore"
        self.env["OPENCLAW_STATE_DIR"] = self.dir
        from roster_test_support import inventory
        inventory(self.dir, [JID_A, JID_B, JID_C])
        self.index = live.Index(self.env, clock=lambda: self.clock[0])
        self.addCleanup(self.index.close)
        self.index.touch = Mock()

    def seed(self):
        changes = [(collection, name, fields) for collection, docs in self.firestore.store.items()
                   if collection in live.COLLECTIONS for name, fields in docs.items()]
        self.index.publish(changes, "2026-11-10T10:00:00Z", {"1": "resume"}, reset=True)

    def service(self):
        self.seed()
        view = api.LiveViews(Path(__file__).resolve().parents[1] / "bin/console-read", self.env, index=self.index)
        self.addCleanup(view.close)
        return view

    def test_scheduler_work_survives_restart_and_old_ack_does_not_drop_new_changes(self):
        self.seed()
        first = self.index.work()
        self.assertTrue(first)
        restarted = live.Index(self.env)
        self.addCleanup(restarted.close)
        self.assertEqual(first, restarted.work())
        fields = dict(self.firestore.store["groups"][JID_A])
        row = config.decode_fields(fields)
        row["name"] = "Changed externally"
        self.index.publish([("groups", JID_A, config.encode_fields(row))], "2026-11-10T10:01:00Z", {"1": "next"})
        self.index.acknowledge(first)
        remaining = self.index.work()
        self.assertTrue(remaining)
        self.assertTrue(all(item["timeouts"] for item in remaining))
        self.assertEqual(self.index.checkpoint()["tokens"], {"1": "next"})

    def test_confirmation_only_does_not_create_scheduler_feedback_loop(self):
        self.seed()
        self.index.acknowledge(self.index.work())
        doc = config.decode_fields(self.firestore.store["campaigns"]["cv"])
        doc["scheduleStatus"] = "ready"
        doc["scheduleEdit"] = {"pending": False}
        self.index.publish([("campaigns", "cv", config.encode_fields(doc))], "2026-11-10T10:01:00Z", {})
        self.assertEqual(self.index.work(), [])

    def test_scheduler_pin_keeps_one_stream_alive_after_display_lease_expires(self):
        self.index.pin()
        self.index.lease_until = self.clock[0] - 1
        stream = Mock(side_effect=lambda index: setattr(index, "stopped", True))
        self.index.stream = stream
        self.index._run()
        stream.assert_called_once_with(self.index)

    def test_spread_schedule_has_per_entry_windows_without_firestore_reads(self):
        import campaign_delivery
        self.seed()
        doc = config.decode_fields(self.firestore.store["campaigns"]["cv"])
        doc.update(deliveryMode="spread", enabled=True, scheduleStatus="ready")
        doc["scheduleEntries"] = {
            key: {"cron": cron, "timezone": "Africa/Harare", "paused": False, "deleted": False, "skipDates": []}
            for key, cron in (("primary", "5 9 * * *"), ("late", "55 23 * * *"))}
        self.index.publish([("campaigns", "cv", config.encode_fields(doc))], "2026-11-10T10:01:00Z", {})
        view = api.LiveViews(Path(__file__).resolve().parents[1] / "bin/console-read", self.env, index=self.index)
        self.addCleanup(view.close)
        with patch.object(config, "fetch", side_effect=AssertionError("Firestore fetch")), \
             patch.object(config, "get_document", side_effect=AssertionError("Firestore point read")):
            response = view.handle("schedule", "")
        slots = [row for row in response["slots"] if row["slug"] == "cv"]
        self.assertEqual(len(slots), 2)
        self.assertNotEqual(slots[0]["delivery"]["occurrence"], slots[1]["delivery"]["occurrence"])
        self.assertTrue(all(row["delivery"]["windowSeconds"] >= 3600 for row in slots))
        self.assertEqual(response["writes"]["spreadDelivery"]["version"], 1)
        self.assertFalse(campaign_delivery.Store(self.env).path.exists())

    def test_bootstrap_is_unavailable_until_atomic_publish_and_survives_restart(self):
        with self.assertRaises(live.NotReady):
            self.index.snapshot()
        self.seed()
        restarted = live.Index(self.env)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.snapshot()[0]["membership"]["groups"][JID_A]["name"], "Alpha")
        self.assertEqual(restarted.checkpoint()["tokens"], {"1": "resume"})

    def test_incremental_change_delete_and_resume_position_publish_together(self):
        self.seed()
        self.index.publish([("groups", JID_C, None)], "2026-11-10T10:01:00Z", {"1": "next"})
        self.assertNotIn(JID_C, self.index.snapshot()[0]["membership"]["groups"])
        self.assertEqual(self.index.checkpoint()["tokens"], {"1": "next"})
        before = self.index.checkpoint()
        with self.assertRaises(config.ConfigInvalid):
            self.index.publish([("settings", "defaults", None)], "2026-11-10T10:02:00Z", {"1": "bad"})
        self.assertEqual(self.index.checkpoint(), before)
        self.assertIn(JID_A, self.index.snapshot()[0]["membership"]["groups"])

    def test_retired_campaign_does_not_reappear_in_stale_schedule_or_lists(self):
        self.seed()
        self.index.publish([("campaigns", "cv", config.encode_fields({"deleted": True, "enabled": False}))],
                           "2026-11-10T10:01:00Z", {})
        result, _ = self.index.snapshot()
        self.assertIn("cv", result["deleted"])
        self.assertNotIn("cv", result["membership"]["promos"])

    def test_reset_replaces_generation_without_old_documents_or_resume_tokens(self):
        self.seed()
        changes = [(collection, name, fields) for collection, docs in self.firestore.store.items()
                   if collection in live.COLLECTIONS for name, fields in docs.items() if name != JID_C]
        self.index.publish(changes, "2026-11-10T10:03:00Z", {"2": "reset"}, reset=True)
        self.assertNotIn(JID_C, self.index.snapshot()[0]["membership"]["groups"])
        self.assertEqual(self.index.checkpoint()["generation"], 2)

    def test_unchanged_heartbeat_does_not_increment_content_revision(self):
        self.seed()
        old = self.index.checkpoint()["revision"]
        self.index.publish([], "2026-11-10T10:01:00Z", {"1": "heartbeat"})
        self.assertEqual(self.index.checkpoint()["revision"], old)
        self.assertEqual(self.index.checkpoint()["readTime"], "2026-11-10T10:01:00Z")

    def test_incompatible_schema_rebuilds_instead_of_serving_an_unknown_layout(self):
        self.seed()
        with self.index.db() as db:
            db.execute("PRAGMA user_version=999")
        reopened = live.Index(self.env)
        self.addCleanup(reopened.close)
        with self.assertRaises(live.NotReady):
            reopened.snapshot()

    def test_identity_change_discards_other_credentials_index(self):
        self.seed()
        from test_operator_config import creds_b64
        other = live.Index(dict(self.env, GCP_SERVICE_ACCOUNT_B64=creds_b64(project_id="other")))
        self.addCleanup(other.close)
        with self.assertRaises(live.NotReady):
            other.snapshot()

    def test_warm_pages_search_scroll_schedule_and_metrics_have_zero_firestore_calls(self):
        view = self.service()
        # Inject enough indexed rows to force pagination; no Firestore request.
        changes = [("groups", "%s@g.us" % n, config.encode_fields({"name": "Market %s" % n,
                    "status": "active", "account": "default", "promos": ["cv"]})) for n in range(10000, 10025)]
        self.index.publish(changes, "2026-11-10T10:01:00Z", {})
        from roster_test_support import inventory
        inventory(self.dir, [JID_A, JID_B, JID_C] + ["%s@g.us" % n for n in range(10000, 10025)])
        with patch.object(config, "fetch", side_effect=AssertionError("Firestore fetch")), \
             patch.object(config, "get_document", side_effect=AssertionError("Firestore point read")), \
             patch.object(config, "list_documents", side_effect=AssertionError("Firestore scan")), \
             patch.object(view.bridge, "asset_catalogue", side_effect=AssertionError("asset catalogue read")):
            first = view.handle("groups", "")
            self.assertEqual(len(first["rows"]), 10)
            second = view.handle("groups", "cursor=" + first["nextCursor"])
            self.assertEqual(len(second["rows"]), 10)
            self.assertFalse(set(row["jid"] for row in first["rows"]) & set(row["jid"] for row in second["rows"]))
            search = view.handle("groups", "q=Market+10024&status=active&line=default")
            self.assertEqual([row["jid"] for row in search["rows"]], ["10024@g.us"])
            self.assertTrue(view.handle("groups", "since=" + first["revision"])["unchanged"])
            schedule = view.handle("schedule", "")
            self.assertNotIn("groups", schedule)
            self.assertTrue(view.handle("schedule", "since=" + schedule["revision"])["unchanged"])
            self.assertEqual(len(view.handle("metrics", "ids=" + JID_A)["rows"]), 1)
            view.handle("discoveries", "")
            view.handle("campaigns", "")
            self.assertIn("capSettings", view.handle("settings", ""))
            self.assertIn("lines", view.handle("lines", ""))
            captions = view.handle("captions", "slug=cv")
            self.assertIn("captions", captions)
            self.assertNotIn("groups", captions)
            self.assertNotIn("adAssets", captions)

    def test_channel_accounts_use_the_display_index_during_firestore_outages(self):
        import facebook_lines
        import telegram_lines
        from test_facebook_groups import session
        from test_telegram_groups import SESSION, chat
        self.env.update(GENAIE_FACEBOOK_GROUPS="1", GENAIE_TELEGRAM_GROUPS="1", GENAIE_CAMPAIGN_DELETION="1")
        facebook_lines.save_session("fb-shop", session(), self.env)
        telegram_lines.save_session("tg-shop", SESSION, 777, self.env)
        facebook_lines.write_inventory("fb-shop", [{"id": "123", "name": "Market"}], self.env)
        telegram_lines.write_inventory("tg-shop", [chat("-100123", "Market")], self.env)
        view = self.service()
        self.index.publish([
            ("lines", "fb-shop", config.encode_fields({"channel": "facebook", "name": "FB shop", "facebookUserId": "4242"})),
            ("lines", "tg-shop", config.encode_fields({"channel": "telegram", "name": "TG shop", "telegramUserId": "777", "phone": "+263771111111"})),
        ], "2026-11-10T10:01:00Z", {})
        self.index.error = "Firestore rate limited"
        with patch.object(config, "load", side_effect=AssertionError("Full configuration read")), \
             patch.object(config, "fetch", side_effect=AssertionError("Firestore fetch")), \
             patch.object(config, "get_document", side_effect=AssertionError("Firestore point read")), \
             patch.object(config, "list_documents", side_effect=AssertionError("Firestore scan")):
            for channel, user in (("facebook", "4242"), ("telegram", "777")):
                result = view.handle(channel + "-accounts", "")
                self.assertTrue(result["ok"])
                self.assertTrue(result["sync"]["stale"])
                self.assertEqual(len(result["lines"]), 1)
                row = result["lines"][0]
                self.assertEqual(row[channel + "UserId"], user)
                self.assertEqual(row["groupCount"], 1)
                self.assertTrue(row["hasSession"])
                self.assertTrue(row["signedIn"])
                self.assertNotIn("session", row)
                self.assertNotIn("cookies", row)
            # Local sign-in changes must be reflected even within the model cache.
            telegram_lines.write_status("tg-shop", self.env, signedIn=False)
            self.assertFalse(view.handle("telegram-accounts", "")["lines"][0]["signedIn"])
            # A committed removal is authoritative, including a truly empty list.
            self.index.publish([("lines", "fb-shop", None)], "2026-11-10T10:02:00Z", {})
            self.assertEqual(view.handle("facebook-accounts", "")["lines"], [])

    def test_channel_accounts_preserve_off_and_uninitialized_states(self):
        view = self.service()
        for channel in ("facebook", "telegram"):
            self.assertEqual(view.handle(channel + "-accounts", "")["status"], 503)
        self.env.update(GENAIE_FACEBOOK_GROUPS="1", GENAIE_TELEGRAM_GROUPS="1")
        view.env.update(self.env)
        with self.index.db() as db:
            db.execute("UPDATE meta SET read_time=NULL")
        for channel in ("facebook", "telegram"):
            with self.assertRaises(live.NotReady):
                view.handle(channel + "-accounts", "")

    def test_campaign_preview_pages_every_channel_and_tracks_account_availability(self):
        import facebook_lines
        import telegram_lines
        from test_facebook_groups import session
        from test_telegram_groups import SESSION, chat
        self.env.update(GENAIE_FACEBOOK_GROUPS="1", GENAIE_TELEGRAM_GROUPS="1")
        facebook_lines.save_session("fb-shop", session(), self.env)
        telegram_lines.save_session("tg-shop", SESSION, 777, self.env)
        facebook_lines.write_inventory("fb-shop", [{"id": str(n), "name": "FB market"} for n in range(100, 112)], self.env)
        telegram_lines.write_inventory("tg-shop", [chat("-100" + str(n), "TG market") for n in range(100, 112)], self.env)
        view = self.service()
        changes = [
            ("lines", "fb-shop", config.encode_fields({"channel": "facebook", "name": "shop", "facebookUserId": "4242"})),
            ("lines", "tg-shop", config.encode_fields({"channel": "telegram", "name": "shop", "telegramUserId": "777"})),
        ]
        side_ids = [str(n) + "@facebook" for n in range(100, 112)] + ["-100" + str(n) + "@telegram" for n in range(100, 112)]
        changes.extend(("groups", jid, config.encode_fields({"status": "active", "promos": ["cv"]})) for jid in side_ids)
        campaign = config.decode_fields(self.firestore.store["campaigns"]["cv"])
        changes.append(("campaigns", "cv", config.encode_fields(dict(campaign, enabled=True))))
        self.index.publish(changes, "2026-11-10T10:01:00Z", {})
        with patch.dict(os.environ, self.env), \
             patch.object(config, "fetch", side_effect=AssertionError("Firestore fetch")), \
             patch.object(config, "get_document", side_effect=AssertionError("Firestore point read")), \
             patch.object(config, "list_documents", side_effect=AssertionError("Firestore scan")):
            first = view.handle("preview", "slug=cv")
            rows, page = list(first["rows"]), first
            while page["nextCursor"]:
                page = view.handle("preview", "slug=cv&cursor=" + page["nextCursor"])
                rows.extend(page["rows"])
            ids = [row["jid"] for row in rows]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(set(ids), set(side_ids + [JID_B]))
            self.assertEqual(first["total"], len(ids))
            self.assertTrue(all(row["sendsToday"] for row in rows if row["jid"] in side_ids))
            self.assertTrue(view.handle("preview", "slug=cv&since=" + first["revision"])["unchanged"])
            # A local account-state change updates preview revisions even with
            # no configuration writes or Firestore reads.
            telegram_lines.write_status("tg-shop", self.env, signedIn=False)
            refreshed = view.handle("preview", "slug=cv&since=" + first["revision"])
            self.assertNotEqual(refreshed["revision"], first["revision"])
            self.assertTrue(view.handle("preview", "slug=cv&cursor=" + first["nextCursor"])["reset"])
            rows, page = list(refreshed["rows"]), refreshed
            while page["nextCursor"]:
                page = view.handle("preview", "slug=cv&cursor=" + page["nextCursor"])
                rows.extend(page["rows"])
            telegram = [row for row in rows if row["jid"].endswith("@telegram")]
            self.assertEqual(len(telegram), 12)
            self.assertFalse(any(row["sendsToday"] for row in telegram))

    def picture(self, filename="cv-1.jpg", body=b"first", **overrides):
        from test_ad_assets import entry
        return config.encode_fields(entry("cv", filename, body, **overrides))

    def test_campaign_previews_use_streamed_assets_and_track_updates_without_remote_reads(self):
        self.env["GENAIE_AD_ASSETS_BASE_URL"] = "https://ads.example.test"
        # Asset rank does not override the campaign's declared first filename.
        first = self.picture(rank=99)
        self.firestore.store["assets"] = {
            "other-first": self.picture("cv-2.jpg", b"second", rank=1),
            "first": first,
            "disabled": self.picture(enabled=False, rank=0),
            "invalid": config.encode_fields({"campaign": "cv", "filename": "cv-1.jpg"}),
        }
        view = self.service()
        with patch.object(config, "fetch", side_effect=AssertionError("Firestore fetch")), \
             patch.object(config, "get_document", side_effect=AssertionError("Firestore point read")), \
             patch.object(config, "list_documents", side_effect=AssertionError("Firestore scan")):
            initial = view.handle("campaigns", "q=cv")
            row = initial["rows"][0]
            self.assertEqual(row["slug"], "cv")
            self.assertEqual(row["imageCount"], 1)
            self.assertEqual(row["thumbnailUrl"],
                             "https://ads.example.test/" + config.decode_fields(first)["key"])
            for field in ("images", "assets", "captions", "script"):
                self.assertNotIn(field, row)
            self.assertTrue(view.handle("campaigns", "q=cv&since=" + initial["revision"])["unchanged"])
            schedule = view.handle("schedule", "")
            for slot in schedule["slots"]:
                for field in ("imageCount", "thumbnailUrl", "images", "assets"):
                    self.assertNotIn(field, slot)
            replacement = self.picture(body=b"replacement", rank=99)
            self.index.publish([("assets", "first", replacement)], "2026-11-10T10:01:00Z", {})
            changed = view.handle("campaigns", "q=cv&since=" + initial["revision"])
            self.assertNotEqual(changed["revision"], initial["revision"])
            self.assertNotEqual(changed["rows"][0]["thumbnailUrl"], row["thumbnailUrl"])
            self.assertEqual(view.handle("schedule", "")["revision"], schedule["revision"])
            self.index.publish([("assets", "first", None)], "2026-11-10T10:02:00Z", {})
            missing = view.handle("campaigns", "q=cv")
            self.assertIsNone(missing["rows"][0]["thumbnailUrl"])
            self.assertEqual(missing["rows"][0]["imageCount"], 1)
            self.assertNotEqual(missing["revision"], changed["revision"])

    def test_preview_missing_or_invalid_origin_keeps_picture_count_and_table(self):
        self.firestore.store["assets"] = {"first": self.picture()}
        view = self.service()
        for origin in ("", "http://invalid.test"):
            with self.subTest(origin=origin), patch.dict(os.environ, {"GENAIE_AD_ASSETS_BASE_URL": origin}):
                view.env["GENAIE_AD_ASSETS_BASE_URL"] = origin
                view.cache = None
                campaigns = view.handle("campaigns", "q=cv")
                row = campaigns["rows"][0]
                self.assertEqual(row["imageCount"], 1)
                self.assertIsNone(row["thumbnailUrl"])
                self.assertFalse(campaigns["context"]["writes"]["campaignCreation"]["images"])
                # Optional either way: without picture storage a campaign is still text.
                self.assertIs(campaigns["context"]["writes"]["campaignCreation"]["picturesOptional"], True)
                self.assertIs(campaigns["context"]["writes"]["campaignCreation"]["groupsOptional"], True)
                detail = view.handle("detail", "slug=cv")
                self.assertEqual(detail["campaign"]["images"], ["cv-1.jpg"])
                self.assertTrue(detail["campaign"]["captions"])
                self.assertEqual([asset["url"] for asset in detail["campaign"]["assets"]], [None])
                self.assertIn("GENAIE_AD_ASSETS_BASE_URL", detail["adAssets"]["note"])

    def test_summary_without_pictures_reports_zero_and_no_url(self):
        view = self.service()
        # A broken/missing declaration can legitimately return an empty image list.
        original = view.bridge.campaign_records
        def records(*args, **kwargs):
            rows = original(*args, **kwargs)
            for row in rows:
                row["images"] = []
            return rows
        with patch.object(view.bridge, "campaign_records", side_effect=records):
            row = view.handle("campaigns", "q=cv")["rows"][0]
        self.assertEqual(row["imageCount"], 0)
        self.assertIsNone(row["thumbnailUrl"])

    def test_console_campaign_summaries_build_previews_without_gallery_urls(self):
        import console_campaigns
        from test_console_campaigns import payload, MemoryStore
        store = MemoryStore()
        console_campaigns.create(payload(), store,
            env={**self.env, "GENAIE_AD_ASSETS_SOURCE": "r2", "GENAIE_WORKSPACE_ID": "wk-alpha1",
                 "GENAIE_AD_ASSETS_BASE_URL": "https://ads.example.test"},
            verify=lambda *args: None, reconcile=lambda *args: None)
        self.firestore.store = store.docs
        view = self.service()
        # No global image origin is needed to construct the compact row.
        with patch.object(console_campaigns, "image_url", side_effect=AssertionError("gallery URLs")):
            row = view.handle("campaigns", "q=demo")["rows"][0]
        self.assertEqual(row["imageCount"], 1)
        # The thumbnail comes from the streamed asset document, not the gallery.
        self.assertTrue(row["thumbnailUrl"].startswith(
            self.env["GENAIE_AD_ASSETS_BASE_URL"] + "/workspaces/wk-alpha1/campaigns/demo/"), row["thumbnailUrl"])

    def test_campaign_detail_uses_assets_published_after_gallery_opened(self):
        import console_campaigns
        from test_ad_assets import entry
        from test_console_campaigns import MemoryStore, payload

        origin = self.env["GENAIE_AD_ASSETS_BASE_URL"]
        existing = config.decode_fields(self.picture())
        existing_url = origin + "/" + existing["key"]
        self.firestore.store["assets"] = {"first": config.encode_fields(existing)}
        view = self.service()

        data = payload()
        data["images"].extend(console_campaigns.images_from_assets([entry("demo", "two.png", b"second")]))
        store = MemoryStore()
        console_campaigns.create(data, store, env={**self.env, "GENAIE_WORKSPACE_ID": "wk-alpha1"},
                                 verify=lambda *args: None)
        asset_docs = store.docs["assets"]
        asset_docs["disabled"] = config.encode_fields(entry("demo", "disabled.png", b"disabled", enabled=False))
        asset_docs["invalid"] = config.encode_fields({"campaign": "demo", "filename": "invalid.png"})
        changes = [("campaigns", "demo", store.docs["campaigns"]["demo"])]
        changes.extend(("assets", name, fields) for name, fields in asset_docs.items())

        # The separate catalogue would still have only the first campaign.
        old_catalogue = {"source": "firestore", "fetchedAt": "2026-11-10T10:00:00Z", "note": None,
                         "campaigns": {"cv": [dict(existing, url=existing_url)]}}
        with patch.object(api.ad_assets, "catalogue", return_value=old_catalogue) as catalogue, \
             patch.object(config, "fetch", side_effect=AssertionError("Firestore fetch")), \
             patch.object(config, "get_document", side_effect=AssertionError("Firestore point read")), \
             patch.object(config, "list_documents", side_effect=AssertionError("Firestore scan")), \
             patch.object(config, "query_documents", side_effect=AssertionError("Firestore query")):
            first = view.handle("detail", "slug=cv")
            self.assertEqual([asset["url"] for asset in first["campaign"]["assets"]], [existing_url])
            self.assertIsNone(view.handle("detail", "slug=demo")["campaign"])

            stamp = "2026-11-10T10:01:00Z"
            self.index.publish(changes, stamp, {})
            detail = view.handle("detail", "slug=demo")
            self.assertEqual(detail["campaign"]["images"], ["one.png", "two.png"])
            self.assertEqual(detail["campaign"]["assets"], [
                {"filename": image["filename"], "url": origin + "/" + image["key"],
                 "sha256": image["sha256"], "bytes": image["bytes"],
                 "contentType": image["contentType"], "rank": (index + 1) * 10}
                for index, image in enumerate(data["images"])
            ])
            self.assertEqual(detail["adAssets"], {
                "mode": "r2", "source": "snapshot", "fetchedAt": stamp,
                "warning": None, "lastCheck": None, "note": None,
            })
            self.assertEqual(detail["sync"]["syncedAt"], stamp)
            row = view.handle("campaigns", "q=demo")["rows"][0]
            self.assertEqual(row["thumbnailUrl"], detail["campaign"]["assets"][0]["url"])
            self.assertEqual(view.handle("detail", "slug=cv")["campaign"]["assets"], first["campaign"]["assets"])
            catalogue.assert_not_called()

    def test_a_switched_off_campaign_keeps_its_slot_until_the_run_is_deleted(self):
        # cv is the fixture's switched-off campaign. The timeline shows such a
        # run, greyed, rather than hiding it, so the slot has to be there and
        # carry the switch; a deleted run is the one thing that removes it.
        view = self.service()
        slots = {(slot["slug"], slot["entryId"]): slot for slot in view.handle("schedule", "")["slots"]}
        self.assertIn(("cv", "primary"), slots)
        self.assertIs(slots[("cv", "primary")]["campaignEnabled"], False)
        self.assertEqual(slots[("cv", "primary")]["time"], "11:39")
        self.assertIs(slots[("genaie", "primary")]["campaignEnabled"], True)
        doc = config.decode_fields(self.firestore.store["campaigns"]["cv"])
        doc["scheduleEntries"] = {"primary": {"cron": "39 11 * * *", "timezone": "Africa/Harare",
                                              "paused": False, "deleted": True, "skipDates": [], "confirmed": None}}
        self.firestore.store["campaigns"]["cv"] = config.encode_fields(doc)
        after = self.service()
        self.assertEqual([slot["slug"] for slot in after.handle("schedule", "")["slots"]], ["genaie"])

    def test_observation_endpoints_do_not_load_full_indexed_config(self):
        view = self.service()
        with patch.object(self.index, "snapshot", side_effect=AssertionError("full membership read")):
            self.assertEqual(len(view.handle("metrics", "ids=" + JID_A)["rows"]), 1)
            self.assertEqual(view.handle("discoveries", "")["rows"], [])

    def test_roster_revision_total_and_cursor_reflect_local_membership_changes(self):
        from roster_test_support import inventory
        view = self.service()
        jids = ["%s@g.us" % n for n in range(70000, 70012)]
        inventory(self.dir, jids)
        before = view.handle("groups", "")
        self.assertEqual(before["total"], 12)
        inventory(self.dir, jids[1:])
        after = view.handle("groups", "since=" + before["revision"])
        self.assertEqual(after["total"], 11)
        self.assertNotIn(jids[0], [row["jid"] for row in after["rows"]])
        self.assertTrue(view.handle("groups", "cursor=" + before["nextCursor"])["reset"])
        restarted = self.service()
        self.assertEqual(restarted.handle("groups", "")["rows"], after["rows"])

    def test_discovery_assignment_disconnect_and_reconnect_share_one_roster_without_database_reads(self):
        from roster_test_support import inventory
        from test_console_campaigns import MemoryStore
        import operator_writer
        jid = '989898@g.us'
        view = self.service()
        store = MemoryStore()
        inventory(self.dir, [jid])
        with patch.object(config, 'fetch', side_effect=AssertionError('Firestore directory fetch')), \
             patch.object(config, 'list_documents', side_effect=AssertionError('Firestore list')):
            first = view.handle('groups', '')
            self.assertEqual(first['total'], 1)
            self.assertEqual(first['rows'][0]['promos'], [])
            self.assertIsNone(store.get('groups', jid))
            operator_writer.write_group_batch([{'id': jid, 'fields': {'promos': ['cv']}, 'expected': {'promos': []}}],
                                             'Operator', self.env, store=store)
            self.assertEqual(len(store.commits), 1)
            self.assertNotIn('name', store.get('groups', jid))
            self.index.publish([('groups', jid, config.encode_fields(store.get('groups', jid)))],
                               '2026-11-10T10:02:00Z', {})
            assigned = view.handle('groups', '')
            self.assertEqual(assigned['rows'][0]['promos'], ['cv'])
            self.assertEqual(view.handle('campaigns', 'q=cv')['rows'][0]['targetCount'], 1)
            inventory(self.dir, [])
            self.assertEqual(view.handle('groups', '')['total'], 0)
            self.assertEqual(view.handle('campaigns', 'q=cv')['rows'][0]['targetCount'], 0)
            inventory(self.dir, [jid])
            self.assertEqual(view.handle('groups', '')['rows'][0]['promos'], ['cv'])
            self.assertEqual(len(store.commits), 1)  # Presence changes wrote nothing.

    def test_stale_cursor_resets_and_filter_bound_cursor_is_refused(self):
        view = self.service()
        rows = [{"jid": str(i), "name": "Group"} for i in range(25)]
        first = view.page("groups", rows, {}, "v1", {}, {})
        self.assertTrue(view.page("groups", rows, {"cursor": first["nextCursor"]}, "v2", {}, {})["reset"])
        with self.assertRaises(ValueError):
            view.page("groups", rows, {"cursor": first["nextCursor"], "q": "other"}, "v1", {}, {})
        anchor = view.page("groups", rows, {"anchor": "12"}, "v1", {}, {})
        self.assertEqual(anchor["rows"][0]["jid"], "12")

    def test_post_write_fence_refuses_older_index_until_consistent_boundary(self):
        view = self.service()
        view.write_fence = "2026-11-10T10:01:00Z"
        with patch.object(self.index, "await_boundary", return_value=False):
            with self.assertRaises(live.NotReady):
                view.handle("groups", "")
            held = view.handle("groups", "since=confirmed-client-result")
            self.assertTrue(held["unchanged"])
            self.assertEqual(held["sync"]["state"], "awaiting-commit")
        # Local metrics remain available while config waits for the commit.
        self.assertEqual(view.handle("metrics", "ids=" + JID_A)["rows"][0]["jid"], JID_A)
        self.index.publish([], "2026-11-10T10:02:00Z", {})
        self.assertTrue(view.handle("groups", "")["rows"])

    def test_save_resumes_stream_and_waits_for_prompt_boundary_without_rebuild(self):
        view = self.service()
        self.index.cancel = Mock()
        view.begin_write()
        view.fence()
        self.index.cancel.assert_called_once()
        self.assertTrue(self.index.restart_requested)
        self.assertEqual(self.index.checkpoint()["tokens"], {"1": "resume"})
        before = self.index.counters.copy()
        # A resumed Listen confirms a newer boundary even if no documents changed.
        def confirm():
            time.sleep(.02)
            self.index.publish([], "2099-01-01T00:00:00Z", {"1": "resumed"})
        worker = threading.Thread(target=confirm)
        worker.start()
        try:
            self.assertTrue(view.handle("groups", "")["rows"])
            self.assertIsNone(view.write_fence)
            self.assertEqual(self.index.counters["rebuilds"], before["rebuilds"])
            self.assertEqual(self.index.counters["syncDocuments"], before["syncDocuments"])
        finally:
            worker.join()

    def test_telemetry_is_not_locked_behind_a_slow_commit_confirmation(self):
        view = self.service()
        view.write_fence = "2099-01-01T00:00:00Z"
        waiting, release, measured = threading.Event(), threading.Event(), threading.Event()
        def slow_boundary(*args):
            waiting.set()
            release.wait(3)
            return False
        def read_groups():
            view.handle("groups", "since=previous")
        def read_metrics():
            try:
                view.handle("metrics", "ids=" + JID_A)
                measured.set()
            except Exception:
                pass
        with patch.object(self.index, "await_boundary", side_effect=slow_boundary):
            reader = threading.Thread(target=read_groups)
            reader.start()
            self.assertTrue(waiting.wait(1))
            metric_reader = threading.Thread(target=read_metrics)
            metric_reader.start()
            try:
                self.assertTrue(measured.wait(1), "telemetry waited for Firestore confirmation")
            finally:
                release.set()
                reader.join()
                metric_reader.join()

    def test_metrics_accept_mixed_channels_in_order_without_firestore_reads(self):
        from urllib.parse import urlencode
        view = self.service()
        ids = [JID_A, "-100123@telegram", "shop@facebook", JID_A]
        with patch.object(config, "fetch", side_effect=AssertionError("Firestore fetch")), \
                patch.object(config, "get_document", side_effect=AssertionError("Firestore point read")), \
                patch.object(config, "list_documents", side_effect=AssertionError("Firestore scan")):
            response = view.handle("metrics", urlencode({"ids": ",".join(ids)}))
            self.assertEqual([row["jid"] for row in response["rows"]], ids[:3])
            self.assertIn("roster", response)
            self.assertIn("sync", response)
            for row in response["rows"][1:]:
                self.assertEqual(row["metrics"]["coverage"], "unavailable")
                self.assertIsNone(row["metrics"]["dailyMessageCount"])
                self.assertIsNone(row["metrics"]["memberCount"])
            for selected in ([], [JID_A], ["-100123@telegram"], ["shop@facebook"], [JID_A] * 101):
                reply = view.handle("metrics", urlencode({"ids": ",".join(selected)}))
                self.assertEqual([row["jid"] for row in reply["rows"]], list(dict.fromkeys(selected)))
            self.assertEqual(len(view.handle("metrics", urlencode({"ids": ",".join(f"{n}@g.us" for n in range(100))}))["rows"]), 100)
        for invalid in ("1@telegram", "../x@facebook", "1@unknown", ",".join(f"{n}@g.us" for n in range(101)), JID_A + ",bad"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                view.handle("metrics", urlencode({"ids": invalid}))

    def test_metrics_http_route_returns_200_for_mixed_ids_and_400_for_malformed_ids(self):
        import importlib.util
        from urllib.parse import urlencode
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        spec = importlib.util.spec_from_file_location("console_api_metrics", Path(__file__).resolve().parents[2] / "deploy/railway/console-api.py")
        server_api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server_api)
        token = "t" * 32
        server = server_api.build_server("127.0.0.1", 0, token, "/no-bridge")
        server.console["live"] = self.service()
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:%s/internal/console/live/metrics?" % server.server_port
        with patch.object(server_api, "log"):
            for ids in ([JID_A, "-100123@telegram", "shop@facebook"], ["-100123@telegram"], ["shop@facebook"], []):
                request = Request(url + urlencode({"ids": ",".join(ids)}), headers={"Authorization": "Bearer " + token})
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual([row["jid"] for row in json.load(response)["rows"]], ids)
            request = Request(url + urlencode({"ids": JID_A + ",not-a-group"}), headers={"Authorization": "Bearer " + token})
            with self.assertRaises(HTTPError) as error:
                urlopen(request, timeout=3)
            self.assertEqual(error.exception.code, 400)
            error.exception.close()

    def test_request_validation_and_telemetry_are_bounded(self):
        view = self.service()
        for query in ("unknown=1", "q=a&q=b", "cursor=invalid", "ids=not-a-group"):
            with self.assertRaises(ValueError):
                view.handle("metrics" if query.startswith("ids") else "groups", query)


class StreamProtocolTests(LiveIndexTests):
    def test_sdk_initial_sync_resume_and_matching_existence_filter(self):
        from google.cloud.firestore_v1.types import ListenResponse
        from google.protobuf.timestamp_pb2 import Timestamp
        from google.protobuf.json_format import ParseDict
        from google.cloud.firestore_v1.types import Document
        target_ids = list(range(1, len(live.COLLECTIONS) + 1))
        events = []
        for collection, docs in self.firestore.store.items():
            if collection not in live.COLLECTIONS:
                continue
            for name, fields in docs.items():
                document = Document()
                ParseDict({"name": "projects/test/databases/(default)/documents/%s/%s" % (collection, name), "fields": fields}, document._pb)
                events.append(ListenResponse(document_change={"document": document, "target_ids": [live.COLLECTIONS.index(collection) + 1]}))
        events.append(ListenResponse(target_change={"target_change_type": 3, "target_ids": target_ids}))
        events.append(ListenResponse(filter={"target_id": 4, "count": len(self.firestore.store["groups"])}))
        events.append(ListenResponse(target_change={"target_change_type": 0, "read_time": datetime.datetime(2026, 11, 10, 10, tzinfo=datetime.timezone.utc), "resume_token": b"saved"}))
        class Responses:
            def __init__(self, values): self.values = values
            def __iter__(self): return iter(self.values)
            def cancel(self): pass
        requests = []
        client = Mock()
        def listen(*, requests: object, metadata, retry):
            self.assertEqual(metadata, (("google-cloud-resource-prefix", "projects/genaie-test/databases/(default)"),))
            self.assertIsNone(retry)
            iterator = iter(requests)
            for _ in live.COLLECTIONS:
                captured.append(next(iterator))
            return Responses(events)
        self.index.lease_until = self.clock[0] + 90
        captured = []
        client.listen.side_effect = listen
        with patch("google.cloud.firestore_v1.services.firestore.FirestoreClient", return_value=client), \
             patch("google.oauth2.service_account.Credentials.from_service_account_info", return_value=Mock()):
            live.firestore_stream(self.index)
            self.assertTrue(self.index.checkpoint()["readTime"])
            self.assertFalse(any(request.add_target.resume_token for request in captured))
            captured.clear()
            events.clear()
            live.firestore_stream(self.index)
            self.assertTrue(all(request.add_target.resume_token == b"saved" for request in captured))
        self.assertEqual(self.index.counters["rebuilds"], 1)



class LeaseTests(Harness):
    def test_many_consumers_share_one_stream_and_idle_disconnects(self):
        entered = threading.Event()
        calls = []
        def stream(index):
            calls.append(1)
            index.connected = True
            entered.set()
            while not index.stopped and index.clock() < index.lease_until:
                time.sleep(.01)
        index = live.Index(self.env, clock=lambda: self.clock[0], stream=stream)
        self.addCleanup(index.close)
        for _ in range(20):
            index.touch()
        self.assertTrue(entered.wait(1))
        self.assertEqual(len(calls), 1)
        self.clock[0] += 91
        deadline = time.time() + 1
        while index.connected and time.time() < deadline:
            time.sleep(.01)
        self.assertFalse(index.connected)
        index.touch()
        deadline = time.time() + 1
        while len(calls) < 2 and time.time() < deadline:
            time.sleep(.01)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
