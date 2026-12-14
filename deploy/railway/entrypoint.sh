#!/usr/bin/env bash
# OpenClaw gateway container entrypoint — Railway (gateway-only) variant.
# Runs as root (under tini), prepares the mounted state volume, applies the baked
# source overlay, then drops to `joseph`.
#
# Differences vs. ../entrypoint.sh:
#   * Adds a source-overlay sync (step 1.5) that reproduces the Compose
#     bind-mounts (live-source/workspace + agent-workspace-*/*.md) from the image
#     baked at /opt/live-source, because Railway has no host bind-mounts.
set -euo pipefail

# IMPORTANT: openclaw treats OPENCLAW_HOME as the BASE dir and appends "/.openclaw".
# It must NOT point at the .openclaw dir itself, or config resolves to
# .openclaw/.openclaw/openclaw.json (missing). Unset it and rely on HOME=/home/joseph.
unset OPENCLAW_HOME
OC_DIR="/home/joseph/.openclaw"
LIVE_SOURCE="/opt/live-source"
PORT="${OPENCLAW_GATEWAY_PORT:-18789}"
ENV_FILE="$OC_DIR/.env"
export OPENCLAW_TRAJECTORY="${OPENCLAW_TRAJECTORY:-0}"
export PYTHONDONTWRITEBYTECODE="${PYTHONDONTWRITEBYTECODE:-1}"

