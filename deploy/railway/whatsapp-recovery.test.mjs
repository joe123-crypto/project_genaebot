import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { EventEmitter } from 'node:events';
import test from 'node:test';
import { createWhatsAppRecovery, readWhatsAppRecovery, publicWhatsAppRecovery, requestWhatsAppRecovery,
  noteWhatsAppLogin, recordWhatsAppRestriction, RECOVERY_WINDOW_MS } from '../../workspace/lib/whatsapp_recovery.mjs';
import { patchWhatsAppConnectionRecovery, patchWhatsAppRecoveryHints, patchWhatsAppLoginHints } from './whatsapp-lid-loader.mjs';

const fixtureSource = fs.readFileSync(new URL('./fixtures/whatsapp-controller-2026.9.9.js', import.meta.url), 'utf8');
function setup(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'whatsapp-recovery-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  let clock = 1_800_000_000_000;
  const records = [], refreshes = [];
  const authDir = path.join(root, 'credentials/whatsapp/ads');
  fs.mkdirSync(authDir, { recursive: true });
  fs.writeFileSync(path.join(authDir, 'creds.json'), 'private-auth-fixture');
  fs.writeFileSync(path.join(root, 'openclaw.json'), JSON.stringify({ channels: { whatsapp: { accounts: { ads: {}, default: {} } } } }));
  const make = (accountId = 'ads') => createWhatsAppRecovery({ accountId, authDir, root,
    now: () => clock, random: () => 0.5, audit: x => records.push(x), refreshVersion: x => refreshes.push(x) });
  return { root, authDir, records, refreshes, make, now: () => clock, advance: ms => { clock += ms; },
    sleep: async ms => { clock += ms; }, file: path.join(root, 'runtime/whatsapp-recovery/ads.json') };
}
async function connected(f, policy = f.make()) {
  await policy.beforeOpen({ sleep: f.sleep }); policy.connected(); return policy;
}

test('rolling retry budget, cooldown and probe survive restart and brief connections', async t => {
  const f = setup(t); let policy = await connected(f);
  for (const expected of [2000, 5000, 15000, 30000, 60000]) {
    assert.equal(policy.failure({ statusCode: 500 }).delayMs, expected);
    policy = await connected(f, f.make());
  }
  const cooldown = policy.failure({ statusCode: 428 });
  assert.equal(cooldown.delayMs, RECOVERY_WINDOW_MS);
  assert.equal(readWhatsAppRecovery('ads', f.root).state, 'cooldown');
  policy = f.make();
  await policy.beforeOpen({ sleep: f.sleep }); policy.connected();
  assert.equal(policy.failure({ statusCode: 503 }).delayMs, RECOVERY_WINDOW_MS, 'failed probe must cool down again');
  assert.equal(fs.statSync(f.file).mode & 0o777, 0o600);
  assert.equal(fs.readFileSync(path.join(f.authDir, 'creds.json'), 'utf8'), 'private-auth-fixture');
});

test('jitter stays within the specified bounds', async t => {
  for (const random of [0, 1]) {
    const f = setup(t), policy = createWhatsAppRecovery({ accountId: 'ads', root: f.root, now: f.now, random: () => random });
    await connected(f, policy);
    assert.equal(policy.failure({ statusCode: 500 }).delayMs, random === 0 ? 1600 : 2400);
  }
});

test('restarting during a brief successful connection cannot replenish failed automatic attempts', async t => {
  const f = setup(t); let policy = await connected(f);
  assert.equal(policy.failure({ statusCode: 500 }).delayMs, 2000);
  for (const expected of [5000, 15000, 30000, 60000, RECOVERY_WINDOW_MS]) {
    policy = await connected(f, f.make());
    policy = await connected(f, f.make()); // process replacement after a brief success
    assert.equal(policy.failure({ statusCode: 500 }).delayMs, expected);
  }
  assert.equal(readWhatsAppRecovery('ads', f.root).state, 'cooldown');
  assert.equal(readWhatsAppRecovery('ads', f.root).failures.length, 5);
});

