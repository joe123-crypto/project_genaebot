import assert from 'node:assert/strict';
import fs from 'node:fs';
import { EventEmitter } from 'node:events';
import test from 'node:test';
import { createWhatsAppPairingAudit } from './whatsapp-pairing-audit.mjs';
import { patchWhatsAppPairingLogin, patchWhatsAppPairingSockets, patchWhatsAppPairingController,
  patchWhatsAppConnectionRecovery, patchWhatsAppSocketSecurity, patchWhatsAppWebVersion } from './whatsapp-lid-loader.mjs';

const fixture = name => fs.readFileSync(new URL(`./fixtures/whatsapp-${name}-2026.9.9.js`, import.meta.url), 'utf8');
function journal() {
  const records = []; let time = 1000, timeout, cancelled = false;
  const audit = createWhatsAppPairingAudit({ accountId: 'ads', attemptId: 'attempt-1',
    now: () => time, write: record => records.push(record),
    schedule: (fn, delay) => { assert.equal(delay, 180_000); timeout = fn; return 1; },
    cancel: () => { cancelled = true; } });
  return { audit, records, advance: ms => { time += ms; }, expire: () => timeout(), cancelled: () => cancelled };
}

test('native socket observers follow replacements and remove every listener at expiry', () => {
  const f = journal(), a = { ev: new EventEmitter() }, b = { ev: new EventEmitter() };
  f.audit.observe(a, { version: [2, 3000, 123456] });
  a.ev.emit('connection.update', { qr: 'secret QR', connection: 'connecting' });
  a.ev.emit('creds.update', { registered: true, privateKey: 'secret key' });
  a.ev.emit('creds.update', { registered: true });
  f.advance(2000);
  a.ev.emit('connection.update', { connection: 'close', lastDisconnect: { error: { output: { statusCode: 515 }, message: 'secret' } } });
  assert.equal(a.ev.listenerCount('creds.update'), 0);
  f.audit.observe(b, { version: [2, 3000, 123456], registered: true });
  b.ev.emit('connection.update', { connection: 'open' });
  f.expire(); f.audit.finish();
  assert.equal(b.ev.listenerCount('connection.update'), 0);
  assert.equal(b.ev.listenerCount('creds.update'), 0);
  assert.equal(f.records.filter(r => r.stage === 'registration_confirmed').length, 1);
  assert.equal(f.records.find(r => r.stage === 'socket_closed').statusCode, 515);
  assert.equal(f.records.find(r => r.stage === 'socket_closed').elapsedMs, 2000);
  assert.equal(f.records.find(r => r.stage === 'socket_open').socketGeneration, 2);
  assert.equal(f.records.at(-1).stage, 'expired');
  assert.doesNotMatch(JSON.stringify(f.records), /secret/);
  assert.equal(f.cancelled(), true);
});

test('audit write failures do not interrupt socket lifecycle', () => {
  const audit = createWhatsAppPairingAudit({ write() { throw Error('unavailable'); } });
  const sock = { ev: new EventEmitter() };
  assert.doesNotThrow(() => {
    audit.observe(sock); sock.ev.emit('creds.update', { registered: true });
    sock.ev.emit('connection.update', { connection: 'close' }); audit.finish();
  });
  assert.equal(sock.ev.eventNames().length, 0);
});

test('pinned audit patches compose with security, version and recovery patches and reject drift', () => {
  for (const [name, patch] of [['login-qr', patchWhatsAppPairingLogin], ['pairing-socket', patchWhatsAppPairingSockets], ['controller', patchWhatsAppPairingController]]) {
    const patched = patch(fixture(name));
    assert.equal(patch(patched), patched);
    assert.throws(() => patch('changed upstream contract'), /contract changed/);
    if (name === 'login-qr') new Function(patched.replace(/^import .*;$/m, ''));
  }
  const socket = patchWhatsAppWebVersion(patchWhatsAppSocketSecurity(patchWhatsAppPairingSockets(fixture('pairing-socket'))));
  assert.match(socket, /genaieSecureWhatsAppSocketOptions/);
  assert.match(socket, /genaieResolveWhatsAppWebVersion/);
  assert.match(socket, /genaiePairingAudit\?\.observe/);
  assert.match(patchWhatsAppPairingController(patchWhatsAppConnectionRecovery(fixture('controller'))), /genaiePairingAudit: params.genaiePairingAudit/);
});

