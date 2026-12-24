"""Data-defined campaigns: validated atomic creation and recoverable cron setup.

The gateway API owns writes. Runs use only the read key and existing broadcast
engine. Files, job names, object keys and command argv are generated here, never
accepted as executable input from the console.
"""
import concurrent.futures
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import ad_assets
import group_cleanup
import operator_config as config
import operator_writer as writer
import promo_config
import promo_membership

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
JOB_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MAX_REQUEST = 60 * 1024


def need(condition, message):
    if not condition:
        raise writer.WriteRefused(message)


def valid_days(days):
    return (isinstance(days, list) and 0 < len(days) <= 7
            and all(type(day) is int and 0 <= day <= 6 for day in days)
            and len(set(days)) == len(days))


def job_name(slug, campaign=None):
    """The gateway cron job, and the ``runtime/cron-state`` directory, a campaign
    runs under.

    A campaign created in the console gets ``console-<slug>-promo``. One that
    was converted from a script in this repository keeps the name it always had,
    recorded as ``jobName``, so the conversion edits its existing job in place
    and the run finds the same sent-today state and caption-rotation counters."""
    name = (campaign or {}).get("jobName")
    return name if isinstance(name, str) and JOB_NAME.fullmatch(name) else "console-%s-promo" % slug


def state_directory(slug, campaign=None):
    """Where a campaign's run keeps ``state.json``.

    A converted campaign's state is where its script always kept it, at
    ``runtime/cron-state/<jobName>`` under the state root, so its first run from
    here sees today's sends and never repeats one. A console-created campaign
    keeps the location it was first given, below the Firestore tier: moving it
    now would hide the day's sends from the very next run."""
    name = job_name(slug, campaign)
    if (campaign or {}).get("jobName") == name:
        return Path(group_cleanup.cron_state_dir()) / name
    return Path(config.state_dir()) / "runtime" / "cron-state" / name


