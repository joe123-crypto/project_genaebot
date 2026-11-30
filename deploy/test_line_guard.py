"""Per-line guard: send window, daily budget, one sender per line, holds.

The default line was refused by WhatsApp (403) on 2026-11-29 after a week of
500+ ads a day, posting through the night and through repeated reconnects.
These tests pin the limits that now hold whatever the campaigns ask for.

unittest-style so deploy/ci-check.sh, which runs each test file with plain
``python3``, executes them.
"""

import datetime
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (str(ROOT / "workspace/lib"), str(ROOT / "deploy")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
import line_guard as lg  # noqa: E402
import promo_broadcast as pb  # noqa: E402
import promo_fixture  # noqa: E402

UTC = datetime.timezone.utc
# 10:00 in Harare (UTC+2).
MORNING = datetime.datetime(2026, 11, 30, 8, 0, tzinfo=UTC).timestamp()
DAY = datetime.date(2026, 11, 30)
OK = (True, '{"messageId":"m"}')


class Clock:
    def __init__(self, at):
        self.at = at
        self.slept = []

    def __call__(self):
        return self.at

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.at += seconds


class FixedRng:
    def uniform(self, lo, hi):
        return lo


class GuardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.clock = Clock(MORNING)
        self.env = {}

    def tearDown(self):
        self._tmp.cleanup()

    def guard(self, **env):
        self.env.update(env)
        return lg.Guard(str(self.root), env=self.env, now=self.clock,
                        sleep=self.clock.sleep, rng=FixedRng())

    def journal(self, *records):
        directory = self.root / "runtime" / "whatsapp-health"
        directory.mkdir(parents=True, exist_ok=True)
        for record in records:
            at = datetime.datetime.fromtimestamp(record.pop("at"), UTC)
            record.setdefault("accountId", "default")
            record.setdefault("planned", False)
            record["timestamp"] = at.isoformat().replace("+00:00", "Z")
            with open(directory / ("events-%s.jsonl" % at.date().isoformat()), "a") as f:
                f.write(json.dumps(record) + "\n")


class WindowTests(GuardTestCase):
    def test_open_in_the_day_closed_at_night(self):
        guard = self.guard()
        self.assertIsNone(guard.window_closed())
        # 23:30 UTC is 01:30 in Harare: the hours the default line was posting.
        self.clock.at = datetime.datetime(2026, 11, 29, 23, 30, tzinfo=UTC).timestamp()
        self.assertIn("outside the send window", guard.window_closed())
        # 07:29 Harare is still closed, 07:30 is open, 20:00 is closed.
        for hhmm, closed in (((5, 29), True), ((5, 30), False), ((17, 59), False), ((18, 0), True)):
            self.clock.at = datetime.datetime(2026, 11, 30, *hhmm, tzinfo=UTC).timestamp()
            self.assertEqual(bool(guard.window_closed()), closed, hhmm)

    def test_window_is_configurable_and_can_be_switched_off(self):
        self.clock.at = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=UTC).timestamp()  # 06:00 CAT
        self.assertIsNone(self.guard(PROMO_SEND_WINDOW="06:00-18:00").window_closed())
        self.assertIsNone(self.guard(PROMO_SEND_WINDOW="off").window_closed())
        # A malformed value falls back to the default rather than to no window.
        err = io.StringIO()
        with redirect_stderr(err):
            guard = self.guard(PROMO_SEND_WINDOW="all day")
        self.assertIn("ignoring PROMO_SEND_WINDOW", err.getvalue())
        self.assertIsNotNone(guard.window_closed())

    def test_parse_window(self):
        self.assertEqual(lg.parse_window("07:30-20:00"), ((7, 30), (20, 0)))
        self.assertIsNone(lg.parse_window("off"))
        for bad in ("20:00-07:30", "7-20", "25:00-26:00", ""):
            with self.assertRaises(ValueError, msg=bad):
                lg.parse_window(bad)


