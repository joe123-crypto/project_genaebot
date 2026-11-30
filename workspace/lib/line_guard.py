"""Per-WhatsApp-line limits that hold whatever the campaigns ask for.

The default line (+263785632943) was refused by WhatsApp with a 403 on
2026-11-29 at 17:34 UTC. In the week before, the gateway sent well over 500
picture ads a day to ~140 groups, at up to 80 an hour, including every night
between midnight and 07:00 Harare time, and kept posting through a run of
reconnects and session errors. Every campaign and schedule entry was within its
own settings; nothing looked at what the LINE was doing in total.

This module is that view. :func:`default_guard` returns a :class:`Guard` that
the send loop in :mod:`promo_broadcast` consults before every post:

* **Send window.** No posts outside ``PROMO_SEND_WINDOW`` (default
  ``07:30-20:00``) in ``PROMO_SEND_WINDOW_TZ`` (default ``Africa/Harare``).
  ``off`` disables it.
* **Daily budget per line.** At most ``PROMO_LINE_DAILY_BUDGET`` posts a day
  (default 60) from each account, or ``PROMO_LINE_DAILY_BUDGET_<ACCOUNT>`` for
  one account (``..._ADS=0`` pauses the ads line). ``off`` removes the budget.
  **Fails closed:** if the count can't be read or written, nothing is sent.
* **One sender per line, spaced.** A lock per account, so two campaigns never
  post from one line at once, and a random 1-2x ``PROMO_LINE_MIN_SPACING_SECONDS``
  (default 45, so 45-90 s) between any two posts from it, across runs.
* **Warm-up.** A line the health journal shows WhatsApp refused (401/403) gets
  0 posts a day for three days after it reconnects, then 10, 20, 40, then its
  normal budget (:data:`WARMUP_RAMP`). ``PROMO_LINE_DAILY_BUDGET_<ACCOUNT>``
  overrides it.
* **Holds.** ``runtime/promo-lines/holds/<account>.json`` stops a line until a
  time. One is written when WhatsApp rate-limits or restricts a send, and when
  the gateway's health journal (``runtime/whatsapp-health``) shows the line
  refused (401/403) or flapping (several 428/5xx drops within an hour). After a
  gateway restart, a line also stays quiet for a while before its first post.
  ``python3 line_guard.py clear <account>`` lifts a hold once you've checked the
  phone.

The guard is on when ``RAILWAY_DEPLOYMENT_ID`` is set (every Railway container)
or ``PROMO_LINE_GUARD=on``; ``PROMO_LINE_GUARD=off`` turns it off. Elsewhere
(CI, a laptop) :class:`NoGuard` stands in and allows everything, so tests of
the send loop don't depend on the clock or a state directory.

Std-lib only (plus :mod:`json_store`), so it stays importable from the OpenClaw
``--command`` cron scripts.
"""

import contextlib
import datetime
import json
import os
import random
import re
import sys
import time
from zoneinfo import ZoneInfo

import json_store

try:
    import fcntl
except ImportError:  # pragma: no cover - Linux and macOS both have it
    fcntl = None

DEFAULT_STATE_DIR = "/home/joseph/.openclaw"
DEFAULT_WINDOW = "07:30-20:00"
DEFAULT_ZONE = "Africa/Harare"
DEFAULT_DAILY_BUDGET = 60
DEFAULT_MIN_SPACING = 45.0
# How long a run waits for another run to finish its turn on the same line
# before it defers the group instead.
DEFAULT_TURN_WAIT = 600.0

# WhatsApp refused or limited the line: stop it for two days.
LIMITED_HOLD_SECONDS = 48 * 3600
# The health journal shows the line refused at login (401/403, logged out).
REFUSED_HOLD_SECONDS = 48 * 3600
REFUSED_STATUS = (401, 403)
REFUSED_REASONS = ("logged-out", "authentication")
# The health journal shows the line dropping repeatedly: rest it.
FLAP_STATUS = (428, 500, 503, 515)
FLAP_WINDOW_SECONDS = 3600
FLAP_COUNT = 4
FLAP_HOLD_SECONDS = 6 * 3600
# After a gateway restart (a new run in the health journal), no posts until the
# line has been connected this long.
RESTART_QUIET_SECONDS = 45 * 60
# How far back the health journal is read.
HEALTH_LOOKBACK_SECONDS = 48 * 3600
# A line WhatsApp refused comes back slowly: posts allowed on each day after it
# reconnects (day 0 is the day of the first connect after the refusal), then the
# normal budget. The health journal keeps 14 days, which bounds how far back a
# refusal is found.
WARMUP_RAMP = (0, 0, 0, 10, 20, 40)
WARMUP_LOOKBACK_SECONDS = 14 * 86400