def validate_definition(slug, data, env=None):
    """The rules for a campaign's own fields, whoever is saving them: the
    console's create request, or the one-off conversion of a repository
    campaign (``deploy/migrate-campaigns-to-firestore.py``)."""
    need(isinstance(data.get("name"), str) and 0 < len(data["name"].strip()) <= 120, "enter a campaign name (at most 120 characters)")
    need(type(data.get("enabled")) is bool, "enabled must be boolean")
    need(type(data.get("trackClicks", True)) is bool, "trackClicks must be boolean")
    import campaign_delivery
    try:
        campaign_delivery.mode(data)
    except ValueError as ex:
        raise writer.WriteRefused(str(ex))
    captions = data.get("captions")
    need(isinstance(captions, list) and captions and all(isinstance(text, str) and text.strip() for text in captions), "keep at least one nonblank caption")
    # A campaign may be created with no schedule at all: it exists, it has copy,
    # pictures and groups, and it posts nothing until the console's timeline
    # gives it a run. Such a campaign is stored with an empty ``scheduleEntries``
    # map and no ``schedule`` key, so no reader has to invent a time for it --
    # see ``console_schedule.definition``.
    schedule = data.get("schedule")
    if schedule is not None:
        need(isinstance(schedule, dict) and not set(schedule) - {"time", "timezone", "weekdays"}, "invalid schedule")
        need(isinstance(schedule.get("time"), str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", schedule["time"]), "invalid posting time")
        # Every campaign firing at :00 makes the account's day perfectly periodic.
        need(not schedule["time"].endswith(":00"), "choose a posting time that is not on the hour")
        need(valid_days(schedule.get("weekdays")), "choose campaign weekdays")
        try:
            ZoneInfo(schedule.get("timezone", ""))
        except (ValueError, KeyError, TypeError):
            raise writer.WriteRefused("invalid timezone")
    images = data.get("images")
    # None is allowed: a campaign without pictures posts its caption as text.
    need(isinstance(images, list) and len(images) <= 20, "choose at most 20 pictures")
    filenames, keys = set(), set()
    for index, image in enumerate(images):
        need(isinstance(image, dict) and set(image) == {"filename", "key", "sha256", "bytes", "contentType"}, "invalid picture metadata")
        need(isinstance(image.get("filename"), str) and ad_assets.FILENAME_RE.fullmatch(image["filename"]), "invalid picture filename")
        try:
            ad_assets._entry("%s-%s" % (slug, index + 1), image_entry(slug, image, index))
        except (ValueError, TypeError):
            raise writer.WriteRefused("invalid JPEG/PNG picture metadata (maximum 6 MiB)")
        try:
            prefix = ad_assets.key_prefix(env)
        except ad_assets.AssetsUnavailable as ex:
            raise writer.WriteRefused(str(ex))
        need(image["key"].startswith("%s%s/" % (prefix, slug)), "picture belongs to a different campaign")
        need(image["filename"] not in filenames and image["key"] not in keys, "duplicate picture or filename")
        filenames.add(image["filename"])
        keys.add(image["key"])
    # No ceiling: the stored timeout follows the group count (see
    # sync_run_timeouts), so a big campaign's is well past the old two hours.
    import promo_broadcast
    timeout = data.get("timeoutSeconds", promo_broadcast.RUN_TIMEOUT_FLOOR_SECONDS)
    need(type(timeout) is int and timeout >= 60, "timeout must be a whole number of seconds, at least 60")
    phone = r"\+[1-9][0-9]{6,14}"
    need(isinstance(data.get("failureAlertTo", ""), str), "invalid failure alert number")
    if data.get("failureAlertTo"):
        need(re.fullmatch(phone, data["failureAlertTo"]), "use an international failure alert number")
    validate_tracking(data.get("tracking", {}))
    return data


def validate_tracking(tracking):
    """Validate reference-link settings on creation and operator edits."""
    need(isinstance(tracking, dict) and not set(tracking) - {"prefix", "label", "number", "prefill", "link_line"}, "invalid tracking settings")
    if tracking:
        need(isinstance(tracking.get("prefix"), str) and re.fullmatch(r"[A-Za-z0-9-]{1,64}", tracking["prefix"]), "tracking requires a ref prefix")
        need(all(isinstance(value, str) and len(value) <= 1000 for value in tracking.values()), "invalid tracking text")
        if tracking.get("number"):
            need(re.fullmatch(r"\+[1-9][0-9]{6,14}", tracking["number"]), "use an international contact number")


def validate(data, env=None):
    need(isinstance(data, dict), "campaign must be an object")
    allowed = {"requestId", "slug", "name", "enabled", "captions", "images", "schedule", "groups",
               "tracking", "trackClicks", "deliveryMode", "comment", "weeklyComment", "timeoutSeconds", "failureAlertTo", "actor"}
    need(not set(data) - allowed, "campaign has unexpected fields")
    need(len(json.dumps(data).encode()) <= MAX_REQUEST, "campaign configuration exceeds 60 KiB")
    need(isinstance(data.get("requestId"), str) and re.fullmatch(r"[a-f0-9-]{36}", data["requestId"]), "invalid request ID")
    need(isinstance(data.get("slug"), str) and SLUG.fullmatch(data["slug"]) and data["slug"] != "new", "invalid or reserved campaign ID")
    validate_definition(data["slug"], data, env)
    schedule = data.get("schedule")
    groups = data.get("groups")
    # No upper bound: a campaign's run is given as long as its groups need (see
    # sync_run_timeouts). The request size cap above still bounds one request.
    # None is allowed: groups can be added from the campaign's page later, and a
    # run with nothing to post to sends nothing.
    need(isinstance(groups, list), "groups must be a list")
    seen = set()
    for group in groups:
        need(isinstance(group, dict) and not set(group) - {"jid", "weekdays", "paused"}, "invalid group assignment")
        jid = group.get("jid")
        need(isinstance(jid, str) and re.fullmatch(r"[0-9-]+@g\.us", jid) and jid not in seen, "invalid or duplicate group ID")
        seen.add(jid)
        need(type(group.get("paused", False)) is bool, "group pause must be boolean")
        if "weekdays" in group:
            # With no campaign schedule there are no campaign weekdays for a
            # restriction to be a subset of, so there is nothing to restrict yet.
            need(schedule is not None, "a campaign with no schedule cannot restrict a group to weekdays")
            need(valid_days(group["weekdays"]) and set(group["weekdays"]) <= set(schedule["weekdays"]), "group weekdays must be a nonempty subset of campaign weekdays")
    for key in ("comment", "weeklyComment"):
        need(isinstance(data.get(key, ""), str) and len(data.get(key, "")) <= 2000, "notes must be at most 2000 characters")
    need(isinstance(data.get("actor", ""), str) and len(data.get("actor", "")) <= 200, "invalid actor")
    return data


def image_entry(slug, image, index):
    return {"campaign": slug, "filename": image["filename"], "key": image["key"],
            "sha256": image["sha256"], "bytes": image["bytes"], "content_type": image["contentType"],
            "rank": (index + 1) * 10, "enabled": True, "comment": None}


def images_from_assets(entries):
    """A campaign's ``images`` list from its enabled asset-index entries, in
    rotation order: :func:`image_entry` read backwards. The index stays the
    place a picture is uploaded to; this is what a run actually attaches."""
    return [{"filename": entry["filename"], "key": entry["key"], "sha256": entry["sha256"],
             "bytes": entry["bytes"], "contentType": entry["content_type"]}
            for entry in entries if entry.get("enabled", True)]


def image_url(image, env=None):
    """Require a configured URL so a write can verify the picture's bytes."""
    url = ad_assets.public_url(image, env)
    need(url is not None, "the bot asset origin is not configured")
    return url


def verify_image(image, env=None, opener=None):
    """Bounded download from the configured asset origin, never a supplied URL."""
    opener = opener or urllib.request.urlopen
    request = urllib.request.Request(image_url(image, env), headers={"User-Agent": ad_assets.USER_AGENT})
    try:
        with opener(request, timeout=20) as response:
            body = response.read(ad_assets.MAX_BYTES + 1)
    except (OSError, urllib.error.URLError) as ex:
        raise writer.WriteRefused("picture could not be verified; retry the upload", status=503) from ex
    magic = b"\x89PNG\r\n\x1a\n" if image["contentType"] == "image/png" else b"\xff\xd8\xff"
    need(body.startswith(magic) and len(body) == image["bytes"] and hashlib.sha256(body).hexdigest() == image["sha256"], "picture content, size or checksum does not match its upload")


class Store:
    """Firestore REST transaction; retries never reapply a different payload.

    Read and commit use a single snapshot. The native transaction prevents lost
    group edits and duplicate campaign/operation creates across API instances.
    """
    def __init__(self, env=None, *, opener=None, signer=None, now=None, sleep=None):
        self.opener = opener or urllib.request.urlopen
        self.signer = signer or config.node_signer
        self.now = now or time.time
        self.sleep = sleep or time.sleep
        self.env = os.environ if env is None else env
        creds = config.credentials(self.env)
        need(creds is not None, "Firestore write credentials are unavailable")
        self.project = creds["project_id"]
        self.base = config.documents_root(self.project, self.env)
        self.url = config.API_ROOT + "/" + self.base
        self.database_url = config.API_ROOT + "/" + config.database_documents(self.project)
        self.token = config.access_token(creds, config.token_cache_path(config.state_dir(self.env)),
                                         opener=self.opener, signer=self.signer, now=self.now, sleep=self.sleep)
        self.transaction = None

    def request(self, suffix, body=None, missing=False):
        # Reads and queries hang off the workspace; transactions and commits are
        # database-wide calls whose document names already carry the workspace.
        url = (self.database_url if suffix in config.DATABASE_CALLS else self.url) + suffix
        return config._request(url, data=None if body is None else json.dumps(body).encode(),
                               method="GET" if body is None else "POST", missing_ok=missing,
                               headers=dict(config._auth(self.token), **{"Content-Type": "application/json"}),
                               opener=self.opener, sleep=self.sleep, usage_env=self.env)

    def begin(self):
        self.transaction = self.request(":beginTransaction", {})["transaction"]

    def rollback(self):
        if self.transaction:
            try:
                self.request(":rollback", {"transaction": self.transaction})
            except config.ConfigUnavailable:
                pass
            self.transaction = None

    def query(self):
        return "?" + urllib.parse.urlencode({"transaction": self.transaction}) if self.transaction else ""

    def get(self, collection, doc_id):
        row = self.request("/%s/%s%s" % (collection, urllib.parse.quote(doc_id, safe=""), self.query()), missing=True)
        return config.decode_fields(row.get("fields", {})) if row else None

    def list(self, collection, where=None):
        if where is not None:
            body = {"structuredQuery": {"from": [{"collectionId": collection}], "where": where}}
            if self.transaction:
                body["transaction"] = self.transaction
            return [(config.doc_id_of(row["document"]["name"]), row["document"].get("fields") or {})
                    for row in self.request(":runQuery", body) if "document" in row]
        page, rows = None, []
        while True:
            query = {"pageSize": 1000}
            if self.transaction:
                query["transaction"] = self.transaction
            if page:
                query["pageToken"] = page
            result = self.request("/%s?%s" % (collection, urllib.parse.urlencode(query)))
            rows.extend((config.doc_id_of(row["name"]), row.get("fields", {})) for row in result.get("documents", []))
            page = result.get("nextPageToken")
            if not page:
                return rows

    def commit(self, docs):
        writes = []
        for collection, doc_id, fields, exists in docs:
            write = {"update": {"name": "%s/%s/%s" % (self.base, collection, doc_id), "fields": config.encode_fields(fields)}}
            if exists is not None:
                write["currentDocument"] = {"exists": exists}
            writes.append(write)
        body = {"writes": writes}
        if self.transaction:
            body["transaction"] = self.transaction
        self.request(":commit", body)
        self.transaction = None


def payload_digest(data):
    return hashlib.sha256(json.dumps({key: value for key, value in data.items() if key != "actor"}, sort_keys=True).encode()).hexdigest()


def create(data, store, env=None, verify=verify_image, reconcile=None):
    env = os.environ if env is None else env
    need(ad_assets.base_url(env) is not None, "campaign creation requires R2 assets")
    validate(data, env)
    slug = data["slug"]
    digest = payload_digest(data)
    # Check before downloading again on retry, then recheck within transaction.
    operation = store.get("campaign_creations", data["requestId"])
    if operation:
        need(operation.get("digest") == digest, "this request ID already saved different campaign settings; open the saved campaign")
        return finish(slug, store, reconcile)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda image: verify(image, env), data["images"]))
    store.begin()
    try:
        operation = store.get("campaign_creations", data["requestId"])
        if operation:
            need(operation.get("digest") == digest, "creation request has changed")
            store.rollback()
            return finish(slug, store, reconcile)
        settings = store.get("settings", config.SETTINGS_DOC)
        raw = {"settings": [] if settings is None else [(config.SETTINGS_DOC, config.encode_fields(settings))],
               "lines": store.list("lines"), "campaigns": store.list("campaigns"), "groups": []}
        for selection in data["groups"]:
            try:
                group = store.get("groups", selection["jid"])
            except ValueError as exc:
                raise writer.WriteRefused("a selected group cannot be read", status=409) from exc
            if group is not None:
                raw["groups"].append((selection["jid"], config.encode_fields(group)))
        need(slug not in dict(raw["campaigns"]), "a campaign with this ID already exists; choose a different name")
        # No schedule means no runs: an empty ``scheduleEntries`` map rather
        # than a ``schedule`` key. ``_reconcile_one`` already routes a document
        # carrying that key to the entry reconciler, which registers no gateway
        # job for an empty map -- exactly what an unscheduled campaign wants.
        timing = {"schedule": data["schedule"]} if data.get("schedule") is not None else {"scheduleEntries": {}}
        campaign = {"kind": "console", "name": data["name"].strip(), "enabled": data["enabled"],
                    "captions": data["captions"], **timing, "tracking": data.get("tracking", {}), "deliveryMode": data.get("deliveryMode", "standard"), "trackClicks": data.get("trackClicks", True),
                    "comment": data.get("comment", ""), "weekly_comment": data.get("weeklyComment", ""),
                    # Derived from the groups, never the form: an older console
                    # still sends its own figure, and it is not what the run needs.
                    "timeoutSeconds": run_timeout(sum(1 for selection in data["groups"] if not selection.get("paused"))),
                    "failureAlertTo": data.get("failureAlertTo", ""),
                    "images": data["images"], "scheduleStatus": "pending",
                    "rank": writer.next_rank(writer._decoded(raw, "campaigns"))}
        raw["campaigns"].append((slug, config.encode_fields(campaign)))
        group_docs = dict(writer._decoded(raw, "groups"))
        import group_roster
        saved_membership, _, _ = config.assemble(raw)
        roster, _ = group_roster.resolve(saved_membership, env)
        docs = [("campaigns", slug, campaign, False)]
        for selection in data["groups"]:
            jid = selection["jid"]
            effective = roster["groups"].get(jid)
            need(effective is not None and promo_membership.is_active(effective), "%s is no longer an active discovered group" % jid)
            __import__("line_deletion").check_group(raw, effective, jid)
            group = copy.deepcopy(group_docs.get(jid) or {})
            group["promos"] = list(dict.fromkeys(list(group.get("promos") or []) + [slug]))
            if selection.get("paused"):
                group["paused_promos"] = list(dict.fromkeys(list(group.get("paused_promos") or []) + [slug]))
            # With no campaign schedule every day is unrestricted: the runs that
            # decide the posting days do not exist yet, and `validate` has
            # already refused a per-group restriction in that case.
            restriction = selection.get("weekdays", (data.get("schedule") or {}).get("weekdays", list(range(7))))
            if set(restriction) != set(range(7)):
                group.setdefault("weekly", {})[slug] = [DAYS[day] for day in sorted(restriction)]
            raw["groups"] = [(key, fields) for key, fields in raw["groups"] if key != jid] + [(jid, config.encode_fields(group))]
            docs.append(("groups", jid, group, jid in group_docs))
            group_audit_id, group_audit = writer.audit_document(data.get("actor"), "groups", jid, group_docs.get(jid), group)
            docs.append(("audit", group_audit_id, group_audit, False))
        membership, enabled, undecodable = config.assemble(raw)
        _, report = config.quarantine(membership, undecodable)
        need(not any(selection["jid"] in report.get("quarantined", {}) for selection in data["groups"]), "a group assignment failed the bot validator")
        if campaign.get("deliveryMode") == "spread":
            import campaign_delivery
            campaign["timeoutSeconds"] = campaign_delivery.timeout_seconds(slug, membership, enabled)
        audit_id, audit = writer.audit_document(data.get("actor"), "campaigns", slug, None, campaign)
        audit["assignments"] = data["groups"]
        docs.extend(("assets", "%s-%d" % (slug, index + 1), image_entry(slug, image, index), False) for index, image in enumerate(data["images"]))
        docs.extend([("audit", audit_id, audit, False), ("campaign_creations", data["requestId"], {"slug": slug, "digest": digest}, False)])
        latest, _ = group_roster.resolve(saved_membership, env)
        need(all(selection["jid"] in latest["groups"] for selection in data["groups"]), "a selected group is no longer discovered")
        store.commit(docs)
    finally:
        store.rollback()
    return finish(slug, store, reconcile)