class BudgetTests(GuardTestCase):
    def test_budget_is_shared_by_every_campaign_on_the_line(self):
        guard = self.guard(PROMO_LINE_DAILY_BUDGET="3")
        self.assertEqual(guard.reserve(DAY, "ads", "a:primary"), (True, None))
        self.assertEqual(guard.reserve(DAY, "ads", "b:primary"), (True, None))
        self.assertEqual(guard.reserve(DAY, "ads", "a:evening"), (True, None))
        granted, why = guard.reserve(DAY, "ads", "c:primary")
        self.assertFalse(granted)
        self.assertIn("used its 3 posts", why)
        # Another line has its own count, and tomorrow starts again.
        self.assertTrue(guard.reserve(DAY, "default", "a:primary")[0])
        self.assertTrue(guard.reserve(DAY + datetime.timedelta(days=1), "ads", "a:primary")[0])

    def test_release_gives_a_post_back(self):
        guard = self.guard(PROMO_LINE_DAILY_BUDGET="1")
        self.assertTrue(guard.reserve(DAY, "ads", "a:primary")[0])
        guard.release(DAY, "ads", "a:primary")
        self.assertEqual(guard.sent_today(DAY, "ads"), 0)
        self.assertTrue(guard.reserve(DAY, "ads", "a:primary")[0])

    def test_per_account_override_zero_pauses_off_unlimits(self):
        guard = self.guard(PROMO_LINE_DAILY_BUDGET="5", PROMO_LINE_DAILY_BUDGET_ADS="0")
        self.assertEqual(guard.budget("ads"), 0)
        self.assertFalse(guard.reserve(DAY, "ads", "a:primary")[0])
        self.assertEqual(guard.budget("default"), 5)
        self.assertIsNone(self.guard(PROMO_LINE_DAILY_BUDGET="off").budget("default"))
        self.assertEqual(lg.Guard(str(self.root), env={}).budget("default"), lg.DEFAULT_DAILY_BUDGET)

    def test_an_unreadable_count_fails_closed(self):
        guard = self.guard()
        path = self.root / "runtime" / "promo-lines" / "sends" / "2026-11-30.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json")
        granted, why = guard.reserve(DAY, "ads", "a:primary")
        self.assertFalse(granted)
        self.assertIn("not sending", why)


class HoldTests(GuardTestCase):
    def test_hold_blocks_until_it_expires_and_a_longer_one_stands(self):
        guard = self.guard()
        with redirect_stderr(io.StringIO()):
            guard.hold("ads", 3600, "rate-overlimit")
            guard.hold("ads", 60, "shorter")
        self.assertIn("rate-overlimit", guard.blocked("ads"))
        self.assertIsNone(guard.blocked("default"))
        self.clock.at += 3601
        self.assertIsNone(guard.blocked("ads"))

    def test_clear_lifts_a_hold(self):
        guard = self.guard()
        with redirect_stderr(io.StringIO()):
            guard.hold("ads", 3600, "x")
        guard.clear("ads")
        self.assertIsNone(guard.blocked("ads"))

    def test_an_unreadable_hold_file_blocks(self):
        guard = self.guard()
        path = self.root / "runtime" / "promo-lines" / "holds" / "ads.json"
        path.parent.mkdir(parents=True)
        path.write_text("[")
        self.assertIn("unreadable", guard.blocked("ads"))


class HealthTests(GuardTestCase):
    def test_a_refused_line_is_held_for_two_days(self):
        # 2026-11-29 17:34 UTC: 503, then 403 on every reconnect.
        self.journal({"at": MORNING - 3600, "event": "disconnected", "statusCode": 503, "reason": "transport"},
                     {"at": MORNING - 3500, "event": "setup_failure", "statusCode": 403, "reason": "transport"})
        guard = self.guard()
        with redirect_stderr(io.StringIO()):
            why = guard.blocked("default")
        self.assertIn("WhatsApp refused the line (status 403", why)
        self.assertIsNone(guard.blocked("ads"))
        self.clock.at += lg.REFUSED_HOLD_SECONDS
        self.assertIsNone(guard.blocked("default"))

    def test_clearing_forgets_the_events_that_caused_the_hold(self):
        self.journal({"at": MORNING - 60, "event": "setup_failure", "statusCode": 403})
        guard = self.guard()
        with redirect_stderr(io.StringIO()):
            self.assertIsNotNone(guard.blocked("default"))
        guard.clear("default")
        self.assertIsNone(guard.blocked("default"))

    def test_a_flapping_line_is_rested(self):
        drops = [{"at": MORNING - 50 * 60 + i * 600, "event": "disconnected", "statusCode": 428}
                 for i in range(lg.FLAP_COUNT)]
        self.journal(*drops[:-1])
        guard = self.guard()
        self.assertIsNone(guard.blocked("default"))
        self.journal(drops[-1])
        with redirect_stderr(io.StringIO()):
            self.assertIn("connection drops in the last hour", guard.blocked("default"))

    def test_planned_stops_and_old_drops_do_not_count(self):
        self.journal(*[{"at": MORNING - 120 - i, "event": "disconnected", "statusCode": 503,
                        "planned": True} for i in range(6)])
        self.journal(*[{"at": MORNING - 7200 - i, "event": "disconnected", "statusCode": 503}
                       for i in range(6)])
        self.assertIsNone(self.guard().blocked("default"))

    def test_quiet_after_a_restart_but_not_after_a_watchdog_reconnect(self):
        restart = MORNING - 20 * 60
        self.journal({"at": MORNING - 5 * 3600, "event": "connected", "runId": "old"},
                     {"at": restart, "event": "connected", "runId": "new"})
        guard = self.guard()
        self.assertIn("reconnected after a gateway restart", guard.blocked("default"))
        self.clock.at = restart + lg.RESTART_QUIET_SECONDS + 1
        # A watchdog reconnect later in the same run is not a restart.
        self.journal({"at": self.clock.at - 60, "event": "connected", "runId": "new"})
        self.assertIsNone(guard.blocked("default"))


