"""Workspace-wide, durable random ad dispatch. Display reads never create state.

A task's identity intentionally excludes its account. Claims are recoverable;
submissions are uncertain until confirmed and never recovered into pending work.
"""
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo

ZONE = "Africa/Harare"
CHANNELS = ("whatsapp", "facebook", "telegram")
GAP = 1800
TERMINAL = ("confirmed", "pendingApproval", "queued", "uncertain", "failed", "skipped")
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
 id TEXT PRIMARY KEY, day TEXT NOT NULL, campaign TEXT NOT NULL, entry_id TEXT NOT NULL,
 platform TEXT NOT NULL, destination TEXT NOT NULL, account TEXT NOT NULL, body TEXT NOT NULL,
 status TEXT NOT NULL, claimed REAL, owner TEXT, attempted REAL, finished REAL, epoch TEXT);
CREATE INDEX IF NOT EXISTS tasks_day ON tasks(day,status);
CREATE TABLE IF NOT EXISTS opportunities (id TEXT PRIMARY KEY, day TEXT, due REAL, used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS destinations (id TEXT PRIMARY KEY, next_at REAL);
CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, task TEXT, next_at REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS metadata (id TEXT PRIMARY KEY, body TEXT);
"""


def root(env=None):
    env = os.environ if env is None else env
    # The writer uses a separate Firestore cache directory; ownership must not.
    scope = hashlib.sha256((env.get("GENAIE_WORKSPACE_ID") or "local").encode()).hexdigest()[:24]
    return Path(env.get("OPENCLAW_STATE_DIR") or str(Path.home() / ".openclaw")) / "runtime" / "random-delivery" / scope


def enabled(membership):
    return (membership.get("defaults") or {}).get("random_delivery_enabled") is True


def revision(settings):
    return settings.get("random_delivery_revision") or "initial"


def balance_revision(settings):
    return settings.get("random_delivery_balance_revision") or "initial"


def assigned(counts):
    return sum(n for status, n in counts.items() if status not in ("cancelled", "skipped"))


def account_counts(db, day):
    query = "SELECT platform,account,status,count(*) FROM tasks WHERE day=?"
    result = {}
    for platform, account, status, count in db.execute(query + " GROUP BY platform,account,status", (day,)):
        result.setdefault(platform + ":" + account, {})[status] = count
    return result


def window(now):
    local = dt.datetime.fromtimestamp(now, ZoneInfo(ZONE))
    day = local.date()
    return str(day), dt.datetime.combine(day, dt.time(5), ZoneInfo(ZONE)).timestamp(), dt.datetime.combine(day, dt.time(22), ZoneInfo(ZONE)).timestamp()


def stamp(at):
    return dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat().replace("+00:00", "Z") if at is not None else None


@contextmanager
def ownership_lock(env=None):
    directory = root(env)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "ownership.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def publish(settings, env=None, *, blocked=False):
    directory = root(env)
    directory.mkdir(parents=True, exist_ok=True)
    value = {"enabled": None if blocked else settings.get("random_delivery_enabled") is True, "epoch": revision(settings)}
    temporary = directory / (uuid.uuid4().hex + ".tmp")
    with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as handle:
        handle.write(json.dumps(value))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, directory / "ownership.json")
    return value


def ownership(env=None):
    try:
        return json.loads((root(env) / "ownership.json").read_text())
    except FileNotFoundError:
        return {"enabled": False, "epoch": "initial"}
    except (OSError, ValueError):
        return {"enabled": None, "epoch": None}  # fail closed


def fixed_allowed(env=None):
    if not (root(env) / "ownership.json").exists():
        return True
    with ownership_lock(env):
        return ownership(env).get("enabled") is False


def fixed_reserve(task_id, reserve, env=None, expected_epoch=None):
    if not (root(env) / "ownership.json").exists():
        return reserve()
    with ownership_lock(env):
        mode = ownership(env)
        if mode.get("enabled") is not False or expected_epoch is not None and mode.get("epoch") != expected_epoch:
            return None
        path = root(env) / "queue.sqlite"
        if path.exists():
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                row = db.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
                if row and row[0] in ("uncertain", "queued", "confirmed", "pendingApproval"):
                    return None
        return reserve()


def identity(day, campaign, entry, platform, destination):
    # Side channels deliberately preserve their existing once-per-day policy.
    return json.dumps([day, campaign, entry if platform == "whatsapp" else "daily", platform, destination], separators=(",", ":"))


def tasks_for(source, day):
    import console_campaigns
    import console_schedule_entries
    import promo_membership
    from promo_broadcast import _parse_weekday
    # Offline discovery is dispatch availability, not removal of the operator's
    # daily intent. Keep those ads pending so they can become deferred at expiry.
    membership = source.get("savedMembership", source["membership"])
    switches = source.get("storeSwitches", source.get("switches", {}))
    result = {}
    for slug, doc in membership.get("promos", {}).items():
        if not switches.get(slug) or doc.get("deleted") or doc.get("kind") != "console":
            continue
        entries = console_schedule_entries.entries({**doc, "enabled": True})
        for entry_id in console_campaigns.occurrences_for_day({**doc, "enabled": True}, day):
            entry = entries[entry_id]
            import campaign_delivery
            target_day = campaign_delivery.target_day(doc, entry_id, day)
            for platform in CHANNELS:
                if platform != "whatsapp":
                    module = __import__(platform + "_lines")
                    if not module.enabled(source.get("rosterEnv")):
                        continue
                daily, weekly = promo_membership.groups_for_promo(membership, slug, channel=platform)
                permitted = None
                if platform == "whatsapp" and promo_membership.caps_enabled(membership):
                    import promo_caps
                    permitted = set(promo_caps.filter_for_promo(membership, slug, list(daily) + list(weekly), day=day,
                        record=False, disabled=[key for key, on in switches.items() if not on], entry=entry_id,
                        occurrences=console_campaigns.occurrences_by_campaign(membership, day))[0])
                for destination in dict.fromkeys(list(daily) + list(weekly)):
                    if permitted is not None and destination not in permitted:
                        continue
                    if destination in weekly and target_day.weekday() not in {_parse_weekday(token) for token in weekly[destination]}:
                        continue
                    group = promo_membership.groups(membership)[destination]
                    task = {"id": identity(str(day), slug, entry_id, platform, destination), "day": str(day),
                            "campaign": slug, "entry": entry_id, "platform": platform, "destination": destination,
                            "account": group.get("postingAccount") or group.get("account") or "default",
                            "targetDay": str(target_day)}
                    result.setdefault(task["id"], task)
    return list(result.values())


class Store:
    def __init__(self, env=None, *, now=time.time, rng=None):
        self.env = dict(os.environ if env is None else env)
        self.path = root(self.env) / "queue.sqlite"
        self.now = now
        self.rng = rng or random.SystemRandom()

    @contextmanager
    def db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=15)
        os.chmod(self.path, 0o600)
        db.row_factory = sqlite3.Row
        try:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def sync(self, tasks, epoch, *, routing=None, balance=False):
        day, start, end = window(self.now())
        with self.db() as db:
            previous = db.execute("SELECT body FROM metadata WHERE id='worker'").fetchone()
            if not previous or json.loads(previous[0])["epoch"] != epoch:
                db.execute("DELETE FROM opportunities WHERE day=? AND used=0", (day,))
            # Use the same route snapshot as claim(). Store no contact details.
            availability = {}
            if routing is not None:
                for task in tasks:
                    if task["day"] != day:
                        continue
                    route = routing.get(task["id"])
                    key = task["platform"] + ":" + task["account"]
                    availability.setdefault(key, False)
                    if route:
                        availability[task["platform"] + ":" + route] = True
            worker = {"epoch": epoch, "at": self.now(), "day": day, "availability": availability, "balance": balance}
            db.execute("INSERT OR REPLACE INTO metadata VALUES('worker',?)", (json.dumps(worker),))
            cutoff = str(dt.date.fromisoformat(day) - dt.timedelta(days=30))
            db.execute("DELETE FROM tasks WHERE day<?", (cutoff,))
            db.execute("DELETE FROM opportunities WHERE day<?", (cutoff,))
            db.execute("DELETE FROM accounts WHERE task IS NOT NULL AND task NOT IN (SELECT id FROM tasks)")
            db.execute("UPDATE tasks SET status='deferred' WHERE day<? AND status IN ('pending','claimed')", (day,))
            db.execute("UPDATE tasks SET status='cancelled' WHERE day=? AND status='pending'", (day,))
            for task in tasks:
                if task["day"] != day:
                    continue
                db.execute("INSERT INTO tasks(id,day,campaign,entry_id,platform,destination,account,body,status,epoch) VALUES(?,?,?,?,?,?,?,?,'pending',?) ON CONFLICT(id) DO UPDATE SET account=CASE WHEN tasks.status IN ('pending','cancelled') THEN excluded.account ELSE tasks.account END,body=excluded.body,epoch=CASE WHEN tasks.status IN ('pending','cancelled') THEN excluded.epoch ELSE tasks.epoch END,status=CASE WHEN tasks.status='cancelled' THEN 'pending' ELSE tasks.status END",
                           (task["id"], day, task["campaign"], task["entry"], task["platform"], task["destination"],
                            (routing or {}).get(task["id"]) or task["account"], json.dumps(task), epoch))
            if self.now() >= end:
                db.execute("UPDATE tasks SET status='deferred' WHERE day=? AND status IN ('pending','claimed')", (day,))
                db.execute("UPDATE accounts SET task=NULL WHERE task IN (SELECT id FROM tasks WHERE status IN ('cancelled','deferred'))")
                return
            db.execute("UPDATE accounts SET task=NULL WHERE task IN (SELECT id FROM tasks WHERE status IN ('cancelled','deferred'))")
            pending = db.execute("SELECT count(*) FROM tasks WHERE day=? AND status='pending'", (day,)).fetchone()[0]
            available = db.execute("SELECT count(*) FROM opportunities WHERE day=? AND used=0", (day,)).fetchone()[0]
            count = max(0, pending - available)
            begin = max(start, self.now())
            # Stratified random opportunities distribute volume over the remaining
            # window without introducing a fixed cadence or end-of-day speedup.
            for index in range(count):
                due = begin + (end - begin) * (index + self.rng.random()) / count
                db.execute("INSERT INTO opportunities(id,day,due) VALUES(?,?,?)", (uuid.uuid4().hex, day, due))

    def recover(self):
        import delivery_receipts
        with self.db() as db:
            for row in db.execute("SELECT id,owner,status,attempted,day,platform,destination FROM tasks WHERE status IN ('claimed','uncertain') AND owner IS NOT NULL").fetchall():
                if not delivery_receipts.owner_alive(json.loads(row["owner"])):
                    if row["status"] == "claimed":
                        db.execute("UPDATE tasks SET status='pending',owner=NULL WHERE id=?", (row["id"],))
                    if row["status"] == "uncertain":
                        # The provider/browser may outlive its sender process.
                        db.execute("UPDATE accounts SET task=NULL,next_at=max(next_at,?) WHERE task=?", ((row["attempted"] or self.now()) + 360, row["id"]))
                        end = dt.datetime.combine(dt.date.fromisoformat(row["day"]), dt.time(22), ZoneInfo(ZONE)).timestamp()
                        db.execute("UPDATE destinations SET next_at=max(next_at,?) WHERE id=?",
                            (max(end, (row["attempted"] or self.now()) + GAP + 360), row["platform"] + ":" + row["destination"]))
                    else:
                        db.execute("DELETE FROM accounts WHERE task=?", (row["id"],))

    def claim(self, epoch, account_for):
        day, start, end = window(self.now())
        if not start <= self.now() < end:
            return None
        import delivery_receipts
        with self.db() as db:
            slot = db.execute("SELECT id FROM opportunities WHERE day=? AND used=0 AND due<=? ORDER BY due LIMIT 1", (day, self.now())).fetchone()
            if not slot:
                return None
            previous = db.execute("SELECT body FROM metadata WHERE id='previous'").fetchone()
            previous = json.loads(previous[0]) if previous else {}
            choices = []
            for row in db.execute("SELECT * FROM tasks WHERE day=? AND status='pending' AND epoch=?", (day, epoch)).fetchall():
                task = json.loads(row["body"])
                account = account_for(task)
                if account is None:
                    continue
                account_key = task["platform"] + ":" + account
                active = db.execute("SELECT task,next_at FROM accounts WHERE id=?", (account_key,)).fetchone()
                destination = db.execute("SELECT next_at FROM destinations WHERE id=?", (task["platform"] + ":" + task["destination"],)).fetchone()
                if active and (active["task"] or active["next_at"] > self.now()) or destination and destination[0] > self.now():
                    continue
                task["account"] = account
                score = sum(previous.get(key) == task[key] for key in ("campaign", "platform")) + (previous.get("accountKey") == account_key)
                choices.append((score, self.rng.random(), task, account_key))
            if not choices:
                return None
            worker = db.execute("SELECT body FROM metadata WHERE id='worker'").fetchone()
            snapshot = json.loads(worker[0]) if worker else {}
            if snapshot.get("balance") and snapshot.get("day") == day and snapshot.get("epoch") == epoch:
                # Progress changes only the order of already eligible claims.
                # Each fourth turn is reserved for the least recently served account.
                row = db.execute("SELECT body FROM metadata WHERE id='fairness'").fetchone()
                state = json.loads(row[0]) if row else {}
                if state.get("day") != day:
                    state = {"day": day, "turn": 0, "served": {}}
                state["turn"] += 1
                served = state["served"]
                if state["turn"] % 4 == 0:
                    priority = served
                else:
                    priority = {}
                    for key, counts in account_counts(db, day).items():
                        total = assigned(counts)
                        if total:
                            # Only pending tasks have yet to consume a turn. Never
                            # favor failures or replay unconfirmed attempts.
                            priority[key] = (total - counts.get("pending", 0)) / total
                _, _, task, account_key = min(choices, key=lambda item: (priority.get(item[3], 0), *item[:2]))
                served[account_key] = state["turn"]
                db.execute("INSERT OR REPLACE INTO metadata VALUES('fairness',?)", (json.dumps(state),))
            else:
                _, _, task, account_key = min(choices, key=lambda item: item[:2])
            owner = {"pid": os.getpid(), "start": delivery_receipts.process_start(os.getpid())}
            db.execute("UPDATE tasks SET status='claimed',claimed=?,owner=?,account=? WHERE id=?", (self.now(), json.dumps(owner), task["account"], task["id"]))
            db.execute("INSERT INTO accounts(id,task) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET task=excluded.task", (account_key, task["id"]))
            # Claim the opportunity too: concurrent account preparations must
            # not all consume the same scheduled dispatch opportunity.
            db.execute("UPDATE opportunities SET used=1 WHERE id=?", (slot["id"],))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('previous',?)", (json.dumps({**task, "accountKey": account_key}),))
            task.update(epoch=epoch, opportunity=slot["id"], deadline=end)
            return task

    def authorize(self, task, account):
        with ownership_lock(self.env):
            state = ownership(self.env)
            if state != {"enabled": True, "epoch": task["epoch"]} or self.now() >= task["deadline"] or account != task["account"]:
                return False
            with self.db() as db:
                row = db.execute("SELECT status,epoch FROM tasks WHERE id=?", (task["id"],)).fetchone()
                key = task["platform"] + ":" + task["destination"]
                destination = db.execute("SELECT next_at FROM destinations WHERE id=?", (key,)).fetchone()
                if not row or row[0] != "claimed" or row["epoch"] != task["epoch"] or destination and destination[0] > self.now():
                    return False
                # After this commit the attempt is in flight, even if the process
                # dies before receiving its provider acknowledgement.
                db.execute("UPDATE tasks SET status='uncertain',attempted=? WHERE id=?", (self.now(), task["id"]))
                db.execute("INSERT OR REPLACE INTO destinations VALUES(?,?)", (key, self.now() + GAP))
                db.execute("UPDATE opportunities SET used=1 WHERE id=?", (task["opportunity"],))
                db.execute("INSERT OR REPLACE INTO metadata VALUES('previous',?)", (json.dumps({**task, "accountKey": task["platform"] + ":" + account}),))
            return True

    def seed_cooldowns(self, reservations):
        with self.db() as db:
            db.executemany("INSERT INTO destinations VALUES(?,?) ON CONFLICT(id) DO UPDATE SET next_at=max(next_at,excluded.next_at)", reservations)

    def reconcile(self, task, outcome):
        """Import existing receipts without releasing another worker's live claim."""
        if outcome not in TERMINAL:
            outcome = "uncertain"
        with self.db() as db:
            db.execute("UPDATE tasks SET status=?,finished=? WHERE id=? AND status IN ('pending','cancelled')",
                       (outcome, self.now(), task["id"]))

    def finish(self, task, outcome, cooldown=0):
        if outcome not in (*TERMINAL, "pending", "cancelled", "deferred"):
            outcome = "uncertain"
        with self.db() as db:
            row = db.execute("SELECT status,epoch FROM tasks WHERE id=?", (task["id"],)).fetchone()
            if not row or row["epoch"] != task.get("epoch", row["epoch"]):
                return
            # No callback after a reserved transport boundary is never proof of failure.
            if row[0] == "uncertain" and outcome == "pending":
                outcome = "uncertain"
            db.execute("UPDATE tasks SET status=?,finished=?,owner=NULL WHERE id=?", (outcome, self.now(), task["id"]))
            if row[0] == "uncertain":
                # The acknowledgement follows the actual post. Starting the
                # cooldown here also covers slow uploads and provider responses.
                until = self.now() + GAP
                if outcome in ("uncertain", "queued"):
                    until = max(until + 360, task["deadline"])
                db.execute("UPDATE destinations SET next_at=max(next_at,?) WHERE id=?",
                    (until, task["platform"] + ":" + task["destination"]))
            if outcome in ("uncertain", "queued"):
                cooldown = max(cooldown, 360)
            db.execute("UPDATE accounts SET task=NULL,next_at=max(next_at,?) WHERE task=?", (self.now() + cooldown, task["id"]))

    def cancel_pending(self):
        with self.db() as db:
            db.execute("UPDATE tasks SET status='cancelled' WHERE status IN ('pending','claimed')")
            db.execute("DELETE FROM accounts WHERE task IN (SELECT id FROM tasks WHERE status='cancelled')")

    def report(self, settings, campaign=None):
        result = {"enabled": settings.get("random_delivery_enabled") is True, "revision": revision(settings),
                  "balance": {"enabled": settings.get("random_delivery_balance_enabled") is True,
                              "revision": balance_revision(settings), "active": None},
                  "effectiveMode": "fixed", "status": "pending", "timezone": ZONE,
                  "windowStart": "05:00", "windowEnd": "22:00", "destinationGapMinutes": 30,
                  "nextDispatchAt": None, "counts": {}, "byCampaign": {}, "byPlatform": {}, "byAccount": {}}
        if not self.path.exists():
            if not result["enabled"]:
                result["status"] = "ready"
            return result
        # uri mode=ro prevents display requests from creating files or migrating schemas.
        try:
            with sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True) as db:
                db.execute("BEGIN")
                worker = db.execute("SELECT body FROM metadata WHERE id='worker'").fetchone()
                snapshot = json.loads(worker[0]) if worker else {}
                active = ownership(self.env)
                fresh = worker and self.now() - snapshot["at"] < 90
                result["effectiveMode"] = "random" if active.get("enabled") else "fixed"
                result["status"] = "ready" if active.get("epoch") == result["revision"] and active.get("enabled") == result["enabled"] and (fresh or not result["enabled"]) else "pending"
                day = window(self.now())[0]
                for slug, platform, account, status, count in db.execute("SELECT campaign,platform,account,status,count(*) FROM tasks WHERE day=? GROUP BY campaign,platform,account,status", (day,)):
                    if campaign and slug != campaign:
                        continue
                    result["counts"][status] = result["counts"].get(status, 0) + count
                    for dimension, key in (("byCampaign", slug), ("byPlatform", platform), ("byAccount", platform + ":" + account)):
                        bucket = result[dimension].setdefault(key, {})
                        bucket[status] = bucket.get(status, 0) + count
                availability = {}
                if (fresh and snapshot.get("day") == day and snapshot["epoch"] == result["revision"]
                        and result["status"] == "ready" and result["enabled"]):
                    availability = snapshot.get("availability", {})
                    result["balance"]["active"] = snapshot.get("balance", False)
                if campaign is None:
                    result["workload"] = {key: {"assigned": assigned(counts), "available": availability.get(key)}
                                          for key, counts in result["byAccount"].items() if assigned(counts)}
                due = db.execute("SELECT min(due) FROM opportunities WHERE day=? AND used=0", (day,)).fetchone()[0]
                if result["enabled"] and due is not None and self.now() < window(self.now())[2] and result["counts"].get("pending"):
                    result["nextDispatchAt"] = stamp(max(self.now(), due))
        except (OSError, sqlite3.Error):
            result["status"] = "pending"
        return result


