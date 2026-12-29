#!/usr/bin/env python3
"""Emit one bounded, sanitized startup result for CI; never send a message."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

import gateway_campaigns

PREFIX = "GENAIE_RELEASE_READY "


def verify_effective_transport(state, accounts):
    """Check the socket owner's durable attestation, including when audit is off."""
    expected = {"securityProfile": "patched-transport-v2", "baileysVersion": "7.0.2", "libsignalVersion": "6.0.1"}
    for account in accounts:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", account):
            raise ValueError("invalid WhatsApp transport account")
        file = state / "runtime/whatsapp-recovery" / (account + ".json")
        if file.stat().st_size > 1024 * 1024:
            raise ValueError("invalid WhatsApp transport attestation")
        value = json.loads(file.read_text())
        if value.get("state") != "healthy" or value.get("transport") != expected:
            raise ValueError("effective WhatsApp socket transport is not verified")


def inspect(state, marker, channels, environment):
    required = gateway_campaigns.required_accounts(environment)
    config = json.loads((state / "openclaw.json").read_text())
    whatsapp = config.get("channels", {}).get("whatsapp", {})
    expected = {name for name, entry in whatsapp.get("accounts", {}).items()
                if entry.get("enabled", True) and whatsapp.get("enabled", True)}
    accounts = channels.get("channelAccounts", {}).get("whatsapp", [])
    connected = {entry.get("accountId") for entry in accounts if entry.get("connected") is True}
    configured = whatsapp.get("accounts", {})
    if not required.issubset(configured):
        raise ValueError("required WhatsApp account is missing")
    paused = required - expected
    for account in paused:
        row = next((entry for entry in accounts if entry.get("accountId") == account), {})
        if row.get("running") is not False or row.get("connected") is True:
            raise ValueError("paused required WhatsApp account is not confirmed stopped")
    if not (required - paused).issubset(connected):
        raise ValueError("required active WhatsApp account has not connected")
    disconnected = expected - connected
    with closing(sqlite3.connect(f"file:{state / 'state/openclaw.sqlite'}?mode=ro", uri=True)) as database:
        jobs = [row[0] for row in database.execute("SELECT name FROM cron_jobs WHERE enabled=1")
                if row[0].endswith(("-promo", "-feed")) or row[0].startswith("console-entry-")]
    source = re.search(r"^Source commit: ([0-9a-f]{40})$", marker.read_text(), re.MULTILINE)
    return {
        "ready": True,
        "deploymentId": environment.get("RAILWAY_DEPLOYMENT_ID"),
        "sourceCommit": source.group(1) if source else "unknown",
        "transport": environment.get("GENAIE_CAMPAIGN_TRANSPORT", "cli"),
        "catalogIdleRetirement": environment.get("GENAIE_CATALOG_IDLE_RETIREMENT", "0"),
        "historyIdleRetirement": environment.get("GENAIE_HISTORY_IDLE_RETIREMENT", "0"),
        "archiveIdleRetirement": environment.get("GENAIE_ARCHIVE_IDLE_RETIREMENT", "0"),
        "mallocArenaMax": environment.get("MALLOC_ARENA_MAX", "0"),
        "whatsappCacheCleanup": environment.get("GENAIE_WHATSAPP_CACHE_CLEANUP", "0"),
        "overnightStandby": environment.get("GENAIE_OVERNIGHT_STANDBY", "0"),
        "expectedAccounts": sorted(expected), "connectedAccounts": sorted(connected),
        "requiredAccounts": sorted(required), "pausedAccounts": sorted(paused),
        "disconnectedAccounts": sorted(disconnected), "degraded": bool(disconnected),
        "enabledJobs": sorted(jobs),
        "bindingsHash": hashlib.sha256(json.dumps(config.get("bindings", []), sort_keys=True).encode()).hexdigest(),
    }


def main():
    state = Path(os.environ.get("OPENCLAW_STATE_DIR", "/home/joseph/.openclaw"))
    marker = Path("/opt/live-source/.OPENCLAW_GENERATED")
    environment = dict(os.environ)
    environment.pop("OPENCLAW_HOME", None)
    environment["OPENCLAW_GATEWAY_TOKEN"] = environment.get("GATEWAY_AUTH_TOKEN", "")
    try:
        verified = subprocess.run(["node", "/usr/local/lib/genaie/whatsapp-transport.mjs"],
                                  capture_output=True, text=True, check=True, timeout=15)
        transport = json.loads(verified.stdout)
        if transport.get("versions") != {"baileys": "7.0.2", "libsignal": "6.0.1"}:
            raise ValueError("unexpected WhatsApp transport")
    except (OSError, ValueError, subprocess.SubprocessError):
        print(PREFIX + json.dumps({"ready": False,
              "deploymentId": environment.get("RAILWAY_DEPLOYMENT_ID"),
              "reason": "WhatsApp security verification failed"}), flush=True)
        return
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(["openclaw", "channels", "status", "--json"],
                                    env=environment, capture_output=True, text=True,
                                    check=True, timeout=min(15, max(1, deadline - time.monotonic())))
            report = inspect(state, marker, json.loads(result.stdout), environment)
            verify_effective_transport(state, report["connectedAccounts"])
            report["whatsappTransport"] = transport["versions"]
            report["whatsappSecurityProfile"] = "patched-transport-v2"
            report["whatsappEffectiveAccounts"] = report["connectedAccounts"]
            print(PREFIX + json.dumps(report), flush=True)
            if environment.get("GENAIE_OVERNIGHT_STANDBY") == "1":
                # Unique private directory per container; never reuse an old boot's readiness.
                (Path(environment["GENAIE_STANDBY_RUNTIME"]) / "release-ready").touch(mode=0o600)
            return
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            time.sleep(min(5, max(0, deadline - time.monotonic())))
    print(PREFIX + json.dumps({"ready": False,
          "deploymentId": environment.get("RAILWAY_DEPLOYMENT_ID"),
          "reason": "startup verification timed out"}), flush=True)


if __name__ == "__main__":
    main()
