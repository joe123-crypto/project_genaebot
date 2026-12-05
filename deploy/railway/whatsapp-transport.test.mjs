import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { EventEmitter } from 'node:events';
import { spawnSync } from 'node:child_process';
import { createRequire, isBuiltin } from 'node:module';
import { pathToFileURL, fileURLToPath } from 'node:url';
import test from 'node:test';
import { createWhatsAppTransportResolver, inspectWhatsAppTransport } from './whatsapp-transport.mjs';
import { noteVerifiedWhatsAppTransport, secureWhatsAppSocketOptions } from './whatsapp-security.mjs';

const root = process.env.GENAIE_WHATSAPP_TRANSPORT_ROOT;
const adapterRoot = process.env.GENAIE_WHATSAPP_ROOT;
if (process.env.GENAIE_REQUIRE_INTEGRATION === '1' && !root) throw new Error('Verified transport is required for installed-runtime security tests');

test('transport verification detects changed package bytes', { skip: !root }, t => {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'transport-integrity-'));
  t.after(() => fs.rmSync(scratch, { recursive: true, force: true }));
  fs.copyFileSync(path.join(root, 'package-lock.json'), path.join(scratch, 'package-lock.json'));
  fs.cpSync(path.join(root, 'node_modules/baileys'), path.join(scratch, 'node_modules/baileys'), { recursive: true });
  fs.cpSync(path.join(root, 'node_modules/libsignal'), path.join(scratch, 'node_modules/libsignal'), { recursive: true });
  fs.copyFileSync(path.join(root, 'verified-transport.json'), path.join(scratch, 'verified-transport.json'));
  assert.equal(inspectWhatsAppTransport(scratch).versions.baileys, '7.0.2');
  fs.appendFileSync(path.join(scratch, 'node_modules/baileys/lib/Socket/messages-recv.js'), '\n// changed\n');
  assert.throws(() => inspectWhatsAppTransport(scratch), /integrity verification failed/);
});

test('live and captured adapter imports resolve to the same pinned image dependency', { skip: !root }, async () => {
  const resolve = createWhatsAppTransportResolver({ root, verified: noteVerifiedWhatsAppTransport });
  const urls = [];
  for (const prefix of ['/state/npm/projects/generation', '/state/tmp/plugin-captures/generation/captures/plugin']) {
    const value = resolve('baileys', { parentURL: `file://${prefix}/node_modules/@openclaw/whatsapp/dist/.setup/session.mjs` },
      () => { throw new Error('adapter must not resolve its old dependency'); });
    urls.push(value.url);
    const transport = await import(value.url);
    assert.equal(typeof transport.default, 'function');
    for (const name of ['makeCacheableSignalKeyStore', 'useMultiFileAuthState', 'fetchLatestBaileysVersion']) assert.equal(typeof transport[name], 'function');
  }
  assert.equal(urls[0], urls[1]);
  const fallback = () => ({ untouched: true });
  assert.deepEqual(resolve('baileys', { parentURL: 'file:///unrelated/application.js' }, fallback), { untouched: true });
  const options = secureWhatsAppSocketOptions({ getMessage: async () => ({ conversation: 'unverified' }) });
  assert.equal(options.enableRecentMessageCache, true, 'only a verified patched transport may use its outbound cache');
  assert.equal(await options.getMessage({ fromMe: true }), undefined);
});

test('every published adapter Baileys import is exported by the resolved transport', { skip: !root || !adapterRoot }, async () => {
  const resolve = createWhatsAppTransportResolver({ root });
  let checked = 0;
  for (const relative of fs.readdirSync(path.join(adapterRoot, 'dist'), { recursive: true })) {
    if (!relative.endsWith('.mjs')) continue;
    const source = fs.readFileSync(path.join(adapterRoot, 'dist', relative), 'utf8');
    for (const [, bindings, specifier] of source.matchAll(/^import (.+) from ["'](baileys(?:\/[^"']*)?)["'];/gm)) {
      const { url } = resolve(specifier, { parentURL: `file:///installed/node_modules/@openclaw/whatsapp/dist/${relative}` },
        () => { throw new Error('unverified resolution'); });
      const imported = await import(url);
      const names = bindings.startsWith('{') ? bindings.slice(1, -1).split(',').map(x => x.trim().split(/\s+as\s+/)[0]) : ['default'];
      for (const name of names) { assert.ok(name in imported, `${relative}: ${specifier} has no ${name}`); checked++; }
    }
  }
  assert.ok(checked >= 20, 'review the compiled adapter import layout');
});

