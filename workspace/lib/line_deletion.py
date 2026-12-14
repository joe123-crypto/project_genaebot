"""Audited line retirement. Tombstones fence stale writes; retries resume cleanup.

Gateway operations remain in the serialized account bridge. Only active config
is removed: a minimal line tombstone and audit records retain deletion history.
"""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import time
import urllib.request

import operator_config as config
import operator_writer as writer
import promo_membership

ID = re.compile(r"^(?!__proto__$|constructor$|prototype$)[a-z0-9][a-z0-9_-]{0,63}$")


def valid(account):
    if not isinstance(account, str) or not ID.fullmatch(account):
        raise writer.WriteRefused("Invalid line ID.")
    return account


def capability(env=None):
    env = os.environ if env is None else env
    enabled = env.get("GENAIE_LINE_DELETION") == "1"
    return {"delete": enabled, **({} if enabled else {"reason": "Enable GENAIE_LINE_DELETION=1 on the updated bot to delete lines."})}


def deleted_ids(raw):
    return {key for key, fields in raw.get("lines", []) if config.decode_fields(fields).get("deleted") is True}


def retired_groups(raw):
    return {jid for _, fields in raw.get("lines", [])
            for jid in config.decode_fields(fields).get("retiredGroups", [])}


def check_group(raw, group, jid=None):
    if jid in retired_groups(raw) or (group or {}).get("account") in deleted_ids(raw):
        raise writer.WriteRefused("This WhatsApp line is being deleted or has been deleted. Choose another line.", status=409)


