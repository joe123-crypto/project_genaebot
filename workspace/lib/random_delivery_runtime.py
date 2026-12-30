"""Run the workspace queue using the existing channel engines, one ad at a time."""
import datetime as dt
import io
import os
import threading
import time
from pathlib import Path

import random_delivery as randoms


class Dispatch:
    def __init__(self, store, task):
        self.store, self.task = store, task
        self.outcome = "pending"

    def authorize(self, account):
        import promo_config
        source = promo_config.resolve(self.task["campaign"] + "-promo", env=self.store.env,
            group_ids=[self.task["destination"]], allow_snapshot=False)
        if source.get("enabled") is not True or not randoms.enabled(source["membership"]):
            return False
        campaign = source["membership"]["promos"].get(self.task["campaign"], {})
        if suppressed(self.task, campaign, self.store.env):
            return False
        if self.task["id"] not in {item["id"] for item in randoms.tasks_for(source, dt.date.fromisoformat(self.task["day"]))}:
            return False
        if account_for(self.task, source["membership"], self.store.env) != account:
            return False
        return self.store.authorize(self.task, account)

    def observe(self, outcome):
        self.outcome = {"posted": "confirmed", "pending": "pendingApproval"}.get(outcome, outcome)


def account_for(task, membership, env, connectivity=None):
    group = (membership.get("groups") or {}).get(task["destination"], {})
    if not group or group.get("canPost") is False:
        return None
    if task["platform"] == "whatsapp":
        import whatsapp_recovery
        import promo_broadcast
        candidates = group.get("postingAccounts") or [group.get("postingAccount") or group.get("account") or "default"]
        # Pacing continues to cover the actual routed account, including failover.
        candidates = [account for account in candidates if whatsapp_recovery.state(account, env) == "healthy"]
        status = connectivity if connectivity is not None else (promo_broadcast.account_connectivity(set(candidates)) if candidates else {})
        preferred = group.get("postingAccount") or group.get("account")
        return next((account for account in [preferred, *candidates] if account in candidates and status.get(account) is True), None)
    module = __import__(task["platform"] + "_lines")
    account = group.get("account")
    if account:
        channel = __import__(task["platform"] + "_delivery")
        today = dt.date.fromisoformat(task["targetDay"])
        if channel.LineLedger(account, env).read(today)["posts"] >= channel.daily_limit(env):
            return None
        if task["platform"] == "facebook":
            import facebook_target_holds
            if facebook_target_holds.held(account, task["destination"], env):
                return None
    return account if account and module.enabled(env) and module.signed_in(account, env) else None


def suppressed(task, campaign, env):
    import console_campaigns
    import json_store
    state = console_campaigns.state_directory(task["campaign"], campaign)
    if task["platform"] != "whatsapp":
        content = json_store.load_json(str(state / (task["platform"] + "-state.json")), {})
        if (content.get("sent") or {}).get(task["destination"]) == task["targetDay"]:
            return (content.get("deliveries") or {}).get(task["destination"], {}).get("outcome", "uncertain")
        return None
    suffix = ".entry-" + task["entry"] if task["entry"] != "primary" else ""
    content = json_store.load_json(str(state / ("state.json" + suffix)), {})
    receipt_day = task["day"] if "scheduleEntries" in campaign else task["targetDay"]
    was_sent = (content.get("sent") or {}).get(task["destination"]) == receipt_day
    import campaign_delivery
    import sqlite3
    history = campaign_delivery.Store(env)
    if history.path.exists():
        with sqlite3.connect(history.path.as_uri() + "?mode=ro", uri=True) as db:
            row = db.execute("SELECT outcome FROM attempts WHERE occurrence=? AND jid=? ORDER BY id DESC LIMIT 1",
                (campaign_delivery.occurrence_id(task["campaign"], task["entry"], task["day"]), task["destination"])).fetchone()
            if row and row[0] in ("confirmed", "queued", "uncertain"):
                return row[0]
    return "uncertain" if was_sent else None