test('the installed synchronous plugin importer shares verified retry options with native ESM', { skip: !process.env.GENAIE_OPENCLAW_ROOT }, async () => {
  const require = createRequire(path.join(process.env.GENAIE_OPENCLAW_ROOT, 'package.json'));
  const jiti = require('jiti')(fileURLToPath(import.meta.url), { moduleCache: false, fsCache: false });
  const captured = jiti(fileURLToPath(new URL('./whatsapp-security.mjs', import.meta.url)));
  noteVerifiedWhatsAppTransport({ versions: { baileys: '7.0.2', libsignal: '6.0.1' } });
  const options = captured.secureWhatsAppSocketOptions({ getMessage: async () => ({ conversation: 'received' }) });
  assert.equal(options.enableRecentMessageCache, true);
  assert.equal(captured.whatsAppSecurityStatus().securityProfile, 'patched-transport-v2');
  assert.equal(await options.getMessage({ fromMe: true }), undefined);
});

test('the isolated transport keeps working image processing for advertisements', { skip: !root }, async () => {
  const require = createRequire(path.join(root, 'package.json'));
  const { default: sharp } = await import(pathToFileURL(require.resolve('sharp')));
  const transport = await import(pathToFileURL(require.resolve('baileys')));
  const image = await sharp({ create: { width: 2, height: 2, channels: 3, background: '#ffffff' } }).png().toBuffer();
  const thumbnail = await transport.extractImageThumb(image, 32);
  assert.ok(thumbnail.buffer.length > 0);
  assert.equal(thumbnail.original.width, 2);
  assert.equal(thumbnail.original.height, 2);
});

test('registered image loader activates protected outbound caching for every socket mode and capture',
  { skip: root !== '/usr/local/lib/genaie/whatsapp-transport' }, t => {
  assert.match(process.env.NODE_OPTIONS ?? '', /--import=\/usr\/local\/lib\/genaie\/whatsapp-lid-loader\.mjs/,
    'operator CLI processes must inherit the mandatory image security loader');
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'transport-loader-'));
  t.after(() => fs.rmSync(scratch, { recursive: true, force: true }));
  for (const prefix of ['installed', 'tmp/plugin-captures/captures/plugin']) {
    const pkg = path.join(scratch, prefix, 'node_modules/@openclaw/whatsapp');
    const directory = path.join(pkg, 'dist/.setup'); fs.mkdirSync(directory, { recursive: true });
    fs.writeFileSync(path.join(pkg, 'package.json'), JSON.stringify({ version: '2026.9.9', type: 'module' }));
    const module = path.join(directory, 'socket-close-test.mjs');
    fs.writeFileSync(module, `import * as transport from 'baileys';
const makeWASocket = options => { if(typeof transport.default !== 'function') throw new Error('transport missing'); return options; };
export function createWaSocketInternal(opts) {
 const sock = makeWASocket({
\t\t...opts.getMessage ? { getMessage: opts.getMessage } : {},
\t\t...opts.cachedGroupMetadata ? { cachedGroupMetadata: opts.cachedGroupMetadata } : {}
\t});
 return sock;
}`);
    const runner = path.join(scratch, 'runner.mjs');
    fs.writeFileSync(runner, `import {createWaSocketInternal} from ${JSON.stringify(module)};
for(const mode of ['monitor','reconnect','pairing','directory']) {
 const options=createWaSocketInternal({ getMessage:async()=>({conversation:'received'}) });
 if(options.enableRecentMessageCache!==true || await options.getMessage({fromMe:true})!==undefined) throw new Error('security settings missing');
}`);
    const result = spawnSync(process.execPath, [runner],
      { encoding: 'utf8', env: { ...process.env, GENAIE_WHATSAPP_WEB_VERSION: '0' }, timeout: 30_000 });
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stderr, /verified baileys=7.0.2 libsignal=6.0.1/);
    assert.match(result.stderr, /patched-transport-v2 active/);
    fs.writeFileSync(runner, `import ${JSON.stringify(module)};console.log(JSON.stringify({ok:true}));`);
    const status = spawnSync(process.execPath, [runner], { encoding: 'utf8', env: { ...process.env, GENAIE_WHATSAPP_WEB_VERSION: '0' }, timeout: 30_000 });
    assert.equal(status.status, 0, status.stderr);
    assert.deepEqual(JSON.parse(status.stdout), { ok: true }, 'version diagnostics must not corrupt CLI JSON');
  }
});

