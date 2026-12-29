import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { ACCOUNT_ID, createAccountController, ControlError, readAccountIdentity } from './console_accounts.mjs';

function fixture(options = {}) {
  // `accounts: {}` is a workspace that has made no lines: the gateway invents a
  // `default` for it, which is exactly what the console has to tell apart.
  const accounts = options.accounts ?? {
    default: { enabled: true }, ads: { enabled: true, dmPolicy: 'disabled' },
  };
  let config = { gateway: { auth: { token: '__OPENCLAW_REDACTED__' } },
    channels: { whatsapp: { enabled: true, dmPolicy: 'open', accounts } } };
  let revision = 1;
  const calls = [];
  const timers = new Set();
  const pairing = new Set();
  const states = options.states ?? { default: { linked: true, running: true, connected: true }, ads: { linked: true, running: true, connected: true } };
  const gateway = {
    async request(method, params) {
      calls.push({ method, params });
      if (method === 'config.get') return { valid: true, hash: String(revision), parsed: structuredClone(config), config: structuredClone(config), configRevisionHash: 'applied', appliedConfigHash: options.unapplied ? 'previous' : 'applied' };
      if (method === 'config.set') {
        if (options.conflict) throw new ControlError(409, 'Configuration changed. Refresh status before retrying.');
        assert.equal(params.baseHash, String(revision));
        config = JSON.parse(params.raw); revision++;
        for (const id of Object.keys(config.channels.whatsapp.accounts ?? {})) states[id] ??= { linked: false, running: false, connected: false };
        return { ok: true };
      }
      if (method === 'channels.status') return { partial: options.partial, channelAccounts: { whatsapp: Object.entries(states).map(([accountId, row]) => ({ accountId, ...row, self: { e164: '+263123456789' } })) } };
      const row = states[params.accountId];
      if (method === 'channels.stop') { row.running = false; row.connected = false; return { stopped: true }; }
      if (method === 'channels.start') { row.running = config.channels.whatsapp.accounts[params.accountId].enabled; row.connected = row.linked && row.running; return { started: row.running }; }
      if (method === 'channels.logout') { row.linked = false; return { cleared: true }; }
      if (method === 'web.login.start') { pairing.add(params.accountId); return { qrDataUrl: 'data:image/png;base64,YQ==' }; }
      if (method === 'web.login.wait') {
        if (!pairing.has(params.accountId)) return { connected: false, message: 'No active WhatsApp login in progress.' };
        if (options.nativePairing) return { connected: false, message: 'Still waiting for the QR scan.' };
        pairing.delete(params.accountId);
        if (options.waitError) return { connected: false, message: 'WhatsApp login failed: private gateway detail' };
        row.linked = true;
        return { connected: true };
      }
      throw new Error('Unexpected method');
    },
  };
  const controller = createAccountController(gateway, { publishRoster: async () => {}, ...options,
    schedule: (callback, delay) => { const timer = { callback, delay }; timers.add(timer); return timer; },
    cancel: timer => timers.delete(timer),
    readIdentity: async (_config, id) => ({ linked: states[id]?.linked ?? false, number: null }) });
  const tick = async () => {
    const timer = timers.values().next().value;
    if (!timer) return;
    timers.delete(timer);
    await timer.callback();
  };
  const poll = async sessionId => { await tick(); return controller.dispatch({ action: 'link-status', sessionId }); };
  return { controller, calls, states, gateway, pairing, timers, tick, poll, config: () => config };
}

test('pause stops activity, keeps login and policies, and a new controller can start it', async () => {
  const f = fixture();
  const paused = await f.controller.dispatch({ action: 'pause', accountId: 'ads' });
  assert.equal(paused.accounts.find((a) => a.id === 'ads').enabled, false);
  assert.deepEqual(f.states.ads, { linked: true, running: false, connected: false });
  assert.deepEqual(f.states.default, { linked: true, running: true, connected: true });
  assert.equal(f.config().channels.whatsapp.accounts.ads.dmPolicy, 'disabled');
  assert.equal(f.calls.some((c) => c.method === 'channels.logout'), false);
  const restarted = createAccountController(f.gateway, { publishRoster: async () => {}, readIdentity: async () => ({ linked: true, number: null }) });
  await restarted.dispatch({ action: 'start', accountId: 'ads' });
  assert.equal(f.states.ads.connected, true);
  assert.equal(f.calls.some((c) => c.method === 'web.login.start'), false);
  assert.equal(f.config().gateway.auth.token, '__OPENCLAW_REDACTED__');
});

