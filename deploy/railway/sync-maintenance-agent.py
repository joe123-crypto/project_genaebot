#!/usr/bin/env python3
"""Give public-skill maintenance a filesystem-scoped context, never public tools."""
import json
import os
from pathlib import Path
import sys
import tempfile


def sync(config_path):
    config_path = Path(config_path)
    config = json.loads(config_path.read_text())
    agents = config.setdefault("agents", {}).setdefault("entries", {})
    public = agents.get("public")
    if not isinstance(public, dict):
        return False
    directory = Path(public.get("agentDir") or config_path.parent / "agents/public/agent") / "workshop-skills"
    wanted = {"workspace": str(directory), "tools": {
        "allow": ["ls", "read", "write", "edit", "apply_patch"],
        "deny": ["exec", "process", "message", "gateway", "cron", "browser", "sessions_spawn", "sessions_send", "subagents"],
        "fs": {"workspaceOnly": True}, "elevated": {"enabled": False}},
        "memory": {"search": {"enabled": False}}}
    if agents.get("public-maintenance") == wanted:
        return False
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    agents["public-maintenance"] = wanted
    descriptor, temporary = tempfile.mkstemp(dir=config_path.parent, prefix=".maintenance-agent-")
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(config, handle, indent=2)
            handle.write("\n")
        os.chmod(temporary, config_path.stat().st_mode & 0o777)
        os.replace(temporary, config_path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    try:
        print("public maintenance context " + ("updated" if sync(sys.argv[1]) else "unchanged"))
    except Exception as exc:
        print("public maintenance context unavailable (%s)" % type(exc).__name__, file=sys.stderr)
        sys.exit(1)