// Evaluate the actual published receive module with its real utilities and retry
// manager. Only socket IO, Signal operations and decryption use recording stubs.
async function receiver(t) {
  const file = path.join(root, 'node_modules/baileys/lib/Socket/messages-recv.js');
  let source = fs.readFileSync(file, 'utf8');
  const require = createRequire(file), scope = {};
  for (const match of source.matchAll(/^import (.+) from '([^']+)';$/gm)) {
    const [, bindings, specifier] = match;
    const url = specifier.startsWith('.') ? new URL(specifier, pathToFileURL(file)).href
      : isBuiltin(specifier) ? specifier : pathToFileURL(require.resolve(specifier)).href;
    const imported = await import(url);
    if (bindings.startsWith('{')) {
      for (const entry of bindings.slice(1, -1).split(',')) {
        const [name, alias = name] = entry.trim().split(/\s+as\s+/);
        scope[alias] = imported[name];
      }
    } else scope[bindings] = imported.default?.default ?? imported.default;
  }
  source = source.replace(/^import .*;\n/gm, '').replace('export const makeMessagesRecvSocket', 'const makeMessagesRecvSocket');
  const { MessageRetryManager } = await import(pathToFileURL(path.join(root, 'node_modules/baileys/lib/Utils/message-retry-manager.js')));
  const errors = [], sends = [], acks = [], receipts = [], received = [], cleanup = [];
  const logger = new Proxy({}, { get: (_target, key) => key === 'error' ? (...args) => errors.push(args) : () => {} });
  const retry = new MessageRetryManager(logger, 5), ev = new EventEmitter(), ws = new EventEmitter();
  ev.buffer = () => {}; ev.flush = () => {}; ws.isOpen = true;
  let incoming;
  const mutex = { mutex: async fn => fn() };
  const sock = { ev, ws, userDevicesCache: new Map(), devicesMutex: mutex,
    authState: { creds: { me: { id: '10000@s.whatsapp.net' } }, keys: { get: async () => ({}), set: async () => {} } },
    messageMutex: mutex, notificationMutex: mutex, receiptMutex: mutex,
    signalRepository: { lidMapping: { getLIDForPN: async () => null }, jidToSignalProtocolAddress: () => 'fixture', getSessionInfo: async () => null },
    upsertMessage: async message => received.push(message), onUnexpectedError: error => errors.push(error),
    assertSessions: async () => {}, sendNode: async node => acks.push(node),
    relayMessage: async (...args) => sends.push(args), sendReceipt: async (...args) => receipts.push(args),
    messageRetryManager: retry, registerSocketEndHandler: fn => cleanup.push(fn), placeholderResendCache: new Map() };
  scope.makeMessagesSocket = () => sock;
  scope.decryptMessageNode = () => ({ fullMessage: incoming, category: 'normal', author: incoming.key.participant, decrypt: async () => {} });
  const factory = new Function(...Object.keys(scope), source + '\nreturn makeMessagesRecvSocket;')(...Object.values(scope));
  factory({ logger, retryRequestDelayMs: 0, maxMsgRetryCount: 5, getMessage: async () => undefined,
    shouldIgnoreJid: () => false, enableAutoSessionRecreation: false });
  t.after(() => { for (const close of cleanup) close(); });
  const emit = async (event, node) => { for (const listener of ws.listeners(event)) await listener(node); };
  return { sends, acks, receipts, errors, received, retry, ws,
    async message(remoteJid, id, tag = 'message') {
      incoming = { key: { remoteJid, id, fromMe: false, participant: '20000@s.whatsapp.net' },
        message: { conversation: 'received-content' }, messageTimestamp: Math.floor(Date.now() / 1000) };
      await emit(tag === 'status' ? 'CB:status' : 'CB:message', { tag, attrs: { from: remoteJid, id, type: 'text', t: String(incoming.messageTimestamp) } });
    },
    async receipt(remoteJid, id) {
      await emit('CB:receipt', { tag: 'receipt', attrs: { from: remoteJid, participant: '20000@s.whatsapp.net', type: 'retry', id },
        content: [{ tag: 'retry', attrs: { count: '1' } }] });
    } };
}

test('patched receive processing cannot turn incoming DMs or group messages into outgoing retries', { skip: !root }, async t => {
  const f = await receiver(t);
  for (const jid of ['20000@s.whatsapp.net', '12345@g.us']) {
    await f.message(jid, 'received-id');
    assert.equal(f.retry.getRecentMessage(jid, 'received-id'), undefined);
    await f.receipt(jid, 'received-id');
  }
  assert.equal(f.received.length, 2, 'messages must still reach normal processing');
  assert.equal(f.sends.length, 0);
  assert.deepEqual(f.errors, []);
});

test('known outbound messages can still be retransmitted from the patched send cache', { skip: !root }, async t => {
  const f = await receiver(t);
  const message = { conversation: 'our-outbound-content' };
  f.retry.addRecentMessage('20000@s.whatsapp.net', 'outbound-id', message);
  await f.receipt('20000@s.whatsapp.net', 'outbound-id');
  assert.equal(f.sends.length, 1);
  assert.deepEqual(f.sends[0][1], message);
  assert.deepEqual(f.errors, []);
});

test('status stanzas are acknowledged and do not block following messages', { skip: !root }, async t => {
  const f = await receiver(t);
  assert.equal(f.ws.listenerCount('CB:status'), 1);
  await f.message('status@broadcast', 'status-id', 'status');
  await f.message('20000@s.whatsapp.net', 'following-id');
  await f.receipt('20000@s.whatsapp.net', 'following-id');
  assert.equal(f.received.length, 2);
  assert.ok(f.acks.some(node => node.attrs?.id === 'status-id') ||
    f.receipts.some(([jid, , ids]) => jid === 'status@broadcast' && ids.includes('status-id')));
  assert.ok(f.acks.some(node => node.attrs?.id === 'following-id' && node.attrs?.class === 'receipt'));
  assert.deepEqual(f.errors, []);
});
