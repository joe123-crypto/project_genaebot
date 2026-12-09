"""Facebook lines: their browser sessions, status and joined groups, on the volume.

A Facebook line is a Facebook account the bot posts to groups from. Like a
WhatsApp line it has a ``lines`` document in Firestore -- ``fb-<name>`` with
``{"channel": "facebook", "name": ..., "facebookUserId": ...}`` -- and its groups
are ``groups`` documents keyed ``<facebook group id>@facebook``, so campaigns,
pausing and status treat both channels alike.

What never goes to Firestore stays here, under ``runtime/facebook/<line>/``:

* ``state.json`` -- the Playwright ``storageState`` (cookies) of the signed-in
  account. It *is* the login: whoever has it is signed in as that person. It is
  written 0600 in a 0700 directory and never logged or returned.
* ``status.json`` -- whether the session last worked, and when.
* ``groups.json`` -- the groups the account had joined at the last refresh. This
  is the Facebook counterpart of the WhatsApp discovery inventory: presence comes
  from here (``group_roster``), settings from Firestore.

Everything Facebook is off unless ``GENAIE_FACEBOOK_GROUPS=1``, so a bot that has
not opted in reads, validates and sends exactly as before.

Std-lib only.
"""
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

FLAG = "GENAIE_FACEBOOK_GROUPS"
CHANNEL = "facebook"
SUFFIX = "@facebook"
LINE_PREFIX = "fb-"
LINE_ID = re.compile(r"fb-[a-z0-9][a-z0-9_-]{0,39}")
# Facebook group ids are numeric; a group with a vanity address has a slug
# instead. Either is what appears after /groups/ in its address.
GROUP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
SESSION_MAX_BYTES = 512 * 1024
INVENTORY_MAX_GROUPS = 2000
# Joined groups change slowly, but an inventory nobody has refreshed in two
# weeks is no longer evidence the account is still a member anywhere.
INVENTORY_MAX_AGE_SECONDS = 14 * 24 * 3600
DEFAULT_STATE_DIR = "/home/joseph/.openclaw"


def enabled(env=None):
    return (os.environ if env is None else env).get(FLAG) == "1"


def is_group(jid):
    return isinstance(jid, str) and jid.endswith(SUFFIX)


def group_key(group_id):
    group_id = str(group_id)
    if not GROUP_ID.fullmatch(group_id):
        raise ValueError("invalid Facebook group id")
    return group_id + SUFFIX


def group_id(key):
    if not is_group(key) or not GROUP_ID.fullmatch(key[:-len(SUFFIX)]):
        raise ValueError("not a Facebook group key")
    return key[:-len(SUFFIX)]


def is_group_key(key):
    """Whether ``key`` is a well-formed ``<id>@facebook`` group key."""
    try:
        group_id(key)
    except ValueError:
        return False
    return True


def is_line_id(line):
    return isinstance(line, str) and LINE_ID.fullmatch(line) is not None


def is_line(cfg):
    """Whether a ``lines`` document is a Facebook line."""
    return isinstance(cfg, dict) and cfg.get("channel") == CHANNEL


def line_id_for(name):
    line = LINE_PREFIX + str(name or "").strip().lower()
    if not is_line_id(line):
        raise ValueError("A Facebook line name is 1-40 letters, digits, '-' or '_'.")
    return line


def root(env=None):
    env = os.environ if env is None else env
    return Path(env.get("OPENCLAW_STATE_DIR") or DEFAULT_STATE_DIR) / "runtime" / "facebook"


def line_dir(line, env=None):
    if not is_line_id(line):
        raise ValueError("invalid Facebook line id")
    return root(env) / line


def session_path(line, env=None):
    return line_dir(line, env) / "state.json"