def _warn(message):
    sys.stderr.write("LINE GUARD: %s\n" % message)


def _account_file(account):
    """A file-name-safe form of an account id."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(account)) or "_"


def _stamp(epoch, zone):
    return datetime.datetime.fromtimestamp(epoch, zone).strftime("%Y-%m-%d %H:%M %Z")


def parse_window(value):
    """``"07:30-20:00"`` -> ``((7, 30), (20, 0))``; ``off`` -> None.

    Raises ValueError for anything else."""
    text = (value or "").strip().lower()
    if text in ("off", "none", "0"):
        return None
    match = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", text)
    if not match:
        raise ValueError("expected HH:MM-HH:MM or off, got %r" % value)
    h1, m1, h2, m2 = (int(part) for part in match.groups())
    if not (0 <= h1 <= 23 and 0 <= h2 <= 24 and m1 < 60 and m2 < 60):
        raise ValueError("bad time in %r" % value)
    if (h2, m2) > (24, 0) or (h1, m1) >= (h2, m2):
        raise ValueError("window %r must start before it ends, within one day" % value)
    return ((h1, m1), (h2, m2))


class NoGuard:
    """Allows everything. Used where there is no gateway to protect."""

    active = False
    describe = "off"

    def window_closed(self):
        return None

    def blocked(self, account):
        return None

    def hold(self, account, seconds, reason):
        pass

    def reserve(self, day, account, who):
        return True, None

    def release(self, day, account, who):
        pass

    @contextlib.contextmanager
    def turn(self, account):
        yield True


class Guard:
    active = True

    def __init__(self, root, env=None, now=None, sleep=None, rng=None):
        env = os.environ if env is None else env
        self.dir = os.path.join(root, "runtime", "promo-lines")
        self.health_dir = os.path.join(root, "runtime", "whatsapp-health")
        self.env = env
        self.now = now or time.time
        self.sleep = sleep or time.sleep
        self.rng = rng or random
        self.zone = ZoneInfo(env.get("PROMO_SEND_WINDOW_TZ") or DEFAULT_ZONE)
        try:
            self.window = parse_window(env.get("PROMO_SEND_WINDOW") or DEFAULT_WINDOW)
        except ValueError as ex:
            _warn("ignoring PROMO_SEND_WINDOW (%s); using %s" % (ex, DEFAULT_WINDOW))
            self.window = parse_window(DEFAULT_WINDOW)
        self.spacing = self._seconds("PROMO_LINE_MIN_SPACING_SECONDS", DEFAULT_MIN_SPACING)
        self.turn_wait = self._seconds("PROMO_LINE_TURN_WAIT_SECONDS", DEFAULT_TURN_WAIT)

    @property
    def describe(self):
        window = ("%02d:%02d-%02d:%02d %s" % (self.window[0] + self.window[1] + (self.zone.key,))
                  if self.window else "no send window")
        return "on (%s, %s posts/line/day, %.0f-%.0f s apart)" % (
            window, self.env.get("PROMO_LINE_DAILY_BUDGET") or DEFAULT_DAILY_BUDGET,
            self.spacing, 2 * self.spacing)

    def _seconds(self, name, default):
        raw = self.env.get(name)
        if raw in (None, ""):
            return default
        try:
            value = float(raw)
        except ValueError:
            value = -1.0
        if not (0 <= value < float("inf")):
            _warn("ignoring %s=%r" % (name, raw))
            return default
        return value

    # ------------------------------------------------------------ window ----
    def window_closed(self):
        """None while posting is allowed, else why not."""
        if self.window is None:
            return None
        local = datetime.datetime.fromtimestamp(self.now(), self.zone)
        minute = local.hour * 60 + local.minute
        (h1, m1), (h2, m2) = self.window
        if h1 * 60 + m1 <= minute < h2 * 60 + m2:
            return None
        return ("outside the send window %02d:%02d-%02d:%02d %s (now %s)"
                % (h1, m1, h2, m2, self.zone.key, local.strftime("%H:%M")))

    # ------------------------------------------------------------ budget ----
    def _env_budget(self, key):
        """``(set, value)`` for one budget variable; value None means ``off``."""
        raw = self.env.get(key)
        if raw in (None, ""):
            return False, None
        if raw.strip().lower() == "off":
            return True, None
        try:
            value = int(raw)
        except ValueError:
            value = -1
        if value >= 0:
            return True, value
        _warn("ignoring %s=%r" % (key, raw))
        return False, None

    def budget(self, account):
        """Posts a day allowed from ``account``, or None for no limit."""
        name = "PROMO_LINE_DAILY_BUDGET_%s" % _account_file(account).upper().replace("-", "_")
        found, value = self._env_budget(name)
        if found:
            return value  # set for this line: wins over the warm-up
        found, value = self._env_budget("PROMO_LINE_DAILY_BUDGET")
        base = value if found else DEFAULT_DAILY_BUDGET
        ramp, _ = self.warmup(account)
        if ramp is None:
            return base
        return ramp if base is None else min(ramp, base)

    def warmup(self, account):
        """``(posts allowed today, why)`` while ``account`` is warming up after
        WhatsApp refused it, else ``(None, None)``."""
        now = self.now()
        events = self._events(account, now - WARMUP_LOOKBACK_SECONDS)
        refused = [e for e in events if e.get("event") in ("setup_failure", "disconnected")
                   and not e.get("planned")
                   and (e.get("statusCode") in REFUSED_STATUS or e.get("reason") in REFUSED_REASONS)]
        if not refused:
            return None, None
        since = refused[-1]["_at"]
        back = next((e for e in events if e.get("event") == "connected" and e["_at"] > since), None)
        if back is None:
            return 0, ("refused at %s and not reconnected since"
                       % _stamp(since, self.zone))
        days = (datetime.datetime.fromtimestamp(now, self.zone).date()
                - datetime.datetime.fromtimestamp(back["_at"], self.zone).date()).days
        if days >= len(WARMUP_RAMP):
            return None, None
        return WARMUP_RAMP[days], ("warming up after being refused: day %d since it "
                                   "reconnected at %s" % (days, _stamp(back["_at"], self.zone)))

    def _ledger(self, day):
        return os.path.join(self.dir, "sends", "%s.json" % day.isoformat())

    def reserve(self, day, account, who):
        """Count one post from ``account`` on ``day``.

        ``(True, None)`` when granted; ``(False, why)`` when the line has used
        its budget or the count can't be kept (fails closed)."""
        budget = self.budget(account)
        outcome = []

        def mutate(ledger):
            accounts = ledger.get("accounts")
            if not isinstance(accounts, dict):
                accounts = {}
            entry = accounts.get(account)
            entry = entry if isinstance(entry, dict) else {}
            posts = entry.get("posts")
            posts = posts if isinstance(posts, int) and not isinstance(posts, bool) and posts >= 0 else 0
            if budget is not None and posts >= budget:
                outcome.append((False, "line %r has used its %d posts for %s"
                                % (account, budget, day.isoformat())))
                return False
            by = entry.get("by") if isinstance(entry.get("by"), dict) else {}
            by[who] = (by.get(who) or 0) + 1
            accounts[account] = {"posts": posts + 1, "by": by}
            ledger["version"] = 1
            ledger["accounts"] = accounts
            outcome.append((True, None))
            return True

        path = self._ledger(day)
        try:
            if os.path.exists(path):
                with open(path) as handle:
                    json.load(handle)  # corrupt -> refuse rather than restart the count at 0
            with json_store.file_lock(path) as locked:
                if not locked:
                    raise OSError("could not lock %s" % path)
                ledger = json_store.load_json(path, {})
                if mutate(ledger):
                    json_store.write_json_atomic(path, ledger)
        except (OSError, ValueError) as ex:
            return False, ("line %r send count unavailable (%s: %s); not sending"
                           % (account, type(ex).__name__, ex))
        return outcome[0] if outcome else (False, "line %r send count unavailable" % account)

    def release(self, day, account, who):
        """Give back a post :meth:`reserve` counted for a send that didn't
        happen. Best-effort."""
        def mutate(ledger):
            entry = (ledger.get("accounts") or {}).get(account)
            if not isinstance(entry, dict) or not entry.get("posts"):
                return False
            by = entry.get("by") if isinstance(entry.get("by"), dict) else {}
            if not by.get(who):
                return False
            by[who] -= 1
            if not by[who]:
                by.pop(who)
            entry["posts"] -= 1
            entry["by"] = by
            return True

        try:
            json_store.locked_update_json(self._ledger(day), mutate, default={})
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def sent_today(self, day, account):
        entry = (json_store.load_json(self._ledger(day), {}).get("accounts") or {}).get(account)
        return entry.get("posts", 0) if isinstance(entry, dict) else 0

    # ------------------------------------------------------------- holds ----
    def _hold_path(self, account):
        return os.path.join(self.dir, "holds", "%s.json" % _account_file(account))

    def _read_hold(self, account):
        """The hold record, ``{}`` when there is none; raises ValueError/OSError
        when the file exists but can't be read."""
        path = self._hold_path(account)
        if not os.path.exists(path):
            return {}
        with open(path) as handle:
            record = json.load(handle)
        if not isinstance(record, dict):
            raise ValueError("not an object")
        return record

    def hold(self, account, seconds, reason):
        """Stop ``account`` for ``seconds`` from now. An existing longer hold
        stands."""
        now = self.now()
        try:
            record = self._read_hold(account)
        except (OSError, ValueError):
            record = {}
        until = now + seconds
        if (record.get("until") or 0) >= until:
            return
        record.update({"until": until, "since": now, "reason": reason})
        try:
            json_store.locked_write_json_atomic(self._hold_path(account), record)
        except OSError as ex:
            _warn("could not record a hold on %r (%s); it applies to this run only" % (account, ex))
        _warn("holding line %r until %s: %s" % (account, _stamp(until, self.zone), reason))

    def clear(self, account):
        """Lift any hold on ``account``. Health events up to now are treated as
        seen, so the same events don't put the hold straight back."""
        now = self.now()
        json_store.locked_write_json_atomic(self._hold_path(account),
                                            {"until": 0, "cleared_at": now})

    def blocked(self, account):
        """None when ``account`` may post, else why not."""
        try:
            record = self._read_hold(account)
        except (OSError, ValueError) as ex:
            return ("hold file for line %r is unreadable (%s); not sending until "
                    "it is fixed or cleared" % (account, ex))
        now = self.now()
        if (record.get("until") or 0) > now:
            return "line %r is on hold until %s: %s" % (
                account, _stamp(record["until"], self.zone), record.get("reason") or "no reason recorded")
        return self._health(account, now, record.get("cleared_at") or 0)

    # ------------------------------------------------------------ health ----
    def _events(self, account, since):
        """The health journal's records for ``account`` newer than ``since``,
        oldest first. Missing or unreadable files read as no events."""
        out = []
        start = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).date()
        end = datetime.datetime.fromtimestamp(self.now(), datetime.timezone.utc).date()
        day = start
        while day <= end:
            path = os.path.join(self.health_dir, "events-%s.jsonl" % day.isoformat())
            day += datetime.timedelta(days=1)
            try:
                with open(path) as handle:
                    lines = handle.readlines()
            except OSError:
                continue
            for line in lines:
                try:
                    record = json.loads(line)
                    stamp = datetime.datetime.fromisoformat(
                        record["timestamp"].replace("Z", "+00:00")).timestamp()
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                if record.get("accountId") == account and stamp > since:
                    record["_at"] = stamp
                    out.append(record)
        out.sort(key=lambda r: r["_at"])
        return out

    def _health(self, account, now, cleared_at):
        events = self._events(account, max(cleared_at, now - HEALTH_LOOKBACK_SECONDS))
        problems = [e for e in events if e.get("event") in ("setup_failure", "disconnected")
                    and not e.get("planned")]
        refused = [e for e in problems if e.get("statusCode") in REFUSED_STATUS
                   or e.get("reason") in REFUSED_REASONS]
        if refused:
            last = refused[-1]
            if last["_at"] + REFUSED_HOLD_SECONDS > now:
                self.hold(account, last["_at"] + REFUSED_HOLD_SECONDS - now,
                          "WhatsApp refused the line (status %s, %s) at %s"
                          % (last.get("statusCode"), last.get("reason"), _stamp(last["_at"], self.zone)))
                return self.blocked(account)
        flaps = [e for e in problems if e.get("statusCode") in FLAP_STATUS
                 and e["_at"] > now - FLAP_WINDOW_SECONDS]
        if len(flaps) >= FLAP_COUNT:
            self.hold(account, FLAP_HOLD_SECONDS,
                      "%d connection drops in the last hour (status %s)"
                      % (len(flaps), ", ".join(sorted({str(e.get("statusCode")) for e in flaps}))))
            return self.blocked(account)
        connects = [e for e in events if e.get("event") == "connected"]
        if connects:
            run = connects[-1].get("runId") or connects[-1].get("deploymentId")
            if run:
                first = next(e for e in connects if (e.get("runId") or e.get("deploymentId")) == run)
                # Only a restart we saw: if the run's first connect is older than
                # the lookback, it's long settled.
                if first["_at"] + RESTART_QUIET_SECONDS > now:
                    return ("line %r reconnected after a gateway restart at %s; "
                            "quiet until %s" % (account, _stamp(first["_at"], self.zone),
                                                _stamp(first["_at"] + RESTART_QUIET_SECONDS, self.zone)))
        return None

    # -------------------------------------------------------------- turn ----
    @contextlib.contextmanager
    def turn(self, account):
        """Hold ``account``'s send lock for one post, once a random 1-2x
        ``spacing`` has passed since its last post from any run. Yields False (don't send)
        when the lock can't be had."""
        if fcntl is None:
            yield True
            return
        locks = os.path.join(self.dir, "locks")
        name = _account_file(account)
        try:
            os.makedirs(locks, exist_ok=True)
            handle = open(os.path.join(locks, name + ".lock"), "a+")
        except OSError as ex:
            _warn("send lock for %r unavailable (%s); not sending" % (account, ex))
            yield False
            return
        try:
            waited = 0.0
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if waited >= self.turn_wait:
                        _warn("line %r busy with another campaign for %.0f s; deferring"
                              % (account, waited))
                        yield False
                        return
                    self.sleep(2.0)
                    waited += 2.0
            last_path = os.path.join(locks, name + ".last")
            last = json_store.load_json(last_path, {}).get("at") or 0
            gap = self.rng.uniform(self.spacing, 2 * self.spacing)
            wait = gap - (self.now() - last)
            if wait > 0:
                self.sleep(min(wait, gap))
            try:
                yield True
            finally:
                try:
                    json_store.write_json_atomic(last_path, {"at": self.now()})
                except OSError:
                    pass
        finally:
            handle.close()


