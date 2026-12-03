"""Local, socket-shaped inventories for offline bot tests (never production fallback)."""
import datetime
import json
from pathlib import Path
import time


def inventory(root, groups, account='default', now=None, connected=True, identity='test-number', generation='test-session'):
    now = time.time() if now is None else now
    stamp = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat().replace('+00:00', 'Z')
    directory = Path(root) / 'runtime/whatsapp-groups'
    directory.mkdir(parents=True, exist_ok=True)
    doc = {'version': 1, 'accountId': account, 'lastAttemptAt': stamp, 'lastSuccessAt': stamp, 'lastError': None,
           'scanGeneration': generation, 'connection': {'identity': identity, 'generation': generation,
           'startedAt': stamp, 'heartbeatAt': stamp, 'connected': connected},
           'groups': {jid: {'name': value.get('name'), 'firstSeenAt': stamp, 'lastSeenAt': stamp}
                      for jid, value in (groups.items() if isinstance(groups, dict) else ((jid, {}) for jid in groups))}}
    (directory / (account + '.json')).write_text(json.dumps(doc))
    return doc


def memberships(root, membership, now=None):
    accounts = {}
    for jid, entry in membership['groups'].items():
        accounts.setdefault(entry.get('account') or 'default', {})[jid] = entry
    for account, groups in accounts.items():
        inventory(root, groups, account, now)
