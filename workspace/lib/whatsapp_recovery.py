"""Read-only marketing fence and an incident signal for the native owner."""
import json
import hashlib
import os
import re
from pathlib import Path
import uuid

STATES = {"healthy", "retrying", "cooldown", "auth_required", "conflict", "compatibility_error", "restricted", "unavailable"}


def _file(account, suffix="", env=None):
    from line_deletion import valid
    env = os.environ if env is None else env
    root = env.get("OPENCLAW_STATE_DIR") or "/home/joseph/.openclaw"
    return Path(root) / "runtime" / "whatsapp-recovery" / (valid(account) + suffix + ".json")


def state(account, env=None):
    file = _file(account, env=env)
    try:
        value = json.loads(file.read_text())
        if value.get("version") != 1 or value.get("state") not in STATES:
            return "unavailable"
    except FileNotFoundError:
        value = {"state": "healthy"}
    except (OSError, ValueError, TypeError, AttributeError):
        return "unavailable"
    try:
        signal = json.loads(_file(account, ".restriction", env).read_text())
        if signal.get("version") != 1 or not isinstance(signal.get("id"), str):
            return "unavailable"
        if signal["id"] != value.get("restrictionId"):
            return "restricted"
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, AttributeError):
        return "unavailable"
    return value["state"]


def restriction_blocks_group(accounts, env=None, jid=None):
    # A shared group must not silently continue through a sibling number after
    # an account restriction. Unknown safety state also defers marketing.
    if any(state(account, env) in {"restricted", "unavailable"} for account in accounts):
        return True
    if jid is None:
        return False
    # A stopped/restricted socket disappears from live discovery. Its incident
    # snapshot must keep fencing the same groups after failover and restart.
    directory = _file("default", env=env).parent
    digest = hashlib.sha256(jid.encode()).hexdigest()
    for file in directory.glob("*.restriction.json"):
        account = file.name.removesuffix(".restriction.json")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", account) or account in {"constructor", "prototype", "__proto__"}:
            continue
        if state(account, env) not in {"restricted", "unavailable"}:
            continue
        try:
            marker = json.loads(file.read_text())
            groups = marker.get("groups")
            if groups is None or not isinstance(groups, list) or not all(isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key) for key in groups):
                return True
            if digest in groups:
                return True
        except (OSError, ValueError, TypeError, AttributeError):
            return True
    return False


def record_restriction(account, env=None, jid=None):
    file = _file(account, ".restriction", env)
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = file.with_name(file.name + "." + uuid.uuid4().hex + ".tmp")
    groups = None
    try:
        inventory_file = file.parent.parent / "whatsapp-groups" / (account + ".json")
        inventory = json.loads(inventory_file.read_text())
        keys = inventory.get("groups")
        if isinstance(keys, dict) and len(keys) <= 4096 and all(re.fullmatch(r"\d{1,32}@g\.us", key) for key in keys):
            groups = sorted({hashlib.sha256(key.encode()).hexdigest() for key in keys})
            if jid is not None:
                groups = sorted(set(groups) | {hashlib.sha256(jid.encode()).hexdigest()})
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump({"version": 1, "id": str(uuid.uuid4()), "groups": groups}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, file)
    finally:
        temporary.unlink(missing_ok=True)
