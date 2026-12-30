# OpenClaw gateway — Railway deploy

## Required WhatsApp retry security mitigation

Every socket created by the pinned WhatsApp 2026.9.9 adapter is wrapped by the
mandatory loader security contract. `getMessage` always returns no message,
so the adapter's unverified fallback cache cannot be used by retry requests.
Authentication and group metadata caches are preserved. The loader covers
monitoring, reconnects, pairing, directory lookups and integrity-checked captures;
a changed contract refuses socket creation. Optional Web-version settings cannot
disable this protection. The image preloads the loader for operator CLI commands
and SDK workers as well as gateway children; repeated imports register it once.

Release 1 (`36cb9710cd786cd674670e76cc24f2e4d59bcc35`, deployment
`ba68cf80-36b2-4b05-beae-c67071f49e31`) forces `enableRecentMessageCache=false`.
Its running adapter reported `[whatsapp-security] retry-mitigation-v1 active` on
2026-12-05. Keep this mitigated image as the Release 2 rollback target.

Release 2 installs official `baileys@7.0.2` and `libsignal@6.0.1` with `npm ci`
from a committed lock into `/usr/local/lib/genaie/whatsapp-transport`. No packages
are replaced on a running volume. The module resolver sends adapter imports,
including plugin captures, to this image-owned installation. It verifies exact
versions, official tarball integrity, critical file hashes and libsignal's actual
resolution before enabling the patched outbound retry cache. Unverified Baileys
loads are refused. Expect `[whatsapp-transport] verified baileys=7.0.2 libsignal=6.0.1`
and `[whatsapp-security] patched-transport-v2 active`. Verification is shared across
native ESM and OpenClaw's synchronous jiti importer; each worker still verifies
its own dependency. Startup readiness checks both image integrity and every
connected socket owner's durable effective-profile attestation. Its
`whatsappEffectiveAccounts` lists the verified live accounts; nominal installed
versions alone cannot pass this gate. The adapter fallback stays disabled,
including after the bounded outbound cache expires.

Installed-runtime tests execute published receive/retry/status handling with
recording IO and no credentials/network, plus the installed adapter's socket
options and recovery contract. Status stanzas are acknowledged by the patched
transport; this is not evidence that every historic status-500 disconnect had
the same cause.

## Bounded account recovery

The existing native account connection controller remains the only recovery
owner. Its private, atomic state is in `runtime/whatsapp-recovery/<account>.json`.
Transport failures schedule 2, 5, 15, 30 and 60 seconds with ±20% jitter. Five
failed automatic attempts within 15 minutes start a 15-minute cooldown; one
probe is permitted afterward, and a failed probe restarts cooldown. Brief
connections retain failure history. Process restarts retain deadlines and
terminal reasons. Corrupt/unwritable policy state blocks sending and recovery.

401 requires operator-assisted linking without automatically deleting credentials.
440 stops until a competing owner is resolved and an explicit retry is requested.
Setup 403/405 invalidates the live Web-version cache once and retries once;
further rejection needs review. Only successful connections save last-known-good
versions; rejected revisions are retained per account and not retried repeatedly.
Pairing permits one expected 515 restart after credential persistence completes.
Planned stops, graceful deployment and standby do not spend the retry budget.
Application silence never independently reconnects a transport with healthy frames.

A restriction or account-level sending refusal holds the affected account. Shared
group advertising is fenced even if another number could post there. The incident
snapshots hashed group keys, so this fence survives the restricted socket leaving
the live roster and process restarts. Unknown membership conservatively holds
marketing until review; independently known unaffected groups may continue. Reviewed clearance must name the current incident.
A later restriction invalidates an earlier pending review. Recovery requests on
paused lines preserve their stopped state. Restriction markers and operator
requests are separate signals; only the native owner applies recovery state.

The account API adds optional `recovery` fields: state, sanitized reason,
attempt count, deadline and operator action. `POST /accounts/<id>/recover` accepts
exactly `{"reviewed": false}` (or true after restriction review), restarts only that
active account and preserves credentials. It never restarts the gateway. Existing
clients may omit/ignore the new fields. The console offers retry/review actions;
ordinary transport faults do not recommend relinking. Existing deduplication and
unknown-submission handling remain unchanged: no automatic replay or backlog flush.

Roll out backend before console, through the normal release-window and graceful
drain checks, preserving enabled/paused state. After offline fault injection,
verify a controlled operator conversation and observe the private lifecycle
journal for at least 24 hours before declaring Release 2 validated. No test
advertisements or automatic catch-up are sent. If validation fails, roll back to
the verified Release 1 image above. Never bypass a failed security check or restore
an unmitigated image. Official API migration and advertising policy remain separate.

The OpenClaw gateway (agent + internal cron + WhatsApp session) runs on **Railway**
(project `openclaw-gateway` / service `gateway` / environment `production`, EU West).
This directory holds the build that Railway ships. **This repo is the single source of
truth** — there is no hand-maintained `live-source/` copy anymore.

## Spread delivery trial

Deploy backend support before the console. The capabilities response must expose
`spreadDelivery: {version: 1, edit: true}` and the editable campaign field
`deliveryMode`; deployments leave all campaigns in standard mode unless an
operator opts them in. A mode change saves its timeout in the same audit commit
and waits for scheduler acknowledgement. Already persisted occurrence plans keep
their original order and deadline.

Spread plans and attempt telemetry live in workspace-scoped SQLite under the
Firestore runtime directory. Shared line locks include standard campaigns using
a trial line. Live eligibility, caps, roster and connectivity checks precede
dispatch. Expired targets are deferred; interrupted uncertain submissions are
not automatically repeated. Conversational replies keep their existing behavior.

Collect one recurrence cycle before enabling selected campaigns and another
afterwards. `python3 workspace/bin/campaign-delivery-report --from <ISO-with-zone>
--to <ISO-with-zone>` reads timing, outcome and deferral aggregates without
publishing group identifiers. Compare per-occurrence delivery spread and total
line activity, including standard sends sharing a trial line.

`python3 deploy/test_campaign_delivery.py` exercises persisted plans, contention,
expiry, live pauses, interrupted sends and a synthetic seven-day comparison.
The installed discovery test awaits the serialized inventory write path for LID
self-removal rather than relying on a 30 ms filesystem delay under CI load.

## How a deploy happens (the pipeline)

```text
PR → portable validation + secret scan + installed runtime compatibility
merge to main → repeat all checks → serialized release job → startup verification
                                                       ↘ exact image rollback on failure
```

`.github/workflows/deploy-main.yml` has three prerequisite jobs:

- **Portable validation** runs structure, documentation contracts, syntax, Python
  and Node tests, ShellCheck and actionlint on Node 26.12.1.
- **Secret and private-state scan** checks the source with gitleaks.
- **Installed runtime compatibility** builds the production Dockerfile with
  Node 26.12.1 and OpenClaw 2026.9.9, then tests SQLite, WhatsApp LID recovery,
  the installed gateway SDK, generic pool safety, and actual catalog/auth worker
  retirement and recreation. The container has no external network or production
  state. Required integration tests cannot skip. This job takes about ten minutes.

`Deploy verified production commit` depends on all three jobs and runs only for
`main`. It uses a production project token, uploads a temporary `git archive` of
that exact tested SHA, and records deployment ID, image digest and runtime profile
in the `railway-release` artifact. Local dirty and untracked files cannot enter
the upload. Railway rebuilds the same source; the recorded digest identifies the
image it actually produced, rather than asserting that separate builds are identical.

The job first installs Railway CLI 5.71.0. Its npm postinstall downloads a GitHub
release binary, so npm registry retry settings alone cannot recover a 504 from
that download. The workflow retries installation and `railway --version` up to
three times, waiting 10 then 20 seconds, within a five-minute step timeout. An
exhausted installation failure stops before the release helper runs and does not
upload an image. To recover a transient installation failure, open the failed
GitHub Actions run and choose **Re-run failed jobs**. This retries the deploy job
using the already-tested commit; the release helper still checks that it is the
current `main` before changing production.

The job checks a bounded, sanitized startup log record for the baked source SHA,
campaign transport, catalog/history policy, allocator setting, the connected main WhatsApp account and all ten
campaigns. Failure restores the previous successful deployment's
exact image digest and owned runtime settings, then verifies its startup. It
never installs crons or sends a test message. Startup verification for both release
and rollback allows ten minutes, covering the entrypoint's 330-second stale-lease
handoff plus channel startup. The release job has a sixty-minute ceiling to leave
time for recovery. This needs no SSH key, public
health endpoint or permanent monitoring process. Deployments are serialized;
queued releases whose SHA is no longer `main` exit without changing production.

**The gate only controls production after the one-time cutover below.** Until
`RAILWAY_TOKEN` is provisioned and Railway's direct GitHub source disconnected,
the existing integration can still deploy `main` before checks finish. Branch
protection is unavailable on the current repository plan; do not treat it as an
active safeguard.

When the operator intentionally pauses `default`, set the service-scoped
`GENAIE_RELEASE_REQUIRED_ACCOUNTS` to the currently connected posting line's ID
(or comma-separated IDs when several lines must survive the release). The
release helper captures the pinned lines' live state before deployment. Enabled
lines must reconnect; intentionally paused lines must stay configured and report
stopped, without a connected listener. The startup report must match the exact
predeployment paused set as well as the service's configured IDs. The default remains `default` when this variable is absent. Empty, sealed,
duplicate or malformed values fail before deployment. This setting never changes
any WhatsApp switch. Configure it with deployments skipped so the next verified
source release picks it up. Exact-image rollback verifies the same pinned lines;
older images can supply account-identified listener logs plus gateway readiness.

The Docker build stages the curated overlay at `/opt/live-source`; the entrypoint
syncs it onto the persistent volume at boot. The source marker records the tested
SHA, and the release verifies that marker instead of trusting a mutable checkout.

To change what the gateway ships (workspace code, cron jobs like the CV-promo ad targets,
agent context markdown, the public WhatsApp service policy, or the shipped reply and business defaults):
edit it in this repo, open a PR, merge. That's the whole flow. Three sets of
`openclaw.json` settings are synced on every boot by scripts baked at `/usr/local/bin/`:

- `deploy/railway/sync-public-prompt.py` copies
  `workspace/docs/public-whatsapp-system-prompt.txt` into
  `channels.whatsapp.direct["*"].systemPrompt`.
- The Customer Bot editor publishes reply instructions to
  `runtime/customer-bot/published.json` on the state volume. Live campaign tools
  supply current facts; retired published knowledge is ignored. Prior revisions
  are archived on replacement. Restore the state volume to recover publications.
  Who the bot replies to (everyone, ref-code customers only, or off) is
  `runtime/customer-bot/replies.json`, read by the public-service-gate plugin on
  every inbound DM; see "Customer Bot reply mode" in the top-level README.
- The entrypoint pauses new WhatsApp CV orders with `GENAIE_CV_ACCEPT_NEW_ORDERS=0`.
  The CV maker continues processing saved orders on their original WhatsApp lines.
- `deploy/railway/sync-reply-gates.py` sets the seven WhatsApp reply gates
  (`channels.whatsapp.enabled`, `dmPolicy`,
  `plugins.entries.whatsapp.enabled`, both `public-service-gate` `enabled` flags
  and the two `whatsapp-relevance-gate` ones), the two public prompt hook settings, plus the CV payment details
  (`public-service-gate` `cvMakerPaymentDetails`) to their
  `config/openclaw.template.json` values, and appends `"*"` to
  `channels.whatsapp.allowFrom` when `dmPolicy` is `"open"` — without it every DM
  is dropped. The two account-scoped gates — `accounts.default.enabled` and
  `accounts.ads.dmPolicy` — are held in the script's own `ACCOUNT_GATES` rather
  than read off the template, because the template seeds no WhatsApp account at
  all: a workspace makes its own lines from the console, and the first one it
  makes is called `default`. Each is forced only where the live config already
  has that account, so a bot whose user has not made that line is never handed
  one. It writes scalar leaves only and never touches `bindings`,
  `groupPolicy`, the `ads` account's listener or any `PRESERVE_PATHS` entry. Set the Railway
  variable `REPLIES_DISABLED=1` to turn the `default` line's replies off instead of
  editing the volume; it does not touch the `ads` account, which has no tracked
  off-switch here (editing the template does not reach the live config on Railway —
  silence the `ads` line by hand-editing the live `openclaw.json`, an edit the sync
  does not revert).

`deploy/railway/sync-runtime-plugins.py` also applies eleven optional plugin
`enabled` leaves from the template. It disables unused browser, canvas,
computer/device, geolocation, GitHub, Ollama, voice, Anthropic and xAI integrations.
It preserves plugin configs, model access, memory, file transfer, local execution,
WhatsApp gates, bindings and both accounts. To restore a governed plugin, set its
template `enabled` boolean to `true` and deploy. `--dry-run` reports without writing;
invalid input leaves the config untouched and does not block boot.

The rest of `config/openclaw.template.json` is still not applied (see README).
`deploy/railway/wait-gateway-lease.py` (also baked at `/usr/local/bin/`) runs just
before the gateway and waits up to 330 s for a stale gateway owner lease left by a
killed container to expire, so a deploy that lands mid-cron-run does not crash-loop
(look for `[entrypoint] gateway owner lease held by another host` in the boot log).

Cron job definitions (schedule, command, job timeout) are the exception to "merge
and it ships": they live in the gateway's cron state on the volume. For the ad
campaigns they are no longer in this repository at all. Each campaign is one
`campaigns/<slug>` Firestore document carrying its schedule, timezone, run
timeout (derived from its group count; see below), failure-alert number and
switch, and the console API's reconciler
brings the gateway's cron into line with it -- normally within five minutes of
the edit, and again on every boot. Nothing here has to be re-run after a merge.

What the gateway actually has, and what the console says it should have:

```sh
./deploy/gateway-campaigns.sh | python3 -m json.tool   # every campaign, as the console sees it
railway ssh -- openclaw cron list --all --json         # the jobs themselves
```