function nativeLogin(f, outcome) {
  const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
  const dependencies = {
    createDeferred: deferred, randomUUID: () => 'native-attempt', getRuntimeConfig: () => ({}),
    resolveWhatsAppAccount: () => ({ accountId: 'ads', authDir: '/not-logged' }),
    resolveWhatsAppSocketTiming: () => ({}), readWebAuthExistsForDecision: async () => ({ exists: false }),
    resolveTimerTimeoutMs: (value, fallback) => value ?? fallback,
    createWaSocket: async (_print, _verbose, opts) => { const sock = { ev: new EventEmitter() };
      assert.equal(opts.genaiePairingAudit, f.audit); opts.genaiePairingAudit.observe(sock);
      queueMicrotask(() => opts.onQr('private QR')); return sock; },
    waitForWhatsAppLoginResult: async params => { assert.equal(params.genaiePairingAudit, f.audit); return await outcome; },
    renderQrPngDataUrl: async () => 'data:image/png;base64,YQ==', closeWaSocket: () => {},
    genaieCreateWhatsAppPairingAudit: () => f.audit,
    defaultRuntime: { log() {} }, info: x => x, success: x => x, danger: x => x, logInfo() {},
    readWebSelfId: () => ({}), formatError: () => 'sanitized failure', setImmediate: () => Promise.resolve(),
    WHATSAPP_LOGGED_OUT_QR_MESSAGE: 'auth required',
  };
  const source = patchWhatsAppPairingLogin(fixture('login-qr')).replace(/^import .*;$/m, '');
  return new Function(...Object.keys(dependencies), source + '\nreturn {startWebLoginWithQr,waitForWebLogin};')(...Object.values(dependencies));
}

test('actual native QR functions retain the attempt observer through success and detach on reset', async () => {
  const f = journal(); let complete;
  const native = nativeLogin(f, new Promise(resolve => { complete = resolve; }));
  assert.match((await native.startWebLoginWithQr()).qrDataUrl, /^data:/);
  complete({ outcome: 'connected', sock: {} });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal((await native.waitForWebLogin()).connected, true);
  assert.deepEqual(f.records.slice(-2).map(r => r.stage), ['login_confirmed', 'finished']);
});

test('actual native QR functions record numeric failures without copying native error messages', async () => {
  const f = journal(); let complete;
  const native = nativeLogin(f, new Promise(resolve => { complete = resolve; }));
  await native.startWebLoginWithQr();
  complete({ outcome: 'failed', statusCode: 408, message: 'private upstream text' });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal((await native.waitForWebLogin()).connected, false);
  assert.equal(f.records.find(r => r.stage === 'failed').statusCode, 408);
  assert.doesNotMatch(JSON.stringify(f.records), /private upstream/);
});

test('audit contracts match the installed pinned WhatsApp adapter', { skip: !process.env.GENAIE_WHATSAPP_ROOT }, () => {
  const root = `${process.env.GENAIE_WHATSAPP_ROOT}/dist/.setup`;
  const sources = fs.readdirSync(root).filter(name => name.endsWith('.mjs')).map(name => fs.readFileSync(`${root}/${name}`, 'utf8'));
  for (const [anchor, patch] of [['async function startWebLoginWithQr(opts = {})', patchWhatsAppPairingLogin],
    ['async function createWaSocketInternal(', patchWhatsAppPairingSockets],
    ['var WhatsAppConnectionController = class {', patchWhatsAppPairingController]]) {
    const matching = sources.filter(source => source.includes(anchor));
    assert.equal(matching.length, 1);
    assert.equal(patch(patch(matching[0])), patch(matching[0]));
  }
});

