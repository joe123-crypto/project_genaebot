"""Per-group daily ad caps and the rotation that allocates them
(workspace/lib/promo_caps.py).

A group in six campaigns used to take six ads a day whatever its appetite. Now
each group has a daily allowance of POSTS -- the operator's activity tier sets
the band, the ad-reply counters the bot already records move the cap inside it --
and when the allowance is smaller than the posts its campaigns have scheduled, a
rotation decides whose turn it is.

The rotation deals in SLOTS, ``"<campaign>:<entry>"``, one per scheduled run, so
a campaign running two entries asks a group for two of its posts.

The properties that matter most are pinned here:

* the rotation is a PURE function of (day, jid, slot set, cap), so all seven
  crons reach the same answer in separate processes with no shared state -- which
  is what makes this safe given json_store is last-writer-wins;
* over one full cycle every slot gets exactly ``cap`` turns, so no campaign
  starves on a heavily-targeted group; and
* a campaign posting once a day keeps exactly the turns it had when the cap
  counted campaigns, so moving to posts reshuffles nobody's day
  (:class:`NoReshuffleTests`).

unittest-style so deploy/ci-check.sh, which runs each test file with plain
``python3``, executes them.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB_DIR = ROOT / "workspace/lib"
PLUGIN_AD_REFS = ROOT / "workspace/plugins/public-service-gate/lib/ad-refs.js"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

import promo_broadcast as pb  # noqa: E402
import promo_caps as pc  # noqa: E402
import promo_posts  # noqa: E402
import promo_membership as pm  # noqa: E402

DAY = date(2026, 10, 15)


def single_entry_slots(promos):
    """Each campaign posting once a day: one slot each, which is what every
    campaign amounts to before schedule entries are involved."""
    return pc.slots_for({promo: [pc.DEFAULT_ENTRY] for promo in promos}, list(promos))


def promos_in(info):
    """The campaigns a plan entry's slots name, for the assertions that are about
    which campaigns post rather than which individual posts do."""
    return [pc.slot_parts(token)[0] for token in (info["allowed"] or [])]


def allowed_promos(jid, promos, cap, day=None, rotate=True):
    """The campaigns :func:`promo_caps.allowed_slots` picks when each one posts
    once a day.

    The fairness properties below are campaign-level, and a campaign with one
    entry is exactly one slot, so they are the same assertions over the new API.
    Slot-level behaviour has tests of its own."""
    return [pc.slot_parts(token)[0]
            for token in pc.allowed_slots(jid, single_entry_slots(promos), cap,
                                          day=day, rotate=rotate)]


def membership(groups, caps_enabled=True, bands=None, promos=("a", "b", "c", "d"),
               rotation_enabled=None):
    defaults = {
        "activity": "normal",
        "caps_enabled": caps_enabled,
        "bands": bands or {"busy": [6, 10], "normal": [4, 6], "quiet": [1, 3]},
    }
    # Left out entirely by default, which is the shape of every config written
    # before the switch existed -- so the suite's other tests also pin that an
    # absent key still rotates.
    if rotation_enabled is not None:
        defaults["rotation_enabled"] = rotation_enabled
    return {
        "version": 1,
        "defaults": defaults,
        "promos": dict((p, {}) for p in promos),
        "groups": groups,
    }


class SlotTests(unittest.TestCase):
    """The rotation deals in posts, so a campaign's schedule entries each take a
    turn of their own."""

    JID = "120363292471414376@g.us"

    def test_slots_for_names_one_slot_per_scheduled_run(self):
        self.assertEqual(
            pc.slots_for({"cv": ["primary", "evening"], "bh": ["primary"]},
                         ["cv", "bh"]),
            ["cv:primary", "cv:evening", "bh:primary"])

    def test_a_campaign_with_no_occurrences_recorded_asks_for_one_post(self):
        """What every campaign amounted to before schedule entries existed, and
        what a promo configured outside the console still is."""
        self.assertEqual(pc.slots_for({}, ["cv"]), ["cv:primary"])

    def test_a_campaign_recorded_with_no_entries_today_asks_for_nothing(self):
        self.assertEqual(pc.slots_for({"cv": []}, ["cv"]), [])

    def test_the_cap_counts_posts_not_campaigns(self):
        """Two campaigns, three scheduled posts between them, cap 2: two posts
        go out, not one per campaign."""
        slots = pc.slots_for({"cv": ["primary", "evening"], "bh": ["primary"]},
                             ["cv", "bh"])
        self.assertEqual(len(slots), 3)
        self.assertEqual(len(pc.allowed_slots(self.JID, slots, 2, day=DAY)), 2)

    def test_a_campaign_can_hold_two_of_one_days_posts(self):
        slots = pc.slots_for({"cv": ["morning", "evening"]}, ["cv"])
        self.assertEqual(pc.allowed_slots(self.JID, slots, 2, day=DAY), slots)

    def test_a_full_cycle_gives_every_slot_exactly_cap_turns(self):
        slots = pc.slots_for({"cv": ["morning", "evening"], "bh": ["primary"],
                              "ft": ["primary"], "gl": ["primary"]},
                             ["cv", "bh", "ft", "gl"])
        n = len(slots)
        for cap in range(1, n):
            counts = Counter()
            for offset in range(n):
                for token in pc.allowed_slots(self.JID, slots, cap,
                                              day=DAY + timedelta(days=offset)):
                    counts[token] += 1
            self.assertEqual(sorted(counts.values()), [cap] * n,
                             "cap %d is unfair: %r" % (cap, dict(counts)))

    def test_a_campaign_running_twice_a_day_gets_twice_the_turns(self):
        """Its share is proportional to how often it is scheduled, which is the
        whole reason its second entry exists."""
        slots = pc.slots_for({"cv": ["morning", "evening"], "bh": ["primary"]},
                             ["cv", "bh"])
        turns = Counter()
        for offset in range(len(slots)):
            for token in pc.allowed_slots(self.JID, slots, 1,
                                          day=DAY + timedelta(days=offset)):
                turns[pc.slot_parts(token)[0]] += 1
        self.assertEqual(turns, Counter({"cv": 2, "bh": 1}))

    def test_a_bare_campaign_name_is_its_primary_post(self):
        self.assertEqual(pc.slot_parts("cv"), ("cv", "primary"))
        self.assertEqual(pc.slot_parts("cv:evening"), ("cv", "evening"))
        self.assertEqual(pc.slot("cv"), "cv:primary")


class NoReshuffleTests(unittest.TestCase):
    """Moving from campaigns to post slots must not move anybody's day.

    These are the exact answers the campaign-level rotation gave before post
    slots existed, captured from that implementation. A campaign that posts once
    a day is one slot, and the order is still keyed on the CAMPAIGN, so every one
    of these has to still hold."""

    JID = "120363292471414376@g.us"
    PROMOS = ["borehole-drilling", "fruit-trees", "cv", "genaie", "genaie-leads"]
    BEFORE = {
        2: [["borehole-drilling", "genaie-leads"],
            ["borehole-drilling", "genaie"],
            ["cv", "genaie"],
            ["fruit-trees", "cv"],
            ["fruit-trees", "genaie-leads"]],
        3: [["borehole-drilling", "genaie", "genaie-leads"],
            ["borehole-drilling", "cv", "genaie"],
            ["fruit-trees", "cv", "genaie"],
            ["fruit-trees", "cv", "genaie-leads"],
            ["borehole-drilling", "fruit-trees", "genaie-leads"]],
    }

    def test_single_entry_campaigns_keep_the_days_they_had(self):
        for cap, days in self.BEFORE.items():
            for offset, expected in enumerate(days):
                self.assertEqual(
                    allowed_promos(self.JID, self.PROMOS, cap,
                                   day=DAY + timedelta(days=offset)),
                    expected, "cap %d, day +%d" % (cap, offset))

    def test_the_pinned_window_is_the_one_it_was(self):
        self.assertEqual(
            allowed_promos(self.JID, self.PROMOS, 2, day=DAY, rotate=False),
            ["borehole-drilling", "genaie"])


class RotationTests(unittest.TestCase):
    PROMOS = ["borehole-drilling", "fruit-trees", "cv", "genaie", "genaie-leads"]
    JID = "120363292471414376@g.us"

    def test_cap_is_respected(self):
        for cap in range(0, len(self.PROMOS) + 2):
            got = allowed_promos(self.JID, self.PROMOS, cap, day=DAY)
            self.assertEqual(len(got), min(cap, len(self.PROMOS)), cap)

    def test_cap_at_or_above_promo_count_allows_everything(self):
        self.assertEqual(allowed_promos(self.JID, self.PROMOS, 5, day=DAY),
                         self.PROMOS)
        self.assertEqual(allowed_promos(self.JID, self.PROMOS, 99, day=DAY),
                         self.PROMOS)

    def test_cap_zero_allows_nothing(self):
        self.assertEqual(allowed_promos(self.JID, self.PROMOS, 0, day=DAY), [])

    def test_result_preserves_the_given_promo_order(self):
        got = allowed_promos(self.JID, self.PROMOS, 3, day=DAY)
        self.assertEqual(got, [p for p in self.PROMOS if p in got])

    def test_same_day_same_answer(self):
        a = allowed_promos(self.JID, self.PROMOS, 3, day=DAY)
        b = allowed_promos(self.JID, self.PROMOS, 3, day=DAY)
        self.assertEqual(a, b)

    def test_identical_in_a_separate_process(self):
        """The whole no-shared-state design rests on this: a fresh interpreter,
        with its own hash seed, must choose the same campaigns."""
        code = (
            "import sys; sys.path.insert(0, %r);"
            "import promo_caps, json;"
            "slots = promo_caps.slots_for({p: ['primary'] for p in %r}, %r);"
            "print(json.dumps([promo_caps.slot_parts(t)[0] for t in"
            " promo_caps.allowed_slots(%r, slots, 3,"
            " day=__import__('datetime').date(2026, 10, 15))]))"
            % (str(LIB_DIR), self.PROMOS, self.PROMOS, self.JID)
        )
        env = dict(os.environ, PYTHONHASHSEED="1")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, env=env, check=True).stdout
        self.assertEqual(json.loads(out),
                         allowed_promos(self.JID, self.PROMOS, 3, day=DAY))

    def test_a_full_cycle_gives_every_promo_exactly_cap_turns(self):
        n = len(self.PROMOS)
        for cap in range(1, n):
            counts = Counter()
            for offset in range(n):
                for promo in allowed_promos(self.JID, self.PROMOS, cap,
                                               day=DAY + timedelta(days=offset)):
                    counts[promo] += 1
            self.assertEqual(sorted(counts.values()), [cap] * n,
                             "cap %d is unfair: %r" % (cap, dict(counts)))

    def test_the_window_moves_day_to_day(self):
        seen = set()
        for offset in range(len(self.PROMOS)):
            seen.add(tuple(allowed_promos(self.JID, self.PROMOS, 2,
                                             day=DAY + timedelta(days=offset))))
        self.assertGreater(len(seen), 1, "the allowance never rotates")

    def test_different_groups_get_different_rotations(self):
        other = "120363411788614990@g.us"
        same = sum(1 for offset in range(10)
                   if allowed_promos(self.JID, self.PROMOS, 2,
                                        day=DAY + timedelta(days=offset))
                   == allowed_promos(other, self.PROMOS, 2,
                                        day=DAY + timedelta(days=offset)))
        self.assertLess(same, 10, "every group rotates in lockstep")

    def test_rotation_order_is_a_permutation(self):
        order = pc.rotation_order(self.JID, self.PROMOS)
        self.assertEqual(sorted(order), sorted(self.PROMOS))


class RotationSwitchTests(unittest.TestCase):
    """The operator's rotation switch. On unless it is explicitly false, because
    a config written before the key existed must not read as a request to pin
    every capped group to one fixed set of campaigns."""

    PROMOS = ["borehole-drilling", "fruit-trees", "cv", "genaie", "genaie-leads"]
    JID = "120363292471414376@g.us"

    def test_absent_means_on(self):
        self.assertIs(pm.rotation_enabled(membership({})), True)
        self.assertIs(pm.rotation_enabled({}), True)
        self.assertIs(pm.rotation_enabled(None), True)

    def test_false_means_off(self):
        self.assertIs(pm.rotation_enabled(membership({}, rotation_enabled=False)), False)

    def test_true_means_on(self):
        self.assertIs(pm.rotation_enabled(membership({}, rotation_enabled=True)), True)

    def test_switched_off_pins_the_same_set_every_day(self):
        sets = set(tuple(allowed_promos(self.JID, self.PROMOS, 2,
                                           day=DAY + timedelta(days=offset),
                                           rotate=False))
                   for offset in range(len(self.PROMOS) * 2))
        self.assertEqual(len(sets), 1, "the window still moves with rotation off")

    def test_switched_off_starves_the_promos_past_the_cap(self):
        """The cost of switching it off, pinned so it cannot be mistaken for a
        cosmetic setting: the campaigns outside the window never post."""
        seen = set()
        for offset in range(len(self.PROMOS) * 2):
            seen.update(allowed_promos(self.JID, self.PROMOS, 2,
                                          day=DAY + timedelta(days=offset),
                                          rotate=False))
        self.assertEqual(len(seen), 2)
        self.assertTrue(set(self.PROMOS) - seen)

    def test_switched_off_keeps_the_rotation_window_it_would_have_had(self):
        """Off pins the window to the head of the same circular order, so
        switching back on resumes mid-cycle instead of reshuffling."""
        order = pc.rotation_order(self.JID, self.PROMOS)
        pinned = allowed_promos(self.JID, self.PROMOS, 2, day=DAY, rotate=False)
        self.assertEqual(set(pinned), set(order[:2]))

    def test_on_still_rotates(self):
        sets = set(tuple(allowed_promos(self.JID, self.PROMOS, 2,
                                           day=DAY + timedelta(days=offset),
                                           rotate=True))
                   for offset in range(len(self.PROMOS)))
        self.assertGreater(len(sets), 1)

    def test_on_is_the_default_for_a_direct_call(self):
        for offset in range(len(self.PROMOS)):
            day = DAY + timedelta(days=offset)
            self.assertEqual(allowed_promos(self.JID, self.PROMOS, 2, day=day),
                             allowed_promos(self.JID, self.PROMOS, 2, day=day,
                                               rotate=True))

    def test_plan_reads_the_switch_off_the_membership(self):
        groups = {"1@g.us": {"promos": ["a", "b", "c", "d"], "activity": "quiet"}}
        rotating = membership(groups)
        pinned = membership(groups, rotation_enabled=False)
        days = [DAY + timedelta(days=offset) for offset in range(4)]
        self.assertGreater(
            len(set(tuple(pc.plan(rotating, ["1@g.us"], day=d, refs={})["1@g.us"]["allowed"])
                    for d in days)), 1)
        self.assertEqual(
            len(set(tuple(pc.plan(pinned, ["1@g.us"], day=d, refs={})["1@g.us"]["allowed"])
                    for d in days)), 1)

    def test_an_explicit_rotate_overrides_the_membership(self):
        m = membership({"1@g.us": {"promos": ["a", "b", "c", "d"], "activity": "quiet"}},
                       rotation_enabled=False)
        days = [DAY + timedelta(days=offset) for offset in range(4)]
        self.assertGreater(
            len(set(tuple(pc.plan(m, ["1@g.us"], day=d, refs={}, rotate=True)["1@g.us"]["allowed"])
                    for d in days)), 1)

    def test_filter_for_promo_honours_the_switch(self):
        groups = {"1@g.us": {"promos": ["a", "b", "c", "d"], "activity": "quiet"}}
        pinned = membership(groups, rotation_enabled=False)
        answers = set()
        for offset in range(8):
            kept, _ = pc.filter_for_promo(pinned, "a", ["1@g.us"],
                                          day=DAY + timedelta(days=offset), refs={})
            answers.add(tuple(kept))
        self.assertEqual(len(answers), 1, "a pinned group's answer must not move")

    def test_a_send_run_obeys_the_switch_without_being_told(self):
        """``apply_caps`` passes only the resolved membership, so the switch has
        to travel with it rather than needing every caller to remember it."""
        groups = {"1@g.us": {"promos": ["a", "b", "c", "d"], "activity": "quiet"}}
        pinned = membership(groups, rotation_enabled=False)
        answers = set()
        for offset in range(8):
            kept, _ = pb.apply_caps("a-promo", ["1@g.us"], DAY + timedelta(days=offset),
                                    record=False, membership=pinned)
            answers.add(tuple(kept))
        self.assertEqual(len(answers), 1)


class CapTests(unittest.TestCase):
    def test_tier_band_floor_with_no_replies(self):
        m = membership({"1@g.us": {"promos": ["a"], "activity": "busy"}})
        self.assertEqual(pc.target_cap(m, "1@g.us", 0.0), 6)
        m = membership({"1@g.us": {"promos": ["a"], "activity": "quiet"}})
        self.assertEqual(pc.target_cap(m, "1@g.us", 0.0), 1)

    def test_replies_raise_the_cap_within_the_band(self):
        m = membership({"1@g.us": {"promos": ["a"], "activity": "quiet"}})
        self.assertEqual(pc.target_cap(m, "1@g.us", 1.0), 2)
        self.assertEqual(pc.target_cap(m, "1@g.us", 2.0), 3)

    def test_band_ceiling_clamps(self):
        m = membership({"1@g.us": {"promos": ["a"], "activity": "quiet"}})
        self.assertEqual(pc.target_cap(m, "1@g.us", 99.0), 3)
        m = membership({"1@g.us": {"promos": ["a"], "activity": "busy"}})
        self.assertEqual(pc.target_cap(m, "1@g.us", 99.0), 10)

    def test_default_tier_is_used_when_the_group_has_none(self):
        m = membership({"1@g.us": {"promos": ["a"]}})
        self.assertEqual(pc.target_cap(m, "1@g.us", 0.0), 4)

    def test_explicit_daily_cap_overrides_the_band(self):
        m = membership({"1@g.us": {"promos": ["a"], "activity": "busy",
                                   "daily_cap": 2}})
        self.assertEqual(pc.target_cap(m, "1@g.us", 99.0), 2)

    def test_zero_override_is_honoured(self):
        m = membership({"1@g.us": {"promos": ["a"], "daily_cap": 0}})
        self.assertEqual(pc.target_cap(m, "1@g.us", 99.0), 0)

    def test_non_active_group_gets_nothing(self):
        for status in ("on-hold", "admin-only", "not-a-member"):
            m = membership({"1@g.us": {"promos": ["a"], "status": status}})
            self.assertEqual(pc.target_cap(m, "1@g.us", 99.0), 0, status)

    def test_unknown_group_has_no_cap(self):
        self.assertIsNone(pc.target_cap(membership({}), "1@g.us", 0.0))

    def test_smoothing_limits_movement_to_one_a_day(self):
        self.assertEqual(pc.smooth_cap(10, 4), 5)
        self.assertEqual(pc.smooth_cap(1, 6), 5)
        self.assertEqual(pc.smooth_cap(5, 5), 5)
        self.assertEqual(pc.smooth_cap(6, 5), 6)

    def test_smoothing_is_skipped_without_history(self):
        self.assertEqual(pc.smooth_cap(10, None), 10)


class AdRefScoreTests(unittest.TestCase):
    JID = "120363275485319265@g.us"

    def refs_for(self, jid, prefix="BH", **fields):
        return {pb.ref_code(prefix, jid): fields}

    def test_score_uses_unique_senders(self):
        refs = self.refs_for(self.JID, uniqueSenders=3, count=9,
                             lastSeen=DAY.isoformat())
        self.assertEqual(pc.ad_ref_scores([self.JID], refs=refs, today=DAY),
                         {self.JID: 3.0})

    def test_a_single_persistent_replier_cannot_inflate_a_group(self):
        refs = self.refs_for(self.JID, uniqueSenders=1, count=50,
                             lastSeen=DAY.isoformat())
        self.assertEqual(pc.ad_ref_scores([self.JID], refs=refs, today=DAY),
                         {self.JID: 1.0})

    def test_replies_decay_with_age(self):
        for age, expected in ((0, 2.0), (7, 2.0), (10, 1.0), (20, 0.5), (90, 0.0)):
            refs = self.refs_for(self.JID, uniqueSenders=2,
                                 lastSeen=(DAY - timedelta(days=age)).isoformat())
            got = pc.ad_ref_scores([self.JID], refs=refs, today=DAY)[self.JID]
            self.assertEqual(got, expected, "age %d" % age)

    def test_scores_sum_across_promos_for_one_group(self):
        refs = {}
        refs.update(self.refs_for(self.JID, "BH", uniqueSenders=1,
                                  lastSeen=DAY.isoformat()))
        refs.update(self.refs_for(self.JID, "CV", uniqueSenders=2,
                                  lastSeen=DAY.isoformat()))
        self.assertEqual(pc.ad_ref_scores([self.JID], refs=refs, today=DAY),
                         {self.JID: 3.0})

    def test_unknown_group_scores_zero(self):
        self.assertEqual(pc.ad_ref_scores(["9@g.us"], refs={}, today=DAY),
                         {"9@g.us": 0.0})

    def test_missing_unique_senders_falls_back_to_count(self):
        refs = self.refs_for(self.JID, count=4, lastSeen=DAY.isoformat())
        self.assertEqual(pc.ad_ref_scores([self.JID], refs=refs, today=DAY),
                         {self.JID: 1.0})

    def test_entry_without_last_seen_scores_zero(self):
        refs = self.refs_for(self.JID, uniqueSenders=5)
        self.assertEqual(pc.ad_ref_scores([self.JID], refs=refs, today=DAY),
                         {self.JID: 0.0})

    def test_ref_codes_match_the_engine(self):
        """Inversion is by COMPUTING each group's codes, never by decoding, so
        it has to agree with promo_broadcast.ref_code exactly."""
        self.assertEqual(pc.ref_codes_for(self.JID),
                         [pb.ref_code(p, self.JID) for p in pc.AD_REF_PREFIXES])

    def test_prefixes_mirror_the_plugin_and_exclude_appliance_repairs(self):
        source = PLUGIN_AD_REFS.read_text(encoding="utf-8")
        for prefix in pc.AD_REF_PREFIXES:
            self.assertIn('"%s"' % prefix, source,
                          "%s is not a prefix the plugin records" % prefix)
        self.assertNotIn("AR", pc.AD_REF_PREFIXES,
                         "the appliance-repairs ad links to the shop's own "
                         "number, so the bot never sees those replies")

    def test_missing_ad_refs_file_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(pc.load_ad_refs(str(Path(tmp, "nope.json"))), {})

    def test_malformed_ad_refs_file_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp, "ad-refs.json")
            bad.write_text("{{{", encoding="utf-8")
            self.assertEqual(pc.load_ad_refs(str(bad)), {})


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.m = membership({
            "1@g.us": {"promos": ["a", "b", "c", "d"], "activity": "quiet"},
            "2@g.us": {"promos": ["a", "b"], "activity": "busy"},
            "3@g.us": {"promos": ["a"], "status": "on-hold"},
        })

    def test_plan_caps_a_heavily_targeted_quiet_group(self):
        plan = pc.plan(self.m, ["1@g.us"], day=DAY, refs={})
        self.assertEqual(plan["1@g.us"]["cap"], 1)
        self.assertEqual(len(plan["1@g.us"]["allowed"]), 1)

    def test_plan_leaves_a_group_alone_when_its_cap_covers_every_promo(self):
        plan = pc.plan(self.m, ["2@g.us"], day=DAY, refs={})
        self.assertEqual(promos_in(plan["2@g.us"]), ["a", "b"])

    def test_plan_marks_unknown_groups_and_lets_them_through(self):
        plan = pc.plan(self.m, ["9@g.us"], day=DAY, refs={})
        self.assertFalse(plan["9@g.us"]["known"])
        self.assertIsNone(plan["9@g.us"]["allowed"])

    def test_filter_for_promo_drops_only_capped_groups(self):
        kept, decisions = pc.filter_for_promo(
            self.m, "a", ["1@g.us", "2@g.us", "9@g.us"], day=DAY, refs={})
        self.assertIn("2@g.us", kept)
        self.assertIn("9@g.us", kept, "an unrecorded group must not be dropped")
        self.assertEqual("1@g.us" in kept, "a" in promos_in(decisions["1@g.us"]))

    def test_no_group_exceeds_its_cap_across_all_promos_on_one_day(self):
        """The property the whole feature exists for, checked the way the seven
        crons actually behave: each promo filters independently."""
        jids = ["1@g.us", "2@g.us"]
        sends = Counter()
        for promo in ["a", "b", "c", "d"]:
            kept, decisions = pc.filter_for_promo(self.m, promo, jids, day=DAY,
                                                  refs={})
            for jid in kept:
                sends[jid] += 1
        for jid in jids:
            self.assertLessEqual(sends[jid], pc.plan(self.m, [jid], day=DAY,
                                                     refs={})[jid]["cap"], jid)

    def test_paused_group_is_filtered_out_entirely(self):
        kept, _ = pc.filter_for_promo(self.m, "a", ["3@g.us"], day=DAY, refs={})
        self.assertEqual(kept, [])


class PausedCampaignTests(unittest.TestCase):
    """The per-group counterpart of a disabled campaign: a group paused for one
    campaign must not spend a daily turn on it, or pausing one campaign quietly
    starves the group's others -- the same leak DisabledCampaignTests guards
    against, at the scale of a single group."""

    def setUp(self):
        self.m = membership({
            "1@g.us": {"promos": ["a", "b", "c", "d"], "activity": "quiet",
                       "paused_promos": ["a"]},
            "2@g.us": {"promos": ["a", "b", "c", "d"], "activity": "quiet"},
        }, bands={"busy": [6, 10], "normal": [4, 6], "quiet": [2, 2]})

    def test_a_paused_campaign_never_wins_a_turn_on_that_group(self):
        for offset in range(8):
            info = pc.plan(self.m, ["1@g.us"], day=DAY + timedelta(days=offset),
                           refs={}, disabled=set())["1@g.us"]
            self.assertNotIn("a", info["promos"])
            self.assertNotIn("a", promos_in(info))
            self.assertEqual(len(info["allowed"]), 2)

    def test_the_groups_other_campaigns_share_its_whole_cycle(self):
        turns = Counter()
        for offset in range(3):
            info = pc.plan(self.m, ["1@g.us"], day=DAY + timedelta(days=offset),
                           refs={}, disabled=set())["1@g.us"]
            turns.update(promos_in(info))
        self.assertEqual(turns, Counter({"b": 2, "c": 2, "d": 2}))

    def test_the_pause_is_this_groups_alone(self):
        # Another group in the same campaign still gives it turns.
        seen = set()
        for offset in range(4):
            info = pc.plan(self.m, ["2@g.us"], day=DAY + timedelta(days=offset),
                           refs={}, disabled=set())["2@g.us"]
            seen.update(promos_in(info))
        self.assertIn("a", seen)

    def test_filtering_for_the_paused_campaign_drops_the_group(self):
        kept, _ = pc.filter_for_promo(self.m, "a", ["1@g.us", "2@g.us"], day=DAY,
                                      refs={}, disabled=set())
        self.assertNotIn("1@g.us", kept)


class DisabledCampaignTests(unittest.TestCase):
    """A campaign that is switched off never posts, so it must not take a
    group's daily turn (the CV pause of 2026-11-04 cost ~20 slots/day).

    Which campaigns are off is the caller's to say -- the switches live in the
    store and only promo_config.resolve has read them -- so these pass the set
    in, exactly as the engine and the console do."""

    def setUp(self):
        self.m = membership({
            "1@g.us": {"promos": ["a", "b", "c", "d"], "activity": "quiet"},
        }, bands={"busy": [6, 10], "normal": [4, 6], "quiet": [2, 2]})

    def test_disabled_campaign_never_wins_a_turn(self):
        for offset in range(8):
            day = DAY + timedelta(days=offset)
            info = pc.plan(self.m, ["1@g.us"], day=day, refs={},
                           disabled={"a"})["1@g.us"]
            self.assertNotIn("a", info["promos"])
            self.assertNotIn("a", promos_in(info))
            self.assertEqual(len(info["allowed"]), 2, day)

    def test_running_campaigns_share_the_whole_cycle(self):
        turns = Counter()
        for offset in range(3):
            info = pc.plan(self.m, ["1@g.us"], day=DAY + timedelta(days=offset),
                           refs={}, disabled={"a"})["1@g.us"]
            turns.update(promos_in(info))
        self.assertEqual(turns, Counter({"b": 2, "c": 2, "d": 2}))

    def test_other_campaigns_skip_a_disabled_one_when_filtering(self):
        for offset in range(4):
            day = DAY + timedelta(days=offset)
            _, decisions = pc.filter_for_promo(self.m, "b", ["1@g.us"], day=day,
                                               refs={}, disabled={"a"})
            self.assertNotIn("a", promos_in(decisions["1@g.us"]))

    def test_a_manual_run_of_the_disabled_campaign_still_gets_its_rotation(self):
        """Running or dry-running a paused campaign by hand must behave as if it
        were switched on, not report every group as capped."""
        for offset in range(4):
            day = DAY + timedelta(days=offset)
            kept, _ = pc.filter_for_promo(self.m, "a", ["1@g.us"], day=day,
                                          refs={}, disabled={"a"})
            enabled_kept, _ = pc.filter_for_promo(self.m, "a", ["1@g.us"], day=day,
                                                  refs={}, disabled=set())
            self.assertEqual(kept, enabled_kept, day)


class SnapshotTests(unittest.TestCase):
    JID = "120363275485319265@g.us"

    def test_snapshot_is_idempotent_per_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, "history.json"))
            refs = {pb.ref_code("BH", self.JID): {"uniqueSenders": 1, "count": 1,
                                                  "lastSeen": DAY.isoformat()}}
            pc.snapshot_ad_refs(refs, today=DAY, path=path)
            pc.snapshot_ad_refs(refs, today=DAY, path=path)
            with open(path, encoding="utf-8") as f:
                history = json.load(f)
            self.assertEqual(list(history["days"]), [DAY.isoformat()])

    def test_snapshot_trims_to_the_keep_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, "history.json"))
            for offset in range(5):
                pc.snapshot_ad_refs({}, today=DAY + timedelta(days=offset),
                                    path=path, keep=3)
            with open(path, encoding="utf-8") as f:
                history = json.load(f)
            self.assertEqual(len(history["days"]), 3)

    def test_previous_scores_come_from_the_newest_earlier_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, "history.json"))
            code = pb.ref_code("BH", self.JID)
            pc.snapshot_ad_refs(
                {code: {"uniqueSenders": 1, "lastSeen": (DAY - timedelta(days=1)).isoformat()}},
                today=DAY - timedelta(days=1), path=path)
            scores = pc.previous_scores([self.JID], DAY, path=path)
            self.assertEqual(scores, {self.JID: 1.0})

    def test_previous_scores_is_none_without_an_earlier_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(pc.previous_scores(
                [self.JID], DAY, path=str(Path(tmp, "nope.json"))))

    def test_plan_does_not_write_a_snapshot_unless_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "history.json")
            saved = pc.HISTORY_PATH
            pc.HISTORY_PATH = str(path)
            try:
                pc.plan(membership({"1@g.us": {"promos": ["a"]}}), ["1@g.us"],
                        day=DAY, refs={}, record=False)
            finally:
                pc.HISTORY_PATH = saved
            self.assertFalse(path.exists())


class EngineWiringTests(unittest.TestCase):
    """promo_broadcast must stay inert until membership.json turns caps on, and
    must never let a caps problem stop a day's ads."""

    def test_promo_key_strips_the_directory_suffix(self):
        self.assertEqual(pb.promo_key("cv-promo"), "cv")
        self.assertEqual(pb.promo_key("genaie-leads-promo"), "genaie-leads")
        self.assertEqual(pb.promo_key("cv"), "cv")

    def test_caps_none_disables_filtering(self):
        kept, decisions = pb.apply_caps("cv-promo", ["1@g.us"], DAY, caps=None)
        self.assertEqual(kept, ["1@g.us"])
        self.assertEqual(decisions, {})

    def test_an_unresolved_membership_leaves_every_group(self):
        # A caller that resolved nothing has nothing to apply caps from, and a
        # capacity nicety must never be why a day's ads do not go out.
        for membership_arg in ({}, {"membership": None}):
            kept, decisions = pb.apply_caps("cv-promo", ["1@g.us"], DAY,
                                            **membership_arg)
            self.assertEqual(kept, ["1@g.us"])
            self.assertEqual(decisions, {})

    def test_caps_disabled_in_the_config_leaves_every_group(self):
        m = membership({"1@g.us": {"promos": ["cv"], "activity": "quiet"}},
                       caps_enabled=False, promos=("cv",))
        kept, decisions = pb.apply_caps("cv-promo", ["1@g.us"], DAY, membership=m)
        self.assertEqual(kept, ["1@g.us"])
        self.assertEqual(decisions, {})

    def test_caps_enabled_filters(self):
        m = membership({"1@g.us": {"promos": ["cv", "genaie"], "daily_cap": 1}},
                       caps_enabled=True, promos=("cv", "genaie"))
        allowed = []
        with redirect_stderr(io.StringIO()):
            for promo in ("cv-promo", "genaie-promo"):
                kept, _ = pb.apply_caps(promo, ["1@g.us"], DAY, membership=m,
                                        record=False)
                allowed.extend(kept and [promo] or [])
        self.assertEqual(len(allowed), 1,
                         "a cap of 1 must let exactly one campaign through")

    def test_a_broken_caps_module_fails_open(self):
        class Boom:
            @staticmethod
            def filter_for_promo(*a, **k):
                raise RuntimeError("nope")

        m = membership({"1@g.us": {"promos": ["cv"]}}, promos=("cv",))
        err = io.StringIO()
        with redirect_stderr(err):
            kept, decisions = pb.apply_caps("cv-promo", ["1@g.us"], DAY,
                                            caps=Boom, membership=m)
        self.assertEqual(kept, ["1@g.us"])
        self.assertEqual(decisions, {})
        self.assertIn("WARN", err.getvalue())


