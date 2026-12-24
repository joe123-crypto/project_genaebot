"""Posting a campaign's Telegram chats during its scheduled run.

``console_campaigns.run_campaign`` calls :func:`run` beside the WhatsApp
broadcast (and the Facebook posts), so one scheduled job covers every channel
and stays one tracked run. It posts the campaign's own captions and pictures to
every ``<id>@telegram`` chat in it, through the Telegram line that chat is on,
with the MTProto driver ``telegram_groups.mjs``.

Telegram limits accounts that people report as spam (``PEER_FLOOD``), so this is
paced per line and across campaigns, like Facebook:

* one post at a time per line, a random 60-180 s apart (env
  ``TELEGRAM_GAP_MIN`` / ``TELEGRAM_GAP_MAX``, floor 30), even when two
  campaigns share it;
* at most ``TELEGRAM_DAILY_POSTS_PER_LINE`` (default 30) posts per line per day;
* one post per chat per campaign per day;
* a send that may have reached Telegram is never repeated. A send Telegram
  refused with a short FLOOD_WAIT is retried once by the driver, since a
  refusal sent nothing.

A line's chat list (its peers and access hashes) is read again before posting
when it is over three days old, so posting never waits on a manual refresh.

Stop rules, per line: a session Telegram signed out marks the line signed out
(the roster reads it) and stops it; Telegram limiting the account stops it for
the run; a chat that refuses the post is skipped and the line goes on.

Captions render exactly as on WhatsApp (variants, ``{ref_link}``, tracked
links), and WhatsApp's ``*bold*`` / ``_italic_`` / ``~strike~`` become Telegram
formatting in the driver.

Std-lib only.
"""
from functools import partial
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import threading
import time

import facebook_delivery
import promo_membership
import telegram_lines
import channel_delivery_state

DRIVER = Path(__file__).resolve().parent / "telegram_groups.mjs"
DRIVER_TIMEOUT_SECONDS = 180
# What one post costs on top of its gap: connecting, uploading the pictures,
# Telegram's answer.
POST_SECONDS = 45
DEFAULT_GAP = (60, 180)
MIN_GAP = 30
DEFAULT_DAILY_POSTS = 30
# A line's chat list is read again before posting when it is older than this,
# so posting never depends on someone pressing Refresh, and a chat the account
# has joined since shows up. A chat missing from a list over an hour old also
# triggers it, once per run.
AUTO_REFRESH_SECONDS = 3 * 24 * 3600
MISSING_REFRESH_SECONDS = 3600
STATE_FILE = "telegram-state.json"
LOG_FILE = "telegram-log.jsonl"
STOPS_LINE = ("session", "blocked", "usage")
SENT = ("posted", "uncertain")


def gap_bounds(env=None):
    env = os.environ if env is None else env
    try:
        low = int(env.get("TELEGRAM_GAP_MIN") or DEFAULT_GAP[0])
        high = int(env.get("TELEGRAM_GAP_MAX") or DEFAULT_GAP[1])
    except ValueError:
        return DEFAULT_GAP
    low = max(MIN_GAP, low)
    return (low, max(low, high))


def daily_limit(env=None):
    env = os.environ if env is None else env
    try:
        value = int(env.get("TELEGRAM_DAILY_POSTS_PER_LINE") or DEFAULT_DAILY_POSTS)
    except ValueError:
        return DEFAULT_DAILY_POSTS
    return max(1, value)


def timeout_seconds(membership, slug, env=None):
    """How long the Telegram part of ``slug``'s run can take, 0 when it has none."""
    if not telegram_lines.enabled(env):
        return 0
    daily, weekly = promo_membership.groups_for_promo(membership, slug, channel=promo_membership.TELEGRAM)
    per_line = {}
    all_groups = promo_membership.groups(membership)
    for key in list(daily) + list(weekly):
        line = (all_groups.get(key) or {}).get("account")
        per_line[line] = per_line.get(line, 0) + 1
    if not per_line:
        return 0
    busiest = min(max(per_line.values()), daily_limit(env))
    # Plus one chat-list refresh before the first post.
    return busiest * (gap_bounds(env)[1] + POST_SECONDS) + DRIVER_TIMEOUT_SECONDS


