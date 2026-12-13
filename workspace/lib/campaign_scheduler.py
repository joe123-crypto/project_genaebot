"""Reconcile only dirty campaigns, plus an hourly authoritative safety pass.

The index is used by the API only to discover work and check local drift. This
worker receives IDs, never cached documents, and always reads live before
changing jobs. An unchanged safety pass reuses its live collection snapshot.
"""
import campaign_deletion
import console_campaigns as campaigns
import console_schedule
import operator_config as config
import firestore_usage


def run(store, *, slugs=None, full=False, timeouts=False, call=None):
    call = campaigns.GatewaySnapshot(call)
    wanted = set(slugs or [])
    processed, failed, problems = [], [], []
    with firestore_usage.scope("scheduler"):
        raw = None
        if full or timeouts:
            raw = {collection: store.list(collection) for collection in config.COLLECTIONS}
            campaigns.sync_run_timeouts(store, raw=raw, slugs=None if full else wanted)
        docs = {slug: config.decode_fields(fields) for slug, fields in raw["campaigns"]} if raw is not None else {}
        deletions = {slug: config.decode_fields(fields) for slug, fields in store.list("campaign_deletions")} if full else {}
        if full:
            wanted.update(slug for slug, doc in docs.items() if doc.get("kind") == "console")
            wanted.update(deletions)
        jobs = call(["list", "--all", "--json"]).get("jobs", [])
        if full:
            import public_maintenance
            public_maintenance.reconcile(jobs, call, getattr(store, "env", None))
        for slug in sorted(wanted):
            try:
                doc = docs.get(slug) if raw is not None else store.get("campaigns", slug)
                if not doc or doc.get("deleted"):
                    operation = deletions.get(slug)
                    if (operation and operation.get("cleanup") == "complete"
                            and not any(job.get("name") in operation.get("jobNames", []) for job in jobs)):
                        processed.append(slug)
                        continue
                    if campaign_deletion.enabled(getattr(store, "env", None)):
                        if campaign_deletion.cleanup(slug, store, call=call) == "pending":
                            raise config.ConfigUnavailable("Campaign cleanup is pending")
                elif doc.get("kind") == "console":
                    campaigns.reconcile_one(slug, store, call=call, doc=doc)
                    if "scheduleEntries" not in doc and doc.get("scheduleEdit", {}).get("pending"):
                        console_schedule.reconcile_one(slug, store, call=call)
                processed.append(slug)
            except Exception as exc:
                failed.append(slug)
                problems.append({"campaign": slug, "reason": campaigns.reason(exc),
                                 **getattr(exc, "metadata", {})})
    return {"processed": processed, "failed": failed, "pending": len(failed),
            "schedulePending": len(failed), "scheduleProblems": problems,
            "deletionsPending": 0, "deletionsChanged": False}
