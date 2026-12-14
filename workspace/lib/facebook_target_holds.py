"""Local posting holds. Only a read-only group preflight may clear a hold."""
import os
from pathlib import Path
import time
import json_store


def path(env=None):
    env = os.environ if env is None else env
    return Path(env.get("OPENCLAW_STATE_DIR") or "/home/joseph/.openclaw") / "runtime/facebook/target-holds.json"


def all_holds(env=None):
    return list((json_store.load_json(str(path(env)), {}).get("targets") or {}).values())


def held(line, group, env=None):
    return next((row for row in all_holds(env) if row.get("line") == line and row.get("group") == group), None)


def update(line, group, *, validated=False, reason=None, env=None):
    target = str(path(env))
    def mutate(state):
        state["version"] = 1
        targets = state.setdefault("targets", {})
        key = line + ":" + group
        if validated:
            targets.pop(key, None)
        else:
            targets[key] = {"line": line, "group": group,
                            "reason": reason or "Posting permissions require verification.", "heldAt": time.time()}
        return True
    json_store.locked_update_json(target, mutate, default={})