class WarmupTests(GuardTestCase):
    """A line WhatsApp refused comes back at 0, 0, 0, 10, 20, 40, then normal."""

    REFUSED = datetime.datetime(2026, 11, 29, 17, 34, tzinfo=UTC).timestamp()

    def test_no_refusal_no_warmup(self):
        self.journal({"at": MORNING - 3600, "event": "connected", "runId": "r"})
        guard = self.guard()
        self.assertEqual(guard.warmup("default"), (None, None))
        self.assertEqual(guard.budget("default"), lg.DEFAULT_DAILY_BUDGET)

    def test_refused_and_not_back_is_zero(self):
        self.journal({"at": self.REFUSED, "event": "setup_failure", "statusCode": 403})
        guard = self.guard()
        self.assertEqual(guard.budget("default"), 0)
        self.assertIn("not reconnected", guard.warmup("default")[1])
        self.assertEqual(guard.budget("ads"), lg.DEFAULT_DAILY_BUDGET)

    def test_the_ramp_counts_days_from_the_reconnect(self):
        back = datetime.datetime(2026, 12, 2, 7, 0, tzinfo=UTC).timestamp()  # 09:00 CAT
        self.journal({"at": self.REFUSED, "event": "setup_failure", "statusCode": 403},
                     {"at": back, "event": "connected", "runId": "relinked"})
        guard = self.guard()
        seen = []
        for day in range(8):
            self.clock.at = back + day * 86400 + 3 * 3600
            seen.append(guard.budget("default"))
        self.assertEqual(seen, [0, 0, 0, 10, 20, 40, 60, 60])

    def test_a_lower_global_budget_still_wins_and_a_line_setting_overrides(self):
        back = MORNING - 4 * 86400
        self.journal({"at": back - 3600, "event": "disconnected", "statusCode": 401},
                     {"at": back, "event": "connected", "runId": "r"})
        self.assertEqual(self.guard(PROMO_LINE_DAILY_BUDGET="15").budget("default"), 15)
        self.assertEqual(self.guard(PROMO_LINE_DAILY_BUDGET_DEFAULT="50").budget("default"), 50)

    def test_planned_stops_are_not_refusals(self):
        self.journal({"at": MORNING - 3600, "event": "disconnected", "statusCode": 401,
                      "planned": True})
        self.assertEqual(self.guard().warmup("default"), (None, None))


class TurnTests(GuardTestCase):
    def test_posts_from_one_line_are_spaced_across_runs(self):
        guard = self.guard()
        with guard.turn("ads") as ok:
            self.assertTrue(ok)
        self.assertEqual(self.clock.slept, [])
        self.clock.at += 10
        with guard.turn("ads") as ok:
            self.assertTrue(ok)
        # FixedRng draws the lower bound: 45 s since the last post.
        self.assertEqual(self.clock.slept, [35.0])
        # Another line isn't held back.
        with guard.turn("default") as ok:
            self.assertTrue(ok)
        self.assertEqual(self.clock.slept, [35.0])

    def test_a_busy_line_defers_after_the_wait(self):
        guard = self.guard(PROMO_LINE_TURN_WAIT_SECONDS="4")
        other = self.guard(PROMO_LINE_TURN_WAIT_SECONDS="4")
        with guard.turn("ads") as first:
            self.assertTrue(first)
            with redirect_stderr(io.StringIO()):
                with other.turn("ads") as second:
                    self.assertFalse(second)


