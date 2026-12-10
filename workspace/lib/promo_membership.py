"""Single source of truth for the WhatsApp groups the bot advertises in.

Group presence is supplied by group_roster from the current WhatsApp inventories.
The groups collection in Firestore stores optional operator settings and campaign
intent; those documents alone never establish current membership. This module
operates on either raw settings for validation or the effective discovered roster
for display, caps and campaign sends. No observation writes the operator config.

Schema (``version: 1``)::

    {
      "version": 1,
      "defaults": {"activity": "normal", "caps_enabled": false,
                   "rotation_enabled": true,   # absent means true
                   "contact_account": "ads",
                   "bands": {"busy": [6, 10], "normal": [4, 6], "quiet": [1, 3]},
                   "accounts": {"default": {"number": "+263785632943"},
                                "ads": {"number": "+2637..."}}},
      "promos": {"cv": {"comment": "...", "weekly_comment": "..."}, ...},
      "groups": {
        "<jid>": {
          "name": "Buying and Selling" | null,
          "source": "whatsapp" | "operator" | "git",
          "status": "active" | "on-hold" | "admin-only" | "not-a-member",
          "activity": "busy" | "normal" | "quiet",
          "account": "default" | "ads",   # which WhatsApp line posts here
          "daily_cap": null | int,
          "promos": ["cv", "genaie", ...],
          "paused_promos": ["cv"],        # optional; each must be in promos
          "weekly": {"cv": ["mon", "thu"]},
          "note": "free-text, optional"
        }
      }
    }

``defaults.accounts`` maps each WhatsApp line the bot advertises from to the
number that identifies it. ``defaults.contact_account`` optionally selects the
shared advertised contact, independent of the sending account. A group's ``account`` names
its line; absent ⇒ the ``default`` line. Spreading groups across two accounts
keeps any one account from being a member of a suspiciously large number of
groups.

``status`` is what gates generation: only ``active`` groups reach a targets
file. ``promos`` is the *intent* and is kept even while a group is paused, so
flipping ``status`` back to ``active`` restores it without rediscovering which
campaigns it belonged to. ``paused_promos`` does the same for one campaign at a
time: a group stays assigned to a campaign it is paused for, takes no ad from it,
and gives it none of its daily cap turns.

Std-lib only (plus the sibling :mod:`promo_broadcast` for weekday parsing), so
it stays importable from the OpenClaw ``--command`` cron scripts.
"""

import json

import facebook_lines
import promo_broadcast
import telegram_lines

STATUSES = ("active", "on-hold", "admin-only", "not-a-member")
SOURCES = ("whatsapp", "operator", "git", "facebook", "telegram")
# Which groups a caller wants. Everything that sends on WhatsApp -- targets,
# caps, timeouts, pacing -- asks for WHATSAPP, the default, so a Facebook group
# (``<id>@facebook``, see facebook_lines) or a Telegram chat (``<id>@telegram``,
# see telegram_lines) can never reach the WhatsApp engine.
WHATSAPP = "whatsapp"
FACEBOOK = "facebook"
TELEGRAM = "telegram"
ALL = None
DEFAULT_ACTIVITY = "normal"
DEFAULT_BANDS = {"busy": (6, 10), "normal": (4, 6), "quiet": (1, 3)}
# The bot's original WhatsApp line. A group with no explicit ``account`` is
# advertised from, and advertises, this line; a second line is tagged per group
# under ``defaults.accounts`` so the group-load can be split across two numbers.
DEFAULT_ACCOUNT = "default"


def groups(m):
    """``{jid: entry}`` in the canonical sending order (the store's ``rank``)."""
    return dict((m or {}).get("groups") or {})


def promo_names(m):
    """Every campaign key named anywhere in the config, sorted. Includes keys
    that only appear under ``promos``/``weekly`` of a group, so a campaign
    cannot be silently invisible to validation by having no document."""
    out = set((m or {}).get("promos") or {})
    for entry in groups(m).values():
        out.update(entry.get("promos") or [])
        out.update(entry.get("weekly") or {})
    return sorted(out)