def todays_targets(membership, slug, day):
    """``{line: [chat key]}`` to post to on ``day``. A weekly-limited chat is in
    only on one of its weekdays."""
    import promo_broadcast
    targets, weekly = promo_membership.channel_targets(membership, slug, promo_membership.TELEGRAM)
    out = {}
    for line, keys in targets.items():
        kept = []
        for key in keys:
            days = weekly.get(key)
            if days and day.weekday() not in {promo_broadcast._parse_weekday(d) for d in days}:
                continue
            kept.append(key)
        if kept and telegram_lines.is_line_id(line):
            out[line] = kept
    return out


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
        # Killed mid-request: if that request was a send, it may have arrived.
        return {"ok": False, "kind": "uncertain", "error": "Telegram did not answer within %d s." % timeout}
    except (ValueError, IndexError) as exc:
        return {"ok": False, "kind": "uncertain" if request.get("op") == "post" else "usage",
                "error": "The Telegram driver returned no usable confirmation (%s)." % type(exc).__name__}
    except OSError as exc:
        return {"ok": False, "kind": "uncertain" if request.get("op") == "post" else "usage",
                "error": "The Telegram driver could not finish (%s)." % type(exc).__name__}


class LineLedger(facebook_delivery.LineLedger):
    """facebook_delivery's per-line ledger (daily count, last post, one post at a
    time), kept in the Telegram line's own directory."""

    def __init__(self, line, env=None, now=time.time, sleep=time.sleep):
        self.dir = telegram_lines.line_dir(line, env)
        self.now = now
        self.sleep = sleep