test('unlink clears login but retains account config and requires Link before Start', async () => {
  const f = fixture();
  const result = await f.controller.dispatch({ action: 'unlink', accountId: 'default' });
  assert.equal(result.accounts.find((a) => a.id === 'default').linked, false);
  assert.equal(f.config().channels.whatsapp.accounts.default.enabled, false);
  await assert.rejects(f.controller.dispatch({ action: 'start', accountId: 'default' }), /Use Link/);
});

test('new account pairing starts with replies disabled and activates after scan', async () => {
  const f = fixture();
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  assert.equal(session.state, 'waiting');
  assert.equal(f.config().channels.whatsapp.accounts.sales.enabled, false);
  assert.equal(f.config().channels.whatsapp.accounts.sales.dmPolicy, 'disabled');
  const again = await f.controller.dispatch({ action: 'link', accountId: 'sales' });
  assert.equal(again.id, session.id);
  assert.equal(f.calls.filter((c) => c.method === 'web.login.start').length, 1);
  await assert.rejects(f.controller.dispatch({ action: 'pause', accountId: 'sales' }), /pairing attempt/);
  const linked = await f.poll(session.id);
  assert.equal(linked.state, 'connected');
  assert.equal(linked.qrDataUrl, null);
  assert.equal(f.states.sales.connected, true);
  assert.equal(f.config().channels.whatsapp.accounts.sales.dmPolicy, 'disabled');
});

test('pairing failure hides QR and never exposes upstream messages', async () => {
  const f = fixture({ waitError: true });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'ads' });
  const failed = await f.poll(session.id);
  assert.equal(failed.state, 'failed');
  assert.equal(failed.qrDataUrl, null);
  assert.equal(JSON.stringify(failed).includes('private'), false);
});

test('temporary wait failures retain the same QR and allow a slow scan to finish', async () => {
  let now = 0;
  const f = fixture({ now: () => now });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  let unavailable = true;
  f.gateway.request = async (method, params) => {
    if (method === 'web.login.wait' && unavailable) throw new ControlError(502, 'Gateway operation could not be confirmed.');
    return request(method, params);
  };
  assert.equal((await f.poll(session.id)).state, 'waiting');
  const resumed = await f.controller.dispatch({ action: 'link', accountId: 'sales' });
  assert.equal(resumed.id, session.id);
  assert.equal(resumed.qrDataUrl, session.qrDataUrl);
  now = 150_000;
  unavailable = false;
  assert.equal((await f.poll(session.id)).state, 'connected');
  assert.equal(f.calls.filter(c => c.method === 'web.login.start').length, 1);
});

test('scan confirmation survives a failed activation status read without waiting on a consumed login', async () => {
  const f = fixture();
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  let unavailable = true;
  f.gateway.request = async (method, params) => {
    if (method === 'channels.status' && unavailable) throw new ControlError(503, 'Status temporarily unavailable.');
    return request(method, params);
  };
  assert.equal((await f.poll(session.id)).state, 'waiting');
  const resumed = await f.controller.dispatch({ action: 'link', accountId: 'sales' });
  assert.equal(resumed.id, session.id);
  assert.equal(resumed.state, 'waiting');
  assert.equal(resumed.qrDataUrl, null);
  unavailable = false;
  assert.equal((await f.poll(session.id)).state, 'connected');
  assert.equal(f.calls.filter(c => c.method === 'web.login.wait').length, 1);
  assert.equal(f.calls.filter(c => c.method === 'web.login.start').length, 1);
});

