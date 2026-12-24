"""Posting a campaign's Facebook groups during its scheduled run.

``console_campaigns.run_campaign`` calls :func:`run` beside the WhatsApp
broadcast, so one scheduled job covers both channels and stays one tracked run.
It posts the campaign's own captions and pictures to every ``<id>@facebook``
group in it (``promo_membership.facebook_targets``), through the Facebook line
that group is on, by driving a headless browser (``facebook_groups.mjs``).

Facebook restricts accounts that post the same thing into many groups, so this
is deliberately slow and small, per line and across campaigns:

* one post at a time per line, at least a random 120-240 s apart (env
  ``FACEBOOK_GAP_MIN`` / ``FACEBOOK_GAP_MAX``), even when two campaigns share it;
* at most ``FACEBOOK_DAILY_POSTS_PER_LINE`` (default 10) posts per line per day;
* nothing is ever retried. A post that was clicked but never confirmed is
  recorded as sent, the same rule the WhatsApp engine applies to an uncertain
  dispatch, because posting it twice is worse than missing it once.

Stop rules, per line: Facebook asking the account to sign in again marks the line
signed out (``facebook_lines`` status, which the roster reads) and stops it;
Facebook refusing the action stops it for the run; a page that did not look as
expected skips that group and goes on.

Captions render exactly as on WhatsApp (variant rotation, ``{ref_link}``,
tracked links) with the workspace's contact line as the number to chat to, since
a Facebook line has none. WhatsApp's ``*bold*`` and ``_italic_`` markers would
show as literal characters on Facebook, so they are removed.

Std-lib only.
"""
import datetime as dt
import fcntl
from functools import partial
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import threading
import time

import facebook_lines
import promo_membership
import facebook_target_holds
import channel_delivery_state

DRIVER = Path(__file__).resolve().parent / "facebook_groups.mjs"
DRIVER_TIMEOUT_SECONDS = 300
# What one post costs on top of its gap: starting the browser, opening the
# group, uploading pictures, waiting for Facebook to confirm.
POST_SECONDS = 90
DEFAULT_GAP = (120, 240)
DEFAULT_DAILY_POSTS = 10
STATE_FILE = "facebook-state.json"
LOG_FILE = "facebook-log.jsonl"
STOPS_LINE = ("session", "blocked", "usage")
SENT = ("posted", "pending", "uncertain")


def gap_bounds(env=None):
    env = os.environ if env is None else env
    try:
        low = int(env.get("FACEBOOK_GAP_MIN") or DEFAULT_GAP[0])
        high = int(env.get("FACEBOOK_GAP_MAX") or DEFAULT_GAP[1])
    except ValueError:
        return DEFAULT_GAP
    low = max(60, low)
    return (low, max(low, high))


def daily_limit(env=None):
    env = os.environ if env is None else env
    try:
        value = int(env.get("FACEBOOK_DAILY_POSTS_PER_LINE") or DEFAULT_DAILY_POSTS)
    except ValueError:
        return DEFAULT_DAILY_POSTS
    return max(1, value)


def timeout_seconds(membership, slug, env=None):
    """How long the Facebook half of ``slug``'s run can take, 0 when it has none.

    Lines post in parallel, so it is the busiest line's share: each of its
    posts (up to the daily limit) after the longest gap, plus the post itself."""
    if not facebook_lines.enabled(env):
        return 0
    daily, weekly = promo_membership.groups_for_promo(membership, slug, channel=promo_membership.FACEBOOK)
    per_line = {}
    all_groups = promo_membership.groups(membership)
    for key in list(daily) + list(weekly):
        line = (all_groups.get(key) or {}).get("account")
        per_line[line] = per_line.get(line, 0) + 1
    if not per_line:
        return 0
    busiest = min(max(per_line.values()), daily_limit(env))
    return busiest * (gap_bounds(env)[1] + POST_SECONDS)


def strip_whatsapp_markup(text):
    """``*Sale*`` -> ``Sale``, ``_now_`` -> ``now``, ``~old~`` -> ``old``: WhatsApp's
    inline styling, which Facebook would show literally. A marker is styling only
    when it wraps a run of text on one line with no space just inside it, so
    ``5 * 3`` and ``file_name_v2`` are left alone."""
    for mark in ("*", "_", "~"):
        quoted = re.escape(mark)
        text = re.sub(r"(?<![\w%s])%s(?=\S)([^%s\n]*?\S)%s(?![\w%s])" % (quoted, quoted, quoted, quoted, quoted),
                      r"\1", text)
    return text


def todays_targets(membership, slug, day):
    """``{line: [group key]}`` to post to on ``day``. A weekly-limited group is in
    only on one of its weekdays."""
    import promo_broadcast
    targets, weekly = promo_membership.facebook_targets(membership, slug)
    out = {}
    for line, keys in targets.items():
        kept = []
        for key in keys:
            days = weekly.get(key)
            if days and day.weekday() not in {promo_broadcast._parse_weekday(d) for d in days}:
                continue
            kept.append(key)
        if kept and facebook_lines.is_line_id(line):
            out[line] = kept
    return out