log() { echo "[entrypoint] $*"; }
# A Railway variable can carry surrounding whitespace or one layer of quotes,
# which a token comparison would simply never match. Same trimming the
# SECRET_KEYS loop below does inline.
trimmed() {
  local val="$1"
  val="${val#"${val%%[![:space:]]*}"}"
  val="${val%"${val##*[![:space:]]}"}"
  val="${val#\"}"; val="${val%\"}"
  val="${val#\'}"; val="${val%\'}"
  printf '%s' "$val"
}

# 0. Seed mode: keep the container alive with an empty/unseeded volume so state
#    can be pushed in via `railway ssh`. Skips ALL setup and the openclaw.json
#    guard below. Set OPENCLAW_SEED_MODE=1 for the one-time seed deploy, push the
#    state, then unset it and redeploy to boot the real gateway.
if [ "${OPENCLAW_SEED_MODE:-0}" = "1" ]; then
  log "SEED MODE: idling for state seeding (no gateway, no openclaw.json guard)"
  exec sleep infinity
fi

# 0.5 Auto-seed: if durable state is absent but seed tarballs were uploaded to the
#     volume root (via `railway volume files upload`), extract them once and
#     remove the tarballs. openclaw-state.tgz was produced with `tar -C <vol> .`
#     so it unpacks directly under $OC_DIR; openclaw-npm.tgz unpacks under npm/.
if [ ! -f "$OC_DIR/openclaw.json" ] && [ -f "$OC_DIR/openclaw-state.tgz" ]; then
  log "auto-seed: extracting openclaw-state.tgz into $OC_DIR"
  tar -xzf "$OC_DIR/openclaw-state.tgz" -C "$OC_DIR"
  if [ -f "$OC_DIR/openclaw-npm.tgz" ]; then
    log "auto-seed: extracting openclaw-npm.tgz into $OC_DIR/npm"
    mkdir -p "$OC_DIR/npm"
    tar -xzf "$OC_DIR/openclaw-npm.tgz" -C "$OC_DIR/npm"
  fi
  rm -f "$OC_DIR/openclaw-state.tgz" "$OC_DIR/openclaw-npm.tgz"
  log "auto-seed: complete"
fi

# 1. The volume must be seeded (see railway/README.md) before first boot.
#
# Except for a bot that is meant to start from nothing. A workspace's own bot is
# created with a brand new, empty volume, and nothing can put a file on a
# Railway volume before its first boot: the public API has no volume-file call,
# and `railway volume files upload` wants a CLI and a human.
#
# So with GENAIE_COLD_START=1 the baked config template becomes the initial
# config. Nothing else on this boot path applies that template (sync-public-prompt
# writes one key and says so), which is exactly why this is where a fresh
# volume's config has to come from. The template alone is enough to boot on:
# patch-openclaw-config.py calls it the authoritative source of truth for static
# configuration, and every path it carries over from a live config instead is
# runtime state or personal data a new bot legitimately has none of -- admin
# phone numbers, allowFrom lists, wizard timestamps. Secrets are not in it
# either: gateway.auth.token names GATEWAY_AUTH_TOKEN, which step 2 puts in .env
# from this service's own variables.
#
# The flag is opt-in, and deliberately not inferred from GENAIE_WORKSPACE_ID:
# this guard is also what catches an unmounted or wrong volume on a bot that DOES
# have state, and that bot names its workspace too. Losing that check would turn
# a mis-mounted volume into a silent fresh start on top of the real one.
if [ ! -f "$OC_DIR/openclaw.json" ]; then
  if [ "${GENAIE_COLD_START:-0}" = "1" ] && [ -f "$LIVE_SOURCE/config/openclaw.template.json" ]; then
    log "cold start: installing the baked config template as $OC_DIR/openclaw.json"
    install -m 600 "$LIVE_SOURCE/config/openclaw.template.json" "$OC_DIR/openclaw.json"
  else
    echo "[entrypoint] FATAL: $OC_DIR/openclaw.json not found." >&2
    echo "[entrypoint] Seed the Railway volume first (see railway/README.md)," >&2
    echo "[entrypoint] or set GENAIE_COLD_START=1 to start a new bot from the template." >&2
    exit 78
  fi
fi

# These paths may be volume subdirs that start empty. Ensure OpenClaw sees the
# expected tree even when a cache/temp area is fresh. (On Railway the former
# tmpfs/nested-volume paths are plain dirs on the single mounted volume.)
mkdir -p \
  "$OC_DIR/npm" \
  "$OC_DIR/media/inbound" \
  "$OC_DIR/media/outbound" \
  "$OC_DIR/voice-calls" \
  "$OC_DIR/logs" \
  "$OC_DIR/openclaw-runtime" \
  "$OC_DIR/workspace/tmp" \
  "$OC_DIR/runtime" \
  "$OC_DIR/agent-workspace-admin" \
  "$OC_DIR/agent-workspace-public"

# 1.5 Apply the baked source overlay onto the volume (reproduces the Compose
# bind-mounts, where live-source/workspace is mounted read-only over the whole
# workspace). live-source is the source of truth for workspace/ (incl. skills/)
# and the agent-workspace context markdown; writable runtime state lives under
# runtime/ and agent-workspace-*/, not under workspace/. tmp/ is preserved as
# boot scratch (recreated below); .git/__pycache__ are build cruft.
if [ -d "$LIVE_SOURCE/workspace" ]; then
  rsync -a --delete \
    --exclude 'tmp' \
    --exclude '.git' \
    --exclude '__pycache__' \
    "$LIVE_SOURCE/workspace/" "$OC_DIR/workspace/"
  log "synced source overlay from $LIVE_SOURCE/workspace"
fi
for role in admin public; do
  src="$LIVE_SOURCE/agent-workspace-$role"
  if [ -d "$src" ]; then
    find "$src" -maxdepth 1 -name '*.md' -exec cp -f {} "$OC_DIR/agent-workspace-$role/" \;
  fi
done
# The admin agent context also pulls a few markdown files from workspace/.
# deploy/ci/check.py asserts this list, so keep the two in step.
for f in SOUL.md HEARTBEAT.md IDENTITY.md MEMORY.md USER.md; do
  [ -f "$LIVE_SOURCE/workspace/$f" ] && cp -f "$LIVE_SOURCE/workspace/$f" "$OC_DIR/agent-workspace-admin/$f"
done

# 1.6 Runtime reseed: one-shot overlay of live runtime state (gate and CV orders).
#     Upload runtime-seed.tgz (tar of genaebot/runtime) to the volume root via
#     `railway volume files upload`; this extracts it over $OC_DIR/runtime and
#     removes the tarball. Used to replace the stale runtime the volume was
#     seeded with (runtime/ was a host bind-mount, not part of openclaw-state).
if [ -f "$OC_DIR/runtime-seed.tgz" ]; then
  log "runtime reseed: extracting runtime-seed.tgz into $OC_DIR/runtime"
  mkdir -p "$OC_DIR/runtime"
  tar -xzf "$OC_DIR/runtime-seed.tgz" -C "$OC_DIR/runtime"
  rm -f "$OC_DIR/runtime-seed.tgz"
  log "runtime reseed: complete"
fi

# 2. Synthesize .env from environment (Railway service variables). Secrets are
#    never baked into the image; only non-empty vars are written.
SECRET_KEYS=(
  GEMINI_API_KEY
  OPENROUTER_API_KEY
  AI_GATEWAY_API_KEY
  AGENT_GENAI_INTERNAL_API_KEY
  GATEWAY_AUTH_TOKEN
  CONSOLE_API_TOKEN
  GCP_SERVICE_ACCOUNT_B64
  APP_BASE_URL
  PUBLIC_BASE_URL
  WHATSAPP_ADMIN_ENABLED
  WHATSAPP_RELEVANCE_MODE
  # Not secrets, but every cron run must see the same document tree as the
  # console API: sanitised and exported here, so a quoted Railway value cannot
  # make a send read one workspace while the console edits another.
  GENAIE_WORKSPACE_ID
)
wrote_env=0
tmp_env="$(mktemp)"
for key in "${SECRET_KEYS[@]}"; do
  val="${!key:-}"
  # Sanitize: a Railway variable set with surrounding whitespace or quotes would
  # otherwise be written verbatim and rejected downstream (e.g. a quoted
  # AGENT_GENAI_INTERNAL_API_KEY yields HTTP 403 "invalid internal API key",
  # which silently breaks the CV renderer). Trim
  # surrounding whitespace, then one layer of surrounding quotes.
  val="${val#"${val%%[![:space:]]*}"}"
  val="${val%"${val##*[![:space:]]}"}"
  val="${val#\"}"; val="${val%\"}"
  val="${val#\'}"; val="${val%\'}"
  if [ -n "$val" ]; then
    printf '%s=%s\n' "$key" "$val" >> "$tmp_env"
    # Re-export the cleaned value into the process environment. The CV maker's
    # env_default() reads os.environ FIRST and verbatim (cvmaker/common.py),
    # only falling back to .env, so the gateway and the subprocesses it spawns
    # would otherwise inherit Railway's raw (quoted) value and keep 403-ing.
    export "$key=$val"
    wrote_env=1
  fi
done
for private_dir in "$OC_DIR/credentials" "$OC_DIR/identity" "$OC_DIR/devices" "$OC_DIR/agents"; do
  if [ -d "$private_dir" ]; then
    chmod 0700 "$private_dir"
  fi
done
if [ "$wrote_env" = "1" ]; then
  install -o joseph -g joseph -m 0600 "$tmp_env" "$ENV_FILE"
  log "wrote $ENV_FILE from environment ($(wc -l < "$ENV_FILE") keys)"
else
  log "no secret env vars set; using existing $ENV_FILE (if present)"
fi
rm -f "$tmp_env"

# 3. Make mutable volume paths owned by joseph (a foreign-uid seed is possible in
# cloud). live-source is baked read-only, so we only chown the volume tree.
#
# The mount point itself first. A brand new Railway volume arrives owned by root,
# and every path below is chowned only if it already exists -- while the dirs
# OpenClaw makes for itself (state/, credentials/, identity/ ...) are created by
# nobody. Without this nothing running as joseph can create them, and a bot with
# no state of its own crash-loops on its first boot. Deliberately not recursive:
# the tree below is covered path by path, and sweeping a whole volume on every
# boot is not affordable.
chown joseph:joseph "$OC_DIR"
for path in \
  "$OC_DIR/.env" \
  "$OC_DIR/openclaw.json" \
  "$OC_DIR/agent-workspace-admin" \
  "$OC_DIR/agent-workspace-public" \
  "$OC_DIR/workspace" \
  "$OC_DIR/runtime" \
  "$OC_DIR/npm" \
  "$OC_DIR/media" \
  "$OC_DIR/voice-calls" \
  "$OC_DIR/logs" \
  "$OC_DIR/openclaw-runtime" \
  "$OC_DIR/credentials" \
  "$OC_DIR/identity" \
  "$OC_DIR/devices" \
  "$OC_DIR/state" \
  "$OC_DIR/plugin-state" \
  "$OC_DIR/flows" \
  "$OC_DIR/tasks" \
  "$OC_DIR/delivery-queue" \
  "$OC_DIR/memory" \
  "$OC_DIR/agents"; do
  if [ -e "$path" ]; then
    chown -R joseph:joseph "$path" 2>/dev/null || log "skip ownership fix: $path"
  fi
done

# If a command was passed (e.g. `railway ssh -- openclaw doctor`), run it as
# joseph after the setup above instead of starting the gateway.
if [ "$#" -gt 0 ]; then
  log "running one-off command as joseph: $*"
  exec runuser -u joseph -- "$@"
fi

# OpenClaw upgrade migration. A newer OpenClaw refuses to start on state/config
# written by an older release (gateway.maintenance_required) until
# `openclaw doctor --fix` has run; doctor may need a second pass once it has
# upgraded the external plugins. Doctor also "repairs" dmPolicy=open by adding
# "*" to the WhatsApp allowlists, which would widen who can reach the bot, so
# those lists are restored from the pre-upgrade snapshot. Runs when the
# installed version has no completion marker, differs from the one that last
# wrote openclaw.json, or an npm-installed plugin (e.g. whatsapp) is not at the
# installed version; an interrupted run resumes from its original snapshot.
# Doctor only warns when it cannot update a plugin, and a plugin built for an
# older core fails to register, so the plugin versions are checked explicitly.
# npm runs as joseph and needs a writable cache under $HOME.
install -d -o joseph -g joseph /home/joseph/.npm
chown -R joseph:joseph /home/joseph/.npm
openclaw_installed="$(runuser -u joseph -- openclaw --version 2>/dev/null | grep -oE '[0-9]{4}\.[0-9]+\.[0-9]+' | head -n 1 || true)"
openclaw_recorded="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("meta", {}).get("lastTouchedVersion", ""))' "$OC_DIR/openclaw.json" 2>/dev/null || true)"
stale_openclaw_plugins() {
  runuser -u joseph -- openclaw plugins list --json 2>/dev/null | python3 -c '
import json, sys
try:
    plugins = json.load(sys.stdin).get("plugins", [])
except ValueError:
    plugins = []
print(" ".join(sorted({p["id"] for p in plugins if p.get("origin") == "global" and p.get("version") != sys.argv[1]})))
' "$openclaw_installed" || true
}
upgrade_marker="$OC_DIR/.openclaw-upgrade-$openclaw_installed"
openclaw_stale=""
if [ -n "$openclaw_installed" ] && [ -e "$upgrade_marker.done" ] && [ "$openclaw_installed" = "$openclaw_recorded" ]; then
  openclaw_stale="$(stale_openclaw_plugins)"
fi
if [ -n "$openclaw_installed" ] && { [ ! -e "$upgrade_marker.done" ] || [ "$openclaw_installed" != "$openclaw_recorded" ] || [ -n "$openclaw_stale" ]; }; then
  upgrade_snapshot="$OC_DIR/openclaw.json.pre-upgrade-$openclaw_installed"
  if [ ! -e "$upgrade_marker.started" ] || [ ! -e "$upgrade_snapshot" ]; then
    cp -p "$OC_DIR/openclaw.json" "$upgrade_snapshot"
    runuser -u joseph -- touch "$upgrade_marker.started"
  fi
  log "OpenClaw ${openclaw_recorded:-unknown} -> $openclaw_installed${openclaw_stale:+ (stale plugins: $openclaw_stale)}: running doctor --fix (config snapshot: $upgrade_snapshot)"
  for doctor_pass in 1 2 3; do
    if runuser -u joseph -- openclaw doctor --fix --non-interactive --no-workspace-suggestions; then
      break
    fi
    if [ "$doctor_pass" = 3 ]; then
      echo "[entrypoint] FATAL: openclaw doctor --fix did not converge; see output above." >&2
      exit 1
    fi
    log "doctor pass $doctor_pass did not finish cleanly; retrying"
  done
  openclaw_stale="$(stale_openclaw_plugins)"
  if [ -n "$openclaw_stale" ]; then
    log "updating plugins not at $openclaw_installed: $openclaw_stale"
    # shellcheck disable=SC2086 # plugin ids are space-separated words
    runuser -u joseph -- openclaw plugins update $openclaw_stale || true
    runuser -u joseph -- openclaw doctor --fix --non-interactive --no-workspace-suggestions || true
    openclaw_stale="$(stale_openclaw_plugins)"
  fi
  runuser -u joseph -- python3 - "$upgrade_snapshot" "$OC_DIR/openclaw.json" <<'PY'
import json
import os
import sys
import tempfile

ACCESS_PATHS = [
    ["channels", "whatsapp", "allowFrom"],
    ["channels", "whatsapp", "groupAllowFrom"],
    ["tools", "elevated", "allowFrom"],
]
with open(sys.argv[1], encoding="utf-8") as fh:
    before = json.load(fh)
with open(sys.argv[2], encoding="utf-8") as fh:
    after = json.load(fh)
for path in ACCESS_PATHS:
    src, dst = before, after
    for key in path[:-1]:
        src = src.get(key) if isinstance(src, dict) else None
        dst = dst.get(key) if isinstance(dst, dict) else None
    if not isinstance(dst, dict):
        continue
    if isinstance(src, dict) and path[-1] in src:
        dst[path[-1]] = src[path[-1]]
    else:
        dst.pop(path[-1], None)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(sys.argv[2]))
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(after, fh, indent=2, ensure_ascii=False)
    fh.write("\n")
os.chmod(tmp, 0o600)
os.replace(tmp, sys.argv[2])
PY
  runuser -u joseph -- openclaw config validate
  runuser -u joseph -- touch "$upgrade_marker.done"
  rm -f "$upgrade_marker.started"
  if [ -n "$openclaw_stale" ]; then
    echo "[entrypoint] WARNING: plugins still not at $openclaw_installed: $openclaw_stale. They will fail to load (WhatsApp is unavailable if whatsapp is listed); retrying on the next boot." >&2
  else
    log "OpenClaw upgrade migration to $openclaw_installed complete"
  fi
fi

# Secondary agents do not inherit model-provider environment keys at run time.
# Materialize the OpenRouter key as a static profile for the restricted public
# agent before the gateway opens and locks the auth store.
#
# AFTER the upgrade migration above, deliberately: this writes a database that
# doctor inspects, so it must not land in the middle of a maintenance pass.
# When it ran first and created that database itself, doctor found an agent
# store nothing had registered and refused to converge on it
# ("agent-deletion-journal (unverified-agent-databases)"), which crash-looped
# the first bot the console provisioned just as surely as the PermissionError
# before it. Doctor still runs before the gateway, so a key written here lands
# before the auth store is locked.
# OpenClaw >=2026.9 keys agents under agents.entries; older configs used agents.list.
public_agent_db="$OC_DIR/agents/public/agent/openclaw-agent.sqlite"
if [ -n "${OPENROUTER_API_KEY:-}" ] && python3 -c '
import json, sys
agents = json.load(open(sys.argv[1])).get("agents", {})
sys.exit(0 if "public" in (agents.get("entries") or {}) or any(a.get("id") == "public" for a in agents.get("list", [])) else 1)
' "$OC_DIR/openclaw.json" 2>/dev/null; then
  # Only ever written into a database OpenClaw made. This used to create the
  # file itself when it was missing -- which is what a bot with no state of its
  # own always hits -- and a database holding nothing but auth_profile_store is
  # one OpenClaw then refuses outright: assertCanonicalAgentPersistenceVersion
  # treats user_version 0 plus any application table as a schema needing
  # migration, so the public agent reported "uses schema version 0; run
  # openclaw doctor --fix to migrate persisted media before using it. Sessions
  # remain unavailable." for good. A key that cannot be written is recoverable;
  # an agent store OpenClaw will not open is not, so the absent database is
  # left to OpenClaw, which creates it when that agent is first used. The next
  # boot after that provisions the key, and every boot from then on is the
  # ordinary case.
  if [ ! -f "$public_agent_db" ]; then
    log "public agent model authentication deferred: OpenClaw has not created $public_agent_db yet; it is created when the public agent is first used, and the next boot provisions the key"
  # Never fatal, the same policy the sync steps below follow. A failure here
  # costs the public agent its model key until the next boot -- which retries
  # it, since this runs on every boot -- where a non-zero exit under `set -e`
  # would instead crash-loop the container and take the whole bot down.
  elif runuser -u joseph -- env PUBLIC_MODEL_API_KEY="$OPENROUTER_API_KEY" python3 - <<'PY'
import json
import os
import sqlite3
import time
from pathlib import Path

# Both the directory and the database are OpenClaw's to create -- the shell
# above has already checked that it did, so nothing here makes either.
database_path = Path("/home/joseph/.openclaw/agents/public/agent/openclaw-agent.sqlite")
database = sqlite3.connect(database_path)
# OpenClaw owns this schema: ensureAgentSchema creates schema_meta and stamps
# this agent's id. The database it has just created can still be reached here
# before it has written that table, and updating it regardless raised
# "no such table: schema_meta" and crash-looped the boot.
if database.execute(
    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
).fetchone():
    database.execute("UPDATE schema_meta SET agent_id = 'public' WHERE role = 'agent'")
database.execute(
    "CREATE TABLE IF NOT EXISTS auth_profile_store ("
    "store_key TEXT PRIMARY KEY, store_json TEXT NOT NULL, updated_at INTEGER NOT NULL)"
)
row = database.execute(
    "SELECT store_json FROM auth_profile_store WHERE store_key = 'primary'"
).fetchone()
try:
    payload = json.loads(row[0]) if row else {"version": 1, "profiles": {}}
except (TypeError, json.JSONDecodeError):
    payload = {"version": 1, "profiles": {}}
payload.setdefault("version", 1)
profiles = payload.setdefault("profiles", {})
profiles["openrouter:public-env"] = {
    "type": "api_key",
    "provider": "openrouter",
    "key": os.environ["PUBLIC_MODEL_API_KEY"],
}
database.execute(
    "INSERT INTO auth_profile_store(store_key, store_json, updated_at) "
    "VALUES ('primary', ?, ?) "
    "ON CONFLICT(store_key) DO UPDATE SET store_json=excluded.store_json, updated_at=excluded.updated_at",
    (json.dumps(payload, separators=(",", ":")), int(time.time() * 1000)),
)
database.commit()
database.close()
os.chmod(database_path, 0o600)
PY
  then
    log "provisioned public agent model authentication (openrouter)"
  else
    echo "[entrypoint] WARNING: could not provision public agent model authentication; the public agent has no model key until the next boot." >&2
  fi
fi

# Public WhatsApp prompt sync. The public agent's instructions live in the
# volume's openclaw.json (channels.whatsapp.direct["*"].systemPrompt), and nothing
# else on this boot path applies the config template, so copy the tracked prompt
# in on every boot. Only that key is written, after doctor (which could rewrite
# the file) and before the gateway reads its config. Never fatal.
runuser -u joseph -- python3 /usr/local/bin/sync-public-prompt.py \
  "$LIVE_SOURCE/workspace/docs/public-whatsapp-system-prompt.txt" \
  "$OC_DIR/openclaw.json" \
  "$LIVE_SOURCE/deploy/patch-openclaw-config.py" \
  | while IFS= read -r line; do log "$line"; done || true

# Reply-gate sync. The WhatsApp reply gates were turned off by hand-editing the
# live openclaw.json on the volume during the 2026-10-18 outage, and the repo held
# no trace of it, so it outlived every deploy. Those keys are tracked now: each is
# set to its config/openclaw.template.json value on every boot. Scalar leaves only
# -- no object or array is replaced -- so the live-only plugin keys that
# openclaw.plugin.json still requires survive (the 2026-10-12 crashloop). The ads
# line, groupPolicy and bindings are deliberately NOT governed; see README. To turn
# replies off set the Railway variable REPLIES_DISABLED=1, which is visible in the
# dashboard and enforced here on every boot. Never fatal.
runuser -u joseph -- env REPLIES_DISABLED="${REPLIES_DISABLED:-}" \
  python3 /usr/local/bin/sync-reply-gates.py \
  "$LIVE_SOURCE/config/openclaw.template.json" \
  "$OC_DIR/openclaw.json" \
  --applier "$LIVE_SOURCE/deploy/patch-openclaw-config.py" \
  | while IFS= read -r line; do log "$line"; done || true
# Optional integrations have a separate, narrow sync: disabling them must not
# replace live plugin configs, model access or WhatsApp account routing.
runuser -u joseph -- python3 /usr/local/bin/sync-runtime-plugins.py \
  "$LIVE_SOURCE/config/openclaw.template.json" "$OC_DIR/openclaw.json" \
  | while IFS= read -r line; do log "$line"; done || true
runuser -u joseph -- python3 /usr/local/bin/sync-maintenance-agent.py "$OC_DIR/openclaw.json" \
  | while IFS= read -r line; do log "$line"; done || true

# Non-fatal on purpose: a fatal validate here would turn a config nit into a
# crashloop, which is the 2026-10-12 and 2026-10-18 failure mode. The upgrade
# block above can afford a fatal one because it has a snapshot to roll back to.
runuser -u joseph -- env -u OPENCLAW_HOME openclaw config validate >/dev/null 2>&1 \
  || echo "[entrypoint] WARNING: openclaw config validate failed after the reply-gate sync; see $OC_DIR/openclaw.json" >&2

# A container killed mid-drain (a deploy landing during a promo cron run) leaves
# its gateway owner lease in the state DB for up to its 300 s TTL. The new
# container has a new hostname, so OpenClaw cannot reclaim it early and refuses to
# start; Railway's 10 quick restarts run out in ~2 min and the deploy CRASHES
# (2026-10-18 10:09 UTC). Wait the stale lease out here instead. Never fatal.
runuser -u joseph -- python3 /usr/local/bin/wait-gateway-lease.py \
  "$OC_DIR/state/openclaw.sqlite" \
  | while IFS= read -r line; do log "$line"; done || true

# --bind lan  : listen on all container interfaces so the platform can reach us.
# --tailscale off : no tailscaled in the container; remote access is via ingress.
log "starting openclaw gateway on port $PORT as joseph (bind=lan, tailscale=off)"
# Keep unknown WhatsApp LID DMs addressable and retain verified phone mappings
# across relinks. The loader also covers integrity-checked plugin captures.
export NODE_OPTIONS="${NODE_OPTIONS:-} --import=/usr/local/lib/genaie/whatsapp-lid-loader.mjs"
# A bounded local check publishes sanitized readiness for the CI project token.
# CI needs no SSH key or public gateway endpoint. This exits after one result.
if [ "${GENAIE_OVERNIGHT_STANDBY:-0}" = "1" ]; then
  GENAIE_STANDBY_RUNTIME="$(mktemp -d /tmp/genaie-standby.XXXXXX)"
  export GENAIE_STANDBY_RUNTIME
  chown joseph:joseph "$GENAIE_STANDBY_RUNTIME"
fi
# Read-only operator console API, off unless explicitly enabled. Backgrounded
# and never waited on, like the readiness probe below, so neither a crash nor a
# slow start here can abort this boot or disturb the gateway.
console_r2_account="${R2_ACCOUNT_ID:-}"
console_r2_bucket="${R2_BUCKET:-}"
console_r2_access="${R2_ACCESS_KEY_ID:-}"
console_r2_secret="${R2_SECRET_ACCESS_KEY:-}"
unset R2_ACCOUNT_ID R2_BUCKET R2_ACCESS_KEY_ID R2_SECRET_ACCESS_KEY
if [ "${GENAIE_CONSOLE_API:-0}" = "1" ]; then
  # The operator-config write key is deliberately NOT in SECRET_KEYS. That list
  # is exported into this shell, so the gateway and every cron run it spawns
  # inherit it -- and a campaign run must not be able to rewrite the config it is
  # about to act on. Capture it, remove it from this environment, and hand it to
  # this one child. Sanitised the same way SECRET_KEYS values are, because a
  # Railway variable can carry surrounding whitespace or quotes.
  # The release gates' read-scoped token goes the same way: only this child ever
  # needs it, so it is not in SECRET_KEYS and no campaign run inherits it.
  console_gate_token="$(trimmed "${CONSOLE_API_GATE_TOKEN:-}")"
  unset CONSOLE_API_GATE_TOKEN
  console_write_key="${GCP_SERVICE_ACCOUNT_WRITE_B64:-}"
  unset GCP_SERVICE_ACCOUNT_WRITE_B64
  console_write_key="${console_write_key#"${console_write_key%%[![:space:]]*}"}"
  console_write_key="${console_write_key%"${console_write_key##*[![:space:]]}"}"
  console_write_key="${console_write_key#\"}"; console_write_key="${console_write_key%\"}"
  console_write_key="${console_write_key#\'}"; console_write_key="${console_write_key%\'}"
  R2_ACCOUNT_ID="$console_r2_account" R2_BUCKET="$console_r2_bucket" \
  R2_ACCESS_KEY_ID="$console_r2_access" R2_SECRET_ACCESS_KEY="$console_r2_secret" \
  GCP_SERVICE_ACCOUNT_WRITE_B64="$console_write_key" \
  CONSOLE_API_GATE_TOKEN="$console_gate_token" \
    runuser -u joseph -- python3 /usr/local/bin/console-api.py &
  if [ -n "$console_write_key" ]; then
    log "console api enabled on port ${CONSOLE_API_PORT:-18790} (config writes on)"
  else
    log "console api enabled on port ${CONSOLE_API_PORT:-18790} (read-only: no write key)"
  fi
  if [ -n "$console_gate_token" ]; then
    log "console api accepts the release gates' read-scoped token"
  fi
  unset console_write_key console_gate_token console_r2_account console_r2_bucket console_r2_access console_r2_secret
fi
unset console_r2_account console_r2_bucket console_r2_access console_r2_secret
runuser -u joseph -- python3 /usr/local/bin/report-release-ready.py &
# setpriv execs the supervisor directly. runuser handles SIGTERM itself and
# force-kills its child after two seconds, defeating the gateway's drain budget.
# HOME is already /home/joseph in the runtime image; supplementary groups are
# initialized for the same unprivileged account used by all setup commands.
export GENAIE_CV_ACCEPT_NEW_ORDERS=0
log "new WhatsApp CV orders paused; existing CV orders can continue"
exec setpriv --reuid=joseph --regid=joseph --init-groups python3 /usr/local/bin/gateway-standby.py --port "$PORT" \
  -- openclaw gateway --port "$PORT" --bind lan --tailscale off