def finish(slug, store, reconcile):
    need(not (store.get("campaigns", slug) or {}).get("deleted"), "this campaign has been deleted")
    try:
        if reconcile is None:
            reconcile_one(slug, store)
        else:
            reconcile(slug, store)
        return {"slug": slug, "scheduling": "ready"}
    except Exception:
        return {"slug": slug, "scheduling": "pending", "warning": "Campaign saved. The gateway schedule is not verified yet; the bot will retry automatically."}


def cron_expression(schedule):
    hour, minute = (int(part) for part in schedule["time"].split(":"))
    days = "*" if len(schedule["weekdays"]) == 7 else ",".join(str((day + 1) % 7) for day in sorted(schedule["weekdays"]))
    return "%s %s * * %s" % (minute, hour, days)


# What each cron subcommand accepts. openclaw registers --enable/--disable and
# the whole --failure-alert family on edit only, and add takes --disabled in
# their place, so one flag list shared between the two fails the call outright.
# A failed call is only counted as pending, so the mistake would otherwise show
# up as a job that is never created rather than as an error anyone reads.
CRON_OPTIONS = {
    "add": {"--command-argv", "--command-cwd", "--cron", "--disabled", "--exact", "--json",
            "--name", "--no-deliver", "--session", "--timeout-seconds", "--tz"},
    "edit": {"--command-argv", "--command-cwd", "--cron", "--disable", "--enable", "--exact",
             "--failure-alert", "--failure-alert-after", "--failure-alert-channel",
             "--failure-alert-cooldown", "--failure-alert-to", "--name", "--no-deliver",
             "--session", "--timeout-seconds", "--tz"},
    "list": {"--all", "--json"},
    "rm": set(),
}


