import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import test from 'node:test';
import { EventEmitter } from 'node:events';
import { createWhatsAppGroupDiscovery, DISCOVERY_INTERVAL_MS, FAILURE_BACKOFF_MS, MIN_SCAN_GAP_MS, inventoryPath, pruneGroupFromInventory } from './whatsapp-group-discovery.mjs';
import { patchWhatsAppGroupDiscovery, patchWhatsAppHealthAudit, patchWhatsAppCacheCleanup } from './whatsapp-lid-loader.mjs';

const upstream = fs.readFileSync(new URL('./fixtures/whatsapp-lifecycle-2026.9.9.js', import.meta.url), 'utf8');

function fixture(t, extra = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'group-discovery-'));
  let stamp = new Date('2026-11-08T06:00:00Z');
  const warnings = [], timers = [], timeouts = [];
  const create = (options = {}) => {
    const discovery = createWhatsAppGroupDiscovery({ root, accountId: 'ads', now: () => stamp,
      warn: value => warnings.push(value),
      setIntervalFn: (callback, ms) => { const timer = { callback, ms }; timers.push(timer); return timer; },
      clearIntervalFn: timer => { timer.stopped = true; },
      setTimeoutFn: (callback, ms) => { const timer = { callback, ms }; timeouts.push(timer); return timer; },
      clearTimeoutFn: timer => { timer.stopped = true; }, ...extra, ...options });
    const start = discovery.start;
    discovery.start = sock => start({ user: { id: '123@s.whatsapp.net' }, ...sock });
    t.after(() => discovery.stop());
    return discovery;
  };
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const read = (account = 'ads') => JSON.parse(fs.readFileSync(path.join(root, 'runtime/whatsapp-groups', `${account}.json`)));
  return { root, warnings, timers, timeouts, create, read,
    tick: () => { stamp = new Date(stamp.getTime() + 3600_000); },
    advance: ms => { stamp = new Date(stamp.getTime() + ms); },
    pending: () => timeouts.filter(timer => !timer.stopped && !timer.fired),
    fire: timer => { timer.fired = true; timer.callback(); } };
}

async function until(condition, what) {
  for (let i = 0; i < 400 && !condition(); i++) await delay(5);
  assert.ok(condition(), what);
}

test('initial scan persists all groups, names and timestamps, without participants or a 100-row limit', async t => {
  const f = fixture(t), d = f.create();
  const groups = Object.fromEntries(Array.from({ length: 150 }, (_, i) => [`${i + 1}@g.us`, { subject: ` Group ${i} `, participants: ['private'] }]));
  groups['person@s.whatsapp.net'] = { subject: 'not a group' };
  d.start({ groupFetchAllParticipating: async () => groups });
  await d.scan();
  const saved = f.read();
  assert.equal(Object.keys(saved.groups).length, 150);
  assert.equal(saved.groups['1@g.us'].name, 'Group 0');
  assert.equal(saved.groups['1@g.us'].firstSeenAt, saved.lastSuccessAt);
  assert.equal(saved.groups['1@g.us'].memberCount, 1);
  assert.equal(saved.groups['1@g.us'].memberCountObservedAt, saved.lastSuccessAt);
  assert.doesNotMatch(JSON.stringify(saved), /private|participants|promos/);
  assert.equal(fs.statSync(path.join(f.root, 'runtime/whatsapp-groups/ads.json')).mode & 0o777, 0o600);
  assert.deepEqual(fs.readdirSync(path.join(f.root, 'runtime/whatsapp-groups')), ['ads.json']);
  assert.equal(f.timers[0].ms, DISCOVERY_INTERVAL_MS);
});

test('member totals preserve their observation time when a later scan lacks participant information', async t => {
  const f = fixture(t), d = f.create(); let metadata = { subject: 'Group', participants: [1, 2, 3] };
  d.start({ groupFetchAllParticipating: async () => ({ '1@g.us': metadata }) }); await d.scan();
  const first = f.read().groups['1@g.us'].memberCountObservedAt;
  f.tick(); metadata = { subject: 'Renamed' }; await d.scan();
  assert.equal(f.read().groups['1@g.us'].memberCount, 3);
  assert.equal(f.read().groups['1@g.us'].memberCountObservedAt, first);
  f.tick(); metadata = { size: 0 }; await d.scan();
  assert.equal(f.read().groups['1@g.us'].memberCount, 0);
  assert.notEqual(f.read().groups['1@g.us'].memberCountObservedAt, first);
});