A campaign converted from a repository script keeps its original `<slug>-promo`
job name (recorded as `jobName`); one created in the console gets
`console-<slug>-promo`. Either way the command is
`python3 <workspace>/bin/run-console-campaign <slug>`, and the job name is also
the `runtime/cron-state/<jobName>/` directory holding today's sends and the
caption rotation -- which is why the converted names were kept rather than
tidied up.

There used to be ten `deploy/install-*-promo.sh` installers, a
`deploy/promo-crons.json` declaring what the ten jobs should be, and
`deploy/reinstall-promo-crons.sh` to compare and apply it. All of that is gone:
the schedules are operator data and are edited in the console. If a job ever
looks wrong, fix the campaign document (console, or
`workspace/bin/console-schedule`) and let the reconciler apply it; editing the
cron by hand puts the two out of step until the next reconcile overwrites it.

A **second job firing the same campaign** is the one thing the reconciler will
not resolve by itself -- either could be the one that posts -- so it refuses and
asks for operator review. Check for one with the `cron list` above after any
rename or hand-created job.

Reconcile or redeploy **outside the campaigns' window**. A same-day second
firing is safe in itself: each delivered group is committed immediately, so the
re-run skips the groups it already reached.

Group membership and the per-group ad caps are NOT cron state either: they are
the `groups/<jid>` documents and `settings/defaults` in Firestore, so turning
the caps on (`caps_enabled`) is a console edit, not a deploy.

## The published bot image

Production is released with `railway up` from uploaded source, so nothing in that path
ever produces a registry image. A bot the Genaie console creates for a workspace is
different: the console gives a new Railway service an image **by exact tag**, so one has to
exist. `.github/workflows/publish-bot-image.yml` is what makes it, building
`deploy/railway/Dockerfile` and pushing `ghcr.io/<owner>/genaebot:<commit>` (plus
`:main` on `main`). The commit is baked in as `SOURCE_COMMIT`, so a bot never misreports
which code it runs, and the job summary prints the `BOT_IMAGE=` line to copy.

It makes **no Railway call at all**. It only builds and pushes, so the running gateway and
every bot already provisioned keep serving while it runs; only `deploy-main.yml` deploys.
Publishing an image therefore never needs a quiet promo window.

### Releases reach every workspace's bot

Once a push to `main` has released **and verified** on the gateway, the deploy workflow's
last job, `promote-workspace-bots`, waits for that commit's image to be published and
tells the console it is the fleet's new target (`deploy/promote-workspace-bots.py`). The
gateway is the canary: a release that fails its startup check rolls the gateway back and
fails the deploy job, so that job never runs and no workspace bot hears of the release.

The console then rolls the image out itself, **one bot at a time**, each only when that
bot says it is quiet -- `GET /internal/console/release-window`, answered by the bot from
its own campaigns with exactly this gate's arithmetic (`deploy/release_window.py`). After
each restart it checks the bot answers for its workspace and that every WhatsApp account
connected before is connected again; a bot that fails is put back on its previous image
and the rollout pauses for everyone else until the next release. See the console's
`docs/provision-bot.md` for the rollout and its operator commands.

New bots are created from the same target, so `BOT_IMAGE` only matters until the first
release has been promoted. Every tag is an exact commit; `:main` is never used, so a bot's
code changes only when the rollout changes it. The job needs the repository variable
`CONSOLE_URL` and the secret `FLEET_RELEASE_TOKEN` (the console's value); without them it
warns and succeeds, so the gateway's release is never failed for a switched-off step.

## One-time wiring

1. Create a **project token** for `openclaw-gateway`, environment `production`,
   and save it as the repository Actions secret `RAILWAY_TOKEN`. Keep the token
   out of chat, Git and logs. This is the only release credential; no workspace
   billing token or SSH key is needed. Create it through the project owner's
   Railway settings access.
2. Confirm the correction PR passes all three prerequisite jobs and the secret
   exists. Keep the existing volume mounted at `/home/joseph/.openclaw`.
3. Disconnect the service's direct GitHub source **before merging the correction
   PR**, so merging triggers only the checked Actions release:

   ```sh
   railway service source disconnect \
     --project a251f752-3b49-4f72-8a71-4629bf2fced0 \
     --service 503baf60-c897-4a77-812a-719195705031 \
     --environment 2cae37a4-8e24-41db-87ed-9a3a7c9eff22 --json
   ```

4. Complete the live cron preflight below, then merge, watch the `main` workflow,
   and inspect its `railway-release` artifact.
   Confirm `healthy`, the tested SHA, image digest, selected runtime flags, the connected main account,
   all jobs, and no `rollbackError`. A missing secret fails the job before any
   production mutation; provision it before the cutover to avoid a deployment gap.

The required WhatsApp account is `default` (the main line). When enabled before
deployment, it must remain enabled and connect at startup. If deliberately
paused beforehand, it must remain configured and confirmed stopped; the release
never starts it. Missing lines, ambiguous stops and unexpected pause-state changes
still fail verification. `ads` is optional for deployment and
rollback readiness, so its authentication outage no longer forces otherwise
healthy releases to roll back. Startup records retain `expectedAccounts` and
`connectedAccounts`, and also expose `requiredAccounts`, `disconnectedAccounts`
and `degraded`. An offline configured ad line therefore appears as `ready:true`,
`degraded:true`, `disconnectedAccounts:["ads"]`; this confirms deployment health,
not working advertising delivery. No account, credential, job, routing rule or
campaign definition is disabled or rewritten by this policy.

The same main-line requirement applies to structured rollback reports. Legacy
images with only an aggregate startup failure or unlabeled listener logs cannot
prove which account connected; their exact image can still be restored, but the
verifier fails closed rather than claiming main-line health from an ads listener.
Those old images cannot emit the new detailed readiness record. All releases
built with this policy report main-line readiness without waiting for ads.

Require the three status checks and PRs in branch protection if the repository
plan later supports it. The production gate is the deploy job's `needs` list
combined with the disconnected direct source.

## Cron preflight before merging

Check production cron activity immediately before a planned merge. The main
workflow spends about ten minutes in compatibility checks before deployment
starts, so reserve time for CI, the build, startup verification and a possible
rollback. Prefer a quiet gap with at least thirty minutes until the next
campaign, and check again if the release is delayed. Keep the PR open while
campaigns are running or the available gap is too short.

Read the live schedule using the existing local operator login and SSH key:

```sh
export RAILWAY_PROJECT=a251f752-3b49-4f72-8a71-4629bf2fced0
export RAILWAY_SERVICE=503baf60-c897-4a77-812a-719195705031
export RAILWAY_ENVIRONMENT=2cae37a4-8e24-41db-87ed-9a3a7c9eff22
source ./deploy/gateway-exec.sh
"${GATEWAY_OPENCLAW[@]}" cron list --all --json
```

Require empty `state.runningAtMs` markers, no active campaign processes under
`/proc`, and no unfinished `cron_run_receipts` in the live state database. Use
the live `nextRunAtMs` values to find the next campaign; installers can leave
live schedules different from the repository manifest. Leave cron definitions
enabled and let active work finish normally.

The startup report runs after the gateway restarts, so this operator preflight
must happen before merging. GitHub CI's release gate validates the tested
source and startup; it does not acquire a pre-deployment cron lock.

As a backstop, the deploy job's *Wait for a quiet promo window* step
(`deploy/promo-deploy-window.py`) asks the gateway for its live campaign list
and holds the release while any enabled campaign may still be sending or starts
within 20 minutes. CI reads that list over the console API with
`CONSOLE_API_GATE_TOKEN` (below), not over `railway ssh`, which needs an SSH key
registered with the Railway account that a GitHub runner cannot have --
`RAILWAY_TOKEN` authenticates only the HTTP API. An operator runs
`./deploy/gateway-campaigns.sh` instead, which goes in over `railway ssh` and
names the project, service and environment explicitly (the same three ids
`deploy/railway-release.py` releases with, defined once in
`deploy/gateway_campaigns.py`), because a checkout need not be linked to one. "May still be sending" is the engine's
worst case for that campaign's current group count (full start jitter, the
longest gap between every send and the per-send allowance), capped at its job
timeout: about 69 minutes for a 46-group campaign. Reading the live list is also
what made console-created campaigns visible to this gate, which they were not
while it read committed files. If the gateway cannot be reached the gate refuses
rather than guesses. The same step reports the schedule guardrails and fails the
release when a campaign cannot finish inside its own timeout (see the repository
README). It waits up to 45 minutes; beyond that it fails and names the next
quiet time, and GitHub Actions → *Re-run failed jobs* after that time releases
the same commit. A deliberate restart during a run is a manual dispatch with
`ignore_promo_window`. The step sees only the committed manifest, not live
schedule drift or console-created campaigns, so it does not replace the checks
above. It exists because the 2026-11-09 08:31 merge of #184 restarted the
gateway at 08:42, inside fruit-trees-promo's 08:40 run, and with no automatic
catch-up fruit-trees posted to no group that day.

## Recovery

The release refuses to mutate production without a known previous image digest.
On failure it cancels a still-pending candidate by deployment ID before restoring
the exact previous successful image and verifying startup. A missing new image
digest, build, provenance, runtime flag or channel/job failure triggers recovery. Read the
release artifact for its rollback deployment ID and digest. If rollback fails,
`rollbackError` is recorded and the workflow remains failed; a
`candidateCancellationError` also requires inspection for a late build using the
unique `releaseMessage` from the artifact. An ambiguous upload without a confirmed
deployment ID is never treated as fully recovered. In either case, inspect that specific
deployment and restore a known healthy image through Railway before retrying.
Do not downgrade migrated OpenClaw state.

To deploy a corrected release normally, open a PR and use the same pipeline. To
repeat a verified release, manually run the workflow on `main` with profile
`preserve` (the default). Normal pushes also preserve the existing catalog
retirement setting: `1` resolves to `catalog-trial`, `0` or an absent variable
resolves to `baseline`. An unrecognized value aborts before mutation. Explicitly
choose `baseline` to disable retirement or `catalog-trial` to enable it. Artifacts
record `requestedProfile` and the resolved `profile`, and startup verifies the
resolved setting. Failed releases still restore the prior image and settings. Avoid `railway up` from a working checkout: it can include unrelated
local files, bypass the CI gate and obscure which source actually ran.

> The old `/home/joseph/openclaw-deploy/` directory (with its own `live-source/`,
> `railway/Dockerfile`, `entrypoint.sh`) is **deprecated** — kept only as historical
> seed/volume tooling. Do not edit `live-source/` there; it no longer feeds production.

## Volume seeding & recovery

The gateway's final boot command preloads the repository's
`whatsapp-lid-loader.mjs` compatibility patch. It preserves incoming DMs when
WhatsApp supplies an opaque sender ID without a phone mapping, and archives
account-scoped routing hints under `runtime/whatsapp-identities/` so relinking
cannot erase them. Cached phone aliases never establish restricted access or
administrator authority without current evidence. It also preserves LIDs in
outbound targets and command-owner comparisons. Standalone CV delivery adds the
loader to its CLI environment, so manual approval does not depend on inheriting
the gateway's environment. The loader covers plugin captures as well as the installed adapter and
checks its patch anchors against the pinned OpenClaw version. See the root
README's WhatsApp reception troubleshooting before upgrading OpenClaw; a healthy
channel status alone does not verify inbound messages and replies.

The same loader resolves the WhatsApp Web client version. Upstream opens each socket
with the version constant Baileys publishes for itself, which WhatsApp rejects once
that build is retired -- `Web connection closed during setup (status 403/405)`, and no
QR for a new link. `whatsapp-web-version.mjs` reads the live `client_revision` from
`web.whatsapp.com/sw.js` at connect time, caches it for six hours, holds a failed
lookup for a minute so a reconnect storm makes one request, and falls back to the
last successfully connected version, then the upstream constant. A rejected revision is excluded per account. `GENAIE_WHATSAPP_WEB_VERSION=0` restores upstream behaviour. The
patch anchor is checked like the others, so an upstream rewrite fails visibly instead
of silently leaving the stale version in place. The resolver logs
`[whatsapp-version] opening WhatsApp Web sockets with revision <n>` once per
revision, so a refused handshake can be told apart from a patch that never
applied; see the root README's WhatsApp Web client version section.

Durable state is a Railway volume at `/home/joseph/.openclaw` (seeded once from the local
Docker volumes). Seed mode (`OPENCLAW_SEED_MODE=1`) idles the container so state can be
pushed via the CLI; auto-seed extracts `openclaw-state.tgz` / `runtime-seed.tgz` from the
volume root on boot. See the entrypoint (`deploy/railway/entrypoint.sh`, steps 0–1.6) and
the project memory notes for the full seed/stuck-session recovery procedure.

**`GENAIE_COLD_START=1`: a bot that starts from nothing.** A workspace's own bot is
created by the Genaie console with a brand new, empty volume, and nothing can put a file
on a Railway volume before its first boot — the public API has no volume-file call, and
`railway volume files upload` wants a CLI and a human. With this set, the entrypoint
installs the baked `config/openclaw.template.json` as the initial `openclaw.json` instead
of refusing to boot. Nothing else on the boot path applies that template, so this is where
a fresh volume's config comes from; the template is static configuration only, and the
paths `patch-openclaw-config.py` would otherwise carry over from a live config are runtime
state and personal data a new bot has none of. Secrets still come from `.env`:
`gateway.auth.token` names `GATEWAY_AUTH_TOKEN`, set per bot.

Set it only on a bot that is meant to have no state. **Do not set it on this gateway**, or
on any bot with real state: the `exit 78` guard it bypasses is what catches an unmounted or
mis-mounted volume, and losing that turns a mounting mistake into a silent fresh start on
top of state the bot could not see. Leaving it set after the first boot is harmless (the
config exists, so the branch is never taken), but clearing it restores the guard.

