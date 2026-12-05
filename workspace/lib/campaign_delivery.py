"""Durable occurrence plans and cross-process campaign pacing on each WA line.

Only the runner writes this private SQLite store. Display reads never create it.
Line locks cover dispatch, not sleeps or network reads used to choose a target.
An interrupted dispatch is uncertain and is never automatically submitted twice.
"""
from contextlib import contextmanager, closing
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import time
from zoneinfo import ZoneInfo

VERSION = 1
MODES = ("standard", "spread")
DISPLAY_ZONE = "Africa/Harare"
SEND_SECONDS = 12
SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
 occurrence TEXT PRIMARY KEY, campaign TEXT NOT NULL, entry_id TEXT NOT NULL,
 day TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS targets (
 occurrence TEXT NOT NULL, jid TEXT NOT NULL, position INTEGER NOT NULL,
 line TEXT NOT NULL, planned REAL NOT NULL, gap REAL NOT NULL, pause REAL NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', actual REAL, finished REAL,
 PRIMARY KEY(occurrence,jid));
CREATE TABLE IF NOT EXISTS lines (
 line TEXT PRIMARY KEY, next_at REAL NOT NULL DEFAULT 0,
 active_until REAL NOT NULL DEFAULT 0, remaining INTEGER NOT NULL DEFAULT 0,
 pause REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS attempts (
 id INTEGER PRIMARY KEY, occurrence TEXT NOT NULL, campaign TEXT NOT NULL,
 entry_id TEXT NOT NULL, day TEXT NOT NULL, jid TEXT NOT NULL, line TEXT NOT NULL,
 mode TEXT NOT NULL, paced INTEGER NOT NULL, planned REAL, actual REAL NOT NULL, finished REAL,
 outcome TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS attempts_occurrence ON attempts(occurrence);
"""


def stamp(seconds):
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def mode(doc):
    value = doc.get("deliveryMode", "standard")
    if value not in MODES:
        raise ValueError("deliveryMode must be standard or spread")
    return value


def worst_seconds(count):
    return 0 if count <= 0 else 900 + max(0, count - 1) * 60 + count * SEND_SECONDS


def window_seconds(count):
    return max(3600, 2 * worst_seconds(count))


def occurrence_id(slug, entry_id, day):
    return "%s:%s:%s" % (slug, entry_id, day)


def _entries(doc):
    import console_schedule_entries
    return console_schedule_entries.entries(doc)


def start_at(doc, entry_id, day):
    """Use the same displayed occurrence date as run-schedule-entry, including DST."""
    import console_schedule
    entry = _entries(doc).get(entry_id)
    if not entry or entry.get("deleted"):
        return None
    minute = console_schedule.occurrence(entry, day)
    if minute is None:
        return None
    return dt.datetime.combine(day, dt.time(), ZoneInfo(DISPLAY_ZONE)).timestamp() + minute * 60


def targets_for(membership, slug, day):
    import promo_membership
    from promo_broadcast import _parse_weekday
    daily, weekly = promo_membership.groups_for_promo(membership, slug)
    groups = membership.get("groups") or {}
    return {jid: (groups[jid].get("postingAccount") or groups[jid].get("account") or "default")
            for jid in dict.fromkeys(list(daily) + list(weekly))
            if jid in groups and (jid not in weekly or day.weekday() in {_parse_weekday(token) for token in weekly[jid]})}


def trial_lines(membership, switches):
    """Include alternate posting accounts so failover cannot bypass pacing."""
    active = {slug for slug, doc in (membership.get("promos") or {}).items()
              if doc.get("deliveryMode") == "spread" and switches.get(slug) and not doc.get("deleted")}
    result = set()
    for group in (membership.get("groups") or {}).values():
        if active.intersection(group.get("promos") or []):
            result.update(group.get("postingAccounts") or [group.get("account") or "default"])
    return result


def target_day(doc, entry_id, day):
    at = start_at(doc, entry_id, day)
    entry = _entries(doc).get(entry_id)
    return dt.datetime.fromtimestamp(at, ZoneInfo(entry["timezone"])).date() if at is not None else day


def forecast(slug, entry_id, day, membership, switches):
    """Pure preview/runtime policy. Include competing occurrences on shared lines.

    Competition is measured against nominal windows, rather than recursively
    extending overlapping recurring windows forever on an overloaded line.
    Runtime arbitration remains authoritative when config/routing changes.
    """
    docs = membership.get("promos") or {}
    doc = docs.get(slug, {})
    start = start_at(doc, entry_id, day)
    if start is None:
        return None
    targets = targets_for(membership, slug, target_day(doc, entry_id, day))
    own_counts = {line: list(targets.values()).count(line) for line in set(targets.values())}
    base = window_seconds(len(targets))
    counts = dict(own_counts)
    # Enough neighboring dates for any nominal window to cross midnight.
    maximum = max([base] + [window_seconds(len(targets_for(membership, key, day)))
                           for key in docs])
    radius = math.ceil(maximum / 86400)
    for other_slug, other_doc in docs.items():
        if other_doc.get("deleted") or not switches.get(other_slug):
            continue
        for offset in range(-radius, radius + 1):
            other_day = day + dt.timedelta(days=offset)
            for other_entry, entry in _entries(other_doc).items():
                if (other_slug, other_entry, other_day) == (slug, entry_id, day):
                    continue
                if entry.get("paused") or entry.get("deleted") or str(other_day) in entry.get("skipDates", []):
                    continue
                at = start_at(other_doc, other_entry, other_day)
                if at is None:
                    continue
                other_targets = targets_for(membership, other_slug, target_day(other_doc, other_entry, other_day))
                duration = window_seconds(len(other_targets)) if mode(other_doc) == "spread" else worst_seconds(len(other_targets))
                if at < start + base and start < at + duration:
                    for line in counts:
                        counts[line] += sum(value == line for value in other_targets.values())
    seconds = max([base] + [window_seconds(count) for count in counts.values()])
    return {"mode": "spread", "occurrence": occurrence_id(slug, entry_id, day),
            "startAt": stamp(start), "endAt": stamp(start + seconds),
            "windowSeconds": seconds, "lineWorkload": counts, "targets": targets}


def make_plan(slug, entry_id, day, membership, switches, targets=None):
    preview = forecast(slug, entry_id, day, membership, switches)
    if preview is None:
        raise ValueError("Spread delivery requires a scheduled occurrence")
    targets = preview.pop("targets") if targets is None else targets
    preview.pop("targets", None)
    start = dt.datetime.fromisoformat(preview["startAt"].replace("Z", "+00:00")).timestamp()
    duration = preview["windowSeconds"]
    rng = random.Random(hashlib.sha256(preview["occurrence"].encode()).digest())
    items = []
    for line in sorted(set(targets.values())):
        jids = sorted(jid for jid, account in targets.items() if account == line)
        rng.shuffle(jids)
        remaining = rng.randint(8, 15)
        elapsed, rows = 0, []
        for jid in jids:
            gap = rng.uniform(20, 60)
            remaining -= 1
            pause = rng.uniform(180, 480) if remaining == 0 else 0
            if not remaining:
                remaining = rng.randint(8, 15)
            rows.append({"jid": jid, "line": line, "offset": elapsed, "gap": gap, "pause": pause})
            elapsed += SEND_SECONDS + gap + pause
        used = rows[-1]["offset"] + SEND_SECONDS if rows else 0
        slack = max(0, duration - used)
        weights = [rng.uniform(0.5, 1.5) for _ in range(len(rows) + 1)]
        total, cumulative = sum(weights), 0
        for index, row in enumerate(rows):
            cumulative += weights[index]
            row["planned"] = start + row.pop("offset") + slack * cumulative / total
            items.append(row)
    items.sort(key=lambda row: (row["planned"], row["jid"]))
    return {**preview, "campaign": slug, "entryId": entry_id, "day": str(day), "items": items}


def timeout_seconds(slug, membership, switches, day=None):
    """Reconciler and audited mode changes use the same workload allowance."""
    import promo_broadcast
    doc = membership["promos"][slug]
    import promo_membership
    daily, weekly = promo_membership.groups_for_promo(membership, slug)
    count = len(daily) + len(weekly)
    ordinary = promo_broadcast.run_timeout_seconds(count)
    if mode(doc) != "spread":
        return ordinary
    day = day or dt.datetime.now(ZoneInfo(DISPLAY_ZONE)).date()
    windows = [forecast(slug, key, day + dt.timedelta(days=offset), membership, switches)
               for key in _entries(doc) for offset in range(8)]
    return max([ordinary] + [window["windowSeconds"] + 120 for window in windows if window])


class Store:
    def __init__(self, env=None, *, now=None, sleep=None):
        import operator_config
        scope = hashlib.sha256(operator_config.root_label(env).encode()).hexdigest()[:16]
        self.root = (Path(operator_config.state_dir(env)) / "runtime" / "campaign-delivery" / scope).absolute()
        self.path = self.root / "delivery.sqlite"
        self.now = now or time.time
        self.sleep = sleep or time.sleep

    @contextmanager
    def db(self, write=True):
        if write:
            self.root.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=30)
        else:
            connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)
        connection.row_factory = sqlite3.Row
        with closing(connection) as db:
            if write:
                db.executescript(SCHEMA)
            with db:
                yield db

    def plan(self, proposal):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM plans WHERE occurrence=?", (proposal["occurrence"],)).fetchone()
            if row:
                return json.loads(row[0])
            db.execute("INSERT INTO plans VALUES(?,?,?,?,?)", (proposal["occurrence"], proposal["campaign"],
                       proposal["entryId"], proposal["day"], json.dumps(proposal)))
            for position, item in enumerate(proposal["items"]):
                db.execute("INSERT INTO targets(occurrence,jid,position,line,planned,gap,pause) VALUES(?,?,?,?,?,?,?)",
                           (proposal["occurrence"], item["jid"], position, item["line"], item["planned"], item["gap"], item["pause"]))
            until = dt.datetime.fromisoformat(proposal["endAt"].replace("Z", "+00:00")).timestamp()
            for line in {row["line"] for row in proposal["items"]}:
                db.execute("INSERT INTO lines(line,active_until) VALUES(?,?) ON CONFLICT(line) DO UPDATE SET active_until=MAX(active_until,excluded.active_until)", (line, until))
            return proposal

    def saved(self, occurrence):
        if not self.path.exists():
            return None
        with self.db(write=False) as db:
            row = db.execute("SELECT body FROM plans WHERE occurrence=?", (occurrence,)).fetchone()
            return json.loads(row[0]) if row else None

    def ready_times(self):
        if not self.path.exists():
            return {}
        with self.db(write=False) as db:
            return {row["line"]: row["next_at"] for row in db.execute("SELECT line,next_at FROM lines")}

    def pending(self, plan):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM targets WHERE occurrence=? AND status IN ('pending','failed','skipped') ORDER BY planned,position", (plan["occurrence"],))]

    def finish_target(self, occurrence, jid, status):
        with self.db() as db:
            db.execute("UPDATE targets SET status=?,finished=? WHERE occurrence=? AND jid=? AND status='pending'", (status, self.now(), occurrence, jid))

    def finish_pending(self, occurrence, status="deferred"):
        with self.db() as db:
            db.execute("UPDATE targets SET status=?,finished=? WHERE occurrence=? AND status='pending'", (status, self.now(), occurrence))

    def wait_until(self, at, deadline=None):
        while self.now() < at:
            if deadline is not None and self.now() >= deadline:
                return False
            self.sleep(min(30, at - self.now(), max(0, deadline - self.now()) if deadline is not None else 30))
        return deadline is None or self.now() < deadline

    @contextmanager
    def turn(self, line, *, enforce=False, deadline=None, planned=0):
        """Serialize only one line; never hold SQLite transactions during I/O."""
        if not self.wait_until(planned, deadline):
            yield None
            return
        self.root.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(line.encode()).hexdigest()
        with (self.root / (name + ".lock")).open("a") as lock:
            while True:
                if deadline is not None and self.now() >= deadline:
                    yield None
                    return
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.sleep(1)
                    continue
                with self.db() as db:
                    row = db.execute("SELECT * FROM lines WHERE line=?", (line,)).fetchone()
                paced = enforce or bool(row and (row["active_until"] > self.now() or (row["active_until"] > 0 and row["next_at"] > self.now())))
                next_at = row["next_at"] if paced and row else 0
                if next_at <= self.now():
                    break
                fcntl.flock(lock, fcntl.LOCK_UN)
                if not self.wait_until(next_at, deadline):
                    yield None
                    return
            try:
                yield paced
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def begin_attempt(self, plan, jid, line, *, paced, planned=None, gap=None, pause=None):
        """Reserve spacing BEFORE dispatch, so a crash cannot erase a cooldown."""
        now = self.now()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if plan.get("mode") == "spread":
                changed = db.execute("UPDATE targets SET status='uncertain',actual=?,line=? WHERE occurrence=? AND jid=? AND status IN ('pending','failed','skipped')", (now, line, plan["occurrence"], jid)).rowcount
                if not changed:
                    return None
            rng = random.SystemRandom()
            row = db.execute("SELECT * FROM lines WHERE line=?", (line,)).fetchone()
            remaining = row["remaining"] if row else 0
            remaining = remaining or rng.randint(8, 15)
            remaining -= 1
            # Planned gaps and pauses are persisted; the line-wide counter also
            # counts other campaigns that interleave with this occurrence.
            gap = gap if gap is not None else rng.uniform(20, 60)
            pause = pause or 0
            if paced and remaining == 0:
                pause = max(pause, rng.uniform(180, 480))
            pause = pause if paced else 0
            delay = gap + pause
            db.execute("INSERT INTO lines(line,next_at,remaining,pause) VALUES(?,?,?,?) ON CONFLICT(line) DO UPDATE SET next_at=excluded.next_at,remaining=excluded.remaining,pause=excluded.pause", (line, now + SEND_SECONDS + delay, remaining, delay))
            return db.execute("INSERT INTO attempts(occurrence,campaign,entry_id,day,jid,line,mode,paced,planned,actual,outcome) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (plan["occurrence"], plan["campaign"], plan["entryId"], plan["day"], jid, line, plan.get("mode", "standard"), int(paced), planned, now, "uncertain")).lastrowid

    def complete_attempt(self, attempt, outcome):
        now = self.now()
        with self.db() as db:
            row = db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
            db.execute("UPDATE attempts SET outcome=?,finished=? WHERE id=?", (outcome, now, attempt))
            db.execute("UPDATE targets SET status=?,finished=? WHERE occurrence=? AND jid=?", (outcome, now, row["occurrence"], row["jid"]))
            db.execute("UPDATE lines SET next_at=MAX(next_at,?+pause) WHERE line=?", (now, row["line"]))

    def report(self, proposal):
        """Read-only projection shared by both legacy and indexed display APIs."""
        plan, rows, competing, line_ready = proposal, None, [], {}
        if self.path.exists():
            with self.db(write=False) as db:
                line_ready = {row["line"]: row["next_at"] for row in db.execute("SELECT line,next_at FROM lines")}
                competing = [dict(row) for row in db.execute("SELECT targets.*,plans.body AS plan_body FROM targets JOIN plans USING(occurrence) WHERE targets.occurrence != ? AND status='pending'", (proposal["occurrence"],))
                             if dt.datetime.fromisoformat(json.loads(row["plan_body"])["endAt"].replace("Z", "+00:00")).timestamp() > self.now()]
                saved = db.execute("SELECT body FROM plans WHERE occurrence=?", (proposal["occurrence"],)).fetchone()
                if saved:
                    plan = json.loads(saved[0])
                    rows = [dict(row) for row in db.execute("SELECT * FROM targets WHERE occurrence=?", (plan["occurrence"],))]
        rows = rows if rows is not None else [dict(row, status="pending") for row in plan["items"]]
        deadline = dt.datetime.fromisoformat(plan["endAt"].replace("Z", "+00:00")).timestamp()
        pending = sum(row["status"] == "pending" and self.now() < deadline for row in rows)
        deferred = sum(row["status"] == "deferred" or (row["status"] == "pending" and self.now() >= deadline) for row in rows)
        finish = {}
        for line in {row["line"] for row in rows}:
            ready = max(self.now(), line_ready.get(line, 0))
            last = 0
            queue = sorted([row for row in (rows if self.now() < deadline else []) + competing if row["line"] == line and row["status"] == "pending"], key=lambda row: row["planned"])
            for row in queue:
                actual = max(ready, row["planned"])
                ready = actual + SEND_SECONDS + row["gap"] + row["pause"]
                if row in rows:
                    last = max(last, actual + SEND_SECONDS)
            completed = [row.get("finished") or row["planned"] + SEND_SECONDS for row in rows if row["line"] == line and (row["status"] != "pending" or self.now() >= deadline)]
            finish[line] = stamp(max([last] + completed))
        return {key: plan[key] for key in ("mode", "occurrence", "startAt", "endAt", "windowSeconds", "lineWorkload")} | {
            "estimatedFinishByLine": finish, "pendingCount": pending, "deferredCount": deferred,
            "uncertainCount": sum(row["status"] == "uncertain" for row in rows),
            "insufficientCapacity": any(dt.datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() > deadline for at in finish.values()) or deferred > 0,
        }

    def comparison(self, since, until):
        """Aggregate one baseline/trial period without publishing group IDs or copy."""
        if not self.path.exists():
            return {"from": stamp(since), "to": stamp(until), "deferredCount": 0, "rows": [], "lineTotals": []}
        with self.db(write=False) as db:
            attempts = [dict(row) for row in db.execute("SELECT * FROM attempts WHERE actual>=? AND actual<? ORDER BY actual", (since, until))]
            deferred = db.execute("SELECT COUNT(*) FROM targets WHERE status='deferred' AND finished>=? AND finished<?", (since, until)).fetchone()[0]
            for row in db.execute("SELECT plans.body,COUNT(*) FROM targets JOIN plans USING(occurrence) WHERE status='pending' GROUP BY plans.occurrence"):
                deadline = dt.datetime.fromisoformat(json.loads(row[0])["endAt"].replace("Z", "+00:00")).timestamp()
                if since <= deadline < until and deadline <= self.now():
                    deferred += row[1]
        buckets = {}
        for row in attempts:
            buckets.setdefault((row["line"], row["mode"], bool(row["paced"])), []).append(row)
            buckets.setdefault((row["line"], "all", False), []).append(row)
        summaries = []
        for (line, delivery_mode, paced), rows in sorted(buckets.items()):
            gaps = [b["actual"] - a["actual"] for a, b in zip(rows, rows[1:])]
            stretch_start, stretch_end, longest = rows[0]["actual"], rows[0]["actual"], 0
            for row in rows:
                if row["actual"] - stretch_end >= 180:
                    longest = max(longest, stretch_end - stretch_start)
                    stretch_start = row["actual"]
                stretch_end = row["finished"] or row["actual"]
            occurrences = {}
            for row in rows:
                occurrences.setdefault(row["occurrence"], []).append(row["actual"])
            summaries.append({"line": line, "mode": delivery_mode, "paced": paced, "attempts": len(rows),
                "confirmed": sum(row["outcome"] == "confirmed" for row in rows),
                "queued": sum(row["outcome"] == "queued" for row in rows),
                "uncertain": sum(row["outcome"] == "uncertain" for row in rows),
                "failed": sum(row["outcome"] == "failed" for row in rows),
                "skipped": sum(row["outcome"] == "skipped" for row in rows),
                "firstAt": stamp(rows[0]["actual"]), "lastAt": stamp(rows[-1]["actual"]),
                "deliverySpreadSeconds": rows[-1]["actual"] - rows[0]["actual"],
                "meanOccurrenceSpreadSeconds": sum(max(times) - min(times) for times in occurrences.values()) / len(occurrences),
                "minimumGapSeconds": min(gaps) if gaps else None,
                "longestContinuousSeconds": max(longest, stretch_end - stretch_start),
                "meanLatenessSeconds": sum(max(0, row["actual"] - row["planned"]) for row in rows if row["planned"] is not None) / len(rows)})
        return {"from": stamp(since), "to": stamp(until), "deferredCount": deferred,
                "rows": [row for row in summaries if row["mode"] != "all"],
                "lineTotals": [{key: value for key, value in row.items() if key not in ("mode", "paced")}
                               for row in summaries if row["mode"] == "all"]}


def read_fields(slug, entry_id, day, membership, switches, env=None):
    selected_mode = mode((membership.get("promos") or {}).get(slug, {}))
    store = Store(env)
    saved = store.saved(occurrence_id(slug, entry_id, day))
    if saved:
        return {"deliveryMode": selected_mode, "delivery": store.report(saved)}
    if selected_mode != "spread":
        return {"deliveryMode": "standard"}
    return {"deliveryMode": "spread", "delivery": store.report(make_plan(slug, entry_id, day, membership, switches))}