def unsupported(arguments):
    """The options this cron subcommand does not take, in the order shown."""
    if arguments[0] not in CRON_OPTIONS:
        return ["cron " + arguments[0]]
    return [argument for argument in arguments[1:]
            if argument.startswith("--") and argument not in CRON_OPTIONS[arguments[0]]]


def gateway(arguments):
    refused = unsupported(arguments)
    need(not refused, "openclaw cron %s does not take %s" % (arguments[0], ", ".join(refused)))
    environment = dict(os.environ)
    environment.pop("OPENCLAW_HOME", None)
    environment["OPENCLAW_GATEWAY_TOKEN"] = environment.get("GATEWAY_AUTH_TOKEN", "")
    done = subprocess.run(["openclaw", "cron"] + arguments, capture_output=True, text=True, env=environment, timeout=20, check=True)
    return json.loads(done.stdout or "{}") if arguments[0] in ("list", "add") else {}


class GatewaySnapshot:
    """Share a gateway inventory inside a pass; every mutation invalidates it."""
    def __init__(self, call=None):
        self.call = call or gateway
        self.jobs = None

    def __call__(self, args):
        if args == ["list", "--all", "--json"]:
            if self.jobs is None:
                self.jobs = self.call(args)
            return self.jobs
        self.jobs = None
        return self.call(args)


def reconcile_one(slug, store, call=None, doc=None):
    import fcntl
    directory = Path(config.state_dir()) / "runtime"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "console-campaign-scheduler.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _reconcile_one(slug, store, call or gateway, doc=doc)