def contact_number(membership, tracking):
    """The WhatsApp number a Facebook post's chat link points at."""
    numbers = promo_membership.account_numbers(membership)
    contact = ((membership or {}).get("defaults") or {}).get("contact_account")
    return (numbers.get(contact) or numbers.get(promo_membership.DEFAULT_ACCOUNT)
            or next(iter(numbers.values()), None) or (tracking or {}).get("number"))


def call_driver(request, env=None, timeout=DRIVER_TIMEOUT_SECONDS):
    """Run one driver operation; always returns its JSON answer as a dict."""
    try:
        done = subprocess.run(["node", str(DRIVER)], input=json.dumps(request).encode(), capture_output=True,
                              timeout=timeout, env=dict(os.environ if env is None else env))
        answer = json.loads(done.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        if isinstance(answer, dict) and isinstance(answer.get("ok"), bool):
            return answer
        raise ValueError("unexpected answer")
    except subprocess.TimeoutExpired:
        # The browser was killed mid-step: if that step was Post, it may exist.
        return {"ok": False, "kind": "uncertain", "error": "The browser did not finish within %d s." % timeout}
    except (ValueError, IndexError) as exc:
        return {"ok": False, "kind": "uncertain" if request.get("op") == "post" else "usage",
                "error": "The Facebook driver returned no usable confirmation (%s)." % type(exc).__name__}
    except OSError as exc:
        return {"ok": False, "kind": "uncertain" if request.get("op") == "post" else "usage",
                "error": "The Facebook driver could not finish (%s)." % type(exc).__name__}


class LineLedger:
    """Per-line posting record shared by every campaign: today's count and the
    time of the last post, under a lock held for one post at a time."""

    def __init__(self, line, env=None, now=time.time, sleep=time.sleep):
        self.dir = facebook_lines.line_dir(line, env)
        self.now = now
        self.sleep = sleep

    def __enter__(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.lock = (self.dir / "post.lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.lock, fcntl.LOCK_UN)
        self.lock.close()

    def read(self, day):
        try:
            data = json.loads((self.dir / "ledger.json").read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        return {"day": str(day), "posts": data.get("posts", 0) if data.get("day") == str(day) else 0,
                "lastPostAt": float(data.get("lastPostAt") or 0)}

    def record(self, day):
        data = self.read(day)
        data.update(posts=data["posts"] + 1, lastPostAt=self.now())
        tmp = self.dir / ".ledger.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.dir / "ledger.json")

    def wait_gap(self, day, gap):
        due = self.read(day)["lastPostAt"] + gap
        while True:
            remaining = due - self.now()
            if remaining <= 0:
                return
            self.sleep(min(remaining, 30))


def image_files(campaign, paths):
    return [{"path": str(path), "contentType": image["contentType"], "filename": image["filename"]}
            for image, path in zip(campaign.get("images") or [], paths)]


def run(*, slug, campaign, membership, day, image_paths, state_dir, argv=None, env=None,
        driver=call_driver, now=time.time, sleep=time.sleep, out=None, rng=random,
        only_target=None, dispatch=None):
    """Post ``slug`` to its Facebook groups. Returns 0, or 1 when any group
    failed or a line had to stop; ``None`` when there is nothing to do."""
    env = os.environ if env is None else env
    out = out or sys.stdout
    argv = argv or []
    if not facebook_lines.enabled(env) or "--refs" in argv:
        return None
    import random_delivery
    if dispatch is None and "--dry-run" not in argv and random_delivery.enabled(membership):
        return 0
    fixed_epoch = random_delivery.ownership(env).get("epoch")
    targets = todays_targets(membership, slug, day)
    if only_target is not None:
        targets = {line: [key for key in keys if key == only_target] for line, keys in targets.items()}
        targets = {line: keys for line, keys in targets.items() if keys}
    if not targets:
        return None
    import promo_broadcast
    variants = promo_broadcast._variants(campaign["captions"])
    tracking = campaign.get("tracking") or None
    number = contact_number(membership, tracking)
    images = image_files(campaign, image_paths)
    state_path = Path(state_dir) / STATE_FILE
    state_lock = threading.Lock()
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    sent = state.get("sent") if isinstance(state.get("sent"), dict) else {}
    names = {key: (promo_membership.groups(membership).get(key) or {}).get("name") or key for keys in targets.values() for key in keys}

    click_base = click_store = None
    if campaign.get("trackClicks", True) and "--dry-run" not in argv:
        import campaign_clicks
        try:
            click_base = campaign_clicks.base_url(env)
        except ValueError:
            click_base = None
        click_store = campaign_clicks.ClickStore() if click_base else None

    def caption(key):
        wrap = partial(promo_broadcast._tracked_link, click_base, click_store, slug, key, names[key]) if click_store else None
        weekly = (promo_membership.groups(membership).get(key) or {}).get("weekly", {}).get(slug)
        allowed = {promo_broadcast._parse_weekday(d) for d in weekly} if weekly else None
        _, text, _ = promo_broadcast.caption_for(key, variants, day=day, allowed=allowed, tracking=tracking,
                                                 bot_number=number, wrap_link=wrap)
        return strip_whatsapp_markup(text)

    if "--dry-run" in argv:
        for line, keys in targets.items():
            out.write("[facebook] %s: %d group(s) on %s%s\n" % (slug, len(keys), line,
                      "" if facebook_lines.signed_in(line, env) else " (signed out: would not post)"))
            for key in keys:
                done = " (already posted today)" if sent.get(key) == str(day) else ""
                out.write("[facebook]   %s %s%s\n    %s\n" % (key, names[key], done, caption(key).replace("\n", "\n    ")))
        return 0

    failures = []

    def log(entry):
        import delivery_receipts
        delivery_receipts.target("facebook", entry["group"], entry["outcome"], env=env)
        with state_lock:
            with (Path(state_dir) / LOG_FILE).open("a") as handle:
                handle.write(json.dumps(dict(entry, at=facebook_lines.stamp(now()), campaign=slug)) + "\n")

    def mark_sent(key, outcome):
        with state_lock:
            sent[key] = str(day)
            channel_delivery_state.record(state_path, Path(state_dir) / LOG_FILE, key, day, outcome)

    def post_line(line, keys):
        if not facebook_lines.signed_in(line, env):
            out.write("[facebook] %s: %s is signed out; push its session again. Skipped %d group(s).\n" % (slug, line, len(keys)))
            failures.append(line)
            return
        for key in keys:
            if sent.get(key) == str(day):
                if dispatch:
                    previous = (state.get("deliveries") or {}).get(key, {}).get("outcome", "uncertain")
                    dispatch.observe(previous)
                continue
            hold = facebook_target_holds.held(line, key, env)
            if hold:
                log({"line": line, "group": key, "outcome": "held", "error": hold["reason"]})
                failures.append(key)
                continue
            with LineLedger(line, env, now=now, sleep=sleep) as ledger:
                if ledger.read(day)["posts"] >= daily_limit(env):
                    out.write("[facebook] %s: %s reached its %d posts today; stopping.\n" % (slug, line, daily_limit(env)))
                    return
                gap = rng.uniform(*gap_bounds(env))
                if dispatch and ledger.read(day)["lastPostAt"] + gap >= dispatch.task["deadline"]:
                    return
                ledger.wait_gap(day, gap)
                request = {"op": "post", "statePath": str(facebook_lines.session_path(line, env)),
                                 "screenshotDir": str(facebook_lines.line_dir(line, env) / "screenshots"),
                                 "groupId": facebook_lines.group_id(key), "text": caption(key), "images": images}
                import random_delivery
                if dispatch and not dispatch.authorize(line):
                    return
                if dispatch:
                    request["expiresAt"] = dispatch.task["deadline"] * 1000
                def reserve_attempt():
                    return channel_delivery_state.record(state_path, Path(state_dir) / LOG_FILE, key, day, "uncertain", reserve=True)
                reserved = reserve_attempt() if dispatch else random_delivery.fixed_reserve(
                    random_delivery.identity(str(day), slug, "daily", "facebook", key), reserve_attempt, env, expected_epoch=fixed_epoch)
                if not reserved:
                    continue
                import delivery_receipts
                delivery_receipts.target("facebook", key, "uncertain", env=env)
                try:
                    answer = driver(request, env)
                except Exception:
                    answer = {"ok": False, "kind": "uncertain", "error": "Facebook send stopped without a delivery confirmation."}
                outcome = answer["result"]["status"] if answer.get("ok") else answer.get("kind", "page")
                if outcome not in (*SENT, "session", "blocked", "usage", "page"):
                    outcome = "uncertain"
                if outcome == "page" and "No post box" in (answer.get("error") or ""):
                    facebook_target_holds.update(line, key, reason="No post box was found. Verify the group address, membership and posting permissions before resuming.", env=env)
                if dispatch:
                    dispatch.observe(outcome if outcome in SENT else "failed")
                if outcome in SENT:
                    ledger.record(day)
                    mark_sent(key, outcome)
                else:
                    channel_delivery_state.failed(state_path, key, day)
            log({"line": line, "group": key, "outcome": outcome, "error": answer.get("error"),
                 "screenshot": answer.get("screenshot")})
            if outcome in ("posted", "pending"):
                out.write("[facebook] %s: %s %s (%s)\n" % (slug, outcome, names[key], key))
                continue
            failures.append(key)
            out.write("[facebook] %s: %s failed (%s): %s\n" % (slug, key, outcome, answer.get("error")))
            if outcome == "session":
                facebook_lines.write_status(line, env, signedIn=False, checkedAt=facebook_lines.stamp(now()),
                                            error=answer.get("error"), source="post")
            if outcome in STOPS_LINE:
                return

    threads = [threading.Thread(target=post_line, args=(line, keys), name="facebook-" + line)
               for line, keys in targets.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return 1 if failures else 0