class LedgerTests(unittest.TestCase):
    """The cap's last word: what a group has actually had today.

    The rotation is a prediction made from the config as a run read it. These
    pin that the ledger overrides it, which is what holds the cap when the day
    changes under a run: a re-run, an overlapping cron, an entry added at noon."""

    JID = "1@g.us"

    def setUp(self):
        self.m = membership(
            {self.JID: {"promos": ["a", "b", "c", "d"], "activity": "busy"}},
            bands={"busy": [4, 4], "normal": [4, 6], "quiet": [1, 3]})

    def plan(self, posts):
        return pc.plan(self.m, [self.JID], day=DAY, refs={}, history={},
                       posts=posts)[self.JID]

    def test_plan_reports_what_the_group_has_had_and_what_is_left(self):
        info = self.plan({self.JID: 3})
        self.assertEqual(info["cap"], 4)
        self.assertEqual(info["posts"], 3)
        self.assertEqual(info["remaining"], 1)

    def test_remaining_never_goes_negative(self):
        """A cap that moved down under a group that had already had its ads."""
        self.assertEqual(self.plan({self.JID: 9})["remaining"], 0)

    def test_an_unknown_group_has_nothing_to_have_left(self):
        info = pc.plan(self.m, ["9@g.us"], day=DAY, refs={}, history={},
                       posts={})["9@g.us"]
        self.assertIsNone(info["remaining"])
        self.assertIsNone(info["allowed"])

    def test_a_full_group_is_dropped_even_though_the_window_allows_it(self):
        allowed = self.plan({})["allowed"]
        self.assertIn("a:primary", allowed, "fixture: 'a' holds a slot today")
        kept, _ = pc.filter_for_promo(self.m, "a", [self.JID], day=DAY, refs={},
                                      history={}, posts={self.JID: 4})
        self.assertEqual(kept, [], "a group at its cap takes no more ads")

    def test_a_group_with_room_and_a_slot_is_kept(self):
        kept, _ = pc.filter_for_promo(self.m, "a", [self.JID], day=DAY, refs={},
                                      history={}, posts={self.JID: 3})
        self.assertEqual(kept, [self.JID])

    def test_posts_default_to_the_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            was = promo_posts.POSTS_DIR
            promo_posts.POSTS_DIR = directory
            try:
                promo_posts.reserve(DAY, self.JID, 4, "b:primary")
                self.assertEqual(self.plan(None)["posts"], 1)
            finally:
                promo_posts.POSTS_DIR = was