test('a running channel still connecting stays pending and is not started again', async () => {
  const f = fixture();
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  f.gateway.request = async (method, params) => {
    const result = await request(method, params);
    if (method === 'channels.start') f.states.sales.connected = false;
    return result;
  };
  for (let poll = 0; poll < 3; poll++) {
    const pending = await f.poll(session.id);
    assert.equal(pending.state, 'waiting');
    assert.equal(pending.qrDataUrl, null);
  }
  f.states.sales.connected = true;
  assert.equal((await f.poll(session.id)).state, 'connected');
  assert.equal(f.calls.filter(c => c.method === 'channels.start').length, 1);
  assert.equal(f.calls.filter(c => c.method === 'web.login.wait').length, 1);
});

test('lost start acknowledgement is reconciled without replaying the start', async () => {
  const f = fixture();
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  f.gateway.request = async (method, params) => {
    const result = await request(method, params);
    if (method === 'channels.start') throw new ControlError(502, 'Start acknowledgement lost.');
    return result;
  };
  assert.equal((await f.poll(session.id)).state, 'waiting');
  assert.equal((await f.poll(session.id)).state, 'connected');
  assert.equal(f.calls.filter(c => c.method === 'channels.start').length, 1);
});

test('lost native login success is recovered from live linked status', async () => {
  const f = fixture();
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  let loseAck = true;
  f.gateway.request = async (method, params) => {
    const result = await request(method, params);
    if (method === 'web.login.wait' && loseAck) {
      loseAck = false;
      throw new ControlError(502, 'Login acknowledgement lost.');
    }
    return result;
  };
  assert.equal((await f.poll(session.id)).state, 'waiting');
  assert.equal((await f.poll(session.id)).state, 'connected');
  assert.equal(f.calls.filter(c => c.method === 'web.login.start').length, 1);
});

test('a missing native login without a linked account expires without activation', async () => {
  const f = fixture();
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  f.pairing.delete('sales');
  const expired = await f.poll(session.id);
  assert.equal(expired.state, 'expired');
  assert.equal(expired.qrDataUrl, null);
  assert.equal(f.calls.some(c => c.method === 'channels.start'), false);
});

test('QR expires without restarting the gateway login on every status poll', async () => {
  let now = 0;
  const f = fixture({ now: () => now });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'ads' });
  now = 180_001;
  const expired = await f.controller.dispatch({ action: 'link-status', sessionId: session.id });
  assert.equal(expired.state, 'expired');
  assert.equal(expired.qrDataUrl, null);
  assert.equal(f.calls.filter((c) => c.method === 'web.login.start').length, 1);
});

test('server worker completes pairing without browser polls and status reads make no gateway calls', async () => {
  const f = fixture();
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const before = f.calls.length;
  for (let i = 0; i < 4; i++) {
    assert.equal((await f.controller.dispatch({ action: 'link-status', sessionId: session.id })).state, 'waiting');
  }
  assert.equal(f.calls.length, before);
  await f.tick(); // The server timer, with no status request from a browser.
  assert.equal(f.states.sales.connected, true);
  assert.equal(f.timers.size, 0);
  const after = f.calls.length;
  assert.equal((await f.controller.dispatch({ action: 'link-status', sessionId: session.id })).state, 'connected');
  assert.equal(f.calls.length, after);
});

test('a late scan gets a fixed five-minute activation deadline independent of QR expiry', async () => {
  let now = 0;
  const f = fixture({ now: () => now });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  assert.equal(Date.parse(session.expiresAt), 180_000);
  const request = f.gateway.request.bind(f.gateway);
  f.gateway.request = async (method, params) => {
    const result = await request(method, params);
    if (method === 'channels.start') f.states.sales.connected = false;
    return result;
  };
  now = 179_000;
  const activating = await f.poll(session.id);
  assert.equal(activating.state, 'waiting');
  assert.equal(activating.qrDataUrl, null);
  assert.equal(Date.parse(activating.expiresAt), 479_000);
  for (now of [181_000, 300_000, 478_999]) {
    const pending = await f.poll(session.id);
    assert.equal(pending.state, 'waiting');
    assert.equal(pending.expiresAt, activating.expiresAt);
  }
  now = 479_000;
  assert.equal((await f.poll(session.id)).state, 'expired');
  assert.equal(f.timers.size, 0);
  assert.equal(f.calls.filter(c => c.method === 'web.login.start').length, 1);
  assert.equal(f.calls.filter(c => c.method === 'channels.start').length, 1);
});

