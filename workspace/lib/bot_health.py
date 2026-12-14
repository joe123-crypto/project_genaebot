"""Credential-free health projection over local gateway observations."""
import datetime as dt
import json
import os
import re
from pathlib import Path


def read(env=None):
    env = os.environ if env is None else env
    root = Path(env.get("OPENCLAW_STATE_DIR") or "/home/joseph/.openclaw")
    configured, recovery, decrypt = set(), [], {}
    try:
        config = json.loads((root / "openclaw.json").read_text())
        configured = set(config.get("channels", {}).get("whatsapp", {}).get("accounts", {}))
    except (OSError, ValueError, TypeError):
        pass
    for line in configured:
        if not isinstance(line, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", line):
            continue
        try:
            state = json.loads((root / "runtime/whatsapp-recovery" / (line + ".json")).read_text())
            if state.get("state") == "auth_required":
                recovery.append({"line": line, "state": "auth_required", "action": "link"})
        except (OSError, ValueError):
            continue
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).date().isoformat()
    for file in sorted((root / "runtime/whatsapp-health").glob("decryption-????-??-??.jsonl")):
        if file.stem.removeprefix("decryption-") < cutoff:
            continue
        try:
            for text in file.read_text().splitlines():
                try:
                    row = json.loads(text)
                    line = row.get("accountId")
                    if line in configured and row.get("event") in ("decrypt_failed", "decrypt_recovered"):
                        decrypt[(line, row["key"])] = row["event"]
                except (KeyError, ValueError, TypeError):
                    continue
        except OSError:
            continue
    return {"whatsappRecovery": recovery,
            "decryption": {"unresolved": sum(value == "decrypt_failed" for value in decrypt.values()),
                           "recovered": sum(value == "decrypt_recovered" for value in decrypt.values())}}