class SlotsAndEntriesTests(unittest.TestCase):
    """A run asks for its own entry's slot, and gets one even when the schedule
    does not know about it."""

    JID = "1@g.us"

    def setUp(self):
        self.m = membership(
            {self.JID: {"promos": ["a", "b"], "activity": "quiet"}},
            bands={"busy": [6, 10], "normal": [4, 6], "quiet": [1, 1]},
            promos=("a", "b"))

    def test_each_entry_of_a_campaign_takes_its_own_turn(self):
        occurrences = {"a": ["morning", "evening"], "b": ["primary"]}
        seen = set()
        for offset in range(3):
            kept, decisions = pc.filter_for_promo(
                self.m, "a", [self.JID], day=DAY + timedelta(days=offset),
                refs={}, history={}, posts={}, entry="morning",
                occurrences=occurrences)
            seen.update(decisions[self.JID]["allowed"])
        self.assertEqual(seen, {"a:morning", "a:evening", "b:primary"},
                         "a cap of 1 must hand its post to each slot in turn")

    def test_a_run_whose_entry_is_not_scheduled_still_gets_its_turn(self):
        """A hand run, or --dry-run of an entry the schedule has not got: it is
        given the slot it would have had rather than being dropped outright."""
        decisions = pc.filter_for_promo(
            self.m, "a", [self.JID], day=DAY, refs={}, history={}, posts={},
            entry="adhoc", occurrences={"a": [], "b": ["primary"]})[1]
        self.assertIn("a:adhoc", decisions[self.JID]["slots"])

    def test_the_entry_decides_which_run_may_post(self):
        occurrences = {"a": ["morning", "evening"], "b": ["primary"]}
        allowed = pc.plan(self.m, [self.JID], day=DAY, refs={}, history={},
                          posts={}, occurrences=occurrences)[self.JID]["allowed"]
        self.assertEqual(len(allowed), 1, "cap 1 is one post")
        for entry in ("morning", "evening"):
            kept, _ = pc.filter_for_promo(
                self.m, "a", [self.JID], day=DAY, refs={}, history={}, posts={},
                entry=entry, occurrences=occurrences)
            self.assertEqual(bool(kept), pc.slot("a", entry) in allowed,
                             "%s posts only on its own turn" % entry)


if __name__ == "__main__":
    unittest.main()