test('authentication and conflict are terminal across boots and leave other accounts healthy', async t => {
  for (const [statusCode, state] of [[401, 'auth_required'], [440, 'conflict']]) {
    const f = setup(t), policy = await connected(f);
    assert.equal(policy.failure({ statusCode }).action, 'stop');
    await assert.rejects(f.make().beforeOpen({ sleep: f.sleep }), new RegExp(state));
    assert.equal(readWhatsAppRecovery('default', f.root).state, 'healthy');
    assert.equal(fs.readFileSync(path.join(f.authDir, 'creds.json'), 'utf8'), 'private-auth-fixture');
    assert.equal(publicWhatsAppRecovery('ads', f.root).state, state);
  }
});

test('setup rejection gets one version refresh then requires review, including across restart', async t => {
  const f = setup(t); let policy = await connected(f);
  assert.equal(policy.failure({ statusCode: 405, phase: 'setup' }).action, 'retry');
  assert.equal(f.refreshes.length, 1);
  policy = f.make(); await policy.beforeOpen({ sleep: f.sleep });
  assert.equal(policy.failure({ statusCode: 403, phase: 'setup' }).action, 'stop');
  assert.equal(publicWhatsAppRecovery('ads', f.root).state, 'compatibility_error');
  assert.equal(f.refreshes.length, 1);
  requestWhatsAppRecovery('ads', { root: f.root, now: f.now() });
  policy = f.make(); await policy.beforeOpen({ sleep: f.sleep });
  assert.equal(policy.failure({ statusCode: 405, phase: 'setup' }).action, 'retry');
  assert.equal(f.refreshes.length, 2);
});

test('account restrictions guard all socket sends until explicit reviewed recovery', async t => {
  const f = setup(t), policy = await connected(f), sent = [], closes = [];
  const sock = { ev: new EventEmitter(), ws: new EventEmitter(), sendMessage: (...args) => sent.push(args) };
  const detach = policy.observeSocket(sock, reason => closes.push(reason));
  sock.sendMessage('customer', { text: 'allowed' });
  sock.ev.emit('connection.update', { reachoutTimeLock: { isActive: true } });
  assert.throws(() => sock.sendMessage('customer', { text: 'held' }), /restricted/);
  await assert.rejects(f.make().beforeOpen({ sleep: f.sleep }), /restricted/);
  assert.throws(() => requestWhatsAppRecovery('ads', { root: f.root }), /restricted/);
  noteWhatsAppLogin(f.authDir, { root: f.root });
  assert.equal(readWhatsAppRecovery('ads', f.root).state, 'restricted', 'relinking cannot clear enforcement');
  requestWhatsAppRecovery('ads', { root: f.root, now: f.now(), reviewed: true });
  const next = await connected(f, f.make());
  next.assertCanSend();
  assert.equal(sent.length, 1); assert.equal(closes.length, 1);
  detach(); assert.equal(sock.ev.listenerCount('connection.update'), 0);
});

test('an asynchronous 463 refusal suspends subsequent application sends', async t => {
  const f = setup(t), policy = await connected(f);
  const sock = { ev: new EventEmitter(), sendMessage() { throw new Error('must not send'); } };
  policy.observeSocket(sock, () => {});
  sock.ev.emit('messages.update', [{ update: { messageStubParameters: ['463 account restricted'] } }]);
  assert.throws(() => sock.sendMessage('customer', {}), /restricted/);
});

test('direct send rejections durably suspend the account without replaying the failed submission', async t => {
  for (const asynchronous of [true, false]) {
    const f = setup(t), policy = await connected(f); let submitted = 0;
    const error = Object.assign(new Error('fixture refusal'), { output: { statusCode: asynchronous ? 463 : 475 } });
    const sock = { ev: new EventEmitter(), sendMessage() {
      submitted++;
      if (asynchronous) return Promise.reject(error);
      throw error;
    } };
    policy.observeSocket(sock, () => {});
    if (asynchronous) await assert.rejects(sock.sendMessage('fixture', {}), error);
    else assert.throws(() => sock.sendMessage('fixture', {}), error);
    assert.throws(() => sock.sendMessage('fixture', {}), /restricted/);
    await assert.rejects(f.make().beforeOpen({ sleep: f.sleep }), /restricted/);
    assert.equal(submitted, 1);
  }
});

