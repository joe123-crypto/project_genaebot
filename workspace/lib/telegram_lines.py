"""Telegram lines: their sessions, status and postable chats, on the volume.

A Telegram line is a Telegram user account the bot posts to groups from. Like a
Facebook line it has a ``lines`` document in Firestore -- ``tg-<name>`` with
``{"channel": "telegram", "name": ..., "telegramUserId": ..., "phone": ...}`` --
and its chats are ``groups`` documents keyed ``<marked chat id>@telegram`` (for
example ``-1001234567890@telegram``), so campaigns, pausing and status treat
every channel alike. The phone is kept as ``phone``, never ``number``: a line
with a ``number`` is a WhatsApp line (``promo_membership.account_numbers``).

What never goes to Firestore stays here, under ``runtime/telegram/<line>/``:

* ``session.json`` -- the account's MTProto session string. It *is* the login:
  whoever has it is signed in as that person. Written 0600 in a 0700 directory,
  never logged or returned.
* ``pending.json`` -- a sign-in in progress (the phone, Telegram's code hash and
  the not-yet-authorised session), kept for ``PENDING_MAX_AGE_SECONDS``.
* ``status.json`` -- whether the session last worked, and when.
* ``groups.json`` -- the chats the account could post in at the last refresh,
  with what a post needs to reach each one (its peer and access hash). This is
  the Telegram counterpart of the WhatsApp discovery inventory.

Everything Telegram is off unless ``GENAIE_TELEGRAM_GROUPS=1``, so a bot that has
not opted in reads, validates and sends exactly as before.

Std-lib only.
"""
import os
from pathlib import Path
import re
import time

from facebook_lines import DEFAULT_STATE_DIR, _read, _write_private, parse_stamp, stamp  # noqa: F401  (shared file helpers)

FLAG = "GENAIE_TELEGRAM_GROUPS"
CHANNEL = "telegram"
SUFFIX = "@telegram"
LINE_PREFIX = "tg-"
LINE_ID = re.compile(r"tg-[a-z0-9][a-z0-9_-]{0,39}")
# Marked ids: -<id> for a basic group, -100<id> for a supergroup or channel.
GROUP_ID = re.compile(r"-[0-9]{1,20}")
PHONE = re.compile(r"\+[1-9][0-9]{6,14}")
SESSION_MAX_BYTES = 16 * 1024
INVENTORY_MAX_GROUPS = 2000
INVENTORY_MAX_AGE_SECONDS = 14 * 24 * 3600
# Telegram's codes expire within minutes; a half-finished sign-in is dropped.
PENDING_MAX_AGE_SECONDS = 15 * 60
KINDS = ("group", "supergroup", "channel", "broadcast-group")


def enabled(env=None):
    return (os.environ if env is None else env).get(FLAG) == "1"


def is_group(jid):
    return isinstance(jid, str) and jid.endswith(SUFFIX)


def group_key(group_id):
    group_id = str(group_id)
    if not GROUP_ID.fullmatch(group_id):
        raise ValueError("invalid Telegram chat id")
    return group_id + SUFFIX


def group_id(key):
    if not is_group(key) or not GROUP_ID.fullmatch(key[:-len(SUFFIX)]):
        raise ValueError("not a Telegram chat key")
    return key[:-len(SUFFIX)]


def is_group_key(key):
    """Whether ``key`` is a well-formed ``<marked id>@telegram`` group key."""
    try:
        group_id(key)
    except ValueError:
        return False
    return True


def is_line_id(line):
    return isinstance(line, str) and LINE_ID.fullmatch(line) is not None


def is_line(cfg):
    """Whether a ``lines`` document is a Telegram line."""
    return isinstance(cfg, dict) and cfg.get("channel") == CHANNEL


def line_id_for(name):
    line = LINE_PREFIX + str(name or "").strip().lower()
    if not is_line_id(line):
        raise ValueError("A Telegram line name is 1-40 letters, digits, '-' or '_'.")
    return line


def normalise_phone(phone):
    """``+263 77 123 4567`` -> ``+263771234567``; raises ``ValueError``."""
    digits = re.sub(r"[\s().-]", "", str(phone or ""))
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not PHONE.fullmatch(digits):
        raise ValueError("The phone number must be in international format, +<country code><number>.")
    return digits


def root(env=None):
    env = os.environ if env is None else env
    return Path(env.get("OPENCLAW_STATE_DIR") or DEFAULT_STATE_DIR) / "runtime" / "telegram"


def line_dir(line, env=None):
    if not is_line_id(line):
        raise ValueError("invalid Telegram line id")
    return root(env) / line


def session_path(line, env=None):
    return line_dir(line, env) / "session.json"


def _valid_session(session):
    return isinstance(session, str) and 0 < len(session) <= SESSION_MAX_BYTES and session.isprintable()


def save_session(line, session, user_id, env=None, now=None):
    if not _valid_session(session):
        raise ValueError("Telegram returned an unusable session.")
    _write_private(session_path(line, env), {"version": 1, "session": session})
    write_status(line, env, signedIn=True, userId=str(user_id), checkedAt=stamp(now), error=None, source="sign-in")


def read_session(line, env=None):
    """The stored session string, or ``None``."""
    try:
        doc = _read(session_path(line, env), SESSION_MAX_BYTES + 1024)
    except (OSError, ValueError):
        return None
    session = doc.get("session") if isinstance(doc, dict) else None
    return session if _valid_session(session) else None


def update_session(line, session, env=None):
    """Store a session the driver handed back after using it, when it changed."""
    if _valid_session(session) and session != read_session(line, env):
        _write_private(session_path(line, env), {"version": 1, "session": session})