def _reconcile_one(slug, store, call, doc=None):
    campaign = store.get("campaigns", slug) if doc is None else doc
    if not campaign or campaign.get("kind") != "console":
        return
    if "scheduleEntries" in campaign:
        import console_schedule_entries
        if doc is not None and not console_schedule_entries.jobs_match(slug, campaign, call(["list", "--all", "--json"]).get("jobs", [])):
            # A streamed/listed candidate is only a hint. Recheck live before
            # any scheduler mutation, including when a deletion raced the scan.
            campaign = store.get("campaigns", slug)
            if not campaign or campaign.get("deleted"):
                return
        return console_schedule_entries.reconcile(slug, store, call=call, doc=campaign)
    name = job_name(slug, campaign)
    expression = cron_expression(campaign["schedule"])
    jobs = call(["list", "--all", "--json"]).get("jobs", [])
    matching = [job for job in jobs if job.get("name") == name]
    need(len(matching) <= 1, "duplicate gateway jobs require operator review")
    runner = str(Path(__file__).resolve().parents[1] / "bin" / "run-console-campaign")
    argv = json.dumps(["python3", runner, slug])
    flags = ["--name", name, "--cron", expression, "--tz", campaign["schedule"]["timezone"], "--exact",
             "--session", "isolated", "--command-argv", argv, "--command-cwd", str(Path(runner).parents[1]),
             "--timeout-seconds", str(campaign["timeoutSeconds"]), "--no-deliver"]
    def matches(job):
        return (job.get("enabled") == campaign["enabled"]
                and job.get("schedule", {}).get("expr") == expression
                and job.get("schedule", {}).get("tz") == campaign["schedule"]["timezone"]
                and job.get("payload", {}).get("timeoutSeconds") == campaign["timeoutSeconds"]
                and job.get("payload", {}).get("argv") == json.loads(argv)
                and job.get("payload", {}).get("cwd") == str(Path(runner).parents[1])
                and (not campaign.get("failureAlertTo") or job.get("failureAlert", {}).get("to") == campaign["failureAlertTo"]))
    if matching and matches(matching[0]):
        if campaign.get("scheduleStatus") != "ready":
            mark_status(slug, store, "ready")
        return
    if matching:
        identifier = matching[0]["id"]
        call(["edit", identifier] + flags + (["--enable"] if campaign["enabled"] else ["--disable"]))
    else:
        # Disabled first: no job may race an incomplete creation/reconciliation.
        call(["add"] + flags + ["--disabled", "--json"])
        jobs = call(["list", "--all", "--json"]).get("jobs", [])
        found = [job for job in jobs if job.get("name") == name]
        need(len(found) == 1, "new gateway job was not found uniquely")
        identifier = found[0]["id"]
    if campaign.get("failureAlertTo"):
        call(["edit", identifier, "--failure-alert", "--failure-alert-after", "1", "--failure-alert-channel", "whatsapp",
              "--failure-alert-to", campaign["failureAlertTo"], "--failure-alert-cooldown", "1h"])
    if not matching and campaign["enabled"]:
        call(["edit", identifier, "--enable"])
    verified = [job for job in call(["list", "--all", "--json"]).get("jobs", []) if job.get("name") == name]
    need(len(verified) == 1, "gateway job is not unique")
    job = verified[0]
    need(matches(job), "gateway schedule did not match saved campaign")
    mark_status(slug, store, "ready")


def mark_status(slug, store, status):
    # A field mask avoids overwriting caption/switch edits during reconciliation.
    import console_config
    current = store.get("campaigns", slug)
    if not current or current.get("scheduleStatus") == status:
        return False
    # Invalidate only when reconciliation actually writes, not every minute.
    with console_config.mutation():
        store.request(":commit", {"writes": [{"update": {"name": "%s/campaigns/%s" % (store.base, slug),
                       "fields": config.encode_fields({"scheduleStatus": status})}, "updateMask": {"fieldPaths": ["scheduleStatus"]},
                       "currentDocument": {"exists": True}}]})
    return True


def set_images(project, token, slug, images, *, opener=None, sleep=None, env=None):
    """Replace one campaign's ``images`` and nothing else.

    A field mask for the reason :func:`mark_status` uses one: the caller read
    the document a moment ago, and a whole-document write would undo a caption
    or switch edit, or a schedule status, that landed in between."""
    base = config.documents_root(project, env)
    body = {"writes": [{"update": {"name": "%s/campaigns/%s" % (base, slug),
                                   "fields": config.encode_fields({"images": images})},
                        "updateMask": {"fieldPaths": ["images"]},
                        "currentDocument": {"exists": True}}]}
    config._request("%s/%s:commit" % (config.API_ROOT, config.database_documents(project)), data=json.dumps(body).encode(),
                    method="POST", headers=dict(config._auth(token), **{"Content-Type": "application/json"}),
                    opener=opener or urllib.request.urlopen, sleep=sleep or time.sleep)


def reason(ex):
    # Our own refusals are safe to repeat; anything else may carry output.
    return str(ex) if isinstance(ex, writer.WriteRefused) else type(ex).__name__


def run_timeout(count):
    """The job timeout a campaign posting to ``count`` groups is given."""
    import promo_broadcast
    return promo_broadcast.run_timeout_seconds(count)


def set_run_timeout(slug, store, seconds):
    """Replace one campaign's ``timeoutSeconds`` and nothing else (a field mask,
    for the reason :func:`mark_status` uses one)."""
    import console_config
    with console_config.mutation():
        store.request(":commit", {"writes": [{"update": {"name": "%s/campaigns/%s" % (store.base, slug),
                       "fields": config.encode_fields({"timeoutSeconds": seconds})}, "updateMask": {"fieldPaths": ["timeoutSeconds"]},
                       "currentDocument": {"exists": True}}]})


