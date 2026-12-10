"""Discovery owns presence; Firestore documents are optional operator settings.

Reads only local inventory/control files. Never writes Firestore or contacts WA.
"""
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import time

import facebook_lines
import group_discovery
import telegram_lines

CAPABILITY = 1
HEARTBEAT_SECONDS = 90


def stamp(value):
    return datetime.datetime.fromtimestamp(value, datetime.timezone.utc).isoformat().replace('+00:00', 'Z')


def resolve(membership, env=None, now=None):
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    root = Path(env.get('OPENCLAW_STATE_DIR') or '/home/joseph/.openclaw') / 'runtime'
    configured = (membership.get('defaults') or {}).get('accounts') or {}
    found, states, deadlines = {}, {}, []
    directory = root / 'whatsapp-groups'
    account_ids = set(configured)
    account_ids.update(p.stem for p in directory.glob('*.json'))
    # A Facebook or Telegram line has no WhatsApp inventory; its groups come
    # from its own refresh, below.
    account_ids = {a for a in account_ids if not telegram_lines.is_side_line(configured.get(a))}
    if env.get('GENAIE_GROUP_DISCOVERY') == '0':
        account_ids = set()
    account_ids.difference_update(membership.get('_retiredLines') or [])
    for account in sorted(account_ids):
        if not group_discovery.ACCOUNT.fullmatch(account) or account in {'__proto__', 'constructor', 'prototype'}:
            continue
        try:
            inventory = group_discovery.read_inventory(directory / (account + '.json'), account)
            connection = inventory.get('connection') or {}
            identity = connection.get('identity')
            if not identity or not connection.get('generation'):
                continue  # Legacy history is never evidence of presence.
            control_path = root / 'whatsapp-roster-control' / (account + '.json')
            control = json.loads(control_path.read_text()) if control_path.exists() else {}
            paused = control.get('state') == 'paused' and control.get('identity') == identity
            blocked = control.get('state') == 'unlinked'
            current_scan = inventory.get('scanGeneration') == connection['generation']
            success = group_discovery.timestamp(inventory['lastSuccessAt'])
            through = min(group_discovery.timestamp(connection['heartbeatAt']) + HEARTBEAT_SECONDS,
                          success + group_discovery.STALE_SECONDS)
            # A start/link command must not expose an older paused generation.
            started = group_discovery.timestamp(connection['startedAt'])
            control_at = group_discovery.timestamp(control['at']) if control.get('at') else 0
            paused = paused and control_at >= started
            blocked = blocked or (control.get('state') == 'starting' and started < control_at)
            live = not blocked and connection.get('connected') is True and current_scan and now < through
            paused = paused and not blocked and current_scan
            if not live and not paused:
                continue
            states[account] = 'posting' if live and not paused else 'paused'
            if states[account] == 'posting':
                deadlines.append(through)
            for jid, observation in inventory['groups'].items():
                row = found.setdefault(jid, {'accounts': [], 'posting': [], 'name': None, 'seen': ''})
                row['accounts'].append(account)
                if states[account] == 'posting':
                    row['posting'].append(account)
                if observation['lastSeenAt'] >= row['seen']:
                    row.update(name=observation.get('name'), seen=observation['lastSeenAt'])
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            continue  # Missing, corrupt, expired and obsolete inventories fail closed.
    if facebook_lines.enabled(env):
        _facebook_presence(membership, env, now, found, states)
    if telegram_lines.enabled(env):
        _side_presence(telegram_lines, membership, env, now, found, states)
    groups = {}
    settings = membership.get('groups') or {}
    retiring = set(membership.get('_retiringGroups') or [])
    for jid, observation in sorted(found.items()):
        if jid in retiring:
            continue
        saved = settings.get(jid) or {}
        preferred = saved.get('account') or 'default'
        candidates = observation['posting']
        effective = preferred if preferred in candidates else ('default' if 'default' in candidates else next(iter(candidates), None))
        display = effective or (preferred if preferred in observation['accounts'] else observation['accounts'][0])
        entry = dict(copy.deepcopy(saved))
        entry.update(name=saved.get('name') or observation['name'],
                     source=saved.get('source') or _source(jid),
                     status=saved.get('status') or 'active', activity=saved.get('activity') or (membership.get('defaults') or {}).get('activity') or 'normal', account=display,
                     promos=list(saved.get('promos') or []), memberAccounts=observation['accounts'], postingAccounts=candidates,
                     preferredAccount=saved.get('account'), postingAccount=effective, canPost=effective is not None)
        groups[jid] = entry
    projected = dict(membership, groups=groups)
    revision = hashlib.sha256(json.dumps([groups, states], sort_keys=True).encode()).hexdigest()
    # Even paused rows must be revalidated by a visible client periodically.
    valid_until = min(deadlines + [now + HEARTBEAT_SECONDS])
    return projected, {'version': CAPABILITY, 'revision': revision, 'observedAt': stamp(now),
                       'validUntil': stamp(valid_until), 'lines': states}


def _source(jid):
    if facebook_lines.is_group(jid):
        return 'facebook'
    if telegram_lines.is_group(jid):
        return 'telegram'
    return 'whatsapp'


def _facebook_presence(membership, env, now, found, states):
    """Add the groups each Facebook line had joined at its last refresh.

    A line counts only with a stored session and a fresh inventory (see
    facebook_lines). One whose session was last found signed out is ``paused``:
    its groups stay listed, so their settings remain visible, but nothing posts
    to them until the session is pushed again."""
    _side_presence(facebook_lines, membership, env, now, found, states)


def _side_presence(lines, membership, env, now, found, states):
    """The groups of every line of one non-WhatsApp channel (``lines`` is
    facebook_lines or telegram_lines), by the rule _facebook_presence states."""
    retired = set(membership.get('_retiredLines') or [])
    for line in lines.configured_lines(membership):
        if line in retired or not lines.has_session(line, env):
            continue
        inventory = lines.read_inventory(line, env, now)
        if not inventory:
            continue
        states[line] = 'posting' if lines.signed_in(line, env) else 'paused'
        seen = lines.inventory_refreshed_at(line, env) or ''
        for key, observation in inventory.items():
            row = found.setdefault(key, {'accounts': [], 'posting': [], 'name': None, 'seen': ''})
            row['accounts'].append(line)
            if states[line] == 'posting':
                row['posting'].append(line)
            if seen >= row['seen']:
                row.update(name=observation.get('name'), seen=seen)


def require_member(membership, jid, env=None):
    import operator_writer
    projected, _ = resolve(membership, env)
    entry = projected['groups'].get(jid)
    if entry is None:
        raise operator_writer.WriteRefused('This group is no longer discovered on an eligible line.', status=409)
    return entry