test('unscanned attempts expire on the server timer with no further gateway work', async () => {
  let now = 0;
  const f = fixture({ now: () => now, nativePairing: true });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  await f.tick();
  const calls = f.calls.length;
  now = 180_000;
  await f.tick();
  assert.equal(f.calls.length, calls);
  assert.equal(f.timers.size, 0);
  assert.equal((await f.controller.dispatch({ action: 'link-status', sessionId: session.id })).state, 'expired');
});

test('worker retries back off to fifteen seconds and reset after a successful read', async () => {
  const f = fixture({ nativePairing: true });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  let fail = true;
  f.gateway.request = async (method, params) => {
    if (method === 'web.login.wait' && fail) throw new ControlError(502, 'Private transport diagnostic');
    return request(method, params);
  };
  for (const expected of [4000, 8000, 15_000, 15_000]) {
    const pending = await f.poll(session.id);
    assert.equal(pending.state, 'waiting');
    assert.equal(pending.qrDataUrl, session.qrDataUrl);
    assert.equal(JSON.stringify(pending).includes('Private'), false);
    assert.equal(f.timers.values().next().value.delay, expected);
  }
  fail = false;
  await f.tick();
  assert.equal(f.timers.values().next().value.delay, 2000);
});

test('worker and account operations cannot overlap, while cached status stays available', async () => {
  const f = fixture();
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  let release, entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const blocked = new Promise(resolve => { release = resolve; });
  const request = f.gateway.request.bind(f.gateway);
  f.gateway.request = async (method, params) => {
    if (method === 'web.login.wait') { entered(); await blocked; }
    return request(method, params);
  };
  const tick = f.tick();
  await waiting;
  const before = f.calls.length;
  assert.equal((await f.controller.dispatch({ action: 'link-status', sessionId: session.id })).state, 'waiting');
  await assert.rejects(f.controller.dispatch({ action: 'pause', accountId: 'ads' }), error => error.status === 409);
  assert.equal(f.calls.length, before);
  release();
  await tick;
  assert.equal((await f.controller.dispatch({ action: 'link-status', sessionId: session.id })).state, 'connected');
  await f.controller.dispatch({ action: 'pause', accountId: 'ads' });
  assert.equal(f.states.ads.running, false);
});

test('a timer defers to an in-flight operator action instead of starting another gateway request', async () => {
  const f = fixture();
  await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  let release, entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const blocked = new Promise(resolve => { release = resolve; });
  let first = true;
  f.gateway.request = async (method, params) => {
    if (method === 'config.get' && first) { first = false; entered(); await blocked; }
    return request(method, params);
  };
  const list = f.controller.dispatch({ action: 'list' });
  await waiting;
  const before = f.calls.length;
  await f.tick();
  assert.equal(f.calls.length, before);
  assert.equal(f.timers.size, 1);
  release();
  await list;
  await f.tick();
  assert.equal(f.states.sales.connected, true);
});

test('closing the controller cancels timers and prevents activation after an in-flight wait', async () => {
  const f = fixture();
  await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  let release, entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const blocked = new Promise(resolve => { release = resolve; });
  f.gateway.request = async (method, params) => {
    if (method === 'web.login.wait') { entered(); await blocked; }
    return request(method, params);
  };
  const tick = f.tick();
  await waiting;
  const closing = f.controller.close();
  release();
  await Promise.all([tick, closing]);
  assert.equal(f.timers.size, 0);
  assert.equal(f.calls.some(c => c.method === 'channels.start'), false);
  await assert.rejects(f.controller.dispatch({ action: 'list' }), /closed/);
});