def sync_run_timeouts(store, raw=None, slugs=None):
    """Give every console campaign the job timeout its group count needs.

    A campaign's run takes longer the more groups it posts to, and groups are
    added from the Groups and campaign pages long after the campaign was
    created. A fixed timeout let a campaign quietly outgrow its own run: on
    2026-11-20 genaie-marketing-software reached 103 groups under a 7200 s
    timeout, and the release gate refused every deploy because of it. So the
    timeout is not an operator setting any more. It is derived here from the
    groups the campaign posts to, counted exactly as a run counts them, and the
    reconciliation that follows carries it to the cron jobs (the primary job and
    every schedule entry compare it). Returns ``[(slug, was, now)]``.

    Lowering is as safe as raising: the gateway reads a job's timeout when a run
    starts, so an edit never shortens a run already in progress."""
    raw = raw if raw is not None else {collection: store.list(collection) for collection in config.COLLECTIONS}
    membership, enabled, undecodable = config.assemble(raw)
    clean, _ = config.quarantine(membership, undecodable)
    changed = []
    for slug, fields in raw["campaigns"]:
        doc = config.decode_fields(fields)
        if doc.get("kind") != "console" or doc.get("deleted") or slugs is not None and slug not in slugs:
            continue
        daily, weekly = promo_membership.groups_for_promo(clean, slug)
        count = len(daily) + len(weekly)
        wanted = run_timeout(count)
        if doc.get("deliveryMode") == "spread":
            import campaign_delivery
            wanted = campaign_delivery.timeout_seconds(slug, clean, enabled)
        # The Facebook half runs beside the broadcast, so the job needs the
        # longer of the two, with room to finish the post in progress.
        import facebook_delivery
        facebook = facebook_delivery.timeout_seconds(clean, slug)
        if facebook:
            wanted = max(wanted, facebook + facebook_delivery.DRIVER_TIMEOUT_SECONDS)
        # Telegram too, in its own thread.
        import telegram_delivery
        telegram = telegram_delivery.timeout_seconds(clean, slug)
        if telegram:
            wanted = max(wanted, telegram + telegram_delivery.DRIVER_TIMEOUT_SECONDS)
        if doc.get("timeoutSeconds") == wanted:
            continue
        set_run_timeout(slug, store, wanted)
        fields.update(config.encode_fields({"timeoutSeconds": wanted}))
        sys.stderr.write("[console-campaign] run timeout for %s: %s -> %d s (%d groups)\n"
                         % (slug, doc.get("timeoutSeconds"), wanted, count))
        changed.append((slug, doc.get("timeoutSeconds"), wanted))
    return changed


def reconcile_all(store, problems=None, sync_timeouts=True):
    # Before the jobs are compared, so a changed timeout reaches them this pass.
    # The API's loop asks for it only some passes, since it lists every group
    # (TIMEOUT_SYNC_SECONDS in deploy/railway/console-api.py). A failure leaves
    # every stored timeout as it was: the engine still reaches every group under
    # a short one, by tightening its gaps, and the release gate warns about it.
    # It must not hold up the schedule reconciliation below.
    if sync_timeouts:
        try:
            sync_run_timeouts(store)
        except Exception as ex:
            sys.stderr.write("[console-campaign] run timeouts not synced: %s\n" % reason(ex))
    failures = 0
    for slug, fields in store.list("campaigns", where={"fieldFilter": {
            "field": {"fieldPath": "kind"}, "op": "EQUAL", "value": {"stringValue": "console"}}}):
        if config.decode_fields(fields).get("kind") == "console":
            try:
                reconcile_one(slug, store)
            except Exception as ex:
                failures += 1
                current = store.get("campaigns", slug) or {}
                # A start-time edit still has its previous registered job. Keep
                # that campaign visible while its schedule receipt is pending.
                if not (current.get("scheduleEdit", {}).get("pending") and current.get("scheduleStatus") == "ready"):
                    mark_status(slug, store, "pending")
                if problems is not None:
                    problems.append("%s: %s" % (slug, reason(ex)))
                sys.stderr.write("[console-campaign] schedule pending for %s: %s\n" % (slug, reason(ex)))
    return failures


def schedule_occurrence(campaign, day):
    """The local and displayed occurrence on a Harare Schedule date."""
    if "scheduleEntries" in campaign:
        import console_schedule_entries
        import console_schedule

        occurrences = []
        for key, entry in console_schedule_entries.entries(campaign).items():
            if not console_schedule_entries.allowed(campaign, key, day):
                continue
            minute = console_schedule.occurrence(entry, day)
            shown = dt.datetime.combine(day, dt.time(), ZoneInfo("Africa/Harare")) + dt.timedelta(minutes=minute)
            occurrences.append((shown.astimezone(ZoneInfo(entry["timezone"])).date(), minute))
        return min(occurrences, key=lambda occurrence: occurrence[1]) if occurrences else None
    # An unscheduled campaign has no occurrence on any day, which is a fact
    # about it rather than a fault: say so instead of raising.
    if campaign.get("schedule") is None:
        return None
    display = ZoneInfo("Africa/Harare")
    zone = ZoneInfo(campaign["schedule"]["timezone"])
    hour, minute = map(int, campaign["schedule"]["time"].split(":"))
    for delta in (-1, 0, 1):
        local_date = day + dt.timedelta(days=delta)
        if local_date.weekday() not in campaign["schedule"]["weekdays"]:
            continue
        local = dt.datetime.combine(local_date, dt.time(hour, minute), zone)
        shown = local.astimezone(display)
        if shown.date() == day:
            return local_date, shown.hour * 60 + shown.minute
    return None


def is_scheduled(campaign):
    """Whether this campaign has a run that will actually fire.

    Not "was it born with a time": a campaign created unscheduled and later
    placed on the console's timeline has runs but never a ``schedule`` key, and
    one created with a time has none left once its last entry is deleted. Every
    reader that reports a campaign as posting asks here, so the campaigns
    payload and the group picker's own switch cannot drift apart."""
    import console_schedule_entries
    return (any(not entry.get("deleted") for entry in console_schedule_entries.entries(campaign).values())
            and campaign.get("scheduleStatus") == "ready")


def schedule_minutes(campaign, day):
    occurrence = schedule_occurrence(campaign, day)
    return occurrence[1] if occurrence else None