A new volume also arrives **owned by root**, and that is a separate problem from the config:
the entrypoint runs as root but the gateway and every setup step that matters run as
`joseph`, and the state tree OpenClaw makes for itself (`state/`, `credentials/`,
`identity/`, `agents/`) is created by nobody before it. So step 3 hands the mount point
itself to `joseph` before anything runs under that account. Without it the first boot
crash-loops on a `PermissionError`, which is how the first bot the console provisioned
failed (2026-11-26): the config template had installed fine and the boot still never
reached the gateway. The chown is not recursive, deliberately -- the tree below it is
covered path by path, and a whole-volume sweep on every boot is not affordable.

One thing a cold-started bot does **not** get on its first boot: the public agent's
OpenRouter profile. That is written into the public agent's own OpenClaw database, and on a
fresh volume no such database exists yet -- OpenClaw creates it when that agent is first
used. The entrypoint will not create it in OpenClaw's place: a database holding nothing but
`auth_profile_store` is one OpenClaw refuses to open at all (`user_version` 0 plus an
application table reads as a schema awaiting migration, so the agent reports "Sessions
remain unavailable" permanently), which is strictly worse than a missing key. So the step
logs that it deferred, and the first boot after the agent's database exists provisions the
key. Watch for `public agent model authentication deferred` in the log of a newly created
bot; it is expected there and nowhere else.

## WhatsApp stability and account recovery

The checked-in Railway deploy configuration sets `overlapSeconds: 0` and
`drainingSeconds: 360`, covering OpenClaw's 330-second shutdown budget. Keep one
replica and the native ownership lease; do not shorten the drain or manually clear
a live lease. The final privilege drop uses `setpriv` to exec the supervisor directly,
so `runuser` cannot cut its graceful shutdown short with its two-second kill timer. Scheduled standby remains enabled with its existing quiet-work guard.
The supervisor records planned standby, morning wake and platform shutdown signals;
the adapter records account-specific socket transitions using existing callbacks.
No new reconnect controller, timer, polling worker or watchdog setting is added.

Audit files live on the persistent volume at
`/home/joseph/.openclaw/runtime/whatsapp-health/events-YYYY-MM-DD.jsonl`. They contain
UTC timestamp, accountId, deploymentId, runId, connectionId, event, reason,
statusCode, planned, recovery deadlines, effective transport versions and the security profile. The journal is private (0600), retains 14 UTC days and is
capped at 1 MiB per day; failure or a full journal never stops the gateway.
`GENAIE_WHATSAPP_HEALTH_AUDIT=0` disables both adapter and supervisor audit writes.
Authentication failures and session conflicts are not phone restriction notices.

Before account recovery, inspect `openclaw channels status --json` through the
existing gateway helper. Its OpenClaw commands run as `joseph`, with
`HOME=/home/joseph` and `OPENCLAW_HOME` unset, matching the gateway's plugin
installation. Raw installer commands retain their existing privileged access.
Use **`--account ads`** on every ads login/logout command;
never omit the account and accidentally operate on `default`. Do not create a
standalone sender or concurrent login process for an already connected account.
For terminal invalid authentication, first preserve a private copy of its auth
directory, stop the affected listener with the account-specific logout command,
then perform one account-specific QR login and verify status. Logout deliberately
clears that account's credentials, so use it only for confirmed invalid authentication,
not transient reconnects. A phone scan is an operator action; do not retry QR login
automatically or send a test ad. A session conflict requires checking competing
owners before deciding whether relinking is necessary.

The ads trial pauses `let's build bindura` and `BULAWAYO ADVERTS`, leaving exactly
10 active ads groups and 29 configured campaign/group combinations. Campaigns check
existing listener status after start jitter; unavailable targets are not submitted
or marked sent. If an already-issued request loses its listener, its existing
uncertain-send receipt is preserved while remaining targets for the disconnected
account are deferred. Other accounts continue. Deferred work is not queued for a
catch-up burst. Record seven days of authenticated operation, including nightly
sleep/wake results and any separately captured phone restriction notice.

For the next round, ads runs **group broadcasts only**. The boot reply-gate
synchronizer enforces `channels.whatsapp.accounts.ads.dmPolicy="disabled"`
without disabling its listener. Native DM admission blocks automated replies,
typing, service actions and enquiry-triggered alerts, including administrator
and sibling-line DMs. Default customer replies remain open. Keep enquiry links
on default and retain the current groups, campaigns and standby schedule.
Deploy and verify the policy before a single ads relink if authentication is
invalid; keep regular WhatsApp on the phone for this test. Review after seven
days, recording manual replies and extra links as confounders. Do not
automatically resume replies: restoring the template policy to `"open"` and
deploying is a separate decision.

## Verify a deploy

```sh
railway logs        # expect: [whatsapp] ... starting provider, [gateway] ready,
                    #         [entrypoint] synced source overlay from /opt/live-source/workspace,
                    #         [entrypoint] public WhatsApp prompt updated|unchanged
                    #         [entrypoint] reply gates unchanged (12 paths already match the template)
```

The release artifact also retains the `GENAIE_RELEASE_READY` record emitted once
at startup; it contains no credentials, phone numbers or raw account bindings.
The startup check requires each live entry job for every enabled campaign,
including `console-entry-<slug>-<id>` jobs for campaigns created without a schedule.
Campaigns with explicit timeline entries need no legacy campaign-level hour or
minute. Both release gates use the entry times, including confirmed times while
an edit is pending; campaigns with no runs hold no restart window. Legacy rows
without entry data still require their campaign-level posting time.
The startup reporter includes those names alongside the legacy `-promo` and
`-feed` names, so a missing or disabled independent run fails verification.
Confirmed paused or deleted entries are excluded, and a campaign with no runs
requires no job. A pause awaiting confirmation
still requires the job. If any required jobs are missing, the check names them
in the workflow log and rolls back the release.

A `reply gates updated: ...` line instead means the live config had drifted and was
corrected; `reply gates NOT synced: ...` means it was left alone and the previous
values still apply. A `WARNING: openclaw config validate failed after the
reply-gate sync` line is never fatal but always worth reading.

## Cost measurement

The October 11 OpenClaw/Node upgrade coincided with a sustained memory increase.
Memory represented about 91% of compute usage on October 27. The target is about
$10/month, retaining both WhatsApp lines and core bot capabilities. Keep one
replica and preserve the approved overnight standby schedule described below.

The workspace compute email alert is $8, with no hard shutdown limit. Inspect it
with `railway usage limit status --json`. A forecast is not a spending cap.

Railway's historical resource charts and actual invoice line items are the
source of truth. Reports below are **manual snapshots** using the local login;
there is no scheduled collector, extra billing credential or added hosting cost.
The report keeps provider forecasts, linear resource projections and invoices
separate. On October 27 the provider forecast was about $12.20, while
period-to-date spend extrapolated over the actual 31-day cycle was about $22.46.
Neither number proves that the target has been reached.

For each stable profile, capture an initial snapshot, then another after seven
full days, outside the repo:

```sh
python3 deploy/railway-cost-report.py --since 1h > /tmp/railway-baseline-start.json
# Seven full days later, with the same baseline image/profile:
python3 deploy/railway-cost-report.py --since 7d \
  --baseline /tmp/railway-baseline-start.json > /tmp/railway-baseline-week.json
```

The comparison reports resource spend deltas per day only within the same scope
and billing cycle. Across a cycle boundary use Railway history instead. The
metric window can be frozen with `--since <UTC timestamp> --until <UTC timestamp>`.
Current flags are not proof of past configuration; use the deployment timeline
and release artifacts to exclude intervals containing an unintended rollout.

Establish the Node 26 baseline with `GENAIE_CAMPAIGN_TRANSPORT=cli` and
`GENAIE_CATALOG_IDLE_RETIREMENT=0`. Then manually run the checked workflow on
`main` with profile `catalog-trial` for a matched seven-day candidate window.
Keep Node, OpenClaw, plugins and sender unchanged. Compare **total resource cost
per day** and campaign volume, not just idle RSS. Promote retirement only if the
candidate reduces that rate by at least **5%**, with no missed/duplicate sends,
worker failures, unexpected restarts, channel/CV failures or latency regression.
If inconclusive or worse, explicitly run the baseline profile again. Normal
pushes preserve the selected setting, so unrelated deployments do not end a trial.
A source deployment still changes the experiment: record its timing and compare
matched workloads before declaring savings.

Check both connected WhatsApp accounts, inbound replies, CV processing and the
next normal campaign runs; do not send extra promotional test messages. Retain
the $8 email alert and no hard shutdown cap. Do not lower the memory ceiling or
downgrade migrated state to force a billing target. The $10 goal remains unproven.

An allocator trial is separate from plugin trimming: set `MALLOC_ARENA_MAX=2`
through Railway variables, restart, and compare equivalent settled windows against
the plugin-only deployment. Keep it only if memory improves without worker errors,
restarts or functional regressions; otherwise remove the variable and restart.
It is deliberately not baked into the image without measurements. If the target
is missed, profile worker heaps and native memory next; lowering only the main
JavaScript heap limit does not bound the workers or native allocations.

### Initial rollout: 2026-10-27

The plugin policy was deployed successfully: startup now reports 8 loaded plugins
instead of 19. Both WhatsApp accounts connected without channel errors, and all
12 campaigns and both feeds remained enabled. CV and feed CLI smoke checks and
the portable test suite passed.

Twelve idle samples per deployment, ten seconds apart, gave these averages over
the last six samples (MiB):

| Configuration | Container memory | Anonymous memory | Gateway RSS |
| --- | ---: | ---: | ---: |
| Optional plugins disabled | 1658 | 1062 | 1073 |
| Same image, `MALLOC_ARENA_MAX=2` | 1593 | 1014 | 1020 |

The short allocator trial is inconclusive: its small difference includes cache
variation and neither run covers campaign load. The variable was removed rather
than making the experiment permanent. The $10 target is **not yet verified**;
measure seven full days from the verified baseline release before declaring savings.

The earlier memory-pressure sample found a 323 MiB main heap plus 520 MiB of
sampled worker heaps, with incomplete worker coverage. The largest sampled worker
was the prepared model catalog (130 MiB), followed by session transcript storage
(72 MiB), state reads (46 MiB), SQLite storage (50 MiB) and disk budgeting (42 MiB).
This points the next profiling pass at core worker lifetime/retention and native
RSS, rather than imposing a smaller main JavaScript heap or reverting migrated
state. Loaded plugin count alone does not establish proportional memory savings.

### Runtime and campaign optimizations

The runtime is pinned to Node 26.12.1 while OpenClaw stays at 2026.9.9. Compare the
runtime-only deployment against Node 24 before attributing savings to the changes
below; the full-week billing comparison remains the acceptance test.

Setting `GENAIE_CAMPAIGN_TRANSPORT=rpc` enables one lazy Node gateway SDK
client per promo campaign. The image keeps `cli` as its default because the SDK
client retained about 165 MiB during idle send gaps in the initial measurement;
faster startup alone does not establish a net cost reduction.
Python talks to that helper over private stdin/stdout;
no extra service or network listener is created. The helper connects to the local
gateway using its existing authentication, sends images through the normal
gateway media path, and closes when the campaign exits. Existing account routing,
random send gaps, queued-reconnect handling and per-group commits remain in the
broadcast engine. Stable per-day/content/account idempotency keys accompany sends.
The helper never replays a request or falls back to the CLI after a timeout or a
lost acknowledgement. Dry runs never start it. Set
`GENAIE_CAMPAIGN_TRANSPORT=cli` and redeploy to restore per-message CLI startup.

`patch-worker-idle.py` makes one guarded change to the installed OpenClaw 2026.9.9
model-catalog pool: its workers become eligible for upstream idle retirement after
60 seconds. The upstream five-minute anti-churn window on subsequent workers,
active-task protection, native-section draining and source-capture cleanup stay
intact. Catalog requests already carry the complete reconstruction input. Database
worker lifetimes are unchanged; the canonical-validation pool already closes at
the end of each batch. A changed OpenClaw version or patch anchor fails the build.
The image and explicit baseline release set `GENAIE_CATALOG_IDLE_RETIREMENT=0`.
An explicit `catalog-trial` release enables it, and subsequent ordinary releases
preserve that choice. Correctness passes do not establish
a cost benefit.

The additional workflow profiles change one setting while preserving the others:

| Profile | Setting enabled | Restore that experiment |
| --- | --- | --- |
| `history-trial` | `GENAIE_HISTORY_IDLE_RETIREMENT=1` | Set it to `0` and redeploy |
| `archive-trial` | `GENAIE_ARCHIVE_IDLE_RETIREMENT=1` | Set it to `0` and redeploy |
| `allocator-trial` | `MALLOC_ARENA_MAX=2` | Set it to `0` (glibc default) and redeploy |
| `sender-trial` | `GENAIE_CAMPAIGN_TRANSPORT=rpc-once` | Set transport to `cli` and redeploy |
| `cache-trial` | `GENAIE_WHATSAPP_CACHE_CLEANUP=1` | Set it to `0` and redeploy |
| `standby-trial` | `GENAIE_OVERNIGHT_STANDBY=1` | Set it to `0` and redeploy |

`preserve` retains all seven runtime settings, including catalog and archive retirement.
`baseline` restores CLI transport, stock catalog/history/archive retention and glibc's
default arena policy; `catalog-trial` selects that baseline plus catalog retirement.
The release records all settings and validates them in the startup report;
rollback restores the previous image and all owned settings. These trials must
be measured separately before combining their results.

`patch-history-idle.py` shortens only the existing history, projection and
maintenance owner's idle rotation from thirty to five minutes when opted in.
The owner still waits for active scopes to release, rotates/joins native workers,
and only then releases database custody. Pool auto-retirement remains disabled.
Writer, lease-heartbeat, archive/reclamation and usage-worker policies stay
upstream. The required runtime test uses real SQLite databases and all three
history lanes, verifies two retirement/recreation cycles, active-scope protection,
integrity/data preservation and opt-out behavior. Do not extend this patch to
other database owners without their own lifecycle tests.

`patch-archive-idle.py` separately opts retained session-archive/reclamation
workers into a five-minute deadline on their existing idle timer instead of thirty
minutes. It is disabled by default (`GENAIE_ARCHIVE_IDLE_RETIREMENT=0`). The
`archive-trial` release enables only this flag and preserves overnight standby
and the other runtime settings; ordinary releases preserve it and rollback
restores its prior value. Set it to `0` and redeploy to restore upstream retention.
Deploy the console's matching `RELEASE_PROFILE` exclusion before activating the
trial, so new workspace bots do not inherit the gateway's experimental flag.

The patch changes only the idle deadline after an admitted operation settles.
New work cancels that deadline. The existing close path waits for active work,
joins native worker exit, verifies SQLite/lease cleanup, and only then removes
the retained owner. Cleanup failures keep the owner's existing failure behavior.
Finite canonical-validation scopes without a retention callback, archive read
sessions, writer/heartbeat workers and the canonical-validation pool keep their
existing lifetimes. Runtime version or ownership/close contract drift fails the
image build rather than applying the patch to an unknown runtime.

The required installed-runtime test uses real archive workers and SQLite:
two retire/recreate cycles, active-work draining, another agent's isolation,
requests arriving during native close, exit/cleanup acknowledgements,
cleanup-failure retention and retry, unchanged archive bytes and hashes,
decoded archived-conversation reads, scoped validation, integrity and opt-out.
These establish correctness, not a memory or billing reduction. Before promoting
the trial, compare matched full-week cost and workload intervals using the
existing cost/memory reports, retaining overnight standby and the current memory
ceiling. Accept it only under the existing 5% total-resource-cost criterion with
no missed/duplicate sends, database failures, worker churn or latency regression.

The `rpc-once` campaign transport loads the identical upstream `GatewayClient`
through the pinned SDK's narrow client re-export. It starts one helper per
request and joins it before returning, so no SDK process remains during random
send gaps. It preserves account/media parameters, deterministic idempotency keys,
per-group commits, reconnect queuing and the no-replay rule after an uncertain
acknowledgement. The loader rejects a changed OpenClaw version or export contract.
The persistent `rpc` transport remains available for controlled comparisons.

An isolated October 29 fixture benchmark issued three read-only status requests
per transport. Mean peak process RSS was about 215 MiB for the stock CLI and
113 MiB for the narrow one-shot sender; mean process CPU was 2.58 versus 0.86
seconds. These are local startup measurements, not production send latency or
monthly savings. Two paired allocator tests each created/retired three real
history lanes through three cycles. Settled RSS was 470/417 MiB with default
arenas and 482/413 MiB with two arenas: no repeatable settled-memory reduction.
Keep the allocator trial disabled unless a matched production comparison supplies
better evidence.

### Expired WhatsApp metadata cleanup

`GENAIE_WHATSAPP_CACHE_CLEANUP=1` opts into a guarded adapter-load patch for
WhatsApp 2026.9.9 (`cache-trial` release profile). The release owns this setting,
checks it in startup verification and restores it during rollback.
Once per minute, each metadata owner's existing lifecycle
releases only entries whose original expiry has passed from its local,
reconnect and Baileys metadata caches. Fresh values, expiry times, metadata
fetching, mentions, reconnect fallback and account routing stay unchanged.
The unreferenced cleanup timer stops with its owner. No credentials, durable
messages, campaigns or features are removed. Unset the variable or set it to
`0` and redeploy to restore stock retention.

Tests exercise the pinned adapter's actual cache-owner code with its socket
replaced by a fixture, covering valid cache hits, expiry/refetch, reconnect
fallback, owner shutdown and account isolation. This establishes behavior,
not production RSS savings: V8 may retain freed pages for reuse. Measure a
comparable campaign and idle interval before attributing billing savings.

### Memory attribution: November 2, 2026

Use the operator report before proposing another memory change. It reads cgroup
counters, process RSS/PSS and the existing diagnostic recorder. It starts no
gateway during standby and installs no collector:

```sh
python3 deploy/railway-memory-report.py > /tmp/gateway-memory.json
python3 deploy/railway-cost-report.py --since 1h --memory > /tmp/gateway-baseline.json
```

The default report labels the recording timestamp and worker sample age. An idle
gateway can return old startup samples; never subtract them from current RSS to
infer native memory. Workers are grouped by their upstream diagnostic script
names, which do not necessarily identify a unique owner. RSS, PSS, container file
cache and V8 heap totals overlap. ArrayBuffers are already included in external
memory. Worker coverage excludes nested workers.

For fresh counters, explicitly opt into the bounded inspector probe:

```sh
python3 deploy/railway-memory-report.py --live-workers > /tmp/gateway-live-memory.json
```

This uses the pinned 2026.9.9 worker registry and public Node worker heap counters.
It opens a temporary loopback inspector, checks the gateway PID, samples counters
without pausing or dumping the heap, disconnects, and verifies port 9229 closes.
An existing inspector is left untouched. A failed probe is reported separately;
if cleanup could not be verified, inspect loopback port 9229. OS counters precede
the transient CLI/Node probes. Exclude their overhead from a billing comparison.
The installed-runtime integration test verifies inspector closure, real worker
heap sampling, and a subsequent SQLite-backed history read.

At 06:01 UTC, Railway reported $7.196443 in cycle-to-date usage: memory $6.511739
(90.49%), CPU $0.413485, egress $0.190896 and volume $0.080323, with negligible
backup charges. The cycle began October 20 at 18:50:31 UTC. OpenRouter/Vercel model
charges are separate. The current deployment already enabled `rpc-once`, catalog
and history retirement, expired-cache cleanup and overnight standby. November 1
overnight memory settled around 64 MB before the November 2 wake. These are
observations, not evidence for enabling the same optimizations again.

A fresh 06:20 UTC probe measured 1,308,618,752 bytes gateway RSS, 312,423,200 bytes
main heap used and 363,411,704 bytes across nine direct worker heaps. The history
and maintenance lanes retained two workers totaling 113,281,512 bytes of heap;
their request sequences were 316 and 230 despite both being idle at capture.
Usage read/refresh lanes had no workers. Shorter idle timers could churn those
repeatedly used workers. Disabling speculative history prewarm in an isolated
fixture saved about 18 MiB of worker heap but did not establish a worthwhile
whole-process reduction, so no prewarm or worker-policy change was shipped.

The operator report also supports a one-shot source-page-cache experiment:

```sh
python3 deploy/railway-memory-report.py --release-source-cache > /tmp/gateway-source-cache-trial.json
```

This asks Linux to release clean `.js`, `.mjs`, `.cjs` and `.json` pages under the
immutable installed OpenClaw `dist/` directory using `POSIX_FADV_DONTNEED`. It
does not delete or rewrite files, follow symlinks, touch databases/credentials,
release V8 objects, or invoke host-wide cache clearing. The scan has a 20-second
budget; errors and incomplete scans are reported. No timer or startup change
automatically repeats it. Future imports can read the same files normally.

A single 06:26 UTC production trial advised 9,296 files (309,926,241 source bytes).
After two seconds, file cache fell by 63,684,608 bytes (60.7 MiB), while container
memory fell by 58,601,472 bytes (55.9 MiB). Concurrent anonymous memory increased.
Resident source-page counts had substantially overstated reclaimable cache;
shared/mapped pages and kernel advisory behavior prevent assuming all resident
source is reclaimable or billed to this cgroup. This short, roughly 2.9% container
decrease does not meet the existing 5% sustained-cost acceptance criterion.
No automatic cleanup policy or new production worker patch is justified yet.

Capture matched wake, post-campaign and idle reports with the same deployment
and settings. Compare Railway raw metrics and actual full-week resource spend,
record campaign/CV workload and standby hours, and exclude deploy overlaps and
operator probes. Promote a candidate only after the existing full-week check
passes; do not infer monthly savings from these snapshots. Private raw reports
remain outside the repository.

### Nighttime measurements: October 28, 2026

Railway's four-minute samples from 20:00–23:00 UTC (21:00–00:00 Algeria;
22:00–01:00 Zimbabwe) averaged 1.343 GB, ranging 1.316–1.404 GB, at 0.0246 CPU
cores. The earlier 06:00–14:00 UTC window averaged 1.784 GB and peaked at 3.016 GB.
These are decimal GB from Railway, not GiB. The deployment at 14:12 UTC changed
the release between these windows, so the 25% difference is descriptive, not a
controlled estimate of cron overhead. The last promo completed around 15:43 UTC;
the live nighttime status also reported zero active cron runs.

