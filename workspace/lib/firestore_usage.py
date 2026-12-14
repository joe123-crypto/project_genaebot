"""Local Firestore request estimates and quota incidents; never writes to Firestore.

Document counts are estimates, not Google's billing ledger. In particular index
entry charges cannot be derived from a REST reply. No document IDs or payloads
are retained here.
"""
import contextlib
import contextvars
import datetime as dt
import json
import os
import re
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
_caller = contextvars.ContextVar("firestore_caller", default="runtime")


@contextlib.contextmanager
def scope(caller):
    token = _caller.set(caller)
    try:
        yield
    finally:
        _caller.reset(token)


def day(now=None):
    return dt.datetime.fromtimestamp(time.time() if now is None else now, PACIFIC).date().isoformat()


def next_reset(now=None):
    local = dt.datetime.fromtimestamp(time.time() if now is None else now, PACIFIC)
    return dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(), PACIFIC).timestamp() + 60


def quota_metadata(error):
    metadata = getattr(error, "metadata", None)
    if isinstance(metadata, dict):
        return metadata
    # The shared listener uses gRPC; never persist its raw exception text.
    if type(error).__name__ not in ("ResourceExhausted", "TooManyRequests"):
        return None
    description = str(error).lower()
    daily = bool(re.search(r"daily|per.?day|1/d/|read_operations_per_project", description))
    return {"upstreamStatus": 429, "code": "config_rate_limited", "quota": "daily" if daily else "unknown"}


def path(env=None):
    env = os.environ if env is None else env
    root = Path(env.get("GENAIE_FIRESTORE_DIR") or
                Path(env.get("OPENCLAW_STATE_DIR") or "/home/joseph/.openclaw") / "runtime/firestore")
    if root.name == "writer":
        root = root.parent
    return root / "usage.sqlite"


@contextlib.contextmanager
def database(env=None):
    target = path(env)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    connection = sqlite3.connect(target, timeout=2)
    os.chmod(target, 0o600)
    try:
        with connection:
            connection.executescript("""
              CREATE TABLE IF NOT EXISTS counters (
                day TEXT, caller TEXT, operation TEXT, collection TEXT,
                requests INTEGER NOT NULL DEFAULT 0, documents INTEGER NOT NULL DEFAULT 0,
                empty_queries INTEGER NOT NULL DEFAULT 0, retries INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day,caller,operation,collection));
              CREATE TABLE IF NOT EXISTS incidents (
                day TEXT, quota TEXT, first_at REAL, last_at REAL, occurrences INTEGER,
                metadata TEXT, retry_at REAL, PRIMARY KEY(day,quota));
              CREATE TABLE IF NOT EXISTS coverage (id INTEGER PRIMARY KEY, started REAL);
            """)
            connection.execute("INSERT OR IGNORE INTO coverage VALUES(1,?)", (time.time(),))
            yield connection
    finally:
        connection.close()


def describe(url, data=None, method=None):
    if urlsplit(url).hostname != "firestore.googleapis.com":
        return None
    tail = urlsplit(url).path.split("/documents", 1)[-1].strip("/")
    operation = tail.rsplit(":", 1)[1] if ":" in tail else None
    tail = tail.split(":", 1)[0]
    if tail.startswith("workspaces/"):
        tail = "/".join(tail.split("/")[2:])
    if operation is None:
        operation = "get" if len(tail.split("/")) > 1 else "list"
    collection = tail.split("/")[0].split(":")[0] or "-"
    if operation in ("runQuery", "runAggregationQuery"):
        try:
            body = json.loads(data or b"{}")
            query = body.get("structuredQuery") or body.get("structuredAggregationQuery", {}).get("structuredQuery", {})
            collection = query.get("from", [{}])[0].get("collectionId", "-")
        except (ValueError, TypeError, IndexError):
            collection = "-"
    return operation, collection


