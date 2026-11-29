"""The day's ad posts per group: the hard ceiling behind every group's cap.

A group's cap is a number of POSTS a day, from any campaign and any schedule
entry. :mod:`promo_caps` decides in advance which of a group's scheduled posts
should be today's -- a prediction, made from the config as it stood when the run
started. This module is the account of what actually went out, and it is what
stops post ``cap + 1``:

* a re-run after a crash, or two crons overlapping,
* an operator adding a schedule entry or switching a campaign on at noon, which
  changes the day's allocation under the runs that already posted,
* a cap that moved down with the group's reply score mid-day.

One file per day, ``<dir>/<YYYY-MM-DD>.json``::

    {"version": 1, "groups": {"263...@g.us": {"posts": 3,
                                              "by": {"borehole:primary": 1,
                                                     "cv:evening": 2}}}}

``by`` is keyed ``"<campaign>:<entry>"``, which is what the console shows and
what the logs name. A day per file keeps the lock a run contends for scoped to
the day it is filling, and makes pruning a file delete.

The writes go through :func:`json_store.locked_update_json`, which re-reads
inside the lock: that is what makes :func:`reserve` safe when the ten campaign
crons overlap, with no coordination beyond the lock file.

**Deliberately fail-open.** If the ledger cannot be read or written, or its file
is corrupt, :func:`reserve` grants the slot and warns loudly. A group can then go
over its cap during the failure, which is the lesser of the two evils: a
capacity feature must never be the reason a day's ads do not go out.

Std-lib only (plus :mod:`json_store`), so it stays importable from the OpenClaw
``--command`` cron scripts.
"""

import os
import sys
from datetime import date, timedelta

import json_store

POSTS_DIR = os.environ.get(
    "PROMO_POSTS_DIR",
    "/home/joseph/.openclaw/runtime/promo-caps/posts",
)

# Days of ledgers kept. Matches promo_caps.HISTORY_DAYS: the two are read
# side by side when anyone asks what a group's day looked like.
KEEP_DAYS = 60


def path_for(day, directory=None):
    """The ledger file for ``day``."""
    return os.path.join(directory or POSTS_DIR, "%s.json" % day.isoformat())


def _groups(ledger):
    groups = ledger.get("groups") if isinstance(ledger, dict) else None
    return groups if isinstance(groups, dict) else {}


def _entry(ledger, jid):
    """``(posts, by)`` for one group, with anything malformed read as empty.

    A count that is missing, negative or not a whole number is read as 0 rather
    than raising: the ledger is written by every campaign cron, and one bad entry
    must not stop a run."""
    entry = _groups(ledger).get(jid)
    if not isinstance(entry, dict):
        return 0, {}
    posts = entry.get("posts")
    if not isinstance(posts, int) or isinstance(posts, bool) or posts < 0:
        posts = 0
    by = entry.get("by")
    by = {str(k): v for k, v in by.items()
          if isinstance(v, int) and not isinstance(v, bool) and v > 0} if isinstance(by, dict) else {}
    return posts, by


def counts(day, directory=None):
    """``{jid: {"posts": n, "by": {who: n}}}`` for ``day``.

    Empty for a day nothing has posted on yet, which is also what an unreadable
    ledger looks like -- the read surfaces say "none yet" either way rather than
    refusing to render."""
    ledger = json_store.load_json(path_for(day, directory), {})
    out = {}
    for jid in _groups(ledger):
        posts, by = _entry(ledger, jid)
        out[jid] = {"posts": posts, "by": by}
    return out


def posts_for(jid, day, directory=None):
    """How many ads ``jid`` has had on ``day``."""
    return _entry(json_store.load_json(path_for(day, directory), {}), jid)[0]


def reserve(day, jid, cap, who, directory=None):
    """Claim one of ``jid``'s posts for ``day`` on behalf of ``who``.

    True when the slot is granted and the ledger now counts it; False when the
    group is already at ``cap`` and nothing was written. ``cap`` of None is a
    group with no cap to enforce: the post is still recorded, so the console can
    say what a day held, but it is never refused.

    Call it immediately before the send, not after it succeeds. A send that is
    counted afterwards can be lost between the send and the write, and the lost
    count lets a later run post past the cap -- the one thing this is here to
    prevent. A slot lost to a crash is the safe direction: the group gets one ad
    fewer, not one more.

    Fails open: an unwritable ledger grants the slot and warns."""
    path = path_for(day, directory)
    granted = []

    def mutate(ledger):
        posts, by = _entry(ledger, jid)
        if cap is not None and posts >= cap:
            granted.append(False)
            return False
        groups = ledger.get("groups")
        if not isinstance(groups, dict):
            groups = {}
        by[who] = by.get(who, 0) + 1
        groups[jid] = {"posts": posts + 1, "by": by}
        ledger["version"] = 1
        ledger["groups"] = groups
        granted.append(True)
        return True

    try:
        json_store.locked_update_json(path, mutate, default={})
    except OSError as ex:
        sys.stderr.write(
            "WARN: post ledger unavailable for %s (%s: %s); posting without "
            "accounting for it, so today's cap may be exceeded.\n"
            % (jid, type(ex).__name__, ex))
        return True
    return bool(granted and granted[0])


def release(day, jid, who, directory=None):
    """Give back a slot :func:`reserve` granted for a send that then did not
    happen -- no permission to post, a hard send failure, an offline line.

    True when a slot was returned. Best-effort and silent on failure: the slot
    stays claimed, the group gets one ad fewer today, and nothing about the run
    changes."""
    def mutate(ledger):
        posts, by = _entry(ledger, jid)
        if posts <= 0 or by.get(who, 0) <= 0:
            return False
        by[who] -= 1
        if not by[who]:
            by.pop(who)
        groups = ledger.get("groups")
        if not isinstance(groups, dict):
            groups = {}
        groups[jid] = {"posts": posts - 1, "by": by}
        ledger["version"] = 1
        ledger["groups"] = groups
        return True

    try:
        return bool(json_store.locked_update_json(path_for(day, directory),
                                                  mutate, default={}))
    except OSError:
        return False


def prune(day=None, keep=KEEP_DAYS, directory=None):
    """Delete ledgers older than ``keep`` days. Best-effort; returns the days
    removed."""
    day = day or date.today()
    directory = directory or POSTS_DIR
    cutoff = day - timedelta(days=keep)
    removed = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return removed
    for name in names:
        stamp = name[:-len(".json")] if name.endswith(".json") else None
        if not stamp:
            continue
        try:
            stamped = date(*(int(part) for part in stamp.split("-")))
        except (TypeError, ValueError):
            continue
        if stamped < cutoff:
            try:
                os.remove(os.path.join(directory, name))
                removed.append(stamp)
            except OSError:
                continue
            # json_store locks beside the file it writes, so the lock for a day
            # nobody will write again goes with it rather than accumulating.
            try:
                os.remove(os.path.join(directory, name + ".lock"))
            except OSError:
                pass
    return removed