test('an ordinary group permission error does not create an account restriction', async t => {
  const f = setup(t), policy = await connected(f);
  const sock = { ev: new EventEmitter(), sendMessage: async () => { throw Object.assign(new Error('forbidden'), { output: { statusCode: 403 } }); } };
  policy.observeSocket(sock, () => {});
  await assert.rejects(sock.sendMessage('fixture', {}), /forbidden/);
  assert.equal(readWhatsAppRecovery('ads', f.root).state, 'healthy');
});

test('corrupt recovery state blocks sends and connection attempts without leaking raw data', async t => {
  const f = setup(t), policy = await connected(f);
  fs.writeFileSync(f.file, '{private-auth-fixture');
  assert.throws(() => policy.assertCanSend(), /unavailable/);
  await assert.rejects(f.make().beforeOpen({ sleep: f.sleep }), /unavailable/);
  const result = publicWhatsAppRecovery('ads', f.root);
  assert.equal(result.state, 'unavailable');
  assert.doesNotMatch(JSON.stringify(result), /private-auth-fixture|credentials/);
});

test('retiring owners cannot overwrite replacement recovery decisions', async t => {
  const f = setup(t), old = await connected(f);
  const next = await connected(f, f.make());
  next.failure({ statusCode: 401 });
  old.failure({ statusCode: 500 });
  assert.equal(readWhatsAppRecovery('ads', f.root).state, 'auth_required');
});

function native(f, extra = {}) {
  const timers = [];
  const scope = {
    genaieCreateWhatsAppRecovery: params => createWhatsAppRecovery({ ...params, root: f.root, now: f.now, random: () => 0.5 }),
    genaieRefreshWhatsAppWebVersion() {}, genaieNoteWhatsAppWebVersionConnected() {},
    genaieWhatsAppSecurityStatus: () => ({}),
    genaieCreateRecoveryAudit: () => () => {},
    genaieNoteWhatsAppLogin: (authDir, options) => noteWhatsAppLogin(authDir, { ...options, root: f.root }),
    DEFAULT_WHATSAPP_SOCKET_TIMING: {}, sleepWithAbort: f.sleep,
    Date: { now: f.now }, setInterval: fn => { timers.push(fn); return timers.length; }, clearInterval() {},
    getStatusCode: error => error?.output?.statusCode, formatError: () => 'fixture',
    createDeferred: () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; },
    readWebAuthExistsForDecision: async () => ({ outcome: 'stable', exists: true }),
    waitForCredsSaveQueueWithTimeout: async () => 'saved', WhatsAppAuthUnstableError: Error,
    logoutWeb: async () => { throw new Error('automatic credential deletion is forbidden'); },
    info: x => x, ...extra,
  };
  const source = patchWhatsAppConnectionRecovery(fixtureSource).replace(/^import .*;\n/gm, '');
  const exports = new Function(...Object.keys(scope), source + ';return {WhatsAppConnectionController,waitForWhatsAppLoginResult};')(...Object.values(scope));
  const controller = new exports.WhatsAppConnectionController({ accountId: 'ads', authDir: f.authDir, keepAlive: true,
    heartbeatSeconds: 60, transportTimeoutMs: 300_000, messageTimeoutMs: 1_800_000, watchdogCheckMs: 60_000,
    reconnectPolicy: { maxAttempts: 12 }, sleep: f.sleep });
  return { ...exports, controller, timers };
}

test('the real native watchdog ignores application silence while transport frames are current', t => {
  const f = setup(t), n = native(f), closes = [];
  const connection = { startedAt: f.now(), lastInboundAt: null, lastTransportActivityAt: f.now(),
    openedAfterRecentInbound: true, listener: {}, resolveClose: reason => closes.push(reason) };
  n.controller.current = connection;
  n.controller.startTimers(connection, {});
  f.advance(3 * 60 * 60_000); connection.lastTransportActivityAt = f.now();
  n.timers[1](); assert.equal(closes.length, 0);
  f.advance(300_001); n.timers[1](); assert.equal(closes.length, 1);
});