test('expiry during an activation config read prevents a late enable or start', async () => {
  let now = 0;
  const f = fixture({ now: () => now });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  const request = f.gateway.request.bind(f.gateway);
  f.gateway.request = async (method, params) => {
    if (method === 'config.get') now = 300_000;
    return request(method, params);
  };
  assert.equal((await f.poll(session.id)).state, 'expired');
  assert.equal(f.config().channels.whatsapp.accounts.sales.enabled, false);
  assert.equal(f.calls.some(c => c.method === 'channels.start'), false);
  assert.equal(f.timers.size, 0);
});

test('kill switch blocks Start and Link for default without changing configuration', async () => {
  const f = fixture({ killSwitch: true });
  for (const action of ['start', 'link']) await assert.rejects(f.controller.dispatch({ action, accountId: 'default' }), /REPLIES_DISABLED/);
  assert.equal(f.calls.some((c) => c.method === 'config.set'), false);
  assert.equal(f.calls.some((c) => c.method === 'web.login.wait'), false, 'kill switch checked before probing a native login that could start the channel');
});

test('configuration conflicts never proceed to runtime stop or retry a write', async () => {
  const f = fixture({ conflict: true });
  await assert.rejects(f.controller.dispatch({ action: 'pause', accountId: 'ads' }), /Configuration changed/);
  assert.equal(f.calls.filter((c) => c.method === 'config.set').length, 1);
  assert.equal(f.calls.some((c) => c.method === 'channels.stop'), false);
});

test('partial status and missing account IDs fail visibly', async () => {
  const f = fixture({ partial: true });
  await assert.rejects(f.controller.dispatch({ action: 'list' }), /incomplete/);
  await assert.rejects(f.controller.dispatch({ action: 'pause', accountId: 'unknown' }), /does not exist/);
  for (const id of ['../default', '__proto__', 'constructor', 'prototype', 'UPPER']) assert.equal(ACCOUNT_ID.test(id), false);
});

test('identity projection reads only presence and phone number, including paused accounts', async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), 'console-identity-'));
  try {
    const config = { channels: { whatsapp: { accounts: { ads: { enabled: false, authDir: directory } } } } };
    assert.deepEqual(await readAccountIdentity(config, 'ads'), { linked: false, number: null });
    await writeFile(path.join(directory, 'creds.json'), JSON.stringify({ me: { id: '263123456789:4@s.whatsapp.net' }, secret: 'never returned' }));
    assert.deepEqual(await readAccountIdentity(config, 'ads'), { linked: true, number: '+263123456789' });
    await writeFile(path.join(directory, 'creds.json'), '{broken');
    assert.deepEqual(await readAccountIdentity(config, 'ads'), { linked: null, number: null });
  } finally { await rm(directory, { recursive: true, force: true }); }
});

// A process restart loses API sessions, but must not overlook a gateway QR socket.
test('native pairing blocks conflicting controls after API session loss', async () => {
  const f = fixture({ nativePairing: true });
  f.pairing.add('ads');
  for (const action of ['pause', 'unlink', 'start']) {
    await assert.rejects(f.controller.dispatch({ action, accountId: 'ads' }), /pairing is still active/);
  }
  assert.equal(f.calls.some((c) => c.method === 'config.set'), false);
});


test('saved config waiting to apply never reports a paused account as current', async () => {
  const f = fixture({ unapplied: true });
  await assert.rejects(f.controller.dispatch({ action: 'list' }), /still being applied/);
});

test('a config write during status collection invalidates the observation', async () => {
  const f = fixture();
  const original = f.gateway.request;
  f.gateway.request = async (method, params) => {
    const response = await original(method, params);
    if (method === 'channels.status') {
      const snapshot = await original('config.get');
      snapshot.parsed.channels.whatsapp.accounts.ads.enabled = false;
      await original('config.set', { baseHash: snapshot.hash, raw: JSON.stringify(snapshot.parsed) });
    }
    return response;
  };
  await assert.rejects(f.controller.dispatch({ action: 'list' }), /changed during the status read/);
});

test('does not invent a default account when only named accounts exist', async () => {
  const f = fixture();
  delete f.config().channels.whatsapp.accounts.default;
  assert.deepEqual((await f.controller.dispatch({ action: 'list' })).accounts.map((a) => a.id), ['ads']);
  await assert.rejects(f.controller.dispatch({ action: 'unlink', accountId: 'default' }), /does not exist/);
});

