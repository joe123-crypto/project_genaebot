"""The day's post ledger, the hard ceiling behind every group's cap
(workspace/lib/promo_posts.py).

A group's cap is a number of POSTS a day. :mod:`promo_caps` plans the day; this
is the account of what went out, and the only thing that can still say no when
the plan turns out to have been made from a config that has since changed.

What is pinned here:

* a group gets exactly ``cap`` posts, however many runs ask for them;
* two processes racing the last post hand it to exactly ONE of them, which is
  what makes the ledger safe when the campaign crons overlap;
* a send that did not happen gives its post back; and
* a ledger that cannot be read or written grants the post and warns, because a
  capacity feature must never be the reason a day's ads do not go out.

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
from contextlib import redirect_stderr
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB_DIR = ROOT / "workspace/lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

import promo_posts as pp  # noqa: E402

DAY = date(2026, 10, 15)
JID = "120363292471414376@g.us"


class ReserveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def reserve(self, cap, who="a:primary", jid=JID, day=DAY):
        return pp.reserve(day, jid, cap, who, directory=self.dir)

    def test_a_group_gets_exactly_its_cap(self):
        self.assertEqual([self.reserve(3) for _ in range(5)],
                         [True, True, True, False, False])
        self.assertEqual(pp.posts_for(JID, DAY, directory=self.dir), 3)

    def test_a_cap_of_zero_grants_nothing(self):
        self.assertFalse(self.reserve(0))
        self.assertEqual(pp.posts_for(JID, DAY, directory=self.dir), 0)

    def test_no_cap_is_recorded_but_never_refused(self):
        """A group with no cap to enforce still has a day worth reporting."""
        self.assertEqual([self.reserve(None) for _ in range(4)], [True] * 4)
        self.assertEqual(pp.posts_for(JID, DAY, directory=self.dir), 4)

    def test_every_campaign_and_entry_draws_on_the_same_cap(self):
        """The point of counting posts: four runs, one group, cap 2."""
        granted = [self.reserve(2, who=who) for who in
                   ("cv:primary", "cv:evening", "bh:primary", "ft:primary")]
        self.assertEqual(granted, [True, True, False, False])

    def test_who_took_each_post_is_recorded(self):
        self.reserve(4, who="cv:primary")
        self.reserve(4, who="cv:evening")
        self.reserve(4, who="cv:evening")
        self.assertEqual(pp.counts(DAY, directory=self.dir)[JID],
                         {"posts": 3, "by": {"cv:primary": 1, "cv:evening": 2}})

    def test_groups_and_days_are_counted_apart(self):
        self.reserve(1)
        self.assertTrue(self.reserve(1, jid="other@g.us"))
        self.assertTrue(self.reserve(1, day=DAY + timedelta(days=1)))
        self.assertEqual(pp.posts_for(JID, DAY, directory=self.dir), 1)

    def test_an_empty_day_is_no_posts_at_all(self):
        self.assertEqual(pp.counts(DAY, directory=self.dir), {})
        self.assertEqual(pp.posts_for(JID, DAY, directory=self.dir), 0)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_a_send_that_did_not_happen_gives_its_post_back(self):
        pp.reserve(DAY, JID, 1, "a:primary", directory=self.dir)
        self.assertFalse(pp.reserve(DAY, JID, 1, "b:primary", directory=self.dir))
        self.assertTrue(pp.release(DAY, JID, "a:primary", directory=self.dir))
        self.assertTrue(pp.reserve(DAY, JID, 1, "b:primary", directory=self.dir))

    def test_releasing_a_post_nobody_took_changes_nothing(self):
        pp.reserve(DAY, JID, 2, "a:primary", directory=self.dir)
        self.assertFalse(pp.release(DAY, JID, "b:primary", directory=self.dir))
        self.assertFalse(pp.release(DAY, "other@g.us", "a:primary", directory=self.dir))
        self.assertEqual(pp.posts_for(JID, DAY, directory=self.dir), 1)

    def test_a_released_claim_leaves_no_trace_of_its_holder(self):
        pp.reserve(DAY, JID, 2, "a:primary", directory=self.dir)
        pp.release(DAY, JID, "a:primary", directory=self.dir)
        self.assertEqual(pp.counts(DAY, directory=self.dir)[JID],
                         {"posts": 0, "by": {}})


class ConcurrencyTests(unittest.TestCase):
    """The ledger's whole job: the campaign crons overlap, and json_store is
    last-writer-wins, so the last post must be handed to exactly one of them."""

    def test_racing_processes_split_the_posts_exactly(self):
        with tempfile.TemporaryDirectory() as directory:
            code = (
                "import sys; sys.path.insert(0, %r);"
                "import promo_posts, datetime;"
                "print(promo_posts.reserve(datetime.date(2026, 10, 15), %r, 3,"
                " 'c%%s:primary' %% sys.argv[1], directory=%r))"
                % (str(LIB_DIR), JID, directory)
            )
            runs = [subprocess.Popen([sys.executable, "-c", code, str(i)],
                                     stdout=subprocess.PIPE, text=True)
                    for i in range(10)]
            answers = [run.communicate()[0].strip() for run in runs]
            self.assertEqual(sorted(answers).count("True"), 3,
                             "exactly three of ten runs may post: %r" % answers)
            self.assertEqual(pp.posts_for(JID, DAY, directory=directory), 3)


class FailOpenTests(unittest.TestCase):
    def test_a_corrupt_ledger_is_read_as_an_empty_day(self):
        with tempfile.TemporaryDirectory() as directory:
            with io.open(pp.path_for(DAY, directory), "w") as handle:
                handle.write("{not json")
            self.assertEqual(pp.counts(DAY, directory=directory), {})
            self.assertTrue(pp.reserve(DAY, JID, 1, "a:primary", directory=directory))

    def test_an_unwritable_ledger_grants_the_post_and_warns(self):
        with tempfile.TemporaryDirectory() as directory:
            # A file where the ledger's directory should be: os.makedirs fails
            # for any user, root included, so this holds wherever CI runs.
            blocker = os.path.join(directory, "blocked")
            with io.open(blocker, "w"):
                pass
            err = io.StringIO()
            with redirect_stderr(err):
                granted = pp.reserve(DAY, JID, 1, "a:primary",
                                     directory=os.path.join(blocker, "posts"))
            self.assertTrue(granted, "a broken ledger must not stop a day's ads")
            self.assertIn("WARN", err.getvalue())
            self.assertIn(JID, err.getvalue())

    def test_an_unwritable_ledger_releases_nothing_and_stays_quiet(self):
        with tempfile.TemporaryDirectory() as directory:
            blocker = os.path.join(directory, "blocked")
            with io.open(blocker, "w"):
                pass
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertFalse(pp.release(DAY, JID, "a:primary",
                                            directory=os.path.join(blocker, "posts")))
            self.assertEqual(err.getvalue(), "")


class PruneTests(unittest.TestCase):
    def test_old_days_are_dropped_and_recent_ones_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            for offset in (0, 3, 90):
                pp.reserve(DAY - timedelta(days=offset), JID, 5, "a:primary",
                           directory=directory)
            removed = pp.prune(DAY, keep=60, directory=directory)
            self.assertEqual(removed, [(DAY - timedelta(days=90)).isoformat()])
            self.assertEqual(sorted(name for name in os.listdir(directory)
                                    if name.endswith(".json")),
                             ["%s.json" % (DAY - timedelta(days=3)).isoformat(),
                              "%s.json" % DAY.isoformat()])

    def test_a_pruned_days_lock_file_goes_with_it(self):
        """Otherwise one lock per group per day would pile up for ever."""
        with tempfile.TemporaryDirectory() as directory:
            stale = DAY - timedelta(days=90)
            pp.reserve(stale, JID, 5, "a:primary", directory=directory)
            self.assertIn("%s.json.lock" % stale.isoformat(), os.listdir(directory))
            pp.prune(DAY, keep=60, directory=directory)
            self.assertEqual(os.listdir(directory), [])

    def test_pruning_ignores_anything_that_is_not_a_days_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, body in (("notes.txt", "x"), ("nonsense.json", "{}")):
                with io.open(os.path.join(directory, name), "w") as handle:
                    handle.write(body)
            self.assertEqual(pp.prune(DAY, keep=1, directory=directory), [])
            self.assertEqual(sorted(os.listdir(directory)),
                             ["nonsense.json", "notes.txt"])

    def test_pruning_a_directory_that_is_not_there_is_not_an_error(self):
        self.assertEqual(pp.prune(DAY, directory="/nonexistent/promo-posts"), [])


class ShapeTests(unittest.TestCase):
    def test_the_file_says_which_version_wrote_it(self):
        with tempfile.TemporaryDirectory() as directory:
            pp.reserve(DAY, JID, 2, "a:primary", directory=directory)
            with io.open(pp.path_for(DAY, directory)) as handle:
                written = json.load(handle)
            self.assertEqual(written["version"], 1)
            self.assertEqual(written["groups"][JID]["posts"], 1)

    def test_a_malformed_count_is_read_as_none_at_all(self):
        """Every campaign cron writes here; one bad entry must not stop a run."""
        with tempfile.TemporaryDirectory() as directory:
            with io.open(pp.path_for(DAY, directory), "w") as handle:
                handle.write(json.dumps(
                    {"groups": {JID: {"posts": -4, "by": {"a:primary": "lots"}}}}))
            self.assertEqual(pp.posts_for(JID, DAY, directory=directory), 0)
            self.assertTrue(pp.reserve(DAY, JID, 1, "a:primary", directory=directory))

    def test_the_ledger_is_one_file_per_day(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(pp.path_for(DAY, directory),
                             os.path.join(directory, "2026-10-15.json"))


if __name__ == "__main__":
    unittest.main()
