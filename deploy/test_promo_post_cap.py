"""A group's cap is a number of POSTS, and it holds at the send.

The rotation plans a day from the config as a run read it (see
deploy/test_promo_caps.py). These tests drive the real engine instead, and pin
the two halves of the promise a group's number makes:

* a campaign posts only on its own turn, whatever time of day it runs -- so the
  schedule cannot take a group's posts by being early; and
* the post ledger has the last word at the moment of sending, so a group cannot
  be pushed past its number by a run that planned the day before someone else
  filled it.

A post that then does not happen -- no permission, a hard failure -- gives its
place back, because the group did not get an ad.

unittest-style so deploy/ci-check.sh, which runs each test file with plain
``python3``, executes them.
"""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (str(ROOT / "workspace/lib"), str(ROOT / "deploy")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import campaign_deletion  # noqa: E402
import promo_broadcast as pb  # noqa: E402
import promo_caps as pc  # noqa: E402
import promo_fixture  # noqa: E402
import promo_posts as pp  # noqa: E402

DAY = date(2026, 11, 6)
JID = "120363000000000001@g.us"
JID_B = "120363000000000002@g.us"
PROMOS = ("alpha", "beta", "gamma")
OK = (True, '{"messageId":"m"}')
ENTRIES = ("primary", "evening", "late")


def entry(time):
    return {"cron": "0 %d * * *" % time, "timezone": "Africa/Harare",
            "paused": False, "deleted": False, "skipDates": []}


def source_for(promos=PROMOS, *, daily_cap=1, caps_enabled=True, groups=(JID,),
               entries=None):
    """A group every campaign targets, with a cap of its own.

    promo_fixture.config_for builds a single-campaign config; a post cap is only
    interesting when several runs want the same group, so the membership is
    assembled here from the same campaign documents. ``entries`` names the
    schedule entries every campaign runs, which is how one campaign comes to ask
    a group for more than one post a day."""
    numbers = {"default": promo_fixture.LINES["default"]}
    documents = {}
    for promo in promos:
        document = promo_fixture.campaign(promo, "09:07")
        if entries:
            document["scheduleEntries"] = {key: entry(8 + index)
                                           for index, key in enumerate(entries)}
        documents[promo] = document
    membership = {
        "version": 1,
        "defaults": {"activity": "normal", "caps_enabled": caps_enabled,
                     "contact_account": "default",
                     "accounts": {line: {"number": number}
                                  for line, number in numbers.items()},
                     "bands": {"normal": [1, 3]}},
        "promos": documents,
        "groups": {jid: {"name": None, "status": "active", "activity": "normal",
                         "daily_cap": daily_cap, "promos": list(promos)}
                   for jid in groups},
    }
    return {
        "source": "firestore", "mode": "firestore",
        "doc": {"groups": list(groups), "accounts": {}, "account_numbers": numbers,
                "contact_account": "default"},
        "membership": membership,
        "switches": {promo: True for promo in promos},
        "storeSwitches": {promo: True for promo in promos},
        "cronSwitches": {promo: True for promo in promos},
        "enabled": True, "deleted": [],
        "report": {"quarantined": {}, "warnings": [], "campaigns": {}},
        "notes": [],
    }


class PostCapTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.image = self.tmp / "ad.png"
        self.image.write_bytes(b"img")

        self.ledger = str(self.tmp / "posts")
        saved_dir = pp.POSTS_DIR
        pp.POSTS_DIR = self.ledger
        self.addCleanup(lambda: setattr(pp, "POSTS_DIR", saved_dir))

        self.sent = []
        self.result = lambda jid: OK
        saved_send = pb.send_ad
        pb.send_ad = lambda target, text, image, account=None: (
            self.sent.append(target) or self.result(target))
        self.addCleanup(lambda: setattr(pb, "send_ad", saved_send))

        # The engine re-reads the campaign from the store to be sure it has not
        # been deleted under the run; this fixture has no store behind it.
        saved_live = campaign_deletion.live_campaign
        campaign_deletion.live_campaign = (
            lambda slug: self.source["membership"]["promos"][slug])
        self.addCleanup(lambda: setattr(campaign_deletion, "live_campaign", saved_live))

        self.source = source_for()
        self.out = ""

    def run_promo(self, promo, *, entry=None):
        """One real run of ``promo``, with its own state file."""
        from roster_test_support import memberships
        memberships(self.tmp, self.source["membership"])
        self.source["rosterEnv"] = {"OPENCLAW_STATE_DIR": str(self.tmp)}
        environment = {} if entry is None else {"GENAIE_SCHEDULE_ENTRY": entry}
        out, err = io.StringIO(), io.StringIO()
        was = dict(os.environ)
        os.environ.update(environment)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = pb.broadcast(
                    text="Ad {bot_number}", image=str(self.image),
                    state_file=str(self.tmp / ("state-%s.json" % promo)),
                    promo_name=promo + "-promo", argv=[], send_delay=0,
                    start_jitter=0, sleep=lambda s: None,
                    account_status=lambda accounts: {a: True for a in accounts},
                    resolve_config=lambda *a, **k: self.source,
                    run_day=DAY, cap_day=DAY)
        finally:
            os.environ.clear()
            os.environ.update(was)
        self.out = out.getvalue() + err.getvalue()
        return rc

    def whose_turn(self):
        """The campaign today's rotation gives this group's post to."""
        allowed = pc.plan(self.source["membership"], [JID], day=DAY, refs={},
                          history={}, posts={},
                          occurrences={promo: ["primary"] for promo in PROMOS},
                          )[JID]["allowed"]
        self.assertEqual(len(allowed), 1, "fixture: a cap of one post")
        return pc.slot_parts(allowed[0])[0]

    def posts(self):
        return pp.counts(DAY, directory=self.ledger).get(JID, {"posts": 0, "by": {}})

    # -- whose turn it is -----------------------------------------------------

    def test_only_the_campaign_whose_turn_it_is_posts(self):
        turn = self.whose_turn()
        for promo in PROMOS:
            self.run_promo(promo)
        self.assertEqual(self.sent, [JID])
        self.assertEqual(self.posts(), {"posts": 1, "by": {turn + ":primary": 1}})

    def test_running_first_does_not_take_a_group_out_of_turn(self):
        """The whole point of keeping the rotation: an early cron must not be
        able to spend a group's post on itself."""
        turn = self.whose_turn()
        early = next(promo for promo in PROMOS if promo != turn)
        self.run_promo(early)
        self.assertEqual(self.sent, [], "%s posted out of turn" % early)
        self.assertEqual(self.posts()["posts"], 0)
        self.run_promo(turn)
        self.assertEqual(self.sent, [JID])

    def test_a_campaign_out_of_turn_says_so(self):
        early = next(promo for promo in PROMOS if promo != self.whose_turn())
        self.run_promo(early)
        self.assertIn("no post left for %s:primary" % early, self.out)
        self.assertIn("today's posts go to", self.out)

    # -- the ledger has the last word ----------------------------------------

    def test_a_group_already_full_is_dropped_before_the_run_starts(self):
        """Somebody else filled the group before this run began."""
        turn = self.whose_turn()
        pp.reserve(DAY, JID, 1, "noon:primary", directory=self.ledger)
        self.assertEqual(self.run_promo(turn), 0)
        self.assertEqual(self.sent, [], "the group had already had its ad")
        self.assertIn("no post left for %s:primary" % turn, self.out)
        self.assertIn("cap 1, 1 used", self.out)
        self.assertEqual(self.posts()["posts"], 1)

    def test_the_ledger_stops_a_post_the_rotation_had_allowed(self):
        """Filled DURING the run, between the plan and this group's send: an
        overlapping cron, or a schedule entry added at noon. The run-start
        filter cannot know, so the ledger is what says no."""
        self.source = source_for(promos=("alpha",), daily_cap=1,
                                 groups=(JID, JID_B))

        def send(target, text, image, account=None):
            self.sent.append(target)
            if target == JID:
                pp.reserve(DAY, JID_B, 1, "noon:primary", directory=self.ledger)
            return OK

        pb.send_ad = send
        self.assertEqual(self.run_promo("alpha"), 0)
        self.assertEqual(self.sent, [JID], "the second group filled up mid-run")
        self.assertIn("has had its 1 posts today", self.out)
        self.assertIn("capped 1", self.out)

    def test_two_campaigns_fill_a_cap_of_two(self):
        self.source = source_for(daily_cap=2)
        for promo in PROMOS:
            self.run_promo(promo)
        self.assertEqual(self.sent, [JID, JID])
        posted = self.posts()
        self.assertEqual(posted["posts"], 2)
        self.assertEqual(sum(posted["by"].values()), 2)
        self.assertEqual(len(posted["by"]), 2, "two different campaigns posted")

    def test_one_campaign_can_take_both_of_a_groups_posts(self):
        """Two schedule entries, two posts: the cap counts ads, not campaigns."""
        self.source = source_for(promos=("alpha",), daily_cap=2,
                                 entries=("primary", "evening"))
        for key in ("primary", "evening"):
            self.run_promo("alpha", entry=key)
        self.assertEqual(self.sent, [JID, JID])
        self.assertEqual(self.posts(),
                         {"posts": 2, "by": {"alpha:primary": 1, "alpha:evening": 1}})

    def test_a_third_entry_is_refused_by_the_cap(self):
        self.source = source_for(promos=("alpha",), daily_cap=2, entries=ENTRIES)
        for key in ENTRIES:
            self.run_promo("alpha", entry=key)
        self.assertEqual(len(self.sent), 2, "a cap of 2 is two ads")
        self.assertEqual(self.posts()["posts"], 2)

    # -- a post that did not happen ------------------------------------------

    def test_a_failed_send_gives_its_post_back(self):
        turn = self.whose_turn()
        self.result = lambda jid: (False, "boom")
        self.assertEqual(self.run_promo(turn), 1)
        self.assertEqual(self.sent, [JID])
        self.assertEqual(self.posts()["posts"], 0,
                         "a group that got no ad has not used its post")

    def test_a_group_the_bot_cannot_post_in_gives_its_post_back(self):
        turn = self.whose_turn()
        self.result = lambda jid: (False, "forbidden: only admins can send")
        self.assertEqual(self.run_promo(turn), 0, "an admins-only group is not a failure")
        self.assertEqual(self.posts()["posts"], 0)

    def test_a_delivered_post_keeps_its_place(self):
        self.run_promo(self.whose_turn())
        self.assertEqual(self.posts()["posts"], 1)

    # -- caps off -------------------------------------------------------------

    def test_with_caps_off_nothing_is_counted_and_everyone_posts(self):
        self.source = source_for(caps_enabled=False)
        for promo in PROMOS:
            self.run_promo(promo)
        self.assertEqual(self.sent, [JID, JID, JID])
        self.assertEqual(pp.counts(DAY, directory=self.ledger), {})
        self.assertFalse(os.path.exists(self.ledger),
                         "caps off must not start writing a ledger")


if __name__ == "__main__":
    unittest.main()