def stamp(seconds=None):
    value = time.time() if seconds is None else seconds
    return datetime.datetime.fromtimestamp(value, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_stamp(value):
    result = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return result.timestamp()


def _write_private(path, payload):
    """Write JSON atomically, readable by this user only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read(path, limit=SESSION_MAX_BYTES):
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("%s is too large" % path.name)
    return json.loads(raw)


def session_user(state):
    """The Facebook user id a ``storageState`` is signed in as, or ``None``.

    Facebook keeps the signed-in user's id in the ``c_user`` cookie; without it
    the browser is signed out whatever else the state holds."""
    if not isinstance(state, dict) or not isinstance(state.get("cookies"), list):
        return None
    for cookie in state["cookies"]:
        if (isinstance(cookie, dict) and cookie.get("name") == "c_user"
                and str(cookie.get("domain", "")).lstrip(".").endswith("facebook.com")
                and re.fullmatch(r"[0-9]{1,30}", str(cookie.get("value", "")))):
            return str(cookie["value"])
    return None


def validate_session(state):
    """Return the user id, or raise ``ValueError`` with an operator message."""
    if not isinstance(state, dict) or not isinstance(state.get("cookies"), list) or not state["cookies"]:
        raise ValueError("The session must be a browser storage state with cookies.")
    if not isinstance(state.get("origins", []), list):
        raise ValueError("The session's origins must be a list.")
    if len(json.dumps(state)) > SESSION_MAX_BYTES:
        raise ValueError("The session is too large.")
    user = session_user(state)
    if user is None:
        raise ValueError("The session is not signed in to Facebook (no c_user cookie). Sign in again and push it.")
    return user


def save_session(line, state, env=None, now=None):
    user = validate_session(state)
    # Only Facebook's own cookies are kept: a session file is a login, and
    # carrying another site's cookies onto the server serves no purpose.
    kept = {"cookies": [c for c in state["cookies"] if isinstance(c, dict)
                        and str(c.get("domain", "")).lstrip(".").endswith(("facebook.com", "fbcdn.net"))],
            "origins": [o for o in state.get("origins", []) if isinstance(o, dict)
                        and "facebook.com" in str(o.get("origin", ""))]}
    _write_private(session_path(line, env), kept)
    write_status(line, env, signedIn=True, userId=user, checkedAt=stamp(now), error=None, source="push")
    return user


def has_session(line, env=None):
    return session_path(line, env).exists()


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


def write_inventory(line, groups, env=None, now=None):
    """Replace the line's joined groups. ``groups`` is ``[{"id", "name", "url"}]``."""
    out = {}
    for group in list(groups)[:INVENTORY_MAX_GROUPS]:
        try:
            key = group_key(group.get("id"))
        except (AttributeError, ValueError):
            continue
        name = str(group.get("name") or "").strip()[:200] or None
        out[key] = {"name": name, "url": str(group.get("url") or "")[:500]}
    _write_private(line_dir(line, env) / "groups.json",
                   {"version": 1, "line": line, "refreshedAt": stamp(now), "groups": out})
    return out


def read_inventory(line, env=None, now=None):
    """``{key: {"name", "url"}}`` from the last refresh, or ``{}`` when there is
    none, it is for another line, or it is too old to trust."""
    try:
        doc = _read(line_dir(line, env) / "groups.json", 4 * 1024 * 1024)
        if not isinstance(doc, dict) or doc.get("version") != 1 or doc.get("line") != line:
            return {}
        now = time.time() if now is None else now
        if now - parse_stamp(doc["refreshedAt"]) > INVENTORY_MAX_AGE_SECONDS:
            return {}
        groups = doc.get("groups")
        return {key: value for key, value in groups.items() if is_group(key) and isinstance(value, dict)} if isinstance(groups, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def inventory_refreshed_at(line, env=None):
    try:
        return _read(line_dir(line, env) / "groups.json", 4 * 1024 * 1024).get("refreshedAt")
    except (OSError, ValueError, AttributeError):
        return None


def remove(line, env=None):
    shutil.rmtree(line_dir(line, env), ignore_errors=True)


def configured_lines(membership):
    """``{line_id: cfg}`` of the Facebook lines in the config, in config order."""
    accounts = ((membership or {}).get("defaults") or {}).get("accounts") or {}
    return {line: cfg for line, cfg in accounts.items() if is_line(cfg) and is_line_id(line)} if isinstance(accounts, dict) else {}
