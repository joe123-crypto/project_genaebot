import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { secureWhatsAppSocketOptions } from './whatsapp-security.mjs';
import { patchWhatsAppSocketSecurity } from './whatsapp-lid-loader.mjs';

const adapterRoot = process.env.GENAIE_WHATSAPP_ROOT;
const baileysRoot = process.env.GENAIE_BAILEYS_ROOT;
if (process.env.GENAIE_REQUIRE_INTEGRATION === '1' && (!adapterRoot || !baileysRoot)) {
  throw new Error('The installed WhatsApp adapter and Baileys are required for security regression tests');
}
const factoryFixture = `export async function createWaSocketInternal(printQr, verbose, opts, receiveMode) {
 const sock = makeWASocket({
\t\t...opts.getMessage ? { getMessage: opts.getMessage } : {},
\t\t...opts.cachedGroupMetadata ? { cachedGroupMetadata: opts.cachedGroupMetadata } : {}
\t});
 return sock;
}`;

test('security options override every caller retry source without touching auth or metadata', async () => {
  const auth = {}, metadata = async () => ({ subject: 'fixture' });
  const options = secureWhatsAppSocketOptions({ auth, cachedGroupMetadata: metadata,
    enableRecentMessageCache: true, getMessage: async () => ({ conversation: 'received content' }) });
  assert.equal(options.auth, auth);
  assert.equal(options.cachedGroupMetadata, metadata);
  assert.equal(options.enableRecentMessageCache, false);
  assert.equal(await options.getMessage({ id: 'received', fromMe: true }), undefined);
});

test('an incompatible socket contract is rejected and patching is idempotent', () => {
  const patched = patchWhatsAppSocketSecurity(factoryFixture);
  assert.equal(patchWhatsAppSocketSecurity(patched), patched);
  assert.throws(() => patchWhatsAppSocketSecurity(factoryFixture.replace('makeWASocket({', 'makeNewSocket({')),
    /security configuration error/);
});

test('the loader protects live and captured sockets even when optional version lookup is disabled', (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'whatsapp-security-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  for (const generation of ['installed', 'capture']) {
    const pkg = path.join(root, generation, 'node_modules/@openclaw/whatsapp');
    const directory = path.join(pkg, 'dist/.setup'); fs.mkdirSync(directory, { recursive: true });
    fs.writeFileSync(path.join(pkg, 'package.json'), JSON.stringify({ version: '2026.9.9', type: 'module' }));
    fs.writeFileSync(path.join(directory, 'socket-close-test.mjs'),
      `const makeWASocket = options => options;\n${factoryFixture}`);
    const runner = path.join(root, `${generation}.mjs`);
    fs.writeFileSync(runner, `import {createWaSocketInternal} from ${JSON.stringify(path.join(directory, 'socket-close-test.mjs'))};
for (const mode of ['normal','directory','pairing','reconnect']) {
 const options = await createWaSocketInternal(false,false,{getMessage:async()=>({conversation:'received'})},mode);
 if(options.enableRecentMessageCache !== false || await options.getMessage({fromMe:true,id:'received'}) !== undefined) throw new Error('unprotected socket');
}
console.log('protected');`);
    const run = () => spawnSync(process.execPath, ['--import', new URL('./whatsapp-lid-loader.mjs', import.meta.url).pathname, runner],
      { encoding: 'utf8', env: { ...process.env, GENAIE_WHATSAPP_WEB_VERSION: '0' } });
    const result = run();
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /retry-mitigation-v1 active/);
    assert.match(result.stdout, /protected/);
    fs.writeFileSync(path.join(directory, 'socket-close-test.mjs'), factoryFixture.replace('makeWASocket({', 'changedSocket({'));
    assert.notEqual(run().status, 0, 'unknown socket code must not load unprotected');
  }
});

test('installed socket factory executes with mandatory effective options', { skip: !adapterRoot }, async () => {
  const directory = path.join(adapterRoot, 'dist/.setup');
  const sources = fs.readdirSync(directory).filter(n => n.endsWith('.mjs'))
    .map(n => fs.readFileSync(path.join(directory, n), 'utf8'))
    .filter(s => s.includes('async function createWaSocketInternal('));
  assert.equal(sources.length, 1, 'review installed socket layout');
  const patched = patchWhatsAppSocketSecurity(sources[0]);
  const start = patched.indexOf('const sock = makeWASocket(');
  const end = patched.indexOf('\n\t}));', start) + '\n\t}));'.length;
  assert.ok(start >= 0 && end > start);
  const scope = { genaieSecureWhatsAppSocketOptions: secureWhatsAppSocketOptions,
    makeWASocket: options => options, state: { creds: {} }, signalKeys: {}, version: [2, 3000, 1], logger: {},
    VERSION: '2026.9.9', receiveMode: 'normal', socketTiming: {}, agent: undefined, fetchAgent: undefined,
    makeSignalRepository: undefined, waWebSocketUrl: undefined,
    opts: { getMessage: async () => ({ conversation: 'received' }), cachedGroupMetadata: async () => ({ participants: [] }) } };
  const options = new Function(...Object.keys(scope), patched.slice(start, end) + ';return sock;')(...Object.values(scope));
  assert.equal(options.enableRecentMessageCache, false);
  assert.equal(await options.getMessage({ id: 'received' }), undefined);
  assert.equal(options.auth.creds, scope.state.creds);
  assert.equal(options.cachedGroupMetadata, scope.opts.cachedGroupMetadata);
});

// Run the installed vulnerable resend routine, with cryptography/network edges
// replaced by recording stubs. The insecure baseline must reproduce the resend.
test('crafted DM and group retry receipts cannot resend received content', { skip: !baileysRoot }, async () => {
  const source = fs.readFileSync(path.join(baileysRoot, 'lib/Socket/messages-recv.js'), 'utf8');
  const start = source.indexOf('const sendMessagesAgain = async (');
  const end = source.indexOf('\n    const handleReceipt =', start);
  assert.ok(start >= 0 && end > start, 'review installed retry implementation');
  for (const remoteJid of ['customer@s.whatsapp.net', '12345@g.us']) {
    for (const protectedSocket of [false, true]) {
      const received = { conversation: 'content received from somebody else' }, sends = [];
      const options = protectedSocket ? secureWhatsAppSocketOptions({ getMessage: async () => received })
        : { enableRecentMessageCache: true, getMessage: async () => received };
      const scope = { logger: new Proxy({}, { get: () => () => {} }), getMessage: options.getMessage,
        messageRetryManager: options.enableRecentMessageCache ? { getRecentMessage: () => ({ message: received }),
          markRetrySuccess() {}, getSessionInfo() {} } : null,
        jidDecode: () => ({}), signalRepository: { jidToSignalProtocolAddress: () => 'fixture', getSessionInfo: async () => null },
        extractE2ESessionFromRetryReceipt: () => undefined, getBinaryNodeChildUInt: () => undefined,
        enableAutoSessionRecreation: false, assertSessions: async () => {}, isJidGroup: jid => jid.endsWith('@g.us'),
        authState: { keys: { set: async () => {} } }, willSendMessageAgain: async () => true,
        updateSendMessageAgainCount: async () => {}, relayMessage: async (...args) => sends.push(args) };
      const resend = new Function(...Object.keys(scope), source.slice(start, end) + ';return sendMessagesAgain;')(...Object.values(scope));
      await resend({ remoteJid, participant: 'sender@s.whatsapp.net', fromMe: true }, ['received-id'], { attrs: { count: '1' } }, {});
      assert.equal(sends.length, protectedSocket ? 0 : 1);
    }
  }
});