def occurrences_for_day(campaign, day):
    """The schedule entries of ``campaign`` that would run on ``day``: the posts
    it asks a group for that day, as ``promo_caps`` slots.

    ``day`` is a displayed (Africa/Harare) date, the one the caps are evaluated
    for.

    ``console_schedule_entries.entries`` synthesises a ``"primary"`` entry for a
    campaign that has no independent ones, and its ``allowed`` rejects a deleted
    or switched-off campaign, a paused entry and a date in its ``skipDates``.
    What ``allowed`` does NOT check is a campaign-level schedule's weekdays --
    for a campaign without entries it answers on the key alone, because the
    weekday gate lives in :func:`run_campaign` -- so that check is applied here,
    through :func:`schedule_occurrence`. Without it a Sunday-only campaign would
    be handed a post slot every day and spend six of them on nothing; with a raw
    weekday comparison instead, a campaign whose own timezone puts its occurrence
    on the next displayed day would lose the slot it is about to use.

    Imported late: console_schedule_entries imports this module."""
    import console_schedule_entries

    entries = console_schedule_entries.entries(campaign)
    if "scheduleEntries" not in campaign:
        try:
            if schedule_occurrence(campaign, day) is None:
                return []
        except (KeyError, TypeError, ValueError):
            return list(entries)
    running = []
    for key in entries:
        try:
            if console_schedule_entries.allowed(campaign, key, day):
                running.append(key)
        except Exception:
            # An entry whose cron this validator cannot read is still registered
            # on the gateway and can still fire, so give it its post rather than
            # starving it on every capped group.
            running.append(key)
    return running


def occurrences_by_campaign(membership, day):
    """``{slug: [entry, ...]}`` for every console campaign, for one day.

    Campaigns absent from this map -- anything not configured through the console
    -- are read by :func:`promo_caps.slots_for` as one primary post a day, which
    is what every campaign did before schedule entries existed."""
    return {slug: occurrences_for_day(campaign, day)
            for slug, campaign in definitions(membership).items()}


def definitions(membership):
    return {slug: data for slug, data in (membership.get("promos") or {}).items() if data.get("kind") == "console"}


def records(membership, day, switches=None, only_slug=None):
    result = []
    for slug, campaign in definitions(membership).items():
        if only_slug is not None and slug != only_slug:
            continue
        daily, weekly = promo_membership.groups_for_promo(membership, slug)
        accounts = {}
        for jid in list(daily) + list(weekly):
            line = promo_membership.account_of(membership["groups"][jid])
            accounts[line] = accounts.get(line, 0) + 1
        # An unscheduled campaign reports no time at all rather than a stale or
        # invented one, and no cron, because none is registered for it. The
        # console reads `hour is None` as "not scheduled" and says so beside the
        # name, so a campaign switched on but never placed on the timeline
        # cannot be reported as posting.
        # "Scheduled" is whether any run survives, not whether the campaign was
        # born with a time: one created unscheduled and later placed on the
        # timeline has runs but never a `schedule` key, and one created with a
        # time has none left once its last entry is deleted. `read_fields`
        # overlays cron/hour/minute below from the same entries, so the two
        # cannot disagree.
        timing = campaign.get("schedule")
        hour, minute = map(int, timing["time"].split(":")) if timing else (None, None)
        scheduled = is_scheduled(campaign)
        result.append({"slug": slug, "name": campaign["name"], "enabled": bool((switches or {}).get(slug)) and scheduled,
                       "storeEnabled": bool((switches or {}).get(slug)), "cronEnabled": scheduled,
                       "cron": cron_expression(timing) if timing else "", "hour": hour, "minute": minute,
                       "scheduleMinutes": schedule_minutes(campaign, day), "timezone": (timing or {}).get("timezone", "Africa/Harare"),
                       "failureAlertTo": campaign.get("failureAlertTo", ""),
                       "deliveryMode": campaign.get("deliveryMode", "standard"),
                       "timeoutSeconds": campaign["timeoutSeconds"], "captions": campaign["captions"], "tracking": campaign.get("tracking", {}), "trackClicks": campaign.get("trackClicks", True),
                       "images": [image["filename"] for image in campaign["images"]],
                       "targetCount": len(daily) + len(weekly), "weeklyCount": len(weekly), "accounts": accounts,
                       "source": "console", "jobName": job_name(slug, campaign),
                       "scheduleStatus": campaign.get("scheduleStatus", "pending"), "error": None})
        import facebook_lines
        if facebook_lines.enabled():
            # Counted apart: targetCount and accounts keep meaning WhatsApp,
            # which the release gates and timeouts read. Present only on a bot
            # that has Facebook switched on, so every other bot's payload is
            # unchanged.
            fb_daily, fb_weekly = promo_membership.groups_for_promo(membership, slug, channel=promo_membership.FACEBOOK)
            facebook_accounts = {}
            for jid in list(fb_daily) + list(fb_weekly):
                line = promo_membership.account_of(membership["groups"][jid])
                facebook_accounts[line] = facebook_accounts.get(line, 0) + 1
            result[-1].update(facebookCount=len(fb_daily) + len(fb_weekly), facebookAccounts=facebook_accounts)
        import telegram_lines
        if telegram_lines.enabled():
            # The same, for Telegram chats.
            tg_daily, tg_weekly = promo_membership.groups_for_promo(membership, slug, channel=promo_membership.TELEGRAM)
            telegram_accounts = {}
            for jid in list(tg_daily) + list(tg_weekly):
                line = promo_membership.account_of(membership["groups"][jid])
                telegram_accounts[line] = telegram_accounts.get(line, 0) + 1
            result[-1].update(telegramCount=len(tg_daily) + len(tg_weekly), telegramAccounts=telegram_accounts)
    return result