def run(*, slug, campaign, membership, day, image_paths, state_dir, argv=None, env=None,
        driver=call_driver, now=time.time, sleep=time.sleep, out=None, rng=random,
        only_target=None, dispatch=None):
    """Post ``slug`` to its Telegram chats. Returns 0, or 1 when any chat failed
    or a line had to stop; ``None`` when there is nothing to do."""
    env = os.environ if env is None else env
    out = out or sys.stdout
    argv = argv or []
    if not telegram_lines.enabled(env) or "--refs" in argv:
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
    number = facebook_delivery.contact_number(membership, tracking)
    images = facebook_delivery.image_files(campaign, image_paths)
    state_path = Path(state_dir) / STATE_FILE
    state_lock = threading.Lock()
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    sent = state.get("sent") if isinstance(state.get("sent"), dict) else {}
    if "--dry-run" not in argv and state.get("version") != 2:
        channel_delivery_state.migrate_file(state_path, Path(state_dir) / LOG_FILE)
    all_groups = promo_membership.groups(membership)
    names = {key: (all_groups.get(key) or {}).get("name") or key for keys in targets.values() for key in keys}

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
        weekly = (all_groups.get(key) or {}).get("weekly", {}).get(slug)
        allowed = {promo_broadcast._parse_weekday(d) for d in weekly} if weekly else None
        _, text, _ = promo_broadcast.caption_for(key, variants, day=day, allowed=allowed, tracking=tracking,
                                                 bot_number=number, wrap_link=wrap)
        return text

    if "--dry-run" in argv:
        for line, keys in targets.items():
            out.write("[telegram] %s: %d chat(s) on %s%s\n" % (slug, len(keys), line,
                      "" if telegram_lines.signed_in(line, env) else " (signed out: would not post)"))
            for key in keys:
                done = " (already posted today)" if sent.get(key) == str(day) else ""
                out.write("[telegram]   %s %s%s\n    %s\n" % (key, names[key], done, caption(key).replace("\n", "\n    ")))
        return 0

    failures = []

    def log(entry):
        import delivery_receipts
        delivery_receipts.target("telegram", entry["group"], entry["outcome"], message_ids=entry.get("messageIds"), env=env)
        with state_lock:
            with (Path(state_dir) / LOG_FILE).open("a") as handle:
                handle.write(json.dumps(dict(entry, at=telegram_lines.stamp(now()), campaign=slug)) + "\n")

    def mark_sent(key, outcome, message_ids=None):
        with state_lock:
            sent[key] = str(day)
            channel_delivery_state.record(state_path, Path(state_dir) / LOG_FILE, key, day, outcome, message_ids)

    def post_line(line, keys):
        session = telegram_lines.read_session(line, env)
        if session is None or not telegram_lines.signed_in(line, env):
            out.write("[telegram] %s: %s is signed out; connect it again. Skipped %d chat(s).\n" % (slug, line, len(keys)))
            failures.append(line)
            return
        inventory = telegram_lines.read_inventory(line, env, max_age=None)
        age = telegram_lines.inventory_age(line, env, now())
        missing = any(key not in inventory and sent.get(key) != str(day) for key in keys)
        if age is None or age > AUTO_REFRESH_SECONDS or (missing and age > MISSING_REFRESH_SECONDS):
            with LineLedger(line, env, now=now, sleep=sleep):
                answer = driver({"op": "groups", "session": session, "limit": telegram_lines.INVENTORY_MAX_GROUPS}, env)
            if answer.get("ok"):
                telegram_lines.update_session(line, answer["result"].get("session"), env)
                inventory = telegram_lines.write_inventory(line, answer["result"].get("groups") or [], env, now=now())
                out.write("[telegram] %s: read %s's chats again (%d it can post in).\n" % (slug, line, len(inventory)))
            elif answer.get("kind") == "session":
                telegram_lines.write_status(line, env, signedIn=False, checkedAt=telegram_lines.stamp(now()),
                                            error=answer.get("error"), source="refresh")
                out.write("[telegram] %s: %s is signed out; connect it again. Skipped %d chat(s).\n" % (slug, line, len(keys)))
                failures.append(line)
                return
            else:
                # Post from the list it has; peers do not go stale.
                out.write("[telegram] %s: could not read %s's chats again (%s); using the saved list.\n"
                          % (slug, line, answer.get("error")))
        for key in keys:
            if sent.get(key) == str(day):
                if dispatch:
                    previous = (state.get("deliveries") or {}).get(key, {}).get("outcome", "uncertain")
                    dispatch.observe(previous)
                continue
            chat = inventory.get(key)
            if chat is None:
                # Saved settings outlive the inventory; without the chat's peer
                # there is nothing to send to until the line is refreshed.
                log({"line": line, "group": key, "outcome": "chat", "error": "not in the line's chat list"})
                out.write("[telegram] %s: %s is not in %s's chat list; refresh the line.\n" % (slug, key, line))
                failures.append(key)
                continue
            with LineLedger(line, env, now=now, sleep=sleep) as ledger:
                if channel_delivery_state.suppressed(state_path, key, day):
                    continue
                if ledger.read(day)["posts"] >= daily_limit(env):
                    out.write("[telegram] %s: %s reached its %d posts today; stopping.\n" % (slug, line, daily_limit(env)))
                    return
                gap = rng.uniform(*gap_bounds(env))
                if dispatch and ledger.read(day)["lastPostAt"] + gap >= dispatch.task["deadline"]:
                    return
                ledger.wait_gap(day, gap)
                request = {"op": "post", "session": session, "peer": chat["peer"], "text": caption(key),
                                 "images": images, "canSendMedia": chat.get("canSendMedia") is not False,
                                 "canAddWebPagePreviews": chat.get("canAddWebPagePreviews") is not False,
                                 "slowMode": chat.get("slowMode") is True}
                # Persist the duplicate barrier before crossing the transport
                # boundary. A killed process cannot safely repeat this send.
                import random_delivery
                if dispatch and not dispatch.authorize(line):
                    return
                if dispatch:
                    request["expiresAt"] = dispatch.task["deadline"] * 1000
                def reserve_attempt():
                    return channel_delivery_state.record(state_path, Path(state_dir) / LOG_FILE, key, day, "uncertain", reserve=True)
                reserved = reserve_attempt() if dispatch else random_delivery.fixed_reserve(
                    random_delivery.identity(str(day), slug, "daily", "telegram", key), reserve_attempt, env, expected_epoch=fixed_epoch)
                if not reserved:
                    continue
                import delivery_receipts
                delivery_receipts.target("telegram", key, "uncertain", env=env)
                try:
                    answer = driver(request, env)
                except Exception:
                    answer = {"ok": False, "kind": "uncertain", "error": "Telegram send stopped without a delivery confirmation."}
                outcome = answer["result"]["status"] if answer.get("ok") else answer.get("kind", "chat")
                if outcome not in (*SENT, "session", "blocked", "usage", "chat", "media"):
                    outcome = "uncertain"
                if dispatch:
                    dispatch.observe(outcome if outcome in SENT else "failed")
                if outcome in SENT:
                    ledger.record(day)
                    mark_sent(key, outcome, (answer.get("result") or {}).get("messageIds") or answer.get("messageIds"))
                else:
                    channel_delivery_state.failed(state_path, key, day)
            result = answer.get("result") or {}
            log({"line": line, "group": key, "outcome": outcome, "error": answer.get("error"),
                 "messageIds": result.get("messageIds") or answer.get("messageIds"), "note": result.get("note")})
            if outcome == "posted":
                out.write("[telegram] %s: posted %s (%s)%s\n" % (slug, names[key], key,
                          "; " + result["note"] if result.get("note") else ""))
                continue
            failures.append(key)
            out.write("[telegram] %s: %s failed (%s): %s\n" % (slug, key, outcome, answer.get("error")))
            if outcome == "session":
                telegram_lines.write_status(line, env, signedIn=False, checkedAt=telegram_lines.stamp(now()),
                                            error=answer.get("error"), source="post")
            if outcome in STOPS_LINE:
                return

    threads = [threading.Thread(target=post_line, args=(line, keys), name="telegram-" + line)
               for line, keys in targets.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return 1 if failures else 0