test('shared authDir phone identity matches the configured gateway storage', async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), 'console-shared-identity-'));
  try {
    await writeFile(path.join(directory, 'creds.json'), JSON.stringify({ me: { id: '263123456789:1@s.whatsapp.net' } }));
    const config = { channels: { whatsapp: { authDir: directory, accounts: { ads: { enabled: false } } } } };
    assert.deepEqual(await readAccountIdentity(config, 'ads'), { linked: true, number: '+263123456789' });
  } finally { await rm(directory, { recursive: true, force: true }); }
});


test('invalid JSON account IDs are refused before a configuration write', async () => {
  const f = fixture();
  for (const accountId of [123, ['sales'], null]) {
    await assert.rejects(f.controller.dispatch({ action: 'link', accountId, create: true }), /account ID/);
  }
  assert.equal(f.calls.some((c) => c.method === 'config.set'), false);
});

test('external edits after runtime acknowledgement do not falsely confirm Start or Pause', async () => {
  for (const action of ['start', 'pause']) {
    const f = fixture();
    const original = f.gateway.request;
    f.gateway.request = async (method, params) => {
      const result = await original(method, params);
      if (method === (action === 'start' ? 'channels.start' : 'channels.stop')) {
        f.config().channels.whatsapp.accounts.ads.enabled = action !== 'start';
        if (action === 'start') f.states.ads.running = false;
      }
      return result;
    };
    await assert.rejects(f.controller.dispatch({ action, accountId: 'ads' }), /operation is not confirmed/);
  }
});

test('a workspace with no lines is told its default account is not configured', async () => {
  const f = fixture({ accounts: {}, states: {} });
  const { accounts } = await f.controller.dispatch({ action: 'list' });
  assert.deepEqual(accounts.map((a) => [a.id, a.configured]), [['default', false]]);
});

test('the template accounts of an existing bot are reported as configured', async () => {
  const f = fixture();
  const { accounts } = await f.controller.dispatch({ action: 'list' });
  assert.deepEqual(accounts.map((a) => [a.id, a.configured]), [['default', true], ['ads', true]]);
});

test('the first line can be created even though the gateway already names it', async () => {
  // accountIds() invents `default` for a bot with no accounts, so creating it
  // must be judged on the configured ids -- otherwise the very first line a
  // workspace makes would be refused as already existing.
  const f = fixture({ accounts: {}, states: {} });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'default', create: true });
  assert.equal(session.accountId, 'default');
  // It inherits the channel's own policies, as the seeded `default` used to,
  // so a new workspace's only line still answers its customers.
  assert.deepEqual(f.config().channels.whatsapp.accounts.default, { enabled: false });
  const { accounts } = await f.controller.dispatch({ action: 'list' });
  assert.equal(accounts.find((a) => a.id === 'default').configured, true);
});

test('a line added after the first answers nobody until it is told to', async () => {
  const f = fixture();
  await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  assert.deepEqual(f.config().channels.whatsapp.accounts.sales,
    { enabled: false, dmPolicy: 'disabled', groupPolicy: 'disabled' });
  await assert.rejects(f.controller.dispatch({ action: 'link', accountId: 'ads', create: true }),
    (error) => error.status === 409 && /already exists/.test(error.message));
});


test('an already connected start or link keeps its current discovery generation', async () => {
  const changes = [];
  const f = fixture({ publishRoster: async (...args) => changes.push(args) });
  await f.controller.dispatch({ action: 'start', accountId: 'default' });
  await f.controller.dispatch({ action: 'link', accountId: 'ads' });
  assert.deepEqual(changes, []);
});