def seed_existing_cooldowns(store, source):
    """Switching modes also respects ads already sent under fixed scheduling."""
    import campaign_delivery
    import console_campaigns
    import json
    import sqlite3
    _, start, end = randoms.window(store.now())
    midnight = start - 5 * 3600
    reservations = []
    history = campaign_delivery.Store(store.env)
    if history.path.exists():
        with sqlite3.connect(history.path.as_uri() + "?mode=ro", uri=True) as db:
            for destination, actual, finished, outcome in db.execute(
                    "SELECT jid,actual,finished,outcome FROM attempts WHERE actual>=? AND outcome IN ('confirmed','queued','uncertain')", (midnight,)):
                until = (finished or actual) + randoms.GAP
                reservations.append(("whatsapp:" + destination, until if outcome == "confirmed" else max(end, until + 360)))
    for slug, campaign in source["membership"].get("promos", {}).items():
        for platform in ("facebook", "telegram"):
            path = console_campaigns.state_directory(slug, campaign) / (platform + "-log.jsonl")
            try:
                with path.open() as handle:
                    for line in handle:
                        try:
                            row = json.loads(line)
                            at = dt.datetime.fromisoformat(row["at"].replace("Z", "+00:00")).timestamp()
                            if at >= midnight and row.get("outcome") in ("posted", "pending", "uncertain"):
                                until = at + randoms.GAP
                                reservations.append((platform + ":" + row["group"], max(end, until + 360) if row["outcome"] == "uncertain" else until))
                        except (KeyError, TypeError, ValueError):
                            continue
            except FileNotFoundError:
                pass
    store.seed_cooldowns(reservations)


def submit_one(store, task, env, resolve=None):
    import ad_assets
    import console_campaigns
    import promo_config
    import promo_broadcast
    dispatch = Dispatch(store, task)
    try:
        # Live authorization, never the display snapshot used to discover work.
        source = (resolve or promo_config.resolve)(task["campaign"] + "-promo", env=env, group_ids=[task["destination"]], allow_snapshot=False)
        if source.get("mode") != "firestore" or source.get("enabled") is not True or not randoms.enabled(source["membership"]):
            store.finish(task, "cancelled")
            return
        day = dt.date.fromisoformat(task["day"])
        eligible = {item["id"] for item in randoms.tasks_for(source, day)}
        if task["id"] not in eligible or account_for(task, source["membership"], env) != task["account"]:
            store.finish(task, "pending", cooldown=30)
            return
        campaign = source["membership"]["promos"][task["campaign"]]
        previous = suppressed(task, campaign, env)
        if previous:
            store.finish(task, previous)
            return
        paths = [ad_assets.ensure(console_campaigns.image_entry(task["campaign"], image, index)) for index, image in enumerate(campaign["images"])]
        state = console_campaigns.state_directory(task["campaign"], campaign)
        state.mkdir(parents=True, exist_ok=True)
        if task["platform"] == "whatsapp":
            promo_broadcast.broadcast(text=campaign["captions"], image=paths, text_only=not paths,
                state_file=str(state / "state.json"), promo_name=task["campaign"] + "-promo",
                tracking=campaign.get("tracking") or None, track_clicks=campaign.get("trackClicks", True),
                run_day=dt.date.fromisoformat(task["targetDay"]), cap_day=day,
                resolve_config=lambda *args, **kwargs: source, start_jitter=0,
                only_target=task["destination"], dispatch=dispatch, schedule_entry=task["entry"], schedule_day=day)
        else:
            module = __import__(task["platform"] + "_delivery")
            module.run(slug=task["campaign"], campaign=campaign, membership=source["membership"],
                day=dt.date.fromisoformat(task["targetDay"]), image_paths=paths, state_dir=state,
                env=env, only_target=task["destination"], dispatch=dispatch, out=io.StringIO())
    except Exception:
        # A crash after authorize leaves its barrier uncertain. It must not turn
        # back into pending simply because the channel did not return a result.
        store.finish(task, dispatch.outcome, cooldown=60)
        raise
    store.finish(task, dispatch.outcome, cooldown=30 if dispatch.outcome == "pending" else 0)