test('native decisions preserve planned stops and use durable policy for failures', async t => {
  const f = setup(t), { controller } = native(f);
  await connected(f, controller.genaieRecovery);
  assert.equal(controller.resolveCloseDecision('aborted'), 'aborted');
  assert.equal(readWhatsAppRecovery('ads', f.root).failures.length, 0);
  assert.equal(controller.resolveCloseDecision({ status: 401, isLoggedOut: true }).action, 'stop');
  assert.equal(controller.resolveSetupErrorDecision(Object.assign(new Error(), { output: { statusCode: 401 } })).action, 'stop');
});

test('native pairing waits for credential persistence and permits only one 515 restart', async t => {
  const f = setup(t); let persisted = false, attempts = 0, sockets = 0;
  const { waitForWhatsAppLoginResult } = native(f);
  const run = repeat => waitForWhatsAppLoginResult({ sock: { end() {} }, authDir: f.authDir,
    runtime: { log() {} }, waitForCredentialPersistence: async () => { persisted = true; },
    waitForConnection: async () => { if (++attempts === 1 || repeat) throw { output: { statusCode: 515 } }; },
    createSocket: async () => { assert.equal(persisted, true); sockets++; return { end() {} }; } });
  assert.equal((await run(false)).outcome, 'connected'); assert.equal(sockets, 1);
  attempts = 0; sockets = 0; persisted = false;
  assert.equal((await run(true)).outcome, 'failed'); assert.equal(sockets, 1);
});

test('native pairing logout does not erase credentials or create another socket', async t => {
  const f = setup(t), { waitForWhatsAppLoginResult } = native(f);
  const result = await waitForWhatsAppLoginResult({ sock: { end() {} }, authDir: f.authDir,
    waitForConnection: async () => { throw { output: { statusCode: 401 } }; },
    createSocket: async () => { throw new Error('unexpected restart'); } });
  assert.equal(result.outcome, 'logged-out');
  assert.equal(fs.readFileSync(path.join(f.authDir, 'creds.json'), 'utf8'), 'private-auth-fixture');
  assert.equal(readWhatsAppRecovery('ads', f.root).state, 'auth_required');
});

test('recovery patch is idempotent and matches the installed controller', { skip: !process.env.GENAIE_WHATSAPP_ROOT }, () => {
  const root = path.join(process.env.GENAIE_WHATSAPP_ROOT, 'dist/.setup');
  const sources = fs.readdirSync(root).filter(n => n.endsWith('.mjs')).map(n => fs.readFileSync(path.join(root, n), 'utf8'))
    .filter(s => s.includes('var WhatsAppConnectionController = class {'));
  assert.equal(sources.length, 1);
  const patched = patchWhatsAppConnectionRecovery(sources[0]);
  assert.equal(patchWhatsAppConnectionRecovery(patched), patched);
  assert.throws(() => patchWhatsAppConnectionRecovery(sources[0].replace('resolveCloseDecision(reason)', 'changedDecision(reason)')), /contract changed/);
});

test('a later restriction invalidates a previously reviewed paused recovery request', async t => {
  const f = setup(t), policy = await connected(f);
  policy.failure({ statusCode: 463 });
  requestWhatsAppRecovery('ads', { root: f.root, now: f.now(), reviewed: true });
  const marker = path.join(f.root, 'runtime/whatsapp-recovery/ads.restriction.json');
  fs.writeFileSync(marker, JSON.stringify({ version: 1, id: 'a-new-policy-incident' }));
  assert.equal(publicWhatsAppRecovery('ads', f.root, f.now()).operatorAction, 'review_restriction');
  await assert.rejects(f.make().beforeOpen({ sleep: f.sleep }), /restricted/);
});

test('an external campaign restriction closes the affected transport on its next healthy frame', async t => {
  const f = setup(t), policy = await connected(f), closes = [];
  const sock = { ev: new EventEmitter(), ws: new EventEmitter(), sendMessage() {} };
  policy.observeSocket(sock, reason => closes.push(reason));
  fs.writeFileSync(path.join(f.root, 'runtime/whatsapp-recovery/ads.restriction.json'), JSON.stringify({ version: 1, id: 'campaign-incident' }));
  sock.ws.emit('frame');
  assert.equal(closes[0].status, 463);
  assert.throws(() => policy.assertCanSend(), /restricted/);
  assert.equal(readWhatsAppRecovery('default', f.root).state, 'healthy');
});