def record(operation, collection="-", *, documents=0, empty=0, retry=0,
           error=0, requests=1, caller=None, metadata=None, env=None, now=None):
    now = time.time() if now is None else now
    try:
        with database(env) as db:
            db.execute("""INSERT INTO counters VALUES(?,?,?,?,?,?,?,?,?)
              ON CONFLICT(day,caller,operation,collection) DO UPDATE SET
              requests=requests+excluded.requests, documents=documents+excluded.documents,
              empty_queries=empty_queries+excluded.empty_queries, retries=retries+excluded.retries,
              errors=errors+excluded.errors""",
                       (day(now), caller or _caller.get(), operation, collection,
                        requests, documents, empty, retry, error))
            if metadata and metadata.get("upstreamStatus") == 429:
                quota = metadata.get("quota", "unknown")
                safe = {key: value for key, value in metadata.items() if key in
                        ("upstreamStatus", "code", "quota", "retryAfterSeconds")}
                retry_at = next_reset(now) if quota == "daily" else now + metadata.get("retryAfterSeconds", 300)
                db.execute("""INSERT INTO incidents VALUES(?,?,?,?,?,?,?)
                  ON CONFLICT(day,quota) DO UPDATE SET last_at=excluded.last_at,
                  occurrences=occurrences+1, metadata=excluded.metadata,retry_at=excluded.retry_at""",
                           (day(now), quota, now, now, 1, json.dumps(safe), retry_at))
    except (OSError, sqlite3.Error):
        # Diagnostics must never prevent a send, a write, or a display read.
        pass


def response(url, reply, *, data=None, method=None, retry=0, env=None):
    info = describe(url, data, method)
    if info is None:
        return
    operation, collection = info
    documents = empty = 0
    if operation in ("get", "list", "runQuery", "batchGet"):
        if isinstance(reply, list):
            documents = sum("document" in row or "found" in row or "missing" in row for row in reply)
        elif isinstance(reply, dict):
            documents = len(reply.get("documents", [])) if operation == "list" else int("fields" in reply or "name" in reply)
        empty = int(documents == 0 and operation in ("list", "runQuery"))
        documents = max(1, documents)
    elif operation == "runAggregationQuery":
        # Minimum only: actual index-entry reads are unavailable in this reply.
        documents = 1
    record(operation, collection, documents=documents, empty=empty, retry=retry, env=env)


def blocked(env=None, now=None):
    now = time.time() if now is None else now
    try:
        if not path(env).is_file():
            return None
        with database(env) as db:
            row = db.execute("SELECT metadata,retry_at FROM incidents WHERE day=? AND quota='daily'", (day(now),)).fetchone()
            if row and row[1] > now:
                return dict(json.loads(row[0]), retryAfterSeconds=min(86400, max(0, row[1] - now)))
    except (OSError, sqlite3.Error, ValueError):
        pass
    return None


def report(env=None, now=None):
    now = time.time() if now is None else now
    rows, incidents, started = [], [], now
    try:
        with database(env) as db:
            db.row_factory = sqlite3.Row
            started = db.execute("SELECT started FROM coverage WHERE id=1").fetchone()[0]
            rows = [dict(row) for row in db.execute("SELECT * FROM counters WHERE day=? ORDER BY caller,operation,collection", (day(now),))]
            for row in db.execute("SELECT quota,first_at,last_at,occurrences,metadata,retry_at FROM incidents WHERE day=?", (day(now),)):
                item = dict(row)
                item["metadata"] = json.loads(item["metadata"])
                incidents.append(item)
    except (OSError, sqlite3.Error, ValueError):
        pass
    reads = sum(row["documents"] for row in rows)
    threshold = next((level for level in (90, 80, 60) if reads >= 50000 * level / 100), None)
    return {"day": day(now), "timezone": "America/Los_Angeles", "estimated": True,
            "estimatedReads": reads, "dailyLimit": 50000, "warningPercent": threshold,
            "nextResetAt": dt.datetime.fromtimestamp(next_reset(now), dt.timezone.utc).isoformat(),
            "partialDay": day(started) == day(now),
            "coverage": "bot requests only; excludes console registry reads and index-entry charges",
            "counters": rows, "incidents": incidents,
            "usageUrl": "https://console.firebase.google.com/"}
