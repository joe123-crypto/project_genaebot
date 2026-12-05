"""Read-only marketing fence and an incident signal for the native owner."""
import json
import os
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


def restriction_blocks_group(accounts, env=None):
    # A shared group must not silently continue through a sibling number after
    # an account restriction. Unknown safety state also defers marketing.
    return any(state(account, env) in {"restricted", "unavailable"} for account in accounts)


def record_restriction(account, env=None):
    file = _file(account, ".restriction", env)
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = file.with_name(file.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump({"version": 1, "id": str(uuid.uuid4())}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, file)
    finally:
        temporary.unlink(missing_ok=True)