def status_of(entry):
    return str(entry.get("status") or "active")


def is_active(entry):
    return status_of(entry) == "active"


def activity_of(m, entry):
    """The group's activity tier, falling back to the shared default."""
    tier = entry.get("activity")
    if tier:
        return str(tier)
    return str(((m or {}).get("defaults") or {}).get("activity") or DEFAULT_ACTIVITY)


def bands(m):
    """``{tier: (low, high)}`` daily-cap bands, defaults filled in."""
    raw = ((m or {}).get("defaults") or {}).get("bands") or {}
    out = {}
    for tier, pair in DEFAULT_BANDS.items():
        got = raw.get(tier)
        if (isinstance(got, (list, tuple)) and len(got) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) for v in got)
                and got[0] <= got[1]):
            out[tier] = (int(got[0]), int(got[1]))
        else:
            out[tier] = pair
    for tier, pair in raw.items():
        if tier not in out and (isinstance(pair, (list, tuple)) and len(pair) == 2
                                and all(isinstance(v, int) and not isinstance(v, bool)
                                        for v in pair) and pair[0] <= pair[1]):
            out[str(tier)] = (int(pair[0]), int(pair[1]))
    return out


def caps_enabled(m):
    """Whether the per-group daily cap is active. Defaults to False, so
    deploying membership.json alone changes no sending behaviour."""
    return bool(((m or {}).get("defaults") or {}).get("caps_enabled"))


def rotation_enabled(m):
    """Whether a capped group's campaigns take turns.

    Absent means ON, unlike :func:`caps_enabled` above, which is ``bool()`` and
    so defaults off. The asymmetry is deliberate: caps were new behaviour that
    had to be opted into, whereas the rotation is what every capped group has
    always done, and a config written before this key existed must not be read
    as a request to pin every group to one fixed set of campaigns."""
    value = ((m or {}).get("defaults") or {}).get("rotation_enabled")
    return True if value is None else bool(value)


def accounts(m):
    """``{account_id: {"number": "+263..."}}`` from ``defaults.accounts``. The
    WhatsApp lines used to send ads, with their actual phone numbers.
    Empty when none are configured (then every group stays on the implicit
    default line and no per-account number is emitted)."""
    raw = ((m or {}).get("defaults") or {}).get("accounts") or {}
    out = {}
    if isinstance(raw, dict):
        for acct, cfg in raw.items():
            acct = str(acct).strip()
            if acct and isinstance(cfg, dict):
                out[acct] = cfg
    return out


def account_numbers(m):
    """``{account_id: advertised_number}`` for every configured account, in file
    order. This is carried verbatim into each targets.json so the send engine can
    resolve the shared contact account or, when absent, the posting account."""
    out = {}
    for acct, cfg in accounts(m).items():
        number = str(cfg.get("number") or "").strip()
        if number:
            out[acct] = number
    return out


def account_of(entry):
    """The WhatsApp account a group is advertised from. Absent ⇒ the default
    line."""
    return str((entry or {}).get("account") or DEFAULT_ACCOUNT)


def paused_of(entry):
    """The campaigns this group is paused for, while staying assigned to them.

    The per-campaign counterpart of ``status``: a group ``on-hold`` is out of
    every campaign, a campaign listed here is out of just that one. Either way the
    assignment in ``promos`` is kept, so resuming is a flip rather than a
    rediscovery of which campaigns the group belonged to."""
    if not isinstance(entry, dict):
        return frozenset()
    return frozenset(str(p) for p in (entry.get("paused_promos") or []))


