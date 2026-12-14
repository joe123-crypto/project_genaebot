"""Repair the maintenance job's context without running it or widening public access."""
import json
import os
from pathlib import Path


def reconcile(jobs, call, env=None):
    env = os.environ if env is None else env
    root = Path(env.get("OPENCLAW_STATE_DIR") or "/home/joseph/.openclaw")
    try:
        config = json.loads((root / "openclaw.json").read_text())
    except (OSError, ValueError):
        return
    agent = config.get("agents", {}).get("entries", {}).get("public-maintenance", {})
    tools = agent.get("tools", {})
    if not tools.get("fs", {}).get("workspaceOnly") or "exec" not in tools.get("deny", []):
        return
    # The CLI defaults to the main agent's jobs, even with --all (disabled).
    # Inspect the public owner's scope explicitly without running any job.
    scoped = call(["list", "--all", "--agent", "public", "--json"]).get("jobs", [])
    for job in {job["id"]: job for job in [*jobs, *scoped]}.values():
        if (job.get("name") == "skill-collection-review-public" and job.get("payload", {}).get("kind") == "agentTurn"
                and job.get("agentId") == "public"):
            # Existing interval, enablement, prompt and next-run semantics survive.
            call(["edit", job["id"], "--agent", "public-maintenance"])