def has_session(line, env=None):
    return session_path(line, env).exists()


def save_pending(line, env=None, now=None, **fields):
    _write_private(line_dir(line, env) / "pending.json",
                   dict(fields, startedAt=time.time() if now is None else now))


def read_pending(line, env=None, now=None):
    """The sign-in in progress, or ``None`` when there is none or it is too old."""
    try:
        doc = _read(line_dir(line, env) / "pending.json", 64 * 1024)
    except (OSError, ValueError):
        return None
    now = time.time() if now is None else now
    if not isinstance(doc, dict) or not _valid_session(doc.get("session")):
        return None
    started = doc.get("startedAt")
    if type(started) not in (int, float) or not 0 <= now - started <= PENDING_MAX_AGE_SECONDS:
        return None
    return doc


def clear_pending(line, env=None):
    try:
        (line_dir(line, env) / "pending.json").unlink()
    except OSError:
        pass


def read_status(line, env=None):
    try:
        status = _read(line_dir(line, env) / "status.json", 64 * 1024)
        return status if isinstance(status, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(line, env=None, **fields):
    status = read_status(line, env)
    status.update(fields)
    _write_private(line_dir(line, env) / "status.json", status)
    return status


def signed_in(line, env=None):
    """A session exists and the last thing that used it did not find it signed out."""
    return has_session(line, env) and read_status(line, env).get("signedIn") is not False


def _peer(raw):
    if not isinstance(raw, dict) or raw.get("type") not in ("channel", "chat"):
        return None
    if not re.fullmatch(r"[0-9]{1,20}", str(raw.get("id", ""))):
        return None
    peer = {"type": raw["type"], "id": str(raw["id"])}
    if raw["type"] == "channel":
        if not re.fullmatch(r"-?[0-9]{1,20}", str(raw.get("accessHash", ""))):
            return None
        peer["accessHash"] = str(raw["accessHash"])
    return peer


def write_inventory(line, groups, env=None, now=None):
    """Replace the line's postable chats with the driver's ``groups`` answer."""
    out = {}
    for group in list(groups)[:INVENTORY_MAX_GROUPS]:
        try:
            key = group_key(group.get("id"))
        except (AttributeError, ValueError):
            continue
        peer = _peer(group.get("peer"))
        if peer is None:
            continue
        username = str(group.get("username") or "")
        username = username if re.fullmatch(r"[A-Za-z0-9_]{4,32}", username) else None
        out[key] = {"name": str(group.get("name") or "").strip()[:200] or None,
                    "kind": group.get("kind") if group.get("kind") in KINDS else "group",
                    "url": "https://t.me/" + username if username else "",
                    "peer": peer, "canSendMedia": group.get("canSendMedia") is not False,
                    "canAddWebPagePreviews": group.get("canAddWebPagePreviews") is not False,
                    "slowMode": group.get("slowMode") is True}
    _write_private(line_dir(line, env) / "groups.json",
                   {"version": 1, "line": line, "refreshedAt": stamp(now), "groups": out})
    return out


def read_inventory(line, env=None, now=None, max_age=INVENTORY_MAX_AGE_SECONDS):
    """``{key: entry}`` from the last refresh, or ``{}`` when there is none, it is
    for another line, or it is older than ``max_age`` seconds.

    The age limit is for presence (the groups list): a chat nobody has seen in two
    weeks should not look current. Posting passes ``max_age=None``, since a
    chat's peer and access hash do not expire, and telegram_delivery refreshes
    an old list itself."""
    try:
        doc = _read(line_dir(line, env) / "groups.json", 4 * 1024 * 1024)
        if not isinstance(doc, dict) or doc.get("version") != 1 or doc.get("line") != line:
            return {}
        now = time.time() if now is None else now
        if max_age is not None and now - parse_stamp(doc["refreshedAt"]) > max_age:
            return {}
        groups = doc.get("groups")
        return {key: value for key, value in groups.items()
                if is_group_key(key) and isinstance(value, dict) and _peer(value.get("peer"))} if isinstance(groups, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def inventory_age(line, env=None, now=None):
    """Seconds since the line's chats were last read, or ``None`` when never."""
    stamp_ = inventory_refreshed_at(line, env)
    try:
        return (time.time() if now is None else now) - parse_stamp(stamp_)
    except (TypeError, ValueError, AttributeError):
        return None


def inventory_refreshed_at(line, env=None):
    try:
        return _read(line_dir(line, env) / "groups.json", 4 * 1024 * 1024).get("refreshedAt")
    except (OSError, ValueError, AttributeError):
        return None


def clear_inventory(line, env=None):
    """Forget the line's chats and sign-in status (another account signed in)."""
    for name in ("groups.json", "status.json"):
        try:
            (line_dir(line, env) / name).unlink()
        except OSError:
            pass


def remove(line, env=None):
    # Keep the lock inode and posting history across disconnects.
    directory = line_dir(line, env)
    for filename in ("session.json", "pending.json", "status.json", "groups.json"):
        (directory / filename).unlink(missing_ok=True)


def configured_lines(membership):
    """``{line_id: cfg}`` of the Telegram lines in the config, in config order."""
    accounts = ((membership or {}).get("defaults") or {}).get("accounts") or {}
    return {line: cfg for line, cfg in accounts.items() if is_line(cfg) and is_line_id(line)} if isinstance(accounts, dict) else {}


def is_side_line(cfg):
    """A line that is not a WhatsApp account (Facebook or Telegram)."""
    import facebook_lines
    return facebook_lines.is_line(cfg) or is_line(cfg)