def write_setting(value, expected, actor, env, *, dry_run=False, store=None, balance=False):
    import operator_writer
    from console_campaigns import Store as ConfigStore
    if type(value) is not bool or not isinstance(expected, str):
        raise operator_writer.WriteRefused("Choose a boolean random delivery setting and its revision.")
    field = "random_delivery_balance_enabled" if balance else "random_delivery_enabled"
    revision_field = "random_delivery_balance_revision" if balance else "random_delivery_revision"
    current_revision = balance_revision if balance else revision
    if value and env.get("GENAIE_GROUP_ACTIONS") == "0":
        raise operator_writer.WriteRefused("Random delivery requires the live WhatsApp action worker.", status=409)
    store = store or ConfigStore(env)
    with ownership_lock(env):
        store.begin()
        try:
            before = store.get("settings", "defaults")
            if before is None or current_revision(before) != expected:
                raise operator_writer.WriteRefused("Delivery settings changed. Refresh before saving.", status=409)
            if balance and before.get("random_delivery_enabled") is not True:
                raise operator_writer.WriteRefused("Enable random delivery before changing workload balancing.", status=409)
            after = {**before, field: value}
            if before.get(field, False) != value:
                after[revision_field] = uuid.uuid4().hex
            audit_id, audit = operator_writer.audit_document(actor, "settings", "defaults", before, after)
            if not dry_run:
                # A timed-out commit may have succeeded remotely. Fence both
                # modes until the worker can verify the authoritative setting.
                # Ordering preferences never transfer ownership or invalidate claims.
                if not balance:
                    publish(before, env, blocked=True)
                store.commit([("settings", "defaults", after, True), ("audit", audit_id, audit, False)])
                if not balance:
                    publish(after, env)
            return {"collection": "settings", "id": "defaults", "change": "updated", "before": before,
                    "after": after, "fields": [field], "audit": None if dry_run else audit_id, "warnings": []}
        finally:
            store.rollback()
