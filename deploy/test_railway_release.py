from contextlib import closing, contextmanager
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


RELEASE = module("release", ROOT / "deploy/railway-release.py")
READY = module("ready", ROOT / "deploy/railway/report-release-ready.py")
SHA = "a" * 40


def campaign(job, *, enabled=True):
    """One campaign as the gateway reports it; only the job name and switch
    matter to the release's startup check."""
    return {"slug": job.removesuffix("-promo"), "jobName": job, "enabled": enabled,
            "hour": 9, "minute": 5, "timezone": "Africa/Harare",
            "targetCount": 1, "timeoutSeconds": 7200}


@contextmanager
def live(rows=None):
    """Patch public gateway reads made before deploying."""
    with patch.object(RELEASE.gateway_campaigns, "read", return_value=rows or [campaign("fixture-promo")]), \
         patch.object(RELEASE, "paused_required_accounts", return_value=set()):
        yield


class ReleaseTests(unittest.TestCase):
    def test_intentionally_paused_campaigns_are_not_required_for_release(self):
        rows = [campaign("cv-promo", enabled=False), campaign("fixture-promo")]
        jobs = RELEASE.required_campaigns(rows)
        self.assertEqual(jobs, {"fixture-promo"})
        RELEASE.validate_readiness(self.report(), "new", SHA, "0", jobs)

    def test_a_console_created_campaign_is_required_too(self):
        # The manifest could never name one of these, so a release used to pass
        # its startup check without the job ever having come back up.
        rows = [campaign("console-web-design-promo")]
        self.assertEqual(RELEASE.required_campaigns(rows), {"console-web-design-promo"})

    def test_missing_entry_job_fails_release_readiness(self):
        rows = [{**campaign("console-demo-promo"), "slug": "demo", "scheduleEntries": [
            {"entryId": "first-run", "confirmed": {"paused": False}}]}]
        jobs = RELEASE.required_campaigns(rows)
        self.assertEqual(jobs, {"console-entry-demo-first-run"})
        with self.assertRaisesRegex(ValueError, "required campaigns"):
            RELEASE.validate_readiness(self.report(), "new", SHA, "0", jobs)
        report = self.report()
        report["enabledJobs"].append("console-entry-demo-first-run")
        RELEASE.validate_readiness(report, "new", SHA, "0", jobs)

    def test_an_unreachable_gateway_fails_the_release_before_it_starts(self):
        def explode():
            raise RELEASE.gateway_campaigns.Unavailable("railway ssh: no such service")
        with patch.object(RELEASE.gateway_campaigns, "read", side_effect=explode):
            with self.assertRaises(RELEASE.gateway_campaigns.Unavailable):
                RELEASE.required_campaigns(RELEASE.gateway_campaigns.read())

    def test_preserve_and_explicit_profiles_reach_the_release_and_readiness_check(self):
        for requested, current, expected in [("preserve", "1", "1"),
                                             ("preserve", "0", "0"),
                                             ("preserve", None, "0"),
                                             ("baseline", "1", "0"),
                                             ("catalog-trial", "0", "1"),
                                             ("archive-trial", "1", "1")]:
            with self.subTest(requested=requested, current=current), tempfile.TemporaryDirectory() as temp:
                calls = []
                def archive(source, sha, destination):
                    (Path(destination) / "deploy").mkdir()
                def railway(*args, **kwargs):
                    calls.append(args)
                    if args[:2] == ("variable", "list"):
                        return {} if current is None else {"GENAIE_CATALOG_IDLE_RETIREMENT": current}
                    if args[0] == "up": return {"deploymentId": "new"}
                    return {}
                previous = {"id": "old", "status": "SUCCESS", "meta": {"imageDigest": "old"}}
                report = {}
                with patch.object(RELEASE.subprocess, "check_output", side_effect=[SHA+"\n", SHA+"\trefs/heads/main\n"]), \
                     patch.object(RELEASE, "deployments", return_value=[previous]), \
                     patch.object(RELEASE, "archive_commit", side_effect=archive), live(), \
                     patch.object(RELEASE, "railway", side_effect=railway), \
                     patch.object(RELEASE, "wait_for", return_value={"meta": {"imageDigest": "new"}}), \
                     patch.object(RELEASE, "startup_result", return_value={"ready": True}) as startup:
                    RELEASE.release(Path(temp), SHA, requested, report)
                setting = next(args for args in calls if args[:2] == ("variable", "set"))
                self.assertIn(f"GENAIE_CATALOG_IDLE_RETIREMENT={expected}", setting)
                archive_flag = "1" if requested == "archive-trial" else "0"
                self.assertIn(f"GENAIE_ARCHIVE_IDLE_RETIREMENT={archive_flag}", setting)
                startup.assert_called_once_with("new", SHA, expected, {"fixture-promo"},
                    settings={"GENAIE_CAMPAIGN_TRANSPORT": "cli", "GENAIE_CATALOG_IDLE_RETIREMENT": expected,
                              "GENAIE_HISTORY_IDLE_RETIREMENT": "0", "GENAIE_ARCHIVE_IDLE_RETIREMENT": archive_flag, "MALLOC_ARENA_MAX": "0",
                              "GENAIE_WHATSAPP_CACHE_CLEANUP": "0", "GENAIE_OVERNIGHT_STANDBY": "0"}, required_accounts={"default"}, paused_accounts=set())
                self.assertEqual(report["requestedProfile"], requested)
                self.assertEqual(report["profile"], "archive-trial" if requested == "archive-trial" else
                                 "catalog-trial" if expected == "1" else "baseline")
                self.assertEqual(report["status"], "healthy")

    def test_unknown_preserved_setting_fails_before_mutating_production(self):
        with patch.object(RELEASE.subprocess, "check_output", side_effect=[SHA+"\n", SHA+"\trefs/heads/main\n"]), \
             patch.object(RELEASE, "deployments", return_value=[{
                 "id": "old", "status": "SUCCESS", "meta": {"imageDigest": "old"}}]), \
             patch.object(RELEASE, "railway", return_value={"GENAIE_CATALOG_IDLE_RETIREMENT": "unknown"}) as railway:
            with self.assertRaisesRegex(ValueError, "unrecognized"):
                RELEASE.release(ROOT, SHA, "preserve", {})
        self.assertEqual(railway.call_count, 1)
        self.assertEqual(railway.call_args.args[:2], ("variable", "list"))

    def test_trials_change_one_setting_and_preserve_the_others(self):
        current = {"GENAIE_CAMPAIGN_TRANSPORT": "cli", "GENAIE_CATALOG_IDLE_RETIREMENT": "1",
                   "GENAIE_HISTORY_IDLE_RETIREMENT": "0", "GENAIE_ARCHIVE_IDLE_RETIREMENT": "0", "MALLOC_ARENA_MAX": "0",
                   "GENAIE_WHATSAPP_CACHE_CLEANUP": "0", "GENAIE_OVERNIGHT_STANDBY": "0"}
        for profile, key, value in [("history-trial", "GENAIE_HISTORY_IDLE_RETIREMENT", "1"),
                                    ("archive-trial", "GENAIE_ARCHIVE_IDLE_RETIREMENT", "1"),
                                    ("allocator-trial", "MALLOC_ARENA_MAX", "2"),
                                    ("sender-trial", "GENAIE_CAMPAIGN_TRANSPORT", "rpc-once"),
                                    ("cache-trial", "GENAIE_WHATSAPP_CACHE_CLEANUP", "1"),
                                    ("standby-trial", "GENAIE_OVERNIGHT_STANDBY", "1")]:
            expected = {**current, key: value}
            self.assertEqual(RELEASE.resolve_settings(profile, current), expected)
            self.assertEqual(RELEASE.resolve_settings("preserve", expected), expected)
        for key in current:
            with self.assertRaises(ValueError):
                RELEASE.resolve_settings("preserve", {**current, key: "unexpected"})

    def test_new_trial_settings_are_verified_in_startup_report(self):
        settings = RELEASE.resolve_settings("history-trial", {})
        report = {**self.report(), **{RELEASE.SETTING_FIELDS[key]: value for key, value in settings.items()}}
        RELEASE.validate_readiness(report, "new", SHA, "0", {"fixture-promo"}, settings)
        for field in RELEASE.SETTING_FIELDS.values():
            with self.assertRaises(ValueError):
                RELEASE.validate_readiness({**report, field: "wrong"}, "new", SHA, "0", {"fixture-promo"}, settings)

    def test_archive_trial_preserves_enabled_overnight_standby_and_other_trials(self):
        current = {"GENAIE_OVERNIGHT_STANDBY": "1", "GENAIE_HISTORY_IDLE_RETIREMENT": "1",
                   "GENAIE_CATALOG_IDLE_RETIREMENT": "1", "GENAIE_WHATSAPP_CACHE_CLEANUP": "1",
                   "GENAIE_CAMPAIGN_TRANSPORT": "rpc-once", "GENAIE_ARCHIVE_IDLE_RETIREMENT": "0"}
        enabled = RELEASE.resolve_settings("archive-trial", current)
        self.assertEqual(enabled, {**current, "GENAIE_ARCHIVE_IDLE_RETIREMENT": "1", "MALLOC_ARENA_MAX": "0"})
        self.assertEqual(RELEASE.resolve_settings("preserve", enabled), enabled)
        report = {**self.report(), **{RELEASE.SETTING_FIELDS[key]: value for key, value in enabled.items()}}
        RELEASE.validate_readiness(report, "new", SHA, "1", {"fixture-promo"}, enabled)
        with self.assertRaisesRegex(ValueError, "runtime settings"):
            RELEASE.validate_readiness({**report, "archiveIdleRetirement": "0"}, "new", SHA, "1", {"fixture-promo"}, enabled)

    def report(self):
        return {"ready": True, "deploymentId": "new", "sourceCommit": SHA,
                "transport": "cli", "catalogIdleRetirement": "0",
                "connectedAccounts": ["default", "ads"], "enabledJobs": ["fixture-promo"]}

    def test_readiness_rejects_wrong_deployment_source_flags_accounts_and_jobs(self):
        RELEASE.validate_readiness(self.report(), "new", SHA, "0", {"fixture-promo"})
        for key, wrong in [("ready", False), ("deploymentId", "old"), ("sourceCommit", "b"*40),
                           ("transport", "rpc"), ("catalogIdleRetirement", "1"),
                           ("connectedAccounts", ["ads"]), ("enabledJobs", [])]:
            report = self.report()
            report[key] = wrong
            with self.subTest(key=key), self.assertRaises(ValueError):
                RELEASE.validate_readiness(report, "new", SHA, "0", {"fixture-promo"})

    def test_release_and_rollback_accept_main_only_but_reject_ads_only(self):
        for connected in [["default"], ["default", "ads"], ["ads"], []]:
            report = {**self.report(), "connectedAccounts": connected,
                      "requiredAccounts": ["default"], "degraded": connected == ["default"]}
            logs = json.dumps({"message": RELEASE.PREFIX + json.dumps(report)})
            with self.subTest(connected=connected), patch.object(RELEASE.subprocess, "run", return_value=
                 subprocess.CompletedProcess(args=[], returncode=0, stdout=logs)):
                if "default" in connected:
                    RELEASE.validate_readiness(report, "new", SHA, "0", {"fixture-promo"})
                    RELEASE.verify_rollback_startup("new")
                else:
                    with self.assertRaises(ValueError):
                        RELEASE.validate_readiness(report, "new", SHA, "0", {"fixture-promo"})
                    with self.assertRaises(RuntimeError):
                        RELEASE.verify_rollback_startup("new")

    def test_paused_required_line_must_match_the_predeployment_snapshot(self):
        report = {**self.report(), "requiredAccounts": ["gfgcfg"], "connectedAccounts": [], "pausedAccounts": ["gfgcfg"]}
        RELEASE.validate_readiness(report, "new", SHA, "0", {"fixture-promo"}, required_accounts={"gfgcfg"}, paused_accounts={"gfgcfg"})
        for change, before in [({}, set()), ({"pausedAccounts": []}, {"gfgcfg"}), ({"connectedAccounts": ["gfgcfg"]}, {"gfgcfg"})]:
            with self.subTest(change=change, before=before), self.assertRaises(ValueError):
                RELEASE.validate_readiness({**report, **change}, "new", SHA, "0", {"fixture-promo"}, required_accounts={"gfgcfg"}, paused_accounts=before)
        logs = json.dumps({"message": RELEASE.PREFIX + json.dumps(report)})
        with patch.object(RELEASE.subprocess, "run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=logs)):
            RELEASE.verify_rollback_startup("new", required_accounts={"gfgcfg"}, paused_accounts={"gfgcfg"})

    def test_pause_snapshot_requires_a_fresh_confirmed_stop_and_never_changes_a_line(self):
        import io
        def response(rows): return io.BytesIO(json.dumps({"accounts": rows}).encode())
        row = {"id": "gfgcfg", "enabled": False, "running": False, "connected": None}
        with patch.object(RELEASE.urllib.request, "urlopen", return_value=response([row])) as read:
            self.assertEqual(RELEASE.paused_required_accounts({"CONSOLE_API_TOKEN": "fixture-only"}, {"gfgcfg"}), {"gfgcfg"})
            self.assertEqual(read.call_args.args[0].get_method(), "GET")
        for rows in [[], [row, row], [{**row, "running": True}], [{**row, "running": None}], [{**row, "connected": True}], [{**row, "enabled": None}], [{**row, "deletionPending": True}], [{**row, "configured": False}]]:
            with self.subTest(rows=rows), patch.object(RELEASE.urllib.request, "urlopen", return_value=response(rows)), self.assertRaises(RuntimeError):
                RELEASE.paused_required_accounts({"CONSOLE_API_TOKEN": "fixture-only"}, {"gfgcfg"})
        with patch.object(RELEASE.urllib.request, "urlopen", return_value=response([{**row, "enabled": True, "running": True, "connected": True}])):
            self.assertEqual(RELEASE.paused_required_accounts({"CONSOLE_API_TOKEN": "fixture-only"}, {"gfgcfg"}), set())

    def test_selected_connected_line_can_replace_intentionally_paused_default(self):
        report = {**self.report(), "requiredAccounts": ["gfgcfg"], "connectedAccounts": ["gfgcfg"]}
        RELEASE.validate_readiness(report, "new", SHA, "0", {"fixture-promo"}, required_accounts={"gfgcfg"})
        for patch_value in ({"connectedAccounts": ["ads"]}, {"requiredAccounts": ["ads"]}):
            with self.subTest(patch_value=patch_value), self.assertRaises(ValueError):
                RELEASE.validate_readiness({**report, **patch_value}, "new", SHA, "0", {"fixture-promo"}, required_accounts={"gfgcfg"})
        logs = json.dumps({"message": RELEASE.PREFIX + json.dumps(report)})
        with patch.object(RELEASE.subprocess, "run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=logs)):
            RELEASE.verify_rollback_startup("new", required_accounts={"gfgcfg"})

    def test_required_account_configuration_is_nonempty_and_validated(self):
        self.assertEqual(RELEASE.gateway_campaigns.required_accounts({}), {"default"})
        self.assertEqual(RELEASE.gateway_campaigns.required_accounts({"GENAIE_RELEASE_REQUIRED_ACCOUNTS": "gfgcfg,ads"}), {"gfgcfg", "ads"})
        for value in ("", " ", ",", "gfgcfg,", "gfgcfg,gfgcfg", "../bad", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RELEASE.gateway_campaigns.required_accounts({"GENAIE_RELEASE_REQUIRED_ACCOUNTS": value})

    def test_legacy_rollback_uses_only_the_explicitly_selected_line(self):
        for listener, accepted in [("[gfgcfg] Listening for WhatsApp inbound messages", True),
                                   ("[ads] Listening for WhatsApp inbound messages", False),
                                   ("Listening for WhatsApp inbound messages", False)]:
            messages = [RELEASE.PREFIX + json.dumps({"deploymentId": "new", "ready": False}), "[gateway] ready", listener]
            logs = "\n".join(json.dumps({"message": message}) for message in messages)
            with self.subTest(listener=listener), patch.object(RELEASE.subprocess, "run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=logs)), \
                 patch.object(RELEASE.time, "monotonic", side_effect=[0, 0, 2]), patch.object(RELEASE.time, "sleep"):
                if accepted:
                    RELEASE.verify_rollback_startup("new", timeout=1, required_accounts={"gfgcfg"})
                else:
                    with self.assertRaises(TimeoutError):
                        RELEASE.verify_rollback_startup("new", timeout=1, required_accounts={"gfgcfg"})

    def test_legacy_rollback_requires_main_identified_listener_and_ready_gateway(self):
        for listener, gateway, accepted in [("[default] Listening for WhatsApp inbound messages", True, True),
                                            ("[ads] Listening for WhatsApp inbound messages", True, False),
                                            ("Listening for WhatsApp inbound messages", True, False),
                                            ("[default] Listening for WhatsApp inbound messages", False, False)]:
            messages = (["[gateway] ready"] if gateway else []) + [listener]
            logs = "\n".join(json.dumps({"message": message}) for message in messages)
            with self.subTest(listener=listener, gateway=gateway), \
                 patch.object(RELEASE.subprocess, "run", return_value=subprocess.CompletedProcess(
                     args=[], returncode=0, stdout=logs)), \
                 patch.object(RELEASE.time, "monotonic", side_effect=[0, 0, 2]), \
                 patch.object(RELEASE.time, "sleep"):
                if accepted:
                    RELEASE.verify_rollback_startup("new", timeout=1)
                else:
                    with self.assertRaises(TimeoutError):
                        RELEASE.verify_rollback_startup("new", timeout=1)

    def test_readiness_rejects_retired_feeds_without_requiring_them(self):
        RELEASE.validate_readiness(self.report(), "new", SHA, "0", {"fixture-promo"})
        for name in ("vacancy-lamp-feed", "hustlers-feed", "job-scout-group-feed",
                     "job-scout-hustlers-feed"):
            report = self.report()
            report["enabledJobs"].append(name)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "retired job feeds"):
                RELEASE.validate_readiness(report, "new", SHA, "0", {"fixture-promo"})

    def test_startup_verification_allows_the_entrypoint_lease_handoff(self):
        # A stale gateway lease can take 330 seconds to expire before startup.
        # Both the new image and exact-image rollback must wait through that.
        for read in [lambda: RELEASE.startup_result("new", SHA, "0", {"fixture-promo"}),
                     lambda: RELEASE.verify_rollback_startup("new")]:
            clock = {"now": 0}
            def wait(seconds): clock["now"] += seconds
            def logs(*args, **kwargs):
                text = json.dumps({"message": RELEASE.PREFIX+json.dumps(self.report())}) if clock["now"] >= 335 else ""
                return subprocess.CompletedProcess(args=[], returncode=0, stdout=text)
            with self.subTest(reader=read), \
                 patch.object(RELEASE.time, "monotonic", side_effect=lambda: clock["now"]), \
                 patch.object(RELEASE.time, "sleep", side_effect=wait), \
                 patch.object(RELEASE.subprocess, "run", side_effect=logs):
                read()
            self.assertGreaterEqual(clock["now"], 335)

    def test_source_archive_excludes_untracked_and_uncommitted_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "source"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "fixture@example.test"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Fixture"], check=True)
            (root / "tracked.txt").write_text("committed")
            subprocess.run(["git", "-C", str(root), "add", "tracked.txt"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "fixture"], check=True)
            sha = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
            (root / "tracked.txt").write_text("unrelated local edit")
            (root / ".env").write_text("fixture-private-data")
            archive = Path(temp) / "archive"
            archive.mkdir()
            RELEASE.archive_commit(root, sha, archive)
            self.assertEqual((archive / "tracked.txt").read_text(), "committed")
            self.assertFalse((archive / ".env").exists())

    def test_rollback_restores_owned_settings_and_exact_previous_image(self):
        calls = []

        def railway(*args, **kwargs):
            calls.append(args)
            if args[0] == "api":
                self.assertIn('"previous"', args[-1])
                return {"data": {"deploymentRedeploy": {"id": "rollback"}}}
            return {}
        with patch.object(RELEASE, "railway", side_effect=railway), patch.object(RELEASE, "verify_rollback_startup"), patch.object(RELEASE, "wait_for", return_value={
            "id": "rollback", "meta": {"imageDigest": "sha256:previous"}}):
            report = RELEASE.restore({"id": "previous", "meta": {"imageDigest": "sha256:previous"}}, {
                "SOURCE_COMMIT": None, "GENAIE_CAMPAIGN_TRANSPORT": "cli", "GENAIE_CATALOG_IDLE_RETIREMENT": "0"})
        self.assertEqual(report["imageDigest"], "sha256:previous")
        self.assertTrue(any(args[:3] == ("variable", "delete", "SOURCE_COMMIT") for args in calls))

    def test_pending_failed_candidate_is_cancelled_by_its_exact_id(self):
        with patch.object(RELEASE, "deployments", side_effect=[
            [{"id": "new", "status": "BUILDING"}], [{"id": "new", "status": "REMOVED"}]]), \
             patch.object(RELEASE, "railway", return_value={"data": {"deploymentCancel": True}}) as railway, \
             patch.object(RELEASE.time, "sleep"):
            RELEASE.cancel_pending("new")
        self.assertIn("deploymentCancel", railway.call_args.args[1])
        self.assertEqual(json.loads(railway.call_args.args[-1]), {"id": "new"})

    def test_missing_previous_digest_stops_before_any_production_mutation(self):
        with patch.object(RELEASE.subprocess, "check_output", side_effect=[SHA+"\n", SHA+"\trefs/heads/main\n"]), \
             patch.object(RELEASE, "deployments", return_value=[{"id": "old", "status": "SUCCESS"}]), \
             patch.object(RELEASE, "railway") as railway:
            with self.assertRaisesRegex(RuntimeError, "image digest"):
                RELEASE.release(ROOT, SHA, "baseline", {})
        railway.assert_not_called()

    def test_wrong_rollback_image_is_not_reported_as_recovered(self):
        with patch.object(RELEASE, "railway", return_value={"data": {"deploymentRedeploy": {"id": "rollback"}}}), \
             patch.object(RELEASE, "wait_for", return_value={"id": "rollback", "meta": {"imageDigest": "other"}}):
            with self.assertRaisesRegex(RuntimeError, "digest"):
                RELEASE.restore({"id": "previous", "meta": {"imageDigest": "expected"}}, {})

    def test_polling_follows_the_requested_deployment_not_the_latest(self):
        with patch.object(RELEASE, "deployments", return_value=[
            {"id": "unrelated", "status": "SUCCESS"}, {"id": "wanted", "status": "CRASHED"}]):
            with self.assertRaisesRegex(RuntimeError, "CRASHED"):
                RELEASE.wait_for("wanted", timeout=1)

    def test_failed_smoke_triggers_rollback_and_does_not_leak_unowned_settings(self):
        previous = {"id": "previous", "status": "SUCCESS", "meta": {"imageDigest": "old"}}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def archive(source, sha, destination):
                (Path(destination) / "deploy").mkdir()

            def railway(*args, **kwargs):
                if args[:2] == ("variable", "list"):
                    return {"SOURCE_COMMIT": "old", "GENAIE_CATALOG_IDLE_RETIREMENT": "1",
                            "GENAIE_HISTORY_IDLE_RETIREMENT": "1", "GENAIE_ARCHIVE_IDLE_RETIREMENT": "1", "MALLOC_ARENA_MAX": "2",
                            "GENAIE_WHATSAPP_CACHE_CLEANUP": "1",
                            "OTHER_SECRET": "fixture-private"}
                if args[0] == "up": return {"deploymentId": "new"}
                return {}

            report = {}
            with patch.object(RELEASE.subprocess, "check_output", side_effect=[SHA+"\n", SHA+"\trefs/heads/main\n"]), \
                 patch.object(RELEASE, "deployments", return_value=[previous]), \
                 patch.object(RELEASE, "archive_commit", side_effect=archive), live(), \
                 patch.object(RELEASE, "railway", side_effect=railway), \
                 patch.object(RELEASE, "wait_for", return_value={"meta": {"imageDigest": "new"}}), \
                 patch.object(RELEASE, "startup_result", side_effect=ValueError("wrong source SHA")), \
                 patch.object(RELEASE, "cancel_pending") as cancel, \
                 patch.object(RELEASE, "restore", return_value={"deploymentId": "rollback"}) as restore:
                with self.assertRaisesRegex(ValueError, "wrong source"):
                    RELEASE.release(root, SHA, "preserve", report)
            cancel.assert_called_once_with("new")
            self.assertEqual(report["status"], "failed")
            self.assertEqual(restore.call_args.args[0]["id"], "previous")
            self.assertEqual(restore.call_args.args[1]["GENAIE_CATALOG_IDLE_RETIREMENT"], "1")
            self.assertEqual(restore.call_args.args[1]["GENAIE_HISTORY_IDLE_RETIREMENT"], "1")
            self.assertEqual(restore.call_args.args[1]["GENAIE_ARCHIVE_IDLE_RETIREMENT"], "1")
            self.assertEqual(restore.call_args.args[1]["MALLOC_ARENA_MAX"], "2")
            self.assertEqual(restore.call_args.args[1]["GENAIE_WHATSAPP_CACHE_CLEANUP"], "1")
            self.assertNotIn("OTHER_SECRET", restore.call_args.args[1])
            self.assertNotIn("fixture-private", json.dumps(report))

    def test_ambiguous_upload_is_flagged_even_if_previous_image_recovers(self):
        previous = {"id": "previous", "status": "SUCCESS", "meta": {"imageDigest": "old"}}
        def archive(source, sha, destination):
            (Path(destination) / "deploy").mkdir()
        def railway(*args, **kwargs):
            if args[0] == "up": raise TimeoutError("upload timed out")
            return {}
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(RELEASE.subprocess, "check_output", side_effect=[SHA+"\n", SHA+"\trefs/heads/main\n"]), \
             patch.object(RELEASE, "deployments", return_value=[previous]), \
             patch.object(RELEASE, "archive_commit", side_effect=archive), live(), \
             patch.object(RELEASE, "railway", side_effect=railway), \
             patch.object(RELEASE, "restore", return_value={"startupVerified": True}):
            report = {}
            with self.assertRaisesRegex(TimeoutError, "upload timed out"):
                RELEASE.release(Path(temp), SHA, "baseline", report)
        self.assertIn("no deployment ID", report["candidateCancellationError"])
        self.assertIn("release:", report["releaseMessage"])
        self.assertEqual(report["status"], "failed")

    def test_superseded_commit_never_mutates_railway(self):
        report = {}
        with patch.object(RELEASE.subprocess, "check_output", side_effect=[SHA+"\n", "b"*40+"\trefs/heads/main\n"]), \
             patch.object(RELEASE, "railway") as railway:
            RELEASE.release(ROOT, SHA, "baseline", report)
        self.assertEqual(report["status"], "superseded")
        railway.assert_not_called()


class ReadinessTests(unittest.TestCase):
    def test_effective_transport_must_be_attested_by_each_connected_socket_owner(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            directory = state / "runtime/whatsapp-recovery"; directory.mkdir(parents=True)
            expected = {"securityProfile": "patched-transport-v2", "baileysVersion": "7.0.2", "libsignalVersion": "6.0.1"}
            for account in ["default", "ads"]:
                (directory / (account + ".json")).write_text(json.dumps({"state": "healthy", "transport": expected}))
            READY.verify_effective_transport(state, ["default", "ads"])
            for value in [None, {**expected, "securityProfile": "retry-mitigation-v1"}, {**expected, "baileysVersion": None}]:
                (directory / "ads.json").write_text(json.dumps({"state": "healthy", "transport": value}))
                with self.subTest(value=value), self.assertRaises(ValueError):
                    READY.verify_effective_transport(state, ["default", "ads"])
            READY.verify_effective_transport(state, [])

    def test_paused_required_lines_are_verified_stopped_without_connecting(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp); (state / "state").mkdir()
            (state / "openclaw.json").write_text(json.dumps({"channels": {"whatsapp": {"accounts": {"gfgcfg": {"enabled": False}}}}}))
            marker = state / "marker"; marker.write_text(f"Source commit: {SHA}\n")
            with closing(sqlite3.connect(state / "state/openclaw.sqlite")) as database:
                database.execute("CREATE TABLE cron_jobs(name TEXT, enabled INTEGER)")
            env = {"GENAIE_RELEASE_REQUIRED_ACCOUNTS": "gfgcfg", "RAILWAY_DEPLOYMENT_ID": "new"}
            row = {"accountId": "gfgcfg", "running": False, "connected": False}
            report = READY.inspect(state, marker, {"channelAccounts": {"whatsapp": [row]}}, env)
            self.assertTrue(report["ready"]); self.assertEqual(report["pausedAccounts"], ["gfgcfg"])
            self.assertEqual(report["connectedAccounts"], [])
            RELEASE.validate_readiness(report, "new", SHA, "0", set(), required_accounts={"gfgcfg"}, paused_accounts={"gfgcfg"})
            for rows in [[], [{**row, "running": True}], [{**row, "running": None}], [{**row, "connected": True}]]:
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    READY.inspect(state, marker, {"channelAccounts": {"whatsapp": rows}}, env)

    def test_report_has_provenance_and_job_names_without_private_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            (state / "state").mkdir()
            (state / "openclaw.json").write_text(json.dumps({"channels": {"whatsapp": {
                "accounts": {"default": {}, "ads": {}}}}, "bindings": [{"private": "fixture-private"}]}))
            marker = state / "marker"
            marker.write_text(f"Source commit: {SHA}\n")
            with closing(sqlite3.connect(state / "state/openclaw.sqlite")) as database:
                database.execute("CREATE TABLE cron_jobs(name TEXT, enabled INTEGER)")
                database.executemany("INSERT INTO cron_jobs VALUES (?,?)", [("fixture-promo", 1), ("private-job", 1),
                    ("console-entry-demo-first-run", 1), ("console-entry-demo-paused", 0)])
                database.commit()
            channels = {"channelAccounts": {"whatsapp": [{"accountId": key, "connected": True}
                                                        for key in ["default", "ads"]]}}
            report = READY.inspect(state, marker, channels, {"RAILWAY_DEPLOYMENT_ID": "new",
                                                           "GENAIE_WHATSAPP_CACHE_CLEANUP": "1"})
            self.assertEqual(report["sourceCommit"], SHA)
            self.assertEqual(report["whatsappCacheCleanup"], "1")
            self.assertEqual(report["enabledJobs"], ["console-entry-demo-first-run", "fixture-promo"])
            self.assertNotIn("fixture-private", json.dumps(report))
            channels["channelAccounts"]["whatsapp"].pop()
            report = READY.inspect(state, marker, channels, {})
            self.assertTrue(report["ready"])
            self.assertTrue(report["degraded"])
            self.assertEqual(report["requiredAccounts"], ["default"])
            self.assertEqual(report["expectedAccounts"], ["ads", "default"])
            self.assertEqual(report["connectedAccounts"], ["default"])
            self.assertEqual(report["disconnectedAccounts"], ["ads"])
            channels["channelAccounts"]["whatsapp"] = [{"accountId": "ads", "connected": True}]
            with self.assertRaises(ValueError):
                READY.inspect(state, marker, channels, {})
            channels["channelAccounts"]["whatsapp"] = [{"accountId": "default", "connected": True}]
            config = json.loads((state / "openclaw.json").read_text())
            config["channels"]["whatsapp"]["accounts"]["default"]["enabled"] = False
            (state / "openclaw.json").write_text(json.dumps(config))
            with self.assertRaises(ValueError):
                READY.inspect(state, marker, channels, {})
            config["channels"]["whatsapp"]["accounts"]["gfgcfg"] = {"enabled": True}
            (state / "openclaw.json").write_text(json.dumps(config))
            channels["channelAccounts"]["whatsapp"] = [{"accountId": "gfgcfg", "connected": True}]
            environment = {"GENAIE_RELEASE_REQUIRED_ACCOUNTS": "gfgcfg"}
            report = READY.inspect(state, marker, channels, environment)
            self.assertEqual(report["requiredAccounts"], ["gfgcfg"])
            self.assertEqual(report["connectedAccounts"], ["gfgcfg"])
            self.assertNotIn("default", report["expectedAccounts"])
            self.assertFalse(json.loads((state / "openclaw.json").read_text())["channels"]["whatsapp"]["accounts"]["default"]["enabled"])
            channels["channelAccounts"]["whatsapp"] = [{"accountId": "ads", "connected": True}]
            with self.assertRaises(ValueError):
                READY.inspect(state, marker, channels, environment)


if __name__ == "__main__":
    unittest.main()