def run_campaign(slug, argv=None, now=None, resolve=None, broadcast=None, ensure=None, facebook=None, telegram=None):
    """Reuse the complete broadcast engine, with one config read and day."""
    import fcntl
    import promo_broadcast
    need(isinstance(slug, str) and SLUG.fullmatch(slug), "invalid campaign ID")
    # The resolver removes one job-name suffix. Supply it explicitly so an ID
    # that itself ends in '-promo' keeps its literal identity and targeting.
    source = (resolve or promo_config.resolve)(slug + "-promo")
    campaign = definitions(source.get("membership") or {}).get(slug)
    need(source.get("mode") == "firestore" and campaign is not None, "console campaign requires Firestore configuration")
    dry = "--dry-run" in (argv or []) or "--refs" in (argv or [])
    if not dry and (source.get("enabled") is not True or campaign.get("scheduleStatus") != "ready"):
        return 0
    import random_delivery
    if not dry and (random_delivery.enabled(source["membership"]) or not random_delivery.fixed_allowed()):
        return 0
    now = now or dt.datetime.now(dt.timezone.utc)
    entry_id = os.environ.get("GENAIE_SCHEDULE_ENTRY", "primary")
    need(SLUG.fullmatch(entry_id) is not None, "invalid schedule entry ID")
    entry = campaign.get("scheduleEntries", {}).get(entry_id)
    # A campaign with no schedule and no named entry was never asked to post
    # anything: there is no day to check it against. Reachable from a stale
    # gateway job, a dry run or console-campaign-check, none of which should
    # raise over a campaign that simply has no runs.
    timing = campaign.get("schedule")
    day = now.astimezone(ZoneInfo(entry["timezone"] if entry else (timing or {}).get("timezone", "Africa/Harare"))).date()
    if not dry and entry is None and (timing is None or day.weekday() not in timing["weekdays"]):
        return 0
    # Keep strict all-picture validation for data-only campaigns: there are no
    # baked files to fall back to, and a missing asset must never change rotation.
    paths = [(ensure or ad_assets.ensure)(image_entry(slug, image, index))
             for index, image in enumerate(campaign["images"])]
    delivery_source = None
    if any(doc.get("deliveryMode") == "spread" for doc in source["membership"].get("promos", {}).values()):
        delivery_source = (resolve or promo_config.resolve)(None)
    state = state_directory(slug, campaign)
    state.mkdir(parents=True, exist_ok=True)
    # Spread windows may overlap other entries (or the next day's occurrence).
    # The durable plan owns per-target idempotency; ordinary runs keep their
    # original campaign-wide exclusion lock.
    occurrence_date = os.environ.get("GENAIE_SCHEDULE_DAY") or str(now.astimezone(ZoneInfo("Africa/Harare")).date())
    lock_name = "run-%s-%s.lock" % (entry_id, occurrence_date) if campaign.get("deliveryMode") == "spread" else "run.lock"
    with (state / lock_name).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        def whatsapp():
            return (broadcast or promo_broadcast.broadcast)(text=campaign["captions"], image=paths, text_only=not campaign["images"],
                    state_file=str(state / "state.json"),
                    tracking=campaign.get("tracking") or None, track_clicks=campaign.get("trackClicks", True), promo_name=slug + "-promo", argv=argv or [],
                    cron_timeout=campaign["timeoutSeconds"], run_day=day, cap_day=now.astimezone(ZoneInfo("Africa/Harare")).date(), resolve_config=lambda *args, **kwargs: source,
                    delivery_source=delivery_source)
        import facebook_delivery
        import facebook_lines
        import telegram_delivery
        import telegram_lines
        sides = []
        if facebook_lines.enabled():
            sides.append(("facebook", facebook or facebook_delivery.run))
        if telegram_lines.enabled():
            sides.append(("telegram", telegram or telegram_delivery.run))
        if not sides:
            return whatsapp()
        return with_side_channels(whatsapp, sides, slug, campaign, source["membership"], day, paths, state, argv or [], dry)


def with_facebook(whatsapp, slug, campaign, membership, day, paths, state, argv, dry, facebook=None):
    """Run a campaign's WhatsApp broadcast and its Facebook groups together."""
    import facebook_delivery
    return with_side_channels(whatsapp, [("facebook", facebook or facebook_delivery.run)],
                              slug, campaign, membership, day, paths, state, argv, dry)


def with_side_channels(whatsapp, sides, slug, campaign, membership, day, paths, state, argv, dry):
    """Run a campaign's WhatsApp broadcast and its other channels together.

    ``sides`` is ``[(name, post)]``, one per channel that is switched on
    (facebook_delivery.run, telegram_delivery.run). They post minutes apart, so
    each runs in a thread beside the broadcast rather than after it, and the
    scheduled job stays one run covering them all. A dry run prints them one
    after the other. The run's status is the worst of them; a channel never
    changes it when the campaign has no groups there, and a fault in one never
    costs another."""
    results = {}

    def side(name, post):
        try:
            results[name] = post(slug=slug, campaign=campaign, membership=membership, day=day,
                                 image_paths=paths, state_dir=state, argv=argv)
        except Exception as exc:  # One channel's fault must never cost another's run.
            sys.stderr.write("[%s] %s: run failed: %s: %s\n" % (name, slug, type(exc).__name__, exc))
            results[name] = 1
        if results.get(name):
            import delivery_receipts
            # Target receipts carry detailed counts when a send was attempted.
            # This fallback also covers a signed-out line or a driver exception.
            delivery_receipts.channel(name, exitCode=1)
    if dry:
        code = whatsapp()
        for name, post in sides:
            side(name, post)
    else:
        threads = [threading.Thread(target=side, args=(name, post), name="%s-%s" % (name, slug)) for name, post in sides]
        for thread in threads:
            thread.start()
        try:
            code = whatsapp()
        finally:
            for thread in threads:
                thread.join()
    worst = max([value for value in results.values() if value] or [0])
    if not worst:
        return code
    return max(code or 0, worst)