test('deletion confirms logout then removes only the requested authored account', async () => {
  const f = fixture();
  const before = structuredClone(f.config());
  assert.equal((await f.controller.dispatch({ action: 'delete-check', accountId: 'ads' })).exists, true);
  await f.controller.dispatch({ action: 'delete-unlink', accountId: 'ads' });
  await f.controller.dispatch({ action: 'forget', accountId: 'ads' });
  assert.equal(f.config().channels.whatsapp.accounts.ads, undefined);
  assert.deepEqual(f.config().channels.whatsapp.accounts.default, before.channels.whatsapp.accounts.default);
  assert.deepEqual(f.config().gateway, before.gateway);
  assert.equal((await f.controller.dispatch({ action: 'list' })).accounts.some((a) => a.id === 'ads'), false);
  await f.controller.dispatch({ action: 'forget', accountId: 'ads' });
});
test('deleting the final default leaves only an unconfigured unlinked placeholder', async () => {
  const f = fixture({ accounts: { default: { enabled: true } }, states: { default: { linked: true, connected: true, running: true } } });
  await f.controller.dispatch({ action: 'delete-unlink', accountId: 'default' });
  await f.controller.dispatch({ action: 'forget', accountId: 'default' });
  const fresh = createAccountController(f.gateway, { readIdentity: async () => ({ linked: false, number: null }) });
  const result = await fresh.dispatch({ action: 'list' });
  assert.equal(result.accounts[0].configured, false);
  assert.equal(result.accounts[0].linked, false);
  assert.equal(result.accounts[0].number, null);
  assert.deepEqual(f.config().channels.whatsapp.accounts, {});
  await fresh.dispatch({ action: 'link', accountId: 'default', create: true });
});
test('delete cannot bypass pairing, unconfirmed logout, or config hash conflicts', async () => {
  const f = fixture();
  await f.controller.dispatch({ action: 'link', accountId: 'sales', create: true });
  await assert.rejects(f.controller.dispatch({ action: 'delete-check', accountId: 'sales' }), /pairing attempt/);
  await assert.rejects(f.controller.dispatch({ action: 'forget', accountId: 'default' }), /login removal/);
  const conflict = fixture({ conflict: true });
  await assert.rejects(conflict.controller.dispatch({ action: 'delete-unlink', accountId: 'default' }), /Configuration changed/);
  assert.equal(conflict.calls.some((call) => call.method === 'channels.logout'), false);
});
test('a Firestore-only line does not create gateway settings during deletion', async () => {
  const f = fixture();
  const before = structuredClone(f.config());
  await f.controller.dispatch({ action: 'delete-unlink', accountId: 'absent' });
  await f.controller.dispatch({ action: 'forget', accountId: 'absent' });
  assert.deepEqual(f.config(), before);
});

test('shared and conflicting legacy auth directories refuse deletion before changes', async () => {
  const f = fixture({ accounts: { default: { enabled: true, authDir: '/shared' }, ads: { enabled: true, authDir: '/shared' } } });
  const before = structuredClone(f.config());
  await assert.rejects(f.controller.dispatch({ action: 'delete-check', accountId: 'ads' }), /shares a WhatsApp login/);
  assert.deepEqual(f.config(), before);
});

test('retrying deletion of an already unlinked line does not require another logout acknowledgement', async () => {
  const f = fixture({ states: { default: { linked: false, running: false, connected: false }, ads: { linked: false, running: false, connected: false } } });
  await f.controller.dispatch({ action: 'delete-unlink', accountId: 'ads' });
  assert.equal(f.calls.some((call) => call.method === 'channels.logout'), false);
  await f.controller.dispatch({ action: 'forget', accountId: 'ads' });
});

test('native pairing after API restart refuses deletion before changing gateway config', async () => {
  const f = fixture({ nativePairing: true });
  f.pairing.add('ads');
  const before = structuredClone(f.config());
  const restarted = createAccountController(f.gateway, { readIdentity: async () => ({ linked: true, number: null }) });
  await assert.rejects(restarted.dispatch({ action: 'delete-check', accountId: 'ads' }), /pairing is still active/);
  assert.deepEqual(f.config(), before);
});
test('lost logout acknowledgement cannot proceed to forgetting an account', async () => {
  const f = fixture();
  const request = f.gateway.request.bind(f.gateway);
  f.gateway.request = async (method, params) => method === 'channels.logout' ? { cleared: false, loggedOut: false } : request(method, params);
  await assert.rejects(f.controller.dispatch({ action: 'delete-unlink', accountId: 'ads' }), /Logout could not be confirmed/);
  assert.equal(f.config().channels.whatsapp.accounts.ads.enabled, false);
  assert.ok(f.config().channels.whatsapp.accounts.ads);
});