def synchronize_ownership(settings, env, initialized, read_live):
    # Snapshot comparison and publication share the writer's lock. Otherwise a
    # worker could read the old mode, lose a race to a save, then restore it.
    with randoms.ownership_lock(env):
        current = randoms.ownership(env)
        needs_check = not initialized or current.get("epoch") != randoms.revision(settings) or current.get("enabled") != settings.get("random_delivery_enabled", False)
        live = read_live() if needs_check else settings
        if live is None:
            raise RuntimeError("Delivery settings are missing")
        randoms.publish(live, env)
        return live


def run(stop, source_loader, env=None, *, log=print):
    # The service has a write key for console mutations; sender threads must not.
    env = dict(os.environ if env is None else env)
    env.pop("GCP_SERVICE_ACCOUNT_WRITE_B64", None)
    store = randoms.Store(env)
    jobs = {}
    last_refresh = 0
    source = None
    initialized = False
    routing = {}
    seeded = None
    with randoms.ownership_lock(env):
        # Until the initial authoritative snapshot arrives, existing mode state
        # survives; no missing-state reset may revive fixed jobs after a restart.
        pass
    while not stop.is_set():
        try:
            jobs = {key: job for key, job in jobs.items() if job.is_alive()}
            if time.monotonic() - last_refresh >= 5 or source is None:
                source = source_loader()
                if source.get("degraded"):
                    raise RuntimeError("Live configuration is unavailable")
                settings = source["membership"].get("defaults") or {}
                # Stream snapshots discover work. Read this single document live
                # before publishing ownership so an older snapshot cannot undo
                # an immediate console mode change.
                from console_campaigns import Store as ConfigStore
                live = synchronize_ownership(settings, env, initialized,
                    lambda: ConfigStore(env).get("settings", "defaults"))
                initialized = True
                last_refresh = time.monotonic()
                if randoms.revision(settings) != randoms.revision(live):
                    source = None
                    stop.wait(1)
                    continue
                store.recover()
                if randoms.enabled(source["membership"]):
                    seed_key = (randoms.window(time.time())[0], randoms.revision(settings))
                    if seeded != seed_key:
                        seed_existing_cooldowns(store, source)
                        seeded = seed_key
                    tasks = randoms.tasks_for(source, dt.date.fromisoformat(randoms.window(time.time())[0]))
                    import promo_broadcast
                    wa_accounts = {account for group in source["membership"].get("groups", {}).values()
                                   for account in (group.get("postingAccounts") or [group.get("account") or "default"])}
                    connectivity = promo_broadcast.account_connectivity(wa_accounts)
                    routing = {task["id"]: account_for(task, source["membership"], env, connectivity) for task in tasks}
                    store.sync(tasks, randoms.revision(settings), routing=routing,
                               balance=settings.get("random_delivery_balance_enabled") is True)
                    for task in tasks:
                        previous = suppressed(task, source["membership"]["promos"][task["campaign"]], env)
                        if previous:
                            store.reconcile(task, previous)
                else:
                    store.cancel_pending()
            if source and randoms.enabled(source["membership"]) and len(jobs) < 8:
                task = store.claim(randoms.revision(source["membership"].get("defaults") or {}),
                    lambda task: routing.get(task["id"]))
                if task:
                    def execute(item=task):
                        try:
                            submit_one(store, item, env)
                        except Exception as exc:
                            log("Random delivery task failed (%s)" % type(exc).__name__)
                    job = threading.Thread(target=execute, daemon=True, name="random-" + task["platform"])
                    jobs[task["id"]] = job
                    job.start()
            stop.wait(1)
        except Exception as exc:
            source = None
            log("Random delivery waiting for live configuration (%s)" % type(exc).__name__)
            stop.wait(30)
    for job in jobs.values():
        job.join(timeout=5)
