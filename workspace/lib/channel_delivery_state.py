"""Keep duplicate barriers separate from evidence of confirmed delivery."""
import datetime as dt
import json
from pathlib import Path
from zoneinfo import ZoneInfo
import json_store


def migrate(state, log_path):
    result = dict(state)
    deliveries = dict(state.get("deliveries") or {})
    # Legacy `sent` includes uncertain sends. Never upgrade it to confirmed
    # without the corresponding durable driver log.
    for key, day in (state.get("sent") or {}).items():
        deliveries.setdefault(key, {"day": day, "outcome": "uncertain", "messageIds": []})
    try:
        with open(log_path) as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                    key = row["group"]
                    day = dt.datetime.fromisoformat(row["at"].replace("Z", "+00:00")).astimezone(ZoneInfo("Africa/Harare")).date().isoformat()
                    if (state.get("sent") or {}).get(key) == day and row.get("outcome") in ("posted", "uncertain", "pending"):
                        deliveries[key] = {"day": day, "outcome": {"posted": "confirmed", "pending": "pendingApproval"}.get(row["outcome"], "uncertain"),
                                           "messageIds": row.get("messageIds") or []}
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    result["version"] = 2
    result["deliveries"] = deliveries
    return result


def record(path, log_path, key, day, outcome, message_ids=None, *, reserve=False):
    def update(current):
        if reserve and (current.get("sent") or {}).get(key) == str(day):
            return False
        state = migrate(current, log_path)
        state["sent"] = {name: value for name, value in (state.get("sent") or {}).items() if value == str(day)}
        state["sent"][key] = str(day)
        state["deliveries"] = {name: value for name, value in state["deliveries"].items() if value.get("day") == str(day)}
        state["deliveries"][key] = {"day": str(day), "outcome": {"posted": "confirmed", "pending": "pendingApproval"}.get(outcome, "uncertain"),
                                    "messageIds": message_ids or []}
        current.clear()
        current.update(state)
        return True
    return json_store.locked_update_json(str(path), update, default={})


def failed(path, key, day):
    """Release only a provably rejected send; unknown sends keep their barrier."""
    def update(current):
        if (current.get("sent") or {}).get(key) != str(day):
            return False
        current["sent"].pop(key, None)
        current.setdefault("deliveries", {})[key] = {"day": str(day), "outcome": "failed", "messageIds": []}
        return True
    return json_store.locked_update_json(str(path), update, default={})


def suppressed(path, key, day):
    state = json_store.load_json(str(path), {})
    return (state.get("sent") or {}).get(key) == str(day)


def migrate_file(path, log_path):
    def update(current):
        if current.get("version") == 2:
            return False
        changed = migrate(current, log_path)
        current.clear()
        current.update(changed)
        return True
    json_store.locked_update_json(str(path), update, default={})