@contextmanager
def line_lock(account, env=None, exclusive=True, busy_ok=False):
    valid(account)
    directory = Path(config.state_dir(env)) / "runtime" / "line-controls"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / (account + ".lock")).open("a") as lock:
        # Never queue another mutation behind a slow/uncertain deletion.
        try:
            fcntl.flock(lock, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as ex:
            if busy_ok:
                yield False
                return
            raise writer.WriteRefused("Another WhatsApp line action is running. Refresh status before retrying.", status=409) from ex
        yield True


@contextmanager
def submission(account, jid=None, env=None):
    env = os.environ if env is None else env
    if env.get("GENAIE_LINE_DELETION") != "1":
        yield True
        return
    with line_lock(account, env, exclusive=False, busy_ok=True) as acquired:
        if not acquired:
            yield False
            return
        # No snapshot fallback: a run started before retirement cannot send later.
        creds = config.credentials(env)
        if not creds:
            raise config.ConfigUnavailable("Cannot verify line deletion without read credentials.")
        token = config.access_token(creds, config.token_cache_path(config.state_dir(env)),
                                    opener=urllib.request.urlopen, signer=config.node_signer, now=time.time, sleep=time.sleep)
        row = config._request(config.documents_url(creds["project_id"], "lines", valid(account), env),
                              headers=config._auth(token), opener=urllib.request.urlopen, sleep=time.sleep, missing_ok=True)
        active = not row or config.decode_fields(row.get("fields", {})).get("deleted") is not True
        if active and jid is not None:
            # A run may have selected a different shared line after discovery
            # failover. The group's retirement barrier still applies to it.
            query = {"structuredQuery": {"from": [{"collectionId": "lines"}], "where": {
                "fieldFilter": {"field": {"fieldPath": "retiredGroups"}, "op": "ARRAY_CONTAINS", "value": config.encode_value(jid)}}}}
            barriers = config._request(config.API_ROOT + "/" + config.documents_root(creds["project_id"], env) + ":runQuery",
                data=__import__("json").dumps(query).encode(), method="POST", headers=dict(config._auth(token), **{"Content-Type": "application/json"}),
                opener=urllib.request.urlopen, sleep=time.sleep)
            if any("document" in row for row in barriers):
                yield False
                return
            group_row = config._request(config.documents_url(creds["project_id"], "groups", jid, env),
                                        headers=config._auth(token), opener=urllib.request.urlopen, sleep=time.sleep, missing_ok=True)
            active = bool(group_row)
        yield active


def commit(store, docs=(), deletes=(), env=None):
    """Atomic document deletes, updates and audits using the caller's transaction."""
    writes = [{"update": {"name": "%s/%s/%s" % (store.base, collection, key), "fields": config.encode_fields(fields)},
               **({"currentDocument": {"exists": exists}} if exists is not None else {})}
              for collection, key, fields, exists in docs]
    writes.extend({"delete": "%s/%s/%s" % (store.base, collection, key)} for collection, key in deletes)
    with __import__("console_config").mutation(env):
        store.request(":commit", {"writes": writes, **({"transaction": store.transaction} if store.transaction else {})})
        store.transaction = None


def result(account, operation):
    return {"id": account, "deleted": True, "removedGroups": operation["removedGroups"], "contactCleared": operation["contactCleared"]}


def delete(account, actor, store, gateway, env=None):
    env = os.environ if env is None else env
    valid(account)
    support = capability(env)
    if not support["delete"]:
        raise writer.WriteRefused(support["reason"], status=409)
    deadline = time.monotonic() + 35
    with line_lock(account, env):
        operation = store.get("line_deletions", account)
        if operation and operation["stage"] == "complete":
            return result(account, operation)
        if not operation:
            # Refuse pairing before accepting a destructive change, including QR
            # sessions that survived the API process. Also validates authDir isolation.
            presence = gateway({"action": "delete-check", "accountId": account})
            store.begin()
            try:
                operation = store.get("line_deletions", account)
                before = store.get("lines", account)
                if operation is None:
                    if before is None and not presence["exists"]:
                        raise writer.WriteRefused("This line does not exist.", status=404)
                    audit_id, audit = writer.audit_document(actor, "lines", account, before, None, reason="Delete WhatsApp line")
                    audit["change"] = "deleted"
                    raw = {name: store.list(name) for name in ("settings", "lines", "campaigns", "groups")}
                    membership = config.assemble(raw)[0]
                    projected, _ = __import__("group_roster").resolve(membership, env)
                    saved = {jid: config.decode_fields(fields) for jid, fields in raw["groups"]}
                    targets = {jid: promo_membership.account_of(group) for jid, group in saved.items()
                               if promo_membership.account_of(group) == account}
                    for jid, group in projected["groups"].items():
                        if group.get("account") == account:
                            targets[jid] = promo_membership.account_of(saved.get(jid))
                    operation = {"stage": "accepted", "actor": actor, "removedGroups": 0, "contactCleared": False, "audit": audit_id,
                                 "groups": targets}
                    # Shared with every writer's transactional line read. This
                    # marker also filters groups/contact while cleanup is pending.
                    commit(store, [("lines", account, {"deleted": True, "retiredGroups": sorted(targets)}, before is not None),
                                   ("line_deletions", account, operation, False), ("audit", audit_id, audit, False)], env=env)
            finally:
                store.rollback()
        if operation["stage"] == "complete":
            return result(account, operation)
        if operation["stage"] == "accepted":
            gateway({"action": "delete-unlink", "accountId": account})
            operation["stage"] = "unlinked"
            commit(store, [("line_deletions", account, operation, True)], env=env)
        if operation["stage"] == "unlinked":
            # Each group and its before-image are removed together. No batch limit,
            # no lost concurrent edits; a failed commit does not advance the count.
            for jid, fields in store.list("groups"):
                previous = operation.get("groups", {}).get(jid)
                if previous is None and promo_membership.account_of(config.decode_fields(fields)) != account:
                    continue
                if time.monotonic() >= deadline:
                    raise writer.WriteRefused("Deletion is in progress. The line is blocked from sending. Retry Delete line to finish cleanup.", status=503)
                store.begin()
                try:
                    current = store.get("groups", jid)
                    operation = store.get("line_deletions", account)
                    current_account = promo_membership.account_of(current)
                    if current is None or current_account not in {account, previous}:
                        continue
                    audit_id, audit = writer.audit_document(operation["actor"], "groups", jid, current, None, reason="Deleted WhatsApp line " + account)
                    operation["removedGroups"] += 1
                    commit(store, [("audit", audit_id, audit, False), ("line_deletions", account, operation, True)], [("groups", jid)], env)
                finally:
                    store.rollback()
            store.begin()
            try:
                operation = store.get("line_deletions", account)
                settings = store.get("settings", config.SETTINGS_DOC)
                docs = []
                if settings and settings.get("contact_account") == account:
                    after = dict(settings, contact_account=None)
                    audit_id, audit = writer.audit_document(operation["actor"], "settings", config.SETTINGS_DOC, settings, after, reason="Deleted WhatsApp line " + account)
                    docs += [("settings", config.SETTINGS_DOC, after, True), ("audit", audit_id, audit, False)]
                    operation["contactCleared"] = True
                operation["stage"] = "configured"
                commit(store, docs + [("line_deletions", account, operation, True)], env=env)
            finally:
                store.rollback()
        # This cannot re-enable or recreate the account. Repeating after a lost
        # acknowledgement confirms the authored config is absent and applied.
        gateway({"action": "forget", "accountId": account})
        operation["stage"] = "complete"
        commit(store, [("line_deletions", account, operation, True), ("lines", account, {"deleted": True}, True)], env=env)
        return result(account, operation)


def pending_operations(store):
    where = {"fieldFilter": {"field": {"fieldPath": "stage"}, "op": "IN",
                             "value": config.encode_value(["accepted", "unlinked", "configured"])}}
    return store.list("line_deletions", where)


def pending_accounts(payload, store=None, *, records=None):
    rows = {row["id"]: row for row in payload["accounts"]}
    for account, fields in pending_operations(store) if records is None else records:
        operation = config.decode_fields(fields)
        if operation.get("stage") == "complete":
            continue
        row = rows.setdefault(account, {"id": account, "number": None, "enabled": False,
            "linked": False, "running": False, "connected": False, "configured": True,
            "repliesEnabled": False, "hasError": False, "pairingSessionId": None})
        row.update(deletionPending=True, startBlockedReason="Deletion is pending. Retry Delete line to finish cleanup.")
    return dict(payload, accounts=list(rows.values()))


def write_environment(env):
    key = (env.get("GCP_SERVICE_ACCOUNT_WRITE_B64") or "").strip()
    if not key:
        raise writer.WriteRefused("The bot has no configuration write key installed.", status=503)
    out = dict(env, GCP_SERVICE_ACCOUNT_B64=key)
    out.pop("GCP_SERVICE_ACCOUNT_FILE", None)
    out["GENAIE_FIRESTORE_DIR"] = os.path.join(config.state_dir(env), "writer")
    return out


def control(request, gateway, env=None, store=None):
    """Called under AccountControls' bridge lock; never recursively calls run()."""
    env = os.environ if env is None else env
    action, account = request.get("action"), request.get("accountId")
    if env.get("GENAIE_LINE_DELETION") != "1" and action != "delete":
        return gateway(request)
    from console_campaigns import Store
    injected_store = store is not None
    if store is None:
        # Ordinary account controls need only read the retirement barrier. They
        # retain their independence from the optional configuration write key.
        store = Store(write_environment(env) if action == "delete" else env)
    if action == "list":
        return pending_accounts(gateway(request), store)
    if action == "delete":
        return delete(account, request.get("actor"), store, gateway, env)
    if action == "link-status":
        identity = gateway({"action": "session-account", "sessionId": request.get("sessionId")})
        account = identity["accountId"]
    with line_lock(valid(account), env):
        marker = store.get("lines", account)
        if marker and marker.get("deleted"):
            operation = store.get("line_deletions", account)
            if action != "link" or not request.get("create") or not operation or operation["stage"] != "complete":
                raise writer.WriteRefused("This line is being deleted or has been deleted. Finish deletion, then add it again.", status=409)
            # An explicit Add line is the only path that can reuse a retired ID.
            if not injected_store:
                store = Store(write_environment(env))
            store.begin()
            try:
                marker = store.get("lines", account)
                operation = store.get("line_deletions", account)
                if not marker or not marker.get("deleted") or not operation or operation["stage"] != "complete":
                    raise writer.WriteRefused("Line state changed. Refresh before adding it again.", status=409)
                commit(store, deletes=[("lines", account), ("line_deletions", account)], env=env)
            finally:
                store.rollback()
        return gateway(request)