test('actual native restart forwards the same audit and does not add retries', async () => {
  const f = journal(); let attempts = 0, replacements = 0;
  const scope = { getStatusCode: error => error?.output?.statusCode, info: x => x,
    readWebAuthExistsForDecision: async () => ({ outcome: 'stable', exists: true }), formatError: () => 'fixture' };
  const source = patchWhatsAppPairingController(fixture('controller'));
  const wait = new Function(...Object.keys(scope), source + ';return waitForWhatsAppLoginResult;')(...Object.values(scope));
  const result = await wait({ sock: { end() {} }, authDir: '/private-not-logged', genaiePairingAudit: f.audit,
    runtime: { log() {} }, waitForConnection: async () => { if (++attempts === 1) throw { output: { statusCode: 515 } }; },
    createSocket: async (_print, _verbose, opts) => { replacements++; assert.equal(opts.genaiePairingAudit, f.audit); return { end() {} }; } });
  assert.equal(result.outcome, 'connected');
  assert.equal(replacements, 1);
  assert.equal(attempts, 2);
  f.audit.finish();
});

test('actual socket save hooks distinguish successful persistence from storage failure', async () => {
  for (const fail of [false, true]) {
    const f = journal(), sock = { ev: new EventEmitter() }; let saved;
    const scope = {
      getChildLogger: () => ({ warn() {}, error() {} }), toPinoLikeLogger: () => ({}), resolveUserPath: x => x,
      resolveDefaultWebAuthDir: () => '/not-logged', rejectUnsafeWebCredsPath: async () => {}, ensureDir: async () => {},
      waitForCredsSaveQueueWithTimeout: async () => 'saved', restoreCredsFromBackupIfNeeded: async () => {},
      useMultiFileAuthState: async () => ({ state: { creds: { registered: true }, keys: {} } }),
      writeCredsJsonAtomically: async () => { if (fail) throw Error('private storage error'); },
      fetchLatestBaileysVersion: async () => ({ version: [2, 3000, 123] }), resolveWaWebSocketUrl: () => null,
      resolveEnvWaWebSocketUrl: () => null, createNodeProxyAgent: () => undefined, resolveEnvProxyAgent: () => undefined,
      WHATSAPP_WEBSOCKET_PROXY_TARGET: 'fixture', DEFAULT_WHATSAPP_SOCKET_TIMING: {},
      makeCacheableSignalKeyStore: keys => keys, makeWASocket: () => sock, VERSION: '2026.9.9',
      safeSaveCreds: params => params.saveCreds(), enqueueCredsSave: (_dir, work, failed) => { saved = Promise.resolve().then(work).catch(failed); },
      abortSocketAfterCredentialPersistenceFailure() {},
    };
    const source = patchWhatsAppPairingSockets(fixture('pairing-socket'));
    const create = new Function(...Object.keys(scope), source + ';return createWaSocketInternal;')(...Object.values(scope));
    await create(false, false, { genaiePairingAudit: f.audit }, 'inbox');
    sock.ev.emit('creds.update', {}); await saved;
    assert.equal(f.records.some(r => r.stage === (fail ? 'persistence_failed' : 'credentials_persisted')), true);
    assert.doesNotMatch(JSON.stringify(f.records), /private storage/);
    f.audit.finish();
  }
});

test('a delayed credential save retains its original socket generation after replacement', () => {
  const f = journal();
  const first = f.audit.observe({ ev: new EventEmitter() });
  f.audit.observe({ ev: new EventEmitter() });
  first.event('credentials_persisted');
  assert.equal(f.records.at(-1).socketGeneration, 1);
  f.audit.finish();
});