SSH snapshots around 23:35–23:53 UTC found roughly 1.09–1.10 GiB gateway RSS,
with a 286–304 MiB main heap in use and two helper processes totaling about
101 MiB RSS (some shared pages). The initial cgroup reading was 1.31 GiB,
including about 127 MiB file cache and 66 MiB kernel memory. Source inspection
subsequently increased file cache; exclude that disturbance from an application
memory comparison. The latest detailed worker sample was from 15:37 UTC, with
456 MiB in direct worker heaps and partial coverage. It describes daytime work
and cannot be combined with nighttime counters as a precise RSS partition.

### Installed runtime verification

The required compatibility job exercises the actual catalog owner and worker,
loads provider models and authentication, performs real model inference against
a local stub, waits for two retire/recreate cycles, checks source-capture cleanup,
and repeats authentication and inference after each recreation. It also tests
an authentication failure and verifies that opt-out retains the worker. Fake
credentials and a network-isolated container keep this separate from production.
A generic echo worker or a cached `models.list` response alone is insufficient.

To reproduce the installed-runtime checks locally, build the image then run:

```sh
docker build -f deploy/railway/Dockerfile -t genaebot:compatibility .
docker run --rm --network none --entrypoint /bin/bash \
  -v "$PWD:/repo:ro" -w /repo \
  -e GENAIE_REQUIRE_INTEGRATION=1 \
  -e GENAIE_OPENCLAW_ROOT=/usr/local/lib/node_modules/openclaw \
  genaebot:compatibility -lc 'node --test deploy/railway/*.integration.test.mjs'
```

The sender tests cover malformed/trailing/partial responses, wrong IDs, EOF,
oversized replies, bounded blocked writes, helper restart, initial connection
failure, later recovery and no replay after a lost acknowledgement. A rejected
connection affects that request; a later distinct request can use a recovered
SDK connection. Cleanup cannot replace the original delivery error.

The initial Node 26 read-only comparison took 1.245/1.175/1.167 seconds for three
separate CLI channel-status requests versus 0.475/0.007/0.008 seconds using one
SDK client. These numbers measure client startup and status requests, not WhatsApp
send latency or monthly savings. The runtime-only idle memory samples did not
establish a Node 26 memory improvement; retain the full-week acceptance check.

An earlier manual trial confirmed Node 26.12.1, the transient `cli` default, both
WhatsApp accounts connected, and all 12 campaigns and both feeds enabled. The
catalog pool went from one idle worker to zero; model listing still returned all
793 entries afterward. Container memory went from 1537 to 1406 MiB across that
idle interval. These short samples also include normal GC/cache variation and
do not establish monthly savings or catalog reconstruction correctness. Subsequent
`main` deployments restored Node 24 and the stock worker policy. The corrected
release returns to pinned Node 26 with retirement disabled; use its deployment
artifact to identify the start of the baseline. No extra promotional test
messages were sent.

## Changing a Railway variable

Every toggle below follows one pattern, because of three facts about the Railway
CLI this repo uses (5.71):

- **`railway variable set` deploys by itself.** Following it with `railway
  redeploy`, as these instructions used to, asks for a second deployment of the
  same change. Pass `--skip-deploys`, then run exactly one `railway redeploy --yes`.
  That also lets you choose when the gateway restarts -- inside a quiet window --
  rather than at the moment the value is typed.
- **`railway variables --unset` does not exist.** It fails with `unexpected
  argument '--unset'`. Switch a flag off by setting its off value (each block
  names it); remove a credential with `railway variable delete`.
- **`railway variable delete` has no `--skip-deploys`.** Check `railway deployment
  list` before redeploying after a delete, so you don't request a second
  restart on top of the one it may already have started.

`--yes` is required for `redeploy` outside a terminal, and it redeploys the image
already running rather than rebuilding.

## Turning replies off

```sh
railway variable set REPLIES_DISABLED=1 --skip-deploys && railway redeploy --yes   # replies off
railway variable set REPLIES_DISABLED=0 --skip-deploys && railway redeploy --yes   # replies back on
```

Only `1`, `true`, `yes` and `on` count as set (`sync-reply-gates.py` `truthy`), so
`0` is "replies on".

Both states are enforced on every boot, so this is the supported way to stop the
bot replying. Do not hand-edit `openclaw.json` on the volume: the next deploy
restores the tracked values, and the edit leaves no trace in git (that is how the
2026-10-18 reply outage went unnoticed). To diff the live config against the
template without changing anything:

```sh
railway ssh -- python3 /usr/local/bin/sync-reply-gates.py \
  /opt/live-source/config/openclaw.template.json \
  /home/joseph/.openclaw/openclaw.json --dry-run
```

Note that the `openclaw` CLI invoked through `railway ssh` needs
`env -u OPENCLAW_HOME`, or it looks for the config at
`.openclaw/.openclaw/openclaw.json` and fails; see "Operational Changes" in the
repository README.

Do **not** trigger a manual ad send to test — each campaign delivers on its own
cron (confirm the live schedules with `./deploy/gateway-campaigns.sh`).

## Operator console API

