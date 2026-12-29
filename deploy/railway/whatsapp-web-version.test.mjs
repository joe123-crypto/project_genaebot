import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createWhatsAppWebVersionResolver, noteWhatsAppWebVersionConnected, requestWhatsAppWebVersionRefresh } from './whatsapp-web-version.mjs';
import { patchWhatsAppWebVersion } from './whatsapp-lid-loader.mjs';

const upstream = fs.readFileSync(new URL('./fixtures/whatsapp-socket-version-2026.9.9.js', import.meta.url), 'utf8');
const BUNDLED = [2, 3000, 1043857760];
const fallback = async () => ({ version: BUNDLED });
const sw = (revision) => ({ ok: true, text: async () => `{\\"client_revision\\":${revision},\\"x\\":1}` });

function resolver(responses, overrides = {}) {
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push({ url, options });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  const warnings = [], notices = [];
  return { calls, warnings, notices,
    resolve: createWhatsAppWebVersionResolver({ fetchImpl, warn: (m) => warnings.push(m),
      info: (m) => notices.push(m), ...overrides }) };
}

test('the live client revision reaches the socket', async () => {
  const { resolve, calls } = resolver([sw(1056685290)]);
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685290] });
  assert.equal(calls[0].url, 'https://web.whatsapp.com/sw.js');
  assert.equal(calls[0].options.headers['sec-fetch-site'], 'none');
});

test('the revision in use is stated once, so a silent patch is not mistaken for none', async () => {
  let clock = 0;
  const { resolve, notices } = resolver([sw(1056685290), sw(1056685290), sw(1056685291)], { now: () => clock });
  await resolve(fallback);
  assert.deepEqual(notices, ['[whatsapp-version] opening WhatsApp Web sockets with revision 1056685290.']);
  clock += 7 * 3_600_000;
  await resolve(fallback);
  assert.equal(notices.length, 1, 'the same revision must not be repeated');
  clock += 7 * 3_600_000;
  await resolve(fallback);
  assert.match(notices[1], /revision 1056685291\./);
});

test('a resolved revision is reused until its TTL expires', async () => {
  let clock = 0;
  const { resolve, calls } = resolver([sw(1056685290), sw(1056685291)], { now: () => clock });
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685290] });
  clock += 3_600_000;
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685290] });
  assert.equal(calls.length, 1, 'a cached revision must not refetch');
  clock += 6 * 3_600_000;
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685291] });
});

test('the bundled version still connects when WhatsApp cannot be read', async () => {
  for (const response of [new Error('network down'), { ok: false, status: 503 },
    { ok: true, text: async () => 'no revision here' },
    { ok: true, text: async () => '{\\"client_revision\\":0}' }]) {
    const { resolve, warnings } = resolver([response]);
    assert.deepEqual(await resolve(fallback), { version: BUNDLED });
    assert.match(warnings[0], /using the bundled version/);
  }
});

test('a failed lookup is held back through a reconnect storm', async () => {
  let clock = 0;
  const { resolve, calls } = resolver([new Error('down'), sw(1056685290)], { now: () => clock });
  assert.deepEqual(await resolve(fallback), { version: BUNDLED });
  clock += 30_000;
  assert.deepEqual(await resolve(fallback), { version: BUNDLED });
  assert.equal(calls.length, 1, 'a dozen retries must not mean a dozen lookups');
  clock += 60_000;
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685290] });
});