test('recovery restarts only the affected enabled account without touching credentials or configuration', async () => {
  const requests = [];
  const f = fixture({ recoveryStatus: () => ({ state: 'cooldown' }), retryRecovery: (...args) => requests.push(args) });
  await f.controller.dispatch({ action: 'recover', accountId: 'ads' });
  assert.deepEqual(requests, [['ads', { reviewed: false }]]);
  assert.deepEqual(f.calls.filter(c => ['channels.stop', 'channels.start'].includes(c.method)).map(c => [c.method, c.params.accountId]),
    [['channels.stop', 'ads'], ['channels.start', 'ads']]);
  assert.equal(f.calls.some(c => ['config.set', 'channels.logout', 'web.login.start'].includes(c.method)), false);
  assert.equal(f.states.default.connected, true);
});

test('reviewing recovery on a paused account preserves its deliberate stopped state', async () => {
  const requests = [];
  const f = fixture({ accounts: { ads: { enabled: false } }, states: { ads: { linked: true, running: false, connected: false } },
    recoveryStatus: () => ({ state: 'restricted' }), retryRecovery: (...args) => requests.push(args) });
  await assert.rejects(f.controller.dispatch({ action: 'recover', accountId: 'ads' }), /Review the WhatsApp restriction/);
  await f.controller.dispatch({ action: 'recover', accountId: 'ads', reviewed: true });
  assert.deepEqual(requests, [['ads', { reviewed: true }]]);
  assert.equal(f.config().channels.whatsapp.accounts.ads.enabled, false);
  assert.equal(f.calls.some(c => ['channels.start', 'channels.stop', 'config.set', 'channels.logout'].includes(c.method)), false);
});

test('authentication, kill switch and surviving native pairing block recovery', async () => {
  for (const options of [{ recoveryStatus: () => ({ state: 'auth_required' }) }, { killSwitch: true }]) {
    const f = fixture({ ...options, retryRecovery: () => assert.fail('must not request recovery') });
    await assert.rejects(f.controller.dispatch({ action: 'recover', accountId: 'default' }));
    assert.equal(f.calls.some(c => c.method === 'channels.stop'), false);
  }
  const f = fixture({ nativePairing: true, recoveryStatus: () => ({ state: 'retrying' }), retryRecovery: () => assert.fail('must not interrupt pairing') });
  f.pairing.add('ads');
  await assert.rejects(f.controller.dispatch({ action: 'recover', accountId: 'ads' }), /pairing is still active/);
  assert.equal(f.calls.some(c => c.method === 'channels.stop'), false);
});

test('pairing audit covers activation without exposing native QR data', async () => {
  const records = [], identities = [];
  const f = fixture({ createPairingAudit: context => { identities.push(context); return record => records.push(record); } });
  await f.controller.dispatch({ action: 'pause', accountId: 'ads' });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'ads' });
  assert.equal((await f.poll(session.id)).state, 'connected');
  assert.deepEqual(identities, [{ accountId: 'ads', runId: session.id }]);
  assert.deepEqual(records.map(r => r.stage), ['started', 'qr_received', 'login_confirmed', 'activation_started', 'activation_confirmed']);
  assert.doesNotMatch(JSON.stringify(records), /data:image|263123456789/);
  await f.controller.close();
});

test('unavailable pairing audit never changes account outcomes', async () => {
  const f = fixture({ createPairingAudit: () => () => { throw Error('audit storage unavailable'); } });
  await f.controller.dispatch({ action: 'pause', accountId: 'ads' });
  const session = await f.controller.dispatch({ action: 'link', accountId: 'ads' });
  assert.equal((await f.poll(session.id)).state, 'connected');
  await f.controller.close();
});