def promos_for_group(m, jid):
    """Promo keys targeting ``jid``, in the order listed on the group. Empty for
    a group whose status is not ``active`` -- a paused group is in no campaign
    today even though its ``promos`` intent is preserved. A campaign the group is
    paused for is left out too, which is what stops it taking one of the group's
    daily cap turns while it cannot post."""
    entry = groups(m).get(jid)
    if not entry or not is_active(entry):
        return []
    paused = paused_of(entry)
    return [str(p) for p in (entry.get("promos") or []) if str(p) not in paused]


def channel_of_group(jid):
    """``"facebook"`` for a ``<id>@facebook`` group, ``"telegram"`` for a
    ``<id>@telegram`` chat, otherwise ``"whatsapp"``."""
    if facebook_lines.is_group(jid):
        return FACEBOOK
    if telegram_lines.is_group(jid):
        return TELEGRAM
    return WHATSAPP


def groups_for_promo(m, promo, include_paused=False, channel=WHATSAPP):
    """``(jids, weekly)`` for ``promo`` in the exact shape targets.json uses:
    ``jids`` is the daily list in membership order, and ``weekly`` is
    ``{jid: [weekday tokens]}`` for groups this promo posts to only on certain
    weekdays. A weekly-limited group is NOT repeated in ``jids`` (the engine
    folds the two together itself).

    A group paused for ``promo`` is left out: it is still assigned, but nothing is
    sent to it. ``include_paused`` keeps it, for a screen that lists a campaign's
    assignments -- where a paused one has to appear, or it cannot be resumed.
    Anything that decides where ads go must leave it False.

    ``channel`` picks WhatsApp groups (the default), Facebook groups, Telegram
    chats, or with ``ALL`` every channel."""
    jids = []
    weekly = {}
    for jid, entry in groups(m).items():
        if channel is not ALL and channel_of_group(jid) != channel:
            continue
        if (not include_paused and entry.get("canPost") is False) or not is_active(entry) or promo not in (entry.get("promos") or []):
            continue
        if not include_paused and promo in paused_of(entry):
            continue
        days = (entry.get("weekly") or {}).get(promo)
        if days:
            weekly[jid] = [str(d) for d in days]
        else:
            jids.append(jid)
    return jids, weekly


def facebook_targets(m, promo):
    """``{line: [group key, ...]}``: the Facebook groups ``promo`` posts to today,
    by the Facebook line that posts to each, in membership order. Weekly-limited
    groups are included only on one of their weekdays (``weekly`` is honoured the
    same way the WhatsApp engine honours it)."""
    return channel_targets(m, promo, FACEBOOK)


def channel_targets(m, promo, channel):
    """``facebook_targets`` for any channel whose groups name their line."""
    daily, weekly = groups_for_promo(m, promo, channel=channel)
    out = {}
    all_groups = groups(m)
    for jid in list(daily) + list(weekly):
        entry = all_groups.get(jid) or {}
        line = entry.get("postingAccount") or entry.get("account")
        if line:
            out.setdefault(str(line), []).append(jid)
    return out, weekly


def targets_payload(m, promo):
    """The full targets.json object for ``promo``, comments included."""
    meta = ((m or {}).get("promos") or {}).get(promo) or {}
    jids, weekly = groups_for_promo(m, promo)
    payload = {}
    if meta.get("comment"):
        payload["_comment"] = meta["comment"]
    payload["groups"] = jids
    if weekly:
        if meta.get("weekly_comment"):
            payload["_weekly_comment"] = meta["weekly_comment"]
        payload["weekly_groups"] = weekly
    # Per-group account tag (only for groups not on the default line) and the
    # account->number map. Contact routing is independent of sending.
    all_groups = groups(m)
    acct_map = {}
    for jid in list(jids) + list(weekly):
        acct = account_of(all_groups.get(jid) or {})
        if acct != DEFAULT_ACCOUNT:
            acct_map[jid] = acct
    if acct_map:
        payload["accounts"] = acct_map
    numbers = account_numbers(m)
    if numbers:
        payload["account_numbers"] = numbers
    contact_account = ((m or {}).get("defaults") or {}).get("contact_account")
    if contact_account is not None:
        payload["contact_account"] = contact_account
    return payload