test('the patch replaces the stale lookup upstream still ships', () => {
  assert.match(upstream, /const \{ version \} = await fetchLatestBaileysVersion\(\);/);
  const patched = patchWhatsAppWebVersion(upstream);
  assert.doesNotMatch(patched, /const \{ version \} = await fetchLatestBaileysVersion\(\);/);
  assert.match(patched, /await genaieResolveWhatsAppWebVersion\(fetchLatestBaileysVersion, \{ authDir, maxAgeMs:/);
  assert.match(patched, /version,/, 'the resolved version must still reach makeWASocket');
  assert.equal(patchWhatsAppWebVersion(patched), patched);
});

test('the image ships the helper the patched adapter imports', () => {
  const docker = fs.readFileSync(new URL('./Dockerfile', import.meta.url), 'utf8');
  assert.match(docker, /COPY [^\n]*deploy\/railway\/whatsapp-web-version\.mjs[^\n]* \/usr\/local\/lib\/genaie\//,
    'a missing copy would break every WhatsApp connection at import time');
});

test('an upstream rewrite is refused rather than silently skipped', () => {
  assert.throws(() => patchWhatsAppWebVersion(upstream.replace('await fetchLatestBaileysVersion();', 'await somethingElse();')),
    /WhatsApp web version contract changed/);
});

test('only successful connections become last-known-good across process instances', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'web-version-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const authDir = path.join(root, 'credentials/private-fixture');
  const first = resolver([sw(1056685290)], { root });
  await first.resolve(fallback, { authDir });
  const file = path.join(root, 'runtime/whatsapp-recovery/web-version.json');
  assert.equal(fs.existsSync(file), false, 'lookup alone is not proof of compatibility');
  noteWhatsAppWebVersionConnected({ authDir, root });
  const next = resolver([new Error('offline')], { root });
  assert.deepEqual(await next.resolve(fallback, { authDir }), { version: [2, 3000, 1056685290] });
  assert.doesNotMatch(fs.readFileSync(file, 'utf8'), /credentials|private-fixture/);
  assert.equal(fs.statSync(file).mode & 0o777, 0o600);
});

test('setup rejection forces a fresh lookup and never reuses the rejected revision for that account', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'web-rejected-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const authDir = path.join(root, 'credentials/ads');
  const f = resolver([sw(1056685290), sw(1056685291)], { root });
  await f.resolve(fallback, { authDir });
  requestWhatsAppWebVersionRefresh({ authDir, root });
  assert.deepEqual(await f.resolve(fallback, { authDir }), { version: [2, 3000, 1056685291] });
  assert.equal(f.calls.length, 2);
  const restarted = resolver([sw(1056685290)], { root });
  assert.deepEqual(await restarted.resolve(fallback, { authDir }), { version: BUNDLED });
  requestWhatsAppWebVersionRefresh({ authDir, root });
  const blocked = resolver([sw(1056685290)], { root });
  await assert.rejects(blocked.resolve(fallback, { authDir }), /revision was rejected/);
  const other = resolver([sw(1056685290)], { root });
  assert.deepEqual(await other.resolve(fallback, { authDir: path.join(root, 'credentials/default') }), { version: [2, 3000, 1056685290] });
});

test('new pairing replaces a six-hour cached revision when WhatsApp publishes a new one', async () => {
  let clock = 0;
  const f = resolver([sw(1061028956), sw(1061035141)], { now: () => clock });
  await f.resolve(fallback);
  clock += 3_600_000;
  assert.deepEqual(await f.resolve(fallback), { version: [2, 3000, 1061028956] });
  assert.equal(f.calls.length, 1);
  assert.deepEqual(await f.resolve(fallback, { maxAgeMs: 30_000 }), { version: [2, 3000, 1061035141] });
  assert.equal(f.calls.length, 2);
  clock += 5000;
  assert.deepEqual(await f.resolve(fallback, { maxAgeMs: 30_000 }), { version: [2, 3000, 1061035141] });
  assert.equal(f.calls.length, 2, 'the immediate post-pairing restart shares the fresh revision');
});

test('pairing freshness cannot bypass lookup failure backoff', async () => {
  let clock = 0;
  const f = resolver([new Error('offline'), sw(1061035141)], { now: () => clock });
  await f.resolve(fallback, { maxAgeMs: 30_000 });
  clock += 30_001;
  assert.deepEqual(await f.resolve(fallback, { maxAgeMs: 30_000 }), { version: BUNDLED });
  assert.equal(f.calls.length, 1);
  clock += 30_000;
  assert.deepEqual(await f.resolve(fallback, { maxAgeMs: 30_000 }), { version: [2, 3000, 1061035141] });
  assert.equal(f.calls.length, 2);
});

test('actual patched factory selects short freshness only for QR sockets', async () => {
  const patched = patchWhatsAppWebVersion(upstream);
  const statement = patched.match(/const \{ version \} = await genaieResolveWhatsAppWebVersion\([^;]+;/)?.[0];
  assert.ok(statement);
  for (const opts of [{}, { onQr() {} }]) {
    const calls = [];
    const run = new Function('genaieResolveWhatsAppWebVersion', 'fetchLatestBaileysVersion', 'authDir', 'opts',
      `return (async()=>{${statement}return version;})();`);
    const version = await run(async (fallback, options) => { calls.push(options); return fallback(); },
      fallback, '/private-not-logged', opts);
    assert.deepEqual(version, BUNDLED);
    assert.equal(calls[0].maxAgeMs, typeof opts.onQr === 'function' ? 30_000 : undefined);
  }
});