class SwitchTests(unittest.TestCase):
    def test_on_for_railway_and_by_switch_off_elsewhere(self):
        self.assertIsInstance(lg.default_guard(env={}), lg.NoGuard)
        self.assertIsInstance(lg.default_guard(env={"RAILWAY_DEPLOYMENT_ID": "d"}), lg.Guard)
        self.assertIsInstance(lg.default_guard(env={"PROMO_LINE_GUARD": "on"}), lg.Guard)
        self.assertIsInstance(lg.default_guard(env={"RAILWAY_DEPLOYMENT_ID": "d",
                                                    "PROMO_LINE_GUARD": "off"}), lg.NoGuard)


class BroadcastTests(GuardTestCase):
    """The send loop asks the guard before every post."""

    def setUp(self):
        super().setUp()
        self.image = self.root / "ad.png"
        self.image.write_bytes(b"img")
        self.sent = []
        self._saved_send = pb.send_ad
        pb.send_ad = self._fake_send
        self.result = lambda jid: OK
        self.addCleanup(lambda: setattr(pb, "send_ad", self._saved_send))

    def _fake_send(self, target, text, image, account=None):
        self.sent.append(target)
        return self.result(target)

    def _run(self, groups, guard, state="state.json"):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = pb.broadcast(text="hi", image=str(self.image), state_file=str(self.root / state),
                              promo_name="alpha-promo", argv=[], sleep=self.clock.sleep,
                              resolve_config=promo_fixture.resolver_for(groups),
                              account_status=lambda accounts: {a: True for a in accounts},
                              cron_timeout=None, start_jitter=0, caps=None, guard=guard,
                              run_day=DAY, cap_day=DAY)
        self.stderr = err.getvalue()
        return rc

    def test_nothing_goes_out_at_night(self):
        self.clock.at = datetime.datetime(2026, 11, 29, 23, 0, tzinfo=UTC).timestamp()
        self.assertEqual(self._run(["1@g.us", "2@g.us"], self.guard()), 0)
        self.assertEqual(self.sent, [])
        self.assertIn("DEFERRED 2 targets: outside the send window", self.stderr)

    def test_the_line_budget_stops_the_run(self):
        groups = ["%d@g.us" % i for i in range(1, 6)]
        self.assertEqual(self._run(groups, self.guard(PROMO_LINE_DAILY_BUDGET="2")), 0)
        self.assertEqual(self.sent, ["1@g.us", "2@g.us"])
        self.assertIn("used its 2 posts", self.stderr)
        # A second campaign on the same line gets nothing more today.
        self.sent.clear()
        self._run(groups, self.guard(), state="other.json")
        self.assertEqual(self.sent, [])

    def test_a_held_line_sends_nothing(self):
        guard = self.guard()
        with redirect_stderr(io.StringIO()):
            guard.hold("default", 3600, "checking the phone")
        self.assertEqual(self._run(["1@g.us"], guard), 0)
        self.assertEqual(self.sent, [])
        self.assertIn("checking the phone", self.stderr)

    def test_a_rate_limit_holds_the_line_for_later_runs(self):
        guard = self.guard()
        self.result = lambda jid: (False, "OutboundDeliveryError: rate-overlimit")
        self.assertEqual(self._run(["1@g.us", "2@g.us"], guard), 1)
        self.assertEqual(self.sent, ["1@g.us"])
        self.assertEqual(guard.sent_today(DAY, "default"), 0)
        self.sent.clear()
        self.result = lambda jid: OK
        self._run(["3@g.us"], guard, state="later.json")
        self.assertEqual(self.sent, [])
        self.assertIn("WhatsApp limited a send", self.stderr)

    def test_failed_sends_give_the_post_back(self):
        guard = self.guard()
        self.result = lambda jid: (False, "SEND boom") if jid == "1@g.us" else OK
        self._run(["1@g.us", "2@g.us"], guard)
        self.assertEqual(guard.sent_today(DAY, "default"), 1)

    def test_the_window_closing_mid_run_stops_it(self):
        self.clock.at = datetime.datetime(2026, 11, 30, 17, 58, tzinfo=UTC).timestamp()  # 19:58 CAT
        groups = ["%d@g.us" % i for i in range(1, 6)]
        self._run(groups, self.guard())
        # Gaps are drawn at the 20 s lower bound and the turn at 45 s: 19:58,
        # 19:59 sent; the run stops when 20:00 arrives.
        self.assertLess(len(self.sent), len(groups))
        self.assertIn("stopping, outside the send window", self.stderr)


if __name__ == "__main__":
    unittest.main()