def default_guard(env=None, sleep=None, rng=None):
    """The guard for this process: a :class:`Guard` on Railway or with
    ``PROMO_LINE_GUARD=on``, else :class:`NoGuard`."""
    env = os.environ if env is None else env
    switch = (env.get("PROMO_LINE_GUARD") or "").strip().lower()
    if switch == "off":
        return NoGuard()
    if switch == "on" or env.get("RAILWAY_DEPLOYMENT_ID"):
        return Guard(env.get("OPENCLAW_STATE_DIR") or DEFAULT_STATE_DIR, env=env, sleep=sleep, rng=rng)
    return NoGuard()


def main(argv):
    """``line_guard.py status [account...]`` / ``clear <account>``."""
    guard = Guard(os.environ.get("OPENCLAW_STATE_DIR") or DEFAULT_STATE_DIR)
    if len(argv) >= 2 and argv[0] == "clear":
        for account in argv[1:]:
            guard.clear(account)
            print("cleared hold on %s" % account)
        return 0
    if argv and argv[0] == "status":
        accounts = argv[1:] or ["default"]
        today = datetime.datetime.now(guard.zone).date()
        print("guard: %s" % guard.describe)
        print("window: %s" % (guard.window_closed() or "open"))
        for account in accounts:
            budget = guard.budget(account)
            _, warming = guard.warmup(account)
            print("%s: %s; %d/%s posts today%s" % (
                account, guard.blocked(account) or "may post",
                guard.sent_today(today, account), "-" if budget is None else budget,
                " (%s)" % warming if warming else ""))
        return 0
    sys.stderr.write("usage: line_guard.py status [account...] | clear <account>...\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