test('hourly refresh updates names, preserves first-seen and removes absent groups; restart retains same-identity history', async t => {
  const f = fixture(t); let groups = { '1@g.us': { subject: 'Original' }, '2@g.us': {} };
  const sock = { groupFetchAllParticipating: async () => groups };
  const d = f.create(); d.start(sock); await d.scan();
  const first = f.read().groups['1@g.us'].firstSeenAt;
  f.tick(); groups = { '1@g.us': { subject: 'Renamed' } };
  f.timers[0].callback(); await d.scan();
  assert.equal(f.read().groups['1@g.us'].name, 'Renamed');
  assert.equal(f.read().groups['1@g.us'].firstSeenAt, first);
  assert.equal(f.read().groups['2@g.us'], undefined);
  d.stop(); f.tick(); groups = { '1@g.us': { subject: '' } };
  const restarted = f.create(); restarted.start(sock); await restarted.scan();
  assert.equal(f.read().groups['1@g.us'].name, 'Renamed');
  assert.equal(f.read().groups['1@g.us'].firstSeenAt, first);
  assert.equal(f.read().groups['2@g.us'], undefined);
});

test('separate accounts may observe the same JID without clobbering each other', async t => {
  const f = fixture(t), ads = f.create(), main = f.create({ accountId: 'default' });
  ads.start({ groupFetchAllParticipating: async () => ({ '1@g.us': { subject: 'Ads name' } }) });
  main.start({ groupFetchAllParticipating: async () => ({ '1@g.us': { subject: 'Main name' } }) });
  await Promise.all([ads.scan(), main.scan()]);
  assert.equal(f.read().groups['1@g.us'].name, 'Ads name');
  assert.equal(f.read('default').groups['1@g.us'].name, 'Main name');
});

test('single flight and replacement monitor discard superseded lookup results', async t => {
  const f = fixture(t), old = f.create(); let resolve, calls = 0;
  old.start({ groupFetchAllParticipating: () => { calls++; return new Promise(r => { resolve = r; }); } });
  const pending = old.scan(); old.scan();
  await delay(0); assert.equal(calls, 1);
  const current = f.create();
  current.start({ groupFetchAllParticipating: async () => ({ '2@g.us': { subject: 'New connection' } }) });
  await current.scan(); resolve({ '1@g.us': { subject: 'Obsolete' } }); await pending;
  assert.deepEqual(Object.keys(f.read().groups), ['2@g.us']);
  old.stop(); await current.scan();
  assert.equal(f.read().groups['2@g.us'].name, 'New connection');
});

test('disconnect stops scans and discards an in-flight result; reconnect scans immediately', async t => {
  const f = fixture(t), d = f.create(); let resolve;
  d.start({ groupFetchAllParticipating: () => new Promise(r => { resolve = r; }) });
  const pending = d.scan(); await delay(0); d.stop();
  resolve({ '1@g.us': { subject: 'Disconnected' } }); await pending;
  f.timers[0].callback(); await d.scan();
  await delay(0);
  if (fs.existsSync(inventoryPath(f.root, 'ads'))) assert.notEqual(f.read().connection?.connected, true);
  assert.equal(f.timers[0].stopped, true);
  d.start({ groupFetchAllParticipating: async () => ({ '2@g.us': { subject: 'Reconnected' } }) });
  await d.scan(); assert.equal(f.read().groups['2@g.us'].name, 'Reconnected');
});