def dumps_targets(payload):
    """Serialize a targets payload the way the hand-written files are formatted:
    two-space indent, UTF-8 (not \\u escapes), a trailing newline, and each
    weekly day list on one line while the main ``groups`` array stays one JID
    per line. Byte-stability is what lets CI diff a regenerated file against the
    committed one.

    Each day list is swapped for a sentinel string before dumping and the
    sentinel's quoted form is replaced by the inline array afterwards, so the
    one-line rendering never depends on matching indentation by hand."""
    inline = {}
    weekly = payload.get("weekly_groups") or {}
    if weekly:
        payload = dict(payload)
        payload["weekly_groups"] = swapped = {}
        for i, (jid, days) in enumerate(weekly.items()):
            token = "@@WEEKLY%d@@" % i
            swapped[jid] = token
            inline['"%s"' % token] = json.dumps(list(days), ensure_ascii=False)
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    for token, days in inline.items():
        text = text.replace(token, days)
    return text + "\n"


def validate(m):
    """Return a list of human-readable problems; empty means the file is sound.
    Used by the generator (which refuses to write a broken file) and by
    ``deploy/test_promo_membership.py``."""
    errors = []
    if not isinstance(m, dict):
        return ["membership file is not an object"]
    if m.get("version") != 1:
        errors.append("unsupported version: %r (expected 1)" % m.get("version"))
    known = set(promo_names(m))
    declared = set((m.get("promos") or {}))
    for promo in sorted(known - declared):
        errors.append("promo %r is used by a group but not declared under 'promos'"
                      % promo)
    raw_accounts = ((m or {}).get("defaults") or {}).get("accounts")
    if raw_accounts is not None and not isinstance(raw_accounts, dict):
        errors.append("defaults.accounts must be an object")
        raw_accounts = {}
    facebook = set()
    telegram = set()
    for acct, cfg in (raw_accounts or {}).items():
        if not isinstance(cfg, dict):
            errors.append("defaults.accounts[%r] must be an object" % acct)
            continue
        if cfg.get("channel") not in (None, WHATSAPP, FACEBOOK, TELEGRAM):
            errors.append("defaults.accounts[%r]: unknown channel %r" % (acct, cfg.get("channel")))
            continue
        if facebook_lines.is_line(cfg):
            # A Facebook line has no phone number; it is the Facebook account
            # whose session the bot keeps on its volume.
            facebook.add(acct)
            if not facebook_lines.is_line_id(acct):
                errors.append("defaults.accounts[%r]: a Facebook line id is fb-<name>" % acct)
            continue
        if telegram_lines.is_line(cfg):
            # A Telegram line keeps its phone as ``phone``: a ``number`` would
            # make it a WhatsApp line everywhere account_numbers is read.
            telegram.add(acct)
            if not telegram_lines.is_line_id(acct):
                errors.append("defaults.accounts[%r]: a Telegram line id is tg-<name>" % acct)
            if cfg.get("number") is not None:
                errors.append("defaults.accounts[%r]: a Telegram line has no WhatsApp number" % acct)
            continue
        number = cfg.get("number")
        if not isinstance(number, str) or not number.strip():
            errors.append("defaults.accounts[%r] must have a non-empty string "
                          "'number'" % acct)
    contact_account = ((m or {}).get("defaults") or {}).get("contact_account")
    if contact_account is not None:
        if (not isinstance(contact_account, str)
                or contact_account not in account_numbers(m)):
            errors.append("defaults.contact_account must name an account with a number")
    declared_accounts = set(accounts(m)) | {DEFAULT_ACCOUNT}
    seen_names = {}
    for jid, entry in groups(m).items():
        where = "group %s" % jid
        if not isinstance(entry, dict):
            errors.append("%s: entry is not an object" % where)
            continue
        on_facebook = facebook_lines.is_group(jid)
        if on_facebook:
            try:
                facebook_lines.group_id(jid)
            except ValueError:
                errors.append("%s: not a Facebook group id" % where)
            # No account is fine: the roster posts from the line that joined it.
            if entry.get("account") is not None and entry.get("account") not in facebook:
                errors.append("%s: a Facebook group must name a Facebook line as its account" % where)
        elif telegram_lines.is_group(jid):
            if not telegram_lines.is_group_key(jid):
                errors.append("%s: not a Telegram chat id" % where)
            if entry.get("account") is not None and entry.get("account") not in telegram:
                errors.append("%s: a Telegram chat must name a Telegram line as its account" % where)
        elif not str(jid).endswith("@g.us"):
            errors.append("%s: JID does not end in @g.us" % where)
        elif entry.get("account") in facebook:
            errors.append("%s: a WhatsApp group cannot be on a Facebook line" % where)
        elif entry.get("account") in telegram:
            errors.append("%s: a WhatsApp group cannot be on a Telegram line" % where)
        status = status_of(entry)
        if status not in STATUSES:
            errors.append("%s: unknown status %r (expected one of %s)"
                          % (where, status, ", ".join(STATUSES)))
        source = entry.get("source")
        if source is not None and str(source) not in SOURCES:
            errors.append("%s: unknown source %r (expected one of %s)"
                          % (where, source, ", ".join(SOURCES)))
        account = entry.get("account")
        if account is not None and str(account) not in declared_accounts:
            errors.append("%s: unknown account %r (declare it under "
                          "defaults.accounts; known: %s)"
                          % (where, account, ", ".join(sorted(declared_accounts))))
        tier = activity_of(m, entry)
        if tier not in bands(m):
            errors.append("%s: unknown activity tier %r (no band defined)"
                          % (where, tier))
        cap = entry.get("daily_cap")
        if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool)
                                or cap < 0):
            errors.append("%s: daily_cap must be null or a non-negative int, got %r"
                          % (where, cap))
        promos = entry.get("promos")
        if promos is not None and not isinstance(promos, list):
            errors.append("%s: promos must be a list" % where)
            promos = []
        if len(set(promos or [])) != len(promos or []):
            errors.append("%s: promos has duplicates: %r" % (where, promos))
        for promo in promos or []:
            if promo not in declared:
                errors.append("%s: unknown promo %r" % (where, promo))
        paused = entry.get("paused_promos")
        if paused is not None:
            if not isinstance(paused, list) or any(not isinstance(p, str) for p in paused):
                errors.append("%s: paused_promos must be a list of campaign names" % where)
            else:
                if len(set(paused)) != len(paused):
                    errors.append("%s: paused_promos has duplicates: %r" % (where, paused))
                # Pausing is for a campaign the group is in. One it is not in has
                # nothing to pause, and is almost always a typo for one it is.
                for promo in paused:
                    if promo not in (promos or []):
                        errors.append("%s: paused_promos names promo %r which is not "
                                      "in its promos" % (where, promo))
        weekly = entry.get("weekly") or {}
        if not isinstance(weekly, dict):
            errors.append("%s: weekly must be an object" % where)
            weekly = {}
        for promo, days in weekly.items():
            if promo not in (promos or []):
                errors.append("%s: weekly names promo %r which is not in its promos"
                              % (where, promo))
            if not isinstance(days, list) or not days:
                errors.append("%s: weekly[%r] must be a non-empty list" % (where, promo))
                continue
            for token in days:
                if promo_broadcast._parse_weekday(token) is None:
                    errors.append("%s: weekly[%r] has invalid weekday %r"
                                  % (where, promo, token))
        name = entry.get("name")
        if name:
            if name in seen_names:
                errors.append("%s: name %r is also used by %s (names should be "
                              "unique so the operator can tell them apart)"
                              % (where, name, seen_names[name]))
            else:
                seen_names[name] = jid
    return errors