Off unless explicitly enabled. What it serves and what it refuses is in the
repository README: [Operator Console API](../../README.md#operator-console-api).

```sh
railway variable set GENAIE_CONSOLE_API=1 \
  CONSOLE_API_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
  --skip-deploys && railway redeploy --yes                          # console api on
railway variable set GENAIE_CONSOLE_API=0 --skip-deploys && railway redeploy --yes   # off
```

The entrypoint starts the API only when the value is exactly `1`.

`CONSOLE_API_TOKEN` is in the entrypoint's `SECRET_KEYS`, so it lands in the
volume `.env` at 0600 owner joseph and is never baked into the image. The server
refuses to start without one of at least 32 characters, so it cannot come up
unauthenticated. Neither variable is release-managed in `deploy/railway-release.py`,
so a deploy neither sets nor clears them; they behave like `REPLIES_DISABLED`.

The schedule route accepts an `operationId` alongside the usual
`changes`/`date`/`timezone`/`actor` body; that is an independent schedule entry
request, documented in the repository README:
[Independent schedule entries](../../README.md#independent-schedule-entries).
Nothing turns it on -- `writes.scheduleEditing.entries` follows
`workspace/bin/run-schedule-entry` shipping in the image, which
`deploy/stage-workspace.rsync` already stages with the rest of `bin/`. A deploy
that reaches a console whose Day timeline still asks for the companion bot
update is serving an image without that file.

It listens on `CONSOLE_API_PORT` (default 18790), never the gateway's 18789. The
entrypoint reassigns `PORT` to the gateway's port before any child starts, so a
process that read `$PORT` here would collide with the gateway; this is why the
console API names its own variable instead.

Confirm it is up from inside the container, which needs no public domain. The image
has no `curl`, so the probes use the container's Python:

```sh
railway ssh -- python3 -c 'import urllib.request as u; print(u.urlopen("http://127.0.0.1:18790/internal/console/health").read().decode())'
```

Reaching it from outside needs a Railway domain whose target port is
`CONSOLE_API_PORT`. That exposes only this API; 18789 stays private.

### Campaign click tracking

Ship the console API with `GENAIE_CAMPAIGN_CLICK_BASE_URL` unset. Verify that
`GET /internal/console/live/campaign-clicks?slug=appliance-repairs` requires the
operator bearer token and returns an empty report for a campaign with no tracked
links. Omit `slug` for the all-time total and today's count across campaigns.
The daily count uses Africa/Harare and is marked partial when dated counting
starts. Rollout test links are excluded from both Home counts.
A registered `/go/<id>` serves a temporary, non-cacheable redirect
without a token. Check both a bot and a third-party destination from a test
WhatsApp chat on Android, iOS and WhatsApp Web. Check the prefilled message and
that previews alone add zero before clicking. The companion console can ship
once the report route is live.

After those checks, set `GENAIE_CAMPAIGN_CLICK_BASE_URL` to the public HTTPS
origin for the console API, currently
`https://gateway-production-feba.up.railway.app` in production. New posts
wrap generated CTAs and pasted `wa.me` phone and business short links. To pause
new tracked links, unset that variable and keep the API and its domain serving
existing links. Use a build that supports all published destinations when
rolling back after the first pasted links have been sent. The
redirect targets and counters live in `runtime/campaign-clicks.sqlite` on the
mounted state volume. Preserve that database during a redeploy or restore.

Campaigns default to `trackClicks: true`. Set `trackClicks: false` on a campaign
to keep its WhatsApp links direct without issuing redirect tokens. To use only a
literal link, also replace `{ref_link}` in its captions and clear `tracking` to
`{}`; otherwise the reference-link renderer can append a second link. Save these
fields together through the audited `config/campaigns/<slug>` API after deploying
the sender support. Existing links and historical counts remain available.

### Whether a bot may be restarted now

`GET /internal/console/release-window` answers `{quiet, at, nextQuietAt, leadMinutes,
busy}` from the bot's own campaign list, with the same arithmetic the release gate
uses (`deploy/release_window.py`, shared with `promo-deploy-window.py`). The console
asks it before rolling a new image out to a workspace's bot. It needs the workspace
token (`CONSOLE_API_TOKEN`), not the gate token, and takes no query. A list it cannot
read is a 503 and never a quiet answer; a bot with no campaigns yet is quiet.

### The release gates' read-scoped token

The two release gates need one read -- the campaign list -- and must not be able
to change anything, while `CONSOLE_API_TOKEN` authorizes every route including
the writes and the account controls. So CI holds a second token instead:

```sh
railway variable set CONSOLE_API_GATE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
  --skip-deploys && railway redeploy --yes                     # gate reads on
railway variable delete CONSOLE_API_GATE_TOKEN                  # gate reads off
```

Add the same value as the GitHub repository secret `CONSOLE_API_GATE_TOKEN`;
both deploy steps in `.github/workflows/deploy-main.yml` read it from there, and
each refuses to run without it rather than falling back to a path that cannot
work.

The API accepts it on `GET`/`HEAD /internal/console/campaigns` and refuses it
everywhere else: the other read routes, the `live/` views, every write and the
`accounts` routes, which matter most because a link session carries pairing QR
data. `GATE_ROUTES` in `console-api.py` is that list. It must be at least 32
characters and must differ from `CONSOLE_API_TOKEN`; the server refuses to start
otherwise, so a copy-paste cannot quietly hand the read-scoped holder every
write route. Rotate by setting a new value in both places, in either order --
the old token stops working when the gateway restarts.

Unlike `CONSOLE_API_TOKEN` it is not in the entrypoint's `SECRET_KEYS`: like the
write key it is handed to the console API child alone, so the gateway and the
campaign runs it spawns never see it.

### Enabling operator-config writes

Off unless a write key is installed, and separate from enabling the API at all.
What the write route does and refuses is in the repository README:
[Changing operator config from the console](../../README.md#changing-operator-config-from-the-console).

```sh
base64 -w0 write-key.json | railway variable set GCP_SERVICE_ACCOUNT_WRITE_B64 --stdin \
  --skip-deploys && railway redeploy --yes                             # writes on
railway variable delete GCP_SERVICE_ACCOUNT_WRITE_B64                  # writes off
```

`--stdin` keeps the key out of `railway`'s argv, where any local user could read it
from `ps` -- the same reason `gcp_token.mjs` takes its key on stdin.

Writes off removes the credential rather than blanking it. `delete` takes no
`--skip-deploys`, so check `railway deployment list` and redeploy only if it did
not already start one.

The key needs **Cloud Datastore User**, and it must be its own key: do not reuse
the seed key from your laptop, and do not widen the runtime key
(`GCP_SERVICE_ACCOUNT_B64`), which stays Cloud Datastore Viewer so no campaign
run can rewrite the config it is about to act on. Base64 for the same reason as
the runtime key: the entrypoint's sanitiser would mangle the key's newlines.

Unlike every other secret here, this one is **not** in `SECRET_KEYS`. That list
is exported into the shell that execs the gateway, so everything on it reaches
every cron run. The entrypoint captures this one, `unset`s it, and passes it to
the console API child alone; the boot log says which mode it came up in:

```text
console api enabled on port 18790 (config writes on)
console api enabled on port 18790 (read-only: no write key)
```

It is not release-managed, so a deploy neither sets nor clears it. Confirm the
state from inside the container with a read -- no write is needed to find out
whether writes would be accepted, because the overview reports it:

```sh
railway ssh -- python3 -c '
import json, os, urllib.request as u
r = u.Request("http://127.0.0.1:18790/internal/console/overview",
    headers={"Authorization": "Bearer " + os.environ["CONSOLE_API_TOKEN"]})
print(json.dumps(json.load(u.urlopen(r))["writes"], indent=1))'
```

`"enabled": true` means the console API holds the key. `"affectsProduction"` is
now always true: Firestore is the only thing a campaign run acts on, so a saved
change always reaches the campaigns. `fields` and `delete` are exactly what the
writer accepts; the console gates its controls on them.

A `dryRun` change is validated and reported without being written, which is the
safe way to check a key works.

The launch is backgrounded and never waited on, it owns no healthcheck, and the
server wraps its own entry point, so a fault can only kill the console API. Two
limits keep it from crowding the gateway it shares a container with, where the
hazard is not a crash but unbounded subprocess fan-out: at most two
`console-read` processes at a time, answering 503 beyond that, and successful
campaign/membership responses cached for 30 seconds. Account routes bypass that
cache and use one persistent, serialized gateway SDK bridge; overlapping account
requests return 409. The image must include `console_accounts.py` and stage the
new `workspace/lib/console_accounts.mjs`. Deploy the backend before enabling the
console controls. The gateway token stays inside the container; the local console
uses only `BOT_API_BASE_URL` and the matching `BOT_API_TOKEN`.

The persistent account bridge also owns pairing progress. One bounded worker per
attempt checks the native login and activates the line independently of browser
polling; its gateway work is serialized with account actions. Session reads return
the latest result without driving another gateway request. QR codes retain their
native three-minute lifetime. Once WhatsApp accepts pairing, activation has a
separate five-minute deadline, set once. Worker failures back off from two-second
checks to four, eight, and at most fifteen seconds; successful reads reset the
delay. Terminal states and shutdown cancel the timers. Browser closure does not
stop the worker; restarting the API still uses existing saved-login recovery.

Deploy the companion console update to pause routine account/membership polling
during pairing and retain the creator's session reservation for the maximum
eight-minute attempt. The public session states and response shape are unchanged;
`waiting` with no QR means activation, and `expiresAt` is then its deadline.

Firestore configuration inside those responses has a separate three-minute,
process-shared display cache at `$GENAIE_FIRESTORE_DIR/console-config.json`
(default `$OPENCLAW_STATE_DIR/runtime/firestore`). Private cache and lock files
live on the volume; credential/project hashes and invalidation generations prevent
reuse across contexts. Campaign, selected-group and settings reads have isolated
cache/snapshot files under `scopes/`, while all scopes watch the same mutation
marker. Background failures have a five-minute minimum cooldown, respect longer
upstream retry delays, and use
the validated snapshot with its original timestamp and 48-hour age limit. Metrics
and discovery remain on their existing schedules. Unchanged scheduler passes do
not clear response caches or rewrite campaign status.

The console can request `campaign/<slug>`, `campaign-groups/<slug>`, `group/<jid>`
or `groups-by-id/<comma-separated-jids>` instead of loading every group. Campaign
targeting uses the existing single-field array index on `groups.promos`; no new
composite index or data migration is needed. `settings` omits group and campaign
collections, `capabilities` needs no Firestore read, and `navigation` caches two
small count queries. `campaign-state/<slug>` and `captions/<slug>` read one campaign
document for save preflight. Campaign asset queries also filter by slug.

`POST /internal/console/config/<collection>/<id>` bounds a request body to 2048
bytes, or 64 KiB for `campaigns`. Only campaigns carry a large field -- captions,
which `operator_config.validate_captions` allows up to 60 KiB -- so the wider
envelope is theirs alone; for every other collection it is the only size limit
in the path. The refusal is `400 {"error":"Invalid config change."}`, sent before
console-write sees the request.

`POST /internal/console/config/batch/groups` accepts up to 100 selected group
changes with optional expected field values. The native transaction reads shared
validation rules once and commits changed groups with their audit entries
together; no-ops and dry runs write nothing. An uncertain commit is reported as
unknown and must be re-read before retrying.

`GET /internal/console/groups?fresh=1` (also supported by the scoped config routes,
overview, campaigns and preview, alongside `date`) forwards `--fresh-config`, bypasses both display
caches and refuses unavailable live config. Deploy this backend before the console
uses fresh reads for save validation. A Firestore 429 carries optional curated
`code: config_rate_limited`, `upstreamStatus: 429`, `quota` and
`retryAfterSeconds`; write refusals remain HTTP 503. Attempted writes invalidate
both caches even when an acknowledgement is lost. Fresh reads never fall back to
cached config to authorize a save, and the console never automatically resubmits
a config write.

Validate with `python3 workspace/lib/test_console_config.py`, the operator config,
writer, read bridge, scoped-read and API suites, then
`./deploy/ci-check.sh --base-sha <base-commit> --head-sha HEAD` to include the
deployment documentation contract. After backend and
console rollout, verify an intended tier edit appears immediately and compare
Firestore read usage across several page refreshes: the config cache's `checkedAt`
should advance at most once per three minutes per scope without writes or fresh reads. If
quota is already exhausted, verify after recovery; this change does not raise
quota or enable billing.

Pause and Unlink persist disabled state on the volume. Startup preserves this
state for default as well as ads. `REPLIES_DISABLED=1` still overrides Start;
after removing it, use Start explicitly. Existing reply policies remain intact.

The campaign routes need nothing from `deploy/`: every campaign is a Firestore
document, so the cron manifest and the mirror of the picture index that used to
be baked into the image are gone. The one file from `deploy/` the image still
carries is `deploy/r2_sigv4.py`, for signing R2 deletes during campaign
retirement.

## Automatic WhatsApp group inventory

The runtime image includes the group-discovery helper loaded by the existing
WhatsApp loader. It is enabled by default, uses each connected account's own
socket after connect and hourly, and needs no cron installation or Firestore
write credentials. Its timers stop with the gateway during overnight standby.

Inventory files live at `/home/joseph/.openclaw/runtime/whatsapp-groups/<accountId>.json`
on the volume, outside the image's workspace overlay. Keep these during runtime
cleanup. They are private metadata (IDs, group names and observation times),
not source files. Do not commit them or use them as advertising configuration.

The console Groups endpoint reports unassigned discoveries and scan health.
Entries older than two hours are stale; an offline account or overnight standby
can cause that normally. Failed lookups retain the last good observations and
emit sanitized `[whatsapp-groups]` warnings; they never restart a channel or
change campaign targeting. Scans after the one at connect are spaced at least
10 minutes apart and back off 15, 30, then 60 minutes after failures. A warning
names `lookup_rate_limited` when WhatsApp answered `rate-overlimit` and says when
the next lookup is. More than a few `[whatsapp-groups] … lookup_*` lines a day
per account means something is asking too often again: see the README for the
`groups.update` rescan loop this replaced. Set `GENAIE_GROUP_DISCOVERY=0` to disable scans while
retaining the inventory. Build/runtime compatibility checks fetch the exact
WhatsApp 2026.9.9 package before exercising its contracts in the networkless
test container. See the repository README's *Automatic group discovery* section
for behavior and the separate manual probe.

### Group activity and member totals

The hourly inventory also retains each group's participant total (provider
`size`, otherwise participant-array length) and `memberCountObservedAt`. It
retains no participant identities. Missing metadata keeps the previous total
with its original timestamp, so the console can label stale observations.

`whatsapp-group-activity.mjs` independently listens on each existing socket
before reply admission. DMC counts original incoming text/media over a rolling
24 hours, excluding bot accounts, protocol events, reactions, edits and history
synchronization. Group/message IDs deduplicate copies across accounts and
reconnects. No message body or member list is stored.

Keep `runtime/whatsapp-activity.sqlite` on the durable volume. It contains
minimal event metadata (including hashed senders for bot exclusion), collector
coverage intervals and bot identity hashes. Events and coverage expire after
48 hours; bot identity hashes persist across reconnects. The collector uses a
30-second heartbeat with a 90-second freshness limit, and disconnects, process
stalls and write failures leave gaps. Counts remain partial until the entire
rolling window is covered, including after deployment and overnight standby.
An unclean disconnect can take up to 90 seconds to become visible in coverage.

`GENAIE_GROUP_ACTIVITY=0` disables new activity collection independently of
metadata discovery. `[whatsapp-activity]` warnings indicate unavailable or
partial telemetry; failures never interrupt channel handling. The Groups API
adds read-only `metrics` to configured and discovered rows: nullable
`dailyMessageCount`, `memberCount`, `memberCountObservedAt`, ISO `windowStart`
and `asOf`, and `coverage` (`complete`, `partial`, `unavailable`). Counts always
describe the live rolling window, even for a historical campaign `date`.

Release this bot support before the paired console UI. Existing consoles ignore
the added fields; the new console displays `—` with an older bot. No historical
backfill, advertising tier changes or cap changes are involved.

## Facebook group posting

Off unless the service has `GENAIE_FACEBOOK_GROUPS=1`; see
[workspace/docs/facebook-groups.md](../../workspace/docs/facebook-groups.md).
The image always contains what the feature needs, because one image serves
every bot:

- `playwright-core` 1.65.1, from `deploy/railway/facebook-browser/` (a
  committed lock), in `/usr/local/lib/genaie/playwright`.
- The headless Chromium build that version is tested with, plus its system
  libraries, in `/opt/ms-playwright`. This adds a few hundred MB to the image.

Chromium runs only while a Facebook line is checked, refreshed or posting, one
short-lived browser per operation. A bot with the flag off never starts it.

The route is `POST /internal/console/facebook` (console token, at most 544 KB).
A session push writes the line's Firestore document, so it needs the write key
and is serialized with config writes. Checks and refreshes run on their own
bridge with a six-minute limit, so they never hold up a config write.

Sessions, inventories and per-line ledgers are under
`/home/joseph/.openclaw/runtime/facebook/<line>/` (mode 700). Keep that
directory during runtime cleanup: deleting it signs every Facebook line out.

`facebook-groups.integration.test.mjs` runs the driver and the real browser
against a local fake Facebook, inside the image job; it has no network access.

## Telegram group posting

Off unless the service has `GENAIE_TELEGRAM_GROUPS=1`, and it needs
`TELEGRAM_API_ID` and `TELEGRAM_API_HASH` from my.telegram.org. See
[workspace/docs/telegram-groups.md](../../workspace/docs/telegram-groups.md).
The image always contains `@mtcute/node` 0.32.9 from
`deploy/railway/telegram-client/` (a committed lock), in
`/usr/local/lib/genaie/telegram`. It is installed with `--ignore-scripts`
because the driver keeps its session in memory and never loads better-sqlite3,
so no native build happens.

The route is `POST /internal/console/telegram` (console token, at most 16 KB).
Only `finish`, which completes a sign-in, writes Firestore: it needs the write
key, is serialized with config writes and never talks to Telegram. The API runs
it itself after a `code`, `password` or `qr_poll` that answers `authorized`. Requests that
talk to Telegram run one at a time on their own bridge with a four-minute limit,
and `lines` / `groups` reads on a third, so a slow refresh never holds up the
console's pages. `resend` (a code that never arrived, sent again by SMS or a
call) runs with the other Telegram requests.

Each `login` and `resend` leaves one line in the service log, the only record
of where Telegram said it sent a code:
`[console-api] telegram/login tg-shop: code sent via 'app', next 'sms', resend after 60 s`
(or the status and refusal). It never includes the phone number or the code.
`via 'app'` records Telegram's report, not confirmation of receipt. Use the default
QR sign-in when a code does not arrive; resends need an offered next route.

QR polls check the saved key for an existing authorization before exchanging
another login token. A token expiring during DC migration preserves the current
DC/key and the original 15-minute deadline. The log outcome `qr_recovering`
means the expired QR image is hidden while the next poll renews or completes
the sign-in; no token or session is included in this log.

Sessions, inventories and per-line ledgers are under
`/home/joseph/.openclaw/runtime/telegram/<line>/` (mode 700). Keep that
directory during runtime cleanup: deleting it signs every Telegram line out.

`telegram-groups.integration.test.mjs` checks, inside the image job, that the
pinned library still has everything the driver calls; it has no network access.

## Human takeover of a customer chat

The operator runs the business from the same WhatsApp account as the bot, so a
reply typed by hand in a customer DM is outbound traffic. No gateway plugin can
see it, which is why the AI used to answer over the top of a conversation a
person was already having.

The pinned adapter does see it. `whatsapp-human-takeover.mjs` is injected by the
same loader as the group helpers, at the one place in inbound access control
that rejects a `fromMe` DM. By the time that branch runs, the adapter has
already dropped the echo of every message the bot itself sent (its
`recentOutboundMessages` cache, filled by `sendTrackedMessage`, with a 20 minute
TTL) and every receipt, reaction and deletion (`hasInboundUserContent`), so what
is left is a person typing. The peer is written to
`runtime/public-service-gate/takeovers.json` and nothing else happens there: the
helper never replies, never touches the socket, and a storage failure warns once
under `[whatsapp-takeover]` and leaves the bot talking.

Two rules keep a false positive from silencing a real customer. A message older
than the current connection is ignored, because a reconnect replays recent
traffic with a dedupe cache that may no longer vouch for it; the cost is a reply
typed while the gateway was offline, which is missed. And the operator's own
numbers are exempt on the plugin side, because an entry against the command line
would swallow `resume` itself.

`public-service-gate` reads that store (`lib/takeover.js`) and acts on it above
every other hook: the customer's later messages are claimed before the agent
runs, and a reply already on its way out is cancelled with
`cancelReason: human_takeover`, including one reply pacing is still holding. A
half-finished CV order is left untouched rather than cleared, so `resume` can
hand the interview back inside its 30 minute state window. The operator gets one
line per chat in the self-chat; `resume +<number>` releases a takeover and a
handoff together, and releases every spelling WhatsApp used for that chat.

Each file has a single writer, so no update can be lost if channels ever move
out of the gateway process: the adapter owns `takeovers.json`, the plugin owns
`handoffs.json`, and a `resume` is a stamped clear compared against the takeover
time rather than a delete. `GENAIE_HUMAN_TAKEOVER=0` switches off detection and
enforcement together, and leaves recorded chats recorded. An adapter upgrade
that moves any of the asserted anchors makes the patch throw, which is caught
and logged as `[whatsapp-takeover] detection unavailable`: the feature turns
itself off rather than breaking WhatsApp. The compatibility job asserts those
anchors and the echo/content ordering against the real 2026.9.9 package.

## Operator-requested group actions

The same loader that injects the group inventory also injects
`whatsapp-group-actions.mjs`, which holds each connected account's socket so the
console can ask for two things a config delete cannot do for itself: leave a
WhatsApp group, and forget the per-campaign send history for one. Both are
reached at `POST /internal/console/groups/<jid>/actions`, run through
`workspace/bin/console-group-action`, and need **no Firestore write
credentials** -- unlike the config route, which is gated on
`GCP_SERVICE_ACCOUNT_WRITE_B64`.

A leave is queued as a file under
`/home/joseph/.openclaw/runtime/whatsapp-group-actions/<accountId>/`, in
`requests/` and answered in `results/`, both named by the request's UUID -- a
group JID never becomes a path. Keep this directory during runtime cleanup while
the gateway is running; abandoned results are swept after ten minutes. A request
the monitor has not answered within the bridge's 25-second wait is reported as
unconfirmed and left queued, so a reconnecting account still performs it.

A successful leave prunes the group from that account's inventory file, because
the inventory is merge-only and would otherwise keep listing a membership that
no longer exists. The prune is timestamped in memory and a scan drops any group
whose lookup began before it, so a lookup still in flight at the moment of the
leave cannot write the departed group back -- nothing would ever remove it
again.

Clearing a group's records touches `runtime/cron-state/<name>/state.json` under
a `state.json.lock` file beside it, which `promo_broadcast` also takes when it
saves. Keep those lock files during runtime cleanup, or just let them be
recreated; they hold no state. Failures are reported in fixed words (`leave_failed`,
`leave_timeout`, `not_authorized`); provider errors are never forwarded.

`GENAIE_GROUP_ACTIONS=0` switches the surface off at both ends: the route answers
503 and the monitor's helper stays inactive. The injection is version-pinned like
the others and degrades to a `[whatsapp-group-actions]` warning rather than
blocking connect if the adapter's anchors move. `CONSOLE_GROUP_ACTION_BIN`
overrides the bridge path, as `CONSOLE_WRITE_BIN` does for writes.

### Removing an Unassigned group

The write token authorizes
`POST /internal/console/groups/<urlencoded jid>/remove-discovery` with an
`observedThrough` timestamp from the discovery row. The bot advertises
`actions.removeDiscovery` when group actions are available. The route
dismisses observations up to that timestamp across accounts. A later scan
can bring the group back. Keep
`$OPENCLAW_STATE_DIR/runtime/whatsapp-group-removals/cutoffs.sqlite3`
on the persistent volume so removals survive restarts.

## The operator data in Firestore and R2

Production has read its operator config from Firestore since 2026-11-08 and its
ad pictures from Cloudflare R2, and as of 2026-11-11 there is nothing else to
read: the committed roster, the generated target files, the cron manifest, the
baked images and the mirror of the picture index have all been deleted. What
each piece is and how a failure is handled is in the repository README:
[Where the operator config lives](../../README.md#where-the-operator-config-lives)
and [The ad images in Cloudflare R2](../../README.md#the-ad-images-in-cloudflare-r2).

`GENAIE_CONFIG_SOURCE` and `GENAIE_AD_ASSETS_SOURCE` were the cutover switches
and now select nothing. Leaving them set to `firestore` / `r2` is harmless;
setting either back to a retired value does **not** roll anything back, and the
resolver says so in its notes rather than failing the read. There is no
file-based rollback any more, which is the point of
`deploy/backup-operator-data.py` (see *Backups of the operator data* in the
repository README).

Two variables are still required:

```sh
base64 -w0 runtime-key.json | railway variable set GCP_SERVICE_ACCOUNT_B64 --stdin --skip-deploys
railway variable set \
  GENAIE_AD_ASSETS_BASE_URL=https://pub-63be390258b5461e931301ca810b7a86.r2.dev \
  --skip-deploys && railway redeploy --yes
```

`GCP_SERVICE_ACCOUNT_B64` is the read-only runtime key (Cloud Datastore
Viewer), base64-encoded so the entrypoint's sanitiser cannot mangle the key's
newlines. It is in the entrypoint's `SECRET_KEYS`, so it lands in the volume
`.env` at 0600 owner joseph and is never baked into the image; the cron runs
inherit it from the gateway's environment. Writes use the console API's own
`GCP_SERVICE_ACCOUNT_WRITE_B64` (Cloud Datastore User), kept to that one
process. Neither is release-managed in `deploy/railway-release.py`, so a deploy
neither sets nor clears them.

Without a readable key a campaign run falls back to the 48-hour snapshot in
`runtime/firestore/` and then, past that, sends nothing and exits non-zero so
the cron's failure alert fires. Check which it used on the next run:
`[operator-source]` and `[operator-config]` lines on the run's stderr, and
`./workspace/bin/console-read overview` reporting `configSource.source` as
`firestore` rather than `snapshot`.

The bucket is `r2.dev`-public and read anonymously, so the base URL is not a
secret; it is a variable rather than a constant so a custom domain can replace it
without a code change. Confirm it answers before the first flip -- a missing
object must come back `404`, not a redirect or a sign-in page:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' \
  https://pub-63be390258b5461e931301ca810b7a86.r2.dev/workspaces/does-not-exist.png
```

`GENAIE_AD_ASSETS_BASE_URL` is not in the entrypoint's `SECRET_KEYS`, and does
not need to be: Railway service variables are already in the gateway's
environment and the cron runs inherit it. `SECRET_KEYS` exists for values
openclaw's own config interpolates. It is not release-managed in
`deploy/railway-release.py`, so a deploy neither sets nor clears it.

The index read uses the same read-only `GCP_SERVICE_ACCOUNT_B64` runtime key.
The `assets` collection is deliberately **not** in
`operator_config.COLLECTIONS`, so a malformed asset document cannot raise
`ConfigInvalid` across every campaign; `deploy/backup-operator-data.py` adds it
back explicitly, because a backup that skipped the picture index would not be
one.

**Before the first flip, probe the media root.** openclaw reads outbound local
media only from an allowlist. In `openclaw@2026.9.9` -- the version this image
pins, checked against that release's own `buildMediaLocalRoots` -- the list is the
temp dir, `<config>/media`, `<state>/media`, the delivery queue's media dir,
`<state>/canvas`, `<state>/workspace` and `<state>/sandboxes`. So `<state>/media`
is allowed and `<state>/runtime` is not, which is why the cache sits where it
does. That is a static read, though, and it cannot see a `tools.fs` setting on the
live config, so confirm it with one real send. Put any JPEG at the cache location
and send it to the bot's own number:

```sh
railway ssh -- runuser -u joseph -- mkdir -p /home/joseph/.openclaw/media/ad-assets
# upload or copy a probe.jpg there, then:
railway ssh -- runuser -u joseph -- openclaw message send --channel whatsapp \
  --target '<the bot's own JID>' --media /home/joseph/.openclaw/media/ad-assets/probe.jpg --json
```

A `messageId` in the reply is the gate. If it is refused as a local media read
outside the allowed roots, nothing downstream will work and the cache location
has to change before `r2` is flipped on.

**Before the first flip of a new bucket or cache location, probe the media root.**
openclaw reads outbound local media only from an allowlist. In
`openclaw@2026.9.9` -- the version this image pins, checked against that
release's own `buildMediaLocalRoots` -- the list is the temp dir,
`<config>/media`, `<state>/media`, the delivery queue's media dir,
`<state>/canvas`, `<state>/workspace` and `<state>/sandboxes`. So
`<state>/media` is allowed and `<state>/runtime` is not, which is why the cache
sits where it does.

Putting a new picture live needs no deploy and no Railway variable. From a
checkout, with the upload credentials in `~/.config/genaie/r2-upload.env` at
mode 600 (`R2_ACCOUNT_ID`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`,
`R2_SECRET_ACCESS_KEY` from an R2 API token scoped to the one bucket with
Object Read & Write, plus `GCP_SERVICE_ACCOUNT_FILE` pointing at a Firestore
key with Cloud Datastore User -- never in the checkout, since `deploy/**` is
un-ignored):

```sh
deploy/upload-ad-image.py cv ~/new-cv-ad.png --replace cv-ad.png          # dry run
deploy/upload-ad-image.py cv ~/new-cv-ad.png --replace cv-ad.png --write
deploy/upload-ad-image.py --verify                                        # index vs bucket
```

None of those credentials ever becomes a Railway variable: only the operator's
machine signs anything, and the gateway only ever makes unauthenticated GETs.

### A bot pinned to one workspace

The Genaie console is per user. Each user's data is a **workspace**, and each
workspace has its own bot deployment. One variable pins a deployment to its
workspace:

| Variable | Unset | Set |
|---|---|---|
| `GENAIE_WORKSPACE_ID` | Root collections (`groups/…`), and no new pictures | Every document under `workspaces/<id>/…`, every new picture under `workspaces/<id>/campaigns/` in R2 |

`GENAIE_ASSET_KEY_PREFIX` is no longer read; delete it from any service that
still has it. The workspace id is in the entrypoint's `SECRET_KEYS`. That isn't
because it is secret. It is so it is sanitised and exported the same way for the
console API and every cron run: a send must never read one workspace while the console edits
another. A malformed `GENAIE_WORKSPACE_ID` fails closed. It is refused, and the
root is never read in its place.

The fallback snapshots, the scoped display caches and the live index all record
which tree they were read from. A snapshot from the other tree is never used.
So when a bot moves to its workspace, the first run has no snapshot until its
first successful read, and the live index bootstraps once. Firebase Console
edits for a workspace go under `workspaces/<id>/`.

**Moving an existing install into its workspace.** Run from a checkout, with a
Cloud Datastore User key:

```sh
deploy/backup-operator-data.py --key ~/.config/genaie/seed-key.json --no-r2
deploy/copy-workspace-data.py --key ~/.config/genaie/seed-key.json --from root --to workspace:<id>           # dry run
deploy/copy-workspace-data.py --key ~/.config/genaie/seed-key.json --from root --to workspace:<id> --write
deploy/copy-workspace-data.py --key ~/.config/genaie/seed-key.json --from root --to workspace:<id> --verify  # must say identical
```

Then, in a window after the day's last run has **ended**:

1. Freeze console edits.
2. Run `--write` and `--verify` once more.
3. Set the variable.
4. Redeploy.

```sh
railway variable set GENAIE_WORKSPACE_ID=<id> --skip-deploys && railway redeploy --yes
```

The copied index still names the old `ads/` keys, which the bot still reads.
Then move the pictures into the workspace's own prefix:

```sh
GENAIE_WORKSPACE_ID=<id> deploy/move-pictures-to-workspace-layout.py --key ~/.config/genaie/seed-key.json           # the plan
GENAIE_WORKSPACE_ID=<id> deploy/move-pictures-to-workspace-layout.py --key ~/.config/genaie/seed-key.json --write
GENAIE_WORKSPACE_ID=<id> deploy/move-pictures-to-workspace-layout.py --key ~/.config/genaie/seed-key.json --verify  # must say clean
# after the 48-hour snapshot has rolled over, and a promo run has sent:
GENAIE_WORKSPACE_ID=<id> deploy/move-pictures-to-workspace-layout.py --key ~/.config/genaie/seed-key.json --delete-old        # lists
GENAIE_WORKSPACE_ID=<id> deploy/move-pictures-to-workspace-layout.py --key ~/.config/genaie/seed-key.json --delete-old --yes
```

To roll back, delete the variable and redeploy. If edits were made after the
cutover, first copy them back with `--from workspace:<id> --to root --write`.
Once the workspace has run cleanly for a week, `--delete-source --confirm <id>`
removes the root copy. It refuses while any root document has no copy in the
workspace.

**A new user's bot.** The steps:

1. Create its own Railway service and volume, with
   `GENAIE_WORKSPACE_ID=<id>` and `GENAIE_COLD_START=1` set from the start. The
   volume is empty and cannot be seeded before first boot, so the cold-start
   flag is what lets the bot write its initial `openclaw.json` from the baked
   template (see *Volume seeding & recovery*). The Genaie console's provisioner
   sets both for a bot it creates itself.
2. Seed its settings and lines:
   `deploy/init-workspace.py --workspace <id> --line default=+<number> --write`.
   This copies `settings/defaults` from `--settings-from` (`root` by default;
   once the root is retired, the first workspace's `workspace:<id>`).

## Retired daily job feeds: 2026-10-28

Vacancy Lamp and Hustlers Marketplace job posting and the shared scraping/cache
pipeline are removed. The ten promo campaigns and both WhatsApp accounts
remain required by release verification. Historical rollout notes above describe
the earlier feed-enabled deployments.

Before the removal deploy, save the feed definitions outside Git, verify neither
feed is running, and run `deploy/retire-job-scout-crons.sh --dry-run`, then run it
without the flag. This retires current and legacy feed names via the gateway CLI;
source deployment alone does not remove volume-backed cron registrations.
Deploy through the checked release workflow after the live cron preflight.
The boot overlay uses `rsync --delete` to remove the retired source and wrapper.
Verify the feed names are absent, both accounts connect and all ten campaigns
remain enabled. Do not send test adverts. Archive only
`runtime/job-scout/group-feed/` under a dated `retired/job-feeds/` directory on the
volume; retain cron receipts and all other runtime state. Restore the archived
cache, previous source image and saved cron definitions only if undoing retirement.
Memory savings require subsequent measurements and are not a release criterion.

## Approved overnight standby

The operator explicitly approved daily standby from **17:00 to 05:45
Africa/Algiers**, with WhatsApp replies and CV requests unavailable during that
window. `GENAIE_OVERNIGHT_STANDBY=1` enables the container-local Python supervisor;
`0` (image default) executes the original gateway command directly. The
`standby-trial` release profile enables only this flag and preserves other
runtime settings. `preserve` carries it forward; baseline disables it and exact
image rollback restores its prior value. This is a time schedule, never a
spending-triggered stop or a hard compute budget cutoff.

Every container starts the gateway once, even overnight, and requires a fresh
successful release-readiness acknowledgment before it can enter standby. The
entrypoint creates a private temporary directory, separate from persistent
state, shared by the supervisor and request tracker. The service gate records
only request counts, process ID and activity time; it records no customer data.
The supervisor checks gateway lanes, enabled cron running/next-run markers,
native running receipts, pending native/legacy deliveries, and the service-gate
request counter. Missing or unrecognized state keeps it awake. Any enabled promo
or feed due before the next wake also defers standby. Existing enabled cron
definitions are never changed; overnight maintenance follows upstream missed-run
behavior after startup.

After a quiet minute and successful checks, a drain marker holds new requests
with an availability reply. A second idle check at least a minute later permits
SIGTERM. Active work or a failed check removes that marker and defers shutdown;
there is no timeout that force-kills work to save money. The gateway's own
shutdown releases native state ownership. A tiny HTTP responder then serves
`/health`, `/healthz`, `/ready` and `/readyz` with HTTP 200 and explicit
`gatewayAvailable:false`; other routes return 503. It closes before the morning
gateway binds the same port. Wake uses the container's clock and Algeria timezone,
independently of a desktop automation. Unexpected child exits are failures so
Railway's existing restart policy applies.

The initial estimate was about $5.5 less compute for the remaining billing cycle,
based on prior overnight measurements. Supervisor overhead, pending-work delays,
future storage/network fees and actual daytime use affect the result. Validate
billed resource changes after a full overnight window; this does not guarantee a
$15 invoice. Keep the existing warning-only alert and do not add a hard cutoff.
Before activation, verify the connected main WhatsApp account and use the live
campaign preflight above. The operator subsequently approved deployments with
the advertising line offline: report it as degraded rather than blocking the
release or disabling its account or campaigns. This does not bypass the standby
activity guard; pending deliveries can still defer overnight shutdown.

### Intentionally paused campaigns

The `cv` campaign is paused: `enabled: false` on `campaigns/cv`, which leaves
its `cv-promo` cron job disabled on the gateway. Releases require only the
campaigns that are enabled. Customer CV requests remain available during normal
gateway hours. Correct the CV artwork contact before switching it back on, which
is a console edit -- the reconciler enables the job. A deployment never
registers or re-enables a cron job.


### Console-created campaigns

The console API accepts authenticated `POST /internal/console/campaigns/create`
requests when its existing write key is installed, with
`GENAIE_AD_ASSETS_BASE_URL` configured. Campaigns, group assignments, image
index, audit and idempotency receipt save in one Firestore transaction. Every
campaign is data-defined now, so a campaign created here and one converted from
a repository script differ only in the job name they run under.

The console signs direct, immutable R2 picture uploads using its own bucket-scoped
write token. The gateway needs no R2 write credentials. `console-campaign-create`
checks uploaded bytes before saving; `run-console-campaign` uses the shared
broadcast engine and the runtime read key. Caption overrides are also supported.

Desired schedules reconcile from a durable campaign-ID queue fed by the shared
Firestore stream. The scheduler pins that stream, preserving resume tokens and
queued work across restarts. Every five minutes it checks local gateway drift;
startup and hourly safety passes read authoritative collections once. Live documents
are reused within a pass; unchanged confirmations open no transactions. Group,
line and settings changes also queue affected targeting and timeout work.

Each campaign's run timeout follows its group count, so a campaign that gains
groups gets a longer run rather than tightened gaps or a refused release
(`console_campaigns.sync_run_timeouts`; the arithmetic is
`promo_broadcast.run_timeout_seconds`, never under 7200 s). That sync lists every
group, so the loop asks for it (`syncTimeouts`) only when a write woke it, on its
first pass after a start and then hourly (`TIMEOUT_SYNC_SECONDS`), not on every
pass. The first pass after a deploy is therefore what raises the existing
campaigns' timeouts; a timeout write is a field-masked update of
`timeoutSeconds` alone, and the job edits that follow are the usual reconcile.
Editing a job's timeout never cuts short a run in progress: the gateway reads it
when a run starts.
Stable `console-<slug>-promo` names and a volume lock recover uncertain gateway
acknowledgements without duplicate jobs. Read-back verifies the job; pending
campaigns cannot post or consume caps. Creation never triggers an immediate send.
Failure alerts are off unless explicitly configured. New scripts are included by
the existing workspace bin/lib staging rules.

Run `python3 workspace/lib/test_console_campaigns.py` and
`python3 deploy/test_console_campaign_api.py`, then the existing operator config,
writer, broadcast, read bridge and console API test suites before deploying.
Deploy bot support before enabling the console creation controls. Keep
`GCP_SERVICE_ACCOUNT_WRITE_B64` isolated to the console API as before.

## Console campaign retirement

Campaign deletion is opt-in: set `GENAIE_CAMPAIGN_DELETION=1` alongside
the existing console write key and scoped R2
cleanup credentials (`R2_ACCOUNT_ID`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`,
`R2_SECRET_ACCESS_KEY`). The entrypoint supplies R2 write credentials only to the
console API process and removes them before starting the gateway. The image
bakes the SigV4 cleanup helper (`deploy/r2_sigv4.py`), which is the one file from
`deploy/` it still carries.

`POST /internal/console/campaigns/<slug>/delete` uses the existing bearer token.
Acceptance is a transaction containing the retirement marker, audit snapshot and
cleanup receipt. The startup worker retries cleanup, waking immediately after
acceptance and checking pending work every minute. Converted jobs retain their
existing job name and shared-runner ownership. Uploads, installers and reseeding
cannot restore retired campaigns. Roll back console code independently while
retaining retirement-aware bot readers, runners and cleanup receipts. Deploying
this support does not itself retire any campaign.

## Console recurring schedule edits

The bot advertises `writes.scheduleEditing.edit` when live Firestore scheduling
support is installed. `POST /internal/console/schedule` uses the existing console
bearer token and write key; each accepted batch atomically saves desired times,
expected-revision checks and audit records. No additional deployment flags or
credentials are required for schedule editing.

The existing worker wakes after schedule writes, verifies the gateway job by
reading it back, and retries pending updates every minute after restart. Reads
separate saved desired times from last-confirmed times. Installers and drift
checks respect saved manifest overrides, converted campaigns retain their job
names, and script installers refuse to overwrite converted jobs. Conversion and
revert retain saved times, and reseeding refuses to replace console edits.

Deploy the bot before the console update. Old bots keep Save disabled with a
companion-update explanation. Local `console-schedule --apply` attempts immediate
application; run the console API worker for automatic pending retries. Neither
deployment nor changing a start time triggers `cron run` or a catch-up broadcast.

## Leased console display index

The runtime image installs `deploy/railway/requirements-console.txt` into
`/opt/console-python` and places that virtual environment first on PATH. The
portable validation job installs the same pinned Firestore client before tests.
This dependency supplies the public Listen RPC; campaign sends and writer
validation continue using their existing authoritative Firestore adapters.

Authenticated `/internal/console/live/*` routes share one display index on the
volume at the private Firestore state directory's `console-live.sqlite`. The
index watches settings, lines, campaigns, groups and campaign-deletion receipts.
It publishes only complete, consistent generations and persists resume positions
with document changes. Existing legacy routes remain available during rollout.

Visible console resources renew a 90-second lease and poll compact responses
at 30-second intervals. The scheduler pins this same stream while running;
without a scheduler or active lease it stops, and returning viewers resume it. A bootstrap or required reset may read the indexed collections once. List,
search, pagination and schedule requests use SQLite. Discovery and selected-group
metrics use local inventory/telemetry, without a configuration collection fetch.
The metrics endpoint accepts up to 100 unique valid WhatsApp, Facebook or Telegram
group IDs, preserving request order. Only requested WhatsApp IDs reach activity
telemetry queries; other channels return unavailable metrics and null counts.
Malformed IDs still reject the selection with 400. The console polls metrics only
for visible WhatsApp rows and skips side-channel-only viewports.
Caption-editor requests load text/capabilities only; gallery requests are explicit.
Line configuration summaries and cap settings also use the index, while actual
WhatsApp connection status retains the independent gateway account API.

Facebook and Telegram account-list POST requests (`op: lines`) now use this same
display index plus local sign-in and inventory files. They retain their account
fields and add `sync` freshness metadata, so the console can preserve account
cards and label unavailable status during quota outages. A cold index returns
503; it never confirms an empty list before synchronization. Account configuration
writes fence these displays until their commit is observed, including uncertain
outcomes. No new flags or database migrations are required. Deploy the bot before
the matching console; sends, mutations and other CLI operations retain fresh
validation and the existing scoped configuration readers.

Release this bot version through the existing pipeline before the matching
console. Check `/internal/console/live/status` with the console bearer token:
`sync.state`, `sync.syncedAt`, `sync.lagSeconds` and `counters` report stream health,
bootstrap/rebuild work, active streams, indexed requests and returned rows.
Verify ten-row pages and that unchanged polls contain freshness metadata only.
Compare Firestore reads before/after ordinary viewing and searches; browser
requests should not trigger a new config scan. Writes still require live reads.
A post-write fence retains existing UI state until synchronization passes the
write boundary. Stale indexed displays never become targeting or save authority.
The fence requests an incremental stream resume to confirm the write promptly.
Its bounded confirmation wait does not hold the display projection lock, so
telemetry requests remain independent of Firestore availability. Delayed
revision-aware responses carry stale/unchanged metadata rather than old rows.
Roll back the console before the bot, retaining the database on the volume.

Queue-sweep test fixtures create both request and result directories before a
manual poll. Production startup creates them asynchronously and starts its own
poll only afterward; tests must not depend on the timing of that initialization.
Run `node --test deploy/railway/whatsapp-group-actions.test.mjs` alongside the
portable validation suite when changing those fixtures.

## Public campaign lookup tools

`public_service` actions `business_info` and `campaign_info` use the trusted
`workspace/bin/public-read` bridge and its allowlisted `public_campaigns` reader.
The gateway reuses `GCP_SERVICE_ACCOUNT_B64` for direct campaign reads; no write
key or console bearer token is exposed to the customer agent. No groups are
loaded and neither console display caches nor outage snapshots are used. The
bridge is included by the existing workspace bin/lib staging rules. Each factual
turn needs a new lookup. Errors return a generic unavailable result for handoff.
Advertising enabled/paused/pending status is not proof of stock or successful
posting; borehole quotes still use the private provider matching tool.

Deploy the bot before the paired instructions-only console. The existing
Customer Bot route now returns instructions, revision metadata and configured
data sources, and accepts instructions-only publishes with optimistic revision
checks. Old knowledge-bearing requests receive a 400 upgrade message. V1
instructions remain readable; retired knowledge is never injected or returned.
A replacement writes v2 and archives the prior publication under
`runtime/customer-bot/history`, preserving the old briefing for deliberate
recovery. Roll back the console first, then the bot; restore a v1 archive only
when intentionally reverting to the old knowledge model. No new environment
variables, database collections or customer ownership links are required.


## Discovery-based roster rollout

Deploy the discovery collector, `workspace/lib/group_roster.py`, account-control
bridge, config resolver, live/read APIs, atomic settings writer, campaign creator
and broadcaster together through the validated release pipeline. Then deploy the
paired console. The live API advertises `groupRoster: 1` with a separate `roster`
revision and validity deadline; unchanged polls renew that deadline. The console
refuses older bots. Existing Firestore group documents remain dormant settings;
no migration or automatic writes are required.

Preserve `runtime/whatsapp-groups/` and `runtime/whatsapp-roster-control/` on the
volume. Inventories are authoritative only with a successful scan for the current
identity and session. Local heartbeats run every 30 seconds and expire after 90;
connected scans expire after two hours. Explicit pauses retain configuration-only
membership for the same linked identity. Reconnects scan before restoring rows.
Shared memberships select exactly one healthy sender. Verify a never-saved group,
first assignment, pause/start, unlink/relink, shared-line failover, and disconnect
during send spacing. Confirm connection/discovery cycles produce no Firestore
writes. Roll back the console before rolling back the bot.

`actions.removeDiscovery` is now false and the HTTP dismissal route returns 410.
Use **Reset settings** to clear assignments while retaining a discovered row, or
explicitly leave the WhatsApp group through its selected member line.

### Permanent line deletion

Enable `GENAIE_LINE_DELETION=1` on the bot service when deploying the line deletion
update. Keep the existing runtime read key and console-only configuration write
key; the flag must reach both the API and campaign runners. The API advertises
`writes.lineDeletion.delete`, stops/logs out the selected account, removes its
configured group assignments and contact reference with audits, then removes the
gateway account. A durable receipt allows manual retries after an uncertain
outcome. Retired lines and their pending groups are excluded from discovery;
shared-group failover cannot retain the deleted line's campaign assignments.
Historical sends/clicks, campaign definitions and the actual WhatsApp groups stay.
Deploy this support before the console button. Keep the flag enabled while
retirement markers exist so old campaign runs continue to check the live barriers.


All-paused releases require a fresh authenticated account-status read before any
production mutation. The verified startup report includes `pausedAccounts`; it
must exactly match that snapshot. Runtime flags, source provenance, campaign jobs
and exact rollback image checks remain required. A rollback to an older image
that cannot report paused readiness may restore the image but remain unverified;
the release reports that failure rather than treating an unhealthy report as success.

### Group invitation joins

Deploy the `console-group-join` bridge, API route and updated live-socket worker
before enabling the console's Join group control. `actions.joinGroup` advertises
support; the existing `GENAIE_GROUP_ACTIONS=0` switch disables it. No new secrets,
Firestore write key or environment variables are needed. The API checks fresh
line status, and the worker rechecks enabled configuration and its current socket.

Keep `runtime/whatsapp-group-actions/` on the volume. Unstarted join requests
expire after 20 seconds; receipts and request-ID locks prevent replay. The audit
at `logs/group-joins.jsonl` records the actor, line and outcome without invite
codes. Membership requests never write group rows or campaign assignments.
Admin approval and normal discovery determine when a group appears. Rollback to
an older bot removes the capability and disables the console control.

Validate with `deploy/test_console_group_join.py`, the existing group-action/API
and read-bridge Python suites, and the Node group-join, group-action and discovery
suites. Installed-runtime CI now downloads the Baileys version declared by the
pinned WhatsApp adapter and checks its invite APIs alongside monitor injection;
the runtime compatibility run remains offline. Use an authorized test group for
any live smoke test, and verify pending approval does not create a roster row.

## Free-tier quota and delivery rollout

See the repository README's quota and delivery diagnostics for the durable queue,
local usage counters, daily quota circuit, per-channel receipts, Telegram uncertainty,
Facebook holds and maintenance context. Status exposes these via the existing
authenticated live route; no diagnostic Firestore writes are introduced.

Deploy through the verified production workflow before the matching console.
Configure campaign failure-alert recipients through the audited writer, retaining
the existing one-hour cooldown. Validate held Facebook destinations with
`verify-facebook-target` without posting. Relink authentication-required WhatsApp
lines with the operator's phone. Preserve delivery barriers and diagnostics during
rollback. Compare Google usage and local counters over a complete Pacific quota day;
do not claim the read-budget targets are met from unit tests or a partial day.

Channels polling caches only pending-deletion badges for sixty seconds, with
invalidation on account actions. Connection state remains live and mutations
still check current retirement barriers. Historical uncertain Telegram log records
remain reviewable after daily state rollover. The public skill review is system-owned;
ordinary cron clients cannot edit it. A pinned, checked runtime patch selects
`public-maintenance` at execution time. Canonical updates intentionally retain the
stored public owner; execution uses the scoped maintenance agent while keeping the
original declaration and schedule and rooting tools in the public skill directory. It
also suppresses an extra review monitor for the maintenance context itself.
Side-channel duplicate barriers are written before transport submission. An
interrupted run is reconciled locally to partial/failure with confirmed and
uncertain results retained; it is never replayed. Empty Telegram responses retain
available message IDs and are not treated as confirmed delivery.

## Workspace random delivery

The console's workspace switch writes `settings/defaults.random_delivery_enabled`
with an `expectedRevision` precondition. It is off by default. Deploy this bot
support before the console control; verify `randomDelivery.version == 1` with all
three platforms advertised, and confirm the saved setting remains disabled.
No deployment enables the mode or sends a test advert.

The console API supervises a separate read-only `run-random-delivery` child. It
reads the existing shared config index without creating another Firestore stream
and never inherits the console write key. Preserve the runtime volume: queue
plans, claims, mode ownership, destination cooldowns, and uncertain submissions
live under `runtime/random-delivery/<workspace-scope>/`. Mode changes serialize
with submission claims, and unknown setting commits fence both dispatch modes
until live validation resolves them.

Random delivery uses 05:00–22:00 Africa/Harare, current recurrence volume and
weekdays, existing caps and account routing, and at least 30 minutes between ads
to one destination across campaigns/accounts. The live socket worker handles
WhatsApp requests with an absolute deadline and durable duplicate barrier;
Facebook checks expiry before Post and Telegram before every send/retry.
`GENAIE_GROUP_ACTIONS=0` refuses activation. At cutoff untouched ads are deferred
without carryover. Before rolling backend support back, disable the workspace
mode and retain today's submitted/uncertain receipts. Release through the same
validated pipeline and quiet-period checks as any other bot change.

Check `writes.randomDelivery.balance` and the editable settings field
`random_delivery_balance_enabled` before offering the optional balance switch.
Save it independently with `randomDelivery.balance.revision` as `expectedRevision`.
Its transaction leaves mode ownership and planned dispatch opportunities intact.
The worker picks up changes from the existing config stream. Verify the active
flag in a test workspace, then disable the preference to restore legacy ordering.
Deployment alone leaves balancing off. Keep the SQLite volume during upgrades.

### Diagnosing initial WhatsApp pairing

The initial QR path now writes `pairing` lifecycle events to the existing private
`runtime/whatsapp-health/events-YYYY-MM-DD.jsonl` audit, including socket creation,
QR rotation, registration confirmation, credential persistence, socket close
codes, replacement generations and native login confirmation. The console bridge
adds activation start/confirmation under its console session id. Native `runId`
is the adapter's login attempt id; correlate it with the console session using
the account and overlapping timestamps. Native socket events include the effective
Web version and verified transport versions. Observer expiry remains three
minutes; the console's activation deadline is independently fixed at five minutes.
The existing fourteen-day retention, daily size cap, and
`GENAIE_WHATSAPP_HEALTH_AUDIT=0` opt-out apply. No QR, credential, message, phone
number, raw exception or auth-directory data is recorded. Audit failure cannot
block login, and observer cleanup never closes a socket.

For a +263 account that works on official WhatsApp Web on the same phone and
network, arrange one coordinated bot scan after an authorized rollout. Compare
with a working +213 attempt and identify the last completed stage and numeric
close code. Correct only the reproduced failing stage in a separate change with
a regression test. Do not assume country blocking, weaken transport protections,
or change timeout, browser identity, dependency version or hosting region without
that evidence. The pinned adapter already has `syncFullHistory: false`. Preserve
its existing bounded timeout/post-pairing restart logic. Resolution requires a
successful affected-account scan, activation and normal line functionality;
offline tests alone do not establish resolution.

### Conditional pairing status reads

`GET /internal/console/accounts/link-sessions/<id>` returns a private `ETag`
computed from the complete session snapshot. An exact `If-None-Match` match
returns HTTP 304 with no body; all reads still authenticate and consult the
persistent worker's current snapshot. QR rotation, a changed activation deadline,
and terminal state transitions change the validator. Errors are never converted
into unchanged responses. No request validator means the existing full HTTP 200
response, so older consoles continue to work. The companion console independently
checks fresh creator/workspace ownership before proxying either 200 or 304.
Only in-memory validators and QR images are retained by the browser; responses
remain `private, no-store`. Poll cadence and worker behavior are unchanged.
A real HTTP regression reproduces 42 reads with six QR revisions and verifies
more than 80% fewer response-body bytes. This reduces console response traffic;
it does not measure or alter the phone-to-WhatsApp handshake.

### Pairing revision freshness

Initial QR sockets and their bounded native replacement sockets pass a thirty-second
maximum revision-cache age to the existing WhatsApp Web version resolver. The
ordinary six-hour cache remains in use for established-account reconnects. On
2026-12-29, the affected line repeatedly issued QRs with revision `1061028956`,
then ended with QR timeout 408 without login confirmation; a live lookup from the
same gateway returned revision `1061035141`. An Algerian control completed pairing
through the same gateway. This demonstrates a stale-cache exposure; the affected
phone must still complete a controlled retry before its incident is called resolved.

A successful lookup sets both its fetch time and ordinary expiry. Pairing sockets
reuse it for at most thirty seconds, including the usual immediate post-515
restart. Failed lookups retain the independent sixty-second backoff, so repeated
QR requests cannot cause an outbound lookup storm. Version rejection remains
account-local and is recorded only by the existing explicit setup-rejection path;
a QR that is simply not scanned does not blacklist any revision. No credentials,
protocol protections, pinned transport packages, QR lifetime or activation deadline
are changed.