test('lookup failure preserves the last good inventory and records only a sanitized error', async t => {
  const f = fixture(t), d = f.create(); let fail = false;
  d.start({ groupFetchAllParticipating: async () => {
    if (fail) throw new Error('SECRET credentials and transport details');
    return { '1@g.us': { subject: 'Saved' } };
  } });
  await d.scan(); const good = f.read(); f.tick(); fail = true; await d.scan();
  const failed = f.read();
  assert.equal(failed.lastError, 'lookup_failed');
  assert.equal(failed.lastSuccessAt, good.lastSuccessAt);
  assert.deepEqual(failed.groups, good.groups);
  assert.doesNotMatch(JSON.stringify(failed) + JSON.stringify(f.warnings), /SECRET|credentials/);
});

test('timeout is reported, no overlapping request starts, late result cannot replace the failed scan', async t => {
  const f = fixture(t, { timeoutMs: 5 }), d = f.create(); let resolve, calls = 0;
  d.start({ groupFetchAllParticipating: () => { calls++; return new Promise(r => { resolve = r; }); } });
  await Promise.all([d.scan(), delay(15)]);
  assert.equal(f.read().lastError, 'lookup_timeout');
  await d.scan(); assert.equal(calls, 1);
  resolve({ '1@g.us': { subject: 'Late' } }); await delay(0);
  assert.deepEqual(f.read().groups, {});
});

test('invalid metadata, damaged inventory and unwritable storage never reject into the monitor', async t => {
  const f = fixture(t), d = f.create();
  d.start({ groupFetchAllParticipating: async () => [] }); await d.scan();
  assert.equal(f.read().lastError, 'invalid_metadata');
  const file = path.join(f.root, 'runtime/whatsapp-groups/ads.json'); fs.writeFileSync(file, '{damaged');
  d.start({ groupFetchAllParticipating: async () => ({ '1@g.us': {} }) });
  await assert.doesNotReject(d.scan()); assert.equal(fs.readFileSync(file, 'utf8'), '{damaged');
  const blocked = path.join(f.root, 'blocked'); fs.writeFileSync(blocked, 'file');
  const other = f.create({ root: blocked }); other.start({ groupFetchAllParticipating: async () => ({}) });
  await assert.doesNotReject(other.scan()); assert.ok(f.warnings.length >= 2);
});

test('opt-out and invalid account IDs do not query WhatsApp, warn, or create an inventory', async t => {
  const f = fixture(t);
  for (const options of [{ environment: { GENAIE_GROUP_DISCOVERY: '0' } }, { accountId: '../escape' }]) {
    const d = f.create(options);
    d.start({ groupFetchAllParticipating: () => assert.fail('must not query') }); await d.scan();
  }
  assert.equal(fs.existsSync(path.join(f.root, 'runtime/whatsapp-groups')), false);
  assert.deepEqual(f.warnings, []);
});

// A lifecycle anchor break is reported by the loader; a socket whose group
// lookup is gone passes the anchors and would otherwise fail silently.
test('a socket without the group lookup reports discovery as inactive', async t => {
  const f = fixture(t), d = f.create();
  d.start({});
  await d.scan();
  assert.match(f.warnings.join('\n'), /ads: account socket has no group lookup; discovery inactive/);
  assert.equal(f.timers.length, 0);
  assert.equal(fs.existsSync(path.join(f.root, 'runtime/whatsapp-groups')), false);
});

test('Unicode name limits do not split emoji or persist invalid surrogate characters', async t => {
  const f = fixture(t), d = f.create();
  d.start({ groupFetchAllParticipating: async () => ({
    '1@g.us': { subject: '😀'.repeat(513) }, '2@g.us': { subject: '\ud83d' },
  }) });
  await d.scan();
  assert.equal(f.read().groups['1@g.us'].name, '😀'.repeat(512));
  assert.equal(f.read().groups['2@g.us'].name, '\ufffd');
});

