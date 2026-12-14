"""Durable per-channel campaign results, independent of scheduler stderr limits."""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

RUN_ENV = "GENAIE_DELIVERY_RUN_ID"


def process_start(pid):
    try:
        return Path("/proc/%d/stat" % pid).read_text().rsplit(") ", 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def owner_alive(owner):
    pid = owner.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return owner.get("start") is None or process_start(pid) == owner["start"]


def path(env=None):
    env = os.environ if env is None else env
    return Path(env.get("OPENCLAW_STATE_DIR") or "/home/joseph/.openclaw") / "runtime/delivery-receipts.sqlite"


@contextlib.contextmanager
def database(env=None):
    file = path(env)
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(file, timeout=5)
    os.chmod(file, 0o600)
    try:
        with db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,campaign TEXT,entry TEXT,started REAL,finished REAL,
                status TEXT,code INTEGER,error TEXT,metadata TEXT);
              CREATE TABLE IF NOT EXISTS targets (
                run TEXT,channel TEXT,target TEXT,outcome TEXT,message_ids TEXT,
                PRIMARY KEY(run,channel,target));
              CREATE TABLE IF NOT EXISTS channels (
                run TEXT,channel TEXT,body TEXT,PRIMARY KEY(run,channel));
              CREATE INDEX IF NOT EXISTS recent_runs ON runs(started DESC);
            """)
            yield db
    finally:
        db.close()


def channel(name, *, env=None, **counts):
    env = os.environ if env is None else env
    run_id = env.get(RUN_ENV)
    if not run_id:
        return
    with database(env) as db:
        db.execute("INSERT OR REPLACE INTO channels VALUES(?,?,?)", (run_id, name, json.dumps(counts)))


def target(name, key, outcome, *, message_ids=None, env=None):
    env = os.environ if env is None else env
    run_id = env.get(RUN_ENV)
    if not run_id:
        return
    outcome = {"posted": "confirmed", "pending": "pendingApproval", "queued": "uncertain"}.get(outcome, outcome)
    if outcome not in ("confirmed", "uncertain", "pendingApproval", "deferred", "skipped"):
        outcome = "failed"
    with database(env) as db:
        db.execute("INSERT OR REPLACE INTO targets VALUES(?,?,?,?,?)",
                   (run_id, name, key, outcome, json.dumps(message_ids or [])))


def totals(db, run_id):
    channels = {name: json.loads(body) for name, body in db.execute("SELECT channel,body FROM channels WHERE run=?", (run_id,))}
    for name, outcome, count in db.execute("SELECT channel,outcome,count(*) FROM targets WHERE run=? GROUP BY channel,outcome", (run_id,)):
        channels.setdefault(name, {})[outcome] = count
    return channels


def execute(slug, entry, callback, *, argv=None, env=None):
    import operator_config
    import firestore_usage
    env = os.environ if env is None else env
    if "--dry-run" in (argv or []):
        return callback()
    if env.get(RUN_ENV):
        # run-schedule-entry starts the receipt; its child shares the ID.
        try:
            return callback()
        except operator_config.ConfigUnavailable as exc:
            with database(env) as db:
                previous = db.execute("SELECT metadata FROM runs WHERE id=?", (env[RUN_ENV],)).fetchone()
                details = {**json.loads(previous[0] if previous else "{}"), **exc.metadata}
                db.execute("UPDATE runs SET error=?,metadata=? WHERE id=?",
                           (str(exc), json.dumps(details), env[RUN_ENV]))
            sys.stderr.write("CAMPAIGN_FAILURE " + json.dumps({"error": str(exc), **exc.metadata}) + "\n")
            return 1
    run_id = uuid.uuid4().hex
    env[RUN_ENV] = run_id
    try:
        with database(env) as db:
            owner = {"pid": os.getpid(), "start": process_start(os.getpid())}
            db.execute("INSERT INTO runs VALUES(?,?,?,?,NULL,'running',NULL,NULL,?)", (run_id, slug, entry, time.time(), json.dumps({"_owner": owner})))
        error, metadata = None, {}
        try:
            with firestore_usage.scope("campaign"):
                code = callback() or 0
        except Exception as exc:
            code = 1
            metadata = getattr(exc, "metadata", {})
            error = str(exc) if isinstance(exc, operator_config.ConfigUnavailable) else type(exc).__name__
            sys.stderr.write("CAMPAIGN_FAILURE " + json.dumps({"error": error, **metadata}) + "\n")
        with database(env) as db:
            inherited = db.execute("SELECT error,metadata FROM runs WHERE id=?", (run_id,)).fetchone()
            if inherited:
                error = error or inherited[0]
                metadata = {**json.loads(inherited[1] or "{}"), **metadata}
            metadata.pop("_owner", None)
            channels = totals(db, run_id)
            confirmed = sum(item.get("confirmed", 0) for item in channels.values())
            incomplete = sum(sum(item.get(key, 0) for key in ("failed", "uncertain", "deferred", "pendingApproval")) for item in channels.values())
            status = "partial" if confirmed and (code or incomplete) else "failed" if code or incomplete else "complete" if confirmed else "skipped"
            code = 1 if status in ("partial", "failed") else code
            db.execute("UPDATE runs SET finished=?,status=?,code=?,error=?,metadata=? WHERE id=?",
                       (time.time(), status, code, error, json.dumps(metadata), run_id))
        sys.stdout.write("CAMPAIGN_RESULT " + json.dumps({"campaign": slug, "entry": entry,
                         "status": status, "channels": channels, **metadata}) + "\n")
        return code
    finally:
        env.pop(RUN_ENV, None)


def recent(env=None, limit=20):
    if not path(env).is_file():
        return []
    with database(env) as db:
        db.row_factory = sqlite3.Row
        rows = []
        for row in db.execute("SELECT * FROM runs ORDER BY started DESC LIMIT ?", (min(100, limit),)):
            item = dict(row)
            item["metadata"] = json.loads(item["metadata"])
            item["channels"] = totals(db, item["id"])
            owner = item["metadata"].pop("_owner", None)
            if item["status"] == "running" and owner and not owner_alive(owner):
                item["status"] = "partial" if any(channel.get("confirmed") for channel in item["channels"].values()) else "failed"
                item["code"], item["finished"] = 1, time.time()
                item["error"] = "Run interrupted; unconfirmed deliveries require review."
                item["metadata"]["interrupted"] = True
                db.execute("UPDATE runs SET status=?,code=?,finished=?,error=?,metadata=? WHERE id=? AND status='running'",
                           (item["status"], 1, item["finished"], item["error"], json.dumps(item["metadata"]), item["id"]))
            for key in ("started", "finished"):
                item[key] = dt.datetime.fromtimestamp(item[key], dt.timezone.utc).isoformat() if item[key] else None
            rows.append(item)
        return rows


def reviews(env=None):
    """Legacy uncertainty stays visible without changing its duplicate barrier."""
    import operator_config
    import channel_delivery_state
    env = os.environ if env is None else env
    root = Path(env.get("OPENCLAW_STATE_DIR") or "/home/joseph/.openclaw")
    directories = {root / "runtime/cron-state", Path(operator_config.state_dir(env)) / "runtime/cron-state"}
    rows = {}
    for directory in directories:
        for file in directory.glob("*/telegram-state.json"):
            try:
                state = channel_delivery_state.migrate(json.loads(file.read_text()), file.with_name("telegram-log.jsonl"))
                for group, item in state.get("deliveries", {}).items():
                    if item.get("outcome") == "uncertain":
                        rows[(file.parent.name, group, item.get("day"))] = {"campaignJob": file.parent.name, "channel": "telegram", "group": group,
                                     "day": item.get("day"), "outcome": "uncertain"}
                # Daily duplicate barriers roll over; that cannot resolve an
                # older uncertain send. Its durable log remains reviewable.
                log = file.with_name("telegram-log.jsonl")
                if log.exists():
                    from zoneinfo import ZoneInfo
                    for text in log.read_text().splitlines():
                        try:
                            item = json.loads(text)
                            if item.get("outcome") != "uncertain":
                                continue
                            day = dt.datetime.fromisoformat(item["at"].replace("Z", "+00:00")).astimezone(ZoneInfo("Africa/Harare")).date().isoformat()
                            group = item["group"]
                            rows[(file.parent.name, group, day)] = {"campaignJob": file.parent.name,
                                "channel": "telegram", "group": group, "day": day, "outcome": "uncertain",
                                "messageIds": item.get("messageIds") or []}
                        except (ValueError, KeyError, TypeError):
                            continue
            except (OSError, ValueError):
                continue
    return sorted(rows.values(), key=lambda row: row.get("day") or "", reverse=True)[:100]