test('unknown setup errors still spend the durable automatic recovery budget', async t => {
  const f = setup(t), { controller } = native(f);
  await connected(f, controller.genaieRecovery);
  for (const delay of [2000, 5000, 15000, 30000, 60000, RECOVERY_WINDOW_MS]) {
    const decision = controller.resolveSetupErrorDecision(new Error('private provider detail'));
    assert.equal(decision.delayMs, delay);
    assert.equal(decision.normalized.statusLabel, 'unknown');
    assert.doesNotMatch(JSON.stringify(decision), /private provider detail/);
    await controller.genaieRecovery.beforeOpen({ sleep: f.sleep });
  }
});

test('installed operational hints retain credentials for compatibility and conflict failures', { skip: !process.env.GENAIE_WHATSAPP_ROOT }, () => {
  const directory = path.join(process.env.GENAIE_WHATSAPP_ROOT, 'dist/.setup');
  const source = fs.readdirSync(directory).filter(n => /^monitor-.*\.mjs$/.test(n)).map(n => fs.readFileSync(path.join(directory, n), 'utf8'))
    .find(s => s.includes('async function monitorWebChannel('));
  assert.ok(source);
  const patched = patchWhatsAppRecoveryHints(source);
  assert.equal(patchWhatsAppRecoveryHints(patched), patched);
  assert.doesNotMatch(patched, /To force a fresh QR|Relink with/);
  assert.match(patched, /resolve competing owners/);
});


test('the installed CLI no longer claims preserved credentials were cleared', { skip: !process.env.GENAIE_WHATSAPP_ROOT }, () => {
  const directory = path.join(process.env.GENAIE_WHATSAPP_ROOT, 'dist/.setup');
  const source = fs.readdirSync(directory).filter(n => /^login-.*\.mjs$/.test(n)).map(n => fs.readFileSync(path.join(directory, n), 'utf8'))
    .find(s => s.includes('Session logged out; cache cleared. Re-run login.'));
  assert.ok(source);
  const patched = patchWhatsAppLoginHints(source);
  assert.equal(patchWhatsAppLoginHints(patched), patched);
  assert.doesNotMatch(patched, /Cleared cached web session|cache cleared/);
  assert.match(patched, /saved credentials preserved/);
});


test('native restrictions persist hashed group fences outside the live roster', async t => {
  const f = setup(t);
  const directory = path.join(f.root, 'runtime/whatsapp-groups'); fs.mkdirSync(directory, { recursive: true });
  const inventory = path.join(directory, 'ads.json');
  fs.writeFileSync(inventory, JSON.stringify({ groups: { '1@g.us': {}, '2@g.us': {} } }));
  recordWhatsAppRestriction('ads', f.root);
  const file = path.join(f.root, 'runtime/whatsapp-recovery/ads.restriction.json');
  const marker = JSON.parse(fs.readFileSync(file));
  assert.equal(marker.groups.length, 2);
  assert.ok(marker.groups.every(key => /^[0-9a-f]{64}$/.test(key)));
  assert.doesNotMatch(fs.readFileSync(file, 'utf8'), /1@g\.us|2@g\.us/);
  fs.unlinkSync(inventory);
  await assert.rejects(f.make().beforeOpen({ sleep: f.sleep }), /restricted/);
  assert.deepEqual(JSON.parse(fs.readFileSync(file)).groups, marker.groups);
});

test('socket attestations contain only effective versions and are cleared before the next socket', async t => {
  const f = setup(t); let policy = f.make();
  await policy.beforeOpen({ sleep: f.sleep });
  policy.connected({ securityProfile: 'patched-transport-v2', baileysVersion: '7.0.2', libsignalVersion: '6.0.1', private: 'private-fixture' });
  assert.deepEqual(readWhatsAppRecovery('ads', f.root).transport, {
    securityProfile: 'patched-transport-v2', baileysVersion: '7.0.2', libsignalVersion: '6.0.1' });
  assert.doesNotMatch(fs.readFileSync(f.file, 'utf8'), /private-fixture/);
  policy = f.make(); await policy.beforeOpen({ sleep: f.sleep });
  assert.equal(readWhatsAppRecovery('ads', f.root).transport, null);
});