test('load-time integration composes with lifecycle audit and guards the installed monitor contract', () => {
  const patched = patchWhatsAppGroupDiscovery(patchWhatsAppHealthAudit(upstream));
  assert.equal(patchWhatsAppGroupDiscovery(patched), patched);
  assert.match(patched, /genaieGroupDiscovery.start\(controller.getCurrentSock\(\)\)/);
  assert.match(patched, /waitForClose\(\).finally\(\(\) => \{\n\s+genaieGroupDiscovery.stop/);
  assert.throws(() => patchWhatsAppGroupDiscovery(upstream.replace('statusController.noteConnected();', 'changed();')), /contract changed/);
  // The existing metadata-owner cleanup patch also remains independent.
  const cache = fs.readFileSync(new URL('./fixtures/whatsapp-cache-owner-2026.9.9.js', import.meta.url), 'utf8');
  assert.match(patchWhatsAppCacheCleanup(cache), /genaieStartExpiredCacheCleanup/);
});

test('pruneGroupFromInventory removes one group and leaves the rest', async t => {
  const f = fixture(t), d = f.create();
  d.start({ groupFetchAllParticipating: async () => ({ '1@g.us': { subject: 'One' }, '2@g.us': { subject: 'Two' } }) });
  await d.scan();

  const file = inventoryPath(f.root, 'ads');
  assert.equal(await pruneGroupFromInventory(file, 'ads', '1@g.us'), true);
  assert.deepEqual(Object.keys(f.read().groups), ['2@g.us']);
  // Already gone is not an error: a leave must not fail because the inventory
  // had never listed the group.
  assert.equal(await pruneGroupFromInventory(file, 'ads', '1@g.us'), false);
});

test('a lookup that began before a leave cannot put the group back', async t => {
  // The failure this guards: scan() only ever merges what the lookup returned
  // and never removes a group that has gone, so a stale observation written
  // after the prune would stay in the inventory for good -- and the group would
  // keep showing as discovered, which is the whole thing leaving exists to stop.
  const f = fixture(t), d = f.create();
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  d.start({ groupFetchAllParticipating: async () => {
    await gate;
    return { '1@g.us': { subject: 'Departed' }, '2@g.us': { subject: 'Still in' } };
  } });

  const scanning = d.scan();                       // lookup starts at 06:00:00
  // The leave happens while that lookup is in flight.
  await pruneGroupFromInventory(inventoryPath(f.root, 'ads'), 'ads', '1@g.us',
    () => Date.parse('2026-11-08T06:00:30Z'));
  release();                                       // lookup resolves, stale
  await scanning;

  assert.deepEqual(Object.keys(f.read().groups), ['2@g.us']);

  // A later, honest scan still adds it back if the account rejoins: the mark
  // refuses observations older than the leave, not the group forever.
  f.tick();
  const rejoined = f.create();
  rejoined.start({ groupFetchAllParticipating: async () => ({ '1@g.us': { subject: 'Rejoined' } }) });
  await rejoined.scan();
  assert.ok('1@g.us' in f.read().groups, 'a genuine later observation is kept');
});

test('a prune is ordered against a scan rather than racing it', async t => {
  const f = fixture(t), d = f.create();
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  d.start({ groupFetchAllParticipating: async () => {
    await gate;
    return { '1@g.us': { subject: 'One' }, '2@g.us': { subject: 'Two' } };
  } });

  const scanning = d.scan();
  const pruning = pruneGroupFromInventory(inventoryPath(f.root, 'ads'), 'ads', '1@g.us');
  release();
  await Promise.all([scanning, pruning]);

  // Whichever ran first, the file is one or the other's whole result -- never
  // a half-applied mixture, and never a lost scan.
  const saved = f.read();
  assert.ok(saved.lastSuccessAt, 'the scan still landed');
  assert.ok(!('1@g.us' in saved.groups) || '2@g.us' in saved.groups);
});

test('a prune never invents an inventory for an account that has none', async t => {
  const f = fixture(t);
  const file = inventoryPath(f.root, 'nobody');
  assert.equal(await pruneGroupFromInventory(file, 'nobody', '1@g.us'), false);
  assert.equal(fs.existsSync(file), false);
});

test('a prune refuses anything that is not a group id', async t => {
  const f = fixture(t);
  await assert.rejects(
    () => pruneGroupFromInventory(inventoryPath(f.root, 'ads'), 'ads', '../../etc@g.us'),
    /Invalid group id/);
});


test('an empty successful scan removes all memberships without a Firestore write', async t => {
  const f = fixture(t), d = f.create(); let groups = { '1@g.us': { subject: 'Present' } };
  d.start({ groupFetchAllParticipating: async () => groups }); await d.scan();
  const session = f.read().connection;
  assert.ok(session.identity && session.generation);
  assert.equal(f.read().scanGeneration, session.generation);
  groups = {}; await d.scan();
  assert.deepEqual(f.read().groups, {});
  d.stop(); await delay(20);
  assert.equal(f.read().connection.connected, false);
});

test('changing the WhatsApp identity cannot inherit old metadata or scan authority', async t => {
  const f = fixture(t), d = f.create();
  d.start({ user: { id: '123:4@s.whatsapp.net' }, groupFetchAllParticipating: async () => ({ '1@g.us': { subject: 'Old name' } }) });
  await d.scan(); const old = f.read();
  d.start({ user: { id: '456:9@s.whatsapp.net' }, groupFetchAllParticipating: async () => ({ '1@g.us': {} }) });
  await d.scan(); const current = f.read();
  assert.notEqual(current.connection.identity, old.connection.identity);
  assert.notEqual(current.connection.generation, old.connection.generation);
  assert.equal(current.groups['1@g.us'].name, null);
  assert.equal(current.scanGeneration, current.connection.generation);
});

// Baileys' groupFetchAllParticipating() emits `groups.update` for every group it
// returns. Rescanning on that event made every lookup start the next one, and
// lines asked WhatsApp for their whole group list until it answered
// rate-overlimit -- all day, while sending nothing.
function baileysLike(ev, groups, counter) {
  return async () => {
    counter.calls++;
    const value = typeof groups === 'function' ? groups() : groups;
    ev.emit('groups.update', Object.entries(value).map(([id, metadata]) => ({ id, ...metadata })));
    return value;
  };
}

test("a lookup's own groups.update, renames and other members' changes never start another lookup", async t => {
  const f = fixture(t), d = f.create(), ev = new EventEmitter(), counter = { calls: 0 };
  d.start({ ev, groupFetchAllParticipating: baileysLike(ev, { '1@g.us': { subject: 'One' } }, counter) });
  await d.scan();
  ev.emit('groups.update', [{ id: '1@g.us', subject: 'Renamed' }]);
  ev.emit('group-participants.update', { id: '1@g.us', action: 'add', participants: [{ id: '555@s.whatsapp.net' }] });
  ev.emit('group-participants.update', { id: '1@g.us', action: 'remove', participants: ['556@s.whatsapp.net'] });
  await delay(300);
  assert.equal(counter.calls, 1);
  assert.deepEqual(f.pending(), []);
  assert.equal(ev.listenerCount('groups.update'), 0);
  assert.deepEqual(Object.keys(f.read().groups), ['1@g.us']);
});

test('the hourly scan still runs, and an early one waits for the minimum gap', async t => {
  const f = fixture(t), d = f.create(), ev = new EventEmitter(), counter = { calls: 0 };
  d.start({ ev, groupFetchAllParticipating: baileysLike(ev, { '1@g.us': {} }, counter) });
  await d.scan();
  f.tick(); f.timers[0].callback();
  await until(() => counter.calls === 2 && f.read().lastSuccessAt === '2026-11-08T07:00:00.000Z', 'the hourly timer scans');
  // A membership request a minute later is folded into one deferred scan.
  f.advance(60_000);
  ev.emit('groups.upsert', [{ id: '2@g.us' }]);
  ev.emit('groups.upsert', [{ id: '3@g.us' }]);
  assert.equal(f.pending().length, 1);
  assert.equal(f.pending()[0].ms, MIN_SCAN_GAP_MS - 60_000);
  assert.equal(counter.calls, 2);
});

test('self-removal prunes at once; a self-add leads to one scan after the gap', async t => {
  const f = fixture(t), d = f.create(), ev = new EventEmitter(), counter = { calls: 0 };
  let groups = { '1@g.us': {}, '2@g.us': {} };
  d.start({ ev, groupFetchAllParticipating: baileysLike(ev, () => groups, counter) });
  await d.scan();
  ev.emit('group-participants.update', { id: '1@g.us', action: 'remove', participants: ['123@s.whatsapp.net'] });
  await until(() => f.read().groups['1@g.us'] === undefined, 'self-removal prunes without a lookup');
  assert.equal(counter.calls, 1);
  groups = { '2@g.us': {}, '3@g.us': {} };
  // Baileys names participants as objects, with the phone number beside a LID.
  ev.emit('group-participants.update', { id: '3@g.us', action: 'add',
    participants: [{ id: '777@lid', phoneNumber: '123@s.whatsapp.net' }] });
  const [deferred] = f.pending();
  assert.equal(deferred.ms, MIN_SCAN_GAP_MS);
  assert.equal(counter.calls, 1);
  f.advance(MIN_SCAN_GAP_MS); f.fire(deferred);
  await until(() => counter.calls === 2 && '3@g.us' in f.read().groups, 'the deferred scan runs');
  assert.deepEqual(Object.keys(f.read().groups), ['2@g.us', '3@g.us']);
  d.stop(); assert.equal(ev.listenerCount('groups.upsert'), 0);
  assert.equal(ev.listenerCount('group-participants.update'), 0);
});

test('a rate-limited lookup is named, backs off 15, 30 then 60 minutes, and a success resets it', async t => {
  const f = fixture(t), d = f.create(); let limited = true, calls = 0;
  d.start({ groupFetchAllParticipating: async () => {
    calls++;
    // The shape Baileys throws for an IQ error: Boom(text, { data: code }).
    if (limited) throw Object.assign(new Error('rate-overlimit'), { data: 429 });
    return { '1@g.us': {} };
  } });
  await d.scan();
  assert.equal(f.read().lastError, 'lookup_rate_limited');
  assert.match(f.warnings.at(-1), /ads: lookup_rate_limited; previous observations retained; next lookup in 15 min/);
  for (const [i, wait] of [...FAILURE_BACKOFF_MS, FAILURE_BACKOFF_MS.at(-1)].entries()) {
    const [retry] = f.pending();
    assert.equal(retry.ms, wait, `retry ${i + 1}`);
    // The hourly timer does not add a second request while one is waiting.
    f.timers[0].callback(); assert.equal(f.pending().length, 1);
    f.advance(wait); f.fire(retry);
    await until(() => calls === i + 2 && f.pending().length === 1, `retry ${i + 1} runs and schedules the next`);
  }
  limited = false;
  const [retry] = f.pending(); f.advance(retry.ms); f.fire(retry);
  await until(() => calls === 6, 'the last retry runs');
  await until(() => f.read().lastError === null, 'success clears the error');
  assert.deepEqual(f.pending(), []);
  f.advance(MIN_SCAN_GAP_MS - 1); f.timers[0].callback();
  assert.equal(f.pending()[0].ms, 1, 'after a success the normal gap applies again');
});

test('other lookup failures stay lookup_failed and back off the same way', async t => {
  const f = fixture(t), d = f.create();
  d.start({ groupFetchAllParticipating: async () => { throw Object.assign(new Error('item-not-found'), { data: 404 }); } });
  await d.scan();
  assert.equal(f.read().lastError, 'lookup_failed');
  assert.equal(f.pending()[0].ms, FAILURE_BACKOFF_MS[0]);
});

test('LID self-removal is immediate even when reconciliation fails', async t => {
  const f = fixture(t), d = f.create(), ev = new EventEmitter(); let fail = false;
  d.start({ user: { id: '123@s.whatsapp.net', lid: '999@lid' }, ev,
    groupFetchAllParticipating: async () => { if (fail) throw new Error('offline'); return { '1@g.us': {} }; } });
  await d.scan();
  fail = true;
  ev.emit('group-participants.update', { id: '1@g.us', action: 'remove', participants: [{ id: '999:5@lid' }] });
  // The failing scan joins the same serialized inventory writes as the event.
  // Wait for that work, rather than assuming filesystem I/O finishes in 30 ms
  // while the installed-runtime suite is competing for the runner.
  await d.scan();
  assert.equal(f.read().groups['1@g.us'], undefined);
  await delay(300); await d.scan();
  assert.equal(f.read().lastError, 'lookup_failed');
  assert.equal(f.read().groups['1@g.us'], undefined);
});
